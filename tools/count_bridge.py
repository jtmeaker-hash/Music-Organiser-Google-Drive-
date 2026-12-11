"""Count bridge: registration proposals (per field) -> eligible plan items (528 vs 526).

Reads the read-only `legacy-audit` exports and reproduces the exact gate order used by
`build_state_registration_plan`, so every dropped field is named with its bucket. It never invents
an equivalence: a number that cannot be recomputed is reported as UNVERIFIED.

Usage:
  musicvault-venv/bin/python count_bridge.py \
      --field-reconciliation <run>/field_reconciliation.json \
      [--manifest <run>/audit_manifest.json] [--queue <queue.json>] \
      --out-json bridge.json --out-csv dropped_fields.csv
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from musicvault.core.legacy_reconciliation import DISP_RETAIN_SUPPORTED, is_valid_drive_file_id, values_agree

BUCKETS = (
    "not_retain_supported",
    "manual_locked",
    "invalid_drive_file_id",
    "confidence_below_medium",
    "no_independent_provenance",
    "durable_decision_already_matches",
)


def classify(records: list[dict], bucket: Counter, dropped: list[dict]) -> int:
    """Return eligible count and fill bucket/dropped using build_state_registration_plan's gates."""
    eligible = 0
    for rec in records:
        if not rec.get("registration_proposal_needed"):
            continue
        reason = ""
        if str(rec.get("disposition") or "") != DISP_RETAIN_SUPPORTED:
            reason = "not_retain_supported"
        elif rec.get("manual_locked"):
            reason = "manual_locked"
        elif not is_valid_drive_file_id(str(rec.get("file_id") or "")):
            reason = "invalid_drive_file_id"
        elif str(rec.get("resolved_evidence_confidence") or "").upper() not in ("HIGH", "MEDIUM"):
            reason = "confidence_below_medium"
        elif not rec.get("independent_provenance"):
            reason = "no_independent_provenance"
        elif rec.get("durable_decision_value") and values_agree(
            rec["field"], rec["durable_decision_value"], rec["canonical_prior_value"]
        ):
            reason = "durable_decision_already_matches"
        if reason:
            bucket[reason] += 1
            dropped.append({
                "file_id": str(rec.get("file_id") or ""),
                "field": str(rec.get("field") or ""),
                "bucket": reason,
                "row_num": rec.get("row_num"),
            })
        else:
            eligible += 1
    return eligible


def self_test() -> int:
    """Prove every gate bucket with synthetic records (no owner data needed)."""
    valid_id = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    base = {
        "field": "bpm",
        "registration_proposal_needed": True,
        "disposition": DISP_RETAIN_SUPPORTED,
        "manual_locked": False,
        "resolved_evidence_confidence": "HIGH",
        "independent_provenance": ["musicbrainz"],
        "durable_decision_value": "",
        "canonical_prior_value": "150",
        "file_id": valid_id,
    }
    cases = [
        ({**base, "disposition": "PROPOSE_CORRECTION"}, "not_retain_supported"),
        ({**base, "manual_locked": True}, "manual_locked"),
        ({**base, "file_id": "bad"}, "invalid_drive_file_id"),
        ({**base, "resolved_evidence_confidence": "LOW"}, "confidence_below_medium"),
        ({**base, "independent_provenance": []}, "no_independent_provenance"),
        ({**base, "durable_decision_value": "150"}, "durable_decision_already_matches"),
        ({**base, "file_id": valid_id + "a"}, ""),
        ({**base, "file_id": valid_id + "b", "resolved_evidence_confidence": "MEDIUM"}, ""),
        ({**base, "file_id": valid_id + "c", "registration_proposal_needed": False}, "ignored"),
    ]
    bucket: Counter = Counter()
    dropped: list[dict] = []
    eligible = classify([c for c, _ in cases], bucket, dropped)
    expected = Counter(w for _, w in cases if w and w != "ignored")
    ok = eligible == 2 and bucket == expected and len(dropped) == 6
    print(json.dumps({
        "self_test": "PASS" if ok else "FAIL",
        "eligible": eligible,
        "buckets": dict(bucket),
        "expected_buckets": dict(expected),
        "dropped": len(dropped),
    }, indent=2))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--field-reconciliation", default="")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--queue", default="")
    ap.add_argument("--out-json", default="count_bridge.json")
    ap.add_argument("--out-csv", default="count_bridge_dropped.csv")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.field_reconciliation:
        ap.error("--field-reconciliation is required unless --self-test is used")

    recon = json.loads(Path(args.field_reconciliation).read_text())
    records = recon.get("field_records") or []
    flagged = [r for r in records if r.get("registration_proposal_needed")]
    by_field = Counter(str(r.get("field") or "") for r in flagged)
    bucket: Counter = Counter()
    dropped: list[dict] = []
    eligible = classify(records, bucket, dropped)

    manifest = json.loads(Path(args.manifest).read_text()) if args.manifest else {}
    manifest_props = (manifest.get("proposal_counts") or {}).get("state_registration_proposals")
    manifest_tracker = (manifest.get("tracker") or {}).get("measures") or {}
    queue_rows = None
    if args.queue:
        q = json.loads(Path(args.queue).read_text())
        queue_rows = (q.get("counts") or {}).get("rows")

    checks = {
        "flagged_fields_total": len(flagged),
        "flagged_by_field": dict(sorted(by_field.items())),
        "bucket_exclusions": dict(sorted(bucket.items())),
        "eligible_recomputed": eligible,
        "bucket_sum": sum(bucket.values()),
        "residual": len(flagged) - sum(bucket.values()) - eligible,
        "manifest_state_registration_proposals": manifest_props,
        "manifest_matches_recomputed": (
            None if manifest_props is None else int(manifest_props) == int(eligible)
        ),
        "queue_rows": queue_rows,
        "tracker_registration_field_counts": {
            k: v for k, v in manifest_tracker.items() if "registr" in k.lower()
        },
    }
    reasons = []
    if len(flagged) != sum(bucket.values()) + eligible:
        reasons.append("residual_not_zero")
    if manifest_props is not None and int(manifest_props) != int(eligible):
        reasons.append("manifest_and_recomputed_disagree")
    checks["status"] = "PASS" if not reasons else "UNVERIFIED"
    checks["status_reasons"] = reasons
    checks["definitions"] = {
        "field_row": "one (exact file ID, core field) pair; 2295 tracks x 4 fields = 9180",
        "registration_proposal": "a per-field RETAIN_SUPPORTED value that needs a durable DB decision",
        "eligible_plan_item": "a proposal that passed every gate and can enter the registration plan",
        "queue_row": "a Sheet batch queue row; a different unit from a field proposal",
    }

    Path(args.out_json).write_text(json.dumps(checks, indent=2) + "\n")
    with Path(args.out_csv).open("w", encoding="utf-8") as fh:
        fh.write("file_id,field,bucket,row_num\n")
        for row in dropped:
            fh.write(f"{row['file_id']},{row['field']},{row['bucket']},{row['row_num'] or ''}\n")

    print(json.dumps(checks, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
