"""v2.2.3 acoustic BPM accuracy audit (read-only).

The 50-row production preview showed a concentration of results around 160 BPM. That can be the
genuine library distribution of a hard-dance collection **or** detector bias, and the difference
matters before a whole-library write. This module answers the question with evidence instead of
assuming either:

* the integer distribution and the share of the library at/near the mode;
* per-track verdicts for half-tempo, double-tempo, incorrect rounding, common-tempo clustering,
  genre-conditioned bias, weak rhythmic evidence, low candidate-score separation, variable tempo and
  independent-source agreement;
* the exact values and provenance behind every verdict.

It never changes a BPM. :func:`recommend_integer_bpm` returns a recommendation (integer, action,
explanation) and keeps legitimately slower classic Hardstyle, faster Hardstyle, and a 174 BPM
Drum & Bass track exactly as they are. A half/double correction requires corroborating evidence
from an independent source (or an embedded reference); the genre band alone is never enough.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .camelot import canonical_camelot  # noqa: F401  (imported for symmetry with key audit tests)
from .genre import canonical_genre
from .library_scope import normalize_scope, membership_sql_literal
from ..providers.base import canonical_provider_family

TEMPO_AUDIT_VERSION = "v2.2.3"

VERDICT_OK = "ok"
VERDICT_MULTI_SOURCE = "multi_source_agreement"
VERDICT_HALF = "half_tempo_suspected"
VERDICT_DOUBLE = "double_tempo_suspected"
VERDICT_ROUNDING = "rounding_error"
VERDICT_CLUSTER = "common_tempo_cluster_bias"
VERDICT_GENRE_BIAS = "genre_conditioned_bias"
VERDICT_WEAK = "weak_rhythmic_evidence"
VERDICT_SEPARATION = "low_candidate_separation"
VERDICT_VARIABLE = "variable_tempo_suspected"
VERDICT_STALE = "stale_bpm_evidence"
VERDICT_NO_BPM = "no_bpm"

VERDICTS: Tuple[str, ...] = (
    VERDICT_OK,
    VERDICT_MULTI_SOURCE,
    VERDICT_HALF,
    VERDICT_DOUBLE,
    VERDICT_ROUNDING,
    VERDICT_CLUSTER,
    VERDICT_GENRE_BIAS,
    VERDICT_WEAK,
    VERDICT_SEPARATION,
    VERDICT_VARIABLE,
    VERDICT_STALE,
    VERDICT_NO_BPM,
)
SUSPICIOUS_VERDICTS = tuple(
    verdict
    for verdict in VERDICTS
    if verdict not in (VERDICT_OK, VERDICT_MULTI_SOURCE, VERDICT_NO_BPM)
)

STRONG_VERIFICATIONS = ("ISRC supported", "Duration supported")
_WEAK_PROMINENCE = 0.15
_LOW_SEPARATION_PROMINENCE = 0.12
_LOW_SEPARATION_SPREAD = 3.0
_WEAK_SPREAD = 4.0
_VARIABLE_SPREAD = 6.0
_OCTAVE_TOLERANCE = 1.5

# Broad, deliberately permissive bands. These describe where a genre *usually* sits; they are never
# a rule that rewrites a value. ``flexible`` marks bands with well-known legitimate exceptions.
_TEMPO_PROFILE: Dict[str, Dict[str, Any]] = {
    "Hardstyle": {
        "min": 150,
        "max": 180,
        "typical": 155,
        "flexible": True,
        "notes": "modern Hardstyle commonly starts around 150 BPM; classic/slower exceptions preserved",
    },
    "Euphoric Hardstyle": {
        "min": 148,
        "max": 165,
        "typical": 150,
        "flexible": True,
        "notes": "euphoric tracks sit at the lower end; slower classics are legitimate",
    },
    "Rawstyle": {
        "min": 150,
        "max": 185,
        "typical": 160,
        "flexible": True,
        "notes": "rawstyle usually sits above euphoric hardstyle",
    },
    "Xtra Raw": {
        "min": 155,
        "max": 200,
        "typical": 170,
        "flexible": True,
        "notes": "xtra raw trends faster; 150 BPM tracks exist",
    },
    "Hardcore": {
        "min": 160,
        "max": 200,
        "typical": 180,
        "flexible": True,
        "notes": "early hardcore and modern uptempo-hardcore overlap this range",
    },
    "Happy Hardcore": {
        "min": 165,
        "max": 190,
        "typical": 175,
        "flexible": True,
        "notes": "happy hardcore is a subgenre of hardcore with its own tempo range",
    },
    "Uptempo": {
        "min": 180,
        "max": 260,
        "typical": 200,
        "flexible": True,
        "notes": "uptempo hardcore starts around 180 and has no practical upper bound",
    },
    "Frenchcore": {
        "min": 180,
        "max": 240,
        "typical": 200,
        "flexible": True,
        "notes": "frenchcore sits at the fast end of hardcore",
    },
    "Hard Techno": {
        "min": 140,
        "max": 175,
        "typical": 150,
        "flexible": True,
        "notes": "modern hard techno overlaps hardstyle tempo; never force either direction",
    },
    "Drum & Bass": {
        "min": 165,
        "max": 185,
        "typical": 174,
        "flexible": True,
        "notes": "drum & bass is normally 170-178; half-time DnB exists",
    },
    "House": {
        "min": 118,
        "max": 135,
        "typical": 124,
        "flexible": True,
        "notes": "house sits 118-135; slower deep/lo-fi house exists",
    },
    "Pop": {
        "min": 80,
        "max": 140,
        "typical": 110,
        "flexible": True,
        "notes": "pop has no meaningful single tempo",
    },
    "Hip-Hop": {
        "min": 70,
        "max": 110,
        "typical": 90,
        "flexible": True,
        "notes": "hip-hop is usually 70-110; trap can be double-time counted",
    },
    "Acoustic": {
        "min": 60,
        "max": 150,
        "typical": 100,
        "flexible": True,
        "notes": "acoustic and singer-songwriter material has no reliable band",
    },
    "Unknown": {
        "min": 0,
        "max": 0,
        "typical": 0,
        "flexible": True,
        "notes": "no genre evidence: tempo is audited but never band-judged",
    },
}

_ALIASES: Dict[str, str] = {
    "hard style": "Hardstyle",
    "hardstyle": "Hardstyle",
    "euphoric": "Euphoric Hardstyle",
    "euphoric hardstyle": "Euphoric Hardstyle",
    "rawstyle": "Rawstyle",
    "raw style": "Rawstyle",
    "raw": "Rawstyle",
    "xtra raw": "Xtra Raw",
    "xtra rawstyle": "Xtra Raw",
    "hardcore": "Hardcore",
    "hard core": "Hardcore",
    "happy hardcore": "Happy Hardcore",
    "happyhardcore": "Happy Hardcore",
    "uptempo": "Uptempo",
    "uptempo hardcore": "Uptempo",
    "frenchcore": "Frenchcore",
    "french core": "Frenchcore",
    "hard techno": "Hard Techno",
    "hardtechno": "Hard Techno",
    "techno": "Hard Techno",
    "drum & bass": "Drum & Bass",
    "drum and bass": "Drum & Bass",
    "drum n bass": "Drum & Bass",
    "dnb": "Drum & Bass",
    "d&b": "Drum & Bass",
    "house": "House",
    "deep house": "House",
    "tech house": "House",
    "pop": "Pop",
    "dance pop": "Pop",
    "hip-hop": "Hip-Hop",
    "hip hop": "Hip-Hop",
    "hiphop": "Hip-Hop",
    "rap": "Hip-Hop",
    "acoustic": "Acoustic",
    "folk": "Acoustic",
    "singer-songwriter": "Acoustic",
}

# Suffix/contains fallbacks, checked only after an exact alias miss. Order matters: a more specific
# family must be tested before its generic parent (Happy Hardcore before Hardcore).
_CONTAINS: Tuple[Tuple[str, str], ...] = (
    ("happy hardcore", "Happy Hardcore"),
    ("frenchcore", "Frenchcore"),
    ("french core", "Frenchcore"),
    ("uptempo", "Uptempo"),
    ("xtra raw", "Xtra Raw"),
    ("rawstyle", "Rawstyle"),
    ("raw style", "Rawstyle"),
    ("euphoric", "Euphoric Hardstyle"),
    ("hardstyle", "Hardstyle"),
    ("hard style", "Hardstyle"),
    ("hardcore", "Hardcore"),
    ("hard core", "Hardcore"),
    ("hard techno", "Hard Techno"),
    ("hardtechno", "Hard Techno"),
    ("drum & bass", "Drum & Bass"),
    ("drum and bass", "Drum & Bass"),
    ("drum n bass", "Drum & Bass"),
    ("dnb", "Drum & Bass"),
    ("house", "House"),
    ("hip-hop", "Hip-Hop"),
    ("hip hop", "Hip-Hop"),
    ("hiphop", "Hip-Hop"),
    ("pop", "Pop"),
    ("acoustic", "Acoustic"),
    ("folk", "Acoustic"),
)


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _int_or_none(value: Any) -> Optional[int]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return int(round(number))


def _float_or_none(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def genre_tempo_profile() -> Dict[str, Dict[str, Any]]:
    """Copy of the broad genre tempo bands used only to describe, never to rewrite, a value."""
    return {name: dict(band) for name, band in _TEMPO_PROFILE.items()}


def _lookup(name: Any) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    key = text.casefold()
    if key in _ALIASES:
        return _ALIASES[key]
    for needle, family in _CONTAINS:
        if needle in key:
            return family
    return ""


def genre_tempo_expectation(genre: Any, subgenre: Any = "") -> Dict[str, Any]:
    """Resolve a genre/subgenre pair to a broad band.

    The subgenre is tried first because ``Hardcore + Happy Hardcore`` and
    ``Hardcore + Frenchcore`` are different tempo families. An unknown pair returns ``Unknown``
    with a zero band, which disables band judging rather than guessing.
    """
    family = _lookup(subgenre) or _lookup(genre) or "Unknown"
    band = dict(_TEMPO_PROFILE[family])
    band["family"] = family
    band["judged"] = family != "Unknown"
    return band


def _source_pairs(candidates: Sequence[Any], track_version: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for candidate in candidates:
        bpm = _float_or_none(getattr(candidate, "bpm", None))
        if bpm is None:
            continue
        family = canonical_provider_family(
            getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
        )
        verification = str(getattr(candidate, "verification", "") or "")
        content_version = str(getattr(candidate, "content_version", "") or "")
        version_compatible = not content_version or not track_version or content_version == track_version
        out.append(
            {
                "kind": "catalogue",
                "family": family,
                "provider": str(getattr(candidate, "provider", "") or ""),
                "bpm": bpm,
                "bpm_int": int(round(bpm)),
                "confidence": str(
                    (getattr(candidate, "source_metadata", {}) or {}).get("bpm_confidence")
                    or ("MEDIUM" if verification in STRONG_VERIFICATIONS else "LOW")
                ).upper(),
                "verification": verification,
                "stale": bool(getattr(candidate, "is_stale", False)),
                "version_compatible": version_compatible,
                "recording_verified": verification in STRONG_VERIFICATIONS and version_compatible,
            }
        )
    return out


def _genre_context(
    row: Mapping[str, Any],
    decisions: Mapping[str, Mapping[str, str]],
    candidates: Sequence[Any],
    sources: Sequence[Mapping[str, Any]],
) -> Tuple[str, str, str]:
    """Return ``(genre, subgenre, origin)`` for band judging, preferring accepted evidence."""
    decision = decisions.get(str(row["file_id"]), {})
    genre = str(decision.get("genre") or "").strip()
    subgenre = str(decision.get("subgenre") or "").strip()
    if genre or subgenre:
        return genre, subgenre, "field_decision"
    best: Optional[Any] = None
    for candidate in candidates:
        verification = str(getattr(candidate, "verification", "") or "")
        if verification not in STRONG_VERIFICATIONS:
            continue
        genres = list(getattr(candidate, "genre", []) or [])
        if not genres:
            continue
        if best is None or len(genres) > len(list(getattr(best, "genre", []) or [])):
            best = candidate
    if best is not None:
        genres = [str(g) for g in (getattr(best, "genre", []) or []) if str(g).strip()]
        parent = canonical_genre(genres[0]) or genres[0]
        sub = genres[1] if len(genres) > 1 else ""
        return parent, sub, "recording_candidate"
    embedded = str(row.get("embedded_genre") or "").strip()
    if embedded:
        return canonical_genre(embedded) or embedded, "", "embedded_tag"
    return "", "", "none"


def _load_rows(db: Any, scope: str) -> List[Dict[str, Any]]:
    clause = membership_sql_literal(scope, table_alias="t", file_column="file_id")
    with db._get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT t.file_id, t.name, t.artist, t.title, t.version, t.embedded_bpm,
                   t.embedded_genre, t.content_stale,
                   aa.status AS aa_status, aa.bpm AS aa_bpm, aa.raw_bpm AS aa_raw_bpm,
                   aa.bpm_confidence AS aa_bpm_confidence, aa.bpm_reason AS aa_bpm_reason,
                   aa.octave_corrected AS aa_octave_corrected,
                   aa.bpm_prominence AS aa_prominence,
                   aa.bpm_window_spread AS aa_window_spread,
                   aa.bpm_disagreement AS aa_bpm_disagreement,
                   aa.embedded_bpm_ref AS aa_embedded_bpm_ref,
                   aa.analyzer_version AS aa_analyzer_version,
                   aa.key AS aa_key, aa.key_confidence AS aa_key_confidence,
                   aa.content_version AS aa_content_version
            FROM tracks t
            LEFT JOIN acoustic_analyses aa ON aa.file_id = t.file_id
            WHERE t.quarantined = 0 AND COALESCE(t.content_stale, 0) = 0 AND {clause}
            ORDER BY t.file_id
            """
        ).fetchall()
    return [dict(row) for row in rows]


