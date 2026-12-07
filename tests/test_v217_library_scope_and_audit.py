"""v2.1.7 P0A: one library-scope contract and a read-only full-library audit.

The device library is not "2,295 source files"; it is the deduplicated exact-ID union of the source
root and a Vault that already holds 1,394 files. These tests pin that union, the placement axes that
must stay separate (parent correct vs nested vs wrong vs unknown), and the promise that the audit
writes nothing and treats an unmeasured check as unmeasured rather than as a pass.

Everything here is local and synthetic: an in-memory Drive listing, a temporary SQLite database, no
Google client, no network, no provider call.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.inventory import scan_root
from musicvault.core.library_audit import (
    AUDIT_VERSION,
    PLACEMENT_OUTSIDE_ROOTS,
    PLACEMENT_OVERLAP,
    PLACEMENT_PARENT_CORRECT,
    PLACEMENT_PARENT_CORRECT_NESTED,
    PLACEMENT_PARENT_CORRECTION,
    PLACEMENT_SOURCE_HELD,
    PLACEMENT_SOURCE_READY,
    PLACEMENT_UNKNOWN,
    audit_csv_rows,
    audit_summary_lines,
    build_library_audit,
    classify_placement,
    write_audit_exports,
)
from musicvault.core.library_scope import (
    SCOPE_ALL,
    SCOPE_SOURCE,
    SCOPE_VAULT,
    describe_scope,
    membership_clause,
    membership_sql_literal,
    normalize_scope,
    scope_locations,
    scope_roles,
)
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata

VAULT_HS = "VAULT_HS"
VAULT_HC = "VAULT_HC"
VAULT_SUB = "VAULT_SUB"
VAULT_UNKNOWN = "VAULT_UNKNOWN"


def _candidate(genre="Hardstyle", *, version="v1", confidence_kind="recording_specific"):
    return Candidate(
        provider="SonoVault",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        verification="Duration supported",
        source_family="sonovault",
        match_confidence="exact",
        genre_evidence_kind=confidence_kind,
        content_version=version,
    )


def _item(file_id: str, parent_id: str, name: str = "Artist - Track.flac"):
    return {
        "id": file_id,
        "name": name,
        "parents": [parent_id],
        "scanned_parent": parent_id,
        "md5Checksum": "v1",
        "mimeType": "audio/flac",
    }


class ListingDrive:
    """Drive whose inventory is exactly the per-root listing the test supplies."""

    def __init__(self, listings):
        self.listings = {str(k): list(v) for k, v in listings.items()}

    def scan_inventory(self, root_id):
        return iter(self.listings.get(str(root_id), []))


def _seed(tmp_path, listings, *, genres=None, research=None):
    config = Config(tmp_path)
    db = Database(config.db_path)
    drive = ListingDrive(
        {
            config.source_folder_id: listings.get("source", []),
            config.vault_folder_id: listings.get("vault", []),
        }
    )
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    genres = genres or {}
    research = research or {}
    seen = []
    for bucket in ("source", "vault"):
        for entry in listings.get(bucket, []):
            if entry["id"] not in seen:
                seen.append(entry["id"])
    for fid in seen:
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title="Track", duration=180.0),
        )
        status = research.get(fid, "success")
        candidates = [] if status != "success" else [_candidate(genres.get(fid, "Hardstyle"))]
        db.update_research_result(
            fid,
            status=status,
            version="v1",
            candidates=candidates,
            provider_calls={"_meta": {"lookup_complete": True}},
            research_incomplete=False,
        )
    return config, db


def _by_id(report):
    return {r["file_id"]: r for r in report["records"]}


# --------------------------------------------------------------------------- scope contract


def test_scope_normalises_every_existing_spelling():
    assert normalize_scope("source") == SCOPE_SOURCE
    assert normalize_scope("destination") == SCOPE_VAULT
    assert normalize_scope("vault") == SCOPE_VAULT
    assert normalize_scope("library") == SCOPE_ALL
    assert normalize_scope("both") == SCOPE_ALL
    assert normalize_scope("") == SCOPE_ALL
    with pytest.raises(ValueError):
        normalize_scope("everything")


def test_scope_default_is_explicit_for_legacy_callers():
    # A mutating caller passes its own legacy default; blank must not silently widen it.
    assert normalize_scope("", default=SCOPE_SOURCE) == SCOPE_SOURCE


def test_scope_roles_and_locations_are_the_same_three_ideas():
    assert scope_roles(SCOPE_SOURCE) == ("source",)
    assert scope_roles(SCOPE_VAULT) == ("destination",)
    assert scope_roles(SCOPE_ALL) == ("source", "destination")
    assert scope_locations("source") == ("source_only", "both")
    assert scope_locations("destination") == ("destination_only", "both")
    assert set(scope_locations("library")) == {
        "source_only",
        "destination_only",
        "both",
        "unmapped",
        "stale_root",
    }
    described = describe_scope("vault")
    assert described["includes_source"] is False and described["includes_vault"] is True


def test_membership_clause_binds_only_the_fixed_roles():
    clause, params = membership_clause("all")
    assert "root_membership" in clause and "role IN (?, ?)" in clause
    assert params == ("source", "destination")
    literal = membership_sql_literal("all")
    assert "'source', 'destination'" in literal


# --------------------------------------------------------------------------- selectors


def test_vault_only_track_is_selectable_only_with_an_explicit_scope(tmp_path):
    # No hydration: every freshly scanned record is still pending, so the queue is non-empty.
    config = Config(tmp_path)
    db = Database(config.db_path)
    drive = ListingDrive(
        {
            config.source_folder_id: [_item("SRC1", config.source_folder_id)],
            config.vault_folder_id: [_item("VAULT1", config.vault_folder_id)],
        }
    )
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    legacy = [t.file_id for t in db.get_live_tracks_for_hydration(10)]
    assert "SRC1" in legacy
    assert "VAULT1" not in legacy
    vault_scope = [t.file_id for t in db.get_live_tracks_for_hydration(10, scope="vault")]
    assert vault_scope == ["VAULT1"]
    all_scope = {t.file_id for t in db.get_live_tracks_for_hydration(10, scope="all")}
    assert all_scope == {"SRC1", "VAULT1"}


def test_unknown_scope_is_rejected_rather_than_widened(tmp_path):
    _config, db = _seed(tmp_path, {"source": [_item("SRC1", "SOURCE")], "vault": []})
    with pytest.raises(ValueError):
        db.get_live_tracks_for_hydration(10, scope="everything")
    with pytest.raises(ValueError):
        db.get_live_tracks_for_research(10, scope="everything")


# --------------------------------------------------------------------------- audit placement


def _library(tmp_path):
    """Source + Vault library with one file in every placement bucket."""
    config = Config(tmp_path)
    listings = {
        "source": [
            _item("S_READY", config.source_folder_id),
            _item("S_HELD", config.source_folder_id),
            _item("OVERLAP", config.source_folder_id),
            _item("OUTSIDE", config.source_folder_id),
            _item(
                "FNAME",
                config.source_folder_id,
                name="Artist - Track (Official Audio) [Free DL] 320kbps.flac",
            ),
        ],
        "vault": [
            _item("V_TOP", VAULT_HS),
            _item("V_SUB", VAULT_SUB),
            _item("V_WRONG", VAULT_HC),
            _item("V_ROOT", config.vault_folder_id),
            _item("V_UNKNOWN", VAULT_UNKNOWN),
            _item("OVERLAP", VAULT_HS),
            _item("OUTSIDE", VAULT_HC),
        ],
    }
    genres = {"V_UNKNOWN": "", "S_HELD": "Hardstyle"}
    research = {"S_HELD": "no_match"}
    return _seed(tmp_path, listings, genres=genres, research=research)


def test_audit_separates_every_placement_axis(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC]},
        vault_folder_parents={VAULT_SUB: VAULT_HS},
    )
    records = _by_id(report)
    assert records["V_TOP"]["placement"] == PLACEMENT_PARENT_CORRECT
    assert records["V_SUB"]["placement"] == PLACEMENT_PARENT_CORRECT_NESTED
    assert records["V_SUB"]["nested"] is True
    # A correctly nested subfolder is a success and is never a correction target.
    assert records["V_SUB"]["placement"] != PLACEMENT_PARENT_CORRECTION
    assert records["V_WRONG"]["placement"] == PLACEMENT_PARENT_CORRECTION
    assert "Hardcore" in records["V_WRONG"]["placement_reason"]
    assert records["V_ROOT"]["placement"] == PLACEMENT_PARENT_CORRECTION
    assert records["S_READY"]["placement"] == PLACEMENT_SOURCE_READY
    assert records["S_HELD"]["placement"] == PLACEMENT_SOURCE_HELD
    assert records["V_UNKNOWN"]["placement"] == PLACEMENT_UNKNOWN
    assert records["OVERLAP"]["placement"] == PLACEMENT_OVERLAP


def test_audit_counts_overlap_once_and_reconciles_denominators(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC]},
        vault_folder_parents={VAULT_SUB: VAULT_HS},
    )
    totals = report["totals"]
    assert totals["source_file_ids"] + totals["vault_file_ids"] - totals["overlapping_file_ids"] == totals[
        "unique_library_file_ids"
    ]
    assert totals["records_audited"] == totals["unique_library_file_ids"]
    assert report["scope_totals"]["reconciles"] is True
    assert sum(report["placement"].values()) == totals["records_audited"]
    assert report["completion"]["denominator"] == totals["records_audited"]


def test_audit_never_assumes_vault_placement_without_a_folder_map(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(db, config, scope="all")
    records = _by_id(report)
    assert records["V_TOP"]["placement"] == PLACEMENT_UNKNOWN
    assert records["V_TOP"]["placement_reason"] == "vault_tree_unavailable"
    assert report["unmeasured"]["vault_destination_resolution"] > 0


def test_audit_reports_optional_subgenre_as_not_a_failure(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Hardstyle": [VAULT_HS]},
        vault_folder_parents={VAULT_SUB: VAULT_HS},
    )
    assert report["completion"]["optional_subgenre_blank_is_not_a_failure"] is True
    records = _by_id(report)
    # A blank subgenre does not by itself make a parent-correct file a failure of placement.
    assert records["V_TOP"]["placement"] == PLACEMENT_PARENT_CORRECT


def test_audit_reports_filename_clutter_without_proposing_a_rename(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(db, config, scope="all")
    record = _by_id(report)["FNAME"]
    filename = record["outstanding"]["filename"]
    assert filename["review_required"] is True
    assert "free_dl_tag" in filename["clutter_tags"]
    assert set(filename["clutter_tags"]) >= {"official_media_tag", "bitrate_tag"}
    assert "no rename is proposed here" in filename["note"]


def test_audit_scopes_totals_to_source_vault_and_all(tmp_path):
    config, db = _library(tmp_path)
    source_report = build_library_audit(db, config, scope="source")
    vault_report = build_library_audit(db, config, scope="vault")
    all_report = build_library_audit(db, config, scope="all")
    assert source_report["scope"]["scope"] == "source"
    assert vault_report["scope"]["scope"] == "vault"
    source_ids = {r["file_id"] for r in source_report["records"]}
    vault_ids = {r["file_id"] for r in vault_report["records"]}
    all_ids = {r["file_id"] for r in all_report["records"]}
    assert "V_TOP" not in source_ids and "V_TOP" in vault_ids
    assert "S_READY" in source_ids and "S_READY" not in vault_ids
    assert all_ids == source_ids | vault_ids
    # Both populations participate: the Vault is not a hidden second library.
    assert {"V_TOP", "V_SUB", "V_WRONG"} <= all_ids


def test_audit_respects_an_exact_id_allowlist(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(db, config, scope="all", file_ids=["V_TOP", "MISSING"])
    assert [r["file_id"] for r in report["records"]] == ["V_TOP"]
    assert report["selection"]["unknown_file_ids"] == ["MISSING"]
    assert report["selection"]["expanded_beyond_allowlist"] is False


def _logical_digest(db) -> str:
    """Hash of every table's rows. A WAL checkpoint may touch the file without writing data."""
    import hashlib

    with db._get_connection() as conn:
        return hashlib.sha256("\n".join(conn.iterdump()).encode("utf-8")).hexdigest()


