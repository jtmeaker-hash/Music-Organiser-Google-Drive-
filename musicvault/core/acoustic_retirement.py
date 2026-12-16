"""Owner Phase 02 hard retirement of all acoustic evidence (v2.2.10).

The owner explicitly rejects **all** acoustic evidence, not only new scans. This module is the one
central gate every consumer reads before a candidate is resolved, a durable decision is selected, a
replay or import is run, a plan is built or an executor writes anything.

Hard rules implemented here:

1. Acoustic evidence is retired. No acoustic DSP, scan, queue, fallback, CLI command or hidden
   automatic invocation may run. Legacy entry points return an explicit RETIRED/no-op result
   without reading audio or creating jobs.
2. No acoustic result is active evidence for BPM, key, genre, identity, confidence, routing,
   completion, or Sheet writes.
3. Provenance is inspected in every representation: ``local_acoustic``, ``Local Acoustic DSP``,
   old analyzer versions, ``durable_decision``, ``key_only_recovery`` and mixed/indirect provenance.
4. Unknown provenance is **never** silently assumed non-acoustic. A value with empty, persistence-
   only or unrecognised provenance is held for review.
5. Explicit owner/manual authority is preserved. Independently supported catalogue or embedded
   values remain only after authority is recomputed without acoustic contributions.
6. Historical records and backups stay intact. They are marked retired/ineligible, never deleted.
7. Existing Sheet cells and durable decisions derived from acoustics are audited read-only and
   proposed for replacement or review; existing cells are never blindly erased.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ACOUSTIC_RETIREMENT_VERSION = "v2.2.10_acoustic_retirement"
ACOUSTIC_RETIRED = True

# Classification vocabulary (one primary status per provenance list).
STATUS_INDEPENDENT = "independently_supported"
STATUS_MANUAL = "manual_owner_lock"
STATUS_RETIRED_ACOUSTIC = "retired_acoustic"
STATUS_MIXED_RETIRED = "mixed_acoustic_retired"
STATUS_UNKNOWN = "unknown_provenance"

# Hold codes shared by field_contract / authority_contract / routing / planners.
HOLD_ACOUSTIC_RETIRED = "acoustic_evidence_retired"
HOLD_ACOUSTIC_MIXED = "mixed_acoustic_evidence_retired"
HOLD_UNKNOWN_PROVENANCE = "unknown_provenance_hold"

# Families that are acoustic evidence. AcousticBrainz is an acoustic-analysis catalogue and is
# rejected with local DSP evidence.
ACOUSTIC_FAMILIES = frozenset({"local_acoustic", "acousticbrainz", "acoustic_brainz"})

# Known independent (non-acoustic) evidence families. Anything outside this set, the acoustic set
# and the persistence-meta set is treated as unknown provenance and held closed.
KNOWN_INDEPENDENT_FAMILIES = frozenset(
    {
        "musicbrainz",
        "discogs",
        "audiometa",
        "sonovault",
        "getsongbpm",
        "getsongkey",
        "hdrr",
        "hdrr_corroborated",
        "beatport",
        "deezer",
        "spotify",
        "lastfm",
        "itunes",
        "tunebat",
        "wikidata",
        "catalogue",
        "catalog",
        "manual",
        "user",
        "owner",
        "manual_lock",
        "manual_override",
        "user_locked",
        "user_genre",
        "user_subgenre",
        "sheet_user_genre",
        "sheet_user_subgenre",
        "user_confirmed",
        "owner_confirmed",
        "owner_override",
        "verified",
        "manual_confirm",
        "manual_parent_confirm",
        "artist_rule",
        "artist_rules",
        "embedded",
        "embedded_tag",
        "local_tag",
        "recording",
        "recording_specific",
        "isrc",
        "independent",
        "sheet_exact_id",
        "live_sheet",
        "sheet_labelled",
        "owner_taxonomy",
        "manual_classification",
    }
)

MANUAL_FAMILIES = frozenset(
    {
        "manual",
        "user",
        "owner",
        "manual_lock",
        "manual_override",
        "user_locked",
        "user_genre",
        "user_subgenre",
        "sheet_user_genre",
        "sheet_user_subgenre",
        "user_confirmed",
        "owner_confirmed",
        "owner_override",
        "manual_confirm",
        "manual_parent_confirm",
        "manual_classification",
    }
)

# Persistence / bookkeeping labels: they record where a value was stored, never prove that the
# value is independent of acoustic analysis.
META_FAMILIES = frozenset(
    {
        "durable_decision",
        "durable",
        "field_decision",
        "field_decisions",
        "persisted",
        "recovered",
        "recovered_durable",
        "recovery",
        "replay",
        "accepted",
        "correction",
        "review",
        "state",
        "unknown",
        "",
    }
)

_ACOUSTIC_SUBSTRINGS = (
    "local_acoustic",
    "local acoustic",
    "localacoustic",
    "first_party_local_acoustic",
    "acoustic_dsp",
    "acoustic dsp",
    "acoustic_analysis",
    "acoustic_analyses",
    "acoustic analysis",
    "acousticbrainz",
    "acoustic_brainz",
    "acousticbrainz_",
    "local dsp",
    "dsp analyzer",
    "dsp_analyzer",
)

_ANALYZER_RE = re.compile(
    r"(?:\bacoustic\b|\banalyzer\b|\bdsp\b|\bchroma\b)[ _-]*(?:v(?:ersion)?[ _-]*)?\d+\.\d+",
    re.IGNORECASE,
)
_VERSION_ONLY_RE = re.compile(r"\b(?:2\.0\.6(?:\.\d+)?|2\.0\.7|2\.1\.\d+|2\.2\.\d+)\b")

# Reasons that identify a legacy acoustic durable decision even without a family token.
_ACOUSTIC_REASON_TOKENS = (
    "local_acoustic",
    "local acoustic",
    "acoustic",
    "key_only_recovery",
    "analyzer_version",
    "acoustic dsp",
)

LEGACY_RETIRED_MESSAGE = (
    "RETIRED: all acoustic analysis is retired by owner policy (v2.2.10). "
    "No audio was read, no job was created and no acoustic result is active evidence."
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tokens(provenance: Iterable[Any]) -> List[str]:
    out: List[str] = []
    for item in provenance or []:
        if item is None:
            continue
        raw = str(item).strip()
        if not raw:
            continue
        # Keep a compact token as well as the raw phrase; classification inspects both.
        token = re.sub(r"[\s./:-]+", "_", raw.casefold()).strip("_")
        token = re.sub(r"_+", "_", token)
        out.append(token)
    return out


def is_acoustic_evidence_token(token: Any) -> bool:
    """True for any provenance token that names acoustic evidence (case/space tolerant)."""
    raw = str(token or "").strip().casefold()
    if not raw:
        return False
    compact = re.sub(r"[\s./:-]+", "_", raw).strip("_")
    compact = re.sub(r"_+", "_", compact)
    if compact in ACOUSTIC_FAMILIES or compact in {"acoustic", "acoustic_evidence"}:
        return True
    if "acoustic" in compact and compact not in {"nonacoustic", "non_acoustic"}:
        return True
    if "acoustic" in raw.replace("-", " "):
        return True
    for marker in _ACOUSTIC_SUBSTRINGS:
        if marker in compact or marker in raw:
            return True
    if _ANALYZER_RE.search(raw) or _ANALYZER_RE.search(compact):
        return True
    return False


def is_retired_analyzer_version(version: Any) -> bool:
    """Any stored acoustic analyzer version is retired; this helper documents provenance checks."""
    text = str(version or "").strip()
    if not text:
        return False
    return bool(_VERSION_ONLY_RE.search(text)) or "acoustic" in text.casefold() or "dsp" in text.casefold()


def decision_reason_is_acoustic(reason: Any) -> bool:
    raw = str(reason or "").strip().casefold()
    if not raw:
        return False
    for marker in _ACOUSTIC_REASON_TOKENS:
        if marker in raw:
            return True
    if _ANALYZER_RE.search(raw):
        return True
    return False


def _classify_family_token(token: str) -> str:
    if not token:
        return "meta"
    if token in META_FAMILIES:
        return "meta"
    if is_acoustic_evidence_token(token):
        return "acoustic"
    if token in MANUAL_FAMILIES:
        return "manual"
    if token in KNOWN_INDEPENDENT_FAMILIES:
        return "independent"
    # A reason sentence may be passed as one string; scan it for a known family.
    for family in KNOWN_INDEPENDENT_FAMILIES:
        if family in token.split("_"):
            return "independent"
    for family in MANUAL_FAMILIES:
        if family in token.split("_"):
            return "manual"
    return "unknown"


def classify_provenance(
    provenance: Iterable[Any] = (),
    *,
    reason: Any = "",
    manual_authority: bool = False,
    analyzer_version: Any = "",
) -> Dict[str, Any]:
    """Classify a provenance representation for acoustic retirement.

    Returns ``{status, hold, code, detail, acoustic_tokens, independent_tokens, manual_tokens,
    unknown_tokens, meta_tokens}``. ``status`` is one of the ``STATUS_*`` constants.
    """
    tokens = _tokens(provenance)
    acoustic_tokens: List[str] = []
    independent_tokens: List[str] = []
    manual_tokens: List[str] = []
    unknown_tokens: List[str] = []
    meta_tokens: List[str] = []
    for token in tokens:
        if token in META_FAMILIES:
            meta_tokens.append(token)
            continue
        kind = _classify_family_token(token)
        if kind == "acoustic":
            acoustic_tokens.append(token)
        elif kind == "manual":
            manual_tokens.append(token)
            independent_tokens.append(token)
        elif kind == "independent":
            independent_tokens.append(token)
        else:
            # Unknown tokens must not hide an acoustic marker, but are still unknown.
            if is_acoustic_evidence_token(token):
                acoustic_tokens.append(token)
            else:
                unknown_tokens.append(token)

    reason_text = str(reason or "").strip()
    reason_acoustic = decision_reason_is_acoustic(reason_text)
    version_acoustic = bool(str(analyzer_version or "").strip())
    if reason_acoustic and not acoustic_tokens:
        acoustic_tokens.append("reason:" + reason_text[:120])

    # Deduplicate while preserving order.
    acoustic_tokens = list(dict.fromkeys(acoustic_tokens))
    independent_tokens = list(dict.fromkeys(independent_tokens))
    manual_tokens = list(dict.fromkeys(manual_tokens))
    unknown_tokens = list(dict.fromkeys(unknown_tokens))

    result: Dict[str, Any] = {
        "version": ACOUSTIC_RETIREMENT_VERSION,
        "acoustic_tokens": acoustic_tokens,
        "independent_tokens": independent_tokens,
        "manual_tokens": manual_tokens,
        "unknown_tokens": unknown_tokens,
        "meta_tokens": meta_tokens,
        "reason_acoustic": reason_acoustic,
        "analyzer_version_retired": version_acoustic,
        "manual_authority": bool(manual_authority),
    }

    def finished(status: str, hold: bool, code: str, detail: str) -> Dict[str, Any]:
        result.update({"status": status, "hold": hold, "code": code, "detail": detail})
        return result

    if manual_authority or manual_tokens:
        if acoustic_tokens:
            return finished(
                STATUS_MANUAL,
                False,
                "",
                "explicit owner/manual authority is preserved; acoustic history stays retired",
            )
        return finished(STATUS_MANUAL, False, "", "explicit owner/manual authority is preserved")

    if acoustic_tokens:
        if independent_tokens:
            return finished(
                STATUS_MIXED_RETIRED,
                True,
                HOLD_ACOUSTIC_MIXED,
                "mixed acoustic and independent provenance: recompute authority without the "
                "acoustic contribution before this value can be used",
            )
        return finished(
            STATUS_RETIRED_ACOUSTIC,
            True,
            HOLD_ACOUSTIC_RETIRED,
            "acoustic evidence is retired by owner policy and cannot support this field",
        )

    if unknown_tokens:
        return finished(
            STATUS_UNKNOWN,
            True,
            HOLD_UNKNOWN_PROVENANCE,
            "provenance is unrecognised; unknown provenance is not assumed non-acoustic",
        )

    if reason_acoustic:
        return finished(
            STATUS_RETIRED_ACOUSTIC,
            True,
            HOLD_ACOUSTIC_RETIRED,
            "durable reason names acoustic recovery, which is retired by owner policy",
        )

    if independent_tokens:
        return finished(STATUS_INDEPENDENT, False, "", "independently supported evidence")

    return finished(
        STATUS_UNKNOWN,
        True,
        HOLD_UNKNOWN_PROVENANCE,
        "provenance is empty or persistence-only; unknown provenance is held",
    )


def provenance_hold(
    provenance: Iterable[Any] = (),
    *,
    reason: Any = "",
    manual_authority: bool = False,
    analyzer_version: Any = "",
) -> Optional[Dict[str, Any]]:
    """Return a hold record for a field decision, or ``None`` when evidence is allowed."""
    info = classify_provenance(
        provenance,
        reason=reason,
        manual_authority=manual_authority,
        analyzer_version=analyzer_version,
    )
    if not info["hold"]:
        return None
    return {"code": info["code"], "detail": info["detail"], "classification": info}


def classify_durable_decision(entry: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Classify a stored ``field_decisions`` row for acoustic retirement."""
    row = dict(entry or {})
    state = str(row.get("state") or "").strip().upper()
    manual = state in {"USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"}
    reason = str(row.get("reason") or "")
    value = str(row.get("value") or "")
    # Some durable rows carry explicit provenance columns or a JSON payload.
    provenance: List[str] = []
    for key in ("provenance", "provenance_families", "source_family", "source", "provider"):
        raw = row.get(key)
        if isinstance(raw, (list, tuple, set)):
            provenance.extend(str(item) for item in raw if str(item).strip())
        elif raw:
            provenance.append(str(raw))
    if not provenance:
        # Derive families from the free-text reason so an explicitly named provider is detected.
        low = reason.casefold()
        for family in KNOWN_INDEPENDENT_FAMILIES | ACOUSTIC_FAMILIES:
            if family.replace("_", " ") in low or family in low:
                provenance.append(family)
    info = classify_provenance(
        provenance,
        reason=reason,
        manual_authority=manual,
        analyzer_version=str(row.get("analyzer_version") or ""),
    )
    info["value"] = value
    info["state"] = state
    info["manual_authority"] = manual
    return info


