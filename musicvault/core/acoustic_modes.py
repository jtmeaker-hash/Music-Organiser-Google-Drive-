"""Explicit acoustic operating modes (v2.2.5, Workstream A).

Production finding (v2.2.4): acoustics were a compulsory gate. A 250-track reanalysis produced 174
high/medium-confidence BPM measurements and 33 key measurements, yet only three newly resolved
metadata fields and no new durable decisions. Meanwhile catalogue evidence that was already strong
could not advance until acoustic work finished, and a missing acoustic row was read as "no
evidence" rather than "no acoustic evidence".

This module makes acoustics an *assistant* with five explicit modes:

* ``disabled``          -- never analyse, never recommend analysis;
* ``targeted``          -- analyse only an explicitly requested file/field (the default);
* ``missing_evidence``  -- analyse a field only when no acoustic row exists for it;
* ``outdated_evidence`` -- analyse a field only when its stored row is historical;
* ``full``              -- analyse every unresolved field.

Rules that hold in every mode:

1. A field that is already resolved, or whose catalogue evidence is sufficient, is never analysed.
2. Stored evidence is never deleted or invalidated because the analyzer version changed. Old
   evidence is *historical*, not current, and it is reported as such.
3. A missing acoustic row never vetoes a catalogue decision. That rule lives in
   :mod:`musicvault.core.authority_contract`; this module only decides whether analysis is worth
   running.
4. Every recommendation carries one explicit reason code, so the operator can see why audio would
   be downloaded.

The module is pure: no database read, no network call, no write.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Sequence

from .acoustic_evidence import (
    ACOUSTIC_FIELD_MIN_VERSIONS,
    analyzer_version_supports_field,
    analyzer_version_tuple,
)

ACOUSTIC_MODES_VERSION = "v2.2.5_acoustic_modes"

MODE_DISABLED = "disabled"
MODE_TARGETED = "targeted"
MODE_MISSING = "missing_evidence"
MODE_OUTDATED = "outdated_evidence"
MODE_FULL = "full"

MODES: tuple = (MODE_DISABLED, MODE_TARGETED, MODE_MISSING, MODE_OUTDATED, MODE_FULL)
DEFAULT_MODE = MODE_TARGETED

MODE_ALIASES: Dict[str, str] = {
    "off": MODE_DISABLED,
    "none": MODE_DISABLED,
    "disabled": MODE_DISABLED,
    "targeted": MODE_TARGETED,
    "on_demand": MODE_TARGETED,
    "ondemand": MODE_TARGETED,
    "requested": MODE_TARGETED,
    "missing": MODE_MISSING,
    "missing_evidence": MODE_MISSING,
    "outdated": MODE_OUTDATED,
    "outdated_evidence": MODE_OUTDATED,
    "stale": MODE_OUTDATED,
    "full": MODE_FULL,
    "all": MODE_FULL,
}

# Evidence classes. "historical" is preserved evidence from an analyzer that cannot supply the
# field under the current algorithm; it is never reported as current.
EVIDENCE_CURRENT = "current"
EVIDENCE_HISTORICAL = "historical"
EVIDENCE_MISSING = "missing"

# Recommendation reason codes (operator-facing vocabulary; keep stable).
REASON_FIELD_RESOLVED = "field_already_resolved"
REASON_CATALOGUE_SUFFICIENT = "catalogue_evidence_sufficient"
REASON_MODE_DISABLED = "acoustic_mode_disabled"
REASON_NOT_REQUESTED = "targeted_mode_not_requested"
REASON_EVIDENCE_MISSING = "acoustic_evidence_missing"
REASON_EVIDENCE_HISTORICAL = "acoustic_evidence_historical"
REASON_EVIDENCE_CURRENT_INSUFFICIENT = "acoustic_evidence_current_insufficient"
REASON_EXPLICIT_FORCE = "explicit_operator_force"
REASON_FIELD_NOT_ACOUSTIC = "field_not_acoustically_measurable"

ACOUSTIC_FIELDS: tuple = ("bpm", "key")


def normalize_mode(value: Any, *, default: str = DEFAULT_MODE) -> str:
    """Return one canonical mode name. An unknown value is an error, never a silent fallback."""
    text = str(value or "").strip().casefold()
    if not text:
        return normalize_mode(default, default=DEFAULT_MODE)
    if text in MODES:
        return text
    if text in MODE_ALIASES:
        return MODE_ALIASES[text]
    raise ValueError(
        f"unknown acoustic mode {value!r}; expected one of {', '.join(MODES)}"
    )


def mode_from_config(config: Any, *, default: str = DEFAULT_MODE) -> str:
    """Read ``ACOUSTIC_MODE`` from configuration. A blank value means the targeted default."""
    raw = ""
    getter = getattr(config, "get", None)
    if callable(getter):
        raw = str(getter("ACOUSTIC_MODE", "") or "")
    return normalize_mode(raw, default=default)


def is_enabled(mode: Any) -> bool:
    return normalize_mode(mode) != MODE_DISABLED


def evidence_class(analyzer_version: Any, field: str) -> str:
    """Classify stored evidence for one field as current, historical or missing.

    An unparseable or empty version is ``missing`` for that field: it cannot be proven current and
    it cannot be placed on the version timeline either.
    """
    name = str(field or "").strip().lower()
    if name not in ACOUSTIC_FIELDS:
        return EVIDENCE_MISSING
    version = str(analyzer_version or "").strip()
    if not version or not analyzer_version_tuple(version):
        return EVIDENCE_MISSING
    return EVIDENCE_CURRENT if analyzer_version_supports_field(version, name) else EVIDENCE_HISTORICAL


def evidence_summary(analysis: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Report stored evidence per field without changing it.

    ``preserved`` is always true when a row exists: the mode contract never deletes evidence.
    """
    row = dict(analysis or {})
    version = str(row.get("analyzer_version") or "")
    status = str(row.get("status") or "")
    out: Dict[str, Any] = {
        "present": bool(row),
        "status": status,
        "analyzer_version": version or "missing",
        "field_min_versions": dict(ACOUSTIC_FIELD_MIN_VERSIONS),
        "preserved": bool(row),
    }
    for field in ACOUSTIC_FIELDS:
        stored = row.get(field)
        has_value = stored is not None and str(stored).strip() != ""
        out[field] = {
            "stored": has_value,
            "evidence_class": evidence_class(version, field) if has_value else EVIDENCE_MISSING,
        }
    return out


