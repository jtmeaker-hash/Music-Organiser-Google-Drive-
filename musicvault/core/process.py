"""Run the read-only library pipeline with durable local checkpoints."""
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..db import _utc_iso
from .hydrator import hydrate_live_inventory
from .inventory import scan_root
from .library_scope import SCOPE_ALL, normalize_scope
from .provider_policy import MAX_ENRICHMENT_ATTEMPTS
from .researcher import build_research_providers, execute_research_batch


# Subcommands that represent real, long-running engine work. Short read-only commands are not jobs.
ENGINE_SUBCOMMANDS = frozenset(
    {
        "run",
        "process",
        "scan",
        "hydrate",
        "research",
        "analyze-acoustic",
        "validate",
        "preview",
        "move-plan",
        "move-execute",
        "move-rollback",
        "sheets-sync",
        "replay-research",
        "recover-research",
    }
)
QUICK_SUBCOMMANDS = frozenset(
    {
        "status",
        "progress",
        "diagnose",
        "resolve-preview",
        "resolver-parity",
        "review-export",
        "review-score",
        "benchmark-key",
        "benchmark",
        "--help",
        "--version",
    }
)
_TMUX_EXECUTABLES = frozenset({"tmux", "tmux: server", "screen"})
_SHELL_EXECUTABLES = frozenset({"bash", "sh", "zsh", "dash", "fish", "login", "sshd", "su", "sudo", "env"})


def read_process_table(proc_root: str = "/proc") -> List[Dict[str, Any]]:
    """Read ``pid`` + ``argv`` from a procfs tree. Raises ``OSError`` when it is not readable.

    Debian proot / restricted containers may deny access. Callers must treat that as *unknown*,
    never as "no jobs running".
    """
    root = Path(proc_root)
    rows: List[Dict[str, Any]] = []
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if argv:
            rows.append({"pid": int(entry.name), "argv": argv})
    return rows


def _musicvault_argv(argv: List[str]) -> Optional[List[str]]:
    """Return the musicvault argv tail for an engine invocation, or None."""
    if not argv:
        return None
    exe = os.path.basename(argv[0])
    if exe in _TMUX_EXECUTABLES or exe in _SHELL_EXECUTABLES:
        return None
    if exe.startswith("tmux"):
        return None
    if exe == "musicvault":
        return argv[1:]
    if exe.startswith("python"):
        for index, token in enumerate(argv[:-1]):
            if token == "-m" and argv[index + 1] == "musicvault":
                return argv[index + 2 :]
            if token.endswith("musicvault/__main__.py") or token.endswith("musicvault" + os.sep + "__main__.py"):
                return argv[index + 1 :]
    return None


def _tmux_session_name(argv: List[str]) -> str:
    exe = os.path.basename(argv[0]) if argv else ""
    if exe not in _TMUX_EXECUTABLES and not exe.startswith("tmux"):
        return ""
    for index, token in enumerate(argv):
        if token in ("-s", "--session") and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--session="):
            return token.split("=", 1)[1]
    return ""


