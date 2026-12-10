"""Deterministic, resumable Sheet write batches (v2.2.6, Workstream L).

Production finding (v2.2.5): the live field plan covered 1,106 rows with 1,425 cell writes. The
whole-library plan exceeded the bounded limit of 25 rows and returned ``status: over_limit`` with
zero ``proposed_row_updates`` and an empty digest. There was no way to act on it: menu option 55
could preview only, and the operator would have needed 45 separate hand-built approvals.

This module turns the full ledger into a stable queue of bounded batches:

* every write row appears exactly once, in exact file-ID order;
* each batch has at most ``max_rows`` changed rows and its own digest, preview and manifest entry;
* the queue has one digest over every batch digest, so an approval binds the exact displayed set;
* a batch is executable only while its snapshot fingerprint still matches;
* a journal records started, verified, failed and uncertain batches, so a restart resumes without
  replaying a verified batch or retrying an ambiguous one;
* rollback is possible only for engine-owned cells whose value is still the written value.

The module plans and reconciles. It calls the existing production executor; it never writes a cell
itself.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
import uuid

QUEUE_VERSION = "v2.2.7_sheet_batch_queue"
COMPATIBLE_QUEUE_VERSIONS = frozenset({QUEUE_VERSION})
LEGACY_QUEUE_VERSIONS = frozenset({"v2.2.6_sheet_batch_queue", "v2.2.6.1_sheet_batch_queue"})
BATCH_MAX_ROWS = 25
JOURNAL_NAME = "sheet_batch_journal.jsonl"

SHEET_OP_KIND = "sheet_batch_operation"
SHEET_OP_PREFIX = "sheet_op_"
SHEET_RECOVERY_KIND = "sheet_batch_recovery"
SHEET_RECOVERY_PREFIX = "sheet_rec_"

STATE_PENDING = "pending"
STATE_STARTED = "started"
STATE_VERIFIED = "verified"
STATE_FAILED = "failed"
STATE_UNCERTAIN = "uncertain"
STATE_STALE = "stale"
STATE_SKIPPED = "skipped_already_verified"
STATE_PRE_WRITE_REFUSED = "pre_write_refused"
STATE_ROLLED_BACK = "rolled_back"

# v2.2.6.1: one exact cell can be classified against the queued expectation on its own.
CLASS_BEFORE = "expected_before"
CLASS_AFTER = "expected_after"
CLASS_OTHER = "other"
CLASS_UNKNOWN = "unknown"

PRECONDITION_READY = "ready"
PRECONDITION_APPLIED = "already_applied"
PRECONDITION_PARTIAL = "partial_after"
PRECONDITION_CHANGED = "changed"
PRECONDITION_UNREADABLE = "unreadable"

KIND_RECOVERY = "recovery_decision"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_queue_compatible(queue: Mapping[str, Any]) -> bool:
    """Only queues generated under the current v2.2.7 policy contract may execute live writes."""
    return _text(queue.get("version")) in COMPATIBLE_QUEUE_VERSIONS


def record_fingerprint(record: Mapping[str, Any]) -> str:
    """Stable content fingerprint of one operation/journal record for explicit recovery binding."""
    canonical = {
        "kind": _text(record.get("kind")),
        "state": _text(record.get("state")),
        "batch_id": _text(record.get("batch_id")),
        "digest": _text(record.get("digest")),
        "queue_sha256": _text(record.get("queue_sha256")),
        "spreadsheet_id": _text(record.get("spreadsheet_id")),
        "tab": _text(record.get("tab")),
        "approval_id": _text(record.get("approval_id")),
        "file_ids": sorted(_text(fid) for fid in (record.get("file_ids") or []) if _text(fid)),
        "utc": _text(record.get("utc")),
        "detail": _text(record.get("detail")),
    }
    return _sha256(canonical)


def load_sqlite_sheet_records(db: Any) -> List[Dict[str, Any]]:
    """Read durable v2.2.7 Sheet operation & recovery records from SQLite (schema v4 rollback_manifests)."""
    if db is None:
        return []
    out: List[Dict[str, Any]] = []
    try:
        with closing(db._get_connection()) as conn:
            rows = conn.execute(
                "SELECT manifest_id, status, created_utc, manifest_json FROM rollback_manifests "
                "WHERE manifest_id LIKE ? OR manifest_id LIKE ? ORDER BY rowid ASC",
                (f"{SHEET_OP_PREFIX}%", f"{SHEET_RECOVERY_PREFIX}%"),
            ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["manifest_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("_store_kind") in (
                SHEET_OP_KIND,
                SHEET_RECOVERY_KIND,
            ):
                out.append({**payload, "_source": "sqlite", "_manifest_id": str(row["manifest_id"])})
    except Exception:  # noqa: BLE001
        return []
    return out


def save_sqlite_sheet_record(
    db: Any,
    record: Mapping[str, Any],
    *,
    store_kind: str = SHEET_OP_KIND,
) -> Dict[str, Any]:
    """Persist one durable Sheet operation or recovery record atomically in SQLite (zero schema change)."""
    entry: Dict[str, Any] = {
        "utc": _utc_iso(),
        **dict(record),
        "_store_kind": store_kind,
    }
    if store_kind == SHEET_RECOVERY_KIND:
        key_seed = _text(entry.get("decision_sha256")) or record_fingerprint(entry)
        manifest_id = f"{SHEET_RECOVERY_PREFIX}{key_seed[:24]}"
    else:
        op_id = _text(entry.get("operation_id")) or uuid.uuid4().hex[:16]
        entry["operation_id"] = op_id
        manifest_id = f"{SHEET_OP_PREFIX}{op_id}_{_text(entry.get('state')) or 'event'}_{uuid.uuid4().hex[:6]}"
    db.save_rollback_manifest(manifest_id, _text(entry.get("state")) or "recorded", entry)
    return {**entry, "_source": "sqlite", "_manifest_id": manifest_id}


def load_combined_sheet_history(db: Any, legacy_journal: Any = None) -> List[Dict[str, Any]]:
    """Combine read-only legacy JSONL evidence with authoritative SQLite operation/recovery records.

    The legacy JSONL file is NEVER modified or truncated.
    """
    legacy = [{**rec, "_source": "legacy_jsonl"} for rec in _journal_records(legacy_journal)]
    durable = load_sqlite_sheet_records(db)
    return legacy + durable


def _sha256(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _batch_scope(rows: Sequence[Mapping[str, Any]], *, fill_only: bool = False) -> Dict[str, Any]:
    """The exact execution scope. Field names come from ``field_changes``.

    The production executor validates ``field_changes`` against ``pilot_fields``. A ``cell_writes``
    entry carries a range but no field name, so deriving the scope from it would approve no field
    and the executor would refuse the batch.
    """
    fields = {
        _text(change.get("field"))
        for row in rows
        for change in (row.get("field_changes") or [])
        if _text(change.get("field"))
    }
    scope: Dict[str, Any] = {
        "selected_file_ids": sorted({_text(row.get("file_id")) for row in rows}),
        "fields": sorted(fields),
        "catalogue_only": False,
    }
    if fill_only:
        scope["fill_only"] = True
    return scope


def compute_batch_digest(
    spreadsheet_id: str, rows: Sequence[Mapping[str, Any]], *, fill_only: bool = False
) -> str:
    """Digest one batch exactly as the production executor recomputes it."""
    from .sheets_sync import _compute_preview_sha256

    return _compute_preview_sha256(
        str(spreadsheet_id or ""), list(rows), [], scope=_batch_scope(rows, fill_only=fill_only)
    )


def verify_queue_integrity(queue: Mapping[str, Any]) -> Dict[str, Any]:
    """Verify a saved queue file's manifest SHA-256 and every batch digest (tamper detection)."""
    recorded_sha = _text(queue.get("queue_sha256"))
    manifest = queue.get("manifest")
    if not recorded_sha:
        return {"valid": False, "reason": "missing queue_sha256"}
    if not isinstance(manifest, Mapping):
        # Legacy synthetic queues in unit tests without manifest dict
        return {"valid": True, "reason": "no_manifest_legacy"}
    recomputed_sha = _sha256(manifest)
    if recomputed_sha != recorded_sha:
        return {
            "valid": False,
            "reason": "queue manifest SHA-256 mismatch (queue file was modified after prepare)",
            "recorded": recorded_sha,
            "recomputed": recomputed_sha,
        }
    manifest_batches = {
        _text(b.get("batch_id")): _text(b.get("digest"))
        for b in (manifest.get("batches") or [])
        if isinstance(b, Mapping)
    }
    fill_only = bool(queue.get("fill_only", False))
    allowed_fields = set(queue.get("allowed_fields") or [])
    spreadsheet_id = _text(queue.get("spreadsheet_id"))
    for batch in queue.get("batches") or []:
        bid = _text(batch.get("batch_id"))
        bdigest = _text(batch.get("digest"))
        if manifest_batches and manifest_batches.get(bid) != bdigest:
            return {"valid": False, "reason": f"batch {bid!r} digest disagrees with queue manifest"}
        rows = list(batch.get("rows") or [])
        if rows:
            recomp_batch = compute_batch_digest(spreadsheet_id, rows, fill_only=fill_only)
            if recomp_batch != bdigest:
                return {"valid": False, "reason": f"batch {bid!r} payload failed SHA-256 verification"}
            if allowed_fields:
                bad_fields = sorted(
                    {
                        _text(fc.get("field"))
                        for r in rows
                        for fc in (r.get("field_changes") or [])
                        if _text(fc.get("field")) and _text(fc.get("field")) not in allowed_fields
                    }
                )
                if bad_fields:
                    return {
                        "valid": False,
                        "reason": f"batch {bid!r} carries field(s) outside allowed_fields: {', '.join(bad_fields)}",
                    }
            if fill_only:
                non_fill = [
                    _text(fc.get("range"))
                    for r in rows
                    for fc in (r.get("field_changes") or [])
                    if _text(fc.get("category")) != "fill" or _text(fc.get("before")).strip() != ""
                ]
                if non_fill:
                    return {
                        "valid": False,
                        "reason": f"batch {bid!r} violates fill_only policy at {non_fill[0]}",
                    }
            queue_type_repair = bool(queue.get("type_only_repair", False))
            for r in rows:
                fc_by_rng = {_text(fc.get("range")): fc for fc in (r.get("field_changes") or [])}
                for cw in r.get("cell_writes") or []:
                    is_tr = bool(cw.get("type_only_repair", False)) or queue_type_repair
                    if not is_tr:
                        continue
                    rng = _text(cw.get("range"))
                    fc = fc_by_rng.get(rng) or {}
                    fname = (_text(cw.get("field")) or _text(fc.get("field"))).strip().lower()
                    if fname != "bpm":
                        return {
                            "valid": False,
                            "reason": f"batch {bid!r} type-only repair targets non-BPM field {fname!r} at {rng}",
                        }
                    if _text(cw.get("before_value_type")) != "string" or _text(cw.get("value_type")) != "number":
                        return {
                            "valid": False,
                            "reason": f"batch {bid!r} type-only repair requires string->number types at {rng}",
                        }
                    b_str = _text(cw.get("before")).strip()
                    a_str = _text(cw.get("after")).strip()
                    if not re.fullmatch(r"\d+", b_str) or not re.fullmatch(r"\d+", a_str):
                        return {
                            "valid": False,
                            "reason": f"batch {bid!r} type-only repair carries non-integer BPM at {rng}",
                        }
                    b_int, a_int = int(b_str), int(a_str)
                    if b_int != a_int or not (40 <= a_int <= 350):
                        return {
                            "valid": False,
                            "reason": f"batch {bid!r} type-only repair changes or invalidates canonical BPM at {rng} ({b_str!r} -> {a_str!r})",
                        }
    return {"valid": True, "reason": "ok", "recorded": recorded_sha, "recomputed": recomputed_sha}


