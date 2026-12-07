"""Read-only full-library audit for v2.1.7 P0A.

One report for the deduplicated exact-ID union of the configured source root and the Vault root
(including nested folders). Every record keeps its axes separate, because they answer different
questions and must never be collapsed into a single "done" flag:

* **placement** — is the file in the folder its own evidence supports? A correct subfolder is a
  success, not something to flatten back to the parent.
* **metadata** — are artist/title/genre/subgenre resolved with acceptable confidence?
* **acoustic** — are BPM and key measured, current, and plausible for the style?
* **filename** — does the name need a reviewed cleanup plan (never bundled into routing)?
* **manual authority** — what did the user choose in the Sheet, and is it locked?
* **holds** — everything that must be reviewed, with a reason code.

The audit performs **no** scan, download, provider call, Sheet write or Drive mutation. It reads the
local database (plus an optional, explicitly supplied live Vault folder map) and nothing else.

``built``/``unmeasured`` are separated on purpose: a check that was not run is reported as
unmeasured rather than counted as a pass, so "unknown is not success" holds at the report level.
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
    SCOPE_SOURCE,
    SCOPE_VAULT,
    describe_scope,
    normalize_scope,
    scope_label,
    scope_summary_line,
)

AUDIT_VERSION = "library_audit_v2.1.7"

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

# Filename clutter that a *separate* reviewed cleanup plan may remove. Detection is read-only and
# never proposes deleting a meaningful mix label.
_FILENAME_CLUTTER = (
    (re.compile(r"\[\s*free\s*dl\s*\]", re.I), "free_dl_tag"),
    (re.compile(r"\(\s*official\s*(audio|video|music\s*video)\s*\)", re.I), "official_media_tag"),
    (re.compile(r"\[\s*(hq|hd|320|128|192|256)\s*(kbps)?\s*\]", re.I), "quality_tag"),
    (re.compile(r"\b(128|192|256|320)\s*kbps\b", re.I), "bitrate_tag"),
    (re.compile(r"\bwww\.[a-z0-9.-]+\.[a-z]{2,}\b", re.I), "url_tag"),
    (re.compile(r"\b_?final_?(mix|master)?\b", re.I), "workflow_tag"),
)
_MEANINGFUL_MIX = re.compile(
    r"\b(remix|rmx|bootleg|vip|edit|mashup|extended|radio\s*edit|instrumental|acapella|flip)\b", re.I
)


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_key(text: Any) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def _folder_index(vault_folders: Optional[Mapping[str, Sequence[str]]]) -> Optional[Dict[str, List[str]]]:
    """Map a normalised folder name to its exact Drive folder IDs, or ``None`` when unavailable."""
    if not vault_folders:
        return None
    index: Dict[str, List[str]] = {}
    for name, ids in vault_folders.items():
        index.setdefault(_norm_key(name), []).extend(str(i) for i in (ids or []) if str(i))
    return index or None


def _folder_name_index(vault_folders: Optional[Mapping[str, Sequence[str]]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, ids in (vault_folders or {}).items():
        for folder_id in ids or []:
            out[str(folder_id)] = str(name)
    return out


def _destination_status(
    parent_genre: str, folder_index: Optional[Dict[str, List[str]]]
) -> Dict[str, Any]:
    """Where would this parent genre live inside the Vault? Never creates or guesses a folder."""
    if folder_index is None:
        return {
            "checked": False,
            "status": "not_checked",
            "destination_id": "",
            "folder_count": 0,
            "reason": REASON_VAULT_TREE_UNAVAILABLE,
        }
    key = _norm_key(parent_genre)
    if not key:
        return {
            "checked": True,
            "status": "unresolved_parent",
            "destination_id": "",
            "folder_count": 0,
            "reason": REASON_PARENT_GENRE_UNRESOLVED,
        }
    ids = sorted(set(folder_index.get(key) or []))
    if len(ids) > 1:
        return {
            "checked": True,
            "status": "held_ambiguous_destination",
            "destination_id": "",
            "folder_count": len(ids),
            "reason": f"{len(ids)} Vault folders match {parent_genre!r}",
        }
    if not ids:
        return {
            "checked": True,
            "status": "held_missing_destination",
            "destination_id": "",
            "folder_count": 0,
            "reason": f"no existing Vault folder for {parent_genre!r}",
        }
    return {
        "checked": True,
        "status": "resolved_existing_vault_folder",
        "destination_id": ids[0],
        "folder_count": 1,
        "reason": "",
    }


def _filename_review(name: str) -> Dict[str, Any]:
    """Detect removable clutter without proposing a rewrite or dropping a mix label."""
    hits = [label for pattern, label in _FILENAME_CLUTTER if pattern.search(str(name or ""))]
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


def _outstanding_checks(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Metadata / BPM / key / filename work that is still open for one record."""
    fields = record.get("fields") or {}
    actions = record.get("field_actions") or {}
    from .validation import ACTION_COMPLETE

    metadata_outstanding: List[Dict[str, str]] = []
    for name in ("genre", "subgenre", "bpm", "key"):
        item = actions.get(name) or {}
        action = str(item.get("action") or "")
        if action and action != ACTION_COMPLETE:
            metadata_outstanding.append(
                {"field": name, "action": action, "reason": str(item.get("reason") or "")}
            )
    if not (record.get("core_fields_ready")):
        for reason in record.get("readiness_reasons") or []:
            metadata_outstanding.append({"field": "core", "action": "review", "reason": str(reason)})

    bpm_value = str((fields.get("bpm") or {}).get("value") or "").strip()
    key_value = str((fields.get("key") or {}).get("value") or "").strip()
    bpm_review: List[str] = []
    if bpm_value:
        try:
            numeric = float(bpm_value)
        except ValueError:
            bpm_review.append("bpm_not_numeric")
        else:
            if numeric <= 0:
                bpm_review.append("bpm_non_positive")
    acoustic = record.get("acoustic_evidence") or {}
    if str(acoustic.get("currency") or "") not in ("current", "complete", ""):
        bpm_review.append(f"acoustic_evidence_{acoustic.get('currency')}")
    if not bpm_value:
        bpm_review.append("bpm_unresolved")
    if not key_value:
        bpm_review.append("key_unresolved")

    filename = _filename_review(str(record.get("name") or ""))
    return {
        "metadata": metadata_outstanding,
        "metadata_outstanding_count": len(metadata_outstanding),
        "bpm_key": sorted(set(bpm_review)),
        "bpm_key_outstanding": bool(bpm_review),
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
) -> Dict[str, Any]:
    """Decide placement for one record, keeping "correct", "needs correction" and "unknown" apart.

    A file directly in a matching genre folder is ``parent_correct``. A file inside a subfolder of
    that genre folder is ``parent_correct_nested``: the optional subgenre is already applied and the
    file must not be flattened back into the parent. Without a live Vault folder map the placement
    is ``unknown_placement`` — never assumed correct.
    """
    location = str(record.get("location") or "")
    current_parent = str(record.get("current_parent_id") or "")
    genre_field = (record.get("fields") or {}).get("genre") or {}
    parent_genre = str(genre_field.get("value") or "")
    confidence = str(genre_field.get("confidence") or "")
    folder_index = _folder_index(vault_folders)
    name_by_id = _folder_name_index(vault_folders)
    destination = _destination_status(parent_genre, folder_index)
    out: Dict[str, Any] = {
        "placement": PLACEMENT_UNKNOWN,
        "placement_reason": "",
        "suggested_parent": parent_genre,
        "suggested_parent_confidence": confidence,
        "suggested_parent_provenance": str(genre_field.get("provenance") or ""),
        "suggested_subgenre": str(((record.get("fields") or {}).get("subgenre") or {}).get("value") or ""),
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
    if folder_index is None:
        out.update(placement=PLACEMENT_UNKNOWN, placement_reason=REASON_VAULT_TREE_UNAVAILABLE)
        return out
    if not parent_genre:
        out.update(placement=PLACEMENT_UNKNOWN, placement_reason=REASON_PARENT_GENRE_UNRESOLVED)
        return out
    destination_ids = set(destination.get("destination_id") and [destination["destination_id"]] or [])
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
    parents = {str(k): str(v) for k, v in (vault_folder_parents or {}).items()}
    parent_of_current = parents.get(current_parent, "")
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
                f"{parent_genre!r}"
            ),
        )
        return out
    out.update(placement=PLACEMENT_UNKNOWN, placement_reason=REASON_VAULT_PARENT_UNVERIFIED)
    return out


