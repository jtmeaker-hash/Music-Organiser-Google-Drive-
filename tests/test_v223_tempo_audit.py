"""v2.2.3 acoustic BPM accuracy audit.

The production preview clustered near 160 BPM. These fixtures establish the behaviour the release
needs: describe the distribution, detect half/double tempo only with corroborating evidence, detect
rounding/variable/weak/cluster cases, and never force a valid value into a genre band. No audio, no
network: acoustic rows and catalogue candidates are local fixtures.
"""
from __future__ import annotations

import pytest

from musicvault.config import Config
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.tempo_audit import (
    SUSPICIOUS_VERDICTS,
    VERDICT_CLUSTER,
    VERDICT_DOUBLE,
    VERDICT_GENRE_BIAS,
    VERDICT_HALF,
    VERDICT_MULTI_SOURCE,
    VERDICT_OK,
    VERDICT_ROUNDING,
    VERDICT_VARIABLE,
    VERDICT_WEAK,
    audit_bpm_evidence,
    genre_tempo_expectation,
    genre_tempo_profile,
    recommend_integer_bpm,
    tempo_audit_summary,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

SOURCE_ROOT = "root_source"
VAULT_ROOT = "root_vault"


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------


def _cfg(tmp_path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", SOURCE_ROOT)
    cfg.set("VAULT_FOLDER_ID", VAULT_ROOT)
    return cfg


def _db(cfg: Config) -> Database:
    return Database(cfg.db_path)


def _member(db: Database, fid: str, role: str = "source", root: str = SOURCE_ROOT) -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES (?, ?, ?, 'folder_1', '["folder_1"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (role, root, fid),
        )


def _track(db: Database, fid: str, *, title: str = "Track", version: str = "v1", embedded_bpm: str = "") -> None:
    db.save_track(
        Track(
            fid,
            f"Artist - {title}.flac",
            is_live_source=True,
            metadata=TrackMetadata(
                version=version,
                artist="Artist",
                title=title,
                duration=200.0,
                embedded_bpm=embedded_bpm,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _member(db, fid)
    with db._get_connection() as conn, conn:
        conn.execute(
            "UPDATE tracks SET hydration_status='success', hydration_version=?, "
            "hydration_method='embedded_ranged', hydration_attempts=1 WHERE file_id=?",
            (version, fid),
        )


def _researched(
    db: Database,
    fid: str,
    *,
    bpm: float | None = None,
    genres=("Hardstyle",),
    provider: str = "MusicBrainz",
    family: str = "musicbrainz",
    verification: str = "ISRC supported",
    version: str = "v1",
) -> None:
    db.update_research_result(
        fid,
        "success",
        version,
        candidates=[
            Candidate(
                provider,
                "Track",
                ["Artist"],
                duration=200.0,
                bpm=bpm,
                genre=list(genres),
                verification=verification,
                source_family=family,
                content_version=version,
            )
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )


def _analysis(
    db: Database,
    fid: str,
    *,
    bpm: int,
    raw_bpm: float | None = None,
    confidence: str = "HIGH",
    prominence: float = 0.4,
    spread: float = 0.5,
    version: str = "v1",
    analyzer_version: str = ACOUSTIC_ANALYZER_VERSION,
    status: str = "completed",
) -> None:
    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": version,
            "status": status,
            "bpm": bpm,
            "raw_bpm": raw_bpm if raw_bpm is not None else float(bpm),
            "bpm_confidence": confidence,
            "bpm_prominence": prominence,
            "bpm_window_spread": spread,
            "analyzer_version": analyzer_version,
        }
    )


def _item(report: dict, fid: str) -> dict:
    for item in report["items"]:
        if item["file_id"] == fid:
            return item
    raise AssertionError(f"{fid} is not in the exported audit items")


# ---------------------------------------------------------------------------------------------
# Genre profile
# ---------------------------------------------------------------------------------------------


def test_genre_profile_covers_the_required_hard_dance_taxonomy():
    profile = genre_tempo_profile()
    for genre in (
        "Hardstyle",
        "Euphoric Hardstyle",
        "Rawstyle",
        "Xtra Raw",
        "Hardcore",
        "Happy Hardcore",
        "Uptempo",
        "Frenchcore",
        "Hard Techno",
        "Drum & Bass",
        "House",
        "Pop",
        "Hip-Hop",
        "Acoustic",
    ):
        band = profile[genre]
        assert band["min"] <= band["typical"] <= band["max"]
        assert band["flexible"] is True
    assert profile["Hardstyle"]["min"] == 150
    assert "classic" in profile["Hardstyle"]["notes"]
    assert profile["Uptempo"]["min"] == 180
    assert profile["Drum & Bass"]["typical"] == 174


@pytest.mark.parametrize(
    "genre,subgenre,expected",
    [
        ("Hardstyle", "", "Hardstyle"),
        ("Hardstyle", "Rawstyle", "Rawstyle"),
        ("Hardcore", "Happy Hardcore", "Happy Hardcore"),
        ("Hardcore", "Frenchcore", "Frenchcore"),
        ("Hardcore", "Uptempo", "Uptempo"),
        ("Hardcore", "", "Hardcore"),
        ("DnB", "", "Drum & Bass"),
        ("drum and bass", "", "Drum & Bass"),
        ("Hard Techno", "", "Hard Techno"),
        ("Pop", "", "Pop"),
        ("Hip Hop", "", "Hip-Hop"),
        ("", "", "Unknown"),
    ],
)
def test_genre_expectation_prefers_the_more_specific_family(genre, subgenre, expected):
    assert genre_tempo_expectation(genre, subgenre)["family"] == expected


def test_unknown_genre_is_not_band_judged():
    band = genre_tempo_expectation("", "")
    assert band["family"] == "Unknown"
    assert band["judged"] is False


# ---------------------------------------------------------------------------------------------
# Distribution and clustering
# ---------------------------------------------------------------------------------------------


def test_distribution_detects_the_160_concentration_and_attributes_genres(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    for index in range(30):
        fid = f"hs{index:02d}"
        _track(db, fid, title=f"Hardstyle {index}")
        _researched(db, fid, genres=("Hardstyle",))
        _analysis(db, fid, bpm=160)
    for index in range(10):
        fid = f"house{index:02d}"
        _track(db, fid, title=f"House {index}")
        _researched(db, fid, genres=("House",))
        _analysis(db, fid, bpm=124)

    report = audit_bpm_evidence(db, cfg)
    assert report["tracks"] == 40
    assert report["tracks_with_bpm"] == 40
    cluster = report["cluster_concentration"]
    assert cluster["mode_bpm"] == 160
    assert cluster["mode_count"] == 30
    assert cluster["near_mode_share_percent"] == 75.0
    assert cluster["concentrated"] is True
    assert cluster["genres_at_mode"]["Hardstyle"] == 30
    assert report["verdicts"][VERDICT_OK] >= 39
    assert report["integer_bpm"]["all_written_values_integer"] is True


def test_a_160_bpm_pop_track_is_not_held_only_because_of_its_genre_label(tmp_path):
    """v2.2.4: a broad Pop label no longer invalidates a strong 160 BPM measurement.

    v2.2.3 held this track in review because the Pop band disagreed with the reading (the production
    "Ghostbusters 160 BPM" case). The concentration is still reported as evidence, and the value is
    still never rewritten, but the cause is named as a genre assumption conflict rather than a
    tempo defect.
    """
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    for index in range(20):
        fid = f"hs{index:02d}"
        _track(db, fid, title=f"Hardstyle {index}")
        _researched(db, fid, genres=("Hardstyle",))
        _analysis(db, fid, bpm=160)
    _track(db, "pop", title="Pop 160")
    _researched(db, "pop", genres=("Pop",))
    _analysis(db, "pop", bpm=160)

    report = audit_bpm_evidence(db, cfg)
    item = _item(report, "pop")
    assert VERDICT_CLUSTER in item["verdicts"]
    assert item["action"] == "keep"
    assert item["ambiguity_class"] == "genre_assumption_conflict"
    assert item["genre_used"] is False
    assert item["bpm"] == 160  # preserved: nothing is rewritten by an audit
    assert report["cluster_concentration"]["mode_bpm"] == 160
    assert report["ambiguity_classes"]["genre_assumption_conflict"] == 1


# ---------------------------------------------------------------------------------------------
# Half / double tempo with evidence
# ---------------------------------------------------------------------------------------------


def test_half_tempo_is_detected_only_with_independent_corroboration(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "half", title="Half")
    _researched(db, "half", bpm=160.0, genres=("Hardstyle", "Rawstyle"), family="getsongbpm")
    _analysis(db, "half", bpm=80)

    report = audit_bpm_evidence(db, cfg)
    item = _item(report, "half")
    assert VERDICT_HALF in item["verdicts"]
    assert item["action"] == "correct_double"
    assert item["recommendation"]["suggested_bpm"] == 160

    recommendation = recommend_integer_bpm(
        80,
        evidence={
            "genre": "Hardstyle",
            "subgenre": "Rawstyle",
            "confidence": "HIGH",
            "prominence": 0.4,
            "candidate_values": [{"family": "getsongbpm", "bpm": 160.0}],
        },
    )
    assert recommendation["action"] == "correct_double"
    assert recommendation["bpm"] == 160


def test_a_slow_hardstyle_without_evidence_is_preserved_not_doubled(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "slow", title="Slow Hardstyle")
    _researched(db, "slow", genres=("Hardstyle",))
    _analysis(db, "slow", bpm=80)

    report = audit_bpm_evidence(db, cfg)
    item = _item(report, "slow")
    assert VERDICT_HALF not in item["verdicts"]
    assert item["action"] == "review"
    assert item["bpm"] == 80

    recommendation = recommend_integer_bpm(
        80, evidence={"genre": "Hardstyle", "confidence": "HIGH", "prominence": 0.4}
    )
    assert recommendation["action"] == "review"
    assert recommendation["bpm"] == 80
    assert "not forced" in recommendation["explanation"] or "preserved" in recommendation["explanation"]


def test_double_tempo_in_house_is_detected_with_corroboration(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "fast", title="Fast House")
    _researched(db, "fast", bpm=75.0, genres=("House",), family="getsongbpm")
    _analysis(db, "fast", bpm=150)

    report = audit_bpm_evidence(db, cfg)
    item = _item(report, "fast")
    assert VERDICT_DOUBLE in item["verdicts"]
    assert item["action"] == "correct_half"
    assert item["recommendation"]["suggested_bpm"] == 75

    recommendation = recommend_integer_bpm(
        150,
        evidence={
            "genre": "House",
            "confidence": "HIGH",
            "prominence": 0.4,
            "candidate_values": [{"family": "getsongbpm", "bpm": 75.0}],
        },
    )
    assert recommendation["action"] == "correct_half"
    assert recommendation["bpm"] == 75


# ---------------------------------------------------------------------------------------------
# Never force a genre band
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "genre,subgenre,bpm",
    [
        ("Hardstyle", "", 150),          # modern hardstyle start
        ("Hardstyle", "", 138),          # legitimate classic/slower exception
        ("Hardstyle", "", 175),          # fast hardstyle
        ("Rawstyle", "", 160),
        ("Hardcore", "Happy Hardcore", 175),
        ("Hardcore", "", 180),
        ("Hardcore", "Uptempo", 200),
        ("Hardcore", "Frenchcore", 200),
        ("Hard Techno", "", 150),
        ("Drum & Bass", "", 174),
        ("House", "", 124),
        ("Pop", "", 110),
        ("Hip-Hop", "", 90),
        ("Acoustic", "", 100),
    ],
)
def test_valid_values_are_kept_across_the_library_genres(genre, subgenre, bpm):
    recommendation = recommend_integer_bpm(
        bpm,
        evidence={
            "genre": genre,
            "subgenre": subgenre,
            "confidence": "HIGH",
            "prominence": 0.4,
            "window_spread": 0.5,
        },
    )
    assert recommendation["action"] == "keep"
    assert recommendation["bpm"] == int(bpm)
    assert isinstance(recommendation["bpm"], int)


def test_a_hardstyle_track_outside_the_band_needs_evidence_not_a_range(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "classic", title="Classic")
    _researched(db, "classic", genres=("Hardstyle",))
    _analysis(db, "classic", bpm=138)

    item = _item(audit_bpm_evidence(db, cfg), "classic")
    assert item["action"] == "keep"
    assert item["bpm"] == 138

    far = recommend_integer_bpm(
        100,
        evidence={"genre": "Hardstyle", "confidence": "HIGH", "prominence": 0.4},
    )
    assert far["action"] == "review"
    assert far["bpm"] == 100
    assert VERDICT_GENRE_BIAS  # documented verdict exists for the report


# ---------------------------------------------------------------------------------------------
# Rounding, weak evidence, variable tempo, agreement
# ---------------------------------------------------------------------------------------------


def test_integer_rounding_is_always_applied_to_the_recommendation():
    kept = recommend_integer_bpm(150.6, evidence={"genre": "Hardstyle", "confidence": "HIGH"})
    assert kept["bpm"] == 151
    assert isinstance(kept["bpm"], int)

    corrected = recommend_integer_bpm(
        151,
        evidence={"genre": "Hardstyle", "confidence": "HIGH", "raw_bpm": 155.4},
    )
    assert corrected["bpm"] == 155
    assert corrected["action"] == "review"


def test_a_mismatched_rounding_is_reported_as_a_rounding_error(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "rounding", title="Rounding")
    _researched(db, "rounding", genres=("Hardstyle",))
    _analysis(db, "rounding", bpm=151, raw_bpm=155.4)

    item = _item(audit_bpm_evidence(db, cfg), "rounding")
    assert VERDICT_ROUNDING in item["verdicts"]
    assert item["action"] == "review"
    assert item["bpm"] == 151


def test_weak_rhythmic_evidence_and_variable_tempo_are_reviewed(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "weak", title="Weak")
    _researched(db, "weak", genres=("Hardstyle",))
    _analysis(db, "weak", bpm=160, confidence="LOW", prominence=0.05, spread=8.0)

    item = _item(audit_bpm_evidence(db, cfg), "weak")
    assert VERDICT_WEAK in item["verdicts"]
    assert VERDICT_VARIABLE in item["verdicts"]
    assert item["action"] == "review"

    recommendation = recommend_integer_bpm(
        160,
        evidence={
            "genre": "Hardstyle",
            "confidence": "LOW",
            "prominence": 0.05,
            "window_spread": 8.0,
        },
    )
    assert recommendation["action"] == "review"
    assert recommendation["bpm"] == 160


def test_independent_agreement_is_recorded_as_evidence(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "agree", title="Agree")
    with db._get_connection() as conn, conn:
        pass
    db.update_research_result(
        "agree",
        "success",
        "v1",
        candidates=[
            Candidate("GetSongBPM", "Track", ["Artist"], bpm=150.0, genre=["Hardstyle"],
                      verification="ISRC supported", source_family="getsongbpm", content_version="v1"),
            Candidate("AcousticBrainz", "Track", ["Artist"], bpm=150.5, genre=["Hardstyle"],
                      verification="Duration supported", source_family="acousticbrainz", content_version="v1"),
        ],
        provider_calls={"_meta": {"lookup_complete": True}},
    )
    _analysis(db, "agree", bpm=150)

    item = _item(audit_bpm_evidence(db, cfg), "agree")
    assert VERDICT_MULTI_SOURCE in item["verdicts"]
    assert item["agreement_count"] == 2
    assert item["action"] == "keep"


def test_stale_analyzer_bpm_is_reported_as_stale_evidence(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "stale", title="Stale")
    _researched(db, "stale", genres=("Hardstyle",))
    _analysis(db, "stale", bpm=160, analyzer_version="2.0.6.4")

    item = _item(audit_bpm_evidence(db, cfg), "stale")
    assert "stale_bpm_evidence" in item["verdicts"]
    assert item["analyser_current"] is False
    assert item["action"] == "review"


# ---------------------------------------------------------------------------------------------
# Report contract
# ---------------------------------------------------------------------------------------------


def test_audit_is_read_only_and_exports_a_machine_readable_summary(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1", title="One")
    _researched(db, "f1", genres=("Hardstyle",))
    _analysis(db, "f1", bpm=150)
    before = db.get_acoustic_analysis("f1")

    report = audit_bpm_evidence(db, cfg)
    assert report["read_only"] is True
    assert report["writes"] == 0
    assert db.get_acoustic_analysis("f1") == before

    summary = tempo_audit_summary(report)
    assert "items" not in summary
    assert summary["tracks"] == 1
    assert summary["mode_bpm"] == 150
    assert summary["read_only"] is True
    assert summary["all_written_values_integer"] is True
    assert report["audit_sha256"] == audit_bpm_evidence(db, cfg)["audit_sha256"]


def test_suspicious_verdicts_exclude_healthy_values():
    assert VERDICT_OK not in SUSPICIOUS_VERDICTS
    assert VERDICT_MULTI_SOURCE not in SUSPICIOUS_VERDICTS
    assert VERDICT_HALF in SUSPICIOUS_VERDICTS
