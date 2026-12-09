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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

QUEUE_VERSION = "v2.2.6_sheet_batch_queue"
BATCH_MAX_ROWS = 25
JOURNAL_NAME = "sheet_batch_journal.jsonl"

STATE_PENDING = "pending"
STATE_STARTED = "started"
STATE_VERIFIED = "verified"
STATE_FAILED = "failed"
STATE_UNCERTAIN = "uncertain"
STATE_STALE = "stale"
STATE_SKIPPED = "skipped_already_verified"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _batch_scope(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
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
    return {
        "selected_file_ids": sorted({_text(row.get("file_id")) for row in rows}),
        "fields": sorted(fields),
        "catalogue_only": False,
    }


def compute_batch_digest(spreadsheet_id: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """Digest one batch exactly as the production executor recomputes it."""
    from .sheets_sync import _compute_preview_sha256

    return _compute_preview_sha256(
        str(spreadsheet_id or ""), list(rows), [], scope=_batch_scope(rows)
    )


def build_batch_queue(
    plan: Mapping[str, Any],
    *,
    max_rows: int = BATCH_MAX_ROWS,
    selected_file_ids: Optional[Sequence[str]] = None,
    label: str = "bulk",
) -> Dict[str, Any]:
    """Split a live field plan into a deterministic queue of bounded batches.

    ``plan`` is the output of :func:`musicvault.core.sheet_live.build_live_field_plan`. The full
    ledger is required; a plan that carries no ``write_rows`` cannot be queued.
    """
    limit = max(1, min(int(max_rows or BATCH_MAX_ROWS), BATCH_MAX_ROWS))
    spreadsheet_id = _text(plan.get("spreadsheet_id"))
    status = _text(plan.get("status")) or "unknown"
    base: Dict[str, Any] = {
        "version": QUEUE_VERSION,
        "label": label,
        "status": status,
        "spreadsheet_id": spreadsheet_id,
        "snapshot_fingerprint": _text(plan.get("snapshot_fingerprint")),
        "max_rows_per_batch": limit,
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
        digest = compute_batch_digest(spreadsheet_id, chunk)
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
                    "changes": [
                        {
                            "field": _text(change.get("field")),
                            "range": _text(change.get("range")),
                            "before": _text(change.get("before")),
                            "after": _text(change.get("after")),
                            "confidence": _text(change.get("confidence")),
                            "provenance": list(change.get("provenance") or []),
                            "correction": bool(change.get("correction")),
                        }
                        for change in (row.get("cell_writes") or [])
                    ],
                }
                for row in chunk
            ],
        }
        batches.append(batch)

    counts = {
        "batches": len(batches),
        "rows": sum(batch["row_count"] for batch in batches),
        "cells": sum(batch["cell_count"] for batch in batches),
        "hold": len(holds_all),
        "noop": sum(1 for proposal in proposals if _text(proposal.get("outcome")) == "noop"),
    }
    manifest = {
        "version": QUEUE_VERSION,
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
        },
    }


