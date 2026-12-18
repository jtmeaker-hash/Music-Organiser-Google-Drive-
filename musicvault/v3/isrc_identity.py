"""ISRC-first recording identity analysis (pure/read-only, no network or mutation).

Safety rules:
- Validate/normalize ISO 3901-shaped codes (2 letters + 3 alphanumerics + 7 digits),
  preserving the raw value, provider/provenance and all genuinely evidenced codes.
- A syntactically valid code is not trusted by itself.  Only explicit trusted embedded
  tags or authoritative, permitted, recording-linked catalogue evidence enter the
  trusted index.  Blocked/restricted providers and unverified metadata candidates are
  reported but never used as ISRC authority.
- Exact MD5 is a separate byte-duplicate evidence class.
- Missing ISRC is unknown, not non-duplicate; different ISRCs are not conclusive proof
  of non-duplicate identity.
- Matching trusted codes with conflicting artist/version/duration or ambiguous
  multi-code assignments are HELD for review, never merged.
- No function deletes, moves, renames, quarantines, ingests or selects a survivor.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .duplicate_identity import (
    AUTO_ACTION_NONE,
    ST_DIFF_ARTIST,
    ST_EXACT_MD5,
    ST_HOLD_AMBIGUOUS,
    ST_HOLD_IDENTITY,
    ST_HOLD_VERSION,
    ST_NO_MATCH,
    classify_pair as classify_metadata_pair,
)
from .util import extract_version_tokens, norm, parse_artists, versions_compatible

ISRC_SCHEMA = "musicvault_v302_isrc_identity_1"
ISRC_STRUCTURE_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")
ISRC_SEPARATOR_RE = re.compile(r"[\s\-\._]+")
_MULTI_SPLIT_RE = re.compile(r"[;,\|/\n\r]+")

# Evidence hierarchy / pair statuses.
ST_SAME_ID = "SAME_EXACT_ID"
ST_EXACT_MD5_BYTE = ST_EXACT_MD5
ST_TRUSTED_ISRC_DUPLICATE = "TRUSTED_ISRC_RECORDING_DUPLICATE_CANDIDATE"
ST_RECORDING_ID_CANDIDATE = "RECORDING_ID_RECORDING_DUPLICATE_CANDIDATE"
ST_HOLD_ISRC_VERSION = "HOLD_ISRC_VERSION_CONFLICT"
ST_HOLD_ISRC_ARTIST = "HOLD_ISRC_ARTIST_CONFLICT"
ST_HOLD_ISRC_DURATION = "HOLD_ISRC_DURATION_CONFLICT"
ST_HOLD_ISRC_AMBIGUOUS = "HOLD_ISRC_AMBIGUOUS_OR_INVALID"
ST_HOLD_RECORDING_VERSION = "HOLD_RECORDING_ID_VERSION_CONFLICT"
ST_HOLD_RECORDING_ARTIST = "HOLD_RECORDING_ID_ARTIST_CONFLICT"
ST_HOLD_AMBIGUOUS_ISRC_FILENAME = ST_HOLD_AMBIGUOUS
ST_HOLD_IDENTITY_ISRC = ST_HOLD_IDENTITY
ST_HOLD_VERSION_ISRC = ST_HOLD_VERSION

# Trusted/weak/blocked evidence classes.
SOURCE_EMBEDDED = "embedded_tag"
SOURCE_TRUSTED_CATALOGUE = "trusted_catalogue_recording_link"
SOURCE_WEAK_CATALOGUE = "weak_or_unverified_catalogue_candidate"
SOURCE_BLOCKED = "blocked_or_policy_restricted_provider"
TRUSTED_SOURCE_KINDS = {SOURCE_EMBEDDED, SOURCE_TRUSTED_CATALOGUE}
TRUSTED_CATALOGUE_FAMILIES = {"hdrr", "musicbrainz"}
BLOCKED_FAMILIES = {"sonovault", "audiometa", "getsongbpm", "songbpm"}
WEAK_FAMILIES = {"discogs", "wikidata", "local_acoustic", "local_acoustic_dsp", "text", "musicbrainz_text"}

# Availability / profile labels.
AVAIL_TRUSTED_EMBEDDED = "trusted_valid_embedded_tag"
AVAIL_TRUSTED_CATALOGUE = "trusted_valid_catalogue_recording_isrc"
AVAIL_MISSING = "missing"
AVAIL_INVALID = "invalid"
AVAIL_AMBIGUOUS_MULTIPLE = "ambiguous_multiple_valid_isrcs"
AVAIL_MIXED_INVALID = "mixed_valid_and_invalid_isrc"
AVAIL_WEAK_ONLY = "weak_or_unverified_isrc_candidate_only"
AVAIL_BLOCKED_ONLY = "blocked_or_restricted_provider_isrc_only"
AVAIL_UNKNOWN_NOT_CAPTURED = "unknown_not_captured_in_existing_evidence"

MATERIAL_DURATION_ABS_SECONDS = 3.0
MATERIAL_DURATION_REL_FRACTION = 0.02


# ---------------------------------------------------------------------------
# Normalization / validation
# ---------------------------------------------------------------------------

def _validate_normalized(code: str) -> Tuple[bool, str]:
    if not code:
        return False, "empty_or_separator_only"
    if len(code) != 12:
        return False, f"length_{len(code)}_expected_12"
    if not ISRC_STRUCTURE_RE.fullmatch(code):
        return False, "structure_expected_2_letters_3_alnum_7_digits"
    return True, "ok"


def _split_raw_values(raw: Any) -> List[str]:
    text = "" if raw is None else str(raw).strip()
    if not text:
        return []
    if _MULTI_SPLIT_RE.search(text):
        parts = [p.strip() for p in _MULTI_SPLIT_RE.split(text) if p.strip()]
        if parts:
            return parts
    # Preserve internal ISO hyphens/spaces (QT - 65Z - 26 - 44524) as one value.
    cleaned = ISRC_SEPARATOR_RE.sub("", text).upper()
    if ISRC_STRUCTURE_RE.fullmatch(cleaned):
        return [text]
    # Whitespace-separated list of otherwise compact codes.
    bits = [b for b in re.split(r"\s+", text) if b.strip()]
    if len(bits) > 1:
        return bits
    return [text]


def normalize_isrc(raw: Any) -> Dict[str, Any]:
    """Normalize one raw value (possibly multiple evidenced codes), never infer codes."""
    raw_text = "" if raw is None else str(raw).strip()
    values: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for piece in _split_raw_values(raw_text):
        cleaned = ISRC_SEPARATOR_RE.sub("", piece).upper()
        valid, reason = _validate_normalized(cleaned)
        entry = {
            "raw": piece,
            "normalized": cleaned if valid else "",
            "attempted_normalized": cleaned,
            "valid": valid,
            "reason": reason,
        }
        values.append(entry)
        if valid:
            seen.add(cleaned)
    valid_values = [v["normalized"] for v in values if v["valid"]]
    # Stable unique order.
    normalized_values = sorted(seen)
    invalid_values = [v for v in values if not v["valid"]]
    if not raw_text:
        status = "missing"
        reason = "missing"
    elif not values:
        status = "invalid"
        reason = "no_values"
    elif not valid_values:
        status = "invalid"
        reason = invalid_values[0]["reason"] if invalid_values else "invalid_structure"
    elif invalid_values:
        status = "mixed"
        reason = "contains_invalid_component"
    elif len(normalized_values) > 1:
        status = "multiple_valid"
        reason = "multiple_distinct_valid_isrcs_present"
    else:
        status = "valid"
        reason = "valid_isrc_structure"
    return {
        "raw": raw_text,
        "raw_values": [v["raw"] for v in values],
        "values": values,
        "normalized": normalized_values[0] if len(normalized_values) == 1 else "",
        "normalized_values": normalized_values,
        "invalid_values": invalid_values,
        "valid": status in ("valid", "multiple_valid"),
        "single_valid": status == "valid",
        "multiple_valid": status == "multiple_valid",
        "multiple_distinct_valid": len(normalized_values) > 1,
        "status": status,
        "reason": reason,
    }


def is_valid_isrc_structure(raw: Any) -> bool:
    parsed = normalize_isrc(raw)
    return bool(parsed["single_valid"])


# ---------------------------------------------------------------------------
# Evidence trust policy and per-file profiles
# ---------------------------------------------------------------------------

def trust_decision_for_catalogue(
    *,
    source_family: Any = "",
    provider: Any = "",
    verification: Any = "",
    verified_recording_link: bool = False,
    trusted_catalogue_isrc: bool = False,
) -> Dict[str, Any]:
    """Classify a cached catalogue ISRC as trusted, weak or blocked.

    Only permitted provider families (HDRR/MusicBrainz) with a verified exact-recording
    link and explicit authoritative recording-linked ISRC are trusted.  Duration/text/
    generic matches are candidate-only.  Disabled/restricted providers never become
    ISRC authority.
    """
    family = str(source_family or "").strip().lower().replace(" ", "_")
    prov = str(provider or "").strip()
    ver = str(verification or "").strip()
    if family in BLOCKED_FAMILIES or any(name in prov.lower() for name in ("sonovault", "audiometa", "getsongbpm")):
        return {
            "source_kind": SOURCE_BLOCKED,
            "trusted": False,
            "reason": "disabled_or_policy_restricted_provider_cannot_supply_isrc_authority",
            "source_family": family or prov.lower(),
        }
    if family in TRUSTED_CATALOGUE_FAMILIES or prov.lower() in ("hdrr", "musicbrainz"):
        ver_low = ver.lower().strip()
        verification_supports_isrc_authority = ver_low in (
            "isrc supported", "verified recording identity", "exact recording id",
            "trusted recording link", "isrc_verified_recording_link",
        )
        if trusted_catalogue_isrc and verified_recording_link and verification_supports_isrc_authority:
            return {
                "source_kind": SOURCE_TRUSTED_CATALOGUE,
                "trusted": True,
                "reason": "permitted_cached_authoritative_recording_linked_isrc",
                "source_family": family or prov.lower(),
            }
        return {
            "source_kind": SOURCE_WEAK_CATALOGUE,
            "trusted": False,
            "reason": (
                "catalogue_recording_link_not_verified_for_isrc_authority"
                if verified_recording_link is False or not trusted_catalogue_isrc
                else "catalogue_isrc_not_authoritative"
            ),
            "source_family": family or prov.lower(),
        }
    if family in WEAK_FAMILIES or not family:
        return {
            "source_kind": SOURCE_WEAK_CATALOGUE,
            "trusted": False,
            "reason": "weak_or_non_authoritative_isrc_source",
            "source_family": family or prov.lower() or "unknown",
        }
    return {
        "source_kind": SOURCE_WEAK_CATALOGUE,
        "trusted": False,
        "reason": "unapproved_isrc_source_type",
        "source_family": family,
    }


def make_isrc_evidence(
    file_id: str,
    raw: Any,
    *,
    source_kind: str = SOURCE_EMBEDDED,
    provider: str = "embedded_tag",
    source_family: str = "embedded_tag",
    verification: str = "embedded_tag_read",
    trust: Optional[bool] = None,
    trust_reason: str = "",
    provenance: Optional[Mapping[str, Any]] = None,
    recording_id: str = "",
    observed_utc: str = "",
) -> Dict[str, Any]:
    """Create a provenance-preserving ISRC evidence record.

    ``trust`` is decided by the caller's policy (or defaults to embedded-only trust).
    The parsed raw value is always preserved even when invalid/untrusted.
    """
    parsed = normalize_isrc(raw)
    if trust is None:
        trust = bool(source_kind == SOURCE_EMBEDDED and parsed["single_valid"])
        if trust:
            trust_reason = "explicit_embedded_tag_read_valid_structure"
        elif parsed["status"] == "missing":
            trust_reason = "missing"
        elif parsed["status"] in ("invalid", "mixed"):
            trust_reason = "invalid_or_mixed_isrc_not_trusted"
        elif parsed["status"] == "multiple_valid":
            trust_reason = "multiple_codes_ambiguous_for_automatic_matching"
        else:
            trust_reason = trust_reason or "source_not_trusted"
    return {
        "file_id": str(file_id or ""),
        "source_kind": str(source_kind or ""),
        "provider": str(provider or ""),
        "source_family": str(source_family or ""),
        "verification": str(verification or ""),
        "trusted": bool(trust),
        "trust_reason": str(trust_reason or ""),
        "recording_id": str(recording_id or ""),
        "observed_utc": str(observed_utc or ""),
        "provenance": dict(provenance or {}),
        "parsed": parsed,
    }


def extract_file_isrc_profile(
    file_record: Mapping[str, Any],
    *,
    catalogue_evidence: Sequence[Mapping[str, Any]] = (),
    observed_utc: str = "",
) -> Dict[str, Any]:
    """Build per-file ISRC coverage/profile from raw/cached evidence only.

    ``file_record`` may carry ``embedded_isrc``, ``file_id``, ``file_name``/``name``,
    ``embedded_artist``/``artist``, ``embedded_title``/``title``,
    ``embedded_version``/``version``, ``duration``, ``md5``, ``size``, ``recording_id``,
    and an optional ``isrc_not_captured`` flag (incoming evidence capture).
    """
    fid = str(file_record.get("file_id") or "")
    name = str(file_record.get("file_name") or file_record.get("name") or "")
    embedded_raw = file_record.get("embedded_isrc", file_record.get("isrc", ""))
    if embedded_raw is None:
        embedded_raw = ""
    evidence: List[Dict[str, Any]] = []
    if str(embedded_raw).strip():
        evidence.append(make_isrc_evidence(
            fid, embedded_raw, source_kind=SOURCE_EMBEDDED, provider="embedded_tag",
            source_family="embedded_tag", verification="embedded_tag_read",
            trust=None, provenance={"raw_field": "embedded_isrc"}, observed_utc=observed_utc,
        ))
    elif file_record.get("isrc_not_captured"):
        evidence.append(make_isrc_evidence(
            fid, "", source_kind="not_captured", provider="existing_incoming_evidence",
            source_family="incoming_capture", verification="no_embedded_tag_capture",
            trust=False, trust_reason="isrc_not_captured_cannot_distinguish_missing_from_invalid",
            provenance={"metadata_source": file_record.get("metadata_source") or "filename_md5_size_only"},
            observed_utc=observed_utc,
        ))
    else:
        evidence.append(make_isrc_evidence(
            fid, "", source_kind=SOURCE_EMBEDDED, provider="embedded_tag",
            source_family="embedded_tag", verification="embedded_tag_read",
            trust=False, trust_reason="missing_embedded_isrc", observed_utc=observed_utc,
        ))

    for ce in catalogue_evidence:
        raw_c = ce.get("isrc", ce.get("raw_isrc", ce.get("value", "")))
        fam = ce.get("source_family", ce.get("provider", ""))
        prov = ce.get("provider", "")
        ver = ce.get("verification", "")
        verified_link = bool(ce.get("verified_recording_link", False))
        authoritative = bool(ce.get("trusted_catalogue_isrc", ce.get("recording_linked_isrc", False)))
        decision = trust_decision_for_catalogue(
            source_family=fam, provider=prov, verification=ver,
            verified_recording_link=verified_link, trusted_catalogue_isrc=authoritative,
        )
        ev_kind = str(ce.get("source_kind") or decision["source_kind"])
        trusted = bool(decision["trusted"] or ce.get("trusted") is True and ev_kind in TRUSTED_SOURCE_KINDS)
        reason = str(ce.get("trust_reason") or decision["reason"])
        if trusted and ev_kind == SOURCE_TRUSTED_CATALOGUE:
            reason = decision["reason"]
        evidence.append(make_isrc_evidence(
            fid, raw_c, source_kind=ev_kind, provider=prov, source_family=fam,
            verification=ver, trust=trusted, trust_reason=reason,
            recording_id=str(ce.get("recording_id") or ""),
            provenance={k: v for k, v in ce.items() if k not in ("isrc", "raw_isrc", "value")},
            observed_utc=str(ce.get("observed_utc") or observed_utc),
        ))

    trusted_codes: Set[str] = set()
    ambiguous_codes: Set[str] = set()
    invalid_raw: List[str] = []
    raw_values: List[str] = []
    weak_codes: Set[str] = set()
    blocked_codes: Set[str] = set()
    trusted_evidence: List[Dict[str, Any]] = []
    ambiguous_evidence: List[Dict[str, Any]] = []
    weak_evidence: List[Dict[str, Any]] = []
    blocked_evidence: List[Dict[str, Any]] = []
    mixed_or_invalid = False
    for ev in evidence:
        parsed = ev["parsed"]
        kind = ev["source_kind"]
        if parsed["raw"]:
            raw_values.append(parsed["raw"])
        if kind == SOURCE_BLOCKED:
            blocked_codes.update(parsed["normalized_values"])
            blocked_evidence.append(ev)
        elif ev["trusted"] and kind in TRUSTED_SOURCE_KINDS and parsed["single_valid"]:
            trusted_codes.add(parsed["normalized"])
            trusted_evidence.append(ev)
        elif ev["trusted"] and kind in TRUSTED_SOURCE_KINDS and parsed["multiple_valid"]:
            ambiguous_codes.update(parsed["normalized_values"])
            ambiguous_evidence.append(ev)
        elif parsed["normalized_values"]:
            weak_codes.update(parsed["normalized_values"])
            weak_evidence.append(ev)
        if parsed["multiple_valid"] and kind != SOURCE_BLOCKED:
            ambiguous_codes.update(parsed["normalized_values"])
            ambiguous_evidence.append(ev)
        if parsed["status"] in ("invalid", "mixed"):
            mixed_or_invalid = True
            for iv in parsed["invalid_values"]:
                if iv.get("raw") or parsed["raw"]:
                    invalid_raw.append(str(iv.get("raw") or parsed["raw"]))
            # A mixed valid+invalid assignment is not trustworthy even if one code parses.
            trusted_codes.difference_update(parsed["normalized_values"])
            weak_codes.update(parsed["normalized_values"])
        elif parsed["status"] == "missing":
            invalid_raw = invalid_raw  # missing is not invalid
        for pv in parsed["values"]:
            if not pv["valid"] and pv.get("raw"):
                # Keep the exact raw invalid token (retain '-' etc.).
                if pv["raw"] not in invalid_raw:
                    invalid_raw.append(pv["raw"])

    # Ambiguity from multiple distinct trusted codes: do not put them in the single-code trusted index.
    if len(trusted_codes) > 1 or (ambiguous_codes and trusted_codes):
        ambiguous_codes.update(trusted_codes)
        trusted_codes = set()

    # Blocked/weak provider candidates never remove a trusted embedded/catalogue code;
    # they are reported separately and never added to the trusted index.

    not_captured = bool(file_record.get("isrc_not_captured"))
    embedded_valid = any(
        ev["source_kind"] == SOURCE_EMBEDDED and ev["trusted"] and ev["parsed"]["single_valid"]
        for ev in evidence
    )
    catalogue_valid = any(
        ev["source_kind"] == SOURCE_TRUSTED_CATALOGUE and ev["trusted"] for ev in evidence
    )
    if not_captured and not embedded_raw:
        availability = AVAIL_UNKNOWN_NOT_CAPTURED
    elif ambiguous_codes:
        availability = AVAIL_AMBIGUOUS_MULTIPLE
    elif embedded_valid:
        availability = AVAIL_TRUSTED_EMBEDDED
    elif mixed_or_invalid:
        availability = AVAIL_MIXED_INVALID if trusted_codes else AVAIL_INVALID
    elif catalogue_valid and trusted_codes:
        availability = AVAIL_TRUSTED_CATALOGUE
    elif blocked_codes and not (trusted_codes or weak_codes):
        availability = AVAIL_BLOCKED_ONLY
    elif weak_codes:
        availability = AVAIL_WEAK_ONLY
    else:
        availability = AVAIL_MISSING

    artist = str(file_record.get("embedded_artist", file_record.get("artist", "")) or "")
    title = str(file_record.get("embedded_title", file_record.get("title", "")) or "")
    version = str(file_record.get("embedded_version", file_record.get("version", "")) or "")
    duration = file_record.get("duration")
    try:
        dur_val = float(duration) if duration not in (None, "") else None
    except (TypeError, ValueError):
        dur_val = None
    base_title, version_tokens, remixer = extract_version_tokens(title)
    artists = parse_artists(artist) if artist else []
    return {
        "file_id": fid,
        "file_name": name,
        "artist": artist,
        "title": title,
        "version": version,
        "duration": dur_val,
        "md5": str(file_record.get("md5") or "").strip().lower(),
        "size": int(file_record.get("size") or 0),
        "recording_id": str(file_record.get("recording_id") or ""),
        "cohort": str(file_record.get("cohort") or ("incoming" if file_record.get("is_incoming") else "active")),
        "isrc_availability": availability,
        "isrc_not_captured": not_captured,
        "embedded_isrc_raw": str(embedded_raw or ""),
        "raw_values_preserved": raw_values,
        "trusted_isrcs": sorted(trusted_codes),
        "ambiguous_isrcs": sorted(ambiguous_codes - trusted_codes),
        "invalid_raw_values": sorted(set(invalid_raw)),
        "weak_unverified_isrcs": sorted(weak_codes - trusted_codes - ambiguous_codes),
        "blocked_provider_isrcs": sorted(blocked_codes),
        "multiple_distinct_valid_isrcs": len(trusted_codes) + len(ambiguous_codes) > 1,
        "isrc_evidence": evidence,
        "trusted_evidence": trusted_evidence,
        "ambiguous_evidence": ambiguous_evidence,
        "weak_evidence": weak_evidence,
        "blocked_evidence": blocked_evidence,
        "metadata_status": {
            "base_title": base_title,
            "version_tokens": sorted(version_tokens),
            "remixer": remixer,
            "artists": artists,
        },
    }


def incoming_profile_from_existing_capture(record: Mapping[str, Any], *, observed_utc: str = "") -> Dict[str, Any]:
    """Profile an incoming Electric Fox row from existing filename/MD5/size evidence only."""
    raw = {
        "file_id": record.get("file_id") or record.get("incoming_file_id"),
        "name": record.get("name") or record.get("incoming_name") or "",
        "md5": record.get("incoming_md5") or record.get("md5") or "",
        "size": record.get("incoming_size_bytes") or record.get("size") or 0,
        "artist": record.get("parsed_artist") or "",
        "title": record.get("parsed_title") or "",
        "is_incoming": True,
        "cohort": "incoming",
        "isrc_not_captured": True,
        "metadata_source": "existing_incoming_capture_filename_md5_size_only",
    }
    profile = extract_file_isrc_profile(raw, catalogue_evidence=(), observed_utc=observed_utc)
    profile["metadata_status"]["incoming_artist_is_filename_parse_only"] = True
    return profile


# ---------------------------------------------------------------------------
# Index and pair classification
# ---------------------------------------------------------------------------

def pair_key(file_a: str, file_b: str) -> Tuple[str, str]:
    a, b = str(file_a), str(file_b)
    return (a, b) if a <= b else (b, a)


def index_trusted_isrc(profiles: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Index normalized trusted ISRC -> exact file IDs; deduplicate unordered pairs."""
    index: Dict[str, Set[str]] = {}
    ambiguous_index: Dict[str, Set[str]] = {}
    file_multi: Set[str] = set()
    for prof in profiles:
        fid = str(prof.get("file_id") or "")
        codes = list(prof.get("trusted_isrcs") or [])
        if len(codes) > 1:
            file_multi.add(fid)
        for code in codes:
            index.setdefault(str(code), set()).add(fid)
        for code in prof.get("ambiguous_isrcs") or []:
            ambiguous_index.setdefault(str(code), set()).add(fid)
    groups: List[Dict[str, Any]] = []
    all_pairs: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for code in sorted(index):
        ids = sorted(index[code])
        if len(ids) < 2:
            continue
        groups.append({
            "normalized_isrc": code,
            "file_ids": ids,
            "file_count": len(ids),
            "ambiguous_multi_code_files": sorted(set(ids) & file_multi),
            "codes_in_group": [code],
        })
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                k = pair_key(ids[i], ids[j])
                entry = all_pairs.setdefault(k, {"pair_key": list(k), "shared_trusted_isrcs": set(), "group_codes": set()})
                entry["shared_trusted_isrcs"].add(code)
                entry["group_codes"].add(code)
    # Merge groups with identical file-id sets (multiple evidenced codes linking same files).
    merged: List[Dict[str, Any]] = []
    for g in groups:
        target = next((m for m in merged if m["file_ids"] == g["file_ids"]), None)
        if target:
            target["normalized_isrcs"].append(g["normalized_isrc"])
            target["codes_in_group"].append(g["normalized_isrc"])
        else:
            merged.append({
                "normalized_isrc": g["normalized_isrc"],
                "normalized_isrcs": [g["normalized_isrc"]],
                "file_ids": g["file_ids"],
                "file_count": g["file_count"],
                "ambiguous_multi_code_files": g["ambiguous_multi_code_files"],
                "codes_in_group": list(g["codes_in_group"]),
            })
    ambiguous_groups = [
        {"normalized_isrc": code, "file_ids": sorted(ids), "file_count": len(ids)}
        for code, ids in sorted(ambiguous_index.items())
    ]
    pairs = []
    for k in sorted(all_pairs):
        p = all_pairs[k]
        pairs.append({
            "pair_key": list(k),
            "shared_trusted_isrcs": sorted(p["shared_trusted_isrcs"]),
            "group_codes": sorted(p["group_codes"]),
            "unique_unordered_pair": True,
        })
    return {
        "index": {code: sorted(ids) for code, ids in sorted(index.items())},
        "groups": merged,
        "ambiguous_index": {code: sorted(ids) for code, ids in sorted(ambiguous_index.items())},
        "ambiguous_groups": ambiguous_groups,
        "pairs": pairs,
        "unique_unordered_pair_count": len(pairs),
        "ambiguous_code_count": len(ambiguous_index),
        "file_count_with_multiple_trusted_codes": len(file_multi),
    }


