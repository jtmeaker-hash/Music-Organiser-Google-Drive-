"""v2.2.4 key provenance audit and reversible remediation (read-only by default).

Production finding: key recovery persisted 75 durable key decisions and a fresh audit recognised all
75, but every applied record named "Local Acoustic DSP" while being read as recording-verified
catalogue evidence.

Root cause (see :mod:`musicvault.core.key_recovery`): the local acoustic candidate is created with
``verification="ISRC supported"`` or ``"Duration supported"`` because the *file* carries an ISRC or a
duration. That label describes the file's identity. It does not describe an independent catalogue
corroboration. Treating it as one let a first-party measurement pose as catalogue evidence, and the
decision reason recorded the measurement's provider name.

This module answers, for every stored key decision, one question: *does the stored attribution match
the evidence that actually supports this value?*

Classifications
---------------
``valid``                       the stored value is supported and the attribution names that support
``provenance_correction_required`` the value is supported but the attribution names the wrong class
``reanalysis_required``         only stale acoustic evidence supports the value; a new analysis is needed
``unresolved``                  nothing in the stored evidence supports the value

The audit never writes. :func:`build_key_provenance_remediation_plan` and
:func:`apply_key_provenance_remediation` rewrite a *reason text* only, after an exact digest
approval, with a journal that keeps the original text. No decision is ever deleted, and no key value
and no BPM value is ever changed.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..providers.base import canonical_provider_family
from .acoustic_evidence import analyzer_version_supports_field
from .camelot import CONFIDENCE_RANK, canonical_camelot, keys_conflict
from .provider_registry import get_provider
from .key_recovery import (
    EVIDENCE_CLASS_ACOUSTIC,
    EVIDENCE_CLASS_CATALOGUE,
    EVIDENCE_CLASS_MIXED,
    EVIDENCE_CLASS_EMBEDDED,
    EVIDENCE_CLASS_MANUAL,
    is_first_party_evidence,
)

KEY_PROVENANCE_VERSION = "v2.2.4"
KEY_PROVENANCE_MODE = "key_provenance_remediation_plan"
KEY_APPLY_ENABLED = "KEY_RECOVERY_APPLY_ENABLED"

ACCEPTED_CONFIDENCES = ("HIGH", "MEDIUM")
STRONG_VERIFICATIONS = ("ISRC supported", "Duration supported")
KEY_ANALYZER_MIN_VERSION = "2.2.0"

CLASS_VALID = "valid"
CLASS_PROVENANCE_CORRECTION = "provenance_correction_required"
CLASS_REANALYSIS = "reanalysis_required"
CLASS_UNRESOLVED = "unresolved"

CLASSES = (CLASS_VALID, CLASS_PROVENANCE_CORRECTION, CLASS_REANALYSIS, CLASS_UNRESOLVED)

_REASON_PREFIXES = ("key_recovery:", "key_only_recovery:", "key_provenance:", "manual_lock:")


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _confidence(value: Any, default: str = "LOW") -> str:
    text = str(value or "").strip().upper()
    return text if text in CONFIDENCE_RANK else default


def _persistence_allowed(config: Any, family: str, provider: str = "") -> bool:
    capability = get_provider(family) or get_provider(provider)
    if capability is None or capability.persistence != "terms_gated":
        return True
    if config is None:
        return False
    if bool(getattr(config, "provider_terms_cleared", False)):
        return True
    try:
        from .licensing import resolve_cleared_families

        cleared, _audit = resolve_cleared_families(config)
        families = {str(item).strip().lower() for item in cleared}
        return "*" in families or str(family or "").strip().lower() in families
    except Exception:
        return False


def _load_decisions(db: Any, file_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    clauses = ["fd.field_name = 'key'"]
    params: List[Any] = []
    ids = [str(fid) for fid in (file_ids or []) if str(fid).strip()]
    if ids:
        clauses.append(f"fd.file_id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)
    with db._get_connection() as conn:
        rows = conn.execute(
            "SELECT fd.file_id, fd.value, fd.level, fd.state, fd.reason, fd.updated_utc, "
            "t.name, t.artist, t.title, t.version, "
            "EXISTS (SELECT 1 FROM manual_field_locks l WHERE l.file_id = fd.file_id "
            "        AND l.field_name = 'key') AS manual_locked "
            "FROM field_decisions fd LEFT JOIN tracks t ON t.file_id = fd.file_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY fd.file_id",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def _load_acoustic(db: Any, ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    values = [str(fid) for fid in ids if str(fid).strip()]
    if not values:
        return out
    with db._get_connection() as conn:
        for start in range(0, len(values), 400):
            chunk = values[start : start + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT file_id, status, key, key_confidence, analyzer_version, content_version, "
                "bpm, bpm_confidence "
                f"FROM acoustic_analyses WHERE file_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out[str(row["file_id"])] = dict(row)
    return out


def _candidate_evidence(
    candidates: Sequence[Any], *, track_version: str, config: Any
) -> List[Dict[str, Any]]:
    """Describe stored key evidence without trusting a first-party label as catalogue support."""
    evidence: List[Dict[str, Any]] = []
    for candidate in candidates:
        key = canonical_camelot(getattr(candidate, "key", None))
        if not key:
            continue
        family = canonical_provider_family(
            str(getattr(candidate, "source_family", "") or getattr(candidate, "provider", "") or "")
        )
        provider = str(getattr(candidate, "provider", "") or "")
        meta = getattr(candidate, "source_metadata", {}) or {}
        verification = str(getattr(candidate, "verification", "") or "")
        content_version = str(getattr(candidate, "content_version", "") or "")
        version_compatible = not (content_version and track_version) or content_version == track_version
        first_party = is_first_party_evidence(family, provider)
        identity_verified = bool(
            verification in STRONG_VERIFICATIONS and not first_party and version_compatible
        )
        confidence = _confidence(
            meta.get("key_confidence")
            or (get_provider(family).key_confidence_ceiling if get_provider(family) else "MEDIUM")
        )
        evidence.append(
            {
                "key": key,
                "family": family,
                "provider": provider,
                "verification": verification,
                "confidence": confidence,
                "content_version": content_version,
                "version_compatible": version_compatible,
                "first_party": first_party,
                "evidence_class": EVIDENCE_CLASS_ACOUSTIC if first_party else EVIDENCE_CLASS_CATALOGUE,
                "identity_verified": identity_verified,
                "persistence_allowed": _persistence_allowed(config, family, provider),
                "accepted": bool(
                    (identity_verified or first_party)
                    and version_compatible
                    and confidence in ACCEPTED_CONFIDENCES
                ),
                "stale": bool(getattr(candidate, "is_stale", False)),
            }
        )
    return evidence


def _parse_stored_reason(reason: str) -> Dict[str, Any]:
    """Read the class and families a stored decision reason claims (never trusting them)."""
    text = str(reason or "").strip()
    lowered = text.casefold()
    family_tokens = (
        "local_acoustic",
        "audiometa",
        "sonovault",
        "musicbrainz",
        "acousticbrainz",
        "discogs",
        "hdrr",
        "getsongbpm",
        "embedded_tag",
        "manual_lock",
    )
    families = [token for token in family_tokens if token in lowered]
    if "local acoustic dsp" in lowered and "local_acoustic" not in families:
        families.append("local_acoustic")
    if lowered.startswith("manual_lock:") or "manual_lock" in families:
        evidence_class = EVIDENCE_CLASS_MANUAL
    elif lowered.startswith("embedded_tag:"):
        evidence_class = EVIDENCE_CLASS_EMBEDDED
    elif "acoustic+catalogue" in lowered:
        evidence_class = EVIDENCE_CLASS_MIXED
    elif "catalogue" in lowered:
        evidence_class = EVIDENCE_CLASS_CATALOGUE
    elif "local_acoustic" in families or "local acoustic dsp" in lowered or "acoustic" in lowered:
        evidence_class = EVIDENCE_CLASS_ACOUSTIC
    elif lowered.startswith(("provider:", "key_recovery:provider:", "key_only_recovery:provider:")):
        # A bare provider prefix names no class; the family token decides, and an empty family stays
        # unknown so the audit never awards catalogue credit on a guess.
        evidence_class = EVIDENCE_CLASS_CATALOGUE if families else ""
    else:
        evidence_class = ""
    claims_recording_verified = bool(
        evidence_class in (EVIDENCE_CLASS_CATALOGUE, EVIDENCE_CLASS_MIXED)
        and any(token in text for token in STRONG_VERIFICATIONS)
    )
    return {
        "raw": text,
        "evidence_class": evidence_class,
        "families": families,
        "claims_recording_verified": claims_recording_verified,
    }


def _reason_for(evidence_class: str, family: str, verification: str, confidence: str) -> str:
    label = f"{evidence_class}:{family or 'unknown'}:{verification or 'own_file'}:{confidence or 'UNKNOWN'}"
    return f"key_provenance:{label}"[:300]


def _classify(
    decision: Mapping[str, Any],
    *,
    acoustic: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    manual_locked: bool,
) -> Dict[str, Any]:
    stored_key = canonical_camelot(decision.get("value"))
    state = str(decision.get("state") or "").strip().upper()
    stored = _parse_stored_reason(str(decision.get("reason") or ""))

    acoustic_key = canonical_camelot(acoustic.get("key"))
    acoustic_version = str(acoustic.get("analyzer_version") or "")
    acoustic_current = bool(
        acoustic_key
        and str(acoustic.get("status") or "") == "completed"
        and analyzer_version_supports_field(acoustic_version, "key")
    )
    acoustic_confidence = _confidence(acoustic.get("key_confidence"))
    acoustic_supports = bool(
        acoustic_key and stored_key and not keys_conflict(acoustic_key, stored_key)
    )

    catalogue_support = [
        item
        for item in evidence
        if item.get("identity_verified")
        and item.get("persistence_allowed")
        and not item.get("stale")
        and stored_key
        and not keys_conflict(item["key"], stored_key)
        and item.get("confidence") in ACCEPTED_CONFIDENCES
    ]
    # A first-party candidate measures this exact file. It is real acoustic support, and it is never
    # catalogue support, whatever identity label the candidate carries.
    first_party_support = [
        item
        for item in evidence
        if item.get("first_party")
        and item.get("version_compatible")
        and not item.get("stale")
        and stored_key
        and not keys_conflict(item["key"], stored_key)
        and item.get("confidence") in ACCEPTED_CONFIDENCES
    ]
    acoustic_usable = bool(
        (acoustic_supports and acoustic_current and acoustic_confidence in ACCEPTED_CONFIDENCES)
        or first_party_support
    )
    acoustic_stale = bool(
        acoustic_supports and acoustic_key and not acoustic_current and not first_party_support
    )

    best_catalogue = sorted(
        catalogue_support,
        key=lambda item: (
            CONFIDENCE_RANK.get(str(item.get("confidence") or "LOW"), 1),
            str(item.get("family") or ""),
        ),
        reverse=True,
    )[0] if catalogue_support else None

    def result(name: str, rationale: str, target_reason: str = "") -> Dict[str, Any]:
        return {
            "classification": name,
            "rationale": rationale,
            "evidence_class": (
                EVIDENCE_CLASS_MIXED
                if best_catalogue and acoustic_usable
                else EVIDENCE_CLASS_CATALOGUE
                if best_catalogue
                else EVIDENCE_CLASS_ACOUSTIC
                if acoustic_usable
                else ""
            ),
            "supporting_catalogue_families": sorted(
                {str(item.get("family") or "") for item in catalogue_support}
            ),
            "acoustic_support": {
                "supported": acoustic_supports,
                "current_for_key": acoustic_current,
                "confidence": acoustic_confidence,
                "analyzer_version": acoustic_version,
            },
            "stored_attribution": stored,
            "suggested_reason": target_reason,
            "value_unchanged": True,
        }

    if manual_locked or state == "USER_LOCKED" or stored["evidence_class"] == EVIDENCE_CLASS_MANUAL:
        return result(
            CLASS_VALID,
            "a manual or user-locked key is authoritative and needs no evidence attribution",
        )
    if not stored_key:
        return result(CLASS_UNRESOLVED, "the stored decision holds no usable Camelot key")

    if best_catalogue is not None:
        target = _reason_for(
            EVIDENCE_CLASS_MIXED if acoustic_usable else EVIDENCE_CLASS_CATALOGUE,
            str(best_catalogue.get("family") or ""),
            str(best_catalogue.get("verification") or ""),
            str(best_catalogue.get("confidence") or ""),
        )
        catalogue_family = str(best_catalogue.get("family") or "")
        if stored["evidence_class"] in (EVIDENCE_CLASS_CATALOGUE, EVIDENCE_CLASS_MIXED):
            if catalogue_family and catalogue_family not in stored["families"]:
                return result(
                    CLASS_PROVENANCE_CORRECTION,
                    f"the value is catalogue-supported by {catalogue_family}, but the stored reason "
                    f"names {', '.join(stored['families']) or 'no family'}",
                    target,
                )
            return result(
                CLASS_VALID,
                f"recording-verified catalogue evidence from {catalogue_family} supports the stored value",
            )
        # The production case: an acoustic or bare provider label on a catalogue-supported value.
        return result(
            CLASS_PROVENANCE_CORRECTION,
            f"the value is supported by recording-verified {catalogue_family} evidence, but the stored "
            f"reason reads '{stored['raw'] or 'empty'}' and names {stored['evidence_class'] or 'no class'}",
            target,
        )

    if acoustic_usable:
        target = _reason_for(
            EVIDENCE_CLASS_ACOUSTIC, "local_acoustic", "own_file", acoustic_confidence
        )
        if stored["evidence_class"] == EVIDENCE_CLASS_ACOUSTIC:
            return result(
                CLASS_VALID,
                "current first-party acoustic evidence supports the value and the reason says acoustic",
            )
        return result(
            CLASS_PROVENANCE_CORRECTION,
            "only first-party acoustic evidence supports the value, so it must never be labelled "
            f"catalogue or recording-verified (stored reason: '{stored['raw'] or 'empty'}')",
            target,
        )

    if acoustic_stale:
        return result(
            CLASS_REANALYSIS,
            f"only acoustic evidence from analyzer {acoustic_version or 'unknown'} supports the value; "
            f"the key path requires {KEY_ANALYZER_MIN_VERSION} or newer",
        )

    return result(
        CLASS_UNRESOLVED,
        "no current acoustic or recording-verified catalogue evidence supports the stored value",
    )


def audit_key_decisions(
    db: Any,
    config: Any = None,
    *,
    file_ids: Optional[Sequence[str]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Audit every stored key decision. Read-only: ``writes`` is always 0."""
    decisions = _load_decisions(db, file_ids)
    ids = [str(row["file_id"]) for row in decisions]
    acoustic = _load_acoustic(db, ids)
    candidates = db.get_candidates_map(ids, include_stale=True) if ids else {}

    items: List[Dict[str, Any]] = []
    for row in decisions:
        fid = str(row["file_id"])
        evidence = _candidate_evidence(
            candidates.get(fid, []) or [],
            track_version=str(row.get("version") or ""),
            config=config,
        )
        classification = _classify(
            row,
            acoustic=acoustic.get(fid) or {},
            evidence=evidence,
            manual_locked=bool(row.get("manual_locked")),
        )
        items.append(
            {
                "file_id": fid,
                "name": str(row.get("name") or ""),
                "artist": str(row.get("artist") or ""),
                "title": str(row.get("title") or ""),
                "key": canonical_camelot(row.get("value")),
                "level": str(row.get("level") or ""),
                "state": str(row.get("state") or ""),
                "stored_reason": str(row.get("reason") or ""),
                "updated_utc": str(row.get("updated_utc") or ""),
                "manual_locked": bool(row.get("manual_locked")),
                **classification,
                "candidate_evidence": evidence,
            }
        )

    counts = {name: 0 for name in CLASSES}
    for item in items:
        counts[item["classification"]] = counts.get(item["classification"], 0) + 1

    # Resolver-verified keys that are not stored. This is a read-only count over the same evidence;
    # it never creates a decision.
    stored_ids = {item["file_id"] for item in items}
    not_stored: List[Dict[str, Any]] = []
    resolver_error = ""
    if config is not None:
        try:
            from .key_recovery import collect_key_states

            states = collect_key_states(config, db, scope="all", now_utc=now_utc)
            for state in states:
                if state.file_id in stored_ids or state.manual_locked:
                    continue
                if state.status != "verified" or not state.current_key:
                    continue
                not_stored.append(
                    {
                        "file_id": state.file_id,
                        "name": state.name,
                        "key": state.current_key,
                        "confidence": state.confidence,
                        "provenance": state.provenance,
                        "evidence_class": str(
                            state.provenance_detail.get("evidence_class") or ""
                        ),
                    }
                )
        except Exception as exc:  # reported, never guessed
            resolver_error = f"{type(exc).__name__}: {exc}"

    payload: Dict[str, Any] = {
        "version": KEY_PROVENANCE_VERSION,
        "mode": "key_provenance_audit",
        "generated_utc": _utc_iso(now_utc),
        "read_only": True,
        "writes": 0,
        "database_writes": 0,
        "decisions_audited": len(items),
        "counts": counts,
        "items": items,
        "counts_by_evidence_class": _count_by(items, "evidence_class"),
        "resolver_verified_not_stored": len(not_stored),
        "resolver_verified_not_stored_items": not_stored[:50],
        "resolver_verified_not_stored_error": resolver_error,
        "misattributed": [
            item
            for item in items
            if item["classification"] == CLASS_PROVENANCE_CORRECTION
        ][:50],
        "reanalysis": [item for item in items if item["classification"] == CLASS_REANALYSIS][:50],
        "unresolved": [item for item in items if item["classification"] == CLASS_UNRESOLVED][:50],
        "note": (
            "A first-party acoustic measurement is own-file evidence. Its 'ISRC supported' or "
            "'Duration supported' label describes the file identity, never an independent catalogue "
            "corroboration."
        ),
    }
    payload["audit_sha256"] = _digest(
        {
            "version": payload["version"],
            "mode": payload["mode"],
            "items": [
                {
                    "file_id": item["file_id"],
                    "key": item["key"],
                    "stored_reason": item["stored_reason"],
                    "classification": item["classification"],
                }
                for item in items
            ],
        }
    )
    return payload


