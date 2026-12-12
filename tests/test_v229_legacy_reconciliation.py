"""Comprehensive mandatory acceptance & regression tests for Legacy Metadata Reconciliation (v2.2.9 candidate).

All tests run 100% offline with zero live network calls, zero production DB/Sheet/Drive
mutations, and isolated API-shaped transports.
"""
from __future__ import annotations

import hashlib
import io
import json
import pathlib
import sqlite3
from contextlib import redirect_stdout
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from unittest.mock import patch

import pytest

from musicvault import __main__ as cli_main
from musicvault.cli.legacy_review import (
    run_legacy_audit,
    run_legacy_reconcile_preview,
    run_legacy_review,
)
from musicvault.cli.menu import _print_advanced_menu, main_menu
from musicvault.config import Config
from musicvault.core.legacy_folder_integrity import (
    PLACE_MEMBERSHIP_CONFLICT,
    PLACE_MEMBERSHIP_UNKNOWN,
    PLACE_MISSING_VERIFIED_DEST,
    PLACE_SOURCE_PENDING,
    PLACE_VAULT_CORRECT_NESTED,
    PLACE_VAULT_CORRECT_PARENT,
    PLACE_VAULT_WRONG_PARENT,
    PLACE_VAULT_WRONG_SUBFOLDER,
    audit_folder_integrity,
)
from musicvault.core.legacy_inventory import (
    build_library_union_inventory,
    create_readonly_sqlite_snapshot,
    discover_and_read_auxiliary_tabs,
    read_db_inventory,
    read_live_drive_inventory,
    read_tracks_full_inventory,
)
from musicvault.core.legacy_reconciliation import (
    CHANGE_ALIAS_NORMALIZATION,
    CHANGE_NONE,
    CHANGE_STATE_REGISTRATION,
    CHANGE_SUBSTANTIVE,
    CHANGE_TYPE_ONLY,
    DISP_HOLD_INTEGRITY,
    DISP_MISSING,
    DISP_PRESERVE_MANUAL,
    DISP_PROPOSE_CORRECTION,
    DISP_RETAIN_PROVISIONAL,
    DISP_RETAIN_SUPPORTED,
    DISP_REVIEW_CONFLICT,
    DISP_REVIEW_UNSUPPORTED,
    deduplicate_independent_lineages,
    reconcile_field,
    run_offline_reconciliation,
)
from musicvault.core.legacy_workflow import (
    apply_approved_state_registrations,
    build_legacy_correction_sheet_queue,
    build_state_registration_plan,
    compare_reconciliation_runs,
    evaluate_pilot_metrics,
    execute_legacy_audit_workflow,
    redact_for_public_report,
    rollback_state_registrations,
    select_stratified_pilot,
)
from musicvault.core.sheet_batch_queue import (
    approve_queue,
    batch_payload,
    batch_precondition,
    observations_from_snapshot,
    verify_queue_integrity,
)
from musicvault.core.sheet_live import enrich_snapshot_raw_types, read_sheet_snapshot
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


# ---------------------------------------------------------------------------
# Isolated API-shaped Fake Sheets & Drive Transports (Zero Live Network)
# ---------------------------------------------------------------------------

TRACKS_HEADERS: List[str] = [
    "Original Filename",         # A (0)
    "Source Folder",             # B (1)
    "Genre",                     # C (2)
    "Subgenre",                  # D (3)
    "BPM",                       # E (4)
    "Key",                       # F (5)
    "Proposed Filename",         # G (6)
    "Format",                    # H (7)
    "Size",                      # I (8)
    "Energy",                    # J (9)
    "Filth",                     # K (10)
    "Status",                    # L (11)
    "Analysis Confidence",       # M (12)
    "Drive URL",                 # N (13)
    "Drive File ID",             # O (14)
    "Notes",                     # P (15)
    "Review Star",               # Q (16)
    "Review Reasons",            # R (17)
    "BPM State",                 # S (18)
    "Key State",                 # T (19)
    "Genre State",               # U (20)
    "Subgenre State",            # V (21)
    "Metadata Lock JSON",        # W (22)
    "Metadata Evidence Summary", # X (23)
    "Last Review UTC",           # Y (24)
    "Review Status",             # Z (25)
    "Secondary Influence",       # AA (26)
    "User Genre",                # AB (27)
    "Suggested Genre",           # AC (28)
    "Genre Source",              # AD (29)
    "Genre Sync State",          # AE (30)
    "User Subgenre",             # AF (31)
    "Suggested Subgenre",        # AG (32)
    "Subgenre Source",           # AH (33)
    "Subgenre Sync State",       # AI (34)
    "User Key",                  # AJ (35)
]


def _make_tracks_row(**overrides: Any) -> List[Any]:
    row = [""] * len(TRACKS_HEADERS)
    col_by_name = {h: i for i, h in enumerate(TRACKS_HEADERS)}
    for k, v in overrides.items():
        if k in col_by_name:
            row[col_by_name[k]] = v
    return row


class FakeSheetsTransport:
    """API-shaped read-only Google Sheets fake supporting raw userEnteredValue & multi-tab reads."""

    def __init__(
        self,
        *,
        tracks_rows: Sequence[List[Any]],
        aux_tabs: Optional[Mapping[str, List[List[Any]]]] = None,
        protected_ranges: Optional[List[Dict[str, Any]]] = None,
        bpm_raw_types: Optional[Mapping[int, Tuple[str, Any]]] = None,
        fail_metadata: bool = False,
    ) -> None:
        self.tracks_rows = [list(r) for r in tracks_rows]
        self.aux_tabs = {k: [list(r) for r in v] for k, v in (aux_tabs or {}).items()}
        self.protected_ranges = list(protected_ranges or [])
        self.bpm_raw_types = dict(bpm_raw_types or {})  # row_num -> (raw_type, raw_value)
        self.fail_metadata = fail_metadata
        self.write_calls = 0

    def _tab_rows(self, tab: str) -> List[List[Any]]:
        clean = tab.strip().strip("'").replace("''", "'")
        if clean == "Tracks":
            return [list(TRACKS_HEADERS)] + self.tracks_rows
        if clean in self.aux_tabs:
            return self.aux_tabs[clean]
        raise KeyError(f"Unknown tab: {clean}")

    def fetch_header_row(self, spreadsheet_id: str, range_name: str) -> List[str]:
        tab = range_name.split("!")[0]
        rows = self._tab_rows(tab)
        return [str(c) for c in rows[0]] if rows else []

    def read_values(
        self,
        spreadsheet_id: str,
        range_name: str,
        *,
        value_render_option: Optional[str] = None,
    ) -> List[List[Any]]:
        tab, cell_part = range_name.split("!", 1)
        all_rows = self._tab_rows(tab)
        if cell_part.startswith("A2"):
            data = all_rows[1:]
        else:
            data = all_rows
        out: List[List[Any]] = []
        for idx, row in enumerate(data):
            row_num = idx + (2 if cell_part.startswith("A2") else 1)
            new_row = list(row)
            if value_render_option == "UNFORMATTED_VALUE" and tab.strip().strip("'") == "Tracks":
                if row_num in self.bpm_raw_types and len(new_row) > 4:
                    rt, rv = self.bpm_raw_types[row_num]
                    if rt == "number":
                        new_row[4] = rv
                    elif rt == "string":
                        new_row[4] = str(rv)
            out.append(new_row)
        return out

    def get_spreadsheet_metadata(self, spreadsheet_id: str) -> Dict[str, Any]:
        if self.fail_metadata:
            raise RuntimeError("HTTP 403 metadata unavailable")
        sheets = [
            {
                "properties": {"title": "Tracks", "sheetId": 1558168369, "index": 0},
                "protectedRanges": self.protected_ranges,
            }
        ]
        for idx, title in enumerate(self.aux_tabs.keys(), start=1):
            sheets.append({"properties": {"title": title, "sheetId": 1000 + idx, "index": idx}})
        return {"spreadsheetId": spreadsheet_id, "sheets": sheets}

    def read_cells_user_entered(
        self, spreadsheet_id: str, ranges: Sequence[str]
    ) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for rng in ranges:
            # Parse Tracks!E<row_num>
            _, coord = rng.split("!", 1)
            col_letters = "".join(ch for ch in coord if ch.isalpha())
            row_num = int("".join(ch for ch in coord if ch.isdigit()))
            idx = row_num - 2
            if col_letters == "E" and row_num in self.bpm_raw_types:
                rt, rv = self.bpm_raw_types[row_num]
                out[rng] = {
                    "raw_type": rt,
                    "raw_value": rv,
                    "formatted_value": str(rv) if rv != "" else "",
                }
            elif 0 <= idx < len(self.tracks_rows):
                col_i = 4 if col_letters == "E" else 0
                val = self.tracks_rows[idx][col_i] if col_i < len(self.tracks_rows[idx]) else ""
                if str(val).startswith("="):
                    out[rng] = {"raw_type": "formula", "raw_value": str(val), "formatted_value": str(val)}
                elif str(val) == "":
                    out[rng] = {"raw_type": "empty", "raw_value": "", "formatted_value": ""}
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    out[rng] = {"raw_type": "number", "raw_value": int(val), "formatted_value": str(int(val))}
                else:
                    out[rng] = {"raw_type": "string", "raw_value": str(val), "formatted_value": str(val)}
            else:
                out[rng] = {"raw_type": "unknown", "raw_value": "", "formatted_value": ""}
        return out


