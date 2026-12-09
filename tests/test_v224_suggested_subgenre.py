"""v2.2.4 Suggested Subgenre workflow regressions (offline, fixture-only).

The production audit reported 827 HDRR candidates -- 675 artist-derived hints and 152
recording-specific candidates -- with 136 self-corroboration flags and 99 conflicts. These tests
reproduce each *shape* so the workflow can never merge them again:

* an artist-derived hint is capped at MEDIUM and never called recording-level evidence;
* an exact track-level HDRR page can reach HIGH;
* HDRR agreeing with HDRR is self-corroboration, not independent confirmation;
* an explicit user classification wins and is reported as ``manual_user``;
* a hybrid recording (two hard-dance families) and a genuine disagreement are left unresolved
  instead of receiving an arbitrary pick;
* a broad Dance/Club/Pop label is kept as context and never replaces a specialist classification;
* a policy restriction blocks advice with an explicit reason;
* parent-genre permission and subgenre permission stay independent, and the workflow proposes zero
  parent-genre writes.

No provider is contacted and no Sheet, Drive or database write is made.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from musicvault.core.genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from musicvault.core.suggested_subgenre import (
    EVIDENCE_ARTIST,
    EVIDENCE_RECORDING,
    EVIDENCE_SELF,
    EVIDENCE_USER,
    build_suggested_subgenre_workflow,
    suggested_subgenre_lines,
    summarise_suggested_subgenre,
)
from musicvault.models import Candidate, Track, TrackMetadata

from tests.test_v212_acoustic_executor import _cfg, _db, _member


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------


def _track(
    db: Any,
    file_id: str,
    artist: str,
    title: str,
    *,
    duration: float = 180.0,
    version: str = "v1",
) -> None:
    db.save_track(
        Track(
            file_id,
            f"{artist} - {title}.wav",
            size=100,
            is_live_source=True,
            metadata=TrackMetadata(
                version=version,
                artist=artist,
                title=title,
                duration=duration,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _member(db, file_id)


def _hdrr_artist(title: str, artists, label: str, *, match: str = "exact") -> Candidate:
    return Candidate(
        provider="HDRR",
        title=title,
        artists=list(artists),
        genre=[label],
        raw_source_genre=[label],
        verification="Text only",
        match_confidence=match,
        source_family="hdrr",
        genre_evidence_kind="artist_derived",
        url="https://www.hdrr.info/tracks/example",
        source_metadata={"genre_provenance_status": "artist_level_genre_only"},
    )


def _hdrr_recording(title: str, artists, label: str) -> Candidate:
    candidate = _hdrr_artist(title, artists, label)
    candidate.verification = "ISRC supported"
    candidate.genre_evidence_kind = "recording_specific"
    candidate.source_metadata = {"genre_provenance_status": "track_level_catalogue_genre"}
    return candidate


def _catalogue(title: str, artists, duration: float, genres) -> Candidate:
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


def _decide(db: Any, file_id: str, field: str, value: str, *, state: str = "USER_LOCKED") -> None:
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, 'USER', ?, 'test', '2026-12-09T00:00:00Z') "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET value=excluded.value, "
            "level=excluded.level, state=excluded.state, reason=excluded.reason",
            (file_id, field, value, state),
        )


def _report(db: Any, cfg: Any, **kwargs) -> Dict[str, Any]:
    return build_suggested_subgenre_workflow(db, cfg, **kwargs)


def _row(report: Dict[str, Any], file_id: str) -> Dict[str, Any]:
    for row in report["tracks"]:
        if row["file_id"] == file_id:
            return row
    raise AssertionError(f"{file_id} missing from the workflow report")


@pytest.fixture
def library(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)

    # 1. Artist-derived HDRR hint only.
    _track(db, "fid-artist", "Da Tweekaz", "Escape")
    db.save_candidates("fid-artist", [_hdrr_artist("Escape", ["Da Tweekaz"], "Euphoric Hardstyle")])

    # 2. Recording-specific HDRR page, with a permitted catalogue parent.
    _track(db, "fid-recording", "Sub Zero Project", "The Project")
    db.save_candidates(
        "fid-recording",
        [
            _catalogue("The Project", ["Sub Zero Project"], 180.0, ["Hardstyle"]),
            _hdrr_recording("The Project", ["Sub Zero Project"], "Rawstyle"),
        ],
    )

    # 3. HDRR agrees with itself only.
    _track(db, "fid-self", "Sefa", "One Tribe")
    db.save_candidates(
        "fid-self",
        [
            _hdrr_artist("One Tribe", ["Sefa"], "Uptempo"),
            _hdrr_artist("One Tribe", ["Sefa"], "Uptempo"),
        ],
    )

    # 4. Explicit user classification outranks an artist hint.
    _track(db, "fid-user", "Rebelion", "Rise")
    db.save_candidates("fid-user", [_hdrr_artist("Rise", ["Rebelion"], "Rawstyle")])
    _decide(db, "fid-user", "subgenre", "Xtra Raw")

    # 5. Hybrid: two different hard-dance families.
    _track(db, "fid-hybrid", "Angerfist", "Crossover")
    db.save_candidates(
        "fid-hybrid",
        [
            _hdrr_artist("Crossover", ["Angerfist"], "Rawstyle"),
            _hdrr_artist("Crossover", ["Angerfist"], "Uptempo"),
        ],
    )

    # 6. Recording evidence disagrees with an artist hint.
    _track(db, "fid-conflict", "Darren Styles", "Home")
    db.save_candidates(
        "fid-conflict",
        [
            _catalogue("Home", ["Darren Styles"], 180.0, ["Hardstyle", "Euphoric"]),
            _hdrr_artist("Home", ["Darren Styles"], "Rawstyle"),
        ],
    )

    # 7. Broad catalogue label beside a specialist HDRR label.
    _track(db, "fid-broad", "Krowdexx", "Loud")
    db.save_candidates(
        "fid-broad",
        [
            _catalogue("Loud", ["Krowdexx"], 180.0, ["Dance"]),
            _hdrr_artist("Loud", ["Krowdexx"], "Rawstyle"),
        ],
    )

    # 8. No HDRR evidence at all: still listed and counted.
    _track(db, "fid-empty", "Unknown", "Nothing")

    return cfg, db


# ---------------------------------------------------------------------------------------------
# Taxonomy
# ---------------------------------------------------------------------------------------------


def test_specialist_taxonomy_is_resolved_with_the_existing_taxonomy():
    assert canonical_subgenre("Euphoric Hardstyle") == "Euphoric"
    assert canonical_subgenre("Rawstyle") == "Rawstyle"
    assert canonical_subgenre("Uptempo") == "Uptempo"
    assert canonical_subgenre("Frenchcore") == "Frenchcore"
    assert canonical_genre("Euphoric Hardstyle") == "Hardstyle"
    assert canonical_genre("Rawstyle") == "Hardstyle"
    assert canonical_genre("Uptempo") == "Hardcore"
    assert canonical_genre("Frenchcore") == "Hardcore"
    # Happy Hardcore is a parent in this taxonomy, not a configured subgenre. It must never be
    # silently relabelled as Hardcore or forced into a sibling subgenre.
    assert canonical_genre("Happy Hardcore") == "Happy Hardcore"
    assert canonical_subgenre("Happy Hardcore") == ""
    assert SUBGENRE_PARENT["Uptempo"] == "Hardcore"


def test_parent_hint_only_recording_gets_no_arbitrary_subgenre(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "fid-happy", "Darren Styles", "Home")
    db.save_candidates("fid-happy", [_hdrr_artist("Home", ["Darren Styles"], "Happy Hardcore")])
    row = _row(_report(db, cfg), "fid-happy")
    assert row["parent_hints"] == ["Happy Hardcore"]
    assert row["suggested_subgenre"] == ""
    assert row["review_required"] is False


# ---------------------------------------------------------------------------------------------
# Evidence classes
# ---------------------------------------------------------------------------------------------


def test_artist_derived_hint_is_medium_and_never_recording_evidence(library):
    cfg, db = library
    row = _row(_report(db, cfg), "fid-artist")
    assert row["suggested_subgenre"] == "Euphoric"
    assert row["suggestion_evidence_kind"] == EVIDENCE_ARTIST
    assert row["suggestion_confidence"] == "MEDIUM"
    assert "artist-derived" in " ".join(row["notes"]).lower()
    suggestion = next(s for s in row["suggestions"] if s["subgenre"] == "Euphoric")
    assert suggestion["recording_verified"] is False


def test_recording_specific_hdrr_page_can_reach_high(library):
    cfg, db = library
    row = _row(_report(db, cfg), "fid-recording")
    assert row["suggested_subgenre"] == "Rawstyle"
    assert row["suggestion_evidence_kind"] == EVIDENCE_RECORDING
    assert row["suggestion_confidence"] == "HIGH"
    suggestion = next(s for s in row["suggestions"] if s["subgenre"] == "Rawstyle")
    assert suggestion["recording_verified"] is True
    assert suggestion["provider_family"] == "hdrr"
    assert "hdrr" in suggestion["supporting_families"]


def test_self_corroboration_is_not_independent_confirmation(library):
    cfg, db = library
    report = _report(db, cfg)
    row = _row(report, "fid-self")
    assert row["suggestion_evidence_kind"] == EVIDENCE_SELF
    assert row["suggestion_confidence"] == "MEDIUM"
    suggestion = next(s for s in row["suggestions"] if s["subgenre"] == "Uptempo")
    assert suggestion["supporting_families"] == ["hdrr"]
    assert suggestion["self_corroborated"] is True
    assert report["summary"]["self_corroboration_candidates"] >= 2


def test_manual_user_classification_has_precedence(library):
    cfg, db = library
    row = _row(_report(db, cfg), "fid-user")
    assert row["user_subgenre"] == "Xtra Raw"
    assert row["suggested_subgenre"] == "Xtra Raw"
    assert row["suggestion_evidence_kind"] == EVIDENCE_USER
    assert row["suggestion_confidence"] == "HIGH"
    assert row["review_required"] is False
    # The machine hint stays visible for context but is not the chosen classification.
    assert any(s["subgenre"] == "Rawstyle" for s in row["suggestions"])


# ---------------------------------------------------------------------------------------------
# Hybrid and conflict handling
# ---------------------------------------------------------------------------------------------


def test_hybrid_recording_is_reported_without_forcing_one_classification(library):
    cfg, db = library
    row = _row(_report(db, cfg), "fid-hybrid")
    assert row["hybrid"] is True
    assert set(row["hybrid_parents"]) == {"Hardstyle", "Hardcore"}
    assert row["suggested_subgenre"] == ""
    assert row["review_required"] is True
    assert "hybrid" in " ".join(row["notes"]).lower()


def test_recording_evidence_wins_but_conflict_is_reported(library):
    cfg, db = library
    row = _row(_report(db, cfg), "fid-conflict")
    assert row["suggested_subgenre"] == "Euphoric"
    assert row["suggestion_evidence_kind"] == EVIDENCE_RECORDING
    # A genuine disagreement is review-worthy, so even a recording claim is reported conservatively.
    assert row["suggestion_confidence"] == "MEDIUM"
    assert row["review_required"] is True
    assert row["conflict"]
    assert {item["subgenre"] for item in row["conflict"]} == {"Euphoric", "Rawstyle"}


# ---------------------------------------------------------------------------------------------
# Broad labels
# ---------------------------------------------------------------------------------------------


def test_broad_dance_label_never_replaces_a_specialist_classification(library):
    cfg, db = library
    row = _row(_report(db, cfg), "fid-broad")
    assert row["suggested_subgenre"] == "Rawstyle"
    assert row["suggestion_evidence_kind"] == EVIDENCE_ARTIST
    assert "Dance" in row["broad_labels"]
    assert "Dance" not in {s["subgenre"] for s in row["suggestions"]}
    assert "broad catalogue label" in " ".join(row["notes"])


# ---------------------------------------------------------------------------------------------
# Permissions and restrictions
# ---------------------------------------------------------------------------------------------


def test_parent_genre_permission_is_independent_of_subgenre_suggestions(library):
    cfg, db = library
    report = _report(db, cfg)
    # HDRR may suggest a subgenre but may not write a parent genre.
    assert report["provider"]["subgenre_field_permitted"] is True
    assert report["provider"]["parent_genre_field_permitted"] is False
    assert report["permissions"]["parent_genre"]["hdrr_permitted"] is False

    artist_row = _row(report, "fid-artist")
    assert artist_row["suggested_subgenre"] == "Euphoric"
    assert artist_row["parent_genre_permitted"] is False  # artist hint casts no parent vote

    recording_row = _row(report, "fid-recording")
    assert recording_row["suggested_subgenre"] == "Rawstyle"
    assert recording_row["parent_genre_permitted"] is True  # SonoVault may write genre

    # A subgenre suggestion never grants a parent write.
    assert report["summary"]["parent_genre_writes_proposed"] == 0
    assert report["summary"]["subgenre_writes_proposed"] == 0
    assert report["writes"] == 0


def test_disabled_provider_blocks_advice_with_an_explicit_reason(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "hdrr")
    db = _db(cfg)
    _track(db, "fid-disabled", "Da Tweekaz", "Escape")
    db.save_candidates("fid-disabled", [_hdrr_artist("Escape", ["Da Tweekaz"], "Euphoric")])
    report = _report(db, cfg)
    row = _row(report, "fid-disabled")
    assert row["suggestions"] == []
    assert row["suggested_subgenre"] == ""
    assert row["blocked_reason"] == "provider_disabled_or_not_configured"
    assert row["persistable"] is False
    assert report["summary"]["blocked_tracks"] == 1


# ---------------------------------------------------------------------------------------------
# Report shape
# ---------------------------------------------------------------------------------------------


def test_report_is_read_only_counts_every_track_and_uses_exact_ids(library):
    cfg, db = library
    report = _report(db, cfg)
    assert report["read_only"] is True
    assert report["writes"] == 0
    assert report["database_writes"] == 0
    assert report["network_calls"] == 0
    assert report["summary"]["tracks_evaluated"] == len(report["tracks"]) == 8
    ids = {row["file_id"] for row in report["tracks"]}
    assert "fid-empty" in ids  # no evidence is still counted, not silently dropped
    assert _row(report, "fid-empty")["suggested_subgenre"] == ""
    assert report["dropdown"]["editable"] is True
    assert "Rawstyle" in report["dropdown"]["allowed_values"]


def test_selection_allows_exact_file_ids_only(library):
    cfg, db = library
    report = _report(db, cfg, file_ids=["fid-recording", "does-not-exist"])
    assert [row["file_id"] for row in report["tracks"]] == ["fid-recording"]
    assert report["selection"]["mode"] == "exact_file_ids"


def test_summary_and_lines_are_operator_readable(library):
    cfg, db = library
    report = _report(db, cfg)
    summary = summarise_suggested_subgenre(report)
    assert summary["writes"] == 0
    assert summary["summary"]["recording_specific"] >= 1
    assert summary["summary"]["manual_user"] == 1
    assert summary["summary"]["artist_derived"] >= 1
    lines = suggested_subgenre_lines(report, limit=3)
    assert lines[0].startswith("Suggested Subgenre:")
    assert "read-only" in lines[0]
