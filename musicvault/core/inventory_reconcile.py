"""Read-only reconciliation of stored source inventory against the live Drive listing.

The v2.1.5 device evidence showed 902 stored inventory source IDs but only 734 audio children in
the direct listing of the configured source folder. That gap is *evidence of a listing difference*,
not evidence of deletion, nesting or staleness, and the brief forbids inferring any of those.
This module therefore reports exactly what the API returned for each unmatched stored ID:

* ``matched_recursive_only`` - the file is under the source tree but not a direct child;
* ``elsewhere_under_vault``  - the file's current parent is inside the Vault tree;
* ``trashed``                - Drive explicitly reports ``trashed=true``;
* ``inaccessible``           - Drive answered 403/404 for this exact ID. A 404 is reported as
  ``not_found`` evidence, never rewritten as "deleted";
* ``non_audio_or_filtered``  - the file exists but its observed type/extension is outside audio
  scope, which also explains a missing item without implying absence;
* ``unknown``                - anything else, including an API error that is not a clean status.

Nothing here writes: no inventory update, no stale marking, no move, no folder creation. Every
listing failure is recorded and the affected IDs stay ``unknown`` rather than becoming absences.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..config import redact_secrets

REPORT_VERSION = "1.0"
MODE = "read_only_inventory_reconciliation"
DIRECT_PAGE_SIZE = 1000
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"

_AUDIO_EXTENSIONS = (
    ".mp3", ".wav", ".flac", ".aiff", ".aif", ".m4a", ".ogg", ".opus", ".aac", ".wma", ".alac",
)

NOTES: Sequence[str] = (
    "A stored inventory ID that the live listing did not return is a listing difference, not proof "
    "of deletion, nesting or staleness. Each such ID is classified from the metadata the API "
    "returned for it during this read-only run.",
    "A recursive walk can see files that a direct listing cannot; matched_recursive_only means the "
    "file was observed under the source tree, so it is not missing.",
    "Items that could not be inspected stay 'unknown' and must be reviewed on the device; they are "
    "never silently marked absent and nothing is removed from inventory.",
)

LIMITATIONS: Sequence[str] = (
    "No Google Drive, Sheet or database mutation is performed. No folder is created and no file is "
    "moved, renamed or trashed.",
    "Provider/network research is not contacted; only Drive metadata is read.",
    "Drive sharing/permission changes made outside this run are not attempted to be repaired.",
    "The report is a bounded sample for unmatched items (sample_limit) while counts cover every "
    "stored source ID; the sample is not a substitute for the full local export.",
)


def _utc_iso(moment: Optional[datetime] = None) -> str:
    return (moment or datetime.now(timezone.utc)).isoformat()


def _safe_error(exc: BaseException) -> str:
    return redact_secrets(f"{type(exc).__name__}: {exc}")


def _http_status(exc: BaseException) -> Optional[int]:
    """Best-effort HTTP status from googleapiclient/requests style exceptions (read-only)."""
    for candidate in (
        getattr(getattr(exc, "resp", None), "status", None),
        getattr(exc, "status_code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
        getattr(getattr(exc, "response", None), "status", None),
    ):
        try:
            value = int(candidate)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if value:
            return value
    text = str(exc)
    for code in (403, 404):
        if f" {code}" in f" {text}" or f"HTTP {code}" in text:
            return code
    return None


def _is_audio(name: str, mime_type: str) -> bool:
    mime = str(mime_type or "")
    if mime.startswith("audio/") or mime in {
        "application/ogg", "application/x-flac", "application/vnd.apple.mpegurl",
    }:
        return True
    return Path(str(name or "")).suffix.casefold() in _AUDIO_EXTENSIONS


def _service_files_api(drive: Any) -> Any:
    """The Drive v3 `files()` resource, when the service exposes it (real client or test double)."""
    service = getattr(drive, "service", None)
    if service is None:
        return None
    files_api = getattr(service, "files", None)
    if files_api is None:
        return None
    try:
        return files_api()
    except TypeError:
        return files_api


def _list_page(files_api: Any, folder_id: str, page_token: Optional[str]) -> Dict[str, Any]:
    query = f"'{folder_id}' in parents and trashed = false"
    kwargs: Dict[str, Any] = {
        "q": query,
        "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,parents,trashed)",
        "supportsAllDrives": True,
        "includeItemsFromAllDrives": True,
        "pageSize": DIRECT_PAGE_SIZE,
        "pageToken": page_token,
    }
    try:
        return files_api.list(**kwargs).execute(num_retries=3)
    except TypeError:
        # A minimal double may not accept the Drive-specific keyword arguments.
        return files_api.list(q=query, pageToken=page_token).execute()


def _list_folder(
    drive: Any, folder_id: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, bool]:
    """List one folder. Returns (non-folder items, child folders, pages fetched, pagination_exposed)."""
    files_api = _service_files_api(drive)
    if files_api is not None:
        items: List[Dict[str, Any]] = []
        folders: List[Dict[str, Any]] = []
        token: Optional[str] = None
        tokens: Set[str] = set()
        pages = 0
        while True:
            response = _list_page(files_api, folder_id, token)
            pages += 1
            if response.get("incompleteSearch"):
                raise RuntimeError("Drive reported an incomplete listing for this folder.")
            for raw in response.get("files") or []:
                item = {
                    "id": str(raw.get("id") or ""),
                    "name": str(raw.get("name") or ""),
                    "mimeType": str(raw.get("mimeType") or ""),
                    "parents": [str(p) for p in (raw.get("parents") or [])],
                }
                if not item["id"]:
                    continue
                if item["mimeType"] == FOLDER_MIME:
                    folders.append(item)
                elif item["mimeType"] == SHORTCUT_MIME:
                    continue
                else:
                    items.append(item)
            token = response.get("nextPageToken")
            if not token:
                break
            if token in tokens:
                raise RuntimeError("Drive repeated a listing page token.")
            tokens.add(token)
        return items, folders, pages, True

    # Fallback for a service double that only implements the wrapper methods.
    audio = list(getattr(drive, "list_audio_children")(folder_id) or [])
    items = [
        {
            "id": str(entry.get("id") or ""),
            "name": str(entry.get("name") or ""),
            "mimeType": str(entry.get("mimeType") or ""),
            "parents": [str(p) for p in (entry.get("parents") or [])],
        }
        for entry in audio
        if str(entry.get("id") or "")
    ]
    folders = [
        {"id": str(fid), "name": str(name), "mimeType": FOLDER_MIME, "parents": [folder_id]}
        for name, ids in (getattr(drive, "get_children_folders")(folder_id) or {}).items()
        for fid in ids
    ]
    return items, folders, 0, False


def _walk(
    drive: Any, root_id: str, *, max_depth: int, label: str
) -> Dict[str, Any]:
    """Breadth-first, paginated, cycle-safe read-only walk of one root."""
    audio: Dict[str, Dict[str, Any]] = {}
    folders: Dict[str, Dict[str, Any]] = {root_id: {"id": root_id, "name": "", "depth": 0}}
    errors: List[Dict[str, Any]] = []
    pages = 0
    pagination_exposed = True
    depth_limited: List[str] = []
    raw_item_rows = 0

    frontier: List[Tuple[str, int]] = [(root_id, 0)]
    visited: Set[str] = set()
    while frontier:
        folder_id, depth = frontier.pop(0)
        if folder_id in visited:
            continue
        visited.add(folder_id)
        try:
            items, child_folders, page_count, exposed = _list_folder(drive, folder_id)
        except Exception as exc:  # a listing failure is reported, never treated as absence
            errors.append(
                {
                    "root": label,
                    "folder_id": folder_id,
                    "depth": depth,
                    "error": _safe_error(exc),
                    "http_status": _http_status(exc),
                }
            )
            continue
        pages += page_count
        pagination_exposed = pagination_exposed and exposed
        for item in items:
            raw_item_rows += 1
            audio.setdefault(item["id"], {**item, "depth": depth, "folder_id": folder_id})
        for folder in child_folders:
            folders.setdefault(folder["id"], {**folder, "depth": depth + 1})
            if depth + 1 > max_depth:
                depth_limited.append(folder["id"])
                continue
            frontier.append((folder["id"], depth + 1))

    return {
        "root_id": root_id,
        "audio": audio,
        "folders": folders,
        "errors": errors,
        "pages": pages,
        "pagination_exposed": pagination_exposed,
        "depth_limited_folders": sorted(depth_limited),
        "raw_item_rows": raw_item_rows,
        "duplicate_item_rows": max(0, raw_item_rows - len(audio)),
    }


def _inventory_source_tracks(db: Any, source_root: str) -> Dict[str, Dict[str, Any]]:
    rows: Dict[str, Dict[str, Any]] = {}
    tracks = db.get_all_tracks(live_only=False)
    for track in tracks:
        if not getattr(track, "is_live_source", False):
            continue
        configured = str(getattr(track, "configured_source_id", "") or "")
        if configured and configured != source_root:
            continue
        fid = str(getattr(track, "file_id", "") or "")
        if not fid:
            continue
        rows[fid] = {
            "file_id": fid,
            "name": str(getattr(track, "name", "") or ""),
            "configured_source_id": configured,
            "quarantined": bool(getattr(track, "quarantined", False)),
            "content_stale": bool(getattr(track, "content_stale", False)),
        }
    return rows


def _inspect(drive: Any, file_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    inspect = getattr(drive, "inspect_file", None)
    if inspect is None:
        return None, {"reason": "inspection_unavailable"}
    try:
        info = inspect(file_id) or {}
    except Exception as exc:
        return None, {"reason": "inspect_error", "http_status": _http_status(exc), "error_type": type(exc).__name__}
    return info, None


def _classify_unmatched(
    drive: Any,
    row: Dict[str, Any],
    *,
    recursive_ids: Set[str],
    source_subtree: Set[str],
    vault_subtree: Set[str],
    vault_audio: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    fid = row["file_id"]
    base = {
        "file_id": fid,
        "name": row["name"],
        "inventory_source": True,
        "quarantined": row["quarantined"],
        "content_stale": row["content_stale"],
    }
    if fid in recursive_ids:
        return {**base, "classification": "matched_recursive_only", "evidence": {"source": "recursive_walk"}}
    info, error = _inspect(drive, fid)
    if info is None:
        reason = (error or {}).get("reason") or "inspect_error"
        status = (error or {}).get("http_status")
        if status in (403, 404):
            return {
                **base,
                "classification": "inaccessible",
                "evidence": {
                    "reason": "not_found" if status == 404 else "forbidden",
                    "http_status": status,
                    "note": "Drive returned this status for the exact ID; absence is not inferred.",
                },
            }
        return {
            **base,
            "classification": "unknown",
            "evidence": {
                "reason": reason,
                "http_status": status,
                "error_type": (error or {}).get("error_type"),
                "note": "Metadata could not be read; this ID needs review and is not marked absent.",
            },
        }

    parents = [str(p) for p in (info.get("parents") or [])]
    evidence: Dict[str, Any] = {
        "parents": parents,
        "mimeType": str(info.get("mimeType") or ""),
        "trashed": bool(info.get("trashed")),
    }
    if info.get("trashed"):
        return {**base, "classification": "trashed", "evidence": evidence}
    if fid in vault_audio or any(p in vault_subtree for p in parents):
        return {**base, "classification": "elsewhere_under_vault", "evidence": evidence}
    if not _is_audio(info.get("name") or row["name"], info.get("mimeType") or ""):
        return {**base, "classification": "non_audio_or_filtered", "evidence": evidence}
    if any(p in source_subtree for p in parents):
        return {
            **base,
            "classification": "unknown",
            "evidence": {
                **evidence,
                "reason": "parent_under_source_but_not_listed",
                "note": "The parent is under the source tree but no walk page returned this file.",
            },
        }
    return {
        **base,
        "classification": "unknown",
        "evidence": {**evidence, "reason": "parents_outside_known_roots"},
    }


def classify_source_membership(
    db: Any,
    config: Any,
    drive: Any,
    *,
    sample_limit: int = 50,
    max_depth: int = 12,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Classify stored source inventory IDs against live Drive listings. Read-only.

    ``sample_limit`` caps the per-list sample rows only; every count covers the full set.
    """
    if not isinstance(sample_limit, int) or sample_limit < 1:
        raise ValueError("sample_limit must be a positive integer")
    if not isinstance(max_depth, int) or max_depth < 1:
        raise ValueError("max_depth must be a positive integer")

    source_root = str(getattr(config, "source_folder_id", "") or "").strip()
    vault_root = str(getattr(config, "vault_folder_id", "") or "").strip()
    if not source_root or not vault_root:
        raise ValueError("source_folder_id and vault_folder_id are required")
    if source_root == vault_root:
        raise ValueError("Source and Vault folders must be different Drive folders")

    inventory = _inventory_source_tracks(db, source_root)

    direct_error: Optional[Dict[str, Any]] = None
    try:
        direct_items, _direct_folders, direct_pages, direct_pages_exposed = _list_folder(drive, source_root)
    except Exception as exc:  # an incomplete direct listing is reported, never read as empty Drive
        direct_items, direct_pages, direct_pages_exposed = [], 0, True
        direct_error = {
            "root": "source",
            "folder_id": source_root,
            "error": _safe_error(exc),
            "http_status": _http_status(exc),
        }
    direct_audio = {item["id"]: item for item in direct_items if _is_audio(item["name"], item["mimeType"])}

    source_walk = _walk(drive, source_root, max_depth=max_depth, label="source")
    vault_walk = _walk(drive, vault_root, max_depth=max_depth, label="vault")

    recursive_ids = set(source_walk["audio"])
    source_subtree = set(source_walk["folders"]) | {source_root}
    vault_subtree = set(vault_walk["folders"]) | {vault_root}

    inventory_ids = set(inventory)
    direct_ids = set(direct_audio)
    direct_raw_rows = len(direct_items)
    direct_duplicate_rows = max(0, direct_raw_rows - len(direct_ids))
    matched_direct = inventory_ids & direct_ids
    matched_recursive_only = (inventory_ids & recursive_ids) - direct_ids
    unmatched = sorted(inventory_ids - direct_ids)
    vault_ids = set(vault_walk["audio"])
    union_listing_ids = direct_ids | recursive_ids | vault_ids

    listing_errors = ([direct_error] if direct_error else []) + list(source_walk["errors"]) + list(vault_walk["errors"])
    if not direct_pages_exposed:
        listing_errors.append(
            {
                "root": "source",
                "folder_id": source_root,
                "error": "pagination_not_exposed_by_service",
                "http_status": None,
            }
        )

    items: List[Dict[str, Any]] = []
    for fid in unmatched:
        if len(items) >= sample_limit:
            break
        items.append(
            _classify_unmatched(
                drive,
                inventory[fid],
                recursive_ids=recursive_ids,
                source_subtree=source_subtree,
                vault_subtree=vault_subtree,
                vault_audio=vault_walk["audio"],
            )
        )

    listed_not_in_inventory = sorted(set(direct_audio) - set(inventory))
    listed_rows: List[Dict[str, Any]] = []
    for fid in listed_not_in_inventory[:sample_limit]:
        entry = direct_audio[fid]
        listed_rows.append(
            {
                "file_id": fid,
                "name": str(entry.get("name") or ""),
                "classification": "not_in_inventory",
                "inventory_source": False,
                "evidence": {
                    "parents": entry.get("parents") or [],
                    "mimeType": entry.get("mimeType") or "",
                    "reason": "listed_by_drive_but_not_present_in_stored_inventory",
                },
            }
        )

    classified_counts = {
        reason: sum(1 for row in items if row["classification"] == reason)
        for reason in (
            "matched_recursive_only",
            "elsewhere_under_vault",
            "trashed",
            "inaccessible",
            "non_audio_or_filtered",
            "unknown",
        )
    }
    # Classification of the capped sample is not a total; the full unmatched set stays explicit.
    counts = {
        "inventory_source_tracks": len(inventory_ids),
        "direct_listing_audio_items": len(direct_audio),
        "recursive_listing_audio_items": len(recursive_ids),
        "matched_direct": len(matched_direct),
        "matched_recursive_only": len(matched_recursive_only),
        "inventory_not_listed_total": len(unmatched),
        "listed_not_in_inventory_total": len(listed_not_in_inventory),
        "sample_limit": sample_limit,
        "sampled_unmatched": len(items),
        "sampled_listed_not_in_inventory": len(listed_rows),
        "sampled_classifications": classified_counts,
        "sampled_unknown": classified_counts.get("unknown", 0),
        "reconciled": len(matched_direct) + len(unmatched) == len(inventory_ids),
        # v2.1.7: raw listing rows vs unique IDs, so a raw/unique gap is never read as extra tracks.
        "direct_listing_rows_raw": direct_raw_rows,
        "direct_listing_duplicate_rows": direct_duplicate_rows,
        "recursive_listing_rows_raw": int(source_walk["raw_item_rows"]),
        "recursive_listing_duplicate_rows": int(source_walk["duplicate_item_rows"]),
        "vault_recursive_listing_audio_items": len(vault_ids),
        "vault_recursive_listing_rows_raw": int(vault_walk["raw_item_rows"]),
        "union_listing_audio_items": len(union_listing_ids),
        "unique_ids_accounted_for": len(inventory_ids | union_listing_ids),
        "listing_scope_counts": {
            "source_direct": len(direct_ids),
            "source_recursive": len(recursive_ids),
            "source_recursive_only": len(recursive_ids - direct_ids),
            "vault_recursive": len(vault_ids),
            "union_unique": len(union_listing_ids),
        },
    }

    return {
        "report_version": REPORT_VERSION,
        "mode": MODE,
        "created_utc": _utc_iso(now_utc),
        "move_authorized": False,
        "executable": False,
        "write_performed": False,
        "roots": {
            "source_folder_id": source_root,
            "vault_folder_id": vault_root,
            "direct_listing": "files.list direct children (audio only)",
            "recursive_source_walk": {
                "max_depth": max_depth,
                "folders_visited": len(source_walk["folders"]),
                "pages_fetched": source_walk["pages"],
                "pagination_exposed": source_walk["pagination_exposed"],
                "depth_limited_folders": source_walk["depth_limited_folders"],
            },
            "recursive_vault_walk": {
                "max_depth": max_depth,
                "folders_visited": len(vault_walk["folders"]),
                "pages_fetched": vault_walk["pages"],
                "pagination_exposed": vault_walk["pagination_exposed"],
                "depth_limited_folders": vault_walk["depth_limited_folders"],
            },
            "direct_pages_fetched": direct_pages,
            "direct_pagination_exposed": direct_pages_exposed,
        },
        "counts": counts,
        "items": items,
        "listed_not_in_inventory": listed_rows,
        "listing_errors": listing_errors,
        "notes": list(NOTES),
        "limitations": list(LIMITATIONS),
        "enumeration_semantics": {
            "direct_listing": "audio files whose parent is the configured source folder",
            "recursive_listing": "audio files anywhere under the source folder (cycle-safe, paginated)",
            "validation_and_planner": (
                "validation evaluates the stored library; move-plan evaluates only audio children the "
                "live direct listing returns, so an ID absent from that listing cannot appear in a plan"
            ),
            "raw_vs_unique": (
                "Every *_rows_raw count is listing rows as returned; the matching audio-item count is "
                "unique Drive IDs. They differ only when the same ID was returned more than once "
                "(the difference is reported as *_duplicate_rows), so a raw/unique gap is never "
                "counted as an extra track or as a missing one."
            ),
            "scopes": (
                "source_direct, source_recursive and vault_recursive are separate scopes. "
                "union_unique is their deduplicated ID union; no scope overwrites another."
            ),
        },
        "count_semantics": {
            "inventory_source_tracks": "unique stored source IDs, not listing rows",
            "direct_listing_audio_items": "unique audio IDs that are direct children of the source folder",
            "recursive_listing_audio_items": "unique audio IDs anywhere under the source tree",
            "matched_recursive_only": (
                "stored IDs found under the source tree but not in the direct listing; these are "
                "nested, not missing"
            ),
            "inventory_not_listed_total": (
                "stored source IDs the direct listing did not return; classified in the capped sample, "
                "never removed from inventory"
            ),
            "listed_not_in_inventory_total": (
                "live direct-listing IDs with no stored record; reported, not auto-imported"
            ),
        },
    }
