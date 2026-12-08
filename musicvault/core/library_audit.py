"""Read-only full-library audit for v2.1.7.1.

One report for the deduplicated exact-ID union of the configured source root and the Vault root
(including nested folders). Every record keeps its axes separate, because they answer different
questions and must never be collapsed into a single "done" flag:

* **placement** — is the file in the folder its own evidence supports? A correct subfolder is a
  success, not something to flatten back to the parent.
* **metadata** — are artist/title/genre/subgenre resolved with acceptable confidence? A blank
  *optional* subgenre is reported as an optional gap, never as a failure or a hold.
* **acoustic** — are BPM and key resolved, is existing evidence current, and is an analysis actually
  required? Missing acoustic evidence on a track whose BPM and key are already resolved is not work.
* **filename** — does the name need a reviewed cleanup plan (never bundled into routing)?
* **manual authority** — what did the user choose in the Sheet, and is it locked?
* **holds** — everything that must be reviewed, with one structured code per axis and field.

The audit performs **no** scan, download, provider call, Sheet write or Drive mutation. It reads the
local database (plus an optional, explicitly supplied live Vault folder map) and nothing else.

``built``/``unmeasured`` are separated on purpose: a check that was not run is reported as
unmeasured rather than counted as a pass, so "unknown is not success" holds at the report level.

v2.1.7.1 corrections (live full-library audit evidence)
------------------------------------------------------
* ``readiness_reasons`` is a comma-joined string. Iterating it as a sequence produced one hold per
  character (123,623 single-character ``metadata:`` holds over 2,270 tracks). Reasons are now parsed
  into their complete ``field:detail`` tokens and one hold per field is emitted.
* A blank optional subgenre no longer makes ``core_fields_ready`` false, and its field action is
  ``optional_blank`` rather than a hold, so it cannot inflate outstanding metadata.
* A destination is resolved through the shared routing contract (taxonomy spelling aliases included),
  from the same parent the route decision uses — not from a second, weaker folder-name normaliser.
* ``classification_ready`` (validation's parent-route rule) and ``route_ready`` (that rule **and** a
  single existing Vault folder) are reported separately, and every held track that already has a
  destination is counted explicitly instead of being silently mixed into "ready".
* Acoustic evidence is classified into resolved / analysis-due / stale-reanalysis / blocked so the
  reported workload is the work that is genuinely required.
"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .library_scope import (
    SCOPE_ALL,
    describe_scope,
    normalize_scope,
    scope_label,
    scope_summary_line,
)
from .progress import DisplayField, STATE_RETAINED
from .validation import (
    ACTION_COMPLETE,
    ACTION_OPTIONAL,
    OPTIONAL_CORE_FIELDS,
    core_fields_readiness,
    field_is_resolved,
    optional_field_gaps,
)

AUDIT_VERSION = "library_audit_v2.1.7.3"

# Placement vocabulary. ``parent_correct_nested`` exists so a correctly nested subgenre folder can
# never be described as needing correction (and therefore never proposed for flattening).
PLACEMENT_PARENT_CORRECT = "parent_correct"
PLACEMENT_PARENT_CORRECT_NESTED = "parent_correct_nested"
PLACEMENT_PARENT_CORRECTION = "parent_correction_needed"
PLACEMENT_SOURCE_READY = "source_ready"
PLACEMENT_SOURCE_HELD = "source_held"
PLACEMENT_OVERLAP = "overlap_source_and_vault"
PLACEMENT_OUTSIDE_ROOTS = "outside_authorized_roots"
PLACEMENT_UNKNOWN = "unknown_placement"

PLACEMENT_ORDER: Tuple[str, ...] = (
    PLACEMENT_PARENT_CORRECT,
    PLACEMENT_PARENT_CORRECT_NESTED,
    PLACEMENT_PARENT_CORRECTION,
    PLACEMENT_SOURCE_READY,
    PLACEMENT_SOURCE_HELD,
    PLACEMENT_OVERLAP,
    PLACEMENT_OUTSIDE_ROOTS,
    PLACEMENT_UNKNOWN,
)

# Reason codes specific to this surface (routing/validation reason codes pass through unchanged).
REASON_VAULT_TREE_UNAVAILABLE = "vault_tree_unavailable"
REASON_VAULT_PARENT_UNVERIFIED = "vault_parent_unverified"
REASON_PARENT_GENRE_UNRESOLVED = "parent_genre_unresolved"
REASON_OVERLAP_REVIEW = "present_in_source_and_vault"
REASON_NOT_IN_ANY_ROOT = "no_authorized_root_membership"

# Route-readiness blockers. ``classification_ready`` is validation's parent-route rule; a track is
# only ``route_ready`` when that rule passes **and** exactly one existing Vault folder resolves.
ROUTE_BLOCKER_PARENT_HELD = "parent_route_held"
ROUTE_BLOCKER_PARENT_MISSING = "parent_route_eligible_without_parent"
ROUTE_BLOCKER_PARENT_UNRESOLVED = "destination_parent_unresolved"
ROUTE_BLOCKER_DESTINATION_MISSING = "destination_missing_folder"
ROUTE_BLOCKER_DESTINATION_AMBIGUOUS = "destination_ambiguous_folders"
ROUTE_BLOCKER_DESTINATION_UNRESOLVED = "destination_not_resolved"
# A nested subfolder can be the right read-only placement, but the executors move only into a direct
# ``Vault/<Parent>`` folder. A nested-only resolution is therefore never executable readiness.
ROUTE_BLOCKER_DESTINATION_NESTED = "destination_nested_not_executor_supported"

ROUTE_BLOCKER_ORDER: Tuple[str, ...] = (
    ROUTE_BLOCKER_PARENT_HELD,
    ROUTE_BLOCKER_PARENT_MISSING,
    ROUTE_BLOCKER_PARENT_UNRESOLVED,
    ROUTE_BLOCKER_DESTINATION_MISSING,
    ROUTE_BLOCKER_DESTINATION_AMBIGUOUS,
    ROUTE_BLOCKER_DESTINATION_UNRESOLVED,
    ROUTE_BLOCKER_DESTINATION_NESTED,
)

# Acoustic workload categories: what an operator would actually have to do.
ACOUSTIC_NO_WORK = "no_work_fields_resolved"
ACOUSTIC_ANALYSIS_DUE = "analysis_due_missing_evidence"
ACOUSTIC_REANALYSIS_ANALYZER = "reanalysis_due_stale_analyzer"
ACOUSTIC_REANALYSIS_CONTENT = "reanalysis_due_stale_content"
ACOUSTIC_BLOCKED_FAILURE = "blocked_current_failure"
ACOUSTIC_BLOCKED_INSUFFICIENT = "blocked_current_insufficient"

ACOUSTIC_ORDER: Tuple[str, ...] = (
    ACOUSTIC_NO_WORK,
    ACOUSTIC_ANALYSIS_DUE,
    ACOUSTIC_REANALYSIS_ANALYZER,
    ACOUSTIC_REANALYSIS_CONTENT,
    ACOUSTIC_BLOCKED_FAILURE,
    ACOUSTIC_BLOCKED_INSUFFICIENT,
)
_ACOUSTIC_ACTIONABLE = frozenset(
    {ACOUSTIC_ANALYSIS_DUE, ACOUSTIC_REANALYSIS_ANALYZER, ACOUSTIC_REANALYSIS_CONTENT}
)

# Filename clutter that a *separate* reviewed cleanup plan may remove. Detection is read-only and
# never proposes deleting a meaningful mix label or a real title word.
_FILENAME_CLUTTER = (
    (re.compile(r"\[\s*free\s*dl\s*\]", re.I), "free_dl_tag"),
    (re.compile(r"\(\s*official\s*(audio|video|music\s*video)\s*\)", re.I), "official_media_tag"),
    (re.compile(r"\[\s*(hq|hd|320|128|192|256)\s*(kbps)?\s*\]", re.I), "quality_tag"),
    (re.compile(r"\b(128|192|256|320)\s*kbps\b", re.I), "bitrate_tag"),
    (re.compile(r"\bwww\.[a-z0-9.-]+\.[a-z]{2,}\b", re.I), "url_tag"),
    # A workflow marker, not the English word "final". Only an underscored/hyphenated marker, a
    # bracketed marker, or the explicit "final mix"/"final master" phrase counts, so real titles
    # such as "Final Call", "Final Impact" and "Final Verdict" keep their names.
    (re.compile(r"[_\-]final(?:\s*[_\-]?\s*(?:mix|master)(?:ed)?)?\b", re.I), "workflow_tag"),
    (re.compile(r"[\(\[]\s*final(?:\s+(?:mix|master)(?:ed)?)?\s*[\)\]]", re.I), "workflow_tag"),
    (re.compile(r"\bfinal\s+(?:mix|master)(?:ed)?\b", re.I), "workflow_tag"),
)
_MEANINGFUL_MIX = re.compile(
    r"\b(remix|rmx|bootleg|vip|edit|mashup|extended|radio\s*edit|instrumental|acapella|flip)\b", re.I
)

_PROGRESS_AXES: Tuple[Tuple[str, str], ...] = (
    ("placement_parent_correct", "parent folder correct (a correct nested subfolder counts)"),
    ("metadata_core_ready", "core metadata resolved (a blank optional subgenre is not a failure)"),
    ("route_ready", "classification-ready AND one existing destination folder"),
    ("research_terminal", "research terminal at the current content version"),
    ("acoustic_fields_resolved", "BPM and key resolved, so no acoustic analysis is required"),
    ("filename_clean", "no filename clutter flagged"),
    ("manual_sheet_measured", "manual Sheet authority actually read and measured"),
    ("destination_resolved", "an exact existing Vault folder resolves"),
    ("fully_verified", "fully verified (placement + core + verdict + no holds)"),
)

_PROGRESS_BUCKETS: Tuple[str, ...] = ("source", "vault", "overlap")


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_key(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _canonical_parent(value: Any) -> str:
    """Canonical parent genre, tolerating an unavailable taxonomy (never a crash in a read-only run)."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        from .genre import canonical_genre

        return str(canonical_genre(text) or "")
    except Exception:
        return text


