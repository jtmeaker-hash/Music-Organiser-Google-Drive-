"""v2.1.3 metadata-quality regressions (fixtures only; zero live calls, zero production data).

Covers the three things this release is allowed to change:

* recording-specific parent-genre resolution: one supported parent resolves, several genuine parents
  stay unresolved with the conflict named, and a weak HDRR artist hint can neither veto nor create a
  parent (production cases reproduced from the supplied diagnostics as fixtures);
* raw acoustic predictions are reported separately from accepted metadata, including LOW keys that
  were previously invisible;
* the offline benchmark and read-only resolution preview consume existing data only (no audio, no
  provider, no DB write).

Plus two narrow execution follow-ups: sequential ``budget_remaining_before`` telemetry and local
acoustic candidate identity provenance.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.cli.commands import run_benchmark_key, run_diagnose, run_resolve_preview
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.key_benchmark import (
    canonical_camelot,
    key_relation,
    parse_label_rows,
    score_benchmark,
)
from musicvault.core.rules import (
    GENRE_PARENT_CONFLICT,
    GENRE_POLICY_LEGACY,
    GENRE_RESOLVED,
    build_track_proposal,
    field_decision,
    recording_specific_parents,
)
from musicvault.models import Candidate, TrackMetadata
from musicvault.providers.hdrr import HDRRProvider

from tests.test_v212_acoustic_executor import (
    _MemoryDrive,
    _cfg,
    _db,
    _rows,
    _sql,
    _track,
    wav_blob,
)
from tests.test_v206_acoustic_licensing_and_orchestration import _write_synth_wav


# ---------------------------------------------------------------------------------------------
# Fixture builders (mirroring the observed production evidence shape, not invented labels)
# ---------------------------------------------------------------------------------------------

def _meta(artist: str, title: str, duration: float) -> TrackMetadata:
    return TrackMetadata(
        artist=artist,
        title=title,
        duration=duration,
        identity_origin="embedded",
        identity_confidence="verified_embedded",
    )


def _discogs(title: str, artists, duration: float, genres, entries: int = 1):
    return [
        Candidate(
            provider="Discogs release",
            title=title,
            artists=list(artists),
            duration=duration,
            genre=list(genres),
            verification="Duration supported",
            match_confidence="exact",
            source_family="discogs",
            genre_evidence_kind="recording_specific",
            source_metadata={"genre_provenance_status": "recording_specific"},
        )
        for _ in range(entries)
    ]


def _sonovault(title: str, artists, duration: float, genres):
    return Candidate(
        provider="SonoVault",
        title=title,
        artists=list(artists),
        duration=duration,
        genre=list(genres),
        verification="Duration supported",
        match_confidence="exact",
        source_family="sonovault",
        genre_evidence_kind="recording_specific",
    )


def _hdrr(
    title: str,
    artists,
    genres,
    *,
    verification: str = "Text only",
    match_confidence: str = "text_only_unverified",
    provenance_status: str = "artist_level_genre_only",
):
    return Candidate(
        provider="HDRR",
        title=title,
        artists=list(artists),
        genre=list(genres),
        raw_source_genre=list(genres),
        verification=verification,
        match_confidence=match_confidence,
        source_family="hdrr",
        genre_evidence_kind="artist_derived",
        source_metadata={"genre_provenance_status": provenance_status},
    )


ALAGUAN = (
    _meta("Alaguan", "Come Set Me Free (Radio Mix)", 141.6),
    _discogs("Come Set Me Free (Radio Mix)", ["Alaguan"], 141.0, ["Happy Hardcore", "Hardcore", "Electronic"])
    + [_hdrr("Come Set Me Free (Radio Mix)", ["Alaguan"], ["Happy Hardcore"])],
)
HIGHER = (
    _meta("Third Party", "Higher", 288.0),
    _discogs("Higher", ["Third Party"], 288.0, ["Electro House", "Progressive House", "Electronic"], 2)
    + [_sonovault("Higher", ["Third Party"], 288.0, ["Electronic", "Electro"])],
)
IGNITE = (
    _meta("Captain Curtis & Technikore", "Ignite the Sky", 165.93),
    _discogs("Ignite the Sky", ["Captain Curtis", "Technikore"], 165.0, ["Happy Hardcore", "Hardcore", "Electronic"])
    + [
        _sonovault("Ignite the Sky", ["Captain Curtis", "Technikore"], 166.0, ["Hardcore"]),
        _hdrr("Ignite the Sky", ["Captain Curtis", "Technikore"], ["Happy Hardcore"]),
    ],
)
HIGH_UP = (
    _meta("Dougal & Mike Reverie", "High Up", 199.32),
    [
        _sonovault("High Up", ["Dougal", "Mike Reverie"], 199.0, ["Hardcore"]),
        _hdrr("High Up", ["Dougal", "Mike Reverie"], ["Happy Hardcore"], verification="ISRC supported", match_confidence="exact"),
    ],
)
ESCAPE = (
    _meta("Da Tweekaz", "Escape", 182.35),
    [
        _sonovault("Escape", ["Da Tweekaz"], 182.0, ["Hardstyle"]),
        _hdrr("Escape", ["Da Tweekaz"], ["Hardstyle"], verification="ISRC supported", match_confidence="exact"),
    ],
)
HOME = (
    _meta("Darren Styles, Dougal & Jacob Wellfair", "Home", 254.0),
    _discogs("Home", ["Darren Styles", "Dougal", "Jacob Wellfair"], 254.0, ["Happy Hardcore", "Electronic"], 2)
    + [_hdrr("Home", ["Darren Styles", "Dougal", "Jacob Wellfair"], ["Happy Hardcore"])],
)
SLIDE_AWAY = (
    _meta("Audien & MAKJ", "Slide Away feat. Julia Church", 188.0),
    [
        _sonovault("Slide Away", ["Audien", "MAKJ"], 188.0, ["Dance"]),
        _hdrr(
            "Slide Away",
            ["Audien", "MAKJ"],
            ["Electro"],
            match_confidence="fuzzy",
            provenance_status="track_level_fuzzy_match_hold",
        ),
    ],
)
SELFIE = (_meta("Wolfgang Munster", "#Selfie", 128.0), [])
# Stored evidence only: the 191 s Extended Mix entries were rejected upstream by duration, so they are
# not part of the candidate set the resolver ever sees.
COME_WITH_ME = (
    _meta("Darren Styles & KYANU", "Come With Me", 166.09),
    [
        Candidate(
            provider="MusicBrainz",
            title="Come With Me",
            artists=["Darren Styles", "KYANU"],
            duration=166.0,
            verification="Duration supported",
            match_confidence="exact",
            source_family="musicbrainz",
            genre=[],
        ),
        _hdrr("Come With Me", ["Darren Styles", "KYANU"], ["Hardstyle"]),
    ],
)


# ---------------------------------------------------------------------------------------------
# A/B: recording-specific parent resolution policy
# ---------------------------------------------------------------------------------------------

def test_alaguan_multi_parent_recording_evidence_is_unresolved_not_lexical():
    meta, cands = ALAGUAN
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == ""
    assert proposal["genre_resolution"]["state"] == GENRE_PARENT_CONFLICT
    assert set(proposal["genre_resolution"]["parents"]) == {"Happy Hardcore", "Hardcore"}
    level, reason = field_decision(cands, "genre", proposal)
    assert level == "LOW"
    assert "multiple parent genres (Happy Hardcore, Hardcore)" in reason


def test_alaguan_reason_names_recording_conflict_not_the_weak_hdrr_hint():
    meta, cands = ALAGUAN
    proposal = build_track_proposal(meta, cands)
    _, reason = field_decision(cands, "genre", proposal)
    assert "HDRR" not in reason
    # The HDRR hint is still retained, but as a separate non-promotion hint.
    assert any(h["source_family"] == "hdrr" for h in proposal["non_promotion_hints"])


def test_higher_umbrella_and_sibling_tags_do_not_pick_electro_or_house():
    meta, cands = HIGHER
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == ""
    assert proposal["genre_resolution"]["state"] == GENRE_PARENT_CONFLICT
    assert set(proposal["genre_resolution"]["parents"]) == {"Electro", "House"}
    level, reason = field_decision(cands, "genre", proposal)
    assert level == "LOW" and "multiple parent genres (Electro, House)" in reason


def test_ignite_cross_source_disagreement_stays_explicit():
    meta, cands = IGNITE
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == ""
    assert set(proposal["genre_resolution"]["parents"]) == {"Happy Hardcore", "Hardcore"}
    level, reason = field_decision(cands, "genre", proposal)
    assert level == "LOW" and "multiple parent genres" in reason


def test_weak_hdrr_isrc_hint_does_not_veto_accepted_sonovault_parent():
    meta, cands = HIGH_UP
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == "Hardcore"
    assert proposal["genre_resolution"]["state"] == GENRE_RESOLVED
    level, reason = field_decision(cands, "genre", proposal)
    assert level == "MEDIUM"
    assert "cross-source" not in reason
    # Before the fix the same fixture produced the weak-hint veto, which is what production showed.
    legacy = build_track_proposal(meta, cands, genre_policy=GENRE_POLICY_LEGACY)
    legacy_level, legacy_reason = field_decision(cands, "genre", legacy)
    assert legacy_level == "LOW" and "cross-source genre disagreement" in legacy_reason


def test_escape_keeps_hardstyle_and_does_not_invent_euphoric_from_artist_profile():
    meta, cands = ESCAPE
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == "Hardstyle"
    assert proposal["subgenre"] == ""
    assert field_decision(cands, "genre", proposal)[0] == "MEDIUM"


def test_home_parent_supported_but_two_discogs_entries_are_not_independent():
    meta, cands = HOME
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == "Happy Hardcore"
    assert proposal["subgenre"] == ""
    level, _ = field_decision(cands, "genre", proposal)
    assert level == "MEDIUM"  # one source family, even with two entries


def test_slide_away_umbrella_genre_and_fuzzy_electro_are_not_promoted():
    meta, cands = SLIDE_AWAY
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == ""
    assert proposal["genre_resolution"]["state"] == "no_recording_specific_genre"


def test_selfie_without_genre_evidence_stays_unknown():
    meta, cands = SELFIE
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == "" and proposal["subgenre"] == ""
    assert recording_specific_parents(cands) == {}


def test_come_with_me_artist_hint_and_wrong_edition_do_not_promote_genre():
    meta, cands = COME_WITH_ME
    proposal = build_track_proposal(meta, cands)
    assert proposal["genre"] == "" and proposal["subgenre"] == ""
    assert proposal["genre_resolution"]["state"] == "no_recording_specific_genre"
    level, reason = field_decision(cands, "genre", proposal)
    assert level == "LOW"
    assert "requires independent track-level confirmation" in reason


def test_legacy_policy_reproduces_the_v212_lexical_tie_break_for_preview():
    meta, cands = ALAGUAN
    proposal = build_track_proposal(meta, cands, genre_policy=GENRE_POLICY_LEGACY)
    assert proposal["genre"] == "Hardcore"
    _, reason = field_decision(cands, "genre", proposal)
    assert "HDRR artist-derived" in reason


# ---------------------------------------------------------------------------------------------
# D1: sequential budget telemetry and per-file transfer cap
# ---------------------------------------------------------------------------------------------

def _acoustic_track(db, cfg, fid: str, *, size: int = 0):
    _track(db, fid, size=size)
    _sql(
        db,
        "UPDATE tracks SET name=? WHERE file_id=?",
        (f"Alaguan - Come Set Me Free (Radio Mix) [{fid}].wav", fid),
    )
    _sql(
        db,
        "UPDATE root_membership SET role='vault', root_id='root_vault' WHERE file_id=?",
        (fid,),
    )


def test_budget_remaining_before_is_charged_sequentially_per_attempt(tmp_path, wav_blob):
    from musicvault.core.scan_orchestrator import execute_acoustic_batch

    cfg = _cfg(tmp_path)
    db = _db(cfg)
    ids = [f"1M_d5a7WsCtQ2AvZih5qMfLNuOyFyd{'0' * 4}{i}" for i in range(3)]
    for fid in ids:
        _acoustic_track(db, cfg, fid, size=len(wav_blob))
    drive = _MemoryDrive({fid: wav_blob for fid in ids})

    summary = execute_acoustic_batch(
        cfg, db, drive, scope="library", file_ids=ids, limit=3, max_mib=64.0, max_file_mib=10.0
    )
    assert summary["attempted"] == 3, summary["per_file"]
    entries = summary["per_file"]
    cap = summary["budget"]["total_cap_bytes"]
    assert entries[0]["budget_remaining_before"] == cap
    assert entries[1]["budget_remaining_before"] == cap - entries[0]["bytes"]
    assert entries[2]["budget_remaining_before"] == cap - entries[0]["bytes"] - entries[1]["bytes"]
    assert entries[0]["bytes"] > 0


def test_per_file_cap_does_not_transfer_a_whole_larger_wav(tmp_path):
    from musicvault.core.scan_orchestrator import execute_acoustic_batch

    path = tmp_path / "large_170.wav"
    _write_synth_wav(path, 170.0, [[220.0, 261.63, 329.63], [146.83, 174.61, 220.0]], dur_s=40.0, sr=22050)
    blob = path.read_bytes()
    assert len(blob) > 1024 * 1024  # bigger than the 1 MiB per-file cap used below

    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    _acoustic_track(db, cfg, fid, size=len(blob))
    drive = _MemoryDrive({fid: blob})

    summary = execute_acoustic_batch(
        cfg, db, drive, scope="library", file_ids=[fid], limit=1, max_mib=64.0, max_file_mib=1.0
    )
    entry = summary["per_file"][0]
    assert entry["outcome"] == "attempted"
    assert entry["bytes"] < len(blob)
    assert summary["budget"]["per_file_cap_bytes"] == 1024 * 1024
    assert summary["bytes_transferred"] <= 2 * 1024 * 1024


# ---------------------------------------------------------------------------------------------
# A5: raw LOW key evidence is visible but never accepted
# ---------------------------------------------------------------------------------------------

def test_diagnose_exposes_raw_low_key_separately_from_accepted_key(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    _track(db, fid)
    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": "f351eee70a40d420c1762104501675f1",
            "status": "completed",
            "bpm": 170,
            "bpm_confidence": "MEDIUM",
            "raw_key": "A minor",
            "key": "8A",
            "key_confidence": "LOW",
            "key_reason": "ambiguous harmony fits multiple keys (8A; best=8A); retained for review",
            "key_correlation": 0.61,
            "key_margin": 0.05,
            "windows_analyzed": 6,
            "analyzer_version": ACOUSTIC_ANALYZER_VERSION,
        }
    )
    payload = run_diagnose(cfg, db, file_ids=[fid], quiet=True)
    record = payload["records"][0]
    raw = record["acoustic_evidence"]["raw_prediction"]
    assert raw["available"] is True
    assert raw["key"] == "8A" and raw["key_confidence"] == "LOW"
    assert raw["accepted_by_engine"] is False
    assert raw["key_reason"].startswith("ambiguous harmony")
    assert record["fields"]["key"]["value"] in (None, "")

    from musicvault.core import validation as V

    rows = V.validation_export_rows(payload["records"])
    assert rows[0]["acoustic_raw_key"] == "A minor"
    assert rows[0]["acoustic_predicted_key"] == "8A"
    assert rows[0]["acoustic_key_confidence"] == "LOW"
    assert rows[0]["acoustic_accepted_key"] == ""
    assert "acoustic_key_reason" in V.VALIDATION_CSV_FIELDS


# ---------------------------------------------------------------------------------------------
# B5: offline resolution preview is read-only
# ---------------------------------------------------------------------------------------------

def _resolved_track(db, fid: str) -> None:
    _track(db, fid)
    db.update_research_result(
        fid,
        "success",
        "f351eee70a40d420c1762104501675f1",
        candidates=_discogs(
            "Come Set Me Free (Radio Mix)", ["Alaguan"], 141.0, ["Happy Hardcore", "Hardcore", "Electronic"]
        )
        + [_hdrr("Come Set Me Free (Radio Mix)", ["Alaguan"], ["Happy Hardcore"])],
        provider_calls={},
    )


def test_resolve_preview_reports_before_after_and_writes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    _resolved_track(db, fid)
    before_rows = _rows(db, "SELECT * FROM candidates ORDER BY id")
    before_analyses = _rows(db, "SELECT * FROM acoustic_analyses ORDER BY file_id")

    payload = run_resolve_preview(cfg, db, file_ids=[fid], export_json=tmp_path / "preview.json")

    assert payload["mode"] == "read_only"
    assert payload["network_requests"] == 0 and payload["db_mutations"] == 0
    record = payload["records"][0]
    assert record["fields"]["genre"]["before_value"] == "Hardcore"
    assert record["fields"]["genre"]["after_value"] == ""
    assert "multiple parent genres" in record["fields"]["genre"]["after_reason"]
    assert _rows(db, "SELECT * FROM candidates ORDER BY id") == before_rows
    assert _rows(db, "SELECT * FROM acoustic_analyses ORDER BY file_id") == before_analyses
    assert json.loads((tmp_path / "preview.json").read_text(encoding="utf-8"))["records"][0]["file_id"] == fid


def test_resolve_preview_unknown_id_errors_without_writes(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    payload = run_resolve_preview(cfg, db, file_ids=["not_a_stored_id"])
    assert payload["mode"] == "error"
    assert payload["db_mutations"] == 0


# ---------------------------------------------------------------------------------------------
# A2/A3: benchmark scoring and CLI
# ---------------------------------------------------------------------------------------------

def test_key_relation_distinguishes_relative_and_parallel_errors():
    assert key_relation("8A", "8A") == "exact"
    assert key_relation("8A", "8B") == "relative_major_minor"
    assert key_relation("8A", "11B") == "parallel_major_minor"  # A minor vs A major
    assert key_relation("8A", "5B") == "other"
    # Named references normalize to Camelot instead of being rejected.
    assert canonical_camelot("a minor") == "8A"
    assert canonical_camelot("") == ""


def test_benchmark_scores_coverage_exact_accuracy_and_error_patterns(tmp_path):
    labels, problems = parse_label_rows(
        [
            {"file_id": "a", "expected_key": "8A", "expected_bpm": "170", "label_source": "user vinyl rip"},
            {"file_id": "b", "expected_key": "11A", "expected_bpm": "158", "label_source": "user vinyl rip"},
            {"file_id": "c", "expected_key": "9A", "expected_bpm": "170", "label_source": "user vinyl rip"},
            {"file_id": "d", "expected_key": "1A", "expected_bpm": "155", "label_source": "user vinyl rip"},
        ]
    )
    assert problems == []
    measurements = [
        {"file_id": "a", "raw_key": "8A", "key_confidence": "MEDIUM", "bpm": 170, "status": "completed"},
        {"file_id": "b", "raw_key": "11B", "key_confidence": "LOW", "bpm": 316, "status": "completed"},
        {"file_id": "c", "raw_key": "", "key_confidence": "LOW", "bpm": 169, "status": "completed"},
    ]
    report = score_benchmark(labels, measurements)
    assert report["measured"] == 3
    assert report["missing_or_not_completed"] == ["d"]
    assert report["key"]["raw_measured"] == 2
    assert report["key"]["raw_exact"] == 1
    assert report["key"]["relations"]["relative_major_minor"] == 1
    assert report["key"]["unresolved"] == 1
    assert report["bpm"]["within_1"] == 2
    assert report["bpm"]["octave_errors"] == 1
    assert report["label_provenance"]["declared"] is True


def test_benchmark_flags_undeclared_label_provenance_and_duplicate_ids():
    labels, problems = parse_label_rows(
        [
            {"file_id": "a", "expected_key": "8A"},
            {"file_id": "a", "expected_key": "9A"},
            {"file_id": "b", "expected_key": "not-a-key"},
        ]
    )
    assert len(labels) == 1
    assert any("duplicate_file_id" in p for p in problems)
    assert any("unrecognized_expected_key" in p for p in problems)
    report = score_benchmark(labels, [])
    assert report["label_provenance"]["declared"] is False


def test_benchmark_key_cli_exports_without_touching_the_database(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    labels_path = tmp_path / "labels.csv"
    labels_path.write_text(
        "file_id,expected_key,expected_bpm,label_source\n"
        "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3,8A,170,user reference\n",
        encoding="utf-8",
    )
    measurements_path = tmp_path / "run.json"
    measurements_path.write_text(
        json.dumps(
            {
                "results": [
                    {"file_id": "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3", "key": "8B", "key_confidence": "LOW", "bpm": 170, "status": "completed"}
                ]
            }
        ),
        encoding="utf-8",
    )
    before = _rows(db, "SELECT * FROM candidates")
    report = run_benchmark_key(
        cfg,
        labels_path=labels_path,
        measurements_path=measurements_path,
        export_json=tmp_path / "report.json",
        export_csv=tmp_path / "report.csv",
        quiet=True,
    )
    assert report["mode"] == "offline_scoring"
    assert report["db_mutations"] == 0 and report["network_requests"] == 0
    assert report["key"]["relations"]["relative_major_minor"] == 1
    assert (tmp_path / "report.json").exists() and (tmp_path / "report.csv").exists()
    assert _rows(db, "SELECT * FROM candidates") == before


# ---------------------------------------------------------------------------------------------
# D2: local acoustic identity provenance
# ---------------------------------------------------------------------------------------------

def test_local_acoustic_candidate_records_whether_identity_was_hydrated(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    _track(db, fid)
    track = db.get_track(fid) if hasattr(db, "get_track") else None
    if track is None:
        track = next(t for t in db.get_all_tracks(live_only=False) if t.file_id == fid)

    from musicvault.core.acoustic import AcousticAnalysisResult

    result = AcousticAnalysisResult(file_id=fid, content_version="v1", bpm=170, bpm_confidence="MEDIUM", raw_key="A minor", key="8A", key_confidence="MEDIUM")
    hydrated = result.to_candidate(track)
    assert hydrated is not None
    assert hydrated.source_metadata["identity_trusted"] is True
    assert hydrated.source_metadata["identity_source"] == "hydrated_metadata"
    assert hydrated.source_metadata["key_reason"] == result.key_reason

    filename_meta = TrackMetadata(
        artist="", title="Alaguan - Come Set Me Free (Radio Mix).wav", identity_origin="filename fallback"
    )
    from musicvault.models import Track

    filename_track = Track(fid, "Alaguan - Come Set Me Free (Radio Mix).wav", metadata=filename_meta)
    untrusted = result.to_candidate(filename_track)
    assert untrusted is not None
    assert untrusted.source_metadata["identity_trusted"] is False
    assert untrusted.source_metadata["identity_source"] == "filename_or_partial_identity"


# ---------------------------------------------------------------------------------------------
# C: HDRR provenance distinctions (offline fixtures only)
# ---------------------------------------------------------------------------------------------

def _hdrr_item(**overrides):
    item = {
        "track_slug": "come-set-me-free-radio-mix",
        "title": "Come Set Me Free (Radio Mix)",
        "artists": ["Alaguan"],
        "artist_slugs": ["alaguan"],
        "raw_genre_slug": "happy-hardcore",
        "raw_genre_label": "Happy Hardcore",
        "release_date": "2020-01-01",
        "release_year": 2020,
        "isrc": "NLX123456789",
        "popularity": 1,
        "spotify_url": "",
    }
    item.update(overrides)
    return item


def test_hdrr_exact_track_genre_is_track_level_catalogue_evidence():
    provider = HDRRProvider(db=None, offline_only=True)
    cand = provider._build_candidate(_hdrr_item(), "exact")
    assert cand.genre_evidence_kind == "recording_specific"
    assert cand.source_metadata["genre_provenance_status"] == "track_level_catalogue_genre"


def test_hdrr_fuzzy_track_genre_and_artist_only_genre_stay_artist_derived():
    provider = HDRRProvider(db=None, offline_only=True)
    fuzzy = provider._build_candidate(_hdrr_item(), "fuzzy")
    assert fuzzy.genre_evidence_kind == "artist_derived"
    assert fuzzy.source_metadata["genre_provenance_status"] == "track_level_fuzzy_match_hold"

    artist_only = provider._build_candidate(_hdrr_item(raw_genre_slug="", raw_genre_label=""), "exact")
    assert artist_only.genre_evidence_kind == "artist_derived"
    assert artist_only.source_metadata["genre_provenance_status"] == "artist_level_genre_only"
    assert artist_only.genre == []


def test_hdrr_offline_cache_path_never_reports_a_live_request():
    provider = HDRRProvider(db=None, offline_only=True)
    row, outcome = provider._resolve_and_cache_artist("Alaguan")
    assert row is None
    assert outcome.from_cache is True
    assert outcome.request_made is False
