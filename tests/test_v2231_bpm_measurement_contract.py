"""v2.2.3.1 hotfix: the stored BPM measurement contract and recovery resilience.

Production failure: menu option 6 (``metadata-recovery-plan``, scope ``all``) raised
``TypeError: float() argument must be a string or a real number, not 'dict'``.

Root cause: ``cluster_bpm_candidates`` has always stored structured measurements
(``{"family", "raw_bpm", "verification"}``), but ``evidence_recovery._disagreement_values`` coerced
each entry with ``float(entry)``. The disagreement branch is reached exactly when a track has
conflicting BPM candidates and no accepted value, so any library containing one such track crashed
the whole preview.

These tests pin:

* the structured measurement contract and the ``raw_bpm`` accessor;
* conflicting BPM candidates producing a plan (not an exception);
* integer BPM output with half/double-tempo resolution, confidence and provenance preserved;
* malformed measurements being excluded and reported instead of invented or crashing;
* one unclassifiable track being excluded without aborting a whole-library plan;
* the real CLI subcommand and the real interactive menu option 6 running end to end;
* option 36 (key-only recovery) not sharing the affected path.

Every test uses a temporary SQLite database. No network, Drive, Sheet or provider call is made.
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from musicvault import __version__
from musicvault.config import Config
from musicvault.core import evidence_recovery as evidence_recovery_module
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.evidence_recovery import (
    CATEGORY_CLASSIFICATION_ERROR,
    CATEGORY_NO_USABLE_EVIDENCE,
    CATEGORY_PROVIDER_DISAGREEMENT,
    _disagreement_values,
    build_recovery_plan,
    classify_evidence_reuse,
    compute_recovery_plan_sha256,
)
from musicvault.core.rules import (
    bpm_measurement_value,
    build_track_proposal,
    cluster_bpm_candidates,
    field_decision,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

FAMILY_A = "sonovault"
FAMILY_B = "discogs"


# ---------------------------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------------------------


def _cfg(root: Path | None = None) -> Config:
    cfg = Config(root) if root is not None else Config()
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    cfg.set("SHEET_ID", "sheet_1")
    return cfg


def _db(cfg: Config) -> Database:
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return db


def _track(db: Database, fid: str, *, name: str = "Artist - Track.flac") -> Track:
    track = Track(
        fid,
        name,
        is_live_source=True,
        metadata=TrackMetadata(
            version="v1",
            artist="Artist",
            title="Track",
            duration=180.0,
            identity_origin="embedded",
            identity_confidence="HIGH",
        ),
        research_status="success",
        research_version="v1",
        research_attempts=1,
    )
    db.save_track(track)
    return track


def _candidate(
    *,
    provider: str,
    family: str,
    bpm: float = 150.0,
    key: str = "11A",
    genre: str = "Hardstyle",
) -> Candidate:
    return Candidate(
        provider=provider,
        title="Track",
        artists=["Artist"],
        duration=180.0,
        bpm=bpm,
        key=key,
        genre=[genre],
        verification="Duration supported",
        source_family=family,
        content_version="v1",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
    )


def _conflict_candidates() -> list:
    """Two independent families naming different integer tempos: no accepted, no corroboration."""
    return [
        _candidate(provider="SonoVault", family=FAMILY_A, bpm=150.0),
        _candidate(provider="Discogs", family=FAMILY_B, bpm=180.0),
    ]


def _seeded_library(cfg: Config) -> Database:
    """A whole library: a BPM conflict, clean accepted evidence and a track with no evidence."""
    db = _db(cfg)
    _track(db, "conflict")
    db.save_candidates("conflict", _conflict_candidates())
    _track(db, "clean")
    db.save_candidates(
        "clean",
        [
            _candidate(provider="SonoVault", family=FAMILY_A),
            _candidate(provider="Discogs", family=FAMILY_B),
        ],
    )
    _track(db, "empty")
    return db


def _query_meta() -> dict:
    return {
        "artist": "Artist",
        "title": "Track",
        "identity_origin": "embedded",
        "identity_confidence": "HIGH",
    }


# ---------------------------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------------------------


def test_raw_measurements_carry_structured_entries_and_are_read_through_raw_bpm():
    candidates = [
        _candidate(provider="SonoVault", family=FAMILY_A, bpm=151.9),
        _candidate(provider="Discogs", family=FAMILY_B, bpm=152.0),
    ]
    info = cluster_bpm_candidates(candidates, parent_genre="Hardstyle")

    assert info["status"] == "resolved"
    assert info["raw_measurements"] == [
        {"family": FAMILY_A, "raw_bpm": 151.9, "verification": "Duration supported"},
        {"family": FAMILY_B, "raw_bpm": 152.0, "verification": "Duration supported"},
    ]
    # Integer display output and raw float provenance are both preserved.
    assert info["display_int"] == 152 and isinstance(info["display_int"], int)
    assert [m["raw_bpm"] for m in info["raw_measurements"]] == [151.9, 152.0]

    values, corroborated, excluded = _disagreement_values(
        "bpm", candidates, {"genre": "Hardstyle", "_query_meta": _query_meta()}
    )
    assert values == ["152"]
    assert corroborated == "152"
    assert excluded == []


@pytest.mark.parametrize(
    "measurement,expected",
    [
        ({"family": "sonovault", "raw_bpm": 151.9}, 151.9),
        ({"family": "sonovault", "raw_bpm": "151.9"}, 151.9),
        (150, 150.0),
        ("150.0", 150.0),
        (150.4, 150.4),
        ({"family": "sonovault"}, None),
        ({"family": "sonovault", "raw_bpm": "n/a"}, None),
        ({"family": "sonovault", "raw_bpm": None}, None),
        ({"family": "sonovault", "raw_bpm": float("nan")}, None),
        ({"family": "sonovault", "raw_bpm": float("inf")}, None),
        (None, None),
        ([], None),
        (True, None),
    ],
)
def test_bpm_measurement_value_never_invents_or_coerces_a_value(measurement, expected):
    assert bpm_measurement_value(measurement) == expected


def test_half_double_tempo_resolution_keeps_integer_bpm_confidence_and_provenance(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    track = _track(db, "f1")
    candidates = [
        _candidate(provider="SonoVault", family=FAMILY_A, bpm=75.0),
        _candidate(provider="Discogs", family=FAMILY_B, bpm=150.0),
    ]
    db.save_candidates("f1", candidates)

    info = cluster_bpm_candidates(candidates, parent_genre="Hardstyle")
    assert info["status"] == "resolved"
    assert info["octave_adjusted"] is True
    assert info["display_int"] == 150
    assert {m["raw_bpm"] for m in info["raw_measurements"]} == {75.0, 150.0}

    proposal = build_track_proposal(track.metadata, candidates)
    assert proposal["bpm"] == 150 and isinstance(proposal["bpm"], int)
    assert proposal["bpm_display"] == "150"
    assert proposal["bpm_octave_adjusted"] is True
    assert proposal["bpm_confidence"] == "corroborated 2x full-time tempo from half-time candidate"
    assert field_decision(candidates, "bpm", proposal)[0] == "MEDIUM"
    assert [m["raw_bpm"] for m in proposal["bpm_raw_measurements"]] == [75.0, 150.0]

    plan = build_recovery_plan(db, cfg, scope="all", fields=["bpm"])
    item = plan["items"][0]
    assert item["file_id"] == "f1"
    assert item["fields"]["bpm"]["after"] == "150"
    assert item["fields"]["bpm"]["confidence"] == "MEDIUM"
    assert FAMILY_B in item["fields"]["bpm"]["provenance"]


# ---------------------------------------------------------------------------------------------
# The production crash
# ---------------------------------------------------------------------------------------------


def test_conflicting_bpm_candidates_produce_a_plan_instead_of_crashing(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _conflict_candidates())

    report = classify_evidence_reuse(db, cfg, scope="all", fields=["bpm"])
    entry = next(e for e in report["entries"] if e["field"] == "bpm")
    assert entry["category"] == CATEGORY_PROVIDER_DISAGREEMENT
    assert entry["reusable"] is False
    assert entry["cached_value"] == ""
    assert entry["excluded_measurements"] == 0
    assert "unresolved_provider_disagreement" in entry["blocks"]
    assert report["counts"]["excluded_bpm_measurements"] == 0

    plan = build_recovery_plan(db, cfg, scope="all", fields=["bpm"])
    assert plan["items"] == []
    assert plan["counts"]["holds"] == 1
    assert plan["counts"]["excluded_tracks"] == 0
    assert plan["plan_sha256"] == compute_recovery_plan_sha256(plan)


def test_malformed_measurements_are_excluded_reported_and_never_invented(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "f1")
    db.save_candidates("f1", _conflict_candidates())

    malformed_payload = {
        "status": "conflict",
        "display_int": None,
        "families": {FAMILY_A},
        "direct_families": set(),
        "octave_adjusted": False,
        "raw_measurements": [
            {"family": FAMILY_A, "raw_bpm": 150.0, "verification": "Duration supported"},
            {"family": FAMILY_B},
            {"family": FAMILY_B, "raw_bpm": "not-a-number"},
            {"family": FAMILY_B, "raw_bpm": None},
            None,
            {"family": FAMILY_B, "raw_bpm": float("inf")},
        ],
    }
    monkeypatch.setattr(
        evidence_recovery_module, "cluster_bpm_candidates", lambda *a, **k: dict(malformed_payload)
    )

    report = classify_evidence_reuse(db, cfg, scope="all", fields=["bpm"])
    entry = next(e for e in report["entries"] if e["field"] == "bpm")
    assert entry["cached_value"] == "" and entry["reusable"] is False
    assert entry["excluded_measurements"] == 5
    assert "malformed_bpm_measurement" in entry["blocks"]
    assert report["counts"]["excluded_bpm_measurements"] == 5
    assert len(report["excluded_measurements"]) == 5
    first = report["excluded_measurements"][0]
    assert first["reason"] == "malformed_bpm_measurement"
    assert first["file_id"] == "f1" and first["field"] == "bpm"
    assert {"index", "value_type", "representation"} <= set(first)

    plan = build_recovery_plan(db, cfg, scope="all", fields=["bpm"])
    assert plan["items"] == []
    assert plan["counts"]["excluded_bpm_measurements"] == 5
    assert len(plan["excluded_measurements"]) == 5
    assert plan["counts"]["holds"] == 1
    assert plan["plan_sha256"] == compute_recovery_plan_sha256(plan)


def test_one_unclassifiable_track_is_excluded_and_the_plan_still_completes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "bad")
    db.save_candidates("bad", _conflict_candidates())
    _track(db, "good")
    db.save_candidates(
        "good",
        [
            _candidate(provider="SonoVault", family=FAMILY_A),
            _candidate(provider="Discogs", family=FAMILY_B),
        ],
    )

    original = evidence_recovery_module._stale_acoustic_fields

    def _raising(db_arg, track, candidates):
        if str(track.file_id) == "bad":
            raise RuntimeError("corrupt stored candidate payload")
        return original(db_arg, track, candidates)

    monkeypatch.setattr(evidence_recovery_module, "_stale_acoustic_fields", _raising)

    plan = build_recovery_plan(db, cfg, scope="all")
    assert [item["file_id"] for item in plan["items"]] == ["good"]
    assert plan["counts"]["tracks_evaluated"] == 2
    assert plan["counts"]["excluded_tracks"] == 1
    assert len(plan["errors"]) == 1
    assert plan["errors"][0]["file_id"] == "bad"
    assert "RuntimeError" in plan["errors"][0]["error"]
    assert any(
        hold["file_id"] == "bad" and hold["category"] == CATEGORY_CLASSIFICATION_ERROR
        for hold in plan["holds"]
    )
    assert plan["plan_sha256"] == compute_recovery_plan_sha256(plan)


def test_whole_library_recovery_preview_reports_everything_and_writes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    db = _seeded_library(cfg)
    with db._get_connection() as conn:
        before_decisions = conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0]
        before_candidates = conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]

    report = classify_evidence_reuse(db, cfg, scope="all")
    plan = build_recovery_plan(db, cfg, scope="all")

    assert report["tracks_evaluated"] == 3
    assert report["read_only"] is True
    assert report["network_requests"] == 0 and report["db_mutations"] == 0
    # The conflicting track is a hold, the clean track is recoverable, the empty track is reported.
    assert any(
        e["file_id"] == "conflict" and e["category"] == CATEGORY_PROVIDER_DISAGREEMENT
        for e in report["entries"]
    )
    assert any(
        e["file_id"] == "empty" and e["category"] == CATEGORY_NO_USABLE_EVIDENCE
        for e in report["entries"]
    )
    assert plan["counts"]["tracks_with_recovery"] >= 1
    assert plan["counts"]["holds"] >= 1
    assert plan["counts"]["excluded_bpm_measurements"] == 0
    assert plan["counts"]["excluded_tracks"] == 0
    assert plan["plan_sha256"] == compute_recovery_plan_sha256(plan)
    assert plan["safety"] == {
        "provider_requests": 0,
        "sheet_writes": 0,
        "drive_writes": 0,
        "cache_deleted": False,
        "research_status_reset": False,
        "protected_values_rewritten": False,
        "values_invented": False,
        "requires": "an explicit approval of plan_sha256 and an apply run",
    }

    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == before_decisions
        assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == before_candidates


# ---------------------------------------------------------------------------------------------
# CLI and interactive menu execution
# ---------------------------------------------------------------------------------------------


def test_cli_metadata_recovery_plan_runs_end_to_end(capsys):
    from musicvault.__main__ import main

    cfg = _cfg()
    _seeded_library(cfg)
    export = cfg.config_dir / "cli_recovery_plan.json"

    assert main(["metadata-recovery-plan", "--scope", "all", "--export-json", str(export)]) == 0
    out = capsys.readouterr().out
    assert "CACHED EVIDENCE RECOVERY PLAN (READ-ONLY)" in out
    assert "Plan digest:" in out
    assert export.is_file()

    saved = json.loads(export.read_text(encoding="utf-8"))
    assert saved["mode"] == "metadata_evidence_recovery_plan"
    assert saved["scope"] == "all"
    assert saved["counts"]["tracks_evaluated"] == 3


def test_interactive_menu_option_6_runs_end_to_end(tmp_path, monkeypatch, capsys):
    from musicvault.cli import menu as menu_module

    cfg = _cfg(tmp_path)
    db = _seeded_library(cfg)
    export = tmp_path / "menu_recovery_plan.json"

    answers = iter(["all", str(export)])
    monkeypatch.setattr(menu_module, "_ask", lambda prompt="", default="": next(answers, default))
    monkeypatch.setattr(menu_module, "_pause", lambda: None)
    inputs = iter(["6", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs, "0"))

    menu_module.main_menu(cfg, db)
    out = capsys.readouterr().out

    assert "CACHED EVIDENCE RECOVERY PLAN (READ-ONLY)" in out
    assert "Tracks evaluated:           3" in out
    # ``_safe`` would report any exception here; the preview must complete cleanly.
    assert "Metadata recovery plan failed" not in out
    assert export.is_file()


def test_key_only_recovery_option_36_does_not_share_the_bpm_recovery_path(tmp_path):
    from musicvault.core import key_recovery_audit
    from musicvault.core.key_recovery_audit import plan_key_only_recovery

    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "conflict")
    db.save_candidates("conflict", _conflict_candidates())
    _track(db, "missing_key")
    db.save_candidates(
        "missing_key",
        [_candidate(provider="SonoVault", family=FAMILY_A, bpm=150.0, key="")],
    )

    # The key-only path builds its own plan and never reads BPM measurements, so conflicting BPM
    # candidates cannot reach (or crash) it; BPM values are explicitly untouched.
    plan = plan_key_only_recovery(db, cfg, scope="all")
    assert plan["summary"]["bpm_values_touched"] == 0
    assert plan["mode"]
    source = inspect.getsource(key_recovery_audit)
    assert "_disagreement_values" not in source
    assert "evidence_recovery" not in source
    assert "raw_measurements" not in source
