"""Canonical acoustic evidence currency and scheduling rules (v2.1.0).

One rule is shared by the validation planner, the read-only acoustic audit, the live-write
candidate gate (`sheets_sync`), the scan stage plan and the executor's promotion step:

    a stored analysis is CURRENT only when
      * status == 'completed',
      * its content_version matches the current file version (file-content freshness), AND
      * its analyzer_version equals ACOUSTIC_ANALYZER_VERSION (algorithm freshness).

Those two freshness facts are separate and are always reported separately. A row analyzed by
v2.0.6.2/v2.0.6.3 is stale evidence even when the file itself has not changed: the DSP thresholds
and fold rules changed, so the old measurement cannot be called "current" and must not authorize a
live write.

Scheduling policy derived from that rule (bounded, no infinite same-version retries):

* missing row, stale content version, stale analyzer version -> one targeted re-analysis is eligible;
* current-version decode/permanent failure -> held, never retried automatically at the same version;
* current-version completed but still LOW/insufficient for a field -> held, not re-queued until a
  new analyzer version (or explicit operator `--force`) exists.

This module is pure: it reads no database, makes no network call and writes nothing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from .acoustic import ACOUSTIC_ANALYZER_VERSION

CURRENCY_MISSING = "missing"
CURRENCY_CURRENT = "current"
CURRENCY_STALE_CONTENT = "stale_content"
CURRENCY_STALE_ANALYZER = "stale_analyzer"
CURRENCY_FAILED = "failed"

ACTION_COMPLETE = "reuse"
ACTION_ANALYZE = "acoustic_due"
ACTION_HOLD = "held"

# v2.2.0 changed ONLY the harmonic key path (tuning correction before chroma folding). The onset
# envelope, tempo scoring, octave/fold rules and BPM promotion gates are unchanged since 2.0.7, so a
# 2.0.7 BPM measurement remains valid evidence while its key measurement does not. Storing one
# version per analysis row must not be allowed to throw away a valid BPM when the key is re-analysed.
ACOUSTIC_FIELD_MIN_VERSIONS: Dict[str, str] = {
    "bpm": "2.0.7",
    "key": "2.2.0",
}

ANALYZER_COMPATIBILITY_RULE = "field_specific_minimum_version"
ANALYZER_OVERALL_RULE = "exact_analyzer_version"


def analyzer_version_tuple(version: str) -> Tuple[int, ...]:
    """Parse a dotted analyzer version; an unparseable version supports nothing."""
    parts: List[int] = []
    for piece in str(version or "").strip().split("."):
        try:
            parts.append(int(piece))
        except (TypeError, ValueError):
            return ()
    return tuple(parts)


def analyzer_version_supports_field(version: str, field_name: str) -> bool:
    """Whether ``version`` implements the current algorithm for one field.

    An empty/unknown version is treated as not supporting any field: it cannot be proven current.
    """
    minimum = ACOUSTIC_FIELD_MIN_VERSIONS.get(str(field_name or "").strip().lower())
    if minimum is None:
        return False
    parsed = analyzer_version_tuple(version)
    if not parsed:
        return False
    return parsed >= analyzer_version_tuple(minimum)

# Executor outcome reasons (shared by the planner/reporting and the batch executor).
REASON_CURRENT_EVIDENCE = "existing_current_evidence"
REASON_CURRENT_FAILURE = "current_version_failure"
REASON_FORCED = "forced_reanalysis"


def content_version_matches(stamped: str, content_version: str) -> bool:
    """Same compatibility rule used by the executor and the audit: empty stamps are unknown, not stale."""
    stamped = (stamped or "").strip()
    content_version = (content_version or "").strip()
    return not stamped or not content_version or stamped == content_version


def analyzer_version_is_current(version: str) -> bool:
    """Exact match only. There is no implicit compatibility alias between analyzer builds."""
    return (version or "").strip() == ACOUSTIC_ANALYZER_VERSION


@dataclass(frozen=True)
class AcousticEvidence:
    """Read-only assessment of one stored acoustic analysis row."""

    present: bool = False
    status: str = ""
    analyzer_version: str = ""
    content_version: str = ""
    content_version_matches: bool = False
    analyzer_version_matches: bool = False
    currency: str = CURRENCY_MISSING
    retryable: bool = False
    reason: str = ""
    bpm_confidence: str = ""
    key_confidence: str = ""
    bpm_currency: str = CURRENCY_MISSING
    key_currency: str = CURRENCY_MISSING
    bpm_compatible: bool = False
    key_compatible: bool = False
    current_analyzer_version: str = ACOUSTIC_ANALYZER_VERSION

    @property
    def is_current(self) -> bool:
        return self.currency == CURRENCY_CURRENT

    @property
    def is_stale(self) -> bool:
        return self.currency in (CURRENCY_STALE_CONTENT, CURRENCY_STALE_ANALYZER)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "present": self.present,
            "status": self.status,
            "analyzer_version": self.analyzer_version,
            "current_analyzer_version": self.current_analyzer_version,
            "analyzer_version_matches": self.analyzer_version_matches,
            "content_version": self.content_version,
            "content_version_matches": self.content_version_matches,
            "currency": self.currency,
            "retryable": self.retryable,
            "reason": self.reason,
            "bpm_confidence": self.bpm_confidence,
            "key_confidence": self.key_confidence,
            "bpm_currency": self.bpm_currency,
            "key_currency": self.key_currency,
            "bpm_compatible": self.bpm_compatible,
            "key_compatible": self.key_compatible,
            "field_min_versions": dict(ACOUSTIC_FIELD_MIN_VERSIONS),
        }

    def field_currency(self, field_name: str) -> str:
        return self.bpm_currency if field_name == "bpm" else self.key_currency

    def field_retryable(self, field_name: str) -> bool:
        return self.field_currency(field_name) in (
            CURRENCY_MISSING,
            CURRENCY_STALE_ANALYZER,
            CURRENCY_STALE_CONTENT,
        )


def assess_acoustic_evidence(
    analysis: Optional[Mapping[str, Any]], content_version: str
) -> AcousticEvidence:
    """Assess one analysis row without inferring any value it does not contain."""
    if not analysis:
        return AcousticEvidence(reason="not_analyzed", retryable=True)
    status = str(analysis.get("status") or "").strip() or "unknown"
    analyzer = str(analysis.get("analyzer_version") or "").strip()
    stored_content = str(analysis.get("content_version") or "").strip()
    content_ok = content_version_matches(stored_content, content_version)
    analyzer_ok = analyzer_version_is_current(analyzer)
    bpm_compatible = analyzer_version_supports_field(analyzer, "bpm")
    key_compatible = analyzer_version_supports_field(analyzer, "key")

    def _field_currency(supported: bool) -> str:
        # Content freshness applies to both fields; algorithm freshness is field-specific.
        if status != "completed":
            return CURRENCY_FAILED
        if not content_ok:
            return CURRENCY_STALE_CONTENT
        if not supported:
            return CURRENCY_STALE_ANALYZER
        return CURRENCY_CURRENT

    common = {
        "present": True,
        "status": status,
        "analyzer_version": analyzer or "missing",
        "content_version": stored_content,
        "content_version_matches": content_ok,
        "analyzer_version_matches": analyzer_ok,
        "bpm_confidence": str(analysis.get("bpm_confidence") or ""),
        "key_confidence": str(analysis.get("key_confidence") or ""),
        "bpm_currency": _field_currency(bpm_compatible),
        "key_currency": _field_currency(key_compatible),
        "bpm_compatible": bpm_compatible,
        "key_compatible": key_compatible,
    }
    if status != "completed":
        # A current-version decode/permanent failure is explicit evidence. Repeating the same
        # analyzer on the same bytes is not a justified retry and is not scheduled automatically.
        return AcousticEvidence(
            **common,
            currency=CURRENCY_FAILED,
            retryable=False,
            reason=f"analysis_{status}",
        )
    if not analyzer_ok:
        return AcousticEvidence(
            **common,
            currency=CURRENCY_STALE_ANALYZER,
            retryable=True,
            reason=f"analyzer_version_stale:{analyzer or 'missing'}->{ACOUSTIC_ANALYZER_VERSION}",
        )
    if not content_ok:
        return AcousticEvidence(
            **common,
            currency=CURRENCY_STALE_CONTENT,
            retryable=True,
            reason="content_version_changed",
        )
    return AcousticEvidence(
        **common,
        currency=CURRENCY_CURRENT,
        retryable=False,
        reason="analysis_current_version",
    )


def acoustic_field_action(
    evidence: AcousticEvidence, field_resolved: bool, field_name: str = ""
) -> Tuple[str, str]:
    """Return ``(action, reason)`` for one BPM/key field.

    ``action`` is one of ``reuse`` (field already resolved by trustworthy evidence),
    ``acoustic_due`` (a bounded analysis is eligible) or ``held`` (no justified retry exists).

    When ``field_name`` is supplied the decision uses that field's compatibility, so a resolved BPM
    on 2.0.7 evidence is reusable while the key on the same row is due for targeted reanalysis.
    """
    if field_resolved:
        return ACTION_COMPLETE, "field_resolved_by_evidence"
    if field_name in ("bpm", "key"):
        currency = evidence.field_currency(field_name)
        if currency in (CURRENCY_MISSING, CURRENCY_STALE_ANALYZER, CURRENCY_STALE_CONTENT):
            if currency == CURRENCY_STALE_ANALYZER:
                return ACTION_ANALYZE, (
                    f"field_analyzer_version_stale:{field_name}:"
                    f"{evidence.analyzer_version}->{ACOUSTIC_FIELD_MIN_VERSIONS[field_name]}"
                )
            return ACTION_ANALYZE, evidence.reason or f"{field_name}_evidence_due"
        return ACTION_HOLD, f"{field_name}_evidence_{currency}_no_retry"
    if evidence.retryable:
        return ACTION_ANALYZE, evidence.reason
    if evidence.currency == CURRENCY_CURRENT:
        return ACTION_HOLD, "acoustic_evidence_insufficient_no_retry"
    return ACTION_HOLD, evidence.reason or "acoustic_evidence_unusable"


def acoustic_work_gate(evidence: AcousticEvidence, *, force: bool = False) -> Tuple[bool, str]:
    """Single executor gate derived from the canonical currency rule.

    Returns ``(eligible, reason)``. Eligible evidence is retryable (missing / stale analyzer /
    stale content). Current evidence is skipped, and a current-version failure is skipped with its
    status so a repeated analysis at the same analyzer version can never spin.
    """
    if force:
        return True, REASON_FORCED
    if evidence.retryable:
        return True, evidence.reason
    if evidence.currency == CURRENCY_CURRENT:
        return False, REASON_CURRENT_EVIDENCE
    return False, f"{REASON_CURRENT_FAILURE}:{evidence.status or 'unknown'}"


def acoustic_stage_state(evidence: AcousticEvidence) -> Tuple[str, str]:
    """Map evidence currency onto the validation stage vocabulary.

    ``pending`` means a targeted analysis may run; ``complete`` means current evidence exists;
    ``insufficient`` means current evidence exists but will not be re-run at this analyzer version.
    """
    if evidence.currency == CURRENCY_MISSING:
        return "pending", "not_analyzed"
    if evidence.currency == CURRENCY_STALE_ANALYZER:
        return "pending", evidence.reason
    if evidence.currency == CURRENCY_STALE_CONTENT:
        return "pending", "version_changed"
    if evidence.currency == CURRENCY_FAILED:
        return "insufficient", evidence.reason
    return "complete", "analysis_current_version"


def candidate_analyzer_version_is_current(
    source_metadata: Optional[Mapping[str, Any]], field_name: str = ""
) -> bool:
    """Live-write gate for a ``local_acoustic`` candidate.

    With no field, the exact current analyzer is required (the historical whole-row rule). With
    ``field_name``, that field's own minimum version applies: a 2.0.7 BPM may still be written while
    the same candidate's key must wait for 2.2.0 key reanalysis.
    """
    version = str((source_metadata or {}).get("analyzer_version") or "")
    if field_name:
        return analyzer_version_supports_field(version, field_name)
    return analyzer_version_is_current(version)


def candidate_field_compatibility(source_metadata: Optional[Mapping[str, Any]]) -> Dict[str, bool]:
    """Field-level compatibility for one stored local-acoustic candidate."""
    version = str((source_metadata or {}).get("analyzer_version") or "")
    return {
        "bpm": analyzer_version_supports_field(version, "bpm"),
        "key": analyzer_version_supports_field(version, "key"),
    }


def summarize_currencies(evidences: Sequence[AcousticEvidence]) -> Dict[str, int]:
    out: Dict[str, int] = {
        CURRENCY_CURRENT: 0,
        CURRENCY_STALE_ANALYZER: 0,
        CURRENCY_STALE_CONTENT: 0,
        CURRENCY_FAILED: 0,
        CURRENCY_MISSING: 0,
    }
    for evidence in evidences:
        out[evidence.currency] = out.get(evidence.currency, 0) + 1
    return out