def _artists_contradict(prof_a: Mapping[str, Any], prof_b: Mapping[str, Any]) -> bool:
    a = set((prof_a.get("metadata_status") or {}).get("artists") or parse_artists(prof_a.get("artist") or ""))
    b = set((prof_b.get("metadata_status") or {}).get("artists") or parse_artists(prof_b.get("artist") or ""))
    if not a or not b:
        return False
    return not bool(a & b)


def _version_conflict(prof_a: Mapping[str, Any], prof_b: Mapping[str, Any]) -> bool:
    ta = str(prof_a.get("title") or prof_a.get("file_name") or "")
    tb = str(prof_b.get("title") or prof_b.get("file_name") or "")
    if ta and tb and not versions_compatible(ta, tb):
        return True
    # An explicit remix/edit/extended/radio/VIP marker conflicts with an unlabelled
    # title too (implicit original vs explicit different edition).  Explicit
    # Original Mix and no marker are compatible; minor remaster/encoding labels are not
    # in the strict version set and remain distinguishable via other evidence.
    _, ta_vers, ta_rem = extract_version_tokens(ta) if ta else ("", set(), "")
    _, tb_vers, tb_rem = extract_version_tokens(tb) if tb else ("", set(), "")
    strict_kinds = {
        "remix", "vip", "bootleg", "rework", "flip", "refix", "mashup", "acoustic",
        "instrumental", "live", "spedup", "slowed", "extendedmix", "radioedit", "radiomix",
        "shortcut", "radiocut",
    }
    def strict_set(tokens: Set[str], rem: str) -> Set[str]:
        s = {v for v in tokens if v in strict_kinds or v.startswith(("remix:", "edit:"))}
        if rem:
            s.add(f"remix:{rem}")
        return s
    if strict_set(ta_vers, ta_rem) != strict_set(tb_vers, tb_rem):
        return True
    va = str(prof_a.get("version") or "").strip().lower()
    vb = str(prof_b.get("version") or "").strip().lower()
    meaningful = lambda v: v not in ("", "embedded", "unknown", "filename", "sheet", "folder", "tag", "local_tag")
    if meaningful(va) and meaningful(vb):
        if va != vb:
            # Explicit version labels missing/extra markers can indicate different editions.
            sa = set(x for x in re.split(r"[,\s]+", va) if x)
            sb = set(x for x in re.split(r"[,\s]+", vb) if x)
            if sa != sb:
                return True
    return False


