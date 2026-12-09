"""v2.2.6 section 5: genre and HDRR quality diagnostics.

The v2.2.5 authority report counted 468 unknown subgenres and 101 accepted specialist suggestions
without an accepted parent. Those numbers were true but not actionable: an absent upstream label, an
unmappable label, stale evidence and an out-of-domain label all read as "unknown", and nothing
explained why a hard-dance track was proposed as Techno.

These tests pin the diagnostics: one mutually exclusive reason per unknown with the raw payload kept,
the three exact placeholders only, a parent explanation that prefers recording-specific specialist
evidence over a generic catalogue label but never over a manual lock, and a report that lists the
suggestions without a parent without claiming they can be routed.

No network, no database and no write: the module is pure.
"""
from musicvault.core.genre_diagnostics import (
    DECISION_REASONS,
    REASON_HDRR_ARTIST_ONLY,
    REASON_HDRR_RECORDING,
    REASON_MANUAL_LOCK,
    UNKNOWN_ABSENT_UPSTREAM,
    UNKNOWN_CONFLICT,
    UNKNOWN_MALFORMED,
    UNKNOWN_OUT_OF_DOMAIN,
    UNKNOWN_PRESENT_UNMAPPED,
    UNKNOWN_STALE,
    UNKNOWN_VALID_RECOVERED,
    build_genre_quality_report,
    classify_hdrr_unknowns,
    explain_parent_decision,
    is_placeholder_value,
)


# ------------------------------------------------------------------------------------------------
# Placeholders
# ------------------------------------------------------------------------------------------------

def test_genre_placeholder_is_recognised_with_case_and_whitespace():
    assert is_placeholder_value("genre", "Unclassified")
    assert is_placeholder_value("Genre", "  UNCLASSIFIED  ")
    assert is_placeholder_value("genre", "unclassified")


def test_subgenre_placeholders_are_recognised_with_case_and_whitespace():
    assert is_placeholder_value("subgenre", "Needs Review")
    assert is_placeholder_value("subgenre", "  NEEDS   REVIEW ")
    assert is_placeholder_value("subgenre", "Needs\u00a0Review")
    assert is_placeholder_value("subgenre", "pending")
    assert is_placeholder_value("subgenre", "Subgenre pending")
    assert is_placeholder_value("subgenre", "SUBGENRE   PENDING")


def test_substantive_genres_are_never_placeholders():
    for value in ("Dance", "Club", "Dance / Club", "Hardstyle", "Techno", "Hardcore"):
        assert not is_placeholder_value("genre", value), value
        assert not is_placeholder_value("subgenre", value), value


def test_unknown_tokens_are_not_placeholders():
    assert not is_placeholder_value("genre", "Wobblecore")
    assert not is_placeholder_value("subgenre", "Needs Review Punk")
    assert not is_placeholder_value("subgenre", "TBD")
    assert not is_placeholder_value("subgenre", "")
    assert not is_placeholder_value("bpm", "Unclassified")


# ------------------------------------------------------------------------------------------------
# Unknown subgenre breakdown
# ------------------------------------------------------------------------------------------------

def test_absent_upstream_and_present_but_unmapped_are_distinct():
    result = classify_hdrr_unknowns(
        [
            {"file_id": "a", "artist": "A", "title": "One", "subgenre": "", "freshness": "fresh"},
            {
                "file_id": "b",
                "artist": "B",
                "title": "Two",
                "subgenre": "",
                "raw_genre_label": "Wobblecore",
                "freshness": "fresh",
            },
        ]
    )
    assert result["counts"][UNKNOWN_ABSENT_UPSTREAM] == 1
    assert result["counts"][UNKNOWN_PRESENT_UNMAPPED] == 1
    assert result["counts"][UNKNOWN_VALID_RECOVERED] == 0
    by_id = {item["file_id"]: item for item in result["details"]}
    assert by_id["a"]["reason"] == UNKNOWN_ABSENT_UPSTREAM
    assert by_id["b"]["raw_upstream_label"] == "Wobblecore"


def test_present_but_unmapped_is_not_reported_as_recovered():
    result = classify_hdrr_unknowns(
        [{"file_id": "x", "subgenre": "", "raw_genre_label": "Mystery Bass", "freshness": "fresh"}]
    )
    assert result["counts"][UNKNOWN_PRESENT_UNMAPPED] == 1
    assert result["counts"][UNKNOWN_VALID_RECOVERED] == 0


def test_configured_label_is_recovered_without_creating_taxonomy():
    result = classify_hdrr_unknowns(
        [{"file_id": "x", "subgenre": "", "raw_genre_label": "Rawstyle", "freshness": "fresh"}]
    )
    assert result["counts"][UNKNOWN_VALID_RECOVERED] == 1
    detail = result["details"][0]
    # The raw payload is retained so the recovered label is auditable, not invented.
    assert detail["raw_upstream_label"] == "Rawstyle"


def test_out_of_domain_malformed_stale_and_conflict_reasons():
    result = classify_hdrr_unknowns(
        [
            {"file_id": "pop", "subgenre": "", "raw_genre_label": "Pop Rap", "freshness": "fresh"},
            {"file_id": "bad", "subgenre": "", "raw_genre_label": "???", "freshness": "fresh"},
            {"file_id": "old", "subgenre": "", "raw_genre_label": "Wobblecore", "freshness": "stale"},
            {"file_id": "dup", "subgenre": "", "raw_genre_label": "Wobblecore", "conflict": True},
            {"file_id": "ok", "subgenre": "Rawstyle", "freshness": "fresh"},
        ]
    )
    assert result["counts"][UNKNOWN_OUT_OF_DOMAIN] == 1
    assert result["counts"][UNKNOWN_MALFORMED] == 1
    assert result["counts"][UNKNOWN_STALE] == 1
    assert result["counts"][UNKNOWN_CONFLICT] == 1
    # A resolved suggestion is not unknown and is not counted.
    assert result["unknown"] == 4
    assert result["considered"] == 5


