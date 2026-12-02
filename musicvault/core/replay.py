"""
Offline Cached Research Recovery & Deterministic Replay Engine (MusicVault v2.0.5).

Capabilities & Safety Guarantees:
1. Dry-run by default (`apply=False` executes on an isolated temporary SQLite backup copy with
   ZERO mutations to the target database).
2. Explicit offline mode (`offline=True`, default) installs a hard network & audio-download guard
   guaranteeing `network_requests == 0` and `audio_bytes_downloaded == 0`.
3. Inspects SQLite schema and actual reusable evidence availability first (`provider_cache`,
   `hdrr_artists`/`hdrr_tracks`, stored `candidates`, `candidate_provenance`, `field_decisions`,
   and `artist_rules`) without assuming every cached response contains reusable track data.
4. Rebuilds proposals, field-specific confidence decisions, counterfactual provider attribution,
   before/after coverage comparisons, and 4 structured review queues (`ambiguous_matches`,
   `insufficient_evidence`, `terms_holds`, `artist_conflicts`) deterministically.
5. Supports resumable batches (`replay_runs` + `replay_work`), per-track failure isolation,
   distinction between offline replay (`_replay`) and fresh HTTP research (`_meta`), and
   strictly idempotent reruns (`0` mutations on second `--apply` pass).
"""
import hashlib
import json
import sqlite3
import urllib.request
from argparse import Namespace
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import requests

from ..config import Config
from ..db import Database, DatabaseMigrationError, _utc_iso
from ..models import Candidate, Track
from ..providers.base import BaseProvider, ProviderCallOutcome, ProviderStatus, canonical_provider_family
from ..providers.hdrr import HDRRProvider
from ..providers.musicbrainz import MusicBrainzProvider
from ..providers.research import ResearchProvider
from ..services.sheets import validate_and_index_tracks_sheet
from .artist_rules import ArtistRule, ensure_default_artist_rules, load_artist_rules, parse_artist_rules_sheet
from .coverage import FIELDS as COVERAGE_FIELDS, decisions as coverage_decisions, library_report
from .matcher import (
    extract_version_tokens,
    norm,
    parse_filename_identity,
    verify_candidate,
    verify_recording_candidate,
    versions_compatible,
)
from .licensing import resolve_cleared_families
from .process import snapshot_database
from .rules import (
    COL,
    build_track_proposal,
    classify_candidate_genre_provenance,
    enrich_candidate_evidence_metadata,
    evaluate_cleared_field_sufficiency,
    field_decision,
)
from .sheets_sync import build_tracks_write_preview


class OfflineNetworkBlockedError(RuntimeError):
    """Raised immediately if any network or audio download call is attempted during offline replay."""


@contextmanager
def enforce_offline_network_guard(counter: Dict[str, int]):
    """Block all outbound `requests.Session` and `urllib.request.urlopen` calls during offline replay."""
    orig_req = requests.Session.request
    orig_send = requests.Session.send
    orig_urlopen = urllib.request.urlopen

    def _blocked_requests(self, method, url, *args, **kwargs):
        counter["blocked_attempts"] = counter.get("blocked_attempts", 0) + 1
        raise OfflineNetworkBlockedError(
            f"Offline replay blocked outbound HTTP {method} request to {url}"
        )

    def _blocked_send(self, request, *args, **kwargs):
        counter["blocked_attempts"] = counter.get("blocked_attempts", 0) + 1
        raise OfflineNetworkBlockedError(
            f"Offline replay blocked outbound HTTP request to {getattr(request, 'url', '<unknown>')}"
        )

    def _blocked_urlopen(url, *args, **kwargs):
        counter["blocked_attempts"] = counter.get("blocked_attempts", 0) + 1
        target = getattr(url, "full_url", url)
        raise OfflineNetworkBlockedError(
            f"Offline replay blocked outbound urllib request to {target}"
        )

    requests.Session.request = _blocked_requests  # type: ignore[assignment]
    requests.Session.send = _blocked_send  # type: ignore[assignment]
    urllib.request.urlopen = _blocked_urlopen  # type: ignore[assignment]
    try:
        yield
    finally:
        requests.Session.request = orig_req  # type: ignore[assignment]
        requests.Session.send = orig_send  # type: ignore[assignment]
        urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]


