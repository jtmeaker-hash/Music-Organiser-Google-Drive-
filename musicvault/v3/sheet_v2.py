"""Sheet V2 — separate native workbook/Google Sheet service for MusicVault V3.

Title: ``Music Vault - Master Library V2`` with a distinct spreadsheet ID (never the legacy ID).
Local staging is an XLSX workbook with native validations/formulas/protection.  The Google
Sheets adapter uses the same schema and the shared sync service (outbox, CAS, per-cell journal,
exact-ID row lookup, typed values, conflict exposure, resumable batches).
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from . import LEGACY_SHEET_ID, V3_PACKAGE_VERSION, V3_SHEET_TITLE
from .schema import (
    BlankLockValidationError,
    V3Database,
    clear_manual_lock,
    set_field_decision,
    set_manual_lock,
    validate_blank_lock_preconditions,
)
from .taxonomy import (
    AMBIGUOUS_SUBGENRES,
    OWNER_TAXONOMY,
    SUBGENRE_PARENT,
    all_parent_genres,
    classify,
    resolve_parent,
    resolve_subgenre,
    subgenre_options_for_parent,
)
from .util import canonical_bpm_int, canonical_camelot, canonical_json, effective_version_label, norm, safe_filename_component, stable_fingerprint, utc_iso

SHEET_V2_VERSION = "v3_sheet_v2_1"
TITLE = V3_SHEET_TITLE
TAB_TRACKS = "Tracks"
TAB_DASHBOARD = "Dashboard"
TAB_REVIEW = "Review"
TAB_DUPLICATES = "Duplicates"
TAB_ORGANISATION = "Organisation"
TAB_ARTIST_RULES = "Artist Rules"
TAB_MOVE_HISTORY = "Move History"
TAB_SYSTEM_DATA = "System Data"
TAB_SYSTEM_LISTS = "System Lists"
REQUIRED_TABS = [
    TAB_TRACKS, TAB_DASHBOARD, TAB_REVIEW, TAB_DUPLICATES, TAB_ORGANISATION,
    TAB_ARTIST_RULES, TAB_MOVE_HISTORY, TAB_SYSTEM_DATA,
]

# key, header, kind, editable, hidden, width
COLUMNS: List[Dict[str, Any]] = [
    {"key": "file_id", "header": "Drive File ID", "kind": "protected", "editable": False, "hidden": True, "width": 36},
    {"key": "artist", "header": "Artist", "kind": "text", "editable": False, "hidden": False, "width": 24},
    {"key": "title", "header": "Title", "kind": "text", "editable": False, "hidden": False, "width": 32},
    {"key": "version", "header": "Version", "kind": "text", "editable": False, "hidden": False, "width": 20},
    {"key": "original_filename", "header": "Original Filename", "kind": "text", "editable": False, "hidden": True, "width": 36},
    {"key": "genre", "header": "Genre", "kind": "editable", "editable": True, "hidden": False, "width": 22},
    {"key": "subgenre", "header": "Subgenre", "kind": "editable", "editable": True, "hidden": False, "width": 22},
    {"key": "bpm", "header": "BPM", "kind": "integer", "editable": True, "hidden": False, "width": 10},
    {"key": "key", "header": "Camelot Key", "kind": "camelot", "editable": True, "hidden": False, "width": 13},
    {"key": "status", "header": "Review/Status", "kind": "protected", "editable": False, "hidden": False, "width": 16},
    {"key": "actual_location", "header": "Actual Location", "kind": "protected", "editable": False, "hidden": False, "width": 36},
    {"key": "drive_link", "header": "Drive Link", "kind": "protected", "editable": False, "hidden": False, "width": 44},
    {"key": "revision", "header": "Record Revision", "kind": "protected_int", "editable": False, "hidden": False, "width": 12},
    {"key": "authority", "header": "Authority Summary", "kind": "protected", "editable": False, "hidden": False, "width": 48},
    {"key": "genre_lock", "header": "Genre Lock", "kind": "lock", "editable": True, "hidden": False, "width": 12},
    {"key": "subgenre_lock", "header": "Subgenre Lock", "kind": "lock", "editable": True, "hidden": False, "width": 12},
    {"key": "bpm_lock", "header": "BPM Lock", "kind": "lock", "editable": True, "hidden": False, "width": 12},
    {"key": "key_lock", "header": "Key Lock", "kind": "lock", "editable": True, "hidden": False, "width": 12},
    {"key": "notes", "header": "User Notes", "kind": "editable", "editable": True, "hidden": False, "width": 30},
    {"key": "energy", "header": "Energy (optional)", "kind": "editable", "editable": True, "hidden": False, "width": 12},
    {"key": "filth", "header": "Filth (optional)", "kind": "editable", "editable": True, "hidden": False, "width": 12},
    {"key": "projected_route", "header": "Projected Folder Route", "kind": "protected", "editable": False, "hidden": False, "width": 28},
    {"key": "hold_reasons", "header": "Hold Reasons / Warnings", "kind": "protected", "editable": False, "hidden": False, "width": 48},
]
HEADERS = [c["header"] for c in COLUMNS]
HEADER_TO_KEY = {c["header"]: c["key"] for c in COLUMNS}
KEY_TO_COL = {c["key"]: idx for idx, c in enumerate(COLUMNS)}


def _col_letter(n: int) -> str:
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


COL_LETTER = {c["key"]: _col_letter(idx + 1) for idx, c in enumerate(COLUMNS)}


def _col_index(letter: str) -> int:
    """Convert an A1 column letter to a 0-based column index."""
    n = 0
    for ch in str(letter or "").upper():
        if "A" <= ch <= "Z":
            n = n * 26 + (ord(ch) - 64)
    return max(0, n - 1)


def _header_layout(
    values: Sequence[Sequence[Any]],
    *,
    headers: Sequence[str],
    header_to_key: Mapping[str, str],
    tab: str,
    duplicate_prefix: str,
    allow_duplicates: bool = False,
    max_header_scan: int = 50,
) -> Dict[str, Any]:
    """Resolve the header row and exact-ID rows dynamically from Sheet values.

    The header row may be offset below title/blank rows.  Columns are mapped by
    header text, so reordered columns are supported.  Row numbers are always the
    real 1-based Sheet rows, never an assumed offset from the data array.
    """
    required = [str(h).strip() for h in headers]
    header_idx: Optional[int] = None
    header_cells: List[str] = []
    for idx, row in enumerate(values[:max_header_scan]):
        cells = [str(c if c is not None else "").strip() for c in (row or [])]
        if all(h in cells for h in required):
            header_idx = idx
            header_cells = cells
            break
    if header_idx is None:
        raise SheetV2Hold(f"{tab}_header_row_not_found")
    col_map: Dict[str, int] = {}
    for ci, cell in enumerate(header_cells):
        key = header_to_key.get(cell)
        if not key:
            continue
        if key in col_map:
            raise SheetV2Hold(f"{tab}_duplicate_header:{cell}")
        col_map[key] = ci
    missing = [h for h in required if header_to_key.get(h) not in col_map]
    if missing:
        raise SheetV2Hold(f"{tab}_headers_mismatch:{','.join(missing[:5])}")
    id_col = col_map["file_id"]
    rows: List[Tuple[int, List[Any]]] = []
    by_id: Dict[str, Tuple[int, List[Any]]] = {}
    duplicates: set[str] = set()
    for offset, row in enumerate(values[header_idx + 1:], start=header_idx + 2):
        fid = str(row[id_col] if len(row) > id_col and row[id_col] is not None else "").strip()
        if not fid:
            continue
        if fid in by_id:
            duplicates.add(fid)
            if not allow_duplicates:
                raise SheetV2Hold(f"{duplicate_prefix}:{fid}")
            continue
        by_id[fid] = (offset, row)
        rows.append((offset, row))
    return {
        "header_row": header_idx + 1,
        "headers": header_cells,
        "col_map": col_map,
        "rows": rows,
        "by_id": by_id,
        "duplicates": duplicates,
        "last_row": len(values),
    }


def _cell_a1_col(col_idx: int, row_idx: int, *, tab: str = TAB_TRACKS) -> str:
    return f"'{tab}'!{_col_letter(col_idx + 1)}{row_idx}"


def _verify_row_file_id(
    transport: Any,
    spreadsheet_id: str,
    row_idx: int,
    file_id: str,
    id_col: int,
    *,
    tab: str = TAB_TRACKS,
    error: str = "row_position_id_mismatch_on_reread",
) -> List[Any]:
    """Re-read one row immediately before a write and verify its exact Drive ID."""
    rng = f"'{tab}'!A{row_idx}:Z{row_idx}"
    reread = transport.get_values(spreadsheet_id, [rng])
    rr = list(reread.values())[0][0] if reread and list(reread.values())[0] else []
    got = str(rr[id_col] if len(rr) > id_col and rr[id_col] is not None else "").strip()
    if got != str(file_id):
        raise SheetV2Hold(f"{error}:{file_id}!={got}")
    return rr


CANONICAL_KEYS = ["1A", "2A", "3A", "4A", "5A", "6A", "7A", "8A", "9A", "10A", "11A", "12A",
                  "1B", "2B", "3B", "4B", "5B", "6B", "7B", "8B", "9B", "10B", "11B", "12B"]
LOCK_VALUES = ["LOCKED", "CLEAR"]
ENERGY_VALUES = ["", "1", "2", "3", "4", "5", "LOW", "MEDIUM", "HIGH"]

REVIEW_HEADERS = ["Drive File ID", "Artist", "Title", "Field", "State", "Reason", "Suggested Value (not accepted)", "Evidence Families", "Historical/Excluded Note"]
DUPLICATE_HEADERS = ["Drive File ID", "Duplicate File ID", "Kind", "Artist", "Title"]
ORGANISATION_HEADERS = ["Drive File ID", "Desired Parent", "Desired Subgenre", "Desired Path", "Observed Path", "Physical Status", "Plan Digest", "Updated UTC"]
ORGANISATION_KEYS = ["file_id", "desired_parent", "desired_subgenre", "desired_path", "observed_path", "physical_status", "plan_digest", "updated_utc"]
ORGANISATION_HEADER_TO_KEY = dict(zip(ORGANISATION_HEADERS, ORGANISATION_KEYS))
ARTIST_RULES_HEADERS = ["Rule ID", "Artist", "Enabled", "Approval", "Verification", "Preferred", "Discouraged", "Blocked", "Explicit Parent Override", "Explicit Subgenre Override", "Notes"]
MOVE_HISTORY_HEADERS = ["Journal ID", "Job ID", "Operation", "Drive File ID", "Before Parent ID", "After Parent ID", "Before Path", "After Path", "Status", "Detail", "Created UTC"]
SYSTEM_DATA_HEADERS = ["Key", "Value"]


def formula_safe_text(value: Any) -> Any:
    """Prevent spreadsheet formula injection from text (filenames, titles, notes)."""
    if value is None:
        return ""
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    if not text:
        return ""
    if text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _unformula(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith("'") and len(text) > 1:
        return text[1:]
    return text


def drive_url(file_id: str) -> str:
    fid = str(file_id or "").strip()
    return f"https://drive.google.com/file/d/{fid}/view" if fid else ""


def validate_target_sheet_id(spreadsheet_id: str, *, legacy_sheet_id: str = LEGACY_SHEET_ID) -> None:
    sid = str(spreadsheet_id or "").strip()
    if not sid:
        raise SheetV2Error("Missing V3 Sheet ID.")
    if sid == str(legacy_sheet_id or "").strip():
        raise SheetV2Error("Refusing legacy Sheet ID as V3 target.")


MAX_CANARY_SHEET_IDS = 5
SCRATCH_CANARY_TITLE_PREFIX = "MusicVault v3.0.3.1 SCRATCH CANARY"
PLACEHOLDER_VERSION_VALUES = {"", "embedded", "filename", "sheet", "folder", "tag", "local_tag", "unknown"}


def _normalise_canary_sheet_ids(exact_file_ids: Optional[Sequence[str]]) -> Optional[List[str]]:
    if exact_file_ids is None:
        return None
    raw = [str(x).strip() for x in exact_file_ids]
    if not raw or any(not x for x in raw):
        raise SheetV2Hold("canary_file_ids_empty")
    if len(set(raw)) != len(raw):
        raise SheetV2Hold("canary_file_ids_duplicate")
    if len(raw) > MAX_CANARY_SHEET_IDS:
        raise SheetV2Hold(f"canary_cap_exceeded:max_{MAX_CANARY_SHEET_IDS}")
    return sorted(set(raw))


class SheetV2Error(RuntimeError):
    pass


class SheetV2Hold(SheetV2Error):
    """Validation/safety hold; never a success."""


@dataclass
class SheetProjectionRow:
    file_id: str
    values: Dict[str, Any]
    field_states: Dict[str, str]
    field_reasons: Dict[str, str]
    locks: Dict[str, str]
    revision: int
    version_stored: str = ""
    version_placeholder: bool = False


# ---------------------------------------------------------------------------
# Build deterministic projection rows from the V3 DB
# ---------------------------------------------------------------------------


def _decision_state(field: str, decisions: Mapping[Tuple[str, str], Mapping[str, Any]], locks: Mapping[Tuple[str, str], Mapping[str, Any]], fid: str) -> Tuple[str, str, str]:
    if (fid, field) in locks:
        return str(locks[(fid, field)].get("value") or ""), "manual", "manual_lock"
    dec = decisions.get((fid, field))
    if not dec:
        return "", "missing", "no_decision"
    return str(dec.get("value") or ""), str(dec.get("state") or "missing"), str(dec.get("reason") or "")


def build_projection_rows(db: V3Database) -> List[SheetProjectionRow]:
    with db.reader() as conn:
        files = [dict(r) for r in conn.execute("SELECT * FROM files ORDER BY file_id").fetchall()]
        decisions = {(str(r["file_id"]), str(r["field_name"])): dict(r) for r in conn.execute("SELECT * FROM field_decisions").fetchall()}
        locks = {(str(r["file_id"]), str(r["field_name"])): dict(r) for r in conn.execute("SELECT * FROM manual_locks").fetchall()}
        org = {str(r["file_id"]): dict(r) for r in conn.execute("SELECT * FROM organisation_state").fetchall()}
        user = {str(r["file_id"]): dict(r) for r in conn.execute("SELECT * FROM user_track_fields").fetchall()}
        evidence_families: Dict[Tuple[str, str], List[str]] = {}
        for r in conn.execute("SELECT file_id, field_name, source_family FROM evidence WHERE COALESCE(is_stale,0)=0").fetchall():
            k = (str(r["file_id"]), str(r["field_name"]))
            fam = str(r["source_family"] or "")
            if fam and fam not in evidence_families.setdefault(k, []):
                evidence_families[k].append(fam)

    rows: List[SheetProjectionRow] = []
    for fr in files:
        fid = str(fr["file_id"])
        states: Dict[str, str] = {}
        reasons: Dict[str, str] = {}
        vals: Dict[str, str] = {}
        for field in ("genre", "subgenre", "bpm", "key"):
            v, st, reason = _decision_state(field, decisions, locks, fid)
            states[field] = st
            reasons[field] = reason
            # Only reconciled accepted/verified/manual values enter visible metadata columns.
            vals[field] = v if st in ("accepted", "verified", "manual") and v else ""
        # Canonicalise display labels for accepted values.
        if vals["genre"]:
            vals["genre"] = resolve_parent(vals["genre"]).get("canonical") or vals["genre"]
        if vals["subgenre"]:
            vals["subgenre"] = resolve_subgenre(vals["subgenre"]).get("canonical") or vals["subgenre"]
        if vals["bpm"]:
            iv = canonical_bpm_int(vals["bpm"])
            vals["bpm"] = str(iv) if iv is not None else vals["bpm"]
        if vals["key"]:
            vals["key"] = canonical_camelot(vals["key"]) or vals["key"]

        if any(s == "conflict" for s in states.values()):
            status = "conflict"
        elif states["genre"] in ("missing", "candidate", "held", "conflict"):
            status = states["genre"] if states["genre"] != "missing" else ("missing" if not vals["genre"] else "missing")
        elif states["subgenre"] == "conflict" or any(s == "held" for s in states.values()):
            status = "held"
        elif any(s == "candidate" for s in states.values()):
            status = "candidate"
        elif all(s in ("accepted", "verified", "manual") for s in states.values() if s != "missing"):
            if any(s == "manual" for s in states.values()):
                status = "manual"
            elif any(s == "verified" for s in states.values()):
                status = "verified"
            else:
                status = "accepted"
        else:
            status = "candidate" if any(s == "candidate" for s in states.values()) else "missing"

        org_row = org.get(fid, {})
        actual_location = str(org_row.get("observed_path") or fr.get("observed_path") or "")
        projected_route = ""
        if org_row:
            cls_ok = bool(org_row.get("desired_parent")) and str(org_row.get("physical_status")) in ("planned", "eligible", "moved", "verified")
            if cls_ok:
                projected_route = str(org_row.get("desired_path") or "")
        user_row = user.get(fid, {})
        lock_vals = {
            "genre_lock": "LOCKED" if (fid, "genre") in locks else "",
            "subgenre_lock": "LOCKED" if (fid, "subgenre") in locks else "",
            "bpm_lock": "LOCKED" if (fid, "bpm") in locks else "",
            "key_lock": "LOCKED" if (fid, "key") in locks else "",
        }
        # Only expose held/conflict reasons; missing is represented by blank status and reason list.
        hold_parts: List[str] = []
        for field in ("genre", "subgenre", "bpm", "key"):
            if states[field] in ("held", "conflict", "candidate"):
                reason = reasons[field]
                fams = ",".join(sorted(evidence_families.get((fid, field), [])))
                hold_parts.append(f"{field}:{states[field]}:{reason}" + (f" [{fams}]" if fams else ""))
        authority = "|" + "|".join(f"{f}={states[f]}" for f in ("genre", "subgenre", "bpm", "key")) + "|"
        rev_candidates = [1]
        for field in ("genre", "subgenre", "bpm", "key"):
            if (fid, field) in decisions:
                rev_candidates.append(int(decisions[(fid, field)].get("revision") or 1))
            if (fid, field) in locks:
                rev_candidates.append(int(locks[(fid, field)].get("revision") or 1))
        if org_row:
            rev_candidates.append(int(org_row.get("revision") or 1))
        revision = max(rev_candidates)
        stored_version = str(fr.get("embedded_version") or "")
        version_placeholder = stored_version.strip().lower() in PLACEHOLDER_VERSION_VALUES
        row_values = {
            "file_id": fid,
            "artist": str(fr.get("embedded_artist") or ""),
            "title": str(fr.get("embedded_title") or ""),
            "version": effective_version_label(stored_version, fr.get("embedded_title")),
            "original_filename": str(fr.get("file_name") or ""),
            "genre": vals["genre"],
            "subgenre": vals["subgenre"],
            "bpm": int(vals["bpm"]) if vals["bpm"] and canonical_bpm_int(vals["bpm"]) is not None else "",
            "key": vals["key"],
            "status": status,
            "actual_location": actual_location,
            "drive_link": drive_url(fid),
            "revision": revision,
            "authority": authority,
            "genre_lock": lock_vals["genre_lock"],
            "subgenre_lock": lock_vals["subgenre_lock"],
            "bpm_lock": lock_vals["bpm_lock"],
            "key_lock": lock_vals["key_lock"],
            "notes": str(user_row.get("notes") or ""),
            "energy": str(user_row.get("energy") or ""),
            "filth": str(user_row.get("filth") or ""),
            "projected_route": projected_route,
            "hold_reasons": " ; ".join(hold_parts)[:1200],
        }
        rows.append(SheetProjectionRow(
            file_id=fid, values=row_values, field_states=states, field_reasons=reasons,
            locks=lock_vals, revision=revision, version_stored=stored_version,
            version_placeholder=version_placeholder,
        ))
    return rows


def _unformula_value(value: Any) -> Any:
    return _unformula(value) if isinstance(value, str) else value


def classify_engine_cell_change(
    row: SheetProjectionRow, key: str, current_raw: Any, desired: Any
) -> str:
    """Classify a non-editable Sheet cell diff without forcing placeholder overwrites.

    Returns one of: no_difference, placeholder_version_preserved,
    meaningful_sheet_version_preserved, semantic.
    """
    cur_eff = _unformula_value(current_raw)
    des_eff = _unformula_value(desired)
    if _val_str(cur_eff) == _val_str(des_eff):
        return "no_difference"
    if key == "version":
        cur_s = str(cur_eff if cur_eff is not None else "").strip()
        placeholder_row = bool(
            row.version_placeholder
            or str(row.version_stored or "").strip().lower() in PLACEHOLDER_VERSION_VALUES
        )
        if cur_s == "" or cur_s.lower() in PLACEHOLDER_VERSION_VALUES:
            return "placeholder_version_preserved"
        if placeholder_row:
            return "meaningful_sheet_version_preserved"
    return "semantic"


def projection_diff_report(db: V3Database, sheet_values: Sequence[Sequence[Any]]) -> Dict[str, Any]:
    """Build a concise, exact-ID diff report with classification counts before/after."""
    rows = build_projection_rows(db)
    layout = _header_layout(
        sheet_values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet_by_id = layout["by_id"]
    col_map = layout["col_map"]
    counts: Dict[str, int] = {}
    by_key: Dict[str, Dict[str, int]] = {}
    diffs: List[Dict[str, Any]] = []
    sheet_versions: Dict[str, int] = {}
    revisions: Dict[str, int] = {}
    missing_ids = sorted(set(r.file_id for r in rows) - set(sheet_by_id))
    extra_ids = sorted(set(sheet_by_id) - set(r.file_id for r in rows))
    editable_keys = {c["key"] for c in COLUMNS if c["editable"]}
    with db.reader() as conn:
        observed_rev = {
            str(r["file_id"]): str(r["last_observed_value"])
            for r in conn.execute("SELECT file_id, last_observed_value FROM sync_state WHERE column_name='revision'").fetchall()
        }
    for row in rows:
        if row.file_id not in sheet_by_id:
            continue
        ridx, srow = sheet_by_id[row.file_id]
        sv = str(srow[col_map["version"]] if len(srow) > col_map["version"] else "")
        sheet_versions[sv] = sheet_versions.get(sv, 0) + 1
        raw_rev = str(srow[col_map["revision"]] if len(srow) > col_map["revision"] else "")
        revisions[raw_rev] = revisions.get(raw_rev, 0) + 1
        try:
            sheet_obs_rev = int(float(raw_rev)) if raw_rev.strip() else 0
        except Exception:
            sheet_obs_rev = 0
        for key in HEADERS_KEYS_FOR_SYNC:
            if key in ("file_id",):
                continue
            desired: Any = row.values.get(key, "")
            if key == "revision":
                desired = max(int(row.revision), int(observed_rev.get(row.file_id, sheet_obs_rev) or sheet_obs_rev), sheet_obs_rev)
            current_raw = srow[col_map[key]] if len(srow) > col_map[key] else ""
            if key in editable_keys:
                try:
                    current_cmp, _ = _parse_value(key, current_raw)
                except Exception:
                    current_cmp = _unformula_value(current_raw)
                desired_cmp = int(desired) if key == "bpm" and desired not in ("", None) else desired
                if _val_str(current_cmp) == _val_str(desired_cmp):
                    continue
                cls = "semantic_editable_diff"
            else:
                cur_eff = _unformula_value(current_raw)
                des_eff = _unformula_value(desired)
                if _val_str(cur_eff) == _val_str(des_eff):
                    # A raw representation difference (for example a formula-
                    # escaped leading apostrophe) is not a semantic change and
                    # must never be overwritten; keep it in the report by ID.
                    if _val_str(current_raw) != _val_str(desired):
                        cls = "format_normalization_ignored"
                        counts[cls] = counts.get(cls, 0) + 1
                        bk = by_key.setdefault(key, {})
                        bk[cls] = bk.get(cls, 0) + 1
                        diffs.append({
                            "file_id": row.file_id, "row": ridx, "key": key,
                            "classification": cls, "current_raw": current_raw,
                            "current_effective": cur_eff,
                            "projected": desired, "stored_version": row.version_stored,
                            "sheet_revision": sheet_obs_rev, "db_projection_revision": row.revision,
                        })
                    continue
                cls = classify_engine_cell_change(row, key, current_raw, desired)
                if cls == "no_difference":
                    continue
            counts[cls] = counts.get(cls, 0) + 1
            bk = by_key.setdefault(key, {})
            bk[cls] = bk.get(cls, 0) + 1
            diffs.append({
                "file_id": row.file_id, "row": ridx, "key": key,
                "classification": cls, "current_raw": current_raw,
                "current_effective": _unformula_value(current_raw),
                "projected": desired, "stored_version": row.version_stored,
                "sheet_revision": sheet_obs_rev, "db_projection_revision": row.revision,
            })
    return {
        "counts": counts,
        "by_key": by_key,
        "total_diffs": len(diffs),
        "semantic_diffs": counts.get("semantic", 0) + counts.get("semantic_editable_diff", 0),
        "placeholder_version_preserved": counts.get("placeholder_version_preserved", 0),
        "format_normalization_ignored": counts.get("format_normalization_ignored", 0),
        "before": {
            "sheet_version_distribution": sheet_versions,
            "sheet_revision_distribution": revisions,
            "missing_ids": missing_ids[:50],
            "extra_ids": extra_ids[:50],
        },
        "diffs": diffs,
    }


def projection_grid(rows: Sequence[SheetProjectionRow]) -> List[List[Any]]:
    grid: List[List[Any]] = []
    for row in rows:
        vals: List[Any] = []
        for col in COLUMNS:
            key = col["key"]
            v = row.values.get(key, "")
            if key == "bpm" and v not in ("", None):
                try:
                    v = int(v)
                except Exception:
                    pass
            elif col["kind"] in ("text", "editable", "protected") and not isinstance(v, (int, float)):
                v = formula_safe_text(v)
            vals.append(v)
        grid.append(vals)
    return grid


# ---------------------------------------------------------------------------
# Local staging XLSX
# ---------------------------------------------------------------------------


def build_staging_workbook(
    db: V3Database,
    out_path: Path | str,
    *,
    source_fingerprint: str = "",
    source_db: str = "",
    config: Any = None,
) -> Dict[str, Any]:
    """Create and validate a deterministic local XLSX staging template."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill, Protection
        from openpyxl.utils import get_column_letter
        from openpyxl.worksheet.datavalidation import DataValidation
    except Exception as exc:  # pragma: no cover - dependency check
        raise SheetV2Error("openpyxl is required for local Sheet V2 staging export.") from exc

    rows = build_projection_rows(db)
    grid = projection_grid(rows)
    wb = Workbook()
    ws = wb.active
    ws.title = TAB_TRACKS
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")
    ws.append(HEADERS)
    for c in range(1, len(HEADERS) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
    for idx, row in enumerate(grid, start=2):
        for cidx, val in enumerate(row, start=1):
            cell = ws.cell(row=idx, column=cidx, value=val)
            col = COLUMNS[cidx - 1]
            if col["editable"]:
                cell.protection = Protection(locked=False)
            if col["key"] in ("drive_link",):
                cell.hyperlink = str(val)
                cell.style = "Hyperlink"
    last_data_row = max(1, len(grid) + 1)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(HEADERS))}{last_data_row}"
    for idx, col in enumerate(COLUMNS, start=1):
        letter = get_column_letter(idx)
        ws.column_dimensions[letter].width = col["width"]
        if col["hidden"]:
            ws.column_dimensions[letter].hidden = True

    # Hidden System Lists sheet for validations.
    lists = wb.create_sheet(TAB_SYSTEM_LISTS)
    lists.append(["Parent Genres", "Subgenres", "Camelot Keys", "Lock Values", "Pair Parent", "Pair Subgenre", "Energy Values"])
    parents = all_parent_genres()
    subs = [s for p in parents for s in OWNER_TAXONOMY.get(p, ())]
    pairs = [(p, s) for p in parents for s in OWNER_TAXONOMY.get(p, ())]
    max_len = max(len(parents), len(subs), len(CANONICAL_KEYS), len(LOCK_VALUES), len(pairs), len(ENERGY_VALUES), 1)
    for i in range(max_len):
        lists.append([
            parents[i] if i < len(parents) else "",
            subs[i] if i < len(subs) else "",
            CANONICAL_KEYS[i] if i < len(CANONICAL_KEYS) else "",
            LOCK_VALUES[i] if i < len(LOCK_VALUES) else "",
            pairs[i][0] if i < len(pairs) else "",
            pairs[i][1] if i < len(pairs) else "",
            ENERGY_VALUES[i] if i < len(ENERGY_VALUES) else "",
        ])
    lists.sheet_state = "hidden"
    lists.protection.sheet = True

    valid_row_end = max(500, len(grid) + 200)
    row_letter = {c["key"]: get_column_letter(idx + 1) for idx, c in enumerate(COLUMNS)}
    dv_genre = DataValidation(type="list", formula1=f"='{TAB_SYSTEM_LISTS}'!$A$2:$A${len(parents) + 1}", allow_blank=True)
    dv_genre.error = "Use a supported canonical parent genre."
    dv_genre.errorTitle = "Invalid genre"
    dv_genre.add(f"{row_letter['genre']}2:{row_letter['genre']}{valid_row_end}")
    ws.add_data_validation(dv_genre)
    dv_sub = DataValidation(type="list", formula1=f"='{TAB_SYSTEM_LISTS}'!$B$2:$B${len(subs) + 1}", allow_blank=True)
    dv_sub.error = "Use a supported canonical subgenre."
    dv_sub.errorTitle = "Invalid subgenre"
    dv_sub.add(f"{row_letter['subgenre']}2:{row_letter['subgenre']}{valid_row_end}")
    ws.add_data_validation(dv_sub)
    pair_end = len(pairs) + 1
    dv_pair = DataValidation(
        type="custom",
        formula1=f"=OR(${row_letter['subgenre']}2=\"\",COUNTIFS('{TAB_SYSTEM_LISTS}'!$E$2:$E${pair_end},${row_letter['genre']}2,'{TAB_SYSTEM_LISTS}'!$F$2:$F${pair_end},${row_letter['subgenre']}2)>0)",
        allow_blank=True,
    )
    dv_pair.error = "Subgenre does not belong to the selected parent genre."
    dv_pair.errorTitle = "Invalid parent/subgenre pair"
    dv_pair.add(f"{row_letter['subgenre']}2:{row_letter['subgenre']}{valid_row_end}")
    ws.add_data_validation(dv_pair)
    dv_bpm = DataValidation(
        type="custom",
        formula1=f"=OR(${row_letter['bpm']}2=\"\",AND(ISNUMBER(${row_letter['bpm']}2),${row_letter['bpm']}2=INT(${row_letter['bpm']}2),${row_letter['bpm']}2>=1,${row_letter['bpm']}2<=400))",
        allow_blank=True,
    )
    dv_bpm.error = "BPM must be a typed whole integer from 1 to 400."
    dv_bpm.errorTitle = "Invalid BPM"
    dv_bpm.add(f"{row_letter['bpm']}2:{row_letter['bpm']}{valid_row_end}")
    ws.add_data_validation(dv_bpm)
    dv_key = DataValidation(type="list", formula1=f"='{TAB_SYSTEM_LISTS}'!$C$2:$C${len(CANONICAL_KEYS) + 1}", allow_blank=True)
    dv_key.error = "Camelot key must be 1A-12A or 1B-12B."
    dv_key.errorTitle = "Invalid Camelot key"
    dv_key.add(f"{row_letter['key']}2:{row_letter['key']}{valid_row_end}")
    ws.add_data_validation(dv_key)
    for lock_key in ("genre_lock", "subgenre_lock", "bpm_lock", "key_lock"):
        dv_lock = DataValidation(type="list", formula1=f"='{TAB_SYSTEM_LISTS}'!$D$2:$D${len(LOCK_VALUES) + 1}", allow_blank=True)
        dv_lock.error = "Use LOCKED to set a manual lock or CLEAR to remove one."
        dv_lock.errorTitle = "Invalid lock command"
        dv_lock.add(f"{row_letter[lock_key]}2:{row_letter[lock_key]}{valid_row_end}")
        ws.add_data_validation(dv_lock)
    dv_energy = DataValidation(type="list", formula1=f"='{TAB_SYSTEM_LISTS}'!$G$1:$G${len(ENERGY_VALUES)}", allow_blank=True)
    dv_energy.add(f"{row_letter['energy']}2:{row_letter['energy']}{valid_row_end}")
    ws.add_data_validation(dv_energy)

    # Lock engine-owned / protected columns; user-editable fields are unlocked above.
    for col in COLUMNS:
        if not col["editable"]:
            letter = row_letter[col["key"]]
            for r in range(2, last_data_row + 1):
                ws[f"{letter}{r}"].protection = Protection(locked=True)
    ws.protection.sheet = True
    ws.protection.enable()

    # Dashboard with dynamic formulas by exact ID.
    dash = wb.create_sheet(TAB_DASHBOARD)
    dash.append(["MusicVault V3 — Dashboard (dynamic scope by exact Drive ID)"])
    dash.append(["Metric", "Value", "Definition"])
    q = f"'{TAB_TRACKS}'"
    summary_col = row_letter["authority"]
    status_col = row_letter["status"]
    route_col = row_letter["projected_route"]
    max_r = 50000
    metrics = [
        ("Exact ID rows in Tracks", f"=COUNTA({q}!$A$2:$A${max_r})", "Rows with an exact Drive File ID."),
        ("Unique exact Drive IDs", f"=SUMPRODUCT(({q}!$A$2:$A${max_r}<>\"\")/COUNTIF({q}!$A$2:$A${max_r},{q}!$A$2:$A${max_r}&\"\"))", "Distinct exact Drive IDs (never filename identity)."),
        ("Duplicate exact ID rows", f"=COUNTA({q}!$A$2:$A${max_r})-SUMPRODUCT(({q}!$A$2:$A${max_r}<>\"\")/COUNTIF({q}!$A$2:$A${max_r},{q}!$A$2:$A${max_r}&\"\"))", "Must be zero."),
        ("Projected folder route ready", f"=COUNTIF({q}!${route_col}$2:${route_col}${max_r},\"<>\")", "Accepted parent route projected (not executed)."),
        ("Physically verified placement", f"=COUNTIF('{TAB_ORGANISATION}'!$F$2:$F$50000,\"verified\")", "Verified placement from Organisation tab."),
        ("Parent genre accepted/verified/manual", f"=COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|genre=accepted|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|genre=verified|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|genre=manual|*\")", None),
        ("Subgenre accepted/verified/manual", f"=COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|subgenre=accepted|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|subgenre=verified|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|subgenre=manual|*\")", None),
        ("BPM accepted/verified/manual", f"=COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|bpm=accepted|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|bpm=verified|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|bpm=manual|*\")", None),
        ("Key accepted/verified/manual", f"=COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|key=accepted|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|key=verified|*\")+COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|key=manual|*\")", None),
    ]
    for field in ("genre", "subgenre", "bpm", "key"):
        for state in ("accepted", "verified", "manual", "candidate", "conflict", "held", "missing"):
            metrics.append((f"{field} {state}", f"=COUNTIF({q}!${summary_col}$2:${summary_col}${max_r},\"*|{field}={state}|*\")", f"Count by exact ID where {field} state is {state}."))
    for state in ("verified", "accepted", "manual", "candidate", "conflict", "held", "missing"):
        metrics.append((f"Rows status {state}", f"=COUNTIF({q}!${status_col}$2:${status_col}${max_r},\"{state}\")", f"Rows whose overall Review/Status is {state}."))
    metrics.append(("Review rows", f"=COUNTA('{TAB_REVIEW}'!$A$2:$A$50000)", "Rows requiring review/conflict/held attention."))
    metrics.append(("Duplicate links", f"=COUNTA('{TAB_DUPLICATES}'!$A$2:$A$50000)", "Exact duplicate links."))
    for label, formula, definition in metrics:
        dash.append([label, formula, definition or f"Accepted/verified/manual {label} count by exact ID."])
    dash.column_dimensions["A"].width = 42
    dash.column_dimensions["B"].width = 18
    dash.column_dimensions["C"].width = 75
    dash.freeze_panes = "A3"
    dash.protection.sheet = True

    # Review tab — clearly labels unverified/held/conflict suggestions and historical excluded notes.
    review = wb.create_sheet(TAB_REVIEW)
    review.append(REVIEW_HEADERS)
    for r in rows:
        for field in ("genre", "subgenre", "bpm", "key"):
            st = r.field_states[field]
            if st in ("accepted", "verified", "manual"):
                continue
            raw_val = r.values.get(field) or ""
            reason = r.field_reasons.get(field) or ""
            review.append([
                r.file_id, formula_safe_text(r.values.get("artist")), formula_safe_text(r.values.get("title")),
                field, st, formula_safe_text(reason),
                formula_safe_text(raw_val) if st == "candidate" else "",
                formula_safe_text(r.values.get("authority")),
                "Unverified suggestion — not projected as accepted" if st == "candidate" else ("Held/conflict — requires review" if st in ("held", "conflict") else "Missing non-acoustic evidence"),
            ])
    review.freeze_panes = "A2"
    review.auto_filter.ref = f"A1:I{max(1, len(rows) * 4 + 1)}"
    review.protection.sheet = True
    for idx, width in enumerate([36, 24, 30, 12, 14, 48, 32, 32, 48], start=1):
        review.column_dimensions[get_column_letter(idx)].width = width

    # Duplicates tab.
    dup = wb.create_sheet(TAB_DUPLICATES)
    dup.append(DUPLICATE_HEADERS)
    with db.reader() as conn:
        for r in conn.execute(
            """SELECT d.file_id, d.duplicate_file_id, d.kind, f.embedded_artist, f.embedded_title
               FROM legacy_duplicate_links d LEFT JOIN files f ON f.file_id=d.file_id
               ORDER BY d.file_id, d.duplicate_file_id"""
        ).fetchall():
            dup.append([r[0], r[1], r[2], formula_safe_text(r[3]), formula_safe_text(r[4])])
    dup.freeze_panes = "A2"
    dup.protection.sheet = True
    for idx, width in enumerate([36, 36, 14, 24, 32], start=1):
        dup.column_dimensions[get_column_letter(idx)].width = width

    # Organisation tab.
    org_ws = wb.create_sheet(TAB_ORGANISATION)
    org_ws.append(ORGANISATION_HEADERS)
    with db.reader() as conn:
        for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall():
            org_ws.append([
                r["file_id"], r["desired_parent"], r["desired_subgenre"], r["desired_path"], r["observed_path"],
                r["physical_status"], r["plan_digest"], r["updated_utc"],
            ])
    org_ws.freeze_panes = "A2"
    org_ws.protection.sheet = True
    for idx, width in enumerate([36, 22, 22, 30, 40, 16, 32, 22], start=1):
        org_ws.column_dimensions[get_column_letter(idx)].width = width

    # Artist Rules tab.
    ar = wb.create_sheet(TAB_ARTIST_RULES)
    ar.append(ARTIST_RULES_HEADERS)
    with db.reader() as conn:
        for r in conn.execute("SELECT * FROM artist_rules ORDER BY artist_name").fetchall():
            ar.append([
                r["rule_id"], formula_safe_text(r["artist_name"]), r["enabled"], r["approval_status"], r["verification_status"],
                r["preferred_json"], r["discouraged_json"], r["blocked_json"], r["explicit_override_genre"],
                r["explicit_override_subgenre"], formula_safe_text(r["notes"]),
            ])
    ar.freeze_panes = "A2"
    ar.protection.sheet = True
    for idx in range(1, len(ARTIST_RULES_HEADERS) + 1):
        ar.column_dimensions[get_column_letter(idx)].width = 22

    # Move History tab.
    mh = wb.create_sheet(TAB_MOVE_HISTORY)
    mh.append(MOVE_HISTORY_HEADERS)
    with db.reader() as conn:
        for r in conn.execute("SELECT * FROM operation_journal ORDER BY journal_id").fetchall():
            mh.append([
                r["journal_id"], r["job_id"], r["operation"], r["file_id"], r["before_parent_id"], r["after_parent_id"],
                formula_safe_text(r["before_path"]), formula_safe_text(r["after_path"]), r["status"], r["detail_json"], r["created_utc"],
            ])
    mh.freeze_panes = "A2"
    mh.protection.sheet = True
    for idx in range(1, len(MOVE_HISTORY_HEADERS) + 1):
        mh.column_dimensions[get_column_letter(idx)].width = 22

    # System Data tab.
    sd = wb.create_sheet(TAB_SYSTEM_DATA)
    sd.append(SYSTEM_DATA_HEADERS)
    spread_id = ""
    if config is not None:
        try:
            spread_id = config.sheet_id_v2
        except Exception:
            spread_id = ""
    system_rows = [
        ("schema_version", 300),
        ("v3_version", V3_PACKAGE_VERSION),
        ("sheet_v2_version", SHEET_V2_VERSION),
        ("sheet_title", TITLE),
        ("v3_spreadsheet_id", spread_id),
        ("legacy_sheet_id_reference", LEGACY_SHEET_ID),
        ("source_fingerprint", source_fingerprint),
        ("source_db_reference", source_db),
        ("generated_utc", utc_iso()),
        ("total_exact_ids", len(rows)),
        ("taxonomy_version", "v3_owner_taxonomy_v2"),
        ("owner_taxonomy", canonical_json({k: list(v) for k, v in OWNER_TAXONOMY.items() if k in ("Hardstyle", "Hardcore")})),
        ("note", "Local staging template. Writing to legacy Sheet is forbidden. Accepted/verified/manual values only in Tracks metadata columns."),
    ]
    for k, v in system_rows:
        sd.append([k, formula_safe_text(v)])
    sd.column_dimensions["A"].width = 30
    sd.column_dimensions["B"].width = 100
    sd.protection.sheet = True

    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    report = validate_staging_workbook(out)
    report.update({
        "path": str(out),
        "sha256": __import__("hashlib").sha256(out.read_bytes()).hexdigest(),
        "rows": len(rows),
        "title": TITLE,
        "legacy_sheet_id_reference": LEGACY_SHEET_ID,
    })
    return report


