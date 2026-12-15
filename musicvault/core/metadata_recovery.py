"""Exact-ID operational metadata recovery for BPM/key (v2.2.10).

This is a narrow owner-pilot workflow on top of the existing pieces:

* exact Drive-ID selection (never a general batch),
* direct, explicitly cleared catalog providers (currently GetSongBPM only),
* the existing recording verifier and resolver,
* transactional candidate persistence into an isolated snapshot only,
* the existing read-only Sheet field planner for baseline/post comparison.

It never writes a Sheet or Drive, never calls Serper, never reads/writes the Serper budget ledger,
and never runs a provider during a dry-run.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import shlex
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..config import Config
from ..db import Database
from ..models import Candidate, Track
from ..providers.base import ProviderCallOutcome, ProviderStatus
from ..providers.getsongbpm import ATTRIBUTION, GetSongBPMProvider
from .authority_contract import track_authority
from .coverage import _disabled_families
from .field_contract import values_agree
from .licensing import PROVIDER_LICENSING_REGISTRY, resolve_cleared_families
from .matcher import (
    extract_version_tokens,
    normalize_key_to_camelot,
    parse_artists,
    verify_recording_candidate,
)
from .rules import (
    RECORDING_IDENTITY_ACCEPTED,
    candidate_field_values,
    candidate_identity_rejected,
    cluster_bpm_candidates,
)

RECOVERY_VERSION = "v2.2.10_operational_metadata_recovery"
DEFAULT_SELECTION_SHA256 = "46204def1de0d12f09e2596149efd1b658221f14910eaa49a4a3f3753553a1a6"
BENCHMARK_IDS = frozenset(
    {
        "1KqNjpI4iSZOYIZu603LA_tKE8YYBHIZR",
        "1bCLw-DANUdn02HsUpgF4rjv00piZqdw9",
        "1ZdBM00sQZrtAam5RY8oGtaD12CR5GyRg",
    }
)
SUPPORTED_PROVIDERS = ("getsongbpm",)
ALLOWED_FIELDS = ("bpm", "key")
MAX_INITIAL_REQUESTS = 25
MAX_REFINEMENT_REQUESTS = 25
GETSONGBPM_SITE = "https://getsongbpm.com"
GETSONGBPM_API_DOCS = "https://getsongbpm.com/api"
GETSONGBPM_ABOUT = "https://getsongbpm.com/about"
# The prior owner snapshot and its config directory are read-only inputs; live recovery must
# persist only into a fresh isolated snapshot copy, never into this known prior snapshot.
PRIOR_OWNER_SNAPSHOT_DIR = Path("/root/mv_serper_pilot_readiness/pilot_config")

_PROVIDER_BLOCK_REASON = {
    "not_configured": "provider_not_configured",
    "auth_error": "provider_auth_error",
    "rate_limited": "provider_rate_limited",
    "cooldown_deferred": "provider_cooldown",
    "quota_exceeded": "provider_quota_exceeded",
    "budget_exhausted": "request_cap_reached",
    "unsupported_endpoint": "provider_unsupported_endpoint",
    "request_error": "provider_request_error",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _sanitize(value: Any, config: Optional[Config] = None) -> Any:
    """Recursively redact configured credentials and common secret shapes."""
    if isinstance(value, Mapping):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name.lower() in {"api_key", "authorization", "token", "password", "secret"}:
                out[name] = "<REDACTED>"
                continue
            out[name] = _sanitize(item, config)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_sanitize(item, config) for item in value]
    if isinstance(value, str):
        return config.redact(value) if config is not None else value
    return value


def _resolve_role(value: Any) -> str:
    from .library_scope import normalise_membership_role

    return normalise_membership_role(value)


def parse_fields(raw: Any) -> Tuple[str, ...]:
    tokens = [part.strip().lower() for part in re.split(r"[,\-\s]+", str(raw or "")) if part.strip()]
    if not tokens:
        raise ValueError("fields must select at least one of bpm,key")
    invalid = [token for token in tokens if token not in ALLOWED_FIELDS]
    if invalid:
        raise ValueError(
            f"Unsupported recovery field(s): {', '.join(invalid)}. Only bpm and key are supported."
        )
    return tuple(field for field in ALLOWED_FIELDS if field in tokens)


def _read_ids_file(path: Path) -> List[str]:
    if not path.exists():
        raise FileNotFoundError(f"IDs file not found: {path}")
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def verify_selection(
    *,
    ids_file: Optional[Path | str] = None,
    file_ids: Optional[Sequence[str]] = None,
    selection_json: Optional[Path | str] = None,
    expected_selection_sha256: str = DEFAULT_SELECTION_SHA256,
    expected_count: int = 25,
    enforce_pilot_shape: Optional[bool] = None,
) -> Dict[str, Any]:
    """Verify the owner's exact ID selection and fail closed on any discrepancy."""
    ids_path = Path(ids_file).expanduser() if ids_file else None
    selection_path = Path(selection_json).expanduser() if selection_json else None
    if ids_path is None and not file_ids:
        raise ValueError("Provide --ids-file or exact --file-id values")
    if ids_path is not None:
        id_list = _read_ids_file(ids_path)
        if file_ids:
            supplied = [str(fid).strip() for fid in file_ids if str(fid).strip()]
            if supplied != id_list:
                raise ValueError("--file-id values do not match the exact order/content of --ids-file")
    else:
        id_list = [str(fid).strip() for fid in (file_ids or []) if str(fid).strip()]

    selection_entries: List[Dict[str, Any]] = []
    selection_sha_actual = ""
    selection_payload: Any = None
    if selection_path is not None:
        if not selection_path.exists():
            raise FileNotFoundError(f"Selection JSON not found: {selection_path}")
        raw = selection_path.read_bytes()
        selection_sha_actual = _sha256_bytes(raw)
        expected = str(expected_selection_sha256 or "").strip().lower()
        if not expected:
            raise ValueError("Expected selection JSON SHA256 is required when --selection-json is used")
        if selection_sha_actual != expected:
            raise ValueError(
                "Selection JSON SHA256 mismatch: "
                f"expected {expected}, actual {selection_sha_actual}"
            )
        selection_payload = json.loads(raw.decode("utf-8"))
        if isinstance(selection_payload, list):
            raw_entries = selection_payload
        elif isinstance(selection_payload, Mapping):
            raw_entries = selection_payload.get("selection")
        else:
            raw_entries = None
        if not isinstance(raw_entries, list) or not raw_entries:
            raise ValueError("Selection JSON must contain a non-empty 'selection' list")
        for index, item in enumerate(raw_entries):
            if not isinstance(item, Mapping):
                raise ValueError(f"Selection JSON entry {index} is not an object")
            fid = str(item.get("file_id") or "").strip()
            if not fid:
                raise ValueError(f"Selection JSON entry {index} has an empty file_id")
            role = _resolve_role(item.get("role"))
            if role not in ("source", "vault"):
                raise ValueError(
                    f"Selection JSON entry {fid} has invalid role {item.get('role')!r}"
                )
            requested = item.get("requested_fields")
            if not isinstance(requested, list):
                raise ValueError(f"Selection JSON entry {fid} has no requested_fields list")
            clean_requested = []
            for field in requested:
                token = str(field or "").strip().lower()
                if token not in ALLOWED_FIELDS:
                    raise ValueError(
                        f"Selection JSON entry {fid} requests unsupported field {field!r}"
                    )
                if token not in clean_requested:
                    clean_requested.append(token)
            selection_entries.append(
                {
                    **dict(item),
                    "file_id": fid,
                    "role": role,
                    "requested_fields": [
                        field for field in ALLOWED_FIELDS if field in clean_requested
                    ],
                }
            )
        selection_ids = [entry["file_id"] for entry in selection_entries]
        if len(set(selection_ids)) != len(selection_ids):
            raise ValueError("Selection JSON contains duplicate file_id values")
        if id_list and id_list != selection_ids:
            raise ValueError("ID list does not exactly match the selection JSON file_id order/content")
        ids = selection_ids
    else:
        ids = id_list

    if len(ids) != len(set(ids)):
        duplicates = sorted(fid for fid, count in Counter(ids).items() if count > 1)
        raise ValueError(f"ID list contains duplicate file_id values: {', '.join(duplicates[:5])}")
    if len(ids) != int(expected_count):
        raise ValueError(
            f"Expected exactly {int(expected_count)} unique IDs, got {len(ids)}"
        )
    benchmark_hits = sorted(set(ids) & BENCHMARK_IDS)
    if benchmark_hits:
        raise ValueError(
            "Selection includes excluded benchmark ID(s): " + ", ".join(benchmark_hits)
        )

    roles = Counter(entry["role"] for entry in selection_entries) if selection_entries else Counter()
    req_counts: Counter = Counter()
    total_fields = 0
    if selection_entries:
        for entry in selection_entries:
            for field in entry["requested_fields"]:
                req_counts[field] += 1
                total_fields += 1

    enforce_shape = (
        bool(enforce_pilot_shape)
        if enforce_pilot_shape is not None
        else bool(selection_entries and selection_sha_actual == DEFAULT_SELECTION_SHA256)
    )
    if enforce_shape:
        if not selection_entries:
            raise ValueError("Pilot shape cannot be verified without the selection JSON")
        if len(ids) != 25:
            raise ValueError(f"Pilot selection must contain exactly 25 IDs, got {len(ids)}")
        if roles.get("source") != 13 or roles.get("vault") != 12 or sum(roles.values()) != 25:
            raise ValueError(
                "Pilot selection role split mismatch: "
                f"expected 13 source/12 vault, got {dict(roles)}"
            )
        if total_fields != 43 or req_counts.get("bpm") != 18 or req_counts.get("key") != 25:
            raise ValueError(
                "Pilot requested-field split mismatch: expected 18 bpm + 25 key = 43, "
                f"got {req_counts.get('bpm', 0)} bpm + {req_counts.get('key', 0)} key = {total_fields}"
            )

    return {
        "ids": ids,
        "ids_file": str(ids_path) if ids_path else "",
        "selection_json": str(selection_path) if selection_path else "",
        "selection_sha256_expected": str(expected_selection_sha256 or "").lower(),
        "selection_sha256_actual": selection_sha_actual,
        "expected_count": int(expected_count),
        "entries": {entry["file_id"]: entry for entry in selection_entries},
        "roles": dict(roles),
        "requested_fields_total": int(total_fields),
        "requested_fields_by_field": dict(req_counts),
        "pilot_shape_enforced": enforce_shape,
    }


def _track_meta(track: Track) -> Dict[str, str]:
    meta = track.metadata
    return {
        "artist": str(meta.artist or "").strip(),
        "title": str(meta.title or "").strip(),
        "version": str(meta.version or track.hydration_version or "").strip(),
        "role": "",
        "identity_confidence": str(meta.identity_confidence or "verified_embedded"),
        "identity_origin": str(meta.identity_origin or ""),
    }


