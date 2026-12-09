"""v2.2.4 tempo resolution regressions.

The production investigation fixtures are Coone/Da Tweekaz/Hard Driver "Falling Angels" (150 vs 75),
The Streets & Chris Lorenzo "Take Me As I Am" (176 vs 88), Act of Rage "Let The Games Begin"
(proposed 78), Radical Redemption "Suck This" (proposed 79) and the Ghostbusters hardstyle remix
(160 held because of a Pop classification).

They are investigation fixtures, not verified reference BPMs. Each test states what the engine must
do with the evidence, and every returned BPM is checked to be an ``int``.
"""
from __future__ import annotations

import pytest

from musicvault.core.tempo_audit import recommend_integer_bpm, tempo_audit_summary
from musicvault.core.tempo_resolution import (
    AMBIGUITY_ANALYZER,
    AMBIGUITY_CLASSES,
    AMBIGUITY_GENRE_ASSUMPTION,
    AMBIGUITY_HALF_DOUBLE,
    AMBIGUITY_NONE,
    AMBIGUITY_ROUNDING,
    AMBIGUITY_SOURCE_DISAGREEMENT,
    AMBIGUITY_VARIABLE,
    AMBIGUITY_WEAK,
    classify_tempo_ambiguity,
    genre_authority,
    resolve_tempo,
)

STRONG = {"confidence": "HIGH", "prominence": 0.4, "window_spread": 0.5}


def _strong(**extra):
    evidence = dict(STRONG)
    evidence.update(extra)
    return evidence


# ------------------------------------------------------------------------------------------------
# The production investigation fixtures
# ------------------------------------------------------------------------------------------------


def test_falling_angels_150_with_a_75_half_reading_is_kept():
    result = resolve_tempo(
        150,
        evidence=_strong(
            genre="Hardstyle",
            candidate_values=[{"family": "getsongbpm", "bpm": 75.0}],
        ),
    )

    assert result["bpm"] == 150
    assert result["action"] == "keep"
    assert result["ambiguity_class"] == AMBIGUITY_NONE
    assert result["corroboration"]["half"][0]["bpm"] == 75.0


def test_take_me_as_i_am_176_with_an_88_half_reading_is_kept():
    result = resolve_tempo(
        176,
        evidence=_strong(
            genre="Drum & Bass",
            candidate_values=[{"family": "getsongbpm", "bpm": 88.0}],
        ),
    )

    assert result["bpm"] == 176
    assert result["action"] == "keep"
    assert result["ambiguity_class"] == AMBIGUITY_NONE


def test_let_the_games_begin_78_is_preserved_as_an_open_octave_question():
    result = resolve_tempo(78, evidence=_strong(genre="Hardstyle"))

    assert result["bpm"] == 78
    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_HALF_DOUBLE
    # The value is never doubled without corroboration.
    assert "doubled" in result["explanation"]
    assert "not forced" in result["explanation"]


def test_suck_this_79_is_preserved_as_an_open_octave_question():
    result = resolve_tempo(79, evidence=_strong(genre="Rawstyle"))

    assert result["bpm"] == 79
    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_HALF_DOUBLE


def test_a_ghostbusters_160_measurement_is_not_held_by_a_pop_label():
    result = resolve_tempo(160, evidence=_strong(genre="Pop"))

    assert result["bpm"] == 160
    assert result["action"] == "keep"
    assert result["ambiguity_class"] == AMBIGUITY_GENRE_ASSUMPTION
    assert result["genre_used"] is False
    assert "not treated as authoritative" in result["explanation"]


def test_the_same_160_is_kept_when_a_specialist_subgenre_outranks_the_broad_parent():
    evidence = _strong(genre="Dance/Club", subgenre="Rawstyle")
    authority = genre_authority("Dance/Club", "Rawstyle")

    assert authority["authoritative"] is True
    assert authority["family"] == "Rawstyle"

    result = resolve_tempo(160, evidence=evidence)
    assert result["bpm"] == 160
    assert result["action"] == "keep"
    assert result["genre_used"] is True


# ------------------------------------------------------------------------------------------------
# Every cause has its own class
# ------------------------------------------------------------------------------------------------


def test_rounding_difference_is_its_own_class():
    result = resolve_tempo(
        151,
        evidence=_strong(genre="Hardstyle", raw_bpm=155.4),
    )

    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_ROUNDING
    assert result["bpm"] == 155
    assert isinstance(result["bpm"], int)


def test_variable_tempo_is_its_own_class():
    result = resolve_tempo(
        152,
        evidence=_strong(genre="Hardstyle", window_spread=7.0),
    )

    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_VARIABLE
    assert result["bpm"] == 152


def test_weak_rhythmic_evidence_is_its_own_class():
    result = resolve_tempo(
        175,
        evidence={"genre": "Hardstyle", "confidence": "LOW", "prominence": 0.05},
    )

    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_WEAK
    assert result["bpm"] == 175


