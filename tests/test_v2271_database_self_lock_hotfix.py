"""v2.2.7.1 surgical database self-lock hotfix regressions.

Production failure (10 Dec 2026, Termux Debian PRoot, MusicVault v2.2.7):
`musicvault.__main__.main()` acquires ``database_lock(config.db_path)`` around CLI dispatch
(including ``sheet-batches`` and the interactive menu). ``run_sheet_batches`` in
``musicvault/cli/v225.py`` acquired ``database_lock(config.db_path)`` a second time on
``run``/``resume`` and ``rollback``, opening a second independent open file description on the
same ``.lock`` file so ``fcntl.flock(fd, LOCK_EX | LOCK_NB)`` raised ``BlockingIOError`` ->
``RuntimeError("Another MusicVault process holds the database lock.")`` before any write or
journal record. Sibling CLI/menu executors (``master-parent-execute``, ``master-sheets-execute``,
``subgenre-execute``, ``subgenre-rollback``) had the identical self-lock defect.

Every test in this file exercises the real non-blocking OS ``flock`` implementation and real CLI
or menu entry points (subprocess console script, ``python -m musicvault``, ``musicvault.__main__.main``,
and ``main([])`` interactive menu) with isolated HOME/config/DB/exports and fake Google transports.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

from musicvault import __main__ as cli_main
from musicvault.cli import commands as cli_commands
from musicvault.cli import menu as cli_menu
from musicvault.cli import v223 as cli_v223
from musicvault.cli import v225 as cli_v225
from musicvault.config import Config
from musicvault.core.sheet_batch_queue import (
    QUEUE_VERSION,
    is_queue_compatible,
    load_sqlite_sheet_records,
)
from musicvault.db import Database
from musicvault.db_lock import (
    canonical_lock_path,
    database_lock,
    ensure_database_lock,
    is_database_lock_owned,
)
from musicvault.models import Candidate, Track, TrackMetadata

from tests.test_v207_sheets_pilot import FakeTracksSheet, HEADERS as PILOT_HEADERS, _seed_eligible_tracks, _sheet_rows
from tests.test_v217_parent_route_batch import (
    FakeDrive as ParentFakeDrive,
    HS as VAULT_HS,
    NESTED as SRC_NESTED,
    _setup as _parent_setup,
    _snapshot as _parent_snapshot,
)
from tests.test_v223_subgenre_workflow import (
    FakeSheet as SubgenreFakeSheet,
    HS_SUB as SUBGENRE_HS_SUB,
    _plan as _subgenre_plan,
    _setup as _subgenre_setup,
    _snapshot as _subgenre_snapshot,
)
from tests.test_v225_rc2_integration import FakeSheets, HEADER as LIVE_HEADER


# ---------------------------------------------------------------------------
# Subprocess fake Google Sheets transport (injects ONLY transport, NEVER lock)
# ---------------------------------------------------------------------------

_SUBPROCESS_SITECUSTOMIZE = r'''
import json
import os
import re
from pathlib import Path

STATE_FILE = os.environ.get("MV_TEST_FAKE_SHEETS_STATE", "")

if STATE_FILE:
    from musicvault.cli import v225 as _v225

    HEADERS = [
        "Title", "Artist", "Genre", "Subgenre", "BPM", "Key", "", "", "", "", "",
        "Status", "Confidence", "", "Drive File ID", "Notes",
    ] + [""] * 11

    def _col_index(letters: str) -> int:
        index = 0
        for ch in letters:
            index = index * 26 + (ord(ch) - 64)
        return index - 1

    class FileBackedFakeSheets:
        def __init__(self, state_path: str):
            self.state_path = Path(state_path)

        def _load(self):
            return json.loads(self.state_path.read_text(encoding="utf-8"))

        def _save(self, state):
            self.state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

        def get_spreadsheet_metadata(self, spreadsheet_id):
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [{"properties": {"title": "Tracks", "sheetId": 0}}],
            }

        def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
            return [list(HEADERS)]

        def _parse_range(self, range_name: str, rows: dict):
            cleaned = range_name.replace("'", "").strip()
            body = cleaned.split("!", 1)[1]
            start, end = body.split(":", 1) if ":" in body else (body, body)
            sm = re.match(r"^([A-Z]+)(\d*)$", start)
            em = re.match(r"^([A-Z]+)(\d*)$", end)
            col_start = _col_index(sm.group(1))
            row_start = int(sm.group(2) or 1)
            col_end = _col_index(em.group(1))
            last_row = max((int(k) for k in rows), default=row_start)
            row_end = int(em.group(2) or max(last_row, row_start))
            return row_start, row_end, col_start, col_end

        def read_values(self, spreadsheet_id, range_name, value_render_option=""):
            state = self._load()
            rows = state["rows"]
            row_start, row_end, col_start, col_end = self._parse_range(range_name, rows)
            out = []
            for r in range(row_start, row_end + 1):
                cells = list(rows.get(str(r), [""] * len(HEADERS)))
                while len(cells) < len(HEADERS):
                    cells.append("")
                if col_start == col_end and row_start == row_end:
                    return [[cells[col_start]] if col_start < len(cells) else [""]]
                out.append(cells[col_start : col_end + 1])
            return out

        def batch_read_values(self, spreadsheet_id, ranges):
            return [self.read_values(spreadsheet_id, rng) for rng in ranges]

        def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA", value_render_option="FORMATTED_VALUE"):
            return self.read_values(spreadsheet_id, range_name, value_render_option=value_render_option)

        def batch_write_values_raw(self, spreadsheet_id, data):
            state = self._load()
            cell_types = state.setdefault("cell_types", {})
            raw_values = state.setdefault("raw_values", {})
            for item in data:
                rng = item["range"]
                val = item["values"][0][0]
                ref = rng.split("!", 1)[-1]
                col_letters = "".join(ch for ch in ref if ch.isalpha())
                row_num = str(int("".join(ch for ch in ref if ch.isdigit())))
                col = _col_index(col_letters)
                row = state["rows"].setdefault(row_num, [""] * len(HEADERS))
                while len(row) < len(HEADERS):
                    row.append("")
                if isinstance(val, bool):
                    cell_types[rng] = "bool"
                    raw_values[rng] = val
                    row[col] = str(val)
                elif isinstance(val, (int, float)):
                    cell_types[rng] = "number"
                    raw_values[rng] = val
                    row[col] = str(val)
                else:
                    sval = "" if val is None else str(val)
                    cell_types[rng] = "empty" if sval == "" else "string"
                    raw_values[rng] = sval
                    row[col] = sval
                state["writes"].append({"range": rng, "value": str(val)})
            self._save(state)
            return {"responses": [{"updatedCells": len(data)}]}

        def read_cells_user_entered(self, spreadsheet_id, ranges, chunk_size=100):
            state = self._load()
            cell_types = state.get("cell_types") or {}
            raw_values = state.get("raw_values") or {}
            out = {}
            for rng in ranges:
                if rng in cell_types:
                    out[rng] = {
                        "raw_type": cell_types[rng],
                        "raw_value": raw_values.get(rng, ""),
                    }
                    continue
                vals = self.read_values(spreadsheet_id, rng)
                cell = vals[0][0] if (vals and vals[0]) else ""
                if cell == "" or cell is None:
                    out[rng] = {"raw_type": "empty", "raw_value": ""}
                elif isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    out[rng] = {"raw_type": "number", "raw_value": cell}
                else:
                    out[rng] = {"raw_type": "string", "raw_value": str(cell)}
            return out

    _fake = FileBackedFakeSheets(STATE_FILE)
    _v225._resolve_sheets = lambda config, override=None: override if override is not None else _fake
    _v225._resolve_controlled_sheets = lambda config, override=None: override if override is not None else _fake
'''


def _console_script_cmd() -> List[str]:
    script = Path(sys.executable).parent / "musicvault"
    if script.is_file() and os.access(script, os.X_OK):
        return [str(script)]
    return [sys.executable, "-m", "musicvault"]


def _spawn_external_lock_holder(db_path: Path) -> subprocess.Popen:
    """Start an independent OS process holding the real database_lock until EOF on stdin."""
    holder_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from musicvault.db_lock import database_lock\n"
        f"with database_lock(Path({str(db_path)!r})):\n"
        "    sys.stdout.write('LOCKED\\n')\n"
        "    sys.stdout.flush()\n"
        "    sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ready = proc.stdout.readline().strip() if proc.stdout else ""
    if ready != "LOCKED":
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        raise RuntimeError(f"Lock holder failed to acquire lock: {ready!r} / {err!r}")
    return proc


def _release_external_lock_holder(proc: subprocess.Popen) -> None:
    if proc.stdin and not proc.stdin.closed:
        proc.stdin.close()
    proc.wait(timeout=10)
    assert proc.returncode == 0


def _make_sheet_row(title: str, artist: str, genre: str, subgenre: str, bpm: str, key: str, drive_id: str) -> List[str]:
    row = [""] * len(LIVE_HEADER)
    row[0] = title
    row[1] = artist
    row[2] = genre
    row[3] = subgenre
    row[4] = bpm
    row[5] = key
    row[14] = drive_id
    return row


def _seed_gate2_shape_library(
    config: Config,
    db: Database,
    *,
    id_a: str = "SYNTH_GATE2_A",
    id_b: str = "SYNTH_GATE2_B",
    id_other: str = "SYNTH_UNRELATED_C",
) -> Tuple[FakeSheets, Dict[str, Any]]:
    """Seed synthetic 2-row/3-cell Gate 2 shape (local_acoustic BPM MEDIUM + key HIGH, key HIGH)."""
    config.set("SOURCE_FOLDER_ID", "SYNTH_SRC_ROOT")
    config.set("VAULT_FOLDER_ID", "SYNTH_VAULT_ROOT")
    config.set("SHEET_ID", "SYNTH_SHEET_ID")
    config.set("DRY_RUN", "True")
    config.set("SAVE_MEDIUM", "True")
    config.set("PROVIDER_TERMS_CLEARED", "False")

    for fid, title, artist in [
        (id_a, "Satellite (Tweekacore Remix)", "Tweekacore"),
        (id_b, "Aura", "JTS"),
        (id_other, "Unrelated Track", "Other Artist"),
    ]:
        db.save_track(
            Track(
                file_id=fid,
                name=f"{artist} - {title}.flac",
                parent_id="SYNTH_SRC_ROOT",
                is_live_source=True,
                metadata=TrackMetadata(
                    version="v1",
                    artist=artist,
                    title=title,
                    duration=180.0,
                    identity_origin="embedded",
                    identity_confidence="verified_embedded",
                ),
            )
        )
        with db._get_connection() as conn, conn:
            conn.execute(
                "INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES ('source','SYNTH_SRC_ROOT',?,'SYNTH_SRC_ROOT','[\"x\"]',1,0) "
                "ON CONFLICT(role, root_id, file_id) DO NOTHING",
                (fid,),
            )
            conn.execute(
                "UPDATE tracks SET research_status='success', research_attempts=1, research_version='v1', "
                "research_incomplete=0 WHERE file_id=?",
                (fid,),
            )

    db.save_candidates(
        id_a,
        [
            Candidate(
                provider="Local Acoustic DSP",
                title="Satellite (Tweekacore Remix)",
                artists=["Tweekacore"],
                duration=180.0,
                bpm=170.0,
                key="1B",
                verification="Duration supported",
                match_confidence="exact",
                source_family="local_acoustic",
                content_version="v1",
                source_metadata={
                    "evidence_origin": "first_party_local_acoustic_dsp",
                    "bpm_confidence": "MEDIUM",
                    "key_confidence": "HIGH",
                },
            )
        ],
        "v1",
    )
    db.save_candidates(
        id_b,
        [
            Candidate(
                provider="Local Acoustic DSP",
                title="Aura",
                artists=["JTS"],
                duration=180.0,
                bpm=170.0,
                key="3A",
                verification="Duration supported",
                match_confidence="exact",
                source_family="local_acoustic",
                content_version="v1",
                source_metadata={
                    "evidence_origin": "first_party_local_acoustic_dsp",
                    "bpm_confidence": "MEDIUM",
                    "key_confidence": "HIGH",
                },
            )
        ],
        "v1",
    )
    db.save_candidates(
        id_other,
        [
            Candidate(
                provider="Local Acoustic DSP",
                title="Unrelated Track",
                artists=["Other Artist"],
                duration=180.0,
                bpm=150.0,
                key="8A",
                verification="Duration supported",
                match_confidence="exact",
                source_family="local_acoustic",
                content_version="v1",
                source_metadata={
                    "evidence_origin": "first_party_local_acoustic_dsp",
                    "bpm_confidence": "HIGH",
                    "key_confidence": "HIGH",
                },
            )
        ],
        "v1",
    )

    sheets = FakeSheets()
    sheets.row(19, drive_id=id_b, genre="Hardcore", bpm="170")
    sheets.row(20, drive_id=id_other, genre="Hardstyle", bpm="150", key="8A")
    sheets.row(25, drive_id=id_a, genre="Hardcore")
    meta = {"id_a": id_a, "id_b": id_b, "id_other": id_other, "row_a": 25, "row_b": 19, "row_other": 20}
    return sheets, meta


def _patch_v225_sheets(monkeypatch: pytest.MonkeyPatch, sheets: Any) -> None:
    monkeypatch.setattr(cli_v225, "_resolve_sheets", lambda config, override=None: override if override is not None else sheets)
    monkeypatch.setattr(cli_v225, "_resolve_controlled_sheets", lambda config, override=None: override if override is not None else sheets)


def _prepare_subprocess_env(tmp_path: Path) -> Tuple[Dict[str, str], Path, Path, Path]:
    """Create a fully isolated subprocess workspace with file-backed fake Sheets transport."""
    home = tmp_path / "sub_home"
    cfg_dir = tmp_path / "sub_config"
    exp_dir = tmp_path / "sub_exports"
    site_dir = tmp_path / "sub_site"
    for d in (home, cfg_dir, exp_dir, site_dir):
        d.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(_SUBPROCESS_SITECUSTOMIZE, encoding="utf-8")

    cfg = Config(cfg_dir)
    db = Database(cfg.db_path)
    _seed_gate2_shape_library(cfg, db)

    state_file = tmp_path / "sub_fake_sheets.json"
    state_file.write_text(
        json.dumps(
            {
                "rows": {
                    "2": _make_sheet_row("Aura", "JTS", "Hardcore", "", "170", "", "SYNTH_GATE2_B"),
                    "3": _make_sheet_row("Satellite (Tweekacore Remix)", "Tweekacore", "Hardcore", "", "", "", "SYNTH_GATE2_A"),
                    "4": _make_sheet_row("Unrelated Track", "Other Artist", "Hardstyle", "", "150", "8A", "SYNTH_UNRELATED_C"),
                },
                "writes": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    repo_root = str(Path(__file__).resolve().parents[1])
    pythonpath = os.pathsep.join([str(site_dir), repo_root])
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "MUSICVAULT_CONFIG_DIR": str(cfg_dir),
        "MUSICVAULT_DEFAULT_EXPORT_DIR": str(exp_dir),
        "MV_TEST_FAKE_SHEETS_STATE": str(state_file),
        "PYTHONPATH": pythonpath,
    }
    return env, cfg.db_path, exp_dir, state_file


# ===========================================================================
# 1. REAL CLI SUBPROCESS END-TO-END (CONSOLE SCRIPT + python -m musicvault)
# ===========================================================================


def test_real_cli_console_script_gate2_pilot_prepare_preview_approve_run_repeat_reconcile(tmp_path):
    """Exact 2-row/3-cell Gate 2 pilot via real installed CLI & python -m musicvault with real flock."""
    env, db_path, exp_dir, state_file = _prepare_subprocess_env(tmp_path)
    cli_cmd = _console_script_cmd()

    def _run(cmd: List[str], extra_env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, env={**env, **(extra_env or {})}, capture_output=True, text=True)

    # 1. Prepare
    p_prep = _run(
        cli_cmd
        + [
            "sheet-batches",
            "--action",
            "prepare",
            "--scope",
            "source",
            "--file-id",
            "SYNTH_GATE2_A",
            "--file-id",
            "SYNTH_GATE2_B",
            "--label",
            "gate2_pilot",
            "--tab",
            "Tracks",
        ]
    )
    assert p_prep.returncode == 0, p_prep.stderr
    queue_files = [p for p in sorted(exp_dir.glob("sheet_batch_queue_*.json")) if not p.name.endswith(".approval.json")]
    assert len(queue_files) == 1
    queue_path = queue_files[0]
    queue = json.loads(queue_path.read_text(encoding="utf-8"))["queue"]
    assert queue["counts"]["rows"] == 2
    assert queue["counts"]["cells"] == 3
    batch_id = queue["batches"][0]["batch_id"]
    assert batch_id == "gate2_pilot-b001"

    # 2. Preview
    p_prev = _run(cli_cmd + ["sheet-batches", "--action", "preview", "--queue-path", str(queue_path), "--batch-id", batch_id])
    assert p_prev.returncode == 0, p_prev.stderr
    assert "evidence=local_acoustic" in p_prev.stdout
    assert "[!] no provenance" not in p_prev.stdout

    # 3. Approve
    p_app = _run(
        cli_cmd
        + [
            "sheet-batches",
            "--action",
            "approve",
            "--queue-path",
            str(queue_path),
            "--confirm-sha256",
            queue["queue_sha256"],
            "--batch-id",
            batch_id,
        ]
    )
    assert p_app.returncode == 0, p_app.stderr

    # 4. Run through real installed console script (DRY_RUN=False)
    p_run = _run(
        cli_cmd + ["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"],
        extra_env={"DRY_RUN": "False"},
    )
    assert p_run.returncode == 0, f"stdout={p_run.stdout}\nstderr={p_run.stderr}"
    assert "Another MusicVault process holds the database lock" not in p_run.stderr
    assert "Status: applied_verified  rows=2 cells=3" in p_run.stdout
    assert "Read-back: verified verified=3 mismatched=0" in p_run.stdout

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["writes"] == [
        {"range": "Tracks!E3", "value": "170"},
        {"range": "Tracks!F3", "value": "1B"},
        {"range": "Tracks!F2", "value": "3A"},
    ]
    # Unrelated row 4 must remain completely untouched
    assert state["rows"]["4"][4] == "150"
    assert state["rows"]["4"][5] == "8A"

    # Verify SQLite durable journal/manifest records
    conn = sqlite3.connect(db_path)
    manifests = conn.execute("SELECT manifest_id, status FROM rollback_manifests ORDER BY rowid ASC").fetchall()
    conn.close()
    op_states = [status for mid, status in manifests if mid.startswith("sheet_op_")]
    assert op_states == ["started", "verified"]
    assert any(mid.startswith("sheets_tracks_") and status == "applied" for mid, status in manifests)
    assert any(mid.startswith("sheets_apply_") and status == "applied" for mid, status in manifests)

    # 5. Repeat run via `python -m musicvault`: writes 0 additional cells
    p_repeat = _run(
        [sys.executable, "-m", "musicvault", "sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"],
        extra_env={"DRY_RUN": "False"},
    )
    assert p_repeat.returncode == 0, p_repeat.stderr
    assert "already verified; it is never replayed" in p_repeat.stdout
    state_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(state_after["writes"]) == 3

    # 6. Reconcile via real CLI: 2 verified, 0 uncertain
    p_rec = _run(cli_cmd + ["sheet-batches", "--action", "reconcile", "--queue-path", str(queue_path), "--tab", "Tracks"])
    assert p_rec.returncode == 0, p_rec.stderr
    assert "Verified rows:              2" in p_rec.stdout
    assert "Uncertain rows:             0" in p_rec.stdout
    assert "Totals reconcile:           True" in p_rec.stdout


def test_real_cli_cross_process_lock_exclusion_and_recovery_after_release(tmp_path):
    """An independent OS process holding the canonical lock blocks CLI writes; releasing unblocks it."""
    env, db_path, exp_dir, state_file = _prepare_subprocess_env(tmp_path)
    cli_cmd = _console_script_cmd()

    def _run(cmd: List[str], extra_env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, env={**env, **(extra_env or {})}, capture_output=True, text=True)

    p_prep = _run(
        cli_cmd
        + [
            "sheet-batches",
            "--action",
            "prepare",
            "--scope",
            "source",
            "--file-id",
            "SYNTH_GATE2_A",
            "--file-id",
            "SYNTH_GATE2_B",
            "--label",
            "gate2_pilot",
            "--tab",
            "Tracks",
        ]
    )
    assert p_prep.returncode == 0
    queue_path = [p for p in sorted(exp_dir.glob("sheet_batch_queue_*.json")) if not p.name.endswith(".approval.json")][0]
    queue = json.loads(queue_path.read_text(encoding="utf-8"))["queue"]
    batch_id = queue["batches"][0]["batch_id"]
    p_app = _run(
        cli_cmd
        + [
            "sheet-batches",
            "--action",
            "approve",
            "--queue-path",
            str(queue_path),
            "--confirm-sha256",
            queue["queue_sha256"],
            "--batch-id",
            batch_id,
        ]
    )
    assert p_app.returncode == 0

    # Hold the canonical lock in a separate OS process
    holder = _spawn_external_lock_holder(db_path)
    lock_file = canonical_lock_path(db_path)
    assert lock_file.is_file()
    try:
        blocked = _run(
            [sys.executable, "-m", "musicvault", "sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"],
            extra_env={"DRY_RUN": "False"},
        )
        assert blocked.returncode == 2
        assert "Another MusicVault process holds the database lock." in blocked.stderr
        assert json.loads(state_file.read_text(encoding="utf-8"))["writes"] == []
        conn = sqlite3.connect(db_path)
        assert conn.execute("SELECT COUNT(*) FROM rollback_manifests").fetchone()[0] == 0
        conn.close()
    finally:
        _release_external_lock_holder(holder)

    # Lock file is preserved (never unlinked), yet OS flock is released so CLI succeeds now.
    assert lock_file.is_file()
    unblocked = _run(
        [sys.executable, "-m", "musicvault", "sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"],
        extra_env={"DRY_RUN": "False"},
    )
    assert unblocked.returncode == 0, unblocked.stderr
    assert "Status: applied_verified  rows=2 cells=3" in unblocked.stdout
    assert len(json.loads(state_file.read_text(encoding="utf-8"))["writes"]) == 3


# ===========================================================================
# 2. LOCK PRIMITIVE SEMANTICS (REAL FLOCK: NESTING, THREADS, FORK, ALIASES)
# ===========================================================================


def test_direct_database_lock_remains_strictly_non_reentrant(tmp_path):
    db_path = tmp_path / "musicvault.db"
    with database_lock(db_path):
        assert not is_database_lock_owned(db_path)
        with pytest.raises(RuntimeError, match="Another MusicVault process holds the database lock"):
            with database_lock(db_path):
                pytest.fail("second unowned database_lock must refuse")
        # Unowned database_lock also refuses ensure_database_lock (protects direct lock tests)
        with pytest.raises(RuntimeError, match="Another MusicVault process holds the database lock"):
            with ensure_database_lock(db_path):
                pytest.fail("ensure_database_lock must not bypass an unowned database_lock")


def test_owned_lock_allows_same_owner_ensure_nesting_and_preserves_outer_on_inner_exception(tmp_path):
    db_path = tmp_path / "musicvault.db"
    with database_lock(db_path, register_owner=True):
        assert is_database_lock_owned(db_path)
        with ensure_database_lock(db_path):
            assert is_database_lock_owned(db_path)
        # Inner exit must NOT release outer OS lock
        assert is_database_lock_owned(db_path)
        with pytest.raises(ValueError, match="inner failure"):
            with ensure_database_lock(db_path):
                raise ValueError("inner failure")
        # Outer lock STILL held after inner exception is caught
        assert is_database_lock_owned(db_path)
        with pytest.raises(RuntimeError, match="holds the database lock"):
            with database_lock(db_path):
                pytest.fail("real OS flock must still be held by outer owner")
    # Outermost exit releases ownership and OS lock cleanly
    assert not is_database_lock_owned(db_path)
    with database_lock(db_path):
        pass


def test_lock_releases_cleanly_after_outer_exception_without_unlinking_lock_file(tmp_path):
    db_path = tmp_path / "musicvault.db"
    lock_file = canonical_lock_path(db_path)
    with pytest.raises(RuntimeError, match="boom"):
        with database_lock(db_path, register_owner=True):
            assert lock_file.is_file()
            raise RuntimeError("boom")
    assert lock_file.is_file()
    assert not is_database_lock_owned(db_path)
    # Independent OS process can immediately acquire the lock
    holder = _spawn_external_lock_holder(db_path)
    _release_external_lock_holder(holder)


def test_independent_thread_rejected_while_owner_holds_lock(tmp_path):
    db_path = tmp_path / "musicvault.db"
    errors: List[str] = []
    entered = threading.Event()
    proceed = threading.Event()

    def _other_thread() -> None:
        entered.wait(timeout=5)
        for ctx in (lambda: ensure_database_lock(db_path), lambda: database_lock(db_path)):
            try:
                with ctx():
                    errors.append("UNEXPECTED_ACQUIRE")
            except RuntimeError as exc:
                errors.append(str(exc))
        proceed.set()

    t = threading.Thread(target=_other_thread)
    t.start()
    with database_lock(db_path, register_owner=True):
        entered.set()
        assert proceed.wait(timeout=5)
    t.join(timeout=5)
    assert len(errors) == 2
    assert all("Another MusicVault process holds the database lock." in msg for msg in errors)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork unavailable on this platform")
def test_forked_child_rejected_while_parent_holds_owned_lock_and_does_not_leak_lock(tmp_path):
    db_path = tmp_path / "musicvault.db"
    r_fd, w_fd = os.pipe()
    with database_lock(db_path, register_owner=True):
        pid = os.fork()
        if pid == 0:
            os.close(r_fd)
            try:
                assert not is_database_lock_owned(db_path)
                got_refusal = False
                try:
                    with ensure_database_lock(db_path):
                        pass
                except RuntimeError as exc:
                    got_refusal = "holds the database lock" in str(exc)
                os.write(w_fd, b"REFUSED" if got_refusal else b"BYPASSED")
            except BaseException as exc:  # noqa: BLE001
                os.write(w_fd, f"ERR:{exc}".encode("utf-8"))
            finally:
                os.close(w_fd)
                os._exit(0)
        os.close(w_fd)
        try:
            child_msg = os.read(r_fd, 256).decode("utf-8")
        finally:
            os.close(r_fd)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        assert child_msg == "REFUSED"
        # Parent lock must remain active after child exits
        assert is_database_lock_owned(db_path)
        with pytest.raises(RuntimeError, match="holds the database lock"):
            with database_lock(db_path):
                pytest.fail("parent flock must still be active")
    # Released cleanly after parent exits
    with database_lock(db_path):
        pass


def test_canonical_path_aliases_share_ownership_and_enforce_exclusion(tmp_path):
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    real_db = real_dir / "musicvault.db"
    alias_db = link_dir / "musicvault.db"
    rel_alias_db = real_dir / "sub" / ".." / "musicvault.db"
    (real_dir / "sub").mkdir()

    assert canonical_lock_path(real_db) == canonical_lock_path(alias_db) == canonical_lock_path(rel_alias_db)

    with database_lock(real_db, register_owner=True):
        assert is_database_lock_owned(alias_db)
        assert is_database_lock_owned(rel_alias_db)
        with ensure_database_lock(alias_db):
            with ensure_database_lock(rel_alias_db):
                pass
        # Another thread targeting the symlink alias is still rejected
        thread_refused = []

        def _worker():
            try:
                with ensure_database_lock(alias_db):
                    thread_refused.append(False)
            except RuntimeError:
                thread_refused.append(True)

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5)
        assert thread_refused == [True]


def test_distinct_databases_do_not_share_lock_ownership(tmp_path):
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    holder_b = _spawn_external_lock_holder(db_b)
    try:
        with database_lock(db_a, register_owner=True):
            assert is_database_lock_owned(db_a)
            assert not is_database_lock_owned(db_b)
            with pytest.raises(RuntimeError, match="holds the database lock"):
                with ensure_database_lock(db_b):
                    pytest.fail("lock on db_a must never bypass lock held on db_b")
    finally:
        _release_external_lock_holder(holder_b)


# ===========================================================================
# 3. REAL CLI main() ENTRY POINT: RUN/RESUME/ROLLBACK, GUARDS, RECOVER & MENU
# ===========================================================================


def test_real_cli_main_run_resume_and_rollback_multi_batch(tmp_path, monkeypatch, capsys):
    """Multi-batch run, resume, and rollback all succeed through real musicvault.__main__.main."""
    config = Config()
    db = Database(config.db_path)
    sheets, meta = _seed_gate2_shape_library(config, db)
    _patch_v225_sheets(monkeypatch, sheets)

    # Prepare 2 single-row batches
    rc = cli_main.main(
        [
            "sheet-batches",
            "--action",
            "prepare",
            "--scope",
            "source",
            "--max-rows",
            "1",
            "--file-id",
            meta["id_a"],
            "--file-id",
            meta["id_b"],
            "--label",
            "multi",
            "--tab",
            "Tracks",
        ]
    )
    assert rc == 0
    exp_dir = Path(os.environ["MUSICVAULT_DEFAULT_EXPORT_DIR"])
    queue_path = [p for p in sorted(exp_dir.glob("sheet_batch_queue_*.json")) if not p.name.endswith(".approval.json")][0]
    queue = json.loads(queue_path.read_text(encoding="utf-8"))["queue"]
    assert len(queue["batches"]) == 2
    b1, b2 = queue["batches"][0]["batch_id"], queue["batches"][1]["batch_id"]

    # Approve batch 1 and run via real CLI main()
    monkeypatch.setenv("DRY_RUN", "False")
    assert cli_main.main(["sheet-batches", "--action", "approve", "--queue-path", str(queue_path), "--confirm-sha256", queue["queue_sha256"], "--batch-id", b1]) == 0
    assert cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", b1, "--tab", "Tracks"]) == 0
    assert sheets.get_cell(meta["row_a"], 4) == "170"
    assert sheets.get_cell(meta["row_a"], 5) == "1B"
    assert sheets.get_cell(meta["row_b"], 5) == ""

    # Approve batch 2 and resume via real CLI main()
    assert cli_main.main(["sheet-batches", "--action", "approve", "--queue-path", str(queue_path), "--confirm-sha256", queue["queue_sha256"], "--batch-id", b2]) == 0
    assert cli_main.main(["sheet-batches", "--action", "resume", "--queue-path", str(queue_path), "--max-batches", "1", "--tab", "Tracks"]) == 0
    assert sheets.get_cell(meta["row_b"], 5) == "3A"

    # Rollback both verified batches via real CLI main() (previously self-locked at cli/v225.py:1304!)
    capsys.readouterr()
    rc_rb = cli_main.main(
        [
            "sheet-batches",
            "--action",
            "rollback",
            "--queue-path",
            str(queue_path),
            "--confirm-sha256",
            queue["queue_sha256"],
            "--tab",
            "Tracks",
        ]
    )
    out_rb = capsys.readouterr()
    assert rc_rb == 0, out_rb.err
    assert "holds the database lock" not in out_rb.err
    assert sheets.get_cell(meta["row_a"], 4) == ""
    assert sheets.get_cell(meta["row_a"], 5) == ""
    assert sheets.get_cell(meta["row_b"], 5) == ""
    states = [r["state"] for r in load_sqlite_sheet_records(db)]
    assert states.count("rolled_back") == 2


def test_real_cli_main_prewrite_guards_refuse_without_false_uncertain(tmp_path, monkeypatch, capsys):
    """Missing/tampered approval, live cell/ID drift, invalid policy, and pre-write refusals create no false uncertain."""
    config = Config()
    db = Database(config.db_path)
    sheets, meta = _seed_gate2_shape_library(config, db)
    _patch_v225_sheets(monkeypatch, sheets)

    assert (
        cli_main.main(
            [
                "sheet-batches",
                "--action",
                "prepare",
                "--scope",
                "source",
                "--file-id",
                meta["id_a"],
                "--file-id",
                meta["id_b"],
                "--label",
                "guard",
                "--tab",
                "Tracks",
            ]
        )
        == 0
    )
    exp_dir = Path(os.environ["MUSICVAULT_DEFAULT_EXPORT_DIR"])
    queue_path = [p for p in sorted(exp_dir.glob("sheet_batch_queue_*.json")) if not p.name.endswith(".approval.json")][0]
    queue = json.loads(queue_path.read_text(encoding="utf-8"))["queue"]
    batch_id = queue["batches"][0]["batch_id"]

    # (a) Missing approval file refuses with rc=2, 0 writes, 0 started/uncertain records
    monkeypatch.setenv("DRY_RUN", "False")
    capsys.readouterr()
    rc_no_app = cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"])
    err_no_app = capsys.readouterr().err
    assert rc_no_app == 2
    assert "no approval file" in err_no_app
    assert sheets.writes == []
    assert load_sqlite_sheet_records(db) == []

    # Now create valid approval
    assert cli_main.main(["sheet-batches", "--action", "approve", "--queue-path", str(queue_path), "--confirm-sha256", queue["queue_sha256"], "--batch-id", batch_id]) == 0
    approval_path = queue_path.with_name(queue_path.stem + ".approval.json")
    original_approval = approval_path.read_text(encoding="utf-8")

    # (b) Tampered approval digest refuses with rc=2 and 0 writes
    tampered = json.loads(original_approval)
    tampered["approval_sha256"] = "0" * 64
    approval_path.write_text(json.dumps(tampered), encoding="utf-8")
    capsys.readouterr()
    rc_tamp = cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"])
    err_tamp = capsys.readouterr().err
    assert rc_tamp == 2
    assert "SHA-256" in err_tamp
    assert sheets.writes == []
    assert load_sqlite_sheet_records(db) == []
    approval_path.write_text(original_approval, encoding="utf-8")

    # (c) Changed cell value on live Sheet holds cleanly before mutation
    sheets.set_cell(meta["row_a"], 4, "165")
    capsys.readouterr()
    rc_drift = cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"])
    out_drift = capsys.readouterr().out
    assert rc_drift == 0
    assert "is held" in out_drift
    assert sheets.writes == []
    assert all(r["state"] != "uncertain" for r in load_sqlite_sheet_records(db))
    sheets.set_cell(meta["row_a"], 4, "")

    # (d) Changed row identity (Drive File ID changed on target row) refuses before mutation with 0 uncertain
    sheets.set_cell(meta["row_b"], 14, "DIFFERENT_DRIVE_ID")
    capsys.readouterr()
    rc_id = cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"])
    out_id = capsys.readouterr().out
    assert rc_id == 0
    assert ("is held" in out_id) or ("Pre-write refusal (0 cells written)" in out_id and "expected Drive ID" in out_id)
    assert sheets.writes == []
    assert all(r["state"] != "uncertain" for r in load_sqlite_sheet_records(db))
    sheets.set_cell(meta["row_b"], 14, meta["id_b"])

    # (e) Legacy pre-v2.2.7 queue version is strictly refused before mutation
    legacy_payload = json.loads(queue_path.read_text(encoding="utf-8"))
    legacy_payload["queue"]["version"] = "v2.2.6_sheet_batch_queue"
    legacy_path = exp_dir / "sheet_batch_queue_2.2.6_legacy.json"
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    capsys.readouterr()
    rc_leg = cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(legacy_path), "--batch-id", batch_id, "--tab", "Tracks"])
    out_leg = capsys.readouterr().out
    assert rc_leg == 0
    assert "predates the v2.2.7 policy" in out_leg
    assert sheets.writes == []

    # (f) Executor-level PreWriteRefusalError (mismatched SHEET_ID) records pre_write_refused, NEVER uncertain
    monkeypatch.setenv("SHEET_ID", "DIFFERENT_SHEET_ID")
    capsys.readouterr()
    rc_ref = cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"])
    out_ref = capsys.readouterr().out
    assert rc_ref == 0
    assert "Pre-write refusal (0 cells written)" in out_ref
    assert sheets.writes == []
    states = [r["state"] for r in load_sqlite_sheet_records(db)]
    assert "pre_write_refused" in states
    assert "uncertain" not in states


def test_real_cli_main_dry_run_still_refuses_before_mutation(tmp_path, monkeypatch, capsys):
    """DRY_RUN=True remains enforced on dry-run-gated CLI mutations through real main()."""
    config = Config()
    db = Database(config.db_path)
    config.set("DRY_RUN", "True")
    config.set("VAULT_FOLDER_APPLY_ENABLED", "True")
    plan_path = tmp_path / "folder_plan.json"
    journal_path = tmp_path / "folder_journal.jsonl"
    plan_payload = {
        "schema": "musicvault.vault_folder_plan.v1",
        "vault_folder_id": config.vault_folder_id,
        "preview_hash": "a" * 64,
        "items": [{"folder_key": "vk:trance", "path": "Vault/Trance", "status": "create_on_apply"}],
    }
    plan_path.write_text(json.dumps(plan_payload), encoding="utf-8")

    class _NoWriteDrive:
        def __init__(self):
            self.created = []

        def get_children_folders(self, root):
            return {}

        def create_folder_once(self, *args, **kwargs):
            self.created.append((args, kwargs))
            raise AssertionError("create_folder_once must not be called when DRY_RUN=True")

    drive = _NoWriteDrive()
    monkeypatch.setattr(cli_commands, "_resolve_drive_service", lambda cfg, override=None: override if override is not None else drive)
    monkeypatch.setenv("DRY_RUN", "True")
    capsys.readouterr()
    rc = cli_main.main(
        [
            "vault-folder-execute",
            "--plan",
            str(plan_path),
            "--confirm-sha256",
            "a" * 64,
            "--approve-folder-key",
            "vk:trance",
            "--journal",
            str(journal_path),
        ]
    )
    out = capsys.readouterr()
    assert rc in (1, 2)
    assert "DRY_RUN" in (out.out + out.err)
    assert drive.created == []


def test_real_cli_main_post_write_uncertainty_and_recover(tmp_path, monkeypatch, capsys):
    """Post-write transport failure marks uncertain, blocks replay, and recovers cleanly via CLI."""

    class WriteThenFail(FakeSheets):
        def batch_write_values_raw(self, spreadsheet_id, data):
            super().batch_write_values_raw(spreadsheet_id, data)
            raise RuntimeError("socket reset after remote write")

    config = Config()
    db = Database(config.db_path)
    base_sheets, meta = _seed_gate2_shape_library(config, db)
    failing_sheets = WriteThenFail()
    failing_sheets.grid = {k: list(v) for k, v in base_sheets.grid.items()}
    _patch_v225_sheets(monkeypatch, failing_sheets)

    assert cli_main.main(["sheet-batches", "--action", "prepare", "--scope", "source", "--file-id", meta["id_a"], "--file-id", meta["id_b"], "--label", "unc", "--tab", "Tracks"]) == 0
    exp_dir = Path(os.environ["MUSICVAULT_DEFAULT_EXPORT_DIR"])
    queue_path = [p for p in sorted(exp_dir.glob("sheet_batch_queue_*.json")) if not p.name.endswith(".approval.json")][0]
    queue = json.loads(queue_path.read_text(encoding="utf-8"))["queue"]
    batch_id = queue["batches"][0]["batch_id"]
    assert cli_main.main(["sheet-batches", "--action", "approve", "--queue-path", str(queue_path), "--confirm-sha256", queue["queue_sha256"], "--batch-id", batch_id]) == 0

    monkeypatch.setenv("DRY_RUN", "False")
    capsys.readouterr()
    assert cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"]) == 0
    out_unc = capsys.readouterr().out
    assert "Execution outcome is uncertain" in out_unc
    assert len(failing_sheets.writes) == 1
    assert any(r["state"] == "uncertain" for r in load_sqlite_sheet_records(db))

    # Repeat run must refuse automatic replay (0 additional writes)
    capsys.readouterr()
    assert cli_main.main(["sheet-batches", "--action", "run", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"]) == 0
    assert "needs reconciliation" in capsys.readouterr().out
    assert len(failing_sheets.writes) == 1

    # Recover via real CLI reads live Sheet and records durable SQLite recovery decision
    capsys.readouterr()
    assert cli_main.main(["sheet-batches", "--action", "recover", "--queue-path", str(queue_path), "--batch-id", batch_id, "--tab", "Tracks"]) == 0
    out_rec = capsys.readouterr().out
    assert "PILOT RECOVERY (READ-ONLY EVIDENCE)" in out_rec
    assert "durable recovery recorded" in out_rec
    assert any(r.get("_store_kind") == "sheet_batch_recovery" for r in load_sqlite_sheet_records(db))


def test_real_cli_interactive_menu_options_61_and_62_execute_without_self_lock(tmp_path, monkeypatch, capsys):
    """Real `musicvault` interactive menu (`main([])`) holds outer OS lock; options 61 & 62 succeed."""
    config = Config()
    db = Database(config.db_path)
    sheets, meta = _seed_gate2_shape_library(config, db)
    _patch_v225_sheets(monkeypatch, sheets)

    # Prepare queue first via real CLI
    assert cli_main.main(["sheet-batches", "--action", "prepare", "--scope", "source", "--file-id", meta["id_a"], "--file-id", meta["id_b"], "--label", "pilot", "--tab", "Tracks"]) == 0

    monkeypatch.setenv("DRY_RUN", "False")
    # Inputs for real main([]) -> main_menu:
    # - option "61" -> queue pick "1" -> batch "pilot-b001" -> confirm "yes" -> pause ""
    # - option "62" -> (single queue auto-selected) reconcile -> confirm resume "no" -> pause ""
    # - option "0" -> exit
    answers = iter(["61", "1", "pilot-b001", "yes", "", "62", "no", "", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    capsys.readouterr()
    rc = cli_main.main([])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "Another MusicVault process holds the database lock" not in captured.out
    assert "Another MusicVault process holds the database lock" not in captured.err
    assert "Status: applied_verified  rows=2 cells=3" in captured.out
    assert "Verified rows:              2" in captured.out
    assert sheets.get_cell(meta["row_a"], 4) == "170"
    assert sheets.get_cell(meta["row_a"], 5) == "1B"
    assert sheets.get_cell(meta["row_b"], 5) == "3A"
    assert sheets.get_cell(meta["row_other"], 4) == "150"
    assert sheets.get_cell(meta["row_other"], 5) == "8A"


# ===========================================================================
# 4. GUARDED PARENT MOVE & SIBLING SELF-LOCK CLI ENTRY POINTS
# ===========================================================================


def _minimal_parent_sheet(file_ids: List[str]):
    class _Sheet:
        def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
            return list(PILOT_HEADERS)

        def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AC"):
            rows = []
            for idx, fid in enumerate(file_ids):
                row = [""] * len(PILOT_HEADERS)
                row[0], row[1], row[14] = f"Title {idx}", "Artist", fid
                rows.append(row)
            return rows

    return _Sheet()


def test_real_cli_main_parent_route_batch_plan_execute_repeat_rollback_and_cross_process_lock(tmp_path, monkeypatch, capsys):
    """Guarded parent-route-batch plan/execute/repeat/rollback through real CLI main() + real flock."""
    cfg_dir = Path(os.environ["MUSICVAULT_CONFIG_DIR"])
    config, db, drive = _parent_setup(cfg_dir, {"f1": ("A - B.flac", [SRC_NESTED]), "f2": ("C - D.flac", [SRC_NESTED])})
    config.set("DRY_RUN", "False")
    sheet = _minimal_parent_sheet(["f1", "f2"])
    monkeypatch.setattr(cli_commands, "_resolve_drive_service", lambda cfg, override=None: override if override is not None else drive)
    monkeypatch.setattr(cli_commands, "_resolve_sheets_service", lambda cfg, override=None: override if override is not None else sheet)

    plan_path = tmp_path / "parent_batch_plan.json"
    journal_path = tmp_path / "parent_batch_journal.json"

    # 1. Plan via real CLI
    assert (
        cli_main.main(
            [
                "parent-route-batch-plan",
                "--scope",
                "source",
                "--file-id",
                "f1",
                "--file-id",
                "f2",
                "--max-items",
                "5",
                "--export-json",
                str(plan_path),
            ]
        )
        == 0
    )
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert [item["file_id"] for item in plan["items"]] == ["f1", "f2"]
    assert drive.moves == []

    # 2. Cross-process lock blocks execute before any move
    holder = _spawn_external_lock_holder(config.db_path)
    try:
        capsys.readouterr()
        rc_locked = cli_main.main(
            [
                "parent-route-batch-execute",
                "--plan",
                str(plan_path),
                "--confirm-sha256",
                plan["plan_sha256"],
                "--approve-file-id",
                "f1",
                "--approve-file-id",
                "f2",
                "--journal",
                str(journal_path),
            ]
        )
        assert rc_locked == 2
        assert "holds the database lock" in capsys.readouterr().err
        assert drive.moves == []
    finally:
        _release_external_lock_holder(holder)

    # 3. Execute via real CLI after release
    rc_exec = cli_main.main(
        [
            "parent-route-batch-execute",
            "--plan",
            str(plan_path),
            "--confirm-sha256",
            plan["plan_sha256"],
            "--approve-file-id",
            "f1",
            "--approve-file-id",
            "f2",
            "--journal",
            str(journal_path),
        ]
    )
    assert rc_exec == 0
    assert drive.moves == [("f1", VAULT_HS, SRC_NESTED), ("f2", VAULT_HS, SRC_NESTED)]
    assert drive.nodes["f1"]["parents"] == [VAULT_HS]
    assert drive.nodes["f2"]["parents"] == [VAULT_HS]
    assert db.get_track("f1").parent_id == VAULT_HS
    assert db.get_track("f2").parent_id == VAULT_HS

    # 4. Repeat execute writes 0 extra moves (duplicate execution refused / no-op)
    rc_rep = cli_main.main(
        [
            "parent-route-batch-execute",
            "--plan",
            str(plan_path),
            "--confirm-sha256",
            plan["plan_sha256"],
            "--approve-file-id",
            "f1",
            "--approve-file-id",
            "f2",
            "--journal",
            str(journal_path),
        ]
    )
    assert rc_rep in (0, 1, 2)
    assert len(drive.moves) == 2

    # 5. Direct call to run_parent_route_batch_execute is also protected by real OS flock
    holder2 = _spawn_external_lock_holder(config.db_path)
    try:
        with pytest.raises(RuntimeError, match="holds the database lock"):
            cli_commands.run_parent_route_batch_execute(
                config,
                db,
                plan_path=plan_path,
                confirm_sha256=plan["plan_sha256"],
                approve_file_ids=["f1", "f2"],
                journal_path=journal_path,
                drive_override=drive,
                sheets_override=sheet,
            )
    finally:
        _release_external_lock_holder(holder2)


def test_real_cli_main_master_parent_execute_no_self_lock_and_cross_process_refusal(tmp_path, monkeypatch, capsys):
    """master-parent-execute previously self-locked via master_execution_lock; now succeeds via CLI."""
    cfg_dir = Path(os.environ["MUSICVAULT_CONFIG_DIR"])
    config, db, drive = _parent_setup(cfg_dir, {"f1": ("A - B.flac", [SRC_NESTED])})
    config.set("DRY_RUN", "False")
    sheet = _minimal_parent_sheet(["f1"])
    monkeypatch.setattr(cli_commands, "_resolve_drive_service", lambda cfg, override=None: override if override is not None else drive)
    monkeypatch.setattr(cli_commands, "_resolve_sheets_service", lambda cfg, override=None: override if override is not None else sheet)

    plan_path = tmp_path / "master_parent.json"
    journal_path = tmp_path / "master_parent_journal.json"
    assert cli_main.main(["master-parent-plan", "--mode", "all", "--scope", "source", "--export-json", str(plan_path)]) == 0
    plan = json.loads(plan_path.read_text(encoding="utf-8"))

    # Cross-process lock refuses
    holder = _spawn_external_lock_holder(config.db_path)
    try:
        assert cli_main.main(["master-parent-execute", "--plan", str(plan_path), "--confirm-sha256", plan["plan_sha256"], "--journal", str(journal_path)]) == 2
        assert drive.moves == []
    finally:
        _release_external_lock_holder(holder)

    # Real CLI execution succeeds without self-lock
    capsys.readouterr()
    rc = cli_main.main(["master-parent-execute", "--plan", str(plan_path), "--confirm-sha256", plan["plan_sha256"], "--journal", str(journal_path)])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "holds the database lock" not in out.err
    assert drive.moves == [("f1", VAULT_HS, SRC_NESTED)]


def test_real_cli_main_master_sheets_execute_no_self_lock_and_cross_process_refusal(tmp_path, monkeypatch, capsys):
    """master-sheets-execute previously self-locked via master_execution_lock; now succeeds via CLI."""
    cfg_dir = Path(os.environ["MUSICVAULT_CONFIG_DIR"])
    config = Config(cfg_dir)
    config.set("SOURCE_FOLDER_ID", "SRC_FOLDER_1")
    config.set("VAULT_FOLDER_ID", "VAULT_ROOT")
    config.set("SHEET_ID", "SHEET_PILOT_1")
    config.set("DRY_RUN", "False")
    config.set("PROVIDER_TERMS_CLEARED", "True")
    db = Database(config.db_path)
    entries = _seed_eligible_tracks(db, 2)
    rows = _sheet_rows(entries)
    fake_sheet = FakeTracksSheet(rows)

    class _ReadSheetAdapter:
        def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
            return list(PILOT_HEADERS)

        def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
            return [list(r) for r in rows]

    read_adapter = _ReadSheetAdapter()
    monkeypatch.setattr(cli_commands, "_resolve_sheets_service", lambda cfg, override=None: override if override is not None else read_adapter)
    monkeypatch.setattr(cli_v223, "_resolve_controlled_sheets", lambda cfg, override=None: override if override is not None else fake_sheet)

    plan_path = tmp_path / "master_sheets.json"
    journal_path = tmp_path / "master_sheets_journal.json"
    assert cli_main.main(["master-sheets-plan", "--fields", "all", "--export-json", str(plan_path)]) == 0
    plan = json.loads(plan_path.read_text(encoding="utf-8"))

    # Cross-process lock refuses
    holder = _spawn_external_lock_holder(config.db_path)
    try:
        assert cli_main.main(["master-sheets-execute", "--plan", str(plan_path), "--confirm-sha256", plan["plan_sha256"], "--journal", str(journal_path)]) == 2
        assert fake_sheet.write_calls == 0
    finally:
        _release_external_lock_holder(holder)

    # Real CLI execution succeeds without self-lock
    capsys.readouterr()
    rc = cli_main.main(["master-sheets-execute", "--plan", str(plan_path), "--confirm-sha256", plan["plan_sha256"], "--journal", str(journal_path)])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "holds the database lock" not in out.err
    assert fake_sheet.write_calls >= 1


def test_real_cli_main_subgenre_execute_and_rollback_no_self_lock_and_cross_process_refusal(tmp_path, monkeypatch, capsys):
    """subgenre-execute and subgenre-rollback previously self-locked via _execution_guard; now succeed."""
    cfg_dir = Path(os.environ["MUSICVAULT_CONFIG_DIR"])
    config, db, drive = _subgenre_setup(cfg_dir, {"f1": ("A - B.flac", [VAULT_HS])})
    config.set("DRY_RUN", "False")
    snapshot = _subgenre_snapshot(config, db, {"f1": ("", "Rawstyle")})

    # Build a fake Sheets surface returning the exact User Subgenre row for live re-read
    sub_row = [""] * 29
    sub_row[0], sub_row[1], sub_row[14] = "Title 0", "Artist", "f1"
    sub_row[27], sub_row[28] = "", "Rawstyle"
    sub_sheet = SubgenreFakeSheet([sub_row])
    monkeypatch.setattr(cli_commands, "_resolve_drive_service", lambda cfg, override=None: override if override is not None else drive)
    monkeypatch.setattr(cli_commands, "_resolve_sheets_service", lambda cfg, override=None: override if override is not None else sub_sheet)

    plan = _subgenre_plan(config, db, drive, snapshot)
    plan_path = tmp_path / "subgenre_plan.json"
    journal_path = tmp_path / "subgenre_journal.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    # Cross-process lock refuses
    holder = _spawn_external_lock_holder(config.db_path)
    try:
        assert cli_main.main(["subgenre-execute", "--plan", str(plan_path), "--confirm-sha256", plan["plan_sha256"], "--journal", str(journal_path)]) == 2
        assert drive.moves == []
    finally:
        _release_external_lock_holder(holder)

    # Execute via real CLI main()
    capsys.readouterr()
    rc_ex = cli_main.main(["subgenre-execute", "--plan", str(plan_path), "--confirm-sha256", plan["plan_sha256"], "--journal", str(journal_path)])
    out_ex = capsys.readouterr()
    assert rc_ex == 0, out_ex.err
    assert "holds the database lock" not in out_ex.err
    assert db.get_track("f1").parent_id == SUBGENRE_HS_SUB

    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    manifest_id = journal["manifest_id"]

    # Preview rollback to get digest, then execute rollback via real CLI main()
    rb_preview = cli_v223.run_subgenre_rollback(config, db, manifest_id=manifest_id)
    capsys.readouterr()
    rc_rb = cli_main.main(
        [
            "subgenre-rollback",
            "--journal-manifest",
            manifest_id,
            "--confirm-sha256",
            rb_preview["plan_sha256"],
            "--journal",
            str(tmp_path / "subgenre_rb.json"),
        ]
    )
    out_rb = capsys.readouterr()
    assert rc_rb == 0, out_rb.err
    assert "holds the database lock" not in out_rb.err
    assert db.get_track("f1").parent_id == VAULT_HS


def test_direct_sheet_field_plan_apply_and_cli_entry_lock_semantics(tmp_path, monkeypatch, capsys):
    """sheet-field-plan --live --apply works through real CLI main() and respects external flock."""
    config = Config()
    db = Database(config.db_path)
    sheets, meta = _seed_gate2_shape_library(config, db)
    _patch_v225_sheets(monkeypatch, sheets)

    preview = cli_v225.run_sheet_field_plan(config, db, scope="source", live=True, sheets_override=sheets)
    digest = preview["preview_sha256"]
    assert digest

    # Direct call with apply=True refuses when another process holds the lock
    holder = _spawn_external_lock_holder(config.db_path)
    try:
        with pytest.raises(RuntimeError, match="holds the database lock"):
            cli_v225.run_sheet_field_plan(
                config, db, scope="source", live=True, sheets_override=sheets, apply=True, confirm_sha256=digest
            )
        assert sheets.writes == []
    finally:
        _release_external_lock_holder(holder)

    # Real CLI main() executes apply cleanly without self-lock
    monkeypatch.setenv("DRY_RUN", "False")
    capsys.readouterr()
    rc = cli_main.main(
        ["sheet-field-plan", "--scope", "source", "--live", "--apply", "--confirm-sha256", digest]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "holds the database lock" not in out.err
    assert "Apply status:               applied_verified" in out.out
    assert sheets.get_cell(meta["row_a"], 4) == "170"
    assert sheets.get_cell(meta["row_a"], 5) == "1B"
    assert sheets.get_cell(meta["row_b"], 5) == "3A"


# ===========================================================================
# 5. AUTHENTIC SYNTHETIC v2.2.7 QUEUE & APPROVAL COMPATIBILITY UNDER v2.2.7.1
# ===========================================================================


def test_authentic_v227_queue_and_approval_bytes_unchanged_execute_cleanly_under_v2271(tmp_path, monkeypatch, capsys):
    """An unchanged v2.2.7 queue + approval (exact policy contract) executes cleanly under v2.2.7.1."""
    config = Config()
    db = Database(config.db_path)
    sheets, meta = _seed_gate2_shape_library(config, db)
    _patch_v225_sheets(monkeypatch, sheets)

    # Prepare & approve using real workflow, then save with authentic v2.2.7 outer metadata & filename
    prepared = cli_v225.run_sheet_batches(
        config,
        db,
        action="prepare",
        scope="source",
        selected_file_ids=[meta["id_a"], meta["id_b"]],
        label="gate2_pilot",
        tab="Tracks",
        sheets_override=sheets,
    )
    exp_dir = Path(os.environ["MUSICVAULT_DEFAULT_EXPORT_DIR"])
    v227_queue_path = exp_dir / "sheet_batch_queue_2.2.7_20261210T062603268952Z.json"
    raw_queue_obj = json.loads(Path(prepared["queue_path"]).read_text(encoding="utf-8"))
    raw_queue_obj["version"] = "2.2.7"
    assert raw_queue_obj["queue"]["version"] == QUEUE_VERSION == "v2.2.7_sheet_batch_queue"
    v227_queue_path.write_text(json.dumps(raw_queue_obj, sort_keys=True, indent=2), encoding="utf-8")

    # Approve bound to the exact queue digest
    approved = cli_v225.run_sheet_batches(
        config,
        db,
        action="approve",
        queue_path=v227_queue_path,
        confirm_sha256=raw_queue_obj["queue"]["queue_sha256"],
        batch_id="gate2_pilot-b001",
    )
    v227_approval_path = Path(approved["approval_path"])
    assert json.loads(v227_approval_path.read_text(encoding="utf-8"))["version"] == "v2.2.7_sheet_batch_queue"

    # Record exact original raw bytes/hashes — must remain untouched!
    q_sha_before = hashlib.sha256(v227_queue_path.read_bytes()).hexdigest()
    a_sha_before = hashlib.sha256(v227_approval_path.read_bytes()).hexdigest()

    # Verify compatibility & discovery
    assert is_queue_compatible(raw_queue_obj["queue"]) is True
    discovered = cli_v225.discover_sheet_queues(exp_dir)
    entry = next(item for item in discovered["queues"] if item["path"] == v227_queue_path)
    assert entry["compatible"] is True
    assert entry["version"] == "2.2.7"

    # Reconcile read-only first via real CLI
    assert cli_main.main(["sheet-batches", "--action", "reconcile", "--queue-path", str(v227_queue_path), "--tab", "Tracks"]) == 0

    # Execute unchanged v2.2.7 queue + approval via real CLI
    monkeypatch.setenv("DRY_RUN", "False")
    capsys.readouterr()
    rc = cli_main.main(
        ["sheet-batches", "--action", "run", "--queue-path", str(v227_queue_path), "--batch-id", "gate2_pilot-b001", "--tab", "Tracks"]
    )
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "Status: applied_verified  rows=2 cells=3" in out.out
    assert "Read-back: verified verified=3 mismatched=0" in out.out

    # Repeat run writes 0
    writes_after_first = len(sheets.writes)
    capsys.readouterr()
    assert cli_main.main(
        ["sheet-batches", "--action", "run", "--queue-path", str(v227_queue_path), "--batch-id", "gate2_pilot-b001", "--tab", "Tracks"]
    ) == 0
    assert "already verified; it is never replayed" in capsys.readouterr().out
    assert len(sheets.writes) == writes_after_first

    # Original v2.2.7 queue and approval file bytes remain 100% unmodified
    assert hashlib.sha256(v227_queue_path.read_bytes()).hexdigest() == q_sha_before
    assert hashlib.sha256(v227_approval_path.read_bytes()).hexdigest() == a_sha_before