def _decisions(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = defaultdict(dict)
    ids = [str(f) for f in file_ids if str(f).strip()]
    if not ids:
        return out
    with db._get_connection() as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT file_id, field_name, value FROM field_decisions "
                f"WHERE field_name IN ('genre','subgenre') AND file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out[str(row["file_id"])][str(row["field_name"])] = str(row["value"] or "")
    return out


def _bpm_decisions(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, str]]:
    """Read the durable BPM decision (``field_decisions``) for the in-scope file IDs.

    The audit is read-only, but it must be able to state whether its own recommendation agrees with
    the stored decision. Without this comparison a preview can propose a BPM that the completion
    dashboard already holds at a different value, and nothing reports the disagreement.
    """
    out: Dict[str, Dict[str, str]] = {}
    ids = [str(f) for f in file_ids if str(f).strip()]
    if not ids:
        return out
    with db._get_connection() as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT file_id, value, level, state, reason FROM field_decisions "
                f"WHERE field_name = 'bpm' AND file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out[str(row["file_id"])] = {
                    "value": str(row["value"] or ""),
                    "level": str(row["level"] or ""),
                    "state": str(row["state"] or ""),
                    "reason": str(row["reason"] or ""),
                }
    return out


def _sources(row: Mapping[str, Any], candidates: Sequence[Any]) -> List[Dict[str, Any]]:
    version = str(row.get("version") or "")
    sources = _source_pairs(candidates, version)
    acoustic_bpm = _float_or_none(row.get("aa_bpm"))
    if acoustic_bpm is not None and str(row.get("aa_status") or "") == "completed":
        from .acoustic_evidence import analyzer_version_supports_field

        analyzer = str(row.get("aa_analyzer_version") or "")
        sources.insert(
            0,
            {
                "kind": "acoustic",
                "family": "local_acoustic",
                "provider": "Local Acoustic DSP",
                "bpm": acoustic_bpm,
                "bpm_int": int(round(acoustic_bpm)),
                "confidence": str(row.get("aa_bpm_confidence") or "LOW").upper(),
                "verification": "own_file",
                "stale": not analyzer_version_supports_field(analyzer, "bpm"),
                "version_compatible": True,
                "recording_verified": True,
                "analyzer_version": analyzer,
            },
        )
    embedded = _float_or_none(row.get("embedded_bpm"))
    if embedded is not None:
        sources.append(
            {
                "kind": "embedded",
                "family": "embedded_tag",
                "provider": "embedded tag",
                "bpm": embedded,
                "bpm_int": int(round(embedded)),
                "confidence": "LOW",
                "verification": "local_tag",
                "stale": False,
                "version_compatible": True,
                "recording_verified": False,
            }
        )
    return sources


