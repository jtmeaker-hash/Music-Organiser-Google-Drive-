"""Read-only schema migration impact preview (v2.2.0).

Answers "what would `musicvault migrate` change?" without taking a write lock, creating a backup,
adding a table or touching a row. The real migrate path is unchanged: verified backup first, then
schema 3 -> 4, idempotent on every later open.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List

from ..db import SCHEMA_VERSION

_WOULD_ADD_V4 = (
    "key_research_runs",
    "key_research_work",
    "manual_field_locks",
    "vault_folder_creations",
)
_COUNT_TABLES = (
    "tracks",
    "candidates",
    "field_decisions",
    "acoustic_analyses",
    "research_runs",
)


def _tables(conn: sqlite3.Connection) -> set:
    return {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def build_migration_impact(db_path: Path) -> Dict[str, Any]:
    """Describe the pending migration using a read-only connection."""
    path = Path(db_path)
    impact: Dict[str, Any] = {
        "db_path": str(path),
        "exists": path.exists(),
        "read_only": True,
        "mutations_performed": False,
        "schema_version": 0,
        "target_schema_version": SCHEMA_VERSION,
        "migration_required": False,
        "backup_required": False,
        "tables_to_add": [],
        "existing_v4_tables": [],
        "row_counts": {},
        "analyzer_versions": {},
        "acoustic_row_statuses": {},
        "projected_evidence": {},
        "notes": [],
    }
    if not path.exists() or path.stat().st_size == 0:
        impact["notes"].append("database does not exist yet; a fresh schema-4 database would be created")
        impact["migration_required"] = True
        impact["tables_to_add"] = list(_WOULD_ADD_V4)
        return impact

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = _tables(conn)
        version = 1
        if "schema_migrations" in tables:
            row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            if row and row[0] is not None:
                version = int(row[0])
        impact["schema_version"] = version
        impact["migration_required"] = version < SCHEMA_VERSION
        impact["backup_required"] = bool(impact["migration_required"])
        impact["existing_v4_tables"] = sorted(t for t in _WOULD_ADD_V4 if t in tables)
        impact["tables_to_add"] = sorted(t for t in _WOULD_ADD_V4 if t not in tables)
        for name in _COUNT_TABLES:
            if name in tables:
                try:
                    impact["row_counts"][name] = int(
                        conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                    )
                except sqlite3.Error:
                    impact["row_counts"][name] = None
        if "acoustic_analyses" in tables:
            for row in conn.execute(
                "SELECT COALESCE(analyzer_version,'') AS version, status, COUNT(*) AS n "
                "FROM acoustic_analyses GROUP BY analyzer_version, status"
            ):
                version_key = str(row["version"] or "missing")
                impact["analyzer_versions"][version_key] = (
                    int(impact["analyzer_versions"].get(version_key, 0)) + int(row["n"])
                )
                status_key = str(row["status"] or "unknown")
                impact["acoustic_row_statuses"][status_key] = (
                    int(impact["acoustic_row_statuses"].get(status_key, 0)) + int(row["n"])
                )
        if "acoustic_analyses" in tables:
            # v2.2.0 keeps BPM from a 2.0.7 row and only requires targeted key reanalysis.
            current = 0
            key_only = 0
            total = 0
            for row in conn.execute(
                "SELECT analyzer_version, status, COUNT(*) AS n FROM acoustic_analyses "
                "GROUP BY analyzer_version, status"
            ):
                total += int(row["n"])
                if str(row["status"]) != "completed":
                    continue
                parts: List[int] = []
                for piece in str(row["analyzer_version"] or "").split("."):
                    try:
                        parts.append(int(piece))
                    except ValueError:
                        parts = []
                        break
                if not parts:
                    key_only += int(row["n"])
                elif tuple(parts) >= (2, 2, 0):
                    current += int(row["n"])
                elif tuple(parts) >= (2, 0, 7):
                    key_only += int(row["n"])
            impact["projected_evidence"] = {
                "analyses_total": total,
                "bpm_key_current": current,
                "bpm_preserved_key_reanalysis": key_only,
                "failed_or_incomplete": int(
                    sum(v for k, v in impact["acoustic_row_statuses"].items() if k != "completed")
                ),
                "reanalysis_policy": "BPM preserved at 2.0.7+; key requires 2.2.0",
            }
        if version >= SCHEMA_VERSION:
            impact["notes"].append("schema is already current; no backup or table change would occur")
        elif version < 3:
            impact["notes"].append("legacy schema will be rebuilt into schema 3 first, then 4")
        else:
            impact["notes"].append("additive schema 3 -> 4; existing rows are not rewritten")
        impact["notes"].append("acoustic rows are never deleted; compatibility is evaluated per field")
    finally:
        conn.close()
    return impact


def migration_impact_lines(impact: Dict[str, Any]) -> List[str]:
    lines = [
        "=== MIGRATION IMPACT PREVIEW (READ-ONLY) ===",
        f"  Database:        {impact['db_path']}",
        f"  Schema:          {impact['schema_version']} -> {impact['target_schema_version']}",
        f"  Migration due:   {impact['migration_required']}",
        f"  Verified backup: {'required' if impact['backup_required'] else 'not required'}",
    ]
    if impact["tables_to_add"]:
        lines.append(f"  Tables to add:   {', '.join(impact['tables_to_add'])}")
    if impact["existing_v4_tables"]:
        lines.append(f"  Already present: {', '.join(impact['existing_v4_tables'])}")
    if impact["row_counts"]:
        counts = ", ".join(f"{k}={v}" for k, v in impact["row_counts"].items())
        lines.append(f"  Rows:            {counts}")
    projected = impact.get("projected_evidence") or {}
    if projected:
        lines.append(
            "  Acoustic:        "
            f"current={projected.get('bpm_key_current', 0)}, "
            f"bpm-preserved/key-due={projected.get('bpm_preserved_key_reanalysis', 0)}, "
            f"failed={projected.get('failed_or_incomplete', 0)}"
        )
        lines.append(f"  Reanalysis:      {projected.get('reanalysis_policy', '')}")
    for note in impact.get("notes") or []:
        lines.append(f"  Note:            {note}")
    return lines