class FakeDriveTransport:
    """API-shaped read-only Google Drive tree fake with optional partial/error injection."""

    def __init__(
        self,
        *,
        folders: Mapping[str, List[Dict[str, str]]],
        files: Mapping[str, List[Dict[str, Any]]],
        error_folders: Optional[Sequence[str]] = None,
    ) -> None:
        self.folders = {k: list(v) for k, v in folders.items()}
        self.files = {k: list(v) for k, v in files.items()}
        self.error_folders = set(error_folders or ())

    def list_audio_children(self, folder_id: str) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        if folder_id in self.error_folders:
            raise RuntimeError(f"Simulated listing error on {folder_id}")
        items = list(self.files.get(folder_id) or [])
        shortcuts = sum(1 for i in items if i.get("mimeType") == "application/vnd.google-apps.shortcut")
        return items, {"shortcuts": shortcuts}

    def get_children_folders(self, folder_id: str) -> List[Dict[str, str]]:
        if folder_id in self.error_folders:
            raise RuntimeError(f"Simulated folder listing error on {folder_id}")
        return list(self.folders.get(folder_id) or [])


def _make_env(tmp_path: pathlib.Path) -> Tuple[Config, Database]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(config_dir=cfg_dir)
    cfg.set("DRY_RUN", "True")
    cfg.set("ALLOW_PROVISIONAL_MOVES", "False")
    cfg.set("SOURCE_FOLDER_ID", "SRC_ROOT_000001")
    cfg.set("VAULT_FOLDER_ID", "VLT_ROOT_000001")
    cfg.set("SHEET_ID", "SHEET_ID_TEST_000001")
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,hdrr")
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault")
    db = Database(cfg.db_path)
    return cfg, db


def _insert_track(
    db: Database,
    *,
    file_id: str,
    name: str,
    artist: str,
    title: str,
    role: str = "destination",
    root_id: str = "VLT_ROOT_000001",
    parent_id: str = "VLT_HARDSTYLE_01",
    path: Optional[List[str]] = None,
    duration: float = 210.0,
    isrc: str = "",
    embedded_bpm: Optional[float] = None,
    embedded_key: Optional[str] = None,
    embedded_genre: Optional[str] = None,
    version: str = "v1",
    candidates: Sequence[Candidate] = (),
) -> Track:
    track = Track(
        file_id=file_id,
        name=name,
        size=10_000_000,
        md5=f"md5_{file_id}",
        modified_time="2026-12-01T00:00:00Z",
        parent_id=parent_id,
        metadata=TrackMetadata(
            version=version,
            artist=artist,
            title=title,
            duration=duration,
            isrc=isrc,
            embedded_bpm=embedded_bpm,
            embedded_key=embedded_key,
            embedded_genre=embedded_genre,
        ),
        is_live_source=(role == "source"),
    )
    db.save_track(track)
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (role, root_id, file_id, parent_id, json.dumps(path or ["Hardstyle"]), "scan_test_1"),
        )
        conn.commit()
    if candidates:
        c_list = list(candidates)
        for c in c_list:
            c.content_version = c.content_version or version
        db.save_candidates(file_id, c_list, content_version=version)
    return track


# ---------------------------------------------------------------------------
# Group 1: Legacy-With-No-State, Same-Lineage Dedup, Locks, Subjective & Aux Tabs
# ---------------------------------------------------------------------------

def test_legacy_with_no_state_and_old_valid_retained(tmp_path: pathlib.Path) -> None:
    """Reproduces the real library gap: assigned Sheet genre with no DB/Sheet state -> RETAIN_SUPPORTED + registration proposal."""
    cfg, db = _make_env(tmp_path)
    fid = "FILE_VALID_LEGACY_001"
    _insert_track(
        db,
        file_id=fid,
        name="Headhunterz - Dragonborn.mp3",
        artist="Headhunterz",
        title="Dragonborn",
        isrc="NL1234500001",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Dragonborn",
                artists=["Headhunterz"],
                duration=210.0,
                isrc="NL1234500001",
                genre=["Hardstyle"],
                verification="ISRC supported",
                match_confidence=0.98,
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Dragonborn",
                artists=["Headhunterz"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence=0.95,
            ),
        ],
    )
    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(
                **{
                    "Original Filename": "Headhunterz - Dragonborn.mp3",
                    "Source Folder": "Hardstyle",
                    "Genre": "Hardstyle",
                    "Subgenre": "Subgenre Pending",
                    "BPM": "150",
                    "Key": "8A",
                    "Energy": "9",
                    "Filth": "7",
                    "Status": "SORTED - AUDIO PENDING",
                    "Drive File ID": fid,
                    "Notes": "Past Discogs match; verify BPM",
                    "Review Star": "*",
                    "Secondary Influence": "Euphoric",
                }
            )
        ],
        bpm_raw_types={2: ("string", "150")},
    )
    result = execute_legacy_audit_workflow(
        db,
        cfg,
        sheets_reader=sheets,
        export=True,
        export_dir=tmp_path / "exports",
    )
    recs = {(r["file_id"], r["field"]): r for r in result["reconciliation"]["field_records"]}

    g = recs[(fid, "genre")]
    assert g["disposition"] == DISP_RETAIN_SUPPORTED
    assert g["change_kind"] == CHANGE_STATE_REGISTRATION
    assert g["registration_proposal_needed"] is True
    assert "legacy_populated_without_state" in g["flags"]
    assert "same_lineage_deduplicated" in g["flags"]

    # Subgenre placeholder goes strictly to MISSING backlog, never audited-present!
    s = recs[(fid, "subgenre")]
    assert s["disposition"] == DISP_MISSING

    # BPM raw string integer flagged for v2.2.8.1 type-only repair separately from musical verification
    b = recs[(fid, "bpm")]
    assert b["type_only_repair_needed"] is True
    assert "bpm_raw_type_string_repairable" in b["flags"]

    # Subjective fields retained read-only with zero auto-mutation
    tsum = result["reconciliation"]["track_summaries"][fid]
    assert "energy" in tsum["subjective_fields_retained"]
    assert "filth" in tsum["subjective_fields_retained"]
    assert "notes" in tsum["subjective_fields_retained"]
    assert any(d["kind"] == "legacy_note_uncertainty_or_duplicate_hint" for d in tsum["subjective_discrepancies"])
    assert sheets.write_calls == 0
    assert result["manifest"]["db_mutations"] == 0
    assert result["manifest"]["sheet_writes"] == 0
    assert result["manifest"]["mutation_requests"] == 0
    assert result["manifest"]["research_network_requests"] == 0
    assert result["manifest"]["network_requests"] > 0  # live FakeSheets reads are counted accurately!


def test_same_lineage_dedup_and_ai_assertion_rejected() -> None:
    """Legacy/copied sources and AI-only assertions never count as independent corroboration."""
    res = deduplicate_independent_lineages(
        ["discogs", "legacy_sheet", "legacy_audit", "openrouter", "wikidata"],
        legacy_copied_families=["discogs"],
    )
    assert res["independent_families"] == ["discogs"]
    assert res["independent_count"] == 1
    assert res["same_lineage_overlap_with_legacy"] == ["discogs"]
    assert "legacy_sheet" in res["excluded_non_independent"]
    assert "ai_unverified" in res["excluded_non_independent"]

    ai_only = deduplicate_independent_lineages(["openrouter", "legacy_note"])
    assert ai_only["independent_count"] == 0
    assert ai_only["has_ai_only_assertion"] is True


