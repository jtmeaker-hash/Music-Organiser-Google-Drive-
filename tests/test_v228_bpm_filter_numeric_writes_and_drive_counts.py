"""v2.2.8 tests: explicit BPM-only field filter, fill-only policy, mixed-field row isolation,
true integer numeric BPM serialization (Google Sheets numberValue), raw type verification,
legacy v2.2.7 string-BPM queue compatibility & type-preserving rollback, read-only BPM type
audit & digest-bound type-only repair proposal, Drive per-invocation vs cumulative move counts,
and actual CLI entry point / zero-network replay verification."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from musicvault.cli.v225 import run_bpm_type_audit, run_sheet_batches, run_trust_benchmark
from musicvault.config import Config
from musicvault.core.bpm_type_audit import audit_bpm_cell_types, build_bpm_type_repair_queue
from musicvault.core.library_authority import load_authority_records
from musicvault.core.parent_route_batch import (
    build_parent_route_batch_plan,
    execute_parent_route_batch_plan,
)
from musicvault.core.sheet_batch_queue import (
    QUEUE_VERSION,
    approve_queue,
    build_batch_queue,
    verify_queue_integrity,
)
from musicvault.core.sheet_live import build_live_field_plan, read_sheet_snapshot
from musicvault.core.sheets_sync import (
    PreWriteRefusalError,
    execute_approved_tracks_writes,
    rollback_sheets_manifest,
    serialize_cell_value,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import parse_user_entered_value

HEADERS = [
    "Original Filename", "Source Folder", "Genre", "Subgenre", "BPM (full)", "Camelot Key",
    "Energy /10", "Filth /10", "Format", "Size (MB)", "Proposed Filename", "Processing Status",
    "Analysis Confidence", "Drive File URL", "Drive File ID", "Notes / Override",
    "Review Star", "Review Reasons", "BPM State", "Key State", "Genre State", "Subgenre State",
    "Metadata Lock JSON", "Metadata Evidence Summary", "Last Review UTC", "Review Status",
    "Secondary Influence",
]
_CELL_RE = re.compile(r"^([A-Z]+)(\d*)$")


def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


class RealisticGoogleSheetsTransport:
    """API-shaped Google Sheets v4 fake transport storing exact ``userEnteredValue`` structs.

    Preserves the exact distinction between ``{"numberValue": 170}`` and ``{"stringValue": "170"}``
    under ``valueInputOption='RAW'``, ``UNFORMATTED_VALUE``, ``FORMATTED_VALUE``, ``FORMULA``,
    and ``spreadsheets.get(includeGridData=True)``.
    """

    def __init__(self, *, corrupt_bpm_to_string: bool = False):
        self.cells: Dict[tuple, Dict[str, Any]] = {}  # (row_1, col_0) -> userEnteredValue dict
        self.protected: List[Dict[str, Any]] = []
        self.wire_writes: List[List[Dict[str, Any]]] = []
        self.corrupt_bpm_to_string = corrupt_bpm_to_string
        self.fail_next_write: Optional[str] = None
        self.max_row = 1

    def set_raw(self, row: int, col: int, value: Any) -> None:
        self.max_row = max(self.max_row, row)
        if value is None or value == "":
            self.cells[(row, col)] = {}
        elif isinstance(value, bool):
            self.cells[(row, col)] = {"boolValue": value}
        elif isinstance(value, (int, float)):
            self.cells[(row, col)] = {"numberValue": value}
        elif isinstance(value, str) and value.startswith("="):
            self.cells[(row, col)] = {"formulaValue": value}
        else:
            self.cells[(row, col)] = {"stringValue": str(value)}

    def add_track_row(
        self,
        row: int,
        fid: str,
        name: str,
        *,
        genre: Any = "",
        subgenre: Any = "",
        bpm: Any = "",
        key: Any = "",
        note: Any = "untouched-note",
    ) -> None:
        self.set_raw(row, 0, name)
        self.set_raw(row, 1, "Unsorted Import")
        self.set_raw(row, 2, genre)
        self.set_raw(row, 3, subgenre)
        self.set_raw(row, 4, bpm)
        self.set_raw(row, 5, key)
        self.set_raw(row, 14, fid)
        self.set_raw(row, 15, note)

    def uev(self, row: int, col: int) -> Dict[str, Any]:
        return dict(self.cells.get((row, col)) or {})

    def _cell_render(self, row: int, col: int, render: str) -> Any:
        u = self.cells.get((row, col)) or {}
        if not u:
            return ""
        if render == "FORMULA":
            if "formulaValue" in u:
                return u["formulaValue"]
            if "numberValue" in u:
                return u["numberValue"]
            return u.get("stringValue", "")
        if render == "UNFORMATTED_VALUE":
            if "numberValue" in u:
                return u["numberValue"]
            if "stringValue" in u:
                return u["stringValue"]
            if "formulaValue" in u:
                return "160"
            return ""
        # FORMATTED_VALUE
        if "numberValue" in u:
            v = u["numberValue"]
            return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)
        if "stringValue" in u:
            return u["stringValue"]
        if "formulaValue" in u:
            return "160"
        return ""

    def _parse(self, rng: str):
        body = rng.replace("'", "").split("!", 1)[1]
        s, e = body.split(":", 1) if ":" in body else (body, body)
        sm, em = _CELL_RE.match(s), _CELL_RE.match(e)
        assert sm and em, rng
        c0 = _col_idx(sm.group(1))
        r0 = int(sm.group(2) or 1)
        c1 = _col_idx(em.group(1))
        r1 = int(em.group(2) or max(self.max_row, r0))
        return r0, r1, c0, c1

    def fetch_header_row(self, sid: str, rng: str = "Tracks!1:1") -> List[str]:
        return list(HEADERS)

    def fetch_master_rows(self, sid: str, rng: str = "Tracks!A2:AA") -> List[List[Any]]:
        return self.read_values(sid, rng, value_render_option="FORMATTED_VALUE")

    def read_values(self, sid: str, rng: str, value_render_option: str = "FORMATTED_VALUE") -> List[List[Any]]:
        r0, r1, c0, c1 = self._parse(rng)
        if r0 == 1 and r1 == 1:
            return [HEADERS[c0 : c1 + 1]]
        out = []
        for r in range(r0, r1 + 1):
            row_vals = [self._cell_render(r, c, value_render_option) for c in range(c0, c1 + 1)]
            out.append(row_vals)
        return out

    def batch_read_values(
        self, sid: str, ranges: List[str], value_render_option: Optional[str] = None
    ) -> List[List[List[Any]]]:
        render = value_render_option or "FORMATTED_VALUE"
        return [self.read_values(sid, rng, value_render_option=render) for rng in ranges]

    def read_cells_user_entered(self, sid: str, ranges: List[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for rng in ranges:
            r0, _r1, c0, _c1 = self._parse(rng)
            u = self.uev(r0, c0)
            fmt = self._cell_render(r0, c0, "FORMATTED_VALUE")
            out[rng] = parse_user_entered_value({"userEnteredValue": u, "formattedValue": fmt})
        return out

    def get_spreadsheet_metadata(self, sid: str) -> Dict[str, Any]:
        return {"sheets": [{"properties": {"title": "Tracks"}, "protectedRanges": list(self.protected)}]}

    def batch_write_values_raw(self, sid: str, data: List[Dict[str, Any]]) -> Dict[str, Any]:
        if self.fail_next_write:
            msg = self.fail_next_write
            self.fail_next_write = None
            raise RuntimeError(msg)
        self.wire_writes.append(list(data))
        for entry in data:
            r0, _r1, c0, _c1 = self._parse(entry["range"])
            val = entry["values"][0][0]
            if self.corrupt_bpm_to_string and c0 == 4 and isinstance(val, int):
                self.set_raw(r0, c0, str(val))
            else:
                self.set_raw(r0, c0, val)
        return {"responses": [{"updatedCells": len(data)}]}


def _make_env(tmp_path: Path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    export_dir = tmp_path / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / ".env").write_text(
        "SOURCE_FOLDER_ID=SRC_ROOT\n"
        "VAULT_FOLDER_ID=VAULT_ROOT\n"
        "SHEET_ID=SHEET_V228\n"
        "DRY_RUN=True\n"
        "TERMS_CLEARED_PROVIDERS=discogs\n"
        f"EXPORT_DIR={export_dir}\n",
        encoding="utf-8",
    )
    cfg = Config(config_dir=cfg_dir)
    db = Database(cfg.db_path)
    return cfg, db


def _seed_track(db: Database, fid: str, name: str, *, bpm: Optional[float] = None, key: str = "", genre: Optional[List[str]] = None):
    t = Track(
        file_id=fid,
        name=name,
        parent_id="SRC_ROOT",
        metadata=TrackMetadata(
            artist="Artist",
            title=name,
            duration=200.0,
            version="v1",
            identity_origin="embedded",
            identity_confidence="verified_embedded",
        ),
    )
    db.save_track(t)
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'SRC_ROOT', ?, 'SRC_ROOT', ?, 'scan1', 0) "
            "ON CONFLICT(role, root_id, file_id) DO NOTHING",
            (fid, json.dumps([name])),
        )
        conn.execute(
            "UPDATE tracks SET research_status='success', research_attempts=1, research_version='v1', "
            "research_incomplete=0 WHERE file_id=?",
            (fid,),
        )
        if bpm is not None or key:
            conn.execute(
                "INSERT OR REPLACE INTO acoustic_analyses("
                "file_id, content_version, status, raw_bpm, bpm, bpm_confidence, octave_corrected, "
                "bpm_prominence, bpm_window_spread, key, key_confidence, analyzer_version) "
                "VALUES (?, 'v1', 'completed', ?, ?, ?, 0, 0.5, 0.5, ?, ?, '2.2.0')",
                (
                    fid,
                    bpm,
                    int(round(bpm)) if bpm is not None else None,
                    "MEDIUM" if bpm is not None else "",
                    key or None,
                    "HIGH" if key else "",
                ),
            )
    cands: List[Candidate] = []
    if bpm is not None or key:
        cands.append(
            Candidate(
                provider="Local Acoustic DSP",
                source_family="local_acoustic",
                title=name,
                artists=["Artist"],
                bpm=bpm,
                key=key or None,
                duration=200.0,
                verification="Duration supported",
                match_confidence="exact",
                content_version="v1",
                source_metadata={"key_confidence": "HIGH"} if key else {},
            )
        )
    if genre:
        cands.append(
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title=name,
                artists=["Artist"],
                genre=genre,
                duration=200.0,
                verification="Duration supported",
                match_confidence="exact",
                content_version="v1",
            )
        )
    if cands:
        db.save_candidates(fid, cands)


# ---------------------------------------------------------------------------
# 1. BPM-Only Filter, Mixed-Row Isolation, Fill-Only, Numeric BPM Write & Rollback
# ---------------------------------------------------------------------------


def test_bpm_only_fill_only_mixed_row_isolation_and_true_numeric_write_end_to_end(tmp_path):
    cfg, db = _make_env(tmp_path)
    # Mixed row: BOTH BPM (empty fill) AND Key (empty fill) AND Subgenre (placeholder) resolved!
    _seed_track(db, "FID_MIX", "Mixed Track.wav", bpm=170.0, key="1B", genre=["Hardstyle", "Rawstyle"])
    # Second row: BPM only fill
    _seed_track(db, "FID_BPM", "BPM Only.wav", bpm=155.0)
    # Third row: Key only (should NOT enter BPM-only queue at all!)
    _seed_track(db, "FID_KEY", "Key Only.wav", key="9A")
    # Fourth row: Protected BPM cell -> must stay held!
    _seed_track(db, "FID_PROT", "Protected.wav", bpm=160.0)
    # Fifth row: Formula BPM cell -> must stay held!
    _seed_track(db, "FID_FORM", "Formula.wav", bpm=150.0)

    transport = RealisticGoogleSheetsTransport()
    transport.add_track_row(2, "FID_MIX", "Mixed Track.wav", genre="Hardstyle", subgenre="Needs Review", bpm="", key="")
    transport.add_track_row(3, "FID_BPM", "BPM Only.wav", genre="Hardstyle", subgenre="", bpm="", key="")
    transport.add_track_row(4, "FID_KEY", "Key Only.wav", genre="Hardstyle", subgenre="", bpm="", key="")
    transport.add_track_row(5, "FID_PROT", "Protected.wav", genre="Hardstyle", subgenre="", bpm="", key="")
    transport.add_track_row(6, "FID_FORM", "Formula.wav", genre="Hardstyle", subgenre="", bpm="=150", key="")
    transport.protected.append({"range": {"startRowIndex": 4, "endRowIndex": 5, "startColumnIndex": 4, "endColumnIndex": 5}})

    # Prepare BPM-only fill-only queue (filtering happens BEFORE digest & batching!)
    prep = run_sheet_batches(
        cfg,
        db,
        action="prepare",
        fields=["bpm"],
        fill_only=True,
        label="bpm_pilot",
        sheets_override=transport,
    )
    queue = prep["queue"]
    qpath = Path(prep["queue_path"])
    assert queue["status"] == "queued"
    assert queue["allowed_fields"] == ["bpm"]
    assert queue["fill_only"] is True
    assert queue["counts"]["rows"] == 2
    assert queue["counts"]["cells"] == 2
    assert verify_queue_integrity(queue)["valid"] is True

    # Verify mixed row contributed ONLY BPM cell — ZERO Key/Subgenre cells!
    batch = queue["batches"][0]
    all_fields = {fc["field"] for r in batch["rows"] for fc in r["field_changes"]}
    assert all_fields == {"bpm"}
    assert set(batch["file_ids"]) == {"FID_MIX", "FID_BPM"}
    assert all(cw["value_type"] == "number" for r in batch["rows"] for cw in r["cell_writes"])

    # Approve and run ONE batch
    appr = run_sheet_batches(
        cfg,
        db,
        action="approve",
        queue_path=qpath,
        confirm_sha256=queue["queue_sha256"],
        batch_id=batch["batch_id"],
    )
    assert appr["approval"]["batches"][0]["batch_id"] == batch["batch_id"]

    res = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id=batch["batch_id"],
        sheets_override=transport,
        executor_override=transport,
    )
    assert res["executions"][0]["status"] == "applied_verified"
    assert res["executions"][0]["verification"]["type_verified"] is True
    assert res["executions"][0]["verification"]["type_mismatch_count"] == 0

    # Wire payload MUST contain true Python int (NOT str) for BPM!
    assert len(transport.wire_writes) == 1
    written_map = {item["range"]: item["values"][0][0] for item in transport.wire_writes[0]}
    assert set(written_map.keys()) == {"Tracks!E2", "Tracks!E3"}
    assert type(written_map["Tracks!E2"]) is int and written_map["Tracks!E2"] == 170
    assert type(written_map["Tracks!E3"]) is int and written_map["Tracks!E3"] == 155

    # Exact Google Sheets userEnteredValue MUST be numberValue (NOT stringValue!)
    assert transport.uev(2, 4) == {"numberValue": 170}
    assert transport.uev(3, 4) == {"numberValue": 155}
    # Mixed row Key/Subgenre and unrelated Notes/Formulas/Protected cells MUST be untouched!
    assert transport.uev(2, 5) == {}
    assert transport.uev(2, 3) == {"stringValue": "Needs Review"}
    assert transport.uev(2, 15) == {"stringValue": "untouched-note"}
    assert transport.uev(4, 5) == {}
    assert transport.uev(5, 4) == {}
    assert transport.uev(6, 4) == {"formulaValue": "=150"}

    # Repeat run MUST produce zero new writes
    writes_before = len(transport.wire_writes)
    rep = run_sheet_batches(
        cfg,
        db,
        action="run",
        queue_path=qpath,
        batch_id=batch["batch_id"],
        sheets_override=transport,
        executor_override=transport,
    )
    assert len(transport.wire_writes) == writes_before
    assert rep["executions"][0]["status"] == "skipped_already_verified"

    # Rollback restores empty cells cleanly
    rb = run_sheet_batches(
        cfg,
        db,
        action="rollback",
        queue_path=qpath,
        confirm_sha256=queue["queue_sha256"],
        batch_id=batch["batch_id"],
        executor_override=transport,
    )
    assert rb["results"][0]["status"] == "rolled_back"
    assert transport.uev(2, 4) == {}
    assert transport.uev(3, 4) == {}


def test_verification_fails_when_transport_stores_bpm_as_string_instead_of_number(tmp_path):
    cfg, db = _make_env(tmp_path)
    _seed_track(db, "FID_STR_BUG", "String Bug.wav", bpm=160.0)
    bad_transport = RealisticGoogleSheetsTransport(corrupt_bpm_to_string=True)
    bad_transport.add_track_row(2, "FID_STR_BUG", "String Bug.wav", bpm="")

    snap = read_sheet_snapshot(bad_transport, cfg.sheet_id)
    loaded = load_authority_records(db, cfg, scope="all")
    plan = build_live_field_plan(snap, loaded["tracks"], fields=("bpm",), fill_only=True)
    res = execute_approved_tracks_writes(
        cfg, db, bad_transport, plan, plan["preview_sha256"]
    )
    assert bad_transport.uev(2, 4) == {"stringValue": "160"}
    assert res["status"] == "applied_verification_mismatch"
    assert res["verification"]["type_mismatch_count"] == 1
    assert res["verification"]["mismatched_cells"][0]["reason"] == "type_mismatch"


def test_multi_batch_25_row_cap_approval_isolation_and_tamper_refusal(tmp_path):
    cfg, db = _make_env(tmp_path)
    transport = RealisticGoogleSheetsTransport()
    for i in range(1, 31):
        fid = f"FID_{i:03d}"
        _seed_track(db, fid, f"Track {i:03d}.wav", bpm=150.0 + (i % 10))
        transport.add_track_row(i + 1, fid, f"Track {i:03d}.wav", bpm="")

    prep = run_sheet_batches(
        cfg, db, action="prepare", fields=["bpm"], fill_only=True, max_rows=25, label="cap", sheets_override=transport
    )
    q = prep["queue"]
    qpath = Path(prep["queue_path"])
    assert q["counts"]["batches"] == 2
    assert q["batches"][0]["row_count"] == 25
    assert q["batches"][1]["row_count"] == 5

    # Approve ONLY batch 1; running with max_batches=5 MUST NOT run batch 2!
    run_sheet_batches(
        cfg, db, action="approve", queue_path=qpath, confirm_sha256=q["queue_sha256"], batch_id="cap-b001"
    )
    res = run_sheet_batches(
        cfg, db, action="resume", queue_path=qpath, max_batches=5, sheets_override=transport, executor_override=transport
    )
    assert len(res["executions"]) == 1
    assert res["executions"][0]["batch_id"] == "cap-b001"
    # Batch 2 rows remain untouched!
    assert transport.uev(27, 4) == {}

    # Tamper test: editing a cell value inside the saved queue file MUST be refused!
    raw = json.loads(qpath.read_text(encoding="utf-8"))
    raw["queue"]["batches"][1]["rows"][0]["cell_writes"][0]["after"] = "999"
    tampered_path = tmp_path / "tampered_queue.json"
    tampered_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RuntimeError, match="integrity verification"):
        run_sheet_batches(
            cfg, db, action="approve", queue_path=tampered_path, confirm_sha256=q["queue_sha256"], batch_id="cap-b002"
        )


def test_legacy_v227_string_bpm_queue_compatibility_and_rollback(tmp_path):
    cfg, db = _make_env(tmp_path)
    transport = RealisticGoogleSheetsTransport()
    transport.add_track_row(2, "FID_LEG", "Legacy Track.wav", bpm="")

    # Construct an unmodified legacy v2.2.7 payload (no value_type on cell_writes)
    from musicvault.core.sheets_sync import _compute_preview_sha256

    row_updates = [
        {
            "row_num": 2,
            "file_id": "FID_LEG",
            "drive_id_col_0": 14,
            "name": "Legacy Track.wav",
            "cell_writes": [{"range": "Tracks!E2", "col_index_0": 4, "before": "", "after": "155"}],
            "field_changes": [{"field": "bpm", "range": "Tracks!E2", "before": "", "after": "155", "category": "fill"}],
        }
    ]
    scope = {"selected_file_ids": ["FID_LEG"], "fields": ["bpm"], "catalogue_only": False}
    sha = _compute_preview_sha256(cfg.sheet_id, row_updates, [], scope=scope)
    legacy_payload = {
        "version": QUEUE_VERSION,
        "status": "ok",
        "schema_valid": True,
        "spreadsheet_id": cfg.sheet_id,
        "proposed_row_updates": row_updates,
        "header_writes": [],
        "preview_sha256": sha,
        "approval_id": "legacy-v227-appr",
        "selected_file_ids": ["FID_LEG"],
        "pilot_fields": ["bpm"],
        "catalogue_only": False,
        "metadata_only": True,
    }
    res = execute_approved_tracks_writes(cfg, db, transport, legacy_payload, sha)
    assert res["status"] == "applied_verified"
    # Legacy untyped queue preserves string semantics safely without mutating legacy digest
    assert transport.uev(2, 4) == {"stringValue": "155"}
    rb = rollback_sheets_manifest(cfg, db, transport, res["manifest_id"])
    assert rb["status"] == "rolled_back"
    assert transport.uev(2, 4) == {}


# ---------------------------------------------------------------------------
# 2. Read-Only BPM Type Audit & Optional Digest-Bound Type-Only Repair
# ---------------------------------------------------------------------------


def test_bpm_type_audit_and_type_only_repair_roundtrip_preserves_original_type_on_rollback(tmp_path):
    cfg, db = _make_env(tmp_path)
    transport = RealisticGoogleSheetsTransport()
    transport.add_track_row(2, "FID_STR1", "String 170.wav", bpm="170")   # stringValue -> repairable!
    transport.add_track_row(3, "FID_NUM1", "Numeric 160.wav", bpm=160)    # numberValue -> already numeric!
    transport.add_track_row(4, "FID_EMP1", "Empty.wav", bpm="")           # empty
    transport.add_track_row(5, "FID_FRM1", "Formula.wav", bpm="=150")     # formula -> never touched!
    transport.add_track_row(6, "FID_PRT1", "Protected.wav", bpm="155")    # protected -> never touched!
    transport.add_track_row(7, "FID_FLT1", "Float.wav", bpm=154.5)        # float -> not integer repairable
    transport.protected.append({"range": {"startRowIndex": 5, "endRowIndex": 6, "startColumnIndex": 4, "endColumnIndex": 5}})

    # Step 1: Read-only audit writes NOTHING
    audit_res = run_bpm_type_audit(cfg, db, propose_repair=True, sheets_override=transport)
    assert len(transport.wire_writes) == 0
    counts = audit_res["audit"]["counts"]
    assert counts["string_integer"] == 1
    assert counts["numeric_integer"] == 1
    assert counts["empty"] == 1
    assert counts["formula"] == 1
    assert counts["protected"] == 1
    assert counts["numeric_float"] == 1

    # Step 2: Optional digest-bound repair proposal targets ONLY FID_STR1 (not executed automatically!)
    q = audit_res["repair_queue"]
    qpath = Path(audit_res["repair_queue_path"])
    assert q["status"] == "queued"
    assert q["counts"]["rows"] == 1
    assert q["batches"][0]["file_ids"] == ["FID_STR1"]
    assert len(transport.wire_writes) == 0

    # Step 3: Approve and execute type-only repair -> "170" stringValue becomes 170 numberValue!
    run_sheet_batches(cfg, db, action="approve", queue_path=qpath, confirm_sha256=q["queue_sha256"], batch_id=q["batches"][0]["batch_id"])
    run_res = run_sheet_batches(
        cfg, db, action="run", queue_path=qpath, batch_id=q["batches"][0]["batch_id"],
        sheets_override=transport, executor_override=transport,
    )
    assert run_res["executions"][0]["status"] == "applied_verified"
    assert transport.uev(2, 4) == {"numberValue": 170}
    assert transport.uev(3, 4) == {"numberValue": 160}
    assert transport.uev(5, 4) == {"formulaValue": "=150"}
    assert transport.uev(6, 4) == {"stringValue": "155"}

    # Step 4: Rollback MUST restore original raw stringValue ("170"), not numberValue!
    rb = run_sheet_batches(
        cfg, db, action="rollback", queue_path=qpath, confirm_sha256=q["queue_sha256"],
        batch_id=q["batches"][0]["batch_id"], executor_override=transport,
    )
    assert rb["results"][0]["status"] == "rolled_back"
    assert transport.uev(2, 4) == {"stringValue": "170"}


# ---------------------------------------------------------------------------
# 3. Drive Per-Invocation vs Historical/Cumulative Move Counts
# ---------------------------------------------------------------------------


def test_drive_move_reports_per_invocation_vs_historical_cumulative_counts(tmp_path):
    cfg, db = _make_env(tmp_path)
    _seed_track(db, "FID_MV1", "Hardstyle Track 1.wav", genre=["Hardstyle"])
    _seed_track(db, "FID_MV2", "Hardstyle Track 2.wav", genre=["Hardstyle"])

    class FakeDrive:
        def __init__(self):
            self.parents = {
                "FID_MV1": ["SRC_ROOT"],
                "FID_MV2": ["SRC_ROOT"],
                "HS_FOLDER": ["VAULT_ROOT"],
                "SRC_ROOT": [],
                "VAULT_ROOT": [],
            }
            self.names = {
                "FID_MV1": "Hardstyle Track 1.wav",
                "FID_MV2": "Hardstyle Track 2.wav",
                "HS_FOLDER": "Hardstyle",
                "SRC_ROOT": "Source",
                "VAULT_ROOT": "Vault",
            }
            self.patch_calls = 0

        def get_children_folders(self, parent_id: str):
            return {"Hardstyle": ["HS_FOLDER"]} if parent_id == "VAULT_ROOT" else {}

        def inspect_file(self, file_id: str):
            return {"id": file_id, "name": self.names[file_id], "parents": list(self.parents[file_id]), "trashed": False}

        def move_file(self, file_id: str, new_parent_id: str, old_parent_id: str, allow_live_writes: bool = False):
            assert allow_live_writes is True
            self.patch_calls += 1
            self.parents[file_id] = [new_parent_id]
            return {"id": file_id, "parents": [new_parent_id]}

    drive = FakeDrive()
    transport = RealisticGoogleSheetsTransport()
    transport.add_track_row(2, "FID_MV1", "Hardstyle Track 1.wav")
    transport.add_track_row(3, "FID_MV2", "Hardstyle Track 2.wav")

    from musicvault.core.manual_state import build_manual_snapshot

    manual_snap = build_manual_snapshot(db, sheets=transport, spreadsheet_id=cfg.sheet_id)
    plan = build_parent_route_batch_plan(
        cfg, db, drive, scope="source", max_items=10, manual_snapshot=manual_snap,
        field_level_eligibility=True, enforce_licensing=True,
    )
    assert plan["counts"]["eligible"] == 2

    # First execution: 2 new moves, 2 PATCHes
    r1 = execute_parent_route_batch_plan(
        cfg, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["FID_MV1", "FID_MV2"], manual_snapshot=manual_snap,
    )
    assert drive.patch_calls == 2
    assert r1["counts"]["moved"] == 2
    assert r1["historical_cumulative_counts"]["moved"] == 2
    assert r1["invocation_counts"]["moved_this_run"] == 2
    assert r1["invocation_counts"]["attempted_this_run"] == 2
    assert r1["invocation_counts"]["skipped_already_moved"] == 0

    # Repeat execution: 0 new PATCHes, 0 moved_this_run, 2 skipped_already_moved, cumulative stays 2!
    r2 = execute_parent_route_batch_plan(
        cfg, db, drive, plan, plan["plan_sha256"],
        approve_file_ids=["FID_MV1", "FID_MV2"], manual_snapshot=manual_snap,
    )
    assert drive.patch_calls == 2
    assert r2["counts"]["moved"] == 2
    assert r2["historical_cumulative_counts"]["moved"] == 2
    assert r2["invocation_counts"]["moved_this_run"] == 0
    assert r2["invocation_counts"]["attempted_this_run"] == 0
    assert r2["invocation_counts"]["skipped_already_moved"] == 2


# ---------------------------------------------------------------------------
# 4. Actual CLI Entry Point Verification
# ---------------------------------------------------------------------------


def test_cli_entry_point_version_and_v228_flags(tmp_path):
    cfg_dir = tmp_path / "cli_cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / ".env").write_text("SOURCE_FOLDER_ID=S\nVAULT_FOLDER_ID=V\nSHEET_ID=SH\nDRY_RUN=True\n")
    env = {**os.environ, "MUSICVAULT_CONFIG_DIR": str(cfg_dir)}
    repo_root = Path(__file__).resolve().parents[1]

    v_out = subprocess.run(
        [sys.executable, "-m", "musicvault", "--version"],
        cwd=str(repo_root), env=env, capture_output=True, text=True, check=True,
    )
    assert "2.2.8" in (v_out.stdout + v_out.stderr)

    sb_help = subprocess.run(
        [sys.executable, "-m", "musicvault", "sheet-batches", "--help"],
        cwd=str(repo_root), env=env, capture_output=True, text=True, check=True,
    )
    assert "--field" in sb_help.stdout
    assert "--fill-only" in sb_help.stdout

    bta_help = subprocess.run(
        [sys.executable, "-m", "musicvault", "bpm-type-audit", "--help"],
        cwd=str(repo_root), env=env, capture_output=True, text=True, check=True,
    )
    assert "--propose-repair" in bta_help.stdout

    tb_out = subprocess.run(
        [sys.executable, "-m", "musicvault", "trust-benchmark"],
        cwd=str(repo_root), env=env, capture_output=True, text=True, check=True,
    )
    assert "Trust Benchmark" in tb_out.stdout
    assert "BLOCKED" in tb_out.stdout


def test_menu_60_defaults_to_bpm_only_fill_only_and_preserves_legacy_pilot(tmp_path, monkeypatch):
    import musicvault.cli.menu as menu

    cfg, db = _make_env(tmp_path)
    calls = []

    def fake_batches(config, database, **kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(menu, "run_sheet_batches", fake_batches)
    answers = iter(["", "FID_A,FID_B", "source"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))

    menu._sheet_batch_menu(cfg, db, "60")
    assert len(calls) == 1
    assert calls[0]["action"] == "prepare"
    assert calls[0]["fields"] == ["bpm"]
    assert calls[0]["fill_only"] is True
    assert calls[0]["label"] == "bpm_pilot"
    assert calls[0]["selected_file_ids"] == ["FID_A", "FID_B"]
    assert calls[0]["scope"] == "source"

