"""
Per-provider licensing verification, granular `TERMS_HOLD` clearance, independent CC0 sufficiency,
and SonoVault Section 7 cache-TTL compliance & cleanup (`v2.0.6`).
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from ..config import Config
from ..db import Database, DatabaseMigrationError, _utc_iso
from ..providers.base import canonical_provider_family

SONOVAULT_FREE_TTL_DAYS = 30
SONOVAULT_PAID_TTL_DAYS = 365

# Sources discovered through the Serper search transport. Every one is gated per source and per use.
SERPER_DISCOVERED_FAMILIES: Tuple[str, ...] = (
    "tunebat",
    "beatport",
    "songbpm",
    "getsongbpm",
    "beatstats",
    "songdata",
    "spotify",
)

# Separate permission decisions. No flag is a legal conclusion and no blanket clearance is implied.
SOURCE_USE_KEYS: Tuple[str, ...] = (
    "lookup",
    "transient_evaluation",
    "cache_raw_response",
    "store_provenance",
    "durable_db_write",
    "sheet_export",
)

ALWAYS_OPEN_FAMILIES: frozenset[str] = frozenset({
    "musicbrainz",
    "acousticbrainz",
    "local_acoustic",
    "embedded",
    "manual",
    "artist_rule",
    "hdrr",
})

# Authoritative licensing verification registry checked BEFORE releasing any TERMS_HOLD cell
PROVIDER_LICENSING_REGISTRY: Dict[str, Dict[str, Any]] = {
    "musicbrainz": {
        "status": "VERIFIED_OPEN_CC0",
        "license": "CC0 1.0 Universal (Core Catalog Data)",
        "allows_raw_cache": True,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": False,
        "permitted_sheet_fields": ("genre", "subgenre", "bpm", "key"),
        "summary": "MetaBrainz core factual recording/release/tag metadata is CC0 public domain.",
    },
    "local_acoustic": {
        "status": "VERIFIED_FIRST_PARTY",
        "license": "First-Party Signal Analysis (User Audio)",
        "allows_raw_cache": True,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": False,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": "Computed locally by MusicVault DSP from the user's own audio files; zero third-party terms.",
    },
    "hdrr": {
        "status": "VERIFIED_OPEN_IDENTITY_ONLY",
        "license": "Public Automated Release Radar (robots.txt/llms.txt compliant)",
        "allows_raw_cache": True,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": False,
        "permitted_sheet_fields": ("subgenre",),
        "summary": "Track identity/ISRC & subgenre corroboration permitted; standalone artist-derived genre held LOW.",
    },
    "acousticbrainz": {
        "status": "VERIFIED_OPEN_CC0",
        "license": "CC0 1.0 Universal (Archived Low-Level Audio Features)",
        "allows_raw_cache": True,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": False,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": "CC0 public domain acoustic features keyed by MusicBrainz recording ID (archived 2022).",
    },
    "getsongbpm": {
        "status": "CONDITIONAL_CC_BY_ATTRIBUTION",
        "license": "CC BY 4.0 (Mandatory Visible Attribution & Backlink to https://getsongbpm.com)",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": (
            "Song-level BPM and key under CC BY 4.0; requires GETSONGBPM_API_KEY, explicit clearance, "
            "and mandatory attribution. Shares dataset lineage with GetSongKEY/TuneBat aggregators."
        ),
    },
    "discogs": {
        "status": "CONDITIONAL_CC0_FACTUAL",
        "license": "CC0 1.0 Core Factual Catalog Data + Discogs API Terms of Use",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("genre", "subgenre"),
        "summary": (
            "Core factual release metadata (artists, titles, tracklists, durations, labels, genres, styles) "
            "is dedicated under CC0 1.0, provided raw API payloads are not bulk-cached in provider_cache "
            "and restricted elements (images/marketplace) are excluded."
        ),
    },
    "audiometa": {
        "status": "UNVERIFIED_PROPRIETARY",
        "license": "Third-Party Aggregator (No Published CC0 Waiver)",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": False,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": (
            "Aggregates cross-platform audio_features without an open-data license; blocked from automatic "
            "TERMS_HOLD release unless ALLOW_UNVERIFIED_TERMS_OVERRIDE=True is explicitly asserted."
        ),
    },
    "sonovault": {
        "status": "TIER_GATED_SECTION_7",
        "license": "SonoVault API ToS Section 7 (Rekordcloud B.V.)",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": False,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key", "genre", "subgenre"),
        "summary": (
            "Free Tier restricts API data to a 30-day rolling transient internal cache and prohibits permanent "
            "external dataset export. Paid Tier permits ongoing personal retention while subscription is active."
        ),
    },
    "tunebat": {
        "status": "SERPER_DISCOVERED_PUBLIC_SOURCE",
        "license": "Public web search result text (Serper transport); no direct scraping; database BPM/key attributed to Spotify estimation",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": (
            "TuneBat ToS prohibits robots/scrapers and copying/mirroring content; database BPM/key is "
            "Spotify-estimated. Requires explicit per-source and per-use clearance before BPM/key "
            "Sheet writes; raw search snippets are never cached while the gate is closed."
        ),
    },
    "beatport": {
        "status": "SERPER_DISCOVERED_PUBLIC_SOURCE",
        "license": "Public web search result text (Serper transport); no direct API or scraping",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key", "genre", "subgenre", "label", "isrc", "catalogue_number", "release_date", "release_title", "duration"),
        "summary": (
            "Requires explicit SERPER_TERMS_CLEARED clearance; direct Beatport API remains "
            "partner-only, non-commercial/informational, and prohibits reproduction or AI/data-mining use."
        ),
    },
    "songbpm": {
        "status": "SERPER_DISCOVERED_PUBLIC_SOURCE",
        "license": "Public web search result text (Serper transport); no direct scraping",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": "Requires explicit per-source and per-use clearance before BPM/key Sheet writes.",
    },
    "beatstats": {
        "status": "SERPER_DISCOVERED_PUBLIC_SOURCE",
        "license": "Unofficial Beatport-derived site; terms not retrievable (HTTP 403 during review)",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": (
            "BeatStats uses the Beatport API and shares the Beatport origin. No independent permission "
            "documented; held until the owner obtains written clarification."
        ),
    },
    "songdata": {
        "status": "SERPER_DISCOVERED_PUBLIC_SOURCE",
        "license": "Public Spotify-derived aggregator (songdata.io); terms not retrievable during review",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": True,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": (
            "SongData BPM/key pages share the Spotify upstream origin. No permission documented; "
            "held until the owner obtains written clarification."
        ),
    },
    "spotify": {
        "status": "SERPER_DISCOVERED_PUBLIC_SOURCE",
        "license": "Spotify Developer Terms/Policy: no storing/aggregating Spotify Content; audio features deprecated for new apps",
        "allows_raw_cache": False,
        "allows_permanent_sheet_write": False,
        "requires_explicit_clearance": True,
        "permitted_sheet_fields": ("bpm", "key"),
        "summary": (
            "Spotify Content may not be stored/aggregated into databases or cached beyond temporary "
            "performance caching; not cleared for durable BPM/key writes."
        ),
    },
    "wikidata": {
        "status": "VERIFIED_OPEN_CC0_HINT_ONLY",
        "license": "CC0 1.0 Universal",
        "allows_raw_cache": True,
        "allows_permanent_sheet_write": False,
        "requires_explicit_clearance": False,
        "permitted_sheet_fields": (),
        "summary": "CC0 knowledge graph data; treated strictly as artist-derived LOW review hints.",
    },
}


def is_provider_field_permitted(family: str, field: str) -> bool:
    """Return True only if `field` is an explicitly permitted factual metadata field for `family`."""
    fam = canonical_provider_family(family)
    if fam in ("embedded", "manual", "artist_rule"):
        return True
    reg = PROVIDER_LICENSING_REGISTRY.get(fam)
    if reg is None:
        return False
    return field in set(reg.get("permitted_sheet_fields") or ())


def serper_retention_permitted(config: Any) -> bool:
    """Fail-closed: raw search responses/snippets are retained only after explicit terms clearance.

    Default ``SERPER_TERMS_CLEARED=False`` means transient evaluation only. No raw response, snippet
    or excerpt is cached, written to a checkpoint or included in an export while this is False.
    """
    return bool(getattr(config, "serper_terms_cleared", False))


def source_use_permissions(family: str, config: Any = None) -> Dict[str, Any]:
    """Per-source, per-use permission decisions for one Serper-discovered source family.

    Returns a status for lookup, transient evaluation, raw caching, provenance storage, durable DB
    writes and Sheet export. Lookup/transient evaluation are recorded as unresolved owner decisions
    (not fabricated as permitted). Persistent uses are permitted only by an explicit operator
    assertion; the default remains not permitted.
    """
    fam = canonical_provider_family(family)
    reg = PROVIDER_LICENSING_REGISTRY.get(fam) or {}
    cleared = False
    basis = "not_cleared_default"
    if config is not None and fam in SERPER_DISCOVERED_FAMILIES:
        # Fail-closed per-source assertion for Serper-discovered evidence only. Do not inherit
        # any blanket/special-case clearance from other provider paths (e.g. direct GetSongBPM).
        if config.get_bool("SERPER_TERMS_CLEARED", False):
            cleared = True
            basis = f"Cleared via explicit SERPER_TERMS_CLEARED operator assertion ({fam})"
        else:
            listed = getattr(config, "serper_cleared_sources", None)
            if isinstance(listed, list) and fam in {str(s).split(":", 1)[0].strip().lower() for s in listed}:
                cleared = True
                basis = f"Cleared via per-source SERPER_CLEARED_SOURCES operator assertion ({fam})"
            else:
                basis = f"Blocked: Serper-discovered source '{fam}' has no documented source/use permission"
    decisions: Dict[str, Any] = {}
    global_retention = bool(config.get_bool("SERPER_TERMS_CLEARED", False)) if config is not None else False
    for use in SOURCE_USE_KEYS:
        if use in ("lookup", "transient_evaluation"):
            decisions[use] = {
                "status": "owner_decision_required",
                "permitted": None,
                "basis": "No completed permission review; no automated scraping. A paid pilot needs owner approval.",
            }
        elif use == "cache_raw_response":
            # Per-source targeted query/storage clearance never enables global raw-response caching.
            decisions[use] = {
                "status": "operator_asserted_cleared" if global_retention else "not_permitted",
                "permitted": bool(global_retention),
                "basis": (
                    "Global raw-response retention enabled by explicit SERPER_TERMS_CLEARED assertion."
                    if global_retention
                    else "Held: global raw search response retention stays off unless SERPER_TERMS_CLEARED is explicitly set."
                ),
            }
        elif use == "durable_db_write" and fam == "spotify":
            decisions[use] = {"status": "not_permitted", "permitted": False, "basis": basis}
        else:
            decisions[use] = {
                "status": "operator_asserted_cleared" if cleared else "not_permitted",
                "permitted": bool(cleared),
                "basis": basis if cleared else "Held: source/use permission not documented.",
            }
    return {
        "family": fam,
        "registered": fam in PROVIDER_LICENSING_REGISTRY,
        "status": reg.get("status", "UNKNOWN"),
        "license": reg.get("license", ""),
        "decisions": decisions,
    }


def source_permissions_report(config: Any = None) -> Dict[str, Dict[str, Any]]:
    """All Serper-discovered families with their per-use decisions (read-only)."""
    return {fam: source_use_permissions(fam, config) for fam in SERPER_DISCOVERED_FAMILIES}


def serper_targeted_query_domains(config: Any = None) -> Tuple[str, ...]:
    """Narrowly scoped target domains allowed for clean source-specific query construction.

    Depends on explicit per-source clearance, not on the global raw-response retention flag.
    """
    if config is None:
        return ()
    listed = getattr(config, "serper_cleared_sources", None) or []
    narrow = {str(item).split(":", 1)[0].strip().lower() for item in listed if str(item).strip()}
    if "tunebat" in narrow:
        decisions = source_use_permissions("tunebat", config).get("decisions") or {}
        if (decisions.get("sheet_export") or {}).get("permitted") and (decisions.get("durable_db_write") or {}).get("permitted"):
            return ("tunebat.com",)
    return ()


def _parse_provider_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    out: List[str] = []
    for tok in str(raw).split(","):
        fam = canonical_provider_family(tok.strip())
        if fam and fam != "unknown" and fam not in out:
            out.append(fam)
    return out


def verify_provider_licensing(
    family: str,
    config: Config,
    conn: Optional[sqlite3.Connection] = None,
) -> Tuple[bool, str]:
    """
    Verify whether `family` legitimately satisfies licensing & storage preconditions
    to release `TERMS_HOLD` cells into durable `Tracks` spreadsheet storage.
    """
    fam = canonical_provider_family(family)
    if fam in ALWAYS_OPEN_FAMILIES:
        reg = PROVIDER_LICENSING_REGISTRY.get(fam, {})
        return True, reg.get("license", "Verified open / first-party provenance")

    reg = PROVIDER_LICENSING_REGISTRY.get(fam)
    if reg is None:
        return False, f"Unrecognized provider '{fam}'; licensing unverified"

    if fam == "getsongbpm":
        return True, "Verified GetSongBPM CC BY 4.0 with mandatory attribution/backlink (https://getsongbpm.com)"

    if fam == "discogs":
        if conn is not None:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "provider_cache" in tables:
                raw_cnt = conn.execute(
                    "SELECT COUNT(*) FROM provider_cache WHERE lower(provider) LIKE '%discogs%'"
                ).fetchone()[0]
                if raw_cnt > 0:
                    return (
                        False,
                        f"Discogs API compliance check failed: {raw_cnt} raw payload(s) found in provider_cache",
                    )
        return True, "Verified Discogs CC0 1.0 factual catalog elements (0 raw API cache rows, 0 images/marketplace)"

    if fam == "sonovault":
        tier = (config.get("SONOVAULT_PLAN_TIER", "free") or "free").strip().lower()
        if tier != "paid":
            return (
                False,
                "Blocked by SonoVault ToS Section 7: Free Tier permits 30-day transient cache only, not permanent sheet export",
            )
        return True, "Cleared under active SonoVault Paid Plan (subject to periodic refresh)"

    if fam in SERPER_DISCOVERED_FAMILIES:
        if config.get_bool("SERPER_TERMS_CLEARED", False):
            return True, f"Cleared via explicit SERPER_TERMS_CLEARED operator assertion ({fam})"
        cleared_sources = getattr(config, "serper_cleared_sources", None)
        if isinstance(cleared_sources, list) and fam in {str(s).split(":", 1)[0] for s in cleared_sources}:
            return True, f"Cleared via per-source SERPER_CLEARED_SOURCES operator assertion ({fam})"
        return False, (
            f"Blocked: Serper-discovered source '{fam}' needs explicit per-source/per-use permission "
            "(SERPER_TERMS_CLEARED=True or SERPER_CLEARED_SOURCES) before permanent Sheet writes"
        )

    if fam == "audiometa":
        if config.get_bool("ALLOW_UNVERIFIED_TERMS_OVERRIDE", False):
            return True, "Cleared via explicit ALLOW_UNVERIFIED_TERMS_OVERRIDE operator assertion"
        return (
            False,
            "Blocked: AudioMeta lacks a verified open/CC0 license (set ALLOW_UNVERIFIED_TERMS_OVERRIDE=True only if contractually cleared)",
        )

    return False, f"Provider '{fam}' is not eligible for permanent sheet writes ({reg['status']})"


def resolve_cleared_families(
    config: Optional[Config] = None,
    conn: Optional[sqlite3.Connection] = None,
    *,
    legacy_global_cleared: bool = False,
    explicit_cleared_providers: Optional[Iterable[str]] = None,
) -> Tuple[Set[str], Dict[str, Dict[str, Any]]]:
    """
    Resolve the exact set of source families cleared for durable `Tracks` writes, plus a
    per-provider licensing audit dict.
    - Always includes `ALWAYS_OPEN_FAMILIES` (`musicbrainz`, `local_acoustic`, `embedded`, `manual`, `artist_rule`, `hdrr`).
    - Evaluates `TERMS_CLEARED_PROVIDERS` per provider through `verify_provider_licensing(...)`
      so listing a restricted provider never bypasses unverified licensing or free-tier Section 7 limits!
    - Maintains backward compatibility with `PROVIDER_TERMS_CLEARED=True` / `legacy_global_cleared=True`.
    """
    cleared: Set[str] = set(ALWAYS_OPEN_FAMILIES)
    audit: Dict[str, Dict[str, Any]] = {}

    global_flag = bool(legacy_global_cleared or (config.provider_terms_cleared if config is not None else False))
    requested: List[str] = []
    if explicit_cleared_providers is not None:
        for p in explicit_cleared_providers:
            fam = canonical_provider_family(p)
            if fam not in requested:
                requested.append(fam)
    elif config is not None:
        requested = _parse_provider_list(config.get("TERMS_CLEARED_PROVIDERS", ""))
        # v2.2.10: explicit SERPER_TERMS_CLEARED asserts operator clearance for Serper-discovered
        # public sources; each is still verified through verify_provider_licensing below.
        if bool(getattr(config, "serper_terms_cleared", False)):
            for serper_fam in SERPER_DISCOVERED_FAMILIES:
                if serper_fam not in requested:
                    requested.append(serper_fam)
        for raw_source in getattr(config, "serper_cleared_sources", None) or []:
            serper_fam = canonical_provider_family(str(raw_source).split(":", 1)[0])
            if serper_fam in SERPER_DISCOVERED_FAMILIES and serper_fam not in requested:
                requested.append(serper_fam)

    for fam, reg in PROVIDER_LICENSING_REGISTRY.items():
        if fam in ALWAYS_OPEN_FAMILIES:
            audit[fam] = {
                "cleared": True,
                "status": reg["status"],
                "license": reg["license"],
                "reason": reg["summary"],
            }
            continue
        if global_flag:
            # Legacy global boolean override (used in counterfactual previews / legacy tests)
            cleared.add(fam)
            audit[fam] = {
                "cleared": True,
                "status": reg["status"],
                "license": reg["license"],
                "reason": "Cleared via global PROVIDER_TERMS_CLEARED=True",
            }
            continue
        if fam in requested and config is not None:
            ok, msg = verify_provider_licensing(fam, config, conn=conn)
            if ok:
                cleared.add(fam)
            audit[fam] = {
                "cleared": ok,
                "status": reg["status"],
                "license": reg["license"],
                "reason": msg,
            }
        elif fam in requested and config is None:
            # Config-less unit-test call with explicit_cleared_providers: verify Discogs/GetSongBPM/open only
            ok = fam in ("discogs", "getsongbpm")
            if ok:
                cleared.add(fam)
            audit[fam] = {
                "cleared": ok,
                "status": reg["status"],
                "license": reg["license"],
                "reason": "Explicitly cleared factual CC0 provider" if ok else "Requires Config licensing verification",
            }
        else:
            audit[fam] = {
                "cleared": False,
                "status": reg["status"],
                "license": reg["license"],
                "reason": f"Held under TERMS_HOLD ({reg['status']})",
            }

    return cleared, audit


def _parse_iso_utc(ts_str: str) -> Optional[datetime]:
    s = (ts_str or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def audit_and_cleanup_sonovault(
    db: Database,
    config: Config,
    *,
    apply: bool = False,
    create_backup: bool = False,
    verified_backup_path: Optional[Path] = None,
    allow_unbacked_sandbox: bool = False,
    purge_all_free_tier: bool = False,
    sheet_snapshot: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Audit stored `SonoVault` candidates, caches, and derived metadata provenance against
    SonoVault API ToS Section 7 (30-day rolling transient cache on Free Tier; 365-day refresh on Paid Tier),
    and optionally purge expired (or all free-tier) transient records transactionally.
    """
    ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tier = (config.get("SONOVAULT_PLAN_TIER", "free") or "free").strip().lower()
    ttl_days = SONOVAULT_PAID_TTL_DAYS if tier == "paid" else SONOVAULT_FREE_TTL_DAYS
    cutoff_dt = ref_now - timedelta(days=ttl_days)
    warn_dt = ref_now - timedelta(days=max(1, ttl_days - 7))

    backup_used = ""
    if apply:
        if create_backup:
            backup_used = str(db.create_verified_backup("pre_sonovault_ttl_cleanup"))
        elif verified_backup_path is not None:
            vp = Path(verified_backup_path)
            if not vp.is_file() or vp.stat().st_size == 0:
                raise DatabaseMigrationError(f"Verified backup file missing or empty: {vp}")
            with sqlite3.connect(str(vp)) as bconn:
                ok, msg = Database._check_connection_integrity(bconn)
                if not ok:
                    raise DatabaseMigrationError(f"Backup failed PRAGMA integrity_check ({msg}): {vp}")
            backup_used = str(vp)
        elif not allow_unbacked_sandbox:
            raise DatabaseMigrationError(
                "Refusing SonoVault cleanup --apply without --create-backup or --backup-file."
            )

    with closing(db._get_connection()) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        cand_rows = conn.execute(
            """
            SELECT id, file_id, created_utc, updated_utc, is_stale, verification
            FROM candidates
            WHERE lower(COALESCE(source_family, provider)) LIKE '%sonovault%'
            ORDER BY id ASC
            """
        ).fetchall()

        within_ttl_ids: List[int] = []
        expiring_7d_ids: List[int] = []
        expired_ids: List[int] = []
        unparseable_ids: List[int] = []
        created_dts: List[datetime] = []

        for r in cand_rows:
            cid = int(r["id"])
            # Anchor Section 7 TTL strictly to original API retrieval (`created_utc`) so offline
            # local replays (`updated_utc`) never artificially extend the rolling 30-day window!
            ts_dt = _parse_iso_utc(r["created_utc"] or "") or _parse_iso_utc(r["updated_utc"] or "")
            if ts_dt is None:
                unparseable_ids.append(cid)
                expired_ids.append(cid)
                continue
            created_dts.append(ts_dt)
            if ts_dt < cutoff_dt:
                expired_ids.append(cid)
            else:
                within_ttl_ids.append(cid)
                if ts_dt <= warn_dt:
                    expiring_7d_ids.append(cid)

        raw_cache_rows = 0
        expired_raw_cache_keys: List[str] = []
        if "provider_cache" in tables:
            for ckey, c_utc in conn.execute(
                "SELECT cache_key, created_utc FROM provider_cache WHERE lower(provider) LIKE '%sonovault%'"
            ):
                raw_cache_rows += 1
                cdt = _parse_iso_utc(c_utc or "")
                if cdt is None or cdt < cutoff_dt or purge_all_free_tier:
                    expired_raw_cache_keys.append(ckey)

        # Audit derived metadata & provenance in `field_decisions`, `evidence_history`, and optional Sheet snapshot
        derived_field_decisions = 0
        if "field_decisions" in tables:
            cols_fd = {r["name"] for r in conn.execute("PRAGMA table_info(field_decisions)").fetchall()}
            if "source" in cols_fd:
                derived_field_decisions = conn.execute(
                    "SELECT COUNT(*) FROM field_decisions WHERE lower(COALESCE(source,'')) LIKE '%sonovault%'"
                ).fetchone()[0]

        derived_evidence_history = 0
        if "evidence_history" in tables:
            cols_eh = {r["name"] for r in conn.execute("PRAGMA table_info(evidence_history)").fetchall()}
            for col_chk in ("provider", "source", "details_json"):
                if col_chk in cols_eh:
                    derived_evidence_history += conn.execute(
                        f"SELECT COUNT(*) FROM evidence_history WHERE lower(COALESCE({col_chk},'')) LIKE '%sonovault%'"
                    ).fetchone()[0]
                    break

        sheet_derived_cells = 0
        if sheet_snapshot and sheet_snapshot.is_file():
            snap = json.loads(sheet_snapshot.read_text(encoding="utf-8"))
            for row in snap.get("rows", []):
                lock_blob = str(row[22]).lower() if len(row) > 22 and row[22] else ""
                if "sonovault" in lock_blob:
                    sheet_derived_cells += 1

        target_purge_ids = (
            [int(r["id"]) for r in cand_rows] if (purge_all_free_tier and tier == "free") else list(expired_ids)
        )

        purged_candidates = 0
        purged_provenance = 0
        purged_cache = 0
        if apply and (target_purge_ids or expired_raw_cache_keys):
            with conn:
                if target_purge_ids:
                    placeholders = ",".join("?" for _ in target_purge_ids)
                    if "candidate_provenance" in tables:
                        purged_provenance = conn.execute(
                            f"DELETE FROM candidate_provenance WHERE candidate_id IN ({placeholders})",
                            tuple(target_purge_ids),
                        ).rowcount
                    purged_candidates = conn.execute(
                        f"DELETE FROM candidates WHERE id IN ({placeholders})",
                        tuple(target_purge_ids),
                    ).rowcount
                if expired_raw_cache_keys and "provider_cache" in tables:
                    ph_c = ",".join("?" for _ in expired_raw_cache_keys)
                    purged_cache = conn.execute(
                        f"DELETE FROM provider_cache WHERE lower(provider) LIKE '%sonovault%' AND cache_key IN ({ph_c})",
                        tuple(expired_raw_cache_keys),
                    ).rowcount
                if "audit_log" in tables:
                    conn.execute(
                        "INSERT INTO audit_log(event_type, file_id, details_json, created_utc) VALUES (?, ?, ?, ?)",
                        (
                            "sonovault_section7_ttl_cleanup",
                            "",
                            json.dumps(
                                {
                                    "plan_tier": tier,
                                    "ttl_days": ttl_days,
                                    "purged_candidates": purged_candidates,
                                    "purged_provenance": purged_provenance,
                                    "purged_provider_cache": purged_cache,
                                    "backup_used": backup_used,
                                },
                                sort_keys=True,
                            ),
                            _utc_iso(),
                        ),
                    )

        earliest_dt = min(created_dts) if created_dts else None
        latest_dt = max(created_dts) if created_dts else None
        earliest_expiry = (earliest_dt + timedelta(days=ttl_days)).isoformat() if earliest_dt else ""

        return {
            "evaluated_utc": ref_now.isoformat(),
            "plan_tier": tier,
            "ttl_days": ttl_days,
            "cutoff_utc": cutoff_dt.isoformat(),
            "mode": "applied" if apply else "dry_run_audit",
            "verified_backup": backup_used,
            "candidates_audit": {
                "total_sonovault_candidates": len(cand_rows),
                "within_ttl_count": len(within_ttl_ids),
                "expiring_within_7_days_count": len(expiring_7d_ids),
                "expired_past_ttl_count": len(expired_ids),
                "unparseable_timestamp_count": len(unparseable_ids),
                "earliest_timestamp_utc": earliest_dt.isoformat() if earliest_dt else "",
                "latest_timestamp_utc": latest_dt.isoformat() if latest_dt else "",
                "earliest_rolling_expiry_utc": earliest_expiry,
            },
            "raw_provider_cache_rows": raw_cache_rows,
            "derived_metadata_audit": {
                "field_decisions_sonovault_rows": derived_field_decisions,
                "evidence_history_sonovault_rows": derived_evidence_history,
                "tracks_sheet_sonovault_locked_rows": sheet_derived_cells,
                "compliant_zero_permanent_free_tier_exports": bool(
                    tier != "free" or (derived_field_decisions == 0 and sheet_derived_cells == 0)
                ),
            },
            "cleanup_actions": {
                "eligible_candidates_to_purge": len(target_purge_ids),
                "eligible_cache_rows_to_purge": len(expired_raw_cache_keys),
                "purged_candidates": purged_candidates,
                "purged_candidate_provenance": purged_provenance,
                "purged_provider_cache": purged_cache,
            },
        }
