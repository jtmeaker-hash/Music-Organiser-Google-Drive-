"""Bounded free-only Mode B independent retrieval adapter registry & evidence cache.

Design invariants (MusicVault v2.2.9 RC3 — Priority A):
- Inventory-first: only explicitly permitted, legal, free, configured catalogue routes may run.
- Blocked/prohibited routes (Beatport partner API, TuneBat scraping, Spotify/SoundCloud scraping,
  paid OpenRouter web search plugins) are NEVER registered or contacted.
- Provider API keys (e.g. GETSONGBPM_API_KEY, DISCOGS_TOKEN) are bound strictly to their own
  provider endpoint and are NEVER transmitted to any other provider or to OpenRouter.
- Queries are built strictly from public recording metadata (artist, title, version_hint, ISRC,
  MBID, duration_seconds) — never Drive IDs, local paths, Sheet data, or secrets.
- Bounded calls, pages, timeouts, response bytes (<=256 KiB), and redirects (max 2 hops, every
  hop re-validated against SSRF / HTTPS / domain allowlist).
- Separate ``RetrievalBudget`` independent of AI inference ``QuotaBudget``.
- Cached retrieved evidence lives outside production SQLite (in the AI ledger directory) with
  retrieval date, field, identity confidence, source URL, source family & dataset lineage,
  original/normalized value, permitted excerpt, attribution, and SHA-256 content digest.
- User-supplied manual reference URL/value imports live on a separate explicitly labelled surface
  (``evidence_origin="user_supplied_manual_reference"``) and are NEVER mislabelled as independent
  engine retrieval.
"""
from __future__ import annotations

import csv
import hashlib
import json
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.base import canonical_provider_family
from ..providers.getsongbpm import ATTRIBUTION as GETSONGBPM_ATTRIBUTION
from ..providers.hdrr import (
    _assert_allowed_hdrr_url,
    map_hdrr_genre,
    parse_hdrr_artist_html,
    parse_hdrr_search_html,
    parse_hdrr_track_html,
    slugify_hdrr,
)
from .ai_key_evidence import (
    ALLOWED_FREE_RETRIEVAL_DOMAINS,
    sanitize_untrusted_text,
    validate_safe_external_url,
)
from .camelot import canonical_camelot
from .catalogue_authority import duration_corroborates, origin_of
from .genre import canonical_genre, canonical_subgenre
from .licensing import is_provider_field_permitted
from .matcher import match_track, norm, seconds_from_val, versions_compatible

AI_RETRIEVAL_VERSION = "v2.2.9_rc3_ai_retrieval"
DEFAULT_MAX_RETRIEVAL_CALLS = 25
DEFAULT_MAX_PAGES_PER_TRACK = 2
DEFAULT_RETRIEVAL_TIMEOUT_SECONDS = 15.0
MAX_RETRIEVAL_RESPONSE_BYTES = 256 * 1024
MAX_RETRIEVAL_REDIRECTS = 2
DURATION_TOLERANCE_SECONDS = 4.0

# Extended SSRF-safe allowlist for permitted Mode B catalogue adapters
PERMITTED_RETRIEVAL_DOMAINS: Tuple[str, ...] = tuple(
    dict.fromkeys(
        list(ALLOWED_FREE_RETRIEVAL_DOMAINS)
        + [
            "www.hdrr.info",
            "api.discogs.com",
        ]
    )
)

# Static legal/licensing inventory of existing MusicVault catalogue adapters for Mode B
PROVIDER_RETRIEVAL_INVENTORY: Tuple[Dict[str, Any], ...] = (
    {
        "provider": "getsongbpm",
        "label": "GetSongBPM / GetSongKEY",
        "fields": ("key", "bpm"),
        "free_tier": True,
        "permitted_route": True,
        "requires_credential": True,
        "credential_setting": "GETSONGBPM_API_KEY",
        "requires_terms_clearance": True,
        "license": "CC BY 4.0 (mandatory attribution & backlink to https://getsongbpm.com)",
        "quota": "3,000 req/hr, min 1.2s delay",
        "lineage": "aggregator_bpm",
        "domains": ("api.getsong.co", "api.getsongbpm.com"),
    },
    {
        "provider": "acousticbrainz",
        "label": "AcousticBrainz (CC0 archive)",
        "fields": ("key", "bpm"),
        "free_tier": True,
        "permitted_route": True,
        "requires_credential": False,
        "enable_setting": "ACOUSTICBRAINZ_ENABLED",
        "requires_terms_clearance": False,
        "license": "CC0 1.0 Public Domain (archived 2022; keyed by MusicBrainz MBID)",
        "quota": "~10 req/10s, min 1.0s delay",
        "lineage": "acousticbrainz",
        "domains": ("acousticbrainz.org", "musicbrainz.org"),
    },
    {
        "provider": "musicbrainz",
        "label": "MusicBrainz Web Service v2",
        "fields": ("genre", "identity"),
        "free_tier": True,
        "permitted_route": True,
        "requires_credential": False,
        "requires_terms_clearance": False,
        "license": "CC0 1.0 Public Domain (core factual recording metadata)",
        "quota": "1 req/s, min 1.1s delay, User-Agent required",
        "lineage": "musicbrainz",
        "domains": ("musicbrainz.org",),
    },
    {
        "provider": "hdrr",
        "label": "Hard Dance Release Radar (HDRR/HSRR public SSR HTML)",
        "fields": ("genre", "subgenre"),
        "free_tier": True,
        "permitted_route": True,
        "requires_credential": False,
        "enable_setting": "HDRR_ENABLED",
        "requires_terms_clearance": False,
        "license": "Public robots.txt/llms.txt compliant SSR HTML (/api/ and /share/ hard-blocked)",
        "quota": ">=2.0s polite delay",
        "lineage": "hdrr",
        "domains": ("www.hdrr.info",),
    },
    {
        "provider": "discogs",
        "label": "Discogs Database API",
        "fields": ("genre", "subgenre"),
        "free_tier": True,
        "permitted_route": True,
        "requires_credential": True,
        "credential_setting": "DISCOGS_TOKEN",
        "requires_terms_clearance": True,
        "license": "CC0 factual elements; no raw payload bulk cache",
        "quota": "60 req/min",
        "lineage": "discogs",
        "domains": ("api.discogs.com",),
    },
    {
        "provider": "beatport",
        "label": "Beatport Partner API",
        "fields": ("key", "bpm", "genre", "subgenre"),
        "free_tier": False,
        "permitted_route": False,
        "license": "Pre-approved commercial partner only; owner cannot sign up; persistence prohibited",
        "lineage": "beatport",
        "blocked_reason": "partner_agreement_required_not_permitted",
    },
    {
        "provider": "tunebat",
        "label": "TuneBat",
        "fields": ("key", "bpm"),
        "free_tier": False,
        "permitted_route": False,
        "license": "No public API; scraping prohibited; commercial Songstats feed only",
        "lineage": "aggregator_bpm",
        "blocked_reason": "scraping_prohibited_no_public_api",
    },
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def redact_provider_secret(text: Any, secrets: Iterable[str] = ()) -> str:
    out = _text(text)
    for sec in secrets:
        s = _text(sec).strip()
        if len(s) >= 4:
            out = out.replace(s, "<REDACTED_PROVIDER_SECRET>")
    out = re.sub(r"([?&](?:api_key|token|key)=)[^&\s]+", r"\1<REDACTED>", out, flags=re.IGNORECASE)
    return out


@dataclass
class RetrievalBudget:
    """Bounded network call budget for Mode B retrieval, strictly separate from AI inference budget."""

    max_calls: int = DEFAULT_MAX_RETRIEVAL_CALLS
    max_pages_per_track: int = DEFAULT_MAX_PAGES_PER_TRACK
    calls_used: int = 0
    cache_hits: int = 0
    matches_returned: int = 0
    rejected_url_or_ssrf: int = 0
    rejected_version_or_duration: int = 0
    provider_calls_by_family: Dict[str, int] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    stopped_reason: str = ""

    def remaining(self) -> int:
        return max(0, int(self.max_calls) - int(self.calls_used))

    def try_consume(self, family: str) -> bool:
        if self.stopped_reason or self.remaining() <= 0:
            if not self.stopped_reason:
                self.stopped_reason = "retrieval_budget_exhausted"
            return False
        self.calls_used += 1
        fam = canonical_provider_family(family)
        self.provider_calls_by_family[fam] = self.provider_calls_by_family.get(fam, 0) + 1
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_calls": self.max_calls,
            "max_pages_per_track": self.max_pages_per_track,
            "calls_used": self.calls_used,
            "remaining": self.remaining(),
            "cache_hits": self.cache_hits,
            "matches_returned": self.matches_returned,
            "rejected_url_or_ssrf": self.rejected_url_or_ssrf,
            "rejected_version_or_duration": self.rejected_version_or_duration,
            "provider_calls_by_family": dict(sorted(self.provider_calls_by_family.items())),
            "error_count": len(self.errors),
            "errors": list(self.errors[:10]),
            "stopped_reason": self.stopped_reason,
        }


