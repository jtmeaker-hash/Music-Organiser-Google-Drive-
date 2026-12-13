"""Canonical move review state, persistent rejections, and manual correction helpers (v0.3.0).

Shared by both MusicVault Local and the CLI routing/execution path so that:
- Operator approvals, persistent rejections, deferrals, and audited undo/reopen decisions live in
  one atomic, file-locked, library-scoped ledger outside production SQLite (preserving
  ``SCHEMA_VERSION = 4`` with zero DB schema migrations).
- Rejecting a parent proposal blocks execution across BOTH Local and CLI for the unchanged or
  equivalent proposal — surviving reloads, restarts, refreshes, replans, and new run timestamps —
  while returning materially changed proposals to explicit re-review (never silently approving).
- Rejections never edit Google Sheets, never auto-move, never fabricate replacement metadata,
  never globally blacklist a provider/artist, and never delete audit history.
- Manual corrections flow through the canonical taxonomy and ``manual_classify`` lock authority
  with separate preview + explicit confirmation, never direct ad-hoc SQLite edits or silent Sheet
  overwrites, and never auto-approve the resulting fresh move proposal.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from .genre import ALIASES_PARENT, SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .manual_classify import (
    GENRE_CONFIRMED_REASON,
    MANUAL_CLASSIFY_VERSION,
    apply_manual_classification,
    destination_preview,
)
from .organizer import _vault_parent_folder_key

REVIEW_LEDGER_SCHEMA = "musicvault.move_review.v1"
REVIEW_LEDGER_FILENAME = "move_review_state.json"
REVIEW_FIELD_PARENT = "parent_genre"

REVIEW_STATUS_APPROVED = "approved"
REVIEW_STATUS_REJECTED = "rejected"
REVIEW_STATUS_DEFERRED = "deferred"
REVIEW_STATUS_CORRECTED = "corrected_pending_replan"
REVIEW_STATUS_REOPENED = "reopened"
REVIEW_STATUS_STALE = "stale"

VALID_REJECTION_CATEGORIES = frozenset({
    "",
    "wrong_genre",
    "wrong_destination",
    "identity_mismatch",
    "uncertain",
})

VALID_REVIEW_ACTIONS = frozenset({
    "approve",
    "reject",
    "defer",
    "reopen",
    "undo",
    "clear_approval",
})


def _utc_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_json(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def library_scope_id(
    source_folder_id: str = "",
    vault_folder_id: str = "",
    *,
    db_name: str = "",
) -> str:
    """Stable library scope key derived from configured root IDs (or db name fallback)."""
    src = str(source_folder_id or "").strip()
    vlt = str(vault_folder_id or "").strip()
    if src or vlt:
        digest = _sha256_json({"source_folder_id": src, "vault_folder_id": vlt})[:16]
        return f"lib_{digest}"
    fallback = _sha256_json({"db_name": str(db_name or "default")})[:16]
    return f"lib_local_{fallback}"


def resolve_review_state_path(
    config: Optional[Any] = None,
    *,
    db_path: Optional[Path | str] = None,
    override_path: Optional[Path | str] = None,
) -> Path:
    """Resolve the canonical review ledger path shared between CLI and Local App."""
    if override_path:
        return Path(override_path).expanduser()
    if config is not None:
        explicit = getattr(config, "move_review_state_path", None)
        if explicit:
            return Path(explicit).expanduser()
        cfg_dir = getattr(config, "config_dir", None)
        if cfg_dir:
            return Path(cfg_dir).expanduser() / REVIEW_LEDGER_FILENAME
        cfg_db = getattr(config, "db_path", None)
        if cfg_db:
            return Path(cfg_db).expanduser().parent / REVIEW_LEDGER_FILENAME
    if db_path:
        return Path(db_path).expanduser().parent / REVIEW_LEDGER_FILENAME
    return Path.cwd() / REVIEW_LEDGER_FILENAME


def compute_evidence_digest(
    *,
    proposed_parent: str = "",
    genre_confidence: str = "",
    genre_source_families: Sequence[str] = (),
    genre_evidence_kind: str = "",
    identity_status: str = "",
    candidates: Optional[Sequence[Mapping[str, Any]]] = None,
) -> str:
    """Deterministic digest of a track's genre evidence lineage (timestamp-free)."""
    cand_rows: List[Dict[str, Any]] = []
    for c in candidates or ():
        if isinstance(c, Mapping):
            raw_g = c.get("genres") if c.get("genres") is not None else c.get("genre")
            genres = sorted({str(g).strip() for g in (raw_g or []) if str(g).strip()})
            cand_rows.append(
                {
                    "provider": str(c.get("provider") or ""),
                    "source_family": str(c.get("source_family") or ""),
                    "verification": str(c.get("verification") or ""),
                    "genres": genres,
                    "content_version": str(c.get("content_version") or ""),
                    "is_stale": bool(c.get("is_stale")),
                }
            )
        else:
            raw_g = getattr(c, "genre", None)
            if raw_g is None:
                raw_g = getattr(c, "genres", None)
            genres = sorted({str(g).strip() for g in (raw_g or []) if str(g).strip()})
            cand_rows.append(
                {
                    "provider": str(getattr(c, "provider", "") or ""),
                    "source_family": str(getattr(c, "source_family", "") or ""),
                    "verification": str(getattr(c, "verification", "") or ""),
                    "genres": genres,
                    "content_version": str(getattr(c, "content_version", "") or ""),
                    "is_stale": bool(getattr(c, "is_stale", False)),
                }
            )
    cand_rows.sort(
        key=lambda r: (
            r["source_family"],
            r["provider"],
            r["verification"],
            ",".join(r["genres"]),
            r["content_version"],
            r["is_stale"],
        )
    )
    payload = {
        "proposed_parent": canonical_genre(proposed_parent) or str(proposed_parent or "").strip(),
        "genre_confidence": str(genre_confidence or "").upper(),
        "genre_source_families": sorted({str(f).strip() for f in (genre_source_families or ()) if str(f).strip()}),
        "genre_evidence_kind": str(genre_evidence_kind or "").strip(),
        "identity_status": str(identity_status or "").strip(),
        "candidates": cand_rows,
    }
    return _sha256_json(payload)