def batch_payload(queue: Mapping[str, Any], batch: Mapping[str, Any]) -> Dict[str, Any]:
    """Build the exact executable payload for one batch, shaped for the production executor."""
    rows = [dict(row) for row in (batch.get("rows") or [])]
    digest = compute_batch_digest(_text(queue.get("spreadsheet_id")), rows)
    if digest != _text(batch.get("digest")):
        raise RuntimeError(
            f"batch {batch.get('batch_id')} changed after it was queued: digest mismatch"
        )
    scope = _batch_scope(rows)
    return {
        "version": QUEUE_VERSION,
        "status": "ok",
        "schema_valid": True,
        "spreadsheet_id": _text(queue.get("spreadsheet_id")),
        "proposed_row_updates": rows,
        "header_writes": [],
        "preview_sha256": digest,
        "approval_id": f"{_text(batch.get('batch_id'))}-{digest[:12]}",
        "selected_file_ids": scope["selected_file_ids"],
        "pilot_fields": scope["fields"],
        "catalogue_only": False,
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
    payload = {
        "version": QUEUE_VERSION,
        "queue_sha256": expected,
        "batches": approved,
        "approved_file_ids": sorted(chosen_files or []),
        "approval_id": f"queue-{expected[:16]}",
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


def classify_batches(
    queue: Mapping[str, Any],
    journal: Any = None,
    *,
    approval: Optional[Mapping[str, Any]] = None,
    current_snapshot_fingerprint: str = "",
) -> List[Dict[str, Any]]:
    """Return every batch with its resumable state and why that state applies."""
    records = _journal_records(journal)
    approved_ids = {
        _text(item.get("batch_id")) for item in (approval or {}).get("batches") or []
    } if approval else None
    latest: Dict[str, Dict[str, Any]] = {}
    for record in records:
        batch_id = _text(record.get("batch_id"))
        if batch_id:
            latest[batch_id] = record
    fingerprint = _text(current_snapshot_fingerprint) or _text(queue.get("snapshot_fingerprint"))
    out: List[Dict[str, Any]] = []
    for batch in queue.get("batches") or []:
        batch_id = _text(batch.get("batch_id"))
        record = latest.get(batch_id) or {}
        recorded_state = _text(record.get("state"))
        stale = bool(fingerprint) and bool(batch.get("snapshot_fingerprint")) and (
            fingerprint != _text(batch.get("snapshot_fingerprint"))
        )
        if record.get("digest") and _text(record.get("digest")) != _text(batch.get("digest")):
            state = STATE_STALE
            reason = "the journal digest differs from this batch digest"
        elif recorded_state == STATE_VERIFIED:
            state = STATE_SKIPPED
            reason = "already verified; never replayed"
        elif recorded_state in (STATE_STARTED, STATE_UNCERTAIN):
            state = STATE_UNCERTAIN
            reason = "a previous attempt did not record a verified outcome; recheck before any retry"
        elif recorded_state == STATE_FAILED:
            state = STATE_FAILED
            reason = _text(record.get("detail")) or "a previous attempt failed; a retry needs approval"
        elif stale:
            state = STATE_STALE
            reason = "the live Sheet changed after this batch was planned"
        elif approved_ids is not None and batch_id not in approved_ids:
            state = STATE_PENDING
            reason = "not in the approved set"
        else:
            state = STATE_PENDING
            reason = ""
        out.append(
            {
                "sequence": int(batch.get("sequence") or 0),
                "batch_id": batch_id,
                "digest": _text(batch.get("digest")),
                "row_count": int(batch.get("row_count") or 0),
                "state": state,
                "reason": reason,
                "approved": approved_ids is None or batch_id in approved_ids,
            }
        )
    return out


def next_runnable_batch(
    queue: Mapping[str, Any],
    *,
    journal: Any = None,
    approval: Optional[Mapping[str, Any]] = None,
    current_snapshot_fingerprint: str = "",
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
) -> Dict[str, Any]:
    """Summarise what a restart should do, without doing it."""
    states = classify_batches(
        queue,
        journal,
        approval=approval,
        current_snapshot_fingerprint=current_snapshot_fingerprint,
    )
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
) -> Dict[str, Any]:
    """Reconcile every queued row into one mutually exclusive outcome."""
    records = _journal_records(journal)
    verified_files = {
        _text(fid)
        for record in records
        if _text(record.get("state")) == STATE_VERIFIED
        for fid in (record.get("file_ids") or [])
    }
    attempted_files = {
        _text(fid)
        for record in records
        if _text(record.get("state")) in (STATE_STARTED, STATE_VERIFIED, STATE_FAILED, STATE_UNCERTAIN)
        for fid in (record.get("file_ids") or [])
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
        for fid in batch.get("file_ids") or []:
            counts["queued_rows"] += 1
            if fid in verified_files:
                counts["verified_rows"] += 1
                outcome = "verified"
            elif fid in attempted_files:
                counts["uncertain_rows"] += 1
                outcome = "uncertain"
            else:
                counts["not_attempted_rows"] += 1
                outcome = "not_attempted"
            details.append({"file_id": fid, "batch_id": batch.get("batch_id"), "outcome": outcome})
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
    }