def test_audit_is_read_only_and_writes_no_database_rows(tmp_path):
    config, db = _library(tmp_path)
    before = _logical_digest(db)
    with db._get_connection() as conn:
        before_counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tracks", "root_membership", "field_decisions", "rollback_manifests")
        }
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC]},
        vault_folder_parents={VAULT_SUB: VAULT_HS},
    )
    with db._get_connection() as conn:
        after_counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tracks", "root_membership", "field_decisions", "rollback_manifests")
        }
    assert before_counts == after_counts
    assert _logical_digest(db) == before
    assert report["read_only"] is True
    assert report["mutations_performed"] is False
    assert report["network_calls"] == 0
    assert all(report["safety"].values())


def test_audit_surfaces_manual_authority_and_marks_unchecked_sheet(tmp_path):
    config, db = _library(tmp_path)
    now = "2026-12-07T00:00:00Z"
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc)"
            " VALUES ('V_TOP', 'genre', 'Hardstyle', 'HIGH', 'USER_LOCKED', 'user', ?)",
            (now,),
        )
    report = build_library_audit(db, config, scope="all")
    record = _by_id(report)["V_TOP"]
    assert record["manual"]["status"] == "locks_only"
    assert record["manual"]["locked_genre"] == "Hardstyle"
    assert record["manual"]["sheet_checked"] is False
    assert report["unmeasured"]["manual_sheet"] > 0


