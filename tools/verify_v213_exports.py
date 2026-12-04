#!/usr/bin/env python3
"""Verify the v2.1.3 diagnose/preview mismatch from the sanitized device exports.

Usage (device, read-only; no network, no database, no file writes except the optional report):

    python3 tools/verify_v213_exports.py \
        --diagnose mv_v213_diag_sanitized.json \
        --preview mv_v213_preview_sanitized.json \
        --expect-differing-tracks 7 \
        --expect-fields 40

Exit codes: 0 when the requested expectations hold, 1 when a count differs or a file is unreadable.
Nothing is inferred: missing records are reported, not filled in.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from musicvault.core.export_compare import compare_exports  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnose", required=True, help="Sanitized v2.1.3 diagnose JSON")
    parser.add_argument("--preview", required=True, help="Sanitized v2.1.3 resolve-preview JSON")
    parser.add_argument("--expect-differing-tracks", type=int, default=None)
    parser.add_argument("--expect-fields", type=int, default=None)
    parser.add_argument("--export-json", type=str, default="", help="Optional report path")
    args = parser.parse_args(argv)

    try:
        diagnose = json.loads(Path(args.diagnose).read_text(encoding="utf-8"))
        preview = json.loads(Path(args.preview).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[✗] Could not read an export: {exc}")
        return 1

    report = compare_exports(diagnose, preview)
    print("=== v2.1.3 DIAGNOSE vs PREVIEW (normalized) ===")
    print(f"  Tracks / fields:       {report['tracks_compared']} / {report['fields_compared']}")
    print(f"  Differing fields:      {report['differing_fields']}")
    print(f"  Differing tracks:      {report['differing_track_count']} {report['differing_tracks']}")
    for row in report["rows"]:
        if row["differences"]:
            print(
                f"  [~] {row['file_id']} {row['field']}: "
                f"diagnose={row['diagnose_value']!r}/{row['diagnose_confidence']} "
                f"preview={row['preview_value']!r}/{row['preview_confidence']} "
                f"[{'+'.join(row['differences'])}]"
            )
    structural = report["structural"]
    if structural["preview_resolved_with_empty_evidence_used"]:
        print(
            "  [!] Preview says resolved with an empty evidence_used list: "
            + ", ".join(structural["preview_resolved_with_empty_evidence_used"])
        )
    if structural["preview_resolution_disagrees_with_field_value"]:
        print("  [!] Preview genre_resolution disagrees with its own shown value:")
        for item in structural["preview_resolution_disagrees_with_field_value"]:
            print(f"      {item['file_id']}: resolution={item['resolution']!r} shown={item['shown']!r}")
    if report["missing_from_diagnose"]:
        print(f"  [!] Missing from diagnose: {report['missing_from_diagnose']}")
    if report["missing_from_preview"]:
        print(f"  [!] Missing from preview: {report['missing_from_preview']}")

    if args.export_json:
        Path(args.export_json).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"[✓] Wrote {args.export_json}")

    ok = True
    if args.expect_differing_tracks is not None and (
        report["differing_track_count"] != args.expect_differing_tracks
    ):
        print(
            f"[✗] Expected {args.expect_differing_tracks} differing tracks, "
            f"found {report['differing_track_count']}"
        )
        ok = False
    if args.expect_fields is not None and report["fields_compared"] != args.expect_fields:
        print(f"[✗] Expected {args.expect_fields} fields, found {report['fields_compared']}")
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
