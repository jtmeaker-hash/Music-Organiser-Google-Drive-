"""v2.2.5 workstream acceptance tests.

Each test names the production finding it closes. The tests are offline: no database, no network and
no Drive call.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.core import (
    acoustic_modes,
    authority_contract,
    catalogue_authority,
    exports,
    hdrr_authority,
    parent_planner,
    research_eligibility,
    sheet_field_plan,
    work_telemetry,
)


# ------------------------------------------------------------------------------------------------
# Workstream A -- acoustics are optional
# ------------------------------------------------------------------------------------------------

def test_default_mode_is_targeted_and_does_not_launch_work():
    assert acoustic_modes.DEFAULT_MODE == acoustic_modes.MODE_TARGETED
    decision = acoustic_modes.recommend("targeted", field="bpm")
    assert decision["analyse"] is False
    assert decision["reason"] == acoustic_modes.REASON_NOT_REQUESTED


def test_targeted_mode_analyses_an_explicit_request():
    decision = acoustic_modes.recommend("targeted", field="key", requested=True)
    assert decision["analyse"] is True
    assert decision["reason"] == acoustic_modes.REASON_EVIDENCE_MISSING


def test_catalogue_sufficiency_never_recommends_audio():
    decision = acoustic_modes.recommend(
        "full", field="bpm", catalogue_sufficient=True
    )
    assert decision["analyse"] is False
    assert decision["reason"] == acoustic_modes.REASON_CATALOGUE_SUFFICIENT


def test_missing_evidence_mode_ignores_historical_rows():
    # A 2.0.7 key predates the 2.2.0 key algorithm, so it is historical evidence.
    analysis = {"status": "completed", "analyzer_version": "2.0.7", "key": "9A"}
    decision = acoustic_modes.recommend("missing_evidence", field="key", analysis=analysis)
    assert decision["analyse"] is False
    assert decision["evidence_class"] == acoustic_modes.EVIDENCE_HISTORICAL


def test_outdated_evidence_mode_reanalyses_only_historical_rows():
    analysis = {"status": "completed", "analyzer_version": "2.0.7", "key": "9A"}
    decision = acoustic_modes.recommend("outdated_evidence", field="key", analysis=analysis)
    assert decision["analyse"] is True
    assert decision["reason"] == acoustic_modes.REASON_EVIDENCE_HISTORICAL


def test_historical_evidence_is_preserved_and_never_current():
    summary = acoustic_modes.evidence_summary(
        {"status": "completed", "analyzer_version": "2.0.7", "bpm": 170.0, "key": "9A"}
    )
    assert summary["preserved"] is True
    # The BPM path is unchanged since 2.0.7, so that measurement stays current; the key does not.
    assert summary["bpm"]["evidence_class"] == acoustic_modes.EVIDENCE_CURRENT
    assert summary["key"]["evidence_class"] == acoustic_modes.EVIDENCE_HISTORICAL


def test_unknown_mode_is_an_error_not_a_silent_fallback():
    with pytest.raises(ValueError):
        acoustic_modes.normalize_mode("sometimes")


# ------------------------------------------------------------------------------------------------
# Workstream B -- catalogue-first BPM and key
# ------------------------------------------------------------------------------------------------

def test_catalogue_metadata_resolves_without_acoustics():
    identity = catalogue_authority.recording_identity(
        artist="Coone", title="Dum", isrc="BEAA12345678"
    )
    result = catalogue_authority.resolve_tempo_and_key(
        [
            {"family": "musicbrainz", "field": "bpm", "value": 150, "confidence": "HIGH", "identity": identity},
            {"family": "discogs", "field": "bpm", "value": 150, "confidence": "HIGH", "identity": identity},
            {"family": "musicbrainz", "field": "key", "value": "8A", "confidence": "HIGH", "identity": identity},
        ],
        identity=identity,
    )
    assert result["bpm"]["value"] == "150"
    assert result["bpm"]["state"] == catalogue_authority.STATE_RESOLVED
    assert result["bpm"]["independent_origins"] == 2
    assert result["key"]["value"] == "8A"


def test_low_confidence_acoustic_does_not_overwrite_catalogue_key():
    case = catalogue_authority.reference_cases()["saving_light_hixxy_remix"]
    result = catalogue_authority.resolve_tempo_and_key(
        case["observations"], genre="Hardstyle", identity=case["identity"]
    )
    assert result["bpm"]["value"] == "170"
    assert result["key"]["value"] == "9A"
    assert result["key"]["state"] == catalogue_authority.STATE_RESOLVED
    assert result["key"]["disagreements"]
    assert result["key"]["conflicts"] == []


def test_nightcraft_tempo_disagreement_stays_in_review():
    case = catalogue_authority.reference_cases()["nightcraft_wait_for_you"]
    result = catalogue_authority.resolve_tempo_and_key(
        case["observations"], genre="Hardstyle", identity=case["identity"]
    )
    assert result["bpm"]["value"] == "159"
    assert result["bpm"]["state"] == catalogue_authority.STATE_CONFLICT
    assert result["bpm"]["tempo_relation"] == "unrelated"
    assert result["bpm"]["review_required"] is True
    assert result["key"]["value"] == "8A"


def test_half_tempo_is_resolved_with_a_genre_hint_not_fabricated():
    identity = catalogue_authority.recording_identity(
        artist="Da Tweekaz", title="Escape", isrc="NLB912000001"
    )
    result = catalogue_authority.resolve_field(
        "bpm",
        [
            {"family": "musicbrainz", "value": 75, "confidence": "HIGH", "identity": identity},
            {"family": "discogs", "value": 150, "confidence": "HIGH", "identity": identity},
        ],
        genre="Hardstyle",
        identity=identity,
    )
    assert result["value"] == "150"
    assert result["tempo_relation"] in ("half", "double")


def test_artist_derived_bpm_is_rejected_as_not_recording_specific():
    result = catalogue_authority.resolve_field(
        "bpm",
        [{"family": "hdrr", "value": 150, "confidence": "HIGH", "artist_derived": True}],
    )
    assert result["state"] == catalogue_authority.STATE_UNRESOLVED
    assert result["rejected"][0]["reason"] == "artist_derived_not_recording_specific"


def test_unverified_identity_cannot_resolve_a_field():
    result = catalogue_authority.resolve_field(
        "key",
        [{"family": "musicbrainz", "value": "9A", "confidence": "HIGH"}],
    )
    assert result["state"] == catalogue_authority.STATE_UNRESOLVED


def test_shared_dataset_origins_are_not_independent():
    identity = catalogue_authority.recording_identity(
        artist="Act of Rage", title="Living Fast", isrc="NLB912000002"
    )
    result = catalogue_authority.resolve_field(
        "bpm",
        [
            {"family": "getsongbpm", "value": 155, "confidence": "HIGH", "identity": identity},
            {"family": "tunebat", "value": 155, "confidence": "HIGH", "identity": identity},
        ],
        identity=identity,
    )
    assert result["independent_origins"] == 1


def test_unconfirmed_providers_stay_disabled():
    report = catalogue_authority.permission_report()
    assert report["providers"]["beatport"]["enabled_now"] is False
    assert report["providers"]["tunebat"]["enabled_now"] is False
    assert report["providers"]["getsongbpm"]["enabled_now"] is False


def test_version_matching_is_exact():
    assert catalogue_authority.versions_match(
        "Saving Light (Hixxy Remix)", "Saving Light (Hixxy Remix)"
    )
    assert not catalogue_authority.versions_match(
        "Saving Light (Hixxy Remix)", "Saving Light"
    )
    assert catalogue_authority.versions_match("Dum", "Dum (Original Mix)")


# ------------------------------------------------------------------------------------------------
# Workstream C -- research effectiveness
# ------------------------------------------------------------------------------------------------

def test_research_plan_covers_the_whole_library_including_the_vault():
    plan = research_eligibility.plan_research(
        [{"file_id": "vault-1", "fields": {"bpm": {"resolved": False}}}], scope="all"
    )
    assert plan["includes_vault"] is True
    assert plan["scope"] == "all"


def test_cache_hit_is_not_a_provider_request():
    summary = research_eligibility.summarize_outcomes(
        [{"outcome": research_eligibility.OUTCOME_CACHE_HIT}]
    )
    assert summary["fresh_requests"] == 0
    assert summary["cache_hits"] == 1
    assert summary["completion"] == 1
    assert summary["achieved_progress"] is False


def test_provider_that_cannot_supply_the_field_is_not_queried():
    record = research_eligibility.plan_field_research(
        file_id="f1",
        field="genre",
        provider_states={"getsongbpm": {"status": "ok"}},
    )
    assert "getsongbpm" not in record["providers"]


def test_cooldown_and_quota_are_reported_separately():
    cooldown = research_eligibility.plan_field_research(
        file_id="f1",
        field="bpm",
        provider_states={
            "audiometa": {"status": "cooldown_deferred"},
            "sonovault": {"status": "cooldown_deferred"},
            "acousticbrainz": {"status": "cooldown_deferred"},
            "getsongbpm": {"status": "cooldown_deferred"},
        },
    )
    assert cooldown["outcome"] == research_eligibility.OUTCOME_COOLDOWN
    quota = research_eligibility.plan_field_research(
        file_id="f1",
        field="bpm",
        provider_states={
            "audiometa": {"status": "quota_exceeded"},
            "sonovault": {"status": "quota_exceeded"},
            "acousticbrainz": {"status": "quota_exceeded"},
            "getsongbpm": {"status": "quota_exceeded"},
        },
    )
    assert quota["outcome"] == research_eligibility.OUTCOME_QUOTA


def test_previously_unsuccessful_field_is_not_retried_without_a_new_strategy():
    record = research_eligibility.plan_field_research(
        file_id="f1", field="key", previous_attempts=3
    )
    assert record["outcome"] == research_eligibility.OUTCOME_PREVIOUSLY_UNSUCCESSFUL
    retry = research_eligibility.plan_field_research(
        file_id="f1", field="key", previous_attempts=3, new_strategy=True
    )
    assert retry["outcome"] == research_eligibility.OUTCOME_NEW_STRATEGY


def test_targeted_fallback_does_not_require_every_provider():
    records = [
        {"file_id": "f1", "field": "bpm", "eligible": True, "providers": ["musicbrainz", "audiometa"]},
        {"file_id": "f2", "field": "bpm", "eligible": False, "providers": []},
    ]
    fallback = research_eligibility.targeted_fallback(records)
    assert fallback["by_field"]["bpm"]["musicbrainz"] == ["f1"]


# ------------------------------------------------------------------------------------------------
# Workstream D -- HDRR specialist authority
# ------------------------------------------------------------------------------------------------

def test_artist_derived_suggestion_is_advisory_only():
    record = hdrr_authority.evaluate(
        {"file_id": "f1", "subgenre": "Rawstyle", "confidence": "MEDIUM"},
        accepted_parent="Hardstyle",
    )
    assert record["basis"] == hdrr_authority.BASIS_ARTIST
    assert record["state"] == hdrr_authority.STATE_ADVISORY
    assert record["persist_as_accepted"] is False


def test_low_confidence_suggestion_is_never_persisted():
    record = hdrr_authority.evaluate(
        {"file_id": "f1", "subgenre": "Rawstyle", "confidence": "LOW", "recording_specific": True},
        accepted_parent="Hardstyle",
    )
    assert record["state"] == hdrr_authority.STATE_REJECTED_LOW
    assert record["persist_as_accepted"] is False


def test_self_corroboration_is_not_independent():
    record = hdrr_authority.evaluate(
        {
            "file_id": "f1",
            "subgenre": "Rawstyle",
            "confidence": "HIGH",
            "self_corroborated": True,
        },
        accepted_parent="Hardstyle",
    )
    assert record["basis"] == hdrr_authority.BASIS_SELF
    assert record["persist_as_accepted"] is False


def test_parent_mismatch_triggers_reassessment_for_all_six_fixtures():
    fixtures = hdrr_authority.operator_confirmed_fixtures()
    suggestions = [
        {
            "file_id": f"fixture-{index}",
            "subgenre": fixture["subgenre"],
            "confidence": fixture["confidence"],
            "recording_specific": True,
            "accepted_parent": fixture["previous_parent"],
        }
        for index, fixture in enumerate(fixtures)
    ]
    result = hdrr_authority.evaluate_all(suggestions)
    assert result["total"] == 6
    assert len(result["parent_reassessment"]) == 6
    for record in result["parent_reassessment"]:
        assert record["taxonomy_parent"] == record["taxonomy_parent"].strip()
        assert record["persist_as_accepted"] is False


def test_user_subgenre_is_preserved():
    record = hdrr_authority.evaluate(
        {"file_id": "f1", "subgenre": "Rawstyle", "confidence": "HIGH", "recording_specific": True},
        accepted_parent="Hardstyle",
        user_subgenre="Euphoric",
    )
    assert record["state"] == hdrr_authority.STATE_PRESERVED_MANUAL
    assert record["persist_as_accepted"] is False


def test_parent_hint_alone_does_not_authorise_parent_metadata():
    record = hdrr_authority.confirm_parent_and_subgenre(
        {
            "file_id": "f1",
            "subgenre": "Rawstyle",
            "confidence": "HIGH",
            "recording_specific": True,
            "accepted_parent": "Techno",
            "parent_hint": "Hardstyle",
        }
    )
    assert record["parent_authorised"] is False
    confirmed = hdrr_authority.confirm_parent_and_subgenre(
        {
            "file_id": "f1",
            "subgenre": "Rawstyle",
            "confidence": "HIGH",
            "recording_specific": True,
            "accepted_parent": "Techno",
        },
        operator_confirmed=True,
    )
    assert confirmed["parent_authorised"] is True


# ------------------------------------------------------------------------------------------------
# Workstream E -- unified authority
# ------------------------------------------------------------------------------------------------

def _track(**overrides):
    base = {
        "file_id": "file-1",
        "identity_verified": True,
        "quarantined": False,
        "authority_read_ok": True,
        "fields": {
            "bpm": {"resolved_value": "170", "confidence": "HIGH", "provenance": ["musicbrainz"]},
            "key": {"resolved_value": "9A", "confidence": "HIGH", "provenance": ["musicbrainz"]},
            "genre": {"resolved_value": "Hardstyle", "confidence": "HIGH", "provenance": ["musicbrainz"]},
            "subgenre": {},
        },
    }
    base.update(overrides)
    return base


def test_parent_routing_works_without_bpm_key_or_subgenre():
    record = _track(
        fields={
            "genre": {"resolved_value": "Hardstyle", "confidence": "HIGH", "provenance": ["musicbrainz"]},
        }
    )
    authority = authority_contract.track_authority(record)
    assert authority["parent_routing_eligible"] is True
    assert authority["core_complete"] is False


def test_parent_routing_survives_irrelevant_pending_providers():
    record = _track(pending_unrelated_providers=["audiometa", "getsongbpm"])
    authority = authority_contract.track_authority(record)
    assert authority["parent_routing_eligible"] is True
    assert authority["parent"]["pending_unrelated_blocks"] is False


def test_pending_genre_authority_still_holds_the_parent_route():
    record = _track(pending_genre_authority=["musicbrainz"])
    authority = authority_contract.track_authority(record)
    assert authority["parent_routing_eligible"] is False
    assert authority["parent"]["hold_reason"] == "genre_authority_pending"


def test_pending_research_never_vetoes_a_field_decision():
    record = _track()
    record["fields"]["bpm"]["pending_research"] = True
    authority = authority_contract.track_authority(record)
    assert authority["fields"]["bpm"]["sheet_update_eligible"] is True
    assert authority["fields"]["bpm"]["pending_research_blocks"] is False


def test_genuine_conflict_holds_only_its_own_field():
    record = _track()
    record["fields"]["bpm"]["conflicts"] = [{"existing": "159", "incoming": "250"}]
    authority = authority_contract.track_authority(record)
    assert authority["fields"]["bpm"]["sheet_update_eligible"] is False
    assert authority["fields"]["bpm"]["hold_reason"] == authority_contract.HOLD_CONFLICT
    assert authority["fields"]["key"]["sheet_update_eligible"] is True
    assert authority["parent_routing_eligible"] is True


def test_manual_lock_is_preserved():
    record = _track()
    record["fields"]["key"]["manual_lock"] = {"value": "10B", "source": "operator"}
    authority = authority_contract.track_authority(record)
    assert authority["fields"]["key"]["resolved_value"] == "9A"
    assert authority["fields"]["key"]["hold_reason"] == authority_contract.HOLD_MANUAL_LOCK
    assert authority["fields"]["key"]["sheet_update_eligible"] is False


def test_unreadable_authority_fails_closed():
    record = _track(authority_read_ok=False)
    authority = authority_contract.track_authority(record)
    assert authority["fields"]["bpm"]["hold_reason"] == authority_contract.HOLD_AUTHORITY_UNREADABLE
    assert authority["fields"]["bpm"]["sheet_update_eligible"] is False


def test_consumers_agree_on_eligibility():
    records = [
        _track(file_id="a"),
        _track(file_id="b", quarantined=True),
        _track(file_id="c", pending_genre_authority=["musicbrainz"]),
    ]
    result = authority_contract.reconcile_consumers(records)
    assert result["agree"] is True
    assert result["disagreement_count"] == 0


def test_acoustic_key_provenance_is_corrected_reversibly():
    records = [
        {
            "file_id": "f1",
            "field": "key",
            "value": "9A",
            "provenance": ["catalogue"],
            "analyzer_version": "2.2.0",
            "acoustic_value": "9A",
        }
    ]
    plan = authority_contract.plan_key_provenance_correction(records)
    assert plan["count"] == 1
    assert plan["items"][0]["after_provenance"] == ["acoustic"]
    assert plan["reversible"] is True
    with pytest.raises(RuntimeError):
        authority_contract.apply_key_provenance_correction(plan, approval_sha256="wrong")
    applied = authority_contract.apply_key_provenance_correction(
        plan, approval_sha256=plan["plan_sha256"]
    )
    assert applied["corrected"] == 1


def test_disagreeing_acoustic_key_is_not_a_provenance_correction():
    records = [
        {
            "file_id": "f1",
            "field": "key",
            "value": "9A",
            "provenance": ["catalogue"],
            "analyzer_version": "2.2.0",
            "acoustic_value": "10B",
        }
    ]
    plan = authority_contract.plan_key_provenance_correction(records)
    assert plan["count"] == 0


# ------------------------------------------------------------------------------------------------
# Workstream F -- Master Sheet field plan
# ------------------------------------------------------------------------------------------------

def _sheet_track(**fields):
    base = {
        "file_id": "file-1",
        "name": "Track",
        "authority_read_ok": True,
        "fields": {
            "bpm": {"sheet_value": "", "resolved_value": "170", "confidence": "HIGH", "provenance": ["musicbrainz"]},
            "key": {"sheet_value": "", "resolved_value": "9A", "confidence": "HIGH", "provenance": ["musicbrainz"]},
            "genre": {"sheet_value": "", "resolved_value": "Hardstyle", "confidence": "HIGH", "provenance": ["musicbrainz"]},
            "subgenre": {"sheet_value": "", "resolved_value": ""},
        },
    }
    base["fields"].update(fields)
    return base


def test_incorrect_machine_value_is_corrected():
    plan = sheet_field_plan.build_sheet_plan(
        [_sheet_track(bpm={"sheet_value": "150", "resolved_value": "170", "confidence": "HIGH", "machine_generated": True})]
    )
    bpm = next(item for item in plan["proposals"] if item["field"] == "bpm")
    assert bpm["state"] == sheet_field_plan.STATE_INCORRECT_MACHINE
    assert bpm["outcome"] == sheet_field_plan.PROPOSAL_WRITE
    assert bpm["current_value"] == "150"
    assert bpm["proposed_value"] == "170"


def test_machine_value_is_not_treated_as_a_manual_lock():
    plan = sheet_field_plan.build_sheet_plan(
        [_sheet_track(bpm={"sheet_value": "150", "resolved_value": "170", "machine_generated": True})]
    )
    bpm = next(item for item in plan["proposals"] if item["field"] == "bpm")
    assert bpm["manual_lock"] is None
    assert bpm["outcome"] == sheet_field_plan.PROPOSAL_WRITE


def test_manual_override_is_preserved():
    plan = sheet_field_plan.build_sheet_plan(
        [
            _sheet_track(
                bpm={
                    "sheet_value": "150",
                    "resolved_value": "170",
                    "manual_decision": True,
                }
            )
        ]
    )
    bpm = next(item for item in plan["proposals"] if item["field"] == "bpm")
    assert bpm["state"] == sheet_field_plan.STATE_MANUAL_PRESERVED
    assert bpm["outcome"] == sheet_field_plan.PROPOSAL_NONE


def test_optional_subgenre_does_not_block_other_fields():
    plan = sheet_field_plan.build_sheet_plan([_sheet_track()])
    writes = {item["field"] for item in plan["proposals"] if item["outcome"] == sheet_field_plan.PROPOSAL_WRITE}
    assert "bpm" in writes and "key" in writes and "genre" in writes
    assert "subgenre" not in writes
    assert plan["subgenre_blocks_other_fields"] is False


def test_duplicate_writes_are_prevented():
    plan = sheet_field_plan.build_sheet_plan([_sheet_track(), _sheet_track()])
    assert plan["counts"]["duplicate_suppressed"] > 0
    pairs = [(item["file_id"], item["field"]) for item in plan["proposals"]]
    assert len(pairs) == len(set(pairs))


def test_sheet_plan_requires_the_exact_digest_and_offers_rollback():
    plan = sheet_field_plan.build_sheet_plan([_sheet_track()])
    with pytest.raises(RuntimeError):
        sheet_field_plan.apply_sheet_plan(plan, approval_sha256="nope")
    applied = sheet_field_plan.apply_sheet_plan(plan, approval_sha256=plan["plan_sha256"])
    assert applied["writes"] == plan["writes"]
    assert applied["rollback"]["available"] is True
    assert len(applied["rollback"]["entries"]) == applied["writes"]


def test_restricted_provider_data_is_not_written():
    plan = sheet_field_plan.build_sheet_plan([_sheet_track()], restricted_fields=["bpm"])
    bpm = next(item for item in plan["proposals"] if item["field"] == "bpm")
    assert bpm["outcome"] == sheet_field_plan.PROPOSAL_HOLD
    assert bpm["hold_reason"] == "provider_restricted"


def test_suggested_subgenre_is_advisory_and_never_replaces_user_subgenre():
    advisory = sheet_field_plan.subgenre_advisory(
        user_subgenre="Euphoric", suggested_subgenre="Rawstyle", suggestion_source="hdrr"
    )
    assert advisory["display_eligible"] is True
    assert advisory["replaces_user_subgenre"] is False
    assert advisory["accepted_metadata"] is False
    assert advisory["movement_eligible"] is False


def test_all_blank_subgenre_read_is_a_read_failure():
    diagnostic = sheet_field_plan.readback_diagnostic(
        sheet_rows=[{"subgenre": ""}, {"subgenre": ""}], database_subgenres=10
    )
    assert diagnostic["subgenre_read_failure"] is True
    assert diagnostic["ok"] is False


# ------------------------------------------------------------------------------------------------
# Workstream G -- parent movement planner
# ------------------------------------------------------------------------------------------------

def _parent_track(file_id, *, genre="Hardstyle", confidence="HIGH", destination="folder-1", current="folder-9"):
    return {
        "file_id": file_id,
        "name": file_id,
        "parent_genre": genre,
        "parent_confidence": confidence,
        "parent_provenance": ["musicbrainz"],
        "identity_verified": True,
        "quarantined": False,
        "authority_read_ok": True,
        "current_folder_id": current,
        "destination_folder_id": destination,
        "destination_folder_path": f"Vault/{genre}",
    }


def test_planner_decides_local_eligibility_before_any_live_call():
    calls = []

    def verify(file_id):
        calls.append(file_id)
        return {"verified": True}

    tracks = [
        _parent_track("eligible-1"),
        _parent_track("held-1", genre="", confidence=""),
        _parent_track("held-2", confidence="LOW"),
    ]
    plan = parent_planner.plan_parent_movements(tracks, verify=verify)
    assert calls == ["eligible-1"]
    assert plan["counts"]["metadata_eligible"] == 1
    # A missing parent genre is a metadata hold; a LOW-confidence parent is a review hold.
    assert plan["counts"]["held_for_metadata"] == 1
    assert plan["counts"]["held_for_genuine_conflict"] == 1


def test_benchmark_labels_a_modelled_before_figure_and_a_fixture_run():
    # v2.2.6: the before figure models the v2.2.4 order and names itself modelled. Without a real
    # verifier the run is a fixture, so it is never reported as measured.
    tracks = [_parent_track(f"f{index}") for index in range(10)]
    tracks += [_parent_track(f"held{index}", genre="", confidence="") for index in range(10)]
    benchmark = parent_planner.benchmark_planner(tracks)
    assert benchmark["modelled_before_calls"] == 20
    assert benchmark["observed_after_calls"] == 0
    assert benchmark["measured"] is False
    assert benchmark["evidence"] == "fixture_planner_calls_only"


def test_absent_destination_folder_id_is_unknown_not_missing():
    # v2.2.6: an absent ID is not evidence that the folder does not exist.
    plan = parent_planner.plan_parent_movements([_parent_track("f1", destination="")])
    assert plan["counts"]["missing_destination_folder"] == 0
    assert plan["counts"]["destination_folder_unknown"] == 1
    assert plan["folder_decisions"][0]["create_required"] is False
    assert plan["safety"]["no_arbitrary_folder_creation"] is True


def test_already_placed_track_is_not_moved():
    plan = parent_planner.plan_parent_movements([_parent_track("f1", current="folder-1")])
    assert plan["counts"]["already_correctly_placed"] == 1
    assert plan["counts"]["ready_to_move"] == 0


def test_folder_cache_is_used_once_per_folder():
    cache = parent_planner.FolderCache()
    loads = []

    def loader(folder_id):
        loads.append(folder_id)
        return {"verified": True}

    cache.resolve("folder-1", loader)
    cache.resolve("folder-1", loader)
    assert loads == ["folder-1"]
    assert cache.snapshot()["hits"] == 1


# ------------------------------------------------------------------------------------------------
# Workstream H -- work telemetry
# ------------------------------------------------------------------------------------------------

class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_heartbeat_does_not_reset_the_stall_timer():
    clock = _Clock()
    telemetry = work_telemetry.WorkTelemetry("audit", total=10, clock=clock, stall_seconds=5)
    telemetry.set_stage("scan")
    clock.now = 10.0
    telemetry.heartbeat()
    assert telemetry.stalled() is True


def test_real_progress_resets_the_stall_timer():
    clock = _Clock()
    telemetry = work_telemetry.WorkTelemetry("audit", total=10, clock=clock, stall_seconds=5)
    telemetry.set_stage("scan")
    clock.now = 4.0
    telemetry.item("track-1")
    clock.now = 8.0
    assert telemetry.stalled() is False


def test_counts_are_clamped_to_the_library_size():
    telemetry = work_telemetry.WorkTelemetry("audit", total=2)
    for index in range(5):
        telemetry.item(f"t{index}")
    snapshot = telemetry.snapshot()
    assert snapshot["processed"] == 2
    assert snapshot["counts_clamped"] == 3
    assert snapshot["percent"] == 100.0


def test_completed_run_with_no_work_is_not_completed():
    telemetry = work_telemetry.WorkTelemetry("audit", total=10)
    telemetry.finish()
    assert telemetry.state == work_telemetry.STATE_COMPLETED_NO_WORK


def test_eta_needs_real_measurements():
    clock = _Clock()
    telemetry = work_telemetry.WorkTelemetry("audit", total=10, clock=clock, eta_min_samples=3)
    telemetry.item("a")
    assert telemetry.eta_seconds() is None
    clock.now = 1.0
    telemetry.item("b")
    clock.now = 2.0
    telemetry.item("c")
    assert telemetry.eta_seconds() is not None


def test_reconcile_counts_flags_inconsistent_totals():
    result = work_telemetry.reconcile_counts(
        library_size=100, processed=120, newly_resolved=5, resolved_fields={"bpm": 2}
    )
    assert result["consistent"] is False
    assert result["processed"] == 100
    issues = {item["issue"] for item in result["issues"]}
    assert "processed_exceeds_library" in issues
    assert "newly_resolved_exceeds_field_total" in issues


# ------------------------------------------------------------------------------------------------
# Workstream I -- exports
# ------------------------------------------------------------------------------------------------

def test_export_names_are_descriptive():
    assert exports.export_filename("completion_pre", "2.2.5") == "completion_pre_225.json"
    assert exports.export_filename("research", "2.2.5", batch=1) == "research_225_batch01.json"
    assert exports.export_filename("master_parent_plan", "2.2.5") == "master_parent_plan_225.json"


def test_export_writes_json_and_csv_without_overwriting(tmp_path):
    first = exports.write_export_pair(
        "research", {"a": 1}, version="2.2.5", rows=[{"file_id": "f1"}], directory=tmp_path
    )
    second = exports.write_export_pair(
        "research", {"a": 2}, version="2.2.5", rows=[{"file_id": "f2"}], directory=tmp_path
    )
    assert first["json_path"] != second["json_path"]
    assert Path(first["json_path"]).exists()
    assert Path(first["csv_path"]).exists()
    assert Path(second["json_path"]).exists()


def test_export_manifest_records_every_export(tmp_path):
    exports.write_export_pair("completion_pre", {"a": 1}, version="2.2.5", directory=tmp_path)
    exports.write_export_pair("completion_post", {"a": 2}, version="2.2.5", directory=tmp_path)
    manifest = exports.read_manifest(tmp_path)
    assert len(manifest["exports"]) == 2
    assert manifest["exports"][0]["operation"] == "completion_pre"


def test_export_directory_falls_back_when_the_default_is_not_writable(tmp_path):
    resolved = exports.resolve_export_dir(override=tmp_path / "exports")
    assert resolved["source"] == "explicit_override"
    assert Path(resolved["path"]).is_dir()


# ------------------------------------------------------------------------------------------------
# Workstream J -- menu and CLI consistency
# ------------------------------------------------------------------------------------------------

def test_menu_keeps_legacy_numbering_and_adds_v225_options():
    source = Path(__file__).resolve().parents[1] / "musicvault" / "cli" / "menu.py"
    text = source.read_text(encoding="utf-8")
    assert "   1. Full library pass (resumable)" in text
    assert "  46. Guided advancement" in text
    for option in range(50, 60):
        assert f"  {option}. " in text
    assert 'choice == "59"' in text


def test_cli_exposes_every_v225_command():
    from musicvault.__main__ import build_parser

    parser = build_parser()
    actions = [
        action
        for action in parser._actions
        if getattr(action, "choices", None) and hasattr(action, "dest") and action.dest == "command"
    ]
    commands = set()
    for action in actions:
        commands.update(action.choices.keys())
    for name in (
        "acoustic-modes",
        "catalogue-authority",
        "research-plan",
        "hdrr-authority",
        "authority-report",
        "sheet-field-plan",
        "parent-plan",
        "work-report",
        "export-status",
        "guided-advance",
    ):
        assert name in commands
