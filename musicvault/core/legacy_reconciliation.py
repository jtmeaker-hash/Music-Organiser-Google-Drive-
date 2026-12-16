"""Field-level legacy metadata reconciliation engine (read-only, deterministic).

Audits every existing field written by earlier MusicVault versions (including tracks
already inside the Vault) against current durable decisions, eligible provider evidence,
and cached acoustic/HDRR records without blindly trusting legacy values or auto-mutating
production state.

Strictly read-only: zero DB writes, zero Sheet writes, zero Drive moves, zero network calls.

Primary field dispositions (exactly one per present non-placeholder field):
- ``PRESERVE_MANUAL``: explicit authoritative user lock or override (disagreements tracked,
  never overwritten).
- ``RETAIN_SUPPORTED``: existing value supported by current eligible evidence (may also flag
  metadata-only DB/Sheet state registration, type-only BPM repair, or alias normalization).
- ``RETAIN_PROVISIONAL``: plausible legacy value without strong verification or contradiction;
  preserved provisionally and not correction-ready.
- ``PROPOSE_CORRECTION``: stronger eligible, independent, policy-permitted evidence supports a
  materially different value (advisory proposal only; requires explicit review & approval).
- ``REVIEW_CONFLICT``: credible conflict or ambiguous recording/mix/key/tempo/genre identity.
- ``REVIEW_UNSUPPORTED``: insufficient eligible evidence to verify or correct existing value.
- ``HOLD_INTEGRITY``: ID, membership, protection, formula, unreadable type, lock-JSON, or
  quarantine/staleness integrity defect.
- ``MISSING``: separate backlog for blank or placeholder values (excluded from audited-present
  denominators).
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.base import canonical_provider_family
from .acoustic_evidence import analyzer_version_supports_field
from .artist_rules import evaluate_artist_rules, hdrr_evidence_kind, load_artist_rules
from .authority_contract import (
    HOLD_PROVIDER_DISABLED,
    HOLD_PROVIDER_TERMS,
    HOLD_STALE_ACOUSTIC,
    HOLD_TEMPO_CONFLICT,
    track_authority,
)
from .camelot import camelot_relation, canonical_camelot, is_canonical_camelot
from .acoustic_retirement import (
    classify_durable_decision,
    classify_provenance,
    is_acoustic_evidence_token,
)
from .field_contract import MANUAL_STATES, load_field_authority, values_agree
from .genre import (
    HARD_DANCE_PARENT_GENRES,
    SUBGENRE_PARENT,
    canonical_genre,
    canonical_subgenre,
    is_genre_placeholder,
    is_subgenre_placeholder,
    is_umbrella_club_genre,
    validate_effective_pair,
)
from .hdrr_authority import (
    BASIS_ARTIST,
    BASIS_RECORDING,
    BASIS_SELF,
    classify_basis as hdrr_classify_basis,
)
from .legacy_inventory import SUBJECTIVE_AND_PROTECTED_FIELDS, is_valid_drive_file_id
from .library_authority import filter_eligible_candidates, load_authority_records
from .licensing import resolve_cleared_families
from .library_scope import MEMBERSHIP_CONFLICT, MEMBERSHIP_UNKNOWN
from .matcher import norm, versions_compatible
from .sheet_live import CELL_FORMULA, CELL_PROTECTED, CELL_UNKNOWN
from .tempo_resolution import REVIEW_CLASSES, resolve_tempo

LEGACY_RECONCILIATION_VERSION = "v2.2.10_legacy_reconciliation"

CORE_FIELDS: Tuple[str, ...] = ("genre", "subgenre", "bpm", "key")

# Mutually exclusive primary dispositions
DISP_PRESERVE_MANUAL = "PRESERVE_MANUAL"
DISP_RETAIN_SUPPORTED = "RETAIN_SUPPORTED"
DISP_RETAIN_PROVISIONAL = "RETAIN_PROVISIONAL"
DISP_PROPOSE_CORRECTION = "PROPOSE_CORRECTION"
DISP_REVIEW_CONFLICT = "REVIEW_CONFLICT"
DISP_REVIEW_UNSUPPORTED = "REVIEW_UNSUPPORTED"
DISP_HOLD_INTEGRITY = "HOLD_INTEGRITY"
DISP_MISSING = "MISSING"

ALL_DISPOSITIONS: Tuple[str, ...] = (
    DISP_PRESERVE_MANUAL,
    DISP_RETAIN_SUPPORTED,
    DISP_RETAIN_PROVISIONAL,
    DISP_PROPOSE_CORRECTION,
    DISP_REVIEW_CONFLICT,
    DISP_REVIEW_UNSUPPORTED,
    DISP_HOLD_INTEGRITY,
    DISP_MISSING,
)

AUDITED_PRESENT_DISPOSITIONS: Tuple[str, ...] = (
    DISP_PRESERVE_MANUAL,
    DISP_RETAIN_SUPPORTED,
    DISP_RETAIN_PROVISIONAL,
    DISP_PROPOSE_CORRECTION,
    DISP_REVIEW_CONFLICT,
    DISP_REVIEW_UNSUPPORTED,
    DISP_HOLD_INTEGRITY,
)

# Mutually exclusive change kinds
CHANGE_NONE = "none"
CHANGE_STATE_REGISTRATION = "state_registration_only"
CHANGE_TYPE_ONLY = "type_only_repair"
CHANGE_ALIAS_NORMALIZATION = "alias_normalization"
CHANGE_SUBSTANTIVE = "substantive_correction"

_CONF_RANK: Dict[str, int] = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}

# Evidence families that are NEVER independent corroboration
_NON_INDEPENDENT_FAMILIES: Set[str] = {
    "",
    "unknown",
    "legacy_sheet",
    "legacy_audit",
    "legacy_note",
    "source_folder",
    "source_folder_hint",
    "artist_profile",
    "label_profile",
    "wikidata",
    "openrouter",
    "ai",
    "llm",
    "ai_unverified",
    "retired_acoustic",
    "local_acoustic",
    "acousticbrainz",
    "acoustic_brainz",
    "unknown_provenance",
}

_AI_FAMILIES: Set[str] = {"openrouter", "ai", "llm", "ai_unverified"}
_CATALOGUE_FAMILIES: Set[str] = {
    "musicbrainz",
    "discogs",
    "sonovault",
    "audiometa",
    "getsongbpm",
    "catalogue",
}

_INT_BPM_RE = re.compile(r"^\d+$")
_NOTE_UNCERTAINTY_RE = re.compile(
    r"\b(uncertain|unsure|conflict|disagree|duplicate|dup|verify|check|maybe|suspect|wrong|mismatch|half[- ]?tempo|double[- ]?tempo)\b",
    re.IGNORECASE,
)

_HARDSTYLE_SUBGENRES = {s for s, p in SUBGENRE_PARENT.items() if p == "Hardstyle"}
_HARDCORE_HYBRID_SUBGENRES = {"Frenchcore", "Uptempo", "Frenchtempo / Hybrid", "Gabber"}
_BASS_PARENTS = {"Drum & Bass", "Dubstep", "Jungle", "UK Garage", "Bassline", "Trap", "Breakbeat"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_value(field: str, raw: Any) -> str:
    s = _text(raw).strip()
    if not s:
        return ""
    if field == "genre":
        if is_genre_placeholder(s):
            return ""
        return canonical_genre(s) or s
    if field == "subgenre":
        if is_subgenre_placeholder(s):
            return ""
        return canonical_subgenre(s) or s
    if field == "bpm":
        try:
            fval = float(s)
            if 40.0 <= fval <= 350.0:
                return str(int(round(fval)))
        except (TypeError, ValueError):
            pass
        return s
    if field == "key":
        return canonical_camelot(s) or s
    return s


def _is_placeholder_or_blank(field: str, raw: Any) -> bool:
    s = _text(raw).strip()
    if not s:
        return True
    if field == "genre":
        return is_genre_placeholder(s)
    if field == "subgenre":
        return is_subgenre_placeholder(s)
    low = norm(s)
    if low in {"unknown", "none", "na", "n/a", "pending", "tbd", "needsreview", "unclassified"}:
        return True
    return False


def _normalize_lineage_family(raw_family: Any) -> str:
    s = _text(raw_family).strip().lower()
    if not s:
        return ""
    if s in _AI_FAMILIES:
        return "ai_unverified"
    if is_acoustic_evidence_token(s) or "acoustic" in s or "dsp" in s:
        return "retired_acoustic"
    if s in _NON_INDEPENDENT_FAMILIES:
        return s
    fam = canonical_provider_family(s)
    if fam and fam != "unknown":
        return fam
    return s


def deduplicate_independent_lineages(
    sources: Sequence[str],
    *,
    legacy_copied_families: Iterable[str] = (),
) -> Dict[str, Any]:
    """Deduplicate evidence sources by canonical lineage and exclude legacy/copied/AI sources.

    Ensures a legacy Sheet value or historical audit note referencing an older provider
    cannot double-count as independent corroboration of that same provider.
    """
    copied = {_normalize_lineage_family(f) for f in legacy_copied_families if _normalize_lineage_family(f)}
    raw_norm = [_normalize_lineage_family(s) for s in sources if _text(s).strip()]
    independent: List[str] = []
    excluded_non_independent: List[str] = []
    seen: Set[str] = set()
    for fam in raw_norm:
        if fam in seen:
            continue
        seen.add(fam)
        if fam in _NON_INDEPENDENT_FAMILIES:
            excluded_non_independent.append(fam)
        else:
            independent.append(fam)

    same_lineage_overlap = sorted(set(independent) & copied)
    return {
        "independent_families": sorted(independent),
        "independent_count": len(independent),
        "excluded_non_independent": sorted(excluded_non_independent),
        "same_lineage_overlap_with_legacy": same_lineage_overlap,
        "has_ai_only_assertion": bool(
            "ai_unverified" in excluded_non_independent and not independent
        ),
    }


def _extract_legacy_cited_families(sheet_row: Optional[Mapping[str, Any]]) -> Set[str]:
    """Identify provider families explicitly mentioned in legacy Notes or Evidence Summary.

    Used solely for same-lineage deduplication so legacy notes copying e.g. Discogs
    are never double-counted as an independent second source alongside Discogs.
    Never converts note text into a verified value or instruction.
    """
    if not sheet_row:
        return set()
    fields = sheet_row.get("fields") or {}
    blob = " ".join(
        [
            _text(fields.get("notes")),
            _text(fields.get("metadata_evidence_summary")),
            _text(fields.get("genre_source")),
            _text(fields.get("subgenre_source")),
            _text(fields.get("key_source")),
        ]
    ).lower()
    cited: Set[str] = set()
    for token, fam in (
        ("discogs", "discogs"),
        ("musicbrainz", "musicbrainz"),
        ("hdrr", "hdrr"),
        ("hsrr", "hdrr"),
        ("acoustic", "local_acoustic"),
        ("dsp", "local_acoustic"),
        ("sonovault", "sonovault"),
        ("audiometa", "audiometa"),
        ("getsongbpm", "getsongbpm"),
        ("acousticbrainz", "acousticbrainz"),
        ("embedded", "embedded_tag"),
        ("openrouter", "ai_unverified"),
    ):
        if token in blob:
            cited.add(fam)
    return cited


def _detect_manual_lock(
    field: str,
    *,
    db_lock: Optional[Mapping[str, Any]],
    durable_decision: Optional[Mapping[str, Any]],
    sheet_row: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Detect explicit authoritative manual locks/overrides without confusing artist rules."""
    reasons: List[str] = []
    lock_value = ""
    malformed_lock_json = False

    if db_lock and _text(db_lock.get("value")).strip():
        reasons.append(f"db_manual_field_lock:{db_lock.get('source') or 'manual'}")
        lock_value = _text(db_lock.get("value")).strip()

    if durable_decision:
        d_state = _text(durable_decision.get("state")).strip().upper()
        if d_state in MANUAL_STATES:
            reasons.append(f"db_field_decision:{d_state}")
            if not lock_value:
                lock_value = _text(durable_decision.get("value")).strip()

    if sheet_row:
        s_fields = sheet_row.get("fields") or {}
        user_col_map = {"genre": "user_genre", "subgenre": "user_subgenre", "key": "user_key"}
        if field in user_col_map:
            uval = _text(s_fields.get(user_col_map[field])).strip()
            if uval and not _is_placeholder_or_blank(field, uval):
                reasons.append(f"sheet_user_column:{user_col_map[field]}")
                if not lock_value:
                    lock_value = uval

        st_col = _text(s_fields.get(f"{field}_state")).strip().upper()
        if st_col in MANUAL_STATES:
            reasons.append(f"sheet_state_column:{st_col}")
            if not lock_value:
                core_cell = (sheet_row.get("core_cells") or {}).get(field) or {}
                lock_value = _text(core_cell.get("value")).strip()

        lock_json = sheet_row.get("lock_json") or {}
        if lock_json.get("malformed"):
            malformed_lock_json = True
        elif field in (lock_json.get("locked_fields") or {}):
            reasons.append("sheet_metadata_lock_json")
            entry = (lock_json.get("locked_fields") or {}).get(field)
            if isinstance(entry, Mapping) and entry.get("value") and not lock_value:
                lock_value = _text(entry.get("value")).strip()

        core_cell = (sheet_row.get("core_cells") or {}).get(field) or {}
        if core_cell.get("locked") and not reasons and not malformed_lock_json:
            reasons.append("sheet_cell_locked_flag")
            if not lock_value:
                lock_value = _text(core_cell.get("value")).strip()

    return {
        "locked": bool(reasons),
        "malformed_lock_json": malformed_lock_json,
        "reasons": reasons,
        "lock_value": lock_value,
    }