def _duration_conflict(prof_a: Mapping[str, Any], prof_b: Mapping[str, Any]) -> Tuple[bool, Optional[Dict[str, Any]]]:
    da, db = prof_a.get("duration"), prof_b.get("duration")
    if da is None or db is None:
        return False, None
    try:
        da, db = float(da), float(db)
    except (TypeError, ValueError):
        return False, None
    if da <= 0 or db <= 0:
        return False, None
    diff = abs(da - db)
    tolerance = max(MATERIAL_DURATION_ABS_SECONDS, MATERIAL_DURATION_REL_FRACTION * max(da, db))
    return diff > tolerance, {"duration_a": da, "duration_b": db, "abs_diff": round(diff, 3), "tolerance": round(tolerance, 3)}


def _profile_brief(prof: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "file_id": prof.get("file_id"),
        "file_name": prof.get("file_name"),
        "cohort": prof.get("cohort"),
        "artist": prof.get("artist"),
        "title": prof.get("title"),
        "version": prof.get("version"),
        "md5": prof.get("md5"),
        "size": prof.get("size"),
        "duration": prof.get("duration"),
        "recording_id": prof.get("recording_id"),
        "embedded_isrc_raw": prof.get("embedded_isrc_raw"),
        "raw_values_preserved": prof.get("raw_values_preserved"),
        "trusted_isrcs": prof.get("trusted_isrcs"),
        "ambiguous_isrcs": prof.get("ambiguous_isrcs"),
        "invalid_raw_values": prof.get("invalid_raw_values"),
        "weak_unverified_isrcs": prof.get("weak_unverified_isrcs"),
        "blocked_provider_isrcs": prof.get("blocked_provider_isrcs"),
        "isrc_availability": prof.get("isrc_availability"),
    }


