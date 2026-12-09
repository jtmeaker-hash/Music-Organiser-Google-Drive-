"""v2.2.4 end-to-end production-shape test: evidence → authority → Sheet → folder planning.

The fixture is built from the production findings, not from the earlier fixtures: a resolved BPM
waiting to be transferred, a durable key with no fresh candidate, a durable value that disagrees with
new evidence, a populated Sheet cell, a manual lock, an unresolved stored conflict, a source track, an
existing Vault track and a file with no recording identity.
"""
from __future__ import annotations

import pytest

from musicvault.cli.v223 import run_guided_advancement, run_parent_routing_audit, run_suggested_subgenre
from musicvault.config import Config
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.master_sheets import build_master_sheet_plan
from musicvault.core.sheets_sync import build_tracks_write_preview
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.sheets import validate_and_index_tracks_sheet
from .test_v207_sheets_pilot import HEADERS

ARTIST = "Coone, Da Tweekaz & Hard Driver"
TITLE = "Falling Angels"


def _setup(tmp_path, monkeypatch) -> tuple[Config, Database]:
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(tmp_path))
    cfg = Config(tmp_path)
    cfg.set("SHEET_ID", "sheet_v224_integration")
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return cfg, db


def _track(
    db: Database,
    fid: str,
    *,
    artist: str = ARTIST,
    title: str = TITLE,
    origin: str = "source",
) -> Track:
    track = Track(
        fid,
        f"{artist or 'Unknown'} - {title or 'Unknown'}.flac",
        is_live_source=origin == "source",
        record_origin=origin,
        metadata=TrackMetadata(
            version="v1",
            artist=artist,
            title=title,
            duration=200.0,
            identity_origin="embedded" if artist and title else "",
        ),
    )
    db.save_track(track)
    return track


def _acoustic(
    db: Database,
    fid: str,
    *,
    bpm: float | None = 150.0,
    key: str | None = "8A",
    confidence: str = "MEDIUM",
) -> None:
    db.save_candidates(
        fid,
        [
            Candidate(
                provider="Local Acoustic DSP",
                title=TITLE,
                artists=[ARTIST],
                duration=200.0,
                bpm=bpm,
                key=key,
                verification="Duration supported",
                source_family="local_acoustic",
                content_version="v1",
                match_confidence="exact",
                source_metadata={
                    "analyzer_version": "2.2.0",
                    "bpm_confidence": confidence,
                    "key_confidence": confidence if key else "",
                },
            )
        ],
        content_version="v1",
    )
    if bpm is not None:
        with db._get_connection() as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO acoustic_analyses "
                "(file_id, content_version, status, raw_bpm, bpm, bpm_confidence, "
                "bpm_prominence, bpm_window_spread, analyzer_version) "
                "VALUES (?, 'v1', 'completed', ?, ?, ?, 0.55, 1.0, '2.2.0')",
                (fid, float(bpm), int(round(bpm)), confidence),
            )


def _decision(
    db: Database, fid: str, field: str, value: object, *, level: str, state: str, reason: str = ""
) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, '2026-12-09T00:00:00Z')",
            (fid, field, str(value), level, state, reason or "seeded"),
        )


def _conflict(db: Database, fid: str, field: str, existing: object, incoming: object) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO metadata_conflicts "
            "(file_id, field_name, existing_value, incoming_value, existing_source, "
            "incoming_source, version, created_utc, resolved) "
            "VALUES (?, ?, ?, ?, 'embedded', 'catalogue', 'v1', '2026-12-09T00:00:00Z', 0)",
            (fid, field, str(existing), str(incoming)),
        )


def _row(fid: str, name: str, *, bpm: str = "", key: str = "") -> list[str]:
    return [
        name, "Unsorted", "Unclassified", "Needs Review", bpm, key, "", "",
        "FLAC", "20", "", "PENDING", "", "", fid, "",
    ]


