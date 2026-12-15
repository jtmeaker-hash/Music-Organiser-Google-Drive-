"""Serper-first universal metadata recovery workflow (v2.2.10 candidate).

Read-only toward Google Sheets and Google Drive. Does not call AI or acoustic analysis. The
production SQLite database is read with the normal read-only helpers; accepted evidence is
passed through the existing resolver and shared field contract. Normal research can consume
Serper evidence under the explicit ``SERPER_ENABLED`` feature flag (see
``serper_candidates_for_track``).

Credits are counted per individual query, never per HTTP batch. Reported credits, local
estimates and uncertain (possibly billed) charges are tracked separately. No remaining account
balance is invented because the verified API does not expose one.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..models import Candidate
from ..providers.base import canonical_provider_family
from ..providers.serper import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_GL,
    DEFAULT_HL,
    DEFAULT_NUM,
    SerperClient,
    SerperCreditBudget,
    resolve_serper_credential,
)
from .camelot import canonical_camelot
from .catalogue_authority import recording_identity, resolve_field
from .exports import resolve_export_dir, write_export_pair
from .field_contract import (
    HOLD_MANUAL_LOCK,
    HOLD_PROVIDER_TERMS,
    OUTCOME_WRITE,
    evaluate_change,
    load_field_authority,
)
from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre
from .library_authority import load_authority_records
from .library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_UNKNOWN,
    normalise_membership_role,
)
from .licensing import (
    SERPER_DISCOVERED_FAMILIES,
    is_provider_field_permitted,
    serper_retention_permitted,
    serper_targeted_query_domains,
    source_permissions_report,
    source_use_permissions,
)
from .matcher import extract_version_tokens, format_display_bpm, norm
from .rules import WEB_EXACT_VERIFICATION, field_decision
from .serper_extract import (
    FIELD_GROUPS,
    FIELD_INVENTORY_BY_NAME,
    FIELD_NAMES,
    NON_WEB_FIELDS,
    SERPER_EXTRACT_VERSION,
    SHEET_WRITABLE_FIELDS,
    build_query,
    build_refinement_queries,
    build_targeted_query,
    canonical_identity,
    classify_source,
    extract_from_response,
    inventory_report,
    minimize_evidence_for_transient,
)

SERPER_WORKFLOW_VERSION = "v2.2.10_serper_universal_v1"
DEFAULT_POSITIVE_TTL_SECONDS = 7 * 86400
DEFAULT_NEGATIVE_TTL_SECONDS = 1 * 86400
DEFAULT_CUMULATIVE_CREDIT_CAP = 6
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class SerperBudgetError(RuntimeError):
    """Raised when the durable cumulative credit store cannot be read or validated."""


class SerperBudgetStore:
    """Durable per-benchmark cumulative credit budget outside the export directories.

    A fresh ``--export-dir`` or a new run ID must never reset an approved cumulative budget. The
    store lives under the config directory (override with ``SERPER_BUDGET_FILE``) and records
    reported, estimated and uncertain charges plus reconciled manual probes.
    """

    VERSION = "v2.2.10_serper_budget_v1"

    def __init__(self, config: Any = None, *, path: Optional[pathlib.Path | str] = None, benchmark: Optional[str] = None) -> None:
        override = ""
        getter = getattr(config, "get", None)
        if callable(getter):
            override = str(getter("SERPER_BUDGET_FILE", "") or "").strip()
        base = getattr(config, "config_dir", None) or os.getcwd()
        chosen = path or override or (pathlib.Path(str(base)) / "serper_budget.json")
        self.path = pathlib.Path(chosen).expanduser()
        self.benchmark = str(benchmark or getattr(config, "serper_budget_benchmark", "owner_pilot") or "owner_pilot").strip() or "owner_pilot"
        if config is not None:
            cap = int(getattr(config, "serper_cumulative_cap", DEFAULT_CUMULATIVE_CREDIT_CAP))
        else:
            cap = DEFAULT_CUMULATIVE_CREDIT_CAP
        self.default_cap = max(0, cap)

    def _fresh(self) -> Dict[str, Any]:
        return {
            "version": self.VERSION,
            "benchmark": self.benchmark,
            "cap": self.default_cap,
            "reported_credits": 0,
            "estimated_credits": 0,
            "uncertain_credits": 0,
            "manual_probes": [],
            "runs": [],
            "updated_utc": "",
        }

    def load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return self._fresh()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SerperBudgetError(f"budget store unreadable: {type(exc).__name__}") from exc
        if not isinstance(data, dict):
            raise SerperBudgetError("budget store is not a JSON object")
        out = self._fresh()
        stored_benchmark = str(data.get("benchmark") or self.benchmark)
        if stored_benchmark and stored_benchmark != self.benchmark:
            raise SerperBudgetError(
                f"budget store belongs to benchmark '{stored_benchmark}', not '{self.benchmark}'"
            )
        out["benchmark"] = stored_benchmark
        for key in ("version", "updated_utc"):
            if data.get(key):
                out[key] = str(data.get(key))
        for key in ("cap", "reported_credits", "estimated_credits", "uncertain_credits"):
            raw = data.get(key, out[key])
            if isinstance(raw, bool):
                raise SerperBudgetError(f"budget store field {key} invalid")
            try:
                out[key] = max(0, int(raw))
            except (TypeError, ValueError) as exc:
                raise SerperBudgetError(f"budget store field {key} invalid") from exc
        probes = data.get("manual_probes") or []
        runs = data.get("runs") or []
        out["manual_probes"] = [dict(p) for p in probes if isinstance(p, dict)] if isinstance(probes, list) else []
        out["runs"] = [dict(r) for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
        return out

    def save(self, data: Mapping[str, Any]) -> None:
        payload = dict(data)
        payload["version"] = self.VERSION
        payload["benchmark"] = self.benchmark
        payload["updated_utc"] = _utc_now()
        _atomic_write_text(self.path, json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n")

    @staticmethod
    def manual_probe_total(data: Mapping[str, Any]) -> int:
        total = 0
        for probe in data.get("manual_probes") or []:
            if not isinstance(probe, dict):
                continue
            try:
                total += max(0, int(probe.get("credits") or 0))
            except (TypeError, ValueError):
                continue
        return total

    @classmethod
    def committed(cls, data: Mapping[str, Any]) -> int:
        return (
            int(data.get("reported_credits") or 0)
            + int(data.get("estimated_credits") or 0)
            + int(data.get("uncertain_credits") or 0)
            + cls.manual_probe_total(data)
        )

    @classmethod
    def remaining(cls, data: Mapping[str, Any]) -> int:
        return max(0, int(data.get("cap") or 0) - cls.committed(data))

    def snapshot(self) -> Dict[str, Any]:
        data = self.load()
        return {
            "version": self.VERSION,
            "path": str(self.path),
            "benchmark": data.get("benchmark") or self.benchmark,
            "cap": int(data.get("cap") or 0),
            "reported_credits": int(data.get("reported_credits") or 0),
            "estimated_credits": int(data.get("estimated_credits") or 0),
            "uncertain_credits": int(data.get("uncertain_credits") or 0),
            "manual_probe_credits": self.manual_probe_total(data),
            "manual_probes": list(data.get("manual_probes") or []),
            "committed_credits": self.committed(data),
            "remaining_credits": self.remaining(data),
            "runs_recorded": len(data.get("runs") or []),
            "updated_utc": data.get("updated_utc") or "",
        }

    def record_run(
        self,
        *,
        run_id: str,
        reported_delta: int,
        estimated_delta: int,
        uncertain_delta: int,
        queries_sent: int = 0,
        note: str = "",
    ) -> Dict[str, Any]:
        data = self.load()
        r = max(0, int(reported_delta))
        e = max(0, int(estimated_delta))
        u = max(0, int(uncertain_delta))
        data["reported_credits"] = int(data.get("reported_credits") or 0) + r
        data["estimated_credits"] = int(data.get("estimated_credits") or 0) + e
        data["uncertain_credits"] = int(data.get("uncertain_credits") or 0) + u
        data.setdefault("runs", []).append(
            {
                "run_id": str(run_id),
                "utc": _utc_now(),
                "reported_delta": r,
                "estimated_delta": e,
                "uncertain_delta": u,
                "queries_sent": int(queries_sent or 0),
                "note": str(note or "")[:200],
            }
        )
        self.save(data)
        return self.snapshot()

    def record_manual_probe(self, label: str, credits: int, *, note: str = "") -> Dict[str, Any]:
        data = self.load()
        probe = {
            "label": str(label or "manual_probe").strip()[:120] or "manual_probe",
            "credits": max(0, int(credits)),
            "note": str(note or "")[:200],
            "utc": _utc_now(),
        }
        data.setdefault("manual_probes", []).append(probe)
        self.save(data)
        return self.snapshot()

    def set_cap(self, cap: int) -> Dict[str, Any]:
        data = self.load()
        data["cap"] = max(0, int(cap))
        self.save(data)
        return self.snapshot()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_iso(ts: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _atomic_write_text(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


class SerperLedger:
    """Persistent cache, ledger and per-run checkpoint outside the production database."""

    def __init__(self, directory: pathlib.Path | str) -> None:
        self.dir = pathlib.Path(directory)
        self.cache_path = self.dir / "serper_cache.json"
        self.ledger_path = self.dir / "serper_ledger.jsonl"

    def load_cache(self) -> Dict[str, Dict[str, Any]]:
        if not self.cache_path.exists():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_cache(self, cache: Mapping[str, Any]) -> None:
        _atomic_write_text(self.cache_path, json.dumps(cache, indent=2, sort_keys=True, default=str) + "\n")

    @staticmethod
    def compute_cache_key(
        *,
        query: str,
        gl: str = DEFAULT_GL,
        hl: str = DEFAULT_HL,
        num: int = DEFAULT_NUM,
        policy_version: str = SERPER_EXTRACT_VERSION,
        provider: str = "serper",
    ) -> str:
        normalized_query = " ".join(str(query or "").replace("\u00a0", " ").split()).casefold()
        return _sha256_obj(
            {
                "provider": provider,
                "q": normalized_query,
                "gl": str(gl or DEFAULT_GL).lower(),
                "hl": str(hl or DEFAULT_HL).lower(),
                "num": int(num),
                "policy_version": policy_version,
            }
        )

    def get_cached(
        self,
        key: str,
        *,
        now_utc: Optional[datetime] = None,
        allow_stale: bool = False,
        cache: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        data = cache if cache is not None else self.load_cache()
        entry = data.get(key)
        if not isinstance(entry, dict):
            return None
        if allow_stale:
            return entry
        cached_at = _parse_iso(str(entry.get("cached_utc") or ""))
        if cached_at is None:
            return None
        now = now_utc or datetime.now(timezone.utc)
        ttl = int(entry.get("ttl_seconds") or 0)
        if ttl <= 0:
            return None
        if now - cached_at > timedelta(seconds=ttl):
            return None
        return entry

    def put_cached(self, key: str, entry: Mapping[str, Any], *, cache: Dict[str, Dict[str, Any]]) -> None:
        cache[key] = dict(entry)
        self.save_cache(cache)

    def append_ledger(self, record: Mapping[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(record), sort_keys=True, default=str) + "\n")

    def checkpoint_path(self, run_id: str) -> pathlib.Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(run_id or "").strip()) or "serper_run"
        return self.dir / f"checkpoint_{safe}.json"

    def load_checkpoint(self, run_id: str) -> Dict[str, Any]:
        path = self.checkpoint_path(run_id)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_checkpoint(self, run_id: str, payload: Mapping[str, Any]) -> pathlib.Path:
        path = self.checkpoint_path(run_id)
        _atomic_write_text(path, json.dumps(dict(payload), indent=2, sort_keys=True, default=str) + "\n")
        return path


def _safe_csv_cell(value: Any) -> str:
    s = "" if value is None else str(value)
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def _parse_field_filter(fields: Any) -> Set[str]:
    raw = str(fields or "all").strip().lower()
    if raw in ("all", ""):
        return set(FIELD_NAMES)
    raw_alias = raw.replace("-", "_")
    if raw_alias in FIELD_GROUPS:
        return set(FIELD_GROUPS[raw_alias])
    out: Set[str] = set()
    for token in re.split(r"[,\s]+", raw):
        token = token.strip().replace("-", "_")
        if not token:
            continue
        if token in FIELD_GROUPS:
            out.update(FIELD_GROUPS[token])
        elif token in FIELD_INVENTORY_BY_NAME:
            out.add(token)
    return out


def _candidate_existing_values(track: Any, candidates: Sequence[Candidate]) -> Dict[str, str]:
    """Existing catalogue values from stored candidates/local metadata for evidence-only fields."""
    meta = getattr(track, "metadata", None)
    values: Dict[str, str] = {}
    if meta is not None:
        values["artist"] = str(meta.artist or "").strip()
        values["title"] = str(meta.title or "").strip()
        if str(meta.title or "").strip():
            values["version"] = "present"
        values["isrc"] = str(meta.isrc or "").strip()
        try:
            if float(meta.duration or 0.0) > 0:
                values["duration"] = str(meta.duration)
        except (TypeError, ValueError):
            pass
    for cand in candidates or []:
        smeta = getattr(cand, "source_metadata", None) or {}
        if not values.get("label"):
            labels = getattr(cand, "labels", None) or []
            if labels:
                values["label"] = str(labels[0])
            elif smeta.get("label"):
                values["label"] = str(smeta["label"])
        if not values.get("isrc") and getattr(cand, "isrc", None):
            values["isrc"] = str(cand.isrc)
        if not values.get("release_date"):
            if smeta.get("release_date"):
                values["release_date"] = str(smeta["release_date"])
        if not values.get("release_year"):
            if getattr(cand, "release_year", None):
                values["release_year"] = str(cand.release_year)
            elif smeta.get("release_year"):
                values["release_year"] = str(smeta["release_year"])
        if not values.get("release_title") and smeta.get("release_title"):
            values["release_title"] = str(smeta["release_title"])
        if not values.get("catalogue_number") and smeta.get("catalogue_number"):
            values["catalogue_number"] = str(smeta["catalogue_number"])
        if not values.get("duration") and getattr(cand, "duration", None):
            values["duration"] = str(cand.duration)
        if not values.get("genre"):
            for g in getattr(cand, "genre", None) or []:
                if canonical_genre(g):
                    values["genre"] = canonical_genre(g)
                    break
        if not values.get("subgenre"):
            for g in getattr(cand, "genre", None) or []:
                if canonical_subgenre(g):
                    values["subgenre"] = canonical_subgenre(g)
                    break
    return values


def _readonly_db_view(db: Any) -> Any:
    """Open an independent mode=ro view when given a writable Database.

    Authority loading must never seed default artist rules (an INSERT) during a read-only
    recovery plan, even when the caller passes a normal writable Database instance.
    """
    if bool(getattr(db, "read_only", False)):
        return db
    db_path = getattr(db, "db_path", None)
    if not db_path:
        return db
    try:
        from ..db import Database

        if pathlib.Path(db_path).exists():
            return Database(db_path, initialize=False, read_only=True)
    except Exception:  # noqa: BLE001 - fall back to the caller's read-only queries
        pass
    return db


def _serper_durable_sources(config: Any) -> List[str]:
    out: List[str] = []
    for fam in SERPER_DISCOVERED_FAMILIES:
        decisions = source_use_permissions(fam, config).get("decisions") or {}
        if (decisions.get("durable_db_write") or {}).get("permitted"):
            out.append(fam)
    return out


def select_serper_tracks(
    db: Any,
    config: Any,
    *,
    fields: str = "all",
    scope: str = "all",
    limit: int = 10,
    file_ids: Optional[Sequence[str]] = None,
    include_disputed: bool = False,
) -> Dict[str, Any]:
    """Select identity-verified tracks with missing/disputed catalogue fields (read-only)."""
    requested_group = _parse_field_filter(fields)
    read_db = _readonly_db_view(db)
    authority_bundle = load_authority_records(read_db, config, scope=scope)
    records = list(authority_bundle.get("tracks") or [])
    cleared_families_set = set(authority_bundle.get("cleared_families") or [])
    targeted_domains = serper_targeted_query_domains(config) if "tunebat" in cleared_families_set else ()
    track_objs = {t.file_id: t for t in read_db.get_all_tracks(live_only=False)}
    explicit = {str(f).strip() for f in (file_ids or []) if str(f).strip()}
    if explicit:
        records = [r for r in records if str(r.get("file_id")) in explicit]
    eligible: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    selected: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    for rec in records:
        fid = str(rec.get("file_id") or "")
        if not fid or fid in seen_ids:
            continue
        seen_ids.add(fid)
        track = track_objs.get(fid)
        if track is None:
            held.append({"file_id": fid, "reason": "file_id_not_found_in_db"})
            continue
        mem = rec.get("membership") or {}
        role = str(mem.get("role") or MEMBERSHIP_UNKNOWN)
        if role in (MEMBERSHIP_CONFLICT, MEMBERSHIP_UNKNOWN, "unknown", "conflict"):
            held.append({"file_id": fid, "reason": f"membership_{role}"})
            continue
        if rec.get("quarantined"):
            held.append({"file_id": fid, "reason": "quarantined_content"})
            continue
        if not rec.get("identity_verified"):
            held.append({"file_id": fid, "reason": "unresolved_or_stale_identity"})
            continue
        meta = track.metadata
        identity = canonical_identity(meta.artist, meta.title)
        if not identity.get("artist_norm") or not identity.get("base_norm"):
            held.append({"file_id": fid, "reason": "unresolved_or_stale_identity"})
            continue
        candidates = read_db.get_candidates(fid)
        existing_extra = _candidate_existing_values(track, candidates)
        fields_in = rec.get("fields") or {}
        field_info: Dict[str, Dict[str, Any]] = {}
        missing_fields: List[str] = []
        disputed_fields: List[str] = []
        locked_fields: List[str] = []
        for fname in requested_group:
            if fname not in FIELD_INVENTORY_BY_NAME:
                continue
            info: Dict[str, Any] = {"field": fname, "missing": False, "disputed": False, "locked": False, "existing_value": ""}
            if fname in SHEET_WRITABLE_FIELDS:
                entry = dict(fields_in.get(fname) or {})
                durable = entry.get("durable") or {}
                dur_state = str(durable.get("state") or "").upper()
                lock = entry.get("manual_lock")
                resolved = str(entry.get("resolved_value") or "").strip()
                durable_val = str(durable.get("value") or "").strip()
                usable_durable = dur_state not in ("REVIEW", "REVIEW_HOLD", "CONFLICT", "CONFLICT_REVIEW", "EXISTING_CONFLICT_REVIEW", "REJECTED")
                existing = (durable_val if (durable_val and usable_durable) else "") or resolved
                conflicts = list(entry.get("conflicts") or [])
                info["existing_value"] = existing
                info["manual_lock"] = lock
                info["durable_state"] = dur_state
                info["conflicts"] = conflicts
                info["resolved_value"] = resolved
                info["locked"] = bool(lock) or dur_state in ("USER_LOCKED", "HIGH_LOCKED", "MANUAL_OVERRIDE", "MANUAL")
                info["missing"] = not bool(existing)
                info["disputed"] = bool(conflicts) or dur_state in ("CONFLICT", "CONFLICT_REVIEW", "EXISTING_CONFLICT_REVIEW", "REVIEW")
                if info["locked"]:
                    locked_fields.append(fname)
                    continue
                if info["missing"]:
                    missing_fields.append(fname)
                elif info["disputed"] and include_disputed:
                    disputed_fields.append(fname)
            else:
                existing = str(existing_extra.get(fname) or "")
                if fname == "version":
                    existing = "present" if identity.get("base_norm") else ""
                if fname == "release_year" and not existing and existing_extra.get("release_date"):
                    existing = str(existing_extra.get("release_date"))[:4]
                info["existing_value"] = existing
                info["missing"] = not bool(existing)
                info["disputed"] = False
                if info["missing"]:
                    missing_fields.append(fname)
            field_info[fname] = info

        # If release_date/year are both gaps, do not count duplicate query term; both can be harvested.
        requested_missing = sorted(set(missing_fields))
        requested_disputed = sorted(set(disputed_fields)) if include_disputed else []
        requested = sorted(set(requested_missing) | set(requested_disputed))
        eligible.append({"file_id": fid, "role": normalise_membership_role(role), "requested_fields": requested})
        if not requested:
            held.append({"file_id": fid, "reason": "no_eligible_missing_or_disputed_fields", "locked_fields": locked_fields})
            continue
        if targeted_domains and requested and set(requested).issubset({"bpm", "key"}):
            query = build_targeted_query(identity, requested, cleared_domains=targeted_domains)
        else:
            query = build_query(identity, requested)
        if not query:
            held.append({"file_id": fid, "reason": "empty_query"})
            continue
        selected.append(
            {
                "file_id": fid,
                "role": normalise_membership_role(role),
                "identity": identity,
                "requested_fields": requested,
                "missing_fields": requested_missing,
                "disputed_fields": requested_disputed,
                "locked_fields": locked_fields,
                "field_info": field_info,
                "existing_values": {k: (v.get("existing_value") if isinstance(v, dict) else "") for k, v in field_info.items()},
                "query": query,
                "track": track,
                "candidates": candidates,
            }
        )
    # Explicit allowlist IDs absent from the authority report must still get an explicit reason.
    for fid in sorted(explicit - seen_ids):
        track = track_objs.get(fid)
        if track is None:
            held.append({"file_id": fid, "reason": "file_id_not_found_in_db"})
        elif bool(getattr(track, "quarantined", False)):
            held.append({"file_id": fid, "reason": "quarantined_content"})
        else:
            held.append({"file_id": fid, "reason": "excluded_by_membership_or_authority_scope"})
    selected.sort(key=lambda item: item["file_id"])
    limit_int = max(1, int(limit or 10))
    limited = selected[:limit_int]
    return {
        "version": SERPER_WORKFLOW_VERSION,
        "scope": scope,
        "fields_requested": sorted(requested_group),
        "include_disputed": bool(include_disputed),
        "eligible": len(eligible),
        "eligible_items": eligible[:limit_int],
        "held": held,
        "selected": limited,
        "selected_before_limit": len(selected),
        "limit": limit_int,
        "dropped_by_limit": max(0, len(selected) - len(limited)),
        "cleared_families": list(authority_bundle.get("cleared_families") or []),
        "disabled_families": list(authority_bundle.get("disabled_families") or []),
        "licensing_audit": authority_bundle.get("licensing_audit") or {},
    }


def _safe_query_check(query: str, forbidden: Sequence[str]) -> str:
    """Reject a query that accidentally carries private identifiers or credentials."""
    q = str(query or "")
    lowered = q.casefold()
    for token in forbidden:
        if token and len(str(token).strip()) >= 4 and str(token).strip().casefold() in lowered:
            return "query_contains_private_identifier"
    if re.search(r"(?i)([a-z]:\\|/sdcard/|/storage/|file_id|drive\.google|api[_-]?key|bearer\s+)", q):
        return "query_contains_path_or_credential_marker"
    if len(q) > 300:
        return "query_too_long"
    if "\n" in q or "\r" in q:
        return "query_contains_newline"
    return ""


def candidates_from_extraction(
    extraction: Mapping[str, Any],
    identity: Mapping[str, Any],
    *,
    content_version: str = "",
) -> List[Candidate]:
    """Build standard Candidate rows from accepted extraction evidence (underlying provenance)."""
    by_url: Dict[str, Dict[str, Any]] = {}
    for ev in extraction.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        if ev.get("hold_reason") or not str(ev.get("normalized_value") or "").strip():
            continue
        url = str(ev.get("evidence_url") or "")
        if not url:
            continue
        group = by_url.setdefault(url, {"evidence": [], "source": classify_source(url)})
        group["evidence"].append(ev)
    candidates: List[Candidate] = []
    for url, group in by_url.items():
        evs = group["evidence"]
        src = group["source"]
        fam = str(src.get("source_family") or "unknown")
        bpm_val: Optional[float] = None
        key_val: Optional[str] = None
        genres: List[str] = []
        labels: List[str] = []
        isrc: Optional[str] = None
        duration: Optional[float] = None
        release_year: Optional[int] = None
        smeta: Dict[str, Any] = {
            "evidence_origin": "serper_google_search",
            "serper_transport": "serper",
            "underlying_source_family": fam,
            "underlying_domain": src.get("domain", ""),
            "domain_class": src.get("domain_class", ""),
            "serper_extract_version": SERPER_EXTRACT_VERSION,
            "evidence_url": url,
            "query": extraction.get("query", ""),
            "retrieved_utc": extraction.get("retrieved_utc", ""),
            "evidence": evs,
        }
        for ev in evs:
            field = str(ev.get("field") or "")
            val = str(ev.get("normalized_value") or "").strip()
            if field == "bpm" and format_display_bpm(val):
                bpm_val = float(format_display_bpm(val))
                smeta["raw_bpm"] = ev.get("raw_value", "")
            elif field == "key":
                k = canonical_camelot(val)
                if k:
                    key_val = k
                    smeta["raw_key"] = ev.get("raw_value", "")
            elif field == "genre":
                g = canonical_genre(val)
                if g and g not in genres:
                    genres.append(g)
            elif field == "subgenre":
                sg = canonical_subgenre(val)
                if sg and sg not in genres:
                    genres.append(sg)
            elif field == "label":
                if val and val not in labels:
                    labels.append(val)
                    smeta["label"] = val
            elif field == "isrc":
                isrc = val
                smeta["isrc_validation"] = ev.get("identity_note", "format_validated_only_not_identity_proof")
            elif field == "duration":
                try:
                    duration = float(val)
                except ValueError:
                    pass
                smeta["published_duration_seconds"] = duration
                smeta["local_duration_authoritative"] = True
            elif field == "release_date":
                smeta["release_date"] = val
                smeta["release_context"] = ev.get("release_context", "")
                smeta["release_date_precision"] = ev.get("precision", "")
            elif field == "release_year":
                try:
                    release_year = int(val)
                except ValueError:
                    pass
                smeta.setdefault("release_date", val)
            elif field == "release_title":
                smeta["release_title"] = val
                smeta["release_type"] = ev.get("release_type", "")
            elif field == "catalogue_number":
                smeta["catalogue_number"] = val
            elif field == "artist":
                smeta["matched_artist"] = val
            elif field == "title":
                smeta["matched_title"] = val
            elif field == "version":
                smeta["matched_version"] = val
        title = str(identity.get("title") or "").strip()
        artist = str(identity.get("artist") or "").strip()
        candidates.append(
            Candidate(
                provider=f"Serper:{fam}",
                title=title,
                artists=[artist] if artist else [],
                duration=duration,
                isrc=isrc,
                bpm=bpm_val,
                key=key_val,
                genre=list(dict.fromkeys(genres)),
                labels=labels,
                url=url,
                verification=WEB_EXACT_VERIFICATION,
                content_version=content_version,
                match_confidence="exact",
                source_family=fam,
                raw_source_genre=list(genres),
                release_year=release_year,
                genre_evidence_kind="recording_specific" if genres else "unknown_provenance",
                source_metadata=smeta,
            )
        )
    return candidates


def _observations_for_field(
    evidence_for_field: Sequence[Mapping[str, Any]],
    identity_ctx: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    observations: List[Dict[str, Any]] = []
    for ev in evidence_for_field:
        ownership = str(ev.get("field_ownership") or (ev.get("matched_identity") or {}).get("field_ownership") or "")
        if ownership in ("recommendation_only_ignored", "ambiguous_hold"):
            continue
        if ev.get("hold_reason") or not ev.get("normalized_value"):
            continue
        observations.append(
            {
                "family": ev.get("source_family") or "unknown",
                "value": ev.get("normalized_value"),
                "confidence": "MEDIUM",
                "url": ev.get("evidence_url") or "",
                "identity": dict(identity_ctx),
            }
        )
    return observations


def _dedupe_evidence(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str, str]] = set()
    for rec in records:
        item = dict(rec)
        key = (
            str(item.get("field") or ""),
            str(item.get("evidence_url") or ""),
            str(item.get("normalized_value") or ""),
            str(item.get("hold_reason") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def evaluate_item_evidence(
    item: Mapping[str, Any],
    extractions: Sequence[Mapping[str, Any]],
    authority_bundle: Mapping[str, Any],
    *,
    cleared_families: Set[str],
    local_meta: Mapping[str, Any],
) -> Dict[str, Any]:
    """Run accepted Serper evidence through the shared resolver and field contract."""
    identity = item["identity"]
    all_evidence = _dedupe_evidence(ev for ex in extractions for ev in (ex.get("evidence") or []))
    conflicts: Dict[str, List[str]] = {}
    for ex in extractions:
        for fname, reasons in (ex.get("conflicts") or {}).items():
            conflicts.setdefault(fname, []).extend(str(r) for r in (reasons or []))

    local_isrc = str(local_meta.get("isrc") or "").strip().upper()
    local_duration = local_meta.get("duration")
    # ISRC alone never proves identity: only corroborate when a matched result carries the same ISRC.
    matched_isrc = ""
    if local_isrc:
        for ev in all_evidence:
            if (
                ev.get("field") == "isrc"
                and not ev.get("hold_reason")
                and str(ev.get("normalized_value") or "").strip().upper() == local_isrc
            ):
                matched_isrc = local_isrc
                break
    # Duration / ISRC corroboration only raises recording identity level; exact match is MEDIUM.
    published_duration = None
    for ev in all_evidence:
        if ev.get("field") == "duration" and ev.get("published_duration_seconds") is not None:
            published_duration = ev.get("published_duration_seconds")
    base_identity = recording_identity(
        artist=identity.get("artist"),
        title=identity.get("title"),
        isrc=matched_isrc,
        duration=local_duration,
        release_duration=published_duration,
        exact_match=True,
    )
    genre_ctx = str(item.get("current_genre") or "")
    subgenre_ctx = str(item.get("current_subgenre") or "")
    for ev in all_evidence:
        if ev.get("field") == "genre" and ev.get("normalized_value") and not ev.get("hold_reason"):
            genre_ctx = str(ev.get("normalized_value"))
            break
    for ev in all_evidence:
        if ev.get("field") == "subgenre" and ev.get("normalized_value") and not ev.get("hold_reason"):
            subgenre_ctx = str(ev.get("normalized_value"))
            break

    field_results: Dict[str, Dict[str, Any]] = {}
    requested = set(item.get("requested_fields") or [])
    attempted_fields = set(FIELD_NAMES)
    for fname in sorted(attempted_fields):
        evs = [ev for ev in all_evidence if ev.get("field") == fname]
        if not evs:
            continue
        good = [ev for ev in evs if not ev.get("hold_reason") and str(ev.get("normalized_value") or "").strip()]
        held = [ev for ev in evs if ev.get("hold_reason")]
        candidates_count = len(evs)
        result: Dict[str, Any] = {
            "field": fname,
            "requested": fname in requested,
            "candidate_count": candidates_count,
            "evidence": evs,
            "usable_candidates": len(good),
            "held_candidates": len(held),
            "hold_reasons": sorted({str(ev.get("hold_reason")) for ev in held if ev.get("hold_reason")}),
            "resolver_decision": "not_applicable",
            "candidate_value": "",
            "confidence": "",
            "provenance": [],
            "independent_origins": 0,
            "holds": [],
            "sheet_plan_eligible": False,
            "sheet_plan_category": "",
        }
        if fname in ("bpm", "key"):
            observations = _observations_for_field(evs, base_identity)
            resolution = resolve_field(fname, observations, genre=genre_ctx or local_meta.get("genre") or "", subgenre=subgenre_ctx, identity=base_identity)
            result["resolution"] = resolution
            value = str(resolution.get("value") or "") if resolution.get("state") == "resolved" else ""
            result["candidate_value"] = value
            result["confidence"] = str(resolution.get("confidence") or "")
            result["provenance"] = list(resolution.get("provenance") or [])
            result["independent_origins"] = int(resolution.get("independent_origins") or 0)
            result["resolver_decision"] = "accepted" if value else ("conflict" if resolution.get("state") == "conflict" else "held_or_unresolved")
            if resolution.get("state") == "conflict":
                result["holds"].append("conflicting_credible_sources")
            elif not value:
                result["holds"].append(str(resolution.get("reason") or "no_recording_specific_evidence"))
            for ev in evs:
                if ev.get("hold_reason"):
                    result["holds"].append(str(ev.get("hold_reason")))
            if value and conflicts.get(fname):
                result["resolver_decision"] = "held_conflict"
                result["holds"].append("; ".join(conflicts[fname]))
                value = ""
            result["candidate_value"] = value
        elif fname in ("genre", "subgenre"):
            values = sorted({str(ev.get("normalized_value")) for ev in good if ev.get("normalized_value")})
            if len(values) > 1 or conflicts.get(fname):
                result["resolver_decision"] = "conflict"
                result["holds"].append("conflicting_" + fname + "_values")
            elif len(values) == 1:
                cands = candidates_from_extraction(
                    {"evidence": evs, "query": item.get("query", ""), "retrieved_utc": _utc_now()},
                    identity,
                    content_version=str(getattr(item.get("track").metadata, "version", "") or ""),
                )
                proposed = {"genre": values[0] if fname == "genre" else (genre_ctx or ""), "subgenre": values[0] if fname == "subgenre" else (subgenre_ctx or ""), "_query_meta": {"artist": identity.get("artist", ""), "title": identity.get("title", ""), "duration": str(local_meta.get("duration") or "")}}
                level, reason = field_decision(cands, fname, proposed)
                if level in ("HIGH", "MEDIUM"):
                    result["candidate_value"] = values[0]
                    result["confidence"] = level
                    result["provenance"] = sorted({str(ev.get("source_family") or "unknown") for ev in good})
                    result["resolver_decision"] = "accepted"
                    result["decision_reason"] = reason
                else:
                    result["resolver_decision"] = "held_low"
                    result["holds"].append(reason or "low_confidence")
            else:
                result["resolver_decision"] = "no_usable_candidate"
        else:
            # Evidence-only fields: take the single unambiguous value, else hold the conflict.
            values = sorted({str(ev.get("normalized_value")) for ev in good if ev.get("normalized_value")})
            if len(values) == 1 and not conflicts.get(fname):
                result["candidate_value"] = values[0]
                result["confidence"] = "MEDIUM"
                result["provenance"] = sorted({str(ev.get("source_family") or "unknown") for ev in good})
                result["resolver_decision"] = "evidence_only"
                result["holds"].extend(str(ev.get("hold_reason")) for ev in held if ev.get("hold_reason"))
            elif len(values) > 1 or conflicts.get(fname):
                result["resolver_decision"] = "conflict"
                result["holds"].append("; ".join(conflicts.get(fname) or ["multiple_values"]))
            else:
                result["resolver_decision"] = "held"
                result["holds"].extend(sorted({str(ev.get("hold_reason")) for ev in held if ev.get("hold_reason")}))
        field_results[fname] = result

    # Sheet planning eligibility for the four Sheet-writable fields using the shared contract.
    fid = str(item["file_id"])
    authority = load_field_authority_cache(authority_bundle, fid)
    decisions = authority.get("decisions") or {}
    locks = authority.get("locks") or {}
    stored_conflicts = authority.get("conflicts") or {}
    existing_values = item.get("existing_values") or {}
    for fname in SHEET_WRITABLE_FIELDS:
        fr = field_results.get(fname)
        if not fr or not fr.get("candidate_value"):
            continue
        provenance = list(fr.get("provenance") or [])
        families = [canonical_provider_family(p) for p in provenance]
        allowed = bool(families) and all(
            fam in cleared_families and is_provider_field_permitted(fam, fname) for fam in families
        )
        lock = locks.get(fname)
        if lock and str(lock.get("value") or "").strip():
            fr["sheet_plan_eligible"] = False
            fr["holds"].append(HOLD_MANUAL_LOCK)
            fr["sheet_hold_reason"] = HOLD_MANUAL_LOCK
            continue
        decision_row = decisions.get(fname)
        conflict_rows = stored_conflicts.get(fname) or []
        prior = str(existing_values.get(fname) or (decision_row or {}).get("value") or "")
        evaluation = evaluate_change(
            fname,
            before=prior,
            after=fr["candidate_value"],
            level=str(fr.get("confidence") or "MEDIUM"),
            provenance=families,
            proposal={
                "recording_identity_confidence": str(base_identity.get("level") or "MEDIUM"),
                "recording_identity_sources": [str(base_identity.get("reason") or "")],
                "genre": genre_ctx,
                "subgenre": subgenre_ctx,
            },
            decision=decision_row,
            lock=lock,
            conflicts=conflict_rows,
            resolved_value=prior,
            provider_allowed=allowed,
        )
        fr["sheet_evaluation"] = evaluation
        if evaluation.get("outcome") == OUTCOME_WRITE:
            fr["sheet_plan_eligible"] = True
            fr["sheet_plan_category"] = str(evaluation.get("category") or "")
        else:
            fr["sheet_plan_eligible"] = False
            fr["sheet_hold_reason"] = str(evaluation.get("code") or "hold")
            fr["holds"].append(str(evaluation.get("reason") or evaluation.get("code") or "hold"))
        if not allowed:
            fr["terms_status"] = "underlying_source_requires_SERPER_TERMS_CLEARED"

    # Non-Sheet fields remain evidence-only and explicitly say why.
    for fname, fr in field_results.items():
        if fname not in SHEET_WRITABLE_FIELDS and fr.get("candidate_value"):
            if fname == "duration":
                fr["sheet_plan_note"] = "evidence_only_local_duration_authoritative"
            else:
                fr["sheet_plan_note"] = "evidence_only_no_sheet_column"

    return {
        "file_id": fid,
        "identity": {k: identity.get(k) for k in ("artist", "title", "base_norm", "version_tokens", "remixer_norm")},
        "identity_evidence": {
            "level": base_identity.get("level"),
            "reason": base_identity.get("reason"),
            "verified": base_identity.get("verified"),
            "duration_corroborated": base_identity.get("duration_corroborated"),
        },
        "requested_fields": sorted(requested),
        "field_results": field_results,
        "accepted_fields": [f for f, r in field_results.items() if r.get("resolver_decision") == "accepted" and r.get("candidate_value")],
        "evidence_only_fields": [
            f
            for f, r in field_results.items()
            if r.get("resolver_decision") == "evidence_only"
            and r.get("candidate_value")
            and (r.get("requested") or f not in ("artist", "title", "version"))
        ],
        "conflicts": [f for f, r in field_results.items() if r.get("resolver_decision") == "conflict"],
        "held_fields": [f for f, r in field_results.items() if r.get("holds") and r.get("resolver_decision") not in ("accepted", "evidence_only")],
        "sheet_plan_eligible_fields": [f for f in SHEET_WRITABLE_FIELDS if (field_results.get(f) or {}).get("sheet_plan_eligible")],
        "sheet_plan_held_fields": [f for f in SHEET_WRITABLE_FIELDS if field_results.get(f) and field_results[f].get("candidate_value") and not field_results[f].get("sheet_plan_eligible")],
        "all_evidence": all_evidence,
    }


def load_field_authority_cache(authority_bundle: Mapping[str, Any], file_id: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Return per-track maps from the authority bundle loaded once for the run."""
    cache = authority_bundle.get("_field_authority")
    if isinstance(cache, dict):
        return {
            "decisions": ((cache.get("decisions") or {}).get(file_id) or {}),
            "locks": ((cache.get("locks") or {}).get(file_id) or {}),
            "conflicts": ((cache.get("conflicts") or {}).get(file_id) or {}),
        }
    return {"decisions": {}, "locks": {}, "conflicts": {}}


