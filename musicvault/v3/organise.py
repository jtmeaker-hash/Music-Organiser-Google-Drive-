"""Canonical organisation planner, preflight and guarded executor for MusicVault V3.

The planner is pure/read-only and deterministic.  The executor recomputes the exact same plan
inside the execution path, verifies the caller's plan digest, checks fresh transport
preconditions per exact file ID, creates only missing canonical folders beneath the Vault root,
moves files in bounded idempotent batches, verifies readback, and records an operation journal
plus a rollback manifest.  No physical move runs unless ``confirm=True`` and a transport is
explicitly supplied.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from .schema import V3Database
from .taxonomy import classify, organisation_path
from .util import canonical_json, norm, stable_fingerprint, utc_iso

ORGANISER_VERSION = "v3_organisation_1"
MAX_BATCH = 100
MAX_CANARY_MOVES = 3
MAX_PILOT_MOVES = 5
FULL_RUN_CONFIRM_PHRASE = "EXECUTE FULL ORGANISATION RUN"
FULL_RUN_APPROVAL_REQUIRED_MESSAGE = (
    "Legacy full-run execute-organisation is labelled legacy and fails closed unless an explicit "
    f"--allow-full-run --full-run-confirm {FULL_RUN_CONFIRM_PHRASE!r} approval is supplied; use the bounded production batch workflow instead."
)


class OrganisationError(RuntimeError):
    pass


class OrganisationHold(OrganisationError):
    """Safety gate / precondition failure; never a success."""


class DriveTransport(Protocol):
    """Minimal exact-ID transport contract shared by simulated and live adapters."""

    def list_children(self, parent_id: str) -> List[Dict[str, Any]]: ...
    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]: ...
    def create_folder(self, parent_id: str, name: str) -> Dict[str, Any]: ...
    def move_file(self, file_id: str, new_parent_id: str) -> Dict[str, Any]: ...


@dataclass
class SimulatedDriveTransport:
    """In-memory exact-ID Drive transport used by tests, previews and staging fixtures."""

    vault_root_id: str = "vault-root"
    source_root_id: str = "source-root"
    folders: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    files: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    next_id: int = 1
    calls: List[Dict[str, Any]] = field(default_factory=list)
    fail_on: Optional[str] = None

    def __post_init__(self) -> None:
        for fid, name in ((self.vault_root_id, "Music Vault"), (self.source_root_id, "Unsorted")):
            self.folders.setdefault(fid, {"id": fid, "name": name, "mime_type": "application/vnd.google-apps.folder", "parent_id": "", "is_root": True})

    def add_folder(self, folder_id: str, name: str, parent_id: str) -> None:
        self.folders[folder_id] = {"id": folder_id, "name": name, "mime_type": "application/vnd.google-apps.folder", "parent_id": parent_id}

    def add_file(self, file_id: str, name: str, parent_id: str) -> None:
        self.files[file_id] = {"id": file_id, "name": name, "mime_type": "audio/mpeg", "parent_id": parent_id}

    def list_children(self, parent_id: str) -> List[Dict[str, Any]]:
        self.calls.append({"op": "list_children", "parent_id": parent_id})
        if self.fail_on == "list_children":
            raise OrganisationHold("transport_list_failed")
        items = [dict(f) for f in self.folders.values() if f.get("parent_id") == parent_id and not f.get("is_root")]
        items += [dict(f) for f in self.files.values() if f.get("parent_id") == parent_id]
        return sorted(items, key=lambda x: (str(x.get("name")), str(x.get("id"))))

    def get_file(self, file_id: str) -> Optional[Dict[str, Any]]:
        self.calls.append({"op": "get_file", "file_id": file_id})
        if self.fail_on == "get_file":
            raise OrganisationHold("transport_get_failed")
        row = self.folders.get(file_id) or self.files.get(file_id)
        return dict(row) if row else None

    def create_folder(self, parent_id: str, name: str) -> Dict[str, Any]:
        self.calls.append({"op": "create_folder", "parent_id": parent_id, "name": name})
        if self.fail_on == "create_folder":
            raise OrganisationHold("transport_create_folder_failed")
        if parent_id not in self.folders:
            raise OrganisationHold(f"unknown_parent_folder:{parent_id}")
        fid = f"created-folder-{self.next_id}"
        self.next_id += 1
        self.folders[fid] = {"id": fid, "name": name, "mime_type": "application/vnd.google-apps.folder", "parent_id": parent_id}
        return dict(self.folders[fid])

    def move_file(self, file_id: str, new_parent_id: str) -> Dict[str, Any]:
        self.calls.append({"op": "move_file", "file_id": file_id, "new_parent_id": new_parent_id})
        if self.fail_on == "move_file":
            raise OrganisationHold("transport_move_failed")
        if file_id not in self.files:
            raise OrganisationHold(f"unknown_file:{file_id}")
        if new_parent_id not in self.folders:
            raise OrganisationHold(f"unknown_target_folder:{new_parent_id}")
        old_parent = self.files[file_id]["parent_id"]
        self.files[file_id]["parent_id"] = new_parent_id
        return {"id": file_id, "parent_id": new_parent_id, "previous_parent_id": old_parent}

    def ancestry(self, folder_id: str) -> List[str]:
        out: List[str] = []
        seen = set()
        cur = folder_id
        while cur and cur not in seen:
            seen.add(cur)
            out.append(cur)
            row = self.folders.get(cur, {})
            cur = str(row.get("parent_id") or "")
        return out


def _path_segments(observed_path: str) -> List[str]:
    raw = str(observed_path or "").replace("\\", "/")
    return [norm(p.replace("_", " ").replace("-", " ")) for p in raw.split("/") if str(p).strip()]


def observed_matches_desired(observed_path: str, desired_path: str) -> bool:
    """Compare only folder segments; observed path may include the filename as last segment."""
    if not desired_path:
        return False
    obs = _path_segments(observed_path)
    des = _path_segments(desired_path)
    if not des or len(obs) < len(des):
        return False
    # Filename is normally the last observed segment; allow exact folder suffixes anywhere near end.
    if obs[-len(des):] == des:
        return True
    if len(obs) >= len(des) + 1 and obs[-(len(des) + 1):-1] == des:
        return True
    return False


def plan_organisation(
    db: V3Database,
    *,
    vault_root_id: str,
    source_root_id: str = "",
    include_verified: bool = False,
) -> Dict[str, Any]:
    """Return the canonical deterministic organisation plan (read-only)."""
    with db.reader() as conn:
        files = {str(r["file_id"]): dict(r) for r in conn.execute("SELECT * FROM files ORDER BY file_id").fetchall()}
        decisions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in conn.execute("SELECT * FROM field_decisions").fetchall():
            decisions[(str(r["file_id"]), str(r["field_name"]))] = dict(r)
        locks: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in conn.execute("SELECT * FROM manual_locks").fetchall():
            locks[(str(r["file_id"]), str(r["field_name"]))] = dict(r)
        locations: Dict[str, List[Dict[str, Any]]] = {}
        for r in conn.execute("SELECT * FROM file_locations").fetchall():
            locations.setdefault(str(r["file_id"]), []).append(dict(r))
        org_existing = {str(r["file_id"]): dict(r) for r in conn.execute("SELECT * FROM organisation_state").fetchall()}

    items: List[Dict[str, Any]] = []
    folder_plan: Dict[str, Dict[str, Any]] = {}
    blocked_reasons: Dict[str, int] = {}
    for fid in sorted(files):
        fr = files[fid]
        blockers: List[str] = []

        # Parent / subgenre effective decisions (manual lock always dominates and is visible).
        def effective(field: str) -> Tuple[str, str, str]:
            if (fid, field) in locks:
                return str(locks[(fid, field)].get("value") or ""), "manual", "manual_lock"
            dec = decisions.get((fid, field))
            if not dec:
                return "", "missing", "no_decision"
            return str(dec.get("value") or ""), str(dec.get("state") or "missing"), str(dec.get("reason") or "")

        parent_val, parent_state, parent_reason = effective("genre")
        sub_val, sub_state, sub_reason = effective("subgenre")
        advisories: List[str] = []

        # Parent-first routing: parent genre is required; subgenre is optional.
        # An unaccepted/conflicting subgenre is advisory only and never blocks a safe parent route.
        parent_ok = parent_state in ("accepted", "verified", "manual")
        if not parent_ok:
            blockers.append(f"parent_not_accepted:{parent_state}:{parent_reason}"[:180])
        if sub_val and sub_state not in ("accepted", "verified", "manual"):
            advisories.append(f"subgenre_not_accepted:{sub_state}:{sub_reason}"[:180])
            sub_val = ""
        elif not sub_val and sub_state in ("candidate", "conflict", "held"):
            advisories.append(f"subgenre_optional_unresolved:{sub_state}:{sub_reason}"[:180])

        cls = classify(parent_val if parent_ok else "", sub_val)
        if cls.get("requires_review") and parent_ok and sub_val:
            # Keep the parent route ready and drop only the optional subgenre.
            advisories.append("subgenre_classification_review_ignored_for_parent_route")
            sub_val = ""
            cls = classify(parent_val, "")
        if cls.get("requires_review") and not (parent_ok and not sub_val):
            if not parent_ok:
                cls = classify("", "")
            else:
                blockers.extend(f"classification_review:{r}" for r in cls.get("reasons") or ["requires_review"])
        desired_parent = cls.get("parent") or ""
        desired_sub = cls.get("subgenre") or ""
        desired_path = cls.get("folder_path") or ""
        if parent_ok and not desired_path:
            if not any(b.startswith("classification_review") for b in blockers):
                blockers.append("classification_unresolved")

        membership = str(fr.get("membership_status") or "unknown")
        if int(fr.get("quarantined") or 0):
            blockers.append("quarantined")
        if membership != "active":
            blockers.append(f"membership_not_active:{membership}")

        locs = locations.get(fid, [])
        vault_locs = [l for l in locs if str(l.get("role") or "").lower() in ("vault", "destination")]
        source_locs = [l for l in locs if str(l.get("role") or "").lower() == "source"]
        if len({(str(l.get("root_id")), str(l.get("parent_id"))) for l in vault_locs}) > 1:
            blockers.append("ambiguous_vault_membership_overlap")
        if vault_locs and source_locs and not str(fr.get("observed_parent_id") or ""):
            # Same exact ID linked under both roots without authoritative primary location.
            blockers.append("ambiguous_source_vault_overlap")
        primary = vault_locs[0] if vault_locs else (source_locs[0] if source_locs else None)
        root_role = "vault" if vault_locs else ("source" if source_locs else ("source" if int(fr.get("is_live_source") or 0) else "unknown"))
        observed_parent = str((primary or {}).get("parent_id") or fr.get("observed_parent_id") or "")
        observed_path = str(fr.get("observed_path") or "")
        if primary and primary.get("path_json"):
            try:
                segs = json.loads(str(primary.get("path_json") or "[]"))
                if isinstance(segs, list) and segs:
                    observed_path = "/".join(str(x) for x in segs)
            except Exception:
                pass
        if not observed_parent and root_role != "unknown":
            blockers.append("missing_observed_parent_id")
        if root_role == "unknown" and membership == "active":
            blockers.append("unverified_membership_root")
        if membership == "active" and membership == "active" and vault_locs:
            if voucher_parent := str((vault_locs[0] or {}).get("root_id") or ""):
                if vault_root_id and voucher_parent != vault_root_id:
                    blockers.append(f"location_root_mismatch:{voucher_parent}")
        if source_locs and source_root_id:
            rid = str(source_locs[0].get("root_id") or "")
            if rid and rid != source_root_id:
                blockers.append(f"source_root_mismatch:{rid}")

        already_there = bool(
            root_role == "vault" and desired_path and observed_matches_desired(observed_path, desired_path)
            and not any(b for b in blockers if b not in ("missing_observed_parent_id",))
        )
        # A matching path still requires a known observed parent for exact-ID schema preconditions.
        if already_there and observed_parent:
            status = "verified"
        elif not blockers and desired_path and observed_parent:
            status = "planned"
        else:
            status = "held"
            if not blockers:
                blockers.append("planner_precondition_missing")

        digest = stable_fingerprint(
            ORGANISER_VERSION, fid, desired_parent, desired_sub, desired_path,
            root_role, observed_parent, observed_path, status, sorted(set(blockers)), sorted(set(advisories)),
        )
        item = {
            "file_id": fid,
            "file_name": str(fr.get("file_name") or ""),
            "artist": str(fr.get("embedded_artist") or ""),
            "title": str(fr.get("embedded_title") or ""),
            "desired_parent": desired_parent,
            "desired_subgenre": desired_sub,
            "desired_path": desired_path,
            "classification": cls,
            "root_role": root_role,
            "observed_parent_id": observed_parent,
            "observed_path": observed_path,
            "already_at_target": already_there,
            "status": status,
            "blockers": sorted(set(blockers)),
            "advisories": sorted(set(advisories)),
            "route_ready": status in ("planned", "verified"),
            "plan_digest": digest,
        }
        items.append(item)
        for b in set(blockers):
            key = b.split(":", 1)[0]
            blocked_reasons[key] = blocked_reasons.get(key, 0) + 1
        if status == "planned" and desired_path:
            segs = desired_path.split("/")
            parent_seg = segs[0]
            folder_key = stable_fingerprint("vault_folder", vault_root_id, parent_seg)[:24]
            folder_plan.setdefault(folder_key, {
                "folder_key": folder_key, "parent_id": vault_root_id, "folder_name": parent_seg,
                "segments": [parent_seg], "path": parent_seg, "status": "planned",
            })
            if len(segs) > 1:
                child_key = stable_fingerprint("vault_folder", parent_seg, segs[1])[:24]
                folder_plan.setdefault(child_key, {
                    "folder_key": child_key, "parent_id": "", "parent_path": parent_seg,
                    "folder_name": segs[1], "segments": segs[:2], "path": "/".join(segs[:2]), "status": "planned",
                })

    counts = {
        "total": len(items),
        "planned": sum(1 for i in items if i["status"] == "planned"),
        "verified": sum(1 for i in items if i["status"] == "verified"),
        "held": sum(1 for i in items if i["status"] == "held"),
        "unplaced": sum(1 for i in items if i["status"] == "held" and not i["desired_path"]),
        "source_planned": sum(1 for i in items if i["status"] == "planned" and i["root_role"] == "source"),
        "vault_correction_planned": sum(1 for i in items if i["status"] == "planned" and i["root_role"] == "vault"),
        "route_ready": sum(1 for i in items if i["status"] in ("planned", "verified")),
        "advisory_subgenre_ignored": sum(1 for i in items if any(str(a).startswith("subgenre_not_accepted") for a in i.get("advisories") or [])),
    }
    folders = sorted(folder_plan.values(), key=lambda x: (len(x["segments"]), x["path"]))
    digest_items = sorted(items, key=lambda i: i["file_id"])
    plan_core = {
        "organiser_version": ORGANISER_VERSION,
        "vault_root_id": vault_root_id,
        "source_root_id": source_root_id,
        "counts": counts,
        "blocked_reasons": dict(sorted(blocked_reasons.items())),
        "folders": folders,
        "items": digest_items,
    }
    plan_core["plan_digest"] = stable_fingerprint("organisation_plan", canonical_json(plan_core))
    verified_items = [i for i in digest_items if i["status"] == "verified"]
    if include_verified:
        plan_core["items"] = digest_items
    else:
        plan_core["items"] = [i for i in digest_items if i["status"] != "verified"]
        plan_core["verified_items"] = verified_items
    return plan_core


def persist_plan(db: V3Database, plan: Mapping[str, Any]) -> Dict[str, Any]:
    """Persist planning state only (never moves). Existing moved/verified placement is retained."""
    now = utc_iso()
    with db.writer() as conn:
        all_plan_items = list(plan.get("items") or []) + list(plan.get("verified_items") or [])
        for item in all_plan_items:
            fid = str(item["file_id"])
            existing = conn.execute("SELECT * FROM organisation_state WHERE file_id=?", (fid,)).fetchone()
            # Do not reset a real executed/verified placement back to planned on re-plan if the
            # observed path still matches.
            if existing and existing["physical_status"] in ("moved", "verified") and item["status"] == "verified":
                status = "verified"
            elif item["status"] == "verified":
                status = "verified"
            elif item["status"] == "planned":
                status = "planned"
            else:
                status = "held" if item.get("desired_path") else "unplaced"
            conn.execute(
                """INSERT INTO organisation_state(file_id, desired_parent, desired_subgenre, desired_path,
                   observed_parent_id, observed_path, physical_status, classification_provenance_json,
                   plan_digest, revision, updated_utc)
                   VALUES (?,?,?,?,?,?,?,?,?,1,?)
                   ON CONFLICT(file_id) DO UPDATE SET
                     desired_parent=excluded.desired_parent, desired_subgenre=excluded.desired_subgenre,
                     desired_path=excluded.desired_path, observed_parent_id=excluded.observed_parent_id,
                     observed_path=excluded.observed_path, physical_status=excluded.physical_status,
                     classification_provenance_json=excluded.classification_provenance_json,
                     plan_digest=excluded.plan_digest, updated_utc=excluded.updated_utc""",
                (
                    fid, item.get("desired_parent") or "", item.get("desired_subgenre") or "",
                    item.get("desired_path") or "", item.get("observed_parent_id") or "",
                    item.get("observed_path") or "", status,
                    canonical_json(item.get("classification") or {}), item.get("plan_digest") or "", now,
                ),
            )
        for folder in plan.get("folders") or []:
            conn.execute(
                """INSERT INTO folder_creations(folder_key, parent_id, folder_name, folder_id, status, plan_digest,
                   journal_json, created_utc, updated_utc)
                   VALUES (?,?,?,'','planned',?,'{}',?,?)
                   ON CONFLICT(folder_key) DO UPDATE SET
                     parent_id=excluded.parent_id, folder_name=excluded.folder_name,
                     updated_utc=excluded.updated_utc""",
                (folder["folder_key"], folder.get("parent_id") or "", folder["folder_name"], plan.get("plan_digest") or "", now, now),
            )
    return {"plan_digest": plan.get("plan_digest"), "items": len(plan.get("items") or []), "folders": len(plan.get("folders") or [])}


def _resolve_or_create_folder(
    conn: sqlite3.Connection,
    transport: DriveTransport,
    vault_root_id: str,
    segments: Sequence[str],
    *,
    job_id: str,
    journal: List[Dict[str, Any]],
    folder_records: List[Dict[str, Any]],
    allow_create: bool = True,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Find exact canonical folder path under vault (create only when uniquely missing)."""
    created: List[Dict[str, Any]] = []
    parent_id = vault_root_id
    for idx, segment in enumerate(segments):
        children = transport.list_children(parent_id)
        folders = [c for c in children if str(c.get("mime_type") or "").endswith("folder") or "folder" in str(c.get("mime_type") or "")]
        exact = [f for f in folders if str(f.get("name") or "") == segment]
        normalized_collisions = [f for f in folders if norm(f.get("name")) == norm(segment) and str(f.get("name") or "") != segment]
        if len(exact) > 1:
            raise OrganisationHold(f"duplicate_canonical_folder:{segment}")
        if not exact and normalized_collisions:
            raise OrganisationHold(f"folder_alias_collision:{segment}:{[c.get('name') for c in normalized_collisions]}")
        if exact:
            folder = exact[0]
            fid = str(folder["id"])
        else:
            if not allow_create:
                raise OrganisationHold(f"canary_folder_creation_not_authorized:{segment}")
            folder = transport.create_folder(parent_id, segment)
            fid = str(folder["id"])
            created.append({"folder_id": fid, "parent_id": parent_id, "name": segment})
            journal.append({
                "operation": "create_folder", "file_id": "", "before_parent_id": "", "after_parent_id": parent_id,
                "before_path": "", "after_path": "/".join(segments[: idx + 1]), "status": "created",
                "detail": {"folder_id": fid, "name": segment},
            })
            conn.execute(
                """INSERT INTO folder_creations(folder_key, parent_id, folder_name, folder_id, status, plan_digest,
                   journal_json, created_utc, updated_utc)
                   VALUES (?,?,?,?,'created','',?,?,?)
                   ON CONFLICT(folder_key) DO UPDATE SET folder_id=excluded.folder_id, status='created',
                     parent_id=excluded.parent_id, folder_name=excluded.folder_name, updated_utc=excluded.updated_utc""",
                (
                    stable_fingerprint("vault_folder", vault_root_id, *segments[: idx + 1])[:24],
                    parent_id, segment, fid, canonical_json({"job_id": job_id, "created": created[-1]}), utc_iso(), utc_iso(),
                ),
            )
        folder_records.append({"folder_id": fid, "parent_id": parent_id, "name": segment, "created": bool(not exact)})
        parent_id = fid
    return parent_id, created


