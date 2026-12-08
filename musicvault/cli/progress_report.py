"""Read-only live progress monitor (v2.1.7.3).

``musicvault progress`` answers "what is the engine doing right now?" without taking the writer
lock, without contacting a provider and without writing a single row:

* it opens the database through a ``mode=ro`` SQLite URI, so a write is impossible even by mistake;
* it never calls ``database_lock``, which is what lets it run while an engine process holds it;
* every value it cannot measure is reported as ``unknown`` instead of ``0``, because "not measured"
  and "measured zero" are different answers.

The numbers come from persisted engine evidence only: ``process_runs`` (phase, epoch, telemetry),
``process_work`` (this epoch's checkpoints), ``acoustic_analyses`` (coverage, confidence yields,
bytes and analysis time), ``provider_operational_state`` (cooldowns) and the shared research work
breakdown. Nothing here is a forecast of provider behaviour.
"""
from __future__ import annotations

import json
import sys
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import __version__
from ..config import Config
from ..core.live_progress import read_live_operations, render_live_operations
from ..db import Database
from .formatting import export_safe_json, get_terminal_width

PROGRESS_SCHEMA = "v2.1.7.3_progress"
ACTIVE_PHASES = ("inventory", "hydration", "acoustic", "research", "preview", "apply")


def _parse_utc(value: Any) -> Optional[datetime]:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _age_seconds(value: Any, now: datetime) -> Optional[float]:
    parsed = _parse_utc(value)
    if parsed is None:
        return None
    return max(0.0, (now - parsed).total_seconds())


def _duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _percent(numerator: Any, denominator: Any) -> Optional[float]:
    try:
        num = float(numerator or 0)
        den = float(denominator or 0)
    except (TypeError, ValueError):
        return None
    if den <= 0:
        return None
    return round(100.0 * num / den, 1)


def _mib(value: Any) -> str:
    try:
        return f"{float(value or 0) / (1024 * 1024):.1f} MiB"
    except (TypeError, ValueError):
        return "unknown"


def _process_snapshot(conn, now: datetime) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT id, phase, state_json, updated_utc FROM process_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return {
            "available": False,
            "run_id": None,
            "phase": "",
            "epoch": None,
            "updated_utc": "",
            "since_update_seconds": None,
            "stage_elapsed_seconds": None,
            "epoch_inspected": None,
            "actual_attempts": None,
            "telemetry": {},
        }
    state: Dict[str, Any] = {}
    try:
        loaded = json.loads(row["state_json"] or "{}")
        if isinstance(loaded, dict):
            state = loaded
    except ValueError:
        state = {}
    telemetry = (state.get("telemetry") or {}).get("research") or {}
    epoch = state.get("epoch")
    inspected: Optional[int] = None
    if epoch is not None:
        counted = conn.execute(
            "SELECT COUNT(*) FROM process_work WHERE run_id=? AND researched=?",
            (int(row["id"]), int(epoch)),
        ).fetchone()
        inspected = int(counted[0] or 0) if counted else None
    started = telemetry.get("started_utc") or ""
    stage_elapsed = _age_seconds(started, now) if started else None
    if telemetry.get("elapsed_seconds") not in (None, ""):
        try:
            stage_elapsed = float(telemetry["elapsed_seconds"])
        except (TypeError, ValueError):
            pass
    return {
        "available": True,
        "run_id": int(row["id"]),
        "phase": str(row["phase"] or ""),
        "epoch": int(epoch) if epoch is not None else None,
        "scope": str(telemetry.get("scope") or state.get("scope") or ""),
        "updated_utc": str(row["updated_utc"] or ""),
        "since_update_seconds": _age_seconds(row["updated_utc"], now),
        "stage_started_utc": str(started or ""),
        "stage_elapsed_seconds": stage_elapsed,
        "epoch_inspected": inspected,
        "actual_attempts": telemetry.get("attempts"),
        "telemetry": telemetry,
    }