def candidate_provenance_status(candidate: Any) -> Dict[str, Any]:
    """Classify a stored/replayed candidate for acoustic retirement."""
    family = str(getattr(candidate, "source_family", "") or "").strip()
    provider = str(getattr(candidate, "provider", "") or "").strip()
    meta = getattr(candidate, "source_metadata", None) or {}
    analyzer_version = str(meta.get("analyzer_version") or "").strip() if isinstance(meta, Mapping) else ""
    evidence_origin = str(meta.get("evidence_origin") or "").strip() if isinstance(meta, Mapping) else ""
    provenance = [item for item in (family, provider, evidence_origin) if item]
    info = classify_provenance(provenance, analyzer_version=analyzer_version)
    # A candidate with no recognised family/provider is unknown provenance, held closed.
    return info


def is_acoustic_candidate(candidate: Any) -> bool:
    return candidate_provenance_status(candidate)["status"] in (
        STATUS_RETIRED_ACOUSTIC,
        STATUS_MIXED_RETIRED,
    )


def retire_candidates(candidates: Iterable[Any]) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Split candidates into usable independent evidence and retired/excluded evidence.

    Acoustic candidates (including old analyzer versions and AcousticBrainz) and candidates with
    unknown provenance are excluded. Manual/owner candidates and independent catalogue or embedded
    candidates remain.
    """
    usable: List[Any] = []
    excluded: List[Dict[str, Any]] = []
    for candidate in candidates or []:
        info = candidate_provenance_status(candidate)
        if info["hold"]:
            excluded.append(
                {
                    "provider": str(getattr(candidate, "provider", "") or ""),
                    "family": str(getattr(candidate, "source_family", "") or ""),
                    "reason": info["code"],
                    "classification": info["status"],
                    "retired": True,
                }
            )
        else:
            usable.append(candidate)
    return usable, excluded


def mark_acoustic_rows_retired(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Return copies of historical rows marked retired/ineligible (never deleted)."""
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        item = dict(row)
        item["acoustic_retired"] = True
        item["acoustic_eligible"] = False
        item["retirement_version"] = ACOUSTIC_RETIREMENT_VERSION
        out.append(item)
    return out


