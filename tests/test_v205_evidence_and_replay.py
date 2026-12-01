"""
Comprehensive regression suite for MusicVault v2.0.5:
Evidence-Aware Classification, Artist Rule Safeguards, Attribution Diagnostics,
and Offline Cached Research Recovery (`replay-research`).
"""
import hashlib
import html as html_mod
import json
from argparse import Namespace
from contextlib import closing
from pathlib import Path

import pytest
import requests

from musicvault.__main__ import main as cli_main
from musicvault.config import Config
from musicvault.core.artist_rules import (
    ArtistRule,
    DEFAULT_PEYGAN_RULE,
    evaluate_artist_rules,
    format_track_exceptions,
    parse_track_exceptions,
    upsert_artist_rule,
)
from musicvault.core.coverage import FIELDS as ALL_10_FIELDS, attribution, decisions, library_report
from musicvault.core.matcher import format_display_bpm, normalize_key_to_camelot
from musicvault.core.organizer import evaluate_live_preview
from musicvault.core.replay import (
    OfflineNetworkBlockedError,
    enforce_offline_network_guard,
    execute_offline_research_replay,
    inspect_cached_evidence_availability,
)
from musicvault.core.rules import (
    build_track_proposal,
    classify_candidate_genre_provenance,
    field_decision,
    independent_genre_family_count,
    planned_row,
)
from musicvault.core.sheets_sync import build_tracks_write_preview
from musicvault.db import Database
from musicvault.fixtures.benchmarks import evaluate_evidence_classification_benchmark
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.providers.base import BaseProvider
from musicvault.providers.hdrr import HDRRProvider, parse_hdrr_artist_html
from musicvault.services.sheets import validate_and_index_tracks_sheet


def _make_sheet_row(
    filename="Artist - Track.flac",
    folder="Unsorted Import",
    genre="Unclassified",
    subgenre="Needs Review",
    bpm="",
    key="",
    status="PENDING",
    conf="",
    file_id="fid_001",
    notes="",
):
    return [
        filename, folder, genre, subgenre, bpm, key,
        "", "", "FLAC", "25.0", "", status, conf,
        f"https://drive.google.com/file/d/{file_id}/view", file_id, notes,
    ]


