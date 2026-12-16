"""Metrics, coverage and export reports for MusicVault V3 (non-acoustic)."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from . import V3_PACKAGE_VERSION, V3_SCHEMA_ID, V3_SCHEMA_VERSION
from .audit import is_excluded_family
from .schema import V3Database
from .taxonomy import AMBIGUOUS_SUBGENRES, OWNER_TAXONOMY, validate_taxonomy
from .util import canonical_json, utc_iso, write_csv, write_json

METRICS_VERSION = "v3_metrics_1"
FIELDS = ("bpm", "key", "genre", "subgenre")
FIELD_STATES = ("verified", "accepted", "manual", "candidate", "conflict", "held", "missing")
ACCEPTED_STATES = ("verified", "accepted", "manual")

REFERENCE_CASES = [
    {"label": "Coone - Dum", "file_id": "1ZdBM00sQZrtAam5RY8oGtaD12CR5GyRg", "reference_bpm": 155, "reference_key": "1A"},
    {"label": "Act of Rage - Living Fast", "file_id": "1v3jdlhhx3hqfY6ivYBut3DcJxKsu6gSL", "reference_bpm": 158, "reference_key": "11A"},
    {"label": "Saving Light - Hixxy Remix", "file_id": "1KqNjpI4iSZOYIZu603LA_tKE8YYBHIZR", "reference_bpm": 170, "reference_key": "9A"},
    {"label": "Da Tweekaz - Escape", "file_id": "1GkIEprocNQBGvt-wsxMSz3qm6Ruhz1VY"},
    {"label": "Bumloco & THRYZE - Endless Days", "file_id": "1Wji3cv5j1YhDRqY-pc1M0lFa2YUjFoQ8"},
    {"label": "PEYGAN - Bouncin 2 Tha Beat", "file_id": "16tDLeYtrUl1ec3kNsybczgRAD8Z6KK--"},
]


def field_coverage(db: V3Database) -> Dict[str, Any]:
    with db.reader() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        counts = {f: {s: 0 for s in FIELD_STATES} for f in FIELDS}
        for r in conn.execute("SELECT field_name, state, COUNT(*) n FROM field_decisions GROUP BY field_name, state").fetchall():
            f = str(r["field_name"])
            if f in counts and str(r["state"]) in counts[f]:
                counts[f][str(r["state"])] = int(r["n"])
        # Ensure missing counts include files with no decision row.
        for f in FIELDS:
            decided = sum(counts[f].values())
            if decided < total:
                counts[f]["missing"] += total - decided
        states = {}
        for f in FIELDS:
            covered = sum(counts[f][s] for s in ACCEPTED_STATES)
            states[f] = {
                "counts": counts[f],
                "total_exact_ids": total,
                "accepted_equivalent": covered,
                "coverage_percent": round((covered / total * 100.0) if total else 0.0, 2),
                "remaining_research_or_review": total - covered,
                "definition": "accepted_equivalent = accepted + verified + manual by exact Drive ID; candidate/held/conflict/missing need review/research.",
            }
        ledger = {str(r["disposition"]): int(r["n"]) for r in conn.execute("SELECT disposition, COUNT(*) n FROM migration_ledger GROUP BY disposition").fetchall()}
        excluded = int(conn.execute("SELECT COUNT(*) FROM migration_ledger WHERE disposition LIKE 'excluded_%'").fetchone()[0])
        evidence = int(conn.execute("SELECT COUNT(*) FROM evidence WHERE COALESCE(is_stale,0)=0").fetchone()[0])
    return {
        "metrics_version": METRICS_VERSION,
        "generated_utc": utc_iso(),
        "schema_version": V3_SCHEMA_VERSION,
        "v3_version": V3_PACKAGE_VERSION,
        "total_exact_ids": total,
        "fields": states,
        "non_acoustic_evidence_rows": evidence,
        "migration_ledger_dispositions": ledger,
        "excluded_history_rows": excluded,
    }


def coverage_rows(db: V3Database) -> List[Dict[str, Any]]:
    cov = field_coverage(db)
    rows: List[Dict[str, Any]] = []
    for field in FIELDS:
        info = cov["fields"][field]
        for state in FIELD_STATES:
            rows.append({
                "field": field, "state": state, "count": info["counts"][state],
                "total_exact_ids": info["total_exact_ids"],
                "accepted_equivalent": info["accepted_equivalent"],
                "coverage_percent": info["coverage_percent"],
            })
    return rows


def dashboard_metrics(db: V3Database) -> Dict[str, Any]:
    cov = field_coverage(db)
    with db.reader() as conn:
        total = cov["total_exact_ids"]
        membership = {str(r["membership_status"]): int(r["n"]) for r in conn.execute("SELECT membership_status, COUNT(*) n FROM files GROUP BY membership_status").fetchall()}
        roots = {str(r["observed_root_role"]): int(r["n"]) for r in conn.execute("SELECT observed_root_role, COUNT(*) n FROM files GROUP BY observed_root_role").fetchall()}
        org = {str(r["physical_status"]): int(r["n"]) for r in conn.execute("SELECT physical_status, COUNT(*) n FROM organisation_state GROUP BY physical_status").fetchall()}
        org_planned = int(conn.execute("SELECT COUNT(*) FROM organisation_state WHERE desired_path <> ''").fetchone()[0])
        org_verified = int(conn.execute("SELECT COUNT(*) FROM organisation_state WHERE physical_status='verified'").fetchone()[0])
        routes_ready = int(conn.execute("SELECT COUNT(*) FROM files f JOIN organisation_state o ON o.file_id=f.file_id WHERE o.desired_parent <> '' AND f.membership_status='active'").fetchone()[0])
        dup_links = int(conn.execute("SELECT COUNT(*) FROM legacy_duplicate_links").fetchone()[0])
        unresolved_conflicts = int(conn.execute("SELECT COUNT(*) FROM metadata_conflicts WHERE resolved=0").fetchone()[0])
        locks = int(conn.execute("SELECT COUNT(*) FROM manual_locks").fetchone()[0])
        rules = int(conn.execute("SELECT COUNT(*) FROM artist_rules").fetchone()[0])
        last_updated = conn.execute("SELECT MAX(updated_utc) FROM field_decisions").fetchone()[0] or ""
        runs = [dict(r) for r in conn.execute("SELECT run_id, status, source_sha256, updated_utc FROM migration_runs ORDER BY updated_utc DESC LIMIT 1").fetchall()]
    return {
        "metrics_version": METRICS_VERSION,
        "generated_utc": utc_iso(),
        "total_exact_ids": total,
        "membership": membership,
        "root_roles": roots,
        "field_states": {f: cov["fields"][f]["counts"] for f in FIELDS},
        "field_coverage_percent": {f: cov["fields"][f]["coverage_percent"] for f in FIELDS},
        "accepted_equivalent": {f: cov["fields"][f]["accepted_equivalent"] for f in FIELDS},
        "remaining_research_or_review": {f: cov["fields"][f]["remaining_research_or_review"] for f in FIELDS},
        "organisation": {
            "planned": int(org.get("planned", 0)),
            "verified": int(org.get("verified", 0)),
            "held": int(org.get("held", 0)),
            "unplaced": int(org.get("unplaced", 0)),
            "moved": int(org.get("moved", 0)),
            "rolled_back": int(org.get("rolled_back", 0)),
            "route_ready_with_parent": routes_ready,
            "projected_route_count": org_planned,
            "status_counts": org,
        },
        "duplicate_links": dup_links,
        "unresolved_conflicts": unresolved_conflicts,
        "manual_locks": locks,
        "artist_rules": rules,
        "last_updated_utc": str(last_updated),
        "latest_migration": runs[0] if runs else None,
        "no_acoustic_runtime": True,
    }


def migration_summary(db: V3Database) -> Dict[str, Any]:
    with db.reader() as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM migration_runs ORDER BY updated_utc DESC").fetchall()]
        steps = [dict(r) for r in conn.execute("SELECT * FROM migration_steps ORDER BY step_name").fetchall()]
        ledger = [dict(r) for r in conn.execute(
            "SELECT disposition, field_name, COUNT(*) n FROM migration_ledger GROUP BY disposition, field_name ORDER BY disposition, field_name"
        ).fetchall()]
        excluded_reasons = [dict(r) for r in conn.execute(
            "SELECT reason, COUNT(*) n FROM migration_ledger WHERE disposition LIKE 'excluded_%' GROUP BY reason ORDER BY n DESC"
        ).fetchall()]
        mapped = {str(r["source_table"]): int(r["n"]) for r in conn.execute(
            "SELECT source_table, COUNT(DISTINCT source_key) n FROM migration_map GROUP BY source_table"
        ).fetchall()}
    return {
        "runs": runs,
        "steps": steps,
        "ledger_by_disposition_and_field": ledger,
        "excluded_reasons": excluded_reasons,
        "mapped_distinct_source_rows": mapped,
    }


def reference_benchmarks(db: V3Database) -> List[Dict[str, Any]]:
    """Inspect owner reference cases without manufacturing values or automatic locks."""
    cases: List[Dict[str, Any]] = []
    with db.reader() as conn:
        for case in REFERENCE_CASES:
            fid = case["file_id"]
            fr = conn.execute("SELECT * FROM files WHERE file_id=?", (fid,)).fetchone()
            if not fr:
                cases.append({**case, "present_in_db": False, "note": "Not present in migrated DB; no synthetic match manufactured."})
                continue
            decisions = {str(r["field_name"]): dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id=?", (fid,)).fetchall()}
            locks = {str(r["field_name"]): dict(r) for r in conn.execute("SELECT * FROM manual_locks WHERE file_id=?", (fid,)).fetchall()}
            evidence = [dict(r) for r in conn.execute(
                "SELECT field_name, source_family, provider, value_text, confidence, identity_scope, verification, source_reference, source_url, is_stale FROM evidence WHERE file_id=? ORDER BY field_name, source_family", (fid,)
            ).fetchall()]
            ledger = [dict(r) for r in conn.execute(
                "SELECT field_name, disposition, reason, legacy_value_json FROM migration_ledger WHERE file_id=? AND source_table IN ('field_decisions','field_state','candidates') ORDER BY field_name, disposition LIMIT 20", (fid,)
            ).fetchall()]
            families = {f: {"state": d.get("state"), "value": d.get("value"), "reason": d.get("reason"), "confidence": d.get("confidence")} for f, d in decisions.items()}
            cases.append({
                **case,
                "present_in_db": True,
                "artist": str(fr["embedded_artist"] or ""),
                "title": str(fr["embedded_title"] or ""),
                "files": decisions,
                "manual_locks": {f: l.get("value") for f, l in locks.items()},
                "evidence": evidence,
                "ledger": ledger,
                "reference_match": {
                    "bpm_matches": (str(decisions.get("bpm", {}).get("value") or "") == str(case.get("reference_bpm")) if case.get("reference_bpm") else None),
                    "key_matches": (str(decisions.get("key", {}).get("value") or "") == str(case.get("reference_key")) if case.get("reference_key") else None),
                },
                "note": "Reference comparison only; values are not forced or locked.",
            })
    return cases


def taxonomy_report() -> Dict[str, Any]:
    report = validate_taxonomy()
    report["owner_taxonomy"] = {k: list(OWNER_TAXONOMY.get(k, ())) for k in ("Hardstyle", "Hardcore")}
    report["ambiguous_subgenres"] = sorted(info["label"] for info in AMBIGUOUS_SUBGENRES.values())
    report["slowtempo_parent"] = "Hardcore"
    report["hardstyle_subgenres"] = list(OWNER_TAXONOMY.get("Hardstyle", ()))
    report["hardcore_subgenres"] = list(OWNER_TAXONOMY.get("Hardcore", ()))
    return report


def schema_map(db: V3Database) -> Dict[str, Any]:
    with db.reader() as conn:
        tables = []
        for r in conn.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table','index') AND name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall():
            name = str(r["name"])
            item: Dict[str, Any] = {"name": name, "type": str(r["type"])}
            if str(r["type"]) == "table":
                cols = [dict(c) for c in conn.execute(f'PRAGMA table_info("{name}")').fetchall()]
                item["columns"] = [str(c["name"]) for c in cols]
                item["row_count"] = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
                item["has_signal_analysis_name"] = ("acoustic" in name.casefold() or "signal_analysis" in name.casefold())
            tables.append(item)
    return {"schema_version": V3_SCHEMA_VERSION, "schema_id": V3_SCHEMA_ID, "tables_and_indexes": tables}


def export_reports(db: V3Database, export_dir: Path | str) -> Dict[str, Any]:
    out = Path(export_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    cov = field_coverage(db)
    dash = dashboard_metrics(db)
    paths: Dict[str, str] = {}
    paths["field_coverage_json"] = str(write_json(out / "field_coverage.json", cov))
    paths["field_coverage_csv"] = str(write_csv(out / "field_coverage.csv", coverage_rows(db), ["field", "state", "count", "total_exact_ids", "accepted_equivalent", "coverage_percent"]))
    paths["dashboard_json"] = str(write_json(out / "dashboard.json", dash))
    paths["migration_summary_json"] = str(write_json(out / "migration_summary.json", migration_summary(db)))
    paths["benchmarks_json"] = str(write_json(out / "reference_benchmarks.json", reference_benchmarks(db)))
    paths["taxonomy_review_json"] = str(write_json(out / "taxonomy_review.json", taxonomy_report()))
    paths["schema_map_json"] = str(write_json(out / "schema_map.json", schema_map(db)))
    with db.reader() as conn:
        conflicted = [dict(r) for r in conn.execute(
            "SELECT file_id, field_name, existing_value, incoming_value, existing_source, incoming_source, resolved, resolution_note, created_utc FROM metadata_conflicts ORDER BY file_id, field_name"
        ).fetchall()]
        ledger = [dict(r) for r in conn.execute(
            "SELECT file_id, field_name, disposition, reason, legacy_value_json, created_utc FROM migration_ledger ORDER BY file_id, field_name, ledger_id"
        ).fetchall()]
    paths["conflicts_csv"] = str(write_csv(out / "conflicts.csv", conflicted))
    paths["migration_ledger_csv"] = str(write_csv(out / "migration_ledger.csv", ledger))
    return {"export_dir": str(out), "files": paths, "generated_utc": utc_iso()}
