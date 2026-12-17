"""Synthetic legacy v2 fixture helpers for isolated V3 tests (no real DB, no credentials)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, Any

from musicvault.v3.config import V3Config
from musicvault.v3.schema import V3Database

LEGACY_SHEET_ID = "1Dl1UR35uyEC0g7lHKYL1gEbxu7LV2I1t6mHw2QSWUPE"


def make_legacy_db(path: Path) -> Path:
    con = sqlite3.connect(path)
    try:
        _populate_legacy_db(con)
    finally:
        con.close()
    return path


def _populate_legacy_db(con) -> None:
    con.executescript(
        """
        CREATE TABLE schema_migrations(version INTEGER, applied_utc TEXT, name TEXT);
        INSERT INTO schema_migrations VALUES (4, '2026-01-01T00:00:00Z', 'test');
        CREATE TABLE tracks(
            file_id TEXT PRIMARY KEY, name TEXT, artist TEXT, title TEXT, version TEXT,
            embedded_bpm REAL, embedded_key TEXT, embedded_genre TEXT, embedded_isrc TEXT,
            md5 TEXT, size INTEGER, duration REAL, mime_type TEXT, is_live_source INTEGER DEFAULT 0,
            parent_id TEXT, observed_parent_id TEXT, configured_source_id TEXT,
            content_stale INTEGER DEFAULT 0, quarantined INTEGER DEFAULT 0, quarantine_reason TEXT,
            identity_origin TEXT, record_origin TEXT, scan_generation INTEGER DEFAULT 0
        );
        CREATE TABLE candidates(
            id INTEGER PRIMARY KEY, file_id TEXT, provider TEXT, source_family TEXT,
            bpm REAL, key TEXT, genre_json TEXT, url TEXT, content_version TEXT,
            match_confidence TEXT, verification TEXT
        );
        CREATE TABLE candidate_provenance(
            candidate_id INTEGER PRIMARY KEY, genre_evidence_kind TEXT, source_metadata_json TEXT,
            release_year INTEGER, raw_source_genre_json TEXT
        );
        CREATE TABLE field_decisions(
            id INTEGER PRIMARY KEY, file_id TEXT, field_name TEXT, value TEXT,
            level TEXT, state TEXT, reason TEXT
        );
        CREATE TABLE manual_field_locks(
            file_id TEXT, field_name TEXT, value TEXT, source TEXT, note TEXT, actor TEXT, created_utc TEXT
        );
        CREATE TABLE root_membership(
            role TEXT, root_id TEXT, file_id TEXT, parent_id TEXT, path_json TEXT,
            scan_id INTEGER DEFAULT 0, ambiguous INTEGER DEFAULT 0
        );
        CREATE TABLE acoustic_analyses(
            file_id TEXT PRIMARY KEY, status TEXT, bpm REAL, key TEXT, provider TEXT, source_family TEXT
        );
        """
    )
    tracks = [
        # f1: acoustic-only track (must never be promoted)
        ("f1", "Acoustic Only.wav", "Alpha", "Acoustic Only", "v1", None, None, None, "", "md5-a", 10, 200.0, "audio/wav", 1, "src-parent", "src-parent", "src-root", 0, 0, "", "embedded", "live", 1),
        # f2: independently corroborated reference + embedded
        ("f2", "Act of Rage - Living Fast.flac", "Act of Rage", "Living Fast", "v1", 158, "11A", "Hardstyle", "", "md5-shared", 20, 240.0, "audio/flac", 1, "src-parent", "src-parent", "src-root", 0, 0, "", "embedded", "live", 1),
        # f3: exact-byte duplicate copy sharing md5+recording
        ("f3", "Living Fast copy.flac", "Act of Rage", "Living Fast", "v1", None, None, None, "", "md5-shared", 20, 240.0, "audio/flac", 1, "src-parent", "src-parent", "src-root", 0, 0, "", "embedded", "live", 1),
        # f4: acoustic-only BPM/key (must be excluded, held/missing)
        ("f4", "Da Tweekaz - Escape.wav", "Da Tweekaz", "Escape", "v1", None, None, "Techno", "", "md5-e", 15, 210.0, "audio/wav", 1, "src-parent", "src-parent", "src-root", 0, 0, "", "embedded", "live", 1),
        # f5: manual lock authoritative with conflicting catalogue evidence, in vault
        ("f5", "Owner Lock.wav", "Owner", "Locked Track", "v1", None, None, None, "", "md5-lock", 12, 180.0, "audio/wav", 0, "vault-top", "vault-top", "", 0, 0, "", "embedded", "live", 0),
        # f6: source track with accepted parent only (for organisation planning)
        ("f6", "Route Me.wav", "Router", "Route Me", "v1", None, None, "Hardstyle", "", "md5-r", 12, 180.0, "audio/wav", 1, "src-parent", "src-parent", "src-root", 0, 0, "", "embedded", "live", 1),
    ]
    con.executemany(
        "INSERT INTO tracks(file_id,name,artist,title,version,embedded_bpm,embedded_key,embedded_genre,embedded_isrc,md5,size,duration,mime_type,is_live_source,parent_id,observed_parent_id,configured_source_id,content_stale,quarantined,quarantine_reason,identity_origin,record_origin,scan_generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        tracks,
    )
    con.executemany(
        "INSERT INTO candidates(id,file_id,provider,source_family,bpm,key,genre_json,url,content_version,match_confidence,verification) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "f1", "Local Acoustic DSP", "local_acoustic", 150, "10B", json.dumps(["Hardstyle"]), "", "v1", "exact", "exact_file"),
            (2, "f4", "Local Acoustic DSP", "local_acoustic", 170, "9A", json.dumps(["Hardstyle"]), "", "v1", "exact", "exact_file"),
            (3, "f2", "Discogs release", "discogs", 158, "11A", json.dumps(["Hardstyle", "Rawstyle"]), "https://example.invalid/discogs/f2", "v1", "exact", "ISRC supported"),
            (4, "f2", "MusicBrainz recording", "musicbrainz", 158, "11A", json.dumps(["Hardstyle"]), "https://example.invalid/mb/f2", "v1", "exact", "ISRC supported"),
            (5, "f5", "Discogs release", "discogs", 160, "6A", json.dumps(["Techno"]), "https://example.invalid/discogs/f5", "v1", "exact", "ISRC supported"),
            (6, "f6", "Discogs release", "discogs", None, "", json.dumps(["Hardstyle"]), "https://example.invalid/discogs/f6", "v1", "exact", "ISRC supported"),
        ],
    )
    con.executemany(
        "INSERT INTO candidate_provenance(candidate_id,genre_evidence_kind,source_metadata_json,release_year,raw_source_genre_json) VALUES (?,?,?,?,?)",
        [
            (3, "track_level_catalogue_genre", "discogs:test", 2024, '["Hardstyle"]'),
            (4, "track_level_catalogue_genre", "mb:test", 2024, '["Hardstyle"]'),
            (5, "track_level_catalogue_genre", "discogs:test", 2024, '["Techno"]'),
            (6, "track_level_catalogue_genre", "discogs:test", 2024, '["Hardstyle"]'),
        ],
    )
    con.execute(
        "INSERT INTO field_decisions(id,file_id,field_name,value,level,state,reason) VALUES (1,'f4','key','9A','MEDIUM','ACCEPTED','local_acoustic')"
    )
    con.executemany(
        "INSERT INTO manual_field_locks(file_id,field_name,value,source,note,actor,created_utc) VALUES (?,?,?,?,?,?,?)",
        [("f5", "bpm", "160", "manual", "owner lock", "owner", "2026-01-01T00:00:00Z"), ("f5", "genre", "Hardstyle", "manual", "owner lock", "owner", "2026-01-01T00:00:00Z")],
    )
    con.executemany(
        "INSERT INTO root_membership(role,root_id,file_id,parent_id,path_json,scan_id,ambiguous) VALUES (?,?,?,?,?,?,?)",
        [
            ("source", "src-root", "f1", "src-parent", json.dumps(["Unsorted", "Acoustic Only.wav"]), 1, 0),
            ("source", "src-root", "f2", "src-parent", json.dumps(["Unsorted", "Act of Rage - Living Fast.flac"]), 1, 0),
            ("source", "src-root", "f3", "src-parent", json.dumps(["Unsorted", "Living Fast copy.flac"]), 1, 0),
            ("source", "src-root", "f4", "src-parent", json.dumps(["Unsorted", "Da Tweekaz - Escape.wav"]), 1, 0),
            ("source", "src-root", "f6", "src-parent", json.dumps(["Unsorted", "Route Me.wav"]), 1, 0),
            ("vault", "vault-root", "f5", "vault-top", json.dumps(["Music Vault", "Old", "Owner Lock.wav"]), 1, 0),
        ],
    )
    con.executemany(
        "INSERT INTO acoustic_analyses(file_id,status,bpm,key,provider,source_family) VALUES (?,?,?,?,?,?)",
        [("f1", "completed", 150, "10B", "Local Acoustic DSP", "local_acoustic"), ("f4", "completed", 170, "9A", "Local Acoustic DSP", "local_acoustic")],
    )
    con.commit()


def make_v3_config(tmp_path: Path) -> V3Config:
    return V3Config(tmp_path / "v3cfg", db_path=tmp_path / "v3.db")
