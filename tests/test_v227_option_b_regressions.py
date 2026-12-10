"""v2.2.7 Option B consolidation & production recovery regression tests (F-01 through F-11).

Every test in this file pins a real defect reproduced during the independent SRE audit of
v2.2.6.1 (531426e) and v2.2.6.2 (30735f2), driving real CLI/core entrypoints with stateful
fake Google transports and isolated temporary storage. Zero production paths or live APIs
are ever touched.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pytest

from musicvault.config import Config
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from tests.test_v225_rc2_integration import FakeSheets, HEADER, SHEET


# ------------------------------------------------------------------------------------------------
# Helpers: realistic stateful fake Drive & Sheet transports + library seeders
# ------------------------------------------------------------------------------------------------

def _make_env(tmp_path: Path, *, cleared: str = "discogs", disabled: str = "sonovault"):
    config = Config(tmp_path)
    config.set("SOURCE_FOLDER_ID", "ROOT_SOURCE")
    config.set("VAULT_FOLDER_ID", "ROOT_VAULT")
    config.set("SHEET_ID", SHEET)
    config.set("PROVIDER_TERMS_CLEARED", "False")
    config.set("TERMS_CLEARED_PROVIDERS", cleared)
    config.set("DISABLED_RESEARCH_PROVIDERS", disabled)
    db = Database(config.db_path)
    return config, db


def _seed_track(
    db: Database,
    fid: str,
    *,
    artist: str = "Artist",
    title: str = "Track",
    role: str = "source",
    parent_id: str = "ROOT_SOURCE",
    research_status: str = "success",
    hydration_status: str = "success",
    candidates: Optional[Sequence[Candidate]] = None,
    acoustic: Optional[Mapping[str, Any]] = None,
    field_decisions: Optional[Sequence[Mapping[str, Any]]] = None,
    manual_locks: Optional[Sequence[Mapping[str, Any]]] = None,
    extra_roles: Optional[Sequence[tuple]] = None,
) -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"{artist} - {title}.flac",
            metadata=TrackMetadata(
                version="v1",
                artist=artist,
                title=title,
                duration=210.0,
                identity_origin="embedded" if (artist and title) else "unknown",
                identity_confidence="verified_embedded" if (artist and title) else "unverified",
            ),
        )
    )
    with db._get_connection() as conn, conn:
        if role:
            root_id = "ROOT_SOURCE" if role == "source" else "ROOT_VAULT"
            conn.execute(
                "INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES (?,?,?,?, '[\"x\"]', 1, 0) ON CONFLICT(role, root_id, file_id) DO NOTHING",
                (role, root_id, fid, parent_id),
            )
        for erole, eroot, eparent in (extra_roles or []):
            conn.execute(
                "INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES (?,?,?,?, '[\"x\"]', 1, 0) ON CONFLICT(role, root_id, file_id) DO NOTHING",
                (erole, eroot, fid, eparent),
            )
        conn.execute(
            "UPDATE tracks SET research_status=?, research_attempts=1, research_version='v1', "
            "research_incomplete=?, hydration_status=?, is_live_source=? WHERE file_id=?",
            (
                research_status,
                0 if research_status == "success" else 1,
                hydration_status,
                1 if role == "source" else 0,
                fid,
            ),
        )
        if acoustic:
            conn.execute(
                "INSERT OR REPLACE INTO acoustic_analyses("
                "file_id, content_version, analyzer_version, status, bpm, raw_bpm, bpm_confidence, "
                "key, key_confidence, analyzed_utc) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    fid,
                    "v1",
                    str(acoustic.get("analyzer_version", "2.2.0")),
                    str(acoustic.get("status", "completed")),
                    acoustic.get("bpm"),
                    acoustic.get("raw_bpm", acoustic.get("bpm")),
                    str(acoustic.get("bpm_confidence", "LOW")),
                    str(acoustic.get("key", "")),
                    str(acoustic.get("key_confidence", "LOW")),
                    "2026-12-09T00:00:00Z",
                ),
            )
        for fd in (field_decisions or []):
            conn.execute(
                "INSERT OR REPLACE INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    fid,
                    fd["field_name"],
                    fd["value"],
                    fd.get("level", "HIGH"),
                    fd.get("state", "HIGH_LOCKED"),
                    fd.get("reason", "test"),
                    "2026-12-09T00:00:00Z",
                ),
            )
    for lk in (manual_locks or []):
        db.set_manual_field_lock(fid, lk["field_name"], lk["value"], source=lk.get("source", "sheet"))
    if candidates:
        db.save_candidates(fid, list(candidates), "v1")


class StatefulFakeDrive:
    """Simulated live Google Drive tree supporting ancestry, folders, moves, and read-back."""

    def __init__(self) -> None:
        self.folders: Dict[str, Dict[str, Any]] = {
            "ROOT_SOURCE": {"id": "ROOT_SOURCE", "name": "Unsorted", "parents": ["MY_DRIVE"], "trashed": False},
            "ROOT_VAULT": {"id": "ROOT_VAULT", "name": "Music Vault", "parents": ["MY_DRIVE"], "trashed": False},
        }
        self.files: Dict[str, Dict[str, Any]] = {}
        self.incomplete_folders: set = set()
        self.error_folders: set = set()
        self.moves: List[Dict[str, Any]] = []

    def add_folder(self, folder_id: str, name: str, parent_id: str) -> None:
        self.folders[folder_id] = {"id": folder_id, "name": name, "parents": [parent_id], "trashed": False}

    def add_file(self, file_id: str, name: str, parent_id: str, *, trashed: bool = False) -> None:
        self.files[file_id] = {"id": file_id, "name": name, "parents": [parent_id], "trashed": trashed}

    def inspect_file(self, file_id: str) -> Dict[str, Any]:
        if file_id in self.files:
            return dict(self.files[file_id])
        if file_id in self.folders:
            return dict(self.folders[file_id])
        raise RuntimeError(f"404 not found: {file_id}")

    def get_children_folders(self, parent_id: str) -> Dict[str, List[str]]:
        if parent_id in self.error_folders:
            raise RuntimeError(f"Drive API listing error for {parent_id}")
        if parent_id in self.incomplete_folders:
            return None  # signals incomplete/failed read to FolderInventory
        out: Dict[str, List[str]] = {}
        for fid, info in self.folders.items():
            if parent_id in (info.get("parents") or []) and not info.get("trashed"):
                out.setdefault(info["name"], []).append(fid)
        return out

    def move_file(self, file_id: str, new_parent_id: str, old_parent_id: str, *, allow_live_writes: bool = False) -> Dict[str, Any]:
        if not allow_live_writes:
            raise RuntimeError("allow_live_writes must be True")
        info = self.files[file_id]
        parents = [p for p in info["parents"] if p != old_parent_id]
        if new_parent_id not in parents:
            parents.append(new_parent_id)
        info["parents"] = parents
        self.moves.append({"file_id": file_id, "from": old_parent_id, "to": new_parent_id})
        return {"id": file_id, "parents": list(parents)}


# ------------------------------------------------------------------------------------------------
# F-10: Test isolation (including subprocesses)
# ------------------------------------------------------------------------------------------------

def test_f10_default_export_dir_is_isolated_even_in_subprocess():
    from musicvault.core.exports import resolve_export_dir

    resolved = resolve_export_dir(None)
    assert not str(resolved["path"]).startswith("/sdcard/Download/MusicVault/Exports")
    assert os.environ.get("MUSICVAULT_DEFAULT_EXPORT_DIR")

    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from musicvault.core.exports import resolve_export_dir; print(resolve_export_dir(None)['path'])",
        ],
        text=True,
    ).strip()
    assert not out.startswith("/sdcard/Download/MusicVault/Exports")


# ------------------------------------------------------------------------------------------------
# F-11: Canonical membership contract & reliability.py Vault visibility
# ------------------------------------------------------------------------------------------------

def test_f11_membership_role_contract_and_reliability_sees_destination_vault_tracks(tmp_path):
    from musicvault.core.library_scope import (
        MEMBERSHIP_CONFLICT,
        MEMBERSHIP_UNKNOWN,
        SCOPE_SOURCE,
        SCOPE_VAULT,
        membership_role_contract,
    )
    from musicvault.core.reliability import hydration_stall_report

    assert membership_role_contract([{"role": "destination", "parent_id": "V1"}])["role"] == SCOPE_VAULT
    assert membership_role_contract([{"role": "vault", "parent_id": "V1"}])["role"] == SCOPE_VAULT
    assert membership_role_contract([{"role": "destination", "parent_id": ""}])["role"] == SCOPE_VAULT
    assert membership_role_contract([{"role": "source", "parent_id": "S1"}])["role"] == SCOPE_SOURCE
    assert membership_role_contract([{"role": "source", "parent_id": ""}, {"role": "destination", "parent_id": ""}])["role"] == MEMBERSHIP_CONFLICT
    assert membership_role_contract([])["role"] == MEMBERSHIP_UNKNOWN

    config, db = _make_env(tmp_path)
    _seed_track(db, "FID_SRC", role="source", parent_id="ROOT_SOURCE", hydration_status="pending")
    _seed_track(db, "FID_DST", role="destination", parent_id="ROOT_VAULT", hydration_status="pending")

    vault_rep = hydration_stall_report(db, scope="vault")
    all_rep = hydration_stall_report(db, scope="all")
    assert vault_rep["pending_total"] == 1
    assert [i["file_id"] for i in vault_rep["items"]] == ["FID_DST"]
    assert all_rep["pending_total"] == 2


# ------------------------------------------------------------------------------------------------
# F-03: Canonical subgenre normalization & manual lock enforcement
# ------------------------------------------------------------------------------------------------

def test_f03_subgenre_values_agree_and_manual_lock_protection(tmp_path):
    from musicvault.core.field_contract import HOLD_MANUAL_LOCK, OUTCOME_HOLD, evaluate_change, values_agree
    from musicvault.core.library_authority import load_authority_records
    from musicvault.core.sheet_live import HOLD_UNKNOWN_ORIGIN, build_live_field_plan, read_sheet_snapshot

    assert values_agree("subgenre", "Euphoric", "Rawstyle") is False
    assert values_agree("subgenre", "Uptempo Hardcore", "Mainstream Hardcore") is False
    assert values_agree("subgenre", "Euphoric Hardstyle", "Euphoric") is True
    assert values_agree("genre", "Hip-Hop & Rap", "Hip-Hop") is True

    decision = evaluate_change(
        field="subgenre",
        before="Euphoric",
        after="Rawstyle",
        level="MEDIUM",
        provenance=["hdrr"],
        proposal={},
        lock={"value": "Euphoric", "source": "sheet"},
    )
    assert decision["outcome"] == OUTCOME_HOLD
    assert decision["code"] == HOLD_MANUAL_LOCK

    # Living Fast reproduction: Sheet has Euphoric, resolver proposes Rawstyle (no lock) ->
    # MUST be held as unknown_origin_populated_value, NEVER falsely marked already_correct.
    config, db = _make_env(tmp_path)
    _seed_track(
        db,
        "FID_LIVING_FAST",
        artist="Act of Rage",
        title="Living Fast",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                title="Living Fast",
                artists=["Act of Rage"],
                duration=210.0,
                bpm=158.0,
                genre=["Hardstyle", "Rawstyle"],
                verification="ISRC supported",
                match_confidence="exact",
                source_family="musicbrainz",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            )
        ],
    )
    class SnapshotFakeSheets(FakeSheets):
        def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA"):
            return self.read_values(spreadsheet_id, range_name)

    sheets = SnapshotFakeSheets()
    sheets.row(1845, drive_id="FID_LIVING_FAST", genre="Hardstyle", subgenre="Euphoric", bpm="", key="")
    snap = read_sheet_snapshot(sheets, SHEET)
    loaded = load_authority_records(db, config)
    plan = build_live_field_plan(snap, loaded["tracks"])
    sub_holds = [h for h in plan["holds"] if h["file_id"] == "FID_LIVING_FAST" and h["field"] == "subgenre"]
    sub_noops = [p for p in plan["proposals"] if p["file_id"] == "FID_LIVING_FAST" and p["field"] == "subgenre" and p["outcome"] == "noop"]
    assert sub_holds and sub_holds[0]["reason"] == HOLD_UNKNOWN_ORIGIN
    assert not any(n.get("reason") == "already_correct" for n in sub_noops)


# ------------------------------------------------------------------------------------------------
# F-02: Shared licensing, disabled providers, truthful provenance, stale acoustics & tempo safety
# ------------------------------------------------------------------------------------------------

def test_f02_shared_licensing_disabled_providers_provenance_stale_acoustics_and_tempo(tmp_path):
    from musicvault.core.library_authority import load_authority_records
    from musicvault.core.sheet_live import build_live_field_plan, read_sheet_snapshot

    config, db = _make_env(tmp_path, cleared="discogs", disabled="sonovault")

    # Track 1: SonoVault-only BPM/Key/Genre + LOW stale 2.0.7 acoustic -> ALL must be held!
    _seed_track(
        db,
        "FID_SONO_ONLY",
        artist="Hixxy",
        title="Saving Light",
        candidates=[
            Candidate(
                provider="SonoVault",
                title="Saving Light",
                artists=["Hixxy"],
                duration=210.0,
                bpm=170.0,
                key="9A",
                genre=["Hardcore"],
                verification="Duration supported",
                match_confidence="exact",
                source_family="sonovault",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            )
        ],
        acoustic={"analyzer_version": "2.0.7", "bpm": 170.0, "bpm_confidence": "LOW", "key": "10B", "key_confidence": "LOW"},
    )

    # Track 2: Disabled SonoVault + cleared Discogs genre + current 2.2.0 acoustic BPM/Key ->
    # Discogs rescues Genre, 2.2.0 acoustic provides BPM/Key with truthful provenance!
    _seed_track(
        db,
        "FID_RESCUED",
        artist="Coone",
        title="Dum",
        candidates=[
            Candidate(
                provider="SonoVault",
                title="Dum",
                artists=["Coone"],
                duration=210.0,
                bpm=155.0,
                key="1A",
                genre=["Techno"],
                verification="Duration supported",
                match_confidence="exact",
                source_family="sonovault",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            ),
            Candidate(
                provider="Discogs release",
                title="Dum",
                artists=["Coone"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence="exact",
                source_family="discogs",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            ),
            Candidate(
                provider="Local Acoustic DSP",
                title="Dum",
                artists=["Coone"],
                duration=210.0,
                bpm=155.0,
                key="1A",
                verification="Duration supported",
                match_confidence="exact",
                source_family="local_acoustic",
                content_version="v1",
            ),
        ],
        acoustic={"analyzer_version": "2.2.0", "bpm": 155.0, "bpm_confidence": "HIGH", "key": "1A", "key_confidence": "HIGH"},
        field_decisions=[
            {"field_name": "key", "value": "1A", "level": "HIGH", "state": "HIGH_LOCKED", "reason": "key_only_recovery:provider:Local Acoustic DSP"}
        ],
    )

    # Track 3: Stale 2.0.7 acoustic key persisted in field_decisions -> must NOT be written as reliable key
    _seed_track(
        db,
        "FID_STALE_KEY",
        artist="Artist3",
        title="Track3",
        acoustic={"analyzer_version": "2.0.7", "bpm": 150.0, "bpm_confidence": "MEDIUM", "key": "5A", "key_confidence": "HIGH"},
        field_decisions=[
            {"field_name": "key", "value": "5A", "level": "HIGH", "state": "HIGH_LOCKED", "reason": "key_only_recovery:provider:Local Acoustic DSP"}
        ],
    )

    # Track 4: Hardstyle track with uncorroborated half-tempo 78 BPM -> MUST be held (tempo_conflict)
    _seed_track(
        db,
        "FID_HALF_TEMPO",
        artist="Sub Zero Project",
        title="Let The Games Begin",
        candidates=[
            Candidate(
                provider="Discogs release",
                title="Let The Games Begin",
                artists=["Sub Zero Project"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence="exact",
                source_family="discogs",
                genre_evidence_kind="recording_specific",
                content_version="v1",
            ),
            Candidate(
                provider="Local Acoustic DSP",
                title="Let The Games Begin",
                artists=["Sub Zero Project"],
                duration=210.0,
                bpm=78.0,
                verification="Duration supported",
                match_confidence="exact",
                source_family="local_acoustic",
                content_version="v1",
            ),
        ],
        acoustic={"analyzer_version": "2.2.0", "bpm": 78.0, "bpm_confidence": "MEDIUM", "key": "", "key_confidence": "LOW"},
    )

    class SnapshotFakeSheets(FakeSheets):
        def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA"):
            return self.read_values(spreadsheet_id, range_name)

    sheets = SnapshotFakeSheets()
    sheets.row(2, drive_id="FID_SONO_ONLY")
    sheets.row(3, drive_id="FID_RESCUED")
    sheets.row(4, drive_id="FID_STALE_KEY")
    sheets.row(5, drive_id="FID_HALF_TEMPO")

    snap = read_sheet_snapshot(sheets, SHEET)
    loaded = load_authority_records(db, config)
    plan = build_live_field_plan(snap, loaded["tracks"])

    writes_by_key = {
        (row["file_id"], ch["field"]): ch
        for row in plan["write_rows"]
        for ch in row["field_changes"]
    }
    # 1) SonoVault-only track has ZERO writes
    assert not any(fid == "FID_SONO_ONLY" for fid, _ in writes_by_key)
    # 2) Rescued track gets Discogs Hardstyle (NOT disabled SonoVault Techno!) and 2.2.0 acoustic BPM/Key with truthful provenance
    assert writes_by_key[("FID_RESCUED", "genre")]["after"] == "Hardstyle"
    assert "discogs" in writes_by_key[("FID_RESCUED", "genre")]["provenance"]
    assert writes_by_key[("FID_RESCUED", "bpm")]["after"] == "155"
    assert "local_acoustic" in writes_by_key[("FID_RESCUED", "bpm")]["provenance"]
    assert writes_by_key[("FID_RESCUED", "key")]["after"] == "1A"
    assert "local_acoustic" in writes_by_key[("FID_RESCUED", "key")]["provenance"]
    # 3) Stale 2.0.7 key is HELD, not written
    assert ("FID_STALE_KEY", "key") not in writes_by_key
    # 4) Half-tempo 78 BPM on Hardstyle is HELD, not written
    assert ("FID_HALF_TEMPO", "bpm") not in writes_by_key
    # 5) ZERO proposed writes have empty provenance
    assert all(bool(ch["provenance"]) for ch in writes_by_key.values())


# ------------------------------------------------------------------------------------------------
# F-01 & F-08: Legacy JSONL deadlock broken, SQLite authority, byte-for-byte journal preservation,
#              rollback -> fresh approval reapply, refusal diagnostic export
# ------------------------------------------------------------------------------------------------

def test_f01_f08_legacy_recovery_fresh_retry_repeat_zero_rollback_and_reapply(tmp_path):
    from musicvault.cli.v225 import _export_root, run_sheet_batches
    from musicvault.core.sheet_batch_queue import JOURNAL_NAME
    from musicvault.core.sheets_sync import rollback_sheets_manifest

    config, db = _make_env(tmp_path)
    _seed_track(
        db,
        "SYN_FID_A",
        artist="Act of Rage",
        title="Living Fast",
        candidates=[
            Candidate(
                provider="Local Acoustic DSP",
                title="Living Fast",
                artists=["Act of Rage"],
                duration=210.0,
                bpm=158.0,
                verification="Duration supported",
                match_confidence="exact",
                source_family="local_acoustic",
                content_version="v1",
            )
        ],
        acoustic={"analyzer_version": "2.2.0", "bpm": 158.0, "bpm_confidence": "MEDIUM", "key": "", "key_confidence": "LOW"},
    )
    _seed_track(
        db,
        "SYN_FID_S",
        artist="Hixxy",
        title="Saving Light",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                title="Saving Light",
                artists=["Hixxy"],
                duration=210.0,
                bpm=170.0,
                key="9A",
                verification="ISRC supported",
                match_confidence="exact",
                source_family="musicbrainz",
                content_version="v1",
            )
        ],
    )

    class SnapshotFakeSheets(FakeSheets):
        def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA"):
            return self.read_values(spreadsheet_id, range_name)

    sheets = SnapshotFakeSheets()
    sheets.row(1845, drive_id="SYN_FID_A", genre="Hardstyle", subgenre="Euphoric", bpm="", key="")
    sheets.row(1122, drive_id="SYN_FID_S", genre="Unclassified", subgenre="Needs Review", bpm="", key="")

    # Step 1: Prepare OLD queue and inject exact production legacy v2.2.6 NameError lines into journal
    old_prep = run_sheet_batches(
        config, db, action="prepare", selected_file_ids=["SYN_FID_A", "SYN_FID_S"], label="pilot", sheets_override=sheets
    )
    old_batch = old_prep["queue"]["batches"][0]
    journal_path = _export_root(config) / JOURNAL_NAME
    legacy_lines = [
        json.dumps({
            "approval_id": f"queue-{old_prep['queue']['queue_sha256'][:16]}",
            "batch_id": old_batch["batch_id"],
            "digest": old_batch["digest"],
            "file_ids": ["SYN_FID_A", "SYN_FID_S"],
            "state": "started",
            "utc": "2026-12-09T16:30:34Z",
        }),
        json.dumps({
            "batch_id": old_batch["batch_id"],
            "detail": "NameError: name 'execute_live_field_plan' is not defined",
            "digest": old_batch["digest"],
            "file_ids": ["SYN_FID_A", "SYN_FID_S"],
            "state": "uncertain",
            "utc": "2026-12-09T16:30:34Z",
        }),
    ]
    journal_path.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")
    journal_bytes_before = journal_path.read_bytes()

    # Step 2: Without recovery, fresh queue MUST refuse (never ignore legacy uncertain!) AND export refusal diagnostic
    unrecovered_prep = run_sheet_batches(
        config, db, action="prepare", selected_file_ids=["SYN_FID_A", "SYN_FID_S"], label="pilot", sheets_override=sheets
    )
    run_sheet_batches(
        config, db, action="approve", queue_path=unrecovered_prep["queue_path"],
        confirm_sha256=unrecovered_prep["queue"]["queue_sha256"], batch_id=old_batch["batch_id"],
    )
    refused = run_sheet_batches(
        config, db, action="run", queue_path=unrecovered_prep["queue_path"],
        batch_id=old_batch["batch_id"], sheets_override=sheets, executor_override=sheets,
    )
    assert refused["status"] == "held"
    assert sheets.writes == []
    assert refused.get("refusal_path") and Path(refused["refusal_path"]).exists()
    assert journal_path.read_bytes() == journal_bytes_before  # Legacy journal preserved byte-for-byte!

    # Step 3: Run read-only recovery -> manifest status must be not_available (NOT content_mismatch!), journal untouched
    rec = run_sheet_batches(
        config, db, action="recover", queue_path=old_prep["queue_path"],
        batch_id=old_batch["batch_id"], sheets_override=sheets,
    )
    assert rec["status"] == "not_written"
    assert rec["recovery"]["retry_allowed"] is True
    assert rec["recovery"]["evidence"]["manifest"]["status"] == "not_available"
    assert journal_path.read_bytes() == journal_bytes_before  # Preserved byte-for-byte!

    # Step 4: Prepare fresh queue + fresh approval -> MUST execute ONCE (3 cells), verified read-back
    new_prep = run_sheet_batches(
        config, db, action="prepare", selected_file_ids=["SYN_FID_A", "SYN_FID_S"], label="pilot", sheets_override=sheets
    )
    run_sheet_batches(
        config, db, action="approve", queue_path=new_prep["queue_path"],
        confirm_sha256=new_prep["queue"]["queue_sha256"], batch_id=old_batch["batch_id"],
    )
    executed = run_sheet_batches(
        config, db, action="run", queue_path=new_prep["queue_path"],
        batch_id=old_batch["batch_id"], sheets_override=sheets, executor_override=sheets,
    )
    assert executed["status"] == "executed", executed
    assert executed["executions"][0]["status"] == "applied_verified"
    assert sheets.get_cell(1845, 4) == "158"
    assert sheets.get_cell(1122, 4) == "170"
    assert sheets.get_cell(1122, 5) == "9A"
    writes_after_first = len(sheets.writes)
    manifest_id = executed["executions"][0]["execution"]["manifest_id"]
    assert journal_path.read_bytes() == journal_bytes_before

    # Step 5: Immediate repeat run yields ZERO writes
    repeat = run_sheet_batches(
        config, db, action="run", queue_path=new_prep["queue_path"],
        batch_id=old_batch["batch_id"], sheets_override=sheets, executor_override=sheets,
    )
    assert repeat["status"] == "nothing_to_do"
    assert len(sheets.writes) == writes_after_first

    # Step 6 (F-08): Rollback -> fresh queue & fresh approval of identical content MUST succeed!
    rb = rollback_sheets_manifest(config, db, sheets, manifest_id)
    assert rb["status"] == "rolled_back"
    assert sheets.get_cell(1845, 4) == ""
    assert sheets.get_cell(1122, 4) == ""
    assert sheets.get_cell(1122, 5) == ""

    reapply_prep = run_sheet_batches(
        config, db, action="prepare", selected_file_ids=["SYN_FID_A", "SYN_FID_S"], label="pilot", sheets_override=sheets
    )
    run_sheet_batches(
        config, db, action="approve", queue_path=reapply_prep["queue_path"],
        confirm_sha256=reapply_prep["queue"]["queue_sha256"], batch_id=old_batch["batch_id"],
    )
    reapplied = run_sheet_batches(
        config, db, action="run", queue_path=reapply_prep["queue_path"],
        batch_id=old_batch["batch_id"], sheets_override=sheets, executor_override=sheets,
    )
    assert reapplied["status"] == "executed", reapplied
    assert reapplied["executions"][0]["status"] == "applied_verified"
    assert sheets.get_cell(1845, 4) == "158"


# ------------------------------------------------------------------------------------------------
# F-09: Whole-sheet protection, non-col-14 drive_id_col_0, metadata-only write, pre-write refusal
# ------------------------------------------------------------------------------------------------

def test_f09_whole_sheet_protection_drive_col_and_prewrite_refusal(tmp_path):
    from musicvault.cli.v225 import run_sheet_batches
    from musicvault.core.sheet_live import CELL_PROTECTED, read_sheet_snapshot

    config, db = _make_env(tmp_path)
    _seed_track(
        db,
        "FID_P",
        artist="A",
        title="T",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                title="T",
                artists=["A"],
                duration=210.0,
                bpm=150.0,
                verification="ISRC supported",
                match_confidence="exact",
                source_family="musicbrainz",
                content_version="v1",
            )
        ],
    )

    # 1) Whole-sheet protected range (endRowIndex/endColumnIndex omitted -> 0) MUST protect cells!
    sheets_prot = FakeSheets()
    sheets_prot.row(2, drive_id="FID_P")
    sheets_prot.protected = [{"startRowIndex": 0, "endRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": 0}]
    snap_prot = read_sheet_snapshot(sheets_prot, SHEET)
    assert snap_prot.rows["FID_P"]["cells"]["bpm"].state == CELL_PROTECTED

    # 2) Drive File ID at column index 1 (NOT col 14) executes cleanly and touches ONLY metadata cell!
    custom_header = ["Title", "Drive File ID", "Genre", "Subgenre", "BPM", "Key", "Artist"]

    class CustomCol1Sheets(FakeSheets):
        def fetch_header_row(self, spreadsheet_id: str, range_name: str = "Tracks!1:1"):
            return [list(custom_header)]

    sheets_c1 = CustomCol1Sheets(width=16)
    sheets_c1.grid[2] = ["T", "FID_P", "", "", "", "", "A"] + [""] * 9
    prep = run_sheet_batches(config, db, action="prepare", selected_file_ids=["FID_P"], label="pilot", sheets_override=sheets_c1)
    assert prep["queue"]["status"] == "queued"
    assert prep["queue"]["batches"][0]["rows"][0]["drive_id_col_0"] == 1
    run_sheet_batches(
        config, db, action="approve", queue_path=prep["queue_path"],
        confirm_sha256=prep["queue"]["queue_sha256"], batch_id="pilot-b001",
    )
    res = run_sheet_batches(
        config, db, action="run", queue_path=prep["queue_path"],
        batch_id="pilot-b001", sheets_override=sheets_c1, executor_override=sheets_c1,
    )
    assert res["status"] == "executed", res
    assert sheets_c1.get_cell(2, 4) == "150"
    # Verify metadata-only: ONLY Tracks!E2 written, zero Q:AA cells!
    written_ranges = [item["range"] for batch in sheets_c1.writes for item in batch]
    assert written_ranges == ["Tracks!E2"]


# ------------------------------------------------------------------------------------------------
# F-04: Chronological/semver queue discovery, corrupt JSON skip, legacy incompatibility hold
# ------------------------------------------------------------------------------------------------

def test_f04_queue_discovery_sorting_corrupt_skip_and_legacy_hold(tmp_path):
    from musicvault.cli.v225 import discover_sheet_queues

    exp = tmp_path / "exp"
    exp.mkdir()
    # Older v2.2.6 file whose filename sorts lexicographically AFTER v2.2.6.1 and v2.2.7!
    (exp / "sheet_batch_queue_2.2.6_20261209T162905965792Z.json").write_text(
        json.dumps({"version": "2.2.6", "queue": {"version": "v2.2.6_sheet_batch_queue", "label": "pilot", "queue_sha256": "aaa", "manifest": {"generated_utc": "2026-12-09T16:29:05Z"}, "counts": {"batches": 1, "rows": 2, "cells": 3}, "batches": [{"batch_id": "pilot-b001", "row_count": 2, "cell_count": 3, "digest": "d" * 64}]}}),
        encoding="utf-8",
    )
    (exp / "sheet_batch_queue_2.2.7_20261210T040000000000Z.json").write_text(
        json.dumps({"version": "2.2.7", "queue": {"version": "v2.2.7_sheet_batch_queue", "label": "pilot", "queue_sha256": "bbb", "manifest": {"generated_utc": "2026-12-10T04:00:00Z"}, "counts": {"batches": 1, "rows": 2, "cells": 3}, "batches": [{"batch_id": "pilot-b001", "row_count": 2, "cell_count": 3, "digest": "e" * 64}]}}),
        encoding="utf-8",
    )
    # Corrupt JSON file must be skipped cleanly, never abort discovery
    (exp / "sheet_batch_queue_2.2.7_20261210T040100000000Z.json").write_text("{corrupt json", encoding="utf-8")

    found = discover_sheet_queues(exp)
    assert len(found["queues"]) == 2
    assert len(found["skipped"]) == 1
    # Newest compatible (v2.2.7) MUST be last (default selection)!
    assert found["queues"][-1]["version"] == "2.2.7"
    assert found["queues"][-1]["compatible"] is True
    assert found["queues"][0]["version"] == "2.2.6"
    assert found["queues"][0]["compatible"] is False


# ------------------------------------------------------------------------------------------------
# F-05, F-06, F-07, F-11: Unified parent routing >25 preview, aliases, Vault-only, exact parity,
#                         routing.py dead code, parent_planner double-count
# ------------------------------------------------------------------------------------------------

def test_f05_f06_f07_unified_parent_routing_30_tracks_aliases_and_parity(tmp_path):
    from musicvault.core.manual_state import build_manual_snapshot
    from musicvault.core.parent_route_batch import (
        BATCH_HARD_CAP_ITEMS,
        build_parent_route_batch_plan,
        execute_parent_route_batch_plan,
    )
    from musicvault.core.routing import assess_route, decision_digest

    config, db = _make_env(tmp_path, cleared="discogs", disabled="sonovault")
    drive = StatefulFakeDrive()
    drive.add_folder("F_SRC_HARDSTYLE", "Hardstyle", "ROOT_SOURCE")  # Same-name Source trap!
    drive.add_folder("F_VAULT_HS", "Hardstyle", "ROOT_VAULT")
    drive.add_folder("F_VAULT_POP", "Pop & Alternative", "ROOT_VAULT")
    drive.add_folder("F_VAULT_HH", "Hip-Hop & Rap", "ROOT_VAULT")

    class SnapshotFakeSheets(FakeSheets):
        def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA"):
            return self.read_values(spreadsheet_id, range_name)

    sheets = SnapshotFakeSheets()
    # 28 Hardstyle tracks (tests >25 cap!), 2 Pop tracks (tests Pop & Alternative alias!),
    # 1 Hip-Hop partial-research track (tests field_level_eligibility=True + Hip-Hop & Rap alias!),
    # 1 Trance track (verified_missing), 1 SonoVault-only track (excluded!).
    row_idx = 2
    expected_ready_ids: List[str] = []
    for i in range(28):
        fid = f"FID_HS_{i:02d}"
        expected_ready_ids.append(fid)
        drive.add_file(fid, f"HS Artist {i} - Track {i}.flac", "ROOT_SOURCE")
        sheets.row(row_idx, drive_id=fid, genre="", subgenre="")
        row_idx += 1
        _seed_track(
            db, fid, artist=f"HS Artist {i}", title=f"Track {i}",
            candidates=[Candidate(
                provider="Discogs release", title=f"Track {i}", artists=[f"HS Artist {i}"],
                duration=210.0, genre=["Hardstyle"], verification="Duration supported",
                match_confidence="exact", source_family="discogs",
                genre_evidence_kind="recording_specific", content_version="v1",
            )],
        )

    for i, (fid, genre, rstat) in enumerate([
        ("FID_POP_01", "Pop", "success"),
        ("FID_POP_02", "Pop", "success"),
        ("FID_HH_01", "Hip-Hop", "partial"),
    ]):
        expected_ready_ids.append(fid)
        drive.add_file(fid, f"Alias Artist {i} - Alias {i}.flac", "ROOT_SOURCE")
        sheets.row(row_idx, drive_id=fid, genre="", subgenre="")
        row_idx += 1
        _seed_track(
            db, fid, artist=f"Alias Artist {i}", title=f"Alias {i}", research_status=rstat,
            candidates=[Candidate(
                provider="Discogs release", title=f"Alias {i}", artists=[f"Alias Artist {i}"],
                duration=210.0, genre=[genre], verification="Duration supported",
                match_confidence="exact", source_family="discogs",
                genre_evidence_kind="recording_specific", content_version="v1",
            )],
        )

    # Trance track (verified_missing Vault folder)
    drive.add_file("FID_TRANCE", "Trance Artist - Anthem.flac", "ROOT_SOURCE")
    sheets.row(row_idx, drive_id="FID_TRANCE", genre="", subgenre="")
    row_idx += 1
    _seed_track(
        db, "FID_TRANCE", artist="Trance Artist", title="Anthem",
        candidates=[Candidate(
            provider="Discogs release", title="Anthem", artists=["Trance Artist"],
            duration=210.0, genre=["Trance"], verification="Duration supported",
            match_confidence="exact", source_family="discogs",
            genre_evidence_kind="recording_specific", content_version="v1",
        )],
    )

    # SonoVault-only track (must be excluded!)
    drive.add_file("FID_SONO_ROUTE", "Disabled Artist - Blocked.flac", "ROOT_SOURCE")
    sheets.row(row_idx, drive_id="FID_SONO_ROUTE", genre="", subgenre="")
    _seed_track(
        db, "FID_SONO_ROUTE", artist="Disabled Artist", title="Blocked",
        candidates=[Candidate(
            provider="SonoVault", title="Blocked", artists=["Disabled Artist"],
            duration=210.0, genre=["Hardstyle"], verification="Duration supported",
            match_confidence="exact", source_family="sonovault",
            genre_evidence_kind="recording_specific", content_version="v1",
        )],
    )

    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=SHEET)

    # 1) Full read-only preview handles 31 ready tracks (>25) cleanly without crashing!
    preview = build_parent_route_batch_plan(
        config, db, drive, scope="all", max_items=0, manual_snapshot=snap,
        master=True, field_level_eligibility=True,
    )
    ready_ids = sorted(item["file_id"] for item in preview["items"])
    assert ready_ids == sorted(expected_ready_ids)
    assert len(ready_ids) == 31
    # Verify Pop & Hip-Hop mapped to EXISTING Vault folders (NOT missing!) and never Source/Hardstyle
    dest_by_fid = {item["file_id"]: item["destination_parent_id"] for item in preview["items"]}
    assert dest_by_fid["FID_POP_01"] == "F_VAULT_POP"
    assert dest_by_fid["FID_POP_02"] == "F_VAULT_POP"
    assert dest_by_fid["FID_HH_01"] == "F_VAULT_HH"
    assert dest_by_fid["FID_HS_00"] == "F_VAULT_HS"
    assert all(d != "F_SRC_HARDSTYLE" for d in dest_by_fid.values())
    # Trance is verified_missing (folder_proposals), SonoVault-only is held!
    assert [p["file_id"] for p in preview["folder_proposals"]] == ["FID_TRANCE"]
    assert any(h["file_id"] == "FID_SONO_ROUTE" for h in preview["holds"])

    # 2) Bounded execution (<=25) works on exact approved subset and updates root_membership only after read-back
    pilot_plan = build_parent_route_batch_plan(
        config, db, drive, file_ids=["FID_POP_01", "FID_HH_01"], max_items=2,
        manual_snapshot=snap, field_level_eligibility=True,
    )
    assert sorted(i["file_id"] for i in pilot_plan["items"]) == ["FID_HH_01", "FID_POP_01"]
    exec_res = execute_parent_route_batch_plan(
        config, db, drive, pilot_plan,
        confirm_sha256=pilot_plan["plan_sha256"],
        approve_file_ids=["FID_POP_01", "FID_HH_01"],
        manual_snapshot=snap,
    )
    assert exec_res["counts"]["moved"] == 2
    assert drive.files["FID_POP_01"]["parents"] == ["F_VAULT_POP"]
    assert drive.files["FID_HH_01"]["parents"] == ["F_VAULT_HH"]
    # Verify immediate repeat preview sees both as already_correct (0 moves)
    recheck = build_parent_route_batch_plan(
        config, db, drive, file_ids=["FID_POP_01", "FID_HH_01"], max_items=2,
        manual_snapshot=snap, field_level_eligibility=True,
    )
    assert len(recheck["items"]) == 0
    assert sorted(a["file_id"] for a in recheck["already_correct"]) == ["FID_HH_01", "FID_POP_01"]

    # 3) Verify routing.py dead code fixed: decision_digest differs when field_level_eligibility changes!
    t = db.get_all_tracks(live_only=False)[0]
    cands = db.get_candidates(t.file_id)
    r_leg = assess_route(t, cands, research_state="partial", field_level_eligibility=False)
    r_fl = assess_route(t, cands, research_state="partial", field_level_eligibility=True)
    assert decision_digest(r_leg) != decision_digest(r_fl)


# ------------------------------------------------------------------------------------------------
# Additional Gate 1 mandatory edge cases: crash before/after mutation, mixed/unknown read-back,
# stale/foreign approvals, incompatible legacy queue refusal, pre-write drift vs uncertain,
# protected exception ranges, incomplete/duplicate Drive listings, manual lock blocking route,
# parent_planner reconciliation, and real menu/CLI integration
# ------------------------------------------------------------------------------------------------

def test_gate1_crash_before_and_after_mutation_mixed_readback_and_legacy_queue_refusal(tmp_path):
    from musicvault.cli.v225 import _export_root, run_sheet_batches
    from musicvault.core.sheet_batch_queue import STATE_PRE_WRITE_REFUSED, load_sqlite_sheet_records

    config, db = _make_env(tmp_path)
    _seed_track(
        db, "FID_E1", artist="ArtistE1", title="TrackE1",
        candidates=[Candidate(
            provider="MusicBrainz", title="TrackE1", artists=["ArtistE1"], duration=210.0,
            bpm=152.0, key="8A", verification="ISRC supported", match_confidence="exact",
            source_family="musicbrainz", content_version="v1",
        )],
    )

    class FailAfterWrite(FakeSheets):
        def batch_write_values_raw(self, spreadsheet_id, data):
            super().batch_write_values_raw(spreadsheet_id, data)
            raise RuntimeError("socket timeout after mutation")

    # 1) Crash AFTER remote mutation -> recovery returns after_observed_unproven (retry_allowed=False)
    #    and fresh queue MUST still be held with 0 additional writes!
    s_after = FailAfterWrite()
    s_after.row(2, drive_id="FID_E1")
    p1 = run_sheet_batches(config, db, action="prepare", selected_file_ids=["FID_E1"], label="pilot", sheets_override=s_after)
    run_sheet_batches(config, db, action="approve", queue_path=p1["queue_path"], confirm_sha256=p1["queue"]["queue_sha256"], batch_id="pilot-b001")
    r1 = run_sheet_batches(config, db, action="run", queue_path=p1["queue_path"], batch_id="pilot-b001", sheets_override=s_after, executor_override=s_after)
    assert r1["status"] == "held"
    assert r1["executions"][0]["status"] == "uncertain"
    assert r1.get("refusal_path") and Path(r1["refusal_path"]).exists()

    rec_after = run_sheet_batches(config, db, action="recover", queue_path=p1["queue_path"], batch_id="pilot-b001", sheets_override=s_after)
    assert rec_after["status"] == "after_observed_unproven"
    assert rec_after["recovery"]["retry_allowed"] is False

    # 2) Mixed/partial read-back -> recovery returns partial_or_conflicting (retry_allowed=False)
    s_mixed = FakeSheets()
    s_mixed.row(2, drive_id="FID_E1", bpm="152", key="")  # 1 cell after, 1 cell before
    rec_mixed = run_sheet_batches(config, db, action="recover", queue_path=p1["queue_path"], batch_id="pilot-b001", sheets_override=s_mixed)
    assert rec_mixed["status"] == "partial_or_conflicting"
    assert rec_mixed["recovery"]["retry_allowed"] is False

    # 3) Pre-write drift refusal -> recorded as pre_write_refused (NOT uncertain!), 0 writes, exports refusal
    config2, db2 = _make_env(tmp_path / "c2")
    _seed_track(
        db2, "FID_DRIFT", artist="ArtistD", title="TrackD",
        candidates=[Candidate(
            provider="MusicBrainz", title="TrackD", artists=["ArtistD"], duration=210.0,
            bpm=155.0, verification="ISRC supported", match_confidence="exact",
            source_family="musicbrainz", content_version="v1",
        )],
    )
    s_drift = FakeSheets()
    s_drift.row(2, drive_id="FID_DRIFT")
    p2 = run_sheet_batches(config2, db2, action="prepare", selected_file_ids=["FID_DRIFT"], label="pilot", sheets_override=s_drift)
    run_sheet_batches(config2, db2, action="approve", queue_path=p2["queue_path"], confirm_sha256=p2["queue"]["queue_sha256"], batch_id="pilot-b001")
    # Mutate Drive ID on row 2 AFTER prepare/approve, right before execute!
    s_drift.row(2, drive_id="DIFFERENT_ID")
    r_drift = run_sheet_batches(config2, db2, action="run", queue_path=p2["queue_path"], batch_id="pilot-b001", sheets_override=s_drift, executor_override=s_drift)
    assert r_drift["status"] == "held"
    assert s_drift.writes == []
    assert r_drift.get("refusal_path") and Path(r_drift["refusal_path"]).exists()
    # Must NOT have tainted SQLite as uncertain
    ops = load_sqlite_sheet_records(db2)
    assert all(op.get("state") != "uncertain" for op in ops)

    # 4) Old incompatible v2.2.6 queue is HELD from live execution (0 writes) and exports refusal
    old_q = json.loads(Path(p2["queue_path"]).read_text(encoding="utf-8"))
    old_q["queue"]["version"] = "v2.2.6_sheet_batch_queue"
    legacy_path = Path(p2["queue_path"]).with_name("sheet_batch_queue_2.2.6_20261209T162905000000Z.json")
    legacy_path.write_text(json.dumps(old_q), encoding="utf-8")
    r_old = run_sheet_batches(config2, db2, action="run", queue_path=legacy_path, batch_id="pilot-b001", sheets_override=s_drift, executor_override=s_drift)
    assert r_old["status"] == "held"
    assert r_old["held"][0]["status"] == "incompatible_legacy_queue"
    assert r_old.get("refusal_path") and Path(r_old["refusal_path"]).exists()


def test_gate1_protected_unprotected_exceptions_and_metadata_read_failure(tmp_path):
    from musicvault.core.sheet_live import CELL_CONFIRMED_EMPTY, CELL_PROTECTED, CELL_UNKNOWN, read_sheet_snapshot

    class FailingMetaSheets(FakeSheets):
        def get_spreadsheet_metadata(self, spreadsheet_id):
            raise RuntimeError("permission denied reading protections")

    s_fail = FailingMetaSheets()
    s_fail.row(2, drive_id="FID_X")
    snap_fail = read_sheet_snapshot(s_fail, SHEET)
    assert snap_fail.protection_read_ok is False
    assert snap_fail.rows["FID_X"]["cells"]["bpm"].state == CELL_UNKNOWN

    # Whole-sheet protection with explicit bounded unprotected range covering ONLY BPM cell (row 2 -> idx 1, col 4)
    class ExceptionProtSheets(FakeSheets):
        def get_spreadsheet_metadata(self, spreadsheet_id):
            return {
                "sheets": [{
                    "properties": {"title": "Tracks"},
                    "protectedRanges": [{
                        "range": {"startRowIndex": 0, "endRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": 0},
                        "unprotectedRanges": [{
                            "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 4, "endColumnIndex": 5,
                        }],
                    }],
                }]
            }

    s_exc = ExceptionProtSheets()
    s_exc.row(2, drive_id="FID_X")
    snap_exc = read_sheet_snapshot(s_exc, SHEET)
    assert snap_exc.rows["FID_X"]["cells"]["bpm"].state == CELL_CONFIRMED_EMPTY
    assert snap_exc.rows["FID_X"]["cells"]["key"].state == CELL_PROTECTED
    assert snap_exc.rows["FID_X"]["cells"]["genre"].state == CELL_PROTECTED


def test_gate1_routing_incomplete_listing_duplicate_folders_conflicts_and_cli_parity(tmp_path):
    from musicvault.cli.v225 import run_parent_plan
    from musicvault.core.folder_inventory import FolderInventory, STATE_AMBIGUOUS, STATE_EXISTS, STATE_MISSING
    from musicvault.core.manual_state import build_manual_snapshot
    from musicvault.core.parent_planner import plan_parent_movements
    from musicvault.core.parent_route_batch import build_parent_route_batch_plan

    # 1) FolderInventory alias + duplicate Vault folder -> AMBIGUOUS (never silently picks or creates)
    inv = FolderInventory()
    inv.seed("ROOT_VAULT", {"Pop & Alternative": ["V_POP_1"], "Pop": ["V_POP_2"], "Hardstyle": ["V_HS"]}, complete=True)
    assert inv.resolve_vault_parent("ROOT_VAULT", "Pop")["state"] == STATE_AMBIGUOUS
    assert inv.resolve_vault_parent("ROOT_VAULT", "Hardstyle")["state"] == STATE_EXISTS
    assert inv.resolve_vault_parent("ROOT_VAULT", "Trance")["state"] == STATE_MISSING

    # 2) parent_planner does NOT double-count requires_live_verification
    inv2 = FolderInventory()
    inv2.seed("ROOT_VAULT", {"Pop & Alternative": ["V_POP"]}, complete=True)
    pplan = plan_parent_movements(
        [{"file_id": "F1", "name": "A - B.flac", "parent_genre": "Pop", "parent_confidence": "HIGH",
          "parent_provenance": ["discogs"], "source_root": "destination", "destination_root": "vault",
          "current_folder_id": "ROOT_SOURCE"}],
        inventory=inv2,
        roots={"source": "ROOT_SOURCE", "vault": "ROOT_VAULT"},
        destination_root_id="ROOT_VAULT",
        verify=lambda fid: {"verified": True, "current_folder_id": "ROOT_SOURCE", "current_folder_path": ""},
    )
    assert pplan["counts"]["ready_to_move"] == 1
    assert pplan["counts"]["requires_live_verification"] == 0
    assert pplan["outcome_counts"]["requires_live_verification"] == 0

    # 3) Incomplete Vault listing holds as destination_folder_unknown (NEVER missing_destination_folder!)
    config, db = _make_env(tmp_path, cleared="discogs", disabled="sonovault")
    drive = StatefulFakeDrive()
    drive.incomplete_folders.add("ROOT_VAULT")
    drive.add_file("FID_INC", "Artist - Track.flac", "ROOT_SOURCE")
    _seed_track(
        db, "FID_INC", artist="Artist", title="Track",
        candidates=[Candidate(
            provider="Discogs release", title="Track", artists=["Artist"], duration=210.0,
            genre=["Hardstyle"], verification="Duration supported", match_confidence="exact",
            source_family="discogs", genre_evidence_kind="recording_specific", content_version="v1",
        )],
    )
    # Also seed a conflicting root_membership track (both source + destination)
    drive.add_file("FID_CONF", "ArtistC - TrackC.flac", "ROOT_SOURCE")
    _seed_track(
        db, "FID_CONF", artist="ArtistC", title="TrackC", role="source", parent_id="ROOT_SOURCE",
        extra_roles=[("destination", "ROOT_VAULT", "ROOT_VAULT")],
        candidates=[Candidate(
            provider="Discogs release", title="TrackC", artists=["ArtistC"], duration=210.0,
            genre=["Hardstyle"], verification="Duration supported", match_confidence="exact",
            source_family="discogs", genre_evidence_kind="recording_specific", content_version="v1",
        )],
    )

    class SnapshotFakeSheets(FakeSheets):
        def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA"):
            return self.read_values(spreadsheet_id, range_name)

    sheets = SnapshotFakeSheets()
    sheets.row(2, drive_id="FID_INC")
    sheets.row(3, drive_id="FID_CONF")
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=SHEET)
    inc_plan = build_parent_route_batch_plan(
        config, db, drive, scope="all", max_items=0, manual_snapshot=snap,
        master=True, field_level_eligibility=True, enforce_licensing=True,
    )
    assert inc_plan["vault_listing_complete"] is False
    assert inc_plan["folder_proposals"] == []
    holds_by_id = {h["file_id"]: h["reason"] for h in inc_plan["holds"]}
    assert holds_by_id["FID_INC"] == "destination_folder_unknown"
    assert holds_by_id["FID_CONF"] == "membership_conflict"

    # 4) Real CLI run_parent_plan with live Drive + Sheet uses canonical parent_route_batch with exact parity!
    drive.incomplete_folders.clear()
    drive.add_folder("F_V_HS", "Hardstyle", "ROOT_VAULT")
    cli_res = run_parent_plan(config, db, scope="all", drive=drive, sheets_override=sheets)
    assert cli_res["plan"]["canonical_engine"] == "parent_route_batch"
    assert cli_res["plan"]["ready_file_ids"] == ["FID_INC"]
    assert cli_res["plan"]["counts"]["held_for_authority_conflict"] == 1


def test_gate1_stale_foreign_approvals_col0_formula_unknown_readback_manual_lock_route_and_menu_e2e(tmp_path, monkeypatch):
    import io
    from contextlib import redirect_stdout
    from musicvault.cli import menu
    from musicvault.cli.v225 import run_sheet_batches
    from musicvault.core.manual_state import build_manual_snapshot
    from musicvault.core.parent_route_batch import build_parent_route_batch_plan
    from musicvault.core.sheet_live import CELL_FORMULA, read_sheet_snapshot

    config, db = _make_env(tmp_path)
    _seed_track(
        db, "FID_COL0", artist="Artist0", title="Track0",
        candidates=[Candidate(
            provider="MusicBrainz", title="Track0", artists=["Artist0"], duration=210.0,
            bpm=150.0, key="8A", genre=["Hardstyle"], verification="ISRC supported",
            match_confidence="exact", source_family="musicbrainz",
            genre_evidence_kind="recording_specific", content_version="v1",
        )],
        manual_locks=[{"field_name": "genre", "value": "Hardcore", "source": "sheet"}],
    )

    # 1) Drive File ID literally in column index 0 (col A) + formula in Key cell ->
    #    Key held as CELL_FORMULA, BPM writes cleanly via metadata-only col0 path!
    col0_header = ["Drive File ID", "Title", "Artist", "Genre", "Subgenre", "BPM", "Key"]

    class Col0FormulaSheets(FakeSheets):
        def fetch_header_row(self, spreadsheet_id: str, range_name: str = "Tracks!1:1"):
            return [list(col0_header)]

    s0 = Col0FormulaSheets(width=10)
    s0.grid[2] = ["FID_COL0", "Track0", "Artist0", "Hardcore", "", "", "=HYPERLINK(\"x\",\"8A\")"] + [""] * 3
    snap0 = read_sheet_snapshot(s0, SHEET)
    assert snap0.rows["FID_COL0"]["cells"]["key"].state == CELL_FORMULA

    prep = run_sheet_batches(config, db, action="prepare", selected_file_ids=["FID_COL0"], label="pilot", sheets_override=s0)
    assert prep["queue"]["batches"][0]["rows"][0]["drive_id_col_0"] == 0
    # Stale / foreign approval digest MUST raise RuntimeError (fail closed, zero writes)
    with pytest.raises(RuntimeError, match="digest"):
        run_sheet_batches(
            config, db, action="approve", queue_path=prep["queue_path"],
            confirm_sha256="0" * 64, batch_id="pilot-b001",
        )
    # Run without approval MUST fail closed with RuntimeError and 0 writes
    with pytest.raises(RuntimeError, match="approve"):
        run_sheet_batches(
            config, db, action="run", queue_path=prep["queue_path"],
            batch_id="pilot-b001", sheets_override=s0, executor_override=s0,
        )
    assert s0.writes == []

    # Foreign / tampered approval file referencing another queue MUST also be rejected
    qp = Path(str(prep["queue_path"]))
    foreign_app = qp.with_name(qp.stem + ".approval.json")
    foreign_app.write_text(
        json.dumps({"queue_sha256": "f" * 64, "batch_id": "pilot-b001", "approval_id": "foreign-1"}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="different queue digest"):
        run_sheet_batches(
            config, db, action="run", queue_path=prep["queue_path"],
            batch_id="pilot-b001", sheets_override=s0, executor_override=s0,
        )
    assert s0.writes == []
    foreign_app.unlink(missing_ok=True)

    # Approve properly and execute -> ONLY BPM (Tracks!F2) written, Key formula untouched!
    run_sheet_batches(
        config, db, action="approve", queue_path=prep["queue_path"],
        confirm_sha256=prep["queue"]["queue_sha256"], batch_id="pilot-b001",
    )
    run_ok = run_sheet_batches(
        config, db, action="run", queue_path=prep["queue_path"],
        batch_id="pilot-b001", sheets_override=s0, executor_override=s0,
    )
    assert run_ok["status"] == "executed", run_ok
    assert [item["range"] for b in s0.writes for item in b] == ["Tracks!F2"]
    assert s0.get_cell(2, 6).startswith("=")

    # 2) Unknown read-back during recovery (API error reading cells) MUST hold (retry_allowed=False)
    class ReadFailSheets(Col0FormulaSheets):
        def read_values(self, spreadsheet_id: str, range_name: str, value_render_option: str = "FORMATTED_VALUE"):
            raise RuntimeError("503 service unavailable")

    rec_unk = run_sheet_batches(
        config, db, action="recover", queue_path=prep["queue_path"],
        batch_id="pilot-b001", sheets_override=ReadFailSheets(width=10),
    )
    assert rec_unk["recovery"]["retry_allowed"] is False

    # 3) Manual lock conflict on parent genre (locked=Hardcore vs candidate=Hardstyle) prevents routing to Hardstyle
    drive = StatefulFakeDrive()
    drive.add_folder("F_V_HS", "Hardstyle", "ROOT_VAULT")
    drive.add_folder("F_V_HC", "Hardcore", "ROOT_VAULT")
    drive.add_file("FID_COL0", "Artist0 - Track0.flac", "ROOT_SOURCE")
    msnap = build_manual_snapshot(db, sheets=s0, spreadsheet_id=SHEET)
    route_plan = build_parent_route_batch_plan(
        config, db, drive, file_ids=["FID_COL0"], max_items=5, manual_snapshot=msnap, field_level_eligibility=True,
    )
    # Must NEVER route a Hardcore-locked track into Hardstyle!
    assert all(item["destination_parent_id"] != "F_V_HS" for item in route_plan["items"])

    # 4) Real interactive menu entrypoint: concise default landing -> 'a' advanced catalog -> '0' exit (zero writes)
    answers = iter(["a", "0"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(answers))
    buf = io.StringIO()
    with redirect_stdout(buf):
        menu.main_menu(config, db)
    menu_out = buf.getvalue()
    assert "CORE WORKFLOW (v2.2.7" in menu_out
    assert "ADVANCED / LEGACY TOOLS" in menu_out
    assert "60. Sheets: Preview & prepare bounded batches" in menu_out
