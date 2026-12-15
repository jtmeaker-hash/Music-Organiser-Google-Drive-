"""Database adapter for the unified authority contract (v2.2.7 Option B consolidation).

This module is the single read-only policy & provenance boundary that converts stored SQLite rows
into contract inputs for every consumer (dashboard, audit, Sheet live planner, Sheet queue,
research planner, and parent routing diagnostics):

* enforces ``licensing.resolve_cleared_families()`` and ``DISABLED_RESEARCH_PROVIDERS`` — keeping
  disabled-by-policy, terms-not-cleared, quota/transient failures, stale acoustics and tempo
  conflicts explicitly separate (F-02);
* lets any independent cleared/eligible source rescue a field when a restricted/disabled provider
  is also present on the same track;
* extracts exact, truthful per-field provenance from the winning eligible evidence (never dropping
  genre/subgenre provenance and never attributing LOW or stale pre-current acoustic rows as
  current reliable ``local_acoustic``);
* enforces ``acoustic_evidence.analyzer_version_supports_field`` (BPM >= 2.0.7, Key >= 2.2.0) on
  both ``local_acoustic`` candidates and persisted acoustic ``field_decisions``;
* enforces integer BPM and ``tempo_resolution.resolve_tempo`` so uncorroborated half/double-tempo
  readings (e.g. Hardstyle/Hardcore/DnB < 110 BPM) are held as ``tempo_conflict`` while corroborated
  octave readings resolve cleanly to an integer BPM;
* uses ``library_scope.membership_role_contract`` so stored ``destination`` and ``vault`` roles both
  normalise to ``vault`` and overlapping/multi-parent rows surface as ``conflict`` (F-11).

Nothing here writes to the database, Google Drive, or Google Sheets.
"""
from __future__ import annotations

import copy
from contextlib import closing
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.base import canonical_provider_family
from .acoustic_evidence import analyzer_version_supports_field
from .authority_contract import (
    HOLD_KEY_RECOVERY_CONFLICT,
    HOLD_PROVIDER_DISABLED,
    HOLD_PROVIDER_TERMS,
    HOLD_STALE_ACOUSTIC,
    HOLD_TEMPO_CONFLICT,
)
from .field_contract import (
    MANUAL_STATES,
    evaluate_stored_candidate_conflicts,
    load_field_authority,
    values_agree,
)
from .library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_UNKNOWN,
    SCOPE_SOURCE,
    SCOPE_VAULT,
    membership_role_contract,
)
from .licensing import is_provider_field_permitted, resolve_cleared_families

LIBRARY_AUTHORITY_VERSION = "v2.2.7_library_authority"

FIELDS: tuple = ("bpm", "key", "genre", "subgenre")
_ACCEPTED_ACOUSTIC_CONFIDENCE = frozenset({"MEDIUM", "HIGH"})


def _chunks(values: Sequence[str], size: int = 400) -> Iterable[List[str]]:
    for start in range(0, len(values), size):
        yield list(values[start : start + size])


def _cand_family(candidate: Any) -> str:
    return canonical_provider_family(
        getattr(candidate, "source_family", "") or getattr(candidate, "provider", "")
    )


def _candidate_supplies_field(candidate: Any, field: str) -> bool:
    if field == "bpm":
        return getattr(candidate, "bpm", None) is not None
    if field == "key":
        return bool(str(getattr(candidate, "key", "") or "").strip())
    if field in ("genre", "subgenre"):
        return bool(getattr(candidate, "genre", None))
    return False


def _acoustic_field_reliable(
    acoustic: Optional[Mapping[str, Any]], field: str
) -> Tuple[bool, str]:
    """Return ``(ok, reason)`` for whether ``acoustic_analyses`` reliably supports ``field``."""
    if not acoustic:
        return True, ""
    status = str(acoustic.get("status") or "completed").strip().lower()
    if status and status != "completed":
        return False, HOLD_STALE_ACOUSTIC
    version = str(acoustic.get("analyzer_version") or "").strip()
    if version and not analyzer_version_supports_field(version, field):
        return False, HOLD_STALE_ACOUSTIC
    conf_col = "bpm_confidence" if field == "bpm" else "key_confidence"
    conf = str(acoustic.get(conf_col) or "").strip().upper()
    if conf and conf not in _ACCEPTED_ACOUSTIC_CONFIDENCE:
        return False, "low_confidence_acoustic"
    return True, ""


