"""
Live research progress: display-only resolution of effective track metadata.

Everything in this module is pure with respect to persistence and the network:
- no provider calls, no HTTP, no database reads or writes, no candidate mutation;
- `resolve_display_fields` calls the existing resolver (`build_track_proposal`) on evidence that
  is already available, and never invents a value, promotes confidence or changes a decision.

A display failure degrades to `Unknown` for that field instead of interrupting a research run.
"""
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..models import Candidate, TrackMetadata
from .matcher import format_display_bpm, is_valid_camelot, normalize_key_to_camelot
from .rules import build_track_proposal

STATE_RESOLVED = "resolved"
STATE_RETAINED = "retained"
STATE_PROVISIONAL = "provisional"
STATE_MISSING = "missing"
STATE_CONFLICT = "conflict"

UNKNOWN_LABEL = "Unknown"
CONFLICT_LABEL = "Conflict"

FIELD_ORDER = ("genre", "subgenre", "key", "bpm")
CONFIDENCE_RANK = {"HIGH": 3, "MEDIUM": 2, "LOW": 1, "": 0}

# Textual markers keep meaning visible when ANSI colour is unavailable or disabled.
STATE_MARKERS = {STATE_RETAINED: "~", STATE_PROVISIONAL: "*"}
LEGEND = (
    "legend: ~ = safely retained prior value | * = provisional/low-confidence (review only) | "
    "Unknown = no resolved value | Conflict = unresolved disagreement"
)

_RETAINED_REASON_HINTS = ("embedded tag only", "retained", "preserved")

DEFER_REASON_LABELS = {
    "provider_cooldown": "provider cooldown",
    "provider_request_budget": "provider request budget",
    "provider_blocked": "provider blocked",
    "no_applicable_provider": "no applicable provider",
    "provider_deferred_primary_incomplete": "waiting on primary provider",
    "provider_auth_or_quota": "provider auth/quota block",
    "unknown": "unrecorded reason",
}

# Terminal status labels stay close to the existing raw status values for script compatibility.
STATUS_LABELS = {
    "success": "success",
    "partial": "partial",
    "no_match": "no_match",
    "retryable_failure": "retry",
    "permanent_unsupported": "unsupported",
    "unresolved": "blocked",
}

_ANSI = {
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "red": "\x1b[31m",
    "grey": "\x1b[90m",
}


@dataclass
class DisplayField:
    """One resolved display value plus the confidence/state the resolver already assigned."""

    field: str
    value: str
    confidence: str = ""
    state: str = STATE_MISSING
    reason: str = ""
    hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "confidence": self.confidence,
            "state": self.state,
            "reason": self.reason,
            "hint": self.hint,
        }