def build_library_audit(
    db: Any,
    config: Any,
    *,
    scope: Any = SCOPE_ALL,
    file_ids: Optional[Sequence[str]] = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    vault_folder_parents: Optional[Mapping[str, str]] = None,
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
    records: List[Dict[str, Any]] = []
    fully_verified = 0
    unmeasured = Counter()

    for record in records_in:
        placement = classify_placement(
            record,
            vault_root=vault_root,
            vault_folders=vault_folders,
            vault_folder_parents=vault_folder_parents,
        )
        checks = _outstanding_checks(record)
        manual = snapshot_record(manual_snapshot, str(record.get("file_id"))) or {}
        location = str(record.get("location") or "")
        scope_bucket = "overlap" if location == "both" else ("vault" if location == "destination_only" else "source")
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
        if not placement["destination"].get("checked"):
            unmeasured["vault_destination_resolution"] += 1
        if str(manual.get("status") or "") in ("", "held") or not manual_snapshot.get("sheet_checked"):
            unmeasured["manual_sheet"] += 1

        holds: List[Dict[str, str]] = []
        if placement["placement"] in (PLACEMENT_SOURCE_HELD, PLACEMENT_UNKNOWN):
            holds.append({"code": placement["placement_reason"] or placement["placement"], "axis": "placement"})
        if placement["placement"] == PLACEMENT_OVERLAP:
            holds.append({"code": REASON_OVERLAP_REVIEW, "axis": "scope"})
        if placement["placement"] == PLACEMENT_OUTSIDE_ROOTS:
            holds.append({"code": REASON_NOT_IN_ANY_ROOT, "axis": "scope"})
        if not record.get("included"):
            holds.append({"code": str(record.get("scope_reason") or record.get("scope_state") or "excluded"), "axis": "scope"})
        if str(record.get("verdict")) in ("held", "partial"):
            holds.append({"code": str(record.get("verdict_reason") or "held"), "axis": "verification"})
        if str(manual.get("status") or "") == "held":
            holds.append({"code": str(manual.get("reason") or "manual_held"), "axis": "manual"})
        for item in checks["metadata"]:
            holds.append({"code": str(item.get("reason") or item.get("action") or "metadata"), "axis": "metadata"})
        for reason in checks["bpm_key"]:
            holds.append({"code": reason, "axis": "acoustic"})
        for tag in checks["filename"]["clutter_tags"]:
            holds.append({"code": tag, "axis": "filename"})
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
                    "accepted_parent": record.get("accepted_parent"),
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
        "outstanding": dict(outstanding_counts.most_common()),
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
            "criteria": (
                "fully_verified = parent folder correct (nested counts as correct) AND core fields "
                "resolved AND validation verdict verified AND no hold of any axis"
            ),
            "optional_subgenre_blank_is_not_a_failure": True,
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
    "destination_status",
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
    "parent_route_eligible",
    "parent_route_reason",
    "metadata_outstanding",
    "bpm_key_outstanding",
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
                "destination_status": dest.get("status"),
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
                "parent_route_eligible": verification.get("parent_route_eligible"),
                "parent_route_reason": verification.get("parent_route_reason"),
                "metadata_outstanding": checks.get("metadata_outstanding_count"),
                "bpm_key_outstanding": ";".join(checks.get("bpm_key") or []),
                "filename_outstanding": checks.get("filename_outstanding"),
                "filename_clutter": ";".join(filename.get("clutter_tags") or []),
                "filename_preserve": ";".join(filename.get("preserve_tokens") or []),
                "fully_verified": record.get("fully_verified"),
                "holds": ";".join(f"{h.get('axis')}:{h.get('code')}" for h in (record.get("holds") or [])),
            }
        )
    return rows


def write_audit_exports(
    report: Mapping[str, Any],
    *,
    json_path: Optional[Path] = None,
    csv_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write the audit as UTF-8 JSON and/or CSV. Returns the paths actually written."""
    written: Dict[str, Any] = {"json": "", "csv": "", "records": len(report.get("records") or [])}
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
    return written


def audit_summary_lines(report: Mapping[str, Any]) -> List[str]:
    """Compact terminal summary: counts, denominators, scope and the next honest actions."""
    totals = report.get("totals") or {}
    completion = report.get("completion") or {}
    placement = report.get("placement") or {}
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
            f"  Fully verified {completion.get('fully_verified', 0)}/{completion.get('denominator', 0)} "
            "(parent correct + core fields + no holds)"
        ),
    ]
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
