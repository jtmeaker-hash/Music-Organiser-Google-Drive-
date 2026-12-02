"""
v2.0.6.4 regression tests.

Covers three offline-only behaviours that were previously wrong or unreportable:
1. Exact ISRC identity must outrank a duration divergence (and edition differences are labelled
   as edition conflicts, not duration failures).
2. Routing readiness must be broken down by route and blocking field with an explicit authority
   label when destination folder inventory is unavailable.
3. A paused pipeline run must state whether it stopped for immediately eligible work, a
   provider-deferred enrichment backlog, or an all-provider outage.
"""
from musicvault.config import Config
from musicvault.core.coverage import library_report
from musicvault.core.inventory import scan_root
from musicvault.core.matcher import verify_candidate, verify_recording_candidate
from musicvault.core.process import classify_pause_state
from musicvault.db import Database
from tests.test_v203_process import arguments


# --- Recording verification -------------------------------------------------------------------


def test_exact_isrc_outranks_duration_divergence():
    # Same recording confirmed by ISRC must not be rejected because the local file is trimmed or
    # differently encoded. This previously returned "Duration conflict" for any ISRC match whose
    # runtime differed by more than 3s / 2%.
    assert verify_candidate("GB1234567890", 300.0, "GB1234567890", 214.0) == "ISRC supported"


def test_isrc_conflict_still_rejects_even_within_duration_tolerance():
    assert verify_candidate("GB1111111111", 200.0, "GB2222222222", 200.0) == "ISRC conflict"


def test_duration_tolerance_is_unchanged_without_isrc():
    # No threshold loosening: the existing 3s / 2% rule remains authoritative without an ISRC.
    assert verify_candidate("", 200.0, "", 201.0) == "Duration supported"
    assert verify_candidate("", 200.0, "", 220.0) == "Duration conflict"


def test_missing_duration_falls_back_to_text_only():
    assert verify_candidate("", None, "", None) == "Text only"


def test_explicit_length_edition_divergence_is_a_version_conflict():
    # Local Extended Mix against a catalogue entry with no edition marker and a longer runtime is
    # an edition difference, not a recording that failed duration verification.
    state = verify_recording_candidate(
        query_artist="Sub Zero Project",
        query_title="The Project (Extended Mix)",
        identity_confidence="verified_embedded",
        local_isrc="",
        local_duration=300.0,
        candidate_title="The Project",
        candidate_artists=["Sub Zero Project"],
        candidate_isrc=None,
        candidate_duration=210.0,
    )
    assert state == "Version conflict"


def test_same_edition_duration_divergence_stays_a_duration_conflict():
    # Both sides carry the same explicit edition marker, so this is genuinely a duration failure.
    state = verify_recording_candidate(
        query_artist="Sub Zero Project",
        query_title="The Project (Extended Mix)",
        identity_confidence="verified_embedded",
        local_isrc="",
        local_duration=300.0,
        candidate_title="The Project (Extended Mix)",
        candidate_artists=["Sub Zero Project"],
        candidate_isrc=None,
        candidate_duration=210.0,
    )
    assert state == "Duration conflict"


# --- Routing blocker diagnostics ---------------------------------------------------------------


def test_routing_breakdown_reports_routes_blockers_and_authority(tmp_path):
    config = Config(tmp_path)
    db = Database(config.db_path)

    class Drive:
        def scan_inventory(self, root):
            yield {"id": "drive_route_one", "name": "One.flac", "parents": [root]}

        def get_children_folders(self, root):
            # No folder inventory: destination-side routes cannot be resolved.
            return {}

    class Sheet:
        def fetch_header_row(self, *args):
            return ["Title", "Artist", "Genre", "Subgenre", "BPM (full)", "Key"] + [""] * 8 + ["Drive ID"]

        def iter_tracks_rows(self, *args):
            yield 2, ["One", "Artist", "", "", "", ""] + [""] * 7 + ["drive_route_one"]

    drive = Drive()
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    with db._get_connection() as conn:
        report = library_report(
            conn,
            db,
            config,
            arguments(export_json="", export_csv="", verbose=True),
            Sheet(),
            drive,
        )

    routing = report["routing"]["source"]
    assert routing["authority"] == "degraded_no_folder_inventory"
    # The track is a member of both roots, so it is ambiguous rather than ready.
    assert routing["routes"] == {"ambiguous_location": 1}
    blockers = routing["blockers"]["ambiguous_location"]
    assert blockers["tracks"] == 1
    assert blockers["fields"]["genre"]["missing_evidence"] == 1
    # Every reported blocker field uses one of the documented reason buckets only.
    valid_buckets = {"missing_evidence", "conflict", "candidate_only", "terms_hold"}
    for field, buckets in blockers["fields"].items():
        assert set(buckets) <= valid_buckets, (field, buckets)
        assert sum(buckets.values()) == blockers["tracks"], field


def test_routing_breakdown_excludes_ready_tracks_from_blockers(tmp_path):
    config = Config(tmp_path)
    db = Database(config.db_path)

    class Drive:
        def scan_inventory(self, root):
            if root == config.source_folder_id:
                yield {"id": "drive_route_two", "name": "Two.flac", "parents": [root]}

        def get_children_folders(self, root):
            return {}

    class Sheet:
        def fetch_header_row(self, *args):
            return ["Title", "Artist", "Genre", "Subgenre", "BPM (full)", "Key"] + [""] * 8 + ["Drive ID"]

        def iter_tracks_rows(self, *args):
            yield 2, ["Two", "Artist", "", "", "", ""] + [""] * 7 + ["drive_route_two"]

    drive = Drive()
    scan_root(db, drive, config.source_folder_id, "source")
    with db._get_connection() as conn:
        report = library_report(
            conn,
            db,
            config,
            arguments(export_json="", export_csv="", verbose=True),
            Sheet(),
            drive,
        )

    for scope, block in report["routing"].items():
        assert "preview_ready" not in block["blockers"], scope
        assert "already_correctly_located" not in block["blockers"], scope


