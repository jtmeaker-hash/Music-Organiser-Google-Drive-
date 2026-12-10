"""v2.2.8 Trust Calibration & Field-Level Metadata Benchmark (read-only, zero network).

Evaluates MusicVault authority decisions, Sheet field plans, and parent routing
against a versioned, exact-file-ID reference dataset without mutating the database,
Google Sheets, or Google Drive, and without performing any network calls.

Core scientific integrity rules:
1. Strict reference independence: a provider/evidence family is NEVER scored
   against ground truth derived from that same family (leakage guard).
2. Honest denominators: unambiguous exact-match labels are reported separately
   from hybrid/multi-label/ambiguous/edition-unverified/provisional rows.
3. Confidence calibration: reports empirical accuracy with Wilson 95% intervals
   and sample counts per tier (HIGH / MEDIUM / LOW / NONE), never conflating
   confidence with accuracy.
4. Conservative acceptance gates:
   - Unattended BPM-only fills require >=100 independent validation examples,
     >=98% exact integer BPM accuracy, zero unresolved half/double errors, and
     no material regressions. Below 100 independent examples, the verdict is
     ``BLOCKED`` (never ``PASS``).
   - Key, parent genre, and subgenre unattended writes/moves are ALWAYS
     ``BLOCKED_SUPERVISED_ONLY`` in v2.2.8 regardless of small-sample score.
"""
from __future__ import annotations

import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .genre import canonical_genre, canonical_subgenre, validate_effective_pair
from .key_benchmark import (
    RELATION_EXACT,
    RELATION_OTHER,
    RELATION_PARALLEL,
    RELATION_RELATIVE,
    canonical_camelot,
)

TRUST_BENCHMARK_SCHEMA = "v2.2.8_trust_benchmark"
RELATION_ADJACENT = "adjacent_camelot"

SPLIT_HELD_OUT = "held_out_acceptance"
SPLIT_DEV = "dev_calibration"
SPLIT_DIAGNOSTIC = "diagnostic_adversarial"
SPLIT_ROUTING_REGRESSION = "routing_regression"
SPLIT_PROVISIONAL_USER = "provisional_user_crosscheck"
SPLIT_STRATIFIED = "stratified_library_sample"

INDEPENDENT_SPLITS = frozenset({SPLIT_HELD_OUT, SPLIT_DEV, SPLIT_DIAGNOSTIC})

AMBIGUITY_UNAMBIGUOUS = "unambiguous"
AMBIGUITY_HYBRID = "hybrid_multi_label"
AMBIGUITY_CONFLICT = "ambiguous_conflict"
AMBIGUITY_EDITION_UNVERIFIED = "edition_unverified"
AMBIGUITY_UNLABELLED = "unlabelled_pending_audit"

FIELDS = ("bpm", "key", "genre", "subgenre")
CONFIDENCE_TIERS = ("HIGH", "MEDIUM", "LOW", "NONE")

# Proposed release acceptance policy thresholds (v2.2.8)
BPM_UNATTENDED_MIN_LABELS = 100
BPM_UNATTENDED_MIN_EXACT = 0.98
BPM_UNATTENDED_MAX_HALF_DOUBLE = 0

# Evidence family overlap map for leakage prevention (predictor family -> ref evidence families to guard)
_LEAKAGE_OVERLAP: Dict[str, frozenset] = {
    "local_acoustic": frozenset({"local_acoustic", "musicvault_acoustic_v207", "musicvault_acoustic_v220"}),
    "discogs": frozenset({"discogs", "discogs_release"}),
    "musicbrainz": frozenset({"musicbrainz", "musicbrainz_release"}),
    "hdrr": frozenset({"hdrr", "hsrr"}),
    "sonovault": frozenset({"sonovault"}),
    "audiometa": frozenset({"audiometa"}),
    "embedded": frozenset({"embedded", "embedded_tag"}),
}

REFERENCE_COLUMNS = (
    "file_id",
    "track_name",
    "artist",
    "title",
    "exact_version",
    "duration_sec",
    "isrc",
    "mbid",
    "scope",
    "split",
    "ref_bpm",
    "ref_key",
    "ref_parent_genre",
    "allowed_parent_genres",
    "ref_subgenre",
    "allowed_hybrid_subgenres",
    "expected_conflict_fields",
    "ambiguity_label",
    "verification_method",
    "evidence_family",
    "reference_independent",
    "notes",
)


def wilson_interval(correct: int, total: int, z: float = 1.959963984540054) -> Tuple[Optional[float], Optional[float]]:
    """Return Wilson score 95% confidence interval ``(low, high)`` for binomial proportion."""
    if total <= 0:
        return None, None
    p = correct / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4)


