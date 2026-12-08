"""GetSongBPM provider (v2.2.0).

Licensing: the GetSongBPM database is published under CC BY 4.0 and the API requires a visible
backlink (https://getsongbpm.com/api). Results may be persisted **with attribution**, which every
candidate carries in ``source_metadata``. Responses are not written to the generic persistent HTTP
cache because that cache has no attribution surface; the evidence itself is stored as a candidate.

Only a genuine recording-level identity match is accepted. A song-entity title/artist match is not
evidence that this 12" rip is the same recording, so the shared matcher gate is applied before any
candidate is returned.
"""
from __future__ import annotations

import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from ..core.camelot import canonical_camelot
from ..core.matcher import extract_version_tokens, match_track, seconds_from_val
from ..models import Candidate
from .base import BaseProvider, ProviderCallOutcome, ProviderStatus

ATTRIBUTION = "BPM/key data from GetSongBPM (CC BY 4.0) — https://getsongbpm.com"


def _first_text(item: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if value is None:
            continue
        if isinstance(value, dict):
            value = value.get("name") or value.get("title") or ""
        text = str(value).strip()
        if text:
            return text
    return ""


def _as_float(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


class GetSongBPMProvider(BaseProvider):
    """Client for the GetSongBPM search API (tempo and original/open key)."""

    ALLOWS_OPEN_PERSISTENT_CACHE = False
    DEFAULT_CACHE_TTL_SECONDS = 0
    LICENSE_ID = "cc_by_4_0"
    PERSISTENCE_PERMISSION = "allowed_with_attribution"
    REQUIRES_ATTRIBUTION = True
    # Official API page: 3,000 requests/hour, key blocked for one hour on excess. 1.2 s pacing is the
    # hard floor; the default adds margin for clock jitter.
    MIN_REQUIRED_DELAY_SECONDS = 1.2
    RATE_LIMIT_PER_HOUR = 3000
    SITE_URL = "https://getsongbpm.com"
    KEY_SITE_URL = "https://getsongkey.com"
    API_DOCS_URL = "https://getsongbpm.com/api"

    def __init__(
        self,
        api_key: Optional[str] = None,
        contact: str = "",
        max_requests: int = 25,
        db: Optional[Any] = None,
        provider_terms_cleared: bool = False,
        default_delay: float = 1.25,
        base_url: str = "https://api.getsong.co",
        **kwargs: Any,
    ):
        super().__init__(
            "GetSongBPM",
            default_delay=default_delay,
            max_requests=max_requests,
            contact=contact,
            db=db,
            provider_terms_cleared=provider_terms_cleared,
            **kwargs,
        )
        self.api_key = (api_key or "").strip() or None
        self.base_url = base_url.rstrip("/")
        self.register_secret(self.api_key, is_primary_credential=True)

    def can_persist_cache(self) -> bool:
        # The generic cache cannot carry attribution, so it is deliberately not used.
        return False

    def _parse_item_to_candidate(self, item: Dict[str, Any]) -> Optional[Candidate]:
        title = _first_text(item, "title", "song", "name")
        artist = _first_text(item, "artist", "artists", "artist_name")
        if not title or not artist:
            return None

        raw_open_key = _first_text(item, "open_key", "key_open", "key_alphanumeric")
        raw_key_of = _first_text(item, "key_of", "key", "key_musical")
        key = canonical_camelot(raw_open_key) or canonical_camelot(raw_key_of)

        bpm = _as_float(item.get("tempo") if item.get("tempo") is not None else item.get("bpm"))
        _, version_tokens, remixer = extract_version_tokens(title)
        url = _first_text(item, "url", "song_url", "permalink")

        return Candidate(
            provider="GetSongBPM",
            title=title,
            artists=[artist],
            duration=seconds_from_val(item.get("duration") or item.get("duration_ms")),
            isrc=_first_text(item, "isrc") or None,
            bpm=round(bpm, 1) if bpm else None,
            key=key or None,
            genre=[],
            labels=[],
            url=url or None,
            match_confidence="exact",
            source_family="getsongbpm",
            raw_source_genre=[],
            genre_evidence_kind="unknown_provenance",
            source_metadata={
                "evidence_origin": "getsongbpm_song_search",
                "field_scope": ["bpm", "key"],
                "raw_key": raw_open_key or raw_key_of,
                "raw_open_key": raw_open_key,
                "raw_key_of": raw_key_of,
                "version_tokens": sorted(version_tokens),
                "remixer_norm": remixer or "",
                "licence": "CC BY 4.0",
                "attribution": ATTRIBUTION,
                "persistence": "allowed_with_attribution",
                "identity_scope": "song_entity",
            },
        )

    def verify_connectivity(self) -> ProviderCallOutcome:
        if not self.api_key:
            return ProviderCallOutcome(
                provider=self.name, status=ProviderStatus.NOT_CONFIGURED, error="API key not set"
            )
        outcome = self.request_detailed(
            f"{self.base_url}/search/",
            params={"api_key": self.api_key, "type": "song", "lookup": "Daft Punk One More Time"},
            use_cache=False,
        )
        if outcome.status == ProviderStatus.OK and not isinstance(outcome.data, dict):
            return ProviderCallOutcome(
                provider=self.name,
                status=ProviderStatus.MALFORMED_JSON,
                http_status=outcome.http_status,
                error="Unexpected response schema (not a JSON object)",
                request_made=True,
            )
        return outcome

    def search_detailed(
        self, artist: str, title: str, isrc: Optional[str] = None
    ) -> Tuple[List[Candidate], ProviderCallOutcome]:
        if not self.api_key:
            return [], ProviderCallOutcome(provider=self.name, status=ProviderStatus.NOT_CONFIGURED)

        lookup = f"{artist} {title}".strip()
        outcome = self.request_detailed(
            f"{self.base_url}/search/",
            params={"api_key": self.api_key, "type": "song", "lookup": lookup},
            use_cache=False,
        )
        candidates: List[Candidate] = []
        if outcome.status == ProviderStatus.OK and isinstance(outcome.data, dict):
            rows = outcome.data.get("search")
            if rows is None:
                rows = outcome.data.get("results") or outcome.data.get("songs") or []
            if isinstance(rows, dict):
                rows = rows.get("song") or rows.get("search") or []
            if isinstance(rows, list):
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    candidate = self._parse_item_to_candidate(item)
                    if candidate is None:
                        continue
                    # The shared matcher is the identity gate; no fuzzy hit becomes key evidence.
                    if match_track(artist, title, candidate.title, candidate.artists):
                        candidates.append(candidate)
            if not candidates:
                outcome = ProviderCallOutcome(
                    provider=self.name,
                    status=ProviderStatus.EMPTY,
                    http_status=outcome.http_status,
                    from_cache=outcome.from_cache,
                    request_made=outcome.request_made,
                )
        return candidates, outcome

    def search(self, artist: str, title: str, isrc: Optional[str] = None) -> List[Candidate]:
        candidates, _ = self.search_detailed(artist, title, isrc=isrc)
        return candidates
