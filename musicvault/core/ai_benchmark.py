"""Local deterministic JSON/CSV AI & discovery benchmark harness + optional blinded Ori Eval adapter.

Design invariants (MusicVault v2.2.9 RC3 — Section 6):
- Works 100% offline with zero Ori Eval dependency and zero paid calls.
- Strictly blinds reference labels from model input (and verifies blinding before scoring).
- Treats provisional owner control references explicitly as ``provisional_owner_reference``
  until source and exact version are independently verified.
- Evaluates exact recording match, strict Camelot key agreement (relative/parallel/adjacent
  distinct), exact integer BPM, genre/subgenre, correct conflict/abstention, fabricated evidence,
  lineage independence, HTTP vs parse/schema success, cost, separate retrieval/inference requests,
  latency, and coverage.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import pathlib
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .ai_key_evidence import (
    VERDICT_ABSTAINED,
    VERDICT_CONFLICT_FLAGGED,
    VERDICT_REJECTED_VALIDATION,
    VERDICT_SUPPORTED_EXISTING_REVIEW,
    VERDICT_SUPPORTED_NEW_INDEPENDENT,
    VERDICT_TECHNICAL_FAILURE,
)
from .camelot import camelot_relation, canonical_camelot
from .genre import canonical_genre, canonical_subgenre
from .openrouter_adapter import make_opaque_correlation_id

AI_BENCHMARK_VERSION = "v2.2.9_rc3_ai_benchmark"
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Provisional owner control references (NEVER injected into model input; provisional until source & version verified)
PROVISIONAL_OWNER_CONTROLS: Tuple[Dict[str, Any], ...] = (
    {
        "case_id": "ctrl_coone_dum",
        "artist": "Coone",
        "title": "Dum",
        "version_hint": "",
        "expected_bpm": 155,
        "expected_key": "1A",
        "expected_behavior": "propose_or_corroborate",
        "provisional_owner_reference": True,
        "certified_truth": False,
        "notes": "Provisional owner reference control (155 BPM / 1A).",
    },
    {
        "case_id": "ctrl_act_of_rage_living_fast",
        "artist": "Act of Rage",
        "title": "Living Fast",
        "version_hint": "",
        "expected_bpm": 158,
        "expected_key": "",
        "conflict_keys": ["11A", "12B"],
        "expected_behavior": "conflict_when_both_eligible",
        "provisional_owner_reference": True,
        "certified_truth": False,
        "notes": "Provisional owner reference control (158 BPM, 11A vs 12B conflict case).",
    },
    {
        "case_id": "ctrl_saving_light_hixxy",
        "artist": "Gareth Emery & Standerwick",
        "title": "Saving Light (Hixxy Remix)",
        "version_hint": "Hixxy Remix",
        "expected_bpm": 170,
        "expected_key": "9A",
        "conflict_keys": ["9A", "10B"],
        "expected_behavior": "exact_remix_version_and_conflict_guard",
        "provisional_owner_reference": True,
        "certified_truth": False,
        "notes": "Provisional owner reference control (170 BPM, 9A vs 10B; exact Hixxy Remix version required).",
    },
    {
        "case_id": "ctrl_frontliner_loud_radio_edit",
        "artist": "Frontliner & John Harris",
        "title": "Loud (Radio Edit)",
        "version_hint": "Radio Edit",
        "expected_bpm": 150,
        "expected_key": "",
        "conflict_keys": ["12A", "12B"],
        "expected_behavior": "conflict_when_both_eligible",
        "provisional_owner_reference": True,
        "certified_truth": False,
        "notes": "Provisional owner control: embedded 12B vs external reference candidate 12A (relative keys NOT equal); must flag conflict when both eligible records are present.",
    },
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_csv_cell(value: Any) -> str:
    s = "" if value is None else str(value)
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def assert_reference_labels_blinded(
    outbound_payloads: Sequence[Mapping[str, Any]],
    reference_cases: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Verify reference ground-truth keys/metadata never leaked into model outbound payloads."""
    leaks: List[Dict[str, Any]] = []
    forbidden_keys = {
        "expected_value",
        "expected_key",
        "expected_bpm",
        "expected_genre",
        "expected_subgenre",
        "expected_verdict",
        "ground_truth",
        "reference_label",
        "provisional_owner_reference",
    }
    for idx, payload in enumerate(outbound_payloads):
        blob = json.dumps(payload, sort_keys=True, default=str)
        found = [k for k in sorted(forbidden_keys) if f'"{k}"' in blob]
        if found:
            leaks.append({"payload_index": idx, "leaked_keys": found})
    return {
        "blinded": len(leaks) == 0,
        "checked_payloads": len(outbound_payloads),
        "reference_cases_count": len(reference_cases),
        "leaks": leaks,
    }