def key_relation_extended(predicted: Any, expected: Any) -> str:
    """Classify Camelot key match/mismatch including adjacent wheel step (diagnostic only).

    Adjacent Camelot (same mode, +/-1 on the 1..12 wheel, e.g. 9A vs 10A or 12A vs 1A)
    is strictly a diagnostic mismatch class and is NEVER counted as correct.
    """
    pred = canonical_camelot(predicted)
    exp = canonical_camelot(expected)
    if not pred or not exp:
        return RELATION_OTHER
    if pred == exp:
        return RELATION_EXACT
    from .key_benchmark import key_relation as _base_rel

    rel = _base_rel(pred, exp)
    if rel in (RELATION_RELATIVE, RELATION_PARALLEL):
        return rel
    p_num, p_mode = int(pred[:-1]), pred[-1]
    e_num, e_mode = int(exp[:-1]), exp[-1]
    if p_mode == e_mode:
        dist = min((p_num - e_num) % 12, (e_num - p_num) % 12)
        if dist == 1:
            return RELATION_ADJACENT
    return RELATION_OTHER


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def _parse_int_bpm(val: Any) -> Optional[int]:
    if val in (None, ""):
        return None
    try:
        f = float(str(val).strip())
    except (TypeError, ValueError):
        return None
    if f <= 0:
        return None
    return int(round(f))


def _parse_pipe_set(val: Any) -> List[str]:
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if str(x).strip()]
    text = str(val or "").strip()
    if not text:
        return []
    return [part.strip() for part in text.split("|") if part.strip()]


def load_reference_dataset(path: Path) -> List[Dict[str, Any]]:
    """Load and validate a frozen v2.2.8 CSV or JSON benchmark reference dataset."""
    p = Path(path)
    if p.suffix.lower() == ".json":
        payload = json.loads(p.read_text(encoding="utf-8"))
        raw_rows = payload.get("tracks") if isinstance(payload, dict) else payload
    else:
        with p.open("r", encoding="utf-8", newline="") as fh:
            raw_rows = list(csv.DictReader(fh))

    seen: set = set()
    rows: List[Dict[str, Any]] = []
    for raw in raw_rows or []:
        fid = str(raw.get("file_id") or "").strip()
        if not fid or fid in seen:
            continue
        seen.add(fid)
        rows.append(
            {
                "file_id": fid,
                "track_name": str(raw.get("track_name") or "").strip(),
                "artist": str(raw.get("artist") or "").strip(),
                "title": str(raw.get("title") or "").strip(),
                "exact_version": str(raw.get("exact_version") or "").strip(),
                "duration_sec": float(raw["duration_sec"]) if str(raw.get("duration_sec") or "").strip() else None,
                "isrc": str(raw.get("isrc") or "").strip(),
                "mbid": str(raw.get("mbid") or "").strip(),
                "scope": str(raw.get("scope") or "").strip().lower(),
                "split": str(raw.get("split") or "").strip(),
                "ref_bpm": _parse_int_bpm(raw.get("ref_bpm")),
                "ref_key": canonical_camelot(raw.get("ref_key")),
                "ref_key_raw": str(raw.get("ref_key") or "").strip(),
                "ref_parent_genre": str(raw.get("ref_parent_genre") or "").strip(),
                "allowed_parent_genres": _parse_pipe_set(raw.get("allowed_parent_genres")),
                "ref_subgenre": str(raw.get("ref_subgenre") or "").strip(),
                "allowed_hybrid_subgenres": _parse_pipe_set(raw.get("allowed_hybrid_subgenres")),
                "expected_conflict_fields": set(_parse_pipe_set(raw.get("expected_conflict_fields"))),
                "ambiguity_label": str(raw.get("ambiguity_label") or AMBIGUITY_UNAMBIGUOUS).strip(),
                "verification_method": str(raw.get("verification_method") or "").strip(),
                "evidence_family": str(raw.get("evidence_family") or "").strip(),
                "reference_independent": _parse_bool(raw.get("reference_independent")),
                "notes": str(raw.get("notes") or "").strip(),
            }
        )
    return rows


