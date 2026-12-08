"""v2.2.3 requirement 9 — HDRR per-field policy, provenance and example investigations.

The production Tracks preview held 24 HDRR fields under terms restrictions while HDRR is listed
among the cleared providers. Both facts are true: HDRR's registry entry is
``VERIFIED_OPEN_IDENTITY_ONLY`` with ``permitted_sheet_fields = ('subgenre',)``, so a *genre* write
is a field-level hold even though the provider is cleared. These tests pin that distinction and the
provenance rules around it:

* licensing eligibility and metadata confidence are separate keys and never conflated;
* artist-derived radar hints stay visible but are not independent evidence;
* HDRR asserting its own value is self-corroboration, not independent confirmation;
* a manual lock is preserved and reported, never overwritten;
* the named production examples are investigated from stored rows only.

Zero provider calls, zero Sheet/Drive writes, no live data.
"""
from __future__ import annotations

import pytest

from musicvault.config import Config
from musicvault.core.hdrr_audit import (
    AUDIT_FIELDS,
    HDRR_AUDIT_VERSION,
    explain_hdrr_field_policy,
    hdrr_example_investigations,
    hdrr_policy_diagnostics,
)
from musicvault.db import Database
from musicvault.models import Track, TrackMetadata

from tests.test_v213_metadata_quality import _hdrr, _sonovault


def _setup(tmp_path):
    config = Config(tmp_path)
    config.set("VAULT_FOLDER_ID", "root_vault")
    db = Database(config.db_path)
    return config, db


def _track(db: Database, fid: str, artist: str, title: str, *, version: str = "v1") -> None:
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


def _recording_hdrr(title: str, artists, genres=("Rawstyle",)):
    """An exact HDRR track page whose genre came from track-level catalogue evidence."""
    candidate = _hdrr(
        title,
        list(artists),
        list(genres),
        verification="Text only",
        match_confidence="exact",
        provenance_status="track_level_catalogue_genre",
    )
    candidate.genre_evidence_kind = "recording_specific"
    return candidate


def _artist_hdrr(title: str, artists, genres=("Rawstyle",)):
    return _hdrr(
        title,
        list(artists),
        list(genres),
        verification="Text only",
        match_confidence="exact",
        provenance_status="artist_level_genre_only",
    )


def _parent(title: str, artists, genre: str = "Hardstyle"):
    return _sonovault(title, list(artists), 180.0, [genre])


