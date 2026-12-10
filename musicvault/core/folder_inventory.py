"""Verified Drive folder inventory (v2.2.6, Workstream K).

Production finding (v2.2.5): the parent planner treated an absent destination folder ID as a missing
folder. A failed or incomplete read therefore looked identical to a folder that does not exist, and
the plan suggested folder creation from evidence it never had.

This module separates five folder facts and never merges them:

    EXISTS            the path resolved to exactly one folder ID inside the root
    VERIFIED_MISSING  a complete read of the parent showed no folder with that name
    AMBIGUOUS         two or more folders with the same name exist under the same parent
    UNKNOWN           the path was not read, or the read was incomplete
    ERROR             the read raised

Rules:

1. An absent ID is UNKNOWN, never VERIFIED_MISSING. Only a complete listing can prove absence.
2. A partial or failed listing blocks creation. It never authorises a duplicate folder.
3. One listing per folder ID per run. The cache is keyed by root, parent and normalised name.
4. Folder creation is planned once per root and path, and only for VERIFIED_MISSING.

The module is pure: the caller supplies a read-only lister. No write happens here.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

FOLDER_INVENTORY_VERSION = "v2.2.6_folder_inventory"

STATE_EXISTS = "exists"
STATE_MISSING = "verified_missing"
STATE_AMBIGUOUS = "ambiguous"
STATE_UNKNOWN = "unknown"
STATE_ERROR = "error"

ACTION_CREATE = "create"
ACTION_NONE = "none"
ACTION_BLOCKED = "blocked"


def normalise_name(value: Any) -> str:
    """Case- and whitespace-insensitive folder name key. Never used as an identity."""
    text = " ".join(str(value or "").replace("\u00a0", " ").split())
    return text.casefold()


def split_path(path: Any) -> List[str]:
    """Split a Drive-style path into non-empty segments."""
    raw = str(path or "").replace("\\", "/")
    return [segment.strip() for segment in raw.split("/") if segment.strip()]


@dataclass
class FolderListing:
    """One read of one folder's direct children."""

    parent_id: str
    children: Dict[str, List[str]] = field(default_factory=dict)
    complete: bool = True
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "parent_id": self.parent_id,
            "folder_count": len(self.children),
            "complete": self.complete,
            "error": self.error,
        }