def test_manual_lock_priority_and_disagreement_tracking(tmp_path: pathlib.Path) -> None:
    """Manual locks (DB lock, User column, State=USER_LOCKED, Metadata Lock JSON) ALWAYS preserve value and track disagreement."""
    cfg, db = _make_env(tmp_path)
    fid_db_lock = "FILE_LOCK_DB_000001"
    fid_sheet_lock = "FILE_LOCK_SH_000002"
    fid_bad_json = "FILE_BAD_JSON_00003"

    for fid in (fid_db_lock, fid_sheet_lock, fid_bad_json):
        _insert_track(
            db,
            file_id=fid,
            name=f"Artist - Track {fid}.mp3",
            artist="Sub Zero Project",
            title=f"Track {fid}",
            isrc=f"NL999{fid[-6:]}",
            candidates=[
                Candidate(
                    provider="MusicBrainz",
                    source_family="musicbrainz",
                    title=f"Track {fid}",
                    artists=["Sub Zero Project"],
                    duration=210.0,
                    isrc=f"NL999{fid[-6:]}",
                    genre=["Hardstyle"],
                    verification="ISRC supported",
                    match_confidence=0.99,
                ),
                Candidate(
                    provider="Discogs release",
                    source_family="discogs",
                    title=f"Track {fid}",
                    artists=["Sub Zero Project"],
                    duration=210.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    match_confidence=0.95,
                ),
            ],
        )

    db.set_manual_field_lock(fid_db_lock, "genre", "Hardcore", source="manual", note="owner choice")

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(
                **{
                    "Original Filename": "Artist - Track 1.mp3",
                    "Genre": "Hardcore",
                    "Drive File ID": fid_db_lock,
                }
            ),
            _make_tracks_row(
                **{
                    "Original Filename": "Artist - Track 2.mp3",
                    "Genre": "Techno",
                    "User Genre": "Techno",
                    "Drive File ID": fid_sheet_lock,
                }
            ),
            _make_tracks_row(
                **{
                    "Original Filename": "Artist - Track 3.mp3",
                    "Genre": "Techno",
                    "Metadata Lock JSON": "{broken_json",
                    "Drive File ID": fid_bad_json,
                }
            ),
        ]
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, export=False)
    recs = {(r["file_id"], r["field"]): r for r in res["reconciliation"]["field_records"]}

    r1 = recs[(fid_db_lock, "genre")]
    assert r1["disposition"] == DISP_PRESERVE_MANUAL
    assert r1["eligible_for_apply"] is False
    assert r1["proposed_value"] == "Hardcore"
    assert "lock_disagreement_noted" in r1["flags"]

    r2 = recs[(fid_sheet_lock, "genre")]
    assert r2["disposition"] == DISP_PRESERVE_MANUAL
    assert r2["eligible_for_apply"] is False
    assert "lock_disagreement_noted" in r2["flags"]

    # Malformed Metadata Lock JSON fails closed to HOLD_INTEGRITY
    r3 = recs[(fid_bad_json, "genre")]
    assert r3["disposition"] == DISP_HOLD_INTEGRITY
    assert "malformed_metadata_lock_json" in r3["reasons"]
    assert r3["eligible_for_apply"] is False


def test_taxonomy_aliases_umbrella_correction_and_hdrr_track_vs_artist(tmp_path: pathlib.Path) -> None:
    """Separates alias normalization from substantive correction and distinguishes HDRR recording vs artist evidence."""
    cfg, db = _make_env(tmp_path)
    fid_alias = "FILE_ALIAS_CLUB_001"
    fid_upgrade = "FILE_UPGRADE_HS_002"
    fid_hdrr_artist = "FILE_HDRR_ARTIST_03"
    fid_hdrr_track = "FILE_HDRR_TRACK_004"

    # 1. Alias: "DnB" -> "Drum & Bass"
    _insert_track(
        db,
        file_id=fid_alias,
        name="Sub Focus - Rock It.mp3",
        artist="Sub Focus",
        title="Rock It",
        isrc="GB1111100001",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Rock It",
                artists=["Sub Focus"],
                duration=210.0,
                isrc="GB1111100001",
                genre=["Drum & Bass"],
                verification="ISRC supported",
                match_confidence=0.98,
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Rock It",
                artists=["Sub Focus"],
                duration=210.0,
                genre=["Drum & Bass"],
                verification="Duration supported",
                match_confidence=0.96,
            ),
        ],
    )

    # 2. Umbrella "Dance & Club" -> "Hardstyle" with unanimous recording-supported Hardstyle
    _insert_track(
        db,
        file_id=fid_upgrade,
        name="Wildstylez - Year of Summer.mp3",
        artist="Wildstylez",
        title="Year of Summer",
        isrc="NL1111100002",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Year of Summer",
                artists=["Wildstylez"],
                duration=210.0,
                isrc="NL1111100002",
                genre=["Hardstyle"],
                verification="ISRC supported",
                match_confidence=0.99,
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Year of Summer",
                artists=["Wildstylez"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence=0.96,
            ),
        ],
    )

    # 3. HDRR artist-derived only -> advisory/provisional, never verified track-level proof
    _insert_track(
        db,
        file_id=fid_hdrr_artist,
        name="D-Sturb - Legacy Cut.mp3",
        artist="D-Sturb",
        title="Legacy Cut",
        candidates=[
            Candidate(
                provider="HDRR",
                source_family="hdrr",
                title="Legacy Cut",
                artists=["D-Sturb"],
                genre=["Rawstyle"],
                verification="Text only",
                genre_evidence_kind="artist_derived",
                source_metadata={"evidence_basis": "artist_derived"},
            )
        ],
    )

    # 4. HDRR recording-specific ISRC match -> recording_specific basis
    _insert_track(
        db,
        file_id=fid_hdrr_track,
        name="Phuture Noize - Black Mirror.mp3",
        artist="Phuture Noize",
        title="Black Mirror",
        isrc="NL2222200004",
        candidates=[
            Candidate(
                provider="HDRR",
                source_family="hdrr",
                title="Black Mirror",
                artists=["Phuture Noize"],
                duration=210.0,
                isrc="NL2222200004",
                genre=["Rawphoric"],
                verification="ISRC supported",
                genre_evidence_kind="recording_specific",
                source_metadata={"track_slug": "black-mirror"},
            )
        ],
    )

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(**{"Original Filename": "Sub Focus - Rock It.mp3", "Genre": "DnB", "Drive File ID": fid_alias}),
            _make_tracks_row(**{"Original Filename": "Wildstylez - Year of Summer.mp3", "Genre": "Dance & Club", "Drive File ID": fid_upgrade}),
            _make_tracks_row(**{"Original Filename": "D-Sturb - Legacy Cut.mp3", "Genre": "Hardstyle", "Subgenre": "Rawstyle", "Drive File ID": fid_hdrr_artist}),
            _make_tracks_row(**{"Original Filename": "Phuture Noize - Black Mirror.mp3", "Genre": "Hardstyle", "Subgenre": "Rawphoric", "Drive File ID": fid_hdrr_track}),
        ]
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, export=False)
    recs = {(r["file_id"], r["field"]): r for r in res["reconciliation"]["field_records"]}

    assert recs[(fid_alias, "genre")]["disposition"] == DISP_RETAIN_SUPPORTED
    assert recs[(fid_alias, "genre")]["change_kind"] == CHANGE_ALIAS_NORMALIZATION
    assert recs[(fid_alias, "genre")]["proposed_value"] == "Drum & Bass"

    assert recs[(fid_upgrade, "genre")]["disposition"] == DISP_PROPOSE_CORRECTION
    assert recs[(fid_upgrade, "genre")]["change_kind"] == CHANGE_SUBSTANTIVE
    assert recs[(fid_upgrade, "genre")]["proposed_value"] == "Hardstyle"
    assert "umbrella_dance_club_hardstyle" in recs[(fid_upgrade, "genre")]["flags"]

    # HDRR artist-derived MUST remain provisional and labeled artist_derived
    ha = recs[(fid_hdrr_artist, "subgenre")]
    assert ha["disposition"] == DISP_RETAIN_PROVISIONAL
    assert ha["hdrr_basis"] == "artist_derived"
    assert ha["registration_proposal_needed"] is False

    # HDRR recording-specific is labeled recording_specific
    ht = recs[(fid_hdrr_track, "subgenre")]
    assert ht["hdrr_basis"] == "recording_specific"


