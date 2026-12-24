"""Real research provider adapters for MusicVault V3.

The adapters mirror the existing V2 provider endpoints and configuration keys
but return V3 ``SearchResult`` objects.  They never copy query artist/title into
a provider response, never expose secrets in diagnostics, and never perform
network I/O when ``allow_network`` is False.  Offline/cache-only lookups use
HDRR's migrated local catalogue, legacy MusicBrainz provider-cache rows, and
V3's direct provider cache (handled by the resolver workflow).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import V3_PACKAGE_VERSION
from .resolver import SOURCE_RULES, SearchProvider, SearchResult, SourcePermissions
from .taxonomy import resolve_parent, resolve_subgenre
from .util import (
    canonical_bpm_int,
    canonical_camelot,
    extract_version_tokens,
    match_track,
    norm,
    norm_family,
    parse_artists,
    version_label_from_title,
    versions_compatible,
)

HDRR_BASE_URL = "https://www.hdrr.info"
_DISALLOWED_HDRR_PREFIXES = ("/api/", "/share/", "/media/img/")
HDRR_GENRE_MAP: Dict[str, Tuple[str, str]] = {
    "hardstyle": ("Hardstyle", ""),
    "rawstyle": ("Hardstyle", "Rawstyle"),
    "euphorichardstyle": ("Hardstyle", "Euphoric"),
    "mainstreamhardstyle": ("Hardstyle", "Mainstream"),
    "mainsteamhardstyle": ("Hardstyle", "Mainstream"),
    "classichardstyle": ("Hardstyle", ""),
    "earlyhardstyle": ("Hardstyle", ""),
    "rawphorichardstyle": ("Hardstyle", ""),
    "rawphoric": ("Hardstyle", ""),
    "xtrarawstyle": ("Hardstyle", ""),
    "experimentalraw": ("Hardstyle", ""),
    "hardcore": ("Hardcore", ""),
    "happyhardcore": ("Hardstyle", "HappyHardcore"),
    "ukhardcore": ("Hardstyle", "HappyHardcore"),
    "deephappyhardcore": ("Hardstyle", "HappyHardcore"),
    "frenchcore": ("Hardcore", "Frenchcore"),
    "uptempo": ("Hardcore", "Uptempo"),
    "uptempohardcore": ("Hardcore", "Uptempo"),
    "gabber": ("Hardcore", "Gabber"),
    "gabba": ("Hardcore", "Gabber"),
    "speedcore": ("Hardcore", "Speedcore"),
    "hardcoretechno": ("Hardcore", ""),
    "mainstreamhardcore": ("Hardcore", ""),
    "techno": ("Techno", ""),
    "hardtechno": ("Techno", ""),
}
_HDRR_ANTI_BOT_RE = re.compile(
    r"(?:cf-turnstile|g-recaptcha|h-captcha|Just a moment\.\.\.|Enable JavaScript and cookies to continue|verify you are human)",
    re.I,
)
_GENERIC_GENRE_WORDS = {"electronic", "edm", "dance", "music", "club", "danceclub", "harddance", "djlibrary", "dj"}


class ProviderConfigError(RuntimeError):
    pass


class ProviderError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _cfg_get(config: Any, key: str, default: str = "") -> str:
    if config is None:
        return os.environ.get(key, default) or default
    try:
        val = config.get(key, default)
    except Exception:
        val = os.environ.get(key, default)
    return str(val if val is not None else default).strip()


def _has_config_flag(config: Any, key: str) -> bool:
    return bool(_cfg_get(config, key, ""))


def _policy_blockers(config: Any, family: str, probes: Sequence[str], credentials: Sequence[str]) -> Dict[str, Any]:
    config_obj = config
    permissions = SourcePermissions.from_config(config_obj) if config_obj is not None else SourcePermissions.default()
    blockers: List[str] = []
    # Field permission / excluded / unknown checks.
    for field in probes:
        ok, why = permissions.family_state(family, field, "research", historical=False)
        if not ok and why not in blockers:
            blockers.append(why)
        break
    cred_status: Dict[str, str] = {}
    for env in credentials:
        value = _cfg_get(config_obj, env, "")
        cred_status[env] = "SET" if value else "EMPTY"
        if not value:
            blockers.append(f"missing_credentials:{env}")
    # Policy disabled/terms should be listed even when no credential exists.
    if any(b.startswith("missing_credentials:") for b in blockers) and not any(
        b in ("provider_disabled_by_policy", "provider_terms_not_cleared", "excluded_signal_analysis_family") for b in blockers
    ):
        # family_state already returned the first policy reason; re-check disabled explicitly.
        fam = norm_family(family)
        if fam in permissions.disabled_families and "provider_disabled_by_policy" not in blockers:
            blockers.append("provider_disabled_by_policy")
    return {"blockers": blockers, "credentials": cred_status, "enabled": not blockers, "reason": blockers[0] if blockers else ""}


class HTTPProvider(SearchProvider):
    name = "base"
    source_family = "base"
    requires_network = True
    offline_cache_capable = False
    credential_env: Tuple[str, ...] = ()

    def __init__(
        self,
        *,
        config: Any = None,
        http_get: Optional[Callable[..., Any]] = None,
        timeout: float = 15.0,
        max_requests: int = 8,
        sleep_fn: Optional[Callable[[float], None]] = None,
        clock_fn: Optional[Callable[[], float]] = None,
        max_retries: int = 2,
    ):
        self.config = config
        self._http_get = http_get
        self.timeout = float(timeout)
        self.max_requests = max(1, int(max_requests))
        self.sleep_fn = sleep_fn or time.sleep
        self.clock_fn = clock_fn or time.monotonic
        self.max_retries = max(0, int(max_retries))
        self.request_count = 0
        self.retry_count = 0
        self.last_diagnostics: Dict[str, Any] = {}
        self._cache_conn: Any = None
        self._last_request_ts: Optional[float] = None
        self.cache_hit = False
        self.cache_source = ""

    # -- availability / policy -------------------------------------------
    def available_diagnostics(self, config: Any = None) -> Dict[str, Any]:
        cfg = config if config is not None else self.config
        probes = ("bpm",) if self.source_family in ("audiometa", "sonovault", "getsongbpm", "musicbrainz") else ("genre",)
        info = _policy_blockers(cfg, self.source_family, probes, self.credential_env)
        info["provider"] = self.name
        info["family"] = self.source_family
        info["requires_network"] = self.requires_network
        info["offline_cache_capable"] = self.offline_cache_capable
        return info

    def available(self, config: Any = None) -> Tuple[bool, str]:
        info = self.available_diagnostics(config)
        return bool(info["enabled"]), str(info["reason"])

    # -- cache access ----------------------------------------------------
    def bind_cache(self, conn: Any) -> None:
        self._cache_conn = conn

    def reset_run_diagnostics(self) -> None:
        self.retry_count = 0
        self.cache_hit = False
        self.cache_source = ""
        self.last_diagnostics = {}

    def _read_cache(self, provider_names: Sequence[str], keys: Sequence[str]) -> Optional[Dict[str, Any]]:
        if self._cache_conn is None:
            return None
        for pname in provider_names:
            for key in keys:
                try:
                    row = self._cache_conn.execute(
                        "SELECT response_json, created_utc, ttl_seconds FROM provider_cache WHERE provider=? AND cache_key=?",
                        (pname, key),
                    ).fetchone()
                except Exception:
                    return None
                if row:
                    return {"response_json": row["response_json"], "created_utc": row["created_utc"], "ttl_seconds": row["ttl_seconds"], "key": key}
        return None

    @staticmethod
    def _legacy_cache_keys(url: str, params: Optional[Mapping[str, Any]]) -> List[str]:
        payload = {"u": url, "p": dict(params or {})}
        keys: List[str] = []
        for kwargs in ({"sort_keys": True}, {"sort_keys": True, "separators": (",", ":")}):
            raw = json.dumps(payload, **kwargs)
            keys.append(hashlib.sha256(raw.encode("utf-8")).hexdigest())
        return list(dict.fromkeys(keys))

    # -- HTTP -------------------------------------------------------------
    def _request_json(
        self,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        allow_404: bool = False,
        min_delay: float = 0.0,
    ) -> Any:
        if self.request_count >= self.max_requests:
            raise ProviderError("request_budget_exhausted", retryable=False)
        if min_delay > 0 and self._last_request_ts is not None:
            elapsed = self.clock_fn() - self._last_request_ts
            wait = min_delay - elapsed
            if wait > 0:
                self.sleep_fn(wait)
        self.request_count += 1
        self._last_request_ts = self.clock_fn()
        hdrs = {"Accept": "application/json", "User-Agent": f"MusicVault/{V3_PACKAGE_VERSION}"}
        if headers:
            hdrs.update({str(k): str(v) for k, v in headers.items()})
        try:
            if self._http_get is not None:
                resp = self._http_get(url, params=dict(params or {}) or None, headers=hdrs, timeout=self.timeout)
            else:
                import requests
                resp = requests.get(url, params=dict(params or {}) or None, headers=hdrs, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - redact and classify transport errors
            low = f"{type(exc).__name__}:{exc}".lower()
            if "timeout" in low or "timed out" in low:
                raise ProviderError("timeout", retryable=True) from exc
            raise ProviderError("network_error", retryable=True) from exc
        status = int(getattr(resp, "status_code", 200) or 200)
        resp_headers = getattr(resp, "headers", {}) or {}
        if status == 429:
            retry_after = ""
            try:
                retry_after = str(resp_headers.get("Retry-After", "") or (resp_headers.get("retry-after", "") if hasattr(resp_headers, "get") else ""))
            except Exception:
                retry_after = ""
            raise ProviderError(f"rate_limited:retry_after={retry_after}" if retry_after else "rate_limited", retryable=False)
        if status in (401, 403):
            raise ProviderError("auth_error", retryable=False)
        if status == 404:
            if allow_404:
                return None
            raise ProviderError("not_found", retryable=False)
        if status == 408:
            raise ProviderError("timeout", retryable=True)
        if status >= 500:
            raise ProviderError(f"server_error_{status}", retryable=True)
        if status >= 400:
            raise ProviderError(f"http_{status}", retryable=False)
        try:
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ProviderError("invalid_response", retryable=False) from exc

    def _request_text(
        self,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        allow_404: bool = False,
        min_delay: float = 0.0,
    ) -> Optional[str]:
        """Fetch an HTML/plain-text resource with the same budget/retry/pacing rules."""
        if self.request_count >= self.max_requests:
            raise ProviderError("request_budget_exhausted", retryable=False)
        if min_delay > 0 and self._last_request_ts is not None:
            elapsed = self.clock_fn() - self._last_request_ts
            wait = min_delay - elapsed
            if wait > 0:
                self.sleep_fn(wait)
        self.request_count += 1
        self._last_request_ts = self.clock_fn()
        hdrs = {"Accept": "text/html,application/xhtml+xml", "User-Agent": f"MusicVault/{V3_PACKAGE_VERSION}"}
        if headers:
            hdrs.update({str(k): str(v) for k, v in headers.items()})
        try:
            if self._http_get is not None:
                resp = self._http_get(url, params=dict(params or {}) or None, headers=hdrs, timeout=self.timeout)
            else:
                import requests
                resp = requests.get(url, params=dict(params or {}) or None, headers=hdrs, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            low = f"{type(exc).__name__}:{exc}".lower()
            if "timeout" in low or "timed out" in low:
                raise ProviderError("timeout", retryable=True) from exc
            raise ProviderError("network_error", retryable=True) from exc
        if isinstance(resp, str):
            return resp
        if isinstance(resp, (bytes, bytearray)):
            return bytes(resp).decode("utf-8", errors="replace")
        status = int(getattr(resp, "status_code", 200) or 200)
        resp_headers = getattr(resp, "headers", {}) or {}
        if status == 429:
            retry_after = ""
            try:
                retry_after = str(resp_headers.get("Retry-After", "") or "")
            except Exception:
                retry_after = ""
            raise ProviderError(f"rate_limited:retry_after={retry_after}" if retry_after else "rate_limited", retryable=False)
        if status in (401, 403):
            raise ProviderError("auth_error", retryable=False)
        if status == 404:
            if allow_404:
                return None
            raise ProviderError("not_found", retryable=False)
        if status == 408:
            raise ProviderError("timeout", retryable=True)
        if status >= 500:
            raise ProviderError(f"server_error_{status}", retryable=True)
        if status >= 400:
            raise ProviderError(f"http_{status}", retryable=False)
        return str(getattr(resp, "text", "") or "")

    def _set_diag(self, **kwargs: Any) -> None:
        base = {
            "provider": self.name,
            "family": self.source_family,
            "network_attempted": False,
            "cache_hit": bool(self.cache_hit),
            "cache_source": self.cache_source,
            "request_count": self.request_count,
            "retries": self.retry_count,
            "lookup_result": "",
            "rejected": {},
            "artist_hits": [],
            "artist_genres": [],
        }
        base.update(kwargs)
        self.last_diagnostics = base


def _as_items(payload: Any, *keys: str) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in keys:
        node = payload.get(key)
        if isinstance(node, list):
            return [x for x in node if isinstance(x, dict)]
        if isinstance(node, dict):
            for subkey in ("items", "results", "tracks", "song", "search"):
                sub = node.get(subkey)
                if isinstance(sub, list):
                    return [x for x in sub if isinstance(x, dict)]
    for key in ("items", "results", "data", "hits", "tracks", "recordings", "search", "songs"):
        node = payload.get(key)
        if isinstance(node, list):
            return [x for x in node if isinstance(x, dict)]
        if isinstance(node, dict):
            for subkey in ("items", "results", "tracks", "song", "search"):
                sub = node.get(subkey)
                if isinstance(sub, list):
                    return [x for x in sub if isinstance(x, dict)]
    return []


def _artist_names(value: Any) -> List[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, dict):
        for k in ("name", "title", "artist"):
            if value.get(k):
                return [str(value[k])]
        return []
    if isinstance(value, list):
        out: List[str] = []
        for item in value:
            if isinstance(item, dict):
                for k in ("name", "title"):
                    if item.get(k):
                        out.append(str(item[k]))
                        break
                else:
                    if isinstance(item.get("artist"), dict) and item["artist"].get("name"):
                        out.append(str(item["artist"]["name"]))
            elif str(item).strip():
                out.append(str(item).strip())
        return out
    return []


def _seconds(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        text = str(value).strip()
        m = re.fullmatch(r"(\d+):(\d{1,2})", text)
        if not m:
            return None
        return int(m.group(1)) * 60 + int(m.group(2))
    if num <= 0:
        return None
    if num > 10000:
        return round(num / 1000.0, 3)
    return round(num, 3)


def _taxonomy_genres(labels: Iterable[Any]) -> Tuple[List[str], List[str]]:
    parents: List[str] = []
    subs: List[str] = []
    for raw in labels or []:
        text = str(raw or "").strip()
        if not text or norm(text) in _GENERIC_GENRE_WORDS:
            continue
        sub_res = resolve_subgenre(text)
        parent_res = resolve_parent(text)
        parent = str(parent_res.get("canonical") or (sub_res.get("parent") if sub_res.get("canonical") else "") or "").strip()
        sub = str(sub_res.get("canonical") or "").strip()
        if parent and parent not in parents:
            parents.append(parent)
        if sub and sub_res.get("parent") == parent and sub not in subs:
            subs.append(sub)
    return parents, subs


def _camelot_from_key_mode(raw_key: Any, mode_raw: Any = None) -> str:
    if raw_key is None:
        return ""
    s = str(raw_key).strip()
    if s.lower() in ("", "none", "null"):
        return ""
    mode = "" if mode_raw is None else str(mode_raw).strip().lower()
    # AudioMeta commonly returns pitch-class 0..11 plus mode.
    if re.fullmatch(r"\d{1,2}", s):
        try:
            pc = int(s) % 12
        except ValueError:
            return ""
        names = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
        if mode in ("1", "major", "maj", "m"):
            mode_word = "major"
        elif mode in ("0", "minor", "min"):
            mode_word = "minor"
        else:
            mode_word = "major"
        return canonical_camelot(f"{names[pc]} {mode_word}")
    if mode in ("major", "maj", "minor", "min") and not re.search(r"(?:maj|min|major|minor)", s, re.I):
        return canonical_camelot(f"{s} {mode}")
    return canonical_camelot(s)


class HDRRProvider(HTTPProvider):
    name = "HDRR"
    source_family = "hdrr"
    requires_network = True
    offline_cache_capable = True
    credential_env = ()

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.min_delay = 2.0

    def available_diagnostics(self, config: Any = None) -> Dict[str, Any]:
        info = super().available_diagnostics(config)
        if not info["enabled"] and info["reason"] in ("provider_disabled_by_policy", "excluded_signal_analysis_family"):
            info["offline_cache_capable"] = False
        return info

    @staticmethod
    def _map_genre(raw_slug: str, raw_label: str) -> Tuple[str, str]:
        for candidate in (raw_slug, raw_label):
            key = norm(candidate or "")
            if key in HDRR_GENRE_MAP:
                return HDRR_GENRE_MAP[key]
        parents, subs = _taxonomy_genres([raw_label or raw_slug])
        return (parents[0] if parents else ""), (subs[0] if subs else "")

    def _local_search(self, conn: Any, artist: str, title: str, isrc: str) -> Tuple[List[SearchResult], Dict[str, Any]]:
        diag: Dict[str, Any] = {
            "lookup_result": "",
            "rejected": {},
            "artist_hits": [],
            "artist_genres": [],
            "local_track_candidates": 0,
            "local_exact_hits": 0,
        }
        if conn is None:
            diag["lookup_result"] = "local_cache_unavailable"
            return [], diag
        base_title, tokens, remixer = extract_version_tokens(title)
        q_base = base_title or norm(title)
        rows = []
        try:
            if q_base:
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM hdrr_tracks WHERE base_title=? OR norm_title=? OR lower(title)=? LIMIT 80",
                    (q_base, q_base, str(title).strip().lower()),
                ).fetchall()]
            if not rows:
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM hdrr_tracks WHERE norm_title LIKE ? OR base_title LIKE ? LIMIT 40",
                    (f"%{q_base}%", f"%{q_base}%"),
                ).fetchall()]
        except Exception:
            rows = []
        diag["local_track_candidates"] = len(rows)
        results: List[SearchResult] = []
        rejected = diag["rejected"]
        for row in rows:
            try:
                artists = json.loads(row.get("artists_json") or "[]")
            except Exception:
                artists = []
            if not isinstance(artists, list):
                artists = [str(artists)]
            actual_title = str(row.get("title") or "")
            actual_isrc = str(row.get("isrc") or "").strip()
            if isrc and actual_isrc and isrc.strip().upper() != actual_isrc.upper():
                rejected["isrc_mismatch"] = rejected.get("isrc_mismatch", 0) + 1
                continue
            if not actual_title or not artists or not match_track(artist, title, actual_title, artists):
                rejected["title_artist_or_version_mismatch"] = rejected.get("title_artist_or_version_mismatch", 0) + 1
                continue
            parent, sub = self._map_genre(str(row.get("raw_genre_slug") or ""), str(row.get("raw_genre_label") or ""))
            slug = str(row.get("track_slug") or "")
            results.append(SearchResult(
                provider=self.name,
                source_family=self.source_family,
                source_url=f"{HDRR_BASE_URL}/tracks/{urllib.parse.quote(slug, safe='')}" if slug else "",
                source_reference=f"hdrr_track:{slug}" if slug else "",
                artist=", ".join(str(x) for x in artists),
                title=actual_title,
                version=version_label_from_title(actual_title),
                isrc=actual_isrc,
                duration=_seconds(row.get("duration")) if "duration" in row else None,
                genres=[parent] if parent else [],
                subgenres=[sub] if sub else [],
                confidence="MEDIUM",
                verification="Exact title/artist match; HDRR local catalogue track-level match",
                license_code="hdrr_public_cache",
                source_version=f"hdrr_local:{row.get('updated_utc') or ''}",
                raw={
                    "track_slug": slug,
                    "raw_genre_slug": row.get("raw_genre_slug") or "",
                    "raw_genre_label": row.get("raw_genre_label") or "",
                    "cached": True,
                    "evidence_origin": "hdrr_local_catalogue",
                },
            ))
        diag["local_exact_hits"] = len(results)
        # Artist hint diagnostics (never turned into an invented track match).
        artist_tokens = sorted({norm(a) for a in parse_artists(artist) if norm(a)})
        artist_rows: List[Dict[str, Any]] = []
        if artist_tokens:
            placeholders = ",".join("?" for _ in artist_tokens)
            try:
                artist_rows = [dict(r) for r in conn.execute(
                    f"SELECT artist_slug, name, genres_json, total_tracks FROM hdrr_artists WHERE norm_name IN ({placeholders}) OR lower(name) IN ({placeholders}) LIMIT 20",
                    tuple(artist_tokens) + tuple(str(a).lower() for a in artist_tokens),
                ).fetchall()]
            except Exception:
                artist_rows = []
        genres: List[str] = []
        names: List[str] = []
        for ar in artist_rows:
            nm = str(ar.get("name") or "")
            if nm:
                names.append(nm)
            try:
                gs = json.loads(ar.get("genres_json") or "[]")
            except Exception:
                gs = []
            if isinstance(gs, list):
                for g in gs:
                    if str(g).strip() and str(g).strip() not in genres:
                        genres.append(str(g).strip())
        diag["artist_hits"] = names
        diag["artist_genres"] = genres
        if results:
            diag["lookup_result"] = "local_exact_track_hit"
        elif rejected.get("isrc_mismatch"):
            diag["lookup_result"] = "local_track_isrc_mismatch"
        elif rows:
            diag["lookup_result"] = "local_title_matches_no_exact_version"
        elif artist_rows:
            diag["lookup_result"] = "artist_found_no_exact_track"
        else:
            diag["lookup_result"] = "no_local_track_or_artist_match"
        return results, diag

    @staticmethod
    def _allowed_hdrr_path(url: str) -> str:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme or parsed.netloc:
            if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "www.hdrr.info":
                raise ProviderError("hdrr_disallowed_host")
        path = urllib.parse.unquote(parsed.path or "/")
        if path in ("/api", "/share", "/media/img") or any(path.startswith(p) for p in _DISALLOWED_HDRR_PREFIXES):
            raise ProviderError("hdrr_disallowed_path")
        return url

    @staticmethod
    def _slugify(value: str) -> str:
        import unicodedata
        ascii_txt = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii")
        return re.sub(r"[^a-z0-9]+", "-", ascii_txt.lower()).strip("-")

    @staticmethod
    def _parse_track_html(html_text: str, slug: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {"title": "", "artists": [], "isrc": "", "genres": [], "raw_genre_label": "", "duration": None}
        if not html_text:
            return out
        if _HDRR_ANTI_BOT_RE.search(html_text):
            raise ProviderError("anti_bot_gate", retryable=False)
        for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html_text, flags=re.S | re.I):
            try:
                ld = json.loads(m.group(1).strip())
            except Exception:
                continue
            items = ld if isinstance(ld, list) else [ld]
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("@type") or "").lower() not in ("musicrecording", "track", "musicsong"):
                    continue
                out["title"] = str(item.get("name") or out["title"]).strip()
                out["artists"] = _artist_names(item.get("byArtist") or item.get("artist") or [])
                out["isrc"] = str(item.get("isrcCode") or item.get("isrc") or out["isrc"]).strip()
                raw_g = item.get("genre")
                if isinstance(raw_g, list):
                    out["genres"] = [str(x).strip() for x in raw_g if str(x).strip()]
                elif isinstance(raw_g, str) and raw_g.strip():
                    out["genres"] = [raw_g.strip()]
                out["duration"] = _seconds(item.get("duration"))
        if not out["title"]:
            h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, flags=re.S | re.I)
            if h1:
                out["title"] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h1.group(1))).strip()
        if not out["isrc"]:
            m = re.search(r"\b([A-Z]{2}[A-Z0-9]{3}\d{7})\b", html_text)
            if m:
                out["isrc"] = m.group(1)
        if not out["genres"]:
            for m in re.finditer(r'href="/(?:genres|genre)/([a-z0-9\-]+)[^"]*"[^>]*>(.*?)</a>', html_text, flags=re.S | re.I):
                label = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(2))).strip()
                if label and label not in out["genres"]:
                    out["genres"].append(label)
            if out["genres"]:
                out["raw_genre_label"] = out["genres"][0]
        return out

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        self.reset_run_diagnostics()
        results, diag = self._local_search(self._cache_conn, artist, title, isrc)
        diag.update({"network_attempted": False, "cache_source": "hdrr_local_catalogue" if results else "", "cache_hit": bool(results)})
        if results:
            self._set_diag(**diag)
            return results
        # Negative local cache is informative but does not fabricate a match.
        if self._cache_conn is not None:
            try:
                qkey = f"hdrr_negative:{norm(artist)}:{norm(title)}"
                neg = self._cache_conn.execute(
                    "SELECT fetched_utc FROM hdrr_negative_lookups WHERE lookup_key=? OR lookup_key LIKE ? LIMIT 1",
                    (qkey, f"%:{norm(artist)}:{norm(title)}"),
                ).fetchone()
                if neg:
                    diag["negative_cache_hit"] = True
                    diag["negative_cache_fetched_utc"] = str(neg["fetched_utc"] or "")
            except Exception:
                pass
        if not allow_network:
            diag["lookup_result"] = diag.get("lookup_result") or "local_cache_miss_no_network"
            diag["offline_cache_miss"] = True
            self._set_diag(**diag)
            return []
        slug = self._slugify(title)
        if not slug:
            diag["lookup_result"] = "no_safe_hdrr_slug"
            self._set_diag(**diag)
            return []
        url = self._allowed_hdrr_path(f"{HDRR_BASE_URL}/tracks/{slug}")
        html_text = self._request_text(url, allow_404=True, min_delay=self.min_delay)
        diag["network_attempted"] = True
        if html_text is None:
            diag["lookup_result"] = "live_track_page_404"
            self._set_diag(**diag)
            return []
        parsed = self._parse_track_html(html_text, slug)
        if not parsed.get("title") or not parsed.get("artists"):
            diag["lookup_result"] = "live_track_html_no_structured_identity"
            self._set_diag(**diag)
            return []
        if not match_track(artist, title, parsed["title"], parsed["artists"]):
            diag["lookup_result"] = "live_track_html_identity_mismatch"
            diag["rejected"] = {"title_artist_or_version_mismatch": 1}
            self._set_diag(**diag)
            return []
        parent, sub = self._map_genre("", (parsed.get("genres") or [""])[0])
        raw_g = parsed.get("raw_genre_label") or ((parsed.get("genres") or [""])[0])
        res = SearchResult(
            provider=self.name, source_family=self.source_family, source_url=url,
            source_reference=f"hdrr_track:{slug}", artist=", ".join(parsed["artists"]),
            title=parsed["title"], version=version_label_from_title(parsed["title"]),
            isrc=parsed.get("isrc") or "", duration=parsed.get("duration"),
            genres=[parent] if parent else [], subgenres=[sub] if sub else [],
            confidence="MEDIUM", verification="Exact title/artist match; HDRR live track page",
            license_code="hdrr_public_html", source_version="hdrr_live_html",
            raw={"track_slug": slug, "raw_genre_label": raw_g, "cached": False, "evidence_origin": "hdrr_live_html"},
        )
        diag["lookup_result"] = "live_track_html_exact_track_hit"
        self._set_diag(**diag)
        return [res]


class AudioMetaProvider(HTTPProvider):
    name = "AudioMeta"
    source_family = "audiometa"
    credential_env = ("AUDIOMETA_API_KEY",)
    BASE = "https://api.audiometa.io/v1"

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        self.reset_run_diagnostics()
        key = _cfg_get(self.config, "AUDIOMETA_API_KEY")
        if not key:
            self._set_diag(lookup_result="missing_credentials", error="missing_credentials:AUDIOMETA_API_KEY")
            return []
        if not allow_network:
            self._set_diag(lookup_result="offline_no_network")
            return []
        headers = {"Authorization": f"Bearer {key}"}
        diag: Dict[str, Any] = {"network_attempted": True, "lookup_result": "empty_response", "rejected": {}}
        self._set_diag(**diag)
        search = self._request_json(f"{self.BASE}/search", params={"q": f"{artist} {title}".strip(), "type": "track", "limit": 25}, headers=headers)
        items = _as_items(search, "tracks", "items", "results", "data", "hits")
        hits: List[Dict[str, Any]] = []
        rejected = 0
        for item in items:
            t_title = str(item.get("name") or item.get("title") or "").strip()
            artists = _artist_names(item.get("artists") or item.get("artist"))
            if not t_title or not artists or not match_track(artist, title, t_title, artists):
                rejected += 1
                continue
            hits.append(item)
        if not hits:
            diag["lookup_result"] = "no_exact_search_match"
            diag["rejected"] = {"title_artist_or_version_mismatch": rejected}
            self._set_diag(**diag)
            return []
        results: List[SearchResult] = []
        for item in hits[:2]:
            track_id = str(item.get("id") or item.get("track_id") or "").strip()
            track_data: Dict[str, Any] = item
            detail_url = f"{self.BASE}/tracks/{urllib.parse.quote(track_id, safe='')}" if track_id else ""
            if track_id and "audio_features" not in item:
                detail = self._request_json(detail_url, headers=headers, allow_404=True)
                if isinstance(detail, dict):
                    inner = detail.get("data") if isinstance(detail.get("data"), dict) else detail
                    track_data = inner if isinstance(inner, dict) else item
            t_title = str(track_data.get("name") or track_data.get("title") or item.get("name") or item.get("title") or "").strip()
            artists = _artist_names(track_data.get("artists") or item.get("artists") or track_data.get("artist") or item.get("artist"))
            if not t_title or not artists or not match_track(artist, title, t_title, artists):
                diag["rejected"] = {"post_detail_identity_mismatch": 1}
                continue
            features = track_data.get("audio_features") if isinstance(track_data.get("audio_features"), dict) else {}
            tempo = features.get("tempo", features.get("bpm"))
            bpm = None
            if tempo is not None:
                try:
                    bpm = round(float(tempo), 1)
                except (TypeError, ValueError):
                    bpm = None
            k_raw = features.get("key", track_data.get("key"))
            m_raw = features.get("mode", track_data.get("mode"))
            key_cam = _camelot_from_key_mode(k_raw, m_raw)
            ext_ids = track_data.get("external_ids") if isinstance(track_data.get("external_ids"), dict) else {}
            item_isrc = str(track_data.get("isrc") or ext_ids.get("isrc") or item.get("isrc") or "").strip()
            src_url = str(track_data.get("href") or track_data.get("url") or item.get("href") or item.get("url") or detail_url or "").strip()
            results.append(SearchResult(
                provider=self.name, source_family=self.source_family, source_url=src_url,
                source_reference=f"audiometa:{track_id}" if track_id else "",
                artist=", ".join(artists), title=t_title, version=version_label_from_title(t_title),
                isrc=item_isrc, duration=_seconds(track_data.get("duration_ms") or track_data.get("duration")),
                bpm=bpm, key=key_cam or None, genres=[], subgenres=[], confidence="MEDIUM",
                verification="Exact title/artist match", license_code="audiometa_api",
                source_version="audiometa_v1",
                raw={"track_id": track_id, "raw_key": k_raw, "raw_mode": m_raw, "evidence_origin": "audiometa_search_detail"},
            ))
        diag["lookup_result"] = "exact_track_hit" if results else "parsed_no_exact_track"
        self._set_diag(**diag)
        return results


class SonoVaultProvider(HTTPProvider):
    name = "SonoVault"
    source_family = "sonovault"
    credential_env = ("SONOVAULT_API_KEY",)
    BASE = "https://api.sonovault.now/v1"

    def _parse_item(self, item: Mapping[str, Any]) -> Optional[SearchResult]:
        t_title = str(item.get("title") or "").strip()
        artists = _artist_names(item.get("artists") or item.get("artist"))
        if not t_title or not artists:
            return None
        raw_labels: List[str] = []
        for key in ("genre", "subgenre", "genres", "subgenres"):
            val = item.get(key)
            if isinstance(val, list):
                raw_labels.extend(_artist_names(val))
            elif isinstance(val, str) and val.strip():
                raw_labels.append(val.strip())
        parents, subs = _taxonomy_genres(raw_labels)
        raw_key = item.get("key_alphanumeric") or item.get("key_open") or item.get("key_musical") or item.get("key")
        key_cam = canonical_camelot(raw_key)
        bpm = None
        if item.get("bpm") is not None:
            try:
                bpm = round(float(item["bpm"]), 1)
            except (TypeError, ValueError):
                bpm = None
        track_id = str(item.get("id") or item.get("track_id") or "").strip()
        url = str(item.get("url") or item.get("href") or (f"{self.BASE}/tracks/{urllib.parse.quote(track_id, safe='')}" if track_id else "")).strip()
        isrc = str(item.get("isrc") or "").strip()
        return SearchResult(
            provider=self.name, source_family=self.source_family, source_url=url,
            source_reference=f"sonovault:{track_id}" if track_id else (f"sonovault_isrc:{isrc}" if isrc else ""),
            artist=", ".join(artists), title=t_title, version=version_label_from_title(t_title),
            isrc=isrc, duration=_seconds(item.get("duration_ms") or item.get("duration")),
            bpm=bpm, key=key_cam or None, genres=parents, subgenres=subs, confidence="MEDIUM",
            verification="Exact title/artist match", license_code="sonovault_api",
            source_version="sonovault_v1",
            raw={"track_id": track_id, "raw_key": str(raw_key or ""), "raw_genre_labels": raw_labels, "evidence_origin": "sonovault_track_search"},
        )

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        self.reset_run_diagnostics()
        key = _cfg_get(self.config, "SONOVAULT_API_KEY")
        if not key:
            self._set_diag(lookup_result="missing_credentials", error="missing_credentials:SONOVAULT_API_KEY")
            return []
        if not allow_network:
            self._set_diag(lookup_result="offline_no_network")
            return []
        headers = {"x-api-key": key}
        resp = self._request_json(f"{self.BASE}/tracks/search", params={"artist": artist, "title": title, "limit": 10}, headers=headers)
        rows = _as_items(resp, "results", "tracks", "items", "data")
        results: List[SearchResult] = []
        rejected = 0
        for row in rows:
            cand = self._parse_item(row)
            if cand is None:
                continue
            if not match_track(artist, title, cand.title, [cand.artist]):
                rejected += 1
                continue
            results.append(cand)
        diag: Dict[str, Any] = {"network_attempted": True, "lookup_result": "exact_track_hit" if results else "no_exact_search_match", "rejected": {"title_artist_or_version_mismatch": rejected} if rejected else {}}
        if not results and isrc:
            resp2 = self._request_json(f"{self.BASE}/tracks/isrc/{urllib.parse.quote(isrc.strip(), safe='')}", headers=headers, allow_404=True)
            if isinstance(resp2, dict):
                item = resp2.get("track") if isinstance(resp2.get("track"), dict) else resp2
                cand = self._parse_item(item) if isinstance(item, dict) else None
                if cand and match_track(artist, title, cand.title, [cand.artist]):
                    results.append(cand)
                    diag["lookup_result"] = "exact_isrc_endpoint_hit"
        self._set_diag(**diag)
        return results


class MusicBrainzProvider(HTTPProvider):
    name = "MusicBrainz"
    source_family = "musicbrainz"
    credential_env = ()
    offline_cache_capable = True
    BASE = "https://musicbrainz.org/ws/2/recording"
    MIN_DELAY = 1.1

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self._contact_configured = True

    def _contact(self) -> str:
        raw = _cfg_get(self.config, "MUSICBRAINZ_CONTACT", "https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-")
        return raw or "https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-"

    def _headers(self) -> Dict[str, str]:
        return {"User-Agent": f"MusicVault/{V3_PACKAGE_VERSION} ({self._contact()})"}

    @staticmethod
    def _parse_recording(rec: Mapping[str, Any], detail: Optional[Mapping[str, Any]] = None) -> SearchResult | None:
        rid = str(rec.get("id") or "").strip()
        rec_title = str(rec.get("title") or "").strip()
        artists = _artist_names(rec.get("artist-credit") or rec.get("artists") or [])
        if not rid or not rec_title or not artists:
            return None
        d = detail if isinstance(detail, Mapping) else {}
        tags: List[str] = []
        for field in ("genres", "tags"):
            for item in (d.get(field) or []):
                if isinstance(item, dict) and item.get("name") and int(item.get("count", 1) or 0) > 0:
                    tags.append(str(item["name"]))
        parents, subs = _taxonomy_genres(tags)
        isrcs = [str(x).strip() for x in (d.get("isrcs") or rec.get("isrcs") or []) if str(x).strip()]
        return SearchResult(
            provider="MusicBrainz", source_family="musicbrainz",
            source_url=f"https://musicbrainz.org/recording/{urllib.parse.quote(rid, safe='')}",
            source_reference=f"musicbrainz:{rid}",
            artist=", ".join(artists), title=rec_title, version=version_label_from_title(rec_title),
            isrc=isrcs[0] if isrcs else "", duration=_seconds(d.get("length") or rec.get("length")),
            genres=parents, subgenres=subs, confidence="MEDIUM",
            verification="Exact title/artist match", license_code="cc0",
            source_version="musicbrainz_ws2",
            raw={"recording_id": rid, "raw_tags": tags, "isrcs": isrcs, "evidence_origin": "musicbrainz_recording"},
        )

    def _queries(self, artist: str, title: str, isrc: str) -> List[str]:
        queries: List[str] = []
        if isrc.strip():
            queries.append(f"isrc:{isrc.strip()}")
        clean_title = str(title or "").replace('"', " ").strip()
        clean_artist = str(artist or "").replace('"', " ").strip()
        if clean_title and clean_artist:
            queries.append(f'recording:"{clean_title}" AND artist:"{clean_artist}"')
        return queries

    def _cached_payload(self, url: str, params: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        keys = self._legacy_cache_keys(url, params)
        cached = self._read_cache(("musicbrainz", "MusicBrainz"), keys)
        if not cached:
            return None
        try:
            data = json.loads(cached["response_json"])
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        self.cache_hit = True
        self.cache_source = "musicbrainz_legacy_provider_cache"
        return {"data": data, "created_utc": cached.get("created_utc") or "", "key": cached.get("key") or ""}

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        self.reset_run_diagnostics()
        queries = self._queries(artist, title, isrc)
        diag: Dict[str, Any] = {"network_attempted": False, "lookup_result": "no_query_available", "rejected": {}}
        if not queries:
            self._set_diag(**diag)
            return []
        search_payload: Optional[Dict[str, Any]] = None
        search_meta: Dict[str, Any] = {}
        used_query = ""
        # 1. Legacy cache replay first (works fully offline and avoids unnecessary quota).
        for q in queries:
            params = {"query": q, "fmt": "json", "limit": 15}
            hit = self._cached_payload(self.BASE, params)
            if hit:
                search_payload = hit["data"]
                search_meta = hit
                used_query = q
                diag["cache_hit"] = True
                diag["cache_source"] = self.cache_source
                break
        # 2. Live fetch when allowed and no cache.
        if search_payload is None and allow_network:
            diag["network_attempted"] = True
            for idx, q in enumerate(queries):
                params = {"query": q, "fmt": "json", "limit": 15}
                payload = self._request_json(self.BASE, params=params, headers=self._headers(), min_delay=self.MIN_DELAY if idx else 0.0)
                if isinstance(payload, dict):
                    search_payload = payload
                    used_query = q
                    diag["cache_source"] = "live_musicbrainz_api"
                    break
        elif search_payload is None and not allow_network:
            diag["lookup_result"] = "offline_cache_miss_no_network"
            self._set_diag(**diag)
            return []
        if search_payload is None:
            diag["lookup_result"] = "empty_response"
            self._set_diag(**diag)
            return []
        rows = _as_items(search_payload, "recordings")
        matched: List[Tuple[Dict[str, Any], List[str]]] = []
        for rec in rows:
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            artists = _artist_names(rec.get("artist-credit") or rec.get("artists") or [])
            r_title = str(rec.get("title") or "")
            if r_title and artists and match_track(artist, title, r_title, artists):
                matched.append((rec, artists))
            else:
                diag["rejected"]["title_artist_or_version_mismatch"] = int(diag["rejected"].get("title_artist_or_version_mismatch", 0)) + 1
        results: List[SearchResult] = []
        for rec, _artists in matched[:3]:
            rid = str(rec.get("id"))
            detail_url = f"{self.BASE}/{urllib.parse.quote(rid, safe='')}"
            detail_params = {"fmt": "json", "inc": "isrcs+genres+tags+releases"}
            detail: Optional[Dict[str, Any]] = None
            cached_detail = self._cached_payload(detail_url, detail_params)
            if cached_detail:
                detail = cached_detail["data"]
                diag["cache_hit"] = True
                diag["cache_source"] = diag.get("cache_source") or "musicbrainz_legacy_provider_cache"
            elif allow_network:
                try:
                    d = self._request_json(detail_url, params=detail_params, headers=self._headers(), min_delay=self.MIN_DELAY, allow_404=True)
                    if isinstance(d, dict):
                        detail = d
                except ProviderError as exc:
                    if exc.code not in ("not_found", "request_budget_exhausted"):
                        raise
            parsed = self._parse_recording(rec, detail)
            if parsed is not None:
                results.append(parsed)
        diag["lookup_result"] = "exact_track_hit" if results else "no_exact_search_match"
        diag["query_used"] = used_query
        self._set_diag(**diag)
        return results


class DiscogsProvider(HTTPProvider):
    name = "Discogs release"
    source_family = "discogs"
    credential_env = ("DISCOGS_TOKEN",)
    BASE = "https://api.discogs.com"

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        self.reset_run_diagnostics()
        token = _cfg_get(self.config, "DISCOGS_TOKEN")
        if not token:
            self._set_diag(lookup_result="missing_credentials", error="missing_credentials:DISCOGS_TOKEN")
            return []
        if not allow_network:
            self._set_diag(lookup_result="offline_no_network")
            return []
        headers = {"Authorization": f"Discogs token={token}"}
        payload = self._request_json(
            f"{self.BASE}/database/search",
            params={"artist": artist, "track": title, "type": "release", "per_page": 10},
            headers=headers,
        )
        hits = _as_items(payload, "results")
        results: List[SearchResult] = []
        diag: Dict[str, Any] = {"network_attempted": True, "lookup_result": "no_exact_search_match", "rejected": {}}
        for hit in hits[:3]:
            rid = hit.get("id")
            if not rid:
                continue
            rel = self._request_json(f"{self.BASE}/releases/{rid}", headers=headers, allow_404=True)
            if not isinstance(rel, dict):
                continue
            raw_genres = [str(x) for x in (rel.get("styles") or [])] + [str(x) for x in (rel.get("genres") or [])]
            parents, subs = _taxonomy_genres(raw_genres)
            for idx, track in enumerate(rel.get("tracklist") or []):
                if not isinstance(track, dict):
                    continue
                t_title = str(track.get("title") or "").strip()
                raw_artists = track.get("artists") or rel.get("artists") or []
                artists = [re.sub(r"\s*\(\d+\)$", "", a).strip() for a in _artist_names(raw_artists)]
                if not t_title or not artists or not match_track(artist, title, t_title, artists):
                    continue
                rel_url = str(rel.get("uri") or f"https://www.discogs.com/release/{rid}").strip()
                results.append(SearchResult(
                    provider=self.name, source_family=self.source_family, source_url=rel_url,
                    source_reference=f"discogs:release:{rid}:track:{track.get('position') or idx + 1}",
                    artist=", ".join(artists), title=t_title, version=version_label_from_title(t_title),
                    isrc="", duration=_seconds(track.get("duration")),
                    genres=parents, subgenres=subs, confidence="MEDIUM",
                    verification="Exact title/artist match", license_code="discogs_api",
                    source_version="discogs_api_v1",
                    raw={"release_id": rid, "raw_genres": raw_genres, "evidence_origin": "discogs_release_tracklist"},
                ))
        diag["lookup_result"] = "exact_track_hit" if results else "no_exact_search_match"
        self._set_diag(**diag)
        return results


class GetSongBPMProvider(HTTPProvider):
    name = "GetSongBPM"
    source_family = "getsongbpm"
    credential_env = ("GETSONGBPM_API_KEY",)
    BASE = "https://api.getsong.co"
    ATTRIBUTION = "BPM/key data from GetSongBPM (CC BY 4.0) - https://getsongbpm.com"

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        self.reset_run_diagnostics()
        key = _cfg_get(self.config, "GETSONGBPM_API_KEY")
        if not key:
            self._set_diag(lookup_result="missing_credentials", error="missing_credentials:GETSONGBPM_API_KEY")
            return []
        if not allow_network:
            self._set_diag(lookup_result="offline_no_network")
            return []
        payload = self._request_json(
            f"{self.BASE}/search/",
            params={"api_key": key, "type": "song", "lookup": f"{artist} {title}".strip()},
        )
        rows = _as_items(payload, "search", "songs", "results")
        results: List[SearchResult] = []
        diag: Dict[str, Any] = {"network_attempted": True, "lookup_result": "no_exact_search_match", "rejected": {}}
        for row in rows:
            t_title = str(row.get("title") or row.get("song") or row.get("name") or "").strip()
            a_name = row.get("artist") if isinstance(row.get("artist"), str) else _artist_names(row.get("artists") or row.get("artist"))
            artist_text = ", ".join(a_name) if isinstance(a_name, list) else str(a_name or "").strip()
            if not t_title or not artist_text or not match_track(artist, title, t_title, [artist_text]):
                continue
            bpm = None
            for k in ("tempo", "bpm"):
                if row.get(k) not in (None, ""):
                    try:
                        bpm = round(float(row[k]), 1)
                    except (TypeError, ValueError):
                        bpm = None
                    break
            key_cam = canonical_camelot(row.get("open_key") or row.get("key_of") or row.get("key"))
            item_url = str(row.get("url") or row.get("song_url") or row.get("permalink") or "").strip()
            row_id = str(row.get("id") or "").strip()
            source_ref = f"getsongbpm:{row_id}" if row_id else f"getsongbpm:{norm(artist_text)}:{norm(t_title)}"
            results.append(SearchResult(
                provider=self.name, source_family=self.source_family, source_url=item_url,
                source_reference=source_ref, artist=artist_text, title=t_title,
                version=version_label_from_title(t_title), isrc=str(row.get("isrc") or "").strip(),
                duration=_seconds(row.get("duration") or row.get("duration_ms")),
                bpm=bpm, key=key_cam or None, genres=[], subgenres=[], confidence="MEDIUM",
                verification="Exact title/artist match", license_code="cc_by_4_0",
                source_version="getsongbpm_api",
                raw={"attribution": self.ATTRIBUTION, "evidence_origin": "getsongbpm_song_search"},
            ))
        diag["lookup_result"] = "exact_track_hit" if results else "no_exact_search_match"
        self._set_diag(**diag)
        return results


# Registry -----------------------------------------------------------------

_ADAPTERS = {
    "hdrr": HDRRProvider,
    "musicbrainz": MusicBrainzProvider,
    "discogs": DiscogsProvider,
    "audiometa": AudioMetaProvider,
    "sonovault": SonoVaultProvider,
    "getsongbpm": GetSongBPMProvider,
}
DEFAULT_PROVIDER_ORDER = ("hdrr", "musicbrainz", "discogs", "audiometa", "sonovault", "getsongbpm")
_UNSUPPORTED = (
    {"family": "beatport", "name": "Beatport", "enabled": False, "reason": "partner_api_required_not_configured", "implemented": False, "requires_network": True},
    {"family": "serper", "name": "Serper", "enabled": False, "reason": "direct_track_search_not_wired", "implemented": False, "requires_network": True},
    {"family": "wikidata", "name": "Wikidata", "enabled": False, "reason": "advisory_only_not_exact_recording_search_historical_cache_preserved", "implemented": False, "requires_network": True},
    {"family": "tunebat", "name": "Tunebat", "enabled": False, "reason": "no_public_api", "implemented": False, "requires_network": True},
    {"family": "local_acoustic", "name": "Local acoustic / signal analysis", "enabled": False, "reason": "excluded_by_v3_policy_no_signal_analysis", "implemented": False, "requires_network": False},
)


def _norm_provider_key(value: str) -> str:
    key = norm_family(value)
    if key in ("musicbrainz", "mb"):
        return "musicbrainz"
    if key in ("hdrr", "harddancereleaseradar"):
        return "hdrr"
    if key in ("discogs", "discogsrelease"):
        return "discogs"
    if key in ("audiometa",):
        return "audiometa"
    if key in ("sonovault",):
        return "sonovault"
    if key in ("getsongbpm", "songbpm"):
        return "getsongbpm"
    return key


def make_provider(
    family: str,
    *,
    config: Any = None,
    max_requests: int = 8,
    http_get: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    clock_fn: Optional[Callable[[], float]] = None,
    timeout: float = 15.0,
) -> HTTPProvider:
    key = _norm_provider_key(family)
    cls = _ADAPTERS.get(key)
    if cls is None:
        supported = ", ".join(DEFAULT_PROVIDER_ORDER)
        raise ProviderConfigError(f"Unknown or unsupported direct-search provider {family!r}; available adapters: {supported}")
    return cls(
        config=config, max_requests=max_requests, http_get=http_get,
        sleep_fn=sleep_fn, clock_fn=clock_fn, timeout=timeout,
    )


def build_default_providers(
    config: Any = None,
    *,
    selected: Optional[Sequence[str]] = None,
    max_requests: int = 8,
    http_get: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    clock_fn: Optional[Callable[[], float]] = None,
    timeout: float = 15.0,
) -> List[HTTPProvider]:
    keys: List[str] = []
    if selected:
        for raw in selected:
            key = _norm_provider_key(raw)
            if key not in _ADAPTERS:
                raise ProviderConfigError(f"Unknown or unsupported direct-search provider {raw!r}; available adapters: {', '.join(DEFAULT_PROVIDER_ORDER)}")
            if key not in keys:
                keys.append(key)
    else:
        keys = list(DEFAULT_PROVIDER_ORDER)
    return [
        make_provider(k, config=config, max_requests=max_requests, http_get=http_get, sleep_fn=sleep_fn, clock_fn=clock_fn, timeout=timeout)
        for k in keys
    ]


def provider_catalog(config: Any = None, *, max_requests: int = 8) -> List[Dict[str, Any]]:
    """Per-provider enablement/policy diagnostics. Never includes secret values."""
    catalog: List[Dict[str, Any]] = []
    for key in DEFAULT_PROVIDER_ORDER:
        try:
            prov = make_provider(key, config=config, max_requests=max_requests, http_get=lambda *a, **k: None)
            info = prov.available_diagnostics(config)
        except Exception as exc:  # noqa: BLE001
            info = {"provider": key, "family": key, "enabled": False, "reason": f"adapter_init_error:{type(exc).__name__}", "blockers": [f"adapter_init_error:{type(exc).__name__}"], "credentials": {}, "requires_network": True, "offline_cache_capable": False}
        info["family"] = key
        info["implemented"] = True
        info["mode_note"] = (
            "historical persisted evidence remains eligible for resolver; live calls follow current policy"
            if key == "sonovault" else ""
        )
        catalog.append(info)
    for item in _UNSUPPORTED:
        catalog.append({**item, "blockers": [item["reason"]], "credentials": {}, "offline_cache_capable": False})
    return catalog
