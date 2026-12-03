"""v2.1.1 targeted completion tests (fixtures only; zero live provider or Drive calls).

Covers the completion-check gaps that were not exercised by the v2.1.0 suite:

* HDRR uses an available ISRC as recording evidence and rejects a conflicting edition;
* the configured taxonomy keeps compatible parent/child labels compatible;
* ``validate --file-id`` is a strict allowlist that never expands to another track;
* ``diagnose`` exports per-candidate/edition evidence and rejection reasons;
* ``move-plan`` reports parent-only proposals separately from executable items;
* the existing offline replay recovery can recover a terminal partial track from cache.
"""
import json

from musicvault.cli.commands import run_diagnose, run_validate
from musicvault.config import Config
from musicvault.core import validation as V
from musicvault.core.drive_moves import build_move_plan
from musicvault.core.genre import canonical_genre, decide_genre, validate_effective_pair
from musicvault.core.replay import execute_offline_research_replay
from musicvault.db import Database
from musicvault.models import Candidate
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus
from musicvault.providers.hdrr import HDRRProvider, map_hdrr_genre
from tests.test_v207_drive_moves import VAULT_HS, FakeDrive, _setup as _move_setup
from tests.test_v210_targeted_recovery import _analysis, _by_id, _cand, _cfg, _db, _researched, _track


# ---------------------------------------------------------------------------------------------
# HDRR recording evidence
# ---------------------------------------------------------------------------------------------

def _hdrr_provider():
    return HDRRProvider(
        contact="test@example.com",
        provider_terms_cleared=True,
        offline_only=True,
        fetch_track_details_for_isrc=False,
    )


def _hdrr_item(**overrides):
    item = {
        "title": "Wolves",
        "artists": ["Da Tweekaz"],
        "track_slug": "wolves",
        "raw_genre_slug": "hardstyle",
        "raw_genre_label": "Hardstyle",
        "release_year": 2020,
    }
    item.update(overrides)
    return item


def _hdrr_artist_row(item):
    return {"artist_slug": "da-tweekaz", "genres_json": "[]", "_inline_items": [item]}


def test_hdrr_equal_isrc_is_exact_recording_evidence():
    provider = _hdrr_provider()
    item = _hdrr_item(isrc="NLB912345678")
    provider._resolve_and_cache_artist = lambda name: (
        _hdrr_artist_row(item),
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.OK, from_cache=True),
    )
    cands, out = provider.search_detailed("Da Tweekaz", "Wolves", isrc="NLB912345678")
    assert out.lookup_result == "track_exact_hit"
    assert out.lookup_provenance == "cache"
    assert cands and cands[0].source_metadata["isrc_match"] is True
    assert out.lookup_detail["query_isrc_present"] is True
    assert out.lookup_detail["duration_evidence"] == "provider_not_published"

    # A shared recording ISRC remains exact even when the title carries an extra edition word.
    edition_item = _hdrr_item(title="Wolves (Sefa Remix)", isrc="NLB912345678")
    provider._resolve_and_cache_artist = lambda name: (
        _hdrr_artist_row(edition_item),
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.OK, from_cache=True),
    )
    edition_cands, edition_out = provider.search_detailed("Da Tweekaz", "Wolves", isrc="NLB912345678")
    assert len(edition_cands) == 1
    assert edition_out.lookup_result == "track_exact_hit"
    assert edition_cands[0].source_metadata["isrc_match"] is True


def test_hdrr_conflicting_isrc_rejects_wrong_edition_without_a_candidate():
    provider = _hdrr_provider()
    item = _hdrr_item(isrc="NLB900000001")
    provider._resolve_and_cache_artist = lambda name: (
        _hdrr_artist_row(item),
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.OK, from_cache=True),
    )
    cands, out = provider.search_detailed("Da Tweekaz", "Wolves", isrc="NLB900000002")
    assert cands == []
    assert out.lookup_result == "track_rejected_edition"
    assert out.lookup_detail["rejected"]["isrc_mismatch"] == 1
    assert out.lookup_detail["rejected_total"] == 1


