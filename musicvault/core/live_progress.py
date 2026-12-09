"""Universal live progress reporting for every long-running MusicVault operation.

One shared implementation serves the CLI, the interactive menu and a second terminal. It answers
four questions continuously instead of only at the end of a run:

* has the operation started, and which stage is it in?
* how many items are done out of how many (only when the denominator is actually known)?
* which track / provider / API operation is being worked on right now?
* is it making progress, retrying, rate-limited, timing out, or stalled?

Design rules (release acceptance requirements, not preferences)
--------------------------------------------------------------

**Never fabricate a number.** ``total`` is optional. When it is unknown, ``percent`` and
``eta_seconds`` are ``None`` and render as ``unknown``; a rate is only shown once at least one item
has completed and a measurable interval has elapsed.

**Never mutate the database.** Progress state lives in one small JSON file per operation under
``<config_dir>/live_progress/``. It is written atomically (temp file + ``os.replace``) and read
without a lock or a database connection, so a read-only preview can be monitored from a second
terminal and monitoring itself can never write a row.

**No phantom active operations.** Every record carries its ``pid`` and a fresh ``last_progress_utc``.
The reader reconciles each record: a record whose process is gone is reported as ``interrupted``
(never ``running``), and a live process that has not advanced for longer than ``stall_seconds`` is
reported as stalled rather than as healthy progress.

**Heartbeats keep working while the main thread is blocked.** A daemon thread refreshes the record
and prints a heartbeat line every ``heartbeat_seconds`` even inside a slow provider call, so "no
output at all" can no longer mean "frozen engine".

**Termux-friendly output.** One compact line per event, ``flush=True`` on every write, no ANSI
escape codes (in-place redraws are unusable in Termux scrollback), and a bounded line width.

States are accurate: ``running``, ``completed``, ``failed``, ``interrupted``, ``cancelled`` and
``refused``. ``SIGINT`` maps to ``interrupted`` and is re-raised; an explicit cancellation maps to
``cancelled``; a refused execution (DRY_RUN, a missing approval digest) maps to ``refused`` with its
exact reason and is never reported as completed.

**One stage, one denominator.** A stage opened with :meth:`LiveProgress.stage_scope` owns its own
counters and total. Planning, research and apply are never added into one number, and a stage can
never report more processed items than its own total.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional

SCHEMA = "v2.2.4_live_progress"
STATUS_DIRNAME = "live_progress"
DEFAULT_HEARTBEAT_SECONDS = 10.0
DEFAULT_STALL_SECONDS = 45.0
DEFAULT_MIN_EMIT_SECONDS = 0.7
MAX_NOTE_MESSAGES = 5

STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_INTERRUPTED = "interrupted"
STATE_CANCELLED = "cancelled"
STATE_STALLED = "stalled"
# A refused operation never ran: DRY_RUN, a missing approval digest, a locked library or any other
# approval restriction. It is a terminal state of its own, never ``completed``.
STATE_REFUSED = "refused"
TERMINAL_STATES = (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_INTERRUPTED,
    STATE_CANCELLED,
    STATE_REFUSED,
)

# ``planned`` / ``applied`` / ``refused`` are first-class counters so a planning stage cannot
# inflate an execution counter, and an apply stage counts approved actions instead of library size.
COUNTER_FIELDS = (
    "eligible",
    "held",
    "recovered",
    "skipped",
    "failed",
    "deferred",
    "planned",
    "applied",
    "refused",
)
FLAG_FIELDS = ("retries", "rate_limits", "timeouts", "errors")

_UNSET = object()

#: The operation currently reporting for this process. Nested operations form a stack so a parent
#: operation resumes reporting after a child finishes.
_CURRENT_STACK: List["LiveProgress"] = []
_CURRENT_LOCK = threading.RLock()


# ------------------------------------------------------------------------------------------------
# Small formatting helpers (shared by the writer and the monitor)
# ------------------------------------------------------------------------------------------------


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    return (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _wall_iso(now_utc: Optional[datetime] = None) -> str:
    return _utc_now(now_utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> Optional[datetime]:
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


def format_seconds(seconds: Optional[float]) -> str:
    """``unknown`` when unmeasurable, otherwise a compact human duration."""
    if seconds is None:
        return "unknown"
    total = max(0, int(round(float(seconds))))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def format_rate(rate: Optional[float]) -> str:
    """Items per second / per minute, or ``unknown`` before anything has been measured."""
    if rate is None or rate <= 0:
        return "unknown"
    if rate >= 1.0:
        return f"{rate:.1f}/s"
    if rate * 60.0 >= 1.0:
        return f"{rate * 60.0:.1f}/min"
    if rate * 3600.0 >= 1.0:
        return f"{rate * 3600.0:.1f}/h"
    return "unknown"


def format_percent(value: Optional[float]) -> str:
    return "unknown" if value is None else f"{value:.0f}%"


def _terminal_width(default: int = 100) -> int:
    try:
        width = int(shutil.get_terminal_size((default, 24)).columns)
    except (OSError, ValueError):
        width = default
    return max(40, min(width, 120))


def _clock_text(now: Optional[float] = None) -> str:
    stamp = datetime.now().strftime("%H:%M:%S") if now is None else time.strftime(
        "%H:%M:%S", time.localtime(now)
    )
    return stamp


def progress_enabled(explicit: Optional[bool] = None) -> bool:
    """``MUSICVAULT_PROGRESS=off`` is the only way to silence progress (e.g. machine parsing)."""
    if explicit is not None:
        return bool(explicit)
    value = (os.environ.get("MUSICVAULT_PROGRESS") or "").strip().lower()
    return value not in {"0", "off", "false", "no", "none"}


# ------------------------------------------------------------------------------------------------
# On-disk status records (no database involvement, ever)
# ------------------------------------------------------------------------------------------------


def status_directory(config: Any = None, path: Optional[Any] = None) -> Path:
    """Directory holding live progress records.

    ``path`` wins. Otherwise it is ``<config_dir>/live_progress``; a config object is used only for
    its ``config_dir`` / ``db_path`` attribute, so no database connection is opened.
    """
    if path is not None:
        return Path(path)
    base: Optional[Path] = None
    if config is not None:
        config_dir = getattr(config, "config_dir", None)
        if config_dir:
            base = Path(config_dir)
        elif getattr(config, "db_path", None):
            base = Path(config.db_path).parent
    if base is None:
        base = Path.cwd()
    return base / STATUS_DIRNAME


def _pid_alive(pid: Any) -> Optional[bool]:
    """True/False when the platform lets us tell, ``None`` when it cannot be determined."""
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    getpgid = getattr(os, "getpgid", None)
    if callable(getpgid):
        try:
            getpgid(number)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return None
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _read_record(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        return None
    return record


def _write_record_atomic(path: Path, record: Mapping[str, Any]) -> None:
    payload = json.dumps(record, sort_keys=True, ensure_ascii=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def prune_status_records(
    directory: Optional[Path] = None,
    *,
    max_age_seconds: float = 24 * 3600.0,
    now: Optional[datetime] = None,
) -> List[str]:
    """Delete finished records of dead processes older than ``max_age_seconds``.

    Only records this module wrote are ever touched, and never one whose pid is still alive.
    """
    base = Path(directory) if directory is not None else status_directory()
    if not base.is_dir():
        return []
    now_dt = _utc_now(now)
    removed: List[str] = []
    for path in sorted(base.glob("op-*.json")):
        record = _read_record(path)
        if record is None:
            continue
        if _pid_alive(record.get("pid")) is True:
            continue
        updated = _parse_iso(record.get("updated_utc"))
        age = (now_dt - updated).total_seconds() if updated else max_age_seconds + 1
        if age < max_age_seconds:
            continue
        try:
            path.unlink()
            removed.append(path.name)
        except OSError:
            continue
    return removed


# ------------------------------------------------------------------------------------------------
# The tracker
# ------------------------------------------------------------------------------------------------


@dataclass
class LiveCounters:
    """Running counters for one operation. Zero is a measurement; ``None`` fields stay unmeasured."""

    processed: int = 0
    eligible: int = 0
    held: int = 0
    recovered: int = 0
    skipped: int = 0
    failed: int = 0
    deferred: int = 0
    planned: int = 0
    applied: int = 0
    refused: int = 0
    retries: int = 0
    rate_limits: int = 0
    timeouts: int = 0
    errors: int = 0

    def add(self, name: str, amount: int = 1) -> None:
        if name in ("processed", "total") or name in COUNTER_FIELDS or name in FLAG_FIELDS:
            if name == "total":
                return
            setattr(self, name, int(getattr(self, name, 0)) + int(amount))

    def as_dict(self) -> Dict[str, int]:
        return {
            "processed": int(self.processed),
            **{name: int(getattr(self, name, 0)) for name in COUNTER_FIELDS},
            **{name: int(getattr(self, name, 0)) for name in FLAG_FIELDS},
        }

    def summary(self, *, include_zero: bool = False) -> str:
        parts: List[str] = []
        for name in COUNTER_FIELDS:
            value = int(getattr(self, name, 0))
            if value or include_zero:
                parts.append(f"{name}={value}")
        return " ".join(parts)


class LiveProgress:
    """Thread-safe progress reporter for one operation.

    The instance owns three outputs: compact terminal lines, an atomically rewritten JSON record,
    and a daemon heartbeat thread. It is safe to call from worker threads.
    """

    def __init__(
        self,
        label: str,
        *,
        operation: str = "",
        total: Optional[int] = None,
        write: Optional[Callable[[str], None]] = None,
        status_path: Optional[Any] = None,
        config: Any = None,
        heartbeat_seconds: Optional[float] = None,
        stall_seconds: Optional[float] = None,
        min_emit_seconds: Optional[float] = None,
        enabled: Optional[bool] = None,
        clock: Optional[Callable[[], float]] = None,
        now_utc: Optional[Callable[[], datetime]] = None,
        detail: str = "",
        persist: Optional[bool] = None,
    ) -> None:
        self.label = str(label or "operation")
        self.operation = str(operation or self.label)
        self.total: Optional[int] = int(total) if total is not None and int(total) >= 0 else None
        self.enabled = progress_enabled(enabled)
        self.persist = bool(self.enabled if persist is None else persist and self.enabled)
        self._write_fn = write
        self._clock = clock or time.monotonic
        self._now_utc = now_utc or (lambda: datetime.now(timezone.utc))
        self.heartbeat_seconds = float(
            DEFAULT_HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds
        )
        self.stall_seconds = float(DEFAULT_STALL_SECONDS if stall_seconds is None else stall_seconds)
        self.min_emit_seconds = float(
            DEFAULT_MIN_EMIT_SECONDS if min_emit_seconds is None else min_emit_seconds
        )
        self.counters = LiveCounters()
        self.stage = "starting"
        self.stage_index = 0
        self.stages_seen: List[str] = []
        # Stage-scoped accounting: each stage owns its own counters and denominator, so a planning
        # stage, a research stage and an apply stage are never added into one number.
        self.stage_counters = LiveCounters()
        self.stage_total: Optional[int] = None
        self.stages: List[Dict[str, Any]] = []
        self._in_stage = False
        self._stage_started_utc = ""
        self._stage_overrun = 0
        self._stage_overrun_noted = False
        self.refusal_reason = ""
        self.refusal_code = ""
        self.detail = str(detail or "")
        self.current_name = ""
        self.current_provider = ""
        self.current_operation = ""
        self.messages: List[str] = []
        self.state = ""
        self.started_utc = ""
        self.finished_utc = ""
        self.last_item_utc = ""
        self.run_id = uuid.uuid4().hex[:12]
        self.pid = os.getpid()
        self._t0 = self._clock()
        self._started_utc = self._wall()
        self._last_emit = self._t0
        self._last_progress = self._t0
        self._last_heartbeat = self._t0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._status_path: Optional[Path] = None
        if self.persist:
            directory = status_directory(config) if status_path is None else Path(status_path).parent
            if status_path is None:
                self._status_path = directory / f"op-{self.pid}-{self.run_id}.json"
            else:
                self._status_path = Path(status_path)

    # -- internals ------------------------------------------------------------------------

    def _wall(self) -> str:
        try:
            return _wall_iso(self._now_utc())
        except Exception:
            return _wall_iso()

    def _emit(self, text: str, *, truncate: bool = True) -> None:
        if not self.enabled:
            return
        line = text
        width = _terminal_width()
        # A refusal reason is never truncated: the operator must see the exact restriction.
        if truncate and len(line) > width:
            line = line[: max(1, width - 1)] + "…"
        writer = self._write_fn or (lambda value: print(value, flush=True))
        try:
            writer(line)
            stream = getattr(sys, "stdout", None)
            flush = getattr(stream, "flush", None)
            if callable(flush):
                flush()
        except (OSError, ValueError):
            self.enabled = False

    @property
    def elapsed(self) -> float:
        return max(0.0, self._clock() - self._t0)

    @property
    def processed(self) -> int:
        return int(self.counters.processed)

    @property
    def rate(self) -> Optional[float]:
        elapsed = self.elapsed
        if self.processed <= 0 or elapsed <= 0:
            return None
        return self.processed / elapsed

    @property
    def percent(self) -> Optional[float]:
        # No positive measurement means no percentage: 0/2295 is ``unknown``, never a silent 0%
        # that a reader could mistake for "nothing to do", and never a false 100%.
        if self.total is None or self.total <= 0 or self.processed <= 0:
            return None
        return min(100.0, 100.0 * self.processed / float(self.total))

    @property
    def eta_seconds(self) -> Optional[float]:
        if self.total is None or self.total <= 0 or self.processed <= 0:
            return None
        remaining = self.total - self.processed
        if remaining <= 0:
            return None
        rate = self.rate
        if not rate:
            return None
        return remaining / rate

    @property
    def stage_processed(self) -> int:
        return int(self.stage_counters.processed) if self._in_stage else 0

    @property
    def stage_percent(self) -> Optional[float]:
        total = self.stage_total
        if total is None or total <= 0 or self.stage_processed <= 0:
            return None
        return min(100.0, 100.0 * self.stage_processed / float(total))

    @property
    def stage_eta_seconds(self) -> Optional[float]:
        total = self.stage_total
        if total is None or total <= 0 or self.stage_processed <= 0:
            return None
        remaining = total - self.stage_processed
        if remaining <= 0:
            return None
        rate = self.rate
        return None if not rate else remaining / rate

    @property
    def stalled(self) -> bool:
        if not self.state or self.state in TERMINAL_STATES:
            return False
        return (self._clock() - self._last_progress) >= self.stall_seconds

    def _status_line(self, extra: str = "") -> str:
        bits = [f"[{_clock_text()}]  {self.label}", self.stage or "working"]
        if self.total is not None:
            bits.append(f"{self.processed}/{self.total} {format_percent(self.percent)}")
        else:
            bits.append(f"{self.processed} done (total unknown)")
        if self.current_name:
            bits.append(self.current_name)
        if self.current_provider:
            bits.append(f"via {self.current_provider}")
        if extra:
            bits.append(extra)
        return " | ".join(bits)

    def _detail_line(self) -> str:
        parts = [f"elapsed {format_seconds(self.elapsed)}"]
        if self.rate is not None:
            parts.append(f"rate {format_rate(self.rate)}")
        if self.total is not None:
            eta = self.eta_seconds
            parts.append(f"eta {format_seconds(eta) if eta is not None else 'measuring'}")
        if self._in_stage:
            parts.append(
                f"stage {self.stage} {self.stage_processed}"
                + (f"/{self.stage_total}" if self.stage_total is not None else " (total unknown)")
            )
        if self.refusal_reason:
            parts.append(f"REFUSED: {self.refusal_reason}")
        counters = self.counters.summary()
        if counters:
            parts.append(counters)
        flags = [f"{name}={getattr(self.counters, name)}" for name in FLAG_FIELDS if getattr(self.counters, name)]
        if flags:
            parts.append(" ".join(flags))
        if self.stalled:
            parts.append(f"STALLED (no progress for {format_seconds(self._clock() - self._last_progress)})")
        return "  ".join(parts)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            stalled = self.stalled
            stages = [dict(item) for item in self.stages]
            if self._in_stage:
                stages.append(
                    {
                        "name": self.stage,
                        "total": self.stage_total,
                        "processed": int(self.counters.processed),
                        "started_utc": self._stage_started_utc,
                        "finished_utc": "",
                        "state": self.state or STATE_RUNNING,
                        "active": True,
                        "counters": self.counters.as_dict(),
                    }
                )
            return {
                "schema": SCHEMA,
                "id": self.run_id,
                "pid": self.pid,
                "label": self.label,
                "operation": self.operation,
                "state": self.state or STATE_RUNNING,
                "stage": self.stage,
                "stage_index": self.stage_index,
                "stages_seen": list(self.stages_seen),
                "started_utc": self._started_utc,
                "updated_utc": self._wall(),
                "finished_utc": self.finished_utc,
                "last_progress_utc": (
                    self._wall() if not self.last_item_utc else self.last_item_utc
                ),
                "total": self.total,
                "processed": self.processed,
                "percent": None if self.percent is None else round(self.percent, 1),
                "rate_per_second": None if self.rate is None else round(self.rate, 3),
                "eta_seconds": None if self.eta_seconds is None else round(self.eta_seconds, 1),
                "elapsed_seconds": round(self.elapsed, 1),
                "stalled": stalled,
                "current": {
                    "name": self.current_name,
                    "provider": self.current_provider,
                    "operation": self.current_operation,
                },
                "counters": self.counters.as_dict(),
                "flags": {name: int(getattr(self.counters, name)) for name in FLAG_FIELDS},
                "messages": list(self.messages[-MAX_NOTE_MESSAGES:]),
                "detail": self.detail,
                "database_writes": 0,
                # v2.2.4 stage scope: the active stage owns these numbers, stages are never summed.
                "stage_total": self.stage_total,
                "stage_processed": self.stage_processed,
                "stage_percent": None if self.stage_percent is None else round(self.stage_percent, 1),
                "stage_eta_seconds": (
                    None if self.stage_eta_seconds is None else round(self.stage_eta_seconds, 1)
                ),
                "stage_counters": (
                    self.stage_counters.as_dict() if self._in_stage else LiveCounters().as_dict()
                ),
                "stages": stages,
                "stage_overrun": int(self._stage_overrun),
                "refusal_reason": self.refusal_reason,
                "refusal_code": self.refusal_code,
            }

    def _persist(self) -> None:
        if not self.persist or self._status_path is None:
            return
        try:
            _write_record_atomic(self._status_path, self.snapshot())
        except Exception:
            # A monitoring failure must never fail the operation itself.
            pass

    def _touch(self) -> None:
        self._last_progress = self._clock()
        if self.state == STATE_STALLED:
            self.state = STATE_RUNNING

    # -- lifecycle ------------------------------------------------------------------------

    def start(self, detail: str = "") -> "LiveProgress":
        with self._lock:
            self.state = STATE_RUNNING
            self._t0 = self._clock()
            self._started_utc = self._wall()
            self._last_progress = self._t0
            self._last_emit = self._t0
            self._last_heartbeat = self._t0
            if detail:
                self.detail = str(detail)
            if self._status_path is not None:
                prune_status_records(self._status_path.parent)
            total_text = (
                f"total={self.total}" if self.total is not None else "total unknown until measured"
            )
            self._emit(
                f"[{_clock_text()}] ▶ {self.label} started ({total_text})"
                + (f" — {self.detail}" if self.detail else "")
            )
            self._emit(f"  monitor from a second terminal: musicvault progress --live")
            self._persist()
            self._start_heartbeat()
        return self

    def _start_heartbeat(self) -> None:
        if not self.enabled or self.heartbeat_seconds <= 0 or self._thread is not None:
            return
        thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"musicvault-progress-{self.run_id}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            try:
                self.heartbeat()
            except Exception:
                continue

    @staticmethod
    def _clean_total(total: Any) -> Optional[int]:
        """A denominator is a non-negative integer or ``None`` (unknown). Never negative."""
        if total is None:
            return None
        try:
            number = int(total)
        except (TypeError, ValueError):
            return None
        return number if number >= 0 else None

    def set_total(self, total: Optional[int]) -> "LiveProgress":
        """Set the current denominator. Inside a stage this is that stage's denominator."""
        with self._lock:
            cleaned = self._clean_total(total)
            self.total = cleaned
            if self._in_stage:
                self.stage_total = cleaned
            if self.total is not None:
                self._emit(
                    f"[{_clock_text()}]   {self.label}: {self.processed}/{self.total} "
                    f"{format_percent(self.percent)} — {self.stage}"
                )
            self._persist()
        return self

    def set_stage_total(self, total: Optional[int]) -> "LiveProgress":
        """Set the stage denominator. Outside a stage it is also the operation denominator."""
        self.set_total(total)
        with self._lock:
            self.stage_total = self._clean_total(total)
            self._persist()
        return self

    def _finalize_stage(self, state: str = STATE_COMPLETED) -> None:
        """Freeze the current stage record. The counters object stays as the last reported view."""
        if not self._in_stage:
            return
        self.stages.append(
            {
                "name": self.stage,
                "total": self.stage_total,
                "processed": int(self.counters.processed),
                "started_utc": self._stage_started_utc,
                "finished_utc": self._wall(),
                "state": state,
                "active": False,
                "counters": self.counters.as_dict(),
            }
        )
        self._in_stage = False

    def begin_stage(
        self, name: str, *, total: Any = _UNSET, detail: str = ""
    ) -> "LiveProgress":
        """Start a stage with its own counters and denominator.

        The operation-level processed count mirrors the active stage; stages are never summed. Omit
        ``total`` to keep the current denominator, pass ``None`` to state that it is unknown.
        """
        with self._lock:
            stage_name = str(name or "working")
            cleaned = _UNSET if total is _UNSET else self._clean_total(total)
            if self._in_stage and self.stage == stage_name and (
                cleaned is _UNSET or cleaned == self.stage_total
            ):
                self._touch()
                self._persist()
                return self
            self._finalize_stage(STATE_COMPLETED)
            self.stage = stage_name
            self.stage_index += 1
            if not self.stages_seen or self.stages_seen[-1] != self.stage:
                self.stages_seen.append(self.stage)
            self.stage_counters = LiveCounters()
            # One counters object per stage: an item can only ever advance the stage it belongs to.
            self.counters = self.stage_counters
            self._in_stage = True
            self._stage_started_utc = self._wall()
            self._stage_overrun = 0
            self._stage_overrun_noted = False
            if cleaned is not _UNSET:
                self.stage_total = cleaned
                self.total = cleaned
            else:
                self.stage_total = self.total
            if detail:
                self.detail = str(detail)
            self._touch()
            self._last_emit = self._clock()
            suffix = (
                f" ({self.stage_total} items)" if self.stage_total is not None else " (total unknown)"
            )
            self._emit(f"[{_clock_text()}]   stage {self.stage_index}: {self.stage}{suffix}")
            self._persist()
        return self

    @contextmanager
    def stage_scope(self, name: str, *, total: Any = _UNSET) -> Iterator["LiveProgress"]:
        """Run one stage and freeze its counters on exit (also on failure or interruption)."""
        self.begin_stage(name, total=total)
        try:
            yield self
        except KeyboardInterrupt:
            self._finalize_stage(STATE_INTERRUPTED)
            raise
        except BaseException:
            self._finalize_stage(STATE_FAILED)
            raise
        else:
            self._finalize_stage(STATE_COMPLETED)

    def set_stage(self, name: str, *, total: Any = _UNSET, detail: str = "") -> "LiveProgress":
        """Compatibility wrapper: a named stage boundary (see :meth:`begin_stage`)."""
        return self.begin_stage(name, total=total, detail=detail)

    def item(
        self,
        name: str = "",
        *,
        provider: str = "",
        operation: str = "",
        advance: int = 1,
        counters: Optional[Mapping[str, int]] = None,
        detail: str = "",
        force: bool = False,
    ) -> "LiveProgress":
        """Record one processed item (a track, a batch, a Sheet row, ...)."""
        with self._lock:
            step = max(0, int(advance))
            if self._in_stage and self.stage_total is not None:
                # A stage can never process more than its own denominator (the 4,590-of-2,295 bug).
                room = max(0, int(self.stage_total) - int(self.counters.processed))
                if step > room:
                    self._stage_overrun += step - room
                    if not self._stage_overrun_noted:
                        self._stage_overrun_noted = True
                        self._add_message(
                            f"stage '{self.stage}' capped at {self.stage_total}: "
                            f"{step - room} item(s) not counted in this stage"
                        )
                    step = room
            self.counters.processed += step
            if counters:
                for key, value in counters.items():
                    self.counters.add(str(key), int(value))
            if name:
                self.current_name = str(name)
            if provider:
                self.current_provider = str(provider)
            if operation:
                self.current_operation = str(operation)
            if detail:
                self.detail = str(detail)
            self._touch()
            self.last_item_utc = self._wall()
            now = self._clock()
            due = (
                force
                or (now - self._last_emit) >= self.min_emit_seconds
                or (self.total is not None and self.processed >= self.total)
            )
            if due:
                self._last_emit = now
                self._emit(self._status_line())
                self._emit(f"    {self._detail_line()}")
            self._persist()
        return self

    def advance(self, amount: int = 1, **counters: int) -> "LiveProgress":
        return self.item(advance=amount, counters=counters or None)

    def set_counters(self, **values: int) -> "LiveProgress":
        """Set absolute counter values (journals report cumulative totals, not deltas)."""
        with self._lock:
            for key, value in values.items():
                if key in COUNTER_FIELDS or key in FLAG_FIELDS:
                    try:
                        setattr(self.counters, key, max(0, int(value)))
                    except (TypeError, ValueError):
                        continue
            self._persist()
        return self

    def set_progress(
        self,
        *,
        processed: Optional[int] = None,
        total: Any = _UNSET,
        counters: Optional[Mapping[str, int]] = None,
        name: str = "",
        provider: str = "",
        detail: str = "",
        force: bool = False,
    ) -> "LiveProgress":
        """Report absolute progress (used where a journal already carries cumulative counts)."""
        with self._lock:
            if processed is not None:
                value = max(0, int(processed))
                if self._in_stage and self.stage_total is not None:
                    value = min(value, int(self.stage_total))
                if value < max(0, int(processed)):
                    self._stage_overrun += max(0, int(processed)) - value
                self.counters.processed = value
            if total is not _UNSET:
                self.total = int(total) if total is not None and int(total) >= 0 else None
            if counters:
                for key, value in counters.items():
                    if key in COUNTER_FIELDS or key in FLAG_FIELDS:
                        setattr(self.counters, key, max(0, int(value)))
            if name:
                self.current_name = str(name)
            if provider:
                self.current_provider = str(provider)
            if detail:
                self.detail = str(detail)
            self._touch()
            self.last_item_utc = self._wall()
            now = self._clock()
            if force or (now - self._last_emit) >= self.min_emit_seconds or (
                self.total is not None and self.processed >= self.total
            ):
                self._last_emit = now
                self._emit(self._status_line())
                self._emit(f"    {self._detail_line()}")
            self._persist()
        return self

    def provider(self, name: str, operation: str = "", *, attempt: int = 1) -> "LiveProgress":
        """Note the provider / API operation in flight (feeds the 'current operation' field)."""
        with self._lock:
            self.current_provider = str(name or "")
            self.current_operation = str(operation or "")
            if attempt and int(attempt) > 1:
                self.counters.retries += 1
            self._touch()
            self._persist()
        return self

    def retry(
        self,
        provider: str = "",
        reason: str = "",
        *,
        attempt: int = 1,
        delay_seconds: Optional[float] = None,
    ) -> "LiveProgress":
        with self._lock:
            self.counters.retries += 1
            if provider:
                self.current_provider = str(provider)
            wait = f", waiting {format_seconds(delay_seconds)}" if delay_seconds is not None else ""
            self._emit(
                f"[{_clock_text()}]   RETRY {provider or self.label} attempt {attempt}"
                f" ({reason or 'transient failure'}{wait})"
            )
            self._add_message(f"retry:{provider or self.label}:{reason or 'transient'}")
            self._touch()
            self._persist()
        return self

    def rate_limited(self, provider: str = "", retry_after: Optional[float] = None) -> "LiveProgress":
        with self._lock:
            self.counters.rate_limits += 1
            if provider:
                self.current_provider = str(provider)
            wait = f" — retry after {format_seconds(retry_after)}" if retry_after is not None else ""
            self._emit(f"[{_clock_text()}]   RATE LIMITED {provider or self.label}{wait}")
            self._add_message(f"rate_limited:{provider or self.label}")
            self._touch()
            self._persist()
        return self

    def timeout(self, provider: str = "", seconds: Optional[float] = None) -> "LiveProgress":
        with self._lock:
            self.counters.timeouts += 1
            if provider:
                self.current_provider = str(provider)
            limit = f" after {format_seconds(seconds)}" if seconds is not None else ""
            self._emit(f"[{_clock_text()}]   TIMEOUT {provider or self.label}{limit}")
            self._add_message(f"timeout:{provider or self.label}")
            self._touch()
            self._persist()
        return self

    def note(self, message: str) -> "LiveProgress":
        with self._lock:
            text = str(message or "").strip()
            if text:
                self._emit(f"[{_clock_text()}]   {self.label}: {text}")
                self._add_message(text)
            self._touch()
            self._persist()
        return self

    def error(self, message: str) -> "LiveProgress":
        with self._lock:
            self.counters.errors += 1
            text = str(message or "error").strip()
            self._emit(f"[{_clock_text()}]   ERROR {self.label}: {text}")
            self._add_message(f"error:{text}")
            self._touch()
            self._persist()
        return self

    def _add_message(self, text: str) -> None:
        self.messages.append(str(text)[:200])
        if len(self.messages) > MAX_NOTE_MESSAGES:
            self.messages = self.messages[-MAX_NOTE_MESSAGES:]

    def heartbeat(self, force: bool = False) -> "LiveProgress":
        """Refresh the record and print a heartbeat line if the last output is older than the beat."""
        with self._lock:
            if self._closed:
                return self
            now = self._clock()
            quiet_for = now - self._last_emit
            if force or quiet_for >= self.heartbeat_seconds:
                self._last_emit = now
                self._emit(f"[{_clock_text()}]   heartbeat | {self.stage} | {self._detail_line()}")
            self._persist()
        return self

    def cancel(self, detail: str = "") -> "LiveProgress":
        """Explicit, operator-requested cancellation (distinct from Ctrl+C ``interrupted``)."""
        return self.finish(STATE_CANCELLED, detail=detail)

    def refuse(self, reason: str, *, code: str = "") -> "LiveProgress":
        """Record that the operation refused to execute, and why.

        The exact reason is kept (e.g. ``DRY_RUN must be false``, ``approval digest mismatch``), so a
        refusal is reported as ``refused`` and never as a completed run.
        """
        with self._lock:
            text = str(reason or "").strip() or "refused without a stated reason"
            self.refusal_reason = text
            self.refusal_code = str(code or "").strip()
            self.counters.refused += 1
            self.state = STATE_REFUSED
            self._emit(f"[{_clock_text()}] ⚠ {self.label} REFUSED — {text}", truncate=False)
            self._add_message(f"refused:{text}")
            self._touch()
            self._persist()
        return self

    def finish(
        self,
        status: str = STATE_COMPLETED,
        *,
        detail: str = "",
        error: str = "",
    ) -> "LiveProgress":
        with self._lock:
            if self._closed:
                return self
            state = str(status or STATE_COMPLETED).strip().lower()
            # A recorded refusal can never be reported as a completed run.
            if self.refusal_reason and state == STATE_COMPLETED:
                state = STATE_REFUSED
            if state not in TERMINAL_STATES:
                state = STATE_COMPLETED
            self._finalize_stage(
                state
                if state in (STATE_FAILED, STATE_INTERRUPTED, STATE_CANCELLED, STATE_REFUSED)
                else STATE_COMPLETED
            )
            self.state = state
            self.finished_utc = self._wall()
            if detail:
                self.detail = str(detail)
            if error:
                self.detail = f"{self.detail} {error}".strip() if self.detail else error
            self._stop_heartbeat()
            glyph = {
                STATE_COMPLETED: "■",
                STATE_FAILED: "✗",
                STATE_INTERRUPTED: "⏸",
                STATE_CANCELLED: "⊘",
                STATE_REFUSED: "⚠",
            }.get(state, "■")
            summary = (
                f"[{_clock_text()}] {glyph} {self.label} {state} — {self.processed} processed"
                + (f"/{self.total}" if self.total is not None else "")
                + f" in {format_seconds(self.elapsed)}"
            )
            counters = self.counters.summary()
            if counters:
                summary += f" ({counters})"
            if state == STATE_REFUSED and self.refusal_reason:
                summary += f" — REFUSED: {self.refusal_reason}"
            if self.detail:
                summary += f" — {self.detail}"
            self._emit(summary, truncate=state != STATE_REFUSED)
            self._persist()
            self._closed = True
        return self

    def _stop_heartbeat(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.3)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                if self.refusal_reason:
                    self.finish(STATE_REFUSED)
                else:
                    self.finish(
                        STATE_COMPLETED
                        if self.state == STATE_RUNNING
                        else (self.state or STATE_COMPLETED)
                    )
            self._stop_heartbeat()

    # -- context manager ------------------------------------------------------------------

    def __enter__(self) -> "LiveProgress":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is KeyboardInterrupt:
            self.finish(STATE_INTERRUPTED, detail="interrupted by user (Ctrl+C)")
        elif exc_type is not None:
            self.finish(STATE_FAILED, error=f"{exc_type.__name__}: {exc}")
        elif self.state == STATE_RUNNING:
            self.finish(STATE_COMPLETED)
        else:
            self.close()
        return False