def _batch_queries(specs: Sequence[Mapping[str, Any]], batch_size: int) -> List[List[Mapping[str, Any]]]:
    size = max(1, min(25, int(batch_size or DEFAULT_BATCH_SIZE)))
    return [list(specs[i : i + size]) for i in range(0, len(specs), size)]


def _aggregate_extraction_diagnostics(extractions: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "results_considered": 0,
        "accepted_primary_results": 0,
        "rejected_results": 0,
        "rejection_reasons": {},
        "field_ownership": {},
        "ownership_holds": [],
        "conflict_fields": [],
    }
    for extraction in extractions or []:
        diag = extraction.get("diagnostics") or {}
        out["results_considered"] += int(diag.get("results_considered") or 0)
        out["accepted_primary_results"] += int(diag.get("accepted_primary_results") or 0)
        out["rejected_results"] += int(diag.get("rejected_results") or 0)
        for reason, count in (diag.get("rejection_reasons") or {}).items():
            out["rejection_reasons"][str(reason)] = out["rejection_reasons"].get(str(reason), 0) + int(count or 0)
        for ownership, count in (diag.get("field_ownership") or {}).items():
            out["field_ownership"][str(ownership)] = out["field_ownership"].get(str(ownership), 0) + int(count or 0)
        for hold in extraction.get("ownership_holds") or []:
            out["ownership_holds"].append(dict(hold))
        for field in diag.get("conflict_fields") or []:
            if field not in out["conflict_fields"]:
                out["conflict_fields"].append(str(field))
    out["conflict_fields"].sort()
    return out


