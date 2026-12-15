"""Catalogue-first BPM and key authority (v2.2.5, Workstream B).

Production finding (v2.2.4): the resolver ranked providers globally, so a weak acoustic reading
could outrank a strong recording-specific catalogue value, and 725 of 730 proposed Sheet writes
repeated a value the database already held. Two reference cases define the contract:

* *Saving Light (Hixxy Remix)* -- catalogue 170 BPM / E minor (9A); acoustic 170 BPM / 10B. The
  catalogue key must be retained: a single low-confidence acoustic reading cannot overwrite
  stronger recording-specific evidence.
* *Nightcraft -- Wait For You* -- catalogue 159 BPM / A minor (8A); acoustic 250 BPM with weak
  rhythmic evidence and genre-conditioned bias. 250 is not a half or double of 159, so this is a
  genuine disagreement, not a tempo-fold artefact, and it stays in review.

This module resolves one field at a time from *observations*, never from a global provider order:

1. Only observations that match the exact recording (ISRC/MBID, or exact artist + title + version
   with duration corroboration) can resolve a value.
2. Independence is counted by dataset origin, not by provider label. Two labels that may share one
   dataset are one origin.
3. A single origin resolves at MEDIUM at best. HIGH needs two independent origins that agree, or one
   origin with a verified recording identifier.
4. A disagreement is a conflict unless a safe half/double relation explains it. Genre tempo ranges
   are hints for that decision and never fabricate a value.
5. BPM is an integer and keys are Camelot. A key comparison is Camelot-aware.

The module is pure: no database read, no network call, no write.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .matcher import normalize_key_to_camelot
from .rules import is_valid_bpm

CATALOGUE_AUTHORITY_VERSION = "v2.2.5_catalogue_authority"

STATE_RESOLVED = "resolved"
STATE_CONFLICT = "conflict"
STATE_UNRESOLVED = "unresolved"

LEVEL_HIGH = "HIGH"
LEVEL_MEDIUM = "MEDIUM"
LEVEL_LOW = "LOW"

_LEVEL_RANK = {"": 0, LEVEL_LOW: 1, LEVEL_MEDIUM: 2, LEVEL_HIGH: 3}

# Dataset origins. Families in one group may share the same underlying dataset, so they are never
# counted as independent corroboration of each other. A family absent from this map is its own
# origin, which is the conservative choice for a new adapter.
ORIGIN_GROUPS: Dict[str, str] = {
    "musicbrainz": "musicbrainz",
    "discogs": "discogs",
    "hdrr": "hdrr",
    "audiometa": "audiometa",
    "sonovault": "sonovault",
    "acousticbrainz": "acousticbrainz",
    "beatport": "beatport",
    # BeatStats re-publishes Beatport track data, so it shares the Beatport origin.
    "beatstats": "beatport",
    # TuneBat BPM/key values come from Spotify estimation; SongData and Spotify itself are the
    # same upstream dataset, so they are never counted as independent corroboration.
    "tunebat": "aggregator_bpm",
    "getsongbpm": "aggregator_bpm",
    "songbpm": "aggregator_bpm",
    "songdata": "aggregator_bpm",
    "spotify": "aggregator_bpm",
    "wikidata": "wikidata",
    "local_acoustic": "local_acoustic",
    "embedded": "embedded",
    "embedded_tag": "embedded",
    "local_tag": "embedded",
    "artist_rule": "artist_rule",
    "user": "manual",
    "manual": "manual",
}

# Provider permission register. A provider is usable only when its permission is confirmed. Beatport
# and TuneBat have no confirmed permission, so their adapters stay disabled. GetSongBPM is usable
# only when the operator configured a key and cleared its terms.
PERMISSION_CONFIRMED = "confirmed"
PERMISSION_OPERATOR_CONFIGURED = "operator_configured"
PERMISSION_UNCONFIRMED = "unconfirmed"
PERMISSION_RESTRICTED = "restricted"

PROVIDER_PERMISSIONS: Dict[str, Dict[str, Any]] = {
    "beatport": {
        "status": PERMISSION_UNCONFIRMED,
        "fields": ["bpm", "key"],
        "authentication": "partner API only; no public BPM/key endpoint",
        "retention": "not confirmed",
        "scraping": "not permitted",
        "enabled": False,
    },
    "tunebat": {
        "status": PERMISSION_UNCONFIRMED,
        "fields": ["bpm", "key"],
        "authentication": "no documented public API",
        "retention": "not confirmed",
        "scraping": "not permitted",
        "enabled": False,
    },
    "getsongbpm": {
        "status": PERMISSION_OPERATOR_CONFIGURED,
        "fields": ["bpm", "key"],
        "authentication": "API key",
        "retention": "operator must confirm the terms before enabling",
        "scraping": "not permitted",
        "enabled": False,
    },
}

# Title version tokens. "Original Mix" and no version are the same recording version.
_VERSION_TOKENS = {
    "original mix": "original",
    "original": "original",
    "extended mix": "extended",
    "extended": "extended",
    "radio edit": "radio",
    "radio": "radio",
    "club mix": "club",
    "instrumental": "instrumental",
    "acapella": "acapella",
    "remix": "remix",
    "bootleg": "bootleg",
    "mashup": "mashup",
    "vip": "vip",
    "edit": "edit",
    "dub": "dub",
}
_VERSION_PATTERN = re.compile(r"[\(\[]([^\)\]]+)[\)\]]")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_text(value: Any) -> str:
    """Lower-case, accent-free, punctuation-free text used for identity comparison."""
    import unicodedata

    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return _NON_ALNUM.sub(" ", text.casefold()).strip()


def normalize_artist_title(artist: Any, title: Any) -> Tuple[str, str]:
    """Normalise an artist/title pair for exact recording matching."""
    return normalize_text(artist), normalize_text(title)


def version_signature(title: Any) -> Dict[str, Any]:
    """Split a title into its base name and its version tokens.

    ``Saving Light (Hixxy Remix)`` -> base ``saving light``, tokens ``{remix, hixxy}``. A bare title
    and an explicit ``Original Mix`` share the token ``original``.
    """
    raw = str(title or "")
    tokens: List[str] = []
    for match in _VERSION_PATTERN.findall(raw):
        phrase = normalize_text(match)
        if phrase in _VERSION_TOKENS:
            tokens.append(_VERSION_TOKENS[phrase])
            continue
        for word in phrase.split():
            tokens.append(_VERSION_TOKENS.get(word, word))
    base = _VERSION_PATTERN.sub(" ", raw)
    base_norm = normalize_text(base)
    if not tokens:
        tokens = ["original"]
    return {"base": base_norm, "tokens": sorted(set(tokens))}


def versions_match(left: Any, right: Any) -> bool:
    """Exact remix/version matching: same base title and the same version tokens."""
    a = version_signature(left)
    b = version_signature(right)
    return bool(a["base"]) and a["base"] == b["base"] and a["tokens"] == b["tokens"]


def duration_corroborates(
    left: Any, right: Any, *, tolerance_seconds: float = 3.0
) -> Optional[bool]:
    """Duration corroboration without requiring exact equality.

    Returns ``None`` when either duration is unknown, so an unknown duration never counts as
    agreement or as disagreement.
    """
    try:
        a = float(left)
        b = float(right)
    except (TypeError, ValueError):
        return None
    if a <= 0 or b <= 0:
        return None
    return abs(a - b) <= float(tolerance_seconds)


def recording_identity(
    *,
    artist: Any = "",
    title: Any = "",
    isrc: Any = "",
    mbid: Any = "",
    duration: Any = None,
    release_duration: Any = None,
    exact_match: bool = False,
) -> Dict[str, Any]:
    """Assess recording identity for one observation.

    A verified identifier (ISRC or MBID) is HIGH. An exact artist/title/version match corroborated by
    duration is MEDIUM. A documented exact artist/title/version match from an accepted track-specific
    source (``exact_match=True``) is also MEDIUM, never HIGH. Anything else is LOW.
    """
    isrc_text = str(isrc or "").strip().upper()
    mbid_text = str(mbid or "").strip().lower()
    artist_norm, title_norm = normalize_artist_title(artist, title)
    corroboration = duration_corroborates(duration, release_duration)
    if isrc_text or mbid_text:
        level = LEVEL_HIGH
        reason = "verified_recording_identifier"
    elif artist_norm and title_norm and corroboration is True:
        level = LEVEL_MEDIUM
        reason = "exact_artist_title_version_with_duration"
    elif artist_norm and title_norm and exact_match:
        level = LEVEL_MEDIUM
        reason = "exact_artist_title_version_match"
    elif artist_norm and title_norm:
        level = LEVEL_LOW
        reason = "artist_title_without_duration_corroboration"
    else:
        level = LEVEL_LOW
        reason = "no_recording_identity"
    return {
        "level": level,
        "reason": reason,
        "artist": artist_norm,
        "title": title_norm,
        "version": version_signature(title),
        "isrc": isrc_text,
        "mbid": mbid_text,
        "duration_corroborated": corroboration,
        "verified": level in (LEVEL_HIGH, LEVEL_MEDIUM),
    }


def origin_of(family: Any) -> str:
    name = str(family or "").strip().lower()
    return ORIGIN_GROUPS.get(name, name or "unknown")


def independent_origins(families: Iterable[Any]) -> List[str]:
    """Distinct dataset origins behind a set of provider families."""
    return sorted({origin_of(family) for family in families if str(family or "").strip()})


def provider_enabled(family: Any, *, config: Any = None) -> bool:
    """Whether a provider may be used for BPM/key under its confirmed permission."""
    name = str(family or "").strip().lower()
    permission = PROVIDER_PERMISSIONS.get(name)
    if permission is None:
        return True
    if permission.get("status") == PERMISSION_CONFIRMED:
        return True
    if permission.get("status") == PERMISSION_OPERATOR_CONFIGURED and config is not None:
        cleared = False
        getter = getattr(config, "terms_cleared_providers", None)
        if isinstance(getter, (list, tuple, set)):
            cleared = name in {str(item).lower() for item in getter}
        key_getter = getattr(config, "getsongbpm_api_key", None)
        has_key = bool(key_getter) if isinstance(key_getter, str) else False
        return bool(cleared and has_key)
    return False


def permission_report(config: Any = None) -> Dict[str, Any]:
    """Provider permission and capability report for the release notes."""
    rows = {}
    for name, permission in sorted(PROVIDER_PERMISSIONS.items()):
        rows[name] = {
            **permission,
            "enabled_now": provider_enabled(name, config=config),
        }
    return {
        "version": CATALOGUE_AUTHORITY_VERSION,
        "providers": rows,
        "note": (
            "A provider without confirmed permission stays disabled. Scraping is never used, and "
            "restricted data is never persisted."
        ),
    }


def _bpm_int(value: Any) -> Optional[int]:
    if not is_valid_bpm(value):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _key_camelot(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    camelot = normalize_key_to_camelot(text)
    return camelot or ""


def _values_agree(field: str, left: Any, right: Any, *, bpm_tolerance: int = 1) -> bool:
    if field == "bpm":
        a, b = _bpm_int(left), _bpm_int(right)
        if a is None or b is None:
            return False
        return abs(a - b) <= int(bpm_tolerance)
    a, b = _key_camelot(left), _key_camelot(right)
    return bool(a) and a == b


def tempo_relation(left: Any, right: Any, *, tolerance: float = 1.5) -> str:
    """Classify a tempo pair as ``same``, ``half``, ``double`` or ``unrelated``."""
    a, b = _bpm_int(left), _bpm_int(right)
    if a is None or b is None:
        return "unrelated"
    if abs(a - b) <= 1:
        return "same"
    if abs(a * 2 - b) <= tolerance:
        return "half"
    if abs(a / 2 - b) <= tolerance:
        return "double"
    return "unrelated"


def _genre_range(genre: Any, subgenre: Any = "") -> Optional[Tuple[float, float]]:
    """A tempo hint for one genre. A hint never creates or rejects a value on its own."""
    from .genre import canonical_genre

    parent = canonical_genre(genre) or str(genre or "").strip()
    if parent in ("Hardstyle", "Hardcore", "Happy Hardcore"):
        # Hardstyle normally sits at 150 BPM or higher, but slow-tempo and hybrid tracks exist.
        return (140.0, 200.0)
    if parent == "Techno":
        return (120.0, 160.0)
    if parent == "House":
        return (110.0, 135.0)
    if parent == "Drum & Bass":
        return (160.0, 185.0)
    if parent == "Trance":
        return (125.0, 150.0)
    return None


def _in_range(value: Any, bounds: Optional[Tuple[float, float]]) -> Optional[bool]:
    bpm = _bpm_int(value)
    if bpm is None or bounds is None:
        return None
    return bounds[0] <= bpm <= bounds[1]


def _observation(
    family: Any,
    field: str,
    value: Any,
    *,
    confidence: Any = "",
    identity: Optional[Mapping[str, Any]] = None,
    url: Any = "",
    artist_derived: bool = False,
) -> Optional[Dict[str, Any]]:
    name = str(field or "").strip().lower()
    if name == "bpm":
        normalized = _bpm_int(value)
        if normalized is None:
            return None
        stored: Any = normalized
    elif name == "key":
        normalized = _key_camelot(value)
        if not normalized:
            return None
        stored = normalized
    else:
        return None
    identity = dict(identity or {})
    return {
        "family": str(family or "").strip().lower() or "unknown",
        "origin": origin_of(family),
        "field": name,
        "value": stored,
        "confidence": str(confidence or "").strip().upper(),
        "identity_level": str(identity.get("level") or LEVEL_LOW).upper(),
        "identity_verified": bool(identity.get("verified")),
        "artist_derived": bool(artist_derived),
        "url": str(url or ""),
    }


def resolve_field(
    field: str,
    observations: Sequence[Mapping[str, Any]],
    *,
    genre: Any = "",
    subgenre: Any = "",
    identity: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve one BPM or key field from recording-specific observations.

    ``observations`` are mappings with ``family``, ``value`` and optional ``confidence``, ``url``,
    ``artist_derived`` and ``identity``. Observations without a verified recording identity are
    recorded as rejected evidence and never resolve the field.
    """
    name = str(field or "").strip().lower()
    base_identity = dict(identity or {})
    accepted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for raw in observations or []:
        obs_identity = raw.get("identity") if isinstance(raw.get("identity"), Mapping) else base_identity
        entry = _observation(
            raw.get("family"),
            name,
            raw.get("value"),
            confidence=raw.get("confidence"),
            identity=obs_identity,
            url=raw.get("url"),
            artist_derived=bool(raw.get("artist_derived")),
        )
        if entry is None:
            rejected.append({"family": str(raw.get("family") or ""), "reason": "invalid_value"})
            continue
        if entry["artist_derived"]:
            rejected.append({**entry, "reason": "artist_derived_not_recording_specific"})
            continue
        if not entry["identity_verified"]:
            rejected.append({**entry, "reason": "recording_identity_not_verified"})
            continue
        accepted.append(entry)

    if not accepted:
        return {
            "field": name,
            "value": "",
            "confidence": "",
            "state": STATE_UNRESOLVED,
            "provenance": [],
            "independent_origins": 0,
            "sources": [],
            "rejected": rejected,
            "conflicts": [],
            "tempo_relation": "unrelated",
            "review_required": False,
            "reason": "no_recording_specific_evidence",
        }

    # Group by origin. One origin contributes one vote, at its strongest level.
    by_origin: Dict[str, List[Dict[str, Any]]] = {}
    for entry in accepted:
        by_origin.setdefault(entry["origin"], []).append(entry)

    votes: List[Dict[str, Any]] = []
    origin_conflicts: List[Dict[str, Any]] = []
    for origin, entries in sorted(by_origin.items()):
        strongest = max(entries, key=lambda item: _LEVEL_RANK.get(item["confidence"], 0))
        distinct_agree = all(_values_agree(name, entries[0]["value"], item["value"]) for item in entries[1:])
        if not distinct_agree:
            origin_conflicts.append(
                {
                    "origin": origin,
                    "families": sorted({item["family"] for item in entries}),
                    "values": sorted({str(item["value"]) for item in entries}),
                    "urls": sorted({item["url"] for item in entries if item["url"]}),
                    "reason": "conflicting_values_within_same_origin",
                }
            )
        votes.append(
            {
                "origin": origin,
                "value": strongest["value"],
                "confidence": strongest["confidence"],
                "families": sorted({item["family"] for item in entries}),
                "urls": sorted({item["url"] for item in entries if item["url"]}),
                "origin_conflict": not distinct_agree,
            }
        )

    if origin_conflicts:
        # Two pages from one upstream dataset that disagree are a real conflict, not an arbitrary
        # first-page win. Multiple plausible associations stay held until an independent source resolves.
        return {
            "field": name,
            "value": "",
            "confidence": "",
            "state": STATE_CONFLICT,
            "provenance": [],
            "independent_origins": 0,
            "origins": [],
            "sources": [],
            "rejected": rejected,
            "conflicts": origin_conflicts,
            "disagreements": origin_conflicts,
            "tempo_relation": "unrelated",
            "review_required": True,
            "reason": "conflicting_values_within_same_origin",
            "genre_range": list(_genre_range(genre, subgenre) or []),
        }

    # Pick the value with the most independent origins; ties go to the stronger identity level.
    def support(value: Any) -> List[Dict[str, Any]]:
        return [vote for vote in votes if _values_agree(name, vote["value"], value)]

    ranked = sorted(
        votes,
        key=lambda vote: (
            len(support(vote["value"])),
            _LEVEL_RANK.get(vote["confidence"], 0),
        ),
        reverse=True,
    )
    winner = ranked[0]
    agreeing = support(winner["value"])
    agreeing_origins = {vote["origin"] for vote in agreeing}
    disagreeing = [vote for vote in votes if vote["origin"] not in agreeing_origins]

    relation = "unrelated"
    if name == "bpm" and disagreeing:
        relations = {tempo_relation(winner["value"], vote["value"]) for vote in disagreeing}
        if relations == {"half"} or relations == {"double"}:
            relation = relations.pop()
            bounds = _genre_range(genre, subgenre)
            winner_in = _in_range(winner["value"], bounds)
            # Keep the value that fits the genre hint when exactly one side fits. The hint never
            # invents a value; it only chooses between two measured ones.
            if winner_in is False:
                alternative = disagreeing[0]
                if _in_range(alternative["value"], bounds) is True:
                    winner, agreeing, disagreeing = alternative, [alternative], [winner]
                    relation = "double" if relation == "half" else "half"

    origins = len(agreeing)
    strongest_level = max((vote["confidence"] for vote in agreeing), key=lambda v: _LEVEL_RANK.get(v, 0), default="")
    verified_identifier = any(
        entry["identity_level"] == LEVEL_HIGH for entry in accepted if _values_agree(name, entry["value"], winner["value"])
    )
    if origins >= 2:
        confidence = LEVEL_HIGH
    elif verified_identifier and _LEVEL_RANK.get(strongest_level, 0) >= _LEVEL_RANK[LEVEL_MEDIUM]:
        confidence = LEVEL_HIGH if strongest_level == LEVEL_HIGH else LEVEL_MEDIUM
    else:
        confidence = LEVEL_MEDIUM if strongest_level in (LEVEL_HIGH, LEVEL_MEDIUM) else LEVEL_LOW

    conflicts = []
    disagreements = []
    review_required = False
    state = STATE_RESOLVED
    if disagreeing and relation == "unrelated":
        # A LOW-confidence reading that disagrees with strong recording-specific evidence is
        # recorded, but it does not veto the stronger value (the Saving Light key case). Any
        # stronger disagreement is a genuine conflict and stays reviewable.
        weak_only = all(vote["confidence"] == LEVEL_LOW for vote in disagreeing)
        strong_winner = confidence in (LEVEL_HIGH, LEVEL_MEDIUM) and winner["origin"] != "local_acoustic"
        rows = [
            {
                "origin": vote["origin"],
                "value": vote["value"],
                "confidence": vote["confidence"],
                "families": vote["families"],
            }
            for vote in disagreeing
        ]
        if weak_only and strong_winner:
            disagreements = rows
        else:
            state = STATE_CONFLICT
            review_required = True
            conflicts = rows
    if confidence == LEVEL_LOW:
        state = STATE_UNRESOLVED
        review_required = True

    reason = "independent_origins_agree" if origins >= 2 else (
        "single_origin_recording_specific" if state == STATE_RESOLVED else "evidence_insufficient_or_disputed"
    )
    if relation in ("half", "double"):
        reason = f"tempo_fold_{relation}_resolved"

    return {
        "field": name,
        "value": str(winner["value"]),
        "confidence": confidence,
        "state": state,
        "provenance": sorted({family for vote in agreeing for family in vote["families"]}),
        "independent_origins": origins,
        "origins": [vote["origin"] for vote in agreeing],
        "sources": [
            {
                "family": family,
                "origin": vote["origin"],
                "value": vote["value"],
                "confidence": vote["confidence"],
                "urls": vote["urls"],
            }
            for vote in agreeing
            for family in vote["families"]
        ],
        "rejected": rejected,
        "conflicts": conflicts,
        "disagreements": disagreements,
        "tempo_relation": relation,
        "review_required": review_required,
        "reason": reason,
        "genre_range": list(_genre_range(genre, subgenre) or []),
    }