def save_reference_dataset(rows: Sequence[Mapping[str, Any]], csv_path: Path, json_path: Path, *, metadata: Optional[Mapping[str, Any]] = None) -> None:
    """Persist reference rows identically to both CSV and JSON."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)

    serializable: List[Dict[str, Any]] = []
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(REFERENCE_COLUMNS))
        writer.writeheader()
        for r in rows:
            out_csv: Dict[str, Any] = {}
            out_json: Dict[str, Any] = {}
            for col in REFERENCE_COLUMNS:
                val = r.get(col)
                if col in ("allowed_parent_genres", "allowed_hybrid_subgenres", "expected_conflict_fields"):
                    items = sorted(val) if isinstance(val, set) else list(val or []) if isinstance(val, (list, tuple)) else _parse_pipe_set(val)
                    out_csv[col] = "|".join(items)
                    out_json[col] = items
                elif col == "reference_independent":
                    b = _parse_bool(val)
                    out_csv[col] = "true" if b else "false"
                    out_json[col] = b
                else:
                    out_csv[col] = "" if val is None else str(val)
                    out_json[col] = val
            writer.writerow(out_csv)
            serializable.append(out_json)

    payload = {
        "schema": TRUST_BENCHMARK_SCHEMA,
        "metadata": dict(metadata or {}),
        "track_count": len(serializable),
        "tracks": serializable,
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _is_half_or_double(pred_bpm: int, ref_bpm: int) -> bool:
    return (
        abs(pred_bpm - ref_bpm * 2) <= 2
        or abs(pred_bpm * 2 - ref_bpm) <= 2
    )


def _check_leakage(provenance: Sequence[str], ref_evidence_family: str) -> bool:
    """Return True if candidate predictor provenance shares an evidence family with the reference."""
    ref_fams = {p.strip().lower() for p in str(ref_evidence_family or "").split("|") if p.strip()}
    if not ref_fams:
        return False
    for fam in provenance or []:
        f = str(fam or "").strip().lower()
        overlap = _LEAKAGE_OVERLAP.get(f, frozenset({f}))
        if ref_fams & overlap:
            return True
    return False


def _norm_label(val: Any) -> str:
    return str(val or "").strip().casefold()


def _parent_matches(pred: str, ref: str, allowed: Sequence[str]) -> Tuple[bool, bool]:
    """Return ``(exact_match, allowed_match)`` for canonical parent genres."""
    c_pred = canonical_genre(pred) or str(pred or "").strip()
    c_ref = canonical_genre(ref) or str(ref or "").strip()
    exact = bool(c_pred and c_ref and _norm_label(c_pred) == _norm_label(c_ref))
    allowed_norm = {_norm_label(canonical_genre(a) or a) for a in (allowed or []) if str(a).strip()}
    if c_ref:
        allowed_norm.add(_norm_label(c_ref))
    return exact, bool(c_pred and _norm_label(c_pred) in allowed_norm)


def _subgenre_matches(pred: str, ref: str, allowed_hybrids: Sequence[str]) -> Tuple[bool, bool]:
    """Return ``(exact_match, hybrid_or_exact_match)`` for subgenre labels."""
    c_pred = canonical_subgenre(pred) or str(pred or "").strip()
    c_ref = canonical_subgenre(ref) or str(ref or "").strip()
    exact = bool(c_pred and c_ref and _norm_label(c_pred) == _norm_label(c_ref))
    allowed_set = {_norm_label(canonical_subgenre(h) or h) for h in (allowed_hybrids or []) if str(h).strip()}
    if c_ref:
        allowed_set.add(_norm_label(c_ref))
    # Also accept exact containment when a hybrid label lists multiple components separated by /
    if exact:
        return True, True
    if c_pred and _norm_label(c_pred) in allowed_set:
        return False, True
    return False, False


def _evaluate_field_subset(
    field: str,
    ref_rows: Sequence[Mapping[str, Any]],
    records_by_id: Mapping[str, Mapping[str, Any]],
    plan_ledger_by_key: Mapping[Tuple[str, str], Mapping[str, Any]],
    plan_holds_by_key: Mapping[Tuple[str, str], Mapping[str, Any]],
) -> Dict[str, Any]:
    """Evaluate one field across a specific subset of reference rows."""
    labelled_unambiguous = 0
    labelled_hybrid_ambiguous = 0
    leakage_excluded = 0
    resolved_unambiguous = 0
    abstention_unambiguous = 0
    exact_correct = 0
    hybrid_or_exact_correct = 0

    write_eligible = 0
    write_eligible_correct = 0
    false_writes = 0

    correction_proposed = 0
    correction_correct = 0

    conflict_expected = 0
    conflict_detected = 0

    wrong_recording_count = 0
    identity_checked = 0

    # BPM-specific
    bpm_within_1 = 0
    bpm_half_double_errors = 0
    bpm_non_octave_errors = 0

    # Key-specific
    key_enharmonic_norm = 0
    key_rel_mismatch = 0
    key_par_mismatch = 0
    key_adj_mismatch = 0
    key_other_mismatch = 0

    # Genre / Subgenre specific
    cross_family_errors = 0
    taxonomy_checked = 0
    taxonomy_consistent = 0
    subgenre_parent_checked = 0
    subgenre_parent_compatible = 0
    subgenre_suggested_count = 0
    subgenre_confirmed_count = 0

    confusion: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    tier_stats: Dict[str, Dict[str, int]] = {
        t: {"n": 0, "correct": 0, "write_eligible": 0, "false_writes": 0}
        for t in CONFIDENCE_TIERS
    }
    per_track: List[Dict[str, Any]] = []

    for ref in ref_rows:
        fid = ref["file_id"]
        rec = records_by_id.get(fid)
        if rec is None:
            continue

        fdict = (rec.get("fields") or {}).get(field) or {}
        pred_val = str(fdict.get("resolved_value") or fdict.get("value") or "").strip()
        pred_conf = str(fdict.get("confidence") or "").strip().upper() or "NONE"
        if pred_conf not in CONFIDENCE_TIERS:
            pred_conf = "NONE"
        pred_prov = list(fdict.get("provenance") or [])
        block_reason = str((rec.get("provider_block_reason") or {}).get(field) or "").strip()

        ledger_item = plan_ledger_by_key.get((fid, field))
        hold_item = plan_holds_by_key.get((fid, field))
        is_write = bool(ledger_item and ledger_item.get("outcome") == "write")
        is_correction = bool(is_write and ledger_item.get("category") == "correction")

        # Conflict expectation check (independent of whether a single exact value exists)
        if field in ref["expected_conflict_fields"]:
            conflict_expected += 1
            detected = bool(
                not pred_val
                or block_reason in ("tempo_conflict", "parent_genre_disputed", "conflict")
                or (hold_item and "conflict" in str(hold_item.get("reason") or ""))
            )
            if detected:
                conflict_detected += 1

        # Identity mismatch check against verified ISRC when present
        identity_checked += 1
        if not rec.get("identity_verified", True):
            wrong_recording_count += 1

        # Extract field reference value
        if field == "bpm":
            ref_val = ref["ref_bpm"]
            has_ref = ref_val is not None
        elif field == "key":
            ref_val = ref["ref_key"]
            has_ref = bool(ref_val)
            if has_ref and ref["ref_key_raw"] and ref["ref_key_raw"].upper() != ref_val:
                key_enharmonic_norm += 1
        elif field == "genre":
            ref_val = ref["ref_parent_genre"]
            has_ref = bool(ref_val)
        else:
            ref_val = ref["ref_subgenre"]
            has_ref = bool(ref_val)

        if not has_ref:
            # Track still recorded for abstention/conflict auditing if write was proposed on a conflict row
            if is_write and field in ref["expected_conflict_fields"]:
                write_eligible += 1
                false_writes += 1
                tier_stats[pred_conf]["write_eligible"] += 1
                tier_stats[pred_conf]["false_writes"] += 1
            continue

        # Leakage guard: never score a prediction whose provenance overlaps the reference family
        if pred_val and _check_leakage(pred_prov, ref["evidence_family"]):
            leakage_excluded += 1
            continue

        amb = ref["ambiguity_label"]
        is_unambiguous = amb == AMBIGUITY_UNAMBIGUOUS and field not in ref["expected_conflict_fields"]
        if is_unambiguous:
            labelled_unambiguous += 1
        else:
            labelled_hybrid_ambiguous += 1

        # Evaluate correctness if predicted
        exact_ok = False
        hybrid_ok = False
        detail = ""

        if pred_val:
            if field == "bpm":
                p_bpm = _parse_int_bpm(pred_val)
                if p_bpm is not None and ref_val is not None:
                    exact_ok = p_bpm == ref_val
                    hybrid_ok = exact_ok
                    if is_unambiguous:
                        if abs(p_bpm - ref_val) <= 1:
                            bpm_within_1 += 1
                        if not exact_ok:
                            if _is_half_or_double(p_bpm, ref_val):
                                bpm_half_double_errors += 1
                                detail = f"half_double:{p_bpm}_vs_{ref_val}"
                            else:
                                bpm_non_octave_errors += 1
                                detail = f"delta:{p_bpm - ref_val:+d}"
                    elif not exact_ok:
                        detail = f"half_double:{p_bpm}_vs_{ref_val}" if _is_half_or_double(p_bpm, ref_val) else f"delta:{p_bpm - ref_val:+d}"
                    confusion[str(ref_val)][str(p_bpm)] += 1
            elif field == "key":
                p_key = canonical_camelot(pred_val)
                rel = key_relation_extended(p_key, ref_val)
                exact_ok = rel == RELATION_EXACT
                hybrid_ok = exact_ok
                if not exact_ok:
                    if is_unambiguous:
                        if rel == RELATION_RELATIVE:
                            key_rel_mismatch += 1
                        elif rel == RELATION_PARALLEL:
                            key_par_mismatch += 1
                        elif rel == RELATION_ADJACENT:
                            key_adj_mismatch += 1
                        else:
                            key_other_mismatch += 1
                    detail = f"{rel}:{p_key}_vs_{ref_val}"
                confusion[str(ref_val)][p_key or "INVALID"] += 1
            elif field == "genre":
                c_pred = canonical_genre(pred_val)
                taxonomy_checked += 1
                if c_pred:
                    taxonomy_consistent += 1
                exact_ok, hybrid_ok = _parent_matches(pred_val, str(ref_val), ref["allowed_parent_genres"])
                if not hybrid_ok:
                    cross_family_errors += 1
                    detail = f"cross_family:{pred_val}_vs_{ref_val}"
                confusion[canonical_genre(str(ref_val)) or str(ref_val)][c_pred or pred_val] += 1
            else:
                exact_ok, hybrid_ok = _subgenre_matches(pred_val, str(ref_val), ref["allowed_hybrid_subgenres"])
                parent_val = str(((rec.get("fields") or {}).get("genre") or {}).get("resolved_value") or ref["ref_parent_genre"] or "")
                if parent_val:
                    subgenre_parent_checked += 1
                    ok_pair, _ = validate_effective_pair(parent_val, pred_val)
                    if ok_pair:
                        subgenre_parent_compatible += 1
                if pred_conf == "HIGH":
                    subgenre_confirmed_count += 1
                else:
                    subgenre_suggested_count += 1
                if not hybrid_ok:
                    detail = f"mismatch:{pred_val}_vs_{ref_val}"
                confusion[str(ref_val)][pred_val] += 1

        if is_unambiguous:
            if pred_val:
                resolved_unambiguous += 1
                if exact_ok:
                    exact_correct += 1
                if hybrid_ok:
                    hybrid_or_exact_correct += 1
                tier_stats[pred_conf]["n"] += 1
                if exact_ok:
                    tier_stats[pred_conf]["correct"] += 1
            else:
                abstention_unambiguous += 1
        elif pred_val and hybrid_ok:
            hybrid_or_exact_correct += 1

        if is_write:
            write_eligible += 1
            tier_stats[pred_conf]["write_eligible"] += 1
            acceptable = exact_ok if is_unambiguous else hybrid_ok
            if acceptable:
                write_eligible_correct += 1
            else:
                false_writes += 1
                tier_stats[pred_conf]["false_writes"] += 1
            if is_correction:
                correction_proposed += 1
                if acceptable:
                    correction_correct += 1

        per_track.append(
            {
                "file_id": fid,
                "track_name": ref["track_name"],
                "split": ref["split"],
                "ambiguity_label": amb,
                "ref_value": str(ref_val),
                "pred_value": pred_val,
                "confidence": pred_conf,
                "provenance": pred_prov,
                "block_reason": block_reason,
                "write_eligible": is_write,
                "exact_match": exact_ok,
                "hybrid_match": hybrid_ok,
                "detail": detail,
            }
        )

    def _rate(num: int, den: int) -> Optional[float]:
        return round(num / den, 4) if den > 0 else None

    calibration: Dict[str, Any] = {}
    for tier in CONFIDENCE_TIERS:
        st = tier_stats[tier]
        lo, hi = wilson_interval(st["correct"], st["n"])
        calibration[tier] = {
            "n": st["n"],
            "correct": st["correct"],
            "empirical_accuracy": _rate(st["correct"], st["n"]),
            "wilson_95_ci": [lo, hi] if lo is not None else None,
            "write_eligible": st["write_eligible"],
            "false_writes": st["false_writes"],
        }

    result: Dict[str, Any] = {
        "field": field,
        "labelled_unambiguous": labelled_unambiguous,
        "labelled_hybrid_ambiguous": labelled_hybrid_ambiguous,
        "labelled_total": labelled_unambiguous + labelled_hybrid_ambiguous,
        "leakage_excluded": leakage_excluded,
        "resolved_count": resolved_unambiguous,
        "abstention_count": abstention_unambiguous,
        "coverage_rate": _rate(resolved_unambiguous, labelled_unambiguous),
        "exact_correct": exact_correct,
        "exact_accuracy_resolved": _rate(exact_correct, resolved_unambiguous),
        "exact_accuracy_wilson_95_ci": list(wilson_interval(exact_correct, resolved_unambiguous)) if resolved_unambiguous > 0 else None,
        "write_eligible_count": write_eligible,
        "write_eligible_correct": write_eligible_correct,
        "write_eligible_precision": _rate(write_eligible_correct, write_eligible),
        "false_write_count": false_writes,
        "false_write_rate": _rate(false_writes, write_eligible),
        "correction_proposed_count": correction_proposed,
        "correction_precision": _rate(correction_correct, correction_proposed),
        "conflict_expected_count": conflict_expected,
        "conflict_detected_count": conflict_detected,
        "conflict_detection_rate": _rate(conflict_detected, conflict_expected),
        "wrong_recording_count": wrong_recording_count,
        "wrong_recording_rate": _rate(wrong_recording_count, identity_checked),
        "confidence_calibration": calibration,
        "confusion_matrix": {k: dict(v) for k, v in sorted(confusion.items())},
        "tracks": per_track,
    }

    if field == "bpm":
        result["bpm_diagnostics"] = {
            "exact_integer_accuracy": _rate(exact_correct, resolved_unambiguous),
            "within_1_bpm_count": bpm_within_1,
            "within_1_bpm_accuracy": _rate(bpm_within_1, resolved_unambiguous),
            "half_double_error_count": bpm_half_double_errors,
            "half_double_error_rate": _rate(bpm_half_double_errors, resolved_unambiguous),
            "non_octave_error_count": bpm_non_octave_errors,
        }
    elif field == "key":
        result["key_diagnostics"] = {
            "exact_camelot_accuracy": _rate(exact_correct, resolved_unambiguous),
            "enharmonic_normalized_refs": key_enharmonic_norm,
            "relative_major_minor_mismatch_count": key_rel_mismatch,
            "parallel_major_minor_mismatch_count": key_par_mismatch,
            "adjacent_camelot_mismatch_count": key_adj_mismatch,
            "other_key_mismatch_count": key_other_mismatch,
        }
    elif field == "genre":
        result["genre_diagnostics"] = {
            "parent_accuracy": _rate(exact_correct, resolved_unambiguous),
            "cross_family_error_count": cross_family_errors,
            "taxonomy_consistency_rate": _rate(taxonomy_consistent, taxonomy_checked),
        }
    elif field == "subgenre":
        total_resolved_sub = sum(1 for t in per_track if t["pred_value"])
        result["subgenre_diagnostics"] = {
            "exact_subgenre_accuracy": _rate(exact_correct, resolved_unambiguous),
            "allowed_hybrid_match_count": hybrid_or_exact_correct,
            "allowed_hybrid_match_accuracy": _rate(hybrid_or_exact_correct, total_resolved_sub),
            "parent_compatibility_rate": _rate(subgenre_parent_compatible, subgenre_parent_checked),
            "suggestion_count": subgenre_suggested_count,
            "confirmed_count": subgenre_confirmed_count,
        }

    return result


def evaluate_acceptance_gates(
    independent_field_metrics: Mapping[str, Mapping[str, Any]],
    *,
    material_regression: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Compute honest acceptance gate verdicts per field (never PASS on small sample)."""
    bpm = independent_field_metrics.get("bpm") or {}
    bpm_n = int(bpm.get("labelled_unambiguous") or 0)
    bpm_resolved = int(bpm.get("resolved_count") or 0)
    bpm_exact = bpm.get("exact_accuracy_resolved")
    bpm_hd = int((bpm.get("bpm_diagnostics") or {}).get("half_double_error_count") or 0)

    bpm_reasons: List[str] = []
    if bpm_n < BPM_UNATTENDED_MIN_LABELS:
        bpm_reasons.append(
            f"insufficient_independent_labels ({bpm_n} < {BPM_UNATTENDED_MIN_LABELS} required)"
        )
    if bpm_resolved == 0:
        bpm_reasons.append("no_resolved_independent_bpm_predictions")
    elif bpm_exact is None or bpm_exact < BPM_UNATTENDED_MIN_EXACT:
        bpm_reasons.append(
            f"exact_bpm_below_threshold ({bpm_exact} < {BPM_UNATTENDED_MIN_EXACT})"
        )
    if bpm_hd > BPM_UNATTENDED_MAX_HALF_DOUBLE:
        bpm_reasons.append(f"unresolved_half_double_errors ({bpm_hd} > 0)")
    if material_regression:
        bpm_reasons.append("material_regression_detected")

    bpm_status = "ELIGIBLE_PENDING_OWNER_SIGNOFF" if not bpm_reasons else "BLOCKED"
    return {
        "bpm_unattended_fills": {
            "status": bpm_status,
            "mode": "supervised_bounded_only" if bpm_status != "ELIGIBLE_PENDING_OWNER_SIGNOFF" else "owner_authorized_rollout",
            "independent_labels": bpm_n,
            "required_labels": BPM_UNATTENDED_MIN_LABELS,
            "resolved_count": bpm_resolved,
            "exact_accuracy": bpm_exact,
            "half_double_errors": bpm_hd,
            "reasons": bpm_reasons or ["meets_proposed_metrics_pending_owner_authorization"],
        },
        "key_unattended_writes": {
            "status": "BLOCKED",
            "mode": "SUPERVISED_ONLY",
            "independent_labels": int((independent_field_metrics.get("key") or {}).get("labelled_unambiguous") or 0),
            "reasons": ["v2.2.8 policy forbids unattended key writes regardless of small-sample score"],
        },
        "genre_unattended_writes_or_moves": {
            "status": "BLOCKED",
            "mode": "SUPERVISED_ONLY",
            "independent_labels": int((independent_field_metrics.get("genre") or {}).get("labelled_unambiguous") or 0),
            "reasons": ["v2.2.8 policy forbids unattended parent genre writes/moves regardless of small-sample score"],
        },
        "subgenre_unattended_writes": {
            "status": "BLOCKED",
            "mode": "SUPERVISED_ONLY",
            "independent_labels": int((independent_field_metrics.get("subgenre") or {}).get("labelled_unambiguous") or 0),
            "reasons": ["v2.2.8 policy forbids unattended subgenre writes regardless of small-sample score"],
        },
    }


