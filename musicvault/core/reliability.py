"""Engine reliability diagnostics (v2.2.0).

Three defects are addressed without touching research results:

1. **Hydration stalls are named, not hidden.** A record that is pending with no attempt, a past retry
   stamp, a repeated deferral or an outdated hydration version is classified explicitly. The report
   separates "nothing to do" from "work exists but cannot progress".
2. **Phantom active processes are detectable.** A persisted ``process_runs`` row can claim ``running``
   long after its process died. This module compares that claim with the live process table and, on
   explicit approval, marks a stale run ``abandoned`` in the database — it never kills a process and
   never touches a live run.
3. **Progress is honest.** A percentage with no denominator is ``unknown``, not ``0%``; an ETA without
   measured throughput is ``unknown``, not a guess.

Everything here is read-only unless ``reconcile`` is asked to abandon a proven-dead run.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

from .process import detect_engine_jobs

RELIABILITY_VERSION = "v2.2.0"
DEFAULT_STALL_AFTER_SECONDS = 15 * 60


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    value = now_utc or datetime.now(timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _parse_utc(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def classify_hydration_stall(row: Dict[str, Any], now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Classify one hydration row. Returns a machine code and a human explanation.

    The codes are deliberately distinct: ``pending_never_attempted`` is schedulable work,
    ``past_retry_without_attempt`` suggests a lost queue entry, ``deferral_loop`` suggests the same
    record is being deferred forever, and ``version_mismatch`` means the stored result is stale.
    """
    now = _utc_now(now_utc)
    status = str(row.get("hydration_status") or "pending").strip().lower()
    attempts = int(row.get("hydration_attempts") or 0)
    version = str(row.get("hydration_version") or "")
    track_version = str(row.get("version") or "")
    next_retry = _parse_utc(row.get("next_hydrate_retry_utc"))
    last = _parse_utc(row.get("last_hydrated_utc"))

    if status in ("success", "permanent_unsupported"):
        return {
            "file_id": str(row.get("file_id") or ""),
            "code": "not_stalled",
            "stalled": False,
            "reason": "hydration is terminal",
        }
    if version and track_version and version != track_version:
        return {
            "file_id": str(row.get("file_id") or ""),
            "code": "version_mismatch",
            "stalled": False,
            "reason": f"stored hydration covers version {version[:8]}, file is {track_version[:8]}",
            "remediable": True,
        }
    if attempts == 0 and status in ("pending", "retryable_failure"):
        return {
            "file_id": str(row.get("file_id") or ""),
            "code": "pending_never_attempted",
            "stalled": False,
            "reason": "schedulable first attempt",
            "remediable": True,
        }
    if next_retry and next_retry < now:
        age = int((now - next_retry).total_seconds())
        return {
            "file_id": str(row.get("file_id") or ""),
            "code": "past_retry_without_attempt",
            "stalled": True,
            "reason": f"retry stamp passed {age}s ago and the record has not been attempted",
            "overdue_seconds": age,
            "remediable": True,
        }
    if attempts >= 3 and status == "retryable_failure":
        return {
            "file_id": str(row.get("file_id") or ""),
            "code": "repeated_retryable_failure",
            "stalled": True,
            "reason": f"{attempts} attempts ended retryable; inspect the failure before another run",
            "remediable": False,
        }
    if last and (now - last).total_seconds() > DEFAULT_STALL_AFTER_SECONDS and status == "pending":
        return {
            "file_id": str(row.get("file_id") or ""),
            "code": "idle_pending_stale",
            "stalled": True,
            "reason": "pending record has not been touched for over 15 minutes",
            "remediable": True,
        }
    return {
        "file_id": str(row.get("file_id") or ""),
        "code": "in_progress",
        "stalled": False,
        "reason": "hydration is pending with a current checkpoint",
    }