def test_remix_identity_conflict_key_mode_conflict_and_bpm_half_double(tmp_path: pathlib.Path) -> None:
    """Tests exact remix conflict, Camelot relative/parallel mode conflict, and uncorroborated half/double BPM."""
    cfg, db = _make_env(tmp_path)
    fid_remix = "FILE_REMIX_CONF_001"
    fid_key = "FILE_KEY_CONFL_0002"
    fid_bpm = "FILE_BPM_OCTAVE_003"

    # Remix conflict: file is "Brennan Heart Remix", candidate is original mix -> REVIEW_CONFLICT
    _insert_track(
        db,
        file_id=fid_remix,
        name="Track X (Brennan Heart Remix).mp3",
        artist="Artist X",
        title="Track X (Brennan Heart Remix)",
        candidates=[
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Track X (Original Mix)",
                artists=["Artist X"],
                duration=210.0,
                genre=["Techno"],
                verification="Version conflict",
            )
        ],
    )

    # Key conflict: legacy 8A (Am) vs acoustic 8B (C major, relative_major_minor) -> REVIEW_CONFLICT
    _insert_track(
        db,
        file_id=fid_key,
        name="Key Conflict Track.mp3",
        artist="Artist K",
        title="Key Conflict Track",
        candidates=[
            Candidate(
                provider="Local Acoustic DSP",
                source_family="local_acoustic",
                title="Key Conflict Track",
                artists=["Artist K"],
                key="8B",
                verification="Duration supported",
                match_confidence=0.9,
            )
        ],
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO acoustic_analyses "
            "(file_id, content_version, status, bpm, bpm_confidence, key, key_confidence, analyzer_version) "
            "VALUES (?, 'v1', 'completed', 150, 'MEDIUM', '8B', 'HIGH', '2.2.0')",
            (fid_key,),
        )
        conn.commit()

    # BPM half-tempo acoustic reading 75 vs legacy 150 on Hardstyle -> REVIEW_CONFLICT (no blanket doubling!)
    _insert_track(
        db,
        file_id=fid_bpm,
        name="Hardstyle Half Tempo.mp3",
        artist="Artist B",
        title="Hardstyle Half Tempo",
        candidates=[
            Candidate(
                provider="Local Acoustic DSP",
                source_family="local_acoustic",
                title="Hardstyle Half Tempo",
                artists=["Artist B"],
                bpm=75.0,
                verification="Duration supported",
                match_confidence=0.85,
            )
        ],
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO acoustic_analyses "
            "(file_id, content_version, status, raw_bpm, bpm, bpm_confidence, bpm_prominence, bpm_window_spread, analyzer_version) "
            "VALUES (?, 'v1', 'completed', 75.0, 75.0, 'MEDIUM', 0.25, 0.8, '2.2.0')",
            (fid_bpm,),
        )
        conn.commit()

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(**{"Original Filename": "Track X (Brennan Heart Remix).mp3", "Genre": "Hardstyle", "Drive File ID": fid_remix}),
            _make_tracks_row(**{"Original Filename": "Key Conflict Track.mp3", "Genre": "Hardstyle", "Key": "8A", "Drive File ID": fid_key}),
            _make_tracks_row(**{"Original Filename": "Hardstyle Half Tempo.mp3", "Genre": "Hardstyle", "BPM": 150, "Drive File ID": fid_bpm}),
        ],
        bpm_raw_types={4: ("number", 150)},
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, export=False)
    recs = {(r["file_id"], r["field"]): r for r in res["reconciliation"]["field_records"]}

    assert "remix_or_version_identity_conflict" in recs[(fid_remix, "genre")]["flags"]
    assert recs[(fid_remix, "genre")]["eligible_for_apply"] is False

    k_rec = recs[(fid_key, "key")]
    assert k_rec["disposition"] == DISP_REVIEW_CONFLICT
    assert k_rec.get("key_relation") == "relative_major_minor"
    assert k_rec["eligible_for_apply"] is False

    b_rec = recs[(fid_bpm, "bpm")]
    assert b_rec["disposition"] == DISP_REVIEW_CONFLICT
    assert b_rec["eligible_for_apply"] is False


def test_auxiliary_tabs_exact_id_only_and_not_authoritative() -> None:
    """Auxiliary audit tabs link ONLY by exact Drive ID; unjoinable rows stay unlinked_evidence and non-authoritative."""
    sheets = FakeSheetsTransport(
        tracks_rows=[],
        aux_tabs={
            "Vault Audit v0.5": [
                ["Original Filename", "Drive File ID", "Suggested Genre", "Notes"],
                ["Track A.mp3", "FILE_LINKED_EXACT01", "Hardstyle", "Old audit candidate"],
                ["Track B.mp3", "", "Techno", "No ID — must NOT join by filename"],
                ["Track C.mp3", "bad", "Trance", "Invalid ID shape"],
            ],
            "Move Log": [
                ["Timestamp", "Filename", "Destination"],
                ["2026-10-01", "Track A.mp3", "Vault/Hardstyle"],
            ],
            "Summary": [["Metric", "Value"], ["Total", "2295"]],
        },
    )
    aux = discover_and_read_auxiliary_tabs(sheets, "SHEET_1")
    assert aux["status"] == "ok"
    assert "Vault Audit v0.5" in aux["inspected_tabs"]
    assert "Move Log" in aux["inspected_tabs"]
    assert "Summary" in aux["inspected_tabs"]
    assert "FILE_LINKED_EXACT01" in aux["linked_by_file_id"]
    assert all(r["authoritative"] is False for r in aux["linked_by_file_id"]["FILE_LINKED_EXACT01"])
    assert len(aux["unlinked_evidence"]) == 4  # 2 from Vault Audit v0.5 + 1 Move Log + 1 Summary


# ---------------------------------------------------------------------------
# Group 2: Live Folder Integrity, Membership, Incomplete Listing, Wrong Root & No-Ops
# ---------------------------------------------------------------------------

