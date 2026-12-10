"""Offline key/BPM benchmark scoring (v2.1.3).

This module answers a narrow question: given independent reference labels for exact recordings and
the raw measurements MusicVault already produced, how often is the key (and BPM) exactly right?

It is deliberately pure: no audio, no network, no database and no tuning. It cannot create labels,
it never treats a provider tag or a MusicVault prediction as ground truth, and it reports
"unmeasured" rather than a number when the needed reference or accepted-value column is absent.

Label file requirements
-----------------------
``file_id`` and ``expected_key`` are required. ``expected_bpm``, ``label_source`` (where the
reference came from), ``edition`` and ``notes`` are optional. A label file without ``label_source``
is scored but its provenance is flagged undeclared, because accuracy from unverifiable labels must
not be presented as verified.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .matcher import normalize_key_to_camelot

SCHEMA = "v2.1.3_key_benchmark"
ACCEPTED_CONFIDENCES = ("HIGH", "MEDIUM")

# Camelot wheel -> (tonic pitch class, mode). A = minor, B = major (unchanged v2.0.6 convention).
_CAMELOT_MINOR_PC = {
    1: 8, 2: 3, 3: 10, 4: 5, 5: 0, 6: 7, 7: 2, 8: 9, 9: 4, 10: 11, 11: 6, 12: 1,
}
_CAMELOT_MAJOR_PC = {
    1: 11, 2: 6, 3: 1, 4: 8, 5: 3, 6: 10, 7: 5, 8: 0, 9: 7, 10: 2, 11: 9, 12: 4,
}

RELATION_EXACT = "exact"
RELATION_RELATIVE = "relative_major_minor"
RELATION_PARALLEL = "parallel_major_minor"
RELATION_ADJACENT = "adjacent_camelot"
RELATION_OTHER = "other"


def canonical_camelot(value: Any) -> str:
    """Normalize a Camelot key label; empty string when the reference is not a usable key."""
    text = str(value or "").strip()
    if not text:
        return ""
    normalized = normalize_key_to_camelot(text)
    if not normalized:
        return ""
    normalized = normalized.strip().upper()
    if len(normalized) < 2 or normalized[-1] not in ("A", "B"):
        return ""
    try:
        number = int(normalized[:-1])
    except ValueError:
        return ""
    return f"{number}{normalized[-1]}" if 1 <= number <= 12 else ""


def _tonic_and_mode(camelot: str) -> Optional[Tuple[int, str]]:
    cam = canonical_camelot(camelot)
    if not cam:
        return None
    number = int(cam[:-1])
    mode = cam[-1]
    table = _CAMELOT_MINOR_PC if mode == "A" else _CAMELOT_MAJOR_PC
    return table[number], mode


def key_relation(predicted: Any, expected: Any) -> str:
    """Classify a wrong key by the error pattern that matters for calibration.

    * ``relative_major_minor``: same Camelot number, other mode (8A vs 8B) - the audible ambiguity.
    * ``parallel_major_minor``: same tonic, other mode (A minor vs A major) - a mode/threshold error.
    * ``other``: a genuinely different key, not an ambiguity pattern.
    """
    pred = canonical_camelot(predicted)
    exp = canonical_camelot(expected)
    if not pred or not exp:
        return RELATION_OTHER
    if pred == exp:
        return RELATION_EXACT
    p_tonic, p_mode = _tonic_and_mode(pred)  # type: ignore[misc]
    e_tonic, e_mode = _tonic_and_mode(exp)  # type: ignore[misc]
    if pred[:-1] == exp[:-1] and p_mode != e_mode:
        return RELATION_RELATIVE
    if p_tonic == e_tonic and p_mode != e_mode:
        return RELATION_PARALLEL
    if p_mode == e_mode:
        p_num, e_num = int(pred[:-1]), int(exp[:-1])
        if min((p_num - e_num) % 12, (e_num - p_num) % 12) == 1:
            return RELATION_ADJACENT
    return RELATION_OTHER


def _to_bpm(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        bpm = float(value)
    except (TypeError, ValueError):
        return None
    return bpm if bpm > 0 else None


def parse_label_rows(rows: Iterable[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Validate reference rows without inventing or repairing labels."""
    labels: List[Dict[str, Any]] = []
    problems: List[str] = []
    seen: set[str] = set()
    for index, row in enumerate(rows, start=2):  # header is line 1
        file_id = str(row.get("file_id") or "").strip()
        if not file_id:
            problems.append(f"line_{index}:missing_file_id")
            continue
        if file_id in seen:
            problems.append(f"line_{index}:duplicate_file_id")
            continue
        expected_key_raw = row.get("expected_key")
        expected_key = canonical_camelot(expected_key_raw)
        expected_bpm = _to_bpm(row.get("expected_bpm"))
        if str(expected_key_raw or "").strip() and not expected_key:
            problems.append(f"line_{index}:unrecognized_expected_key:{expected_key_raw}")
        if not expected_key and not expected_bpm:
            problems.append(f"line_{index}:no_usable_reference")
            continue
        seen.add(file_id)
        labels.append(
            {
                "file_id": file_id,
                "expected_key": expected_key,
                "expected_bpm": expected_bpm,
                "label_source": str(row.get("label_source") or "").strip(),
                "edition": str(row.get("edition") or "").strip(),
                "notes": str(row.get("notes") or "").strip(),
            }
        )
    return labels, problems