def _genre_priority_flags(
    existing_genre: str,
    proposed_genre: str,
    existing_subgenre: str,
    proposed_subgenre: str,
    *,
    source_folder: str,
    independent_families: Sequence[str],
    hdrr_basis: str = "",
    artist_rule_flags: Sequence[str] = (),
) -> List[str]:
    """Emit Section 4 genre/subgenre priority tags for triage and reporting."""
    flags: List[str] = []
    eg = canonical_genre(existing_genre) if existing_genre else ""
    pg = canonical_genre(proposed_genre) if proposed_genre else ""
    es = canonical_subgenre(existing_subgenre) if existing_subgenre else ""
    ps = canonical_subgenre(proposed_subgenre) if proposed_subgenre else ""

    if existing_genre and is_umbrella_club_genre(existing_genre):
        if pg == "Hardstyle" or (es in _HARDSTYLE_SUBGENRES) or (ps in _HARDSTYLE_SUBGENRES):
            flags.append("umbrella_dance_club_hardstyle")
        else:
            flags.append("umbrella_dance_club")

    pair = {eg, pg} - {""}
    if "Hardstyle" in pair and ({"Hardcore", "Happy Hardcore"} & pair):
        flags.append("hardstyle_vs_hardcore_happy_hardcore")
    if pair == {"Hard Bounce", "Techno"}:
        flags.append("hard_bounce_vs_techno")
    if "Drum & Bass" in pair and (pair & (_BASS_PARENTS - {"Drum & Bass"})):
        flags.append("dnb_vs_bass_genres")

    sub_pair = {es, ps} - {""}
    if len(sub_pair) > 1 and sub_pair.issubset(_HARDSTYLE_SUBGENRES):
        flags.append("hardstyle_subgenre_distinction")
    if sub_pair & _HARDCORE_HYBRID_SUBGENRES:
        flags.append("uptempo_frenchcore_hybrid")

    if eg and es:
        v_ok, _ = validate_effective_pair(eg, es)
        if not v_ok:
            flags.append("genre_subgenre_inconsistency")

    if existing_genre and not independent_families and source_folder:
        if norm(existing_genre) in norm(source_folder) or (eg and norm(eg) in norm(source_folder)):
            flags.append("source_folder_only_classification")

    if hdrr_basis == BASIS_ARTIST:
        flags.append("hdrr_artist_derived_only")
    elif hdrr_basis == BASIS_RECORDING:
        flags.append("hdrr_recording_specific")

    for rf in artist_rule_flags:
        if rf not in flags:
            flags.append(rf)

    return sorted(set(flags))


def _check_remix_identity_conflict(
    track_obj: Any,
    candidates: Sequence[Any],
) -> Tuple[bool, str]:
    """Detect exact remix/mix/edit version conflicts between the track and matching candidates."""
    if track_obj is None:
        return False, ""
    t_title = _text(getattr(getattr(track_obj, "metadata", None), "title", "") or getattr(track_obj, "name", ""))
    remixer_hint = _text(getattr(getattr(track_obj, "metadata", None), "filename_remixer_hint", ""))
    if not t_title:
        return False, ""

    version_conflicts = 0
    compatible_verified = 0
    for c in candidates or []:
        ver = _text(getattr(c, "verification", "")).strip()
        if ver == "Version conflict":
            version_conflicts += 1
            continue
        c_title = _text(getattr(c, "title", ""))
        if c_title and not versions_compatible(t_title, c_title):
            if ver in ("ISRC supported", "Duration supported"):
                # Even if duration matched, explicit remix/edit incompatibility must be flagged
                version_conflicts += 1
            continue
        if remixer_hint and c_title and norm(remixer_hint) not in norm(c_title):
            # Track is explicitly a named remix; candidate lacks that remixer
            if ver not in ("ISRC supported",):
                version_conflicts += 1
                continue
        if ver in ("ISRC supported", "Duration supported"):
            compatible_verified += 1

    if version_conflicts > 0 and compatible_verified == 0:
        return True, "remix_or_version_identity_conflict"
    return False, ""