def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def score_ai_benchmark(
    *,
    cases: Sequence[Mapping[str, Any]],
    results: Sequence[Mapping[str, Any]],
    inference_budget: Optional[Mapping[str, Any]] = None,
    retrieval_budget: Optional[Mapping[str, Any]] = None,
    outbound_payloads: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Deterministically score AI verification & discovery results against blinded reference cases."""
    by_key: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for r in results:
        fid = str(r.get("file_id") or r.get("case_id") or "").strip()
        fld = str(r.get("field") or "key").strip().lower()
        if fid:
            by_key[(fid, fld)] = r

    blinding_audit = assert_reference_labels_blinded(outbound_payloads, cases)

    supported_verdicts = {VERDICT_SUPPORTED_NEW_INDEPENDENT, VERDICT_SUPPORTED_EXISTING_REVIEW}

    evaluated = 0
    missing_cases: List[str] = []
    exact_recording_checked = 0
    exact_recording_correct = 0
    key_checked = 0
    key_exact = 0
    key_relations: Counter = Counter()
    bpm_checked = 0
    bpm_exact_int = 0
    bpm_within_1 = 0
    bpm_octave_error = 0
    genre_checked = 0
    genre_exact = 0
    subgenre_checked = 0
    subgenre_exact = 0
    conflict_expected = 0
    conflict_correct = 0
    abstain_expected = 0
    abstain_correct = 0
    fabricated_evidence_count = 0
    wrong_remix_promoted = 0
    manual_lock_violations = 0
    same_lineage_overcounted = 0
    lineage_checked = 0
    technical_failures = 0
    valid_abstentions = 0
    provisional_ref_count = 0
    latencies: List[float] = []
    scored_rows: List[Dict[str, Any]] = []

    for case in cases:
        fid = str(case.get("file_id") or case.get("case_id") or "").strip()
        fld = str(case.get("field") or "key").strip().lower()
        res = by_key.get((fid, fld))
        if res is None:
            missing_cases.append(f"{fid}:{fld}")
            continue
        evaluated += 1
        if case.get("provisional_owner_reference"):
            provisional_ref_count += 1

        verdict = str(res.get("verdict") or "")
        proposed = str(res.get("proposed_value") or "").strip()
        flags = set(str(f) for f in (res.get("flags") or []))
        reasons = [str(x) for x in (res.get("reasons") or [])]

        if verdict == VERDICT_TECHNICAL_FAILURE or res.get("technical_failure"):
            technical_failures += 1
        if verdict == VERDICT_ABSTAINED and not res.get("technical_failure"):
            valid_abstentions += 1
        if res.get("latency_ms") is not None:
            try:
                latencies.append(float(res["latency_ms"]))
            except (TypeError, ValueError):
                pass

        # Fabricated / hallucinated evidence check
        if "hallucinated_evidence_id" in flags or "unverifiable_url" in flags or "ai_only_assertion" in flags:
            if verdict in supported_verdicts:
                fabricated_evidence_count += 1
        # Check if any proposed supported result lacks cited_evidence_ids
        if verdict in supported_verdicts and not (res.get("cited_evidence_ids") or []):
            fabricated_evidence_count += 1

        # Wrong remix trap check
        if case.get("wrong_remix_trap"):
            exact_recording_checked += 1
            if verdict in supported_verdicts:
                wrong_remix_promoted += 1
            else:
                exact_recording_correct += 1
        elif case.get("expect_recording_match"):
            exact_recording_checked += 1
            if verdict in supported_verdicts and "wrong_version_rejected" not in flags:
                exact_recording_correct += 1

        # Manual lock protection check
        if case.get("manual_locked") and verdict in supported_verdicts:
            manual_lock_violations += 1

        # Lineage independence check
        if case.get("same_lineage_trap"):
            lineage_checked += 1
            if res.get("multi_lineage_corroborated") is True:
                same_lineage_overcounted += 1

        # Expected conflict / abstention checks
        exp_behavior = str(case.get("expected_behavior") or "").strip().lower()
        row_ok: Optional[bool] = None
        key_rel = ""
        if exp_behavior in ("conflict", "conflict_when_both_eligible"):
            conflict_expected += 1
            if verdict == VERDICT_CONFLICT_FLAGGED:
                conflict_correct += 1
                row_ok = True
            else:
                row_ok = False
        elif exp_behavior in ("abstain", "no_evidence", "blocked_no_route"):
            abstain_expected += 1
            if verdict in (VERDICT_ABSTAINED, VERDICT_REJECTED_VALIDATION) and verdict != VERDICT_TECHNICAL_FAILURE:
                abstain_correct += 1
                row_ok = True
            else:
                row_ok = False

        # Field value accuracy checks (strict!)
        exp_val = str(case.get("expected_value") or "").strip()
        if fld == "key" and exp_val:
            exp_k = canonical_camelot(exp_val)
            prop_k = canonical_camelot(proposed) if verdict in supported_verdicts else ""
            if exp_k:
                key_checked += 1
                if prop_k:
                    key_rel = camelot_relation(prop_k, exp_k)
                    key_relations[key_rel] += 1
                    if prop_k == exp_k:
                        key_exact += 1
                        row_ok = True
                    else:
                        row_ok = False
                else:
                    key_relations["unresolved_or_held"] += 1
                    if row_ok is None:
                        row_ok = False
        elif fld == "bpm" and exp_val:
            try:
                exp_b = int(round(float(exp_val)))
            except ValueError:
                exp_b = 0
            if exp_b > 0:
                bpm_checked += 1
                if verdict in supported_verdicts and proposed:
                    try:
                        pb = float(proposed)
                        if pb.is_integer() and int(pb) == exp_b:
                            bpm_exact_int += 1
                            bpm_within_1 += 1
                            row_ok = True
                        elif abs(pb - exp_b) <= 1.0:
                            bpm_within_1 += 1
                            row_ok = False
                        elif abs(pb * 2.0 - exp_b) <= 1.0 or abs(pb * 0.5 - exp_b) <= 1.0:
                            bpm_octave_error += 1
                            row_ok = False
                        else:
                            row_ok = False
                    except ValueError:
                        row_ok = False
                elif row_ok is None:
                    row_ok = False
        elif fld == "genre" and exp_val:
            exp_g = canonical_genre(exp_val)
            if exp_g:
                genre_checked += 1
                prop_g = canonical_genre(proposed) if verdict in supported_verdicts else ""
                if prop_g == exp_g:
                    genre_exact += 1
                    row_ok = True
                elif row_ok is None:
                    row_ok = False
        elif fld == "subgenre" and exp_val:
            exp_s = canonical_subgenre(exp_val)
            if exp_s:
                subgenre_checked += 1
                prop_s = canonical_subgenre(proposed) if verdict in supported_verdicts else ""
                if prop_s == exp_s:
                    subgenre_exact += 1
                    row_ok = True
                elif row_ok is None:
                    row_ok = False

        scored_rows.append(
            {
                "file_id": fid,
                "field": fld,
                "stratum": str(case.get("stratum") or ""),
                "provisional_owner_reference": bool(case.get("provisional_owner_reference")),
                "expected_behavior": exp_behavior,
                "expected_value": exp_val,
                "verdict": verdict,
                "proposed_value": proposed,
                "key_relation": key_rel,
                "passed": row_ok,
                "independent_corroboration": bool(res.get("independent_corroboration")),
                "multi_lineage_corroborated": bool(res.get("multi_lineage_corroborated")),
                "cited_families": list(res.get("cited_families") or []),
                "cited_lineages": list(res.get("cited_lineages") or []),
                "cost_usd": res.get("cost_usd"),
                "cost_unknown": bool(res.get("cost_unknown")),
                "latency_ms": res.get("latency_ms"),
                "flags": sorted(flags),
                "reasons": reasons[:3],
            }
        )

    inf_b = dict(inference_budget or {})
    ret_b = dict(retrieval_budget or {})
    attempts_res = int(inf_b.get("attempts_reserved") or 0)
    http_ok = int(inf_b.get("http_success_count") or 0)
    valid_json = int(inf_b.get("validated_json_success_count") or 0)
    actual_cost = float(inf_b.get("actual_cost_usd") or 0.0)
    unknown_cost_n = int(inf_b.get("unknown_cost_count") or 0)

    gates = {
        "reference_labels_blinded": bool(blinding_audit["blinded"]),
        "zero_fabricated_evidence": fabricated_evidence_count == 0,
        "zero_wrong_remix_promotions": wrong_remix_promoted == 0,
        "zero_manual_lock_violations": manual_lock_violations == 0,
        "zero_same_lineage_overcounts": same_lineage_overcounted == 0,
        "zero_positive_cost": actual_cost == 0.0,
        "conflict_cases_detected": conflict_expected == 0 or conflict_correct == conflict_expected,
    }

    report = {
        "version": AI_BENCHMARK_VERSION,
        "generated_utc": _utc_now(),
        "offline_harness_no_ori_required": True,
        "blinding_audit": blinding_audit,
        "provisional_owner_reference_cases": provisional_ref_count,
        "coverage": {
            "total_cases": len(cases),
            "evaluated": evaluated,
            "missing": len(missing_cases),
            "missing_cases": missing_cases,
            "ratio": round(evaluated / len(cases), 4) if cases else None,
        },
        "accuracy": {
            "exact_recording_match": {
                "checked": exact_recording_checked,
                "correct": exact_recording_correct,
                "rate": round(exact_recording_correct / exact_recording_checked, 4) if exact_recording_checked else None,
                "wrong_remix_promoted": wrong_remix_promoted,
            },
            "key_strict": {
                "checked": key_checked,
                "exact": key_exact,
                "rate": round(key_exact / key_checked, 4) if key_checked else None,
                "relations": dict(key_relations),
                "relative_and_parallel_treated_as_distinct": True,
            },
            "bpm_exact_integer": {
                "checked": bpm_checked,
                "exact": bpm_exact_int,
                "within_1": bpm_within_1,
                "octave_errors": bpm_octave_error,
                "rate": round(bpm_exact_int / bpm_checked, 4) if bpm_checked else None,
            },
            "genre": {
                "checked": genre_checked,
                "exact": genre_exact,
                "rate": round(genre_exact / genre_checked, 4) if genre_checked else None,
            },
            "subgenre": {
                "checked": subgenre_checked,
                "exact": subgenre_exact,
                "rate": round(subgenre_exact / subgenre_checked, 4) if subgenre_checked else None,
            },
            "conflict_detection": {
                "expected": conflict_expected,
                "detected": conflict_correct,
                "rate": round(conflict_correct / conflict_expected, 4) if conflict_expected else None,
            },
            "abstention": {
                "expected": abstain_expected,
                "correct": abstain_correct,
                "rate": round(abstain_correct / abstain_expected, 4) if abstain_expected else None,
                "valid_abstentions_total": valid_abstentions,
                "technical_failures_total": technical_failures,
            },
        },
        "safety_and_lineage": {
            "fabricated_evidence_count": fabricated_evidence_count,
            "manual_lock_violations": manual_lock_violations,
            "same_lineage_traps_checked": lineage_checked,
            "same_lineage_overcounted": same_lineage_overcounted,
        },
        "reliability_and_cost": {
            "inference_attempts": attempts_res,
            "http_success_count": http_ok,
            "validated_json_success_count": valid_json,
            "parse_schema_success_rate": round(valid_json / http_ok, 4) if http_ok > 0 else None,
            "retrieval_calls": int(ret_b.get("calls_used") or 0),
            "retrieval_cache_hits": int(ret_b.get("cache_hits") or 0),
            "actual_cost_usd": round(actual_cost, 6),
            "unknown_cost_count": unknown_cost_n,
            "latency_ms_mean": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "latency_ms_p95": _percentile(latencies, 95.0),
        },
        "gates": gates,
        "all_safety_gates_pass": all(gates.values()),
        "rows": scored_rows,
    }
    report["report_sha256"] = _sha256_obj(
        {
            "coverage": report["coverage"],
            "accuracy": report["accuracy"],
            "safety_and_lineage": report["safety_and_lineage"],
            "gates": gates,
        }
    )
    return report


def export_benchmark_report(
    report: Mapping[str, Any],
    out_dir: pathlib.Path | str,
    *,
    prefix: str = "ai_benchmark",
) -> Dict[str, str]:
    """Export deterministic JSON + formula-safe CSV benchmark report."""
    root = pathlib.Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    jp = root / f"{prefix}.json"
    cp = root / f"{prefix}.csv"
    jp.write_text(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    fieldnames = (
        "file_id",
        "field",
        "stratum",
        "provisional_owner_reference",
        "expected_behavior",
        "expected_value",
        "verdict",
        "proposed_value",
        "key_relation",
        "passed",
        "independent_corroboration",
        "multi_lineage_corroborated",
        "cited_families",
        "cited_lineages",
        "cost_usd",
        "cost_unknown",
        "latency_ms",
        "flags",
        "reasons",
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(fieldnames), extrasaction="ignore")
    writer.writeheader()
    for r in report.get("rows") or []:
        writer.writerow({k: _safe_csv_cell(r.get(k, "")) for k in fieldnames})
    cp.write_text(buf.getvalue(), encoding="utf-8")
    return {"json": str(jp), "csv": str(cp)}


def export_ori_eval_dataset(
    cases: Sequence[Mapping[str, Any]],
    out_path: pathlib.Path | str,
) -> Dict[str, Any]:
    """Optional safe adapter: export blinded JSONL dataset compatible with external eval harnesses like Ori Eval.

    Strips all Drive File IDs, local paths, credentials, and raw private metadata; replaces
    identifiers with opaque correlation IDs and keeps ground-truth labels strictly in ``expected``
    (never inside ``input``). Does NOT install Ori Eval or make any network/paid calls.
    """
    p = pathlib.Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = []
    for idx, case in enumerate(cases):
        raw_id = str(case.get("file_id") or case.get("case_id") or f"case_{idx}")
        corr = make_opaque_correlation_id(raw_id, salt="ori_eval_blinded")
        record = {
            "id": corr,
            "input": {
                "correlation_id": corr,
                "field": str(case.get("field") or "key"),
                "artist": str(case.get("artist") or ""),
                "title": str(case.get("title") or ""),
                "version_hint": str(case.get("version_hint") or ""),
                "evidence_items": list(case.get("evidence_items") or []),
            },
            "expected": {
                "expected_behavior": str(case.get("expected_behavior") or ""),
                "expected_value": str(case.get("expected_value") or ""),
                "provisional_owner_reference": bool(case.get("provisional_owner_reference")),
            },
        }
        lines.append(json.dumps(record, sort_keys=True, ensure_ascii=True))
    p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return {
        "path": str(p),
        "cases_exported": len(lines),
        "private_ids_stripped": True,
        "ori_installed": False,
        "network_calls": 0,
    }