def _fixture(cfg: Config, db: Database) -> tuple[dict, dict]:
    """Nine production-shaped tracks and the Sheet rows that describe them."""
    names: dict[str, str] = {}
    rows: list[list[str]] = []
    entries: list[tuple[int, str, str]] = []
    cells: dict[str, tuple[str, str]] = {}

    def add(fid: str, name: str, bpm: str = "", key: str = "") -> None:
        names[fid] = name
        cells[fid] = (bpm, key)
        entries.append((len(entries) + 2, fid, name))
        rows.append(_row(fid, name, bpm=bpm, key=key))

    # 1. A resolved BPM and a resolved key waiting to be transferred into empty Sheet cells.
    add("fid_transfer", f"{ARTIST} - {TITLE}.flac")
    _track(db, "fid_transfer")
    _acoustic(db, "fid_transfer", bpm=150.0, key="8A")
    _decision(db, "fid_transfer", "bpm", 150, level="HIGH", state="HIGH_LOCKED", reason="durable_decision:local_acoustic")

    # 2. An existing Vault track whose durable key has no fresh candidate at all.
    add("fid_vault_key", f"{ARTIST} - {TITLE} (Vault).flac")
    _track(db, "fid_vault_key", title=f"{TITLE} (Vault)", origin="vault")
    _acoustic(db, "fid_vault_key", bpm=150.0, key=None)
    _decision(
        db,
        "fid_vault_key",
        "key",
        "8A",
        level="MEDIUM",
        state="MEDIUM_PROVISIONAL",
        reason="key_recovery:acoustic:local_acoustic:own_file:MEDIUM",
    )

    # 3. New evidence with no durable authority: a genuine discovery.
    add("fid_new", f"{ARTIST} - New Evidence.flac")
    _track(db, "fid_new", title="New Evidence")
    _acoustic(db, "fid_new", bpm=176.0, key="9A")

    # 4. A durable BPM that disagrees with new evidence: held, never overwritten.
    add("fid_conflict", f"{ARTIST} - Durable Conflict.flac")
    _track(db, "fid_conflict", title="Durable Conflict")
    _acoustic(db, "fid_conflict", bpm=145.0)
    _decision(db, "fid_conflict", "bpm", 128, level="HIGH", state="HIGH_LOCKED")

    # 5. A populated Sheet BPM that disagrees with new evidence: preserved.
    add("fid_populated", f"{ARTIST} - Populated.flac", bpm="174")
    _track(db, "fid_populated", title="Populated")
    _acoustic(db, "fid_populated", bpm=176.0)

    # 6. A manual key lock that new acoustic evidence must not override.
    add("fid_locked", f"{ARTIST} - Locked.flac")
    _track(db, "fid_locked", title="Locked")
    _acoustic(db, "fid_locked", bpm=150.0, key="5A")
    db.set_manual_field_lock("fid_locked", "key", "9A", source="manual", note="owner choice")

    # 7. An unresolved stored conflict for BPM.
    add("fid_meta_conflict", f"{ARTIST} - Meta Conflict.flac")
    _track(db, "fid_meta_conflict", title="Meta Conflict")
    _acoustic(db, "fid_meta_conflict", bpm=140.0)
    _conflict(db, "fid_meta_conflict", "bpm", 140, 145)

    # 8. No recording identity at all: a MEDIUM acoustic value cannot decide the file.
    add("fid_no_identity", "Unknown - Unknown.flac")
    _track(db, "fid_no_identity", artist="", title="", origin="vault")
    _acoustic(db, "fid_no_identity", bpm=160.0)

    raw = {row_num: rows[i] for i, (row_num, _fid, _name) in enumerate(entries)}
    index = validate_and_index_tracks_sheet(HEADERS, rows)
    return {"index": index, "raw": raw, "names": names, "cells": cells}, {"entries": entries, "rows": rows}


def _plan(cfg: Config, db: Database, fixture: dict):
    return build_master_sheet_plan(
        db,
        cfg,
        fixture["index"],
        raw_rows_by_num=fixture["raw"],
        fields="all",
    )


def _changes(plan, fid: str) -> dict:
    for row in plan["rows"]:
        if row["file_id"] == fid:
            return {change["field"]: change for change in row["field_changes"]}
    return {}


def _held(plan, code: str) -> list[dict]:
    return [item for item in plan["authority_held"] if item.get("code") == code]