def _validate_db_selection(
    db: Database,
    selection: Mapping[str, Any],
    tracks: Optional[Dict[str, Track]] = None,
) -> Tuple[Dict[str, Track], Dict[str, Dict[str, Any]]]:
    from .library_authority import load_membership_contracts

    ids = list(selection["ids"])
    missing: List[str] = []
    loaded: Dict[str, Track] = {}
    for fid in ids:
        track = tracks.get(fid) if tracks else db.get_track(fid)
        if track is None:
            missing.append(fid)
            continue
        loaded[fid] = track
    if missing:
        raise ValueError(
            "Selected exact ID(s) are missing from the database: " + ", ".join(missing[:10])
        )

    memberships = load_membership_contracts(db, ids)
    mismatches: List[str] = []
    actual_roles: Counter = Counter()
    for fid in ids:
        membership = memberships.get(fid) or {}
        role = str(membership.get("role") or "")
        if role not in ("source", "vault"):
            mismatches.append(f"{fid}: role={role or 'unknown'}")
            continue
        actual_roles[role] += 1
        entry = (selection.get("entries") or {}).get(fid)
        if entry and entry.get("role") and entry["role"] != role:
            mismatches.append(f"{fid}: selection role {entry['role']} != database role {role}")
    if mismatches:
        raise ValueError(
            "Selected ID role verification failed: " + "; ".join(mismatches[:10])
        )
    if selection.get("pilot_shape_enforced"):
        if actual_roles.get("source") != 13 or actual_roles.get("vault") != 12:
            raise ValueError(
                "Pilot database role split mismatch: expected 13 source/12 vault, "
                f"got {dict(actual_roles)}"
            )
    return loaded, memberships


def _field_record(record_fields: Mapping[str, Any], name: str) -> Dict[str, Any]:
    raw = dict(record_fields.get(name) or {})
    manual_lock = dict(raw.get("manual_lock") or {}) if raw.get("manual_lock") else {}
    lock_value = str(manual_lock.get("value") or "").strip()
    resolved = str(raw.get("resolved_value") or "").strip()
    confidence = str(raw.get("confidence") or "").strip().upper()
    provenance = list(raw.get("provenance") or [])
    if lock_value:
        # A persisted manual lock is authoritative even if a legacy query omitted it from resolved.
        if not resolved:
            resolved = lock_value
        if not confidence:
            confidence = "HIGH"
        if not provenance:
            provenance = ["manual"]
    usable = bool(resolved) and confidence in ("HIGH", "MEDIUM")
    return {
        "resolved": bool(resolved),
        "usable": usable,
        "value": resolved,
        "confidence": confidence,
        "provenance": provenance,
        "manual_lock": manual_lock,
        "conflicts": list(raw.get("conflicts") or []),
        "provider_allowed": bool(raw.get("provider_allowed", True)),
        "provider_block_reason": str(raw.get("provider_block_reason") or ""),
        "durable": raw.get("durable"),
        "sheet_value": str(raw.get("sheet_value") or ""),
        "excluded_candidates": list(raw.get("excluded_candidates") or []),
    }


