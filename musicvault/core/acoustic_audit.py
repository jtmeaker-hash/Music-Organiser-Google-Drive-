"""
Read-only audit of stored first-party acoustic evidence (v2.0.7).

Acoustic thresholds and provenance change between analyzer versions, so a stored row is not proof
that a live write is safe. This module answers, without network access or mutation:

* how many stored analyses exist, by analyzer version, status and confidence;
* which files were analysed by an older analyzer (targeted reanalysis candidates);
* which stored acoustic *candidates* lack current provenance (these are blocked from live writes by
  ``sheets_sync``);
* how many bounded reanalysis batches that implies.

It deliberately does not recompute key/BPM: the chroma and onset envelopes are not persisted, so an
offline re-score is not possible. Mode-ambiguity and fold decisions are therefore re-derived only by
re-analysis, and affected records are reported rather than guessed at.
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, List

from .acoustic import ACOUSTIC_ANALYZER_VERSION
from .acoustic_evidence import ACOUSTIC_FIELD_MIN_VERSIONS
from .acoustic_evidence import (
    CURRENCY_CURRENT,
    CURRENCY_FAILED,
    CURRENCY_MISSING,
    CURRENCY_STALE_ANALYZER,
    CURRENCY_STALE_CONTENT,
    analyzer_version_is_current,
    assess_acoustic_evidence,
    candidate_analyzer_version_is_current,
    candidate_field_compatibility,
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit_payload() -> Dict[str, Any]:
    return {
        "generated_utc": _utc_iso(),
        "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        "analyzer_compatibility_rule": "field_specific_minimum_version",
        "analyzer_overall_currency_rule": "exact_analyzer_version",
        "field_min_versions": dict(ACOUSTIC_FIELD_MIN_VERSIONS),
        "analyses": {},
        "candidates": {},
        "reanalysis": {},
        "notes": [
            "Chroma/onset evidence is not persisted, so stored rows cannot be re-scored offline; "
            "mode-ambiguity and fold decisions are re-derived only by re-analysis.",
            "Current evidence requires the current file content; algorithm freshness is assessed per "
            "field, so a 2.0.7 BPM remains valid while its key requires 2.2.0 reanalysis.",
            "Acoustic candidates from an older analyzer keep their BPM (2.0.7+) but never their key "
            "(2.2.0+) in live Tracks write previews.",
        ],
    }


def audit_acoustic_evidence(conn, sample_limit: int = 100) -> Dict[str, Any]:
    """Aggregate stored acoustic analyses and acoustic candidates. Performs no writes."""
    payload = _audit_payload()
    limit = max(1, int(sample_limit))

    has_analyses = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acoustic_analyses'"
        ).fetchone()
    )
    rows: List[Any] = []
    if has_analyses:
        # The track's current content version is required to separate file freshness from analyzer
        # freshness. It is a read-only LEFT JOIN; a missing track row yields an unknown version.
        rows = list(
            conn.execute(
                """
                SELECT aa.*, t.version AS track_content_version
                FROM acoustic_analyses aa
                LEFT JOIN tracks t ON t.file_id = aa.file_id
                """
            )
        )

    by_version: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    by_key_conf: Dict[str, int] = {}
    by_bpm_conf: Dict[str, int] = {}
    by_currency: Dict[str, int] = {
        CURRENCY_CURRENT: 0,
        CURRENCY_STALE_ANALYZER: 0,
        CURRENCY_STALE_CONTENT: 0,
        CURRENCY_FAILED: 0,
        CURRENCY_MISSING: 0,
    }
    stale_files: List[str] = []
    stale_content_files: List[str] = []
    stale_key_files: List[str] = []
    stale_bpm_files: List[str] = []
    by_field_currency: Dict[str, Dict[str, int]] = {
        "bpm": {name: 0 for name in by_currency},
        "key": {name: 0 for name in by_currency},
    }
    fold_review_files: List[str] = []
    fold_review_total = 0
    for row in rows:
        record = dict(row)
        version = str(record.get("analyzer_version") or "").strip() or "missing"
        by_version[version] = by_version.get(version, 0) + 1
        status = str(record.get("status") or "").strip() or "unknown"
        by_status[status] = by_status.get(status, 0) + 1
        key_conf = str(record.get("key_confidence") or "LOW")
        by_key_conf[key_conf] = by_key_conf.get(key_conf, 0) + 1
        bpm_conf = str(record.get("bpm_confidence") or "LOW")
        by_bpm_conf[bpm_conf] = by_bpm_conf.get(bpm_conf, 0) + 1
        evidence = assess_acoustic_evidence(record, str(record.get("track_content_version") or ""))
        by_currency[evidence.currency] = by_currency.get(evidence.currency, 0) + 1
        by_field_currency["bpm"][evidence.bpm_currency] = (
            by_field_currency["bpm"].get(evidence.bpm_currency, 0) + 1
        )
        by_field_currency["key"][evidence.key_currency] = (
            by_field_currency["key"].get(evidence.key_currency, 0) + 1
        )
        fid = str(record.get("file_id") or "")
        if evidence.currency == CURRENCY_STALE_ANALYZER and len(stale_files) < limit:
            stale_files.append(fid)
        if evidence.currency == CURRENCY_STALE_CONTENT and len(stale_content_files) < limit:
            stale_content_files.append(fid)
        if evidence.key_currency == CURRENCY_STALE_ANALYZER and len(stale_key_files) < limit:
            stale_key_files.append(fid)
        if evidence.bpm_currency == CURRENCY_STALE_ANALYZER and len(stale_bpm_files) < limit:
            stale_bpm_files.append(fid)
        reason = str(record.get("bpm_reason") or "")
        if "fold unresolved" in reason:
            fold_review_total += 1
            if len(fold_review_files) < limit:
                fold_review_files.append(str(record.get("file_id") or ""))

    stale_analyses = sum(1 for record in map(dict, rows) if not analyzer_version_is_current(str(record.get("analyzer_version") or "")))
    payload["analyses"] = {
        "total": len(rows),
        "by_analyzer_version": by_version,
        "by_status": by_status,
        "by_key_confidence": by_key_conf,
        "by_bpm_confidence": by_bpm_conf,
        "by_currency": by_currency,
        "by_field_currency": by_field_currency,
        "bpm_stale_analyzer_version": by_field_currency["bpm"][CURRENCY_STALE_ANALYZER],
        "key_stale_analyzer_version": by_field_currency["key"][CURRENCY_STALE_ANALYZER],
        "bpm_compatible": by_field_currency["bpm"][CURRENCY_CURRENT],
        "key_compatible": by_field_currency["key"][CURRENCY_CURRENT],
        "stale_analyzer_version": stale_analyses,
        "stale_content_version": by_currency[CURRENCY_STALE_CONTENT],
        "current_analyzer_version": len(rows) - stale_analyses,
        "current_evidence": by_currency[CURRENCY_CURRENT],
        "failed_current_version": by_currency[CURRENCY_FAILED],
        "mode_ambiguous_not_persisted": True,
        "content_version_freshness_assessed": True,
        "stale_sample_file_ids": stale_files,
        "stale_key_sample_file_ids": stale_key_files,
        "stale_bpm_sample_file_ids": stale_bpm_files,
        "stale_content_sample_file_ids": stale_content_files,
        "unresolved_fold_total": fold_review_total,
        "unresolved_fold_sample_file_ids": fold_review_files,
    }

    has_candidates = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidates'"
        ).fetchone()
    )
    has_prov = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_provenance'"
        ).fetchone()
    )
    cand_rows: List[Any] = []
    if has_candidates:
        if has_prov:
            cand_rows = list(
                conn.execute(
                    """
                    SELECT c.file_id, c.is_stale, c.bpm, c.key, COALESCE(cp.source_metadata_json, '{}') AS smeta
                    FROM candidates c
                    LEFT JOIN candidate_provenance cp ON cp.candidate_id = c.id
                    WHERE c.source_family = 'local_acoustic' AND COALESCE(c.is_stale, 0) = 0
                    """
                )
            )
        else:
            cand_rows = list(
                conn.execute(
                    """
                    SELECT file_id, is_stale, bpm, key, '{}' AS smeta
                    FROM candidates
                    WHERE source_family = 'local_acoustic' AND COALESCE(is_stale, 0) = 0
                    """
                )
            )

    stale_cand_files: List[str] = []
    stale_key_cand_files: List[str] = []
    stale_bpm_cand_files: List[str] = []
    fresh_candidates = 0
    stale_candidates = 0
    bpm_eligible = 0
    key_eligible = 0
    for row in cand_rows:
        record = dict(row)
        try:
            meta = json.loads(record.get("smeta") or "{}")
        except (TypeError, ValueError):
            meta = {}
        compat = candidate_field_compatibility(meta)
        fid = str(record.get("file_id") or "")
        if compat["bpm"]:
            bpm_eligible += 1
        elif len(stale_bpm_cand_files) < limit:
            stale_bpm_cand_files.append(fid)
        if compat["key"]:
            key_eligible += 1
        elif len(stale_key_cand_files) < limit:
            stale_key_cand_files.append(fid)
        if compat["bpm"] and compat["key"]:
            fresh_candidates += 1
        else:
            stale_candidates += 1
            if len(stale_cand_files) < limit:
                stale_cand_files.append(fid)

    key_affected = sorted(set(stale_key_files) | set(stale_key_cand_files))
    bpm_affected = sorted(set(stale_bpm_files) | set(stale_bpm_cand_files))
    affected = sorted(set(stale_files) | set(stale_cand_files) | set(key_affected) | set(bpm_affected))
    payload["candidates"] = {
        "total": len(cand_rows),
        "current_analyzer_version": fresh_candidates,
        "stale_or_missing_version": stale_candidates,
        "bpm_write_eligible": bpm_eligible,
        "key_write_eligible": key_eligible,
        "stale_sample_file_ids": stale_cand_files,
        "bpm_stale_sample_file_ids": stale_bpm_cand_files,
        "key_stale_sample_file_ids": stale_key_cand_files,
        "blocked_from_live_writes": key_eligible < len(cand_rows),
        "bpm_blocked_from_live_writes": bpm_eligible < len(cand_rows),
        "key_blocked_from_live_writes": key_eligible < len(cand_rows),
    }
    payload["reanalysis"] = {
        "files_requiring_targeted_reanalysis": len(affected),
        "files_requiring_targeted_key_reanalysis": len(key_affected),
        "files_requiring_targeted_bpm_reanalysis": len(bpm_affected),
        "sample_file_ids": affected[:limit],
        "key_sample_file_ids": key_affected[:limit],
        "bpm_sample_file_ids": bpm_affected[:limit],
        "batches_of_25": (len(affected) + 24) // 25,
        "full_library_rescan_required": False,
        "reanalysis_scope": "field_targeted",
    }
    return payload