# ------------------------------------------------------------------------------------------------
# Process-wide current operation (lets deep code report without a parameter on every call)
# ------------------------------------------------------------------------------------------------


def current() -> Optional[LiveProgress]:
    with _CURRENT_LOCK:
        return _CURRENT_STACK[-1] if _CURRENT_STACK else None


def _push(progress: LiveProgress) -> None:
    with _CURRENT_LOCK:
        _CURRENT_STACK.append(progress)


def _pop(progress: LiveProgress) -> None:
    with _CURRENT_LOCK:
        for index in range(len(_CURRENT_STACK) - 1, -1, -1):
            if _CURRENT_STACK[index] is progress:
                del _CURRENT_STACK[index]
                break


def reset_current() -> None:
    """Testing / recovery helper: forget any leaked operation."""
    with _CURRENT_LOCK:
        _CURRENT_STACK.clear()


def note(message: str) -> None:
    active = current()
    if active is not None:
        active.note(message)


def provider_operation(name: str, operation: str = "", *, attempt: int = 1) -> None:
    active = current()
    if active is not None:
        active.provider(name, operation, attempt=attempt)


def note_retry(provider: str = "", reason: str = "", *, attempt: int = 1, delay_seconds: Optional[float] = None) -> None:
    active = current()
    if active is not None:
        active.retry(provider, reason, attempt=attempt, delay_seconds=delay_seconds)


