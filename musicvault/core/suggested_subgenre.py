"""v2.2.4 HDRR suggested-subgenre workflow (read-only).

Production observation (not a fixture assumption): the audit reported 827 HDRR candidates for this
library -- 675 artist-derived hints and 152 recording-specific candidates -- plus 136
self-corroboration flags and 99 conflicts. Those four numbers describe materially different claims
and must never be merged into one "HDRR agrees" total:

* **recording-specific** -- an exact HDRR track page carrying track-level catalogue evidence. It can
  support a HIGH suggestion.
* **artist-derived** -- the automated artist radar. It is a useful specialist hint for this
  hard-dance library, but it is not recording-level evidence, so it is capped at MEDIUM and is never
  reported as catalogue confirmation.
* **self-corroborated** -- two or more HDRR records repeat the same label. HDRR agreeing with itself
  is one source, not independent confirmation; it stays at most MEDIUM.
* **manual_user** -- an explicit user classification (a manual lock or a ``USER_LOCKED`` decision).
  It always wins over any machine suggestion and is the only other HIGH claim.

This module builds a *suggestion* surface, never a write:

* no provider is contacted, no Sheet cell is written, no Drive folder is moved and the database is
  opened read-only;
* subgenre stays optional, editable and hybrid-friendly: two different hard-dance families are
  reported as a hybrid instead of forcing one arbitrary pick, and siblings that disagree are left
  unresolved for review;
* a broad catalogue label (Dance/Club/Pop/EDM) is recorded as context in ``broad_labels`` and can
  never replace or downgrade a specialist hardstyle/hardcore classification;
* parent-genre permission and subgenre permission stay independent, because HDRR's registry entry
  permits ``subgenre`` only. A subgenre suggestion therefore never grants a parent-genre write, and
  a track without permitted parent-genre evidence can still receive a permitted subgenre suggestion;
* licensing and retention restrictions are checked before a suggestion is offered, and the exact
  reason is reported when advice is blocked.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.base import canonical_provider_family
from .artist_rules import hdrr_evidence_kind
from .genre import (
    GENERIC_TAGS,
    HARD_DANCE_PARENT_GENRES,
    HARD_DANCE_SUBGENRES,
    SUBGENRE_PARENT,
    canonical_genre,
    canonical_subgenre,
    is_umbrella_club_genre,
)
from .library_scope import SCOPE_ALL, membership_sql_literal, normalize_scope
from .licensing import is_provider_field_permitted
from .matcher import norm
from .provider_policy import effective_provider_policy
from .rules import candidate_field_values, recording_specific_parents, resolve_recording_parent_genre
from .subgenre_workflow import build_editable_subgenre_dropdown

SUGGESTED_SUBGENRE_VERSION = "v2.2.4_suggested_subgenre"

# Evidence kinds, in the operator-facing vocabulary.
EVIDENCE_RECORDING = "recording_specific"
EVIDENCE_ARTIST = "artist_derived"
EVIDENCE_SELF = "self_corroborated"
EVIDENCE_USER = "manual_user"

EVIDENCE_KINDS: Tuple[str, ...] = (
    EVIDENCE_RECORDING,
    EVIDENCE_ARTIST,
    EVIDENCE_SELF,
    EVIDENCE_USER,
)

_CONFIDENCE_RANK = {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
_USER_STATES = frozenset({"USER_LOCKED", "MANUAL_OVERRIDE", "VERIFIED", "MANUAL"})
_BROAD_PARENTS = frozenset({"Pop", "Dance", "Club"})
_HDRR = "hdrr"
_ID_CHUNK = 400


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _chunks(values: Sequence[str], size: int = _ID_CHUNK) -> Iterable[List[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _labels(candidate: Any) -> List[str]:
    out: List[str] = []
    for raw in list(getattr(candidate, "raw_source_genre", None) or []) + list(
        getattr(candidate, "genre", None) or []
    ):
        text = str(raw or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _family(candidate: Any) -> str:
    return canonical_provider_family(
        getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
    )


def _identity_state(candidate: Any) -> str:
    """Describe the identity behind one candidate without upgrading it."""
    status = str((getattr(candidate, "source_metadata", {}) or {}).get("genre_provenance_status") or "")
    match = str(getattr(candidate, "match_confidence", "") or "")
    if status == "track_level_fuzzy_match_hold" or match.startswith("fuzzy"):
        return "fuzzy_match_hold"
    if match == "exact":
        return "exact_track_page"
    if match.startswith("text") or not match:
        return "text_only"
    return match


def _broad_label(raw: str) -> bool:
    """A broad catalogue bucket that must never outrank a specialist classification."""
    text = str(raw or "").strip()
    if not text:
        return False
    if is_umbrella_club_genre(text):
        return True
    if norm(text) in GENERIC_TAGS:
        return True
    parent = canonical_genre(text)
    if parent in _BROAD_PARENTS:
        return True
    # An unmapped label that is neither a parent nor a configured subgenre is context only; it is
    # recorded as a broad label rather than silently dropped or promoted.
    return not parent and not canonical_subgenre(text)


def _decisions(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Bulk read of durable ``field_decisions`` for the requested fields."""
    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    ids = [str(f) for f in file_ids if str(f).strip()]
    if not ids:
        return out
    with db._get_connection() as conn:
        for chunk in _chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = conn.execute(
                    "SELECT file_id, field_name, value, level, state, reason FROM field_decisions "
                    f"WHERE field_name IN ('genre','subgenre') AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
            except Exception:  # noqa: BLE001 - a failed read reports no decision, never a guess
                continue
            for row in rows:
                out.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = {
                    "value": str(row["value"] or ""),
                    "level": str(row["level"] or ""),
                    "state": str(row["state"] or ""),
                    "reason": str(row["reason"] or ""),
                }
    return out


def _manual_locks(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    ids = [str(f) for f in file_ids if str(f).strip()]
    if not ids:
        return out
    for chunk in _chunks(ids):
        try:
            out.update(db.get_manual_field_locks(chunk))
        except Exception:  # noqa: BLE001
            continue
    return out


def _scope_file_ids(db: Any, scope: str) -> Set[str]:
    clause = membership_sql_literal(scope, table_alias="t", file_column="file_id")
    with db._get_connection() as conn:
        rows = conn.execute(f"SELECT t.file_id FROM tracks t WHERE {clause}").fetchall()
    return {str(row["file_id"]) for row in rows}


def _user_subgenre(
    locks: Mapping[str, Any], decisions: Mapping[str, Mapping[str, str]]
) -> Dict[str, str]:
    """Return the explicit user classification, which outranks every machine suggestion."""
    lock = (locks or {}).get("subgenre") or {}
    lock_value = str((lock or {}).get("value") or "").strip()
    if lock_value:
        return {
            "value": canonical_subgenre(lock_value) or lock_value,
            "raw": lock_value,
            "source": "manual_lock",
            "state": "USER_LOCKED",
        }
    decision = (decisions or {}).get("subgenre") or {}
    state = str(decision.get("state") or "").strip().upper()
    value = str(decision.get("value") or "").strip()
    if value and state in _USER_STATES:
        return {
            "value": canonical_subgenre(value) or value,
            "raw": value,
            "source": "field_decisions",
            "state": state,
        }
    return {"value": "", "raw": "", "source": "", "state": ""}


def _accepted_parent(
    decisions: Mapping[str, Mapping[str, str]],
    candidates: Sequence[Any],
    query_meta: Mapping[str, str],
) -> Dict[str, str]:
    """Parent context for the suggestion, with the provenance that supplied it."""
    decision = (decisions or {}).get("genre") or {}
    value = str(decision.get("value") or "").strip()
    if value:
        return {
            "genre": canonical_genre(value) or value,
            "origin": "field_decisions",
            "state": str(decision.get("state") or ""),
        }
    resolved = resolve_recording_parent_genre(list(candidates), dict(query_meta))
    if resolved.get("state") == "resolved" and resolved.get("genre"):
        return {"genre": str(resolved["genre"]), "origin": "recording_evidence", "state": "resolved"}
    if resolved.get("state") == "parent_conflict":
        return {"genre": "", "origin": "recording_evidence_conflict", "state": "parent_conflict"}
    return {"genre": "", "origin": "none", "state": str(resolved.get("state") or "unresolved")}


def _parent_permitted(candidates: Sequence[Any], query_meta: Mapping[str, str]) -> bool:
    """Whether any family supporting the parent genre may persist a ``genre`` cell.

    This is deliberately independent of the subgenre permission: HDRR may suggest a subgenre while
    carrying no parent-genre write permission at all.
    """
    parents = recording_specific_parents(list(candidates), dict(query_meta))
    families = {family for group in parents.values() for family in group}
    return any(is_provider_field_permitted(family, "genre") for family in families)


def _subgenre_support(
    candidates: Sequence[Any],
    subgenre: str,
    parent: str,
    query_meta: Mapping[str, str],
) -> Set[str]:
    """Independent (non-HDRR) families whose recording evidence asserts this subgenre."""
    families: Set[str] = set()
    for found, family, _verification in candidate_field_values(
        list(candidates), "subgenre", parent_genre=parent, query_meta=dict(query_meta)
    ):
        if str(found) == str(subgenre) and str(family) != _HDRR:
            families.add(str(family))
    return families


def _suggestion(
    *,
    subgenre: str,
    parent: str,
    evidence_kind: str,
    identity: str,
    family: str,
    raw_labels: Sequence[str],
    supporting_families: Sequence[str],
    source_url: str = "",
    permitted: bool = True,
) -> Dict[str, Any]:
    return {
        "subgenre": subgenre,
        "parent": parent,
        "evidence_kind": evidence_kind,
        "identity": identity,
        "recording_verified": bool(
            evidence_kind == EVIDENCE_RECORDING and identity == "exact_track_page"
        ),
        "provider_family": family,
        "supporting_families": sorted({str(f) for f in supporting_families if str(f)}),
        "raw_labels": [str(label) for label in raw_labels if str(label)],
        "source_url": source_url,
        "permitted": bool(permitted),
        "self_corroborated": evidence_kind == EVIDENCE_SELF,
    }


def _collect_suggestions(
    candidates: Sequence[Any],
    *,
    query_meta: Mapping[str, str],
) -> List[Dict[str, Any]]:
    """Build every admissible subgenre suggestion for one recording.

    Only families whose registry entry permits ``subgenre`` may contribute. HDRR artist-radar
    evidence stays artist-derived; only a track-level HDRR page is recording-specific.
    """
    suggestions: List[Dict[str, Any]] = []
    hdrr_candidates = [c for c in candidates if _family(c) == _HDRR]
    hdrr_assertions: Dict[str, List[Any]] = {}
    for candidate in hdrr_candidates:
        for raw in _labels(candidate):
            sub = canonical_subgenre(raw)
            if sub:
                hdrr_assertions.setdefault(sub, []).append(candidate)

    hdrr_subgenre_permitted = is_provider_field_permitted(_HDRR, "subgenre")
    for sub, asserting in sorted(hdrr_assertions.items()):
        if not hdrr_subgenre_permitted:
            break
        parent = SUBGENRE_PARENT.get(sub, "")
        identity = _identity_state(asserting[0])
        kinds = {hdrr_evidence_kind(c) for c in asserting}
        recording = bool(kinds & {"recording"}) and identity == "exact_track_page"
        independent = _subgenre_support(candidates, sub, parent, query_meta)
        supporting = {"hdrr"} | independent
        if recording:
            evidence_kind = EVIDENCE_RECORDING
        elif len({id(c) for c in asserting}) >= 2 and not independent:
            evidence_kind = EVIDENCE_SELF
        else:
            evidence_kind = EVIDENCE_ARTIST
        suggestions.append(
            _suggestion(
                subgenre=sub,
                parent=parent,
                evidence_kind=evidence_kind,
                identity=identity,
                family=_HDRR,
                raw_labels=[label for c in asserting for label in _labels(c)],
                supporting_families=supporting,
                source_url=str(getattr(asserting[0], "url", "") or ""),
            )
        )

    # Recording-verified catalogue subgenres from other permitted families. They are explicit
    # recording evidence, so a broad artist hint can never hide them.
    for candidate in candidates:
        family = _family(candidate)
        if family == _HDRR or not is_provider_field_permitted(family, "subgenre"):
            continue
        for raw in _labels(candidate):
            sub = canonical_subgenre(raw)
            if not sub:
                continue
            parent = SUBGENRE_PARENT.get(sub, "")
            supported = _subgenre_support(candidates, sub, parent, query_meta)
            if family not in supported:
                continue
            identity = _identity_state(candidate)
            existing = next(
                (
                    item
                    for item in suggestions
                    if item["subgenre"] == sub and item["evidence_kind"] == EVIDENCE_RECORDING
                ),
                None,
            )
            if existing is not None:
                existing["supporting_families"] = sorted(
                    set(existing["supporting_families"]) | {family}
                )
                continue
            suggestions.append(
                _suggestion(
                    subgenre=sub,
                    parent=parent,
                    evidence_kind=EVIDENCE_RECORDING,
                    identity=identity,
                    family=family,
                    raw_labels=_labels(candidate),
                    supporting_families=supported | {family},
                    source_url=str(getattr(candidate, "url", "") or ""),
                )
            )
    # De-duplicate identical claims from the same family/kind.
    seen: Set[Tuple[str, str, str]] = set()
    unique: List[Dict[str, Any]] = []
    for item in suggestions:
        key = (item["subgenre"], item["evidence_kind"], item["provider_family"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _confidence(suggestion: Mapping[str, Any], *, conflict: bool) -> str:
    kind = str(suggestion.get("evidence_kind") or "")
    identity = str(suggestion.get("identity") or "")
    if kind == EVIDENCE_USER:
        return "HIGH"
    if kind == EVIDENCE_RECORDING and identity == "exact_track_page":
        base = "HIGH"
    elif kind == EVIDENCE_RECORDING:
        base = "MEDIUM"
    elif identity == "exact_track_page":
        base = "MEDIUM"
    else:
        base = "LOW"
    if conflict and base == "HIGH":
        return "MEDIUM"
    return base


def _choose(
    suggestions: Sequence[Mapping[str, Any]],
    *,
    accepted_parent: str,
    user_value: str,
) -> Dict[str, Any]:
    """Pick at most one suggestion, and never invent an order between genuine disagreements."""
    if user_value:
        user = next(
            (item for item in suggestions if item.get("evidence_kind") == EVIDENCE_USER), None
        )
        return {
            "suggested_subgenre": user_value,
            "chosen": dict(user) if user else {},
            "review_required": False,
            "ambiguous": False,
        }
    if not suggestions:
        return {"suggested_subgenre": "", "chosen": {}, "review_required": False, "ambiguous": False}
    recording = [s for s in suggestions if s.get("evidence_kind") == EVIDENCE_RECORDING]
    strong = [s for s in recording if s.get("recording_verified")]
    if len({s["subgenre"] for s in strong}) > 1:
        return {"suggested_subgenre": "", "chosen": {}, "review_required": True, "ambiguous": True}
    pool = strong or recording
    if not pool:
        artists = [s for s in suggestions if s.get("evidence_kind") in (EVIDENCE_ARTIST, EVIDENCE_SELF)]
        if len({s["subgenre"] for s in artists}) > 1:
            return {
                "suggested_subgenre": "",
                "chosen": {},
                "review_required": True,
                "ambiguous": True,
            }
        pool = artists
    if not pool:
        return {"suggested_subgenre": "", "chosen": {}, "review_required": False, "ambiguous": False}
    ordered = sorted(
        pool,
        key=lambda item: (
            -_CONFIDENCE_RANK.get(_confidence(item, conflict=False), 0),
            0 if accepted_parent and item.get("parent") == accepted_parent else 1,
            1 if item.get("evidence_kind") == EVIDENCE_RECORDING else 0,
            str(item.get("subgenre") or ""),
        ),
    )
    chosen = dict(ordered[0])
    distinct_strong = {s["subgenre"] for s in strong}
    conflict = bool(distinct_strong) and any(
        s["subgenre"] not in distinct_strong for s in suggestions
    )
    review = conflict or bool(distinct_strong) and len(distinct_strong) > 1
    return {
        "suggested_subgenre": str(chosen.get("subgenre") or ""),
        "chosen": chosen,
        "review_required": bool(review),
        "ambiguous": False,
    }


def _track_row(
    track: Any,
    candidates: Sequence[Any],
    *,
    decisions: Mapping[str, Mapping[str, str]],
    locks: Mapping[str, Any],
    provider: Mapping[str, Any],
    now_utc: Optional[datetime],
) -> Dict[str, Any]:
    meta = getattr(track, "metadata", None)
    query_meta = {
        "artist": str(getattr(meta, "artist", "") or ""),
        "title": str(getattr(meta, "title", "") or ""),
        "identity_origin": str(getattr(meta, "identity_origin", "") or ""),
        "identity_confidence": str(getattr(meta, "identity_confidence", "") or ""),
        "duration": str(getattr(meta, "duration", 0) or ""),
    }
    accepted = _accepted_parent(decisions, candidates, query_meta)
    user = _user_subgenre(locks, decisions)
    user_value = str(user.get("value") or "")

    advice_available = bool(provider.get("advice_available"))
    durable_permitted = bool(provider.get("allows_persistent_cache")) and bool(
        provider.get("subgenre_field_permitted")
    )
    suggestions: List[Dict[str, Any]] = []
    if advice_available:
        suggestions = _collect_suggestions(candidates, query_meta=query_meta)
    if user_value:
        # The explicit classification is itself a suggestion record so the UI can show precedence.
        parent = SUBGENRE_PARENT.get(user_value, accepted.get("genre") or "")
        suggestions.insert(
            0,
            {
                "subgenre": user_value,
                "parent": parent,
                "evidence_kind": EVIDENCE_USER,
                "identity": "manual",
                "recording_verified": True,
                "provider_family": "manual",
                "supporting_families": ["manual"],
                "raw_labels": [str(user.get("raw") or user_value)],
                "source_url": "",
                "permitted": True,
                "self_corroborated": False,
            },
        )

    conflict_entries = [
        {
            "subgenre": item["subgenre"],
            "evidence_kind": item["evidence_kind"],
            "supporting_families": item["supporting_families"],
            "identity": item["identity"],
        }
        for item in suggestions
    ]
    distinct_subs = {item["subgenre"] for item in suggestions}
    distinct_parents = {
        str(item.get("parent") or "") for item in suggestions if item.get("parent")
    }
    hard_parents = distinct_parents & set(HARD_DANCE_PARENT_GENRES)
    hybrid = len(hard_parents) > 1
    conflict = len(distinct_subs) > 1
    choice = _choose(suggestions, accepted_parent=accepted.get("genre") or "", user_value=user_value)

    chosen = choice.get("chosen") or {}
    chosen_kind = str(chosen.get("evidence_kind") or (EVIDENCE_USER if user_value else ""))
    confidence = (
        _confidence(chosen, conflict=conflict) if chosen else ("" if not user_value else "HIGH")
    )
    # An explicit user classification settles the field: machine disagreement stays visible as
    # context but does not send a decided field back to review.
    review_required = False if user_value else bool(
        choice.get("review_required") or conflict or choice.get("ambiguous")
    )
    if chosen and not user_value and str(chosen.get("identity") or "") in (
        "fuzzy_match_hold",
        "text_only",
    ):
        review_required = True

    broad = sorted(
        {
            raw
            for candidate in candidates
            for raw in _labels(candidate)
            if _broad_label(raw)
        }
    )
    parent_hints = sorted(
        {
            canonical_genre(raw)
            for candidate in candidates
            for raw in _labels(candidate)
            if canonical_genre(raw)
        }
    )
    notes: List[str] = []
    if hybrid:
        notes.append(
            "hybrid evidence: the recording is described by more than one hard-dance family ("
            + ", ".join(sorted(hard_parents))
            + "); no arbitrary single classification is forced"
        )
    if conflict and not choice.get("suggested_subgenre"):
        notes.append(
            "conflicting suggestions with no recording-verified winner; the subgenre stays "
            "unresolved for review"
        )
    if chosen_kind == EVIDENCE_ARTIST:
        notes.append(
            "artist-derived HDRR hint only; it is not recording-level evidence and is capped at MEDIUM"
        )
    if chosen_kind == EVIDENCE_SELF:
        notes.append(
            "HDRR repeats the same label across several records; self-agreement is not independent "
            "confirmation"
        )
    if broad and choice.get("suggested_subgenre"):
        notes.append(
            "broad catalogue label(s) " + ", ".join(broad) + " recorded as context only; the "
            "specialist classification is retained"
        )
    blocked_reason = ""
    if not advice_available:
        blocked_reason = str(provider.get("unavailable_reason") or "provider_disabled_or_not_configured")
    elif not durable_permitted:
        blocked_reason = "retention_or_field_scope_restricted_advice_only"

    return {
        "file_id": str(getattr(track, "file_id", "") or ""),
        "name": str(getattr(track, "name", "") or ""),
        "artist": str(getattr(meta, "artist", "") or ""),
        "title": str(getattr(meta, "title", "") or ""),
        "current_parent_genre": accepted.get("genre") or "",
        "current_parent_genre_origin": accepted.get("origin") or "",
        "current_parent_genre_state": accepted.get("state") or "",
        "current_subgenre": str((decisions.get("subgenre") or {}).get("value") or ""),
        "user_subgenre": user_value,
        "user_subgenre_raw": str(user.get("raw") or ""),
        "user_subgenre_source": str(user.get("source") or ""),
        "suggested_subgenre": str(choice.get("suggested_subgenre") or ""),
        "suggestion_confidence": confidence,
        "suggestion_evidence_kind": chosen_kind,
        "suggestion_parent": str(chosen.get("parent") or ""),
        "parent_matches_accepted": bool(
            chosen.get("parent") and chosen.get("parent") == accepted.get("genre")
        ),
        "suggestions": suggestions,
        "conflict": conflict_entries if conflict else [],
        "conflict_detail": (
            "; ".join(f"{item['subgenre']} ({item['evidence_kind']})" for item in conflict_entries)
            if conflict
            else ""
        ),
        "hybrid": hybrid,
        "hybrid_parents": sorted(hard_parents) if hybrid else [],
        "broad_labels": broad,
        "parent_hints": parent_hints,
        "editable": True,
        "optional": True,
        "review_required": bool(review_required),
        "persistable": bool(durable_permitted and (user_value or choice.get("suggested_subgenre"))),
        "parent_genre_permitted": _parent_permitted(candidates, query_meta),
        "subgenre_field_permitted": bool(provider.get("subgenre_field_permitted")),
        "blocked_reason": blocked_reason,
        "notes": notes,
        "generated_utc": _utc_iso(now_utc),
    }


def build_suggested_subgenre_workflow(
    db: Any,
    config: Any,
    *,
    scope: str = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the read-only Suggested Subgenre workflow for the library.

    ``file_ids`` is an exact allowlist; without it the resolved ``scope`` decides membership. The
    result contains one record per in-scope track, so a track with no suggestion is still counted
    and explained instead of disappearing from the totals.
    """
    canonical_scope = normalize_scope(scope, default=SCOPE_ALL)
    policy = effective_provider_policy(config, _HDRR)
    subgenre_permitted = is_provider_field_permitted(_HDRR, "subgenre")
    advice_available = bool(policy.get("allows_fresh_calls") or policy.get("allows_persistent_cache"))
    provider = {
        "family": _HDRR,
        "registry_status": "VERIFIED_OPEN_IDENTITY_ONLY",
        "subgenre_field_permitted": subgenre_permitted,
        "parent_genre_field_permitted": is_provider_field_permitted(_HDRR, "genre"),
        "allows_fresh_calls": bool(policy.get("allows_fresh_calls")),
        "allows_persistent_cache": bool(policy.get("allows_persistent_cache")),
        "effective_state": str(policy.get("effective_state") or ""),
        "provider_terms_cleared": bool(getattr(config, "provider_terms_cleared", False)),
        "advice_available": advice_available and subgenre_permitted,
        "unavailable_reason": (
            ""
            if advice_available and subgenre_permitted
            else "provider_disabled_or_not_configured"
            if not advice_available
            else "subgenre_field_not_permitted"
        ),
        "policy_reason": str(policy.get("reason") or ""),
    }

    in_scope = _scope_file_ids(db, canonical_scope)
    allow = {str(f) for f in (file_ids or []) if str(f).strip()}
    tracks = [
        track
        for track in db.get_all_tracks(live_only=False)
        if str(getattr(track, "file_id", "")) in in_scope
        and (not allow or str(getattr(track, "file_id", "")) in allow)
        and not bool(getattr(track, "quarantined", False))
        and not bool(getattr(track, "content_stale", False))
    ]
    ids = [str(track.file_id) for track in tracks]
    decisions = _decisions(db, ids)
    locks = _manual_locks(db, ids)
    try:
        candidates_map = db.get_candidates_map(ids)
    except Exception:  # noqa: BLE001
        candidates_map = {fid: db.get_candidates(fid) for fid in ids}

    rows: List[Dict[str, Any]] = []
    for track in tracks:
        fid = str(track.file_id)
        candidates = [
            candidate
            for candidate in (candidates_map.get(fid) or [])
            if not bool(getattr(candidate, "is_stale", False))
        ]
        rows.append(
            _track_row(
                track,
                candidates,
                decisions=decisions.get(fid, {}),
                locks=locks.get(fid, {}),
                provider=provider,
                now_utc=now_utc,
            )
        )

    kind_counts = {kind: 0 for kind in EVIDENCE_KINDS}
    suggestions_total = 0
    hdrr_candidates_seen = 0
    hdrr_artist_candidates = 0
    hdrr_recording_candidates = 0
    self_corroboration_candidates = 0
    for row, track in zip(rows, tracks):
        fid = str(track.file_id)
        candidates = candidates_map.get(fid) or []
        hdrr = [c for c in candidates if _family(c) == _HDRR]
        hdrr_candidates_seen += len(hdrr)
        for candidate in hdrr:
            if hdrr_evidence_kind(candidate) == "recording":
                hdrr_recording_candidates += 1
            else:
                hdrr_artist_candidates += 1
                if len(hdrr) >= 2:
                    self_corroboration_candidates += 1
        suggestions_total += len(row["suggestions"])
        if row["suggestion_evidence_kind"] in kind_counts:
            kind_counts[row["suggestion_evidence_kind"]] += 1

    suggested_values = sorted(
        {row["suggested_subgenre"] for row in rows if row["suggested_subgenre"]}
    )
    try:
        dropdown = build_editable_subgenre_dropdown(existing=suggested_values)
    except Exception as exc:  # noqa: BLE001 - the dropdown is optional, the workflow is not
        dropdown = {"allowed_values": [], "editable": True, "error": f"{type(exc).__name__}: {exc}"}

    summary = {
        "tracks_evaluated": len(rows),
        "tracks_with_hdrr_evidence": sum(1 for row in rows if row["suggestions"]),
        "hdrr_candidates_seen": hdrr_candidates_seen,
        "hdrr_artist_derived_candidates": hdrr_artist_candidates,
        "hdrr_recording_specific_candidates": hdrr_recording_candidates,
        "self_corroboration_candidates": self_corroboration_candidates,
        "suggestions_total": suggestions_total,
        "chosen_suggestions": sum(1 for row in rows if row["suggested_subgenre"]),
        "evidence_kind_counts": kind_counts,
        "recording_specific": kind_counts[EVIDENCE_RECORDING],
        "artist_derived": kind_counts[EVIDENCE_ARTIST],
        "self_corroborated": kind_counts[EVIDENCE_SELF],
        "manual_user": kind_counts[EVIDENCE_USER],
        "conflict_tracks": sum(1 for row in rows if row["conflict"]),
        "hybrid_tracks": sum(1 for row in rows if row["hybrid"]),
        "review_required_tracks": sum(1 for row in rows if row["review_required"]),
        "blocked_tracks": sum(1 for row in rows if row["blocked_reason"]),
        "persistable_tracks": sum(1 for row in rows if row["persistable"]),
        "broad_label_tracks": sum(1 for row in rows if row["broad_labels"]),
        "parent_genre_writes_proposed": 0,
        "subgenre_writes_proposed": 0,
        "writes": 0,
    }

    return {
        "version": SUGGESTED_SUBGENRE_VERSION,
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "writes": 0,
        "database_writes": 0,
        "network_calls": 0,
        "scope": canonical_scope,
        "selection": {
            "mode": "exact_file_ids" if allow else "scope",
            "file_ids": sorted(allow),
            "tracks_evaluated": len(rows),
        },
        "provider": provider,
        "permissions": {
            "parent_genre": {
                "hdrr_permitted": is_provider_field_permitted(_HDRR, "genre"),
                "note": (
                    "HDRR's registry entry permits subgenre only. A subgenre suggestion never grants "
                    "a parent-genre write."
                ),
            },
            "subgenre": {
                "hdrr_permitted": subgenre_permitted,
                "note": "Subgenre stays optional and editable; the operator may type a value.",
            },
        },
        "taxonomy": {
            "hard_dance_parents": sorted(HARD_DANCE_PARENT_GENRES),
            "hard_dance_subgenres": sorted(HARD_DANCE_SUBGENRES),
            "subgenre_parent": {key: SUBGENRE_PARENT[key] for key in sorted(SUBGENRE_PARENT)},
        },
        "dropdown": dropdown,
        "tracks": rows,
        "summary": summary,
        "safety": {
            "no_provider_calls": True,
            "no_sheet_writes": True,
            "no_drive_writes": True,
            "no_database_writes": True,
            "manual_authority_preserved": True,
            "subgenre_optional": True,
            "parent_permission_independent": True,
        },
        "limitations": [
            "HDRR is never contacted; only stored candidates are read.",
            "A suggestion is advice, not a decision. Movement into a subgenre folder still needs the "
            "existing explicitly approved subgenre plan.",
            "An artist-derived hint remains artist-derived even when several HDRR records repeat it.",
            "The flat Sheets dropdown cannot filter by parent; the parent/subgenre pair is validated "
            "server-side before any move.",
        ],
    }


def summarise_suggested_subgenre(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Compact summary for a menu or CLI line."""
    summary = dict(report.get("summary") or {})
    return {
        "version": report.get("version") or SUGGESTED_SUBGENRE_VERSION,
        "scope": report.get("scope") or SCOPE_ALL,
        "summary": summary,
        "read_only": bool(report.get("read_only", True)),
        "writes": int(report.get("writes") or 0),
    }


def suggested_subgenre_lines(report: Mapping[str, Any], limit: int = 8) -> List[str]:
    """Operator-facing lines: counts first, then the most useful examples."""
    summary = report.get("summary") or {}
    lines = [
        (
            f"Suggested Subgenre: {summary.get('chosen_suggestions', 0)} suggestions from "
            f"{summary.get('tracks_evaluated', 0)} tracks (read-only, 0 writes)"
        ),
        (
            f"  evidence: recording-specific {summary.get('recording_specific', 0)}, "
            f"artist-derived {summary.get('artist_derived', 0)}, "
            f"self-corroborated {summary.get('self_corroborated', 0)}, "
            f"manual {summary.get('manual_user', 0)}"
        ),
        (
            f"  conflicts {summary.get('conflict_tracks', 0)}, hybrids {summary.get('hybrid_tracks', 0)}, "
            f"review {summary.get('review_required_tracks', 0)}, blocked {summary.get('blocked_tracks', 0)}"
        ),
    ]
    for row in (report.get("tracks") or []):
        if len(lines) >= 3 + max(0, int(limit)):
            break
        if not row.get("suggested_subgenre"):
            continue
        lines.append(
            f"  {row.get('artist') or '?'} - {row.get('title') or row.get('name') or '?'}: "
            f"{row.get('suggested_subgenre')} ({row.get('suggestion_evidence_kind')}, "
            f"{row.get('suggestion_confidence')}){', review' if row.get('review_required') else ''}"
        )
    return lines