def filter_eligible_candidates(
    track: Any,
    candidates: Sequence[Any],
    *,
    cleared_families: Set[str],
    disabled_families: Set[str],
    acoustic: Optional[Mapping[str, Any]] = None,
) -> Tuple[List[Any], Dict[str, List[Dict[str, str]]]]:
    """Filter stored candidates under one shared licensing, policy, version and acoustic contract.

    Returns ``(eligible_candidates, excluded_by_field)``.
    Independent eligible providers remain in ``eligible_candidates`` so they can rescue a field
    even when a restricted/disabled provider is also present on the same track.
    """
    track_ver = str(getattr(getattr(track, "metadata", None), "version", "") or "").strip()
    eligible: List[Any] = []
    excluded_by_field: Dict[str, List[Dict[str, str]]] = {f: [] for f in FIELDS}

    for cand in candidates or []:
        fam = _cand_family(cand)
        reason = ""
        if bool(getattr(cand, "is_stale", False)):
            reason = "stale_evidence"
        else:
            cver = str(getattr(cand, "content_version", "") or "").strip()
            if cver and track_ver and cver != track_ver:
                reason = "content_version_mismatch"
            elif fam in disabled_families:
                reason = HOLD_PROVIDER_DISABLED
            elif fam not in cleared_families:
                reason = HOLD_PROVIDER_TERMS
            elif fam == "wikidata":
                reason = "wikidata_hint_only"

        if reason:
            for field in FIELDS:
                if _candidate_supplies_field(cand, field):
                    excluded_by_field[field].append({"family": fam, "reason": reason})
            continue

        if fam == "local_acoustic" and acoustic:
            bpm_ok, bpm_reason = _acoustic_field_reliable(acoustic, "bpm")
            key_ok, key_reason = _acoustic_field_reliable(acoustic, "key")
            has_bpm = getattr(cand, "bpm", None) is not None
            has_key = bool(str(getattr(cand, "key", "") or "").strip())
            if has_bpm and not bpm_ok:
                excluded_by_field["bpm"].append({"family": fam, "reason": bpm_reason})
            if has_key and not key_ok:
                excluded_by_field["key"].append({"family": fam, "reason": key_reason})
            keep_bpm = has_bpm and bpm_ok
            keep_key = has_key and key_ok
            if not keep_bpm and not keep_key:
                continue
            if (has_bpm and not keep_bpm) or (has_key and not keep_key):
                masked = copy.copy(cand)
                if not keep_bpm:
                    masked.bpm = None
                if not keep_key:
                    masked.key = None
                eligible.append(masked)
                continue

        eligible.append(cand)

    # Cleared-provider ISRC cross-verification (zero network, strictly post-policy filtering):
    # If the track has no embedded ISRC, a single unambiguous cleared MusicBrainz verified ISRC
    # can corroborate or flag a conflict on a cleared HDRR Text-only candidate carrying an ISRC.
    # Disabled/uncleared providers (SonoVault, Audiometa) are already excluded above.
    local_isrc = str(getattr(getattr(track, "metadata", None), "isrc", "") or "").strip().upper()
    if not local_isrc and eligible:
        mb_isrcs = {
            str(getattr(c, "isrc", "") or "").strip().upper()
            for c in eligible
            if _cand_family(c) == "musicbrainz"
            and str(getattr(c, "verification", "") or "") in ("Duration supported", "ISRC supported")
            and str(getattr(c, "isrc", "") or "").strip()
        }
        if len(mb_isrcs) == 1:
            mb_isrc = next(iter(mb_isrcs))
            updated: List[Any] = []
            for c in eligible:
                if (
                    _cand_family(c) == "hdrr"
                    and str(getattr(c, "verification", "") or "") == "Text only"
                    and str(getattr(c, "isrc", "") or "").strip()
                ):
                    c_isrc = str(getattr(c, "isrc", "") or "").strip().upper()
                    cloned = copy.copy(c)
                    meta_copy = dict(getattr(c, "source_metadata", None) or {})
                    if c_isrc == mb_isrc:
                        cloned.verification = "ISRC supported"
                        meta_copy["isrc_cross_verified_via"] = "musicbrainz"
                    else:
                        # Local file has no embedded ISRC; sequential release ISRCs are common across
                        # editions (e.g. Single vs Extended), so surface the discrepancy visibly
                        # without fabricating a local-file ISRC conflict.
                        meta_copy["isrc_cross_provider_mismatch"] = f"hdrr:{c_isrc}!=musicbrainz:{mb_isrc}"
                    cloned.source_metadata = meta_copy
                    updated.append(cloned)
                else:
                    updated.append(c)
            eligible = updated

    return eligible, excluded_by_field


