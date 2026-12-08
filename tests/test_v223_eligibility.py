"""v2.2.3 requirement 5 — field-level parent routing eligibility.

The pre-v2.2.3 contract held every non-terminal research stage with one generic reason
(``research_not_terminal``), which attributed 1,303 production holds without distinguishing a
missing BPM from a genuine parent-genre conflict. These tests pin the replacement contract:

* a complete recording identity + undisputed parent genre routes even when BPM, key, optional
  subgenre or an unrelated provider lookup is outstanding;
* every legitimate safeguard still holds (identity, conflict, low confidence, canonical taxonomy,
  stale content, pending/blocked genre authority);
* attribution is one primary category per track, so overlapping reasons cannot be double counted;
* the legacy default path is unchanged and the routing layer exposes the mode in its digest.

All evidence is local and synthetic; no Google client, network or database write is involved.
"""
from __future__ import annotations

import json

from musicvault.core.eligibility import (
    CATEGORY_IDENTITY_UNVERIFIED,
    CATEGORY_PARENT_GENRE_DISPUTED,
    CATEGORY_PARENT_GENRE_LOW_CONFIDENCE,
    CATEGORY_PROVIDER_PENDING_PARENT,
    CATEGORY_PROVIDER_PENDING_UNRELATED,
    CATEGORY_RESEARCH_NOT_STARTED,
    CATEGORY_UNRELATED_OPTIONAL_FIELD,
    compare_parent_eligibility,
    exclusion_attribution,
    field_level_parent_eligibility,
    provider_activity,
)
from musicvault.core.progress import (
    STATE_CONFLICT,
    STATE_MISSING,
    STATE_PROVISIONAL,
    STATE_RESOLVED,
    DisplayField,
)
from musicvault.core.routing import assess_route
from musicvault.core.validation import parent_route_eligibility
from musicvault.models import Candidate, Track, TrackMetadata


def _fields(
    genre="Hardstyle",
    subgenre="",
    *,
    genre_state=STATE_RESOLVED,
    genre_confidence="MEDIUM",
    sub_state=STATE_MISSING,
    with_bpm=True,
    with_key=True,
):
    return {
        "genre": DisplayField("genre", genre, genre_confidence, genre_state, "single recording-supported catalogue genre"),
        "subgenre": DisplayField("subgenre", subgenre, "MEDIUM" if subgenre else "", sub_state, ""),
        "bpm": DisplayField(
            "bpm", "150" if with_bpm else "", "MEDIUM" if with_bpm else "", STATE_RESOLVED if with_bpm else STATE_MISSING, ""
        ),
        "key": DisplayField(
            "key", "4A" if with_key else "", "MEDIUM" if with_key else "", STATE_RESOLVED if with_key else STATE_MISSING, ""
        ),
    }


def _candidate(provider="SonoVault", family="sonovault", genre="Hardstyle", verification="Duration supported"):
    return Candidate(
        provider=provider,
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        verification=verification,
        match_confidence="exact",
        source_family=family,
        genre_evidence_kind="recording_specific",
        content_version="v1",
    )


def _track(audit=None, *, quarantined=False, content_stale=False, name="Artist - Track.flac"):
    return Track(
        file_id="f1",
        name=name,
        metadata=TrackMetadata(version="v1", artist="Artist", title="Track", duration=180.0),
        provider_calls_json=json.dumps(audit or {}),
        quarantined=quarantined,
        content_stale=content_stale,
    )


def _audit(**providers):
    """Build a provider audit: ``_audit(GetSongBPM={...}, SonoVault={...})``."""
    payload = {"_meta": {"lookup_complete": False, "has_retryable_incomplete": True}}
    payload.update(providers)
    return payload


PENDING_SONOVAULT = {"status": "rate_limited", "lookup_completed": False, "retryable": True}
PENDING_GETSONGBPM = {"status": "retryable_failure", "lookup_completed": False, "retryable": True}
DONE_SONOVAULT = {"status": "ok", "lookup_completed": True}
BLOCKED_SONOVAULT = {"status": "unresolved", "lookup_completed": False, "hard_blocked": True}


# --- the newly eligible case -------------------------------------------------------------------


def test_complete_parent_with_missing_optional_fields_is_field_level_eligible():
    fields = _fields(with_bpm=False, with_key=False)
    result = field_level_parent_eligibility(
        _track(_audit(SonoVault=DONE_SONOVAULT, GetSongBPM=PENDING_GETSONGBPM)),
        fields,
        [_candidate()],
        "v1",
        "pending",
        "due",
    )

    assert result["eligible"] is True
    assert result["reason"] == "parent_genre_ready_subgenre_review"
    assert result["parent_evidence_complete"] is True
    assert result["optional_fields_outstanding"] == ["bpm", "key", "subgenre"]
    assert CATEGORY_UNRELATED_OPTIONAL_FIELD in result["secondary"]
    assert CATEGORY_PROVIDER_PENDING_UNRELATED in result["secondary"]
    assert CATEGORY_PROVIDER_PENDING_PARENT not in result["secondary"]


