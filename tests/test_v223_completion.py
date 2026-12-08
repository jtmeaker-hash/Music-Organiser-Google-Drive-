"""v2.2.3 requirement 15 — unified whole-library completion dashboard.

The dashboard must keep three pairs of ideas apart that older reports blurred together:

* Vault **membership** vs **correct organisation** (a Vault file can be in the wrong folder);
* **research terminality** vs **resolved metadata** (a terminal no_match is complete research and
  unresolved metadata);
* **tracks held** vs **hold reasons** (one track with three holds is one held track).

Every axis carries an explicit numerator and denominator, the JSON/CSV exports are stable, and an
unread Sheet is reported as unmeasured rather than zero. All data is synthetic; no network, Drive or
Sheet access is used.
"""
from __future__ import annotations

import csv
import json

from musicvault.config import Config
from musicvault.core.completion import (
    COMPLETION_VERSION,
    build_completion_report,
    completion_export_rows,
    completion_summary_lines,
    hold_attribution,
    write_completion_exports,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


def _setup(tmp_path):
    config = Config(tmp_path)
    config.set("SOURCE_FOLDER_ID", "root_source")
    config.set("VAULT_FOLDER_ID", "root_vault")
    db = Database(config.db_path)
    return config, db


def _membership(db: Database, fid: str, *, role: str, root: str, parent: str) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES (?, ?, ?, ?, '["x"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (role, root, fid, parent),
        )


def _evidence_track(
    db: Database,
    fid: str,
    *,
    role: str = "source",
    parent: str = "root_source",
    artist: str = "Artist",
    title: str = "Track",
    version: str = "v1",
    bpm: float | None = 150.0,
    key: str | None = "8A",
    genre: str = "Hardstyle",
    subgenre: str = "Rawstyle",
    research_complete: bool = False,
    with_evidence: bool = True,
    manual_genre: str = "",
) -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"{artist} - {title}.flac",
            metadata=TrackMetadata(
                version=version,
                artist=artist,
                title=title,
                duration=180.0,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    root = "root_vault" if role == "destination" else "root_source"
    _membership(db, fid, role=role, root=root, parent=parent)
    with db._get_connection() as conn, conn:
        conn.execute(
            "UPDATE tracks SET research_status=?, research_attempts=?, research_version=?, "
            "research_incomplete=0 WHERE file_id=?",
            (
                "success" if research_complete else "pending",
                1 if research_complete else 0,
                version if research_complete else "",
                fid,
            ),
        )
    if with_evidence:
        db.save_candidates(
            fid,
            [
                Candidate(
                    provider="SonoVault",
                    title=title,
                    artists=[artist],
                    duration=180.0,
                    bpm=bpm,
                    key=key,
                    genre=[genre, subgenre],
                    verification="Duration supported",
                    match_confidence="exact",
                    source_family="sonovault",
                    genre_evidence_kind="recording_specific",
                    content_version=version,
                )
            ],
            version,
        )
    if manual_genre:
        db.set_manual_field_lock(fid, "genre", manual_genre, source="user", note="operator choice")


def test_dashboard_reconciles_a_2295_track_library(tmp_path):
    config, db = _setup(tmp_path)
    total = 2295
    for index in range(total):
        _evidence_track(
            db,
            f"f{index:05d}",
            artist=f"Artist {index % 40}",
            title=f"Track {index}",
            research_complete=(index % 3 == 0),
            with_evidence=(index % 5 == 0),
        )

    # A manual lock far into the library exercises the chunked exact-ID lookup (SQLite's parameter
    # limit is well below a real library), so a protected field is never silently missed.
    db.set_manual_field_lock("f00400", "genre", "Hardstyle", source="user")

    report = build_completion_report(db, config, include_records=False)

    assert report["version"] == COMPLETION_VERSION
    assert report["metadata"]["genre"]["protected"] == 1
    assert report["denominator"] == total
    assert report["inventory"]["audited_records"] == total
    assert report["inventory"]["source_members"] == total
    assert report["inventory"]["vault_members"] == 0
    assert report["membership"]["source_only_pending_move"] == total

    # No live Vault folder map: Vault organisation is unknown, never assumed correct. Source
    # tracks have a known placement (held pending a move), which is not correct organisation either.
    assert report["organisation"]["measured"] is True
    assert report["organisation"]["vault_placement_measured"] == 0
    assert report["organisation"]["correctly_organised"] == 0
    # Source placement is either ready to move or held; neither is "correctly organised" yet.
    assert report["organisation"]["source_held"] + report["organisation"]["source_ready"] == total
    assert report["organisation"]["source_ready"] == len(
        [i for i in range(total) if i % 5 == 0 and i % 3 == 0]
    )
    assert report["organisation"]["unknown_placement"] == 0

    # Research completed for every third track, but that is not metadata completion.
    assert report["research"]["complete"] == len([i for i in range(total) if i % 3 == 0])
    assert report["research"]["note"].startswith("Research completion is not metadata completion")

    # Tracks with accepted evidence are a separate axis from research completion.
    assert report["evidence"]["accepted_tracks"] == len([i for i in range(total) if i % 5 == 0])

    # Every hold is attributed to exactly one primary reason per track.
    attribution = hold_attribution(report)
    assert attribution["tracks_held"] + attribution["clean_tracks"] == total
    assert attribution["primary_total"] == attribution["tracks_held"]
    assert attribution["secondary_total"] == (
        attribution["reason_occurrences"] - attribution["tracks_held"]
    )
    assert attribution["reconciles"] is True

    # The shared axes reconcile with the denominator and carry percentages.
    for name in ("inventory_total", "bpm_resolved", "key_resolved", "parent_genre_resolved", "subgenre_resolved"):
        axis = report["axes"][name]
        assert axis["denominator"] == total
        assert axis["percent"] is not None


def test_field_completion_counts_are_independent(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "complete", research_complete=True)
    _evidence_track(db, "no_key", key=None, research_complete=True)
    _evidence_track(db, "no_bpm", bpm=None, research_complete=True)
    _evidence_track(
        db,"manual", research_complete=True, manual_genre="Hardstyle"
    )

    report = build_completion_report(db, config, include_records=True)
    metadata = report["metadata"]

    assert metadata["bpm"]["resolved"] == 3
    assert metadata["key"]["resolved"] == 3
    assert metadata["key"]["unresolved"] == 1
    assert metadata["genre"]["resolved"] == 4
    assert metadata["subgenre"]["resolved"] == 4
    assert metadata["genre"]["protected"] == 1
    assert metadata["bpm"]["percent_resolved"] == 75.0
    assert metadata["subgenre"]["optional"] is True

    track = next(row for row in report["tracks"] if row["file_id"] == "manual")
    assert track["fields"]["genre"]["protected"] is True


def test_research_terminal_is_not_metadata_completion(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "no_evidence", research_complete=True, with_evidence=False)

    report = build_completion_report(db, config)
    assert report["research"]["complete"] == 1
    assert report["evidence"]["accepted_tracks"] == 0
    for field in ("bpm", "key", "genre", "subgenre"):
        assert report["metadata"][field]["resolved"] == 0
    attribution = hold_attribution(report)
    assert attribution["tracks_held"] == 1


def test_vault_membership_is_not_correct_organisation(tmp_path):
    config, db = _setup(tmp_path)
    # All three are Vault members; only one sits in its evidence-supported folder.
    _evidence_track(db, "right", role="destination", parent="VAULT_HS", research_complete=True)
    _evidence_track(db, "wrong", role="destination", parent="VAULT_HC", research_complete=True)
    _evidence_track(db, "vault_root", role="destination", parent="root_vault", research_complete=True)

    without_map = build_completion_report(db, config)
    assert without_map["inventory"]["vault_members"] == 3
    assert without_map["organisation"]["correctly_organised"] == 0
    assert without_map["organisation"]["vault_placement_measured"] == 0
    assert without_map["organisation"]["vault_placement_unmeasured"] == 3

    with_map = build_completion_report(
        db,
        config,
        vault_folders={"Hardstyle": ["VAULT_HS"], "Hardcore": ["VAULT_HC"]},
    )
    assert with_map["organisation"]["measured"] is True
    assert with_map["organisation"]["vault_placement_measured"] == 3
    assert with_map["organisation"]["correctly_organised"] == 1
    assert with_map["organisation"]["incorrectly_organised"] == 2
    assert with_map["organisation"]["placement_counts"]["parent_correct"] == 1
    assert with_map["organisation"]["placement_counts"]["parent_correction_needed"] == 2
    # Membership did not change; only the placement interpretation did.
    assert with_map["inventory"]["vault_members"] == 3


def test_correct_nested_subgenre_folder_counts_as_correct(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(
        db, "nested", role="destination", parent="VAULT_HS_RAW", research_complete=True
    )
    report = build_completion_report(
        db,
        config,
        vault_folders={"Hardstyle": ["VAULT_HS"], "Hardcore": ["VAULT_HC"]},
        vault_folder_parents={"VAULT_HS_RAW": "VAULT_HS"},
    )
    assert report["organisation"]["placement_counts"]["parent_correct_nested"] == 1
    assert report["organisation"]["correctly_organised"] == 1
    assert report["organisation"]["incorrectly_organised"] == 0


def test_hold_attribution_counts_a_track_once_with_every_reason(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "held", with_evidence=False)  # research pending, no accepted evidence

    report = build_completion_report(db, config, include_records=True)
    attribution = hold_attribution(report)

    assert attribution["tracks_held"] == 1
    assert attribution["clean_tracks"] == 0
    assert attribution["primary_total"] == 1
    assert attribution["reason_occurrences"] > 1
    assert attribution["secondary_total"] == attribution["reason_occurrences"] - 1
    assert attribution["per_track"][0]["file_id"] == "held"
    assert len(attribution["per_track"][0]["holds"]) == attribution["reason_occurrences"]
    assert attribution["reconciles"] is True


def test_sheet_counts_are_unmeasured_without_a_summary(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "one", research_complete=True)

    report = build_completion_report(db, config)
    assert report["sheet"]["measured"] is False
    assert report["sheet"]["present"] is None
    rows = completion_export_rows(report)
    sheet_rows = [r for r in rows if r["section"] == "sheet"]
    assert sheet_rows and all(r["measured"] == "false" for r in sheet_rows)
    assert any("unmeasured" in line for line in completion_summary_lines(report))


def test_supplied_sheet_summary_is_reported_per_field(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    report = build_completion_report(
        db,
        config,
        sheet_summary={
            "measured": True,
            "present": 3,
            "proposed": 2,
            "written": 1,
            "protected": 1,
            "held_for_review": 2,
            "present_by_field": {"bpm": 1, "key": 1, "genre": 1, "subgenre": 0},
        },
    )
    assert report["sheet"]["measured"] is True
    assert report["sheet"]["written"] == 1
    assert report["sheet"]["by_field"]["bpm"]["present"] == 1
    assert report["sheet"]["by_field"]["subgenre"]["present"] == 0


def test_exports_round_trip_json_and_csv(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    _evidence_track(db, "two", with_evidence=False)
    report = build_completion_report(db, config)

    json_path = tmp_path / "reports" / "completion.json"
    csv_path = tmp_path / "reports" / "completion.csv"
    written = write_completion_exports(report, json_path=json_path, csv_path=csv_path)

    assert written["json"] == str(json_path)
    assert written["csv"] == str(csv_path)
    assert written["rows"] == len(completion_export_rows(report))

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded["denominator"] == 2
    assert loaded["metadata"]["bpm"]["resolved"] == 1

    with csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    sections = {row["section"] for row in rows}
    assert {"inventory", "membership", "organisation", "routing", "research", "metadata", "holds"} <= sections
    bpm_row = next(row for row in rows if row["metric"] == "bpm_resolved")
    assert bpm_row["numerator"] == "1"
    assert bpm_row["denominator"] == "2"
    assert bpm_row["percent"] == "50.0"
    # One row per metric, stable ordering: the same report always produces identical rows.
    assert completion_export_rows(report) == completion_export_rows(report)


def test_optional_key_and_acoustic_inputs_are_reported_when_supplied(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    report = build_completion_report(
        db,
        config,
        key_states=[
            {"key": "8A"},
            {"hold_reason": "stale_acoustic_key_evidence"},
        ],
        acoustic_rows=[{"bpm": 150.0, "key": "8A"}, {"bpm": 151.2, "key": ""}],
    )
    assert report["key_evidence"]["total"] == 2
    assert report["key_evidence"]["resolved"] == 1
    assert report["key_evidence"]["hold_reasons"] == {"stale_acoustic_key_evidence": 1}
    assert report["acoustic_rows"]["bpm_present"] == 2
    assert report["acoustic_rows"]["key_present"] == 1

    # Not supplied: the optional blocks are absent rather than fabricated as zero.
    default = build_completion_report(db, config)
    assert default["key_evidence"] is None
    assert default["acoustic_rows"] is None


def test_injected_library_audit_placement_is_reused(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "vaulted", role="destination", parent="VAULT_HS", research_complete=True)
    audit = {
        "records": [
            {
                "file_id": "vaulted",
                "placement": "parent_correct",
                "placement_reason": "",
                "route_ready": True,
                "classification_ready": True,
                "route_blocker": "",
                "destination": {"status": "resolved_existing_vault_folder"},
            }
        ]
    }
    report = build_completion_report(db, config, library_audit=audit)
    assert report["organisation"]["measured"] is True
    assert report["organisation"]["correctly_organised"] == 1
    assert report["organisation"]["incorrectly_organised"] == 0


def test_report_is_read_only(tmp_path):
    config, db = _setup(tmp_path)
    _evidence_track(db, "one", research_complete=True)
    before = db.get_inventory_summary()
    report = build_completion_report(db, config)
    write_completion_exports(report, json_path=tmp_path / "out.json")
    after = db.get_inventory_summary()
    assert before == after
    assert report["mutations_performed"] is False
    assert report["network_calls"] == 0
