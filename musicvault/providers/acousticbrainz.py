"""AcousticBrainz provider (v2.2.0).

AcousticBrainz data is CC0, so results may be persisted freely. It has no search endpoint: a lookup
is keyed by MusicBrainz recording ID, which means this provider can only contribute once identity is
resolved to an MBID. Collection stopped in 2022, so a miss is expected for new hard-dance releases
and is reported as ``empty`` rather than as a failure.

Rate limit: about 10 requests per 10 seconds per IP (https://acousticbrainz.org/api).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..core.camelot import canonical_camelot
from ..models import Candidate
from .base import BaseProvider, ProviderCallOutcome, ProviderStatus

ATTRIBUTION = "BPM/key data from AcousticBrainz (CC0) — https://acousticbrainz.org"


class AcousticBrainzProvider(BaseProvider):
    """CC0 low-level feature lookup by MusicBrainz recording ID."""

    ALLOWS_OPEN_PERSISTENT_CACHE = True
    DEFAULT_CACHE_TTL_SECONDS = 30 * 86400
    LICENSE_ID = "cc0"
    PERSISTENCE_PERMISSION = "allowed"
    REQUIRES_ATTRIBUTION = False
    MIN_REQUIRED_DELAY_SECONDS = 1.0

    def __init__(
        self,
        contact: str = "",
        max_requests: int = 25,
        db: Optional[Any] = None,
        provider_terms_cleared: bool = False,
        default_delay: float = 1.0,
        base_url: str = "https://acousticbrainz.org",
        **kwargs: Any,
    ):
        super().__init__(
            "AcousticBrainz",
            default_delay=default_delay,
            max_requests=max_requests,
            contact=contact,
            db=db,
            provider_terms_cleared=provider_terms_cleared,
            **kwargs,
        )
        self.base_url = base_url.rstrip("/")

    @staticmethod
    def _dig(data: Any, *path: str) -> Any:
        node = data
        for part in path:
            if not isinstance(node, dict):
                return None
            node = node.get(part)
        return node

    def lookup_mbid(self, mbid: str) -> Tuple[List[Candidate], ProviderCallOutcome]:
        clean = str(mbid or "").strip()
        if not clean:
            return [], ProviderCallOutcome(
                provider=self.name,
                status=ProviderStatus.REQUEST_ERROR,
                error="AcousticBrainz requires a MusicBrainz recording ID",
                request_made=False,
            )
        outcome = self.request_detailed(
            f"{self.base_url}/api/v1/{clean}/low-level",
            allow_404_as_empty=True,
        )
        if outcome.status != ProviderStatus.OK or not isinstance(outcome.data, dict):
            return [], outcome

        bpm_raw = self._dig(outcome.data, "rhythm", "bpm")
        key_raw = self._dig(outcome.data, "tonal", "key_key")
        scale = str(self._dig(outcome.data, "tonal", "key_scale") or "").strip().lower()
        key = canonical_camelot(f"{key_raw} {scale}") if key_raw else ""
        if not key:
            key = canonical_camelot(key_raw)

        bpm: Optional[float] = None
        try:
            if bpm_raw is not None:
                value = float(bpm_raw)
                bpm = round(value, 1) if value > 0 else None
        except (TypeError, ValueError):
            bpm = None

        if not key and not bpm:
            return [], ProviderCallOutcome(
                provider=self.name,
                status=ProviderStatus.EMPTY,
                http_status=outcome.http_status,
                request_made=outcome.request_made,
            )

        candidate = Candidate(
            provider="AcousticBrainz",
            title="",
            artists=[],
            duration=None,
            isrc=None,
            bpm=bpm,
            key=key or None,
            genre=[],
            labels=[],
            url=f"https://acousticbrainz.org/{clean}",
            verification="Text only",
            match_confidence="exact",
            source_family="acousticbrainz",
            genre_evidence_kind="unknown_provenance",
            source_metadata={
                "evidence_origin": "acousticbrainz_low_level",
                "mbid": clean,
                "field_scope": ["bpm", "key"],
                "raw_key_key": key_raw,
                "raw_key_scale": scale,
                "identity_scope": "musicbrainz_recording_id",
                "licence": "CC0",
                "attribution": ATTRIBUTION,
                "persistence": "allowed",
            },
        )
        return [candidate], outcome

    def search(self, artist: str, title: str, isrc: Optional[str] = None) -> List[Candidate]:
        # Deliberately empty: there is no title/artist search. Callers must resolve an MBID first.
        return []
