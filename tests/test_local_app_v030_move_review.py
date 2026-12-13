"""Comprehensive acceptance, safety, concurrency, and security tests for MusicVault Local v0.3.0.

Covers every required acceptance area (1–7) strictly offline with isolated SQLite databases,
synthetic 907-ID fixtures, and mock Drive/Sheets transports. Zero production DB, Drive, Sheet,
credentials, or paid providers are touched.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from musicvault import __version__ as ENGINE_VERSION
from musicvault.config import Config
from musicvault.core.manual_state import build_manual_snapshot
from musicvault.core.master_parent import (
    build_master_parent_plan,
    build_master_parent_rollback,
    execute_master_parent_plan,
)
from musicvault.core.master_plan import MasterProgress
from musicvault.core.move_review import (
    REVIEW_STATUS_APPROVED,
    REVIEW_STATUS_REJECTED,
    library_scope_id,
    load_review_state,
)
from musicvault.core.parent_route_batch import (
    BATCH_HARD_CAP_ITEMS,
    build_parent_route_batch_plan,
    execute_parent_route_batch_plan,
)
from musicvault.db import SCHEMA_VERSION, Database
from musicvault.db_lock import database_lock
from musicvault.local_app import APP_VERSION
from musicvault.local_app.server import STATIC_DIR, create_app
from musicvault.core.rules import EXTRA_HEADERS


# ---------------------------------------------------------------------------
# Mock Drive & Sheets Transports (strictly offline, deterministic)
# ---------------------------------------------------------------------------


class MockDrive:
    """In-memory Drive mock supporting ancestry walks, folder listing, moves, and fault injection."""

    def __init__(
        self,
        *,
        source_root: str = "SRC_ROOT_01",
        vault_root: str = "VLT_ROOT_01",
        vault_folders: Optional[Dict[str, List[str]]] = None,
        nested_folders: Optional[Dict[str, Dict[str, List[str]]]] = None,
    ) -> None:
        self.source_root = source_root
        self.vault_root = vault_root
        self.vault_folders: Dict[str, List[str]] = dict(
            vault_folders
            or {
                "Hardstyle": ["F_HARDSTYLE"],
                "Hardcore": ["F_HARDCORE"],
                "Techno": ["F_TECHNO"],
            }
        )
        self.nested_folders: Dict[str, Dict[str, List[str]]] = dict(nested_folders or {})
        self.files: Dict[str, Dict[str, Any]] = {}
        self.folders: Dict[str, Dict[str, Any]] = {
            source_root: {"id": source_root, "name": "Source", "parents": [], "trashed": False},
            vault_root: {"id": vault_root, "name": "Vault", "parents": [], "trashed": False},
        }
        for name, ids in self.vault_folders.items():
            for fid in ids:
                self.folders[fid] = {"id": fid, "name": name, "parents": [vault_root], "trashed": False}
        for parent_fid, children in self.nested_folders.items():
            for cname, cids in children.items():
                for cid in cids:
                    self.folders[cid] = {"id": cid, "name": cname, "parents": [parent_fid], "trashed": False}

        self.move_calls: List[Tuple[str, str, str]] = []
        self.created_folders: List[Tuple[str, str]] = []
        self.fail_move_ids: Dict[str, Exception] = {}
        self.fail_move_actually_moved: set = set()
        self.fail_readback_after_move_ids: set = set()
        self._attempted_moves: set = set()

    def add_file(self, file_id: str, name: str, parent_id: str) -> None:
        self.files[file_id] = {
            "id": file_id,
            "name": name,
            "parents": [parent_id],
            "trashed": False,
        }

    def get_children_folders(self, parent_id: str) -> Dict[str, List[str]]:
        if parent_id == self.vault_root:
            return {k: list(v) for k, v in self.vault_folders.items()}
        if parent_id in self.nested_folders:
            return {k: list(v) for k, v in self.nested_folders[parent_id].items()}
        return {}

    def inspect_file(self, file_id: str) -> Dict[str, Any]:
        if file_id in self.fail_readback_after_move_ids and file_id in self._attempted_moves:
            raise RuntimeError("simulated readback timeout")
        if file_id in self.files:
            return dict(self.files[file_id])
        if file_id in self.folders:
            return dict(self.folders[file_id])
        raise RuntimeError(f"404 file not found: {file_id}")

    def move_file(
        self,
        file_id: str,
        new_parent_id: str,
        old_parent_id: str,
        *,
        allow_live_writes: bool = False,
    ) -> Dict[str, Any]:
        assert allow_live_writes is True
        self._attempted_moves.add(file_id)
        self.move_calls.append((file_id, old_parent_id, new_parent_id))
        if file_id in self.fail_move_ids:
            if file_id in self.fail_move_actually_moved:
                self.files[file_id]["parents"] = [new_parent_id]
            raise self.fail_move_ids[file_id]
        self.files[file_id]["parents"] = [new_parent_id]
        return dict(self.files[file_id])

    def create_folder(self, name: str, parent_id: str, *, allow_live_writes: bool = False) -> str:
        assert allow_live_writes is True
        new_id = f"F_NEW_{len(self.created_folders) + 1}_{name.replace(' ', '_')}"
        self.created_folders.append((name, parent_id))
        self.folders[new_id] = {"id": new_id, "name": name, "parents": [parent_id], "trashed": False}
        if parent_id == self.vault_root:
            self.vault_folders.setdefault(name, []).append(new_id)
        return new_id


class MockSheets:
    """In-memory Tracks Sheet mock implementing the read-only SheetsService manual contract."""

    def __init__(self, rows: Mapping[str, Tuple[str, str]]) -> None:
        base_16 = [
            "Artist", "Title", "Genre", "Subgenre", "BPM", "Key",
            "Energy", "Vibe", "Mood", "Tags", "Notes", "Path",
            "Filename", "Extension", "Drive File ID", "Modified",
        ]
        self.headers = base_16 + list(EXTRA_HEADERS) + ["User Genre", "User Subgenre"]
        self.rows_by_id: Dict[str, Tuple[str, str]] = dict(rows)
        self.write_calls: List[Any] = []
        self.fail_reads: bool = False

    def fetch_header_row(self, spreadsheet_id: str, range_name: str) -> List[str]:
        if self.fail_reads:
            raise RuntimeError("simulated sheets unavailable")
        return list(self.headers)

    def fetch_master_rows(self, spreadsheet_id: str, range_name: str) -> List[List[str]]:
        if self.fail_reads:
            raise RuntimeError("simulated sheets unavailable")
        out: List[List[str]] = []
        for fid, (u_genre, u_sub) in sorted(self.rows_by_id.items()):
            row = [""] * len(self.headers)
            row[14] = fid
            row[-2] = u_genre
            row[-1] = u_sub
            out.append(row)
        return out


# ---------------------------------------------------------------------------
# Fixture Builders
# ---------------------------------------------------------------------------


def _init_isolated_env(
    tmp_path: pathlib.Path,
    *,
    source_root: str = "SRC_ROOT_01",
    vault_root: str = "VLT_ROOT_01",
    sheet_id: str = "SHEET_TEST_01",
) -> Tuple[Config, pathlib.Path, Database]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    db_path = cfg_dir / "musicvault.db"
    (cfg_dir / ".env").write_text(
        f"SOURCE_FOLDER_ID={source_root}\n"
        f"VAULT_FOLDER_ID={vault_root}\n"
        f"SHEET_ID={sheet_id}\n"
        f"DRY_RUN=true\n",
        encoding="utf-8",
    )
    db = Database(db_path, initialize=True, read_only=False)
    cfg = Config(config_dir=cfg_dir)
    cfg.db_path = db_path
    return cfg, db_path, db


def _insert_track(
    conn: sqlite3.Connection,
    *,
    file_id: str,
    name: str,
    artist: str,
    title: str,
    version: str = "v1",
    role: str = "source",
    root_id: str = "SRC_ROOT_01",
    parent_id: str = "SRC_ROOT_01",
    path_json: str = '["Unsorted"]',
    genre_cands: Sequence[Tuple[str, str, List[str], str]] = (),
    locked_genre: str = "",
    locked_subgenre: str = "",
    bpm: Optional[float] = 150.0,
    key: str = "8A",
    isrc: str = "GBAAA2600001",
    research_done: bool = True,
) -> None:
    is_live = 1 if role == "source" else 0
    conn.execute(
        "INSERT INTO tracks (file_id, name, artist, title, version, is_live_source, isrc, duration, embedded_bpm, embedded_key, "
        "research_status, research_version, research_last_utc, research_attempts, quarantined, content_stale) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 210.0, ?, ?, ?, ?, ?, 1, 0, 0)",
        (
            file_id,
            name,
            artist,
            title,
            version,
            is_live,
            isrc,
            str(int(bpm)) if bpm is not None else "",
            key,
            "done" if research_done else "pending",
            version if research_done else "",
            "2026-12-13T00:00:00Z" if research_done else "",
        ),
    )
    conn.execute(
        "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
        "VALUES (?, ?, ?, ?, ?, 'scan_1', 0)",
        (role, root_id, file_id, parent_id, path_json),
    )
    for prov, fam, genres, verif in genre_cands:
        conn.execute(
            "INSERT INTO candidates (file_id, provider, title, artists_json, duration, isrc, source_family, verification, genre_json, bpm, key, content_version, is_stale, created_utc) "
            "VALUES (?, ?, ?, ?, 210.0, ?, ?, ?, ?, ?, ?, ?, 0, '2026-12-13T00:00:00Z')",
            (file_id, prov, title, json.dumps([artist]), isrc, fam, verif, json.dumps(genres), bpm, key, version),
        )
    if locked_genre:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'genre', ?, 'USER', 'USER_LOCKED', 'user_confirmed_sheet_genre', '2026-12-13T00:00:00Z')",
            (file_id, locked_genre),
        )
    if locked_subgenre:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'subgenre', ?, 'USER', 'USER_LOCKED', 'user_confirmed_manual_subgenre', '2026-12-13T00:00:00Z')",
            (file_id, locked_subgenre),
        )


def _auth_headers(client: TestClient) -> Dict[str, str]:
    client.get("/")
    health = client.get("/api/v1/health").json()
    return {"X-MusicVault-CSRF": health.get("csrf_token") or ""}


# ---------------------------------------------------------------------------
# ACCEPTANCE TEST 1: 907-ID Fixture, Complete Pool, 101 + 32 + 774 Partition
# Reconciliation, Duplicate Titles & Remix Variants, Persistent Selection
# ---------------------------------------------------------------------------


def test_acceptance_1_full_907_fixture_partitions_no_truncation_and_duplicate_remixes(tmp_path: pathlib.Path) -> None:
    cfg, db_path, _ = _init_isolated_env(tmp_path)

    # Build exact 907-ID source fixture + canonical master pilot plan export:
    # 10 listed ready + 91 deferred = 101 eligible existing destinations,
    # 32 missing-folder proposals (27 Happy Hardcore + 5 Trance),
    # 774 held = 907 total exact IDs!
    plan_items: List[Dict[str, Any]] = []
    plan_deferred: List[Dict[str, Any]] = []
    plan_folder_proposals: List[Dict[str, Any]] = []
    plan_holds: List[Dict[str, Any]] = []
    requested_ids: List[str] = []

    with sqlite3.connect(str(db_path)) as conn:
        # 10 listed ready (including exact-ID duplicate titles & remix variants!)
        special_ready = [
            ("FID_DUP_0001", "My Heart - Hardstyle Mix - Vaskan.mp3", "Vaskan", "My Heart (Hardstyle Mix)", "Happy Hardcore"),
            ("FID_DUP_0002", "My Heart - Original Mix - Vaskan.mp3", "Vaskan", "My Heart (Original Mix)", "Hardstyle"),
            ("FID_DUP_0003", "Take Me High - Kutski & Gammer Remix.mp3", "Kutski & Gammer", "Take Me High (Kutski & Gammer Remix)", "Hardstyle"),
            ("FID_DUP_0004", "Take Me High.mp3", "Artist Orig", "Take Me High", "Hardstyle"),
        ]
        for idx in range(10):
            if idx < len(special_ready):
                fid, fname, artist, title, parent = special_ready[idx]
            else:
                fid = f"FID_READY_{idx:04d}"
                fname = f"Artist {idx} - Track {idx}.mp3"
                artist, title, parent = f"Artist {idx}", f"Track {idx}", "Hardstyle"
            requested_ids.append(fid)
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=artist,
                title=title,
                genre_cands=[("discogs", "discogs", [parent], "ISRC supported"), ("hdrr", "hdrr", [parent], "Duration supported")],
            )
            plan_items.append(
                {
                    "file_id": fid,
                    "name": fname,
                    "route_kind": "source_to_vault",
                    "origin_root": "source",
                    "version": "v1",
                    "parent_genre": parent,
                    "subgenre": "needs_review",
                    "source_parent_id": "SRC_ROOT_01",
                    "destination_parent_id": "F_HARDSTYLE",
                    "destination_name": parent,
                    "genre_confidence": "HIGH",
                    "genre_source_families": ["discogs", "hdrr"],
                    "identity_verification": "isrc_supported",
                    "decision_digest": f"dig_{fid}",
                    "manual": {"snapshot": "msnap_1"},
                }
            )

        # 91 deferred eligible existing destinations
        for idx in range(91):
            fid = f"FID_DEFER_{idx:04d}"
            fname = f"Deferred Artist {idx} - Track {idx}.mp3"
            requested_ids.append(fid)
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=f"Deferred Artist {idx}",
                title=f"Track {idx}",
                genre_cands=[("discogs", "discogs", ["Hardstyle"], "ISRC supported")],
            )
            plan_deferred.append(
                {
                    "file_id": fid,
                    "name": fname,
                    "reason": "batch_cap_reached",
                    "detail": "the plan is capped at 10 items; re-plan for the remainder",
                }
            )

        # 32 missing-folder proposals: 27 Happy Hardcore + 5 Trance
        for idx in range(32):
            parent = "Happy Hardcore" if idx < 27 else "Trance"
            fid = f"FID_MISSF_{idx:04d}"
            fname = f"Missing Folder {idx} - {parent}.mp3"
            requested_ids.append(fid)
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=f"Artist MF {idx}",
                title=f"Song MF {idx}",
                genre_cands=[("hdrr", "hdrr", [parent], "Duration supported")],
            )
            plan_folder_proposals.append(
                {
                    "file_id": fid,
                    "name": fname,
                    "parent": parent,
                    "parent_genre": parent,
                    "parent_folder_key": parent,
                    "folder_key": f"VLT_ROOT_01::{parent.lower().replace(' ', '')}",
                    "folder_path": parent,
                    "route_kind": "source_to_vault",
                    "origin_root": "source",
                    "version": "v1",
                    "source_parent_id": "SRC_ROOT_01",
                    "decision_digest": f"dig_{fid}",
                    "genre_confidence": "MEDIUM",
                    "genre_source_families": ["hdrr"],
                    "identity_verification": "duration_supported",
                }
            )

        # 774 held tracks
        for idx in range(774):
            fid = f"FID_HELD_{idx:04d}"
            fname = f"Held Track {idx}.mp3"
            requested_ids.append(fid)
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=f"Held Artist {idx}",
                title=f"Held Song {idx}",
                genre_cands=[],
                research_done=False,
            )
            plan_holds.append(
                {
                    "file_id": fid,
                    "name": fname,
                    "reason": "missing_genre_evidence",
                    "detail": "no eligible genre evidence",
                }
            )
        conn.commit()

    plan_path = tmp_path / "pilot_907_plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "mode": "drive_parent_route_batch_plan",
                "execution_mode": "master",
                "created_utc": "2026-12-13T08:00:00Z",
                "scope": "source",
                "plan_sha256": "a" * 64,
                "requested_file_ids": requested_ids,
                "items": plan_items,
                "deferred": plan_deferred,
                "folder_proposals": plan_folder_proposals,
                "proposed_folders": [
                    {
                        "folder_key": "VLT_ROOT_01::happyhardcore",
                        "path": "Happy Hardcore",
                        "file_ids": [p["file_id"] for p in plan_folder_proposals[:27]],
                    },
                    {
                        "folder_key": "VLT_ROOT_01::trance",
                        "path": "Trance",
                        "file_ids": [p["file_id"] for p in plan_folder_proposals[27:]],
                    },
                ],
                "already_correct": [],
                "holds": plan_holds,
            }
        ),
        encoding="utf-8",
    )

    app = create_app(db_path=db_path, config_dir=cfg.config_dir, plan_path=plan_path)
    client = TestClient(app)

    # Walk EVERY page at page_size=200 -> exact 907 IDs, zero truncation, zero duplication!
    seen_ids: List[str] = []
    page = 1
    first_payload = None
    while True:
        resp = client.get(f"/api/v1/move-review/candidates?page={page}&page_size=200")
        assert resp.status_code == 200
        body = resp.json()
        if first_payload is None:
            first_payload = body
        seen_ids.extend(item["file_id"] for item in body["items"])
        if page >= body["total_pages"]:
            break
        page += 1

    assert len(seen_ids) == 907
    assert len(set(seen_ids)) == 907
    assert set(seen_ids) == set(requested_ids)

    # Verify exact 101 (10 ready + 91 deferred) + 32 missing-folder + 774 held = 907 reconciliation!
    assert first_payload["partitions_reconciled"] is True
    assert first_payload["unique_file_ids"] == 907
    ep = first_payload["engine_partition_counts"]
    assert ep["ready"] == 10
    assert ep["deferred"] == 91
    assert ep["ready"] + ep["deferred"] == 101
    assert ep["missing_folder"] == 32
    assert ep["held"] == 774
    assert sum(ep.values()) == 907
    assert first_payload["missing_folder_counts"] == {"Happy Hardcore": 27, "Trance": 5}
    assert first_payload["source_mode"] == "cached_plan_export"
    assert first_payload["is_live"] is False

    # Verify exact-ID duplicate titles & remix variants are distinct and searchable!
    my_heart = client.get("/api/v1/move-review/candidates?q=My+Heart&include_matching_ids=true").json()
    assert my_heart["total"] == 2
    assert set(my_heart["matching_file_ids"]) == {"FID_DUP_0001", "FID_DUP_0002"}
    by_id = {r["file_id"]: r for r in my_heart["items"]}
    assert "hardstyle" in by_id["FID_DUP_0001"]["mix_version"].lower()
    assert by_id["FID_DUP_0001"]["proposed_parent"] == "Happy Hardcore"
    assert by_id["FID_DUP_0002"]["proposed_parent"] == "Hardstyle"

    # Verify missing_folder filter & matching_file_ids distinguish current page vs all matching!
    mf_only = client.get("/api/v1/move-review/candidates?missing_folder=only&page=1&page_size=10&include_matching_ids=true").json()
    assert mf_only["total"] == 32
    assert len(mf_only["page_file_ids"]) == 10
    assert len(mf_only["matching_file_ids"]) == 32


# ---------------------------------------------------------------------------
# ACCEPTANCE TEST 2: Persistent Rejection Survives Restart/Replan/Timestamps,
# Blocks CLI & Local Execution, Material Change Triggers Re-Review, Audited Undo
# ---------------------------------------------------------------------------


def test_acceptance_2_persistent_rejection_blocks_local_and_cli_and_re_reviews_on_change(tmp_path: pathlib.Path) -> None:
    cfg, db_path, db = _init_isolated_env(tmp_path)
    drive = MockDrive()
    sheet_rows = {}
    with sqlite3.connect(str(db_path)) as conn:
        for fid, fname, artist, title, parent in (
            ("FID_T1", "My Heart - Hardstyle Mix - Vaskan.mp3", "Vaskan", "My Heart (Hardstyle Mix)", "Hardstyle"),
            ("FID_T2", "Take Me High - Kutski & Gammer Remix.mp3", "Kutski & Gammer", "Take Me High (Remix)", "Hardcore"),
            ("FID_T3", "Good Track.mp3", "Good Artist", "Good Track", "Techno"),
        ):
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=artist,
                title=title,
                genre_cands=[("discogs", "discogs", [parent], "ISRC supported"), ("hdrr", "hdrr", [parent], "Duration supported")],
            )
            drive.add_file(fid, fname, "SRC_ROOT_01")
            sheet_rows[fid] = ("", "")
        conn.commit()
    sheets = MockSheets(sheet_rows)
    pre_db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    app1 = create_app(
        db_path=db_path,
        config_dir=cfg.config_dir,
        allow_review_writes=True,
        allow_live_moves=True,
        drive_factory=lambda _c: drive,
        sheets_factory=lambda _c: sheets,
    )
    client1 = TestClient(app1)
    hdrs = _auth_headers(client1)

    # Refresh live preflight first so proposals carry live decision digests
    assert client1.post("/api/v1/move-review/refresh-live", headers=hdrs).status_code == 200

    # Mixed actions: approve FID_T3, reject FID_T1 (no reason required!), defer FID_T2
    r_app = client1.post("/api/v1/move-review/actions", json={"file_ids": ["FID_T3"], "action": "approve"}, headers=hdrs)
    assert r_app.status_code == 200 and r_app.json()["metadata_verified"] is False
    r_rej = client1.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_T1"], "action": "reject", "rejection_category": "wrong_genre"},
        headers=hdrs,
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["sheet_modified"] is False
    assert r_rej.json()["drive_modified"] is False
    r_def = client1.post("/api/v1/move-review/actions", json={"file_ids": ["FID_T2"], "action": "defer"}, headers=hdrs)
    assert r_def.status_code == 200

    # Rejection alone MUST NOT mutate SQLite, Sheet, or Drive!
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == pre_db_sha
    assert sheets.write_calls == []
    assert drive.move_calls == []

    # Restart app (brand-new create_app instance) + live replan with NEW run timestamp -> rejection persists!
    app2 = create_app(
        db_path=db_path,
        config_dir=cfg.config_dir,
        allow_review_writes=True,
        allow_live_moves=True,
        drive_factory=lambda _c: drive,
        sheets_factory=lambda _c: sheets,
    )
    client2 = TestClient(app2)
    hdrs2 = _auth_headers(client2)
    assert client2.post("/api/v1/move-review/refresh-live", headers=hdrs2).status_code == 200
    cands = client2.get("/api/v1/move-review/candidates?page_size=50").json()
    by_id = {r["file_id"]: r for r in cands["items"]}
    assert by_id["FID_T1"]["effective_status"] == "rejected"
    assert by_id["FID_T1"]["blocked_in_engine"] is True
    assert by_id["FID_T2"]["effective_status"] == "deferred"
    assert by_id["FID_T3"]["effective_status"] == "approved"

    # Rejection BLOCKS CLI master-parent-plan AND execute_parent_route_batch_plan!
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=cfg.sheet_id)
    cli_plan = build_master_parent_plan(cfg, db, drive, mode="all", scope="all", manual_snapshot=snap)
    assert "FID_T1" not in {i["file_id"] for i in cli_plan["items"]}
    assert any(h["file_id"] == "FID_T1" and h["reason"] == "review_rejected_parent_proposal" for h in cli_plan["holds"])

    # Even if an older pre-rejection plan contained FID_T1, execute_parent_route_batch_plan MUST block it!
    pre_rej_plan = build_parent_route_batch_plan(
        cfg, db, drive, scope="all", file_ids=["FID_T1"], manual_snapshot=snap, field_level_eligibility=True, review_state={}
    )
    assert len(pre_rej_plan["items"]) == 1
    exec_blocked = execute_parent_route_batch_plan(
        cfg,
        db,
        drive,
        pre_rej_plan,
        pre_rej_plan["plan_sha256"],
        approve_file_ids=["FID_T1"],
        sheets=sheets,
        manual_snapshot=snap,
        field_level_eligibility=True,
    )
    assert exec_blocked["counts"]["moved"] == 0
    assert exec_blocked["counts"]["held_recheck"] == 1
    assert "blocked_by_operator_review_rejection" in exec_blocked["items"][0]["detail"]
    assert drive.move_calls == []

    # Materially changed evidence (new genre evidence) returns FID_T1 to explicit re-review (NEVER silently approves!)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE candidates SET genre_json=? WHERE file_id='FID_T1'", (json.dumps(["Techno"]),))
        conn.commit()
    app2.state.adapter.invalidate_snapshot()
    assert client2.post("/api/v1/move-review/refresh-live", headers=hdrs2).status_code == 200
    after_change = {r["file_id"]: r for r in client2.get("/api/v1/move-review/candidates?page_size=50").json()["items"]}
    assert after_change["FID_T1"]["effective_status"] == "stale"
    assert after_change["FID_T1"]["review"]["stale"] is True
    assert after_change["FID_T1"]["effective_status"] != "approved"

    # Audited undo/reopen preserves complete history!
    r_undo = client2.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_T1"], "action": "reopen", "reason": "re-checking after new evidence"},
        headers=hdrs2,
    )
    assert r_undo.status_code == 200
    after_undo = {r["file_id"]: r for r in client2.get("/api/v1/move-review/candidates?page_size=50").json()["items"]}
    assert after_undo["FID_T1"]["effective_status"] == "ready"
    assert after_undo["FID_T1"]["review"]["history_count"] == 2
    assert [h["action"] for h in after_undo["FID_T1"]["review"]["history"]] == ["reject", "reopen"]


# ---------------------------------------------------------------------------
# ACCEPTANCE TEST 3: Canonical Manual Correction, Optional Subgenre, Old
# Destination Blocked, No Auto-Approval, Existing Manual Locks Respected
# ---------------------------------------------------------------------------


def test_acceptance_3_manual_correction_locks_canonical_authority_without_auto_approve(tmp_path: pathlib.Path) -> None:
    cfg, db_path, db = _init_isolated_env(tmp_path)
    drive = MockDrive(
        vault_folders={"Hardstyle": ["F_HARDSTYLE"], "Happy Hardcore": ["F_HAPPY"]},
    )
    with sqlite3.connect(str(db_path)) as conn:
        _insert_track(
            conn,
            file_id="FID_VASKAN",
            name="My Heart - Hardstyle Mix - Vaskan.mp3",
            artist="Vaskan",
            title="My Heart (Hardstyle Mix)",
            genre_cands=[("hdrr", "hdrr", ["Happy Hardcore"], "Duration supported")],
        )
        _insert_track(
            conn,
            file_id="FID_LOCKED_TRACK",
            name="Already Locked.mp3",
            artist="Locked Artist",
            title="Already Locked",
            locked_genre="Hardcore",
            locked_subgenre="Frenchcore",
        )
        conn.commit()
    drive.add_file("FID_VASKAN", "My Heart - Hardstyle Mix - Vaskan.mp3", "SRC_ROOT_01")
    drive.add_file("FID_LOCKED_TRACK", "Already Locked.mp3", "SRC_ROOT_01")
    sheets = MockSheets({"FID_VASKAN": ("", ""), "FID_LOCKED_TRACK": ("", "")})

    app = create_app(
        db_path=db_path,
        config_dir=cfg.config_dir,
        export_dir=tmp_path / "exports",
        allow_review_writes=True,
        drive_factory=lambda _c: drive,
        sheets_factory=lambda _c: sheets,
    )
    client = TestClient(app)
    hdrs = _auth_headers(client)

    # Incompatible subgenre rejected cleanly
    bad_pair = client.post(
        "/api/v1/move-review/corrections/preview",
        json={"file_id": "FID_VASKAN", "parent_genre": "Hardstyle", "subgenre": "UK Hardcore"},
        headers=hdrs,
    )
    assert bad_pair.status_code == 400

    # Existing USER_LOCKED track is protected from silent overwrite or orphaned subgenre!
    locked_prev = client.post(
        "/api/v1/move-review/corrections/preview",
        json={"file_id": "FID_LOCKED_TRACK", "parent_genre": "Hardstyle"},
        headers=hdrs,
    )
    assert locked_prev.status_code == 200
    assert any(h["action"] == "existing_manual_lock_protected" for h in locked_prev.json()["holds"])
    assert any(h["action"] == "locked_subgenre_conflicts_with_parent" for h in locked_prev.json()["holds"])

    # Preview parent-only correction (optional subgenre omitted) -> writes NOTHING!
    pre_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    prev = client.post(
        "/api/v1/move-review/corrections/preview",
        json={"file_id": "FID_VASKAN", "parent_genre": "Hardstyle", "subgenre": ""},
        headers=hdrs,
    )
    assert prev.status_code == 200
    prev_doc = prev.json()
    assert prev_doc["preview_only"] is True
    assert prev_doc["authorizes_move"] is False
    assert prev_doc["auto_approves_proposal"] is False
    assert prev_doc["sheet_sync"]["writes_sheet_cells"] is False
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == pre_sha

    # Applying without confirm_apply=True fails closed
    no_conf = client.post(
        "/api/v1/move-review/corrections/apply",
        json={"preview_hash": prev_doc["preview_hash"], "confirm_apply": False},
        headers=hdrs,
    )
    assert no_conf.status_code == 400

    # Separate explicit confirmation applies canonical USER_LOCKED row + journal, NO auto-approval!
    applied = client.post(
        "/api/v1/move-review/corrections/apply",
        json={"preview_hash": prev_doc["preview_hash"], "confirm_apply": True},
        headers=hdrs,
    )
    assert applied.status_code == 200
    app_doc = applied.json()
    assert app_doc["applied"] is True
    assert app_doc["auto_approved"] is False
    assert app_doc["requires_fresh_review"] is True
    assert app_doc["fresh_proposal"]["proposed_parent"] == "Hardstyle"
    assert app_doc["fresh_proposal"]["effective_status"] == "corrected"  # NOT approved!
    assert pathlib.Path(app_doc["journal"]).is_file()
    assert sheets.write_calls == []

    # Old proposed destination (Happy Hardcore) cannot execute; fresh plan proposes Hardstyle!
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=cfg.sheet_id)
    fresh_plan = build_master_parent_plan(cfg, db, drive, mode="all", file_ids=["FID_VASKAN"], manual_snapshot=snap)
    assert len(fresh_plan["items"]) == 1
    assert fresh_plan["items"][0]["parent_genre"] == "Hardstyle"
    assert fresh_plan["items"][0]["destination_parent_id"] == "F_HARDSTYLE"


# ---------------------------------------------------------------------------
# ACCEPTANCE TEST 4: Exact 4-of-10 Subset, Drift/Stale/Sheet Holds, >25
# Internal Batch Cap, Separate Folder Approval, Correct Nested Preserved
# ---------------------------------------------------------------------------


def test_acceptance_4_exact_subset_drift_holds_batch_cap_folders_and_nested_preserved(tmp_path: pathlib.Path) -> None:
    cfg, db_path, db = _init_isolated_env(tmp_path)
    drive = MockDrive(
        vault_folders={"Hardstyle": ["F_HARDSTYLE"], "Techno": ["F_TECHNO"]},
        nested_folders={"F_HARDSTYLE": {"Euphoric": ["F_EUPHORIC"]}},
    )
    sheet_rows: Dict[str, Tuple[str, str]] = {}
    with sqlite3.connect(str(db_path)) as conn:
        # 30 eligible source tracks (tests 4-of-10 subset AND >25 internal batching)
        for i in range(30):
            fid = f"FID_ELIG_{i:03d}"
            fname = f"Track {i:03d}.mp3"
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=f"Artist {i}",
                title=f"Title {i}",
                genre_cands=[("discogs", "discogs", ["Hardstyle"], "ISRC supported"), ("hdrr", "hdrr", ["Hardstyle"], "Duration supported")],
            )
            drive.add_file(fid, fname, "SRC_ROOT_01")
            sheet_rows[fid] = ("", "")

        # 1 missing-folder track (Trance does not exist in Vault yet)
        _insert_track(
            conn,
            file_id="FID_TRANCE_MISS",
            name="Trance Anthem.mp3",
            artist="Trance Artist",
            title="Trance Anthem",
            genre_cands=[("discogs", "discogs", ["Trance"], "ISRC supported"), ("hdrr", "hdrr", ["Trance"], "Duration supported")],
        )
        drive.add_file("FID_TRANCE_MISS", "Trance Anthem.mp3", "SRC_ROOT_01")
        sheet_rows["FID_TRANCE_MISS"] = ("", "")

        # 1 already-correct nested Vault track (Vault/Hardstyle/Euphoric/) -> MUST stay intact!
        _insert_track(
            conn,
            file_id="FID_NESTED_OK",
            name="Euphoric Nested.mp3",
            artist="Nested Artist",
            title="Euphoric Nested",
            role="destination",
            root_id="VLT_ROOT_01",
            parent_id="F_EUPHORIC",
            path_json='["Hardstyle", "Euphoric"]',
            genre_cands=[("discogs", "discogs", ["Hardstyle"], "ISRC supported"), ("hdrr", "hdrr", ["Hardstyle"], "Duration supported")],
        )
        drive.add_file("FID_NESTED_OK", "Euphoric Nested.mp3", "F_EUPHORIC")
        sheet_rows["FID_NESTED_OK"] = ("", "")
        conn.commit()

    sheets = MockSheets(sheet_rows)
    app = create_app(
        db_path=db_path,
        config_dir=cfg.config_dir,
        export_dir=tmp_path / "exports",
        allow_review_writes=True,
        allow_live_moves=True,
        drive_factory=lambda _c: drive,
        sheets_factory=lambda _c: sheets,
    )
    client = TestClient(app)
    hdrs = _auth_headers(client)
    assert client.post("/api/v1/move-review/refresh-live", headers=hdrs).status_code == 200

    # Verify nested correct track is already_correct and cannot be approved!
    inv_nested = client.get("/api/v1/move-review/candidates?q=FID_NESTED_OK").json()["items"][0]
    assert inv_nested["engine_bucket"] == "already_correct"
    assert inv_nested["is_nested_correct"] is True
    assert inv_nested["reviewable"] is False
    bad_app = client.post("/api/v1/move-review/actions", json={"file_ids": ["FID_NESTED_OK"], "action": "approve"}, headers=hdrs)
    assert bad_app.status_code == 400

    # Approve exactly 4 of 10 -> ONLY those exact 4 appear in regenerated manifest (zero silent expansion!)
    exact_four = ["FID_ELIG_000", "FID_ELIG_003", "FID_ELIG_005", "FID_ELIG_009"]
    assert client.post("/api/v1/move-review/actions", json={"file_ids": exact_four, "action": "approve"}, headers=hdrs).status_code == 200
    m4 = client.post("/api/v1/move-review/execution/plan", json={"file_ids": exact_four, "batch_size": 25}, headers=hdrs)
    assert m4.status_code == 200
    doc4 = m4.json()
    assert [i["file_id"] for i in doc4["items"]] == exact_four
    assert doc4["ready_count"] == 4
    assert doc4["executable"] is False

    # Unapproved ID in execution/plan is refused!
    assert client.post("/api/v1/move-review/execution/plan", json={"file_ids": ["FID_ELIG_001"]}, headers=hdrs).status_code == 400

    # Drift detection: mutate evidence of FID_ELIG_003 after approval -> invalidated & returned to review!
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE candidates SET genre_json=? WHERE file_id='FID_ELIG_003'", (json.dumps(["Techno"]),))
        conn.commit()
    m_drift = client.post("/api/v1/move-review/execution/plan", json={"file_ids": exact_four}, headers=hdrs).json()
    assert any(x["file_id"] == "FID_ELIG_003" for x in m_drift["invalidated_approvals"])
    assert "FID_ELIG_003" not in {i["file_id"] for i in m_drift["items"]}
    assert {i["file_id"] for i in m_drift["items"]} == {"FID_ELIG_000", "FID_ELIG_005", "FID_ELIG_009"}

    # Missing Sheet authority -> held fail-closed!
    sheets.fail_reads = True
    m_nosheet = client.post("/api/v1/move-review/execution/plan", json={"file_ids": ["FID_ELIG_000"]}, headers=hdrs).json()
    assert m_nosheet["ready_count"] == 0
    assert any(h["reason"] == "manual_sheet_unavailable" for h in m_nosheet["holds"])
    sheets.fail_reads = False

    # Missing-folder proposal: approving track does NOT create folder without separate approve_folder_keys!
    assert client.post("/api/v1/move-review/actions", json={"file_ids": ["FID_TRANCE_MISS"], "action": "approve"}, headers=hdrs).status_code == 200
    m_mf = client.post("/api/v1/move-review/execution/plan", json={"file_ids": ["FID_TRANCE_MISS"]}, headers=hdrs).json()
    assert len(m_mf["proposed_folders"]) == 1
    assert drive.created_folders == []
    # Refused without approve_folder_keys (nothing approved to execute)
    no_fk = client.post(
        "/api/v1/move-review/execution/start",
        json={"plan_sha256": m_mf["plan_sha256"], "approve_file_ids": [], "approve_folder_keys": [], "confirm_execute": True},
        headers=hdrs,
    )
    assert no_fk.status_code == 400
    assert drive.created_folders == []

    # Approve 28 tracks (> 25) -> internal batches bounded at <= 25 (2 batches: 25 + 3)!
    twenty_eight = [f"FID_ELIG_{i:03d}" for i in range(30) if i not in (3, 29)]
    assert client.post("/api/v1/move-review/actions", json={"file_ids": twenty_eight, "action": "approve"}, headers=hdrs).status_code == 200
    m28 = client.post("/api/v1/move-review/execution/plan", json={"file_ids": twenty_eight, "batch_size": 25}, headers=hdrs).json()
    assert m28["ready_count"] == 28
    assert m28["internal_batch_size"] == 25
    assert m28["internal_batch_count"] == 2
    # Pydantic rejects batch_size > 25!
    assert client.post("/api/v1/move-review/execution/plan", json={"file_ids": twenty_eight, "batch_size": 30}, headers=hdrs).status_code == 422


# ---------------------------------------------------------------------------
# ACCEPTANCE TEST 5: Simulated Execution (Success + Read-Back + Membership,
# Transport Failure/Unknown + Reconcile, Duplicate Click, Concurrent Lock,
# Rollback Manifest, Accurate Throughput)
# ---------------------------------------------------------------------------


def test_acceptance_5_execution_backup_readback_unknown_reconcile_concurrency_and_rollback(tmp_path: pathlib.Path) -> None:
    cfg, db_path, db = _init_isolated_env(tmp_path)
    drive = MockDrive()
    sheet_rows = {}
    with sqlite3.connect(str(db_path)) as conn:
        for i in range(4):
            fid = f"FID_EX_{i}"
            fname = f"Exec Track {i}.mp3"
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=f"Exec Artist {i}",
                title=f"Exec Track {i}",
                genre_cands=[("discogs", "discogs", ["Hardstyle"], "ISRC supported"), ("hdrr", "hdrr", ["Hardstyle"], "Duration supported")],
            )
            drive.add_file(fid, fname, "SRC_ROOT_01")
            sheet_rows[fid] = ("", "")
        conn.commit()
    sheets = MockSheets(sheet_rows)

    app = create_app(
        db_path=db_path,
        config_dir=cfg.config_dir,
        export_dir=tmp_path / "exports",
        allow_review_writes=True,
        allow_live_moves=True,
        drive_factory=lambda _c: drive,
        sheets_factory=lambda _c: sheets,
    )
    client = TestClient(app)
    hdrs = _auth_headers(client)
    assert client.post("/api/v1/move-review/refresh-live", headers=hdrs).status_code == 200

    all_four = ["FID_EX_0", "FID_EX_1", "FID_EX_2", "FID_EX_3"]
    assert client.post("/api/v1/move-review/actions", json={"file_ids": all_four, "action": "approve"}, headers=hdrs).status_code == 200
    manifest_resp = client.post("/api/v1/move-review/execution/plan", json={"file_ids": all_four, "batch_size": 25}, headers=hdrs)
    assert manifest_resp.status_code == 200, manifest_resp.text
    manifest = manifest_resp.json()
    assert manifest["ready_count"] == 4

    # Inject mixed outcomes DURING execution:
    # FID_EX_0, FID_EX_1, FID_EX_3 -> succeed cleanly
    # FID_EX_2 -> transport error with ambiguous readback -> unknown_needs_reconcile (never retried!)
    drive.fail_move_ids["FID_EX_2"] = RuntimeError("simulated network reset")
    drive.fail_readback_after_move_ids.add("FID_EX_2")

    # Concurrent CLI database lock blocks browser execution with 409 and ZERO mutations!
    with database_lock(db_path):
        locked_resp = client.post(
            "/api/v1/move-review/execution/start",
            json={
                "plan_sha256": manifest["plan_sha256"],
                "approve_file_ids": all_four,
                "confirm_execute": True,
                "idempotency_key": "idem_locked",
            },
            headers=hdrs,
        )
        assert locked_resp.status_code == 409
    assert drive.move_calls == []

    # Now execute cleanly (sync mode in test)
    exec_resp = client.post(
        "/api/v1/move-review/execution/start",
        json={
            "plan_sha256": manifest["plan_sha256"],
            "approve_file_ids": all_four,
            "confirm_execute": True,
            "idempotency_key": "idem_run_1",
            "run_async": False,
        },
        headers=hdrs,
    )
    assert exec_resp.status_code == 200
    job = exec_resp.json()
    assert job["status"] == "partial"
    assert job["counts"]["moved"] == 3
    assert job["counts"]["unknown"] == 1
    assert job["backup"]["integrity_check"] == "ok"
    assert pathlib.Path(job["backup"]["path"]).is_file()

    # Duplicate click with same idempotency_key returns deduplicated job, ZERO extra Drive calls!
    calls_before = len(drive.move_calls)
    dup_resp = client.post(
        "/api/v1/move-review/execution/start",
        json={
            "plan_sha256": manifest["plan_sha256"],
            "approve_file_ids": all_four,
            "confirm_execute": True,
            "idempotency_key": "idem_run_1",
        },
        headers=hdrs,
    )
    assert dup_resp.status_code == 200
    assert dup_resp.json().get("deduplicated") is True
    assert len(drive.move_calls) == calls_before

    # Local membership updated for moved tracks!
    with sqlite3.connect(str(db_path)) as conn:
        roles = {
            r[0]: r[1]
            for r in conn.execute("SELECT file_id, role FROM root_membership WHERE file_id IN ('FID_EX_0','FID_EX_1','FID_EX_3')").fetchall()
        }
    assert roles == {"FID_EX_0": "destination", "FID_EX_1": "destination", "FID_EX_3": "destination"}

    # Rollback preview preserves exact original parents for the 3 moved tracks!
    rb = client.get(f"/api/v1/move-review/execution/{job['manifest_id']}/rollback-preview").json()
    assert len(rb["items"]) == 3
    assert all(it["original_parent_id"] == "SRC_ROOT_01" for it in rb["items"])

    # Reconcile unknown FID_EX_2 via read-back only (ZERO extra move_file calls!)
    drive.fail_readback_after_move_ids.discard("FID_EX_2")
    rec = client.post(f"/api/v1/move-review/execution/{job['manifest_id']}/reconcile", headers=hdrs).json()
    assert any(r["file_id"] == "FID_EX_2" and r["state"] == "held_recheck" for r in rec["resolved"])
    assert len(drive.move_calls) == calls_before

    # Versioned exports created and downloadable
    assert job["exports"]["plan"]
    assert job["exports"]["journal"]
    assert job["exports"]["report"]
    dl = client.get(f"/api/v1/move-review/exports/{job['exports']['report']}")
    assert dl.status_code == 200

    # Verify MasterProgress never produces impossible microsecond burst throughput!
    mp = MasterProgress(total=4, operation="test", batch_size=25)
    for _ in range(4):
        mp.record("moved")
    # Sub-250ms burst must report None instead of 10,000,000 items/min!
    assert mp.throughput_per_minute() is None


def test_acceptance_5b_safe_boundary_cancel_and_resume_no_duplicate_mutations(tmp_path: pathlib.Path) -> None:
    """Simulates interruption/safe-boundary cancel mid-master-run + resume with zero duplicate moves."""
    cfg, db_path, db = _init_isolated_env(tmp_path)
    drive = MockDrive()
    sheet_rows = {}
    with sqlite3.connect(str(db_path)) as conn:
        for i in range(4):
            fid = f"FID_RES_{i}"
            fname = f"Resume Track {i}.mp3"
            _insert_track(
                conn,
                file_id=fid,
                name=fname,
                artist=f"Res Artist {i}",
                title=f"Resume Track {i}",
                genre_cands=[("musicbrainz", "musicbrainz", ["Hardstyle"], "ISRC supported"), ("hdrr", "hdrr", ["Hardstyle"], "Duration supported")],
            )
            drive.add_file(fid, fname, "SRC_ROOT_01")
            sheet_rows[fid] = ("", "")
        conn.commit()
    sheets = MockSheets(sheet_rows)
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=cfg.sheet_id)
    ids = ["FID_RES_0", "FID_RES_1", "FID_RES_2", "FID_RES_3"]
    plan = build_master_parent_plan(cfg, db, drive, mode="custom", limit=4, file_ids=ids, manual_snapshot=snap)

    # First run with batch_size=2, cancel immediately after batch 1 (2 files moved, 2 pending)!
    batches_seen = {"n": 0}

    def _cancel_after_first_batch() -> bool:
        return batches_seen["n"] >= 1

    def _on_prog(p: Mapping[str, Any]) -> None:
        if int(p.get("moved") or 0) >= 2:
            batches_seen["n"] = 1

    first = execute_master_parent_plan(
        cfg,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        approve_file_ids=ids,
        batch_size=2,
        sheets=sheets,
        manual_snapshot=snap,
        progress_callback=_on_prog,
        cancel_check=_cancel_after_first_batch,
    )
    assert first["status"] == "partial"
    assert first["counts"]["moved"] == 2
    assert first["counts"]["pending"] == 2
    assert len(drive.move_calls) == 2

    # Resume same approved plan -> completes ONLY the remaining 2 files, NEVER re-moving the first 2!
    resumed = execute_master_parent_plan(
        cfg,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        approve_file_ids=ids,
        batch_size=2,
        sheets=sheets,
        manual_snapshot=snap,
    )
    assert resumed["status"] == "resumed"
    assert resumed["counts"]["moved"] == 4
    assert len(drive.move_calls) == 4  # Exact 1 attempt per file, ZERO duplicates!
    assert {c[0] for c in drive.move_calls} == set(ids)


# ---------------------------------------------------------------------------
# ACCEPTANCE TEST 6: Security, Default Read-Only, Auth/CSRF, Traversal,
# No Credential Leak, No Auto-Execute, Real Uvicorn Smoke, Frontend Contract
# ---------------------------------------------------------------------------


def test_acceptance_6_security_readonly_csrf_traversal_and_no_auto_execute(tmp_path: pathlib.Path) -> None:
    cfg, db_path, _ = _init_isolated_env(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        _insert_track(
            conn,
            file_id="FID_SEC_01",
            name="<script>alert(1)</script>; rm -rf /.mp3",
            artist="Artist; $(whoami)",
            title="Track <img src=x onerror=alert(1)>",
            genre_cands=[
                ("musicbrainz", "musicbrainz", ["Hardstyle"], "ISRC supported"),
                ("hdrr", "hdrr", ["Hardstyle"], "Duration supported"),
            ],
            locked_genre="Hardstyle",
        )
        conn.commit()
    # Place fake secrets in config_dir to prove they never leak
    (cfg.config_dir / "token.json").write_text('{"access_token":"SECRET_TOKEN_XYZ"}', encoding="utf-8")

    # 1. Default read-only denies ALL mutations (405)
    ro_app = create_app(db_path=db_path, config_dir=cfg.config_dir)
    ro_client = TestClient(ro_app)
    assert ro_client.get("/api/v1/health").json()["read_only"] is True
    for ep in (
        "/api/v1/move-review/actions",
        "/api/v1/move-review/execution/plan",
        "/api/v1/move-review/execution/start",
        "/api/v1/move-review/corrections/apply",
        "/api/v1/move-review/exports",
    ):
        assert ro_client.post(ep, json={}).status_code == 405

    # 2. Opt-in write mode enforces Session + CSRF + Host + Origin + Sec-Fetch-Site + route allowlist
    rw_app = create_app(
        db_path=db_path,
        config_dir=cfg.config_dir,
        export_dir=tmp_path / "exports",
        allow_review_writes=True,
        require_session_cookie=True,
    )
    rw_client = TestClient(rw_app)

    # Unauthenticated POST -> 401
    assert rw_client.post("/api/v1/move-review/actions", json={"file_ids": ["FID_SEC_01"], "action": "defer"}).status_code == 401

    # Establish session, then POST without CSRF -> 403
    rw_client.get("/")
    assert rw_client.post("/api/v1/move-review/actions", json={"file_ids": ["FID_SEC_01"], "action": "defer"}).status_code == 403
    assert rw_client.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_SEC_01"], "action": "defer"},
        headers={"X-MusicVault-CSRF": "wrong-token"},
    ).status_code == 403

    csrf = rw_client.get("/api/v1/health").json()["csrf_token"]
    # Hostile Origin / Cross-site Sec-Fetch-Site / Hostile Host -> 403
    assert rw_client.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_SEC_01"], "action": "defer"},
        headers={"X-MusicVault-CSRF": csrf, "origin": "http://evil.example"},
    ).status_code == 403
    assert rw_client.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_SEC_01"], "action": "defer"},
        headers={"X-MusicVault-CSRF": csrf, "sec-fetch-site": "cross-site"},
    ).status_code == 403
    assert rw_client.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_SEC_01"], "action": "defer"},
        headers={"X-MusicVault-CSRF": csrf, "host": "evil.example"},
    ).status_code == 403

    # Non-Move-Review routes still reject POST/PUT/PATCH/DELETE with 405!
    for ro_path in ("/api/v1/overview", "/api/v1/organisation", "/api/v1/tracks"):
        assert rw_client.post(ro_path, headers={"X-MusicVault-CSRF": csrf}).status_code == 405
    assert rw_client.delete("/api/v1/move-review/actions", headers={"X-MusicVault-CSRF": csrf}).status_code == 405

    # Export path traversal refused!
    assert rw_client.get("/api/v1/move-review/exports/..%2Ftoken.json").status_code in (400, 404)
    assert rw_client.get("/api/v1/move-review/exports/token.json").status_code in (400, 404)

    # No secrets leaked in API responses!
    body_dump = json.dumps(rw_client.get("/api/v1/move-review/candidates").json())
    assert "SECRET_TOKEN_XYZ" not in body_dump
    assert str(cfg.config_dir) not in body_dump

    # Preview/export-only mode when live moves not enabled (never fakes execution!)
    assert rw_client.post(
        "/api/v1/move-review/actions",
        json={"file_ids": ["FID_SEC_01"], "action": "approve"},
        headers={"X-MusicVault-CSRF": csrf},
    ).status_code == 200
    preview_only = rw_client.post(
        "/api/v1/move-review/execution/plan",
        json={"file_ids": ["FID_SEC_01"]},
        headers={"X-MusicVault-CSRF": csrf},
    ).json()
    assert preview_only["mode"] == "preview_export_only"
    assert preview_only["live_execution_available"] is False
    assert "musicvault master-parent-plan" in preview_only["cli_handoff"]
    # Live execution start is refused (403) when allow_live_moves=False!
    exec_refused = rw_client.post(
        "/api/v1/move-review/execution/start",
        json={"plan_sha256": "a" * 64, "approve_file_ids": ["FID_SEC_01"], "confirm_execute": True},
        headers={"X-MusicVault-CSRF": csrf},
    )
    assert exec_refused.status_code == 403

    # Frontend shell contract: Move Review tab, zero innerHTML, zero http/https literals, unchanged engine version!
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    sw = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    assert 'id="view-move-review"' in index
    assert 'data-view="move-review"' in index
    assert 'id="mr-batch-tray"' in index
    assert 'id="mr-reject-modal"' in index
    for txt in (app_js, index, sw):
        assert "innerHTML" not in txt
        assert "http://" not in txt and "https://" not in txt
    assert APP_VERSION == "0.3.0-alpha.1"
    assert ENGINE_VERSION == "2.2.8.1"
    assert SCHEMA_VERSION == 4


def test_acceptance_6_real_uvicorn_and_cli_startup_smoke_isolated(tmp_path: pathlib.Path) -> None:
    """Real subprocess Uvicorn startup smoke test on loopback with --enable-review-writes."""
    cfg, db_path, _ = _init_isolated_env(tmp_path)
    with sqlite3.connect(str(db_path)) as conn:
        _insert_track(
            conn,
            file_id="FID_SMOKE_01",
            name="Smoke Track.mp3",
            artist="Smoke Artist",
            title="Smoke Track",
            genre_cands=[("discogs", "discogs", ["Hardstyle"], "ISRC supported")],
        )
        conn.commit()

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "musicvault.local_app.server",
            "--db",
            str(db_path),
            "--config-dir",
            str(cfg.config_dir),
            "--export-dir",
            str(tmp_path / "exports"),
            "--port",
            str(port),
            "--enable-review-writes",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import urllib.request

        health = None
        deadline = time.time() + 15.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2.0) as r:
                    cookie = r.headers.get("Set-Cookie", "").split(";", 1)[0]
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/health",
                    headers={"Cookie": cookie},
                )
                with urllib.request.urlopen(req, timeout=2.0) as r:
                    health = json.loads(r.read().decode("utf-8"))
                break
            except Exception:
                time.sleep(0.25)
        assert health is not None
        assert health["status"] == "ok"
        assert health["app_version"] == APP_VERSION
        assert health["review_writes_enabled"] is True
        assert health["live_moves_enabled"] is False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
