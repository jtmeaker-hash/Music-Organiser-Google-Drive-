"""Offline comparison of the v2.1.3 diagnose and resolve-preview exports.

The two surfaces describe the same stored snapshot. This module normalises exactly the four core
fields (BPM numeric, text trimmed, ``None`` and ``""`` equivalent, confidence uppercased) and reports
one row per field so a device run can prove the original mismatch and, after the fix, prove parity.

It also surfaces the internal contradiction that motivated v2.1.4: a preview claiming
``genre_resolution.state == "resolved"`` while its own ``evidence_used`` list is empty. That is a
structural inconsistency independent of the diagnose export.
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence

FIELD_ORDER: Sequence[str] = ("bpm", "key", "genre", "subgenre")


def normalize_value(field: str, value: Any) -> str:
    if value is None:
        return ""
    if field == "bpm":
        try:
            return str(float(value))
        except (TypeError, ValueError):
            return str(value).strip()
    return str(value).strip()


def normalize_confidence(value: Any) -> str:
    return str(value or "").strip().upper()


def compare_exports(diagnose: Dict[str, Any], preview: Dict[str, Any]) -> Dict[str, Any]:
    """Return a field-level comparison and the mismatch totals."""
    diag_records = {str(r.get("file_id")): r for r in diagnose.get("records") or []}
    preview_records = {str(r.get("file_id")): r for r in preview.get("records") or []}
    rows: List[Dict[str, Any]] = []
    for file_id, previous in preview_records.items():
        current = diag_records.get(file_id) or {}
        for field in FIELD_ORDER:
            diag_field = (current.get("fields") or {}).get(field) or {}
            preview_field = (previous.get("fields") or {}).get(field) or {}
            diag_value = normalize_value(field, diag_field.get("value"))
            preview_value = normalize_value(field, preview_field.get("after_value"))
            diag_conf = normalize_confidence(diag_field.get("confidence"))
            preview_conf = normalize_confidence(preview_field.get("after_confidence"))
            differences = []
            if diag_value != preview_value:
                differences.append("value")
            if diag_conf != preview_conf:
                differences.append("confidence")
            rows.append(
                {
                    "file_id": file_id,
                    "name": previous.get("name") or current.get("name") or "",
                    "field": field,
                    "diagnose_value": diag_value,
                    "preview_value": preview_value,
                    "diagnose_confidence": diag_conf,
                    "preview_confidence": preview_conf,
                    "differences": differences,
                }
            )

    differing_tracks = sorted({r["file_id"] for r in rows if r["differences"]})
    resolved_without_evidence = []
    resolved_value_mismatch = []
    for file_id, record in preview_records.items():
        resolution = record.get("genre_resolution") or {}
        if resolution.get("state") != "resolved":
            continue
        if not record.get("evidence_used"):
            resolved_without_evidence.append(file_id)
        accepted = normalize_value("genre", resolution.get("genre"))
        shown = normalize_value(
            "genre", ((record.get("fields") or {}).get("genre") or {}).get("after_value")
        )
        if accepted != shown:
            resolved_value_mismatch.append(
                {"file_id": file_id, "resolution": accepted, "shown": shown}
            )

    return {
        "fields_compared": len(rows),
        "tracks_compared": len(preview_records),
        "differing_fields": len([r for r in rows if r["differences"]]),
        "differing_tracks": differing_tracks,
        "differing_track_count": len(differing_tracks),
        "rows": rows,
        "structural": {
            "preview_resolved_with_empty_evidence_used": resolved_without_evidence,
            "preview_resolution_disagrees_with_field_value": resolved_value_mismatch,
        },
        "missing_from_diagnose": sorted(set(preview_records) - set(diag_records)),
        "missing_from_preview": sorted(set(diag_records) - set(preview_records)),
    }