def note_rate_limit(provider: str = "", retry_after: Optional[float] = None) -> None:
    active = current()
    if active is not None:
        active.rate_limited(provider, retry_after)


def note_timeout(provider: str = "", seconds: Optional[float] = None) -> None:
    active = current()
    if active is not None:
        active.timeout(provider, seconds)


def note_item(name: str = "", *, provider: str = "", advance: int = 1, **counters: int) -> None:
    active = current()
    if active is not None:
        active.item(name, provider=provider, advance=advance, counters=counters or None)


def begin_stage(name: str, *, total: Any = _UNSET) -> None:
    """Deep code can open its own stage without holding a ``LiveProgress`` reference."""
    active = current()
    if active is not None:
        active.begin_stage(name, total=total)


def refuse(reason: str, *, code: str = "") -> None:
    """Deep code can record a refusal (with its exact reason) on the active operation."""
    active = current()
    if active is not None:
        active.refuse(reason, code=code)


def set_total(total: Optional[int]) -> None:
    active = current()
    if active is not None:
        active.set_total(total)


@contextmanager
def operation(
    config: Any = None,
    label: str = "operation",
    *,
    operation_name: str = "",
    total: Optional[int] = None,
    detail: str = "",
    status_path: Optional[Any] = None,
    write: Optional[Callable[[str], None]] = None,
    enabled: Optional[bool] = None,
    heartbeat_seconds: Optional[float] = None,
    stall_seconds: Optional[float] = None,
    min_emit_seconds: Optional[float] = None,
) -> Iterator[LiveProgress]:
    """Context manager for one long-running operation, with accurate terminal states.

    The operation is pushed as the process-wide current operation, so nested helpers and provider
    clients can report without changing their public signatures.
    """
    progress = LiveProgress(
        label,
        operation=operation_name or label,
        total=total,
        write=write,
        status_path=status_path,
        config=config,
        enabled=enabled,
        heartbeat_seconds=heartbeat_seconds,
        stall_seconds=stall_seconds,
        min_emit_seconds=min_emit_seconds,
        detail=detail,
    )
    _push(progress)
    try:
        progress.start()
        yield progress
    except KeyboardInterrupt:
        progress.finish(STATE_INTERRUPTED, detail="interrupted by user (Ctrl+C)")
        raise
    except BaseException as exc:  # noqa: BLE001 - re-raised unchanged, only the record is updated
        progress.finish(STATE_FAILED, error=f"{type(exc).__name__}: {exc}")
        raise
    else:
        if progress.state == STATE_RUNNING:
            progress.finish(STATE_COMPLETED)
    finally:
        progress.close()
        _pop(progress)