HOLD_TAXONOMY_KEYS: Tuple[str, ...] = (
    "no_eligible_data",
    "metadata_conflict",
    "permission_terms",
    "manual_or_durable_lock",
    "already_resolved",
    "planner_hold",
)


def _result_hold_taxonomy(result: Mapping[str, Any], item: Mapping[str, Any]) -> Dict[str, int]:
    """Classify each requested field into exactly one operator-facing hold or abstention bucket."""
    tax: Dict[str, int] = {key: 0 for key in HOLD_TAXONOMY_KEYS}
    field_results = result.get("field_results") or {}
    requested = list(result.get("requested_fields") or [])
    existing = item.get("existing_values") or {}
    locked = set(item.get("locked_fields") or [])
    for fname in sorted(locked):
        tax["manual_or_durable_lock"] += 1
    for fname in requested:
        fr = field_results.get(fname)
        if not isinstance(fr, dict):
            if result.get("status") not in ("held", "dry_run", "offline", "not_attempted"):
                tax["no_eligible_data"] += 1
            continue
        decision = str(fr.get("resolver_decision") or "")
        cand = str(fr.get("candidate_value") or "")
        prior = str(existing.get(fname) or "")
        eval_row = fr.get("sheet_evaluation") or {}
        code = str(eval_row.get("code") or fr.get("sheet_hold_reason") or "")
        if code == HOLD_PROVIDER_TERMS or str(fr.get("terms_status") or ""):
            if cand:
                tax["permission_terms"] += 1
                continue
        if decision in ("conflict", "held_conflict"):
            tax["metadata_conflict"] += 1
        elif decision == "accepted" and cand:
            if fr.get("sheet_plan_eligible"):
                continue
            if HOLD_MANUAL_LOCK in [str(h) for h in (fr.get("holds") or [])] or code == HOLD_MANUAL_LOCK:
                tax["manual_or_durable_lock"] += 1
            elif prior and prior.strip().casefold() == cand.strip().casefold():
                tax["already_resolved"] += 1
            elif code in ("unresolved_metadata_conflict", "durable_conflict"):
                tax["metadata_conflict"] += 1
            else:
                tax["planner_hold"] += 1
        elif decision == "evidence_only" and cand:
            # Non-Sheet fields are not part of the BPM/key Sheet hold taxonomy.
            continue
        else:
            tax["no_eligible_data"] += 1
    return tax