def should_use_color(stream: Any = None) -> bool:
    """Honour NO_COLOR, TERM=dumb, piped/non-TTY output and an explicit MUSICVAULT_NO_COLOR opt-out."""
    import os
    import sys

    if os.environ.get("NO_COLOR") or os.environ.get("MUSICVAULT_NO_COLOR"):
        return False
    if (os.environ.get("TERM") or "").strip().lower() == "dumb":
        return False
    target = stream if stream is not None else sys.stdout
    isatty = getattr(target, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return False


def _display_bpm(raw: Any) -> str:
    """Integer BPM for display only; the stored measurement is never rewritten here."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or stripped.upper() in {"CONFLICT", "NONE", "UNKNOWN"}:
            return ""
        try:
            raw = float(stripped)
        except ValueError:
            return ""
    try:
        return format_display_bpm(int(round(float(raw)))) or ""
    except (TypeError, ValueError):
        return ""


def _display_key(raw: Any) -> str:
    """Camelot notation when reliably convertible, otherwise the existing validated notation."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text or text.upper() == "CONFLICT":
        return ""
    camelot = normalize_key_to_camelot(text)
    if is_valid_camelot(camelot):
        return camelot
    if is_valid_camelot(text):
        return text
    return text


def _is_retained_reason(reason: str) -> bool:
    low = (reason or "").lower()
    return any(hint in low for hint in _RETAINED_REASON_HINTS)


def _field_state(field_name: str, value: str, confidence: str, reason: str) -> str:
    if value == CONFLICT_LABEL:
        return STATE_CONFLICT
    if not value:
        return STATE_MISSING
    if _is_retained_reason(reason):
        return STATE_RETAINED
    if (confidence or "").upper() == "LOW":
        return STATE_PROVISIONAL
    return STATE_RESOLVED


def unknown_fields(reason: str = "") -> Dict[str, DisplayField]:
    """All-Unknown display fields (used when nothing is resolved, e.g. a deferred track)."""
    return {
        name: DisplayField(field=name, value="", state=STATE_MISSING, reason=reason)
        for name in FIELD_ORDER
    }


def resolve_display_fields(
    meta: Optional[TrackMetadata],
    candidates: Sequence[Candidate],
    artist_rules: Optional[Iterable[Any]] = None,
    file_id: str = "",
    hdrr_policy: Optional[Dict[str, Any]] = None,
    user_overrides: Optional[Dict[str, str]] = None,
) -> Dict[str, DisplayField]:
    """
    Resolve genre/subgenre/key/BPM for display through the existing proposal resolver.

    Uses only already-stored candidates and track metadata. Missing values stay missing, conflicts
    stay conflicts, provisional values keep their low confidence, and retained embedded values are
    labelled as retained instead of being presented as verified evidence.
    """
    if meta is None:
        return unknown_fields("no track metadata")
    try:
        proposal = build_track_proposal(
            meta,
            list(candidates or []),
            artist_rules=list(artist_rules) if artist_rules is not None else None,
            file_id=file_id,
            hdrr_policy=hdrr_policy,
            user_overrides=user_overrides,
        )
    except Exception as exc:  # display must never break research
        return unknown_fields(f"resolver_error: {type(exc).__name__}")
    return display_fields_from_proposal(proposal)


def resolve_display_fields_detailed(
    meta: Optional[TrackMetadata],
    candidates: Sequence[Candidate],
    artist_rules: Optional[Iterable[Any]] = None,
    file_id: str = "",
    hdrr_policy: Optional[Dict[str, Any]] = None,
    user_overrides: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, DisplayField], Dict[str, Any]]:
    """Resolve display fields **and** return the authoritative proposal that produced them.

    Read-only surfaces that used to rebuild their own evidence lists (``resolve-preview``) can
    consume this instead, so field values, confidence, reasons and the accepted/rejected evidence
    description all come from one decision object.
    """
    if meta is None:
        return unknown_fields("no track metadata"), {}
    try:
        proposal = build_track_proposal(
            meta,
            list(candidates or []),
            artist_rules=list(artist_rules) if artist_rules is not None else None,
            file_id=file_id,
            hdrr_policy=hdrr_policy,
            user_overrides=user_overrides,
        )
    except Exception as exc:  # display must never break research
        return unknown_fields(f"resolver_error: {type(exc).__name__}"), {}
    return display_fields_from_proposal(proposal), proposal


def display_fields_from_proposal(proposal: Dict[str, Any]) -> Dict[str, DisplayField]:
    """Render one authoritative proposal as display fields (pure; no I/O)."""
    evidence = proposal.get("field_evidence") or {}
    out: Dict[str, DisplayField] = {}
    for name in FIELD_ORDER:
        raw = proposal.get(name)
        info = evidence.get(name) or {}
        confidence = str(info.get("confidence") or "")
        reason = str(info.get("decision_reason") or "")
        hint = str(info.get("hint") or "")
        # `field_decision` explains recording support; the proposal's per-field confidence text
        # carries the retained/unverified provenance ("embedded tag only (unverified)").
        if name in ("bpm", "key"):
            provenance = str(proposal.get(f"{name}_confidence") or "")
            if provenance and provenance.lower() not in reason.lower():
                reason = f"{reason}; {provenance}" if reason else provenance

        if isinstance(raw, str) and raw.strip().upper() == "CONFLICT":
            value = CONFLICT_LABEL
        elif name == "bpm":
            value = _display_bpm(raw)
        elif name == "key":
            value = _display_key(raw)
        else:
            value = str(raw).strip() if isinstance(raw, str) else (str(raw) if raw else "")

        state = _field_state(name, value, confidence, reason)
        out[name] = DisplayField(
            field=name,
            value=value,
            confidence=confidence,
            state=state,
            reason=reason,
            hint=hint,
        )
    return out


