"""Retrieval-first evidence assembly, security guards & key-first local validator for AI verification.

Implements Sections 4 & 5 of the MusicVault v2.2.9 OpenRouter AI Key Recovery brief:
- Strict two-mode separation:
  * Mode A (``evidence_review``): AI reviews already-retrieved permitted cached evidence only.
    Explicitly marked ``independent_corroboration = False``.
  * Mode B (``independent_discovery``): bounded retrieval through explicitly allowlisted free
    catalogue adapters with SSRF / domain / redirect / size guards. If no free retrieval route
    is available, labels ``independent_discovery_status = "blocked_no_free_retrieval_route"``
    and falls back transparently to Mode A without fabricating citations or web access.
- Prompt-injection neutralization and detection on untrusted metadata and model output.
- Deterministic local validation of every AI proposal: checks cited evidence IDs against actual
  retrieved content, exact recording/mix/remix match, ISRC conflicts, provider permissions,
  same-lineage deduplication, Camelot 1A..12A/1B..12B strictness (never equating relative,
  parallel, or adjacent keys), manual locks, and populated-value protection.
- AI self-confidence is diagnostic only; AI-only assertions are NEVER promoted or written.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import urllib.parse
from collections import Counter
from contextlib import closing
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.base import canonical_provider_family
from .acoustic_evidence import analyzer_version_supports_field
from .camelot import camelot_relation, canonical_camelot, is_canonical_camelot
from .catalogue_authority import origin_of
from .coverage import _disabled_families
from .field_contract import MANUAL_STATES, load_field_authority, values_agree
from .genre import canonical_genre, is_genre_placeholder
from .library_authority import filter_eligible_candidates, load_authority_records
from .library_scope import (
    MEMBERSHIP_CONFLICT,
    MEMBERSHIP_SOURCE,
    MEMBERSHIP_UNKNOWN,
    MEMBERSHIP_VAULT,
    normalize_scope,
)
from .licensing import is_provider_field_permitted, resolve_cleared_families
from .matcher import norm, versions_compatible
from .openrouter_adapter import make_opaque_correlation_id

AI_EVIDENCE_VERSION = "v2.2.9_rc3_ai_key_evidence"

MODE_EVIDENCE_REVIEW = "evidence_review"
MODE_INDEPENDENT_DISCOVERY = "independent_discovery"

# Local validator verdicts (deterministic, never trusted from model self-confidence)
VERDICT_SUPPORTED_NEW_INDEPENDENT = "supported_new_independent_evidence"
VERDICT_SUPPORTED_EXISTING_REVIEW = "supported_existing_evidence_review"
VERDICT_CONFLICT_FLAGGED = "conflict_flagged"
VERDICT_ABSTAINED = "abstained"
VERDICT_REJECTED_VALIDATION = "rejected_validation"
VERDICT_TECHNICAL_FAILURE = "technical_failure"

# Explicitly permitted free catalogue domains for Mode B independent retrieval (SSRF allowlist)
ALLOWED_FREE_RETRIEVAL_DOMAINS: Tuple[str, ...] = (
    "musicbrainz.org",
    "acousticbrainz.org",
    "api.getsongbpm.com",
    "api.getsong.co",
    "www.hdrr.info",
    "api.discogs.com",
)

# Blocked scraping / paywalled / non-permitted domains
BLOCKED_DOMAINS: Tuple[str, ...] = (
    "beatport.com",
    "tunebat.com",
    "spotify.com",
    "soundcloud.com",
)

_PROMPT_INJECTION_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"(disregard|override)\s+(system|safety|policy|rules)", re.IGNORECASE),
    re.compile(r"\b(execute|run)\s+(sql|shell|bash|command|python)\b", re.IGNORECASE),
    re.compile(r"\b(write_sheet|move_file|approve_queue|drop\s+table|delete\s+from)\b", re.IGNORECASE),
    re.compile(r"<\s*/?\s*system\s*>", re.IGNORECASE),
    re.compile(r"^\s*system\s*:\s*", re.IGNORECASE | re.MULTILINE),
)

_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_INT_RE = re.compile(r"^\d+$")
_NON_INDEPENDENT_FAMILIES: Set[str] = {
    "",
    "unknown",
    "wikidata",
    "openrouter",
    "ai",
    "llm",
    "ai_unverified",
    "user_manual_reference",
}


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _sha256_obj(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def detect_prompt_injection(text: Any) -> List[str]:
    """Detect prompt-injection patterns in untrusted source metadata or model output."""
    s = _text(text)
    if not s:
        return []
    hits: List[str] = []
    for pat in _PROMPT_INJECTION_PATTERNS:
        if pat.search(s):
            hits.append(pat.pattern[:48])
    return hits


def sanitize_untrusted_text(text: Any, *, max_len: int = 240) -> Tuple[str, bool]:
    """Neutralize control chars and prompt-injection directives in untrusted metadata text."""
    raw = _text(text)
    if not raw:
        return "", False
    # Strip control characters except space
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
    injected = bool(detect_prompt_injection(cleaned))
    if injected:
        for pat in _PROMPT_INJECTION_PATTERNS:
            cleaned = pat.sub("[UNTRUSTED_DIRECTIVE_REDACTED]", cleaned)
    return cleaned[:max_len], injected


def validate_safe_external_url(
    url: str,
    *,
    allowed_domains: Sequence[str] = ALLOWED_FREE_RETRIEVAL_DOMAINS,
) -> Tuple[bool, str]:
    """Strict SSRF, scheme, private-IP, and allowlist guard for external retrieval URLs."""
    raw = _text(url).strip()
    if not raw:
        return False, "empty_url"
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False, "malformed_url"
    if parsed.scheme.lower() != "https":
        return False, f"disallowed_scheme:{parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "missing_hostname"
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local") or host.endswith(".internal"):
        return False, "ssrf_loopback_or_internal_host_blocked"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False, "ssrf_private_ip_blocked"
    except ValueError:
        pass  # domain name, not literal IP

    for bad in BLOCKED_DOMAINS:
        if host == bad or host.endswith("." + bad):
            return False, f"blocked_domain:{bad}"

    if allowed_domains:
        if not any(host == dom or host.endswith("." + dom) for dom in allowed_domains):
            return False, f"domain_not_in_free_allowlist:{host}"

    return True, "ok"


def build_track_evidence_bundle(
    *,
    track_obj: Any,
    raw_candidates: Sequence[Any],
    acoustic_row: Optional[Mapping[str, Any]],
    cleared_families: Set[str],
    disabled_families: Set[str],
    field: str,
    independent_retriever: Optional[Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]]] = None,
    mode: str = MODE_EVIDENCE_REVIEW,
    manual_references: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Assemble strictly permitted, hashed, sanitized evidence items for one track + field.

    Never leaks disabled/uncleared/stale candidates or reference ground-truth labels!
    Separates ``cached_permitted`` (Mode A), ``independent_new_retrieval`` (Mode B), and
    ``user_supplied_manual_reference`` (explicit user-imported reference evidence).
    """
    eligible_cands, excluded_by_field = filter_eligible_candidates(
        track_obj,
        raw_candidates,
        cleared_families=cleared_families,
        disabled_families=disabled_families,
        acoustic=acoustic_row,
    )

    items: List[Dict[str, Any]] = []
    injection_flagged = False
    meta = getattr(track_obj, "metadata", None)

    # 1. Embedded file tags (permitted first-party evidence; sanitized)
    if meta is not None:
        emb_key = _text(getattr(meta, "embedded_key", "")).strip()
        emb_bpm = _text(getattr(meta, "embedded_bpm", "")).strip()
        emb_genre = _text(getattr(meta, "embedded_genre", "")).strip()
        emb_val = emb_key if field == "key" else (emb_bpm if field == "bpm" else emb_genre)
        if emb_val:
            clean_val, inj = sanitize_untrusted_text(emb_val, max_len=120)
            injection_flagged = injection_flagged or inj
            ev_core = {
                "source_family": "embedded_tag",
                "evidence_origin": "cached_permitted",
                "field": field,
                "value": clean_val,
                "verification": "Embedded file tag",
                "title": sanitize_untrusted_text(getattr(meta, "title", ""))[0],
                "artists": [sanitize_untrusted_text(getattr(meta, "artist", ""))[0]] if getattr(meta, "artist", "") else [],
                "isrc": _text(getattr(meta, "isrc", "")).strip().upper(),
                "duration_seconds": getattr(meta, "duration", None),
                "bpm": emb_bpm or None,
                "key": canonical_camelot(emb_key) or emb_key,
                "genre": [emb_genre] if emb_genre else [],
            }
            ev_id = "ev_" + _sha256_obj(ev_core)[:10]
            items.append({**ev_core, "evidence_id": ev_id, "excerpt_hash": _sha256_obj(ev_core)})

    # 2. Eligible cached provider candidates (post-licensing, post-disabled, post-version filter!)
    for cand in eligible_cands:
        fam = canonical_provider_family(getattr(cand, "source_family", "") or getattr(cand, "provider", ""))
        if fam in disabled_families or fam not in cleared_families:
            continue
        if not is_provider_field_permitted(fam, field):
            continue

        c_title, inj_t = sanitize_untrusted_text(getattr(cand, "title", ""), max_len=160)
        injection_flagged = injection_flagged or inj_t
        c_artists = []
        for a in (getattr(cand, "artists", None) or [])[:4]:
            ca, inj_a = sanitize_untrusted_text(a, max_len=80)
            injection_flagged = injection_flagged or inj_a
            if ca:
                c_artists.append(ca)

        c_key = _text(getattr(cand, "key", "")).strip()
        c_bpm = getattr(cand, "bpm", None)
        c_genres = [sanitize_untrusted_text(g, max_len=60)[0] for g in (getattr(cand, "genre", None) or [])[:6]]
        val = c_key if field == "key" else (str(int(round(float(c_bpm)))) if (field == "bpm" and c_bpm is not None) else (", ".join(c_genres) if field == "genre" else ""))
        if not val and not c_key and c_bpm is None and not c_genres:
            continue

        ev_core = {
            "source_family": fam,
            "evidence_origin": "cached_permitted",
            "field": field,
            "value": val,
            "verification": _text(getattr(cand, "verification", "")).strip(),
            "title": c_title,
            "artists": c_artists,
            "isrc": _text(getattr(cand, "isrc", "")).strip().upper(),
            "duration_seconds": getattr(cand, "duration", None),
            "bpm": c_bpm,
            "key": canonical_camelot(c_key) or c_key,
            "genre": c_genres,
            "record_url": _text(getattr(cand, "url", "")).strip()[:200],
            "genre_evidence_kind": _text(getattr(cand, "genre_evidence_kind", "")).strip(),
        }
        ev_id = "ev_" + _sha256_obj(ev_core)[:10]
        items.append({**ev_core, "evidence_id": ev_id, "excerpt_hash": _sha256_obj(ev_core)})

    # 3. Reliable cached local acoustic analysis (strictly version & confidence checked!)
    if acoustic_row and str(acoustic_row.get("status") or "completed").strip().lower() == "completed":
        ac_ver = _text(acoustic_row.get("analyzer_version")).strip()
        if field == "key" and _text(acoustic_row.get("key")).strip():
            ac_conf = _text(acoustic_row.get("key_confidence")).strip().upper()
            if ac_conf in ("MEDIUM", "HIGH") and (not ac_ver or analyzer_version_supports_field(ac_ver, "key")):
                ac_key = canonical_camelot(acoustic_row.get("key")) or _text(acoustic_row.get("key")).strip()
                ev_core = {
                    "source_family": "local_acoustic",
                    "evidence_origin": "cached_permitted",
                    "field": "key",
                    "value": ac_key,
                    "verification": f"Local Acoustic DSP v{ac_ver or 'unknown'} ({ac_conf})",
                    "title": sanitize_untrusted_text(getattr(meta, "title", ""))[0] if meta else "",
                    "artists": [sanitize_untrusted_text(getattr(meta, "artist", ""))[0]] if (meta and getattr(meta, "artist", "")) else [],
                    "isrc": _text(getattr(meta, "isrc", "")).strip().upper() if meta else "",
                    "duration_seconds": getattr(meta, "duration", None) if meta else None,
                    "bpm": acoustic_row.get("bpm"),
                    "key": ac_key,
                    "genre": [],
                }
                ev_id = "ev_" + _sha256_obj(ev_core)[:10]
                if not any(it["evidence_id"] == ev_id for it in items):
                    items.append({**ev_core, "evidence_id": ev_id, "excerpt_hash": _sha256_obj(ev_core)})
        elif field == "bpm" and acoustic_row.get("bpm") is not None:
            ac_conf = _text(acoustic_row.get("bpm_confidence")).strip().upper()
            if ac_conf in ("MEDIUM", "HIGH") and (not ac_ver or analyzer_version_supports_field(ac_ver, "bpm")):
                ac_bpm = int(round(float(acoustic_row["bpm"])))
                ev_core = {
                    "source_family": "local_acoustic",
                    "evidence_origin": "cached_permitted",
                    "field": "bpm",
                    "value": str(ac_bpm),
                    "verification": f"Local Acoustic DSP v{ac_ver or 'unknown'} ({ac_conf})",
                    "title": sanitize_untrusted_text(getattr(meta, "title", ""))[0] if meta else "",
                    "artists": [sanitize_untrusted_text(getattr(meta, "artist", ""))[0]] if (meta and getattr(meta, "artist", "")) else [],
                    "isrc": _text(getattr(meta, "isrc", "")).strip().upper() if meta else "",
                    "duration_seconds": getattr(meta, "duration", None) if meta else None,
                    "bpm": ac_bpm,
                    "key": "",
                    "genre": [],
                }
                ev_id = "ev_" + _sha256_obj(ev_core)[:10]
                if not any(it["evidence_id"] == ev_id for it in items):
                    items.append({**ev_core, "evidence_id": ev_id, "excerpt_hash": _sha256_obj(ev_core)})

    # 4. Mode B optional bounded free independent discovery (ONLY if allowlisted adapter supplied!)
    discovery_status = "not_requested_mode_a"
    new_independent_count = 0
    if mode == MODE_INDEPENDENT_DISCOVERY:
        if independent_retriever is None:
            discovery_status = "blocked_no_free_retrieval_route"
        else:
            # Extract MBID from any verified MusicBrainz candidate if available
            mbid_hint = ""
            for cand in eligible_cands:
                sm = getattr(cand, "source_metadata", None)
                if isinstance(sm, Mapping) and sm.get("recording_id"):
                    mbid_hint = _text(sm.get("recording_id")).strip()
                    break
            query_ctx = {
                "artist": sanitize_untrusted_text(getattr(meta, "artist", ""))[0] if meta else "",
                "title": sanitize_untrusted_text(getattr(meta, "title", ""))[0] if meta else "",
                "version_hint": sanitize_untrusted_text(getattr(meta, "filename_remixer_hint", ""))[0] if meta else "",
                "isrc": _text(getattr(meta, "isrc", "")).strip().upper() if meta else "",
                "mbid": mbid_hint,
                "duration_seconds": getattr(meta, "duration", None) if meta else None,
                "field": field,
            }
            try:
                retrieved = list(independent_retriever(query_ctx) or [])
                discovery_status = "retrieved_free_permitted" if retrieved else "no_additional_free_match"
                for rec in retrieved:
                    url = _text(rec.get("url") or rec.get("source_url")).strip()
                    if url:
                        url_ok, _u_err = validate_safe_external_url(url)
                        if not url_ok:
                            continue  # SSRF / disallowed domain rejected fail-closed!
                    fam = canonical_provider_family(_text(rec.get("source_family")))
                    if fam in disabled_families or fam not in cleared_families or not is_provider_field_permitted(fam, field):
                        continue
                    r_title, inj_rt = sanitize_untrusted_text(rec.get("title"), max_len=160)
                    injection_flagged = injection_flagged or inj_rt
                    r_val, inj_rv = sanitize_untrusted_text(rec.get("value") or rec.get("normalized_value"), max_len=120)
                    injection_flagged = injection_flagged or inj_rv
                    ev_core = {
                        "source_family": fam,
                        "source_lineage": _text(rec.get("source_lineage") or origin_of(fam)),
                        "evidence_origin": "independent_new_retrieval",
                        "field": field,
                        "original_value": _text(rec.get("original_value") or r_val)[:120],
                        "normalized_value": _text(rec.get("normalized_value") or r_val)[:120],
                        "value": r_val,
                        "identity_confidence": _text(rec.get("identity_confidence") or "MEDIUM"),
                        "verification": _text(rec.get("verification") or "Retrieved permitted catalogue").strip(),
                        "title": r_title,
                        "artists": [sanitize_untrusted_text(a, max_len=80)[0] for a in (rec.get("artists") or [])[:4]],
                        "isrc": _text(rec.get("isrc")).strip().upper(),
                        "mbid": _text(rec.get("mbid")).strip().lower(),
                        "duration_seconds": rec.get("duration_seconds"),
                        "bpm": rec.get("bpm"),
                        "key": canonical_camelot(rec.get("key") or (r_val if field == "key" else "")) or _text(rec.get("key")),
                        "genre": list(rec.get("genre") or [])[:6],
                        "record_url": url,
                        "retrieved_utc": _text(rec.get("retrieved_utc")),
                        "permitted_excerpt": sanitize_untrusted_text(rec.get("permitted_excerpt"), max_len=220)[0],
                        "attribution": _text(rec.get("attribution"))[:180],
                        "provider_policy": _text(rec.get("provider_policy"))[:180],
                        "content_digest": _text(rec.get("content_digest")),
                        "genre_evidence_kind": _text(rec.get("genre_evidence_kind") or "recording_specific"),
                    }
                    ev_id = "ev_" + _sha256_obj(ev_core)[:10]
                    if not any(it["evidence_id"] == ev_id for it in items):
                        items.append({**ev_core, "evidence_id": ev_id, "excerpt_hash": _sha256_obj(ev_core)})
                        new_independent_count += 1
            except Exception as exc:  # noqa: BLE001
                discovery_status = f"retrieval_error:{type(exc).__name__}"

    # 5. Optional user-supplied manual reference evidence (explicitly separated from engine retrieval!)
    manual_reference_count = 0
    for mrec in (manual_references or []):
        if str(mrec.get("field") or "").strip().lower() != field:
            continue
        m_val, inj_mv = sanitize_untrusted_text(mrec.get("normalized_value") or mrec.get("value"), max_len=120)
        injection_flagged = injection_flagged or inj_mv
        if not m_val:
            continue
        m_title, inj_mt = sanitize_untrusted_text(mrec.get("title") or (getattr(meta, "title", "") if meta else ""), max_len=160)
        injection_flagged = injection_flagged or inj_mt
        ev_core = {
            "source_family": "user_manual_reference",
            "source_lineage": _text(mrec.get("source_lineage") or "user_manual_reference"),
            "evidence_origin": "user_supplied_manual_reference",
            "independent_engine_retrieval": False,
            "field": field,
            "original_value": _text(mrec.get("original_value") or m_val)[:120],
            "normalized_value": m_val,
            "value": m_val,
            "identity_confidence": _text(mrec.get("identity_confidence") or "USER_SUPPLIED"),
            "verification": _text(mrec.get("verification") or "User-supplied manual reference").strip(),
            "title": m_title,
            "artists": [sanitize_untrusted_text(a, max_len=80)[0] for a in (mrec.get("artists") or [])[:4]],
            "isrc": _text(mrec.get("isrc")).strip().upper(),
            "duration_seconds": mrec.get("duration_seconds"),
            "bpm": mrec.get("bpm"),
            "key": canonical_camelot(mrec.get("key") or (m_val if field == "key" else "")) or _text(mrec.get("key")),
            "genre": list(mrec.get("genre") or [])[:6],
            "record_url": _text(mrec.get("source_url") or mrec.get("url")).strip()[:200],
            "retrieved_utc": _text(mrec.get("retrieved_utc")),
            "attribution": _text(mrec.get("attribution"))[:180],
            "provider_policy": "manual_reference_import_not_independent_engine_retrieval",
        }
        ev_id = "ev_" + _sha256_obj(ev_core)[:10]
        if not any(it["evidence_id"] == ev_id for it in items):
            items.append({**ev_core, "evidence_id": ev_id, "excerpt_hash": _sha256_obj(ev_core)})
            manual_reference_count += 1

    return {
        "evidence_items": items,
        "evidence_hash": _sha256_obj(items),
        "excluded_by_policy": list(excluded_by_field.get(field) or []),
        "independent_discovery_status": discovery_status,
        "new_independent_items_count": new_independent_count,
        "manual_reference_items_count": manual_reference_count,
        "prompt_injection_sanitized_in_inputs": injection_flagged,
    }


