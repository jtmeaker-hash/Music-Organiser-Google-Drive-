"""Phase 1 read-only discovery, snapshotting and legacy baseline audit for MusicVault V3."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .export import write_csv_unique, write_json_unique
from .util import canonical_json, sha256_file, utc_iso, write_csv, write_json

EXCLUDED_FAMILY_TOKENS = ("acoustic",)
EXCLUDED_FAMILIES = frozenset({"local_acoustic", "acousticbrainz", "local_acoustic_dsp"})


def is_excluded_family(provider: Any, source_family: Any = "") -> bool:
    """True for historical signal-analysis providers that V3 never treats as active evidence."""
    for value in (source_family, provider):
        text = str(value or "").strip().lower()
        if not text:
            continue
        if text in EXCLUDED_FAMILIES:
            return True
        if any(tok in text for tok in EXCLUDED_FAMILY_TOKENS):
            return True
    return False


def snapshot_sqlite(source_db: Path | str, dest_path: Path | str, *, manifest_path: Optional[Path | str] = None) -> Dict[str, Any]:
    """Consistent WAL-aware SQLite snapshot using a read-only source connection + backup API."""
    source = Path(source_db).expanduser()
    dest = Path(dest_path).expanduser()
    if not source.exists() or source.stat().st_size == 0:
        raise FileNotFoundError(f"Source SQLite database does not exist or is empty: {source}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_suffix(dest.suffix + ".tmp")
    if tmp_dest.exists():
        tmp_dest.unlink()
    try:
        src_conn = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
        src_conn.row_factory = sqlite3.Row
        dst_conn = sqlite3.connect(str(tmp_dest), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            integrity = [str(r[0]) for r in dst_conn.execute("PRAGMA integrity_check")]
            fk = [dict(r) for r in dst_conn.execute("PRAGMA foreign_key_check")]
            tables = [
                str(r[0])
                for r in dst_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            counts = {t: int(dst_conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in tables}
            src_conn.close()
        finally:
            dst_conn.close()
    except sqlite3.OperationalError as exc:
        if tmp_dest.exists():
            tmp_dest.unlink()
        raise RuntimeError(f"Source snapshot failed (active writer or database error): {exc}") from exc
    tmp_dest.replace(dest)
    source_sha = sha256_file(source)
    dest_sha = sha256_file(dest)
    manifest = {
        "snapshot_path": str(dest),
        "snapshot_sha256": dest_sha,
        "source_path": str(source),
        "source_sha256": source_sha,
        "source_size": source.stat().st_size,
        "source_mtime_utc": utc_iso(),
        "snapshot_size": dest.stat().st_size,
        "snapshot_utc": utc_iso(),
        "integrity_check": integrity,
        "integrity_ok": integrity == ["ok"],
        "foreign_key_check": fk,
        "foreign_key_ok": not fk,
        "table_counts": counts,
        "table_count": len(tables),
        "method": "sqlite3 read-only URI source + backup API (WAL-aware)",
    }
    out_manifest = Path(manifest_path) if manifest_path else dest.with_suffix(".manifest.json")
    write_json(out_manifest, manifest)
    manifest["manifest_path"] = str(out_manifest)
    return manifest


def discover_schema(db_path: Path | str) -> Dict[str, Any]:
    con = sqlite3.connect(Path(db_path).expanduser().resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        tables = [
            str(r[0])
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        table_map: Dict[str, Any] = {}
        for t in tables:
            cols = [
                {"name": str(r["name"]), "type": str(r["type"] or ""), "notnull": bool(r["notnull"]), "pk": bool(r["pk"])}
                for r in con.execute(f'PRAGMA table_info("{t}")')
            ]
            fks = [
                {
                    "from": str(r["from"]), "table": str(r["table"]), "to": str(r["to"]),
                    "on_update": str(r["on_update"]), "on_delete": str(r["on_delete"]),
                }
                for r in con.execute(f'PRAGMA foreign_key_list("{t}")')
            ]
            indexes = [
                {"name": str(r["name"]), "unique": bool(r["unique"]), "columns": [str(x["name"]) for x in con.execute(f'PRAGMA index_info("{r["name"]}")')]}
                for r in con.execute(f'PRAGMA index_list("{t}")')
            ]
            count = int(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
            table_map[t] = {"columns": cols, "foreign_keys": fks, "indexes": indexes, "row_count": count}
        migrations = []
        if "schema_migrations" in tables:
            migrations = [dict(r) for r in con.execute("SELECT * FROM schema_migrations ORDER BY version")]
        schema_version = 0
        if migrations:
            schema_version = max(int(m.get("version") or 0) for m in migrations)
        elif "tracks" in tables:
            schema_version = 1
        indexes = [
            {"name": str(r["name"]), "table": str(r["tbl_name"]), "sql": str(r["sql"] or "")}
            for r in con.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY name")
        ]
        return {
            "db_path": str(db_path),
            "schema_version": schema_version,
            "schema_migrations": migrations,
            "tables": tables,
            "table_map": table_map,
            "indexes": indexes,
            "views": [str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='view'")],
            "triggers": [str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'")],
        }
    finally:
        con.close()


def _legacy_sheet_rows(sheet_rows: Optional[Sequence[Mapping[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not sheet_rows:
        return out
    for row in sheet_rows:
        fid = str(row.get("file_id") or row.get("Drive File ID") or "").strip()
        if fid:
            out[fid] = dict(row)
    return out


def audit_legacy(
    db_path: Path | str,
    *,
    sheet_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    inventory_ids: Optional[Iterable[str]] = None,
    output_dir: Optional[Path | str] = None,
    sample_limit: int = 50,
    run_stamp: Optional[str] = None,
    cohort: str = "baseline",
) -> Dict[str, Any]:
    """Read-only baseline audit of a legacy v2 database, optional Sheet rows and inventory IDs."""
    schema = discover_schema(db_path)
    con = sqlite3.connect(Path(db_path).expanduser().resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        tracks = [dict(r) for r in con.execute("SELECT * FROM tracks")]
    except sqlite3.Error as exc:
        con.close()
        raise RuntimeError(f"Legacy tracks table is unreadable: {exc}") from exc
    try:
        tracks_by_id = {str(t["file_id"]): t for t in tracks}
        ids = list(tracks_by_id.keys())
        dup_ids = sorted({str(t["file_id"]) for t in tracks if str(t["file_id"]).count("") < 0})
        # Real duplicate-ID check below (schema should enforce PK but audit explicitly).
        id_counts: Dict[str, int] = {}
        for t in tracks:
            id_counts[str(t.get("file_id") or "")] = id_counts.get(str(t.get("file_id") or ""), 0) + 1
        duplicate_ids = sorted(k for k, v in id_counts.items() if k and v > 1)
        blank_ids = id_counts.get("", 0)

        tables = set(schema["tables"])
        candidates = []
        if "candidates" in tables:
            prov_by_id = {}
            if "candidate_provenance" in tables:
                prov_by_id = {int(r["candidate_id"]): dict(r) for r in con.execute("SELECT * FROM candidate_provenance")}
            for r in con.execute("SELECT * FROM candidates"):
                d = dict(r)
                d["provenance"] = prov_by_id.get(int(d.get("id") or 0), {})
                candidates.append(d)
        field_decisions = [dict(r) for r in con.execute("SELECT * FROM field_decisions")] if "field_decisions" in tables else []
        manual_locks = [dict(r) for r in con.execute("SELECT * FROM manual_field_locks")] if "manual_field_locks" in tables else []
        conflicts = [dict(r) for r in con.execute("SELECT * FROM metadata_conflicts")] if "metadata_conflicts" in tables else []
        acoustic_rows = [dict(r) for r in con.execute("SELECT * FROM acoustic_analyses")] if "acoustic_analyses" in tables else []
        root_membership = [dict(r) for r in con.execute("SELECT * FROM root_membership")] if "root_membership" in tables else []

        # Per-field baseline.
        fields = ("bpm", "key", "genre", "subgenre")
        per_field: Dict[str, Any] = {}
        for field in fields:
            cand_field = []
            for c in candidates:
                family = str(c.get("source_family") or c.get("provider") or "")
                has_value = (
                    (field == "bpm" and c.get("bpm") is not None)
                    or (field == "key" and str(c.get("key") or "").strip())
                    or (field in ("genre", "subgenre") and (c.get("genre_json") or "[]") not in ("", "[]", "null"))
                )
                if not has_value:
                    continue
                key = (
                    "bpm" if field == "bpm" else
                    "key" if field == "key" else
                    "genre"
                )
                # genre/subgenre share candidate genre tags; count once per source row for genre,
                # and treat style tags as subgenre evidence when applicable.
                cand_field.append(c)
            excluded_c = [c for c in cand_field if is_excluded_family(c.get("provider"), c.get("source_family"))]
            eligible_c = [c for c in cand_field if not is_excluded_family(c.get("provider"), c.get("source_family"))]
            decisions_field = [d for d in field_decisions if str(d.get("field_name") or "") == field]
            acoustic_decisions = [
                d for d in decisions_field
                if "acoustic" in str(d.get("reason") or "").casefold()
                or "acoustic" in str(d.get("state") or "").casefold()
                or "acoustic" in str(d.get("level") or "").casefold()
            ]
            locks_field = [l for l in manual_locks if str(l.get("field_name") or "") == field]
            conflicts_field = [c for c in conflicts if str(c.get("field_name") or "") == field and not int(c.get("resolved") or 0)]
            embedded_present = 0
            for t in tracks:
                raw = {
                    "bpm": t.get("embedded_bpm"),
                    "key": t.get("embedded_key"),
                    "genre": t.get("embedded_genre"),
                    "subgenre": t.get("embedded_genre"),
                }.get(field)
                if str(raw or "").strip():
                    embedded_present += 1
            acoustic_value_tracks = 0
            if field == "bpm":
                acoustic_value_tracks = sum(1 for a in acoustic_rows if str(a.get("status") or "completed") == "completed" and a.get("bpm") is not None)
            elif field == "key":
                acoustic_value_tracks = sum(1 for a in acoustic_rows if str(a.get("status") or "completed") == "completed" and str(a.get("key") or "").strip())
            levels = {"HIGH": 0, "MEDIUM": 0, "LOW": 0, "": 0}
            for d in decisions_field:
                lv = str(d.get("level") or "").upper()
                levels[lv if lv in levels else ""] += 1
            per_field[field] = {
                "raw_evidence_rows": len(cand_field),
                "raw_evidence_tracks": len({str(c.get("file_id")) for c in cand_field if c.get("file_id")}),
                "embedded_tag_tracks": embedded_present,
                "eligible_evidence_rows": len(eligible_c),
                "eligible_evidence_tracks": len({str(c.get("file_id")) for c in eligible_c if c.get("file_id")}),
                "excluded_signal_analysis_rows": len(excluded_c),
                "excluded_signal_analysis_tracks": len({str(c.get("file_id")) for c in excluded_c if c.get("file_id")}),
                "durable_decisions": len(decisions_field),
                "durable_non_signal_decisions": len(decisions_field) - len(acoustic_decisions),
                "durable_signal_only_exclusions": len(acoustic_decisions),
                "durable_levels": levels,
                "manual_locks": len(locks_field),
                "unresolved_conflicts": len(conflicts_field),
                "historical_signal_analysis_rows": len(acoustic_rows),
                "historical_signal_analysis_value_tracks": acoustic_value_tracks,
                "missing_tracks_without_embedded_or_eligible_decision": 0,
            }

        # Track counts not trouncing evidence counts.
        for field in fields:
            covered = set()
            if field == "bpm":
                covered |= {str(t["file_id"]) for t in tracks if str(t.get("embedded_bpm") or "").strip()}
            elif field == "key":
                covered |= {str(t["file_id"]) for t in tracks if str(t.get("embedded_key") or "").strip()}
            elif field == "genre":
                covered |= {str(t["file_id"]) for t in tracks if str(t.get("embedded_genre") or "").strip()}
            else:
                covered |= {str(t["file_id"]) for t in tracks if str(t.get("embedded_genre") or "").strip()}
            for c in candidates:
                if is_excluded_family(c.get("provider"), c.get("source_family")):
                    continue
                has = (
                    (field == "bpm" and c.get("bpm") is not None)
                    or (field == "key" and str(c.get("key") or "").strip())
                    or (field in ("genre", "subgenre") and (c.get("genre_json") or "[]") not in ("", "[]", "null"))
                )
                if has:
                    covered.add(str(c.get("file_id")))
            for d in field_decisions:
                if str(d.get("field_name")) == field and "acoustic" not in str(d.get("reason") or "").casefold():
                    covered.add(str(d.get("file_id")))
            per_field[field]["any_raw_or_decision_tracks"] = len(covered & set(ids))
            per_field[field]["missing_tracks_without_embedded_or_eligible_decision"] = len(set(ids) - covered)

        roles: Dict[str, int] = {}
        for r in root_membership:
            roles[str(r.get("role") or "")] = roles.get(str(r.get("role") or ""), 0) + 1
        origin_counts: Dict[str, int] = {}
        for t in tracks:
            key = f"{t.get('record_origin') or 'unknown'}|live_source={int(t.get('is_live_source') or 0)}"
            origin_counts[key] = origin_counts.get(key, 0) + 1
        # Exact duplicate hash groups.
        md5_groups: Dict[str, List[str]] = {}
        for t in tracks:
            md5 = str(t.get("md5") or "").strip()
            if md5:
                md5_groups.setdefault(md5, []).append(str(t["file_id"]))
        duplicate_groups = {k: sorted(v) for k, v in md5_groups.items() if len(v) > 1}
        duplicate_file_count = sum(len(v) for v in duplicate_groups.values())

        # Full outer join by exact Drive file ID.
        sheet_map = _legacy_sheet_rows(sheet_rows)
        inv_set = set(str(x).strip() for x in (inventory_ids or []) if str(x).strip())
        db_set = set(ids)
        sheet_set = set(sheet_map.keys())
        union = db_set | sheet_set | inv_set
        join = {
            "db_count": len(db_set),
            "sheet_count": len(sheet_set),
            "inventory_count": len(inv_set),
            "union_count": len(union),
            "db_only": len(db_set - sheet_set - inv_set),
            "sheet_only": len(sheet_set - db_set - inv_set),
            "inventory_only": len(inv_set - db_set - sheet_set),
            "db_and_sheet": len(db_set & sheet_set),
            "db_and_inventory": len(db_set & inv_set),
            "all_three": len(db_set & sheet_set & inv_set),
            "sheet_without_inventory": len(sheet_set - inv_set),
            "inventory_without_sheet": len(inv_set - sheet_set),
            "duplicate_db_ids": len(duplicate_ids),
            "blank_db_ids": blank_ids,
            "orphan_candidate_rows": sum(1 for c in candidates if str(c.get("file_id") or "") not in db_set),
            "orphan_decision_rows": sum(1 for d in field_decisions if str(d.get("file_id") or "") not in db_set),
            "orphan_lock_rows": sum(1 for l in manual_locks if str(l.get("file_id") or "") not in db_set),
            "orphan_membership_rows": sum(1 for r in root_membership if str(r.get("file_id") or "") not in db_set),
        }

        # DB vs Sheet disagreement for supplied rows.
        sheet_compare: Dict[str, Any] = {"available": bool(sheet_rows), "row_count": len(sheet_map)}
        if sheet_rows:
            agreements = {f: 0 for f in fields}
            differences = {f: 0 for f in fields}
            sheet_only_fields = {f: 0 for f in fields}
            db_only_fields = {f: 0 for f in fields}
            for fid in sorted(db_set & sheet_set):
                t = tracks_by_id[fid]
                row = sheet_map[fid]
                for field in fields:
                    header_alias = {"bpm": "BPM (full)", "key": "Camelot Key", "genre": "Genre", "subgenre": "Subgenre"}.get(field, field)
                    sv = str(row.get(field) or row.get(header_alias) or "").strip()
                    if field == "bpm":
                        dv = str(t.get("embedded_bpm") or "").strip()
                    elif field == "key":
                        dv = str(t.get("embedded_key") or "").strip()
                    elif field == "genre":
                        dv = str(t.get("embedded_genre") or "").strip()
                    else:
                        dv = ""
                    if sv and dv:
                        if sv.casefold() == dv.casefold():
                            agreements[field] += 1
                        else:
                            differences[field] += 1
                    elif sv and not dv:
                        sheet_only_fields[field] += 1
                    elif dv and not sv:
                        db_only_fields[field] += 1
            bpm_rows = [r for r in sheet_map.values() if str(r.get("BPM (full)") or r.get("bpm") or "").strip()]
            key_rows = [r for r in sheet_map.values() if str(r.get("Camelot Key") or r.get("key") or "").strip()]
            both_rows = [r for r in sheet_map.values() if str(r.get("BPM (full)") or r.get("bpm") or "").strip() and str(r.get("Camelot Key") or r.get("key") or "").strip()]
            genre_rows = [r for r in sheet_map.values() if str(r.get("Genre") or r.get("genre") or "").strip()]
            review_re = __import__("re").compile(r"(?i)\(review\)")
            subgenre_clean = [r for r in sheet_map.values() if str(r.get("Subgenre") or r.get("subgenre") or "").strip() and not review_re.search(str(r.get("Subgenre") or r.get("subgenre") or ""))]
            star_rows = [r for r in sheet_map.values() if str(r.get("Review Star") or "").strip()]
            sheet_compare.update({
                "agreements": agreements,
                "differences": differences,
                "sheet_only": sheet_only_fields,
                "db_only": db_only_fields,
                "sheet_baseline": {
                    "unique_drive_ids": len(sheet_map),
                    "bpm_populated": len(bpm_rows),
                    "key_populated": len(key_rows),
                    "bpm_and_key_populated": len(both_rows),
                    "parent_genre_assigned": len(genre_rows),
                    "subgenre_without_review_marker": len(subgenre_clean),
                    "review_stars": len(star_rows),
                },
                "timestamps_note": "Baseline compares embedded DB values to supplied Sheet cells by exact Drive ID; denominators are shared IDs only.",
            })

        # Research terminality vs success (not conflated).
        research_status: Dict[str, int] = {}
        for t in tracks:
            st = str(t.get("research_status") or "unknown")
            research_status[st] = research_status.get(st, 0) + 1

        summary = {
            "audit_utc": utc_iso(),
            "db_path": str(db_path),
            "db_size": Path(db_path).stat().st_size,
            "schema_version": schema["schema_version"],
            "schema_table_count": len(schema["tables"]),
            "schema_tables": schema["tables"],
            "schema_table_map": schema["table_map"],
            "tracks": {
                "total_rows": len(tracks),
                "unique_file_ids": len(ids),
                "duplicate_file_ids": len(duplicate_ids),
                "blank_file_ids": blank_ids,
                "quarantined": sum(1 for t in tracks if int(t.get("quarantined") or 0)),
                "content_stale": sum(1 for t in tracks if int(t.get("content_stale") or 0)),
                "origin_counts": origin_counts,
                "duplicate_md5_groups": len(duplicate_groups),
                "duplicate_md5_files": duplicate_file_count,
                "sample_duplicate_groups": [{"md5": k, "file_ids": v} for k, v in list(duplicate_groups.items())[:sample_limit]],
            },
            "membership": {"root_membership_roles": roles, "root_membership_rows": len(root_membership)},
            "evidence": {
                "candidate_rows": len(candidates),
                "candidate_families": _count_by(candidates, lambda c: str(c.get("source_family") or c.get("provider") or "unknown")),
                "non_signal_candidate_rows": sum(1 for c in candidates if not is_excluded_family(c.get("provider"), c.get("source_family"))),
                "signal_only_candidate_rows": sum(1 for c in candidates if is_excluded_family(c.get("provider"), c.get("source_family"))),
                "field_decisions": len(field_decisions),
                "manual_locks": len(manual_locks),
                "metadata_conflicts": len(conflicts),
                "unresolved_conflicts": sum(1 for c in conflicts if not int(c.get("resolved") or 0)),
                "historical_signal_analysis_rows": len(acoustic_rows),
                "signal_analysis_archived_only": True,
            },
            "per_field": per_field,
            "research": {
                "research_status_counts": research_status,
                "note": "research_status is a terminality/attempt state, not proof of accepted metadata success",
            },
            "sheet_compare": sheet_compare,
            "join": join,
        }
        if output_dir:
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            stamp = str(run_stamp or utc_iso())
            files: Dict[str, str] = {}
            files["baseline_audit_json"] = str(write_json_unique(out, "baseline-audit", summary, run_stamp=stamp, cohort=cohort))
            per_field_rows = [{"field": f, **{k: v for k, v in data.items() if not isinstance(v, (dict, list))}} for f, data in per_field.items()]
            files["baseline_field_coverage_csv"] = str(write_csv_unique(out, "baseline-field-coverage", per_field_rows, run_stamp=stamp, cohort=cohort))
            files["schema_map_json"] = str(write_json_unique(out, "schema-map", schema, run_stamp=stamp, cohort=cohort))
            if duplicate_groups:
                files["duplicate_md5_groups_csv"] = str(write_csv_unique(
                    out, "duplicate-md5-groups",
                    [{"md5": k, "file_ids": ",".join(v), "file_count": len(v)} for k, v in duplicate_groups.items()],
                    run_stamp=stamp, cohort=cohort,
                ))
            summary["artifacts"] = files
            summary["printed_path_instruction"] = f"Audit outputs saved automatically to: {out}"
        con.close()
        return summary
    finally:
        try:
            con.close()
        except Exception:
            pass


def _count_by(rows: Sequence[Mapping[str, Any]], key_fn) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for row in rows:
        k = key_fn(row)
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))