def test_cleared_provider_genre_is_a_field_level_hold_but_subgenre_is_permitted(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates(
        "f1",
        [_parent("Monster", ["Killshot"]), _recording_hdrr("Monster", ["Killshot"])],
        "v1",
    )

    report = explain_hdrr_field_policy(db, config)

    assert report["version"] == HDRR_AUDIT_VERSION
    assert report["provider"]["registry_status"] == "VERIFIED_OPEN_IDENTITY_ONLY"
    assert report["provider"]["permitted_sheet_fields"] == ["subgenre"]
    assert report["safety"]["terms_gates_unchanged"] is True
    assert report["selection"]["tracks_with_hdrr_evidence"] == 1

    row = report["tracks"][0]
    hdrr = [c for c in row["candidates"] if c["source_family"] == "hdrr"]
    assert len(hdrr) == 1
    fields = hdrr[0]["fields"]

    # Provider cleared, genre outside its field scope: a field-level terms hold.
    genre = fields["genre"]
    assert genre["provider_cleared"] is True
    assert genre["licensing_status"] == "cleared_field_scope_excludes_field"
    assert genre["licensing_eligible"] is False
    assert genre["sheet_write_permitted"] is False
    assert genre["hold_reason"] == "field_scope_excludes_genre_write"
    assert "field-level hold" in genre["reason"]

    # The same provider may persist its permitted field.
    sub = fields["subgenre"]
    assert sub["licensing_status"] == "cleared_field_permitted"
    assert sub["licensing_eligible"] is True
    assert sub["sheet_write_permitted"] is True
    assert sub["usable"] is True

    # HDRR does not publish tempo/key: those are not terms holds at all.
    for field in ("bpm", "key"):
        assert fields[field]["licensing_status"] == "field_not_supplied_by_provider"
        assert fields[field]["not_a_hold"] is True
        assert fields[field]["hold_reason"] == ""

    assert fields["identity"]["licensing_eligible"] is True
    assert fields["identity"]["usable"] is True


def test_unconfigured_provider_is_held_at_provider_level(tmp_path):
    config, db = _setup(tmp_path)
    config.set("HDRR_ENABLED", "false")
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates("f1", [_recording_hdrr("Monster", ["Killshot"])], "v1")

    report = explain_hdrr_field_policy(db, config)
    fields = report["tracks"][0]["candidates"][0]["fields"]
    assert fields["subgenre"]["provider_cleared"] is False
    assert fields["subgenre"]["licensing_status"] == "provider_disabled_or_not_configured"
    assert fields["subgenre"]["licensing_eligible"] is False
    assert fields["subgenre"]["hold_reason"] == "provider_terms_not_cleared"


def test_artist_derived_hint_is_flagged_and_never_independent_evidence(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Sefa", "One Tribe")
    db.save_candidates("f1", [_artist_hdrr("One Tribe", ["Sefa"], ("Rawstyle",))], "v1")

    report = explain_hdrr_field_policy(db, config)
    candidate = report["tracks"][0]["candidates"][0]
    assert candidate["metadata_confidence"] == "artist_derived_hint"
    assert candidate["evidence_kind"] == "artist_derived"
    assert candidate["role"] == "preferred_subgenre_suggestion"

    genre = candidate["fields"]["genre"]
    assert genre["metadata_confidence"] == "artist_derived_hint"
    assert genre["role"] == "uncorroborated_hint"
    # Both reasons hold: the field is outside the provider's write scope AND the value is only an
    # artist-derived hint. The licensing rule is primary; the provenance rule is reported too.
    assert genre["hold_reason"] == "field_scope_excludes_genre_write"
    assert genre["provenance_hold_reason"] == "artist_derived_hint_only"
    assert "artist_derived_hint_only" in genre["hold_reasons"]
    # Nothing recording-specific asserts the value, so there is no independent support to report.
    assert genre["self_corroboration"] is False
    assert genre["independent_family_count"] == 0
    assert report["summary"]["role_counts"]["preferred_subgenre_suggestion"] == 1


def test_hdrr_does_not_corroborate_itself_but_another_family_does(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Riot Shift", "BREAKING DOWN")
    db.save_candidates("f1", [_recording_hdrr("BREAKING DOWN", ["Riot Shift"])], "v1")

    report = explain_hdrr_field_policy(db, config)
    genre = report["tracks"][0]["candidates"][0]["fields"]["genre"]
    assert genre["supporting_families"] == ["hdrr"]
    assert genre["self_corroboration"] is True
    assert genre["independent_family_count"] == 1
    assert report["summary"]["self_corroboration_candidates"] == 1

    # Add a genuinely independent recording-specific family asserting the same parent.
    config2, db2 = _setup(tmp_path / "withparent")
    _track(db2, "f1", "Riot Shift", "BREAKING DOWN")
    db2.save_candidates(
        "f1",
        [_recording_hdrr("BREAKING DOWN", ["Riot Shift"]), _parent("BREAKING DOWN", ["Riot Shift"])],
        "v1",
    )
    report2 = explain_hdrr_field_policy(db2, config2)
    genre2 = [
        c for c in report2["tracks"][0]["candidates"] if c["source_family"] == "hdrr"
    ][0]["fields"]["genre"]
    assert genre2["supporting_families"] == ["hdrr", "sonovault"]
    assert genre2["self_corroboration"] is False
    # HDRR and SonoVault are correlated Spotify-ecosystem families, so they collapse into one
    # independent bucket. HDRR never becomes independent corroboration merely by existing.
    assert genre2["independent_family_count"] == 1


def test_manual_override_is_preserved_and_reported(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Galactixx", "The Best Is Yet To Come")
    db.save_candidates(
        "f1",
        [_recording_hdrr("The Best Is Yet To Come", ["Galactixx", "Stef Classens"])],
        "v1",
    )
    db.set_manual_field_lock("f1", "genre", "Hardstyle", source="user", note="operator choice")

    report = explain_hdrr_field_policy(db, config)
    genre = report["tracks"][0]["candidates"][0]["fields"]["genre"]
    assert genre["manual_override"] is True
    assert genre["manual_value"] == "Hardstyle"
    assert genre["manual_source"] == "user"
    assert genre["usable"] is False
    assert genre["hold_reason"] == "manual_override_preserved"
    assert report["summary"]["manual_override_candidates"] == 1
    assert db.get_manual_field_locks(["f1"])["f1"]["genre"]["value"] == "Hardstyle"


def test_licensing_and_metadata_confidence_stay_separate(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "RVAGE", "Free Fall")
    db.save_candidates(
        "f1",
        [_parent("Free Fall", ["RVAGE", "Diandra Faye"]), _artist_hdrr("Free Fall", ["RVAGE", "Diandra Faye"])],
        "v1",
    )
    report = explain_hdrr_field_policy(db, config)
    hdrr = [c for c in report["tracks"][0]["candidates"] if c["source_family"] == "hdrr"][0]
    sub = hdrr["fields"]["subgenre"]
    # Permitted by licensing AND only an artist-derived hint: two independent statements.
    assert sub["licensing_eligible"] is True
    assert sub["metadata_confidence"] == "artist_derived_hint"
    assert sub["role"] == "preferred_subgenre_suggestion"
    genre = hdrr["fields"]["genre"]
    assert genre["licensing_eligible"] is False
    assert genre["metadata_confidence"] == "artist_derived_hint"
    assert report["separation"]["note"].startswith("The two are independent")


def test_conflict_with_recording_evidence_is_named(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates(
        "f1",
        [
            _parent("Monster", ["Killshot"], "Hardstyle"),
            _sonovault("Monster", ["Killshot"], 180.0, ["Hardcore"]),
            _recording_hdrr("Monster", ["Killshot"], ("Rawstyle",)),
        ],
        "v1",
    )
    report = explain_hdrr_field_policy(db, config)
    hdrr = [c for c in report["tracks"][0]["candidates"] if c["source_family"] == "hdrr"][0]
    genre = hdrr["fields"]["genre"]
    assert genre["conflict"] is True
    assert "Hardcore" in genre["conflict_detail"]
    assert report["summary"]["conflict_candidates"] == 1


def test_example_investigations_report_matches_and_missing_tracks(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates("f1", [_artist_hdrr("Monster", ["Killshot"], ("Rawstyle",))], "v1")
    _track(db, "f2", "Sefa", "One Tribe")
    db.save_candidates("f2", [_artist_hdrr("One Tribe", ["Sefa"], ("Rawstyle",))], "v1")

    results = hdrr_example_investigations(db, config)
    by_title = {item["title"]: item for item in results}
    assert by_title["Monster"]["status"] == "matched"
    assert by_title["Monster"]["verdict"] == "artist_derived_hint_only"
    assert by_title["One Tribe"]["status"] == "matched"
    assert by_title["The Best Is Yet To Come"]["status"] == "not_in_inventory"
    assert by_title["One Tribe"]["misclassification_investigation"]["review_required"] is True
    assert (
        by_title["One Tribe"]["misclassification_investigation"]["suggested_subgenre"]
        == "Rawstyle"
    )
    assert "artist-radar" in by_title["One Tribe"]["misclassification_investigation"]["explanation"]


def test_example_investigations_use_supplied_names(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates("f1", [_artist_hdrr("Monster", ["Killshot"])], "v1")
    results = hdrr_example_investigations(
        db, config, names=[{"title": "Monster", "artist": "Killshot"}]
    )
    assert len(results) == 1
    assert results[0]["status"] == "matched"
    assert results[0]["file_id"] == "f1"


def test_diagnostics_explain_field_scope_without_false_inconsistencies(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates("f1", [_recording_hdrr("Monster", ["Killshot"])], "v1")

    report = explain_hdrr_field_policy(db, config)
    diagnostics = hdrr_policy_diagnostics(report)
    assert diagnostics["provider"]["permitted_sheet_fields"] == ["subgenre"]
    assert diagnostics["inconsistency_count"] == 0
    assert "field-level terms holds" in diagnostics["explanation"]["field_scope_vs_clearance"]
    assert diagnostics["holds_by_reason"]["field_scope_excludes_genre_write"] == 1
    assert diagnostics["licensing_by_field"]["genre"]["cleared_field_scope_excludes_field"] == 1


def test_diagnostics_detect_a_permitted_field_held_for_terms():
    crafted = {
        "provider": {
            "registry_status": "VERIFIED_OPEN_IDENTITY_ONLY",
            "permitted_sheet_fields": ["subgenre"],
            "allows_permanent_sheet_write": True,
            "field_policy": {},
        },
        "tracks": [
            {
                "file_id": "f1",
                "candidates": [
                    {
                        "metadata_confidence": "recording_specific",
                        "fields": {
                            "subgenre": {
                                "licensing_status": "provider_not_cleared",
                                "licensing_eligible": False,
                                "hold_reason": "provider_terms_not_cleared",
                            }
                        },
                    }
                ],
            }
        ],
        "summary": {},
    }
    diagnostics = hdrr_policy_diagnostics(crafted)
    assert diagnostics["inconsistency_count"] == 1
    assert diagnostics["inconsistencies"][0]["type"] == "permitted_field_held_for_terms"


def test_report_is_strictly_read_only(tmp_path):
    config, db = _setup(tmp_path)
    _track(db, "f1", "Killshot", "Monster")
    db.save_candidates("f1", [_artist_hdrr("Monster", ["Killshot"])], "v1")

    before_tracks = db.get_all_tracks(live_only=False)
    before_candidates = db.get_candidates("f1")
    report = explain_hdrr_field_policy(db, config)
    hdrr_example_investigations(db, config, report=report)
    hdrr_policy_diagnostics(report)

    assert report["mutations_performed"] is False
    assert report["network_calls"] == 0
    assert [t.file_id for t in db.get_all_tracks(live_only=False)] == [
        t.file_id for t in before_tracks
    ]
    assert len(db.get_candidates("f1")) == len(before_candidates)


def test_manual_locks_are_found_beyond_sqlites_parameter_limit(tmp_path):
    """A 420-ID audit must still see a manual lock stored far into the library."""
    config, db = _setup(tmp_path)
    for index in range(420):
        _track(db, f"f{index:04d}", f"Artist {index}", f"Track {index}")
    db.save_candidates("f0400", [_artist_hdrr("Track 400", ["Artist 400"])], "v1")
    db.set_manual_field_lock("f0400", "genre", "Hardstyle", source="user")

    report = explain_hdrr_field_policy(db, config)
    row = next(r for r in report["tracks"] if r["file_id"] == "f0400")
    genre = row["candidates"][0]["fields"]["genre"]
    assert genre["manual_override"] is True
    assert genre["manual_value"] == "Hardstyle"
    assert report["summary"]["manual_override_candidates"] == 1


def test_audit_fields_cover_every_metadata_field_plus_identity():
    assert AUDIT_FIELDS == ("genre", "subgenre", "bpm", "key", "identity")