def test_folder_integrity_vault_noop_wrong_parent_missing_vs_unknown_and_wrong_root(tmp_path: pathlib.Path) -> None:
    """Covers correct Vault/nested no-op, wrong parent, wrong subfolder, verified missing vs unknown, wrong root same name, overlap, and stale MOVED."""
    cfg, db = _make_env(tmp_path)
    src_root = "SRC_ROOT_000001"
    vlt_root = "VLT_ROOT_000001"

    def _add_supported(fid: str, genre: str, subgenre: str = "", role: str = "destination") -> None:
        _insert_track(
            db,
            file_id=fid,
            name=f"Artist - {fid}.mp3",
            artist="Artist",
            title=fid,
            role=role,
            root_id=src_root if role == "source" else vlt_root,
            isrc=f"NL555{fid[-6:]}",
            candidates=[
                Candidate(
                    provider="MusicBrainz",
                    source_family="musicbrainz",
                    title=fid,
                    artists=["Artist"],
                    duration=210.0,
                    isrc=f"NL555{fid[-6:]}",
                    genre=[genre] + ([subgenre] if subgenre else []),
                    verification="ISRC supported",
                    match_confidence=0.98,
                ),
                Candidate(
                    provider="Discogs release",
                    source_family="discogs",
                    title=fid,
                    artists=["Artist"],
                    duration=210.0,
                    genre=[genre] + ([subgenre] if subgenre else []),
                    verification="Duration supported",
                    match_confidence=0.95,
                ),
            ],
        )

    fid_ok_parent = "FILE_VLT_OK_PAR_01"
    fid_ok_nested = "FILE_VLT_OK_NES_02"
    fid_wrong_par = "FILE_VLT_BADPAR_03"
    fid_wrong_sub = "FILE_VLT_BADSUB_04"
    fid_missing_dst = "FILE_SRC_MISDST_05"
    fid_overlap = "FILE_OVERLAP_00006"
    fid_src_stale = "FILE_SRC_STALE_007"
    fid_unindexed = "FILE_UNINDEXED_008"
    fid_orphan = "FILE_ORPHAN_SH_009"

    _add_supported(fid_ok_parent, "Hardstyle")
    _add_supported(fid_ok_nested, "Hardstyle", "Rawstyle")
    _add_supported(fid_wrong_par, "Hardstyle")
    _add_supported(fid_wrong_sub, "Hardstyle", "Euphoric")
    _add_supported(fid_missing_dst, "Hard Bounce", role="source")
    _add_supported(fid_overlap, "Hardstyle", role="source")
    _add_supported(fid_src_stale, "Hardstyle", role="source")

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(**{"Original Filename": "ok1.mp3", "Genre": "Hardstyle", "Drive File ID": fid_ok_parent, "Status": "MOVED"}),
            _make_tracks_row(**{"Original Filename": "ok2.mp3", "Genre": "Hardstyle", "Subgenre": "Rawstyle", "Drive File ID": fid_ok_nested, "Status": "MOVED"}),
            _make_tracks_row(**{"Original Filename": "badp.mp3", "Genre": "Hardstyle", "Drive File ID": fid_wrong_par, "Status": "MOVED"}),
            _make_tracks_row(**{"Original Filename": "bads.mp3", "Genre": "Hardstyle", "Subgenre": "Euphoric", "Drive File ID": fid_wrong_sub, "Status": "MOVED"}),
            _make_tracks_row(**{"Original Filename": "miss.mp3", "Genre": "Hard Bounce", "Drive File ID": fid_missing_dst, "Status": "PENDING"}),
            _make_tracks_row(**{"Original Filename": "ovlp.mp3", "Genre": "Hardstyle", "Drive File ID": fid_overlap, "Status": "PENDING"}),
            _make_tracks_row(**{"Original Filename": "stale.mp3", "Genre": "Hardstyle", "Drive File ID": fid_src_stale, "Status": "MOVED"}),
            _make_tracks_row(**{"Original Filename": "orphan.mp3", "Genre": "Techno", "Drive File ID": fid_orphan, "Status": "PENDING"}),
        ]
    )

    drive = FakeDriveTransport(
        folders={
            src_root: [],
            vlt_root: [
                {"id": "FLD_HS", "name": "Hardstyle"},
                {"id": "FLD_TECH", "name": "Techno"},
            ],
            "FLD_HS": [
                {"id": "FLD_HS_RAW", "name": "Rawstyle"},
            ],
            "FLD_TECH": [],
            "FLD_HS_RAW": [],
        },
        files={
            src_root: [
                {"id": fid_missing_dst, "name": "miss.mp3", "parents": [src_root]},
                {"id": fid_overlap, "name": "ovlp.mp3", "parents": [src_root]},
                {"id": fid_src_stale, "name": "stale.mp3", "parents": [src_root]},
                {"id": fid_unindexed, "name": "unindexed.mp3", "parents": [src_root]},
            ],
            "FLD_HS": [
                {"id": fid_ok_parent, "name": "ok1.mp3", "parents": ["FLD_HS"]},
                {"id": fid_overlap, "name": "ovlp.mp3", "parents": ["FLD_HS"]},
            ],
            "FLD_HS_RAW": [
                {"id": fid_ok_nested, "name": "ok2.mp3", "parents": ["FLD_HS_RAW"]},
                {"id": fid_wrong_sub, "name": "bads.mp3", "parents": ["FLD_HS_RAW"]},
            ],
            "FLD_TECH": [
                {"id": fid_wrong_par, "name": "badp.mp3", "parents": ["FLD_TECH"]},
            ],
        },
    )

    res = execute_legacy_audit_workflow(
        db,
        cfg,
        sheets_reader=sheets,
        drive_reader=drive,
        export=False,
    )
    fi_by_id = {r["file_id"]: r for r in res["folder_integrity"]["records"]}

    # Correct Vault parent & nested are strict no-ops (nested never flattened!)
    assert fi_by_id[fid_ok_parent]["observed_placement"] == PLACE_VAULT_CORRECT_PARENT
    assert fi_by_id[fid_ok_parent]["move_candidate_eligible"] is False
    assert fi_by_id[fid_ok_nested]["observed_placement"] == PLACE_VAULT_CORRECT_NESTED
    assert fi_by_id[fid_ok_nested]["move_candidate_eligible"] is False

    # Wrong Vault parent -> executable move candidate (read-only: move_authorized=False!)
    assert fi_by_id[fid_wrong_par]["observed_placement"] == PLACE_VAULT_WRONG_PARENT
    assert fi_by_id[fid_wrong_par]["move_candidate_eligible"] is True
    assert fi_by_id[fid_wrong_par]["move_authorized"] is False

    # Wrong subfolder under correct parent
    assert fi_by_id[fid_wrong_sub]["observed_placement"] == PLACE_VAULT_WRONG_SUBFOLDER

    # Verified missing destination folder ("Hard Bounce" absent from complete Vault root listing)
    assert fi_by_id[fid_missing_dst]["observed_placement"] == PLACE_MISSING_VERIFIED_DEST
    assert fi_by_id[fid_missing_dst]["destination_folder_state"] == "verified_missing"
    assert len(res["folder_integrity"]["create_on_execute_proposals"]) == 1

    # Source + Vault overlap conflict
    assert fi_by_id[fid_overlap]["observed_placement"] == PLACE_MEMBERSHIP_CONFLICT

    # Historical Status="MOVED" on a Source file is NOT live Vault membership
    assert fi_by_id[fid_src_stale]["observed_placement"] == PLACE_SOURCE_PENDING
    assert fi_by_id[fid_src_stale]["stale_recorded_path"] is True
    assert "stale_recorded_status_moved" in fi_by_id[fid_src_stale]["flags"]

    # Verified orphan & unindexed Drive file
    assert any(o["file_id"] == fid_orphan for o in res["union_inventory"]["orphaned_sheet_rows"])
    assert any(u["file_id"] == fid_unindexed for u in res["union_inventory"]["unindexed_drive_files"])

    # Now test partial/errored Drive listing: missing folder MUST be "unknown" (never verified_missing),
    # and orphan check MUST hold in unverified_orphan_candidates!
    partial_drive = FakeDriveTransport(
        folders={src_root: [], vlt_root: []},
        files={src_root: [{"id": fid_missing_dst, "name": "miss.mp3", "parents": [src_root]}]},
        error_folders=[vlt_root],
    )
    res_partial = execute_legacy_audit_workflow(
        db, cfg, sheets_reader=sheets, drive_reader=partial_drive, export=False
    )
    assert res_partial["live_drive_inventory"]["listing_complete"] is False
    fi_partial = {r["file_id"]: r for r in res_partial["folder_integrity"]["records"]}
    assert fi_partial[fid_missing_dst]["destination_folder_state"] == "unknown"
    assert fi_partial[fid_missing_dst]["move_candidate_eligible"] is False
    assert len(res_partial["union_inventory"]["orphaned_sheet_rows"]) == 0
    assert any(o["file_id"] == fid_orphan for o in res_partial["union_inventory"]["unverified_orphan_candidates"])

    # Test wrong root with same folder name ("Hardstyle" inside an unrelated root ID)
    fake_wrong_root_inv = {
        "measured": True,
        "listing_complete": True,
        "files_by_id": {
            fid_ok_parent: {
                "file_id": fid_ok_parent,
                "name": "ok1.mp3",
                "role": "vault",
                "parent_id": "OUTSIDE_HS_ID",
                "parents": ["OUTSIDE_HS_ID"],
                "ancestry_ids": ["WRONG_ROOT_999", "OUTSIDE_HS_ID"],
                "ancestry_names": ["Hardstyle"],
                "multi_parent": False,
            }
        },
        "folders_by_root": {"vault": {}},
    }
    fi_wrong_root = audit_folder_integrity(
        union_inventory=res["union_inventory"],
        reconciliation=res["reconciliation"],
        db_inventory=res["db_inventory"],
        sheet_inventory=res["sheet_inventory"],
        live_drive_inventory=fake_wrong_root_inv,
        source_root_id=src_root,
        vault_root_id=vlt_root,
    )
    wr_rec = {r["file_id"]: r for r in fi_wrong_root["records"]}[fid_ok_parent]
    assert wr_rec["observed_placement"] == PLACE_MEMBERSHIP_UNKNOWN
    assert "outside_verified_root_id_same_name_rejected" in wr_rec["hold_reasons"]


