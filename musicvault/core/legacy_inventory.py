"""Read-only multi-source inventory and provenance capture for legacy reconciliation.

Strictly read-only: performs zero DB writes, zero Sheet writes, zero Drive writes,
and zero default network research calls.

Key invariants:
- Consistent SQLite snapshot via read-only URI + SQLite online backup API (handles WAL).
- Reads ALL Tracks columns (core metadata, identity, subjective fields, states, locks,
  notes, user/suggested/sync columns) plus formulas, protected ranges, and raw
  ``userEnteredValue`` BPM cell types via the v2.2.8.1 contract.
- Discovers and reads auxiliary/historical tabs (Rules, Summary, Move Log, Vault Audit
  variants, Artist_Rules, etc.) using exact Drive File ID joins only; unjoinable rows
  remain ``unlinked_evidence`` and are never merged by filename, size, or title alone.
- Historical text, notes, and prior audit tabs are tagged ``authoritative=False`` and
  never converted into verified values or instructions.
- Separates raw counts, unique file IDs, Sheet rows, DB tracks, live Drive descendants,
  scoped live tracks, and eligible field units.
- Unknown or incomplete Drive listings hold affected routes/orphan checks rather than
  implying absence.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..services.sheets import _col_letter, resolve_tracks_headers
from .bpm_type_audit import audit_bpm_cell_types
from .genre import is_genre_placeholder, is_subgenre_placeholder
from .library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_SOURCE,
    MEMBERSHIP_UNKNOWN,
    MEMBERSHIP_VAULT,
    membership_role_contract,
    normalise_membership_role,
)
from .matcher import norm
from .sheet_live import (
    CELL_FORMULA,
    CELL_PROTECTED,
    CELL_UNKNOWN,
    SheetSnapshot,
    enrich_snapshot_raw_types,
    read_sheet_snapshot,
    snapshot_fingerprint,
)

LEGACY_INVENTORY_VERSION = "v2.2.9_legacy_inventory"

_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,80}$")

# Canonical normalized header aliases for full-field Tracks extraction.
TRACKS_EXTRA_FIELD_ALIASES: Dict[str, Set[str]] = {
    "original_filename": {"originalfilename", "originalname", "originalfile", "filename"},
    "proposed_filename": {"proposedfilename", "targetfilename", "newfilename", "renamedfilename"},
    "source_folder": {"sourcefolder", "folder", "originalfolder", "currentfolder", "path"},
    "audio_format": {"format", "audioformat", "ext", "extension", "codec"},
    "file_size": {"size", "filesize", "sizebytes", "sizemb"},
    "energy": {"energy", "energyrating", "energylevel"},
    "filth": {"filth", "filthrating", "filthlevel"},
    "energy_filth": {"energyfilth", "energyandfilth", "energy/filth"},
    "status": {"processingstatus", "status"},
    "analysis_confidence": {"analysisconfidence", "confidence"},
    "notes": {"notesoverride", "notes", "override", "manualoverride"},
    "drive_url": {"driveurl", "drivefileurl", "url", "fileurl", "link", "drivelink"},
    "title": {"title", "tracktitle", "songtitle"},
    "artist": {"artist", "artists", "primaryartist"},
    "review_star": {"reviewstar"},
    "review_reasons": {"reviewreasons"},
    "bpm_state": {"bpmstate"},
    "key_state": {"keystate"},
    "genre_state": {"genrestate"},
    "subgenre_state": {"subgenrestate"},
    "metadata_lock_json": {"metadatalockjson"},
    "metadata_evidence_summary": {"metadataevidencesummary"},
    "last_review_utc": {"lastreviewutc"},
    "review_status": {"reviewstatus"},
    "secondary_influence": {"secondaryinfluence"},
    "user_genre": {"usergenre"},
    "suggested_genre": {"suggestedgenre"},
    "genre_source": {"genresource"},
    "genre_sync_state": {"genresyncstate"},
    "user_subgenre": {"usersubgenre"},
    "suggested_subgenre": {"suggestedsubgenre"},
    "subgenre_source": {"subgenresource"},
    "subgenre_sync_state": {"subgenresyncstate"},
    "user_key": {"userkey"},
    "suggested_key": {"suggestedkey"},
    "key_source": {"keysource"},
    "key_sync_state": {"keysyncstate"},
}

SUBJECTIVE_AND_PROTECTED_FIELDS: Tuple[str, ...] = (
    "original_filename",
    "proposed_filename",
    "source_folder",
    "audio_format",
    "file_size",
    "energy",
    "filth",
    "energy_filth",
    "status",
    "analysis_confidence",
    "notes",
    "review_star",
    "review_reasons",
    "last_review_utc",
    "review_status",
    "secondary_influence",
    "drive_url",
)

KNOWN_AUXILIARY_TAB_PATTERNS: Tuple[str, ...] = (
    "rules",
    "summary",
    "move log",
    "vault audit",
    "artist_rules",
    "artist rules",
    "rollback",
    "snapshot",
    "legacy",
    "history",
    "audit",
    "export",
)

_DRIVE_ID_HEADER_ALIASES: Set[str] = {
    "id",
    "fileid",
    "driveid",
    "drivefileid",
    "googledriveid",
    "googlefileid",
    "trackid",
}

_MANUAL_STATE_TOKENS: Set[str] = {"USER_LOCKED", "MANUAL_OVERRIDE", "MANUAL", "VERIFIED"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _quote_tab(tab_name: str) -> str:
    raw = str(tab_name or "").strip()
    if not raw:
        return "Tracks"
    if re.fullmatch(r"[A-Za-z0-9_]+", raw):
        return raw
    escaped = raw.replace("'", "''")
    return f"'{escaped}'"


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_valid_drive_file_id(value: Any) -> bool:
    s = _text(value).strip()
    return bool(s and _DRIVE_ID_RE.fullmatch(s))


def create_readonly_sqlite_snapshot(
    source_db_path: pathlib.Path | str,
    dest_db_path: pathlib.Path | str,
) -> Dict[str, Any]:
    """Create a consistent SQLite snapshot using URI read-only mode + online backup API.

    Preserves the source DB and any WAL/SHM journals completely untouched.
    """
    src_path = pathlib.Path(source_db_path).resolve()
    dst_path = pathlib.Path(dest_db_path).resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"Source SQLite DB does not exist: {src_path}")
    if src_path == dst_path:
        raise ValueError("Snapshot destination must be distinct from source DB path")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        dst_path.unlink()

    pre_sha = hashlib.sha256(src_path.read_bytes()).hexdigest()
    src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(dst_path))
    try:
        src_conn.backup(dst_conn)
        integrity = dst_conn.execute("PRAGMA integrity_check").fetchone()
        integrity_status = str(integrity[0]) if integrity else "unknown"
        if integrity_status.lower() != "ok":
            raise RuntimeError(f"Snapshot integrity_check failed: {integrity_status}")
    finally:
        dst_conn.close()
        src_conn.close()

    post_sha = hashlib.sha256(src_path.read_bytes()).hexdigest()
    snap_sha = hashlib.sha256(dst_path.read_bytes()).hexdigest()
    return {
        "source_path": str(src_path),
        "snapshot_path": str(dst_path),
        "source_sha256_before": pre_sha,
        "source_sha256_after": post_sha,
        "source_unchanged": pre_sha == post_sha,
        "snapshot_sha256": snap_sha,
        "integrity_check": integrity_status,
        "created_utc": _utc_now(),
    }


def _safe_table_count(conn: sqlite3.Connection, table_name: str) -> Optional[int]:
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return None


def read_db_inventory(db: Any, config: Any = None) -> Dict[str, Any]:
    """Read-only inventory of SQLite schema, tables, active runs, queues, and membership."""
    with closing(db._get_connection()) as conn:
        conn.row_factory = sqlite3.Row
        tables = sorted(
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        )
        table_counts = {t: _safe_table_count(conn, t) for t in tables}

        schema_version = 0
        if "schema_migrations" in tables:
            row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            if row and row[0] is not None:
                schema_version = int(row[0])

        # Active/recent jobs & approval/rollback manifests
        active_jobs: Dict[str, List[Dict[str, Any]]] = {}
        for tbl, status_col, id_col in (
            ("process_runs", "phase", "id"),
            ("validation_runs", "status", "run_id"),
            ("key_research_runs", "status", "run_id"),
            ("replay_runs", "status", "run_id"),
            ("scan_runs", "status", "scan_id"),
        ):
            if tbl in tables:
                try:
                    rows = conn.execute(
                        f"SELECT {id_col} AS run_id, {status_col} AS status FROM {tbl} ORDER BY rowid DESC LIMIT 10"
                    ).fetchall()
                    active_jobs[tbl] = [dict(r) for r in rows]
                except sqlite3.Error:
                    active_jobs[tbl] = []

        manifest_summary: Dict[str, int] = {}
        if "rollback_manifests" in tables:
            for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM rollback_manifests GROUP BY status"
            ).fetchall():
                manifest_summary[str(r["status"] or "unknown")] = int(r["n"])

        # Membership by exact Drive file ID
        membership_rows_by_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        if "root_membership" in tables:
            for r in conn.execute(
                "SELECT role, root_id, file_id, parent_id, path_json, scan_id, ambiguous FROM root_membership"
            ).fetchall():
                fid = str(r["file_id"] or "").strip()
                if not fid:
                    continue
                path_list: List[str] = []
                raw_pj = _text(r["path_json"]).strip()
                if raw_pj:
                    try:
                        parsed = json.loads(raw_pj)
                        if isinstance(parsed, list):
                            path_list = [str(p) for p in parsed]
                    except ValueError:
                        path_list = []
                membership_rows_by_id[fid].append(
                    {
                        "role": str(r["role"] or ""),
                        "root_id": str(r["root_id"] or ""),
                        "file_id": fid,
                        "parent_id": str(r["parent_id"] or ""),
                        "path": path_list,
                        "scan_id": str(r["scan_id"] or ""),
                        "ambiguous": bool(r["ambiguous"]),
                    }
                )

        membership_contracts: Dict[str, Dict[str, Any]] = {}
        role_counts: Counter = Counter()
        for fid, rows in membership_rows_by_id.items():
            contract = membership_role_contract(rows)
            # Attach path hints & ambiguity flag
            any_amb = any(bool(r.get("ambiguous")) for r in rows)
            if any_amb and contract["role"] != MEMBERSHIP_CONFLICT:
                contract["ambiguous_observation"] = True
            else:
                contract["ambiguous_observation"] = any_amb
            contract["rows"] = rows
            membership_contracts[fid] = contract
            role_counts[contract["role"]] += 1

        # Field decisions breakdown
        decisions_by_field_state: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        if "field_decisions" in tables:
            for r in conn.execute(
                "SELECT field_name, state, COUNT(*) AS n FROM field_decisions GROUP BY field_name, state"
            ).fetchall():
                decisions_by_field_state[str(r["field_name"])][str(r["state"])] = int(r["n"])

        # Manual locks breakdown
        locks_by_field: Dict[str, int] = {}
        if "manual_field_locks" in tables:
            for r in conn.execute(
                "SELECT field_name, COUNT(*) AS n FROM manual_field_locks GROUP BY field_name"
            ).fetchall():
                locks_by_field[str(r["field_name"])] = int(r["n"])

        # Track IDs and embedded metadata coverage
        track_ids: Set[str] = set()
        track_index: Dict[str, Dict[str, Any]] = {}
        if "tracks" in tables:
            for r in conn.execute(
                "SELECT file_id, name, size, parent_id, observed_parent_id, artist, title, "
                "duration, isrc, embedded_bpm, embedded_key, embedded_genre, identity_confidence, "
                "quarantined, content_stale, is_live_source, audio_format, hydration_status, "
                "research_status, version FROM tracks"
            ).fetchall():
                fid = str(r["file_id"] or "").strip()
                if not fid:
                    continue
                track_ids.add(fid)
                track_index[fid] = dict(r)

        # Unresolved conflicts
        unresolved_conflicts: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        if "metadata_conflicts" in tables:
            for r in conn.execute(
                "SELECT file_id, field_name, existing_value, incoming_value, existing_source, incoming_source "
                "FROM metadata_conflicts WHERE resolved = 0"
            ).fetchall():
                unresolved_conflicts[str(r["file_id"])].append(dict(r))

    return {
        "schema_version": schema_version,
        "table_counts": table_counts,
        "tracks_total": len(track_ids),
        "track_ids": sorted(track_ids),
        "track_index": track_index,
        "membership_contracts": membership_contracts,
        "membership_counts": {
            MEMBERSHIP_SOURCE: int(role_counts[MEMBERSHIP_SOURCE]),
            MEMBERSHIP_VAULT: int(role_counts[MEMBERSHIP_VAULT]),
            MEMBERSHIP_CONFLICT: int(role_counts[MEMBERSHIP_CONFLICT]),
            MEMBERSHIP_UNKNOWN: int(role_counts[MEMBERSHIP_UNKNOWN]),
            "unlisted_tracks": len(track_ids - set(membership_contracts.keys())),
        },
        "field_decisions_by_field_state": {k: dict(v) for k, v in decisions_by_field_state.items()},
        "manual_locks_by_field": locks_by_field,
        "unresolved_conflicts_by_id": dict(unresolved_conflicts),
        "active_jobs": active_jobs,
        "rollback_manifest_status_counts": manifest_summary,
        "config_roots": {
            "source_folder_id_configured": bool(getattr(config, "source_folder_id", "") if config else False),
            "vault_folder_id_configured": bool(getattr(config, "vault_folder_id", "") if config else False),
            "sheet_id_configured": bool(getattr(config, "sheet_id", "") if config else False),
            "dry_run": bool(getattr(config, "dry_run", True) if config else True),
            "allow_provisional_moves": bool(getattr(config, "allow_provisional_moves", False) if config else False),
        },
    }


def _read_range_safe(
    reader: Any,
    spreadsheet_id: str,
    range_name: str,
    *,
    render: Optional[str] = None,
) -> Tuple[Optional[List[List[Any]]], str]:
    try:
        if hasattr(reader, "read_values"):
            try:
                rows = reader.read_values(spreadsheet_id, range_name, value_render_option=render)
            except TypeError:
                rows = reader.read_values(spreadsheet_id, range_name)
        elif hasattr(reader, "fetch_master_rows"):
            rows = reader.fetch_master_rows(spreadsheet_id, range_name)
        else:
            return None, "reader exposes no range read method"
        if rows is None:
            return None, f"read of {range_name} returned None"
        if not isinstance(rows, list):
            return None, f"read of {range_name} was not a list"
        return rows, ""
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"[:300]


def _resolve_extra_columns(headers: Sequence[str]) -> Dict[str, int]:
    """Map normalized header names to 0-based column indices for all extended Tracks fields."""
    norm_headers = [norm(h) for h in headers]
    resolved: Dict[str, int] = {}
    for canonical, aliases in TRACKS_EXTRA_FIELD_ALIASES.items():
        matches = [i for i, h in enumerate(norm_headers) if h in aliases]
        if len(matches) == 1:
            resolved[canonical] = matches[0]
        elif len(matches) > 1:
            # Prefer exact alias match on first slot if duplicated header exists
            resolved[canonical] = matches[0]
    return resolved


def _parse_metadata_lock_json(raw_text: str) -> Dict[str, Any]:
    """Parse column W (Metadata Lock JSON); malformed JSON fails closed as locked."""
    s = _text(raw_text).strip()
    if not s:
        return {"present": False, "valid": True, "locked_fields": {}, "raw": ""}
    try:
        parsed = json.loads(s)
    except (TypeError, ValueError):
        return {
            "present": True,
            "valid": False,
            "malformed": True,
            "locked_fields": {"genre": True, "subgenre": True, "bpm": True, "key": True},
            "raw": s,
        }
    if not isinstance(parsed, Mapping):
        return {
            "present": True,
            "valid": False,
            "malformed": True,
            "locked_fields": {"genre": True, "subgenre": True, "bpm": True, "key": True},
            "raw": s,
        }
    locked_fields: Dict[str, Any] = {}
    for field_name in ("genre", "subgenre", "bpm", "key"):
        entry = parsed.get(field_name)
        if entry is True:
            locked_fields[field_name] = {"locked": True, "state": "USER_LOCKED"}
        elif isinstance(entry, Mapping):
            st = _text(entry.get("state")).strip().upper()
            if st in _MANUAL_STATE_TOKENS or entry.get("locked") is True:
                locked_fields[field_name] = {
                    "locked": True,
                    "state": st or "USER_LOCKED",
                    "value": entry.get("value"),
                    "reason": _text(entry.get("reason")),
                }
    return {
        "present": True,
        "valid": True,
        "malformed": False,
        "locked_fields": locked_fields,
        "parsed": dict(parsed),
        "raw": s,
    }


def read_tracks_full_inventory(
    reader: Any,
    spreadsheet_id: str,
    *,
    tab: str = "Tracks",
    max_rows: int = 0,
    inspect_raw_bpm_types: bool = True,
    db: Any = None,
) -> Dict[str, Any]:
    """Read full-field read-only inventory of the Master Tracks tab.

    Combines ``read_sheet_snapshot`` + optional ``enrich_snapshot_raw_types`` (v2.2.8.1)
    with full-row extraction of all metadata, identity, subjective, state, lock, notes,
    and user/suggested/sync columns. Never writes to Sheets.
    """
    snapshot = read_sheet_snapshot(reader, spreadsheet_id, tab=tab, max_rows=max_rows)
    if snapshot.status != "ok":
        return {
            "version": LEGACY_INVENTORY_VERSION,
            "status": snapshot.status,
            "spreadsheet_id": str(spreadsheet_id),
            "tab": str(tab),
            "errors": list(snapshot.errors),
            "rows_by_id": {},
            "duplicate_ids": {},
            "missing_id_rows": [],
            "counts": {},
            "bpm_type_audit": None,
            "read_only": True,
        }

    bpm_enrich: Dict[str, Any] = {"ok": False, "method": "skipped", "checked": 0, "unknown_count": 0}
    bpm_audit_summary: Optional[Dict[str, Any]] = None
    if inspect_raw_bpm_types:
        bpm_ranges = [
            row["cells"]["bpm"].range
            for row in snapshot.rows.values()
            if "bpm" in (row.get("cells") or {}) and row["cells"]["bpm"].range
        ]
        bpm_enrich = enrich_snapshot_raw_types(
            reader,
            snapshot,
            bpm_ranges,
            db=db,
            check_bpm_locks=True,
        )
        # Also run canonical v2.2.8.1 BPM type classification on the already-enriched snapshot
        bpm_audit_summary = _summarize_enriched_bpm_types(snapshot, bpm_enrich)

    # Read full raw row matrix (formatted + formula) to capture every column beyond C:F
    # Count real read-only Sheet API calls: snapshot values + protection metadata + optional BPM raw types + raw & formula ranges
    sheet_read_calls = 1 + (1 if snapshot.protection_read_ok else 0) + (1 if (inspect_raw_bpm_types and bpm_ranges) else 0)
    headers = list(snapshot.headers)
    extra_cols = _resolve_extra_columns(headers)
    last_col = _col_letter(max(27, len(headers)))
    limit = int(max_rows or 0)
    end_row = f"{limit + 1}" if limit > 0 else ""
    range_name = f"{_quote_tab(tab)}!A2:{last_col}{end_row}"
    raw_rows, raw_err = _read_range_safe(reader, spreadsheet_id, range_name)
    sheet_read_calls += 1
    if raw_rows is None:
        raw_rows = []
    formula_rows, _ = _read_range_safe(reader, spreadsheet_id, range_name, render="FORMULA")
    sheet_read_calls += 1

    drive_col = int(snapshot.drive_id_col)
    rows_by_id: Dict[str, Dict[str, Any]] = {}
    duplicate_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    missing_id_entries: List[Dict[str, Any]] = []
    nonblank_rows = 0

    genre_counts: Counter = Counter()
    subgenre_counts: Counter = Counter()
    status_counts: Counter = Counter()
    state_counts: Dict[str, Counter] = {f: Counter() for f in ("genre", "subgenre", "bpm", "key")}
    nonblank_core: Counter = Counter()
    assigned_nonplaceholder: Counter = Counter()

    for offset, raw in enumerate(raw_rows):
        row_num = offset + 2
        vals = list(raw or [])
        if not any(_text(v).strip() for v in vals):
            continue
        nonblank_rows += 1
        fid = _text(vals[drive_col]).strip() if drive_col < len(vals) else ""
        f_vals = list(formula_rows[offset] or []) if (formula_rows is not None and offset < len(formula_rows)) else []

        # Extract all known extended columns
        fields_all: Dict[str, str] = {}
        formula_columns: List[str] = []
        for field_key, col_idx in extra_cols.items():
            val = _text(vals[col_idx]).strip() if col_idx < len(vals) else ""
            fields_all[field_key] = val
            fval = _text(f_vals[col_idx]).strip() if col_idx < len(f_vals) else ""
            if fval.startswith("="):
                formula_columns.append(field_key)

        # Capture any unmapped nonblank columns by header name
        mapped_indices = set(extra_cols.values()) | set(snapshot.columns.values()) | {drive_col}
        unmapped_extras: Dict[str, str] = {}
        for idx, val in enumerate(vals):
            if idx in mapped_indices:
                continue
            txt = _text(val).strip()
            if txt:
                hdr = headers[idx] if idx < len(headers) and headers[idx] else f"col_{_col_letter(idx + 1)}"
                unmapped_extras[hdr] = txt

        if not fid:
            missing_id_entries.append(
                {
                    "row_num": row_num,
                    "original_filename": fields_all.get("original_filename") or fields_all.get("title") or "",
                    "source_folder": fields_all.get("source_folder") or "",
                    "status": fields_all.get("status") or "",
                }
            )
            continue

        snap_row = snapshot.rows.get(fid)
        core_cells: Dict[str, Dict[str, Any]] = {}
        if snap_row is not None and int(snap_row["row_num"]) == row_num:
            for fname, cfact in (snap_row.get("cells") or {}).items():
                core_cells[fname] = cfact.to_dict()
        else:
            # Duplicate ID row (excluded from snapshot.rows) — extract display values read-only
            for fname, slot in (("genre", 2), ("subgenre", 3), ("bpm", 4), ("key", 5)):
                col_i = int(snapshot.columns.get(slot, slot))
                v = _text(vals[col_i]).strip() if col_i < len(vals) else ""
                core_cells[fname] = {
                    "value": v,
                    "state": CELL_UNKNOWN,
                    "row_num": row_num,
                    "col_index_0": col_i,
                    "range": f"{tab}!{_col_letter(col_i + 1)}{row_num}",
                    "detail": "duplicate_file_id_row",
                    "raw_type": "unknown" if v else "empty",
                    "raw_value": v,
                    "locked": False,
                }

        lock_info = _parse_metadata_lock_json(fields_all.get("metadata_lock_json") or "")

        row_record = {
            "file_id": fid,
            "row_num": row_num,
            "drive_id_col_0": drive_col,
            "valid_drive_id_shape": is_valid_drive_file_id(fid),
            "name": fields_all.get("original_filename") or fields_all.get("title") or (snap_row.get("name") if snap_row else "") or "",
            "core_cells": core_cells,
            "fields": fields_all,
            "extra_columns": unmapped_extras,
            "formula_columns": sorted(set(formula_columns)),
            "lock_json": lock_info,
            "is_duplicate_id": fid in snapshot.duplicates,
        }

        if fid in snapshot.duplicates:
            duplicate_rows[fid].append(row_record)
            continue

        rows_by_id[fid] = row_record

        # Marginal stats (never conflated with verified truth)
        g_val = str((core_cells.get("genre") or {}).get("value") or "").strip()
        s_val = str((core_cells.get("subgenre") or {}).get("value") or "").strip()
        b_val = str((core_cells.get("bpm") or {}).get("value") or "").strip()
        k_val = str((core_cells.get("key") or {}).get("value") or "").strip()

        if g_val:
            nonblank_core["genre"] += 1
            genre_counts[g_val] += 1
            if not is_genre_placeholder(g_val):
                assigned_nonplaceholder["genre"] += 1
        if s_val:
            nonblank_core["subgenre"] += 1
            subgenre_counts[s_val] += 1
            if not is_subgenre_placeholder(s_val):
                assigned_nonplaceholder["subgenre"] += 1
        if b_val:
            nonblank_core["bpm"] += 1
            assigned_nonplaceholder["bpm"] += 1
        if k_val:
            nonblank_core["key"] += 1
            assigned_nonplaceholder["key"] += 1

        st_val = fields_all.get("status") or ""
        status_counts[st_val or "<blank>"] += 1
        for fname in ("genre", "subgenre", "bpm", "key"):
            st_col = fields_all.get(f"{fname}_state") or ""
            if st_col:
                state_counts[fname][st_col] += 1

    return {
        "version": LEGACY_INVENTORY_VERSION,
        "status": "ok",
        "spreadsheet_id": str(spreadsheet_id),
        "tab": str(tab),
        "snapshot_fingerprint": snapshot_fingerprint(snapshot),
        "headers": headers,
        "extra_columns_mapped": extra_cols,
        "protected_ranges_count": len(snapshot.protected_ranges),
        "protection_read_ok": bool(snapshot.protection_read_ok),
        "rows_by_id": rows_by_id,
        "duplicate_ids": {k: list(v) for k, v in snapshot.duplicates.items()},
        "duplicate_row_records": dict(duplicate_rows),
        "missing_id_rows": list(snapshot.missing_id_rows),
        "missing_id_entries": missing_id_entries,
        "counts": {
            "nonblank_rows": nonblank_rows,
            "unique_indexed_ids": len(rows_by_id),
            "duplicate_id_keys": len(snapshot.duplicates),
            "missing_id_rows": len(snapshot.missing_id_rows),
            "nonblank_core": dict(nonblank_core),
            "assigned_nonplaceholder": dict(assigned_nonplaceholder),
            "status_distribution": dict(status_counts.most_common(25)),
            "genre_distribution_top": dict(genre_counts.most_common(35)),
            "subgenre_distribution_top": dict(subgenre_counts.most_common(35)),
            "field_state_distribution": {k: dict(v) for k, v in state_counts.items()},
        },
        "bpm_type_enrichment": {
            "ok": bool(bpm_enrich.get("ok")),
            "method": str(bpm_enrich.get("method") or "unavailable"),
            "checked": int(bpm_enrich.get("checked") or 0),
            "unknown_count": int(bpm_enrich.get("unknown_count") or 0),
            "error": str(bpm_enrich.get("error") or ""),
        },
        "bpm_type_audit": bpm_audit_summary,
        "network_read_calls": sheet_read_calls,
        "errors": list(snapshot.errors) + ([raw_err] if raw_err else []),
        "snapshot": snapshot,
        "read_only": True,
    }


def _summarize_enriched_bpm_types(
    snapshot: SheetSnapshot, enrich: Mapping[str, Any]
) -> Dict[str, Any]:
    """Summarize raw BPM cell types directly from the already-enriched snapshot (zero extra API calls)."""
    from .bpm_type_audit import _classify_bpm_cell

    counts: Counter = Counter()
    string_integer_cells: List[Dict[str, Any]] = []
    anomalies: List[Dict[str, Any]] = []
    for fid, row in sorted(snapshot.rows.items()):
        cell = (row.get("cells") or {}).get("bpm")
        if cell is None:
            continue
        raw_type = str(cell.raw_type or ("empty" if not cell.value else "unknown"))
        raw_value = cell.raw_value
        if raw_type == "number" and (raw_value == "" or raw_value is None) and cell.value:
            try:
                fv = float(cell.value)
                raw_value = int(fv) if fv.is_integer() else fv
            except ValueError:
                raw_value = cell.value
        elif raw_type == "string" and (raw_value == "" or raw_value is None) and cell.value:
            raw_value = cell.value
        info = _classify_bpm_cell(
            formatted_value=cell.value,
            raw_type=raw_type,
            raw_value=raw_value,
            cell_state=cell.state,
            locked=bool(cell.locked),
        )
        cat = info["category"]
        counts[cat] += 1
        entry = {
            "file_id": fid,
            "name": str(row.get("name") or ""),
            "row_num": int(row["row_num"]),
            "col_index_0": int(cell.col_index_0),
            "drive_id_col_0": int(snapshot.drive_id_col),
            "range": cell.range,
            "raw_type": raw_type,
            "raw_value": raw_value,
            "formatted_value": cell.value,
            "canonical_int": info["canonical_int"],
            "category": cat,
            "repairable": bool(info["repairable"]),
        }
        if cat == "string_integer":
            string_integer_cells.append(entry)
        elif cat in ("numeric_float", "string_non_integer", "other"):
            anomalies.append(entry)
    return {
        "status": "ok" if enrich.get("ok") else "read_failed",
        "method": str(enrich.get("method") or "unavailable"),
        "rows_audited": len(snapshot.rows),
        "counts": {
            "empty": int(counts["empty"]),
            "numeric_integer": int(counts["numeric_integer"]),
            "numeric_float": int(counts["numeric_float"]),
            "string_integer": int(counts["string_integer"]),
            "string_non_integer": int(counts["string_non_integer"]),
            "formula": int(counts["formula"]),
            "protected": int(counts["protected"]),
            "manual_locked": int(counts["manual_locked"]),
            "unknown": int(counts["unknown"]),
            "other": int(counts["other"]),
        },
        "string_integer_cells": string_integer_cells,
        "anomalies": anomalies,
    }


def _is_auxiliary_tab(title: str, primary_tab: str) -> bool:
    t = str(title or "").strip()
    if not t or t == primary_tab:
        return False
    low = t.lower()
    return any(pat in low for pat in KNOWN_AUXILIARY_TAB_PATTERNS)


def discover_and_read_auxiliary_tabs(
    reader: Any,
    spreadsheet_id: str,
    *,
    primary_tab: str = "Tracks",
    max_rows_per_tab: int = 5000,
) -> Dict[str, Any]:
    """Discover and read historical/auxiliary spreadsheet tabs read-only.

    Only links rows to tracks when an explicit Drive File ID column with valid ID shape exists.
    Rows without safe exact-ID joins are preserved under ``unlinked_evidence`` (never merged by
    filename, size, or title alone). All records are tagged ``authoritative=False``.
    """
    getter = getattr(reader, "get_spreadsheet_metadata", None)
    if not callable(getter):
        return {
            "status": "metadata_unavailable",
            "discovered_tabs": [],
            "inspected_tabs": [],
            "linked_by_file_id": {},
            "unlinked_evidence": [],
            "tab_summaries": {},
            "errors": ["reader does not expose get_spreadsheet_metadata"],
        }

    try:
        meta = getter(spreadsheet_id)
        aux_read_calls = 1
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "read_failed",
            "discovered_tabs": [],
            "inspected_tabs": [],
            "linked_by_file_id": {},
            "unlinked_evidence": [],
            "tab_summaries": {},
            "network_read_calls": 1,
            "errors": [f"{type(exc).__name__}: {exc}"[:300]],
        }

    sheets = (meta or {}).get("sheets") or []
    discovered_tabs = [
        {
            "title": _text((s.get("properties") or {}).get("title")),
            "sheet_id": (s.get("properties") or {}).get("sheetId"),
            "index": (s.get("properties") or {}).get("index"),
        }
        for s in sheets
        if isinstance(s, Mapping)
    ]

    linked_by_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    unlinked: List[Dict[str, Any]] = []
    tab_summaries: Dict[str, Dict[str, Any]] = {}
    inspected_tabs: List[str] = []
    errors: List[str] = []

    for tab_meta in discovered_tabs:
        title = tab_meta["title"]
        if not _is_auxiliary_tab(title, primary_tab):
            continue
        inspected_tabs.append(title)
        qtab = _quote_tab(title)
        rows, err = _read_range_safe(reader, spreadsheet_id, f"{qtab}!A1:AZ{int(max_rows_per_tab)}")
        aux_read_calls += 1
        if rows is None:
            errors.append(f"{title}: {err}")
            tab_summaries[title] = {"status": "read_failed", "error": err, "rows": 0}
            continue
        if not rows:
            tab_summaries[title] = {"status": "empty", "rows": 0, "linked_rows": 0, "unlinked_rows": 0}
            continue

        headers = [_text(h).strip() for h in (rows[0] or [])]
        norm_headers = [norm(h) for h in headers]
        id_col_candidates = [i for i, nh in enumerate(norm_headers) if nh in _DRIVE_ID_HEADER_ALIASES]
        id_col = id_col_candidates[0] if len(id_col_candidates) == 1 else None

        linked_count = 0
        unlinked_count = 0
        for r_idx, raw_row in enumerate(rows[1:], start=2):
            vals = [_text(v).strip() for v in (raw_row or [])]
            if not any(vals):
                continue
            row_dict = {
                (headers[i] if i < len(headers) and headers[i] else f"col_{i + 1}"): vals[i]
                for i in range(len(vals))
                if vals[i] != ""
            }
            record = {
                "tab": title,
                "row_num": r_idx,
                "evidence_class": "legacy_audit",
                "authoritative": False,
                "raw_fields": row_dict,
            }
            fid = vals[id_col] if (id_col is not None and id_col < len(vals)) else ""
            if fid and is_valid_drive_file_id(fid):
                record["file_id"] = fid
                linked_by_id[fid].append(record)
                linked_count += 1
            else:
                record["unlinked_reason"] = (
                    "no_drive_id_column"
                    if id_col is None
                    else ("blank_drive_id" if not fid else "invalid_drive_id_shape")
                )
                unlinked.append(record)
                unlinked_count += 1

        tab_summaries[title] = {
            "status": "ok",
            "headers": headers,
            "drive_id_col_0": id_col,
            "rows": linked_count + unlinked_count,
            "linked_rows": linked_count,
            "unlinked_rows": unlinked_count,
        }

    return {
        "status": "ok",
        "discovered_tabs": discovered_tabs,
        "inspected_tabs": inspected_tabs,
        "linked_by_file_id": dict(linked_by_id),
        "unlinked_evidence": unlinked,
        "tab_summaries": tab_summaries,
        "network_read_calls": aux_read_calls,
        "errors": errors,
    }


def read_live_drive_inventory(
    drive: Any,
    source_root_id: str,
    vault_root_id: str,
    *,
    max_depth: int = 12,
) -> Dict[str, Any]:
    """Read-only recursive live Drive inventory of Source and Vault roots.

    Verifies completeness; any listing error, depth limit, or incomplete search marks
    ``listing_complete = False`` so callers hold affected routes rather than assuming absence.
    """
    if drive is None:
        return {
            "measured": False,
            "listing_complete": False,
            "source_root_id": str(source_root_id or ""),
            "vault_root_id": str(vault_root_id or ""),
            "files_by_id": {},
            "source_ids": [],
            "vault_ids": [],
            "overlap_ids": [],
            "shortcuts": [],
            "inaccessible": [],
            "duplicate_observations": {},
            "folders_by_root": {},
            "depth_limited_folders": [],
            "listing_errors": [],
            "network_read_calls": 0,
            "drive_audio_list_calls": 0,
            "drive_folder_list_calls": 0,
        }

    def _walk_root(root_id: str, role: str) -> Dict[str, Any]:
        files: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        shortcuts: List[Dict[str, Any]] = []
        folders: Dict[str, Dict[str, Any]] = {}
        depth_limited: List[str] = []
        errors: List[str] = []
        visited_folders: Set[str] = set()
        audio_list_calls = 0
        folder_list_calls = 0

        if not str(root_id or "").strip():
            errors.append(f"{role}: root_id not configured")
            return {
                "files": files,
                "shortcuts": shortcuts,
                "folders": folders,
                "depth_limited": depth_limited,
                "errors": errors,
                "complete": False,
                "audio_list_calls": 0,
                "folder_list_calls": 0,
            }

        queue: List[Tuple[str, List[str], List[str], int]] = [(str(root_id), [str(root_id)], [], 0)]
        while queue:
            folder_id, id_chain, name_chain, depth = queue.pop(0)
            if folder_id in visited_folders:
                continue
            visited_folders.add(folder_id)

            # List audio children in this folder
            try:
                if hasattr(drive, "list_audio_children"):
                    audio_list_calls += 1
                    res = drive.list_audio_children(folder_id)
                    if isinstance(res, tuple) and len(res) >= 1:
                        children = res[0] or []
                        stats = res[1] if len(res) > 1 and isinstance(res[1], Mapping) else {}
                        if stats.get("shortcuts"):
                            shortcuts.append(
                                {
                                    "folder_id": folder_id,
                                    "role": role,
                                    "count": int(stats.get("shortcuts") or 0),
                                }
                            )
                    else:
                        children = list(res or [])
                elif hasattr(drive, "list_files_in_folder"):
                    audio_list_calls += 1
                    children = list(drive.list_files_in_folder(folder_id) or [])
                else:
                    errors.append(f"{role}:{folder_id}: drive exposes no audio listing method")
                    children = []
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{role}:{folder_id}: audio listing failed: {type(exc).__name__}: {exc}"[:250])
                children = []

            for item in children:
                fid = _text(item.get("id") if isinstance(item, Mapping) else getattr(item, "id", "")).strip()
                mime = _text(item.get("mimeType") if isinstance(item, Mapping) else getattr(item, "mime_type", "")).strip()
                if mime == "application/vnd.google-apps.shortcut":
                    shortcuts.append({"file_id": fid, "folder_id": folder_id, "role": role})
                    continue
                if not fid:
                    continue
                name = _text(item.get("name") if isinstance(item, Mapping) else getattr(item, "name", "")).strip()
                parents = list(item.get("parents") or [folder_id]) if isinstance(item, Mapping) else [folder_id]
                files[fid].append(
                    {
                        "file_id": fid,
                        "name": name,
                        "role": role,
                        "root_id": str(root_id),
                        "parent_id": folder_id,
                        "parents": parents,
                        "ancestry_ids": list(id_chain),
                        "ancestry_names": list(name_chain),
                        "mime_type": mime,
                        "size": item.get("size") if isinstance(item, Mapping) else None,
                    }
                )

            # List child subfolders (handles both real DriveService Dict[name, List[id]] and List[Dict])
            subfolders_norm: List[Dict[str, str]] = []
            try:
                if hasattr(drive, "get_children_folders"):
                    folder_list_calls += 1
                    raw_sf = drive.get_children_folders(folder_id)
                    if isinstance(raw_sf, Mapping):
                        for sf_name, sf_ids in raw_sf.items():
                            ids_iter = sf_ids if isinstance(sf_ids, (list, tuple, set)) else [sf_ids]
                            for sf_id in ids_iter:
                                sid = _text(sf_id).strip()
                                sname = _text(sf_name).strip()
                                if sid:
                                    subfolders_norm.append({"id": sid, "name": sname})
                    elif isinstance(raw_sf, (list, tuple)):
                        for sf in raw_sf:
                            sid = _text(sf.get("id") if isinstance(sf, Mapping) else getattr(sf, "id", "")).strip()
                            sname = _text(sf.get("name") if isinstance(sf, Mapping) else getattr(sf, "name", "")).strip()
                            if sid:
                                subfolders_norm.append({"id": sid, "name": sname})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{role}:{folder_id}: subfolder listing failed: {type(exc).__name__}: {exc}"[:250])
                subfolders_norm = []

            folders[folder_id] = {
                "folder_id": folder_id,
                "role": role,
                "ancestry_ids": list(id_chain),
                "ancestry_names": list(name_chain),
                "children": list(subfolders_norm),
                "listing_complete": True,
            }

            for sf in subfolders_norm:
                sf_id = sf["id"]
                sf_name = sf["name"]
                if not sf_id:
                    continue
                if depth + 1 > int(max_depth):
                    depth_limited.append(sf_id)
                    continue
                queue.append((sf_id, id_chain + [sf_id], name_chain + [sf_name], depth + 1))

        return {
            "files": files,
            "shortcuts": shortcuts,
            "folders": folders,
            "depth_limited": depth_limited,
            "errors": errors,
            "complete": not errors and not depth_limited,
            "audio_list_calls": audio_list_calls,
            "folder_list_calls": folder_list_calls,
        }

    src = _walk_root(source_root_id, MEMBERSHIP_SOURCE)
    vlt = _walk_root(vault_root_id, MEMBERSHIP_VAULT)

    files_by_id: Dict[str, Dict[str, Any]] = {}
    dup_obs: Dict[str, List[Dict[str, Any]]] = {}
    all_ids = sorted(set(src["files"].keys()) | set(vlt["files"].keys()))
    source_ids: List[str] = []
    vault_ids: List[str] = []
    overlap_ids: List[str] = []

    for fid in all_ids:
        s_obs = list(src["files"].get(fid) or [])
        v_obs = list(vlt["files"].get(fid) or [])
        combined = s_obs + v_obs
        if len(combined) > 1:
            dup_obs[fid] = combined
        in_src = bool(s_obs)
        in_vlt = bool(v_obs)
        if in_src and in_vlt:
            overlap_ids.append(fid)
            role = MEMBERSHIP_CONFLICT
        elif in_src:
            source_ids.append(fid)
            role = MEMBERSHIP_SOURCE if len(s_obs) == 1 else MEMBERSHIP_CONFLICT
        elif in_vlt:
            vault_ids.append(fid)
            role = MEMBERSHIP_VAULT if len(v_obs) == 1 else MEMBERSHIP_CONFLICT
        else:
            role = MEMBERSHIP_UNKNOWN

        primary = combined[0] if combined else {}
        files_by_id[fid] = {
            "file_id": fid,
            "name": primary.get("name") or "",
            "role": role,
            "parent_id": primary.get("parent_id") or "",
            "parents": primary.get("parents") or [],
            "ancestry_ids": primary.get("ancestry_ids") or [],
            "ancestry_names": primary.get("ancestry_names") or [],
            "observations": combined,
            "multi_parent": any(len(o.get("parents") or []) > 1 for o in combined),
        }

    listing_errors = list(src["errors"]) + list(vlt["errors"])
    depth_limited = list(src["depth_limited"]) + list(vlt["depth_limited"])
    listing_complete = bool(src["complete"] and vlt["complete"])

    return {
        "measured": True,
        "listing_complete": listing_complete,
        "source_root_id": str(source_root_id or ""),
        "vault_root_id": str(vault_root_id or ""),
        "files_by_id": files_by_id,
        "source_ids": source_ids,
        "vault_ids": vault_ids,
        "overlap_ids": overlap_ids,
        "shortcuts": list(src["shortcuts"]) + list(vlt["shortcuts"]),
        "inaccessible": [],
        "duplicate_observations": dup_obs,
        "folders_by_root": {
            MEMBERSHIP_SOURCE: src["folders"],
            MEMBERSHIP_VAULT: vlt["folders"],
        },
        "depth_limited_folders": depth_limited,
        "listing_errors": listing_errors,
        "drive_audio_list_calls": int(src["audio_list_calls"] + vlt["audio_list_calls"]),
        "drive_folder_list_calls": int(src["folder_list_calls"] + vlt["folder_list_calls"]),
        "network_read_calls": int(
            src["audio_list_calls"] + vlt["audio_list_calls"] + src["folder_list_calls"] + vlt["folder_list_calls"]
        ),
    }


def build_library_union_inventory(
    *,
    db_inventory: Mapping[str, Any],
    sheet_inventory: Optional[Mapping[str, Any]] = None,
    auxiliary_tabs: Optional[Mapping[str, Any]] = None,
    live_drive_inventory: Optional[Mapping[str, Any]] = None,
    scope: str = "all",
) -> Dict[str, Any]:
    """Build exact Drive-File-ID union inventory across DB, Sheet, live Drive, and legacy tabs.

    Never merges records by filename, size, or title alone. Recording-level duplicate
    candidates (same ISRC or normalized artist+title across distinct file IDs) are surfaced
    for awareness only and never collapsed or deleted.
    """
    sheet_ok = bool(sheet_inventory and sheet_inventory.get("status") == "ok")
    sheet_rows = dict(sheet_inventory.get("rows_by_id") or {}) if sheet_ok else {}
    sheet_dups = dict(sheet_inventory.get("duplicate_ids") or {}) if sheet_ok else {}
    sheet_missing_id_rows = list(sheet_inventory.get("missing_id_rows") or []) if sheet_ok else []

    db_tracks = dict(db_inventory.get("track_index") or {})
    db_memberships = dict(db_inventory.get("membership_contracts") or {})

    aux_linked = dict((auxiliary_tabs or {}).get("linked_by_file_id") or {})

    drive_measured = bool(live_drive_inventory and live_drive_inventory.get("measured"))
    drive_complete = bool(live_drive_inventory and live_drive_inventory.get("listing_complete"))
    drive_files = dict((live_drive_inventory or {}).get("files_by_id") or {}) if drive_measured else {}

    union_ids = sorted(
        set(db_tracks.keys())
        | set(db_memberships.keys())
        | set(sheet_rows.keys())
        | set(sheet_dups.keys())
        | set(drive_files.keys())
        | set(aux_linked.keys())
    )

    orphaned_sheet_rows: List[Dict[str, Any]] = []
    unverified_orphan_candidates: List[Dict[str, Any]] = []
    unindexed_drive_files: List[Dict[str, Any]] = []
    stale_path_records: List[Dict[str, Any]] = []
    scoped_ids: List[str] = []

    isrc_groups: Dict[str, List[str]] = defaultdict(list)
    recording_groups: Dict[Tuple[str, str], List[str]] = defaultdict(list)

    per_id: Dict[str, Dict[str, Any]] = {}
    for fid in union_ids:
        in_db = fid in db_tracks
        in_sheet = fid in sheet_rows
        is_sheet_dup = fid in sheet_dups
        in_drive = fid in drive_files
        in_aux = fid in aux_linked

        db_mem = db_memberships.get(fid)
        drive_rec = drive_files.get(fid)

        # Effective membership role: prefer live Drive when measured, else DB snapshot
        if drive_measured:
            if in_drive:
                effective_role = str(drive_rec.get("role") or MEMBERSHIP_UNKNOWN)
                membership_source = "live_drive"
                if drive_rec.get("multi_parent"):
                    effective_role = MEMBERSHIP_CONFLICT
            elif drive_complete:
                effective_role = "absent_from_live_roots"
                membership_source = "live_drive_complete"
            else:
                effective_role = MEMBERSHIP_UNKNOWN
                membership_source = "live_drive_incomplete"
        elif db_mem is not None:
            effective_role = str(db_mem.get("role") or MEMBERSHIP_UNKNOWN)
            membership_source = "db_membership_snapshot"
        else:
            effective_role = MEMBERSHIP_UNKNOWN
            membership_source = "unmeasured"

        # Scope filtering
        scope_norm = str(scope or "all").strip().lower()
        in_scope = True
        if scope_norm in ("source", "src"):
            in_scope = effective_role == MEMBERSHIP_SOURCE
        elif scope_norm in ("vault", "destination", "dest"):
            in_scope = effective_role == MEMBERSHIP_VAULT
        if in_scope:
            scoped_ids.append(fid)

        # Orphaned Sheet row detection (strictly respects listing completeness)
        if in_sheet and not in_drive and not in_db:
            entry = {
                "file_id": fid,
                "row_num": sheet_rows[fid].get("row_num"),
                "name": sheet_rows[fid].get("name") or "",
                "status": (sheet_rows[fid].get("fields") or {}).get("status") or "",
            }
            if drive_measured and drive_complete:
                orphaned_sheet_rows.append(entry)
            else:
                unverified_orphan_candidates.append(entry)
        elif in_sheet and drive_measured and not in_drive:
            entry = {
                "file_id": fid,
                "row_num": sheet_rows[fid].get("row_num"),
                "name": sheet_rows[fid].get("name") or "",
                "in_db": in_db,
            }
            if drive_complete:
                orphaned_sheet_rows.append(entry)
            else:
                unverified_orphan_candidates.append(entry)

        # Unindexed live Drive files
        if in_drive and (not in_sheet or not in_db):
            unindexed_drive_files.append(
                {
                    "file_id": fid,
                    "name": drive_rec.get("name") or "",
                    "role": drive_rec.get("role") or "",
                    "missing_from_sheet": not in_sheet,
                    "missing_from_db": not in_db,
                }
            )

        # Stale status / path detection (Status="MOVED" does NOT prove live Vault membership!)
        if in_sheet:
            s_fields = sheet_rows[fid].get("fields") or {}
            st_upper = _text(s_fields.get("status")).strip().upper()
            src_folder_text = _text(s_fields.get("source_folder")).strip()
            if st_upper == "MOVED" and effective_role != MEMBERSHIP_VAULT:
                stale_path_records.append(
                    {
                        "file_id": fid,
                        "row_num": sheet_rows[fid].get("row_num"),
                        "reason": "status_moved_without_verified_vault_membership",
                        "sheet_status": s_fields.get("status") or "",
                        "effective_role": effective_role,
                        "membership_source": membership_source,
                    }
                )
            elif effective_role == MEMBERSHIP_VAULT and src_folder_text and "unsorted" in src_folder_text.lower():
                stale_path_records.append(
                    {
                        "file_id": fid,
                        "row_num": sheet_rows[fid].get("row_num"),
                        "reason": "vault_track_has_stale_unsorted_source_folder_text",
                        "sheet_source_folder": src_folder_text,
                        "effective_role": effective_role,
                        "membership_source": membership_source,
                    }
                )

        # Recording-level duplicate awareness (never merged, never deleted)
        if in_db:
            t = db_tracks[fid]
            isrc = _text(t.get("isrc")).strip().upper()
            if isrc:
                isrc_groups[isrc].append(fid)
            art = norm(t.get("artist") or "")
            tit = norm(t.get("title") or "")
            if art and tit:
                recording_groups[(art, tit)].append(fid)

        per_id[fid] = {
            "file_id": fid,
            "in_db": in_db,
            "in_sheet": in_sheet,
            "is_sheet_duplicate": is_sheet_dup,
            "in_live_drive": in_drive,
            "in_auxiliary_tabs": in_aux,
            "effective_role": effective_role,
            "membership_source": membership_source,
            "in_scope": in_scope,
        }

    duplicate_recording_candidates: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, ...]] = set()
    for isrc, fids in sorted(isrc_groups.items()):
        if len(fids) > 1:
            key = tuple(sorted(fids))
            seen_pairs.add(key)
            duplicate_recording_candidates.append(
                {"match_basis": "isrc", "key": isrc, "file_ids": list(key), "auto_merge": False, "auto_delete": False}
            )
    for (art, tit), fids in sorted(recording_groups.items()):
        if len(fids) > 1:
            key = tuple(sorted(fids))
            if key not in seen_pairs:
                duplicate_recording_candidates.append(
                    {
                        "match_basis": "normalized_artist_title",
                        "key": f"{art}::{tit}",
                        "file_ids": list(key),
                        "auto_merge": False,
                        "auto_delete": False,
                    }
                )

    return {
        "version": LEGACY_INVENTORY_VERSION,
        "generated_utc": _utc_now(),
        "scope": scope,
        "union_ids": union_ids,
        "scoped_ids": scoped_ids,
        "per_id": per_id,
        "denominators": {
            "inventory_total_union_ids": len(union_ids),
            "db_tracks_total": len(db_tracks),
            "sheet_rows_nonblank": int(((sheet_inventory or {}).get("counts") or {}).get("nonblank_rows") or 0),
            "sheet_unique_ids": len(sheet_rows),
            "sheet_duplicate_id_keys": len(sheet_dups),
            "sheet_missing_id_rows": len(sheet_missing_id_rows),
            "live_drive_measured": drive_measured,
            "live_drive_listing_complete": drive_complete,
            "live_drive_unique_ids": len(drive_files),
            "live_drive_source_ids": len((live_drive_inventory or {}).get("source_ids") or []),
            "live_drive_vault_ids": len((live_drive_inventory or {}).get("vault_ids") or []),
            "live_drive_overlap_ids": len((live_drive_inventory or {}).get("overlap_ids") or []),
            "db_membership_counts": dict(db_inventory.get("membership_counts") or {}),
            "scoped_tracks": len(scoped_ids),
            "orphaned_sheet_rows_verified": len(orphaned_sheet_rows),
            "orphaned_sheet_rows_unverified_incomplete_listing": len(unverified_orphan_candidates),
            "unindexed_drive_files": len(unindexed_drive_files),
            "stale_path_or_status_rows": len(stale_path_records),
            "duplicate_recording_candidate_groups": len(duplicate_recording_candidates),
            "auxiliary_tabs_linked_ids": len(aux_linked),
            "auxiliary_tabs_unlinked_rows": len((auxiliary_tabs or {}).get("unlinked_evidence") or []),
        },
        "orphaned_sheet_rows": orphaned_sheet_rows,
        "unverified_orphan_candidates": unverified_orphan_candidates,
        "unindexed_drive_files": unindexed_drive_files,
        "stale_path_records": stale_path_records,
        "duplicate_recording_candidates": duplicate_recording_candidates,
        "inventory_digest": _sha256_obj(
            {
                "union_ids": union_ids,
                "scoped_ids": scoped_ids,
                "sheet_fingerprint": (sheet_inventory or {}).get("snapshot_fingerprint") or "",
                "drive_complete": drive_complete,
            }
        ),
    }
