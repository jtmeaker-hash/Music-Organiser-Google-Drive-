"""v2.2.3 master-plan lifecycle: one approval, automatic internal batches.

A *master* plan is the unit the operator reviews and approves once: every proposed Drive move or
every proposed Sheet cell write. Execution still happens in small internal batches (25 Drive files,
50 Sheet rows), but the operator is not asked to approve each batch again.

This module owns the parts every master workflow shares, so the parent-move and Sheet-write engines
cannot drift apart:

* a canonical digest over the exact approved plan (callers keep their own payload);
* a durable master journal in ``rollback_manifests`` plus an optional JSON mirror;
* resumable item selection that never blindly retries an unknown transport outcome;
* protection against duplicate and concurrent execution of the same approved plan;
* live progress accounting with throughput, ETA and an explicit "no phantom run" heartbeat.

Safety rules encoded here (not in the individual workflows):

* an item that reached ``unknown_needs_reconcile`` or was interrupted mid-attempt is never retried;
* an already ``applied``/``moved`` item is never executed twice;
* a finished journal for the same digest is refused unless it is genuinely resumable;
* a stale process record is reported as stale, never as active work.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..db_lock import database_lock

MASTER_PARENT_JOURNAL_KIND = "drive_master_parent_execution"
MASTER_PARENT_ROLLBACK_KIND = "drive_master_parent_rollback"
MASTER_SHEETS_JOURNAL_KIND = "sheets_master_write_execution"
MASTER_SHEETS_ROLLBACK_KIND = "sheets_master_write_rollback"
MASTER_SUBGENRE_JOURNAL_KIND = "subgenre_move_execution"

# Completed successfully.
SUCCESS_STATES = frozenset({"moved", "already_correct", "applied", "written", "no_change"})
# Finished without success; a resumed run must not silently re-attempt these.
FAILED_STATES = frozenset({"failed", "conflict", "stale_plan", "held_recheck"})
# An outcome the engine cannot prove. Reconciliation only: never a second mutation attempt.
UNSAFE_STATES = frozenset({"in_progress", "unknown_needs_reconcile"})
SKIPPED_STATES = frozenset({"skipped", "not_applicable", "drift_held", "already_applied"})
TERMINAL_STATES = SUCCESS_STATES | FAILED_STATES | UNSAFE_STATES | SKIPPED_STATES

DEFAULT_BATCH_SIZE = 25
SHEET_BATCH_SIZE = 50
STALE_RUN_SECONDS = 900
PROGRESS_COMPLETION_WINDOW = 50


def utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def parse_utc(value: Any) -> Optional[datetime]:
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


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_digest(kind: str, payload: Mapping[str, Any]) -> str:
    blob = canonical_json({"kind": str(kind), "payload": payload})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def master_manifest_id(kind: str, plan_sha256: str) -> str:
    return f"{str(kind)}_{str(plan_sha256 or '')[:12]}"


def chunked(items: Sequence[Any], size: int) -> Iterator[List[Any]]:
    step = max(1, int(size))
    for start in range(0, len(items), step):
        yield list(items[start : start + step])


def load_journal(db: Any, manifest_id: str) -> Dict[str, Any]:
    try:
        return dict(db.get_rollback_manifest(str(manifest_id or "")) or {})
    except Exception:
        return {}


def save_journal(
    db: Any,
    manifest_id: str,
    journal: Dict[str, Any],
    journal_path: Optional[Path] = None,
) -> None:
    now = utc_iso()
    journal["heartbeat_utc"] = now
    journal["updated_utc"] = now
    db.save_rollback_manifest(str(manifest_id), str(journal.get("status") or "planned"), journal)
    if journal_path is not None:
        path = Path(journal_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(journal, indent=2, ensure_ascii=False), encoding="utf-8")


def journal_age_seconds(journal: Mapping[str, Any], now: Optional[datetime] = None) -> Optional[float]:
    stamp = parse_utc(journal.get("heartbeat_utc") or journal.get("updated_utc"))
    if stamp is None:
        return None
    return max(0.0, ((now or datetime.now(timezone.utc)) - stamp).total_seconds())


def journal_is_stale(journal: Mapping[str, Any], *, seconds: int = STALE_RUN_SECONDS) -> bool:
    age = journal_age_seconds(journal)
    return age is None or age > seconds


def journal_is_actively_running(journal: Mapping[str, Any], *, seconds: int = STALE_RUN_SECONDS) -> bool:
    """A recorded run is *active* only while its heartbeat is fresh. Stale records are not active."""
    return str(journal.get("status") or "") in ("in_progress", "running") and not journal_is_stale(
        journal, seconds=seconds
    )


def item_records(journal: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    items = journal.get("items") or {}
    return {str(k): dict(v or {}) for k, v in items.items()} if isinstance(items, dict) else {}


def select_resumable(
    journal: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    *,
    id_key: str = "file_id",
) -> Dict[str, Any]:
    """Split the approved plan into work that may still run and work that must not be re-attempted.

    Terminal successes and failures are skipped. ``in_progress``/``unknown_needs_reconcile`` are
    *not* retried: they are reported as needing reconciliation, because the engine cannot prove
    whether the mutation reached the remote service.
    """
    prior = item_records(journal)
    pending: List[Mapping[str, Any]] = []
    settled: List[Dict[str, Any]] = []
    unsafe: List[Dict[str, Any]] = []
    for item in items:
        key = str(item.get(id_key) or "")
        record = prior.get(key) or {}
        state = str(record.get("state") or "")
        if state in SUCCESS_STATES or state in SKIPPED_STATES:
            settled.append({"file_id": key, "state": state, "reason": "already_settled"})
        elif state in FAILED_STATES:
            settled.append({"file_id": key, "state": state, "reason": "finished_without_success"})
        elif state in UNSAFE_STATES:
            unsafe.append({"file_id": key, "state": state, "reason": "needs_reconciliation"})
        else:
            pending.append(item)
    return {"pending": pending, "settled": settled, "needs_reconcile": unsafe}


def summarize_items(journal: Mapping[str, Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for record in item_records(journal).values():
        state = str(record.get("state") or "planned")
        counts[state] = counts.get(state, 0) + 1
    return dict(sorted(counts.items()))


class MasterProgress:
    """Small, serialisable progress model shared by the master executors.

    ``snapshot()`` is the machine-readable export. It distinguishes real work from blocked network
    calls and from a stale process record via ``activity``.
    """

    def __init__(
        self,
        *,
        total: int,
        operation: str,
        batch_size: int,
        started_utc: Optional[str] = None,
    ):
        self.total = max(0, int(total))
        self.operation = str(operation or "")
        self.batch_size = max(1, int(batch_size))
        self.started_utc = str(started_utc or utc_iso())
        self.current_item = ""
        self.current_provider = ""
        self.current_batch = 0
        self.batch_total = (self.total + self.batch_size - 1) // self.batch_size
        self.moved = 0
        self.held = 0
        self.failed = 0
        self.skipped = 0
        self.completed = 0
        self.last_success_utc = ""
        self.last_activity_utc = self.started_utc
        self.completions: List[float] = []
        self.phase = "running"
        self.blocked_reason = ""
        self.resume_available = False

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def begin_batch(self, index: int) -> None:
        self.current_batch = max(1, int(index))
        self.last_activity_utc = utc_iso()

    def begin_item(self, label: str, *, provider: str = "") -> None:
        self.current_item = str(label or "")
        self.current_provider = str(provider or "")
        self.last_activity_utc = utc_iso()

    def blocked(self, reason: str) -> None:
        self.blocked_reason = str(reason or "")
        self.phase = "blocked_network"
        self.last_activity_utc = utc_iso()

    def unblocked(self) -> None:
        self.blocked_reason = ""
        self.phase = "running"
        self.last_activity_utc = utc_iso()

    def record(self, activity: str) -> None:
        """Record one finished item: ``moved``, ``held``, ``failed``, ``skipped``."""
        self.completed = min(self.total, self.completed + 1)
        if activity == "moved":
            self.moved += 1
            self.last_success_utc = utc_iso()
        elif activity == "failed":
            self.failed += 1
        elif activity == "skipped":
            self.skipped += 1
        else:
            self.held += 1
        self.completions.append(self._now().timestamp())
        self.completions = self.completions[-PROGRESS_COMPLETION_WINDOW:]
        self.last_activity_utc = utc_iso()

    def finish(self, status: str) -> None:
        self.phase = status
        self.current_item = ""
        self.current_provider = ""
        self.last_activity_utc = utc_iso()

    def throughput_per_minute(self) -> Optional[float]:
        if self.completed <= 0:
            return None
        if len(self.completions) >= 2:
            span = self.completions[-1] - self.completions[0]
            if span >= 0.5:
                return round(60.0 * (len(self.completions) - 1) / span, 2)
        elapsed = self.elapsed_seconds()
        if elapsed < 0.25:
            return None
        return round(60.0 * self.completed / elapsed, 2)

    def eta_seconds(self) -> Optional[float]:
        rate = self.throughput_per_minute()
        remaining = max(0, self.total - self.completed)
        if not rate or remaining <= 0:
            return 0.0 if remaining <= 0 else None
        return round(60.0 * remaining / rate, 1)

    def elapsed_seconds(self) -> float:
        started = parse_utc(self.started_utc)
        if started is None:
            return 0.0
        return max(0.0, (self._now() - started).total_seconds())

    def snapshot(self, *, stale_after: int = STALE_RUN_SECONDS) -> Dict[str, Any]:
        now = self._now()
        age = max(0.0, (now - (parse_utc(self.last_activity_utc) or now)).total_seconds())
        if self.phase == "blocked_network":
            activity = "blocked_network"
        elif self.phase in ("applied", "partial", "failed", "noop", "resumed"):
            activity = "finished"
        elif age > stale_after:
            activity = "stale"
        else:
            activity = "active"
        return {
            "schema": "musicvault.master_progress.v1",
            "operation": self.operation,
            "phase": self.phase,
            "activity": activity,
            "current_item": self.current_item,
            "current_provider": self.current_provider,
            "current_batch": self.current_batch,
            "batch_total": self.batch_total,
            "batch_size": self.batch_size,
            "completed": self.completed,
            "total": self.total,
            "moved": self.moved,
            "held": self.held,
            "failed": self.failed,
            "skipped": self.skipped,
            "elapsed_seconds": round(self.elapsed_seconds(), 2),
            "throughput_per_minute": self.throughput_per_minute(),
            "eta_seconds": self.eta_seconds(),
            "last_success_utc": self.last_success_utc,
            "last_activity_utc": self.last_activity_utc,
            "last_activity_age_seconds": round(age, 1),
            "blocked_reason": self.blocked_reason,
            "resume_available": bool(self.resume_available),
        }

    @classmethod
    def from_journal(cls, journal: Mapping[str, Any]) -> "MasterProgress":
        raw = dict(journal.get("progress") or {})
        progress = cls(
            total=int(raw.get("total") or len(item_records(journal))),
            operation=str(raw.get("operation") or journal.get("kind") or ""),
            batch_size=int(raw.get("batch_size") or DEFAULT_BATCH_SIZE),
            started_utc=str(raw.get("started_utc") or journal.get("created_utc") or ""),
        )
        progress.current_item = str(raw.get("current_item") or "")
        progress.current_provider = str(raw.get("current_provider") or "")
        progress.current_batch = int(raw.get("current_batch") or 0)
        progress.batch_total = int(raw.get("batch_total") or progress.batch_total)
        progress.moved = int(raw.get("moved") or 0)
        progress.held = int(raw.get("held") or 0)
        progress.failed = int(raw.get("failed") or 0)
        progress.skipped = int(raw.get("skipped") or 0)
        progress.completed = int(raw.get("completed") or 0)
        progress.last_success_utc = str(raw.get("last_success_utc") or "")
        progress.last_activity_utc = str(raw.get("last_activity_utc") or journal.get("updated_utc") or "")
        progress.phase = str(raw.get("phase") or journal.get("status") or "running")
        progress.blocked_reason = str(raw.get("blocked_reason") or "")
        progress.resume_available = bool(raw.get("resume_available"))
        return progress


def journal_progress(journal: Mapping[str, Any]) -> Dict[str, Any]:
    """Progress for a journal, preferring the persisted snapshot and never inventing activity."""
    raw = journal.get("progress")
    if isinstance(raw, Mapping) and raw.get("schema"):
        snapshot = dict(raw)
        age = journal_age_seconds(journal)
        if str(journal.get("status") or "") not in ("in_progress", "running", "planned"):
            snapshot["activity"] = "finished"
        elif age is None or age > STALE_RUN_SECONDS:
            snapshot["activity"] = "stale"
        return snapshot
    progress = MasterProgress.from_journal(journal)
    counts = summarize_items(journal)
    progress.moved = sum(counts.get(state, 0) for state in SUCCESS_STATES)
    progress.failed = sum(counts.get(state, 0) for state in FAILED_STATES)
    progress.held = sum(counts.get(state, 0) for state in UNSAFE_STATES)
    progress.skipped = sum(counts.get(state, 0) for state in SKIPPED_STATES)
    progress.completed = progress.moved + progress.failed + progress.held + progress.skipped
    return progress.snapshot()


@contextmanager
def master_execution_lock(
    config: Any,
    *,
    journal: Mapping[str, Any],
    db: Any = None,
    seconds: int = STALE_RUN_SECONDS,
) -> Iterator[None]:
    """Hold the shared writer lock for the whole master run.

    The lock, not a timestamp, is what proves exclusivity: a second process cannot acquire it, so
    two conflicting runs can never interleave. A journal left ``in_progress`` by an interrupted
    run is therefore resumable immediately (the operator pressed Ctrl+C), while a genuinely
    concurrent run is refused by the lock itself. ``journal_is_actively_running`` remains available
    for diagnostics and is deliberately not used to block a resume.
    """
    try:
        with database_lock(Path(config.db_path)):
            yield
    except RuntimeError as exc:
        if "database lock" in str(exc):
            raise RuntimeError(
                "Refusing master execution: another MusicVault process holds the database lock "
                "(concurrent conflicting run)."
            ) from exc
        raise


def journal_status_for_counts(counts: Mapping[str, int], *, executed: int, unresolved: int) -> str:
    if executed and unresolved:
        return "partial"
    if executed:
        return "applied"
    if unresolved:
        return "failed"
    return "noop"


def merge_item_states(
    journal: Dict[str, Any],
    records: Iterable[Mapping[str, Any]],
    *,
    name_key: str = "name",
) -> None:
    items = journal.setdefault("items", {})
    for record in records:
        fid = str(record.get("file_id") or "")
        if not fid:
            continue
        merged = dict(items.get(fid) or {})
        merged.update({k: v for k, v in dict(record).items() if v is not None})
        merged.setdefault(name_key, str(record.get(name_key) or ""))
        items[fid] = merged


def totals_from_journal(journal: Mapping[str, Any]) -> Dict[str, int]:
    counts = summarize_items(journal)
    return {
        "items": len(item_records(journal)),
        "moved": sum(counts.get(s, 0) for s in ("moved",)),
        "already_correct": counts.get("already_correct", 0),
        "applied": counts.get("applied", 0) + counts.get("written", 0),
        "held": sum(counts.get(s, 0) for s in ("held_recheck", "stale_plan")),
        "failed": sum(counts.get(s, 0) for s in ("failed", "conflict")),
        "unknown": counts.get("unknown_needs_reconcile", 0) + counts.get("in_progress", 0),
        "skipped": sum(counts.get(s, 0) for s in SKIPPED_STATES),
        "drift": counts.get("drift_held", 0),
        "pending": counts.get("planned", 0) + counts.get("pending", 0),
    }


def refused_duplicate(journal: Mapping[str, Any], *, plan_sha256: str) -> Optional[str]:
    """Return a refusal message when the same approved digest was already fully executed."""
    if not journal:
        return None
    if str(journal.get("plan_sha256") or "") != str(plan_sha256 or ""):
        return None
    status = str(journal.get("status") or "")
    if status not in ("applied", "noop"):
        return None
    selection = select_resumable(journal, list((journal.get("plan_items") or [])))
    if selection["pending"]:
        return None
    return (
        f"Refusing duplicate master execution: plan {plan_sha256[:12]} was already executed "
        f"(journal status '{status}'). A regenerated preview cannot replay it."
    )
