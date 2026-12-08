"""
Persistent SQLite database, transactional schema migrations, verified online backups,
inventory reconciliation, and checkpoint management for Music Vault Manager.
"""
import json
import os
import sqlite3
import stat
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core.matcher import extract_version_tokens, norm, parse_artists
from .models import Candidate, Track, TrackMetadata
from .providers.base import canonical_provider_family

SCHEMA_VERSION = 4

_AUDIO_EXTENSIONS = (
    ".mp3", ".wav", ".flac", ".aiff", ".aif",
    ".m4a", ".ogg", ".opus", ".aac",
)


class DatabaseMigrationError(RuntimeError):
    """Raised when database integrity verification, backup, or migration fails."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_utc(dt: Optional[datetime] = None) -> datetime:
    d = dt or _utc_now()
    if d.tzinfo is None:
        return d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return _norm_utc(dt).isoformat()


def _has_audio_extension(name: str) -> bool:
    return Path(name or "").suffix.lower() in _AUDIO_EXTENSIONS


_TRACKS_V2_COLUMNS: List[Tuple[str, str]] = [
    ("mime_type", "TEXT DEFAULT ''"),
    ("record_origin", "TEXT DEFAULT 'unknown'"),
    ("is_live_source", "INTEGER DEFAULT 0"),
    ("quarantined", "INTEGER DEFAULT 0"),
    ("quarantine_reason", "TEXT DEFAULT ''"),
    ("configured_source_id", "TEXT DEFAULT ''"),
    ("observed_parent_id", "TEXT DEFAULT ''"),
    ("scan_generation", "INTEGER DEFAULT 0"),
    ("content_stale", "INTEGER DEFAULT 0"),
    ("raw_artist", "TEXT DEFAULT ''"),
    ("raw_title", "TEXT DEFAULT ''"),
    ("raw_bpm", "TEXT DEFAULT ''"),
    ("raw_key", "TEXT DEFAULT ''"),
    ("raw_genre", "TEXT DEFAULT ''"),
    ("raw_isrc", "TEXT DEFAULT ''"),
    ("identity_confidence", "TEXT DEFAULT ''"),
    ("sheet_artist", "TEXT DEFAULT ''"),
    ("sheet_title", "TEXT DEFAULT ''"),
    ("filename_artist_hint", "TEXT DEFAULT ''"),
    ("filename_title_hint", "TEXT DEFAULT ''"),
    ("filename_remixer_hint", "TEXT DEFAULT ''"),
    ("audio_format", "TEXT DEFAULT ''"),
    ("hydration_status", "TEXT DEFAULT 'pending'"),
    ("hydration_version", "TEXT DEFAULT ''"),
    ("hydration_method", "TEXT DEFAULT ''"),
    ("hydration_error", "TEXT DEFAULT ''"),
    ("hydration_bytes", "INTEGER DEFAULT 0"),
    ("hydration_attempts", "INTEGER DEFAULT 0"),
    ("last_hydrated_utc", "TEXT DEFAULT ''"),
    ("next_hydrate_retry_utc", "TEXT DEFAULT ''"),
    ("research_status", "TEXT DEFAULT 'pending'"),
    ("research_version", "TEXT DEFAULT ''"),
    ("research_attempts", "INTEGER DEFAULT 0"),
    ("research_last_utc", "TEXT DEFAULT ''"),
    ("research_next_retry_utc", "TEXT DEFAULT ''"),
    ("research_error", "TEXT DEFAULT ''"),
    ("provider_calls_json", "TEXT DEFAULT '{}'"),
    ("research_incomplete", "INTEGER DEFAULT 0"),
    ("research_deferrals", "INTEGER DEFAULT 0"),
]

_CANDIDATES_V2_COLUMNS: List[Tuple[str, str]] = [
    ("content_version", "TEXT DEFAULT ''"),
    ("is_stale", "INTEGER DEFAULT 0"),
    ("match_confidence", "TEXT DEFAULT ''"),
    ("source_family", "TEXT DEFAULT ''"),
    ("updated_utc", "TEXT DEFAULT ''"),
]

_RECOVERABLE_PROVIDER_STATUSES = {
    "rate_limited",
    "cooldown_deferred",
    "budget_exhausted",
    "server_error",
    "timeout",
    "network_error",
}

_HARD_BLOCKED_PROVIDER_STATUSES = {
    "auth_error",
    "quota_exceeded",
    "unsupported_endpoint",
    "malformed_json",
}


def _candidate_verification_rank(verification: Optional[str]) -> int:
    v = (verification or "").strip()
    if v == "ISRC supported":
        return 4
    if v == "Duration supported":
        return 3
    if v == "Text only":
        return 2
    if v in ("Title-only review", "Review only (inferred)"):
        return 1
    return 0


def _candidate_edition_identity(
    provider: str,
    source_family: str,
    title: str,
    artists: List[str],
    url: Optional[str] = None,
) -> Tuple[Any, ...]:
    fam = canonical_provider_family(source_family or provider)
    if fam == "wikidata":
        return ("wikidata", (url or "").strip().lower() or norm(title))
    base_t, ver_tokens, remixer = extract_version_tokens(title or "")
    artists_tuple = tuple(sorted(set(parse_artists(", ".join(artists or [])))))
    return (
        fam,
        base_t or norm(title),
        tuple(sorted(ver_tokens)),
        remixer,
        artists_tuple,
    )


class Database:
    """Manages persistent SQLite operations, verified migrations, caching, and checkpoints."""

    def __init__(self, db_path: Path, *, initialize: bool = True, read_only: bool = False):
        self.db_path = Path(db_path)
        self.last_backup_path: Optional[Path] = None
        self.read_only = bool(read_only)
        if self.read_only and initialize:
            raise ValueError("A read-only database connection cannot initialise or migrate the schema.")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if initialize:
            self._init_or_migrate()

    def _get_connection(self, isolation_level: Optional[str] = "") -> sqlite3.Connection:
        if self.read_only:
            # `mode=ro` is enforced by SQLite itself: a monitoring session cannot write even if a
            # future caller accidentally reaches a mutating method.
            conn = sqlite3.connect(
                self.db_path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=30.0,
                isolation_level=isolation_level,
            )
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=isolation_level)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _check_connection_integrity(conn: sqlite3.Connection) -> Tuple[bool, str]:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        msgs = [str(r[0]) for r in rows]
        ok = len(msgs) == 1 and msgs[0].lower() == "ok"
        return ok, "; ".join(msgs)

    def verify_integrity(self) -> Tuple[bool, str]:
        """Run PRAGMA integrity_check on the active database."""
        if not self.db_path.exists():
            return True, "not_created_yet"
        with self._get_connection() as conn:
            return self._check_connection_integrity(conn)

    def create_verified_backup(self, label: str = "backup") -> Path:
        """
        Create a unique timestamped SQLite online backup (including WAL snapshot)
        and verify PRAGMA integrity_check + table row counts on both original and backup.
        Never overwrites any existing backup file.
        """
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            raise DatabaseMigrationError(f"Database file does not exist or is empty: {self.db_path}")

        safe_label = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in label)
        ts = _utc_now().strftime("%Y%m%dT%H%M%S_%fZ")
        base_name = f"{self.db_path.name}.{safe_label}_{ts}.sqlite"
        backup_path = self.db_path.parent / base_name
        suffix_idx = 1
        while backup_path.exists():
            backup_path = self.db_path.parent / f"{self.db_path.name}.{safe_label}_{ts}_{suffix_idx}.sqlite"
            suffix_idx += 1

        src_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        dst_conn: Optional[sqlite3.Connection] = None
        try:
            src_ok, src_msg = self._check_connection_integrity(src_conn)
            if not src_ok:
                raise DatabaseMigrationError(
                    f"Original database failed PRAGMA integrity_check ({src_msg}); aborting before migration."
                )

            src_tables = [
                r[0]
                for r in src_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            src_counts = {
                tbl: src_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                for tbl in src_tables
            }

            dst_conn = sqlite3.connect(str(backup_path), timeout=30.0)
            src_conn.backup(dst_conn)
            dst_conn.commit()

            try:
                os.chmod(backup_path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass

            dst_ok, dst_msg = self._check_connection_integrity(dst_conn)
            if not dst_ok:
                raise DatabaseMigrationError(
                    f"Backup database failed PRAGMA integrity_check ({dst_msg}); aborting."
                )

            for tbl, expected_cnt in src_counts.items():
                actual_cnt = dst_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                if actual_cnt != expected_cnt:
                    raise DatabaseMigrationError(
                        f"Backup verification mismatch on table '{tbl}': expected {expected_cnt}, got {actual_cnt}"
                    )
        except Exception:
            if dst_conn is not None:
                dst_conn.close()
                dst_conn = None
            if backup_path.exists():
                try:
                    backup_path.unlink()
                except OSError:
                    pass
            raise
        finally:
            if dst_conn is not None:
                dst_conn.close()
            src_conn.close()

        self.last_backup_path = backup_path
        return backup_path

    @staticmethod
    def restore_verified_backup(backup_path: Path, target_db_path: Path) -> Path:
        """
        Safely restore a verified backup after moving the current DB and any WAL/SHM/journal
        sidecars aside for forensic preservation. Never deletes backups or overwrites active files.
        Returns the forensic archive path of the displaced database.
        """
        backup_path = Path(backup_path)
        target_db_path = Path(target_db_path)
        if not backup_path.exists() or backup_path.stat().st_size == 0:
            raise DatabaseMigrationError(f"Backup file does not exist or is empty: {backup_path}")

        with sqlite3.connect(str(backup_path), timeout=30.0) as bconn:
            ok, msg = Database._check_connection_integrity(bconn)
            if not ok:
                raise DatabaseMigrationError(f"Refusing to restore corrupt backup ({msg}): {backup_path}")

        ts = _utc_now().strftime("%Y%m%dT%H%M%S_%fZ")
        forensic_base = target_db_path.parent / f"{target_db_path.name}.forensic_{ts}.sqlite"
        idx = 1
        while forensic_base.exists():
            forensic_base = target_db_path.parent / f"{target_db_path.name}.forensic_{ts}_{idx}.sqlite"
            idx += 1

        if target_db_path.exists():
            target_db_path.rename(forensic_base)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(target_db_path) + suffix)
            if sidecar.exists():
                sidecar.rename(Path(str(forensic_base) + suffix))

        with sqlite3.connect(str(backup_path), timeout=30.0) as src, sqlite3.connect(str(target_db_path), timeout=30.0) as dst:
            src.backup(dst)
            dst.commit()
            ok, msg = Database._check_connection_integrity(dst)
            if not ok:
                raise DatabaseMigrationError(f"Restored database failed integrity check ({msg})")

        try:
            os.chmod(target_db_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return forensic_base

    def get_schema_version(self) -> int:
        """Return applied schema version (0 if uninitialized, 1 if legacy v2.0.0, 2+ if migrated)."""
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return 0
        with self._get_connection() as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "schema_migrations" in tables:
                row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
                if row and row[0] is not None:
                    return int(row[0])
            if "tracks" in tables:
                return 1
            return 0

    def _ensure_v3_tables(self, conn: sqlite3.Connection) -> None:
        for statement in (
            """CREATE TABLE IF NOT EXISTS root_membership (
                role TEXT NOT NULL, root_id TEXT NOT NULL, file_id TEXT NOT NULL,
                parent_id TEXT NOT NULL, path_json TEXT NOT NULL, scan_id INTEGER NOT NULL,
                ambiguous INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (role, root_id, file_id)
            )""",
            """CREATE INDEX IF NOT EXISTS root_membership_file
               ON root_membership(file_id, role, root_id)""",
            """CREATE TABLE IF NOT EXISTS root_observation (
                scan_id INTEGER NOT NULL, file_id TEXT NOT NULL, item_json TEXT NOT NULL,
                ambiguous INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (scan_id, file_id)
            )""",
            """CREATE TABLE IF NOT EXISTS process_runs (
                id INTEGER PRIMARY KEY, selection TEXT NOT NULL, phase TEXT NOT NULL,
                state_json TEXT NOT NULL, updated_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS process_work (
                run_id INTEGER NOT NULL, file_id TEXT NOT NULL, version TEXT NOT NULL,
                hydrated INTEGER NOT NULL DEFAULT 0, researched INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (run_id, file_id)
            )""",
            """CREATE TABLE IF NOT EXISTS enrichment_work (
                file_id TEXT NOT NULL, version TEXT NOT NULL, provider TEXT NOT NULL,
                query_key TEXT NOT NULL, reason TEXT NOT NULL, due_utc TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(file_id, version, provider, query_key)
            )""",
            """CREATE TABLE IF NOT EXISTS scan_folders (
                scan_id INTEGER NOT NULL,
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_id TEXT NOT NULL,
                path TEXT NOT NULL,
                visited INTEGER NOT NULL DEFAULT 0,
                UNIQUE(scan_id, folder_id)
            )""",
            """CREATE INDEX IF NOT EXISTS scan_folders_pending
               ON scan_folders(scan_id, visited, sequence)""",
            """CREATE TABLE IF NOT EXISTS provider_metrics (
                provider TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL,
                PRIMARY KEY(provider, metric)
            )""",
            """CREATE TABLE IF NOT EXISTS provider_breakers (
                provider TEXT PRIMARY KEY, history TEXT NOT NULL, streak INTEGER NOT NULL,
                level INTEGER NOT NULL, until_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS provider_server_deadlines (
                provider TEXT PRIMARY KEY, until_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS scheduler_state (
                name TEXT PRIMARY KEY, value INTEGER NOT NULL
            )""",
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
            """CREATE INDEX IF NOT EXISTS idx_hdrr_artists_norm
               ON hdrr_artists(norm_name)""",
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
            """CREATE INDEX IF NOT EXISTS idx_hdrr_tracks_base
               ON hdrr_tracks(base_title)""",
            """CREATE TABLE IF NOT EXISTS hdrr_artist_tracks (
                artist_slug TEXT NOT NULL,
                track_slug TEXT NOT NULL,
                PRIMARY KEY(artist_slug, track_slug)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_hdrr_artist_tracks_track
               ON hdrr_artist_tracks(track_slug)""",
            """CREATE TABLE IF NOT EXISTS hdrr_negative_lookups (
                lookup_key TEXT PRIMARY KEY,
                fetched_utc TEXT NOT NULL,
                ttl_seconds INTEGER NOT NULL DEFAULT 259200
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
                year_min INTEGER,
                year_max INTEGER,
                collab_policy TEXT NOT NULL DEFAULT 'apply_discouraged_and_blocked',
                remix_priority TEXT NOT NULL DEFAULT 'remixer_first',
                confidence_boost INTEGER NOT NULL DEFAULT 0,
                confidence_penalty INTEGER NOT NULL DEFAULT 1,
                notes TEXT NOT NULL DEFAULT '',
                source_origin TEXT NOT NULL DEFAULT 'config',
                created_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_artist_rules_norm
               ON artist_rules(norm_artist, enabled)""",
            """CREATE TABLE IF NOT EXISTS artist_rule_suggestions (
                suggestion_id TEXT PRIMARY KEY,
                artist_name TEXT NOT NULL,
                norm_artist TEXT NOT NULL,
                pattern_type TEXT NOT NULL,
                suggested_rule_json TEXT NOT NULL,
                supporting_tracks_json TEXT NOT NULL DEFAULT '[]',
                evidence_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending_approval',
                created_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS artist_rules_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id TEXT NOT NULL,
                action TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT 'system',
                before_json TEXT NOT NULL DEFAULT '{}',
                after_json TEXT NOT NULL DEFAULT '{}',
                notes TEXT NOT NULL DEFAULT '',
                created_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS candidate_provenance (
                candidate_id INTEGER PRIMARY KEY,
                raw_source_genre_json TEXT NOT NULL DEFAULT '[]',
                release_year INTEGER,
                genre_evidence_kind TEXT NOT NULL DEFAULT '',
                source_metadata_json TEXT NOT NULL DEFAULT '{}'
            )""",
            """CREATE TABLE IF NOT EXISTS replay_runs (
                run_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                scope TEXT NOT NULL,
                offline INTEGER NOT NULL DEFAULT 1,
                dry_run INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                total_selected INTEGER NOT NULL DEFAULT 0,
                processed_count INTEGER NOT NULL DEFAULT 0,
                network_requests INTEGER NOT NULL DEFAULT 0,
                started_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL,
                summary_json TEXT NOT NULL DEFAULT '{}'
            )""",
            """CREATE TABLE IF NOT EXISTS replay_work (
                run_id TEXT NOT NULL,
                file_id TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                error_text TEXT NOT NULL DEFAULT '',
                updated_utc TEXT NOT NULL,
                PRIMARY KEY(run_id, file_id)
            )""",
            """CREATE TABLE IF NOT EXISTS validation_runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                selection_json TEXT NOT NULL DEFAULT '{}',
                summary_json TEXT NOT NULL DEFAULT '{}',
                started_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS validation_work (
                run_id INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                status TEXT NOT NULL,
                detail_json TEXT NOT NULL DEFAULT '{}',
                updated_utc TEXT NOT NULL,
                PRIMARY KEY(run_id, file_id, stage)
            )""",
            """CREATE INDEX IF NOT EXISTS validation_work_file
               ON validation_work(file_id, stage)""",
            """CREATE TABLE IF NOT EXISTS acoustic_analyses (
                file_id TEXT PRIMARY KEY,
                content_version TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'completed',
                raw_bpm REAL,
                bpm INTEGER,
                bpm_confidence TEXT NOT NULL DEFAULT 'LOW',
                bpm_reason TEXT NOT NULL DEFAULT '',
                octave_corrected INTEGER NOT NULL DEFAULT 0,
                bpm_prominence REAL NOT NULL DEFAULT 0.0,
                bpm_window_spread REAL,
                raw_key TEXT NOT NULL DEFAULT '',
                key TEXT NOT NULL DEFAULT '',
                key_confidence TEXT NOT NULL DEFAULT 'LOW',
                key_reason TEXT NOT NULL DEFAULT '',
                key_correlation REAL NOT NULL DEFAULT 0.0,
                key_margin REAL NOT NULL DEFAULT 0.0,
                seconds_analyzed REAL NOT NULL DEFAULT 0.0,
                windows_analyzed INTEGER NOT NULL DEFAULT 0,
                bytes_transferred INTEGER NOT NULL DEFAULT 0,
                analysis_ms REAL NOT NULL DEFAULT 0.0,
                decode_method TEXT NOT NULL DEFAULT '',
                error_text TEXT NOT NULL DEFAULT '',
                analyzed_utc TEXT NOT NULL DEFAULT '',
                analyzer_version TEXT NOT NULL DEFAULT '1.0',
                range_requests INTEGER NOT NULL DEFAULT 0,
                hydration_bytes INTEGER NOT NULL DEFAULT 0,
                embedded_bpm_ref TEXT NOT NULL DEFAULT '',
                embedded_key_ref TEXT NOT NULL DEFAULT '',
                bpm_disagreement INTEGER NOT NULL DEFAULT 0,
                key_disagreement INTEGER NOT NULL DEFAULT 0
            )""",
        ):
            conn.execute(statement)
        aa_cols = {r["name"] for r in conn.execute("PRAGMA table_info(acoustic_analyses)").fetchall()}
        for col_name, col_ddl in (
            ("analyzer_version", "TEXT NOT NULL DEFAULT '1.0'"),
            ("range_requests", "INTEGER NOT NULL DEFAULT 0"),
            ("hydration_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("embedded_bpm_ref", "TEXT NOT NULL DEFAULT ''"),
            ("embedded_key_ref", "TEXT NOT NULL DEFAULT ''"),
            ("bpm_disagreement", "INTEGER NOT NULL DEFAULT 0"),
            ("key_disagreement", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if aa_cols and col_name not in aa_cols:
                conn.execute(f"ALTER TABLE acoustic_analyses ADD COLUMN {col_name} {col_ddl}")
        ew_cols = {r["name"] for r in conn.execute("PRAGMA table_info(enrichment_work)").fetchall()}
        if ew_cols and "attempts" not in ew_cols:
            conn.execute("ALTER TABLE enrichment_work ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        pw_cols = {r["name"] for r in conn.execute("PRAGMA table_info(process_work)").fetchall()}
        if pw_cols and "acoustic_done" not in pw_cols:
            conn.execute("ALTER TABLE process_work ADD COLUMN acoustic_done INTEGER NOT NULL DEFAULT 0")
        self._ensure_v4_tables(conn)

    def _ensure_v4_tables(self, conn: sqlite3.Connection) -> None:
        """Additive schema 4 (v2.2.0): manual field locks, key recovery runs and folder creations.

        Every statement is ``IF NOT EXISTS`` and additive. No existing row, column or table is
        rewritten, so a schema 3 database migrates in place and a fresh database gets the same shape.
        """
        for statement in (
            """CREATE TABLE IF NOT EXISTS manual_field_locks (
                file_id TEXT NOT NULL,
                field_name TEXT NOT NULL,
                value TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'manual',
                note TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT 'user',
                created_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL,
                PRIMARY KEY (file_id, field_name)
            )""",
            """CREATE INDEX IF NOT EXISTS idx_manual_field_locks_field
               ON manual_field_locks(field_name, value)""",
            """CREATE TABLE IF NOT EXISTS key_research_runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'library',
                status TEXT NOT NULL DEFAULT 'running',
                selection_json TEXT NOT NULL DEFAULT '{}',
                summary_json TEXT NOT NULL DEFAULT '{}',
                started_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS key_research_work (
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
            """CREATE INDEX IF NOT EXISTS idx_key_research_work_file
               ON key_research_work(file_id, provider)""",
            """CREATE TABLE IF NOT EXISTS vault_folder_creations (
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
            """CREATE INDEX IF NOT EXISTS idx_vault_folder_parent_name
               ON vault_folder_creations(parent_id, folder_name)""",
        ):
            conn.execute(statement)

    def _migrate_v3_to_v4(self) -> None:
        """Additive schema 3 -> 4 migration after a verified online backup."""
        now = _utc_iso()
        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 0")
            conn.execute("BEGIN IMMEDIATE")
            backup = self.create_verified_backup("pre_v220_schema4")
            self._ensure_v4_tables(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_utc, backup_path, notes) VALUES (?, ?, ?, ?)",
                (4, now, backup.name, "additive_v220_key_recovery_and_folder_creation"),
            )
            conn.execute(
                "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                (
                    "SCHEMA_MIGRATION",
                    None,
                    json.dumps(
                        {
                            "from_version": 3,
                            "to_version": 4,
                            "backup_file": backup.name,
                            "change": "additive_v220_key_recovery_and_folder_creation",
                        }
                    ),
                    now,
                ),
            )
            conn.execute("PRAGMA user_version = 4")
            conn.execute("COMMIT")
        except (Exception, KeyboardInterrupt) as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise DatabaseMigrationError(f"Schema v4 migration aborted: {exc}") from exc
        finally:
            conn.close()

    def _seed_source_membership(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
            INSERT OR IGNORE INTO root_membership
                (role, root_id, file_id, parent_id, path_json, scan_id)
            SELECT 'source', configured_source_id, file_id,
                COALESCE(NULLIF(observed_parent_id, ''), parent_id, ''), '[]', scan_generation
            FROM tracks WHERE is_live_source = 1 AND quarantined = 0
                AND COALESCE(configured_source_id, '') != ''
        """)

    # --- v2.2.0: manual field locks, key recovery runs and folder creation journal ---

    def get_manual_field_locks(
        self,
        file_ids: Optional[List[str]] = None,
        field_name: Optional[str] = None,
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Return ``{file_id: {field: row}}`` for persisted manual locks."""
        sql = "SELECT * FROM manual_field_locks"
        clauses: List[str] = []
        params: List[Any] = []
        ids = [str(f) for f in (file_ids or []) if str(f).strip()]
        if ids:
            clauses.append(f"file_id IN ({','.join('?' for _ in ids)})")
            params.extend(ids)
        if field_name:
            clauses.append("field_name = ?")
            params.append(str(field_name))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        out: Dict[str, Dict[str, Dict[str, Any]]] = {}
        try:
            with self._get_connection() as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return {}
        for row in rows:
            out.setdefault(str(row["file_id"]), {})[str(row["field_name"])] = dict(row)
        return out

    def set_manual_field_lock(
        self,
        file_id: str,
        field_name: str,
        value: str,
        *,
        source: str = "manual",
        note: str = "",
        actor: str = "user",
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Create or replace one manual lock, preserving its original creation time."""
        fid = str(file_id or "").strip()
        field = str(field_name or "").strip().lower()
        if not fid or not field:
            raise ValueError("set_manual_field_lock requires a file_id and a field_name")
        now = _utc_iso(now_utc)
        with self._get_connection() as conn:
            conn.execute(
                """INSERT INTO manual_field_locks
                   (file_id, field_name, value, source, note, actor, created_utc, updated_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(file_id, field_name) DO UPDATE SET
                     value = excluded.value,
                     source = excluded.source,
                     note = excluded.note,
                     actor = excluded.actor,
                     updated_utc = excluded.updated_utc""",
                (fid, field, str(value or "").strip(), str(source or "manual"), str(note or "")[:500], str(actor or "user"), now, now),
            )
            row = conn.execute(
                "SELECT * FROM manual_field_locks WHERE file_id = ? AND field_name = ?", (fid, field)
            ).fetchone()
        return dict(row) if row else {}

    def clear_manual_field_lock(self, file_id: str, field_name: str) -> bool:
        """Remove one manual lock. Returns True when a lock existed."""
        with self._get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM manual_field_locks WHERE file_id = ? AND field_name = ?",
                (str(file_id or "").strip(), str(field_name or "").strip().lower()),
            )
        return bool(cur.rowcount)

    def start_key_research_run(
        self,
        mode: str,
        *,
        scope: str = "library",
        selection: Optional[Dict[str, Any]] = None,
        now_utc: Optional[datetime] = None,
    ) -> int:
        now = _utc_iso(now_utc)
        with self._get_connection() as conn:
            cur = conn.execute(
                """INSERT INTO key_research_runs
                   (mode, scope, status, selection_json, summary_json, started_utc, updated_utc)
                   VALUES (?, ?, 'running', ?, '{}', ?, ?)""",
                (str(mode or "plan"), str(scope or "library"), json.dumps(selection or {}), now, now),
            )
            return int(cur.lastrowid)

    def save_key_research_work(
        self,
        run_id: int,
        file_id: str,
        provider: str,
        status: str,
        *,
        value: str = "",
        confidence: str = "",
        provenance: str = "",
        detail: Optional[Dict[str, Any]] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        now = _utc_iso(now_utc)
        with self._get_connection() as conn:
            conn.execute(
                """INSERT INTO key_research_work
                   (run_id, file_id, provider, status, value, confidence, provenance, detail_json, updated_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, file_id, provider) DO UPDATE SET
                     status = excluded.status,
                     value = excluded.value,
                     confidence = excluded.confidence,
                     provenance = excluded.provenance,
                     detail_json = excluded.detail_json,
                     updated_utc = excluded.updated_utc""",
                (
                    int(run_id),
                    str(file_id),
                    str(provider),
                    str(status),
                    str(value or ""),
                    str(confidence or ""),
                    str(provenance or ""),
                    json.dumps(detail or {}, sort_keys=True),
                    now,
                ),
            )

    def get_key_research_work_for_files(
        self, file_ids: Sequence[str]
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Latest key-research work per ``(file_id, provider)``, across all runs."""
        ids = [str(f) for f in (file_ids or []) if str(f).strip()]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT w.* FROM key_research_work w
                JOIN (
                    SELECT file_id, provider, MAX(run_id) AS latest_run
                    FROM key_research_work
                    WHERE file_id IN ({placeholders})
                    GROUP BY file_id, provider
                ) latest
                  ON latest.file_id = w.file_id
                 AND latest.provider = w.provider
                 AND latest.latest_run = w.run_id
                """,
                ids,
            ).fetchall()
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for row in rows:
            record = dict(row)
            out[(str(record["file_id"]), str(record["provider"]))] = record
        return out

    def finish_key_research_run(
        self,
        run_id: int,
        *,
        status: str,
        summary: Optional[Dict[str, Any]] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        now = _utc_iso(now_utc)
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE key_research_runs SET status = ?, summary_json = ?, updated_utc = ? WHERE run_id = ?",
                (str(status), json.dumps(summary or {}, sort_keys=True), now, int(run_id)),
            )

    def get_key_research_run(self, run_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            if run_id is None:
                row = conn.execute("SELECT * FROM key_research_runs ORDER BY run_id DESC LIMIT 1").fetchone()
            else:
                row = conn.execute("SELECT * FROM key_research_runs WHERE run_id = ?", (int(run_id),)).fetchone()
            if not row:
                return None
            out = dict(row)
            try:
                out["selection"] = json.loads(out.pop("selection_json", "{}") or "{}")
                out["summary"] = json.loads(out.pop("summary_json", "{}") or "{}")
            except ValueError:
                out["selection"] = {}
                out["summary"] = {}
            return out

    def record_vault_folder_creation(
        self,
        folder_key: str,
        parent_id: str,
        folder_name: str,
        *,
        folder_id: str = "",
        status: str = "planned",
        plan_digest: str = "",
        journal: Optional[Dict[str, Any]] = None,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Record one canonical folder creation so a rerun cannot create it twice."""
        now = _utc_iso(now_utc)
        with self._get_connection() as conn:
            conn.execute(
                """INSERT INTO vault_folder_creations
                   (folder_key, parent_id, folder_name, folder_id, status, plan_digest, journal_json, created_utc, updated_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(folder_key) DO UPDATE SET
                     folder_id = CASE WHEN excluded.folder_id != '' THEN excluded.folder_id ELSE vault_folder_creations.folder_id END,
                     status = excluded.status,
                     plan_digest = excluded.plan_digest,
                     journal_json = excluded.journal_json,
                     updated_utc = excluded.updated_utc""",
                (
                    str(folder_key),
                    str(parent_id),
                    str(folder_name),
                    str(folder_id or ""),
                    str(status),
                    str(plan_digest or ""),
                    json.dumps(journal or {}, sort_keys=True),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM vault_folder_creations WHERE folder_key = ?", (str(folder_key),)
            ).fetchone()
        return dict(row) if row else {}

    def get_vault_folder_creations(self, parent_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            if parent_id:
                rows = conn.execute(
                    "SELECT * FROM vault_folder_creations WHERE parent_id = ? ORDER BY folder_name",
                    (str(parent_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM vault_folder_creations ORDER BY parent_id, folder_name"
                ).fetchall()
        return [dict(r) for r in rows]

    def _migrate_v2_to_v3(self) -> None:
        conn = self._get_connection(isolation_level=None)
        try:
            # A separate reader can take the online backup while this connection
            # holds the reserved writer lock, including when WAL is active.
            conn.execute("PRAGMA busy_timeout = 0")
            conn.execute("BEGIN IMMEDIATE")
            backup = self.create_verified_backup("pre_v203_migration")
            self._ensure_auxiliary_tables(conn)
            self._ensure_v3_tables(conn)
            self._seed_source_membership(conn)
            conn.execute(
                "INSERT INTO schema_migrations VALUES (?, ?, ?, ?)",
                (SCHEMA_VERSION, _utc_iso(), backup.name, "multi-root inventory and processing"),
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except (Exception, KeyboardInterrupt) as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise DatabaseMigrationError(f"Schema v3 migration aborted: {exc}") from exc
        finally:
            conn.close()

    def _init_or_migrate(self) -> None:
        """Initialize fresh v2 database or transactionally migrate v2.0.0 database after backup."""
        current_ver = self.get_schema_version()
        if current_ver > SCHEMA_VERSION:
            raise DatabaseMigrationError("Database schema is newer than this MusicVault build.")
        if current_ver == SCHEMA_VERSION:
            self._ensure_additive_v3_extensions()
            return
        if current_ver == 3:
            self._migrate_v3_to_v4()
            return
        if current_ver == 2:
            # The v2 -> v3 migration creates every later additive table as it goes, so this ends at
            # the current schema version with the v4 tables present.
            self._migrate_v2_to_v3()
            return

        if current_ver == 0:
            self._create_fresh_v2_schema()
            try:
                os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            return

        # Existing legacy v1 (v2.0.0) database -> create verified online backup BEFORE touching DB!
        self._migrate_v1_to_v3()

    def _ensure_additive_v3_extensions(self) -> None:
        """Idempotently ensure additive v3 tables exist on initialized v3 databases without touching read-only DBs."""
        try:
            with self._get_connection() as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                needed = not {
                    "manual_field_locks",
                    "key_research_runs",
                    "key_research_work",
                    "vault_folder_creations",
                    "hdrr_artists",
                    "hdrr_tracks",
                    "hdrr_artist_tracks",
                    "hdrr_negative_lookups",
                    "artist_rules",
                    "artist_rule_suggestions",
                    "artist_rules_audit",
                    "candidate_provenance",
                    "replay_runs",
                    "replay_work",
                    "acoustic_analyses",
                    "validation_runs",
                    "validation_work",
                } <= tables
                if not needed and "process_work" in tables:
                    pw_c = {r["name"] for r in conn.execute("PRAGMA table_info(process_work)").fetchall()}
                    needed = "acoustic_done" not in pw_c
                if not needed and "acoustic_analyses" in tables:
                    aa_c = {r["name"] for r in conn.execute("PRAGMA table_info(acoustic_analyses)").fetchall()}
                    needed = not {"analyzer_version", "range_requests", "hydration_bytes", "embedded_bpm_ref", "embedded_key_ref", "bpm_disagreement", "key_disagreement"} <= aa_c
                if needed:
                    with conn:
                        self._ensure_v3_tables(conn)
        except sqlite3.OperationalError:
            pass

    def _create_fresh_v2_schema(self) -> None:
        now = _utc_iso()
        extra_track_cols = ",\n                ".join(f"{col} {ddl}" for col, ddl in _TRACKS_V2_COLUMNS)
        extra_cand_cols = ",\n                ".join(f"{col} {ddl}" for col, ddl in _CANDIDATES_V2_COLUMNS)
        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(f"""
            CREATE TABLE IF NOT EXISTS tracks (
                file_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                size INTEGER DEFAULT 0,
                md5 TEXT DEFAULT '',
                modified_time TEXT DEFAULT '',
                parent_id TEXT DEFAULT '',
                artist TEXT DEFAULT '',
                title TEXT DEFAULT '',
                duration REAL DEFAULT 0.0,
                isrc TEXT DEFAULT '',
                embedded_bpm TEXT DEFAULT '',
                embedded_key TEXT DEFAULT '',
                embedded_genre TEXT DEFAULT '',
                identity_origin TEXT DEFAULT 'embedded',
                version TEXT DEFAULT '',
                last_scanned_utc TEXT DEFAULT '',
                {extra_track_cols}
            )
            """)
            conn.execute(f"""
            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                title TEXT DEFAULT '',
                artists_json TEXT DEFAULT '[]',
                duration REAL,
                isrc TEXT,
                bpm REAL,
                key TEXT,
                genre_json TEXT DEFAULT '[]',
                labels_json TEXT DEFAULT '[]',
                url TEXT,
                verification TEXT DEFAULT 'Text only',
                created_utc TEXT NOT NULL,
                {extra_cand_cols},
                FOREIGN KEY (file_id) REFERENCES tracks(file_id)
            )
            """)
            self._ensure_auxiliary_tables(conn)
            self._ensure_v3_tables(conn)
            conn.execute(
                "INSERT OR REPLACE INTO schema_migrations (version, applied_utc, backup_path, notes) VALUES (?, ?, ?, ?)",
                (SCHEMA_VERSION, now, "", "initial_v3_schema"),
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _ensure_auxiliary_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS field_decisions (
            file_id TEXT NOT NULL,
            field_name TEXT NOT NULL,
            value TEXT DEFAULT '',
            level TEXT DEFAULT 'LOW',
            state TEXT DEFAULT 'REVIEW',
            reason TEXT DEFAULT '',
            updated_utc TEXT NOT NULL,
            PRIMARY KEY (file_id, field_name),
            FOREIGN KEY (file_id) REFERENCES tracks(file_id)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS provider_cache (
            provider TEXT NOT NULL,
            cache_key TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            ttl_seconds INTEGER DEFAULT 86400,
            PRIMARY KEY (provider, cache_key)
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS rollback_manifests (
            manifest_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            manifest_json TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            file_id TEXT,
            details_json TEXT NOT NULL,
            created_utc TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_utc TEXT NOT NULL,
            backup_path TEXT DEFAULT '',
            notes TEXT DEFAULT ''
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS scan_runs (
            scan_id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_folder_id TEXT NOT NULL,
            started_utc TEXT NOT NULL,
            completed_utc TEXT DEFAULT '',
            status TEXT NOT NULL,
            seen_count INTEGER DEFAULT 0,
            error_text TEXT DEFAULT ''
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS metadata_conflicts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            field_name TEXT NOT NULL,
            existing_value TEXT DEFAULT '',
            incoming_value TEXT DEFAULT '',
            existing_source TEXT DEFAULT '',
            incoming_source TEXT DEFAULT '',
            version TEXT DEFAULT '',
            created_utc TEXT NOT NULL,
            resolved INTEGER DEFAULT 0
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS evidence_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            old_version TEXT DEFAULT '',
            archived_utc TEXT NOT NULL,
            reason TEXT NOT NULL,
            track_snapshot_json TEXT NOT NULL,
            candidates_json TEXT NOT NULL
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS provider_operational_state (
            provider TEXT PRIMARY KEY,
            cooldown_until_utc TEXT DEFAULT '',
            last_request_utc TEXT DEFAULT '',
            last_status TEXT DEFAULT '',
            last_http_status INTEGER,
            error_kind TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            cred_fingerprint TEXT DEFAULT '',
            updated_utc TEXT NOT NULL
        )
        """)
        existing_pos_cols = {r["name"] for r in conn.execute("PRAGMA table_info(provider_operational_state)").fetchall()}
        if existing_pos_cols and "cred_fingerprint" not in existing_pos_cols:
            conn.execute("ALTER TABLE provider_operational_state ADD COLUMN cred_fingerprint TEXT DEFAULT ''")
        # Idempotently ensure v2.0.2 additive columns exist on already-migrated v2 databases
        existing_t_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracks)").fetchall()}
        if existing_t_cols:
            for col_name, col_ddl in (
                ("research_incomplete", "INTEGER DEFAULT 0"),
                ("research_deferrals", "INTEGER DEFAULT 0"),
            ):
                if col_name not in existing_t_cols:
                    conn.execute(f"ALTER TABLE tracks ADD COLUMN {col_name} {col_ddl}")
        existing_c_cols = {r["name"] for r in conn.execute("PRAGMA table_info(candidates)").fetchall()}
        if existing_c_cols and "updated_utc" not in existing_c_cols:
            conn.execute("ALTER TABLE candidates ADD COLUMN updated_utc TEXT DEFAULT ''")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_candidates_file ON candidates(file_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_live_hydration ON tracks(is_live_source, quarantined, hydration_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_live_research ON tracks(is_live_source, quarantined, research_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conflicts_file ON metadata_conflicts(file_id)")

    def _migrate_v1_to_v3(self) -> None:
        """Migrate the legacy v2.0.0 database with all schema steps in one transaction."""
        now = _utc_iso()
        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 0")
            conn.execute("BEGIN IMMEDIATE")
            backup_path = self.create_verified_backup(label="pre_v201_migration")

            existing_track_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            for col, ddl in _TRACKS_V2_COLUMNS:
                if col not in existing_track_cols:
                    conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} {ddl}")

            existing_cand_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(candidates)").fetchall()
            }
            for col, ddl in _CANDIDATES_V2_COLUMNS:
                if col not in existing_cand_cols:
                    conn.execute(f"ALTER TABLE candidates ADD COLUMN {col} {ddl}")

            self._ensure_auxiliary_tables(conn)

            # 1. Quarantine blank/invalid file_ids without deleting rows
            conn.execute("""
            UPDATE tracks
            SET record_origin = 'invalid',
                is_live_source = 0,
                quarantined = 1,
                quarantine_reason = 'blank_file_id',
                hydration_status = 'permanent_unsupported',
                research_status = 'permanent_unsupported'
            WHERE TRIM(COALESCE(file_id, '')) = ''
            """)

            # 2. Quarantine legacy checkpoint-only rows (blank parent_id and zero size from import_json_checkpoint)
            conn.execute("""
            UPDATE tracks
            SET record_origin = 'checkpoint_import',
                is_live_source = 0,
                quarantined = 1,
                quarantine_reason = 'legacy_checkpoint_unconfirmed_live'
            WHERE TRIM(COALESCE(file_id, '')) != ''
              AND TRIM(COALESCE(parent_id, '')) = ''
              AND COALESCE(size, 0) = 0
            """)

            # 3. Mark rows observed with non-empty parent_id from v2.0.0 scan as live_scan
            conn.execute("""
            UPDATE tracks
            SET record_origin = 'live_scan',
                observed_parent_id = parent_id,
                configured_source_id = CASE
                    WHEN COALESCE(configured_source_id, '') = '' THEN parent_id
                    ELSE configured_source_id
                END,
                is_live_source = 1,
                quarantined = 0,
                quarantine_reason = ''
            WHERE TRIM(COALESCE(file_id, '')) != ''
              AND TRIM(COALESCE(parent_id, '')) != ''
            """)

            # 4. Remaining non-empty IDs with size > 0 but blank parent: keep unquarantined non-live until scan confirms
            conn.execute("""
            UPDATE tracks
            SET record_origin = CASE WHEN record_origin = 'unknown' THEN 'legacy_cached' ELSE record_origin END
            WHERE TRIM(COALESCE(file_id, '')) != ''
              AND record_origin = 'unknown'
            """)

            # 5. Backfill raw_* fields and hydration/identity status
            conn.execute("""
            UPDATE tracks
            SET raw_artist = CASE WHEN raw_artist = '' THEN COALESCE(artist, '') ELSE raw_artist END,
                raw_title = CASE WHEN raw_title = '' THEN COALESCE(title, '') ELSE raw_title END,
                raw_bpm = CASE WHEN raw_bpm = '' THEN COALESCE(embedded_bpm, '') ELSE raw_bpm END,
                raw_key = CASE WHEN raw_key = '' THEN COALESCE(embedded_key, '') ELSE raw_key END,
                raw_genre = CASE WHEN raw_genre = '' THEN COALESCE(embedded_genre, '') ELSE raw_genre END,
                raw_isrc = CASE WHEN raw_isrc = '' THEN COALESCE(isrc, '') ELSE raw_isrc END
            """)

            conn.execute("""
            UPDATE tracks
            SET hydration_status = 'success',
                hydration_version = COALESCE(version, ''),
                hydration_method = 'legacy_embedded',
                identity_confidence = 'verified_embedded'
            WHERE quarantined = 0
              AND TRIM(COALESCE(artist, '')) != ''
              AND TRIM(COALESCE(title, '')) != ''
              AND COALESCE(identity_origin, 'embedded') = 'embedded'
            """)

            # Checkpoint-imported rows also get accurate metadata status preserved while quarantined from routing
            conn.execute("""
            UPDATE tracks
            SET hydration_status = CASE
                    WHEN TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '' AND COALESCE(identity_origin, 'embedded') = 'embedded'
                    THEN 'success'
                    WHEN TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != ''
                    THEN 'partial'
                    ELSE 'pending'
                END,
                hydration_version = CASE
                    WHEN TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != ''
                    THEN COALESCE(version, '')
                    ELSE ''
                END,
                identity_confidence = CASE
                    WHEN TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '' AND COALESCE(identity_origin, 'embedded') = 'embedded'
                    THEN 'verified_embedded'
                    WHEN TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != ''
                    THEN 'filename_parsed'
                    ELSE 'unresolved'
                END
            WHERE record_origin = 'checkpoint_import'
            """)

            conn.execute("""
            UPDATE tracks
            SET hydration_status = 'partial',
                hydration_version = COALESCE(version, ''),
                hydration_method = 'legacy_filename_fallback',
                identity_confidence = 'filename_parsed'
            WHERE quarantined = 0
              AND TRIM(COALESCE(artist, '')) != ''
              AND TRIM(COALESCE(title, '')) != ''
              AND COALESCE(identity_origin, '') != 'embedded'
            """)

            conn.execute("""
            UPDATE tracks
            SET hydration_status = 'pending',
                identity_confidence = 'unresolved'
            WHERE TRIM(COALESCE(file_id, '')) != ''
              AND (TRIM(COALESCE(artist, '')) = '' OR TRIM(COALESCE(title, '')) = '')
              AND hydration_status != 'permanent_unsupported'
            """)

            self._ensure_v3_tables(conn)
            self._seed_source_membership(conn)

            # 6. Backfill candidate content_version and track research_status
            conn.execute("""
            UPDATE candidates
            SET content_version = COALESCE(
                (SELECT t.version FROM tracks t WHERE t.file_id = candidates.file_id),
                ''
            )
            WHERE COALESCE(content_version, '') = ''
            """)

            conn.execute("""
            UPDATE tracks
            SET research_status = 'success',
                research_version = COALESCE(version, '')
            WHERE EXISTS (
                SELECT 1 FROM candidates c WHERE c.file_id = tracks.file_id AND COALESCE(c.is_stale, 0) = 0
            )
            """)

            conn.execute(
                "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                (
                    "SCHEMA_MIGRATION",
                    None,
                    json.dumps({"from_version": 1, "to_version": SCHEMA_VERSION, "backup_file": backup_path.name}),
                    now,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_migrations (version, applied_utc, backup_path, notes) VALUES (?, ?, ?, ?)",
                (SCHEMA_VERSION, now, backup_path.name, "migrated_from_v2_0_0"),
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise DatabaseMigrationError(f"Migration to schema v{SCHEMA_VERSION} failed and rolled back: {exc}") from exc
        finally:
            conn.close()

    # --- Row Deserialization ---

    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> Track:
        keys = set(row.keys())
        meta = TrackMetadata(
            version=row["version"] or "",
            artist=row["artist"] or "",
            title=row["title"] or "",
            duration=float(row["duration"] or 0.0),
            isrc=row["isrc"] or "",
            embedded_bpm=row["embedded_bpm"] or "",
            embedded_key=row["embedded_key"] or "",
            embedded_genre=row["embedded_genre"] or "",
            identity_origin=row["identity_origin"] or "embedded",
            raw_artist=row["raw_artist"] if "raw_artist" in keys else "",
            raw_title=row["raw_title"] if "raw_title" in keys else "",
            raw_bpm=row["raw_bpm"] if "raw_bpm" in keys else "",
            raw_key=row["raw_key"] if "raw_key" in keys else "",
            raw_genre=row["raw_genre"] if "raw_genre" in keys else "",
            raw_isrc=row["raw_isrc"] if "raw_isrc" in keys else "",
            identity_confidence=row["identity_confidence"] if "identity_confidence" in keys else "",
            sheet_artist=row["sheet_artist"] if "sheet_artist" in keys else "",
            sheet_title=row["sheet_title"] if "sheet_title" in keys else "",
            filename_artist_hint=row["filename_artist_hint"] if "filename_artist_hint" in keys else "",
            filename_title_hint=row["filename_title_hint"] if "filename_title_hint" in keys else "",
            filename_remixer_hint=row["filename_remixer_hint"] if "filename_remixer_hint" in keys else "",
            audio_format=row["audio_format"] if "audio_format" in keys else "",
        )
        return Track(
            file_id=row["file_id"],
            name=row["name"] or "",
            size=int(row["size"] or 0),
            md5=row["md5"] or "",
            modified_time=row["modified_time"] or "",
            parent_id=row["parent_id"] or "",
            metadata=meta,
            mime_type=row["mime_type"] if "mime_type" in keys else "",
            record_origin=row["record_origin"] if "record_origin" in keys else "unknown",
            is_live_source=bool(row["is_live_source"]) if "is_live_source" in keys else False,
            quarantined=bool(row["quarantined"]) if "quarantined" in keys else False,
            quarantine_reason=row["quarantine_reason"] if "quarantine_reason" in keys else "",
            configured_source_id=row["configured_source_id"] if "configured_source_id" in keys else "",
            observed_parent_id=row["observed_parent_id"] if "observed_parent_id" in keys else "",
            scan_generation=int(row["scan_generation"] or 0) if "scan_generation" in keys else 0,
            content_stale=bool(row["content_stale"]) if "content_stale" in keys else False,
            hydration_status=row["hydration_status"] if "hydration_status" in keys else "pending",
            hydration_version=row["hydration_version"] if "hydration_version" in keys else "",
            hydration_method=row["hydration_method"] if "hydration_method" in keys else "",
            hydration_error=row["hydration_error"] if "hydration_error" in keys else "",
            hydration_bytes=int(row["hydration_bytes"] or 0) if "hydration_bytes" in keys else 0,
            hydration_attempts=int(row["hydration_attempts"] or 0) if "hydration_attempts" in keys else 0,
            last_hydrated_utc=row["last_hydrated_utc"] if "last_hydrated_utc" in keys else "",
            next_hydrate_retry_utc=row["next_hydrate_retry_utc"] if "next_hydrate_retry_utc" in keys else "",
            research_status=row["research_status"] if "research_status" in keys else "pending",
            research_version=row["research_version"] if "research_version" in keys else "",
            research_attempts=int(row["research_attempts"] or 0) if "research_attempts" in keys else 0,
            research_last_utc=row["research_last_utc"] if "research_last_utc" in keys else "",
            research_next_retry_utc=row["research_next_retry_utc"] if "research_next_retry_utc" in keys else "",
            research_error=row["research_error"] if "research_error" in keys else "",
            provider_calls_json=row["provider_calls_json"] if "provider_calls_json" in keys else "{}",
            research_incomplete=bool(row["research_incomplete"]) if "research_incomplete" in keys else False,
            research_deferrals=int(row["research_deferrals"] or 0) if "research_deferrals" in keys else 0,
        )

    # --- Conflict & Evidence Archival Helpers ---

    def _record_conflict_conn(
        self,
        conn: sqlite3.Connection,
        file_id: str,
        field_name: str,
        existing_value: Any,
        incoming_value: Any,
        existing_source: str,
        incoming_source: str,
        version: str,
    ) -> None:
        ex_str = str(existing_value or "").strip()
        in_str = str(incoming_value or "").strip()
        if not ex_str or not in_str or ex_str == in_str:
            return
        conn.execute(
            """
            INSERT INTO metadata_conflicts (
                file_id, field_name, existing_value, incoming_value,
                existing_source, incoming_source, version, created_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (file_id, field_name, ex_str, in_str, existing_source, incoming_source, version, _utc_iso()),
        )

    def record_conflict(
        self,
        file_id: str,
        field_name: str,
        existing_value: Any,
        incoming_value: Any,
        existing_source: str,
        incoming_source: str,
        version: str = "",
    ) -> None:
        with self._get_connection() as conn:
            self._record_conflict_conn(
                conn, file_id, field_name, existing_value, incoming_value,
                existing_source, incoming_source, version
            )

    def get_conflicts(self, file_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            if file_id:
                rows = conn.execute(
                    "SELECT * FROM metadata_conflicts WHERE file_id = ? ORDER BY id ASC", (file_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM metadata_conflicts ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def _archive_stale_version_conn(
        self, conn: sqlite3.Connection, existing_row: sqlite3.Row, reason: str
    ) -> None:
        fid = existing_row["file_id"]
        old_ver = existing_row["version"] or ""
        cands = [
            dict(r)
            for r in self._select_candidate_rows_conn(conn, fid, include_stale=False)
        ]
        f_decs = [
            dict(r)
            for r in conn.execute("SELECT * FROM field_decisions WHERE file_id = ?", (fid,)).fetchall()
        ]
        snap = dict(existing_row)
        if f_decs:
            snap["_archived_field_decisions"] = f_decs
        conn.execute(
            """
            INSERT INTO evidence_history (
                file_id, old_version, archived_utc, reason, track_snapshot_json, candidates_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (fid, old_ver, _utc_iso(), reason, json.dumps(snap), json.dumps(cands)),
        )
        conn.execute("UPDATE candidates SET is_stale = 1 WHERE file_id = ?", (fid,))
        conn.execute("DELETE FROM field_decisions WHERE file_id = ? AND state != 'USER_LOCKED'", (fid,))

    # --- Checkpoints & Safe Track Persistence ---

    def save_track(self, track: Track) -> None:
        """
        Safely upsert a track record without overwriting existing non-blank metadata with blank values.
        Conflicts between two non-blank values on the same version are logged for review.
        """
        fid = str(track.file_id or "").strip()
        if not fid:
            return

        now = _utc_iso()
        with self._get_connection() as conn:
            existing = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (fid,)).fetchone()
            meta = track.metadata
            in_ver = meta.version or track.md5 or track.modified_time or ""

            if existing is None:
                has_identity = bool(meta.artist.strip() and meta.title.strip())
                hyd_status = track.hydration_status
                if hyd_status == "pending" and has_identity:
                    hyd_status = "success" if meta.identity_origin == "embedded" else "partial"
                id_conf = meta.identity_confidence
                if not id_conf:
                    if has_identity and meta.identity_origin == "embedded":
                        id_conf = "verified_embedded"
                    elif has_identity:
                        id_conf = "filename_parsed"
                    else:
                        id_conf = "unresolved"

                conn.execute(
                    """
                    INSERT INTO tracks (
                        file_id, name, size, md5, modified_time, parent_id,
                        artist, title, duration, isrc, embedded_bpm, embedded_key,
                        embedded_genre, identity_origin, version, last_scanned_utc,
                        mime_type, record_origin, is_live_source, quarantined, quarantine_reason,
                        configured_source_id, observed_parent_id, scan_generation, content_stale,
                        raw_artist, raw_title, raw_bpm, raw_key, raw_genre, raw_isrc,
                        identity_confidence, sheet_artist, sheet_title,
                        filename_artist_hint, filename_title_hint, filename_remixer_hint, audio_format,
                        hydration_status, hydration_version, hydration_method, hydration_error,
                        hydration_bytes, hydration_attempts, last_hydrated_utc, next_hydrate_retry_utc,
                        research_status, research_version, research_attempts, research_last_utc,
                        research_next_retry_utc, research_error, provider_calls_json,
                        research_incomplete, research_deferrals
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?
                    )
                    """,
                    (
                        fid, track.name, track.size, track.md5, track.modified_time, track.parent_id,
                        meta.artist, meta.title, meta.duration, meta.isrc, meta.embedded_bpm, meta.embedded_key,
                        meta.embedded_genre, meta.identity_origin, in_ver, now,
                        track.mime_type, track.record_origin, int(track.is_live_source), int(track.quarantined),
                        track.quarantine_reason, track.configured_source_id,
                        track.observed_parent_id or track.parent_id, track.scan_generation, int(track.content_stale),
                        meta.raw_artist or meta.artist, meta.raw_title or meta.title,
                        meta.raw_bpm or meta.embedded_bpm, meta.raw_key or meta.embedded_key,
                        meta.raw_genre or meta.embedded_genre, meta.raw_isrc or meta.isrc,
                        id_conf, meta.sheet_artist, meta.sheet_title,
                        meta.filename_artist_hint, meta.filename_title_hint, meta.filename_remixer_hint, meta.audio_format,
                        hyd_status, track.hydration_version or (in_ver if has_identity else ""),
                        track.hydration_method, track.hydration_error,
                        track.hydration_bytes, track.hydration_attempts, track.last_hydrated_utc, track.next_hydrate_retry_utc,
                        track.research_status, track.research_version, track.research_attempts, track.research_last_utc,
                        track.research_next_retry_utc, track.research_error, track.provider_calls_json,
                        int(track.research_incomplete), int(track.research_deferrals),
                    ),
                )
                return

            # Existing record: preserve good non-blank values unless content version changed
            ex_ver = existing["version"] or ""
            version_changed = bool(ex_ver and in_ver and ex_ver != in_ver)
            if version_changed:
                self._archive_stale_version_conn(conn, existing, reason="save_track_version_changed")

            def _pick_str(field_col: str, new_val: str, allow_replace_on_new_ver: bool = True) -> str:
                old_val = str(existing[field_col] or "")
                new_clean = str(new_val or "")
                if version_changed and allow_replace_on_new_ver:
                    return new_clean
                if not new_clean:
                    return old_val
                if not old_val:
                    return new_clean
                if old_val != new_clean:
                    # Allow upgrading from filename fallback/hint to embedded without losing conflict audit
                    old_origin = existing["identity_origin"] or ""
                    new_origin = meta.identity_origin or ""
                    self._record_conflict_conn(
                        conn, fid, field_col, old_val, new_clean, old_origin, new_origin, in_ver or ex_ver
                    )
                    if new_origin == "embedded" and old_origin != "embedded":
                        return new_clean
                    return old_val
                return old_val

            merged_name = track.name if (track.name and ( _has_audio_extension(track.name) or not existing["name"] )) else existing["name"]
            merged_size = track.size if track.size > 0 else int(existing["size"] or 0)
            merged_md5 = track.md5 or existing["md5"] or ""
            merged_mod = track.modified_time or existing["modified_time"] or ""
            merged_parent = track.parent_id or existing["parent_id"] or ""

            merged_artist = _pick_str("artist", meta.artist)
            merged_title = _pick_str("title", meta.title)
            merged_dur = (
                meta.duration
                if (version_changed or (meta.duration > 0 and float(existing["duration"] or 0.0) <= 0))
                else (float(existing["duration"] or 0.0) or meta.duration)
            )
            merged_isrc = _pick_str("isrc", meta.isrc)
            merged_bpm = _pick_str("embedded_bpm", meta.embedded_bpm)
            merged_key = _pick_str("embedded_key", meta.embedded_key)
            merged_genre = _pick_str("embedded_genre", meta.embedded_genre)

            merged_origin = meta.identity_origin
            if not version_changed and existing["identity_origin"] == "embedded" and merged_origin != "embedded":
                merged_origin = "embedded"

            conn.execute(
                """
                UPDATE tracks SET
                    name = ?,
                    size = ?,
                    md5 = ?,
                    modified_time = ?,
                    parent_id = ?,
                    artist = ?,
                    title = ?,
                    duration = ?,
                    isrc = ?,
                    embedded_bpm = ?,
                    embedded_key = ?,
                    embedded_genre = ?,
                    identity_origin = ?,
                    version = ?,
                    last_scanned_utc = ?,
                    mime_type = ?,
                    raw_artist = ?,
                    raw_title = ?,
                    raw_bpm = ?,
                    raw_key = ?,
                    raw_genre = ?,
                    raw_isrc = ?,
                    identity_confidence = ?,
                    sheet_artist = ?,
                    sheet_title = ?,
                    filename_artist_hint = ?,
                    filename_title_hint = ?,
                    filename_remixer_hint = ?,
                    audio_format = ?,
                    hydration_status = ?,
                    hydration_version = ?,
                    hydration_method = ?,
                    hydration_error = ?,
                    hydration_bytes = ?,
                    hydration_attempts = ?,
                    last_hydrated_utc = ?,
                    next_hydrate_retry_utc = ?,
                    content_stale = ?
                WHERE file_id = ?
                """,
                (
                    merged_name,
                    merged_size,
                    merged_md5,
                    merged_mod,
                    merged_parent,
                    merged_artist,
                    merged_title,
                    merged_dur,
                    merged_isrc,
                    merged_bpm,
                    merged_key,
                    merged_genre,
                    merged_origin,
                    in_ver or ex_ver,
                    now,
                    track.mime_type or existing["mime_type"] or "",
                    meta.raw_artist or existing["raw_artist"] or merged_artist,
                    meta.raw_title or existing["raw_title"] or merged_title,
                    meta.raw_bpm or existing["raw_bpm"] or merged_bpm,
                    meta.raw_key or existing["raw_key"] or merged_key,
                    meta.raw_genre or existing["raw_genre"] or merged_genre,
                    meta.raw_isrc or existing["raw_isrc"] or merged_isrc,
                    meta.identity_confidence or existing["identity_confidence"] or "",
                    meta.sheet_artist or existing["sheet_artist"] or "",
                    meta.sheet_title or existing["sheet_title"] or "",
                    meta.filename_artist_hint or existing["filename_artist_hint"] or "",
                    meta.filename_title_hint or existing["filename_title_hint"] or "",
                    meta.filename_remixer_hint or existing["filename_remixer_hint"] or "",
                    meta.audio_format or existing["audio_format"] or "",
                    track.hydration_status if track.hydration_status != "pending" or version_changed else existing["hydration_status"],
                    track.hydration_version or existing["hydration_version"] or "",
                    track.hydration_method or existing["hydration_method"] or "",
                    track.hydration_error,
                    track.hydration_bytes if track.hydration_bytes > 0 else int(existing["hydration_bytes"] or 0),
                    track.hydration_attempts if track.hydration_attempts > 0 else int(existing["hydration_attempts"] or 0),
                    track.last_hydrated_utc or existing["last_hydrated_utc"] or "",
                    track.next_hydrate_retry_utc,
                    int(track.content_stale if not version_changed else True),
                    fid,
                ),
            )

    # --- Scan Generation & Live Inventory Reconciliation ---

    def begin_scan_run(self, source_folder_id: str) -> int:
        """Start a tracked inventory scan pass. Membership is finalized only on completion."""
        now = _utc_iso()
        with self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO scan_runs (source_folder_id, started_utc, status, seen_count) VALUES (?, ?, 'in_progress', 0)",
                (source_folder_id, now),
            )
            return int(cur.lastrowid)

    def reconcile_scanned_file(
        self, scan_id: int, source_folder_id: str, item: Dict[str, Any],
        connection: Optional[sqlite3.Connection] = None,
    ) -> str:
        """
        Reconcile a Drive file item by exact file_id without touching tags on unchanged files,
        repairing incomplete unchanged records, and archiving stale evidence on version change.
        """
        fid = str(item.get("id") or "").strip()
        now = _utc_iso()
        if not fid:
            with (nullcontext(connection) if connection is not None else self._get_connection()) as conn:
                conn.execute(
                    "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                    ("SCAN_BLANK_FILE_ID", None, json.dumps({"name": item.get("name", "")}), now),
                )
            return "skipped_blank_id"

        name = str(item.get("name") or "")
        size = int(item.get("size") or 0)
        md5 = str(item.get("md5Checksum") or "")
        mod = str(item.get("modifiedTime") or "")
        mime = str(item.get("mimeType") or "")
        parents = item.get("parents") or []
        parent = str(item.get("scanned_parent") or (parents[0] if parents else "") or "")
        new_ver = md5 or mod

        with (nullcontext(connection) if connection is not None else self._get_connection()) as conn:
            existing = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (fid,)).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO tracks (
                        file_id, name, size, md5, modified_time, parent_id,
                        version, last_scanned_utc, mime_type,
                        record_origin, is_live_source, quarantined, quarantine_reason,
                        configured_source_id, observed_parent_id, scan_generation,
                        content_stale, identity_origin, identity_confidence,
                        hydration_status, research_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'live_scan', 1, 0, '', ?, ?, ?, 0, 'unresolved', 'unresolved', 'pending', 'pending')
                    """,
                    (fid, name, size, md5, mod, parent, new_ver, now, mime, source_folder_id, parent, scan_id),
                )
                return "inserted"

            if int(existing["scan_generation"] or 0) == scan_id:
                conn.execute(
                    "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                    ("SCAN_DUPLICATE_FILE_ID", fid, json.dumps({"parent": parent}), now),
                )
                return "duplicate_in_scan"

            old_origin = existing["record_origin"] or "unknown"
            new_origin = (
                "live_and_checkpoint"
                if old_origin in ("checkpoint_import", "live_and_checkpoint")
                else "live_scan"
            )
            old_ver = existing["version"] or ""
            version_changed = bool(old_ver and new_ver and old_ver != new_ver)

            if version_changed:
                self._archive_stale_version_conn(conn, existing, reason="scan_content_version_changed")
                conn.execute(
                    """
                    UPDATE tracks SET
                        name = ?, size = ?, md5 = ?, modified_time = ?, parent_id = ?,
                        mime_type = ?, version = ?, last_scanned_utc = ?,
                        record_origin = ?, is_live_source = 1, quarantined = 0, quarantine_reason = '',
                        configured_source_id = ?, observed_parent_id = ?, scan_generation = ?,
                        content_stale = 1,
                        artist = '', title = '', duration = 0.0, isrc = '',
                        embedded_bpm = '', embedded_key = '', embedded_genre = '',
                        raw_artist = '', raw_title = '', raw_bpm = '', raw_key = '', raw_genre = '', raw_isrc = '',
                        identity_origin = 'unresolved', identity_confidence = 'unresolved',
                        hydration_status = 'pending', hydration_version = '', hydration_method = '', hydration_error = '',
                        research_status = 'pending', research_version = '', research_error = '',
                        research_attempts = 0, research_incomplete = 0, research_deferrals = 0, research_next_retry_utc = ''
                    WHERE file_id = ?
                    """,
                    (name, size, md5, mod, parent, mime, new_ver, now, new_origin, source_folder_id, parent, scan_id, fid),
                )
                return "version_changed_stale"

            # Same version: refresh inventory attributes independently of tags and repair incomplete rows
            target_ver = new_ver or old_ver
            has_complete_embedded = bool(
                str(existing["artist"] or "").strip()
                and str(existing["title"] or "").strip()
                and float(existing["duration"] or 0.0) > 0
                and (existing["identity_origin"] or "") == "embedded"
            )
            curr_hyd = existing["hydration_status"] or "pending"
            curr_hyd_ver = existing["hydration_version"] or ""
            curr_method = existing["hydration_method"] or ""
            already_stream_inspected = (
                (not target_ver or curr_hyd_ver == target_ver)
                and curr_method.startswith(("embedded_ranged", "embedded_full", "full_download", "preserved_same_version"))
            )
            if has_complete_embedded:
                next_hyd = "success"
                id_conf = existing["identity_confidence"] or "verified_embedded"
            elif curr_hyd == "permanent_unsupported" and (not target_ver or curr_hyd_ver == target_ver):
                next_hyd = "permanent_unsupported"
                id_conf = existing["identity_confidence"] or "unresolved"
            elif curr_hyd in ("partial", "unresolved") and already_stream_inspected:
                # Stream was already inspected at this exact version (e.g. tagless or filename-only WAV) -> do not reset!
                next_hyd = curr_hyd
                id_conf = existing["identity_confidence"] or (
                    "filename_ambiguous" if (existing["artist"] and existing["title"]) else "unresolved"
                )
            else:
                # Schedule hydration repair for unchanged uninspected or legacy fallback-only rows
                next_hyd = "pending" if curr_hyd in ("pending", "partial", "unresolved", "") else curr_hyd
                id_conf = existing["identity_confidence"] or (
                    "filename_parsed" if (existing["artist"] and existing["title"]) else "unresolved"
                )

            conn.execute(
                """
                UPDATE tracks SET
                    name = ?,
                    size = ?,
                    md5 = ?,
                    modified_time = ?,
                    parent_id = ?,
                    mime_type = ?,
                    version = ?,
                    last_scanned_utc = ?,
                    record_origin = ?,
                    is_live_source = 1,
                    quarantined = 0,
                    quarantine_reason = '',
                    configured_source_id = ?,
                    observed_parent_id = ?,
                    scan_generation = ?,
                    hydration_status = ?,
                    hydration_version = CASE WHEN ? = 'success' THEN ? ELSE hydration_version END,
                    identity_confidence = ?
                WHERE file_id = ?
                """,
                (
                    name if name else existing["name"],
                    size if size > 0 else int(existing["size"] or 0),
                    md5 or existing["md5"] or "",
                    mod or existing["modified_time"] or "",
                    parent or existing["parent_id"] or "",
                    mime or existing["mime_type"] or "",
                    new_ver or old_ver,
                    now,
                    new_origin,
                    source_folder_id,
                    parent or existing["observed_parent_id"] or "",
                    scan_id,
                    next_hyd,
                    next_hyd,
                    new_ver or old_ver,
                    id_conf,
                    fid,
                ),
            )
            return (
                "updated_preserved"
                if (has_complete_embedded or (curr_hyd in ("partial", "unresolved") and already_stream_inspected))
                else "updated_needs_hydration"
            )

    def complete_scan_run(
        self, scan_id: int, source_folder_id: str, seen_count: int
    ) -> Dict[str, int]:
        """
        Finalize scan generation transactionally AFTER full inventory walk succeeds.
        Marks previously live records not seen in scan_id as non-live without deleting them,
        and keeps checkpoint-only records quarantined from live routing.
        """
        now = _utc_iso()
        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE scan_runs SET status = 'completed', completed_utc = ?, seen_count = ? WHERE scan_id = ?",
                (now, seen_count, scan_id),
            )

            # Unseen tracks that were previously marked live become non-live (e.g. moved out of source)
            cur_absent = conn.execute(
                """
                UPDATE tracks
                SET is_live_source = 0
                WHERE is_live_source = 1 AND scan_generation != ?
                """,
                (scan_id,),
            )
            newly_absent = cur_absent.rowcount

            # Ensure checkpoint-only records not seen in live source remain quarantined
            conn.execute(
                """
                UPDATE tracks
                SET is_live_source = 0,
                    quarantined = 1,
                    quarantine_reason = CASE
                        WHEN quarantine_reason = '' THEN 'checkpoint_only_not_in_source'
                        ELSE quarantine_reason
                    END
                WHERE record_origin = 'checkpoint_import' AND scan_generation != ?
                """,
                (scan_id,),
            )

            live_cnt = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE is_live_source = 1 AND quarantined = 0"
            ).fetchone()[0]
            quar_cnt = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE quarantined = 1"
            ).fetchone()[0]

            conn.execute("COMMIT")
            return {
                "live_source_tracks": int(live_cnt),
                "newly_absent_tracks": int(newly_absent),
                "quarantined_tracks": int(quar_cnt),
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def abort_scan_run(self, scan_id: int, seen_count: int, reason: str, interrupted: bool = False) -> None:
        """Record interrupted/failed scan WITHOUT marking unseen tracks absent."""
        status = "interrupted" if interrupted else "failed"
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE scan_runs SET status = ?, completed_utc = ?, seen_count = ?, error_text = ? WHERE scan_id = ?",
                (status, _utc_iso(), seen_count, reason[:500], scan_id),
            )

    # --- Hydration & Research State Updates ---

    def update_hydration_result(
        self,
        file_id: str,
        status: str,
        version: str,
        method: str,
        bytes_read: int = 0,
        error_msg: str = "",
        retry_delay_seconds: int = 0,
        metadata: Optional[TrackMetadata] = None,
    ) -> None:
        """Transactionally persist hydration status, provenance, byte usage, and extracted metadata."""
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        next_retry = _utc_iso(now_dt + timedelta(seconds=retry_delay_seconds)) if retry_delay_seconds > 0 else ""

        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (file_id,)).fetchone()
            if existing is None:
                conn.execute("ROLLBACK")
                return

            attempts = int(existing["hydration_attempts"] or 0) + 1
            total_bytes = int(existing["hydration_bytes"] or 0) + max(0, int(bytes_read))

            if metadata is not None:
                # Never overwrite good non-blank values with blank values on same version
                def _merge(col: str, new_v: str, incoming_src: str) -> str:
                    old_v = str(existing[col] or "")
                    new_s = str(new_v or "")
                    if not new_s:
                        return old_v
                    if not old_v:
                        return new_s
                    if old_v != new_s:
                        old_src = existing["identity_origin"] or "existing"
                        self._record_conflict_conn(conn, file_id, col, old_v, new_s, old_src, incoming_src, version)
                        # Embedded tags outrank prior filename hints
                        if incoming_src == "embedded" and old_src != "embedded":
                            return new_s
                        return old_v
                    return old_v

                in_src = metadata.identity_origin or method
                m_artist = _merge("artist", metadata.artist, in_src)
                m_title = _merge("title", metadata.title, in_src)
                m_dur = metadata.duration if metadata.duration > 0 else float(existing["duration"] or 0.0)
                m_isrc = _merge("isrc", metadata.isrc, in_src)
                m_bpm = _merge("embedded_bpm", metadata.embedded_bpm, in_src)
                m_key = _merge("embedded_key", metadata.embedded_key, in_src)
                m_genre = _merge("embedded_genre", metadata.embedded_genre, in_src)
                m_origin = (
                    "embedded"
                    if (in_src == "embedded" or existing["identity_origin"] == "embedded") and (m_artist or m_title)
                    else (metadata.identity_origin or existing["identity_origin"] or "unresolved")
                )
                m_conf = metadata.identity_confidence or existing["identity_confidence"] or "unresolved"

                conn.execute(
                    """
                    UPDATE tracks SET
                        artist = ?, title = ?, duration = ?, isrc = ?,
                        embedded_bpm = ?, embedded_key = ?, embedded_genre = ?,
                        identity_origin = ?, identity_confidence = ?,
                        raw_artist = ?, raw_title = ?, raw_bpm = ?, raw_key = ?, raw_genre = ?, raw_isrc = ?,
                        sheet_artist = ?, sheet_title = ?,
                        filename_artist_hint = ?, filename_title_hint = ?, filename_remixer_hint = ?,
                        audio_format = ?,
                        content_stale = CASE WHEN ? IN ('success', 'partial') THEN 0 ELSE content_stale END,
                        hydration_status = ?, hydration_version = ?, hydration_method = ?,
                        hydration_error = ?, hydration_bytes = ?, hydration_attempts = ?,
                        last_hydrated_utc = ?, next_hydrate_retry_utc = ?
                    WHERE file_id = ?
                    """,
                    (
                        m_artist, m_title, m_dur, m_isrc,
                        m_bpm, m_key, m_genre,
                        m_origin, m_conf,
                        metadata.raw_artist or existing["raw_artist"] or "",
                        metadata.raw_title or existing["raw_title"] or "",
                        metadata.raw_bpm or existing["raw_bpm"] or "",
                        metadata.raw_key or existing["raw_key"] or "",
                        metadata.raw_genre or existing["raw_genre"] or "",
                        metadata.raw_isrc or existing["raw_isrc"] or "",
                        metadata.sheet_artist or existing["sheet_artist"] or "",
                        metadata.sheet_title or existing["sheet_title"] or "",
                        metadata.filename_artist_hint or existing["filename_artist_hint"] or "",
                        metadata.filename_title_hint or existing["filename_title_hint"] or "",
                        metadata.filename_remixer_hint or existing["filename_remixer_hint"] or "",
                        metadata.audio_format or existing["audio_format"] or "",
                        status,
                        status, version, method,
                        error_msg[:500], total_bytes, attempts,
                        now, next_retry,
                        file_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE tracks SET
                        hydration_status = ?, hydration_version = ?, hydration_method = ?,
                        hydration_error = ?, hydration_bytes = ?, hydration_attempts = ?,
                        last_hydrated_utc = ?, next_hydrate_retry_utc = ?
                    WHERE file_id = ?
                    """,
                    (status, version, method, error_msg[:500], total_bytes, attempts, now, next_retry, file_id),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> Candidate:
        keys = set(row.keys())
        return Candidate(
            provider=row["provider"],
            title=row["title"],
            artists=json.loads(row["artists_json"] or "[]"),
            duration=row["duration"],
            isrc=row["isrc"],
            bpm=row["bpm"],
            key=row["key"],
            genre=json.loads(row["genre_json"] or "[]"),
            labels=json.loads(row["labels_json"] or "[]"),
            url=row["url"],
            verification=row["verification"],
            content_version=row["content_version"] if "content_version" in keys else "",
            is_stale=bool(row["is_stale"]) if "is_stale" in keys else False,
            match_confidence=row["match_confidence"] if "match_confidence" in keys else "",
            source_family=row["source_family"] if "source_family" in keys else "",
            created_utc=row["created_utc"] if "created_utc" in keys else "",
            updated_utc=row["updated_utc"] if "updated_utc" in keys else "",
            raw_source_genre=json.loads(row["raw_source_genre_json"] or "[]") if "raw_source_genre_json" in keys else [],
            release_year=int(row["release_year"]) if ("release_year" in keys and row["release_year"] is not None) else None,
            genre_evidence_kind=row["genre_evidence_kind"] if "genre_evidence_kind" in keys else "",
            source_metadata=json.loads(row["source_metadata_json"] or "{}") if "source_metadata_json" in keys else {},
        )

    @staticmethod
    def _select_candidate_rows_conn(
        conn: sqlite3.Connection, file_id: str, include_stale: bool = False
    ) -> List[sqlite3.Row]:
        has_prov = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_provenance'"
        ).fetchone()
        stale_clause = "" if include_stale else "AND COALESCE(c.is_stale, 0) = 0"
        if has_prov:
            return list(
                conn.execute(
                    f"""
                    SELECT c.*, cp.raw_source_genre_json, cp.release_year, cp.genre_evidence_kind, cp.source_metadata_json
                    FROM candidates c
                    LEFT JOIN candidate_provenance cp ON cp.candidate_id = c.id
                    WHERE c.file_id = ? {stale_clause}
                    ORDER BY c.id ASC
                    """,
                    (file_id,),
                ).fetchall()
            )
        return list(
            conn.execute(
                f"SELECT c.* FROM candidates c WHERE c.file_id = ? {stale_clause} ORDER BY c.id ASC",
                (file_id,),
            ).fetchall()
        )

    @staticmethod
    def _upsert_candidate_provenance_conn(
        conn: sqlite3.Connection,
        cand_id: int,
        raw_genres: List[str],
        rel_year: Optional[int],
        ev_kind: str,
        smeta: Dict[str, Any],
    ) -> None:
        if not (raw_genres or rel_year is not None or ev_kind or smeta):
            return
        conn.execute(
            """
            INSERT INTO candidate_provenance(
                candidate_id, raw_source_genre_json, release_year, genre_evidence_kind, source_metadata_json
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(candidate_id) DO UPDATE SET
                raw_source_genre_json=excluded.raw_source_genre_json,
                release_year=COALESCE(excluded.release_year, candidate_provenance.release_year),
                genre_evidence_kind=CASE WHEN excluded.genre_evidence_kind!='' THEN excluded.genre_evidence_kind ELSE candidate_provenance.genre_evidence_kind END,
                source_metadata_json=excluded.source_metadata_json
            """,
            (
                int(cand_id),
                json.dumps(list(dict.fromkeys(raw_genres or []))),
                rel_year,
                ev_kind or "",
                json.dumps(smeta or {}, sort_keys=True),
            ),
        )

    def _merge_candidates_conn(
        self,
        conn: sqlite3.Connection,
        file_id: str,
        current_version: str,
        incoming_candidates: List[Candidate],
        now_iso: str,
    ) -> List[Candidate]:
        """
        Non-destructively merge incoming current-version candidates with stored active candidates:
        1. Marks stored active rows with mismatched non-empty content_version as is_stale=1 (version isolation).
        2. Rejects incoming candidates with mismatched content_version, Identity mismatch, or Version conflict.
        3. Matches by (content_version, canonical_source_family, compatible_recording_edition_key) + URL/ISRC:
           - Preserves all prior candidates from providers that returned empty, failed transiently, or were skipped.
           - Never lets weaker unverified/inferred incoming evidence downgrade or erase stronger prior evidence.
           - Replaces/enriches matching recording entries on equal-or-stronger authoritative refresh while
             preserving original created_utc and setting updated_utc.
        """
        ver_clean = (current_version or "").strip()
        if ver_clean:
            conn.execute(
                """
                UPDATE candidates
                SET is_stale = 1, updated_utc = ?
                WHERE file_id = ?
                  AND COALESCE(is_stale, 0) = 0
                  AND TRIM(COALESCE(content_version, '')) != ''
                  AND content_version != ?
                """,
                (now_iso, file_id, ver_clean),
            )
            # Backfill blank content_version on active same-track rows
            conn.execute(
                """
                UPDATE candidates
                SET content_version = ?
                WHERE file_id = ?
                  AND COALESCE(is_stale, 0) = 0
                  AND TRIM(COALESCE(content_version, '')) = ''
                """,
                (ver_clean, file_id),
            )

        existing_rows = self._select_candidate_rows_conn(conn, file_id, include_stale=False)

        # Build index of active rows in memory so multiple incoming candidates deduplicate cleanly too
        active_entries: List[Dict[str, Any]] = []
        for r in existing_rows:
            c_obj = self._row_to_candidate(r)
            ed_key = _candidate_edition_identity(
                c_obj.provider, c_obj.source_family, c_obj.title, c_obj.artists, c_obj.url
            )
            active_entries.append({"row_id": int(r["id"]), "cand": c_obj, "edition_key": ed_key})

        for inc in incoming_candidates or []:
            inc_ver = (inc.content_version or ver_clean).strip()
            if ver_clean and inc_ver and inc_ver != ver_clean:
                continue
            if (inc.verification or "") in ("Identity mismatch", "Version conflict"):
                continue

            fam = canonical_provider_family(inc.source_family or inc.provider)
            inc_ed_key = _candidate_edition_identity(inc.provider, fam, inc.title, inc.artists, inc.url)
            inc_url = (inc.url or "").strip().lower()
            inc_isrc = norm(inc.isrc) if inc.isrc else ""
            inc_rank = _candidate_verification_rank(inc.verification)

            matched_entry: Optional[Dict[str, Any]] = None
            for entry in active_entries:
                if entry["edition_key"] != inc_ed_key:
                    continue
                ex_c: Candidate = entry["cand"]
                ex_url = (ex_c.url or "").strip().lower()
                ex_isrc = norm(ex_c.isrc) if ex_c.isrc else ""
                # Distinct non-empty URLs for different catalogue recordings stay distinct unless ISRC matches
                if fam != "wikidata" and inc_url and ex_url and inc_url != ex_url:
                    if not (inc_isrc and ex_isrc and inc_isrc == ex_isrc):
                        continue
                matched_entry = entry
                break

            if matched_entry is None:
                cur = conn.execute(
                    """
                    INSERT INTO candidates (
                        file_id, provider, title, artists_json, duration,
                        isrc, bpm, key, genre_json, labels_json, url, verification,
                        created_utc, content_version, is_stale, match_confidence, source_family, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        file_id,
                        inc.provider,
                        inc.title,
                        json.dumps(inc.artists or []),
                        inc.duration,
                        inc.isrc,
                        inc.bpm,
                        inc.key,
                        json.dumps(list(dict.fromkeys(inc.genre or []))),
                        json.dumps(list(dict.fromkeys(inc.labels or []))),
                        inc.url,
                        inc.verification,
                        inc.created_utc or now_iso,
                        inc_ver,
                        inc.match_confidence or "",
                        fam,
                        now_iso,
                    ),
                )
                new_cid = int(cur.lastrowid)
                self._upsert_candidate_provenance_conn(
                    conn,
                    new_cid,
                    list(inc.raw_source_genre or []),
                    inc.release_year,
                    inc.genre_evidence_kind or "",
                    dict(inc.source_metadata or {}),
                )
                stored_c = Candidate(
                    provider=inc.provider,
                    title=inc.title,
                    artists=list(inc.artists or []),
                    duration=inc.duration,
                    isrc=inc.isrc,
                    bpm=inc.bpm,
                    key=inc.key,
                    genre=list(dict.fromkeys(inc.genre or [])),
                    labels=list(dict.fromkeys(inc.labels or [])),
                    url=inc.url,
                    verification=inc.verification,
                    content_version=inc_ver,
                    is_stale=False,
                    match_confidence=inc.match_confidence or "",
                    source_family=fam,
                    created_utc=inc.created_utc or now_iso,
                    updated_utc=now_iso,
                    raw_source_genre=list(dict.fromkeys(inc.raw_source_genre or [])),
                    release_year=inc.release_year,
                    genre_evidence_kind=inc.genre_evidence_kind or "",
                    source_metadata=dict(inc.source_metadata or {}),
                )
                active_entries.append({"row_id": new_cid, "cand": stored_c, "edition_key": inc_ed_key})
                continue

            # Merge onto matched existing candidate without downgrading verification or erasing fields
            ex_c = matched_entry["cand"]
            ex_rank = _candidate_verification_rank(ex_c.verification)

            if inc_rank < ex_rank:
                # Incoming is weaker than stored evidence: preserve stronger verification & all populated fields;
                # only backfill completely missing supplementary fields if incoming is catalogue-matched (rank >= 2).
                if inc_rank >= 2:
                    merged_bpm = ex_c.bpm if ex_c.bpm is not None else inc.bpm
                    merged_key = ex_c.key or inc.key
                    merged_isrc = ex_c.isrc or inc.isrc
                    merged_url = ex_c.url or inc.url
                    merged_genres = list(ex_c.genre) if ex_c.genre else list(dict.fromkeys(inc.genre or []))
                    merged_labels = list(ex_c.labels) if ex_c.labels else list(dict.fromkeys(inc.labels or []))
                    conn.execute(
                        """
                        UPDATE candidates SET
                            isrc = ?, bpm = ?, key = ?, genre_json = ?, labels_json = ?, url = ?, updated_utc = ?
                        WHERE id = ?
                        """,
                        (
                            merged_isrc,
                            merged_bpm,
                            merged_key,
                            json.dumps(merged_genres),
                            json.dumps(merged_labels),
                            merged_url,
                            now_iso,
                            matched_entry["row_id"],
                        ),
                    )
                    ex_c.isrc = merged_isrc
                    ex_c.bpm = merged_bpm
                    ex_c.key = merged_key
                    ex_c.genre = merged_genres
                    ex_c.labels = merged_labels
                    ex_c.url = merged_url
                    ex_c.updated_utc = now_iso
                continue

            # Equal or stronger authoritative refresh: update while preserving non-blank fields omitted by refresh,
            # NEVER carrying over unverified/conflicting fields (ex_rank < 3) onto recording-verified evidence (inc_rank >= 3).
            can_inherit_prior_fields = not (inc_rank >= 3 and ex_rank < 3)
            merged_provider = inc.provider or ex_c.provider
            merged_title = inc.title or ex_c.title
            merged_artists = list(inc.artists) if inc.artists else list(ex_c.artists or [])
            merged_dur = inc.duration if inc.duration is not None else (ex_c.duration if can_inherit_prior_fields else None)
            merged_isrc = inc.isrc or (ex_c.isrc if can_inherit_prior_fields else None)
            merged_bpm = inc.bpm if inc.bpm is not None else (ex_c.bpm if can_inherit_prior_fields else None)
            merged_key = inc.key or (ex_c.key if can_inherit_prior_fields else None)
            if inc_rank > ex_rank:
                merged_genres = (
                    list(dict.fromkeys(inc.genre))
                    if inc.genre
                    else (list(dict.fromkeys(ex_c.genre or [])) if can_inherit_prior_fields else [])
                )
                merged_labels = (
                    list(dict.fromkeys(inc.labels))
                    if inc.labels
                    else (list(dict.fromkeys(ex_c.labels or [])) if can_inherit_prior_fields else [])
                )
            else:
                merged_genres = list(dict.fromkeys((inc.genre or []) + (ex_c.genre or [])))
                merged_labels = list(dict.fromkeys((inc.labels or []) + (ex_c.labels or [])))
            merged_url = inc.url or ex_c.url
            merged_verif = inc.verification if inc_rank >= ex_rank else ex_c.verification
            merged_mconf = inc.match_confidence or (ex_c.match_confidence if can_inherit_prior_fields else "")
            merged_raw_src_g = list(dict.fromkeys((inc.raw_source_genre or []) + (ex_c.raw_source_genre or [])))
            merged_rel_year = inc.release_year if inc.release_year is not None else ex_c.release_year
            merged_ev_kind = inc.genre_evidence_kind or ex_c.genre_evidence_kind or ""
            merged_smeta = {**(ex_c.source_metadata or {}), **(inc.source_metadata or {})}

            conn.execute(
                """
                UPDATE candidates SET
                    provider = ?, title = ?, artists_json = ?, duration = ?,
                    isrc = ?, bpm = ?, key = ?, genre_json = ?, labels_json = ?,
                    url = ?, verification = ?, content_version = ?,
                    match_confidence = ?, source_family = ?, updated_utc = ?
                WHERE id = ?
                """,
                (
                    merged_provider,
                    merged_title,
                    json.dumps(merged_artists),
                    merged_dur,
                    merged_isrc,
                    merged_bpm,
                    merged_key,
                    json.dumps(merged_genres),
                    json.dumps(merged_labels),
                    merged_url,
                    merged_verif,
                    inc_ver or ex_c.content_version,
                    merged_mconf,
                    fam,
                    now_iso,
                    matched_entry["row_id"],
                ),
            )
            self._upsert_candidate_provenance_conn(
                conn,
                matched_entry["row_id"],
                merged_raw_src_g,
                merged_rel_year,
                merged_ev_kind,
                merged_smeta,
            )
            ex_c.provider = merged_provider
            ex_c.title = merged_title
            ex_c.artists = merged_artists
            ex_c.duration = merged_dur
            ex_c.isrc = merged_isrc
            ex_c.bpm = merged_bpm
            ex_c.key = merged_key
            ex_c.genre = merged_genres
            ex_c.labels = merged_labels
            ex_c.url = merged_url
            ex_c.verification = merged_verif
            ex_c.content_version = inc_ver or ex_c.content_version
            ex_c.match_confidence = merged_mconf
            ex_c.source_family = fam
            ex_c.updated_utc = now_iso
            ex_c.raw_source_genre = merged_raw_src_g
            ex_c.release_year = merged_rel_year
            ex_c.genre_evidence_kind = merged_ev_kind
            ex_c.source_metadata = merged_smeta

        final_rows = self._select_candidate_rows_conn(conn, file_id, include_stale=False)
        return [self._row_to_candidate(r) for r in final_rows]

    def update_research_result(
        self,
        file_id: str,
        status: str,
        version: str,
        candidates: Optional[List[Candidate]],
        provider_calls: Dict[str, Any],
        error_msg: str = "",
        retry_delay_seconds: float = 0.0,
        retry_until_utc: str = "",
        preserve_existing_candidates_on_failure: bool = True,
        research_incomplete: bool = False,
        consume_attempt: bool = True,
        increment_deferral: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> List[Candidate]:
        """
        Transactionally persist per-track research status, provider call audit, and non-destructively
        merged candidates. Never shortens server-required retry waits and never consumes track attempts
        for pure cooldown/budget deferrals.
        """
        now_dt = _norm_utc(now_utc)
        now = _utc_iso(now_dt)

        computed_retry_dt: Optional[datetime] = None
        if retry_delay_seconds and float(retry_delay_seconds) > 0.0:
            computed_retry_dt = now_dt + timedelta(seconds=float(retry_delay_seconds))
        if retry_until_utc and retry_until_utc.strip():
            try:
                parsed_ru = _norm_utc(datetime.fromisoformat(retry_until_utc.strip().replace("Z", "+00:00")))
                if computed_retry_dt is None or parsed_ru > computed_retry_dt:
                    computed_retry_dt = parsed_ru
            except ValueError:
                pass
        next_retry = _utc_iso(computed_retry_dt) if computed_retry_dt is not None else ""

        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT research_attempts, research_deferrals FROM tracks WHERE file_id = ?",
                (file_id,),
            ).fetchone()
            if existing is None:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                return []

            prev_attempts = int(existing["research_attempts"] or 0)
            prev_deferrals = int(existing["research_deferrals"] or 0)
            attempts = prev_attempts + (1 if consume_attempt else 0)
            deferrals = prev_deferrals + (1 if increment_deferral else 0)

            merged_cands = self._merge_candidates_conn(
                conn=conn,
                file_id=file_id,
                current_version=version,
                incoming_candidates=candidates or [],
                now_iso=now,
            )

            conn.execute(
                """
                UPDATE tracks SET
                    research_status = ?,
                    research_version = ?,
                    research_attempts = ?,
                    research_last_utc = ?,
                    research_next_retry_utc = ?,
                    research_error = ?,
                    provider_calls_json = ?,
                    research_incomplete = ?,
                    research_deferrals = ?
                WHERE file_id = ?
                """,
                (
                    status,
                    version,
                    attempts,
                    now,
                    next_retry,
                    error_msg[:500],
                    json.dumps(provider_calls, sort_keys=True),
                    int(bool(research_incomplete)),
                    deferrals,
                    file_id,
                ),
            )
            conn.execute("COMMIT")
            return merged_cands
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def record_research_deferral(
        self,
        file_id: str,
        retry_until_utc: str,
        provider_calls: Optional[Dict[str, Any]] = None,
        reason: str = "",
        now_utc: Optional[datetime] = None,
    ) -> None:
        """
        Record a pure provider cooldown/budget deferral WITHOUT incrementing research_attempts
        and WITHOUT altering candidates or overwriting stronger existing status.
        """
        now_dt = _norm_utc(now_utc)
        now = _utc_iso(now_dt)

        conn = self._get_connection(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT research_deferrals, research_next_retry_utc, provider_calls_json, research_error FROM tracks WHERE file_id = ?",
                (file_id,),
            ).fetchone()
            if row is None:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                return
            deferrals = int(row["research_deferrals"] or 0) + 1
            next_r = retry_until_utc or row["research_next_retry_utc"] or ""
            p_json = (
                json.dumps(provider_calls, sort_keys=True)
                if provider_calls is not None
                else (row["provider_calls_json"] or "{}")
            )
            err = (reason[:500] if reason else (row["research_error"] or ""))
            conn.execute(
                """
                UPDATE tracks SET
                    research_deferrals = ?,
                    research_next_retry_utc = ?,
                    provider_calls_json = ?,
                    research_error = ?,
                    research_last_utc = ?
                WHERE file_id = ?
                """,
                (deferrals, next_r, p_json, err, now, file_id),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # --- Queries ---

    @staticmethod
    def _ambiguous_membership_ids(conn: sqlite3.Connection) -> Set[str]:
        has_rm = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
        ).fetchone()
        if not has_rm:
            return set()
        return {
            r[0]
            for r in conn.execute(
                """
                SELECT file_id FROM root_membership
                GROUP BY file_id
                HAVING COUNT(DISTINCT role) > 1 OR MAX(ambiguous) = 1
                """
            ).fetchall()
        }

    def get_track(self, file_id: str) -> Optional[Track]:
        """Fetch a track by its exact Google Drive file ID."""
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (file_id,)).fetchone()
            if not row:
                return None
            tr = self._row_to_track(row)
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if has_rm:
                amb = conn.execute(
                    """
                    SELECT COUNT(DISTINCT role) > 1 OR COALESCE(MAX(ambiguous), 0) = 1
                    FROM root_membership WHERE file_id = ?
                    """,
                    (file_id,),
                ).fetchone()
                tr.location_ambiguous = bool(amb and amb[0])
            return tr

    def mark_track_moved(
        self,
        file_id: str,
        *,
        source_root_id: str,
        vault_root_id: str,
        destination_parent_id: str,
        name: str = "",
    ) -> Dict[str, Any]:
        """
        Record a *verified* remote move in the local inventory by stable Drive file ID.

        Only membership/location columns change: identity, metadata, candidates, hydration, research,
        review flags and history stay untouched. The operation is idempotent, so a repair after a
        crash converges to the same rows instead of duplicating membership or re-moving a file.
        """
        fid = str(file_id or "").strip()
        if not fid:
            raise ValueError("mark_track_moved requires a Drive file ID")
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (fid,)).fetchone()
            if row is None:
                raise RuntimeError(f"Track {fid} is not present in the local inventory")
            before = {
                "parent_id": row["parent_id"] or "",
                "observed_parent_id": (row["observed_parent_id"] if "observed_parent_id" in row.keys() else "") or "",
                "configured_source_id": (row["configured_source_id"] if "configured_source_id" in row.keys() else "") or "",
                "is_live_source": int(row["is_live_source"] or 0) if "is_live_source" in row.keys() else 0,
            }
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if has_rm:
                conn.execute(
                    """DELETE FROM root_membership WHERE file_id=?
                       AND ((role='source' AND root_id=?) OR (role='destination' AND root_id=?))""",
                    (fid, source_root_id, vault_root_id),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO root_membership
                       (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
                       VALUES ('destination', ?, ?, ?, ?, 0, 0)""",
                    (vault_root_id, fid, destination_parent_id, json.dumps([name or row["name"] or ""])),
                )
            conn.execute(
                """UPDATE tracks SET is_live_source=0, configured_source_id='',
                   parent_id=?, observed_parent_id=?, scan_generation=0 WHERE file_id=?""",
                (destination_parent_id, destination_parent_id, fid),
            )
            return {"file_id": fid, "action": "moved", "before": before, "after": {
                "parent_id": destination_parent_id,
                "observed_parent_id": destination_parent_id,
                "configured_source_id": "",
                "is_live_source": 0,
            }}

    def mark_track_restored(
        self,
        file_id: str,
        *,
        source_root_id: str,
        vault_root_id: str,
        original_parent_id: str,
        name: str = "",
    ) -> Dict[str, Any]:
        """Record a verified rollback in local membership (inverse of ``mark_track_moved``)."""
        fid = str(file_id or "").strip()
        if not fid:
            raise ValueError("mark_track_restored requires a Drive file ID")
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (fid,)).fetchone()
            if row is None:
                raise RuntimeError(f"Track {fid} is not present in the local inventory")
            before = {
                "parent_id": row["parent_id"] or "",
                "observed_parent_id": (row["observed_parent_id"] if "observed_parent_id" in row.keys() else "") or "",
                "configured_source_id": (row["configured_source_id"] if "configured_source_id" in row.keys() else "") or "",
                "is_live_source": int(row["is_live_source"] or 0) if "is_live_source" in row.keys() else 0,
            }
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if has_rm:
                conn.execute(
                    """DELETE FROM root_membership WHERE file_id=?
                       AND ((role='source' AND root_id=?) OR (role='destination' AND root_id=?))""",
                    (fid, source_root_id, vault_root_id),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO root_membership
                       (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
                       VALUES ('source', ?, ?, ?, ?, 0, 0)""",
                    (source_root_id, fid, original_parent_id, json.dumps([name or row["name"] or ""])),
                )
            conn.execute(
                """UPDATE tracks SET is_live_source=1, configured_source_id=?,
                   parent_id=?, observed_parent_id=?, scan_generation=0 WHERE file_id=?""",
                (source_root_id, original_parent_id, original_parent_id, fid),
            )
            return {"file_id": fid, "action": "restored", "before": before, "after": {
                "parent_id": original_parent_id,
                "observed_parent_id": original_parent_id,
                "configured_source_id": source_root_id,
                "is_live_source": 1,
            }}

    def get_all_tracks(self, live_only: bool = False) -> List[Track]:
        """Fetch stored tracks (optionally restricted to live non-quarantined source tracks)."""
        with self._get_connection() as conn:
            if live_only:
                rows = conn.execute(
                    "SELECT * FROM tracks WHERE is_live_source = 1 AND quarantined = 0 ORDER BY name ASC, file_id ASC"
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tracks ORDER BY name ASC, file_id ASC").fetchall()
            amb_ids = self._ambiguous_membership_ids(conn)
            tracks_out = []
            for r in rows:
                tr = self._row_to_track(r)
                tr.location_ambiguous = tr.file_id in amb_ids
                tracks_out.append(tr)
            return tracks_out

    @staticmethod
    def _work_scope(
        process_run: Optional[Tuple[int, int]],
        stage: str,
        claimed_only: bool = False,
        scope: str = "source",
    ) -> str:
        """WHERE-clause selecting engine work, optionally across the whole library.

        ``scope`` defaults to ``source`` so every legacy mutating caller keeps the exact
        pre-v2.1.7 behaviour (``is_live_source = 1``, or the claimed ``process_work`` run). Only an
        explicit ``vault``/``all`` adds the ``root_membership`` filter, and that filter is additive:
        quarantine, staleness and version predicates still apply.
        """
        from .core.library_scope import SCOPE_SOURCE, membership_sql_literal, normalize_scope

        canonical = normalize_scope(scope, default=SCOPE_SOURCE)
        if process_run is None:
            if canonical == SCOPE_SOURCE:
                return "is_live_source = 1"
            # A Vault-only record is never a live source record, so the legacy flag must not be
            # ANDed into an explicit wider scope: membership is the authority there.
            return membership_sql_literal(canonical)
        run_id, epoch = map(int, process_run)
        claimed = f"AND w.hydrated={epoch}" if claimed_only else ""
        base = f"""EXISTS (
            SELECT 1 FROM process_work w
            WHERE w.run_id={run_id} AND w.file_id=tracks.file_id
              AND w.version=tracks.version AND w.{stage} != {epoch} {claimed}
        )"""
        if canonical == SCOPE_SOURCE:
            return base
        return f"({base}) AND {membership_sql_literal(canonical)}"

    def get_live_tracks_for_hydration(
        self,
        limit: int,
        include_retryable: bool = True,
        max_attempts: int = 4,
        force_rehydrate: bool = False,
        use_sheet_uninspected: bool = False,
        process_run: Optional[Tuple[int, int]] = None,
        count_only: bool = False,
        scope: str = "source",
    ) -> List[Track] | int:
        """
        Select live source tracks needing metadata hydration or retry.
        Excludes tagless/partial tracks whose audio stream was already inspected at the current
        file version unless force_rehydrate=True or sheet identity lookup is newly requested.
        """
        now = _utc_iso()
        live_clause = self._work_scope(process_run, "hydrated", scope=scope)
        with self._get_connection() as conn:
            if force_rehydrate:
                rows = conn.execute(
                    f"""
                    SELECT * FROM tracks
                    WHERE {live_clause}
                      AND quarantined = 0
                      AND hydration_status != 'permanent_unsupported'
                    ORDER BY content_stale DESC, hydration_attempts ASC, file_id ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [self._row_to_track(r) for r in rows]

            retry_clause = (
                """
                OR (
                    hydration_status = 'retryable_failure'
                    AND hydration_attempts < ?
                    AND (next_hydrate_retry_utc = '' OR next_hydrate_retry_utc <= ?)
                )
                """
                if include_retryable
                else ""
            )
            params: List[Any] = []
            if include_retryable:
                params.extend([max_attempts, now])
            params.extend([1 if use_sheet_uninspected else 0, limit])

            query = f"""
                SELECT * FROM tracks
                WHERE {live_clause}
                  AND quarantined = 0
                  AND hydration_status != 'permanent_unsupported'
                  AND (
                      (content_stale = 1 AND hydration_status NOT IN ('retryable_failure','success'))
                      OR hydration_status = 'pending'
                      {retry_clause}
                      OR (
                          hydration_status IN ('partial', 'unresolved')
                          AND (
                              (version != '' AND hydration_version != version)
                              OR NOT (
                                  hydration_method LIKE 'embedded_ranged%'
                                  OR hydration_method LIKE 'embedded_full%'
                                  OR hydration_method LIKE 'full_download%'
                                  OR hydration_method = 'preserved_same_version'
                              )
                              OR (? = 1 AND TRIM(COALESCE(sheet_artist, '')) = '' AND TRIM(COALESCE(artist, '')) = '')
                          )
                      )
                  )
                ORDER BY content_stale DESC, hydration_attempts ASC, file_id ASC
                LIMIT ?
                """
            if count_only:
                return conn.execute("SELECT COUNT(*) FROM (" + query + ")", (*params[:-1], -1)).fetchone()[0]
            rows = conn.execute(query, tuple(params)).fetchall()
            return [self._row_to_track(r) for r in rows]

    def get_live_tracks_for_research(
        self,
        limit: int,
        force_refresh: bool = False,
        include_title_only: bool = False,
        max_attempts: int = 3,
        now_utc: Optional[datetime] = None,
        process_run: Optional[Tuple[int, int]] = None,
        count_only: bool = False,
        queue_class: str = "",
        enrichment_condition: str = "0",
        only_enrichment: bool = False,
        claimed_only: bool = False,
        scope: str = "source",
    ) -> List[Track] | int:
        """
        Select next batch of live, non-stale tracks with searchable identity for online research.
        Includes pending tracks, version-changed tracks, due retryable_failure tracks, and
        incomplete tracks (research_incomplete=1) whose retry deadline has arrived.

        Queue classes are mutually exclusive so each pass has one meaning:

        * ``first`` — never touched by the engine (pending, 0 attempts, 0 deferrals, no stamp);
        * ``retry`` — everything else that is due, excluding the legacy class below;
        * ``unattempted`` — terminal-looking records that no engine attempt ever produced (for
          example the v2.1 migration backfill). A copied status is not evidence, so these stay
          eligible for one real attempt instead of being reported as completed.
        """
        live_clause = self._work_scope(process_run, "researched", claimed_only, scope=scope)
        first_pass = "(research_status = 'pending' AND research_attempts = 0 AND research_deferrals = 0 AND research_last_utc = '')"
        legacy_unattempted = (
            "(research_status IN ('success', 'partial', 'no_match')"
            " AND COALESCE(research_attempts, 0) <= 0"
            " AND COALESCE(research_incomplete, 0) = 0)"
        )
        queue_filter = {
            "first": first_pass,
            "retry": f"NOT {first_pass} AND NOT {legacy_unattempted}",
            "unattempted": legacy_unattempted,
        }.get(queue_class, "1")
        retry_order = "COALESCE(NULLIF(research_last_utc, ''), research_next_retry_utc), " if queue_class == "retry" else ""
        now_dt = _norm_utc(now_utc)
        now = _utc_iso(now_dt)
        with self._get_connection() as conn:
            if include_title_only:
                identity_clause = """
                (
                    (TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '')
                    OR (TRIM(COALESCE(filename_title_hint, '')) != '' OR TRIM(COALESCE(title, '')) != '')
                )
                """
            else:
                identity_clause = "(TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '')"

            if force_refresh:
                status_clause = "research_status != 'permanent_unsupported'"
                params: Tuple[Any, ...] = (limit,)
            else:
                status_clause = """
                (
                    (research_status = 'pending' AND (research_next_retry_utc = '' OR research_next_retry_utc <= ?))
                    OR (research_version != '' AND version != '' AND research_version != version)
                    OR (
                        research_status = 'retryable_failure'
                        AND research_attempts < ?
                        AND (research_next_retry_utc = '' OR research_next_retry_utc <= ?)
                    )
                    OR (
                        COALESCE(research_incomplete, 0) = 1
                        AND research_status NOT IN ('unresolved', 'permanent_unsupported')
                        AND research_attempts < ?
                        AND (research_next_retry_utc = '' OR research_next_retry_utc <= ?)
                    )
                    OR (
                        research_status IN ('success', 'partial', 'no_match')
                        AND COALESCE(research_attempts, 0) <= 0
                        AND COALESCE(research_incomplete, 0) = 0
                        AND (research_version = '' OR version = '' OR research_version = version)
                        AND (research_next_retry_utc = '' OR research_next_retry_utc <= ?)
                    )
                )
                """
                params = (now, max_attempts, now, max_attempts, now, now, limit)

            if only_enrichment:
                status_clause, params = "0", (limit,)

            query = f"""
                SELECT * FROM tracks
                WHERE {live_clause}
                  AND quarantined = 0
                  AND content_stale = 0
                  AND {identity_clause}
                  AND ({status_clause} OR ({enrichment_condition}))
                  AND ({queue_filter})
                ORDER BY
                    {retry_order}CASE WHEN research_status = 'pending' THEN 0 ELSE 1 END ASC,
                    research_attempts ASC,
                    COALESCE(research_deferrals, 0) ASC,
                    file_id ASC
                LIMIT ?
                """
            if count_only:
                return conn.execute("SELECT COUNT(*) FROM (" + query + ")", (*params[:-1], -1)).fetchone()[0]
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_track(r) for r in rows]

    def get_research_queue_diagnostics(
        self,
        include_title_only: bool = False,
        max_attempts: int = 3,
        now_utc: Optional[datetime] = None,
        scope: str = "source",
    ) -> Dict[str, Any]:
        """Return exact counts of deferred retries, exhausted tracks, blocked tracks, and earliest next_retry_utc.

        ``scope`` is resolved through the same ``_work_scope`` contract as the scheduler, so a
        diagnostic can never disagree with what the engine would actually select.
        """
        now_dt = _norm_utc(now_utc)
        now = _utc_iso(now_dt)

        with self._get_connection() as conn:
            if include_title_only:
                id_sql = """
                (
                    (TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '')
                    OR (TRIM(COALESCE(filename_title_hint, '')) != '' OR TRIM(COALESCE(title, '')) != '')
                )
                """
            else:
                id_sql = "(TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '')"

            rows = conn.execute(
                f"""
                SELECT research_status, research_attempts, research_incomplete, research_next_retry_utc,
                       research_version, version
                FROM tracks
                WHERE {self._work_scope(None, "researched", scope=scope)}
                  AND quarantined = 0
                  AND content_stale = 0
                  AND {id_sql}
                  AND research_status != 'permanent_unsupported'
                """
            ).fetchall()

        due_now = 0
        deferred_not_due = 0
        exhausted = 0
        unresolved_blocked = 0
        completed_clean = 0
        legacy_zero_attempt = 0
        future_retries: List[str] = []

        for r in rows:
            st = str(r["research_status"] or "pending")
            att = int(r["research_attempts"] or 0)
            inc = bool(r["research_incomplete"])
            nr = str(r["research_next_retry_utc"] or "").strip()
            ver_mismatch = bool(r["research_version"] and r["version"] and r["research_version"] != r["version"])

            if ver_mismatch:
                due_now += 1
                continue
            if st == "unresolved":
                unresolved_blocked += 1
                continue
            if st == "pending":
                if nr and nr > now:
                    deferred_not_due += 1
                    future_retries.append(nr)
                else:
                    due_now += 1
                continue
            if st == "retryable_failure" or inc:
                if att >= max_attempts:
                    exhausted += 1
                elif nr and nr > now:
                    deferred_not_due += 1
                    future_retries.append(nr)
                else:
                    due_now += 1
                continue
            if st in ("success", "partial", "no_match"):
                if att <= 0:
                    # A terminal status with no engine attempt is a copied/backfilled label, not
                    # completion. It is due work, and it is counted separately so the scheduler and
                    # the diagnostic cannot diverge.
                    due_now += 1
                    legacy_zero_attempt += 1
                else:
                    completed_clean += 1

        active_cds = self.get_all_provider_operational_states(now_utc=now_dt, active_only=True)
        for p_info in active_cds.values():
            cd_u = str(p_info.get("cooldown_until_utc") or "").strip()
            if cd_u and cd_u > now:
                future_retries.append(cd_u)

        earliest_retry = min(future_retries) if future_retries else ""
        return {
            "scope": scope,
            "due_now": due_now,
            "legacy_zero_attempt_due": legacy_zero_attempt,
            "deferred_retry_not_due": deferred_not_due,
            "exhausted_retry_limit": exhausted,
            "unresolved_blocked": unresolved_blocked,
            "completed_clean": completed_clean,
            "earliest_next_retry_utc": earliest_retry,
            "active_provider_cooldowns": active_cds,
        }

    def get_research_work_breakdown(
        self,
        scope: str = "all",
        now_utc: Optional[datetime] = None,
        max_attempts: int = 3,
    ) -> Dict[str, Any]:
        """Scope-aware research workload, reconciled per root (read-only, zero network calls).

        Every record in scope lands in exactly one bucket, so the scheduler, the diagnostics, the
        audit and the progress monitor can share one denominator instead of each inventing its own.
        Source and Vault are reported separately and an overlapping exact ID counts in both, which is
        why the two root lines can sum to more than the union total.

        Membership never establishes completeness: a record only reaches ``terminal_complete`` when
        the engine actually attempted it, the status is terminal, no incompleteness flag is set and
        the research version matches the file version.
        """
        from .core.library_scope import SCOPE_ALL, SCOPE_SOURCE, SCOPE_VAULT, normalize_scope

        canonical = normalize_scope(scope, default=SCOPE_ALL)
        now = _utc_iso(_norm_utc(now_utc))
        buckets = (
            "terminal_complete",
            "legacy_zero_attempt",
            "pending_due",
            "deferred_future",
            "exhausted",
            "blocked",
            "missing_identity",
            "excluded_quarantined",
            "excluded_content_stale",
            "excluded_unmapped",
        )
        totals = {name: 0 for name in buckets}
        per_root: Dict[str, Dict[str, int]] = {
            SCOPE_SOURCE: {name: 0 for name in buckets},
            SCOPE_VAULT: {name: 0 for name in buckets},
        }
        future_retries: List[str] = []
        overlap = 0

        with self._get_connection() as conn:
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            roles_sql = (
                "(SELECT GROUP_CONCAT(DISTINCT rm.role) FROM root_membership rm WHERE rm.file_id = t.file_id)"
                if has_rm
                else "NULL"
            )
            rows = conn.execute(
                f"""
                SELECT t.file_id, t.is_live_source, t.quarantined, t.content_stale,
                       t.artist, t.title, t.research_status, t.research_attempts,
                       t.research_incomplete, t.research_next_retry_utc,
                       t.research_version, t.version, {roles_sql} AS roles
                FROM tracks t
                """
            ).fetchall()

        for r in rows:
            roles = {part for part in str(r["roles"] or "").split(",") if part}
            if not roles:
                roles = {"source"} if r["is_live_source"] else set()
            in_source = "source" in roles
            in_vault = "destination" in roles
            if canonical == SCOPE_SOURCE and not in_source:
                continue
            if canonical == SCOPE_VAULT and not in_vault:
                continue
            if canonical == SCOPE_ALL and not (in_source or in_vault):
                continue
            if in_source and in_vault:
                overlap += 1

            if r["quarantined"]:
                bucket = "excluded_quarantined"
            elif r["content_stale"]:
                bucket = "excluded_content_stale"
            elif not roles:
                bucket = "excluded_unmapped"
            elif not (
                str(r["artist"] or "").strip() and str(r["title"] or "").strip()
            ):
                bucket = "missing_identity"
            else:
                status = str(r["research_status"] or "pending")
                attempts = int(r["research_attempts"] or 0)
                incomplete = bool(r["research_incomplete"])
                retry_at = str(r["research_next_retry_utc"] or "").strip()
                version = str(r["version"] or "")
                version_changed = bool(
                    r["research_version"] and version and r["research_version"] != version
                )
                if status in ("permanent_unsupported", "unresolved"):
                    bucket = "blocked"
                elif version_changed:
                    bucket = "pending_due"
                elif status in ("success", "partial", "no_match") and not incomplete:
                    bucket = "legacy_zero_attempt" if attempts <= 0 else "terminal_complete"
                elif attempts >= max_attempts:
                    bucket = "exhausted"
                elif retry_at and retry_at > now:
                    bucket = "deferred_future"
                else:
                    bucket = "pending_due"
                if bucket == "deferred_future":
                    future_retries.append(retry_at)

            totals[bucket] += 1
            if in_source:
                per_root[SCOPE_SOURCE][bucket] += 1
            if in_vault:
                per_root[SCOPE_VAULT][bucket] += 1

        def _summarise(counts: Dict[str, int]) -> Dict[str, Any]:
            considered = sum(counts.values())
            eligible = considered - (
                counts["excluded_quarantined"]
                + counts["excluded_content_stale"]
                + counts["excluded_unmapped"]
                + counts["missing_identity"]
            )
            terminal = counts["terminal_complete"]
            return {
                **counts,
                "considered": considered,
                "research_eligible": eligible,
                "work_remaining": max(0, eligible - terminal),
                "completion_percent": (
                    round(100.0 * terminal / eligible, 1) if eligible else 0.0
                ),
            }

        return {
            "schema": "v2.1.7.3_research_work",
            "scope": canonical,
            "as_of_utc": now,
            "max_attempts": int(max_attempts),
            "totals": _summarise(totals),
            "roots": {
                SCOPE_SOURCE: _summarise(per_root[SCOPE_SOURCE]),
                SCOPE_VAULT: _summarise(per_root[SCOPE_VAULT]),
            },
            "overlap_records": overlap,
            "next_retry_utc": min(future_retries) if future_retries else "",
            "buckets": list(buckets),
        }

    def import_json_checkpoint(self, json_path: Path) -> int:
        """
        Safely import tracks from a legacy JSON checkpoint file WITHOUT overwriting live inventory records.
        Checkpoint-only IDs are quarantined from live routing until confirmed by a live Drive scan.
        """
        if not json_path.exists():
            return 0
        with json_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return 0

        now = _utc_iso()
        count = 0
        with self._get_connection() as conn:
            for raw_id, item in data.items():
                if not isinstance(item, dict):
                    continue
                fid = str(raw_id or "").strip()
                if not fid:
                    conn.execute(
                        "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                        ("CHECKPOINT_BLANK_ID_SKIPPED", None, json.dumps({"raw_id": str(raw_id)}), now),
                    )
                    continue

                cp_ver = str(item.get("version") or "")
                cp_artist = str(item.get("artist") or "").strip()
                cp_title = str(item.get("title") or "").strip()
                cp_dur = float(item.get("duration") or 0.0)
                cp_isrc = str(item.get("isrc") or "").strip()
                cp_bpm = str(item.get("embedded_bpm") or "").strip()
                cp_key = str(item.get("embedded_key") or "").strip()
                cp_genre = str(item.get("embedded_genre") or "").strip()
                cp_origin = str(item.get("identity_origin") or "embedded")

                existing = conn.execute("SELECT * FROM tracks WHERE file_id = ?", (fid,)).fetchone()
                if existing is not None:
                    # NEVER overwrite live Drive name/parent/size/membership or non-blank fields!
                    ex_ver = existing["version"] or ""
                    same_ver = (not ex_ver) or (not cp_ver) or (ex_ver == cp_ver)
                    if not same_ver:
                        self._record_conflict_conn(
                            conn, fid, "version", ex_ver, cp_ver,
                            existing["record_origin"] or "live", "checkpoint_import", ex_ver
                        )
                        continue

                    updates: Dict[str, Any] = {}
                    for col, val in (
                        ("artist", cp_artist),
                        ("title", cp_title),
                        ("isrc", cp_isrc),
                        ("embedded_bpm", cp_bpm),
                        ("embedded_key", cp_key),
                        ("embedded_genre", cp_genre),
                    ):
                        old_v = str(existing[col] or "").strip()
                        if val and not old_v:
                            updates[col] = val
                        elif val and old_v and val != old_v:
                            self._record_conflict_conn(
                                conn, fid, col, old_v, val,
                                existing["identity_origin"] or "live", "checkpoint_import", ex_ver or cp_ver
                            )

                    if cp_dur > 0 and float(existing["duration"] or 0.0) <= 0:
                        updates["duration"] = cp_dur

                    if updates:
                        new_a = updates.get("artist", existing["artist"] or "")
                        new_t = updates.get("title", existing["title"] or "")
                        if new_a and new_t and cp_origin == "embedded":
                            updates["identity_origin"] = "embedded"
                            updates["identity_confidence"] = "verified_embedded"
                            updates["hydration_status"] = "success"
                            updates["hydration_version"] = ex_ver or cp_ver
                            updates["hydration_method"] = "checkpoint_same_version"
                        if existing["record_origin"] == "live_scan":
                            updates["record_origin"] = "live_and_checkpoint"

                        set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
                        conn.execute(
                            f"UPDATE tracks SET {set_sql} WHERE file_id = ?",
                            (*updates.values(), fid),
                        )
                    count += 1
                    continue

                synth_name = f"{cp_artist} - {cp_title}" if (cp_artist or cp_title) else f"[checkpoint:{fid[:8]}]"
                has_id = bool(cp_artist and cp_title)
                hyd_st = "success" if (has_id and cp_origin == "embedded") else ("partial" if has_id else "pending")
                id_conf = "verified_embedded" if (has_id and cp_origin == "embedded") else ("filename_parsed" if has_id else "unresolved")

                conn.execute(
                    """
                    INSERT INTO tracks (
                        file_id, name, size, md5, modified_time, parent_id,
                        artist, title, duration, isrc, embedded_bpm, embedded_key,
                        embedded_genre, identity_origin, version, last_scanned_utc,
                        record_origin, is_live_source, quarantined, quarantine_reason,
                        raw_artist, raw_title, raw_bpm, raw_key, raw_genre, raw_isrc,
                        identity_confidence, hydration_status, hydration_version, hydration_method
                    ) VALUES (
                        ?, ?, 0, ?, '', '',
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        'checkpoint_import', 0, 1, 'checkpoint_import_unconfirmed_live',
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, 'checkpoint_import'
                    )
                    """,
                    (
                        fid, synth_name, cp_ver,
                        cp_artist, cp_title, cp_dur, cp_isrc, cp_bpm, cp_key,
                        cp_genre, cp_origin, cp_ver, now,
                        cp_artist, cp_title, cp_bpm, cp_key, cp_genre, cp_isrc,
                        id_conf, hyd_st, cp_ver if has_id else "",
                    ),
                )
                count += 1
        return count

    # --- Candidate Management ---

    def save_candidates(self, file_id: str, candidates: List[Candidate], content_version: str = "") -> None:
        """Replace active non-stale candidates for a track while preserving archived stale rows."""
        now = _utc_iso()
        with self._get_connection() as conn:
            ver = content_version
            if not ver:
                tr = conn.execute("SELECT version FROM tracks WHERE file_id = ?", (file_id,)).fetchone()
                ver = (tr["version"] or "") if tr else ""
            conn.execute("DELETE FROM candidates WHERE file_id = ? AND COALESCE(is_stale, 0) = 0", (file_id,))
            for c in candidates:
                cursor = conn.execute(
                    """
                    INSERT INTO candidates (
                        file_id, provider, title, artists_json, duration,
                        isrc, bpm, key, genre_json, labels_json, url, verification,
                        created_utc, content_version, is_stale, match_confidence, source_family
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        file_id, c.provider, c.title, json.dumps(c.artists),
                        c.duration, c.isrc, c.bpm, c.key,
                        json.dumps(c.genre), json.dumps(c.labels),
                        c.url, c.verification,
                        now, c.content_version or ver, c.match_confidence, c.source_family,
                    ),
                )
                self._upsert_candidate_provenance_conn(
                    conn,
                    int(cursor.lastrowid),
                    list(c.raw_source_genre or []),
                    c.release_year,
                    c.genre_evidence_kind or "",
                    dict(c.source_metadata or {}),
                )

    def get_candidates(self, file_id: str, include_stale: bool = False) -> List[Candidate]:
        """Fetch stored active candidates for a track (excluding stale candidates by default)."""
        with self._get_connection() as conn:
            rows = self._select_candidate_rows_conn(conn, file_id, include_stale=include_stale)
            return [self._row_to_candidate(row) for row in rows]

    def get_candidates_map(
        self, file_ids: Optional[Any] = None, include_stale: bool = False
    ) -> Dict[str, List[Candidate]]:
        """
        Fetch active candidates for many tracks in ONE query per chunk (read-only).

        Keeps exports and progress rendering from issuing one query per track. When `file_ids` is
        None every stored candidate row is returned. Unknown IDs are simply absent from the map.
        """
        ids = [str(f) for f in file_ids] if file_ids is not None else None
        out: Dict[str, List[Candidate]] = {}
        stale_clause = "" if include_stale else "AND COALESCE(c.is_stale, 0) = 0"
        with self._get_connection() as conn:
            has_prov = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_provenance'"
            ).fetchone()
            select_cols = (
                "c.*, cp.raw_source_genre_json, cp.release_year, cp.genre_evidence_kind, cp.source_metadata_json"
                if has_prov
                else "c.*"
            )
            join_sql = (
                "LEFT JOIN candidate_provenance cp ON cp.candidate_id = c.id" if has_prov else ""
            )
            if ids is None:
                rows = conn.execute(
                    f"SELECT {select_cols} FROM candidates c {join_sql} "
                    f"WHERE 1=1 {stale_clause} ORDER BY c.id ASC"
                ).fetchall()
                for row in rows:
                    out.setdefault(str(row["file_id"]), []).append(self._row_to_candidate(row))
                return out
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                if not chunk:
                    continue
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT {select_cols} FROM candidates c {join_sql} "
                    f"WHERE c.file_id IN ({placeholders}) {stale_clause} ORDER BY c.id ASC",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    out.setdefault(str(row["file_id"]), []).append(self._row_to_candidate(row))
        return out

    # --- Provider Operational Cooldown State & Cache ---

    def get_provider_operational_state(self, provider: str) -> Optional[Dict[str, Any]]:
        """Fetch minimal persisted operational state (cooldown/last_request_utc) for a provider."""
        fam = canonical_provider_family(provider)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM provider_operational_state WHERE provider = ?",
                (fam,),
            ).fetchone()
            return dict(row) if row else None

    def set_provider_operational_state(
        self,
        provider: str,
        cooldown_until_utc: Optional[str] = None,
        last_request_utc: Optional[str] = None,
        last_status: str = "",
        last_http_status: Optional[int] = None,
        error_kind: str = "",
        reason: str = "",
        cred_fingerprint: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Persist minimal operational cooldown/pacing state (never stores restricted API payloads or raw keys)."""
        fam = canonical_provider_family(provider)
        now_dt = _norm_utc(now_utc)
        now = _utc_iso(now_dt)

        with self._get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM provider_operational_state WHERE provider = ?",
                (fam,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO provider_operational_state (
                        provider, cooldown_until_utc, last_request_utc,
                        last_status, last_http_status, error_kind, reason, cred_fingerprint, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fam,
                        cooldown_until_utc or "",
                        last_request_utc or "",
                        last_status or "",
                        last_http_status,
                        error_kind or "",
                        (reason or "")[:300],
                        cred_fingerprint or "",
                        now,
                    ),
                )
            else:
                new_cd = cooldown_until_utc if cooldown_until_utc is not None else (existing["cooldown_until_utc"] or "")
                new_lr = last_request_utc if last_request_utc is not None else (existing["last_request_utc"] or "")
                new_st = last_status if last_status else (existing["last_status"] or "")
                new_http = last_http_status if last_http_status is not None else existing["last_http_status"]
                new_ek = error_kind if cooldown_until_utc is not None or error_kind else (existing["error_kind"] or "")
                new_rsn = (reason[:300] if (cooldown_until_utc is not None or reason) else (existing["reason"] or ""))
                ex_fp = existing["cred_fingerprint"] if "cred_fingerprint" in existing.keys() else ""
                new_fp = cred_fingerprint if cred_fingerprint is not None else (ex_fp or "")
                conn.execute(
                    """
                    UPDATE provider_operational_state SET
                        cooldown_until_utc = ?,
                        last_request_utc = ?,
                        last_status = ?,
                        last_http_status = ?,
                        error_kind = ?,
                        reason = ?,
                        cred_fingerprint = ?,
                        updated_utc = ?
                    WHERE provider = ?
                    """,
                    (new_cd, new_lr, new_st, new_http, new_ek, new_rsn, new_fp, now, fam),
                )

    def clear_provider_quota_block(self, provider: str) -> int:
        """
        Clear a confirmed unknown quota block on `provider`, reset breaker/server deadline rows,
        reset enrichment attempt counters for `provider`, and re-open non-quarantined tracks that
        were parked in `unresolved` solely due to `quota_exceeded` on `provider`.
        """
        fam = canonical_provider_family(provider)
        now = _utc_iso()
        requeued = 0
        with self._get_connection() as conn:
            self.set_provider_operational_state(
                fam,
                cooldown_until_utc="",
                last_status="ok",
                error_kind="",
                reason="",
            )
            has_brk = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_breakers'"
            ).fetchone()
            if has_brk:
                conn.execute("DELETE FROM provider_breakers WHERE provider = ?", (fam,))
                conn.execute("DELETE FROM provider_server_deadlines WHERE provider = ?", (fam,))
                conn.execute("UPDATE enrichment_work SET attempts = 0, due_utc = '' WHERE provider = ?", (fam,))
            rows = conn.execute(
                """
                SELECT file_id, provider_calls_json FROM tracks
                WHERE quarantined = 0 AND research_status = 'unresolved'
                """
            ).fetchall()
            still_blocked = {
                r["provider"]
                for r in conn.execute(
                    "SELECT provider FROM provider_operational_state WHERE last_status IN ('auth_error','quota_exceeded','unsupported_endpoint') AND provider != ?",
                    (fam,),
                ).fetchall()
            }
            for row in rows:
                try:
                    audit = json.loads(row["provider_calls_json"] or "{}")
                except ValueError:
                    continue
                if not isinstance(audit, dict):
                    continue
                had_cleared_quota = False
                other_hard = False
                for p_key, p_val in audit.items():
                    if p_key == "_meta" or not isinstance(p_val, dict):
                        continue
                    pfam = canonical_provider_family(p_key)
                    st = str(p_val.get("status") or "").strip().lower()
                    if pfam == fam and st == "quota_exceeded":
                        had_cleared_quota = True
                    elif st in ("auth_error", "unsupported_endpoint") or (st == "quota_exceeded" and pfam in still_blocked):
                        other_hard = True
                if had_cleared_quota and not other_hard:
                    conn.execute(
                        """
                        UPDATE tracks
                        SET research_status = 'retryable_failure',
                            research_incomplete = 1,
                            research_attempts = CASE WHEN research_attempts >= 3 THEN 2 ELSE research_attempts END,
                            research_next_retry_utc = '',
                            research_error = ?,
                            research_last_utc = ?
                        WHERE file_id = ?
                        """,
                        (f"Quota reset confirmed for {fam}; queued for retry", now, row["file_id"]),
                    )
                    requeued += 1
        return requeued

    def get_all_provider_operational_states(
        self,
        now_utc: Optional[datetime] = None,
        active_only: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """Inspect persisted provider cooldowns and remaining wait seconds."""
        now_dt = _norm_utc(now_utc)
        out: Dict[str, Dict[str, Any]] = {}
        with self._get_connection() as conn:
            has_pos = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_operational_state'"
            ).fetchone()
            if not has_pos:
                return out
            rows = conn.execute("SELECT * FROM provider_operational_state ORDER BY provider ASC").fetchall()
        for r in rows:
            d = dict(r)
            rem = 0.0
            cd_raw = str(d.get("cooldown_until_utc") or "").strip()
            if cd_raw:
                try:
                    cd_dt = _norm_utc(datetime.fromisoformat(cd_raw.replace("Z", "+00:00")))
                    rem = max(0.0, (cd_dt - now_dt).total_seconds())
                except ValueError:
                    rem = 0.0
            d["remaining_cooldown_seconds"] = round(rem, 1)
            d["cooldown_active"] = rem > 0.0
            if active_only and not d["cooldown_active"]:
                continue
            out[str(d["provider"])] = d
        return out

    def get_cache(
        self,
        provider: str,
        cache_key: str,
        now_utc: Optional[datetime] = None,
    ) -> Optional[Any]:
        """Retrieve cached provider response only if within UTC TTL window."""
        ref_now = _norm_utc(now_utc)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT response_json, created_utc, ttl_seconds FROM provider_cache WHERE provider = ? AND cache_key = ?",
                (provider, cache_key),
            ).fetchone()
            if not row:
                return None
            ttl = int(row["ttl_seconds"] or 0)
            if ttl <= 0:
                return None
            try:
                created_raw = str(row["created_utc"]).replace("Z", "+00:00")
                created_dt = datetime.fromisoformat(created_raw)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                if (ref_now - created_dt).total_seconds() > ttl:
                    return None
            except ValueError:
                return None
            return json.loads(row["response_json"])

    def set_cache(
        self,
        provider: str,
        cache_key: str,
        data: Any,
        ttl_seconds: int = 86400,
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Cache provider response with UTC timestamp and explicit TTL."""
        if ttl_seconds <= 0:
            return
        ref_now = _norm_utc(now_utc)
        now = _utc_iso(ref_now)
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO provider_cache (provider, cache_key, response_json, created_utc, ttl_seconds)
                VALUES (?, ?, ?, ?, ?)
                """,
                (provider, cache_key, json.dumps(data), now, int(ttl_seconds)),
            )

    # --- Selective Dry-Run-First Research Recovery ---

    def inspect_or_apply_research_recovery(
        self,
        configured_providers: Optional[Set[str]] = None,
        apply: bool = False,
        verified_backup_path: Optional[Path] = None,
        create_backup: bool = False,
        max_attempts: int = 3,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Inspect (dry-run default) or transactionally re-queue live, non-quarantined, current-content
        tracks stranded in no_match/partial/success or exhausted attempts due to demonstrable
        transient/cooldown/budget provider failures in provider_calls_json.
        - Reports ambiguous historical records separately without resetting them.
        - Never alters quarantined, non-live, stale, or permanent_unsupported records.
        - Preserves all stored candidates and hydration metadata.
        - Requires a verified SQLite backup (--create-backup or --backup-file) when apply=True.
        - Respects active provider cooldowns and is strictly idempotent.
        """
        now_dt = _norm_utc(now_utc)
        now_iso = _utc_iso(now_dt)
        cfg_families = {canonical_provider_family(p) for p in (configured_providers or set()) if p}

        active_cooldowns = self.get_all_provider_operational_states(now_utc=now_dt, active_only=True)

        counts: Dict[str, int] = {
            "total_records_inspected": 0,
            "excluded_quarantined_or_nonlive": 0,
            "excluded_permanent_unsupported": 0,
            "excluded_stale_or_version_mismatch": 0,
            "excluded_missing_identity": 0,
            "already_queued_or_recovered": 0,
            "clean_completed_no_action": 0,
            "recoverable_total": 0,
            "ambiguous_total": 0,
            "applied_count": 0,
        }
        recoverable_reasons: Dict[str, int] = {}
        ambiguous_reasons: Dict[str, int] = {}
        recoverable_items: List[Dict[str, Any]] = []
        ambiguous_items: List[Dict[str, Any]] = []

        with self._get_connection() as conn:
            all_rows = conn.execute("SELECT * FROM tracks ORDER BY file_id ASC").fetchall()
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            active_dest_ids = (
                {
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT file_id FROM root_membership WHERE role = 'destination'"
                    ).fetchall()
                }
                if has_rm
                else set()
            )
            active_hard_quota_fams = {
                r["provider"]
                for r in conn.execute(
                    "SELECT provider FROM provider_operational_state WHERE last_status = 'quota_exceeded'"
                ).fetchall()
            }
            cand_counts = {
                r["file_id"]: int(r["cnt"])
                for r in conn.execute(
                    "SELECT file_id, COUNT(*) AS cnt FROM candidates WHERE COALESCE(is_stale, 0) = 0 GROUP BY file_id"
                ).fetchall()
            }
            verified_ids = {
                r["file_id"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT file_id FROM candidates
                    WHERE COALESCE(is_stale, 0) = 0
                      AND verification IN ('ISRC supported', 'Duration supported')
                      AND COALESCE(source_family, '') != 'wikidata'
                    """
                ).fetchall()
            }

        for row in all_rows:
            counts["total_records_inspected"] += 1
            fid = str(row["file_id"] or "")
            is_active_member = bool(row["is_live_source"]) or (fid in active_dest_ids)
            if not is_active_member or bool(row["quarantined"]):
                counts["excluded_quarantined_or_nonlive"] += 1
                continue
            r_status = str(row["research_status"] or "pending")
            h_status = str(row["hydration_status"] or "pending")
            if r_status == "permanent_unsupported" or h_status == "permanent_unsupported":
                counts["excluded_permanent_unsupported"] += 1
                continue
            r_ver = str(row["research_version"] or "")
            t_ver = str(row["version"] or "")
            if bool(row["content_stale"]) or (r_ver and t_ver and r_ver != t_ver):
                counts["excluded_stale_or_version_mismatch"] += 1
                continue
            artist = str(row["artist"] or "").strip()
            title = str(row["title"] or "").strip()
            if not (artist and title):
                counts["excluded_missing_identity"] += 1
                continue

            attempts = int(row["research_attempts"] or 0)
            incomplete_flag = bool(row["research_incomplete"]) if "research_incomplete" in row.keys() else False

            # Already in normal research queue (pending, due/deferred retryable < max_attempts, or already marked incomplete < max_attempts)
            if (
                r_status == "pending"
                or (r_status == "retryable_failure" and attempts < max_attempts)
                or (incomplete_flag and r_status != "unresolved" and attempts < max_attempts)
            ):
                counts["already_queued_or_recovered"] += 1
                continue

            raw_audit = str(row["provider_calls_json"] or "").strip()
            if not raw_audit or raw_audit == "{}":
                amb_reason = "ambiguous_missing_or_legacy_audit"
                counts["ambiguous_total"] += 1
                ambiguous_reasons[amb_reason] = ambiguous_reasons.get(amb_reason, 0) + 1
                ambiguous_items.append(
                    {
                        "file_id": fid,
                        "name": row["name"] or "",
                        "research_status": r_status,
                        "attempts": attempts,
                        "reason": amb_reason,
                    }
                )
                continue

            try:
                parsed_audit = json.loads(raw_audit)
            except ValueError:
                amb_reason = "ambiguous_corrupt_audit_json"
                counts["ambiguous_total"] += 1
                ambiguous_reasons[amb_reason] = ambiguous_reasons.get(amb_reason, 0) + 1
                ambiguous_items.append(
                    {
                        "file_id": fid,
                        "name": row["name"] or "",
                        "research_status": r_status,
                        "attempts": attempts,
                        "reason": amb_reason,
                    }
                )
                continue

            if not isinstance(parsed_audit, dict):
                amb_reason = "ambiguous_corrupt_audit_json"
                counts["ambiguous_total"] += 1
                ambiguous_reasons[amb_reason] = ambiguous_reasons.get(amb_reason, 0) + 1
                ambiguous_items.append(
                    {
                        "file_id": fid,
                        "name": row["name"] or "",
                        "research_status": r_status,
                        "attempts": attempts,
                        "reason": amb_reason,
                    }
                )
                continue

            failed_transient_fams: List[str] = []
            hard_blocked_fams: List[str] = []
            recorded_clean_fams: Set[str] = set()
            not_configured_fams: Set[str] = set()

            for p_key, p_val in parsed_audit.items():
                if p_key == "_meta" or not isinstance(p_val, dict):
                    continue
                fam = canonical_provider_family(p_key)
                if fam == "wikidata":
                    continue
                st_p = str(p_val.get("status") or "").strip().lower()
                alt_node = p_val.get("alternate_query")
                alt_st = str(alt_node.get("status") or "").strip().lower() if isinstance(alt_node, dict) else ""

                if st_p == "not_configured":
                    not_configured_fams.add(fam)
                    continue

                if (
                    st_p in _RECOVERABLE_PROVIDER_STATUSES
                    or st_p == "deferred_primary_incomplete"
                    or alt_st in (_RECOVERABLE_PROVIDER_STATUSES | {"skipped_cooldown_or_budget"})
                    or (st_p == "quota_exceeded" and fam not in active_hard_quota_fams)
                    or (p_val.get("lookup_completed") is False and p_val.get("retryable") is True)
                ):
                    failed_transient_fams.append(fam)
                elif st_p in _HARD_BLOCKED_PROVIDER_STATUSES or alt_st in _HARD_BLOCKED_PROVIDER_STATUSES:
                    hard_blocked_fams.append(fam)
                elif st_p in ("ok", "empty"):
                    recorded_clean_fams.add(fam)

            if failed_transient_fams:
                if r_status == "retryable_failure" and attempts >= max_attempts:
                    rec_reason = "recoverable_exhausted_attempts"
                elif r_status == "no_match":
                    rec_reason = "recoverable_no_match_incomplete_audit"
                elif r_status == "partial":
                    rec_reason = "recoverable_partial_incomplete_audit"
                elif r_status == "success":
                    rec_reason = "recoverable_success_incomplete_audit"
                else:
                    rec_reason = f"recoverable_{r_status}_incomplete_audit"

                # Respect active cooldowns: if all failed providers for this track are cooling down, defer until earliest expiry
                cd_deadlines = [
                    str(active_cooldowns[f]["cooldown_until_utc"])
                    for f in failed_transient_fams
                    if f in active_cooldowns and active_cooldowns[f].get("cooldown_until_utc")
                ]
                next_retry_for_track = (
                    min(cd_deadlines) if (cd_deadlines and len(cd_deadlines) == len(failed_transient_fams)) else ""
                )

                counts["recoverable_total"] += 1
                recoverable_reasons[rec_reason] = recoverable_reasons.get(rec_reason, 0) + 1
                recoverable_items.append(
                    {
                        "file_id": fid,
                        "name": row["name"] or "",
                        "prior_status": r_status,
                        "prior_attempts": attempts,
                        "preserved_candidates": cand_counts.get(fid, 0),
                        "has_verified_recording": fid in verified_ids,
                        "failed_providers": sorted(set(failed_transient_fams)),
                        "next_retry_utc": next_retry_for_track,
                        "reason": rec_reason,
                        "_audit": parsed_audit,
                    }
                )
                continue

            # Not demonstrably transient-failed -> check historical/config ambiguities
            if hard_blocked_fams or r_status == "unresolved":
                amb_reason = "ambiguous_hard_blocked_provider_audit"
                counts["ambiguous_total"] += 1
                ambiguous_reasons[amb_reason] = ambiguous_reasons.get(amb_reason, 0) + 1
                ambiguous_items.append(
                    {
                        "file_id": fid,
                        "name": row["name"] or "",
                        "research_status": r_status,
                        "attempts": attempts,
                        "blocked_providers": sorted(set(hard_blocked_fams)),
                        "reason": amb_reason,
                    }
                )
                continue

            has_v202_meta = isinstance(parsed_audit.get("_meta"), dict)
            id_conf = str(row["identity_confidence"] or "")
            if (
                not has_v202_meta
                and id_conf == "filename_ambiguous"
                and (r_status == "no_match" or (r_status == "partial" and fid not in verified_ids))
            ):
                amb_reason = "ambiguous_v201_unrecorded_alt_orientation"
                counts["ambiguous_total"] += 1
                ambiguous_reasons[amb_reason] = ambiguous_reasons.get(amb_reason, 0) + 1
                ambiguous_items.append(
                    {
                        "file_id": fid,
                        "name": row["name"] or "",
                        "research_status": r_status,
                        "attempts": attempts,
                        "reason": amb_reason,
                    }
                )
                continue

            newly_cfg = cfg_families - recorded_clean_fams
            if newly_cfg and (newly_cfg & not_configured_fams or not has_v202_meta):
                # Only report if at least one currently configured catalogue provider was not_configured/absent then
                missing_then = [f for f in sorted(cfg_families) if f not in recorded_clean_fams]
                if missing_then:
                    amb_reason = "ambiguous_newly_configured_provider"
                    counts["ambiguous_total"] += 1
                    ambiguous_reasons[amb_reason] = ambiguous_reasons.get(amb_reason, 0) + 1
                    ambiguous_items.append(
                        {
                            "file_id": fid,
                            "name": row["name"] or "",
                            "research_status": r_status,
                            "attempts": attempts,
                            "unqueried_configured_providers": missing_then,
                            "reason": amb_reason,
                        }
                    )
                    continue

            counts["clean_completed_no_action"] += 1

        used_backup_str = ""
        if apply:
            if create_backup:
                created_bak = self.create_verified_backup(label="pre_v202_recovery")
                used_backup_str = str(created_bak)
            elif verified_backup_path is not None:
                bpath = Path(verified_backup_path).expanduser().resolve()
                if not bpath.exists() or bpath.stat().st_size == 0:
                    raise DatabaseMigrationError(f"Verified backup file does not exist or is empty: {bpath}")
                if bpath == self.db_path.resolve():
                    raise DatabaseMigrationError("Backup path must be a separate SQLite backup file, not the active database.")
                with sqlite3.connect(str(bpath), timeout=30.0) as bconn:
                    ok, msg = self._check_connection_integrity(bconn)
                    if not ok:
                        raise DatabaseMigrationError(f"Backup failed PRAGMA integrity_check ({msg}): {bpath}")
                    tbl_row = bconn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='tracks'"
                    ).fetchone()
                    if not tbl_row:
                        raise DatabaseMigrationError(f"Backup file lacks 'tracks' table: {bpath}")
                used_backup_str = str(bpath)
            else:
                raise DatabaseMigrationError(
                    "Refusing to apply research recovery without a verified backup. "
                    "Pass --create-backup or --backup-file <VERIFIED_SQLITE_BACKUP>."
                )

            if recoverable_items:
                conn = self._get_connection(isolation_level=None)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for item in recoverable_items:
                        fid = item["file_id"]
                        has_cands = item["preserved_candidates"] > 0
                        has_ver = item["has_verified_recording"]
                        new_status = (
                            "success" if has_ver else ("partial" if has_cands else "retryable_failure")
                        )
                        audit_copy = dict(item["_audit"])
                        meta_node = dict(audit_copy.get("_meta")) if isinstance(audit_copy.get("_meta"), dict) else {}
                        meta_node["recovered_in_v202_utc"] = now_iso
                        meta_node["prior_status_before_recovery"] = item["prior_status"]
                        meta_node["prior_attempts_before_recovery"] = item["prior_attempts"]
                        audit_copy["_meta"] = meta_node

                        conn.execute(
                            """
                            UPDATE tracks SET
                                research_status = ?,
                                research_incomplete = 1,
                                research_attempts = 0,
                                research_next_retry_utc = ?,
                                research_error = ?,
                                provider_calls_json = ?
                            WHERE file_id = ?
                              AND quarantined = 0
                              AND research_status != 'permanent_unsupported'
                            """,
                            (
                                new_status,
                                item["next_retry_utc"],
                                f"Selective recovery ({item['reason']}); candidates preserved",
                                json.dumps(audit_copy, sort_keys=True),
                                fid,
                            ),
                        )
                        counts["applied_count"] += 1

                    conn.execute(
                        "INSERT INTO audit_log (event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                        (
                            "RESEARCH_SELECTIVE_RECOVERY",
                            None,
                            json.dumps(
                                {
                                    "applied_count": counts["applied_count"],
                                    "reasons": recoverable_reasons,
                                    "backup_verified": used_backup_str,
                                }
                            ),
                            now_iso,
                        ),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()

        # Strip internal _audit dict before returning public report
        clean_recoverable = [{k: v for k, v in it.items() if k != "_audit"} for it in recoverable_items]
        return {
            "mode": "applied" if apply else "dry_run_preview",
            "verified_backup": used_backup_str,
            "counts": counts,
            "recoverable_reasons": recoverable_reasons,
            "ambiguous_reasons": ambiguous_reasons,
            "active_provider_cooldowns": active_cooldowns,
            "recoverable_tracks": clean_recoverable,
            "ambiguous_tracks": ambiguous_items,
        }

    # --- Local Read-Only Diagnostic Summary (Zero Network Calls) ---

    def research_scope_report(
        self,
        include_title_only: bool = False,
        max_attempts: int = 3,
        now_utc: Optional[datetime] = None,
        sample_limit: int = 10,
    ) -> Dict[str, Any]:
        """
        Read-only reconciliation of the inventory scope used by research (zero network calls).

        Every stored track lands in exactly one mutually exclusive bucket, so the bucket counts sum
        to `total_records`. This answers "why does research cover N of M records?" without assuming
        that the difference is a bug or that every destination record should be researched.
        """
        now_dt = _norm_utc(now_utc)
        now = _utc_iso(now_dt)
        with self._get_connection() as conn:
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            roles_sql = (
                "(SELECT GROUP_CONCAT(DISTINCT rm.role) FROM root_membership rm WHERE rm.file_id = t.file_id)"
                if has_rm
                else "NULL"
            )
            rows = conn.execute(
                f"""
                SELECT t.file_id, t.name, t.is_live_source, t.quarantined, t.content_stale,
                       t.record_origin, t.artist, t.title, t.identity_confidence,
                       t.filename_title_hint, t.research_status, t.research_attempts,
                       t.research_incomplete, t.research_next_retry_utc, t.research_version, t.version,
                       {roles_sql} AS roles
                FROM tracks t
                """
            ).fetchall()
            src_ids = (
                int(
                    conn.execute(
                        "SELECT COUNT(DISTINCT file_id) FROM root_membership WHERE role = 'source'"
                    ).fetchone()[0]
                )
                if has_rm
                else 0
            )
            dst_ids = (
                int(
                    conn.execute(
                        "SELECT COUNT(DISTINCT file_id) FROM root_membership WHERE role = 'destination'"
                    ).fetchone()[0]
                )
                if has_rm
                else 0
            )
            uniq_ids = (
                int(conn.execute("SELECT COUNT(DISTINCT file_id) FROM root_membership").fetchone()[0])
                if has_rm
                else int(conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])
            )
            ovl_ids = (
                int(
                    conn.execute(
                        """SELECT COUNT(*) FROM (SELECT file_id FROM root_membership
                           GROUP BY file_id HAVING COUNT(DISTINCT role) > 1)"""
                    ).fetchone()[0]
                )
                if has_rm
                else 0
            )

        buckets: Dict[str, int] = {}
        samples: Dict[str, List[str]] = {}
        destination_status: Dict[str, int] = {}
        research_buckets = (
            "live_source_researched_complete",
            "live_source_eligible_due",
            "live_source_deferred_retry",
            "live_source_exhausted_retry",
            "live_source_unresolved_blocked",
        )

        live_source_rows = 0
        live_source_with_identity = 0

        sample_cap = max(0, int(sample_limit))

        def _bucket(name: str, row: sqlite3.Row) -> None:
            buckets[name] = buckets.get(name, 0) + 1
            if len(samples.setdefault(name, [])) < sample_cap:
                samples[name].append(str(row["file_id"]))

        for r in rows:
            live = bool(int(r["is_live_source"] or 0))
            quarantined = bool(int(r["quarantined"] or 0))
            stale = bool(int(r["content_stale"] or 0))
            artist = str(r["artist"] or "").strip()
            title = str(r["title"] or "").strip()
            has_identity = bool(artist and title)
            roles = {p.strip() for p in str(r["roles"] or "").split(",") if p.strip()}

            if quarantined:
                _bucket("quarantined", r)
                continue
            if str(r["record_origin"] or "") == "checkpoint_import":
                _bucket("checkpoint_import_only", r)
                continue
            if not roles:
                _bucket("local_record_without_root_membership", r)
                continue
            if live:
                live_source_rows += 1
                if has_identity:
                    live_source_with_identity += 1
            if live and stale:
                _bucket("live_source_stale", r)
                continue
            if live and not has_identity:
                title_hint = bool(
                    str(r["identity_confidence"] or "") == "title_only"
                    or str(r["filename_title_hint"] or "").strip()
                )
                if title_hint and include_title_only:
                    _bucket("live_source_title_only_included", r)
                elif title_hint:
                    _bucket("live_source_title_only_excluded", r)
                else:
                    _bucket("live_source_missing_identity", r)
                continue
            status = str(r["research_status"] or "pending")
            attempts = int(r["research_attempts"] or 0)
            incomplete = bool(r["research_incomplete"])
            next_retry = str(r["research_next_retry_utc"] or "").strip()
            ver_mismatch = bool(
                r["research_version"] and r["version"] and r["research_version"] != r["version"]
            )
            if not live:
                _bucket("destination_only_not_research_scope", r)
                destination_status[status] = destination_status.get(status, 0) + 1
                continue
            if ver_mismatch:
                _bucket("live_source_eligible_due", r)
            elif status == "unresolved":
                _bucket("live_source_unresolved_blocked", r)
            elif status == "pending":
                _bucket(
                    "live_source_deferred_retry" if (next_retry and next_retry > now) else "live_source_eligible_due",
                    r,
                )
            elif status == "retryable_failure" or incomplete:
                if attempts >= max_attempts:
                    _bucket("live_source_exhausted_retry", r)
                else:
                    _bucket(
                        "live_source_deferred_retry" if (next_retry and next_retry > now) else "live_source_eligible_due",
                        r,
                    )
            elif status in ("success", "partial", "no_match"):
                _bucket("live_source_researched_complete", r)
            else:
                _bucket("live_source_other_status", r)

        total = len(rows)
        bucket_total = sum(buckets.values())
        return {
            "total_records": total,
            "unique_library_file_ids": uniq_ids,
            "source_membership_file_ids": src_ids,
            "destination_membership_file_ids": dst_ids,
            "overlapping_root_file_ids": ovl_ids,
            "live_source_records": live_source_rows,
            "live_source_with_identity": live_source_with_identity,
            "live_source_research_outcomes": {
                name: buckets.get(name, 0) for name in research_buckets if buckets.get(name, 0)
            },
            "buckets": buckets,
            "bucket_samples": samples,
            "destination_research_status": destination_status,
            "include_title_only": bool(include_title_only),
            "reconciles": bucket_total == total,
            "bucket_total": bucket_total,
            "notes": [
                "Research eligibility is root-agnostic (v2.1.7.3): 'run --scope all' selects source and "
                "Vault records through the same predicates, and a Vault file is not assumed complete "
                "because of where it sits.",
                "These source buckets describe the source root only; use "
                "`get_research_work_breakdown()` for the reconciled source/Vault totals.",
                "`unique_library_file_ids` counts source + destination membership and is therefore larger "
                "than either root on its own; the difference is overlap, never missing research.",
                "Offline inspection of all inventory: 'musicvault replay-research --scope all'.",
            ],
        }

    def get_last_research_run_summary(self, max_rows: int = 5000) -> Dict[str, Any]:
        """
        Aggregate the most recent research batch from persisted per-track audit (read-only).

        The batch watermark is the newest `research_last_utc`; only rows stamped with that instant are
        counted, so this describes one run rather than the lifetime history of the library.
        """
        now = _utc_iso()
        out: Dict[str, Any] = {
            "watermark_utc": "",
            "tracks": 0,
            "track_status": {},
            "provider_outcomes": {},
            "errors": {},
            "next_retry_utc": "",
            "future_retry_count": 0,
            "stale_past_retry_count": 0,
            "persisted_attempts": 0,
            "truncated": False,
        }
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT MAX(research_last_utc) FROM tracks WHERE COALESCE(research_last_utc, '') != ''"
            ).fetchone()
            watermark = str(row[0] or "") if row else ""
            if not watermark:
                return out
            rows = conn.execute(
                """
                SELECT research_status, research_error, provider_calls_json,
                       research_next_retry_utc, research_incomplete, research_attempts
                FROM tracks WHERE research_last_utc = ? LIMIT ?
                """,
                (watermark, int(max_rows)),
            ).fetchall()
            total = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE research_last_utc = ?", (watermark,)
            ).fetchone()[0]
        out["watermark_utc"] = watermark
        out["tracks"] = int(total or 0)
        out["truncated"] = int(total or 0) > len(rows)
        future_retries: List[str] = []
        for r in rows:
            st = str(r["research_status"] or "pending")
            out["track_status"][st] = out["track_status"].get(st, 0) + 1
            err = str(r["research_error"] or "").strip()
            if err:
                out["errors"][err] = out["errors"].get(err, 0) + 1
            nr = str(r["research_next_retry_utc"] or "").strip()
            if nr:
                # A retry deadline that has already passed is history, not the next retry. Mixing
                # past and future stamps reported a five-day-old instant as "next retry".
                if nr > now:
                    future_retries.append(nr)
                    out["future_retry_count"] += 1
                else:
                    out["stale_past_retry_count"] += 1
            out["persisted_attempts"] += int(r["research_attempts"] or 0)
            raw = r["provider_calls_json"]
            if not raw:
                continue
            try:
                audit = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(audit, dict):
                continue
            for name, entry in audit.items():
                if name == "_meta" or not isinstance(entry, dict):
                    continue
                status = str(entry.get("status") or "unknown")
                fam = out["provider_outcomes"].setdefault(name, {})
                fam[status] = fam.get(status, 0) + 1
        out["next_retry_utc"] = min(future_retries) if future_retries else ""
        return out

    def get_inventory_summary(self) -> Dict[str, Any]:
        """Compute local database diagnostic counts with zero network calls."""
        with self._get_connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            live = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE is_live_source = 1 AND quarantined = 0"
            ).fetchone()[0]
            quarantined = conn.execute("SELECT COUNT(*) FROM tracks WHERE quarantined = 1").fetchone()[0]
            checkpoint_only = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE record_origin = 'checkpoint_import' AND quarantined = 1"
            ).fetchone()[0]
            stale = conn.execute(
                "SELECT COUNT(*) FROM tracks WHERE is_live_source = 1 AND quarantined = 0 AND content_stale = 1"
            ).fetchone()[0]

            live_complete = conn.execute(
                """
                SELECT COUNT(*) FROM tracks
                WHERE is_live_source = 1 AND quarantined = 0
                  AND TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != ''
                """
            ).fetchone()[0]
            live_incomplete = live - live_complete

            hyd_counts = {
                r["hydration_status"]: int(r["cnt"])
                for r in conn.execute(
                    """
                    SELECT hydration_status, COUNT(*) AS cnt FROM tracks
                    WHERE is_live_source = 1 AND quarantined = 0
                    GROUP BY hydration_status
                    """
                ).fetchall()
            }
            res_counts = {
                r["research_status"]: int(r["cnt"])
                for r in conn.execute(
                    """
                    SELECT research_status, COUNT(*) AS cnt FROM tracks
                    WHERE is_live_source = 1 AND quarantined = 0
                    GROUP BY research_status
                    """
                ).fetchall()
            }
            conf_counts = {
                (r["identity_confidence"] or "unresolved"): int(r["cnt"])
                for r in conn.execute(
                    """
                    SELECT identity_confidence, COUNT(*) AS cnt FROM tracks
                    WHERE is_live_source = 1 AND quarantined = 0
                    GROUP BY identity_confidence
                    """
                ).fetchall()
            }
            total_bytes = conn.execute(
                "SELECT COALESCE(SUM(hydration_bytes), 0) FROM tracks"
            ).fetchone()[0]
            eligible_hydration = conn.execute(
                """
                SELECT COUNT(*) FROM tracks
                WHERE is_live_source = 1 AND quarantined = 0
                  AND hydration_status != 'permanent_unsupported'
                  AND (
                      content_stale = 1
                      OR hydration_status = 'pending'
                      OR (hydration_status = 'retryable_failure' AND hydration_attempts < 4)
                      OR (
                          hydration_status IN ('partial', 'unresolved')
                          AND (
                              (version != '' AND hydration_version != version)
                              OR NOT (
                                  hydration_method LIKE 'embedded_ranged%'
                                  OR hydration_method LIKE 'embedded_full%'
                                  OR hydration_method LIKE 'full_download%'
                                  OR hydration_method = 'preserved_same_version'
                              )
                          )
                      )
                  )
                """
            ).fetchone()[0]
            # Read-only, root-agnostic research counts (v2.1.7.3): the same reconciled breakdown
            # `status`, `research-status` and `progress` report, so a status line can never disagree
            # with the scheduler about what is due.
            research_work = self.get_research_work_breakdown(scope="all")
            research_totals = research_work["totals"]
            eligible_research = int(research_totals["pending_due"]) + int(
                research_totals["legacy_zero_attempt"]
            )
            incomplete_research_cnt = int(research_totals["pending_due"]) + int(
                research_totals["deferred_future"]
            )
            conflicts_cnt = conn.execute(
                "SELECT COUNT(*) FROM metadata_conflicts WHERE resolved = 0"
            ).fetchone()[0]
            stale_cands_cnt = conn.execute(
                "SELECT COUNT(*) FROM candidates WHERE COALESCE(is_stale, 0) = 1"
            ).fetchone()[0]
            last_scan_row = conn.execute(
                "SELECT * FROM scan_runs ORDER BY scan_id DESC LIMIT 1"
            ).fetchone()
            mig_row = conn.execute(
                "SELECT * FROM schema_migrations ORDER BY version DESC LIMIT 1"
            ).fetchone()
            has_rm = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='root_membership'"
            ).fetchone()
            if has_rm:
                src_mem = conn.execute(
                    "SELECT COUNT(DISTINCT file_id) FROM root_membership WHERE role = 'source'"
                ).fetchone()[0]
                dst_mem = conn.execute(
                    "SELECT COUNT(DISTINCT file_id) FROM root_membership WHERE role = 'destination'"
                ).fetchone()[0]
                uniq_mem = conn.execute(
                    "SELECT COUNT(DISTINCT file_id) FROM root_membership"
                ).fetchone()[0]
                ovl_mem = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT file_id FROM root_membership GROUP BY file_id HAVING COUNT(DISTINCT role) > 1)"
                ).fetchone()[0]
            else:
                src_mem, dst_mem, uniq_mem, ovl_mem = int(live), 0, int(live), 0

            return {
                "schema_version": int(mig_row["version"]) if mig_row else 1,
                "last_migration_backup": (mig_row["backup_path"] or "") if mig_row else "",
                "total_records": int(total),
                "live_source_tracks": int(live),
                "source_membership_tracks": int(src_mem),
                "destination_tracks": int(dst_mem),
                "unique_library_tracks": int(uniq_mem),
                "overlapping_root_tracks": int(ovl_mem),
                "quarantined_records": int(quarantined),
                "checkpoint_only_records": int(checkpoint_only),
                "stale_live_tracks": int(stale),
                "live_ready_identity": int(live_complete),
                "live_missing_identity": int(live_incomplete),
                "eligible_for_hydration": int(eligible_hydration),
                "eligible_for_research": int(eligible_research),
                "incomplete_research_tracks": int(incomplete_research_cnt),
                "active_provider_cooldowns": self.get_all_provider_operational_states(active_only=True),
                "hydration_status_counts": hyd_counts,
                "research_status_counts": res_counts,
                "identity_confidence_counts": conf_counts,
                "total_hydration_bytes": int(total_bytes or 0),
                "unresolved_conflicts": int(conflicts_cnt),
                "archived_stale_candidates": int(stale_cands_cnt),
                "last_scan": dict(last_scan_row) if last_scan_row else None,
            }

    # --- Rollback Manifests ---

    def save_rollback_manifest(self, manifest_id: str, status: str, data: Dict[str, Any]) -> None:
        now = _utc_iso()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO rollback_manifests (manifest_id, status, created_utc, manifest_json)
                VALUES (?, ?, ?, ?)
                """,
                (manifest_id, status, now, json.dumps(data)),
            )

    def get_rollback_manifest(self, manifest_id: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT manifest_json FROM rollback_manifests WHERE manifest_id = ?", (manifest_id,)
            ).fetchone()
            return json.loads(row["manifest_json"]) if row else None

    def list_rollback_manifests(self) -> List[Tuple[str, str, str]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT manifest_id, status, created_utc FROM rollback_manifests ORDER BY created_utc DESC"
            ).fetchall()
            return [(r["manifest_id"], r["status"], r["created_utc"]) for r in rows]

    # --- First-Party Local Acoustic Analyses ---

    def save_acoustic_analysis(self, res: Dict[str, Any]) -> None:
        self._ensure_additive_v3_extensions()
        now = _utc_iso()
        with self._get_connection() as conn, conn:
            conn.execute(
                """
                INSERT INTO acoustic_analyses (
                    file_id, content_version, status, raw_bpm, bpm, bpm_confidence, bpm_reason,
                    octave_corrected, bpm_prominence, bpm_window_spread,
                    raw_key, key, key_confidence, key_reason, key_correlation, key_margin,
                    seconds_analyzed, windows_analyzed, bytes_transferred, analysis_ms,
                    decode_method, error_text, analyzed_utc,
                    analyzer_version, range_requests, hydration_bytes,
                    embedded_bpm_ref, embedded_key_ref, bpm_disagreement, key_disagreement
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_id) DO UPDATE SET
                    content_version=excluded.content_version,
                    status=excluded.status,
                    raw_bpm=excluded.raw_bpm,
                    bpm=excluded.bpm,
                    bpm_confidence=excluded.bpm_confidence,
                    bpm_reason=excluded.bpm_reason,
                    octave_corrected=excluded.octave_corrected,
                    bpm_prominence=excluded.bpm_prominence,
                    bpm_window_spread=excluded.bpm_window_spread,
                    raw_key=excluded.raw_key,
                    key=excluded.key,
                    key_confidence=excluded.key_confidence,
                    key_reason=excluded.key_reason,
                    key_correlation=excluded.key_correlation,
                    key_margin=excluded.key_margin,
                    seconds_analyzed=excluded.seconds_analyzed,
                    windows_analyzed=excluded.windows_analyzed,
                    bytes_transferred=excluded.bytes_transferred,
                    analysis_ms=excluded.analysis_ms,
                    decode_method=excluded.decode_method,
                    error_text=excluded.error_text,
                    analyzed_utc=excluded.analyzed_utc,
                    analyzer_version=excluded.analyzer_version,
                    range_requests=excluded.range_requests,
                    hydration_bytes=excluded.hydration_bytes,
                    embedded_bpm_ref=excluded.embedded_bpm_ref,
                    embedded_key_ref=excluded.embedded_key_ref,
                    bpm_disagreement=excluded.bpm_disagreement,
                    key_disagreement=excluded.key_disagreement
                """,
                (
                    str(res["file_id"]),
                    str(res.get("content_version") or ""),
                    str(res.get("status") or "completed"),
                    res.get("raw_bpm"),
                    res.get("bpm"),
                    str(res.get("bpm_confidence") or "LOW"),
                    str(res.get("bpm_reason") or ""),
                    int(bool(res.get("octave_corrected"))),
                    float(res.get("bpm_prominence") or 0.0),
                    res.get("bpm_window_spread"),
                    str(res.get("raw_key") or ""),
                    str(res.get("key") or ""),
                    str(res.get("key_confidence") or "LOW"),
                    str(res.get("key_reason") or ""),
                    float(res.get("key_correlation") or 0.0),
                    float(res.get("key_margin") or 0.0),
                    float(res.get("seconds_analyzed") or 0.0),
                    int(res.get("windows_analyzed") or 0),
                    int(res.get("bytes_transferred") or 0),
                    float(res.get("analysis_ms") or 0.0),
                    str(res.get("decode_method") or ""),
                    str(res.get("error_text") or ""),
                    now,
                    str(res.get("analyzer_version") or "1.0"),
                    int(res.get("range_requests") or 0),
                    int(res.get("hydration_bytes") or 0),
                    str(res.get("embedded_bpm_ref") or ""),
                    str(res.get("embedded_key_ref") or ""),
                    int(bool(res.get("bpm_disagreement"))),
                    int(bool(res.get("key_disagreement"))),
                ),
            )

    def get_acoustic_analysis(self, file_id: str) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM acoustic_analyses WHERE file_id = ?", (file_id,)).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------------------------
    # Full-library validation ledger (additive v3 tables; older builds simply ignore them)
    # ------------------------------------------------------------------------------------

    def start_validation_run(
        self,
        *,
        scope: str,
        mode: str,
        selection: Optional[Dict[str, Any]] = None,
        resume: bool = False,
    ) -> int:
        """Open (or re-open) a durable validation run. Additive only; never touches track evidence."""
        self._ensure_additive_v3_extensions()
        now = _utc_iso()
        with self._get_connection() as conn, conn:
            if resume:
                row = conn.execute(
                    """
                    SELECT run_id FROM validation_runs
                    WHERE scope = ? AND status IN ('running', 'interrupted')
                    ORDER BY run_id DESC LIMIT 1
                    """,
                    (scope,),
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE validation_runs SET status='running', updated_utc=? WHERE run_id=?",
                        (now, int(row["run_id"])),
                    )
                    return int(row["run_id"])
            cursor = conn.execute(
                """
                INSERT INTO validation_runs(scope, mode, status, selection_json, summary_json, started_utc, updated_utc)
                VALUES (?, ?, 'running', ?, '{}', ?, ?)
                """,
                (scope, mode, json.dumps(selection or {}, sort_keys=True), now, now),
            )
            return int(cursor.lastrowid)

    def save_validation_work(
        self,
        run_id: int,
        entries: Any,
    ) -> None:
        """Upsert per-track/per-stage validation checkpoints (idempotent, bounded)."""
        now = _utc_iso()
        rows = [
            (
                int(run_id),
                str(file_id),
                str(stage),
                str(status),
                json.dumps(detail or {}, sort_keys=True, default=str),
                now,
            )
            for file_id, stage, status, detail in entries
        ]
        if not rows:
            return
        with self._get_connection() as conn, conn:
            conn.executemany(
                """
                INSERT INTO validation_work(run_id, file_id, stage, status, detail_json, updated_utc)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, file_id, stage) DO UPDATE SET
                    status=excluded.status,
                    detail_json=excluded.detail_json,
                    updated_utc=excluded.updated_utc
                """,
                rows,
            )

    def finish_validation_run(self, run_id: int, *, status: str, summary: Optional[Dict[str, Any]] = None) -> None:
        with self._get_connection() as conn, conn:
            conn.execute(
                "UPDATE validation_runs SET status=?, summary_json=?, updated_utc=? WHERE run_id=?",
                (
                    str(status),
                    json.dumps(summary or {}, sort_keys=True, default=str),
                    _utc_iso(),
                    int(run_id),
                ),
            )

    def get_validation_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM validation_runs WHERE run_id=?", (int(run_id),)).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["selection"] = json.loads(out.get("selection_json") or "{}")
            out["summary"] = json.loads(out.get("summary_json") or "{}")
            return out

    def get_validation_work(self, run_id: int) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM validation_work WHERE run_id=? ORDER BY file_id, stage",
                (int(run_id),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
            out.append(item)
        return out

