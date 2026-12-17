"""Fresh SQLite schema and database access layer for MusicVault V3.

The V3 database is created side by side with the legacy database.  It is never an in-place
upgrade.  The active schema has no analysis tables, columns or state values.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
import stat
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import V3_SCHEMA_ID, V3_SCHEMA_VERSION
from .util import canonical_json, sha256_file, stable_fingerprint, utc_iso, utc_now, write_json

SCHEMA_VERSION = V3_SCHEMA_VERSION


class V3DatabaseError(RuntimeError):
    pass


class V3LockError(V3DatabaseError):
    pass


class BlankLockValidationError(ValueError):
    """Shared guarded blank-lock precondition failure."""


BLANK_LOCK_FIELDS = ("genre", "subgenre", "bpm", "key")
BLANK_LOCK_ALLOWED_STATES = ("missing", "held", "candidate", "manual")


def validate_blank_lock_preconditions(
    conn: sqlite3.Connection,
    file_id: str,
    field_name: str,
    *,
    expected_decision_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Shared rule for protecting a verified absent metadata value.

    This validates durable DB authority only.  Callers must also verify the
    Sheet entered/effective cell absence and explicit LOCKED intent where
    applicable.  An unresolved library conflict for another field is unrelated.
    """
    fid = str(file_id or "").strip()
    field = str(field_name or "").strip().lower()
    if not fid:
        raise BlankLockValidationError("blank_lock_requires_exact_file_id")
    if field not in BLANK_LOCK_FIELDS:
        raise BlankLockValidationError(f"blank_lock_unsupported_field:{field_name}")
    if not conn.execute("SELECT 1 FROM files WHERE file_id=?", (fid,)).fetchone():
        raise BlankLockValidationError("blank_lock_unknown_file_id")
    dec = conn.execute(
        "SELECT value, state, revision FROM field_decisions WHERE file_id=? AND field_name=?",
        (fid, field),
    ).fetchone()
    if dec is None:
        raise BlankLockValidationError("blank_lock_requires_existing_empty_decision")
    dec_value = dec["value"]
    if not isinstance(dec_value, str) or dec_value != "":
        raise BlankLockValidationError("blank_lock_requires_truly_empty_decision")
    state = str(dec["state"] or "")
    if state not in BLANK_LOCK_ALLOWED_STATES:
        raise BlankLockValidationError(f"blank_lock_conflicting_authority:{state or 'unknown'}")
    revision = int(dec["revision"] or 1)
    if expected_decision_revision is not None and revision != int(expected_decision_revision):
        raise BlankLockValidationError("blank_lock_stale_revision")
    existing_lock = conn.execute(
        "SELECT value FROM manual_locks WHERE file_id=? AND field_name=?",
        (fid, field),
    ).fetchone()
    if existing_lock is not None:
        lock_value = existing_lock["value"]
        if not isinstance(lock_value, str) or lock_value != "":
            raise BlankLockValidationError("blank_lock_conflicts_with_existing_lock")
    unresolved = conn.execute(
        "SELECT 1 FROM metadata_conflicts WHERE file_id=? AND field_name=? AND resolved=0 LIMIT 1",
        (fid, field),
    ).fetchone()
    if unresolved is not None:
        raise BlankLockValidationError("blank_lock_has_unresolved_conflict")
    return {"file_id": fid, "field_name": field, "decision_revision": revision, "decision_state": state}


_LOCAL = threading.local()


def _lock_state() -> Dict[str, Any]:
    state = getattr(_LOCAL, "v3_locks", None)
    if state is None:
        state = {}
        _LOCAL.v3_locks = state
    return state


@contextlib.contextmanager
def database_write_lock(db_path: Path | str, *, timeout_note: str = ""):
    """Re-entrant per-thread OS file lock for V3 writes (single-writer contract)."""
    canonical = str(Path(db_path).expanduser().resolve()) + ".v3.lock"
    state = _lock_state()
    held = state.get(canonical)
    if held is not None:
        held["count"] += 1
        try:
            yield
        finally:
            held["count"] -= 1
        return
    lock_path = Path(canonical)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise V3LockError("Another MusicVault V3 writer holds the database lock") from exc
        state[canonical] = {"fd": fd, "count": 1}
        try:
            yield
        finally:
            state.pop(canonical, None)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
    except BaseException:
        if canonical not in state:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