def execute_organisation(
    db: V3Database,
    plan_digest: str,
    *,
    transport: DriveTransport,
    vault_root_id: str,
    source_root_id: str = "",
    confirm: bool = False,
    actor: str = "owner",
    batch_size: int = 50,
    job_id: Optional[str] = None,
    canary_file_ids: Optional[Sequence[str]] = None,
    allow_canary_folder_creation: bool = False,
    max_canary_moves: int = MAX_CANARY_MOVES,
    allow_full_run: bool = False,
) -> Dict[str, Any]:
    """Execute the exact canonical plan.  Requires explicit confirm=True.

    ``canary_file_ids`` optionally restricts execution to an exact-ID subset (max 3 by
    default, or up to 5 with max_canary_moves=5), refuses folder creation unless the
    explicit ``allow_canary_folder_creation`` opt-in is set, and stops immediately on
    the first failed item while keeping a rollback manifest for any item already moved.
    """
    if not confirm:
        raise OrganisationHold("execution_requires_explicit_confirmation")
    if not str(plan_digest or "").strip():
        raise OrganisationHold("missing_plan_digest")
    batch_size = max(1, min(int(batch_size or 50), MAX_BATCH))
    canary_cap = max(1, min(int(max_canary_moves or MAX_CANARY_MOVES), MAX_PILOT_MOVES))
    canary_ids: List[str] = []
    if canary_file_ids is not None:
        raw_ids = [str(x).strip() for x in canary_file_ids]
        if not raw_ids or any(not x for x in raw_ids):
            raise OrganisationHold("canary_file_ids_empty")
        if len(set(raw_ids)) != len(raw_ids):
            raise OrganisationHold("canary_file_ids_duplicate")
        if len(raw_ids) > canary_cap:
            raise OrganisationHold(f"canary_cap_exceeded:max_{canary_cap}")
        canary_ids = sorted(set(raw_ids))
    elif not allow_full_run:
        # Legacy full-run path: never run implicitly; require explicit full-run approval.
        raise OrganisationHold("full_run_requires_explicit_full_run_approval")

    fresh_plan = plan_organisation(db, vault_root_id=vault_root_id, source_root_id=source_root_id, include_verified=True)
    if fresh_plan.get("plan_digest") != plan_digest:
        raise OrganisationHold("plan_digest_mismatch_replan_required")
    if not isinstance(transport, SimulatedDriveTransport) and not hasattr(transport, "get_file"):
        raise OrganisationHold("invalid_transport_contract")
    if hasattr(transport, "ancestry"):
        anc = transport.ancestry(vault_root_id)
        if not anc or vault_root_id not in anc:
            raise OrganisationHold("vault_root_unreachable")

    all_runnable = [i for i in fresh_plan["items"] if i["status"] == "planned" and not i["blockers"]]
    if canary_ids:
        item_by_id = {str(i["file_id"]): i for i in fresh_plan["items"]}
        bad: List[str] = []
        for fid in canary_ids:
            item = item_by_id.get(fid)
            if not item:
                bad.append(f"{fid}:not_in_plan")
            elif item.get("status") != "planned":
                bad.append(f"{fid}:status_{item.get('status')}")
            elif item.get("blockers"):
                bad.append(f"{fid}:blockers_{len(item.get('blockers') or [])}")
            elif not item.get("desired_path") or not item.get("observed_parent_id"):
                bad.append(f"{fid}:missing_route_or_parent")
        if bad:
            raise OrganisationHold("canary_file_ids_not_runnable:" + ",".join(bad))
        canary_set = set(canary_ids)
        runnable = [i for i in all_runnable if str(i["file_id"]) in canary_set]
    else:
        runnable = all_runnable
    skipped_already = [i for i in fresh_plan["items"] if i["status"] == "verified"]

    now = utc_iso()
    job_id = job_id or f"org-{now.replace(':', '').replace('-', '')}-{stable_fingerprint(plan_digest)[:8]}"
    with db.writer() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO jobs(job_id, job_type, status, stage, total, created_utc, updated_utc, last_heartbeat_utc)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, "organisation_execute", "running", "preflight", int(len(runnable)), now, now, now),
        )
        conn.execute("UPDATE jobs SET status='running', stage='preflight', total=?, updated_utc=?, last_heartbeat_utc=? WHERE job_id=?", (int(len(runnable)), now, now, job_id))
    moved_items: List[Dict[str, Any]] = []
    journal_rows: List[Dict[str, Any]] = []
    folder_records: List[Dict[str, Any]] = []
    held_items: List[Dict[str, Any]] = []
    processed = 0
    failed = 0

    def record_journal(conn: sqlite3.Connection, entry: Mapping[str, Any]) -> int:
        cur = conn.execute(
            """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
               before_path, after_path, status, detail_json, created_utc, updated_utc)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id, str(entry.get("operation") or ""), str(entry.get("file_id") or ""),
                str(entry.get("before_parent_id") or ""), str(entry.get("after_parent_id") or ""),
                str(entry.get("before_path") or ""), str(entry.get("after_path") or ""),
                str(entry.get("status") or "recorded"), canonical_json(entry.get("detail") or {}), utc_iso(), utc_iso(),
            ),
        )
        return int(cur.lastrowid or 0)

    try:
        for start in range(0, len(runnable), batch_size):
            batch = runnable[start:start + batch_size]
            for item in batch:
                fid = item["file_id"]
                processed += 1
                try:
                    remote = transport.get_file(fid)
                    if not remote or str(remote.get("id") or "") != fid:
                        raise OrganisationHold("file_not_found_on_transport")
                    current_parent = str(remote.get("parent_id") or "")
                    expected_parent = str(item.get("observed_parent_id") or "")
                    if current_parent != expected_parent:
                        raise OrganisationHold(f"stale_parent_precondition:{current_parent}!={expected_parent}")
                    segments = str(item["desired_path"]).split("/")
                    with db.writer() as conn:
                        target_folder_id, created = _resolve_or_create_folder(
                            conn, transport, vault_root_id, segments, job_id=job_id,
                            journal=journal_rows, folder_records=folder_records,
                            allow_create=(not bool(canary_ids)) or bool(allow_canary_folder_creation),
                        )
                        for j in journal_rows:
                            if not j.get("_persisted"):
                                record_journal(conn, j)
                                j["_persisted"] = True
                    if current_parent == target_folder_id:
                        # Already at exact target folder; verify readback and mark verified.
                        with db.writer() as conn:
                            conn.execute(
                                "UPDATE organisation_state SET observed_parent_id=?, physical_status='verified', updated_utc=? WHERE file_id=?",
                                (target_folder_id, utc_iso(), fid),
                            )
                            record_journal(conn, {
                                "operation": "move_file", "file_id": fid, "before_parent_id": current_parent,
                                "after_parent_id": target_folder_id, "before_path": item.get("observed_path") or "",
                                "after_path": item["desired_path"], "status": "already_at_target",
                                "detail": {"plan_digest": plan_digest, "verified": True},
                            })
                        skipped_already.append({**item, "status": "verified", "already_at_target": True})
                        continue
                    # Durable pre-mutation journal entry before the Drive move.
                    with db.writer() as conn:
                        inflight_journal_id = record_journal(conn, {
                            "operation": "move_file", "file_id": fid, "before_parent_id": current_parent,
                            "after_parent_id": target_folder_id, "before_path": item.get("observed_path") or "",
                            "after_path": item["desired_path"], "status": "in_flight",
                            "detail": {"plan_digest": plan_digest, "target_folder_id": target_folder_id, "canary": bool(canary_ids), "folder_creation_authorised": bool(allow_canary_folder_creation), "max_canary_moves": canary_cap},
                        })
                    # Idempotent move and fresh readback.
                    transport.move_file(fid, target_folder_id)
                    readback = transport.get_file(fid)
                    if not readback or str(readback.get("parent_id") or "") != target_folder_id:
                        raise OrganisationHold("readback_parent_mismatch")
                    moved = {
                        "file_id": fid, "file_name": item.get("file_name") or "",
                        "before_parent_id": current_parent, "after_parent_id": target_folder_id,
                        "before_path": item.get("observed_path") or "", "after_path": item["desired_path"],
                        "desired_path": item["desired_path"],
                    }
                    moved_items.append(moved)
                    with db.writer() as conn:
                        conn.execute(
                            """UPDATE organisation_state SET observed_parent_id=?, observed_path=?, physical_status='verified',
                               revision=revision+1, updated_utc=? WHERE file_id=?""",
                            (target_folder_id, item["desired_path"], utc_iso(), fid),
                        )
                        conn.execute("DELETE FROM file_locations WHERE file_id=? AND lower(role) IN ('vault','destination')", (fid,))
                        conn.execute(
                            """INSERT OR REPLACE INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc)
                               VALUES ('vault',?,?,?,?,0,0,?)""",
                            (vault_root_id, fid, target_folder_id, canonical_json(item["desired_path"].split("/") + [item.get("file_name") or fid]), utc_iso()),
                        )
                        conn.execute(
                            "UPDATE operation_journal SET status='verified', detail_json=?, updated_utc=? WHERE journal_id=?",
                            (canonical_json({"plan_digest": plan_digest, "readback_verified": True, "target_folder_id": target_folder_id}), utc_iso(), inflight_journal_id),
                        )
                except Exception as exc:
                    failed += 1
                    held_items.append({"file_id": fid, "reason": str(exc), "status": "held"})
                    with db.writer() as conn:
                        record_journal(conn, {
                            "operation": "move_file", "file_id": fid, "before_parent_id": item.get("observed_parent_id") or "",
                            "after_parent_id": "", "status": "held", "detail": {"reason": str(exc), "plan_digest": plan_digest},
                        })
                    if canary_ids:
                        raise OrganisationHold(f"canary_stopped:{fid}:{exc}") from exc
            with db.writer() as conn:
                conn.execute(
                    """UPDATE jobs SET processed=?, succeeded=?, failed=?, held=?, stage=?, updated_utc=?, last_heartbeat_utc=?,
                       progress_json=? WHERE job_id=?""",
                    (
                        processed, len(moved_items), failed, len(held_items), f"batch_{start // batch_size + 1}",
                        utc_iso(), utc_iso(),
                        canonical_json({"total": len(runnable), "processed": processed, "moved": len(moved_items), "held": len(held_items)}),
                        job_id,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                    (job_id, f"batch_{start // batch_size + 1}", canonical_json({"processed": processed, "moved": len(moved_items), "held": len(held_items)}), utc_iso()),
                )

        manifest_id = "rb-" + stable_fingerprint("organisation_rollback", job_id, plan_digest)[:24]
        manifest = {
            "manifest_id": manifest_id,
            "job_id": job_id,
            "organiser_version": ORGANISER_VERSION,
            "plan_digest": plan_digest,
            "vault_root_id": vault_root_id,
            "actor": actor,
            "created_utc": utc_iso(),
            "moved_files": moved_items,
            "folder_creations": folder_records,
            "canary_file_ids": canary_ids,
            "note": "Rollback moves files back by exact ID; folders are never deleted.",
        }
        status = "completed" if failed == 0 else "held"
        with db.writer() as conn:
            conn.execute(
                """INSERT INTO rollback_manifests(manifest_id, job_id, status, created_utc, manifest_json)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(manifest_id) DO UPDATE SET status=excluded.status, manifest_json=excluded.manifest_json""",
                (manifest_id, job_id, "applied", manifest["created_utc"], canonical_json(manifest)),
            )
            conn.execute(
                "UPDATE jobs SET status=?, stage='completed', updated_utc=?, last_heartbeat_utc=?, progress_json=? WHERE job_id=?",
                ("completed" if failed == 0 else "failed", utc_iso(), utc_iso(),
                 canonical_json({"total": len(runnable), "processed": processed, "moved": len(moved_items), "held": len(held_items)}), job_id),
            )
        return {
            "job_id": job_id,
            "status": status,
            "plan_digest": plan_digest,
            "moved": len(moved_items),
            "moved_items": moved_items,
            "already_verified": len(skipped_already),
            "held": len(held_items),
            "held_items": held_items,
            "folder_creations": folder_records,
            "rollback_manifest_id": manifest_id,
            "canary_file_ids": canary_ids,
            "canary_cap": canary_cap,
            "allow_canary_folder_creation": bool(allow_canary_folder_creation),
            "execution_mode": "canary" if canary_ids else "legacy_full_run",
            "legacy_full_run_approved": bool(allow_full_run and not canary_ids),
        }
    except Exception as exc:
        with db.writer() as conn:
            conn.execute("UPDATE jobs SET status='failed', error_text=?, updated_utc=? WHERE job_id=?", (str(exc)[:500], utc_iso(), job_id))
            checkpoint = {"processed": processed, "moved": len(moved_items), "held": len(held_items), "error": str(exc)}
            if canary_ids and moved_items:
                stopped_manifest_id = "rb-" + stable_fingerprint("organisation_rollback", job_id, plan_digest)[:24]
                stopped_manifest = {
                    "manifest_id": stopped_manifest_id, "job_id": job_id, "organiser_version": ORGANISER_VERSION,
                    "plan_digest": plan_digest, "vault_root_id": vault_root_id, "actor": actor, "created_utc": utc_iso(),
                    "moved_files": moved_items, "folder_creations": folder_records, "canary_file_ids": canary_ids,
                    "allow_canary_folder_creation": bool(allow_canary_folder_creation),
                    "note": "Canary stopped early; rollback manifest retained for already-moved exact IDs.",
                }
                conn.execute(
                    """INSERT INTO rollback_manifests(manifest_id, job_id, status, created_utc, manifest_json)
                       VALUES (?,?,?,?,?) ON CONFLICT(manifest_id) DO UPDATE SET status=excluded.status, manifest_json=excluded.manifest_json""",
                    (stopped_manifest_id, job_id, "applied", stopped_manifest["created_utc"], canonical_json(stopped_manifest)),
                )
                checkpoint["rollback_manifest_id"] = stopped_manifest_id
            conn.execute(
                "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                (job_id, "interrupted", canonical_json(checkpoint), utc_iso()),
            )
        raise


def rollback_organisation(
    db: V3Database,
    manifest_id: str,
    *,
    transport: DriveTransport,
    confirm: bool = False,
    actor: str = "owner",
) -> Dict[str, Any]:
    """Move files from an applied manifest back to their recorded before-parent IDs (exact IDs)."""
    if not confirm:
        raise OrganisationHold("rollback_requires_explicit_confirmation")
    with db.reader() as conn:
        row = conn.execute("SELECT * FROM rollback_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()
    if not row:
        raise OrganisationHold("rollback_manifest_not_found")
    manifest = json.loads(str(row["manifest_json"] or "{}"))
    already_rolled = str(row["status"]) == "rolled_back"
    if already_rolled:
        return {"manifest_id": manifest_id, "status": "already_rolled_back", "restored": 0, "held": 0}
    restored = 0
    held: List[Dict[str, Any]] = []
    now = utc_iso()
    for entry in manifest.get("moved_files") or []:
        fid = str(entry.get("file_id") or "")
        before_parent = str(entry.get("before_parent_id") or "")
        if not fid or not before_parent:
            held.append({"file_id": fid, "reason": "invalid_manifest_entry"})
            continue
        try:
            current = transport.get_file(fid)
            if not current:
                raise OrganisationHold("file_not_found_on_transport")
            if str(current.get("parent_id") or "") == before_parent:
                restored += 1
                continue
            if str(current.get("parent_id") or "") != str(entry.get("after_parent_id") or ""):
                raise OrganisationHold("stale_rollback_precondition_parent_changed")
            transport.move_file(fid, before_parent)
            readback = transport.get_file(fid)
            if not readback or str(readback.get("parent_id") or "") != before_parent:
                raise OrganisationHold("rollback_readback_parent_mismatch")
            with db.writer() as conn:
                conn.execute(
                    """UPDATE organisation_state SET observed_parent_id=?, observed_path=?, physical_status='rolled_back',
                       revision=revision+1, updated_utc=? WHERE file_id=?""",
                    (before_parent, str(entry.get("before_path") or ""), utc_iso(), fid),
                )
                conn.execute(
                    """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
                       before_path, after_path, status, detail_json, created_utc, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(manifest.get("job_id") or ""), "rollback_move", fid,
                        str(entry.get("after_parent_id") or ""), before_parent,
                        str(entry.get("after_path") or ""), str(entry.get("before_path") or ""),
                        "verified", canonical_json({"manifest_id": manifest_id, "actor": actor}), utc_iso(), utc_iso(),
                    ),
                )
            restored += 1
        except Exception as exc:
            held.append({"file_id": fid, "reason": str(exc)})
    status = "rolled_back" if not held else "rollback_partial_hold"
    with db.writer() as conn:
        target_status = "rolled_back" if not held else "applied"
        conn.execute("UPDATE rollback_manifests SET status=? WHERE manifest_id=?", (target_status, manifest_id))
        conn.execute(
            "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
            (str(manifest.get("job_id") or manifest_id), "rollback", canonical_json({"restored": restored, "held": held, "status": status}), utc_iso()),
        )
    return {"manifest_id": manifest_id, "status": status, "restored": restored, "held": len(held), "held_items": held}
