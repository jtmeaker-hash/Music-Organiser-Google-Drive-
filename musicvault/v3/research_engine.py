"""Exact-recording research orchestration for MusicVault V3.

This module implements identity-first candidate evaluation, cache replay, bounded
provider retries, read-only dry-run preview and opt-in journaled persistence.
"""
from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .providers import ProviderError
from .resolver import (
    FIELDS,
    RESOLVER_VERSION,
    SearchResult,
    SourcePermissions,
    _load_file,
    _normalize_evidence_value,
    resolve_file,
)
from .schema import V3Database, add_evidence
from .util import (
    canonical_json,
    effective_version_label,
    extract_version_tokens,
    match_track,
    norm,
    norm_family,
    sha256_text,
    stable_fingerprint,
    utc_iso,
    utc_now,
    versions_compatible,
)

RESEARCH_ENGINE_VERSION = "v3_research_engine_2"
_SEARCH_RESULT_FIELDS = {f.name for f in dataclasses.fields(SearchResult)}


def _dump_result(result: SearchResult) -> Dict[str, Any]:
    return dataclasses.asdict(result)


def _result_from_dict(d: Mapping[str, Any]) -> SearchResult:
    data = {k: v for k, v in d.items() if k in _SEARCH_RESULT_FIELDS}
    if isinstance(data.get("genres"), tuple):
        data["genres"] = list(data["genres"])
    if isinstance(data.get("subgenres"), tuple):
        data["subgenres"] = list(data["subgenres"])
    return SearchResult(**data)