def test_hdrr_rejects_incompatible_edition_and_reports_reason():
    provider = _hdrr_provider()
    item = _hdrr_item(title="Wolves (Sefa Remix)")
    provider._resolve_and_cache_artist = lambda name: (
        _hdrr_artist_row(item),
        ProviderCallOutcome(provider="HDRR", status=ProviderStatus.OK, from_cache=True),
    )
    cands, out = provider.search_detailed("Da Tweekaz", "Wolves")
    assert cands == []
    assert out.lookup_result == "track_rejected_edition"
    assert out.lookup_detail["rejected"].get("edition_mismatch") == 1


# ---------------------------------------------------------------------------------------------
# Taxonomy compatibility
# ---------------------------------------------------------------------------------------------

def test_compatible_parent_child_labels_do_not_conflict():
    assert validate_effective_pair("House", "Progressive House") == (True, "")
    assert validate_effective_pair("Happy Hardcore", "UK Hardcore") == (True, "")
    assert validate_effective_pair("Hardstyle", "Euphoric") == (True, "")
    assert validate_effective_pair("Hardstyle", "Rawstyle") == (True, "")
    assert canonical_genre("Dance / Club") == ""
    # Genuinely incompatible parents still fail closed.
    assert validate_effective_pair("Hardcore", "UK Hardcore")[0] is False
    assert validate_effective_pair("Hardstyle", "Frenchcore")[0] is False


def test_hdrr_does_not_invent_a_subgenre_for_classic_or_early_hardstyle():
    assert map_hdrr_genre("classichardstyle", "Classic Hardstyle") == ("Hardstyle", "")
    assert map_hdrr_genre("earlyhardstyle", "Early Hardstyle") == ("Hardstyle", "")
    assert map_hdrr_genre("reversebass", "Reverse Bass") == ("Hardstyle", "Reverse Bass")
    assert map_hdrr_genre("ukhardcore", "UK Hardcore") == ("Happy Hardcore", "UK Hardcore")
    assert map_hdrr_genre("hardcore", "Hardcore") == ("Hardcore", "")


def test_umbrella_dance_club_upgrades_only_on_unanimous_recording_evidence():
    assert decide_genre("Dance / Club", ["Hardstyle"]) == ("Hardstyle", "UMBRELLA_DANCE_CLUB_TO_HARDSTYLE")
    assert decide_genre("Dance / Club", ["Hardstyle", "House"]) == ("", "CONFLICT")
    assert decide_genre("Dance / Club", ["Techno"]) == ("", "UMBRELLA_DANCE_CLUB_HOLD")


# ---------------------------------------------------------------------------------------------
# Exact-ID validation allowlist
# ---------------------------------------------------------------------------------------------

def test_validate_exact_ids_never_expands_to_other_tracks(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "chosen")
    _track(db, "other")
    _researched(db, "chosen", candidates=[_cand(bpm=160, key=None)])
    _researched(db, "other", candidates=[_cand(bpm=160, key=None)])

    calls = []

    def acoustic(tracks):
        calls.append([t.file_id for t in tracks])
        _analysis(db, tracks[0].file_id)
        return {"attempted": len(tracks)}

    result = V.run_validation(
        cfg,
        db,
        scope="library",
        limit=10,
        file_ids=["chosen"],
        drive=object(),
        stage_runners={
            "hydration": lambda tracks: {"attempted": 0},
            "research": lambda tracks: {"attempted": 0},
            "acoustic": acoustic,
        },
    )
    assert result["selection"]["mode"] == "exact_file_ids"
    assert result["selection"]["unknown_file_ids"] == []
    assert result["selection"]["expanded_beyond_allowlist"] is False
    assert result["batch"]["file_ids"] == ["chosen"]
    assert calls == [["chosen"]]
    assert "other" not in {r["file_id"] for r in result["records"]}
    assert result["aggregate"]["totals"]["attempted"] == 1
    assert result["aggregate"]["stages"]["acoustic"]["selected"] == 1


def test_validate_unknown_ids_are_reported_and_do_not_run(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "only")
    _researched(db, "only")

    result = run_validate(
        cfg,
        db,
        dry_run=True,
        file_ids=["does_not_exist"],
        quiet=True,
    )
    assert result["mode"] == "error"
    assert result["error"] == "no_known_file_ids"
    assert result["selection"]["known_selected"] == 0
    assert "nothing was selected" in capsys.readouterr().out.lower()