def detect_engine_jobs(reader: Callable[[], List[Dict[str, Any]]] = read_process_table) -> Dict[str, Any]:
    """Distinguish live engine jobs from tmux sessions and shells.

    ``pgrep -af musicvault`` matches ``tmux new-session -s musicvault_prod`` long after a scan has
    finished. This inspects argv instead: a tmux client/server command line is reported as a tmux
    session, and only an actual pipeline subcommand counts as an engine job. If procfs cannot be
    read (Debian proot, access denied) the result is ``unknown`` instead of a false "idle".
    """
    try:
        table = reader()
    except OSError as exc:
        return {
            "available": False,
            "status": "unknown",
            "engine_jobs": [],
            "tmux_sessions": [],
            "reason": f"process table not readable: {type(exc).__name__}",
        }
    jobs: List[Dict[str, Any]] = []
    sessions: List[Dict[str, Any]] = []
    for row in table:
        argv = list(row.get("argv") or [])
        session = _tmux_session_name(argv)
        if session:
            sessions.append({"pid": row.get("pid"), "session": session})
            continue
        tail = _musicvault_argv(argv)
        if not tail:
            continue
        subcommand = next((token for token in tail if not token.startswith("-")), "")
        if subcommand in QUICK_SUBCOMMANDS or not tail:
            continue
        if subcommand in ENGINE_SUBCOMMANDS:
            jobs.append(
                {
                    "pid": row.get("pid"),
                    "subcommand": subcommand,
                    "argv": " ".join(tail)[:200],
                }
            )
    return {
        "available": True,
        "status": "active" if jobs else "idle",
        "engine_jobs": jobs,
        "engine_job_count": len(jobs),
        "tmux_sessions": sessions,
        "tmux_session_count": len(sessions),
        "reason": "" if jobs else "no live engine subcommand found (tmux sessions are not engine jobs)",
    }


def inventory_counts(conn, source_id, destination_id):
    active = """FROM root_membership
        WHERE (role='source' AND root_id=?) OR (role='destination' AND root_id=?)"""
    params = (source_id, destination_id)
    return {
        "source": conn.execute(
            "SELECT COUNT(*) FROM root_membership WHERE role='source' AND root_id=?",
            (source_id,),
        ).fetchone()[0],
        "destination": conn.execute(
            "SELECT COUNT(*) FROM root_membership WHERE role='destination' AND root_id=?",
            (destination_id,),
        ).fetchone()[0],
        "unique": conn.execute("SELECT COUNT(DISTINCT file_id) " + active, params).fetchone()[0],
        "overlaps": conn.execute(
            "SELECT COUNT(*) FROM (SELECT file_id " + active + " GROUP BY file_id HAVING COUNT(DISTINCT role)>1)",
            params,
        ).fetchone()[0],
    }


def _save(conn, run_id, phase, state):
    with conn:
        conn.execute(
            "UPDATE process_runs SET phase=?,state_json=?,updated_utc=? WHERE id=?",
            (phase, json.dumps(state), _utc_iso(), run_id),
        )


def _open_run(conn, roots, args):
    folder_id = getattr(args, "folder_id", "") or ""
    selection = json.dumps(
        {
            "roots": roots,
            "file_ids": sorted(set(args.file_id)),
            "inventory_only": args.inventory_only,
            **({"folder_id": folder_id} if folder_id else {}),
        },
        sort_keys=True,
    )
    with conn:
        if args.resume:
            row = conn.execute(
                """
                SELECT * FROM process_runs WHERE selection=? AND phase!='complete'
                ORDER BY id DESC LIMIT 1
                """,
                (selection,),
            ).fetchone()
            if row is None:
                raise ValueError("No resumable run matches the roots and track selection.")
            state = json.loads(row["state_json"])
            state["epoch"] += 1
            _save(conn, row["id"], row["phase"], state)
            return row["id"], state
        state = {"roots": {}, "epoch": 1}
        row = conn.execute(
            """
            INSERT INTO process_runs(selection,phase,state_json,updated_utc)
            VALUES (?, 'inventory', ?, ?)
            """,
            (selection, json.dumps(state), _utc_iso()),
        )
        return row.lastrowid, state