def validate_staging_workbook(path: Path | str) -> Dict[str, Any]:
    """Validate local staging workbook structure, validations, protection and typed values."""
    try:
        from openpyxl import load_workbook
    except Exception as exc:  # pragma: no cover
        raise SheetV2Error("openpyxl is required to validate local Sheet V2 staging.") from exc
    p = Path(path).expanduser()
    if not p.exists():
        raise SheetV2Hold(f"Staging workbook not found: {p}")
    wb = load_workbook(p, data_only=False)
    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    for tab in REQUIRED_TABS + [TAB_SYSTEM_LISTS]:
        check(f"tab_present:{tab}", tab in wb.sheetnames, wb.sheetnames)
    ws = wb[TAB_TRACKS]
    actual_headers = [str(ws.cell(row=1, column=i).value or "") for i in range(1, len(HEADERS) + 1)]
    check("tracks_headers_exact", actual_headers == HEADERS, actual_headers)
    ids: List[str] = []
    bad_bpm: List[Tuple[int, Any]] = []
    formula_cells: List[str] = []
    for r in range(2, ws.max_row + 1):
        fid = str(ws.cell(row=r, column=COL_LETTER["file_id"] and 1).value or "").strip()
        if not fid:
            continue
        ids.append(fid)
        bpm = ws.cell(row=r, column=list(COL_LETTER.keys()).index("bpm") + 1).value
        if bpm not in (None, "") and (isinstance(bpm, bool) or not isinstance(bpm, int)):
            bad_bpm.append((r, bpm))
        # Engine fields must not start with unescaped formula character.
        for cidx, col in enumerate(COLUMNS, start=1):
            if col["key"] in ("artist", "title", "version", "original_filename", "notes"):
                val = ws.cell(row=r, column=cidx).value
                if isinstance(val, str) and val.startswith("="):
                    formula_cells.append(f"r{r}:{col['key']}")
    check("exact_drive_ids_present", bool(ids) or ws.max_row <= 1, len(ids))
    check("unique_exact_drive_ids", len(ids) == len(set(ids)), {"rows": len(ids), "unique": len(set(ids))})
    check("bpm_typed_integer", not bad_bpm, bad_bpm[:10])
    check("no_formula_injection_in_text", not formula_cells, formula_cells[:10])
    dv_types = {str(dv.type) for dv in ws.data_validations.dataValidation}
    dv_formulas = " ".join(str(dv.formula1 or "") for dv in ws.data_validations.dataValidation)
    check("native_data_validations", bool(ws.data_validations.dataValidation), len(ws.data_validations.dataValidation))
    check("genre_dropdown_validation", "list" in dv_types and "Parent Genres" in dv_formulas or "System Lists" in dv_formulas, dv_types)
    check("subgenre_pair_validation", "custom" in dv_types or "Subgenre" in dv_formulas, dv_types)
    check("bpm_integer_validation", "INT(" in dv_formulas, "INT(" in dv_formulas)
    check("camelot_validation", "System Lists" in dv_formulas, "System Lists" in dv_formulas)
    check("tracks_frozen_header", ws.freeze_panes == "A2", ws.freeze_panes)
    check("tracks_sheet_protected", bool(ws.protection.sheet), ws.protection.sheet)
    check("id_column_hidden", bool(ws.column_dimensions["A"].hidden), ws.column_dimensions["A"].hidden)
    dash = wb[TAB_DASHBOARD]
    formulas = [str(dash.cell(row=r, column=2).value or "") for r in range(3, dash.max_row + 1)]
    check("dashboard_dynamic_formulas", any(f.startswith("=") for f in formulas), len([f for f in formulas if f.startswith("=")]))
    check("dashboard_exact_id_denominator", any("COUNTA('Tracks'!$A$2" in f for f in formulas), True)
    sd = wb[TAB_SYSTEM_DATA]
    sys_keys = {str(sd.cell(row=r, column=1).value or "") for r in range(2, sd.max_row + 1)}
    check("system_data_present", {"schema_version", "generated_utc", "legacy_sheet_id_reference"} <= sys_keys, sorted(sys_keys))
    lists = wb[TAB_SYSTEM_LISTS]
    parent_list = [str(lists.cell(row=r, column=1).value or "") for r in range(2, lists.max_row + 1)]
    check("owner_hardstyle_taxonomy", "Hardstyle" in parent_list and "Hardcore" in parent_list, parent_list)
    sub_vals = [str(lists.cell(row=r, column=2).value or "") for r in range(2, lists.max_row + 1)]
    for sub in ("Euphoric", "Mainstream", "Rawstyle", "Party Hardstyle", "HappyHardcore", "Slowtempo", "Frenchcore", "Uptempo"):
        check(f"subgenre_option:{sub}", sub in sub_vals, sub in sub_vals)
    return {"ok": all(c["ok"] for c in checks), "checks": checks, "title": TITLE}


