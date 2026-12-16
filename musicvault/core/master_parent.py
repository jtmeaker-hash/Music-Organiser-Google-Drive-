"""v2.2.3 master bulk parent organisation: whole library, one approval, internal batches.

The operator-facing limitation removed here is *not* the 25-file execution bound. That bound is a
safety property and stays. What changes is the approval unit: previously the operator had to build,
approve and execute a new 25-file batch over and over, so a 1,303-hold library could never be
organised in one workflow. Now:

* one read-only plan evaluates the complete in-scope library (Source **and** existing Vault);
* every proposed destination is listed before approval;
* the approval is bound to the immutable plan digest and the exact file IDs;
* execution runs automatically in internal batches of at most 25 files;
* each file is revalidated immediately before its single mutation by the shared, already-verified
  batch executor, which journals before the attempt and verifies the destination by read-back;
* a missing canonical destination folder is an explicit, separately approved creation that is
  verified by read-back before the associated movements are re-planned and executed;
* an interrupted run resumes at the first untouched file and never replays an unknown outcome.

No new move engine is introduced: every mutation goes through
:func:`musicvault.core.parent_route_batch.execute_parent_route_batch_plan`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..config import Config
from ..db import Database
from .acoustic_retirement import ACOUSTIC_RETIREMENT_VERSION
from .drive_moves import compute_rollback_sha256
from .master_plan import (
    DEFAULT_BATCH_SIZE,
    FAILED_STATES,
    MASTER_PARENT_JOURNAL_KIND,
    MASTER_PARENT_ROLLBACK_KIND,
    MasterProgress,
    SUCCESS_STATES,
    UNSAFE_STATES,
    canonical_digest,
    chunked,
    item_records,
    journal_is_actively_running,
    journal_status_for_counts,
    load_journal,
    master_execution_lock,
    master_manifest_id,
    merge_item_states,
    refused_duplicate,
    save_journal,
    select_resumable,
    summarize_items,
    totals_from_journal,
    utc_iso,
)
from .parent_route_batch import (
    BATCH_EXECUTION_MODE,
    BATCH_HARD_CAP_ITEMS,
    BATCH_JOURNAL_KIND,
    MASTER_EXECUTION_MODE,
    PARENT_ROUTE_BATCH_MODE,
    ROUTE_SOURCE_TO_VAULT,
    ROUTE_VAULT_CORRECTION,
    build_batch_rollback_plan,
    build_parent_route_batch_plan,
    compute_parent_batch_sha256,
    execute_batch_rollback_plan,
    execute_parent_route_batch_plan,
)
from .vault_folders import (
    execute_folder_creation,
    folder_key as canonical_folder_key,
    plan_folder_creation,
)

MASTER_PARENT_PLAN_VERSION = 1
MASTER_MODES = ("pilot", "custom", "all")
PILOT_ITEMS = 10
MASTER_SUMMARY_LIMIT = 200


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_mode(mode: str, limit: Optional[int]) -> int:
    value = str(mode or "pilot").strip().lower()
    if value not in MASTER_MODES:
        raise ValueError(f"master parent mode must be one of {', '.join(MASTER_MODES)}")
    if value == "all":
        return 0
    if value == "pilot":
        return int(limit or PILOT_ITEMS)
    if limit is None:
        raise ValueError("master parent mode 'custom' requires an explicit limit")
    return int(limit)


def build_master_parent_plan(
    config: Config,
    db: Database,
    drive: Any,
    *,
    mode: str = "pilot",
    limit: Optional[int] = None,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    allowlist_folder_ids: Optional[Sequence[str]] = None,
    folder_mapping: Optional[Mapping[str, Any]] = None,
    field_level: bool = True,
    enforce_licensing: bool = False,
    review_state: Optional[Mapping[str, Any]] = None,
    review_state_path: Optional[Path] = None,
    owner_taxonomy_policy: Optional[str] = None,
    progress_callback: Optional[Any] = None,
) -> Dict[str, Any]:
    """Read-only master plan over the complete in-scope library. Never moves anything."""
    max_items = _norm_mode(mode, limit)
    plan = build_parent_route_batch_plan(
        config,
        db,
        drive,
        scope=scope,
        file_ids=file_ids,
        max_items=max_items,
        manual_snapshot=manual_snapshot,
        allowlist_folder_ids=allowlist_folder_ids,
        folder_mapping=folder_mapping,
        master=True,
        field_level_eligibility=bool(field_level),
        enforce_licensing=bool(enforce_licensing),
        review_state=review_state,
        review_state_path=review_state_path,
        owner_taxonomy_policy=owner_taxonomy_policy,
        progress_callback=progress_callback,
    )
    plan["master_plan_version"] = MASTER_PARENT_PLAN_VERSION
    plan["master_mode"] = str(mode).strip().lower()
    plan["execution_mode"] = MASTER_EXECUTION_MODE
    plan["safety"]["operator_approval"] = (
        "one approval for the whole master plan; internal batches are automatic and never widen it"
    )
    plan["safety"]["internal_batch_items"] = BATCH_HARD_CAP_ITEMS
    plan["safety"]["resume"] = "terminal items are skipped; unknown outcomes are reconciled, not retried"
    plan["safety"]["missing_folders"] = (
        "listed in proposed_folders; created only when their exact folder_key is approved"
    )
    plan["plan_sha256"] = compute_parent_batch_sha256(plan)
    return plan


def _validate_master_plan(plan: Mapping[str, Any], confirm_sha256: str) -> List[Dict[str, Any]]:
    if not isinstance(plan, Mapping):
        raise RuntimeError("Refusing master parent execution: plan must be a parsed JSON object.")
    if str(plan.get("mode") or "") != PARENT_ROUTE_BATCH_MODE:
        raise RuntimeError("Refusing master parent execution: plan mode is not a parent-route plan.")
    if str(plan.get("execution_mode") or "") != MASTER_EXECUTION_MODE:
        raise RuntimeError(
            "Refusing master parent execution: this is not a master plan. Use the bounded batch "
            "executor for a single 25-file plan."
        )
    expected = str(plan.get("plan_sha256") or "").strip()
    given = str(confirm_sha256 or "").strip()
    if not expected or given != expected or compute_parent_batch_sha256(plan) != expected:
        raise RuntimeError(
            "Refusing master parent execution: --confirm-sha256 does not match the approved master digest."
        )
    if plan.get("move_authorized") is not False or plan.get("executable") is not False:
        raise RuntimeError(
            "Refusing master parent execution: a plan must carry move_authorized=False and executable=False."
        )
    if plan.get("acoustic_retired") is not True or str(plan.get("acoustic_retirement_version") or "") != ACOUSTIC_RETIREMENT_VERSION:
        raise RuntimeError(
            "Refusing master parent execution: historical/superseded plan refused; acoustic evidence "
            f"is retired ({ACOUSTIC_RETIREMENT_VERSION}). Generate a fresh preview and approve its new digest."
        )
    items = [dict(item) for item in (plan.get("items") or [])]
    if not items and not (plan.get("folder_proposals") or []):
        raise RuntimeError("Refusing master parent execution: plan has no executable items.")
    ids = [str(item.get("file_id") or "") for item in items]
    if any(not fid for fid in ids) or len(set(ids)) != len(ids):
        raise RuntimeError("Refusing master parent execution: plan contains blank or duplicate file IDs.")
    for item in items:
        if str(item.get("route_kind") or "") not in (ROUTE_SOURCE_TO_VAULT, ROUTE_VAULT_CORRECTION):
            raise RuntimeError(
                f"Refusing master parent execution: unknown route_kind for {item.get('file_id')}."
            )
    return items


def _approval_ids(
    plan: Mapping[str, Any],
    approve_file_ids: Optional[Sequence[str]],
    items: Sequence[Mapping[str, Any]],
) -> List[str]:
    planned = [str(i.get("file_id") or "") for i in items]
    if approve_file_ids is None:
        return planned
    approved = {str(f).strip() for f in approve_file_ids if str(f).strip()}
    # Folder-only IDs are legitimate approvals for the creation step, not for a move.
    folder_only = {
        str(p.get("file_id") or "")
        for p in (plan.get("folder_proposals") or [])
        if str(p.get("file_id") or "")
    }
    missing = sorted(set(planned) - approved)
    unknown = sorted(approved - set(planned) - folder_only)
    if missing or unknown:
        raise RuntimeError(
            "Refusing master parent execution: approvals must name exactly the approved move items "
            f"(missing={missing[:10]}, unknown={unknown[:10]})."
        )
    return planned


def _batch_plan(plan: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    sub: Dict[str, Any] = {
        "plan_version": int(plan.get("plan_version") or 0),
        "mode": PARENT_ROUTE_BATCH_MODE,
        "contract_version": str(plan.get("contract_version") or ""),
        "created_utc": _utc_iso(),
        "scope": str(plan.get("scope") or "all"),
        "source_folder_id": str(plan.get("source_folder_id") or ""),
        "vault_folder_id": str(plan.get("vault_folder_id") or ""),
        "max_items": max(1, len(items)),
        "allowlist_folder_ids": list(plan.get("allowlist_folder_ids") or []),
        "folder_mapping": plan.get("folder_mapping") or {},
        "move_authorized": False,
        "executable": False,
        "items": [dict(item) for item in items],
        "execution_mode": BATCH_EXECUTION_MODE,
        "field_level_eligibility": bool(plan.get("field_level_eligibility")),
        "enforce_licensing": bool(plan.get("enforce_licensing")),
        "acoustic_retired": True,
        "acoustic_retirement_version": ACOUSTIC_RETIREMENT_VERSION,
        "owner_taxonomy_policy": str(plan.get("owner_taxonomy_policy") or "default"),
        "owner_taxonomy_policy_version": str(plan.get("owner_taxonomy_policy_version") or ""),
    }
    sub["plan_sha256"] = compute_parent_batch_sha256(sub)
    return sub


def _snapshot_for_batch(
    config: Config,
    db: Database,
    sheets: Any,
    manual_snapshot: Optional[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    if manual_snapshot is not None:
        return manual_snapshot
    if sheets is None:
        return None
    from .manual_state import build_manual_snapshot

    return build_manual_snapshot(
        db,
        sheets=sheets,
        spreadsheet_id=str(getattr(config, "sheet_id", "") or ""),
        file_ids=[str(i.get("file_id") or "") for i in items],
    )


def _progress_activity(result_counts: Mapping[str, int]) -> Dict[str, int]:
    return {
        "moved": int(result_counts.get("moved", 0) or 0),
        "held": int(
            sum(
                result_counts.get(state, 0) or 0
                for state in ("held_recheck", "stale_plan", "conflict")
            )
        ),
        "failed": int(result_counts.get("failed", 0) or 0),
        "skipped": int(result_counts.get("already_correct", 0) or 0),
    }


def _run_batches(
    config: Config,
    db: Database,
    drive: Any,
    plan: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    *,
    journal: Dict[str, Any],
    manifest_id: str,
    journal_path: Optional[Path],
    batch_size: int,
    sheets: Any,
    manual_snapshot: Optional[Mapping[str, Any]],
    progress: MasterProgress,
    progress_callback: Any = None,
    review_state: Optional[Mapping[str, Any]] = None,
    review_state_path: Optional[Path] = None,
    cancel_check: Any = None,
) -> bool:
    pending = list(items)
    batch_index = len(journal.get("batches") or [])
    cancelled = False
    for chunk in chunked(pending, max(1, min(int(batch_size), BATCH_HARD_CAP_ITEMS))):
        if cancel_check is not None and cancel_check():
            cancelled = True
            break
        batch_index += 1
        progress.begin_batch(batch_index)
        sub_plan = _batch_plan(plan, chunk)
        snapshot = _snapshot_for_batch(config, db, sheets, manual_snapshot, chunk)
        progress.begin_item(", ".join(str(i.get("name") or i.get("file_id")) for i in chunk[:3]))
        if progress_callback:
            progress_callback(progress.snapshot())
        try:
            result = execute_parent_route_batch_plan(
                config,
                db,
                drive,
                sub_plan,
                sub_plan["plan_sha256"],
                approve_file_ids=[str(i.get("file_id") or "") for i in chunk],
                journal_path=journal_path,
                sheets=sheets,
                manual_snapshot=snapshot,
                field_level_eligibility=bool(plan.get("field_level_eligibility")),
                review_state=review_state,
                review_state_path=review_state_path,
            )
        except Exception as exc:  # a refused batch must not abort the remaining approved batches
            detail = config.redact(exc)
            merge_item_states(
                journal,
                [
                    {
                        "file_id": str(item.get("file_id") or ""),
                        "name": str(item.get("name") or ""),
                        "state": "held_recheck",
                        "detail": f"batch refused before mutation: {detail}",
                    }
                    for item in chunk
                ],
            )
            journal.setdefault("batches", []).append(
                {
                    "index": batch_index,
                    "status": "refused",
                    "plan_sha256": sub_plan["plan_sha256"],
                    "manifest_id": "",
                    "detail": detail,
                    "counts": {},
                    "file_ids": [str(i.get("file_id") or "") for i in chunk],
                }
            )
            for _ in chunk:
                progress.record("held")
            journal["progress"] = progress.snapshot()
            save_journal(db, manifest_id, journal, journal_path)
            continue

        merge_item_states(journal, result.get("items") or [])
        counts = dict(result.get("counts") or {})
        journal.setdefault("batches", []).append(
            {
                "index": batch_index,
                "status": str(result.get("status") or ""),
                "plan_sha256": sub_plan["plan_sha256"],
                "manifest_id": str(result.get("manifest_id") or ""),
                "counts": counts,
                "file_ids": [str(i.get("file_id") or "") for i in chunk],
            }
        )
        activity = _progress_activity(counts)
        for name, number in activity.items():
            for _ in range(number):
                progress.record(name)
        journal["progress"] = progress.snapshot()
        save_journal(db, manifest_id, journal, journal_path)
        if progress_callback:
            progress_callback(progress.snapshot())

    if not cancelled and progress.completed < len(items):
        for _ in range(len(items) - progress.completed):
            progress.record("skipped")
    return cancelled


def _provision_folders(
    config: Config,
    db: Database,
    drive: Any,
    plan: Mapping[str, Any],
    approved_keys: Sequence[str],
    *,
    journal: Dict[str, Any],
    journal_path: Optional[Path],
) -> Dict[str, Any]:
    """Create exactly the approved canonical folders, verify read-back, then return follow-up IDs."""
    from .vault_folders import STATUS_CREATE

    wanted = {str(k).strip() for k in approved_keys if str(k).strip()}
    proposals = [
        p
        for p in (plan.get("folder_proposals") or [])
        if str(p.get("folder_key") or "") in wanted
    ]
    if not proposals:
        return {"status": "refused", "reason": "no proposed folder matches the approved keys"}
    records = [
        {
            "file_id": str(p.get("file_id") or ""),
            "parent": str(p.get("parent_genre") or p.get("parent") or ""),
            "accepted_parent": str(p.get("parent_genre") or p.get("parent") or ""),
            "subgenre": "",
        }
        for p in proposals
    ]
    folder_plan = plan_folder_creation(
        vault_folder_id=str(plan.get("vault_folder_id") or config.vault_folder_id),
        records=records,
        existing_folders=drive.get_children_folders(str(plan.get("vault_folder_id") or config.vault_folder_id))
        or {},
        recorded=db.get_vault_folder_creations(
            str(plan.get("vault_folder_id") or config.vault_folder_id)
        ),
        folder_mapping=plan.get("folder_mapping") or None,
    )
    create_keys = [
        str(item.get("folder_key") or "")
        for item in folder_plan.get("items") or []
        if item.get("status") == STATUS_CREATE
    ]
    if sorted(set(create_keys)) != sorted(wanted):
        return {
            "status": "refused",
            "reason": (
                "the approved folder keys no longer match the canonical folder plan "
                f"(approved={sorted(wanted)}, planned={sorted(set(create_keys))})"
            ),
        }
    folder_journal = None
    if journal_path is not None:
        folder_journal = Path(str(journal_path) + ".folders.jsonl")
    result = execute_folder_creation(
        config,
        db,
        folder_plan,
        drive,
        approval_hash=str(folder_plan.get("preview_hash") or ""),
        journal_path=folder_journal,
        approve_folder_keys=sorted(wanted),
        max_folders=len(wanted),
    )
    journal.setdefault("folder_creation", {}).update(
        {
            "approved_keys": sorted(wanted),
            "status": str(result.get("status") or ""),
            "result": result,
            "file_ids": sorted(str(p.get("file_id") or "") for p in proposals),
            "utc": _utc_iso(),
        }
    )
    if str(result.get("status") or "") not in ("completed", "partial", "noop"):
        return {"status": "refused", "reason": "folder creation did not verify", "result": result}
    # Independent read-back: the engine only continues when the live Vault now contains each
    # approved canonical folder exactly once. The executor already verified each creation; this is a
    # second, caller-side check that also covers folders that already existed.
    verified: Dict[str, str] = {}
    try:
        live = drive.get_children_folders(
            str(plan.get("vault_folder_id") or config.vault_folder_id)
        ) or {}
    except Exception as exc:
        return {
            "status": "unverified",
            "reason": f"post-creation Vault read-back failed: {config.redact(exc)}",
            "result": result,
        }
    vault_root = str(plan.get("vault_folder_id") or config.vault_folder_id)
    for name, ids in live.items():
        key = canonical_folder_key(vault_root, str(name or ""))
        matches = [str(i) for i in (ids or []) if str(i)]
        if key in wanted and len(matches) == 1:
            verified[key] = matches[0]
    missing = sorted(wanted - set(verified))
    if missing:
        return {
            "status": "unverified",
            "reason": "folder read-back did not confirm every approved folder",
            "missing": missing,
            "verified": sorted(verified),
            "result": result,
        }
    return {
        "status": "created",
        "folder_keys": sorted(wanted),
        "folder_ids": verified,
        "file_ids": sorted({str(p.get("file_id") or "") for p in proposals}),
        "result": result,
    }


def execute_master_parent_plan(
    config: Config,
    db: Database,
    drive: Any,
    plan: Dict[str, Any],
    confirm_sha256: str,
    *,
    approve_file_ids: Optional[Sequence[str]] = None,
    approve_folder_keys: Optional[Sequence[str]] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    journal_path: Optional[Path] = None,
    sheets: Any = None,
    manual_snapshot: Optional[Mapping[str, Any]] = None,
    use_database_lock: bool = True,
    progress_callback: Any = None,
    review_state: Optional[Mapping[str, Any]] = None,
    review_state_path: Optional[Path] = None,
    cancel_check: Any = None,
) -> Dict[str, Any]:
    """Execute the approved master plan in automatic internal batches, resumably."""
    items = _validate_master_plan(plan, confirm_sha256)
    planned_ids = _approval_ids(plan, approve_file_ids, items)
    plan_sha = str(plan["plan_sha256"])
    manifest_id = master_manifest_id(MASTER_PARENT_JOURNAL_KIND, plan_sha)
    previous = load_journal(db, manifest_id)
    refusal = refused_duplicate(previous, plan_sha256=plan_sha)
    if refusal:
        raise RuntimeError(refusal)

    if use_database_lock:
        with master_execution_lock(config, journal=previous, db=db):
            return _execute_locked(
                config,
                db,
                drive,
                plan,
                items,
                planned_ids,
                manifest_id,
                previous,
                batch_size=batch_size,
                journal_path=journal_path,
                sheets=sheets,
                manual_snapshot=manual_snapshot,
                approve_folder_keys=approve_folder_keys,
                progress_callback=progress_callback,
                review_state=review_state,
                review_state_path=review_state_path,
                cancel_check=cancel_check,
            )
    return _execute_locked(
        config,
        db,
        drive,
        plan,
        items,
        planned_ids,
        manifest_id,
        previous,
        batch_size=batch_size,
        journal_path=journal_path,
        sheets=sheets,
        manual_snapshot=manual_snapshot,
        approve_folder_keys=approve_folder_keys,
        progress_callback=progress_callback,
        review_state=review_state,
        review_state_path=review_state_path,
        cancel_check=cancel_check,
    )


def _execute_locked(
    config: Config,
    db: Database,
    drive: Any,
    plan: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    planned_ids: Sequence[str],
    manifest_id: str,
    previous: Mapping[str, Any],
    *,
    batch_size: int,
    journal_path: Optional[Path],
    sheets: Any,
    manual_snapshot: Optional[Mapping[str, Any]],
    approve_folder_keys: Optional[Sequence[str]],
    progress_callback: Any,
    review_state: Optional[Mapping[str, Any]] = None,
    review_state_path: Optional[Path] = None,
    cancel_check: Any = None,
) -> Dict[str, Any]:
    plan_sha = str(plan["plan_sha256"])
    journal: Dict[str, Any] = {
        "manifest_id": manifest_id,
        "kind": MASTER_PARENT_JOURNAL_KIND,
        "mode": PARENT_ROUTE_BATCH_MODE,
        "execution_mode": MASTER_EXECUTION_MODE,
        "master_mode": str(plan.get("master_mode") or ""),
        "contract_version": str(plan.get("contract_version") or ""),
        "plan_sha256": plan_sha,
        "scope": str(plan.get("scope") or "all"),
        "source_folder_id": str(plan.get("source_folder_id") or ""),
        "vault_folder_id": str(plan.get("vault_folder_id") or ""),
        "field_level_eligibility": bool(plan.get("field_level_eligibility")),
        "created_utc": str(previous.get("created_utc") or _utc_iso()),
        "status": "in_progress",
        "approved_file_ids": list(planned_ids),
        "plan_items": [
            {
                "file_id": str(item.get("file_id") or ""),
                "name": str(item.get("name") or ""),
                "route_kind": str(item.get("route_kind") or ""),
                "destination_parent_id": str(item.get("destination_parent_id") or ""),
                "parent_genre": str(item.get("parent_genre") or ""),
            }
            for item in items
        ],
        "items": dict(previous.get("items") or {}),
        "batches": list(previous.get("batches") or []),
        "folder_creation": dict(previous.get("folder_creation") or {}),
        "resumed": bool(previous),
    }
    progress = MasterProgress(
        total=len(items),
        operation="master parent organisation",
        batch_size=max(1, min(int(batch_size), BATCH_HARD_CAP_ITEMS)),
        started_utc=str((previous.get("progress") or {}).get("started_utc") or ""),
    )
    prior_counts = summarize_items(previous) if previous else {}
    progress.moved = sum(prior_counts.get(s, 0) for s in SUCCESS_STATES)
    progress.failed = sum(prior_counts.get(s, 0) for s in FAILED_STATES)
    progress.held = sum(prior_counts.get(s, 0) for s in UNSAFE_STATES if s != "in_progress")
    progress.skipped = int(prior_counts.get("already_correct", 0) or 0)
    progress.completed = progress.moved + progress.failed + progress.held + progress.skipped
    progress.resume_available = bool(previous)
    journal["progress"] = progress.snapshot()
    save_journal(db, manifest_id, journal, journal_path)

    folder_report: Dict[str, Any] = {"status": "not_requested"}
    pending_items = list(items)
    if plan.get("proposed_folders"):
        if not approve_folder_keys:
            folder_report = {
                "status": "awaiting_explicit_approval",
                "proposed": [str(p.get("folder_key") or "") for p in plan.get("proposed_folders") or []],
                "detail": (
                    "missing destination folders are listed but not created without their exact "
                    "folder_key approval; their files stay pending"
                ),
            }
        else:
            folder_report = _provision_folders(
                config,
                db,
                drive,
                plan,
                approve_folder_keys,
                journal=journal,
                journal_path=journal_path,
            )
            if folder_report.get("status") == "created":
                journal["progress"] = progress.snapshot()
                save_journal(db, manifest_id, journal, journal_path)
                followup = list(folder_report.get("file_ids") or [])
                approved_paths = {
                    str(p.get("file_id") or ""): canonical_folder_key(
                        str(plan.get("vault_folder_id") or config.vault_folder_id),
                        str(p.get("parent_folder_key") or p.get("folder_path") or ""),
                    )
                    for p in plan.get("folder_proposals") or []
                }
                replanned = build_master_parent_plan(
                    config,
                    db,
                    drive,
                    mode="custom",
                    limit=max(1, len(followup)),
                    scope=str(plan.get("scope") or "all"),
                    file_ids=followup,
                    manual_snapshot=manual_snapshot,
                    allowlist_folder_ids=plan.get("allowlist_folder_ids") or None,
                    folder_mapping=plan.get("folder_mapping") or None,
                    field_level=bool(plan.get("field_level_eligibility")),
                    enforce_licensing=bool(plan.get("enforce_licensing")),
                    review_state=review_state,
                    review_state_path=review_state_path,
                )
                matched: List[Dict[str, Any]] = []
                for item in replanned.get("items") or []:
                    fid = str(item.get("file_id") or "")
                    live_key = canonical_folder_key(
                        str(plan.get("vault_folder_id") or config.vault_folder_id),
                        str(item.get("destination_name") or ""),
                    )
                    if live_key != approved_paths.get(fid):
                        merge_item_states(
                            journal,
                            [
                                {
                                    "file_id": fid,
                                    "name": str(item.get("name") or ""),
                                    "state": "held_recheck",
                                    "detail": "re-planned destination does not match the approved folder path",
                                }
                            ],
                        )
                        continue
                    matched.append(item)
                journal.setdefault("folder_followup", {}).update(
                    {
                        "plan_sha256": str(replanned.get("plan_sha256") or ""),
                        "approved": len(followup),
                        "matched": len(matched),
                        "utc": _utc_iso(),
                    }
                )
                folder_report["followup_matched"] = len(matched)
                journal["progress"] = progress.snapshot()
                save_journal(db, manifest_id, journal, journal_path)
                if matched:
                    folder_items = [dict(item) for item in matched]
                    progress.total += len(folder_items)
                    _run_batches(
                        config,
                        db,
                        drive,
                        plan,
                        folder_items,
                        journal=journal,
                        manifest_id=manifest_id,
                        journal_path=journal_path,
                        batch_size=batch_size,
                        sheets=sheets,
                        manual_snapshot=manual_snapshot,
                        progress=progress,
                        progress_callback=progress_callback,
                        review_state=review_state,
                        review_state_path=review_state_path,
                        cancel_check=cancel_check,
                    )
            journal.setdefault("folder_creation", {}).update(folder_report)

    prior_totals = totals_from_journal(journal)
    folder_items_attempted = 0
    selection = select_resumable(journal, pending_items)
    for entry in selection["needs_reconcile"]:
        merge_item_states(
            journal,
            [
                {
                    "file_id": str(entry.get("file_id") or ""),
                    "state": "unknown_needs_reconcile",
                    "detail": "interrupted or unknown outcome: reconcile from the journal, never retried",
                }
            ],
        )
    runnable = [item for item in selection["pending"]]
    cancelled = False
    if runnable:
        cancelled = _run_batches(
            config,
            db,
            drive,
            plan,
            runnable,
            journal=journal,
            manifest_id=manifest_id,
            journal_path=journal_path,
            batch_size=batch_size,
            sheets=sheets,
            manual_snapshot=manual_snapshot,
            progress=progress,
            progress_callback=progress_callback,
            review_state=review_state,
            review_state_path=review_state_path,
            cancel_check=cancel_check,
        )
    if cancelled:
        for item in runnable:
            fid = str(item.get("file_id") or "")
            if fid and fid not in item_records(journal):
                merge_item_states(
                    journal,
                    [
                        {
                            "file_id": fid,
                            "name": str(item.get("name") or ""),
                            "state": "pending",
                            "detail": "stopped at safe boundary before attempt; resumable",
                        }
                    ],
                )

    totals = totals_from_journal(journal)
    invocation_counts = {
        "attempted_this_run": len(runnable) + folder_items_attempted,
        "moved_this_run": max(0, int(totals.get("moved", 0)) - int(prior_totals.get("moved", 0))),
        "skipped_already_moved": int(prior_totals.get("moved", 0)),
        "already_correct_this_run": max(
            0, int(totals.get("already_correct", 0)) - int(prior_totals.get("already_correct", 0))
        ),
        "held_or_failed_this_run": max(
            0,
            (int(totals.get("held", 0)) + int(totals.get("failed", 0)) + int(totals.get("unknown", 0)))
            - (int(prior_totals.get("held", 0)) + int(prior_totals.get("failed", 0)) + int(prior_totals.get("unknown", 0))),
        ),
    }
    executed = totals["moved"] + totals["applied"] + totals["already_correct"]
    unresolved = totals["held"] + totals["failed"] + totals["unknown"] + totals["pending"]
    status = journal_status_for_counts({}, executed=executed, unresolved=unresolved)
    if previous and executed:
        status = "partial" if unresolved else "resumed"
    progress.finish(status)
    progress.resume_available = bool(totals["pending"] or totals["unknown"] or totals["held"])
    journal["status"] = status
    journal["counts"] = totals
    journal["state_counts"] = summarize_items(journal)
    journal["progress"] = progress.snapshot()
    save_journal(db, manifest_id, journal, journal_path)
    return {
        "manifest_id": manifest_id,
        "plan_sha256": plan_sha,
        "status": status,
        "counts": totals,
        "historical_cumulative_counts": dict(totals),
        "invocation_counts": invocation_counts,
        "state_counts": journal["state_counts"],
        "batches": len(journal.get("batches") or []),
        "folder_creation": folder_report,
        "progress": journal["progress"],
        "needs_reconcile": sorted(
            fid
            for fid, rec in item_records(journal).items()
            if str(rec.get("state") or "") in UNSAFE_STATES
        ),
        "needs_local_repair": sorted(
            fid for fid, rec in item_records(journal).items() if rec.get("needs_local_repair")
        ),
        "items": [item_records(journal).get(str(item.get("file_id") or ""), {}) for item in items],
    }


def reconcile_master_parent_journal(
    config: Config,
    db: Database,
    drive: Any,
    manifest_id: str,
    *,
    journal_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read the live parent of every unresolved item. Never mutates Drive or retries a move."""
    journal = load_journal(db, manifest_id)
    if not journal or journal.get("kind") != MASTER_PARENT_JOURNAL_KIND:
        raise RuntimeError(f"No master parent journal named '{manifest_id}'.")
    plan_items = {
        str(i.get("file_id") or ""): dict(i) for i in (journal.get("plan_items") or [])
    }
    resolved: List[Dict[str, Any]] = []
    for fid, record in item_records(journal).items():
        if str(record.get("state") or "") not in UNSAFE_STATES | {"pending", "planned"}:
            continue
        entry: Dict[str, Any] = {"file_id": fid, "previous_state": record.get("state")}
        try:
            info = drive.inspect_file(fid)
        except Exception as exc:
            entry.update(state="unknown_needs_reconcile", detail=config.redact(exc))
        else:
            parents = [str(p) for p in (info.get("parents") or [])]
            expected = str(
                plan_items.get(fid, {}).get("destination_parent_id")
                or record.get("destination_parent_id")
                or ""
            )
            entry["parents"] = parents
            if expected and expected in parents:
                entry.update(state="moved", detail="reconciled: destination parent confirmed by read-back")
            elif str(record.get("source_parent_id") or "") in parents:
                entry.update(state="held_recheck", detail="reconciled: file is still at its origin parent")
            else:
                entry.update(state="unknown_needs_reconcile", detail="reconciled: unexpected live parent")
        resolved.append(entry)
        merge_item_states(
            journal,
            [
                {
                    "file_id": fid,
                    "state": entry["state"],
                    "detail": entry.get("detail", ""),
                }
            ],
        )
    journal["status"] = "partial" if any(
        str(r.get("state")) not in ("moved",) for r in resolved
    ) else "reconciled"
    journal["last_reconcile_utc"] = _utc_iso()
    save_journal(db, manifest_id, journal, journal_path)
    return {
        "manifest_id": manifest_id,
        "status": journal["status"],
        "resolved": resolved,
        "counts": totals_from_journal(journal),
    }