def describe_retirement() -> Dict[str, Any]:
    return {
        "version": ACOUSTIC_RETIREMENT_VERSION,
        "acoustic_retired": True,
        "status": "retired",
        "message": LEGACY_RETIRED_MESSAGE,
        "active_evidence": False,
        "writes": 0,
        "jobs_created": 0,
    }


def retired_noop(command: str = "") -> Dict[str, Any]:
    payload = describe_retirement()
    payload["command"] = str(command or "")
    payload["mode"] = "retired_noop"
    return payload


def _safe_conn(db: Any):
    return db._get_connection()


def audit_retired_acoustic_authority(
    db: Any,
    *,
    file_ids: Optional[Sequence[str]] = None,
    sheet_rows_by_id: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Read-only audit of stored acoustic evidence, durable decisions and Sheet cells.

    Never deletes or modifies a row. Produces separate categories so manual owner values and
    independent evidence are preserved while acoustic-derived durable decisions and Sheet cells
    are proposed for review or replacement.
    """
    wanted = sorted({str(fid).strip() for fid in (file_ids or []) if str(fid).strip()})
    context = _safe_conn(db)
    with context as conn:
        def has_table(name: str) -> bool:
            try:
                return bool(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
                    ).fetchone()
                )
            except Exception:
                return False

        analyses: List[Dict[str, Any]] = []
        if has_table("acoustic_analyses"):
            try:
                rows = conn.execute(
                    "SELECT file_id, status, bpm, key, bpm_confidence, key_confidence, "
                    "analyzer_version, content_version FROM acoustic_analyses"
                ).fetchall()
                for row in rows:
                    fid = str(row["file_id"])
                    if wanted and fid not in wanted:
                        continue
                    analyses.append(dict(row))
            except Exception:
                analyses = []

        acoustic_candidates: List[Dict[str, Any]] = []
        if has_table("candidates"):
            try:
                rows = conn.execute(
                    "SELECT file_id, provider, source_family FROM candidates"
                ).fetchall()
                for row in rows:
                    fid = str(row["file_id"])
                    if wanted and fid not in wanted:
                        continue
                    fam = str(row["source_family"] or "")
                    prov = str(row["provider"] or "")
                    if is_acoustic_evidence_token(fam) or is_acoustic_evidence_token(prov):
                        acoustic_candidates.append(dict(row))
            except Exception:
                acoustic_candidates = []

        decisions: List[Dict[str, Any]] = []
        if has_table("field_decisions"):
            try:
                rows = conn.execute(
                    "SELECT file_id, field_name, value, level, state, reason FROM field_decisions"
                ).fetchall()
                for row in rows:
                    fid = str(row["file_id"])
                    if wanted and fid not in wanted:
                        continue
                    decisions.append(dict(row))
            except Exception:
                decisions = []

        locks: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if has_table("manual_field_locks"):
            try:
                rows = conn.execute(
                    "SELECT file_id, field_name, value, source, note FROM manual_field_locks"
                ).fetchall()
                for row in rows:
                    locks[(str(row["file_id"]), str(row["field_name"]))] = dict(row)
            except Exception:
                locks = {}

    durable_manual_preserved: List[Dict[str, Any]] = []
    durable_independent_preserved: List[Dict[str, Any]] = []
    durable_retired: List[Dict[str, Any]] = []
    durable_mixed: List[Dict[str, Any]] = []
    durable_unknown: List[Dict[str, Any]] = []
    for row in decisions:
        key = (str(row.get("file_id") or ""), str(row.get("field_name") or ""))
        lock = locks.get(key)
        manual = bool(lock and str(lock.get("value") or "").strip())
        info = classify_durable_decision(row)
        if manual or info["status"] == STATUS_MANUAL:
            durable_manual_preserved.append({**row, "classification": STATUS_MANUAL, "proposed_action": "preserve"})
        elif info["status"] == STATUS_INDEPENDENT:
            durable_independent_preserved.append({**row, "classification": STATUS_INDEPENDENT, "proposed_action": "preserve"})
        elif info["status"] == STATUS_RETIRED_ACOUSTIC:
            durable_retired.append(
                {
                    **row,
                    "classification": STATUS_RETIRED_ACOUSTIC,
                    "proposed_action": "mark_retired_and_review_replacement",
                    "delete": False,
                }
            )
        elif info["status"] == STATUS_MIXED_RETIRED:
            durable_mixed.append(
                {
                    **row,
                    "classification": STATUS_MIXED_RETIRED,
                    "proposed_action": "recompute_without_acoustic_then_review",
                    "delete": False,
                }
            )
        else:
            durable_unknown.append(
                {
                    **row,
                    "classification": STATUS_UNKNOWN,
                    "proposed_action": "hold_for_review",
                    "delete": False,
                }
            )

    # Audit existing Sheet cells (when a Sheet snapshot is supplied) without erasing anything.
    acoustic_by_file: Dict[str, Dict[str, Any]] = {}
    for row in analyses:
        acoustic_by_file[str(row.get("file_id") or "")] = row
    retired_decisions_by_key = {
        (str(r.get("file_id") or ""), str(r.get("field_name") or "")): r for r in durable_retired
    }
    sheet_cells_preserved_user: List[Dict[str, Any]] = []
    sheet_cells_proposed_review: List[Dict[str, Any]] = []
    sheet_cells_independent_preserved: List[Dict[str, Any]] = []
    for fid, sheet in sorted((sheet_rows_by_id or {}).items()):
        if wanted and str(fid) not in wanted:
            continue
        fields = dict(sheet or {})
        for field in ("bpm", "key", "genre", "subgenre"):
            cell_value = str(fields.get(field) or "").strip()
            if not cell_value:
                continue
            lock = locks.get((str(fid), field))
            if lock and str(lock.get("value") or "").strip():
                sheet_cells_preserved_user.append(
                    {"file_id": str(fid), "field": field, "cell_value": cell_value, "action": "preserve_user_confirmed"}
                )
                continue
            dec = retired_decisions_by_key.get((str(fid), field))
            ac = acoustic_by_file.get(str(fid)) or {}
            ac_value = str(ac.get(field) or "").strip()
            if dec is not None or (ac_value and ac_value == cell_value):
                sheet_cells_proposed_review.append(
                    {
                        "file_id": str(fid),
                        "field": field,
                        "cell_value": cell_value,
                        "action": "propose_review_or_replacement",
                        "erase": False,
                        "matched_retired_acoustic": True,
                    }
                )
            else:
                sheet_cells_independent_preserved.append(
                    {"file_id": str(fid), "field": field, "cell_value": cell_value, "action": "preserve_unverified_history"}
                )

    return {
        "version": ACOUSTIC_RETIREMENT_VERSION,
        "generated_utc": _utc_now(),
        "read_only": True,
        "writes": 0,
        "deletes": 0,
        "historical_records_intact": True,
        "summary": {
            "acoustic_analyses_retired": len(analyses),
            "acoustic_candidates_retired": len(acoustic_candidates),
            "durable_decisions_total": len(decisions),
            "durable_manual_preserved": len(durable_manual_preserved),
            "durable_independent_preserved": len(durable_independent_preserved),
            "durable_retired_acoustic": len(durable_retired),
            "durable_mixed_requires_recompute": len(durable_mixed),
            "durable_unknown_hold": len(durable_unknown),
            "sheet_cells_preserved_user_confirmed": len(sheet_cells_preserved_user),
            "sheet_cells_proposed_review_or_replacement": len(sheet_cells_proposed_review),
            "sheet_cells_independent_preserved": len(sheet_cells_independent_preserved),
        },
        "acoustic_analyses": mark_acoustic_rows_retired(analyses),
        "acoustic_candidates": mark_acoustic_rows_retired(acoustic_candidates),
        "durable_manual_preserved": durable_manual_preserved,
        "durable_independent_preserved": durable_independent_preserved,
        "durable_retired_acoustic": durable_retired,
        "durable_mixed_requires_recompute": durable_mixed,
        "durable_unknown_hold": durable_unknown,
        "sheet_cells_preserved_user_confirmed": sheet_cells_preserved_user,
        "sheet_cells_proposed_review_or_replacement": sheet_cells_proposed_review,
        "sheet_cells_independent_preserved": sheet_cells_independent_preserved,
        "note": (
            "Historical acoustic rows and backups stay intact and are marked retired/ineligible. "
            "No existing Sheet cell or durable decision is deleted or erased by this audit."
        ),
    }