# ---------------------------------------------------------------------------
# Sync service: outbox, CAS, exact-ID lookup, per-cell journal
# ---------------------------------------------------------------------------


class SheetTransport(Protocol):
    def create_spreadsheet(self, title: str, parent_folder_id: str = "") -> Dict[str, Any]: ...
    def get_spreadsheet(self, spreadsheet_id: str) -> Dict[str, Any]: ...
    def execute_batch_update(self, spreadsheet_id: str, requests: List[Dict[str, Any]]) -> Dict[str, Any]: ...
    def get_values(self, spreadsheet_id: str, ranges: Sequence[str]) -> Dict[str, List[List[Any]]]: ...
    def batch_update_values(self, spreadsheet_id: str, updates: Sequence[Dict[str, Any]]) -> Dict[str, Any]: ...


@dataclass
class FakeSheetTransport:
    """In-memory native Sheets transport used by tests and offline staging verification."""

    spreadsheets: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    create_calls: List[Dict[str, Any]] = field(default_factory=list)
    batch_updates: List[Dict[str, Any]] = field(default_factory=list)
    value_updates: List[Dict[str, Any]] = field(default_factory=list)
    next_id: int = 1
    fail_writes: int = 0

    def create_spreadsheet(self, title: str, parent_folder_id: str = "") -> Dict[str, Any]:
        self.create_calls.append({"title": title, "parent_folder_id": parent_folder_id})
        sid = f"fake-v3-sheet-{self.next_id:04d}"
        self.next_id += 1
        self.spreadsheets[sid] = {
            "spreadsheet_id": sid, "title": title, "parent_folder_id": parent_folder_id,
            "tabs": {TAB_TRACKS: []}, "validations": [], "protected_ranges": [], "formulas": [],
            "hidden_columns": [], "frozen": False, "filters": 0, "batch_requests": [],
            "sheet_ids": {TAB_TRACKS: 0}, "next_gid": 1,
        }
        return {"spreadsheet_id": sid, "url": f"https://docs.google.com/spreadsheets/d/{sid}/edit", "title": title}

    def get_spreadsheet(self, spreadsheet_id: str) -> Dict[str, Any]:
        if spreadsheet_id not in self.spreadsheets:
            raise SheetV2Hold(f"unknown_spreadsheet:{spreadsheet_id}")
        ss = self.spreadsheets[spreadsheet_id]
        return {
            "spreadsheet_id": spreadsheet_id, "title": ss["title"],
            "url": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit",
            "tabs": list(ss["tabs"].keys()),
            "sheet_properties": [{"title": t, "sheetId": ss.setdefault("sheet_ids", {}).get(t, i)} for i, t in enumerate(ss["tabs"])],
            "parent_folder_id": ss.get("parent_folder_id", ""),
        }

    def execute_batch_update(self, spreadsheet_id: str, requests: List[Dict[str, Any]]) -> Dict[str, Any]:
        ss = self.spreadsheets[spreadsheet_id]
        for req in requests:
            ss["batch_requests"].append(req)
            if "addSheet" in req:
                title = str(req["addSheet"].get("properties", {}).get("title") or f"Sheet{len(ss['tabs']) + 1}")
                ss["tabs"].setdefault(title, [])
                ss.setdefault("sheet_ids", {}).setdefault(title, ss.get("next_gid", len(ss["tabs"])))
                ss["next_gid"] = ss.get("next_gid", len(ss["tabs"])) + 1
            elif "deleteSheet" in req:
                gid = req["deleteSheet"].get("sheetId")
                # Fake supports deletion only by explicit title field if supplied by caller.
            elif "updateSheetProperties" in req:
                props = req["updateSheetProperties"].get("properties", {})
                old_title = req["updateSheetProperties"].get("_old_title")
                gid = props.get("sheetId")
                if gid is not None:
                    for name, sidv in list(ss.setdefault("sheet_ids", {}).items()):
                        if sidv == gid and name in ss["tabs"] and props.get("title") and props.get("title") not in ss["tabs"]:
                            ss["tabs"][str(props["title"])] = ss["tabs"].pop(name)
                            ss["sheet_ids"][str(props["title"])] = ss["sheet_ids"].pop(name)
                            old_title = name
                            break
                if old_title and old_title in ss["tabs"] and props.get("title"):
                    ss["tabs"][str(props["title"])] = ss["tabs"].pop(old_title)
                if props.get("hidden"):
                    ss.setdefault("hidden_tabs", set()).add(str(props.get("title") or ""))
                if props.get("gridProperties", {}).get("frozenRowCount"):
                    ss["frozen"] = True
            elif "appendDimension" in req:
                # Row/column expansion is implicit in the fake grid.
                pass
            elif "setDataValidation" in req:
                ss["validations"].append(req["setDataValidation"])
            elif "addProtectedRange" in req:
                ss["protected_ranges"].append(req["addProtectedRange"])
            elif "updateDimensionProperties" in req:
                props = req["updateDimensionProperties"].get("properties", {})
                if props.get("hidden") or props.get("hiddenByUser"):
                    ss["hidden_columns"].append(req["updateDimensionProperties"])
            elif "setBasicFilter" in req:
                ss["filters"] += 1
        return {"spreadsheetId": spreadsheet_id, "replies": []}

    @staticmethod
    def _col_index(a1: str) -> int:
        m = re.match(r"([A-Z]+)", a1.upper())
        if not m:
            return 0
        n = 0
        for ch in m.group(1):
            n = n * 26 + (ord(ch) - 64)
        return n - 1

    def _ensure_grid(self, tab_name: str, rows: int, cols: int) -> List[List[Any]]:
        tab = self.spreadsheets[self._current_sid]["tabs"].setdefault(tab_name, [])
        while len(tab) < rows:
            tab.append([""] * cols)
        for row in tab:
            while len(row) < cols:
                row.append("")
        return tab

    def _parse_rc(self, range_str: str) -> Tuple[str, int, int, Optional[int], int]:
        m = re.match(r"'?(?P<tab>[^'!]+)'?!\$?(?P<c1>[A-Z]+)(?:\$?(?P<r1>\d+))?(?::\$?(?P<c2>[A-Z]+)(?:\$?(?P<r2>\d+))?)?$", range_str)
        if not m:
            raise SheetV2Hold(f"invalid_range:{range_str}")
        tab = m.group("tab")
        c1 = self._col_index(m.group("c1"))
        r1 = int(m.group("r1")) - 1 if m.group("r1") else 0
        has_colon = ":" in range_str
        c2 = self._col_index(m.group("c2")) if (has_colon and m.group("c2")) else c1
        if m.group("r2"):
            r2: Optional[int] = int(m.group("r2")) - 1
        elif has_colon:
            r2 = None
        else:
            r2 = r1
        return tab, r1, c1, r2, c2

    def get_values(self, spreadsheet_id: str, ranges: Sequence[str]) -> Dict[str, List[List[Any]]]:
        self._current_sid = spreadsheet_id
        ss = self.spreadsheets[spreadsheet_id]
        out: Dict[str, List[List[Any]]] = {}
        for rng in ranges:
            tab, r1, c1, r2, c2 = self._parse_rc(rng)
            grid = ss["tabs"].get(tab, [])
            end_row = (len(grid) - 1) if r2 is None else r2
            vals: List[List[Any]] = []
            for r in range(r1, end_row + 1):
                if r < len(grid):
                    row = grid[r]
                    vals.append([row[c] if c < len(row) else "" for c in range(c1, c2 + 1)])
                else:
                    vals.append([""] * (c2 - c1 + 1))
            out[rng] = vals
        return out

    def batch_update_values(self, spreadsheet_id: str, updates: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        if self.fail_writes > 0:
            self.fail_writes -= 1
            raise SheetV2Hold("simulated_transient_rate_limit")
        self._current_sid = spreadsheet_id
        self.value_updates.append({"spreadsheet_id": spreadsheet_id, "updates": list(updates)})
        ss = self.spreadsheets[spreadsheet_id]
        for upd in updates:
            rng = upd["range"]
            vals = upd.get("values") or [[""]]
            tab, r1, c1, r2, c2 = self._parse_rc(rng)
            if r2 is None:
                r2 = r1 + max(1, len(vals)) - 1
            grid = self._ensure_grid(tab, r2 + 1, c2 + 1)
            for ri, row in enumerate(vals):
                for ci, val in enumerate(row):
                    if r1 + ri < len(grid) and c1 + ci < len(grid[r1 + ri]):
                        grid[r1 + ri][c1 + ci] = val
        return {"spreadsheetId": spreadsheet_id, "totalUpdatedCells": len(updates)}


@dataclass
class GoogleSheetTransport:
    """Live Google Sheets/Drive transport using existing OAuth token credentials.

    Only used when explicitly selected by the CLI/owner gate; never writes the legacy Sheet ID.
    """

    token_path: Path
    client_secrets_path: Optional[Path] = None
    legacy_sheet_id: str = LEGACY_SHEET_ID
    _sheets: Any = None
    _drive: Any = None

    def _services(self) -> Tuple[Any, Any]:
        if self._sheets is not None and self._drive is not None:
            return self._sheets, self._drive
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        creds = Credentials.from_authorized_user_file(str(self.token_path))
        self._sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
        self._drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._sheets, self._drive

    def create_spreadsheet(self, title: str, parent_folder_id: str = "") -> Dict[str, Any]:
        if title != TITLE and not str(title).startswith(SCRATCH_CANARY_TITLE_PREFIX):
            raise SheetV2Hold("sheet_title_must_match_owner_title")
        sheets, drive = self._services()
        body = {
            "properties": {"title": title},
            "sheets": [{"properties": {"title": TAB_TRACKS, "gridProperties": {"frozenRowCount": 1}}}],
        }
        created = sheets.spreadsheets().create(body=body, fields="spreadsheetId,spreadsheetUrl,properties").execute()
        sid = str(created["spreadsheetId"])
        validate_target_sheet_id(sid, legacy_sheet_id=self.legacy_sheet_id)
        if parent_folder_id:
            drive.files().update(fileId=sid, addParents=parent_folder_id, fields="id,parents").execute()
        return {"spreadsheet_id": sid, "url": str(created.get("spreadsheetUrl") or f"https://docs.google.com/spreadsheets/d/{sid}/edit"), "title": title}

    def get_spreadsheet(self, spreadsheet_id: str) -> Dict[str, Any]:
        validate_target_sheet_id(spreadsheet_id, legacy_sheet_id=self.legacy_sheet_id)
        sheets, _drive = self._services()
        data = sheets.spreadsheets().get(spreadsheetId=spreadsheet_id, includeGridData=False).execute()
        return {
            "spreadsheet_id": spreadsheet_id,
            "title": str(data.get("properties", {}).get("title") or ""),
            "url": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit",
            "tabs": [str(s.get("properties", {}).get("title") or "") for s in data.get("sheets", [])],
            "sheet_properties": [s.get("properties", {}) for s in data.get("sheets", [])],
        }

    def get_validation_metadata(self, spreadsheet_id: str) -> List[Dict[str, Any]]:
        """Read-only compact protected-range and data-validation metadata for dropdown preview."""
        validate_target_sheet_id(spreadsheet_id, legacy_sheet_id=self.legacy_sheet_id)
        sheets, _drive = self._services()
        data = sheets.spreadsheets().get(
            spreadsheetId=spreadsheet_id,
            includeGridData=True,
            fields="sheets(properties(title,sheetId),protectedRanges(protectedRangeId,range,description),data(rowData(values(dataValidation))))",
        ).execute()
        out: List[Dict[str, Any]] = []
        for s in data.get("sheets", []):
            props = s.get("properties", {})
            title = str(props.get("title") or "")
            if title not in (TAB_TRACKS, TAB_SYSTEM_LISTS):
                continue
            for pr in s.get("protectedRanges", []) or []:
                out.append({
                    "kind": "protected_range", "tab": title,
                    "protectedRangeId": pr.get("protectedRangeId"),
                    "description": str(pr.get("description") or ""),
                    "range": pr.get("range") or {},
                })
            aggregated: Dict[str, Dict[str, Any]] = {}
            data_blocks = s.get("data") or []
            row_cursor = 0
            for block in data_blocks:
                start_row = int((block.get("startRow") or 0))
                start_col = int((block.get("startColumn") or 0))
                for ri, row in enumerate(block.get("rowData") or []):
                    for ci, cell in enumerate(row.get("values") or []):
                        dv = cell.get("dataValidation")
                        if not dv:
                            continue
                        key = canonical_json(dv)
                        agg = aggregated.get(key)
                        row_num = start_row + ri + 1
                        col_letter = _col_letter(start_col + ci + 1)
                        if agg is None:
                            agg = {
                                "kind": "data_validation", "tab": title, "rule": dv,
                                "cell_count": 0, "min_row": row_num, "max_row": row_num,
                                "columns": [],
                            }
                            aggregated[key] = agg
                            out.append(agg)
                        agg["cell_count"] += 1
                        agg["min_row"] = min(agg["min_row"], row_num)
                        agg["max_row"] = max(agg["max_row"], row_num)
                        if col_letter not in agg["columns"]:
                            agg["columns"].append(col_letter)
            # keep output bounded: at most 50 validation groups per tab
            dv_groups = [x for x in out if x.get("tab") == title and x.get("kind") == "data_validation"]
            for extra in dv_groups[50:]:
                out.remove(extra)
        return out

    def execute_batch_update(self, spreadsheet_id: str, requests: List[Dict[str, Any]]) -> Dict[str, Any]:
        validate_target_sheet_id(spreadsheet_id, legacy_sheet_id=self.legacy_sheet_id)
        sheets, _drive = self._services()
        return sheets.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}).execute()

    def get_values(self, spreadsheet_id: str, ranges: Sequence[str], *, value_render_option: str = "UNFORMATTED_VALUE") -> Dict[str, List[List[Any]]]:
        validate_target_sheet_id(spreadsheet_id, legacy_sheet_id=self.legacy_sheet_id)
        sheets, _drive = self._services()
        res = sheets.spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id, ranges=list(ranges), valueRenderOption=value_render_option,
            majorDimension="ROWS",
        ).execute()
        out: Dict[str, List[List[Any]]] = {}
        for rng, vr in zip(ranges, res.get("valueRanges", [])):
            out[rng] = vr.get("values", [])
        return out

    def batch_update_values(self, spreadsheet_id: str, updates: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        validate_target_sheet_id(spreadsheet_id, legacy_sheet_id=self.legacy_sheet_id)
        sheets, _drive = self._services()
        groups: Dict[str, List[Dict[str, Any]]] = {"RAW": [], "USER_ENTERED": []}
        for upd in updates:
            item = dict(upd)
            mode = str(item.pop("valueInputOption", "RAW") or "RAW").upper()
            if mode not in groups:
                mode = "RAW"
            groups[mode].append(item)
        last: Dict[str, Any] = {}
        for mode, data in groups.items():
            if not data:
                continue
            last = sheets.spreadsheets().values().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"valueInputOption": mode, "data": data},
            ).execute()
        return last


