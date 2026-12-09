"""Work-stage telemetry instead of a heartbeat (v2.2.5, Workstream H).

Production finding (v2.2.4): monitoring reported liveness, not work. Completed audits reported zero
processed, counts exceeded the library size, phantom runs stayed "active", a run showed 100% before
it finished, and newly resolved field totals disagreed with the database.

This module separates the two questions an operator actually asks:

* *Is the process alive?* -- a heartbeat answers this and nothing else.
* *Is useful work advancing?* -- only a real processed count or a real stage change answers this.

Rules:

1. A heartbeat never resets the stall timer.
2. A measurable progress step always resets the stall timer.
3. ``processed`` never exceeds ``total``; an overflow is clamped and flagged.
4. 100% is reported only when ``processed >= total`` and ``total > 0``.
5. A finished run with zero processed work is ``completed_no_work``, never ``completed``.
6. An ETA is reported only when at least ``eta_min_samples`` real measurements exist.

The module is pure: the clock is injected, and nothing is written.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Mapping, Optional

TELEMETRY_VERSION = "v2.2.5_work_telemetry"

STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_COMPLETED_NO_WORK = "completed_no_work"
STATE_FAILED = "failed"
STATE_INTERRUPTED = "interrupted"
STATE_REFUSED = "refused"
STATE_STALLED = "stalled"

OUTCOME_SUCCESS = "success"
OUTCOME_SKIPPED = "skipped"
OUTCOME_HELD = "held"
OUTCOME_FAILED = "failed"

OUTCOMES: tuple = (OUTCOME_SUCCESS, OUTCOME_SKIPPED, OUTCOME_HELD, OUTCOME_FAILED)


class WorkTelemetry:
    """Stage-level telemetry for one operation."""

    def __init__(
        self,
        operation: str,
        *,
        total: int = 0,
        clock: Callable[[], float] = time.monotonic,
        stall_seconds: float = 60.0,
        eta_min_samples: int = 5,
    ) -> None:
        self.operation = str(operation or "operation")
        self.total = max(0, int(total or 0))
        self._clock = clock
        self.stall_seconds = float(stall_seconds)
        self.eta_min_samples = max(1, int(eta_min_samples))
        self.started_at = self._clock()
        self._last_progress_at = self.started_at
        self._last_heartbeat_at = self.started_at
        self.stage = ""
        self.stage_total = 0
        self.stage_processed = 0
        self.processed = 0
        self.current_item = ""
        self.db_work = 0
        self.provider_requests = 0
        self.network_wait_seconds = 0.0
        self.cooldown_active = False
        self.cooldown_reason = ""
        self.retries = 0
        self.outcomes: Dict[str, int] = {name: 0 for name in OUTCOMES}
        self.counts_clamped = 0
        self.state = STATE_RUNNING
        self.detail = ""
        self._samples: List[tuple] = []

    # -- liveness ---------------------------------------------------------------------------
    def heartbeat(self) -> None:
        """Record liveness only. This never resets the stall timer."""
        self._last_heartbeat_at = self._clock()

    # -- real work --------------------------------------------------------------------------
    def set_stage(self, stage: str, *, total: Optional[int] = None, detail: str = "") -> None:
        self.stage = str(stage or "")
        self.stage_processed = 0
        if total is not None:
            self.stage_total = max(0, int(total))
        if detail:
            self.detail = str(detail)
        self._last_progress_at = self._clock()

    def item(
        self,
        name: str = "",
        *,
        advance: int = 1,
        outcome: str = OUTCOME_SUCCESS,
    ) -> None:
        """Record one real work item. This resets the stall timer."""
        step = max(0, int(advance))
        if self.total and self.processed + step > self.total:
            step = max(0, self.total - self.processed)
            self.counts_clamped += 1
        self.processed += step
        self.stage_processed += step
        if name:
            self.current_item = str(name)
        key = str(outcome or OUTCOME_SUCCESS)
        if key not in self.outcomes:
            key = OUTCOME_SUCCESS
        self.outcomes[key] += 1
        now = self._clock()
        self._last_progress_at = now
        self._samples.append((now, self.processed))

    def db_work(self, count: int = 1) -> None:
        self.db_work += max(0, int(count))

    def provider_request(self, count: int = 1) -> None:
        self.provider_requests += max(0, int(count))

    def network_wait(self, seconds: float) -> None:
        self.network_wait_seconds += max(0.0, float(seconds or 0.0))

    def cooldown(self, active: bool, reason: str = "") -> None:
        self.cooldown_active = bool(active)
        self.cooldown_reason = str(reason or "") if active else ""

    def retry(self, count: int = 1) -> None:
        self.retries += max(0, int(count))

    # -- derived state ----------------------------------------------------------------------
    def elapsed(self) -> float:
        return max(0.0, self._clock() - self.started_at)

    def remaining(self) -> Optional[int]:
        if not self.total:
            return None
        return max(0, self.total - self.processed)

    def percent(self) -> Optional[float]:
        if not self.total:
            return None
        return round(100.0 * min(self.processed, self.total) / self.total, 2)

    def rate(self) -> Optional[float]:
        elapsed = self.elapsed()
        if elapsed <= 0 or self.processed <= 0:
            return None
        return self.processed / elapsed

    def eta_seconds(self) -> Optional[float]:
        """An ETA only when real measurements support it."""
        if not self.total or self.processed <= 0 or len(self._samples) < self.eta_min_samples:
            return None
        remaining = self.remaining() or 0
        if remaining <= 0:
            return 0.0
        rate = self.rate()
        if not rate or rate <= 0:
            return None
        return round(remaining / rate, 1)

    def stalled(self) -> bool:
        """True only when no real progress happened within the stall window."""
        if self.state != STATE_RUNNING:
            return False
        return (self._clock() - self._last_progress_at) > self.stall_seconds

    def phantom(self) -> bool:
        """A run with no stage and no processed work after the stall window is not real work."""
        return (
            self.state == STATE_RUNNING
            and not self.stage
            and self.processed == 0
            and (self._clock() - self.started_at) > self.stall_seconds
        )

    def finish(self, state: str = "", detail: str = "") -> None:
        if state:
            self.state = str(state)
        elif self.processed == 0 and self.total:
            self.state = STATE_COMPLETED_NO_WORK
        else:
            self.state = STATE_COMPLETED
        if detail:
            self.detail = str(detail)

    def refuse(self, reason: str, *, code: str = "") -> None:
        self.state = STATE_REFUSED
        self.detail = f"{code}: {reason}" if code else str(reason)

    def snapshot(self) -> Dict[str, Any]:
        """One machine-readable report of the current state."""
        eta = self.eta_seconds()
        return {
            "version": TELEMETRY_VERSION,
            "operation": self.operation,
            "state": self.state,
            "stage": self.stage,
            "stage_total": self.stage_total,
            "stage_processed": self.stage_processed,
            "total": self.total,
            "processed": self.processed,
            "remaining": self.remaining(),
            "percent": self.percent(),
            "current_item": self.current_item,
            "db_work": self.db_work,
            "provider_requests": self.provider_requests,
            "network_wait_seconds": round(self.network_wait_seconds, 2),
            "cooldown": {"active": self.cooldown_active, "reason": self.cooldown_reason},
            "retries": self.retries,
            "outcomes": dict(self.outcomes),
            "elapsed_seconds": round(self.elapsed(), 2),
            "eta_seconds": eta,
            "eta_supported": eta is not None,
            "stalled": self.stalled(),
            "phantom": self.phantom(),
            "counts_clamped": self.counts_clamped,
            "detail": self.detail,
            "note": (
                "A heartbeat proves liveness only. The stall timer moves only on real processed "
                "work, and an ETA is shown only when measurements support it."
            ),
        }


def reconcile_counts(
    *,
    library_size: int,
    processed: int,
    newly_resolved: int,
    resolved_fields: Mapping[str, Any],
) -> Dict[str, Any]:
    """Check the totals that v2.2.4 reported inconsistently.

    Returns the corrected counts and one issue per inconsistency, so a report can state what was
    wrong instead of hiding it.
    """
    issues: List[Dict[str, Any]] = []
    size = max(0, int(library_size or 0))
    done = max(0, int(processed or 0))
    if size and done > size:
        issues.append(
            {
                "issue": "processed_exceeds_library",
                "processed": done,
                "library_size": size,
            }
        )
        done = size
    new_total = max(0, int(newly_resolved or 0))
    field_total = sum(int(value or 0) for value in (resolved_fields or {}).values())
    if new_total and field_total and new_total > field_total:
        issues.append(
            {
                "issue": "newly_resolved_exceeds_field_total",
                "newly_resolved": new_total,
                "field_total": field_total,
            }
        )
    if size and done == 0 and new_total:
        issues.append({"issue": "resolved_without_processed", "newly_resolved": new_total})
    return {
        "version": TELEMETRY_VERSION,
        "library_size": size,
        "processed": done,
        "newly_resolved": new_total,
        "field_total": field_total,
        "consistent": not issues,
        "issues": issues,
    }