class FolderInventory:
    """Verified folder ancestry cache. One listing per folder ID, never per track."""

    def __init__(self, lister: Optional[Callable[[str], Mapping[str, Any]]] = None) -> None:
        self._lister = lister
        self._listings: Dict[str, FolderListing] = {}
        self._paths: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.requests = 0
        self.cache_hits = 0
        self.errors: List[str] = []

    # ------------------------------------------------------------------ seed and read
    def seed(
        self, parent_id: str, children: Mapping[str, Sequence[str]], *, complete: bool = True
    ) -> None:
        """Provide an already-read child listing (a stored snapshot or a test fixture)."""
        key = str(parent_id or "")
        listing = FolderListing(parent_id=key, complete=bool(complete))
        for name, ids in dict(children or {}).items():
            values = [str(item) for item in ids or [] if str(item).strip()]
            listing.children[str(name)] = values
        self._listings[key] = listing

    def _listing(self, parent_id: str) -> FolderListing:
        key = str(parent_id or "")
        if key in self._listings:
            self.cache_hits += 1
            return self._listings[key]
        if self._lister is None:
            # No lister means no read. That is unknown, never empty.
            listing = FolderListing(parent_id=key, complete=False, error="no live folder lister")
            self._listings[key] = listing
            return listing
        self.requests += 1
        try:
            raw = self._lister(key)
        except Exception as exc:  # noqa: BLE001 - reported as an error state
            listing = FolderListing(
                parent_id=key, complete=False, error=f"{type(exc).__name__}: {exc}"[:300]
            )
            self.errors.append(f"{key}: {listing.error}")
            self._listings[key] = listing
            return listing
        if raw is None:
            listing = FolderListing(parent_id=key, complete=False, error="the folder read returned no value")
            self.errors.append(f"{key}: {listing.error}")
            self._listings[key] = listing
            return listing
        listing = FolderListing(parent_id=key, complete=True)
        for name, ids in dict(raw).items():
            if isinstance(ids, str):
                values = [ids]
            else:
                values = [str(item) for item in ids or [] if str(item).strip()]
            listing.children[str(name)] = values
        self._listings[key] = listing
        return listing

    # ------------------------------------------------------------------ resolve
    def resolve(
        self,
        root_id: str,
        path: Any,
        *,
        key_fn: Optional[Callable[[str], str]] = None,
        cache_tag: str = "exact",
    ) -> Dict[str, Any]:
        """Resolve a path below a root into one exact folder ID, with an explicit state.

        ``key_fn`` defaults to case/whitespace-insensitive :func:`normalise_name`. Passing
        :func:`musicvault.core.organizer._vault_parent_folder_key` enables alias-aware Vault parent
        resolution (e.g. ``Pop`` -> ``Pop & Alternative``, ``Hip-Hop`` -> ``Hip-Hop & Rap``) while
        still treating two matching folders as ``AMBIGUOUS`` and incomplete listings as ``UNKNOWN``/``ERROR``.
        """
        matcher = key_fn or normalise_name
        root = str(root_id or "").strip()
        segments = split_path(path)
        canonical = "/".join(segments)
        key = (root, f"{cache_tag}:{normalise_name(canonical)}")
        if key in self._paths and root:
            self.cache_hits += 1
            return dict(self._paths[key])
        result: Dict[str, Any] = {
            "root_id": root,
            "path": canonical,
            "state": STATE_UNKNOWN,
            "folder_id": "",
            "parent_id": "",
            "resolved_segments": [],
            "missing_segment": "",
            "detail": "",
            "requires_creation": False,
            "ambiguous_ids": [],
        }
        if not root:
            result["detail"] = "no configured root folder ID"
            self._paths[key] = dict(result)
            return result
        result["parent_id"] = root
        if not segments:
            result.update(
                {"state": STATE_EXISTS, "folder_id": root, "detail": "the root folder itself"}
            )
            self._paths[key] = dict(result)
            return result

        cursor = root
        resolved: List[str] = []
        for index, segment in enumerate(segments):
            listing = self._listing(cursor)
            if not listing.complete:
                result.update(
                    {
                        "state": STATE_ERROR if listing.error else STATE_UNKNOWN,
                        "detail": (
                            f"the read of {cursor} was incomplete: {listing.error}"
                            if listing.error
                            else f"the read of {cursor} was not complete"
                        ),
                        "resolved_segments": resolved,
                        "missing_segment": segment,
                    }
                )
                self._paths[key] = dict(result)
                return result
            # Only apply parent-genre alias matching on the top-level Vault segment; nested segments
            # use exact normalised matching so subgenres are never collapsed onto parent aliases.
            seg_matcher = matcher if index == 0 else normalise_name
            wanted_key = seg_matcher(segment)
            matches = [
                folder_id
                for name, ids in listing.children.items()
                if seg_matcher(name) == wanted_key
                for folder_id in ids
                if folder_id
            ]
            if not matches:
                result.update(
                    {
                        "state": STATE_MISSING,
                        "parent_id": cursor,
                        "resolved_segments": resolved,
                        "missing_segment": segment,
                        "detail": f"a complete read of {cursor} has no folder named {segment!r}",
                        "requires_creation": True,
                    }
                )
                self._paths[key] = dict(result)
                return result
            if len(matches) > 1:
                result.update(
                    {
                        "state": STATE_AMBIGUOUS,
                        "parent_id": cursor,
                        "resolved_segments": resolved,
                        "missing_segment": segment,
                        "detail": f"{len(matches)} folders match {segment!r} under {cursor}",
                        "ambiguous_ids": sorted(matches),
                    }
                )
                self._paths[key] = dict(result)
                return result
            cursor = matches[0]
            resolved.append(segment)

        result.update(
            {
                "state": STATE_EXISTS,
                "folder_id": cursor,
                "parent_id": cursor,
                "resolved_segments": resolved,
                "detail": "",
            }
        )
        self._paths[key] = dict(result)
        return result

    def resolve_vault_parent(self, vault_root_id: str, parent_genre: Any) -> Dict[str, Any]:
        """Resolve a Vault parent-genre folder using the canonical Vault alias contract (F-06)."""
        from .organizer import _vault_parent_folder_key

        return self.resolve(
            vault_root_id,
            parent_genre,
            key_fn=_vault_parent_folder_key,
            cache_tag="vault_parent_alias",
        )

    def resolve_in_roots(
        self, roots: Mapping[str, str], path: Any, *, preferred: str = ""
    ) -> Dict[str, Any]:
        """Resolve a path against the first root that yields EXISTS.

        The result names the root that matched, so a proposal can never write into the wrong tree.
        """
        order = [preferred] if preferred in roots else []
        order += [name for name in roots if name not in order]
        attempts: List[Dict[str, Any]] = []
        for name in order:
            resolved = self.resolve(roots[name], path)
            attempts.append({"root": name, **resolved})
            if resolved["state"] == STATE_EXISTS:
                return {"root": name, **resolved, "attempts": attempts}
        if attempts:
            first = dict(attempts[0])
            first["attempts"] = attempts
            return first
        return {
            "root": "",
            "state": STATE_UNKNOWN,
            "folder_id": "",
            "path": "/".join(split_path(path)),
            "detail": "no roots are configured",
            "requires_creation": False,
            "ambiguous_ids": [],
            "attempts": [],
        }

    # ------------------------------------------------------------------ reporting
    def snapshot(self) -> Dict[str, Any]:
        return {
            "version": FOLDER_INVENTORY_VERSION,
            "folders_read": len(self._listings),
            "requests": self.requests,
            "cache_hits": self.cache_hits,
            "errors": list(self.errors),
        }

    def fingerprint(self) -> str:
        payload = {
            "listings": {
                key: {"children": listing.children, "complete": listing.complete}
                for key, listing in sorted(self._listings.items())
            }
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def plan_folder_creation(
    inventory: FolderInventory,
    requests: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Plan at most one idempotent creation per root and path.

    Each request carries ``root_id`` and ``path``. Only a VERIFIED_MISSING path yields a ``create``
    action. AMBIGUOUS, UNKNOWN and ERROR are blocked for operator review, never created.
    """
    actions: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
    counts = {
        ACTION_CREATE: 0,
        ACTION_NONE: 0,
        ACTION_BLOCKED: 0,
        "duplicate_suppressed": 0,
    }
    for request in requests or []:
        root_id = str(request.get("root_id") or "")
        path = "/".join(split_path(request.get("path")))
        key = (root_id, normalise_name(path))
        if key in seen:
            counts["duplicate_suppressed"] += 1
            continue
        resolved = inventory.resolve(root_id, path)
        state = resolved["state"]
        if state == STATE_MISSING:
            action = ACTION_CREATE
        elif state == STATE_EXISTS:
            action = ACTION_NONE
        else:
            action = ACTION_BLOCKED
        entry = {
            "action": action,
            "root_id": root_id,
            "path": path,
            "folder_name": split_path(path)[-1] if split_path(path) else "",
            "parent_id": resolved.get("parent_id") or "",
            "folder_id": resolved.get("folder_id") or "",
            "state": state,
            "detail": resolved.get("detail") or "",
        }
        seen[key] = entry
        actions.append(entry)
        counts[action] += 1
    payload = {"actions": actions, "counts": counts}
    return {
        "version": FOLDER_INVENTORY_VERSION,
        **payload,
        "plan_sha256": hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "safety": {
            "no_folder_creates_without_approval": True,
            "no_create_on_incomplete_read": True,
            "no_create_on_duplicate_name": True,
            "one_action_per_root_and_path": True,
        },
    }
