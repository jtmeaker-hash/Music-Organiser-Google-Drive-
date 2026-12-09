"""Parent movement planning in the correct order (v2.2.6, Workstream G).

Production finding (v2.2.5): the planner reported 323 metadata-eligible tracks and zero ready
movements. ``run_parent_plan`` hardcoded ``current_folder_path``, ``destination_folder_id`` and
``destination_folder_path`` to empty, so every candidate fell into "missing destination folder".
The planner also read an absent folder ID as a missing folder, and it treated a missing verifier as
a verified placement. The benchmark counted every track as a "measured" before figure and then
invoked a synthetic verifier that always succeeded.

This module keeps the cheap order (local eligibility first) and fixes the three defects:

1. Destination resolution goes through :class:`musicvault.core.folder_inventory.FolderInventory`, so
   EXISTS, VERIFIED_MISSING, AMBIGUOUS, UNKNOWN and ERROR stay separate.
2. No verification callback means no ready movement. A candidate without a verified current parent
   is ``requires_live_verification``, never ``ready_to_move``.
3. The benchmark reports a modelled before figure and an observed after figure, and says which is
   which. A run without a real verifier is labelled a fixture.

Safety is unchanged: live identity, ancestry, current location, destination and manual override are
still checked before execution. Only the *order* and the *facts* change.

The module is pure: the caller supplies the folder inventory and a verification callback, and the
module counts every call it makes.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .authority_contract import parent_authority
from .field_contract import values_agree
from .folder_inventory import (
    FolderInventory,
    STATE_AMBIGUOUS,
    STATE_ERROR,
    STATE_EXISTS,
    STATE_MISSING,
    STATE_UNKNOWN,
    normalise_name,
    split_path,
)

PARENT_PLANNER_VERSION = "v2.2.6_parent_planner"

STAGE_INVENTORY = "inventory"
STAGE_MANUAL_AUTHORITY = "manual_authority"
STAGE_LOCAL_ELIGIBILITY = "local_eligibility"
STAGE_CANDIDATES = "candidates"
STAGE_FOLDER_STRUCTURE = "folder_structure"
STAGE_LIVE_VERIFICATION = "live_verification"
STAGE_PROPOSALS = "proposals"

STAGES: tuple = (
    STAGE_INVENTORY,
    STAGE_MANUAL_AUTHORITY,
    STAGE_LOCAL_ELIGIBILITY,
    STAGE_CANDIDATES,
    STAGE_FOLDER_STRUCTURE,
    STAGE_LIVE_VERIFICATION,
    STAGE_PROPOSALS,
)

OUTCOME_READY = "ready_to_move"
OUTCOME_ALREADY_PLACED = "already_correctly_placed"
OUTCOME_MISSING_FOLDER = "missing_destination_folder"
OUTCOME_UNKNOWN_FOLDER = "destination_folder_unknown"
OUTCOME_AMBIGUOUS_FOLDER = "destination_folder_ambiguous"
OUTCOME_NEEDS_VERIFICATION = "requires_live_verification"
OUTCOME_HELD_CONFLICT = "held_for_genuine_conflict"
OUTCOME_HELD_MANUAL = "held_for_manual_authority"
OUTCOME_HELD_METADATA = "held_for_metadata"
OUTCOME_HELD_AUTHORITY = "held_for_authority_conflict"
OUTCOME_HELD_MEMBERSHIP = "held_for_membership"
OUTCOME_HELD_NOT_EXECUTABLE = "held_not_executable"
OUTCOME_REJECTED = "rejected"

OUTCOMES: tuple = (
    OUTCOME_READY,
    OUTCOME_ALREADY_PLACED,
    OUTCOME_MISSING_FOLDER,
    OUTCOME_UNKNOWN_FOLDER,
    OUTCOME_AMBIGUOUS_FOLDER,
    OUTCOME_NEEDS_VERIFICATION,
    OUTCOME_HELD_CONFLICT,
    OUTCOME_HELD_MANUAL,
    OUTCOME_HELD_METADATA,
    OUTCOME_HELD_AUTHORITY,
    OUTCOME_HELD_MEMBERSHIP,
    OUTCOME_HELD_NOT_EXECUTABLE,
    OUTCOME_REJECTED,
)


class FolderCache:
    """Deprecated shim kept for callers from v2.2.5. Use FolderInventory instead."""

    def __init__(self) -> None:
        self._inventory = FolderInventory()
        self.lookups = 0
        self.hits = 0

    def get(self, folder_id: str) -> Optional[Dict[str, Any]]:
        return self._inventory._listings.get(str(folder_id or "")) and {
            "verified": self._inventory._listings[str(folder_id or "")].complete
        }

    def put(self, folder_id: str, entry: Mapping[str, Any]) -> None:
        self._inventory.seed(folder_id, {}, complete=bool(entry.get("verified", True)))

    def resolve(self, folder_id: str, loader: Callable[[str], Mapping[str, Any]]) -> Dict[str, Any]:
        cached = self.get(folder_id)
        if cached is not None:
            self.hits += 1
            return cached
        self.lookups += 1
        entry = dict(loader(folder_id) or {})
        self.put(folder_id, entry)
        return entry

    def snapshot(self) -> Dict[str, Any]:
        return {"folders": len(self._inventory._listings), "lookups": self.lookups, "hits": self.hits}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _folder_path(parent_path: Any, parent_genre: Any) -> str:
    base = "/".join(split_path(parent_path))
    genre = _text(parent_genre)
    if not genre:
        return base
    return f"{base}/{genre}" if base else genre


def _destination_from_track(
    track: Mapping[str, Any],
    parent_genre: str,
    *,
    inventory: Optional[FolderInventory],
    roots: Mapping[str, str],
    destination_root_id: str,
    destination_root_path: str,
    destination_root_only: bool = False,
) -> Dict[str, Any]:
    """Resolve this track's destination folder, keeping every folder fact separate.

    ``destination_root_only`` enforces the organisation policy (v2.2.6.2): the destination is
    resolved strictly inside the configured destination root (the Vault). A source folder can never
    satisfy a missing Vault genre path, because a source root is a membership input, not a fallback
    destination.
    """
    explicit_path = _text(track.get("destination_folder_path"))
    explicit_id = _text(track.get("destination_folder_id"))
    explicit_verified = bool(track.get("destination_folder_verified", False))
    path = explicit_path or _folder_path(
        _text(track.get("destination_root_path")) or destination_root_path, parent_genre
    )

    if explicit_id and explicit_verified:
        return {
            "state": STATE_EXISTS,
            "folder_id": explicit_id,
            "path": path,
            "detail": "the caller supplied a verified destination folder ID",
            "root": _text(track.get("destination_root")),
        }
    if inventory is None:
        if explicit_id:
            # A present ID is evidence that the folder was resolved elsewhere. Its existence was not
            # re-read here, so the folder claim is used but the file placement still needs a verifier.
            return {
                "state": STATE_EXISTS,
                "folder_id": explicit_id,
                "path": path,
                "detail": "a destination ID was supplied; the folder existence was not re-read",
                "root": _text(track.get("destination_root")),
            }
        return {
            "state": STATE_UNKNOWN,
            "folder_id": "",
            "path": path,
            "detail": "no folder inventory and no destination folder ID: not read",
            "root": _text(track.get("destination_root")),
        }

    if destination_root_only:
        root_id = destination_root_id or _text(track.get("destination_root_id"))
        resolved = inventory.resolve(root_id, path)
        resolved["root"] = _text(track.get("destination_root"))
        if explicit_id and resolved.get("state") == STATE_EXISTS:
            if explicit_id != _text(resolved.get("folder_id")):
                return {
                    **resolved,
                    "state": STATE_AMBIGUOUS,
                    "ambiguous_ids": sorted({explicit_id, _text(resolved.get("folder_id"))}),
                    "detail": "the supplied destination ID is not the folder this path resolves to",
                }
        if not root_id:
            resolved["detail"] = resolved.get("detail") or "no configured destination root"
        return resolved

    if roots:
        resolved = inventory.resolve_in_roots(
            roots, path, preferred=_text(track.get("destination_root"))
        )
        if resolved.get("state") == STATE_EXISTS:
            return resolved
        if not destination_root_id and not explicit_path:
            return resolved
        # A configured single root narrows the search to that root.
        if destination_root_id:
            single = inventory.resolve(destination_root_id, path)
            return {**single, "root": _text(track.get("destination_root"))}
        return resolved

    root_id = destination_root_id or _text(track.get("destination_root_id"))
    resolved = inventory.resolve(root_id, path)
    resolved["root"] = _text(track.get("destination_root"))
    if explicit_id and resolved.get("state") != STATE_AMBIGUOUS:
        # An explicit ID is only usable when the inventory does not contradict it.
        return resolved
    return resolved


def plan_parent_movements(
    tracks: Iterable[Mapping[str, Any]],
    *,
    inventory: Optional[FolderInventory] = None,
    roots: Optional[Mapping[str, str]] = None,
    destination_root_id: str = "",
    destination_root_path: str = "",
    verify: Optional[Callable[[str], Mapping[str, Any]]] = None,
    stage_hook: Optional[Callable[[str, Mapping[str, Any]], None]] = None,
    destination_root_only: bool = False,
) -> Dict[str, Any]:
    """Plan parent movements in the safe, cheap order.

    Each track mapping carries ``file_id``, ``name``, ``parent_genre``, ``parent_confidence``,
    ``parent_provenance``, ``manual_lock``, ``conflicts``, ``identity_verified``, ``quarantined``,
    ``current_folder_id``, ``current_folder_path``, ``destination_folder_path``,
    ``destination_folder_id`` (with ``destination_folder_verified``), ``sheet_genre`` and
    ``source_root``.

    ``verify(file_id)`` must return ``{"verified": bool, "current_folder_id": str,
    "current_folder_path": str, "trashed": bool, "missing": bool}``. It may also return
    ``origin`` (``source``/``vault``/``""``) and ``origin_reason`` when the caller walked the live
    parent chain. A verified parent whose live ancestry resolves to no configured root is held, not
    moved. It is called only for a locally eligible candidate whose placement cannot be decided from
    verified facts.

    ``track["membership_role"]`` (``source``/``vault``/``unknown``/``conflict``) is optional. When it
    is present, ``unknown`` and ``conflict`` are held: neither root is assumed.
    """
    inv = inventory
    root_map = dict(roots or {})
    rows = list(tracks or [])
    stage_counts: Dict[str, int] = {stage: 0 for stage in STAGES}

    def stage(name: str, detail: Mapping[str, Any]) -> None:
        stage_counts[name] = stage_counts.get(name, 0) + 1
        if stage_hook is not None:
            stage_hook(name, detail)

    stage(STAGE_INVENTORY, {"tracks": len(rows)})
    stage(STAGE_MANUAL_AUTHORITY, {"tracks": len(rows)})

    candidates: List[Dict[str, Any]] = []
    held_conflict: List[str] = []
    held_manual: List[str] = []
    held_metadata: List[str] = []
    held_authority: List[str] = []
    held_membership: List[str] = []
    membership_details: Dict[str, str] = {}
    for track in rows:
        fid = _text(track.get("file_id"))
        if not fid:
            continue
        membership_role = _text(track.get("membership_role")).lower()
        if membership_role in ("unknown", "conflict"):
            held_membership.append(fid)
            membership_details[fid] = _text(track.get("membership_detail")) or (
                "the stored membership conflicts between roots"
                if membership_role == "conflict"
                else "the stored membership is unknown"
            )
            continue
        parent = parent_authority(
            genre_value=track.get("parent_genre"),
            genre_confidence=track.get("parent_confidence"),
            genre_provenance=track.get("parent_provenance") or (),
            durable=track.get("durable"),
            manual_lock=track.get("manual_lock"),
            conflicts=track.get("conflicts") or (),
            identity_verified=bool(track.get("identity_verified", True)),
            quarantined=bool(track.get("quarantined", False)),
            authority_read_ok=bool(track.get("authority_read_ok", True)),
            pending_genre_authority=track.get("pending_genre_authority") or (),
            pending_unrelated_providers=track.get("pending_unrelated_providers") or (),
            subgenre_resolved=bool(track.get("subgenre_resolved")),
        )
        stage(STAGE_LOCAL_ELIGIBILITY, {"file_id": fid})
        if parent["hold_reason"] == "manual_lock":
            held_manual.append(fid)
            continue
        if parent["hold_reason"] in ("genuine_recording_conflict", "parent_genre_low_confidence"):
            held_conflict.append(fid)
            continue
        if not parent["parent_routing_eligible"]:
            held_metadata.append(fid)
            continue
        sheet_genre = _text(track.get("sheet_genre"))
        if sheet_genre and not values_agree("genre", sheet_genre, parent["parent_value"]):
            # The parent classification used by the move must be the accepted authority.
            held_authority.append(fid)
            continue
        candidates.append({"track": track, "parent": parent})

    stage(STAGE_CANDIDATES, {"candidates": len(candidates)})

    folder_decisions: Dict[str, Dict[str, Any]] = {}
    for candidate in candidates:
        track = candidate["track"]
        resolved = _destination_from_track(
            track,
            candidate["parent"]["parent_value"],
            inventory=inv,
            roots=root_map,
            destination_root_id=destination_root_id,
            destination_root_path=destination_root_path,
            destination_root_only=destination_root_only,
        )
        candidate["destination"] = resolved
        path = _text(resolved.get("path")) or _folder_path(destination_root_path, candidate["parent"]["parent_value"])
        folder_decisions.setdefault(
            path,
            {
                "path": path,
                "root": _text(resolved.get("root")),
                "state": _text(resolved.get("state")),
                "folder_id": _text(resolved.get("folder_id")),
                "exists": resolved.get("state") == STATE_EXISTS,
                "create_required": resolved.get("state") == STATE_MISSING,
                "ambiguous_ids": list(resolved.get("ambiguous_ids") or []),
                "detail": _text(resolved.get("detail")),
            },
        )
    stage(STAGE_FOLDER_STRUCTURE, {"folders": len(folder_decisions)})

    proposals: List[Dict[str, Any]] = []
    counts = {
        "metadata_eligible": len(candidates),
        "requires_live_verification": 0,
        "ready_to_move": 0,
        "already_correctly_placed": 0,
        "missing_destination_folder": 0,
        "destination_folder_unknown": 0,
        "destination_folder_ambiguous": 0,
        "held_for_genuine_conflict": len(held_conflict),
        "held_for_manual_authority": len(held_manual),
        "held_for_metadata": len(held_metadata),
        "held_for_authority_conflict": len(held_authority),
        "held_for_membership": len(held_membership),
        "held_not_executable": 0,
        "rejected": 0,
    }
    rows_by_id = {_text(track.get("file_id")): track for track in rows}
    for fid in held_membership:
        held_track = rows_by_id.get(fid) or {}
        proposals.append(
            {
                "file_id": fid,
                "name": _text(held_track.get("name")),
                "outcome": OUTCOME_HELD_MEMBERSHIP,
                "source_root": _text(held_track.get("source_root")),
                "detail": membership_details.get(fid, "membership is not proven"),
                "create_folder": False,
            }
        )
    for candidate in candidates:
        track = candidate["track"]
        parent_value = candidate["parent"]["parent_value"]
        fid = _text(track.get("file_id"))
        current_id = _text(track.get("current_folder_id"))
        current_path = _text(track.get("current_folder_path"))
        destination = candidate["destination"]
        destination_state = _text(destination.get("state"))
        destination_id = _text(destination.get("folder_id"))
        destination_path = _text(destination.get("path")) or _folder_path(
            destination_root_path, parent_value
        )
        base = {
            "file_id": fid,
            "name": _text(track.get("name")),
            "parent_genre": parent_value,
            "source_root": _text(track.get("source_root")),
            "destination_root": _text(destination.get("root")),
            "current_folder_id": current_id,
            "current_folder_path": current_path,
            "destination_folder_id": destination_id,
            "destination_path": destination_path,
        }

        if destination_state in (STATE_UNKNOWN, STATE_ERROR):
            counts["destination_folder_unknown"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_UNKNOWN_FOLDER,
                    "detail": _text(destination.get("detail")) or "the destination was not verified",
                    "create_folder": False,
                }
            )
            continue
        if destination_state == STATE_AMBIGUOUS:
            counts["destination_folder_ambiguous"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_AMBIGUOUS_FOLDER,
                    "detail": _text(destination.get("detail")),
                    "ambiguous_ids": list(destination.get("ambiguous_ids") or []),
                    "create_folder": False,
                }
            )
            continue
        if destination_state == STATE_MISSING:
            counts["missing_destination_folder"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_MISSING_FOLDER,
                    "detail": _text(destination.get("detail")),
                    "create_folder": True,
                    "create_parent_id": _text(destination.get("parent_id")),
                }
            )
            continue
        if destination_state != STATE_EXISTS or not destination_id:
            counts["destination_folder_unknown"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_UNKNOWN_FOLDER,
                    "detail": "the destination state is not usable",
                    "create_folder": False,
                }
            )
            continue

        # Placement facts. ID equality is proof. A path match is proof only for a verified folder.
        if current_id and current_id == destination_id:
            counts["already_correctly_placed"] += 1
            proposals.append(
                {**base, "outcome": OUTCOME_ALREADY_PLACED, "detail": "the current parent is the destination"}
            )
            continue
        if current_path and normalise_name(current_path) == normalise_name(destination_path):
            counts["already_correctly_placed"] += 1
            proposals.append(
                {**base, "outcome": OUTCOME_ALREADY_PLACED, "detail": "the current path is the destination path"}
            )
            continue

        if verify is None:
            counts["requires_live_verification"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_NEEDS_VERIFICATION,
                    "detail": "no verification callback: the current parent cannot be confirmed",
                }
            )
            continue

        counts["requires_live_verification"] += 1
        stage(STAGE_LIVE_VERIFICATION, {"file_id": fid})
        result = dict(verify(fid) or {})
        if result.get("missing") or result.get("trashed"):
            counts["rejected"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_REJECTED,
                    "detail": "the file is missing, trashed or unreadable",
                }
            )
            continue
        verified = result.get("verified") is True
        if verified and "origin" in result and not _text(result.get("origin")):
            counts["held_for_membership"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_HELD_MEMBERSHIP,
                    "detail": (
                        "the live parent chain resolves to no configured root: "
                        f"{_text(result.get('origin_reason')) or 'unproven'}"
                    ),
                    "live_ancestry": list(result.get("ancestry_chain") or []),
                }
            )
            continue
        if result.get("current_folder_id"):
            current_id = _text(result["current_folder_id"])
        if result.get("current_folder_path"):
            current_path = _text(result["current_folder_path"])
        if not verified:
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_NEEDS_VERIFICATION,
                    "current_folder_id": current_id,
                    "current_folder_path": current_path,
                    "detail": "the verifier did not confirm the current parent",
                }
            )
            continue
        if current_id and current_id == destination_id:
            counts["already_correctly_placed"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_ALREADY_PLACED,
                    "current_folder_id": current_id,
                    "current_folder_path": current_path,
                    "detail": "the verified current parent is the destination",
                }
            )
            continue
        if current_path and normalise_name(current_path) == normalise_name(destination_path):
            counts["already_correctly_placed"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_ALREADY_PLACED,
                    "current_folder_id": current_id,
                    "current_folder_path": current_path,
                    "detail": "the verified current path is the destination path",
                }
            )
            continue
        live_chain = [str(item) for item in (result.get("ancestry_chain") or []) if str(item)]
        if destination_id and destination_id in live_chain:
            # The file is already inside the destination, in a preserved sub-folder. Flattening it
            # would discard an intentional placement, so it is a verified no-op.
            counts["already_correctly_placed"] += 1
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_ALREADY_PLACED,
                    "current_folder_id": current_id,
                    "current_folder_path": current_path,
                    "placement": "nested_under_destination",
                    "detail": "the live parent chain is already inside the destination folder",
                }
            )
            continue
        if not current_id:
            proposals.append(
                {
                    **base,
                    "outcome": OUTCOME_NEEDS_VERIFICATION,
                    "current_folder_id": "",
                    "current_folder_path": current_path,
                    "detail": "the verifier returned no current parent ID",
                }
            )
            continue
        counts["ready_to_move"] += 1
        proposals.append(
            {
                **base,
                "outcome": OUTCOME_READY,
                "current_folder_id": current_id,
                "current_folder_path": current_path,
                "detail": "the verified current parent differs from the verified destination",
            }
        )
    stage(STAGE_PROPOSALS, {"proposals": len(proposals)})

    outcome_counts = {outcome: 0 for outcome in OUTCOMES}
    for proposal in proposals:
        outcome_counts[proposal["outcome"]] = outcome_counts.get(proposal["outcome"], 0) + 1
    accounted = sum(outcome_counts.values())
    source_split = {"source": 0, "vault": 0, "unknown": 0}
    for proposal in proposals:
        role = _text(proposal.get("source_root")).lower()
        if role in ("source", "vault"):
            source_split[role] += 1
        else:
            source_split["unknown"] += 1

    return {
        "version": PARENT_PLANNER_VERSION,
        "tracks": len(rows),
        "counts": counts,
        "proposals": proposals,
        "outcome_counts": outcome_counts,
        "reconciliation": {
            "candidates": len(candidates) + len(held_membership),
            "proposals": len(proposals),
            "accounted": accounted,
            "balanced": accounted == len(proposals) == len(candidates) + len(held_membership),
            "by_source": source_split,
        },
        "folder_decisions": sorted(folder_decisions.values(), key=lambda item: item["path"]),
        "folder_inventory": inv.snapshot() if inv is not None else None,
        "stages": stage_counts,
        "stage_order": list(STAGES),
        "membership": {
            "held": len(held_membership),
            "details": membership_details,
        },
        "destination_policy": "vault_root_only" if destination_root_only else "configured_roots",
        "safety": {
            "no_drive_writes": True,
            "live_verification_only_for_candidates": True,
            "manual_authority_preserved": True,
            "no_arbitrary_folder_creation": True,
            "no_ready_move_without_verification": True,
            "ambiguous_folder_never_created": True,
            "incomplete_read_never_creates": True,
        },
        "note": (
            "Local eligibility is decided before any live inspection, so an ineligible track costs "
            "no Drive request. A folder is created once per verified-missing path, and only after "
            "approval. No track is ready to move without a verified current parent."
        ),
    }


def benchmark_planner(
    tracks: Sequence[Mapping[str, Any]],
    *,
    inventory: Optional[FolderInventory] = None,
    roots: Optional[Mapping[str, str]] = None,
    destination_root_id: str = "",
    destination_root_path: str = "",
    verify: Optional[Callable[[str], Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compare the modelled v2.2.4 order with observed calls in this order.

    ``modelled_before_calls`` is exactly ``len(tracks)``: one live inspection per track under the
    v2.2.4 order. It is a model, not a measurement. ``observed_after_calls`` counts the verification
    calls and folder-inventory reads that this planner actually made. When no verifier is supplied
    the run is a fixture: nothing is reported as measured.
    """
    calls = {"count": 0}

    def counting_verify(file_id: str) -> Mapping[str, Any]:
        calls["count"] += 1
        if verify is None:
            raise RuntimeError("no verifier was supplied to the benchmark")
        return verify(file_id)

    before_inventory_requests = inventory.requests if inventory is not None else 0
    plan = plan_parent_movements(
        tracks,
        inventory=inventory,
        roots=roots,
        destination_root_id=destination_root_id,
        destination_root_path=destination_root_path,
        verify=counting_verify if verify is not None else None,
    )
    after_inventory_requests = inventory.requests if inventory is not None else 0
    modelled_before = len(list(tracks or []))
    observed_after = calls["count"] + max(0, after_inventory_requests - before_inventory_requests)
    is_fixture = verify is None
    return {
        "version": PARENT_PLANNER_VERSION,
        "tracks": modelled_before,
        "modelled_before_calls": modelled_before,
        "observed_after_calls": observed_after,
        "observed_verification_calls": calls["count"],
        "observed_folder_reads": max(0, after_inventory_requests - before_inventory_requests),
        "reduction": modelled_before - observed_after,
        "reduction_percent": (
            round(100.0 * (modelled_before - observed_after) / modelled_before, 2)
            if modelled_before
            else 0.0
        ),
        "counts": plan["counts"],
        "folder_inventory": plan.get("folder_inventory"),
        "measured": not is_fixture,
        "evidence": (
            "fixture_planner_calls_only" if is_fixture else "modelled_before_vs_observed_after"
        ),
        "before_is_modelled": True,
        "after_is_observed": True,
        "note": (
            "The before figure models the v2.2.4 order (one request per track). The after figure "
            "counts the calls this run made. A fixture run makes no live Drive call and is not a "
            "production measurement."
            if is_fixture
            else "The before figure is modelled; the after figure is observed from this run."
        ),
    }


