"""Strictly read-only SQLite & canonical MusicVault engine adapter for MusicVault Local v0.2.0.

Read-only invariants:
- Opens ONLY an explicit existing SQLite database via URI ``?mode=ro`` + ``PRAGMA query_only = ON``.
- NEVER creates a missing DB, NEVER runs migrations/DDL/DML, NEVER uses ``immutable=1`` on a WAL DB.
- Uses short bounded read transactions (``timeout=3.0``, ``busy_timeout=3000``) and closes handles
  immediately so concurrent engine writers are never blocked.
- Delegates policy/authority/completion calculations to canonical MusicVault read-only modules
  (``library_authority``, ``authority_contract``, ``completion``, ``live_progress``, ``exports``)
  without duplicating resolver, confidence, eligibility, or routing rules.
- Explicitly distinguishes ``unavailable`` (``None``) from ``0``, and separates observed/cached
  evidence from live preflight verification.
"""
from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .. import __version__ as ENGINE_VERSION
from ..config import Config
from ..core.authority_contract import (
    HOLD_ALREADY_PERSISTED,
    HOLD_AUTHORITY_UNREADABLE,
    HOLD_CONFLICT,
    HOLD_IDENTITY,
    HOLD_MANUAL_LOCK,
    HOLD_NO_VALUE,
    HOLD_PROVIDER_DISABLED,
    HOLD_PROVIDER_RESTRICTED,
    HOLD_PROVIDER_TERMS,
    HOLD_QUARANTINE,
    HOLD_STALE_ACOUSTIC,
    HOLD_TEMPO_CONFLICT,
    track_authority,
)
from ..core.camelot import canonical_camelot
from ..core.completion import build_completion_report
from ..core.acoustic_retirement import is_acoustic_evidence_token
from ..core.exports import read_manifest as read_export_manifest, resolve_export_dir
from ..core.field_contract import MANUAL_STATES, values_agree
from ..core.genre import canonical_genre, canonical_subgenre, is_genre_placeholder, is_subgenre_placeholder
from ..core.library_authority import load_authority_records
from ..core.library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_SOURCE,
    MEMBERSHIP_UNKNOWN,
    MEMBERSHIP_VAULT,
)
from ..core.live_progress import read_live_operations
from ..core.organizer import _vault_parent_folder_key
from ..db import SCHEMA_VERSION, Database
from . import API_VERSION, APP_NAME, APP_VERSION
from .metrics import (
    IDENTITY_CAVEAT_DEFINITIONS,
    ORGANISATION_HOLD_DEFINITIONS,
    ORGANISATION_QUANTITY_DEFINITIONS,
    ORGANISATION_STATE_DEFINITIONS,
    identity_caveats as derive_identity_caveats,
    organisation_holds as derive_organisation_holds,
    organisation_state as derive_organisation_state,
    research_terminality,
    summarise_report_history,
)

SUPPORTED_SCHEMA_VERSIONS: Tuple[int, ...] = (SCHEMA_VERSION,)
SQLITE_TIMEOUT_SECONDS = 3.0
SQLITE_BUSY_TIMEOUT_MS = 3000
MAX_PAGE_SIZE = 100

# --- Shared snapshot policy (v0.1.1) ------------------------------------------------------
# The canonical library build is expensive (authority + completion + per-track views). It is built
# at most once per observed database generation and shared by every read-only endpoint.
SNAPSHOT_MAX_AGE_SECONDS = 300.0
SNAPSHOT_UNSTABLE_REVALIDATE_SECONDS = 5.0
SNAPSHOT_BUILD_ATTEMPTS = 2
SNAPSHOT_SINGLE_FLIGHT_WAIT_SECONDS = 180.0
SNAPSHOT_TOKEN_DB_SUFFIXES: Tuple[str, ...] = ("", "-wal", "-journal")
SNAPSHOT_TOKEN_CONFIG_SUFFIXES: Tuple[str, ...] = (".env", ".json", ".ini", ".toml", ".yaml", ".yml")
SNAPSHOT_TOKEN_CONFIG_PREFIXES: Tuple[str, ...] = ("config", "policy", "rules")
SNAPSHOT_CONFIG_STAT_LIMIT = 200
ALL_SCOPES: Tuple[str, ...] = ("all", "source", "vault", "destination")

REASON_EXPLANATIONS: Dict[str, str] = {
    HOLD_MANUAL_LOCK: "Protected by an explicit user manual lock; never overwritten automatically.",
    HOLD_CONFLICT: "Multiple credible sources disagree; manual review required.",
    HOLD_IDENTITY: "Track identity (artist/title) is missing or file content changed since last scan.",
    HOLD_QUARANTINE: "Track is quarantined due to content or integrity defect.",
    HOLD_AUTHORITY_UNREADABLE: "Authority tables could not be read cleanly; held fail-closed.",
    HOLD_NO_VALUE: "No eligible cleared evidence has resolved a value for this field yet.",
    HOLD_PROVIDER_DISABLED: "Evidence came from a provider currently disabled by policy (e.g. SonoVault).",
    HOLD_PROVIDER_TERMS: "Evidence came from a provider not cleared for durable persistence.",
    HOLD_PROVIDER_RESTRICTED: "Provider is restricted for this field under current licensing rules.",
    HOLD_STALE_ACOUSTIC: "Cached acoustic reading is from an older analyzer version or failed decode.",
    HOLD_TEMPO_CONFLICT: "Half/double-tempo or weak rhythmic evidence conflict; requires corroboration.",
    HOLD_ALREADY_PERSISTED: "Sheet already matches the canonical resolved value (no write needed).",
    "parent_genre_low_confidence": "Parent genre confidence is below the routing threshold.",
    "genre_authority_pending": "Genre authority research is still pending for this track.",
    "membership_conflict": "File appears in both Source and Vault (or multiple parents); held for safety.",
    "membership_unknown": "Drive membership is unverified or absent from root_membership.",
}

ALLOWLISTED_TRACK_SORTS: Dict[str, str] = {
    "name": "name",
    "artist": "artist",
    "title": "title",
    "genre": "genre",
    "bpm": "bpm",
    "key": "key",
    "role": "role",
    "file_id": "file_id",
}