def classify_isrc_pair(prof_a: Mapping[str, Any], prof_b: Mapping[str, Any]) -> Dict[str, Any]:
    """Classify one exact pair using ISRC-first evidence hierarchy (pure, no mutation)."""
    fid_a, fid_b = str(prof_a.get("file_id") or ""), str(prof_b.get("file_id") or "")
    key = pair_key(fid_a, fid_b)
    md5_a, md5_b = str(prof_a.get("md5") or "").lower(), str(prof_b.get("md5") or "").lower()
    md5_equal = bool(md5_a and md5_b and md5_a == md5_b)
    ta = set(prof_a.get("trusted_isrcs") or [])
    tb = set(prof_b.get("trusted_isrcs") or [])
    aa = set(prof_a.get("ambiguous_isrcs") or [])
    ab = set(prof_b.get("ambiguous_isrcs") or [])
    shared_trusted = sorted(ta & tb)
    shared_ambiguous = sorted((aa | ab) & (ta | tb | aa | ab))
    different_trusted = bool(ta and tb and not (ta & tb))
    isrc_conflict = bool(md5_equal and (
        (ta and tb and not (ta & tb)) or (aa or ab)
    ))
    ambiguous_involved = bool(shared_ambiguous or (shared_trusted and (
        prof_a.get("multiple_distinct_valid_isrcs") or prof_b.get("multiple_distinct_valid_isrcs")
        or aa or ab
    )))
    evidence: Dict[str, Any] = {
        "pair_key": list(key),
        "isrc_a": _profile_brief(prof_a),
        "isrc_b": _profile_brief(prof_b),
        "shared_trusted_isrcs": shared_trusted,
        "shared_ambiguous_isrcs": shared_ambiguous,
        "different_trusted_isrcs": different_trusted,
        "isrc_conflict_on_byte_identical_files": isrc_conflict,
        "isrc_both_trusted_disjoint": different_trusted,
        "isrc_missing_or_unknown_a": prof_a.get("isrc_availability") in (AVAIL_MISSING, AVAIL_UNKNOWN_NOT_CAPTURED, AVAIL_INVALID, AVAIL_MIXED_INVALID, AVAIL_WEAK_ONLY, AVAIL_BLOCKED_ONLY),
        "isrc_missing_or_unknown_b": prof_b.get("isrc_availability") in (AVAIL_MISSING, AVAIL_UNKNOWN_NOT_CAPTURED, AVAIL_INVALID, AVAIL_MIXED_INVALID, AVAIL_WEAK_ONLY, AVAIL_BLOCKED_ONLY),
        "missing_isrc_is_unknown_not_nonduplicate": bool(
            prof_a.get("isrc_availability") in (AVAIL_MISSING, AVAIL_UNKNOWN_NOT_CAPTURED, AVAIL_INVALID, AVAIL_MIXED_INVALID, AVAIL_WEAK_ONLY, AVAIL_BLOCKED_ONLY)
            or prof_b.get("isrc_availability") in (AVAIL_MISSING, AVAIL_UNKNOWN_NOT_CAPTURED, AVAIL_INVALID, AVAIL_MIXED_INVALID, AVAIL_WEAK_ONLY, AVAIL_BLOCKED_ONLY)
        ),
        "md5_equal": md5_equal,
    }

    def result(status: str, confidence: str, reason: str, evidence_class: str, *, hold_reasons: Optional[List[str]] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        base = {
            "file_a": _profile_brief(prof_a),
            "file_b": _profile_brief(prof_b),
            "status": status,
            "confidence": confidence,
            "reason": reason,
            "evidence_class": evidence_class,
            "evidence": {**evidence, **(extra or {})},
            "hold_reasons": list(hold_reasons or []),
            "review_required": bool(hold_reasons),
            "auto_action": AUTO_ACTION_NONE,
            "auto_delete_permitted": False,
        }
        return base

    if fid_a and fid_a == fid_b:
        return result(ST_SAME_ID, "HIGH", "same_exact_drive_id", "same_id", extra={"file_id": fid_a})

    # 1. Exact verified byte hash is the strongest file-level class.
    if md5_equal:
        holds: List[str] = []
        if isrc_conflict:
            holds.append("conflicting_or_ambiguous_isrc_on_byte_identical_files_hold_review")
        return result(
            ST_EXACT_MD5_BYTE, "HIGH", "exact_md5_byte_identity",
            "confirmed_byte_duplicate", hold_reasons=holds,
            extra={"md5": md5_a, "identical_file": True, "recording_duplicate_only": False},
        )

    # 2. Trusted ISRC with ambiguous multiple codes -> hold.
    if shared_trusted or shared_ambiguous:
        if ambiguous_involved:
            return result(
                ST_HOLD_ISRC_AMBIGUOUS, "LOW_UNVERIFIED",
                "shared_isrc_with_ambiguous_multiple_or_invalid_assignment",
                "hold_for_review",
                hold_reasons=["ambiguous_multiple_isrc_assignment_requires_review"],
            )
        if shared_trusted:
            artist_conflict = _artists_contradict(prof_a, prof_b)
            version_conflict = _version_conflict(prof_a, prof_b)
            dur_conflict, dur_detail = _duration_conflict(prof_a, prof_b)
            if artist_conflict or version_conflict or dur_conflict:
                holds = []
                if artist_conflict:
                    holds.append("trusted_isrc_match_artist_conflict")
                if version_conflict:
                    holds.append("trusted_isrc_match_version_or_edit_conflict")
                if dur_conflict:
                    holds.append("trusted_isrc_match_material_duration_divergence")
                return result(
                    ST_HOLD_ISRC_AMBIGUOUS if (artist_conflict and version_conflict) else (
                        ST_HOLD_ISRC_VERSION if version_conflict else (
                            ST_HOLD_ISRC_ARTIST if artist_conflict else ST_HOLD_ISRC_DURATION
                        )
                    ),
                    "LOW_UNVERIFIED",
                    "trusted_isrc_matched_but_contradictory_identity_or_version_requires_hold",
                    "hold_for_review", hold_reasons=holds,
                    extra={"duration_check": dur_detail, "artist_conflict": artist_conflict, "version_conflict": version_conflict},
                )
            return result(
                ST_TRUSTED_ISRC_DUPLICATE, "HIGH",
                "trusted_isrc_match_with_compatible_identity_and_version",
                "strong_recording_duplicate_candidate",
                extra={
                    "identical_file": False,
                    "recording_duplicate_only": True,
                    "duration_check": dur_detail,
                    "keep_policy": "no_automatic_survivor_selection",
                },
            )

    # 3. Verified recording ID (independent of title similarity) -> strong candidate.
    rid_a, rid_b = str(prof_a.get("recording_id") or ""), str(prof_b.get("recording_id") or "")
    if rid_a and rid_a == rid_b:
        artist_conflict = _artists_contradict(prof_a, prof_b)
        version_conflict = _version_conflict(prof_a, prof_b)
        dur_conflict, dur_detail = _duration_conflict(prof_a, prof_b)
        if artist_conflict or version_conflict or dur_conflict:
            holds = []
            if artist_conflict:
                holds.append("recording_id_match_artist_conflict")
            if version_conflict:
                holds.append("recording_id_match_version_conflict")
            if dur_conflict:
                holds.append("recording_id_match_duration_conflict")
            status = ST_HOLD_RECORDING_VERSION if version_conflict else (
                ST_HOLD_RECORDING_ARTIST if artist_conflict else ST_HOLD_ISRC_DURATION
            )
            return result(status, "LOW_UNVERIFIED", "recording_id_matched_but_conflicting_identity_requires_hold",
                          "hold_for_review", hold_reasons=holds, extra={"duration_check": dur_detail})
        return result(
            ST_RECORDING_ID_CANDIDATE, "HIGH",
            "same_verified_recording_id_compatible_identity",
            "strong_recording_id_candidate",
            extra={"recording_id": rid_a, "duration_check": dur_detail, "identical_file": False,
                   "recording_duplicate_only": True, "keep_policy": "no_automatic_survivor_selection"},
        )

    # 4. Metadata-only fallback: call the existing classifier with identity shortcuts removed
    # so raw/valid ISRC equality or MD5 is never auto-promoted here.
    meta_a = {
        "file_id": fid_a, "file_name": prof_a.get("file_name") or "", "md5": "",
        "size": prof_a.get("size") or 0, "artist": prof_a.get("artist") or "",
        "title": prof_a.get("title") or "", "version": prof_a.get("version") or "",
        "recording_id": "", "isrc": "",
    }
    meta_b = {
        "file_id": fid_b, "file_name": prof_b.get("file_name") or "", "md5": "",
        "size": prof_b.get("size") or 0, "artist": prof_b.get("artist") or "",
        "title": prof_b.get("title") or "", "version": prof_b.get("version") or "",
        "recording_id": "", "isrc": "",
    }
    meta = classify_metadata_pair(meta_a, meta_b)
    mstatus = meta["status"]
    reason = meta["reason"]
    mapping = {
        ST_DIFF_ARTIST: ("NO_DUPLICATE_EVIDENCE_DIFFERENT_ARTIST", "metadata_only_no_observed_duplicate_evidence", "metadata_only_no_duplicate_evidence"),
        ST_HOLD_VERSION: (ST_HOLD_VERSION_ISRC, "metadata_only_version_review_unverified", "metadata_only_candidate_hold"),
        ST_HOLD_IDENTITY: (ST_HOLD_IDENTITY_ISRC, "metadata_only_identity_review_unverified", "metadata_only_candidate_hold"),
        ST_HOLD_AMBIGUOUS: (ST_HOLD_AMBIGUOUS_ISRC_FILENAME, "metadata_only_ambiguous_filename_candidate", "metadata_only_candidate_hold"),
        ST_NO_MATCH: ("NO_MATCH_OBSERVED", "no_observed_duplicate_evidence", "no_duplicate_evidence_observed"),
    }
    status, base_reason, ev_class = mapping.get(mstatus, ("NO_MATCH_OBSERVED", str(reason), "no_duplicate_evidence_observed"))
    holds = []
    if status.startswith("HOLD_"):
        holds = [str(reason)]
    extra = {
        "metadata_classifier_status": mstatus,
        "metadata_classifier_reason": reason,
        "different_isrc_not_conclusive_nonduplicate": different_trusted,
        "missing_isrc_is_unknown_not_nonduplicate": bool(
            evidence["isrc_missing_or_unknown_a"] or evidence["isrc_missing_or_unknown_b"]
        ),
    }
    return result(status, meta.get("confidence") or "LOW_UNVERIFIED", base_reason, ev_class,
                  hold_reasons=holds, extra=extra)


def historical_pair_reconciliation(
    historical_links: Sequence[Mapping[str, Any]],
    profiles_by_id: Mapping[str, Mapping[str, Any]],
    *,
    prior_pairs: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Reconcile existing historical duplicate links and prior candidate pairs without double counting."""
    directional = list(historical_links)
    hist_keys: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for link in directional:
        a = str(link.get("file_id") or "")
        b = str(link.get("duplicate_file_id") or "")
        if not a or not b:
            continue
        k = pair_key(a, b)
        entry = hist_keys.setdefault(k, {"pair_key": list(k), "directional_rows": 0, "kinds": set()})
        entry["directional_rows"] += 1
        entry["kinds"].add(str(link.get("kind") or "exact_md5"))
    hist_pairs = []
    for k in sorted(hist_keys):
        entry = hist_keys[k]
        pa, pb = profiles_by_id.get(k[0]), profiles_by_id.get(k[1])
        cls = classify_isrc_pair(pa, pb) if pa and pb else None
        hist_pairs.append({
            "pair_key": list(k),
            "directional_row_count": entry["directional_rows"],
            "kinds": sorted(entry["kinds"]),
            "new_classification": cls["status"] if cls else "MISSING_PROFILE",
            "isrc_shared_trusted": cls["evidence"]["shared_trusted_isrcs"] if cls else [],
            "isrc_shared_ambiguous": cls["evidence"]["shared_ambiguous_isrcs"] if cls else [],
            "md5_equal": bool(cls and cls["evidence"]["md5_equal"]),
            "review_required": bool(cls and cls["review_required"]),
            "preserved_historical_pair": k in hist_keys,
        })
    # Unique historical groups: connected components over historical links.
    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for a, b in hist_keys:
        union(a, b)
    comps: Dict[str, Set[str]] = {}
    for fid in list(parent):
        comps.setdefault(find(fid), set()).add(fid)
    historical_groups = [sorted(v) for v in comps.values()]
    # Prior pairs deduplicated to unordered keys and compared.
    prior_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for p in prior_pairs:
        a = str((p.get("file_a") or {}).get("file_id") or p.get("file_a_id") or "")
        b = str((p.get("file_b") or {}).get("file_id") or p.get("file_b_id") or "")
        if not a or not b:
            continue
        k = pair_key(a, b)
        prior_entry = prior_by_key.setdefault(k, {"pair_key": list(k), "prior_statuses": [], "reconciled": None})
        st = str(p.get("status") or "")
        if st and st not in prior_entry["prior_statuses"]:
            prior_entry["prior_statuses"].append(st)
        if pa := profiles_by_id.get(k[0], None):
            pb = profiles_by_id.get(k[1], None)
            if pb:
                cls = classify_isrc_pair(pa, pb)
                prior_entry["reconciled"] = {
                    "new_status": cls["status"],
                    "reason": cls["reason"],
                    "evidence_class": cls["evidence_class"],
                    "isrc_a_availability": pa.get("isrc_availability"),
                    "isrc_b_availability": pb.get("isrc_availability"),
                    "isrc_shared_trusted": cls["evidence"]["shared_trusted_isrcs"],
                    "md5_equal": cls["evidence"]["md5_equal"],
                    "hold_reasons": cls["hold_reasons"],
                }
    prior_list = [prior_by_key[k] for k in sorted(prior_by_key)]
    prior_status_counts: Dict[str, int] = {}
    new_status_counts: Dict[str, int] = {}
    for p in prior_list:
        for st in p["prior_statuses"]:
            prior_status_counts[st] = prior_status_counts.get(st, 0) + 1
        if p["reconciled"]:
            st = p["reconciled"]["new_status"]
            new_status_counts[st] = new_status_counts.get(st, 0) + 1
    hist_key_set = set(hist_keys)
    prior_key_set = set(prior_by_key)
    return {
        "historical_directional_rows": len(directional),
        "historical_unique_pairs": len(hist_keys),
        "historical_groups": len(historical_groups),
        "historical_group_file_ids": sorted([sorted(g) for g in historical_groups]),
        "historical_pair_details": hist_pairs,
        "historical_pairs_status_counts": _count(hist_pairs, "new_classification"),
        "historical_pairs_shared_trusted_isrc": sum(1 for p in hist_pairs if p["isrc_shared_trusted"]),
        "historical_pairs_not_shared_trusted_isrc": sum(1 for p in hist_pairs if not p["isrc_shared_trusted"]),
        "prior_candidate_pair_count": len(prior_by_key),
        "prior_pair_original_status_counts": prior_status_counts,
        "prior_pair_reconciled_status_counts": new_status_counts,
        "prior_pair_details": prior_list,
        "prior_pairs_also_historical": len(prior_key_set & hist_key_set),
        "prior_pairs_dropped": 0,
        "new_pairs_not_historical_or_prior": None,  # caller fills from discovered pair list
    }


def _count(rows: Sequence[Mapping[str, Any]], key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        v = str(r.get(key))
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


def coverage_counts(profiles: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    availability: Dict[str, int] = {}
    invalid = 0
    ambiguous = 0
    trusted_embedded = 0
    trusted_catalogue = 0
    missing = 0
    not_captured = 0
    weak_only = 0
    blocked_only = 0
    for p in profiles:
        av = str(p.get("isrc_availability") or "")
        availability[av] = availability.get(av, 0) + 1
        if p.get("invalid_raw_values"):
            invalid += 1
        if p.get("ambiguous_isrcs") or p.get("multiple_distinct_valid_isrcs"):
            ambiguous += 1
        if p.get("trusted_isrcs"):
            if any(ev.get("source_kind") == SOURCE_EMBEDDED for ev in p.get("trusted_evidence") or []):
                trusted_embedded += 1
            if any(ev.get("source_kind") == SOURCE_TRUSTED_CATALOGUE for ev in p.get("trusted_evidence") or []):
                trusted_catalogue += 1
        if av == AVAIL_MISSING:
            missing += 1
        if av == AVAIL_UNKNOWN_NOT_CAPTURED:
            not_captured += 1
        if av == AVAIL_WEAK_ONLY:
            weak_only += 1
        if av == AVAIL_BLOCKED_ONLY:
            blocked_only += 1
    return {
        "files_total": len(profiles),
        "availability_counts": dict(sorted(availability.items())),
        "files_with_trusted_isrc": sum(1 for p in profiles if p.get("trusted_isrcs")),
        "files_with_trusted_embedded_isrc": trusted_embedded,
        "files_with_trusted_catalogue_isrc": trusted_catalogue,
        "files_missing_isrc": missing,
        "files_isrc_not_captured_unknown": not_captured,
        "files_with_invalid_isrc_raw": invalid,
        "files_with_ambiguous_multiple_valid_isrc": ambiguous,
        "files_with_weak_unverified_isrc_only": weak_only,
        "files_with_blocked_provider_isrc_only": blocked_only,
    }
