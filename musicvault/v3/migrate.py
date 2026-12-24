"""Legacy -> fresh V3 side-by-side migration, validation, comparison and cutover package.

Modes:
  dry-run            - inspect source, validate mappings, write nothing.
  migrate/staging    - create/continue a fresh V3 staging database.
  resume             - continue the first incomplete migration step.
  validate           - prove source/target accounting and integrity.
  compare            - prove deterministic (first/second run) state equality.
  cutover-preflight  - read-only hold/pass checks before any production switch.
  cutover            - explicit owner-confirmed V3 config switch (never runs unattended).

Legacy acoustic/analysis records are excluded from active V3 evidence/decisions and preserved in
the migration ledger + external legacy archive only.  Legacy queues/manifests are inert history.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import V3_SCHEMA_ID, V3_SCHEMA_VERSION
from .audit import audit_legacy, discover_schema, is_excluded_family, snapshot_sqlite
from .config import V3Config, legacy_config_dir
from .resolver import RESOLVER_VERSION, SourcePermissions, resolve_file, resolve_library
from .schema import V3Database, V3DatabaseError, add_evidence, set_field_decision
from .taxonomy import classify
from .util import (
    canonical_bpm_int,
    canonical_camelot,
    canonical_json,
    extract_version_tokens,
    norm,
    norm_family,
    parse_artists,
    sha256_file,
    sha256_text,
    stable_fingerprint,
    utc_iso,
    write_json,
)

SUPPORTED_LEGACY_SCHEMAS = {2, 3, 4}
REQUIRED_LEGACY_TABLES = {"tracks", "candidates", "field_decisions", "manual_field_locks"}
MIGRATION_VERSION = "v3_migration_1"
CUTOVER_CONFIRMATION = "CUTOVER MUSICVAULT V3"


class MigrationError(RuntimeError):
    pass


class MigrationHold(MigrationError):
    """A safety/freshness hold; not a success."""


def _canonical_family(provider: Any, source_family: Any = "") -> str:
    raw = str(source_family or provider or "").strip()
    low = raw.casefold()
    if not low:
        return "unknown"
    if is_excluded_family(provider, source_family):
        return low.replace(" ", "_")
    table = {
        "local acoustic dsp": "local_acoustic",
        "acousticbrainz": "acousticbrainz",
        "discogs release": "discogs",
        "discogs": "discogs",
        "hard dance release radar": "hdrr",
        "hdrr": "hdrr",
        "musicbrainz recording": "musicbrainz",
        "musicbrainz release": "musicbrainz",
        "musicbrainz": "musicbrainz",
        "sonovault": "sonovault",
        "sono vault": "sonovault",
        "audiometa": "audiometa",
        "audio meta": "audiometa",
        "wikidata": "wikidata",
        "getsongbpm": "getsongbpm",
        "songbpm": "songbpm",
        "openrouter": "openrouter_ai",
        "openrouter_ai": "openrouter_ai",
        "ai key recovery": "ai_key_recovery",
        "ai_key_recovery": "ai_key_recovery",
        "serper": "serper",
        "tunebat": "tunebat",
        "beatport": "beatport",
        "beatstats": "beatstats",
        "songdata": "songdata",
        "spotify": "spotify",
    }
    if low in table:
        return table[low]
    return norm_family(low) or "unknown"


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _columns(con: sqlite3.Connection, table: str) -> List[str]:
    return [str(r[1]) for r in con.execute(f'PRAGMA table_info("{table}")').fetchall()]


def _rows(con: sqlite3.Connection, table: str) -> List[Dict[str, Any]]:
    if not _table_exists(con, table):
        return []
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"').fetchall()]


def validate_legacy_source(source_db: Path | str) -> Dict[str, Any]:
    source = Path(source_db).expanduser()
    if not source.exists() or source.stat().st_size == 0:
        raise MigrationError(f"Legacy source database does not exist or is empty: {source}")
    schema = discover_schema(source)
    version = int(schema.get("schema_version") or 0)
    if version not in SUPPORTED_LEGACY_SCHEMAS:
        raise MigrationError(f"Unsupported/unknown legacy schema version {version}; migration fails closed.")
    tables = set(schema.get("tables") or [])
    missing = sorted(REQUIRED_LEGACY_TABLES - tables)
    if missing:
        raise MigrationError(f"Legacy source is missing required tables: {missing}; migration fails closed.")
    con = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        track_cols = set(_columns(con, "tracks"))
        required_track_cols = {"file_id", "name", "artist", "title", "embedded_bpm", "embedded_key", "embedded_genre", "version"}
        missing_cols = sorted(required_track_cols - track_cols)
        if missing_cols:
            raise MigrationError(f"Legacy tracks schema is missing expected columns: {missing_cols}")
        integrity = [str(r[0]) for r in con.execute("PRAGMA integrity_check")]
        fk = [dict(r) for r in con.execute("PRAGMA foreign_key_check")]
        if integrity != ["ok"]:
            raise MigrationError(f"Legacy source failed integrity_check: {integrity}")
    finally:
        con.close()
    return {
        "source_path": str(source),
        "source_sha256": sha256_file(source),
        "source_size": source.stat().st_size,
        "schema_version": version,
        "tables": sorted(tables),
        "integrity_check": "ok",
        "foreign_key_check_count": len(fk),
        "schema": schema,
    }


def _validate_target_paths(source_db: Path | str, target_db: Path | str, *, target_sheet_id: Optional[str] = None, legacy_sheet_id: Optional[str] = None) -> None:
    source = Path(source_db).expanduser().resolve()
    target = Path(target_db).expanduser().resolve()
    if source == target:
        raise MigrationError("Refusing legacy database path as V3 target.")
    legacy_live = (legacy_config_dir() / "musicvault.db").expanduser().resolve()
    if target == legacy_live:
        raise MigrationError("Refusing live legacy database path as V3 target.")
    if target.parent == legacy_config_dir().expanduser().resolve():
        raise MigrationError("Refusing legacy config directory as V3 target namespace.")
    if target.exists() and target.stat().st_size > 0:
        try:
            con = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)
            try:
                tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise MigrationError(f"Existing target is unreadable: {exc}") from exc
        if "tracks" in tables or ("schema_migrations" in tables and "db_identity" not in tables):
            raise MigrationError("Refusing existing V2/legacy database as V3 target. Pick a fresh side-by-side path.")
    if target_sheet_id and legacy_sheet_id and str(target_sheet_id).strip() == str(legacy_sheet_id).strip():
        raise MigrationError("Refusing legacy Sheet ID as V3 target.")


def dry_run_migration(
    source_db: Path | str,
    target_db: Path | str,
    *,
    legacy_sheet_id: Optional[str] = None,
    target_sheet_id: Optional[str] = None,
) -> Dict[str, Any]:
    info = validate_legacy_source(source_db)
    _validate_target_paths(source_db, target_db, target_sheet_id=target_sheet_id, legacy_sheet_id=legacy_sheet_id)
    con = sqlite3.connect(Path(source_db).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        counts = {}
        for t in ("tracks", "candidates", "candidate_provenance", "field_decisions", "manual_field_locks",
                  "metadata_conflicts", "root_membership", "artist_rules", "hdrr_artists", "hdrr_tracks",
                  "hdrr_artist_tracks", "hdrr_negative_lookups", "provider_cache", "acoustic_analyses",
                  "rollback_manifests", "key_research_work", "key_research_runs"):
            if _table_exists(con, t):
                counts[t] = int(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
        candidates = _rows(con, "candidates")
        excluded = [c for c in candidates if is_excluded_family(c.get("provider"), c.get("source_family"))]
        decisions = _rows(con, "field_decisions")
        excluded_decisions = [d for d in decisions if "acoustic" in str(d.get("reason") or "").casefold() or "acoustic" in str(d.get("state") or "").casefold()]
        fields = {
            "tracks": counts.get("tracks", 0),
            "non_signal_candidates": len(candidates) - len(excluded),
            "excluded_signal_candidates": len(excluded),
            "non_signal_field_decisions": len(decisions) - len(excluded_decisions),
            "excluded_signal_field_decisions": len(excluded_decisions),
            "manual_locks": counts.get("manual_field_locks", 0),
            "historical_signal_analysis_rows": counts.get("acoustic_analyses", 0),
        }
        return {
            "mode": "dry-run",
            "migration_version": MIGRATION_VERSION,
            "resolver_version": RESOLVER_VERSION,
            "source": info,
            "target_db": str(Path(target_db).expanduser()),
            "target_exists": Path(target_db).expanduser().exists(),
            "table_counts": counts,
            "planned_field_accounting": fields,
            "writes_performed": False,
            "ready": True,
        }
    finally:
        con.close()


def _load_legacy_rows(con: sqlite3.Connection, table: str) -> List[Dict[str, Any]]:
    return _rows(con, table) if _table_exists(con, table) else []


def _write_legacy_archive(archive_dir: Path, con: sqlite3.Connection, summary: Dict[str, Any]) -> Dict[str, Any]:
    """Preserve an external private archive of removed/transient legacy tables."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    tables_to_archive = [
        "acoustic_analyses", "evidence_history", "rollback_manifests", "enrichment_work",
        "process_runs", "process_work", "replay_runs", "replay_work", "validation_runs",
        "validation_work", "root_observation", "scan_runs", "scan_folders",
        "provider_metrics", "provider_breakers", "provider_server_deadlines", "scheduler_state",
        "key_research_runs", "key_research_work",
    ]
    archive: Dict[str, Any] = {
        "archive_version": "v3_legacy_archive_1",
        "archived_utc": utc_iso(),
        "note": "Historical legacy records kept outside the active V3 evidence/decisions/schema.",
        "tables": {},
    }
    for table in tables_to_archive:
        if not _table_exists(con, table):
            continue
        rows = _rows(con, table)
        archive["tables"][table] = {"row_count": len(rows), "rows": rows}
    # Excluded (removed-subsystem) candidate/decision rows for full provenance.
    excluded_candidates = [
        row for row in _load_legacy_rows(con, "candidates")
        if is_excluded_family(row.get("provider"), row.get("source_family"))
    ]
    excluded_decisions = [
        row for row in _load_legacy_rows(con, "field_decisions")
        if "acoustic" in str(row.get("reason") or "").casefold() or "acoustic" in str(row.get("state") or "").casefold()
    ]
    archive["excluded_candidates_count"] = len(excluded_candidates)
    archive["excluded_field_decisions_count"] = len(excluded_decisions)
    archive_path = archive_dir / "legacy_archive.json"
    write_json(archive_path, archive)
    manifest = {
        "archive_path": str(archive_path),
        "sha256": sha256_file(archive_path),
        "size": archive_path.stat().st_size,
        "archived_utc": archive["archived_utc"],
        "tables": {k: v["row_count"] for k, v in archive["tables"].items()},
    }
    write_json(archive_dir / "legacy_archive_manifest.json", manifest)
    return manifest