def extract_measurements(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Read measurements from an ``analyze-acoustic`` or ``validate``/``diagnose`` export.

    Only values that are actually present are copied. A missing raw key is reported as unmeasured,
    never reconstructed from an accepted field or a candidate label.
    """
    out: List[Dict[str, Any]] = []
    results = payload.get("results")
    if isinstance(results, list):
        for row in results:
            if not isinstance(row, dict):
                continue
            out.append(
                {
                    "file_id": str(row.get("file_id") or "").strip(),
                    "raw_key": canonical_camelot(row.get("key") or row.get("raw_key")),
                    "key_confidence": str(row.get("key_confidence") or ""),
                    "key_reason": str(row.get("key_reason") or ""),
                    "accepted_key": canonical_camelot(row.get("accepted_key")),
                    "accepted_key_confidence": str(row.get("accepted_key_confidence") or ""),
                    "bpm": _to_bpm(row.get("bpm") if row.get("bpm") is not None else row.get("bpm_display")),
                    "status": str(row.get("status") or ""),
                    "analyzer_version": str(row.get("analyzer_version") or ""),
                    "bytes_transferred": int(row.get("bytes_transferred") or 0),
                    "analysis_ms": float(row.get("analysis_ms") or 0.0),
                }
            )
    records = payload.get("records")
    if isinstance(records, list):
        for rec in records:
            if not isinstance(rec, dict):
                continue
            evidence = rec.get("acoustic_evidence") or {}
            raw = evidence.get("raw_prediction") or {}
            fields = rec.get("fields") or {}
            accepted = fields.get("key") or {}
            out.append(
                {
                    "file_id": str(rec.get("file_id") or "").strip(),
                    "raw_key": canonical_camelot(raw.get("key") or evidence.get("key")),
                    "key_confidence": str(raw.get("key_confidence") or evidence.get("key_confidence") or ""),
                    "key_reason": str(raw.get("key_reason") or ""),
                    "accepted_key": canonical_camelot(accepted.get("value")),
                    "accepted_key_confidence": str(accepted.get("confidence") or ""),
                    "bpm": _to_bpm(fields.get("bpm", {}).get("value")),
                    "status": str(evidence.get("status") or ""),
                    "analyzer_version": str(evidence.get("analyzer_version") or ""),
                    "bytes_transferred": int(raw.get("bytes_transferred") or 0),
                    "analysis_ms": float(raw.get("analysis_ms") or 0.0),
                }
            )
    return [row for row in out if row["file_id"]]


def score_benchmark(
    labels: Sequence[Dict[str, Any]],
    measurements: Sequence[Dict[str, Any]],
    label_problems: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Compute exact-accuracy, coverage and error-pattern counts on the same references."""
    by_id: Dict[str, Dict[str, Any]] = {}
    duplicate_ids: List[str] = []
    for row in measurements:
        fid = str(row.get("file_id") or "")
        if not fid:
            continue
        if fid in by_id:
            duplicate_ids.append(fid)
            continue
        by_id[fid] = row

    relation_counts = {
        RELATION_EXACT: 0,
        RELATION_RELATIVE: 0,
        RELATION_PARALLEL: 0,
        RELATION_ADJACENT: 0,
        RELATION_OTHER: 0,
    }
    bpm_exact = bpm_within_1 = bpm_octave_error = 0
    key_rows: List[Dict[str, Any]] = []
    measured = 0
    key_measured = 0
    key_exact = 0
    accepted_total = accepted_exact = 0
    unresolved = 0
    bytes_total = 0.0
    ms_total = 0.0
    missing: List[str] = []

    for label in labels:
        fid = label["file_id"]
        measurement = by_id.get(fid)
        if measurement is None or measurement.get("status") not in ("completed", "", None):
            missing.append(fid)
            continue
        measured += 1
        bytes_total += float(measurement.get("bytes_transferred") or 0.0)
        ms_total += float(measurement.get("analysis_ms") or 0.0)
        predicted = canonical_camelot(measurement.get("raw_key"))
        expected = label.get("expected_key") or ""
        accepted = canonical_camelot(measurement.get("accepted_key"))
        accepted_conf = str(measurement.get("accepted_key_confidence") or "").upper()

        relation = ""
        if expected and predicted:
            key_measured += 1
            relation = key_relation(predicted, expected)
            relation_counts[relation] = relation_counts.get(relation, 0) + 1
            if relation == RELATION_EXACT:
                key_exact += 1
        elif expected and not predicted:
            unresolved += 1

        if accepted and accepted_conf in ACCEPTED_CONFIDENCES:
            accepted_total += 1
            if accepted == expected:
                accepted_exact += 1

        expected_bpm = label.get("expected_bpm")
        got_bpm = _to_bpm(measurement.get("bpm"))
        bpm_relation = ""
        if expected_bpm is not None and got_bpm is not None:
            if int(round(got_bpm)) == int(round(float(expected_bpm))):
                bpm_exact += 1
                bpm_relation = "exact"
            if abs(got_bpm - float(expected_bpm)) <= 1.0:
                bpm_within_1 += 1
                if not bpm_relation:
                    bpm_relation = "within_1"
            if not bpm_relation:
                for factor in (2.0, 0.5):
                    if abs(got_bpm * factor - float(expected_bpm)) <= 1.0:
                        bpm_octave_error += 1
                        bpm_relation = "octave_error"
                        break

        key_rows.append(
            {
                "file_id": fid,
                "expected_key": expected,
                "predicted_key": predicted,
                "key_relation": relation,
                "key_confidence": measurement.get("key_confidence") or "",
                "accepted_key": accepted,
                "accepted_key_confidence": accepted_conf,
                "expected_bpm": expected_bpm if expected_bpm is not None else "",
                "measured_bpm": got_bpm if got_bpm is not None else "",
                "bpm_relation": bpm_relation,
                "analyzer_version": measurement.get("analyzer_version") or "",
            }
        )

    wrong_accepted = max(0, accepted_total - accepted_exact)
    labels_declared = [lb for lb in labels if lb.get("label_source")]
    provenance_declared = bool(labels) and len(labels_declared) == len(labels)
    return {
        "schema": SCHEMA,
        "labels": len(labels),
        "measured": measured,
        "missing_or_not_completed": missing,
        "duplicate_measurement_ids": sorted(set(duplicate_ids)),
        "label_problems": list(label_problems or []),
        "label_provenance": {
            "declared": provenance_declared,
            "declared_count": len(labels_declared),
            "sources": sorted({lb["label_source"] for lb in labels_declared}),
        },
        "key": {
            "raw_measured": key_measured,
            "raw_exact": key_exact,
            "raw_accuracy": round(key_exact / key_measured, 4) if key_measured else None,
            "accepted_measured": accepted_total,
            "accepted_exact": accepted_exact,
            "accepted_accuracy": round(accepted_exact / accepted_total, 4) if accepted_total else None,
            "wrong_accepted": wrong_accepted,
            "unresolved": unresolved,
            "relations": relation_counts,
        },
        "bpm": {
            "exact": bpm_exact,
            "within_1": bpm_within_1,
            "octave_errors": bpm_octave_error,
        },
        "coverage": {
            "measured": measured,
            "labels": len(labels),
            "ratio": round(measured / len(labels), 4) if labels else None,
        },
        "bytes_transferred": int(bytes_total),
        "analysis_ms": round(ms_total, 1),
        "rows": key_rows,
        "limitations": [
            "Synthetic fixtures verify mechanics only; they are not real-music accuracy evidence.",
            "A provider tag or a MusicVault prediction is never used as independent ground truth here.",
            "Harmonic compatibility is reported separately from exact key correctness.",
            "Without a declared label_source the accuracy figure is provisional, not verified.",
        ],
    }