def test_v205_exact_isrc_artist_derived_vs_recording_specific_fuzzy_and_unknown_provenance():
    meta = TrackMetadata(
        artist="Firelite & PEYGAN",
        title="Famous",
        duration=168.0,
        isrc="BEB682600029",
        identity_origin="embedded",
    )

    # 1. Exact ISRC match with artist-derived HDRR genre:
    #    Recording identity confidence is HIGH ('ISRC supported'), but genre & subgenre stay LOW!
    #    BPM, key, and duration are NEVER inferred from HDRR.
    hdrr_exact_isrc = Candidate(
        provider="HDRR",
        title="Famous",
        artists=["Firelite", "PEYGAN"],
        duration=None,
        isrc="BEB682600029",
        genre=["Hardstyle", "Euphoric"],
        raw_source_genre=["Euphoric Hardstyle"],
        verification="ISRC supported",
        match_confidence="exact",
        source_family="hdrr",
        genre_evidence_kind="artist_derived",
    )
    assert classify_candidate_genre_provenance(hdrr_exact_isrc) == "artist_derived"
    prop_hdrr = build_track_proposal(meta, [hdrr_exact_isrc], artist_rules=[DEFAULT_PEYGAN_RULE], file_id="fid_famous")
    assert prop_hdrr["recording_identity_confidence"] == "HIGH"
    assert prop_hdrr["recording_identity_sources"] == ["hdrr"]
    assert prop_hdrr["genre"] == ""
    assert prop_hdrr["subgenre"] == ""
    assert prop_hdrr["bpm"] == ""
    assert prop_hdrr["key"] == ""
    assert field_decision([hdrr_exact_isrc], "genre", prop_hdrr)[0] == "LOW"
    assert field_decision([hdrr_exact_isrc], "subgenre", prop_hdrr)[0] == "LOW"

    # Non-conflicting artist-derived HDRR track preserves hint while keeping confidence LOW
    meta_solo = TrackMetadata(artist="Firelite", title="Sunlight", duration=175.0, isrc="BEB682600999")
    hdrr_solo = Candidate(
        provider="HDRR",
        title="Sunlight",
        artists=["Firelite"],
        isrc="BEB682600999",
        genre=["Hardstyle", "Euphoric"],
        raw_source_genre=["Euphoric Hardstyle"],
        verification="ISRC supported",
        match_confidence="exact",
        source_family="hdrr",
        genre_evidence_kind="artist_derived",
    )
    prop_solo = build_track_proposal(meta_solo, [hdrr_solo], artist_rules=[DEFAULT_PEYGAN_RULE])
    assert prop_solo["genre"] == ""
    assert prop_solo["genre_hint"] == "Hardstyle"
    assert prop_solo["subgenre_hint"] == "Euphoric"
    g_lvl, g_rsn = field_decision([hdrr_solo], "genre", prop_solo)
    assert g_lvl == "LOW" and "HDRR artist-derived" in g_rsn

    # 2. Demonstrably recording-specific genre from 1 credible source -> MEDIUM; 2 independent sources -> HIGH
    mb_rec = Candidate(
        provider="MusicBrainz",
        title="Sunlight",
        artists=["Firelite"],
        duration=175.0,
        isrc="BEB682600999",
        genre=["Hardstyle", "Euphoric"],
        raw_source_genre=["hardstyle", "euphoric hardstyle"],
        verification="ISRC supported",
        match_confidence="exact",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    prop_med = build_track_proposal(meta_solo, [mb_rec, hdrr_solo])
    assert prop_med["genre"] == "Hardstyle"
    assert prop_med["subgenre"] == "Euphoric"
    assert field_decision([mb_rec, hdrr_solo], "genre", prop_med)[0] == "MEDIUM"
    sub_l, sub_r = field_decision([mb_rec, hdrr_solo], "subgenre", prop_med)
    assert sub_l == "MEDIUM" and "hdrr corroborated" in sub_r

    dc_rec = Candidate(
        provider="Discogs release",
        title="Sunlight",
        artists=["Firelite"],
        duration=175.0,
        genre=["Hardstyle", "Euphoric"],
        verification="Duration supported",
        match_confidence="exact",
        source_family="discogs",
        genre_evidence_kind="recording_specific",
    )
    prop_high = build_track_proposal(meta_solo, [mb_rec, dc_rec, hdrr_solo])
    assert field_decision([mb_rec, dc_rec, hdrr_solo], "genre", prop_high)[0] == "HIGH"
    assert field_decision([mb_rec, dc_rec, hdrr_solo], "subgenre", prop_high)[0] == "HIGH"

    # 3. Fuzzy match MUST stay LOW even if recording_specific & Duration supported
    fuzzy_cand = Candidate(
        provider="MusicBrainz",
        title="Sunlight (Anthem Version)",
        artists=["Firelite"],
        duration=175.0,
        genre=["Hardstyle", "Euphoric"],
        verification="Duration supported",
        match_confidence="fuzzy_conservative",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    prop_fuz = build_track_proposal(meta_solo, [fuzzy_cand])
    assert prop_fuz["genre"] == ""
    assert prop_fuz["genre_hint"] == "Hardstyle"
    f_lvl, f_rsn = field_decision([fuzzy_cand], "genre", prop_fuz)
    assert f_lvl == "LOW" and "fuzzy" in f_rsn

    # 4. Unknown-provenance genre MUST stay LOW on its own and report why
    unk_cand = Candidate(
        provider="ThirdPartyFeed",
        title="Sunlight",
        artists=["Firelite"],
        duration=175.0,
        genre=["Hardstyle", "Euphoric"],
        verification="Duration supported",
        match_confidence="exact",
        source_family="unverified_feed",
        genre_evidence_kind="unknown_provenance",
    )
    assert classify_candidate_genre_provenance(unk_cand) == "unknown_provenance"
    prop_unk = build_track_proposal(meta_solo, [unk_cand])
    assert prop_unk["genre"] == ""
    assert prop_unk["genre_hint"] == "Hardstyle"
    u_lvl, u_rsn = field_decision([unk_cand], "genre", prop_unk)
    assert u_lvl == "LOW" and "unknown-provenance" in u_rsn


def test_v205_correlated_sources_conflicting_evidence_and_peygan_regression():
    # 1. Correlated Spotify-ecosystem sources (SonoVault + HDRR, SonoVault + AudioMeta) never count as HIGH
    assert independent_genre_family_count({"sonovault", "hdrr"}) == 1
    assert independent_genre_family_count({"sonovault", "audiometa", "hdrr"}) == 1
    assert independent_genre_family_count({"sonovault", "discogs"}) == 2

    meta = TrackMetadata(artist="Krowdexx", title="KEROSENE", duration=160.0)
    sv = Candidate(
        "SonoVault", "KEROSENE", ["Krowdexx"], duration=160.0, genre=["Hardstyle", "Xtra Raw"],
        verification="Duration supported", match_confidence="exact", source_family="sonovault", genre_evidence_kind="recording_specific",
    )
    hd = Candidate(
        "HDRR", "KEROSENE", ["Krowdexx"], genre=["Hardstyle", "Xtra Raw"], raw_source_genre=["Xtra Raw"],
        verification="Text only", match_confidence="exact", source_family="hdrr", genre_evidence_kind="artist_derived",
    )
    prop_corr = build_track_proposal(meta, [sv, hd])
    assert field_decision([sv, hd], "genre", prop_corr)[0] == "MEDIUM"
    assert field_decision([sv, hd], "subgenre", prop_corr)[0] == "MEDIUM"

    # 2. Conflicting recording-specific genres/subgenres stay LOW
    dc_conf = Candidate(
        "Discogs release", "KEROSENE", ["Krowdexx"], duration=160.0, genre=["Techno", "Hard Techno"],
        verification="Duration supported", match_confidence="exact", source_family="discogs", genre_evidence_kind="recording_specific",
    )
    prop_conf = build_track_proposal(meta, [sv, dc_conf])
    assert field_decision([sv, dc_conf], "genre", prop_conf)[0] == "LOW"
    assert field_decision([sv, dc_conf], "subgenre", prop_conf)[0] == "LOW"

    # 3. Famous — Peygan & Firelite regression: never auto-classify Euphoric, never substitute Rawstyle
    meta_famous = TrackMetadata(artist="Peygan & Firelite", title="Famous", duration=168.0, isrc="BEB682600029")
    hd_famous = Candidate(
        "HDRR", "Famous", ["Firelite", "PEYGAN"], isrc="BEB682600029",
        genre=["Hardstyle", "Euphoric"], raw_source_genre=["Euphoric Hardstyle"],
        verification="ISRC supported", match_confidence="exact", source_family="hdrr", genre_evidence_kind="artist_derived",
    )
    prop_fam = build_track_proposal(meta_famous, [hd_famous], artist_rules=[DEFAULT_PEYGAN_RULE], file_id="fid_fam")
    assert prop_fam["genre"] == ""
    assert prop_fam["subgenre"] == ""  # Neither Euphoric NOR forced Rawstyle!
    assert prop_fam["artist_rule_eval"]["hdrr_rule_conflict"] is True
    row_fam = _make_sheet_row("Peygan & Firelite - Famous.flac", genre="Unclassified", subgenre="Needs Review", file_id="fid_fam")
    new_r, dec_r, chg_r = planned_row([hd_famous], prop_fam, row_fam, provider_terms_cleared=True, artist_rules=[DEFAULT_PEYGAN_RULE])
    assert new_r[2] == "Unclassified"
    assert new_r[3] == "Needs Review"
    assert chg_r == []
    assert "AR-PEYGAN-001" in new_r[17]


def test_v205_artist_aliases_remixes_and_version_specific_overrides(tmp_path):
    db = Database(tmp_path / "rules.db")
    # Rule with pipe-delimited alias + version-specific & edition-specific track exceptions
    specs = parse_track_exceptions(
        "version:Famous (Firelite Euphoric Edit)=Euphoric; edition:acoustic=*; Rebels=Rawphoric"
    )
    formatted = format_track_exceptions(specs)
    assert "version:Famous (Firelite Euphoric Edit)=Euphoric" in formatted
    assert "edition:acoustic" in formatted

    alias_rule = ArtistRule(
        rule_id="AR-PEYGAN-ALIAS",
        artist_name="Peygan | DJ Peygan",
        aliases=["P3YGAN"],
        enabled=True,
        approval_status="approved",
        verification_status="user_verified",
        preferred=["Rawstyle", "Xtra Raw"],
        discouraged=["Euphoric"],
        track_exceptions=specs,
    )
    upsert_artist_rule(db, alias_rule)

    # 1. Alias 'DJ Peygan' or 'P3YGAN' triggers the rule on original mix 'Famous'
    ev_orig = evaluate_artist_rules(
        TrackMetadata(artist="P3YGAN & Firelite", title="Famous"),
        [],
        [alias_rule],
        proposed_genre="Hardstyle",
        proposed_subgenre="Euphoric",
    )
    assert ev_orig["matched_rules"] == ["AR-PEYGAN-ALIAS"]
    assert ev_orig["discouraged_conflict"] is True

    # 2. Version-specific override applies ONLY to 'Famous (Firelite Euphoric Edit)', NOT to 'Famous (Original Mix)' or 'Famous (VIP)'!
    meta_edit = TrackMetadata(artist="DJ Peygan & Firelite", title="Famous (Firelite Euphoric Edit)", duration=170.0)
    prop_edit = build_track_proposal(meta_edit, [], artist_rules=[alias_rule])
    assert prop_edit["genre"] == "Hardstyle"
    assert prop_edit["subgenre"] == "Euphoric"
    assert field_decision([], "subgenre", prop_edit)[0] == "MEDIUM"

    meta_vip = TrackMetadata(artist="DJ Peygan & Firelite", title="Famous (VIP)", duration=160.0)
    prop_vip = build_track_proposal(meta_vip, [], artist_rules=[alias_rule])
    assert prop_vip["subgenre"] == ""

    # 3. Title exception 'Rebels=Rawphoric' applies to 'Rebels' / 'Rebels (Extended Mix)', NOT 'Rebels (Angerfist Remix)'!
    prop_reb_orig = build_track_proposal(TrackMetadata(artist="Peygan", title="Rebels (Extended Mix)"), [], artist_rules=[alias_rule])
    assert prop_reb_orig["subgenre"] == "Rawphoric"

    prop_reb_rmx = build_track_proposal(TrackMetadata(artist="Peygan", title="Rebels (Angerfist Remix)"), [], artist_rules=[alias_rule])
    assert prop_reb_rmx["subgenre"] == ""

    # 4. Built-in ARTIST_ALIASES ('Rebellion' <-> 'Rebelion') matches across spelling variants
    reb_rule = ArtistRule(rule_id="AR-REB", artist_name="Rebelion", discouraged=["Euphoric"])
    ev_reb = evaluate_artist_rules(
        TrackMetadata(artist="Rebellion", title="City Lights"),
        [],
        [reb_rule],
        proposed_genre="Hardstyle",
        proposed_subgenre="Euphoric",
    )
    assert ev_reb["matched_rules"] == ["AR-REB"]
    assert ev_reb["discouraged_conflict"] is True


def test_v205_locks_terms_holds_orphan_subgenre_bpm_halftime_slowtempo_and_missing_key(tmp_path):
    # 1. Orphan subgenre prevention when parent genre is under TERMS_HOLD or LOW
    row = _make_sheet_row(genre="Unclassified", subgenre="Needs Review", file_id="fid_orphan")
    # Restricted Discogs parent genre + open MusicBrainz subgenre? Wait: if parent requires Discogs (TERMS_HOLD under terms=False),
    # subgenre MUST NOT be written as an orphan while parent stays 'Unclassified'!
    dc_only = Candidate(
        "Discogs release", "TrackX", ["ArtistX"], duration=180.0, genre=["Hardstyle", "Rawstyle"],
        verification="Duration supported", match_confidence="exact", source_family="discogs", genre_evidence_kind="recording_specific",
    )
    prop_x = build_track_proposal(TrackMetadata(artist="ArtistX", title="TrackX", duration=180.0), [dc_only])
    out_th, dec_th, chg_th = planned_row([dc_only], prop_x, row, provider_terms_cleared=False)
    assert dec_th["genre"] == "TERMS_HOLD"
    assert dec_th["subgenre"] == "TERMS_HOLD"
    assert out_th[2] == "Unclassified"
    assert out_th[3] == "Needs Review"
    assert chg_th == []

    # 2. Manual locks & never erasing existing values when evidence is missing
    locked_row = _make_sheet_row(
        genre="Hardstyle", subgenre="Euphoric", bpm="150", key="8A", status="MOVED", file_id="fid_locked"
    )
    prop_empty = build_track_proposal(TrackMetadata(artist="ArtistX", title="MissingTrack", duration=180.0), [])
    out_lk, dec_lk, chg_lk = planned_row([], prop_empty, locked_row, provider_terms_cleared=True)
    assert out_lk[2:6] == ["Hardstyle", "Euphoric", "150", "8A"]
    assert all(dec_lk[f] == "LOCKED" for f in ("genre", "subgenre", "bpm", "key"))
    assert chg_lk == []

    # Unlocked existing concrete values are ALSO never erased when evidence is missing!
    unlocked_concrete = _make_sheet_row(
        genre="Hardstyle", subgenre="Rawstyle", bpm="155", key="", status="PENDING", file_id="fid_unlk"
    )
    out_uc, dec_uc, chg_uc = planned_row([], prop_empty, unlocked_concrete, provider_terms_cleared=True)
    assert out_uc[2:6] == ["Hardstyle", "Rawstyle", "155", ""]
    assert chg_uc == []

    # 3. Integer BPM display with raw float measurements retained, Slowtempo preserved, halftime flagged, missing key empty
    am_half = Candidate(
        "Audiometa", "HalfTrack", ["Act of Rage"], duration=200.0, bpm=77.4, key=None,
        verification="Duration supported", match_confidence="exact", source_family="audiometa",
    )
    mb_hs = Candidate(
        "MusicBrainz", "HalfTrack", ["Act of Rage"], duration=200.0, genre=["Hardstyle"],
        verification="Duration supported", match_confidence="exact", source_family="musicbrainz", genre_evidence_kind="recording_specific",
    )
    prop_ht = build_track_proposal(TrackMetadata(artist="Act of Rage", title="HalfTrack", duration=200.0), [am_half, mb_hs])
    assert prop_ht["bpm"] == 77
    assert prop_ht["bpm_display"] == "77"
    assert prop_ht["bpm_raw_measurements"][0]["raw_bpm"] == 77.4
    assert "154" in prop_ht["tempo_hint"]
    assert prop_ht["key"] == ""  # Missing key never invented!
    assert field_decision([am_half, mb_hs], "key", prop_ht)[0] == "LOW"
    assert format_display_bpm(154.6) == "155"
    assert normalize_key_to_camelot("") == ""


def test_v205_provider_attribution_medium_proposals_10_fields_and_sheet_mapping(tmp_path):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)

    class TwoDrive:
        def scan_inventory(self, root):
            if root == cfg.source_folder_id:
                yield {"id": "fid_m1", "name": "Sefa - Lovely Day.flac", "parents": [root], "md5Checksum": "md5_a"}
                yield {"id": "fid_dup", "name": "DupTrack.flac", "parents": [root], "md5Checksum": "md5_b"}
            else:
                return
                yield

        def get_children_folders(self, root):
            return {"Hardcore": ["V_HC"]}

    class MappedSheet:
        def fetch_header_row(self, *a):
            # Reordered columns: Key before BPM (full), Drive File ID at index 14
            return [
                "Original Filename", "Source Folder", "Genre", "Subgenre", "Camelot Key", "BPM (full)",
                "", "", "FLAC", "20", "", "Processing Status", "Analysis Confidence", "URL", "Drive File ID", "Notes / Override",
            ]

        def iter_tracks_rows(self, *a):
            yield 2, ["Sefa - Lovely Day.flac", "Import", "Unclassified", "Needs Review", "", "", "", "", "FLAC", "20", "", "PENDING", "", "", "fid_m1", ""]
            # Duplicate ID rows + missing ID row to verify mapping holds
            yield 3, ["DupTrack.flac", "Import", "Unclassified", "Needs Review", "", "", "", "", "FLAC", "20", "", "PENDING", "", "", "fid_dup", ""]
            yield 4, ["DupTrack.flac", "Import", "Unclassified", "Needs Review", "", "", "", "", "FLAC", "20", "", "PENDING", "", "", "fid_dup", ""]
            yield 5, ["MissingId.flac", "Import", "Unclassified", "Needs Review", "", "", "", "", "FLAC", "20", "", "PENDING", "", "", "", ""]

    from musicvault.core.inventory import scan_root

    drv = TwoDrive()
    scan_root(db, drv, cfg.source_folder_id, "source")
    scan_root(db, drv, cfg.vault_folder_id, "destination")

    db.update_hydration_result(
        "fid_m1", "success", "md5_a", method="embedded_ranged",
        metadata=TrackMetadata(version="md5_a", artist="Sefa", title="Lovely Day", duration=210.0, identity_origin="embedded"),
    )
    db.update_research_result(
        "fid_m1", "success", "md5_a",
        candidates=[
            Candidate(
                "MusicBrainz", "Lovely Day", ["Sefa"], duration=210.0, isrc="NLS242300111",
                genre=["Hardcore", "Frenchcore"], labels=["Sefa Music"],
                verification="Duration supported", match_confidence="exact",
                source_family="musicbrainz", genre_evidence_kind="recording_specific",
            ),
            Candidate(
                "Audiometa", "Lovely Day", ["Sefa"], duration=210.0, isrc="NLS242300111",
                bpm=200.0, key="6A",
                verification="Duration supported", match_confidence="exact",
                source_family="audiometa",
            ),
            Candidate(
                "HDRR", "Lovely Day", ["Sefa"], isrc="NLS242300111",
                genre=["Hardcore", "Frenchcore"], raw_source_genre=["Frenchcore"],
                verification="ISRC supported", match_confidence="exact",
                source_family="hdrr", genre_evidence_kind="artist_derived",
            ),
        ],
        provider_calls={"_meta": {"lookup_complete": True}, "MusicBrainz": {"request_made": True}},
        research_incomplete=False,
    )

    with closing(db._get_connection()) as conn:
        rep = library_report(
            conn, db, cfg,
            Namespace(scope="all", file_id=[], verbose=True, export_json="", export_csv=""),
            MappedSheet(), drv,
        )

    # Verify Sheet column mappings, missing/duplicate ID detection, and zero live writes
    assert rep["sheets"]["columns"] == {"bpm": "F", "key": "E", "genre": "C", "subgenre": "D"}
    assert rep["sheets"]["missing_ids"] == 1
    assert rep["sheets"]["duplicate_ids"] == 1
    assert rep["sheets"]["live_writes_performed"] == 0

    # Verify provider attribution is NO LONGER empty on MEDIUM single-provider proposals & 10 fields!
    mb_acc = rep["providers"]["musicbrainz"]["accepted_contribution"]
    am_acc = rep["providers"]["audiometa"]["accepted_contribution"]
    hd_acc = rep["providers"]["hdrr"]["accepted_contribution"]
    assert "genre" in mb_acc and "subgenre" in mb_acc and "label" in mb_acc and "isrc" in mb_acc
    assert "bpm" in am_acc and "key" in am_acc and "isrc" in am_acc
    # HDRR contributes to identity/isrc via exact ISRC match, NEVER to genre/subgenre on its own, and is counted as corroborating on subgenre!
    assert "isrc" in hd_acc and "genre" not in hd_acc and "subgenre" not in hd_acc
    assert rep["providers"]["hdrr"]["corroborating_contribution"].get("subgenre") == 1

    # Verify mutually exclusive 9-bucket field_breakdown sums strictly to denominator (2) for EVERY one of the 10 fields!
    denom = rep["tracks"]["unique"]["denominator"]
    assert denom == 2
    for f_name in ALL_10_FIELDS:
        assert sum(rep["field_breakdown"]["unique"][f_name].values()) == denom


def test_v205_offline_replay_dry_run_apply_resumability_idempotency_and_network_guard(tmp_path, monkeypatch):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)

    class ReplayDrive:
        def scan_inventory(self, root):
            if root == cfg.source_folder_id:
                yield {"id": "fid_r1", "name": "Firelite & PEYGAN - Famous.flac", "parents": [root], "md5Checksum": "v1"}
                yield {"id": "fid_r2", "name": "Act of Rage - Living Fast.flac", "parents": [root], "md5Checksum": "v2"}
            else:
                return
                yield

    from musicvault.core.inventory import scan_root

    scan_root(db, ReplayDrive(), cfg.source_folder_id, "source")
    scan_root(db, ReplayDrive(), cfg.vault_folder_id, "destination")

    db.update_hydration_result(
        "fid_r1", "success", "v1", method="embedded_ranged",
        metadata=TrackMetadata(version="v1", artist="Peygan & Firelite", title="Famous", duration=168.0, isrc="BEB682600029"),
    )
    db.update_hydration_result(
        "fid_r2", "success", "v2", method="embedded_ranged",
        metadata=TrackMetadata(version="v2", artist="Act of Rage", title="Living Fast", duration=240.0, isrc="NLFL72401034"),
    )

    # Seed HDRR SQLite catalogue cache + MusicBrainz provider_cache WITHOUT materializing candidates yet!
    hdrr_prov = HDRRProvider(db=db, offline_only=True)
    parsed_artist = {
        "artist_slug": "peygan",
        "name": "PEYGAN",
        "genres": ["Frenchcore", "Hardcore"],
        "spotify_url": "",
        "followers": 1000,
        "tracked_releases": 1,
        "total_tracks": 1,
        "page": 1,
        "items": [{
            "track_slug": "famous-9",
            "title": "Famous",
            "artists": ["Firelite", "PEYGAN"],
            "artist_slugs": ["firelite", "peygan"],
            "raw_genre_slug": "euphoric-hardstyle",
            "raw_genre_label": "Euphoric Hardstyle",
            "release_date": "2026-01-21",
            "release_year": 2026,
            "popularity": 32,
            "isrc": "BEB682600029",
            "detail_fetched": 1,
        }],
    }
    hdrr_prov._upsert_catalogue(parsed_artist, mark_complete=True)

    mb_search_key = BaseProvider._build_cache_key(
        "https://musicbrainz.org/ws/2/recording",
        {"query": "isrc:NLFL72401034", "fmt": "json", "limit": 15},
    )
    mb_detail_key = BaseProvider._build_cache_key(
        "https://musicbrainz.org/ws/2/recording/rec-lf-1",
        {"fmt": "json", "inc": "isrcs+genres+tags+releases"},
    )
    db.set_cache("musicbrainz", mb_search_key, {
        "recordings": [{"id": "rec-lf-1", "title": "Living Fast", "length": 240000, "artist-credit": [{"name": "Act of Rage"}]}]
    })
    db.set_cache("musicbrainz", mb_detail_key, {
        "id": "rec-lf-1", "title": "Living Fast", "length": 240000,
        "isrcs": ["NLFL72401034"],
        "genres": [{"name": "hardstyle", "count": 2}, {"name": "rawstyle", "count": 1}],
        "releases": [{"label-info": [{"label": {"name": "Minus Is More"}}]}],
    })
    # Also seed an empty non-reusable cache payload to verify inspect_cached_evidence_availability distinguishes it!
    db.set_cache("musicbrainz", "empty_ck", {"recordings": []})

    with closing(db._get_connection()) as conn:
        avail = inspect_cached_evidence_availability(conn)
    assert avail["provider_cache"]["musicbrainz"]["reusable_entries"] == 2
    assert avail["provider_cache"]["musicbrainz"]["empty_or_non_reusable"] == 1
    assert avail["hdrr_catalogue_cache"]["tracks_cached"] == 1

    # 1. Verify hard offline network guard blocks outbound HTTP immediately
    guard_cnt: dict[str, int] = {}
    with enforce_offline_network_guard(guard_cnt):
        with pytest.raises(OfflineNetworkBlockedError):
            requests.Session().get("https://example.invalid/should-never-connect")
    assert guard_cnt["blocked_attempts"] == 1

    # 2. Dry-run CLI replay (default): leaves SQLite database byte-for-byte unchanged & 0 network calls!
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(tmp_path))
    assert db.get_candidates("fid_r1") == []
    assert db.get_candidates("fid_r2") == []
    dry_json = tmp_path / "replay_dry.json"
    dry_csv = tmp_path / "replay_dry.csv"
    rev_csv = tmp_path / "replay_queues.csv"
    rc = cli_main([
        "replay-research", "--offline",
        "--export-json", str(dry_json),
        "--export-csv", str(dry_csv),
        "--export-review-csv", str(rev_csv),
    ])
    assert rc == 0
    # Source DB must still have 0 materialized candidates after dry-run!
    assert db.get_candidates("fid_r1") == []
    assert db.get_candidates("fid_r2") == []
    dry_payload = json.loads(dry_json.read_text())
    assert dry_payload["replay_summary"]["dry_run"] is True
    assert dry_payload["replay_summary"]["network_requests"] == 0
    assert dry_payload["replay_summary"]["stats"]["tracks_recovered_from_hdrr_cache"] == 1
    assert dry_payload["replay_summary"]["stats"]["tracks_recovered_from_musicbrainz_cache"] == 1
    assert len(dry_payload["review_queues"]["artist_conflicts"]) == 1  # Famous — Peygan & Firelite flagged!

    # 3. Resumable batch `--apply` (requiring verified backup): run limit=1 first, then --resume for remaining!
    with pytest.raises(Exception, match="verified SQLite backup"):
        execute_offline_research_replay(cfg, db, apply=True, offline=True)

    bak_path = db.create_verified_backup("test_replay")
    res_part1 = execute_offline_research_replay(
        cfg, db, apply=True, offline=True, limit=1, batch_size=1, run_id="res_run_1", verified_backup_path=bak_path,
    )
    assert res_part1["replay_summary"]["selected_tracks"] == 1
    assert len(db.get_candidates("fid_r1")) == 1
    assert len(db.get_candidates("fid_r2")) == 0

    res_part2 = execute_offline_research_replay(
        cfg, db, apply=True, offline=True, limit=0, batch_size=1, resume=True, run_id="res_run_1", verified_backup_path=bak_path,
    )
    assert res_part2["replay_summary"]["resumed_already_completed"] == 1
    assert res_part2["replay_summary"]["stats"]["tracks_processed"] == 1
    assert len(db.get_candidates("fid_r2")) == 1

    # Verify `_replay` stamp is distinct from `_meta`
    t2_after = db.get_track("fid_r2")
    p_calls_t2 = json.loads(t2_after.provider_calls_json)
    assert p_calls_t2["_replay"]["mode"] == "offline_cached_replay"
    assert "_meta" not in p_calls_t2

    # 4. Strict idempotency: running `--apply` again updates 0 tracks and produces identical coverage!
    res_idem = execute_offline_research_replay(
        cfg, db, apply=True, offline=True, run_id="idem_run_2", verified_backup_path=bak_path,
    )
    assert res_idem["replay_summary"]["stats"].get("tracks_candidates_updated", 0) == 0
    assert res_idem["replay_summary"]["stats"]["tracks_already_up_to_date"] == 2
    assert res_idem["after_coverage"]["field_breakdown"] == res_part2["after_coverage"]["field_breakdown"]