def _record_ledger(conn: sqlite3.Connection, *, run_id: str, source_table: str, source_key: str, file_id: str = "",
                   field_name: str = "", legacy_value: Any = None, disposition: str, reason: str,
                   source_fingerprint: str) -> None:
    conn.execute(
        """INSERT INTO migration_ledger(run_id, source_table, source_key, file_id, field_name, legacy_value_json,
           disposition, reason, source_fingerprint, created_utc)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id, source_table, str(source_key), str(file_id), str(field_name),
            canonical_json(legacy_value), disposition, reason, source_fingerprint, utc_iso(),
        ),
    )


def _record_map(conn: sqlite3.Connection, source_table: str, source_key: str, target_table: str,
                target_key: str, fingerprint: str) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO migration_map(source_table, source_key, target_table, target_key, fingerprint, created_utc)
           VALUES (?,?,?,?,?,?)""",
        (source_table, str(source_key), target_table, str(target_key), fingerprint, utc_iso()),
    )


def _candidate_confidence(row: Mapping[str, Any], provenance: Mapping[str, Any], family: str) -> Tuple[str, str, str]:
    verification = str(row.get("verification") or "").strip()
    match_conf = str(row.get("match_confidence") or "").strip().lower()
    genre_kind = str(provenance.get("genre_evidence_kind") or "").strip().lower()
    if is_excluded_family(row.get("provider"), row.get("source_family")):
        return "LOW", "unknown", "excluded"
    if family == "hdrr":
        if genre_kind == "track_level_catalogue_genre" or (match_conf == "exact" and genre_kind not in ("artist_profile", "artist_derived")):
            return "MEDIUM", "recording_exact", "Exact HDRR track-level match"
        return "LOW", "artist_derived", "HDRR artist-derived hint"
    if match_conf in ("artist_profile", "artist_derived") or genre_kind == "artist_derived":
        return "LOW", "artist_derived", "artist-derived"
    low_v = verification.casefold()
    if "conflict" in low_v or "mismatch" in low_v or "rejected" in low_v:
        return "LOW", "identity_rejected", verification
    if "isrc supported" in low_v:
        return "HIGH", "recording_exact", verification
    if "duration supported" in low_v or "exact title/artist" in low_v:
        return "MEDIUM", "recording_exact", verification
    if family in ("musicbrainz", "discogs", "getsongbpm", "songbpm", "serper"):
        return "MEDIUM", "recording_candidate", verification or "catalogue_match"
    return "LOW", "unknown", verification or "text_only"


def _base_confidence(row: Mapping[str, Any], field_name: str) -> str:
    if field_name == "bpm":
        iv = canonical_bpm_int(row.get("embedded_bpm"))
        return "MEDIUM" if iv is not None else "LOW"
    if field_name == "key":
        return "MEDIUM" if canonical_camelot(row.get("embedded_key")) else "LOW"
    if field_name in ("genre", "subgenre"):
        return "LOW"
    return "LOW"


def _run_step(conn: sqlite3.Connection, db: V3Database, fingerprint: str, step_name: str, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT status, detail_json FROM migration_steps WHERE source_fingerprint=? AND step_name=?",
        (fingerprint, step_name),
    ).fetchone()
    if row and str(row["status"]) == "completed":
        try:
            return json.loads(row["detail_json"] or "{}")
        except Exception:
            return {"skipped_completed": True}
    result = fn()
    conn.execute(
        """INSERT INTO migration_steps(source_fingerprint, step_name, status, rows_processed, updated_utc, detail_json)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(source_fingerprint, step_name) DO UPDATE SET
             status=excluded.status, rows_processed=excluded.rows_processed,
             updated_utc=excluded.updated_utc, detail_json=excluded.detail_json""",
        (fingerprint, step_name, "completed", int(result.get("rows_processed", 0)), utc_iso(), canonical_json(result)),
    )
    return result


