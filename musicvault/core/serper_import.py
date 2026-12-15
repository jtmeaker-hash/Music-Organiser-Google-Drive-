"""Isolated snapshot import/replay for approved Serper evidence (v2.2.10 r4).

The importer is deliberately small and local-only:

* It reads a validated evidence report, never raw search responses or snippets.
* It writes only to an explicit isolated SQLite snapshot (never the production/config DB).
* It stores evidence through the existing candidate merge path and accepted fields through the
  existing ``field_decisions`` authority, then reuses the real authority loader and Sheet planner.
* Preview is the default. ``--apply`` requires the exact report digest.
* Replaying the same report is idempotent: evidence IDs already stored are skipped, and an
  existing manual lock/protected decision/conflicting durable value is never overwritten.

No Sheet, Drive, AI, acoustic, provider or network call is made here.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..db import Database
from ..models import Candidate
from ..providers.base import canonical_provider_family
from .licensing import (
    SERPER_DISCOVERED_FAMILIES,
    is_provider_field_permitted,
    source_use_permissions,
)
from .rules import (
    RECORDING_IDENTITY_ACCEPTED,
    WEB_EXACT_VERIFICATION,
    build_track_proposal,
    field_decision,
)
from .serper_extract import (
    FIELD_INVENTORY_BY_NAME,
    SERPER_EXTRACT_VERSION,
    canonical_camelot,
    canonical_identity,
    classify_source,
    format_display_bpm,
)
from .sheet_field_plan import build_sheet_plan
from .authority_contract import track_authority
from .library_authority import load_authority_records

IMPORT_VERSION = "v2.2.10_serper_import_r4"
REPORT_MODE = "serper_evidence_import"
IMPORT_FIELDS = ("bpm", "key")
IMPORTED_REASON_PREFIX = "serper_import:"
DIGEST_KEYS = ("report_sha256", "manifest_sha256")
ITEM_DIGEST_KEYS = ("payload_sha256", "evidence_sha256")
PROTECTED_DECISION_STATES = {
    "USER_LOCKED",
    "HIGH_LOCKED",
    "VERIFIED",
    "MANUAL_OVERRIDE",
    "MANUAL",
}
ACCEPTED_IDENTITY_REASONS = set(RECORDING_IDENTITY_ACCEPTED) | {
    WEB_EXACT_VERIFICATION,
    "normalized_artist_title_version_exact",
    "normalized_primary_artist_title_version_exact",
    "exact",
}
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{6,120}$")
_HEX64_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_HEX32_RE = re.compile(r"^[a-fA-F0-9]{32}$")
_SAFE_PATH_RE = re.compile(r"(?i)([a-z]:\\|/sdcard/|/storage/|file_id|drive\.google|api[_-]?key|bearer\s+)")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _compact(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _text(value: Any) -> str:
    return str(value or "").strip()


def _report_digest(doc: Mapping[str, Any]) -> str:
    return _sha256({k: v for k, v in doc.items() if k not in DIGEST_KEYS})


def _item_payload_digest(item: Mapping[str, Any]) -> str:
    return _sha256({k: v for k, v in item.items() if k not in ITEM_DIGEST_KEYS})


def stable_evidence_id(item: Mapping[str, Any]) -> str:
    """Stable evidence identity computed from the exact semantic evidence fields only."""
    decl = _text(item.get("source_family") or item.get("provider")).lower()
    family = canonical_provider_family(decl)
    subset = {
        "file_id": _text(item.get("file_id")),
        "field": _text(item.get("field")).lower(),
        "value": _text(item.get("value")),
        "source_family": family,
        "source_url": _text(item.get("source_url") or item.get("url")),
        "query": _text(item.get("query")),
        "retrieved_utc": _text(item.get("retrieved_utc")),
        "verification": _text(item.get("match_reason") or item.get("verification")),
    }
    return _sha256(subset)[:32]


def report_digest(doc: Mapping[str, Any]) -> str:
    return _report_digest(doc)


def _durable_sources(config: Any) -> List[str]:
    out: List[str] = []
    for fam in SERPER_DISCOVERED_FAMILIES:
        decisions = source_use_permissions(fam, config).get("decisions") or {}
        if (decisions.get("durable_db_write") or {}).get("permitted"):
            out.append(fam)
    return out


def _normalize_value(field: str, raw: Any) -> str:
    if field == "bpm":
        return format_display_bpm(raw)
    if field == "key":
        return canonical_camelot(raw)
    return ""


def _safe_query(query: str, forbidden: Sequence[str] = ()) -> str:
    if not query:
        return ""
    low = query.casefold()
    for token in forbidden:
        if token and len(str(token).strip()) >= 4 and str(token).strip().casefold() in low:
            return "query_contains_private_identifier"
    if _SAFE_PATH_RE.search(query):
        return "query_contains_path_or_credential_marker"
    if "\n" in query or "\r" in query or len(query) > 300:
        return "unsafe_query_text"
    return ""


def _evidence_exists_in_candidates(existing: Sequence[Candidate]) -> Dict[str, Set[str]]:
    ids: Dict[str, Set[str]] = {}
    evidence_by_url: Dict[str, List[Dict[str, Any]]] = {}
    for cand in existing:
        url = str(cand.url or "").strip()
        meta = dict(cand.source_metadata or {})
        bucket = ids.setdefault(url, set())
        for key in ("serper_evidence_id", "stable_evidence_id"):
            val = _text(meta.get(key))
            if val:
                bucket.add(val)
        for ev in meta.get("evidence") or []:
            if isinstance(ev, dict):
                for key in ("evidence_id", "stable_evidence_id"):
                    val = _text(ev.get(key))
                    if val:
                        bucket.add(val)
                if url:
                    evidence_by_url.setdefault(url, []).append(dict(ev))
    return {"ids_by_url": ids, "all_ids": set().union(*ids.values()) if ids else set(), "evidence_by_url": evidence_by_url}


def _sanitize_evidence_record(
    item: Mapping[str, Any],
    *,
    family: str,
    value: str,
    report_id: str,
    evidence_id: str,
    stable_id: str,
    match_reason: str,
) -> Dict[str, Any]:
    # Never carry snippet/raw_response/credential fields into storage or output.
    return {
        "field": _text(item.get("field")).lower(),
        "normalized_value": value,
        "raw_value": _text(item.get("value"))[:120],
        "source_family": family,
        "evidence_url": _text(item.get("source_url") or item.get("url")),
        "query": _text(item.get("query")),
        "retrieved_utc": _text(item.get("retrieved_utc")),
        "evidence_id": evidence_id,
        "stable_evidence_id": stable_id,
        "report_id": report_id,
        "match_reason": match_reason,
        "hold_reason": "",
    }


def _build_candidate_for_url(
    *,
    url: str,
    track: Any,
    identity: Mapping[str, Any],
    family: str,
    source: Mapping[str, Any],
    evidence_items: Sequence[Mapping[str, Any]],
    prior_evidence: Sequence[Mapping[str, Any]],
    report_id: str,
    now_iso: str,
    version: str,
) -> Candidate:
    bpm_val: Optional[float] = None
    key_val: str = ""
    labels: List[str] = []
    evidence_union: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for ev in list(prior_evidence) + list(evidence_items):
        if not isinstance(ev, Mapping):
            continue
        key = _text(ev.get("stable_evidence_id") or ev.get("evidence_id"))
        if key and key in seen_ids:
            continue
        if key:
            seen_ids.add(key)
        evidence_union.append(dict(ev))
    for ev in evidence_items:
        field = str(ev.get("field") or "")
        val = str(ev.get("normalized_value") or "").strip()
        if field == "bpm" and val:
            bpm_val = float(format_display_bpm(val))
        elif field == "key" and val:
            key_val = canonical_camelot(val) or key_val
    identifiers = [str(ev.get("evidence_id") or "") for ev in evidence_union if ev.get("evidence_id")]
    smeta: Dict[str, Any] = {
        "evidence_origin": "serper_import_r4",
        "serper_transport": "import_replay",
        "underlying_source_family": family,
        "underlying_domain": source.get("domain", ""),
        "domain_class": source.get("domain_class", ""),
        "serper_extract_version": SERPER_EXTRACT_VERSION,
        "evidence_url": url,
        "query": _text(evidence_items[0].get("query")) if evidence_items else "",
        "retrieved_utc": _text(evidence_items[0].get("retrieved_utc")) if evidence_items else "",
        "serper_evidence_id": identifiers[-1] if identifiers else "",
        "serper_evidence_ids": identifiers,
        "stable_evidence_id": _text(evidence_items[0].get("stable_evidence_id")) if evidence_items else "",
        "report_id": report_id,
        "imported_utc": now_iso,
        "matched_artist": _text(identity.get("artist")),
        "matched_title": _text(identity.get("title")),
        "matched_version": ",".join(identity.get("version_tokens") or []),
        "evidence": evidence_union,
        "local_duration_authoritative": True,
    }
    if bpm_val is not None:
        smeta["raw_bpm"] = evidence_items[0].get("raw_value", "")
    if key_val:
        smeta["raw_key"] = evidence_items[0].get("raw_value", "")
    return Candidate(
        provider=f"Serper:{family}",
        title=_text(identity.get("title")),
        artists=[_text(identity.get("artist"))] if _text(identity.get("artist")) else [],
        bpm=bpm_val,
        key=key_val or None,
        labels=labels,
        url=url,
        verification=WEB_EXACT_VERIFICATION,
        content_version=version,
        match_confidence="exact",
        source_family=family,
        created_utc=_text(evidence_items[0].get("retrieved_utc")) if evidence_items else now_iso,
        raw_source_genre=[],
        release_year=None,
        genre_evidence_kind="unknown_provenance",
        source_metadata=smeta,
    )


def _validate_item(
    item: Any,
    *,
    index: int,
    doc: Mapping[str, Any],
    config: Any,
    db: Database,
    durable_sources: Set[str],
    file_id_allowlist: Optional[Set[str]],
    now_iso: str,
) -> Dict[str, Any]:
    """Validate one report item without mutating anything. Returns a plan row."""
    base: Dict[str, Any] = {"index": index, "file_id": "", "field": "", "value": "", "accepted": False, "reason": ""}
    if not isinstance(item, Mapping):
        base["reason"] = "invalid_item_not_object"
        return base
    fid = _text(item.get("file_id"))
    base["file_id"] = fid
    field = _text(item.get("field")).lower()
    base["field"] = field
    if not fid:
        base["reason"] = "missing_file_id"
        return base
    if file_id_allowlist is not None and fid not in file_id_allowlist:
        base["reason"] = "file_id_not_requested"
        return base
    payload_hash = _text(item.get("payload_sha256") or item.get("evidence_sha256"))
    if payload_hash:
        if not _HEX64_RE.fullmatch(payload_hash) or payload_hash.lower() != _item_payload_digest(item):
            base["reason"] = "evidence_payload_hash_mismatch_tampering"
            return base
    decl_sha = _text(item.get("evidence_id"))
    computed_stable = stable_evidence_id(item)
    if decl_sha:
        if not _SAFE_ID_RE.fullmatch(decl_sha):
            base["reason"] = "invalid_evidence_id"
            return base
        if _HEX32_RE.fullmatch(decl_sha) and decl_sha.lower() != computed_stable:
            base["reason"] = "evidence_id_mismatch_tampering"
            return base
        if _HEX64_RE.fullmatch(decl_sha):
            acceptable = {
                _item_payload_digest(item),
                _sha256({
                    "file_id": fid, "field": field, "value": _text(item.get("value")),
                    "source_url": _text(item.get("source_url") or item.get("url")),
                }),
            }
            if decl_sha.lower() not in acceptable:
                base["reason"] = "evidence_id_mismatch_tampering"
                return base
    evidence_id = decl_sha or computed_stable
    base["evidence_id"] = evidence_id
    base["stable_evidence_id"] = computed_stable
    if field not in IMPORT_FIELDS:
        base["reason"] = "unsupported_import_field"
        return base
    if not _text(item.get("value")):
        base["reason"] = "missing_value"
        return base
    value = _normalize_value(field, item.get("value"))
    if not value:
        base["reason"] = "invalid_field_value"
        return base
    base["value"] = value
    retrieved = _text(item.get("retrieved_utc"))
    if not retrieved or not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", retrieved):
        base["reason"] = "missing_or_invalid_retrieved_utc"
        return base
    url = _text(item.get("source_url") or item.get("url"))
    if not url:
        base["reason"] = "missing_source_url"
        return base
    source = classify_source(url)
    if not source.get("safe"):
        base["reason"] = f"unsafe_source_url:{source.get('safe_error') or 'invalid'}"
        return base
    declared_family = _text(item.get("source_family") or item.get("provider"))
    family = canonical_provider_family(declared_family)
    if not family or family not in SERPER_DISCOVERED_FAMILIES:
        base["reason"] = "unsupported_provenance_family"
        return base
    if family not in durable_sources:
        base["reason"] = "unsupported_provenance_not_cleared"
        return base
    if not is_provider_field_permitted(family, field):
        base["reason"] = f"field_not_permitted_for_source:{field}"
        return base
    if str(source.get("source_family") or "") != family:
        base["reason"] = "provenance_source_mismatch"
        return base
    base["source_family"] = family
    base["source_url"] = url
    base["source"] = dict(source)
    base["raw_value"] = _text(item.get("value"))[:120]
    base["query"] = _text(item.get("query"))
    q_bad = _safe_query(base["query"], forbidden=[
        str(getattr(config, "sheet_id", "") or ""),
        str(getattr(config, "source_folder_id", "") or ""),
        str(getattr(config, "vault_folder_id", "") or ""),
        str(config.get("SERPER_API_KEY", "") or "") if hasattr(config, "get") else "",
        fid,
    ])
    if q_bad:
        base["reason"] = q_bad
        return base
    base["retrieved_utc"] = retrieved
    # Identity evidence is mandatory and must match the exact target track.
    ident_block = item.get("recording_identity") if isinstance(item.get("recording_identity"), Mapping) else {}
    verified = item.get("identity_verified")
    if verified is None:
        verified = ident_block.get("identity_verified", ident_block.get("verified"))
    match_reason = _text(
        item.get("match_reason")
        or ident_block.get("match_reason")
        or item.get("verification")
    )
    if verified is not True:
        base["reason"] = "identity_not_verified"
        return base
    if match_reason not in ACCEPTED_IDENTITY_REASONS:
        base["reason"] = "unsupported_identity_match_reason"
        return base
    base["match_reason"] = match_reason
    track = db.get_track(fid)
    if track is None:
        base["reason"] = "file_id_not_in_snapshot"
        return base
    meta = getattr(track, "metadata", None)
    if meta is None or not _text(meta.artist) or not _text(meta.title):
        base["reason"] = "target_identity_missing"
        return base
    identity = canonical_identity(meta.artist, meta.title)
    base["identity"] = identity
    base["track"] = track
    id_base = _text(ident_block.get("base_norm") or item.get("base_norm") or ident_block.get("base_title"))
    if not id_base:
        base["reason"] = "identity_evidence_missing_base_title"
        return base
    id_primary = _text(ident_block.get("primary_artist_norm") or item.get("primary_artist_norm"))
    if not id_primary:
        base["reason"] = "identity_evidence_missing_primary_artist"
        return base
    if _compact(id_base) != _compact(identity.get("base_norm")):
        base["reason"] = "identity_base_title_mismatch"
        return base
    if _compact(id_primary) != _compact(identity.get("primary_artist_norm")):
        base["reason"] = "identity_primary_artist_mismatch"
        return base
    if "version_tokens" in ident_block and ident_block.get("version_tokens") is not None:
        given_tokens = [str(t) for t in (ident_block.get("version_tokens") or [])]
        if sorted(given_tokens) != sorted(str(t) for t in (identity.get("version_tokens") or [])):
            base["reason"] = "identity_version_mismatch"
            return base
    if "remixer_norm" in ident_block and ident_block.get("remixer_norm") is not None:
        if _compact(ident_block.get("remixer_norm")) != _compact(identity.get("remixer_norm")):
            base["reason"] = "identity_remixer_mismatch"
            return base
    item_version = _text(item.get("content_version"))
    track_version = _text(getattr(meta, "version", ""))
    if item_version and track_version and item_version != track_version:
        base["reason"] = "stale_content_version"
        return base
    base["content_version"] = track_version or item_version
    # Existing candidate/evidence and lock checks (preview uses the same read-only view).
    existing = db.get_candidates(fid)
    existing_info = _evidence_exists_in_candidates(existing)
    if evidence_id in existing_info["all_ids"] or computed_stable in existing_info["all_ids"]:
        base["already_imported"] = True
    for cand in existing:
        if str(cand.url or "").strip().lower() == url.lower():
            ex_ver = _text(cand.content_version)
            if track_version and ex_ver and ex_ver != track_version:
                base["reason"] = "stale_existing_candidate_version"
                return base
    lock = None
    with db._get_connection() as conn:
        lock_row = conn.execute(
            "SELECT value FROM manual_field_locks WHERE file_id = ? AND field_name = ?",
            (fid, field),
        ).fetchone()
        if lock_row is not None:
            lock = dict(lock_row)
        decision = conn.execute(
            "SELECT state, value, reason FROM field_decisions WHERE file_id = ? AND field_name = ?",
            (fid, field),
        ).fetchone()
        decision_d = dict(decision) if decision is not None else None
    if lock is not None:
        base["reason"] = "durable_manual_field_lock"
        return base
    if decision_d:
        state = _text(decision_d.get("state")).upper()
        reason = _text(decision_d.get("reason"))
        dur_val = _normalize_value(field, decision_d.get("value")) or _text(decision_d.get("value"))
        if state in PROTECTED_DECISION_STATES:
            base["reason"] = "protected_durable_decision"
            return base
        if dur_val and dur_val != value:
            base["reason"] = "existing_durable_value_conflict"
            return base
        if dur_val and dur_val == value:
            base["already_durable"] = True
    base["accepted"] = True
    return base


def _run_planner_and_routing(
    db: Database,
    config: Any,
    target_ids: Sequence[str],
) -> Dict[str, Any]:
    loaded = load_authority_records(db, config, scope="all")
    records_by_id = {
        str(record.get("file_id")): record for record in (loaded.get("tracks") or [])
    }
    planner_tracks: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        fields = record.get("fields") or {}
        planner_tracks.append(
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
    plan = build_sheet_plan(planner_tracks)
    target_set = {str(fid) for fid in target_ids}
    target_proposals = [
        dict(p) for p in (plan.get("proposals") or []) if str(p.get("file_id")) in target_set
    ]
    routing: Dict[str, Any] = {}
    parent_ready = 0
    for fid in sorted(target_set):
        record = records_by_id.get(fid)
        if record is None:
            routing[fid] = {"present_in_authority": False, "parent_routing_eligible": False}
            continue
        authority = track_authority(record)
        routing[fid] = {
            "present_in_authority": True,
            "parent_routing_eligible": bool(authority.get("parent_routing_eligible")),
            "sheet_eligible_fields": list(authority.get("sheet_eligible_fields") or []),
            "core_complete": bool(authority.get("core_complete")),
            "movement_completed": bool(authority.get("movement_completed")),
        }
        if authority.get("parent_routing_eligible"):
            parent_ready += 1
    return {
        "planner_tracks_considered": int((plan.get("counts") or {}).get("tracks") or 0),
        "planner_writes_full": int(plan.get("writes") or 0),
        "planner_tracks_with_writes_full": int(plan.get("tracks_with_writes") or 0),
        "planner_plan_sha256": str(plan.get("plan_sha256") or ""),
        "target_proposals": target_proposals,
        "target_write_proposals": sum(1 for p in target_proposals if p.get("outcome") == "write"),
        "target_hold_proposals": sum(1 for p in target_proposals if p.get("outcome") == "hold"),
        "parent_route_readiness": routing,
        "parent_routing_eligible_tracks": parent_ready,
        "planner_sheet_writes_executed": 0,
        "movement_completed": 0,
    }


def _execute_plan(
    db: Database,
    config: Any,
    *,
    report_id: str,
    accepted_rows: Sequence[Mapping[str, Any]],
    now_iso: str,
) -> Dict[str, Any]:
    """Write candidates and durable decisions inside one SQLite transaction."""
    counts = {
        "candidate_groups_written": 0,
        "candidate_groups_already_imported": 0,
        "durable_decisions_written": 0,
        "durable_decisions_already_present": 0,
        "resolver_rejected": 0,
        "write_errors": 0,
    }
    rows_by_file: Dict[str, List[Mapping[str, Any]]] = {}
    for row in accepted_rows:
        rows_by_file.setdefault(str(row["file_id"]), []).append(row)
    plans_by_file: Dict[str, Dict[str, Any]] = {}
    with db._get_connection() as conn:
        for fid, rows in rows_by_file.items():
            track = rows[0]["track"]
            meta = track.metadata
            version = _text(getattr(meta, "version", ""))
            existing = db.get_candidates(fid)
            existing_info = _evidence_exists_in_candidates(existing)
            identity = rows[0]["identity"]
            # Group only new evidence by validated source URL.
            groups: Dict[str, List[Mapping[str, Any]]] = {}
            for row in rows:
                if row.get("already_imported"):
                    counts["candidate_groups_already_imported"] += 1
                    continue
                url_key = str(row["source_url"])
                groups.setdefault(url_key, []).append(row)
            incoming_candidates: List[Candidate] = []
            for url_key, group_rows in groups.items():
                first = group_rows[0]
                clean_evidence = [
                    _sanitize_evidence_record(
                        {
                            "field": r["field"],
                            "value": r["raw_value"],
                            "source_url": r["source_url"],
                            "query": r["query"],
                            "retrieved_utc": r["retrieved_utc"],
                        },
                        family=r["source_family"],
                        value=r["value"],
                        report_id=report_id,
                        evidence_id=r["evidence_id"],
                        stable_id=r["stable_evidence_id"],
                        match_reason=r["match_reason"],
                    )
                    for r in group_rows
                ]
                prior_ev = existing_info["evidence_by_url"].get(url_key) or []
                candidate = _build_candidate_for_url(
                    url=url_key,
                    track=track,
                    identity=identity,
                    family=first["source_family"],
                    source=first["source"],
                    evidence_items=clean_evidence,
                    prior_evidence=prior_ev,
                    report_id=report_id,
                    now_iso=now_iso,
                    version=version,
                )
                incoming_candidates.append(candidate)
                counts["candidate_groups_written"] += 1
            if incoming_candidates:
                db._merge_candidates_conn(conn, fid, version, incoming_candidates, now_iso)
            # Resolve over the merged active candidate rows using the canonical proposal/decision.
            merged_candidates = [
                db._row_to_candidate(r)
                for r in db._select_candidate_rows_conn(conn, fid, include_stale=False)
            ]
            proposal = build_track_proposal(meta, merged_candidates, file_id=fid)
            for row in rows:
                field = row["field"]
                value = row["value"]
                if row.get("already_imported") and row.get("already_durable"):
                    counts["durable_decisions_already_present"] += 1
                    continue
                proposal_value = format_display_bpm(proposal.get(field)) if field == "bpm" else canonical_camelot(proposal.get(field))
                level, reason = field_decision(merged_candidates, field, proposal)
                if level not in ("HIGH", "MEDIUM") or not proposal_value or proposal_value != value:
                    counts["resolver_rejected"] += 1
                    row["resolver_outcome"] = "held"
                    row["resolver_reason"] = reason or "proposal_mismatch"
                    continue
                if row.get("already_durable"):
                    counts["durable_decisions_already_present"] += 1
                    row["resolver_outcome"] = "accepted_already_durable"
                    continue
                # Re-check locks inside the transaction to avoid a race overwriting a manual lock.
                lock = conn.execute(
                    "SELECT value FROM manual_field_locks WHERE file_id = ? AND field_name = ?",
                    (fid, field),
                ).fetchone()
                existing_dec = conn.execute(
                    "SELECT state, value, reason FROM field_decisions WHERE file_id = ? AND field_name = ?",
                    (fid, field),
                ).fetchone()
                if lock is not None:
                    row["resolver_outcome"] = "blocked_lock"
                    continue
                if existing_dec is not None:
                    ex_state = _text(existing_dec["state"]).upper()
                    ex_val = _normalize_value(field, existing_dec["value"]) or _text(existing_dec["value"])
                    if ex_state in PROTECTED_DECISION_STATES or (ex_val and ex_val != value):
                        row["resolver_outcome"] = "blocked_existing_decision"
                        continue
                conn.execute(
                    "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
                    "VALUES (?, ?, ?, ?, 'ACCEPTED', ?, ?) "
                    "ON CONFLICT(file_id, field_name) DO UPDATE SET "
                    "value=excluded.value, level=excluded.level, state=excluded.state, "
                    "reason=excluded.reason, updated_utc=excluded.updated_utc",
                    (
                        fid,
                        field,
                        value,
                        level,
                        f"{IMPORTED_REASON_PREFIX}{report_id}:{row['evidence_id']}"[:300],
                        now_iso,
                    ),
                )
                counts["durable_decisions_written"] += 1
                row["resolver_outcome"] = "accepted_written"
                row["resolver_confidence"] = level
                row["resolver_reason"] = reason
            plans_by_file[fid] = {
                "candidates_active": len(merged_candidates),
                "candidate_groups_written": len(incoming_candidates),
            }
    return {"counts": counts, "files": plans_by_file}


def import_serper_evidence(
    config: Any,
    *,
    report_path: pathlib.Path | str,
    snapshot_path: pathlib.Path | str,
    file_ids: Optional[Sequence[str]] = None,
    apply: bool = False,
    confirm_sha256: str = "",
) -> Dict[str, Any]:
    """Validate and preview/apply one approved evidence report against an isolated snapshot."""
    snap_path = pathlib.Path(snapshot_path).expanduser().resolve()
    prod_path = pathlib.Path(str(getattr(config, "db_path", "") or "")).expanduser().resolve()
    result: Dict[str, Any] = {
        "version": IMPORT_VERSION,
        "mode": "apply" if apply else "preview",
        "status": "rejected",
        "report_path": str(pathlib.Path(report_path)),
        "snapshot_path": str(snap_path),
        "production_mutation": False,
        "network_calls": 0,
        "sheet_writes": 0,
        "drive_moves": 0,
        "ai_calls": 0,
        "acoustic_calls": 0,
        "raw_response_cached": False,
        "snippets_stored": False,
        "confirm_sha256_required": True,
        "rejected": [],
        "accepted": [],
        "counts": {},
        "planner": {},
    }
    if snap_path == prod_path:
        result["error"] = "refusing to open the production/config database; pass an isolated snapshot with --db"
        return result
    if not snap_path.is_file():
        result["error"] = "isolated snapshot database not found"
        return result
    report_p = pathlib.Path(report_path)
    if not report_p.is_file():
        result["error"] = "evidence report file not found"
        return result
    try:
        raw_doc = json.loads(report_p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result["error"] = f"evidence report is not valid JSON: {type(exc).__name__}"
        return result
    if not isinstance(raw_doc, Mapping):
        result["error"] = "evidence report must be a JSON object"
        return result
    doc = dict(raw_doc)
    declared_report_hash = _text(doc.get("report_sha256") or doc.get("manifest_sha256"))
    computed_report_hash = _report_digest(doc)
    result["report_digest"] = computed_report_hash
    if declared_report_hash:
        if not _HEX64_RE.fullmatch(declared_report_hash) or declared_report_hash.lower() != computed_report_hash:
            result["error"] = "report digest mismatch (tampering or incomplete report)"
            result["rejected"].append({"reason": "report_digest_mismatch_tampering"})
            return result
    doc_version = _text(doc.get("version") or doc.get("schema"))
    if doc_version and doc_version not in (IMPORT_VERSION, "serper_evidence_import_v1", "v2.2.10_r4"):
        result["error"] = "unsupported report schema version"
        result["rejected"].append({"reason": "unsupported_report_version"})
        return result
    doc_mode = _text(doc.get("mode"))
    if doc_mode and doc_mode not in (REPORT_MODE, "serper_evidence_import", "preview", "apply"):
        result["error"] = "unsupported report mode"
        result["rejected"].append({"reason": "unsupported_report_mode"})
        return result
    report_id = _text(doc.get("report_id") or doc.get("id"))
    if not report_id or not _SAFE_ID_RE.fullmatch(report_id):
        result["error"] = "report_id is required and must be a stable ID"
        result["rejected"].append({"reason": "missing_or_invalid_report_id"})
        return result
    items = doc.get("items")
    if not isinstance(items, list):
        result["error"] = "report items must be a list"
        result["rejected"].append({"reason": "invalid_items"})
        return result
    if apply and (not _text(confirm_sha256) or _text(confirm_sha256).lower() != computed_report_hash.lower()):
        result["error"] = "apply requires --confirm-sha256 equal to the preview report_digest"
        result["rejected"].append({"reason": "confirmation_digest_mismatch"})
        return result
    result["report_id"] = report_id
    result["counts_basis"] = "applied_snapshot" if apply else "preview_prediction_on_disposable_copy"
    allow = {str(x).strip() for x in (file_ids or []) if str(x).strip()} or None
    durable_sources = set(_durable_sources(config))
    now_iso = _utc_now()
    # Preview must not modify the real snapshot: read-only DB plus a disposable copy for the
    # predicted write/planner evaluation. Apply opens the isolated snapshot read/write once.
    with tempfile.TemporaryDirectory(prefix="musicvault-serper-import-") as tmpdir:
        eval_path = snap_path
        if not apply:
            eval_path = pathlib.Path(tmpdir) / "snapshot.copy.sqlite"
            src_conn = sqlite3.connect(f"{snap_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
            dst_conn = sqlite3.connect(str(eval_path), timeout=30.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()
                src_conn.close()
            db = Database(eval_path, initialize=False, read_only=False)
        else:
            db = Database(snap_path, initialize=False, read_only=False)
        # Validate against the live snapshot view (for preview, eval copy is identical pre-write).
        read_db = db
        accepted_rows: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        for idx, item in enumerate(items):
            row = _validate_item(
                item,
                index=idx,
                doc=doc,
                config=config,
                db=read_db,
                durable_sources=durable_sources,
                file_id_allowlist=allow,
                now_iso=now_iso,
            )
            if not row.get("accepted"):
                rejected.append(
                    {
                        "index": idx,
                        "file_id": row.get("file_id", ""),
                        "field": row.get("field", ""),
                        "evidence_id": row.get("evidence_id", ""),
                        "reason": row.get("reason", "rejected"),
                    }
                )
                continue
            accepted_rows.append(row)
        # Count duplicate evidence IDs within the same report as already imported after the first.
        seen_ev: Set[str] = set()
        deduped_rows: List[Dict[str, Any]] = []
        for row in accepted_rows:
            key = str(row.get("evidence_id") or "")
            if key and key in seen_ev:
                row = dict(row)
                row["already_imported"] = True
            if key:
                seen_ev.add(key)
            deduped_rows.append(row)
        accepted_rows = deduped_rows
        target_ids = sorted({str(r["file_id"]) for r in accepted_rows})
        try:
            exec_result = {"counts": {}, "files": {}} if not accepted_rows else _execute_plan(
                db, config, report_id=report_id, accepted_rows=accepted_rows, now_iso=now_iso
            )
        except Exception as exc:  # rollback is performed by the connection context manager
            result["error"] = f"transaction_failed_rolled_back:{type(exc).__name__}"
            result["status"] = "rejected"
            result["snapshot_mutated"] = False
            result["production_mutation"] = False
            result["rejected"] = rejected + [{"reason": "transaction_failed_rolled_back"}]
            return result
        if apply and accepted_rows:
            # Connection context manager committed; make the planner read fresh committed data.
            pass
        planner = _run_planner_and_routing(db, config, target_ids)
        # Summaries exclude raw snippets and unneeded raw values.
        accepted_summary = [
            {
                "index": r["index"],
                "file_id": r["file_id"],
                "field": r["field"],
                "value": r["value"],
                "source_family": r["source_family"],
                "source_url": r["source_url"],
                "evidence_id": r["evidence_id"],
                "stable_evidence_id": r["stable_evidence_id"],
                "already_imported": bool(r.get("already_imported")),
                "resolver_outcome": r.get("resolver_outcome", "preview_planned" if not apply else ""),
                "resolver_confidence": r.get("resolver_confidence", ""),
                "resolver_reason": r.get("resolver_reason", ""),
            }
            for r in accepted_rows
        ]
        result["accepted"] = accepted_summary
        result["rejected"] = rejected
        result["planner"] = planner
        counts = dict(exec_result.get("counts") or {})
        counts.update(
            {
                "report_items": len(items),
                "validated_items": len(accepted_rows),
                "rejected_items": len(rejected),
                "already_imported_items": sum(1 for r in accepted_rows if r.get("already_imported")),
                "candidate_groups_written": int(counts.get("candidate_groups_written", 0)),
                "durable_decisions_written": int(counts.get("durable_decisions_written", 0)),
                "durable_decisions_existing": int(counts.get("durable_decisions_already_present", 0)),
                "resolver_rejected": int(counts.get("resolver_rejected", 0)),
                "target_tracks": len(target_ids),
                # Planner/resolver counts are taken from the real loaded authority/planner in the
                # disposable preview or the applied snapshot, never invented.
                "accepted_fields_in_authority": sum(
                    1
                    for fid in target_ids
                    for fname in ("bpm", "key")
                    if any(
                        p.get("file_id") == fid and p.get("field") == fname and p.get("outcome") in ("write", "none")
                        and p.get("proposed_value")
                        for p in (planner.get("target_proposals") or [])
                    )
                ),
                "sheet_plan_ready_fields": int(planner.get("target_write_proposals") or 0),
                "sheet_plan_held_fields": int(planner.get("target_hold_proposals") or 0),
                "parent_routing_eligible_tracks": int(planner.get("parent_routing_eligible_tracks") or 0),
                "preview_does_not_mutate_snapshot": not apply,
                "raw_snippets_stored": 0,
            }
        )
        result["counts"] = counts
        result["tracks"] = {
            fid: {
                "candidate_groups_written": int((exec_result.get("files") or {}).get(fid, {}).get("candidate_groups_written", 0)),
                "candidates_active_after": int((exec_result.get("files") or {}).get(fid, {}).get("candidates_active", 0)),
                "parent_routing_eligible": bool((planner.get("parent_route_readiness") or {}).get(fid, {}).get("parent_routing_eligible")),
            }
            for fid in target_ids
        }
        if not apply:
            result["status"] = "preview_with_rejections" if rejected else "preview"
            result["snapshot_mutated"] = False
        elif rejected and not accepted_rows:
            result["status"] = "rejected"
            result["snapshot_mutated"] = False
        else:
            result["status"] = "applied_with_rejections" if rejected else "applied"
            result["snapshot_mutated"] = bool(accepted_rows and any(
                not r.get("already_imported") for r in accepted_rows
            ))
        result["integrity_rejected"] = sum(
            1
            for r in rejected
            if "tampering" in str(r.get("reason") or "") or "hash_mismatch" in str(r.get("reason") or "")
        )
        result["limitations"] = [
            "Local import only: no Sheet write, Drive move, AI call, acoustic scan or network call.",
            "A report digest confirms the exact supplied report bytes were approved; it is not a source permission grant.",
            "Preview evaluates writes on a disposable copy and never changes the supplied isolated snapshot.",
            "Parent-route readiness is reported from the existing authority contract; import never auto-releases or moves files.",
        ]
    return result