def test_v205_hard_dance_and_negative_control_precision_benchmark():
    bm = evaluate_evidence_classification_benchmark(save_medium=True)
    assert bm["failed_count"] == 0
    assert bm["passed_count"] == bm["total_fixtures"]
    assert bm["genre_precision"] == 1.0
    assert bm["genre_false_positives"] == 0
    assert bm["subgenre_precision"] == 1.0
    assert bm["subgenre_false_positives"] == 0
    assert bm["genre_coverage_on_eligible"] == 1.0
    assert bm["subgenre_coverage_on_eligible"] == 1.0


def test_v205_replay_per_track_failure_isolation(tmp_path, monkeypatch):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)
    from musicvault.core.inventory import scan_root
    from musicvault.core import replay as replay_mod

    class ThreeDrive:
        def scan_inventory(self, root):
            if root == cfg.source_folder_id:
                yield {"id": "fid_a", "name": "Act of Rage - A.flac", "parents": [root], "md5Checksum": "va"}
                yield {"id": "fid_bad", "name": "Bad - Track.flac", "parents": [root], "md5Checksum": "vb"}
                yield {"id": "fid_c", "name": "Sefa - C.flac", "parents": [root], "md5Checksum": "vc"}
            else:
                return
                yield

    scan_root(db, ThreeDrive(), cfg.source_folder_id, "source")
    scan_root(db, ThreeDrive(), cfg.vault_folder_id, "destination")
    for fid, art, tit, ver in (("fid_a", "Act of Rage", "A", "va"), ("fid_bad", "Bad", "Track", "vb"), ("fid_c", "Sefa", "C", "vc")):
        db.update_hydration_result(fid, "success", ver, method="embedded_ranged", metadata=TrackMetadata(version=ver, artist=art, title=tit, duration=180.0))

    orig_build = replay_mod.build_track_proposal

    def _faulty_build(meta, candidates, artist_rules=None, file_id=""):
        if file_id == "fid_bad":
            raise RuntimeError("Simulated isolated row fault")
        return orig_build(meta, candidates, artist_rules=artist_rules, file_id=file_id)

    monkeypatch.setattr(replay_mod, "build_track_proposal", _faulty_build)
    out = execute_offline_research_replay(cfg, db, apply=False, offline=True)
    assert out["replay_summary"]["stats"]["tracks_processed"] == 2
    assert out["replay_summary"]["isolated_failures_count"] == 1
    assert out["isolated_failures"][0]["file_id"] == "fid_bad"


