"""Offline tests for the sanitized-export comparison used on device."""
from __future__ import annotations

from musicvault.core.export_compare import compare_exports


def _record(fid: str, values: dict, *, resolution=None, used=None) -> dict:
    return {
        "file_id": fid,
        "name": fid,
        "genre_resolution": resolution or {},
        "fields": values,
        "evidence_used": used or [],
    }


def _field(value, confidence, *, after=True) -> dict:
    key = "after" if after else "before"
    if after:
        return {f"{key}_value": value, f"{key}_confidence": confidence}
    return {"value": value, "confidence": confidence}


def test_normalized_comparison_counts_value_and_confidence_differences():
    diagnose = {
        "records": [
            _record(
                "A",
                {"bpm": _field(150, "MEDIUM", after=False), "key": _field("", "LOW", after=False),
                 "genre": _field("Hardstyle", "LOW", after=False), "subgenre": _field("", "LOW", after=False)},
            ),
            _record(
                "B",
                {"bpm": _field(155.0, "MEDIUM", after=False), "key": _field("10B", "MEDIUM", after=False),
                 "genre": _field("", "LOW", after=False), "subgenre": _field("", "LOW", after=False)},
            ),
        ]
    }
    preview = {
        "records": [
            _record(
                "A",
                {"bpm": _field(150, "MEDIUM"), "key": _field(None, "LOW"),
                 "genre": _field("Hardstyle", "LOW"), "subgenre": _field("", "LOW")},
                resolution={"state": "resolved", "genre": "Hardstyle"},
                used=[{"provider": "discogs"}],
            ),
            _record(
                "B",
                {"bpm": _field(155, "MEDIUM"), "key": _field("10B", "LOW"),
                 "genre": _field("Hardstyle", "LOW"), "subgenre": _field("", "LOW")},
                resolution={"state": "resolved", "genre": "Hardstyle"},
                used=[],
            ),
        ]
    }

    report = compare_exports(diagnose, preview)

    assert report["tracks_compared"] == 2
    assert report["fields_compared"] == 8
    # B genre value differs; B key confidence differs. Numeric 155 vs 155.0 and None vs "" are equal.
    assert report["differing_fields"] == 2
    assert report["differing_tracks"] == ["B"]
    assert report["structural"]["preview_resolved_with_empty_evidence_used"] == ["B"]


def test_missing_records_are_reported_not_invented():
    report = compare_exports(
        {"records": [_record("A", {})]},
        {"records": [_record("A", {}), _record("B", {})]},
    )

    assert report["missing_from_diagnose"] == ["B"]
    assert report["missing_from_preview"] == []