def recommend(
    mode: Any,
    *,
    field: str,
    field_resolved: bool = False,
    catalogue_sufficient: bool = False,
    analysis: Optional[Mapping[str, Any]] = None,
    requested: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """Decide whether one field should be analysed, with one explicit reason.

    ``requested`` is the operator's explicit on-demand request for this file/field. ``force`` is an
    explicit reanalysis of outdated evidence. Neither can override a resolved field or sufficient
    catalogue evidence unless ``force`` is set, and ``force`` is reported as such.
    """
    name = str(field or "").strip().lower()
    canonical = normalize_mode(mode)
    row = dict(analysis or {})
    version = str(row.get("analyzer_version") or "")
    stored = row.get(name)
    has_value = stored is not None and str(stored).strip() != ""
    klass = evidence_class(version, name) if has_value else EVIDENCE_MISSING

    def decision(analyse: bool, reason: str, detail: str = "") -> Dict[str, Any]:
        return {
            "mode": canonical,
            "field": name,
            "analyse": bool(analyse),
            "reason": reason,
            "detail": detail,
            "evidence_class": klass,
            "evidence_preserved": bool(row),
            "requested": bool(requested),
            "force": bool(force),
        }

    if name not in ACOUSTIC_FIELDS:
        return decision(False, REASON_FIELD_NOT_ACOUSTIC, f"{name or 'field'} is not measured from audio")
    if force:
        return decision(True, REASON_EXPLICIT_FORCE, "operator requested an explicit reanalysis")
    if field_resolved:
        return decision(False, REASON_FIELD_RESOLVED, "the field already has a resolved value")
    if catalogue_sufficient:
        return decision(
            False,
            REASON_CATALOGUE_SUFFICIENT,
            "recording-specific catalogue evidence is sufficient; audio is not needed",
        )
    if canonical == MODE_DISABLED:
        return decision(False, REASON_MODE_DISABLED, "acoustic analysis is switched off")
    if canonical == MODE_TARGETED and not requested:
        return decision(
            False,
            REASON_NOT_REQUESTED,
            "targeted mode analyses only an explicitly requested file or field",
        )
    if canonical == MODE_MISSING and klass != EVIDENCE_MISSING:
        return decision(
            False,
            REASON_EVIDENCE_HISTORICAL if klass == EVIDENCE_HISTORICAL else REASON_EVIDENCE_CURRENT_INSUFFICIENT,
            "missing-evidence mode does not reanalyse stored evidence",
        )
    if canonical == MODE_OUTDATED and klass != EVIDENCE_HISTORICAL:
        return decision(
            False,
            REASON_EVIDENCE_MISSING if klass == EVIDENCE_MISSING else REASON_EVIDENCE_CURRENT_INSUFFICIENT,
            "outdated-evidence mode analyses only historical evidence",
        )
    if klass == EVIDENCE_CURRENT:
        return decision(
            False,
            REASON_EVIDENCE_CURRENT_INSUFFICIENT,
            "current-version evidence exists and is not re-run at the same analyzer version",
        )
    if klass == EVIDENCE_HISTORICAL:
        return decision(
            True,
            REASON_EVIDENCE_HISTORICAL,
            f"stored evidence predates the {name} minimum analyzer version",
        )
    return decision(True, REASON_EVIDENCE_MISSING, f"no stored {name} evidence exists")


def plan(
    mode: Any,
    tracks: Iterable[Mapping[str, Any]],
    *,
    requested_ids: Optional[Iterable[str]] = None,
    force_ids: Optional[Iterable[str]] = None,
    fields: Sequence[str] = ACOUSTIC_FIELDS,
) -> Dict[str, Any]:
    """Build a read-only acoustic work plan for many tracks.

    Each track mapping may carry ``file_id``, ``fields`` (``{name: {"resolved": bool}}``),
    ``catalogue_sufficient`` (``{name: bool}``) and ``analysis`` (the stored row). The result counts
    one decision per track and field and never exceeds the number of tracks.
    """
    canonical = normalize_mode(mode)
    requested = {str(item) for item in (requested_ids or []) if str(item).strip()}
    forced = {str(item) for item in (force_ids or []) if str(item).strip()}
    decisions = []
    counts = {
        "tracks": 0,
        "fields_considered": 0,
        "analyse": 0,
        "skip": 0,
        "by_reason": {},
        "by_field": {name: 0 for name in ACOUSTIC_FIELDS},
    }
    for track in tracks or []:
        fid = str(track.get("file_id") or "")
        if not fid:
            continue
        counts["tracks"] += 1
        resolved = dict(track.get("fields") or {})
        sufficient = dict(track.get("catalogue_sufficient") or {})
        analysis = track.get("analysis") or {}
        for name in fields:
            if name not in ACOUSTIC_FIELDS:
                continue
            counts["fields_considered"] += 1
            entry = recommend(
                canonical,
                field=name,
                field_resolved=bool((resolved.get(name) or {}).get("resolved")),
                catalogue_sufficient=bool(sufficient.get(name)),
                analysis=analysis,
                requested=fid in requested,
                force=fid in forced,
            )
            decisions.append({"file_id": fid, **entry})
            counts["by_reason"][entry["reason"]] = counts["by_reason"].get(entry["reason"], 0) + 1
            if entry["analyse"]:
                counts["analyse"] += 1
                counts["by_field"][name] += 1
            else:
                counts["skip"] += 1
    return {
        "version": ACOUSTIC_MODES_VERSION,
        "mode": canonical,
        "default_mode": DEFAULT_MODE,
        "modes": list(MODES),
        "read_only": True,
        "network_requests": 0,
        "downloads": 0,
        "counts": counts,
        "decisions": decisions,
        "note": (
            "Acoustics assist advancement. A missing or historical acoustic row never blocks a "
            "catalogue decision, and stored evidence is preserved in every mode."
        ),
    }


def describe_modes() -> Dict[str, Any]:
    """Machine-readable mode catalogue for the menu and the report."""
    return {
        "version": ACOUSTIC_MODES_VERSION,
        "default": DEFAULT_MODE,
        "modes": {
            MODE_DISABLED: "no acoustic work and no acoustic recommendation",
            MODE_TARGETED: "explicit on-demand analysis only (default)",
            MODE_MISSING: "analyse a field only when no acoustic row exists",
            MODE_OUTDATED: "analyse a field only when its stored row is historical",
            MODE_FULL: "analyse every unresolved field",
        },
        "fields": list(ACOUSTIC_FIELDS),
        "field_min_versions": dict(ACOUSTIC_FIELD_MIN_VERSIONS),
        "preserves_evidence": True,
        "compulsory_gate": False,
    }