def test_independent_source_disagreement_never_prefers_a_source_silently():
    result = resolve_tempo(
        145,
        evidence=_strong(
            genre="House",
            candidate_values=[{"family": "getsongbpm", "bpm": 128.0}],
        ),
    )

    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_SOURCE_DISAGREEMENT
    assert result["bpm"] == 145
    assert "128" in result["explanation"]


def test_a_stale_analyzer_is_an_analyzer_limitation():
    result = resolve_tempo(
        174,
        evidence=_strong(genre="Drum & Bass", analyser_current=False),
    )

    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_ANALYZER
    assert result["bpm"] == 174


def test_a_missing_measurement_is_not_invented():
    result = resolve_tempo(None, evidence=_strong(genre="Hardstyle"))

    assert result["bpm"] is None
    assert result["action"] == "review"
    assert result["ambiguity_class"] == AMBIGUITY_ANALYZER


# ------------------------------------------------------------------------------------------------
# Genre is never allowed to pressure a value
# ------------------------------------------------------------------------------------------------


def test_an_unknown_genre_preserves_the_value_and_says_genre_was_not_used():
    result = resolve_tempo(142, evidence=_strong(genre="Unknown"))

    assert result["bpm"] == 142
    assert result["action"] == "keep"
    assert result["genre_used"] is False
    assert result["ambiguity_class"] == AMBIGUITY_NONE


@pytest.mark.parametrize("bpm", [148, 152, 157, 163, 172])
def test_values_are_never_snapped_to_a_common_genre_tempo(bpm):
    result = resolve_tempo(bpm, evidence=_strong(genre="Hardstyle"))

    assert result["bpm"] == bpm
    assert result["action"] == "keep"


def test_a_low_value_is_only_doubled_with_independent_corroboration():
    without = resolve_tempo(80, evidence=_strong(genre="Hardstyle"))
    with_evidence = resolve_tempo(
        80,
        evidence=_strong(
            genre="Hardstyle",
            candidate_values=[{"family": "getsongbpm", "bpm": 160.0}],
        ),
    )

    assert without["action"] == "review"
    assert without["bpm"] == 80
    assert with_evidence["action"] == "correct_double"
    assert with_evidence["bpm"] == 160


def test_a_fast_value_is_only_halved_with_independent_corroboration():
    without = resolve_tempo(150, evidence=_strong(genre="House"))
    with_evidence = resolve_tempo(
        150,
        evidence=_strong(
            genre="House",
            candidate_values=[{"family": "musicbrainz", "bpm": 75.0}],
        ),
    )

    assert without["action"] == "review"
    assert without["bpm"] == 150
    assert with_evidence["action"] == "correct_half"
    assert with_evidence["bpm"] == 75


# ------------------------------------------------------------------------------------------------
# Public shape and plumbing
# ------------------------------------------------------------------------------------------------


def test_classify_tempo_ambiguity_returns_one_known_class():
    name = classify_tempo_ambiguity(78, evidence=_strong(genre="Hardstyle"))

    assert isinstance(name, str)
    assert name in AMBIGUITY_CLASSES
    assert name == AMBIGUITY_HALF_DOUBLE


@pytest.mark.parametrize(
    "value,evidence",
    [
        (150, _strong(genre="Hardstyle")),
        (80, _strong(genre="Hardstyle")),
        (151, _strong(genre="Hardstyle", raw_bpm=155.4)),
        (176, _strong(genre="Drum & Bass", candidate_values=[{"family": "x", "bpm": 88}])),
        (None, _strong(genre="Pop")),
    ],
)
def test_every_resolution_is_an_integer_or_none(value, evidence):
    result = resolve_tempo(value, evidence=evidence)

    assert result["bpm"] is None or isinstance(result["bpm"], int)
    assert result["integer_bpm"] is True


def test_recommendation_and_resolution_agree():
    evidence = _strong(
        genre="Hardstyle",
        candidate_values=[{"family": "getsongbpm", "bpm": 160.0}],
    )

    recommendation = recommend_integer_bpm(80, evidence=evidence)
    resolution = resolve_tempo(80, evidence=evidence)

    assert recommendation["action"] == resolution["action"] == "correct_double"
    assert recommendation["bpm"] == resolution["bpm"] == 160
    assert recommendation["ambiguity_class"] == AMBIGUITY_HALF_DOUBLE


def test_the_summary_carries_the_ambiguity_classes():
    summary = tempo_audit_summary(
        {"ambiguity_classes": {AMBIGUITY_HALF_DOUBLE: 3, AMBIGUITY_NONE: 7}, "verdicts": {}}
    )

    assert summary["ambiguity_classes"] == {AMBIGUITY_HALF_DOUBLE: 3, AMBIGUITY_NONE: 7}
    assert summary["read_only"] is True