def progress_operation(
    label: str,
    *,
    operation_name: str = "",
    total_arg: Optional[str] = None,
    config_arg: str = "config",
    heartbeat_seconds: Optional[float] = None,
    stall_seconds: Optional[float] = None,
):
    """Decorator form of :func:`operation` for a CLI/menu action function."""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        import functools
        import inspect

        signature = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any):
            try:
                bound = signature.bind_partial(*args, **kwargs)
            except TypeError:
                bound = None
            config = (
                bound.arguments.get(config_arg) if bound is not None else kwargs.get(config_arg)
            )
            total: Optional[int] = None
            if total_arg:
                raw = bound.arguments.get(total_arg) if bound is not None else kwargs.get(total_arg)
                try:
                    total = int(raw) if raw is not None else None
                except (TypeError, ValueError):
                    total = None
            with operation(
                config,
                label,
                operation_name=operation_name or label,
                total=total,
                heartbeat_seconds=heartbeat_seconds,
                stall_seconds=stall_seconds,
            ):
                return func(*args, **kwargs)

        return wrapper

    return decorator


# ------------------------------------------------------------------------------------------------
# Reader: the second terminal
# ------------------------------------------------------------------------------------------------


def read_live_operations(
    config: Any = None,
    *,
    path: Optional[Any] = None,
    now_utc: Optional[datetime] = None,
    stale_after_seconds: Optional[float] = None,
    keep_finished: int = 5,
) -> Dict[str, Any]:
    """Read every live progress record without a database connection.

    Each record is reconciled with reality before it is returned:

    * process gone while ``running`` -> ``interrupted`` (a phantom is never reported as active);
    * process alive but no progress for ``stale_after_seconds`` -> ``stalled``;
    * finished states are reported exactly as recorded.
    """
    base = status_directory(config, path)
    now_dt = _utc_now(now_utc)
    operations: List[Dict[str, Any]] = []
    active = 0
    if base.is_dir():
        for record_path in sorted(base.glob("op-*.json")):
            record = _read_record(record_path)
            if record is None:
                continue
            state = str(record.get("state") or STATE_RUNNING).lower()
            alive = _pid_alive(record.get("pid"))
            updated = _parse_iso(record.get("updated_utc"))
            progress_seen = _parse_iso(record.get("last_progress_utc")) or updated
            heartbeat_age = (now_dt - updated).total_seconds() if updated else None
            progress_age = (now_dt - progress_seen).total_seconds() if progress_seen else None
            stall_limit = float(
                stale_after_seconds
                if stale_after_seconds is not None
                else max(DEFAULT_STALL_SECONDS, float(record.get("stall_seconds") or 0.0) or DEFAULT_STALL_SECONDS)
            )
            stalled = bool(
                state == STATE_RUNNING
                and progress_age is not None
                and progress_age >= stall_limit
            )
            if state == STATE_RUNNING and alive is False:
                state = STATE_INTERRUPTED
            elif state == STATE_RUNNING and stalled:
                state = STATE_STALLED
            is_active = state in (STATE_RUNNING, STATE_STALLED) and alive is not False
            if is_active:
                active += 1
            entry = dict(record)
            entry.update(
                {
                    "state": state,
                    "recorded_state": str(record.get("state") or ""),
                    "active": is_active,
                    "pid_alive": alive,
                    "heartbeat_age_seconds": None if heartbeat_age is None else round(heartbeat_age, 1),
                    "progress_age_seconds": None if progress_age is None else round(progress_age, 1),
                    "stalled": stalled or state == STATE_STALLED,
                    "path": str(record_path),
                    # A refusal stays a refusal in every view, with its exact reason.
                    "refused": state == STATE_REFUSED,
                    "refusal_reason": str(record.get("refusal_reason") or ""),
                    "refusal_code": str(record.get("refusal_code") or ""),
                    "stage_total": record.get("stage_total"),
                    "stage_processed": record.get("stage_processed"),
                }
            )
            operations.append(entry)
    operations.sort(
        key=lambda item: (not item.get("active"), str(item.get("started_utc") or "")),
    )
    finished = [item for item in operations if not item.get("active")]
    finished.sort(key=lambda item: str(item.get("finished_utc") or item.get("updated_utc") or ""), reverse=True)
    selected = [item for item in operations if item.get("active")] + finished[: max(0, int(keep_finished))]
    return {
        "schema": SCHEMA,
        "available": base.is_dir(),
        "directory": str(base),
        "as_of_utc": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read_only": True,
        "database_writes": 0,
        "active": active,
        "operations": selected,
        "finished": len(finished),
    }