def _populate_work(conn, run_id, roots, file_ids, folder_id=""):
    root_terms = " OR ".join("(m.role=? AND m.root_id=?)" for _ in roots)
    params = [value for pair in roots.items() for value in pair]
    id_filter = f"AND t.file_id IN ({','.join('?' for _ in file_ids)})" if file_ids else ""
    folder_filter = "AND m.parent_id = ?" if folder_id else ""
    extra_params = [*file_ids, *([folder_id] if folder_id else [])]
    conn.execute(
        f"""
        DELETE FROM process_work WHERE run_id=? AND NOT EXISTS (
            SELECT 1 FROM root_membership m WHERE m.file_id=process_work.file_id AND ({root_terms}) {folder_filter}
        )
        """,
        (run_id, *params, *([folder_id] if folder_id else [])),
    )
    conn.execute(
        f"""
        INSERT INTO process_work(run_id,file_id,version)
        SELECT DISTINCT ?, t.file_id, t.version
        FROM tracks t JOIN root_membership m ON m.file_id=t.file_id
        WHERE ({root_terms}) {id_filter} {folder_filter}
        ON CONFLICT(run_id,file_id) DO UPDATE SET
            version=excluded.version,hydrated=0,researched=0
        WHERE process_work.version!=excluded.version
        """,
        (run_id, *params, *extra_params),
    )


def _checkpoint_track(conn, run, stage, track):
    run_id, epoch = run
    with conn:
        conn.execute(
            f"UPDATE process_work SET {stage}=? WHERE run_id=? AND file_id=? AND version=?",
            (epoch, run_id, track.file_id, track.metadata.version),
        )


def _next_research(
    db, conn, run, condition="0", only_enrichment=False, claimed_only=False, scope=SCOPE_ALL
):
    """Select the next research candidate inside the same scope contract the caller reports.

    Legacy terminal-looking records with no engine attempt are real outstanding work, but they are
    considered last so they can never starve the first-pass/retry fairness queue.
    """
    row = conn.execute("SELECT value FROM scheduler_state WHERE name='first_pass'").fetchone()
    streak = row[0] if row else 0
    order = ["retry", "first"] if streak >= 4 else ["first", "retry"]
    order.append("unattempted")
    for category in order:
        tracks = db.get_live_tracks_for_research(
            1,
            process_run=run,
            queue_class=category,
            enrichment_condition=condition,
            only_enrichment=only_enrichment,
            claimed_only=claimed_only,
            scope=scope,
        )
        if tracks:
            if category == "first":
                return tracks[0], min(streak + 1, 4)
            if category == "retry":
                return tracks[0], 0
            return tracks[0], streak
    return None, streak


def _enrichment_backlog(conn, run_id, now_iso):
    """Split deferred enrichment into work due now and genuinely future work.

    A single MIN() over every row conflated a five-day-old stamp with the next retry deadline. Only
    timestamps strictly after ``now_iso`` can describe the future.
    """
    row = conn.execute(
        """
        SELECT COUNT(*),
               SUM(CASE WHEN COALESCE(NULLIF(e.due_utc, ''), '') = '' OR e.due_utc <= ? THEN 1 ELSE 0 END),
               MIN(CASE WHEN e.due_utc > ? THEN e.due_utc END)
        FROM enrichment_work e JOIN process_work w ON w.file_id=e.file_id AND w.version=e.version
        WHERE w.run_id=? AND COALESCE(e.attempts, 0) < ?
        """,
        (now_iso, now_iso, run_id, MAX_ENRICHMENT_ATTEMPTS),
    ).fetchone()
    total = int(row[0] or 0)
    due = int(row[1] or 0)
    return due, max(0, total - due), str(row[2] or "")


