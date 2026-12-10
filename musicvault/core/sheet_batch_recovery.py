"""Read-only recovery of an uncertain Sheet batch (v2.2.6.1).

v2.2.6 production: the pilot batch ``pilot-b001`` (2 rows, 3 cells) was journaled as ``started`` and
then the executor call raised ``NameError: name 'execute_live_field_plan' is not defined``. The
remote state is unknown from the journal alone: the write may or may not have happened.

This module makes the decision from evidence only:

* the exact cells of the batch, read from the live Sheet (``before`` / ``after`` / ``other`` /
  ``unknown`` per cell);
* the journal records that provably belong to the same queue and batch digest, and any record of a
  different queue that touches the same file IDs;
* the executor manifest and apply marker for the batch digest, when one exists;
* the current protected ranges.

It classifies and recommends. It never writes a Sheet cell, never deletes a journal line and never
changes an ``uncertain`` record to ``pending``. A retry always needs a fresh prepare, a fresh review
and a fresh approval.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional

from .sheet_batch_queue import (
    CLASS_AFTER,
    CLASS_BEFORE,
    CLASS_OTHER,
    CLASS_UNKNOWN,
    KIND_RECOVERY,
    PRECONDITION_APPLIED,
    PRECONDITION_PARTIAL,
    batch_precondition,
    queue_scope,
    record_fingerprint,
    record_in_scope,
)

RECOVERY_VERSION = "v2.2.7_sheet_batch_recovery"

DECISION_NOT_WRITTEN = "not_written"
DECISION_WRITTEN_VERIFIED = "written_verified"
DECISION_AFTER_UNPROVEN = "after_observed_unproven"
DECISION_PARTIAL = "partial_or_conflicting"
DECISION_HELD = "held_for_investigation"
DECISION_UNREADABLE = "unreadable"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _sha256(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _manifest_summary(manifest: Optional[Mapping[str, Any]], batch_digest: str) -> Dict[str, Any]:
    record = dict(manifest or {})
    # Treat an empty placeholder dict (no manifest_id, no preview_sha256, no state, no verification)
    # as not_available rather than a spurious content_mismatch (F-01).
    if not record or not any(
        (
            _text(record.get("manifest_id")),
            _text(record.get("preview_sha256")),
            _text(record.get("state")),
            _text(record.get("apply_state")),
            dict(record.get("verification") or {}),
            list(record.get("row_updates") or []),
        )
    ):
        return {"status": "not_available", "proof": "none"}
    verification = dict(record.get("verification") or {})
    same_content = _text(record.get("preview_sha256")) == _text(batch_digest)
    state = _text(record.get("state")) or _text(record.get("apply_state"))
    applied = bool(verification) or state in ("applied", "pre_write_ready", "in_progress")
    return {
        "status": "available" if same_content else "content_mismatch",
        "manifest_id": _text(record.get("manifest_id")),
        "preview_sha256": _text(record.get("preview_sha256")),
        "matches_batch_digest": same_content,
        "apply_state": state,
        "verification_status": _text(verification.get("status")),
        "proof": "verified_execution" if (same_content and verification) else ("intent_only" if applied else "none"),
        "rows": len(record.get("row_updates") or []),
    }


def reconcile_batch_recovery(
    *,
    queue: Mapping[str, Any],
    batch: Mapping[str, Any],
    journal_records: Any = None,
    observations: Mapping[str, Mapping[str, Any]],
    snapshot_status: str = "ok",
    manifest: Optional[Mapping[str, Any]] = None,
    max_cells: int = 50,
) -> Dict[str, Any]:
    """Classify one batch's exact cells and decide whether a fresh retry is allowed."""
    batch_id = _text(batch.get("batch_id"))
    batch_digest = _text(batch.get("digest"))
    tab = _text(queue.get("tab")) or "Tracks"
    records: List[Dict[str, Any]] = [dict(item) for item in (journal_records or [])]

    def latest_states(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        by_batch: Dict[str, Dict[str, Any]] = {}
        for record in items:
            key = _text(record.get("batch_id"))
            if key:
                by_batch[key] = record
        return list(by_batch.values())

    scoped = [
        record
        for record in records
        if record_in_scope(queue, record)
        and _text(record.get("kind")) != KIND_RECOVERY
        and _text(record.get("batch_id")) == batch_id
    ]
    unresolved_fingerprints = sorted(
        {
            record_fingerprint(record)
            for record in records
            if _text(record.get("kind")) != KIND_RECOVERY
            and _text(record.get("state")) in ("started", "uncertain")
            and (
                record_in_scope(queue, record)
                or (
                    _text(record.get("digest")) == batch_digest
                    and (
                        not _text(record.get("spreadsheet_id"))
                        or _text(record.get("spreadsheet_id")) == _text(queue.get("spreadsheet_id"))
                    )
                )
                or bool(
                    set(_text(fid) for fid in record.get("file_ids") or [])
                    & set(_text(fid) for fid in batch.get("file_ids") or [])
                )
            )
        }
    )
    latest = (latest_states(scoped) or [{}])[-1]
    verified_scoped = [record for record in scoped if _text(record.get("state")) == "verified" and _text(record.get("digest")) == batch_digest]
    foreign = [
        record
        for record in records
        if not record_in_scope(queue, record)
        and _text(record.get("state")) == "verified"
        and set(_text(fid) for fid in record.get("file_ids") or []) & set(_text(fid) for fid in batch.get("file_ids") or [])
    ]

    precondition = batch_precondition(batch, observations=observations, tab=tab)
    cells = list(precondition.get("cells") or [])
    counts = dict(precondition.get("counts") or {})
    protected = [cell for cell in cells if cell["status"] == CLASS_UNKNOWN and _text(observations.get(cell["range"], {}).get("state")) == "protected"]
    manifest_summary = _manifest_summary(manifest, batch_digest)
    proven = manifest_summary["proof"] == "verified_execution" or bool(verified_scoped)

    decision = DECISION_HELD
    retry_allowed = False
    no_prior_write_observed = False
    detail = ""

    if snapshot_status != "ok":
        decision = DECISION_UNREADABLE
        detail = f"the live Tracks read did not complete (status {snapshot_status!r}); no decision can be made"
    elif precondition["status"] == "unreadable":
        decision = DECISION_UNREADABLE
        detail = (
            "at least one target cell could not be read or is protected; the remote state is unknown"
        )
    elif precondition["status"] == "changed":
        decision = DECISION_HELD
        detail = "at least one target cell holds a value that is neither the before nor the after value"
    elif precondition["status"] == PRECONDITION_PARTIAL:
        decision = DECISION_PARTIAL
        detail = "some cells hold the after value and some hold the before value"
    elif precondition["status"] == PRECONDITION_APPLIED:
        type_unverified = [
            c
            for c in cells
            if (c.get("type_only_repair") or _text(c.get("expected_after_type")) == "number")
            and _text(c.get("actual_type")) != (_text(c.get("expected_after_type")) or "number")
        ]
        if type_unverified:
            decision = DECISION_HELD
            detail = (
                "cell display value matches after value, but raw storage type does not confirm "
                "the expected numeric type; cannot certify by display equality"
            )
        elif proven:
            decision = DECISION_WRITTEN_VERIFIED
            detail = "every cell holds the approved after value and a verified execution record exists"
        else:
            decision = DECISION_AFTER_UNPROVEN
            detail = (
                "every cell holds the approved after value, but no verified execution or manifest proves "
                "who wrote it; do not replay, inspect once"
            )
    else:
        # Every cell still holds its before value.
        if proven:
            decision = DECISION_HELD
            detail = (
                "a verified record exists but every cell still holds its before value; the evidence conflicts"
            )
        elif foreign:
            decision = DECISION_HELD
            detail = "another queue verified the same file IDs; ownership must be resolved first"
        elif protected:
            decision = DECISION_HELD
            detail = "the target cells are inside a protected range; authority does not permit a retry"
        else:
            decision = DECISION_NOT_WRITTEN
            no_prior_write_observed = True
            retry_allowed = True
            detail = (
                "every cell still holds its approved before value, no conflicting manifest or operation "
                "was found, and current protections permit a retry through a fresh approval"
            )

    out_cells = cells if int(max_cells or 0) <= 0 else cells[: int(max_cells)]
    evidence = {
        "queue": queue_scope(queue),
        "batch": {
            "batch_id": batch_id,
            "digest": batch_digest,
            "row_count": int(batch.get("row_count") or 0),
            "cell_count": int(batch.get("cell_count") or 0),
            "file_ids": list(batch.get("file_ids") or []),
        },
        "cells": out_cells,
        "cell_counts": counts,
        "journal": {
            "latest_state": _text(latest.get("state")),
            "latest_utc": _text(latest.get("utc")),
            "latest_detail": _text(latest.get("detail")),
            "scoped_records": len(scoped),
            "verified_records": len(verified_scoped),
            "foreign_verified_records": len(foreign),
            "foreign_queue_digests": sorted({_text(record.get("queue_sha256")) for record in foreign}),
            "reconciled_fingerprints": unresolved_fingerprints,
        },
        "manifest": manifest_summary,
        "protected_cells": [cell["range"] for cell in protected],
        "snapshot_status": snapshot_status,
        "read_only": True,
        "mutations_performed": False,
    }
    return {
        "version": RECOVERY_VERSION,
        "decision": decision,
        "retry_allowed": retry_allowed,
        "no_prior_write_observed": no_prior_write_observed,
        "replay_allowed": False,
        "detail": detail,
        "requires_fresh_approval": True,
        "evidence": evidence,
        "decision_sha256": _sha256({"decision": decision, "retry_allowed": retry_allowed, **evidence}),
        "notes": [
            "This report is read-only on the Sheet and preserves the legacy journal file byte-for-byte.",
            "The verified recovery decision is persisted durably in SQLite (rollback_manifests).",
            "A retry never reuses the old approval: prepare a fresh queue and approve the new digest.",
        ],
    }