DDL_STATEMENTS: List[str] = [
    """CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_utc TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        source_fingerprint TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS db_identity (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS files (
        file_id TEXT PRIMARY KEY,
        file_name TEXT NOT NULL DEFAULT '',
        mime_type TEXT NOT NULL DEFAULT '',
        md5 TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        modified_time TEXT NOT NULL DEFAULT '',
        content_version TEXT NOT NULL DEFAULT '',
        audio_format TEXT NOT NULL DEFAULT '',
        duration REAL,
        embedded_artist TEXT NOT NULL DEFAULT '',
        embedded_title TEXT NOT NULL DEFAULT '',
        embedded_version TEXT NOT NULL DEFAULT '',
        embedded_isrc TEXT NOT NULL DEFAULT '',
        embedded_genre TEXT NOT NULL DEFAULT '',
        embedded_bpm_raw TEXT NOT NULL DEFAULT '',
        embedded_key_raw TEXT NOT NULL DEFAULT '',
        observed_parent_id TEXT NOT NULL DEFAULT '',
        observed_path TEXT NOT NULL DEFAULT '',
        observed_root_role TEXT NOT NULL DEFAULT 'unknown',
        membership_status TEXT NOT NULL DEFAULT 'observed',
        configured_source_id TEXT NOT NULL DEFAULT '',
        identity_origin TEXT NOT NULL DEFAULT '',
        record_origin TEXT NOT NULL DEFAULT 'unknown',
        quarantined INTEGER NOT NULL DEFAULT 0,
        quarantine_reason TEXT NOT NULL DEFAULT '',
        scan_generation INTEGER NOT NULL DEFAULT 0,
        first_seen_utc TEXT NOT NULL DEFAULT '',
        last_observed_utc TEXT NOT NULL DEFAULT '',
        updated_utc TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_files_md5 ON files(md5)",
    "CREATE INDEX IF NOT EXISTS idx_files_parent ON files(observed_parent_id)",
    "CREATE INDEX IF NOT EXISTS idx_files_root_role ON files(observed_root_role, membership_status)",
    """CREATE TABLE IF NOT EXISTS file_locations (
        role TEXT NOT NULL,
        root_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        parent_id TEXT NOT NULL DEFAULT '',
        path_json TEXT NOT NULL DEFAULT '[]',
        scan_id INTEGER NOT NULL DEFAULT 0,
        ambiguous INTEGER NOT NULL DEFAULT 0,
        observed_utc TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (role, root_id, file_id),
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_file_locations_file ON file_locations(file_id, role, root_id)",
    """CREATE TABLE IF NOT EXISTS recordings (
        recording_id TEXT PRIMARY KEY,
        identity_key TEXT NOT NULL DEFAULT '',
        artist TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        version TEXT NOT NULL DEFAULT '',
        isrc TEXT NOT NULL DEFAULT '',
        duration REAL,
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_recordings_identity ON recordings(identity_key)",
    """CREATE TABLE IF NOT EXISTS file_recordings (
        file_id TEXT NOT NULL,
        recording_id TEXT NOT NULL,
        relationship TEXT NOT NULL DEFAULT 'version',
        evidence TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (file_id, recording_id),
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE,
        FOREIGN KEY (recording_id) REFERENCES recordings(recording_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS evidence (
        evidence_id TEXT PRIMARY KEY,
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        value_text TEXT NOT NULL DEFAULT '',
        value_json TEXT NOT NULL DEFAULT '""',
        source_kind TEXT NOT NULL,
        provider TEXT NOT NULL DEFAULT '',
        source_family TEXT NOT NULL DEFAULT '',
        source_reference TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        source_version TEXT NOT NULL DEFAULT '',
        license_code TEXT NOT NULL DEFAULT '',
        identity_scope TEXT NOT NULL DEFAULT 'unknown',
        verification TEXT NOT NULL DEFAULT '',
        confidence TEXT NOT NULL DEFAULT 'LOW',
        provenance_json TEXT NOT NULL DEFAULT '{}',
        observed_utc TEXT NOT NULL DEFAULT '',
        is_stale INTEGER NOT NULL DEFAULT 0,
        content_version TEXT NOT NULL DEFAULT '',
        source_fingerprint TEXT NOT NULL UNIQUE,
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_evidence_file_field ON evidence(file_id, field_name)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_family ON evidence(source_family, field_name)",
    """CREATE TABLE IF NOT EXISTS field_decisions (
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        value TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'missing',
        confidence TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        provenance_json TEXT NOT NULL DEFAULT '[]',
        revision INTEGER NOT NULL DEFAULT 1,
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (file_id, field_name),
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE,
        CHECK (state IN ('missing','candidate','accepted','verified','manual','conflict','held'))
    )""",
    "CREATE INDEX IF NOT EXISTS idx_field_decisions_field_state ON field_decisions(field_name, state)",
    """CREATE TABLE IF NOT EXISTS decision_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        old_value TEXT NOT NULL DEFAULT '',
        old_state TEXT NOT NULL DEFAULT '',
        new_value TEXT NOT NULL DEFAULT '',
        new_state TEXT NOT NULL DEFAULT '',
        confidence TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'resolver',
        created_utc TEXT NOT NULL,
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_decision_history_file ON decision_history(file_id, field_name)",
    """CREATE TABLE IF NOT EXISTS manual_locks (
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        value TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'manual',
        note TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'user',
        revision INTEGER NOT NULL DEFAULT 1,
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (file_id, field_name),
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS manual_rejections (
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT 'manual_rejected',
        note TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'user',
        created_utc TEXT NOT NULL,
        PRIMARY KEY (file_id, field_name),
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE,
        CHECK (reason IN ('manual_rejected','manual_hold'))
    )""",
    """CREATE TABLE IF NOT EXISTS metadata_conflicts (
        conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        existing_value TEXT NOT NULL DEFAULT '',
        incoming_value TEXT NOT NULL DEFAULT '',
        existing_source TEXT NOT NULL DEFAULT '',
        incoming_source TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL DEFAULT 1,
        created_utc TEXT NOT NULL,
        resolved INTEGER NOT NULL DEFAULT 0,
        resolution_note TEXT NOT NULL DEFAULT '',
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_conflicts_file_field ON metadata_conflicts(file_id, field_name, resolved)",
    """CREATE TABLE IF NOT EXISTS user_track_fields (
        file_id TEXT PRIMARY KEY,
        notes TEXT NOT NULL DEFAULT '',
        energy TEXT NOT NULL DEFAULT '',
        filth TEXT NOT NULL DEFAULT '',
        updated_utc TEXT NOT NULL,
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE,
        CHECK (energy IN ('','1','2','3','4','5','LOW','MEDIUM','HIGH')),
        CHECK (filth IN ('','1','2','3','4','5','LOW','MEDIUM','HIGH'))
    )""",
    """CREATE TABLE IF NOT EXISTS artist_rules (
        rule_id TEXT PRIMARY KEY,
        artist_name TEXT NOT NULL,
        norm_artist TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        approval_status TEXT NOT NULL DEFAULT 'approved',
        verification_status TEXT NOT NULL DEFAULT 'user_verified',
        preferred_json TEXT NOT NULL DEFAULT '[]',
        discouraged_json TEXT NOT NULL DEFAULT '[]',
        blocked_json TEXT NOT NULL DEFAULT '[]',
        explicit_override_genre TEXT NOT NULL DEFAULT '',
        explicit_override_subgenre TEXT NOT NULL DEFAULT '',
        track_exceptions_json TEXT NOT NULL DEFAULT '[]',
        notes TEXT NOT NULL DEFAULT '',
        source_origin TEXT NOT NULL DEFAULT 'migration',
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_artist_rules_norm ON artist_rules(norm_artist, enabled)",
    """CREATE TABLE IF NOT EXISTS hdrr_artists (
        artist_slug TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        norm_name TEXT NOT NULL,
        genres_json TEXT NOT NULL DEFAULT '[]',
        spotify_url TEXT NOT NULL DEFAULT '',
        followers INTEGER NOT NULL DEFAULT 0,
        tracked_releases INTEGER NOT NULL DEFAULT 0,
        total_tracks INTEGER NOT NULL DEFAULT 0,
        pages_cached INTEGER NOT NULL DEFAULT 0,
        catalogue_complete INTEGER NOT NULL DEFAULT 0,
        fetched_utc TEXT NOT NULL,
        ttl_seconds INTEGER NOT NULL DEFAULT 604800
    )""",
    "CREATE INDEX IF NOT EXISTS idx_hdrr_artists_norm ON hdrr_artists(norm_name)",
    """CREATE TABLE IF NOT EXISTS hdrr_tracks (
        track_slug TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        norm_title TEXT NOT NULL,
        base_title TEXT NOT NULL,
        artists_json TEXT NOT NULL DEFAULT '[]',
        artist_slugs_json TEXT NOT NULL DEFAULT '[]',
        raw_genre_slug TEXT NOT NULL DEFAULT '',
        raw_genre_label TEXT NOT NULL DEFAULT '',
        release_date TEXT NOT NULL DEFAULT '',
        release_year INTEGER,
        popularity INTEGER,
        isrc TEXT NOT NULL DEFAULT '',
        spotify_url TEXT NOT NULL DEFAULT '',
        detail_fetched INTEGER NOT NULL DEFAULT 0,
        updated_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_hdrr_tracks_base ON hdrr_tracks(base_title)",
    """CREATE TABLE IF NOT EXISTS hdrr_artist_tracks (
        artist_slug TEXT NOT NULL,
        track_slug TEXT NOT NULL,
        PRIMARY KEY (artist_slug, track_slug)
    )""",
    """CREATE TABLE IF NOT EXISTS hdrr_negative_lookups (
        lookup_key TEXT PRIMARY KEY,
        fetched_utc TEXT NOT NULL,
        ttl_seconds INTEGER NOT NULL DEFAULT 259200
    )""",
    """CREATE TABLE IF NOT EXISTS provider_cache (
        provider TEXT NOT NULL,
        cache_key TEXT NOT NULL,
        response_json TEXT NOT NULL,
        created_utc TEXT NOT NULL,
        ttl_seconds INTEGER NOT NULL DEFAULT 86400,
        PRIMARY KEY (provider, cache_key)
    )""",
    """CREATE TABLE IF NOT EXISTS research_runs (
        run_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        dry_run INTEGER NOT NULL DEFAULT 1,
        network_allowed INTEGER NOT NULL DEFAULT 0,
        started_utc TEXT NOT NULL,
        completed_utc TEXT NOT NULL DEFAULT '',
        file_count INTEGER NOT NULL DEFAULT 0,
        summary_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS research_journal (
        journal_id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        file_id TEXT NOT NULL DEFAULT '',
        provider TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        cache_hit INTEGER NOT NULL DEFAULT 0,
        network_attempted INTEGER NOT NULL DEFAULT 0,
        request_count INTEGER NOT NULL DEFAULT 0,
        identity_score INTEGER,
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_research_journal_run ON research_journal(run_id, file_id)",
    """CREATE TABLE IF NOT EXISTS ai_key_work (
        run_id INTEGER NOT NULL,
        file_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        status TEXT NOT NULL,
        value TEXT NOT NULL DEFAULT '',
        confidence TEXT NOT NULL DEFAULT '',
        provenance TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}',
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (run_id, file_id, provider)
    )""",
    """CREATE TABLE IF NOT EXISTS organisation_state (
        file_id TEXT PRIMARY KEY,
        desired_parent TEXT NOT NULL DEFAULT '',
        desired_subgenre TEXT NOT NULL DEFAULT '',
        desired_path TEXT NOT NULL DEFAULT '',
        observed_parent_id TEXT NOT NULL DEFAULT '',
        observed_path TEXT NOT NULL DEFAULT '',
        physical_status TEXT NOT NULL DEFAULT 'unplaced',
        classification_provenance_json TEXT NOT NULL DEFAULT '{}',
        plan_digest TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 1,
        updated_utc TEXT NOT NULL,
        FOREIGN KEY (file_id) REFERENCES files(file_id) ON DELETE CASCADE,
        CHECK (physical_status IN ('unplaced','planned','eligible','held','moved','verified','rolled_back'))
    )""",
    "CREATE INDEX IF NOT EXISTS idx_org_status ON organisation_state(physical_status, desired_path)",
    """CREATE TABLE IF NOT EXISTS folder_creations (
        folder_key TEXT PRIMARY KEY,
        parent_id TEXT NOT NULL,
        folder_name TEXT NOT NULL,
        folder_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'planned',
        plan_digest TEXT NOT NULL DEFAULT '',
        journal_json TEXT NOT NULL DEFAULT '{}',
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sync_state (
        spreadsheet_id TEXT NOT NULL,
        tab_name TEXT NOT NULL,
        file_id TEXT NOT NULL,
        column_name TEXT NOT NULL,
        last_observed_value TEXT NOT NULL DEFAULT '',
        last_observed_type TEXT NOT NULL DEFAULT 'empty',
        last_observed_revision INTEGER NOT NULL DEFAULT 0,
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (spreadsheet_id, tab_name, file_id, column_name)
    )""",
    """CREATE TABLE IF NOT EXISTS sync_outbox (
        outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_spreadsheet_id TEXT NOT NULL,
        tab_name TEXT NOT NULL,
        file_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        value_json TEXT NOT NULL,
        value_type TEXT NOT NULL DEFAULT 'string',
        expected_before_json TEXT NOT NULL DEFAULT 'null',
        expected_revision INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        idempotency_key TEXT NOT NULL UNIQUE,
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        CHECK (status IN ('pending','in_flight','applied','conflict','failed','cancelled'))
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sync_outbox_status ON sync_outbox(target_spreadsheet_id, status, outbox_id)",
    """CREATE TABLE IF NOT EXISTS sheet_edit_journal (
        journal_id INTEGER PRIMARY KEY AUTOINCREMENT,
        spreadsheet_id TEXT NOT NULL,
        tab_name TEXT NOT NULL,
        row_file_id TEXT NOT NULL,
        column_name TEXT NOT NULL,
        old_value_json TEXT NOT NULL DEFAULT 'null',
        new_value_json TEXT NOT NULL DEFAULT 'null',
        command_type TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 0,
        actor TEXT NOT NULL DEFAULT 'sheet_user',
        result TEXT NOT NULL DEFAULT 'applied',
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sheet_edit_journal_file ON sheet_edit_journal(row_file_id, column_name)",
    """CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        job_type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        stage TEXT NOT NULL DEFAULT '',
        total INTEGER NOT NULL DEFAULT 0,
        processed INTEGER NOT NULL DEFAULT 0,
        succeeded INTEGER NOT NULL DEFAULT 0,
        failed INTEGER NOT NULL DEFAULT 0,
        held INTEGER NOT NULL DEFAULT 0,
        progress_json TEXT NOT NULL DEFAULT '{}',
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        last_heartbeat_utc TEXT NOT NULL DEFAULT '',
        error_text TEXT NOT NULL DEFAULT '',
        CHECK (status IN ('queued','running','paused','completed','failed','cancelled','interrupted'))
    )""",
    """CREATE TABLE IF NOT EXISTS job_items (
        job_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        item_index INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        stage TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}',
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (job_id, file_id),
        FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_job_items_status ON job_items(job_id, status, item_index)",
    """CREATE TABLE IF NOT EXISTS job_checkpoints (
        job_id TEXT NOT NULL,
        checkpoint_name TEXT NOT NULL,
        state_json TEXT NOT NULL DEFAULT '{}',
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (job_id, checkpoint_name),
        FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS operation_journal (
        journal_id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL DEFAULT '',
        operation TEXT NOT NULL,
        file_id TEXT NOT NULL DEFAULT '',
        before_parent_id TEXT NOT NULL DEFAULT '',
        after_parent_id TEXT NOT NULL DEFAULT '',
        before_path TEXT NOT NULL DEFAULT '',
        after_path TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'planned',
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_operation_journal_file ON operation_journal(file_id, operation)",
    """CREATE TABLE IF NOT EXISTS rollback_manifests (
        manifest_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'prepared',
        created_utc TEXT NOT NULL,
        manifest_json TEXT NOT NULL DEFAULT '{}',
        CHECK (status IN ('prepared','applied','rolled_back','inert_legacy'))
    )""",
    """CREATE TABLE IF NOT EXISTS inert_legacy_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_table TEXT NOT NULL,
        source_key TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'inert',
        payload_json TEXT NOT NULL DEFAULT '{}',
        archived_utc TEXT NOT NULL,
        UNIQUE(source_table, source_key)
    )""",
    """CREATE TABLE IF NOT EXISTS migration_runs (
        run_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        source_path TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        source_fingerprint TEXT NOT NULL,
        target_path TEXT NOT NULL,
        status TEXT NOT NULL,
        started_utc TEXT NOT NULL,
        updated_utc TEXT NOT NULL,
        summary_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS migration_steps (
        source_fingerprint TEXT NOT NULL,
        step_name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        rows_processed INTEGER NOT NULL DEFAULT 0,
        updated_utc TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (source_fingerprint, step_name)
    )""",
    """CREATE TABLE IF NOT EXISTS migration_map (
        source_table TEXT NOT NULL,
        source_key TEXT NOT NULL,
        target_table TEXT NOT NULL,
        target_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_utc TEXT NOT NULL,
        PRIMARY KEY (source_table, source_key, target_table, target_key)
    )""",
    """CREATE TABLE IF NOT EXISTS migration_ledger (
        ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL DEFAULT '',
        source_table TEXT NOT NULL,
        source_key TEXT NOT NULL,
        file_id TEXT NOT NULL DEFAULT '',
        field_name TEXT NOT NULL DEFAULT '',
        legacy_value_json TEXT NOT NULL DEFAULT 'null',
        disposition TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        source_fingerprint TEXT NOT NULL DEFAULT '',
        created_utc TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_migration_ledger_file ON migration_ledger(file_id, field_name, disposition)",
    "CREATE INDEX IF NOT EXISTS idx_migration_ledger_reason ON migration_ledger(disposition, reason)",
    """CREATE TABLE IF NOT EXISTS legacy_duplicate_links (
        file_id TEXT NOT NULL,
        duplicate_file_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'exact_md5',
        primary key (file_id, duplicate_file_id, kind)
    )""",
]


class V3Database:
    """SQLite access for the isolated V3 schema."""

    def __init__(self, db_path: Path | str, *, initialize: bool = True, read_only: bool = False):
        self.db_path = Path(db_path).expanduser()
        self.read_only = bool(read_only)
        if self.read_only and initialize:
            raise V3DatabaseError("A read-only V3 database connection cannot initialize the schema.")
        if self.db_path.exists() and self.db_path.stat().st_size > 0:
            self._assert_v3_identity()
        elif self.read_only:
            raise V3DatabaseError(f"V3 database does not exist: {self.db_path}")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if initialize:
            self._initialize()

    # -- connections -------------------------------------------------------
    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        if read_only or self.read_only:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0, isolation_level=None)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextlib.contextmanager
    def reader(self):
        conn = self._connect(read_only=True)
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def writer(self, *, lock: bool = True):
        if self.read_only:
            raise V3DatabaseError("V3 database is read-only.")
        lock_cm = database_write_lock(self.db_path) if lock else contextlib.nullcontext()
        with lock_cm:
            conn = self._connect(read_only=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _assert_v3_identity(self) -> None:
        try:
            conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                row = None
                if "db_identity" in tables:
                    row = conn.execute("SELECT value FROM db_identity WHERE key='schema_id'").fetchone()
                if not row or str(row[0]) != V3_SCHEMA_ID:
                    if "tracks" in tables or ("field_decisions" in tables and "schema_migrations" in tables):
                        raise V3DatabaseError(
                            "Refusing existing legacy V2 schema as V3 target. Create a fresh side-by-side V3 database."
                        )
                    raise V3DatabaseError("Target database is not a MusicVault V3 database.")
            finally:
                conn.close()
        except V3DatabaseError:
            raise
        except sqlite3.Error as exc:
            raise V3DatabaseError(f"Unable to verify target database identity: {exc}") from exc

    def _initialize(self) -> None:
        existing_v3 = False
        if self.db_path.exists() and self.db_path.stat().st_size > 0:
            with self.reader() as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                existing_v3 = "db_identity" in tables
        with database_write_lock(self.db_path):
            conn = self._connect(read_only=False)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                for stmt in DDL_STATEMENTS:
                    conn.execute(stmt)
                if existing_v3:
                    # Additive, forward-only schema additions for existing V3 databases.
                    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(files)").fetchall()}
                    if "identity_origin" not in cols:
                        conn.execute("ALTER TABLE files ADD COLUMN identity_origin TEXT NOT NULL DEFAULT ''")
                    conn.execute("COMMIT")
                    return
                now = utc_iso()
                db_uuid = uuid.uuid4().hex
                conn.execute(
                    "INSERT OR IGNORE INTO db_identity(key, value) VALUES('schema_id', ?)",
                    (V3_SCHEMA_ID,),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO db_identity(key, value) VALUES('schema_version', ?)",
                    (str(V3_SCHEMA_VERSION),),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO db_identity(key, value) VALUES('db_uuid', ?)",
                    (db_uuid,),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO db_identity(key, value) VALUES('created_utc', ?)",
                    (now,),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_utc, notes, source_fingerprint) VALUES(?,?,?,?)",
                    (SCHEMA_VERSION, now, f"fresh_v3_schema:{V3_SCHEMA_ID}", ""),
                )
                conn.execute(f"PRAGMA user_version = {int(V3_SCHEMA_VERSION)}")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # -- verification / backup --------------------------------------------
    def identity(self) -> Dict[str, str]:
        with self.reader() as conn:
            return {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key, value FROM db_identity")}

    def integrity_report(self) -> Dict[str, Any]:
        with self.reader() as conn:
            integrity = [str(r[0]) for r in conn.execute("PRAGMA integrity_check")]
            fk = [dict(r) for r in conn.execute("PRAGMA foreign_key_check")]
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = [
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            counts = {t: int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in tables}
        ok = integrity == ["ok"] and not fk
        return {
            "ok": ok,
            "integrity_check": integrity,
            "foreign_key_check": fk,
            "user_version": user_version,
            "schema_version": SCHEMA_VERSION,
            "identity": self.identity(),
            "table_count": len(tables),
            "counts": counts,
            "checked_utc": utc_iso(),
        }

    def backup(self, label: str = "backup", dest_dir: Optional[Path | str] = None) -> Dict[str, Any]:
        if self.read_only:
            raise V3DatabaseError("Read-only connection cannot create a backup.")
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            raise V3DatabaseError("V3 database file is missing or empty.")
        out_dir = Path(dest_dir) if dest_dir else self.db_path.parent / "backups"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_label = "".join(c if c.isalnum() or c in "-_" else "_" for c in label) or "backup"
        stamp = utc_now().strftime("%Y%m%dT%H%M%S_%fZ")
        dest = out_dir / f"{self.db_path.stem}.{safe_label}_{stamp}.sqlite"
        idx = 1
        while dest.exists():
            dest = out_dir / f"{self.db_path.stem}.{safe_label}_{stamp}_{idx}.sqlite"
            idx += 1
        with database_write_lock(self.db_path):
            src_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            dst_conn = sqlite3.connect(str(dest), timeout=30.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
                ok = [r[0] for r in dst_conn.execute("PRAGMA integrity_check")]
                fk = dst_conn.execute("PRAGMA foreign_key_check").fetchall()
                if ok != ["ok"] or fk:
                    raise V3DatabaseError(f"Backup verification failed: integrity={ok} fk={len(fk)}")
                src_counts = {
                    r[0]: src_conn.execute(f'SELECT COUNT(*) FROM "{r[0]}"').fetchone()[0]
                    for r in src_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                dst_counts = {
                    r[0]: dst_conn.execute(f'SELECT COUNT(*) FROM "{r[0]}"').fetchone()[0]
                    for r in dst_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                if src_counts != dst_counts:
                    raise V3DatabaseError("Backup table count mismatch.")
            finally:
                dst_conn.close()
                src_conn.close()
        try:
            os.chmod(dest, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        manifest = {
            "backup_path": str(dest),
            "db_path": str(self.db_path),
            "sha256": sha256_file(dest),
            "size": dest.stat().st_size,
            "integrity": "ok",
            "foreign_key_check": "ok",
            "table_counts": dst_counts,
            "created_utc": utc_iso(),
            "label": safe_label,
        }
        write_json(dest.with_suffix(".manifest.json"), manifest)
        return manifest

    def restore(self, backup_path: Path | str) -> Dict[str, Any]:
        if self.read_only:
            raise V3DatabaseError("Read-only connection cannot restore a backup.")
        src_path = Path(backup_path)
        if not src_path.exists() or src_path.stat().st_size == 0:
            raise V3DatabaseError("Backup file does not exist or is empty.")
        with database_write_lock(self.db_path):
            bconn = sqlite3.connect(src_path.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                ok = [r[0] for r in bconn.execute("PRAGMA integrity_check")]
                if ok != ["ok"]:
                    raise V3DatabaseError(f"Refusing to restore corrupt backup: {ok}")
            finally:
                bconn.close()
            stamp = utc_now().strftime("%Y%m%dT%H%M%S_%fZ")
            forensic = self.db_path.with_name(f"{self.db_path.name}.forensic_{stamp}.sqlite")
            if self.db_path.exists():
                self.db_path.rename(forensic)
            for suffix in ("-wal", "-shm", "-journal"):
                side = Path(str(self.db_path) + suffix)
                if side.exists():
                    side.rename(Path(str(forensic) + suffix))
            src = sqlite3.connect(str(src_path), timeout=30.0)
            dst = sqlite3.connect(str(self.db_path), timeout=30.0)
            try:
                src.backup(dst)
                dst.commit()
                ok = [r[0] for r in dst.execute("PRAGMA integrity_check")]
                if ok != ["ok"]:
                    raise V3DatabaseError("Restored V3 database failed integrity_check.")
            finally:
                dst.close()
                src.close()
            try:
                os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        self._assert_v3_identity()
        return {
            "restored_from": str(src_path),
            "forensic_copy": str(forensic),
            "sha256": sha256_file(self.db_path),
            "integrity": "ok",
            "restored_utc": utc_iso(),
        }

    def __enter__(self) -> "V3Database":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# Shared small persistence helpers
# ---------------------------------------------------------------------------


def add_evidence(conn: sqlite3.Connection, *, file_id: str, field_name: str, value: Any, source_kind: str,
                 provider: str = "", source_family: str = "", source_reference: str = "", source_url: str = "",
                 source_version: str = "", license_code: str = "", identity_scope: str = "unknown",
                 verification: str = "", confidence: str = "LOW", provenance: Optional[Dict[str, Any]] = None,
                 observed_utc: str = "", is_stale: bool = False, content_version: str = "") -> str:
    """Insert immutable evidence if its source fingerprint is new. Returns evidence_id."""
    from .util import canonical_json

    value_text = "" if value is None else str(value)
    value_json = canonical_json(value)
    fingerprint = stable_fingerprint(
        file_id, field_name, value_json, source_kind, provider, source_family, source_reference, source_version,
        verification, content_version,
    )
    evidence_id = "ev-" + fingerprint[:24]
    conn.execute(
        """INSERT OR IGNORE INTO evidence(
            evidence_id, file_id, field_name, value_text, value_json, source_kind, provider, source_family,
            source_reference, source_url, source_version, license_code, identity_scope, verification,
            confidence, provenance_json, observed_utc, is_stale, content_version, source_fingerprint
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            evidence_id, file_id, field_name, value_text, value_json, source_kind, provider, source_family,
            source_reference, source_url, source_version, license_code, identity_scope, verification,
            str(confidence or "LOW").upper(), canonical_json(provenance or {}), observed_utc or utc_iso(),
            1 if is_stale else 0, content_version, fingerprint,
        ),
    )
    return evidence_id


def set_field_decision(conn: sqlite3.Connection, file_id: str, field_name: str, value: str, state: str,
                       confidence: str, reason: str, provenance: Sequence[str], *, actor: str = "resolver",
                       updated_utc: Optional[str] = None, force_revision: bool = False) -> Dict[str, Any]:
    now = updated_utc or utc_iso()
    row = conn.execute(
        "SELECT * FROM field_decisions WHERE file_id=? AND field_name=?", (file_id, field_name)
    ).fetchone()
    new_prov = canonical_json(sorted(set(str(p) for p in provenance or [] if str(p))))
    if row is None:
        conn.execute(
            """INSERT INTO field_decisions(file_id, field_name, value, state, confidence, reason, provenance_json, revision, updated_utc)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (file_id, field_name, str(value or ""), state, str(confidence or "").upper(), reason, new_prov, 1, now),
        )
        conn.execute(
            """INSERT INTO decision_history(file_id, field_name, old_value, old_state, new_value, new_state, confidence, reason, actor, created_utc)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (file_id, field_name, "", "", str(value or ""), state, str(confidence or "").upper(), reason, actor, now),
        )
        return {"changed": True, "old_value": "", "old_state": "", "new_value": str(value or ""), "new_state": state}
    old_value = str(row["value"] or "")
    old_state = str(row["state"] or "")
    old_conf = str(row["confidence"] or "")
    old_reason = str(row["reason"] or "")
    old_prov = str(row["provenance_json"] or "[]")
    unchanged = (
        old_value == str(value or "") and old_state == state and old_conf == str(confidence or "").upper()
        and old_reason == reason and old_prov == new_prov
    )
    if unchanged and not force_revision:
        return {"changed": False, "old_value": old_value, "old_state": old_state, "new_value": old_value, "new_state": old_state}
    rev = int(row["revision"]) + 1
    conn.execute(
        """UPDATE field_decisions SET value=?, state=?, confidence=?, reason=?, provenance_json=?, revision=?, updated_utc=?
           WHERE file_id=? AND field_name=?""",
        (str(value or ""), state, str(confidence or "").upper(), reason, new_prov, rev, now, file_id, field_name),
    )
    conn.execute(
        """INSERT INTO decision_history(file_id, field_name, old_value, old_state, new_value, new_state, confidence, reason, actor, created_utc)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (file_id, field_name, old_value, old_state, str(value or ""), state, str(confidence or "").upper(), reason, actor, now),
    )
    return {"changed": True, "old_value": old_value, "old_state": old_state, "new_value": str(value or ""), "new_state": state}


def set_manual_lock(conn: sqlite3.Connection, file_id: str, field_name: str, value: str, *,
                    source: str = "manual", note: str = "", actor: str = "user") -> Dict[str, Any]:
    now = utc_iso()
    row = conn.execute("SELECT * FROM manual_locks WHERE file_id=? AND field_name=?", (file_id, field_name)).fetchone()
    if row:
        rev = int(row["revision"]) + 1
        conn.execute(
            """UPDATE manual_locks SET value=?, source=?, note=?, actor=?, revision=?, updated_utc=?
               WHERE file_id=? AND field_name=?""",
            (str(value), source, note[:500], actor, rev, now, file_id, field_name),
        )
    else:
        conn.execute(
            """INSERT INTO manual_locks(file_id, field_name, value, source, note, actor, revision, created_utc, updated_utc)
               VALUES (?,?,?,?,?,?,1,?,?)""",
            (file_id, field_name, str(value), source, note[:500], actor, now, now),
        )
    return {"file_id": file_id, "field_name": field_name, "value": str(value), "locked": True, "updated_utc": now}


def clear_manual_lock(conn: sqlite3.Connection, file_id: str, field_name: str) -> bool:
    cur = conn.execute("DELETE FROM manual_locks WHERE file_id=? AND field_name=?", (file_id, field_name))
    return bool(cur.rowcount)