METRIC_GLOSSARY: List[Dict[str, str]] = [
    {
        "term": "Unique Track IDs (Union)",
        "definition": "Exact distinct Google Drive File IDs across Source + Vault in SQLite (never merged by filename or duration).",
    },
    {
        "term": "Populated vs Usable/Accepted",
        "definition": "Populated means a value exists in embedded tags or a historical Sheet snapshot; Usable/Accepted means the canonical engine resolved a MEDIUM/HIGH value from policy-cleared sources or an explicit manual lock.",
    },
    {
        "term": "Verified vs Written/Synced",
        "definition": "Verified requires corroborating eligible evidence (or explicit user lock); Written/Synced requires a verified live Google Sheets read-back (unavailable without live preflight in v0.1.0 alpha).",
    },
    {
        "term": "Parent Routing Eligibility",
        "definition": "Independent of optional subgenre, BPM, key, acoustic DSP, or AI. Live move readiness still requires fresh Drive preflight outside this read-only alpha.",
    },
    {
        "term": "Same-Value Provenance Improvement",
        "definition": "New stronger eligible evidence agrees with an existing value — internal DB/provenance registration only, no Sheet display rewrite.",
    },
    {
        "term": "Unknown Legacy Provenance",
        "definition": "A historical value without recorded modern state or source lineage. NOT treated as low confidence or wrong without stronger contradicting evidence.",
    },
    {
        "term": "Populated / Proposed / Accepted / Durable / Written",
        "definition": "Five separate quantities: populated = a value exists in embedded tags; proposed = a canonical value exists without a stored durable decision; accepted = the canonical engine resolved it under policy; durable = a decision row is stored in the DB; written/verified in Sheet = a live Sheet read-back confirmed it (unavailable here, reported as null).",
    },
    {
        "term": "Classification eligible vs Live preflight ready",
        "definition": "Classification eligibility means a canonical parent genre is ready for routing. Live preflight ready means the destination folder was verified live. The second is unavailable in this read-only candidate and is reported as null, never 0.",
    },
    {
        "term": "Optional Subgenre",
        "definition": "Subgenre is complementary. A blank subgenre is not a metadata failure and is never required for parent-genre placement.",
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _db_identity_label(db_path: pathlib.Path) -> str:
    """Return a non-secret DB identity label (basename + short content/stat fingerprint, never raw path)."""
    try:
        st = db_path.stat()
        sig = hashlib.sha256(f"{db_path.name}:{st.st_size}:{int(st.st_mtime)}".encode("utf-8")).hexdigest()[:10]
        return f"{db_path.name} ({sig})"
    except OSError:
        return db_path.name


def _stat_fingerprint(path: pathlib.Path) -> Tuple[Any, ...]:
    """Identity of one file for cache generation checks (stat metadata only, never file content)."""
    try:
        st = path.stat()
    except OSError:
        return (path.name, None)
    return (path.name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def generation_token(db_path: pathlib.Path, config_dir: Optional[pathlib.Path]) -> str:
    """Return a short token that changes on any relevant on-disk change.

    Covers the main database file **and** its ``-wal``/``-journal`` siblings, so a WAL-only commit,
    a checkpoint, a journal rollback or a replaced/missing file all invalidate the snapshot. Also
    covers relevant configuration/policy files by stat metadata. File contents are never read.
    """
    db = pathlib.Path(db_path)
    parts: List[Any] = [_stat_fingerprint(pathlib.Path(f"{db}{suffix}")) for suffix in SNAPSHOT_TOKEN_DB_SUFFIXES]
    if config_dir:
        cfg_dir = pathlib.Path(config_dir)
        picked: List[pathlib.Path] = []
        try:
            for entry in sorted(cfg_dir.iterdir()):
                if not entry.is_file():
                    continue
                name = entry.name.lower()
                if name.endswith(SNAPSHOT_TOKEN_CONFIG_SUFFIXES) or name.startswith(
                    SNAPSHOT_TOKEN_CONFIG_PREFIXES
                ):
                    picked.append(entry)
                if len(picked) >= SNAPSHOT_CONFIG_STAT_LIMIT:
                    break
        except OSError:
            picked = []
        parts.append(tuple(_stat_fingerprint(p) for p in picked))
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:16]


class _Snapshot:
    """Immutable, fully built canonical view of one database generation."""

    __slots__ = (
        "token",
        "observed_utc",
        "source_timestamp_utc",
        "schema_version",
        "schema_info",
        "views",
        "overviews",
        "coverage",
        "candidates_raw",
        "completion",
        "build_ms",
        "build_attempts",
        "generation_unstable",
        "revalidate_at",
        "built_at",
    )

    def __init__(
        self,
        *,
        token: str,
        observed_utc: str,
        schema_info: Mapping[str, Any],
        views: Sequence[Mapping[str, Any]],
        overviews: Mapping[str, Dict[str, Any]],
        coverage: Mapping[str, Dict[str, Any]],
        candidates_raw: Mapping[str, List[Dict[str, Any]]],
        completion: Mapping[str, Any],
        build_ms: float,
        build_attempts: int,
        generation_unstable: bool,
    ) -> None:
        now = time.monotonic()
        self.token = token
        self.observed_utc = observed_utc
        self.source_timestamp_utc = str(schema_info.get("source_mtime_utc") or "")
        self.schema_version = int(schema_info.get("schema_version") or 0)
        self.schema_info = dict(schema_info)
        self.views = tuple(views)
        self.overviews = dict(overviews)
        self.coverage = dict(coverage)
        self.candidates_raw = dict(candidates_raw)
        self.completion = dict(completion)
        self.build_ms = float(build_ms)
        self.build_attempts = int(build_attempts)
        self.generation_unstable = bool(generation_unstable)
        self.built_at = now
        self.revalidate_at = (
            now + SNAPSHOT_UNSTABLE_REVALIDATE_SECONDS if generation_unstable else 0.0
        )

    def is_fresh(self, token: str) -> bool:
        if self.token != token:
            return False
        if (time.monotonic() - self.built_at) > SNAPSHOT_MAX_AGE_SECONDS:
            return False
        if self.revalidate_at and time.monotonic() >= self.revalidate_at:
            return False
        return True

    def stats(self) -> Dict[str, Any]:
        return {
            "generation": self.token,
            "as_of_utc": self.observed_utc,
            "source_timestamp_utc": self.source_timestamp_utc,
            "track_count": len(self.views),
            "build_ms": round(self.build_ms, 1),
            "build_attempts": self.build_attempts,
            "generation_changed_during_build": self.generation_unstable,
        }


class SnapshotCache:
    """Bounded, thread-safe, single-flight canonical snapshot cache.

    One build per valid generation, never one per concurrent request. Waiters join an in-flight
    build instead of starting another. A failed build is never published, and stale data is only
    served when it is explicitly labelled through the returned ``stale`` flag.
    """

    def __init__(
        self,
        builder: Callable[[str], _Snapshot],
        token_fn: Callable[[], str],
    ) -> None:
        self._builder = builder
        self._token_fn = token_fn
        self._cond = threading.Condition(threading.Lock())
        self._snapshot: Optional[_Snapshot] = None
        self._building = False
        self._build_seq = 0
        self._builds = 0
        self._hits = 0
        self._failures = 0
        self._last_error = ""
        self._last_build_ms = 0.0

    def get(self, *, force: bool = False) -> Tuple[_Snapshot, bool]:
        """Return ``(snapshot, stale)``; ``stale`` is True only for a labelled fallback."""
        token = self._token_fn()
        with self._cond:
            snap = self._snapshot
            if not force and snap is not None and snap.is_fresh(token):
                self._hits += 1
                return snap, False
            start_seq = self._build_seq
            if self._building:
                deadline = time.monotonic() + SNAPSHOT_SINGLE_FLIGHT_WAIT_SECONDS
                while self._building and time.monotonic() < deadline:
                    self._cond.wait(0.02)
                if self._build_seq != start_seq and self._snapshot is not None:
                    self._hits += 1
                    return self._snapshot, False
                token = self._token_fn()
            self._building = True

        error: Optional[BaseException] = None
        published: Optional[_Snapshot] = None
        build_attempts = 0
        try:
            for attempt in range(1, SNAPSHOT_BUILD_ATTEMPTS + 1):
                build_attempts = attempt
                token_before = self._token_fn()
                started = time.perf_counter()
                try:
                    candidate = self._builder(token_before)
                except Exception as exc:  # noqa: BLE001 - reported, never published
                    error = exc
                    if attempt < SNAPSHOT_BUILD_ATTEMPTS:
                        time.sleep(0.05 * attempt)
                        continue
                    break
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                token_after = self._token_fn()
                unstable = token_after != token_before
                candidate.build_ms = elapsed_ms
                candidate.build_attempts = attempt
                candidate.generation_unstable = unstable
                if unstable:
                    # The database changed while we were reading it: publish under the CURRENT
                    # generation and force an early revalidation instead of claiming freshness.
                    candidate.token = token_after
                    candidate.revalidate_at = time.monotonic() + SNAPSHOT_UNSTABLE_REVALIDATE_SECONDS
                    if attempt < SNAPSHOT_BUILD_ATTEMPTS:
                        error = RuntimeError("generation_changed_during_build")
                        continue
                published = candidate
                error = None
                break
        except BaseException as exc:  # noqa: BLE001 - include cancellation; never publish
            error = exc
        finally:
            with self._cond:
                self._building = False
                self._build_seq += 1
                if error is not None:
                    self._failures += 1
                    self._last_error = f"{type(error).__name__}: {error}"
                if published is not None:
                    self._snapshot = published
                    self._builds += 1
                    self._last_build_ms = published.build_ms
                    self._last_error = ""
                self._cond.notify_all()

        if published is not None:
            return published, False
        with self._cond:
            previous = self._snapshot
        if previous is not None and error is not None:
            # Honest degraded mode: serve the last good snapshot, explicitly labelled stale.
            return previous, True
        assert error is not None
        raise error

    def invalidate(self) -> None:
        with self._cond:
            self._snapshot = None
            self._cond.notify_all()

    def stats(self) -> Dict[str, Any]:
        with self._cond:
            snap = self._snapshot
            return {
                "builds": self._builds,
                "hits": self._hits,
                "failures": self._failures,
                "last_build_ms": round(self._last_build_ms, 1),
                "last_error": self._last_error,
                "has_snapshot": snap is not None,
                "current": snap.stats() if snap is not None else None,
            }


def open_readonly_sqlite(db_path: pathlib.Path) -> sqlite3.Connection:
    """Open an existing SQLite DB strictly read-only (mode=ro + query_only=ON, no create-on-missing, no immutable=1)."""
    p = pathlib.Path(db_path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"Configured SQLite database not found (create-on-missing refused): {p.name}")
    uri = f"file:{p.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA query_only = ON")
    return conn


class ReadOnlyEngineAdapter:
    """Thin, strictly read-only adapter over an existing MusicVault SQLite DB and optional local exports."""

    def __init__(
        self,
        *,
        db_path: pathlib.Path | str,
        config_dir: Optional[pathlib.Path | str] = None,
        export_dir: Optional[pathlib.Path | str] = None,
        report_dir: Optional[pathlib.Path | str] = None,
        demo_mode: bool = False,
    ) -> None:
        self.db_path = pathlib.Path(db_path)
        self.config_dir = pathlib.Path(config_dir) if config_dir else self.db_path.parent
        self.export_dir = pathlib.Path(export_dir) if export_dir else None
        # Authorised, dated benchmark/report directory (read-only JSON only). Never the engine DB.
        self.report_dir = pathlib.Path(report_dir) if report_dir else None
        self.demo_mode = bool(demo_mode)
        self._cache = SnapshotCache(builder=self._build_snapshot, token_fn=self.generation_token)

    def _build_ro_config(self) -> Config:
        # Construct Config pointing at config_dir WITHOUT calling save or writing .env
        cfg = Config(config_dir=self.config_dir)
        return cfg

    def _build_ro_db(self) -> Database:
        if not self.db_path.exists() or not self.db_path.is_file():
            raise FileNotFoundError(f"Database file does not exist: {self.db_path.name}")
        return Database(self.db_path, initialize=False, read_only=True)

    def _inspect_schema(self) -> Dict[str, Any]:
        with closing(open_readonly_sqlite(self.db_path)) as conn:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            schema_ver = 0
            if "schema_migrations" in tables:
                row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
                if row and row[0] is not None:
                    schema_ver = int(row[0])
            st = self.db_path.stat()
            source_mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
            return {
                "schema_version": schema_ver,
                "schema_supported": schema_ver in SUPPORTED_SCHEMA_VERSIONS,
                "tables": sorted(tables),
                "source_mtime_utc": source_mtime,
                "size_bytes": int(st.st_size),
            }

    def _check_ready(self) -> Dict[str, Any]:
        info = self._inspect_schema()
        if not info["schema_supported"]:
            raise ValueError(
                f"Unsupported SQLite schema version {info['schema_version']} (expected {SUPPORTED_SCHEMA_VERSIONS})"
            )
        return info

    # --- Shared canonical snapshot (one build per database generation) ---------------------- #

    def generation_token(self) -> str:
        return generation_token(self.db_path, self.config_dir)

    def snapshot_stats(self) -> Dict[str, Any]:
        return self._cache.stats()

    def invalidate_snapshot(self) -> None:
        self._cache.invalidate()

    def _get_snapshot(self, *, force: bool = False) -> Tuple[_Snapshot, bool]:
        return self._cache.get(force=force)

    def _build_snapshot(self, token: str) -> _Snapshot:
        state = self._load_canonical_state(scope="all")
        views = self._build_track_views(state)
        overviews = {scope: self._compute_overview(state, views, scope) for scope in ALL_SCOPES}
        coverage = {scope: _coverage_from_overview(overviews[scope], scope) for scope in ALL_SCOPES}
        return _Snapshot(
            token=token,
            observed_utc=str(state["observed_utc"]),
            schema_info=state["schema_info"],
            views=views,
            overviews=overviews,
            coverage=coverage,
            candidates_raw=state["candidates_raw"],
            completion=state["completion"],
            build_ms=0.0,
            build_attempts=1,
            generation_unstable=False,
        )

    def _load_canonical_state(self, scope: str = "all") -> Dict[str, Any]:
        schema_info = self._check_ready()
        cfg = self._build_ro_config()
        ro_db = self._build_ro_db()
        # One canonical completion pass feeds both the completion summary and the authority bundle.
        # ``scope="library"`` normalises to the same all-scope record set as ``scope="all"``.
        comp = build_completion_report(ro_db, cfg, scope="library", include_records=True)
        auth_bundle = load_authority_records(ro_db, cfg, scope=scope, completion_report=comp)

        with closing(open_readonly_sqlite(self.db_path)) as conn:
            tracks_raw: Dict[str, Dict[str, Any]] = {}
            for r in conn.execute(
                "SELECT file_id, name, size, parent_id, observed_parent_id, artist, title, duration, isrc, "
                "embedded_bpm, embedded_key, embedded_genre, identity_confidence, audio_format, "
                "hydration_status, research_status, quarantined, content_stale, version, last_scanned_utc "
                "FROM tracks"
            ).fetchall():
                tracks_raw[str(r["file_id"])] = dict(r)

            membership_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            if "root_membership" in schema_info["tables"]:
                for r in conn.execute(
                    "SELECT role, root_id, file_id, parent_id, path_json, scan_id, ambiguous FROM root_membership"
                ).fetchall():
                    membership_raw[str(r["file_id"])].append(dict(r))

            candidates_raw: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            if "candidates" in schema_info["tables"]:
                for r in conn.execute(
                    "SELECT c.id, c.file_id, c.provider, c.source_family, c.title, c.artists_json, c.duration, "
                    "c.isrc, c.bpm, c.key, c.genre_json, c.verification, c.is_stale, c.match_confidence, "
                    "c.created_utc, cp.genre_evidence_kind "
                    "FROM candidates c LEFT JOIN candidate_provenance cp ON cp.candidate_id = c.id"
                ).fetchall():
                    candidates_raw[str(r["file_id"])].append(dict(r))

        # Keep only the summary keys the app actually reports; the per-track rows stay out of memory.
        completion_summary = {
            key: comp.get(key) for key in ("version", "denominator", "core_completion")
        }

        return {
            "schema_info": schema_info,
            "config": cfg,
            "auth_bundle": auth_bundle,
            "completion": completion_summary,
            "tracks_raw": tracks_raw,
            "membership_raw": membership_raw,
            "candidates_raw": candidates_raw,
            "observed_utc": _utc_now(),
        }

    def get_health(self) -> Dict[str, Any]:
        db_label = _db_identity_label(self.db_path)
        try:
            info = self._inspect_schema()
            status = "ok" if info["schema_supported"] else "schema_unsupported"
            err = "" if info["schema_supported"] else f"Schema v{info['schema_version']} unsupported"
        except FileNotFoundError as exc:
            return {
                "status": "database_missing",
                "app_name": APP_NAME,
                "app_version": APP_VERSION,
                "api_version": API_VERSION,
                "engine_version": ENGINE_VERSION,
                "db_identity": db_label,
                "read_only": True,
                "demo_mode": self.demo_mode,
                "checked_utc": _utc_now(),
                "error": str(exc),
                "capabilities": self._capabilities(db_ok=False),
            }
        except sqlite3.OperationalError as exc:
            return {
                "status": "database_busy_or_unreadable",
                "app_name": APP_NAME,
                "app_version": APP_VERSION,
                "api_version": API_VERSION,
                "engine_version": ENGINE_VERSION,
                "db_identity": db_label,
                "read_only": True,
                "demo_mode": self.demo_mode,
                "checked_utc": _utc_now(),
                "error": f"SQLite read error: {exc}",
                "capabilities": self._capabilities(db_ok=False),
            }

        return {
            "status": status,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "api_version": API_VERSION,
            "engine_version": ENGINE_VERSION,
            "db_identity": db_label,
            "schema_version": info["schema_version"],
            "schema_supported": info["schema_supported"],
            "source_timestamp_utc": info["source_mtime_utc"],
            "checked_utc": _utc_now(),
            "read_only": True,
            "demo_mode": self.demo_mode,
            "error": err,
            "capabilities": self._capabilities(db_ok=info["schema_supported"]),
            "snapshot_cache": self._cache.stats(),
        }

    def _capabilities(self, *, db_ok: bool) -> Dict[str, Any]:
        return {
            "db_read_only": db_ok,
            "dashboard_overview": db_ok,
            "track_browser_and_detail": db_ok,
            "db_reconciliation_view": db_ok,
            "organisation_view": db_ok,
            "progress_history_from_reports": bool(self.report_dir),
            "identity_caveats": db_ok,
            "live_sheet_preflight": False,
            "live_drive_preflight": False,
            "canonical_v229_legacy_reconciliation": False,
            "canonical_v229_status": "provisional_not_approved",
            "mutations_or_approvals": False,
            "reason_live_unavailable": "This read-only candidate is strictly local DB read-only; live Google Sheets/Drive preflight and mutations are disabled.",
        }

    def _build_track_views(self, state: Mapping[str, Any]) -> List[Dict[str, Any]]:
        auth_tracks = list((state["auth_bundle"] or {}).get("tracks") or [])
        tracks_raw = state["tracks_raw"]
        membership_raw = state["membership_raw"]
        candidates_raw = state["candidates_raw"]

        views: List[Dict[str, Any]] = []
        for rec in auth_tracks:
            fid = str(rec.get("file_id") or "")
            if not fid:
                continue
            ta = track_authority(rec)
            tr = tracks_raw.get(fid) or {}
            mem = rec.get("membership") or {}
            role = str(mem.get("role") or MEMBERSHIP_UNKNOWN)
            mem_rows = membership_raw.get(fid) or []
            path_segs: List[str] = []
            if mem_rows:
                try:
                    parsed = json.loads(str(mem_rows[0].get("path_json") or "[]"))
                    if isinstance(parsed, list):
                        path_segs = [str(p) for p in parsed]
                except ValueError:
                    path_segs = []

            fields_auth = ta.get("fields") or {}
            f_summary: Dict[str, Dict[str, Any]] = {}
            holds: List[str] = []
            for fname in ("genre", "subgenre", "bpm", "key"):
                fa = fields_auth.get(fname) or {}
                raw_f = (rec.get("fields") or {}).get(fname) or {}
                hold = _text(fa.get("hold_reason"))
                if hold:
                    holds.append(f"{fname}:{hold}")
                val = _text(fa.get("resolved_value"))
                if fname == "bpm" and val:
                    try:
                        val = str(int(round(float(val))))
                    except ValueError:
                        pass
                elif fname == "key" and val:
                    val = canonical_camelot(val) or val
                dur = fa.get("durable_decision") or {}
                mlock = fa.get("manual_lock")
                f_summary[fname] = {
                    "accepted_value": val,
                    "confidence": _text(fa.get("confidence")),
                    "provenance": list(fa.get("provenance") or []),
                    "durable_value": _text(dur.get("value")),
                    "durable_state": _text(dur.get("state")),
                    "manual_locked": bool(mlock or _text(dur.get("state")).upper() in MANUAL_STATES),
                    "manual_lock_value": _text(mlock.get("value")) if isinstance(mlock, Mapping) else "",
                    "sheet_observed_value": _text(raw_f.get("sheet_value")),
                    "hold_reason": hold,
                    "hold_explanation": REASON_EXPLANATIONS.get(hold, hold.replace("_", " ")) if hold else "",
                    "trust": _text(fa.get("trust")),
                    "provenance_status": _text(fa.get("provenance_status")),
                    "acoustic_retired": bool(fa.get("acoustic_retired", True)),
                    "retired_evidence": bool(fa.get("retired_evidence")),
                    "has_conflict": bool(fa.get("conflicts")),
                    "sheet_update_eligible_local_only": bool(fa.get("sheet_update_eligible")),
                    "excluded_candidates": list(raw_f.get("excluded_candidates") or []),
                }

            # Embedded tags (populated raw facts, strictly separated from accepted decisions!)
            emb = {
                "bpm": _text(tr.get("embedded_bpm")),
                "key": _text(tr.get("embedded_key")),
                "genre": _text(tr.get("embedded_genre")),
            }

            # Parent routing & placement (observed from DB membership snapshot, NOT live Drive preflight!)
            # Honor explicit manual lock value for intended parent folder when present.
            parent_genre = (
                f_summary["genre"]["manual_lock_value"]
                if (f_summary["genre"]["manual_locked"] and f_summary["genre"]["manual_lock_value"])
                else f_summary["genre"]["accepted_value"]
            )
            parent_ready = bool(ta.get("parent_routing_eligible"))
            parent_hold = _text((ta.get("parent") or {}).get("hold_reason"))
            actual_folder = path_segs[0] if path_segs else ""
            actual_subfolder = path_segs[1] if len(path_segs) > 1 else ""
            placement = "unknown"
            if role == MEMBERSHIP_CONFLICT:
                placement = "membership_conflict"
            elif role == MEMBERSHIP_UNKNOWN:
                placement = "membership_unknown"
            elif role == MEMBERSHIP_SOURCE:
                placement = "source_pending"
            elif role == MEMBERSHIP_VAULT:
                if not parent_genre:
                    placement = "vault_unclassified_parent"
                elif actual_folder and _vault_parent_folder_key(actual_folder) == _vault_parent_folder_key(parent_genre):
                    placement = "vault_correct_nested" if actual_subfolder else "vault_correct_parent"
                else:
                    placement = "vault_wrong_parent"

            # Reconciliation status for this track across its 4 fields
            recon_fields = self._reconcile_track_fields(fid, f_summary, emb, candidates_raw.get(fid) or [], {})
            recon_buckets = sorted({rf["bucket"] for rf in recon_fields})
            primary_recon = _pick_primary_recon_bucket(recon_buckets)

            # v0.2.0: display-only identity caveats (never an engine decision) and one exclusive
            # organisation state derived from the canonical role/eligibility above.
            caveats = derive_identity_caveats(tr.get("artist"), tr.get("title"))
            view = {
                    "file_id": fid,
                    "name": _text(tr.get("name") or rec.get("name") or fid),
                    "artist": _text(tr.get("artist")),
                    "title": _text(tr.get("title")),
                    "duration_seconds": tr.get("duration"),
                    "isrc": _text(tr.get("isrc")),
                    "version": _text(tr.get("version")),
                    "audio_format": _text(tr.get("audio_format")),
                    "identity_verified": bool(rec.get("identity_verified")),
                    "quarantined": bool(rec.get("quarantined")),
                    "content_stale": bool(tr.get("content_stale")),
                    "membership_role": role,
                    "actual_path_segments": path_segs,
                    "actual_folder": actual_folder,
                    "actual_subfolder": actual_subfolder,
                    "intended_parent_folder": parent_genre,
                    "observed_placement": placement,
                    "parent_routing_eligible_local": parent_ready,
                    "parent_routing_hold": parent_hold,
                    "trust": {
                        "genre": _text(f_summary["genre"].get("trust")),
                        "subgenre": _text(f_summary["subgenre"].get("trust")),
                        "bpm": _text(f_summary["bpm"].get("trust")),
                        "key": _text(f_summary["key"].get("trust")),
                    },
                    "acoustic_policy": "RETIRED_all_acoustic_evidence",
                    "parent_routing_hold_explanation": REASON_EXPLANATIONS.get(parent_hold, parent_hold.replace("_", " ")) if parent_hold else "",
                    "fields": f_summary,
                    "embedded_tags": emb,
                    "reconciliation_status": primary_recon,
                    "reconciliation_fields": recon_fields,
                    "holds": holds,
                    "has_discrepancy": any(
                        rf["bucket"] in ("conflicts_review", "eligible_upgrades_preview_only")
                        for rf in recon_fields
                    )
                    or placement == "vault_wrong_parent",
                    "hydration_status": _text(tr.get("hydration_status")),
                    "research_status": _text(tr.get("research_status")),
                    "last_scanned_utc": _text(tr.get("last_scanned_utc")),
                    "identity_caveats": caveats,
                    "identity_caveat_codes": [c["code"] for c in caveats],
            }
            view["organisation_state"] = derive_organisation_state(view)
            view["organisation_holds"] = derive_organisation_holds(view)
            view["organisation_hold_codes"] = [h["code"] for h in view["organisation_holds"]]
            views.append(view)
        return views

    def _reconcile_track_fields(
        self,
        file_id: str,
        f_summary: Mapping[str, Mapping[str, Any]],
        embedded: Mapping[str, str],
        raw_candidates: Sequence[Mapping[str, Any]],
        acoustic: Mapping[str, Any],
    ) -> List[Dict[str, Any]]:
        """Derive truthful local DB reconciliation view per field without faking live Sheet state."""
        out: List[Dict[str, Any]] = []
        for fname in ("genre", "subgenre", "bpm", "key"):
            fs = f_summary[fname]
            acc = _text(fs["accepted_value"])
            dur = _text(fs["durable_value"])
            conf = _text(fs["confidence"])
            prov = list(fs["provenance"])
            locked = bool(fs["manual_locked"])
            hold = _text(fs["hold_reason"])
            has_conf = bool(fs["has_conflict"])
            emb_val = _text(embedded.get(fname if fname != "subgenre" else "genre"))
            if fname == "subgenre":
                emb_val = canonical_subgenre(emb_val) if emb_val and not is_subgenre_placeholder(emb_val) else ""
            elif fname == "genre":
                emb_val = canonical_genre(emb_val) if emb_val and not is_genre_placeholder(emb_val) else ""

            if locked:
                bucket = "protected_manual"
                reason = "Explicit manual lock protects this field."
            elif hold in ("acoustic_evidence_retired", "mixed_acoustic_evidence_retired") or fs.get("retired_evidence"):
                bucket = "conflicts_review"
                reason = "Retired acoustic or unknown-provenance evidence is held for review; it cannot support or correct this field."
            elif has_conf or hold in (HOLD_CONFLICT, HOLD_TEMPO_CONFLICT):
                bucket = "conflicts_review"
                reason = REASON_EXPLANATIONS.get(hold, "Conflicting evidence requires manual review.")
            elif dur and acc and values_agree(fname, dur, acc):
                bucket = "same_value_provenance_improvements" if prov else "weaker_retained"
                reason = "Accepted internal value matches current eligible evidence (no display rewrite needed)."
            elif dur and acc and not values_agree(fname, dur, acc):
                if conf == "HIGH" and prov:
                    bucket = "eligible_upgrades_preview_only"
                    reason = "Stronger eligible evidence differs from durable DB value (preview only; live Sheet preflight is unavailable in this read-only candidate)."
                else:
                    bucket = "conflicts_review"
                    reason = "Candidate disagrees with durable value without HIGH corroborated proof."
            elif not dur and acc:
                if emb_val and values_agree(fname, emb_val, acc):
                    bucket = "same_value_provenance_improvements"
                    reason = "Eligible evidence supports embedded value; internal durable registration pending."
                else:
                    bucket = "fill_gaps"
                    reason = "Eligible canonical value available to fill missing durable decision (read-only preview)."
            elif not acc and (dur or emb_val):
                bucket = "unknown_legacy_provenance"
                reason = "Existing embedded/legacy value lacks current cleared provenance (not treated as wrong or low confidence)."
            else:
                bucket = "unavailable_or_missing"
                reason = REASON_EXPLANATIONS.get(hold, "No eligible resolved value in local DB yet.")

            out.append(
                {
                    "file_id": file_id,
                    "field": fname,
                    "observed_sheet_value": None,  # Live Sheet read is NOT executed in v0.1.0 alpha!
                    "observed_sheet_status": "unavailable_live_sheet_not_read",
                    "embedded_value": emb_val,
                    "durable_decision_value": dur,
                    "durable_decision_state": _text(fs["durable_state"]),
                    "candidate_value": acc,
                    "provenance": prov,
                    "confidence": conf,
                    "manual_locked": locked,
                    "hold_reason": hold,
                    "bucket": bucket,
                    "reason": reason,
                    "executable_in_alpha": False,
                }
            )
        return out

    def _compute_overview(
        self, state: Mapping[str, Any], views: Sequence[Mapping[str, Any]], scope: str
    ) -> Dict[str, Any]:
        schema_info = state["schema_info"]

        # Exact Source + Vault union counts
        role_counts = Counter(v["membership_role"] for v in views)
        total_unique = len(views)
        scoped_views = [
            v for v in views
            if scope == "all"
            or (scope == "source" and v["membership_role"] == MEMBERSHIP_SOURCE)
            or (scope in ("vault", "destination") and v["membership_role"] == MEMBERSHIP_VAULT)
        ]
        denom = len(scoped_views)

        per_field: Dict[str, Dict[str, Any]] = {}
        for fname in ("genre", "subgenre", "bpm", "key"):
            populated_emb = sum(1 for v in scoped_views if bool(v["embedded_tags"].get(fname if fname != "subgenre" else "genre")))
            accepted = sum(1 for v in scoped_views if bool(v["fields"][fname]["accepted_value"]))
            high_conf = sum(1 for v in scoped_views if v["fields"][fname]["accepted_value"] and v["fields"][fname]["confidence"] == "HIGH")
            med_conf = sum(1 for v in scoped_views if v["fields"][fname]["accepted_value"] and v["fields"][fname]["confidence"] == "MEDIUM")
            durable_n = sum(1 for v in scoped_views if bool(v["fields"][fname]["durable_value"]))
            locked_n = sum(1 for v in scoped_views if v["fields"][fname]["manual_locked"])
            conflict_n = sum(1 for v in scoped_views if v["fields"][fname]["has_conflict"] or v["fields"][fname]["hold_reason"] in (HOLD_CONFLICT, HOLD_TEMPO_CONFLICT))
            per_field[fname] = {
                "denominator": denom,
                "populated_embedded_count": populated_emb if fname != "subgenre" else None,
                "accepted_usable_count": accepted,
                "accepted_usable_pct": round((accepted / denom) * 100.0, 1) if denom else 0.0,
                "high_confidence_count": high_conf,
                "medium_confidence_count": med_conf,
                "durable_decision_count": durable_n,
                "manual_locked_count": locked_n,
                "conflict_count": conflict_n,
                "sheet_synced_count": None,  # Unavailable without live Sheet read!
                "sheet_synced_status": "unavailable_live_sheet_not_read",
            }

        identity_verified_n = sum(1 for v in scoped_views if v["identity_verified"])
        parent_ready_n = sum(1 for v in scoped_views if v["parent_routing_eligible_local"])
        placement_counts = Counter(v["observed_placement"] for v in scoped_views)
        recon_counts = Counter(v["reconciliation_status"] for v in scoped_views)

        # v0.2.0: explicit, non-interchangeable aggregates. Each one carries its denominator and a
        # definition; unavailable live values stay None (never 0).
        placement = _placement_summary(scoped_views)
        caveat_views = [v for v in scoped_views if v["identity_caveat_codes"]]
        caveat_by_code: Counter = Counter()
        for v in caveat_views:
            for code in v["identity_caveat_codes"]:
                caveat_by_code[code] += 1

        metadata_state: Dict[str, Dict[str, Any]] = {}
        for fname in ("genre", "subgenre", "bpm", "key"):
            pf = per_field[fname]
            accepted_n = int(pf["accepted_usable_count"])
            durable_n = int(pf["durable_decision_count"])
            accepted_not_durable = sum(
                1
                for v in scoped_views
                if v["fields"][fname]["accepted_value"] and not v["fields"][fname]["durable_value"]
            )
            durable_not_accepted = sum(
                1
                for v in scoped_views
                if v["fields"][fname]["durable_value"] and not v["fields"][fname]["accepted_value"]
            )
            metadata_state[fname] = {
                "denominator": denom,
                "populated_count": pf["populated_embedded_count"],
                "populated_source": "embedded_tags" if fname != "subgenre" else "not_separately_recorded",
                "accepted_count": accepted_n,
                "durable_count": durable_n,
                "accepted_not_durable_count": accepted_not_durable,
                "durable_not_accepted_count": durable_not_accepted,
                "written_verified_in_sheet_count": None,
                "written_verified_in_sheet_status": "unavailable_live_sheet_not_read",
                "optional": fname == "subgenre",
                "blank_is_not_a_failure": fname == "subgenre",
            }

        return {
            "app_version": APP_VERSION,
            "engine_version": ENGINE_VERSION,
            "db_identity": _db_identity_label(self.db_path),
            "schema_version": schema_info["schema_version"],
            "source_timestamp_utc": schema_info["source_mtime_utc"],
            "observed_utc": state["observed_utc"],
            "read_only": True,
            "demo_mode": self.demo_mode,
            "scope": scope,
            "basis": {
                "source": "current_local_snapshot",
                "label": "CURRENT LOCAL DB SNAPSHOT",
                "as_of_utc": state["observed_utc"],
                "source_timestamp_utc": schema_info["source_mtime_utc"],
                "scope": scope,
                "denominator": denom,
                "live_preflight_available": False,
                "live_preflight_reason": "Strictly read-only local candidate: no live Google Sheets or Drive call is made.",
                "previous_report_used": False,
            },
            "union_membership": {
                "total_unique_track_ids": total_unique,
                "source_only": int(role_counts[MEMBERSHIP_SOURCE]),
                "vault_only": int(role_counts[MEMBERSHIP_VAULT]),
                "overlap_conflict": int(role_counts[MEMBERSHIP_CONFLICT]),
                "unknown_or_missing": int(role_counts[MEMBERSHIP_UNKNOWN]),
            },
            "scoped_denominator": denom,
            "identity_coverage": {
                "verified_count": identity_verified_n,
                "denominator": denom,
                "pct": round((identity_verified_n / denom) * 100.0, 1) if denom else 0.0,
            },
            "identity_caveats": {
                "count": len(caveat_views),
                "denominator": denom,
                "by_code": dict(caveat_by_code),
                "definitions": IDENTITY_CAVEAT_DEFINITIONS,
                "note": (
                    "Caveats only: a punctuation-only title such as '-' is surfaced for review. The app "
                    "does not change engine identity policy, acceptance or any stored value."
                ),
            },
            "per_field_coverage": per_field,
            "metadata_state": metadata_state,
            "placement": placement,
            "parent_routing": {
                "eligible_local_count": parent_ready_n,
                "denominator": denom,
                "live_executable_ready_count": None,
                "live_preflight_status": "unavailable_read_only_alpha",
                "observed_placements": dict(placement_counts),
            },
            "routing": {
                "classification_eligible_count": placement["classification_eligible"],
                "live_executable_ready_count": None,
                "live_preflight_status": "unavailable_read_only_alpha",
                "denominator": denom,
                "note": (
                    "Classification eligibility prepares a parent genre. Live execution readiness needs a "
                    "fresh Drive destination preflight, which this read-only candidate does not perform."
                ),
            },
            "research": research_terminality(v["research_status"] for v in scoped_views),
            "reconciliation_summary": {
                "by_track_status": dict(recon_counts),
                "canonical_v229_legacy_reconciliation_available": False,
                "live_sheet_observed": False,
            },
            "canonical_completion": {
                "version": (state["completion"] or {}).get("version"),
                "denominator": (state["completion"] or {}).get("denominator"),
                "core_completion": (state["completion"] or {}).get("core_completion"),
            },
            "capabilities": self._capabilities(db_ok=True),
        }

    @staticmethod
    def _snapshot_envelope(payload: Dict[str, Any], snap: _Snapshot, stale: bool) -> Dict[str, Any]:
        payload["data_stale"] = stale
        payload["snapshot_as_of_utc"] = snap.observed_utc
        payload["snapshot_generation"] = snap.token
        if stale:
            payload["data_stale_reason"] = "refresh_failed_serving_last_good_snapshot"
        return payload

    def get_overview(self, scope: str = "all", *, refresh: bool = False) -> Dict[str, Any]:
        snap, stale = self._get_snapshot(force=refresh)
        return self._snapshot_envelope(copy.deepcopy(snap.overviews[scope]), snap, stale)

    def get_coverage(self, scope: str = "all", *, refresh: bool = False) -> Dict[str, Any]:
        snap, stale = self._get_snapshot(force=refresh)
        return self._snapshot_envelope(copy.deepcopy(snap.coverage[scope]), snap, stale)

    def list_tracks(
        self,
        *,
        q: str = "",
        membership: str = "",
        scope: str = "",
        genre: str = "",
        subgenre: str = "",
        field_state: str = "",
        confidence: str = "",
        routing_ready: Optional[bool] = None,
        hold_reason: str = "",
        discrepancy_only: bool = False,
        reconciliation_status: str = "",
        bpm_min: Optional[int] = None,
        bpm_max: Optional[int] = None,
        key: str = "",
        missing_fields: Sequence[str] = (),
        conflicts_only: bool = False,
        identity_caveats_only: bool = False,
        placement: str = "",
        sort: str = "name",
        order: str = "asc",
        page: int = 1,
        page_size: int = 25,
    ) -> Dict[str, Any]:
        snap, stale = self._get_snapshot()
        views = snap.views

        q_low = q.strip().lower()
        mem_f = membership.strip().lower()
        scope_f = scope.strip().lower()
        gen_f = genre.strip().lower()
        sub_f = subgenre.strip().lower()
        st_f = field_state.strip().lower()
        conf_f = confidence.strip().upper()
        hold_f = hold_reason.strip().lower()
        recon_f = reconciliation_status.strip().lower()
        key_f = (canonical_camelot(key) or "").upper() if key.strip() else ""
        placement_f = placement.strip().lower()
        missing_wanted = [m.strip().lower() for m in missing_fields if m.strip()]

        def _field_int_bpm(v: Mapping[str, Any]) -> Optional[int]:
            raw = _text(v["fields"]["bpm"]["accepted_value"])
            try:
                return int(round(float(raw)))
            except (TypeError, ValueError):
                return None

        filtered: List[Dict[str, Any]] = []
        for v in views:
            if scope_f == "source" and v["membership_role"] != MEMBERSHIP_SOURCE:
                continue
            if scope_f == "vault" and v["membership_role"] != MEMBERSHIP_VAULT:
                continue
            if placement_f and v.get("organisation_state") != placement_f:
                continue
            if bpm_min is not None or bpm_max is not None:
                value = _field_int_bpm(v)
                if value is None:
                    continue
                if bpm_min is not None and value < int(bpm_min):
                    continue
                if bpm_max is not None and value > int(bpm_max):
                    continue
            if key_f and _text(v["fields"]["key"]["accepted_value"]) != key_f:
                continue
            if missing_wanted and not all(
                not _text(v["fields"].get(m, {}).get("accepted_value")) for m in missing_wanted if m in ("genre", "subgenre", "bpm", "key")
            ):
                continue
            if conflicts_only and not (
                any(v["fields"][f]["has_conflict"] for f in ("genre", "subgenre", "bpm", "key"))
                or any(str(c).startswith("field_conflict") for c in v.get("organisation_hold_codes") or [])
            ):
                continue
            if identity_caveats_only and not v.get("identity_caveats"):
                continue
            if q_low and not (
                q_low in v["name"].lower()
                or q_low in v["artist"].lower()
                or q_low in v["title"].lower()
                or q_low in v["file_id"].lower()
            ):
                continue
            if mem_f and v["membership_role"].lower() != mem_f:
                continue
            if gen_f and v["fields"]["genre"]["accepted_value"].lower() != gen_f:
                continue
            if sub_f and v["fields"]["subgenre"]["accepted_value"].lower() != sub_f:
                continue
            if conf_f and not any(v["fields"][f]["confidence"] == conf_f for f in ("genre", "subgenre", "bpm", "key")):
                continue
            if st_f == "locked" and not any(v["fields"][f]["manual_locked"] for f in ("genre", "subgenre", "bpm", "key")):
                continue
            if st_f == "missing_key" and bool(v["fields"]["key"]["accepted_value"]):
                continue
            if st_f == "missing_bpm" and bool(v["fields"]["bpm"]["accepted_value"]):
                continue
            if st_f == "missing_genre" and bool(v["fields"]["genre"]["accepted_value"]):
                continue
            if routing_ready is not None and bool(v["parent_routing_eligible_local"]) != bool(routing_ready):
                continue
            if hold_f and not any(hold_f in h.lower() for h in v["holds"]) and hold_f not in v["parent_routing_hold"].lower() and not any(
                hold_f in str(code).lower() for code in v.get("organisation_hold_codes") or []
            ):
                continue
            if discrepancy_only and not v["has_discrepancy"]:
                continue
            if recon_f and v["reconciliation_status"].lower() != recon_f:
                continue
            filtered.append(v)

        sort_key = ALLOWLISTED_TRACK_SORTS.get(sort.strip().lower(), "name")
        reverse = order.strip().lower() == "desc"

        def _sort_val(item: Mapping[str, Any]) -> Any:
            if sort_key == "genre":
                return item["fields"]["genre"]["accepted_value"].lower()
            if sort_key == "bpm":
                raw = item["fields"]["bpm"]["accepted_value"]
                return int(raw) if raw.isdigit() else -1
            if sort_key == "key":
                return item["fields"]["key"]["accepted_value"]
            if sort_key == "role":
                return item["membership_role"]
            return str(item.get(sort_key) or "").lower()

        filtered.sort(key=_sort_val, reverse=reverse)

        p_size = min(max(1, int(page_size)), MAX_PAGE_SIZE)
        p_num = max(1, int(page))
        total = len(filtered)
        start = (p_num - 1) * p_size
        page_items = filtered[start : start + p_size]

        return self._snapshot_envelope({
            "total": total,
            "page": p_num,
            "page_size": p_size,
            "total_pages": max(1, (total + p_size - 1) // p_size),
            "sort": sort_key,
            "order": "desc" if reverse else "asc",
            "source_timestamp_utc": snap.source_timestamp_utc,
            "items": [
                {
                    "file_id": it["file_id"],
                    "name": it["name"],
                    "artist": it["artist"],
                    "title": it["title"],
                    "membership_role": it["membership_role"],
                    "observed_placement": it["observed_placement"],
                    "genre": it["fields"]["genre"]["accepted_value"],
                    "subgenre": it["fields"]["subgenre"]["accepted_value"],
                    "bpm": int(it["fields"]["bpm"]["accepted_value"]) if it["fields"]["bpm"]["accepted_value"].isdigit() else None,
                    "key": it["fields"]["key"]["accepted_value"],
                    "parent_routing_eligible_local": it["parent_routing_eligible_local"],
                    "parent_routing_hold": it["parent_routing_hold"],
                    "reconciliation_status": it["reconciliation_status"],
                    "has_discrepancy": it["has_discrepancy"],
                    "holds": it["holds"],
                    "identity_caveats": it["identity_caveats"],
                    "placement_state": it["organisation_state"],
                    "observed_placement": it["observed_placement"],
                    "organisation_hold_codes": it.get("organisation_hold_codes") or [],
                }
                for it in page_items
            ],
        }, snap, stale)

    def get_track_detail(self, stable_id: str) -> Optional[Dict[str, Any]]:
        snap, stale = self._get_snapshot()
        views = snap.views
        match = next((v for v in views if v["file_id"] == stable_id), None)
        if match is None:
            return None

        cands = snap.candidates_raw.get(stable_id) or []
        formatted_cands: List[Dict[str, Any]] = []
        for c in cands:
            try:
                genres = json.loads(c.get("genre_json") or "[]")
            except ValueError:
                genres = []
            try:
                artists = json.loads(c.get("artists_json") or "[]")
            except ValueError:
                artists = []
            formatted_cands.append(
                {
                    "provider": _text(c.get("provider")),
                    "source_family": _text(c.get("source_family")),
                    "title": _text(c.get("title")),
                    "artists": artists,
                    "duration": c.get("duration"),
                    "isrc": _text(c.get("isrc")),
                    "bpm": c.get("bpm"),
                    "key": _text(c.get("key")),
                    "genres": genres,
                    "verification": _text(c.get("verification")),
                    "genre_evidence_kind": _text(c.get("genre_evidence_kind")),
                    "is_stale": bool(c.get("is_stale")),
                    "created_utc": _text(c.get("created_utc")),
                }
            )

        with closing(open_readonly_sqlite(self.db_path)) as conn:
            # v2.2.10: stored acoustic rows are retired history; Local never displays or uses them.
            audit_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT event_type, created_utc FROM audit_log WHERE file_id = ? ORDER BY id DESC LIMIT 20",
                    (stable_id,),
                ).fetchall()
            ]

        formatted_cands = [
            c for c in formatted_cands
            if not is_acoustic_evidence_token(c.get("source_family"))
            and not is_acoustic_evidence_token(c.get("provider"))
        ]
        return self._snapshot_envelope(copy.deepcopy({
            **match,
            "candidates": formatted_cands,
            "field_alternatives": _field_alternatives(match, formatted_cands, None),
            "acoustic_analysis": None,
            "acoustic_policy": "RETIRED_all_acoustic_evidence",
            "acoustic_retired": True,
            "processing_history": audit_rows,
            "organisation_holds": match.get("organisation_holds") or [],
            "sheet_observation": {
                "available": False,
                "status": "unavailable_live_sheet_not_read",
                "note": "Existing Sheet cell values are not read by this read-only candidate. A stored sheet_value is shown only when the database recorded one.",
            },
            "source_timestamp_utc": snap.source_timestamp_utc,
        }), snap, stale)

    def get_reconciliation(self, *, bucket: str = "", field: str = "", confidence: str = "", page: int = 1, page_size: int = 25) -> Dict[str, Any]:
        snap, stale = self._get_snapshot()
        views = snap.views
        all_field_rows: List[Dict[str, Any]] = []
        bucket_counts: Counter = Counter()
        bucket_tracks: Dict[str, Set[str]] = defaultdict(set)
        field_filter = field.strip().lower()
        conf_filter = confidence.strip().upper()
        for v in views:
            for rf in v["reconciliation_fields"]:
                bucket_counts[rf["bucket"]] += 1
                bucket_tracks[rf["bucket"]].add(v["file_id"])
                row = {
                    **rf,
                    "name": v["name"],
                    "artist": v["artist"],
                    "title": v["title"],
                    "membership_role": v["membership_role"],
                    "observed_placement": v["observed_placement"],
                    "review_priority": _review_priority(rf),
                }
                if bucket and rf["bucket"] != bucket:
                    continue
                if field_filter and rf["field"] != field_filter:
                    continue
                if conf_filter and str(rf["confidence"] or "").upper() != conf_filter:
                    continue
                all_field_rows.append(row)

        p_size = min(max(1, int(page_size)), MAX_PAGE_SIZE)
        p_num = max(1, int(page))
        total = len(all_field_rows)
        start = (p_num - 1) * p_size
        total_tracks_in_view = len({r["file_id"] for r in all_field_rows})

        return self._snapshot_envelope({
            "source_timestamp_utc": snap.source_timestamp_utc,
            "canonical_v229_legacy_reconciliation_available": False,
            "live_sheet_observed": False,
            "availability_note": (
                "Showing local DB reconciliation (durable decisions vs eligible candidates vs manual locks vs embedded tags) "
                "across all Source and Vault tracks. Live Google Sheets cell comparison requires live Sheet preflight, which is "
                "disabled in this read-only candidate."
            ),
            "bucket_counts": dict(bucket_counts),
            "bucket_track_counts": {name: len(ids) for name, ids in bucket_tracks.items()},
            "field_counts": dict(Counter(r["field"] for r in all_field_rows)),
            "track_counts": {
                "distinct_tracks_in_filter": total_tracks_in_view,
                "field_rows_in_filter": total,
                "note": "Field rows and distinct tracks are different quantities and are never added together.",
            },
            "total": total,
            "page": p_num,
            "page_size": p_size,
            "total_pages": max(1, (total + p_size - 1) // p_size),
            "items": copy.deepcopy(all_field_rows[start : start + p_size]),
        }, snap, stale)

    def get_reconciliation_track(self, stable_id: str) -> Optional[Dict[str, Any]]:
        detail = self.get_track_detail(stable_id)
        if detail is None:
            return None
        return {
            "file_id": detail["file_id"],
            "name": detail["name"],
            "membership_role": detail["membership_role"],
            "observed_placement": detail["observed_placement"],
            "canonical_v229_legacy_reconciliation_available": False,
            "live_sheet_observed": False,
            "fields": detail["reconciliation_fields"],
            "source_timestamp_utc": detail["source_timestamp_utc"],
            "data_stale": detail.get("data_stale", False),
            "snapshot_as_of_utc": detail.get("snapshot_as_of_utc"),
        }

    def get_routing(self) -> Dict[str, Any]:
        snap, stale = self._get_snapshot()
        views = snap.views
        by_placement = Counter(v["observed_placement"] for v in views)
        initial_source_ready = [
            v["file_id"]
            for v in views
            if v["membership_role"] == MEMBERSHIP_SOURCE and v["parent_routing_eligible_local"]
        ]
        corrective_vault_ready = [
            v["file_id"]
            for v in views
            if v["observed_placement"] == "vault_wrong_parent" and v["parent_routing_eligible_local"]
        ]
        return self._snapshot_envelope({
            "source_timestamp_utc": snap.source_timestamp_utc,
            "live_drive_preflight_available": False,
            "destination_folder_verification": "unknown_incomplete_evidence_offline_alpha",
            "observed_placements": dict(by_placement),
            "initial_source_moves_local_eligible_count": len(initial_source_ready),
            "corrective_vault_moves_local_eligible_count": len(corrective_vault_ready),
            "initial_sample_ids": initial_source_ready[:50],
            "corrective_sample_ids": corrective_vault_ready[:50],
            "executable_in_alpha": False,
        }, snap, stale)

    def get_sheet_status(self) -> Dict[str, Any]:
        schema_info = self._check_ready()
        export_entries: List[Dict[str, Any]] = []
        if self.export_dir and self.export_dir.exists():
            try:
                man = read_export_manifest(self.export_dir)
                export_entries = list(man.get("exports") or [])[-10:]
            except Exception:  # noqa: BLE001
                export_entries = []

        with closing(open_readonly_sqlite(self.db_path)) as conn:
            manifest_counts = {
                str(r["status"]): int(r["n"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM rollback_manifests WHERE manifest_id LIKE 'sheet%' GROUP BY status"
                ).fetchall()
            } if "rollback_manifests" in schema_info["tables"] else {}

        return {
            "source_timestamp_utc": schema_info["source_mtime_utc"],
            "live_sheet_read_available": False,
            "availability_note": "Live Google Sheets cells are not fetched in read-only alpha v0.1.0. Run CLI `bpm-type-audit` / `sheet-batches --action reconcile` for live preflight.",
            "recorded_sheet_manifest_counts": manifest_counts,
            "recent_local_exports_count": len(export_entries),
            "executable_in_alpha": False,
        }

    def get_history(self) -> Dict[str, Any]:
        schema_info = self._check_ready()
        snapshots: List[Dict[str, Any]] = []
        with closing(open_readonly_sqlite(self.db_path)) as conn:
            if "scan_runs" in schema_info["tables"]:
                for r in conn.execute(
                    "SELECT scan_id, started_utc, completed_utc, status, seen_count FROM scan_runs ORDER BY rowid ASC LIMIT 100"
                ).fetchall():
                    snapshots.append(
                        {
                            "kind": "scan_run",
                            "run_id": _text(r["scan_id"]),
                            "timestamp_utc": _text(r["completed_utc"] or r["started_utc"]),
                            "status": _text(r["status"]),
                            "metric_label": "seen_files",
                            "value": int(r["seen_count"] or 0),
                        }
                    )
            if "replay_runs" in schema_info["tables"]:
                for r in conn.execute(
                    "SELECT run_id, started_utc, updated_utc, status, total_selected, processed_count FROM replay_runs ORDER BY rowid ASC LIMIT 100"
                ).fetchall():
                    snapshots.append(
                        {
                            "kind": "replay_run",
                            "run_id": _text(r["run_id"]),
                            "timestamp_utc": _text(r["updated_utc"] or r["started_utc"]),
                            "status": _text(r["status"]),
                            "metric_label": "processed_tracks",
                            "value": int(r["processed_count"] or 0),
                            "denominator": int(r["total_selected"] or 0),
                        }
                    )
        snapshots.sort(key=lambda s: s["timestamp_utc"])
        return {
            "source_timestamp_utc": schema_info["source_mtime_utc"],
            "has_history": len(snapshots) > 0,
            "snapshots": snapshots,
        }

    def get_activity(self) -> Dict[str, Any]:
        schema_info = self._check_ready()
        telemetry: Dict[str, Any] = {}
        live_entries: List[Dict[str, Any]] = []
        active_count = 0
        finished_count = 0
        live_available = False
        try:
            # v0.2.0 fix: read_live_operations returns one dict (schema/available/active/operations),
            # not an iterable of operations.
            live_doc = read_live_operations(path=pathlib.Path(self.config_dir) / "live_progress")
            if isinstance(live_doc, Mapping):
                live_available = bool(live_doc.get("available"))
                active_count = int(live_doc.get("active") or 0)
                finished_count = int(live_doc.get("finished") or 0)
                for op in live_doc.get("operations") or []:
                    live_entries.append(_redact_live_operation(op))
            telemetry["engine_live_progress"] = "available" if live_available else "directory_missing"
            telemetry["live_progress_as_of_utc"] = str((live_doc or {}).get("as_of_utc") or "") if isinstance(live_doc, Mapping) else ""
        except Exception as exc:  # noqa: BLE001 - telemetry is optional, never fatal
            telemetry["engine_live_progress"] = "unavailable"
            telemetry["engine_live_progress_error"] = f"{type(exc).__name__}"

        runs: List[Dict[str, Any]] = []
        provider_stats: Dict[str, Dict[str, int]] = defaultdict(dict)
        latest_completion = ""
        latest_error = ""
        latest_error_utc = ""
        with closing(open_readonly_sqlite(self.db_path)) as conn:
            for tbl, id_c, st_c, ts_c in (
                ("process_runs", "id", "phase", "updated_utc"),
                ("validation_runs", "run_id", "status", "updated_utc"),
                ("key_research_runs", "run_id", "status", "updated_utc"),
                ("scan_runs", "scan_id", "status", "completed_utc"),
            ):
                if tbl not in schema_info["tables"]:
                    continue
                for r in conn.execute(
                    f"SELECT {id_c} AS rid, {st_c} AS st, {ts_c} AS ts FROM {tbl} ORDER BY rowid DESC LIMIT 15"
                ).fetchall():
                    raw_st = _text(r["st"]).lower()
                    norm_st = "finished" if raw_st in ("completed", "done", "finished", "success") else (
                        "failed" if raw_st in ("failed", "error") else (
                            "interrupted" if raw_st in ("interrupted", "cancelled") else "recorded_historical"
                        )
                    )
                    ts = _text(r["ts"])
                    if norm_st == "finished" and ts > latest_completion:
                        latest_completion = ts
                    if norm_st == "failed" and ts > latest_error_utc:
                        latest_error_utc, latest_error = ts, f"{tbl} run {_text(r['rid'])} reported status {_text(r['st'])}"
                    runs.append(
                        {
                            "table": tbl,
                            "run_id": _text(r["rid"]),
                            "raw_status": _text(r["st"]),
                            "normalized_state": norm_st,
                            "timestamp_utc": ts,
                        }
                    )
            if "provider_metrics" in schema_info["tables"]:
                for r in conn.execute("SELECT provider, metric, value FROM provider_metrics").fetchall():
                    provider_stats[_text(r["provider"])][_text(r["metric"])] = int(r["value"] or 0)

        runs.sort(key=lambda r: str(r["timestamp_utc"]), reverse=True)
        telemetry["persisted_runs"] = "available" if runs else "no_recorded_runs"
        telemetry["app_snapshot"] = "ok"

        return {
            "source_timestamp_utc": schema_info["source_mtime_utc"],
            "live": {
                "available": live_available,
                "active_count": active_count,
                "completed_count": finished_count,
                "operations": live_entries,
                "unavailable_reason": "" if live_available else "No live_progress directory is present for this config directory.",
            },
            "persisted": {
                "runs": runs,
                "latest_completion_utc": latest_completion,
                "latest_error_utc": latest_error_utc,
                "latest_error": latest_error,
            },
            # Kept for older clients: same redacted live entries, never invented activity.
            "live_operations": live_entries,
            "persisted_runs": runs,
            "provider_metrics": dict(provider_stats),
            "telemetry": telemetry,
            "note": (
                "Old completed runs are never marked active. Live state reflects reconciled live_progress "
                "records only; a missing directory or field is unavailable, never zero activity."
            ),
        }

    def get_organisation(
        self,
        *,
        scope: str = "all",
        state: str = "",
        page: int = 1,
        page_size: int = 25,
    ) -> Dict[str, Any]:
        """Organisation view: distinct physical/canonical quantities plus a filtered track list."""
        snap, stale = self._get_snapshot()
        scope_f = scope.strip().lower()
        scoped = [
            v
            for v in snap.views
            if scope_f == "all"
            or (scope_f == "source" and v["membership_role"] == MEMBERSHIP_SOURCE)
            or (scope_f in ("vault", "destination") and v["membership_role"] == MEMBERSHIP_VAULT)
        ]
        summary = _placement_summary(scoped)
        summary["scope"] = scope_f
        summary["live_drive_preflight_available"] = False
        summary["live_drive_preflight_status"] = "unavailable_read_only_candidate"
        summary["executable"] = False

        state_f = state.strip().lower()
        items = [v for v in scoped if not state_f or v.get("organisation_state") == state_f]
        items.sort(key=lambda v: (str(v.get("organisation_state")), str(v.get("name")).lower()))
        p_size = min(max(1, int(page_size)), MAX_PAGE_SIZE)
        p_num = max(1, int(page))
        start = (p_num - 1) * p_size
        return self._snapshot_envelope(
            {
                "summary": summary,
                "state_filter": state_f,
                "state_definitions": ORGANISATION_STATE_DEFINITIONS,
                "hold_definitions": ORGANISATION_HOLD_DEFINITIONS,
                "quantity_definitions": ORGANISATION_QUANTITY_DEFINITIONS,
                "total": len(items),
                "page": p_num,
                "page_size": p_size,
                "total_pages": max(1, (len(items) + p_size - 1) // p_size),
                "items": [
                    {
                        "file_id": v["file_id"],
                        "name": v["name"],
                        "artist": v["artist"],
                        "title": v["title"],
                        "membership_role": v["membership_role"],
                        "placement_state": v["organisation_state"],
                        "observed_placement": v["observed_placement"],
                        "actual_folder": v["actual_folder"],
                        "actual_subfolder": v["actual_subfolder"],
                        "intended_parent_folder": v["intended_parent_folder"],
                        "parent_routing_eligible_local": v["parent_routing_eligible_local"],
                        "holds": v.get("organisation_holds") or [],
                        "identity_caveats": v.get("identity_caveats") or [],
                    }
                    for v in items[start : start + p_size]
                ],
            },
            snap,
            stale,
        )

    def get_progress_history(self) -> Dict[str, Any]:
        """Dated, authorised report observations only. Never writes history into the engine DB."""
        history = summarise_report_history(self.report_dir)
        history["capture_basis"] = "authorised_dated_report_files"
        history["writes_history_to_database"] = False
        history["app_version"] = APP_VERSION
        history["engine_version"] = ENGINE_VERSION
        history["current_snapshot_metrics_separate"] = True
        return history

    def get_glossary(self) -> Dict[str, Any]:
        return {
            "app_version": APP_VERSION,
            "engine_version": ENGINE_VERSION,
            "glossary": METRIC_GLOSSARY,
            "reason_codes": REASON_EXPLANATIONS,
            "organisation_states": ORGANISATION_STATE_DEFINITIONS,
            "organisation_quantities": ORGANISATION_QUANTITY_DEFINITIONS,
            "organisation_holds": ORGANISATION_HOLD_DEFINITIONS,
            "identity_caveats": IDENTITY_CAVEAT_DEFINITIONS,
            "compatibility_matrix": {
                "v2.2.8.1": "Verified base (read-only DB/authority/completion/activity supported; live Sheet/Drive preflight disabled).",
                "v2.2.9_rc2": (
                    "Provisional only. RC2 (code 7a82e57, tip 7afa690) is not approved: release, tags and deployment "
                    "remain HOLD. Not merged into this app candidate."
                ),
                "v2.2.9_legacy_reconciliation": "Deferred integration — detected via capability flag, not version string.",
                "v2.2.9_ai_key_recovery": "Deferred integration — optional, never required.",
            },
        }


def _placement_summary(views: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Distinct organisation quantities for one scope.

    ``state_counts`` are mutually exclusive and sum to the denominator. The other quantities are
    explicitly labelled non-exclusive (a held track can also be eligible), so they are never added
    together into a fake total.
    """
    denominator = len(views)
    states = Counter(str(v.get("organisation_state") or "unknown") for v in views)
    physical_source = sum(1 for v in views if v["membership_role"] == MEMBERSHIP_SOURCE)
    physical_vault = sum(1 for v in views if v["membership_role"] == MEMBERSHIP_VAULT)
    physical_unknown = denominator - physical_source - physical_vault
    correct = states.get("vault_correct_parent", 0) + states.get("vault_correct_nested", 0)
    correction = states.get("vault_correction_ready", 0) + states.get("vault_correction_held", 0)
    unknown_states = (
        "membership_conflict",
        "membership_unknown",
        "source_path_unknown",
        "vault_unclassified",
        "vault_placement_unknown",
    )
    unknown_placement = sum(states.get(name, 0) for name in unknown_states)
    held_views = [v for v in views if v.get("organisation_hold_codes")]
    held_by_reason: Counter = Counter()
    for v in held_views:
        for code in v.get("organisation_hold_codes") or []:
            held_by_reason[str(code).split(":")[0]] += 1
    return {
        "denominator": denominator,
        "state_counts": dict(states),
        "physical_source": physical_source,
        "physical_vault": physical_vault,
        "physical_unknown": physical_unknown,
        "correct_parent_placement": correct,
        "correction_needed": correction,
        "unknown_placement": unknown_placement,
        "classification_eligible": sum(1 for v in views if v["parent_routing_eligible_local"]),
        "destination_resolved": sum(1 for v in views if str(v.get("intended_parent_folder") or "")),
        "live_preflight_ready": None,
        "live_preflight_status": "unavailable_read_only_candidate",
        "held": len(held_views),
        "held_by_reason": dict(held_by_reason),
        "already_correctly_placed": correct,
        "quantity_definitions": ORGANISATION_QUANTITY_DEFINITIONS,
        "exclusivity_note": (
            "state_counts are mutually exclusive and sum to the denominator. physical_*, "
            "correct_parent_placement, correction_needed and unknown_placement are exclusive groups. "
            "classification_eligible, destination_resolved and held overlap by design and must not be added."
        ),
    }


def _review_priority(row: Mapping[str, Any]) -> str:
    """Deterministic review priority for a reconciliation field row (display ordering only)."""
    bucket = str(row.get("bucket") or "")
    if bucket in ("conflicts_review", "eligible_upgrades_preview_only"):
        return "high"
    if bucket in ("fill_gaps", "unknown_legacy_provenance", "protected_manual"):
        return "medium"
    return "low"


def _field_alternatives(
    view: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    acoustic: Optional[Mapping[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Per-field stored alternatives with provenance. Read-only evidence, never a proposal approval."""
    out: Dict[str, List[Dict[str, Any]]] = {fname: [] for fname in ("genre", "subgenre", "bpm", "key")}
    seen: Dict[str, Set[tuple]] = {fname: set() for fname in out}

    def _add(fname: str, value: Any, provider: str, verification: str, created: str, kind: str) -> None:
        text = _text(value).strip()
        if not text or text == "None":
            return
        if fname == "key":
            text = canonical_camelot(text) or text
        if fname == "bpm":
            try:
                text = str(int(round(float(text))))
            except ValueError:
                return
        marker = (text.lower(), provider, kind)
        if marker in seen[fname]:
            return
        seen[fname].add(marker)
        if len(out[fname]) >= 8:
            return
        out[fname].append(
            {
                "value": text,
                "provider": provider,
                "verification": verification,
                "created_utc": created,
                "evidence_kind": kind,
            }
        )

    for cand in candidates:
        provider = _text(cand.get("provider"))
        verification = _text(cand.get("verification"))
        created = _text(cand.get("created_utc"))
        for genre in cand.get("genres") or []:
            _add("genre", genre, provider, verification, created, "candidate_genre")
        if cand.get("bpm") is not None:
            _add("bpm", cand.get("bpm"), provider, verification, created, "candidate_bpm")
        if cand.get("key"):
            _add("key", cand.get("key"), provider, verification, created, "candidate_key")
    # v2.2.10: acoustic readings are retired history and never offered as alternatives/evidence.
    if acoustic:
        pass
    for fname, items in out.items():
        accepted = _text(view.get("fields", {}).get(fname, {}).get("accepted_value"))
        for item in items:
            item["matches_accepted_value"] = bool(accepted) and item["value"].lower() == accepted.lower()
    return out


def _redact_live_operation(op: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelist live progress fields. Filesystem paths and raw records are never returned."""
    counters = op.get("counters") if isinstance(op.get("counters"), Mapping) else {}
    return {
        "id": _text(op.get("id")),
        "label": _text(op.get("label")) or _text(op.get("operation")) or "operation",
        "operation": _text(op.get("operation")),
        "state": _text(op.get("state")),
        "recorded_state": _text(op.get("recorded_state")),
        "active": bool(op.get("active")),
        "stalled": bool(op.get("stalled")),
        "pid_alive": op.get("pid_alive"),
        "stage": _text(op.get("stage")),
        "stage_processed": op.get("stage_processed"),
        "stage_total": op.get("stage_total"),
        "processed": op.get("processed"),
        "total": op.get("total"),
        "percent": op.get("percent"),
        "rate_per_second": op.get("rate_per_second"),
        "eta_seconds": op.get("eta_seconds"),
        "elapsed_seconds": op.get("elapsed_seconds"),
        "heartbeat_age_seconds": op.get("heartbeat_age_seconds"),
        "started_utc": _text(op.get("started_utc")),
        "updated_utc": _text(op.get("updated_utc")),
        "finished_utc": _text(op.get("finished_utc")),
        "refusal_reason": _text(op.get("refusal_reason")),
        "messages": [_text(m) for m in (op.get("messages") or [])][-5:],
        "counters": {k: int(v) for k, v in counters.items() if isinstance(v, (int, float))},
    }


def _pick_primary_recon_bucket(buckets: Sequence[str]) -> str:
    priority = (
        "conflicts_review",
        "eligible_upgrades_preview_only",
        "protected_manual",
        "fill_gaps",
        "same_value_provenance_improvements",
        "unknown_legacy_provenance",
        "weaker_retained",
        "unavailable_or_missing",
    )
    bset = set(buckets)
    for p in priority:
        if p in bset:
            return p
    return "unavailable_or_missing"


def _coverage_from_overview(overview: Mapping[str, Any], scope: str) -> Dict[str, Any]:
    """Derive the chart-ready coverage payload from the same overview response (no rebuild)."""
    pf = overview["per_field_coverage"]
    return {
        "scope": scope,
        "denominator": overview["scoped_denominator"],
        "source_timestamp_utc": overview["source_timestamp_utc"],
        "fields": dict(pf),
        "chart_series": {
            "labels": ["Parent Genre", "Subgenre (Opt.)", "BPM (Int)", "Camelot Key"],
            "accepted_counts": [pf[f]["accepted_usable_count"] for f in ("genre", "subgenre", "bpm", "key")],
            "durable_counts": [pf[f]["durable_decision_count"] for f in ("genre", "subgenre", "bpm", "key")],
            "conflict_counts": [pf[f]["conflict_count"] for f in ("genre", "subgenre", "bpm", "key")],
            "locked_counts": [pf[f]["manual_locked_count"] for f in ("genre", "subgenre", "bpm", "key")],
        },
    }