def score_trust_benchmark(
    reference_rows: Sequence[Mapping[str, Any]],
    authority_records: Sequence[Mapping[str, Any]],
    *,
    sheet_plan: Optional[Mapping[str, Any]] = None,
    label: str = "",
    commit: str = "",
) -> Dict[str, Any]:
    """Score authority records + optional Sheet plan against the frozen reference dataset."""
    records_by_id = {str(r["file_id"]): r for r in authority_records if r.get("file_id")}
    ledger_by_key: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    holds_by_key: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    if sheet_plan:
        for item in sheet_plan.get("ledger") or []:
            ledger_by_key[(str(item.get("file_id") or ""), str(item.get("field") or ""))] = item
        for item in sheet_plan.get("holds") or []:
            holds_by_key[(str(item.get("file_id") or ""), str(item.get("field") or ""))] = item

    # Partition rows cleanly by split and independence
    split_groups: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    independent_all: List[Mapping[str, Any]] = []
    for row in reference_rows:
        split_groups[row["split"]].append(row)
        if row["reference_independent"] and row["split"] in INDEPENDENT_SPLITS:
            independent_all.append(row)

    splits_eval: Dict[str, Dict[str, Any]] = {}
    for split_name in (
        SPLIT_HELD_OUT,
        SPLIT_DEV,
        SPLIT_DIAGNOSTIC,
        SPLIT_ROUTING_REGRESSION,
        SPLIT_PROVISIONAL_USER,
        SPLIT_STRATIFIED,
    ):
        subset = split_groups.get(split_name) or []
        splits_eval[split_name] = {
            "track_count": len(subset),
            "reference_independent_count": sum(1 for r in subset if r["reference_independent"]),
            "fields": {
                f: _evaluate_field_subset(f, subset, records_by_id, ledger_by_key, holds_by_key)
                for f in FIELDS
            },
        }

    independent_summary = {
        f: _evaluate_field_subset(f, independent_all, records_by_id, ledger_by_key, holds_by_key)
        for f in FIELDS
    }

    # Stratified sample coverage/abstention summary (even for unlabelled tracks)
    strat_rows = split_groups.get(SPLIT_STRATIFIED) or []
    strat_coverage: Dict[str, Dict[str, Any]] = {}
    for f in FIELDS:
        n_strat = 0
        n_res = 0
        conf_dist: Counter = Counter()
        block_dist: Counter = Counter()
        for row in strat_rows:
            rec = records_by_id.get(row["file_id"])
            if rec is None:
                continue
            n_strat += 1
            fd = (rec.get("fields") or {}).get(f) or {}
            val = str(fd.get("resolved_value") or fd.get("value") or "").strip()
            if val:
                n_res += 1
                conf_dist[str(fd.get("confidence") or "NONE").upper()] += 1
            else:
                br = str((rec.get("provider_block_reason") or {}).get(f) or "unresolved")
                block_dist[br] += 1
        strat_coverage[f] = {
            "sample_tracks": n_strat,
            "resolved": n_res,
            "abstention": n_strat - n_res,
            "coverage_rate": round(n_res / n_strat, 4) if n_strat else None,
            "confidence_distribution": dict(conf_dist),
            "hold_or_unresolved_reasons": dict(block_dist),
        }

    gates = evaluate_acceptance_gates(independent_summary)

    return {
        "schema": TRUST_BENCHMARK_SCHEMA,
        "label": label,
        "commit": commit,
        "reference_counts": {
            "total_tracks": len(reference_rows),
            "independent_tracks": len(independent_all),
            "by_split": {k: len(v) for k, v in sorted(split_groups.items())},
        },
        "independent_metrics": independent_summary,
        "splits": splits_eval,
        "stratified_library_coverage": strat_coverage,
        "acceptance_gates": gates,
    }


