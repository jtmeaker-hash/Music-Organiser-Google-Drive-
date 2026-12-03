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


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit_payload() -> Dict[str, Any]:
    return {
        "generated_utc": _utc_iso(),
        "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        "analyses": {},
        "candidates": {},
        "reanalysis": {},
        "notes": [
            "Chroma/onset evidence is not persisted, so stored rows cannot be re-scored offline; "
            "mode-ambiguity and fold decisions are re-derived only by re-analysis.",
            "Acoustic candidates from an older analyzer are excluded from live Tracks write previews.",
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
        rows = list(conn.execute("SELECT * FROM acoustic_analyses"))

    by_version: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    by_key_conf: Dict[str, int] = {}
    by_bpm_conf: Dict[str, int] = {}
    stale_files: List[str] = []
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
        if version != ACOUSTIC_ANALYZER_VERSION and len(stale_files) < limit:
            stale_files.append(str(record.get("file_id") or ""))
        reason = str(record.get("bpm_reason") or "")
        if "fold unresolved" in reason:
            fold_review_total += 1
            if len(fold_review_files) < limit:
                fold_review_files.append(str(record.get("file_id") or ""))

    stale_analyses = sum(
        count for version, count in by_version.items() if version != ACOUSTIC_ANALYZER_VERSION
    )
    payload["analyses"] = {
        "total": len(rows),
        "by_analyzer_version": by_version,
        "by_status": by_status,
        "by_key_confidence": by_key_conf,
        "by_bpm_confidence": by_bpm_conf,
        "stale_analyzer_version": stale_analyses,
        "current_analyzer_version": len(rows) - stale_analyses,
        "mode_ambiguous_not_persisted": True,
        "stale_sample_file_ids": stale_files,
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
                    SELECT c.file_id, c.is_stale, COALESCE(cp.source_metadata_json, '{}') AS smeta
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
                    SELECT file_id, is_stale, '{}' AS smeta
                    FROM candidates
                    WHERE source_family = 'local_acoustic' AND COALESCE(is_stale, 0) = 0
                    """
                )
            )

    stale_cand_files: List[str] = []
    fresh_candidates = 0
    stale_candidates = 0
    for row in cand_rows:
        record = dict(row)
        try:
            meta = json.loads(record.get("smeta") or "{}")
        except (TypeError, ValueError):
            meta = {}
        version = str((meta or {}).get("analyzer_version") or "").strip()
        if version == ACOUSTIC_ANALYZER_VERSION:
            fresh_candidates += 1
        else:
            stale_candidates += 1
            if len(stale_cand_files) < limit:
                stale_cand_files.append(str(record.get("file_id") or ""))

    affected = sorted(set(stale_files) | set(stale_cand_files))
    payload["candidates"] = {
        "total": len(cand_rows),
        "current_analyzer_version": fresh_candidates,
        "stale_or_missing_version": stale_candidates,
        "stale_sample_file_ids": stale_cand_files,
        "blocked_from_live_writes": stale_candidates > 0,
    }
    payload["reanalysis"] = {
        "files_requiring_targeted_reanalysis": len(affected),
        "sample_file_ids": affected[:limit],
        "batches_of_25": (len(affected) + 24) // 25,
        "full_library_rescan_required": False,
    }
    return payload