def build_master_parent_rollback(db: Database, manifest_id: str) -> Dict[str, Any]:
    """Aggregate the journaled per-batch rollback plans into one reviewed master rollback."""
    journal = load_journal(db, manifest_id)
    if not journal or journal.get("kind") != MASTER_PARENT_JOURNAL_KIND:
        raise RuntimeError(f"No master parent journal named '{manifest_id}'.")
    tasks: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seen: set = set()
    for batch in journal.get("batches") or []:
        batch_manifest = str(batch.get("manifest_id") or "")
        if not batch_manifest or batch_manifest in seen:
            continue
        seen.add(batch_manifest)
        try:
            sub = build_batch_rollback_plan(db, batch_manifest)
        except RuntimeError as exc:
            skipped.append({"batch": batch_manifest, "reason": str(exc)})
            continue
        if sub.get("items"):
            tasks.append(
                {
                    "batch_manifest": batch_manifest,
                    "plan": sub,
                    "plan_sha256": sub["plan_sha256"],
                }
            )
        else:
            skipped.append({"batch": batch_manifest, "reason": "no verified moves in this batch"})
    plan: Dict[str, Any] = {
        "plan_version": int(journal.get("plan_version") or 1),
        "mode": MASTER_PARENT_ROLLBACK_KIND,
        "created_utc": _utc_iso(),
        "source_journal": str(manifest_id),
        "move_plan_sha256": str(journal.get("plan_sha256") or ""),
        "items": [item for task in tasks for item in task["plan"]["items"]],
        "tasks": tasks,
        "skipped": skipped,
    }
    plan["plan_sha256"] = canonical_digest(
        MASTER_PARENT_ROLLBACK_KIND,
        {
            "source_journal": plan["source_journal"],
            "items": plan["items"],
            "tasks": [
                {"batch_manifest": t["batch_manifest"], "plan_sha256": t["plan_sha256"]}
                for t in tasks
            ],
        },
    )
    return plan