def test_parent_only_readiness_independent_and_unapproved_parent_correction_holds_move(tmp_path: pathlib.Path) -> None:
    """Parent routing is independent of missing BPM/key/subgenre; unapproved parent correction does NOT authorize a move."""
    cfg, db = _make_env(tmp_path)
    fid_ready = "FILE_PAR_READY_001"
    fid_unappr = "FILE_PAR_UNAPPR_02"
    src_root = "SRC_ROOT_000001"
    vlt_root = "VLT_ROOT_000001"

    for fid in (fid_ready, fid_unappr):
        _insert_track(
            db,
            file_id=fid,
            name=f"Artist - {fid}.mp3",
            artist="Artist",
            title=fid,
            role="source",
            root_id=src_root,
            isrc=f"NL777{fid[-6:]}",
            candidates=[
                Candidate(
                    provider="MusicBrainz",
                    source_family="musicbrainz",
                    title=fid,
                    artists=["Artist"],
                    duration=210.0,
                    isrc=f"NL777{fid[-6:]}",
                    genre=["Hardstyle"],
                    verification="ISRC supported",
                    match_confidence=0.98,
                ),
                Candidate(
                    provider="Discogs release",
                    source_family="discogs",
                    title=fid,
                    artists=["Artist"],
                    duration=210.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    match_confidence=0.96,
                ),
            ],
        )

    sheets = FakeSheetsTransport(
        tracks_rows=[
            # Ready parent genre, missing subgenre/BPM/key -> parent_only_routing_ready MUST be True
            _make_tracks_row(**{"Original Filename": "r.mp3", "Genre": "Hardstyle", "Drive File ID": fid_ready}),
            # Unapproved parent correction (Dance / Club -> Hardstyle) -> MUST NOT be move_candidate_eligible
            _make_tracks_row(**{"Original Filename": "u.mp3", "Genre": "Dance / Club", "Drive File ID": fid_unappr}),
        ]
    )
    drive = FakeDriveTransport(
        folders={src_root: [], vlt_root: [{"id": "FLD_HS", "name": "Hardstyle"}], "FLD_HS": []},
        files={
            src_root: [
                {"id": fid_ready, "name": "r.mp3", "parents": [src_root]},
                {"id": fid_unappr, "name": "u.mp3", "parents": [src_root]},
            ]
        },
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, drive_reader=drive, export=False)
    fi_by_id = {r["file_id"]: r for r in res["folder_integrity"]["records"]}

    assert res["reconciliation"]["track_summaries"][fid_ready]["parent_only_routing_ready"] is True
    assert fi_by_id[fid_ready]["move_candidate_eligible"] is True

    assert fi_by_id[fid_unappr]["move_candidate_eligible"] is False
    assert "parent_correction_requires_acceptance_before_move" in fi_by_id[fid_unappr]["move_block_reasons"]


# ---------------------------------------------------------------------------
# Group 3: Duplicate/Missing IDs, Protection/Formula, Stale Approval Race,
#          State Registration Apply/Rollback, Checkpoint/Resume & Pilot Gates
# ---------------------------------------------------------------------------

def test_duplicate_missing_ids_protected_formula_and_queue_precondition_race(tmp_path: pathlib.Path) -> None:
    """Tests duplicate IDs, missing IDs, protected/formula cells, queue integrity, and live-cell race refusal."""
    cfg, db = _make_env(tmp_path)
    fid_dup = "FILE_DUP_ID_000001"
    fid_prot = "FILE_PROTECTED_002"
    fid_form = "FILE_FORMULA_00003"
    fid_corr = "FILE_CORRECTABLE_4"

    for fid in (fid_dup, fid_prot, fid_form, fid_corr):
        _insert_track(
            db,
            file_id=fid,
            name=f"Artist - {fid}.mp3",
            artist="Wildstylez",
            title=fid,
            isrc=f"NL888{fid[-6:]}",
            candidates=[
                Candidate(
                    provider="MusicBrainz",
                    source_family="musicbrainz",
                    title=fid,
                    artists=["Wildstylez"],
                    duration=210.0,
                    isrc=f"NL888{fid[-6:]}",
                    genre=["Hardstyle"],
                    verification="ISRC supported",
                    match_confidence=0.99,
                ),
                Candidate(
                    provider="Discogs release",
                    source_family="discogs",
                    title=fid,
                    artists=["Wildstylez"],
                    duration=210.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    match_confidence=0.96,
                ),
            ],
        )

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(**{"Original Filename": "dup1.mp3", "Genre": "Dance / Club", "Drive File ID": fid_dup}),
            _make_tracks_row(**{"Original Filename": "dup2.mp3", "Genre": "Dance / Club", "Drive File ID": fid_dup}),
            _make_tracks_row(**{"Original Filename": "noid.mp3", "Genre": "Techno", "Drive File ID": ""}),
            _make_tracks_row(**{"Original Filename": "prot.mp3", "Genre": "Dance / Club", "Drive File ID": fid_prot}),
            _make_tracks_row(**{"Original Filename": "form.mp3", "Genre": "=A6", "Drive File ID": fid_form}),
            _make_tracks_row(**{"Original Filename": "corr.mp3", "Genre": "Dance / Club", "Drive File ID": fid_corr}),
        ],
        # Protect row 5 (0-based row 4), column C (0-based col 2)
        protected_ranges=[
            {"range": {"startRowIndex": 4, "endRowIndex": 5, "startColumnIndex": 2, "endColumnIndex": 3}}
        ],
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, export=False)
    recs = {(r["file_id"], r["field"]): r for r in res["reconciliation"]["field_records"]}

    assert recs[(fid_dup, "genre")]["disposition"] == DISP_HOLD_INTEGRITY
    assert recs[(fid_prot, "genre")]["disposition"] == DISP_HOLD_INTEGRITY
    assert recs[(fid_form, "genre")]["disposition"] == DISP_HOLD_INTEGRITY
    assert recs[(fid_corr, "genre")]["disposition"] == DISP_PROPOSE_CORRECTION
    assert res["union_inventory"]["denominators"]["sheet_missing_id_rows"] == 1
    assert res["union_inventory"]["denominators"]["sheet_duplicate_id_keys"] == 1

    # Build standard v2.2.7 Sheet batch queue: ONLY fid_corr is eligible!
    queue = build_legacy_correction_sheet_queue(res["reconciliation"], res["sheet_inventory"])
    int_check = verify_queue_integrity(queue)
    assert int_check["valid"] is True, int_check
    assert queue["counts"]["rows"] == 1
    assert queue["batches"][0]["file_ids"] == [fid_corr]

    # Approve exact digest
    approval = approve_queue(queue, queue_sha256=queue["queue_sha256"])
    payload = batch_payload(queue, queue["batches"][0], approval=approval)
    assert payload["metadata_only"] is True

    # Simulate live-cell race: cell changed in Sheet before apply -> precondition MUST refuse ("changed")
    sheets.tracks_rows[5][2] = "Trance"
    live_snap = read_sheet_snapshot(sheets, cfg.sheet_id)
    obs = observations_from_snapshot(live_snap)
    pre = batch_precondition(queue["batches"][0], observations=obs)
    assert pre["status"] == "changed"