def _epoch_inspected(conn, run_id, epoch):
    row = conn.execute(
        "SELECT COUNT(*) FROM process_work WHERE run_id=? AND researched=?", (run_id, epoch)
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _inspected_status_counts(conn, run_id, epoch):
    rows = conn.execute(
        """
        SELECT t.research_status, COUNT(*)
        FROM process_work w JOIN tracks t ON t.file_id = w.file_id
        WHERE w.run_id=? AND w.researched=?
        GROUP BY t.research_status
        """,
        (run_id, epoch),
    ).fetchall()
    return {str(r[0] or "pending"): int(r[1] or 0) for r in rows}


def _hydrate_batch(db, drive, drive_factory, tracks, concurrency, secrets, done):
    if concurrency == 1 or len(tracks) == 1:
        return [
            hydrate_live_inventory(
                db,
                drive,
                limit=len(tracks),
                selected_tracks=tracks,
                secret_values=secrets,
                progress_callback=lambda _i, _n, t, _s, _b: done(t),
            )
        ]
    workers = min(concurrency, len(tracks))

    def hydrate_one(track):
        # Partition the shared batch cap so in-flight reads cannot overspend it.
        service = drive_factory() if drive_factory else drive
        return hydrate_live_inventory(
            db,
            service,
            limit=1,
            max_mib=max(2.0, 32.0 / len(tracks)),
            selected_tracks=[track],
            secret_values=secrets,
        )

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = []
        for track, result in zip(tracks, executor.map(hydrate_one, tracks)):
            if result.attempted and not result.interrupted and not result.paused_budget_exhausted:
                done(track)
            results.append(result)
        return results


def run_process(
    config,
    db,
    drive,
    args,
    *,
    drive_factory=None,
    policy=None,
    preview=None,
    providers_override=None,
):
    started = time.monotonic()
    roots = {"source": config.source_folder_id, "destination": config.vault_folder_id}
    roots = {role: root for role, root in roots.items() if args.scope in ("all", role)}
    # One canonical scope drives inventory, hydration, research, reporting and diagnostics. The
    # selector default is still `source` for every legacy caller; a pipeline run passes this value
    # explicitly so a Vault-only record is neither silently researched nor silently excluded.
    run_scope = normalize_scope(getattr(args, "scope", SCOPE_ALL), default=SCOPE_ALL)
    with closing(db._get_connection()) as conn:
        run_id, state = _open_run(conn, roots, args)
        result = {
            "run_id": run_id,
            "roots": state["roots"],
            "status": "completed",
            "dry_run": args.dry_run,
        }
        for role, root in roots.items():
            prev_root = state["roots"].get(role, {})
            if prev_root.get("status") == "completed":
                continue
            resume_scan_id = (
                prev_root.get("scan_id")
                if args.resume and prev_root.get("status") in ("interrupted", "failed")
                else None
            )

            def checkpoint_inventory(scan_conn, report):
                state["roots"][role] = report
                scan_conn.execute(
                    "UPDATE process_runs SET phase='inventory',state_json=?,updated_utc=? WHERE id=?",
                    (json.dumps(state), _utc_iso(), run_id),
                )

            report = scan_root(
                db,
                drive,
                root,
                role,
                config.redact,
                checkpoint_inventory,
                resume_scan_id=resume_scan_id,
                keep_partial_on_abort=not args.dry_run,
            )
            state["roots"][role] = report
            if report["status"] != "completed":
                _save(conn, run_id, "inventory", state)
                result.update(status=report["status"], error=report["error"])
                return result

        result["inventory"] = inventory_counts(conn, config.source_folder_id, config.vault_folder_id)
        if args.inventory_only:
            _save(conn, run_id, "complete", state)
            return result

        run = (run_id, state["epoch"])
        with conn:
            _populate_work(conn, run_id, roots, args.file_id, getattr(args, "folder_id", "") or "")
        if args.dry_run:
            result["scope"] = run_scope
            result["eligible_hydration"] = db.get_live_tracks_for_hydration(
                1, process_run=run, count_only=True, scope=run_scope
            )
            result["eligible_research"] = db.get_live_tracks_for_research(
                1, process_run=run, count_only=True, scope=run_scope
            )
            if preview:
                result["coverage"] = preview(conn, run_id)
            return result

        providers = (
            providers_override
            if providers_override is not None
            else build_research_providers(config, db, max(args.batch_size, 10))
        )
        if policy is not None:
            policy.bind(db, providers, args.provider)
        _save(conn, run_id, "hydration", state)
        hydrated = 0
        hydration_limit = args.limit
        if args.limit:
            next_due, next_streak = _next_research(
                db,
                conn,
                run,
                policy.enrichment_condition() if policy else "0",
                scope=run_scope,
            )
            if next_due and next_streak == 0:
                hydration_limit -= 1
        while not args.provider and (not args.limit or hydrated < hydration_limit):
            amount = min(args.batch_size, hydration_limit - hydrated) if args.limit else args.batch_size
            tracks = db.get_live_tracks_for_hydration(amount, process_run=run, scope=run_scope)
            if not tracks:
                break
            summaries = _hydrate_batch(
                db,
                drive,
                drive_factory,
                tracks,
                args.concurrency,
                config.known_secrets(),
                lambda track: _checkpoint_track(conn, run, "hydrated", track),
            )
            attempted = sum(s.attempted for s in summaries)
            hydrated += attempted
            print(f"Hydration attempted {hydrated} tracks ({time.monotonic() - started:.1f}s elapsed)")
            if any(s.interrupted for s in summaries):
                result["status"] = "interrupted"
                return result
            if not attempted:
                break
            if args.cooldown and len(tracks) == amount:
                time.sleep(args.cooldown)

        acoustic_attempted = 0
        result["acoustic_retirement"] = {
            "status": "retired", "version": "v2.2.10_acoustic_retirement",
            "message": "All acoustic analysis is retired; no acoustic stage runs.",
        }
        if False and getattr(args, "acoustic", False) and not args.provider:  # v2.2.10 acoustic retired
            from .scan_orchestrator import execute_acoustic_batch

            _save(conn, run_id, "acoustic", state)
            pending_ac_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT file_id FROM process_work WHERE run_id=? AND COALESCE(acoustic_done, 0) < ?",
                    (run_id, run[1]),
                ).fetchall()
            ]
            if pending_ac_ids:
                ac_res = execute_acoustic_batch(
                    config,
                    db,
                    drive,
                    scope=args.scope,
                    folder_id=getattr(args, "folder_id", "") or "",
                    file_ids=pending_ac_ids,
                    limit=args.limit or len(pending_ac_ids),
                    max_mib=float(getattr(args, "max_acoustic_mib", 64.0) or 64.0),
                    progress_callback=lambda _i, _n, tr, _r: _checkpoint_track(conn, run, "acoustic_done", tr),
                )
                acoustic_attempted = ac_res["attempted"]
                result["acoustic_summary"] = {
                    k: v for k, v in ac_res.items() if k not in ("results", "per_file")
                }

        research_started = time.monotonic()
        telemetry = {
            "scope": run_scope,
            "started_utc": _utc_iso(),
            "inspected": 0,
            "attempts": 0,
        }
        state["telemetry"] = {"research": telemetry}
        _save(conn, run_id, "research", state)
        researched = 0
        actual_attempts = 0
        claimed = hydrated
        last = None
        last_batch_reset = -1
        while True:
            if policy and researched % args.batch_size == 0 and researched != last_batch_reset:
                policy.new_batch()
                last_batch_reset = researched
            condition = policy.enrichment_condition() if policy else "0"
            track, streak = _next_research(
                db,
                conn,
                run,
                condition,
                bool(args.provider),
                bool(args.limit and claimed >= args.limit),
                scope=run_scope,
            )
            if track is None:
                break
            telemetry["inspected"] += 1
            if policy is not None:
                policy.prepare_track()
            summary = execute_research_batch(
                config,
                db,
                limit=1,
                providers_override=providers,
                selected_tracks=[track],
                policy=policy,
            )
            last = summary
            if summary.interrupted:
                result["status"] = "interrupted"
                return result
            # Mark inspected in this epoch so a cooling-down track is not busy-polled,
            # while only charging --limit when an actual research attempt occurred.
            _checkpoint_track(conn, run, "researched", track)
            if summary.attempted == 0:
                if summary.paused_all_providers_unavailable:
                    break
                continue
            already_claimed = (
                conn.execute(
                    "SELECT hydrated FROM process_work WHERE run_id=? AND file_id=?",
                    (run_id, track.file_id),
                ).fetchone()[0]
                == run[1]
            )
            claimed += not already_claimed
            researched += 1
            actual_attempts += summary.attempted
            telemetry["attempts"] = actual_attempts
            with conn:
                conn.execute(
                    """
                    INSERT INTO scheduler_state VALUES ('first_pass', ?)
                    ON CONFLICT(name) DO UPDATE SET value=excluded.value
                    """,
                    (streak,),
                )
            if summary.paused_all_providers_unavailable:
                break
            if researched % args.batch_size == 0:
                telemetry["updated_utc"] = _utc_iso()
                _save(conn, run_id, "research", state)
                print(f"Research selected {researched} tracks ({time.monotonic() - started:.1f}s elapsed)")
                if args.cooldown:
                    time.sleep(args.cooldown)

        research_elapsed = time.monotonic() - research_started
        _save(conn, run_id, "preview", state)
        if preview:
            result["coverage"] = preview(conn, run_id)
        result.update(
            hydration_attempted=hydrated,
            research_selected=researched,
            elapsed_seconds=round(time.monotonic() - started, 2),
            scope=run_scope,
        )
        enrichment_condition = policy.enrichment_condition() if policy else "0"
        eligible_hydration = db.get_live_tracks_for_hydration(
            1, process_run=run, count_only=True, scope=run_scope
        )
        # Two different questions, answered separately:
        #   * epoch-eligible — what this invocation's checkpoint still allows it to select;
        #   * globally due   — what is eligible right now in this scope, whoever inspected it last.
        # Reporting only the first made a finished epoch look like "0 eligible" while 1,240 overdue
        # retry stamps were still due.
        epoch_eligible_research = db.get_live_tracks_for_research(
            1,
            process_run=run,
            count_only=True,
            only_enrichment=bool(args.provider),
            enrichment_condition=enrichment_condition,
            scope=run_scope,
        )
        eligible_research = db.get_live_tracks_for_research(
            1,
            count_only=True,
            only_enrichment=bool(args.provider),
            enrichment_condition=enrichment_condition,
            scope=run_scope,
        )
        now_iso = _utc_iso()
        deferred_due, deferred_future, deferred_next = _enrichment_backlog(conn, run_id, now_iso)
        last_retry = str(getattr(last, "next_retry_utc", "") or "") if last else ""
        retry_candidates = [
            value for value in (last_retry, deferred_next) if value and value > now_iso
        ]
        next_retry = min(retry_candidates) if retry_candidates else ""
        work = db.get_research_work_breakdown(
            scope=run_scope, now_utc=None, max_attempts=MAX_ENRICHMENT_ATTEMPTS
        )
        result["eligible_hydration"] = eligible_hydration
        result["eligible_research"] = eligible_research
        result["epoch_eligible_research"] = epoch_eligible_research
        result["work_remaining"] = bool(
            eligible_hydration or eligible_research or deferred_due or deferred_future
        )
        result["enrichment_pending"] = deferred_due + deferred_future
        result["enrichment_due_now"] = deferred_due
        result["enrichment_deferred_future"] = deferred_future
        result["next_retry_utc"] = next_retry
        result["next_retry_basis"] = "future timestamps only"
        result["ignored_past_retry_utc"] = (
            last_retry if last_retry and last_retry <= now_iso else ""
        )
        inspected_status = _inspected_status_counts(conn, run_id, run[1])
        result["research_telemetry"] = {
            "run_id": run_id,
            "epoch": run[1],
            "scope": run_scope,
            "epoch_inspected": _epoch_inspected(conn, run_id, run[1]),
            "actual_attempts": actual_attempts,
            "inspected_outcomes": inspected_status,
            "terminal_outcomes": {
                name: count
                for name, count in inspected_status.items()
                if name in ("success", "partial", "no_match")
            },
            "globally_due_now": eligible_research,
            "deferred_due_now": deferred_due,
            "future_deferrals": deferred_future,
            "legacy_zero_attempt": int(work["totals"]["legacy_zero_attempt"]),
            "terminal_complete": int(work["totals"]["terminal_complete"]),
            "next_retry_utc": next_retry,
        }
        result["research_by_root"] = work["roots"]
        if actual_attempts >= 3 and eligible_research:
            result["research_eta_seconds"] = round(
                research_elapsed * eligible_research / actual_attempts,
                1,
            )
            result["eta_basis"] = "Measured research throughput for work due now, excluding future provider deferrals."
        telemetry["attempts"] = actual_attempts
        telemetry["epoch_inspected"] = result["research_telemetry"]["epoch_inspected"]
        telemetry["updated_utc"] = now_iso
        pause = classify_pause_state(
            eligible_hydration=eligible_hydration,
            eligible_research=eligible_research,
            deferred_enrichment=deferred_future,
            deferred_next_due_utc=deferred_next,
            all_providers_unavailable=bool(last and last.paused_all_providers_unavailable),
            deferred_enrichment_due_now=deferred_due,
        )
        result["progress_breakdown"] = pause["breakdown"]
        if result["work_remaining"] or (last and last.paused_all_providers_unavailable):
            result["status"] = "paused"
            result["reason"] = pause["reason"]
        _save(conn, run_id, "paused" if result["status"] == "paused" else "complete", state)
        return result