class RetrievalEvidenceCache:
    """Persistent evidence cache outside production SQLite with full lineage & provenance fields."""

    def __init__(self, cache_dir: pathlib.Path | str) -> None:
        self.root = pathlib.Path(cache_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "ai_retrieval_cache.json"

    @staticmethod
    def query_key(provider: str, field: str, query_ctx: Mapping[str, Any]) -> str:
        return _sha256_obj(
            {
                "provider": canonical_provider_family(provider),
                "field": str(field or "").lower(),
                "artist": norm(_text(query_ctx.get("artist"))),
                "title": norm(_text(query_ctx.get("title"))),
                "version_hint": norm(_text(query_ctx.get("version_hint"))),
                "isrc": _text(query_ctx.get("isrc")).strip().upper(),
                "mbid": _text(query_ctx.get("mbid")).strip().lower(),
            }
        )

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return dict(data) if isinstance(data, Mapping) else {}
        except (OSError, ValueError):
            return {}

    def get(self, key: str) -> Optional[List[Dict[str, Any]]]:
        entry = self._load().get(key)
        if not isinstance(entry, Mapping):
            return None
        items = entry.get("items")
        return list(items) if isinstance(items, list) else None

    def put(self, key: str, items: Sequence[Mapping[str, Any]], *, provider: str, field: str) -> None:
        data = self._load()
        data[key] = {
            "cached_utc": _utc_now(),
            "provider": canonical_provider_family(provider),
            "field": field,
            "items": [dict(x) for x in items],
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        tmp.replace(self.path)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce SSRF/allowlist validation on EVERY redirect hop and cap total hops."""

    def __init__(self, allowed_domains: Sequence[str], max_redirects: int = MAX_RETRIEVAL_REDIRECTS) -> None:
        super().__init__()
        self._allowed_domains = tuple(allowed_domains)
        self._max_redirects = max(0, int(max_redirects))
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._hops += 1
        if self._hops > self._max_redirects:
            raise urllib.error.URLError(f"redirect_limit_exceeded:{self._max_redirects}")
        abs_url = urllib.parse.urljoin(req.full_url, str(newurl))
        ok, reason = validate_safe_external_url(abs_url, allowed_domains=self._allowed_domains)
        if not ok:
            raise urllib.error.URLError(f"redirect_blocked_ssrf:{reason}")
        # Never forward credentials across redirects to a different host
        old_host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
        new_host = (urllib.parse.urlparse(abs_url).hostname or "").lower()
        new_req = super().redirect_request(req, fp, code, msg, headers, abs_url)
        if new_req is not None and old_host != new_host:
            for h in ("Authorization", "authorization", "X-Api-Key", "x-api-key"):
                new_req.remove_header(h)
        return new_req


def bounded_http_get(
    url: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    allowed_domains: Sequence[str] = PERMITTED_RETRIEVAL_DOMAINS,
    timeout: float = DEFAULT_RETRIEVAL_TIMEOUT_SECONDS,
    max_bytes: int = MAX_RETRIEVAL_RESPONSE_BYTES,
    http_transport: Optional[Callable[[str, str, Mapping[str, str], Optional[bytes], float], Tuple[int, Dict[str, str], bytes]]] = None,
) -> Tuple[int, Dict[str, str], bytes, str]:
    """Perform a single bounded, SSRF-validated HTTPS GET (supports mockable transport)."""
    ok, reason = validate_safe_external_url(url, allowed_domains=allowed_domains)
    if not ok:
        return 0, {}, b"", f"url_blocked:{reason}"

    req_headers = {"User-Agent": "MusicVault-RC3-Verifier/2.2.9 (https://github.com/jtmeaker-hash/Music-Organiser-Google-Drive-)"}
    if headers:
        req_headers.update({str(k): str(v) for k, v in headers.items()})

    if http_transport is not None:
        try:
            code, hdrs, raw = http_transport("GET", url, req_headers, None, float(timeout))
        except Exception as exc:  # noqa: BLE001
            return 0, {}, b"", f"transport_error:{type(exc).__name__}"
        # Also validate any Location header in mock 3xx responses fail-closed
        loc = (hdrs or {}).get("location") or (hdrs or {}).get("Location") or ""
        if code in (301, 302, 303, 307, 308) and loc:
            abs_loc = urllib.parse.urljoin(url, str(loc))
            loc_ok, loc_reason = validate_safe_external_url(abs_loc, allowed_domains=allowed_domains)
            if not loc_ok:
                return 0, {}, b"", f"redirect_blocked_ssrf:{loc_reason}"
        if len(raw) > max_bytes:
            return code, dict(hdrs or {}), b"", f"oversized_response_gt_{max_bytes}"
        return int(code), {str(k).lower(): str(v) for k, v in (hdrs or {}).items()}, raw, ""

    opener = urllib.request.build_opener(_SafeRedirectHandler(allowed_domains=allowed_domains))
    req = urllib.request.Request(url=url, headers=req_headers, method="GET")
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            final_url = str(resp.geturl() or url)
            fin_ok, fin_reason = validate_safe_external_url(final_url, allowed_domains=allowed_domains)
            if not fin_ok:
                return 0, {}, b"", f"final_url_blocked_ssrf:{fin_reason}"
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                return int(resp.status), {}, b"", f"oversized_response_gt_{max_bytes}"
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, raw, ""
    except urllib.error.HTTPError as exc:
        raw = exc.read(max_bytes + 1) if hasattr(exc, "read") else b""
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return int(exc.code), resp_headers, raw[:max_bytes], f"http_{exc.code}"
    except Exception as exc:  # noqa: BLE001
        return 0, {}, b"", f"transport_error:{type(exc).__name__}:{exc}"[:160]


def _assess_recording_match(
    query_ctx: Mapping[str, Any],
    *,
    cand_title: str,
    cand_artists: Sequence[str],
    cand_isrc: str = "",
    cand_mbid: str = "",
    cand_duration: Optional[float] = None,
) -> Tuple[bool, str, str]:
    """Enforce exact recording matching with remix/edit checks and duration corroboration.

    Duration is corroboration (tolerates small differences), NEVER sole match without title/artist/ID.
    Returns ``(matched, identity_confidence, verification_label)``.
    """
    q_artist = _text(query_ctx.get("artist")).strip()
    q_title = _text(query_ctx.get("title")).strip()
    q_version = _text(query_ctx.get("version_hint")).strip()
    q_isrc = _text(query_ctx.get("isrc")).strip().upper()
    q_mbid = _text(query_ctx.get("mbid")).strip().lower()
    q_dur = query_ctx.get("duration_seconds")

    c_isrc = _text(cand_isrc).strip().upper()
    c_mbid = _text(cand_mbid).strip().lower()

    # ISRC conflict always rejects immediately
    if q_isrc and c_isrc and q_isrc != c_isrc:
        return False, "LOW", "ISRC conflict"

    # Remix / edit / version check when both titles exist
    if q_title and cand_title and not versions_compatible(q_title, cand_title):
        return False, "LOW", "Version conflict"
    if q_version and cand_title and norm(q_version) not in norm(cand_title):
        # If the query specifies an explicit remixer/version hint (e.g. Hixxy), candidate must not drop it
        if not (q_isrc and c_isrc and q_isrc == c_isrc):
            return False, "LOW", "Version conflict"

    # Exact identifier match (ISRC or MBID)
    if q_isrc and c_isrc and q_isrc == c_isrc:
        return True, "HIGH", "ISRC supported"
    if q_mbid and c_mbid and q_mbid == c_mbid:
        return True, "HIGH", "MBID supported"

    # Exact artist + title + version match via shared matcher
    if not (q_artist and q_title and cand_title and cand_artists):
        return False, "LOW", "Identity mismatch"
    if not match_track(q_artist, q_title, cand_title, list(cand_artists)):
        return False, "LOW", "Identity mismatch"

    # Duration corroboration (never sole match; tolerates small differences up to 4.0s)
    dur_ok = duration_corroborates(q_dur, cand_duration, tolerance_seconds=DURATION_TOLERANCE_SECONDS)
    if dur_ok is False:
        return False, "LOW", "Duration conflict"
    if dur_ok is True:
        return True, "MEDIUM", "Duration supported"
    return True, "MEDIUM", "Exact artist/title/version match"


def _make_evidence_record(
    *,
    source_family: str,
    field: str,
    original_value: str,
    normalized_value: str,
    identity_confidence: str,
    verification: str,
    source_url: str,
    title: str,
    artists: Sequence[str],
    isrc: str = "",
    mbid: str = "",
    duration_seconds: Optional[float] = None,
    bpm: Optional[float] = None,
    key: str = "",
    genre: Sequence[str] = (),
    attribution: str = "",
    provider_policy: str = "",
    evidence_origin: str = "independent_new_retrieval",
    genre_evidence_kind: str = "recording_specific",
) -> Dict[str, Any]:
    clean_title, _ = sanitize_untrusted_text(title, max_len=160)
    clean_artists = [sanitize_untrusted_text(a, max_len=80)[0] for a in list(artists or [])[:4] if _text(a).strip()]
    clean_orig, _ = sanitize_untrusted_text(original_value, max_len=120)
    clean_norm, _ = sanitize_untrusted_text(normalized_value, max_len=120)
    fam = canonical_provider_family(source_family) if source_family != "user_manual_reference" else "user_manual_reference"
    lineage = origin_of(fam) if fam != "user_manual_reference" else "user_manual_reference"
    excerpt = f"{', '.join(clean_artists)} - {clean_title} [{field}={clean_orig}]"[:220]
    rec: Dict[str, Any] = {
        "retrieved_utc": _utc_now(),
        "source_family": fam,
        "source_lineage": lineage,
        "evidence_origin": evidence_origin,
        "field": field,
        "original_value": clean_orig,
        "normalized_value": clean_norm,
        "value": clean_norm or clean_orig,
        "identity_confidence": identity_confidence,
        "verification": verification,
        "url": _text(source_url).strip()[:240],
        "source_url": _text(source_url).strip()[:240],
        "title": clean_title,
        "artists": clean_artists,
        "isrc": _text(isrc).strip().upper(),
        "mbid": _text(mbid).strip().lower(),
        "duration_seconds": duration_seconds,
        "bpm": bpm,
        "key": canonical_camelot(key) or _text(key).strip(),
        "genre": [sanitize_untrusted_text(g, max_len=60)[0] for g in list(genre or [])[:6] if _text(g).strip()],
        "permitted_excerpt": excerpt,
        "attribution": attribution,
        "provider_policy": provider_policy,
        "genre_evidence_kind": genre_evidence_kind,
    }
    rec["content_digest"] = _sha256_obj(
        {
            "source_family": rec["source_family"],
            "source_url": rec["source_url"],
            "field": rec["field"],
            "original_value": rec["original_value"],
            "normalized_value": rec["normalized_value"],
            "title": rec["title"],
            "artists": rec["artists"],
            "isrc": rec["isrc"],
        }
    )
    return rec


def _retrieve_getsongbpm(
    query_ctx: Mapping[str, Any],
    *,
    api_key: str,
    budget: RetrievalBudget,
    http_transport: Any = None,
) -> List[Dict[str, Any]]:
    field = str(query_ctx.get("field") or "key").lower()
    if field not in ("key", "bpm") or not api_key:
        return []
    artist = _text(query_ctx.get("artist")).strip()
    title = _text(query_ctx.get("title")).strip()
    if not artist or not title:
        return []
    if not budget.try_consume("getsongbpm"):
        return []

    lookup = urllib.parse.quote_plus(f"{artist} {title}")
    # API key stays strictly scoped to api.getsong.co; never forwarded elsewhere or logged!
    url = f"https://api.getsong.co/search/?api_key={urllib.parse.quote_plus(api_key)}&type=song&lookup={lookup}"
    code, _hdrs, raw, err = bounded_http_get(
        url,
        allowed_domains=("api.getsong.co", "api.getsongbpm.com"),
        http_transport=http_transport,
    )
    if err or code != 200:
        if err.startswith(("url_blocked", "redirect_blocked", "final_url_blocked")):
            budget.rejected_url_or_ssrf += 1
        budget.errors.append(redact_provider_secret(f"getsongbpm:{err or f'http_{code}'}", [api_key])[:160])
        return []
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        budget.errors.append("getsongbpm:malformed_json")
        return []
    rows = parsed.get("search") if isinstance(parsed, Mapping) else None
    if rows is None and isinstance(parsed, Mapping):
        rows = parsed.get("results") or parsed.get("songs") or []
    if isinstance(rows, Mapping):
        rows = rows.get("song") or rows.get("search") or []
    if not isinstance(rows, list):
        return []

    out: List[Dict[str, Any]] = []
    for item in rows[:10]:
        if not isinstance(item, Mapping):
            continue
        c_title = _text(item.get("title") or item.get("song") or item.get("name")).strip()
        raw_art = item.get("artist")
        if isinstance(raw_art, Mapping):
            c_artist = _text(raw_art.get("name") or raw_art.get("title")).strip()
        else:
            c_artist = _text(raw_art or item.get("artist_name")).strip()
        c_dur = seconds_from_val(item.get("duration") or item.get("duration_ms"))
        c_isrc = _text(item.get("isrc")).strip().upper()
        matched, id_conf, ver_lbl = _assess_recording_match(
            query_ctx,
            cand_title=c_title,
            cand_artists=[c_artist] if c_artist else [],
            cand_isrc=c_isrc,
            cand_duration=c_dur,
        )
        if not matched:
            budget.rejected_version_or_duration += 1
            continue

        raw_open = _text(item.get("open_key") or item.get("key_open")).strip()
        raw_key_of = _text(item.get("key_of") or item.get("key")).strip()
        canon_key = canonical_camelot(raw_open) or canonical_camelot(raw_key_of)
        bpm_val: Optional[float] = None
        raw_bpm = item.get("tempo") if item.get("tempo") is not None else item.get("bpm")
        if raw_bpm not in (None, ""):
            try:
                fb = float(raw_bpm)
                if 40.0 <= fb <= 350.0:
                    bpm_val = round(fb, 1)
            except (TypeError, ValueError):
                bpm_val = None

        raw_url = _text(item.get("url") or item.get("uri") or "").strip()
        # Keep URL strictly within permitted GetSongBPM API domain if present, else omit non-allowlisted site link
        safe_url = raw_url if (raw_url and validate_safe_external_url(raw_url, allowed_domains=PERMITTED_RETRIEVAL_DOMAINS)[0]) else "https://api.getsong.co/search/"

        if field == "key" and canon_key:
            out.append(
                _make_evidence_record(
                    source_family="getsongbpm",
                    field="key",
                    original_value=raw_open or raw_key_of,
                    normalized_value=canon_key,
                    identity_confidence=id_conf,
                    verification=ver_lbl,
                    source_url=safe_url,
                    title=c_title,
                    artists=[c_artist],
                    isrc=c_isrc,
                    duration_seconds=c_dur,
                    bpm=bpm_val,
                    key=canon_key,
                    attribution=GETSONGBPM_ATTRIBUTION,
                    provider_policy="CC BY 4.0 with mandatory attribution (no raw HTTP cache)",
                )
            )
        elif field == "bpm" and bpm_val is not None:
            out.append(
                _make_evidence_record(
                    source_family="getsongbpm",
                    field="bpm",
                    original_value=str(raw_bpm),
                    normalized_value=str(int(round(bpm_val))),
                    identity_confidence=id_conf,
                    verification=ver_lbl,
                    source_url=safe_url,
                    title=c_title,
                    artists=[c_artist],
                    isrc=c_isrc,
                    duration_seconds=c_dur,
                    bpm=int(round(bpm_val)),
                    key=canon_key,
                    attribution=GETSONGBPM_ATTRIBUTION,
                    provider_policy="CC BY 4.0 with mandatory attribution (no raw HTTP cache)",
                )
            )
    budget.matches_returned += len(out)
    return out


def _resolve_mbid_via_musicbrainz(
    query_ctx: Mapping[str, Any],
    *,
    budget: RetrievalBudget,
    http_transport: Any = None,
) -> Optional[Dict[str, Any]]:
    artist = _text(query_ctx.get("artist")).strip()
    title = _text(query_ctx.get("title")).strip()
    isrc = _text(query_ctx.get("isrc")).strip().upper()
    if not (isrc or (artist and title)):
        return None
    if not budget.try_consume("musicbrainz"):
        return None
    q = f"isrc:{isrc}" if isrc else f'recording:"{title.replace(chr(34), " ")}" AND artist:"{artist.replace(chr(34), " ")}"'
    url = f"https://musicbrainz.org/ws/2/recording?query={urllib.parse.quote_plus(q)}&fmt=json&limit=10"
    code, _hdrs, raw, err = bounded_http_get(
        url,
        allowed_domains=("musicbrainz.org",),
        http_transport=http_transport,
    )
    if err or code != 200:
        if err.startswith(("url_blocked", "redirect_blocked", "final_url_blocked")):
            budget.rejected_url_or_ssrf += 1
        budget.errors.append(f"musicbrainz:{err or f'http_{code}'}"[:160])
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        budget.errors.append("musicbrainz:malformed_json")
        return None
    for rec in (parsed.get("recordings") or []) if isinstance(parsed, Mapping) else []:
        if not isinstance(rec, Mapping) or not rec.get("id"):
            continue
        rec_title = _text(rec.get("title")).strip()
        artists = [
            _text((a.get("artist") or {}).get("name") or a.get("name")).strip()
            for a in (rec.get("artist-credit") or [])
            if isinstance(a, Mapping)
        ]
        artists = [a for a in artists if a]
        rec_dur = seconds_from_val(rec.get("length"))
        isrcs = [str(x).strip().upper() for x in (rec.get("isrcs") or []) if x]
        rec_isrc = isrc if (isrc and isrc in isrcs) else (isrcs[0] if isrcs else "")
        matched, id_conf, ver_lbl = _assess_recording_match(
            query_ctx,
            cand_title=rec_title,
            cand_artists=artists,
            cand_isrc=rec_isrc,
            cand_duration=rec_dur,
        )
        if not matched:
            budget.rejected_version_or_duration += 1
            continue
        tags = []
        for fn in ("genres", "tags"):
            for tg in (rec.get(fn) or []):
                if isinstance(tg, Mapping) and tg.get("name") and int(tg.get("count", 1) or 0) > 0:
                    tags.append(str(tg["name"]).strip())
        return {
            "mbid": str(rec["id"]).strip(),
            "title": rec_title,
            "artists": artists,
            "isrc": rec_isrc,
            "duration_seconds": rec_dur,
            "tags": list(dict.fromkeys(tags)),
            "identity_confidence": id_conf,
            "verification": ver_lbl,
            "url": f"https://musicbrainz.org/recording/{rec['id']}",
        }
    return None


def _retrieve_acousticbrainz(
    query_ctx: Mapping[str, Any],
    *,
    budget: RetrievalBudget,
    http_transport: Any = None,
) -> List[Dict[str, Any]]:
    field = str(query_ctx.get("field") or "key").lower()
    if field not in ("key", "bpm"):
        return []
    mbid = _text(query_ctx.get("mbid")).strip()
    mb_rec: Optional[Dict[str, Any]] = None
    if not mbid:
        mb_rec = _resolve_mbid_via_musicbrainz(query_ctx, budget=budget, http_transport=http_transport)
        if not mb_rec:
            return []
        mbid = mb_rec["mbid"]
    if not budget.try_consume("acousticbrainz"):
        return []
    url = f"https://acousticbrainz.org/api/v1/{urllib.parse.quote(mbid, safe='')}/low-level"
    code, _hdrs, raw, err = bounded_http_get(
        url,
        allowed_domains=("acousticbrainz.org",),
        http_transport=http_transport,
    )
    if code == 404:
        return []  # expected empty for recordings post-2022
    if err or code != 200:
        if err.startswith(("url_blocked", "redirect_blocked", "final_url_blocked")):
            budget.rejected_url_or_ssrf += 1
        budget.errors.append(f"acousticbrainz:{err or f'http_{code}'}"[:160])
        return []
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        budget.errors.append("acousticbrainz:malformed_json")
        return []
    if not isinstance(data, Mapping):
        return []
    tonal = data.get("tonal") if isinstance(data.get("tonal"), Mapping) else {}
    rhythm = data.get("rhythm") if isinstance(data.get("rhythm"), Mapping) else {}
    key_raw = _text(tonal.get("key_key")).strip()
    scale = _text(tonal.get("key_scale")).strip().lower()
    orig_key = f"{key_raw} {scale}".strip()
    canon_key = canonical_camelot(orig_key) or canonical_camelot(key_raw)
    bpm_raw = rhythm.get("bpm")
    bpm_val: Optional[float] = None
    if bpm_raw is not None:
        try:
            fb = float(bpm_raw)
            if 40.0 <= fb <= 350.0:
                bpm_val = round(fb, 1)
        except (TypeError, ValueError):
            bpm_val = None

    title = (mb_rec or {}).get("title") or _text(query_ctx.get("title"))
    artists = (mb_rec or {}).get("artists") or ([_text(query_ctx.get("artist"))] if query_ctx.get("artist") else [])
    isrc = (mb_rec or {}).get("isrc") or _text(query_ctx.get("isrc"))
    dur = (mb_rec or {}).get("duration_seconds") if mb_rec else query_ctx.get("duration_seconds")
    id_conf = (mb_rec or {}).get("identity_confidence") or "HIGH"
    ver_lbl = (mb_rec or {}).get("verification") or "MBID supported"
    rec_url = f"https://acousticbrainz.org/{mbid}"

    out: List[Dict[str, Any]] = []
    if field == "key" and canon_key:
        out.append(
            _make_evidence_record(
                source_family="acousticbrainz",
                field="key",
                original_value=orig_key,
                normalized_value=canon_key,
                identity_confidence=id_conf,
                verification=ver_lbl,
                source_url=rec_url,
                title=title,
                artists=artists,
                isrc=isrc,
                mbid=mbid,
                duration_seconds=dur,
                bpm=bpm_val,
                key=canon_key,
                attribution="BPM/key data from AcousticBrainz (CC0) — https://acousticbrainz.org",
                provider_policy="CC0 1.0 Public Domain (archived 2022)",
            )
        )
    elif field == "bpm" and bpm_val is not None:
        out.append(
            _make_evidence_record(
                source_family="acousticbrainz",
                field="bpm",
                original_value=str(bpm_raw),
                normalized_value=str(int(round(bpm_val))),
                identity_confidence=id_conf,
                verification=ver_lbl,
                source_url=rec_url,
                title=title,
                artists=artists,
                isrc=isrc,
                mbid=mbid,
                duration_seconds=dur,
                bpm=int(round(bpm_val)),
                key=canon_key,
                attribution="BPM/key data from AcousticBrainz (CC0) — https://acousticbrainz.org",
                provider_policy="CC0 1.0 Public Domain (archived 2022)",
            )
        )
    budget.matches_returned += len(out)
    return out


def _retrieve_musicbrainz_genre(
    query_ctx: Mapping[str, Any],
    *,
    budget: RetrievalBudget,
    http_transport: Any = None,
) -> List[Dict[str, Any]]:
    field = str(query_ctx.get("field") or "genre").lower()
    if field != "genre":
        return []
    mb_rec = _resolve_mbid_via_musicbrainz(query_ctx, budget=budget, http_transport=http_transport)
    if not mb_rec:
        return []
    norm_genres = [g for t in mb_rec.get("tags") or [] if (g := canonical_genre(t))]
    if not norm_genres:
        return []
    out = [
        _make_evidence_record(
            source_family="musicbrainz",
            field="genre",
            original_value=", ".join(mb_rec["tags"][:6]),
            normalized_value=norm_genres[0],
            identity_confidence=mb_rec["identity_confidence"],
            verification=mb_rec["verification"],
            source_url=mb_rec["url"],
            title=mb_rec["title"],
            artists=mb_rec["artists"],
            isrc=mb_rec["isrc"],
            mbid=mb_rec["mbid"],
            duration_seconds=mb_rec["duration_seconds"],
            genre=list(dict.fromkeys(norm_genres)),
            attribution="Metadata from MusicBrainz (CC0) — https://musicbrainz.org",
            provider_policy="CC0 1.0 Public Domain",
            genre_evidence_kind="recording_specific",
        )
    ]
    budget.matches_returned += len(out)
    return out


def _retrieve_hdrr_genre(
    query_ctx: Mapping[str, Any],
    *,
    budget: RetrievalBudget,
    http_transport: Any = None,
) -> List[Dict[str, Any]]:
    field = str(query_ctx.get("field") or "genre").lower()
    if field not in ("genre", "subgenre"):
        return []
    artist = _text(query_ctx.get("artist")).strip()
    title = _text(query_ctx.get("title")).strip()
    if not artist or not title:
        return []
    slug = slugify_hdrr(artist)
    if not slug:
        return []
    path = f"/artists/{slug}"
    _assert_allowed_hdrr_url(path)
    if not budget.try_consume("hdrr"):
        return []
    url = f"https://www.hdrr.info{path}"
    code, _hdrs, raw, err = bounded_http_get(
        url,
        headers={"Accept": "text/html,application/xhtml+xml;q=0.9"},
        allowed_domains=("www.hdrr.info",),
        http_transport=http_transport,
    )
    if err or code != 200:
        if code != 404:
            budget.errors.append(f"hdrr:{err or f'http_{code}'}"[:160])
        return []
    html_text = raw.decode("utf-8", errors="replace")
    parsed = parse_hdrr_artist_html(html_text, fallback_slug=slug)
    if not parsed:
        return []
    out: List[Dict[str, Any]] = []
    for item in (parsed.get("items") or [])[:40]:
        c_title = _text(item.get("title")).strip()
        c_artists = list(item.get("artists") or []) or [parsed.get("name") or artist]
        matched, id_conf, ver_lbl = _assess_recording_match(
            query_ctx,
            cand_title=c_title,
            cand_artists=c_artists,
        )
        if not matched:
            continue
        p_genre, sub_genre = map_hdrr_genre(
            _text(item.get("raw_genre_slug")),
            _text(item.get("raw_genre_label")),
        )
        val = sub_genre if field == "subgenre" else p_genre
        if not val:
            continue
        t_slug = _text(item.get("track_slug")).strip()
        rec_url = f"https://www.hdrr.info/tracks/{t_slug}" if t_slug else url
        out.append(
            _make_evidence_record(
                source_family="hdrr",
                field=field,
                original_value=_text(item.get("raw_genre_label") or item.get("raw_genre_slug")),
                normalized_value=val,
                identity_confidence=id_conf,
                verification=ver_lbl,
                source_url=rec_url,
                title=c_title,
                artists=c_artists,
                genre=[g for g in (p_genre, sub_genre) if g],
                attribution="Hard Dance Release Radar (public SSR HTML) — https://www.hdrr.info",
                provider_policy="robots.txt/llms.txt compliant public SSR HTML (no /api/ or /share/)",
                genre_evidence_kind="recording_specific" if t_slug else "artist_derived",
            )
        )
        break
    budget.matches_returned += len(out)
    return out


def _retrieve_discogs_genre(
    query_ctx: Mapping[str, Any],
    *,
    token: str,
    budget: RetrievalBudget,
    http_transport: Any = None,
) -> List[Dict[str, Any]]:
    field = str(query_ctx.get("field") or "genre").lower()
    if field not in ("genre", "subgenre") or not token:
        return []
    artist = _text(query_ctx.get("artist")).strip()
    title = _text(query_ctx.get("title")).strip()
    if not artist or not title:
        return []
    if not budget.try_consume("discogs"):
        return []
    params = urllib.parse.urlencode({"artist": artist, "track": title, "type": "release", "per_page": 5})
    url = f"https://api.discogs.com/database/search?{params}"
    code, _hdrs, raw, err = bounded_http_get(
        url,
        headers={"Authorization": f"Discogs token={token}", "Accept": "application/json"},
        allowed_domains=("api.discogs.com",),
        http_transport=http_transport,
    )
    if err or code != 200:
        budget.errors.append(redact_provider_secret(f"discogs:{err or f'http_{code}'}", [token])[:160])
        return []
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        budget.errors.append("discogs:malformed_json")
        return []
    results = parsed.get("results") if isinstance(parsed, Mapping) else None
    if not isinstance(results, list):
        return []
    out: List[Dict[str, Any]] = []
    for hit in results[:2]:
        if not isinstance(hit, Mapping) or not hit.get("id"):
            continue
        if not budget.try_consume("discogs"):
            break
        rel_url = f"https://api.discogs.com/releases/{hit['id']}"
        r_code, _rh, r_raw, r_err = bounded_http_get(
            rel_url,
            headers={"Authorization": f"Discogs token={token}", "Accept": "application/json"},
            allowed_domains=("api.discogs.com",),
            http_transport=http_transport,
        )
        if r_err or r_code != 200:
            continue
        try:
            rel = json.loads(r_raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(rel, Mapping):
            continue
        styles = [str(s) for s in (rel.get("styles") or []) if s]
        genres = [str(g) for g in (rel.get("genres") or []) if g]
        combined = list(dict.fromkeys(styles + genres))
        for trk in (rel.get("tracklist") or []):
            if not isinstance(trk, Mapping):
                continue
            t_title = _text(trk.get("title")).strip()
            raw_arts = trk.get("artists") or rel.get("artists") or []
            arts = [
                re.sub(r" \(\d+\)$", "", _text(x.get("name") if isinstance(x, Mapping) else x)).strip()
                for x in raw_arts
            ]
            t_dur = seconds_from_val(trk.get("duration"))
            matched, id_conf, ver_lbl = _assess_recording_match(
                query_ctx,
                cand_title=t_title,
                cand_artists=[a for a in arts if a],
                cand_duration=t_dur,
            )
            if not matched:
                continue
            norm_vals = [
                canonical_subgenre(x) if field == "subgenre" else canonical_genre(x)
                for x in combined
            ]
            norm_vals = [v for v in norm_vals if v]
            if not norm_vals:
                continue
            out.append(
                _make_evidence_record(
                    source_family="discogs",
                    field=field,
                    original_value=", ".join(combined[:6]),
                    normalized_value=norm_vals[0],
                    identity_confidence=id_conf,
                    verification=ver_lbl,
                    source_url=rel_url,
                    title=t_title,
                    artists=[a for a in arts if a],
                    duration_seconds=t_dur,
                    genre=list(dict.fromkeys(norm_vals)),
                    attribution="Factual release metadata from Discogs (CC0 elements) — https://api.discogs.com",
                    provider_policy="CC0 factual elements; no raw API payload bulk cache",
                    genre_evidence_kind="recording_specific",
                )
            )
            break
        if out:
            break
    budget.matches_returned += len(out)
    return out


def inspect_retrieval_routes(
    config: Any,
    *,
    field: str,
    cleared_families: Set[str],
    disabled_families: Set[str],
) -> Dict[str, Any]:
    """Inventory all permitted Mode B retrieval routes for ``field`` and explain any missing config."""
    target_fields = ("key", "bpm", "genre") if field == "all" else (str(field or "key").strip().lower(),)
    active_routes: List[Dict[str, Any]] = []
    missing_or_blocked: List[Dict[str, Any]] = []

    for spec in PROVIDER_RETRIEVAL_INVENTORY:
        prov = spec["provider"]
        if not (set(spec["fields"]) & set(target_fields)):
            continue
        if not spec.get("permitted_route"):
            missing_or_blocked.append(
                {
                    "provider": prov,
                    "status": "blocked_by_policy",
                    "reason": spec.get("blocked_reason") or "not_permitted",
                    "license": spec.get("license", ""),
                }
            )
            continue
        if prov in disabled_families:
            missing_or_blocked.append(
                {
                    "provider": prov,
                    "status": "disabled_by_config",
                    "reason": f"{prov} is listed in DISABLED_RESEARCH_PROVIDERS",
                }
            )
            continue
        # Check credential / enable flag
        cred_setting = spec.get("credential_setting")
        enable_setting = spec.get("enable_setting")
        if cred_setting:
            attr = cred_setting.lower()
            val = getattr(config, attr, None) if config is not None else None
            if not val and config is not None and hasattr(config, "get"):
                val = config.get(cred_setting)
            if not str(val or "").strip():
                missing_or_blocked.append(
                    {
                        "provider": prov,
                        "status": "not_configured",
                        "reason": f"Missing {cred_setting} in config/env",
                        "fields": list(spec["fields"]),
                        "license": spec.get("license", ""),
                    }
                )
                continue
        if enable_setting:
            default_en = enable_setting == "HDRR_ENABLED"
            enabled_flag = (
                bool(config.get_bool(enable_setting, default_en))
                if (config is not None and hasattr(config, "get_bool"))
                else default_en
            )
            if not enabled_flag:
                missing_or_blocked.append(
                    {
                        "provider": prov,
                        "status": "not_enabled",
                        "reason": f"Set {enable_setting}=True to enable this permitted free route",
                        "fields": list(spec["fields"]),
                        "license": spec.get("license", ""),
                    }
                )
                continue
        if spec.get("requires_terms_clearance") and prov not in cleared_families:
            missing_or_blocked.append(
                {
                    "provider": prov,
                    "status": "terms_not_cleared",
                    "reason": f"Add '{prov}' to TERMS_CLEARED_PROVIDERS after confirming terms/attribution",
                    "fields": list(spec["fields"]),
                    "license": spec.get("license", ""),
                }
            )
            continue
        # Verify at least one target field is permitted under licensing registry
        permitted_target_fields = [f for f in target_fields if f in spec["fields"] and is_provider_field_permitted(prov, f)]
        if not permitted_target_fields:
            missing_or_blocked.append(
                {
                    "provider": prov,
                    "status": "field_not_permitted",
                    "reason": f"{prov} is not permitted for fields {list(target_fields)} under licensing policy",
                }
            )
            continue

        active_routes.append(
            {
                "provider": prov,
                "label": spec["label"],
                "fields": permitted_target_fields,
                "lineage": spec["lineage"],
                "license": spec["license"],
                "quota": spec.get("quota", ""),
            }
        )

    return {
        "field": field,
        "has_permitted_route": bool(active_routes),
        "active_routes": active_routes,
        "missing_or_blocked_routes": missing_or_blocked,
        "inventory": list(PROVIDER_RETRIEVAL_INVENTORY),
    }


def build_permitted_retriever(
    config: Any,
    *,
    field: str,
    cleared_families: Set[str],
    disabled_families: Set[str],
    retrieval_budget: RetrievalBudget,
    cache: Optional[RetrievalEvidenceCache] = None,
    refresh_cache: bool = False,
    http_transport: Optional[Callable[..., Tuple[int, Dict[str, str], bytes]]] = None,
) -> Tuple[Optional[Callable[[Mapping[str, Any]], List[Dict[str, Any]]]], Dict[str, Any]]:
    """Construct a real bounded Mode B retriever wired ONLY to permitted, configured routes.

    Returns ``(None, route_diagnostics)`` when no permitted route is configured for ``field``,
    so Mode B reports ``blocked_no_free_retrieval_route`` honestly with actionable config notes.
    """
    diag = inspect_retrieval_routes(
        config,
        field=field,
        cleared_families=cleared_families,
        disabled_families=disabled_families,
    )
    if not diag["has_permitted_route"]:
        return None, diag

    active_names = [r["provider"] for r in diag["active_routes"]]
    getsongbpm_key = str(getattr(config, "getsongbpm_api_key", "") or (config.get("GETSONGBPM_API_KEY", "") if hasattr(config, "get") else "") or "").strip()
    discogs_tok = str(getattr(config, "discogs_token", "") or (config.get("DISCOGS_TOKEN", "") if hasattr(config, "get") else "") or "").strip()

    def _retriever(query_ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        q_field = str(query_ctx.get("field") or field).strip().lower()
        collected: List[Dict[str, Any]] = []
        pages_this_track = 0

        for prov in active_names:
            if retrieval_budget.remaining() <= 0 or pages_this_track >= retrieval_budget.max_pages_per_track:
                break
            ckey = RetrievalEvidenceCache.query_key(prov, q_field, query_ctx) if cache is not None else ""
            if cache is not None and not refresh_cache:
                cached_items = cache.get(ckey)
                if cached_items is not None:
                    retrieval_budget.cache_hits += 1
                    collected.extend(cached_items)
                    continue

            before_calls = retrieval_budget.calls_used
            items: List[Dict[str, Any]] = []
            if prov == "getsongbpm" and q_field in ("key", "bpm"):
                items = _retrieve_getsongbpm(
                    query_ctx,
                    api_key=getsongbpm_key,
                    budget=retrieval_budget,
                    http_transport=http_transport,
                )
            elif prov == "acousticbrainz" and q_field in ("key", "bpm"):
                items = _retrieve_acousticbrainz(
                    query_ctx,
                    budget=retrieval_budget,
                    http_transport=http_transport,
                )
            elif prov == "musicbrainz" and q_field == "genre":
                items = _retrieve_musicbrainz_genre(
                    query_ctx,
                    budget=retrieval_budget,
                    http_transport=http_transport,
                )
            elif prov == "hdrr" and q_field in ("genre", "subgenre"):
                items = _retrieve_hdrr_genre(
                    query_ctx,
                    budget=retrieval_budget,
                    http_transport=http_transport,
                )
            elif prov == "discogs" and q_field in ("genre", "subgenre"):
                items = _retrieve_discogs_genre(
                    query_ctx,
                    token=discogs_tok,
                    budget=retrieval_budget,
                    http_transport=http_transport,
                )
            if retrieval_budget.calls_used > before_calls:
                pages_this_track += 1
            if cache is not None and (items or retrieval_budget.calls_used > before_calls):
                # Do NOT cache raw Discogs payloads — only normalized factual citation metadata
                cache.put(ckey, items, provider=prov, field=q_field)
            collected.extend(items)
        return collected

    return _retriever, diag


def load_manual_reference_evidence(path: pathlib.Path | str) -> Dict[str, List[Dict[str, Any]]]:
    """Load user-supplied manual reference URL/value records (JSON or CSV).

    Explicitly tagged ``evidence_origin="user_supplied_manual_reference"``,
    ``independent_engine_retrieval=False``. Never presented as independent engine retrieval!
    """
    p = pathlib.Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Manual reference file not found: {p}")

    raw_rows: List[Mapping[str, Any]] = []
    if p.suffix.lower() == ".csv":
        with p.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                raw_rows.append(dict(row))
    else:
        parsed = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(parsed, list):
            raw_rows = [r for r in parsed if isinstance(r, Mapping)]
        elif isinstance(parsed, Mapping) and isinstance(parsed.get("items"), list):
            raw_rows = [r for r in parsed["items"] if isinstance(r, Mapping)]

    by_file_id: Dict[str, List[Dict[str, Any]]] = {}
    for row in raw_rows:
        fid = _text(row.get("file_id")).strip()
        fld = _text(row.get("field") or "key").strip().lower()
        val = _text(row.get("value")).strip()
        if not fid or not val or fld not in ("key", "bpm", "genre", "subgenre"):
            continue
        norm_val = (
            canonical_camelot(val) if fld == "key"
            else (str(int(round(float(val)))) if fld == "bpm" and _is_valid_num(val) else (canonical_genre(val) if fld == "genre" else canonical_subgenre(val)))
        )
        if not norm_val:
            continue
        src_label = _text(row.get("source_label") or row.get("source") or "user_manual_reference").strip()
        rec = _make_evidence_record(
            source_family="user_manual_reference",
            field=fld,
            original_value=val,
            normalized_value=norm_val,
            identity_confidence="USER_SUPPLIED",
            verification=f"User-supplied manual reference ({src_label})",
            source_url=_text(row.get("source_url") or row.get("url")).strip(),
            title=_text(row.get("title")),
            artists=[_text(row.get("artist"))] if row.get("artist") else [],
            isrc=_text(row.get("isrc")),
            duration_seconds=seconds_from_val(row.get("duration_seconds") or row.get("duration")),
            bpm=int(round(float(val))) if (fld == "bpm" and _is_valid_num(val)) else None,
            key=norm_val if fld == "key" else "",
            genre=[norm_val] if fld == "genre" else [],
            attribution=f"User-supplied manual reference: {src_label}",
            provider_policy="manual_reference_import_not_independent_engine_retrieval",
            evidence_origin="user_supplied_manual_reference",
        )
        rec["independent_engine_retrieval"] = False
        rec["source_lineage"] = origin_of(src_label) if src_label and src_label != "user_manual_reference" else "user_manual_reference"
        by_file_id.setdefault(fid, []).append(rec)
    return by_file_id


def _is_valid_num(raw: str) -> bool:
    try:
        fv = float(raw)
        return 40.0 <= fv <= 350.0
    except (TypeError, ValueError):
        return False