def test_state_registration_apply_idempotent_rollback_and_refusals(tmp_path: pathlib.Path) -> None:
    """Tests metadata-only DB state registration: digest gate, lock refusal, idempotent repeat, and full rollback."""
    cfg, db = _make_env(tmp_path)
    fid = "FILE_REG_TEST_0001"
    _insert_track(
        db,
        file_id=fid,
        name="Artist - Supported.mp3",
        artist="Headhunterz",
        title="Supported",
        isrc="NL3333300001",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Supported",
                artists=["Headhunterz"],
                duration=210.0,
                isrc="NL3333300001",
                genre=["Hardstyle"],
                verification="ISRC supported",
                match_confidence=0.99,
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Supported",
                artists=["Headhunterz"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence=0.95,
            ),
        ],
    )
    sheets = FakeSheetsTransport(
        tracks_rows=[_make_tracks_row(**{"Original Filename": "Supported.mp3", "Genre": "Hardstyle", "Drive File ID": fid})]
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, export=False)
    plan = build_state_registration_plan(res["reconciliation"])
    assert plan["total_eligible"] == 1
    assert plan["applied"] is False

    # Wrong digest refused
    bad = apply_approved_state_registrations(db, plan, confirm_sha256="bad_sha", dry_run=False)
    assert bad["status"] == "refused"

    # Dry-run succeeds with 0 mutations
    dr = apply_approved_state_registrations(db, plan, confirm_sha256=plan["plan_sha256"], dry_run=True)
    assert dr["status"] == "dry_run_ready"
    assert dr["applied"] == 0

    # Real approved apply writes via authority API + rollback manifest
    ap = apply_approved_state_registrations(db, plan, confirm_sha256=plan["plan_sha256"], dry_run=False)
    assert ap["status"] == "applied"
    assert ap["applied"] == 1
    with db._get_connection() as conn:
        fd_row = conn.execute(
            "SELECT value FROM field_decisions WHERE file_id = ? AND field_name = 'genre'", (fid,)
        ).fetchone()
    assert fd_row is not None and fd_row["value"] == "Hardstyle"

    # Idempotent repeat run -> noop
    rep = apply_approved_state_registrations(db, plan, confirm_sha256=plan["plan_sha256"], dry_run=False)
    assert rep["status"] == "noop"
    assert rep["skipped_noop"] == 1

    # Rollback restores exact prior state (row deleted since none existed before)
    rb = rollback_state_registrations(db, ap["manifest_id"])
    assert rb["status"] == "rolled_back"
    with db._get_connection() as conn:
        fd_after = conn.execute(
            "SELECT value FROM field_decisions WHERE file_id = ? AND field_name = 'genre'", (fid,)
        ).fetchone()
    assert fd_after is None

    # Manual lock added before apply -> refused!
    db.set_manual_field_lock(fid, "genre", "Hardstyle", source="manual")
    refused_lock = apply_approved_state_registrations(db, plan, confirm_sha256=plan["plan_sha256"], dry_run=False)
    assert refused_lock["status"] == "refused"
    assert refused_lock["refused"] == 1


def test_checkpoint_resume_invalidation_delta_pilot_gates_and_readonly_snapshot(tmp_path: pathlib.Path) -> None:
    """Tests crash/resume checkpoint reuse, stale invalidation, cross-run regressions, stratified pilot, blind gates, and RO snapshot."""
    cfg, db = _make_env(tmp_path)
    fid1 = "FILE_CP_TRACK_0001"
    fid2 = "FILE_CP_TRACK_0002"
    for fid in (fid1, fid2):
        _insert_track(
            db,
            file_id=fid,
            name=f"Track {fid}.mp3",
            artist="Wildstylez",
            title=fid,
            isrc=f"NL444{fid[-6:]}",
            candidates=[
                Candidate(
                    provider="MusicBrainz",
                    source_family="musicbrainz",
                    title=fid,
                    artists=["Wildstylez"],
                    duration=210.0,
                    isrc=f"NL444{fid[-6:]}",
                    genre=["Hardstyle"],
                    verification="ISRC supported",
                    match_confidence=0.99,
                ),
                Candidate(
                    provider="Discogs release",
                    source_family="discogs",
                    title=fid,
                    artists=["Wildstylez"],
                    duration=210.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    match_confidence=0.95,
                ),
            ],
        )

    # Verify read-only SQLite backup API snapshot preserves source byte-for-byte
    snap_info = create_readonly_sqlite_snapshot(cfg.db_path, tmp_path / "snap.db")
    assert snap_info["source_unchanged"] is True
    assert snap_info["integrity_check"].lower() == "ok"

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(**{"Original Filename": "t1.mp3", "Genre": "Hardstyle", "Drive File ID": fid1}),
            _make_tracks_row(**{"Original Filename": "t2.mp3", "Genre": "Dance / Club", "Drive File ID": fid2}),
        ]
    )
    exp_dir = tmp_path / "exp"
    r1 = execute_legacy_audit_workflow(
        db, cfg, sheets_reader=sheets, run_id="run_cp_01", export=True, export_dir=exp_dir
    )
    assert r1["manifest"]["checkpoint_stats"]["newly_audited"] == 2
    assert r1["manifest"]["checkpoint_stats"]["reused_unchanged"] == 0
    assert r1["manifest"]["durable_decision"] is False

    # Resume unchanged -> 100% reused without repeating work
    r2 = execute_legacy_audit_workflow(
        db, cfg, sheets_reader=sheets, run_id="run_cp_01", export=True, export_dir=exp_dir
    )
    assert r2["manifest"]["checkpoint_stats"]["reused_unchanged"] == 2
    assert r2["manifest"]["checkpoint_stats"]["stale_invalidated_re_audited"] == 0

    # Mutate one Sheet cell -> ONLY that track invalidated; cross-run delta detects regression!
    sheets.tracks_rows[0][2] = "=BROKEN"
    r3 = execute_legacy_audit_workflow(
        db,
        cfg,
        sheets_reader=sheets,
        run_id="run_cp_01",
        previous_reconciliation_path=r1["exported_files"]["field_reconciliation_json"],
        export=True,
        export_dir=exp_dir,
    )
    assert r3["manifest"]["checkpoint_stats"]["reused_unchanged"] == 1
    assert r3["manifest"]["checkpoint_stats"]["stale_invalidated_re_audited"] == 1
    delta = r3["manifest"]["cross_run_delta"]
    assert delta["has_previous_baseline"] is True
    assert delta["regression_count"] >= 1

    # Stratified pilot selection + blind gate evaluation (PASS vs ADVISORY)
    pilot = select_stratified_pilot(r1["reconciliation"], r1["folder_integrity"], target_size=10)
    assert pilot["selected_count"] == 2

    ev_advisory = evaluate_pilot_metrics(r1["reconciliation"])
    assert ev_advisory["gate_status"] == "ADVISORY"

    ev_pass = evaluate_pilot_metrics(
        r1["reconciliation"],
        blind_labels=[
            {"file_id": fid1, "field": "genre", "expected_value": "Hardstyle", "is_correct_legacy": True},
            {"file_id": fid2, "field": "genre", "expected_value": "Hardstyle", "is_correct_legacy": False},
        ],
    )
    assert ev_pass["gate_status"] == "PASS"
    assert ev_pass["correction_precision"] == 1.0
    assert ev_pass["false_correction_rate"] == 0.0
    assert ev_pass["retained_known_correct_rate"] == 1.0

    # Redaction strips exact IDs and secrets cleanly
    redacted = redact_for_public_report(
        {"id": fid1, "sheet": cfg.sheet_id, "secret": "sv_super_secret"},
        known_ids=[fid1, cfg.sheet_id],
        extra_secrets=["sv_super_secret"],
    )
    assert fid1 not in json.dumps(redacted)
    assert cfg.sheet_id not in json.dumps(redacted)
    assert "sv_super_secret" not in json.dumps(redacted)


# ---------------------------------------------------------------------------
# Group 4: Real CLI Entry Points, Menu Wiring (66-68) & Zero Production Mutation
# ---------------------------------------------------------------------------