def _independent_values(
    sources: Sequence[Mapping[str, Any]], primary_family: str
) -> List[Dict[str, Any]]:
    """One strongest value per independent family, excluding the primary family."""
    by_family: Dict[str, Dict[str, Any]] = {}
    for source in sources:
        if source["family"] == primary_family:
            continue
        if source.get("stale"):
            continue
        current = by_family.get(source["family"])
        if current is None or source["bpm"] > current["bpm"]:
            by_family[source["family"]] = source
    return list(by_family.values())


def _corroboration(
    primary_bpm: float, others: Sequence[Mapping[str, Any]]
) -> Dict[str, Any]:
    double = [
        item for item in others if abs(primary_bpm * 2.0 - float(item["bpm"])) <= _OCTAVE_TOLERANCE
    ]
    half = [
        item for item in others if abs(primary_bpm / 2.0 - float(item["bpm"])) <= _OCTAVE_TOLERANCE
    ]
    return {
        "double": [dict(item) for item in double],
        "half": [dict(item) for item in half],
    }


def _classify_track(
    row: Mapping[str, Any],
    candidates: Sequence[Any],
    decisions: Mapping[str, Mapping[str, str]],
    *,
    mode_bpm: Optional[int],
    mode_share: float,
    mode_significant: bool = False,
    bpm_decisions: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> Dict[str, Any]:
    from .acoustic_evidence import analyzer_version_supports_field

    file_id = str(row["file_id"])
    sources = _sources(row, candidates)
    genre, subgenre, genre_origin = _genre_context(row, decisions, candidates, sources)
    band = genre_tempo_expectation(genre, subgenre)
    acoustic = next((s for s in sources if s["kind"] == "acoustic"), None)
    primary = acoustic or (sources[0] if sources else None)
    primary_bpm = float(primary["bpm"]) if primary else None
    primary_int = int(round(primary_bpm)) if primary_bpm is not None else None
    others = _independent_values(sources, primary["family"]) if primary else []
    corroboration = _corroboration(primary_bpm, others) if primary_bpm is not None else {"double": [], "half": []}
    analyser_current = bool(
        acoustic
        and analyzer_version_supports_field(str(acoustic.get("analyzer_version") or ""), "bpm")
    )
    confidence = str((primary or {}).get("confidence") or "LOW").upper()
    prominence = float(row.get("aa_prominence") or 0.0) if acoustic else 0.0
    spread = row.get("aa_window_spread")
    spread_value = float(spread) if spread is not None else None
    agreement = len(
        [item for item in others if abs(float(item["bpm"]) - primary_bpm) <= 1.0]
    ) if primary_bpm is not None else 0

    verdicts: List[str] = []
    reasons: List[str] = []
    correction: Optional[Dict[str, Any]] = None

    if primary_bpm is None or primary_int is None:
        verdicts.append(VERDICT_NO_BPM)
        reasons.append("no BPM measurement is stored for this recording")
    else:
        raw_bpm = _float_or_none(row.get("aa_raw_bpm")) if acoustic else None
        if acoustic and raw_bpm is not None and int(round(raw_bpm)) != int(round(primary_bpm)):
            verdicts.append(VERDICT_ROUNDING)
            reasons.append(
                f"stored BPM {primary_int} is not the integer rounding of the raw measurement {raw_bpm:g}"
            )
        if acoustic and not analyser_current:
            verdicts.append(VERDICT_STALE)
            reasons.append(
                "acoustic BPM was produced by analyzer "
                f"{str(acoustic.get('analyzer_version') or 'unknown')} and is not current evidence"
            )
        slow_genre = band["judged"] and int(band["min"] or 0) >= 140
        fast_genre = band["judged"] and int(band["max"] or 0) <= 135
        sub_case = str(subgenre or "").casefold()
        if (
            slow_genre
            and primary_bpm < 110.0
            and sub_case != "slowtempo"
            and corroboration["double"]
        ):
            verdicts.append(VERDICT_HALF)
            correction = {
                "action": "correct_double",
                "suggested_bpm": int(round(primary_bpm * 2.0)),
                "evidence": corroboration["double"],
                "explanation": "a slower reading is corroborated by an independent 2x measurement",
            }
            reasons.append("half-tempo reading corroborated by an independent 2x source")
        elif (
            (fast_genre and primary_bpm > 140.0)
            or (band["judged"] and int(band["max"] or 0) <= 190 and primary_bpm > 205.0)
        ) and corroboration["half"]:
            verdicts.append(VERDICT_DOUBLE)
            correction = {
                "action": "correct_half",
                "suggested_bpm": int(round(primary_bpm / 2.0)),
                "evidence": corroboration["half"],
                "explanation": "a fast reading is corroborated by an independent half-tempo measurement",
            }
            reasons.append("double-tempo reading corroborated by an independent half-tempo source")
        if spread_value is not None and spread_value >= _VARIABLE_SPREAD:
            verdicts.append(VERDICT_VARIABLE)
            reasons.append(f"window tempo spread {spread_value:g} BPM suggests a variable-tempo track")
        if confidence == "LOW" and (
            prominence < _WEAK_PROMINENCE or (spread_value is not None and spread_value > _WEAK_SPREAD)
        ):
            verdicts.append(VERDICT_WEAK)
            reasons.append(
                f"LOW-confidence acoustic evidence (prominence {prominence:g}, spread "
                f"{spread_value if spread_value is not None else 'unknown'})"
            )
        if prominence and prominence < _LOW_SEPARATION_PROMINENCE and VERDICT_WEAK not in verdicts:
            verdicts.append(VERDICT_SEPARATION)
            reasons.append(f"low candidate score separation (prominence {prominence:g})")
        if (
            mode_significant
            and mode_bpm is not None
            and mode_share >= 0.25
            and primary_int == mode_bpm
            and band["judged"]
            and not (int(band["min"]) <= primary_int <= int(band["max"]))
            and agreement == 0
        ):
            verdicts.append(VERDICT_CLUSTER)
            reasons.append(
                f"{primary_int} BPM is the library-wide mode ({mode_share:.0%}) and sits outside the "
                f"{band['family']} band with no independent agreement"
            )
        outside = (
            band["judged"]
            and primary_int is not None
            and (
                primary_int < int(band["min"]) - 15
                or primary_int > int(band["max"]) + 15
            )
        )
        if outside and VERDICT_HALF not in verdicts and VERDICT_DOUBLE not in verdicts:
            verdicts.append(VERDICT_GENRE_BIAS)
            reasons.append(
                f"{primary_int} BPM sits outside the broad {band['family']} band "
                f"{band['min']}-{band['max']}; preserved unless corroborating evidence says otherwise"
            )
        if agreement >= 2 and not correction:
            verdicts.append(VERDICT_MULTI_SOURCE)
            reasons.append(f"{agreement + 1} independent sources agree within 1 BPM")
        if not verdicts:
            verdicts.append(VERDICT_OK)
            reasons.append(
                f"{primary_int} BPM is consistent with {band['family'] if band['judged'] else 'the stored evidence'}"
            )

    action = "keep"
    if correction:
        action = correction["action"]
    elif any(
        verdict in verdicts
        for verdict in (
            VERDICT_WEAK,
            VERDICT_SEPARATION,
            VERDICT_VARIABLE,
            VERDICT_STALE,
            VERDICT_ROUNDING,
        )
    ):
        action = "review"
    elif VERDICT_GENRE_BIAS in verdicts or VERDICT_CLUSTER in verdicts:
        action = "review"
    return {
        "file_id": file_id,
        "name": str(row.get("name") or ""),
        "artist": str(row.get("artist") or ""),
        "genre": genre,
        "subgenre": subgenre,
        "genre_origin": genre_origin,
        "band": {key: band[key] for key in ("family", "min", "max", "typical", "flexible", "judged")},
        "bpm": primary_int,
        "raw_bpm": row.get("aa_raw_bpm") if acoustic else None,
        "bpm_confidence": confidence,
        "prominence": prominence if acoustic else None,
        "window_spread": spread_value if acoustic else None,
        "analyser_current": analyser_current if acoustic else None,
        "agreement_count": agreement,
        "sources": [
            {
                "kind": source["kind"],
                "family": source["family"],
                "provider": source["provider"],
                "bpm": round(float(source["bpm"]), 2),
                "bpm_int": source["bpm_int"],
                "confidence": source["confidence"],
                "verification": source["verification"],
                "stale": source["stale"],
            }
            for source in sources
        ],
        "corroboration": {
            "double": [
                {"family": item["family"], "bpm": round(float(item["bpm"]), 2)}
                for item in corroboration["double"]
            ],
            "half": [
                {"family": item["family"], "bpm": round(float(item["bpm"]), 2)}
                for item in corroboration["half"]
            ],
        },
        "verdicts": verdicts,
        "primary_verdict": verdicts[0],
        "action": action,
        "recommendation": correction or {"action": action, "suggested_bpm": primary_int},
        "reasons": reasons,
        **_durable_bpm_comparison(
            file_id,
            audited_int=primary_int,
            action=action,
            recommendation=correction or {"action": action, "suggested_bpm": primary_int},
            durable=(bpm_decisions or {}).get(file_id),
        ),
    }


def _durable_bpm_comparison(
    file_id: str,
    *,
    audited_int: Optional[int],
    action: str,
    recommendation: Mapping[str, Any],
    durable: Optional[Mapping[str, str]],
) -> Dict[str, Any]:
    """Reconcile an audit result with the durable BPM decision for the same file.

    ``decision_conflict`` is true whenever a stored BPM exists and either the integer value differs
    from the audited/recommended integer or the audit itself is not a clean ``keep``. A stored value
    that matches the measurement still conflicts when the audit asks for review, because the tempo
    question is unresolved and a later write must not treat it as settled.
    """
    record = dict(durable or {})
    durable_value = str(record.get("value") or "").strip()
    durable_int = _int_or_none(durable_value)
    suggested = recommendation.get("bpm") if isinstance(recommendation, Mapping) else None
    suggested_int = _int_or_none(suggested)
    resolved_int = suggested_int if suggested_int is not None else audited_int
    if durable_int is None:
        return {
            "durable_bpm": None,
            "durable_state": "",
            "durable_level": "",
            "durable_reason": "",
            "durable_source": "field_decisions(bpm)",
            "decision_agrees": False,
            "decision_conflict": False,
        }
    conflict = bool(
        resolved_int is None
        or durable_int != int(resolved_int)
        or action != "keep"
        or (audited_int is not None and durable_int != int(audited_int))
    )
    return {
        "durable_bpm": durable_int,
        "durable_state": str(record.get("state") or ""),
        "durable_level": str(record.get("level") or ""),
        "durable_reason": str(record.get("reason") or ""),
        "durable_source": "field_decisions(bpm)",
        "decision_agrees": bool(not conflict and audited_int is not None and durable_int == int(audited_int)),
        "decision_conflict": conflict,
    }


def audit_bpm_evidence(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    sample_limit: int = 500,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Audit every in-scope BPM measurement without changing a single value."""
    canonical_scope = normalize_scope(scope, default="all")
    rows = _load_rows(db, canonical_scope)
    ids = [str(row["file_id"]) for row in rows]
    candidates = db.get_candidates_map(ids) if ids else {}
    decisions = _decisions(db, ids)
    bpm_decisions = _bpm_decisions(db, ids)

    preliminary = [
        _classify_track(
            row,
            candidates.get(str(row["file_id"]), []),
            decisions,
            mode_bpm=None,
            mode_share=0.0,
            bpm_decisions=bpm_decisions,
        )
        for row in rows
    ]
    distribution_counter: Counter = Counter(
        item["bpm"] for item in preliminary if item["bpm"] is not None
    )
    mode_bpm = distribution_counter.most_common(1)[0][0] if distribution_counter else None
    with_bpm = sum(distribution_counter.values())
    near_mode = (
        sum(
            count
            for bpm, count in distribution_counter.items()
            if mode_bpm is not None and abs(bpm - mode_bpm) <= 1
        )
        if mode_bpm is not None
        else 0
    )
    mode_share = (near_mode / with_bpm) if with_bpm else 0.0
    # A "mode" of a tiny sample is not a library-wide concentration; only a meaningful sample and
    # share may turn a single outlier into a cluster hold.
    mode_significant = bool(with_bpm >= 20 and mode_share >= 0.25)

    items = [
        _classify_track(
            row,
            candidates.get(str(row["file_id"]), []),
            decisions,
            mode_bpm=mode_bpm,
            mode_share=mode_share,
            mode_significant=mode_significant,
            bpm_decisions=bpm_decisions,
        )
        for row in rows
    ]

    genres_at_mode: Counter = Counter()
    for item in items:
        if item["bpm"] is not None and mode_bpm is not None and abs(item["bpm"] - mode_bpm) <= 1:
            genres_at_mode[item["band"]["family"] or "Unknown"] += 1

    verdict_counts = {verdict: 0 for verdict in VERDICTS}
    corrections: Counter = Counter()
    for item in items:
        for verdict in item["verdicts"]:
            verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
        if item["action"] in ("correct_half", "correct_double"):
            corrections[item["action"]] += 1

    distribution = [
        {
            "bpm": bpm,
            "count": count,
            "percent": round(100.0 * count / with_bpm, 2) if with_bpm else 0.0,
        }
        for bpm, count in sorted(
            distribution_counter.items(), key=lambda pair: (-pair[1], pair[0])
        )[:25]
    ]
    suspicious = [item for item in items if item["action"] != "keep" or item["primary_verdict"] in SUSPICIOUS_VERDICTS]
    limit = max(1, int(sample_limit))
    exported = suspicious[:limit]
    if len(exported) < limit:
        exported += [
            item
            for item in items
            if item["primary_verdict"] in (VERDICT_OK, VERDICT_MULTI_SOURCE)
        ][: limit - len(exported)]

    payload: Dict[str, Any] = {
        "version": TEMPO_AUDIT_VERSION,
        "mode": "acoustic_bpm_accuracy_audit",
        "scope": canonical_scope,
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "writes": 0,
        "tracks": len(items),
        "tracks_with_bpm": with_bpm,
        "distribution": distribution,
        "cluster_concentration": {
            "mode_bpm": mode_bpm,
            "mode_count": distribution_counter.get(mode_bpm, 0) if mode_bpm is not None else 0,
            "near_mode_count": near_mode,
            "near_mode_share_percent": round(100.0 * mode_share, 2),
            "genres_at_mode": dict(genres_at_mode.most_common()),
            "concentrated": mode_significant,
            "note": (
                "A concentration is only a warning to audit, not proof of detector bias: a hard-dance "
                "library genuinely clusters near 150-160 BPM."
            ),
        },
        "verdicts": verdict_counts,
        "corrections_suggested": dict(corrections),
        "suspicious_count": len(suspicious),
        "agreement": {
            "multi_source": verdict_counts.get(VERDICT_MULTI_SOURCE, 0),
            "single_source": with_bpm - verdict_counts.get(VERDICT_MULTI_SOURCE, 0),
            "no_bpm": verdict_counts.get(VERDICT_NO_BPM, 0),
        },
        "durable_decisions": sum(1 for item in items if item.get("durable_bpm") is not None),
        "durable_agreements": sum(1 for item in items if item.get("decision_agrees")),
        "decision_conflicts": sum(1 for item in items if item.get("decision_conflict")),
        "durable_reconciliation": {
            "source": "field_decisions(bpm)",
            "note": (
                "A stored BPM that differs from the audit result, or any stored BPM whose audit "
                "action is not keep, is reported as a decision conflict. The audit never rewrites "
                "the stored decision and never treats an unresolved tempo question as settled."
            ),
        },
        "integer_bpm": {
            "all_written_values_integer": all(
                isinstance(item["bpm"], int) or item["bpm"] is None for item in items
            ),
            "note": "every displayed/applied BPM is an integer; raw measurements are preserved",
        },
        "genre_profile": genre_tempo_profile(),
        "items": exported,
        "suspicious_sample_ids": [item["file_id"] for item in suspicious[:50]],
    }
    digest_payload = {
        "version": payload["version"],
        "scope": payload["scope"],
        "tracks": payload["tracks"],
        "tracks_with_bpm": payload["tracks_with_bpm"],
        "distribution": payload["distribution"],
        "verdicts": payload["verdicts"],
        "items": [
            {
                "file_id": item["file_id"],
                "bpm": item["bpm"],
                "verdicts": item["verdicts"],
                "action": item["action"],
                "recommendation": item["recommendation"],
            }
            for item in items
        ],
    }
    payload["audit_sha256"] = _digest(digest_payload)
    return payload


def recommend_integer_bpm(value: Any, *, evidence: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Recommend an integer BPM from a measurement plus independent evidence.

    The genre band is used only to *describe*. A correction is returned only when an independent
    source corroborates the 2x/0.5x reading; otherwise the stored value is kept, even when it sits
    outside the typical band (a 138 BPM classic Hardstyle and a 175 BPM Hardstyle both survive).
    """
    evidence = dict(evidence or {})
    raw = _float_or_none(value)
    if raw is None:
        return {
            "bpm": None,
            "action": "review",
            "confidence": "LOW",
            "explanation": "no usable BPM measurement",
            "band": genre_tempo_expectation(evidence.get("genre"), evidence.get("subgenre")),
            "corroboration": {},
        }
    integer = int(round(raw))
    genre = evidence.get("genre")
    subgenre = evidence.get("subgenre")
    band = genre_tempo_expectation(genre, subgenre)
    primary_family = str(evidence.get("primary_family") or "local_acoustic")

    others: List[Dict[str, Any]] = []
    for entry in evidence.get("candidate_values") or []:
        if isinstance(entry, Mapping):
            family = str(entry.get("family") or "catalogue")
            bpm = _float_or_none(entry.get("bpm"))
        else:
            family = "catalogue"
            bpm = _float_or_none(entry)
        if bpm is None or family == primary_family:
            continue
        others.append({"family": family, "bpm": bpm, "source": "candidate"})
    embedded = _float_or_none(evidence.get("embedded_bpm"))
    if embedded is not None:
        others.append({"family": "embedded_tag", "bpm": embedded, "source": "embedded_tag"})
    corroboration = _corroboration(raw, others)
    confidence = str(evidence.get("confidence") or "LOW").upper()
    prominence = float(evidence.get("prominence") or 0.0)
    spread = evidence.get("window_spread")
    spread_value = float(spread) if spread is not None else None
    sub_case = str(subgenre or "").casefold()
    weak = confidence == "LOW" and (
        prominence < _WEAK_PROMINENCE or (spread_value is not None and spread_value > _WEAK_SPREAD)
    )

    if (
        band["judged"]
        and int(band["min"] or 0) >= 140
        and raw < 110.0
        and sub_case != "slowtempo"
        and corroboration["double"]
    ):
        return {
            "bpm": int(round(raw * 2.0)),
            "action": "correct_double",
            "confidence": confidence,
            "explanation": (
                "a slower reading is corroborated by an independent 2x measurement; "
                "the genre band alone did not trigger this correction"
            ),
            "band": band,
            "corroboration": {
                "double": [{"family": item["family"], "bpm": round(item["bpm"], 2)} for item in corroboration["double"]]
            },
        }
    if (
        (
            (band["judged"] and int(band["max"] or 0) <= 135 and raw > 140.0)
            or (band["judged"] and int(band["max"] or 0) <= 190 and raw > 205.0)
        )
        and corroboration["half"]
    ):
        return {
            "bpm": int(round(raw / 2.0)),
            "action": "correct_half",
            "confidence": confidence,
            "explanation": (
                "a fast reading is corroborated by an independent half-tempo measurement; "
                "the genre band alone did not trigger this correction"
            ),
            "band": band,
            "corroboration": {
                "half": [{"family": item["family"], "bpm": round(item["bpm"], 2)} for item in corroboration["half"]]
            },
        }
    raw_bpm = _float_or_none(evidence.get("raw_bpm"))
    if raw_bpm is not None and int(round(raw_bpm)) != integer:
        return {
            "bpm": int(round(raw_bpm)),
            "action": "review",
            "confidence": confidence,
            "explanation": (
                f"stored BPM {integer} is not the integer rounding of the raw measurement {raw_bpm:g}; "
                f"{int(round(raw_bpm))} is proposed for review, not written automatically"
            ),
            "band": band,
            "corroboration": {},
        }
    if weak:
        return {
            "bpm": integer,
            "action": "review",
            "confidence": confidence,
            "explanation": (
                "weak rhythmic evidence (low prominence or high window spread); keep the integer "
                "value for review rather than rewriting it"
            ),
            "band": band,
            "corroboration": {},
        }
    outside = band["judged"] and (
        integer < int(band["min"]) - 15 or integer > int(band["max"]) + 15
    )
    if outside:
        return {
            "bpm": integer,
            "action": "review",
            "confidence": confidence,
            "explanation": (
                f"{integer} BPM is outside the broad {band['family']} band {band['min']}-{band['max']} "
                "and has no corroborating octave evidence; preserved, not forced"
            ),
            "band": band,
            "corroboration": {},
        }
    return {
        "bpm": integer,
        "action": "keep",
        "confidence": confidence,
        "explanation": (
            f"{integer} BPM is consistent with the {band['family'] if band['judged'] else 'stored'} evidence"
        ),
        "band": band,
        "corroboration": {},
    }


def tempo_audit_summary(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Machine-readable summary of an audit report (JSON-safe, no per-track payload)."""
    cluster = report.get("cluster_concentration") or {}
    return {
        "version": report.get("version"),
        "scope": report.get("scope"),
        "read_only": True,
        "tracks": report.get("tracks", 0),
        "tracks_with_bpm": report.get("tracks_with_bpm", 0),
        "verdicts": dict(report.get("verdicts") or {}),
        "suspicious_count": report.get("suspicious_count", 0),
        "corrections_suggested": dict(report.get("corrections_suggested") or {}),
        "durable_decisions": int(report.get("durable_decisions") or 0),
        "durable_agreements": int(report.get("durable_agreements") or 0),
        "decision_conflicts": int(report.get("decision_conflicts") or 0),
        "mode_bpm": cluster.get("mode_bpm"),
        "mode_share_percent": cluster.get("near_mode_share_percent"),
        "concentrated": cluster.get("concentrated", False),
        "genres_at_mode": dict(cluster.get("genres_at_mode") or {}),
        "all_written_values_integer": (report.get("integer_bpm") or {}).get(
            "all_written_values_integer", True
        ),
        "suspicious_sample_ids": list(report.get("suspicious_sample_ids") or []),
        "audit_sha256": report.get("audit_sha256"),
    }


def tempo_audit_lines(report: Mapping[str, Any], limit: int = 12) -> List[str]:
    """Short operator lines for the CLI."""
    summary = tempo_audit_summary(report)
    lines = [
        f"Tracks: {summary['tracks']} ({summary['tracks_with_bpm']} with BPM)",
        f"Concentration: mode {summary['mode_bpm']} BPM at {summary['mode_share_percent']}% "
        f"({'warning' if summary['concentrated'] else 'no warning'})",
        "Verdicts: "
        + ", ".join(f"{name}={count}" for name, count in summary["verdicts"].items() if count),
        f"Corrections suggested: {summary['corrections_suggested'] or 'none'}",
        f"Durable BPM decisions: {summary['durable_decisions']} | agrees "
        f"{summary['durable_agreements']} | conflicts {summary['decision_conflicts']}",
        "No value was written by this audit.",
    ]
    for item in (report.get("items") or [])[:limit]:
        if item.get("action") == "keep":
            continue
        lines.append(
            f"  {item.get('name') or item.get('file_id')}: {item.get('bpm')} BPM "
            f"({', '.join(item.get('verdicts') or [])}) -> {item.get('action')}"
        )
    return lines