def _operation_line(entry: Mapping[str, Any]) -> str:
    state = str(entry.get("state") or "unknown").upper()
    prefix = "▶" if entry.get("active") else {
        STATE_COMPLETED.upper(): "■",
        STATE_FAILED.upper(): "✗",
        STATE_INTERRUPTED.upper(): "⏸",
        STATE_CANCELLED.upper(): "⊘",
        STATE_REFUSED.upper(): "⚠",
        STATE_STALLED.upper(): "!",
    }.get(state, "·")
    bits = [f"{prefix} {state:<11}", str(entry.get("label") or entry.get("operation") or "operation")]
    bits.append(f"pid {entry.get('pid')}")
    if entry.get("active"):
        stage_total = entry.get("stage_total")
        stage_text = f"stage {entry.get('stage') or 'working'}"
        if stage_total:
            stage_text += f" {entry.get('stage_processed') or 0}/{stage_total}"
        bits.append(stage_text)
        total = entry.get("total")
        processed = entry.get("processed", 0)
        if total:
            bits.append(f"{processed}/{total} {format_percent(entry.get('percent'))}")
        else:
            bits.append(f"{processed} done (total unknown)")
        bits.append(f"elapsed {format_seconds(entry.get('elapsed_seconds'))}")
        rate = entry.get("rate_per_second")
        if rate:
            bits.append(f"rate {format_rate(float(rate))}")
        eta = entry.get("eta_seconds")
        if eta is not None:
            bits.append(f"eta {format_seconds(float(eta))}")
        heartbeat_age = entry.get("heartbeat_age_seconds")
        bits.append(
            "heartbeat unknown"
            if heartbeat_age is None
            else f"heartbeat {format_seconds(float(heartbeat_age))} ago"
        )
    else:
        finished = str(entry.get("finished_utc") or entry.get("updated_utc") or "")
        if finished:
            bits.append(f"finished {finished}")
        stage_total = entry.get("stage_total")
        if stage_total:
            bits.append(
                f"stage {entry.get('stage') or 'working'} "
                f"{entry.get('stage_processed') or 0}/{stage_total}"
            )
    if entry.get("refusal_reason"):
        bits.append(f"refused: {entry.get('refusal_reason')}")
    line = "  " + " | ".join(b for b in bits if b)
    if entry.get("stalled"):
        line += "  [STALLED]"
    return line


