"""Canonical 24-value Camelot musical-key vocabulary (v2.2.0).

The Camelot wheel has twelve numbers and two modes per number, so the complete editable vocabulary
is exactly 24 values (``1A``..``12B``). Every surface that displays, accepts or validates a key in
MusicVault uses this module so a dropdown, a Sheet cell, a manual override and an acoustic result
can never disagree about what a valid key is.

Camelot is a *display and mixing* notation. Converting to a canonical Camelot value is not evidence
that the key is correct; confidence, provenance and conflict handling live in the key recovery
engine.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from .matcher import is_valid_camelot, normalize_key_to_camelot

CAMELOT_NUMBERS: Tuple[int, ...] = tuple(range(1, 13))

# Wheel order: number first, minor (A) then major (B). This is the order the 24-value dropdown shows.
CAMELOT_KEYS: Tuple[str, ...] = tuple(
    f"{number}{mode}" for number in CAMELOT_NUMBERS for mode in ("A", "B")
)

# The editable dropdown value set. Exactly 24 entries; never generated per call.
CAMELOT_DROPDOWN_VALUES: List[str] = list(CAMELOT_KEYS)

_PITCH_CLASSES: Tuple[str, ...] = (
    "C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B",
)

# Pitch class of each Camelot key (A = minor, B = major). The inverse tables are built once so a
# musical key and a Camelot key always map to the same pitch class.
_CAMELOT_MINOR_PC: Dict[int, int] = {
    1: 8, 2: 3, 3: 10, 4: 5, 5: 0, 6: 7, 7: 2, 8: 9, 9: 4, 10: 11, 11: 6, 12: 1,
}
_CAMELOT_MAJOR_PC: Dict[int, int] = {
    1: 11, 2: 6, 3: 1, 4: 8, 5: 3, 6: 10, 7: 5, 8: 0, 9: 7, 10: 2, 11: 9, 12: 4,
}

_KEY_TO_PC: Dict[str, int] = {
    **{f"{number}A": pc for number, pc in _CAMELOT_MINOR_PC.items()},
    **{f"{number}B": pc for number, pc in _CAMELOT_MAJOR_PC.items()},
}

CONFIDENCE_RANK: Dict[str, int] = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}

RELATION_EXACT = "exact"
RELATION_RELATIVE = "relative_major_minor"
RELATION_PARALLEL = "parallel_major_minor"
RELATION_FIFTH = "adjacent_fifth"
RELATION_OTHER = "other"
RELATIONS = (
    RELATION_EXACT,
    RELATION_RELATIVE,
    RELATION_PARALLEL,
    RELATION_FIFTH,
    RELATION_OTHER,
)


def canonical_camelot(value: Any) -> str:
    """Return a valid ``1A``..``12B`` label, or ``""`` when the value is not a usable key.

    Accepts Camelot (``8a``, ``08A``), OpenKey (``1m``/``1d``) and musical notation (``A minor``,
    ``F# major``) through the existing matcher. It never guesses: an unreadable value is empty.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    normalized = normalize_key_to_camelot(text)
    if not normalized:
        return ""
    normalized = normalized.strip().upper()
    if not is_valid_camelot(normalized):
        return ""
    return normalized


def is_canonical_camelot(value: Any) -> bool:
    """True only for an already-canonical value in the 24-value set."""
    return str(value or "").strip().upper() in CAMELOT_KEYS


def camelot_to_musical(value: Any) -> str:
    """Human-readable key for a Camelot value (``8A`` -> ``A minor``); empty when invalid."""
    cam = canonical_camelot(value)
    if not cam:
        return ""
    pc = _KEY_TO_PC[cam]
    return f"{_PITCH_CLASSES[pc]} {'minor' if cam.endswith('A') else 'major'}"


def camelot_pitch_class(value: Any) -> Optional[int]:
    """Tonic pitch class (0=C) for a Camelot value, or ``None`` when invalid."""
    cam = canonical_camelot(value)
    return _KEY_TO_PC.get(cam) if cam else None


def camelot_relation(predicted: Any, expected: Any) -> str:
    """Classify a key difference by the error pattern that matters for review.

    * ``relative_major_minor``: same Camelot number, other mode (8A vs 8B) - the classic ambiguity.
    * ``parallel_major_minor``: same tonic, other mode.
    * ``adjacent_fifth``: neighbouring Camelot number (a fourth/fifth misread).
    * ``other``: a genuinely different key.
    """
    pred = canonical_camelot(predicted)
    exp = canonical_camelot(expected)
    if not pred or not exp:
        return RELATION_OTHER
    if pred == exp:
        return RELATION_EXACT
    if pred[:-1] == exp[:-1]:
        return RELATION_RELATIVE
    if _KEY_TO_PC[pred] == _KEY_TO_PC[exp]:
        return RELATION_PARALLEL
    pred_number = int(pred[:-1])
    exp_number = int(exp[:-1])
    distance = min(abs(pred_number - exp_number), 12 - abs(pred_number - exp_number))
    if distance == 1:
        return RELATION_FIFTH
    return RELATION_OTHER


def keys_conflict(first: Any, second: Any) -> bool:
    """True when two usable keys differ materially (not an exact match).

    A relative major/minor pair is a real disagreement for verification purposes even though it is a
    common acoustic ambiguity: modules must report it, never silently pick one.
    """
    a = canonical_camelot(first)
    b = canonical_camelot(second)
    return bool(a and b and a != b)


def stronger_confidence(first: Any, second: Any) -> str:
    """Return the stronger of two confidence labels (LOW < MEDIUM < HIGH)."""
    a = str(first or "LOW").strip().upper()
    b = str(second or "LOW").strip().upper()
    return a if CONFIDENCE_RANK.get(a, 1) >= CONFIDENCE_RANK.get(b, 1) else b


def normalize_key_list(values: Iterable[Any]) -> List[str]:
    """Canonicalise and de-duplicate keys while preserving the 24-value wheel order."""
    found = {canonical_camelot(v) for v in values}
    return [key for key in CAMELOT_KEYS if key in found]
