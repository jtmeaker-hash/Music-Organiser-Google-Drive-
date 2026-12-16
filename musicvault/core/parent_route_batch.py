"""v2.1.7 controlled bulk parent routing for source AND existing Vault files.

This is a **distinct** bounded batch workflow, not a loop around the v2.1.6 two-ID pilot. The pilot
(``musicvault.core.drive_moves.build_parent_route_plan`` / ``execute_parent_route_plan``) and its
:data:`~musicvault.core.drive_moves.MAX_PARENT_ROUTE_ITEMS` cap are untouched; this module has its
own mode, its own digest, its own journal kind and its own, larger-but-still-bounded cap.

What it adds:

- **Internal Vault correction.** A file already inside the configured Vault but in a *verified*
  wrong parent folder can move to the correct existing ``Vault/<Parent>/`` folder. The v2.1.6
  pilot only accepted files whose current parents included the source root.
- **Nested source.** A file inside a sub-folder of the source root is routable; the actual parent
  chain is walked (bounded) to prove the file really belongs to the configured source or Vault.
- **No flattening.** A file already correctly placed *inside a descendant* of the destination
  folder is an ``already_correct`` no-op. A correct sub-folder is never collapsed back to its
  parent.

Everything is read-only until a separately approved, digest-bound execution:

- A plan is built from exact IDs (or the complete in-scope membership), the live parent chain, the
  live Vault folder map and the shared routing contract; ``move_authorized`` and ``executable`` are
  always ``False``.
- Execution re-reads the file, its ancestry, the Sheet manual authority and the routing decision
  immediately before each ``files.update`` PATCH, journals *before* the attempt, makes at most one
  attempt per file and verifies the exact expected parent outcome by read-back.
- An unknown transport outcome is reconciled, never retried. A failed local commit leaves a
  pending-repair marker in the journal.
- No folder is created, renamed, trashed or deleted, and no file is copied or rewritten.
"""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..config import Config
from ..db import Database
from .acoustic_retirement import ACOUSTIC_RETIREMENT_VERSION
from .coverage import _disabled_families
from .library_scope import membership_sql_literal
from .drive_moves import (
    _MOVED_STATES,
    _finalize_local_membership,
    _readback_state,
    _write_journal,
    compute_rollback_sha256,
)
from .manual_state import build_manual_snapshot, snapshot_record, unavailable_snapshot
from .move_review import (
    compute_evidence_digest,
    is_proposal_rejected,
    library_scope_id,
    load_review_state,
    resolve_review_state_path,
)
from .owner_taxonomy import (
    OWNER_TAXONOMY_POLICY_VERSION,
    POLICY_DEFAULT,
    normalize_owner_taxonomy_policy,
    owner_taxonomy_policy_from_config,
)
from .routing import CONTRACT_VERSION, assess_route
from .rules import hdrr_policy_from_config
from .vault_folders import (
    build_nested_folder_map,
    build_nested_folder_map_verified,
    folder_key as canonical_folder_key,
    normalize_folder_mapping,
)

PARENT_ROUTE_BATCH_MODE = "drive_parent_route_batch_plan"
PARENT_ROUTE_BATCH_ROLLBACK_MODE = "drive_parent_route_batch_rollback"
BATCH_PLAN_VERSION = 1
BATCH_DEFAULT_ITEMS = 10
BATCH_HARD_CAP_ITEMS = 25
BATCH_JOURNAL_KIND = "drive_parent_route_batch_execution"
BATCH_ROLLBACK_JOURNAL_KIND = "drive_parent_route_batch_rollback"

# v2.2.3: a *master* plan evaluates and lists the complete eligible library while the executor still
# moves files in internal batches of at most BATCH_HARD_CAP_ITEMS. The 25-file safety batch is kept;
# only the repetitive operator approval per batch is removed.
MASTER_EXECUTION_MODE = "master"
BATCH_EXECUTION_MODE = "batch"
MASTER_HARD_CAP_ITEMS = 20000

ORIGIN_SOURCE = "source"
ORIGIN_VAULT = "vault"
ROUTE_SOURCE_TO_VAULT = "source_to_vault"
ROUTE_VAULT_CORRECTION = "vault_correction"
_VALID_SCOPES = ("source", "vault", "all")

# The parent chain is walked with one read per folder. Real genre folders sit one level below
# Vault/<Parent>/, so 32 is a generous ceiling that still fails closed on a pathological tree.
MAX_ANCESTRY_DEPTH = 32

# v2.2.2: a scope plan evaluates the whole in-scope membership before selecting its bounded
# execution batch. The 400-ID shortlist that used to live here made every eligible track after the
# first 400 alphabetical IDs permanently unreachable. ``max_items`` (hard cap 25) remains the only
# bound on how many files one plan may inspect-and-move; the candidate pool itself is complete.
CANDIDATE_POOL_POLICY = "all_in_scope_membership"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hold(file_id: str, name: str, reason: str, detail: str = "") -> Dict[str, Any]:
    return {"file_id": str(file_id), "name": str(name or ""), "reason": str(reason), "detail": str(detail)}


def _research_state(track: Any) -> str:
    return _research_state_and_reason(track)[0]


def _research_state_and_reason(track: Any) -> tuple:
    from .validation import DEFAULT_MAX_ATTEMPTS, research_state

    state, reason = research_state(track, now_iso=_utc_iso(), max_attempts=DEFAULT_MAX_ATTEMPTS)
    return str(state or ""), str(reason or "")


def _batch_item_canonical(item: Mapping[str, Any]) -> Dict[str, Any]:
    """Exactly the parent-only action a human approves; no timestamps or counts."""
    out: Dict[str, Any] = {
        "file_id": str(item.get("file_id") or ""),
        "name": str(item.get("name") or ""),
        "route_kind": str(item.get("route_kind") or ""),
        "origin_root": str(item.get("origin_root") or ""),
        "version": str(item.get("version") or ""),
        "parent_genre": str(item.get("parent_genre") or ""),
        "source_parent_id": str(item.get("source_parent_id") or ""),
        "destination_parent_id": str(item.get("destination_parent_id") or ""),
        "decision_digest": str(item.get("decision_digest") or ""),
    }
    if item.get("owner_taxonomy_applied"):
        out["owner_taxonomy_applied"] = True
        out["destination_path"] = str(item.get("destination_path") or "")
        out["destination_parent_folder_id"] = str(item.get("destination_parent_folder_id") or "")
    return out