def _inspect_hdrr_candidates(
    candidates: Sequence[Any],
    *,
    field: str,
) -> Dict[str, Any]:
    """Inspect HDRR candidates for recording-specific vs artist-derived provenance."""
    hdrr_cands = [
        c
        for c in (candidates or [])
        if canonical_provider_family(getattr(c, "source_family", "") or getattr(c, "provider", "")) == "hdrr"
    ]
    if not hdrr_cands:
        return {"present": False, "basis": "", "values": [], "recording_verified": False}

    bases: Set[str] = set()
    values: List[str] = []
    recording_verified = False
    for c in hdrr_cands:
        kind = hdrr_evidence_kind(c)
        ver = _text(getattr(c, "verification", "")).strip()
        meta = dict(getattr(c, "source_metadata", None) or {})
        basis = hdrr_classify_basis(
            {
                "genre_evidence_kind": kind,
                "isrc": getattr(c, "isrc", ""),
                "recording_id": meta.get("track_slug") or meta.get("recording_id") or "",
                "provenance": ["hdrr"],
            }
        )
        # Strict check: HDRR text-only without verified ISRC/duration is never track-level verified
        if ver in ("ISRC supported", "Duration supported") and kind == "recording":
            basis = BASIS_RECORDING
            recording_verified = True
        elif basis == BASIS_RECORDING and ver not in ("ISRC supported", "Duration supported"):
            # Track slug present, but recording match was text-only
            if not getattr(c, "isrc", ""):
                basis = BASIS_ARTIST
        bases.add(basis)
        for g in (getattr(c, "genre", None) or []):
            if field == "subgenre":
                cs = canonical_subgenre(g)
                if cs:
                    values.append(cs)
            elif field == "genre":
                cg = canonical_genre(g)
                if cg:
                    values.append(cg)
                else:
                    cs = canonical_subgenre(g)
                    if cs and cs in SUBGENRE_PARENT:
                        values.append(SUBGENRE_PARENT[cs])

    chosen_basis = (
        BASIS_RECORDING
        if BASIS_RECORDING in bases
        else (BASIS_ARTIST if BASIS_ARTIST in bases else (BASIS_SELF if BASIS_SELF in bases else ""))
    )
    return {
        "present": True,
        "basis": chosen_basis,
        "values": sorted(set(values)),
        "recording_verified": recording_verified,
    }


def _audit_subjective_fields(
    sheet_row: Optional[Mapping[str, Any]],
    *,
    effective_role: str,
) -> Dict[str, Any]:
    """Audit non-metadata / subjective fields strictly read-only without proposing auto-edits."""
    if not sheet_row:
        return {"present_fields": {}, "discrepancies": [], "auto_mutation_allowed": False}

    fields = sheet_row.get("fields") or {}
    present: Dict[str, str] = {}
    discrepancies: List[Dict[str, Any]] = []
    for key in SUBJECTIVE_AND_PROTECTED_FIELDS:
        val = _text(fields.get(key)).strip()
        if val:
            present[key] = val

    notes = present.get("notes") or ""
    if notes and _NOTE_UNCERTAINTY_RE.search(notes):
        discrepancies.append(
            {
                "field": "notes",
                "kind": "legacy_note_uncertainty_or_duplicate_hint",
                "detail": "legacy notes contain explicit uncertainty, conflict, or duplicate wording; kept non-authoritative",
            }
        )

    status = present.get("status") or ""
    if status.upper() == "MOVED" and effective_role != "vault":
        discrepancies.append(
            {
                "field": "status",
                "kind": "stale_status_moved_without_vault_membership",
                "detail": f"Sheet Status='MOVED' does not match observed Drive/DB role '{effective_role}'",
            }
        )

    src_folder = present.get("source_folder") or ""
    if src_folder and effective_role == "vault" and "unsorted" in src_folder.lower():
        discrepancies.append(
            {
                "field": "source_folder",
                "kind": "stale_source_folder_text",
                "detail": "Track is in Vault while Sheet Source Folder still points to Unsorted",
            }
        )

    for fcol in sheet_row.get("formula_columns") or []:
        discrepancies.append(
            {
                "field": fcol,
                "kind": "formula_cell_read_only",
                "detail": f"Column '{fcol}' contains a Sheet formula and is strictly read-only",
            }
        )

    return {
        "present_fields": present,
        "discrepancies": discrepancies,
        "auto_mutation_allowed": False,
    }