def compute_proposal_digest(
    *,
    file_id: str,
    field: str = REVIEW_FIELD_PARENT,
    proposed_parent: str = "",
    destination_parent_id: str = "",
    destination_path: str = "",
    route_kind: str = "",
    origin_parent_id: str = "",
    content_version: str = "",
    decision_digest: str = "",
    evidence_digest: str = "",
    manual_snapshot: str = "",
) -> str:
    """Stable digest of a move proposal for equivalence & invalidation checks (NO timestamps)."""
    parent_norm = canonical_genre(proposed_parent) or str(proposed_parent or "").strip()
    dest_path_norm = str(destination_path or "").strip()
    if not dest_path_norm and parent_norm:
        dest_path_norm = f"Vault/{_vault_parent_folder_key(parent_norm)}/"
    payload = {
        "schema": REVIEW_LEDGER_SCHEMA,
        "file_id": str(file_id or "").strip(),
        "field": str(field or REVIEW_FIELD_PARENT),
        "proposed_parent": parent_norm,
        "destination_parent_id": str(destination_parent_id or "").strip(),
        "destination_path": dest_path_norm,
        "route_kind": str(route_kind or "").strip(),
        "origin_parent_id": str(origin_parent_id or "").strip(),
        "content_version": str(content_version or "").strip(),
        "decision_digest": str(decision_digest or "").strip(),
        "evidence_digest": str(evidence_digest or "").strip(),
        "manual_snapshot": str(manual_snapshot or "").strip(),
    }
    return _sha256_json(payload)


def _empty_ledger() -> Dict[str, Any]:
    return {
        "schema": REVIEW_LEDGER_SCHEMA,
        "updated_utc": "",
        "libraries": {},
    }


def _record_key(file_id: str, field: str = REVIEW_FIELD_PARENT) -> str:
    return f"{str(file_id).strip()}::{str(field or REVIEW_FIELD_PARENT).strip()}"


@contextmanager
def _ledger_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(f"{path}.lock")
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def load_review_state(path: Optional[Path | str]) -> Dict[str, Any]:
    """Read-only load of the canonical review ledger. Never creates files on read."""
    if not path:
        return _empty_ledger()
    target = Path(path)
    if not target.is_file():
        return _empty_ledger()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return _empty_ledger()
    if not isinstance(raw, dict) or raw.get("schema") != REVIEW_LEDGER_SCHEMA:
        return _empty_ledger()
    if not isinstance(raw.get("libraries"), dict):
        raw["libraries"] = {}
    return raw


