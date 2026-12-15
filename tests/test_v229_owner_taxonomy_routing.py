"""v2.2.9 RC3 follow-up — owner organisation taxonomy routing candidate tests.

Covers:
1. Opt-in owner taxonomy policy (`default` vs `hardstyle_happy_hardcore`), exact whole-label
   aliases (`Happy Hardcore`, `UK Hardcore`) normalised via `norm()`, zero substring matching,
   alias agreement (not disagreement), separation of musical classification & raw provider
   evidence from physical Vault path `Hardstyle/Happy Hardcore`.
2. Strict live nested folder resolution: unique `Hardstyle` direct child of Vault, unique
   non-trashed `Happy Hardcore` direct child of `Hardstyle`, complete listings, non-overlapping
   ancestry; fail-closed holds on root-only, wrong-parent `Hardcore/Happy Hardcore`, missing,
   ambiguous, incomplete, or trashed/reparented destinations.
3. Shared planner + executor parity (`parent_route_batch` and `master_parent`): source -> nested
   Vault, wrong Vault parent -> nested Vault, already-correct direct & descendant no-ops (no
   flattening), digest binding across policy/path/ancestry, stale Sheet, readback/unknown
   transport (1 attempt, reconcile, never retry), journal-bound rollback, licensing gate,
   no re-execution of already-moved IDs, and unchanged ordinary routes (`Hardstyle`, `Techno`,
   `Trance`, `Hardcore`).
4. Narrow exact-ID parent confirmation (`manual-parent-confirm`) and allowlisted
   `manual-classify --file-id` workflow (e.g. `Hardstyle -> Techno` without touching other
   pending manual Sheet selections or provider evidence).
5. Read-only legacy `Hardcore/Happy Hardcore` folder audit (zero relocations).
6. Real per-ID planner progress/heartbeat counters (non-fabricated) and real CLI entrypoint smoke.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from musicvault.config import Config
from musicvault.core.manual_classify import (
    apply_manual_classification,
    apply_manual_parent_confirmation,
    plan_manual_classification,
    plan_manual_parent_confirmation,
)
from musicvault.core.manual_state import build_manual_snapshot, snapshot_record
from musicvault.core.master_parent import (
    build_master_parent_plan,
    build_master_parent_rollback,
    execute_master_parent_plan,
    execute_master_parent_rollback,
)
from musicvault.core.owner_taxonomy import (
    CANONICAL_ORG_PATH,
    OWNER_TAXONOMY_POLICY_VERSION,
    POLICY_DEFAULT,
    POLICY_HARDSTYLE_HAPPY_HARDCORE,
    aliases_agree_happy_hardcore,
    is_exact_happy_hardcore_alias,
    normalize_owner_taxonomy_policy,
    resolve_organisation_route,
)
from musicvault.core.parent_route_batch import (
    build_batch_rollback_plan,
    build_parent_route_batch_plan,
    execute_batch_rollback_plan,
    execute_parent_route_batch_plan,
)
from musicvault.core.routing import assess_route, explain_route
from musicvault.core.inventory import scan_root
from musicvault.core.vault_folders import audit_legacy_nested_folder
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import validate_and_index_tracks_sheet

SRC_ROOT = "SRC_UNSORTED_ROOT"
VAULT_ROOT = "VAULT_ROOT_FOLDER"
FOLDER_HARDSTYLE = "V_HARDSTYLE_ID"
FOLDER_HH_UNDER_HS = "V_HS_HAPPY_HARDCORE_ID"
FOLDER_HH_SUB = "V_HS_HH_SUB_2026_ID"
FOLDER_HARDCORE = "V_HARDCORE_ID"
FOLDER_LEGACY_HH = "V_HC_LEGACY_HH_ID"
FOLDER_ROOT_HH = "V_ROOT_HAPPY_HARDCORE_ID"
FOLDER_TECHNO = "V_TECHNO_ID"
FOLDER_TRANCE = "V_TRANCE_ID"


class FakeNestedDrive:
    """In-memory fake Google Drive with exact folder tree, ancestry, and failure injection."""

    def __init__(self) -> None:
        self.folders: Dict[str, Dict[str, Any]] = {
            SRC_ROOT: {"id": SRC_ROOT, "name": "Unsorted", "parents": [], "trashed": False},
            VAULT_ROOT: {"id": VAULT_ROOT, "name": "Music Vault", "parents": [], "trashed": False},
            FOLDER_HARDSTYLE: {"id": FOLDER_HARDSTYLE, "name": "Hardstyle", "parents": [VAULT_ROOT], "trashed": False},
            FOLDER_HH_UNDER_HS: {
                "id": FOLDER_HH_UNDER_HS,
                "name": "Happy Hardcore",
                "parents": [FOLDER_HARDSTYLE],
                "trashed": False,
            },
            FOLDER_HH_SUB: {
                "id": FOLDER_HH_SUB,
                "name": "2026 Sets",
                "parents": [FOLDER_HH_UNDER_HS],
                "trashed": False,
            },
            FOLDER_HARDCORE: {"id": FOLDER_HARDCORE, "name": "Hardcore", "parents": [VAULT_ROOT], "trashed": False},
            FOLDER_LEGACY_HH: {
                "id": FOLDER_LEGACY_HH,
                "name": "Happy Hardcore",
                "parents": [FOLDER_HARDCORE],
                "trashed": False,
            },
            FOLDER_TECHNO: {"id": FOLDER_TECHNO, "name": "Techno", "parents": [VAULT_ROOT], "trashed": False},
            FOLDER_TRANCE: {"id": FOLDER_TRANCE, "name": "Trance", "parents": [VAULT_ROOT], "trashed": False},
        }
        self.files: Dict[str, Dict[str, Any]] = {}
        self.moves: List[Dict[str, Any]] = []
        self.fail_children_for: set = set()
        self.fail_move_unknown_for: set = set()
        self.fail_move_apply_but_raise_for: set = set()
        self.created_folders: List[Dict[str, Any]] = []

    def add_folder(self, fid: str, name: str, parent_id: str, *, trashed: bool = False) -> None:
        self.folders[fid] = {"id": fid, "name": name, "parents": [parent_id], "trashed": trashed}

    def add_file(self, fid: str, name: str, parent_id: str, *, md5: str = "abc123", size: int = 1024) -> None:
        self.files[fid] = {
            "id": fid,
            "name": name,
            "parents": [parent_id],
            "trashed": False,
            "md5Checksum": md5,
            "size": str(size),
            "mimeType": "audio/wav",
        }

    def get_children_folders(self, parent_id: str) -> Dict[str, List[str]]:
        if parent_id in self.fail_children_for:
            raise RuntimeError(f"Simulated listing timeout for {parent_id}")
        out: Dict[str, List[str]] = {}
        for f in self.folders.values():
            if f.get("trashed"):
                continue
            if parent_id in (f.get("parents") or []):
                out.setdefault(f["name"], []).append(f["id"])
        return out

    def list_folder_contents(self, parent_id: str) -> List[Dict[str, Any]]:
        if parent_id in self.fail_children_for:
            raise RuntimeError(f"Simulated content listing failure for {parent_id}")
        items: List[Dict[str, Any]] = []
        for f in self.folders.values():
            if not f.get("trashed") and parent_id in (f.get("parents") or []):
                items.append(
                    {
                        "id": f["id"],
                        "name": f["name"],
                        "mimeType": "application/vnd.google-apps.folder",
                        "parents": list(f["parents"]),
                    }
                )
        for item in self.files.values():
            if not item.get("trashed") and parent_id in (item.get("parents") or []):
                items.append(dict(item))
        return items

    def inspect_file(self, file_id: str) -> Dict[str, Any]:
        if file_id in self.files:
            item = dict(self.files[file_id])
            item["parents"] = list(item.get("parents") or [])
            return item
        if file_id in self.folders:
            folder = dict(self.folders[file_id])
            folder["parents"] = list(folder.get("parents") or [])
            folder["mimeType"] = "application/vnd.google-apps.folder"
            return folder
        raise RuntimeError(f"404 not found: {file_id}")

    def move_file(
        self,
        file_id: str,
        new_parent_id: str,
        old_parent_id: str,
        allow_live_writes: bool = False,
    ) -> Dict[str, Any]:
        if not allow_live_writes:
            raise RuntimeError("live moves disabled")
        self.moves.append(
            {
                "file_id": file_id,
                "from": old_parent_id,
                "to": new_parent_id,
            }
        )
        if file_id in self.fail_move_unknown_for:
            raise TimeoutError("Simulated network timeout after PATCH request")
        if file_id in self.fail_move_apply_but_raise_for:
            self.files[file_id]["parents"] = [new_parent_id]
            raise TimeoutError("Simulated timeout after server applied PATCH")
        self.files[file_id]["parents"] = [new_parent_id]
        return dict(self.files[file_id])

    def _ancestors(self, node_id: str) -> List[str]:
        out: List[str] = []
        seen = {node_id}
        cur = node_id
        while True:
            entry = self.files.get(cur) or self.folders.get(cur)
            if not entry or not entry.get("parents"):
                break
            parent = entry["parents"][0]
            if parent in seen:
                break
            seen.add(parent)
            out.append(parent)
            cur = parent
        return out

    def scan_inventory(self, root_id: str):
        for item in self.files.values():
            if item.get("trashed"):
                continue
            if root_id in self._ancestors(item["id"]):
                yield {
                    "id": item["id"],
                    "name": item["name"],
                    "parents": list(item["parents"]),
                    "scanned_parent": root_id,
                    "scanned_path": [item["name"]],
                    "mimeType": item.get("mimeType", "audio/wav"),
                    "md5Checksum": item.get("md5Checksum", "md5v1"),
                    "size": item.get("size", "2048"),
                }

    def list_audio_children(self, parent_id: str) -> List[Dict[str, Any]]:
        if parent_id in self.fail_children_for:
            raise RuntimeError(f"Simulated audio listing failure for {parent_id}")
        return [
            dict(item)
            for item in self.files.values()
            if not item.get("trashed") and parent_id in (item.get("parents") or [])
        ]

    def create_folder(self, name: str, parent_id: str) -> str:
        fid = f"CREATED_{name}_{len(self.created_folders)}"
        self.created_folders.append({"id": fid, "name": name, "parent_id": parent_id})
        self.add_folder(fid, name, parent_id)
        return fid


class FakeSheets:
    """Minimal read-only fake Tracks sheet."""

    HEADERS = [
        "Title",
        "Artist",
        "Genre",
        "Subgenre",
        "BPM",
        "Key",
        "Status",
        "Drive File ID",
        "User Genre",
        "User Subgenre",
    ]

    def __init__(self, rows: Optional[List[List[str]]] = None) -> None:
        self.rows = list(rows or [])

    def add_row(
        self,
        file_id: str,
        title: str,
        artist: str = "Artist",
        genre: str = "",
        subgenre: str = "",
        user_genre: str = "",
        user_subgenre: str = "",
    ) -> int:
        self.rows.append([title, artist, genre, subgenre, "170", "8A", "Verified", file_id, user_genre, user_subgenre])
        return len(self.rows) + 1

    def fetch_header_row(self, spreadsheet_id: str, range_name: str = "Tracks!1:1") -> List[str]:
        return list(self.HEADERS)

    def fetch_master_rows(self, spreadsheet_id: str, range_name: str = "Tracks!A2:AA") -> List[List[str]]:
        return [list(r) for r in self.rows]


def _make_env(tmp_path: Path, *, policy: str = POLICY_DEFAULT) -> tuple[Config, Database, FakeNestedDrive, FakeSheets]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    env_lines = [
        f"SOURCE_FOLDER_ID={SRC_ROOT}",
        f"VAULT_FOLDER_ID={VAULT_ROOT}",
        "SHEET_ID=FAKE_SHEET_ID",
        "DRY_RUN=false",
        "MOVE_EXECUTE_ENABLED=true",
        "MANUAL_CLASSIFY_APPLY_ENABLED=true",
        "SUBGENRE_SYNC_APPLY_ENABLED=true",
        "DISABLED_RESEARCH_PROVIDERS=sonovault",
    ]
    if policy:
        env_lines.append(f"OWNER_TAXONOMY_POLICY={policy}")
    (cfg_dir / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    config = Config(cfg_dir)
    db = Database(config.db_path)
    drive = FakeNestedDrive()
    sheets = FakeSheets()
    return config, db, drive, sheets


def _seed_track(
    db: Database,
    drive: FakeNestedDrive,
    sheets: FakeSheets,
    *,
    file_id: str,
    title: str,
    artist: str = "Artist",
    parent_folder: str = SRC_ROOT,
    candidates: Optional[List[Candidate]] = None,
    sheet_genre: str = "",
    user_genre: str = "",
    user_subgenre: str = "",
    md5: str = "md5v1",
) -> Track:
    version = md5
    drive.add_file(file_id, f"{title}.wav", parent_folder, md5=md5)
    root_role = "source" if parent_folder == SRC_ROOT else "destination"
    root_id = SRC_ROOT if parent_folder == SRC_ROOT else VAULT_ROOT
    scan_root(db, drive, root_id, root_role)
    db.update_hydration_result(
        file_id,
        "success",
        version,
        method="filename_hint",
        metadata=TrackMetadata(
            version=version,
            title=title,
            artist=artist,
            duration=240.0,
            isrc=f"ISRC{file_id[-6:]}",
        ),
    )
    cand_list = list(candidates or [])
    for cand in cand_list:
        if not cand.content_version:
            cand.content_version = version
    db.update_research_result(
        file_id, status="success", version=version, candidates=cand_list, provider_calls=[]
    )
    sheets.add_row(file_id, title, artist=artist, genre=sheet_genre, user_genre=user_genre, user_subgenre=user_subgenre)
    return db.get_track(file_id)


def _cand(
    provider: str,
    genres: List[str],
    *,
    match_confidence: str = "exact",
    verification: str = "ISRC supported",
    genre_evidence_kind: str = "recording_specific",
    content_version: str = "md5v1",
) -> Candidate:
    family_map = {
        "hdrr": "hdrr",
        "HDRR": "hdrr",
        "discogs": "discogs",
        "Discogs": "discogs",
        "musicbrainz": "musicbrainz",
        "MusicBrainz": "musicbrainz",
        "sonovault": "sonovault",
    }
    return Candidate(
        provider=provider,
        title="Track",
        artists=["Artist"],
        duration=240.0,
        genre=list(genres),
        bpm=170.0,
        verification=verification,
        source_family=family_map.get(provider, provider.lower()),
        match_confidence=match_confidence,
        genre_evidence_kind=genre_evidence_kind,
        content_version=content_version,
    )


# ===========================================================================
# 1. Exact alias rules, normalization, no substring matching, separation
# ===========================================================================


def test_exact_alias_matching_and_no_substrings():
    for label in (
        "Happy Hardcore",
        "UK Hardcore",
        "happy hardcore",
        "  UK   Hardcore ",
        "uk-hardcore",
        "HAPPY_HARDCORE",
    ):
        assert is_exact_happy_hardcore_alias(label), f"expected exact match for {label!r}"

    assert aliases_agree_happy_hardcore("Happy Hardcore", "UK Hardcore")
    assert aliases_agree_happy_hardcore("uk hardcore", "Happy  Hardcore")

    for non_match in (
        "",
        "Hardcore",
        "Hardstyle",
        "Mainstream Hardcore",
        "Deep Happy Hardcore",
        "Uptempo Hardcore",
        "Frenchcore",
        "Happy Hardcore / Trance",
        "Hardcore Techno",
        "Techno",
    ):
        assert not is_exact_happy_hardcore_alias(non_match), f"unexpected match for {non_match!r}"

    assert normalize_owner_taxonomy_policy("") == POLICY_DEFAULT
    assert normalize_owner_taxonomy_policy("default") == POLICY_DEFAULT
    assert normalize_owner_taxonomy_policy("hardstyle_happy_hardcore") == POLICY_HARDSTYLE_HAPPY_HARDCORE
    with pytest.raises(ValueError):
        normalize_owner_taxonomy_policy("unknown_custom_policy")


def test_resolve_organisation_route_separates_musical_from_physical():
    # Default policy keeps existing behaviour
    r_def = resolve_organisation_route(
        policy=POLICY_DEFAULT,
        parent_eligible=True,
        musical_parent="Happy Hardcore",
        musical_subgenre="UK Hardcore",
        raw_genre_label="UK Hardcore",
    )
    assert r_def["override_applied"] is False
    assert r_def["org_parent"] == "Happy Hardcore"
    assert r_def["require_exact_nested"] is False

    # Opt-in policy routes exact Happy Hardcore and UK Hardcore to Hardstyle/Happy Hardcore
    for raw, sub in (("Happy Hardcore", ""), ("UK Hardcore", "UK Hardcore")):
        r_opt = resolve_organisation_route(
            policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
            parent_eligible=True,
            musical_parent="Happy Hardcore",
            musical_subgenre=sub,
            raw_genre_label=raw,
        )
        assert r_opt["override_applied"] is True
        assert r_opt["policy_version"] == OWNER_TAXONOMY_POLICY_VERSION
        assert r_opt["musical_parent"] == "Happy Hardcore"
        assert r_opt["org_parent"] == "Hardstyle"
        assert r_opt["org_subgenre"] == "Happy Hardcore"
        assert r_opt["org_path"] == CANONICAL_ORG_PATH
        assert r_opt["require_exact_nested"] is True

    # Deep Happy Hardcore is a distinct label, NOT an exact Happy Hardcore / UK Hardcore alias
    r_deep = resolve_organisation_route(
        policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
        parent_eligible=True,
        musical_parent="Happy Hardcore",
        musical_subgenre="Deep Happy Hardcore",
        raw_genre_label="Deep Happy Hardcore",
    )
    assert r_deep["override_applied"] is False

    # Weak / ineligible evidence NEVER triggers override
    r_weak = resolve_organisation_route(
        policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
        parent_eligible=False,
        musical_parent="Happy Hardcore",
        raw_genre_label="Happy Hardcore",
    )
    assert r_weak["override_applied"] is False

    # Explicit non-alias manual parent lock respected
    r_locked = resolve_organisation_route(
        policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
        parent_eligible=True,
        musical_parent="Hardcore",
        manual_locked_genre="Hardcore",
    )
    assert r_locked["override_applied"] is False


def test_alias_agreement_and_evidence_preservation(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    track = _seed_track(
        db,
        drive,
        sheets,
        file_id="FID_ALIAS_AGREE_1",
        title="01 4AM",
        candidates=[
            _cand("hdrr", ["Happy Hardcore"]),
            _cand("discogs", ["UK Hardcore"]),
        ],
    )
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=["FID_ALIAS_AGREE_1"])
    rec = snapshot_record(snap, "FID_ALIAS_AGREE_1")

    routing = assess_route(
        track,
        db.get_candidates("FID_ALIAS_AGREE_1"),
        manual_state=rec,
        manual_require_sheet=True,
        research_state="complete",
        source_folder_id=SRC_ROOT,
        parents=[SRC_ROOT],
        vault_folders=drive.get_children_folders(VAULT_ROOT),
        nested_folders={FOLDER_HARDSTYLE: drive.get_children_folders(FOLDER_HARDSTYLE)},
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
        vault_listing_complete=True,
        nested_listing_complete={FOLDER_HARDSTYLE: True},
        vault_folder_id=VAULT_ROOT,
    )
    assert routing["parent_route"]["eligible"] is True
    assert routing["parent_route"]["parent"] == "Happy Hardcore"
    assert routing["metadata"]["genre"] == "Happy Hardcore"
    assert routing["organisation"]["override_applied"] is True
    assert routing["organisation"]["org_path"] == "Hardstyle/Happy Hardcore"
    assert routing["destination"]["status"] == "resolved_existing_vault_folder"
    assert routing["destination"]["destination_id"] == FOLDER_HH_UNDER_HS
    assert routing["destination"]["parent_folder_id"] == FOLDER_HARDSTYLE
    assert routing["execution"]["eligible"] is True

    # Raw provider candidates in DB remain completely untouched (never relabeled as Hardstyle)
    stored = db.get_candidates("FID_ALIAS_AGREE_1")
    assert sorted(g for c in stored for g in c.genre) == ["Happy Hardcore", "UK Hardcore"]
    lines = "\n".join(explain_route(routing))
    assert "Hardstyle/Happy Hardcore" in lines
    assert "Happy Hardcore" in lines


def test_incompatible_weak_and_conflicting_evidence_never_override(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    # Weak text-only single candidate -> ineligible
    _seed_track(
        db,
        drive,
        sheets,
        file_id="FID_WEAK",
        title="Weak Track",
        candidates=[
            _cand("discogs", ["Happy Hardcore"], match_confidence="weak", verification="Text only"),
        ],
    )
    # Genuine genre conflict (Happy Hardcore vs Techno) -> held
    _seed_track(
        db,
        drive,
        sheets,
        file_id="FID_CONFLICT",
        title="Conflict Track",
        candidates=[
            _cand("hdrr", ["Happy Hardcore"]),
            _cand("discogs", ["Techno"]),
        ],
    )
    # Ambiguous unapplied Sheet manual intent -> held
    _seed_track(
        db,
        drive,
        sheets,
        file_id="FID_MANUAL_UNAPPLIED",
        title="Unapplied Manual Track",
        candidates=[_cand("hdrr", ["Happy Hardcore"]), _cand("discogs", ["UK Hardcore"])],
        user_genre="Techno",
    )
    snap = build_manual_snapshot(
        db,
        sheets=sheets,
        spreadsheet_id=config.sheet_id,
        file_ids=["FID_WEAK", "FID_CONFLICT", "FID_MANUAL_UNAPPLIED"],
    )
    plan = build_master_parent_plan(
        config,
        db,
        drive,
        mode="all",
        file_ids=["FID_WEAK", "FID_CONFLICT", "FID_MANUAL_UNAPPLIED"],
        manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan["counts"]["items"] == 0
    assert plan["counts"]["holds"] == 3
    assert plan["counts"]["proposed_folders"] == 0
    assert drive.created_folders == []


# ===========================================================================
# 2. Strict nested folder resolution & fail-closed guards
# ===========================================================================


def test_strict_nested_resolution_blocks_root_legacy_absent_ambiguous_incomplete(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    _seed_track(
        db,
        drive,
        sheets,
        file_id="FID_HH_STRICT",
        title="01 Alien",
        candidates=[_cand("hdrr", ["Happy Hardcore"]), _cand("discogs", ["UK Hardcore"])],
    )
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=["FID_HH_STRICT"])

    # Case A: Remove Hardstyle/Happy Hardcore while root Happy Hardcore AND Hardcore/Happy Hardcore exist!
    # Must HOLD closed — NEVER fall back to root Happy Hardcore, Hardcore/Happy Hardcore, or Hardstyle alone!
    drive.folders.pop(FOLDER_HH_UNDER_HS)
    drive.add_folder(FOLDER_ROOT_HH, "Happy Hardcore", VAULT_ROOT)
    plan_a = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_HH_STRICT"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_a["counts"]["items"] == 0
    assert plan_a["counts"]["proposed_folders"] == 0
    assert plan_a["holds"][0]["reason"] == "held_missing_custom_nested_destination"

    # Case B: Ambiguous Happy Hardcore under Hardstyle (two children with same name)
    drive.add_folder("V_HS_HH_DUP1", "Happy Hardcore", FOLDER_HARDSTYLE)
    drive.add_folder("V_HS_HH_DUP2", "Happy Hardcore", FOLDER_HARDSTYLE)
    plan_b = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_HH_STRICT"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_b["counts"]["items"] == 0
    assert plan_b["holds"][0]["reason"] == "held_ambiguous_destination"

    # Case C: Unique Hardstyle/Happy Hardcore restored, but second duplicate Hardstyle under Vault
    drive.folders.pop("V_HS_HH_DUP1")
    drive.folders.pop("V_HS_HH_DUP2")
    drive.add_folder(FOLDER_HH_UNDER_HS, "Happy Hardcore", FOLDER_HARDSTYLE)
    drive.add_folder("V_HARDSTYLE_DUP", "Hardstyle", VAULT_ROOT)
    plan_c = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_HH_STRICT"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_c["counts"]["items"] == 0
    assert plan_c["holds"][0]["reason"] == "held_ambiguous_destination"

    # Case D: Incomplete nested listing of Hardstyle folder -> fail closed
    drive.folders.pop("V_HARDSTYLE_DUP")
    drive.fail_children_for.add(FOLDER_HARDSTYLE)
    plan_d = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_HH_STRICT"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_d["counts"]["items"] == 0
    assert plan_d["holds"][0]["reason"] == "held_incomplete_nested_listing"

    # Case E: Incomplete Vault root listing -> destination_folder_unknown
    drive.fail_children_for.clear()
    drive.fail_children_for.add(VAULT_ROOT)
    plan_e = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_HH_STRICT"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_e["counts"]["items"] == 0
    assert plan_e["holds"][0]["reason"] == "destination_folder_unknown"

    # Case F: Clean unique Hardstyle/Happy Hardcore -> resolves ONLY to FOLDER_HH_UNDER_HS
    # (ignoring root Happy Hardcore and legacy Hardcore/Happy Hardcore!)
    drive.fail_children_for.clear()
    plan_f = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_HH_STRICT"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_f["counts"]["items"] == 1
    item = plan_f["items"][0]
    assert item["destination_parent_id"] == FOLDER_HH_UNDER_HS
    assert item["destination_parent_folder_id"] == FOLDER_HARDSTYLE
    assert item["destination_path"] == "Hardstyle/Happy Hardcore"
    assert item["parent_genre"] == "Happy Hardcore"
    assert item["owner_taxonomy_applied"] is True


# ===========================================================================
# 3. Source, Vault correction, already-correct, ordinary routes, execution,
#    live drift, digest mismatch, readback/unknown, rollback, licensing
# ===========================================================================


def test_source_vault_correction_already_correct_ordinary_and_rollback(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    # Source HH -> Hardstyle/Happy Hardcore
    _seed_track(
        db, drive, sheets,
        file_id="FID_SRC_HH", title="01 Back To You", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Happy Hardcore"]), _cand("discogs", ["UK Hardcore"])],
    )
    # Wrong Vault parent (in old Hardcore/Happy Hardcore) -> Vault correction to Hardstyle/Happy Hardcore
    _seed_track(
        db, drive, sheets,
        file_id="FID_VAULT_FIX_HH", title="01 Like a Drug", parent_folder=FOLDER_LEGACY_HH,
        candidates=[_cand("hdrr", ["UK Hardcore"]), _cand("discogs", ["Happy Hardcore"])],
    )
    # Already directly in Hardstyle/Happy Hardcore -> no-op
    _seed_track(
        db, drive, sheets,
        file_id="FID_ALREADY_DIRECT", title="Already Direct", parent_folder=FOLDER_HH_UNDER_HS,
        candidates=[_cand("hdrr", ["Happy Hardcore"]), _cand("discogs", ["Happy Hardcore"])],
    )
    # Already in subfolder under Hardstyle/Happy Hardcore -> no-op (never flattened)
    _seed_track(
        db, drive, sheets,
        file_id="FID_ALREADY_NESTED", title="Already Nested", parent_folder=FOLDER_HH_SUB,
        candidates=[_cand("hdrr", ["UK Hardcore"]), _cand("discogs", ["UK Hardcore"])],
    )
    # Ordinary unchanged routes: Hardstyle, Techno, Trance, Hardcore
    _seed_track(
        db, drive, sheets,
        file_id="FID_ORD_HS", title="Ordinary Hardstyle", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Hardstyle"]), _cand("discogs", ["Hardstyle"])],
    )
    _seed_track(
        db, drive, sheets,
        file_id="FID_ORD_TECHNO", title="Ordinary Techno", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Techno"]), _cand("discogs", ["Techno"])],
    )
    _seed_track(
        db, drive, sheets,
        file_id="FID_ORD_TRANCE", title="Ordinary Trance", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Trance"]), _cand("discogs", ["Trance"])],
    )
    _seed_track(
        db, drive, sheets,
        file_id="FID_ORD_HC", title="Ordinary Hardcore", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Hardcore"]), _cand("discogs", ["Hardcore"])],
    )

    all_ids = [
        "FID_SRC_HH", "FID_VAULT_FIX_HH", "FID_ALREADY_DIRECT", "FID_ALREADY_NESTED",
        "FID_ORD_HS", "FID_ORD_TECHNO", "FID_ORD_TRANCE", "FID_ORD_HC",
    ]
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=all_ids)

    progress_events: List[Dict[str, Any]] = []
    plan = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=all_ids, manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
        progress_callback=progress_events.append,
    )
    # Real non-fabricated per-ID progress counters
    assert len(progress_events) == len(all_ids)
    assert [e["evaluated"] for e in progress_events] == list(range(1, len(all_ids) + 1))
    assert progress_events[-1]["total"] == len(all_ids)
    assert progress_events[-1]["ready"] == 6
    assert progress_events[-1]["already_correct"] == 2
    assert plan["planner_telemetry"]["evaluated"] == len(all_ids)

    by_id = {i["file_id"]: i for i in plan["items"]}
    assert set(by_id) == {"FID_SRC_HH", "FID_VAULT_FIX_HH", "FID_ORD_HS", "FID_ORD_TECHNO", "FID_ORD_TRANCE", "FID_ORD_HC"}
    assert by_id["FID_SRC_HH"]["destination_parent_id"] == FOLDER_HH_UNDER_HS
    assert by_id["FID_SRC_HH"]["route_kind"] == "source_to_vault"
    assert by_id["FID_VAULT_FIX_HH"]["destination_parent_id"] == FOLDER_HH_UNDER_HS
    assert by_id["FID_VAULT_FIX_HH"]["route_kind"] == "vault_correction"
    assert by_id["FID_ORD_HS"]["destination_parent_id"] == FOLDER_HARDSTYLE
    assert by_id["FID_ORD_TECHNO"]["destination_parent_id"] == FOLDER_TECHNO
    assert by_id["FID_ORD_TRANCE"]["destination_parent_id"] == FOLDER_TRANCE
    assert by_id["FID_ORD_HC"]["destination_parent_id"] == FOLDER_HARDCORE

    already_map = {a["file_id"]: a["placement"] for a in plan["already_correct"]}
    assert already_map == {
        "FID_ALREADY_DIRECT": "direct",
        "FID_ALREADY_NESTED": "nested_under_destination",
    }

    # Execute approved master plan
    journal = tmp_path / "moves.jsonl"
    res = execute_master_parent_plan(
        config, db, drive, plan, plan["plan_sha256"],
        journal_path=journal, manual_snapshot=snap,
    )
    assert res["status"] == "applied"
    assert res["counts"]["moved"] == 6
    assert drive.files["FID_SRC_HH"]["parents"] == [FOLDER_HH_UNDER_HS]
    assert drive.files["FID_VAULT_FIX_HH"]["parents"] == [FOLDER_HH_UNDER_HS]
    assert drive.files["FID_ALREADY_NESTED"]["parents"] == [FOLDER_HH_SUB]  # never flattened!

    # Re-planning after execution sees all 6 moved tracks as already_correct (never re-executed)
    plan_after = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=all_ids, manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_after["counts"]["items"] == 0
    assert plan_after["counts"]["already_correct"] == 8

    # Journal-bound rollback restores exact original parents (including internal Vault move)
    manifest_id = res["manifest_id"]
    rb_preview = build_master_parent_rollback(db, manifest_id)
    assert rb_preview["plan_sha256"]
    assert len(rb_preview["items"]) == 6
    rb_apply = execute_master_parent_rollback(
        config, db, drive, rb_preview, rb_preview["plan_sha256"],
        journal_path=tmp_path / "rollback.jsonl",
    )
    assert rb_apply["status"] == "applied"
    assert rb_apply["restored"] == 6
    assert drive.files["FID_SRC_HH"]["parents"] == [SRC_ROOT]
    assert drive.files["FID_VAULT_FIX_HH"]["parents"] == [FOLDER_LEGACY_HH]


def test_digest_policy_change_live_destination_drift_and_unknown_transport(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    _seed_track(
        db, drive, sheets,
        file_id="FID_GUARD_1", title="01 Elevate", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Happy Hardcore"]), _cand("discogs", ["UK Hardcore"])],
    )
    drive.add_folder(FOLDER_ROOT_HH, "Happy Hardcore", VAULT_ROOT)
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=["FID_GUARD_1"])

    # Default plan vs owner-taxonomy plan MUST produce different digests
    plan_def = build_parent_route_batch_plan(
        config, db, drive, file_ids=["FID_GUARD_1"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_DEFAULT,
    )
    plan_opt = build_parent_route_batch_plan(
        config, db, drive, file_ids=["FID_GUARD_1"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_def["plan_sha256"] != plan_opt["plan_sha256"]
    assert plan_def["items"][0]["destination_parent_id"] == FOLDER_ROOT_HH
    assert plan_opt["items"][0]["destination_parent_id"] == FOLDER_HH_UNDER_HS

    # Tampering policy in plan refuses execution (digest mismatch)
    tampered = json.loads(json.dumps(plan_opt))
    tampered["owner_taxonomy_policy"] = POLICY_DEFAULT
    with pytest.raises(RuntimeError, match="does not match"):
        execute_parent_route_batch_plan(
            config, db, drive, tampered, plan_opt["plan_sha256"],
            approve_file_ids=["FID_GUARD_1"], journal_path=tmp_path / "j1.jsonl", manual_snapshot=snap,
        )

    # Missing/stale Sheet snapshot at execution fails closed
    res_no_sheet = execute_parent_route_batch_plan(
        config, db, drive, plan_opt, plan_opt["plan_sha256"],
        approve_file_ids=["FID_GUARD_1"], journal_path=tmp_path / "j2.jsonl", manual_snapshot=None,
    )
    assert res_no_sheet["counts"]["moved"] == 0
    assert drive.moves == []

    # Live destination reparented from Hardstyle -> Hardcore before execution -> refused immediately!
    drive.folders[FOLDER_HH_UNDER_HS]["parents"] = [FOLDER_HARDCORE]
    with pytest.raises(RuntimeError, match="not a verified direct child"):
        execute_parent_route_batch_plan(
            config, db, drive, plan_opt, plan_opt["plan_sha256"],
            approve_file_ids=["FID_GUARD_1"], journal_path=tmp_path / "j3.jsonl", manual_snapshot=snap,
        )
    assert drive.moves == []

    # Restore destination; simulate unknown transport timeout (server didn't move) -> 1 attempt, never retried
    drive.folders[FOLDER_HH_UNDER_HS]["parents"] = [FOLDER_HARDSTYLE]
    drive.fail_move_unknown_for.add("FID_GUARD_1")
    res_unk = execute_parent_route_batch_plan(
        config, db, drive, plan_opt, plan_opt["plan_sha256"],
        approve_file_ids=["FID_GUARD_1"], journal_path=tmp_path / "j4.jsonl", manual_snapshot=snap,
    )
    assert len(drive.moves) == 1  # strictly one attempt, never retried!
    assert res_unk["items"][0]["state"] == "unknown_needs_reconcile"


def test_licensing_enforcement_disclosed_and_enforced(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    # Discogs is held under TERMS_HOLD (CONDITIONAL_CC0_FACTUAL) by default when licensing is enforced.
    _seed_track(
        db, drive, sheets,
        file_id="FID_LIC_1", title="01 Freaks", parent_folder=SRC_ROOT,
        candidates=[_cand("discogs", ["UK Hardcore"])],
    )
    snap = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=["FID_LIC_1"])

    plan_open = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_LIC_1"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE, enforce_licensing=False,
    )
    assert plan_open["enforce_licensing"] is False
    assert plan_open["counts"]["items"] == 1

    plan_lic = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_LIC_1"], manual_snapshot=snap,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE, enforce_licensing=True,
    )
    assert plan_lic["enforce_licensing"] is True
    assert plan_lic["plan_sha256"] != plan_open["plan_sha256"]
    assert plan_lic["counts"]["items"] == 0
    assert plan_lic["counts"]["holds"] == 1


# ===========================================================================
# 4. Narrow exact-ID parent confirmation & allowlisted manual-classify
# ===========================================================================


def test_narrow_manual_parent_confirmation_and_allowlisted_manual_classify(tmp_path):
    config, db, drive, sheets = _make_env(tmp_path, policy=POLICY_HARDSTYLE_HAPPY_HARDCORE)
    # Track 1: Tunnel Vision shape (HDRR Hardstyle, owner wants Techno)
    _seed_track(
        db, drive, sheets,
        file_id="FID_TV_ORIG", title="Tunnel Vision - Restricted, Nik Sitz", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Hardstyle"])],
        sheet_genre="Hardstyle",
        user_genre="Techno",
    )
    # Track 2: Unrelated pending manual Sheet row that MUST NOT be silently applied!
    _seed_track(
        db, drive, sheets,
        file_id="FID_OTHER_PENDING", title="Other Pending Track", parent_folder=SRC_ROOT,
        candidates=[_cand("hdrr", ["Hardstyle"])],
        sheet_genre="Hardstyle",
        user_genre="Trance",
    )

    headers = sheets.fetch_header_row(config.sheet_id)
    rows = sheets.fetch_master_rows(config.sheet_id)
    index = validate_and_index_tracks_sheet(headers, rows)

    # A. manual-classify with exact --file-id allowlist touches ONLY FID_TV_ORIG
    mc_plan = plan_manual_classification(
        db,
        config,
        headers=headers,
        data_rows=rows,
        unique_rows_by_id=index.unique_rows_by_id,
        duplicate_ids=index.duplicate_ids,
        missing_id_rows=index.missing_id_rows,
        file_ids=["FID_TV_ORIG"],
    )
    assert [c["file_id"] for c in mc_plan["changes"]] == ["FID_TV_ORIG"]
    assert mc_plan["counts"]["skipped_unselected_intent_rows"] == 1

    # B. Narrow manual-parent-confirm checks exact row & before-value
    bad_before = plan_manual_parent_confirmation(
        db,
        [{"file_id": "FID_TV_ORIG", "genre": "Techno", "expected_before_genre": "Trance", "expected_sheet_row": 2}],
        config=config,
        headers=headers,
        data_rows=rows,
        unique_rows_by_id=index.unique_rows_by_id,
        allowlist_file_ids=["FID_TV_ORIG"],
    )
    assert bad_before["counts"]["changes"] == 0
    assert bad_before["holds"][0]["reason"] == "before_value_mismatch"

    good_plan = plan_manual_parent_confirmation(
        db,
        [{"file_id": "FID_TV_ORIG", "genre": "Techno", "expected_before_genre": "Hardstyle", "expected_sheet_row": 2}],
        config=config,
        headers=headers,
        data_rows=rows,
        unique_rows_by_id=index.unique_rows_by_id,
        allowlist_file_ids=["FID_TV_ORIG"],
    )
    assert good_plan["counts"]["changes"] == 1
    assert good_plan["changes"][0]["sheet_row"] == 2
    assert good_plan["changes"][0]["sheet_genre_before"] == "Hardstyle"

    # Wrong hash refused
    bad_apply = apply_manual_parent_confirmation(
        db, config, good_plan, approval_hash="wrong", journal_path=str(tmp_path / "mp.jsonl"),
    )
    assert bad_apply["applied"] is False
    assert bad_apply["refused"] == "approval_hash_mismatch"

    # Valid apply writes ONLY FID_TV_ORIG genre USER_LOCKED, leaves FID_OTHER_PENDING and candidates untouched
    ok_apply = apply_manual_parent_confirmation(
        db, config, good_plan, approval_hash=good_plan["preview_hash"], journal_path=str(tmp_path / "mp.jsonl"),
    )
    assert ok_apply["applied"] is True
    assert ok_apply["applied_count"] == 1
    # Original provider evidence preserved
    assert db.get_candidates("FID_TV_ORIG")[0].genre == ["Hardstyle"]
    # Unrelated pending track has zero USER_LOCKED writes
    with db._get_connection() as conn:
        rows_db = conn.execute("SELECT file_id, field_name, value, state FROM field_decisions").fetchall()
    assert [(r["file_id"], r["field_name"], r["value"], r["state"]) for r in rows_db] == [
        ("FID_TV_ORIG", "genre", "Techno", "USER_LOCKED")
    ]

    # Now fresh parent plan routes FID_TV_ORIG cleanly to Techno!
    snap_tv = build_manual_snapshot(db, sheets=sheets, spreadsheet_id=config.sheet_id, file_ids=["FID_TV_ORIG"])
    plan_tv = build_master_parent_plan(
        config, db, drive, mode="all", file_ids=["FID_TV_ORIG"], manual_snapshot=snap_tv,
        owner_taxonomy_policy=POLICY_HARDSTYLE_HAPPY_HARDCORE,
    )
    assert plan_tv["counts"]["items"] == 1
    assert plan_tv["items"][0]["destination_parent_id"] == FOLDER_TECHNO
    assert plan_tv["items"][0]["parent_genre"] == "Techno"


# ===========================================================================
# 5. Read-only legacy Hardcore/Happy Hardcore audit (zero relocations)
# ===========================================================================


def test_audit_legacy_nested_folder_read_only(tmp_path):
    _config, _db, drive, _sheets = _make_env(tmp_path)
    drive.add_file("LEG_FILE_1", "Old Happy Track 1.wav", FOLDER_LEGACY_HH)
    drive.add_file("LEG_FILE_2", "Old Happy Track 2.flac", FOLDER_LEGACY_HH)
    drive.add_folder("LEG_SUB_1", "2024 Archive", FOLDER_LEGACY_HH)

    report = audit_legacy_nested_folder(drive, VAULT_ROOT, parent_name="Hardcore", child_name="Happy Hardcore")
    assert report["read_only"] is True
    assert report["status"] == "audited"
    assert report["relocations_performed"] == 0
    assert report["parent_folder_ids"] == [FOLDER_HARDCORE]
    assert report["legacy_folder_ids"] == [FOLDER_LEGACY_HH]
    assert report["child_files_count"] == 2
    assert report["child_folders_count"] == 1
    assert drive.moves == []
    assert drive.created_folders == []


# ===========================================================================
# 6. Real CLI entrypoint smoke test
# ===========================================================================


def test_real_cli_entrypoint_smoke():
    for argv in (
        ["--version"],
        ["master-parent-plan", "--help"],
        ["parent-route-batch-plan", "--help"],
        ["routing-explain", "--help"],
        ["manual-classify", "--help"],
        ["manual-parent-confirm", "--help"],
        ["audit-legacy-nested-folder", "--help"],
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "musicvault", *argv],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"argv={argv} stderr={proc.stderr}"
        if argv[0] == "master-parent-plan":
            assert "--owner-taxonomy-policy" in proc.stdout
            assert "--manifest" in proc.stdout
            assert "--export-csv" in proc.stdout
            assert "--enforce-licensing" in proc.stdout
        elif argv[0] == "manual-parent-confirm":
            assert "--expected-before-genre" in proc.stdout
            assert "--expected-sheet-row" in proc.stdout