def _decision_snapshot(conn: sqlite3.Connection, file_id: str) -> Dict[str, Dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT field_name, value, state, confidence, reason, revision, updated_utc FROM field_decisions WHERE file_id=?",
            (file_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {
        str(r["field_name"]): {
            "value": str(r["value"] or ""),
            "state": str(r["state"] or ""),
            "confidence": str(r["confidence"] or ""),
            "reason": str(r["reason"] or ""),
            "revision": int(r["revision"] or 1),
            "updated_utc": str(r["updated_utc"] or ""),
        }
        for r in rows
    }


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _query_version(file_row: Mapping[str, Any]) -> str:
    return effective_version_label(file_row.get("embedded_version"), file_row.get("embedded_title"))


def _provenance_check(result: SearchResult) -> Tuple[bool, str]:
    if not str(result.artist or "").strip() or not str(result.title or "").strip():
        return False, "missing_result_identity"
    url = str(result.source_url or "").strip()
    ref = str(result.source_reference or "").strip()
    if not url and not ref:
        return False, "missing_source_provenance"
    if url and not re.match(r"^https?://", url, re.I):
        return False, "invalid_source_url"
    return True, ""


def _result_version_tokens(result: SearchResult) -> set[str]:
    rv = str(result.version or "").strip().lower()
    if not rv:
        return set()
    if not re.match(r"^(?:remix:|edit:|radioedit|extendedmix|originalmix|vip|bootleg|rework|flip|instrumental|live|spedup|slowed)", rv):
        return set()
    return {t for t in re.split(r"[,\s]+", rv) if t}


def evaluate_search_result(
    file_row: Mapping[str, Any],
    result: SearchResult,
    permissions: SourcePermissions,
) -> Dict[str, Any]:
    """Validate identity/provenance/version and build a disposition without writing."""
    family = norm_family(result.source_family or result.provider)
    query_artist = str(file_row.get("embedded_artist") or "").strip()
    query_title = str(file_row.get("embedded_title") or "").strip()
    identity_isrc = str(file_row.get("identity_isrc") or file_row.get("embedded_isrc") or "").strip()
    query_version = _query_version(file_row)
    r_artist = str(result.artist or "").strip()
    r_title = str(result.title or "").strip()
    r_isrc = str(result.isrc or "").strip()
    candidate_values: Dict[str, Any] = {
        "artist": r_artist, "title": r_title, "version": result.version,
        "isrc": r_isrc, "duration": result.duration,
        "bpm": result.bpm, "key": result.key,
        "genre": list(result.genres or []), "subgenre": list(result.subgenres or []),
    }
    base: Dict[str, Any] = {
        "provider": result.provider,
        "source_family": family,
        "source_url": result.source_url,
        "source_reference": result.source_reference,
        "artist": r_artist,
        "title": r_title,
        "version": result.version,
        "isrc": r_isrc,
        "duration": result.duration,
        "candidate_values": candidate_values,
        "candidate_fields": [],
        "persistable": [],
        "identity_score": 0,
        "identity_scope": "unknown",
        "verification": "",
        "duration_note": "",
        "provenance": {},
        "status": "rejected",
        "reason": "",
        "blocked_fields": [],
    }

    def reject(reason: str, *, score: int = 0) -> Dict[str, Any]:
        base.update({
            "status": "rejected", "reason": reason, "identity_score": int(score),
            "provenance": {
                "search_query": {"artist": query_artist, "title": query_title, "version": query_version, "isrc": identity_isrc},
                "extracted_by": "direct_search_workflow",
                "identity_verification": "rejected:" + reason,
            },
        })
        return base

    # Never fall back to query fields: a response must carry its own identity and provenance.
    if not r_artist or not r_title:
        return reject("missing_result_identity")
    ok, why = _provenance_check(result)
    if not ok:
        return reject(why)
    # Exact version/mix/remix comparison on the actual result title.
    q_base, q_tokens, q_rem = extract_version_tokens(query_title)
    r_base, r_tokens, r_rem = extract_version_tokens(r_title)
    if not versions_compatible(query_title, r_title) or r_base != q_base or r_tokens != q_tokens or r_rem != q_rem:
        return reject("version_conflict")
    rv_tokens = _result_version_tokens(result)
    if rv_tokens and rv_tokens != r_tokens:
        return reject("version_conflict")
    title_artist_match = bool(query_artist and query_title and match_track(query_artist, query_title, r_title, [r_artist]))
    isrc_match = bool(identity_isrc and r_isrc and identity_isrc.upper() == r_isrc.upper())
    if identity_isrc and r_isrc and not isrc_match:
        return reject("isrc_mismatch", score=65 if title_artist_match else 0)
    if not title_artist_match:
        return reject("identity_mismatch")
    if not identity_isrc and not r_isrc:
        isrc_note = "isrc_absent"
    elif isrc_match:
        isrc_note = "isrc_exact_match"
    else:
        isrc_note = "result_isrc_present_query_isrc_unknown"

    duration_note = ""
    if file_row.get("duration") not in (None, "") and result.duration not in (None, ""):
        try:
            delta = abs(float(file_row["duration"]) - float(result.duration))
            tol = max(3.0, float(file_row["duration"]) * 0.02)
            duration_note = "duration_corroborates" if delta <= tol else "duration_mismatch_supporting_only"
        except (TypeError, ValueError):
            duration_note = "duration_unparsed"
    score = 60  # exact title/artist (including version compatibility)
    if q_tokens == r_tokens and q_rem == r_rem:
        score += 15
    if isrc_match:
        score += 25
    elif r_isrc:
        score += 5
    if duration_note == "duration_corroborates":
        score += 5
    elif duration_note == "duration_mismatch_supporting_only":
        score -= 10
    if family == "hdrr":
        score += 5  # HDRR track-level catalogue evidence is exact-recording scoped
    score = max(0, min(100, score))
    verification = "ISRC supported" if isrc_match else "Exact title/artist match"
    if duration_note == "duration_corroborates":
        verification += "; duration supported"
    elif duration_note == "duration_mismatch_supporting_only":
        verification += "; duration mismatch supporting only"
    identity_scope = "recording_exact"
    provenance = {
        "search_query": {"artist": query_artist, "title": query_title, "version": query_version, "isrc": identity_isrc},
        "match_scope": "exact_version",
        "identity_verification": verification,
        "identity_score": score,
        "identity_scope": identity_scope,
        "isrc_note": isrc_note,
        "duration_note": duration_note,
        "provider_verification": result.verification,
        "provider_source_version": result.source_version,
        "provider_identity_scope": getattr(result, "identity_scope", ""),
        "extracted_by": "direct_search_workflow",
    }

    fields_to_add: List[Tuple[str, Any]] = []
    if result.bpm is not None:
        fields_to_add.append(("bpm", result.bpm))
    if result.key:
        fields_to_add.append(("key", result.key))
    for g in result.genres or []:
        if str(g or "").strip():
            fields_to_add.append(("genre", g))
    for s in result.subgenres or []:
        if str(s or "").strip():
            fields_to_add.append(("subgenre", s))

    candidate_fields: List[Dict[str, Any]] = []
    persistable: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    for field_name, value in fields_to_add:
        allowed, reason = permissions.family_state(family, field_name, "research", historical=False)
        normalized = _normalize_evidence_value(field_name, value) if allowed else ""
        if not allowed:
            item = {"field": field_name, "raw": value, "allowed": False, "blocked_reason": reason}
            candidate_fields.append(item)
            blocked.append({"field": field_name, "reason": reason})
            continue
        if not normalized:
            item = {"field": field_name, "raw": value, "allowed": False, "blocked_reason": "invalid_field_value"}
            candidate_fields.append(item)
            blocked.append({"field": field_name, "reason": "invalid_field_value"})
            continue
        item = {"field": field_name, "raw": value, "normalized": normalized, "allowed": True}
        candidate_fields.append(item)
        persistable.append(item)
    base.update({
        "status": "eligible" if persistable else ("blocked" if blocked else "no_fields"),
        "reason": "" if persistable else (blocked[0]["reason"] if blocked else "no_fields"),
        "identity_score": score,
        "identity_scope": identity_scope,
        "verification": verification,
        "duration_note": duration_note,
        "provenance": provenance,
        "candidate_fields": candidate_fields,
        "persistable": persistable,
        "blocked_fields": blocked,
    })
    return base


def _persist_evaluated(conn: sqlite3.Connection, file_row: Mapping[str, Any], result: SearchResult, ev: Mapping[str, Any]) -> Dict[str, Any]:
    disposition = {k: v for k, v in ev.items() if k not in ("persistable",)}
    if ev.get("status") != "eligible":
        # Rejected/blocked results never write evidence.
        disposition["status"] = "rejected" if ev.get("status") == "rejected" else "held"
        disposition["persisted_fields"] = []
        disposition["blocked_fields"] = list(ev.get("blocked_fields") or [])
        return disposition
    family = norm_family(result.source_family or result.provider)
    now = utc_iso()
    persisted: List[str] = []
    blocked = list(ev.get("blocked_fields") or [])
    for item in ev.get("persistable") or []:
        field_name = str(item["field"])
        raw_value = item.get("raw")
        provenance = dict(ev.get("provenance") or {})
        provenance["normalized_value"] = item.get("normalized")
        if field_name == "key":
            provenance["source_musical_notation"] = str(raw_value)
        try:
            add_evidence(
                conn,
                file_id=str(file_row["file_id"]),
                field_name=field_name,
                value=raw_value,
                source_kind="research",
                provider=result.provider,
                source_family=family,
                source_reference=result.source_reference,
                source_url=result.source_url,
                source_version=result.source_version or RESOLVER_VERSION,
                license_code=result.license_code,
                identity_scope=str(ev.get("identity_scope") or "recording_exact"),
                verification=str(ev.get("verification") or ""),
                confidence=str(result.confidence or "MEDIUM"),
                provenance=provenance,
                observed_utc=now,
                content_version=str(file_row.get("content_version") or ""),
            )
            persisted.append(field_name)
        except Exception as exc:  # noqa: BLE001 - report write failures as blocked
            blocked.append({"field": field_name, "reason": f"evidence_persist_error:{type(exc).__name__}"})
    disposition["persisted_fields"] = sorted(set(persisted))
    disposition["blocked_fields"] = blocked
    disposition["status"] = "accepted" if persisted else "held"
    if not persisted and not disposition.get("reason"):
        disposition["reason"] = blocked[0]["reason"] if blocked else "no_fields"
    return disposition


def extract_search_evidence(
    conn: sqlite3.Connection,
    file_row: Mapping[str, Any],
    result: SearchResult,
    permissions: SourcePermissions,
    config: Any = None,
) -> Dict[str, Any]:
    ev = evaluate_search_result(file_row, result, permissions)
    return _persist_evaluated(conn, file_row, result, ev)


def _cache_allowed(provider: Any, config: Any) -> bool:
    fn = getattr(provider, "cache_allowed", None)
    if not callable(fn):
        return True
    try:
        return bool(fn(config))
    except Exception:
        return False


def _provider_name(provider: Any) -> str:
    return str(getattr(provider, "name", provider.__class__.__name__) or provider.__class__.__name__)


def _availability(provider: Any, config: Any) -> Tuple[bool, str, Dict[str, Any]]:
    diag: Dict[str, Any] = {}
    fn_diag = getattr(provider, "available_diagnostics", None)
    if callable(fn_diag):
        try:
            diag = dict(fn_diag(config) or {})
        except Exception:
            diag = {}
    try:
        avail, why = provider.available(config)
    except Exception as exc:  # noqa: BLE001
        return False, f"availability_error:{type(exc).__name__}", diag
    return bool(avail), str(why or ""), diag


def _read_direct_cache(conn: sqlite3.Connection, provider_name: str, cache_key: str) -> Optional[List[SearchResult]]:
    row = conn.execute(
        "SELECT response_json FROM provider_cache WHERE provider=? AND cache_key=?",
        (provider_name, cache_key),
    ).fetchone()
    if not row:
        return None
    try:
        raw = json.loads(str(row["response_json"] or "[]"))
        if not isinstance(raw, list):
            return None
        return [_result_from_dict(x) for x in raw if isinstance(x, dict)]
    except Exception:
        return None


def _summarize_attempts(attempts: Sequence[Mapping[str, Any]], dispositions: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    def has_status(prefix: str) -> int:
        return sum(1 for a in attempts if str(a.get("status") or "").startswith(prefix))
    return {
        "providers_total": len(attempts),
        # One provider/file evaluation (not one HTTP call).  HTTP calls are the
        # raw_request_count / direct_http_requests / retry_http_requests fields.
        "provider_attempts": sum(1 for a in attempts if a.get("status") not in ("unavailable", "skipped_offline")),
        "network_attempts": sum(1 for a in attempts if a.get("network_attempted")),
        "network_files": sum(1 for a in attempts if a.get("network_attempted")),
        "raw_request_count": sum(int(a.get("raw_request_count", a.get("request_count", 0)) or 0) for a in attempts),
        "direct_http_requests": sum(int(a.get("direct_http_requests", 0) or 0) for a in attempts),
        "retry_http_requests": sum(int(a.get("retry_http_requests", 0) or 0) for a in attempts),
        "provider_invocations": sum(int(a.get("provider_invocations", 0) or 0) for a in attempts),
        "budget_exhausted": sum(1 for a in attempts if a.get("budget_exhausted")),
        "cache_hits": sum(1 for a in attempts if a.get("cache_hit")),
        "providers_unavailable": has_status("unavailable"),
        "providers_skipped_offline": has_status("skipped_offline"),
        "providers_no_match": has_status("no_match"),
        "provider_errors": has_status("error"),
        "offline_cache_misses": has_status("offline_cache_miss"),
        "candidates_evaluated": len(dispositions),
        "accepted_or_would_accept": sum(1 for d in dispositions if d.get("status") in ("accepted", "dry_run")),
        "rejected": sum(1 for d in dispositions if d.get("status") == "rejected"),
        "blocked": sum(1 for d in dispositions if d.get("status") in ("blocked", "held")),
        "advisory_hints": 0,
        "persisted_fields": sorted({str(f) for d in dispositions for f in (d.get("persisted_fields") or [])}),
    }


def direct_search_research(
    db: V3Database,
    file_id: str,
    providers: Sequence[Any],
    *,
    permissions: Optional[SourcePermissions] = None,
    allow_network: bool = False,
    dry_run: bool = True,
    config: Any = None,
    max_retries: int = 2,
    run_id: Optional[str] = None,
    record_run: bool = True,
    sleep_fn: Optional[Callable[[float], None]] = None,
    retry_delay: float = 0.05,
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    fid = str(file_id or "").strip()
    started_utc = utc_iso()
    permissions = permissions if permissions is not None else (
        SourcePermissions.from_config(config) if config is not None else SourcePermissions.default()
    )
    attempts: List[Dict[str, Any]] = []
    advisory_hints: List[Dict[str, Any]] = []
    terminal_reasons: List[str] = []
    cache_writes: List[Tuple[str, str, List[Dict[str, Any]]]] = []
    pending: List[Tuple[Dict[str, Any], SearchResult]] = []
    candidates_for_eval: List[Tuple[SearchResult, bool, str]] = []
    query: Dict[str, Any] = {}
    file_row: Optional[Dict[str, Any]] = None
    before_decisions: Dict[str, Any] = {}
    resolved_payload: Optional[Dict[str, Any]] = None

    with db.reader() as rconn:
        file_row = _load_file(rconn, fid)
        if not file_row:
            return {
                "file_id": fid, "resolver_version": RESOLVER_VERSION, "research_engine_version": RESEARCH_ENGINE_VERSION,
                "status": "held", "terminal_reason": "unknown_file_id", "attempts": [], "dispositions": [],
                "dry_run": bool(dry_run), "network_allowed": bool(allow_network), "persist": not dry_run,
                "query": {}, "completed_utc": utc_iso(), "summary": {"providers_total": 0, "provider_attempts": 0, "candidates_evaluated": 0},
            }
        rec = rconn.execute(
            """SELECT r.recording_id, r.artist, r.title, r.version, r.isrc, r.duration
               FROM recordings r JOIN file_recordings fr ON fr.recording_id=r.recording_id
               WHERE fr.file_id=? ORDER BY fr.rowid LIMIT 1""",
            (fid,),
        ).fetchone()
        rec_row = dict(rec) if rec else {}
        identity_isrc = str(file_row.get("embedded_isrc") or rec_row.get("isrc") or "").strip()
        if identity_isrc:
            file_row = {**file_row, "identity_isrc": identity_isrc}
        query = {
            "artist": str(file_row.get("embedded_artist") or "").strip(),
            "title": str(file_row.get("embedded_title") or "").strip(),
            "version": _query_version(file_row),
            "isrc": identity_isrc,
            "duration": file_row.get("duration"),
            "recording_id": rec_row.get("recording_id") or "",
        }
        before_decisions = _decision_snapshot(rconn, fid)
        identity = {
            "file_id": fid,
            "artist": query["artist"],
            "title": query["title"],
            "version": query["version"],
            "isrc": query["isrc"],
            "duration": query["duration"],
            "recording_id": query["recording_id"],
            "embedded_version_raw": str(file_row.get("embedded_version") or ""),
        }
        if not query["artist"] or not query["title"]:
            for provider in providers:
                attempts.append({
                    "provider": _provider_name(provider), "status": "not_attempted",
                    "terminal_reason": "missing_identity_for_exact_query", "network_attempted": False,
                    "cache_hit": False, "request_count": 0,
                })
            return {
                "file_id": fid, "resolver_version": RESOLVER_VERSION, "research_engine_version": RESEARCH_ENGINE_VERSION,
                "identity": identity, "query": query, "status": "held",
                "terminal_reason": "missing_identity_for_exact_query", "attempts": attempts,
                "dispositions": [], "advisory_hints": [], "exact_match_scope": {"require_title_artist": True, "require_version": True, "duration_role": "supporting_only"},
                "before_decisions": before_decisions, "after_decisions": before_decisions,
                "dry_run": bool(dry_run), "network_allowed": bool(allow_network), "persist": not dry_run,
                "summary": {"providers_total": len(attempts), "provider_attempts": 0, "candidates_evaluated": 0},
                "completed_utc": utc_iso(),
            }

        for provider in providers:
            pname = _provider_name(provider)
            bind = getattr(provider, "bind_cache", None)
            if callable(bind):
                try:
                    bind(rconn)
                except Exception:
                    pass
            cache_key = stable_fingerprint("direct_search", pname, query)
            cached_results: Optional[List[SearchResult]] = None
            cache_hit = False
            cache_source = ""
            if _cache_allowed(provider, config):
                try:
                    cached_results = _read_direct_cache(rconn, pname, cache_key)
                except Exception:
                    cached_results = None
            if cached_results is not None:
                cache_hit = True
                cache_source = "v3_direct_cache"
                for result in cached_results:
                    candidates_for_eval.append((result, True, cache_source))
                attempts.append({
                    "provider": pname, "family": getattr(provider, "source_family", ""),
                    "status": "cache_hit", "terminal_reason": "cache_reused",
                    "cache_hit": True, "cache_source": cache_source,
                    "network_attempted": False, "request_count": 0, "retries": 0,
                    "lookup_result": "cache_hit" if cached_results else "cache_hit_no_match",
                    "candidate_count": len(cached_results),
                })
                if not cached_results:
                    terminal_reasons.append(f"{pname}:cache_hit_no_match")
                continue

            avail, why, avail_diag = _availability(provider, config)
            if not avail:
                attempts.append({
                    "provider": pname, "family": getattr(provider, "source_family", ""),
                    "status": "unavailable", "available": False, "terminal_reason": why or "unavailable",
                    "reason": why or "unavailable",
                    "blockers": list(avail_diag.get("blockers") or []),
                    "credentials": dict(avail_diag.get("credentials") or {}),
                    "cache_hit": False, "network_attempted": False, "request_count": 0, "retries": 0,
                    "lookup_result": "not_attempted_unavailable",
                })
                terminal_reasons.append(f"{pname}:{why or 'unavailable'}")
                continue

            requires_network = bool(getattr(provider, "requires_network", False))
            offline_capable = bool(getattr(provider, "offline_cache_capable", False))
            if requires_network and not allow_network and not offline_capable:
                attempts.append({
                    "provider": pname, "family": getattr(provider, "source_family", ""),
                    "status": "skipped_offline", "available": True,
                    "terminal_reason": "network_not_enabled",
                    "cache_hit": False, "network_attempted": False, "request_count": 0, "retries": 0,
                    "lookup_result": "not_attempted_offline",
                })
                terminal_reasons.append(f"{pname}:network_not_enabled")
                continue

            results: List[SearchResult] = []
            error = ""
            retry_after = ""
            retries = 0
            provider_invocations = 0
            attempt_trace: List[Dict[str, Any]] = []
            last_underlying_error = ""
            req_before = int(getattr(provider, "request_count", 0) or 0)
            for attempt_idx in range(max_retries + 1):
                provider_invocations += 1
                reset = getattr(provider, "reset_run_diagnostics", None)
                if callable(reset):
                    try:
                        reset()
                    except Exception:
                        pass
                req_attempt_before = int(getattr(provider, "request_count", 0) or 0)
                attempt_error = ""
                retryable = False
                try:
                    results = list(provider.search_exact(
                        query["artist"], query["title"], query["version"], query["isrc"],
                        allow_network=allow_network,
                    ) or [])
                    error = ""
                    attempt_trace.append({
                        "attempt": attempt_idx + 1,
                        "kind": "direct" if attempt_idx == 0 else "retry",
                        "error": "", "retryable": False,
                        "http_requests": max(0, int(getattr(provider, "request_count", 0) or 0) - req_attempt_before),
                    })
                    break
                except ProviderError as exc:
                    attempt_error = str(exc.code or "provider_error")
                    if attempt_error.startswith("rate_limited"):
                        retry_after = attempt_error.split("retry_after=", 1)[1] if "retry_after=" in attempt_error else ""
                        attempt_error = "rate_limited"
                    retryable = bool(getattr(exc, "retryable", False))
                except Exception as exc:  # noqa: BLE001
                    low = f"{type(exc).__name__}:{exc}".lower()
                    if "timeout" in low or "timed out" in low:
                        attempt_error, retryable = "timeout", True
                    elif "rate" in low or "429" in low:
                        attempt_error, retryable = "rate_limited", False
                    elif "auth" in low or "401" in low or "403" in low:
                        attempt_error, retryable = "auth_error", False
                    elif "budget" in low:
                        attempt_error, retryable = "request_budget_exhausted", False
                    else:
                        attempt_error, retryable = f"provider_error:{type(exc).__name__}", False
                attempt_trace.append({
                    "attempt": attempt_idx + 1,
                    "kind": "direct" if attempt_idx == 0 else "retry",
                    "error": attempt_error, "retryable": retryable,
                    "http_requests": max(0, int(getattr(provider, "request_count", 0) or 0) - req_attempt_before),
                })
                if attempt_error and attempt_error != "request_budget_exhausted":
                    last_underlying_error = attempt_error
                error = attempt_error
                if retryable and attempt_idx < max_retries:
                    retries += 1
                    delay = max(0.0, float(retry_delay)) * (2 ** attempt_idx)
                    if delay > 0:
                        (sleep_fn or time.sleep)(delay)
                    continue
                break
            req_count = max(0, int(getattr(provider, "request_count", 0) or 0) - req_before)
            direct_http_requests = int(attempt_trace[0]["http_requests"]) if attempt_trace else 0
            retry_http_requests = sum(int(a["http_requests"]) for a in attempt_trace[1:])
            budget_exhausted = bool(error == "request_budget_exhausted")
            telemetry_extra = {
                "raw_request_count": req_count,
                "direct_http_requests": direct_http_requests,
                "retry_http_requests": retry_http_requests,
                "provider_invocations": provider_invocations,
                "budget_exhausted": budget_exhausted,
                "budget_max_requests": int(getattr(provider, "max_requests", 0) or 0),
                "underlying_error": last_underlying_error if budget_exhausted else error,
                "attempt_errors": [
                    {"attempt": a["attempt"], "kind": a["kind"], "error": a["error"],
                     "retryable": a["retryable"], "http_requests": a["http_requests"]}
                    for a in attempt_trace
                ],
            }
            diagnostics = dict(getattr(provider, "last_diagnostics", {}) or {})
            if diagnostics.get("cache_hit"):
                cache_hit = True
                cache_source = str(diagnostics.get("cache_source") or "provider_cache")
            elif cache_hit is False and diagnostics.get("cache_source"):
                cache_source = str(diagnostics.get("cache_source"))

            if error:
                attempts.append({
                    "provider": pname, "family": getattr(provider, "source_family", ""),
                    "status": "error", "available": True, "terminal_reason": error, "error": error,
                    "retry_after": retry_after,
                    "cache_hit": cache_hit, "cache_source": cache_source,
                    "network_attempted": bool(diagnostics.get("network_attempted", allow_network and requires_network)) or req_count > 0,
                    "request_count": req_count, "retries": retries,
                    "lookup_result": diagnostics.get("lookup_result") or "error",
                    "blockers": list(avail_diag.get("blockers") or []),
                    **telemetry_extra,
                })
                reason_suffix = ""
                if last_underlying_error and budget_exhausted:
                    reason_suffix = f" (last_http_error={last_underlying_error}; raw_http_requests={req_count}; budget={telemetry_extra['budget_max_requests']})"
                terminal_reasons.append(f"{pname}:{error}{reason_suffix}")
                continue

            lookup_result = str(diagnostics.get("lookup_result") or ("exact_track_hit" if results else "no_exact_match"))
            network_attempted = bool(diagnostics.get("network_attempted", allow_network and requires_network and not cache_hit))
            artist_hits = list(diagnostics.get("artist_hits") or [])
            artist_genres = list(diagnostics.get("artist_genres") or [])
            rejected = dict(diagnostics.get("rejected") or {})
            status = "ok"
            if results:
                status = "ok"
            elif diagnostics.get("offline_cache_miss") or lookup_result in ("offline_cache_miss_no_network", "local_cache_miss_no_network", "offline_no_network"):
                status = "offline_cache_miss"
            else:
                status = "no_match"
            attempt_entry: Dict[str, Any] = {
                "provider": pname, "family": getattr(provider, "source_family", ""),
                "status": status, "available": True,
                "terminal_reason": lookup_result,
                "cache_hit": bool(cache_hit), "cache_source": cache_source,
                "network_attempted": bool(network_attempted) or req_count > 0,
                "request_count": req_count, "retries": retries,
                "lookup_result": lookup_result,
                "candidate_count": len(results),
                "artist_hits": artist_hits,
                "artist_hints": artist_genres,
                "rejected": rejected,
                "negative_cache_hit": bool(diagnostics.get("negative_cache_hit")),
                **telemetry_extra,
            }
            if artist_genres and (lookup_result == "artist_found_no_exact_track" or not results):
                advisory_hints.append({
                    "provider": pname, "source_family": getattr(provider, "source_family", ""),
                    "lookup_result": lookup_result,
                    "artist_hits": artist_hits, "artist_genres": artist_genres,
                    "advisory_only": True,
                    "note": "Artist-level HDRR hint only; never invents or accepts a recording match.",
                })
            attempts.append(attempt_entry)
            if not results:
                terminal_reasons.append(f"{pname}:{lookup_result}")
            for result in results:
                candidates_for_eval.append((result, bool(cache_hit), cache_source))
            if not dry_run and results is not None and _cache_allowed(provider, config):
                # Persist cache entries only for successful lookups in opt-in persist mode.
                cache_writes.append((pname, cache_key, [_dump_result(r) for r in results]))

    # Evaluate candidates outside the reader/writer lifecycle, then persist atomically if requested.
    dispositions: List[Dict[str, Any]] = []
    if dry_run:
        for result, cache_hit, cache_source in candidates_for_eval:
            ev = evaluate_search_result(file_row, result, permissions)
            disp = {k: v for k, v in ev.items() if k != "persistable"}
            disp["cache_hit"] = bool(cache_hit)
            disp["cache_source"] = cache_source
            if ev.get("status") == "eligible":
                disp["status"] = "dry_run"
                disp["reason"] = "dry_run_candidate_not_persisted"
                disp["would_persist_fields"] = sorted({str(x["field"]) for x in ev.get("persistable") or []})
            elif ev.get("status") == "rejected":
                disp["status"] = "rejected"
                disp["persisted_fields"] = []
            else:
                disp["status"] = "blocked"
                disp["persisted_fields"] = []
            dispositions.append(disp)
        after_decisions = before_decisions
        would = any(d.get("status") == "dry_run" for d in dispositions)
        if would:
            status = "preview"
            terminal = "dry_run_candidates_ready_not_persisted"
        else:
            status = "held"
            disp_reasons = sorted({str(d.get("reason") or d.get("status")) for d in dispositions if d.get("reason") or d.get("status")})
            terminal = "; ".join(disp_reasons or terminal_reasons) or "no_match_from_configured_providers"
    else:
        with db.writer() as wconn:
            for result, cache_hit, cache_source in candidates_for_eval:
                ev = evaluate_search_result(file_row, result, permissions)
                disp = _persist_evaluated(wconn, file_row, result, ev)
                disp["cache_hit"] = bool(cache_hit)
                disp["cache_source"] = cache_source
                dispositions.append(disp)
            for pname, cache_key, payload in cache_writes:
                wconn.execute(
                    """INSERT OR REPLACE INTO provider_cache(provider, cache_key, response_json, created_utc, ttl_seconds)
                       VALUES (?,?,?,?,86400)""",
                    (pname, cache_key, json.dumps(payload, default=str), utc_iso()),
                )
            if any(d.get("status") == "accepted" for d in dispositions):
                resolved_payload = resolve_file(wconn, fid, permissions=permissions, persist=True, actor="direct_search")
            after_decisions = _decision_snapshot(wconn, fid)
            accepted_count = sum(1 for d in dispositions if d.get("status") == "accepted")
            if accepted_count:
                final_states = {f: str((resolved_payload or {}).get("fields", {}).get(f, {}).get("state") or after_decisions.get(f, {}).get("state") or "") for f in FIELDS}
                if any(s in ("accepted", "verified") for s in final_states.values()):
                    status = "resolved"
                    terminal = "resolved_with_evidence"
                else:
                    status = "held"
                    terminal = "evidence_recorded_no_accepted_field"
            else:
                status = "held"
                disp_reasons = sorted({str(d.get("reason") or d.get("status")) for d in dispositions if d.get("reason") or d.get("status")})
                terminal = "; ".join(disp_reasons or terminal_reasons) or "no_eligible_evidence"
            summary = _summarize_attempts(attempts, dispositions)
            summary["advisory_hints"] = len(advisory_hints)
            summary["changed_fields"] = len((resolved_payload or {}).get("changes") or [])
            summary["files_with_changes"] = 1 if (resolved_payload or {}).get("changes") else 0
            summary["persist"] = True
            # Journal durable run metadata only in persist mode.
            if record_run or run_id:
                run_id = run_id or f"research-{utc_now().strftime('%Y%m%dT%H%M%S')}-{stable_fingerprint(fid, terminal, utc_iso())[:8]}"
                if _table_exists(wconn, "research_journal"):
                    disps_by_provider: Dict[str, List[Dict[str, Any]]] = {}
                    for d in dispositions:
                        disps_by_provider.setdefault(str(d.get("provider") or ""), []).append(d)
                    if attempts:
                        for att in attempts:
                            detail = {"attempt": att, "dispositions": disps_by_provider.get(str(att.get("provider") or ""), [])}
                            wconn.execute(
                                """INSERT INTO research_journal(run_id, file_id, provider, status, reason, cache_hit,
                                   network_attempted, request_count, identity_score, detail_json, created_utc)
                                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    run_id, fid, str(att.get("provider") or ""), str(att.get("status") or ""),
                                    str(att.get("terminal_reason") or att.get("error") or ""),
                                    1 if att.get("cache_hit") else 0, 1 if att.get("network_attempted") else 0,
                                    int(att.get("request_count") or 0), None, canonical_json(detail), utc_iso(),
                                ),
                            )
                    else:
                        wconn.execute(
                            """INSERT INTO research_journal(run_id, file_id, provider, status, reason, cache_hit,
                               network_attempted, request_count, identity_score, detail_json, created_utc)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (run_id, fid, "", status, terminal, 0, 0, 0, None, canonical_json({"dispositions": dispositions}), utc_iso()),
                        )
                if record_run and _table_exists(wconn, "research_runs"):
                    wconn.execute(
                        """INSERT OR REPLACE INTO research_runs(run_id, mode, dry_run, network_allowed, started_utc,
                           completed_utc, file_count, summary_json) VALUES (?,?,?,?,?,?,?,?)""",
                        (
                            run_id, str(mode or ("persist" if not dry_run else "offline")), 0, 1 if allow_network else 0,
                            started_utc, utc_iso(), 1, canonical_json({"status": status, "terminal_reason": terminal, "summary": summary}),
                        ),
                    )
    summary = _summarize_attempts(attempts, dispositions)
    summary["advisory_hints"] = len(advisory_hints)
    summary["changed_fields"] = len((resolved_payload or {}).get("changes") or [])
    summary["files_with_changes"] = 1 if (resolved_payload or {}).get("changes") else 0
    summary["persist"] = not dry_run
    summary["mode"] = str(mode or "")
    return {
        "file_id": fid,
        "resolver_version": RESOLVER_VERSION,
        "research_engine_version": RESEARCH_ENGINE_VERSION,
        "identity": identity,
        "query": query,
        "exact_match_scope": {"require_title_artist": True, "require_version": True, "duration_role": "supporting_only", "no_query_field_fallback": True},
        "attempts": attempts,
        "dispositions": dispositions,
        "advisory_hints": advisory_hints,
        "provider_telemetry": attempts,
        "status": status,
        "terminal_reason": terminal,
        "dry_run": bool(dry_run),
        "network_allowed": bool(allow_network),
        "persist": not dry_run,
        "mode": str(mode or ""),
        "run_id": run_id if not dry_run else None,
        "before_decisions": before_decisions,
        "after_decisions": after_decisions,
        "resolved": resolved_payload,
        "summary": summary,
        "completed_utc": utc_iso(),
    }