def test_cli_entrypoints_menu_width_and_zero_db_mutation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies real CLI main() for legacy-audit, legacy-review, legacy-reconcile-preview, and Termux menu width."""
    cfg, db = _make_env(tmp_path)
    fid = "FILE_CLI_SMOKE_001"
    _insert_track(db, file_id=fid, name="CLI Smoke.mp3", artist="Headhunterz", title="CLI Smoke")

    pre_db_sha = hashlib.sha256(cfg.db_path.read_bytes()).hexdigest()
    exp_dir = tmp_path / "cli_exports"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))

    # 1. legacy-audit (default offline, read-only)
    rc1 = cli_main.main(["legacy-audit", "--run-id", "cli_smoke_01", "--export-dir", str(exp_dir)])
    assert rc1 == 0

    # 2. legacy-review (auto-discovers latest export without repeated manual path typing)
    rc2 = cli_main.main(["legacy-review", "--export-dir", str(exp_dir)])
    assert rc2 == 0

    # 3. legacy-reconcile-preview (state-registration & folder-integrity, read-only)
    rc3 = cli_main.main(["legacy-reconcile-preview", "--surface", "state-registration", "--export-dir", str(exp_dir)])
    assert rc3 == 0
    rc4 = cli_main.main(["legacy-reconcile-preview", "--surface", "folder-integrity", "--export-dir", str(exp_dir)])
    assert rc4 == 0

    # Confirm zero byte mutation to SQLite DB across all read-only CLI invocations
    post_db_sha = hashlib.sha256(cfg.db_path.read_bytes()).hexdigest()
    assert post_db_sha == pre_db_sha

    # Verify Termux menu advanced catalog stays <= 76 chars per line and includes options 66-68
    buf = io.StringIO()
    with redirect_stdout(buf):
        _print_advanced_menu(76)
    menu_text = buf.getvalue()
    assert "66." in menu_text
    assert "67." in menu_text
    assert "68." in menu_text
    for line in menu_text.splitlines():
        assert len(line) <= 76, f"Menu line exceeds 76 chars for Termux: {line!r}"

    # Verify menu option 67 dispatches cleanly without crashing
    answers = iter(["67", "", "", "5", "", "0"])
    with patch("builtins.input", side_effect=lambda _prompt="": next(answers)):
        main_menu(cfg, db)


def test_genre_subgenre_inconsistency_enharmonic_key_ai_only_and_partial_review_accounting(
    tmp_path: pathlib.Path,
) -> None:
    """Pins genre/subgenre mismatch, enharmonic key alias, AI-only non-promotion, and partial-review denominators."""
    cfg, db = _make_env(tmp_path)
    fid_mismatch = "FILE_SUB_MISMATCH_1"
    fid_enharm = "FILE_KEY_ENHARMON_2"
    fid_ai = "FILE_AI_ONLY_000003"

    _insert_track(db, file_id=fid_mismatch, name="Mismatch.mp3", artist="Artist M", title="Mismatch")
    _insert_track(
        db,
        file_id=fid_enharm,
        name="Enharmonic.mp3",
        artist="Artist E",
        title="Enharmonic",
        isrc="NL6660000002",
        candidates=[
            Candidate(
                provider="GetSongBPM",
                source_family="getsongbpm",
                title="Enharmonic",
                artists=["Artist E"],
                duration=210.0,
                key="12A",
                verification="Duration supported",
                match_confidence=0.95,
            )
        ],
    )
    # Persist a HIGH durable key decision matching 12A so enharmonic C#m normalizes cleanly
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'key', '12A', 'HIGH', 'HIGH_LOCKED', 'catalogue_verified', '2026-12-10T00:00:00Z')",
            (fid_enharm,),
        )
        conn.commit()

    _insert_track(
        db,
        file_id=fid_ai,
        name="AI Only.mp3",
        artist="Artist A",
        title="AI Only",
        candidates=[
            Candidate(
                provider="OpenRouter AI",
                source_family="openrouter",
                title="AI Only",
                artists=["Artist A"],
                genre=["Techno"],
                key="5A",
                verification="Text only",
            )
        ],
    )

    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(
                **{
                    "Original Filename": "Mismatch.mp3",
                    "Genre": "Hardstyle",
                    "Subgenre": "Frenchcore",
                    "BPM": "=BADFORMULA",
                    "Drive File ID": fid_mismatch,
                }
            ),
            _make_tracks_row(
                **{
                    "Original Filename": "Enharmonic.mp3",
                    "Genre": "Hardstyle",
                    "Key": "C#m",
                    "Drive File ID": fid_enharm,
                }
            ),
            _make_tracks_row(
                **{
                    "Original Filename": "AI Only.mp3",
                    "Genre": "Hardstyle",
                    "Drive File ID": fid_ai,
                }
            ),
        ]
    )
    res = execute_legacy_audit_workflow(db, cfg, sheets_reader=sheets, export=False)
    recs = {(r["file_id"], r["field"]): r for r in res["reconciliation"]["field_records"]}

    # Genre=Hardstyle + Subgenre=Frenchcore -> genre_subgenre_inconsistency & REVIEW_CONFLICT
    sub_r = recs[(fid_mismatch, "subgenre")]
    assert sub_r["disposition"] == DISP_REVIEW_CONFLICT
    assert "genre_subgenre_inconsistency" in sub_r["flags"]

    # Partial track review accounting: fid_mismatch has HOLD_INTEGRITY on BPM formula so NOT fully reviewed!
    tsum_m = res["reconciliation"]["track_summaries"][fid_mismatch]
    assert tsum_m["audited_present_fields"] == 3
    assert tsum_m["fully_reviewed_present_fields"] is False

    # Enharmonic C#m -> 12A alias normalization (not substantive correction)
    ek = recs[(fid_enharm, "key")]
    assert ek["disposition"] == DISP_RETAIN_SUPPORTED
    assert ek["change_kind"] == CHANGE_ALIAS_NORMALIZATION
    assert ek["canonical_prior_value"] == "12A"

    # AI-only candidate assertion is flagged and NEVER promoted to PROPOSE_CORRECTION or RETAIN_SUPPORTED
    ai_g = recs[(fid_ai, "genre")]
    assert "ai_assertion_not_independent_evidence" in ai_g["flags"]
    assert ai_g["disposition"] not in (DISP_PROPOSE_CORRECTION, DISP_RETAIN_SUPPORTED)
    assert ai_g["eligible_for_apply"] is False


def test_bpm_type_repair_surface_delegates_to_v2281_contract_and_preserves_queue_compat(
    tmp_path: pathlib.Path,
) -> None:
    """Verifies legacy-reconcile-preview --surface bpm-type-repair delegates directly to v2.2.8.1 without a second executor."""
    from musicvault.cli.v225 import discover_sheet_queues

    cfg, db = _make_env(tmp_path)
    fid = "FILE_BPM_STR_00001"
    _insert_track(db, file_id=fid, name="BPM String.mp3", artist="Artist", title="BPM String")
    sheets = FakeSheetsTransport(
        tracks_rows=[
            _make_tracks_row(
                **{
                    "Original Filename": "BPM String.mp3",
                    "Genre": "Hardstyle",
                    "BPM": "155",
                    "Drive File ID": fid,
                }
            )
        ],
        bpm_raw_types={2: ("string", "155")},
    )
    exp_dir = tmp_path / "bpm_exp"
    cfg.set("EXPORT_DIR", str(exp_dir))
    res = run_legacy_reconcile_preview(
        cfg,
        db,
        surface="bpm-type-repair",
        file_ids=[fid],
        export_dir=exp_dir,
        sheets_override=sheets,
    )
    assert res["status"] == "queued"
    q = res["queue"]
    assert q["type_only_repair"] is True
    assert verify_queue_integrity(q)["valid"] is True
    discovered = discover_sheet_queues(exp_dir)
    assert len(discovered["queues"]) == 1
    assert discovered["queues"][0]["compatible"] is True


def test_read_live_drive_inventory_handles_real_drive_service_dict_folder_map() -> None:
    """Pins compatibility with real DriveService.get_children_folders() returning Dict[str, List[str]]."""

    class _RealShapedDrive:
        def get_children_folders(self, parent_id: str) -> Dict[str, List[str]]:
            mapping: Dict[str, Dict[str, List[str]]] = {
                "SRC_ROOT": {"SubInbox": ["SRC_SUB_1"]},
                "SRC_SUB_1": {},
                "VLT_ROOT": {"Hardstyle": ["VLT_HS_1"]},
                "VLT_HS_1": {"Rawstyle": ["VLT_HS_RAW_1"]},
                "VLT_HS_RAW_1": {},
            }
            return mapping.get(parent_id, {})

        def list_audio_children(self, parent_id: str) -> List[Dict[str, Any]]:
            files: Dict[str, List[Dict[str, Any]]] = {
                "SRC_SUB_1": [{"id": "FILE_SRC_NESTED_01", "name": "a.mp3", "parents": ["SRC_SUB_1"]}],
                "VLT_HS_RAW_1": [{"id": "FILE_VLT_NESTED_02", "name": "b.mp3", "parents": ["VLT_HS_RAW_1"]}],
            }
            return files.get(parent_id, [])

    inv = read_live_drive_inventory(_RealShapedDrive(), "SRC_ROOT", "VLT_ROOT")
    assert inv["measured"] is True
    assert inv["listing_complete"] is True
    assert inv["source_ids"] == ["FILE_SRC_NESTED_01"]
    assert inv["vault_ids"] == ["FILE_VLT_NESTED_02"]
    assert inv["files_by_id"]["FILE_VLT_NESTED_02"]["ancestry_names"] == ["Hardstyle", "Rawstyle"]
    assert inv["files_by_id"]["FILE_VLT_NESTED_02"]["ancestry_ids"] == ["VLT_ROOT", "VLT_HS_1", "VLT_HS_RAW_1"]


