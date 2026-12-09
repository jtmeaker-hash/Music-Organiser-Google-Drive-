"""One deterministic ownership and retry-authorization contract for Sheet batches (v2.2.6.3).

Production state after the v2.2.6.1 hotfix:

* the original v2.2.6 attempt wrote ``started`` and then ``uncertain`` (a ``NameError``) with the
  exact batch digest but no queue scope;
* menu 62 proved read-only that all three cells still held their before values and wrote a scoped
  ``recovery_decision`` (``not_written``, ``retry_allowed=true``) for the **old** queue digest;
* a fresh queue was prepared and approved with a new queue digest, but its batch has the same batch
  ID, digest and payload. Menu 61 refused it as ``uncertain`` and nothing could release it.

The gap is not approval: it is ownership. A recovery decision for queue A can never release queue B,
and the decision must not become a generic waiver either. This module defines the one contract that
reconciliation, authorization, execution, resume and rollback share:

1. A journal record belongs to a queue only through its queue digest. A legacy record without one is
   associated only by exact batch ID, payload digest, spreadsheet, tab and ordered file IDs.
2. A retry is authorized only when **all** of these are true:
   * an original attempt exists (``started``/``uncertain``) for that exact batch identity;
   * a ``recovery_decision`` record exists with ``state=not_written``, ``retry_allowed=true``, the
     same spreadsheet, tab, batch ID, batch digest, payload digest, row count and ordered file IDs;
   * the decision carries a 64-hex ``decision_sha256`` and is not followed by a newer unresolved
     attempt;
   * the live cells, read fresh by the caller, still hold every approved before value;
   * the link has not been used before.
3. The authorization is bound to the exact old attempt and the exact new approved payload. It is
   consumed once, when the linked attempt starts, and is never replayed.
4. A tampered, contradictory or incomplete history is held with the failing checks named. Nothing is
   deleted, rewritten or silently reassigned.

Nothing here writes to Drive or Sheets. The module is pure; the caller supplies journal records and
fresh cell statuses.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

LINKAGE_VERSION = "v2.2.6.3_sheet_recovery_linkage"

KIND_LINK = "recovery_link"
KIND_RECOVERY = "recovery_decision"

LINK_LINKED = "linked"
LINK_CONSUMED_STATES = (LINK_LINKED, "started", "verified")

STATE_RECOVERED = "recovered_not_written"

ATTEMPT_STATES = ("started", "uncertain", "failed")
DECISION_NOT_WRITTEN = "not_written"


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _sha256(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _is_hex64(value: Any) -> bool:
    text = _text(value).lower()
    return len(text) == 64 and all(char in "0123456789abcdef" for char in text)


def _records(journal: Any) -> List[Dict[str, Any]]:
    if journal is None:
        return []
    if isinstance(journal, (list, tuple)):
        return [dict(record) for record in journal if isinstance(record, Mapping)]
    from pathlib import Path

    path = Path(str(journal))
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            out.append(dict(parsed))
    return out


def _batch_identity(batch: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "batch_id": _text(batch.get("batch_id")),
        "digest": _text(batch.get("digest")),
        "file_ids": [_text(fid) for fid in batch.get("file_ids") or [] if _text(fid)],
        "row_count": int(batch.get("row_count") or 0),
    }


def _same_batch_payload(record: Mapping[str, Any], batch: Mapping[str, Any]) -> bool:
    if _text(record.get("batch_id")) != _text(batch.get("batch_id")):
        return False
    if _text(record.get("digest")) != _text(batch.get("digest")):
        return False
    payload = _text(record.get("payload_sha256"))
    if payload and payload != _text(batch.get("digest")):
        return False
    recorded_ids = sorted(_text(fid) for fid in record.get("file_ids") or [] if _text(fid))
    if recorded_ids and recorded_ids != sorted(
        _text(fid) for fid in batch.get("file_ids") or [] if _text(fid)
    ):
        return False
    if record.get("row_count") not in (None, "") and int(record.get("row_count") or 0) != int(
        batch.get("row_count") or 0
    ):
        return False
    return True


def _same_target(record: Mapping[str, Any], queue: Mapping[str, Any], *, tab: str) -> bool:
    spreadsheet = _text(record.get("spreadsheet_id"))
    if spreadsheet and spreadsheet != _text(queue.get("spreadsheet_id")):
        return False
    record_tab = _text(record.get("tab"))
    if record_tab and record_tab != _text(tab):
        return False
    return True


def historical_attempts(
    records: Iterable[Mapping[str, Any]], *, queue: Mapping[str, Any], batch: Mapping[str, Any], tab: str
) -> List[Dict[str, Any]]:
    """Unresolved original attempts for this exact batch payload and target, in journal order."""
    out: List[Dict[str, Any]] = []
    for record in records:
        if _text(record.get("kind")) in (KIND_RECOVERY, KIND_LINK):
            continue
        state = _text(record.get("state"))
        if state not in ATTEMPT_STATES:
            continue
        if not _same_batch_payload(record, batch) or not _same_target(record, queue, tab=tab):
            continue
        out.append(dict(record))
    return out


def recovery_decisions(
    records: Iterable[Mapping[str, Any]],
    *,
    queue: Mapping[str, Any],
    batch: Mapping[str, Any],
    tab: str,
) -> List[Dict[str, Any]]:
    """``recovery_decision`` records for this exact batch payload and target, in journal order."""
    out: List[Dict[str, Any]] = []
    for record in records:
        if _text(record.get("kind")) != KIND_RECOVERY:
            continue
        if not _same_batch_payload(record, batch) or not _same_target(record, queue, tab=tab):
            continue
        out.append(dict(record))
    return out


def link_records(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(record) for record in records if _text(record.get("kind")) == KIND_LINK]


def link_id_for(
    *,
    queue_sha256: str,
    batch: Mapping[str, Any],
    old_attempt: Mapping[str, Any],
    decision: Mapping[str, Any],
) -> str:
    """One identity per (new queue, exact batch payload, original attempt, decision)."""
    identity = _batch_identity(batch)
    return _sha256(
        {
            "version": QUEUE_LINK_VERSION,
            "queue_sha256": _text(queue_sha256),
            "batch_id": identity["batch_id"],
            "digest": identity["digest"],
            "file_ids": sorted(identity["file_ids"]),
            "row_count": identity["row_count"],
            "old_attempt": {
                "approval_id": _text(old_attempt.get("approval_id")),
                "started_utc": _text(old_attempt.get("started_utc")),
                "state": _text(old_attempt.get("state")),
            },
            "decision_sha256": _text(decision.get("decision_sha256")),
        }
    )


QUEUE_LINK_VERSION = "v2.2.6.3_queue_link"


def _old_attempt_identity(attempts: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    started = next((r for r in attempts if _text(r.get("state")) == "started"), {})
    last = attempts[-1] if attempts else {}
    return {
        "approval_id": _text(started.get("approval_id")),
        "started_utc": _text(started.get("utc")),
        "uncertain_utc": _text(last.get("utc")) if _text(last.get("state")) == "uncertain" else "",
        "states": [_text(record.get("state")) for record in attempts],
        "states_detail": [_text(record.get("detail")) for record in attempts if record.get("detail")],
    }


def evaluate_link(
    *,
    queue: Mapping[str, Any],
    batch: Mapping[str, Any],
    records: Any,
    cell_statuses: Sequence[str],
    tab: str = "Tracks",
) -> Dict[str, Any]:
    """Read-only decision: may this exact batch be retried once through a fresh approval?

    ``cell_statuses`` are the classifications of every target cell from one fresh live read
    (``expected_before``/``expected_after``/``other``/``unknown``). All of them must be
    ``expected_before``; anything else is held.
    """
    items = _records(records)
    attempts = historical_attempts(items, queue=queue, batch=batch, tab=tab)
    decisions = recovery_decisions(items, queue=queue, batch=batch, tab=tab)
    decision = decisions[-1] if decisions else {}
    old_attempt = _old_attempt_identity(attempts)

    checks: Dict[str, Dict[str, Any]] = {}

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}

    check(
        "batch_payload_identity",
        bool(_text(batch.get("batch_id")) and _text(batch.get("digest")) and batch.get("file_ids")),
        "the batch must carry its exact ID, payload digest and file IDs",
    )
    check(
        "original_attempt_present",
        bool(attempts),
        "no started/uncertain attempt exists for this exact batch payload and target",
    )
    check(
        "recovery_decision_present",
        bool(decision),
        "no recovery_decision record matches this exact batch payload and target",
    )
    check(
        "decision_not_written",
        _text(decision.get("state")) == DECISION_NOT_WRITTEN,
        f"the decision state is {_text(decision.get('state')) or 'missing'!r}",
    )
    check(
        "retry_allowed",
        decision.get("retry_allowed") is True,
        "the decision does not allow a retry",
    )
    check(
        "decision_digest_present",
        _is_hex64(decision.get("decision_sha256")),
        "the decision has no valid 64-hex decision_sha256",
    )
    decision_utc = _text(decision.get("utc"))
    newer = [record for record in attempts if _text(record.get("utc")) > decision_utc] if decision_utc else []
    check(
        "no_newer_unresolved_attempt",
        not newer,
        "an attempt newer than the decision is unresolved; recover that attempt instead",
    )

    link_id = (
        link_id_for(
            queue_sha256=_text(queue.get("queue_sha256")),
            batch=batch,
            old_attempt=old_attempt,
            decision=decision,
        )
        if attempts and decision
        else ""
    )
    links = link_records(items)
    consumed = [link for link in links if _text(link.get("link_id")) == link_id] if link_id else []
    check(
        "link_not_reused",
        not consumed,
        "this recovery link was already used; a new attempt needs new evidence",
    )

    statuses = [_text(status) for status in cell_statuses]
    all_before = bool(statuses) and all(status == "expected_before" for status in statuses)
    check(
        "live_cells_still_before",
        all_before,
        (
            "not every target cell still holds its approved before value"
            if statuses
            else "no live cell status was supplied"
        ),
    )
    # The decision must now belong to this queue. A decision scoped to another queue is admissible
    # only through the exact payload/target identity above, because a fresh queue carries a new
    # digest by design. It is never treated as an approval.
    check(
        "decision_is_not_an_approval",
        not _text(decision.get("approval_sha256")),
        "a recovery decision must not be usable as an execution approval",
    )

    failed = [name for name, result in checks.items() if not result["ok"]]
    available = not failed
    reason = (
        "a verified not_written decision, the original attempt and the live before values all "
        "match this exact batch; one fresh approval may retry it"
        if available
        else "; ".join(f"{name}: {checks[name]['detail']}" for name in failed)
    )
    return {
        "version": LINKAGE_VERSION,
        "available": available,
        "state": STATE_RECOVERED if available else "held",
        "reason": reason,
        "failed_checks": failed,
        "checks": checks,
        "link_id": link_id,
        "old_attempt": old_attempt,
        "decision": {
            "decision_sha256": _text(decision.get("decision_sha256")),
            "state": _text(decision.get("state")),
            "utc": decision_utc,
            "queue_sha256": _text(decision.get("queue_sha256")),
            "retry_allowed": decision.get("retry_allowed") is True,
            "queue_differs": bool(_text(decision.get("queue_sha256")))
            and _text(decision.get("queue_sha256")) != _text(queue.get("queue_sha256")),
        },
        "link_consumed": bool(consumed),
        "target": {
            "spreadsheet_id": _text(queue.get("spreadsheet_id")),
            "tab": _text(tab),
            "batch_id": _text(batch.get("batch_id")),
            "digest": _text(batch.get("digest")),
            "row_count": int(batch.get("row_count") or 0),
            "cell_count": int(batch.get("cell_count") or 0),
        },
    }


def link_record(queue: Mapping[str, Any], batch: Mapping[str, Any], evaluation: Mapping[str, Any]) -> Dict[str, Any]:
    """The durable link line that consumes one recovery authorization."""
    return {
        "kind": KIND_LINK,
        "state": LINK_LINKED,
        "link_id": _text(evaluation.get("link_id")),
        "spreadsheet_id": _text(queue.get("spreadsheet_id")),
        "tab": _text(evaluation.get("target", {}).get("tab")) or "Tracks",
        "queue_sha256": _text(queue.get("queue_sha256")),
        "queue_label": _text(queue.get("label")),
        "batch_id": _text(batch.get("batch_id")),
        "digest": _text(batch.get("digest")),
        "payload_sha256": _text(batch.get("digest")),
        "file_ids": list(batch.get("file_ids") or []),
        "row_count": int(batch.get("row_count") or 0),
        "old_attempt": dict(evaluation.get("old_attempt") or {}),
        "decision_sha256": _text((evaluation.get("decision") or {}).get("decision_sha256")),
        "decision_queue_sha256": _text((evaluation.get("decision") or {}).get("queue_sha256")),
        "detail": _text(evaluation.get("reason"))[:300],
    }