# ---------------------------------------------------------------------------------------------
# Diagnose candidate evidence
# ---------------------------------------------------------------------------------------------

def test_diagnose_exports_candidate_edition_and_rejection_evidence(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "evidence")
    accepted = _cand(genre=("Hardstyle",), bpm=160, key="8A")
    accepted.title = "Wolves (Extended Mix)"
    accepted.isrc = "NLB912345678"
    accepted.match_confidence = "exact"
    rejected = _cand(genre=("Hardstyle",), bpm=160, key="8A", verification="Duration conflict")
    rejected.title = "Wolves (Radio Edit)"
    rejected.provider = "Discogs release"
    rejected.source_family = "discogs"
    db.update_research_result(
        "evidence",
        status="partial",
        version="v1",
        candidates=[accepted, rejected],
        provider_calls={
            "HDRR": {
                "status": "ok",
                "lookup_result": "track_rejected_edition",
                "lookup_provenance": "cache",
                "lookup_detail": {"rejected": {"isrc_mismatch": 1}, "rejected_total": 1},
                "matches": 1,
                "from_cache": True,
                "request_made": False,
                "lookup_completed": True,
            }
        },
        research_incomplete=False,
    )

    payload = run_diagnose(cfg, db, file_ids=["evidence"], quiet=True)
    record = payload["records"][0]
    assert record["candidate_evidence_count"] == 2
    rows = {row["title"]: row for row in record["candidate_evidence"]}
    assert rows["Wolves (Extended Mix)"]["isrc"] == "NLB912345678"
    assert rows["Wolves (Extended Mix)"]["edition_tokens"]
    assert rows["Wolves (Radio Edit)"]["rejected_reason"] == "duration_conflict"
    assert record["candidate_rejected"][0]["reason"] == "duration_conflict"
    assert record["hold_reason"] == record["verdict_reason"]
    assert record["provider_audit"]["HDRR"]["lookup_result"] == "track_rejected_edition"
    assert record["provider_audit"]["HDRR"]["request_made"] is False
    json.dumps(payload, default=str)


# ---------------------------------------------------------------------------------------------
# Parent-only move preview
# ---------------------------------------------------------------------------------------------

def _move_plan(config, db, drive, **kwargs):
    return build_move_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        **kwargs,
    )


def test_parent_only_proposal_is_visible_but_never_fully_verified(tmp_path):
    config, db, drive = _move_setup(tmp_path, ["f_parent"])
    plan = _move_plan(config, db, drive)
    preview = plan["parent_route_preview"]
    assert preview["mode"] == "read_only_parent_only"
    assert preview["move_authorized"] is False and preview["executable"] is False
    assert plan["counts"]["parent_route_eligible"] == 1
    proposal = preview["proposals"][0]
    assert proposal["route_kind"] == "parent_only"
    assert proposal["parent_genre"] == "Hardstyle"
    assert proposal["subgenre_review_outstanding"] is True
    assert proposal["fully_verified"] is False
    assert proposal["destination_status"] == "resolved_existing_vault_folder"
    assert plan["items"][0]["route_kind"] == "parent_only"
    assert plan["items"][0]["subgenre_review_outstanding"] is True
    assert drive.move_calls == []


def test_missing_destination_is_still_a_read_only_parent_route_hold(tmp_path):
    config, db, drive = _move_setup(tmp_path, ["f_parent"], folders={"Techno": ["V_TECH"]})
    plan = _move_plan(config, db, drive)
    proposal = plan["parent_route_preview"]["proposals"][0]
    assert proposal["destination_status"] == "held_missing_destination"
    assert proposal["destination_parent_id"] is None
    assert plan["holds"][0]["reason"] == "missing_destination_folder"
    assert plan["items"] == []