def classify_pause_state(
    eligible_hydration: int,
    eligible_research: int,
    deferred_enrichment: int,
    deferred_next_due_utc: str = "",
    all_providers_unavailable: bool = False,
    deferred_enrichment_due_now: int = 0,
) -> Dict[str, Any]:
    """
    Explain why an invocation stopped, without conflating four distinct causes.

    A `paused` run is not evidence of unfinished immediate work: it can also mean enrichment rows are
    already due but were deferred without a request, are waiting on a genuine future deadline, or
    every provider is unavailable. Only when none of those apply is the run genuinely complete. The
    returned breakdown always reports every counter so the summary can be reconciled against the
    totals a caller already holds.
    """
    hydration = int(eligible_hydration or 0)
    research = int(eligible_research or 0)
    deferred = int(deferred_enrichment or 0)
    due_now = int(deferred_enrichment_due_now or 0)
    breakdown = {
        "immediate_eligible_hydration": hydration,
        "immediate_eligible_research": research,
        "deferred_enrichment_pending": deferred,
        "deferred_enrichment_due_now": due_now,
        "deferred_next_due_utc": deferred_next_due_utc or "",
        "all_providers_unavailable": bool(all_providers_unavailable),
    }
    if hydration or research:
        return {
            "status": "paused",
            "reason": (
                "Immediate eligible work remains: hydration=%d, research=%d due now "
                "in this scope (resume to continue; no forced refresh is required)."
                % (hydration, research)
            ),
            "breakdown": breakdown,
        }
    if due_now:
        return {
            "status": "paused",
            "reason": (
                "%d enrichment item(s) are due now but were deferred without a request "
                "(provider cooldown/quota). Resume once the provider is available; "
                "no forced refresh is required." % due_now
            ),
            "breakdown": breakdown,
        }
    if deferred:
        due = " (next due %s)" % deferred_next_due_utc if deferred_next_due_utc else ""
        return {
            "status": "paused",
            "reason": (
                "%d enrichment item(s) deferred by provider cooldown/quota%s; none are due now."
                % (deferred, due)
            ),
            "breakdown": breakdown,
        }
    if all_providers_unavailable:
        return {
            "status": "paused",
            "reason": "Paused while all research providers were unavailable or cooling down.",
            "breakdown": breakdown,
        }
    return {"status": "complete", "reason": "", "breakdown": breakdown}


def snapshot_database(source, target):
    if source.is_file() and source.stat().st_size:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(target)) as dest:
                src.backup(dest)