def _sheet_id_of(tab_meta: Sequence[Mapping[str, Any]], title: str) -> Optional[int]:
    for p in tab_meta:
        if str(p.get("title") or p.get("properties", {}).get("title") or "") == title:
            gid = p.get("sheetId", p.get("properties", {}).get("sheetId"))
            if gid is not None:
                return int(gid)
    return None


def _native_setup_requests(spreadsheet_id: str, tab_meta: Sequence[Mapping[str, Any]], row_count: int) -> List[Dict[str, Any]]:
    """Build native Google Sheets requests for tabs, formatting, validation, protection."""
    existing_titles = {str(p.get("title") or p.get("properties", {}).get("title") or "") for p in tab_meta}
    requests: List[Dict[str, Any]] = []
    # Rename default Sheet1 to Tracks when present; otherwise add missing tabs.
    if "Sheet1" in existing_titles and TAB_TRACKS not in existing_titles:
        sid_default = _sheet_id_of(tab_meta, "Sheet1") or 0
        requests.append({"updateSheetProperties": {"properties": {"sheetId": sid_default, "title": TAB_TRACKS}, "fields": "title"}})
        existing_titles.remove("Sheet1")
        existing_titles.add(TAB_TRACKS)
    for title in REQUIRED_TABS + [TAB_SYSTEM_LISTS]:
        if title not in existing_titles:
            requests.append({"addSheet": {"properties": {"title": title, "hidden": title == TAB_SYSTEM_LISTS}}})
    tracks_gid = _sheet_id_of(tab_meta, TAB_TRACKS)
    if tracks_gid is None:
        tracks_gid = _sheet_id_of(tab_meta, "Sheet1")
    if tracks_gid is None:
        tracks_gid = 0
    # Give Tracks enough rows before range-based filter/validation/protection requests.
    requests.append({"appendDimension": {"sheetId": tracks_gid, "dimension": "ROWS", "length": max(1, int(row_count) + 200)}})
    # Title row and freeze/filter on Tracks.
    requests.append({"updateSheetProperties": {"properties": {"sheetId": tracks_gid, "title": TAB_TRACKS, "gridProperties": {"frozenRowCount": 1}}, "fields": "title,gridProperties.frozenRowCount"}})
    requests.append({"repeatCell": {"range": {"sheetId": tracks_gid, "startRowIndex": 0, "endRowIndex": 1}, "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}}, "backgroundColor": {"red": 0.12, "green": 0.31, "blue": 0.47}}}, "fields": "userEnteredFormat"}})
    requests.append({"setBasicFilter": {"filter": {"range": {"sheetId": tracks_gid, "startRowIndex": 0, "endRowIndex": max(1, row_count + 1), "startColumnIndex": 0, "endColumnIndex": len(COLUMNS)}}}})
    requests.append({"updateDimensionProperties": {"range": {"sheetId": tracks_gid, "dimension": "COLUMNS", "startIndex": 0, "endIndex": 1}, "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})
    requests.append({"updateDimensionProperties": {"range": {"sheetId": tracks_gid, "dimension": "COLUMNS", "startIndex": 4, "endIndex": 5}, "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})
    end_row = max(500, row_count + 200)
    validations = [
        (KEY_TO_COL["genre"], {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": p} for p in all_parent_genres()]}, "showCustomUi": True, "strict": True}),
        (KEY_TO_COL["key"], {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": p} for p in CANONICAL_KEYS]}, "showCustomUi": True, "strict": True}),
        (KEY_TO_COL["subgenre"], {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": f"=OR($G2=\"\",$F2=\"\",COUNTIFS('{TAB_SYSTEM_LISTS}'!$E:$E,$F2,'{TAB_SYSTEM_LISTS}'!$F:$F,$G2)>0)"}]}, "strict": True}),
        (KEY_TO_COL["bpm"], {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=OR($H2=\"\",AND(ISNUMBER($H2),$H2=INT($H2),$H2>=1,$H2<=400))"}]}, "strict": True}),
    ]
    for lock_key in ("genre_lock", "subgenre_lock", "bpm_lock", "key_lock"):
        validations.append((KEY_TO_COL[lock_key], {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "LOCKED"}, {"userEnteredValue": "CLEAR"}]}, "showCustomUi": True, "strict": True}))
    for cidx, rule in validations:
        requests.append({"setDataValidation": {"range": {"sheetId": tracks_gid, "startRowIndex": 1, "endRowIndex": end_row, "startColumnIndex": cidx, "endColumnIndex": cidx + 1}, "rule": rule}})
    # Protect engine-owned columns (warning-only false: only owner/editor can change).
    for key in ("file_id", "original_filename", "revision", "authority", "status", "projected_route", "hold_reasons"):
        cidx = KEY_TO_COL[key]
        requests.append({"addProtectedRange": {"protectedRange": {"range": {"sheetId": tracks_gid, "startRowIndex": 1, "endRowIndex": end_row, "startColumnIndex": cidx, "endColumnIndex": cidx + 1}, "description": f"Engine-owned {key} column (protected)"}}})
    return requests


def _val_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _sheet_cell(values: Dict[str, List[List[Any]]], rng: str) -> Any:
    rows = values.get(rng) or []
    if not rows:
        return ""
    first = rows[0] or []
    return first[0] if first else ""


def _diff_grid_count(actual: Sequence[Sequence[Any]], desired: Sequence[Sequence[Any]]) -> int:
    maxr = max(len(actual), len(desired))
    maxc = max([len(r) for r in list(actual) + list(desired)] + [0])
    diffs = 0
    for ri in range(maxr):
        ar = actual[ri] if ri < len(actual) else []
        dr = desired[ri] if ri < len(desired) else []
        for ci in range(maxc):
            a = ar[ci] if ci < len(ar) else ""
            d = dr[ci] if ci < len(dr) else ""
            if _val_str(a) != _val_str(d):
                diffs += 1
    return diffs


def _resync_existing_sheet_v2(
    db: V3Database,
    transport: SheetTransport,
    spreadsheet_id: str,
    rows: Sequence[SheetProjectionRow],
    *,
    legacy_sheet_id: str = LEGACY_SHEET_ID,
    batch_size: int = 100,
    expected_title: str = TITLE,
) -> Dict[str, Any]:
    """Incrementally reconcile an existing Sheet V2 with the DB using exact IDs and CAS.

    User-editable columns (genre/subgenre/bpm/key/locks/notes/energy/filth) are read for
    comparison only and are never written here.  Engine-owned Track cells and the
    Organisation plan/state tab are updated cell-by-cell with precondition checks,
    bounded batches, per-cell journaling and readback.  Missing/duplicate IDs hold;
    extra sheet rows are preserved and reported.  The sequence is idempotent.
    """
    validate_target_sheet_id(spreadsheet_id, legacy_sheet_id=legacy_sheet_id)
    batch_size = max(1, min(int(batch_size or 100), 500))
    info = transport.get_spreadsheet(spreadsheet_id)
    if str(info.get("title") or "") != str(expected_title or TITLE):
        raise SheetV2Hold("existing_sheet_title_mismatch")
    tabs = set(info.get("tabs") or [])
    if not all(t in tabs for t in REQUIRED_TABS + [TAB_SYSTEM_LISTS]):
        raise SheetV2Hold("existing_sheet_missing_required_tabs")
    grid = projection_grid(rows)
    row_by_id = {r.file_id: (r, g) for r, g in zip(rows, grid)}
    max_row = max(200, len(rows) + 100)
    got = transport.get_values(spreadsheet_id, [f"'{TAB_TRACKS}'!A1:Z{max_row}"])
    values = list(got.values())[0] if got else []
    layout = _header_layout(
        values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet_by_id = layout["by_id"]
    col_map = layout["col_map"]
    extra_ids = sorted(set(sheet_by_id) - set(row_by_id))
    missing_ids = sorted(set(row_by_id) - set(sheet_by_id))
    if missing_ids:
        raise SheetV2Hold(f"sheet_missing_db_rows_resync_hold:{len(missing_ids)}:{missing_ids[:5]}")
    # Preserve a snapshot of all user-editable cells to prove they are untouched.
    editable_keys = [c["key"] for c in COLUMNS if c["editable"]]
    editable_snapshot: Dict[Tuple[str, str], Any] = {}
    editable_db_diffs = 0
    for fid, (ridx, srow) in sheet_by_id.items():
        r, g = row_by_id[fid]
        for key in editable_keys:
            ci = col_map[key]
            cur = srow[ci] if len(srow) > ci else ""
            editable_snapshot[(fid, key)] = cur
            desired = r.values.get(key, "")
            if key == "bpm" and desired not in ("", None):
                desired = int(desired)
            if _val_str(cur) != _val_str(desired):
                editable_db_diffs += 1
    # 1) Engine-owned Tracks cells: exact-ID CAS batches, journal and readback.
    tracks_changes: List[Dict[str, Any]] = []
    preserved_noop: Dict[str, int] = {}
    for r, g in zip(rows, grid):
        if r.file_id not in sheet_by_id:
            continue
        ridx, srow = sheet_by_id[r.file_id]
        for ci, col in enumerate(COLUMNS):
            key = col["key"]
            if col["editable"] or key in ("file_id", "revision"):
                continue
            desired = g[ci]
            sheet_ci = col_map[key]
            current_raw = srow[sheet_ci] if len(srow) > sheet_ci else ""
            if _val_str(current_raw) == _val_str(desired):
                continue
            cls = classify_engine_cell_change(r, key, current_raw, desired)
            if cls != "semantic":
                preserved_noop[cls] = preserved_noop.get(cls, 0) + 1
                continue
            tracks_changes.append({
                "file_id": r.file_id, "row": ridx, "col": sheet_ci, "key": key,
                "old": current_raw, "new": desired, "revision": int(r.revision),
            })

    def _apply_cells(tab: str, changes: Sequence[Dict[str, Any]], command_type: str, id_col: int) -> Tuple[int, int]:
        applied = 0
        batches = 0
        for start in range(0, len(changes), batch_size):
            chunk = changes[start:start + batch_size]
            ranges = [f"'{tab}'!{_col_letter(c['col'] + 1)}{c['row']}" for c in chunk]
            id_ranges = [f"'{tab}'!{_col_letter(id_col + 1)}{c['row']}" for c in chunk]
            pre = transport.get_values(spreadsheet_id, ranges + id_ranges)
            stale = []
            id_mismatch = []
            for c, rng, id_rng in zip(chunk, ranges, id_ranges):
                cur = _sheet_cell(pre, rng)
                if _val_str(cur) != _val_str(c["old"]):
                    stale.append({"file_id": c["file_id"], "key": c["key"], "expected": c["old"], "current": cur})
                got_id = _val_str(_sheet_cell(pre, id_rng))
                if got_id != str(c["file_id"]):
                    id_mismatch.append({"file_id": c["file_id"], "key": c["key"], "row": c["row"], "row_file_id": got_id})
            if id_mismatch:
                with db.writer() as conn:
                    for m in id_mismatch[:50]:
                        now2 = utc_iso()
                        conn.execute(
                            """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                               new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (spreadsheet_id, tab, m["file_id"], m["key"], canonical_json(None), canonical_json(None),
                             command_type, 0, "sync", "conflict", canonical_json({"reason": "row_id_mismatch_before_write", **m}), now2),
                        )
                raise SheetV2Hold(f"{tab}_row_id_mismatch_before_write:{id_mismatch[:3]}")
            if stale:
                with db.writer() as conn:
                    for s in stale[:50]:
                        now2 = utc_iso()
                        conn.execute(
                            """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                               new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (spreadsheet_id, tab, s["file_id"], s["key"], canonical_json(s["expected"]), canonical_json(s["expected"]),
                             command_type, 0, "sync", "conflict", canonical_json({"reason": "cas_mismatch", **s}), now2),
                        )
                raise SheetV2Hold(f"{tab}_cas_mismatch:{stale[:3]}")
            updates = [{"range": rng, "values": [[c["new"]]]} for c, rng in zip(chunk, ranges)]
            transport.batch_update_values(spreadsheet_id, updates)
            batches += 1
            back = transport.get_values(spreadsheet_id, ranges)
            bad = []
            for c, rng in zip(chunk, ranges):
                gotv = _sheet_cell(back, rng)
                if _val_str(gotv) != _val_str(c["new"]):
                    bad.append({"file_id": c["file_id"], "key": c["key"], "expected": c["new"], "readback": gotv})
            with db.writer() as conn:
                for c, rng in zip(chunk, ranges):
                    now2 = utc_iso()
                    ok = not any(b["file_id"] == c["file_id"] and b["key"] == c["key"] for b in bad)
                    conn.execute(
                        """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                           new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, tab, c["file_id"], c["key"], canonical_json(c["old"]), canonical_json(c["new"]),
                         command_type, int(c.get("revision") or 0), "sync", "applied" if ok else "uncertain",
                         canonical_json({"row": c["row"], "range": rng}), now2),
                    )
            if bad:
                raise SheetV2Hold(f"{tab}_readback_mismatch:{bad[:3]}")
            applied += len(chunk)
        return applied, batches

    tracks_applied, tracks_batches = _apply_cells(TAB_TRACKS, tracks_changes, "staging_plan_state_sync", col_map["file_id"])
    # 2) Organisation plan/state tab: per-cell CAS, bounded batches, journal, readback.
    org_grid = _build_org_grid(db)
    org_headers = [str(x) for x in (org_grid[0] if org_grid else [])]
    if org_headers != ORGANISATION_HEADERS:
        raise SheetV2Hold("organisation_tab_headers_invalid")
    org_vals_res = transport.get_values(spreadsheet_id, [f"'{TAB_ORGANISATION}'!A1:Z{max(2, len(org_grid) + 100)}"])
    org_vals = list(org_vals_res.values())[0] if org_vals_res else []
    org_layout = _header_layout(
        org_vals, headers=ORGANISATION_HEADERS, header_to_key=ORGANISATION_HEADER_TO_KEY,
        tab=TAB_ORGANISATION, duplicate_prefix="duplicate_drive_id_in_organisation_tab",
    )
    org_sheet = org_layout["by_id"]
    org_col_map = org_layout["col_map"]
    org_desired = {str(r[0]): r for r in org_grid[1:] if r}
    org_missing = sorted(set(org_desired) - set(org_sheet))
    org_extra = sorted(set(org_sheet) - set(org_desired))
    if org_missing:
        raise SheetV2Hold(f"organisation_tab_missing_rows_hold:{len(org_missing)}:{org_missing[:5]}")
    org_changes: List[Dict[str, Any]] = []
    for fid, drow in org_desired.items():
        ridx, srow = org_sheet[fid]
        for i, key in enumerate(ORGANISATION_KEYS):
            if key == "file_id":
                continue
            sheet_ci = org_col_map[key]
            cur = srow[sheet_ci] if len(srow) > sheet_ci else ""
            des = drow[i] if len(drow) > i and drow[i] is not None else ""
            if _val_str(cur) != _val_str(des):
                org_changes.append({"file_id": fid, "row": ridx, "col": sheet_ci, "key": key, "old": cur, "new": des})
    org_applied, org_batches = _apply_cells(TAB_ORGANISATION, org_changes, "staging_plan_state_sync", org_col_map["file_id"])
    # 3) Full readback verification and preservation check.
    got2 = transport.get_values(spreadsheet_id, [f"'{TAB_TRACKS}'!A1:Z{max(200, len(rows) + 100)}"])
    values2 = list(got2.values())[0] if got2 else []
    layout2 = _header_layout(
        values2, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet2 = layout2["by_id"]
    col_map2 = layout2["col_map"]
    editable_changed_after = 0
    engine_remaining = 0
    for fid, (r, g) in row_by_id.items():
        if fid not in sheet2:
            continue
        ridx, srow = sheet2[fid]
        for key in editable_keys:
            ci = col_map2[key]
            cur = srow[ci] if len(srow) > ci else ""
            if _val_str(cur) != _val_str(editable_snapshot.get((fid, key), "")):
                editable_changed_after += 1
        for ci, col in enumerate(COLUMNS):
            key = col["key"]
            if col["editable"] or key in ("file_id", "revision"):
                continue
            sheet_ci = col_map2[key]
            cur = srow[sheet_ci] if len(srow) > sheet_ci else ""
            cls = classify_engine_cell_change(r, key, cur, g[ci])
            if cls == "semantic":
                engine_remaining += 1
            elif cls != "no_difference":
                preserved_noop[cls] = preserved_noop.get(cls, 0) + 1
    org_back_res = transport.get_values(spreadsheet_id, [f"'{TAB_ORGANISATION}'!A1:Z{max(2, len(org_grid) + 100)}"])
    org_back = list(org_back_res.values())[0] if org_back_res else []
    org_layout2 = _header_layout(
        org_back, headers=ORGANISATION_HEADERS, header_to_key=ORGANISATION_HEADER_TO_KEY,
        tab=TAB_ORGANISATION, duplicate_prefix="duplicate_drive_id_in_organisation_tab",
    )
    org_sheet2 = org_layout2["by_id"]
    org_col_map2 = org_layout2["col_map"]
    org_remaining = 0
    for fid, drow in org_desired.items():
        org_entry = org_sheet2.get(fid)
        if not org_entry:
            org_remaining += 1
            continue
        _ridx, srow = org_entry
        for i, key in enumerate(ORGANISATION_KEYS):
            if key == "file_id":
                continue
            sheet_ci = org_col_map2[key]
            cur = srow[sheet_ci] if len(srow) > sheet_ci else ""
            des = drow[i] if len(drow) > i and drow[i] is not None else ""
            if _val_str(cur) != _val_str(des):
                org_remaining += 1
    # Compare supporting tabs read-only (no writes here).
    support: Dict[str, Dict[str, Any]] = {}
    for tab, desired_grid in (
        (TAB_REVIEW, _build_review_grid(db, list(rows))),
        (TAB_DUPLICATES, _build_duplicates_grid(db)),
        (TAB_ARTIST_RULES, _build_artist_rules_grid(db)),
        (TAB_MOVE_HISTORY, _build_move_history_grid(db)),
    ):
        rng = f"'{tab}'!A1:K{max(2, len(desired_grid) + 5)}"
        rr = transport.get_values(spreadsheet_id, [rng])
        actual = list(rr.values())[0] if rr else []
        support[tab] = {"diffs": _diff_grid_count(actual, desired_grid)}
    # 4) Seed sync_state from the actual post-sync Sheet values (baseline for future syncs).
    state_rows = 0
    now = utc_iso()
    with db.writer() as conn:
        before_changes = conn.total_changes
        for r, _g in zip(rows, grid):
            if r.file_id not in sheet2:
                continue
            _ridx, srow = sheet2[r.file_id]
            for ci, col in enumerate(COLUMNS):
                key = col["key"]
                sheet_ci = col_map2[key]
                raw = srow[sheet_ci] if len(srow) > sheet_ci else ""
                if raw in (None, ""):
                    last_val, typ = "", "empty"
                else:
                    last_val = _val_str(raw)
                    typ = "number" if isinstance(raw, (int, float)) and not isinstance(raw, bool) else "string"
                conn.execute(
                    """INSERT INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(spreadsheet_id, tab_name, file_id, column_name) DO UPDATE SET
                         last_observed_value=excluded.last_observed_value,
                         last_observed_type=excluded.last_observed_type,
                         last_observed_revision=excluded.last_observed_revision,
                         updated_utc=excluded.updated_utc
                       WHERE sync_state.last_observed_value <> excluded.last_observed_value
                          OR sync_state.last_observed_type <> excluded.last_observed_type
                          OR sync_state.last_observed_revision <> excluded.last_observed_revision""",
                    (spreadsheet_id, TAB_TRACKS, r.file_id, key, last_val, typ, int(r.revision), now),
                )
                state_rows += 1
        state_changed = conn.total_changes - before_changes
    report = verify_sheet_readback(transport, spreadsheet_id, expected_rows=len(rows), expected_title=expected_title)
    parity_ok = (
        editable_changed_after == 0 and engine_remaining == 0 and org_remaining == 0
        and all(int(v["diffs"]) == 0 for v in support.values())
    )
    return {
        "resumed": True,
        "created": False,
        "tracks_engine_cells_candidates": len(tracks_changes),
        "tracks_engine_cells_applied": tracks_applied,
        "tracks_engine_batches": tracks_batches,
        "tracks_engine_cells_remaining": engine_remaining,
        "editable_user_cells_preserved": len(editable_snapshot),
        "editable_cells_different_from_db_projection": editable_db_diffs,
        "editable_cells_changed_by_resync": editable_changed_after,
        "extra_tracks_rows_preserved": len(extra_ids),
        "extra_tracks_row_ids": extra_ids[:20],
        "tracks_non_semantic_cells_preserved": preserved_noop,
        "organisation_rows_total": len(org_desired),
        "organisation_rows_updated": len({c["file_id"] for c in org_changes}),
        "organisation_cells_applied": org_applied,
        "organisation_batches": org_batches,
        "organisation_extra_rows_preserved": len(org_extra),
        "organisation_cells_remaining": org_remaining,
        "supporting_tab_diffs": support,
        "sync_state_rows_seeded": state_rows,
        "sync_state_rows_changed": state_changed,
        "parity_ok": bool(parity_ok),
        "readback_ok": bool(report.get("ok")),
        "readback": report,
    }


def ensure_sheet_v2(
    db: V3Database,
    config: Any,
    transport: SheetTransport,
    *,
    title: str = TITLE,
    parent_folder_id: str = "",
    write_rows: bool = True,
    allow_scratch_canary_title: bool = False,
) -> Dict[str, Any]:
    """Resume an existing V3 staging sheet or create a distinct new one (never legacy)."""
    if title != TITLE:
        if not (allow_scratch_canary_title and str(title).startswith(SCRATCH_CANARY_TITLE_PREFIX)):
            raise SheetV2Hold("sheet_title_must_match_owner_title")
    legacy_id = str(getattr(config, "legacy_sheet_id", LEGACY_SHEET_ID) or LEGACY_SHEET_ID)
    existing_id = ""
    try:
        existing_id = str(config.sheet_id_v2 or "").strip()
    except Exception as exc:
        raise SheetV2Hold(str(exc)) from exc
    created = False
    if existing_id:
        validate_target_sheet_id(existing_id, legacy_sheet_id=legacy_id)
        info = transport.get_spreadsheet(existing_id)
        sid = str(info.get("spreadsheet_id") or existing_id)
        validate_target_sheet_id(sid, legacy_sheet_id=legacy_id)
        url = str(info.get("url") or "")
    else:
        if hasattr(transport, "spreadsheets"):
            # Fake/offline guard: avoid accidental duplicate titles unless explicitly creating.
            for ssid, ss in transport.spreadsheets.items():
                if str(ss.get("title") or "") == title:
                    raise SheetV2Hold(f"existing_v3_sheet_not_recorded_in_config:{ssid}")
        created_info = transport.create_spreadsheet(title, parent_folder_id)
        sid = str(created_info["spreadsheet_id"])
        url = str(created_info.get("url") or f"https://docs.google.com/spreadsheets/d/{sid}/edit")
        validate_target_sheet_id(sid, legacy_sheet_id=legacy_id)
        config.set("V3_SHEET_ID", sid, save=True)
        created = True
        info = transport.get_spreadsheet(sid)

    tab_meta = info.get("sheet_properties") or [{"title": t} for t in info.get("tabs") or []]
    rows = build_projection_rows(db)
    if not created and all(t in (info.get("tabs") or []) for t in REQUIRED_TABS + [TAB_SYSTEM_LISTS]):
        resync = _resync_existing_sheet_v2(
            db, transport, sid, rows, legacy_sheet_id=legacy_id, batch_size=400,
            expected_title=title,
        )
        report = resync.get("readback") or {}
        return {
            "status": "completed" if resync.get("parity_ok") and report.get("ok") else "hold",
            "spreadsheet_id": sid,
            "url": url,
            "title": title,
            "created": False,
            "resumed": True,
            "distinct_from_legacy": sid != legacy_id,
            "rows": len(rows),
            "resync": {k: v for k, v in resync.items() if k != "readback"},
            "readback": report,
        }
    requests = _native_setup_requests(sid, tab_meta, len(rows))
    if requests:
        transport.execute_batch_update(sid, requests)

    # Write System Lists values via RAW.
    lists_updates: List[Dict[str, Any]] = []
    parents = all_parent_genres()
    subs = [s for p in parents for s in OWNER_TAXONOMY.get(p, ())]
    pairs = [(p, s) for p in parents for s in OWNER_TAXONOMY.get(p, ())]
    col_arrays = [
        parents, subs, CANONICAL_KEYS, LOCK_VALUES,
        [p for p, _ in pairs], [s for _, s in pairs], ENERGY_VALUES,
    ]
    max_len = max(len(a) for a in col_arrays)
    list_grid = [["Parent Genres", "Subgenres", "Camelot Keys", "Lock Values", "Pair Parent", "Pair Subgenre", "Energy Values"]] + [
        [a[i] if i < len(a) else "" for a in col_arrays] for i in range(max_len)
    ]
    transport.batch_update_values(sid, [{
        "range": f"'{TAB_SYSTEM_LISTS}'!A1:G{len(list_grid)}",
        "values": list_grid,
    }])

    grid = projection_grid(rows)
    header_and_rows = [HEADERS] + grid
    if write_rows:
        # Bounded batches (<=200 rows).
        batch_rows = 200
        for start in range(0, len(header_and_rows), batch_rows):
            chunk = header_and_rows[start:start + batch_rows]
            r1 = start + 1
            r2 = start + len(chunk)
            transport.batch_update_values(sid, [{
                "range": f"'{TAB_TRACKS}'!A{r1}:{_col_letter(len(HEADERS))}{r2}",
                "values": chunk,
            }])
    # Supporting tabs content.
    review_grid = _build_review_grid(db, rows)
    transport.batch_update_values(sid, [{
        "range": f"'{TAB_REVIEW}'!A1:I{max(1, len(review_grid))}",
        "values": review_grid,
    }])
    dup_grid = _build_duplicates_grid(db)
    transport.batch_update_values(sid, [{"range": f"'{TAB_DUPLICATES}'!A1:E{max(1, len(dup_grid))}", "values": dup_grid}])
    org_grid = _build_org_grid(db)
    transport.batch_update_values(sid, [{"range": f"'{TAB_ORGANISATION}'!A1:H{max(1, len(org_grid))}", "values": org_grid}])
    ar_grid = _build_artist_rules_grid(db)
    transport.batch_update_values(sid, [{"range": f"'{TAB_ARTIST_RULES}'!A1:K{max(1, len(ar_grid))}", "values": ar_grid}])
    mh_grid = _build_move_history_grid(db)
    transport.batch_update_values(sid, [{"range": f"'{TAB_MOVE_HISTORY}'!A1:K{max(1, len(mh_grid))}", "values": mh_grid}])
    dash_grid = _build_dashboard_grid()
    transport.batch_update_values(sid, [{"range": f"'{TAB_DASHBOARD}'!A1:C{len(dash_grid)}", "values": dash_grid, "valueInputOption": "USER_ENTERED"}])
    sys_grid = _build_system_data_grid(db, config, sid, len(rows))
    transport.batch_update_values(sid, [{"range": f"'{TAB_SYSTEM_DATA}'!A1:B{len(sys_grid)}", "values": sys_grid}])

    # Seed sync_state from our own projection.
    now = utc_iso()
    with db.writer() as conn:
        conn.execute("DELETE FROM sync_state WHERE spreadsheet_id=?", (sid,))
        for row in rows:
            for key in HEADERS_KEYS_FOR_SYNC:
                val = row.values.get(key, "")
                typ = "number" if isinstance(val, int) and not isinstance(val, bool) else ("number" if isinstance(val, float) else ("empty" if val in ("", None) else "string"))
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (sid, TAB_TRACKS, row.file_id, key, str(val), typ, int(row.revision), now),
                )
    report = verify_sheet_readback(transport, sid, expected_rows=len(rows), expected_title=title)
    return {
        "status": "completed" if report["ok"] else "hold",
        "spreadsheet_id": sid,
        "url": url,
        "title": title,
        "created": created,
        "distinct_from_legacy": sid != legacy_id,
        "rows": len(rows),
        "readback": report,
    }


HEADERS_KEYS_FOR_SYNC = [c["key"] for c in COLUMNS]


def _build_dashboard_grid() -> List[List[Any]]:
    dash = [["MusicVault V3 — Dashboard (dynamic scope by exact Drive ID)"], ["Metric", "Value", "Definition"]]
    q = f"'{TAB_TRACKS}'"
    max_r = 50000
    auth = COL_LETTER["authority"]
    status = COL_LETTER["status"]
    route = COL_LETTER["projected_route"]
    metrics = [
        ("Exact ID rows in Tracks", f"=COUNTA({q}!$A$2:$A${max_r})", "Rows with an exact Drive File ID."),
        ("Unique exact Drive IDs", f"=SUMPRODUCT(({q}!$A$2:$A${max_r}<>\"\")/COUNTIF({q}!$A$2:$A${max_r},{q}!$A$2:$A${max_r}&\"\"))", "Distinct exact Drive IDs."),
        ("Duplicate exact ID rows", f"=COUNTA({q}!$A$2:$A${max_r})-SUMPRODUCT(({q}!$A$2:$A${max_r}<>\"\")/COUNTIF({q}!$A$2:$A${max_r},{q}!$A$2:$A${max_r}&\"\"))", "Must be zero."),
        ("Projected folder route ready", f"=COUNTIF({q}!${route}$2:${route}${max_r},\"<>\")", "Accepted parent route projected (not executed)."),
        ("Physically verified placement", f"=COUNTIF('{TAB_ORGANISATION}'!$F$2:$F$50000,\"verified\")", "Verified placement from Organisation tab."),
    ]
    for field in ("genre", "subgenre", "bpm", "key"):
        metrics.append((f"{field} accepted/verified/manual", f"=COUNTIF({q}!${auth}$2:${auth}${max_r},\"*|{field}=accepted|*\")+COUNTIF({q}!${auth}$2:${auth}${max_r},\"*|{field}=verified|*\")+COUNTIF({q}!${auth}$2:${auth}${max_r},\"*|{field}=manual|*\")", f"Accepted/verified/manual {field} by exact ID."))
    for field in ("genre", "subgenre", "bpm", "key"):
        for state in ("accepted", "verified", "manual", "candidate", "conflict", "held", "missing"):
            metrics.append((f"{field} {state}", f"=COUNTIF({q}!${auth}$2:${auth}${max_r},\"*|{field}={state}|*\")", f"Count of {field} state={state} by exact ID."))
    for state in ("verified", "accepted", "manual", "candidate", "conflict", "held", "missing"):
        metrics.append((f"Rows status {state}", f"=COUNTIF({q}!${status}$2:${status}${max_r},\"{state}\")", f"Rows whose overall Review/Status is {state}."))
    metrics.append(("Review rows", f"=COUNTA('{TAB_REVIEW}'!$A$2:$A$50000)", "Rows requiring review/conflict/held attention."))
    metrics.append(("Duplicate links", f"=COUNTA('{TAB_DUPLICATES}'!$A$2:$A$50000)", "Exact duplicate links."))
    for row in metrics:
        dash.append(list(row))
    return dash


def _build_review_grid(db: V3Database, rows: Sequence[SheetProjectionRow]) -> List[List[Any]]:
    grid: List[List[Any]] = [REVIEW_HEADERS]
    for r in rows:
        for field in ("genre", "subgenre", "bpm", "key"):
            st = r.field_states[field]
            if st in ("accepted", "verified", "manual"):
                continue
            grid.append([
                r.file_id, formula_safe_text(r.values.get("artist")), formula_safe_text(r.values.get("title")),
                field, st, formula_safe_text(r.field_reasons.get(field) or ""),
                formula_safe_text(r.values.get(field) or "") if st == "candidate" else "",
                formula_safe_text(r.values.get("authority") or ""),
                "Unverified suggestion — not projected as accepted" if st == "candidate" else ("Held/conflict — requires review" if st in ("held", "conflict") else "Missing non-acoustic evidence"),
            ])
    return grid


def _build_duplicates_grid(db: V3Database) -> List[List[Any]]:
    grid: List[List[Any]] = [DUPLICATE_HEADERS]
    with db.reader() as conn:
        for r in conn.execute(
            """SELECT d.file_id, d.duplicate_file_id, d.kind, f.embedded_artist, f.embedded_title
               FROM legacy_duplicate_links d LEFT JOIN files f ON f.file_id=d.file_id
               ORDER BY d.file_id, d.duplicate_file_id"""
        ).fetchall():
            grid.append([r[0], r[1], r[2], formula_safe_text(r[3]), formula_safe_text(r[4])])
    return grid


def _build_org_grid(db: V3Database) -> List[List[Any]]:
    grid: List[List[Any]] = [ORGANISATION_HEADERS]
    with db.reader() as conn:
        for r in conn.execute("SELECT * FROM organisation_state ORDER BY file_id").fetchall():
            grid.append([r["file_id"], r["desired_parent"], r["desired_subgenre"], r["desired_path"], r["observed_path"], r["physical_status"], r["plan_digest"], r["updated_utc"]])
    return grid


def _build_artist_rules_grid(db: V3Database) -> List[List[Any]]:
    grid: List[List[Any]] = [ARTIST_RULES_HEADERS]
    with db.reader() as conn:
        for r in conn.execute("SELECT * FROM artist_rules ORDER BY artist_name").fetchall():
            grid.append([r["rule_id"], formula_safe_text(r["artist_name"]), r["enabled"], r["approval_status"], r["verification_status"], r["preferred_json"], r["discouraged_json"], r["blocked_json"], r["explicit_override_genre"], r["explicit_override_subgenre"], formula_safe_text(r["notes"])])
    return grid


def _build_move_history_grid(db: V3Database) -> List[List[Any]]:
    grid: List[List[Any]] = [MOVE_HISTORY_HEADERS]
    with db.reader() as conn:
        for r in conn.execute("SELECT * FROM operation_journal ORDER BY journal_id").fetchall():
            grid.append([r["journal_id"], r["job_id"], r["operation"], r["file_id"], r["before_parent_id"], r["after_parent_id"], formula_safe_text(r["before_path"]), formula_safe_text(r["after_path"]), r["status"], r["detail_json"], r["created_utc"]])
    return grid


def _build_system_data_grid(db: V3Database, config: Any, spreadsheet_id: str, total_ids: int) -> List[List[Any]]:
    with db.reader() as conn:
        runs = [dict(r) for r in conn.execute("SELECT run_id, source_sha256, source_fingerprint, status, updated_utc FROM migration_runs ORDER BY updated_utc DESC LIMIT 1").fetchall()]
    last_run = runs[0] if runs else {}
    grid: List[List[Any]] = [SYSTEM_DATA_HEADERS]
    rows = [
        ("schema_version", 300),
        ("v3_version", V3_PACKAGE_VERSION),
        ("sheet_v2_version", SHEET_V2_VERSION),
        ("sheet_title", TITLE),
        ("v3_spreadsheet_id", spreadsheet_id),
        ("legacy_sheet_id_reference", LEGACY_SHEET_ID),
        ("source_fingerprint", last_run.get("source_fingerprint", "")),
        ("source_db_sha256", last_run.get("source_sha256", "")),
        ("generated_utc", utc_iso()),
        ("last_updated_utc", utc_iso()),
        ("total_exact_ids", total_ids),
        ("taxonomy_version", "v3_owner_taxonomy_v2"),
        ("owner_taxonomy", canonical_json({k: list(v) for k, v in OWNER_TAXONOMY.items() if k in ("Hardstyle", "Hardcore")})),
        ("note", "V3 authority is the fresh V3 SQLite DB. Sheet edits are user commands with revision/lock semantics."),
    ]
    for k, v in rows:
        grid.append([k, formula_safe_text(v)])
    return grid


def verify_sheet_readback(transport: SheetTransport, spreadsheet_id: str, *, expected_rows: int, expected_title: str = TITLE) -> Dict[str, Any]:
    """Verify row count, exact unique IDs, typed BPM, validations and formulas by readback."""
    validate_target_sheet_id(spreadsheet_id)
    info = transport.get_spreadsheet(spreadsheet_id)
    sheet_vals = transport.get_values(spreadsheet_id, [f"'{TAB_TRACKS}'!A1:Z{max(2, expected_rows + 100)}"])
    values = list(sheet_vals.values())[0] if sheet_vals else []
    try:
        layout = _header_layout(
            values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
            duplicate_prefix="duplicate_drive_id_in_sheet",
        )
    except SheetV2Hold as exc:
        return {"ok": False, "checks": [{"name": "headers_exact", "ok": False, "detail": str(exc)}], "rows": 0}
    headers = layout["headers"]
    col_map = layout["col_map"]
    ids: List[str] = []
    bpm_types_ok = True
    formula_hits: List[str] = []
    bpm_col = col_map["bpm"]
    for _ridx, row in layout["rows"]:
        fid = str(row[col_map["file_id"]] if len(row) > col_map["file_id"] else "").strip()
        if not fid:
            continue
        ids.append(fid)
        if len(row) > bpm_col and row[bpm_col] not in ("", None):
            if isinstance(row[bpm_col], bool) or not isinstance(row[bpm_col], int):
                bpm_types_ok = False
        for key in ("artist", "title", "version", "original_filename", "notes"):
            cidx = col_map[key]
            if len(row) > cidx:
                v = row[cidx]
                if isinstance(v, str) and v.startswith("="):
                    formula_hits.append(f"{fid}:{key}")
    if hasattr(transport, "get_values"):
        try:
            dash_vals = transport.get_values(spreadsheet_id, [f"'{TAB_DASHBOARD}'!A1:C300"], value_render_option="FORMULA")
        except TypeError:
            dash_vals = transport.get_values(spreadsheet_id, [f"'{TAB_DASHBOARD}'!A1:C300"])
    else:
        dash_vals = {}
    dash_rows = list(dash_vals.values())[0] if dash_vals else []
    dash_formulas = [str(r[1]) for r in dash_rows[2:] if len(r) > 1 and str(r[1]).startswith("=")]
    checks = [
        {"name": "title_exact", "ok": str(info.get("title") or "") == expected_title, "detail": info.get("title")},
        {"name": "required_tabs", "ok": all(t in (info.get("tabs") or []) for t in REQUIRED_TABS), "detail": info.get("tabs")},
        {"name": "row_count_matches", "ok": len(ids) == int(expected_rows), "detail": {"readback_rows": len(ids), "expected": expected_rows}},
        {"name": "unique_exact_drive_ids", "ok": len(ids) == len(set(ids)), "detail": {"rows": len(ids), "unique": len(set(ids))}},
        {"name": "bpm_typed_integer", "ok": bpm_types_ok, "detail": bpm_types_ok},
        {"name": "no_formula_injection", "ok": not formula_hits, "detail": formula_hits[:5]},
        {"name": "headers_exact", "ok": all(h in headers for h in HEADERS), "detail": headers[:len(HEADERS)]},
        {"name": "dashboard_formulas_present", "ok": bool(dash_formulas), "detail": len(dash_formulas)},
    ]
    return {"ok": all(c["ok"] for c in checks), "checks": checks, "rows": len(ids)}


# ---------------------------------------------------------------------------
# Outbox / CAS / user-edit sync
# ---------------------------------------------------------------------------


def _cell_a1(key: str, row_idx: int, col_map: Optional[Mapping[str, int]] = None) -> str:
    ci = (col_map or KEY_TO_COL)[key]
    return f"'{TAB_TRACKS}'!{_col_letter(ci + 1)}{row_idx}"


def _parse_value(key: str, raw: Any) -> Tuple[Any, str]:
    if raw is None:
        return "", "empty"
    if key == "bpm":
        if raw == "":
            return "", "empty"
        iv = canonical_bpm_int(raw)
        if iv is None:
            raise SheetV2Hold("invalid_bpm_sheet_value")
        return iv, "number"
    if key == "key":
        text = str(raw or "").strip()
        if not text:
            return "", "empty"
        cam = canonical_camelot(text)
        if not cam:
            raise SheetV2Hold("invalid_camelot_sheet_value")
        return cam, "string"
    if isinstance(raw, bool):
        return str(raw).upper(), "string"
    if isinstance(raw, (int, float)):
        return raw, "number"
    # Sheets FORMULA/RAW reads return the leading apostrophe used for formula
    # safety.  All text cells (including protected actual_location/projected_route/
    # hold_reasons) must compare by effective value, never by that escape prefix.
    text = _unformula(str(raw if raw is not None else ""))
    return text, "string"


def _enqueue_outbox(
    conn: sqlite3.Connection, *, spreadsheet_id: str, file_id: str, field_name: str,
    value: Any, value_type: str, expected_before: Any, expected_revision: int,
    value_json_override: Optional[str] = None, idempotency_key: Optional[str] = None,
) -> None:
    now = utc_iso()
    key = idempotency_key or stable_fingerprint("sheet_outbox", spreadsheet_id, file_id, field_name, value_type, canonical_json(value), int(expected_revision))
    conn.execute(
        """INSERT OR IGNORE INTO sync_outbox(target_spreadsheet_id, tab_name, file_id, field_name, value_json,
           value_type, expected_before_json, expected_revision, status, attempts, idempotency_key, created_utc, updated_utc)
           VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)""",
        (spreadsheet_id, TAB_TRACKS, file_id, field_name,
         value_json_override if value_json_override is not None else canonical_json(value),
         value_type, canonical_json(expected_before), int(expected_revision), "pending", key, now, now),
    )


def enqueue_projection_diff(db: V3Database, transport: SheetTransport, spreadsheet_id: str, *, sheet_values: Optional[List[List[Any]]] = None,
                            exact_file_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Compare DB projection with the current Sheet by exact ID and enqueue only safe diffs."""
    validate_target_sheet_id(spreadsheet_id)
    canary_ids = _normalise_canary_sheet_ids(exact_file_ids)
    rows = build_projection_rows(db)
    if canary_ids is not None:
        allowed_ids = set(canary_ids)
        missing_canary = sorted(allowed_ids - {r.file_id for r in rows})
        if missing_canary:
            raise SheetV2Hold("canary_sheet_ids_missing:" + ",".join(missing_canary[:10]))
        rows = [r for r in rows if r.file_id in allowed_ids]
    by_id = {r.file_id: r for r in rows}
    if sheet_values is None:
        # Read the full Tracks tab: after canary filtering, len(rows) is only the
        # canary count, and a fixed 200-row window misses canary rows further down.
        track_range = f"'{TAB_TRACKS}'!A:Z"
        got = transport.get_values(spreadsheet_id, [track_range])
        sheet_values = got.get(track_range, [])
    layout = _header_layout(
        sheet_values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet_by_id = layout["by_id"]
    col_map = layout["col_map"]
    missing_new: List[SheetProjectionRow] = [r for r in rows if r.file_id not in sheet_by_id]
    if canary_ids is not None and missing_new:
        raise SheetV2Hold(
            "canary_projection_append_refused:"
            + ",".join(sorted(r.file_id for r in missing_new)[:10])
        )
    enqueued = 0
    preserved = 0
    format_noops = 0
    placeholder_version_noops = 0
    meaningful_version_noops = 0
    now = utc_iso()
    with db.writer() as conn:
        for row in rows:
            if row.file_id not in sheet_by_id:
                continue
            ridx, srow = sheet_by_id[row.file_id]
            rev_cell = srow[col_map["revision"]] if len(srow) > col_map["revision"] else ""
            try:
                sheet_obs_rev = int(float(rev_cell)) if str(rev_cell or "").strip() else 0
            except Exception:
                sheet_obs_rev = 0
            observed = {
                str(r["column_name"]): str(r["last_observed_value"])
                for r in conn.execute("SELECT * FROM sync_state WHERE spreadsheet_id=? AND tab_name=? AND file_id=?", (spreadsheet_id, TAB_TRACKS, row.file_id)).fetchall()
            }
            for key in HEADERS_KEYS_FOR_SYNC:
                col = COLUMNS[KEY_TO_COL[key]]
                desired = row.values.get(key, "")
                if key == "revision":
                    desired = max(int(row.revision), sheet_obs_rev)
                current_raw = srow[col_map[key]] if len(srow) > col_map[key] else ""
                current_val, _typ = _parse_value(key, current_raw)
                editable_col = bool(COLUMNS[KEY_TO_COL[key]]["editable"])
                if not editable_col and key != "revision":
                    if _val_str(_unformula_value(current_raw)) == _val_str(_unformula_value(desired)):
                        if _val_str(current_raw) != _val_str(desired):
                            format_noops += 1
                        continue
                    cls = classify_engine_cell_change(row, key, current_raw, desired)
                    if cls == "no_difference":
                        format_noops += 1
                        continue
                    if cls == "placeholder_version_preserved":
                        placeholder_version_noops += 1
                        continue
                    if cls == "meaningful_sheet_version_preserved":
                        meaningful_version_noops += 1
                        continue
                # Never auto-clear non-empty user values when resolver is missing/held/candidate.
                if key in ("genre", "subgenre", "bpm", "key") and not desired and current_val not in ("", None):
                    if row.field_states.get(key) not in ("accepted", "verified", "manual"):
                        conn.execute(
                            """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                               new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (spreadsheet_id, TAB_TRACKS, row.file_id, key, canonical_json(current_val), canonical_json(current_val),
                             "projection_preserve_user_value", int(sheet_obs_rev), "sync", "preserved_conflict",
                             canonical_json({"reason": "missing_or_unresolved_resolver_result_never_clears_user_value", "state": row.field_states.get(key)}), now),
                        )
                        preserved += 1
                        continue
                # Only update accepted/verified/manual metadata; structural fields always projected from engine.
                if key in ("genre", "subgenre", "bpm", "key") and not desired:
                    continue
                desired_norm = int(desired) if key == "bpm" and desired not in ("", None) else desired
                if str(current_val if current_val is not None else "") == str(desired_norm if desired_norm is not None else ""):
                    continue
                # Never overwrite a newer unapplied user edit on editable columns; expose conflict instead.
                if key in ("genre", "subgenre", "bpm", "key", "genre_lock", "subgenre_lock", "bpm_lock", "key_lock", "notes", "energy", "filth"):
                    prev_obs = str(observed.get(key, ""))
                    if str(current_raw if current_raw is not None else "") != prev_obs:
                        conn.execute(
                            """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                               new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (spreadsheet_id, TAB_TRACKS, row.file_id, key, canonical_json(current_raw), canonical_json(desired_norm),
                             "projection_skip_newer_user_edit", int(sheet_obs_rev), "sync", "conflict",
                             canonical_json({"reason": "newer_unapplied_user_edit_preserved"}), now),
                        )
                        preserved += 1
                        continue
                if observed.get(key) == str(desired_norm) and str(current_raw) == str(desired_norm):
                    continue
                val_type = "number" if key in ("bpm", "revision") else "string"
                _enqueue_outbox(
                    conn, spreadsheet_id=spreadsheet_id, file_id=row.file_id, field_name=key,
                    value=desired_norm, value_type=val_type, expected_before=current_raw,
                    expected_revision=max(int(row.revision), sheet_obs_rev),
                    idempotency_key=stable_fingerprint("projection", spreadsheet_id, row.file_id, key, canonical_json(desired_norm), str(current_raw), max(int(row.revision), sheet_obs_rev)),
                )
                enqueued += 1
    # Append new rows safely (exact IDs), using bounded batches and seeding sync_state.
    appended = 0
    if missing_new:
        append_grid = projection_grid(missing_new)
        start_row = max(layout["last_row"] + 1, 2)
        batch_rows = 100
        for start in range(0, len(append_grid), batch_rows):
            chunk = append_grid[start:start + batch_rows]
            r1 = start_row + start
            r2 = r1 + len(chunk) - 1
            transport.batch_update_values(spreadsheet_id, [{
                "range": f"'{TAB_TRACKS}'!A{r1}:{_col_letter(len(HEADERS))}{r2}",
                "values": chunk,
            }])
        with db.writer() as conn:
            for row in missing_new:
                for key in HEADERS_KEYS_FOR_SYNC:
                    val = row.values.get(key, "")
                    typ = "number" if isinstance(val, int) and not isinstance(val, bool) else ("empty" if val in ("", None) else "string")
                    conn.execute(
                        """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                           last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, row.file_id, key, str(val), typ, int(row.revision), utc_iso()),
                    )
        appended = len(missing_new)
    return {
        "enqueued": enqueued,
        "preserved_user_values": preserved,
        "appended_rows": appended,
        "format_normalization_ignored": format_noops,
        "placeholder_version_preserved": placeholder_version_noops,
        "meaningful_sheet_version_preserved": meaningful_version_noops,
    }


def flush_outbox(
    db: V3Database,
    transport: SheetTransport,
    spreadsheet_id: str,
    *,
    batch_size: int = 100,
    max_attempts: int = 3,
    exact_file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Flush pending outbox cells with CAS re-read, bounded batches and per-cell journal."""
    validate_target_sheet_id(spreadsheet_id)
    canary_ids = _normalise_canary_sheet_ids(exact_file_ids)
    allowed_ids = set(canary_ids) if canary_ids is not None else None
    batch_size = max(1, min(int(batch_size or 100), 500))
    if allowed_ids is not None:
        with db.reader() as conn:
            outside_pending = sorted({
                str(r["file_id"]) for r in conn.execute(
                    "SELECT file_id FROM sync_outbox WHERE target_spreadsheet_id=? AND status IN ('pending','in_flight')",
                    (spreadsheet_id,),
                ).fetchall()
                if str(r["file_id"]) not in allowed_ids
            })
        if outside_pending:
            raise SheetV2Hold("canary_outbox_scope_violation:" + ",".join(outside_pending[:10]))
    # Resume any interrupted in-flight rows (within the exact canary scope when bounded).
    with db.writer() as conn:
        if allowed_ids is None:
            conn.execute(
                "UPDATE sync_outbox SET status='pending', updated_utc=? WHERE target_spreadsheet_id=? AND status='in_flight'",
                (utc_iso(), spreadsheet_id),
            )
        else:
            rows = conn.execute(
                "SELECT outbox_id, file_id FROM sync_outbox WHERE target_spreadsheet_id=? AND status='in_flight'",
                (spreadsheet_id,),
            ).fetchall()
            for row in rows:
                if str(row["file_id"]) in allowed_ids:
                    conn.execute(
                        "UPDATE sync_outbox SET status='pending', updated_utc=? WHERE outbox_id=?",
                        (utc_iso(), int(row["outbox_id"])),
                    )
    applied = conflicts = failed = 0
    processed = 0
    while True:
        with db.reader() as conn:
            all_pending = [dict(r) for r in conn.execute(
                "SELECT * FROM sync_outbox WHERE target_spreadsheet_id=? AND status='pending' ORDER BY outbox_id",
                (spreadsheet_id,),
            ).fetchall()]
            if allowed_ids is not None:
                outside = sorted({str(r["file_id"]) for r in all_pending if str(r["file_id"]) not in allowed_ids})
                if outside:
                    raise SheetV2Hold("canary_outbox_scope_violation:" + ",".join(outside[:10]))
                pending = [r for r in all_pending if str(r["file_id"]) in allowed_ids][:batch_size]
            else:
                pending = all_pending[:batch_size]
        if not pending:
            break
        # Re-read current sheet rows by exact ID for CAS.
        max_row = 200000
        got = transport.get_values(spreadsheet_id, [f"'{TAB_TRACKS}'!A1:Z{max_row}"])
        srows = list(got.values())[0] if got else []
        layout = _header_layout(
            srows, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
            duplicate_prefix="duplicate_drive_id_in_sheet", allow_duplicates=True,
        )
        id_map = layout["by_id"]
        dup_ids = layout["duplicates"]
        col_map = layout["col_map"]
        for item in pending:
            processed += 1
            oid = int(item["outbox_id"])
            fid = str(item["file_id"])
            key = str(item["field_name"])
            try:
                desired = json.loads(str(item["value_json"]))
                expected_before = json.loads(str(item["expected_before_json"]))
            except Exception:
                desired = "" if item["value_json"] in ("", "null") else item["value_json"]
                expected_before = ""
            if fid in dup_ids:
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status='conflict', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                    conn.execute(
                        """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                           new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, fid, key, canonical_json(None), canonical_json(desired), "outbox_projection", 0, "sync", "conflict", canonical_json({"reason": "duplicate_exact_id_rows"}), utc_iso()),
                    )
                conflicts += 1
                continue
            if fid not in id_map:
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status='conflict', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                    conn.execute(
                        """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                           new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, fid, key, canonical_json(None), canonical_json(desired), "outbox_projection", 0, "sync", "conflict", canonical_json({"reason": "row_missing_on_reread"}), utc_iso()),
                    )
                conflicts += 1
                continue
            ridx, srow = id_map[fid]
            cidx = col_map[key]
            current_raw = srow[cidx] if len(srow) > cidx else ""
            current_val, _ = _parse_value(key, current_raw)
            # Detect a row revision race between preview/enqueue and flush.
            # The Sheets API has no multi-cell atomic CAS; re-read + conflict hold
            # is the strongest safe behavior and is never claimed as atomic CAS.
            if key != "revision":
                with db.reader() as rconn:
                    rev_obs_row = rconn.execute(
                        "SELECT last_observed_value FROM sync_state WHERE spreadsheet_id=? AND tab_name=? AND file_id=? AND column_name='revision'",
                        (spreadsheet_id, TAB_TRACKS, fid),
                    ).fetchone()
                if rev_obs_row is not None:
                    try:
                        obs_rev = int(float(str(rev_obs_row["last_observed_value"] or "").strip() or "0"))
                    except Exception:
                        obs_rev = 0
                    if obs_rev:
                        try:
                            cur_rev = _strict_sheet_revision(srow, col_map["revision"])
                        except Exception:
                            cur_rev = None
                        if cur_rev is None or cur_rev != obs_rev:
                            with db.writer() as conn:
                                conn.execute("UPDATE sync_outbox SET status='conflict', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                                conn.execute(
                                    """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                                       new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                                    (spreadsheet_id, TAB_TRACKS, fid, key, canonical_json(current_raw), canonical_json(desired), "outbox_projection", int(item["expected_revision"]), "sync", "conflict", canonical_json({"reason": "revision_changed_before_flush", "observed_revision": obs_rev, "current_revision": cur_rev}), utc_iso()),
                                )
                            conflicts += 1
                            continue
            if key in ("genre", "subgenre", "bpm", "key") and not desired and current_val not in ("", None):
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status='cancelled', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                conflicts += 1
                continue
            if str(current_val if current_val is not None else "") == str(desired if desired is not None else ""):
                # The remote cell already equals the desired value.  This can happen
                # after an uncertain acknowledgement where the remote write landed
                # but the response was lost.  Reconcile by readback: do not send a
                # second remote write and record at most one applied journal entry.
                with db.writer() as conn:
                    status_row = conn.execute("SELECT status FROM sync_outbox WHERE outbox_id=?", (oid,)).fetchone()
                    if status_row and str(status_row["status"]) == "pending":
                        conn.execute("UPDATE sync_outbox SET status='applied', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                        typ = "number" if isinstance(desired, int) and not isinstance(desired, bool) else ("empty" if desired in ("", None) else "string")
                        conn.execute(
                            """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                               last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                               VALUES (?,?,?,?,?,?,?,?)""",
                            (spreadsheet_id, TAB_TRACKS, fid, key, str(current_raw if current_raw is not None else desired), typ, int(item["expected_revision"]), utc_iso()),
                        )
                        conn.execute(
                            """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                               new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (spreadsheet_id, TAB_TRACKS, fid, key, canonical_json(current_raw), canonical_json(desired), "outbox_projection", int(item["expected_revision"]), "sync", "applied", canonical_json({"outbox_id": oid, "reconciled_after_remote_ack_uncertain": True}), utc_iso()),
                        )
                applied += 1
                continue
            if str(current_val if current_val is not None else "") != str(expected_before if expected_before is not None else ""):
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status='conflict', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                    conn.execute(
                        """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                           new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, fid, key, canonical_json(current_raw), canonical_json(desired), "outbox_projection", int(item["expected_revision"]), "sync", "conflict", canonical_json({"reason": "compare_and_swap_mismatch", "expected_before": expected_before, "current": current_raw}), utc_iso()),
                    )
                conflicts += 1
                continue
            try:
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status='in_flight', attempts=attempts+1, updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                # Verify the exact row/ID again immediately before writing (never trust old row position).
                _verify_row_file_id(transport, spreadsheet_id, ridx, fid, col_map["file_id"])
                desired_cell = formula_safe_text(desired) if key not in ("bpm", "revision") else int(desired)
                cell_range = _cell_a1(key, ridx, col_map)
                transport.batch_update_values(spreadsheet_id, [{
                    "range": cell_range,
                    "values": [[desired_cell]],
                }])
                readback = transport.get_values(spreadsheet_id, [cell_range])
                got_val = list(readback.values())[0][0][0] if readback and list(readback.values())[0] and list(readback.values())[0][0] else ""
                if str(got_val) != str(desired_cell):
                    raise SheetV2Hold("outbox_readback_mismatch")
                # Keep the in-memory row snapshot current for later cells of the
                # same row in this batch.  Real Sheets get_values returns copies,
                # so without this a revision write makes subsequent engine cells
                # look like an external revision race.
                if len(srow) <= cidx:
                    srow.extend([""] * (cidx + 1 - len(srow)))
                srow[cidx] = got_val
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status='applied', updated_utc=? WHERE outbox_id=?", (utc_iso(), oid))
                    typ = "number" if isinstance(desired, int) and not isinstance(desired, bool) else ("empty" if desired in ("", None) else "string")
                    conn.execute(
                        """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                           last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, fid, key, str(got_val), typ, int(item["expected_revision"]), utc_iso()),
                    )
                    conn.execute(
                        """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                           new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, fid, key, canonical_json(current_raw), canonical_json(desired), "outbox_projection", int(item["expected_revision"]), "sync", "applied", canonical_json({"outbox_id": oid}), utc_iso()),
                    )
                applied += 1
            except Exception as exc:
                attempts = int(item["attempts"]) + 1
                new_status = "failed" if attempts >= max_attempts else "pending"
                with db.writer() as conn:
                    conn.execute("UPDATE sync_outbox SET status=?, attempts=?, updated_utc=? WHERE outbox_id=?", (new_status, attempts, utc_iso(), oid))
                failed += 1
                break
        if failed and any(r["status"] == "failed" for r in pending):
            break
    return {"processed": processed, "applied": applied, "conflicts": conflicts, "failed": failed}


def _strict_sheet_revision(row: Sequence[Any], rev_ci: int) -> int:
    raw = row[rev_ci] if len(row) > rev_ci else None
    if isinstance(raw, bool):
        raise SheetV2Hold("invalid_sheet_revision")
    if isinstance(raw, int):
        iv = raw
    elif isinstance(raw, float) and raw.is_integer():
        iv = int(raw)
    elif isinstance(raw, str) and raw.strip() and raw.strip().isdigit():
        iv = int(raw.strip())
    else:
        raise SheetV2Hold("invalid_sheet_revision")
    if iv <= 0:
        raise SheetV2Hold("invalid_sheet_revision")
    return iv


def _formula_read_cell(transport: SheetTransport, spreadsheet_id: str, cell_range: str) -> Any:
    """Read one cell with FORMULA render option when the transport supports it."""
    try:
        got = transport.get_values(spreadsheet_id, [cell_range], value_render_option="FORMULA")
    except TypeError:
        got = transport.get_values(spreadsheet_id, [cell_range])
    if not isinstance(got, dict) or cell_range not in got or not isinstance(got[cell_range], list):
        raise SheetV2Hold("sheet_read_incomplete")
    rows = got[cell_range]
    if not rows:
        return ""
    first = rows[0]
    if not isinstance(first, (list, tuple)):
        raise SheetV2Hold("sheet_read_incomplete")
    if not first:
        return ""
    return first[0]


def _check_blank_lock_sheet_absence(
    transport: SheetTransport,
    spreadsheet_id: str,
    *,
    fid: str,
    field: str,
    meta_raw: Any,
    lock_raw: Any,
    ridx: int,
    col_map: Mapping[str, int],
) -> None:
    """Require truly absent metadata and an exact explicit LOCKED command cell."""
    if not (isinstance(meta_raw, str) and meta_raw == ""):
        raise SheetV2Hold("blank_lock_requires_truly_absent_metadata")
    if not (isinstance(lock_raw, str) and lock_raw == "LOCKED"):
        raise SheetV2Hold("blank_lock_requires_exact_LOCKED_command")
    meta_formula = _formula_read_cell(transport, spreadsheet_id, _cell_a1(field, ridx, col_map))
    lock_formula = _formula_read_cell(transport, spreadsheet_id, _cell_a1(f"{field}_lock", ridx, col_map))
    if not (isinstance(meta_formula, str) and meta_formula == ""):
        raise SheetV2Hold("blank_lock_requires_truly_absent_formula_value")
    if not (isinstance(lock_formula, str) and lock_formula == "LOCKED"):
        raise SheetV2Hold("blank_lock_lock_cell_has_formula_or_wrong_value")


def sync_user_edits(
    db: V3Database,
    transport: SheetTransport,
    spreadsheet_id: str,
    *,
    actor: str = "sheet_user",
    exact_file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Detect Sheet user edits, validate the whole batch, then apply in one transaction."""
    validate_target_sheet_id(spreadsheet_id)
    canary_ids = _normalise_canary_sheet_ids(exact_file_ids)
    allowed_ids = set(canary_ids) if canary_ids is not None else None
    rows = build_projection_rows(db)
    by_id = {r.file_id: r for r in rows}
    track_range = f"'{TAB_TRACKS}'!A:Z"
    try:
        got = transport.get_values(spreadsheet_id, [track_range])
    except Exception as exc:
        raise SheetV2Hold(f"sheet_read_failed:{exc}") from exc
    if not isinstance(got, dict) or track_range not in got or not isinstance(got.get(track_range), list):
        raise SheetV2Hold("sheet_read_incomplete")
    values = got[track_range]
    if any(not isinstance(r, (list, tuple)) for r in values):
        raise SheetV2Hold("sheet_read_incomplete")
    layout = _header_layout(
        values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet_rows = layout["by_id"]
    col_map = layout["col_map"]
    if allowed_ids is not None:
        missing_canary = sorted(allowed_ids - set(sheet_rows))
        if missing_canary:
            raise SheetV2Hold("canary_sheet_ids_missing:" + ",".join(missing_canary[:10]))

    editable_fields = (
        ("genre", "genre"), ("subgenre", "subgenre"), ("bpm", "bpm"), ("key", "key"),
        ("genre_lock", "genre"), ("subgenre_lock", "subgenre"), ("bpm_lock", "bpm"), ("key_lock", "key"),
    )
    conflicts: List[Dict[str, Any]] = []
    plans: List[Dict[str, Any]] = []
    metadata_conflict_plans: List[Dict[str, Any]] = []
    validation_error = False
    now = utc_iso()
    with db.reader() as conn:
        observed = {
            (str(r["file_id"]), str(r["column_name"])): str(r["last_observed_value"])
            for r in conn.execute("SELECT * FROM sync_state WHERE spreadsheet_id=? AND tab_name=?", (spreadsheet_id, TAB_TRACKS)).fetchall()
        }
    observed_plan = dict(observed)
    if allowed_ids is not None:
        outside_changed: List[str] = []
        editable_scan = [c["key"] for c in COLUMNS if c["editable"]]
        for fid, (ridx, srow) in sorted(sheet_rows.items()):
            if fid in allowed_ids or fid not in by_id:
                continue
            for key in editable_scan:
                ci = col_map[key]
                cur = str(srow[ci] if len(srow) > ci and srow[ci] is not None else "")
                if cur != observed.get((fid, key), ""):
                    outside_changed.append(f"{fid}:{key}")
        if outside_changed:
            raise SheetV2Hold("canary_sheet_scope_violation:" + ",".join(outside_changed[:10]))

    rev_ci = col_map["revision"]
    for fid in sorted(sheet_rows):
        if allowed_ids is not None and fid not in allowed_ids:
            continue
        ridx, srow = sheet_rows[fid]
        row_obj = by_id.get(fid)
        if not row_obj:
            continue
        rev_cache: Dict[str, Any] = {"value": None}

        def get_row_rev() -> int:
            if rev_cache["value"] is None:
                rv = _strict_sheet_revision(srow, rev_ci)
                obs_rev = observed.get((fid, "revision"))
                if obs_rev is None:
                    raise SheetV2Hold("stale_revision_re_read_required")
                try:
                    obs_int = int(float(obs_rev)) if str(obs_rev).strip() else 0
                except Exception:
                    obs_int = 0
                if obs_int != rv:
                    raise SheetV2Hold("stale_revision_re_read_required")
                rev_cache["value"] = rv
            return int(rev_cache["value"])

        def decision_revision_snapshot(field: str) -> Tuple[bool, Optional[int]]:
            with db.reader() as rconn:
                row = rconn.execute(
                    "SELECT revision FROM field_decisions WHERE file_id=? AND field_name=?", (fid, field)
                ).fetchone()
            return (row is not None, int(row["revision"]) if row is not None else None)

        for col_key, field in editable_fields:
            cidx = col_map[col_key]
            raw_current = srow[cidx] if len(srow) > cidx else ""
            cur_str = str(raw_current if raw_current is not None else "")
            prev = observed_plan.get((fid, col_key), "")
            if cur_str == prev:
                continue
            is_lock_col = col_key.endswith("_lock")
            meta_changed = (not is_lock_col) and cur_str != prev
            lock_col = f"{field}_lock"
            lock_ci = col_map[lock_col]
            raw_lock = srow[lock_ci] if len(srow) > lock_ci else ""
            lock_norm = str(raw_lock or "").strip().upper()
            lock_prev = observed_plan.get((fid, lock_col), "").strip().upper()
            if is_lock_col and lock_norm == "CLEAR":
                try:
                    sheet_rev = get_row_rev()
                    rrow = _verify_row_file_id(transport, spreadsheet_id, ridx, fid, col_map["file_id"], error="row_id_cas_mismatch")
                    if _strict_sheet_revision(rrow, rev_ci) != sheet_rev:
                        raise SheetV2Hold("revision_changed_re_read_required")
                    rr_lock = rrow[lock_ci] if len(rrow) > lock_ci else ""
                    if not (isinstance(rr_lock, str) and rr_lock.strip().upper() == "CLEAR"):
                        raise SheetV2Hold("lock_command_changed_re_read_required")
                    dec_present, dec_rev = decision_revision_snapshot(field)
                    plans.append({
                        "action": "clear_lock", "file_id": fid, "field": field, "column": col_key,
                        "ridx": ridx, "prev": prev, "cur": cur_str, "sheet_rev": sheet_rev,
                        "decision_present": dec_present, "decision_revision": dec_rev,
                    })
                except Exception as exc:
                    validation_error = True
                    conflicts.append({"file_id": fid, "field": field, "reason": str(exc)})
                continue
            if is_lock_col:
                if lock_norm != "LOCKED":
                    validation_error = True
                    conflicts.append({"file_id": fid, "field": field, "column": col_key, "reason": "invalid_lock_command"})
                    continue
                try:
                    sheet_rev = get_row_rev()
                    if not (isinstance(raw_current, str) and raw_current == "LOCKED"):
                        raise SheetV2Hold("lock_requires_exact_LOCKED_command")
                    val_raw = srow[col_map[field]] if len(srow) > col_map[field] else ""
                    sheet_absent = isinstance(val_raw, str) and val_raw == ""
                    blank = False
                    val: Any = ""
                    if sheet_absent:
                        _check_blank_lock_sheet_absence(
                            transport, spreadsheet_id, fid=fid, field=field,
                            meta_raw=val_raw, lock_raw=raw_current, ridx=ridx, col_map=col_map,
                        )
                        with db.reader() as rconn:
                            try:
                                pre = validate_blank_lock_preconditions(rconn, fid, field)
                            except BlankLockValidationError as exc:
                                raise SheetV2Hold(str(exc)) from exc
                        blank = True
                        val = ""
                    else:
                        val, _ = _parse_value(field, val_raw)
                        if field in ("genre", "subgenre"):
                            val_s = str(val or "").strip()
                            if field == "genre":
                                res = resolve_parent(val_s)
                                if not res.get("canonical"):
                                    raise SheetV2Hold("invalid_genre_lock_value")
                                if res.get("status") == "review":
                                    raise SheetV2Hold("ambiguous_genre_requires_explicit_policy")
                                val = res["canonical"]
                            else:
                                res = resolve_subgenre(val_s)
                                if not res.get("canonical"):
                                    raise SheetV2Hold("invalid_subgenre_lock_value")
                                if res.get("status") == "review":
                                    raise SheetV2Hold("ambiguous_subgenre_requires_explicit_policy")
                                pval_raw = srow[col_map["genre"]] if len(srow) > col_map["genre"] else ""
                                pcan = resolve_parent(pval_raw).get("canonical") or ""
                                if pcan and res.get("parent") and res["parent"] != pcan:
                                    raise SheetV2Hold(f"subgenre_parent_mismatch:{res['parent']}!={pcan}")
                                val = res["canonical"]
                        if val in ("", None):
                            raise SheetV2Hold("lock_requires_nonempty_value")
                    rrow = _verify_row_file_id(transport, spreadsheet_id, ridx, fid, col_map["file_id"], error="row_id_cas_mismatch")
                    if _strict_sheet_revision(rrow, rev_ci) != sheet_rev:
                        raise SheetV2Hold("revision_changed_re_read_required")
                    rr_meta = rrow[col_map[field]] if len(rrow) > col_map[field] else ""
                    rr_lock = rrow[col_map[col_key]] if len(rrow) > col_map[col_key] else ""
                    if blank:
                        if not (isinstance(rr_meta, str) and rr_meta == ""):
                            raise SheetV2Hold("blank_lock_requires_truly_absent_metadata")
                        if not (isinstance(rr_lock, str) and rr_lock == "LOCKED"):
                            raise SheetV2Hold("blank_lock_requires_exact_LOCKED_command")
                    else:
                        if str(rr_meta if rr_meta is not None else "") != str(val_raw if val_raw is not None else ""):
                            raise SheetV2Hold("metadata_changed_re_read_required")
                        if not (isinstance(rr_lock, str) and rr_lock.strip().upper() == "LOCKED"):
                            raise SheetV2Hold("lock_command_changed_re_read_required")
                    dec_present, dec_rev = decision_revision_snapshot(field)
                    plans.append({
                        "action": "set_lock", "file_id": fid, "field": field, "column": col_key,
                        "ridx": ridx, "prev": prev, "cur": cur_str, "sheet_rev": sheet_rev,
                        "value": str(val), "blank": blank,
                        "decision_present": dec_present, "decision_revision": dec_rev,
                    })
                except Exception as exc:
                    validation_error = True
                    conflicts.append({"file_id": fid, "field": field, "reason": str(exc)})
                continue
            if meta_changed:
                if lock_norm != "LOCKED":
                    try:
                        sheet_rev = get_row_rev()
                    except Exception:
                        sheet_rev = 0
                    metadata_conflict_plans.append({
                        "file_id": fid, "field": field, "column": col_key, "prev": prev,
                        "cur": cur_str, "row_value": str(row_obj.values.get(field) or ""),
                        "sheet_rev": sheet_rev,
                    })
                    conflicts.append({"file_id": fid, "field": field, "reason": "metadata_edit_without_lock_command"})
                    continue
                try:
                    sheet_rev = get_row_rev()
                    val, _ = _parse_value(field, raw_current)
                    if field == "genre":
                        res = resolve_parent(str(val))
                        if not res.get("canonical") or res.get("status") == "review":
                            raise SheetV2Hold("invalid_genre_edit_value")
                        val = res["canonical"]
                    elif field == "subgenre":
                        res = resolve_subgenre(str(val))
                        if not res.get("canonical") or res.get("status") == "review":
                            raise SheetV2Hold("invalid_subgenre_edit_value")
                        val = res["canonical"]
                    if val in ("", None):
                        raise SheetV2Hold("deliberate_clear_requires_CLEAR_command")
                    rrow = _verify_row_file_id(transport, spreadsheet_id, ridx, fid, col_map["file_id"], error="row_id_cas_mismatch")
                    if str(rrow[cidx] if len(rrow) > cidx else "") != cur_str:
                        raise SheetV2Hold("edited_cell_changed_re_read_required")
                    if _strict_sheet_revision(rrow, rev_ci) != sheet_rev:
                        raise SheetV2Hold("revision_changed_re_read_required")
                    dec_present, dec_rev = decision_revision_snapshot(field)
                    plans.append({
                        "action": "locked_edit", "file_id": fid, "field": field, "column": col_key,
                        "lock_col": lock_col, "lock_raw": lock_norm, "ridx": ridx, "prev": prev,
                        "cur": cur_str, "sheet_rev": sheet_rev, "value": str(val),
                        "decision_present": dec_present, "decision_revision": dec_rev,
                    })
                    observed_plan[(fid, lock_col)] = "LOCKED"
                except Exception as exc:
                    validation_error = True
                    conflicts.append({"file_id": fid, "field": field, "reason": str(exc)})
                continue
        for ukey in ("notes", "energy", "filth"):
            cidx = col_map[ukey]
            raw_current = srow[cidx] if len(srow) > cidx else ""
            cur_str = str(raw_current if raw_current is not None else "")
            prev = observed_plan.get((fid, ukey), "")
            if cur_str == prev:
                continue
            try:
                if ukey == "energy" and cur_str not in ENERGY_VALUES:
                    raise SheetV2Hold("invalid_energy_value")
                if ukey == "filth" and cur_str not in ENERGY_VALUES:
                    raise SheetV2Hold("invalid_filth_value")
                val = _unformula(cur_str)
                _verify_row_file_id(transport, spreadsheet_id, ridx, fid, col_map["file_id"], error="row_id_cas_mismatch")
                try:
                    journal_rev = _strict_sheet_revision(srow, rev_ci)
                except Exception:
                    journal_rev = 0
                plans.append({
                    "action": "user_field_edit", "file_id": fid, "field": ukey, "column": ukey,
                    "prev": prev, "cur": cur_str, "value": val, "sheet_rev": journal_rev,
                })
            except Exception as exc:
                validation_error = True
                conflicts.append({"file_id": fid, "field": ukey, "reason": str(exc)})

    if validation_error or metadata_conflict_plans:
        if metadata_conflict_plans and not validation_error:
            with db.writer() as conn:
                for p in metadata_conflict_plans:
                    conn.execute(
                        """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                           new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (spreadsheet_id, TAB_TRACKS, p["file_id"], p["column"], canonical_json(p["prev"]), canonical_json(p["cur"]), "user_edit_requires_explicit_lock", p["sheet_rev"], actor, "conflict", canonical_json({"reason": "metadata_edit_without_lock_command"}), now),
                    )
                    conn.execute(
                        """INSERT INTO metadata_conflicts(file_id, field_name, existing_value, incoming_value, existing_source,
                           incoming_source, version, created_utc, resolved, resolution_note)
                           VALUES (?,?,?,?,?,?,?,?,0,?)""",
                        (p["file_id"], p["field"], p["row_value"], p["cur"], "v3_db", "sheet_edit", max(1, int(p["sheet_rev"])), now, "user edit requires explicit LOCKED lock command"),
                    )
        return {"commands": [], "conflicts": conflicts, "applied": 0, "conflict_count": len(conflicts)}

    commands: List[Dict[str, Any]] = []
    applied = 0

    def check_recheck_in_tx(conn: sqlite3.Connection, p: Mapping[str, Any]) -> None:
        obs_row = conn.execute(
            "SELECT last_observed_value FROM sync_state WHERE spreadsheet_id=? AND tab_name=? AND file_id=? AND column_name=?",
            (spreadsheet_id, TAB_TRACKS, p["file_id"], p["column"]),
        ).fetchone()
        cur_obs = str(obs_row["last_observed_value"]) if obs_row is not None else ""
        if cur_obs != str(p["prev"]):
            raise SheetV2Hold("stale_sync_state_rechecked_in_transaction")
        rev_row = conn.execute(
            "SELECT last_observed_value FROM sync_state WHERE spreadsheet_id=? AND tab_name=? AND file_id=? AND column_name='revision'",
            (spreadsheet_id, TAB_TRACKS, p["file_id"]),
        ).fetchone()
        if p["action"] != "user_field_edit":
            if rev_row is None:
                raise SheetV2Hold("stale_revision_rechecked_in_transaction")
            try:
                obs_rev = int(float(rev_row["last_observed_value"]))
            except Exception:
                obs_rev = 0
            if obs_rev != int(p["sheet_rev"]):
                raise SheetV2Hold("stale_revision_rechecked_in_transaction")
            dec_row = conn.execute(
                "SELECT revision FROM field_decisions WHERE file_id=? AND field_name=?",
                (p["file_id"], p["field"]),
            ).fetchone()
            if (dec_row is not None) != bool(p.get("decision_present")):
                raise SheetV2Hold("stale_decision_rechecked_in_transaction")
            if dec_row is not None and int(dec_row["revision"]) != int(p.get("decision_revision")):
                raise SheetV2Hold("stale_decision_rechecked_in_transaction")

    with db.writer() as conn:
        for p in plans:
            fid = str(p["file_id"])
            field = str(p["field"])
            col_key = str(p["column"])
            sheet_rev = int(p["sheet_rev"])
            action = p["action"]
            check_recheck_in_tx(conn, p)
            if action == "set_lock":
                if p.get("blank"):
                    try:
                        validate_blank_lock_preconditions(
                            conn, fid, field, expected_decision_revision=int(p["decision_revision"])
                        )
                    except BlankLockValidationError as exc:
                        raise SheetV2Hold(str(exc)) from exc
                val = p["value"]
                set_manual_lock(conn, fid, field, val, source="sheet_lock", note=f"sheet row revision {sheet_rev}", actor=actor)
                set_field_decision(
                    conn, fid, field, val, "manual", "HIGH", "manual_lock",
                    ["manual"], actor=actor, updated_utc=now, force_revision=True,
                )
                conn.execute(
                    """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                       new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, col_key, canonical_json(p["prev"]), canonical_json("LOCKED"), "set_manual_lock", sheet_rev, actor, "applied", canonical_json({"field": field, "value": val}), now),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, col_key, "LOCKED", "string", sheet_rev + 1, now),
                )
                # The Sheet already holds exact LOCKED.  Do not enqueue a redundant same-value write.
                applied += 1
                commands.append({"file_id": fid, "field": field, "action": "set_lock", "value": val, "status": "applied"})
            elif action == "clear_lock":
                cleared = clear_manual_lock(conn, fid, field)
                set_field_decision(
                    conn, fid, field, "", "missing", "", "manual_lock_cleared_pending_resolution",
                    [], actor=actor, updated_utc=now, force_revision=True,
                )
                conn.execute(
                    """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                       new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, col_key, canonical_json(p["prev"]), canonical_json(""), "clear_manual_lock", sheet_rev, actor, "applied", canonical_json({"field": field, "cleared": cleared}), now),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, col_key, "", "empty", sheet_rev + 1, now),
                )
                _enqueue_outbox(conn, spreadsheet_id=spreadsheet_id, file_id=fid, field_name=col_key, value="", value_type="string", expected_before=p["cur"], expected_revision=sheet_rev + 1)
                applied += 1
                commands.append({"file_id": fid, "field": field, "action": "clear_lock", "status": "applied"})
            elif action == "locked_edit":
                lock_col = str(p["lock_col"])
                val = p["value"]
                set_manual_lock(conn, fid, field, val, source="sheet_edit", note=f"sheet row revision {sheet_rev}", actor=actor)
                set_field_decision(conn, fid, field, val, "manual", "HIGH", "manual_lock", ["manual"], actor=actor, updated_utc=now, force_revision=True)
                conn.execute(
                    """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                       new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, col_key, canonical_json(p["prev"]), canonical_json(val), "locked_user_edit", sheet_rev, actor, "applied", canonical_json({"field": field}), now),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, col_key, str(val), "number" if isinstance(val, int) else "string", sheet_rev + 1, now),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, lock_col, "LOCKED", "string", sheet_rev + 1, now),
                )
                _enqueue_outbox(conn, spreadsheet_id=spreadsheet_id, file_id=fid, field_name=col_key, value=val, value_type="number" if isinstance(val, int) else "string", expected_before=p["cur"], expected_revision=sheet_rev + 1)
                _enqueue_outbox(conn, spreadsheet_id=spreadsheet_id, file_id=fid, field_name=lock_col, value="LOCKED", value_type="string", expected_before=p["lock_raw"], expected_revision=sheet_rev + 1)
                applied += 1
                commands.append({"file_id": fid, "field": field, "action": "locked_edit", "value": val, "status": "applied"})
            elif action == "user_field_edit":
                ukey = field
                val = p["value"]
                existing = conn.execute("SELECT * FROM user_track_fields WHERE file_id=?", (fid,)).fetchone()
                if existing:
                    conn.execute(f"UPDATE user_track_fields SET {ukey}=?, updated_utc=? WHERE file_id=?", (val, now, fid))
                else:
                    conn.execute("INSERT INTO user_track_fields(file_id, notes, energy, filth, updated_utc) VALUES (?,?,?,?,?)", (fid, val if ukey == "notes" else "", val if ukey == "energy" else "", val if ukey == "filth" else "", now))
                conn.execute(
                    """INSERT INTO sheet_edit_journal(spreadsheet_id, tab_name, row_file_id, column_name, old_value_json,
                       new_value_json, command_type, revision, actor, result, detail_json, created_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, ukey, canonical_json(p["prev"]), canonical_json(p["cur"]), "user_field_edit", sheet_rev, actor, "applied", canonical_json({"field": ukey}), now),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO sync_state(spreadsheet_id, tab_name, file_id, column_name,
                       last_observed_value, last_observed_type, last_observed_revision, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (spreadsheet_id, TAB_TRACKS, fid, ukey, p["cur"], "string", 0, now),
                )
                applied += 1
                commands.append({"file_id": fid, "field": ukey, "action": "user_field_edit", "status": "applied"})
    return {"commands": commands, "conflicts": conflicts, "applied": applied, "conflict_count": len(conflicts)}


def _canary_sync_preflight(
    db: V3Database,
    transport: SheetTransport,
    spreadsheet_id: str,
    canary_ids: Sequence[str],
) -> Dict[str, Any]:
    """Reject out-of-scope edits, unknown/appended rows and out-of-scope outbox rows before any mutation."""
    allowed_ids = set(str(x) for x in canary_ids)
    rows = build_projection_rows(db)
    by_id = {r.file_id: r for r in rows}
    missing_db = sorted(allowed_ids - set(by_id))
    if missing_db:
        raise SheetV2Hold("canary_sheet_ids_missing:" + ",".join(missing_db[:10]))
    track_range = f"'{TAB_TRACKS}'!A:Z"
    got = transport.get_values(spreadsheet_id, [track_range])
    values = got.get(track_range, [])
    layout = _header_layout(
        values, headers=HEADERS, header_to_key=HEADER_TO_KEY, tab=TAB_TRACKS,
        duplicate_prefix="duplicate_drive_id_in_sheet",
    )
    sheet_rows = layout["by_id"]
    col_map = layout["col_map"]
    missing_sheet = sorted(allowed_ids - set(sheet_rows))
    if missing_sheet:
        raise SheetV2Hold("canary_sheet_ids_missing:" + ",".join(missing_sheet[:10]))
    unknown_rows = sorted(set(sheet_rows) - set(by_id))
    if unknown_rows:
        raise SheetV2Hold("canary_sheet_unknown_rows:" + ",".join(unknown_rows[:10]))
    editable_scan = [c["key"] for c in COLUMNS if c["editable"]]
    with db.reader() as conn:
        observed = {
            (str(r["file_id"]), str(r["column_name"])): str(r["last_observed_value"])
            for r in conn.execute(
                "SELECT * FROM sync_state WHERE spreadsheet_id=? AND tab_name=?",
                (spreadsheet_id, TAB_TRACKS),
            ).fetchall()
        }
        outside_outbox = sorted({
            str(r["file_id"]) for r in conn.execute(
                "SELECT file_id FROM sync_outbox WHERE target_spreadsheet_id=? AND status IN ('pending','in_flight')",
                (spreadsheet_id,),
            ).fetchall()
            if str(r["file_id"]) not in allowed_ids
        })
    if outside_outbox:
        raise SheetV2Hold("canary_outbox_scope_violation:" + ",".join(outside_outbox[:10]))
    outside_changed: List[str] = []
    for fid, (_ridx, srow) in sorted(sheet_rows.items()):
        if fid in allowed_ids:
            continue
        for key in editable_scan:
            ci = col_map[key]
            cur = str(srow[ci] if len(srow) > ci and srow[ci] is not None else "")
            if cur != observed.get((fid, key), ""):
                outside_changed.append(f"{fid}:{key}")
    if outside_changed:
        raise SheetV2Hold("canary_sheet_scope_violation:" + ",".join(outside_changed[:10]))
    return {
        "rows": len(sheet_rows),
        "canary_ids": sorted(allowed_ids),
        "unknown_rows": 0,
        "outside_changed": 0,
        "outside_outbox": 0,
    }


def sync_sheet_v2(
    db: V3Database,
    config: Any,
    transport: SheetTransport,
    *,
    apply_full_projection: bool = False,
    exact_file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Coordinated sync: read user commands, then safely project DB diffs via outbox."""
    sid = str(getattr(config, "sheet_id_v2", "") or "").strip()
    validate_target_sheet_id(sid, legacy_sheet_id=str(getattr(config, "legacy_sheet_id", LEGACY_SHEET_ID) or LEGACY_SHEET_ID))
    canary_ids = _normalise_canary_sheet_ids(exact_file_ids)
    if canary_ids is not None:
        _canary_sync_preflight(db, transport, sid, canary_ids)
    edits = sync_user_edits(db, transport, sid, exact_file_ids=canary_ids)
    flush1 = flush_outbox(db, transport, sid, exact_file_ids=canary_ids)
    projection = enqueue_projection_diff(db, transport, sid, exact_file_ids=canary_ids)
    flush2 = flush_outbox(db, transport, sid, exact_file_ids=canary_ids)
    return {
        "spreadsheet_id": sid,
        "canary_file_ids": canary_ids or [],
        "user_edits": edits,
        "outbox_before": flush1,
        "projection": projection,
        "outbox_after": flush2,
    }