def _track_extras(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Quarantine, staleness, identity and provider audit for exact file IDs."""
    out: Dict[str, Dict[str, Any]] = {}
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return out
    try:
        with closing(db._get_connection()) as conn:
            for chunk in _chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT file_id, artist, title, isrc, duration, quarantined, content_stale, "
                    f"provider_calls_json FROM tracks WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    out[str(row["file_id"])] = {
                        "artist": str(row["artist"] or ""),
                        "title": str(row["title"] or ""),
                        "isrc": str(row["isrc"] or ""),
                        "duration": row["duration"],
                        "quarantined": bool(row["quarantined"]),
                        "content_stale": bool(row["content_stale"]),
                        "provider_calls_json": str(row["provider_calls_json"] or ""),
                    }
    except Exception:  # noqa: BLE001 - a failed read is reported by the caller as unreadable
        return {}
    return out


def _provenance_for(
    field: str,
    *,
    resolved_value: Any,
    durable: Optional[Mapping[str, Any]],
    acoustic: Optional[Mapping[str, Any]],
    candidate_provenance: Optional[Sequence[str]] = None,
) -> List[str]:
    """Classify truthful evidence behind a resolved value.

    Never fabricates ``local_acoustic`` when the stored acoustic row is LOW confidence or uses a
    stale analyzer version for ``field``. Preserves real catalogue / specialist families
    (``discogs``, ``musicbrainz``, ``hdrr``, ``artist_rule``, etc.) from the eligible resolver.
    """
    out: List[str] = []
    for fam in candidate_provenance or ():
        clean = canonical_provider_family(str(fam or ""))
        if not clean or clean == "unknown":
            clean = str(fam or "").strip().lower()
        if not clean:
            continue
        if clean == "local_acoustic":
            ok, _ = _acoustic_field_reliable(acoustic, field)
            if not ok:
                continue
        out.append(clean)

    # Check reliable acoustic row only when the resolver didn't already supply provenance
    # or when acoustic agrees AND passes field currency + confidence.
    row = dict(acoustic or {})
    stored = row.get(field)
    if (
        field in ("bpm", "key")
        and stored is not None
        and str(stored).strip()
        and resolved_value
        and values_agree(field, stored, resolved_value)
    ):
        ok, _ = _acoustic_field_reliable(row, field)
        if ok:
            out.append("local_acoustic")

    reason = str((durable or {}).get("reason") or "").lower()
    if durable and resolved_value and values_agree(field, durable.get("value"), resolved_value):
        if "acoustic" in reason:
            ok, _ = _acoustic_field_reliable(row, field)
            if ok:
                out.append("local_acoustic")
        elif "manual" in reason or "user" in reason:
            out.append("manual")
        else:
            out.append("catalogue")

    return sorted(set(out))


def _pick_block_reason(excluded: Sequence[Mapping[str, str]]) -> str:
    reasons = [str(item.get("reason") or "") for item in excluded if item.get("reason")]
    if HOLD_PROVIDER_DISABLED in reasons:
        return HOLD_PROVIDER_DISABLED
    if HOLD_PROVIDER_TERMS in reasons:
        return HOLD_PROVIDER_TERMS
    if HOLD_STALE_ACOUSTIC in reasons:
        return HOLD_STALE_ACOUSTIC
    return reasons[0] if reasons else ""


def _integer_bpm_text(value: Any) -> str:
    try:
        num = float(value)
        if num > 0:
            return str(int(round(num)))
    except (TypeError, ValueError):
        pass
    return str(value or "").strip()


def load_authority_records(
    db: Any,
    config: Any,
    *,
    scope: str = "all",
    sheet_values: Optional[Mapping[str, Mapping[str, Any]]] = None,
    limit: int = 0,
    completion_report: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Load contract input records for the library using one shared eligibility & provenance policy.

    ``sheet_values`` maps a file ID to ``{field: value}`` read from the live Sheet. Without it, the
    Sheet value is empty and a write is proposed only for an eligible resolved value.

    ``completion_report`` lets a read-only caller pass an already-built
    :func:`musicvault.core.completion.build_completion_report` result (same scope, complete
    records) so one canonical completion pass serves both the completion summary and this
    authority bundle. Omit it for the unchanged default behaviour.
    """
    from .artist_rules import load_artist_rules
    from .completion import build_completion_report
    from .coverage import _disabled_families, decisions as coverage_decisions
    from .rules import hdrr_policy_from_config
    from .tempo_resolution import REVIEW_CLASSES, resolve_tempo

    report = dict(completion_report) if completion_report is not None else build_completion_report(
        db, config, scope=scope, include_records=True
    )
    tracks = list(report.get("tracks") or [])
    if int(limit or 0) > 0:
        tracks = tracks[: int(limit)]
    ids = [str(track.get("file_id") or "") for track in tracks if track.get("file_id")]
    authority = load_field_authority(db, ids)
    extras = _track_extras(db, ids)
    memberships = load_membership_contracts(db, ids)
    sheet_map = dict(sheet_values or {})

    with closing(db._get_connection()) as lic_conn:
        cleared_families, licensing_audit = resolve_cleared_families(config, conn=lic_conn)
    disabled_families = set(_disabled_families(config))

    try:
        artist_rules = load_artist_rules(db=db, config=config, active_only=True)
    except Exception:
        artist_rules = []
    hdrr_policy = hdrr_policy_from_config(config)

    track_objs = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    candidates_map = db.get_candidates_map(ids) if ids else {}
    key_states_by_id: Dict[str, Any] = {}
    if ids:
        try:
            from .key_recovery import collect_key_states

            key_states_by_id = {
                ks.file_id: ks
                for ks in collect_key_states(config, db, scope=scope, file_ids=ids)
            }
        except Exception:  # noqa: BLE001
            key_states_by_id = {}

    records: List[Dict[str, Any]] = []
    for track in tracks:
        fid = str(track.get("file_id") or "")
        if not fid:
            continue
        extra = extras.get(fid) or {}
        fields_in = dict(track.get("fields") or {})
        decisions_db = dict((authority.get("decisions") or {}).get(fid) or {})
        locks = dict((authority.get("locks") or {}).get(fid) or {})
        conflicts = dict((authority.get("conflicts") or {}).get(fid) or {})
        acoustic = dict((authority.get("acoustic") or {}).get(fid) or {})
        sheet_row = dict(sheet_map.get(fid) or {})
        membership = memberships.get(fid) or membership_role_contract([])

        track_obj = track_objs.get(fid)
        raw_candidates = candidates_map.get(fid, [])
        eligible_candidates, excluded_by_field = (
            filter_eligible_candidates(
                track_obj,
                raw_candidates,
                cleared_families=cleared_families,
                disabled_families=disabled_families,
                acoustic=acoustic,
            )
            if track_obj is not None
            else ([], {f: [] for f in FIELDS})
        )

        # Re-run the canonical resolver over ONLY eligible, cleared, current candidates so an
        # independent eligible source cleanly rescues a field and provides truthful provenance.
        eligible_decisions: Dict[str, Dict[str, Any]] = {}
        stored_conflicts: Dict[str, Dict[str, Any]] = {}
        if track_obj is not None:
            eligible_decisions, _ = coverage_decisions(
                track_obj,
                eligible_candidates,
                {},
                artist_rules=artist_rules,
                hdrr_policy=hdrr_policy,
            )
            stored_conflicts = evaluate_stored_candidate_conflicts(
                track_obj,
                raw_candidates,
                artist_rules=artist_rules,
                hdrr_policy=hdrr_policy,
                sheet_genre=str(sheet_row.get("genre") or ""),
                sheet_subgenre=str(sheet_row.get("subgenre") or ""),
                key_recovery_state=key_states_by_id.get(fid),
            )

        fields: Dict[str, Dict[str, Any]] = {}
        provider_allowed: Dict[str, bool] = {}
        provider_block_reason: Dict[str, str] = {}
        tempo_diagnostic: Dict[str, Any] = {}

        # Resolve genre & subgenre first so tempo_resolution has the eligible genre context.
        for name in ("genre", "subgenre", "bpm", "key"):
            unfiltered_entry = dict(fields_in.get(name) or {})
            unfiltered_val = unfiltered_entry.get("value") if unfiltered_entry.get("resolved") else ""
            durable = decisions_db.get(name)
            dec = dict(eligible_decisions.get(name) or {})
            dec_val = str(dec.get("value") or "").strip()
            dec_conf = str(dec.get("confidence") or "").upper()
            dec_state = str(dec.get("state") or "").lower()
            dec_prov = list(dec.get("provenance") or [])
            dec_usable = bool(dec_val) and dec_conf in ("HIGH", "MEDIUM") and dec_state != "conflicting"

            # Verify every contributing provenance family is permitted for this field under licensing.
            permitted_prov = [
                fam
                for fam in dec_prov
                if (
                    canonical_provider_family(fam) in cleared_families
                    and canonical_provider_family(fam) not in disabled_families
                    and is_provider_field_permitted(fam, name)
                )
            ]
            if dec_usable and dec_prov and not permitted_prov:
                # Evidence came from a provider not permitted to persist this specific field
                # (e.g., HDRR-only parent genre without Discogs/MusicBrainz corroboration).
                dec_usable = False
                excluded_by_field[name].append(
                    {"family": dec_prov[0], "reason": HOLD_PROVIDER_TERMS}
                )

            resolved = dec_val if dec_usable else ""
            confidence = dec_conf if dec_usable else ""
            used_prov = permitted_prov if dec_usable else []
            allowed = True
            block_reason = ""

            # Check durable decision if eligible candidates didn't resolve the field (or durable exists).
            if durable:
                dur_val = str(durable.get("value") or "").strip()
                dur_reason = str(durable.get("reason") or "").lower()
                dur_state = str(durable.get("state") or "").upper()
                is_durable_acoustic = "acoustic" in dur_reason and dur_state not in (
                    "USER_LOCKED",
                    "MANUAL_OVERRIDE",
                    "MANUAL",
                )
                if is_durable_acoustic and not resolved:
                    ac_ok, ac_reason = _acoustic_field_reliable(acoustic, name)
                    if not ac_ok:
                        # Stale pre-current acoustic field_decision (e.g. 2.0.7 key) must NOT be
                        # written as current reliable evidence unless rescued by another source.
                        allowed = False
                        block_reason = HOLD_STALE_ACOUSTIC
                        durable = None  # prevent authority_contract from promoting stale value
                    else:
                        resolved = dur_val
                        confidence = str(durable.get("level") or confidence or "MEDIUM").upper()
                        used_prov = ["local_acoustic"]
                elif not resolved and dur_val:
                    resolved = dur_val
                    confidence = str(durable.get("level") or confidence or "MEDIUM").upper()

            # If unfiltered had a value (or restricted candidates existed) and nothing eligible rescued it,
            # preserve the exact policy/licensing/acoustic block reason instead of generic no_resolved_value.
            if not resolved and allowed and excluded_by_field.get(name):
                picked = _pick_block_reason(excluded_by_field[name])
                if picked in (HOLD_PROVIDER_DISABLED, HOLD_PROVIDER_TERMS, HOLD_STALE_ACOUSTIC):
                    allowed = False
                    block_reason = picked
            elif not resolved and allowed and unfiltered_val:
                # Fallback when completion had a value that dropped out after policy filtering
                allowed = False
                block_reason = _pick_block_reason(excluded_by_field.get(name) or []) or HOLD_PROVIDER_TERMS

            if name == "bpm" and resolved:
                resolved = _integer_bpm_text(resolved)
                # Run canonical tempo_resolution check for octave / half-tempo / weak evidence safety
                el_genre = str((fields.get("genre") or {}).get("resolved_value") or "")
                el_sub = str((fields.get("subgenre") or {}).get("resolved_value") or "")
                # Also consider current Sheet genre if no eligible resolved genre exists
                eff_genre = el_genre or str(sheet_row.get("genre") or "")
                eff_sub = el_sub or str(sheet_row.get("subgenre") or "")
                cand_bpms = [
                    {"family": _cand_family(c), "bpm": float(c.bpm)}
                    for c in eligible_candidates
                    if getattr(c, "bpm", None) is not None and float(c.bpm) > 0
                ]
                primary_fam = used_prov[0] if used_prov else ("local_acoustic" if acoustic else "catalogue")
                embedded_bpm = getattr(getattr(track_obj, "metadata", None), "embedded_bpm", None)
                ac_ver = str(acoustic.get("analyzer_version") or "").strip()
                ac_current = analyzer_version_supports_field(ac_ver, "bpm") if (ac_ver and primary_fam == "local_acoustic") else True
                t_res = resolve_tempo(
                    resolved,
                    evidence={
                        "genre": eff_genre,
                        "subgenre": eff_sub,
                        "primary_family": primary_fam,
                        "candidate_values": cand_bpms,
                        "embedded_bpm": embedded_bpm,
                        "confidence": confidence or "MEDIUM",
                        "prominence": acoustic.get("bpm_prominence") if primary_fam == "local_acoustic" else None,
                        "window_spread": acoustic.get("bpm_window_spread") if primary_fam == "local_acoustic" else None,
                        "raw_bpm": acoustic.get("raw_bpm") if primary_fam == "local_acoustic" else None,
                        "octave_corrected": bool(acoustic.get("octave_corrected")) if primary_fam == "local_acoustic" else False,
                        "analyser_current": ac_current,
                    },
                )
                tempo_diagnostic = t_res
                action = str(t_res.get("action") or "keep")
                if action in ("correct_double", "correct_half") and t_res.get("bpm"):
                    resolved = str(int(t_res["bpm"]))
                elif action == "review" and str(t_res.get("ambiguity_class") or "") in REVIEW_CLASSES:
                    allowed = False
                    block_reason = HOLD_TEMPO_CONFLICT
                    resolved = ""

            # Enforce material stored-evidence / dedicated key-recovery conflicts across all
            # non-stale stored candidates (vetoing promotion without promoting disabled providers).
            # Authoritative explicit manual locks remain protected.
            has_manual_lock = bool(
                (locks.get(name) and str((locks.get(name) or {}).get("value") or "").strip())
                or (
                    durable
                    and str(durable.get("value") or "").strip()
                    and str(durable.get("state") or "").upper() in MANUAL_STATES
                )
            )
            sc_for_field = stored_conflicts.get(name)
            if (
                name == "bpm"
                and not sc_for_field
                and resolved
                and "_bpm_full_resolved" in stored_conflicts
                and not values_agree("bpm", stored_conflicts["_bpm_full_resolved"].get("value"), resolved)
            ):
                sc_for_field = {
                    "code": HOLD_TEMPO_CONFLICT,
                    "reason": (
                        "proposed BPM disagrees with full stored recording-supported BPM evidence "
                        f"({resolved} vs {stored_conflicts['_bpm_full_resolved'].get('value')})"
                    ),
                }
            if sc_for_field and not has_manual_lock:
                allowed = False
                block_reason = str(sc_for_field.get("code") or HOLD_TEMPO_CONFLICT)
                if name == "key":
                    block_reason = HOLD_KEY_RECOVERY_CONFLICT
                resolved = ""
                durable = None

            provenance = (
                _provenance_for(
                    name,
                    resolved_value=resolved,
                    durable=durable,
                    acoustic=acoustic,
                    candidate_provenance=used_prov,
                )
                if resolved
                else []
            )

            provider_allowed[name] = allowed
            if block_reason:
                provider_block_reason[name] = block_reason

            fields[name] = {
                "candidate_value": resolved,
                "confidence": confidence,
                "provenance": provenance,
                "resolved_value": resolved,
                "durable": durable,
                "manual_lock": locks.get(name),
                "sheet_value": sheet_row.get(name, ""),
                "conflicts": conflicts.get(name) or [],
                "excluded_candidates": list(excluded_by_field.get(name) or []),
                "unfiltered_value": str(unfiltered_val or ""),
            }

        # Duration alone is never recording identity: require artist + title and non-stale content.
        identity_verified = bool(
            str(extra.get("artist") or "").strip() and str(extra.get("title") or "").strip()
        ) and not bool(extra.get("content_stale"))

        pending_genre: List[str] = []
        pending_other: List[str] = []
        try:
            from .eligibility import provider_activity

            activity = provider_activity(
                SimpleNamespace(provider_calls_json=extra.get("provider_calls_json") or "")
            )
            pending_genre = list(activity.get("pending_parent") or [])
            pending_other = list(activity.get("pending_unrelated") or [])
        except Exception:  # noqa: BLE001 - a provider audit is optional context
            pending_genre = []
            pending_other = []

        records.append(
            {
                "file_id": fid,
                "name": track.get("name"),
                "fields": fields,
                "provider_allowed": provider_allowed,
                "provider_block_reason": provider_block_reason,
                "tempo_diagnostic": tempo_diagnostic,
                "identity_verified": identity_verified,
                "quarantined": bool(extra.get("quarantined")),
                "authority_read_ok": bool(authority.get("complete", True)),
                "pending_genre_authority": pending_genre,
                "pending_unrelated_providers": pending_other,
                "placement": track.get("placement"),
                "location": track.get("location"),
                "membership": membership,
                "research_state": track.get("research_state"),
                "acoustic": acoustic,
            }
        )
    return {
        "version": LIBRARY_AUTHORITY_VERSION,
        "scope": scope,
        "tracks": records,
        "denominator": len(records),
        "cleared_families": sorted(cleared_families),
        "disabled_families": sorted(disabled_families),
        "licensing_audit": licensing_audit,
        "authority_tables": dict(authority.get("tables") or {}),
        "authority_complete": bool(authority.get("complete", True)),
        "authority_errors": list(authority.get("errors") or []),
    }


def key_provenance_records(loaded: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Key provenance rows for the correction plan."""
    out: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        key = (record.get("fields") or {}).get("key") or {}
        acoustic = record.get("acoustic") or {}
        out.append(
            {
                "file_id": record.get("file_id"),
                "field": "key",
                "value": key.get("resolved_value"),
                "provenance": key.get("provenance") or [],
                "analyzer_version": acoustic.get("analyzer_version"),
                "acoustic_value": acoustic.get("key"),
            }
        )
    return out


def acoustic_plan_records(loaded: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Track rows for the acoustic mode planner."""
    out: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        fields = record.get("fields") or {}
        acoustic = record.get("acoustic") or {}
        out.append(
            {
                "file_id": record.get("file_id"),
                "fields": {
                    name: {"resolved": bool((fields.get(name) or {}).get("resolved_value"))}
                    for name in ("bpm", "key")
                },
                "catalogue_sufficient": {
                    name: bool(
                        (fields.get(name) or {}).get("resolved_value")
                        and "local_acoustic" not in ((fields.get(name) or {}).get("provenance") or [])
                    )
                    for name in ("bpm", "key")
                },
                "analysis": acoustic,
            }
        )
    return out


def load_research_inputs(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Stored provider audit and reusable cached values for exact file IDs."""
    import json

    out: Dict[str, Dict[str, Any]] = {}
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return out
    try:
        with closing(db._get_connection()) as conn:
            for chunk in _chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT file_id, provider_calls_json FROM tracks "
                    f"WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    try:
                        states = json.loads(str(row["provider_calls_json"] or "{}"))
                    except (TypeError, ValueError):
                        states = {}
                    out.setdefault(str(row["file_id"]), {})["provider_states"] = (
                        states if isinstance(states, dict) else {}
                    )
                for row in conn.execute(
                    "SELECT file_id, bpm, key, genre_json FROM candidates "
                    f"WHERE is_stale = 0 AND file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    entry = out.setdefault(str(row["file_id"]), {})
                    cache = entry.setdefault("cache", {})
                    if row["bpm"] is not None and "bpm" not in cache:
                        cache["bpm"] = row["bpm"]
                    if str(row["key"] or "").strip() and "key" not in cache:
                        cache["key"] = str(row["key"])
                    if str(row["genre_json"] or "").strip() and "genre" not in cache:
                        cache["genre"] = str(row["genre_json"])
    except Exception:  # noqa: BLE001
        return out
    return out


def load_membership_contracts(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Canonical membership contract per exact file ID (F-11)."""
    grouped: Dict[str, List[Dict[str, str]]] = {}
    ids = [str(fid) for fid in file_ids if str(fid).strip()]
    if not ids:
        return {}
    try:
        with closing(db._get_connection()) as conn:
            for chunk in _chunks(ids):
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT file_id, role, parent_id FROM root_membership "
                    f"WHERE file_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall():
                    grouped.setdefault(str(row["file_id"]), []).append(
                        {"role": str(row["role"] or ""), "parent_id": str(row["parent_id"] or "")}
                    )
    except Exception:  # noqa: BLE001
        return {}
    return {fid: membership_role_contract(grouped.get(fid, [])) for fid in ids}


def load_current_folders(db: Any, file_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Canonical current membership/folder map per exact file ID (maps destination -> vault)."""
    contracts = load_membership_contracts(db, file_ids)
    out: Dict[str, Dict[str, Any]] = {}
    for fid, contract in contracts.items():
        entry: Dict[str, Any] = {
            "role": contract["role"],
            "raw_roles": contract["raw_roles"],
            "conflict": contract["conflict"],
            "detail": contract["detail"],
        }
        if contract["source_parent_id"]:
            entry[SCOPE_SOURCE] = contract["source_parent_id"]
        if contract["vault_parent_id"]:
            entry[SCOPE_VAULT] = contract["vault_parent_id"]
            entry["destination"] = contract["vault_parent_id"]
        out[fid] = entry
    return out


def research_plan_records(
    loaded: Mapping[str, Any],
    research_inputs: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Track rows for the field-specific research planner."""
    inputs = dict(research_inputs or {})
    out: List[Dict[str, Any]] = []
    for record in loaded.get("tracks") or []:
        fields = record.get("fields") or {}
        fid = str(record.get("file_id") or "")
        stored = dict(inputs.get(fid) or {})
        out.append(
            {
                "file_id": fid,
                "fields": {
                    name: {"resolved": bool((fields.get(name) or {}).get("resolved_value"))}
                    for name in FIELDS
                },
                "identity_verified": bool(record.get("identity_verified")),
                "provider_states": dict(stored.get("provider_states") or {}),
                "cache": dict(stored.get("cache") or {}),
                "attempts": {},
                "new_strategy": {},
            }
        )
    return out