def _safe_run_component(run_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(run_id or "").strip()).strip("._-")
    return safe or "serper_run"


def _verify_export_files(exported: Mapping[str, Any], *, expected_rows: int, raw_key: str = "") -> Dict[str, Any]:
    """Verify the written export pair on disk and return explicit delivery status.

    Distinguishes complete delivery (JSON + CSV when rows exist + manifest verified) from partial
    delivery and failure. A zero-row report states why no CSV exists instead of a blank section.
    """
    info: Dict[str, Any] = dict(exported or {})
    issues: List[str] = []
    json_path = str(info.get("json_path") or "")
    csv_path = str(info.get("csv_path") or "")
    json_ok = False
    if json_path and pathlib.Path(json_path).is_file() and os.access(json_path, os.R_OK):
        try:
            json.loads(pathlib.Path(json_path).read_text(encoding="utf-8"))
            json_ok = True
        except (OSError, ValueError) as exc:
            issues.append(f"json_unreadable:{type(exc).__name__}")
    elif json_path:
        issues.append("json_missing_or_unreadable")
    else:
        issues.append("json_path_missing")
    csv_ok = bool(csv_path) and pathlib.Path(csv_path).is_file() and os.access(csv_path, os.R_OK)
    if csv_path and not csv_ok:
        issues.append("csv_missing_or_unreadable")
    if expected_rows > 0 and not csv_path:
        issues.append("csv_not_written_for_rows")
    if expected_rows == 0:
        csv_status = "not_written_no_result_rows"
        csv_reason = "no result rows; CSV not written"
    elif csv_ok:
        csv_status = "written_verified"
        csv_reason = ""
    else:
        csv_status = "failed"
        csv_reason = "CSV export failed or missing"
    manifest_updated = bool(info.get("manifest_updated"))
    if not manifest_updated:
        issues.append("manifest_not_updated")
    directory = str(info.get("directory") or "")
    directory_ok = bool(directory) and pathlib.Path(directory).is_dir()
    if not directory_ok:
        issues.append("directory_missing")
    secret_leak = False
    if raw_key:
        for candidate_path in (json_path, csv_path):
            if candidate_path and pathlib.Path(candidate_path).is_file():
                try:
                    text = pathlib.Path(candidate_path).read_text(encoding="utf-8", errors="replace")
                    if raw_key in text:
                        secret_leak = True
                except OSError:
                    pass
        if secret_leak:
            issues.append("secret_detected_in_export")
    if not json_ok or secret_leak:
        status = "failed"
    elif issues:
        status = "partial"
    else:
        status = "success"
    info.update(
        {
            "readback_verified": bool(json_ok and (expected_rows == 0 or csv_ok) and not secret_leak),
            "json_status": "written_verified" if json_ok else "failed",
            "csv_status": csv_status,
            "csv_reason": csv_reason,
            "manifest_status": "updated" if manifest_updated else "not_updated",
            "directory_verified": directory_ok,
            "export_status": status,
            "issues": issues,
            "rows": int(expected_rows),
        }
    )
    return info


