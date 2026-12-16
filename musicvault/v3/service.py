"""Shared guarded V3 engine service used by the CLI, menu and Local app."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import V3_PACKAGE_VERSION, V3_SHEET_TITLE
from .config import V3Config, V3ConfigError
from .metrics import dashboard_metrics, export_reports, field_coverage, reference_benchmarks, taxonomy_report
from .migrate import cutover_preflight, execute_cutover, rollback_v3_config, validate_migration
from .organise import OrganisationError, OrganisationHold, execute_organisation, plan_organisation, persist_plan, rollback_organisation
from .resolver import SourcePermissions, direct_search_research, resolve_file, resolve_library
from .schema import V3Database, V3DatabaseError, clear_manual_lock, set_manual_lock
from .sheet_v2 import (
    FakeSheetTransport,
    SheetV2Error,
    SheetV2Hold,
    build_staging_workbook,
    ensure_sheet_v2,
    flush_outbox,
    sync_sheet_v2,
    validate_staging_workbook,
)
from .taxonomy import OWNER_TAXONOMY, all_parent_genres, classify, resolve_parent, resolve_subgenre
from .util import canonical_bpm_int, canonical_camelot, canonical_json, stable_fingerprint, utc_iso


class V3ServiceError(RuntimeError):
    pass


class V3ServiceHold(V3ServiceError):
    """Safety gate or precondition hold."""


class V3Service:
    def __init__(self, config: Optional[V3Config] = None, *, db_path: Optional[Path | str] = None):
        self.config = config or V3Config()
        self.db_path = Path(db_path).expanduser() if db_path else self.config.db_path
        self.db_path = self.db_path.expanduser()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._threads: Dict[str, threading.Thread] = {}

    # -- database ---------------------------------------------------------
    @property
    def db_available(self) -> bool:
        return self.db_path.exists() and self.db_path.stat().st_size > 0

    def db(self, *, read_only: bool = True) -> V3Database:
        if not self.db_available:
            raise V3ServiceHold(f"V3 database not initialized at {self.db_path}. Run migrate first.")
        try:
            return V3Database(self.db_path, initialize=not read_only, read_only=read_only)
        except Exception as exc:
            raise V3ServiceError(str(exc)) from exc

    def identity(self) -> Dict[str, Any]:
        if not self.db_available:
            return {"db_path": str(self.db_path), "available": False, "schema_version": None, "schema_id": ""}
        with self.db(read_only=True) as db:
            integ = db.integrity_report()
        return {
            "db_path": str(self.db_path), "available": True,
            "schema_version": integ.get("user_version"), "schema_id": integ["identity"].get("schema_id"),
            "integrity_ok": integ.get("integrity_check") == ["ok"], "foreign_key_issues": len(integ.get("foreign_key_check") or []),
            "counts": integ.get("counts") or {},
        }

    def _permissions(self) -> SourcePermissions:
        return SourcePermissions.from_config(self.config)

    # -- read APIs --------------------------------------------------------
    def health(self) -> Dict[str, Any]:
        identity = self.identity()
        return {
            "app": "MusicVault V3",
            "version": V3_PACKAGE_VERSION,
            "refuses_acoustic": True,
            "db": identity,
            "config_dir": str(self.config.config_dir),
            "export_root": str(self.config.resolve_export_dir()),
            "mutations_enabled": self.config.mutations_enabled,
            "live_drive_authorised": self.config.live_drive_authorised,
            "dry_run": self.config.dry_run,
            "secrets": self.config.secret_status(),
            "sheet": {
                "title": V3_SHEET_TITLE,
                "v3_sheet_id": self.config.get("V3_SHEET_ID", "") or "",
                "legacy_sheet_id_forbidden": True,
            },
            "timestamp_utc": utc_iso(),
        }

    def dashboard(self) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            dash = dashboard_metrics(db)
            dash["coverage"] = field_coverage(db)
            dash["organisation_plan_preview"] = {
                "note": "Call /api/v3/organisation/plan or CLI v3-plan-organisation for exact plan counts.",
            }
        dash["identity"] = self.identity()
        return dash

    def coverage(self) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            return field_coverage(db)

    def benchmarks(self) -> List[Dict[str, Any]]:
        with self.db(read_only=True) as db:
            return reference_benchmarks(db)

    def taxonomy(self) -> Dict[str, Any]:
        return taxonomy_report()

    def list_tracks(
        self,
        *,
        query: str = "",
        status: str = "",
        field: str = "",
        state: str = "",
        page: int = 1,
        page_size: int = 50,
        sort: str = "file_id",
        order: str = "asc",
    ) -> Dict[str, Any]:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 50), 500))
        sort_map = {
            "file_id": "file_id", "artist": "embedded_artist", "title": "embedded_title",
            "bpm": "bpm", "key": "key", "genre": "genre", "subgenre": "subgenre",
            "status": "file_id", "updated": "file_id",
        }
        sort_col = sort_map.get(sort, "file_id")
        direction = "DESC" if str(order).lower() == "desc" else "ASC"
        where = ["1=1"]
        params: List[Any] = []
        q = str(query or "").strip()
        if q:
            where.append("(f.file_id LIKE ? OR f.embedded_artist LIKE ? OR f.embedded_title LIKE ? OR f.file_name LIKE ? OR f.embedded_isrc LIKE ?)")
            like = f"%{q}%"
            params += [like, like, like, like, like]
        if status:
            where.append("COALESCE(oj.status,'missing') = ?")
            params.append(status)
        if field in ("genre", "subgenre", "bpm", "key") and state:
            where.append(f"COALESCE(COALESCE({field[0]}d.state,'missing')) = ?")
            params.append(state)
        base = """
            SELECT f.file_id, f.file_name, f.embedded_artist, f.embedded_title, f.embedded_version,
                   f.embedded_isrc, f.embedded_bpm_raw, f.embedded_key_raw, f.embedded_genre,
                   f.membership_status, f.observed_root_role, f.observed_path, f.quarantined,
                   g.value AS genre, g.state AS genre_state, g.reason AS genre_reason,
                   s.value AS subgenre, s.state AS subgenre_state, s.reason AS subgenre_reason,
                   b.value AS bpm, b.state AS bpm_state, b.reason AS bpm_reason,
                   k.value AS key, k.state AS key_state, k.reason AS key_reason,
                   o.desired_parent, o.desired_subgenre, o.desired_path, o.physical_status,
                   o.observed_path AS org_observed_path
            FROM files f
            LEFT JOIN field_decisions g ON g.file_id=f.file_id AND g.field_name='genre'
            LEFT JOIN field_decisions s ON s.file_id=f.file_id AND s.field_name='subgenre'
            LEFT JOIN field_decisions b ON b.file_id=f.file_id AND b.field_name='bpm'
            LEFT JOIN field_decisions k ON k.file_id=f.file_id AND k.field_name='key'
            LEFT JOIN organisation_state o ON o.file_id=f.file_id
            LEFT JOIN (SELECT file_id, MAX(CASE WHEN state IN ('conflict') THEN 'conflict' WHEN state='held' THEN 'held' WHEN state='candidate' THEN 'candidate' WHEN state IN ('accepted','verified','manual') THEN 'accepted' ELSE 'missing' END) AS status FROM field_decisions GROUP BY file_id) oj ON oj.file_id=f.file_id
        """
        where_sql = " WHERE " + " AND ".join(where)
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                total = int(conn.execute(f"SELECT COUNT(*) FROM ({base}{where_sql})", params).fetchone()[0])
                rows = [dict(r) for r in conn.execute(
                    f"SELECT * FROM ({base}{where_sql}) ORDER BY {sort_col} {direction}, file_id ASC LIMIT ? OFFSET ?",
                    params + [page_size, (page - 1) * page_size],
                ).fetchall()]
        # Compute compact derived state per row.
        for r in rows:
            states = [str(r.get(f"{f}_state") or "missing") for f in ("genre", "subgenre", "bpm", "key")]
            if any(s == "conflict" for s in states):
                overall = "conflict"
            elif any(s == "held" for s in states):
                overall = "held"
            elif any(s == "candidate" for s in states):
                overall = "candidate"
            elif any(s in ("accepted", "verified", "manual") for s in states):
                overall = "manual" if "manual" in states else ("verified" if "verified" in states else "accepted")
            else:
                overall = "missing"
            r["overall_status"] = overall
            r["drive_link"] = f"https://drive.google.com/file/d/{r['file_id']}/view"
        return {"total": total, "page": page, "page_size": page_size, "items": rows, "sort": sort, "order": order}

    def track_detail(self, file_id: str) -> Dict[str, Any]:
        fid = str(file_id or "").strip()
        if not fid:
            raise V3ServiceError("Missing file_id")
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                fr = conn.execute("SELECT * FROM files WHERE file_id=?", (fid,)).fetchone()
                if not fr:
                    raise KeyError(f"Unknown file_id: {fid}")
                data: Dict[str, Any] = {"file": dict(fr)}
                data["locations"] = [dict(r) for r in conn.execute("SELECT * FROM file_locations WHERE file_id=?", (fid,)).fetchall()]
                data["recordings"] = [dict(r) for r in conn.execute("SELECT r.*, fr.relationship, fr.evidence AS link_evidence FROM file_recordings fr JOIN recordings r ON r.recording_id=fr.recording_id WHERE fr.file_id=?", (fid,)).fetchall()]
                data["evidence"] = [dict(r) for r in conn.execute("SELECT * FROM evidence WHERE file_id=? ORDER BY field_name, source_family, evidence_id", (fid,)).fetchall()]
                data["decisions"] = {str(r["field_name"]): dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id=?", (fid,)).fetchall()}
                data["locks"] = {str(r["field_name"]): dict(r) for r in conn.execute("SELECT * FROM manual_locks WHERE file_id=?", (fid,)).fetchall()}
                data["conflicts"] = [dict(r) for r in conn.execute("SELECT * FROM metadata_conflicts WHERE file_id=? ORDER BY created_utc", (fid,)).fetchall()]
                data["history"] = [dict(r) for r in conn.execute("SELECT * FROM decision_history WHERE file_id=? ORDER BY history_id DESC LIMIT 100", (fid,)).fetchall()]
                org = conn.execute("SELECT * FROM organisation_state WHERE file_id=?", (fid,)).fetchone()
                data["organisation"] = dict(org) if org else None
                user = conn.execute("SELECT * FROM user_track_fields WHERE file_id=?", (fid,)).fetchone()
                data["user_fields"] = dict(user) if user else None
                data["ledger"] = [dict(r) for r in conn.execute("SELECT * FROM migration_ledger WHERE file_id=? ORDER BY ledger_id LIMIT 200", (fid,)).fetchall()]
                data["drive_link"] = f"https://drive.google.com/file/d/{fid}/view"
        return data

    def review_queue(self, *, limit: int = 200) -> Dict[str, Any]:
        limit = max(1, min(int(limit or 200), 2000))
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                decisions = [dict(r) for r in conn.execute(
                    """SELECT d.*, f.embedded_artist, f.embedded_title, f.file_name
                       FROM field_decisions d JOIN files f ON f.file_id=d.file_id
                       WHERE d.state IN ('candidate','conflict','held')
                       ORDER BY CASE d.state WHEN 'conflict' THEN 0 WHEN 'held' THEN 1 ELSE 2 END, d.file_id, d.field_name
                       LIMIT ?""", (limit,)
                ).fetchall()]
                counts = {str(r["state"]): int(r["n"]) for r in conn.execute("SELECT state, COUNT(*) n FROM field_decisions WHERE state IN ('candidate','conflict','held','missing') GROUP BY state").fetchall()}
                conflicts = [dict(r) for r in conn.execute(
                    """SELECT c.*, f.embedded_artist, f.embedded_title FROM metadata_conflicts c
                       LEFT JOIN files f ON f.file_id=c.file_id WHERE c.resolved=0 ORDER BY c.created_utc DESC LIMIT ?""", (limit,)
                ).fetchall()]
        return {"counts": counts, "items": decisions, "conflicts": conflicts, "limit": limit}

    def duplicates(self) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                links = [dict(r) for r in conn.execute(
                    """SELECT d.file_id, d.duplicate_file_id, d.kind, f.embedded_artist, f.embedded_title,
                              f.md5, f.size, f.observed_path
                       FROM legacy_duplicate_links d LEFT JOIN files f ON f.file_id=d.file_id
                       ORDER BY d.kind, d.file_id, d.duplicate_file_id"""
                ).fetchall()]
                md5_groups = [dict(r) for r in conn.execute(
                    """SELECT md5, COUNT(*) n, GROUP_CONCAT(file_id) file_ids FROM files
                       WHERE md5 <> '' GROUP BY md5 HAVING COUNT(*) > 1 ORDER BY n DESC"""
                ).fetchall()]
                recordings = [dict(r) for r in conn.execute(
                    """SELECT recording_id, identity_key, artist, title, COUNT(*) AS file_count
                       FROM file_recordings JOIN recordings USING(recording_id)
                       GROUP BY recording_id HAVING COUNT(*) > 1"""
                ).fetchall()]
        return {"links": links, "exact_md5_groups": md5_groups, "recordings_with_multiple_versions": recordings, "note": "Exact IDs and hashes only; no filename/duration-only identity merging."}

    def organisation_plan(self, *, vault_root_id: str = "", source_root_id: str = "", persist: bool = False) -> Dict[str, Any]:
        vault_root_id = vault_root_id or self.config.vault_folder_id
        source_root_id = source_root_id or self.config.source_folder_id
        with self.db(read_only=not persist) as db:
            plan = plan_organisation(db, vault_root_id=vault_root_id, source_root_id=source_root_id)
            if persist:
                persist_plan(db, plan)
        return plan

    def organisation_jobs(self) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                jobs = [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE job_type LIKE 'organisation%' ORDER BY created_utc DESC LIMIT 100").fetchall()]
                manifests = [dict(r) for r in conn.execute("SELECT manifest_id, job_id, status, created_utc FROM rollback_manifests ORDER BY created_utc DESC LIMIT 100").fetchall()]
                journal = [dict(r) for r in conn.execute("SELECT * FROM operation_journal ORDER BY journal_id DESC LIMIT 100").fetchall()]
        return {"jobs": jobs, "manifests": manifests, "journal": journal}

    def jobs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                return [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY created_utc DESC LIMIT ?", (int(limit),)).fetchall()]

    def job_detail(self, job_id: str) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                if not row:
                    raise KeyError(f"Unknown job: {job_id}")
                items = [dict(r) for r in conn.execute("SELECT * FROM job_items WHERE job_id=? ORDER BY item_index LIMIT 500", (job_id,)).fetchall()]
                checkpoints = [dict(r) for r in conn.execute("SELECT * FROM job_checkpoints WHERE job_id=? ORDER BY updated_utc DESC", (job_id,)).fetchall()]
        return {"job": dict(row), "items": items, "checkpoints": checkpoints}

    def backups(self) -> List[Dict[str, Any]]:
        bdir = self.db_path.parent / "backups"
        out: List[Dict[str, Any]] = []
        if bdir.exists():
            for manifest in sorted(bdir.glob("*.manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    out.append(json.loads(manifest.read_text(encoding="utf-8")))
                except Exception:
                    continue
        return out

    # -- mutations (guarded) ---------------------------------------------
    def _validate_lock_value(self, field_name: str, value: Any) -> str:
        f = str(field_name or "").strip().lower()
        if f not in ("genre", "subgenre", "bpm", "key"):
            raise V3ServiceError(f"Unsupported field: {field_name}")
        raw = str(value if value is not None else "").strip()
        if not raw:
            raise V3ServiceError("Manual lock requires a non-empty value")
        if f == "bpm":
            iv = canonical_bpm_int(raw)
            if iv is None or not (1 <= iv <= 400):
                raise V3ServiceError("BPM lock must be a whole integer from 1 to 400")
            return str(iv)
        if f == "key":
            cam = canonical_camelot(raw)
            if not cam:
                raise V3ServiceError("Key lock must be Camelot 1A-12A or 1B-12B")
            return cam
        if f == "genre":
            res = resolve_parent(raw)
            if not res.get("canonical"):
                raise V3ServiceError(f"Unsupported/ambiguous parent genre: {raw}")
            if res.get("status") == "review":
                raise V3ServiceError(f"Ambiguous genre requires explicit policy: {res.get('reason')}")
            return str(res["canonical"])
        res = resolve_subgenre(raw)
        if not res.get("canonical"):
            raise V3ServiceError(f"Unsupported/ambiguous subgenre: {raw}")
        if res.get("status") == "review":
            raise V3ServiceError(f"Ambiguous subgenre requires explicit policy: {res.get('reason')}")
        return str(res["canonical"])

    def set_lock(self, file_id: str, field_name: str, value: str, *, actor: str = "owner", note: str = "") -> Dict[str, Any]:
        fid = str(file_id or "").strip()
        field_name = str(field_name or "").strip().lower()
        canonical = self._validate_lock_value(field_name, value)
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                fr = conn.execute("SELECT file_id FROM files WHERE file_id=?", (fid,)).fetchone()
                if not fr:
                    raise KeyError(f"Unknown file_id: {fid}")
                # For subgenre lock, validate pair with current effective parent.
                if field_name == "subgenre":
                    p_row = conn.execute("SELECT value FROM manual_locks WHERE file_id=? AND field_name='genre'", (fid,)).fetchone()
                    if not p_row:
                        p_row = conn.execute("SELECT value FROM field_decisions WHERE file_id=? AND field_name='genre'", (fid,)).fetchone()
                    pcan = resolve_parent(p_row["value"] if p_row else "").get("canonical") or ""
                    sub_parent = resolve_subgenre(canonical).get("parent") or ""
                    if pcan and sub_parent and sub_parent != pcan:
                        raise V3ServiceError(f"Subgenre {canonical} belongs to {sub_parent}, not current parent {pcan}")
                set_manual_lock(conn, fid, field_name, canonical, source="manual", note=note, actor=actor)
                conn.execute("DELETE FROM manual_rejections WHERE file_id=? AND field_name=?", (fid, field_name))
                res = resolve_file(conn, fid, permissions=self._permissions(), persist=True, actor=actor)
        return {"ok": True, "file_id": fid, "field": field_name, "value": canonical, "state": "manual", "resolver": res}

    def clear_lock(self, file_id: str, field_name: str, *, actor: str = "owner") -> Dict[str, Any]:
        fid = str(file_id or "").strip()
        field_name = str(field_name or "").strip().lower()
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                fr = conn.execute("SELECT file_id FROM files WHERE file_id=?", (fid,)).fetchone()
                if not fr:
                    raise KeyError(f"Unknown file_id: {fid}")
                cleared = clear_manual_lock(conn, fid, field_name)
                conn.execute("DELETE FROM manual_rejections WHERE file_id=? AND field_name=?", (fid, field_name))
                res = resolve_file(conn, fid, permissions=self._permissions(), persist=True, actor=actor)
        return {"ok": True, "file_id": fid, "field": field_name, "cleared": cleared, "resolver": res}

    def update_user_fields(self, file_id: str, fields: Mapping[str, Any], *, note: str = "") -> Dict[str, Any]:
        """Update owner-managed optional fields (notes, energy, filth) only; no evidence writes."""
        fid = str(file_id or "").strip()
        allowed = {"notes", "energy", "filth"}
        clean: Dict[str, str] = {}
        for key, raw in dict(fields or {}).items():
            if key not in allowed:
                raise V3ServiceError(f"Unsupported user field: {key}")
            val = str(raw or "").strip()
            if key == "notes" and len(val) > 5000:
                raise V3ServiceError("notes exceeds 5000 characters")
            if key in {"energy", "filth"} and val not in {"", "1", "2", "3", "4", "5", "LOW", "MEDIUM", "HIGH"}:
                raise V3ServiceError(f"{key} must be '', 1-5, LOW, MEDIUM or HIGH")
            clean[key] = val
        if not clean:
            raise V3ServiceError("No user fields supplied")
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                if not conn.execute("SELECT 1 FROM files WHERE file_id=?", (fid,)).fetchone():
                    raise KeyError(f"Unknown file_id: {fid}")
                now = utc_iso()
                row = conn.execute("SELECT notes, energy, filth FROM user_track_fields WHERE file_id=?", (fid,)).fetchone()
                old = dict(row) if row else {"notes": "", "energy": "", "filth": ""}
                new = {**old, **clean}
                conn.execute(
                    """INSERT INTO user_track_fields(file_id, notes, energy, filth, updated_utc)
                       VALUES (?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET
                       notes=excluded.notes, energy=excluded.energy, filth=excluded.filth, updated_utc=excluded.updated_utc""",
                    (fid, new["notes"], new["energy"], new["filth"], now),
                )
        return {"ok": True, "file_id": fid, "user_fields": {**new, "updated_utc": now}, "previous": old, "note": str(note or "")}

    def review_action(self, file_id: str, field_name: str, action: str, *, value: str = "", note: str = "", actor: str = "owner") -> Dict[str, Any]:
        """Accept a candidate as an explicit manual lock, or reject/hold it durably."""
        fid = str(file_id or "").strip()
        field_name = str(field_name or "").strip().lower()
        action = str(action or "").strip().lower()
        if field_name not in ("genre", "subgenre", "bpm", "key"):
            raise V3ServiceError(f"Unsupported field: {field_name}")
        if action not in ("accept", "reject", "hold"):
            raise V3ServiceError(f"Unsupported review action: {action}")
        if action == "accept":
            chosen = str(value or "").strip()
            if not chosen:
                with self.db(read_only=True) as db:
                    with db.reader() as conn:
                        r = conn.execute("SELECT value FROM field_decisions WHERE file_id=? AND field_name=?", (fid, field_name)).fetchone()
                        chosen = str(r["value"] or "") if r else ""
            if not chosen:
                raise V3ServiceHold(f"No candidate value to accept for {field_name}")
            return self.set_lock(fid, field_name, chosen, actor=actor, note=note or "review_accept")
        reason = "manual_rejected" if action == "reject" else "manual_hold"
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                if not conn.execute("SELECT 1 FROM files WHERE file_id=?", (fid,)).fetchone():
                    raise KeyError(f"Unknown file_id: {fid}")
                clear_manual_lock(conn, fid, field_name)
                conn.execute(
                    """INSERT INTO manual_rejections(file_id, field_name, reason, note, actor, created_utc)
                       VALUES (?,?,?,?,?,?) ON CONFLICT(file_id, field_name) DO UPDATE SET
                       reason=excluded.reason, note=excluded.note, actor=excluded.actor, created_utc=excluded.created_utc""",
                    (fid, field_name, reason, str(note or ""), actor, utc_iso()),
                )
                res = resolve_file(conn, fid, permissions=self._permissions(), persist=True, actor=actor)
        return {"ok": True, "file_id": fid, "field": field_name, "action": action, "state": "held", "reason": reason, "resolver": res}

    def resolve(self, *, file_ids: Optional[Sequence[str]] = None, resolve_all: bool = False) -> Dict[str, Any]:
        with self.db(read_only=False) as db:
            if file_ids:
                out = []
                with db.writer() as conn:
                    for fid in file_ids:
                        out.append(resolve_file(conn, str(fid), permissions=self._permissions(), persist=True))
                return {"status": "completed", "processed": len(out), "results": out}
            res = resolve_library(db, permissions=self._permissions())
            return {"status": "completed", **res}

    def backup(self, label: str = "manual") -> Dict[str, Any]:
        with self.db(read_only=False) as db:
            info = db.backup(label)
            return info

    def restore_backup(self, backup_path: Path | str, *, confirm: bool = False) -> Dict[str, Any]:
        if not confirm:
            raise V3ServiceHold("restore_requires_explicit_confirmation")
        with self.db(read_only=False) as db:
            return db.restore(backup_path)

    def export_reports(self, run_stamp: Optional[str] = None) -> Dict[str, Any]:
        out = self.config.resolve_export_dir(run_stamp)
        with self.db(read_only=True) as db:
            res = export_reports(db, out)
        res["printed_path_instruction"] = f"Exports saved automatically to: {res['export_dir']}"
        return res

    def stage_local_sheet(self, out_path: Optional[Path | str] = None, run_stamp: Optional[str] = None) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            if out_path is None:
                out_dir = self.config.resolve_export_dir(run_stamp)
                out_path = out_dir / "MusicVault_Master_Library_V2_staging.xlsx"
            source_info = {}
            with db.reader() as conn:
                row = conn.execute("SELECT run_id, source_sha256, source_fingerprint FROM migration_runs ORDER BY updated_utc DESC LIMIT 1").fetchone()
                if row:
                    source_info = dict(row)
            report = build_staging_workbook(
                db, out_path, source_fingerprint=str(source_info.get("source_fingerprint") or ""),
                source_db=str(self.db_path), config=self.config,
            )
        report["validated"] = validate_staging_workbook(out_path)
        return report

    def ensure_staging_sheet(self, transport: Any, *, confirm: bool = False, parent_folder_id: str = "") -> Dict[str, Any]:
        if not confirm:
            raise V3ServiceHold("sheet_creation_requires_explicit_confirmation")
        with self.db(read_only=False) as db:
            return ensure_sheet_v2(db, self.config, transport, parent_folder_id=parent_folder_id)

    def sync_sheet(self, transport: Any, *, canary_file_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        with self.db(read_only=False) as db:
            return sync_sheet_v2(db, self.config, transport, exact_file_ids=canary_file_ids)

    # -- jobs -------------------------------------------------------------
    def start_job(self, job_type: str, params: Optional[Mapping[str, Any]] = None, *, wait: bool = False) -> Dict[str, Any]:
        allowed = {"resolve_library", "plan_organisation", "export_reports", "backup", "sheet_local_stage", "validate_migration"}
        if job_type not in allowed:
            raise V3ServiceError(f"Unsupported job_type: {job_type}")
        params = dict(params or {})
        now = utc_iso()
        job_id = f"job-{job_type}-{now.replace(':', '').replace('-', '')}-{stable_fingerprint(job_type, canonical_json(params), now)[:8]}"
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                conn.execute(
                    """INSERT INTO jobs(job_id, job_type, status, stage, total, created_utc, updated_utc, last_heartbeat_utc, progress_json)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (job_id, job_type, "queued", "queued", int(params.get("total") or 0), now, now, now, canonical_json({"params": params})),
                )
                if job_type == "resolve_library":
                    with db.reader() as rcon:
                        fids = [str(r[0]) for r in rcon.execute("SELECT file_id FROM files ORDER BY file_id").fetchall()]
                    if params.get("file_ids"):
                        wanted = set(str(x) for x in params["file_ids"])
                        fids = [f for f in fids if f in wanted]
                    conn.execute("UPDATE jobs SET total=? WHERE job_id=?", (len(fids), job_id))
                    for i, fid in enumerate(fids):
                        conn.execute(
                            "INSERT OR IGNORE INTO job_items(job_id, file_id, item_index, status, updated_utc) VALUES (?,?,?,'pending',?)",
                            (job_id, fid, i, now),
                        )
        if wait:
            self.run_job_sync(job_id)
            return self.job_detail(job_id)
        ev = threading.Event()
        self._cancel_events[job_id] = ev
        thread = threading.Thread(target=self._job_thread, args=(job_id,), daemon=True, name=f"musicvault-v3-{job_type}")
        self._threads[job_id] = thread
        thread.start()
        return {"job_id": job_id, "status": "queued"}

    def _job_thread(self, job_id: str) -> None:
        try:
            self.run_job_sync(job_id)
        finally:
            self._cancel_events.pop(job_id, None)
            self._threads.pop(job_id, None)

    def run_job_sync(self, job_id: str) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                if not row:
                    raise KeyError(f"Unknown job: {job_id}")
                job = dict(row)
        job_type = str(job["job_type"])
        try:
            params = json.loads(str(job.get("progress_json") or "{}")).get("params", {})
        except Exception:
            params = {}
        now = utc_iso()
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                conn.execute("UPDATE jobs SET status='running', stage='started', updated_utc=?, last_heartbeat_utc=? WHERE job_id=?", (now, now, job_id))
        try:
            if job_type == "resolve_library":
                result = self._run_resolve_job(job_id, params)
            elif job_type == "plan_organisation":
                plan = self.organisation_plan(
                    vault_root_id=str(params.get("vault_root_id") or ""),
                    source_root_id=str(params.get("source_root_id") or ""),
                    persist=bool(params.get("persist", True)),
                )
                result = {"plan_digest": plan["plan_digest"], "counts": plan["counts"], "folders": len(plan["folders"])}
            elif job_type == "export_reports":
                result = self.export_reports(params.get("run_stamp"))
            elif job_type == "backup":
                result = self.backup(str(params.get("label") or "job"))
            elif job_type == "sheet_local_stage":
                result = self.stage_local_sheet(params.get("out_path"), params.get("run_stamp"))
            elif job_type == "validate_migration":
                with self.db(read_only=True) as db:
                    result = validate_migration(self.db_path, source_db=params.get("source_db"), config=self.config)
            else:
                raise V3ServiceError(f"Unsupported job type {job_type}")
            final_status = "completed" if not (isinstance(result, dict) and result.get("ok") is False) else "failed"
            with self.db(read_only=False) as db:
                with db.writer() as conn:
                    conn.execute(
                        "UPDATE jobs SET status=?, stage='completed', processed=total, succeeded=total, updated_utc=?, last_heartbeat_utc=?, progress_json=? WHERE job_id=?",
                        (final_status, utc_iso(), utc_iso(), canonical_json({"params": params, "result": result}), job_id),
                    )
                    conn.execute("INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                                 (job_id, "completed", canonical_json({"result": result}), utc_iso()))
            return {"job_id": job_id, "status": final_status, "result": result}
        except Exception as exc:
            with self.db(read_only=False) as db:
                with db.writer() as conn:
                    conn.execute("UPDATE jobs SET status='failed', error_text=?, updated_utc=? WHERE job_id=?", (str(exc)[:1000], utc_iso(), job_id))
                    conn.execute("INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                                 (job_id, "failed", canonical_json({"error": str(exc)}), utc_iso()))
            return {"job_id": job_id, "status": "failed", "error": str(exc)}

    def _run_resolve_job(self, job_id: str, params: Mapping[str, Any]) -> Dict[str, Any]:
        processed = succeeded = failed = held = 0
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                items = [dict(r) for r in conn.execute("SELECT * FROM job_items WHERE job_id=? ORDER BY item_index", (job_id,)).fetchall()]
        for item in items:
            if self._is_cancelled(job_id):
                with self.db(read_only=False) as db:
                    with db.writer() as conn:
                        conn.execute("UPDATE jobs SET status='cancelled', stage='cancelled', updated_utc=? WHERE job_id=?", (utc_iso(), job_id))
                return {"job_id": job_id, "cancelled": True, "processed": processed}
            if self._is_paused(job_id):
                with self.db(read_only=False) as db:
                    with db.writer() as conn:
                        conn.execute("UPDATE jobs SET status='paused', stage='paused', updated_utc=? WHERE job_id=?", (utc_iso(), job_id))
                return {"job_id": job_id, "paused": True, "processed": processed}
            fid = str(item["file_id"])
            try:
                with self.db(read_only=False) as db:
                    with db.writer() as conn:
                        res = resolve_file(conn, fid, permissions=self._permissions(), persist=True)
                processed += 1
                succeeded += 1
                status = "completed"
                detail = {"fields": {f: {"value": v.get("value"), "state": v.get("state"), "reason": v.get("reason")} for f, v in res["fields"].items()}}
            except Exception as exc:
                processed += 1
                failed += 1
                status = "failed"
                detail = {"error": str(exc)}
            with self.db(read_only=False) as db:
                with db.writer() as conn:
                    conn.execute("UPDATE job_items SET status=?, detail_json=?, updated_utc=? WHERE job_id=? AND file_id=?", (status, canonical_json(detail), utc_iso(), job_id, fid))
                    conn.execute(
                        "UPDATE jobs SET processed=?, succeeded=?, failed=?, held=?, updated_utc=?, last_heartbeat_utc=?, progress_json=? WHERE job_id=?",
                        (processed, succeeded, failed, held, utc_iso(), utc_iso(), canonical_json({"params": params, "processed": processed, "succeeded": succeeded, "failed": failed, "held": held}), job_id),
                    )
                    if processed % 25 == 0:
                        conn.execute("INSERT OR REPLACE INTO job_checkpoints(job_id, checkpoint_name, state_json, updated_utc) VALUES (?,?,?,?)",
                                     (job_id, f"checkpoint_{processed}", canonical_json({"processed": processed, "succeeded": succeeded, "failed": failed}), utc_iso()))
        return {"processed": processed, "succeeded": succeeded, "failed": failed, "held": held}

    def _is_cancelled(self, job_id: str) -> bool:
        ev = self._cancel_events.get(job_id)
        if ev and ev.is_set():
            return True
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                row = conn.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                return bool(row and row["status"] == "cancelled")

    def _is_paused(self, job_id: str) -> bool:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                row = conn.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                return bool(row and row["status"] == "paused")

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        ev = self._cancel_events.get(job_id)
        if ev:
            ev.set()
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                conn.execute("UPDATE jobs SET status='cancelled', stage='cancelled', updated_utc=? WHERE job_id=? AND status IN ('queued','running','paused')", (utc_iso(), job_id))
        return self.job_detail(job_id)

    def pause_job(self, job_id: str) -> Dict[str, Any]:
        with self.db(read_only=False) as db:
            with db.writer() as conn:
                conn.execute("UPDATE jobs SET status='paused', stage='paused', updated_utc=? WHERE job_id=? AND status IN ('queued','running')", (utc_iso(), job_id))
        return self.job_detail(job_id)

    def resume_job(self, job_id: str) -> Dict[str, Any]:
        with self.db(read_only=True) as db:
            with db.reader() as conn:
                row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                if not row:
                    raise KeyError(f"Unknown job: {job_id}")
                job = dict(row)
        if job["status"] == "paused":
            with self.db(read_only=False) as db:
                with db.writer() as conn:
                    conn.execute("UPDATE jobs SET status='queued', stage='resuming', updated_utc=? WHERE job_id=?", (utc_iso(), job_id))
            # Requeue unfinished items and run in a thread.
            ev = threading.Event()
            self._cancel_events[job_id] = ev
            t = threading.Thread(target=self._job_thread, args=(job_id,), daemon=True, name=f"musicvault-v3-resume-{job_id}")
            self._threads[job_id] = t
            t.start()
        return self.job_detail(job_id)

    def targeted_research(
        self,
        file_id: str,
        *,
        providers: Optional[Sequence[Any]] = None,
        allow_network: bool = False,
        dry_run: bool = True,
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        """Direct exact-version search workflow; offline tests use injected StaticSearchProvider."""
        if allow_network and not self.config.serper_terms_cleared and not self.config.provider_terms_cleared:
            # Network providers can still be used if their own credentials/terms allow; direct workflow
            # reports unavailable/terms reasons instead of bypassing policy.
            pass
        with self.db(read_only=False) as db:
            return direct_search_research(
                db, str(file_id), list(providers or []), permissions=self._permissions(),
                allow_network=allow_network, dry_run=dry_run, config=self.config, max_retries=max_retries,
            )

    # -- sheet helpers ----------------------------------------------------
    def stage_sheet_fake(self, out_dir: Optional[Path | str] = None) -> Dict[str, Any]:
        """Offline staging verification with an isolated in-memory fake transport."""
        with self.db(read_only=True) as db:
            tmp_config = V3Config(Path(out_dir or self.config.config_dir) / "sheet_fake_config")
            transport = FakeSheetTransport()
            res = ensure_sheet_v2(db, tmp_config, transport)
            res["transport"] = "FakeSheetTransport (no network, no legacy Sheet writes)"
        return res