def test_v205_replay_idempotency_with_legacy_conflicts_and_duplicate_rows(tmp_path):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)
    from musicvault.core.inventory import scan_root

    class ConflictDrive:
        def scan_inventory(self, root):
            if root == cfg.source_folder_id:
                yield {"id": "fid_vc", "name": "Atmozfears - Release (10 Year Remix).flac", "parents": [root], "md5Checksum": "v_vc"}
                yield {"id": "fid_dup", "name": "Act of Rage - Living Fast.flac", "parents": [root], "md5Checksum": "v_dup"}
            else:
                return
                yield

    scan_root(db, ConflictDrive(), cfg.source_folder_id, "source")
    scan_root(db, ConflictDrive(), cfg.vault_folder_id, "destination")
    db.update_hydration_result(
        "fid_vc",
        "success",
        "v_vc",
        method="embedded_ranged",
        metadata=TrackMetadata(version="v_vc", artist="Atmozfears", title="Release (10 Year Remix)", duration=210.0),
    )
    db.update_hydration_result(
        "fid_dup",
        "success",
        "v_dup",
        method="embedded_ranged",
        metadata=TrackMetadata(version="v_dup", artist="Act of Rage", title="Living Fast", duration=180.0),
    )

    # Insert legacy pre-v2.0.5 rows directly (missing provenance, wrong old verification, duplicate rows)
    with db._get_connection() as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO candidates(file_id, provider, title, artists_json, duration, genre_json, verification, created_utc, content_version, is_stale, match_confidence, source_family)
                VALUES ('fid_vc', 'Discogs release', 'Release', '["Atmozfears"]', 210.0, '["Hardstyle"]', 'Duration supported', '2026-11-28T00:00:00Z', 'v_vc', 0, '', 'discogs')
                """
            )
            for _ in range(2):
                conn.execute(
                    """
                    INSERT INTO candidates(file_id, provider, title, artists_json, duration, genre_json, verification, created_utc, content_version, is_stale, match_confidence, source_family)
                    VALUES ('fid_dup', 'SonoVault', 'Living Fast', '["Act of Rage"]', 240.0, '["Hardstyle"]', 'Text only', '2026-11-28T00:00:00Z', 'v_dup', 0, '', 'sonovault')
                    """
                )

    bak = db.create_verified_backup("pre_conflict_idemp")
    run1 = execute_offline_research_replay(cfg, db, apply=True, offline=True, verified_backup_path=bak, run_id="idemp_1")
    assert run1["replay_summary"]["stats"]["tracks_candidates_updated"] == 2

    run2 = execute_offline_research_replay(cfg, db, apply=True, offline=True, verified_backup_path=bak, run_id="idemp_2")
    assert run2["replay_summary"]["stats"].get("tracks_candidates_updated", 0) == 0
    assert run2["replay_summary"]["stats"]["tracks_already_up_to_date"] == 2