def test_disputed_parent_and_artist_only_hint_are_not_parent_route_eligible(tmp_path):
    config, db, drive = _move_setup(tmp_path, ["f_disputed"])
    house = _cand(genre=("House",), bpm=150, key="8A")
    hardstyle = _cand(genre=("Hardstyle",), bpm=150, key="8A")
    hardstyle.provider = "SonoVault"
    hardstyle.source_family = "sonovault"
    db.update_research_result(
        "f_disputed",
        status="success",
        version="v1",
        candidates=[house, hardstyle],
        provider_calls={"_meta": {"lookup_complete": True}},
        research_incomplete=False,
    )
    plan = _move_plan(config, db, drive)
    assert plan["parent_route_preview"]["proposals"] == []
    assert any(h["reason"] == "conflicting_evidence" for h in plan["holds"])

    config2, db2, drive2 = _move_setup(tmp_path / "artist_only", ["f_hint"], {"f_hint": "provisional"})
    plan2 = _move_plan(config2, db2, drive2)
    assert plan2["parent_route_preview"]["proposals"] == []
    assert "provisional_requires_track_review" in {h["reason"] for h in plan2["holds"]}


def test_quarantined_track_is_never_a_parent_route_proposal(tmp_path):
    config, db, drive = _move_setup(tmp_path, ["f_quar"])
    with db._get_connection() as conn, conn:
        conn.execute("UPDATE tracks SET quarantined = 1 WHERE file_id = 'f_quar'")
    plan = _move_plan(config, db, drive)
    assert plan["parent_route_preview"]["proposals"] == []
    assert any(h["reason"] == "stale_or_quarantined" for h in plan["holds"])


# ---------------------------------------------------------------------------------------------
# Existing offline recovery is a real bounded action
# ---------------------------------------------------------------------------------------------

def test_offline_replay_recovers_a_terminal_partial_track_from_cache(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "partial")
    db.update_research_result(
        "partial",
        status="partial",
        version="v1",
        candidates=[],
        provider_calls={"HDRR": {"status": "server_error", "lookup_completed": False}},
        research_incomplete=False,
    )

    hdrr = HDRRProvider(
        contact="test@example.com",
        db=db,
        provider_terms_cleared=True,
        offline_only=True,
        fetch_track_details_for_isrc=False,
    )
    hdrr._upsert_catalogue(
        {
            "artist_slug": "da-tweekaz",
            "name": "Da Tweekaz",
            "genres": ["Hardstyle"],
            "total_tracks": 1,
            "tracked_releases": 1,
            "page": 1,
            "items": [
                {
                    "track_slug": "wolves",
                    "title": "Wolves",
                    "artists": ["Da Tweekaz"],
                    "artist_slugs": ["da-tweekaz"],
                    "raw_genre_slug": "hardstyle",
                    "raw_genre_label": "Hardstyle",
                    "release_year": 2020,
                }
            ],
        }
    )

    result = execute_offline_research_replay(
        cfg,
        db,
        apply=True,
        create_backup=True,
        scope="all",
        limit=10,
        file_ids=["partial"],
    )
    summary = result["replay_summary"]
    assert summary["network_requests"] == 0
    assert summary["stats"]["tracks_recovered_from_hdrr_cache"] == 1
    assert summary["stats"]["tracks_candidates_updated"] >= 1
    assert db.get_candidates("partial")

    record = _by_id(V.plan_validation(db, cfg))["partial"]
    assert record["candidates_count"] >= 1
    assert record["fields"]["genre"]["value"] == "Hardstyle"


def test_exhausted_track_without_new_evidence_stays_held(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    _track(db, "exhausted")
    db.update_research_result("exhausted", "retryable_failure", "v1", candidates=[], provider_calls={})
    with db._get_connection() as conn, conn:
        conn.execute(
            "UPDATE tracks SET research_attempts = 3, research_next_retry_utc = '' WHERE file_id = 'exhausted'"
        )

    record = _by_id(V.plan_validation(db, cfg))["exhausted"]
    assert record["verdict"] == V.VERDICT_HELD
    assert record["verdict_reason"] == "research_retry_limit"
    assert record["field_actions"]["genre"]["action"] == "held"
    dry = V.run_validation(cfg, db, dry_run=True, file_ids=["exhausted"], drive=object())
    assert dry["batch"]["selected"] == 0
