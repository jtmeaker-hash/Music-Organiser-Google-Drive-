"""Guarded metadata-recovery preview and exact-ID execution for MusicVault V3.

This module reuses the existing non-acoustic resolver and policy contract.  It never
uploads, renames, moves, deletes or ingests anything.  Every persistent write is an
exact-ID resolver update after a fresh preview/digest/precondition match.
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .resolver import FIELDS, SourcePermissions, resolve_file
from .schema import V3Database
from .util import canonical_json, stable_fingerprint, utc_iso

RECOVERY_PLAN_VERSION = "v303_recovery_plan_1"
EXECUTION_CONFIRM_PHRASE = "EXECUTE METADATA RECOVERY"
MAX_EXECUTION_IDS = 25
DEFAULT_PILOT_IDS = 10
READY_STATES = {"accepted", "verified", "manual"}
KEY_RE = re.compile(r"^(?:[1-9]|1[0-2])[AB]$")


class RecoveryError(RuntimeError):
    pass


class RecoveryHold(RecoveryError):
    pass


def _compact_digest(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _decision_map(conn: sqlite3.Connection) -> Dict[str, Dict[str, Dict[str, Any]]]:
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in conn.execute(
        "SELECT file_id, field_name, value, state, confidence, reason, revision, provenance_json, updated_utc "
        "FROM field_decisions ORDER BY file_id, field_name"
    ):
        out.setdefault(str(r["file_id"]), {})[str(r["field_name"])] = {
            "value": str(r["value"] or ""),
            "state": str(r["state"] or "missing"),
            "confidence": str(r["confidence"] or ""),
            "reason": str(r["reason"] or ""),
            "revision": int(r["revision"] or 1),
            "provenance_json": str(r["provenance_json"] or "[]"),
        }
    return out


def _preview_fields(
    db: V3Database,
    permissions: SourcePermissions,
    ids: Sequence[str],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    preview: Dict[str, Dict[str, Dict[str, Any]]] = {}
    with db.reader() as conn:
        for fid in ids:
            res = resolve_file(conn, fid, permissions=permissions, persist=False)
            preview[fid] = {
                str(f): {
                    "value": str(res["fields"][f]["value"] or ""),
                    "state": str(res["fields"][f]["state"] or "missing"),
                    "confidence": str(res["fields"][f]["confidence"] or ""),
                    "reason": str(res["fields"][f]["reason"] or ""),
                    "provenance": sorted({str(p) for p in (res["fields"][f].get("provenance") or [])}),
                    "conflicts": list(res["fields"][f].get("conflicts") or []),
                }
                for f in FIELDS
            }
    return preview


def _state_counts(decisions: Mapping[str, Mapping[str, Mapping[str, Any]]]) -> Dict[str, Dict[str, int]]:
    counts: Dict[str, Dict[str, int]] = {
        f: {s: 0 for s in ("missing", "candidate", "accepted", "verified", "manual", "conflict", "held")}
        for f in FIELDS
    }
    for fields in decisions.values():
        for f in FIELDS:
            st = str((fields.get(f) or {}).get("state") or "missing")
            counts[f][st] = counts[f].get(st, 0) + 1
    return counts


def build_recovery_plan(
    db: V3Database,
    *,
    permissions: Optional[SourcePermissions] = None,
    exclude_ids: Optional[Iterable[str]] = None,
    pilot_limit: int = DEFAULT_PILOT_IDS,
) -> Dict[str, Any]:
    """Deterministic read-only recovery plan using cached non-acoustic evidence only."""
    permissions = permissions or SourcePermissions.default()
    excluded = {str(x).strip() for x in (exclude_ids or []) if str(x).strip()}
    with db.reader() as conn:
        ids = [str(r[0]) for r in conn.execute("SELECT file_id FROM files ORDER BY file_id").fetchall()]
        live = _decision_map(conn)
        files = {
            str(r["file_id"]): dict(r)
            for r in conn.execute(
                "SELECT file_id, file_name, observed_root_role, membership_status, quarantined "
                "FROM files ORDER BY file_id"
            ).fetchall()
        }
        locks = {str(r[0]) for r in conn.execute("SELECT DISTINCT file_id FROM manual_locks")}
        unresolved = {
            str(r[0]) for r in conn.execute("SELECT DISTINCT file_id FROM metadata_conflicts WHERE resolved=0")
        }
        dup_ids = {
            str(r[0]) for r in conn.execute(
                "SELECT file_id FROM file_recordings WHERE relationship IN ('exact_duplicate','unresolved_file')"
            )
        }
        for r in conn.execute("SELECT file_id, duplicate_file_id FROM legacy_duplicate_links"):
            dup_ids.add(str(r[0]))
            dup_ids.add(str(r[1]))
    preview = _preview_fields(db, permissions, ids)

    plan_rows: List[Dict[str, Any]] = []
    for fid in ids:
        if fid in excluded:
            continue
        changes: List[Dict[str, Any]] = []
        for f in FIELDS:
            before = live.get(fid, {}).get(f) or {
                "value": "", "state": "missing", "confidence": "", "reason": ""
            }
            after = preview.get(fid, {}).get(f) or {
                "value": "", "state": "missing", "confidence": "", "reason": ""
            }
            if (
                before["value"] != after["value"]
                or before["state"] != after["state"]
                or before["confidence"] != after["confidence"]
                or before["reason"] != after["reason"]
            ):
                changes.append({
                    "field": f,
                    "before": {k: before.get(k, "") for k in ("value", "state", "confidence", "reason")},
                    "preview": {k: after.get(k, "") for k in ("value", "state", "confidence", "reason")},
                })
        if changes:
            plan_rows.append({"file_id": fid, "changes": changes})
    full_digest = _compact_digest(plan_rows)

    eligible: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    held_reason_counts: collections.Counter = collections.Counter()
    for row in plan_rows:
        fid = row["file_id"]
        changes = row["changes"]
        reasons: List[str] = []
        named: List[str] = []
        if fid in locks:
            reasons.append("manual_locked_field")
            named.append("manual_locked_field")
        if fid in unresolved:
            reasons.append("unresolved_metadata_conflict")
            named.append("unresolved_metadata_conflict")
        if fid in dup_ids:
            reasons.append("duplicate_or_unresolved_identity")
            named.append("duplicate_or_unresolved_identity")
        f = files.get(fid)
        if not f or f.get("membership_status") != "active" or int(f.get("quarantined") or 0):
            reasons.append("not_active_or_missing")
            named.append("not_active_or_missing")
        for c in changes:
            fld = c["field"]
            bst = c["before"]["state"]
            ast = c["preview"]["state"]
            val = c["preview"]["value"]
            if bst == "verified" and ast != "verified":
                reasons.append("verified_authority_downgrade")
                named.append(f"{fld}:verified->{ast}")
            if bst in READY_STATES and ast not in READY_STATES:
                reasons.append("ready_regression")
                named.append(f"{fld}:{bst}->{ast}:{c['preview']['reason']}")
            if ast not in READY_STATES:
                reasons.append("non_ready_write_deferred")
                named.append(f"{fld}:{bst}->{ast}")
                continue
            if fld == "bpm":
                try:
                    iv = int(str(val).strip())
                    if not (40 <= iv <= 350):
                        raise ValueError
                except Exception:
                    reasons.append("invalid_bpm")
                    named.append(f"{fld}:validated_int")
            elif fld == "key":
                if str(val).strip() and not KEY_RE.fullmatch(str(val).strip()):
                    reasons.append("invalid_key")
                    named.append(f"{fld}:validated_camelo")
            elif fld in ("genre", "subgenre") and not str(val).strip():
                reasons.append("empty_value")
                named.append(f"{fld}:empty")
        if reasons:
            for reason in sorted(set(reasons)):
                held_reason_counts[reason] += 1
            held.append({
                "file_id": fid,
                "file_name": (f or {}).get("file_name", ""),
                "role": (f or {}).get("observed_root_role", ""),
                "reasons": sorted(set(reasons)),
                "named_justification": named,
                "changes": changes,
            })
        else:
            eligible.append({
                "file_id": fid,
                "file_name": (f or {}).get("file_name", ""),
                "role": (f or {}).get("observed_root_role", ""),
                "changes": changes,
                "has_new_ready_value": any(
                    c["before"]["state"] not in READY_STATES
                    and c["preview"]["state"] in READY_STATES
                    and c["preview"]["value"] != c["before"]["value"]
                    for c in changes
                ),
                "has_verified_authority": any(
                    c["before"]["state"] == "verified" or c["preview"]["state"] == "verified"
                    for c in changes
                ),
                "has_value_change": any(c["before"]["value"] != c["preview"]["value"] for c in changes),
            })
    eligible.sort(key=lambda e: e["file_id"])
    eligible_digest = _compact_digest(eligible)

    # Deterministic recommended pilot: verified-authority rows first, then alternating roles.
    pilot: List[Dict[str, Any]] = []
    chosen: set = set()

    def add_pilot(entry: Optional[Dict[str, Any]], why: str) -> None:
        if entry and entry["file_id"] not in chosen and len(pilot) < max(1, min(int(pilot_limit or 10), 25)):
            chosen.add(entry["file_id"])
            pilot.append({
                "file_id": entry["file_id"],
                "why": why,
                "role": entry["role"],
                "file_name": entry["file_name"],
                "changes": entry["changes"],
            })

    verified_rows = [e for e in eligible if any(c["before"]["state"] == "verified" for c in e["changes"])]
    for role in ("vault", "source"):
        add_pilot(next((e for e in verified_rows if e["role"] == role and e["file_id"] not in chosen), None),
                  "existing_verified_authority_preserved_or_upgraded")
    new_ready = [e for e in eligible if e["has_new_ready_value"]]
    for role in ("source", "vault", "source", "vault", "source", "vault"):
        add_pilot(next((e for e in new_ready if e["role"] == role and e["file_id"] not in chosen), None),
                  "safe_new_ready_improvement")
    remaining = [e for e in eligible if e["has_value_change"] and e["file_id"] not in chosen]
    for role in ("vault", "source", "vault", "source", "vault", "source"):
        add_pilot(next((e for e in remaining if e["role"] == role and e["file_id"] not in chosen), None),
                  "safe_ready_value_improvement")
    for entry in eligible:
        if len(pilot) >= max(1, min(int(pilot_limit or 10), 25)):
            break
        add_pilot(entry, "remaining_safe_eligible")

    role_counts = collections.Counter(e["role"] for e in eligible)
    return {
        "schema": RECOVERY_PLAN_VERSION,
        "generated_utc": utc_iso(),
        "mode": "read_only_preview_no_mutation",
        "auto_action": "none_no_metadata_recovery_write",
        "network_used": False,
        "excluded_completed_ids_count": len(excluded),
        "full_plan": {
            "row_count": len(plan_rows),
            "change_count": sum(len(r["changes"]) for r in plan_rows),
            "digest": full_digest,
        },
        "eligible": {
            "row_count": len(eligible),
            "change_count": sum(len(e["changes"]) for e in eligible),
            "digest": eligible_digest,
            "roles": dict(sorted(role_counts.items())),
            "new_ready_value_files": sum(1 for e in eligible if e["has_new_ready_value"]),
            "verified_authority_files": sum(1 for e in eligible if e["has_verified_authority"]),
            "value_change_fields": sum(
                1 for e in eligible for c in e["changes"] if c["before"]["value"] != c["preview"]["value"]
            ),
        },
        "eligible_rows": eligible,
        "held_rows_count": len(held),
        "held_excluded_counts": dict(sorted(held_reason_counts.items())),
        "pilot_ids": [p["file_id"] for p in pilot],
        "pilot": pilot,
        "live_state_counts": _state_counts(live),
        "preview_state_counts": _state_counts(preview),
        "eligible_digest": eligible_digest,
        "full_plan_digest": full_digest,
        # aliases used by CLI/scripts
        "plan_digest": eligible_digest,
    }


def execute_recovery_plan(
    db: V3Database,
    plan_digest: str,
    exact_file_ids: Sequence[str],
    *,
    permissions: Optional[SourcePermissions] = None,
    confirm: bool = False,
    max_files: int = 10,
    actor: str = "owner",
    exclude_ids: Optional[Iterable[str]] = None,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply only previewed ready-state resolver changes for exact approved IDs."""
    if not confirm:
        raise RecoveryHold("execution_requires_explicit_confirmation")
    if not str(plan_digest or "").strip():
        raise RecoveryHold("missing_plan_digest")
    raw_ids = [str(x).strip() for x in (exact_file_ids or [])]
    if not raw_ids or any(not x for x in raw_ids):
        raise RecoveryHold("exact_file_ids_required")
    if len(set(raw_ids)) != len(raw_ids):
        raise RecoveryHold("exact_file_ids_duplicate")
    max_files = max(1, min(int(max_files or 1), MAX_EXECUTION_IDS))
    if len(raw_ids) > MAX_EXECUTION_IDS:
        raise RecoveryHold(f"exact_file_ids_exceed_session_cap:max_{MAX_EXECUTION_IDS}")
    if len(raw_ids) > max_files:
        raise RecoveryHold(f"exact_file_ids_exceed_max_files:{max_files}")
    permissions = permissions or SourcePermissions.default()

    fresh = build_recovery_plan(db, permissions=permissions, exclude_ids=exclude_ids)
    if fresh.get("eligible_digest") != plan_digest:
        raise RecoveryHold("plan_digest_mismatch_replan_required")
    by_id = {str(e["file_id"]): e for e in fresh.get("eligible_rows") or []}
    bad: List[str] = []
    for fid in raw_ids:
        if fid not in by_id:
            bad.append(f"{fid}:not_in_eligible_plan")
    if bad:
        raise RecoveryHold("exact_file_ids_not_runnable:" + ";".join(bad[:10]))
    runnable = [by_id[fid] for fid in raw_ids]

    expected_by_id: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for entry in runnable:
        expected_by_id[entry["file_id"]] = {
            c["field"]: c["preview"] for c in entry["changes"]
        }

    now = utc_iso()
    job_id = job_id or f"mr-{now.replace(':', '').replace('-', '')}-{stable_fingerprint(plan_digest, canonical_json(sorted(raw_ids)))[:8]}"
    with db.writer() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO jobs(job_id, job_type, status, stage, total, created_utc, updated_utc, last_heartbeat_utc)
               VALUES (?,?,?,?,?,?,?,?)""",
            (job_id, "metadata_recovery_execute", "running", "preflight", len(runnable), now, now, now),
        )
        conn.execute(
            "UPDATE jobs SET status='running', stage='preflight', total=?, updated_utc=?, last_heartbeat_utc=? WHERE job_id=?",
            (len(runnable), now, now, job_id),
        )
        for idx, entry in enumerate(runnable):
            conn.execute(
                """INSERT OR REPLACE INTO job_items(job_id, file_id, item_index, status, stage, detail_json, updated_utc)
                   VALUES (?,?,?,?,?,?,?)""",
                (job_id, entry["file_id"], idx, "pending", "preflight",
                 canonical_json({"expected_fields": sorted(expected_by_id[entry["file_id"]])}), now),
            )

    processed = 0
    changed_rows: List[Dict[str, Any]] = []
    changed_fields = 0
    provenance_only_updates: List[Dict[str, str]] = []
    held_items: List[Dict[str, Any]] = []
    before_snapshot: Dict[str, Dict[str, Any]] = {}

    def record_journal(conn: sqlite3.Connection, entry: Mapping[str, Any]) -> int:
        cur = conn.execute(
            """INSERT INTO operation_journal(job_id, operation, file_id, before_parent_id, after_parent_id,
               before_path, after_path, status, detail_json, created_utc, updated_utc)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id, "metadata_recovery", str(entry.get("file_id") or ""), "", "", "", "",
                str(entry.get("status") or "recorded"), canonical_json(entry.get("detail") or {}),
                utc_iso(), utc_iso(),
            ),
        )
        return int(cur.lastrowid or 0)

    try:
        for entry in runnable:
            fid = str(entry["file_id"])
            expected = expected_by_id[fid]
            processed += 1
            # Read-only preflight immediately before the atomic per-file write.
            with db.reader() as conn:
                live_now = {
                    str(r["field_name"]): {
                        "value": str(r["value"] or ""),
                        "state": str(r["state"] or "missing"),
                        "confidence": str(r["confidence"] or ""),
                        "reason": str(r["reason"] or ""),
                        "revision": int(r["revision"] or 1),
                        "provenance_json": str(r["provenance_json"] or "[]"),
                    }
                    for r in conn.execute(
                        "SELECT field_name, value, state, confidence, reason, revision, provenance_json "
                        "FROM field_decisions WHERE file_id=?", (fid,)
                    ).fetchall()
                }
                pre_res = resolve_file(conn, fid, permissions=permissions, persist=False)
                for fld, exp in expected.items():
                    got = pre_res["fields"][fld]
                    semantic_got = {k: str(got.get(k) or "") for k in ("value", "state", "confidence", "reason")}
                    semantic_exp = {k: str(exp.get(k) or "") for k in ("value", "state", "confidence", "reason")}
                    if semantic_got != semantic_exp:
                        raise RecoveryHold(f"stale_preview_precondition:{fid}:{fld}")
                before_snapshot[fid] = {
                    f: live_now.get(f, {"value": "", "state": "missing", "confidence": "", "reason": "",
                                        "revision": 1, "provenance_json": "[]"})
                    for f in FIELDS
                }
            with db.writer() as conn:
                res = resolve_file(conn, fid, permissions=permissions, persist=True, actor=actor, updated_utc=utc_iso())
                actual_changes = {str(c["field"]): c for c in res.get("changes") or []}
                prov_only_this: List[str] = []
                # Any actual change must be expected semantically, or be provenance-only.
                for fld in FIELDS:
                    after_field = res["fields"][fld]
                    semantic_after = {k: str(after_field.get(k) or "") for k in ("value", "state", "confidence", "reason")}
                    live_before = before_snapshot[fid][fld]
                    semantic_before = {k: str(live_before.get(k) or "") for k in ("value", "state", "confidence", "reason")}
                    if fld in expected:
                        if semantic_after != {k: str(expected[fld].get(k) or "") for k in ("value", "state", "confidence", "reason")}:
                            raise RecoveryHold(f"readback_semantic_mismatch:{fid}:{fld}")
                    else:
                        if semantic_after != semantic_before:
                            raise RecoveryHold(f"unexpected_non_previewed_change:{fid}:{fld}")
                        if fld in actual_changes:
                            prov_only_this.append(fld)
                            provenance_only_updates.append({"file_id": fid, "field": fld})
                semantic_fields: List[str] = []
                for fld, exp in expected.items():
                    after_field = res["fields"][fld]
                    after_sem = {k: str(after_field.get(k) or "") for k in ("value", "state", "confidence", "reason")}
                    before_sem = {k: str(before_snapshot[fid][fld].get(k) or "") for k in ("value", "state", "confidence", "reason")}
                    if after_sem != before_sem:
                        semantic_fields.append(fld)
                changed_fields += len(semantic_fields)
                journey = record_journal(conn, {
                    "file_id": fid,
                    "status": "verified" if semantic_fields or provenance_only_updates else "no_change",
                    "detail": {
                        "plan_digest": plan_digest,
                        "changed_fields": semantic_fields,
                        "expected_changes": expected,
                        "before": before_snapshot[fid],
                        "after": {f: {k: res["fields"][f][k] for k in ("value", "state", "confidence", "reason")} for f in FIELDS},
                        "provenance_only_fields": prov_only_this,
                        "readback_verified": True,
                    },
                })
                row_out = {
                    "file_id": fid,
                    "role": entry.get("role", ""),
                    "file_name": entry.get("file_name", ""),
                    "changed_fields": semantic_fields,
                    "changes": [
                        {
                            "field": fld,
                            "before": {k: before_snapshot[fid][fld].get(k, "") for k in ("value", "state", "confidence", "reason")},
                            "after": {k: res["fields"][fld].get(k, "") for k in ("value", "state", "confidence", "reason")},
                        }
                        for fld in semantic_fields
                    ],
                    "journal_id": journey,
                }
                if semantic_fields:
                    changed_rows.append(row_out)
                conn.execute(
                    "UPDATE job_items SET status=?, stage='verified', detail_json=?, updated_utc=? WHERE job_id=? AND file_id=?",
                    ("verified" if semantic_fields else "no_change", canonical_json(row_out), utc_iso(), job_id, fid),
                )
                conn.execute(
                    "UPDATE jobs SET processed=?, succeeded=?, failed=?, held=?, stage=?, updated_utc=?, last_heartbeat_utc=?, progress_json=? WHERE job_id=?",
                    (processed, len(changed_rows), len(held_items), len(held_items), "applying",
                     utc_iso(), utc_iso(),
                     canonical_json({"total": len(runnable), "processed": processed, "changed_files": len(changed_rows),
                                     "changed_fields": changed_fields}), job_id),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                    (job_id, f"item_{processed}", canonical_json({"processed": processed, "file_id": fid,
                                                                  "changed_fields": semantic_fields}), utc_iso()),
                )
        # Final durable readback through field_decisions.
        with db.reader() as conn:
            readback_ok = True
            for entry in runnable:
                fid = str(entry["file_id"])
                for fld, exp in expected_by_id[fid].items():
                    row = conn.execute(
                        "SELECT value, state, confidence, reason FROM field_decisions WHERE file_id=? AND field_name=?",
                        (fid, fld),
                    ).fetchone()
                    if not row or any(
                        str(row[k] or "") != str(exp.get(k) or "")
                        for k in ("value", "state", "confidence", "reason")
                    ):
                        readback_ok = False
        if not readback_ok:
            raise RecoveryHold("final_readback_mismatch")
        manifest_id = "rb-mr-" + stable_fingerprint("metadata_recovery_manifest", job_id, plan_digest, canonical_json(sorted(raw_ids)))[:24]
        manifest = {
            "manifest_id": manifest_id,
            "job_id": job_id,
            "plan_digest": plan_digest,
            "actor": actor,
            "created_utc": utc_iso(),
            "exact_file_ids": raw_ids,
            "changed_rows": changed_rows,
            "provenance_only_updates": provenance_only_updates,
            "before_field_decisions": before_snapshot,
            "note": "Review-only before-state manifest. No automatic rollback is provided; do not overwrite later user edits or locks.",
        }
        with db.writer() as conn:
            conn.execute(
                """INSERT INTO rollback_manifests(manifest_id, job_id, status, created_utc, manifest_json)
                   VALUES (?,?,?,?,?) ON CONFLICT(manifest_id) DO UPDATE SET status=excluded.status, manifest_json=excluded.manifest_json""",
                (manifest_id, job_id, "applied", manifest["created_utc"], canonical_json(manifest)),
            )
            conn.execute(
                "UPDATE jobs SET status='completed', stage='completed', processed=?, succeeded=?, failed=?, held=?, updated_utc=?, last_heartbeat_utc=?, progress_json=? WHERE job_id=?",
                (processed, len(changed_rows), 0, 0, utc_iso(), utc_iso(),
                 canonical_json({"total": len(runnable), "processed": processed, "changed_files": len(changed_rows),
                                 "changed_fields": changed_fields}), job_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                (job_id, "completed", canonical_json({
                    "processed": processed, "changed_files": len(changed_rows),
                    "changed_fields": changed_fields, "readback_verified": True,
                }), utc_iso()),
            )
        return {
            "job_id": job_id,
            "status": "completed",
            "plan_digest": plan_digest,
            "requested": len(runnable),
            "processed": processed,
            "changed_files": len(changed_rows),
            "changed_fields": changed_fields,
            "changed_rows": changed_rows,
            "provenance_only_updates": provenance_only_updates,
            "readback_verified": True,
            "rollback_manifest_id": manifest_id,
            "exact_file_ids": raw_ids,
            "auto_action": "none_no_drive_or_sheet_write",
        }
    except Exception as exc:
        with db.writer() as conn:
            conn.execute(
                "UPDATE jobs SET status='failed', error_text=?, updated_utc=? WHERE job_id=?",
                (str(exc)[:500], utc_iso(), job_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                (job_id, "interrupted", canonical_json({
                    "processed": processed, "changed_files": len(changed_rows),
                    "changed_fields": changed_fields, "error": str(exc)[:300],
                }), utc_iso()),
            )
        raise