def inspect_cached_evidence_availability(conn: sqlite3.Connection) -> Dict[str, Any]:
    """
    Inspect SQLite schema and actual reusable evidence availability before running replay.
    Distinguishes non-empty reusable cached payloads from empty/non-reusable cache entries.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    tracks_summary = {
        "total_tracks": 0,
        "quarantined_tracks": 0,
        "non_quarantined_tracks": 0,
        "with_searchable_identity": 0,
        "with_duration": 0,
        "with_embedded_isrc": 0,
        "missing_identity": 0,
    }
    if "tracks" in tables:
        row = conn.execute(
            """
            SELECT
                COUNT(*),
                SUM(CASE WHEN COALESCE(quarantined, 0) = 1 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(quarantined, 0) = 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(quarantined, 0) = 0 AND TRIM(COALESCE(artist, '')) != '' AND TRIM(COALESCE(title, '')) != '' THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(quarantined, 0) = 0 AND COALESCE(duration, 0) > 0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(quarantined, 0) = 0 AND TRIM(COALESCE(isrc, '')) != '' THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(quarantined, 0) = 0 AND (TRIM(COALESCE(artist, '')) = '' OR TRIM(COALESCE(title, '')) = '') THEN 1 ELSE 0 END)
            FROM tracks
            """
        ).fetchone()
        if row:
            tracks_summary = {
                "total_tracks": int(row[0] or 0),
                "quarantined_tracks": int(row[1] or 0),
                "non_quarantined_tracks": int(row[2] or 0),
                "with_searchable_identity": int(row[3] or 0),
                "with_duration": int(row[4] or 0),
                "with_embedded_isrc": int(row[5] or 0),
                "missing_identity": int(row[6] or 0),
            }

    stored_candidates_by_family: Dict[str, Dict[str, int]] = {}
    if "candidates" in tables:
        for p_raw, sf_raw, verif, cnt in conn.execute(
            """
            SELECT provider, COALESCE(source_family, ''), COALESCE(verification, ''), COUNT(*)
            FROM candidates WHERE COALESCE(is_stale, 0) = 0
            GROUP BY provider, COALESCE(source_family, ''), COALESCE(verification, '')
            """
        ):
            fam = canonical_provider_family(sf_raw or p_raw)
            entry = stored_candidates_by_family.setdefault(fam, {"total": 0, "recording_verified": 0, "other": 0})
            c_val = int(cnt or 0)
            entry["total"] += c_val
            if verif in ("ISRC supported", "Duration supported"):
                entry["recording_verified"] += c_val
            else:
                entry["other"] += c_val

    provenance_rows = (
        int(conn.execute("SELECT COUNT(*) FROM candidate_provenance").fetchone()[0] or 0)
        if "candidate_provenance" in tables
        else 0
    )
    manual_locks = (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM field_decisions WHERE value != '' AND state IN ('USER_LOCKED','HIGH_LOCKED','ACCEPTED','VERIFIED')"
            ).fetchone()[0]
            or 0
        )
        if "field_decisions" in tables
        else 0
    )

    provider_cache_audit: Dict[str, Dict[str, int]] = {}
    if "provider_cache" in tables:
        for prov, resp_json in conn.execute("SELECT provider, response_json FROM provider_cache"):
            fam = canonical_provider_family(prov)
            bucket = provider_cache_audit.setdefault(
                fam, {"total_entries": 0, "reusable_entries": 0, "empty_or_non_reusable": 0, "malformed": 0}
            )
            bucket["total_entries"] += 1
            try:
                parsed = json.loads(resp_json)
            except (ValueError, TypeError):
                bucket["malformed"] += 1
                continue
            reusable = False
            if isinstance(parsed, dict):
                if fam == "musicbrainz":
                    reusable = bool(parsed.get("recordings") or (parsed.get("id") and parsed.get("title")))
                elif fam == "wikidata":
                    if parsed.get("search"):
                        reusable = True
                    elif isinstance(parsed.get("entities"), dict):
                        reusable = any(
                            isinstance(ent, dict) and bool((ent.get("claims") or {}).get("P136"))
                            for ent in parsed["entities"].values()
                        )
                else:
                    reusable = bool(parsed.get("results") or parsed.get("tracks") or parsed.get("items"))
            if reusable:
                bucket["reusable_entries"] += 1
            else:
                bucket["empty_or_non_reusable"] += 1

    hdrr_cache = {
        "artists_cached": int(conn.execute("SELECT COUNT(*) FROM hdrr_artists").fetchone()[0] or 0)
        if "hdrr_artists" in tables
        else 0,
        "tracks_cached": int(conn.execute("SELECT COUNT(*) FROM hdrr_tracks").fetchone()[0] or 0)
        if "hdrr_tracks" in tables
        else 0,
        "tracks_with_isrc": int(conn.execute("SELECT COUNT(*) FROM hdrr_tracks WHERE isrc != ''").fetchone()[0] or 0)
        if "hdrr_tracks" in tables
        else 0,
        "negative_lookups_cached": int(conn.execute("SELECT COUNT(*) FROM hdrr_negative_lookups").fetchone()[0] or 0)
        if "hdrr_negative_lookups" in tables
        else 0,
    }

    return {
        "schema_tables_present": sorted(tables),
        "tracks": tracks_summary,
        "stored_candidates_by_family": stored_candidates_by_family,
        "candidate_provenance_rows": provenance_rows,
        "manual_field_locks": manual_locks,
        "provider_cache": provider_cache_audit,
        "hdrr_catalogue_cache": hdrr_cache,
        "restricted_cache_note": (
            "Restricted providers (AudioMeta, Discogs, SonoVault) do not persist raw HTTP responses when "
            "PROVIDER_TERMS_CLEARED=False; offline replay reuses their stored candidate rows only."
        ),
    }


class _InMemoryOfflineCacheAdapter:
    """Zero-network cache reader for replaying `MusicBrainzProvider` and `ResearchProvider` from `provider_cache`."""

    def __init__(self, conn: sqlite3.Connection):
        self.by_provider_and_key: Dict[Tuple[str, str], Any] = {}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "provider_cache" in tables:
            for prov, ckey, rjson in conn.execute("SELECT provider, cache_key, response_json FROM provider_cache"):
                try:
                    self.by_provider_and_key[(canonical_provider_family(prov), ckey)] = json.loads(rjson)
                except (ValueError, TypeError):
                    continue
        self.cache_hits = 0

    def bind_provider(self, provider_inst: BaseProvider) -> None:
        fam = provider_inst.source_family

        def _offline_request_detailed(
            url: str,
            params: Optional[Dict[str, Any]] = None,
            headers: Optional[Dict[str, str]] = None,
            timeout: int = 20,
            use_cache: bool = True,
            allow_404_as_empty: bool = False,
            expect_json: bool = True,
        ) -> ProviderCallOutcome:
            ck = BaseProvider._build_cache_key(url, params)
            payload = self.by_provider_and_key.get((fam, ck))
            if payload is not None:
                self.cache_hits += 1
                provider_inst.stats["cache_hits"] = int(provider_inst.stats.get("cache_hits", 0)) + 1
                return ProviderCallOutcome(
                    provider=provider_inst.name,
                    status=ProviderStatus.OK,
                    http_status=200,
                    data=payload,
                    from_cache=True,
                    request_made=False,
                )
            return ProviderCallOutcome(
                provider=provider_inst.name,
                status=ProviderStatus.EMPTY,
                http_status=None,
                data=None,
                from_cache=True,
                request_made=False,
            )

        provider_inst.request_detailed = _offline_request_detailed  # type: ignore[method-assign]


class _InMemoryHDRRCacheIndex:
    """Fast in-memory index over SQLite `hdrr_artists`, `hdrr_tracks`, and `hdrr_artist_tracks` (zero HTTP)."""

    def __init__(self, conn: sqlite3.Connection):
        self.artists_by_norm: Dict[str, Dict[str, Any]] = {}
        self.tracks_by_artist: Dict[str, List[Dict[str, Any]]] = {}
        self.cache_hits = 0
        self._builder = HDRRProvider(db=None, offline_only=True, fetch_track_details_for_isrc=False)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if {"hdrr_artists", "hdrr_tracks", "hdrr_artist_tracks"} <= tables:
            for r in conn.execute("SELECT * FROM hdrr_artists ORDER BY tracked_releases DESC, artist_slug ASC"):
                d = dict(r)
                self.artists_by_norm.setdefault(d["norm_name"], d)
            for r in conn.execute(
                """
                SELECT at.artist_slug AS joined_artist_slug, t.*
                FROM hdrr_artist_tracks at
                JOIN hdrr_tracks t ON t.track_slug = at.track_slug
                ORDER BY t.release_date DESC, t.track_slug ASC
                """
            ):
                d = dict(r)
                a_slug = d.pop("joined_artist_slug")
                d["artists"] = json.loads(d.pop("artists_json", "[]") or "[]")
                d["artist_slugs"] = json.loads(d.pop("artist_slugs_json", "[]") or "[]")
                self.tracks_by_artist.setdefault(a_slug, []).append(d)

    def lookup_offline(self, artist: str, title: str) -> List[Candidate]:
        clean_artist = (artist or "").strip()
        clean_title = (title or "").strip()
        if not clean_artist or not clean_title:
            return []
        tokens: List[str] = []
        if norm(clean_artist) in self.artists_by_norm:
            tokens.append(norm(clean_artist))
        from .matcher import extract_version_tokens, parse_artists

        _, _, rem = extract_version_tokens(clean_title)
        if rem and rem not in tokens:
            tokens.append(rem)
        for pa in parse_artists(clean_artist):
            if pa and pa not in tokens:
                tokens.append(pa)

        matched: Dict[str, Candidate] = {}
        for tok in tokens[:5]:
            arow = self.artists_by_norm.get(tok)
            if not arow:
                continue
            self.cache_hits += 1
            for item in self.tracks_by_artist.get(arow["artist_slug"], []):
                mk = HDRRProvider._match_track_item(clean_artist, clean_title, item)
                if mk and item["track_slug"] not in matched:
                    matched[item["track_slug"]] = self._builder._build_candidate(item, mk, artist_row=arow)
            if matched:
                break
        return list(matched.values())


def _load_sheet_helper(sheet_snapshot: Optional[Path], sheets_override: Optional[Any], sheet_id: str):
    """Build a read-only offline Sheet adapter + VerifiedSheetIndex + sheet Artist_Rules from a local snapshot or override."""
    if sheet_snapshot and sheet_snapshot.is_file():
        snap = json.loads(sheet_snapshot.read_text(encoding="utf-8"))
        headers = list(
            snap.get("headers")
            or (snap.get("tabs", {}).get("Tracks", {}).get("rows") or [[]])[0]
        )
        rows = list(
            snap.get("rows")
            if "rows" in snap and "headers" in snap
            else (snap.get("tabs", {}).get("Tracks", {}).get("rows") or [])[1:]
        )
        ar_rows_raw = snap.get("artist_rules_rows") or snap.get("tabs", {}).get("Artist_Rules", {}).get("rows") or []
        ar_rules: List[ArtistRule] = []
        ar_warns: List[str] = list(snap.get("artist_rules_warnings") or [])
        if len(ar_rows_raw) >= 2:
            ar_rules, w = parse_artist_rules_sheet(ar_rows_raw[0], ar_rows_raw[1:])
            ar_warns.extend(w)

        class _SnapshotSheet:
            def fetch_header_row(self, *a):
                return headers

            def iter_tracks_rows(self, *a):
                for idx, r in enumerate(rows, 2):
                    yield idx, r

            def load_artist_rules_tab(self, *a):
                return ar_rules, ar_warns

        s_idx = validate_and_index_tracks_sheet(headers, rows)
        raw_by_num = {idx + 2: [str(c) if c is not None else "" for c in r] for idx, r in enumerate(rows)}
        return _SnapshotSheet(), s_idx, ar_rules, raw_by_num

    if sheets_override is not None:
        h = sheets_override.fetch_header_row(sheet_id, "Tracks!1:1")
        data_rows = [r for _, r in sheets_override.iter_tracks_rows(sheet_id, "AA")]
        ar_r, _ = (
            sheets_override.load_artist_rules_tab(sheet_id)
            if hasattr(sheets_override, "load_artist_rules_tab")
            else ([], [])
        )
        s_idx = validate_and_index_tracks_sheet(h, data_rows)
        raw_by_num = {idx + 2: [str(c) if c is not None else "" for c in r] for idx, r in enumerate(data_rows)}
        return sheets_override, s_idx, ar_r, raw_by_num

    class _NoSheet:
        def fetch_header_row(self, *a):
            return []

        def iter_tracks_rows(self, *a):
            return iter(())

        def load_artist_rules_tab(self, *a):
            return [], []

    return _NoSheet(), None, [], {}


class _EmptyOfflineDrive:
    def get_children_folders(self, root: str) -> Dict[str, List[str]]:
        return {}


def _verify_and_backfill_candidate(
    cand: Candidate,
    track: Track,
    artist: str,
    title: str,
    alt_artist: str,
    alt_title: str,
) -> Candidate:
    """Re-verify recording match and backfill structured v2.0.5 provenance non-destructively."""
    fam = canonical_provider_family(cand.source_family or cand.provider)
    ver = track.metadata.version or track.md5 or track.modified_time or cand.content_version or ""
    if fam == "wikidata" or cand.verification == "Review only (inferred)":
        v_state = "Review only (inferred)"
    elif artist and title:
        v_state = verify_recording_candidate(
            query_artist=artist,
            query_title=title,
            identity_confidence=track.metadata.identity_confidence or "verified_embedded",
            local_isrc=track.metadata.isrc,
            local_duration=track.metadata.duration,
            candidate_title=cand.title,
            candidate_artists=cand.artists,
            candidate_isrc=cand.isrc,
            candidate_duration=cand.duration if fam != "hdrr" else None,
            alt_artist=alt_artist,
            alt_title=alt_title,
        )
        if (
            v_state == "Identity mismatch"
            and (cand.match_confidence or "") == "fuzzy_conservative"
            and (track.metadata.identity_confidence or "verified_embedded") != "title_only"
        ):
            vc = verify_candidate(
                candidate_isrc=cand.isrc,
                candidate_duration=cand.duration if fam != "hdrr" else None,
                local_isrc=track.metadata.isrc,
                local_duration=track.metadata.duration,
            )
            if vc in ("ISRC conflict", "Duration conflict"):
                v_state = vc
            elif vc == "ISRC supported" and versions_compatible(title, cand.title):
                # Guard against a provider reusing one ISRC across different editions: ISRC identity
                # only confirms the recording when the edition agrees. Edition conflicts are preserved.
                v_state = "ISRC supported"
            else:
                v_state = "Text only"
        # Preserve existing recording verification if candidate was previously verified at same version
        if v_state == "Text only" and cand.verification in ("ISRC supported", "Duration supported"):
            v_state = cand.verification
    else:
        v_state = cand.verification or "Text only"

    query_meta = {
        "artist": artist,
        "title": title,
        "identity_origin": track.metadata.identity_origin,
        "identity_confidence": track.metadata.identity_confidence,
    }
    ev_meta = enrich_candidate_evidence_metadata(cand, query_meta=query_meta)
    merged_smeta = {
        **(cand.source_metadata or {}),
        "evidence_origin": ev_meta["evidence_origin"],
        "normalized_parent_genres": ev_meta["normalized_taxonomy"]["genres"],
        "normalized_subgenres": ev_meta["normalized_taxonomy"]["subgenres"],
        "version_tokens": ev_meta["version_tokens"],
        "remixer_norm": ev_meta["remixer_norm"],
    }
    return Candidate(
        provider=cand.provider,
        title=cand.title,
        artists=list(cand.artists or []),
        duration=None if fam == "hdrr" else cand.duration,
        isrc=cand.isrc,
        bpm=None if fam == "hdrr" else cand.bpm,
        key=None if fam == "hdrr" else cand.key,
        genre=list(dict.fromkeys(cand.genre or [])),
        labels=list(dict.fromkeys(cand.labels or [])),
        url=cand.url,
        verification=v_state,
        content_version=cand.content_version or ver,
        is_stale=cand.is_stale,
        match_confidence=cand.match_confidence or ev_meta["match_confidence"],
        source_family=fam,
        created_utc=cand.created_utc,
        updated_utc=cand.updated_utc,
        raw_source_genre=list(dict.fromkeys(cand.raw_source_genre or cand.genre or [])),
        release_year=cand.release_year,
        genre_evidence_kind=cand.genre_evidence_kind or classify_candidate_genre_provenance(cand),
        source_metadata=merged_smeta,
    )


def execute_offline_research_replay(
    config: Config,
    db: Database,
    *,
    apply: bool = False,
    offline: bool = True,
    scope: str = "all",
    limit: int = 0,
    batch_size: int = 100,
    file_ids: Optional[List[str]] = None,
    resume: bool = False,
    run_id: str = "",
    create_backup: bool = False,
    verified_backup_path: Optional[Path] = None,
    allow_unbacked_sandbox: bool = False,
    sheet_snapshot: Optional[Path] = None,
    sheets_override: Optional[Any] = None,
    drive_override: Optional[Any] = None,
    include_disabled_stored_comparison: bool = False,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """
    Execute offline cached research recovery and deterministic proposal/coverage rebuild.
    - When `apply=False` (default): runs on a disposable SQLite backup snapshot in a temp dir,
      leaving `db.db_path` 100% untouched (0 mutations).
    - When `apply=True`: requires a verified SQLite backup (unless `allow_unbacked_sandbox=True`)
      and writes checkpoints/candidates transactionally per batch with strict idempotency.
    """
    if not offline:
        raise ValueError(
            "replay-research only operates on stored candidates and local caches (--offline). "
            "Use 'musicvault research' for live online provider queries."
        )
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    net_counter: Dict[str, int] = {"http_requests": 0, "blocked_attempts": 0, "audio_bytes_downloaded": 0}
    backup_used_str = ""

    if apply:
        if create_backup:
            bak_p = db.create_verified_backup(label="pre_v205_replay")
            backup_used_str = str(bak_p)
        elif verified_backup_path is not None:
            vp = Path(verified_backup_path)
            if not vp.is_file() or vp.stat().st_size == 0:
                raise DatabaseMigrationError(f"Verified backup file missing or empty: {vp}")
            with sqlite3.connect(str(vp)) as bconn:
                ok, msg = Database._check_connection_integrity(bconn)
                if not ok:
                    raise DatabaseMigrationError(f"Backup failed PRAGMA integrity_check ({msg}): {vp}")
            backup_used_str = str(vp)
        elif not allow_unbacked_sandbox:
            raise DatabaseMigrationError(
                "Refusing replay --apply without a verified SQLite backup: pass --create-backup or --backup-file."
            )

    def _run_on_db(work_db: Database, is_dry_run: bool) -> Dict[str, Any]:
        work_db._ensure_additive_v3_extensions()
        ensure_default_artist_rules(work_db)

        sh_svc, sheet_index, sheet_ar_rules, raw_rows_by_num = _load_sheet_helper(
            sheet_snapshot, sheets_override, config.sheet_id
        )
        dr_svc = drive_override or _EmptyOfflineDrive()
        active_rules = load_artist_rules(db=work_db, config=config, sheet_rules=sheet_ar_rules, active_only=False)
        cov_args = Namespace(
            scope=scope,
            file_id=list(file_ids or []),
            verbose=True,
            export_json="",
            export_csv="",
        )

        with closing(work_db._get_connection()) as conn:
            evidence_inventory = inspect_cached_evidence_availability(conn)
            before_coverage = library_report(conn, work_db, config, cov_args, sh_svc, dr_svc)

            # Determine deterministic ordered track selection
            params: List[Any] = []
            where_parts = ["COALESCE(t.quarantined, 0) = 0"]
            if scope in ("source", "destination"):
                root_id = config.source_folder_id if scope == "source" else config.vault_folder_id
                where_parts.append(
                    "EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND rm.role = ? AND rm.root_id = ?)"
                )
                params.extend([scope, root_id])
            elif scope == "all":
                has_rm = conn.execute(
                    "SELECT COUNT(*) FROM root_membership"
                ).fetchone()[0]
                if has_rm:
                    where_parts.append(
                        "EXISTS (SELECT 1 FROM root_membership rm WHERE rm.file_id = t.file_id AND ((rm.role='source' AND rm.root_id=?) OR (rm.role='destination' AND rm.root_id=?)))"
                    )
                    params.extend([config.source_folder_id, config.vault_folder_id])
            if file_ids:
                clean_fids = sorted(set(file_ids))
                where_parts.append(f"t.file_id IN ({','.join('?' for _ in clean_fids)})")
                params.extend(clean_fids)

            track_rows = conn.execute(
                f"SELECT t.* FROM tracks t WHERE {' AND '.join(where_parts)} ORDER BY t.file_id ASC",
                tuple(params),
            ).fetchall()
            if limit and limit > 0:
                track_rows = track_rows[: int(limit)]

            effective_run_id = run_id.strip() or (
                f"replay_{scope}_{hashlib.sha1(','.join(r['file_id'] for r in track_rows[:25]).encode()).hexdigest()[:8]}"
            )
            already_done_fids: Set[str] = set()
            now_start = _utc_iso()
            if resume:
                prev_run = conn.execute(
                    "SELECT * FROM replay_runs WHERE run_id = ?", (effective_run_id,)
                ).fetchone()
                if prev_run is not None:
                    already_done_fids = {
                        r[0]
                        for r in conn.execute(
                            "SELECT file_id FROM replay_work WHERE run_id = ? AND status = 'completed'",
                            (effective_run_id,),
                        ).fetchall()
                    }
            with conn:
                conn.execute(
                    """
                    INSERT INTO replay_runs(
                        run_id, mode, scope, offline, dry_run, status,
                        total_selected, processed_count, network_requests, started_utc, updated_utc, summary_json
                    ) VALUES (?, 'cached_research_replay', ?, 1, ?, 'running', ?, ?, 0, ?, ?, '{}')
                    ON CONFLICT(run_id) DO UPDATE SET
                        status='running',
                        total_selected=excluded.total_selected,
                        updated_utc=excluded.updated_utc
                    """,
                    (
                        effective_run_id,
                        scope,
                        int(is_dry_run),
                        len(track_rows),
                        len(already_done_fids),
                        now_start,
                        now_start,
                    ),
                )

            # Preload all active candidates (with row IDs), manual locks, and offline caches into memory
            cands_by_fid: Dict[str, List[Tuple[int, Candidate]]] = {}
            for crow in conn.execute(
                """
                SELECT c.*,
                       COALESCE(cp.raw_source_genre_json, '[]') AS raw_source_genre_json,
                       cp.release_year AS release_year,
                       COALESCE(cp.genre_evidence_kind, '') AS genre_evidence_kind,
                       COALESCE(cp.source_metadata_json, '{}') AS source_metadata_json
                FROM candidates c
                LEFT JOIN candidate_provenance cp ON cp.candidate_id = c.id
                WHERE COALESCE(c.is_stale, 0) = 0
                ORDER BY c.id ASC
                """
            ):
                cands_by_fid.setdefault(crow["file_id"], []).append(
                    (int(crow["id"]), work_db._row_to_candidate(crow))
                )

            manual_by_fid: Dict[str, Dict[str, Tuple[str, str]]] = {}
            for m_fid, m_field, m_val, m_state in conn.execute(
                "SELECT file_id, field_name, value, state FROM field_decisions WHERE value != ''"
            ):
                manual_by_fid.setdefault(m_fid, {})[m_field] = (m_val, m_state)

            offline_cache = _InMemoryOfflineCacheAdapter(conn)
            mb_offline = MusicBrainzProvider(db=None, default_delay=0.0)
            wiki_offline = ResearchProvider(db=None, default_delay=0.0)
            offline_cache.bind_provider(mb_offline)
            offline_cache.bind_provider(wiki_offline)
            hdrr_index = _InMemoryHDRRCacheIndex(conn)

            disabled_fams = {
                canonical_provider_family(x.strip())
                for x in (config.get("DISABLED_RESEARCH_PROVIDERS", "") or "").split(",")
                if x.strip()
            }
            if not config.get_bool("HDRR_ENABLED", True):
                disabled_fams.add("hdrr")

            replay_stats = Counter()
            isolated_failures: List[Dict[str, str]] = []
            review_queues: Dict[str, List[Dict[str, Any]]] = {
                "ambiguous_matches": [],
                "insufficient_evidence": [],
                "terms_holds": [],
                "artist_conflicts": [],
            }

            pending_rows = [r for r in track_rows if r["file_id"] not in already_done_fids]
            for b_start in range(0, len(pending_rows), batch_size):
                batch = pending_rows[b_start : b_start + batch_size]
                with conn:
                    for offset, trow in enumerate(batch):
                        fid = trow["file_id"]
                        try:
                            tr = work_db._row_to_track(trow)
                            ver = tr.metadata.version or tr.md5 or tr.modified_time or ""
                            artist = tr.metadata.artist.strip()
                            title = tr.metadata.title.strip()
                            # Exact-ID sheet verified identity fallback (when audio unhydrated on destination vault tracks)
                            if (not artist or not title) and sheet_index and fid in sheet_index.verified_identities:
                                artist, title = sheet_index.verified_identities[fid]
                            parsed_fn = parse_filename_identity(tr.name)
                            alt_artist = (
                                parsed_fn.alt_artist
                                if tr.metadata.identity_confidence == "filename_ambiguous"
                                else ""
                            )
                            alt_title = (
                                parsed_fn.alt_title
                                if tr.metadata.identity_confidence == "filename_ambiguous"
                                else ""
                            )

                            all_fid_entries = cands_by_fid.get(fid, [])
                            stale_ids = [
                                cid
                                for cid, c in all_fid_entries
                                if c.content_version and ver and c.content_version != ver
                            ]
                            existing_entries = [
                                (cid, c)
                                for cid, c in all_fid_entries
                                if not c.content_version or not ver or c.content_version == ver
                            ]
                            existing_cands = [c for _, c in existing_entries]
                            existing_fams = {
                                canonical_provider_family(c.source_family or c.provider) for c in existing_cands
                            }
                            recovered_valid: List[Candidate] = []

                            if artist and title:
                                # 1. Recover from cached HDRR artist/track catalogue if not disabled
                                if "hdrr" not in disabled_fams and "hdrr" not in existing_fams:
                                    h_hits = hdrr_index.lookup_offline(artist, title)
                                    if not h_hits and alt_artist and alt_title:
                                        h_hits = hdrr_index.lookup_offline(alt_artist, alt_title)
                                    h_valid = [
                                        rc
                                        for rc in (
                                            _verify_and_backfill_candidate(c, tr, artist, title, alt_artist, alt_title)
                                            for c in h_hits
                                        )
                                        if rc.verification not in ("Identity mismatch", "Version conflict")
                                    ]
                                    if h_valid:
                                        recovered_valid.extend(h_valid)
                                        replay_stats["tracks_recovered_from_hdrr_cache"] += 1

                                # 2. Recover from cached MusicBrainz responses in provider_cache
                                if "musicbrainz" not in disabled_fams and "musicbrainz" not in existing_fams:
                                    mb_hits, _ = mb_offline.search_detailed(artist, title, isrc=tr.metadata.isrc)
                                    if not mb_hits and alt_artist and alt_title:
                                        mb_hits, _ = mb_offline.search_detailed(alt_artist, alt_title, isrc=tr.metadata.isrc)
                                    mb_valid = [
                                        rc
                                        for rc in (
                                            _verify_and_backfill_candidate(c, tr, artist, title, alt_artist, alt_title)
                                            for c in mb_hits
                                        )
                                        if rc.verification not in ("Identity mismatch", "Version conflict")
                                    ]
                                    if mb_valid:
                                        recovered_valid.extend(mb_valid)
                                        replay_stats["tracks_recovered_from_musicbrainz_cache"] += 1

                                # 3. Recover from cached Wikidata responses only when no recording genre exists
                                if "wikidata" not in disabled_fams and "wikidata" not in existing_fams:
                                    w_info, _ = wiki_offline.research_track_detailed(artist, title)
                                    w_added = False
                                    for wh in (w_info.get("genre_hints") or []):
                                        if isinstance(wh, dict) and wh.get("parent_genres"):
                                            p_gs = [str(g) for g in wh["parent_genres"] if g]
                                            wc = _verify_and_backfill_candidate(
                                                Candidate(
                                                    provider="Wikidata (inferred)",
                                                    title=title,
                                                    artists=[artist],
                                                    genre=p_gs,
                                                    url=str(wh.get("url") or ""),
                                                    verification="Review only (inferred)",
                                                    content_version=ver,
                                                    match_confidence="inferred_knowledge_graph",
                                                    source_family="wikidata",
                                                    raw_source_genre=list(p_gs),
                                                    genre_evidence_kind="artist_derived",
                                                    source_metadata={"evidence_origin": "wikidata_knowledge_graph_replay"},
                                                ),
                                                tr,
                                                artist,
                                                title,
                                                alt_artist,
                                                alt_title,
                                            )
                                            recovered_valid.append(wc)
                                            w_added = True
                                    if w_added:
                                        replay_stats["tracks_recovered_from_wikidata_cache"] += 1

                            rebuilt_existing = [
                                _verify_and_backfill_candidate(c, tr, artist, title, alt_artist, alt_title)
                                for c in existing_cands
                            ]
                            all_rebuilt = rebuilt_existing + recovered_valid

                            # Cross-candidate ISRC confirmation for exact recording matches when local_isrc is absent
                            if not (tr.metadata.isrc or "").strip():
                                confirmed_isrcs = {
                                    norm(c.isrc)
                                    for c in all_rebuilt
                                    if c.verification in ("Duration supported", "ISRC supported") and c.isrc and norm(c.isrc)
                                }
                                if len(confirmed_isrcs) == 1:
                                    sole_isrc = next(iter(confirmed_isrcs))
                                    for c in all_rebuilt:
                                        if (
                                            c.verification == "Text only"
                                            and c.isrc
                                            and norm(c.isrc) == sole_isrc
                                            and (c.match_confidence or "exact") in ("", "exact")
                                            # Never reuse a shared/unrelated ISRC: the base title must agree and
                                            # the edition must be compatible (a remix sharing an ISRC stays held).
                                            and extract_version_tokens(c.title)[0] == extract_version_tokens(title)[0]
                                            and versions_compatible(title, c.title)
                                        ):
                                            c.verification = "ISRC supported"
                                            replay_stats["cross_candidate_isrc_confirmations"] += 1

                            # Determine exact row-level updates on retained existing rows + newly recovered merges
                            existing_updates: List[Tuple[int, Candidate]] = []
                            for (cid, orig_c), new_c in zip(existing_entries, rebuilt_existing):
                                if (
                                    orig_c.verification != new_c.verification
                                    or (orig_c.genre_evidence_kind or "") != (new_c.genre_evidence_kind or "")
                                    or list(orig_c.raw_source_genre or []) != list(new_c.raw_source_genre or [])
                                    or (orig_c.match_confidence or "") != (new_c.match_confidence or "")
                                    or (orig_c.source_family or "") != (new_c.source_family or "")
                                    or (orig_c.content_version or "") != (new_c.content_version or "")
                                    or orig_c.duration != new_c.duration
                                    or orig_c.bpm != new_c.bpm
                                    or orig_c.key != new_c.key
                                ):
                                    existing_updates.append((cid, new_c))

                            needs_db_merge = bool(stale_ids or existing_updates or recovered_valid)
                            if needs_db_merge:
                                now_iso = _utc_iso()
                                if stale_ids:
                                    conn.execute(
                                        f"UPDATE candidates SET is_stale = 1, updated_utc = ? WHERE id IN ({','.join('?' for _ in stale_ids)})",
                                        (now_iso, *stale_ids),
                                    )
                                for cid, upd_c in existing_updates:
                                    conn.execute(
                                        """
                                        UPDATE candidates
                                        SET verification = ?,
                                            match_confidence = ?,
                                            source_family = ?,
                                            content_version = ?,
                                            duration = ?,
                                            bpm = ?,
                                            key = ?,
                                            updated_utc = ?
                                        WHERE id = ?
                                        """,
                                        (
                                            upd_c.verification,
                                            upd_c.match_confidence or "",
                                            upd_c.source_family or "",
                                            upd_c.content_version or "",
                                            upd_c.duration,
                                            upd_c.bpm,
                                            upd_c.key,
                                            now_iso,
                                            cid,
                                        ),
                                    )
                                    work_db._upsert_candidate_provenance_conn(
                                        conn,
                                        cid,
                                        list(upd_c.raw_source_genre or []),
                                        upd_c.release_year,
                                        upd_c.genre_evidence_kind or "",
                                        dict(upd_c.source_metadata or {}),
                                    )
                                if recovered_valid:
                                    work_db._merge_candidates_conn(conn, fid, ver, recovered_valid, now_iso)

                                refreshed_rows = work_db._select_candidate_rows_conn(conn, fid, include_stale=False)
                                refreshed_entries = [
                                    (int(r["id"]), work_db._row_to_candidate(r)) for r in refreshed_rows
                                ]
                                cands_by_fid[fid] = refreshed_entries
                                merged_stored = [c for _, c in refreshed_entries]
                                replay_stats["tracks_candidates_updated"] += 1

                                # Stamp `_replay` audit distinctly from fresh `_meta` HTTP research
                                try:
                                    p_calls = json.loads(tr.provider_calls_json or "{}")
                                    if not isinstance(p_calls, dict):
                                        p_calls = {}
                                except ValueError:
                                    p_calls = {}
                                replay_stamp = {
                                    "mode": "offline_cached_replay",
                                    "schema": "v2.0.5",
                                    "network_requests": 0,
                                    "recovered_candidates_added": len(recovered_valid),
                                }
                                if p_calls.get("_replay") != replay_stamp:
                                    p_calls["_replay"] = replay_stamp
                                    conn.execute(
                                        "UPDATE tracks SET provider_calls_json = ? WHERE file_id = ?",
                                        (json.dumps(p_calls, sort_keys=True), fid),
                                    )
                            else:
                                merged_stored = existing_cands
                                replay_stats["tracks_already_up_to_date"] += 1

                            # Evaluate proposals & build review queues over permitted candidates
                            permitted_cands = [
                                c
                                for c in merged_stored
                                if canonical_provider_family(c.source_family or c.provider) not in disabled_fams
                            ]
                            manual_map = dict(manual_by_fid.get(fid, {}))
                            sheet_row = (
                                sheet_index.unique_rows_by_id[fid][1]
                                if (sheet_index and fid in sheet_index.unique_rows_by_id)
                                else []
                            )
                            proposal = build_track_proposal(
                                tr.metadata, permitted_cands, artist_rules=active_rules, file_id=fid
                            )
                            f_decs, _ = coverage_decisions(
                                tr,
                                permitted_cands,
                                manual_map,
                                artist_rules=active_rules,
                                save_medium=config.save_medium,
                            )

                            # Populate the 4 review queues deterministically
                            amb_reasons: List[str] = []
                            if tr.metadata.identity_confidence == "filename_ambiguous" and not any(
                                c.verification in ("ISRC supported", "Duration supported") for c in permitted_cands
                            ):
                                amb_reasons.append("filename_ambiguous_unverified")
                            if any((c.match_confidence or "").startswith("fuzzy") for c in permitted_cands):
                                amb_reasons.append("fuzzy_candidate_match")
                            if any(
                                c.verification in ("Text only", "Title-only review") for c in permitted_cands
                            ) and not any(
                                c.verification in ("ISRC supported", "Duration supported") for c in permitted_cands
                            ):
                                amb_reasons.append("text_only_unverified_candidates")
                            if any(
                                c.verification in ("Duration conflict", "ISRC conflict", "Version conflict")
                                for c in permitted_cands
                            ):
                                amb_reasons.append("candidate_duration_or_isrc_or_version_conflict")
                            if amb_reasons:
                                review_queues["ambiguous_matches"].append({
                                    "file_id": fid,
                                    "name": tr.name,
                                    "reasons": amb_reasons,
                                })

                            r_eval = proposal.get("artist_rule_eval") or {}
                            conflict_fields = [
                                f for f in ("genre", "subgenre", "bpm", "key") if f_decs[f]["conflict"]
                            ]
                            if (
                                r_eval.get("hdrr_rule_conflict")
                                or r_eval.get("discouraged_conflict")
                                or r_eval.get("blocked_conflict")
                                or conflict_fields
                            ):
                                review_queues["artist_conflicts"].append({
                                    "file_id": fid,
                                    "name": tr.name,
                                    "matched_rules": r_eval.get("matched_rules", []),
                                    "conflict_reasons": r_eval.get("conflict_reasons", []),
                                    "conflicting_fields": conflict_fields,
                                    "investigation_cues": r_eval.get("investigation_cues", []),
                                })

                            if not config.provider_terms_cleared:
                                cleared_fams_r, _ = resolve_cleared_families(config, conn=conn)
                                held_f: List[str] = []
                                for f in ("genre", "subgenre", "bpm", "key"):
                                    old_cell = sheet_row[COL[f]].strip() if len(sheet_row) > COL[f] else ""
                                    provs = set(f_decs[f]["provenance"])
                                    if (
                                        f_decs[f]["value"]
                                        and not f_decs[f]["conflict"]
                                        and f_decs[f]["confidence"] in ({"HIGH", "MEDIUM"} if config.save_medium else {"HIGH"})
                                        and provs
                                        and "artist_rule" not in provs
                                        and (not old_cell or f in ("genre", "subgenre"))
                                    ):
                                        ok_s, _, _ = evaluate_cleared_field_sufficiency(
                                            permitted_cands,
                                            f,
                                            proposal,
                                            save_medium=config.save_medium,
                                            provider_terms_cleared=False,
                                            cleared_families=cleared_fams_r,
                                        )
                                        if not ok_s:
                                            held_f.append(f)
                                if held_f:
                                    review_queues["terms_holds"].append({
                                        "file_id": fid,
                                        "name": tr.name,
                                        "fields": held_f,
                                        "proposed_values": {f: f_decs[f]["value"] for f in held_f},
                                    })

                            low_fields = [
                                f
                                for f in ("genre", "subgenre", "bpm", "key")
                                if f_decs[f]["confidence"] == "LOW" and not f_decs[f]["conflict"]
                            ]
                            if low_fields:
                                review_queues["insufficient_evidence"].append({
                                    "file_id": fid,
                                    "name": tr.name,
                                    "low_fields": low_fields,
                                    "genre_hint": proposal.get("genre_hint", ""),
                                    "subgenre_hint": proposal.get("subgenre_hint", ""),
                                    "hdrr_raw_genres": proposal.get("hdrr_raw_genres", []),
                                })

                            replay_stats["tracks_processed"] += 1
                            conn.execute(
                                """
                                INSERT INTO replay_work(run_id, file_id, version, status, error_text, updated_utc)
                                VALUES (?, ?, ?, 'completed', '', ?)
                                ON CONFLICT(run_id, file_id) DO UPDATE SET
                                    version=excluded.version, status='completed', error_text='', updated_utc=excluded.updated_utc
                                """,
                                (effective_run_id, fid, ver, _utc_iso()),
                            )
                        except Exception as exc:
                            err_clean = config.redact(exc)
                            replay_stats["tracks_failed_isolated"] += 1
                            isolated_failures.append({"file_id": fid, "error": err_clean})
                            conn.execute(
                                """
                                INSERT INTO replay_work(run_id, file_id, version, status, error_text, updated_utc)
                                VALUES (?, ?, '', 'failed_isolated', ?, ?)
                                ON CONFLICT(run_id, file_id) DO UPDATE SET
                                    status='failed_isolated', error_text=excluded.error_text, updated_utc=excluded.updated_utc
                                """,
                                (effective_run_id, fid, err_clean[:300], _utc_iso()),
                            )
                        if progress_callback:
                            done_now = len(already_done_fids) + b_start + offset + 1
                            progress_callback(done_now, len(track_rows), fid)

                    conn.execute(
                        "UPDATE replay_runs SET processed_count = ?, updated_utc = ? WHERE run_id = ?",
                        (len(already_done_fids) + min(len(pending_rows), b_start + batch_size), _utc_iso(), effective_run_id),
                    )

            after_coverage = library_report(conn, work_db, config, cov_args, sh_svc, dr_svc)

            # Optional counterfactual diagnostics if DISABLED_RESEARCH_PROVIDERS hid stored candidates (e.g. SonoVault)
            stored_all_providers_preview = None
            if include_disabled_stored_comparison and disabled_fams:
                orig_dis = config.get("DISABLED_RESEARCH_PROVIDERS")
                try:
                    config._data["DISABLED_RESEARCH_PROVIDERS"] = ""
                    stored_all_providers_preview = library_report(conn, work_db, config, cov_args, sh_svc, dr_svc)
                finally:
                    if orig_dis is not None:
                        config._data["DISABLED_RESEARCH_PROVIDERS"] = orig_dis
                    else:
                        config._data.pop("DISABLED_RESEARCH_PROVIDERS", None)

            sheets_preview = None
            if sheet_index is not None and sheet_index.schema_valid:
                sheets_preview = build_tracks_write_preview(
                    db=work_db,
                    config=config,
                    sheet_index=sheet_index,
                    artist_rules=active_rules,
                    raw_rows_by_num=raw_rows_by_num,
                )

            # Build concise before/after field delta table across unique denominator
            field_deltas: Dict[str, Any] = {}
            for f in COVERAGE_FIELDS:
                b_bd = dict(before_coverage["field_breakdown"]["unique"][f])
                a_bd = dict(after_coverage["field_breakdown"]["unique"][f])
                b_st = dict(before_coverage["fields"]["unique"][f])
                a_st = dict(after_coverage["fields"]["unique"][f])
                field_deltas[f] = {
                    "before_breakdown": b_bd,
                    "after_breakdown": a_bd,
                    "before_states": b_st,
                    "after_states": a_st,
                }

            run_summary_meta = {
                "run_id": effective_run_id,
                "mode": "dry_run_preview" if is_dry_run else "applied_transactionally",
                "research_kind": "offline_cached_replay",
                "offline": True,
                "dry_run": is_dry_run,
                "scope": scope,
                "verified_backup": backup_used_str,
                "network_requests": net_counter["http_requests"],
                "blocked_network_attempts": net_counter["blocked_attempts"],
                "audio_bytes_downloaded": net_counter["audio_bytes_downloaded"],
                "live_sheet_writes_performed": 0,
                "live_drive_operations_performed": 0,
                "selected_tracks": len(track_rows),
                "resumed_already_completed": len(already_done_fids),
                "stats": dict(replay_stats),
                "offline_cache_hits": {
                    "hdrr_catalogue": hdrr_index.cache_hits,
                    "provider_cache": offline_cache.cache_hits,
                },
                "review_queue_counts": {k: len(v) for k, v in review_queues.items()},
                "isolated_failures_count": len(isolated_failures),
            }
            with conn:
                conn.execute(
                    "UPDATE replay_runs SET status = ?, processed_count = ?, updated_utc = ?, summary_json = ? WHERE run_id = ?",
                    (
                        "completed_with_isolated_errors" if isolated_failures else "completed",
                        len(track_rows),
                        _utc_iso(),
                        json.dumps(run_summary_meta, sort_keys=True),
                        effective_run_id,
                    ),
                )

            out_payload: Dict[str, Any] = {
                "replay_summary": run_summary_meta,
                "evidence_availability": evidence_inventory,
                "before_coverage": before_coverage,
                "after_coverage": after_coverage,
                "field_by_field_comparison": field_deltas,
                "review_queues": {
                    k: v for k, v in review_queues.items()
                },
                "isolated_failures": isolated_failures,
            }
            if stored_all_providers_preview is not None:
                out_payload["all_stored_candidates_comparison"] = {
                    "note": "Counterfactual stored-evidence view if DISABLED_RESEARCH_PROVIDERS were re-enabled for already-stored candidates",
                    "providers": stored_all_providers_preview["providers"],
                    "field_breakdown_unique": stored_all_providers_preview["field_breakdown"]["unique"],
                }
            if sheets_preview is not None:
                out_payload["proposed_sheets_write_preview"] = {
                    "preview_sha256": sheets_preview["preview_sha256"],
                    "summary": sheets_preview["summary"],
                    "header_writes": sheets_preview["header_writes"],
                    "proposed_row_updates": sheets_preview["proposed_row_updates"],
                    "terms_held_candidates_count": len(sheets_preview["terms_held_candidates"]),
                    "discrepancies_held_for_review": sheets_preview["discrepancies_held_for_review"],
                }
            return out_payload

    with enforce_offline_network_guard(net_counter):
        if not apply:
            with TemporaryDirectory(prefix="musicvault-replay-dryrun-") as tmp_dir:
                snap_db_path = Path(tmp_dir) / "replay_snapshot.db"
                snapshot_database(db.db_path, snap_db_path)
                temp_db = Database(snap_db_path)
                return _run_on_db(temp_db, is_dry_run=True)
        return _run_on_db(db, is_dry_run=False)