def _color_for(field_value: DisplayField) -> str:
    if field_value.state in (STATE_MISSING, STATE_CONFLICT):
        return "red"
    if field_value.state == STATE_RETAINED:
        return "grey"
    confidence = (field_value.confidence or "").upper()
    if confidence == "HIGH":
        return "green"
    if confidence in ("MEDIUM", "LOW"):
        return "yellow"
    return "yellow" if field_value.state == STATE_PROVISIONAL else ""


def render_metadata_line(fields: Dict[str, DisplayField], color: bool = False) -> str:
    """Render `    - Genre - Subgenre - Key - BPM` with optional per-field colour."""
    parts: List[str] = []
    for name in FIELD_ORDER:
        item = fields.get(name) or DisplayField(field=name, value="")
        label = item.value or (CONFLICT_LABEL if item.state == STATE_CONFLICT else UNKNOWN_LABEL)
        marker = STATE_MARKERS.get(item.state, "")
        token = f"{label}{marker}"
        if color:
            code = _ANSI.get(_color_for(item))
            if code:
                token = f"{code}{token}\x1b[0m"
        parts.append(token)
    return "    - " + " - ".join(parts)


def short_track_name(name: str, width: int = 44) -> str:
    """Bounded filename for compact mobile output (existing 44-char progress width)."""
    text = (name or "").strip() or "(unnamed)"
    if width <= 0 or len(text) <= width:
        return text
    return text[:width]


@dataclass
class ResearchProgressEvent:
    """A single research queue position: attempted, deferred without attempt, or unattempted."""

    kind: str
    index: int
    total: int
    name: str
    file_id: str = ""
    status: str = ""
    candidate_count: int = 0
    candidates: Sequence[Candidate] = field(default_factory=tuple)
    reason_code: str = ""
    reason: str = ""
    retry_until_utc: str = ""


@dataclass
class ResearchProgressTotals:
    """Track-level running totals (deliberately separate from provider HTTP counters)."""

    success: int = 0
    partial: int = 0
    no_match: int = 0
    failed_retryable: int = 0
    failed_permanent: int = 0
    blocked: int = 0
    deferred: int = 0
    completed: int = 0
    attempted: int = 0

    def observe(self, status: str) -> None:
        if status == "success":
            self.success += 1
        elif status == "partial":
            self.partial += 1
        elif status == "no_match":
            self.no_match += 1
        elif status == "retryable_failure":
            self.failed_retryable += 1
        elif status == "permanent_unsupported":
            self.failed_permanent += 1
        elif status == "unresolved":
            self.blocked += 1

    def summary(self) -> str:
        return (
            f"success={self.success} partial={self.partial} no_match={self.no_match} "
            f"retryable={self.failed_retryable} permanent={self.failed_permanent} "
            f"blocked={self.blocked} deferred={self.deferred} completed={self.completed}"
        )