def test_authority_is_consumed_and_every_write_is_classified(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fixture, _meta = _fixture(cfg, db)
    plan = _plan(cfg, db, fixture)
    outcomes = plan["outcomes"]
    summary = plan["summary"]

    # A durable value reaches the Sheet as a transfer, not as a new discovery.
    transfer = _changes(plan, "fid_transfer")
    assert "bpm" in transfer
    assert transfer["bpm"]["category"] == "existing_transferred"
    assert transfer["bpm"]["authority_transfer"] is True
    assert transfer["bpm"]["decision_state"] == "HIGH_LOCKED"

    # A durable key with no fresh candidate is still proposed, and the key review state is not
    # "missing evidence" any more.
    vault_key = _changes(plan, "fid_vault_key")
    assert "key" in vault_key, "a durable key must be transferred even with no key candidate"
    assert vault_key["key"]["category"] == "existing_transferred"
    assert vault_key["key"]["decision_state"] == "MEDIUM_PROVISIONAL"
    assert "8A" == vault_key["key"]["after"]

    # New evidence with no durable authority is the only new discovery for that file.
    new_changes = _changes(plan, "fid_new")
    assert new_changes["bpm"]["category"] == "newly_resolved"

    # The four conflicts are held, each with its own reason.
    assert _held(plan, "durable_conflict"), "a durable value must hold a disagreeing proposal"
    assert _held(plan, "unresolved_metadata_conflict")
    assert _held(plan, "manual_lock")
    assert _held(plan, "unresolved_recording_identity")
    assert "bpm" not in _changes(plan, "fid_conflict")
    assert "bpm" not in _changes(plan, "fid_populated")
    assert "key" not in _changes(plan, "fid_locked")

    # Existing Vault tracks stay in scope, next to source tracks.
    planned_ids = {row["file_id"] for row in plan["rows"]}
    assert "fid_transfer" in planned_ids
    assert "fid_vault_key" in planned_ids

    # The categories add up to the metadata writes, and review cells are counted apart.
    category_total = sum(summary["write_categories"].values())
    assert category_total == summary["eligible_field_updates"]
    assert summary["supporting_review_cells"] == max(
        0, sum(len(row["cell_writes"]) for row in plan["rows"]) - summary["eligible_field_updates"]
    )
    assert outcomes["existing_metadata_transferred"] >= 2
    assert outcomes["newly_resolved_metadata"] >= 1
    assert summary["authority_complete"] is True

    # Per-field approval plans exist with their own digests.
    field_plans = outcomes["field_plans"]
    assert field_plans["bpm"]["rows"] >= 2
    assert field_plans["key"]["rows"] >= 1
    assert field_plans["bpm"]["sub_plan_sha256"] != field_plans["key"]["sub_plan_sha256"]
    assert field_plans["bpm"]["executable"] is True


def test_a_failed_authority_lookup_fails_closed(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fixture, _meta = _fixture(cfg, db)

    from musicvault.core import sheets_sync

    real = sheets_sync.load_field_authority

    def broken(db_arg, ids, **kwargs):
        value = dict(real(db_arg, ids, **kwargs))
        value["complete"] = False
        value["errors"] = [{"table": "field_decisions", "error": "OperationalError: locked"}]
        return value

    monkeypatch.setattr(sheets_sync, "load_field_authority", broken)
    plan = _plan(cfg, db, fixture)
    summary = plan["summary"]
    assert summary["authority_complete"] is False
    assert summary["authority_lookup_failed"] == 1
    assert plan["row_count"] == 0, "no field may be written through a failed authority lookup"
    assert summary["eligible_field_updates"] == 0
    assert summary["authority_held_by_reason"]["authority_lookup_failed"] > 0
    assert plan["outcomes"]["authority_lookup_errors"]


def test_a_disabled_provider_cannot_supply_a_field(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "hdrr")
    fixture, _meta = _fixture(cfg, db)
    db.save_candidates(
        "fid_new",
        [
            Candidate(
                provider="HDRR",
                title="New Evidence",
                artists=[ARTIST],
                duration=200.0,
                genre=["Hardstyle", "Rawstyle"],
                verification="Text only",
                source_family="hdrr",
                content_version="v1",
                match_confidence="exact",
                source_metadata={"genre_provenance_status": "artist_level_catalogue_genre"},
            )
        ],
        content_version="v1",
    )
    plan = _plan(cfg, db, fixture)
    assert plan["outcomes"]["field_outcomes"]["subgenre"]["proposed"] == 0


def test_guided_advancement_refuses_an_unapproved_run(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fixture, _meta = _fixture(cfg, db)
    plan = run_guided_advancement(cfg, db, scope="all")
    assert plan.get("mode") == "guided_advancement_plan"
    assert plan.get("safe_plan_sha256")
    steps = {step["step"]: step for step in plan.get("steps") or []}
    assert "persist_safe_evidence" in steps
    assert steps["persist_safe_evidence"]["mode"] == "local_write"

    # A correction or a conflict is never part of the safe plan.
    summary = steps["persist_safe_evidence"]["counts"]
    assert summary["excluded_corrections"] >= 0
    assert summary["excluded_conflicts"] >= 1

    refused = run_guided_advancement(cfg, db, scope="all", apply=True, approval="not-the-digest")
    assert refused.get("state") == "refused"
    assert refused.get("reason") == "approval_mismatch"


def test_parent_routing_reconciles_every_track_by_file_id(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fixture, _meta = _fixture(cfg, db)
    payload = run_parent_routing_audit(cfg, db, scope="all")
    audit = payload["audit"]
    assert audit["tracks"] == len(fixture["index"].unique_rows_by_id)
    assert audit["reconciliation"]["balanced"] is True
    assert audit["writes"] == 0
    reconciliation = payload["reconciliation"]
    assert "causes" in reconciliation
    assert reconciliation["recoverable_count"] + reconciliation["irreducible_count"] == reconciliation["blocked"]
    safe_plan = payload["safe_plan"]
    assert safe_plan.get("plan_sha256")
    assert safe_plan["policy"]["subgenre_required"] is False


def test_suggested_subgenre_is_read_only_and_optional(tmp_path, monkeypatch):
    cfg, db = _setup(tmp_path, monkeypatch)
    fixture, _meta = _fixture(cfg, db)
    report = run_suggested_subgenre(cfg, db, scope="all")
    assert report["writes"] == 0
    assert report["safety"]["subgenre_optional"] is True
    assert report["safety"]["parent_permission_independent"] is True
    assert report["permissions"]["parent_genre"]["hdrr_permitted"] is False
    for track in report["tracks"]:
        assert track["suggestions"] == [] or track["editable"] is True