def _folder_name_index(vault_folders: Optional[Mapping[str, Sequence[str]]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, ids in (vault_folders or {}).items():
        for folder_id in ids or []:
            out[str(folder_id)] = str(name)
    return out


def _reason_tokens(value: Any) -> List[str]:
    """Split a stored readiness/verdict reason into complete tokens.

    ``core_fields_readiness`` returns a comma-joined string. Treating that string as a sequence
    iterates its characters, which is exactly how 123,623 single-character holds were produced.
    A list/tuple is accepted too so a future structured value cannot regress the same way.
    """
    if isinstance(value, str):
        raw = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw = [str(part) for part in value]
    else:
        raw = []
    tokens: List[str] = []
    for part in raw:
        token = str(part).strip()
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def _field_view(name: str, entry: Optional[Mapping[str, Any]]) -> DisplayField:
    """Rebuild a display field from the serialized record so one acceptance rule is reused."""
    data = entry or {}
    return DisplayField(
        field=name,
        value=str(data.get("value") or ""),
        confidence=str(data.get("confidence") or ""),
        state=str(data.get("state") or ""),
        reason=str(data.get("reason") or ""),
    )


def _destination_status(
    parent: str,
    *,
    vault_folders: Optional[Mapping[str, Sequence[str]]],
    current_parents: Sequence[str],
    source_root: str,
    subgenre: str = "",
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]] = None,
) -> Dict[str, Any]:
    """Resolve the exact existing Vault folder through the one shared routing contract.

    Delegating to :func:`musicvault.core.routing.destination_layer` keeps taxonomy spelling aliases
    (``DnB``/``Drum and Bass``/``Drum & Bass``) and folder-name normalisation identical everywhere,
    which is why the audit no longer reports a destination as missing for a folder that exists.
    Never creates, renames or guesses a folder.
    """
    from .routing import destination_layer

    if vault_folders is None:
        return {
            "checked": False,
            "status": "not_checked",
            "routing_status": "not_checked",
            "destination_id": "",
            "folder_ids": [],
            "folder_count": 0,
            "exists": False,
            "reason": REASON_VAULT_TREE_UNAVAILABLE,
            "parent_folder_key": "",
        }
    if not parent:
        return {
            "checked": True,
            "status": "unresolved_parent",
            "routing_status": "unresolved_parent",
            "destination_id": "",
            "folder_ids": [],
            "folder_count": 0,
            "exists": False,
            "reason": REASON_PARENT_GENRE_UNRESOLVED,
            "parent_folder_key": "",
        }
    resolved = destination_layer(
        parent,
        parents=[str(p) for p in current_parents if str(p)],
        vault_folders=vault_folders,
        source_folder_id=str(source_root or ""),
        subgenre=subgenre,
        nested_folders=nested_folders,
    )
    routing_status = str(resolved.get("status") or "unknown")
    folder_ids = [str(i) for i in (resolved.get("folder_ids") or []) if str(i)]
    if routing_status == "held_ambiguous_destination":
        status = "held_ambiguous_destination"
    elif routing_status == "held_missing_destination":
        status = "held_missing_destination"
    elif routing_status == "held_destination_equals_source":
        status = "held_destination_equals_source"
    elif routing_status == "unresolved_parent":
        status = "unresolved_parent"
    elif routing_status == "not_checked":
        status = "not_checked"
    else:
        # ``already_in_destination`` / ``held_unexpected_parent`` both mean the folder exists. The
        # audit never moves anything, so those routing-stage nuances are reported separately as
        # ``routing_status`` and do not turn an existing destination into a missing one.
        status = "resolved_existing_vault_folder"
    exists = bool(folder_ids) and status == "resolved_existing_vault_folder"
    return {
        "checked": True,
        "status": status,
        "routing_status": routing_status,
        "destination_id": folder_ids[0] if exists else "",
        "folder_ids": folder_ids,
        "folder_count": len(folder_ids),
        "exists": exists,
        "nested": bool(resolved.get("nested")),
        "parent_folder_id": str(resolved.get("parent_folder_id") or ""),
        "reason": str(resolved.get("reason") or ""),
        "parent_folder_key": str(resolved.get("parent_folder_key") or ""),
    }


def _filename_review(name: str) -> Dict[str, Any]:
    """Detect removable clutter without proposing a rewrite or dropping a mix label."""
    hits: List[str] = []
    for pattern, label in _FILENAME_CLUTTER:
        if pattern.search(str(name or "")) and label not in hits:
            hits.append(label)
    # A clutter tag on a meaningful mix is still clutter, but the mix words themselves are never
    # part of any cleanup plan, so record them explicitly for the human reviewer.
    preserved = sorted({m.group(0) for m in _MEANINGFUL_MIX.finditer(str(name or ""))})
    return {
        "review_required": bool(hits),
        "clutter_tags": hits,
        "preserve_tokens": preserved,
        "extension": (Path(str(name or "")).suffix.lower()),
        "note": "cleanup is a separate reviewed exact-ID plan; no rename is proposed here",
    }