def migrate_legacy(
    source_db: Path | str,
    target_db: Path | str,
    *,
    mode: str = "staging",
    resume: bool = True,
    legacy_sheet_id: Optional[str] = None,
    target_sheet_id: Optional[str] = None,
    archive_dir: Optional[Path | str] = None,
    config: Optional[V3Config] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create/continue a fresh V3 database from a legacy v2 snapshot.

    The legacy source is opened read-only and never modified.  Every step is idempotent by exact
    source keys; interrupted runs resume at the first incomplete step.
    """
    if mode not in ("staging", "migrate", "resume", "dry-run"):
        raise MigrationError(f"Unsupported migration mode: {mode}")
    if mode == "dry-run":
        return dry_run_migration(source_db, target_db, legacy_sheet_id=legacy_sheet_id, target_sheet_id=target_sheet_id)
    source_info = validate_legacy_source(source_db)
    _validate_target_paths(source_db, target_db, target_sheet_id=target_sheet_id, legacy_sheet_id=legacy_sheet_id)
    source_path = Path(source_db).expanduser()
    target_path = Path(target_db).expanduser()
    source_sha = source_info["source_sha256"]
    source_fingerprint = stable_fingerprint("v3_migration", source_sha, source_info["schema_version"], MIGRATION_VERSION)
    archive_dir = Path(archive_dir) if archive_dir else (target_path.parent / "legacy_archive" / source_fingerprint[:12])
    archive_dir.mkdir(parents=True, exist_ok=True)

    src = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
    src.row_factory = sqlite3.Row
    db = V3Database(target_path, initialize=True)

    # Reuse the existing migration run for this source/target pair so resume/rerun stays idempotent.
    if not run_id:
        with db.reader() as rconn:
            prev = rconn.execute(
                "SELECT run_id FROM migration_runs WHERE source_fingerprint=? AND target_path=? ORDER BY started_utc DESC LIMIT 1",
                (source_fingerprint, str(target_path)),
            ).fetchone()
        run_id = str(prev["run_id"]) if prev else f"mig-{utc_iso().replace(':', '').replace('-', '')}-{source_fingerprint[:8]}"

    # Initialize/inspect run record outside step transactions.
    with db.writer() as conn:
        existing_run = conn.execute("SELECT * FROM migration_runs WHERE run_id=?", (run_id,)).fetchone()
        if existing_run is None:
            conn.execute(
                """INSERT INTO migration_runs(run_id, mode, source_path, source_sha256, source_fingerprint,
                   target_path, status, started_utc, updated_utc, summary_json)
                   VALUES (?,?,?,?,?,?,?,?,?,'{}')""",
                (run_id, mode, str(source_path), source_sha, source_fingerprint, str(target_path), "running", utc_iso(), utc_iso()),
            )
        else:
            if str(existing_run["source_fingerprint"]) != source_fingerprint:
                raise MigrationError("Target already has a different source fingerprint migration; refusing to mix sources.")
            if resume:
                conn.execute("UPDATE migration_runs SET status='running', updated_utc=? WHERE run_id=?", (utc_iso(), run_id))
        # Keep completed-step ledger rows; individual steps rebuild their own rows idempotently on resume.

    summary: Dict[str, Any] = {}

    # Preload legacy data once (read-only), then close the source connection promptly.
    try:
        legacy_tracks = _load_legacy_rows(src, "tracks")
        legacy_root_membership = _load_legacy_rows(src, "root_membership")
        legacy_candidates = _load_legacy_rows(src, "candidates")
        prov_rows = {int(r["candidate_id"]): r for r in _load_legacy_rows(src, "candidate_provenance")}
        legacy_decisions = _load_legacy_rows(src, "field_decisions")
        legacy_locks = _load_legacy_rows(src, "manual_field_locks")
        legacy_conflicts = _load_legacy_rows(src, "metadata_conflicts")
        legacy_artist_rules = _load_legacy_rows(src, "artist_rules")
        legacy_hdrr_artists = _load_legacy_rows(src, "hdrr_artists")
        legacy_hdrr_tracks = _load_legacy_rows(src, "hdrr_tracks")
        legacy_hdrr_artist_tracks = _load_legacy_rows(src, "hdrr_artist_tracks")
        legacy_hdrr_neg = _load_legacy_rows(src, "hdrr_negative_lookups")
        legacy_provider_cache = _load_legacy_rows(src, "provider_cache")
        legacy_ai_runs = _load_legacy_rows(src, "key_research_runs")
        legacy_ai_work = _load_legacy_rows(src, "key_research_work")
        legacy_manifests = _load_legacy_rows(src, "rollback_manifests")
        legacy_enrichment = _load_legacy_rows(src, "enrichment_work")
        legacy_process_runs = _load_legacy_rows(src, "process_runs")
        legacy_acoustic_analyses = _load_legacy_rows(src, "acoustic_analyses")

        # Archive step (external private archive).
        if archive_dir:
            manifest = _write_legacy_archive(archive_dir, src, summary)
            summary["legacy_archive"] = manifest
    finally:
        src.close()

    # Duplicate IDs / blank IDs fail closed.
    id_counts: Dict[str, int] = {}
    for t in legacy_tracks:
        fid = str(t.get("file_id") or "")
        id_counts[fid] = id_counts.get(fid, 0) + 1
    if id_counts.get("", 0):
        raise MigrationError("Legacy source has blank file IDs; migration fails closed.")
    duplicate_ids = [k for k, v in id_counts.items() if v > 1]
    if duplicate_ids:
        raise MigrationError(f"Legacy source has duplicate file IDs: {duplicate_ids[:5]}")
    file_id_set = set(id_counts.keys())
    orphan_candidates = [c for c in legacy_candidates if str(c.get("file_id") or "") not in file_id_set]
    if orphan_candidates:
        raise MigrationError(f"Legacy source has {len(orphan_candidates)} candidate rows with unknown file IDs; migration holds.")

    with db.writer() as conn:
        def step_files() -> Dict[str, Any]:
            now = utc_iso()
            locations_by_file: Dict[str, List[Dict[str, Any]]] = {}
            for r in legacy_root_membership:
                locations_by_file.setdefault(str(r.get("file_id")), []).append(r)
            # md5 duplicate map for relationship links.
            md5_first: Dict[str, str] = {}
            for t in sorted(legacy_tracks, key=lambda x: str(x.get("file_id"))):
                fid = str(t["file_id"])
                md5 = str(t.get("md5") or "")
                locs = locations_by_file.get(fid, [])
                roles = {str(l.get("role") or "").lower() for l in locs}
                if roles & {"vault", "destination"}:
                    root_role = "vault"
                elif "source" in roles:
                    root_role = "source"
                elif int(t.get("is_live_source") or 0):
                    root_role = "source"
                else:
                    root_role = "unknown"
                primary_loc = next((l for l in locs if str(l.get("role") or "").lower() in ("vault", "destination")), locs[0] if locs else {})
                try:
                    path_list = json.loads(str(primary_loc.get("path_json") or "[]"))
                    observed_path = "/".join(str(p) for p in path_list) if isinstance(path_list, list) else str(path_list)
                except Exception:
                    observed_path = str(primary_loc.get("path_json") or "")
                if int(t.get("quarantined") or 0):
                    membership = "quarantined"
                elif int(t.get("content_stale") or 0):
                    membership = "stale"
                elif locs or int(t.get("is_live_source") or 0):
                    membership = "active"
                elif t.get("configured_source_id") or t.get("parent_id"):
                    membership = "observed"
                else:
                    membership = "unknown"
                _base_title, _edition_tokens, _remixer = extract_version_tokens(str(t.get("title") or ""))
                edition_label = ",".join(sorted(_edition_tokens))
                conn.execute(
                    """INSERT INTO files(
                        file_id, file_name, mime_type, md5, size, modified_time, content_version, audio_format,
                        duration, embedded_artist, embedded_title, embedded_version, embedded_isrc, embedded_genre,
                        embedded_bpm_raw, embedded_key_raw, observed_parent_id, observed_path, observed_root_role,
                        membership_status, configured_source_id, identity_origin, record_origin, quarantined, quarantine_reason,
                        scan_generation, first_seen_utc, last_observed_utc, updated_utc
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(file_id) DO UPDATE SET
                        file_name=excluded.file_name, mime_type=excluded.mime_type, md5=excluded.md5,
                        size=excluded.size, modified_time=excluded.modified_time, content_version=excluded.content_version,
                        audio_format=excluded.audio_format, duration=excluded.duration,
                        embedded_artist=excluded.embedded_artist, embedded_title=excluded.embedded_title,
                        embedded_version=excluded.embedded_version, embedded_isrc=excluded.embedded_isrc,
                        embedded_genre=excluded.embedded_genre, embedded_bpm_raw=excluded.embedded_bpm_raw,
                        embedded_key_raw=excluded.embedded_key_raw, observed_parent_id=excluded.observed_parent_id,
                        observed_path=excluded.observed_path, observed_root_role=excluded.observed_root_role,
                        membership_status=excluded.membership_status, configured_source_id=excluded.configured_source_id,
                        identity_origin=excluded.identity_origin,
                        record_origin=excluded.record_origin, quarantined=excluded.quarantined,
                        quarantine_reason=excluded.quarantine_reason, scan_generation=excluded.scan_generation,
                        last_observed_utc=excluded.last_observed_utc, updated_utc=excluded.updated_utc""",
                    (
                        fid, str(t.get("name") or ""), str(t.get("mime_type") or ""), md5, int(t.get("size") or 0),
                        str(t.get("modified_time") or ""), str(t.get("version") or ""), str(t.get("audio_format") or ""),
                        float(t["duration"]) if t.get("duration") not in (None, "") else None,
                        str(t.get("artist") or ""), str(t.get("title") or ""), edition_label,
                        str(t.get("isrc") or ""), str(t.get("embedded_genre") or ""),
                        str(t.get("embedded_bpm") or ""), str(t.get("embedded_key") or ""),
                        str(t.get("observed_parent_id") or t.get("parent_id") or ""), observed_path, root_role,
                        membership, str(t.get("configured_source_id") or ""), str(t.get("identity_origin") or ""),
                        str(t.get("record_origin") or "unknown"),
                        1 if int(t.get("quarantined") or 0) else 0, str(t.get("quarantine_reason") or ""),
                        int(t.get("scan_generation") or 0), now, now, now,
                    ),
                )
                _record_map(conn, "tracks", fid, "files", fid, stable_fingerprint("file", fid, md5, str(t.get("version") or "")))
                # Locations.
                conn.execute("DELETE FROM file_locations WHERE file_id=?", (fid,))
                for loc in locs:
                    conn.execute(
                        """INSERT OR REPLACE INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (
                            str(loc.get("role") or "unknown"), str(loc.get("root_id") or ""), fid,
                            str(loc.get("parent_id") or ""), str(loc.get("path_json") or "[]"),
                            int(loc.get("scan_id") or 0), int(loc.get("ambiguous") or 0), now,
                        ),
                    )
                # Recording identity and exact-duplicate links.
                artist = str(t.get("artist") or "").strip()
                title = str(t.get("title") or "").strip()
                base_title, tokens, remixer = extract_version_tokens(title)
                if artist or title:
                    identity_key = "|".join([
                        "|".join(sorted(set(parse_artists(artist)))),
                        base_title or norm(title),
                        ",".join(sorted(tokens)),
                        remixer,
                    ])
                    recording_id = "rec-" + sha256_text(identity_key)[:24]
                    relationship = "version"
                    if md5 and md5 in md5_first:
                        relationship = "exact_duplicate"
                    elif md5:
                        md5_first[md5] = fid
                    conn.execute(
                        """INSERT INTO recordings(recording_id, identity_key, artist, title, version, isrc, duration, created_utc, updated_utc)
                           VALUES (?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(recording_id) DO UPDATE SET
                             artist=excluded.artist, title=excluded.title, duration=excluded.duration, updated_utc=excluded.updated_utc""",
                        (recording_id, identity_key, artist, title, ",".join(sorted(tokens)), str(t.get("isrc") or ""),
                         float(t["duration"]) if t.get("duration") not in (None, "") else None, now, now),
                    )
                else:
                    identity_key = ""
                    recording_id = "unresolved-" + sha256_text(fid)[:24]
                    relationship = "unresolved_file"
                    conn.execute(
                        """INSERT OR IGNORE INTO recordings(recording_id, identity_key, artist, title, version, isrc, duration, created_utc, updated_utc)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (recording_id, "", "", "", "", "", None, now, now),
                    )
                conn.execute(
                    """INSERT OR IGNORE INTO file_recordings(file_id, recording_id, relationship, evidence)
                       VALUES (?,?,?,?)""",
                    (fid, recording_id, relationship, "migrated_identity:" + ("exact_md5" if relationship == "exact_duplicate" else "version")),
                )
            # Exact duplicate links table.
            by_md5: Dict[str, List[str]] = {}
            for t in legacy_tracks:
                md5 = str(t.get("md5") or "").strip()
                if md5:
                    by_md5.setdefault(md5, []).append(str(t["file_id"]))
            for md5, fids in by_md5.items():
                if len(fids) < 2:
                    continue
                ordered = sorted(fids)
                for a in ordered:
                    for b in ordered:
                        if a != b:
                            conn.execute(
                                "INSERT OR IGNORE INTO legacy_duplicate_links(file_id, duplicate_file_id, kind) VALUES (?,?,?)",
                                (a, b, "exact_md5"),
                            )
            return {"rows_processed": len(legacy_tracks), "unique_file_ids": len(file_id_set)}

        def step_evidence() -> Dict[str, Any]:
            now = utc_iso()
            count = 0
            excluded_count = 0
            # Embedded tag evidence (non-acoustic file tag reads).
            for t in legacy_tracks:
                fid = str(t["file_id"])
                cv = str(t.get("version") or "")
                if canonical_bpm_int(t.get("embedded_bpm")) is not None:
                    add_evidence(
                        conn, file_id=fid, field_name="bpm", value=canonical_bpm_int(t.get("embedded_bpm")),
                        source_kind="embedded_tag", provider="embedded_tag", source_family="embedded_tag",
                        source_reference=str(t.get("name") or ""), source_version="legacy_tracks.embedded_bpm",
                        license_code="user_local_file", identity_scope="exact_file",
                        verification="embedded_tag_read", confidence="MEDIUM",
                        provenance={"source_field": "embedded_bpm", "raw": str(t.get("embedded_bpm") or "")},
                        observed_utc=now, content_version=cv,
                    )
                    count += 1
                if canonical_camelot(t.get("embedded_key")):
                    add_evidence(
                        conn, file_id=fid, field_name="key", value=str(t.get("embedded_key") or "").strip(),
                        source_kind="embedded_tag", provider="embedded_tag", source_family="embedded_tag",
                        source_reference=str(t.get("name") or ""), source_version="legacy_tracks.embedded_key",
                        license_code="user_local_file", identity_scope="exact_file",
                        verification="embedded_tag_read", confidence="MEDIUM",
                        provenance={"source_field": "embedded_key", "source_musical_notation": str(t.get("embedded_key") or "")},
                        observed_utc=now, content_version=cv,
                    )
                    count += 1
                if str(t.get("embedded_genre") or "").strip():
                    add_evidence(
                        conn, file_id=fid, field_name="genre", value=str(t.get("embedded_genre") or "").strip(),
                        source_kind="embedded_tag", provider="embedded_tag", source_family="embedded_tag",
                        source_reference=str(t.get("name") or ""), source_version="legacy_tracks.embedded_genre",
                        license_code="user_local_file", identity_scope="exact_file",
                        verification="embedded_tag_read", confidence="LOW",
                        provenance={"source_field": "embedded_genre", "genre_evidence_kind": "embedded_hint"},
                        observed_utc=now, content_version=cv,
                    )
                    count += 1
            # Candidates.
            for c in sorted(legacy_candidates, key=lambda x: int(x.get("id") or 0)):
                cid = int(c.get("id") or 0)
                fid = str(c.get("file_id") or "")
                prov = prov_rows.get(cid, {})
                family = _canonical_family(c.get("provider"), c.get("source_family"))
                if is_excluded_family(c.get("provider"), c.get("source_family")):
                    excluded_count += 1
                    _record_ledger(
                        conn, run_id=run_id, source_table="candidates", source_key=str(cid), file_id=fid,
                        field_name="*",
                        legacy_value={"provider": c.get("provider"), "source_family": c.get("source_family"),
                                      "bpm": c.get("bpm"), "key": c.get("key"), "genre_json": c.get("genre_json")},
                        disposition="excluded_signal_analysis_only", reason="removed_signal_analysis_evidence",
                        source_fingerprint=source_fingerprint,
                    )
                    _record_map(conn, "candidates", str(cid), "migration_ledger", str(cid), source_fingerprint)
                    continue
                conf, scope, verification = _candidate_confidence(c, prov, family)
                cv = str(c.get("content_version") or "")
                source_version = str(prov.get("source_metadata_json") or "candidate")
                url = str(c.get("url") or "")
                ref = f"candidate:{cid}"
                if c.get("bpm") is not None:
                    add_evidence(
                        conn, file_id=fid, field_name="bpm", value=c.get("bpm"), source_kind="catalogue",
                        provider=str(c.get("provider") or family), source_family=family,
                        source_reference=ref, source_url=url, source_version=source_version,
                        license_code="provider_terms", identity_scope=scope, verification=verification,
                        confidence=conf, provenance={"legacy_candidate_id": cid, "match_confidence": c.get("match_confidence") or ""},
                        observed_utc=now, content_version=cv,
                    )
                    count += 1
                if str(c.get("key") or "").strip():
                    add_evidence(
                        conn, file_id=fid, field_name="key", value=str(c.get("key") or "").strip(), source_kind="catalogue",
                        provider=str(c.get("provider") or family), source_family=family,
                        source_reference=ref, source_url=url, source_version=source_version,
                        license_code="provider_terms", identity_scope=scope, verification=verification,
                        confidence=conf, provenance={"legacy_candidate_id": cid, "source_musical_notation": str(c.get("key") or "")},
                        observed_utc=now, content_version=cv,
                    )
                    count += 1
                try:
                    genres = json.loads(c.get("genre_json") or "[]")
                except Exception:
                    genres = []
                for raw_genre in genres if isinstance(genres, list) else []:
                    if not str(raw_genre or "").strip():
                        continue
                    if family == "wikidata" or str(prov.get("genre_evidence_kind") or "").lower() in ("artist_derived", "inferred"):
                        g_conf, g_scope = "LOW", "artist_derived"
                    elif str(prov.get("genre_evidence_kind") or "").lower() == "track_level_catalogue_genre":
                        g_conf, g_scope = "MEDIUM", "recording_exact"
                    else:
                        g_conf, g_scope = conf, scope
                    add_evidence(
                        conn, file_id=fid, field_name="genre", value=str(raw_genre), source_kind="catalogue",
                        provider=str(c.get("provider") or family), source_family=family,
                        source_reference=ref, source_url=url, source_version=source_version,
                        license_code="provider_terms", identity_scope=g_scope, verification=verification,
                        confidence=g_conf,
                        provenance={
                            "legacy_candidate_id": cid,
                            "genre_evidence_kind": str(prov.get("genre_evidence_kind") or ""),
                            "raw_source_genre": prov.get("raw_source_genre_json") or "[]",
                            "release_year": prov.get("release_year"),
                            "source_musical_notation": "",
                        },
                        observed_utc=now, content_version=cv,
                    )
                    count += 1
                    # Style labels also serve as subgenre evidence when they map to a canonical subgenre.
                    from .taxonomy import resolve_subgenre
                    if resolve_subgenre(str(raw_genre)).get("canonical"):
                        add_evidence(
                            conn, file_id=fid, field_name="subgenre", value=str(raw_genre), source_kind="catalogue",
                            provider=str(c.get("provider") or family), source_family=family,
                            source_reference=ref, source_url=url, source_version=source_version,
                            license_code="provider_terms", identity_scope=g_scope, verification=verification,
                            confidence=g_conf,
                            provenance={"legacy_candidate_id": cid, "genre_evidence_kind": str(prov.get("genre_evidence_kind") or "")},
                            observed_utc=now, content_version=cv,
                        )
                        count += 1
                _record_map(conn, "candidates", str(cid), "evidence", f"candidate:{cid}", source_fingerprint)
            # Legacy durable decisions.
            for idx, d in enumerate(legacy_decisions):
                fid = str(d.get("file_id") or "")
                field_name = str(d.get("field_name") or "")
                value = str(d.get("value") or "")
                reason = str(d.get("reason") or "")
                state = str(d.get("state") or "")
                level = str(d.get("level") or "MEDIUM").upper()
                key = f"{fid}|{field_name}|{idx}"
                if "acoustic" in reason.casefold() or "acoustic" in state.casefold() or "local acoustic" in reason.casefold():
                    _record_ledger(
                        conn, run_id=run_id, source_table="field_decisions", source_key=key, file_id=fid,
                        field_name=field_name, legacy_value={"value": value, "level": level, "state": state, "reason": reason},
                        disposition="excluded_signal_analysis_only", reason="legacy_signal_analysis_decision",
                        source_fingerprint=source_fingerprint,
                    )
                    _record_map(conn, "field_decisions", key, "migration_ledger", key, source_fingerprint)
                    continue
                if not value:
                    continue
                if state.upper() in ("USER_LOCKED", "MANUAL_OVERRIDE", "MANUAL"):
                    conn.execute(
                        """INSERT INTO manual_locks(file_id, field_name, value, source, note, actor, revision, created_utc, updated_utc)
                           VALUES (?,?,?,?,?,?,1,?,?)
                           ON CONFLICT(file_id, field_name) DO UPDATE SET
                             value=excluded.value, source=excluded.source, note=excluded.note, updated_utc=excluded.updated_utc""",
                        (fid, field_name, value, "legacy_field_decision", reason[:500], "migration", utc_iso(), utc_iso()),
                    )
                    _record_map(conn, "field_decisions", key, "manual_locks", f"{fid}:{field_name}", source_fingerprint)
                else:
                    add_evidence(
                        conn, file_id=fid, field_name=field_name, value=value, source_kind="legacy_import",
                        provider="legacy_decision", source_family="legacy_import",
                        source_reference=f"legacy_decision:{key}", source_version="legacy_field_decisions",
                        license_code="legacy_archive", identity_scope="recording_exact",
                        verification="legacy_durable_decision", confidence=level if level in ("LOW", "MEDIUM", "HIGH") else "MEDIUM",
                        provenance={"legacy_reason": reason, "legacy_state": state},
                        observed_utc=utc_iso(), content_version=str(next((t.get("version") for t in legacy_tracks if str(t.get("file_id")) == fid), "") or ""),
                    )
                    count += 1
                    _record_map(conn, "field_decisions", key, "evidence", f"legacy_decision:{key}", source_fingerprint)
            return {"rows_processed": len(legacy_tracks) + len(legacy_candidates) + len(legacy_decisions), "evidence_rows": count, "excluded_candidates": excluded_count}

        def step_manual_locks() -> Dict[str, Any]:
            n = 0
            for l in legacy_locks:
                fid = str(l.get("file_id") or "")
                if fid not in file_id_set:
                    _record_ledger(conn, run_id=run_id, source_table="manual_field_locks", source_key=f"{fid}:{l.get('field_name')}", file_id=fid,
                                   field_name=str(l.get("field_name") or ""), legacy_value=l, disposition="held_orphan_lock",
                                   reason="manual_lock_for_unknown_file_id", source_fingerprint=source_fingerprint)
                    continue
                field_name = str(l.get("field_name") or "").strip().lower()
                if field_name not in ("bpm", "key", "genre", "subgenre"):
                    _record_ledger(conn, run_id=run_id, source_table="manual_field_locks", source_key=f"{fid}:{l.get('field_name')}", file_id=fid,
                                   field_name=field_name, legacy_value=l, disposition="preserved_manual_lock_unsupported_field",
                                   reason="lock_field_not_in_v3_active_fields", source_fingerprint=source_fingerprint)
                    continue
                now = utc_iso()
                conn.execute(
                    """INSERT INTO manual_locks(file_id, field_name, value, source, note, actor, revision, created_utc, updated_utc)
                       VALUES (?,?,?,?,?,?,1,?,?)
                       ON CONFLICT(file_id, field_name) DO UPDATE SET
                         value=excluded.value, source=excluded.source, note=excluded.note, actor=excluded.actor, updated_utc=excluded.updated_utc""",
                    (fid, field_name, str(l.get("value") or ""), str(l.get("source") or "manual"),
                     str(l.get("note") or "")[:500], str(l.get("actor") or "user"),
                     str(l.get("created_utc") or now), now),
                )
                _record_map(conn, "manual_field_locks", f"{fid}:{l.get('field_name')}", "manual_locks", f"{fid}:{field_name}", source_fingerprint)
                _record_ledger(conn, run_id=run_id, source_table="manual_field_locks", source_key=f"{fid}:{l.get('field_name')}", file_id=fid,
                               field_name=field_name, legacy_value=str(l.get("value") or ""), disposition="preserved_manual_lock",
                               reason="explicit_manual_lock_preserved", source_fingerprint=source_fingerprint)
                n += 1
            return {"rows_processed": len(legacy_locks), "locks_preserved": n}

        def step_conflicts() -> Dict[str, Any]:
            n = 0
            for c in legacy_conflicts:
                fid = str(c.get("file_id") or "")
                if fid not in file_id_set:
                    continue
                es = str(c.get("existing_source") or "")
                isrc = str(c.get("incoming_source") or "")
                field_name = str(c.get("field_name") or "")
                if "acoustic" in es.casefold() or "acoustic" in isrc.casefold() or is_excluded_family(es) or is_excluded_family(isrc):
                    _record_ledger(conn, run_id=run_id, source_table="metadata_conflicts", source_key=str(c.get("id")), file_id=fid,
                                   field_name=field_name, legacy_value=c, disposition="excluded_signal_analysis_conflict_side",
                                   reason="removed_signal_analysis_conflict", source_fingerprint=source_fingerprint)
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO metadata_conflicts(file_id, field_name, existing_value, incoming_value,
                       existing_source, incoming_source, version, created_utc, resolved, resolution_note)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (fid, field_name, str(c.get("existing_value") or ""), str(c.get("incoming_value") or ""),
                     es, isrc, 1, str(c.get("created_utc") or utc_iso()),
                     1 if int(c.get("resolved") or 0) else 0, ""),
                )
                _record_map(conn, "metadata_conflicts", str(c.get("id")), "metadata_conflicts", str(c.get("id")), source_fingerprint)
                n += 1
            return {"rows_processed": len(legacy_conflicts), "conflicts_preserved": n}

        def step_caches_rules_history() -> Dict[str, Any]:
            now = utc_iso()
            # Artist rules.
            for r in legacy_artist_rules:
                cols = set(r.keys())
                conn.execute(
                    """INSERT OR REPLACE INTO artist_rules(rule_id, artist_name, norm_artist, enabled, approval_status,
                       verification_status, preferred_json, discouraged_json, blocked_json, explicit_override_genre,
                       explicit_override_subgenre, track_exceptions_json, notes, source_origin, created_utc, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(r.get("rule_id") or ""), str(r.get("artist_name") or ""), str(r.get("norm_artist") or norm(r.get("artist_name"))),
                        int(r.get("enabled") if r.get("enabled") is not None else 1),
                        str(r.get("approval_status") or "approved"), str(r.get("verification_status") or "user_verified"),
                        str(r.get("preferred_json") or "[]"), str(r.get("discouraged_json") or "[]"), str(r.get("blocked_json") or "[]"),
                        str(r.get("explicit_override_genre") or ""), str(r.get("explicit_override_subgenre") or ""),
                        str(r.get("track_exceptions_json") or "[]"), str(r.get("notes") or ""),
                        str(r.get("source_origin") or "migration"), str(r.get("created_utc") or now), now,
                    ),
                ) if cols else None
            # HDRR cache (non-acoustic).
            for r in legacy_hdrr_artists:
                conn.execute(
                    """INSERT OR REPLACE INTO hdrr_artists(artist_slug, name, norm_name, genres_json, spotify_url, followers,
                       tracked_releases, total_tracks, pages_cached, catalogue_complete, fetched_utc, ttl_seconds)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (str(r.get("artist_slug") or ""), str(r.get("name") or ""), str(r.get("norm_name") or ""),
                     str(r.get("genres_json") or "[]"), str(r.get("spotify_url") or ""), int(r.get("followers") or 0),
                     int(r.get("tracked_releases") or 0), int(r.get("total_tracks") or 0), int(r.get("pages_cached") or 0),
                     int(r.get("catalogue_complete") or 0), str(r.get("fetched_utc") or now), int(r.get("ttl_seconds") or 604800)),
                )
            for r in legacy_hdrr_tracks:
                conn.execute(
                    """INSERT OR REPLACE INTO hdrr_tracks(track_slug, title, norm_title, base_title, artists_json,
                       artist_slugs_json, raw_genre_slug, raw_genre_label, release_date, release_year, popularity,
                       isrc, spotify_url, detail_fetched, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (str(r.get("track_slug") or ""), str(r.get("title") or ""), str(r.get("norm_title") or ""),
                     str(r.get("base_title") or ""), str(r.get("artists_json") or "[]"), str(r.get("artist_slugs_json") or "[]"),
                     str(r.get("raw_genre_slug") or ""), str(r.get("raw_genre_label") or ""), str(r.get("release_date") or ""),
                     r.get("release_year"), r.get("popularity"), str(r.get("isrc") or ""), str(r.get("spotify_url") or ""),
                     int(r.get("detail_fetched") or 0), str(r.get("updated_utc") or now)),
                )
            for r in legacy_hdrr_artist_tracks:
                conn.execute(
                    "INSERT OR IGNORE INTO hdrr_artist_tracks(artist_slug, track_slug) VALUES (?,?)",
                    (str(r.get("artist_slug") or ""), str(r.get("track_slug") or "")),
                )
            for r in legacy_hdrr_neg:
                conn.execute(
                    "INSERT OR REPLACE INTO hdrr_negative_lookups(lookup_key, fetched_utc, ttl_seconds) VALUES (?,?,?)",
                    (str(r.get("lookup_key") or ""), str(r.get("fetched_utc") or now), int(r.get("ttl_seconds") or 259200)),
                )
            # Non-acoustic provider cache.
            cache_count = 0
            for r in legacy_provider_cache:
                provider = str(r.get("provider") or "")
                if is_excluded_family(provider):
                    _record_ledger(conn, run_id=run_id, source_table="provider_cache", source_key=f"{provider}:{r.get('cache_key')}",
                                   legacy_value={"provider": provider, "cache_key": r.get("cache_key")},
                                   disposition="excluded_signal_analysis_only", reason="removed_signal_analysis_cache",
                                   source_fingerprint=source_fingerprint)
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO provider_cache(provider, cache_key, response_json, created_utc, ttl_seconds)
                       VALUES (?,?,?,?,?)""",
                    (provider, str(r.get("cache_key") or ""), str(r.get("response_json") or "{}"),
                     str(r.get("created_utc") or now), int(r.get("ttl_seconds") or 86400)),
                )
                cache_count += 1
            # AI key work: preserve non-acoustic rows + add evidence for values.
            ai_count = 0
            for r in legacy_ai_work:
                provider = str(r.get("provider") or "")
                if is_excluded_family(provider):
                    _record_ledger(conn, run_id=run_id, source_table="key_research_work",
                                   source_key=f"{r.get('run_id')}:{r.get('file_id')}:{provider}",
                                   file_id=str(r.get("file_id") or ""), field_name="key",
                                   legacy_value={"provider": provider, "value": r.get("value")},
                                   disposition="excluded_signal_analysis_only", reason="legacy_signal_analysis_work",
                                   source_fingerprint=source_fingerprint)
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO ai_key_work(run_id, file_id, provider, status, value, confidence, provenance, detail_json, updated_utc)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (int(r.get("run_id") or 0), str(r.get("file_id") or ""), provider, str(r.get("status") or ""),
                     str(r.get("value") or ""), str(r.get("confidence") or ""), str(r.get("provenance") or ""),
                     str(r.get("detail_json") or "{}"), str(r.get("updated_utc") or now)),
                )
                ai_count += 1
                fid = str(r.get("file_id") or "")
                if fid in file_id_set and str(r.get("value") or "").strip() and canonical_camelot(r.get("value")):
                    family = _canonical_family(provider, provider)
                    if family not in ("ai_key_recovery", "openrouter_ai", "serper"):
                        family = "ai_key_recovery"
                    add_evidence(
                        conn, file_id=fid, field_name="key", value=str(r.get("value") or "").strip(),
                        source_kind="ai_key_recovery", provider=provider, source_family=family,
                        source_reference=f"key_research_work:{r.get('run_id')}:{provider}",
                        source_version="legacy_key_research_work", license_code="legacy_archive",
                        identity_scope="recording_candidate", verification=str(r.get("provenance") or "ai_extraction"),
                        confidence=str(r.get("confidence") or "LOW").upper(),
                        provenance={"legacy_status": r.get("status"), "detail_json": r.get("detail_json")},
                        observed_utc=now,
                    )
            # Inert legacy queues/manifests (never replayed).
            for r in legacy_manifests:
                key = str(r.get("manifest_id") or "")
                conn.execute(
                    """INSERT OR IGNORE INTO inert_legacy_history(source_table, source_key, status, payload_json, archived_utc)
                       VALUES ('rollback_manifests', ?, 'inert', ?, ?)""",
                    (key, canonical_json({"status": r.get("status"), "created_utc": r.get("created_utc"), "manifest": r.get("manifest_json")}), now),
                )
            for r in legacy_enrichment:
                key = f"{r.get('file_id')}:{r.get('provider')}:{r.get('query_key')}"
                conn.execute(
                    """INSERT OR IGNORE INTO inert_legacy_history(source_table, source_key, status, payload_json, archived_utc)
                       VALUES ('enrichment_work', ?, 'inert', ?, ?)""",
                    (key, canonical_json(r), now),
                )
            for r in legacy_process_runs:
                conn.execute(
                    """INSERT OR IGNORE INTO inert_legacy_history(source_table, source_key, status, payload_json, archived_utc)
                       VALUES ('process_runs', ?, 'inert', ?, ?)""",
                    (str(r.get("id") or ""), canonical_json(r), now),
                )
            return {
                "rows_processed": len(legacy_artist_rules) + len(legacy_hdrr_artists) + len(legacy_hdrr_tracks)
                + len(legacy_provider_cache) + len(legacy_ai_work) + len(legacy_manifests),
                "artist_rules": len(legacy_artist_rules), "hdrr_artists": len(legacy_hdrr_artists),
                "hdrr_tracks": len(legacy_hdrr_tracks), "provider_cache_preserved": cache_count,
                "ai_key_work": ai_count, "inert_manifests": len(legacy_manifests),
                "inert_enrichment_rows": len(legacy_enrichment), "inert_process_runs": len(legacy_process_runs),
            }

        def step_ledger_signal_analyses() -> Dict[str, Any]:
            n = 0
            for idx, a in enumerate(legacy_acoustic_analyses):
                fid = str(a.get("file_id") or "")
                key = f"{fid}:{idx}"
                _record_ledger(
                    conn, run_id=run_id, source_table="acoustic_analyses", source_key=key, file_id=fid,
                    field_name="*",
                    legacy_value={
                        "status": a.get("status"), "bpm": a.get("bpm"), "raw_bpm": a.get("raw_bpm"),
                        "bpm_confidence": a.get("bpm_confidence"), "key": a.get("key"),
                        "key_confidence": a.get("key_confidence"), "analyzer_version": a.get("analyzer_version"),
                    },
                    disposition="excluded_signal_analysis_only",
                    reason="historical_signal_analysis_archive_only",
                    source_fingerprint=source_fingerprint,
                )
                _record_map(conn, "acoustic_analyses", key, "migration_ledger", key, source_fingerprint)
                n += 1
            return {"rows_processed": len(legacy_acoustic_analyses), "excluded_rows": n}

        steps = [
            ("files_and_identity", step_files),
            ("evidence_and_decisions", step_evidence),
            ("manual_locks", step_manual_locks),
            ("conflicts", step_conflicts),
            ("caches_rules_history", step_caches_rules_history),
            ("excluded_legacy_archive_ledger", step_ledger_signal_analyses),
        ]
        for name, fn in steps:
            summary[name] = _run_step(conn, db, source_fingerprint, name, fn)

    # Resolver step runs outside any outer transaction because resolve_library owns its writes.
    with db.reader() as rcon:
        resolve_step_row = rcon.execute(
            "SELECT status, detail_json FROM migration_steps WHERE source_fingerprint=? AND step_name=?",
            (source_fingerprint, "non_acoustic_resolution"),
        ).fetchone()
    if resolve_step_row and str(resolve_step_row["status"]) == "completed":
        try:
            summary["resolve"] = json.loads(resolve_step_row["detail_json"] or "{}")
        except Exception:
            summary["resolve"] = {"skipped_completed": True}
    else:
        if config is not None:
            perms = SourcePermissions.from_config(config)
        else:
            perms = SourcePermissions.from_legacy_env(legacy_config_dir() / ".env")
        res = resolve_library(db, permissions=perms)
        summary["resolve"] = {"rows_processed": res["processed"], **res}
        with db.writer() as conn:
            conn.execute(
                """INSERT INTO migration_steps(source_fingerprint, step_name, status, rows_processed, updated_utc, detail_json)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(source_fingerprint, step_name) DO UPDATE SET
                     status=excluded.status, rows_processed=excluded.rows_processed,
                     updated_utc=excluded.updated_utc, detail_json=excluded.detail_json""",
                (source_fingerprint, "non_acoustic_resolution", "completed", int(res.get("processed", 0)), utc_iso(), canonical_json(summary["resolve"])),
            )

    # Pre-read decisions/locks/files before opening the disposition write transaction.
    with db.reader() as rcon:
        preload_decisions = {
            (str(r["file_id"]), str(r["field_name"])): dict(r)
            for r in rcon.execute("SELECT * FROM field_decisions").fetchall()
        }
        preload_locks_v3 = {
            (str(r["file_id"]), str(r["field_name"])): dict(r)
            for r in rcon.execute("SELECT * FROM manual_locks").fetchall()
        }
        preload_file_rows = [dict(r) for r in rcon.execute("SELECT * FROM files").fetchall()]

    # Ledger dispositions vs legacy values and organisation state.
    def step_dispositions_org() -> Dict[str, Any]:
        now = utc_iso()
        ledger_added = 0
        org_count = 0
        # Build legacy non-acoustic durable value index for disposition comparison.
        legacy_effective: Dict[Tuple[str, str], str] = {}
        for l in legacy_locks:
            fid = str(l.get("file_id") or "")
            if fid in file_id_set:
                legacy_effective[(fid, str(l.get("field_name") or "").lower())] = str(l.get("value") or "")
        for d in legacy_decisions:
            fid = str(d.get("file_id") or "")
            field_name = str(d.get("field_name") or "")
            reason = str(d.get("reason") or "").casefold()
            if fid in file_id_set and "acoustic" not in reason and "local acoustic" not in reason:
                legacy_effective.setdefault((fid, field_name), str(d.get("value") or ""))
        for t in legacy_tracks:
            fid = str(t["file_id"])
            if canonical_bpm_int(t.get("embedded_bpm")) is not None:
                legacy_effective.setdefault((fid, "bpm"), str(canonical_bpm_int(t.get("embedded_bpm"))))
            cam = canonical_camelot(t.get("embedded_key"))
            if cam:
                legacy_effective.setdefault((fid, "key"), cam)
        # Decisions/locks/files were preloaded before this write transaction.
        decisions = preload_decisions
        locks_v3 = preload_locks_v3
        file_rows = preload_file_rows
        # Rewrite disposition ledger rows idempotently.
        conn.execute("DELETE FROM migration_ledger WHERE source_fingerprint=? AND disposition NOT IN ('excluded_signal_analysis_only','excluded_signal_analysis_conflict_side','excluded_signal_analysis_cache','excluded_signal_analysis_work','preserved_manual_lock_unsupported_field','held_orphan_lock')", (source_fingerprint,))
        for fid, field_name in sorted({(f, "bpm") for f in file_id_set} | {(f, "key") for f in file_id_set} | {(f, "genre") for f in file_id_set} | {(f, "subgenre") for f in file_id_set}):
            dec = decisions.get((fid, field_name))
            new_val = str(dec.get("value") or "") if dec else ""
            new_state = str(dec.get("state") or "missing") if dec else "missing"
            old_val = legacy_effective.get((fid, field_name), "")
            if (fid, field_name) in locks_v3:
                disposition, reason = "preserved_manual_lock", "explicit_manual_lock_preserved"
            elif new_state in ("accepted", "verified", "manual") and new_val:
                if old_val:
                    disposition = "unchanged" if new_val == old_val else "corrected"
                    reason = str(dec.get("reason") or "resolver")
                else:
                    disposition, reason = "added", str(dec.get("reason") or "resolver")
            elif new_state in ("conflict", "held"):
                disposition, reason = "held", f"{new_state}:{str(dec.get('reason') or '') if dec else ''}"
            elif old_val and not new_val:
                disposition, reason = "downgraded", f"excluded_or_insufficient_non_signal_evidence:{str(dec.get('reason') or '') if dec else ''}"
            else:
                disposition, reason = "missing", str(dec.get("reason") if dec else "no_non_acoustic_evidence")
            _record_ledger(conn, run_id=run_id, source_table="field_state", source_key=f"{fid}:{field_name}", file_id=fid,
                           field_name=field_name, legacy_value=old_val, disposition=disposition, reason=reason,
                           source_fingerprint=source_fingerprint)
            ledger_added += 1
        # Organisation desired vs observed state (planning only, never execute moves here).
        for fr in file_rows:
            fid = str(fr["file_id"])
            gdec = decisions.get((fid, "genre"))
            sdec = decisions.get((fid, "subgenre"))
            gval = str(gdec["value"]) if gdec and gdec.get("state") in ("accepted", "verified", "manual") else ""
            sval = str(sdec["value"]) if sdec and sdec.get("state") in ("accepted", "verified", "manual") else ""
            cls = classify(gval, sval)
            routable = bool(cls["parent"] and not cls["requires_review"])
            desired_parent = cls["parent"] if routable else ""
            desired_sub = cls["subgenre"] if routable else ""
            desired_path = cls["folder_path"] if routable else ""
            if routable and str(fr.get("membership_status")) == "active":
                status = "planned"
            elif routable:
                status = "held"
            else:
                status = "held" if gval else "unplaced"
            observed_parent = str(fr.get("observed_parent_id") or "")
            observed_path = str(fr.get("observed_path") or "")
            conn.execute(
                """INSERT INTO organisation_state(file_id, desired_parent, desired_subgenre, desired_path,
                   observed_parent_id, observed_path, physical_status, classification_provenance_json,
                   plan_digest, revision, updated_utc)
                   VALUES (?,?,?,?,?,?,?,?,?,1,?)
                   ON CONFLICT(file_id) DO UPDATE SET
                     desired_parent=excluded.desired_parent, desired_subgenre=excluded.desired_subgenre,
                     desired_path=excluded.desired_path, observed_parent_id=excluded.observed_parent_id,
                     observed_path=excluded.observed_path, physical_status=excluded.physical_status,
                     classification_provenance_json=excluded.classification_provenance_json,
                     updated_utc=excluded.updated_utc""",
                (fid, desired_parent, desired_sub, desired_path, observed_parent, observed_path, status,
                 canonical_json(cls), "", now),
            )
            org_count += 1
        return {"rows_processed": ledger_added + org_count, "ledger_rows": ledger_added, "organisation_rows": org_count}

    with db.writer() as conn:
        summary["dispositions_and_org"] = _run_step(conn, db, source_fingerprint, "dispositions_and_org", step_dispositions_org)

    # Save source accounting and run status.
    validation = validate_migration(target_path, source_db=source_path, config=config)
    with db.writer() as conn:
        status = "completed" if validation["ok"] else "hold"
        run_summary = {
            "migration_version": MIGRATION_VERSION,
            "resolver_version": RESOLVER_VERSION,
            "source_sha256": source_sha,
            "source_fingerprint": source_fingerprint,
            "target_db": str(target_path),
            "mode": mode,
            "steps": {k: (v if isinstance(v, dict) else {"value": v}) for k, v in summary.items() if k != "legacy_archive"},
            "validation": validation,
            "legacy_archive": summary.get("legacy_archive"),
            "completed_utc": utc_iso(),
        }
        conn.execute(
            "UPDATE migration_runs SET status=?, updated_utc=?, summary_json=? WHERE run_id=?",
            (status, utc_iso(), canonical_json(run_summary), run_id),
        )
    result = {
        "run_id": run_id,
        "status": status,
        "source_fingerprint": source_fingerprint,
        "source_sha256": source_sha,
        "target_db": str(target_path),
        "summary": run_summary,
        "validation": validation,
    }
    if archive_dir:
        result["legacy_archive"] = summary.get("legacy_archive")
    return result


# ---------------------------------------------------------------------------
# Validation and deterministic comparison
# ---------------------------------------------------------------------------


def validate_migration(target_db: Path | str, *, source_db: Optional[Path | str] = None, config: Optional[V3Config] = None) -> Dict[str, Any]:
    db = V3Database(target_db, initialize=False, read_only=True)
    integrity = db.integrity_report()
    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    check("v3_schema_identity", integrity["identity"].get("schema_id") == V3_SCHEMA_ID, integrity["identity"].get("schema_id"))
    check("schema_version", int(integrity["user_version"]) == V3_SCHEMA_VERSION, integrity["user_version"])
    check("integrity_check", integrity["integrity_check"] == ["ok"], integrity["integrity_check"])
    check("foreign_key_check", not integrity["foreign_key_check"], len(integrity["foreign_key_check"]))
    # Prove no signal-analysis table/column/state exists in active schema.
    bad_schema_hits: List[str] = []
    with db.reader() as conn:
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            name = str(r[0])
            if "acoustic" in name.casefold() or "signal_analysis" in name.casefold():
                bad_schema_hits.append(f"table:{name}")
            for c in conn.execute(f'PRAGMA table_info("{name}")'):
                cname = str(c[1])
                if "acoustic" in cname.casefold():
                    bad_schema_hits.append(f"column:{name}.{cname}")
    check("no_signal_analysis_table_or_column", not bad_schema_hits, bad_schema_hits)
    counts = integrity["counts"]
    check("files_present", counts.get("files", 0) > 0, counts.get("files", 0))

    accounting: Dict[str, Any] = {}
    if source_db:
        source = Path(source_db).expanduser()
        scon = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        scon.row_factory = sqlite3.Row
        try:
            def count_src(table: str) -> int:
                if not _table_exists(scon, table):
                    return 0
                return int(scon.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            source_ids = {str(r[0]) for r in scon.execute("SELECT file_id FROM tracks").fetchall()}
            with db.reader() as conn:
                target_ids = {str(r[0]) for r in conn.execute("SELECT file_id FROM files").fetchall()}
                source_locks = {f"{r.get('file_id')}|{r.get('field_name')}": str(r.get("value") or "") for r in _rows(scon, "manual_field_locks")}
                target_locks = {f"{r['file_id']}|{r['field_name']}": str(r["value"] or "") for r in conn.execute("SELECT * FROM manual_locks").fetchall()}
                ledger_rows = [dict(r) for r in conn.execute("SELECT * FROM migration_ledger").fetchall()]
                mapped = {
                    "tracks": conn.execute("SELECT COUNT(DISTINCT source_key) FROM migration_map WHERE source_table='tracks'").fetchone()[0],
                    "candidates": conn.execute("SELECT COUNT(DISTINCT source_key) FROM migration_map WHERE source_table='candidates'").fetchone()[0],
                    "field_decisions": conn.execute("SELECT COUNT(DISTINCT source_key) FROM migration_map WHERE source_table='field_decisions'").fetchone()[0],
                    "manual_field_locks": conn.execute("SELECT COUNT(DISTINCT source_key) FROM migration_map WHERE source_table='manual_field_locks'").fetchone()[0],
                }
                evidence_rows = [
                    dict(r) for r in conn.execute(
                        "SELECT * FROM evidence WHERE COALESCE(is_stale,0)=0"
                    ).fetchall()
                ]
                bad_evidence_families = [
                    e for e in evidence_rows
                    if is_excluded_family(e.get("provider"), e.get("source_family")) or is_excluded_family(e.get("source_kind"))
                ]
            missing_ids = sorted(source_ids - target_ids)
            extra_ids = sorted(target_ids - source_ids)
            check("all_source_file_ids_present", not missing_ids, {"missing_count": len(missing_ids), "sample": missing_ids[:5]})
            if not missing_ids:
                check("no_extra_file_ids", not extra_ids, {"extra_count": len(extra_ids), "sample": extra_ids[:5]})
            check("explicit_locks_preserved", source_locks == target_locks, {"source": len(source_locks), "target": len(target_locks)})
            check("no_signal_analysis_evidence_in_active_db", not bad_evidence_families, len(bad_evidence_families))
            src_counts = {
                "tracks": count_src("tracks"), "candidates": count_src("candidates"),
                "field_decisions": count_src("field_decisions"), "manual_field_locks": count_src("manual_field_locks"),
                "acoustic_analyses": count_src("acoustic_analyses"),
            }
            ledger_by_disposition: Dict[str, int] = {}
            for row in ledger_rows:
                d = str(row.get("disposition") or "")
                ledger_by_disposition[d] = ledger_by_disposition.get(d, 0) + 1
            accounting = {
                "source_counts": src_counts,
                "mapped_distinct_source_rows": mapped,
                "missing_file_ids": len(missing_ids),
                "extra_file_ids": len(extra_ids),
                "locks_source": len(source_locks),
                "locks_target": len(target_locks),
                "ledger_rows": len(ledger_rows),
                "ledger_by_disposition": ledger_by_disposition,
                "excluded_signal_analysis_rows": int(ledger_by_disposition.get("excluded_signal_analysis_only", 0)),
                "source_rows_accounted": all(
                    mapped.get(t, 0) >= (src_counts[t] if t != "acoustic_analyses" else 0)
                    for t in ("tracks", "candidates", "field_decisions", "manual_field_locks")
                ) and int(ledger_by_disposition.get("excluded_signal_analysis_only", 0)) >= src_counts["acoustic_analyses"],
            }
            check("all_source_rows_accounted", accounting["source_rows_accounted"], accounting)
        finally:
            scon.close()

    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "integrity": integrity,
        "accounting": accounting,
        "validated_utc": utc_iso(),
    }


def deterministic_snapshot(db_path: Path | str) -> Dict[str, Any]:
    db = V3Database(db_path, initialize=False, read_only=True)
    with db.reader() as conn:
        def table_rows(table: str, cols: Sequence[str]) -> List[Dict[str, Any]]:
            return [dict(r) for r in conn.execute(f"SELECT {','.join(cols)} FROM {table} ORDER BY {','.join(cols[:2])}").fetchall()]
        files = table_rows("files", ["file_id", "file_name", "md5", "size", "content_version", "embedded_artist", "embedded_title", "embedded_isrc", "embedded_genre", "embedded_bpm_raw", "embedded_key_raw", "observed_parent_id", "observed_root_role", "membership_status"])
        evidence = table_rows("evidence", ["evidence_id", "file_id", "field_name", "value_text", "source_kind", "provider", "source_family", "verification", "confidence", "content_version", "source_fingerprint"])
        decisions = table_rows("field_decisions", ["file_id", "field_name", "value", "state", "confidence", "reason", "provenance_json"])
        locks = table_rows("manual_locks", ["file_id", "field_name", "value", "source", "note"])
        conflicts = table_rows("metadata_conflicts", ["file_id", "field_name", "existing_value", "incoming_value", "existing_source", "incoming_source", "resolved"])
        org = table_rows("organisation_state", ["file_id", "desired_parent", "desired_subgenre", "desired_path", "observed_parent_id", "observed_path", "physical_status", "classification_provenance_json"])
        ledger = table_rows("migration_ledger", ["source_table", "source_key", "file_id", "field_name", "legacy_value_json", "disposition", "reason", "source_fingerprint"])
        recording_links = table_rows("file_recordings", ["file_id", "recording_id", "relationship"])
        hdrr_tracks = [dict(r) for r in conn.execute("SELECT track_slug,title,norm_title,raw_genre_label,isrc FROM hdrr_tracks ORDER BY track_slug").fetchall()]
        hdrr_artists = [dict(r) for r in conn.execute("SELECT artist_slug,name,norm_name,genres_json FROM hdrr_artists ORDER BY artist_slug").fetchall()]
        counts = {
            "files": len(files), "evidence": len(evidence), "field_decisions": len(decisions),
            "manual_locks": len(locks), "metadata_conflicts": len(conflicts),
            "organisation_state": len(org), "migration_ledger": len(ledger),
            "recordings": conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0],
            "file_recordings": len(recording_links),
        }
    payload = {
        "files": files, "evidence": evidence, "field_decisions": decisions, "manual_locks": locks,
        "metadata_conflicts": conflicts, "organisation_state": org, "migration_ledger": ledger,
        "file_recordings": recording_links, "hdrr_tracks": hdrr_tracks, "hdrr_artists": hdrr_artists,
        "counts": counts,
    }
    payload["deterministic_digest"] = sha256_text(canonical_json(payload))
    return payload


def compare_migrations(db_a: Path | str, db_b: Path | str) -> Dict[str, Any]:
    a = deterministic_snapshot(db_a)
    b = deterministic_snapshot(db_b)
    digest_a = a.pop("deterministic_digest")
    digest_b = b.pop("deterministic_digest")
    diffs = []
    for key in sorted(set(a) | set(b)):
        if a.get(key) != b.get(key):
            if isinstance(a.get(key), list) and isinstance(b.get(key), list):
                diffs.append({"section": key, "first_count": len(a.get(key)), "second_count": len(b.get(key)), "equal": False})
            else:
                diffs.append({"section": key, "first": a.get(key), "second": b.get(key)})
    return {
        "equal": digest_a == digest_b,
        "first_digest": digest_a,
        "second_digest": digest_b,
        "diffs": diffs,
        "counts_first": a.get("counts"),
        "counts_second": b.get("counts"),
        "comparison_utc": utc_iso(),
    }


# ---------------------------------------------------------------------------
# Cutover preflight / owner-confirmed switch / rollback
# ---------------------------------------------------------------------------


def cutover_preflight(
    config: V3Config,
    *,
    source_db: Optional[Path | str] = None,
    target_sheet_id: Optional[str] = None,
) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    db_path = Path(config.db_path).expanduser()
    add("v3_db_exists", db_path.exists() and db_path.stat().st_size > 0, str(db_path))
    if db_path.exists():
        try:
            db = V3Database(db_path, initialize=False, read_only=True)
            rep = db.integrity_report()
            add("v3_integrity", rep["integrity_check"] == ["ok"], rep["integrity_check"])
            add("v3_foreign_keys", not rep["foreign_key_check"], len(rep["foreign_key_check"]))
            add("v3_schema_identity", rep["identity"].get("schema_id") == V3_SCHEMA_ID, rep["identity"].get("schema_id"))
        except Exception as exc:
            add("v3_integrity", False, str(exc))
    legacy_sheet = config.legacy_sheet_id
    candidate_sheet = (target_sheet_id or config.sheet_id_v2 or "").strip()
    add("sheet_id_present_for_cutover", bool(candidate_sheet), candidate_sheet or "missing")
    add("sheet_id_distinct_from_legacy", bool(candidate_sheet) and candidate_sheet != legacy_sheet, {"legacy": legacy_sheet, "target": candidate_sheet})
    add("isolated_v3_config_namespace", config.config_dir.expanduser().resolve() != legacy_config_dir().expanduser().resolve(), str(config.config_dir))
    # Source delta check: if source DB exists, compare sha256 to migration run.
    if source_db:
        src = Path(source_db).expanduser()
        add("source_snapshot_exists", src.exists(), str(src))
        if src.exists() and db_path.exists():
            current_sha = sha256_file(src)
            try:
                db = V3Database(db_path, initialize=False, read_only=True)
                with db.reader() as conn:
                    rows = [dict(r) for r in conn.execute("SELECT source_sha256, status FROM migration_runs ORDER BY updated_utc DESC").fetchall()]
                latest = rows[0] if rows else {}
                add("source_unchanged_since_migration", bool(latest) and latest.get("source_sha256") == current_sha,
                    {"migration_source_sha": latest.get("source_sha256"), "current_source_sha": current_sha,
                     "note": "If changed, run delta capture / rerun migration and verify before cutover."})
                add("latest_migration_completed", latest.get("status") == "completed", latest.get("status"))
            except Exception as exc:
                add("source_unchanged_since_migration", False, str(exc))
    # Require candidate backup before cutover switch.
    add("backup_available_or_create_before_switch", True, "cutover creates a verified V3 backup before switching V3 config")
    return {
        "status": "PASS" if all(c["ok"] for c in checks) else "HOLD",
        "checks": checks,
        "db_path": str(db_path),
        "checked_utc": utc_iso(),
        "note": "Preflight never changes production DB, Sheet, Drive or legacy config.",
    }


def execute_cutover(
    config: V3Config,
    *,
    owner_confirmation: str,
    source_db: Optional[Path | str] = None,
    target_sheet_id: Optional[str] = None,
) -> Dict[str, Any]:
    if str(owner_confirmation or "").strip() != CUTOVER_CONFIRMATION:
        raise MigrationHold(
            f"Owner confirmation missing. Re-run with --owner-confirm {CUTOVER_CONFIRMATION!r} only after explicit owner approval."
        )
    preflight = cutover_preflight(config, source_db=source_db, target_sheet_id=target_sheet_id)
    if preflight["status"] != "PASS":
        raise MigrationHold(f"Cutover preflight is HOLD: {preflight}")
    db = V3Database(config.db_path, initialize=False, read_only=False)
    backup = db.backup("pre_cutover", dest_dir=config.config_dir / "backups")
    # Preserve any existing V3 config for rollback; switching V3 config never edits legacy config.
    backup_env = None
    if config.env_file.exists():
        backup_env = config.config_dir / f".env.pre_cutover_{utc_iso().replace(':', '').replace('-', '')}"
        shutil.copy2(config.env_file, backup_env)
        os.chmod(backup_env, stat.S_IRUSR | stat.S_IWUSR)
    # Cutover activates the isolated V3 configuration only. It must never grant live Drive
    # mutation permission by itself; the owner must explicitly opt in separately after approval.
    values = {
        "V3_DB_PATH": str(Path(config.db_path).expanduser()),
        "V3_SHEET_ID": (target_sheet_id or config.sheet_id_v2).strip(),
        "V3_SHEET_TITLE": config.sheet_title,
        "SOURCE_FOLDER_ID": config.source_folder_id,
        "VAULT_FOLDER_ID": config.vault_folder_id,
        "LEGACY_SHEET_ID": config.legacy_sheet_id,
        "DRY_RUN": "True",
        "V3_MUTATIONS_ENABLED": "False",
        "V3_LIVE_DRIVE_AUTHORISED": "False",
    }
    for k, v in values.items():
        config._data[k] = v
    env_path = config.save()
    journal = {
        "cutover_utc": utc_iso(),
        "preflight": preflight,
        "v3_backup": backup,
        "previous_v3_env_backup": str(backup_env) if backup_env else "",
        "env_path": str(env_path),
        "target_sheet_id": values["V3_SHEET_ID"],
        "note": "V3 config switch only. Legacy config/DB/Sheet untouched. External Sheet/Drive writes require their own rollback manifests.",
        "rollback_command": f"musicvault v3 cutover-rollback --config-dir {config.config_dir}" + (f" --env-backup {backup_env}" if backup_env else ""),
    }
    write_json(config.config_dir / "cutover_journal.json", journal)
    return journal


def rollback_v3_config(config: V3Config, *, env_backup: Optional[Path | str] = None) -> Dict[str, Any]:
    if env_backup:
        src = Path(env_backup).expanduser()
        if not src.exists():
            raise MigrationError(f"Config backup does not exist: {src}")
        shutil.copy2(src, config.env_file)
        os.chmod(config.env_file, stat.S_IRUSR | stat.S_IWUSR)
        return {"status": "rolled_back_config", "restored_from": str(src), "env_path": str(config.env_file), "rolled_back_utc": utc_iso()}
    # Otherwise disable V3 config routing without touching legacy config.
    config.set("V3_DISABLED", "True", save=True)
    return {
        "status": "v3_config_disabled",
        "env_path": str(config.env_file),
        "note": "Legacy config/DB/Sheet were never modified. External Sheet/Drive mutations must be undone with their own rollback manifests.",
        "rolled_back_utc": utc_iso(),
    }