def _sheet_plan_input(authority_tracks: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for record in authority_tracks:
        fields = record.get("fields") or {}
        rows.append(
            {
                "file_id": record.get("file_id"),
                "name": record.get("name"),
                "authority_read_ok": record.get("authority_read_ok", True),
                "fields": {
                    name: {
                        "sheet_value": (fields.get(name) or {}).get("sheet_value"),
                        "resolved_value": (fields.get(name) or {}).get("resolved_value"),
                        "confidence": (fields.get(name) or {}).get("confidence"),
                        "provenance": (fields.get(name) or {}).get("provenance"),
                        "manual_lock": (fields.get(name) or {}).get("manual_lock"),
                        "conflicts": (fields.get(name) or {}).get("conflicts"),
                        "previously_resolved": (fields.get(name) or {}).get("durable_value"),
                    }
                    for name in ("bpm", "key", "genre", "subgenre")
                },
            }
        )
    return rows


def _build_isolated_snapshot(
    db: Database,
    config: Config,
    ids: Sequence[str],
    requested_fields: Sequence[str],
) -> Dict[str, Any]:
    """Run the existing read-only authority + Sheet planner over exactly the selected IDs."""
    from .completion import build_completion_report
    from .library_authority import load_authority_records
    from .sheet_field_plan import build_sheet_plan
    from .validation import plan_validation

    # Always use an enforced SQLite read-only handle so read-only planning cannot write artist
    # rules, caches or anything else even when the caller supplied a writable snapshot handle.
    snapshot_db = (
        db
        if getattr(db, "read_only", False)
        else Database(Path(db.db_path), initialize=False, read_only=True)
    )
    plan = plan_validation(snapshot_db, config, scope="library", file_ids=list(ids), sample_limit=0)
    completion = build_completion_report(
        snapshot_db,
        config,
        scope="library",
        validation_plan=plan,
        include_records=True,
    )
    authority = load_authority_records(
        snapshot_db,
        config,
        scope="library",
        completion_report=completion,
    )
    sheet_plan = build_sheet_plan(_sheet_plan_input(authority.get("tracks") or []))
    proposals = {
        (str(item.get("file_id") or ""), str(item.get("field") or "")): item
        for item in (sheet_plan.get("proposals") or [])
        if str(item.get("field") or "") in requested_fields
    }
    baseline_writes = {
        key for key, item in proposals.items() if str(item.get("outcome") or "") == "write"
    }
    tracks: Dict[str, Dict[str, Any]] = {}
    for record in authority.get("tracks") or []:
        fid = str(record.get("file_id") or "")
        fields = record.get("fields") or {}
        allowed = record.get("provider_allowed") or {}
        blocks = record.get("provider_block_reason") or {}
        field_map: Dict[str, Any] = {}
        for name in ("bpm", "key", "genre", "subgenre"):
            fi = _field_record(fields, name)
            fi["provider_allowed"] = bool(allowed.get(name, True))
            fi["provider_block_reason"] = str(blocks.get(name) or fi.get("provider_block_reason") or "")
            field_map[name] = fi
        tracks[fid] = {
            "file_id": fid,
            "fields": field_map,
            "membership": record.get("membership") or {},
            "parent_routing_eligible": bool(
                completion.get("tracks")
                and next(
                    (
                        row.get("parent_route_eligible")
                        for row in completion.get("tracks") or []
                        if str(row.get("file_id") or "") == fid
                    ),
                    False,
                )
            ),
            "parent_route_reason": next(
                (
                    row.get("parent_route_reason")
                    for row in completion.get("tracks") or []
                    if str(row.get("file_id") or "") == fid
                ),
                "",
            ),
            "placement": record.get("placement"),
            "tempo_diagnostic": record.get("tempo_diagnostic") or {},
        }
    routing_summary = dict(completion.get("routing") or {})
    return {
        "tracks": tracks,
        "authority_tracks": list(authority.get("tracks") or []),
        "sheet_plan": sheet_plan,
        "sheet_proposals": proposals,
        "sheet_writes": baseline_writes,
        "sheet_plan_sha256": str(sheet_plan.get("plan_sha256") or ""),
        "sheet_plan_counts": dict(sheet_plan.get("counts") or {}),
        "parent_routing_eligible": int(routing_summary.get("parent_routing_eligible") or 0),
        "parent_routing_held": int(routing_summary.get("parent_routing_held") or 0),
        "parent_route_reasons": dict(routing_summary.get("parent_route_reasons") or {}),
        "completion_routing": routing_summary,
        "validation_plan": plan,
    }


def _provider_terms(config: Config) -> Dict[str, Any]:
    cleared, audit = resolve_cleared_families(config)
    disabled = set(_disabled_families(config))
    family = "getsongbpm"
    licence = dict(PROVIDER_LICENSING_REGISTRY.get(family) or {})
    terms_cleared = family in cleared and family not in disabled
    block_reason = ""
    if family in disabled:
        block_reason = "provider_disabled_by_policy"
    elif family not in cleared:
        block_reason = "provider_terms_not_cleared"
    return {
        "provider": "GetSongBPM",
        "source_family": family,
        "credential_configured": bool(str(config.getsongbpm_api_key or "").strip()),
        "terms_cleared": bool(terms_cleared),
        "disabled_by_policy": family in disabled,
        "block_reason": block_reason,
        "license": str(licence.get("license") or "CC BY 4.0"),
        "license_status": str(licence.get("status") or ""),
        "permitted_fields": list(licence.get("permitted_sheet_fields") or ("bpm", "key")),
        "attribution": ATTRIBUTION,
        "backlink": GETSONGBPM_SITE,
        "api_docs": GETSONGBPM_API_DOCS,
        "about": GETSONGBPM_ABOUT,
        "audit": audit.get(family) or {},
    }


def _serper_status(config: Config) -> Dict[str, Any]:
    return {
        "enabled": bool(config.get_bool("SERPER_ENABLED", False)),
        "terms_cleared": bool(config.get_bool("SERPER_TERMS_CLEARED", False)),
        "calls": 0,
        "credits_spent": 0,
        "budget_ledger_read": False,
        "budget_ledger_written": False,
        "note": "Serper is not used by this command; the prior budget ledger is never read or reconciled.",
    }


def _query_plan_for_track(track: Track) -> Dict[str, str]:
    meta = track.metadata
    artist = str(meta.artist or "").strip()
    title = str(meta.title or "").strip()
    primary_artist = ""
    if artist:
        parsed = parse_artists(artist)
        primary_artist = parsed[0].strip() if parsed else artist
    base_title = title
    if base_title:
        no_brackets = re.sub(r"\s*[\(\[].*?[\)\]]", "", base_title).strip()
        if no_brackets:
            base_title = no_brackets
        if " - " in base_title:
            left, right = base_title.rsplit(" - ", 1)
            _, tokens, _ = extract_version_tokens(right)
            right_low = right.casefold()
            if tokens or re.search(
                r"\b(?:remix|edit|vip|bootleg|rework|flip|mix|version|dub)\b", right_low
            ):
                base_title = left.strip() or base_title
    initial = f"{artist} {title}".strip() if artist and title else ""
    refined = f"{primary_artist} {base_title}".strip() if primary_artist and base_title else ""
    if initial and refined and initial.casefold() == refined.casefold():
        refined = ""
    return {
        "initial_query": initial,
        "refinement_query": refined,
        "refinement_reason": (
            "" if not refined else "only_if_initial_lookup_has_no_verified_value_for_a_requested_field"
        ),
    }


def _attribution_ok(candidate: Candidate) -> bool:
    smeta = dict(candidate.source_metadata or {})
    attribution = str(smeta.get("attribution") or "")
    licence = str(smeta.get("licence") or "")
    persistence = str(smeta.get("persistence") or "")
    return bool(
        str(candidate.source_family or "") == "getsongbpm"
        and "CC BY 4.0" in licence
        and "https://getsongbpm.com" in attribution
        and persistence == "allowed_with_attribution"
    )


def _candidate_audit(candidate: Candidate, query_phase: str) -> Dict[str, Any]:
    smeta = dict(candidate.source_metadata or {})
    return {
        "provider": candidate.provider,
        "source_family": candidate.source_family or "",
        "title": candidate.title,
        "artists": list(candidate.artists or []),
        "duration": candidate.duration,
        "isrc": candidate.isrc or "",
        "bpm": candidate.bpm,
        "key": candidate.key or "",
        "raw_key": str(smeta.get("raw_key") or ""),
        "raw_open_key": str(smeta.get("raw_open_key") or ""),
        "raw_key_of": str(smeta.get("raw_key_of") or ""),
        "verification": candidate.verification or "",
        "match_confidence": candidate.match_confidence or "",
        "identity_accepted": not candidate_identity_rejected(candidate),
        "attribution_ok": _attribution_ok(candidate),
        "licence": str(smeta.get("licence") or ""),
        "attribution": str(smeta.get("attribution") or ""),
        "persistence_permission": str(smeta.get("persistence") or ""),
        "url": candidate.url or "",
        "source_link": candidate.url or GETSONGBPM_API_DOCS,
        "query_phase": query_phase,
    }


def _verify_candidate(track: Track, candidate: Candidate) -> Candidate:
    meta = track.metadata
    version = str(meta.version or track.hydration_version or "").strip()
    v_state = verify_recording_candidate(
        query_artist=str(meta.artist or "").strip(),
        query_title=str(meta.title or "").strip(),
        identity_confidence=str(meta.identity_confidence or "verified_embedded"),
        local_isrc=meta.isrc,
        local_duration=meta.duration,
        candidate_title=candidate.title,
        candidate_artists=list(candidate.artists or []),
        candidate_isrc=candidate.isrc,
        candidate_duration=candidate.duration,
    )
    candidate.verification = v_state
    candidate.content_version = version
    candidate.is_stale = False
    if candidate.key:
        # Normalise Camelot/Open Key/musical notation once; keep raw provider fields in metadata.
        normalized_key = normalize_key_to_camelot(candidate.key)
        candidate.key = normalized_key or None
    fam = "getsongbpm" if str(candidate.source_family or "").lower() == "getsongbpm" else candidate.source_family
    candidate.source_family = fam
    return candidate


def _field_values(
    candidates: Sequence[Candidate],
    field: str,
) -> List[Dict[str, Any]]:
    values: List[Dict[str, Any]] = []
    seen: set = set()
    for candidate in candidates:
        accepted = candidate_field_values([candidate], field)
        for value, family, verification in accepted:
            if field == "bpm":
                display = str(int(round(float(value))))
                raw_value = float(value)
            else:
                display = str(value)
                raw_value = str(value)
            key = (display, family, verification, candidate.url or "")
            if key in seen:
                continue
            seen.add(key)
            values.append(
                {
                    "value": display,
                    "raw_value": raw_value,
                    "source_family": family,
                    "verification": verification,
                    "url": candidate.url or "",
                    "source_link": candidate.url or GETSONGBPM_API_DOCS,
                    "title": candidate.title,
                    "artists": list(candidate.artists or []),
                }
            )
    return values


def _evaluate_track_fields(
    track: Track,
    candidates: Sequence[Candidate],
    requested_fields: Sequence[str],
    baseline_fields: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Resolve retrieved candidates through the existing matcher/tempo logic, per field."""
    meta = track.metadata
    version = str(meta.version or track.hydration_version or "").strip()
    query_meta = {
        "artist": str(meta.artist or ""),
        "title": str(meta.title or ""),
        "identity_confidence": str(meta.identity_confidence or "verified_embedded"),
        "identity_origin": str(meta.identity_origin or ""),
    }
    parent_genre = ""
    subgenre = ""
    if (baseline_fields.get("genre") or {}).get("usable"):
        parent_genre = str((baseline_fields.get("genre") or {}).get("value") or "")
    if (baseline_fields.get("subgenre") or {}).get("usable"):
        subgenre = str((baseline_fields.get("subgenre") or {}).get("value") or "")

    accepted_candidates = [
        c
        for c in candidates
        if (c.verification or "") in RECORDING_IDENTITY_ACCEPTED
        and not candidate_identity_rejected(c)
        and _attribution_ok(c)
        and (c.content_version or "") in ("", version)
    ]
    attribution_rejected = [
        c
        for c in candidates
        if (c.verification or "") in RECORDING_IDENTITY_ACCEPTED
        and not candidate_identity_rejected(c)
        and not _attribution_ok(c)
    ]
    rejected_identity = [
        c for c in candidates if (c.verification or "") not in RECORDING_IDENTITY_ACCEPTED
    ]

    results: Dict[str, Dict[str, Any]] = {}
    for field in requested_fields:
        values = _field_values(accepted_candidates, field)
        reasons: List[str] = []
        if not values:
            if attribution_rejected:
                reasons.append("attribution_or_licence_metadata_missing")
            if rejected_identity:
                statuses = sorted({str(c.verification or "unverified") for c in rejected_identity})
                if any("conflict" in s.casefold() for s in statuses):
                    reasons.append("identity_or_edition_conflict")
                if any("text only" in s.casefold() or "review" in s.casefold() for s in statuses):
                    reasons.append("not_recording_verified")
                if not reasons:
                    reasons.append("recording_identity_not_accepted")
            if not candidates:
                reasons.append("no_candidate_returned")
            if not reasons:
                if field == "key" and any(
                    str((c.source_metadata or {}).get("raw_key") or "").strip() for c in accepted_candidates
                ):
                    reasons.append("unrecognized_or_unsupported_key")
                else:
                    reasons.append(f"provider_returned_no_valid_{field}")
            results[field] = {
                "requested": True,
                "attempted": bool(candidates),
                "success": False,
                "values": [],
                "accepted_value": "",
                "accepted_verification": "",
                "conflict": False,
                "conflict_values": [],
                "reason": ";".join(dict.fromkeys(reasons)),
                "tempo_resolution": {},
            }
            continue

        distinct = sorted({str(item["value"]) for item in values})
        result: Dict[str, Any] = {
            "requested": True,
            "attempted": True,
            "success": True,
            "values": values,
            "accepted_value": "",
            "accepted_verification": "",
            "conflict": False,
            "conflict_values": [],
            "reason": "",
            "tempo_resolution": {},
        }
        if field == "bpm":
            cluster = cluster_bpm_candidates(
                accepted_candidates,
                meta,
                parent_genre=parent_genre,
                subgenre=subgenre,
                query_meta=query_meta,
            )
            resolution = {
                "status": cluster.get("status"),
                "display_int": cluster.get("display_int"),
                "octave_adjusted": bool(cluster.get("octave_adjusted")),
                "raw_measurements": list(cluster.get("raw_measurements") or []),
            }
            result["tempo_resolution"] = resolution
            if cluster.get("status") == "resolved" and cluster.get("display_int") is not None:
                result["accepted_value"] = str(int(cluster["display_int"]))
                ver = sorted(
                    {
                        str(item.get("verification") or "")
                        for item in resolution["raw_measurements"]
                        if str(item.get("verification") or "")
                    }
                )
                result["accepted_verification"] = ver[0] if len(ver) == 1 else "Duration supported"
                if len(distinct) > 1:
                    # Octave-adjusted two-cluster resolution is legitimate; keep it, otherwise conflict.
                    if not resolution["octave_adjusted"]:
                        result["conflict"] = True
                        result["conflict_values"] = distinct
                        result["accepted_value"] = ""
                        result["reason"] = "tempo_conflict"
            else:
                result["conflict"] = True
                result["conflict_values"] = distinct
                result["reason"] = "tempo_conflict"
        else:
            if len(distinct) == 1:
                result["accepted_value"] = distinct[0]
                ver = sorted({str(item.get("verification") or "") for item in values if item.get("verification")})
                result["accepted_verification"] = ver[0] if len(ver) == 1 else "Duration supported"
            else:
                result["conflict"] = True
                result["conflict_values"] = distinct
                result["reason"] = "key_conflict"
        results[field] = result
    return results


def _merge_candidates_by_identity(candidates: Sequence[Candidate]) -> List[Candidate]:
    out: List[Candidate] = []
    seen: set = set()
    for candidate in candidates:
        key = (
            str(candidate.provider or ""),
            str(candidate.source_family or ""),
            str(candidate.title or ""),
            tuple(str(a) for a in (candidate.artists or [])),
            str(candidate.url or ""),
            str(candidate.isrc or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(candidate)
    return out


def _outcome_payload(outcome: Any, request_delta: int, config: Config) -> Dict[str, Any]:
    status = getattr(outcome, "status", "")
    status_val = getattr(status, "value", str(status or ""))
    error = config.redact(str(getattr(outcome, "error", "") or ""))
    return {
        "status": str(status_val or "unknown"),
        "http_status": getattr(outcome, "http_status", None),
        "request_made": bool(getattr(outcome, "request_made", False)),
        "requests_delta": int(request_delta),
        "from_cache": bool(getattr(outcome, "from_cache", False)),
        "error": error,
        "error_kind": str(getattr(outcome, "error_kind", "") or ""),
        "retry_after_seconds": float(getattr(outcome, "retry_after_seconds", 0.0) or 0.0),
        "lookup_result": str(getattr(outcome, "lookup_result", "") or ""),
    }


def _provider_stop_reason(outcome: Any) -> str:
    status = getattr(outcome, "status", "")
    status_val = str(getattr(status, "value", status or ""))
    if status_val in _PROVIDER_BLOCK_REASON:
        return _PROVIDER_BLOCK_REASON[status_val]
    kind = str(getattr(outcome, "error_kind", "") or "").lower()
    if "auth" in kind:
        return "provider_auth_error"
    if "quota" in kind or "billing" in kind or "payment" in kind:
        return "provider_quota_exceeded"
    if "rate" in kind or "cooldown" in kind:
        return "provider_rate_limited"
    return ""


def _make_provider(
    config: Config,
    max_requests: int,
    provider_client: Any = None,
) -> Any:
    if provider_client is not None:
        return provider_client
    return GetSongBPMProvider(
        api_key=str(config.getsongbpm_api_key or "").strip() or None,
        contact=str(config.get("MUSICBRAINZ_CONTACT") or ""),
        max_requests=max(1, int(max_requests)),
        db=None,
        provider_terms_cleared=True,
        default_delay=1.25,
    )


def _provider_request_count(provider: Any) -> int:
    try:
        return int(getattr(provider, "request_count", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _apply_phase_cap(provider: Any, remaining: int) -> None:
    """Strictly cap provider-internal retries for the current phase."""
    if hasattr(provider, "max_requests"):
        try:
            provider.max_requests = max(1, _provider_request_count(provider) + max(0, int(remaining)))
        except Exception:
            pass


def _protected_rows(conn: sqlite3.Connection, ids: Sequence[str]) -> Dict[str, List[Tuple[Any, ...]]]:
    out: Dict[str, List[Tuple[Any, ...]]] = {}
    for table, columns in (
        ("manual_field_locks", "file_id, field_name, value, source, note, actor, created_utc, updated_utc"),
        ("field_decisions", "file_id, field_name, value, level, state, reason, updated_utc"),
    ):
        try:
            rows = conn.execute(
                f"SELECT {columns} FROM {table} WHERE file_id IN ({','.join('?' for _ in ids)}) "
                "ORDER BY file_id, field_name",
                tuple(ids),
            ).fetchall()
            out[table] = [tuple(row) for row in rows]
        except sqlite3.Error:
            out[table] = []
    return out


def _persist_candidates_transactional(
    db: Database,
    ids: Sequence[str],
    tracks: Mapping[str, Track],
    persist_map: Mapping[str, Sequence[Candidate]],
    *,
    run_id: str,
) -> Dict[str, Any]:
    """Persist candidates in one transaction after a verified pre-write backup."""
    backup_path = db.create_verified_backup("pre_operational_metadata_recovery")
    backup_sha = _sha256_file(backup_path)
    now_iso = _utc_now_iso()
    result: Dict[str, Any] = {
        "status": "not_started",
        "backup_path": str(backup_path),
        "backup_sha256": backup_sha,
        "transaction": "rolled_back",
        "integrity_before_ok": True,
        "integrity_after_ok": False,
        "protected_rows_unchanged": False,
        "files_written": 0,
        "candidates_submitted": sum(len(v) for v in persist_map.values()),
        "candidates_active_after": 0,
        "error": "",
    }
    ok_before, msg_before = db.verify_integrity()
    result["integrity_before_ok"] = bool(ok_before)
    if not ok_before:
        result["error"] = f"Database integrity check failed before persistence: {msg_before}"
        return result

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        before = _protected_rows(conn, ids)
        written_files = 0
        for fid, candidates in persist_map.items():
            if not candidates:
                continue
            track = tracks[fid]
            version = str(track.metadata.version or track.hydration_version or "").strip()
            db._merge_candidates_conn(conn, fid, version, list(candidates), now_iso)
            written_files += 1
        after = _protected_rows(conn, ids)
        if before != after:
            raise RuntimeError("manual locks or durable field decisions changed during persistence")
        active_after = 0
        for fid in persist_map:
            rows = db._select_candidate_rows_conn(conn, fid, include_stale=False)
            active_after += sum(
                1
                for row in rows
                if str(row["source_family"] or "") == "getsongbpm"
                and str(row["verification"] or "") in RECORDING_IDENTITY_ACCEPTED
            )
        integrity_conn = conn.execute("PRAGMA integrity_check").fetchall()
        integrity_msgs = [str(row[0]) for row in integrity_conn]
        if not (len(integrity_msgs) == 1 and integrity_msgs[0].lower() == "ok"):
            raise RuntimeError("database integrity check failed inside persistence transaction")
        conn.execute(
            "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
            (
                "OPERATIONAL_METADATA_RECOVERY_CANDIDATES_PERSISTED",
                None,
                json.dumps(
                    {
                        "run_id": run_id,
                        "provider": "GetSongBPM",
                        "source_family": "getsongbpm",
                        "files": written_files,
                        "candidates": result["candidates_submitted"],
                        "licence": "CC BY 4.0",
                        "attribution": ATTRIBUTION,
                        "backlink": GETSONGBPM_SITE,
                    },
                    sort_keys=True,
                ),
                now_iso,
            ),
        )
        conn.execute("COMMIT")
        result.update(
            status="committed",
            transaction="committed",
            integrity_after_ok=True,
            protected_rows_unchanged=True,
            files_written=written_files,
            candidates_active_after=active_after,
        )
    except Exception as exc:  # noqa: BLE001 - rollback and report the exact failure
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        result["status"] = "rolled_back"
        result["transaction"] = "rolled_back"
        result["error"] = str(exc)
    finally:
        if conn is not None:
            conn.close()
    return result


def run_metadata_recovery(
    config: Config,
    db: Database,
    *,
    ids_file: Optional[Path | str] = None,
    file_ids: Optional[Sequence[str]] = None,
    selection_json: Optional[Path | str] = None,
    expected_selection_sha256: str = DEFAULT_SELECTION_SHA256,
    expected_count: int = 25,
    enforce_pilot_shape: Optional[bool] = None,
    fields: str = "bpm-key",
    provider: str = "getsongbpm",
    dry_run: bool = True,
    allow_network: bool = False,
    max_initial: int = MAX_INITIAL_REQUESTS,
    max_refinements: int = MAX_REFINEMENT_REQUESTS,
    provider_client: Any = None,
) -> Dict[str, Any]:
    """Run exact-ID BPM/key recovery. Dry-run is the default and never constructs a network client."""
    fields_tuple = parse_fields(fields)
    provider_name = str(provider or "").strip().lower()
    if provider_name not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported provider {provider!r}; this pilot supports only GetSongBPM (getsongbpm)."
        )
    max_initial = int(max_initial)
    max_refinements = int(max_refinements)
    if max_initial < 0 or max_initial > MAX_INITIAL_REQUESTS:
        raise ValueError(f"max_initial must be between 0 and {MAX_INITIAL_REQUESTS}")
    if max_refinements < 0 or max_refinements > MAX_REFINEMENT_REQUESTS:
        raise ValueError(f"max_refinements must be between 0 and {MAX_REFINEMENT_REQUESTS}")
    effective_dry_run = bool(dry_run or not allow_network)

    selection = verify_selection(
        ids_file=ids_file,
        file_ids=file_ids,
        selection_json=selection_json,
        expected_selection_sha256=expected_selection_sha256,
        expected_count=expected_count,
        enforce_pilot_shape=enforce_pilot_shape,
    )
    ids = list(selection["ids"])
    tracks, memberships = _validate_db_selection(db, selection)

    run_id = f"operational_metadata_recovery_min{len(ids)}_{_utc_stamp()}"
    baseline_db_sha = _sha256_file(Path(db.db_path))
    integrity_ok, integrity_msg = db.verify_integrity()
    if not integrity_ok:
        raise ValueError(f"Database integrity check failed: {integrity_msg}")

    baseline = _build_isolated_snapshot(db, config, ids, fields_tuple)
    missing_from_plan = [fid for fid in ids if fid not in baseline["tracks"]]
    if missing_from_plan:
        raise ValueError(
            "Selected ID(s) were excluded by the exact-ID validation plan (outside configured roots, "
            "ambiguous or not included): " + ", ".join(missing_from_plan[:10])
        )
    terms = _provider_terms(config)
    serper = _serper_status(config)

    # Per-track requested fields come from the verified selection; without a selection JSON use the
    # exact missing fields from the baseline authority snapshot.
    requested_by_id: Dict[str, List[str]] = {}
    for fid in ids:
        entry = (selection.get("entries") or {}).get(fid)
        if entry and "requested_fields" in entry:
            requested_by_id[fid] = [
                field for field in fields_tuple if field in (entry.get("requested_fields") or [])
            ]
        else:
            requested_by_id[fid] = [
                field
                for field in fields_tuple
                if not (baseline["tracks"][fid]["fields"].get(field) or {}).get("usable")
            ]

    track_reports: Dict[str, Dict[str, Any]] = {}
    for fid in ids:
        track = tracks[fid]
        meta = _track_meta(track)
        meta["role"] = str((memberships.get(fid) or {}).get("role") or "")
        base_fields = baseline["tracks"][fid]["fields"]
        query_plan = _query_plan_for_track(track)
        prior_durable = {
            field: {
                "durable": base_fields.get(field, {}).get("durable"),
                "manual_lock": base_fields.get(field, {}).get("manual_lock"),
            }
            for field in fields_tuple
        }
        track_reports[fid] = {
            "file_id": fid,
            "artist": meta["artist"],
            "title": meta["title"],
            "version": meta["version"],
            "role": meta["role"],
            "edition": str(((selection.get("entries") or {}).get(fid) or {}).get("edition") or ""),
            "requested_fields": requested_by_id[fid],
            "initial_query": query_plan["initial_query"],
            "refinement_query": query_plan["refinement_query"],
            "refinement_reason": "",
            "baseline": {
                field: {
                    "value": base_fields.get(field, {}).get("value", ""),
                    "confidence": base_fields.get(field, {}).get("confidence", ""),
                    "usable": bool(base_fields.get(field, {}).get("usable")),
                    "provenance": list(base_fields.get(field, {}).get("provenance") or []),
                    "provider_block_reason": base_fields.get(field, {}).get("provider_block_reason", ""),
                    "sheet_value": base_fields.get(field, {}).get("sheet_value", ""),
                    "durable": prior_durable.get(field, {}).get("durable"),
                    "manual_lock": prior_durable.get(field, {}).get("manual_lock"),
                }
                for field in fields_tuple
            },
            "provider_queries": [],
            "candidate_evidence": [],
            "candidate_values": {},
            "field_results": {},
            "manual_review_required": False,
        }

    status = "dry_run_ok"
    stop_reason = ""
    stop_detail = ""
    initial_requests = 0
    refinement_requests = 0
    provider_calls_total = 0
    persistence: Dict[str, Any] = {
        "status": "skipped_dry_run" if effective_dry_run else "not_attempted",
        "transaction": "none",
        "backup_path": "",
        "backup_sha256": "",
        "files_written": 0,
        "candidates_submitted": 0,
        "candidates_active_after": 0,
        "protected_rows_unchanged": False,
        "integrity_after_ok": False,
        "error": "",
    }
    combined_candidates: Dict[str, List[Candidate]] = {fid: [] for fid in ids}
    field_eval: Dict[str, Dict[str, Dict[str, Any]]] = {fid: {} for fid in ids}
    queries_by_id: Dict[str, Dict[str, Any]] = {
        fid: {"initial": None, "refinement": None} for fid in ids
    }
    live_ready = bool(terms["terms_cleared"] and terms["credential_configured"])
    blocking_reasons: List[str] = []
    if not terms["terms_cleared"]:
        blocking_reasons.append(terms["block_reason"] or "provider_terms_not_cleared")
    if not terms["credential_configured"]:
        blocking_reasons.append("provider_not_configured")

    if effective_dry_run:
        for fid in ids:
            report = track_reports[fid]
            for field in report["requested_fields"]:
                report["field_results"][field] = {
                    "requested": True,
                    "attempted": False,
                    "success": False,
                    "outcome": "not_attempted_dry_run",
                    "reason": "dry_run_no_network",
                    "values": [],
                    "accepted_value": "",
                    "conflict": False,
                    "conflict_values": [],
                }
    else:
        # Live mode requires both explicit network consent and the configured isolated snapshot.
        production_db = (Path.home() / ".config" / "musicvault" / "musicvault.db").resolve()
        production_cfg = (Path.home() / ".config" / "musicvault").resolve()
        prior_snapshot_dB = (PRIOR_OWNER_SNAPSHOT_DIR / "musicvault.db").resolve()
        prior_snapshot_dir = PRIOR_OWNER_SNAPSHOT_DIR.resolve()
        db_resolved = Path(db.db_path).resolve()
        cfg_resolved = Path(config.config_dir).resolve()
        if (
            db_resolved == production_db
            or cfg_resolved == production_cfg
            or db_resolved == prior_snapshot_dB
            or cfg_resolved == prior_snapshot_dir
        ):
            status = "production_guard_stop"
            stop_reason = "production_config_or_db_refused"
            stop_detail = (
                "Live recovery refuses the default production config/database path and the known "
                "prior owner snapshot/ledger directory. Use a fresh isolated config directory with "
                "a SQLite snapshot copy."
            )
            blocking_reasons.append(stop_reason)
        elif not terms["terms_cleared"]:
            status = "terms_hold"
            stop_reason = terms["block_reason"] or "provider_terms_not_cleared"
            stop_detail = (
                "GetSongBPM is not explicitly cleared in TERMS_CLEARED_PROVIDERS; "
                "no network request was made."
            )
        elif not terms["credential_configured"]:
            status = "provider_not_configured"
            stop_reason = "missing_getsongbpm_api_key"
            stop_detail = "GETSONGBPM_API_KEY is not configured; no network request was made."
        elif provider_client is None and getattr(db, "read_only", False):
            status = "read_only_database_stop"
            stop_reason = "database_not_writable"
            stop_detail = "Live persistence requires the isolated writable snapshot database."

    if not effective_dry_run and not stop_reason:
        provider_instance = _make_provider(
            config,
            max(1, max_initial + max_refinements),
            provider_client=provider_client,
        )

        def _call_track(fid: str, phase: str, query: str) -> bool:
            """Return False when a hard provider stop was reached."""
            nonlocal initial_requests, refinement_requests, provider_calls_total
            if not query:
                track_reports[fid]["provider_queries"].append(
                    {
                        "phase": phase,
                        "query": "",
                        "outcome": {"status": "skipped", "request_made": False, "requests_delta": 0},
                        "candidate_count": 0,
                        "reason": "missing_artist_or_title",
                    }
                )
                return True
            remaining = (
                max_initial - initial_requests
                if phase == "initial"
                else max_refinements - refinement_requests
            )
            if remaining <= 0:
                track_reports[fid]["provider_queries"].append(
                    {
                        "phase": phase,
                        "query": query,
                        "outcome": {"status": "skipped", "request_made": False, "requests_delta": 0},
                        "candidate_count": 0,
                        "reason": "phase_request_cap_reached",
                    }
                )
                return True
            _apply_phase_cap(provider_instance, remaining)
            before = _provider_request_count(provider_instance)
            if phase == "initial":
                query_artist = str(tracks[fid].metadata.artist or "").strip()
                query_title = str(tracks[fid].metadata.title or "").strip()
            else:
                query_artist, query_title = _refinement_lookup_parts(tracks[fid])
            try:
                found, outcome = provider_instance.search_detailed(query_artist, query_title)
            except Exception as exc:  # noqa: BLE001 - fail closed with a reportable stop
                delta = max(0, _provider_request_count(provider_instance) - before)
                if phase == "initial":
                    initial_requests += delta
                else:
                    refinement_requests += delta
                provider_calls_total += delta
                track_reports[fid]["provider_queries"].append(
                    {
                        "phase": phase,
                        "query": query,
                        "outcome": {
                            "status": "exception",
                            "request_made": delta > 0,
                            "requests_delta": delta,
                            "error": config.redact(str(exc)),
                        },
                        "candidate_count": 0,
                    }
                )
                return False
            after = _provider_request_count(provider_instance)
            delta = max(0, after - before)
            if delta == 0 and bool(getattr(outcome, "request_made", False)):
                delta = 1
            if phase == "initial":
                initial_requests += delta
            else:
                refinement_requests += delta
            provider_calls_total += delta
            payload = _outcome_payload(outcome, delta, config)
            query_entry = {
                "phase": phase,
                "query": query,
                "outcome": payload,
                "candidate_count": len(found or []),
            }
            track_reports[fid]["provider_queries"].append(query_entry)
            queries_by_id[fid][phase] = query_entry
            verified: List[Candidate] = []
            for raw_candidate in found or []:
                candidate = _verify_candidate(tracks[fid], replace(raw_candidate))
                verified.append(candidate)
                track_reports[fid]["candidate_evidence"].append(_candidate_audit(candidate, phase))
            combined_candidates[fid].extend(verified)
            stop = _provider_stop_reason(outcome)
            if stop:
                nonlocal_stop = stop
                return nonlocal_stop  # sentinel string handled by caller
            return True

        # Initial phase: one bounded request per selected track at most.
        for fid in ids:
            if stop_reason:
                break
            query = track_reports[fid]["initial_query"]
            if not query:
                _call_track(fid, "initial", "")
                continue
            outcome_result = _call_track(fid, "initial", query)
            if isinstance(outcome_result, str) and outcome_result:
                stop_reason = outcome_result
                stop_detail = f"GetSongBPM stopped the run: {outcome_result}"
                break
            if not outcome_result:
                stop_reason = "provider_exception"
                stop_detail = "GetSongBPM lookup raised an exception; run stopped."
                break
            # Evaluate fields from the initial result to decide if a bounded refinement is needed.
            initial_candidates = _merge_candidates_by_identity(combined_candidates[fid])
            field_eval[fid] = _evaluate_track_fields(
                tracks[fid],
                initial_candidates,
                requested_by_id[fid],
                baseline["tracks"][fid]["fields"],
            )

        # Refinement phase: at most one per track and only when an initial requested field has no
        # verified value yet.
        if not stop_reason:
            for fid in ids:
                if stop_reason:
                    break
                if not requested_by_id[fid]:
                    continue
                initial_eval = field_eval.get(fid) or {}
                needs_refinement = any(
                    not (initial_eval.get(field) or {}).get("success")
                    for field in requested_by_id[fid]
                )
                if not needs_refinement:
                    continue
                refine_query = track_reports[fid]["refinement_query"]
                if not refine_query:
                    track_reports[fid]["refinement_reason"] = "no_distinct_alternative_query"
                    continue
                if refinement_requests >= max_refinements:
                    track_reports[fid]["refinement_reason"] = "refinement_cap_reached"
                    continue
                if initial_requests >= max_initial and queries_by_id[fid]["initial"] is None:
                    # Track never received its initial lookup; do not spend refinement budget on it.
                    track_reports[fid]["refinement_reason"] = "initial_not_attempted"
                    continue
                track_reports[fid]["refinement_reason"] = (
                    "initial_requested_field_had_no_recording_verified_value"
                )
                outcome_result = _call_track(fid, "refinement", refine_query)
                if isinstance(outcome_result, str) and outcome_result:
                    stop_reason = outcome_result
                    stop_detail = f"GetSongBPM stopped the run during refinement: {outcome_result}"
                    break
                if not outcome_result:
                    stop_reason = "provider_exception"
                    stop_detail = "GetSongBPM refinement raised an exception; run stopped."
                    break

        if not stop_reason:
            for fid in ids:
                combined = _merge_candidates_by_identity(combined_candidates[fid])
                field_eval[fid] = _evaluate_track_fields(
                    tracks[fid],
                    combined,
                    requested_by_id[fid],
                    baseline["tracks"][fid]["fields"],
                )

            # Persist only strong, recording-verified, attributable candidates for the requested fields.
            persist_map: Dict[str, List[Candidate]] = {}
            for fid in ids:
                requested = set(requested_by_id[fid])
                per_file: List[Candidate] = []
                for candidate in _merge_candidates_by_identity(combined_candidates[fid]):
                    strong = (
                        (candidate.verification or "") in RECORDING_IDENTITY_ACCEPTED
                        and not candidate_identity_rejected(candidate)
                        and _attribution_ok(candidate)
                        and str(candidate.source_family or "") == "getsongbpm"
                    )
                    if not strong:
                        continue
                    # Do not let a key-only request silently change BPM authority (or vice versa).
                    persisted_candidate = replace(
                        candidate,
                        bpm=candidate.bpm if "bpm" in requested else None,
                        key=candidate.key if "key" in requested else None,
                        genre=[],
                        labels=[],
                    )
                    per_file.append(persisted_candidate)
                if per_file:
                    persist_map[fid] = per_file
            if persist_map:
                persistence = _persist_candidates_transactional(
                    db,
                    ids,
                    tracks,
                    persist_map,
                    run_id=run_id,
                )
                if persistence.get("status") != "committed":
                    status = "persistence_failed"
                    stop_reason = "persistence_failed"
                    stop_detail = str(persistence.get("error") or "candidate persistence failed")
            else:
                persistence = {
                    **persistence,
                    "status": "nothing_to_persist",
                    "transaction": "none",
                }

    # Evaluate final report state. On dry-run/provider stop, post state is the unchanged baseline.
    persistence_committed = persistence.get("status") == "committed"
    if persistence_committed or not effective_dry_run and not stop_reason:
        post_snapshot = _build_isolated_snapshot(db, config, ids, fields_tuple)
    else:
        post_snapshot = baseline
    post_db_sha = _sha256_file(Path(db.db_path)) if not effective_dry_run else baseline_db_sha

    # Build final per-field outcomes and metrics.
    metrics: Dict[str, int] = {
        "requested_fields_total": 0,
        "requested_bpm": 0,
        "requested_key": 0,
        "attempted_fields": 0,
        "success_fields": 0,
        "abstained_fields": 0,
        "skipped_not_attempted_fields": 0,
        "newly_usable_medium": 0,
        "newly_usable_high": 0,
        "conflict_holds": 0,
        "terms_holds": 0,
        "corroborative_fields": 0,
        "durable_in_snapshot": 0,
        "sheet_ready_baseline_fields": 0,
        "sheet_ready_post_fields": 0,
        "newly_sheet_ready_fields": 0,
        "parent_ready_tracks_baseline": int(baseline.get("parent_routing_eligible") or 0),
        "parent_ready_tracks_post": int(post_snapshot.get("parent_routing_eligible") or 0),
        "parent_ready_track_change": int(post_snapshot.get("parent_routing_eligible") or 0)
        - int(baseline.get("parent_routing_eligible") or 0),
        "manual_review_fields": 0,
    }
    manual_rows: List[Dict[str, Any]] = []
    field_rows: List[Dict[str, Any]] = []

    for fid in ids:
        report = track_reports[fid]
        requested = list(requested_by_id[fid])
        statuses_by_field: Dict[str, str] = {}
        if effective_dry_run:
            initial_queries = []
        else:
            initial_queries = [
                q for q in report["provider_queries"] if q.get("phase") == "initial"
            ]
        initial_made = any(
            bool((q.get("outcome") or {}).get("request_made"))
            or int((q.get("outcome") or {}).get("requests_delta") or 0) > 0
            for q in report["provider_queries"]
        )
        for field in requested:
            metrics["requested_fields_total"] += 1
            if field == "bpm":
                metrics["requested_bpm"] += 1
            elif field == "key":
                metrics["requested_key"] += 1
            base_field = baseline["tracks"][fid]["fields"].get(field) or {}
            post_field = post_snapshot["tracks"][fid]["fields"].get(field) or {}
            base_usable = bool(base_field.get("usable"))
            post_usable = bool(post_field.get("usable"))
            default_reason = (
                "dry_run_no_network"
                if effective_dry_run
                else (stop_reason or "not_attempted")
            )
            evaluation = (field_eval.get(fid) or {}).get(field) or {
                "requested": True,
                "attempted": False,
                "success": False,
                "values": [],
                "accepted_value": "",
                "accepted_verification": "",
                "conflict": False,
                "conflict_values": [],
                "reason": default_reason,
                "tempo_resolution": {},
            }
            if effective_dry_run:
                outcome = "not_attempted_dry_run"
                reason = "dry_run_no_network"
            elif stop_reason in (
                "provider_terms_not_cleared",
                "provider_disabled_by_policy",
                "terms_hold",
            ) or status == "terms_hold":
                outcome = "terms_hold"
                reason = terms.get("block_reason") or stop_reason or "provider_terms_not_cleared"
            elif stop_reason in (
                "missing_getsongbpm_api_key",
                "production_config_or_db_refused",
                "database_not_writable",
            ):
                outcome = "not_attempted"
                reason = stop_reason
            elif not initial_made:
                outcome = "not_attempted"
                reason = stop_reason or evaluation.get("reason") or "not_attempted"
            elif not evaluation.get("success"):
                if evaluation.get("reason") == "attribution_or_licence_metadata_missing":
                    outcome = "terms_hold"
                elif evaluation.get("reason") == "identity_or_edition_conflict":
                    outcome = "conflict_hold"
                else:
                    outcome = "abstained"
                reason = str(evaluation.get("reason") or "no_verified_value")
            elif evaluation.get("conflict"):
                outcome = "conflict_hold"
                reason = str(evaluation.get("reason") or "conflict")
            elif base_usable:
                base_value = str(base_field.get("value") or "")
                accepted_value = str(evaluation.get("accepted_value") or "")
                if accepted_value and base_value and values_agree(field, base_value, accepted_value):
                    outcome = "corroborative"
                    reason = "verified_candidate_agrees_with_baseline"
                elif base_field.get("manual_lock"):
                    outcome = "manual_lock_preserved"
                    reason = "verified_candidate_disagrees_with_authoritative_manual_lock"
                else:
                    outcome = "conflict_with_baseline"
                    reason = "verified_candidate_disagrees_with_baseline_value"
            elif post_usable:
                outcome = "newly_usable"
                reason = "existing_resolver_promoted_persisted_candidate"
            else:
                block = str(post_field.get("provider_block_reason") or "")
                if "conflict" in block.casefold():
                    outcome = "conflict_hold"
                    reason = block
                else:
                    outcome = "post_not_usable"
                    reason = block or "resolver_did_not_promote_candidate"
            if not effective_dry_run and stop_reason and outcome not in ("terms_hold", "not_attempted"):
                # Provider stop prevents persistence; retrieved evidence is not durable yet.
                if evaluation.get("success") and outcome in ("newly_usable", "post_not_usable"):
                    outcome = "not_persisted_provider_stop"
                    reason = stop_reason

            attempted = bool(initial_made and not effective_dry_run and outcome not in (
                "terms_hold", "not_attempted", "not_attempted_dry_run"
            ))
            success = bool(evaluation.get("success")) if attempted else False
            if attempted:
                metrics["attempted_fields"] += 1
                if success:
                    metrics["success_fields"] += 1
                else:
                    metrics["abstained_fields"] += 1
            elif not effective_dry_run and outcome not in ("terms_hold",):
                metrics["skipped_not_attempted_fields"] += 1

            newly_usable = outcome == "newly_usable" and post_usable
            if newly_usable:
                level = str(post_field.get("confidence") or "").upper()
                if level == "HIGH":
                    metrics["newly_usable_high"] += 1
                else:
                    metrics["newly_usable_medium"] += 1
            if outcome == "corroborative":
                metrics["corroborative_fields"] += 1
            if outcome in ("conflict_hold", "conflict_with_baseline", "manual_lock_preserved"):
                metrics["conflict_holds"] += 1
            if outcome == "terms_hold":
                metrics["terms_holds"] += 1
            if (
                newly_usable
                and persistence_committed
                and "getsongbpm" in [str(x).lower() for x in (post_field.get("provenance") or [])]
            ):
                metrics["durable_in_snapshot"] += 1

            base_proposal = (baseline.get("sheet_proposals") or {}).get((fid, field)) or {}
            post_proposal = (post_snapshot.get("sheet_proposals") or {}).get((fid, field)) or {}
            base_sheet_ready = str(base_proposal.get("outcome") or "") == "write"
            post_sheet_ready = str(post_proposal.get("outcome") or "") == "write"
            if base_sheet_ready:
                metrics["sheet_ready_baseline_fields"] += 1
            if post_sheet_ready:
                metrics["sheet_ready_post_fields"] += 1
            if post_sheet_ready and not base_sheet_ready:
                metrics["newly_sheet_ready_fields"] += 1

            result = {
                "requested": True,
                "attempted": attempted,
                "success": success,
                "outcome": outcome,
                "reason": reason,
                "values": list(evaluation.get("values") or []),
                "accepted_value": str(evaluation.get("accepted_value") or "") if attempted else "",
                "accepted_verification": (
                    str(evaluation.get("accepted_verification") or "") if attempted else ""
                ),
                "conflict": bool(evaluation.get("conflict")),
                "conflict_values": list(evaluation.get("conflict_values") or []),
                "tempo_resolution": dict(evaluation.get("tempo_resolution") or {}),
                "baseline_value": str(base_field.get("value") or ""),
                "baseline_confidence": str(base_field.get("confidence") or ""),
                "baseline_usable": base_usable,
                "baseline_provenance": list(base_field.get("provenance") or []),
                "post_value": str(post_field.get("value") or ""),
                "post_confidence": str(post_field.get("confidence") or ""),
                "post_usable": post_usable,
                "post_provenance": list(post_field.get("provenance") or []),
                "post_provider_block_reason": str(post_field.get("provider_block_reason") or ""),
                "newly_usable": newly_usable,
                "corroborative": outcome == "corroborative",
                "durable_in_snapshot": bool(
                    newly_usable
                    and persistence_committed
                    and "getsongbpm" in [str(x).lower() for x in (post_field.get("provenance") or [])]
                ),
                "sheet_ready_baseline": base_sheet_ready,
                "sheet_ready_post": post_sheet_ready,
                "sheet_proposal_baseline": {
                    "outcome": base_proposal.get("outcome", ""),
                    "state": base_proposal.get("state", ""),
                    "hold_reason": base_proposal.get("hold_reason", ""),
                    "proposed_value": base_proposal.get("proposed_value", ""),
                    "source": base_proposal.get("source", []),
                },
                "sheet_proposal_post": {
                    "outcome": post_proposal.get("outcome", ""),
                    "state": post_proposal.get("state", ""),
                    "hold_reason": post_proposal.get("hold_reason", ""),
                    "proposed_value": post_proposal.get("proposed_value", ""),
                    "source": post_proposal.get("source", []),
                },
            }
            report["field_results"][field] = result
            report["candidate_values"][field] = list(result["values"])
            statuses_by_field[field] = outcome
            field_rows.append(
                {
                    "file_id": fid,
                    "artist": report["artist"],
                    "title": report["title"],
                    "version": report["version"],
                    "role": report["role"],
                    "field": field,
                    "requested": "true",
                    "attempted": "true" if attempted else "false",
                    "success": "true" if success else "false",
                    "outcome": outcome,
                    "reason": reason,
                    "baseline_value": result["baseline_value"],
                    "baseline_confidence": result["baseline_confidence"],
                    "post_value": result["post_value"],
                    "post_confidence": result["post_confidence"],
                    "newly_usable": "true" if newly_usable else "false",
                    "durable_in_snapshot": "true" if result["durable_in_snapshot"] else "false",
                    "corroborative": "true" if result["corroborative"] else "false",
                    "conflict_holds": "true" if outcome in (
                        "conflict_hold", "conflict_with_baseline", "manual_lock_preserved"
                    ) else "false",
                    "terms_holds": "true" if outcome == "terms_hold" else "false",
                    "sheet_ready_baseline": "true" if base_sheet_ready else "false",
                    "sheet_ready_post": "true" if post_sheet_ready else "false",
                    "candidate_values": " | ".join(
                        f"{v.get('value')} [{v.get('verification')}]" for v in result["values"]
                    ),
                    "candidate_links": " | ".join(
                        str(v.get("source_link") or "") for v in result["values"]
                    ),
                    "attribution": ATTRIBUTION if result["values"] else "",
                }
            )

            needs_manual_review = (
                not effective_dry_run
                and outcome not in ("newly_usable", "corroborative")
            )
            if needs_manual_review:
                report["manual_review_required"] = True
                metrics["manual_review_fields"] += 1
                proposed_values = list(result["values"])
                source_links = list(
                    dict.fromkeys(str(v.get("source_link") or "") for v in proposed_values if v.get("source_link"))
                )
                source_links = source_links or [GETSONGBPM_API_DOCS]
                override_path = (
                    f"python3 -m musicvault key-override --file-id {shlex.quote(fid)} "
                    "--key <OWNER_VERIFIED_CAMELOT_1A..12B> "
                    "--note 'owner independently verified'"
                    if field == "key"
                    else (
                        f"existing manual_field_locks authority: "
                        f"Database.set_manual_field_lock({fid!r}, 'bpm', '<OWNER_VERIFIED_INTEGER>', "
                        "source='manual_override', note='owner independently verified')"
                    )
                )
                manual_row = {
                    "file_id": fid,
                    "artist": report["artist"],
                    "title": report["title"],
                    "version": report["version"],
                    "role": report["role"],
                    "missing_field": field,
                    "baseline_value": result["baseline_value"],
                    "post_value": result["post_value"],
                    "permitted_proposed_values": " | ".join(
                        str(v.get("value") or "") for v in proposed_values
                    ),
                    "proposed_verifications": " | ".join(
                        str(v.get("verification") or "") for v in proposed_values
                    ),
                    "source_links": " | ".join(source_links),
                    "source_authority": (
                        "GetSongBPM search (CC BY 4.0) — https://getsongbpm.com"
                        if proposed_values
                        else "No authoritative permitted value returned by GetSongBPM"
                    ),
                    "license": "CC BY 4.0 (attribution + https://getsongbpm.com backlink mandatory)"
                    if proposed_values
                    else "",
                    "attribution": ATTRIBUTION if proposed_values else "",
                    "reason": reason,
                    "outcome": outcome,
                    "override_path": override_path,
                    "note": (
                        "Proposed values are candidate evidence only. Use the existing override path "
                        "only after the owner independently verifies the value; never label a guess manual."
                    ),
                }
                manual_rows.append(manual_row)

        # Parent-ready is reported per track from the existing completion contract.
        base_parent = baseline["tracks"][fid].get("parent_routing_eligible", False)
        post_parent = post_snapshot["tracks"][fid].get("parent_routing_eligible", False)
        report["parent_routing_eligible_baseline"] = bool(base_parent)
        report["parent_routing_eligible_post"] = bool(post_parent)
        report["parent_route_reason_post"] = str(
            post_snapshot["tracks"][fid].get("parent_route_reason") or ""
        )
        report["field_outcomes"] = statuses_by_field

    # Ensure manual_review_rows exists even when no review rows were needed.
    for fid in ids:
        track_reports[fid].setdefault("manual_review_rows", [])
    # Remove the temporary top-level list from tracks (manual rows live in the report, not track).
    for fid in ids:
        track_reports[fid].pop("manual_review_rows", None)

    if effective_dry_run:
        status = "dry_run_ok"
    elif stop_reason:
        if status not in ("terms_hold", "provider_not_configured", "production_guard_stop", "read_only_database_stop", "persistence_failed"):
            status = "provider_stop"
    elif persistence.get("status") == "persistence_failed":
        status = "persistence_failed"
    else:
        status = "completed"

    metrics["manual_review_fields"] = len(manual_rows)
    exit_code = 0
    if status in (
        "terms_hold",
        "provider_not_configured",
        "production_guard_stop",
        "read_only_database_stop",
        "persistence_failed",
        "provider_stop",
    ):
        exit_code = 2

    report = {
        "version": RECOVERY_VERSION,
        "run_id": run_id,
        "generated_utc": _utc_now_iso(),
        "status": status,
        "exit_code": exit_code,
        "live_mode": not effective_dry_run,
        "allow_network": bool(allow_network and not effective_dry_run),
        "network_requests_made": int(provider_calls_total),
        "provider": {
            **terms,
            "only_provider": "GetSongBPM",
            "provider_filter": "getsongbpm",
            "initial_requests": int(initial_requests),
            "initial_request_cap": int(max_initial),
            "refinement_requests": int(refinement_requests),
            "refinement_request_cap": int(max_refinements),
            "requests_total": int(provider_calls_total),
            "pacing_floor_seconds": float(GetSongBPMProvider.MIN_REQUIRED_DELAY_SECONDS),
            "default_delay_seconds": 1.25,
            "credentials_printed": False,
            "no_other_providers": True,
            "note": "Only direct GetSongBPM was eligible. No Sonovault, AI, acoustic, Sheet or Drive call was made.",
        },
        "serper": serper,
        "paid_spend": {"serper_credits": 0, "other_credits": 0, "currency": "credits"},
        "fields_requested": list(fields_tuple),
        "fields": fields,
        "selection": {
            "ids": ids,
            "ids_file": selection.get("ids_file", ""),
            "selection_json": selection.get("selection_json", ""),
            "selection_sha256_expected": selection.get("selection_sha256_expected", ""),
            "selection_sha256_actual": selection.get("selection_sha256_actual", ""),
            "expected_count": int(selection.get("expected_count") or len(ids)),
            "unique_ids": len(ids),
            "roles": dict(selection.get("roles") or {}),
            "requested_fields_total": int(selection.get("requested_fields_total") or 0),
            "requested_fields_by_field": dict(selection.get("requested_fields_by_field") or {}),
            "pilot_shape_enforced": bool(selection.get("pilot_shape_enforced")),
            "benchmark_ids_excluded": sorted(BENCHMARK_IDS),
            "benchmark_ids_present": [],
        },
        "database": {
            "path": str(Path(db.db_path)),
            "sha256_before": baseline_db_sha,
            "sha256_after": post_db_sha,
            "integrity_ok": bool(integrity_ok),
            "integrity_message": integrity_msg,
            "production_config_guard_applied": not effective_dry_run,
        },
        "stop_reason": stop_reason,
        "stop_detail": stop_detail,
        "blocking_reasons": sorted(dict.fromkeys(blocking_reasons)),
        "live_ready": live_ready if effective_dry_run else not bool(stop_reason),
        "request_budget": {
            "initial_cap": int(max_initial),
            "initial_used": int(initial_requests),
            "refinement_cap": int(max_refinements),
            "refinement_used": int(refinement_requests),
            "total_cap": int(max_initial + max_refinements),
            "provider_calls": int(provider_calls_total),
        },
        "persistence": persistence,
        "metrics": metrics,
        "baseline": {
            "completion_routing": dict(baseline.get("completion_routing") or {}),
            "sheet_plan_sha256": str(baseline.get("sheet_plan_sha256") or ""),
            "sheet_plan_counts": dict(baseline.get("sheet_plan_counts") or {}),
            "sheet_ready_fields": sorted(
                f"{fid}:{name}" for fid, name in (baseline.get("sheet_writes") or set())
            ),
            "parent_routing_eligible": int(baseline.get("parent_routing_eligible") or 0),
            "parent_routing_held": int(baseline.get("parent_routing_held") or 0),
            "track_parent_ready": {
                fid: bool(baseline["tracks"][fid].get("parent_routing_eligible"))
                for fid in ids
            },
        },
        "post": {
            "completion_routing": dict(post_snapshot.get("completion_routing") or {}),
            "sheet_plan_sha256": str(post_snapshot.get("sheet_plan_sha256") or ""),
            "sheet_plan_counts": dict(post_snapshot.get("sheet_plan_counts") or {}),
            "sheet_ready_fields": sorted(
                f"{fid}:{name}" for fid, name in (post_snapshot.get("sheet_writes") or set())
            ),
            "parent_routing_eligible": int(post_snapshot.get("parent_routing_eligible") or 0),
            "parent_routing_held": int(post_snapshot.get("parent_routing_held") or 0),
            "track_parent_ready": {
                fid: bool(post_snapshot["tracks"][fid].get("parent_routing_eligible"))
                for fid in ids
            },
        },
        "sheet_plan_contract": {
            "planner": "musicvault.core.sheet_field_plan.build_sheet_plan",
            "read_only": True,
            "live_sheet_read": False,
            "sheet_snapshot_provided": False,
            "note": (
                "Existing database-only read-only Sheet field planner. No live Sheet values were "
                "read or fabricated; sheet_ready is a planner proposal, not a Sheet write."
            ),
        },
        "attribution": {
            "required": True,
            "license": "CC BY 4.0",
            "text": ATTRIBUTION,
            "backlink": GETSONGBPM_SITE,
            "api_docs": GETSONGBPM_API_DOCS,
            "notice": (
                "BPM/key data from GetSongBPM (CC BY 4.0) — https://getsongbpm.com. "
                "Visible attribution and backlink must accompany persisted/exported values."
            ),
        },
        "parent_ready_note": (
            "BPM/key recovery does not by itself make a track route-ready; parent routing is reported "
            "separately from the existing completion contract."
        ),
        "tracks": [track_reports[fid] for fid in ids],
        "manual_review_rows": manual_rows,
        "field_rows": field_rows,
        "safety": {
            "production_db_written": False,
            "sheet_writes": 0,
            "drive_writes": 0,
            "serper_calls": 0,
            "serper_budget_ledger_read_or_written": False,
            "restricted_cache_read": False,
            "other_provider_calls": 0,
            "production_remains_hold": True,
        },
    }
    # Add visible per-track manual review rows for easy CSV/JSON inspection.
    for row in manual_rows:
        for track_entry in report["tracks"]:
            if track_entry["file_id"] == row["file_id"]:
                track_entry.setdefault("manual_review_rows", []).append(row)
                break
    return report


def _refinement_lookup_parts(track: Track) -> Tuple[str, str]:
    artist = str(track.metadata.artist or "").strip()
    parsed = parse_artists(artist)
    primary_artist = parsed[0].strip() if parsed else artist
    title = str(track.metadata.title or "").strip()
    base_title = title
    if base_title:
        no_brackets = re.sub(r"\s*[\(\[].*?[\)\]]", "", base_title).strip()
        if no_brackets:
            base_title = no_brackets
        if " - " in base_title:
            left, right = base_title.rsplit(" - ", 1)
            _, tokens, _ = extract_version_tokens(right)
            if tokens or re.search(
                r"\b(?:remix|edit|vip|bootleg|rework|flip|mix|version|dub)\b",
                right.casefold(),
            ):
                base_title = left.strip() or base_title
    return primary_artist, base_title


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    index = 2
    while True:
        candidate = path.with_name(f"{stem}__{index}{suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def _write_new_bytes(path: Path, data: bytes) -> Dict[str, Any]:
    target = _unique_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as handle:
        handle.write(data)
    readback = target.read_bytes()
    ok = _sha256_bytes(readback) == _sha256_bytes(data)
    return {
        "path": str(target),
        "bytes": len(data),
        "sha256": _sha256_bytes(data),
        "readback_sha256": _sha256_bytes(readback),
        "readback_ok": ok,
    }


def _copy_no_overwrite(source: Path, target_dir: Path) -> Dict[str, Any]:
    target_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_path(target_dir / source.name)
    source_bytes = source.read_bytes()
    with target.open("xb") as handle:
        handle.write(source_bytes)
    readback = target.read_bytes()
    source_sha = _sha256_bytes(source_bytes)
    target_sha = _sha256_bytes(readback)
    return {
        "source_path": str(source),
        "target_path": str(target),
        "bytes": len(source_bytes),
        "source_sha256": source_sha,
        "target_sha256": target_sha,
        "readback_ok": source_sha == target_sha,
        "overwritten": False,
    }


def _csv_text(rows: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> str:
    import io

    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(columns), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in columns})
    return stream.getvalue()


def _summary_markdown(report: Mapping[str, Any]) -> str:
    metrics = report.get("metrics") or {}
    provider = report.get("provider") or {}
    persistence = report.get("persistence") or {}
    selection = report.get("selection") or {}
    baseline = report.get("baseline") or {}
    post = report.get("post") or {}
    lines = [
        "# MusicVault v2.2.10 operational BPM/key recovery — exact 25-ID owner pilot",
        "",
        f"- Generated (UTC): {report.get('generated_utc', '')}",
        f"- Run ID: `{report.get('run_id', '')}`",
        f"- Status: `{report.get('status', '')}`",
        f"- Mode: `{'LIVE' if report.get('live_mode') else 'DRY-RUN (zero network)'}`",
        f"- Exit code: `{report.get('exit_code', '')}`",
        f"- Selection IDs SHA256 (actual): `{selection.get('selection_sha256_actual', '') or 'not supplied'}`",
        f"- Exact IDs: `{selection.get('unique_ids', 0)}` (roles: {selection.get('roles', {})})",
        f"- Requested fields: `{metrics.get('requested_fields_total', 0)}` "
        f"(BPM {metrics.get('requested_bpm', 0)} + key {metrics.get('requested_key', 0)})",
        "",
        "## Provider and safety",
        "",
        f"- Provider: GetSongBPM only (`getsongbpm`); licence: {provider.get('license', '')}",
        f"- Terms cleared: `{provider.get('terms_cleared', False)}`; credential configured: "
        f"`{provider.get('credential_configured', False)}` (value never printed)",
        f"- Requests: initial `{provider.get('initial_requests', 0)}/{provider.get('initial_request_cap', 0)}`, "
        f"refinement `{provider.get('refinement_requests', 0)}/{provider.get('refinement_request_cap', 0)}`",
        f"- Serper calls: `{(report.get('serper') or {}).get('calls', 0)}`; "
        f"Serper credits: `{(report.get('serper') or {}).get('credits_spent', 0)}`; "
        f"SERPER_ENABLED=`{(report.get('serper') or {}).get('enabled')}` "
        f"SERPER_TERMS_CLEARED=`{(report.get('serper') or {}).get('terms_cleared')}`",
        f"- Visible attribution: {ATTRIBUTION} — {GETSONGBPM_SITE} (API: {GETSONGBPM_API_DOCS})",
        f"- Production/Sheet/Drive writes: 0; production remains **HOLD**.",
        "",
        "## Recovery metrics",
        "",
        "| Metric | Count |",
        "|---|---:|",
    ]
    for label, key in (
        ("Requested fields", "requested_fields_total"),
        ("Attempted fields", "attempted_fields"),
        ("Success fields (verified value returned)", "success_fields"),
        ("Abstained fields (attempted, no verified value)", "abstained_fields"),
        ("Skipped / not attempted fields", "skipped_not_attempted_fields"),
        ("Newly usable — MEDIUM", "newly_usable_medium"),
        ("Newly usable — HIGH", "newly_usable_high"),
        ("Corroborative fields", "corroborative_fields"),
        ("Conflict / manual-lock holds", "conflict_holds"),
        ("Terms / attribution holds", "terms_holds"),
        ("Durable in isolated snapshot", "durable_in_snapshot"),
        ("Sheet-ready fields — baseline", "sheet_ready_baseline_fields"),
        ("Sheet-ready fields — post", "sheet_ready_post_fields"),
        ("Newly Sheet-ready fields", "newly_sheet_ready_fields"),
        ("Parent-ready tracks — baseline", "parent_ready_tracks_baseline"),
        ("Parent-ready tracks — post", "parent_ready_tracks_post"),
        ("Parent-ready track change", "parent_ready_track_change"),
        ("Manual review fields", "manual_review_fields"),
    ):
        lines.append(f"| {label} | {metrics.get(key, 0)} |")
    lines.extend(
        [
            "",
            "## Persistence and existing planner comparison",
            "",
            f"- Persistence: `{persistence.get('status', '')}` / `{persistence.get('transaction', '')}`",
            f"- Pre-write verified backup: `{persistence.get('backup_path', '')}` "
            f"(SHA256 `{persistence.get('backup_sha256', '')}`)",
            f"- Candidates submitted/active: `{persistence.get('candidates_submitted', 0)}` / "
            f"`{persistence.get('candidates_active_after', 0)}`",
            f"- Manual locks / durable decisions unchanged: `{persistence.get('protected_rows_unchanged', False)}`",
            f"- Database SHA256 before: `{(report.get('database') or {}).get('sha256_before', '')}`",
            f"- Database SHA256 after: `{(report.get('database') or {}).get('sha256_after', '')}`",
            f"- Existing Sheet planner (read-only, exact 25): baseline plan `{baseline.get('sheet_plan_sha256', '')}` "
            f"({baseline.get('sheet_plan_counts', {})})",
            f"- Existing Sheet planner post: `{post.get('sheet_plan_sha256', '')}` "
            f"({post.get('sheet_plan_counts', {})})",
            f"- Parent-ready note: {report.get('parent_ready_note', '')}",
            "- Sheet planner source: existing `build_sheet_plan` (database-only, read-only; no live Sheet read fabricated).",
            "",
            "## Stops and holds",
            "",
            f"- Status: `{report.get('status', '')}`",
            f"- Stop reason: `{report.get('stop_reason', '')}` {report.get('stop_detail', '')}",
            f"- Blocking reasons: {', '.join(report.get('blocking_reasons') or []) or 'none'}",
            f"- Manual review rows: {len(report.get('manual_review_rows') or [])} (see manual review CSV/JSON).",
            "",
        ]
    )
    return "\n".join(lines)


def export_metadata_recovery_report(
    report: Mapping[str, Any],
    config: Config,
    output_dir: Path | str,
    copy_to_dirs: Sequence[Path | str] = (),
) -> Dict[str, Any]:
    """Write sanitized JSON/CSV/manifest/summary without overwrite, then copy with readback hashes."""
    sanitized = _sanitize(dict(report), config)
    run_id = str(sanitized.get("run_id") or f"operational_metadata_recovery_{_utc_stamp()}")
    out_dir = Path(output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    report_json = _json_dumps(sanitized).encode("utf-8")
    fields_rows = list(sanitized.get("field_rows") or [])
    field_columns = [
        "file_id",
        "artist",
        "title",
        "version",
        "role",
        "field",
        "requested",
        "attempted",
        "success",
        "outcome",
        "reason",
        "baseline_value",
        "baseline_confidence",
        "post_value",
        "post_confidence",
        "newly_usable",
        "durable_in_snapshot",
        "corroborative",
        "conflict_holds",
        "terms_holds",
        "sheet_ready_baseline",
        "sheet_ready_post",
        "candidate_values",
        "candidate_links",
        "attribution",
    ]
    fields_csv = _csv_text(fields_rows, field_columns).encode("utf-8")
    manual_rows = list(sanitized.get("manual_review_rows") or [])
    manual_columns = [
        "file_id",
        "artist",
        "title",
        "version",
        "role",
        "missing_field",
        "baseline_value",
        "post_value",
        "permitted_proposed_values",
        "proposed_verifications",
        "source_links",
        "source_authority",
        "license",
        "attribution",
        "reason",
        "outcome",
        "override_path",
        "note",
    ]
    manual_csv = _csv_text(manual_rows, manual_columns).encode("utf-8")
    summary_md = _summary_markdown(sanitized).encode("utf-8")

    files_meta: List[Dict[str, Any]] = []
    outputs: Dict[str, Dict[str, Any]] = {}
    for suffix, data in (
        ("report.json", report_json),
        ("fields.csv", fields_csv),
        ("manual_review.csv", manual_csv),
        ("summary.md", summary_md),
    ):
        meta = _write_new_bytes(out_dir / f"{run_id}_{suffix}", data)
        files_meta.append({"kind": suffix, **meta})
        outputs[suffix] = meta
    report_path = Path(outputs["report.json"]["path"])
    fields_path = Path(outputs["fields.csv"]["path"])
    manual_path = Path(outputs["manual_review.csv"]["path"])
    summary_path = Path(outputs["summary.md"]["path"])

    copies: List[Dict[str, Any]] = []
    copy_errors: List[str] = []
    for raw_target in copy_to_dirs or ():
        target_dir = Path(raw_target).expanduser()
        for source in (report_path, fields_path, manual_path, summary_path):
            try:
                copy = _copy_no_overwrite(source, target_dir)
                copies.append(copy)
                if not copy.get("readback_ok"):
                    copy_errors.append(f"copy readback mismatch: {copy.get('target_path')}")
            except Exception as exc:  # noqa: BLE001 - partial export must be reported, not hidden
                copy_errors.append(f"{target_dir}: {exc}")

    manifest = {
        "version": RECOVERY_VERSION,
        "run_id": run_id,
        "generated_utc": _utc_now_iso(),
        "status": sanitized.get("status", ""),
        "files": files_meta,
        "copies": copies,
        "copy_errors": copy_errors,
        "readback_ok": all(item.get("readback_ok") for item in files_meta)
        and all(item.get("readback_ok") for item in copies)
        and not copy_errors,
        "attribution": sanitized.get("attribution"),
        "serper": sanitized.get("serper"),
        "safety": sanitized.get("safety"),
        "database": {
            "path": (sanitized.get("database") or {}).get("path", ""),
            "sha256_before": (sanitized.get("database") or {}).get("sha256_before", ""),
            "sha256_after": (sanitized.get("database") or {}).get("sha256_after", ""),
        },
    }
    manifest_meta = _write_new_bytes(
        out_dir / f"{run_id}_manifest.json", _json_dumps(manifest).encode("utf-8")
    )
    manifest_path = Path(manifest_meta["path"])

    manifest_copies: List[Dict[str, Any]] = []
    for raw_target in copy_to_dirs or ():
        target_dir = Path(raw_target).expanduser()
        try:
            copy = _copy_no_overwrite(manifest_path, target_dir)
            manifest_copies.append(copy)
            if not copy.get("readback_ok"):
                copy_errors.append(f"manifest copy readback mismatch: {copy.get('target_path')}")
        except Exception as exc:  # noqa: BLE001
            copy_errors.append(f"{target_dir}: manifest copy failed: {exc}")

    return {
        "output_dir": str(out_dir),
        "files": files_meta + [{"kind": "manifest.json", **manifest_meta}],
        "report_json": str(report_path),
        "fields_csv": str(fields_path),
        "manual_review_csv": str(manual_path),
        "summary_md": str(summary_path),
        "manifest_json": str(manifest_path),
        "manifest_sha256": manifest_meta.get("sha256", ""),
        "copies": copies,
        "manifest_copies": manifest_copies,
        "copy_errors": copy_errors,
        "readback_ok": bool(manifest.get("readback_ok"))
        and bool(manifest_meta.get("readback_ok"))
        and all(item.get("readback_ok") for item in manifest_copies)
        and not copy_errors,
    }
