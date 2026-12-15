"""Declarative provider capabilities, licensing and availability (v2.2.0).

Research replaces guessing. Before any provider is integrated for key recovery, this registry records
what the provider can actually supply, under which licence, whether its results may be persisted,
how strong its harder-styles coverage is, and whether it is reachable at all.

Findings used here (December 2026):

* **GetSongBPM** — free API key, 3,000 requests/hour, documented ``tempo``/``key_of``/``open_key``
  per song. The database is published CC BY 4.0 and the API requires a visible backlink, so results
  may be persisted *with attribution*. Verdict: integrate, attribution enforced.
  https://getsongbpm.com/api and https://getsongbpm.com/about
* **AcousticBrainz** — CC0, keyed by MusicBrainz recording ID, ``rhythm.bpm`` and ``tonal.key_key``.
  Frozen since 2022 with roughly 7.6M recordings, so it is a backfill/fallback, not a primary source
  for new hard-dance releases. Verdict: integrate as an optional CC0 fallback.
  https://acousticbrainz.org/api
* **Beatport** — exposes ``bpm`` and ``key{name, camelot}`` with the best hard-dance catalogue, but
  access is limited to pre-approved licensees and the terms forbid reproducing or storing API data.
  Verdict: partner agreement required; not integrated.
  https://support.beatport.com/hc/en-us/articles/4414997837716-Terms-and-Conditions
* **TuneBat** — no public API ("Currently no"), scraping prohibited, values sourced from Spotify.
  A key feed exists only through a commercial Songstats agreement. Verdict: unavailable.
  https://tunebat.com/Analyzer and https://tunebat.com/API
* **Discogs / MusicBrainz / HDRR** — useful for identity, genre and subgenre, but none carries a
  structured per-recording musical key. They are not key providers.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

FIELD_GENRE = "genre"
FIELD_SUBGENRE = "subgenre"
FIELD_BPM = "bpm"
FIELD_KEY = "key"
FIELD_ISRC = "isrc"
FIELD_DURATION = "duration"
FIELD_IDENTITY = "identity"
ALL_FIELDS: Tuple[str, ...] = (
    FIELD_GENRE,
    FIELD_SUBGENRE,
    FIELD_BPM,
    FIELD_KEY,
    FIELD_ISRC,
    FIELD_DURATION,
    FIELD_IDENTITY,
)

AVAILABILITY_AVAILABLE = "available"
AVAILABILITY_PARTNER_REQUIRED = "partner_agreement_required"
AVAILABILITY_UNAVAILABLE = "unavailable"

PERSISTENCE_FIRST_PARTY = "first_party"
PERSISTENCE_CC0 = "cc0_public_domain"
PERSISTENCE_ATTRIBUTION = "cc_by_attribution"
PERSISTENCE_TERMS_GATED = "terms_gated"
PERSISTENCE_NOT_PERMITTED = "not_permitted"

COVERAGE_STRONG = "strong"
COVERAGE_MEDIUM = "medium"
COVERAGE_WEAK = "weak"
COVERAGE_NONE = "none"
COVERAGE_UNKNOWN = "unknown"

_COVERAGE_RANK = {
    COVERAGE_STRONG: 4,
    COVERAGE_MEDIUM: 3,
    COVERAGE_WEAK: 2,
    COVERAGE_UNKNOWN: 1,
    COVERAGE_NONE: 0,
}
_PERSISTENCE_RANK = {
    PERSISTENCE_FIRST_PARTY: 4,
    PERSISTENCE_CC0: 4,
    PERSISTENCE_ATTRIBUTION: 3,
    PERSISTENCE_TERMS_GATED: 1,
    PERSISTENCE_NOT_PERMITTED: 0,
}


@dataclass(frozen=True)
class ProviderCapability:
    """One provider's documented capability and permission envelope."""

    key: str
    label: str
    source_family: str
    fields: Tuple[str, ...]
    availability: str
    persistence: str
    coverage_hard_dance: str
    identity: str  # "exact_recording" | "artist_level" | "release_level" | "own_file"
    licence: str
    requires_credential: bool = False
    credential_setting: str = ""
    credential_attribute: str = ""
    rate_limit: str = ""
    docs_url: str = ""
    aliases: Tuple[str, ...] = ()
    evidence_urls: Tuple[str, ...] = ()
    requires_attribution: bool = False
    attribution: str = ""
    key_confidence_ceiling: str = "MEDIUM"
    notes: str = ""
    caution: str = ""

    def supplies(self, field_name: str) -> bool:
        return field_name in self.fields

    def usable_for(self, field_name: str) -> bool:
        """Whether this provider may supply a field at all in this build."""
        return (
            self.supplies(field_name)
            and self.availability == AVAILABILITY_AVAILABLE
            and self.persistence != PERSISTENCE_NOT_PERMITTED
        )

    def score(self, field_name: str) -> Tuple[int, int, int, str]:
        """Ordering key: coverage, persistence, exactness, then label (stable)."""
        exact = 2 if self.identity == "exact_recording" else 1 if self.identity in ("own_file", "release_level") else 0
        return (
            _COVERAGE_RANK.get(self.coverage_hard_dance, 0),
            _PERSISTENCE_RANK.get(self.persistence, 0),
            exact,
            self.label,
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


PROVIDERS: Tuple[ProviderCapability, ...] = (
    ProviderCapability(
        key="local_acoustic",
        label="Local acoustic analyser",
        source_family="local_acoustic",
        fields=(FIELD_BPM, FIELD_KEY),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_FIRST_PARTY,
        coverage_hard_dance=COVERAGE_STRONG,
        identity="own_file",
        licence="First-party analysis of the owner's own audio",
        key_confidence_ceiling="HIGH",
        notes=(
            "Measures the exact file, needs no identity match and works offline. Hardstyle, hardcore "
            "and uptempo are kick-dominant, so v2.2.0 adds tuning correction, sub-bass down-weighting "
            "and per-section agreement checks."
        ),
    ),
    ProviderCapability(
        key="sonovault",
        label="SonoVault",
        source_family="sonovault",
        fields=(FIELD_BPM, FIELD_KEY, FIELD_GENRE, FIELD_SUBGENRE, FIELD_ISRC),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_TERMS_GATED,
        coverage_hard_dance=COVERAGE_STRONG,
        identity="exact_recording",
        licence="Commercial API; persistence only when provider terms are cleared",
        requires_credential=True,
        credential_setting="SONOVAULT_API_KEY",
        credential_attribute="sonovault_api_key",
        rate_limit="Project default pacing 3.2 s",
        docs_url="https://sonovault.now/",
        key_confidence_ceiling="HIGH",
        notes="Existing catalogue provider; exact ISRC lookup when available.",
    ),
    ProviderCapability(
        key="getsongbpm",
        label="GetSongBPM / GetSongKEY",
        source_family="getsongbpm",
        aliases=("getsongkey",),
        fields=(FIELD_BPM, FIELD_KEY),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_ATTRIBUTION,
        coverage_hard_dance=COVERAGE_MEDIUM,
        identity="exact_recording",
        licence="Data CC BY 4.0; API requires a visible backlink",
        requires_credential=True,
        credential_setting="GETSONGBPM_API_KEY",
        credential_attribute="getsongbpm_api_key",
        rate_limit="3,000 requests/hour; key blocked for one hour above the limit",
        docs_url="https://getsongbpm.com/api",
        evidence_urls=(
            "https://getsongbpm.com/about",
            "https://getsongbpm.com/api",
            "https://getsongkey.com/about",
        ),
        requires_attribution=True,
        attribution="BPM/key data from GetSongBPM (CC BY 4.0) — https://getsongbpm.com",
        key_confidence_ceiling="MEDIUM",
        notes=(
            "Song-level tempo, original published key and OpenKey. GetSongBPM and GetSongKEY are "
            "sister sites over one shared database and one api.getsong.co credential, so they are "
            "one source family, not independent corroboration. Catalogue data is partly "
            "Spotify/MusicBrainz-derived, so a club rip may be absent or keyed to a different "
            "entity; identity must still be verified and the value never outranks a verified "
            "acoustic result. Official sources: about pages state CC BY 4.0; API page requires a "
            "mandatory backlink and applies 3,000 requests/hour."
        ),
        caution="Attribution and backlink are mandatory; results are stored with their attribution.",
    ),
    ProviderCapability(
        key="acousticbrainz",
        label="AcousticBrainz",
        source_family="acousticbrainz",
        fields=(FIELD_BPM, FIELD_KEY),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_CC0,
        coverage_hard_dance=COVERAGE_WEAK,
        identity="exact_recording",
        licence="CC0 public domain",
        rate_limit="About 10 requests per 10 seconds per IP",
        docs_url="https://acousticbrainz.org/api",
        key_confidence_ceiling="MEDIUM",
        notes=(
            "Keyed by MusicBrainz recording ID, so it needs a resolved MBID and a recording-level "
            "match. Collection stopped in 2022; treat as a CC0 backfill and never as a hard-dance "
            "primary source."
        ),
    ),
    ProviderCapability(
        key="audiometa",
        label="AudioMeta",
        source_family="audiometa",
        fields=(FIELD_BPM, FIELD_KEY, FIELD_GENRE),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_TERMS_GATED,
        coverage_hard_dance=COVERAGE_MEDIUM,
        identity="exact_recording",
        licence="Commercial API; persistence only when provider terms are cleared",
        requires_credential=True,
        credential_setting="AUDIOMETA_API_KEY",
        credential_attribute="audiometa_api_key",
        rate_limit="Project request cap per run",
        key_confidence_ceiling="MEDIUM",
        notes="Existing catalogue provider, optional.",
    ),
    ProviderCapability(
        key="musicbrainz",
        label="MusicBrainz",
        source_family="musicbrainz",
        fields=(FIELD_IDENTITY, FIELD_ISRC, FIELD_DURATION),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_CC0,
        coverage_hard_dance=COVERAGE_WEAK,
        identity="release_level",
        licence="Core data CC0",
        rate_limit="About 1 request/second per IP",
        docs_url="https://musicbrainz.org/doc/MusicBrainz_API",
        key_confidence_ceiling="LOW",
        notes="Recording identity and the MBID needed by AcousticBrainz. No key/BPM fields.",
    ),
    ProviderCapability(
        key="discogs",
        label="Discogs",
        source_family="discogs",
        fields=(FIELD_GENRE, FIELD_SUBGENRE, FIELD_IDENTITY, FIELD_DURATION),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_NOT_PERMITTED,
        coverage_hard_dance=COVERAGE_MEDIUM,
        identity="release_level",
        licence="API terms forbid caching content longer than necessary",
        requires_credential=True,
        credential_setting="DISCOGS_TOKEN",
        credential_attribute="discogs_token",
        rate_limit="60 requests/minute",
        docs_url="https://www.discogs.com/developers",
        notes="Release styles and tracklist durations; no structured key/BPM and no long-term cache.",
    ),
    ProviderCapability(
        key="hdrr",
        label="Hard Dance Release Radar",
        source_family="hdrr",
        fields=(FIELD_SUBGENRE, FIELD_GENRE),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_TERMS_GATED,
        coverage_hard_dance=COVERAGE_STRONG,
        identity="artist_level",
        licence="Project-configured cache TTL",
        credential_setting="HDRR_ENABLED",
        docs_url="https://www.hdrr.info/",
        key_confidence_ceiling="LOW",
        notes=(
            "Preferred harder-styles subgenre suggestion source. Artist-level evidence remains a "
            "suggestion and never authorizes a move or a key."
        ),
    ),
    ProviderCapability(
        key="beatport",
        label="Beatport",
        source_family="beatport",
        fields=(FIELD_BPM, FIELD_KEY, FIELD_GENRE, FIELD_SUBGENRE),
        availability=AVAILABILITY_PARTNER_REQUIRED,
        persistence=PERSISTENCE_NOT_PERMITTED,
        coverage_hard_dance=COVERAGE_STRONG,
        identity="exact_recording",
        licence="Pre-approved licensees only; API data may not be reproduced or stored",
        credential_setting="BEATPORT_API_ACCESS",
        rate_limit="Not published",
        docs_url="https://support.beatport.com/hc/en-us/articles/4414997837716-Terms-and-Conditions",
        key_confidence_ceiling="HIGH",
        notes=(
            "Best hard-dance catalogue and exposes key/BPM, but access is gated and persistence is "
            "forbidden. Not integrated; a written partner agreement is required before any call."
        ),
    ),
    ProviderCapability(
        key="serper",
        label="Serper Google Search (discovery transport)",
        source_family="serper",
        fields=(FIELD_GENRE, FIELD_SUBGENRE, FIELD_BPM, FIELD_KEY, FIELD_ISRC, FIELD_DURATION, FIELD_IDENTITY),
        availability=AVAILABILITY_AVAILABLE,
        persistence=PERSISTENCE_TERMS_GATED,
        coverage_hard_dance=COVERAGE_UNKNOWN,
        identity="search_transport",
        licence="Serper API returns public Google result text; underlying source is the provenance",
        requires_credential=True,
        credential_setting="SERPER_API_KEY",
        credential_attribute="serper_api_key",
        rate_limit="Credits per individual query; configurable batch and per-run cap",
        docs_url="https://serper.dev/",
        key_confidence_ceiling="MEDIUM",
        notes=(
            "Default first EXTERNAL discovery provider when SERPER_ENABLED is on. Serper is a "
            "transport, not an independent metadata authority: provenance is the underlying source "
            "domain, and a single exact source yields a MEDIUM candidate at best. Direct scrapers "
            "for Beatport/TuneBat remain unavailable."
        ),
        caution="Underlying source clearance (SERPER_TERMS_CLEARED) is required for permanent Sheet writes.",
    ),
    ProviderCapability(
        key="tunebat",
        label="TuneBat",
        source_family="tunebat",
        fields=(FIELD_BPM, FIELD_KEY),
        availability=AVAILABILITY_UNAVAILABLE,
        persistence=PERSISTENCE_NOT_PERMITTED,
        coverage_hard_dance=COVERAGE_UNKNOWN,
        identity="exact_recording",
        licence="No public API; scraping prohibited; values provided by Spotify",
        docs_url="https://tunebat.com/Analyzer",
        key_confidence_ceiling="LOW",
        notes=(
            "No API exists. A key feed is reachable only through a commercial Songstats agreement, "
            "so it is recorded as unavailable rather than scraped."
        ),
    ),
)

_BY_KEY: Dict[str, ProviderCapability] = {p.key: p for p in PROVIDERS}


def get_provider(key: str) -> Optional[ProviderCapability]:
    return _BY_KEY.get(str(key or "").strip().lower())


def provider_for_family(family: str) -> Optional[ProviderCapability]:
    fam = str(family or "").strip().lower()
    for provider in PROVIDERS:
        if provider.source_family == fam or provider.key == fam:
            return provider
    return None


def _credential_present(config: Any, provider: ProviderCapability) -> bool:
    if not provider.requires_credential:
        return True
    attribute = provider.credential_attribute or provider.credential_setting.lower()
    value = getattr(config, attribute, None) if config is not None else None
    if value is None and config is not None and hasattr(config, "get"):
        value = config.get(provider.credential_setting)
    return bool(str(value or "").strip())


def available_providers(
    config: Any = None,
    *,
    field_name: Optional[str] = None,
    require_credential: bool = True,
    include_partner_required: bool = False,
) -> List[ProviderCapability]:
    """Providers that may be used now, strongest harder-styles coverage first.

    A provider that needs a partner agreement or has no API is never returned as usable. A provider
    whose credential is missing is omitted when ``require_credential`` is true (the default), because
    selecting it would only manufacture a phantom attempt.
    """
    result: List[ProviderCapability] = []
    for provider in PROVIDERS:
        if provider.availability == AVAILABILITY_PARTNER_REQUIRED and not include_partner_required:
            continue
        if provider.availability == AVAILABILITY_UNAVAILABLE:
            continue
        if provider.persistence == PERSISTENCE_NOT_PERMITTED:
            continue
        if field_name and not provider.usable_for(field_name):
            continue
        if require_credential and not _credential_present(config, provider):
            continue
        result.append(provider)
    if field_name:
        result.sort(key=lambda p: p.score(field_name), reverse=True)
    else:
        result.sort(key=lambda p: p.label)
    return result


def providers_for_missing_fields(
    missing_fields: Iterable[str],
    config: Any = None,
    *,
    require_credential: bool = True,
) -> Dict[str, List[Dict[str, Any]]]:
    """Map each missing field to the ordered providers that can actually supply it.

    This is the P2 selection rule: a provider is chosen because it supplies the *missing* field, its
    licence permits keeping the result and it is reachable — never because it is first in a fixed
    list. Providers that cannot help are not contacted.
    """
    plan: Dict[str, List[Dict[str, Any]]] = {}
    for name in missing_fields:
        field_name = str(name or "").strip().lower()
        if field_name not in ALL_FIELDS:
            continue
        chosen = available_providers(config, field_name=field_name, require_credential=require_credential)
        plan[field_name] = [
            {
                "provider": p.key,
                "label": p.label,
                "identity": p.identity,
                "persistence": p.persistence,
                "coverage": p.coverage_hard_dance,
                "confidence_ceiling": p.key_confidence_ceiling,
                "requires_attribution": p.requires_attribution,
            }
            for p in chosen
        ]
    return plan


def key_providers(config: Any = None, *, require_credential: bool = True) -> List[ProviderCapability]:
    """Ordered key-capable providers for key recovery (local analyser first, then catalogues)."""
    providers = available_providers(config, field_name=FIELD_KEY, require_credential=require_credential)
    # Local analysis is the only source that measures the exact file, so it always leads.
    providers.sort(
        key=lambda p: (
            0 if p.key == "local_acoustic" else 1,
            -_COVERAGE_RANK.get(p.coverage_hard_dance, 0),
            -_PERSISTENCE_RANK.get(p.persistence, 0),
            p.label,
        )
    )
    return providers


def registry_report(config: Any = None) -> Dict[str, Any]:
    """Secret-free report of every provider, its verdict and whether it is configured now."""
    rows: List[Dict[str, Any]] = []
    for provider in PROVIDERS:
        row = provider.to_dict()
        row["configured"] = _credential_present(config, provider)
        row["usable_now"] = (
            provider.availability == AVAILABILITY_AVAILABLE
            and provider.persistence != PERSISTENCE_NOT_PERMITTED
            and (not provider.requires_credential or row["configured"])
        )
        row["verdict"] = {
            AVAILABILITY_AVAILABLE: (
                "usable" if row["usable_now"] else "available_but_not_configured"
            ),
            AVAILABILITY_PARTNER_REQUIRED: "partner_agreement_required",
            AVAILABILITY_UNAVAILABLE: "unavailable",
        }.get(provider.availability, provider.availability)
        rows.append(row)
    rows.sort(key=lambda r: (r["availability"] != AVAILABILITY_AVAILABLE, r["label"]))
    return {
        "providers": rows,
        "key_providers": [p.key for p in key_providers(config, require_credential=False)],
        "attributions": [p.attribution for p in PROVIDERS if p.requires_attribution],
    }
