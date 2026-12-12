"""Exact-ID reconciliation between Standard Audit, Legacy Audit, Guarded Executor & Vault Folder Ambiguity.

Strictly read-only (zero DB mutations, zero Sheet writes, zero Drive moves, zero folder creations,
zero AI dependency). Operates over one identical exact-ID inventory and snapshot so counts and
discrepancies are always comparable under explicitly named authority/eligibility definitions.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import pathlib
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .coverage import _disabled_families
from .exports import resolve_export_dir
from .folder_inventory import (
    STATE_AMBIGUOUS,
    STATE_EXISTS,
    STATE_MISSING,
    STATE_UNKNOWN,
)
from .genre import canonical_genre
from .legacy_folder_integrity import (
    PLACE_MISSING_VERIFIED_DEST,
    PLACE_SOURCE_PENDING,
    PLACE_VAULT_CORRECT_NESTED,
    PLACE_VAULT_CORRECT_PARENT,
    PLACE_VAULT_WRONG_PARENT,
    PLACE_VAULT_WRONG_SUBFOLDER,
)
from .legacy_workflow import execute_legacy_audit_workflow
from .library_audit import (
    PLACEMENT_PARENT_CORRECT,
    PLACEMENT_PARENT_CORRECT_NESTED,
    PLACEMENT_PARENT_CORRECTION,
    PLACEMENT_UNKNOWN,
    ROUTE_BLOCKER_DESTINATION_AMBIGUOUS,
    ROUTE_BLOCKER_DESTINATION_MISSING,
    ROUTE_BLOCKER_DESTINATION_NESTED,
    build_library_audit,
)
from .library_scope import MEMBERSHIP_SOURCE, MEMBERSHIP_VAULT
from .licensing import resolve_cleared_families
from .organizer import _vault_parent_folder_key
from .routing import assess_route
from .rules import hdrr_policy_from_config

AUDIT_RECONCILE_VERSION = "v2.2.9_rc3_audit_reconcile"

# Priority Vault parent folders observed with ambiguity or missing-folder holds in owner reports
PRIORITY_AMBIGUOUS_PARENTS: Tuple[str, ...] = (
    "Hardstyle",
    "Hardcore",
    "Country",
    "Drum & Bass",
    "Techno",
)

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_csv_cell(value: Any) -> str:
    s = "" if value is None else str(value)
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def audit_vault_folder_ambiguity(
    *,
    vault_root_id: str,
    live_drive_inventory: Optional[Mapping[str, Any]] = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    parent_folder_id_map: Optional[Mapping[str, str]] = None,
    required_parents: Iterable[str] = (),
) -> Dict[str, Any]:
    """Audit matching Vault folder IDs and full ancestry strictly within ``vault_root_id``.

    Separates:
    - ``deterministic_single_root_child``: exactly one direct child of ``vault_root_id`` matches
      (any same-named nested subfolder is reported separately and NEVER causes false ambiguity).
    - ``resolved_by_user_approved_map``: genuine direct-child ambiguity resolved by an explicit
      user-approved ``parent_folder_id_map`` whose target ID is verified to be a direct child of
      ``vault_root_id``.
    - ``genuine_direct_child_ambiguity``: 2+ direct children of ``vault_root_id`` share the same
      canonical parent key without user approval (NEVER arbitrarily tie-broken!).
    - ``verified_missing_create_preview``: parent requested with 0 matching direct children in a
      complete Vault root listing (preview only; exact path, parent_id, collision check, 0 creates).
    """
    v_root = str(vault_root_id or "").strip()
    direct_children: List[Dict[str, Any]] = []
    nested_matches_all: List[Dict[str, Any]] = []
    listing_complete = False
    source_kind = "unmeasured"

    if live_drive_inventory and live_drive_inventory.get("measured"):
        source_kind = "live_drive_inventory"
        listing_complete = bool(live_drive_inventory.get("listing_complete"))
        v_folders = (live_drive_inventory.get("folders_by_root") or {}).get(MEMBERSHIP_VAULT) or {}
        root_entry = v_folders.get(v_root) or {}
        listing_complete = listing_complete and bool(root_entry.get("listing_complete"))
        for ch in root_entry.get("children") or []:
            cname = str(ch.get("name") or "").strip()
            cid = str(ch.get("id") or "").strip()
            if cname and cid:
                direct_children.append(
                    {
                        "id": cid,
                        "name": cname,
                        "parent_key": _vault_parent_folder_key(cname),
                        "ancestry_ids": [v_root, cid],
                        "ancestry_names": [cname],
                        "depth": 1,
                    }
                )
        # Inspect nested folders inside Vault only (strictly verifying ancestry_ids[0] == v_root)
        for fid, fentry in sorted(v_folders.items()):
            if fid == v_root:
                continue
            anc_ids = list(fentry.get("ancestry_ids") or [])
            anc_names = list(fentry.get("ancestry_names") or [])
            if not anc_ids or anc_ids[0] != v_root:
                continue
            for ch in fentry.get("children") or []:
                cname = str(ch.get("name") or "").strip()
                cid = str(ch.get("id") or "").strip()
                if cname and cid:
                    nested_matches_all.append(
                        {
                            "id": cid,
                            "name": cname,
                            "parent_key": _vault_parent_folder_key(cname),
                            "parent_folder_id": fid,
                            "ancestry_ids": anc_ids + [cid],
                            "ancestry_names": anc_names + [cname],
                            "depth": len(anc_names) + 1,
                        }
                    )
    elif vault_folders is not None:
        source_kind = "supplied_vault_folders_map"
        listing_complete = True
        for fname, ids in sorted(vault_folders.items()):
            for cid in ids or []:
                c = str(cid or "").strip()
                if c:
                    direct_children.append(
                        {
                            "id": c,
                            "name": str(fname),
                            "parent_key": _vault_parent_folder_key(str(fname)),
                            "ancestry_ids": [v_root, c] if v_root else [c],
                            "ancestry_names": [str(fname)],
                            "depth": 1,
                        }
                    )

    by_key_direct: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for d in direct_children:
        by_key_direct[d["parent_key"]].append(d)

    by_key_nested: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for n in nested_matches_all:
        by_key_nested[n["parent_key"]].append(n)

    # Normalize explicit user-approved folder ID map
    norm_user_map: Dict[str, str] = {}
    for k, v in (parent_folder_id_map or {}).items():
        if str(k).strip() and str(v or "").strip():
            norm_user_map[_vault_parent_folder_key(str(k))] = str(v).strip()

    parents_to_audit: List[str] = list(PRIORITY_AMBIGUOUS_PARENTS)
    for rp in required_parents:
        cg = canonical_genre(str(rp or ""))
        if cg and cg not in parents_to_audit:
            parents_to_audit.append(cg)
    for d in direct_children:
        cg = canonical_genre(d["name"])
        if cg and cg not in parents_to_audit:
            parents_to_audit.append(cg)

    parent_reports: List[Dict[str, Any]] = []
    create_on_execute_previews: List[Dict[str, Any]] = []
    ambiguous_parents: List[str] = []
    resolved_via_map_parents: List[str] = []
    invalid_map_entries: List[Dict[str, Any]] = []

    for parent in parents_to_audit:
        pkey = _vault_parent_folder_key(parent)
        direct = sorted(by_key_direct.get(pkey, []), key=lambda x: (x["name"].casefold(), x["id"]))
        nested = sorted(by_key_nested.get(pkey, []), key=lambda x: ("/".join(x["ancestry_names"]).casefold(), x["id"]))
        mapped_id = norm_user_map.get(pkey, "")

        if not listing_complete:
            status = STATE_UNKNOWN
            selected_id = ""
            resolution = "unmeasured_or_incomplete_vault_listing"
        elif len(direct) == 1:
            status = STATE_EXISTS
            selected_id = direct[0]["id"]
            resolution = (
                "deterministic_single_root_child_nested_shadow_ignored"
                if nested
                else "deterministic_single_root_child"
            )
        elif len(direct) > 1:
            valid_ids = {d["id"] for d in direct}
            if mapped_id and mapped_id in valid_ids:
                status = STATE_EXISTS
                selected_id = mapped_id
                resolution = "resolved_by_user_approved_map"
                resolved_via_map_parents.append(parent)
            else:
                if mapped_id and mapped_id not in valid_ids:
                    invalid_map_entries.append(
                        {
                            "parent": parent,
                            "mapped_id": mapped_id,
                            "reason": "mapped_id_not_in_verified_direct_vault_children",
                            "valid_direct_child_ids": sorted(valid_ids),
                        }
                    )
                status = STATE_AMBIGUOUS
                selected_id = ""
                resolution = "genuine_direct_child_ambiguity_requires_user_approved_map"
                ambiguous_parents.append(parent)
        else:
            status = STATE_MISSING
            selected_id = ""
            resolution = "verified_missing_in_complete_vault_root_listing"
            if parent in set(required_parents):
                create_on_execute_previews.append(
                    {
                        "parent_genre": parent,
                        "exact_path": f"Vault/{parent}",
                        "parent_id": v_root,
                        "collision_checked": True,
                        "collision_status": "verified_no_direct_child_collision",
                        "nested_same_name_count": len(nested),
                        "create_authorized": False,
                        "live_creation_executed": False,
                    }
                )

        parent_reports.append(
            {
                "parent_genre": parent,
                "parent_key": pkey,
                "state": status,
                "resolution": resolution,
                "selected_folder_id": selected_id,
                "direct_root_children": direct,
                "direct_child_count": len(direct),
                "nested_same_name_folders": nested,
                "nested_same_name_count": len(nested),
                "user_approved_mapped_id": mapped_id,
            }
        )

    return {
        "version": AUDIT_RECONCILE_VERSION,
        "generated_utc": _utc_now(),
        "read_only": True,
        "folders_created": 0,
        "vault_root_id": v_root,
        "source_kind": source_kind,
        "listing_complete": listing_complete,
        "summary": {
            "parents_audited": len(parent_reports),
            "deterministic_exists": sum(1 for r in parent_reports if r["state"] == STATE_EXISTS and r["resolution"].startswith("deterministic")),
            "resolved_by_user_map": len(resolved_via_map_parents),
            "genuine_ambiguous": len(ambiguous_parents),
            "verified_missing": sum(1 for r in parent_reports if r["state"] == STATE_MISSING),
            "unknown": sum(1 for r in parent_reports if r["state"] == STATE_UNKNOWN),
            "create_on_execute_previews": len(create_on_execute_previews),
            "invalid_user_map_entries": len(invalid_map_entries),
        },
        "ambiguous_parents": ambiguous_parents,
        "resolved_via_map_parents": resolved_via_map_parents,
        "invalid_map_entries": invalid_map_entries,
        "parents": parent_reports,
        "create_on_execute_previews": create_on_execute_previews,
    }


def reconcile_standard_and_legacy_audits(
    db: Any,
    config: Any,
    *,
    sheets_reader: Any = None,
    drive_reader: Any = None,
    vault_folders: Optional[Mapping[str, Sequence[str]]] = None,
    parent_folder_id_map: Optional[Mapping[str, str]] = None,
    scope: str = "all",
    file_ids: Optional[Sequence[str]] = None,
    tab: str = "Tracks",
    export: bool = False,
    export_dir: Optional[pathlib.Path | str] = None,
) -> Dict[str, Any]:
    """Reconcile Standard `library-audit`, Legacy `legacy-audit`, and Guarded Executor `assess_route` on identical exact IDs.

    Strictly read-only (zero DB mutations, zero Sheet writes, zero Drive moves, zero AI calls).
    Separates physical placement, expected placement, historical populated value, current supported
    evidence, registration proposal, core ready, classification ready, route ready, and guarded
    executor ready.
    """
    # 1. Run legacy audit workflow over the snapshot (optionally live Sheet/Drive)
    legacy_bundle = execute_legacy_audit_workflow(
        db,
        config,
        sheets_reader=sheets_reader,
        drive_reader=drive_reader,
        scope=scope,
        selected_file_ids=file_ids,
        export=False,
        tab=tab,
    )
    live_drive_inv = legacy_bundle["live_drive_inventory"]
    vault_root_id = str(getattr(config, "vault_folder_id", "") or "")
    source_root_id = str(getattr(config, "source_folder_id", "") or "")

    # Derive direct-child Vault folder map identically for standard audit & guarded executor when live Drive measured
    eff_vault_folders: Optional[Dict[str, List[str]]] = None
    if vault_folders is not None:
        eff_vault_folders = {str(k): [str(x) for x in v] for k, v in vault_folders.items()}
    elif live_drive_inv and live_drive_inv.get("measured") and live_drive_inv.get("listing_complete"):
        v_root_entry = ((live_drive_inv.get("folders_by_root") or {}).get(MEMBERSHIP_VAULT) or {}).get(vault_root_id) or {}
        if v_root_entry.get("listing_complete"):
            eff_vault_folders = {}
            for ch in v_root_entry.get("children") or []:
                cname = str(ch.get("name") or "").strip()
                cid = str(ch.get("id") or "").strip()
                if cname and cid:
                    eff_vault_folders.setdefault(cname, []).append(cid)

    # 2. Run standard library-audit on the EXACT same DB & Vault folder map
    standard_audit = build_library_audit(
        db,
        config,
        scope=scope,
        vault_folders=eff_vault_folders,
    )
    std_records_by_id: Dict[str, Dict[str, Any]] = {
        str(r["file_id"]): r for r in (standard_audit.get("records") or []) if r.get("file_id")
    }

    # Apply explicit file_ids filter if requested so denominators remain identical
    legacy_tsums = dict(legacy_bundle["reconciliation"].get("track_summaries") or {})
    legacy_fi_by_id = {str(r["file_id"]): r for r in (legacy_bundle["folder_integrity"].get("records") or [])}
    legacy_fields_by_id: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for frec in legacy_bundle["reconciliation"].get("field_records") or []:
        legacy_fields_by_id[str(frec["file_id"])][str(frec["field"])] = frec
    reg_needed_by_id: Set[str] = {
        str(it["file_id"]) for it in (legacy_bundle["registration_plan"].get("items") or [])
    }

    all_ids = sorted(set(legacy_tsums.keys()) | set(std_records_by_id.keys()))
    if file_ids:
        filt = {str(f).strip() for f in file_ids if str(f).strip()}
        all_ids = [fid for fid in all_ids if fid in filt]

    # 3. Run guarded executor routing contract (`assess_route`) for exact-ID parity
    tracks_by_id = {t.file_id: t for t in db.get_all_tracks(live_only=False)}
    cands_map = db.get_candidates_map(all_ids) if all_ids else {}
    disabled_fams = set(_disabled_families(config))
    with db._get_connection() as lic_conn:
        cleared_fams, _ = resolve_cleared_families(config, conn=lic_conn)
    hdrr_pol = hdrr_policy_from_config(config)

    # Collect required parents for Vault folder ambiguity audit
    required_parents: Set[str] = set()
    rows: List[Dict[str, Any]] = []
    dest_hold_buckets: Counter = Counter()
    dest_hold_ids: Dict[str, List[str]] = defaultdict(list)
    legacy_unknown_by_role: Counter = Counter()
    discrepancy_reasons: Counter = Counter()
    stale_path_ids: List[str] = []
    missing_state_ids: Set[str] = set()
    executor_parity_diffs: List[Dict[str, Any]] = []

    for fid in all_ids:
        std_r = std_records_by_id.get(fid)
        leg_t = legacy_tsums.get(fid)
        leg_fi = legacy_fi_by_id.get(fid) or {}
        leg_fmap = legacy_fields_by_id.get(fid) or {}
        t_obj = tracks_by_id.get(fid)

        # Standard axes (matching build_library_audit flat record schema)
        std_present = std_r is not None
        std_placement = str((std_r or {}).get("placement") or "absent_from_standard_audit")
        std_core_ready = bool((std_r or {}).get("core_fields_ready")) if std_r else False
        std_class_ready = bool((std_r or {}).get("classification_ready")) if std_r else False
        std_route_ready = bool((std_r or {}).get("route_ready")) if std_r else False
        std_route_blocker = str((std_r or {}).get("route_blocker") or "") if std_r else ""
        std_expected_parent = str(
            (std_r or {}).get("route_parent")
            or (std_r or {}).get("accepted_parent")
            or (std_r or {}).get("suggested_parent")
            or ""
        ) if std_r else ""

        # Legacy axes
        leg_present = leg_t is not None
        leg_placement = str(leg_fi.get("observed_placement") or "absent_from_legacy_audit")
        leg_actual_role = str(leg_fi.get("actual_role") or (leg_t or {}).get("membership_role") or "unknown")
        leg_expected_parent = str(leg_fi.get("canonical_parent_genre") or "")
        leg_parent_ready = bool((leg_t or {}).get("parent_only_routing_ready"))
        leg_move_candidate = bool(leg_fi.get("move_candidate_eligible"))
        leg_stale_path = bool(leg_fi.get("stale_recorded_path"))
        if leg_stale_path:
            stale_path_ids.append(fid)

        hist_populated = {
            f: str(rec.get("raw_prior_value") or "")
            for f, rec in leg_fmap.items()
            if str(rec.get("raw_prior_value") or "").strip()
        }
        without_state = [
            f for f, rec in leg_fmap.items() if "legacy_populated_without_state" in (rec.get("flags") or [])
        ]
        if without_state:
            missing_state_ids.add(fid)
        supported_evidence = {
            f: str(rec.get("resolved_evidence_value") or "")
            for f, rec in leg_fmap.items()
            if str(rec.get("resolved_evidence_confidence") or "").upper() in ("HIGH", "MEDIUM")
            and str(rec.get("resolved_evidence_value") or "").strip()
        }
        has_reg_proposal = fid in reg_needed_by_id

        if std_expected_parent:
            required_parents.add(std_expected_parent)
        if leg_expected_parent:
            required_parents.add(leg_expected_parent)

        if leg_placement == "membership_unknown":
            legacy_unknown_by_role[leg_actual_role] += 1
        elif leg_actual_role == MEMBERSHIP_SOURCE and leg_placement != PLACE_SOURCE_PENDING:
            legacy_unknown_by_role[f"source_non_pending:{leg_placement}"] += 1

        if std_class_ready and not std_route_ready:
            b = std_route_blocker or "other_destination_hold"
            dest_hold_buckets[b] += 1
            dest_hold_ids[b].append(fid)

        # Guarded executor assessment via shared routing contract
        exec_ready = False
        exec_reason = "track_missing_in_db"
        exec_dest_status = "not_checked"
        exec_parent = ""
        if t_obj is not None:
            parents_list = [str(getattr(t_obj, "observed_parent_id", "") or getattr(t_obj, "parent_id", "") or "")]
            parents_list = [p for p in parents_list if p]
            route_eval = assess_route(
                t_obj,
                cands_map.get(fid, []),
                disabled_families=disabled_fams,
                cleared_families=cleared_fams,
                hdrr_policy=hdrr_pol,
                source_folder_id=source_root_id,
                parents=parents_list,
                vault_folders=eff_vault_folders,
                parent_folder_id_map=parent_folder_id_map,
                field_level_eligibility=True,
                manual_require_sheet=False,
            )
            exec_ready = bool((route_eval.get("execution") or {}).get("eligible"))
            exec_reason = str((route_eval.get("execution") or {}).get("reason") or "")
            exec_dest_status = str((route_eval.get("destination") or {}).get("status") or "")
            exec_parent = str((route_eval.get("parent_route") or {}).get("parent") or "")

        # Attribute discrepancies between standard vs legacy vs guarded executor explicitly
        disc: List[str] = []
        if std_present != leg_present:
            disc.append("inventory_scope_difference")
        if std_placement == PLACEMENT_UNKNOWN and leg_placement in (PLACE_VAULT_CORRECT_PARENT, PLACE_VAULT_CORRECT_NESTED):
            disc.append("standard_lacks_historical_or_manual_sheet_authority")
        if leg_parent_ready != std_class_ready:
            disc.append("legacy_vs_standard_parent_eligibility_definition_diff")
        if std_route_ready != exec_ready:
            disc.append(f"standard_route_ready_vs_guarded_executor:{exec_reason}")
            executor_parity_diffs.append(
                {
                    "file_id": fid,
                    "standard_route_ready": std_route_ready,
                    "guarded_executor_ready": exec_ready,
                    "standard_blocker": std_route_blocker,
                    "executor_reason": exec_reason,
                    "executor_dest_status": exec_dest_status,
                }
            )
        for d in disc:
            discrepancy_reasons[d] += 1

        rows.append(
            {
                "file_id": fid,
                "name": str((leg_t or {}).get("name") or (std_r or {}).get("name") or ""),
                "physical_placement_role": leg_actual_role,
                "legacy_observed_placement": leg_placement,
                "standard_placement": std_placement,
                "expected_parent_standard": std_expected_parent,
                "expected_parent_legacy": leg_expected_parent,
                "expected_parent_executor": exec_parent,
                "historical_populated_fields": sorted(hist_populated.keys()),
                "historical_without_state_fields": sorted(without_state),
                "current_supported_fields": sorted(supported_evidence.keys()),
                "registration_proposal_eligible": has_reg_proposal,
                "core_ready": std_core_ready,
                "classification_ready": std_class_ready,
                "route_ready": std_route_ready,
                "route_blocker": std_route_blocker,
                "legacy_parent_only_ready": leg_parent_ready,
                "legacy_move_candidate": leg_move_candidate,
                "guarded_executor_ready": exec_ready,
                "guarded_executor_reason": exec_reason,
                "stale_recorded_path": leg_stale_path,
                "discrepancies": disc,
            }
        )

    vault_ambiguity = audit_vault_folder_ambiguity(
        vault_root_id=vault_root_id,
        live_drive_inventory=live_drive_inv,
        vault_folders=eff_vault_folders,
        parent_folder_id_map=parent_folder_id_map,
        required_parents=required_parents,
    )

    report = {
        "version": AUDIT_RECONCILE_VERSION,
        "generated_utc": _utc_now(),
        "read_only": True,
        "db_mutations": 0,
        "sheet_writes": 0,
        "drive_moves": 0,
        "folders_created": 0,
        "ai_dependency": False,
        "scope": scope,
        "authority_definitions": {
            "standard_library_audit": "Evaluates local DB tracks/candidates/decisions (+ optional Vault folder map); does NOT measure unlinked Sheet manual authority unless hydrated into locks.",
            "legacy_reconciliation_audit": "Evaluates exact-ID union of DB + optional live Sheet + optional live Drive ancestry; separates historical populated values from current supported evidence.",
            "guarded_executor_assess_route": "Canonical routing contract (field-level parent eligibility + destination layer + optional user-approved parent_folder_id_map); requires single verified Vault direct child.",
        },
        "denominator_parity": {
            "reconciled_exact_ids_total": len(all_ids),
            "standard_audit_total": len(std_records_by_id),
            "legacy_audit_total": len(legacy_tsums),
            "exact_id_overlap": len(set(std_records_by_id.keys()) & set(legacy_tsums.keys())),
            "only_in_standard": sorted(set(std_records_by_id.keys()) - set(legacy_tsums.keys()))[:50],
            "only_in_legacy": sorted(set(legacy_tsums.keys()) - set(std_records_by_id.keys()))[:50],
        },
        "summary": {
            "core_ready": sum(1 for r in rows if r["core_ready"]),
            "classification_ready": sum(1 for r in rows if r["classification_ready"]),
            "route_ready": sum(1 for r in rows if r["route_ready"]),
            "classification_ready_but_destination_held": sum(1 for r in rows if r["classification_ready"] and not r["route_ready"]),
            "destination_hold_breakdown": dict(dest_hold_buckets),
            "legacy_parent_only_ready": sum(1 for r in rows if r["legacy_parent_only_ready"]),
            "legacy_move_candidates": sum(1 for r in rows if r["legacy_move_candidate"]),
            "guarded_executor_ready": sum(1 for r in rows if r["guarded_executor_ready"]),
            "registration_proposal_tracks": sum(1 for r in rows if r["registration_proposal_eligible"]),
            "stale_path_or_status_tracks": len(stale_path_ids),
            "historical_without_state_tracks": len(missing_state_ids),
            "legacy_unknown_and_source_non_pending_breakdown": dict(legacy_unknown_by_role),
            "discrepancy_counts": dict(discrepancy_reasons),
            "executor_parity_diff_count": len(executor_parity_diffs),
        },
        "destination_hold_ids": {k: v for k, v in sorted(dest_hold_ids.items())},
        "stale_path_ids": stale_path_ids,
        "historical_without_state_ids": sorted(missing_state_ids),
        "executor_parity_diffs": executor_parity_diffs[:200],
        "vault_folder_ambiguity": vault_ambiguity,
        "network_telemetry": legacy_bundle["manifest"].get("network_telemetry") or {},
        "records": rows,
    }
    report["report_sha256"] = _sha256_obj(
        {
            "denominator_parity": report["denominator_parity"],
            "summary": report["summary"],
            "vault_folder_ambiguity_summary": vault_ambiguity["summary"],
        }
    )

    exported_files: Dict[str, str] = {}
    if export:
        resolved = resolve_export_dir(config=config, override=export_dir, create=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = pathlib.Path(resolved["path"]) / f"audit_reconcile_{stamp}"
        out_dir.mkdir(parents=True, exist_ok=True)
        jp = out_dir / "audit_reconcile.json"
        jp.write_text(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        cp = out_dir / "audit_reconcile.csv"
        fieldnames = (
            "file_id",
            "name",
            "physical_placement_role",
            "legacy_observed_placement",
            "standard_placement",
            "expected_parent_standard",
            "expected_parent_legacy",
            "expected_parent_executor",
            "core_ready",
            "classification_ready",
            "route_ready",
            "route_blocker",
            "legacy_parent_only_ready",
            "legacy_move_candidate",
            "guarded_executor_ready",
            "guarded_executor_reason",
            "registration_proposal_eligible",
            "stale_recorded_path",
            "discrepancies",
        )
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(fieldnames), extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: _safe_csv_cell(r.get(k, "")) for k in fieldnames})
        cp.write_text(buf.getvalue(), encoding="utf-8")
        exported_files = {"dir": str(out_dir), "json": str(jp), "csv": str(cp)}

    report["exported_files"] = exported_files
    return report