# --------------------------------------------------------------------------- exports


def test_csv_export_has_one_row_per_exact_id_and_keeps_axes_apart(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC]},
        vault_folder_parents={VAULT_SUB: VAULT_HS},
    )
    rows = audit_csv_rows(report)
    assert len(rows) == len(report["records"])
    assert len({r["file_id"] for r in rows}) == len(rows)
    by_id = {r["file_id"]: r for r in rows}
    assert by_id["V_SUB"]["placement"] == PLACEMENT_PARENT_CORRECT_NESTED
    assert by_id["S_HELD"]["placement"] == PLACEMENT_SOURCE_HELD
    assert by_id["FNAME"]["filename_outstanding"] is True

    json_path = tmp_path / "out" / "audit.json"
    csv_path = tmp_path / "out" / "audit.csv"
    written = write_audit_exports(report, json_path=json_path, csv_path=csv_path)
    assert written["records"] == len(rows)
    assert json.loads(json_path.read_text(encoding="utf-8"))["audit_version"] == AUDIT_VERSION
    with csv_path.open(encoding="utf-8", newline="") as handle:
        loaded = list(csv.DictReader(handle))
    assert len(loaded) == len(rows)


def test_summary_states_denominator_and_absence_of_writes(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(db, config, scope="all")
    lines = audit_summary_lines(report)
    text = "\n".join(lines)
    assert "read-only (0 writes)" in text
    assert f"/{report['totals']['records_audited']}" in text
    assert "No scan, download, provider call, Sheet write, Drive move or database write" in text


def test_outside_root_membership_is_reported_not_dropped(tmp_path):
    config, db = _library(tmp_path)
    with db._get_connection() as conn, conn:
        conn.execute("DELETE FROM root_membership WHERE file_id = 'OUTSIDE'")
        conn.execute(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)"
            " VALUES ('source', 'OTHER_ROOT', 'OUTSIDE', 'OTHER_ROOT', '[]', 1, 0)"
        )
    report = build_library_audit(db, config, scope="all")
    record = _by_id(report)["OUTSIDE"]
    assert record["placement"] == PLACEMENT_OUTSIDE_ROOTS
    assert record["location"] == "stale_root"


def test_vault_track_without_parent_evidence_is_unknown_not_correct(tmp_path):
    config, db = _library(tmp_path)
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Hardstyle": [VAULT_HS]},
        vault_folder_parents={VAULT_SUB: VAULT_HS},
    )
    record = _by_id(report)["V_UNKNOWN"]
    assert record["placement"] == PLACEMENT_UNKNOWN
    assert record["placement_reason"] == "parent_genre_unresolved"