def resolve_tempo_and_key(
    observations: Sequence[Mapping[str, Any]],
    *,
    genre: Any = "",
    subgenre: Any = "",
    identity: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve BPM and key independently, so one field never blocks the other."""
    bpm = resolve_field("bpm", observations, genre=genre, subgenre=subgenre, identity=identity)
    key = resolve_field("key", observations, genre=genre, subgenre=subgenre, identity=identity)
    return {
        "version": CATALOGUE_AUTHORITY_VERSION,
        "bpm": bpm,
        "key": key,
        "resolved_fields": [name for name, entry in (("bpm", bpm), ("key", key)) if entry["state"] == STATE_RESOLVED],
        "review_fields": [name for name, entry in (("bpm", bpm), ("key", key)) if entry["review_required"]],
        "note": (
            "Each field is resolved on its own recording-specific evidence. A conflict in one field "
            "never blocks the other."
        ),
    }


def reference_cases() -> Dict[str, Any]:
    """The mandatory regression references, expressed as data (no title-specific production code)."""
    saving_light_identity = recording_identity(
        artist="Darren Styles", title="Saving Light (Hixxy Remix)", duration=215, release_duration=216
    )
    nightcraft_identity = recording_identity(
        artist="Nightcraft", title="Wait For You", duration=198, release_duration=199
    )
    return {
        "saving_light_hixxy_remix": {
            "identity": saving_light_identity,
            "observations": [
                {"family": "musicbrainz", "field": "bpm", "value": 170, "confidence": "HIGH", "identity": saving_light_identity},
                {"family": "getsongbpm", "field": "bpm", "value": 170, "confidence": "MEDIUM", "identity": saving_light_identity},
                {"family": "musicbrainz", "field": "key", "value": "9A", "confidence": "HIGH", "identity": saving_light_identity},
                {"family": "local_acoustic", "field": "key", "value": "10B", "confidence": "LOW", "identity": saving_light_identity},
            ],
            "expect": {"bpm": "170", "key": "9A", "key_state": STATE_RESOLVED},
        },
        "nightcraft_wait_for_you": {
            "identity": nightcraft_identity,
            "observations": [
                {"family": "musicbrainz", "field": "bpm", "value": 159, "confidence": "HIGH", "identity": nightcraft_identity},
                {"family": "local_acoustic", "field": "bpm", "value": 250, "confidence": "MEDIUM", "identity": nightcraft_identity},
                {"family": "musicbrainz", "field": "key", "value": "8A", "confidence": "HIGH", "identity": nightcraft_identity},
            ],
            "expect": {"bpm_state": STATE_CONFLICT, "key": "8A", "tempo_relation": "unrelated"},
        },
    }