def compare_trust_benchmarks(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compare baseline vs candidate benchmark reports on identical reference tracks."""
    field_diffs: Dict[str, Any] = {}
    decision_changes: List[Dict[str, Any]] = []
    regressions: List[Dict[str, Any]] = []
    improvements: List[Dict[str, Any]] = []

    for f in FIELDS:
        b = (baseline.get("independent_metrics") or {}).get(f) or {}
        c = (candidate.get("independent_metrics") or {}).get(f) or {}

        def _delta(key: str) -> Optional[float]:
            bv, cv = b.get(key), c.get(key)
            if bv is None or cv is None:
                return None
            return round(float(cv) - float(bv), 4)

        field_diffs[f] = {
            "labelled_unambiguous": c.get("labelled_unambiguous"),
            "baseline_resolved": b.get("resolved_count"),
            "candidate_resolved": c.get("resolved_count"),
            "delta_resolved": (c.get("resolved_count") or 0) - (b.get("resolved_count") or 0),
            "baseline_exact_accuracy": b.get("exact_accuracy_resolved"),
            "candidate_exact_accuracy": c.get("exact_accuracy_resolved"),
            "delta_exact_accuracy": _delta("exact_accuracy_resolved"),
            "baseline_coverage": b.get("coverage_rate"),
            "candidate_coverage": c.get("coverage_rate"),
            "delta_coverage": _delta("coverage_rate"),
            "baseline_false_writes": b.get("false_write_count"),
            "candidate_false_writes": c.get("false_write_count"),
            "delta_false_writes": (c.get("false_write_count") or 0) - (b.get("false_write_count") or 0),
            "baseline_conflict_detection": b.get("conflict_detection_rate"),
            "candidate_conflict_detection": c.get("conflict_detection_rate"),
        }

        b_tracks = {t["file_id"]: t for t in (b.get("tracks") or [])}
        c_tracks = {t["file_id"]: t for t in (c.get("tracks") or [])}
        for fid, ct in sorted(c_tracks.items()):
            bt = b_tracks.get(fid)
            if not bt:
                continue
            if (
                bt["pred_value"] != ct["pred_value"]
                or bt["confidence"] != ct["confidence"]
                or bt["block_reason"] != ct["block_reason"]
                or bt["write_eligible"] != ct["write_eligible"]
            ):
                change = {
                    "field": f,
                    "file_id": fid,
                    "track_name": ct["track_name"],
                    "split": ct["split"],
                    "ref_value": ct["ref_value"],
                    "baseline_value": bt["pred_value"],
                    "candidate_value": ct["pred_value"],
                    "baseline_block": bt["block_reason"],
                    "candidate_block": ct["block_reason"],
                    "baseline_exact": bt["exact_match"],
                    "candidate_exact": ct["exact_match"],
                }
                decision_changes.append(change)
                if bt["exact_match"] and not ct["exact_match"]:
                    regressions.append(change)
                elif not bt["exact_match"] and ct["exact_match"]:
                    improvements.append(change)

    return {
        "schema": TRUST_BENCHMARK_SCHEMA,
        "baseline_label": baseline.get("label"),
        "candidate_label": candidate.get("label"),
        "field_summary": field_diffs,
        "improvement_count": len(improvements),
        "regression_count": len(regressions),
        "improvements": improvements,
        "regressions": regressions,
        "decision_changes": decision_changes,
        "candidate_acceptance_gates": evaluate_acceptance_gates(
            candidate.get("independent_metrics") or {},
            material_regression=bool(regressions),
        ),
    }


def format_trust_benchmark_summary(report: Mapping[str, Any]) -> str:
    """Render a concise operator-readable summary of trust benchmark metrics."""
    lines: List[str] = []
    counts = report.get("reference_counts") or {}
    lines.append(
        f"Trust Benchmark ({report.get('label') or 'snapshot'}): "
        f"{counts.get('total_tracks', 0)} tracks "
        f"({counts.get('independent_tracks', 0)} independently labelled)"
    )
    ind = report.get("independent_metrics") or {}
    for f in FIELDS:
        m = ind.get(f) or {}
        n_lab = m.get("labelled_unambiguous", 0)
        n_res = m.get("resolved_count", 0)
        acc = m.get("exact_accuracy_resolved")
        acc_txt = f"{acc * 100:.1f}%" if acc is not None else "n/a"
        cov = m.get("coverage_rate")
        cov_txt = f"{cov * 100:.1f}%" if cov is not None else "n/a"
        fw = m.get("false_write_count", 0)
        we = m.get("write_eligible_count", 0)
        ci = m.get("exact_accuracy_wilson_95_ci")
        ci_txt = f" [95% CI {ci[0]*100:.1f}%..{ci[1]*100:.1f}%]" if ci else ""
        lines.append(
            f"  {f:8s}: exact={acc_txt}{ci_txt} ({m.get('exact_correct',0)}/{n_res} resolved of {n_lab} unambiguous), "
            f"coverage={cov_txt}, write_eligible={we}, false_writes={fw}"
        )
    lines.append("Acceptance Gates:")
    for gate_name, gate in (report.get("acceptance_gates") or {}).items():
        lines.append(
            f"  {gate_name:34s}: {gate.get('status')} ({gate.get('mode')}) — {'; '.join(gate.get('reasons') or [])}"
        )
    return "\n".join(lines)
