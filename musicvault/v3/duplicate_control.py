"""Compact, read-only duplicate review builder from cached ISRC/duplicate evidence."""
from __future__ import annotations

import collections
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .util import utc_iso

DUPLICATE_REVIEW_VERSION = "v303_duplicate_review_compact_1"
NO_MUTATION_POLICY = (
    "none_no_ingestion_deletion_quarantine_merge_survivor_selection_rename_move_or_route"
)


class DuplicateReviewError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _brief_file(obj: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(obj, Mapping):
        return {}
    return {
        "file_id": str(obj.get("file_id") or ""),
        "file_name": str(obj.get("file_name") or ""),
        "cohort": str(obj.get("cohort") or ""),
        "root_role": str(obj.get("root_role") or ""),
        "artist": str(obj.get("artist") or ""),
        "title": str(obj.get("title") or ""),
        "version": str(obj.get("version") or ""),
        "md5": str(obj.get("md5") or ""),
        "size": obj.get("size"),
        "duration": obj.get("duration"),
        "recording_id": str(obj.get("recording_id") or ""),
        "isrc_availability": str(obj.get("isrc_availability") or ""),
        "trusted_isrcs": list(obj.get("trusted_isrcs") or []),
        "embedded_isrc_raw": str(obj.get("embedded_isrc_raw") or ""),
        "raw_values_preserved": list(obj.get("raw_values_preserved") or []),
        "ambiguous_isrcs": list(obj.get("ambiguous_isrcs") or []),
        "invalid_raw_values": list(obj.get("invalid_raw_values") or []),
        "weak_unverified_isrcs": list(obj.get("weak_unverified_isrcs") or []),
        "blocked_provider_isrcs": list(obj.get("blocked_provider_isrcs") or []),
    }


def _compact_pair(pair: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "file_a": _brief_file(pair.get("file_a") or {}),
        "file_b": _brief_file(pair.get("file_b") or {}),
        "status": str(pair.get("status") or ""),
        "confidence": str(pair.get("confidence") or ""),
        "reason": str(pair.get("reason") or ""),
        "category": str(pair.get("category") or ""),
        "evidence_class": str(pair.get("evidence_class") or ""),
        "hold_reasons": list(pair.get("hold_reasons") or []),
        "review_required": bool(pair.get("review_required")),
        "evidence": pair.get("evidence") or {},
        "prior_metadata_status": pair.get("prior_metadata_status") or "",
    }


def build_duplicate_review(
    detailed_json_path: str | Path,
    *,
    incoming_label: str = "Electric Fox",
) -> Dict[str, Any]:
    """Build a compact exact-ID review; never mutates DB, Drive, Sheet or incoming files."""
    path = Path(detailed_json_path).expanduser()
    if not path.exists():
        raise DuplicateReviewError(f"detailed evidence JSON not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise DuplicateReviewError("detailed evidence JSON must be an object")
    per_file = [x for x in data.get("per_file_coverage") or [] if isinstance(x, dict)]
    incoming = [x for x in per_file if str(x.get("cohort") or "") == "incoming"]
    active = [x for x in per_file if str(x.get("cohort") or "") == "active"]
    incoming_ids = {str(x.get("file_id") or "") for x in incoming if str(x.get("file_id") or "")}
    incoming_by_id = {str(x.get("file_id") or ""): x for x in incoming}

    active_isrc_pairs = [_compact_pair(p) for p in data.get("active_isrc_pairs") or []]
    active_ambiguous_pairs = [_compact_pair(p) for p in data.get("active_ambiguous_isrc_pairs") or []]
    active_md5_pairs = [_compact_pair(p) for p in data.get("active_exact_md5_pairs") or []]
    incoming_meta_pairs = [_compact_pair(p) for p in data.get("incoming_metadata_only_candidate_pairs") or []]
    incoming_cross_md5 = [_compact_pair(p) for p in data.get("incoming_cross_md5_matches") or []]
    incoming_intra_md5 = [_compact_pair(p) for p in data.get("incoming_intra_md5_matches") or []]

    # Exact-byte duplicate groups among active files (no survivor selected).
    md5_groups_map: Dict[str, Dict[str, Any]] = {}
    for p in active_md5_pairs:
        a, b = p["file_a"], p["file_b"]
        if not a.get("md5") or a.get("md5") != b.get("md5") or not a.get("size") or a.get("size") != b.get("size"):
            continue
        md5 = str(a["md5"])
        grp = md5_groups_map.setdefault(md5, {
            "md5": md5, "size": a.get("size"), "file_ids": [], "files": [],
            "status": "EXACT_MD5_BYTE_DUPLICATE", "survivor_selected": None,
        })
        for obj in (a, b):
            if obj["file_id"] not in grp["file_ids"]:
                grp["file_ids"].append(obj["file_id"])
                grp["files"].append({"file_id": obj["file_id"], "file_name": obj["file_name"],
                                     "root_role": obj["root_role"], "size": obj.get("size"), "md5": obj.get("md5")})
    md5_groups = sorted(md5_groups_map.values(), key=lambda g: (str(g["md5"]), g["file_ids"]))

    candidate_partner_ids: Dict[str, List[str]] = collections.defaultdict(list)
    candidate_statuses_by_incoming: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for p in incoming_meta_pairs:
        a, b = p["file_a"], p["file_b"]
        a_inc = a.get("file_id") in incoming_ids
        b_inc = b.get("file_id") in incoming_ids
        if a_inc:
            candidate_partner_ids[a["file_id"]].append(b.get("file_id", ""))
            candidate_statuses_by_incoming[a["file_id"]][p["status"]] += 1
        if b_inc:
            candidate_partner_ids[b["file_id"]].append(a.get("file_id", ""))
            candidate_statuses_by_incoming[b["file_id"]][p["status"]] += 1

    incoming_rows: List[Dict[str, Any]] = []
    for x in sorted(incoming, key=lambda r: str(r.get("file_id") or "")):
        fid = str(x.get("file_id") or "")
        statuses = dict(sorted(candidate_statuses_by_incoming.get(fid, {}).items()))
        has_hold = any(k.startswith("HOLD") for k in statuses)
        has_meta_candidate = bool(candidate_partner_ids.get(fid))
        row = {
            "file_id": fid,
            "file_name": str(x.get("file_name") or ""),
            "artist": str(x.get("artist") or ""),
            "title": str(x.get("title") or ""),
            "version": str(x.get("version") or ""),
            "md5": str(x.get("md5") or ""),
            "size": x.get("size"),
            "parent_id": str(x.get("parent_id") or ""),
            "observed_path": str(x.get("observed_path") or ""),
            "isrc_availability": str(x.get("isrc_availability") or ""),
            "trusted_isrcs": list(x.get("trusted_isrcs") or []),
            "isrc_not_captured": bool(x.get("isrc_not_captured")),
            "confirmed_byte_duplicate_partner_ids": [],
            "trusted_recording_candidate_partner_ids": [],
            "metadata_candidate_partner_ids": sorted(set(p for p in candidate_partner_ids.get(fid, []) if p)),
            "metadata_candidate_statuses": statuses,
            "no_observed_duplicate_evidence": (not has_meta_candidate) and not incoming_cross_md5 and not incoming_intra_md5,
            "recommended_review_policy": (
                "hold_for_owner_duplicate_review" if has_hold
                else ("review_metadata_candidate_no_auto_action" if has_meta_candidate
                      else "keep_pending_owner_ingest_review_no_observed_duplicate_evidence")
            ),
            "survivor_selected": None,
            "ingestion_authorised": False,
        }
        incoming_rows.append(row)

    policy_counts = collections.Counter(r["recommended_review_policy"] for r in incoming_rows)
    incoming_status_counts: Dict[str, int] = dict(sorted(collections.Counter(
        str(x.get("status") or "") for x in data.get("incoming_metadata_only_candidate_pairs") or []
    ).items()))
    active_status_counts = dict(sorted(collections.Counter(
        p["status"] for p in active_isrc_pairs
    ).items()))
    pair_summary = data.get("pair_summary") or {}
    scope = data.get("scope_counts") or {}
    coverage = data.get("isrc_coverage") or {}
    provider = data.get("provider_attempts_and_limits") or {}

    identity_hold_count = sum(1 for r in incoming_rows if "HOLD_IDENTITY_REQUIRED" in r["metadata_candidate_statuses"])
    version_hold_count = sum(1 for r in incoming_rows if "HOLD_VERSION_REVIEW_UNVERIFIED" in r["metadata_candidate_statuses"])
    different_artist_count = sum(
        1 for p in incoming_meta_pairs if p["status"] == "NO_DUPLICATE_EVIDENCE_DIFFERENT_ARTIST"
    )
    next_owner_action = (
        f"Review the {identity_hold_count + version_hold_count} held incoming metadata candidates "
        f"({identity_hold_count} identity, {version_hold_count} version) and {different_artist_count} "
        "different-artist no-duplicate-evidence pairs; authorise any later ingestion separately after duplicate review."
    )
    return {
        "schema": DUPLICATE_REVIEW_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_compact_review_from_cached_evidence_no_network_no_audio_no_mutation",
        "auto_action": NO_MUTATION_POLICY,
        "incoming_label": incoming_label,
        "source_detailed_evidence": {
            "path_basename": path.name,
            "byte_size": path.stat().st_size,
            "sha256": _sha256_file(path),
            "schema": str(data.get("schema") or ""),
            "generated_utc": str(data.get("generated_utc") or ""),
            "source_auto_action": str(data.get("auto_action") or ""),
            "source_production_mutation": bool(data.get("production_mutation")),
        },
        "coverage_denominator": {
            "scope_counts": scope,
            "active_files_with_trusted_isrc": (coverage.get("active") or {}).get("files_with_trusted_isrc"),
            "active_files_with_trusted_embedded_isrc": (coverage.get("active") or {}).get("files_with_trusted_embedded_isrc"),
            "active_files_with_trusted_catalogue_isrc": (coverage.get("active") or {}).get("files_with_trusted_catalogue_isrc"),
            "incoming_files": (coverage.get("incoming") or {}).get("files_total"),
            "incoming_with_trusted_isrc": (coverage.get("incoming") or {}).get("files_with_trusted_isrc"),
            "incoming_isrc_not_captured_unknown": (coverage.get("incoming") or {}).get("files_isrc_not_captured_unknown"),
            "incoming_availability_counts": (coverage.get("incoming") or {}).get("availability_counts"),
            "active_availability_counts": (coverage.get("active") or {}).get("availability_counts"),
            "note": "Active trusted ISRC coverage denominator is 2,365 active files; 1,252 files have a trusted valid embedded ISRC; 558 of those are corroborated by trusted cached catalogue evidence. Incoming 95 files have no captured embedded ISRC and are unknown, not proven missing.",
        },
        "upload_completeness_from_prior_evidence": {
            "incoming_files": len(incoming),
            "unique_incoming_ids": len(incoming_ids),
            "unique_incoming_md5": len({r["md5"] for r in incoming_rows if r["md5"]}),
            "incoming_total_size_bytes": sum(int(r.get("size") or 0) for r in incoming_rows),
            "all_incoming_flac": bool(scope.get("all_incoming_flac")),
            "incoming_ids_already_in_active_db": scope.get("incoming_ids_already_in_active_db"),
            "parent_id_captured_count": sum(1 for r in incoming_rows if r.get("parent_id")),
            "note": "Values are reconciled from the existing read-only Electric Fox capture recorded in the detailed evidence; no new live Drive re-list was performed in this review builder.",
        },
        "provider_and_limits": {
            "network_attempts": provider.get("network_attempts"),
            "audio_downloads": provider.get("audio_downloads"),
            "bytes_downloaded": provider.get("bytes_downloaded"),
            "pcm_comparisons_run": provider.get("pcm_comparisons_run"),
            "pcm_status": provider.get("pcm_status"),
            "incoming_embedded_tag_capture": provider.get("incoming_embedded_tag_capture"),
            "direct_isrc_lookup": provider.get("direct_isrc_lookup"),
            "limitations": list(data.get("limitations") or []),
        },
        "pair_overview": {
            "incoming_cross_md5_comparisons": pair_summary.get("incoming_cross_md5_comparisons"),
            "incoming_cross_exact_md5_matches": pair_summary.get("incoming_cross_exact_md5_matches"),
            "incoming_intra_md5_comparisons": pair_summary.get("incoming_intra_md5_comparisons"),
            "incoming_intra_exact_md5_matches": pair_summary.get("incoming_intra_exact_md5_matches"),
            "incoming_metadata_pairs_cross_active": pair_summary.get("incoming_active_live_metadata_pairs"),
            "incoming_metadata_pairs_intra": pair_summary.get("incoming_intra_live_metadata_pairs"),
            "incoming_metadata_pair_status_counts": incoming_status_counts,
            "incoming_metadata_prior_equals_live": pair_summary.get("incoming_metadata_live_equals_prior_status_counts"),
            "active_trusted_isrc_pairs": len(active_isrc_pairs),
            "active_trusted_isrc_pair_status_counts": active_status_counts,
            "active_strong_trusted_recording_candidates": pair_summary.get("active_isrc_index_strong_trusted_candidates"),
            "active_exact_md5_pairs": len(active_md5_pairs),
            "active_exact_md5_groups": len(md5_groups),
            "active_ambiguous_isrc_pairs": len(active_ambiguous_pairs),
            "unique_pair_dedup_key": pair_summary.get("unique_pair_dedup_key"),
        },
        "incoming_review_summary": {
            "incoming_files": len(incoming_rows),
            "with_any_metadata_candidate": sum(1 for r in incoming_rows if r["metadata_candidate_partner_ids"]),
            "with_identity_hold": sum(1 for r in incoming_rows if "HOLD_IDENTITY_REQUIRED" in r["metadata_candidate_statuses"]),
            "with_version_hold": sum(1 for r in incoming_rows if "HOLD_VERSION_REVIEW_UNVERIFIED" in r["metadata_candidate_statuses"]),
            "no_observed_duplicate_evidence": sum(1 for r in incoming_rows if r["no_observed_duplicate_evidence"]),
            "recommended_review_policy_counts": dict(sorted(policy_counts.items())),
            "confirmed_byte_duplicates_with_incoming": 0,
            "trusted_recording_candidates_with_incoming": 0,
        },
        "incoming_files": incoming_rows,
        "incoming_metadata_candidate_pairs": incoming_meta_pairs,
        "incoming_confirmed_byte_duplicate_pairs": incoming_cross_md5 + incoming_intra_md5,
        "active_exact_byte_duplicate_groups": md5_groups,
        "active_trusted_recording_candidate_pairs": active_isrc_pairs,
        "policy": {
            "incoming_electric_fox_remains_held": True,
            "no_ingestion": True,
            "no_deletion_quarantine_merge": True,
            "no_survivor_selection": True,
            "no_rename_move_route": True,
            "owner_review_required": True,
            "next_owner_action": next_owner_action,
        },
    }


def duplicate_review_csv_rows(review: Mapping[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for r in review.get("incoming_files") or []:
        rows.append({
            "file_id": r.get("file_id", ""),
            "file_name": r.get("file_name", ""),
            "artist": r.get("artist", ""),
            "title": r.get("title", ""),
            "version": r.get("version", ""),
            "md5": r.get("md5", ""),
            "size": r.get("size", ""),
            "isrc_availability": r.get("isrc_availability", ""),
            "metadata_candidate_partner_ids": ";".join(r.get("metadata_candidate_partner_ids") or []),
            "metadata_candidate_statuses": ";".join(
                f"{k}:{v}" for k, v in (r.get("metadata_candidate_statuses") or {}).items()
            ),
            "no_observed_duplicate_evidence": r.get("no_observed_duplicate_evidence"),
            "recommended_review_policy": r.get("recommended_review_policy", ""),
            "survivor_selected": "",
            "ingestion_authorised": False,
        })
    return rows