def _acoustic_snapshot(conn, process: Dict[str, Any], epoch: Optional[int]) -> Dict[str, Any]:
    from ..core.acoustic import ACOUSTIC_ANALYZER_VERSION

    row = conn.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
               SUM(CASE WHEN status = 'completed' AND analyzer_version = ? THEN 1 ELSE 0 END) AS current_analyzer,
               SUM(CASE WHEN status = 'completed' AND COALESCE(analyzer_version, '') != ? THEN 1 ELSE 0 END) AS older_analyzer,
               SUM(CASE WHEN status != 'completed' THEN 1 ELSE 0 END) AS failed,
               SUM(CASE WHEN bpm_confidence IN ('HIGH', 'MEDIUM') THEN 1 ELSE 0 END) AS bpm_accepted,
               SUM(CASE WHEN key_confidence IN ('HIGH', 'MEDIUM') THEN 1 ELSE 0 END) AS key_accepted,
               SUM(CASE WHEN TRIM(COALESCE(bpm_reason, '')) != '' THEN 1 ELSE 0 END) AS bpm_reasoned,
               SUM(CASE WHEN TRIM(COALESCE(key_reason, '')) != '' THEN 1 ELSE 0 END) AS key_reasoned,
               COALESCE(SUM(bytes_transferred), 0) AS bytes,
               COALESCE(SUM(hydration_bytes), 0) AS hydration_bytes,
               COALESCE(SUM(range_requests), 0) AS range_requests,
               COALESCE(SUM(analysis_ms), 0) AS analysis_ms,
               MAX(NULLIF(analyzed_utc, '')) AS last_utc
        FROM acoustic_analyses
        """,
        (ACOUSTIC_ANALYZER_VERSION, ACOUSTIC_ANALYZER_VERSION),
    ).fetchone()
    total = int(row["total"] or 0)
    library_total = int(conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] or 0)
    missing = max(0, library_total - total)
    completed = int(row["completed"] or 0)
    bpm_accepted = int(row["bpm_accepted"] or 0)
    key_accepted = int(row["key_accepted"] or 0)
    analysis_ms = float(row["analysis_ms"] or 0.0)
    bytes_total = int(row["bytes"] or 0)
    pending: Optional[int] = None
    if process.get("run_id") is not None and epoch is not None:
        counted = conn.execute(
            "SELECT COUNT(*) FROM process_work WHERE run_id=? AND COALESCE(acoustic_done, 0) < ?",
            (process["run_id"], epoch),
        ).fetchone()
        pending = int(counted[0] or 0) if counted else None
    return {
        "analyses_total": total,
        "completed": completed,
        "current_analyzer": int(row["current_analyzer"] or 0),
        "older_analyzer": int(row["older_analyzer"] or 0),
        "failed": int(row["failed"] or 0),
        "library_total": library_total,
        "missing_evidence": missing,
        "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        "categories_reconcile": (int(row["current_analyzer"] or 0) + int(row["older_analyzer"] or 0) + int(row["failed"] or 0)) == total,
        "bpm_yield_percent": _percent(bpm_accepted, completed),
        "key_yield_percent": _percent(key_accepted, completed),
        "bpm_review_percent": _percent(int(row["bpm_reasoned"] or 0), completed),
        "key_review_percent": _percent(int(row["key_reasoned"] or 0), completed),
        "pending_in_run": pending,
        "bytes_read": bytes_total,
        "hydration_bytes": int(row["hydration_bytes"] or 0),
        "range_requests": int(row["range_requests"] or 0),
        "analysis_seconds": round(analysis_ms / 1000.0, 3),
        "average_analysis_ms": (
            round(analysis_ms / completed, 1) if completed else None
        ),
        "bytes_per_second": (
            round(bytes_total / (analysis_ms / 1000.0), 1) if analysis_ms > 0 else None
        ),
        "last_analysis_utc": str(row["last_utc"] or ""),
        "budget": "unknown",
    }


def collect_progress(
    db: Database,
    config: Config,
    *,
    now_utc: Optional[datetime] = None,
    engine: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Collect one read-only progress snapshot. Zero provider calls, zero writes."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if engine is None:
        from ..core.process import detect_engine_jobs

        engine = detect_engine_jobs()

    with db._get_connection() as conn:
        process = _process_snapshot(conn, now)
        acoustic = _acoustic_snapshot(conn, process, process.get("epoch"))

    work = db.get_research_work_breakdown(scope="all", now_utc=now)
    queue = db.get_research_queue_diagnostics(now_utc=now, scope="all")
    providers = db.get_all_provider_operational_states(now_utc=now, active_only=False)

    active_jobs = engine.get("engine_jobs") or []
    active = bool(engine.get("available") and active_jobs) and (
        not process.get("available") or process.get("phase") in ACTIVE_PHASES
    )
    totals = work["totals"]
    due = int(totals["pending_due"]) + int(totals["legacy_zero_attempt"])
    future = int(totals["deferred_future"])

    research_eta: Optional[float] = None
    eta_basis = "unknown"
    attempts = process.get("actual_attempts")
    stage_elapsed = process.get("stage_elapsed_seconds")
    try:
        attempt_count = int(attempts or 0)
    except (TypeError, ValueError):
        attempt_count = 0
    if (
        active
        and process.get("phase") == "research"
        and attempt_count > 0
        and stage_elapsed
        and due > 0
    ):
        research_eta = round(float(stage_elapsed) * due / attempt_count, 1)
        eta_basis = "measured this run (attempts per elapsed second)"

    acoustic_eta: Optional[float] = None
    if acoustic.get("pending_in_run") and acoustic.get("average_analysis_ms"):
        acoustic_eta = round(
            float(acoustic["pending_in_run"]) * float(acoustic["average_analysis_ms"]) / 1000.0, 1
        )

    cooldowns: Dict[str, Dict[str, Any]] = {
        family: {
            "cooldown_until_utc": str(info.get("cooldown_until_utc") or ""),
            "remaining_seconds": info.get("remaining_cooldown_seconds", 0),
            "last_status": str(info.get("last_status") or ""),
            "reason": str(info.get("reason") or ""),
        }
        for family, info in sorted(providers.items())
        if info.get("cooldown_active") or info.get("last_status")
    }

    return {
        "schema": PROGRESS_SCHEMA,
        "version": __version__,
        "as_of_utc": now.isoformat(),
        "read_only": True,
        "lock_held": False,
        "engine": {
            "status": engine.get("status", "unknown"),
            "active": active,
            "jobs": active_jobs,
            "process_table_available": engine.get("available", False),
            "reason": engine.get("reason", ""),
        },
        "process": process,
        "research": {
            "scope": work["scope"],
            "totals": totals,
            "roots": work["roots"],
            "overlap_records": work["overlap_records"],
            "due_now": due,
            "future_deferrals": future,
            "legacy_zero_attempt": int(totals["legacy_zero_attempt"]),
            "terminal_complete": int(totals["terminal_complete"]),
            "research_eligible": int(totals["research_eligible"]),
            "work_remaining": int(totals["work_remaining"]),
            "next_retry_utc": work.get("next_retry_utc") or queue.get("earliest_next_retry_utc") or "",
            "exhausted": int(totals["exhausted"]),
            "blocked": int(totals["blocked"]),
        },
        "acoustic": acoustic,
        "eta": {
            "research_seconds": research_eta,
            "research_basis": eta_basis,
            "acoustic_seconds": acoustic_eta,
            "acoustic_basis": (
                "measured average analysis time per completed track" if acoustic_eta else "unknown"
            ),
        },
        "providers": cooldowns,
        "unknowns": [
            name
            for name, value in (
                ("process", process if process.get("available") else None),
                ("transfer_budget", None),
                ("research_eta", research_eta),
                ("acoustic_eta", acoustic_eta),
            )
            if not value
        ],
    }


def _join(parts: List[str]) -> str:
    return " | ".join(part for part in parts if part)


def render_progress(
    snapshot: Dict[str, Any],
    width: int = 0,
    live: Optional[Dict[str, Any]] = None,
) -> str:
    """Compact, terminal-friendly rendering. Unknown is printed as ``unknown``, never ``0``."""
    limit = width or min(get_terminal_width(), 100)
    process = snapshot.get("process") or {}
    research = snapshot.get("research") or {}
    acoustic = snapshot.get("acoustic") or {}
    eta = snapshot.get("eta") or {}
    engine = snapshot.get("engine") or {}
    totals = research.get("totals") or {}
    roots = research.get("roots") or {}

    job_list = engine.get("jobs") or []
    pids = ", ".join(str(job.get("pid")) for job in job_list if job.get("pid")) or "unknown"
    active = bool(engine.get("active"))
    run_label = (
        f"#{process['run_id']} {process.get('phase') or 'unknown'} (epoch {process.get('epoch')})"
        if process.get("available")
        else "unknown"
    )
    if engine.get("status") == "unknown":
        state = "unknown (process table unavailable)"
    elif active:
        state = f"active (pid {pids})"
    else:
        state = "idle (no live engine job)"

    inspected = process.get("epoch_inspected")
    attempts = process.get("actual_attempts")
    terminal = int(totals.get("terminal_complete") or 0)
    eligible = int(totals.get("research_eligible") or 0)
    completion = _percent(terminal, eligible)
    remaining = int(totals.get("work_remaining") or 0)
    due = int(research.get("due_now") or 0)
    future = int(research.get("future_deferrals") or 0)

    next_retry = research.get("next_retry_utc") or ""
    cooldowns = snapshot.get("providers") or {}
    cooldown_parts = []
    for family, info in cooldowns.items():
        if info.get("cooldown_until_utc"):
            cooldown_parts.append(
                f"{family} until {info['cooldown_until_utc']} ({int(info.get('remaining_seconds') or 0)}s)"
            )
        elif info.get("last_status"):
            cooldown_parts.append(f"{family} {info['last_status']}")
    if not cooldown_parts:
        cooldown_parts.append("none reported")

    root_parts = []
    for name in ("source", "vault"):
        entry = roots.get(name) or {}
        # 0 of 0 is not 0%: a root with no eligible record has no measurable completion.
        pct = entry.get("completion_percent") if entry.get("research_eligible") else None
        root_parts.append(
            f"{name} {entry.get('terminal_complete', 0)}/{entry.get('research_eligible', 0)}"
            f" ({pct if pct is not None else 'unknown'}%)"
        )

    bpm_yield = acoustic.get("bpm_yield_percent")
    key_yield = acoustic.get("key_yield_percent")

    lines = []
    if live is not None:
        lines.extend(render_live_operations(live).splitlines())
        lines.append("")
    lines.extend([
        f"MusicVault {snapshot.get('version', '')} — progress (read-only, no lock, 0 network calls)",
        f"  Engine:     {state}",
        f"  Run:        {run_label}",
        (
            "  Stage:      "
            + _join(
                [
                    f"phase {process.get('phase') or 'unknown'}" if process.get("available") else "phase unknown",
                    f"elapsed {_duration(process.get('stage_elapsed_seconds'))}",
                    f"last update {_duration(process.get('since_update_seconds'))} ago",
                ]
            )
        ),
        f"  Research:   inspected {inspected if inspected is not None else 'unknown'}"
        f" | attempts {attempts if attempts is not None else 'unknown'}"
        f" | terminal {terminal}/{eligible} ({completion if completion is not None else 'unknown'}%)",
        (
            "  Work:       "
            + _join(
                [
                    f"due {due}",
                    f"zero-attempt {research.get('legacy_zero_attempt', 0)}",
                    f"future {future}",
                    f"exhausted {research.get('exhausted', 0)}",
                    f"blocked {research.get('blocked', 0)}",
                    f"remaining {remaining}",
                ]
            )
        ),
        f"  Next retry: {next_retry or 'none (nothing waiting on a future deadline)'}",
        (
            "  Acoustic:   "
            + _join(
                [
                    f"current {acoustic.get('current_analyzer', 0)}",
                    f"older {acoustic.get('older_analyzer', 0)}",
                    f"failed {acoustic.get('failed', 0)}",
                    f"missing {acoustic.get('missing_evidence', 0)}",
                    f"library {acoustic.get('library_total', 0)}",
                    f"pending {acoustic.get('pending_in_run') if acoustic.get('pending_in_run') is not None else 'unknown'}",
                    f"bpm {bpm_yield if bpm_yield is not None else 'unknown'}%",
                    f"key {key_yield if key_yield is not None else 'unknown'}%",
                ]
            )
        ),
        (
            "  Transfer:   "
            + _join(
                [
                    f"{_mib(acoustic.get('bytes_read'))} read",
                    f"budget {acoustic.get('budget', 'unknown')}",
                    f"{acoustic.get('average_analysis_ms') if acoustic.get('average_analysis_ms') is not None else 'unknown'} ms/track",
                    f"ranges {acoustic.get('range_requests', 0)}",
                ]
            )
        ),
        (
            "  ETA:        "
            + _join(
                [
                    f"research {_duration(eta.get('research_seconds'))} ({eta.get('research_basis', 'unknown')})",
                    f"acoustic {_duration(eta.get('acoustic_seconds'))} ({eta.get('acoustic_basis', 'unknown')})",
                ]
            )
        ),
        f"  Roots:      {' | '.join(root_parts)}",
        f"  Providers:  {'; '.join(cooldown_parts)}",
        f"  Unknown:    {', '.join(snapshot.get('unknowns') or []) or 'none'}",
        f"  As of:      {snapshot.get('as_of_utc', '')}",
    ])
    # Wrap instead of clipping: a measured value must never disappear because a terminal is
    # narrow. A zero width keeps the lines intact.
    if not limit:
        return "\n".join(lines)
    rendered: List[str] = []
    for line in lines:
        if len(line) <= limit:
            rendered.append(line)
            continue
        rendered.extend(
            textwrap.wrap(
                line,
                width=limit,
                subsequent_indent="    ",
                break_long_words=False,
                break_on_hyphens=False,
            )
            or [line]
        )
    return "\n".join(rendered)


def run_progress(
    config: Config,
    db: Optional[Database],
    *,
    once: bool = False,
    watch: bool = False,
    interval: float = 2.0,
    width: int = 0,
    export_json: Optional[Path] = None,
    live: bool = False,
    stop_when_idle: bool = False,
) -> int:
    """Print one snapshot, or refresh it until interrupted. Never takes the writer lock.

    ``live=True`` adds the shared live-operation block (operation, stage, current track/provider,
    processed/total, rate, ETA, retries/rate-limits/timeouts, stalled flag) read from the progress
    records written by the running engine. Reading them opens no database connection at all, so the
    monitor can run beside a write-locked engine and can never mutate the library.

    ``stop_when_idle=True`` ends a live watch once no operation reports as active, which is what the
    interactive menu uses instead of an endless refresh.
    """
    interactive = bool(watch) or (not once and sys.stdout.isatty())
    live_report = read_live_operations(config) if live else None
    has_database = Path(config.db_path).exists()
    if live and not has_database and db is None:
        # Live monitoring is valid before the first scan: there is simply no database snapshot yet.
        pass
    elif not has_database and db is None:
        print("[!] No local database yet: progress is unknown until an inventory scan has run.")
        return 1
    try:
        while True:
            live_report = read_live_operations(config) if live else None
            if has_database and db is not None:
                snapshot = collect_progress(db, config)
                rendered = render_progress(snapshot, width=width, live=live_report)
                payload: Any = (
                    {"live": live_report, "snapshot": snapshot} if live else snapshot
                )
            else:
                rendered = render_live_operations(live_report or {}, width=width)
                # Keep the machine-readable shape identical with and without a database.
                payload = (
                    {"live": live_report or {}, "snapshot": None}
                    if live
                    else (live_report or {})
                )
            if interactive:
                sys.stdout.write("\033[H\033[2J")
            print(rendered, flush=True)
            if export_json:
                path = export_safe_json(export_json, payload, config.known_secrets())
                print(f"[✓] Exported progress snapshot to {path}")
            if not interactive:
                break
            if stop_when_idle and int((live_report or {}).get("active") or 0) == 0:
                break
            time.sleep(max(0.5, float(interval)))
    except KeyboardInterrupt:
        return 0
    return 0