def test_the_legacy_contract_still_holds_the_same_track():
    fields = _fields(with_bpm=False, with_key=False)
    ok, reason = parent_route_eligibility(fields, [_candidate()], "v1", "pending")
    assert ok is False
    assert reason == "research_not_terminal"


def test_unrelated_provider_activity_is_named_not_guessed():
    activity = provider_activity(
        _track(_audit(SonoVault=DONE_SONOVAULT, GetSongBPM=PENDING_GETSONGBPM, HDRR={"status": "ok", "lookup_completed": True}))
    )
    assert activity["pending_unrelated"] == ["getsongbpm"]
    assert activity["pending_parent"] == []
    # A hard-missing JSON column cannot fabricate activity.
    assert provider_activity(_track(None))["pending_parent"] == []


# --- retained safeguards -----------------------------------------------------------------------


def test_identity_unverified_still_blocks():
    unverified = [_candidate(verification="Text only")]
    result = field_level_parent_eligibility(_track(), _fields(), unverified, "v1", "pending", "due")
    assert result["eligible"] is False
    assert result["reason"] == "recording_identity_not_verified"
    assert result["attribution"] == CATEGORY_IDENTITY_UNVERIFIED


def test_disputed_parent_still_blocks():
    candidates = [_candidate(), _candidate(provider="Discogs", family="discogs", genre="Hardcore")]
    result = field_level_parent_eligibility(_track(), _fields(), candidates, "v1", "pending", "due")
    assert result["eligible"] is False
    assert result["reason"] == "parent_genre_disputed"
    assert result["attribution"] == CATEGORY_PARENT_GENRE_DISPUTED


def test_low_confidence_parent_still_blocks():
    fields = _fields(genre_confidence="LOW")
    result = field_level_parent_eligibility(_track(), fields, [_candidate()], "v1", "pending", "due")
    assert result["eligible"] is False
    assert result["reason"] == "parent_genre_confidence_low"
    assert result["attribution"] == CATEGORY_PARENT_GENRE_LOW_CONFIDENCE


def test_provisional_parent_still_blocks():
    fields = _fields(genre_state=STATE_PROVISIONAL)
    result = field_level_parent_eligibility(_track(), fields, [_candidate()], "v1", "pending", "due")
    assert result["eligible"] is False
    assert result["reason"] == "parent_genre_unresolved"


def test_unsupported_taxonomy_still_blocks():
    fields = _fields(genre="Quantum Polka")
    result = field_level_parent_eligibility(_track(), fields, [_candidate(genre="Quantum Polka")], "v1", "complete", "")
    assert result["eligible"] is False
    assert result["reason"] == "parent_genre_not_supported"


def test_pending_genre_authority_blocks_even_with_a_complete_parent():
    result = field_level_parent_eligibility(
        _track(_audit(SonoVault=PENDING_SONOVAULT, GetSongBPM=DONE_SONOVAULT)),
        _fields(),
        [_candidate()],
        "v1",
        "pending",
        "due",
    )
    assert result["eligible"] is False
    assert result["reason"] == "parent_evidence_pending_provider"
    assert result["attribution"] == CATEGORY_PROVIDER_PENDING_PARENT
    assert [b["blocks_parent"] for b in result["blockers"] if b["category"] == CATEGORY_PROVIDER_PENDING_PARENT] == [True]


def test_blocked_genre_authority_blocks():
    result = field_level_parent_eligibility(
        _track(_audit(SonoVault=BLOCKED_SONOVAULT)),
        _fields(),
        [_candidate()],
        "v1",
        "unresolved_blocked",
        "unresolved_provider_block",
    )
    assert result["eligible"] is False
    assert result["attribution"] == "provider_blocked_for_parent"


def test_stale_or_quarantined_content_blocks():
    for kwargs in ({"quarantined": True}, {"content_stale": True}):
        result = field_level_parent_eligibility(
            _track(quarantined=kwargs.get("quarantined", False), content_stale=kwargs.get("content_stale", False)),
            _fields(),
            [_candidate()],
            "v1",
            "complete",
            "",
        )
        assert result["eligible"] is False
        assert result["attribution"] == "content_stale"


def test_research_not_started_is_attributed_as_such():
    result = field_level_parent_eligibility(
        _track({}, name="Artist - Track.flac"),
        _fields(genre="", genre_state=STATE_MISSING),
        [],
        "v1",
        "no_engine_attempt",
        "status_without_engine_attempt",
    )
    assert result["eligible"] is False
    assert result["attribution"] in (CATEGORY_IDENTITY_UNVERIFIED, CATEGORY_RESEARCH_NOT_STARTED)


def test_missing_parent_never_becomes_eligible_just_because_research_is_pending():
    result = field_level_parent_eligibility(
        _track(_audit(SonoVault=DONE_SONOVAULT, GetSongBPM=PENDING_GETSONGBPM)),
        _fields(genre="", genre_state=STATE_MISSING),
        [],
        "v1",
        "pending",
        "due",
    )
    assert result["eligible"] is False
    assert result["attribution"] == CATEGORY_IDENTITY_UNVERIFIED  # no candidate at all