def reconcile_field(
    *,
    file_id: str,
    field: str,
    sheet_row: Optional[Mapping[str, Any]],
    authority_record: Optional[Mapping[str, Any]],
    track_obj: Any,
    raw_candidates: Sequence[Any],
    eligible_candidates: Sequence[Any],
    acoustic_row: Optional[Mapping[str, Any]],
    auxiliary_records: Sequence[Mapping[str, Any]],
    membership_role: str,
    is_duplicate_id: bool = False,
    artist_rules: Sequence[Any] = (),
    sibling_genre_value: str = "",
    sibling_subgenre_value: str = "",
) -> Dict[str, Any]:
    """Deterministically reconcile one ``(file_id, field)`` unit.

    Returns a complete structured field-audit record with exact primary disposition,
    change kind, flags, provenance, registration eligibility, and raw/canonical values.
    """
    core_cell = dict(((sheet_row or {}).get("core_cells") or {}).get(field) or {})
    s_fields = dict((sheet_row or {}).get("fields") or {})
    row_num = int((sheet_row or {}).get("row_num") or 0)
    track_name = (
        _text((sheet_row or {}).get("name"))
        or _text(getattr(track_obj, "name", ""))
        or file_id
    )

    raw_prior = _text(core_cell.get("value")).strip()
    raw_prior_type = _text(core_cell.get("raw_type")).strip() or ("empty" if not raw_prior else "unknown")
    raw_prior_typed_val = core_cell.get("raw_value", raw_prior)
    cell_state = _text(core_cell.get("state")).strip()
    cell_range = _text(core_cell.get("range")).strip()
    sheet_state_col = _text(s_fields.get(f"{field}_state")).strip()
    canonical_prior = _canonical_value(field, raw_prior)
    is_missing = _is_placeholder_or_blank(field, raw_prior)

    auth_fields = dict((authority_record or {}).get("fields") or {})
    auth_field = dict(auth_fields.get(field) or {})
    durable = auth_field.get("durable")
    db_lock = auth_field.get("manual_lock")
    resolved_val = _text(auth_field.get("resolved_value")).strip()
    resolved_canon = _canonical_value(field, resolved_val)
    resolved_conf = _text(auth_field.get("confidence")).strip().upper()
    resolved_prov = list(auth_field.get("provenance") or [])
    field_conflicts = list(auth_field.get("conflicts") or [])
    excluded_cands = list(auth_field.get("excluded_candidates") or [])
    provider_allowed = bool(((authority_record or {}).get("provider_allowed") or {}).get(field, True))
    provider_block = _text(((authority_record or {}).get("provider_block_reason") or {}).get(field))
    identity_verified = bool((authority_record or {}).get("identity_verified", False))
    quarantined = bool((authority_record or {}).get("quarantined", False))
    authority_read_ok = bool((authority_record or {}).get("authority_read_ok", True))

    legacy_cited = _extract_legacy_cited_families(sheet_row)
    lineage_info = deduplicate_independent_lineages(
        resolved_prov,
        legacy_copied_families=legacy_cited,
    )
    indep_families = list(lineage_info["independent_families"])

    # Detect any AI-only candidate assertions so we never promote them
    ai_only_excluded = any(
        _normalize_lineage_family(getattr(c, "source_family", "") or getattr(c, "provider", "")) == "ai_unverified"
        for c in (raw_candidates or [])
    )

    flags: List[str] = []
    reasons: List[str] = []
    if ai_only_excluded:
        flags.append("ai_assertion_not_independent_evidence")
    if lineage_info["same_lineage_overlap_with_legacy"]:
        flags.append("same_lineage_deduplicated")
    if auxiliary_records:
        flags.append("legacy_auxiliary_evidence_present")

    # Detect manual locks
    lock_info = _detect_manual_lock(
        field,
        db_lock=db_lock,
        durable_decision=durable,
        sheet_row=sheet_row,
    )

    # v2.2.10 hard acoustic retirement: acoustic or unknown-provenance evidence can never
    # support, correct or veto a legacy field. History is preserved on the record.
    prov_klass = classify_provenance(
        resolved_prov,
        reason=_text((durable or {}).get("reason")),
        manual_authority=bool(lock_info["locked"]),
        analyzer_version=_text((durable or {}).get("analyzer_version")),
    )
    retirement_flags: List[str] = []
    retired_evidence = False
    if prov_klass.get("hold") and not lock_info["locked"]:
        retired_evidence = True
        retirement_flags.append(str(prov_klass.get("code") or "acoustic_evidence_retired"))
        retirement_flags.append(f"provenance_classification:{prov_klass.get('status')}")
        flags.extend(f for f in retirement_flags if f not in flags)
        reasons.append(str(prov_klass.get("detail") or "retired_or_unknown_provenance_excluded"))
        resolved_val = ""
        resolved_canon = ""
        resolved_conf = ""
        indep_families = []
        lineage_info = dict(lineage_info)
        lineage_info["independent_families"] = []
        lineage_info["independent_count"] = 0
        lineage_info["retired_acoustic_or_unknown_excluded"] = True
    if acoustic_row:
        flags.append("historical_acoustic_row_retired_ignored")
        reasons.append("historical_acoustic_analyses_row_is_retired_and_not_evidence")

    # Check if durable DB decision / Sheet state registration is missing for this field
    durable_value = _text((durable or {}).get("value")).strip()
    durable_state = _text((durable or {}).get("state")).strip().upper()
    durable_klass = classify_durable_decision(durable) if durable else {"hold": False, "status": ""}
    durable_retired = bool(durable and durable_klass.get("hold") and durable_state not in MANUAL_STATES)
    if durable_retired:
        flags.append(str(durable_klass.get("code") or "durable_evidence_retired"))
        flags.append(f"durable_provenance_classification:{durable_klass.get('status')}")
        reasons.append("durable_decision_derived_from_retired_or_unknown_provenance_not_trusted")
    elif durable and durable_state not in MANUAL_STATES and durable_klass.get("status") == "independently_supported":
        # Recompute provenance without acoustic contributions: durable alone is not independent.
        if not indep_families:
            durable_retired = True
            flags.append("durable_decision_without_independent_provenance_not_trusted")
    has_durable_match = bool(
        durable_value
        and canonical_prior
        and values_agree(field, durable_value, canonical_prior)
        and not durable_retired
    )
    has_sheet_state = bool(sheet_state_col)
    if not is_missing and not has_durable_match and not has_sheet_state:
        flags.append("legacy_populated_without_state")
    elif not is_missing and not has_durable_match:
        flags.append("missing_db_field_decision")
    elif not is_missing and not has_sheet_state:
        flags.append("missing_sheet_state_column")

    # Detect BPM raw string-integer storage type (v2.2.8.1 contract)
    bpm_string_repairable = False
    if (
        field == "bpm"
        and not is_missing
        and raw_prior_type == "string"
        and cell_state not in (CELL_FORMULA, CELL_PROTECTED, CELL_UNKNOWN)
        and _INT_BPM_RE.fullmatch(_text(raw_prior_typed_val or raw_prior).strip())
    ):
        ival = int(_text(raw_prior_typed_val or raw_prior).strip())
        if 40 <= ival <= 350:
            bpm_string_repairable = True
            flags.append("bpm_raw_type_string_repairable")

    # Inspect HDRR & artist rules for genre/subgenre
    hdrr_info = _inspect_hdrr_candidates(eligible_candidates, field=field) if field in ("genre", "subgenre") else {"present": False, "basis": "", "values": [], "recording_verified": False}
    artist_rule_flags: List[str] = []
    if field in ("genre", "subgenre") and artist_rules and track_obj is not None:
        try:
            ar_eval = evaluate_artist_rules(
                track_obj,
                list(eligible_candidates or []),
                list(artist_rules),
                proposed_genre=canonical_prior if field == "genre" else sibling_genre_value,
                proposed_subgenre=canonical_prior if field == "subgenre" else sibling_subgenre_value,
            )
            if ar_eval and (ar_eval.get("blocked_hits") or ar_eval.get("discouraged_hits")):
                artist_rule_flags.append("artist_rule_flag_present")
                if ar_eval.get("conflict_with_recording"):
                    artist_rule_flags.append("artist_rule_overreach")
        except Exception:  # noqa: BLE001
            pass

    if field in ("genre", "subgenre"):
        g_flags = _genre_priority_flags(
            raw_prior if field == "genre" else sibling_genre_value,
            resolved_canon if field == "genre" else "",
            raw_prior if field == "subgenre" else sibling_subgenre_value,
            resolved_canon if field == "subgenre" else "",
            source_folder=_text(s_fields.get("source_folder")),
            independent_families=indep_families,
            hdrr_basis=hdrr_info.get("basis") or "",
            artist_rule_flags=artist_rule_flags,
        )
        for gf in g_flags:
            if gf not in flags:
                flags.append(gf)

    # Track-level identity / remix conflict check
    remix_conflict, remix_reason = _check_remix_identity_conflict(track_obj, eligible_candidates)
    if remix_conflict:
        flags.append(remix_reason)

    # Check unresolved artist/title metadata conflicts on the track
    track_identity_conflicts = bool(
        (authority_record or {}).get("unresolved_identity_conflicts")
        or field_conflicts
    )

    def _emit(
        disposition: str,
        *,
        proposed_value: str = "",
        change_kind: str = CHANGE_NONE,
        confidence: str = "",
        reason_list: Sequence[str] = (),
        eligible_for_apply: bool = False,
        registration_needed: bool = False,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        all_reasons = [r for r in list(reasons) + list(reason_list) if r]
        out = {
            "file_id": file_id,
            "row_num": row_num,
            "name": track_name,
            "field": field,
            "range": cell_range,
            "raw_prior_value": raw_prior,
            "raw_prior_type": raw_prior_type,
            "raw_prior_typed_value": raw_prior_typed_val,
            "canonical_prior_value": canonical_prior,
            "sheet_state_column": sheet_state_col,
            "durable_decision_value": durable_value,
            "durable_decision_state": durable_state,
            "resolved_evidence_value": resolved_canon,
            "resolved_evidence_confidence": resolved_conf,
            "proposed_value": proposed_value,
            "disposition": disposition,
            "change_kind": change_kind,
            "confidence": confidence or resolved_conf,
            "evidence_class": "legacy_sheet" if not is_missing else "missing",
            "independent_provenance": indep_families,
            "lineage_dedup": lineage_info,
            "hdrr_basis": hdrr_info.get("basis") or "",
            "manual_locked": bool(lock_info["locked"]),
            "manual_lock_reasons": list(lock_info["reasons"]),
            "identity_verified": identity_verified,
            "membership_role": membership_role,
            "flags": sorted(set(flags)),
            "reasons": all_reasons,
            "eligible_for_apply": bool(eligible_for_apply),
            "registration_proposal_needed": bool(registration_needed),
            "type_only_repair_needed": bool(bpm_string_repairable and disposition != DISP_HOLD_INTEGRITY and not lock_info["locked"]),
            "trust": (
                "manual_owner_lock" if lock_info["locked"]
                else "retired_evidence" if retired_evidence
                else "independently_supported_recording_evidence" if indep_families
                else "legacy_populated_unverified_value" if not is_missing
                else "unknown"
            ),
            "acoustic_retired": True,
            "retired_evidence": bool(retired_evidence or durable_retired),
            "retirement_flags": sorted(set(retirement_flags)),
            "provenance_classification": prov_klass,
            "audited_utc": _utc_now(),
        }
        if extra:
            out.update(extra)
        return out

    # 1. Missing / placeholder backlog (strictly separated from audited-present!)
    if is_missing:
        missing_reasons = ["blank_cell" if not raw_prior else f"placeholder_value:{raw_prior}"]
        if resolved_canon and provider_allowed and resolved_conf in ("HIGH", "MEDIUM"):
            missing_reasons.append("eligible_candidate_available_in_db")
        elif provider_block:
            missing_reasons.append(f"provider_block:{provider_block}")
        return _emit(
            DISP_MISSING,
            proposed_value=resolved_canon if (provider_allowed and resolved_conf in ("HIGH", "MEDIUM") and not is_duplicate_id and not quarantined) else "",
            change_kind=CHANGE_NONE,
            confidence=resolved_conf,
            reason_list=missing_reasons,
            eligible_for_apply=False,
            registration_needed=False,
        )

    # 2. Integrity holds (fail closed BEFORE any mutation or correction proposal)
    integrity_reasons: List[str] = []
    if is_duplicate_id:
        integrity_reasons.append("duplicate_drive_file_id_in_sheet")
    if not is_valid_drive_file_id(file_id):
        integrity_reasons.append("invalid_drive_file_id_shape")
    if quarantined:
        integrity_reasons.append("quarantined_content")
    if not authority_read_ok:
        integrity_reasons.append("manual_authority_unreadable")
    if membership_role == MEMBERSHIP_CONFLICT:
        integrity_reasons.append("membership_conflict_source_and_vault")
    if lock_info["malformed_lock_json"]:
        integrity_reasons.append("malformed_metadata_lock_json")
    if cell_state == CELL_FORMULA or raw_prior_type == "formula":
        integrity_reasons.append("cell_contains_formula")
    if cell_state == CELL_PROTECTED:
        integrity_reasons.append("cell_in_protected_range")
    if cell_state == CELL_UNKNOWN and sheet_row is not None:
        integrity_reasons.append("cell_state_or_protection_unreadable")
    if field == "bpm" and raw_prior_type in ("bool", "error"):
        integrity_reasons.append(f"bpm_invalid_raw_type:{raw_prior_type}")
    if field == "bpm" and raw_prior and not _INT_BPM_RE.fullmatch(canonical_prior):
        integrity_reasons.append(f"bpm_unparseable_value:{raw_prior}")

    if integrity_reasons:
        return _emit(
            DISP_HOLD_INTEGRITY,
            proposed_value="",
            change_kind=CHANGE_NONE,
            reason_list=integrity_reasons,
            eligible_for_apply=False,
        )

    # 3. Authoritative manual lock / override (NEVER overwrite; record disagreement!)
    if lock_info["locked"]:
        lock_reasons = list(lock_info["reasons"])
        extra_lock: Dict[str, Any] = {}
        if (
            resolved_canon
            and provider_allowed
            and resolved_conf in ("HIGH", "MEDIUM")
            and not values_agree(field, canonical_prior, resolved_canon)
        ):
            flags.append("lock_disagreement_noted")
            lock_reasons.append(
                f"evidence_disagrees_with_manual_lock:{resolved_canon}({resolved_conf})"
            )
            extra_lock["lock_disagreement_value"] = resolved_canon
            extra_lock["lock_disagreement_confidence"] = resolved_conf
        return _emit(
            DISP_PRESERVE_MANUAL,
            proposed_value=raw_prior,
            change_kind=CHANGE_NONE,
            confidence="HIGH",
            reason_list=lock_reasons,
            eligible_for_apply=False,
            extra=extra_lock,
        )

    # 4. Validate key shape if field == "key"
    if field == "key" and not is_canonical_camelot(canonical_prior):
        # Raw value could not normalize to 1A..12A/1B..12B
        if resolved_canon and is_canonical_camelot(resolved_canon) and provider_allowed and resolved_conf == "HIGH" and identity_verified and indep_families:
            return _emit(
                DISP_PROPOSE_CORRECTION,
                proposed_value=resolved_canon,
                change_kind=CHANGE_SUBSTANTIVE,
                confidence=resolved_conf,
                reason_list=["invalid_legacy_key_shape", "high_confidence_camelot_replacement"],
                eligible_for_apply=True,
            )
        return _emit(
            DISP_REVIEW_UNSUPPORTED,
            proposed_value="",
            change_kind=CHANGE_NONE,
            reason_list=[f"invalid_legacy_key_shape:{raw_prior}"],
            eligible_for_apply=False,
        )

    # 5. Check explicit provider/tempo/identity conflicts before comparing values
    if provider_block == HOLD_TEMPO_CONFLICT:
        flags.append("tempo_conflict_detected")
        return _emit(
            DISP_REVIEW_CONFLICT,
            proposed_value="",
            change_kind=CHANGE_NONE,
            reason_list=["tempo_resolution_ambiguity_or_octave_conflict"],
            eligible_for_apply=False,
        )

    if field_conflicts:
        return _emit(
            DISP_REVIEW_CONFLICT,
            proposed_value="",
            change_kind=CHANGE_NONE,
            reason_list=["unresolved_metadata_conflict_in_db"],
            eligible_for_apply=False,
        )

    # Check genre/subgenre structural inconsistency on existing values
    if field == "subgenre" and sibling_genre_value and not is_genre_placeholder(sibling_genre_value):
        eg = canonical_genre(sibling_genre_value) or sibling_genre_value
        es = canonical_prior
        if eg and es:
            pair_ok, pair_err = validate_effective_pair(eg, es)
            if not pair_ok:
                flags.append("genre_subgenre_inconsistency")
                # Only propose correction if strong recording-specific evidence gives a consistent subgenre
                if (
                    resolved_canon
                    and provider_allowed
                    and resolved_conf == "HIGH"
                    and identity_verified
                    and indep_families
                    and validate_effective_pair(eg, resolved_canon)[0]
                    and (hdrr_info.get("basis") != BASIS_ARTIST)
                ):
                    return _emit(
                        DISP_PROPOSE_CORRECTION,
                        proposed_value=resolved_canon,
                        change_kind=CHANGE_SUBSTANTIVE,
                        confidence=resolved_conf,
                        reason_list=[f"existing_subgenre_inconsistent_with_parent:{pair_err}", "corroborated_subgenre_correction"],
                        eligible_for_apply=True,
                    )
                return _emit(
                    DISP_REVIEW_CONFLICT,
                    proposed_value="",
                    change_kind=CHANGE_NONE,
                    reason_list=[f"genre_subgenre_inconsistency:{pair_err}"],
                    eligible_for_apply=False,
                )

    # 6. Compare existing value against eligible current evidence
    has_eligible_evidence = bool(resolved_canon and provider_allowed and resolved_conf in ("HIGH", "MEDIUM"))

    # Guard: AI-only / non-independent provenance cannot support or correct
    if has_eligible_evidence and not indep_families:
        has_eligible_evidence = False
        flags.append("no_independent_eligible_lineage")

    # Guard: HDRR artist-derived alone is advisory/provisional — never verified track-level proof!
    hdrr_artist_only = bool(
        field in ("genre", "subgenre")
        and hdrr_info.get("present")
        and hdrr_info.get("basis") == BASIS_ARTIST
        and set(indep_families).issubset({"hdrr"})
    )

    if has_eligible_evidence:
        if values_agree(field, canonical_prior, resolved_canon):
            # Existing value AGREES with current eligible evidence!
            if hdrr_artist_only:
                flags.append("hdrr_artist_derived_advisory_only")
                return _emit(
                    DISP_RETAIN_PROVISIONAL,
                    proposed_value=canonical_prior,
                    change_kind=CHANGE_TYPE_ONLY if bpm_string_repairable else CHANGE_NONE,
                    confidence="MEDIUM",
                    reason_list=["supported_only_by_hdrr_artist_derived_evidence"],
                    eligible_for_apply=False,
                    registration_needed=False,
                )

            # Determine exact change kind (alias normalization vs type-only repair vs registration-only vs none)
            is_alias_diff = bool(
                field in ("genre", "subgenre", "key")
                and raw_prior.strip() != canonical_prior.strip()
            )
            reg_needed = bool((not has_durable_match or not has_sheet_state) and not durable_retired and not retired_evidence)
            if bpm_string_repairable:
                ck = CHANGE_TYPE_ONLY
                rlist = ["existing_bpm_supported_by_eligible_evidence", "raw_type_string_integer_repairable"]
                if reg_needed:
                    rlist.append("state_registration_missing")
            elif is_alias_diff:
                ck = CHANGE_ALIAS_NORMALIZATION
                flags.append("spelling_or_enharmonic_alias")
                rlist = [f"existing_value_alias_matches_canonical:{raw_prior}->{canonical_prior}"]
                if reg_needed:
                    rlist.append("state_registration_missing")
            elif reg_needed:
                ck = CHANGE_STATE_REGISTRATION
                rlist = ["existing_value_supported_by_eligible_evidence", "durable_or_sheet_state_missing"]
            else:
                ck = CHANGE_NONE
                rlist = ["existing_value_supported_and_registered"]

            return _emit(
                DISP_RETAIN_SUPPORTED,
                proposed_value=canonical_prior,
                change_kind=ck,
                confidence=resolved_conf,
                reason_list=rlist,
                eligible_for_apply=bool(bpm_string_repairable or is_alias_diff),
                registration_needed=reg_needed,
            )

        # Existing value DISAGREES with eligible current evidence!
        if remix_conflict or track_identity_conflicts:
            return _emit(
                DISP_REVIEW_CONFLICT,
                proposed_value="",
                change_kind=CHANGE_NONE,
                reason_list=["recording_or_remix_identity_conflict_blocks_correction"],
                eligible_for_apply=False,
            )

        # Field-specific conflict & correction rigor
        if field == "key":
            rel = camelot_relation(canonical_prior, resolved_canon)
            flags.append(f"key_relation:{rel}")
            # Check if acoustic and catalogue candidates disagree among themselves or with existing key
            has_acoustic = "local_acoustic" in indep_families
            has_catalogue = bool(set(indep_families) & _CATALOGUE_FAMILIES)
            # Key disagreement is NEVER auto-resolved in favor of acoustics or catalogue alone
            if has_acoustic and not has_catalogue:
                flags.append("key_acoustic_vs_legacy_conflict")
                return _emit(
                    DISP_REVIEW_CONFLICT,
                    proposed_value="",
                    change_kind=CHANGE_NONE,
                    confidence=resolved_conf,
                    reason_list=[f"key_disagreement_acoustic_only:{canonical_prior}_vs_{resolved_canon}({rel})"],
                    eligible_for_apply=False,
                    extra={"key_relation": rel},
                )
            if resolved_conf == "HIGH" and identity_verified and has_catalogue and len(indep_families) >= 1:
                # Check whether acoustic contradicts catalogue
                if acoustic_row and _text(acoustic_row.get("key")).strip():
                    ac_key = canonical_camelot(acoustic_row.get("key"))
                    ac_ver = _text(acoustic_row.get("analyzer_version"))
                    ac_conf = _text(acoustic_row.get("key_confidence")).upper()
                    if (
                        ac_key
                        and ac_conf in ("MEDIUM", "HIGH")
                        and (not ac_ver or analyzer_version_supports_field(ac_ver, "key"))
                        and not values_agree("key", ac_key, resolved_canon)
                    ):
                        flags.append("key_acoustic_catalogue_disagreement")
                        return _emit(
                            DISP_REVIEW_CONFLICT,
                            proposed_value="",
                            change_kind=CHANGE_NONE,
                            reason_list=[f"key_catalogue_vs_acoustic_conflict:{resolved_canon}_vs_{ac_key}"],
                            eligible_for_apply=False,
                            extra={"key_relation": rel},
                        )
                return _emit(
                    DISP_PROPOSE_CORRECTION,
                    proposed_value=resolved_canon,
                    change_kind=CHANGE_SUBSTANTIVE,
                    confidence=resolved_conf,
                    reason_list=[f"high_confidence_verified_key_correction:{canonical_prior}->{resolved_canon}({rel})"],
                    eligible_for_apply=True,
                    extra={"key_relation": rel},
                )
            return _emit(
                DISP_REVIEW_CONFLICT,
                proposed_value="",
                change_kind=CHANGE_NONE,
                confidence=resolved_conf,
                reason_list=[f"key_conflict_requires_review:{canonical_prior}_vs_{resolved_canon}({rel})"],
                eligible_for_apply=False,
                extra={"key_relation": rel},
            )

        if field == "bpm":
            try:
                old_bpm = float(canonical_prior)
                new_bpm = float(resolved_canon)
            except (TypeError, ValueError):
                old_bpm, new_bpm = 0.0, 0.0

            # Check half/double tempo relationship (NEVER blanket double/halve!)
            if old_bpm > 0 and new_bpm > 0:
                ratio = max(old_bpm, new_bpm) / min(old_bpm, new_bpm)
                if 1.90 <= ratio <= 2.10:
                    flags.append("half_double_tempo_disagreement")
                    # Require >=2 independent sources OR HIGH confidence corroborated by embedded/catalogue
                    if not (resolved_conf == "HIGH" and len(indep_families) >= 2 and identity_verified):
                        return _emit(
                            DISP_REVIEW_CONFLICT,
                            proposed_value="",
                            change_kind=CHANGE_NONE,
                            confidence=resolved_conf,
                            reason_list=[f"half_double_bpm_disagreement_requires_corroboration:{canonical_prior}_vs_{resolved_canon}"],
                            eligible_for_apply=False,
                        )

            if resolved_conf == "HIGH" and identity_verified and len(indep_families) >= 1:
                return _emit(
                    DISP_PROPOSE_CORRECTION,
                    proposed_value=resolved_canon,
                    change_kind=CHANGE_SUBSTANTIVE,
                    confidence=resolved_conf,
                    reason_list=[f"strong_eligible_bpm_correction:{canonical_prior}->{resolved_canon}"],
                    eligible_for_apply=True,
                )
            return _emit(
                DISP_REVIEW_CONFLICT,
                proposed_value="",
                change_kind=CHANGE_NONE,
                confidence=resolved_conf,
                reason_list=[f"bpm_disagreement_insufficient_strength:{canonical_prior}_vs_{resolved_canon}"],
                eligible_for_apply=False,
            )

        if field == "genre":
            if hdrr_artist_only:
                flags.append("hdrr_artist_derived_cannot_overwrite_parent")
                return _emit(
                    DISP_REVIEW_CONFLICT,
                    proposed_value="",
                    change_kind=CHANGE_NONE,
                    confidence="MEDIUM",
                    reason_list=[f"hdrr_artist_derived_contradicts_existing_genre:{canonical_prior}_vs_{resolved_canon}"],
                    eligible_for_apply=False,
                )
            # Umbrella Dance / Club -> Hardstyle requires unanimous recording-supported Hardstyle evidence
            if is_umbrella_club_genre(raw_prior) and resolved_canon == "Hardstyle":
                flags.append("umbrella_dance_club_hardstyle")
                if resolved_conf == "HIGH" and identity_verified and indep_families:
                    return _emit(
                        DISP_PROPOSE_CORRECTION,
                        proposed_value=resolved_canon,
                        change_kind=CHANGE_SUBSTANTIVE,
                        confidence=resolved_conf,
                        reason_list=["unanimous_recording_supported_hardstyle_upgrade_from_umbrella"],
                        eligible_for_apply=True,
                    )
                return _emit(
                    DISP_REVIEW_CONFLICT,
                    proposed_value="",
                    change_kind=CHANGE_NONE,
                    confidence=resolved_conf,
                    reason_list=["umbrella_hardstyle_candidate_requires_stronger_recording_proof"],
                    eligible_for_apply=False,
                )
            if resolved_conf == "HIGH" and identity_verified and indep_families:
                return _emit(
                    DISP_PROPOSE_CORRECTION,
                    proposed_value=resolved_canon,
                    change_kind=CHANGE_SUBSTANTIVE,
                    confidence=resolved_conf,
                    reason_list=[f"strong_eligible_genre_correction:{canonical_prior}->{resolved_canon}"],
                    eligible_for_apply=True,
                )
            return _emit(
                DISP_REVIEW_CONFLICT,
                proposed_value="",
                change_kind=CHANGE_NONE,
                confidence=resolved_conf,
                reason_list=[f"genre_disagreement_requires_review:{canonical_prior}_vs_{resolved_canon}"],
                eligible_for_apply=False,
            )

        if field == "subgenre":
            if hdrr_artist_only:
                flags.append("hdrr_artist_derived_contradicts_existing_subgenre")
                return _emit(
                    DISP_REVIEW_CONFLICT,
                    proposed_value="",
                    change_kind=CHANGE_NONE,
                    confidence="MEDIUM",
                    reason_list=[f"hdrr_artist_derived_disagrees_with_subgenre:{canonical_prior}_vs_{resolved_canon}"],
                    eligible_for_apply=False,
                )
            if resolved_conf == "HIGH" and identity_verified and indep_families:
                return _emit(
                    DISP_PROPOSE_CORRECTION,
                    proposed_value=resolved_canon,
                    change_kind=CHANGE_SUBSTANTIVE,
                    confidence=resolved_conf,
                    reason_list=[f"strong_eligible_subgenre_correction:{canonical_prior}->{resolved_canon}"],
                    eligible_for_apply=True,
                )
            return _emit(
                DISP_REVIEW_CONFLICT,
                proposed_value="",
                change_kind=CHANGE_NONE,
                confidence=resolved_conf,
                reason_list=[f"subgenre_disagreement_requires_review:{canonical_prior}_vs_{resolved_canon}"],
                eligible_for_apply=False,
            )

    # 7. No eligible resolved evidence available (or blocked by terms/disabled/stale acoustic)
    # v2.2.10: cached acoustic_analyses rows are retired history only and never create a
    # conflict, support value, or correction proposal.
    # Distinguish plausible provisional retention vs unsupported review.
    unres_reasons: List[str] = []
    if provider_block:
        unres_reasons.append(f"evidence_blocked:{provider_block}")
        flags.append(f"blocked_evidence:{provider_block}")
    if excluded_cands:
        unres_reasons.append(f"excluded_candidates:{len(excluded_cands)}")

    # Check if existing value is plausibly provisional:
    # - Known canonical taxonomy label (or valid Camelot / integer BPM in [40, 350])
    # - AND either has MEDIUM_PROVISIONAL Sheet/DB state, or embedded tag agreement, or HDRR artist suggestion
    embedded_agrees = False
    if track_obj is not None:
        meta = getattr(track_obj, "metadata", None)
        if field == "genre" and getattr(meta, "embedded_genre", None):
            embedded_agrees = values_agree("genre", canonical_prior, meta.embedded_genre)
        elif field == "subgenre" and getattr(meta, "embedded_genre", None):
            embedded_agrees = values_agree("subgenre", canonical_prior, meta.embedded_genre)
        elif field == "bpm" and getattr(meta, "embedded_bpm", None):
            embedded_agrees = values_agree("bpm", canonical_prior, meta.embedded_bpm)
        elif field == "key" and getattr(meta, "embedded_key", None):
            embedded_agrees = values_agree("key", canonical_prior, meta.embedded_key)

    hdrr_artist_agrees = bool(
        field in ("genre", "subgenre")
        and hdrr_info.get("present")
        and any(values_agree(field, canonical_prior, hv) for hv in hdrr_info.get("values") or [])
    )

    is_plausible_taxonomy = (
        (field == "genre" and bool(canonical_genre(raw_prior)) and not is_umbrella_club_genre(raw_prior))
        or (field == "subgenre" and bool(canonical_subgenre(raw_prior)))
        or (field == "bpm" and _INT_BPM_RE.fullmatch(canonical_prior) is not None and 40 <= int(canonical_prior) <= 350)
        or (field == "key" and is_canonical_camelot(canonical_prior))
    )

    if embedded_agrees or hdrr_artist_agrees or (sheet_state_col.upper() == "MEDIUM_PROVISIONAL" and is_plausible_taxonomy):
        if embedded_agrees:
            unres_reasons.append("agrees_with_embedded_tag_only")
        if hdrr_artist_agrees:
            unres_reasons.append("agrees_with_hdrr_artist_suggestion")
        if sheet_state_col.upper() == "MEDIUM_PROVISIONAL":
            unres_reasons.append("existing_sheet_medium_provisional_state")
        return _emit(
            DISP_RETAIN_PROVISIONAL,
            proposed_value=canonical_prior,
            change_kind=CHANGE_TYPE_ONLY if bpm_string_repairable else CHANGE_NONE,
            confidence="MEDIUM" if (embedded_agrees or hdrr_artist_agrees) else "LOW",
            reason_list=unres_reasons or ["plausible_legacy_value_retained_provisionally"],
            eligible_for_apply=bool(bpm_string_repairable),
            registration_needed=False,
        )

    # v2.2.10: retired acoustic rows are never evidence or conflict triggers.
    if retired_evidence:
        unres_reasons.append("retired_or_unknown_provenance_cannot_support_or_correct_legacy_value")
    return _emit(
        DISP_REVIEW_UNSUPPORTED,
        proposed_value="",
        change_kind=CHANGE_TYPE_ONLY if bpm_string_repairable else CHANGE_NONE,
        confidence="LOW",
        reason_list=unres_reasons or ["insufficient_eligible_evidence_to_verify_legacy_value"],
        eligible_for_apply=bool(bpm_string_repairable),
        registration_needed=False,
    )


def run_offline_reconciliation(
    db: Any,
    config: Any,
    *,
    union_inventory: Mapping[str, Any],
    sheet_inventory: Optional[Mapping[str, Any]] = None,
    auxiliary_tabs: Optional[Mapping[str, Any]] = None,
    scope: str = "all",
    selected_file_ids: Optional[Sequence[str]] = None,
    previous_checkpoint: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run deterministic offline field-level reconciliation across all scoped tracks.

    Zero network calls, zero DB writes, zero Sheet writes, zero Drive moves.
    Supports incremental checkpoint reuse keyed by per-track input fingerprint so
    unchanged inputs are not re-evaluated while changed inputs are automatically
    invalidated and marked cleanly.
    """
    sheet_rows = dict((sheet_inventory or {}).get("rows_by_id") or {})
    sheet_dups = dict((sheet_inventory or {}).get("duplicate_ids") or {})
    sheet_dup_records = dict((sheet_inventory or {}).get("duplicate_row_records") or {})
    aux_linked = dict((auxiliary_tabs or {}).get("linked_by_file_id") or {})
    per_id_meta = dict(union_inventory.get("per_id") or {})

    # Prepare Sheet values map for library_authority
    sheet_values_map: Dict[str, Dict[str, str]] = {}
    for fid, row in sheet_rows.items():
        cells = row.get("cells") or row.get("core_cells") or {}
        sheet_values_map[fid] = {
            fname: _text((cells.get(fname) or {}).get("value")).strip()
            for fname in CORE_FIELDS
        }

    # Load unified authority records once (read-only)
    auth_bundle = load_authority_records(db, config, scope="all", sheet_values=sheet_values_map)
    auth_by_id: Dict[str, Dict[str, Any]] = {
        str(rec["file_id"]): rec for rec in (auth_bundle.get("tracks") or []) if rec.get("file_id")
    }

    # Load unresolved artist/title identity conflicts + raw candidates + acoustic rows + artist rules
    track_objs = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    scoped_ids = list(union_inventory.get("scoped_ids") or [])
    if selected_file_ids:
        wanted = {str(f).strip() for f in selected_file_ids if str(f).strip()}
        target_ids = sorted(wanted & set(per_id_meta.keys()))
        # Also include any explicitly selected IDs absent from inventory so they get HOLD_INTEGRITY
        for wid in sorted(wanted - set(target_ids)):
            target_ids.append(wid)
    else:
        target_ids = sorted(scoped_ids)

    candidates_map = db.get_candidates_map(target_ids) if target_ids else {}
    field_auth = load_field_authority(db, target_ids, include_acoustic=True)
    acoustic_by_id = dict(field_auth.get("acoustic") or {})
    conflicts_by_id = dict(field_auth.get("conflicts") or {})
    from contextlib import closing as _closing
    from .coverage import _disabled_families

    with _closing(db._get_connection()) as _lic_conn:
        cleared_families, _ = resolve_cleared_families(config, conn=_lic_conn)
    disabled_families = set(_disabled_families(config))
    try:
        active_artist_rules = load_artist_rules(
            db=db, config=config, active_only=True, seed_defaults=False
        )
    except Exception:  # noqa: BLE001
        active_artist_rules = []

    # Attach unresolved artist/title identity conflict flag onto auth records
    for fid, conf_map in conflicts_by_id.items():
        if fid in auth_by_id and (conf_map.get("artist") or conf_map.get("title")):
            auth_by_id[fid]["unresolved_identity_conflicts"] = True

    prev_items = dict((previous_checkpoint or {}).get("tracks") or {})
    reused_count = 0
    invalidated_count = 0
    newly_audited_count = 0

    field_records: List[Dict[str, Any]] = []
    track_summaries: Dict[str, Dict[str, Any]] = {}
    checkpoint_tracks: Dict[str, Dict[str, Any]] = {}

    from .live_progress import current as _current_progress

    _prog = _current_progress()
    if _prog is not None:
        _prog.set_total(len(target_ids))

    for idx_t, fid in enumerate(target_ids, start=1):
        meta = per_id_meta.get(fid) or {
            "effective_role": MEMBERSHIP_UNKNOWN,
            "is_sheet_duplicate": fid in sheet_dups,
        }
        is_dup = bool(meta.get("is_sheet_duplicate") or fid in sheet_dups)
        s_row = sheet_rows.get(fid)
        if s_row is None and is_dup and sheet_dup_records.get(fid):
            s_row = sheet_dup_records[fid][0]
        auth_rec = auth_by_id.get(fid)
        t_obj = track_objs.get(fid)
        raw_cands = list(candidates_map.get(fid) or [])
        ac_row = acoustic_by_id.get(fid)
        aux_recs = list(aux_linked.get(fid) or [])
        role = str(meta.get("effective_role") or MEMBERSHIP_UNKNOWN)

        # Deterministic input fingerprint for safe checkpoint reuse/invalidation
        input_fp = _sha256_obj(
            {
                "file_id": fid,
                "role": role,
                "is_dup": is_dup,
                "sheet_core": (s_row or {}).get("core_cells") if s_row else None,
                "sheet_fields": (s_row or {}).get("fields") if s_row else None,
                "auth_fields": (auth_rec or {}).get("fields") if auth_rec else None,
                "track_ver": getattr(getattr(t_obj, "metadata", None), "version", "") if t_obj else "",
                "cands_n": len(raw_cands),
                "ac_retired": "v2.2.10_acoustic_retirement",
                "ac_ver_history": (ac_row or {}).get("analyzer_version") if ac_row else "",
            }
        )

        prev_entry = prev_items.get(fid)
        if prev_entry and prev_entry.get("input_fingerprint") == input_fp:
            cached_fields = list(prev_entry.get("field_records") or [])
            cached_summary = dict(prev_entry.get("track_summary") or {})
            cached_summary["checkpoint_status"] = "reused_unchanged"
            field_records.extend(cached_fields)
            track_summaries[fid] = cached_summary
            checkpoint_tracks[fid] = prev_entry
            reused_count += 1
            continue

        cp_status = "stale_invalidated_re_audited" if prev_entry else "newly_audited"
        if prev_entry:
            invalidated_count += 1
        else:
            newly_audited_count += 1

        # Filter eligible candidates under the exact shared licensing/disabled/stale/acoustic contract
        if t_obj is not None:
            eligible_cands, _ = filter_eligible_candidates(
                t_obj,
                raw_cands,
                cleared_families=cleared_families,
                disabled_families=disabled_families,
                acoustic=ac_row,
            )
        else:
            eligible_cands = []
        sibling_genre = _text(((s_row or {}).get("core_cells") or {}).get("genre", {}).get("value")).strip()
        sibling_subgenre = _text(((s_row or {}).get("core_cells") or {}).get("subgenre", {}).get("value")).strip()

        t_fields: List[Dict[str, Any]] = []
        for fname in CORE_FIELDS:
            rec = reconcile_field(
                file_id=fid,
                field=fname,
                sheet_row=s_row,
                authority_record=auth_rec,
                track_obj=t_obj,
                raw_candidates=raw_cands,
                eligible_candidates=eligible_cands,
                acoustic_row=ac_row,
                auxiliary_records=aux_recs,
                membership_role=role,
                is_duplicate_id=is_dup,
                artist_rules=active_artist_rules,
                sibling_genre_value=sibling_genre,
                sibling_subgenre_value=sibling_subgenre,
            )
            t_fields.append(rec)
            field_records.append(rec)

        subjective_audit = _audit_subjective_fields(s_row, effective_role=role)

        # Parent-only routing readiness (strictly independent of subgenre/BPM/key!)
        parent_route_ready = False
        parent_route_hold = ""
        if auth_rec is not None:
            ta = track_authority(auth_rec)
            parent_route_ready = bool(ta.get("parent_routing_eligible"))
            parent_route_hold = _text((ta.get("parent") or {}).get("hold_reason"))
        else:
            parent_route_hold = "not_in_db_authority"

        present_count = sum(1 for r in t_fields if r["disposition"] != DISP_MISSING)
        audited_present_count = sum(
            1 for r in t_fields if r["disposition"] in AUDITED_PRESENT_DISPOSITIONS
        )
        fully_reviewed_track = bool(
            present_count > 0
            and audited_present_count == present_count
            and all(r["disposition"] != DISP_HOLD_INTEGRITY for r in t_fields)
        )

        t_summary = {
            "file_id": fid,
            "row_num": int((s_row or {}).get("row_num") or 0),
            "name": _text((s_row or {}).get("name")) or _text(getattr(t_obj, "name", "")) or fid,
            "membership_role": role,
            "present_core_fields": present_count,
            "audited_present_fields": audited_present_count,
            "missing_core_fields": len(CORE_FIELDS) - present_count,
            "fully_reviewed_present_fields": fully_reviewed_track,
            "dispositions": {r["field"]: r["disposition"] for r in t_fields},
            "change_kinds": {r["field"]: r["change_kind"] for r in t_fields},
            "parent_only_routing_ready": parent_route_ready,
            "parent_only_routing_hold": parent_route_hold,
            "subjective_discrepancies": subjective_audit["discrepancies"],
            "subjective_fields_retained": sorted(subjective_audit["present_fields"].keys()),
            "checkpoint_status": cp_status,
            "input_fingerprint": input_fp,
        }
        track_summaries[fid] = t_summary
        checkpoint_tracks[fid] = {
            "input_fingerprint": input_fp,
            "field_records": t_fields,
            "track_summary": t_summary,
        }
        if _prog is not None and (idx_t % 25 == 0 or idx_t == len(target_ids)):
            _prog.item(f"{fid[:10]} ({idx_t}/{len(target_ids)})", advance=25 if idx_t % 25 == 0 else (idx_t % 25))

    # Build exact per-field and global coverage/tracker metrics
    per_field_metrics: Dict[str, Dict[str, int]] = {}
    for fname in CORE_FIELDS:
        f_recs = [r for r in field_records if r["field"] == fname]
        disp_c = Counter(r["disposition"] for r in f_recs)
        ck_c = Counter(r["change_kind"] for r in f_recs)
        present_n = sum(1 for r in f_recs if r["disposition"] != DISP_MISSING)
        per_field_metrics[fname] = {
            "scoped_tracks": len(f_recs),
            "present_nonplaceholder": present_n,
            "missing_backlog": int(disp_c[DISP_MISSING]),
            "audited_present": sum(int(disp_c[d]) for d in AUDITED_PRESENT_DISPOSITIONS),
            "preserve_manual": int(disp_c[DISP_PRESERVE_MANUAL]),
            "retain_supported": int(disp_c[DISP_RETAIN_SUPPORTED]),
            "retain_provisional": int(disp_c[DISP_RETAIN_PROVISIONAL]),
            "propose_correction": int(disp_c[DISP_PROPOSE_CORRECTION]),
            "review_conflict": int(disp_c[DISP_REVIEW_CONFLICT]),
            "review_unsupported": int(disp_c[DISP_REVIEW_UNSUPPORTED]),
            "hold_integrity": int(disp_c[DISP_HOLD_INTEGRITY]),
            "proposed_state_registrations": sum(1 for r in f_recs if r["registration_proposal_needed"]),
            "type_only_repairs": sum(1 for r in f_recs if r["type_only_repair_needed"]),
            "alias_normalizations": int(ck_c[CHANGE_ALIAS_NORMALIZATION]),
            "substantive_corrections": int(ck_c[CHANGE_SUBSTANTIVE]),
            "legacy_without_state": sum(1 for r in f_recs if "legacy_populated_without_state" in r["flags"]),
            "lock_disagreements": sum(1 for r in f_recs if "lock_disagreement_noted" in r["flags"]),
        }

    total_eligible_existing_fields = sum(m["present_nonplaceholder"] for m in per_field_metrics.values())
    total_audited_existing_fields = sum(m["audited_present"] for m in per_field_metrics.values())
    fully_reviewed_tracks = sum(1 for ts in track_summaries.values() if ts["fully_reviewed_present_fields"])
    tracks_with_any_reviewed = sum(1 for ts in track_summaries.values() if ts["audited_present_fields"] > 0)

    # Separate historical evidence coverage vs current authority vs live verified writes/moves
    tracks_with_any_legacy = sum(1 for ts in track_summaries.values() if ts["present_core_fields"] > 0)
    tracks_with_any_supported = sum(
        1
        for ts in track_summaries.values()
        if any(d in (DISP_RETAIN_SUPPORTED, DISP_PRESERVE_MANUAL) for d in ts["dispositions"].values())
    )

    priority_flag_counts: Counter = Counter()
    for r in field_records:
        for fl in r["flags"]:
            priority_flag_counts[fl] += 1

    return {
        "version": LEGACY_RECONCILIATION_VERSION,
        "generated_utc": _utc_now(),
        "read_only": True,
        "network_requests": 0,
        "db_mutations": 0,
        "sheet_writes": 0,
        "drive_moves": 0,
        "durable_decision": False,
        "scope": scope,
        "checkpoint_stats": {
            "reused_unchanged": reused_count,
            "stale_invalidated_re_audited": invalidated_count,
            "newly_audited": newly_audited_count,
            "checkpoint_is_durable_decision": False,
        },
        "tracker": {
            "denominators": {
                "scoped_tracks": len(track_summaries),
                "total_eligible_existing_fields": total_eligible_existing_fields,
                "total_audited_existing_fields": total_audited_existing_fields,
                "total_missing_backlog_fields": sum(m["missing_backlog"] for m in per_field_metrics.values()),
                "tracks_fully_reviewed_present_fields": fully_reviewed_tracks,
                "tracks_with_partial_or_any_reviewed_field": tracks_with_any_reviewed,
                "parent_only_routing_ready_tracks": sum(
                    1 for ts in track_summaries.values() if ts["parent_only_routing_ready"]
                ),
            },
            "measures": {
                "historical_evidence_coverage_tracks": tracks_with_any_legacy,
                "current_authority_supported_tracks": tracks_with_any_supported,
                "live_verified_writes_executed": 0,
                "live_verified_moves_executed": 0,
                "accepted_decisions_applied": 0,
            },
            "per_field": per_field_metrics,
            "priority_flags": dict(priority_flag_counts.most_common(40)),
        },
        "acoustic_retirement": {
            "version": "v2.2.10_acoustic_retirement",
            "acoustic_retired": True,
            "retired_evidence_field_records": sum(1 for r in field_records if r.get("retired_evidence")),
            "active_acoustic_evidence_used": 0,
        },
        "field_records": field_records,
        "track_summaries": track_summaries,
        "checkpoint_payload": {
            "version": LEGACY_RECONCILIATION_VERSION,
            "durable_decision": False,
            "generated_utc": _utc_now(),
            "tracks": checkpoint_tracks,
        },
        "licensing_audit": auth_bundle.get("licensing_audit") or {},
    }