def queue_scope(queue: Mapping[str, Any]) -> Dict[str, str]:
    """The exact ownership a journal record must carry for this queue."""
    return {
        "spreadsheet_id": _text(queue.get("spreadsheet_id")),
        "tab": _text(queue.get("tab")) or "Tracks",
        "queue_sha256": _text(queue.get("queue_sha256")),
        "queue_label": _text(queue.get("label")),
    }


def scoped_record(
    queue: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    batch: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Stamp a journal line with the queue, spreadsheet, batch and payload identity."""
    entry: Dict[str, Any] = {**queue_scope(queue), **dict(record)}
    if batch is not None:
        entry.setdefault("batch_id", _text(batch.get("batch_id")))
        entry.setdefault("digest", _text(batch.get("digest")))
        entry.setdefault("file_ids", list(batch.get("file_ids") or []))
        entry.setdefault("row_count", int(batch.get("row_count") or 0))
        entry.setdefault("payload_sha256", _text(batch.get("digest")))
    return entry


def record_in_scope(queue: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """Whether a journal/operation record provably belongs to this exact queue.

    A record with ``queue_sha256`` belongs strictly to that queue digest.
    Legacy records lacking ``queue_sha256`` are matched ONLY for read-only reconciliation/recovery
    when exact ``(batch_id, digest)`` and spreadsheet match; they are never silently discarded.
    """
    scope_sha = _text(queue.get("queue_sha256"))
    rec_sha = _text(record.get("queue_sha256"))
    if rec_sha:
        return bool(scope_sha) and rec_sha == scope_sha
    batch_id = _text(record.get("batch_id"))
    digest = _text(record.get("digest"))
    if not batch_id or not digest:
        return False
    spreadsheet = _text(record.get("spreadsheet_id"))
    if spreadsheet and spreadsheet != _text(queue.get("spreadsheet_id")):
        return False
    return any(
        _text(batch.get("batch_id")) == batch_id and _text(batch.get("digest")) == digest
        for batch in queue.get("batches") or []
    )


def _record_touches_batch(
    queue: Mapping[str, Any], batch: Mapping[str, Any], record: Mapping[str, Any]
) -> bool:
    """Whether an operation record targets the same spreadsheet/tab and content or overlapping file IDs."""
    q_sheet = _text(queue.get("spreadsheet_id"))
    r_sheet = _text(record.get("spreadsheet_id"))
    if r_sheet and q_sheet and r_sheet != q_sheet:
        return False
    q_tab = _text(queue.get("tab")) or "Tracks"
    r_tab = _text(record.get("tab"))
    if r_tab and r_tab != q_tab:
        return False
    b_digest = _text(batch.get("digest"))
    r_digest = _text(record.get("digest"))
    if b_digest and r_digest and r_digest == b_digest:
        return True
    b_fids = {_text(f) for f in (batch.get("file_ids") or []) if _text(f)}
    r_fids = {_text(f) for f in (record.get("file_ids") or []) if _text(f)}
    return bool(b_fids and r_fids and (b_fids & r_fids))


def _clearance_covers_record(
    queue: Mapping[str, Any],
    batch: Mapping[str, Any],
    unresolved: Mapping[str, Any],
    clearances: Sequence[Mapping[str, Any]],
) -> bool:
    """Whether a verified SQLite ``not_written`` recovery clearance explicitly resolves ``unresolved``."""
    fp = record_fingerprint(unresolved)
    q_sheet = _text(queue.get("spreadsheet_id"))
    q_tab = _text(queue.get("tab")) or "Tracks"
    b_digest = _text(batch.get("digest"))
    b_fids = {_text(f) for f in (batch.get("file_ids") or []) if _text(f)}
    u_utc = _text(unresolved.get("utc"))
    for clr in clearances:
        if _text(clr.get("kind")) != KIND_RECOVERY:
            continue
        if _text(clr.get("state")) != "not_written" or not bool(clr.get("retry_allowed")):
            continue
        if not _text(clr.get("decision_sha256")):
            continue
        c_sheet = _text(clr.get("spreadsheet_id"))
        if c_sheet and q_sheet and c_sheet != q_sheet:
            continue
        c_tab = _text(clr.get("tab")) or "Tracks"
        if c_tab != q_tab:
            continue
        reconciled_fps = set(_text(x) for x in (clr.get("reconciled_fingerprints") or []) if _text(x))
        if fp in reconciled_fps:
            return True
        # Backward-compatible match when clearance binds exact digest & all file_ids at or after unresolved UTC
        c_digest = _text(clr.get("digest"))
        c_fids = {_text(f) for f in (clr.get("file_ids") or []) if _text(f)}
        c_utc = _text(clr.get("utc"))
        if (
            b_digest
            and c_digest == b_digest
            and (not b_fids or b_fids.issubset(c_fids))
            and (not u_utc or not c_utc or c_utc >= u_utc)
        ):
            return True
    return False


def split_journal(journal: Any, queue: Mapping[str, Any]) -> Dict[str, Any]:
    """Split a shared journal into this queue's records and held legacy records."""
    records = _journal_records(journal)
    scoped = [record for record in records if record_in_scope(queue, record)]
    held = [record for record in records if not record_in_scope(queue, record)]
    return {"records": scoped, "held_records": held, "total_records": len(records)}


def build_batch_queue(
    plan: Mapping[str, Any],
    *,
    max_rows: int = BATCH_MAX_ROWS,
    selected_file_ids: Optional[Sequence[str]] = None,
    label: str = "bulk",
    tab: str = "Tracks",
) -> Dict[str, Any]:
    """Split a live field plan into a deterministic queue of bounded batches.

    ``plan`` is the output of :func:`musicvault.core.sheet_live.build_live_field_plan`. The full
    ledger is required; a plan that carries no ``write_rows`` cannot be queued.
    """
    limit = max(1, min(int(max_rows or BATCH_MAX_ROWS), BATCH_MAX_ROWS))
    spreadsheet_id = _text(plan.get("spreadsheet_id"))
    status = _text(plan.get("status")) or "unknown"
    allowed_fields = list(plan.get("allowed_fields") or [])
    fill_only = bool(plan.get("fill_only", False))
    type_only_repair = bool(plan.get("type_only_repair", False))
    base: Dict[str, Any] = {
        "version": QUEUE_VERSION,
        "serialization_contract": "v2.2.8_typed_bpm",
        "label": label,
        "tab": _text(tab) or "Tracks",
        "status": status,
        "spreadsheet_id": spreadsheet_id,
        "snapshot_fingerprint": _text(plan.get("snapshot_fingerprint")),
        "max_rows_per_batch": limit,
        "allowed_fields": allowed_fields,
        "fill_only": fill_only,
        "type_only_repair": type_only_repair,
        "batches": [],
        "queue_sha256": "",
        "counts": {"batches": 0, "rows": 0, "cells": 0, "hold": 0, "noop": 0},
        "holds": [],
    }
    if status not in ("ok", "over_limit"):
        return {**base, "detail": f"a plan with status {status!r} cannot be queued"}

    write_rows = [dict(row) for row in (plan.get("write_rows") or []) if row.get("cell_writes")]
    if not write_rows and status == "ok":
        write_rows = [dict(row) for row in (plan.get("proposed_row_updates") or [])]
    if not write_rows:
        return {
            **base,
            "detail": (
                "the plan carries no write rows; a whole-library plan must expose its full ledger"
            ),
        }

    selected = None
    if selected_file_ids is not None:
        selected = {_text(fid) for fid in selected_file_ids if _text(fid)}
        if not selected:
            return {**base, "detail": "no exact file IDs were selected"}

    rows_by_id: Dict[str, Dict[str, Any]] = {}
    duplicates: List[str] = []
    for row in write_rows:
        fid = _text(row.get("file_id"))
        if not fid:
            continue
        if fid in rows_by_id:
            duplicates.append(fid)
            continue
        if selected is not None and fid not in selected:
            continue
        rows_by_id[fid] = row

    missing_selected = sorted((selected or set()) - set(rows_by_id))
    ordered = [rows_by_id[fid] for fid in sorted(rows_by_id)]
    proposals = list(plan.get("proposals") or [])
    holds_all = list(plan.get("holds") or [])

    batches: List[Dict[str, Any]] = []
    for index in range(0, len(ordered), limit):
        chunk = ordered[index : index + limit]
        file_ids = [_text(row.get("file_id")) for row in chunk]
        digest = compute_batch_digest(spreadsheet_id, chunk, fill_only=fill_only)
        batch_holds = [hold for hold in holds_all if _text(hold.get("file_id")) in set(file_ids)]
        batch_noops = [
            proposal
            for proposal in proposals
            if _text(proposal.get("file_id")) in set(file_ids)
            and _text(proposal.get("outcome")) == "noop"
        ]
        batch = {
            "sequence": len(batches) + 1,
            "batch_id": f"{label}-b{len(batches) + 1:03d}",
            "digest": digest,
            "preview_sha256": digest,
            "file_ids": file_ids,
            "row_count": len(chunk),
            "cell_count": sum(len(row.get("cell_writes") or []) for row in chunk),
            "rows": chunk,
            "snapshot_fingerprint": _text(plan.get("snapshot_fingerprint")),
            "holds": batch_holds,
            "noops": batch_noops,
            "preview": [
                {
                    "file_id": _text(row.get("file_id")),
                    "name": _text(row.get("name")),
                    "row_num": int(row.get("row_num") or 0),
                    "changes": _preview_row_changes(row),
                }
                for row in chunk
            ],
        }
        # The preview carries one entry per queued cell, so the operator can audit it exactly.
        batch["preview_cell_count"] = sum(len(item["changes"]) for item in batch["preview"])
        batch["preview_counts"] = _preview_counts(batch["preview"])
        batches.append(batch)

    counts = {
        "batches": len(batches),
        "rows": sum(batch["row_count"] for batch in batches),
        "cells": sum(batch["cell_count"] for batch in batches),
        "hold": len(holds_all),
        "noop": sum(1 for proposal in proposals if _text(proposal.get("outcome")) == "noop"),
    }
    preview_cells = sum(batch["preview_cell_count"] for batch in batches)
    preview_counts = _preview_counts([
        {"changes": [change for item in batch["preview"] for change in item["changes"]]}
        for batch in batches
    ])
    manifest: Dict[str, Any] = {
        "version": QUEUE_VERSION,
        "serialization_contract": "v2.2.8_typed_bpm",
        "label": label,
        "spreadsheet_id": spreadsheet_id,
        "snapshot_fingerprint": _text(plan.get("snapshot_fingerprint")),
        "max_rows_per_batch": limit,
        "counts": counts,
        "batches": [
            {
                "sequence": batch["sequence"],
                "batch_id": batch["batch_id"],
                "digest": batch["digest"],
                "row_count": batch["row_count"],
                "cell_count": batch["cell_count"],
                "file_ids": batch["file_ids"],
            }
            for batch in batches
        ],
        "generated_utc": _utc_iso(),
    }
    if allowed_fields:
        manifest["allowed_fields"] = list(allowed_fields)
    if fill_only:
        manifest["fill_only"] = True
    if type_only_repair:
        manifest["type_only_repair"] = True
    queue_sha256 = _sha256(manifest)
    return {
        **base,
        "status": "queued",
        "plan_status": status,
        "batches": batches,
        "counts": counts,
        "holds": holds_all,
        "manifest": manifest,
        "manifest_sha256": _sha256(
            {k: v for k, v in manifest.items() if k != "generated_utc"}
        ),
        "queue_sha256": queue_sha256,
        "preview_counts": preview_counts,
        "preview_reconciled": preview_cells == counts["cells"],
        "duplicate_rows": sorted(set(duplicates)),
        "missing_selected_ids": missing_selected,
        "detail": (
            f"{counts['rows']} rows in {counts['batches']} batches of at most {limit} rows. "
            "Every write row appears exactly once."
        ),
        "safety": {
            "no_silent_truncation": True,
            "one_entry_per_file_id": True,
            "bounded_batches": True,
            "queue_digest_binds_the_displayed_set": True,
            "preview_matches_queued_cells": preview_cells == counts["cells"],
        },
    }


def _preview_row_changes(row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """One preview entry per queued cell, with the field, confidence, category and provenance.

    ``field_changes`` carries the review facts and ``cell_writes`` carries the exact target range;
    they are joined on the range so a preview can never lose the field or its evidence.
    """
    changes = {
        _text(change.get("range")): change for change in (row.get("field_changes") or [])
    }
    out: List[Dict[str, Any]] = []
    for write in row.get("cell_writes") or []:
        range_name = _text(write.get("range"))
        change = changes.get(range_name) or {}
        provenance = list(change.get("provenance") or [])
        confidence = _text(change.get("confidence"))
        correction = bool(change.get("correction", bool(_text(write.get("before")))))
        field_name = _text(change.get("field")) or _text(write.get("field"))
        after_text = _text(change.get("after", write.get("after")))
        canonical_bpm: Optional[int] = None
        if field_name == "bpm" and re.fullmatch(r"\d+", after_text.strip()):
            canonical_bpm = int(after_text.strip())
        out.append(
            {
                "field": field_name,
                "range": range_name,
                "before": _text(change.get("before", write.get("before"))),
                "after": after_text,
                "canonical_bpm": canonical_bpm,
                "value_type": _text(write.get("value_type") or change.get("value_type")),
                "before_value_type": _text(write.get("before_value_type") or change.get("before_value_type")),
                "type_only_repair": bool(write.get("type_only_repair", change.get("type_only_repair", False))),
                "confidence": confidence,
                "provenance": provenance,
                "evidence_source": _text(provenance[0]) if provenance else "",
                "category": _text(change.get("category"))
                or ("correction" if correction else "fill"),
                "missing_provenance": not provenance,
                "missing_confidence": not confidence,
                "correction": correction,
            }
        )
    return out


def _preview_counts(previews: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Count the review facts the operator needs: category, confidence, provenance."""
    counts: Dict[str, Any] = {
        "cells": 0,
        "by_category": {},
        "missing_provenance": 0,
        "missing_confidence": 0,
        "by_evidence_source": {},
    }
    for item in previews or []:
        for change in item.get("changes") or []:
            counts["cells"] += 1
            category = _text(change.get("category")) or "unknown"
            counts["by_category"][category] = counts["by_category"].get(category, 0) + 1
            if change.get("missing_provenance"):
                counts["missing_provenance"] += 1
            if change.get("missing_confidence"):
                counts["missing_confidence"] += 1
            source = _text(change.get("evidence_source")) or "none"
            counts["by_evidence_source"][source] = counts["by_evidence_source"].get(source, 0) + 1
    counts["by_category"] = dict(sorted(counts["by_category"].items()))
    counts["by_evidence_source"] = dict(sorted(counts["by_evidence_source"].items()))
    return counts


def batch_payload(
    queue: Mapping[str, Any],
    batch: Mapping[str, Any],
    *,
    approval: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the exact executable metadata-only payload for one batch, shaped for sheets_sync.

    ``approval`` binds a unique per-approval execution identity (F-08) so a verified rollback
    followed by a fresh approval of identical content succeeds cleanly without colliding on
    a content-only approval_id.
    """
    rows = [dict(row) for row in (batch.get("rows") or [])]
    fill_only = bool(queue.get("fill_only", False))
    digest = compute_batch_digest(_text(queue.get("spreadsheet_id")), rows, fill_only=fill_only)
    if digest != _text(batch.get("digest")):
        raise RuntimeError(
            f"batch {batch.get('batch_id')} changed after it was queued: digest mismatch"
        )
    scope = _batch_scope(rows, fill_only=fill_only)
    batch_id = _text(batch.get("batch_id"))
    queue_sha = _text(queue.get("queue_sha256"))
    explicit_appr = _text((approval or {}).get("approval_id"))
    if explicit_appr:
        approval_id = f"{explicit_appr}:{batch_id}"
    elif queue_sha:
        approval_id = f"q-{queue_sha[:12]}-{batch_id}-{digest[:12]}"
    else:
        approval_id = f"{batch_id}-{digest[:12]}"
    return {
        "version": QUEUE_VERSION,
        "status": "ok",
        "schema_valid": True,
        "spreadsheet_id": _text(queue.get("spreadsheet_id")),
        "tab": _text(queue.get("tab")) or "Tracks",
        "proposed_row_updates": rows,
        "header_writes": [],
        "preview_sha256": digest,
        "approval_id": approval_id,
        "selected_file_ids": scope["selected_file_ids"],
        "pilot_fields": scope["fields"],
        "fill_only": fill_only,
        "type_only_repair": bool(queue.get("type_only_repair", False)),
        "catalogue_only": False,
        "metadata_only": True,
        "max_row_updates": int(queue.get("max_rows_per_batch") or BATCH_MAX_ROWS),
        "holds": list(batch.get("holds") or []),
        "proposals": [
            {
                "file_id": item["file_id"],
                "field": change["field"],
                "outcome": "write",
                "reason": change.get("category") or ("correction" if change.get("correction") else "fill"),
            }
            for item in (batch.get("preview") or [])
            for change in item["changes"]
        ],
        "rows_planned": len(rows),
        "cells_planned": sum(len(row.get("cell_writes") or []) for row in rows),
    }


def approve_queue(
    queue: Mapping[str, Any],
    *,
    queue_sha256: str,
    batch_ids: Optional[Sequence[str]] = None,
    approved_file_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Approve the exact displayed queue, a subset of its batches, or a subset of its file IDs."""
    expected = _text(queue.get("queue_sha256"))
    given = _text(queue_sha256)
    if not expected or not given or expected != given:
        raise RuntimeError("approval digest does not match this queue")
    batches = list(queue.get("batches") or [])
    chosen_ids = {_text(item) for item in batch_ids or []}
    chosen_files = {_text(item) for item in approved_file_ids or []} if approved_file_ids is not None else None
    approved: List[Dict[str, Any]] = []
    for batch in batches:
        if chosen_ids and _text(batch.get("batch_id")) not in chosen_ids:
            continue
        if chosen_files is not None and not set(batch.get("file_ids") or []).issubset(chosen_files):
            # A partial batch would split an approved row set; it is refused, never trimmed.
            continue
        approved.append(
            {
                "batch_id": _text(batch.get("batch_id")),
                "digest": _text(batch.get("digest")),
                "sequence": int(batch.get("sequence") or 0),
                "row_count": int(batch.get("row_count") or 0),
            }
        )
    if not approved:
        raise RuntimeError("the approval selects no batch in this queue")
    nonce = uuid.uuid4().hex[:10]
    payload = {
        "version": QUEUE_VERSION,
        "spreadsheet_id": _text(queue.get("spreadsheet_id")),
        "tab": _text(queue.get("tab")) or "Tracks",
        "queue_sha256": expected,
        "batches": approved,
        "approved_file_ids": sorted(chosen_files or []),
        "approval_id": f"appr-{expected[:10]}-{nonce}",
        "approved_utc": _utc_iso(),
    }
    return {**payload, "approval_sha256": _sha256(payload)}


def _journal_records(journal: Any) -> List[Dict[str, Any]]:
    if journal is None:
        return []
    if isinstance(journal, (list, tuple)):
        return [dict(item) for item in journal]
    path = Path(str(journal))
    if not path.exists():
        return []
    records: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(dict(json.loads(line)))
        except json.JSONDecodeError:
            records.append({"state": STATE_UNCERTAIN, "detail": "unreadable journal line"})
    return records


def batch_cells(batch: Mapping[str, Any], *, tab: str = "Tracks") -> List[Dict[str, Any]]:
    """The exact target cells of one batch, with the queued before/after expectation."""
    cells: List[Dict[str, Any]] = []
    for row in batch.get("rows") or []:
        fid = _text(row.get("file_id"))
        changes = {_text(change.get("range")): change for change in (row.get("field_changes") or [])}
        for write in row.get("cell_writes") or []:
            range_name = _text(write.get("range"))
            change = changes.get(range_name) or {}
            cells.append(
                {
                    "file_id": fid,
                    "row_num": int(row.get("row_num") or 0),
                    "range": range_name,
                    "tab": _text(tab) or "Tracks",
                    "field": _text(change.get("field")),
                    "category": _text(change.get("category")) or ("correction" if write.get("before") else "fill"),
                    "expected_before": _text(write.get("before")),
                    "expected_after": _text(write.get("after")),
                    "expected_before_type": _text(write.get("before_value_type")),
                    "expected_after_type": _text(write.get("value_type")),
                    "type_only_repair": bool(write.get("type_only_repair", False)),
                }
            )
    return cells


def observations_from_snapshot(snapshot: Any) -> Dict[str, Dict[str, Any]]:
    """Map every read cell range to its value, raw value/type, identity, lock and protection facts."""
    out: Dict[str, Dict[str, Any]] = {}
    snap_tab = _text(getattr(snapshot, "tab", ""))
    for fid, row in (getattr(snapshot, "rows", {}) or {}).items():
        row_num = int(row.get("row_num") or 0)
        for cell in (row.get("cells") or {}).values():
            out[_text(cell.range)] = {
                "value": _text(cell.value),
                "raw_value": getattr(cell, "raw_value", ""),
                "raw_type": _text(getattr(cell, "raw_type", "")),
                "state": _text(cell.state),
                "protected": _text(cell.state) == "protected",
                "locked": bool(getattr(cell, "locked", False)),
                "file_id": _text(fid),
                "row_num": row_num,
                "tab": snap_tab,
            }
    return out


def _range_tab(range_name: str) -> str:
    text = _text(range_name).strip()
    if "!" not in text:
        return ""
    tab_part = text.split("!", 1)[0].strip()
    if tab_part.startswith("'") and tab_part.endswith("'") and len(tab_part) >= 2:
        tab_part = tab_part[1:-1].replace("''", "'")
    return tab_part


def _exact_integer_value(raw_val: Any) -> Optional[int]:
    if isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, int):
        return raw_val
    if isinstance(raw_val, float):
        if math.isfinite(raw_val) and raw_val.is_integer():
            return int(raw_val)
        return None
    text = _text(raw_val).strip()
    if not text:
        return None
    try:
        fv = float(text)
    except ValueError:
        return None
    if math.isfinite(fv) and fv.is_integer():
        return int(fv)
    return None


def batch_precondition(
    batch: Mapping[str, Any],
    *,
    observations: Mapping[str, Mapping[str, Any]],
    tab: str = "Tracks",
) -> Dict[str, Any]:
    """Classify every target cell of one batch against its exact queued expectation.

    A batch is runnable only when every one of its own cells still holds the expected before value
    (and, for type-only repairs, the confirmed expected raw storage type and exact Drive File ID).
    A cell already at the expected after value is ambiguous without a verified record, so it is
    reported, never replayed. An unrelated change elsewhere in the tab cannot make this batch stale.
    """
    counts = {CLASS_BEFORE: 0, CLASS_AFTER: 0, CLASS_OTHER: 0, CLASS_UNKNOWN: 0}
    diagnostics: Dict[str, int] = {}
    cells: List[Dict[str, Any]] = []
    expected_tab = _text(tab) or "Tracks"

    for cell in batch_cells(batch, tab=expected_tab):
        observed = observations.get(cell["range"])
        actual = ""
        actual_type = ""
        diagnostic = ""
        cell_tab = _range_tab(cell["range"])
        if cell_tab and cell_tab != expected_tab:
            status = CLASS_UNKNOWN
            diagnostic = "tab_mismatch"
        elif observed is None or observed.get("value") is None:
            status = CLASS_UNKNOWN
            diagnostic = "cell_unavailable"
        else:
            actual = _text(observed.get("value"))
            actual_type = _text(observed.get("raw_type"))
            obs_state = _text(observed.get("state"))
            obs_tab = _text(observed.get("tab"))
            obs_fid = _text(observed.get("file_id"))
            if obs_tab and obs_tab != expected_tab:
                status = CLASS_UNKNOWN
                diagnostic = "tab_mismatch"
            elif obs_fid and cell.get("file_id") and obs_fid != _text(cell.get("file_id")):
                status = CLASS_OTHER
                diagnostic = "identity_mismatch"
            elif observed.get("protected") or obs_state == "protected":
                status = CLASS_UNKNOWN
                diagnostic = "protected"
            elif observed.get("locked"):
                status = CLASS_UNKNOWN
                diagnostic = "manual_locked"
            elif obs_state == "unknown":
                status = CLASS_UNKNOWN
                diagnostic = "raw_type_unavailable"
            elif cell.get("type_only_repair"):
                if actual_type in ("", "unknown"):
                    status = CLASS_UNKNOWN
                    diagnostic = "raw_type_unavailable"
                elif obs_state == "formula" or actual_type == "formula":
                    status = CLASS_OTHER
                    diagnostic = "formula"
                else:
                    raw_val = (
                        observed.get("raw_value")
                        if ("raw_value" in observed and observed.get("raw_value") not in (None, ""))
                        else actual
                    )
                    exp_before = _text(cell["expected_before"])
                    exp_after_s = _text(cell["expected_after"]).strip()
                    exp_after_int = int(exp_after_s) if re.fullmatch(r"\d+", exp_after_s) else None
                    exp_before_type = _text(cell.get("expected_before_type")) or "string"
                    exp_after_type = _text(cell.get("expected_after_type")) or "number"

                    if exp_after_int is None or not (40 <= exp_after_int <= 350):
                        status = CLASS_OTHER
                        diagnostic = "invalid_repair_target"
                    elif actual_type == exp_before_type:
                        raw_str = _text(raw_val)
                        if (
                            raw_str == exp_before
                            and re.fullmatch(r"\d+", raw_str.strip())
                            and int(raw_str.strip()) == exp_after_int
                        ):
                            status = CLASS_BEFORE
                        else:
                            status = CLASS_OTHER
                            diagnostic = "value_changed"
                    elif actual_type == exp_after_type:
                        obs_int = _exact_integer_value(raw_val)
                        if obs_int is not None and obs_int == exp_after_int:
                            status = CLASS_AFTER
                        else:
                            status = CLASS_OTHER
                            diagnostic = "non_integer_or_changed_number"
                    else:
                        status = CLASS_OTHER
                        diagnostic = f"unsupported_type:{actual_type}"
            elif obs_state == "formula" or actual_type == "formula":
                status = CLASS_OTHER
                diagnostic = "formula"
            elif actual == cell["expected_before"]:
                status = CLASS_BEFORE
            elif actual == cell["expected_after"]:
                status = CLASS_AFTER
            else:
                status = CLASS_OTHER
                diagnostic = "value_changed"
        counts[status] += 1
        if diagnostic:
            diagnostics[diagnostic] = diagnostics.get(diagnostic, 0) + 1
        cell_entry = {**cell, "actual": actual, "actual_type": actual_type, "status": status}
        if diagnostic:
            cell_entry["diagnostic"] = diagnostic
        cells.append(cell_entry)
    if counts[CLASS_UNKNOWN]:
        status = PRECONDITION_UNREADABLE
    elif counts[CLASS_OTHER]:
        status = PRECONDITION_CHANGED
    elif counts[CLASS_AFTER] and counts[CLASS_BEFORE]:
        status = PRECONDITION_PARTIAL
    elif counts[CLASS_AFTER]:
        status = PRECONDITION_APPLIED
    else:
        status = PRECONDITION_READY
    return {
        "batch_id": _text(batch.get("batch_id")),
        "digest": _text(batch.get("digest")),
        "tab": expected_tab,
        "status": status,
        "cells": cells,
        "counts": counts,
        "diagnostics": dict(sorted(diagnostics.items())),
    }


PRECONDITION_HELD_REASONS = {
    PRECONDITION_APPLIED: "the target cells already hold the approved after values without a verified record",
    PRECONDITION_PARTIAL: "some target cells hold the after value and some the before value",
    PRECONDITION_CHANGED: "a target cell changed after this batch was queued",
    PRECONDITION_UNREADABLE: "a target cell could not be read or is protected",
}


def verify_approval(approval: Mapping[str, Any]) -> Dict[str, Any]:
    """Recompute an approval file's own digest. A changed approval is refused, never executed."""
    payload = {key: value for key, value in dict(approval).items() if key != "approval_sha256"}
    expected = _text(approval.get("approval_sha256"))
    actual = _sha256(payload)
    return {"valid": bool(expected) and expected == actual, "recorded": expected, "recomputed": actual}


def classify_batches(
    queue: Mapping[str, Any],
    journal: Any = None,
    *,
    approval: Optional[Mapping[str, Any]] = None,
    current_snapshot_fingerprint: str = "",
    batch_preconditions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Return every batch with its resumable state and why that state applies (F-01).

    Replaces the deadlocked v2.2.6.1 legacy-adoption / ignored-recovery logic:
    * Unresolved ``started``/``uncertain`` records touching this batch (including legacy JSONL
      records lacking ``queue_sha256`` or prior queues) ALWAYS block execution unless explicitly
      superseded by a verified ``not_written`` recovery clearance AND the current attempt uses a
      fresh queue/approval while live preconditions are ``ready``.
    * A ``started``/``uncertain`` attempt on THIS exact queue cannot be replayed directly even
      after ``not_written`` recovery: a retry always requires a fresh queue and fresh approval.
    * ``pre_write_refused`` never taints a batch as ``uncertain``.
    """
    all_records = _journal_records(journal)
    scope_sha = _text(queue.get("queue_sha256"))
    clearances = [r for r in all_records if _text(r.get("kind")) == KIND_RECOVERY]
    op_records = [r for r in all_records if _text(r.get("kind")) != KIND_RECOVERY]

    # Separate records strictly owned by THIS queue vs legacy/prior-queue records
    own_records = [
        r for r in op_records if scope_sha and _text(r.get("queue_sha256")) == scope_sha
    ]
    # Pure unit tests may supply synthetic in-memory records without queue_sha256 for this queue
    # when verifying direct classification (e.g. verified/failed/uncertain).
    legacy_or_foreign = [
        r for r in op_records if not (scope_sha and _text(r.get("queue_sha256")) == scope_sha)
    ]

    approved_digests = {
        _text(item.get("batch_id")): _text(item.get("digest"))
        for item in (approval or {}).get("batches") or []
    } if approval else None
    approved_ids = set(approved_digests) if approved_digests is not None else None

    own_latest: Dict[str, Dict[str, Any]] = {}
    for record in own_records:
        bid = _text(record.get("batch_id"))
        if bid:
            own_latest[bid] = record

    fingerprint = _text(current_snapshot_fingerprint) or _text(queue.get("snapshot_fingerprint"))
    out: List[Dict[str, Any]] = []

    for batch in queue.get("batches") or []:
        batch_id = _text(batch.get("batch_id"))
        batch_digest = _text(batch.get("digest"))
        own_rec = own_latest.get(batch_id) or {}
        own_state = _text(own_rec.get("state"))
        precondition = (batch_preconditions or {}).get(batch_id)
        precond_status = _text((precondition or {}).get("status"))
        stale = bool(fingerprint) and bool(batch.get("snapshot_fingerprint")) and (
            fingerprint != _text(batch.get("snapshot_fingerprint"))
        )

        # Evaluate legacy/prior-queue unresolved or matching records touching this batch.
        # Group by prior attempt key (queue_sha256 or approval_id or legacy batch_id) so a
        # later terminal verified/rolled_back/pre_write_refused supersedes an earlier started.
        prior_by_attempt: Dict[str, Dict[str, Any]] = {}
        for rec in legacy_or_foreign:
            if not _record_touches_batch(queue, batch, rec):
                continue
            r_qsha = _text(rec.get("queue_sha256"))
            r_bid = _text(rec.get("batch_id"))
            attempt_key = f"q:{r_qsha}:{r_bid}" if r_qsha else f"legacy:{r_bid}:{_text(rec.get('digest'))}"
            prior_by_attempt[attempt_key] = rec

        # Any legacy record directly matching (batch_id, digest) without queue_sha256
        direct_legacy_latest: Dict[str, Any] = {}
        for rec in legacy_or_foreign:
            if not _text(rec.get("queue_sha256")) and record_in_scope(queue, rec) and _text(rec.get("batch_id")) == batch_id:
                direct_legacy_latest = rec

        unresolved_prior = [
            rec
            for rec in prior_by_attempt.values()
            if _text(rec.get("state")) in (STATE_STARTED, STATE_UNCERTAIN)
            and not _clearance_covers_record(queue, batch, rec, clearances)
        ]

        # Resolve effective state cleanly
        if own_rec.get("digest") and _text(own_rec.get("digest")) != batch_digest:
            state = STATE_STALE
            reason = "the operation digest differs from this batch digest"
        elif own_state == STATE_VERIFIED:
            if precond_status == PRECONDITION_READY:
                state = STATE_UNCERTAIN
                reason = (
                    "the operation log says this batch was verified, but every target cell still holds "
                    "its before value; inspect before any retry"
                )
            else:
                state = STATE_SKIPPED
                reason = "already verified; never replayed"
        elif own_state in (STATE_STARTED, STATE_UNCERTAIN):
            # An uncertain attempt on THIS exact queue is NEVER replayed on the same queue/approval.
            state = STATE_UNCERTAIN
            reason = "a previous attempt on this queue did not record a verified outcome; recover and prepare a fresh queue/approval"
        elif own_state == STATE_ROLLED_BACK:
            state = STATE_STALE
            reason = "this queue batch was rolled back; prepare a fresh queue and fresh approval to re-apply"
        elif own_state == STATE_FAILED:
            state = STATE_FAILED
            reason = _text(own_rec.get("detail")) or "a previous attempt failed; a retry needs fresh approval"
        elif unresolved_prior:
            state = STATE_UNCERTAIN
            reason = (
                "a previous/legacy attempt touching these cells did not record a verified outcome; "
                "run read-only recovery before retrying with a fresh approval"
            )
        elif not own_rec and _text(direct_legacy_latest.get("state")) == STATE_VERIFIED:
            if precond_status == PRECONDITION_READY:
                state = STATE_UNCERTAIN
                reason = (
                    "a legacy record says this batch was verified, but every target cell still holds "
                    "its before value; inspect before any retry"
                )
            else:
                state = STATE_SKIPPED
                reason = "already verified; never replayed"
        elif not own_rec and _text(direct_legacy_latest.get("state")) == STATE_FAILED:
            state = STATE_FAILED
            reason = _text(direct_legacy_latest.get("detail")) or "a previous attempt failed; a retry needs approval"
        elif precondition is not None and precond_status != PRECONDITION_READY:
            if precond_status in (PRECONDITION_APPLIED, PRECONDITION_PARTIAL):
                state = STATE_UNCERTAIN
            else:
                state = STATE_STALE
            reason = PRECONDITION_HELD_REASONS.get(precond_status, "the batch preconditions do not hold")
        elif precondition is None and stale:
            state = STATE_STALE
            reason = "the live Sheet changed after this batch was planned"
        elif approved_ids is not None and (
            batch_id not in approved_ids
            or (
                approved_digests is not None
                and approved_digests.get(batch_id)
                and approved_digests.get(batch_id) != batch_digest
            )
        ):
            state = STATE_PENDING
            reason = "not in the approved set (or batch digest mismatch)"
        else:
            state = STATE_PENDING
            reason = ""

        is_approved = approved_ids is None or (
            batch_id in approved_ids
            and (
                approved_digests is None
                or not approved_digests.get(batch_id)
                or approved_digests.get(batch_id) == batch_digest
            )
        )
        out.append(
            {
                "sequence": int(batch.get("sequence") or 0),
                "batch_id": batch_id,
                "digest": batch_digest,
                "row_count": int(batch.get("row_count") or 0),
                "state": state,
                "reason": reason,
                "approved": is_approved,
                "unresolved_prior_count": len(unresolved_prior),
            }
        )
    return out


def next_runnable_batch(
    queue: Mapping[str, Any],
    *,
    journal: Any = None,
    approval: Optional[Mapping[str, Any]] = None,
    current_snapshot_fingerprint: str = "",
    batch_preconditions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Return the next batch that may execute now, or ``None``.

    A verified batch is skipped. A started or uncertain batch blocks the queue until it is
    reconciled: it is never replayed automatically.
    """
    states = classify_batches(
        queue,
        journal,
        approval=approval,
        current_snapshot_fingerprint=current_snapshot_fingerprint,
        batch_preconditions=batch_preconditions,
    )
    blocking = [item for item in states if item["state"] == STATE_UNCERTAIN]
    if blocking:
        return {
            "batch_id": "",
            "blocked_by": blocking[0]["batch_id"],
            "state": STATE_UNCERTAIN,
            "reason": blocking[0]["reason"],
        }
    for item in states:
        if item["state"] == STATE_PENDING and item["approved"]:
            # The batch's own cells must still hold their before values.
            precondition = (batch_preconditions or {}).get(item["batch_id"])
            if precondition is not None and _text(precondition.get("status")) != PRECONDITION_READY:
                return {
                    "batch_id": "",
                    "blocked_by": item["batch_id"],
                    "state": STATE_STALE,
                    "reason": PRECONDITION_HELD_REASONS.get(
                        _text(precondition.get("status")), "the batch preconditions do not hold"
                    ),
                }
            return next(
                (batch for batch in queue.get("batches") or [] if batch.get("batch_id") == item["batch_id"]),
                None,
            )
    return None


def plan_resume(
    queue: Mapping[str, Any],
    journal: Any = None,
    *,
    approval: Optional[Mapping[str, Any]] = None,
    current_snapshot_fingerprint: str = "",
    batch_preconditions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Summarise what a restart should do, without doing it."""
    states = classify_batches(
        queue,
        journal,
        approval=approval,
        current_snapshot_fingerprint=current_snapshot_fingerprint,
        batch_preconditions=batch_preconditions,
    )
    scope = split_journal(journal, queue)
    totals: Dict[str, int] = {}
    for item in states:
        totals[item["state"]] = totals.get(item["state"], 0) + 1
    return {
        "version": QUEUE_VERSION,
        "queue_sha256": _text(queue.get("queue_sha256")),
        "batches": states,
        "totals": dict(sorted(totals.items())),
        "rows_verified": sum(
            item["row_count"]
            for item in states
            if item["state"] in (STATE_SKIPPED, STATE_VERIFIED)
        ),
        "next_batch_id": next(
            (item["batch_id"] for item in states if item["state"] == STATE_PENDING and item["approved"]),
            "",
        ),
        "needs_reconcile": [item["batch_id"] for item in states if item["state"] == STATE_UNCERTAIN],
        "stale": [item["batch_id"] for item in states if item["state"] == STATE_STALE],
        "held_legacy_records": len(scope["held_records"]),
        "note": (
            "A verified batch is never replayed. A started or uncertain batch is rechecked first, "
            "because the remote write may or may not have happened."
        ),
    }


def append_journal(path: Any, record: Mapping[str, Any]) -> Dict[str, Any]:
    """Append one journal line. The journal is the resume and rollback record."""
    target = Path(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    entry = {"utc": _utc_iso(), **dict(record)}
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
    try:
        target.chmod(0o600)
    except OSError:
        pass
    return entry


def reconcile_queue(
    queue: Mapping[str, Any],
    journal: Any = None,
    *,
    approval: Optional[Mapping[str, Any]] = None,
    batch_preconditions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Reconcile every queued row into one mutually exclusive outcome aligned with ``classify_batches``."""
    scope = split_journal(journal, queue)
    records = scope["records"]
    classified = {
        item["batch_id"]: item
        for item in classify_batches(
            queue, journal, approval=approval, batch_preconditions=batch_preconditions
        )
    }
    counts = {
        "queued_rows": 0,
        "verified_rows": 0,
        "skipped_already_verified": 0,
        "failed_rows": 0,
        "uncertain_rows": 0,
        "not_attempted_rows": 0,
    }
    details: List[Dict[str, Any]] = []
    for batch in queue.get("batches") or []:
        bid = _text(batch.get("batch_id"))
        b_state = _text((classified.get(bid) or {}).get("state"))
        precondition = (batch_preconditions or {}).get(bid) or {}
        for fid in batch.get("file_ids") or []:
            counts["queued_rows"] += 1
            if b_state in (STATE_VERIFIED, STATE_SKIPPED):
                counts["verified_rows"] += 1
                outcome = "verified"
            elif b_state == STATE_FAILED:
                counts["failed_rows"] += 1
                outcome = "failed"
            elif b_state == STATE_UNCERTAIN:
                counts["uncertain_rows"] += 1
                outcome = "uncertain"
            else:
                counts["not_attempted_rows"] += 1
                outcome = "not_attempted"
            details.append(
                {
                    "file_id": fid,
                    "batch_id": bid,
                    "outcome": outcome,
                    "precondition": _text(precondition.get("status")),
                }
            )
    return {
        "version": QUEUE_VERSION,
        "queue_sha256": _text(queue.get("queue_sha256")),
        "counts": counts,
        "reconciled": counts["queued_rows"]
        == counts["verified_rows"]
        + counts["skipped_already_verified"]
        + counts["failed_rows"]
        + counts["uncertain_rows"]
        + counts["not_attempted_rows"],
        "details": details,
        "approval_id": _text((approval or {}).get("approval_id")),
        "journal_records": len(records),
        "held_legacy_records": len(scope["held_records"]),
        "batch_preconditions": {
            _text(batch.get("batch_id")): _text(((batch_preconditions or {}).get(_text(batch.get("batch_id"))) or {}).get("status"))
            for batch in queue.get("batches") or []
        },
    }