def _save_review_state_unlocked(path: Path, ledger: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger["schema"] = REVIEW_LEDGER_SCHEMA
    ledger["updated_utc"] = _utc_iso()
    payload = json.dumps(ledger, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def get_review_record(
    ledger: Mapping[str, Any],
    library_scope: str,
    file_id: str,
    *,
    field: str = REVIEW_FIELD_PARENT,
) -> Optional[Dict[str, Any]]:
    libs = ledger.get("libraries") if isinstance(ledger, Mapping) else None
    if not isinstance(libs, Mapping):
        return None
    lib_bucket = libs.get(str(library_scope))
    if not isinstance(lib_bucket, Mapping):
        return None
    records = lib_bucket.get("records")
    if not isinstance(records, Mapping):
        return None
    rec = records.get(_record_key(file_id, field))
    return dict(rec) if isinstance(rec, Mapping) else None


def list_review_records(
    ledger: Mapping[str, Any],
    library_scope: str,
) -> Dict[str, Dict[str, Any]]:
    libs = ledger.get("libraries") if isinstance(ledger, Mapping) else None
    if not isinstance(libs, Mapping):
        return {}
    lib_bucket = libs.get(str(library_scope))
    if not isinstance(lib_bucket, Mapping):
        return {}
    records = lib_bucket.get("records")
    if not isinstance(records, Mapping):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for key, rec in records.items():
        if isinstance(rec, Mapping) and str(rec.get("field") or REVIEW_FIELD_PARENT) == REVIEW_FIELD_PARENT:
            fid = str(rec.get("file_id") or key.split("::", 1)[0])
            if fid:
                out[fid] = dict(rec)
    return out


def evaluate_review_match(
    record: Optional[Mapping[str, Any]],
    *,
    proposed_parent: str = "",
    destination_parent_id: str = "",
    destination_path: str = "",
    route_kind: str = "",
    origin_parent_id: str = "",
    content_version: str = "",
    decision_digest: str = "",
    evidence_digest: str = "",
    manual_snapshot: str = "",
    proposal_digest: str = "",
) -> Dict[str, Any]:
    """Compare a stored review record against a current proposal (timestamp-independent).

    Guarantees:
    - An unchanged or equivalent proposal (even with a new run timestamp) preserves active
      ``approved`` / ``rejected`` / ``deferred`` state.
    - Any material change in proposed parent, destination, origin, content version, evidence
      digest, decision digest, or manual snapshot invalidates approvals and returns prior
      rejections to explicit re-review (never silently approving).
    """
    if not record:
        return {
            "has_record": False,
            "stored_status": "",
            "effective_status": "",
            "matches_current": False,
            "stale": False,
            "stale_reasons": [],
            "is_rejected": False,
            "is_approved": False,
            "is_deferred": False,
            "is_corrected": False,
        }

    stored_status = str(record.get("status") or "")
    if stored_status == REVIEW_STATUS_REOPENED:
        return {
            "has_record": True,
            "stored_status": stored_status,
            "effective_status": "",
            "matches_current": False,
            "stale": False,
            "stale_reasons": [],
            "is_rejected": False,
            "is_approved": False,
            "is_deferred": False,
            "is_corrected": False,
        }

    if stored_status == REVIEW_STATUS_CORRECTED:
        # After a manual correction is persisted, the track stays marked corrected until explicitly
        # reviewed on the fresh proposal (never auto-approved!).
        return {
            "has_record": True,
            "stored_status": stored_status,
            "effective_status": REVIEW_STATUS_CORRECTED,
            "matches_current": False,
            "stale": False,
            "stale_reasons": [],
            "is_rejected": False,
            "is_approved": False,
            "is_deferred": False,
            "is_corrected": True,
        }

    if stored_status == REVIEW_STATUS_STALE:
        return {
            "has_record": True,
            "stored_status": stored_status,
            "effective_status": REVIEW_STATUS_STALE,
            "matches_current": False,
            "stale": True,
            "stale_reasons": list(record.get("invalidation_reasons") or ["previously_invalidated"]),
            "is_rejected": False,
            "is_approved": False,
            "is_deferred": False,
            "is_corrected": False,
        }

    cur_parent = canonical_genre(proposed_parent) or str(proposed_parent or "").strip()
    rec_parent = canonical_genre(str(record.get("proposed_parent") or "")) or str(record.get("proposed_parent") or "").strip()
    reasons: List[str] = []

    if rec_parent and cur_parent and rec_parent != cur_parent:
        reasons.append(f"proposed_parent_changed:{rec_parent}->{cur_parent}")
    elif rec_parent and not cur_parent:
        reasons.append("proposed_parent_cleared")

    rec_ver = str(record.get("content_version") or "").strip()
    cur_ver = str(content_version or "").strip()
    if rec_ver and cur_ver and rec_ver != cur_ver:
        reasons.append(f"content_version_changed:{rec_ver}->{cur_ver}")

    rec_dest_id = str(record.get("destination_parent_id") or "").strip()
    cur_dest_id = str(destination_parent_id or "").strip()
    if rec_dest_id and cur_dest_id and rec_dest_id != cur_dest_id:
        reasons.append("destination_parent_id_changed")
    elif stored_status == REVIEW_STATUS_APPROVED and bool(rec_dest_id) != bool(cur_dest_id):
        reasons.append("destination_availability_changed")

    rec_dest_path = str(record.get("destination_path") or "").strip()
    cur_dest_path = str(destination_path or "").strip()
    if rec_dest_path and cur_dest_path and rec_dest_path != cur_dest_path:
        reasons.append(f"destination_path_changed:{rec_dest_path}->{cur_dest_path}")

    rec_origin = str(record.get("origin_parent_id") or "").strip()
    cur_origin = str(origin_parent_id or "").strip()
    if rec_origin and cur_origin and rec_origin != cur_origin:
        reasons.append("origin_parent_changed")

    rec_route = str(record.get("route_kind") or "").strip()
    cur_route = str(route_kind or "").strip()
    if rec_route and cur_route and rec_route != cur_route:
        reasons.append(f"route_kind_changed:{rec_route}->{cur_route}")

    rec_dec = str(record.get("decision_digest") or "").strip()
    cur_dec = str(decision_digest or "").strip()
    if rec_dec and cur_dec and rec_dec != cur_dec:
        reasons.append("decision_digest_changed")

    rec_ev = str(record.get("evidence_digest") or "").strip()
    cur_ev = str(evidence_digest or "").strip()
    if rec_ev and cur_ev and rec_ev != cur_ev:
        reasons.append("evidence_digest_changed")

    rec_man = str(record.get("manual_snapshot") or "").strip()
    cur_man = str(manual_snapshot or "").strip()
    if rec_man and cur_man and rec_man != cur_man:
        reasons.append("manual_snapshot_changed")

    # Exact proposal_digest short-circuit when both are present and no material field differed.
    rec_pd = str(record.get("proposal_digest") or "").strip()
    cur_pd = str(proposal_digest or "").strip()
    if not reasons and rec_pd and cur_pd and rec_pd != cur_pd:
        # For rejections across offline/live surfaces where optional empty fields may differ,
        # only treat as stale if a concrete material field differed above; for approvals require
        # exact proposal_digest match when both exist.
        if stored_status == REVIEW_STATUS_APPROVED:
            reasons.append("proposal_digest_changed")

    if reasons:
        return {
            "has_record": True,
            "stored_status": stored_status,
            "effective_status": REVIEW_STATUS_STALE,
            "matches_current": False,
            "stale": True,
            "stale_reasons": reasons,
            "is_rejected": False,
            "is_approved": False,
            "is_deferred": False,
            "is_corrected": False,
        }

    return {
        "has_record": True,
        "stored_status": stored_status,
        "effective_status": stored_status,
        "matches_current": True,
        "stale": False,
        "stale_reasons": [],
        "is_rejected": stored_status == REVIEW_STATUS_REJECTED,
        "is_approved": stored_status == REVIEW_STATUS_APPROVED,
        "is_deferred": stored_status == REVIEW_STATUS_DEFERRED,
        "is_corrected": False,
    }


def is_proposal_rejected(
    ledger: Optional[Mapping[str, Any]],
    library_scope: str,
    *,
    file_id: str,
    proposed_parent: str,
    destination_parent_id: str = "",
    destination_path: str = "",
    route_kind: str = "",
    origin_parent_id: str = "",
    content_version: str = "",
    decision_digest: str = "",
    evidence_digest: str = "",
    manual_snapshot: str = "",
    proposal_digest: str = "",
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Canonical check used by BOTH Local App and CLI planners/executors to block rejected moves."""
    if not ledger:
        return False, None
    rec = get_review_record(ledger, library_scope, file_id)
    if not rec or str(rec.get("status") or "") != REVIEW_STATUS_REJECTED:
        return False, None
    match = evaluate_review_match(
        rec,
        proposed_parent=proposed_parent,
        destination_parent_id=destination_parent_id,
        destination_path=destination_path,
        route_kind=route_kind,
        origin_parent_id=origin_parent_id,
        content_version=content_version,
        decision_digest=decision_digest,
        evidence_digest=evidence_digest,
        manual_snapshot=manual_snapshot,
        proposal_digest=proposal_digest,
    )
    if match["is_rejected"]:
        return True, rec
    return False, None


def record_review_actions(
    path: Path | str,
    library_scope: str,
    items: Sequence[Mapping[str, Any]],
    *,
    action: str,
    source: str = "local_app",
    rejection_category: str = "",
    reason: str = "",
    suggested_parent: str = "",
    suggested_subgenre: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Atomically record operator review actions for one or more exact file IDs.

    Never deletes history. Never modifies SQLite, Google Sheets, or Drive.
    Approval does NOT mark metadata verified and does NOT approve missing-folder creation.
    Rejection does NOT require a reason and never invents a replacement genre.
    """
    act = str(action or "").strip().lower()
    if act not in VALID_REVIEW_ACTIONS:
        raise ValueError(f"Unsupported review action: {act!r}")
    cat = str(rejection_category or "").strip().lower()
    if act == "reject" and cat not in VALID_REJECTION_CATEGORIES:
        raise ValueError(f"Unsupported rejection_category: {cat!r}")

    sug_parent = ""
    sug_sub = ""
    if str(suggested_parent or "").strip():
        sug_parent = canonical_genre(suggested_parent)
        if not sug_parent:
            raise ValueError(f"Unknown canonical parent genre: {suggested_parent!r}")
    if str(suggested_subgenre or "").strip():
        sug_sub = canonical_subgenre(suggested_subgenre)
        if not sug_sub:
            raise ValueError(f"Unknown canonical subgenre: {suggested_subgenre!r}")
        if sug_parent and SUBGENRE_PARENT.get(sug_sub) != sug_parent:
            raise ValueError(
                f"Subgenre {sug_sub!r} belongs to {SUBGENRE_PARENT.get(sug_sub)!r}, not {sug_parent!r}"
            )

    stamp = _utc_iso(now)
    target_path = Path(path)
    updated: List[Dict[str, Any]] = []

    with _ledger_lock(target_path):
        ledger = load_review_state(target_path)
        lib_bucket = ledger.setdefault("libraries", {}).setdefault(
            str(library_scope), {"library_scope": str(library_scope), "records": {}}
        )
        records = lib_bucket.setdefault("records", {})

        for raw in items:
            fid = str(raw.get("file_id") or "").strip()
            if not fid:
                raise ValueError("Every review action item requires an exact file_id")
            field = str(raw.get("field") or REVIEW_FIELD_PARENT).strip() or REVIEW_FIELD_PARENT
            key = _record_key(fid, field)
            existing = dict(records.get(key) or {})
            history = list(existing.get("history") or [])

            proposed_parent = str(raw.get("proposed_parent") or existing.get("proposed_parent") or "").strip()
            proposed_subgenre = str(raw.get("proposed_subgenre") or existing.get("proposed_subgenre") or "").strip()
            dest_id = str(raw.get("destination_parent_id") or existing.get("destination_parent_id") or "").strip()
            dest_path = str(raw.get("destination_path") or existing.get("destination_path") or "").strip()
            route_kind = str(raw.get("route_kind") or existing.get("route_kind") or "").strip()
            origin_parent_id = str(raw.get("origin_parent_id") or existing.get("origin_parent_id") or "").strip()
            content_version = str(raw.get("content_version") or existing.get("content_version") or "").strip()
            decision_dig = str(raw.get("decision_digest") or existing.get("decision_digest") or "").strip()
            evidence_dig = str(raw.get("evidence_digest") or existing.get("evidence_digest") or "").strip()
            manual_snap = str(raw.get("manual_snapshot") or existing.get("manual_snapshot") or "").strip()
            provenance = dict(raw.get("provenance") or existing.get("provenance") or {})

            prop_digest = str(raw.get("proposal_digest") or "").strip() or compute_proposal_digest(
                file_id=fid,
                field=field,
                proposed_parent=proposed_parent,
                destination_parent_id=dest_id,
                destination_path=dest_path,
                route_kind=route_kind,
                origin_parent_id=origin_parent_id,
                content_version=content_version,
                decision_digest=decision_dig,
                evidence_digest=evidence_dig,
                manual_snapshot=manual_snap,
            )

            if act == "approve":
                new_status = REVIEW_STATUS_APPROVED
            elif act == "reject":
                new_status = REVIEW_STATUS_REJECTED
            elif act == "defer":
                new_status = REVIEW_STATUS_DEFERRED
            else:  # reopen / undo / clear_approval
                new_status = REVIEW_STATUS_REOPENED

            prev_status = str(existing.get("status") or "")
            history_entry: Dict[str, Any] = {
                "utc": stamp,
                "action": act,
                "previous_status": prev_status,
                "new_status": new_status,
                "source": str(source or "local_app"),
                "proposed_parent": proposed_parent,
                "destination_parent_id": dest_id,
                "destination_path": dest_path,
                "proposal_digest": prop_digest,
                "decision_digest": decision_dig,
                "evidence_digest": evidence_dig,
                "content_version": content_version,
            }
            if act == "reject":
                history_entry["rejection_category"] = cat
                if str(reason or "").strip():
                    history_entry["reason"] = str(reason).strip()
                if sug_parent or sug_sub:
                    history_entry["suggested_correction"] = {
                        "parent_genre": sug_parent,
                        "subgenre": sug_sub,
                    }
            elif str(reason or "").strip():
                history_entry["reason"] = str(reason).strip()
            history.append(history_entry)

            rec: Dict[str, Any] = {
                "library_scope": str(library_scope),
                "file_id": fid,
                "field": field,
                "status": new_status,
                "proposed_parent": proposed_parent,
                "proposed_subgenre": proposed_subgenre,
                "destination_parent_id": dest_id,
                "destination_path": dest_path,
                "route_kind": route_kind,
                "origin_parent_id": origin_parent_id,
                "content_version": content_version,
                "proposal_digest": prop_digest,
                "decision_digest": decision_dig,
                "evidence_digest": evidence_dig,
                "manual_snapshot": manual_snap,
                "provenance": provenance,
                "metadata_verified": False,
                "folder_creation_approved": False,
                "rejection_category": cat if act == "reject" else "",
                "reason": str(reason or "").strip() if act in ("reject", "defer", "reopen", "undo") else "",
                "suggested_correction": (
                    {"parent_genre": sug_parent, "subgenre": sug_sub}
                    if act == "reject" and (sug_parent or sug_sub)
                    else None
                ),
                "manual_correction_applied": bool(existing.get("manual_correction_applied", False))
                if act not in ("approve", "reject")
                else False,
                "invalidation_reasons": [],
                "created_utc": str(existing.get("created_utc") or stamp),
                "updated_utc": stamp,
                "source": str(source or "local_app"),
                "operator_action": act,
                "history": history,
            }
            records[key] = rec
            updated.append(rec)

        _save_review_state_unlocked(target_path, ledger)

    return {
        "updated_count": len(updated),
        "action": act,
        "updated_utc": stamp,
        "records": updated,
    }


def mark_approvals_stale(
    path: Path | str,
    library_scope: str,
    stale_by_file_id: Mapping[str, Sequence[str]],
    *,
    source: str = "local_app_preflight",
    now: Optional[datetime] = None,
) -> int:
    """Persist approval invalidation atomically when execution preflight detects drift."""
    if not stale_by_file_id:
        return 0
    stamp = _utc_iso(now)
    target_path = Path(path)
    changed = 0
    with _ledger_lock(target_path):
        ledger = load_review_state(target_path)
        lib_bucket = ledger.setdefault("libraries", {}).setdefault(
            str(library_scope), {"library_scope": str(library_scope), "records": {}}
        )
        records = lib_bucket.setdefault("records", {})
        for fid, reasons in stale_by_file_id.items():
            key = _record_key(fid, REVIEW_FIELD_PARENT)
            rec = dict(records.get(key) or {})
            if not rec:
                continue
            prev_status = str(rec.get("status") or "")
            history = list(rec.get("history") or [])
            history.append(
                {
                    "utc": stamp,
                    "action": "invalidate_stale",
                    "previous_status": prev_status,
                    "new_status": REVIEW_STATUS_STALE,
                    "source": source,
                    "reasons": list(reasons),
                }
            )
            rec["status"] = REVIEW_STATUS_STALE
            rec["invalidation_reasons"] = list(reasons)
            rec["updated_utc"] = stamp
            rec["operator_action"] = "invalidate_stale"
            rec["history"] = history
            records[key] = rec
            changed += 1
        if changed:
            _save_review_state_unlocked(target_path, ledger)
    return changed


def mark_manual_correction_applied(
    path: Path | str,
    library_scope: str,
    file_id: str,
    *,
    corrected_parent: str,
    corrected_subgenre: str = "",
    approval_hash: str = "",
    source: str = "local_app",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Record that a canonical manual classification lock was applied; never auto-approves."""
    stamp = _utc_iso(now)
    target_path = Path(path)
    with _ledger_lock(target_path):
        ledger = load_review_state(target_path)
        lib_bucket = ledger.setdefault("libraries", {}).setdefault(
            str(library_scope), {"library_scope": str(library_scope), "records": {}}
        )
        records = lib_bucket.setdefault("records", {})
        key = _record_key(file_id, REVIEW_FIELD_PARENT)
        existing = dict(records.get(key) or {})
        history = list(existing.get("history") or [])
        prev_status = str(existing.get("status") or "")
        history.append(
            {
                "utc": stamp,
                "action": "manual_correction_applied",
                "previous_status": prev_status,
                "new_status": REVIEW_STATUS_CORRECTED,
                "source": source,
                "corrected_parent": corrected_parent,
                "corrected_subgenre": corrected_subgenre,
                "manual_approval_hash": approval_hash,
            }
        )
        rec = {
            **existing,
            "library_scope": str(library_scope),
            "file_id": str(file_id),
            "field": REVIEW_FIELD_PARENT,
            "status": REVIEW_STATUS_CORRECTED,
            "corrected_parent": corrected_parent,
            "corrected_subgenre": corrected_subgenre,
            "manual_correction_applied": True,
            "metadata_verified": False,
            "folder_creation_approved": False,
            "invalidation_reasons": [],
            "created_utc": str(existing.get("created_utc") or stamp),
            "updated_utc": stamp,
            "source": source,
            "operator_action": "manual_correction_applied",
            "history": history,
        }
        records[key] = rec
        _save_review_state_unlocked(target_path, ledger)
    return rec


def export_review_labels(
    ledger: Mapping[str, Any],
    library_scope: str,
) -> Dict[str, Any]:
    """Deterministic positive/negative review label export for offline provider/genre analysis.

    Read-only export: never retrains models or modifies confidence thresholds.
    """
    records = list_review_records(ledger, library_scope)
    labels: List[Dict[str, Any]] = []
    positive = 0
    negative = 0
    for fid in sorted(records):
        rec = records[fid]
        status = str(rec.get("status") or "")
        prov = rec.get("provenance") or {}
        if status == REVIEW_STATUS_APPROVED:
            label = "positive"
            positive += 1
        elif status == REVIEW_STATUS_REJECTED:
            label = "negative"
            negative += 1
        else:
            label = status or "neutral"
        labels.append(
            {
                "file_id": fid,
                "field": str(rec.get("field") or REVIEW_FIELD_PARENT),
                "label": label,
                "status": status,
                "proposed_parent": str(rec.get("proposed_parent") or ""),
                "rejection_category": str(rec.get("rejection_category") or ""),
                "reason": str(rec.get("reason") or ""),
                "suggested_correction": rec.get("suggested_correction"),
                "corrected_parent": str(rec.get("corrected_parent") or ""),
                "genre_confidence": str(prov.get("genre_confidence") or ""),
                "genre_source_families": list(prov.get("genre_source_families") or []),
                "genre_evidence_kind": str(prov.get("genre_evidence_kind") or ""),
                "identity_status": str(prov.get("identity_status") or ""),
                "proposal_digest": str(rec.get("proposal_digest") or ""),
                "updated_utc": str(rec.get("updated_utc") or ""),
                "history_count": len(rec.get("history") or []),
            }
        )
    return {
        "schema": "musicvault.move_review_labels.v1",
        "library_scope": str(library_scope),
        "exported_utc": _utc_iso(),
        "auto_retrain": False,
        "confidence_thresholds_modified": False,
        "counts": {
            "total": len(labels),
            "positive": positive,
            "negative": negative,
            "other": len(labels) - positive - negative,
        },
        "labels": labels,
    }


# ---------------------------------------------------------------------------
# Canonical Taxonomy & Manual Correction Preview / Apply
# ---------------------------------------------------------------------------


def get_canonical_taxonomy() -> Dict[str, Any]:
    """Return validated canonical parent genres and subgenres grouped by parent."""
    parents = sorted({v for v in ALIASES_PARENT.values()} | {v for v in SUBGENRE_PARENT.values()})
    by_parent: Dict[str, List[str]] = {p: [] for p in parents}
    for sub, parent in sorted(SUBGENRE_PARENT.items()):
        by_parent.setdefault(parent, []).append(sub)
    return {
        "parents": parents,
        "subgenres_by_parent": by_parent,
        "subgenre_parent_map": dict(sorted(SUBGENRE_PARENT.items())),
    }


def preview_manual_correction(
    db: Any,
    config: Any,
    *,
    file_id: str,
    parent_genre: str,
    subgenre: str = "",
    allow_overwrite_locked: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read-only preview of a manual parent/subgenre lock using canonical taxonomy & lock checks.

    Writes NOTHING to SQLite, Sheets, or Drive. Produces a ``preview_hash`` bound to the exact
    change for separate explicit confirmation in :func:`apply_manual_correction`.
    """
    fid = str(file_id or "").strip()
    if not fid:
        raise ValueError("file_id is required")

    raw_parent = str(parent_genre or "").strip()
    raw_sub = str(subgenre or "").strip()
    if not raw_parent and not raw_sub:
        raise ValueError("Provide a canonical parent genre (and optional subgenre)")

    new_parent = canonical_genre(raw_parent) if raw_parent else ""
    if raw_parent and not new_parent:
        raise ValueError(
            f"{raw_parent!r} is not a configured canonical parent genre; choose from the validated taxonomy"
        )
    new_sub = canonical_subgenre(raw_sub) if raw_sub else ""
    if raw_sub and not new_sub:
        raise ValueError(
            f"{raw_sub!r} is not a configured canonical subgenre; choose from the validated taxonomy"
        )
    if new_parent and new_sub and SUBGENRE_PARENT.get(new_sub) != new_parent:
        raise ValueError(
            f"Incompatible pair: {new_sub!r} belongs to {SUBGENRE_PARENT.get(new_sub)!r}, not {new_parent!r}"
        )

    with closing(db._get_connection()) as conn:
        t_row = conn.execute(
            "SELECT file_id, name, artist, title, version, quarantined FROM tracks WHERE file_id=?",
            (fid,),
        ).fetchone()
        if t_row is None:
            raise ValueError(f"Track {fid!r} not found in inventory")
        fd_rows = conn.execute(
            "SELECT field_name, value, level, state, reason FROM field_decisions "
            "WHERE file_id=? AND field_name IN ('genre', 'subgenre')",
            (fid,),
        ).fetchall()

    existing = {
        str(r["field_name"]): {
            "value": str(r["value"] or ""),
            "level": str(r["level"] or ""),
            "state": str(r["state"] or ""),
            "reason": str(r["reason"] or ""),
        }
        for r in fd_rows
    }
    locked_parent = (
        canonical_genre(existing["genre"]["value"])
        if str(existing.get("genre", {}).get("state") or "") == "USER_LOCKED"
        else ""
    )
    locked_sub = (
        canonical_subgenre(existing["subgenre"]["value"])
        if str(existing.get("subgenre", {}).get("state") or "") == "USER_LOCKED"
        else ""
    )
    current_parent = canonical_genre(existing.get("genre", {}).get("value") or "")
    current_sub = canonical_subgenre(existing.get("subgenre", {}).get("value") or "")

    holds: List[Dict[str, Any]] = []
    if int(t_row["quarantined"] or 0):
        holds.append(
            {
                "file_id": fid,
                "action": "quarantined",
                "reason": "Track is quarantined; manual classification cannot override quarantine",
            }
        )
    if locked_parent and new_parent and locked_parent != new_parent and not allow_overwrite_locked:
        holds.append(
            {
                "file_id": fid,
                "action": "existing_manual_lock_protected",
                "locked_parent": locked_parent,
                "new_parent": new_parent,
                "reason": (
                    f"Existing USER_LOCKED parent genre ({locked_parent}) is protected; "
                    "explicitly confirm lock replacement if you intend to change it."
                ),
            }
        )
    if new_parent and not new_sub and locked_sub and SUBGENRE_PARENT.get(locked_sub) != new_parent:
        holds.append(
            {
                "file_id": fid,
                "action": "locked_subgenre_conflicts_with_parent",
                "locked_subgenre": locked_sub,
                "new_parent": new_parent,
                "reason": (
                    f"Changing parent to {new_parent} contradicts existing USER_LOCKED subgenre "
                    f"{locked_sub}; supply a compatible subgenre in the same correction."
                ),
            }
        )
    if new_sub and not new_parent:
        implied = SUBGENRE_PARENT.get(new_sub, "")
        eff_parent = locked_parent or current_parent
        if not eff_parent:
            holds.append(
                {
                    "file_id": fid,
                    "action": "parent_missing",
                    "reason": "No accepted or locked parent genre; supply Parent Genre with subgenre.",
                }
            )
        elif eff_parent != implied:
            holds.append(
                {
                    "file_id": fid,
                    "action": "parent_mismatch",
                    "reason": f"{new_sub} belongs to {implied}, not current parent {eff_parent}.",
                }
            )
        else:
            new_parent = eff_parent

    target_parent = new_parent or locked_parent or current_parent
    target_sub = new_sub or (locked_sub if target_parent == locked_parent else "")
    parent_changed = bool(new_parent and (new_parent != locked_parent))
    sub_changed = bool(new_sub and (new_sub != locked_sub))
    changed_fields = [f for f, ch in (("genre", parent_changed), ("subgenre", sub_changed)) if ch]

    changes: List[Dict[str, Any]] = []
    if not holds and changed_fields:
        action = (
            "set_pair"
            if parent_changed and sub_changed
            else ("set_parent" if parent_changed else "set_subgenre")
        )
        changes.append(
            {
                "file_id": fid,
                "row": 0,
                "artist": str(t_row["artist"] or ""),
                "title": str(t_row["title"] or t_row["name"] or ""),
                "name": str(t_row["name"] or ""),
                "content_version": str(t_row["version"] or ""),
                "action": action,
                "previous_parent": current_parent,
                "previous_subgenre": current_sub,
                "locked_parent": locked_parent,
                "locked_subgenre": locked_sub,
                "new_parent": target_parent,
                "new_subgenre": target_sub,
                "changed_fields": changed_fields,
                "destination_preview": destination_preview(target_parent, target_sub),
                "reason": "explicit operator manual correction; validated against canonical taxonomy",
            }
        )

    payload = {
        "version": MANUAL_CLASSIFY_VERSION,
        "mode": "operator_move_review_manual_correction",
        "file_id": fid,
        "changes": [
            {
                "file_id": c["file_id"],
                "new_parent": c["new_parent"],
                "new_subgenre": c["new_subgenre"],
                "changed_fields": c["changed_fields"],
                "action": c["action"],
                "content_version": c["content_version"],
            }
            for c in changes
        ],
        "holds": [{k: h.get(k) for k in ("file_id", "action")} for h in holds],
    }
    return {
        "version": MANUAL_CLASSIFY_VERSION,
        "mode": "operator_move_review_manual_correction",
        "generated_utc": _utc_iso(now),
        "preview_only": True,
        "authorizes_move": False,
        "auto_approves_proposal": False,
        "file_id": fid,
        "changes": changes,
        "holds": holds,
        "preview_hash": _sha256_json(payload),
        "sheet_sync": {
            "writes_sheet_cells": False,
            "status": "separate_safe_sheet_sync_required",
            "detail": (
                "Persisting a manual correction locks USER_LOCKED authority in local DB with an "
                "audited journal. It NEVER silently overwrites Google Sheets cells; review and sync "
                "Sheet cells separately through the existing safe Sheet preview/sync path."
            ),
        },
        "next_step": (
            "Confirm to persist USER_LOCKED authority, then review the freshly generated move "
            "proposal before approving or executing any move."
        ),
    }


def apply_manual_correction(
    db: Any,
    config: Any,
    plan: Dict[str, Any],
    *,
    approval_hash: str,
    journal_path: Path | str,
    allow_writes: bool = False,
    review_state_path: Optional[Path | str] = None,
    library_scope: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Persist a previewed manual correction via canonical ``apply_manual_classification``.

    Never silently writes Google Sheets, never auto-moves, and never auto-approves the fresh
    proposal that results from the correction.
    """
    if str(plan.get("mode") or "") != "operator_move_review_manual_correction":
        return {"applied": False, "refused": "wrong_plan_mode", "writes": 0}
    if plan.get("holds"):
        return {
            "applied": False,
            "refused": "plan_has_holds",
            "holds": plan.get("holds"),
            "writes": 0,
        }
    result = apply_manual_classification(
        db,
        config,
        plan,
        approval_hash=approval_hash,
        journal_path=str(journal_path),
        allow_writes=allow_writes,
        now=now,
    )
    if result.get("applied") and review_state_path and library_scope:
        for change in plan.get("changes") or []:
            mark_manual_correction_applied(
                review_state_path,
                library_scope,
                str(change.get("file_id") or ""),
                corrected_parent=str(change.get("new_parent") or ""),
                corrected_subgenre=str(change.get("new_subgenre") or ""),
                approval_hash=str(approval_hash),
                source="local_app",
                now=now,
            )
    result["auto_approved"] = False
    result["requires_fresh_review"] = True
    return result