def _acoustic_workload(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Classify the acoustic work one record genuinely requires.

    A record whose BPM and key are already resolved by trustworthy evidence needs no analysis even
    when no ``acoustic_analyses`` row exists. Missing evidence only becomes work when a field is
    actually unresolved; stale evidence is a justified re-analysis; a current failure or a current
    but insufficient measurement is held (the executor would refuse to retry it anyway).
    """
    fields = record.get("fields") or {}
    evidence = record.get("acoustic_evidence") or {}
    currency = str(evidence.get("currency") or "missing")
    resolved: List[str] = []
    unresolved: List[str] = []
    retained: List[str] = []
    for name in ("bpm", "key"):
        entry = fields.get(name) or {}
        if field_is_resolved(name, _field_view(name, entry)):
            resolved.append(name)
        else:
            unresolved.append(name)
            if str(entry.get("state") or "") == STATE_RETAINED and str(entry.get("value") or ""):
                retained.append(name)

    # Compatibility is per field: a 2.0.7 BPM is current while the same row's key needs 2.2.0
    # reanalysis. Only the unresolved fields may create work, so a stale key can never invalidate a
    # trusted BPM and vice versa.
    field_currencies = {
        name: str(evidence.get(f"{name}_currency") or currency) for name in ("bpm", "key")
    }
    retry_fields = [
        name
        for name in unresolved
        if field_currencies[name] in ("missing", "stale_analyzer", "stale_content")
    ]
    if not unresolved:
        category = ACOUSTIC_NO_WORK
    elif any(field_currencies[name] == "stale_content" for name in unresolved):
        category = ACOUSTIC_REANALYSIS_CONTENT
    elif retry_fields and all(field_currencies[name] == "stale_analyzer" for name in retry_fields):
        category = ACOUSTIC_REANALYSIS_ANALYZER
    elif retry_fields:
        category = ACOUSTIC_ANALYSIS_DUE
    elif any(field_currencies[name] == "failed" for name in unresolved):
        category = ACOUSTIC_BLOCKED_FAILURE
    else:
        # Current/compatible evidence exists for every unresolved field and will not be retried at
        # the same analyzer version.
        category = ACOUSTIC_BLOCKED_INSUFFICIENT

    reasons: List[str] = []
    if category != ACOUSTIC_NO_WORK:
        reasons.append(category)
        reasons.extend(f"{name}_unresolved" for name in unresolved)
    return {
        "category": category,
        "required": category != ACOUSTIC_NO_WORK,
        "retry_eligible": category in _ACOUSTIC_ACTIONABLE,
        "currency": currency,
        "field_currencies": field_currencies,
        "fields_resolved": resolved,
        "fields_unresolved": unresolved,
        "retained_values": retained,
        "reasons": reasons,
    }


def _outstanding_checks(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Metadata / acoustic / filename work that is still open for one record.

    Exactly one metadata entry per failing core field: the structured ``field:detail`` readiness
    token is the code and the action reason says what would move it. A blank optional field is an
    optional *gap*, never an outstanding check.
    """
    fields = record.get("fields") or {}
    actions = record.get("field_actions") or {}
    display_fields = {
        name: _field_view(name, fields.get(name) or {}) for name in ("genre", "subgenre", "bpm", "key")
    }
    # `core_fields_readiness` returns one success token for a fully resolved record, not a field
    # reason. Parsing it as a `field:detail` hold invented an `all_core_fields_resolved` metadata
    # check on every resolved record (the 114 phantom holds). It is only meaningful while the
    # record is actually ready, so it is dropped there and nowhere else.
    ready, success_token = core_fields_readiness(display_fields)
    core_tokens = [
        token
        for token in _reason_tokens(record.get("readiness_reasons"))
        if not (ready and token == success_token)
    ]
    core_detail: Dict[str, str] = {}
    for token in core_tokens:
        field, _, detail = token.partition(":")
        core_detail.setdefault(field or "core", detail or token)
    metadata_outstanding: List[Dict[str, str]] = []
    optional_gaps: List[Dict[str, str]] = [
        {"field": gap.partition(":")[0] or "optional", "reason": gap}
        for gap in optional_field_gaps(display_fields)
    ]
    covered: set = set()
    for name in ("genre", "subgenre", "bpm", "key"):
        item = actions.get(name) or {}
        action = str(item.get("action") or "")
        reason = str(item.get("reason") or "")
        if not action or action == ACTION_COMPLETE:
            continue
        if action == ACTION_OPTIONAL or (name in OPTIONAL_CORE_FIELDS and not (fields.get(name) or {}).get("value")):
            if not any(gap["field"] == name for gap in optional_gaps):
                optional_gaps.append({"field": name, "reason": f"{name}:missing_optional"})
            # The blank optional field is an optional gap, not a hold: drop its readiness token so
            # it cannot reappear as an outstanding metadata check below.
            covered.add(name)
            core_detail.pop(name, None)
            continue
        detail = core_detail.get(name, "")
        covered.add(name)
        metadata_outstanding.append(
            {
                "field": name,
                "action": action,
                "reason": reason or detail or action,
                "code": f"{name}:{detail or reason or action}",
            }
        )
    # A readiness reason for a field with no action must still be reported, never dropped.
    for field, detail in core_detail.items():
        if field in covered:
            continue
        metadata_outstanding.append(
            {"field": field, "action": "review", "reason": detail, "code": f"{field}:{detail}"}
        )

    workload = _acoustic_workload(record)
    bpm_review: List[str] = []
    bpm_value = str((fields.get("bpm") or {}).get("value") or "").strip()
    if bpm_value:
        try:
            numeric = float(bpm_value)
        except ValueError:
            bpm_review.append("bpm_not_numeric")
        else:
            if numeric <= 0:
                bpm_review.append("bpm_non_positive")
    bpm_review.extend(workload["reasons"])

    filename = _filename_review(str(record.get("name") or ""))
    return {
        "metadata": metadata_outstanding,
        "metadata_outstanding_count": len(metadata_outstanding),
        "optional_gaps": optional_gaps,
        "optional_gap_count": len(optional_gaps),
        "bpm_key": sorted(set(bpm_review)),
        "bpm_key_outstanding": bool(bpm_review),
        "acoustic": workload,
        "filename": filename,
        "filename_outstanding": bool(filename["review_required"]),
        "any_outstanding": bool(metadata_outstanding or bpm_review or filename["review_required"]),
    }


def classify_placement(
    record: Mapping[str, Any],
    *,
    vault_root: str,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    vault_folder_parents: Optional[Mapping[str, str]] = None,
    source_root: str = "",
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]] = None,
) -> Dict[str, Any]:
    """Decide placement for one record, keeping "correct", "needs correction" and "unknown" apart.

    A file directly in a matching genre folder is ``parent_correct``. A file inside a subfolder of
    that genre folder is ``parent_correct_nested``: the optional subgenre is already applied and the
    file must not be flattened back into the parent. Without a live Vault folder map the placement
    is ``unknown_placement`` — never assumed correct.

    The destination is resolved from the same parent the route decision uses, through the shared
    routing contract. ``classification_ready`` (validation's parent-route rule) is kept separate from
    ``route_ready`` (that rule **and** one existing destination folder): a held track is never made
    routable here, and an eligible track with no existing folder is not route-ready.
    """
    location = str(record.get("location") or "")
    current_parent = str(record.get("current_parent_id") or "")
    genre_field = (record.get("fields") or {}).get("genre") or {}
    parent_genre = str(genre_field.get("value") or "")
    confidence = str(genre_field.get("confidence") or "")
    name_by_id = _folder_name_index(vault_folders)
    parents = {str(k): str(v) for k, v in (vault_folder_parents or {}).items()}
    ancestors = [current_parent]
    parent_of_current = parents.get(current_parent, "")
    if parent_of_current:
        ancestors.append(parent_of_current)

    contract_parent = _canonical_parent((record.get("parent_route_contract") or {}).get("parent"))
    accepted_parent = _canonical_parent(record.get("accepted_parent"))
    route_parent = contract_parent or accepted_parent or _canonical_parent(parent_genre) or parent_genre
    route_subgenre = str((((record.get("fields") or {}).get("subgenre") or {}).get("value")) or "")
    destination = _destination_status(
        route_parent,
        vault_folders=vault_folders,
        current_parents=ancestors,
        source_root=source_root,
        subgenre=route_subgenre,
        nested_folders=nested_folders,
    )
    destination_ids = list(destination.get("folder_ids") or []) if destination.get("exists") else []
    destination = dict(destination)
    resolved_destination_id = str(destination.get("destination_id") or "")
    # ``vault_folder_parents`` maps second-level folder ids to their parent, so it is exactly the set
    # of folders the executors will not target. Read-only resolution may still point there; executable
    # readiness may not.
    # A destination resolved through the subgenre layer is executable nested routing. The nested-only
    # blocker remains for a *parent* genre whose only matching folder sits under another parent: that
    # is not the canonical Vault/<Parent> location and must not be created or flattened here.
    nested_only = bool(
        destination.get("exists")
        and not destination.get("nested")
        and parents
        and resolved_destination_id
        and resolved_destination_id in parents
    )
    destination["nested_only"] = bool(nested_only)
    destination["executor_supported"] = bool(destination.get("exists")) and not nested_only

    classification_ready = bool(record.get("parent_route_eligible"))
    route_blocker = ""
    route_blocker_detail = ""
    if not classification_ready:
        route_blocker = ROUTE_BLOCKER_PARENT_HELD
        route_blocker_detail = str(record.get("parent_route_reason") or "parent_route_ineligible")
    elif not route_parent:
        route_blocker = ROUTE_BLOCKER_PARENT_MISSING
        route_blocker_detail = "parent_route_eligible_without_a_parent_value"
    elif not destination.get("exists"):
        status = str(destination.get("status") or "")
        route_blocker = {
            "held_missing_destination": ROUTE_BLOCKER_DESTINATION_MISSING,
            "held_ambiguous_destination": ROUTE_BLOCKER_DESTINATION_AMBIGUOUS,
            "unresolved_parent": ROUTE_BLOCKER_PARENT_UNRESOLVED,
        }.get(status, ROUTE_BLOCKER_DESTINATION_UNRESOLVED)
        route_blocker_detail = str(destination.get("reason") or status or "destination_unresolved")
    elif not destination.get("executor_supported"):
        route_blocker = ROUTE_BLOCKER_DESTINATION_NESTED
        route_blocker_detail = (
            "the only resolved folder is a nested subfolder; the executors move only into a direct "
            "Vault/<Parent> folder, so this is read-only placement, not route readiness"
        )
    route_ready = (
        classification_ready
        and bool(route_parent)
        and bool(destination.get("executor_supported"))
    )

    out: Dict[str, Any] = {
        "placement": PLACEMENT_UNKNOWN,
        "placement_reason": "",
        "suggested_parent": parent_genre,
        "suggested_parent_confidence": confidence,
        "suggested_parent_provenance": str(genre_field.get("provenance") or ""),
        "suggested_subgenre": str(((record.get("fields") or {}).get("subgenre") or {}).get("value") or ""),
        "accepted_parent": accepted_parent,
        "route_parent": route_parent,
        "route_parent_source": (
            "routing_contract" if contract_parent else "accepted_parent" if accepted_parent else "display_resolver"
        ),
        "classification_ready": classification_ready,
        "route_ready": bool(route_ready),
        "route_blocker": route_blocker,
        "route_blocker_detail": route_blocker_detail,
        "destination": destination,
        "current_folder_name": name_by_id.get(current_parent, ""),
        "current_parent_id": current_parent,
        "nested": False,
    }

    if location == "both":
        out.update(placement=PLACEMENT_OVERLAP, placement_reason=REASON_OVERLAP_REVIEW)
        return out
    if location in ("unmapped", "stale_root"):
        out.update(placement=PLACEMENT_OUTSIDE_ROOTS, placement_reason=REASON_NOT_IN_ANY_ROOT)
        return out
    if location == "source_only":
        if record.get("parent_route_eligible"):
            reason = str(record.get("parent_route_reason") or "")
            out.update(placement=PLACEMENT_SOURCE_READY, placement_reason=reason)
        else:
            out.update(
                placement=PLACEMENT_SOURCE_HELD,
                placement_reason=str(record.get("parent_route_reason") or "parent_route_ineligible"),
            )
        return out

    # In the Vault: decide whether the current folder is the folder the evidence supports.
    if vault_folders is None:
        out.update(placement=PLACEMENT_UNKNOWN, placement_reason=REASON_VAULT_TREE_UNAVAILABLE)
        return out
    if not parent_genre:
        out.update(placement=PLACEMENT_UNKNOWN, placement_reason=REASON_PARENT_GENRE_UNRESOLVED)
        return out
    if not destination_ids:
        out.update(placement=PLACEMENT_UNKNOWN, placement_reason=str(destination.get("reason") or ""))
        return out
    if current_parent == vault_root:
        out.update(
            placement=PLACEMENT_PARENT_CORRECTION,
            placement_reason="file sits in the Vault root, not in its parent folder",
        )
        return out
    if current_parent in destination_ids:
        out.update(placement=PLACEMENT_PARENT_CORRECT, placement_reason="")
        return out
    if parent_of_current and parent_of_current in destination_ids:
        out.update(
            placement=PLACEMENT_PARENT_CORRECT_NESTED,
            placement_reason="",
            nested=True,
            suggested_subgenre=(
                out["suggested_subgenre"] or name_by_id.get(current_parent, "")
            ),
        )
        return out
    if current_parent in name_by_id:
        out.update(
            placement=PLACEMENT_PARENT_CORRECTION,
            placement_reason=(
                f"file is in Vault folder {name_by_id[current_parent]!r} but its evidence supports "
                f"{route_parent or parent_genre!r}"
            ),
        )
        return out
    out.update(placement=PLACEMENT_UNKNOWN, placement_reason=REASON_VAULT_PARENT_UNVERIFIED)
    return out