def _count_by(items: Sequence[Mapping[str, Any]], field_name: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in items:
        value = str(item.get(field_name) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def build_key_provenance_remediation_plan(
    db: Any,
    audit: Mapping[str, Any],
    *,
    approve_classes: Sequence[str] = (CLASS_PROVENANCE_CORRECTION,),
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a separately approvable, digest-bound plan that rewrites reason text only."""
    wanted = tuple(str(name) for name in approve_classes)
    items: List[Dict[str, Any]] = []
    for item in audit.get("items") or audit.get("misattributed") or []:
        if str(item.get("classification") or "") not in wanted:
            continue
        suggested = str(item.get("suggested_reason") or "")
        if not suggested:
            continue
        items.append(
            {
                "file_id": str(item.get("file_id") or ""),
                "name": str(item.get("name") or ""),
                "key": canonical_camelot(item.get("key")),
                "classification": str(item.get("classification") or ""),
                "from_reason": str(item.get("stored_reason") or ""),
                "to_reason": suggested,
                "evidence_class": str(item.get("evidence_class") or ""),
                "supporting_catalogue_families": list(item.get("supporting_catalogue_families") or []),
                "value_change": False,
            }
        )
    items.sort(key=lambda item: item["file_id"])
    payload: Dict[str, Any] = {
        "version": KEY_PROVENANCE_VERSION,
        "mode": KEY_PROVENANCE_MODE,
        "generated_utc": _utc_iso(now_utc),
        "audit_sha256": str(audit.get("audit_sha256") or ""),
        "approve_classes": list(wanted),
        "items": items,
        "summary": {
            "items": len(items),
            "classes": _count_by(items, "classification"),
            "value_changes": 0,
            "bpm_values_written": 0,
            "deletes": 0,
        },
        "safety": {
            "changes": "reason text only",
            "key_value_changed": False,
            "journal_preserves_original_reason": True,
            "reversible": True,
        },
    }
    payload["plan_sha256"] = _digest(
        {
            "version": payload["version"],
            "mode": payload["mode"],
            "audit_sha256": payload["audit_sha256"],
            "approve_classes": payload["approve_classes"],
            "items": items,
        }
    )
    return payload


def _apply_gate(config: Any, allow_local_apply: bool) -> bool:
    if config is not None and bool(getattr(config, "dry_run", True)):
        return False
    if allow_local_apply:
        return True
    return bool(getattr(config, "key_recovery_apply_enabled", False))


def apply_key_provenance_remediation(
    db: Any,
    plan: Mapping[str, Any],
    *,
    approval_sha256: str,
    journal_path: Optional[Path],
    config: Any = None,
    allow_local_apply: bool = False,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Apply approved reason corrections. Refuses on any digest or drift mismatch."""
    if not isinstance(plan, Mapping):
        raise RuntimeError("Refusing key provenance remediation: plan must be a parsed JSON object.")
    if str(plan.get("mode") or "") != KEY_PROVENANCE_MODE:
        raise RuntimeError("Refusing key provenance remediation: wrong plan mode.")
    if str(plan.get("version") or "") != KEY_PROVENANCE_VERSION:
        raise RuntimeError("Refusing key provenance remediation: unsupported plan version.")
    items = list(plan.get("items") or [])
    expected = str(plan.get("plan_sha256") or "").strip()
    recomputed = _digest(
        {
            "version": str(plan.get("version") or ""),
            "mode": str(plan.get("mode") or ""),
            "audit_sha256": str(plan.get("audit_sha256") or ""),
            "approve_classes": list(plan.get("approve_classes") or []),
            "items": items,
        }
    )
    if not expected or str(approval_sha256 or "").strip() != expected or recomputed != expected:
        raise RuntimeError(
            "Refusing key provenance remediation: approval digest does not match the plan."
        )
    if journal_path is None:
        raise RuntimeError("Refusing key provenance remediation: a journal path is required.")
    if not _apply_gate(config, allow_local_apply):
        return {
            "version": KEY_PROVENANCE_VERSION,
            "status": "refused",
            "applied": 0,
            "reason": "DRY_RUN must be false and KEY_RECOVERY_APPLY_ENABLED=true (or an explicit local approval)",
            "plan_sha256": expected,
        }

    now = _utc_iso(now_utc)
    journal = Path(journal_path)
    journal.parent.mkdir(parents=True, exist_ok=True)
    applied: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for item in items:
        file_id = str(item.get("file_id") or "")
        to_reason = str(item.get("to_reason") or "").strip()
        if not file_id or not to_reason:
            skipped.append({"file_id": file_id, "reason": "incomplete_plan_item"})
            continue
        with db._get_connection() as conn:
            row = conn.execute(
                "SELECT value, reason FROM field_decisions WHERE file_id = ? AND field_name = 'key'",
                (file_id,),
            ).fetchone()
            if row is None:
                skipped.append({"file_id": file_id, "reason": "decision_no_longer_exists"})
                continue
            if canonical_camelot(row["value"]) != canonical_camelot(item.get("key")):
                held.append(
                    {
                        "file_id": file_id,
                        "reason": "key_value_drifted_since_approval",
                        "current": canonical_camelot(row["value"]),
                        "planned": canonical_camelot(item.get("key")),
                    }
                )
                continue
            if str(row["reason"] or "") != str(item.get("from_reason") or ""):
                held.append(
                    {
                        "file_id": file_id,
                        "reason": "reason_text_drifted_since_approval",
                        "current": str(row["reason"] or "")[:200],
                        "planned": str(item.get("from_reason") or "")[:200],
                    }
                )
                continue
            try:
                conn.execute(
                    "UPDATE field_decisions SET reason = ?, updated_utc = ? "
                    "WHERE file_id = ? AND field_name = 'key' AND reason = ?",
                    (to_reason, now, file_id, str(item.get("from_reason") or "")),
                )
                conn.commit()
            except Exception as exc:  # reported, never retried blind
                held.append(
                    {"file_id": file_id, "reason": "local_write_failed", "detail": str(exc)[:300]}
                )
                continue
        record = {
            "event": "key_provenance_correction",
            "utc": now,
            "plan_sha256": expected,
            "file_id": file_id,
            "key": canonical_camelot(item.get("key")),
            "from_reason": str(item.get("from_reason") or ""),
            "to_reason": to_reason,
            "evidence_class": str(item.get("evidence_class") or ""),
            "value_changed": False,
        }
        applied.append(record)
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")

    summary = {
        "version": KEY_PROVENANCE_VERSION,
        "mode": KEY_PROVENANCE_MODE,
        "status": "applied" if applied and not held else "partial" if applied else "noop",
        "plan_sha256": expected,
        "applied": len(applied),
        "held": len(held),
        "skipped": len(skipped),
        "keys_changed": 0,
        "bpm_values_written": 0,
        "deletes": 0,
        "journal": str(journal),
    }
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "summary", "utc": now, **summary}, sort_keys=True) + "\n")
    return {
        **summary,
        "applied_items": applied,
        "held_items": held,
        "skipped_items": skipped,
    }


def key_provenance_lines(audit: Mapping[str, Any], limit: int = 8) -> List[str]:
    """Short operator lines: counts first, then exact examples."""
    counts = audit.get("counts") or {}
    lines = [
        f"Stored key decisions audited: {audit.get('decisions_audited', 0)}",
        f"  valid: {counts.get(CLASS_VALID, 0)}",
        f"  provenance correction required: {counts.get(CLASS_PROVENANCE_CORRECTION, 0)}",
        f"  reanalysis required: {counts.get(CLASS_REANALYSIS, 0)}",
        f"  unresolved: {counts.get(CLASS_UNRESOLVED, 0)}",
        f"Resolver-verified keys not stored: {audit.get('resolver_verified_not_stored', 0)}",
    ]
    if audit.get("resolver_verified_not_stored_error"):
        lines.append(f"  not stored (lookup failed): {audit['resolver_verified_not_stored_error']}")
    for item in (audit.get("misattributed") or [])[:limit]:
        lines.append(
            f"  {item.get('name') or item.get('file_id')}: {item.get('key')} "
            f"'{item.get('stored_reason') or 'no reason'}' -> {item.get('suggested_reason')}"
        )
    return lines