def execute_master_parent_rollback(
    config: Config,
    db: Database,
    drive: Any,
    plan: Mapping[str, Any],
    confirm_sha256: str,
    *,
    journal_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute each journaled batch rollback exactly once, digest-bound."""
    if str(plan.get("mode") or "") != MASTER_PARENT_ROLLBACK_KIND:
        raise RuntimeError("Refusing master rollback: wrong plan mode.")
    expected = str(plan.get("plan_sha256") or "")
    given = str(confirm_sha256 or "").strip()
    recomputed = canonical_digest(
        MASTER_PARENT_ROLLBACK_KIND,
        {
            "source_journal": str(plan.get("source_journal") or ""),
            "items": plan.get("items") or [],
            "tasks": [
                {
                    "batch_manifest": str(t.get("batch_manifest") or ""),
                    "plan_sha256": str(t.get("plan_sha256") or ""),
                }
                for t in plan.get("tasks") or []
            ],
        },
    )
    if not expected or given != expected or recomputed != expected:
        raise RuntimeError("Refusing master rollback: --confirm-sha256 does not match the plan.")
    results: List[Dict[str, Any]] = []
    for task in plan.get("tasks") or []:
        sub = task.get("plan") or {}
        try:
            result = execute_batch_rollback_plan(
                config,
                db,
                drive,
                sub,
                str(task.get("plan_sha256") or ""),
                journal_path=journal_path,
            )
        except Exception as exc:
            result = {"status": "failed", "detail": config.redact(exc)}
        results.append({"batch_manifest": task.get("batch_manifest"), "result": result})
    restored = sum(int((r["result"].get("counts") or {}).get("restored", 0) or 0) for r in results)
    unresolved = sum(
        1
        for r in results
        if str(r["result"].get("status") or "") not in ("applied", "restored", "noop")
    )
    return {
        "status": "partial" if restored and unresolved else ("applied" if restored else "noop"),
        "restored": restored,
        "batches": len(results),
        "results": results,
    }
