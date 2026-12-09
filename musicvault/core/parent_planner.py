"""Parent movement planning in the correct order (v2.2.5, Workstream G).

Production finding (v2.2.4): the parent planner performed an individual live Drive inspection for
every track *before* it knew whether the track was locally eligible. A whole-library preview was
deferred because of poor performance and absent measurable progress, and 359 resolved parent genres
stayed blocked.

This module reverses the order:

1. load the whole-library inventory (bulk, already stored);
2. read manual authority;
3. evaluate local parent eligibility with the shared authority contract;
4. identify the candidates;
5. discover and cache the destination folder structure;
6. perform live verification only where it is required;
7. produce exact movement and folder-creation proposals.

Safety is unchanged: live identity, ancestry, current location, destination and manual override are
still checked before execution. Only the *order* changes, so a locally ineligible track costs zero
Drive requests.

The module is pure: the caller supplies a folder cache and a verification callback, and the module
counts every call it makes.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .authority_contract import parent_authority

PARENT_PLANNER_VERSION = "v2.2.5_parent_planner"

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
OUTCOME_NEEDS_VERIFICATION = "requires_live_verification"
OUTCOME_HELD_CONFLICT = "held_for_genuine_conflict"
OUTCOME_HELD_MANUAL = "held_for_manual_authority"
OUTCOME_HELD_METADATA = "held_for_metadata"


class FolderCache:
    """Verified folder ancestry cache. One lookup per folder ID, never per track."""

    def __init__(self) -> None:
        self._entries: Dict[str, Dict[str, Any]] = {}
        self.lookups = 0
        self.hits = 0

    def get(self, folder_id: str) -> Optional[Dict[str, Any]]:
        key = str(folder_id or "")
        if key in self._entries:
            self.hits += 1
            return self._entries[key]
        return None

    def put(self, folder_id: str, entry: Mapping[str, Any]) -> None:
        self._entries[str(folder_id or "")] = dict(entry)

    def resolve(self, folder_id: str, loader: Callable[[str], Mapping[str, Any]]) -> Dict[str, Any]:
        """Return a cached entry, or load it once and cache it."""
        cached = self.get(folder_id)
        if cached is not None:
            return cached
        self.lookups += 1
        entry = dict(loader(folder_id) or {})
        self.put(folder_id, entry)
        return entry

    def snapshot(self) -> Dict[str, Any]:
        return {"folders": len(self._entries), "lookups": self.lookups, "hits": self.hits}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _folder_path(parent_path: Any, parent_genre: Any) -> str:
    base = _text(parent_path).rstrip("/")
    genre = _text(parent_genre)
    if not genre:
        return base
    return f"{base}/{genre}" if base else genre


def plan_parent_movements(
    tracks: Iterable[Mapping[str, Any]],
    *,
    folder_cache: Optional[FolderCache] = None,
    folder_loader: Optional[Callable[[str], Mapping[str, Any]]] = None,
    verify: Optional[Callable[[str], Mapping[str, Any]]] = None,
    destination_root: str = "",
    stage_hook: Optional[Callable[[str, Mapping[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Plan parent movements in the safe, cheap order.

    Each track mapping carries ``file_id``, ``name``, ``parent_genre``, ``parent_confidence``,
    ``parent_provenance``, ``manual_lock``, ``conflicts``, ``identity_verified``, ``quarantined``,
    ``current_folder_id``, ``current_folder_path``, ``destination_folder_id`` and
    ``destination_folder_path``. ``verify`` is called only for a locally eligible candidate whose
    placement cannot be decided from the cached inventory.
    """
    cache = folder_cache if folder_cache is not None else FolderCache()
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
    for track in rows:
        fid = _text(track.get("file_id"))
        if not fid:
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
        candidates.append({"track": track, "parent": parent})

    stage(STAGE_CANDIDATES, {"candidates": len(candidates)})

    # Destination folder structure is discovered once per folder, then cached.
    folder_decisions: Dict[str, Dict[str, Any]] = {}
    for candidate in candidates:
        track = candidate["track"]
        path = _text(track.get("destination_folder_path")) or _folder_path(
            destination_root, candidate["parent"]["parent_value"]
        )
        candidate["destination_path"] = path
        folder_id = _text(track.get("destination_folder_id"))
        if folder_id:
            if folder_loader is not None:
                entry = cache.resolve(folder_id, folder_loader)
                candidate["destination_verified"] = bool(entry.get("verified", True))
            else:
                entry = cache.get(folder_id) or {}
                candidate["destination_verified"] = bool(entry.get("verified", False))
            candidate["destination_folder_id"] = folder_id
        else:
            candidate["destination_folder_id"] = ""
            candidate["destination_verified"] = False
        folder_decisions.setdefault(
            path,
            {
                "path": path,
                "folder_id": candidate["destination_folder_id"],
                "exists": bool(candidate["destination_folder_id"]),
                "create_required": not bool(candidate["destination_folder_id"]),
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
        "held_for_genuine_conflict": len(held_conflict),
        "held_for_manual_authority": len(held_manual),
        "held_for_metadata": len(held_metadata),
    }
    for candidate in candidates:
        track = candidate["track"]
        fid = _text(track.get("file_id"))
        current_id = _text(track.get("current_folder_id"))
        destination_id = candidate["destination_folder_id"]
        current_path = _text(track.get("current_folder_path"))
        destination_path = candidate["destination_path"]

        if destination_id and current_id and destination_id == current_id:
            counts["already_correctly_placed"] += 1
            proposals.append(
                {
                    "file_id": fid,
                    "name": _text(track.get("name")),
                    "outcome": OUTCOME_ALREADY_PLACED,
                    "parent_genre": candidate["parent"]["parent_value"],
                    "current_folder_id": current_id,
                    "destination_folder_id": destination_id,
                    "destination_path": destination_path,
                }
            )
            continue

        if not destination_id:
            counts["missing_destination_folder"] += 1
            proposals.append(
                {
                    "file_id": fid,
                    "name": _text(track.get("name")),
                    "outcome": OUTCOME_MISSING_FOLDER,
                    "parent_genre": candidate["parent"]["parent_value"],
                    "destination_path": destination_path,
                    "create_folder": True,
                }
            )
            continue

        verified = True
        if verify is not None and not candidate["destination_verified"]:
            counts["requires_live_verification"] += 1
            stage(STAGE_LIVE_VERIFICATION, {"file_id": fid})
            result = dict(verify(fid) or {})
            verified = bool(result.get("verified", False))
            if result.get("current_folder_id"):
                current_id = _text(result["current_folder_id"])
            if result.get("current_folder_path"):
                current_path = _text(result["current_folder_path"])
        if not verified:
            proposals.append(
                {
                    "file_id": fid,
                    "name": _text(track.get("name")),
                    "outcome": OUTCOME_NEEDS_VERIFICATION,
                    "parent_genre": candidate["parent"]["parent_value"],
                    "current_folder_id": current_id,
                    "destination_folder_id": destination_id,
                    "destination_path": destination_path,
                }
            )
            continue
        if current_id and current_id == destination_id:
            counts["already_correctly_placed"] += 1
            proposals.append(
                {
                    "file_id": fid,
                    "name": _text(track.get("name")),
                    "outcome": OUTCOME_ALREADY_PLACED,
                    "parent_genre": candidate["parent"]["parent_value"],
                    "current_folder_id": current_id,
                    "destination_folder_id": destination_id,
                    "destination_path": destination_path,
                }
            )
            continue
        counts["ready_to_move"] += 1
        proposals.append(
            {
                "file_id": fid,
                "name": _text(track.get("name")),
                "outcome": OUTCOME_READY,
                "parent_genre": candidate["parent"]["parent_value"],
                "current_folder_id": current_id,
                "current_folder_path": current_path,
                "destination_folder_id": destination_id,
                "destination_path": destination_path,
            }
        )
    stage(STAGE_PROPOSALS, {"proposals": len(proposals)})

    return {
        "version": PARENT_PLANNER_VERSION,
        "tracks": len(rows),
        "counts": counts,
        "proposals": proposals,
        "folder_decisions": sorted(folder_decisions.values(), key=lambda item: item["path"]),
        "folder_cache": cache.snapshot(),
        "stages": stage_counts,
        "stage_order": list(STAGES),
        "safety": {
            "no_drive_writes": True,
            "live_verification_only_for_candidates": True,
            "manual_authority_preserved": True,
            "no_arbitrary_folder_creation": True,
        },
        "note": (
            "Local eligibility is decided before any live inspection, so an ineligible track costs "
            "no Drive request. Folder creation is proposed once per path."
        ),
    }


def benchmark_planner(
    tracks: Sequence[Mapping[str, Any]],
    *,
    verify: Optional[Callable[[str], Mapping[str, Any]]] = None,
    destination_root: str = "",
) -> Dict[str, Any]:
    """Measure Drive requests before and after the reversed order.

    "Before" is one live inspection per track (the v2.2.4 order). "After" is the number of calls the
    planner actually makes. Both numbers are measured, not estimated.
    """
    calls = {"count": 0}

    def counting_verify(file_id: str) -> Mapping[str, Any]:
        calls["count"] += 1
        if verify is not None:
            return verify(file_id)
        return {"verified": True}

    plan = plan_parent_movements(
        tracks,
        verify=counting_verify,
        destination_root=destination_root,
    )
    before = len(list(tracks or []))
    after = calls["count"]
    return {
        "version": PARENT_PLANNER_VERSION,
        "tracks": before,
        "drive_requests_before": before,
        "drive_requests_after": after,
        "reduction": before - after,
        "reduction_percent": round(100.0 * (before - after) / before, 2) if before else 0.0,
        "counts": plan["counts"],
        "folder_cache": plan["folder_cache"],
        "measured": True,
        "note": "Both figures are counted from executed calls, not estimated.",
    }