def apply_execution_parity(
    plan: Mapping[str, Any],
    *,
    executable_ids: Iterable[str],
    reasons: Optional[Mapping[str, str]] = None,
    checked: bool = True,
    detail: str = "",
) -> Dict[str, Any]:
    """Make ``ready_to_move`` mean executable (v2.2.6.2).

    The caller runs the real movement planner/executor preflight for the ready IDs. A ready proposal
    that the execution contract does not accept becomes ``held_not_executable`` with the executor's
    own reason. Counts and outcome totals are recomputed from the same proposals, so the preview can
    never claim more executable work than the executor will accept.

    ``checked=False`` records that no execution preflight ran. Ready items are then held with
    ``detail`` as the reason, because an unchecked plan is not executable.
    """
    allowed = {str(fid) for fid in (executable_ids or []) if str(fid)}
    hold_reasons = {str(k): str(v) for k, v in dict(reasons or {}).items()}
    out = {**dict(plan)}
    proposals: List[Dict[str, Any]] = []
    held = 0
    for proposal in plan.get("proposals") or []:
        item = dict(proposal)
        if item.get("outcome") == OUTCOME_READY:
            fid = _text(item.get("file_id"))
            if fid not in allowed:
                held += 1
                item["outcome_before_parity"] = OUTCOME_READY
                item["outcome"] = OUTCOME_HELD_NOT_EXECUTABLE
                item["execution_hold"] = hold_reasons.get(fid) or (
                    detail or "the execution preflight did not accept this file"
                )
        proposals.append(item)
    outcome_counts = {outcome: 0 for outcome in OUTCOMES}
    for item in proposals:
        outcome_counts[item["outcome"]] = outcome_counts.get(item["outcome"], 0) + 1
    counts = dict(plan.get("counts") or {})
    counts["ready_to_move"] = outcome_counts.get(OUTCOME_READY, 0)
    counts["held_not_executable"] = outcome_counts.get(OUTCOME_HELD_NOT_EXECUTABLE, 0)
    out["proposals"] = proposals
    out["counts"] = counts
    out["outcome_counts"] = outcome_counts
    out["parity"] = {
        "checked": bool(checked),
        "executable": len(allowed),
        "held_after_check": held,
        "detail": detail,
        "contract": "ready means accepted by the guarded parent-route executor preflight",
    }
    out["safety"] = {**(plan.get("safety") or {}), "ready_means_executable": True}
    recon = dict(plan.get("reconciliation") or {})
    recon["accounted"] = len(proposals)
    recon["balanced"] = sum(outcome_counts.values()) == len(proposals) == int(
        recon.get("candidates") or len(proposals)
    )
    out["reconciliation"] = recon
    return out