class ResearchProgressReporter:
    """
    Compact, mobile/Termux-friendly progress renderer for `musicvault research`.

    Keeps the existing `[current/total] name -> status (N candidates, Xs)` line and adds the
    resolved `Genre - Subgenre - Key - BPM` line underneath, deferral lines with a machine-readable
    reason, and periodic running totals with an ETA for the current pass only.
    """

    def __init__(
        self,
        total: int,
        write: Callable[[str], None],
        color: bool = False,
        verbose: bool = False,
        clock: Callable[[], float] = None,
        name_width: int = 44,
        totals_every: int = 5,
        totals_seconds: float = 20.0,
        artist_rules: Optional[Iterable[Any]] = None,
        started_at: Optional[float] = None,
    ):
        import time as _time

        self.total = max(0, int(total))
        self._write = write
        self.color = bool(color)
        self.verbose = bool(verbose)
        self._clock = clock or _time.monotonic
        self._started = float(started_at) if started_at is not None else self._clock()
        self._last_totals_at = self._started
        self.name_width = name_width
        self.totals_every = max(1, int(totals_every))
        self.totals_seconds = max(1.0, float(totals_seconds))
        self.artist_rules = list(artist_rules) if artist_rules is not None else None
        self.totals = ResearchProgressTotals()
        self.deferred_ranges: List[tuple[int, int, str]] = []
        self.eta_printed = False
        self._legend_shown = False
        self._deferred_open: Optional[Dict[str, Any]] = None

    # --- helpers ---

    def _emit(self, text: str) -> None:
        self._write(text)

    def _maybe_legend(self, fields: Dict[str, DisplayField]) -> None:
        if self._legend_shown or self.color:
            return
        if any(item.state in STATE_MARKERS for item in fields.values()):
            self._emit(f"    {LEGEND}")
            self._legend_shown = True

    def _record_deferred_range(self, index: int, reason_code: str) -> None:
        if (
            self._deferred_open is not None
            and self._deferred_open["reason_code"] == reason_code
            and self._deferred_open["end"] == index - 1
        ):
            self._deferred_open["end"] = index
            return
        self._close_deferred_range()
        self._deferred_open = {"start": index, "end": index, "reason_code": reason_code}

    def _close_deferred_range(self) -> None:
        if self._deferred_open is None:
            return
        self.deferred_ranges.append(
            (self._deferred_open["start"], self._deferred_open["end"], self._deferred_open["reason_code"])
        )
        self._deferred_open = None

    # --- events ---

    def attempt(self, event: ResearchProgressEvent, meta: Optional[TrackMetadata] = None) -> None:
        elapsed = self._clock() - self._started
        self.totals.attempted += 1
        self.totals.observe(event.status)
        if event.status in ("success", "partial", "no_match"):
            self.totals.completed += 1
        label = STATUS_LABELS.get(event.status, event.status or "unknown")
        self._emit(
            f"  [{event.index}/{event.total}] {short_track_name(event.name, self.name_width)} -> "
            f"{label} ({event.candidate_count} candidates, {elapsed:.1f}s)"
        )
        fields = resolve_display_fields(
            meta, event.candidates, artist_rules=self.artist_rules, file_id=""
        )
        self._emit(render_metadata_line(fields, color=self.color))
        self._maybe_legend(fields)
        self._emit_totals_if_due(event.index, elapsed)

    def deferred(self, event: ResearchProgressEvent, meta: Optional[TrackMetadata] = None) -> None:
        elapsed = self._clock() - self._started
        self.totals.deferred += 1
        label = DEFER_REASON_LABELS.get(event.reason_code, event.reason_code or "unrecorded reason")
        retry = f", retry_after={event.retry_until_utc}" if event.retry_until_utc else ""
        self._emit(
            f"  [{event.index}/{event.total}] {short_track_name(event.name, self.name_width)} -> "
            f"deferred ({label}){retry} | reason={event.reason_code or 'unknown'} ({elapsed:.1f}s)"
        )
        fields = resolve_display_fields(
            meta, event.candidates, artist_rules=self.artist_rules, file_id=""
        )
        self._emit(render_metadata_line(fields, color=self.color))
        self._maybe_legend(fields)
        self._record_deferred_range(event.index, event.reason_code or "unknown")
        self._emit_totals_if_due(event.index, elapsed)

    def _emit_totals_if_due(self, index: int, elapsed: float) -> None:
        now = self._clock()
        if (
            self.totals.attempted % self.totals_every != 0
            and (now - self._last_totals_at) < self.totals_seconds
        ):
            return
        self._last_totals_at = now
        eta = self.eta_seconds()
        if eta is not None:
            self.eta_printed = True
        eta_text = f" | eta_this_pass={_format_seconds(eta)}" if eta is not None else ""
        self._emit(f"    running: {self.totals.summary()}{eta_text}")

    def eta_seconds(self) -> Optional[float]:
        """ETA for the remaining queue positions of this pass only, from measured throughput."""
        if self.totals.attempted < 2:
            return None
        remaining = max(0, self.total - self.totals.attempted - self.totals.deferred)
        if remaining <= 0:
            return None
        elapsed = self._clock() - self._started
        per_attempt = elapsed / float(self.totals.attempted)
        return per_attempt * remaining

    def finish(self) -> List[str]:
        """Return non-verbose deferral range digests (no re-printing of per-position lines)."""
        self._close_deferred_range()
        if self.verbose or not self.deferred_ranges:
            return []
        lines = []
        for start, end, reason_code in self.deferred_ranges:
            if start == end:
                continue  # already printed as its own position line
            label = DEFER_REASON_LABELS.get(reason_code, reason_code or "unrecorded reason")
            lines.append(f"  deferred [{start}-{end}] ({label}) reason={reason_code}")
        return lines


def _format_seconds(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"