def compute_parent_batch_sha256(plan: Mapping[str, Any]) -> str:
    """Digest of the approved batch: scope, cap, allowlist and every exact item.

    ``field_level_eligibility``, ``owner_taxonomy_policy`` and ``proposed_folders`` are only added
    when they are actually in use, so a plan produced under the legacy contract keeps exactly the
    digest it had in 2.2.2.1.
    """
    payload = {
        "plan_version": int(plan.get("plan_version") or 0),
        "mode": str(plan.get("mode") or ""),
        "contract_version": str(plan.get("contract_version") or ""),
        "scope": str(plan.get("scope") or ""),
        "source_folder_id": str(plan.get("source_folder_id") or ""),
        "vault_folder_id": str(plan.get("vault_folder_id") or ""),
        "max_items": int(plan.get("max_items") or 0),
        "allowlist_folder_ids": sorted(str(a) for a in (plan.get("allowlist_folder_ids") or [])),
        "folder_mapping": plan.get("folder_mapping") or {},
        "items": [_batch_item_canonical(item) for item in (plan.get("items") or [])],
    }
    if plan.get("field_level_eligibility"):
        payload["field_level_eligibility"] = True
    if plan.get("enforce_licensing"):
        payload["enforce_licensing"] = True
    if plan.get("acoustic_retired"):
        payload["acoustic_retired"] = True
        payload["acoustic_retirement_version"] = str(plan.get("acoustic_retirement_version") or "")
    org_policy = str(plan.get("owner_taxonomy_policy") or POLICY_DEFAULT)
    if org_policy != POLICY_DEFAULT:
        payload["owner_taxonomy_policy"] = org_policy
        payload["owner_taxonomy_policy_version"] = str(plan.get("owner_taxonomy_policy_version") or "")
    proposed = plan.get("proposed_folders") or []
    if proposed:
        payload["proposed_folders"] = [
            {
                "folder_key": str(item.get("folder_key") or ""),
                "parent_folder_key": str(item.get("parent_folder_key") or ""),
                "file_ids": sorted(str(f) for f in (item.get("file_ids") or [])),
            }
            for item in sorted(proposed, key=lambda p: str(p.get("folder_key") or ""))
        ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Scope candidate pool and ancestry resolution
# ---------------------------------------------------------------------------


def _scope_candidate_ids(db: Database, scope: str) -> List[str]:
    """Complete, deterministic, read-only candidate pool for a scope.

    The shared ``library_scope`` contract is the only membership vocabulary here: the Vault role is
    ``destination``, and ``all`` is the deduplicated source+destination union. No alphabetical
    shortlist is applied, so an eligible file that sorts after another 400 files is still visible.

    The live parent chain is verified per file later. Ordering is stable (name, then exact ID) so a
    re-plan of unchanged state is identical, while a moved file becomes an ``already_correct`` no-op
    and the next run advances to the remaining eligible work.
    """
    try:
        conn = db._get_connection()
    except Exception:
        return []
    with closing(conn):
        try:
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
        except Exception:
            has_rm = None
        try:
            if has_rm:
                where = membership_sql_literal(scope, table_alias="t")
                sql = (
                    "SELECT t.file_id FROM tracks t "
                    f"WHERE t.quarantined=0 AND {where} "
                    "ORDER BY t.name ASC, t.file_id ASC"
                )
            else:
                # A pre-membership database has no root contract to read. It is still evaluated in
                # full; the ancestry walk rejects anything outside the configured roots.
                sql = "SELECT file_id FROM tracks WHERE quarantined=0 ORDER BY name ASC, file_id ASC"
            return [str(row[0]) for row in conn.execute(sql).fetchall()]
        except Exception:
            return []


def _ancestry(
    drive: Any,
    parents: Sequence[str],
    *,
    source_folder_id: str,
    vault_folder_id: str,
    cache: Dict[str, List[str]],
    max_depth: int = MAX_ANCESTRY_DEPTH,
) -> Dict[str, Any]:
    """Walk the real parent chain to prove which configured root a file belongs to.

    Returns ``{"chain": [...], "origin": "source"|"vault"|"", "reason": ""}``. ``chain`` is ordered
    from the file's immediate parent upwards and excludes the matched root. A file outside both
    configured roots, with several parents, with a trashed or unreadable ancestor, or whose chain is
    cyclic is never routable: it returns an empty origin and a machine-readable reason.
    """
    current = [str(p) for p in (parents or []) if str(p)]
    if not current:
        return {"chain": [], "origin": "", "reason": "no_parent"}
    if len(current) > 1:
        return {"chain": [], "origin": "", "reason": "multiple_parents"}
    node = current[0]
    chain: List[str] = []
    seen: set = set()
    while node:
        if node == source_folder_id:
            return {"chain": chain, "origin": ORIGIN_SOURCE, "reason": ""}
        if node == vault_folder_id:
            return {"chain": chain, "origin": ORIGIN_VAULT, "reason": ""}
        if node in seen:
            return {"chain": chain, "origin": "", "reason": "ancestry_cycle"}
        seen.add(node)
        chain.append(node)
        if len(chain) > max_depth:
            return {"chain": chain, "origin": "", "reason": "ancestry_depth_exceeded"}
        if node not in cache:
            try:
                info = drive.inspect_file(node)
            except Exception:
                return {"chain": chain, "origin": "", "reason": "ancestry_read_failed"}
            if info.get("trashed"):
                return {"chain": chain, "origin": "", "reason": "ancestry_parent_trashed"}
            cache[node] = [str(p) for p in (info.get("parents") or []) if str(p)]
        next_parents = cache[node]
        if not next_parents:
            # The chain ends at a Drive root that is neither configured root.
            return {"chain": chain, "origin": "", "reason": "outside_configured_roots"}
        if len(next_parents) > 1:
            return {"chain": chain, "origin": "", "reason": "ancestry_multiple_parents"}
        node = next_parents[0]
    return {"chain": chain, "origin": "", "reason": "outside_configured_roots"}


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


def build_parent_route_batch_plan(
    config: Config,
    db: Database,
    drive: Any,
    *,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    max_items: int = BATCH_DEFAULT_ITEMS,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    allowlist_folder_ids: Optional[Sequence[str]] = None,
    folder_mapping: Optional[Mapping[str, Any]] = None,
    master: bool = False,
    field_level_eligibility: bool = False,
    enforce_licensing: bool = False,
    review_state: Optional[Mapping[str, Any]] = None,
    review_state_path: Optional[Path] = None,
    owner_taxonomy_policy: Optional[str] = None,
    progress_callback: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build a read-only, digest-bound batch parent route plan. Never moves anything.

    ``scope`` is ``source``, ``vault`` or ``all`` (the default). ``file_ids`` pins exact IDs and is
    still bounded by ``max_items``. Without it, every in-scope track is evaluated.

    ``manual_snapshot`` must come from :func:`musicvault.core.manual_state.build_manual_snapshot`
    with the Tracks sheet supplied. Without it every candidate is held: an unread Sheet is never
    treated as "no manual intent".
    """
    if scope not in _VALID_SCOPES:
        raise ValueError(f"scope must be one of {', '.join(_VALID_SCOPES)}")
    if not isinstance(max_items, int) or isinstance(max_items, bool):
        raise ValueError("max_items must be an integer")
    if master:
        # 0 means "every eligible track"; a positive value is a pilot/custom bound. The hard cap
        # here only protects the plan file itself; execution still uses 25-file internal batches.
        if not (0 <= max_items <= MASTER_HARD_CAP_ITEMS):
            raise ValueError(
                f"master parent plan max_items must be 0 (all) or 1..{MASTER_HARD_CAP_ITEMS}"
            )
        selection_cap: Optional[int] = int(max_items) or None
    else:
        if not (1 <= max_items <= BATCH_HARD_CAP_ITEMS):
            raise ValueError(
                f"parent-route batch max_items must be between 1 and {BATCH_HARD_CAP_ITEMS} "
                f"(default {BATCH_DEFAULT_ITEMS})"
            )
        selection_cap = int(max_items)
    source_folder_id = str(config.source_folder_id or "").strip()
    vault_folder_id = str(config.vault_folder_id or "").strip()
    if not source_folder_id or not vault_folder_id:
        raise ValueError("Source and Vault folders must be configured")
    if source_folder_id == vault_folder_id:
        raise ValueError("Source and Vault folders must be different Drive folders")

    requested: List[str] = []
    if file_ids is not None:
        requested = [str(f).strip() for f in file_ids if str(f).strip()]
        if len(set(requested)) != len(requested):
            raise ValueError("parent-route batch received duplicate file IDs")
        if selection_cap is not None and len(requested) > selection_cap:
            raise ValueError(
                f"parent-route batch received {len(requested)} IDs; the approved batch cap is "
                f"{selection_cap} (hard cap {BATCH_HARD_CAP_ITEMS})"
            )
        if not requested:
            raise ValueError("parent-route batch requires at least one exact --file-id or a scope")
    pool = requested or _scope_candidate_ids(db, scope)

    if not manual_snapshot:
        manual_snapshot = unavailable_snapshot(
            pool,
            "the Tracks sheet was not read for this plan; manual authority cannot be assumed",
        )

    from .artist_rules import load_artist_rules
    from .library_authority import load_membership_contracts
    from .licensing import resolve_cleared_families

    allowlist = {str(a).strip() for a in (allowlist_folder_ids or []) if str(a).strip()} or None
    mapping = normalize_folder_mapping(folder_mapping)
    eff_org_policy = (
        normalize_owner_taxonomy_policy(owner_taxonomy_policy)
        if owner_taxonomy_policy is not None
        else owner_taxonomy_policy_from_config(config)
    )
    eff_org_version = (
        OWNER_TAXONOMY_POLICY_VERSION if eff_org_policy != POLICY_DEFAULT else ""
    )
    artist_rules = load_artist_rules(
        db=db, config=config, active_only=True, seed_defaults=False, ephemeral_defaults=True
    )
    hdrr_policy = hdrr_policy_from_config(config)
    disabled = _disabled_families(config)
    cleared_families: Optional[set] = None
    if enforce_licensing:
        with closing(db._get_connection()) as lic_conn:
            cleared_families, _ = resolve_cleared_families(config, conn=lic_conn)

    # Verified Vault-root listing: None or exception means UNKNOWN (never VERIFIED_MISSING!).
    vault_listing_complete = True
    vault_listing_error = ""
    try:
        raw_vault_folders = drive.get_children_folders(vault_folder_id)
    except Exception as exc:  # noqa: BLE001
        raw_vault_folders = None
        vault_listing_complete = False
        vault_listing_error = config.redact(exc)
    if raw_vault_folders is None:
        vault_listing_complete = False
        vault_folders: Optional[Dict[str, List[str]]] = None
        nested_folders: Dict[str, Dict[str, List[str]]] = {}
        nested_listing_complete: Dict[str, bool] = {}
    else:
        vault_folders = dict(raw_vault_folders)
        # Bounded read of second-level folders with per-parent completeness tracking so strict
        # nested policies fail closed when a child listing fails.
        nested_folders, nested_listing_complete = build_nested_folder_map_verified(drive, vault_folders)
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    memberships = load_membership_contracts(db, pool)
    ancestry_cache: Dict[str, List[str]] = {}
    lib_scope = library_scope_id(source_folder_id, vault_folder_id)
    effective_review_state = (
        review_state
        if review_state is not None
        else load_review_state(
            review_state_path or resolve_review_state_path(config, db_path=getattr(db, "db_path", None))
        )
    )

    # v2.2.2: every in-scope track is evaluated first. ``max_items`` selects the bounded execution
    # batch afterwards; it must not hide later work behind an early loop break. All Drive reads here
    # are read-only.
    eligible_items: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []
    already_correct: List[Dict[str, Any]] = []
    folder_proposals: List[Dict[str, Any]] = []
    t_start = time.monotonic()

    def _emit_progress(evaluated_count: int, current_fid: str) -> None:
        if not callable(progress_callback):
            return
        elapsed = max(0.0, time.monotonic() - t_start)
        rate = round(60.0 * evaluated_count / elapsed, 2) if elapsed >= 0.05 and evaluated_count > 0 else None
        progress_callback(
            {
                "evaluated": evaluated_count,
                "total": len(pool),
                "ready": len(eligible_items),
                "held": len(holds),
                "already_correct": len(already_correct),
                "current_file_id": current_fid,
                "elapsed_seconds": round(elapsed, 2),
                "throughput_per_minute": rate,
            }
        )

    _prev_fid = ""
    for _eval_idx, fid in enumerate(pool, start=1):
        if _prev_fid:
            _emit_progress(_eval_idx - 1, _prev_fid)
        _prev_fid = fid
        track = tracks.get(fid)
        if track is None:
            holds.append(_hold(fid, "", "not_in_inventory", "file is not present in the stored inventory"))
            continue
        name = str(getattr(track, "name", "") or "")
        if track.quarantined or track.content_stale:
            holds.append(
                _hold(fid, name, "stale_or_quarantined", "evidence is stale or the track is quarantined")
            )
            continue
        m_contract = memberships.get(fid) or {}
        if m_contract.get("conflict"):
            holds.append(
                _hold(
                    fid,
                    name,
                    "membership_conflict",
                    str(m_contract.get("detail") or "conflicting stored root membership"),
                )
            )
            continue
        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            holds.append(_hold(fid, name, "inspect_failed", config.redact(exc)))
            continue
        if info.get("trashed"):
            holds.append(_hold(fid, name, "trashed", "the file is in the Drive trash"))
            continue
        name = str(info.get("name") or name)
        live_parents = [str(p) for p in (info.get("parents") or []) if str(p)]
        lineage = _ancestry(
            drive,
            live_parents,
            source_folder_id=source_folder_id,
            vault_folder_id=vault_folder_id,
            cache=ancestry_cache,
        )
        origin = str(lineage.get("origin") or "")
        if not origin:
            holds.append(
                _hold(
                    fid,
                    name,
                    str(lineage.get("reason") or "outside_configured_roots"),
                    "the live parent chain does not resolve to a configured root",
                )
            )
            continue
        if scope != "all" and origin != scope:
            holds.append(
                _hold(
                    fid,
                    name,
                    "outside_scope",
                    f"file belongs to the {origin} root but the plan scope is {scope}",
                )
            )
            continue
        origin_parent_id = live_parents[0]
        route_kind = ROUTE_SOURCE_TO_VAULT if origin == ORIGIN_SOURCE else ROUTE_VAULT_CORRECTION

        manual_record = snapshot_record(manual_snapshot, fid)
        if not manual_record or str(manual_record.get("status") or "") != "ok":
            holds.append(
                _hold(
                    fid,
                    name,
                    str((manual_record or {}).get("reason") or "manual_sheet_unavailable"),
                    str((manual_record or {}).get("detail") or "no usable manual state for this ID"),
                )
            )
            continue

        cands = db.get_candidates(fid)
        routing = assess_route(
            track,
            cands,
            disabled_families=disabled,
            cleared_families=cleared_families,
            artist_rules=artist_rules,
            hdrr_policy=hdrr_policy,
            manual_state=manual_record,
            manual_require_sheet=True,
            research_state=_research_state_and_reason(track)[0],
            research_reason=_research_state_and_reason(track)[1],
            field_level_eligibility=bool(field_level_eligibility),
            # The immediate parent is the folder this move would leave, so the shared destination
            # layer resolves against the real current location; configured-root membership was
            # already proven by the bounded ancestry walk above.
            source_folder_id=origin_parent_id,
            parents=live_parents,
            vault_folders=vault_folders,
            allowlist_folder_ids=sorted(allowlist) if allowlist else None,
            nested_folders=nested_folders,
            folder_mapping=mapping,
            owner_taxonomy_policy=eff_org_policy,
            vault_listing_complete=bool(vault_listing_complete),
            nested_listing_complete=nested_listing_complete,
            vault_folder_id=vault_folder_id,
        )
        excluded = (routing.get("evidence") or {}).get("excluded") or {}
        detail = (
            f"parent_route={routing['parent_route']['reason']}; "
            f"excluded_candidates={excluded.get('total', 0)}"
        )
        if not routing["parent_route"]["eligible"]:
            holds.append(
                _hold(
                    fid,
                    name,
                    str(routing["parent_route"]["reason"] or "parent_route_ineligible"),
                    detail,
                )
            )
            continue

        destination = routing["destination"]
        destination_id = str(destination.get("destination_id") or "")
        if destination_id and destination_id in lineage.get("chain", []):
            # Already inside the resolved destination, or inside one of its sub-folders. A correct
            # sub-folder placement is preserved exactly as it is: never flattened back.
            already_correct.append(
                {
                    "file_id": fid,
                    "name": name,
                    "parent_genre": routing["parent_route"]["parent"],
                    "destination_parent_id": destination_id,
                    "current_parent_id": origin_parent_id,
                    "placement": (
                        "direct" if destination_id == origin_parent_id else "nested_under_destination"
                    ),
                }
            )
            continue

        proposed_parent = str(routing["parent_route"]["parent"] or "")
        ev_digest = compute_evidence_digest(
            proposed_parent=proposed_parent,
            genre_confidence=str((routing.get("metadata") or {}).get("genre_confidence") or ""),
            genre_source_families=(routing.get("metadata") or {}).get("genre_families") or [],
            genre_evidence_kind=str((routing.get("metadata") or {}).get("genre_evidence_kind") or ""),
            identity_status=str((routing.get("identity") or {}).get("status") or ""),
            candidates=cands,
        )
        dest_folder_key = str(destination.get("parent_folder_key") or "")
        dest_path = f"Vault/{dest_folder_key}/" if dest_folder_key else ""
        rejected_hit, rejected_rec = is_proposal_rejected(
            effective_review_state,
            lib_scope,
            file_id=fid,
            proposed_parent=proposed_parent,
            destination_parent_id=destination_id,
            destination_path=dest_path,
            route_kind=route_kind,
            origin_parent_id=origin_parent_id,
            content_version=str(routing.get("version") or ""),
            decision_digest=str(routing.get("decision_digest") or ""),
            evidence_digest=ev_digest,
            manual_snapshot=str((routing.get("manual") or {}).get("snapshot") or ""),
        )
        if rejected_hit:
            rej_cat = str((rejected_rec or {}).get("rejection_category") or "")
            rej_ts = str((rejected_rec or {}).get("updated_utc") or "")
            holds.append(
                _hold(
                    fid,
                    name,
                    "review_rejected_parent_proposal",
                    f"blocked by persistent operator rejection for parent '{proposed_parent}'"
                    + (f" ({rej_cat})" if rej_cat else "")
                    + (f" at {rej_ts}" if rej_ts else ""),
                )
            )
            continue
        if destination.get("status") != "resolved_existing_vault_folder":
            if not vault_listing_complete:
                holds.append(
                    _hold(
                        fid,
                        name,
                        "destination_folder_unknown",
                        vault_listing_error or "Vault root listing was incomplete; never assumed missing",
                    )
                )
                continue
            if (
                master
                and not bool((routing.get("organisation") or {}).get("override_applied"))
                and destination.get("status") == "held_missing_destination"
                and routing["approval"]["eligible"]
                and routing["execution"]["reason"] == "held_missing_destination"
                and destination.get("parent_folder_key")
            ):
                # v2.2.3: a canonical destination folder that does not exist yet is an explicit,
                # separately approvable folder creation in the master preview, never a silent
                # creation during execution.
                folder_proposals.append(
                    {
                        "file_id": fid,
                        "name": name,
                        "parent": routing["parent_route"]["parent"],
                        "parent_genre": routing["parent_route"]["parent"],
                        "parent_folder_key": str(destination.get("parent_folder_key") or ""),
                        "folder_key": canonical_folder_key(
                            vault_folder_id, str(destination.get("parent_folder_key") or "")
                        ),
                        "folder_path": str(destination.get("parent_folder_key") or ""),
                        "subgenre": str((routing.get("metadata") or {}).get("subgenre") or ""),
                        "route_kind": route_kind,
                        "origin_root": origin,
                        "version": routing["version"],
                        "source_parent_id": origin_parent_id,
                        "decision_digest": routing["decision_digest"],
                        "evidence_digest": ev_digest,
                        "manual_snapshot": str((routing.get("manual") or {}).get("snapshot") or ""),
                        "genre_confidence": routing["metadata"]["genre_confidence"],
                        "genre_source_families": routing["metadata"].get("genre_families") or [],
                        "genre_evidence_kind": str(routing["metadata"].get("genre_evidence_kind") or ""),
                        "identity_verification": routing["identity"]["status"],
                        "reason": "destination_folder_missing_requires_approved_creation",
                    }
                )
                continue
            holds.append(
                _hold(
                    fid,
                    name,
                    str(destination.get("status") or "destination_unresolved"),
                    str(destination.get("reason") or detail),
                )
            )
            continue
        if not routing["approval"]["eligible"]:
            holds.append(_hold(fid, name, str(routing["approval"]["reason"]), detail))
            continue
        if not routing["execution"]["eligible"]:
            holds.append(_hold(fid, name, str(routing["execution"]["reason"]), detail))
            continue

        metadata = routing["metadata"]
        organisation = dict(routing.get("organisation") or {})
        org_applied = bool(organisation.get("override_applied"))
        eligible_items.append(
            {
                "file_id": fid,
                "name": name,
                "route_kind": route_kind,
                "origin_root": origin,
                "version": routing["version"],
                # ``parent_genre`` is the native musical parent; organisation override is reported
                # separately so provider evidence is never relabeled.
                "parent_genre": routing["parent_route"]["parent"],
                "parent": routing["parent_route"]["parent"],
                "accepted_parent": routing["parent_route"]["parent"],
                "subgenre": metadata.get("subgenre") or "needs_review",
                "subgenre_review_outstanding": bool(
                    routing["parent_route"]["subgenre_review_outstanding"]
                ),
                "organisation": organisation,
                "owner_taxonomy_applied": org_applied,
                "source_parent_id": origin_parent_id,
                "source_parent_chain": list(lineage.get("chain") or []),
                "destination_parent_id": destination_id,
                "destination_parent_folder_id": str(destination.get("parent_folder_id") or ""),
                "destination_name": destination.get("parent_folder_key"),
                "destination_path": str(destination.get("destination_path") or destination.get("parent_folder_key") or ""),
                "destination_status": destination.get("status"),
                "destination_nested": bool(destination.get("nested")),
                "genre_confidence": metadata.get("genre_confidence"),
                "genre_source_families": metadata.get("genre_families") or [],
                "genre_evidence_kind": str(metadata.get("genre_evidence_kind") or ""),
                "evidence_digest": ev_digest,
                "identity_verification": routing["identity"]["status"],
                "explicit_review_required": bool(routing["approval"]["explicit_review_required"]),
                "eligibility": {
                    "parent_route": routing["parent_route"]["reason"],
                    "approval": routing["approval"]["reason"],
                    "execution": routing["execution"]["reason"],
                },
                "excluded_candidates": excluded,
                "manual": {
                    "status": routing["manual"]["status"],
                    "sheet_row": routing["manual"]["sheet_row"],
                    "user_genre": routing["manual"]["user_genre"],
                    "user_subgenre": routing["manual"]["user_subgenre"],
                    "locked_genre": routing["manual"]["locked_genre"],
                    "locked_subgenre": routing["manual"]["locked_subgenre"],
                    "snapshot": routing["manual"]["snapshot"],
                },
                "decision_digest": routing["decision_digest"],
                "subgenre_relocation": "separate_follow_up_plan",
                "move_authorized": False,
                "executable": False,
            }
        )
    if _prev_fid:
        _emit_progress(len(pool), _prev_fid)

    # Selection happens only after every in-scope track has been classified above. Eligible work
    # beyond a pilot/custom bound is retained explicitly so a later plan can advance to it.
    if selection_cap is None:
        items = list(eligible_items)
    else:
        items = eligible_items[:selection_cap]
    deferred = [
        {
            "file_id": str(item.get("file_id") or ""),
            "name": str(item.get("name") or ""),
            "reason": "batch_cap_reached",
            "detail": f"the plan is capped at {selection_cap} items; re-plan for the remainder",
        }
        for item in (eligible_items[selection_cap:] if selection_cap is not None else [])
    ]
    proposed_folders: List[Dict[str, Any]] = []
    for key in sorted({str(p.get("folder_key") or "") for p in folder_proposals}):
        members = [p for p in folder_proposals if str(p.get("folder_key") or "") == key]
        path = str(members[0].get("folder_path") or members[0].get("parent_folder_key") or "")
        proposed_folders.append(
            {
                "folder_key": key,
                "parent_folder_key": str(members[0].get("parent_folder_key") or ""),
                "path": path,
                "file_ids": sorted(str(p["file_id"]) for p in members),
                "parents": sorted({str(p.get("parent_genre") or "") for p in members}),
                "action": "create_then_move",
            }
        )
    declared_max = int(selection_cap) if selection_cap is not None else max(len(items), 1)

    plan_elapsed = max(0.0, time.monotonic() - t_start)
    plan: Dict[str, Any] = {
        "plan_version": BATCH_PLAN_VERSION,
        "mode": PARENT_ROUTE_BATCH_MODE,
        "contract_version": CONTRACT_VERSION,
        "created_utc": _utc_iso(),
        "scope": scope,
        "source_folder_id": source_folder_id,
        "vault_folder_id": vault_folder_id,
        "max_items": declared_max,
        "default_items": BATCH_DEFAULT_ITEMS,
        "hard_cap_items": BATCH_HARD_CAP_ITEMS,
        "execution_mode": MASTER_EXECUTION_MODE if master else BATCH_EXECUTION_MODE,
        "master": bool(master),
        "field_level_eligibility": bool(field_level_eligibility),
        "enforce_licensing": bool(enforce_licensing),
        "acoustic_retired": True,
        "acoustic_retirement_version": ACOUSTIC_RETIREMENT_VERSION,
        "owner_taxonomy_policy": eff_org_policy,
        "owner_taxonomy_policy_version": eff_org_version,
        "vault_listing_complete": bool(vault_listing_complete),
        "planner_telemetry": {
            "evaluated": len(pool),
            "total": len(pool),
            "ready": len(eligible_items),
            "held": len(holds),
            "already_correct": len(already_correct),
            "elapsed_seconds": round(plan_elapsed, 3),
            "throughput_per_minute": round(60.0 * len(pool) / plan_elapsed, 2) if plan_elapsed >= 0.01 and pool else None,
        },
        "proposed_folders": proposed_folders,
        "folder_proposals": folder_proposals,
        "allowlist_folder_ids": sorted(allowlist) if allowlist else [],
        "folder_mapping": mapping,
        "candidate_pool_policy": CANDIDATE_POOL_POLICY,
        "requested_file_ids": list(pool),
        "manual_snapshot": {
            "mode": str(manual_snapshot.get("mode") or ""),
            "digest": str(manual_snapshot.get("digest") or ""),
            "sheet_checked": bool(manual_snapshot.get("sheet_checked")),
        },
        "move_authorized": False,
        "executable": False,
        "items": items,
        "holds": holds,
        "already_correct": already_correct,
        "deferred": deferred,
        "counts": {
            "candidates": len(pool),
            "candidate_pool_total": len(pool),
            "candidate_pool_truncated": False,
            "evaluated": len(pool),
            "eligible": len(eligible_items),
            "items": len(items),
            "source_to_vault": sum(1 for i in items if i["route_kind"] == ROUTE_SOURCE_TO_VAULT),
            "vault_correction": sum(1 for i in items if i["route_kind"] == ROUTE_VAULT_CORRECTION),
            "already_correct": len(already_correct),
            "nested_already_correct": sum(
                1 for a in already_correct if a["placement"] == "nested_under_destination"
            ),
            "holds": len(holds),
            "holds_by_reason": {
                r: sum(1 for h in holds if h["reason"] == r) for r in sorted({h["reason"] for h in holds})
            },
            "deferred": len(deferred),
            "folder_proposals": len(folder_proposals),
            "proposed_folders": len(proposed_folders),
            "explicit_review_required": sum(1 for i in items if i["explicit_review_required"]),
        },
        "safety": {
            "exact_ids_only": True,
            "scope_expansion": False,
            "candidate_pool": "complete in-scope membership; no alphabetical shortlist",
            "execution_bound": f"max_items={declared_max} (hard cap {BATCH_HARD_CAP_ITEMS})",
            "folders_created": False,
            "folders_created_only_after_explicit_approval": True,
            "deletes_or_renames": False,
            "flattens_correct_subfolders": False,
            "one_attempt_per_file": True,
            "journal_before_attempt": True,
            "default_items": BATCH_DEFAULT_ITEMS,
            "hard_cap_items": BATCH_HARD_CAP_ITEMS,
            "legacy_pilot_cap_unchanged": True,
            "operator_approval_scope": (
                "one master approval for every listed item; execution proceeds in automatic internal "
                f"batches of up to {BATCH_HARD_CAP_ITEMS}"
                if master
                else "this exact bounded batch"
            ),
            "requires": (
                "a fresh read-only plan, the exact plan digest, an explicit --approve-file-id for "
                "every item, and a journal path"
            ),
        },
        "limitations": [
            "The plan is not an authorization: move_authorized and executable are always false.",
            "A single-source MEDIUM parent is executable only through explicit per-ID approval.",
            "No lock spans Google Sheets and Drive: execution re-reads both before each move, and a "
            "Sheet edit after that read cannot roll back a Drive mutation.",
            "An unknown transport outcome is reconciled from the journal, never retried automatically.",
            "Subgenre relocation into a sub-folder remains a separate, separately approved plan.",
        ],
        "notes": (
            "Every item is bound to the routing contract version, its content version, the exact "
            "origin parent, the exact existing Vault destination and a decision digest computed "
            "from its current evidence."
        ),
    }
    plan["plan_sha256"] = compute_parent_batch_sha256(plan)
    return plan


# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------


def _pinned_file_ids(plan: Mapping[str, Any]) -> List[str]:
    return [str(i.get("file_id") or "") for i in (plan.get("items") or [])]


def _collect_approved(approve_file_ids: Optional[Sequence[str]]) -> set:
    return {str(f).strip() for f in (approve_file_ids or []) if str(f).strip()}


def execute_parent_route_batch_plan(
    config: Config,
    db: Database,
    drive: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    approve_file_ids: Sequence[str],
    journal_path: Optional[Path] = None,
    sheets: Any = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    field_level_eligibility: bool = False,
    review_state: Optional[Mapping[str, Any]] = None,
    review_state_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute exactly the approved batch items, revalidating each one immediately before use.

    One attempt per file; no scope expansion; approvals must name exactly the planned items;
    every item is re-read (file identity, parent chain, Sheet authority, routing digest) directly
    before its single PATCH. A verified move is committed to local membership and a local commit
    failure leaves a pending-repair marker instead of a second remote attempt.
    """
    if not isinstance(plan, dict):
        raise RuntimeError("Refusing parent-route batch: plan must be a parsed JSON object.")
    if plan.get("mode") != PARENT_ROUTE_BATCH_MODE:
        raise RuntimeError(
            "Refusing parent-route batch: plan mode is not a drive_parent_route_batch_plan."
        )
    if int(plan.get("plan_version") or 0) != BATCH_PLAN_VERSION:
        raise RuntimeError("Refusing parent-route batch: unsupported plan_version.")
    if str(plan.get("contract_version") or "") != CONTRACT_VERSION:
        raise RuntimeError(
            "Refusing parent-route batch: plan was built under a different routing contract."
        )
    # v2.2.10: historical plans are superseded and never execute. Acoustic evidence is retired, so
    # only a plan generated after the retirement gate can be approved and executed.
    if plan.get("acoustic_retired") is not True or str(plan.get("acoustic_retirement_version") or "") != ACOUSTIC_RETIREMENT_VERSION:
        raise RuntimeError(
            "Refusing parent-route batch: historical/superseded plan refused; acoustic evidence is "
            f"retired ({ACOUSTIC_RETIREMENT_VERSION}). Generate a fresh read-only preview and approve "
            "its new digest."
        )
    if plan.get("move_authorized") is not False or plan.get("executable") is not False:
        raise RuntimeError(
            "Refusing parent-route batch: a plan must carry move_authorized=False and executable=False."
        )
    if str(plan.get("scope") or "") not in _VALID_SCOPES:
        raise RuntimeError("Refusing parent-route batch: plan scope is invalid.")
    if str(plan.get("source_folder_id") or "") != config.source_folder_id:
        raise RuntimeError("Refusing parent-route batch: plan source folder does not match configuration.")
    if str(plan.get("vault_folder_id") or "") != config.vault_folder_id:
        raise RuntimeError("Refusing parent-route batch: plan Vault folder does not match configuration.")
    items = list(plan.get("items") or [])
    if not items:
        raise RuntimeError("Refusing parent-route batch: plan has no executable items.")
    declared_cap = int(plan.get("max_items") or 0)
    if declared_cap < 1:
        raise RuntimeError("Refusing parent-route batch: plan max_items is missing.")
    limit = min(declared_cap, BATCH_HARD_CAP_ITEMS)
    if len(items) > limit:
        raise RuntimeError(
            f"Refusing parent-route batch: plan has {len(items)} items, limit is {limit}."
        )
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing parent-route batch: plan contains duplicate file IDs.")
    for item in items:
        if str(item.get("route_kind") or "") not in (ROUTE_SOURCE_TO_VAULT, ROUTE_VAULT_CORRECTION):
            raise RuntimeError(
                f"Refusing parent-route batch: unknown route_kind for {item.get('file_id')}."
            )
        if str(item.get("origin_root") or "") not in (ORIGIN_SOURCE, ORIGIN_VAULT):
            raise RuntimeError(
                f"Refusing parent-route batch: unknown origin_root for {item.get('file_id')}."
            )
    approved = _collect_approved(approve_file_ids)
    item_ids = {str(i.get("file_id")) for i in items}
    if approved != item_ids:
        missing = sorted(item_ids - approved)
        unknown = sorted(approved - item_ids)
        raise RuntimeError(
            "Refusing parent-route batch: approvals must name exactly the planned items "
            f"(missing={missing}, unknown={unknown})."
        )
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_parent_batch_sha256(plan) != expected:
        raise RuntimeError(
            "Refusing parent-route batch: --confirm-sha256 does not match the approved plan digest."
        )

    from .artist_rules import load_artist_rules
    from .licensing import resolve_cleared_families

    effective_field_level = bool(field_level_eligibility or plan.get("field_level_eligibility"))
    effective_licensing = bool(plan.get("enforce_licensing"))
    plan_org_policy = normalize_owner_taxonomy_policy(plan.get("owner_taxonomy_policy"))
    if plan_org_policy != POLICY_DEFAULT:
        plan_org_ver = str(plan.get("owner_taxonomy_policy_version") or "")
        if plan_org_ver != OWNER_TAXONOMY_POLICY_VERSION:
            raise RuntimeError(
                f"Refusing parent-route batch: stale/incompatible owner taxonomy policy version "
                f"{plan_org_ver!r} (expected {OWNER_TAXONOMY_POLICY_VERSION!r}); generate a fresh preview."
            )
    artist_rules = load_artist_rules(
        db=db, config=config, active_only=True, seed_defaults=False, ephemeral_defaults=True
    )
    hdrr_policy = hdrr_policy_from_config(config)
    disabled = _disabled_families(config)
    cleared_families: Optional[set] = None
    if effective_licensing:
        with closing(db._get_connection()) as lic_conn:
            cleared_families, _ = resolve_cleared_families(config, conn=lic_conn)
    tracks = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    raw_vault_folders = drive.get_children_folders(str(plan["vault_folder_id"]))
    if raw_vault_folders is None:
        raise RuntimeError(
            "Refusing parent-route batch: Vault folder listing was incomplete/unavailable at execution preflight."
        )
    vault_folders = dict(raw_vault_folders)
    nested_folders, nested_listing_complete = build_nested_folder_map_verified(drive, vault_folders)
    live_folder_ids = {str(fid) for ids in vault_folders.values() for fid in ids}
    for children in nested_folders.values():
        for ids in children.values():
            live_folder_ids.update(str(fid) for fid in ids)
    plan_allowlist = [str(a) for a in (plan.get("allowlist_folder_ids") or []) if str(a)] or None
    for item in items:
        dest_id = str(item.get("destination_parent_id") or "")
        if dest_id not in live_folder_ids:
            raise RuntimeError(
                f"Refusing parent-route batch: destination {dest_id} for "
                f"{item.get('file_id')} no longer exists in the Vault (stale plan)."
            )
        if item.get("owner_taxonomy_applied"):
            parent_fid = str(item.get("destination_parent_folder_id") or "")
            if not parent_fid or not nested_listing_complete.get(parent_fid, False):
                raise RuntimeError(
                    f"Refusing parent-route batch: nested parent folder {parent_fid!r} for "
                    f"{item.get('file_id')} failed completeness verification at execution preflight."
                )
            direct_children_ids = {
                str(cid)
                for cids in (nested_folders.get(parent_fid) or {}).values()
                for cid in cids
            }
            if dest_id not in direct_children_ids or dest_id in (parent_fid, str(plan["vault_folder_id"])):
                raise RuntimeError(
                    f"Refusing parent-route batch: nested destination {dest_id} is not a verified direct "
                    f"child of {parent_fid} under Vault (stale plan)."
                )
            # Live non-trashed folder identity verification when inspect_file is available
            if callable(getattr(drive, "inspect_file", None)):
                try:
                    d_info = drive.inspect_file(dest_id)
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(
                        f"Refusing parent-route batch: could not inspect nested destination {dest_id}: {config.redact(exc)}"
                    ) from exc
                if isinstance(d_info, Mapping) and d_info:
                    if d_info.get("trashed"):
                        raise RuntimeError(
                            f"Refusing parent-route batch: nested destination {dest_id} is trashed."
                        )
                    d_parents = [str(p) for p in (d_info.get("parents") or []) if str(p)]
                    if d_parents and parent_fid not in d_parents:
                        raise RuntimeError(
                            f"Refusing parent-route batch: live parents {d_parents} of destination {dest_id} "
                            f"do not match expected parent {parent_fid}."
                        )
    if manual_snapshot is None:
        manual_snapshot = build_manual_snapshot(
            db,
            sheets=sheets,
            spreadsheet_id=str(getattr(config, "sheet_id", "") or ""),
            file_ids=_pinned_file_ids(plan),
        )

    manifest_id = f"{BATCH_JOURNAL_KIND}_{expected[:12]}"
    existing = db.get_rollback_manifest(manifest_id) or {}
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": BATCH_JOURNAL_KIND,
        "mode": PARENT_ROUTE_BATCH_MODE,
        "contract_version": CONTRACT_VERSION,
        "plan_sha256": expected,
        "scope": str(plan.get("scope") or ""),
        "source_folder_id": plan["source_folder_id"],
        "vault_folder_id": plan["vault_folder_id"],
        "created_utc": existing.get("created_utc") or _utc_iso(),
        "updated_utc": _utc_iso(),
        "status": "in_progress",
        "items": dict(existing.get("items") or {}),
    }
    _write_journal(db, manifest_id, journal, journal_path)

    ancestry_cache: Dict[str, List[str]] = {}
    invocation_counts = {
        "attempted_this_run": 0,
        "moved_this_run": 0,
        "skipped_already_moved": 0,
        "already_correct_this_run": 0,
        "held_or_failed_this_run": 0,
    }
    touched_this_run: List[str] = []
    for item in items:
        fid = str(item["file_id"])
        prior = journal["items"].get(fid) or {}
        if prior.get("state") in _MOVED_STATES:
            invocation_counts["skipped_already_moved"] += 1
            continue
        touched_this_run.append(fid)
        record: Dict[str, Any] = {
            "file_id": fid,
            "name": str(item.get("name") or ""),
            "state": "planned",
            "attempts": 0,
            "route_kind": str(item.get("route_kind") or ""),
            "origin_root": str(item.get("origin_root") or ""),
            "original_parents": list(prior.get("original_parents") or []),
            "source_parent_id": str(item.get("source_parent_id") or ""),
            "destination_parent_id": str(item.get("destination_parent_id") or ""),
            "decision_digest": str(item.get("decision_digest") or ""),
            "detail": "",
        }
        journal["items"][fid] = record

        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            record.update(state="failed", detail=f"pre-flight inspect failed: {config.redact(exc)}")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if info.get("trashed"):
            record.update(state="failed", detail="file is trashed")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        parents = [str(p) for p in (info.get("parents") or []) if str(p)]
        if str(item["destination_parent_id"]) in parents:
            record.update(state="already_correct", detail="file is already at the destination")
            record["local_membership"] = "not_required"
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if len(parents) != 1:
            record.update(state="conflict", detail=f"current parents {parents} are not a single parent")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if str(item["source_parent_id"]) not in parents:
            record.update(
                state="conflict",
                detail=f"current parents {parents} do not include the planned origin parent",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if str(info.get("name") or "") != str(item.get("name") or ""):
            record.update(
                state="stale_plan",
                detail="the file name changed since the plan was approved; re-preview and re-approve",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        lineage = _ancestry(
            drive,
            parents,
            source_folder_id=str(plan["source_folder_id"]),
            vault_folder_id=str(plan["vault_folder_id"]),
            cache=ancestry_cache,
        )
        if str(lineage.get("origin") or "") != str(item.get("origin_root") or ""):
            record.update(
                state="stale_plan",
                detail=(
                    "the live parent chain no longer resolves to "
                    f"{item.get('origin_root')} ({lineage.get('reason') or 'origin_changed'}); "
                    "re-preview and re-approve"
                ),
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if str(item["destination_parent_id"]) in lineage.get("chain", []):
            record.update(
                state="already_correct",
                detail="file is already inside the resolved destination folder tree",
            )
            record["local_membership"] = "not_required"
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        track = tracks.get(fid)
        if track is None:
            record.update(state="stale_plan", detail="track is no longer in the inventory")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        manual_record = snapshot_record(manual_snapshot, fid)
        if not manual_record or str(manual_record.get("status") or "") != "ok":
            record.update(
                state="held_recheck",
                detail=(
                    "manual authority re-read failed: "
                    f"{str((manual_record or {}).get('reason') or 'manual_sheet_unavailable')} "
                    f"{str((manual_record or {}).get('detail') or '')}".strip()
                ),
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        approved_manual = str((item.get("manual") or {}).get("snapshot") or "")
        if approved_manual and approved_manual != str(manual_record.get("snapshot") or ""):
            record.update(
                state="stale_plan",
                detail=(
                    "the Sheet classification changed since the plan was approved; "
                    "re-preview and re-approve"
                ),
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        cands = db.get_candidates(fid)
        routing = assess_route(
            track,
            cands,
            disabled_families=disabled,
            cleared_families=cleared_families,
            artist_rules=artist_rules,
            hdrr_policy=hdrr_policy,
            manual_state=manual_record,
            manual_require_sheet=True,
            research_state=_research_state_and_reason(track)[0],
            research_reason=_research_state_and_reason(track)[1],
            field_level_eligibility=effective_field_level,
            source_folder_id=str(item["source_parent_id"]),
            parents=parents,
            vault_folders=vault_folders,
            allowlist_folder_ids=plan_allowlist,
            nested_folders=nested_folders,
            folder_mapping=plan.get("folder_mapping") or None,
            owner_taxonomy_policy=plan_org_policy,
            vault_listing_complete=True,
            nested_listing_complete=nested_listing_complete,
            vault_folder_id=str(plan["vault_folder_id"]),
        )
        if str(routing["decision_digest"]) != str(item.get("decision_digest") or ""):
            record.update(
                state="stale_plan",
                detail=(
                    "the routing decision changed since the plan was approved; "
                    "re-preview and re-approve"
                ),
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if not routing["execution"]["eligible"]:
            record.update(
                state="held_recheck",
                detail=f"execution re-check failed: {routing['execution']['reason']}",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        live_review = (
            review_state
            if review_state is not None
            else load_review_state(
                review_state_path or resolve_review_state_path(config, db_path=getattr(db, "db_path", None))
            )
        )
        live_scope = library_scope_id(str(plan.get("source_folder_id") or ""), str(plan.get("vault_folder_id") or ""))
        live_ev_digest = compute_evidence_digest(
            proposed_parent=str(routing["parent_route"]["parent"] or ""),
            genre_confidence=str((routing.get("metadata") or {}).get("genre_confidence") or ""),
            genre_source_families=(routing.get("metadata") or {}).get("genre_families") or [],
            genre_evidence_kind=str((routing.get("metadata") or {}).get("genre_evidence_kind") or ""),
            identity_status=str((routing.get("identity") or {}).get("status") or ""),
            candidates=cands,
        )
        live_dest_key = str((routing.get("destination") or {}).get("parent_folder_key") or "")
        live_dest_path = f"Vault/{live_dest_key}/" if live_dest_key else ""
        blocked_rej, rej_rec = is_proposal_rejected(
            live_review,
            live_scope,
            file_id=fid,
            proposed_parent=str(routing["parent_route"]["parent"] or ""),
            destination_parent_id=str(item.get("destination_parent_id") or ""),
            destination_path=live_dest_path,
            route_kind=str(item.get("route_kind") or ""),
            origin_parent_id=str(item.get("source_parent_id") or ""),
            content_version=str(routing.get("version") or ""),
            decision_digest=str(routing.get("decision_digest") or ""),
            evidence_digest=live_ev_digest,
            manual_snapshot=str((routing.get("manual") or {}).get("snapshot") or ""),
        )
        if blocked_rej:
            record.update(
                state="held_recheck",
                detail=(
                    f"blocked_by_operator_review_rejection: parent '{routing['parent_route']['parent']}' "
                    f"was rejected ({str((rej_rec or {}).get('rejection_category') or 'rejected')})"
                ),
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        record["original_parents"] = parents
        record["state"] = "in_progress"
        record["attempts"] = 1
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

        invocation_counts["attempted_this_run"] += 1
        try:
            drive.move_file(
                fid,
                str(item["destination_parent_id"]),
                str(item["source_parent_id"]),
                allow_live_writes=True,
            )
        except Exception as exc:
            # One attempt only: reconcile what the server actually holds, never repeat the PATCH.
            reconciled = _readback_state(drive, item)
            if reconciled == "already_correct":
                record.update(state="moved", detail=f"reconciled after transport error: {exc}")
            elif reconciled == "failed":
                record.update(state="failed", detail=f"file is no longer usable: {exc}")
            elif reconciled == "conflict":
                record.update(state="conflict", detail=f"file no longer under the planned origin: {exc}")
            else:
                record.update(
                    state="unknown_needs_reconcile",
                    detail=f"transport error, not retried: {config.redact(exc)}",
                )
            if record["state"] in _MOVED_STATES and record.get("local_membership") != "updated":
                _finalize_local_membership(
                    db,
                    config,
                    journal,
                    manifest_id,
                    journal_path,
                    record,
                    item,
                    name=str(item.get("name") or ""),
                )
                if record.get("local_membership") == "failed":
                    record["needs_local_repair"] = True
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        try:
            after = drive.inspect_file(fid)
        except Exception as exc:
            record.update(
                state="unknown_needs_reconcile",
                detail=f"readback failed: {config.redact(exc)}",
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        after_parents = [str(p) for p in (after.get("parents") or [])]
        if (
            str(item["destination_parent_id"]) in after_parents
            and str(item["source_parent_id"]) not in after_parents
            and str(after.get("id") or fid) == fid
            and str(after.get("name") or "") == str(item.get("name") or "")
            and not after.get("trashed")
        ):
            record.update(state="moved", detail="verified by readback")
            if record.get("local_membership") != "updated":
                _finalize_local_membership(
                    db,
                    config,
                    journal,
                    manifest_id,
                    journal_path,
                    record,
                    item,
                    name=str(item.get("name") or ""),
                )
                if record.get("local_membership") == "failed":
                    record["needs_local_repair"] = True
        else:
            record.update(
                state="unknown_needs_reconcile",
                detail="readback did not confirm the exact destination parent",
            )
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

    counts = {
        "moved": 0,
        "already_correct": 0,
        "conflict": 0,
        "failed": 0,
        "stale_plan": 0,
        "held_recheck": 0,
        "unknown_needs_reconcile": 0,
    }
    for rec in journal["items"].values():
        state = str(rec.get("state") or "")
        if state in counts:
            counts[state] += 1
    unresolved = (
        counts["conflict"]
        + counts["failed"]
        + counts["stale_plan"]
        + counts["held_recheck"]
        + counts["unknown_needs_reconcile"]
    )
    if counts["moved"] and unresolved:
        status = "partial"
    elif counts["moved"]:
        status = "applied"
    elif unresolved:
        status = "failed"
    else:
        status = "noop"
    journal["status"] = status
    journal["counts"] = counts
    journal["updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_path)
    for fid in touched_this_run:
        st = str((journal["items"].get(fid) or {}).get("state") or "")
        if st == "moved":
            invocation_counts["moved_this_run"] += 1
        elif st == "already_correct":
            invocation_counts["already_correct_this_run"] += 1
        elif st in ("conflict", "failed", "stale_plan", "held_recheck", "unknown_needs_reconcile"):
            invocation_counts["held_or_failed_this_run"] += 1

    moved_records = [rec for fid, rec in journal["items"].items() if rec.get("state") == "moved"]
    return {
        "manifest_id": manifest_id,
        "status": status,
        "plan_sha256": expected,
        "counts": counts,
        "historical_cumulative_counts": dict(counts),
        "invocation_counts": invocation_counts,
        "needs_local_repair": sorted(
            str(rec.get("file_id")) for rec in moved_records if rec.get("needs_local_repair")
        ),
        "items": [
            journal["items"][str(i["file_id"])]
            for i in items
            if str(i["file_id"]) in journal["items"]
        ],
    }


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


def build_batch_rollback_plan(db: Database, manifest_id: str) -> Dict[str, Any]:
    """Build a reviewed rollback plan from a batch journal, including internal Vault moves.

    Only files the journal verified as ``moved`` are included. The original parent comes from the
    journal's verified pre-move read; a file that started with several parents is skipped rather
    than guessed at. ``restore_kind`` tells the executor whether restoring means "back to the source
    root" (local source membership) or "back to the original Vault folder" (local destination
    membership), so an internal Vault move is never relabelled as a source track.
    """
    journal = db.get_rollback_manifest(str(manifest_id or "")) or {}
    if not journal or journal.get("kind") != BATCH_JOURNAL_KIND:
        raise RuntimeError(f"No parent-route batch journal named '{manifest_id}'.")
    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for fid, record in (journal.get("items") or {}).items():
        state = str((record or {}).get("state") or "")
        if state not in _MOVED_STATES:
            skipped.append({"file_id": str(fid), "reason": f"journal_state_{state or 'unknown'}"})
            continue
        originals = list((record or {}).get("original_parents") or [])
        if len(originals) != 1:
            skipped.append(
                {
                    "file_id": str(fid),
                    "reason": "original_parents_not_unique",
                    "original_parents": originals,
                }
            )
            continue
        route_kind = str((record or {}).get("route_kind") or "")
        items.append(
            {
                "file_id": str(fid),
                "current_parent_id": str((record or {}).get("destination_parent_id") or ""),
                "original_parent_id": str(originals[0]),
                "route_kind": route_kind,
                "restore_kind": "vault_parent" if route_kind == ROUTE_VAULT_CORRECTION else "source_parent",
            }
        )
    plan: Dict[str, Any] = {
        "plan_version": BATCH_PLAN_VERSION,
        "mode": PARENT_ROUTE_BATCH_ROLLBACK_MODE,
        "created_utc": _utc_iso(),
        "source_journal": str(manifest_id),
        "move_plan_sha256": str(journal.get("plan_sha256") or ""),
        "items": items,
        "skipped": skipped,
    }
    plan["plan_sha256"] = compute_rollback_sha256(plan)
    return plan


def _finalize_rollback_membership(
    db: Database,
    config: Config,
    journal: Dict[str, Any],
    manifest_id: str,
    journal_path: Optional[Path],
    record: Dict[str, Any],
    item: Mapping[str, Any],
    *,
    name: str = "",
) -> None:
    """Commit a verified rollback locally, keeping an internal Vault file inside the Vault."""
    fid = str(item.get("file_id") or record.get("file_id") or "")
    original_parent = str(item.get("original_parent_id") or "")
    record["local_membership"] = "pending"
    record["local_membership_updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_path)
    try:
        if str(item.get("restore_kind") or "") == "vault_parent":
            # Back into a Vault folder: destination membership at the original parent, not a
            # source membership.
            result = db.mark_track_moved(
                fid,
                source_root_id=config.source_folder_id,
                vault_root_id=config.vault_folder_id,
                destination_parent_id=original_parent,
                name=name,
            )
        else:
            result = db.mark_track_restored(
                fid,
                source_root_id=config.source_folder_id,
                vault_root_id=config.vault_folder_id,
                original_parent_id=original_parent,
                name=name,
            )
        record["local_membership"] = "updated"
        record["local_membership_detail"] = result
    except Exception as exc:
        record["local_membership"] = "failed"
        record["local_membership_error"] = config.redact(exc)
        record["needs_local_repair"] = True
    record["local_membership_updated_utc"] = _utc_iso()


def execute_batch_rollback_plan(
    config: Config,
    db: Database,
    drive: Any,
    rollback_plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    journal_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Move approved batch files back to their journal-verified original parents.

    A separate plan with its own digest. One attempt per file, no deletion, and an item whose live
    parents no longer match the journal is skipped rather than forced.
    """
    if not isinstance(rollback_plan, dict) or rollback_plan.get("mode") != PARENT_ROUTE_BATCH_ROLLBACK_MODE:
        raise RuntimeError(
            "Refusing batch rollback: plan mode is not a drive_parent_route_batch_rollback."
        )
    items = list(rollback_plan.get("items") or [])
    if not items:
        raise RuntimeError("Refusing batch rollback: plan has no items.")
    if len({str(i.get("file_id")) for i in items}) != len(items):
        raise RuntimeError("Refusing batch rollback: plan contains duplicate file IDs.")
    expected = str(rollback_plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_rollback_sha256(rollback_plan) != expected:
        raise RuntimeError(
            "Refusing batch rollback: --confirm-sha256 does not match the approved rollback digest."
        )
    for item in items:
        if str(item.get("restore_kind") or "") not in ("vault_parent", "source_parent"):
            raise RuntimeError(
                f"Refusing batch rollback: unknown restore_kind for {item.get('file_id')}."
            )

    manifest_id = f"{BATCH_ROLLBACK_JOURNAL_KIND}_{expected[:12]}"
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": BATCH_ROLLBACK_JOURNAL_KIND,
        "mode": PARENT_ROUTE_BATCH_ROLLBACK_MODE,
        "plan_sha256": expected,
        "source_journal": str(rollback_plan.get("source_journal") or ""),
        "created_utc": _utc_iso(),
        "updated_utc": _utc_iso(),
        "status": "in_progress",
        "items": {},
    }
    _write_journal(db, manifest_id, journal, journal_path)

    for item in items:
        fid = str(item["file_id"])
        current_parent = str(item.get("current_parent_id") or "")
        original_parent = str(item.get("original_parent_id") or "")
        record: Dict[str, Any] = {
            "file_id": fid,
            "state": "planned",
            "attempts": 0,
            "route_kind": str(item.get("route_kind") or ""),
            "original_parent_id": original_parent,
            "destination_parent_id": current_parent,
            "source_parent_id": current_parent,
            "detail": "",
        }
        journal["items"][fid] = record
        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            record.update(state="failed", detail=f"inspect failed: {config.redact(exc)}")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if info.get("trashed"):
            record.update(state="failed", detail="file is trashed")
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        parents = [str(p) for p in (info.get("parents") or [])]
        name = str(info.get("name") or "")
        if original_parent in parents:
            record.update(state="already_correct", detail="file is already back at the original parent")
            _finalize_rollback_membership(
                db, config, journal, manifest_id, journal_path, record, item, name=name
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        if current_parent not in parents:
            record.update(
                state="skipped_current_state_changed", detail=f"current parents {parents}"
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue

        record["state"] = "in_progress"
        record["attempts"] = 1
        record["original_parents"] = parents
        _write_journal(db, manifest_id, journal, journal_path)
        try:
            drive.move_file(fid, original_parent, current_parent, allow_live_writes=True)
        except Exception as exc:
            reconciled = _readback_state(drive, item)
            if reconciled == "already_correct":
                record.update(state="restored", detail=f"reconciled after transport error: {exc}")
            elif reconciled == "failed":
                record.update(state="failed", detail=f"file is no longer usable: {exc}")
            elif reconciled == "conflict":
                record.update(
                    state="skipped_current_state_changed",
                    detail=f"file no longer at the recorded destination: {exc}",
                )
            else:
                record.update(
                    state="unknown_needs_reconcile",
                    detail=f"transport error, not retried: {config.redact(exc)}",
                )
            if record["state"] in _MOVED_STATES and record.get("local_membership") != "updated":
                _finalize_rollback_membership(
                    db, config, journal, manifest_id, journal_path, record, item, name=name
                )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        try:
            after = drive.inspect_file(fid)
        except Exception as exc:
            record.update(
                state="unknown_needs_reconcile", detail=f"readback failed: {config.redact(exc)}"
            )
            _write_journal(db, manifest_id, journal, journal_path)
            continue
        after_parents = [str(p) for p in (after.get("parents") or [])]
        if (
            original_parent in after_parents
            and current_parent not in after_parents
            and str(after.get("id") or fid) == fid
            and not after.get("trashed")
        ):
            record.update(state="restored", detail="verified by readback")
            _finalize_rollback_membership(
                db, config, journal, manifest_id, journal_path, record, item, name=name
            )
        else:
            record.update(
                state="unknown_needs_reconcile", detail="readback did not confirm the original parent"
            )
        record["updated_utc"] = _utc_iso()
        _write_journal(db, manifest_id, journal, journal_path)

    counts = {
        "restored": 0,
        "already_correct": 0,
        "skipped_current_state_changed": 0,
        "failed": 0,
        "unknown_needs_reconcile": 0,
    }
    for rec in journal["items"].values():
        state = str(rec.get("state") or "")
        if state in counts:
            counts[state] += 1
    if counts["restored"] and (
        counts["failed"] or counts["unknown_needs_reconcile"] or counts["skipped_current_state_changed"]
    ):
        status = "partial"
    elif counts["restored"]:
        status = "applied"
    elif counts["failed"] or counts["unknown_needs_reconcile"] or counts["skipped_current_state_changed"]:
        status = "failed"
    else:
        status = "noop"
    journal["status"] = status
    journal["counts"] = counts
    journal["updated_utc"] = _utc_iso()
    _write_journal(db, manifest_id, journal, journal_path)
    return {
        "manifest_id": manifest_id,
        "status": status,
        "plan_sha256": expected,
        "counts": counts,
        "items": list(journal["items"].values()),
    }