# --- aggregates --------------------------------------------------------------------------------


def _assessed(track, fields, candidates, state, reason):
    default_ok, default_reason = parent_route_eligibility(fields, candidates, "v1", state)
    detail = field_level_parent_eligibility(track, fields, candidates, "v1", state, reason)
    return {
        "file_id": track.file_id,
        "default": {"eligible": default_ok, "reason": default_reason},
        "field_level": detail,
    }


def test_compare_reports_newly_eligible_without_double_counting():
    fields = _fields(with_bpm=False, with_key=False)
    records = [
        _assessed(
            _track(_audit(SonoVault=DONE_SONOVAULT, GetSongBPM=PENDING_GETSONGBPM), name="a.flac"),
            fields,
            [_candidate()],
            "pending",
            "due",
        ),
        _assessed(
            _track(_audit(SonoVault=DONE_SONOVAULT), name="b.flac"),
            _fields(),
            [_candidate(), _candidate(provider="Discogs", family="discogs", genre="Hardcore")],
            "pending",
            "due",
        ),
        _assessed(
            _track(_audit(SonoVault=DONE_SONOVAULT), name="c.flac"),
            _fields(),
            [_candidate(verification="Text only")],
            "pending",
            "due",
        ),
    ]

    comparison = compare_parent_eligibility(records)

    assert comparison["total"] == 3
    assert comparison["before"]["eligible"] == 0
    assert comparison["after"]["eligible"] == 1
    assert comparison["newly_eligible"] == 1
    assert comparison["still_held"] == 2
    assert comparison["regressed"] == 0
    # One primary category per held track, and the sum equals the held count.
    assert sum(comparison["after"]["attribution"].values()) == 2
    assert comparison["after"]["attribution"][CATEGORY_PARENT_GENRE_DISPUTED] == 1
    assert comparison["after"]["attribution"][CATEGORY_IDENTITY_UNVERIFIED] == 1
    assert comparison["samples"]["newly_eligible"][0]["file_id"] == "f1"


def test_exclusion_attribution_counts_each_track_once_and_keeps_secondaries():
    fields = _fields(with_bpm=False, with_key=False)
    # With no recorded provider activity at all there is nothing to race: the parent is complete,
    # so the track is eligible and the missing optional fields are reported, not enforced.
    assert field_level_parent_eligibility(_track(), fields, [_candidate()], "v1", "pending", "due")["eligible"] is True
    # Build a deliberately multi-reason hold: complete parent, pending genre authority and a
    # missing key. The primary is the pending authority; the missing key is a secondary.
    multi = field_level_parent_eligibility(
        _track(_audit(SonoVault=PENDING_SONOVAULT)),
        _fields(with_key=False),
        [_candidate()],
        "v1",
        "pending",
        "due",
    )
    report = exclusion_attribution(
        [
            {"file_id": "f1", "field_level": multi},
            {"file_id": "f2", "field_level": multi},
        ]
    )
    assert report["total_held"] == 2
    assert report["primary"] == {CATEGORY_PROVIDER_PENDING_PARENT: 2}
    assert report["secondary"][CATEGORY_UNRELATED_OPTIONAL_FIELD] == 2
    assert sum(report["primary"].values()) == 2
    assert report["samples"][CATEGORY_PROVIDER_PENDING_PARENT] == ["f1", "f2"]


# --- routing integration -----------------------------------------------------------------------


def _route(field_level, research_state="pending"):
    track = _track(_audit(SonoVault=DONE_SONOVAULT, GetSongBPM=PENDING_GETSONGBPM))
    return assess_route(
        track,
        [_candidate()],
        research_state=research_state,
        research_reason="due",
        field_level_eligibility=field_level,
    )


def test_routing_keeps_the_legacy_gate_off_by_default():
    routing = _route(False)
    assert routing["parent_route"]["eligible"] is False
    assert routing["parent_route"]["reason"] == "research_not_terminal"
    assert routing["research"]["field_level"] is False
    assert routing["research"]["field_level_detail"] == {}


def test_routing_field_level_mode_routes_an_otherwise_complete_track():
    routing = _route(True)
    assert routing["parent_route"]["eligible"] is True
    assert routing["parent_route"]["parent"] == "Hardstyle"
    assert routing["approval"]["eligible"] is True
    assert routing["research"]["field_level"] is True
    assert routing["research"]["terminal"] is False
    assert routing["research"]["field_level_detail"]["parent_evidence_complete"] is True
    # The mode is bound into the approval digest: it cannot be replayed under the legacy gate.
    assert routing["decision_digest"] != _route(False)["decision_digest"]


def test_routing_field_level_mode_still_blocks_a_pending_genre_authority():
    track = _track(_audit(SonoVault=PENDING_SONOVAULT))
    routing = assess_route(
        track,
        [_candidate()],
        research_state="pending",
        research_reason="due",
        field_level_eligibility=True,
    )
    assert routing["parent_route"]["eligible"] is False
    assert routing["parent_route"]["reason"] == "parent_evidence_pending_provider"