def test_unknown_details_keep_raw_payload_and_freshness():
    payload = {"raw_genre_label": "Mystery Bass", "release_date": "2024-01-01"}
    result = classify_hdrr_unknowns(
        [
            {
                "file_id": "x",
                "artist": "Artist",
                "title": "Title",
                "subgenre": "",
                "freshness": "stale",
                "updated_utc": "2020-01-01T00:00:00Z",
                "raw_payload": payload,
            }
        ]
    )
    detail = result["details"][0]
    assert detail["raw_payload"] == payload
    assert detail["freshness"] == "stale"
    assert detail["updated_utc"] == "2020-01-01T00:00:00Z"


# ------------------------------------------------------------------------------------------------
# Parent decision explanation
# ------------------------------------------------------------------------------------------------

def _record(**overrides):
    record = {
        "file_id": "file-1",
        "artist": "Anderex",
        "title": "ACID TECH",
        "parent_genre": "Techno",
        "parent_confidence": "MEDIUM",
        "parent_provenance": ["catalogue:discogs"],
        "conflicts": [],
    }
    record.update(overrides)
    return record


def _hdrr(**overrides):
    suggestion = {
        "file_id": "file-1",
        "artifact": "rawstyle",
        "artist": "Anderex",
        "title": "ACID TECH",
        "subgenre": "Rawstyle",
        "confidence": "HIGH",
        "match": "isrc_exact",
        "recording_specific": True,
        "freshness": "fresh",
    }
    suggestion.update(overrides)
    return suggestion


def test_recording_specific_specialist_outranks_generic_catalogue_label():
    result = explain_parent_decision(_record(), _hdrr())
    assert result["proposed_parent"] == "Techno"
    assert result["specialist_outranks_generic"] is True
    assert result["decision_reason"] == REASON_HDRR_RECORDING
    specialist_evidence = [item for item in result["evidence"] if item["source"] == "hdrr"][0]
    assert specialist_evidence["recording_specific"] is True
    assert specialist_evidence["level"] == "HIGH"


def test_artist_only_specialist_does_not_outrank_generic_label():
    result = explain_parent_decision(
        _record(),
        _hdrr(confidence="MEDIUM", match="artist_only", recording_specific=False),
    )
    assert result["specialist_outranks_generic"] is False
    assert result["decision_reason"] == REASON_HDRR_ARTIST_ONLY


def test_manual_lock_prevents_specialist_outranking():
    result = explain_parent_decision(
        _record(manual_lock={"value": "Techno", "origin": "user"}),
        _hdrr(),
    )
    assert result["specialist_outranks_generic"] is False
    assert result["decision_reason"] == REASON_MANUAL_LOCK
    assert result["manual_lock"] == "Techno"


def test_durable_decision_is_reported_before_specialist_evidence():
    result = explain_parent_decision(
        _record(durable={"value": "Techno", "level": "HIGH"}),
        _hdrr(),
    )
    assert result["decision_reason"] == "durable_decision"
    assert result["durable_value"] == "Techno"


def test_explanation_never_emits_a_new_genre_value():
    result = explain_parent_decision(_record(parent_genre="House"), _hdrr())
    assert result["proposed_parent"] == "House"
    assert result["specialist"]["value"] == "Rawstyle"
    assert result["decision_reason"] in DECISION_REASONS


# ------------------------------------------------------------------------------------------------
# Report
# ------------------------------------------------------------------------------------------------

def test_report_counts_placeholders_and_lists_suggestions_without_parent():
    records = [
        {
            "file_id": "one",
            "parent_genre": "Techno",
            "fields": {"genre": {"resolved_value": "Techno", "sheet_value": "Techno"}},
        },
        {
            "file_id": "two",
            "parent_genre": "Hardstyle",
            "fields": {"genre": {"resolved_value": "Hardstyle", "sheet_value": "Unclassified"}},
        },
        {
            "file_id": "three",
            "parent_genre": "",
            "fields": {"genre": {"resolved_value": "", "sheet_value": ""}},
        },
    ]
    suggestions = [
        _hdrr(file_id="one"),
        _hdrr(file_id="three", match="artist_only", recording_specific=False),
        _hdrr(file_id="ghost"),
    ]
    report = build_genre_quality_report(records, suggestions)

    assert report["placeholder_counts"]["genre"] == 1
    assert report["parent_evidence_agreement"]["match"] == 1
    assert report["parent_evidence_agreement"]["conflict"] == 1
    assert report["suggestions_without_parent"]["count"] == 2
    assert report["suggestions_without_parent"]["file_ids"] == ["ghost", "three"]
    assert "not auto-routed" in report["suggestions_without_parent"]["note"]
    assert len(report["specialist_conflicts"]) == 1
    assert report["specialist_conflicts"][0]["file_id"] == "one"
    assert "write nothing" in report["note"]


def test_report_is_empty_safe():
    report = build_genre_quality_report([], [])
    assert report["tracks"] == 0
    assert report["suggestions"] == 0
    assert report["suggestions_without_parent"]["count"] == 0
    assert set(report["hdrr_unknown_breakdown"]["counts"]) >= {UNKNOWN_PRESENT_UNMAPPED}