def hydration_stall_report(
    db: Any,
    *,
    scope: str = "all",
    limit: int = 0,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read-only classification of every non-terminal hydration record in scope."""
    from .library_scope import SCOPE_ALL, membership_sql_roles, normalize_scope

    canonical = normalize_scope(scope, default=SCOPE_ALL)
    roles = membership_sql_roles(canonical)
    quoted_roles = ", ".join(f"'{r}'" for r in roles)
    if canonical == "source":
        scope_sql = (
            "(t.is_live_source = 1 OR EXISTS (SELECT 1 FROM root_membership rm "
            f"WHERE rm.file_id = t.file_id AND LOWER(rm.role) IN ({quoted_roles})))"
        )
    else:
        scope_sql = (
            "EXISTS (SELECT 1 FROM root_membership rm "
            f"WHERE rm.file_id = t.file_id AND LOWER(rm.role) IN ({quoted_roles}))"
        )
    sql = f"""
        SELECT t.file_id, t.name, t.version, t.hydration_status, t.hydration_attempts,
               t.hydration_version, t.last_hydrated_utc, t.next_hydrate_retry_utc,
               t.hydration_error
        FROM tracks t
        WHERE COALESCE(t.quarantined, 0) = 0 AND {scope_sql}
          AND COALESCE(t.hydration_status, 'pending') NOT IN ('success', 'permanent_unsupported')
        ORDER BY t.file_id
    """
    if int(limit or 0) > 0:
        sql += f" LIMIT {int(limit)}"
    with db._get_connection() as conn:
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
    classified = [classify_hydration_stall(row, now_utc) for row in rows]
    by_code: Dict[str, int] = {}
    for item in classified:
        by_code[item["code"]] = by_code.get(item["code"], 0) + 1
    stalled = [item for item in classified if item["stalled"]]
    return {
        "version": RELIABILITY_VERSION,
        "scope": canonical,
        "pending_total": len(rows),
        "stalled_total": len(stalled),
        "by_code": by_code,
        "items": classified,
        "note": (
            "A stalled record is reported, never silently repaired. Re-running the engine resumes from "
            "the checkpoint; no force-refresh is performed here."
        ),
    }


def research_revisit_guard(
    status: str,
    attempts: int,
    *,
    content_version: str = "",
    researched_version: str = "",
    enrichment_due: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """Decide whether stored research should be queried again.

    A terminal record at the current content version is *not* revisited by an ordinary run. Only an
    explicit ``--provider`` enrichment row that is due, a changed content version, a legacy
    zero-attempt terminal status, or an explicit ``--force`` may reopen it.
    """
    st = str(status or "").strip().lower()
    if force:
        return {"revisit": True, "reason": "explicit_force"}
    terminal = st in ("success", "partial", "no_match", "unresolved", "permanent_unsupported")
    if not terminal:
        return {"revisit": True, "reason": "not_terminal"}
    if int(attempts or 0) == 0:
        return {"revisit": True, "reason": "legacy_zero_attempt"}
    if content_version and researched_version and content_version != researched_version:
        return {"revisit": True, "reason": "content_version_changed"}
    if enrichment_due:
        return {"revisit": True, "reason": "enrichment_due"}
    return {"revisit": False, "reason": "terminal_current_evidence"}


def progress_honesty(
    numerator: Optional[int],
    denominator: Optional[int],
    *,
    measured_units_per_second: Optional[float] = None,
) -> Dict[str, Any]:
    """Return a percentage/ETA pair that is ``None`` rather than a fabricated zero."""
    if denominator is None or int(denominator) <= 0:
        return {
            "percent": None,
            "eta_seconds": None,
            "basis": "no_denominator",
            "display": "unknown",
        }
    done = max(0, int(numerator or 0))
    total = int(denominator)
    percent = round(100.0 * min(done, total) / total, 2)
    remaining = max(0, total - done)
    eta = None
    if measured_units_per_second and measured_units_per_second > 0 and remaining:
        eta = int(round(remaining / measured_units_per_second))
    return {
        "percent": percent,
        "eta_seconds": eta,
        "basis": "measured" if eta is not None else "no_throughput_measurement",
        "display": f"{percent:.1f}%",
    }


def _run_state(run: Dict[str, Any]) -> Dict[str, Any]:
    try:
        state = json.loads(run.get("state_json") or "{}")
    except ValueError:
        state = {}
    return state if isinstance(state, dict) else {}


def diagnose_engine_reliability(
    db: Any,
    *,
    now_utc: Optional[datetime] = None,
    job_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    stale_after_seconds: int = DEFAULT_STALL_AFTER_SECONDS,
) -> Dict[str, Any]:
    """Report live jobs, persisted run claims and whether they agree."""
    now = _utc_now(now_utc)
    try:
        with db._get_connection() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM process_runs ORDER BY id DESC").fetchall()]
    except sqlite3.Error:
        rows = []
    engine = detect_engine_jobs(job_reader) if job_reader else detect_engine_jobs()
    live_jobs = engine.get("engine_jobs") or []
    live_pids = {int(job.get("pid")) for job in live_jobs if job.get("pid")}
    runs: List[Dict[str, Any]] = []
    phantom: List[Dict[str, Any]] = []
    for row in rows:
        state = _run_state(row)
        updated = _parse_utc(row.get("updated_utc"))
        age = int((now - updated).total_seconds()) if updated else None
        claimed_running = str(state.get("status") or state.get("phase") or "").lower() in (
            "running",
            "in_progress",
            "active",
        )
        pid = int(state.get("pid") or 0) or None
        alive = bool(pid and pid in live_pids)
        if not pid and engine.get("available"):
            # A run without a recorded PID is alive only while an engine job exists.
            alive = bool(live_jobs)
        stale = bool(claimed_running and not alive and (age is None or age > int(stale_after_seconds)))
        item = {
            "run_id": row.get("id"),
            "phase": row.get("phase"),
            "claimed_running": claimed_running,
            "pid": pid,
            "process_alive": alive,
            "age_seconds": age,
            "phantom": stale,
            "updated_utc": row.get("updated_utc"),
        }
        runs.append(item)
        if stale:
            phantom.append(item)
    return {
        "version": RELIABILITY_VERSION,
        "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "process_table": {
            "available": bool(engine.get("available")),
            "status": engine.get("status"),
            "engine_jobs": live_jobs,
            "tmux_sessions": engine.get("tmux_sessions") or [],
            "reason": engine.get("reason", ""),
        },
        "runs": runs,
        "phantom_runs": phantom,
        "hydration": hydration_stall_report(db, now_utc=now),
        "honest_reporting": {
            "phantom_run_count": len(phantom),
            "live_job_count": len(live_jobs),
            "note": (
                "A persisted run is abandoned only by an explicit reconcile after the process table "
                "proves it dead; a live job is never touched."
            ),
        },
    }


def reconcile_phantom_runs(
    db: Any,
    *,
    run_ids: Sequence[int],
    journal_path: Any = None,
    now_utc: Optional[datetime] = None,
    job_reader: Optional[Callable[[], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Mark proven-dead, explicitly selected runs ``abandoned``.

    Refuses when the process table is unreadable (state unknown), when a selected run still has a live
    process, or when no journal path is supplied. No process is signalled, no file is moved and no
    research row is changed.
    """
    from pathlib import Path

    now = _utc_now(now_utc)
    if journal_path is None:
        return {"version": RELIABILITY_VERSION, "status": "refused", "reason": "journal path required"}
    diagnostic = diagnose_engine_reliability(db, now_utc=now, job_reader=job_reader)
    if not diagnostic["process_table"]["available"]:
        return {
            "version": RELIABILITY_VERSION,
            "status": "refused",
            "reason": "process table is unreadable, so a run cannot be proven dead",
        }
    phantom_ids = {int(item["run_id"]) for item in diagnostic["phantom_runs"]}
    requested = [int(r) for r in run_ids]
    not_phantom = [r for r in requested if r not in phantom_ids]
    if not_phantom:
        return {
            "version": RELIABILITY_VERSION,
            "status": "refused",
            "reason": "selected runs are not proven dead",
            "not_phantom": not_phantom,
        }
    journal = Path(journal_path)
    journal.parent.mkdir(parents=True, exist_ok=True)
    abandoned: List[Dict[str, Any]] = []
    for run_id in requested:
        with db._get_connection() as conn:
            row = conn.execute("SELECT * FROM process_runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                continue
            state = _run_state(dict(row))
            state["status"] = "abandoned"
            state["abandoned_reason"] = "process table proved the run's process is not alive"
            state["abandoned_utc"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "UPDATE process_runs SET state_json = ?, updated_utc = ? WHERE id = ?",
                (json.dumps(state, sort_keys=True), state["abandoned_utc"], run_id),
            )
            conn.execute(
                "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                ("PROCESS_RUN_ABANDONED", None, json.dumps({"run_id": run_id, "reason": state["abandoned_reason"]}), state["abandoned_utc"]),
            )
        record = {"run_id": run_id, "status": "abandoned", "utc": state["abandoned_utc"]}
        abandoned.append(record)
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "abandon_phantom_run", **record}, sort_keys=True) + "\n")
    return {
        "version": RELIABILITY_VERSION,
        "status": "completed",
        "abandoned": abandoned,
        "journal": str(journal),
        "live_processes_signalled": 0,
    }