def _write_latest_export_pointer(config: Any, run_id: str, exported: Mapping[str, Any]) -> None:
    """Write one stable pointer for a copy-paste Termux download block (no secrets, no snippets)."""
    try:
        base = pathlib.Path(str(getattr(config, "config_dir", ".") or "."))
        base.mkdir(parents=True, exist_ok=True)
        pointer = base / "serper_latest_export.json"
        payload = {
            "version": "v2.2.10_latest_export_v1",
            "run_id": str(run_id),
            "updated_utc": _utc_now(),
            "json_path": str(exported.get("json_path") or ""),
            "csv_path": str(exported.get("csv_path") or ""),
            "directory": str(exported.get("directory") or ""),
            "sha256": str(exported.get("sha256") or ""),
            "export_status": str(exported.get("export_status") or ""),
        }
        _atomic_write_text(pointer, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        if isinstance(exported, dict):
            exported["latest_pointer"] = str(pointer)
    except OSError as exc:
        if isinstance(exported, dict):
            exported["latest_pointer_error"] = type(exc).__name__


def run_serper_recovery_workflow(
    db: Any,
    config: Any,
    *,
    fields: str = "all",
    scope: str = "all",
    limit: int = 10,
    file_ids: Optional[Sequence[str]] = None,
    include_disputed: bool = False,
    allow_network: bool = False,
    offline: bool = False,
    dry_run: bool = False,
    refresh_cache: bool = False,
    cache_replay: bool = False,
    max_credits: Optional[int] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    refine: bool = True,
    export: bool = True,
    export_dir: Optional[pathlib.Path | str] = None,
    run_id: Optional[str] = None,
    http_transport: Optional[Callable[..., Any]] = None,
    gl: Optional[str] = None,
    hl: Optional[str] = None,
    num: Optional[int] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    app_version: str = "2.2.8.1",
    benchmark: Optional[str] = None,
) -> Dict[str, Any]:
    """Plan or execute bounded Serper-first metadata recovery (read-only for Sheet/Drive)."""
    started_mono = time.monotonic()
    started_utc = _utc_now()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    eff_run_id = str(run_id or f"serper_{stamp}")
    eff_dry = bool(dry_run)
    eff_offline = bool(offline)
    network_enabled = bool(allow_network) and not eff_dry and not eff_offline
    eff_gl = (gl or str(config.get("SERPER_GL", DEFAULT_GL) or DEFAULT_GL)).strip().lower() or DEFAULT_GL
    eff_hl = (hl or str(config.get("SERPER_HL", DEFAULT_HL) or DEFAULT_HL)).strip().lower() or DEFAULT_HL
    eff_num = int(num or config.get("SERPER_NUM", DEFAULT_NUM) or DEFAULT_NUM)
    eff_num = max(1, min(20, eff_num))
    eff_cap = int(max_credits if max_credits is not None else getattr(config, "serper_max_credits", 25) or 25)
    eff_cap = max(1, min(1000, eff_cap))
    eff_batch = max(1, min(25, int(batch_size or DEFAULT_BATCH_SIZE)))
    positive_ttl = int(config.get("SERPER_CACHE_TTL_SECONDS", DEFAULT_POSITIVE_TTL_SECONDS) or DEFAULT_POSITIVE_TTL_SECONDS)
    negative_ttl = int(config.get("SERPER_NEGATIVE_CACHE_TTL_SECONDS", DEFAULT_NEGATIVE_TTL_SECONDS) or DEFAULT_NEGATIVE_TTL_SECONDS)

    raw_key, cred_diag = resolve_serper_credential(config)
    retention_ok = serper_retention_permitted(config)
    stop_reason = ""
    if network_enabled and not raw_key:
        stop_reason = "missing_serper_api_key"
    elif network_enabled and eff_offline:
        stop_reason = "offline_mode"
    elif cache_replay and not retention_ok:
        stop_reason = "replay_requires_documented_retention_permission"

    # Durable cumulative benchmark budget (config directory, never reset by a fresh export dir).
    budget_store = SerperBudgetStore(config, benchmark=benchmark)
    budget_store_error = ""
    effective_cap = eff_cap
    if network_enabled and not stop_reason:
        try:
            stored_budget = budget_store.load()
            cumulative_remaining = SerperBudgetStore.remaining(stored_budget)
            effective_cap = min(eff_cap, cumulative_remaining)
            if effective_cap <= 0:
                stop_reason = "credit_cap_reached"
        except SerperBudgetError as exc:
            budget_store_error = str(exc)[:200]
            stop_reason = "budget_store_unreadable"

    try:
        resolved_exp = resolve_export_dir(
            config=config, override=export_dir, create=bool(export or network_enabled or cache_replay)
        )
        export_root = pathlib.Path(resolved_exp["path"])
    except RuntimeError:
        export_root = pathlib.Path(
            str(getattr(config, "default_export_dir", "") or "") or tempfile.gettempdir()
        ) / "musicvault_serper_dryrun"
    ledger = SerperLedger(export_root / "serper_metadata_ledger")
    # Fail-closed retention: restricted raw cache is neither written nor reused while the gate is closed.
    cache = ledger.load_cache() if retention_ok else {}
    now_utc = datetime.now(timezone.utc)

    selection = select_serper_tracks(
        db, config, fields=fields, scope=scope, limit=limit, file_ids=file_ids, include_disputed=include_disputed
    )
    selected = list(selection.get("selected") or [])
    sel_ids = [str(it["file_id"]) for it in selected]
    authority_bundle: Dict[str, Any] = {"_field_authority": load_field_authority(db, sel_ids, include_acoustic=False) if sel_ids else {}}
    # Attach current genre/subgenre context for BPM/key tempo and subgenre parent checks.
    for it in selected:
        finfo = it.get("field_info") or {}
        it["current_genre"] = str((finfo.get("genre") or {}).get("existing_value") or "")
        it["current_subgenre"] = str((finfo.get("subgenre") or {}).get("existing_value") or "")

    forbidden_tokens: List[str] = [str(raw_key or "")]
    for attr in ("sheet_id", "source_folder_id", "vault_folder_id"):
        try:
            val = getattr(config, attr, "")
            if val:
                forbidden_tokens.append(str(val))
        except Exception:
            pass

    # ---------------- Build first-pass query plan ----------------
    plan_entries: Dict[str, Dict[str, Any]] = {}
    query_specs: List[Dict[str, Any]] = []
    for item in selected:
        fid = item["file_id"]
        q = item["query"]
        bad = _safe_query_check(q, forbidden_tokens + [fid])
        if bad:
            plan_entries[fid] = {
                "item": item,
                "queries": [],
                "extractions": [],
                "responses": {},
                "state": "held",
                "reason": bad,
            }
            continue
        ckey = SerperLedger.compute_cache_key(query=q, gl=eff_gl, hl=eff_hl, num=eff_num)
        entry = {
            "file_id": fid,
            "pass": 1,
            "key": f"{fid}:p1",
            "q": q,
            "cache_key": ckey,
            "cached": None if (refresh_cache or not retention_ok) else ledger.get_cached(
                ckey, now_utc=now_utc, allow_stale=bool(cache_replay), cache=cache
            ),
        }
        plan_entries[fid] = {
            "item": item,
            "queries": [entry],
            "extractions": [],
            "responses": {},
            "state": "planned",
            "reason": "",
        }
        if entry["cached"] is None:
            query_specs.append({"key": entry["key"], "q": q, "file_id": fid, "cache_key": ckey, "entry": entry})

    # Restore run checkpoint budget if resuming the same run ID.
    prev_cp = ledger.load_checkpoint(eff_run_id) if run_id else {}
    budget = SerperCreditBudget(max_credits=effective_cap)
    restored_reported = restored_estimated = restored_uncertain = 0
    if prev_cp.get("budget"):
        prev_b = prev_cp["budget"]
        restored_reported = int(prev_b.get("reported_credits") or 0)
        restored_estimated = int(prev_b.get("estimated_credits") or 0)
        restored_uncertain = int(prev_b.get("uncertain_credits") or 0)
        budget.reported_credits = restored_reported
        budget.estimated_credits = restored_estimated
        budget.uncertain_credits = restored_uncertain
    budget.queries_planned = sum(len(v.get("queries") or []) for v in plan_entries.values())
    cached_queries = sum(
        1 for v in plan_entries.values() for qe in (v.get("queries") or []) if qe.get("cached") is not None
    )
    attempted_queries = 0
    completed_track_ids: Dict[str, Dict[str, Any]] = dict(prev_cp.get("completed") or {}) if run_id else {}

    # ---------------- Execute first pass (cached first, then network) ----------------
    def apply_response(entry: Mapping[str, Any], response: Mapping[str, Any], from_cache: bool, credits_meta: Mapping[str, Any]) -> Dict[str, Any]:
        item = plan_entries[entry["file_id"]]["item"]
        track = item["track"]
        local_meta = {
            "isrc": getattr(track.metadata, "isrc", ""),
            "duration": getattr(track.metadata, "duration", 0.0),
            "genre": item.get("current_genre", ""),
        }
        extraction = extract_from_response(
            response,
            identity=item["identity"],
            local_meta=local_meta,
            query=entry["q"],
            retrieved_utc=str(credits_meta.get("retrieved_utc") or _utc_now()),
        )
        if not retention_ok:
            extraction = minimize_evidence_for_transient(extraction)
        extraction["from_cache"] = bool(from_cache)
        extraction["credits"] = dict(credits_meta)
        return extraction

    def handle_cached_entries() -> None:
        nonlocal cached_queries
        if not retention_ok:
            return
        for fid, pentry in plan_entries.items():
            for qe in pentry["queries"]:
                cached = qe.get("cached")
                if cached is None:
                    continue
                pentry["responses"][qe["key"]] = cached.get("response")
                pentry["extractions"].append(
                    apply_response(
                        qe,
                        cached.get("response") or {},
                        True,
                        {"reported_credits": int(cached.get("credits") or 0), "estimated_credits": 0, "uncertain_credits": 0, "retrieved_utc": cached.get("retrieved_utc", "")},
                    )
                )
                qe["from_cache"] = True

    handle_cached_entries()

    def execute_specs(specs: Sequence[Mapping[str, Any]], client: Optional[SerperClient]) -> None:
        nonlocal attempted_queries, stop_reason
        if not specs or not network_enabled or client is None or stop_reason:
            return
        for batch in _batch_queries(specs, eff_batch):
            if stop_reason:
                break
            # Budget guard before network.
            if not budget.can_reserve(len(batch)):
                stop_reason = stop_reason or "credit_cap_reached"
                for spec in batch:
                    plan_entries[spec["file_id"]]["responses"][spec["key"]] = None
                    plan_entries[spec["file_id"]]["queries"][0 if spec["key"].endswith(":p1") else -1]["error"] = "credit_cap_reached"
                break
            batch_res = client.search_batch(
                [{"key": spec["key"], "q": spec["q"]} for spec in batch], gl=eff_gl, hl=eff_hl, num=eff_num
            )
            attempted_queries += int(batch_res.get("queries_sent") or 0)
            ledger.append_ledger(
                {
                    "run_id": eff_run_id,
                    "utc": _utc_now(),
                    "queries": [{"key": s["key"], "q": s["q"]} for s in batch],
                    "status": batch_res.get("status"),
                    "http_status": batch_res.get("http_status"),
                    "reported_credits": batch_res.get("reported_credits"),
                    "estimated_credits": batch_res.get("estimated_credits"),
                    "uncertain_credits": batch_res.get("uncertain_credits"),
                    "error_kind": batch_res.get("error_kind"),
                    "error": str(batch_res.get("error") or "")[:200],
                }
            )
            for spec in batch:
                entry = spec["entry"]
                pentry = plan_entries[spec["file_id"]]
                qres = (batch_res.get("results") or {}).get(spec["key"]) or {}
                status = str(qres.get("status") or batch_res.get("status") or "error")
                qe_in_pentry = next((x for x in pentry["queries"] if x["key"] == spec["key"]), None)
                if qe_in_pentry is not None:
                    qe_in_pentry["status"] = status
                    qe_in_pentry["error"] = str(qres.get("error") or "")
                if status == "ok" and isinstance(qres.get("response"), dict):
                    response = qres["response"]
                    retrieved = _utc_now()
                    organic = response.get("organic")
                    negative = not (isinstance(organic, list) and len(organic) > 0)
                    credits_reported = qres.get("reported_credits")
                    entry_cache = {
                        "q": spec["q"],
                        "gl": eff_gl,
                        "hl": eff_hl,
                        "num": eff_num,
                        "policy_version": SERPER_EXTRACT_VERSION,
                        "response": response,
                        "cached_utc": retrieved,
                        "expires_at_utc": (datetime.now(timezone.utc) + timedelta(seconds=(negative_ttl if negative else positive_ttl))).isoformat(),
                        "ttl_seconds": negative_ttl if negative else positive_ttl,
                        "negative": negative,
                        "credits": int(credits_reported) if credits_reported is not None else 1,
                    }
                    # Fail-closed: no raw response/snippet cache while retention is not permitted.
                    if retention_ok:
                        ledger.put_cached(spec["cache_key"], entry_cache, cache=cache)
                    pentry["responses"][spec["key"]] = response
                    pentry["extractions"].append(
                        apply_response(
                            spec["entry"],
                            response,
                            False,
                            {
                                "reported_credits": int(credits_reported) if credits_reported is not None else 0,
                                "estimated_credits": 1 if credits_reported is None else 0,
                                "uncertain_credits": int(qres.get("uncertain_credits") or 0),
                                "retrieved_utc": retrieved,
                            },
                        )
                    )
                else:
                    pentry["responses"][spec["key"]] = None
                    pentry.setdefault("query_errors", []).append(
                        {"query": spec["q"], "status": status, "error": str(qres.get("error") or batch_res.get("error") or "")[:200]}
                    )
            if batch_res.get("stop_run"):
                stop_reason = stop_reason or str(batch_res.get("error_kind") or batch_res.get("status") or "provider_stop")
                break

    client: Optional[SerperClient] = None
    if network_enabled and raw_key and not stop_reason:
        client = SerperClient(
            raw_key,
            max_credits=effective_cap,
            timeout=float(config.get("SERPER_TIMEOUT_SECONDS", 20) or 20),
            gl=eff_gl,
            hl=eff_hl,
            num=eff_num,
            http_transport=http_transport,
            sleep_fn=sleep_fn,
            credit_budget=budget,
        )
    uncached_first = [s for s in query_specs if plan_entries[s["file_id"]]["queries"] and plan_entries[s["file_id"]]["queries"][0].get("cached") is None]
    if network_enabled and not stop_reason:
        execute_specs(uncached_first, client)
    else:
        for spec in uncached_first:
            entry = spec["entry"]
            entry["status"] = "dry_run_not_run" if eff_dry else ("offline_not_run" if eff_offline else ("not_attempted_missing_key" if not raw_key else "not_attempted"))
            entry["error"] = stop_reason or ("dry_run_zero_network" if eff_dry else "offline_no_network")

    # ---------------- Evaluate first pass and plan bounded refinement ----------------
    item_results: Dict[str, Dict[str, Any]] = {}
    refine_specs: List[Dict[str, Any]] = []
    cleared_families = set(selection.get("cleared_families") or [])
    targeted_domains = serper_targeted_query_domains(config) if "tunebat" in cleared_families else ()
    for fid, pentry in plan_entries.items():
        item = pentry["item"]
        if pentry.get("state") == "held":
            item_results[fid] = {
                "file_id": fid,
                "status": "held",
                "reason": pentry.get("reason", ""),
                "requested_fields": list(item.get("requested_fields") or []),
                "queries": [],
                "extractions": [],
                "evaluation": None,
            }
            continue
        evaluation = evaluate_item_evidence(
            item,
            pentry["extractions"],
            authority_bundle,
            cleared_families=cleared_families,
            local_meta={"isrc": item["track"].metadata.isrc, "duration": item["track"].metadata.duration, "genre": item.get("current_genre", "")},
        )
        remaining = [
            f for f in (item.get("requested_fields") or [])
            if f not in evaluation["accepted_fields"] and f not in evaluation["evidence_only_fields"]
        ]
        has_usable = any(
            (evaluation["field_results"].get(f) or {}).get("usable_candidates", 0) > 0
            for f in (item.get("requested_fields") or [])
        )
        pentry["evaluation"] = evaluation
        pentry["remaining_fields"] = remaining
        if (
            refine
            and remaining
            and bool(pentry["extractions"])
            and network_enabled
            and not stop_reason
            and budget.remaining_for_new_work() > 0
        ):
            initial_queries = [str(qe.get("q") or "") for qe in pentry.get("queries") or [] if qe.get("q")]
            initial_was_targeted = any("site:tunebat.com" in q.casefold() for q in initial_queries)
            # One bounded alternative: if the targeted first pass missed, drop the site restriction and
            # add only the missing field terms. Per-source clearance is independent of raw retention.
            permitted_domains = () if initial_was_targeted else targeted_domains
            refine_queries = build_refinement_queries(
                item["identity"],
                remaining,
                permitted_domains=permitted_domains,
                isrc=str(getattr(item["track"].metadata, "isrc", "") or ""),
                feature_credits=list(item["identity"].get("artist_tokens") or [])[1:],
                avoid_queries=initial_queries,
            )
            if refine_queries:
                rq = refine_queries[0]
                rq_norm = " ".join(rq.split()).casefold()
                duplicate_query = any(
                    " ".join(str(qe.get("q") or "").split()).casefold() == rq_norm
                    for qe in pentry.get("queries") or []
                )
                bad = "duplicate_query" if duplicate_query else _safe_query_check(rq, forbidden_tokens + [fid])
                if not bad:
                    ckey = SerperLedger.compute_cache_key(query=rq, gl=eff_gl, hl=eff_hl, num=eff_num)
                    cached = None if (refresh_cache or not retention_ok) else ledger.get_cached(ckey, now_utc=now_utc, allow_stale=bool(cache_replay), cache=cache)
                    rentry = {
                        "file_id": fid,
                        "pass": 2,
                        "key": f"{fid}:p2",
                        "q": rq,
                        "cache_key": ckey,
                        "cached": cached,
                        "status": "",
                        "error": "",
                    }
                    pentry["queries"].append(rentry)
                    if cached is not None:
                        pentry["responses"][rentry["key"]] = cached.get("response")
                        pentry["extractions"].append(
                            apply_response(
                                rentry,
                                cached.get("response") or {},
                                True,
                                {"reported_credits": int(cached.get("credits") or 0), "estimated_credits": 0, "uncertain_credits": 0, "retrieved_utc": cached.get("retrieved_utc", "")},
                            )
                        )
                        rentry["from_cache"] = True
                    else:
                        refine_specs.append({"key": rentry["key"], "q": rq, "file_id": fid, "cache_key": ckey, "entry": rentry})
        if pentry["extractions"]:
            pentry["evaluation"] = evaluate_item_evidence(
                item,
                pentry["extractions"],
                authority_bundle,
                cleared_families=cleared_families,
                local_meta={"isrc": item["track"].metadata.isrc, "duration": item["track"].metadata.duration, "genre": item.get("current_genre", "")},
            )

    # Execute refinement pass (bounded: one refinement query per track, credit cap enforced).
    if network_enabled and refine_specs and not stop_reason:
        execute_specs(refine_specs, client)
    elif refine_specs:
        for spec in refine_specs:
            entry = spec["entry"]
            entry["status"] = "dry_run_not_run" if eff_dry else ("offline_not_run" if eff_offline else "not_attempted")
            entry["error"] = stop_reason or ("dry_run_zero_network" if eff_dry else "offline_no_network")

    # Re-evaluate after refinement and build per-ID result rows.
    total_fields_candidate = 0
    total_fields_accepted = 0
    total_fields_evidence = 0
    total_conflicts = 0
    total_held_fields = 0
    total_sheet_eligible = 0
    total_requested_accepted = 0
    total_corroborative_accepted = 0
    total_newly_recovered = 0
    total_terms_held = 0
    total_taxonomy: Dict[str, int] = {key: 0 for key in HOLD_TAXONOMY_KEYS}
    per_field_counts: Dict[str, Dict[str, int]] = {
        fname: {"candidates": 0, "accepted": 0, "conflicts": 0, "held": 0, "sheet_plan_eligible": 0}
        for fname in FIELD_NAMES
    }
    result_rows: List[Dict[str, Any]] = []
    for fid, pentry in plan_entries.items():
        item = pentry["item"]
        if pentry.get("state") == "held":
            result = item_results[fid]
        else:
            evaluation = evaluate_item_evidence(
                item,
                pentry["extractions"],
                authority_bundle,
                cleared_families=cleared_families,
                local_meta={"isrc": item["track"].metadata.isrc, "duration": item["track"].metadata.duration, "genre": item.get("current_genre", "")},
            ) if pentry["extractions"] else pentry.get("evaluation")
            if evaluation is None:
                # No response/extraction yet (dry-run/offline/missing key): still report requested fields.
                evaluation = {"file_id": fid, "field_results": {}, "accepted_fields": [], "evidence_only_fields": [], "conflicts": [], "held_fields": [], "sheet_plan_eligible_fields": [], "sheet_plan_held_fields": [], "all_evidence": [], "identity_evidence": {}, "requested_fields": list(item.get("requested_fields") or [])}
            query_states = []
            for qe in pentry["queries"]:
                qstate = "cache_hit" if qe.get("from_cache") else (qe.get("status") or ("planned_not_run" if network_enabled is False else "pending"))
                if qe.get("cached") is not None and not qe.get("from_cache"):
                    qstate = "cache_hit"
                if network_enabled and qe.get("status") == "" and qe.get("cached") is None:
                    qstate = "not_attempted_credit_cap" if stop_reason else "not_attempted"
                if stop_reason and qstate in ("", "pending"):
                    qstate = "not_attempted"
                query_states.append({"key": qe["key"], "query": qe["q"], "status": qstate, "error": qe.get("error", ""), "from_cache": bool(qe.get("from_cache")), "cache_key": qe.get("cache_key")})
            got_response = bool(pentry["extractions"])
            if evaluation.get("accepted_fields") or evaluation.get("evidence_only_fields"):
                status = "completed"
            elif got_response and (evaluation.get("conflicts") or evaluation.get("held_fields")):
                status = "completed_with_holds"
            elif got_response and not evaluation.get("accepted_fields") and not evaluation.get("evidence_only_fields"):
                status = "completed_no_match"
            elif any(qs["status"] in ("rate_limited", "auth_error", "quota_exceeded", "credit_cap_reached") for qs in query_states):
                status = "stopped"
            elif pentry.get("query_errors"):
                status = "retryable_error"
            elif not network_enabled:
                status = "dry_run" if eff_dry else ("offline" if eff_offline else "not_attempted")
            else:
                status = "not_attempted"
            reason = ""
            if not got_response:
                reason = stop_reason or ("dry_run_zero_network" if eff_dry else ("offline_no_network" if eff_offline else (pentry.get("query_errors") or [{}])[0].get("error", "") if pentry.get("query_errors") else ""))
            elif not evaluation.get("accepted_fields") and not evaluation.get("evidence_only_fields"):
                if evaluation.get("conflicts"):
                    reason = "conflicting_evidence"
                elif evaluation.get("held_fields"):
                    reason = "held_low_or_unsafe_evidence"
                else:
                    # No eligible recording-specific metadata in the returned results. This does NOT
                    # mean the metadata is absent from the underlying catalogue.
                    reason = "no_eligible_metadata_in_returned_results"
            reason_detail = (
                "No eligible recording-specific metadata appeared in the results returned for this query; "
                "absence in the source catalogue is not implied."
                if reason == "no_eligible_metadata_in_returned_results"
                else ""
            )
            result = {
                "file_id": fid,
                "status": status,
                "reason": reason,
                "reason_detail": reason_detail,
                "requested_fields": list(item.get("requested_fields") or []),
                "missing_fields": list(item.get("missing_fields") or []),
                "disputed_fields": list(item.get("disputed_fields") or []),
                "locked_fields": list(item.get("locked_fields") or []),
                "identity": evaluation.get("identity") or {k: item["identity"].get(k) for k in ("artist", "title", "base_norm")},
                "identity_evidence": evaluation.get("identity_evidence") or {},
                "queries": query_states,
                "accepted_fields": list(evaluation.get("accepted_fields") or []),
                "evidence_only_fields": list(evaluation.get("evidence_only_fields") or []),
                "conflicts": list(evaluation.get("conflicts") or []),
                "held_fields": list(evaluation.get("held_fields") or []),
                "sheet_plan_eligible_fields": list(evaluation.get("sheet_plan_eligible_fields") or []),
                "sheet_plan_held_fields": list(evaluation.get("sheet_plan_held_fields") or []),
                "field_results": evaluation.get("field_results") or {},
                "all_evidence": evaluation.get("all_evidence") or [],
                "prior_values": {f: str((item.get("field_info") or {}).get(f, {}).get("existing_value") or "") for f in (item.get("requested_fields") or [])},
            }
        result["diagnostics"] = _aggregate_extraction_diagnostics(pentry.get("extractions") or [])
        # Separate hold/abstention taxonomy (terms hold is never counted as a metadata conflict).
        taxonomy_item = _result_hold_taxonomy(result, pentry["item"])
        result["hold_taxonomy"] = taxonomy_item
        for tax_key, tax_val in taxonomy_item.items():
            total_taxonomy[tax_key] = total_taxonomy.get(tax_key, 0) + int(tax_val)
        item_results[fid] = result
        # Count requested, corroborative, newly recovered, eligible and terms-held fields separately.
        for fname, fr in (result.get("field_results") or {}).items():
            if fname not in per_field_counts:
                continue
            if int(fr.get("candidate_count") or 0) > 0:
                per_field_counts[fname]["candidates"] += 1
                total_fields_candidate += 1
            is_requested = bool(fr.get("requested"))
            prior_for_field = str((result.get("prior_values") or {}).get(fname) or "")
            eval_row = fr.get("sheet_evaluation") or {}
            eval_code = str(eval_row.get("code") or fr.get("sheet_hold_reason") or "")
            if fr.get("resolver_decision") == "accepted" and fr.get("candidate_value"):
                per_field_counts[fname]["accepted"] += 1
                total_fields_accepted += 1
                if is_requested:
                    total_requested_accepted += 1
                    if not prior_for_field:
                        total_newly_recovered += 1
                else:
                    total_corroborative_accepted += 1
                if not fr.get("sheet_plan_eligible") and eval_code == HOLD_PROVIDER_TERMS:
                    total_terms_held += 1
            elif fr.get("resolver_decision") == "evidence_only" and fr.get("candidate_value"):
                total_fields_evidence += 1
            if fr.get("resolver_decision") == "conflict":
                per_field_counts[fname]["conflicts"] += 1
                total_conflicts += 1
            if fr.get("holds") and fr.get("resolver_decision") not in ("accepted", "evidence_only"):
                per_field_counts[fname]["held"] += 1
                total_held_fields += 1
            if fr.get("sheet_plan_eligible"):
                per_field_counts[fname]["sheet_plan_eligible"] += 1
                total_sheet_eligible += 1
        for fname, fr in (result.get("field_results") or {}).items():
            prior = str((result.get("prior_values") or {}).get(fname) or "")
            cand = str(fr.get("candidate_value") or "")
            holds = "; ".join(str(h) for h in (fr.get("holds") or []) if h)
            result_rows.append(
                {
                    "run_id": eff_run_id,
                    "file_id": fid,
                    "artist": (result.get("identity") or {}).get("artist", ""),
                    "title": (result.get("identity") or {}).get("title", ""),
                    "field": fname,
                    "requested": bool(fr.get("requested")),
                    "prior_value": prior,
                    "candidate_raw": "; ".join(sorted({str(ev.get("raw_value") or "") for ev in (fr.get("evidence") or []) if ev.get("raw_value")})),
                    "candidate_value": cand,
                    "resolver_decision": fr.get("resolver_decision", ""),
                    "field_confidence": fr.get("confidence", ""),
                    "sheet_plan_eligible": bool(fr.get("sheet_plan_eligible")),
                    "sheet_plan_category": fr.get("sheet_plan_category", ""),
                    "source_url": "; ".join(sorted({str(ev.get("evidence_url") or "") for ev in (fr.get("evidence") or []) if ev.get("evidence_url")})),
                    "source_family": "; ".join(str(p) for p in (fr.get("provenance") or [])),
                    "query": "; ".join(sorted({str(ev.get("query") or "") for ev in (fr.get("evidence") or []) if ev.get("query")})),
                    "identity_match_reason": "; ".join(sorted({str(ev.get("match_reason") or "") for ev in (fr.get("evidence") or []) if ev.get("match_reason")})),
                    "hold_reasons": holds,
                    "status": result.get("status", ""),
                }
            )

    # Persist durable cumulative benchmark budget deltas across run IDs and export directories.
    budget_snapshot: Dict[str, Any] = {}
    if network_enabled and not budget_store_error:
        delta_reported = max(0, int(budget.reported_credits) - restored_reported)
        delta_estimated = max(0, int(budget.estimated_credits) - restored_estimated)
        delta_uncertain = max(0, int(budget.uncertain_credits) - restored_uncertain)
        if delta_reported or delta_estimated or delta_uncertain:
            try:
                budget_store.record_run(
                    run_id=eff_run_id,
                    reported_delta=delta_reported,
                    estimated_delta=delta_estimated,
                    uncertain_delta=delta_uncertain,
                    queries_sent=attempted_queries,
                    note="serper_recovery_workflow",
                )
            except Exception as exc:  # noqa: BLE001 - never hide a spend record failure
                budget_store_error = f"budget_store_write_failed:{type(exc).__name__}"
    try:
        budget_snapshot = budget_store.snapshot()
    except SerperBudgetError as exc:
        budget_snapshot = {"error": str(exc)[:160]}
    if budget_store_error:
        budget_snapshot["error"] = budget_store_error

    elapsed = round(time.monotonic() - started_mono, 3)
    completed_count = sum(1 for r in item_results.values() if r.get("status") in ("completed", "completed_with_holds", "completed_no_match"))
    cached_count = sum(
        1 for p in plan_entries.values() for qe in (p.get("queries") or []) if qe.get("cached") is not None or qe.get("from_cache")
    )
    planned_queries = sum(len(p.get("queries") or []) for p in plan_entries.values())
    stage_rejections: Dict[str, int] = {}
    stage_ownership: Dict[str, int] = {}
    stage_conflict_fields: Dict[str, int] = {}
    ownership_holds_total = 0
    for result in item_results.values():
        diag = result.get("diagnostics") or {}
        for reason, count in (diag.get("rejection_reasons") or {}).items():
            stage_rejections[reason] = stage_rejections.get(reason, 0) + int(count or 0)
        for ownership, count in (diag.get("field_ownership") or {}).items():
            stage_ownership[ownership] = stage_ownership.get(ownership, 0) + int(count or 0)
        for field in diag.get("conflict_fields") or []:
            stage_conflict_fields[field] = stage_conflict_fields.get(field, 0) + 1
        ownership_holds_total += len(diag.get("ownership_holds") or [])
    first_pass_queries = sum(1 for p in plan_entries.values() for q in (p.get("queries") or []) if q.get("pass") == 1)
    refinement_queries = sum(1 for p in plan_entries.values() for q in (p.get("queries") or []) if q.get("pass") == 2)
    stage_diagnostics = {
        "rejection_reasons": stage_rejections,
        "field_ownership": stage_ownership,
        "conflict_fields": stage_conflict_fields,
        "ownership_holds": ownership_holds_total,
        "query_stage_counts": {
            "first_pass_planned": first_pass_queries,
            "refinement_planned": refinement_queries,
            "net_sent": attempted_queries,
            "cached": cached_count,
        },
        "target_domains": list(targeted_domains),
        "raw_response_retention_independent_of_target_query": True,
    }
    progress = {
        "eligible_tracks": selection["eligible"],
        "planned_tracks": len(plan_entries),
        "planned_queries": planned_queries,
        "cached_queries": cached_count,
        "attempted_queries": attempted_queries,
        "completed_tracks": completed_count,
        "bpm_candidates": per_field_counts["bpm"]["candidates"],
        "key_candidates": per_field_counts["key"]["candidates"],
        "per_field": per_field_counts,
        "accepted_by_resolver": total_fields_accepted,
        "accepted_for_evaluation": total_fields_accepted,
        "requested_accepted_fields": total_requested_accepted,
        "corroborative_accepted_fields": total_corroborative_accepted,
        "newly_recovered_candidate_fields": total_newly_recovered,
        "durable_new_fields": 0,
        "terms_held_fields": total_terms_held,
        "sheet_ready_fields": total_sheet_eligible,
        "evidence_only_fields": total_fields_evidence,
        "conflicts": total_conflicts,
        "held_fields": total_held_fields,
        "sheet_plan_eligible_fields": total_sheet_eligible,
        "hold_taxonomy": total_taxonomy,
        "stage_diagnostics": stage_diagnostics,
        "credits": budget.to_dict(),
        "cumulative_budget": budget_snapshot,
        "stop_reason": stop_reason,
        "budget_store_error": budget_store_error,
        "held_tracks": selection["held"],
        "dropped_by_limit": selection["dropped_by_limit"],
    }
    manifest = {
        "version": SERPER_WORKFLOW_VERSION,
        "app_version": app_version,
        "run_id": eff_run_id,
        "date_utc": started_utc,
        "elapsed_seconds": elapsed,
        "policy": {
            "serper_first": True,
            "feature_flag_serper_enabled": bool(getattr(config, "serper_enabled", False)),
            "dry_run": eff_dry,
            "offline": eff_offline,
            "allow_network": bool(allow_network),
            "network_enabled": network_enabled,
            "network_note": (
                "Dry-run/offline: zero network and zero credits. Live read-only research can consume Serper credits."
            ),
            "gl": eff_gl,
            "hl": eff_hl,
            "num": eff_num,
            "batch_size": eff_batch,
            "terms_cleared": bool(getattr(config, "serper_terms_cleared", False)),
            "retention_permitted": bool(retention_ok),
            "raw_response_retention": (
                "enabled_by_operator_assertion" if retention_ok else "disabled_fail_closed"
            ),
            "source_permissions": source_permissions_report(config),
            "refine": bool(refine),
            "refresh_cache": bool(refresh_cache),
            "cache_replay": bool(cache_replay),
            "positive_cache_ttl_seconds": positive_ttl,
            "negative_cache_ttl_seconds": negative_ttl,
            "fields_filter": fields,
            "scope": scope,
            "limit": selection["limit"],
            "include_disputed": bool(include_disputed),
            "sheet_writes": 0,
            "drive_moves": 0,
            "ai_calls": 0,
            "acoustic_calls": 0,
        },
        "credential": {"key_present": bool(raw_key), "source": cred_diag.get("source", "missing")},
        "selection_counts": {
            "eligible": selection["eligible"],
            "selected": len(selected),
            "selected_before_limit": selection["selected_before_limit"],
            "dropped_by_limit": selection["dropped_by_limit"],
            "held": len(selection["held"]),
        },
        "progress": progress,
        "field_inventory": inventory_report(),
        "export_safe_secrets": True,
    }
    payload = {
        "manifest": manifest,
        "results": [item_results[fid] for fid in sorted(item_results)],
        "rows": result_rows,
        "held_tracks": selection["held"],
    }
    exported_files: Dict[str, Any] = {}
    if export:
        # Isolated run subfolder under the resolved export root; never overwrites old reports.
        run_export_dir = export_root / "serper_metadata_recovery" / _safe_run_component(eff_run_id)
        try:
            written = write_export_pair(
                "serper_metadata_recovery",
                payload,
                version=app_version,
                rows=[{k: _safe_csv_cell(v) for k, v in row.items()} for row in result_rows],
                config=config,
                directory=run_export_dir,
                manifest=True,
            )
            exported_files = _verify_export_files(
                written, expected_rows=len(result_rows), raw_key=str(raw_key or "")
            )
        except Exception as exc:  # noqa: BLE001 - export failure never hides the report
            exported_files = {
                "error": f"{type(exc).__name__}: {config.redact(str(exc))}"[:300],
                "export_status": "failed",
                "readback_verified": False,
                "issues": ["export_exception"],
                "directory": str(run_export_dir),
                "directory_source": "explicit_run_subfolder",
                "rows": len(result_rows),
            }
        if exported_files.get("json_path") or exported_files.get("error"):
            _write_latest_export_pointer(config, eff_run_id, exported_files)
    manifest["report"] = {
        "export_requested": bool(export),
        "exported": str(exported_files.get("export_status") or "") in ("success", "partial"),
        "export_status": str(exported_files.get("export_status") or ("not_requested" if not export else "failed")),
        "research_success_is_independent_of_export": True,
    }
    if run_id:
        ledger.save_checkpoint(
            eff_run_id,
            {
                "run_id": eff_run_id,
                "updated_utc": _utc_now(),
                "budget": budget.to_dict(),
                "cumulative_budget": budget_snapshot,
                "completed": {fid: {"status": r.get("status"), "accepted_fields": r.get("accepted_fields", [])} for fid, r in item_results.items() if r.get("status") in ("completed", "completed_with_holds", "completed_no_match")},
            },
        )
    return {
        "manifest": manifest,
        "results": [item_results[fid] for fid in sorted(item_results)],
        "rows": result_rows,
        "held_tracks": selection["held"],
        "exported_files": exported_files,
    }


def serper_candidates_for_track(
    config: Any,
    db: Any,
    track: Any,
    *,
    ledger: Optional[SerperLedger] = None,
    batch_size: int = 1,
    http_transport: Optional[Callable[..., Any]] = None,
    offline: bool = False,
) -> Tuple[List[Candidate], Dict[str, Any]]:
    """One-track Serper lookup used by the normal research entry point under SERPER_ENABLED.

    Returns standard Candidate rows whose provenance is the underlying source. This function
    performs no Sheet or Drive writes and calls no AI or acoustic code.
    """
    audit: Dict[str, Any] = {"status": "skipped", "reason": "", "queries": 0, "credits_reported": 0, "credits_estimated": 0, "matches": 0}
    if not getattr(config, "serper_enabled", False):
        audit["reason"] = "serper_disabled"
        return [], audit
    # Fail-closed: a source needs durable-write permission. Narrow per-source clearance is enough
    # for its permitted BPM/key fields; global raw response retention stays independent and off.
    durable_sources = _serper_durable_sources(config)
    if not durable_sources:
        audit["reason"] = "terms_not_cleared_no_persistent_candidates"
        return [], audit
    raw_key, _diag = resolve_serper_credential(config)
    if not raw_key:
        audit["reason"] = "missing_serper_api_key"
        return [], audit
    if offline:
        audit["reason"] = "offline_mode"
        return [], audit
    meta = getattr(track, "metadata", None)
    if meta is None or not str(meta.artist or "").strip() or not str(meta.title or "").strip():
        audit["reason"] = "unresolved_identity"
        return [], audit
    identity = canonical_identity(meta.artist, meta.title)
    existing = db.get_candidates(track.file_id)
    existing_vals = _candidate_existing_values(track, existing)
    missing: List[str] = []
    for fname in ("bpm", "key", "genre", "subgenre"):
        if not str(existing_vals.get(fname) or "").strip():
            missing.append(fname)
    for fname in ("label", "isrc", "release_date", "release_title", "catalogue_number"):
        if not str(existing_vals.get(fname) or "").strip():
            missing.append(fname)
    if not missing:
        audit["reason"] = "no_missing_fields"
        return [], audit
    targeted_domains = serper_targeted_query_domains(config)
    if targeted_domains and ("bpm" in missing and "key" in missing):
        # Owner-cleared TuneBat exposes BPM/key directly; use the clean targeted query first.
        query = build_targeted_query(identity, missing, cleared_domains=targeted_domains)
    else:
        query = build_query(identity, missing)
    bad = _safe_query_check(query, [str(raw_key), str(getattr(config, "sheet_id", "") or ""), str(getattr(config, "source_folder_id", "") or ""), str(getattr(config, "vault_folder_id", "") or ""), str(track.file_id)])
    if bad:
        audit["reason"] = bad
        return [], audit
    try:
        resolved_exp = resolve_export_dir(config=config, create=True)
        ledger = ledger or SerperLedger(pathlib.Path(resolved_exp["path"]) / "serper_metadata_ledger")
    except Exception:
        ledger = ledger or SerperLedger(pathlib.Path(getattr(config, "config_dir", ".")) / "serper_metadata_ledger")
    gl = str(config.get("SERPER_GL", DEFAULT_GL) or DEFAULT_GL).lower()
    hl = str(config.get("SERPER_HL", DEFAULT_HL) or DEFAULT_HL).lower()
    num = int(config.get("SERPER_NUM", DEFAULT_NUM) or DEFAULT_NUM)
    retention_ok = serper_retention_permitted(config)
    ckey = SerperLedger.compute_cache_key(query=query, gl=gl, hl=hl, num=num)
    cache = ledger.load_cache() if retention_ok else {}
    cached = ledger.get_cached(ckey, cache=cache) if retention_ok else None
    if cached is not None:
        response = cached.get("response") or {}
        audit.update(status="cache_hit", queries=0, credits_reported=0)
    else:
        budget = SerperCreditBudget(max_credits=min(2, getattr(config, "serper_max_credits", 25) or 25))
        client = SerperClient(
            raw_key, max_credits=budget.max_credits, timeout=float(config.get("SERPER_TIMEOUT_SECONDS", 20) or 20),
            gl=gl, hl=hl, num=num, http_transport=http_transport, credit_budget=budget,
        )
        res = client.search_batch([{"key": "normal_research", "q": query}], gl=gl, hl=hl, num=num)
        qres = (res.get("results") or {}).get("normal_research") or {}
        audit["queries"] = int(res.get("queries_sent") or 0)
        audit["credits_reported"] = int(res.get("reported_credits") or 0)
        audit["credits_estimated"] = int(res.get("estimated_credits") or 0)
        if qres.get("status") != "ok" or not isinstance(qres.get("response"), dict):
            audit["status"] = str(qres.get("status") or res.get("status") or "error")
            audit["reason"] = str(qres.get("error") or res.get("error") or "")[:160]
            return [], audit
        response = qres["response"]
        if retention_ok:
            ledger.put_cached(
                ckey,
                {
                    "q": query, "gl": gl, "hl": hl, "num": num, "policy_version": SERPER_EXTRACT_VERSION,
                    "response": response, "cached_utc": _utc_now(), "ttl_seconds": int(config.get("SERPER_CACHE_TTL_SECONDS", DEFAULT_POSITIVE_TTL_SECONDS) or DEFAULT_POSITIVE_TTL_SECONDS),
                    "negative": not bool(response.get("organic")), "credits": 1,
                },
                cache=cache,
            )
        audit["status"] = "ok"
    extraction = extract_from_response(
        response,
        identity=identity,
        local_meta={"isrc": meta.isrc, "duration": meta.duration, "genre": existing_vals.get("genre", "")},
        query=query,
    )
    candidates = candidates_from_extraction(extraction, identity, content_version=str(getattr(meta, "version", "") or ""))
    allowed_families = set(durable_sources)
    filtered: List[Candidate] = []
    for cand in candidates:
        fam = canonical_provider_family(cand.source_family or cand.provider)
        if fam not in allowed_families:
            continue
        supplies = []
        if cand.bpm is not None:
            supplies.append("bpm")
        if str(cand.key or "").strip():
            supplies.append("key")
        if cand.genre:
            supplies.extend(["genre", "subgenre"])
        if cand.isrc:
            supplies.append("isrc")
        if cand.release_year is not None:
            supplies.append("release_year")
        if cand.labels:
            supplies.append("label")
        if str((cand.source_metadata or {}).get("catalogue_number") or "").strip():
            supplies.append("catalogue_number")
        if any(is_provider_field_permitted(fam, field) for field in supplies):
            filtered.append(cand)
    candidates = filtered
    audit["matches"] = len(candidates)
    audit["accepted_results"] = len(extraction.get("accepted_results") or [])
    audit["rejected_results"] = len(extraction.get("rejected_results") or [])
    audit["durable_sources"] = sorted(allowed_families)
    audit["raw_response_retention"] = bool(retention_ok)
    audit["diagnostics"] = dict(extraction.get("diagnostics") or {})
    return candidates, audit