def _percent(numerator: int, denominator: int) -> float:
    return round(100.0 * numerator / denominator, 1) if denominator else 0.0


def _progress_block(counts: Mapping[str, int]) -> Dict[str, Any]:
    total = int(counts.get("total", 0))
    axes: Dict[str, Any] = {}
    for key, label in _PROGRESS_AXES:
        numerator = int(counts.get(key, 0))
        axes[key] = {
            "label": label,
            "numerator": numerator,
            "denominator": total,
            "percent": _percent(numerator, total),
        }
    return {"denominator": total, "axes": axes}


def _dedupe_holds(holds: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """One hold per (axis, code, field): equivalent per-track holds are counted once."""
    seen: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for item in holds:
        axis = str(item.get("axis") or "")
        code = str(item.get("code") or "")
        field = str(item.get("field") or "")
        key = (axis, code, field)
        if key in seen:
            continue
        seen[key] = dict(item)
    return list(seen.values())


def build_library_audit(
    db: Any,
    config: Any,
    *,
    scope: Any = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    vault_folder_parents: Optional[Mapping[str, str]] = None,
    nested_folders: Optional[Mapping[str, Mapping[str, Sequence[str]]]] = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    include_records: bool = True,
    sample_limit: int = 10,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the read-only full-library audit. Zero network calls, zero writes.

    ``file_ids`` is a strict allowlist of exact stable IDs; unknown IDs are reported and nothing is
    added. ``vault_folders`` / ``vault_folder_parents`` are an optional live folder map; without it
    Vault placement is reported as unknown rather than assumed.
    """
    from collections import Counter

    from .manual_state import build_manual_snapshot, snapshot_record
    from .validation import plan_validation

    canonical = normalize_scope(scope, default=SCOPE_ALL)
    # Read-only rule load: the audit must not seed defaults or write anything. plan_validation
    # accepts the pre-loaded rules, so it will not call the seeding loader itself.
    try:
        from .artist_rules import load_artist_rules

        artist_rules = load_artist_rules(db=db, config=config, active_only=True, seed_defaults=False)
    except Exception:
        artist_rules = []
    requested: List[str] = []
    for fid in file_ids or []:
        value = str(fid or "").strip()
        if value and value not in requested:
            requested.append(value)

    plan = plan_validation(
        db,
        config,
        scope=canonical,
        file_ids=requested or None,
        artist_rules=artist_rules,
    )
    summary = plan.get("summary") or {}
    records_in = plan.get("records") or []

    if manual_snapshot is None:
        wanted = [str(r.get("file_id")) for r in records_in]
        manual_snapshot = build_manual_snapshot(db, file_ids=wanted)

    source_root = str(getattr(config, "source_folder_id", "") or "")
    vault_root = str(getattr(config, "vault_folder_id", "") or "")

    placement_counts: Counter = Counter()
    placement_by_scope: Dict[str, Counter] = {
        "source": Counter(),
        "vault": Counter(),
        "overlap": Counter(),
    }
    hold_counts: Counter = Counter()
    destination_counts: Counter = Counter()
    outstanding_counts: Counter = Counter()
    routing_counts: Counter = Counter()
    source_routing: Counter = Counter()
    core_ready_total = 0
    acoustic_currency: Counter = Counter()
    acoustic_workload: Counter = Counter()
    acoustic_field_counts: Counter = Counter()
    acoustic_field_currency: Dict[str, Counter] = {"bpm": Counter(), "key": Counter()}
    research_states: Counter = Counter()
    research_terminal_statuses: Counter = Counter()
    progress_counts: Dict[str, Counter] = {bucket: Counter() for bucket in _PROGRESS_BUCKETS}
    overall_progress: Counter = Counter()
    optional_gap_counts: Counter = Counter()
    records: List[Dict[str, Any]] = []
    fully_verified = 0
    unmeasured = Counter()

    def _note_progress(bucket: Counter, **flags: bool) -> None:
        bucket["total"] += 1
        overall_progress["total"] += 1
        for key, value in flags.items():
            if value:
                bucket[key] += 1
                overall_progress[key] += 1

    for record in records_in:
        placement = classify_placement(
            record,
            vault_root=vault_root,
            vault_folders=vault_folders,
            vault_folder_parents=vault_folder_parents,
            source_root=source_root,
            nested_folders=nested_folders,
        )
        checks = _outstanding_checks(record)
        manual = snapshot_record(manual_snapshot, str(record.get("file_id"))) or {}
        location = str(record.get("location") or "")
        scope_bucket = "overlap" if location == "both" else ("vault" if location == "destination_only" else "source")
        workload = checks["acoustic"]
        research_state = str(((record.get("stages") or {}).get("research") or {}).get("state") or "unknown")

        placement_counts[placement["placement"]] += 1
        placement_by_scope[scope_bucket][placement["placement"]] += 1
        destination_counts[str((placement.get("destination") or {}).get("status") or "unknown")] += 1
        for name in (
            "metadata_outstanding_count",
            "bpm_key_outstanding",
            "filename_outstanding",
        ):
            if checks.get(name):
                outstanding_counts[name] += 1
        for gap in checks["optional_gaps"]:
            optional_gap_counts[str(gap.get("reason") or gap.get("field") or "optional")] += 1
        acoustic_currency[workload["currency"]] += 1
        acoustic_workload[workload["category"]] += 1
        for name in ("bpm", "key"):
            acoustic_field_currency[name][workload["field_currencies"][name]] += 1
        for name in workload["fields_resolved"]:
            acoustic_field_counts[f"{name}_resolved"] += 1
        for name in workload["fields_unresolved"]:
            acoustic_field_counts[f"{name}_unresolved"] += 1
        for name in workload["retained_values"]:
            acoustic_field_counts[f"{name}_retained"] += 1
        research_states[research_state] += 1
        research_terminal_statuses[str(record.get("research_terminal_status") or "none")] += 1
        if record.get("core_fields_ready"):
            core_ready_total += 1
        if placement["classification_ready"]:
            routing_counts["classification_ready"] += 1
        if placement["route_ready"]:
            routing_counts["route_ready"] += 1
        if (placement.get("destination") or {}).get("executor_supported"):
            routing_counts["destination_executor_supported"] += 1
        if (placement.get("destination") or {}).get("nested_only"):
            routing_counts["destination_nested_only"] += 1
        if placement["route_blocker"]:
            routing_counts[f"blocker:{placement['route_blocker']}"] += 1
        if location == "source_only":
            if placement["classification_ready"]:
                source_routing["classification_ready"] += 1
            if placement["route_ready"]:
                source_routing["route_ready"] += 1
            if placement["route_blocker"]:
                source_routing[f"blocker:{placement['route_blocker']}"] += 1
            if placement["placement"] == PLACEMENT_SOURCE_HELD and placement["destination"].get("exists"):
                source_routing["held_with_resolved_destination"] += 1
        if not placement["destination"].get("checked"):
            unmeasured["vault_destination_resolution"] += 1
        sheet_measured = not (
            str(manual.get("status") or "") in ("", "held") or not manual_snapshot.get("sheet_checked")
        )
        if not sheet_measured:
            unmeasured["manual_sheet"] += 1

        holds: List[Dict[str, Any]] = []
        if placement["placement"] in (PLACEMENT_SOURCE_HELD, PLACEMENT_UNKNOWN):
            holds.append(
                {
                    "code": placement["placement_reason"] or placement["placement"],
                    "axis": "placement",
                    "field": "placement",
                    "reason": placement["placement_reason"],
                }
            )
        if placement["placement"] == PLACEMENT_OVERLAP:
            holds.append({"code": REASON_OVERLAP_REVIEW, "axis": "scope", "field": "scope"})
        if placement["placement"] == PLACEMENT_OUTSIDE_ROOTS:
            holds.append({"code": REASON_NOT_IN_ANY_ROOT, "axis": "scope", "field": "scope"})
        if not record.get("included"):
            holds.append(
                {
                    "code": str(record.get("scope_reason") or record.get("scope_state") or "excluded"),
                    "axis": "scope",
                    "field": "scope",
                }
            )
        if str(record.get("verdict")) in ("held", "partial"):
            # One compact code: the first complete readiness/reason token, never the raw comma-joined
            # string (which would become an unreadable hold key and shadow the per-field entries).
            verdict_tokens = _reason_tokens(record.get("verdict_reason"))
            holds.append(
                {
                    "code": verdict_tokens[0] if verdict_tokens else str(record.get("verdict") or "held"),
                    "axis": "verification",
                    "field": str(record.get("pending_stage") or "verdict"),
                    "reason": str(record.get("verdict_reason") or ""),
                }
            )
        if str(manual.get("status") or "") == "held":
            holds.append(
                {
                    "code": str(manual.get("reason") or "manual_held"),
                    "axis": "manual",
                    "field": "manual",
                }
            )
        for item in checks["metadata"]:
            holds.append(
                {
                    "code": str(item.get("code") or item.get("reason") or item.get("action") or "metadata"),
                    "axis": "metadata",
                    "field": str(item.get("field") or "core"),
                    "action": str(item.get("action") or ""),
                    "reason": str(item.get("reason") or ""),
                }
            )
        for reason in checks["bpm_key"]:
            holds.append({"code": reason, "axis": "acoustic", "field": "bpm_key"})
        for tag in checks["filename"]["clutter_tags"]:
            holds.append({"code": tag, "axis": "filename", "field": "filename"})
        holds = _dedupe_holds(holds)
        for item in holds:
            hold_counts[f"{item['axis']}:{item['code']}"] += 1

        identity = record.get("identity") or {}
        verified = (
            placement["placement"] in (PLACEMENT_PARENT_CORRECT, PLACEMENT_PARENT_CORRECT_NESTED)
            and bool(record.get("core_fields_ready"))
            and str(record.get("verdict")) == "verified"
            and not holds
        )
        if verified:
            fully_verified += 1

        _note_progress(
            progress_counts[scope_bucket],
            placement_parent_correct=placement["placement"]
            in (PLACEMENT_PARENT_CORRECT, PLACEMENT_PARENT_CORRECT_NESTED),
            metadata_core_ready=bool(record.get("core_fields_ready")),
            route_ready=bool(placement["route_ready"]),
            research_terminal=research_state == "complete",
            acoustic_fields_resolved=not workload["required"],
            filename_clean=not checks["filename"]["review_required"],
            manual_sheet_measured=sheet_measured,
            destination_resolved=bool(placement["destination"].get("exists")),
            fully_verified=verified,
        )

        if include_records:
            records.append(
                {
                    "file_id": record.get("file_id"),
                    "name": record.get("name"),
                    "version": record.get("version"),
                    "scope": scope_bucket,
                    "location": location,
                    "current_root": (
                        source_root
                        if location == "source_only"
                        else vault_root
                        if location == "destination_only"
                        else "both"
                        if location == "both"
                        else ""
                    ),
                    "current_parent_id": placement["current_parent_id"],
                    "current_folder_name": placement["current_folder_name"],
                    "placement": placement["placement"],
                    "placement_reason": placement["placement_reason"],
                    "nested": placement["nested"],
                    "suggested_parent": placement["suggested_parent"],
                    "suggested_parent_confidence": placement["suggested_parent_confidence"],
                    "suggested_parent_provenance": placement["suggested_parent_provenance"],
                    "suggested_subgenre": placement["suggested_subgenre"],
                    "accepted_parent": placement["accepted_parent"],
                    "route_parent": placement["route_parent"],
                    "route_parent_source": placement["route_parent_source"],
                    "classification_ready": placement["classification_ready"],
                    "route_ready": placement["route_ready"],
                    "route_blocker": placement["route_blocker"],
                    "route_blocker_detail": placement["route_blocker_detail"],
                    "destination": placement["destination"],
                    "identity": identity,
                    "manual": {
                        "status": manual.get("status"),
                        "reason": manual.get("reason"),
                        "sheet_row": manual.get("sheet_row"),
                        "user_genre": manual.get("user_genre"),
                        "user_subgenre": manual.get("user_subgenre"),
                        "locked_genre": manual.get("locked_genre"),
                        "locked_subgenre": manual.get("locked_subgenre"),
                        "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
                    },
                    "verification": {
                        "verdict": record.get("verdict"),
                        "verdict_reason": record.get("verdict_reason"),
                        "core_fields_ready": bool(record.get("core_fields_ready")),
                        "readiness_reasons": _reason_tokens(record.get("readiness_reasons")),
                        "parent_route_eligible": bool(record.get("parent_route_eligible")),
                        "parent_route_reason": record.get("parent_route_reason"),
                        "stages": record.get("stages"),
                    },
                    "outstanding": checks,
                    "holds": holds,
                    "fully_verified": verified,
                }
            )

    inventory = summary.get("inventory") or {}
    source_ids = int(inventory.get("source_membership_file_ids") or 0)
    vault_ids = int(inventory.get("destination_membership_file_ids") or 0)
    overlap_ids = int(inventory.get("overlapping_root_file_ids") or 0)
    union_ids = int(inventory.get("unique_library_file_ids") or 0)
    total_ids = len(records_in)

    classification_ready = int(routing_counts.get("classification_ready", 0))
    route_ready = int(routing_counts.get("route_ready", 0))
    route_blockers = {
        name: int(routing_counts.get(f"blocker:{name}", 0)) for name in ROUTE_BLOCKER_ORDER
    }

    report: Dict[str, Any] = {
        "audit_version": AUDIT_VERSION,
        "generated_utc": _utc_iso(now),
        "read_only": True,
        "mutations_performed": False,
        "network_calls": 0,
        "scope": describe_scope(canonical),
        "scope_label": scope_label(canonical),
        "authorized_roots": {"source": source_root, "vault": vault_root},
        "selection": {
            "mode": "exact_file_ids" if requested else "scope",
            "requested_file_ids": requested,
            "records_in_scope": total_ids,
            "expanded_beyond_allowlist": False,
            "unknown_file_ids": (summary.get("selection") or {}).get("unknown_file_ids") or [],
        },
        "totals": {
            "stored_records": int((summary.get("inventory") or {}).get("stored_records") or 0),
            "unique_library_file_ids": union_ids,
            "source_file_ids": source_ids,
            "vault_file_ids": vault_ids,
            "overlapping_file_ids": overlap_ids,
            "records_audited": total_ids,
            "deduplicated_exact_ids": True,
        },
        "placement": {name: int(placement_counts.get(name, 0)) for name in PLACEMENT_ORDER},
        "placement_by_scope": {
            bucket: {name: int(counts.get(name, 0)) for name in PLACEMENT_ORDER}
            for bucket, counts in placement_by_scope.items()
        },
        "destinations": dict(destination_counts.most_common()),
        "routing": {
            "classification_ready": classification_ready,
            "route_ready": route_ready,
            "classification_ready_without_resolved_destination": classification_ready - route_ready,
            "source_held_with_resolved_destination": int(
                source_routing.get("held_with_resolved_destination", 0)
            ),
            # Read-only destination resolution is reported separately from the destination an
            # executor would actually use; a nested-only folder is never "route ready".
            "destination_resolved_read_only": int(
                routing_counts.get("destination_executor_supported", 0)
            )
            + int(routing_counts.get("destination_nested_only", 0)),
            "destination_executor_supported": int(
                routing_counts.get("destination_executor_supported", 0)
            ),
            "nested_destination_only": int(
                routing_counts.get("destination_nested_only", 0)
            ),
            "blockers": route_blockers,
            "source": {
                "classification_ready": int(source_routing.get("classification_ready", 0)),
                "route_ready": int(source_routing.get("route_ready", 0)),
                "classification_ready_without_resolved_destination": int(
                    source_routing.get("classification_ready", 0) - source_routing.get("route_ready", 0)
                ),
                "source_ready_total": int(placement_by_scope["source"].get(PLACEMENT_SOURCE_READY, 0)),
                "source_held_total": int(placement_by_scope["source"].get(PLACEMENT_SOURCE_HELD, 0)),
                "held_with_resolved_destination": int(
                    source_routing.get("held_with_resolved_destination", 0)
                ),
                "blockers": {
                    name: int(source_routing.get(f"blocker:{name}", 0)) for name in ROUTE_BLOCKER_ORDER
                },
            },
            "note": (
                "classification_ready is validation's parent-route rule; route_ready additionally "
                "requires exactly one existing Vault folder. A held track is never reported as "
                "routable here, and an eligible track without an existing folder is not route-ready."
            ),
        },
        "outstanding": dict(outstanding_counts.most_common()),
        "optional_gaps": dict(optional_gap_counts.most_common()),
        "acoustic": {
            "currency": {name: int(acoustic_currency.get(name, 0)) for name in ("missing", "current", "stale_analyzer", "stale_content", "failed")},
            "field_currency": {
                field_name: {
                    name: int(acoustic_field_currency[field_name].get(name, 0))
                    for name in ("missing", "current", "stale_analyzer", "stale_content", "failed")
                }
                for field_name in ("bpm", "key")
            },
            "workload": {name: int(acoustic_workload.get(name, 0)) for name in ACOUSTIC_ORDER},
            "required_total": int(sum(acoustic_workload.get(name, 0) for name in ACOUSTIC_ORDER if name != ACOUSTIC_NO_WORK)),
            "fields": dict(acoustic_field_counts.most_common()),
            "note": (
                "Work is only required when BPM or key is unresolved. Missing evidence on a track "
                "whose fields are already resolved is not work, and a current failure or a current "
                "but insufficient measurement is held rather than retried."
            ),
        },
        "research": {
            "state_counts": dict(research_states.most_common()),
            "terminal_status_counts": dict(research_terminal_statuses.most_common()),
            "terminal_total": int(research_states.get("complete", 0)),
            "core_metadata_resolved": int(core_ready_total),
            "note": (
                "A terminal research outcome (including no_match, retry limit or a blocked provider) "
                "is not successful metadata resolution and is never counted as one."
            ),
        },
        "holds": dict(hold_counts.most_common()),
        "completion": {
            "denominator": total_ids,
            "fully_verified": int(fully_verified),
            "parent_correct": int(
                placement_counts.get(PLACEMENT_PARENT_CORRECT, 0)
                + placement_counts.get(PLACEMENT_PARENT_CORRECT_NESTED, 0)
            ),
            "parent_correction_needed": int(placement_counts.get(PLACEMENT_PARENT_CORRECTION, 0)),
            "unknown_placement": int(placement_counts.get(PLACEMENT_UNKNOWN, 0)),
            "classification_ready": classification_ready,
            "route_ready": route_ready,
            "criteria": (
                "fully_verified = parent folder correct (nested counts as correct) AND core fields "
                "resolved AND validation verdict verified AND no hold of any axis"
            ),
            "optional_subgenre_blank_is_not_a_failure": True,
        },
        "progress": {
            "axes": _progress_block(overall_progress)["axes"],
            "by_scope": {
                bucket: _progress_block(progress_counts[bucket]) for bucket in _PROGRESS_BUCKETS
            },
            "interpretation": (
                "Every percentage has an explicit numerator and denominator. Source, Vault and "
                "overlap populations are reported separately; a terminal research outcome is not a "
                "resolved metadata field, and an unread Sheet is unmeasured rather than complete."
            ),
        },
        "manual": {
            "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
            "measured": int(overall_progress.get("manual_sheet_measured", 0)),
            "unmeasured": int(unmeasured.get("manual_sheet", 0)),
            "note": (
                "Manual Sheet authority is locks-only unless a Sheets snapshot was supplied; an "
                "unread Sheet is reported as unmeasured and never as satisfied."
            ),
        },
        "unmeasured": dict(unmeasured.most_common()),
        "scope_totals": {
            "source": {
                "file_ids": source_ids,
                "placement": {
                    name: int(placement_by_scope["source"].get(name, 0)) for name in PLACEMENT_ORDER
                },
            },
            "vault": {
                "file_ids": vault_ids,
                "placement": {
                    name: int(placement_by_scope["vault"].get(name, 0)) for name in PLACEMENT_ORDER
                },
            },
            "overlap": {
                "file_ids": overlap_ids,
                "placement": {
                    name: int(placement_by_scope["overlap"].get(name, 0)) for name in PLACEMENT_ORDER
                },
            },
            "reconciles": source_ids + vault_ids - overlap_ids == union_ids,
        },
        "safety": {
            "no_scan": True,
            "no_downloads": True,
            "no_provider_calls": True,
            "no_sheet_writes": True,
            "no_drive_writes": True,
            "no_database_writes": True,
            "no_deletions": True,
            "no_automatic_repair": True,
        },
        "limitations": [
            "Vault placement is unknown unless a live Vault folder map is supplied; it is never assumed correct.",
            "Manual authority is locks-only unless a Sheets snapshot is supplied.",
            "Filename cleanup and metadata repair are separate reviewed plans; nothing is renamed or written here.",
            "A correct optional subgenre is reported as parent_correct_nested and is never flattened.",
            "route_ready describes an existing destination folder; it does not authorise a move.",
        ],
        "summary_line": scope_summary_line(
            canonical, {"source": source_ids, "vault": vault_ids, "union": union_ids, "overlap": overlap_ids}
        ),
    }
    if include_records:
        report["records"] = records
        report["samples"] = {
            name: [r["file_id"] for r in records if r["placement"] == name][: max(0, int(sample_limit))]
            for name in PLACEMENT_ORDER
        }
    return report


_CSV_COLUMNS: Tuple[str, ...] = (
    "file_id",
    "name",
    "scope",
    "location",
    "current_parent_id",
    "current_folder_name",
    "placement",
    "placement_reason",
    "nested",
    "suggested_parent",
    "suggested_parent_confidence",
    "suggested_parent_provenance",
    "suggested_subgenre",
    "accepted_parent",
    "route_parent",
    "route_parent_source",
    "classification_ready",
    "route_ready",
    "route_blocker",
    "route_blocker_detail",
    "destination_status",
    "destination_routing_status",
    "destination_id",
    "identity_artist",
    "identity_title",
    "identity_trusted",
    "manual_status",
    "manual_user_genre",
    "manual_user_subgenre",
    "manual_locked_genre",
    "manual_locked_subgenre",
    "verdict",
    "verdict_reason",
    "core_fields_ready",
    "readiness_reasons",
    "optional_gaps",
    "parent_route_eligible",
    "parent_route_reason",
    "metadata_outstanding",
    "bpm_key_outstanding",
    "acoustic_workload",
    "acoustic_currency",
    "filename_outstanding",
    "filename_clutter",
    "filename_preserve",
    "fully_verified",
    "holds",
)


def audit_csv_rows(report: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Flatten the per-record audit into stable CSV rows (one row per exact ID)."""
    rows: List[Dict[str, Any]] = []
    for record in report.get("records") or []:
        identity = record.get("identity") or {}
        manual = record.get("manual") or {}
        dest = record.get("destination") or {}
        checks = record.get("outstanding") or {}
        filename = checks.get("filename") or {}
        verification = record.get("verification") or {}
        rows.append(
            {
                "file_id": record.get("file_id"),
                "name": record.get("name"),
                "scope": record.get("scope"),
                "location": record.get("location"),
                "current_parent_id": record.get("current_parent_id"),
                "current_folder_name": record.get("current_folder_name"),
                "placement": record.get("placement"),
                "placement_reason": record.get("placement_reason"),
                "nested": record.get("nested"),
                "suggested_parent": record.get("suggested_parent"),
                "suggested_parent_confidence": record.get("suggested_parent_confidence"),
                "suggested_parent_provenance": record.get("suggested_parent_provenance"),
                "suggested_subgenre": record.get("suggested_subgenre"),
                "accepted_parent": record.get("accepted_parent"),
                "route_parent": record.get("route_parent"),
                "route_parent_source": record.get("route_parent_source"),
                "classification_ready": record.get("classification_ready"),
                "route_ready": record.get("route_ready"),
                "route_blocker": record.get("route_blocker"),
                "route_blocker_detail": record.get("route_blocker_detail"),
                "destination_status": dest.get("status"),
                "destination_routing_status": dest.get("routing_status"),
                "destination_id": dest.get("destination_id"),
                "identity_artist": identity.get("artist"),
                "identity_title": identity.get("title"),
                "identity_trusted": identity.get("engine_identity_trusted"),
                "manual_status": manual.get("status"),
                "manual_user_genre": manual.get("user_genre"),
                "manual_user_subgenre": manual.get("user_subgenre"),
                "manual_locked_genre": manual.get("locked_genre"),
                "manual_locked_subgenre": manual.get("locked_subgenre"),
                "verdict": verification.get("verdict"),
                "verdict_reason": verification.get("verdict_reason"),
                "core_fields_ready": verification.get("core_fields_ready"),
                "readiness_reasons": ";".join(verification.get("readiness_reasons") or []),
                "optional_gaps": ";".join(gap.get("reason", "") for gap in checks.get("optional_gaps") or []),
                "parent_route_eligible": verification.get("parent_route_eligible"),
                "parent_route_reason": verification.get("parent_route_reason"),
                "metadata_outstanding": checks.get("metadata_outstanding_count"),
                "bpm_key_outstanding": ";".join(checks.get("bpm_key") or []),
                "acoustic_workload": (checks.get("acoustic") or {}).get("category"),
                "acoustic_currency": (checks.get("acoustic") or {}).get("currency"),
                "filename_outstanding": checks.get("filename_outstanding"),
                "filename_clutter": ";".join(filename.get("clutter_tags") or []),
                "filename_preserve": ";".join(filename.get("preserve_tokens") or []),
                "fully_verified": record.get("fully_verified"),
                "holds": ";".join(f"{h.get('axis')}:{h.get('code')}" for h in (record.get("holds") or [])),
            }
        )
    return rows


_SUMMARY_KEYS: Tuple[str, ...] = (
    "audit_version",
    "generated_utc",
    "read_only",
    "mutations_performed",
    "network_calls",
    "scope",
    "scope_label",
    "authorized_roots",
    "totals",
    "placement",
    "placement_by_scope",
    "destinations",
    "routing",
    "outstanding",
    "optional_gaps",
    "acoustic",
    "research",
    "holds",
    "completion",
    "progress",
    "manual",
    "unmeasured",
    "scope_totals",
    "safety",
    "limitations",
    "summary_line",
)


def audit_summary_payload(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Compact summary export: every count and percentage, no per-record rows."""
    payload: Dict[str, Any] = {key: report.get(key) for key in _SUMMARY_KEYS if key in report}
    payload["records_omitted"] = True
    payload["records_in_scope"] = int((report.get("totals") or {}).get("records_audited") or 0)
    return payload


def write_audit_exports(
    report: Mapping[str, Any],
    *,
    json_path: Optional[Path] = None,
    csv_path: Optional[Path] = None,
    summary_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write the audit as UTF-8 JSON, CSV and/or a compact summary. Returns what was written."""
    written: Dict[str, Any] = {
        "json": "",
        "csv": "",
        "summary": "",
        "records": len(report.get("records") or []),
    }
    if json_path:
        path = Path(json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        written["json"] = str(path)
    if csv_path:
        path = Path(csv_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(_CSV_COLUMNS))
            writer.writeheader()
            for row in audit_csv_rows(report):
                writer.writerow(row)
        written["csv"] = str(path)
    if summary_path:
        path = Path(summary_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(audit_summary_payload(report), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        written["summary"] = str(path)
    return written


def _axis_line(report: Mapping[str, Any], keys: Sequence[str]) -> str:
    axes = ((report.get("progress") or {}).get("axes") or {})
    parts = []
    for key in keys:
        entry = axes.get(key) or {}
        parts.append(
            f"{key}={entry.get('numerator', 0)}/{entry.get('denominator', 0)}"
            f" ({entry.get('percent', 0.0)}%)"
        )
    return "  Progress: " + " | ".join(parts)


def audit_summary_lines(report: Mapping[str, Any]) -> List[str]:
    """Compact terminal summary: counts, denominators, scope and the next honest actions."""
    totals = report.get("totals") or {}
    completion = report.get("completion") or {}
    placement = report.get("placement") or {}
    routing = report.get("routing") or {}
    acoustic = report.get("acoustic") or {}
    lines = [
        f"Library audit ({report.get('audit_version')}) — "
        f"{str(report.get('scope_label') or 'all')}, read-only (0 writes)",
        (
            f"  IDs: union={totals.get('unique_library_file_ids', 0)} "
            f"source={totals.get('source_file_ids', 0)} vault={totals.get('vault_file_ids', 0)} "
            f"overlap={totals.get('overlapping_file_ids', 0)} audited={totals.get('records_audited', 0)}"
        ),
        (
            f"  Placement: parent_correct={int(placement.get('parent_correct', 0)) + int(placement.get('parent_correct_nested', 0))} "
            f"(nested={placement.get('parent_correct_nested', 0)}) "
            f"correction_needed={placement.get('parent_correction_needed', 0)} "
            f"source_ready={placement.get('source_ready', 0)} source_held={placement.get('source_held', 0)} "
            f"unknown={placement.get('unknown_placement', 0)} overlap={placement.get('overlap_source_and_vault', 0)}"
        ),
        (
            f"  Route readiness: classification_ready={routing.get('classification_ready', 0)} "
            f"route_ready={routing.get('route_ready', 0)} "
            f"without_destination={routing.get('classification_ready_without_resolved_destination', 0)} "
            f"held_with_destination={routing.get('source_held_with_resolved_destination', 0)}"
        ),
        (
            f"  Fully verified {completion.get('fully_verified', 0)}/{completion.get('denominator', 0)} "
            "(parent correct + core fields + no holds)"
        ),
        _axis_line(
            report,
            ("metadata_core_ready", "route_ready", "acoustic_fields_resolved", "fully_verified"),
        ),
    ]
    blockers = {k: v for k, v in (routing.get("blockers") or {}).items() if v}
    if blockers:
        lines.append("  Route blockers: " + ", ".join(f"{k}={v}" for k, v in blockers.items()))
    workload = acoustic.get("workload") or {}
    if workload:
        required = acoustic.get("required_total", 0)
        lines.append(
            "  Acoustic work: "
            + ", ".join(f"{k}={v}" for k, v in workload.items() if v)
            + f" (required={required})"
        )
    optional = report.get("optional_gaps") or {}
    if optional:
        lines.append(
            "  Optional subgenre blank (not a failure): " + ", ".join(f"{k}={v}" for k, v in optional.items())
        )
    research = report.get("research") or {}
    if research:
        lines.append(
            f"  Research terminal={research.get('terminal_total', 0)} "
            f"| metadata core resolved={research.get('core_metadata_resolved', 0)}"
        )
    outstanding = report.get("outstanding") or {}
    if outstanding:
        parts = ", ".join(f"{k}={v}" for k, v in list(outstanding.items())[:6])
        lines.append(f"  Outstanding checks: {parts}")
    unmeasured = report.get("unmeasured") or {}
    if unmeasured:
        parts = ", ".join(f"{k}={v}" for k, v in list(unmeasured.items())[:6])
        lines.append(f"  Unmeasured (not passes): {parts}")
    holds = report.get("holds") or {}
    if holds:
        top = ", ".join(f"{k}={v}" for k, v in list(holds.items())[:8])
        lines.append(f"  Holds: {top}")
    lines.append("  No scan, download, provider call, Sheet write, Drive move or database write was performed.")
    return lines
