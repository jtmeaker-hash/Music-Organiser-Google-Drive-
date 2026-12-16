"""Move Review & Guarded Batch Execution service for MusicVault Local v0.3.0.

Principles & safety invariants:
- Reuses the existing canonical routing & execution engine (``routing.assess_route``,
  ``master_parent.build_master_parent_plan``, ``master_parent.execute_master_parent_plan``,
  ``master_parent.reconcile_master_parent_journal``, ``master_parent.build_master_parent_rollback``,
  ``manual_classify``). Does NOT create a second routing or move engine.
- Complete exact-ID candidate pool across Source-to-Vault and Vault-correction scopes with ZERO
  truncation and ZERO double counting.
- Default read-only: write endpoints refuse unless explicitly opted in.
- No live moves without explicit live opt-in, live Drive + Sheets transports, fresh exact-ID plan,
  digest/evidence/version/origin/destination/manual verification, pre-execution verified SQLite
  backup, OS database lock, and explicit per-execution confirmation.
- Missing folder creation is NEVER a side effect of approving a track classification.
- If live transports cannot safely connect, returns an explicit ``preview_export_only`` mode with
  honest blocker diagnostics and supported CLI handoff — never fake execution.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import pathlib
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..config import Config
from ..core.coverage import _disabled_families
from ..core.genre import canonical_genre, canonical_subgenre
from ..core.library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_SOURCE,
    MEMBERSHIP_UNKNOWN,
    MEMBERSHIP_VAULT,
)
from ..core.manual_state import build_manual_snapshot, snapshot_record
from ..core.master_parent import (
    build_master_parent_plan,
    build_master_parent_rollback,
    execute_master_parent_plan,
    reconcile_master_parent_journal,
)
from ..core.master_plan import (
    FAILED_STATES,
    MASTER_PARENT_JOURNAL_KIND,
    SUCCESS_STATES,
    UNSAFE_STATES,
    item_records,
    journal_progress,
    load_journal,
    totals_from_journal,
)
from ..core.matcher import extract_version_tokens
from ..core.move_review import (
    REVIEW_STATUS_APPROVED,
    REVIEW_STATUS_CORRECTED,
    REVIEW_STATUS_DEFERRED,
    REVIEW_STATUS_REJECTED,
    REVIEW_STATUS_STALE,
    apply_manual_correction,
    compute_evidence_digest,
    compute_proposal_digest,
    evaluate_review_match,
    export_review_labels,
    get_canonical_taxonomy,
    library_scope_id,
    list_review_records,
    load_review_state,
    mark_approvals_stale,
    preview_manual_correction,
    record_review_actions,
    resolve_review_state_path,
)
from ..core.organizer import _vault_parent_folder_key
from ..core.parent_route_batch import (
    BATCH_HARD_CAP_ITEMS,
    ROUTE_SOURCE_TO_VAULT,
    ROUTE_VAULT_CORRECTION,
    compute_parent_batch_sha256,
)
from ..core.routing import assess_route
from ..core.rules import hdrr_policy_from_config
from ..core.vault_folders import folder_key as canonical_folder_key
from ..db import Database
from ..db_lock import database_lock
from .adapter import REASON_EXPLANATIONS, ReadOnlyEngineAdapter, open_readonly_sqlite

MAX_REVIEW_PAGE_SIZE = 200
SAFE_EXPORT_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,140}\.(json|csv|jsonl)$")
VALID_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

# Mutually exclusive engine partition buckets (always sum to evaluated_total).
ENGINE_BUCKETS = (
    "ready",
    "deferred",
    "missing_folder",
    "already_correct",
    "held",
    "unknown",
)

# Mutually exclusive effective UI statuses (always sum to evaluated_total).
EFFECTIVE_STATUSES = (
    "executing",
    "moved",
    "failed",
    "unknown_outcome",
    "stale",
    "rejected",
    "corrected",
    "approved",
    "deferred",
    "missing_folder",
    "ready",
    "already_correct",
    "held",
    "unknown",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _file_sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def create_verified_sqlite_backup(src_db: pathlib.Path, backup_dir: pathlib.Path) -> Dict[str, Any]:
    """Create and verify a read-only online SQLite backup before any live mutation.

    Uses Python's sqlite3 online backup API (same contract as ``tools/stage_a_snapshot.py``).
    Refuses to overwrite an existing backup file and fails closed if integrity_check != ok.
    """
    if not src_db.is_file():
        raise RuntimeError(f"Pre-execution backup refused: source database not found ({src_db.name}).")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = _utc_stamp()
    nonce = uuid.uuid4().hex[:6]
    dest = backup_dir / f"mv_pre_exec_backup_{stamp}_{nonce}.db"
    if dest.exists():
        raise RuntimeError("Pre-execution backup refused: destination already exists.")
    source = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
    try:
        target = sqlite3.connect(str(dest), timeout=5.0)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()

    # Independent read-only verification of the backup snapshot.
    check_conn = sqlite3.connect(f"file:{dest}?mode=ro", uri=True, timeout=5.0)
    try:
        quick = str(check_conn.execute("PRAGMA quick_check").fetchone()[0])
        integrity = str(check_conn.execute("PRAGMA integrity_check").fetchone()[0])
        user_ver = int(check_conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        check_conn.close()

    if quick.lower() != "ok" or integrity.lower() != "ok":
        raise RuntimeError(
            f"Pre-execution backup verification failed: quick_check={quick}, integrity_check={integrity}."
        )
    return {
        "filename": dest.name,
        "path": str(dest),
        "created_utc": _utc_now(),
        "size_bytes": dest.stat().st_size,
        "sha256": _file_sha256(dest),
        "quick_check": quick,
        "integrity_check": integrity,
        "user_version": user_ver,
        "recovery_note": (
            "A database backup protects local SQLite state only; it does NOT undo Google Drive moves. "
            "Original parent IDs are preserved in the execution journal and rollback manifest."
        ),
    }


def _extract_mix_version(title: str, filename: str) -> str:
    """Surface remix/VIP/edit/mix version label from title or filename for human review."""
    raw = str(title or "").strip() or str(filename or "").strip()
    _, vtokens, remixer = extract_version_tokens(raw)
    parts: List[str] = []
    if remixer:
        parts.append(remixer)
    if vtokens:
        parts.extend(sorted(vtokens))
    if not parts:
        # Also catch explicit "(... Mix/Edit/Remix/VIP/Bootleg)" or "- ... Mix" suffixes.
        m = re.search(
            r"[\(\[]([^)\]]*(?:mix|remix|edit|vip|bootleg|flip|version|mashup|rework)[^)\]]*)[\)\]]",
            raw,
            flags=re.IGNORECASE,
        )
        if m:
            parts.append(m.group(1).strip())
        else:
            m2 = re.search(
                r"-\s*([^-./]*(?:mix|remix|edit|vip|bootleg|flip|version|mashup|rework)[^-./]*)",
                str(filename or ""),
                flags=re.IGNORECASE,
            )
            if m2:
                parts.append(m2.group(1).strip())
    return " · ".join(parts)


def _safe_drive_url(file_id: str, *, demo_mode: bool = False) -> str:
    fid = str(file_id or "").strip()
    if demo_mode or not fid or not VALID_DRIVE_ID_RE.match(fid):
        return ""
    if fid.startswith(("FID_", "TEST_", "DEMO_", "MOCK_")):
        return ""
    return f"https://drive.google.com/file/d/{fid}/view"


def _normalize_evidence_lineage(
    genre_evidence_kind: str,
    genre_source_families: Sequence[str],
    manual_locked: bool,
) -> str:
    kind = str(genre_evidence_kind or "").strip()
    if manual_locked:
        return "manual_lock"
    if kind:
        return kind
    fams = {str(f).lower() for f in (genre_source_families or ()) if str(f)}
    if "artist_rule" in fams:
        return "artist_rule_hint"
    if len(fams - {"embedded", "manual", "artist_rule"}) >= 2:
        return "recording_corroborated"
    if len(fams - {"embedded", "manual", "artist_rule"}) == 1:
        return "recording_single_source"
    if "embedded" in fams:
        return "embedded_tag"
    return "unknown"


class MoveReviewService:
    """Coordinates Move Review inventory, review state, manual corrections, and guarded execution."""

    def __init__(
        self,
        *,
        adapter: ReadOnlyEngineAdapter,
        db_path: pathlib.Path | str,
        config_dir: Optional[pathlib.Path | str] = None,
        export_dir: Optional[pathlib.Path | str] = None,
        review_state_path: Optional[pathlib.Path | str] = None,
        plan_path: Optional[pathlib.Path | str] = None,
        allow_review_writes: bool = False,
        allow_live_moves: bool = False,
        demo_mode: bool = False,
        drive_factory: Optional[Callable[[Config], Any]] = None,
        sheets_factory: Optional[Callable[[Config], Any]] = None,
        enforce_licensing_default: bool = False,
    ) -> None:
        self.adapter = adapter
        self.db_path = pathlib.Path(db_path).expanduser()
        self.config_dir = pathlib.Path(config_dir).expanduser() if config_dir else self.db_path.parent
        self.export_dir = (
            pathlib.Path(export_dir).expanduser()
            if export_dir
            else (self.config_dir / "exports")
        )
        # Owner reconciliation exports use the central direct-Download utility unless an explicit
        # Local --export-dir override is supplied.
        self.owner_export_dir = pathlib.Path(export_dir).expanduser() if export_dir else None
        self.backup_dir = self.export_dir / "backups"
        self.plan_path = pathlib.Path(plan_path).expanduser() if plan_path else None
        self.allow_review_writes = bool(allow_review_writes or allow_live_moves)
        self.allow_live_moves = bool(allow_live_moves)
        self.demo_mode = bool(demo_mode)
        self._drive_factory = drive_factory
        self._sheets_factory = sheets_factory
        self.enforce_licensing_default = bool(enforce_licensing_default)

        cfg = self._load_config()
        self.review_state_path = resolve_review_state_path(
            cfg, db_path=self.db_path, override_path=review_state_path
        )
        self._live_lock = threading.Lock()
        self._live_plan_cache: Optional[Dict[str, Any]] = None
        self._live_plan_utc: str = ""
        self._live_error: str = ""

        # Server-side pending execution plans & active/recent jobs (never trusted from client!).
        self._exec_lock = threading.Lock()
        self._pending_plans: Dict[str, Dict[str, Any]] = {}
        self._pending_corrections: Dict[str, Dict[str, Any]] = {}
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._active_job_id: Optional[str] = None
        self._idempotency_jobs: Dict[str, str] = {}

    def _load_config(self) -> Config:
        cfg = Config(config_dir=self.config_dir)
        cfg.db_path = self.db_path
        return cfg

    def library_scope(self) -> str:
        cfg = self._load_config()
        return library_scope_id(
            str(getattr(cfg, "source_folder_id", "") or ""),
            str(getattr(cfg, "vault_folder_id", "") or ""),
            db_name=self.db_path.name,
        )

    def _resolve_transports(self, cfg: Config) -> Tuple[Optional[Any], Optional[Any], str]:
        """Resolve Drive + Sheets services safely. Never guesses or fabricates live access."""
        drive = None
        sheets = None
        if self._drive_factory is not None:
            try:
                drive = self._drive_factory(cfg)
            except Exception as exc:
                return None, None, f"Drive transport unavailable: {cfg.redact(exc)}"
        if self._sheets_factory is not None:
            try:
                sheets = self._sheets_factory(cfg)
            except Exception as exc:
                return None, None, f"Sheets transport unavailable: {cfg.redact(exc)}"
        if drive is not None and sheets is not None:
            return drive, sheets, ""
        if self._drive_factory is not None or self._sheets_factory is not None:
            missing = []
            if drive is None:
                missing.append("Drive")
            if sheets is None:
                missing.append("Sheets")
            return None, None, f"Missing live transport(s): {', '.join(missing)}"

        # Attempt standard GoogleAuthManager ONLY when credentials/token exist locally and live moves are enabled.
        if not self.allow_live_moves:
            return None, None, "Live Drive/Sheets transport is disabled (start with --enable-live-moves for live preflight/execution)."
        if not str(getattr(cfg, "source_folder_id", "") or "").strip() or not str(getattr(cfg, "vault_folder_id", "") or "").strip():
            return None, None, "Source and Vault folder IDs are not configured in config_dir."
        if not str(getattr(cfg, "sheet_id", "") or "").strip():
            return None, None, "Google Sheet ID is not configured; manual authority cannot be verified."
        try:
            from ..cli.commands import _resolve_drive_service, _resolve_sheets_service

            drive = _resolve_drive_service(cfg, None)
            sheets = _resolve_sheets_service(cfg, None)
        except Exception as exc:
            return None, None, f"Live Google authentication unavailable: {cfg.redact(exc)}"
        if drive is None or sheets is None:
            return None, None, "Google Drive/Sheets credentials are not authorized locally; operating in preview/export-only mode."
        return drive, sheets, ""

    def capabilities(self) -> Dict[str, Any]:
        cfg = self._load_config()
        drive, sheets, blocker = self._resolve_transports(cfg)
        live_connected = drive is not None and sheets is not None
        return {
            "read_only": not self.allow_review_writes,
            "review_writes_enabled": self.allow_review_writes,
            "live_moves_enabled": self.allow_live_moves,
            "live_transports_connected": live_connected,
            "live_execution_ready": bool(self.allow_live_moves and live_connected),
            "execution_surface_mode": (
                "guarded_live_execution"
                if (self.allow_live_moves and live_connected)
                else "preview_export_only"
            ),
            "live_blocker": "" if live_connected else blocker,
            "max_internal_batch_size": BATCH_HARD_CAP_ITEMS,
            "enforce_licensing_default": self.enforce_licensing_default,
            "library_scope": self.library_scope(),
            "taxonomy": get_canonical_taxonomy(),
            "acoustic_policy": "RETIRED_all_acoustic_evidence",
            "acoustic_controls_available": False,
            "owner_reconciliation_available": True,
            "owner_reconciliation_read_only_default": True,
            "owner_reconciliation_export_requires_separate_opt_in": True,
        }

    # ------------------------------------------------------------------
    # Plan loading & execution journal state lookup
    # ------------------------------------------------------------------

    def _load_plan_export_if_present(self) -> Tuple[Optional[Dict[str, Any]], str]:
        target = self.plan_path
        if target and target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("mode") == "drive_parent_route_batch_plan":
                    return data, target.name
            except Exception:
                return None, ""
        return None, ""

    def _latest_journal_states(self) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        """Read latest master/batch execution journals from SQLite read-only."""
        per_file: Dict[str, Dict[str, Any]] = {}
        runs: List[Dict[str, Any]] = []
        try:
            with closing(open_readonly_sqlite(self.db_path)) as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rollback_manifests'"
                ).fetchone()
                if not has_tbl:
                    return per_file, runs
                rows = conn.execute(
                    "SELECT manifest_id, status, payload_json, updated_utc FROM rollback_manifests "
                    "WHERE manifest_id LIKE 'drive_master_parent_execution_%' "
                    "   OR manifest_id LIKE 'drive_parent_route_batch_execution_%' "
                    "ORDER BY updated_utc ASC, rowid ASC"
                ).fetchall()
        except Exception:
            return per_file, runs

        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            mid = str(r["manifest_id"] or "")
            kind = str(payload.get("kind") or "")
            updated = str(payload.get("updated_utc") or r["updated_utc"] or "")
            if kind == MASTER_PARENT_JOURNAL_KIND:
                runs.append(
                    {
                        "manifest_id": mid,
                        "plan_sha256": str(payload.get("plan_sha256") or ""),
                        "status": str(payload.get("status") or r["status"] or ""),
                        "created_utc": str(payload.get("created_utc") or ""),
                        "updated_utc": updated,
                        "counts": totals_from_journal(payload),
                        "progress": journal_progress(payload),
                        "batches": len(payload.get("batches") or []),
                        "resumed": bool(payload.get("resumed")),
                    }
                )
            for fid, rec in item_records(payload).items():
                st = str(rec.get("state") or "")
                if not st:
                    continue
                per_file[fid] = {
                    "manifest_id": mid,
                    "plan_sha256": str(payload.get("plan_sha256") or ""),
                    "state": st,
                    "detail": str(rec.get("detail") or ""),
                    "destination_parent_id": str(rec.get("destination_parent_id") or ""),
                    "source_parent_id": str(rec.get("source_parent_id") or ""),
                    "original_parents": list(rec.get("original_parents") or []),
                    "local_membership": str(rec.get("local_membership") or ""),
                    "needs_local_repair": bool(rec.get("needs_local_repair")),
                    "updated_utc": str(rec.get("updated_utc") or updated),
                }

        # Overlay active in-memory job states for immediate executing visibility.
        with self._exec_lock:
            for job in self._jobs.values():
                if job.get("status") == "running":
                    for fid in job.get("file_ids") or []:
                        cur = per_file.get(fid)
                        if not cur or cur.get("plan_sha256") != job.get("plan_sha256"):
                            per_file[fid] = {
                                "manifest_id": str(job.get("manifest_id") or ""),
                                "plan_sha256": str(job.get("plan_sha256") or ""),
                                "state": "in_progress",
                                "detail": "batch execution currently running",
                                "updated_utc": _utc_now(),
                            }

        runs.sort(key=lambda x: str(x.get("updated_utc") or ""), reverse=True)
        return per_file, runs

    def refresh_live_plan(self, *, enforce_licensing: Optional[bool] = None) -> Dict[str, Any]:
        """Run a fresh read-only canonical master parent plan against live Drive + Sheets."""
        cfg = self._load_config()
        drive, sheets, blocker = self._resolve_transports(cfg)
        if drive is None or sheets is None:
            with self._live_lock:
                self._live_error = blocker
            return {"refreshed": False, "live": False, "blocker": blocker}
        lic = self.enforce_licensing_default if enforce_licensing is None else bool(enforce_licensing)
        ro_db = Database(self.db_path, initialize=False, read_only=True)
        manual_snap = build_manual_snapshot(
            ro_db,
            sheets=sheets,
            spreadsheet_id=str(getattr(cfg, "sheet_id", "") or ""),
        )
        # Pass empty review_state for inventory inspection so rejected rows remain visible
        # in Move Review (tagged rejected + blocked_in_engine=True) rather than silently vanishing!
        plan = build_master_parent_plan(
            cfg,
            ro_db,
            drive,
            mode="all",
            scope="all",
            manual_snapshot=manual_snap,
            field_level=True,
            enforce_licensing=lic,
            review_state={},
        )
        now = _utc_now()
        with self._live_lock:
            self._live_plan_cache = plan
            self._live_plan_utc = now
            self._live_error = ""
        return {
            "refreshed": True,
            "live": True,
            "refreshed_utc": now,
            "plan_sha256": str(plan.get("plan_sha256") or ""),
            "counts": dict(plan.get("counts") or {}),
        }

    # ------------------------------------------------------------------
    # Complete Canonical Candidate Inventory (NO truncation, ZERO double count)
    # ------------------------------------------------------------------

    def build_inventory(self, *, refresh_live: bool = False) -> Dict[str, Any]:
        """Build complete exact-ID Move Review inventory across Source + Vault scopes."""
        if refresh_live:
            self.refresh_live_plan()

        snap, stale = self.adapter._get_snapshot()
        cfg = self._load_config()
        lib_scope = self.library_scope()
        ledger = load_review_state(self.review_state_path)
        review_records = list_review_records(ledger, lib_scope)
        journal_by_file, recent_runs = self._latest_journal_states()

        # Determine provenance source: live preflight cache > explicit plan export > local DB snapshot.
        plan_doc: Optional[Dict[str, Any]] = None
        source_mode = "local_db_snapshot"
        source_label = "Local DB snapshot (offline read-only)"
        is_live = False
        refreshed_utc = snap.observed_utc
        plan_sha = ""
        plan_file = ""

        with self._live_lock:
            cached_live = self._live_plan_cache
            cached_live_utc = self._live_plan_utc
            live_err = self._live_error

        if cached_live is not None:
            plan_doc = cached_live
            source_mode = "live_preflight"
            source_label = "Live Drive + Sheets canonical preflight"
            is_live = True
            refreshed_utc = cached_live_utc or str(plan_doc.get("created_utc") or snap.observed_utc)
            plan_sha = str(plan_doc.get("plan_sha256") or "")
        else:
            exp_plan, exp_name = self._load_plan_export_if_present()
            if exp_plan is not None:
                plan_doc = exp_plan
                source_mode = "cached_plan_export"
                source_label = f"Cached canonical plan export ({exp_name})"
                is_live = False
                refreshed_utc = str(plan_doc.get("created_utc") or snap.observed_utc)
                plan_sha = str(plan_doc.get("plan_sha256") or "")
                plan_file = exp_name

        # Index plan entries by exact file_id (each ID belongs to exactly ONE engine partition).
        plan_items: Dict[str, Dict[str, Any]] = {}
        plan_deferred: Dict[str, Dict[str, Any]] = {}
        plan_missing: Dict[str, Dict[str, Any]] = {}
        plan_correct: Dict[str, Dict[str, Any]] = {}
        plan_holds: Dict[str, Dict[str, Any]] = {}
        proposed_folders_by_key: Dict[str, Dict[str, Any]] = {}

        if plan_doc is not None:
            for item in plan_doc.get("items") or []:
                fid = str(item.get("file_id") or "")
                if fid:
                    plan_items[fid] = item
            for item in plan_doc.get("deferred") or []:
                fid = str(item.get("file_id") or "")
                if fid and fid not in plan_items:
                    plan_deferred[fid] = item
            for item in plan_doc.get("folder_proposals") or []:
                fid = str(item.get("file_id") or "")
                if fid and fid not in plan_items and fid not in plan_deferred:
                    plan_missing[fid] = item
            for item in plan_doc.get("already_correct") or []:
                fid = str(item.get("file_id") or "")
                if fid and fid not in plan_items and fid not in plan_deferred and fid not in plan_missing:
                    plan_correct[fid] = item
            for item in plan_doc.get("holds") or []:
                fid = str(item.get("file_id") or "")
                if (
                    fid
                    and fid not in plan_items
                    and fid not in plan_deferred
                    and fid not in plan_missing
                    and fid not in plan_correct
                ):
                    plan_holds[fid] = item
            for pf in plan_doc.get("proposed_folders") or []:
                fk = str(pf.get("folder_key") or "")
                if fk:
                    proposed_folders_by_key[fk] = dict(pf)

        # Build canonical track view map by exact file_id.
        views_by_id: Dict[str, Mapping[str, Any]] = {str(v["file_id"]): v for v in snap.views}
        cands_by_id: Mapping[str, List[Dict[str, Any]]] = snap.candidates_raw

        # If a plan export was supplied with explicit requested_file_ids, ensure every evaluated ID
        # in the plan AND every track in DB union is represented cleanly without duplication.
        plan_eval_ids: List[str] = []
        if plan_doc is not None:
            req_ids = [str(f) for f in (plan_doc.get("requested_file_ids") or []) if str(f)]
            if req_ids:
                plan_eval_ids = list(dict.fromkeys(req_ids))
            else:
                plan_eval_ids = list(
                    dict.fromkeys(
                        list(plan_items)
                        + list(plan_deferred)
                        + list(plan_missing)
                        + list(plan_correct)
                        + list(plan_holds)
                    )
                )
        ordered_ids: List[str] = list(
            dict.fromkeys(
                (plan_eval_ids if plan_doc is not None else [])
                + [str(v["file_id"]) for v in snap.views]
            )
        )
        # If a plan_doc covers a specific scope (e.g., source-only 907-ID fixture) while the DB
        # also holds Vault tracks, keep ALL tracks in the union AND mark out-of-plan tracks cleanly
        # OR evaluate them from the local snapshot so nothing is hidden!
        plan_scope = str((plan_doc or {}).get("scope") or "all")

        rows: List[Dict[str, Any]] = []
        engine_counts: Counter = Counter({k: 0 for k in ENGINE_BUCKETS})
        status_counts: Counter = Counter({k: 0 for k in EFFECTIVE_STATUSES})
        route_scope_counts: Counter = Counter()
        dest_counts: Counter = Counter()
        missing_folder_counts: Counter = Counter()

        for fid in ordered_ids:
            v = views_by_id.get(fid)
            cands = cands_by_id.get(fid) or []

            name = str((v or {}).get("name") or "")
            artist = str((v or {}).get("artist") or "")
            title = str((v or {}).get("title") or "")
            content_version = str((v or {}).get("content_version") or "")
            membership_role = str((v or {}).get("membership_role") or MEMBERSHIP_UNKNOWN)
            actual_folder = str((v or {}).get("actual_folder") or "")
            actual_subfolder = str((v or {}).get("actual_subfolder") or "")
            observed_placement = str((v or {}).get("observed_placement") or "unknown")
            fields = (v or {}).get("fields") or {}
            genre_f = fields.get("genre") or {}
            sub_f = fields.get("subgenre") or {}
            bpm_f = fields.get("bpm") or {}
            key_f = fields.get("key") or {}

            manual_locked_genre = bool(genre_f.get("manual_locked"))
            manual_lock_value = str(genre_f.get("manual_lock_value") or "")
            manual_locked_sub = bool(sub_f.get("manual_locked"))
            manual_lock_sub_value = str(sub_f.get("manual_lock_value") or "")

            current_path = self._format_current_path(membership_role, actual_folder, actual_subfolder)
            current_parent_id = ""
            proposed_parent = str((v or {}).get("intended_parent_folder") or "")
            proposed_subgenre = str(sub_f.get("accepted_value") or "")
            destination_parent_id = ""
            destination_path = ""
            missing_folder_key = ""
            missing_folder_path = ""
            route_kind = "none"
            is_nested_correct = observed_placement == "vault_correct_nested"
            decision_dig = ""
            plan_ev_digest = ""
            manual_snap_dig = ""
            genre_conf = str(genre_f.get("confidence") or "").upper()
            genre_families = list(genre_f.get("provenance_families") or [])
            genre_ev_kind = _normalize_evidence_lineage(
                str(genre_f.get("genre_evidence_kind") or ""),
                genre_families,
                manual_locked_genre,
            )
            identity_status = str((v or {}).get("identity_status") or "unknown")
            blockers: List[Dict[str, str]] = []
            plan_deferred_flag = False
            in_loaded_plan = False

            if plan_doc is not None and fid in plan_items:
                in_loaded_plan = True
                it = plan_items[fid]
                engine_bucket = "ready"
                name = str(it.get("name") or name)
                route_kind = str(it.get("route_kind") or ROUTE_SOURCE_TO_VAULT)
                content_version = str(it.get("version") or content_version)
                proposed_parent = str(it.get("parent_genre") or proposed_parent)
                sub_val = str(it.get("subgenre") or "")
                if sub_val and sub_val != "needs_review":
                    proposed_subgenre = sub_val
                current_parent_id = str(it.get("source_parent_id") or "")
                destination_parent_id = str(it.get("destination_parent_id") or "")
                dest_name = str(it.get("destination_name") or _vault_parent_folder_key(proposed_parent))
                destination_path = f"Vault/{dest_name}/" if dest_name else ""
                decision_dig = str(it.get("decision_digest") or "")
                plan_ev_digest = str(it.get("evidence_digest") or "")
                manual_snap_dig = str((it.get("manual") or {}).get("snapshot") or "")
                genre_conf = str(it.get("genre_confidence") or genre_conf).upper()
                genre_families = list(it.get("genre_source_families") or genre_families)
                genre_ev_kind = _normalize_evidence_lineage(
                    str(it.get("genre_evidence_kind") or ""),
                    genre_families,
                    manual_locked_genre or bool((it.get("manual") or {}).get("locked_genre")),
                )
                identity_status = str(it.get("identity_verification") or identity_status)
            elif plan_doc is not None and fid in plan_deferred:
                in_loaded_plan = True
                it = plan_deferred[fid]
                engine_bucket = "deferred"
                plan_deferred_flag = True
                name = str(it.get("name") or name)
                route_kind = (
                    ROUTE_SOURCE_TO_VAULT
                    if membership_role == MEMBERSHIP_SOURCE
                    else (ROUTE_VAULT_CORRECTION if membership_role == MEMBERSHIP_VAULT else "none")
                )
                if proposed_parent:
                    destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"
                blockers.append(
                    {
                        "code": str(it.get("reason") or "batch_cap_reached"),
                        "detail": str(it.get("detail") or "Deferred by pilot/custom plan cap; eligible on fresh full/selected plan."),
                    }
                )
            elif plan_doc is not None and fid in plan_missing:
                in_loaded_plan = True
                it = plan_missing[fid]
                engine_bucket = "missing_folder"
                name = str(it.get("name") or name)
                route_kind = str(it.get("route_kind") or ROUTE_SOURCE_TO_VAULT)
                content_version = str(it.get("version") or content_version)
                proposed_parent = str(it.get("parent_genre") or it.get("parent") or proposed_parent)
                sub_val = str(it.get("subgenre") or "")
                if sub_val and sub_val != "needs_review":
                    proposed_subgenre = sub_val
                current_parent_id = str(it.get("source_parent_id") or "")
                missing_folder_key = str(it.get("folder_key") or "")
                missing_folder_path = str(it.get("folder_path") or it.get("parent_folder_key") or "")
                destination_path = (
                    f"Vault/{missing_folder_path}/"
                    if missing_folder_path
                    else (f"Vault/{_vault_parent_folder_key(proposed_parent)}/" if proposed_parent else "")
                )
                decision_dig = str(it.get("decision_digest") or "")
                plan_ev_digest = str(it.get("evidence_digest") or "")
                manual_snap_dig = str(it.get("manual_snapshot") or "")
                genre_conf = str(it.get("genre_confidence") or genre_conf).upper()
                genre_families = list(it.get("genre_source_families") or genre_families)
                genre_ev_kind = _normalize_evidence_lineage(
                    str(it.get("genre_evidence_kind") or ""),
                    genre_families,
                    manual_locked_genre,
                )
                identity_status = str(it.get("identity_verification") or identity_status)
                blockers.append(
                    {
                        "code": "destination_folder_missing_requires_approved_creation",
                        "detail": f"Vault folder {destination_path} does not exist yet; requires separate explicit folder creation approval.",
                    }
                )
                if missing_folder_path:
                    missing_folder_counts[missing_folder_path] += 1
            elif plan_doc is not None and fid in plan_correct:
                in_loaded_plan = True
                it = plan_correct[fid]
                engine_bucket = "already_correct"
                name = str(it.get("name") or name)
                proposed_parent = str(it.get("parent_genre") or proposed_parent)
                destination_parent_id = str(it.get("destination_parent_id") or "")
                current_parent_id = str(it.get("current_parent_id") or "")
                is_nested_correct = str(it.get("placement") or "") == "nested_under_destination" or is_nested_correct
                if proposed_parent:
                    destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"
            elif plan_doc is not None and fid in plan_holds:
                in_loaded_plan = True
                it = plan_holds[fid]
                reason_code = str(it.get("reason") or "held")
                engine_bucket = (
                    "unknown"
                    if reason_code in ("destination_folder_unknown", "inspect_failed", "manual_sheet_unavailable")
                    else "held"
                )
                name = str(it.get("name") or name)
                blockers.append(
                    {
                        "code": reason_code,
                        "detail": str(it.get("detail") or REASON_EXPLANATIONS.get(reason_code, reason_code)),
                    }
                )
                route_kind = (
                    ROUTE_SOURCE_TO_VAULT
                    if membership_role == MEMBERSHIP_SOURCE
                    else (ROUTE_VAULT_CORRECTION if membership_role == MEMBERSHIP_VAULT else "none")
                )
                if proposed_parent:
                    destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"
            else:
                # Offline local DB snapshot classification (no live Drive preflight).
                org_state = str((v or {}).get("organisation_state") or "unknown")
                parent_ready_local = bool((v or {}).get("parent_routing_eligible_local"))
                org_holds = list((v or {}).get("organisation_holds") or [])
                for h in org_holds:
                    code = str(h.get("code") or h.get("reason") or "held")
                    blockers.append(
                        {
                            "code": code,
                            "detail": str(h.get("explanation") or h.get("detail") or REASON_EXPLANATIONS.get(code, code)),
                        }
                    )
                if org_state in ("vault_correct_parent", "vault_correct_nested"):
                    engine_bucket = "already_correct"
                    is_nested_correct = org_state == "vault_correct_nested"
                    if proposed_parent:
                        destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"
                elif org_state in ("membership_conflict", "membership_unknown", "source_path_unknown", "vault_placement_unknown"):
                    engine_bucket = "unknown" if org_state != "membership_conflict" else "held"
                elif membership_role == MEMBERSHIP_SOURCE and parent_ready_local and proposed_parent:
                    engine_bucket = "ready"
                    route_kind = ROUTE_SOURCE_TO_VAULT
                    destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"
                elif org_state == "vault_correction_ready" and parent_ready_local and proposed_parent:
                    engine_bucket = "ready"
                    route_kind = ROUTE_VAULT_CORRECTION
                    destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"
                else:
                    engine_bucket = "held"
                    route_kind = (
                        ROUTE_SOURCE_TO_VAULT
                        if membership_role == MEMBERSHIP_SOURCE
                        else (ROUTE_VAULT_CORRECTION if membership_role == MEMBERSHIP_VAULT else "none")
                    )
                    if proposed_parent:
                        destination_path = f"Vault/{_vault_parent_folder_key(proposed_parent)}/"

            ev_digest = plan_ev_digest or compute_evidence_digest(
                proposed_parent=proposed_parent,
                genre_confidence=genre_conf,
                genre_source_families=genre_families,
                genre_evidence_kind=str(genre_f.get("genre_evidence_kind") or ""),
                identity_status=identity_status,
                candidates=cands,
            )
            prop_digest = compute_proposal_digest(
                file_id=fid,
                proposed_parent=proposed_parent,
                destination_parent_id=destination_parent_id,
                destination_path=destination_path,
                route_kind=route_kind,
                origin_parent_id=current_parent_id,
                content_version=content_version,
                decision_digest=decision_dig,
                evidence_digest=ev_digest,
                manual_snapshot=manual_snap_dig,
            )

            rev_rec = review_records.get(fid)
            rev_match = evaluate_review_match(
                rev_rec,
                proposed_parent=proposed_parent,
                destination_parent_id=destination_parent_id,
                destination_path=destination_path,
                route_kind=route_kind,
                origin_parent_id=current_parent_id,
                content_version=content_version,
                decision_digest=decision_dig,
                evidence_digest=ev_digest,
                manual_snapshot=manual_snap_dig,
                proposal_digest=prop_digest,
            )

            j_rec = journal_by_file.get(fid)
            effective_status = self._resolve_effective_status(
                engine_bucket=engine_bucket,
                rev_match=rev_match,
                journal_rec=j_rec,
                plan_deferred=plan_deferred_flag,
            )

            # Never present held or already_correct or unknown as executable!
            reviewable = (
                engine_bucket in ("ready", "deferred", "missing_folder")
                and bool(proposed_parent)
                and effective_status not in ("executing", "moved", "already_correct", "held", "unknown")
            )
            executable_candidate = (
                engine_bucket == "ready"
                and effective_status == "approved"
                and bool(proposed_parent)
            )

            engine_counts[engine_bucket] += 1
            status_counts[effective_status] += 1
            if route_kind in (ROUTE_SOURCE_TO_VAULT, ROUTE_VAULT_CORRECTION):
                route_scope_counts[route_kind] += 1
            if destination_path:
                dest_counts[destination_path] += 1

            rows.append(
                {
                    "file_id": fid,
                    "name": name,
                    "artist": artist,
                    "title": title,
                    "mix_version": _extract_mix_version(title, name),
                    "content_version": content_version,
                    "membership_role": membership_role,
                    "route_kind": route_kind,
                    "current_path": current_path,
                    "current_folder": actual_folder,
                    "current_subfolder": actual_subfolder,
                    "current_parent_id": current_parent_id,
                    "is_nested_correct": is_nested_correct,
                    "proposed_parent": proposed_parent,
                    "proposed_subgenre": proposed_subgenre,
                    "destination_path": destination_path,
                    "destination_parent_id": destination_parent_id,
                    "missing_folder": engine_bucket == "missing_folder",
                    "missing_folder_key": missing_folder_key,
                    "missing_folder_path": missing_folder_path,
                    "bpm": bpm_f.get("accepted_value") or bpm_f.get("embedded_value") or None,
                    "key": key_f.get("accepted_value") or key_f.get("embedded_value") or None,
                    "genre_confidence": genre_conf,
                    "genre_source_families": genre_families,
                    "genre_evidence_kind": genre_ev_kind,
                    "identity_status": identity_status,
                    "manual": {
                        "locked_genre": manual_lock_value if manual_locked_genre else "",
                        "locked_subgenre": manual_lock_sub_value if manual_locked_sub else "",
                        "manual_locked": manual_locked_genre or manual_locked_sub,
                        "snapshot": manual_snap_dig,
                    },
                    "engine_bucket": engine_bucket,
                    "effective_status": effective_status,
                    "plan_deferred": plan_deferred_flag,
                    "in_loaded_plan": in_loaded_plan,
                    "reviewable": reviewable,
                    "executable_candidate": executable_candidate,
                    "blocked_in_engine": bool(rev_match["is_rejected"]),
                    "blockers": blockers,
                    "proposal_digest": prop_digest,
                    "decision_digest": decision_dig,
                    "evidence_digest": ev_digest,
                    "review": {
                        "stored_status": rev_match["stored_status"],
                        "effective_match": rev_match["effective_status"],
                        "stale": rev_match["stale"],
                        "stale_reasons": rev_match["stale_reasons"],
                        "rejection_category": str((rev_rec or {}).get("rejection_category") or ""),
                        "reason": str((rev_rec or {}).get("reason") or ""),
                        "suggested_correction": (rev_rec or {}).get("suggested_correction"),
                        "corrected_parent": str((rev_rec or {}).get("corrected_parent") or ""),
                        "corrected_subgenre": str((rev_rec or {}).get("corrected_subgenre") or ""),
                        "updated_utc": str((rev_rec or {}).get("updated_utc") or ""),
                        "operator_action": str((rev_rec or {}).get("operator_action") or ""),
                        "history_count": len((rev_rec or {}).get("history") or []),
                        "history": list((rev_rec or {}).get("history") or [])[-10:],
                        "metadata_verified": False,
                    },
                    "execution": j_rec,
                    "drive_url": _safe_drive_url(fid, demo_mode=self.demo_mode),
                    "candidates_summary": [
                        {
                            "provider": str(c.get("provider") or ""),
                            "source_family": str(c.get("source_family") or ""),
                            "verification": str(c.get("verification") or ""),
                            "genres": list(c.get("genres") or []),
                            "bpm": c.get("bpm"),
                            "key": c.get("key"),
                        }
                        for c in cands[:12]
                    ],
                }
            )

        evaluated_total = len(rows)
        reconcile_ok = (
            sum(engine_counts.values()) == evaluated_total
            and sum(status_counts.values()) == evaluated_total
        )
        caps = self.capabilities()
        return {
            "schema": "musicvault.local.move_review_inventory.v1",
            "evaluated_total": evaluated_total,
            "unique_file_ids": evaluated_total,
            "partitions_reconciled": reconcile_ok,
            "source_mode": source_mode,
            "source_label": source_label,
            "is_live": is_live,
            "data_stale": bool(stale),
            "refreshed_utc": refreshed_utc,
            "source_timestamp_utc": snap.source_timestamp_utc,
            "plan_sha256": plan_sha,
            "plan_file": plan_file,
            "plan_scope": plan_scope,
            "live_error": live_err,
            "engine_partition_counts": dict(engine_counts),
            "effective_status_counts": dict(status_counts),
            "route_scope_counts": dict(route_scope_counts),
            "destination_counts": dict(dest_counts.most_common(50)),
            "missing_folder_counts": dict(missing_folder_counts),
            "proposed_folders": list(proposed_folders_by_key.values()),
            "approved_queue_count": status_counts["approved"],
            "rejected_count": status_counts["rejected"],
            "stale_count": status_counts["stale"],
            "capabilities": caps,
            "recent_executions": recent_runs[:10],
            "rows": rows,
        }

    @staticmethod
    def _format_current_path(membership_role: str, actual_folder: str, actual_subfolder: str) -> str:
        prefix = (
            "Source"
            if membership_role == MEMBERSHIP_SOURCE
            else ("Vault" if membership_role == MEMBERSHIP_VAULT else membership_role or "Unknown")
        )
        segs = [prefix]
        if actual_folder:
            segs.append(actual_folder)
        if actual_subfolder:
            segs.append(actual_subfolder)
        return "/".join(segs) + "/"

    @staticmethod
    def _resolve_effective_status(
        *,
        engine_bucket: str,
        rev_match: Mapping[str, Any],
        journal_rec: Optional[Mapping[str, Any]],
        plan_deferred: bool,
    ) -> str:
        # 1. Active/terminal execution state on current move takes precedence when relevant.
        if journal_rec:
            j_state = str(journal_rec.get("state") or "")
            if j_state == "in_progress":
                return "executing"
            if j_state == "moved" and engine_bucket == "already_correct":
                return "moved"
            if j_state in ("unknown_needs_reconcile",):
                return "unknown_outcome"
            if j_state in ("failed", "conflict"):
                return "failed"

        # 2. Already correct / held / unknown engine states are NEVER presented as executable.
        if engine_bucket == "already_correct":
            return "already_correct"
        if engine_bucket == "held":
            if rev_match["is_rejected"]:
                return "rejected"
            if rev_match["is_corrected"]:
                return "corrected"
            return "held"
        if engine_bucket == "unknown":
            return "unknown"

        # 3. Overlay operator review state for reviewable engine buckets (ready / deferred / missing_folder).
        if rev_match["stale"]:
            return "stale"
        if rev_match["is_rejected"]:
            return "rejected"
        if rev_match["is_corrected"]:
            return "corrected"
        if rev_match["is_approved"]:
            return "approved"
        if rev_match["is_deferred"] or plan_deferred:
            return "deferred"
        if engine_bucket == "missing_folder":
            return "missing_folder"
        return "ready"

    # ------------------------------------------------------------------
    # Filtering, Grouping, Sorting & Complete Pagination
    # ------------------------------------------------------------------

    def list_candidates(
        self,
        *,
        q: str = "",
        status: str = "",
        engine_bucket: str = "",
        proposed_genre: str = "",
        current_genre: str = "",
        route_scope: str = "",
        confidence: str = "",
        provider: str = "",
        missing_folder: str = "",
        destination: str = "",
        sort: str = "destination",
        order: str = "asc",
        page: int = 1,
        page_size: int = 25,
        refresh_live: bool = False,
        include_matching_ids: bool = False,
    ) -> Dict[str, Any]:
        inv = self.build_inventory(refresh_live=refresh_live)
        rows = inv["rows"]
        filtered = self._filter_rows(
            rows,
            q=q,
            status=status,
            engine_bucket=engine_bucket,
            proposed_genre=proposed_genre,
            current_genre=current_genre,
            route_scope=route_scope,
            confidence=confidence,
            provider=provider,
            missing_folder=missing_folder,
            destination=destination,
        )
        sorted_rows = self._sort_rows(filtered, sort=sort, order=order)
        p_size = min(max(1, int(page_size)), MAX_REVIEW_PAGE_SIZE)
        p_num = max(1, int(page))
        total = len(sorted_rows)
        total_pages = max(1, (total + p_size - 1) // p_size)
        if p_num > total_pages:
            p_num = total_pages
        start = (p_num - 1) * p_size
        page_items = sorted_rows[start : start + p_size]

        # Build filter facet options from full pool so dropdowns always reflect real data.
        facets = self._build_facets(rows)

        out = {
            "schema": inv["schema"],
            "evaluated_total": inv["evaluated_total"],
            "unique_file_ids": inv["unique_file_ids"],
            "partitions_reconciled": inv["partitions_reconciled"],
            "source_mode": inv["source_mode"],
            "source_label": inv["source_label"],
            "is_live": inv["is_live"],
            "data_stale": inv["data_stale"],
            "refreshed_utc": inv["refreshed_utc"],
            "source_timestamp_utc": inv["source_timestamp_utc"],
            "plan_sha256": inv["plan_sha256"],
            "plan_file": inv["plan_file"],
            "plan_scope": inv["plan_scope"],
            "live_error": inv["live_error"],
            "engine_partition_counts": inv["engine_partition_counts"],
            "effective_status_counts": inv["effective_status_counts"],
            "route_scope_counts": inv["route_scope_counts"],
            "destination_counts": inv["destination_counts"],
            "missing_folder_counts": inv["missing_folder_counts"],
            "proposed_folders": inv["proposed_folders"],
            "approved_queue_count": inv["approved_queue_count"],
            "rejected_count": inv["rejected_count"],
            "stale_count": inv["stale_count"],
            "capabilities": inv["capabilities"],
            "recent_executions": inv["recent_executions"],
            "facets": facets,
            "total": total,
            "page": p_num,
            "page_size": p_size,
            "total_pages": total_pages,
            "items": page_items,
            "page_file_ids": [r["file_id"] for r in page_items],
        }
        if include_matching_ids:
            out["matching_file_ids"] = [r["file_id"] for r in sorted_rows]
            out["matching_reviewable_ids"] = [r["file_id"] for r in sorted_rows if r["reviewable"]]
        return out

    @staticmethod
    def _filter_rows(
        rows: Sequence[Mapping[str, Any]],
        *,
        q: str = "",
        status: str = "",
        engine_bucket: str = "",
        proposed_genre: str = "",
        current_genre: str = "",
        route_scope: str = "",
        confidence: str = "",
        provider: str = "",
        missing_folder: str = "",
        destination: str = "",
    ) -> List[Dict[str, Any]]:
        q_l = str(q or "").strip().lower()
        status_set = {s.strip().lower() for s in str(status or "").split(",") if s.strip()}
        bucket_set = {b.strip().lower() for b in str(engine_bucket or "").split(",") if b.strip()}
        prop_g = str(proposed_genre or "").strip().lower()
        cur_g = str(current_genre or "").strip().lower()
        r_scope = str(route_scope or "").strip().lower()
        conf_u = str(confidence or "").strip().upper()
        prov_l = str(provider or "").strip().lower()
        mf = str(missing_folder or "").strip().lower()
        dest_l = str(destination or "").strip().lower()

        out: List[Dict[str, Any]] = []
        for r in rows:
            if status_set and str(r.get("effective_status") or "").lower() not in status_set:
                continue
            if bucket_set and str(r.get("engine_bucket") or "").lower() not in bucket_set:
                continue
            if prop_g and str(r.get("proposed_parent") or "").lower() != prop_g:
                continue
            if cur_g and str(r.get("current_folder") or "").lower() != cur_g:
                continue
            if r_scope and r_scope != "all":
                if r_scope in (ROUTE_SOURCE_TO_VAULT, ROUTE_VAULT_CORRECTION):
                    if str(r.get("route_kind") or "") != r_scope:
                        continue
                elif r_scope == "source" and str(r.get("membership_role") or "") != MEMBERSHIP_SOURCE:
                    continue
                elif r_scope == "vault" and str(r.get("membership_role") or "") != MEMBERSHIP_VAULT:
                    continue
            if conf_u and str(r.get("genre_confidence") or "").upper() != conf_u:
                continue
            if prov_l:
                fams = [str(f).lower() for f in (r.get("genre_source_families") or [])]
                ev_kind = str(r.get("genre_evidence_kind") or "").lower()
                if prov_l not in fams and prov_l != ev_kind:
                    continue
            if mf == "only" and not r.get("missing_folder"):
                continue
            if mf == "exclude" and r.get("missing_folder"):
                continue
            if dest_l and str(r.get("destination_path") or "").lower() != dest_l:
                continue
            if q_l:
                hay = " ".join(
                    (
                        str(r.get("file_id") or ""),
                        str(r.get("name") or ""),
                        str(r.get("artist") or ""),
                        str(r.get("title") or ""),
                        str(r.get("mix_version") or ""),
                        str(r.get("current_path") or ""),
                        str(r.get("destination_path") or ""),
                        str(r.get("proposed_parent") or ""),
                    )
                ).lower()
                if q_l not in hay:
                    continue
            out.append(dict(r))
        return out

    @staticmethod
    def _sort_rows(rows: Sequence[Dict[str, Any]], *, sort: str = "destination", order: str = "asc") -> List[Dict[str, Any]]:
        key_name = str(sort or "destination").strip().lower()
        rev = str(order or "asc").strip().lower() == "desc"
        conf_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "": 3}
        status_rank = {s: idx for idx, s in enumerate(EFFECTIVE_STATUSES)}

        def _sort_key(r: Mapping[str, Any]) -> Tuple[Any, ...]:
            fid = str(r.get("file_id") or "")
            name = str(r.get("name") or "").lower()
            if key_name == "destination":
                dest = str(r.get("destination_path") or "zzz")
                return (dest.lower(), status_rank.get(str(r.get("effective_status") or ""), 99), name, fid)
            if key_name == "proposed_genre":
                return (str(r.get("proposed_parent") or "zzz").lower(), name, fid)
            if key_name == "artist":
                return (str(r.get("artist") or "zzz").lower(), str(r.get("title") or "").lower(), fid)
            if key_name == "confidence":
                return (conf_rank.get(str(r.get("genre_confidence") or "").upper(), 9), name, fid)
            if key_name == "status":
                return (status_rank.get(str(r.get("effective_status") or ""), 99), name, fid)
            if key_name == "route_kind":
                return (str(r.get("route_kind") or "zzz"), name, fid)
            return (name, fid)

        return sorted(rows, key=_sort_key, reverse=rev)

    @staticmethod
    def _build_facets(rows: Sequence[Mapping[str, Any]]) -> Dict[str, List[str]]:
        proposed = sorted({str(r.get("proposed_parent") or "") for r in rows if r.get("proposed_parent")})
        current = sorted({str(r.get("current_folder") or "") for r in rows if r.get("current_folder")})
        providers = sorted(
            {
                str(f)
                for r in rows
                for f in (r.get("genre_source_families") or [])
                if str(f)
            }
        )
        destinations = sorted({str(r.get("destination_path") or "") for r in rows if r.get("destination_path")})
        return {
            "proposed_genres": proposed,
            "current_folders": current,
            "providers": providers,
            "destinations": destinations,
        }

    # ------------------------------------------------------------------
    # Review Actions (Approve / Reject / Defer / Undo)
    # ------------------------------------------------------------------

    def apply_review_action(
        self,
        *,
        file_ids: Sequence[str],
        action: str,
        rejection_category: str = "",
        reason: str = "",
        suggested_parent: str = "",
        suggested_subgenre: str = "",
    ) -> Dict[str, Any]:
        if not self.allow_review_writes:
            raise PermissionError("MusicVault Local is in read-only mode; restart with --enable-review-writes.")
        requested = list(dict.fromkeys(str(f).strip() for f in (file_ids or []) if str(f).strip()))
        if not requested:
            raise ValueError("Select at least one track by exact file_id.")

        inv = self.build_inventory(refresh_live=False)
        by_id = {r["file_id"]: r for r in inv["rows"]}
        missing = [fid for fid in requested if fid not in by_id]
        if missing:
            raise ValueError(f"Unknown file_id(s) not in current inventory: {missing[:5]}")

        act = str(action or "").strip().lower()
        action_items: List[Dict[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        for fid in requested:
            row = by_id[fid]
            if act == "approve":
                if row["engine_bucket"] in ("held", "already_correct", "unknown"):
                    skipped.append(
                        {
                            "file_id": fid,
                            "reason": f"cannot_approve_{row['engine_bucket']}",
                        }
                    )
                    continue
                if not row["proposed_parent"]:
                    skipped.append({"file_id": fid, "reason": "no_proposed_parent"})
                    continue
            action_items.append(
                {
                    "file_id": fid,
                    "proposed_parent": row["proposed_parent"],
                    "proposed_subgenre": row["proposed_subgenre"],
                    "destination_parent_id": row["destination_parent_id"],
                    "destination_path": row["destination_path"],
                    "route_kind": row["route_kind"],
                    "origin_parent_id": row["current_parent_id"],
                    "content_version": row["content_version"],
                    "proposal_digest": row["proposal_digest"],
                    "decision_digest": row["decision_digest"],
                    "evidence_digest": row["evidence_digest"],
                    "manual_snapshot": (row.get("manual") or {}).get("snapshot") or "",
                    "provenance": {
                        "genre_confidence": row["genre_confidence"],
                        "genre_source_families": row["genre_source_families"],
                        "genre_evidence_kind": row["genre_evidence_kind"],
                        "identity_status": row["identity_status"],
                        "source_mode": inv["source_mode"],
                    },
                }
            )

        if not action_items:
            raise ValueError(
                "No selected tracks were eligible for this review action "
                f"(skipped={len(skipped)})."
            )

        res = record_review_actions(
            self.review_state_path,
            self.library_scope(),
            action_items,
            action=act,
            source="local_app",
            rejection_category=rejection_category,
            reason=reason,
            suggested_parent=suggested_parent,
            suggested_subgenre=suggested_subgenre,
        )
        return {
            "ok": True,
            "action": act,
            "updated_count": res["updated_count"],
            "skipped": skipped,
            "updated_utc": res["updated_utc"],
            "metadata_verified": False,
            "folder_creation_approved": False,
            "sheet_modified": False,
            "drive_modified": False,
        }

    # ------------------------------------------------------------------
    # Manual Correction Preview & Separate Confirmation Apply
    # ------------------------------------------------------------------

    def preview_correction(
        self,
        *,
        file_id: str,
        parent_genre: str,
        subgenre: str = "",
        allow_overwrite_locked: bool = False,
    ) -> Dict[str, Any]:
        if not self.allow_review_writes:
            raise PermissionError("MusicVault Local is in read-only mode; restart with --enable-review-writes.")
        cfg = self._load_config()
        ro_db = Database(self.db_path, initialize=False, read_only=True)
        plan = preview_manual_correction(
            ro_db,
            cfg,
            file_id=file_id,
            parent_genre=parent_genre,
            subgenre=subgenre,
            allow_overwrite_locked=allow_overwrite_locked,
        )
        with self._exec_lock:
            self._pending_corrections[plan["preview_hash"]] = plan
        return plan

    def apply_correction(
        self,
        *,
        preview_hash: str,
        confirm_apply: bool = False,
    ) -> Dict[str, Any]:
        if not self.allow_review_writes:
            raise PermissionError("MusicVault Local is in read-only mode; restart with --enable-review-writes.")
        if not confirm_apply:
            raise ValueError("Explicit confirmation (confirm_apply=true) is required to persist a manual correction.")
        key = str(preview_hash or "").strip()
        with self._exec_lock:
            plan = self._pending_corrections.get(key)
        if not plan:
            raise ValueError("Unknown or expired manual correction preview_hash; generate a fresh preview first.")

        cfg = self._load_config()
        self.export_dir.mkdir(parents=True, exist_ok=True)
        journal_path = self.export_dir / f"mv_manual_correction_{_utc_stamp()}_{key[:10]}.jsonl"

        with database_lock(self.db_path):
            rw_db = Database(self.db_path, initialize=False, read_only=False)
            result = apply_manual_correction(
                rw_db,
                cfg,
                plan,
                approval_hash=key,
                journal_path=journal_path,
                allow_writes=True,
                review_state_path=self.review_state_path,
                library_scope=self.library_scope(),
            )
        if result.get("applied"):
            with self._exec_lock:
                self._pending_corrections.pop(key, None)
            with self._live_lock:
                self._live_plan_cache = None
            self.adapter.invalidate_snapshot()
            # Generate fresh proposal preview for this track (explicitly NOT auto-approved).
            fresh_inv = self.build_inventory(refresh_live=False)
            fresh_row = next((r for r in fresh_inv["rows"] if r["file_id"] == plan["file_id"]), None)
            result["fresh_proposal"] = fresh_row
        return result

    # ------------------------------------------------------------------
    # Guarded Batch Execution: Plan, Execute, Progress, Cancel, Reconcile, Resume, Rollback
    # ------------------------------------------------------------------

    def build_execution_plan(
        self,
        *,
        file_ids: Sequence[str],
        batch_size: int = BATCH_HARD_CAP_ITEMS,
        enforce_licensing: Optional[bool] = None,
        field_level: bool = True,
    ) -> Dict[str, Any]:
        """Generate a fresh canonical master-parent-plan for exact approved IDs and verify against review snapshot."""
        if not self.allow_review_writes:
            raise PermissionError("MusicVault Local is in read-only mode; restart with --enable-review-writes.")
        requested = list(dict.fromkeys(str(f).strip() for f in (file_ids or []) if str(f).strip()))
        if not requested:
            raise ValueError("Select at least one approved track to build an execution manifest.")
        clamped_batch = max(1, min(int(batch_size or BATCH_HARD_CAP_ITEMS), BATCH_HARD_CAP_ITEMS))
        lic = self.enforce_licensing_default if enforce_licensing is None else bool(enforce_licensing)

        cfg = self._load_config()
        lib_scope = self.library_scope()
        ledger = load_review_state(self.review_state_path)
        review_records = list_review_records(ledger, lib_scope)

        # Verify EVERY requested ID is currently approved in the review ledger (no silent expansion!).
        not_approved: List[Dict[str, Any]] = []
        approved_ids: List[str] = []
        for fid in requested:
            rec = review_records.get(fid)
            st = str((rec or {}).get("status") or "")
            if st != REVIEW_STATUS_APPROVED:
                not_approved.append(
                    {
                        "file_id": fid,
                        "status": st or "unreviewed",
                        "reason": "not_in_approved_review_queue",
                    }
                )
            else:
                approved_ids.append(fid)

        if not_approved:
            raise ValueError(
                f"Refused: {len(not_approved)} selected track(s) are not in the approved review queue "
                f"(first={not_approved[0]['file_id']}:{not_approved[0]['status']})."
            )

        drive, sheets, blocker = self._resolve_transports(cfg)
        if drive is None or sheets is None:
            # Explicit preview/export-only mode when live transports cannot safely connect!
            inv = self.build_inventory(refresh_live=False)
            by_id = {r["file_id"]: r for r in inv["rows"]}
            preview_rows = [by_id[fid] for fid in approved_ids if fid in by_id]
            id_flags = " ".join(f"--file-id {fid}" for fid in approved_ids)
            return {
                "mode": "preview_export_only",
                "live_execution_available": False,
                "executable": False,
                "blocker": blocker,
                "requested_count": len(approved_ids),
                "internal_batch_size": clamped_batch,
                "internal_batch_count": (len(approved_ids) + clamped_batch - 1) // clamped_batch,
                "policy": {
                    "enforce_licensing": lic,
                    "field_level_eligibility": bool(field_level),
                    "max_internal_batch_size": BATCH_HARD_CAP_ITEMS,
                },
                "items": [
                    {
                        "file_id": r["file_id"],
                        "name": r["name"],
                        "current_path": r["current_path"],
                        "destination_path": r["destination_path"],
                        "proposed_parent": r["proposed_parent"],
                        "route_kind": r["route_kind"],
                    }
                    for r in preview_rows
                ],
                "proposed_folders": [],
                "invalidated_approvals": [],
                "holds": [
                    {
                        "file_id": "",
                        "reason": "live_transport_unavailable",
                        "detail": blocker,
                    }
                ],
                "cli_handoff": (
                    f"musicvault master-parent-plan --mode custom --limit {len(approved_ids)} "
                    f"{id_flags}"
                ),
            }

        ro_db = Database(self.db_path, initialize=False, read_only=True)
        fresh_manual = build_manual_snapshot(
            ro_db,
            sheets=sheets,
            spreadsheet_id=str(getattr(cfg, "sheet_id", "") or ""),
            file_ids=approved_ids,
        )
        # First pass: generate fresh canonical master plan with REAL review_state so rejections block!
        fresh_plan = build_master_parent_plan(
            cfg,
            ro_db,
            drive,
            mode="custom",
            limit=len(approved_ids),
            scope="all",
            file_ids=approved_ids,
            manual_snapshot=fresh_manual,
            field_level=bool(field_level),
            enforce_licensing=lic,
            review_state=ledger,
        )

        # Cross-check EVERY returned ready item & folder proposal against the review approval snapshot!
        stale_by_id: Dict[str, List[str]] = {}
        valid_ready_ids: List[str] = []
        valid_folder_ids: List[str] = []

        for item in fresh_plan.get("items") or []:
            fid = str(item.get("file_id") or "")
            rec = review_records.get(fid)
            dest_name = str(item.get("destination_name") or _vault_parent_folder_key(str(item.get("parent_genre") or "")))
            dest_path = f"Vault/{dest_name}/" if dest_name else ""
            match = evaluate_review_match(
                rec,
                proposed_parent=str(item.get("parent_genre") or ""),
                destination_parent_id=str(item.get("destination_parent_id") or ""),
                destination_path=dest_path,
                route_kind=str(item.get("route_kind") or ""),
                origin_parent_id=str(item.get("source_parent_id") or ""),
                content_version=str(item.get("version") or ""),
                decision_digest=str(item.get("decision_digest") or ""),
                evidence_digest=str(item.get("evidence_digest") or ""),
                manual_snapshot=str((item.get("manual") or {}).get("snapshot") or ""),
            )
            if not match["is_approved"]:
                stale_by_id[fid] = match["stale_reasons"] or ["approval_snapshot_mismatch"]
            else:
                valid_ready_ids.append(fid)

        for fp in fresh_plan.get("folder_proposals") or []:
            fid = str(fp.get("file_id") or "")
            rec = review_records.get(fid)
            f_path = str(fp.get("folder_path") or fp.get("parent_folder_key") or "")
            dest_path = f"Vault/{f_path}/" if f_path else ""
            match = evaluate_review_match(
                rec,
                proposed_parent=str(fp.get("parent_genre") or fp.get("parent") or ""),
                destination_parent_id="",
                destination_path=dest_path,
                route_kind=str(fp.get("route_kind") or ""),
                origin_parent_id=str(fp.get("source_parent_id") or ""),
                content_version=str(fp.get("version") or ""),
                decision_digest=str(fp.get("decision_digest") or ""),
                evidence_digest=str(fp.get("evidence_digest") or ""),
                manual_snapshot=str(fp.get("manual_snapshot") or ""),
            )
            if not match["is_approved"]:
                stale_by_id[fid] = match["stale_reasons"] or ["approval_snapshot_mismatch"]
            else:
                valid_folder_ids.append(fid)

        # Persist stale invalidations atomically so invalidated approvals return to review!
        if stale_by_id:
            mark_approvals_stale(self.review_state_path, lib_scope, stale_by_id)

        # If any items were invalidated as stale, rebuild the exact plan for ONLY still-valid IDs
        # so the plan digest & items never contain stale/unapproved tracks and never silently substitute!
        valid_ids = [fid for fid in approved_ids if fid not in stale_by_id and (fid in valid_ready_ids or fid in valid_folder_ids)]
        final_plan: Optional[Dict[str, Any]] = None
        if valid_ids:
            if set(valid_ids) == set(approved_ids) and not stale_by_id:
                final_plan = fresh_plan
            else:
                final_plan = build_master_parent_plan(
                    cfg,
                    ro_db,
                    drive,
                    mode="custom",
                    limit=len(valid_ids),
                    scope="all",
                    file_ids=valid_ids,
                    manual_snapshot=fresh_manual,
                    field_level=bool(field_level),
                    enforce_licensing=lic,
                    review_state=load_review_state(self.review_state_path),
                )

        # Enrich manifest rows with exact current_path -> destination_path for human confirmation.
        inv = self.build_inventory(refresh_live=False)
        by_id = {r["file_id"]: r for r in inv["rows"]}
        ready_items = list((final_plan or {}).get("items") or [])
        manifest_rows = []
        for it in ready_items:
            fid = str(it.get("file_id") or "")
            row_info = by_id.get(fid) or {}
            dest_name = str(it.get("destination_name") or _vault_parent_folder_key(str(it.get("parent_genre") or "")))
            manifest_rows.append(
                {
                    "file_id": fid,
                    "name": str(it.get("name") or row_info.get("name") or ""),
                    "artist": str(row_info.get("artist") or ""),
                    "title": str(row_info.get("title") or ""),
                    "route_kind": str(it.get("route_kind") or ""),
                    "current_path": str(row_info.get("current_path") or f"{it.get('origin_root')}/"),
                    "source_parent_id": str(it.get("source_parent_id") or ""),
                    "destination_path": f"Vault/{dest_name}/",
                    "destination_parent_id": str(it.get("destination_parent_id") or ""),
                    "proposed_parent": str(it.get("parent_genre") or ""),
                    "decision_digest": str(it.get("decision_digest") or ""),
                }
            )

        plan_sha = str((final_plan or {}).get("plan_sha256") or "")
        proposed_folders = list((final_plan or {}).get("proposed_folders") or [])
        if final_plan and plan_sha:
            with self._exec_lock:
                self._pending_plans[plan_sha] = {
                    "plan": final_plan,
                    "manual_snapshot": fresh_manual,
                    "batch_size": clamped_batch,
                    "created_utc": _utc_now(),
                    "manifest_rows": manifest_rows,
                }

        all_holds = list(fresh_plan.get("holds") or [])
        invalidated_list = [
            {"file_id": fid, "reasons": reasons} for fid, reasons in sorted(stale_by_id.items())
        ]
        total_exec_items = len(manifest_rows)
        return {
            "mode": "guarded_live_execution" if self.allow_live_moves else "preview_export_only",
            "live_execution_available": bool(self.allow_live_moves),
            "executable": False,  # Preview is NEVER execution authorization!
            "plan_sha256": plan_sha,
            "requested_count": len(approved_ids),
            "ready_count": total_exec_items,
            "invalidated_count": len(invalidated_list),
            "held_count": len(all_holds),
            "already_correct_count": len(fresh_plan.get("already_correct") or []),
            "proposed_folder_count": len(proposed_folders),
            "internal_batch_size": clamped_batch,
            "internal_batch_count": (
                (total_exec_items + clamped_batch - 1) // clamped_batch if total_exec_items else 0
            ),
            "policy": {
                "enforce_licensing": lic,
                "field_level_eligibility": bool(field_level),
                "max_internal_batch_size": BATCH_HARD_CAP_ITEMS,
                "manual_sheet_checked": bool(fresh_manual.get("sheet_checked")),
                "manual_snapshot_digest": str(fresh_manual.get("digest") or ""),
                "folders_require_separate_approval": True,
                "backup_required_before_live_move": True,
                "backup_note": (
                    "SQLite backup is verified before execution. A DB backup does NOT undo Drive moves; "
                    "original parent IDs are recorded in the journal and rollback manifest."
                ),
            },
            "items": manifest_rows,
            "proposed_folders": proposed_folders,
            "folder_proposals": list((final_plan or {}).get("folder_proposals") or []),
            "invalidated_approvals": invalidated_list,
            "holds": all_holds,
            "already_correct": list(fresh_plan.get("already_correct") or []),
        }

    def start_execution(
        self,
        *,
        plan_sha256: str,
        approve_file_ids: Sequence[str],
        approve_folder_keys: Optional[Sequence[str]] = None,
        batch_size: Optional[int] = None,
        confirm_execute: bool = False,
        idempotency_key: str = "",
        run_async: bool = False,
    ) -> Dict[str, Any]:
        """Execute a freshly previewed, explicitly confirmed master parent plan."""
        if not self.allow_live_moves:
            raise PermissionError(
                "Live move execution is disabled. Restart with --enable-live-moves after preview validation."
            )
        if not confirm_execute:
            raise ValueError("Explicit confirmation (confirm_execute=true) is required before execution.")
        sha = str(plan_sha256 or "").strip()
        if not sha:
            raise ValueError("plan_sha256 is required.")

        idem = str(idempotency_key or "").strip()
        with self._exec_lock:
            if idem and idem in self._idempotency_jobs:
                existing_jid = self._idempotency_jobs[idem]
                existing_job = dict(self._jobs.get(existing_jid) or {})
                existing_job["deduplicated"] = True
                return existing_job
            if self._active_job_id is not None:
                active = self._jobs.get(self._active_job_id) or {}
                if active.get("status") == "running":
                    raise RuntimeError(
                        f"Refused concurrent execution: job {self._active_job_id} is currently running."
                    )
            pending = self._pending_plans.get(sha)
            if not pending:
                raise ValueError(
                    "Unknown or expired execution plan_sha256; generate a fresh execution preview first."
                )

            plan = pending["plan"]
            planned_items = list(plan.get("items") or [])
            planned_ids = [str(i.get("file_id") or "") for i in planned_items]
            approved_set = {str(f).strip() for f in (approve_file_ids or []) if str(f).strip()}
            folder_keys = [str(k).strip() for k in (approve_folder_keys or []) if str(k).strip()]
            folder_only_ids = {
                str(p.get("file_id") or "")
                for p in (plan.get("folder_proposals") or [])
                if str(p.get("folder_key") or "") in set(folder_keys)
            }
            if set(planned_ids) - approved_set or (approved_set - set(planned_ids) - folder_only_ids):
                raise ValueError(
                    "Approved file IDs must exactly match the previewed plan items (no silent expansion or omission)."
                )
            if not planned_ids and not folder_keys:
                raise ValueError("Nothing approved to execute (no ready items and no approved folder keys).")

            effective_batch = max(
                1,
                min(int(batch_size or pending.get("batch_size") or BATCH_HARD_CAP_ITEMS), BATCH_HARD_CAP_ITEMS),
            )
            cfg = self._load_config()
            drive, sheets, blocker = self._resolve_transports(cfg)
            if drive is None or sheets is None:
                raise RuntimeError(f"Live execution unavailable: {blocker}")

            # Verify OS database lock is free before accepting the job (guards concurrent CLI!).
            try:
                with database_lock(self.db_path):
                    pass
            except RuntimeError as exc:
                raise RuntimeError(f"Concurrent execution blocked by database lock: {exc}") from exc

            # Create and verify SQLite backup BEFORE any live mutation!
            backup_info = create_verified_sqlite_backup(self.db_path, self.backup_dir)

            job_id = f"exec_{_utc_stamp()}_{uuid.uuid4().hex[:8]}"
            manifest_id = f"{MASTER_PARENT_JOURNAL_KIND}_{sha[:12]}"
            cancel_ev = threading.Event()
            job: Dict[str, Any] = {
                "job_id": job_id,
                "manifest_id": manifest_id,
                "plan_sha256": sha,
                "status": "running",
                "started_utc": _utc_now(),
                "finished_utc": "",
                "file_ids": list(planned_ids),
                "approved_folder_keys": folder_keys,
                "batch_size": effective_batch,
                "backup": backup_info,
                "progress": {
                    "phase": "running",
                    "completed": 0,
                    "total": len(planned_ids),
                    "moved": 0,
                    "held": 0,
                    "failed": 0,
                    "skipped": 0,
                    "elapsed_seconds": 0.0,
                    "throughput_per_minute": None,
                },
                "counts": {},
                "result": None,
                "error": "",
                "exports": {},
                "cancel_requested": False,
            }
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_ev
            self._active_job_id = job_id
            if idem:
                self._idempotency_jobs[idem] = job_id
            # Consume pending plan so double-tap with same plan cannot replay cleanly.
            self._pending_plans.pop(sha, None)

        def _worker() -> None:
            self.export_dir.mkdir(parents=True, exist_ok=True)
            stamp = _utc_stamp()
            plan_export = self.export_dir / f"mv_plan_{stamp}_{sha[:10]}.json"
            journal_export = self.export_dir / f"mv_journal_{stamp}_{sha[:10]}.json"
            report_export = self.export_dir / f"mv_report_{stamp}_{sha[:10]}.json"
            plan_export.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")

            def _on_progress(snap_p: Mapping[str, Any]) -> None:
                with self._exec_lock:
                    self._jobs[job_id]["progress"] = dict(snap_p)

            try:
                rw_db = Database(self.db_path, initialize=False, read_only=False)
                # Fresh Sheet snapshot at execution time.
                exec_ids = sorted(set(planned_ids) | folder_only_ids)
                exec_manual = build_manual_snapshot(
                    rw_db,
                    sheets=sheets,
                    spreadsheet_id=str(getattr(cfg, "sheet_id", "") or ""),
                    file_ids=exec_ids,
                )
                result = execute_master_parent_plan(
                    cfg,
                    rw_db,
                    drive,
                    plan,
                    sha,
                    approve_file_ids=list(approved_set),
                    approve_folder_keys=folder_keys or None,
                    batch_size=effective_batch,
                    journal_path=journal_export,
                    sheets=sheets,
                    manual_snapshot=exec_manual,
                    use_database_lock=True,
                    progress_callback=_on_progress,
                    review_state_path=self.review_state_path,
                    cancel_check=cancel_ev.is_set,
                )
                # Export execution summary report + rollback preview (never overwrites prior versions!).
                rollback_filename = ""
                try:
                    rb_plan = build_master_parent_rollback(rw_db, manifest_id)
                    if rb_plan.get("items"):
                        rb_path = self.export_dir / f"mv_rollback_{stamp}_{sha[:10]}.json"
                        rb_path.write_text(json.dumps(rb_plan, indent=2, ensure_ascii=False), encoding="utf-8")
                        rollback_filename = rb_path.name
                except Exception:
                    rollback_filename = ""

                report_doc = {
                    "schema": "musicvault.local.execution_report.v1",
                    "job_id": job_id,
                    "manifest_id": manifest_id,
                    "plan_sha256": sha,
                    "completed_utc": _utc_now(),
                    "backup": backup_info,
                    "result": result,
                    "exports": {
                        "plan": plan_export.name,
                        "journal": journal_export.name,
                        "rollback": rollback_filename,
                    },
                }
                report_export.write_text(json.dumps(report_doc, indent=2, ensure_ascii=False), encoding="utf-8")

                with self._exec_lock:
                    j = self._jobs[job_id]
                    j["status"] = str(result.get("status") or "completed")
                    j["finished_utc"] = _utc_now()
                    j["counts"] = dict(result.get("counts") or {})
                    j["progress"] = dict(result.get("progress") or j["progress"])
                    j["result"] = result
                    j["exports"] = {
                        "plan": plan_export.name,
                        "journal": journal_export.name,
                        "report": report_export.name,
                        "rollback": rollback_filename,
                    }
                    if self._active_job_id == job_id:
                        self._active_job_id = None
            except Exception as exc:
                with self._exec_lock:
                    j = self._jobs[job_id]
                    j["status"] = "failed"
                    j["finished_utc"] = _utc_now()
                    j["error"] = cfg.redact(exc)
                    if self._active_job_id == job_id:
                        self._active_job_id = None
            finally:
                with self._live_lock:
                    self._live_plan_cache = None
                self.adapter.invalidate_snapshot()

        if run_async:
            t = threading.Thread(target=_worker, name=f"mv-{job_id}", daemon=True)
            t.start()
            with self._exec_lock:
                return dict(self._jobs[job_id])
        _worker()
        with self._exec_lock:
            return dict(self._jobs[job_id])

    def get_execution_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._exec_lock:
            job = self._jobs.get(str(job_id))
            return dict(job) if job else None

    def cancel_execution(self, job_id: str) -> Dict[str, Any]:
        if not self.allow_live_moves:
            raise PermissionError("Live move execution is disabled.")
        with self._exec_lock:
            ev = self._cancel_events.get(str(job_id))
            job = self._jobs.get(str(job_id))
            if not ev or not job:
                raise KeyError(f"Execution job not found: {job_id}")
            ev.set()
            job["cancel_requested"] = True
            return {
                "job_id": job_id,
                "cancel_requested": True,
                "note": "Stop requested; execution halts cleanly at the next safe batch boundary.",
            }

    def reconcile_execution(self, manifest_id: str) -> Dict[str, Any]:
        if not self.allow_live_moves:
            raise PermissionError("Live move reconciliation requires --enable-live-moves.")
        cfg = self._load_config()
        drive, _sheets, blocker = self._resolve_transports(cfg)
        if drive is None:
            raise RuntimeError(f"Live Drive transport unavailable: {blocker}")
        self.export_dir.mkdir(parents=True, exist_ok=True)
        j_path = self.export_dir / f"mv_reconcile_{_utc_stamp()}_{manifest_id[-12:]}.json"
        with database_lock(self.db_path):
            rw_db = Database(self.db_path, initialize=False, read_only=False)
            res = reconcile_master_parent_journal(
                cfg, rw_db, drive, str(manifest_id), journal_path=j_path
            )
        self.adapter.invalidate_snapshot()
        res["export_filename"] = j_path.name
        return res

    def resume_execution(
        self,
        manifest_id: str,
        *,
        plan: Dict[str, Any],
        confirm_sha256: str,
        approve_file_ids: Sequence[str],
        batch_size: int = BATCH_HARD_CAP_ITEMS,
    ) -> Dict[str, Any]:
        """Resume an interrupted/partial master journal without retrying unknown outcomes."""
        if not self.allow_live_moves:
            raise PermissionError("Live move execution is disabled.")
        cfg = self._load_config()
        drive, sheets, blocker = self._resolve_transports(cfg)
        if drive is None or sheets is None:
            raise RuntimeError(f"Live execution unavailable: {blocker}")
        self.export_dir.mkdir(parents=True, exist_ok=True)
        j_path = self.export_dir / f"mv_resume_{_utc_stamp()}_{confirm_sha256[:10]}.json"
        rw_db = Database(self.db_path, initialize=False, read_only=False)
        snap = build_manual_snapshot(
            rw_db,
            sheets=sheets,
            spreadsheet_id=str(getattr(cfg, "sheet_id", "") or ""),
            file_ids=list(approve_file_ids),
        )
        res = execute_master_parent_plan(
            cfg,
            rw_db,
            drive,
            plan,
            str(confirm_sha256),
            approve_file_ids=list(approve_file_ids),
            batch_size=max(1, min(int(batch_size), BATCH_HARD_CAP_ITEMS)),
            journal_path=j_path,
            sheets=sheets,
            manual_snapshot=snap,
            use_database_lock=True,
            review_state_path=self.review_state_path,
        )
        with self._live_lock:
            self._live_plan_cache = None
        self.adapter.invalidate_snapshot()
        res["export_filename"] = j_path.name
        return res

    def get_rollback_preview(self, manifest_id: str) -> Dict[str, Any]:
        ro_db = Database(self.db_path, initialize=False, read_only=True)
        return build_master_parent_rollback(ro_db, str(manifest_id))

    def list_execution_history(self) -> Dict[str, Any]:
        _, runs = self._latest_journal_states()
        with self._exec_lock:
            jobs = [dict(j) for j in self._jobs.values()]
        jobs.sort(key=lambda x: str(x.get("started_utc") or ""), reverse=True)
        return {
            "active_job_id": self._active_job_id,
            "session_jobs": jobs[:20],
            "persisted_journals": runs[:30],
        }

    # ------------------------------------------------------------------
    # Versioned Artifact Exports & Safe Allowlisted Downloads
    # ------------------------------------------------------------------

    def owner_reconciliation_preview(self, *, file_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Read-only Local parity preview using the one canonical owner reconciliation engine.

        Uses the engine DB in read-only mode; no Sheet/Drive/DB writes, no network calls.
        """
        from ..core.owner_reconcile import run_owner_reconcile

        cfg = self._load_config()
        ro_db = Database(self.db_path, initialize=False, read_only=True)
        return run_owner_reconcile(
            cfg,
            ro_db,
            export_dir=self.owner_export_dir,
            file_ids=file_ids,
            write_exports=False,
        )

    def create_owner_reconciliation_export(self, *, file_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Explicitly approved automatic export via the central owner Download utility."""
        if not self.allow_review_writes:
            raise PermissionError("Owner reconciliation export writing requires --enable-review-writes.")
        from ..core.owner_reconcile import run_owner_reconcile

        cfg = self._load_config()
        ro_db = Database(self.db_path, initialize=False, read_only=True)
        return run_owner_reconcile(
            cfg,
            ro_db,
            export_dir=self.owner_export_dir,
            file_ids=file_ids,
            write_exports=True,
        )

    def create_export(self, *, kind: str = "review_report", fmt: str = "json") -> Dict[str, Any]:
        if not self.allow_review_writes:
            raise PermissionError("Export writing requires --enable-review-writes.")
        k = str(kind or "review_report").strip().lower()
        f = str(fmt or "json").strip().lower()
        if k not in ("review_report", "review_labels", "approved_queue", "rejected_list"):
            raise ValueError(f"Unsupported export kind: {k!r}")
        if f not in ("json", "csv"):
            raise ValueError(f"Unsupported export format: {f!r}")

        self.export_dir.mkdir(parents=True, exist_ok=True)
        stamp = _utc_stamp()
        nonce = uuid.uuid4().hex[:6]
        filename = f"mv_move_review_{k}_{stamp}_{nonce}.{f}"
        target = self.export_dir / filename

        if k == "review_labels":
            ledger = load_review_state(self.review_state_path)
            payload = export_review_labels(ledger, self.library_scope())
            rows_for_csv = payload["labels"]
        else:
            inv = self.build_inventory(refresh_live=False)
            rows = inv["rows"]
            if k == "approved_queue":
                rows = [r for r in rows if r["effective_status"] == "approved"]
            elif k == "rejected_list":
                rows = [r for r in rows if r["effective_status"] == "rejected"]
            payload = {
                "schema": f"musicvault.local.export.{k}.v1",
                "exported_utc": _utc_now(),
                "source_mode": inv["source_mode"],
                "evaluated_total": inv["evaluated_total"],
                "engine_partition_counts": inv["engine_partition_counts"],
                "effective_status_counts": inv["effective_status_counts"],
                "count": len(rows),
                "items": rows,
            }
            rows_for_csv = [
                {
                    "file_id": r["file_id"],
                    "name": r["name"],
                    "artist": r["artist"],
                    "title": r["title"],
                    "route_kind": r["route_kind"],
                    "current_path": r["current_path"],
                    "proposed_parent": r["proposed_parent"],
                    "proposed_subgenre": r["proposed_subgenre"],
                    "destination_path": r["destination_path"],
                    "genre_confidence": r["genre_confidence"],
                    "genre_evidence_kind": r["genre_evidence_kind"],
                    "engine_bucket": r["engine_bucket"],
                    "effective_status": r["effective_status"],
                    "rejection_category": (r.get("review") or {}).get("rejection_category") or "",
                    "reason": (r.get("review") or {}).get("reason") or "",
                }
                for r in rows
            ]

        if f == "json":
            target.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        else:
            buf = io.StringIO()
            fieldnames = list(rows_for_csv[0].keys()) if rows_for_csv else ["file_id", "effective_status"]
            writer = csv.DictWriter(buf, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows_for_csv:
                writer.writerow({col: row.get(col, "") for col in fieldnames})
            target.write_text(buf.getvalue(), encoding="utf-8")

        return {
            "filename": filename,
            "kind": k,
            "format": f,
            "size_bytes": target.stat().st_size,
            "sha256": _file_sha256(target),
            "created_utc": _utc_now(),
            "download_url": f"/api/v1/move-review/exports/{filename}",
        }

    def list_exports(self) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        if self.export_dir.is_dir():
            for entry in sorted(self.export_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if not entry.is_file() or not SAFE_EXPORT_FILENAME_RE.match(entry.name):
                    continue
                st = entry.stat()
                items.append(
                    {
                        "filename": entry.name,
                        "size_bytes": st.st_size,
                        "modified_utc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                        "download_url": f"/api/v1/move-review/exports/{entry.name}",
                    }
                )
        return {"exports": items[:50]}

    def resolve_export_file(self, filename: str) -> pathlib.Path:
        clean = str(filename or "").strip()
        if not SAFE_EXPORT_FILENAME_RE.match(clean) or "/" in clean or "\\" in clean or ".." in clean:
            raise ValueError("Invalid export filename")
        root = self.export_dir.resolve()
        target = (root / clean).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise FileNotFoundError(f"Export not found: {clean}")
        return target
