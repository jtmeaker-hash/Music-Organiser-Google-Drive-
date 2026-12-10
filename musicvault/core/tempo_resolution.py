"""v2.2.4 tempo resolution: separate a genuine half/double tempo question from every other cause.

The v2.2.3 audit could say "this value is suspicious", but it could not say **why**. A strong 160 BPM
acoustic measurement on a track whose only genre label was ``Pop`` was held as if the measurement
were doubtful, while a 78 BPM reading on a Hardstyle track was held without ever stating that the
open question is a halving. Those are different problems and they need different answers.

This module names one primary cause per measurement:

``weak_rhythmic_evidence``
    The detector itself is unreliable (low prominence, wide window spread, LOW confidence).
``half_double_ambiguity``
    The value is plausibly a half or double count and no evidence yet decides the octave.
``genre_assumption_conflict``
    The genre label and the measurement disagree, and the label is the weaker source.
``independent_source_disagreement``
    A real independent BPM source disagrees, with no 2x/0.5x explanation.
``variable_tempo``
    The measured tempo changes through the recording.
``rounding_only``
    The stored integer is not the rounding of its own raw measurement.
``analyzer_limitation``
    There is no usable measurement, or the analyzer that produced it is out of date.
``none``
    Nothing is wrong with the value.

Two rules decide every recommendation:

1. **A correction needs corroboration.** A half/double rewrite happens only when an independent
   source (or an embedded reference) reproduces the 2x/0.5x value. The genre band alone never
   rewrites a BPM, and there is no universal Hardstyle minimum.
2. **An unreliable genre label never invalidates a strong measurement.** A broad catalogue label
   (Pop, Dance, Club, Electronic) is not authoritative for tempo: it is reported as a
   ``genre_assumption_conflict`` and the measurement is preserved.

Every returned BPM is an ``int``. Raw measurements are never overwritten here; this module only
recommends.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

AMBIGUITY_NONE = "none"
AMBIGUITY_WEAK = "weak_rhythmic_evidence"
AMBIGUITY_HALF_DOUBLE = "half_double_ambiguity"
AMBIGUITY_GENRE_ASSUMPTION = "genre_assumption_conflict"
AMBIGUITY_SOURCE_DISAGREEMENT = "independent_source_disagreement"
AMBIGUITY_VARIABLE = "variable_tempo"
AMBIGUITY_ROUNDING = "rounding_only"
AMBIGUITY_ANALYZER = "analyzer_limitation"

AMBIGUITY_CLASSES = (
    AMBIGUITY_NONE,
    AMBIGUITY_WEAK,
    AMBIGUITY_HALF_DOUBLE,
    AMBIGUITY_GENRE_ASSUMPTION,
    AMBIGUITY_SOURCE_DISAGREEMENT,
    AMBIGUITY_VARIABLE,
    AMBIGUITY_ROUNDING,
    AMBIGUITY_ANALYZER,
)

# Classes that must stay in review: each one means the value is not yet trustworthy or not yet
# decided. ``genre_assumption_conflict`` is deliberately absent -- a wrong genre label never blocks a
# strong measurement.
REVIEW_CLASSES = (
    AMBIGUITY_WEAK,
    AMBIGUITY_HALF_DOUBLE,
    AMBIGUITY_SOURCE_DISAGREEMENT,
    AMBIGUITY_VARIABLE,
    AMBIGUITY_ROUNDING,
    AMBIGUITY_ANALYZER,
)

# Genre families whose band is too broad to judge a tempo. A hardstyle recording labelled only
# ``Dance`` must not be dragged toward a pop tempo, and a pop recording at 160 must not be halved.
NON_AUTHORITATIVE_FAMILIES = frozenset({"", "Unknown", "Pop"})

_WEAK_PROMINENCE = 0.12
_WEAK_SPREAD = 4.0
_VARIABLE_SPREAD = 6.0
_BAND_TOLERANCE = 15
_SLOW_SUSPECT = 110.0
_FAST_SUSPECT_ABOVE_MAX = 15
_OCTAVE_TOLERANCE = 1.5


def _float_or_none(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _int_or_none(value: Any) -> Optional[int]:
    number = _float_or_none(value)
    if number is None:
        return None
    return int(round(number))


def _band(genre: Any, subgenre: Any) -> Dict[str, Any]:
    # Imported lazily: tempo_audit imports this module, and the band table lives with the audit.
    from .tempo_audit import genre_tempo_expectation

    return genre_tempo_expectation(genre, subgenre)


def genre_authority(genre: Any, subgenre: Any, genre_origin: Any = "") -> Dict[str, Any]:
    """State whether the genre evidence may judge a tempo, and which family it resolves to."""
    band = _band(genre, subgenre)
    family = str(band.get("family") or "")
    origin = str(genre_origin or "")
    # A subgenre that resolves to a specialist family is authoritative even when the parent label is
    # broad (for example ``Dance`` + ``Rawstyle``).
    sub_band = _band("", subgenre) if str(subgenre or "").strip() else {"family": "", "judged": False}
    specialist = ""
    if str(subgenre or "").strip() and sub_band.get("judged") and sub_band.get("family") not in NON_AUTHORITATIVE_FAMILIES:
        specialist = str(sub_band.get("family"))
    effective = specialist or family
    authoritative = bool(
        effective
        and effective not in NON_AUTHORITATIVE_FAMILIES
        and (band.get("judged") or specialist)
    )
    return {
        "family": effective,
        "band_family": family,
        "authoritative": authoritative,
        "genre_used": authoritative,
        "origin": origin,
        "band": band if not specialist else dict(band, family=specialist),
        "label": str(subgenre or genre or "").strip(),
        "broad_label": family in NON_AUTHORITATIVE_FAMILIES or not family,
    }


def _independent_values(
    candidates: Sequence[Any], embedded: Any, primary_family: str
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for entry in candidates or []:
        if isinstance(entry, Mapping):
            family = str(entry.get("family") or "catalogue")
            value = _float_or_none(entry.get("bpm"))
        else:
            family = "catalogue"
            value = _float_or_none(entry)
        if value is None or family == primary_family:
            continue
        out.append({"family": family, "bpm": value, "source": "candidate"})
    embedded_value = _float_or_none(embedded)
    if embedded_value is not None:
        out.append({"family": "embedded_tag", "bpm": embedded_value, "source": "embedded_tag"})
    return out


def _corroboration(measurement: float, others: Sequence[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    double = [dict(item) for item in others if abs(measurement * 2.0 - float(item["bpm"])) <= _OCTAVE_TOLERANCE]
    half = [dict(item) for item in others if abs(measurement / 2.0 - float(item["bpm"])) <= _OCTAVE_TOLERANCE]
    return {"double": double, "half": half}


def _explained_octave(measurement: float, others: Sequence[Mapping[str, Any]]) -> bool:
    """True when a 2x or 0.5x relation to an independent value explains a disagreement."""
    for item in others:
        value = float(item["bpm"])
        if (
            abs(value * 2.0 - measurement) <= _OCTAVE_TOLERANCE
            or abs(value / 2.0 - measurement) <= _OCTAVE_TOLERANCE
        ):
            return True
    return False


def _is_10ms_quantized_tag_agreement(measurement: float, item: Mapping[str, Any]) -> bool:
    """True when an embedded DJ/WAV tag matches the exact 10ms beat-period bin of ``measurement``.

    Legacy WAV/DJ taggers quantize beat intervals to 10ms steps (e.g. 390ms -> 153.8 BPM for
    155 BPM, 350ms -> 171.4 BPM for 170 BPM). Strictly scoped to ``embedded_tag`` sources and
    exact 10ms period quantization so genuine catalogue or real tempo disagreements never pass.
    """
    if str(item.get("source") or "") != "embedded_tag" or measurement <= 0:
        return False
    tag_bpm = float(item["bpm"])
    if abs(tag_bpm - measurement) > 1.5:
        return False
    period_ms = round((60000.0 / measurement) / 10.0) * 10.0
    if period_ms <= 0:
        return False
    quantized_bpm = round(60000.0 / period_ms, 1)
    return abs(tag_bpm - quantized_bpm) <= 0.15


def _item_agrees(measurement: float, item: Mapping[str, Any]) -> bool:
    return (
        abs(float(item["bpm"]) - measurement) <= 1.0
        or _is_10ms_quantized_tag_agreement(measurement, item)
    )


def _agrees(measurement: float, others: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(item) for item in others if _item_agrees(measurement, item)]


def _round_or_none(value: float) -> int:
    return int(round(value))


def _analyse(measurement: Any, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    evidence = dict(evidence or {})
    raw = _float_or_none(measurement)
    authority = genre_authority(evidence.get("genre"), evidence.get("subgenre"), evidence.get("genre_origin"))
    band = dict(authority["band"])
    primary_family = str(evidence.get("primary_family") or "local_acoustic")
    others = _independent_values(evidence.get("candidate_values") or [], evidence.get("embedded_bpm"), primary_family)
    confidence = str(evidence.get("confidence") or "LOW").upper()
    prominence = _float_or_none(evidence.get("prominence"))
    spread = _float_or_none(evidence.get("window_spread"))
    raw_bpm = _float_or_none(evidence.get("raw_bpm"))
    classes: List[str] = []

    base = {
        "measurement": raw,
        "band": band,
        "genre_used": authority["genre_used"],
        "genre_family": authority["family"],
        "genre_label": authority["label"],
        "genre_origin": authority["origin"],
        "others": others,
        "classes": classes,
        "corroboration": {"double": [], "half": []},
        "agreement": [],
        "action": "review",
        "bpm": _int_or_none(raw),
        "explanation": "",
        "ambiguous_class": AMBIGUITY_NONE,
    }

    if raw is None:
        classes.append(AMBIGUITY_ANALYZER)
        base.update(
            action="review",
            bpm=None,
            ambiguous_class=AMBIGUITY_ANALYZER,
            explanation="no usable BPM measurement; nothing can be decided",
        )
        return base

    integer = _round_or_none(raw)
    corroboration = _corroboration(raw, others)
    agreement = _agrees(raw, others)

    analyser_current = evidence.get("analyser_current")
    octave_corrected = bool(evidence.get("octave_corrected"))
    is_octave_shift = bool(
        octave_corrected
        and raw_bpm is not None
        and (abs(raw_bpm * 2.0 - raw) <= 1.5 or abs(raw_bpm / 2.0 - raw) <= 1.5)
    )
    if analyser_current is False:
        classes.append(AMBIGUITY_ANALYZER)
    if raw_bpm is not None and _round_or_none(raw_bpm) != integer and not is_octave_shift:
        classes.append(AMBIGUITY_ROUNDING)
    weak = (
        (prominence is not None and prominence < _WEAK_PROMINENCE)
        or (confidence == "LOW" and spread is not None and spread > _WEAK_SPREAD)
    )
    if weak:
        classes.append(AMBIGUITY_WEAK)
    if spread is not None and spread >= _VARIABLE_SPREAD:
        classes.append(AMBIGUITY_VARIABLE)
    disagreeing = [item for item in others if not _item_agrees(raw, item)]
    source_disagreement = bool(disagreeing) and not agreement and not _explained_octave(raw, others)
    if source_disagreement:
        classes.append(AMBIGUITY_SOURCE_DISAGREEMENT)

    judged = bool(band.get("judged")) and bool(authority["authoritative"])
    band_min = int(band.get("min") or 0)
    band_max = int(band.get("max") or 0)
    sub_case = str(evidence.get("subgenre") or "").casefold()
    slow_suspect = judged and band_min >= 140 and raw < _SLOW_SUSPECT and sub_case != "slowtempo"
    fast_suspect = bool(judged and band_max) and (
        raw > band_max + _FAST_SUSPECT_ABOVE_MAX
        or (band_max <= 135 and raw > 140.0)
        or (band_max <= 190 and raw > 205.0)
    )
    # An octave shift from raw_bpm -> raw (e.g. acoustic 77 -> 154 on Country/Pop or unclassified)
    # requires either independent/tag corroboration or an authoritative fast-genre band covering
    # the shifted tempo; otherwise hold explicitly as half/double ambiguity rather than rounding.
    uncorroborated_octave_shift = bool(
        is_octave_shift
        and not agreement
        and not _explained_octave(raw, others)
        and not (judged and band_min and band_max and band_min <= raw <= band_max)
    )
    # A value that is far outside its band but whose octave lands inside it is an open octave
    # question, not a reason to distrust the measurement.
    octave_inside = False
    if judged and band_min and band_max:
        for candidate in (raw * 2.0, raw / 2.0):
            if band_min - _BAND_TOLERANCE <= candidate <= band_max + _BAND_TOLERANCE:
                octave_inside = True
                break
    if (
        uncorroborated_octave_shift
        or slow_suspect
        or (fast_suspect and not source_disagreement)
        or (octave_inside and not (band_min <= raw <= band_max))
    ):
        classes.append(AMBIGUITY_HALF_DOUBLE)

    outside_broad = (
        not judged
        and band.get("judged")
        and bool(band_min)
        and (raw < band_min - _BAND_TOLERANCE or raw > band_max + _BAND_TOLERANCE)
    )
    if outside_broad:
        classes.append(AMBIGUITY_GENRE_ASSUMPTION)

    base.update(
        corroboration={
            "double": [{"family": item["family"], "bpm": round(float(item["bpm"]), 2)} for item in corroboration["double"]],
            "half": [{"family": item["family"], "bpm": round(float(item["bpm"]), 2)} for item in corroboration["half"]],
        },
        agreement=[{"family": item["family"], "bpm": round(float(item["bpm"]), 2)} for item in agreement],
    )

    def finish(name: str, action: str, bpm: int, explanation: str) -> Dict[str, Any]:
        classes_final = [name] + [item for item in classes if item != name]
        base.update(
            ambiguous_class=name,
            classes=classes_final,
            action=action,
            bpm=int(bpm),
            explanation=explanation,
        )
        return base

    # 1. The stored integer is not the rounding of its own raw measurement.
    if AMBIGUITY_ROUNDING in classes:
        return finish(
            AMBIGUITY_ROUNDING,
            "review",
            _round_or_none(raw_bpm if raw_bpm is not None else raw),
            (
                f"stored BPM {integer} is not the integer rounding of the raw measurement {raw_bpm:g}; "
                f"{_round_or_none(raw_bpm)} is proposed for review, not written automatically"
            ),
        )

    # 2. The analyzer itself cannot be trusted for this field.
    if AMBIGUITY_ANALYZER in classes:
        return finish(
            AMBIGUITY_ANALYZER,
            "review",
            integer,
            "the acoustic measurement came from an analyzer version that no longer supports this field; "
            f"{integer} is preserved and a reanalysis is required",
        )

    # 3. Weak or variable evidence.
    if AMBIGUITY_WEAK in classes:
        return finish(
            AMBIGUITY_WEAK,
            "review",
            integer,
            "weak rhythmic evidence (low prominence, LOW confidence or high window spread); "
            "keep the integer value for review rather than rewriting it",
        )
    if AMBIGUITY_VARIABLE in classes:
        return finish(
            AMBIGUITY_VARIABLE,
            "review",
            integer,
            f"window tempo spread {spread:g} BPM suggests a variable-tempo track; {integer} is "
            "preserved for review rather than averaged or rewritten",
        )

    # 4. A real independent source disagrees and no octave relation explains it.
    if AMBIGUITY_SOURCE_DISAGREEMENT in classes:
        sample = ", ".join(f"{item['family']} {float(item['bpm']):g}" for item in disagreeing[:3])
        return finish(
            AMBIGUITY_SOURCE_DISAGREEMENT,
            "review",
            integer,
            f"independent BPM evidence disagrees ({sample}) without a 2x/0.5x explanation; "
            f"{integer} is preserved for review and no source is silently preferred",
        )

    # 5. A genuine octave question.
    if AMBIGUITY_HALF_DOUBLE in classes:
        if slow_suspect and corroboration["double"]:
            return finish(
                AMBIGUITY_HALF_DOUBLE,
                "correct_double",
                _round_or_none(raw * 2.0),
                "a slower reading is corroborated by an independent 2x measurement; "
                "the genre band alone did not trigger this correction",
            )
        if fast_suspect and corroboration["half"]:
            return finish(
                AMBIGUITY_HALF_DOUBLE,
                "correct_half",
                _round_or_none(raw / 2.0),
                "a fast reading is corroborated by an independent half-tempo measurement; "
                "the genre band alone did not trigger this correction",
            )
        if slow_suspect:
            inside = int(round(raw * 2.0))
            return finish(
                AMBIGUITY_HALF_DOUBLE,
                "review",
                integer,
                (
                    f"{integer} BPM is about half the {band['family']} band {band_min}-{band_max} and no "
                    f"independent source or embedded reference corroborates {inside} BPM; {integer} is "
                    "preserved for review, not forced or doubled"
                ),
            )
        if fast_suspect:
            inside = int(round(raw / 2.0))
            return finish(
                AMBIGUITY_HALF_DOUBLE,
                "review",
                integer,
                (
                    f"{integer} BPM is about double the {band['family']} band and no independent source "
                    f"corroborates {inside} BPM; {integer} is preserved for review, not forced or halved"
                ),
            )
        if uncorroborated_octave_shift:
            return finish(
                AMBIGUITY_HALF_DOUBLE,
                "review",
                integer,
                (
                    f"octave-shifted BPM {integer} from raw {raw_bpm:g} lacks independent or "
                    f"authoritative genre corroboration; held for review"
                ),
            )
        return finish(
            AMBIGUITY_HALF_DOUBLE,
            "review",
            integer,
            (
                f"{integer} BPM is octave-ambiguous against the {band['family']} band "
                f"{band_min}-{band_max} and no independent source decides the octave; "
                f"{integer} is preserved for review"
            ),
        )

    # 6. The genre label is wrong or too broad; the measurement is the stronger evidence.
    if AMBIGUITY_GENRE_ASSUMPTION in classes:
        label = authority["label"] or "the stored genre"
        return finish(
            AMBIGUITY_GENRE_ASSUMPTION,
            "keep",
            integer,
            (
                f"{integer} BPM sits outside the broad {label} band {band_min}-{band_max}; a strong "
                "acoustic measurement is preserved and the genre label is not treated as authoritative "
                "for tempo"
            ),
        )

    # 7. Nothing is wrong with the value.
    description = band["family"] if judged else "the stored evidence"
    return finish(
        AMBIGUITY_NONE,
        "keep",
        integer,
        f"{integer} BPM is consistent with {description}",
    )


def classify_tempo_ambiguity(measurement: Any, *, evidence: Optional[Mapping[str, Any]] = None) -> str:
    """Return the single primary ambiguity class for one measurement."""
    return str(_analyse(measurement, evidence or {})["ambiguous_class"])


def resolve_tempo(measurement: Any, *, evidence: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Recommend an integer BPM, with the reason it is (or is not) uncertain.

    The result always carries ``bpm`` (``int`` or ``None``), ``action`` in
    ``keep``/``review``/``correct_double``/``correct_half``, ``ambiguity_class``,
    ``ambiguity_classes``, ``explanation``, ``corroboration``, ``band`` and ``genre_used``.
    """
    result = _analyse(measurement, evidence or {})
    confidence = str((evidence or {}).get("confidence") or "LOW").upper()
    bpm = result["bpm"]
    return {
        "bpm": None if bpm is None else int(bpm),
        "action": str(result["action"]),
        "confidence": confidence,
        "explanation": str(result["explanation"]),
        "band": dict(result["band"]),
        "corroboration": dict(result["corroboration"]),
        "agreement": list(result["agreement"]),
        "ambiguity_class": str(result["ambiguous_class"]),
        "ambiguity_classes": list(result["classes"]),
        "genre_used": bool(result["genre_used"]),
        "genre_family": str(result["genre_family"]),
        "genre_label": str(result["genre_label"]),
        "genre_origin": str(result["genre_origin"]),
        "integer_bpm": bpm is None or isinstance(bpm, int),
    }


def tempo_resolution_lines(result: Mapping[str, Any]) -> List[str]:
    """One-line operator summary of a resolution."""
    bpm = result.get("bpm")
    value = "no measurement" if bpm is None else f"{int(bpm)} BPM"
    return [
        f"{value} -> {str(result.get('action') or 'review').upper()} "
        f"[{result.get('ambiguity_class') or AMBIGUITY_NONE}]",
        f"  {result.get('explanation') or ''}".rstrip(),
    ]