# --- Pause-state reporting ---------------------------------------------------------------------


def test_pause_state_distinguishes_immediate_work_from_deferral():
    immediate = classify_pause_state(2, 5, 0)
    assert immediate["status"] == "paused"
    assert "hydration=2" in immediate["reason"] and "research=5" in immediate["reason"]
    assert immediate["breakdown"]["deferred_enrichment_pending"] == 0


def test_pause_state_reports_deferred_enrichment_without_claiming_immediate_work():
    deferred = classify_pause_state(0, 0, 1489, "2026-12-03T02:00:00+00:00")
    assert deferred["status"] == "paused"
    assert "1489" in deferred["reason"]
    assert "2026-12-03" in deferred["reason"]
    assert deferred["breakdown"]["immediate_eligible_research"] == 0


def test_pause_state_reports_provider_outage_separately():
    outage = classify_pause_state(0, 0, 0, "", True)
    assert outage["status"] == "paused"
    assert "unavailable" in outage["reason"]


def test_pause_state_is_complete_only_when_every_counter_is_empty():
    done = classify_pause_state(0, 0, 0)
    assert done["status"] == "complete"
    assert done["reason"] == ""
    assert all(
        value in (0, "", False)
        for key, value in done["breakdown"].items()
        if key != "all_providers_unavailable"
    )


# --- Provisional routing previews (single-source MEDIUM genre) ---------------------------------


def test_single_source_medium_genre_previews_provisionally_with_no_move_authority(tmp_path, monkeypatch):
    """
    A single uncorroborated catalogue genre may preview its destination, but it is labelled
    provisional, machine-readably distinguished from a corroborated route, and still carries
    move_authorized=False / executable=False.
    """
    import json
    from contextlib import closing

    from musicvault.models import Candidate, TrackMetadata

    monkeypatch.setenv("PROVIDER_TERMS_CLEARED", "true")
    config = Config(tmp_path)
    db = Database(config.db_path)

    class Drive:
        def scan_inventory(self, root):
            if root == config.source_folder_id:
                yield {
                    "id": "prov_fid_1",
                    "name": "Artist - Track.flac",
                    "parents": [root],
                    "scanned_parent": root,
                    "md5Checksum": "v1",
                }

        def get_children_folders(self, root):
            return {"Hardstyle": ["VAULT_HS"]}

    class Sheet:
        def fetch_header_row(self, *args):
            return ["Title", "Artist", "Genre", "Subgenre", "BPM", "Key"] + [""] * 8 + ["Drive ID"]

        def iter_tracks_rows(self, *args):
            yield 2, ["Track", "Artist", "", "", "", ""] + [""] * 8 + ["prov_fid_1"]

    drive = Drive()
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    db.update_hydration_result(
        "prov_fid_1",
        "success",
        "v1",
        method="filename_hint",
        metadata=TrackMetadata(
            version="v1",
            artist="Artist",
            title="Track",
            duration=0.0,
            identity_origin="filename_hint",
            identity_confidence="filename_ambiguous",
        ),
    )
    db.update_research_result(
        "prov_fid_1",
        status="success",
        version="v1",
        candidates=[
            # Only MusicBrainz carries a genre: one independent family, so MEDIUM not HIGH.
            Candidate(
                "MusicBrainz",
                "Track",
                ["Artist"],
                duration=180.13,
                genre=["hardstyle"],
                verification="Duration supported",
                source_family="musicbrainz",
            ),
            # Second family verifies the recording identity but says nothing about genre.
            Candidate(
                "Discogs release",
                "Track",
                ["Artist"],
                duration=180.0,
                genre=[],
                verification="Duration supported",
                source_family="discogs",
            ),
        ],
        provider_calls={"_meta": {"lookup_complete": True}, "MusicBrainz": {"request_made": True}},
        research_incomplete=False,
    )
    export = tmp_path / "prov_cov.json"
    with closing(db._get_connection()) as conn:
        report = library_report(
            conn,
            db,
            config,
            arguments(export_json=str(export), export_csv="", verbose=True),
            Sheet(),
            drive,
        )
    row = json.loads(export.read_text())["rows"][0]

    assert row["routing"] == "preview_ready_provisional"
    assert row["routing_confidence"] == "provisional"
    assert row["routing_provisional"] is True
    # The destination is still shown: this is a useful read-only preview.
    assert row["destination"] == "Hardstyle"
    assert row["proposed_destination"] == "Hardstyle"
    # Confidence, provenance and identity are exposed separately.
    assert row["genre_confidence"] == "MEDIUM"
    assert row["genre_source_families"] == ["musicbrainz"]
    assert row["genre_corroborated"] is False
    assert row["identity_verification"] == "duration_supported"
    assert row["conflict_reasons"] == []
    # Move safety is untouched by the preview label.
    assert row["move_authorized"] is False
    assert row["executable"] is False

    routing = report["routing"]["source"]
    assert routing["routes"] == {"preview_ready_provisional": 1}
    assert routing["ready_by_confidence"] == {
        "preview_ready": 0,
        "preview_ready_provisional": 1,
    }
    assert routing["provisional_tracks"] == 1
    assert routing["move_authorized"] == 0
    assert routing["executable"] == 0
    assert "preview_ready_provisional" not in routing["blockers"]