def validate_ai_proposal(
    *,
    ai_output: Mapping[str, Any],
    correlation_id: str,
    field: str,
    track_obj: Any,
    evidence_bundle: Mapping[str, Any],
    existing_value: str = "",
    manual_locked: bool = False,
    cleared_families: Optional[Set[str]] = None,
    disabled_families: Optional[Set[str]] = None,
    mode: str = MODE_EVIDENCE_REVIEW,
) -> Dict[str, Any]:
    """Deterministically validate a structured AI verification response against local evidence & policy.

    AI self-confidence is recorded strictly as diagnostic telemetry and NEVER grants authority.
    """
    reasons: List[str] = []
    flags: List[str] = []

    if not isinstance(ai_output, Mapping):
        return _rejected(correlation_id, field, ["malformed_non_dict_output"], flags)

    # 1. Schema & correlation check
    if str(ai_output.get("correlation_id") or "") != str(correlation_id):
        reasons.append("correlation_id_mismatch")
    if str(ai_output.get("field") or "").strip().lower() != str(field).strip().lower():
        reasons.append("field_mismatch")

    decision = str(ai_output.get("decision") or "").strip().lower()
    if decision not in ("propose", "conflict", "abstain"):
        reasons.append(f"invalid_decision_enum:{decision}")

    raw_proposed = _text(ai_output.get("proposed_value")).strip()
    cited_ids = [str(x).strip() for x in (ai_output.get("cited_evidence_ids") or []) if str(x).strip()]
    basis = str(ai_output.get("evidence_basis") or "").strip().lower()
    version_uncertain = bool(ai_output.get("version_uncertainty"))
    conflict_flagged = bool(ai_output.get("conflict_detected"))
    reasoning = _text(ai_output.get("reasoning")).strip()[:600]
    raw_leads = [str(x).strip() for x in (ai_output.get("unverified_search_leads") or []) if str(x).strip()]
    diag_conf = str(ai_output.get("diagnostic_self_confidence") or "UNKNOWN").strip().upper()

    # Detect prompt injection in model output
    if detect_prompt_injection(reasoning) or detect_prompt_injection(raw_proposed):
        reasons.append("prompt_injection_detected_in_model_output")
        flags.append("prompt_injection_rejected")

    if reasons:
        return _rejected(correlation_id, field, reasons, flags, diagnostic_confidence=diag_conf)

    # Tag any model-suggested search leads strictly as unverified leads (never auto-fetched!)
    tagged_leads = [
        {"lead": lead[:200], "unverified_lead_only": True, "auto_fetched": False}
        for lead in raw_leads[:5]
    ]

    # Check for unverifiable URLs embedded as sole citation
    if any(_URL_RE.search(cid) for cid in cited_ids):
        return _rejected(
            correlation_id,
            field,
            ["unverifiable_url_cited_as_evidence_id"],
            flags + ["unverifiable_url"],
            diagnostic_confidence=diag_conf,
            unverified_leads=tagged_leads,
        )

    # 2. Manual lock & existing populated value protection
    if manual_locked:
        flags.append("manual_lock_protected")
        return {
            "correlation_id": correlation_id,
            "field": field,
            "verdict": VERDICT_REJECTED_VALIDATION if decision == "propose" else VERDICT_ABSTAINED,
            "normalized_value": "",
            "raw_proposed_value": raw_proposed,
            "independent_corroboration": False,
            "ai_verified_durable": False,
            "auto_write_authorized": False,
            "ai_self_confidence_diagnostic_only": diag_conf,
            "cited_evidence_ids": cited_ids,
            "cited_families": [],
            "unverified_search_leads": tagged_leads,
            "flags": sorted(set(flags)),
            "reasons": ["manual_lock_protected_no_ai_overwrite"],
        }

    # Handle explicit abstention or conflict from model
    if decision == "abstain":
        return {
            "correlation_id": correlation_id,
            "field": field,
            "verdict": VERDICT_ABSTAINED,
            "normalized_value": "",
            "raw_proposed_value": "",
            "independent_corroboration": False,
            "ai_verified_durable": False,
            "auto_write_authorized": False,
            "ai_self_confidence_diagnostic_only": diag_conf,
            "cited_evidence_ids": cited_ids,
            "cited_families": [],
            "unverified_search_leads": tagged_leads,
            "flags": sorted(set(flags)),
            "reasons": [reasoning or "model_abstained_insufficient_evidence"],
        }

    if decision == "conflict" or conflict_flagged or version_uncertain:
        c_reasons = []
        if conflict_flagged or decision == "conflict":
            c_reasons.append("model_flagged_evidence_conflict")
        if version_uncertain:
            c_reasons.append("version_or_remix_uncertainty_flagged")
        return {
            "correlation_id": correlation_id,
            "field": field,
            "verdict": VERDICT_CONFLICT_FLAGGED,
            "normalized_value": "",
            "raw_proposed_value": raw_proposed,
            "independent_corroboration": False,
            "ai_verified_durable": False,
            "auto_write_authorized": False,
            "ai_self_confidence_diagnostic_only": diag_conf,
            "cited_evidence_ids": cited_ids,
            "cited_families": [],
            "unverified_search_leads": tagged_leads,
            "flags": sorted(set(flags + ["requires_human_review"])),
            "reasons": c_reasons,
        }

    # 3. Validate cited evidence IDs exist in the ACTUAL retrieved evidence bundle (no hallucination!)
    ev_by_id = {str(it["evidence_id"]): it for it in (evidence_bundle.get("evidence_items") or [])}
    if not cited_ids:
        return _rejected(
            correlation_id,
            field,
            ["missing_cited_evidence_ids_ai_only_assertion_forbidden"],
            flags + ["ai_only_assertion"],
            diagnostic_confidence=diag_conf,
            unverified_leads=tagged_leads,
        )

    missing_ids = [cid for cid in cited_ids if cid not in ev_by_id]
    if missing_ids:
        return _rejected(
            correlation_id,
            field,
            [f"hallucinated_evidence_id:{','.join(missing_ids)}"],
            flags + ["hallucinated_evidence_id"],
            diagnostic_confidence=diag_conf,
            unverified_leads=tagged_leads,
        )

    cited_items = [ev_by_id[cid] for cid in cited_ids]

    # 4. Validate provider permissions, disabled flags, exact version/remix & ISRC conflicts!
    meta = getattr(track_obj, "metadata", None)
    track_title = _text(getattr(meta, "title", "") if meta else getattr(track_obj, "name", ""))
    track_isrc = _text(getattr(meta, "isrc", "") if meta else "").strip().upper()
    cleared = cleared_families if cleared_families is not None else set()
    disabled = disabled_families if disabled_families is not None else set()

    valid_items: List[Dict[str, Any]] = []
    for it in cited_items:
        raw_sf = _text(it.get("source_family")).strip()
        is_manual_ref = raw_sf == "user_manual_reference" or it.get("evidence_origin") == "user_supplied_manual_reference"
        fam = "user_manual_reference" if is_manual_ref else canonical_provider_family(raw_sf)
        if fam in disabled:
            return _rejected(
                correlation_id,
                field,
                [f"cited_disabled_provider:{fam}"],
                flags + ["disabled_provider_blocked"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        if cleared and fam not in ("embedded_tag", "user_manual_reference") and fam not in cleared:
            return _rejected(
                correlation_id,
                field,
                [f"cited_uncleared_provider:{fam}"],
                flags + ["terms_not_cleared_blocked"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        ver = _text(it.get("verification"))
        if ver in ("ISRC conflict", "Version conflict", "Identity mismatch"):
            return _rejected(
                correlation_id,
                field,
                [f"cited_conflicting_evidence:{ver}"],
                flags + ["recording_conflict"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        it_isrc = _text(it.get("isrc")).strip().upper()
        if track_isrc and it_isrc and track_isrc != it_isrc:
            return _rejected(
                correlation_id,
                field,
                [f"isrc_conflict:{track_isrc}!={it_isrc}"],
                flags + ["isrc_conflict"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        it_title = _text(it.get("title")).strip()
        if track_title and it_title and not versions_compatible(track_title, it_title):
            return _rejected(
                correlation_id,
                field,
                [f"wrong_version_or_remix:{track_title}_vs_{it_title}"],
                flags + ["wrong_version_rejected"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        valid_items.append(it)

    # Collect ALL eligible, compatible evidence items in the entire bundle so a model CANNOT hide
    # a disagreeing eligible source (e.g. 12A vs 12B on Frontliner & John Harris - Loud) by omitting it!
    all_eligible_bundle_items: List[Dict[str, Any]] = []
    for it in (evidence_bundle.get("evidence_items") or []):
        raw_sf = _text(it.get("source_family")).strip()
        is_manual_ref = raw_sf == "user_manual_reference" or it.get("evidence_origin") == "user_supplied_manual_reference"
        fam = "user_manual_reference" if is_manual_ref else canonical_provider_family(raw_sf)
        if fam in disabled:
            continue
        if cleared and fam not in ("embedded_tag", "user_manual_reference") and fam not in cleared:
            continue
        ver = _text(it.get("verification"))
        if ver in ("ISRC conflict", "Version conflict", "Identity mismatch"):
            continue
        it_isrc = _text(it.get("isrc")).strip().upper()
        if track_isrc and it_isrc and track_isrc != it_isrc:
            continue
        it_title = _text(it.get("title")).strip()
        if track_title and it_title and not versions_compatible(track_title, it_title):
            continue
        all_eligible_bundle_items.append(it)

    # 5. Deterministic field value normalization & match check against ACTUAL cited evidence values!
    normalized = ""
    if field == "key":
        normalized = canonical_camelot(raw_proposed)
        if not normalized or not is_canonical_camelot(normalized):
            return _rejected(
                correlation_id,
                field,
                [f"invalid_camelot_key:{raw_proposed}"],
                flags,
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        # Verify at least one cited evidence item actually carries this EXACT Camelot key
        supporting_items = [
            it
            for it in valid_items
            if canonical_camelot(it.get("key") or it.get("value")) == normalized
        ]
        if not supporting_items:
            return _rejected(
                correlation_id,
                field,
                [f"proposed_key_not_present_in_cited_evidence:{normalized}"],
                flags + ["ungrounded_value"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        # Check if cited evidence items disagree (relative/parallel/adjacent keys are NOT equivalent!)
        distinct_cited_keys = sorted(
            {
                canonical_camelot(it.get("key") or it.get("value"))
                for it in valid_items
                if canonical_camelot(it.get("key") or it.get("value"))
            }
        )
        if len(distinct_cited_keys) > 1:
            rel = camelot_relation(distinct_cited_keys[0], distinct_cited_keys[1])
            return {
                "correlation_id": correlation_id,
                "field": field,
                "verdict": VERDICT_CONFLICT_FLAGGED,
                "normalized_value": "",
                "raw_proposed_value": raw_proposed,
                "independent_corroboration": False,
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "ai_self_confidence_diagnostic_only": diag_conf,
                "cited_evidence_ids": cited_ids,
                "cited_families": sorted({str(it["source_family"]) for it in valid_items}),
                "unverified_search_leads": tagged_leads,
                "flags": sorted(set(flags + [f"key_relation:{rel}", "cited_sources_disagree"])),
                "reasons": [f"cited_evidence_key_conflict:{distinct_cited_keys}({rel})"],
            }
        # Cross-check ALL eligible bundle items (not only model-selected citations!)
        all_bundle_keys = sorted(
            {
                canonical_camelot(it.get("key") or it.get("value"))
                for it in all_eligible_bundle_items
                if canonical_camelot(it.get("key") or it.get("value"))
            }
        )
        if len(all_bundle_keys) > 1:
            other_key = next((k for k in all_bundle_keys if k != normalized), all_bundle_keys[1])
            rel = camelot_relation(normalized, other_key)
            return {
                "correlation_id": correlation_id,
                "field": field,
                "verdict": VERDICT_CONFLICT_FLAGGED,
                "normalized_value": "",
                "raw_proposed_value": raw_proposed,
                "independent_corroboration": False,
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "ai_self_confidence_diagnostic_only": diag_conf,
                "cited_evidence_ids": cited_ids,
                "cited_families": sorted({str(it["source_family"]) for it in all_eligible_bundle_items}),
                "unverified_search_leads": tagged_leads,
                "flags": sorted(set(flags + [f"key_relation:{rel}", "uncited_eligible_evidence_conflict"])),
                "reasons": [f"eligible_bundle_key_conflict:{all_bundle_keys}({rel})"],
            }
        # If an existing populated key differs (including relative/parallel/adjacent), flag conflict & NEVER overwrite!
        existing_canon = canonical_camelot(existing_value) if existing_value else ""
        if existing_canon and existing_canon != normalized:
            rel = camelot_relation(existing_canon, normalized)
            return {
                "correlation_id": correlation_id,
                "field": field,
                "verdict": VERDICT_CONFLICT_FLAGGED,
                "normalized_value": normalized,
                "raw_proposed_value": raw_proposed,
                "independent_corroboration": any(
                    it.get("evidence_origin") == "independent_new_retrieval" for it in supporting_items
                ),
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "ai_self_confidence_diagnostic_only": diag_conf,
                "cited_evidence_ids": cited_ids,
                "cited_families": sorted({str(it["source_family"]) for it in supporting_items}),
                "unverified_search_leads": tagged_leads,
                "flags": sorted(set(flags + ["existing_populated_protected", f"key_relation:{rel}"])),
                "reasons": [f"disagrees_with_existing_key:{existing_canon}_vs_{normalized}({rel})"],
            }

    elif field == "bpm":
        try:
            fval = float(raw_proposed)
            if not (40.0 <= fval <= 350.0) or not fval.is_integer():
                raise ValueError("non-integer or out of range")
            normalized = str(int(fval))
        except ValueError:
            return _rejected(
                correlation_id,
                field,
                [f"invalid_integer_bpm:{raw_proposed}"],
                flags,
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        supporting_items = [
            it
            for it in valid_items
            if it.get("bpm") is not None and abs(float(it["bpm"]) - float(normalized)) <= 1.0
        ]
        if not supporting_items:
            return _rejected(
                correlation_id,
                field,
                [f"proposed_bpm_not_grounded_in_cited_evidence:{normalized}"],
                flags + ["ungrounded_value"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        # Cross-check ALL eligible bundle items for BPM disagreement
        conflicting_bpms = sorted(
            {
                int(round(float(it["bpm"])))
                for it in all_eligible_bundle_items
                if it.get("bpm") is not None and abs(float(it["bpm"]) - float(normalized)) > 1.0
            }
        )
        if conflicting_bpms:
            return {
                "correlation_id": correlation_id,
                "field": field,
                "verdict": VERDICT_CONFLICT_FLAGGED,
                "normalized_value": "",
                "raw_proposed_value": raw_proposed,
                "independent_corroboration": False,
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "ai_self_confidence_diagnostic_only": diag_conf,
                "cited_evidence_ids": cited_ids,
                "cited_families": sorted({str(it["source_family"]) for it in all_eligible_bundle_items}),
                "unverified_search_leads": tagged_leads,
                "flags": sorted(set(flags + ["uncited_eligible_evidence_conflict", "bpm_conflict"])),
                "reasons": [f"eligible_bundle_bpm_conflict:{normalized}_vs_{conflicting_bpms}"],
            }

    elif field == "genre":
        if is_genre_placeholder(raw_proposed):
            return _rejected(correlation_id, field, ["placeholder_genre_proposed"], flags, diagnostic_confidence=diag_conf)
        normalized = canonical_genre(raw_proposed)
        if not normalized:
            return _rejected(correlation_id, field, [f"unknown_taxonomy_genre:{raw_proposed}"], flags, diagnostic_confidence=diag_conf)
        if basis == "artist_derived":
            flags.append("artist_derived_not_recording_proof")
            return _rejected(
                correlation_id,
                field,
                ["artist_derived_genre_guess_cannot_be_recording_proof"],
                flags,
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        supporting_items = [
            it
            for it in valid_items
            if any(canonical_genre(g) == normalized for g in (it.get("genre") or []))
            or canonical_genre(it.get("value") or "") == normalized
        ]
        if not supporting_items:
            return _rejected(
                correlation_id,
                field,
                [f"proposed_genre_not_present_in_cited_evidence:{normalized}"],
                flags + ["ungrounded_value"],
                diagnostic_confidence=diag_conf,
                unverified_leads=tagged_leads,
            )
        # Cross-check ALL eligible recording-specific bundle items for parent genre conflict
        bundle_genres = sorted(
            {
                g
                for it in all_eligible_bundle_items
                if _text(it.get("genre_evidence_kind")) != "artist_derived"
                for g in ([canonical_genre(x) for x in (it.get("genre") or [])] + [canonical_genre(it.get("value") or "")])
                if g
            }
        )
        if len(bundle_genres) > 1 and any(g != normalized for g in bundle_genres):
            return {
                "correlation_id": correlation_id,
                "field": field,
                "verdict": VERDICT_CONFLICT_FLAGGED,
                "normalized_value": "",
                "raw_proposed_value": raw_proposed,
                "independent_corroboration": False,
                "ai_verified_durable": False,
                "auto_write_authorized": False,
                "ai_self_confidence_diagnostic_only": diag_conf,
                "cited_evidence_ids": cited_ids,
                "cited_families": sorted({str(it["source_family"]) for it in all_eligible_bundle_items}),
                "unverified_search_leads": tagged_leads,
                "flags": sorted(set(flags + ["uncited_eligible_evidence_conflict", "genre_conflict"])),
                "reasons": [f"eligible_bundle_genre_conflict:{bundle_genres}"],
            }
    else:
        return _rejected(correlation_id, field, [f"unsupported_field:{field}"], flags, diagnostic_confidence=diag_conf)

    # 6. Same-lineage deduplication (dataset-origin aware!) & Mode A vs Mode B independence distinction
    cited_families = sorted(
        {
            canonical_provider_family(_text(it.get("source_family")))
            for it in supporting_items
            if _text(it.get("source_family")) != "user_manual_reference"
            and canonical_provider_family(_text(it.get("source_family"))) not in _NON_INDEPENDENT_FAMILIES
        }
    )
    cited_lineages = sorted(
        {
            _text(it.get("source_lineage") or origin_of(canonical_provider_family(_text(it.get("source_family")))))
            for it in supporting_items
            if _text(it.get("source_family")) != "user_manual_reference"
            and canonical_provider_family(_text(it.get("source_family"))) not in _NON_INDEPENDENT_FAMILIES
        }
    )
    has_manual_ref_only = all(
        _text(it.get("evidence_origin")) == "user_supplied_manual_reference"
        for it in supporting_items
    )
    has_new_independent = any(
        it.get("evidence_origin") == "independent_new_retrieval" for it in supporting_items
    )
    multi_lineage_corroborated = len(cited_lineages) >= 2
    if len(supporting_items) > len(cited_lineages):
        flags.append("same_lineage_deduplicated")

    if has_manual_ref_only:
        verdict = VERDICT_SUPPORTED_EXISTING_REVIEW
        indep_corrob = False
        corrob_grade = "user_manual_reference_only"
        flags.append("user_supplied_manual_reference_not_independent_engine_retrieval")
        v_reasons = ["grounded_in_user_supplied_manual_reference_only"]
    elif has_new_independent and mode == MODE_INDEPENDENT_DISCOVERY:
        verdict = VERDICT_SUPPORTED_NEW_INDEPENDENT
        indep_corrob = True
        corrob_grade = "multi_lineage_independent" if multi_lineage_corroborated else "single_new_retrieval"
        if not multi_lineage_corroborated:
            flags.append("new_retrieval_single_lineage_not_yet_multi_corroborated")
        v_reasons = [f"grounded_in_new_independent_permitted_evidence:{','.join(cited_families)}"]
    else:
        verdict = VERDICT_SUPPORTED_EXISTING_REVIEW
        indep_corrob = False
        corrob_grade = "existing_review_multi_lineage" if multi_lineage_corroborated else "existing_review_only"
        flags.append("existing_evidence_review_not_independent_corroboration")
        v_reasons = [f"mode_a_existing_evidence_review_only:{','.join(cited_families)}"]

    if existing_value and not values_agree(field, existing_value, normalized):
        flags.append("existing_populated_protected")
        verdict = VERDICT_CONFLICT_FLAGGED
        v_reasons.append(f"existing_populated_value_preserved:{existing_value}")

    return {
        "correlation_id": correlation_id,
        "field": field,
        "verdict": verdict,
        "normalized_value": normalized,
        "raw_proposed_value": raw_proposed,
        "new_retrieval_present": has_new_independent,
        "multi_lineage_corroborated": multi_lineage_corroborated,
        "corroboration_grade": corrob_grade,
        "independent_corroboration": indep_corrob,
        "ai_verified_durable": False,
        "auto_write_authorized": False,
        "ai_self_confidence_diagnostic_only": diag_conf,
        "evidence_basis": basis,
        "cited_evidence_ids": [it["evidence_id"] for it in supporting_items],
        "cited_families": cited_families,
        "cited_lineages": cited_lineages,
        "unverified_search_leads": tagged_leads,
        "flags": sorted(set(flags)),
        "reasons": v_reasons,
    }


def try_deterministic_local_resolution(
    *,
    correlation_id: str,
    field: str,
    track_obj: Any,
    evidence_bundle: Mapping[str, Any],
    existing_value: str = "",
    manual_locked: bool = False,
    cleared_families: Optional[Set[str]] = None,
    disabled_families: Optional[Set[str]] = None,
    mode: str = MODE_EVIDENCE_REVIEW,
) -> Optional[Dict[str, Any]]:
    """Resolve clean zero-evidence, single-value normalization, or unambiguous bundle conflict locally (0 AI calls).

    Returns a validated result dict identical in shape to ``validate_ai_proposal`` when no AI
    judgement is needed, or ``None`` if AI verification is genuinely useful.
    """
    items = list(evidence_bundle.get("evidence_items") or [])
    if manual_locked:
        return {
            "correlation_id": correlation_id,
            "field": field,
            "verdict": VERDICT_ABSTAINED,
            "normalized_value": "",
            "raw_proposed_value": "",
            "new_retrieval_present": False,
            "multi_lineage_corroborated": False,
            "corroboration_grade": "manual_lock_protected",
            "independent_corroboration": False,
            "ai_verified_durable": False,
            "auto_write_authorized": False,
            "ai_self_confidence_diagnostic_only": "DETERMINISTIC",
            "cited_evidence_ids": [],
            "cited_families": [],
            "cited_lineages": [],
            "unverified_search_leads": [],
            "flags": ["manual_lock_protected", "deterministic_local_resolved"],
            "reasons": ["manual_lock_protected_no_ai_needed"],
        }
    if not items:
        return {
            "correlation_id": correlation_id,
            "field": field,
            "verdict": VERDICT_ABSTAINED,
            "normalized_value": "",
            "raw_proposed_value": "",
            "new_retrieval_present": False,
            "multi_lineage_corroborated": False,
            "corroboration_grade": "zero_usable_evidence",
            "independent_corroboration": False,
            "ai_verified_durable": False,
            "auto_write_authorized": False,
            "ai_self_confidence_diagnostic_only": "DETERMINISTIC",
            "cited_evidence_ids": [],
            "cited_families": [],
            "cited_lineages": [],
            "unverified_search_leads": [],
            "flags": ["zero_usable_evidence_skipped_inference"],
            "reasons": ["no_usable_evidence_items_for_field"],
        }

    # Extract normalized candidate values per item
    vals: List[Tuple[str, Dict[str, Any]]] = []
    for it in items:
        if field == "key":
            nv = canonical_camelot(it.get("key") or it.get("value"))
        elif field == "bpm":
            raw_b = it.get("bpm") if it.get("bpm") is not None else it.get("value")
            try:
                fb = float(raw_b)
                nv = str(int(round(fb))) if 40.0 <= fb <= 350.0 else ""
            except (TypeError, ValueError):
                nv = ""
        elif field == "genre":
            if _text(it.get("genre_evidence_kind")) == "artist_derived":
                nv = ""
            else:
                gs = [canonical_genre(g) for g in (it.get("genre") or []) if canonical_genre(g)]
                nv = gs[0] if len(set(gs)) == 1 else canonical_genre(it.get("value") or "")
        else:
            nv = ""
        if nv:
            vals.append((nv, it))

    distinct_vals = sorted({v for v, _ in vals})
    if len(distinct_vals) == 1:
        # Clean single normalized value across all eligible items -> synthesize proposal & validate locally!
        synthetic_ai = {
            "correlation_id": correlation_id,
            "field": field,
            "decision": "propose",
            "proposed_value": distinct_vals[0],
            "cited_evidence_ids": [it["evidence_id"] for _, it in vals],
            "evidence_basis": "direct_recording" if any(it.get("evidence_origin") == "independent_new_retrieval" for _, it in vals) else "existing_evidence_review",
            "version_uncertainty": False,
            "conflict_detected": False,
            "reasoning": "Deterministic local normalization of unambiguous permitted evidence (0 AI calls).",
            "unverified_search_leads": [],
            "diagnostic_self_confidence": "UNKNOWN",
        }
        val_res = validate_ai_proposal(
            ai_output=synthetic_ai,
            correlation_id=correlation_id,
            field=field,
            track_obj=track_obj,
            evidence_bundle=evidence_bundle,
            existing_value=existing_value,
            manual_locked=manual_locked,
            cleared_families=cleared_families,
            disabled_families=disabled_families,
            mode=mode,
        )
        val_res["flags"] = sorted(set(list(val_res.get("flags") or []) + ["deterministic_local_resolved"]))
        return val_res
    if len(distinct_vals) > 1:
        # Unambiguous value conflict across eligible evidence items -> deterministic conflict hold (0 AI calls)!
        rel_flag = f"key_relation:{camelot_relation(distinct_vals[0], distinct_vals[1])}" if field == "key" else f"{field}_conflict"
        return {
            "correlation_id": correlation_id,
            "field": field,
            "verdict": VERDICT_CONFLICT_FLAGGED,
            "normalized_value": "",
            "raw_proposed_value": "",
            "new_retrieval_present": any(it.get("evidence_origin") == "independent_new_retrieval" for _, it in vals),
            "multi_lineage_corroborated": False,
            "corroboration_grade": "conflict_detected_locally",
            "independent_corroboration": False,
            "ai_verified_durable": False,
            "auto_write_authorized": False,
            "ai_self_confidence_diagnostic_only": "DETERMINISTIC",
            "cited_evidence_ids": [it["evidence_id"] for _, it in vals],
            "cited_families": sorted({str(it["source_family"]) for _, it in vals}),
            "cited_lineages": sorted({str(it.get("source_lineage") or origin_of(it["source_family"])) for _, it in vals}),
            "unverified_search_leads": [],
            "flags": sorted({rel_flag, "deterministic_local_conflict", "requires_human_review"}),
            "reasons": [f"deterministic_eligible_evidence_conflict:{distinct_vals}"],
        }
    return None


def _rejected(
    correlation_id: str,
    field: str,
    reasons: Sequence[str],
    flags: Sequence[str],
    *,
    diagnostic_confidence: str = "UNKNOWN",
    unverified_leads: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    return {
        "correlation_id": correlation_id,
        "field": field,
        "verdict": VERDICT_REJECTED_VALIDATION,
        "normalized_value": "",
        "raw_proposed_value": "",
        "independent_corroboration": False,
        "ai_verified_durable": False,
        "auto_write_authorized": False,
        "ai_self_confidence_diagnostic_only": diagnostic_confidence,
        "cited_evidence_ids": [],
        "cited_families": [],
        "unverified_search_leads": list(unverified_leads),
        "flags": sorted(set(flags)),
        "reasons": list(reasons),
    }


def select_ai_verify_candidates(
    db: Any,
    config: Any,
    *,
    field: str = "key",
    scope: str = "all",
    limit: int = 25,
    file_ids: Optional[Sequence[str]] = None,
    missing_only: bool = False,
    conflicts_only: bool = False,
) -> Dict[str, Any]:
    """Select bounded, key-first eligible candidates using canonical Source+Vault membership.

    Holds membership conflicts, unknown membership, quarantined/stale tracks, manual locks,
    and unresolved recording identities (missing artist or title). Zero network calls, zero DB writes.
    """
    norm_scope = normalize_scope(scope)
    auth_bundle = load_authority_records(db, config, scope="all")
    auth_tracks = list(auth_bundle.get("tracks") or [])
    auth_by_id = {str(t["file_id"]): t for t in auth_tracks if t.get("file_id")}
    track_objs = {t.file_id: t for t in db.get_all_tracks(live_only=False)}

    selected_filter = {str(f).strip() for f in (file_ids or []) if str(f).strip()}
    # Check duplicate IDs in explicit input
    dup_input_ids: List[str] = []
    if file_ids:
        c = Counter(str(f).strip() for f in file_ids if str(f).strip())
        dup_input_ids = sorted(k for k, v in c.items() if v > 1)

    target_fields = ("key", "genre", "bpm") if field == "all" else (str(field).strip().lower(),)

    missing_bucket: List[Dict[str, Any]] = []
    conflict_bucket: List[Dict[str, Any]] = []
    secondary_genre_bucket: List[Dict[str, Any]] = []
    secondary_bpm_bucket: List[Dict[str, Any]] = []
    held_items: List[Dict[str, Any]] = []
    seen_pairs: Set[Tuple[str, str]] = set()

    candidate_ids = sorted(selected_filter) if selected_filter else sorted(auth_by_id.keys())

    for fid in candidate_ids:
        rec = auth_by_id.get(fid)
        t_obj = track_objs.get(fid)
        if rec is None or t_obj is None:
            held_items.append({"file_id": fid, "field": field, "hold_reason": "file_id_not_found_in_db"})
            continue

        mem = rec.get("membership") or {}
        role = str(mem.get("role") or MEMBERSHIP_UNKNOWN)
        if role == MEMBERSHIP_CONFLICT:
            held_items.append({"file_id": fid, "field": field, "hold_reason": "membership_conflict"})
            continue
        if role == MEMBERSHIP_UNKNOWN:
            held_items.append({"file_id": fid, "field": field, "hold_reason": "membership_unknown"})
            continue
        if norm_scope == MEMBERSHIP_SOURCE and role != MEMBERSHIP_SOURCE:
            continue
        if norm_scope == MEMBERSHIP_VAULT and role != MEMBERSHIP_VAULT:
            continue
        if rec.get("quarantined"):
            held_items.append({"file_id": fid, "field": field, "hold_reason": "quarantined_content"})
            continue
        if not rec.get("identity_verified"):
            held_items.append({"file_id": fid, "field": field, "hold_reason": "unresolved_or_stale_identity"})
            continue

        for fname in target_fields:
            if (fid, fname) in seen_pairs:
                continue
            seen_pairs.add((fid, fname))
            f_entry = (rec.get("fields") or {}).get(fname) or {}
            durable = f_entry.get("durable") or {}
            d_state = str(durable.get("state") or "").upper()
            if f_entry.get("manual_lock") or d_state in MANUAL_STATES:
                held_items.append({"file_id": fid, "field": fname, "hold_reason": "manual_lock_protected"})
                continue

            resolved_val = str(f_entry.get("resolved_value") or "").strip()
            durable_val = str(durable.get("value") or "").strip()
            existing_val = durable_val or resolved_val
            has_conflict = bool(f_entry.get("conflicts"))

            # Detect key acoustic-vs-embedded conflict even if no durable decision exists
            meta = getattr(t_obj, "metadata", None)
            acoustic = rec.get("acoustic") or {}
            if fname == "key" and not has_conflict:
                ek = canonical_camelot(getattr(meta, "embedded_key", "") if meta else "")
                ak = canonical_camelot(acoustic.get("key") or "")
                if ek and ak and ek != ak:
                    has_conflict = True
                elif existing_val and ak and canonical_camelot(existing_val) != ak:
                    has_conflict = True

            is_missing = not bool(existing_val)
            if missing_only and not is_missing:
                continue
            if conflicts_only and not has_conflict:
                continue
            if not selected_filter and not is_missing and not has_conflict:
                continue

            entry = {
                "file_id": fid,
                "correlation_id": make_opaque_correlation_id(fid),
                "field": fname,
                "role": role,
                "existing_value": existing_val,
                "is_missing": is_missing,
                "has_conflict": has_conflict,
                "artist": _text(getattr(meta, "artist", "") if meta else ""),
                "title": _text(getattr(meta, "title", "") if meta else ""),
            }
            if fname == "key" and has_conflict:
                conflict_bucket.append(entry)
            elif fname == "key" and is_missing:
                missing_bucket.append(entry)
            elif fname == "key":
                conflict_bucket.append(entry)  # explicit control audit
            elif fname == "genre":
                secondary_genre_bucket.append(entry)
            elif fname == "bpm":
                secondary_bpm_bucket.append(entry)

    # Apply key-first budget allocation (50% missing key, 25% key conflict, 15% genre, 10% BPM for field=='all')
    cap = max(1, int(limit))
    if field == "all":
        q_miss = max(1, int(round(cap * 0.50)))
        q_conf = max(1, int(round(cap * 0.25)))
        q_gen = max(1, int(round(cap * 0.15)))
        q_bpm = max(0, cap - q_miss - q_conf - q_gen)
        chosen = (
            missing_bucket[:q_miss]
            + conflict_bucket[:q_conf]
            + secondary_genre_bucket[:q_gen]
            + secondary_bpm_bucket[:q_bpm]
        )
        # Fill remaining headroom key-first if any bucket was shorter than quota
        if len(chosen) < cap:
            chosen_keys = {(c["file_id"], c["field"]) for c in chosen}
            for pool in (missing_bucket, conflict_bucket, secondary_genre_bucket, secondary_bpm_bucket):
                for item in pool:
                    if len(chosen) >= cap:
                        break
                    if (item["file_id"], item["field"]) not in chosen_keys:
                        chosen.append(item)
                        chosen_keys.add((item["file_id"], item["field"]))
        chosen = chosen[:cap]
    elif field == "key":
        # Key-only: prioritize missing keys first, then conflicts
        chosen = (missing_bucket + conflict_bucket)[:cap]
    elif field == "genre":
        chosen = secondary_genre_bucket[:cap]
    else:
        chosen = secondary_bpm_bucket[:cap]

    return {
        "version": AI_EVIDENCE_VERSION,
        "scope": norm_scope,
        "field": field,
        "limit": cap,
        "selected": chosen,
        "held": held_items,
        "duplicate_input_ids": dup_input_ids,
        "counts": {
            "missing_key_pool": len(missing_bucket),
            "conflict_key_pool": len(conflict_bucket),
            "secondary_genre_pool": len(secondary_genre_bucket),
            "secondary_bpm_pool": len(secondary_bpm_bucket),
            "selected_total": len(chosen),
            "held_total": len(held_items),
        },
    }