def render_live_operations(report: Mapping[str, Any], *, width: int = 0) -> str:
    """Compact operator view of live operations (used by ``progress --live`` and menu 4/5)."""
    limit = int(width or 0)
    operations = report.get("operations") or []
    lines = ["MusicVault — live operations (read-only, no database writes, 0 network calls)"]
    active = int(report.get("active") or 0)
    lines.append(
        f"  Active operations: {active}"
        + ("" if report.get("available") else "  (no live progress directory yet)")
    )
    if not operations:
        lines.append("  No operation has reported progress yet (nothing running, nothing recent).")
        lines.append(f"  Records: {report.get('directory', '')}")
        return "\n".join(lines)
    for entry in operations:
        lines.append(_operation_line(entry))
        current = entry.get("current") or {}
        current_bits = [
            str(current.get("name") or ""),
            f"via {current['provider']}" if current.get("provider") else "",
            str(current.get("operation") or ""),
        ]
        current_text = " · ".join(bit for bit in current_bits if bit)
        if current_text:
            lines.append(f"      current: {current_text}")
        counters = entry.get("counters") or {}
        shown = " ".join(
            f"{name}={counters[name]}"
            for name in COUNTER_FIELDS
            if counters.get(name)
        )
        flags = " ".join(
            f"{name}={entry.get('flags', {}).get(name)}"
            for name in FLAG_FIELDS
            if (entry.get("flags") or {}).get(name)
        )
        if shown or flags:
            lines.append(f"      counters: {shown or 'none'}" + (f" | {flags}" if flags else ""))
        messages = entry.get("messages") or []
        if messages:
            lines.append(f"      last: {messages[-1]}")
        if entry.get("detail"):
            lines.append(f"      detail: {str(entry.get('detail'))[:200]}")
    if limit:
        wrapped: List[str] = []
        for line in lines:
            wrapped.extend(
                [line] if len(line) <= limit else [line[: max(1, limit - 1)] + "…"]
            )
        lines = wrapped
    return "\n".join(lines)


def render_live_block(config: Any = None, *, path: Optional[Any] = None, now_utc: Optional[datetime] = None) -> str:
    return render_live_operations(read_live_operations(config, path=path, now_utc=now_utc))


def render_progress_json(config: Any = None, *, path: Optional[Any] = None) -> Dict[str, Any]:
    """Machine-readable status for a second terminal or a script."""
    return read_live_operations(config, path=path)
