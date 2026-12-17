"""Strengthened non-acoustic metadata resolution engine for MusicVault V3.

Field state model (one shared durable contract):
  missing   - no usable non-acoustic evidence
  candidate - only LOW/advisory evidence (deferred, reviewable)
  accepted  - MEDIUM/HIGH automated evidence, single lineage
  verified  - independent corroboration or verified recording identity
  manual    - explicit user lock (dominates automation, conflicts stay visible)
  conflict  - two or more eligible independent values disagree
  held      - policy/terms/identity/tempo ambiguity blocks acceptance

No acoustic provider, analyzer or signal-analysis evidence is accepted.  Historical analysis
values that existed in a legacy database are excluded during migration and never enter active
evidence/decisions.
"""
from __future__ import annotations

import contextlib
import math
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .audit import is_excluded_family
from .schema import V3Database, add_evidence, set_field_decision
from .taxonomy import (
    SUBGENRE_PARENT,
    all_parent_genres,
    classify,
    resolve_parent,
    resolve_subgenre,
)
from .util import (
    canonical_bpm_int,
    canonical_camelot,
    canonical_json,
    effective_version_label,
    extract_version_tokens,
    match_track,
    norm,
    norm_family,
    stable_fingerprint,
    utc_iso,
    versions_compatible,
)

FIELD_STATES = ("missing", "candidate", "accepted", "verified", "manual", "conflict", "held")
FIELDS = ("bpm", "key", "genre", "subgenre")
RESOLVER_VERSION = "v3_non_acoustic_resolver_1"

# Evidence source rules.  Fields allowed to actually persist/accepted for each source family.
SOURCE_RULES: Dict[str, Dict[str, Any]] = {
    "embedded_tag": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": True, "lineage": "embedded_tag", "base_confidence": {"bpm": "MEDIUM", "key": "MEDIUM", "genre": "LOW", "subgenre": "LOW"}},
    "musicbrainz": {"permitted_fields": ("bpm", "key", "genre", "subgenre", "isrc"), "always_cleared": True, "lineage": "musicbrainz"},
    "discogs": {"permitted_fields": ("genre", "subgenre"), "always_cleared": False, "requires_terms": True, "lineage": "discogs"},
    "hdrr": {"permitted_fields": ("genre", "subgenre"), "always_cleared": True, "lineage": "hdrr"},
    "sonovault": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": False, "requires_terms": True, "lineage": "sonovault"},
    "audiometa": {"permitted_fields": ("bpm", "key"), "always_cleared": False, "requires_unverified_override": True, "lineage": "audiometa"},
    "wikidata": {"permitted_fields": ("genre", "subgenre"), "always_cleared": True, "lineage": "wikidata", "advisory_only": False},
    "legacy_import": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": True, "lineage": "legacy_import"},
    "manual": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": True, "lineage": "manual"},
    "artist_rule": {"permitted_fields": ("genre", "subgenre"), "always_cleared": True, "lineage": "artist_rule", "advisory_only": True},
    "ai_key_recovery": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": True, "lineage": "ai_key_recovery", "requires_corroboration": True},
    "openrouter_ai": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": True, "lineage": "openrouter_ai", "requires_corroboration": True},
    "getsongbpm": {"permitted_fields": ("bpm", "key"), "always_cleared": False, "lineage": "getsongbpm", "requires_terms": True},
    "songbpm": {"permitted_fields": ("bpm", "key"), "always_cleared": False, "lineage": "songbpm", "requires_terms": True},
    "serper": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": False, "lineage": "serper", "requires_serper_terms": True},
    "research": {"permitted_fields": ("bpm", "key", "genre", "subgenre"), "always_cleared": False, "lineage": "research", "requires_terms": True},
}

# Independent source lineages.  Mirrors are not counted as independent corroboration.
LINEAGE_GROUPS: Dict[str, str] = {
    "musicbrainz": "musicbrainz",
    "discogs": "discogs",
    "hdrr": "hdrr",
    "getsongbpm": "getsongbpm",
    "songbpm": "songbpm",
    "beatport": "beatport",
    "beatstats": "beatport",
    "tunebat": "tunebat",
    "songdata": "tunebat",
    "spotify": "tunebat",
    "embedded_tag": "embedded_tag",
    "embedded": "embedded_tag",
    "local_tag": "embedded_tag",
    "serper": "serper",
    "ai_key_recovery": "ai",
    "openrouter_ai": "ai",
    "legacy_import": "legacy_import",
    "wikidata": "wikidata",
    "sonovault": "sonovault",
    "audiometa": "audiometa",
}

SERPER_DISCOVERED_FAMILIES = frozenset({"tunebat", "beatport", "beatstats", "songdata", "spotify"})

GENERIC_PARENT_TAGS = frozenset({
    norm(x) for x in (
        "electronic", "edm", "dance", "music", "unknown", "other", "various", "harddance",
        "club", "all", "unclassified", "needsreview", "pending", "hard dance", "dance club",
        "dance club", "dj library", "djlibrary", "dj", "club music", "electronic dance",
    )
})


def lineage_of(family: str) -> str:
    fam = norm_family(family)
    return LINEAGE_GROUPS.get(fam, fam or "unknown")


@dataclass
class SourcePermissions:
    terms_cleared: bool = False
    serper_terms_cleared: bool = False
    cleared_families: Set[str] = field(default_factory=set)
    configured_families: Set[str] = field(default_factory=set)
    disabled_families: Set[str] = field(default_factory=set)
    unverified_terms_override: bool = False

    @classmethod
    def default(cls) -> "SourcePermissions":
        return cls()

    @classmethod
    def from_policy(
        cls,
        *,
        terms_cleared: bool = False,
        serper_terms_cleared: bool = False,
        cleared_families: Iterable[str] = (),
        disabled_families: Iterable[str] = (),
        unverified_terms_override: bool = False,
    ) -> "SourcePermissions":
        return cls(
            terms_cleared=bool(terms_cleared),
            serper_terms_cleared=bool(serper_terms_cleared),
            cleared_families={norm_family(x) for x in cleared_families if str(x or "").strip()},
            disabled_families={norm_family(x) for x in disabled_families if str(x or "").strip()},
            unverified_terms_override=bool(unverified_terms_override),
        )

    @classmethod
    def from_legacy_env(cls, env_file: Path | str) -> "SourcePermissions":
        """Read only non-secret provider policy flags from the legacy .env (migration input)."""
        path = Path(env_file).expanduser()
        data: Dict[str, str] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip("'\"")
        def _bool(key: str) -> bool:
            return str(data.get(key, "")).strip().lower() in ("1", "true", "yes", "on")
        def _list(key: str) -> List[str]:
            return [x.strip().lower().replace("-", "_").replace(" ", "_") for x in str(data.get(key, "")).split(",") if x.strip()]
        disabled = set(_list("DISABLED_RESEARCH_PROVIDERS"))
        tier = str(data.get("SONOVAULT_PLAN_TIER", "free") or "free").strip().lower()
        if tier != "paid":
            disabled.add("sonovault")
        cleared = set()
        for fam in _list("TERMS_CLEARED_PROVIDERS"):
            if fam in ("discogs", "getsongbpm", "musicbrainz", "hdrr") :
                cleared.add(fam)
            elif fam == "sonovault" and tier == "paid":
                cleared.add(fam)
            elif fam in SERPER_DISCOVERED_FAMILIES:
                cleared.add(fam)
        return cls.from_policy(
            terms_cleared=_bool("PROVIDER_TERMS_CLEARED"),
            serper_terms_cleared=_bool("SERPER_TERMS_CLEARED"),
            cleared_families=cleared,
            disabled_families=disabled,
            unverified_terms_override=_bool("ALLOW_UNVERIFIED_TERMS_OVERRIDE"),
        )

    @classmethod
    def from_config(cls, config: Any) -> "SourcePermissions":
        return cls.from_policy(
            terms_cleared=bool(getattr(config, "provider_terms_cleared", False)),
            serper_terms_cleared=bool(getattr(config, "serper_terms_cleared", False)),
            cleared_families=getattr(config, "cleared_families", set()) or set(),
            disabled_families=getattr(config, "disabled_families", set()) or set(),
            unverified_terms_override=bool(getattr(config, "unverified_terms_override", False)),
        )

    def family_state(self, family: str, field: str, source_kind: str = "", *, historical: bool = False) -> Tuple[bool, str]:
        """Check source policy.

        ``historical=True`` is used by the resolver for evidence already persisted in the
        isolated database (migrated or previously allowed).  Live-call and terms gates
        apply to fresh provider access/evidence; historical cached evidence remains visible
        for resolution while excluded families and unknown families stay blocked.
        """
        fam = norm_family(family or source_kind or "unknown")
        if is_excluded_family(family, source_kind) or "acoustic" in fam:
            return False, "excluded_signal_analysis_family"
        if not historical and fam in self.disabled_families:
            return False, "provider_disabled_by_policy"
        rule = SOURCE_RULES.get(fam)
        if rule is None:
            # Unknown provider family is never silently accepted.
            return False, "unknown_provider_family"
        if field not in rule.get("permitted_fields", ()):
            return False, f"provider_not_permitted_for_field:{field}"
        if not historical:
            if rule.get("requires_unverified_override") and not (self.terms_cleared or self.unverified_terms_override):
                return False, "provider_terms_not_cleared"
            if rule.get("requires_terms") and not (self.terms_cleared or fam in self.cleared_families):
                return False, "provider_terms_not_cleared"
            if rule.get("requires_serper_terms") and not self.serper_terms_cleared:
                return False, "provider_terms_not_cleared"
        if rule.get("advisory_only"):
            return False, "artist_rule_advisory_only"
        return True, ""


@dataclass
class ResolvedField:
    field: str
    value: str
    state: str
    confidence: str
    reason: str
    provenance: List[str]
    conflicts: List[Dict[str, Any]]
    evidence_count: int
    accepted_sources: List[Dict[str, Any]] = field(default_factory=list)
    excluded_sources: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "field": self.field,
            "value": self.value,
            "state": self.state,
            "confidence": self.confidence,
            "reason": self.reason,
            "provenance": list(self.provenance),
            "conflicts": list(self.conflicts),
            "evidence_count": self.evidence_count,
            "accepted_sources": list(self.accepted_sources),
            "excluded_sources": list(self.excluded_sources),
            "resolver_version": RESOLVER_VERSION,
        }


def _confidence_rank(value: Any) -> int:
    return {"": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}.get(str(value or "").upper(), 0)


def _max_confidence(*values: Any) -> str:
    best = ""
    for v in values:
        vv = str(v or "").upper()
        if _confidence_rank(vv) > _confidence_rank(best):
            best = vv
    return best


def _field_permitted_source(source: Mapping[str, Any], field: str) -> Tuple[bool, str]:
    family = str(source.get("source_family") or source.get("provider") or "")
    rule = SOURCE_RULES.get(norm_family(family))
    if rule and rule.get("advisory_only"):
        return False, "artist_rule_advisory_only"
    if rule and field not in rule.get("permitted_fields", ()):
        return False, f"provider_not_permitted_for_field:{field}"
    return True, ""


def _normalize_evidence_value(field: str, value: Any) -> str:
    if field == "bpm":
        iv = canonical_bpm_int(value)
        return str(iv) if iv is not None else ""
    if field == "key":
        return canonical_camelot(value)
    if field == "genre":
        res = resolve_parent(value)
        return res.get("canonical") or ""
    if field == "subgenre":
        res = resolve_subgenre(value)
        return res.get("canonical") or ""
    return str(value or "").strip()


def _embedded_bpm_compatible(raw: Any, target: int) -> bool:
    """Recognize 10ms beat-period quantized embedded tags (e.g. 153.8 ~= 155)."""
    try:
        raw_f = float(raw)
    except (TypeError, ValueError):
        return False
    if raw_f <= 0:
        return False
    period_ms = 60000.0 / raw_f
    q = round(period_ms / 10.0) * 10.0
    if q <= 0:
        return False
    lo = 60000.0 / (q + 5.0)
    hi = 60000.0 / (q - 5.0)
    return lo - 0.01 <= float(target) <= hi + 0.01


def _evidence_value_raw(row: Mapping[str, Any]) -> Any:
    raw = row.get("value_json")
    if raw is None:
        return row.get("value_text")
    try:
        import json
        return json.loads(raw)
    except Exception:
        return row.get("value_text")


def _evidence_confidence(row: Mapping[str, Any]) -> str:
    return str(row.get("confidence") or "LOW").upper()


def _evidence_family(row: Mapping[str, Any]) -> str:
    return str(row.get("source_family") or row.get("provider") or row.get("source_kind") or "")


def _is_recording_specific(row: Mapping[str, Any]) -> bool:
    scope = str(row.get("identity_scope") or "").strip().lower()
    prov = _json_or_empty(row.get("provenance_json"))
    kind = str(prov.get("genre_evidence_kind") or prov.get("evidence_kind") or scope).lower()
    verification = str(row.get("verification") or "").strip().lower()
    if "artist" in kind or "artist" in scope or "folder" in kind or "hint" in kind:
        return False
    if "identity_rejected" in scope or "identity rejected" in verification or "duration conflict" in verification:
        return False
    if scope in ("artist_derived", "folder_hint", "unknown", "recording_candidate", "identity_rejected", "song_entity"):
        return False
    return True


def _rejected_identity_row(row: Mapping[str, Any]) -> bool:
    scope = str(row.get("identity_scope") or "").strip().lower()
    verification = str(row.get("verification") or "").strip().lower()
    if "identity_rejected" in scope or "rejected" in scope:
        return True
    return any(token in verification for token in ("duration conflict", "isrc conflict", "version conflict"))


def _credible_measurement_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep measurement evidence attached to a credible recording identity.

    Rejected identities are never allowed to create BPM/key conflicts.  When
    exact-recording evidence exists, advisory/unknown rows are not allowed to
    vote.  Low-confidence rows remain only if nothing stronger is present.
    """
    kept = [r for r in rows if not _rejected_identity_row(r)]
    if not kept:
        return []
    specific = [r for r in kept if _is_recording_specific(r)]
    if specific:
        kept = specific
    if any(_confidence_rank(_evidence_confidence(r)) >= 2 for r in kept):
        kept = [r for r in kept if _confidence_rank(_evidence_confidence(r)) >= 2]
    return kept


def _identity_strength(row: Mapping[str, Any]) -> int:
    score = _confidence_rank(_evidence_confidence(row)) * 10
    verification = str(row.get("verification") or "").strip().lower()
    if "isrc supported" in verification:
        score += 8
    if "exact hdrr track-level" in verification:
        score += 5
    elif "exact title" in verification or "exact recording" in verification:
        score += 4
    if "conflict" in verification:
        score -= 8
    elif "duration supported" in verification:
        score += 1
    return score


def _preferred_specific_group(groups: Mapping[str, Sequence[Mapping[str, Any]]]) -> Tuple[str, str]:
    """Prefer a uniquely stronger recording identity, never a lexical tie-break."""
    strengths = {
        value: max(_identity_strength(item["row"]) for item in items)
        for value, items in groups.items()
    }
    ordered = sorted(strengths.items(), key=lambda item: (-item[1], item[0]))
    if len(ordered) >= 2 and ordered[0][1] >= ordered[1][1] + 4:
        preferred, top_score = ordered[0]
        others = ",".join(f"{value}({score})" for value, score in ordered[1:])
        return preferred, f"stronger_identity_evidence_preferred:{preferred}({top_score})_over:{others}"
    return "", ""


def _json_or_empty(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        import json
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_file(conn: sqlite3.Connection, file_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM files WHERE file_id=?", (file_id,)).fetchone()
    return dict(row) if row else None


def _load_evidence_rows(conn: sqlite3.Connection, file_ids: Sequence[str], *, include_stale: bool = False) -> List[Dict[str, Any]]:
    if not file_ids:
        return []
    placeholders = ",".join("?" for _ in file_ids)
    sql = f"SELECT * FROM evidence WHERE file_id IN ({placeholders})"
    if not include_stale:
        sql += " AND COALESCE(is_stale, 0)=0"
    rows = [dict(r) for r in conn.execute(sql, tuple(file_ids)).fetchall()]
    # Filter excluded families immediately; they can never contribute.
    rows = [r for r in rows if not is_excluded_family(r.get("provider"), r.get("source_family")) and not is_excluded_family(r.get("source_kind"), "")]
    return rows


def _duplicate_file_ids(conn: sqlite3.Connection, file_row: Mapping[str, Any]) -> List[str]:
    md5 = str(file_row.get("md5") or "").strip()
    if not md5:
        return []
    # Only exact-byte duplicates that share the same recording identity may pool evidence.
    rows = conn.execute(
        """SELECT f.file_id FROM files f
           JOIN file_recordings fr ON fr.file_id=f.file_id
           JOIN file_recordings fr2 ON fr2.recording_id=fr.recording_id
           WHERE f.md5=? AND f.file_id != ? AND fr2.file_id=? AND COALESCE(f.quarantined,0)=0""",
        (md5, file_row["file_id"], file_row["file_id"]),
    ).fetchall()
    return sorted({str(r[0]) for r in rows})


def _apply_source_permissions(
    rows: Sequence[Mapping[str, Any]],
    permissions: SourcePermissions,
    field: str,
    *,
    historical: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    allowed: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    for row in rows:
        family = _evidence_family(row)
        ok, reason = permissions.family_state(family, field, str(row.get("source_kind") or ""), historical=historical)
        if not ok:
            excluded.append({"family": family, "reason": reason, "value": _evidence_value_raw(row)})
            continue
        # Additional field-level rule.
        ok2, reason2 = _field_permitted_source({"source_family": family, "provider": row.get("provider")}, field)
        if not ok2:
            excluded.append({"family": family, "reason": reason2, "value": _evidence_value_raw(row)})
            continue
        allowed.append(dict(row))
    return allowed, excluded


def _independent_verified(allowed: Sequence[Dict[str, Any]], value: str, field: str) -> Tuple[bool, str, List[str]]:
    families = sorted({norm_family(_evidence_family(r)) for r in allowed})
    # Embedded tags are local evidence, not independent corroboration of a catalogue value.
    external_lineages = sorted({
        lineage_of(_evidence_family(r)) for r in allowed
        if lineage_of(_evidence_family(r)) != "embedded_tag"
    })
    if len(external_lineages) >= 2:
        return True, "independent_lineage_corroboration", families
    for row in allowed:
        if lineage_of(_evidence_family(row)) == "embedded_tag":
            continue
        verification = str(row.get("verification") or "").lower()
        if any(k in verification for k in ("isrc supported", "exact recording", "verified recording", "hdrr track level", "track_level_catalogue")):
            return True, f"verified_identity:{row.get('verification')}", families
    return False, "", families


def _merge_bpm_clusters(allowed: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    clusters: List[Dict[str, Any]] = []
    for row in allowed:
        raw = _evidence_value_raw(row)
        intval = canonical_bpm_int(raw)
        if intval is None:
            continue
        family = _evidence_family(row)
        conf = _evidence_confidence(row)
        placed = False
        for cluster in clusters:
            target = cluster["value"]
            if abs(intval - target) <= 1 and not (intval != target and conf in ("MEDIUM", "HIGH") and cluster["max_conf"] in ("MEDIUM", "HIGH")):
                cluster["rows"].append(row)
                cluster["max_conf"] = _max_confidence(cluster["max_conf"], conf)
                cluster["values"].add(intval)
                placed = True
                break
            embedded_new = family == "embedded_tag" and _embedded_bpm_compatible(raw, target)
            embedded_existing = any(
                _evidence_family(r) == "embedded_tag" and _embedded_bpm_compatible(_evidence_value_raw(r), intval)
                for r in cluster["rows"]
            )
            if embedded_new or embedded_existing:
                cluster["rows"].append(row)
                cluster["max_conf"] = _max_confidence(cluster["max_conf"], conf)
                cluster["values"].add(intval)
                if embedded_existing and not embedded_new:
                    # Prefer the non-embedded corroborated integer over the rounded embedded tag.
                    cluster["value"] = intval
                cluster["compatibility"].append(
                    {"raw": raw, "compatible_with": target} if embedded_new else
                    {"raw": next(_evidence_value_raw(r) for r in cluster["rows"] if _evidence_family(r) == "embedded_tag"), "compatible_with": intval}
                )
                placed = True
                break
        if not placed:
            clusters.append({
                "value": intval,
                "rows": [row],
                "values": {intval},
                "max_conf": conf,
                "compatibility": [],
            })
    # If one cluster is an exact 2x/0.5x relation to another and only one is corroborated:
    # prefer the corroborated value only when the other is embedded-only LOW/embedded_tag.
    merged: List[Dict[str, Any]] = []
    for cluster in clusters:
        merged_into = None
        for other in merged:
            hi, lo = max(cluster["value"], other["value"]), min(cluster["value"], other["value"])
            if lo > 0 and abs(hi / lo - 2.0) < 0.02:
                c_fams = {norm_family(_evidence_family(r)) for r in cluster["rows"]}
                o_fams = {norm_family(_evidence_family(r)) for r in other["rows"]}
                c_emb_only = c_fams <= {"embedded_tag"} and cluster["max_conf"] == "LOW"
                o_emb_only = o_fams <= {"embedded_tag"} and other["max_conf"] == "LOW"
                if c_emb_only and not o_emb_only:
                    other["compatibility"].append({"raw": cluster["value"], "compatible_with": other["value"], "relation": "half_double_embedded_only"})
                    merged_into = other
                    break
                if o_emb_only and not c_emb_only:
                    cluster["compatibility"].append({"raw": other["value"], "compatible_with": cluster["value"], "relation": "half_double_embedded_only"})
                    merged_into = cluster
                    merged.remove(other)
                    merged.append(cluster)
                    merged_into = cluster
                    break
        if merged_into is None:
            merged.append(cluster)
    return merged


def _resolve_bpm(
    allowed: Sequence[Dict[str, Any]],
    file_row: Mapping[str, Any],
    parent_genre: str = "",
    permissions: Optional[SourcePermissions] = None,
) -> Tuple[str, str, str, str, List[Dict[str, Any]], List[str]]:
    """Return (value, state, confidence, reason, conflicts, provenance)."""
    allowed = _credible_measurement_rows(list(allowed))
    valid_rows = []
    excluded_values = []
    for row in allowed:
        raw = _evidence_value_raw(row)
        intval = canonical_bpm_int(raw)
        if intval is None:
            excluded_values.append({"family": _evidence_family(row), "value": raw, "reason": "invalid_or_out_of_range_bpm"})
            continue
        valid_rows.append(row)
    if not valid_rows:
        if allowed:
            return "", "held", "", "invalid_bpm_evidence", [], []
        return "", "missing", "", "no_non_acoustic_bpm_evidence", [], []
    clusters = _merge_bpm_clusters(valid_rows)
    clusters = [c for c in clusters if c["rows"]]
    if not clusters:
        return "", "missing", "", "no_valid_bpm_cluster", [], []
    if len(clusters) > 1:
        # Material conflict: independent values disagree.  No arbitrary tie-break.
        clusters_sorted = sorted(clusters, key=lambda c: (-_confidence_rank(c["max_conf"]), -len(c["rows"]), c["value"]))
        conflicts = [
            {"value": str(c["value"]), "families": sorted({_evidence_family(r) for r in c["rows"]}), "confidence": c["max_conf"]}
            for c in clusters_sorted
        ]
        # Ambiguous half/double is explicitly named, never blindly doubled.
        values = [c["value"] for c in clusters_sorted]
        ratio_2x = any(
            lo > 0 and abs((hi / lo) - 2.0) < 0.03
            for i in range(len(values)) for j in range(i + 1, len(values))
            for hi, lo in ((max(values[i], values[j]), min(values[i], values[j])),)
        )
        reason = "tempo_conflict_half_double_ambiguity" if ratio_2x else "tempo_conflict"
        return "", "conflict", "", reason, conflicts, []
    cluster = clusters[0]
    value = int(cluster["value"])
    rows = cluster["rows"]
    families = sorted({_evidence_family(r) for r in rows})
    prov = families
    conf = cluster["max_conf"] or "MEDIUM"
    # Embedded-only evidence remains MEDIUM, never HIGH verification.
    if set(families) <= {"embedded_tag"} and conf == "HIGH":
        conf = "MEDIUM"
    verified, vreason, _ = _independent_verified(rows, str(value), "bpm")
    state = "verified" if verified else ("accepted" if _confidence_rank(conf) >= 2 else "candidate")
    reason_parts = []
    if verified:
        reason_parts.append(vreason)
    if cluster.get("compatibility"):
        reason_parts.append("embedded_quantization_compatible")
    # AI/non-independent evidence requires corroboration.
    fam_norms = {norm_family(f) for f in families}
    if fam_norms <= {"ai_key_recovery", "openrouter_ai", "serper"} and not verified:
        return str(value), "held", conf, "ai_evidence_requires_independent_corroboration", [], prov
    if conf == "LOW":
        state = "candidate"
        reason_parts.append("low_confidence_deferred")
    return str(value), state, conf, ";".join(reason_parts) or "evidence_resolved", [], prov


def _resolve_key(allowed: Sequence[Dict[str, Any]]) -> Tuple[str, str, str, str, List[Dict[str, Any]], List[str]]:
    allowed = _credible_measurement_rows(list(allowed))
    groups: Dict[str, List[Dict[str, Any]]] = {}
    with_notation: Dict[str, List[str]] = {}
    for row in allowed:
        raw = _evidence_value_raw(row)
        cam = canonical_camelot(raw)
        if not cam:
            continue
        groups.setdefault(cam, []).append(row)
        prov = _json_or_empty(row.get("provenance_json"))
        notation = str(prov.get("source_musical_notation") or raw or "")
        if notation:
            with_notation.setdefault(cam, []).append(notation)
    if not groups:
        if allowed:
            return "", "held", "", "invalid_key_evidence", [], []
        return "", "missing", "", "no_non_acoustic_key_evidence", [], []
    if len(groups) > 1:
        conflicts = [
            {"value": k, "families": sorted({_evidence_family(r) for r in rows}), "confidence": _max_confidence(*(_evidence_confidence(r) for r in rows))}
            for k, rows in sorted(groups.items())
        ]
        # Relative major/minor conflict is never guessed.
        numbers = {k[:-1] for k in groups}
        reason = "key_conflict_relative_major_minor" if len(numbers) < len(groups) else "key_conflict"
        return "", "conflict", "", reason, conflicts, []
    value, rows = next(iter(groups.items()))
    families = sorted({_evidence_family(r) for r in rows})
    conf = _max_confidence(*(_evidence_confidence(r) for r in rows)) or "MEDIUM"
    verified, vreason, _ = _independent_verified(rows, value, "key")
    fam_norms = {norm_family(f) for f in families}
    if fam_norms <= {"ai_key_recovery", "openrouter_ai", "serper"} and not verified:
        return value, "held", conf, "ai_evidence_requires_independent_corroboration", [], families
    state = "verified" if verified else ("accepted" if _confidence_rank(conf) >= 2 else "candidate")
    parts = [vreason] if verified else []
    if conf == "LOW":
        state = "candidate"
        parts.append("low_confidence_deferred")
    if with_notation.get(value):
        parts.append("source_notation:" + with_notation[value][0])
    return value, state, conf, ";".join(parts) or "evidence_resolved", [], families


def _resolve_genre(
    allowed: Sequence[Dict[str, Any]],
    *,
    subgenre_hint: str = "",
) -> Tuple[str, str, str, str, List[Dict[str, Any]], List[str]]:
    candidates: List[Dict[str, Any]] = []
    generic_seen: List[str] = []
    review_seen: List[str] = []
    for row in allowed:
        raw = _evidence_value_raw(row)
        raw_text = str(raw or "").strip()
        if not raw_text:
            continue
        if norm(raw_text) in GENERIC_PARENT_TAGS:
            generic_seen.append(raw_text)
            continue
        res = resolve_parent(raw_text)
        if res.get("canonical"):
            candidates.append({"row": row, "value": res["canonical"], "raw": raw_text})
        else:
            sub_res = resolve_subgenre(raw_text)
            if sub_res.get("canonical"):
                parent = SUBGENRE_PARENT.get(sub_res["canonical"], "")
                if parent:
                    candidates.append({"row": row, "value": parent, "raw": raw_text, "inferred_from_subgenre": sub_res["canonical"]})
            elif res.get("status") == "review" or sub_res.get("status") == "review":
                review_seen.append(str(res.get("reason") or sub_res.get("reason") or "ambiguous_label"))
    if not candidates:
        if review_seen:
            return "", "held", "", "ambiguous_parent_label_requires_review", [], []
        if generic_seen:
            return "", "held", "", "generic_broad_parent_tag_only", [], []
        return "", "missing", "", "no_non_acoustic_parent_genre_evidence", [], []
    # Recording-specific vs advisory evidence.  Advisory-only disagreement never
    # blocks a credible recording-specific value; two credible recording-specific
    # values are a genuine conflict and stay unresolved.
    specific = [c for c in candidates if _is_recording_specific(c["row"]) and _confidence_rank(_evidence_confidence(c["row"])) >= 2]
    advisory = [c for c in candidates if c not in specific]
    specific_groups: Dict[str, List[Dict[str, Any]]] = {}
    advisory_groups: Dict[str, List[Dict[str, Any]]] = {}
    for c in specific:
        specific_groups.setdefault(c["value"], []).append(c)
    for c in advisory:
        advisory_groups.setdefault(c["value"], []).append(c)
    competing_note = ""
    if len(specific_groups) > 1:
        preferred, preferred_note = _preferred_specific_group(specific_groups)
        if preferred:
            competing_note = preferred_note
            specific_groups = {preferred: specific_groups[preferred]}
        else:
            conflicts = [
                {"value": v, "families": sorted({_evidence_family(c["row"]) for c in cs}), "confidence": _max_confidence(*(_evidence_confidence(c["row"]) for c in cs))}
                for v, cs in sorted(specific_groups.items())
            ]
            # Keep the advisory competition visible in conflicts too, but the genuine
            # conflict is between recording-specific values.
            for v, cs in sorted(advisory_groups.items()):
                if v not in specific_groups:
                    conflicts.append({"value": v, "families": sorted({_evidence_family(c["row"]) for c in cs}), "confidence": "ADVISORY"})
            return "", "conflict", "", "parent_genre_conflict", conflicts, []
    if not specific_groups:
        if len(advisory_groups) > 1:
            values = ",".join(sorted(advisory_groups))
            return "", "candidate", "LOW", f"conflicting_advisory_parent_evidence:{values}", [], sorted({_evidence_family(c["row"]) for cs in advisory_groups.values() for c in cs})
        value, items = next(iter(advisory_groups.items()))
        # Advisory/artist/folder hint is not enough to accept a parent genre.
        return value, "candidate", "LOW", "advisory_parent_evidence_only", [], sorted({_evidence_family(c["row"]) for c in items})
    value, items = next(iter(specific_groups.items()))
    rows = [c["row"] for c in items]
    families = sorted({norm_family(_evidence_family(r)) for r in rows})
    conf = _max_confidence(*(_evidence_confidence(r) for r in rows)) or "MEDIUM"
    verified, vreason, _ = _independent_verified(rows, value, "genre")
    fam_norms = set(families)
    if fam_norms <= {"ai_key_recovery", "openrouter_ai", "serper"} and not verified:
        return value, "held", conf, "ai_evidence_requires_independent_corroboration", [], families
    state = "verified" if verified else ("accepted" if _confidence_rank(conf) >= 2 else "candidate")
    parts = [vreason] if verified else []
    if generic_seen and value == "Hardstyle":
        parts.append("broad_dance_club_label_re_evaluated_against_strong_hardstyle_evidence")
    advisory_other = sorted(v for v in advisory_groups if v != value)
    if advisory_other:
        parts.append("advisory_parent_disagreement_ignored:" + ",".join(advisory_other))
    if competing_note:
        parts.append(competing_note)
    if subgenre_hint:
        parts.append(f"subgenre_context:{subgenre_hint}")
    if conf == "LOW":
        state = "candidate"
        parts.append("low_confidence_deferred")
    return value, state, conf, ";".join(parts) or "evidence_resolved", [], families


def _resolve_subgenre(allowed: Sequence[Dict[str, Any]], *, parent_genre: str = "") -> Tuple[str, str, str, str, List[Dict[str, Any]], List[str]]:
    candidates: List[Dict[str, Any]] = []
    review_reasons: List[str] = []
    for row in allowed:
        raw = _evidence_value_raw(row)
        if not str(raw or "").strip():
            continue
        res = resolve_subgenre(raw)
        if res.get("canonical"):
            candidates.append({"row": row, "value": res["canonical"], "parent": res["parent"], "raw": raw})
        elif res.get("status") == "review":
            review_reasons.append(str(res.get("reason") or "ambiguous_subgenre"))
    if not candidates:
        if review_reasons:
            return "", "held", "", review_reasons[0], [], []
        return "", "missing", "", "no_non_acoustic_subgenre_evidence", [], []
    specific = [c for c in candidates if _is_recording_specific(c["row"]) and _confidence_rank(_evidence_confidence(c["row"])) >= 2]
    advisory = [c for c in candidates if c not in specific]
    specific_groups: Dict[str, List[Dict[str, Any]]] = {}
    advisory_groups: Dict[str, List[Dict[str, Any]]] = {}
    for c in specific:
        specific_groups.setdefault(c["value"], []).append(c)
    for c in advisory:
        advisory_groups.setdefault(c["value"], []).append(c)
    competing_note = ""
    if len(specific_groups) > 1:
        preferred, preferred_note = _preferred_specific_group(specific_groups)
        if preferred:
            competing_note = preferred_note
            specific_groups = {preferred: specific_groups[preferred]}
        else:
            conflicts = [
                {"value": v, "families": sorted({_evidence_family(c["row"]) for c in cs})}
                for v, cs in sorted(specific_groups.items())
            ]
            for v, cs in sorted(advisory_groups.items()):
                if v not in specific_groups:
                    conflicts.append({"value": v, "families": sorted({_evidence_family(c["row"]) for c in cs}), "confidence": "ADVISORY"})
            return "", "conflict", "", "subgenre_conflict", conflicts, []
    if specific_groups:
        value, items = next(iter(specific_groups.items()))
        # Parent mismatch is a conflict, not a silent conversion.
        if parent_genre:
            configured_parent = SUBGENRE_PARENT.get(value)
            if configured_parent and configured_parent != parent_genre:
                return "", "conflict", "", f"subgenre_parent_mismatch:{value}->{configured_parent}", [
                    {"value": value, "parent_context": parent_genre, "canonical_parent": configured_parent}
                ], []
        rows = [c["row"] for c in items]
        families = sorted({norm_family(_evidence_family(r)) for r in rows})
        conf = _max_confidence(*(_evidence_confidence(r) for r in rows)) or "MEDIUM"
        verified, vreason, _ = _independent_verified(rows, value, "subgenre")
        fam_norms = set(families)
        if fam_norms <= {"ai_key_recovery", "openrouter_ai", "serper"} and not verified:
            return value, "held", conf, "ai_evidence_requires_independent_corroboration", [], families
        state = "verified" if verified else ("accepted" if _confidence_rank(conf) >= 2 else "candidate")
        parts = [vreason] if verified else []
        advisory_other = sorted(v for v in advisory_groups if v != value)
        if advisory_other:
            parts.append("advisory_subgenre_disagreement_ignored:" + ",".join(advisory_other))
        if competing_note:
            parts.append(competing_note)
        if conf == "LOW":
            state = "candidate"
            parts.append("low_confidence_deferred")
        return value, state, conf, ";".join(parts) or "evidence_resolved", [], families
    if len(advisory_groups) > 1:
        values = ",".join(sorted(advisory_groups))
        return "", "candidate", "LOW", f"conflicting_advisory_subgenre_evidence:{values}", [], sorted({_evidence_family(c["row"]) for cs in advisory_groups.values() for c in cs})
    value, items = next(iter(advisory_groups.items()))
    return value, "candidate", "LOW", "advisory_subgenre_evidence_only", [], sorted({_evidence_family(c["row"]) for c in items})


def _manual_result(
    field: str,
    lock: Mapping[str, Any],
    evidence_rows: Sequence[Mapping[str, Any]],
    *,
    parent_genre: str = "",
) -> ResolvedField:
    raw_value = str(lock.get("value") or "").strip()
    conflicts: List[Dict[str, Any]] = []
    # Compare with evidence for visible conflict warnings, never overwrite manual authority.
    for row in evidence_rows:
        raw = _evidence_value_raw(row)
        if field == "bpm":
            ev_val = canonical_bpm_int(raw)
            lv = canonical_bpm_int(raw_value)
            if ev_val is not None and lv is not None and ev_val != lv:
                conflicts.append({"value": str(ev_val), "manual_value": raw_value, "family": _evidence_family(row), "warning": "manual_lock_conflicts_with_evidence"})
        elif field == "key":
            ev_val = canonical_camelot(raw)
            lv = canonical_camelot(raw_value)
            if ev_val and lv and ev_val != lv:
                conflicts.append({"value": ev_val, "manual_value": raw_value, "family": _evidence_family(row), "warning": "manual_lock_conflicts_with_evidence"})
        elif field == "genre":
            ev_val = resolve_parent(raw).get("canonical") or ""
            lv = resolve_parent(raw_value).get("canonical") or ""
            if ev_val and lv and ev_val != lv:
                conflicts.append({"value": ev_val, "manual_value": raw_value, "family": _evidence_family(row), "warning": "manual_lock_conflicts_with_evidence"})
        elif field == "subgenre":
            ev_val = resolve_subgenre(raw).get("canonical") or ""
            lv = resolve_subgenre(raw_value).get("canonical") or ""
            if ev_val and lv and ev_val != lv:
                conflicts.append({"value": ev_val, "manual_value": raw_value, "family": _evidence_family(row), "warning": "manual_lock_conflicts_with_evidence"})
    normalized = raw_value
    if field == "bpm":
        normalized = str(canonical_bpm_int(raw_value)) if canonical_bpm_int(raw_value) is not None else raw_value
    elif field == "key":
        normalized = canonical_camelot(raw_value) or raw_value
    elif field == "genre":
        normalized = resolve_parent(raw_value).get("canonical") or raw_value
    elif field == "subgenre":
        normalized = resolve_subgenre(raw_value).get("canonical") or raw_value
    reason = "manual_lock"
    if conflicts:
        reason = "manual_lock_with_evidence_conflict_warning"
    if field == "subgenre" and parent_genre:
        configured = SUBGENRE_PARENT.get(normalized)
        if configured and configured != parent_genre:
            reason = f"manual_lock_with_parent_mismatch:{configured}"
    return ResolvedField(
        field=field,
        value=normalized,
        state="manual",
        confidence="HIGH",
        reason=reason,
        provenance=["manual"],
        conflicts=conflicts,
        evidence_count=len(evidence_rows),
        accepted_sources=[{"source": "manual", "actor": lock.get("actor") or "user", "note": lock.get("note") or ""}],
    )


def resolve_file(
    conn: sqlite3.Connection,
    file_id: str,
    *,
    permissions: Optional[SourcePermissions] = None,
    persist: bool = True,
    include_duplicates: bool = True,
    actor: str = "resolver",
    updated_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve every metadata field for one exact file ID under the shared decision contract."""
    permissions = permissions or SourcePermissions.default()
    file_row = _load_file(conn, file_id)
    if not file_row:
        raise KeyError(f"Unknown V3 file_id: {file_id}")
    dup_ids = _duplicate_file_ids(conn, file_row) if include_duplicates else []
    evidence_rows = _load_evidence_rows(conn, [file_id], include_stale=True)
    if dup_ids:
        evidence_rows += [
            {**r, "provenance_json": canonical_json({**_json_or_empty(r.get("provenance_json")), "shared_from_exact_duplicate": True})}
            for r in _load_evidence_rows(conn, dup_ids, include_stale=True)
        ]
    # Keep content-version matching evidence only (empty version means unknown/content independent).
    file_ver = str(file_row.get("content_version") or "")
    filtered_evidence: List[Dict[str, Any]] = []
    for r in evidence_rows:
        if int(r.get("is_stale") or 0):
            continue
        ev_ver = str(r.get("content_version") or "")
        if ev_ver and file_ver and ev_ver != file_ver:
            continue
        filtered_evidence.append(r)

    locks = {
        str(r["field_name"]): dict(r)
        for r in conn.execute("SELECT * FROM manual_locks WHERE file_id=?", (file_id,)).fetchall()
    }
    try:
        rejections = {
            str(r["field_name"]): dict(r)
            for r in conn.execute("SELECT * FROM manual_rejections WHERE file_id=?", (file_id,)).fetchall()
        }
    except sqlite3.OperationalError:
        rejections = {}
    results: Dict[str, ResolvedField] = {}
    existing_decisions = {
        str(r["field_name"]): dict(r)
        for r in conn.execute("SELECT * FROM field_decisions WHERE file_id=?", (file_id,)).fetchall()
    }

    def resolve_field(field_name: str, parent_context: str = "") -> ResolvedField:
        field_evidence = [r for r in filtered_evidence if str(r.get("field_name")) == field_name]
        if field_name in locks:
            return _manual_result(field_name, locks[field_name], field_evidence, parent_genre=parent_context)
        allowed_rows, excluded_rows = _apply_source_permissions(field_evidence, permissions, field_name, historical=True)
        if field_name == "bpm":
            value, state, conf, reason, conflicts, prov = _resolve_bpm(allowed_rows, file_row, parent_context, permissions)
        elif field_name == "key":
            value, state, conf, reason, conflicts, prov = _resolve_key(allowed_rows)
        elif field_name == "genre":
            value, state, conf, reason, conflicts, prov = _resolve_genre(allowed_rows)
        elif field_name == "subgenre":
            value, state, conf, reason, conflicts, prov = _resolve_subgenre(allowed_rows, parent_genre=parent_context)
        else:
            raise ValueError(f"Unsupported field: {field_name}")
        if not allowed_rows and excluded_rows:
            reasons = sorted({e["reason"] for e in excluded_rows})
            top = "provider_terms_not_cleared" if "provider_terms_not_cleared" in reasons else reasons[0]
            return ResolvedField(
                field=field_name, value="", state="held", confidence="", reason=top,
                provenance=[], conflicts=[], evidence_count=len(field_evidence),
                excluded_sources=excluded_rows,
            )
        return ResolvedField(
            field=field_name, value=value, state=state, confidence=conf, reason=reason,
            provenance=prov, conflicts=conflicts, evidence_count=len(field_evidence),
            excluded_sources=excluded_rows,
        )

    # Resolve parent genre first, then subgenre with parent context, then BPM and key.
    genre_res = resolve_field("genre")
    results["genre"] = genre_res
    sub_res = resolve_field("subgenre", parent_context=genre_res.value if genre_res.value else "")
    results["subgenre"] = sub_res
    results["bpm"] = resolve_field("bpm", parent_context=genre_res.value if genre_res.value else "")
    results["key"] = resolve_field("key")

    # A verified existing decision must not be silently erased by a missing resolver result.
    for field_name, res in list(results.items()):
        if res.state == "missing":
            prior = existing_decisions.get(field_name)
            if prior and str(prior.get("value") or "").strip() and str(prior.get("state") or "") in ("verified", "manual"):
                res.value = str(prior["value"])
                res.state = str(prior["state"])
                res.confidence = str(prior.get("confidence") or "HIGH")
                res.reason = "preserved_existing_verified_no_evidence"
                res.provenance = ["existing_verified"]
        # Explicit manual lock dominates regardless of prior decision state.
        if field_name in locks:
            results[field_name] = _manual_result(
                field_name, locks[field_name],
                [r for r in filtered_evidence if str(r.get("field_name")) == field_name],
                parent_genre=genre_res.value if field_name == "subgenre" else "",
            )
        elif field_name in rejections:
            rej = rejections[field_name]
            results[field_name] = ResolvedField(
                field=field_name, value="", state="held", confidence="",
                reason=str(rej.get("reason") or "manual_rejected"), provenance=["manual_rejection"],
                conflicts=[], evidence_count=len(filtered_evidence),
            )

    changes: List[Dict[str, Any]] = []
    if persist:
        now = updated_utc or utc_iso()
        for field_name in FIELDS:
            res = results[field_name]
            change = set_field_decision(
                conn, file_id, field_name, res.value, res.state, res.confidence, res.reason, res.provenance,
                actor=actor, updated_utc=now,
            )
            if change.get("changed"):
                changes.append({"field": field_name, **change})
            # Persist conflicts visibly (deduplicated unresolved per file/field/value set).
            if res.state == "conflict" or res.conflicts:
                for conflict in res.conflicts:
                    existing_conf = conn.execute(
                        """SELECT conflict_id FROM metadata_conflicts
                           WHERE file_id=? AND field_name=? AND incoming_value=? AND resolved=0""",
                        (file_id, field_name, str(conflict.get("value") or conflict.get("manual_value") or "")),
                    ).fetchone()
                    if not existing_conf:
                        conn.execute(
                            """INSERT INTO metadata_conflicts(file_id, field_name, existing_value, incoming_value,
                               existing_source, incoming_source, version, created_utc, resolved)
                               VALUES (?,?,?,?,?,?,1,?,0)""",
                            (
                                file_id, field_name, str(res.value or ""), str(conflict.get("value") or conflict.get("manual_value") or ""),
                                ",".join(res.provenance or ["resolver"]), str(conflict.get("family") or conflict.get("families") or "evidence"),
                                now,
                            ),
                        )
    return {
        "file_id": file_id,
        "resolver_version": RESOLVER_VERSION,
        "fields": {f: results[f].to_dict() for f in FIELDS},
        "changes": changes,
        "duplicate_file_ids": dup_ids,
        "locked_fields": sorted(locks.keys()),
    }


def resolve_library(
    db: V3Database,
    *,
    permissions: Optional[SourcePermissions] = None,
    file_ids: Optional[Sequence[str]] = None,
    limit: int = 0,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """Resolve every file (or exact IDs) offline and persist durable field decisions."""
    permissions = permissions or SourcePermissions.default()
    with db.reader() as rcon:
        if file_ids:
            ids = sorted({str(f) for f in file_ids if str(f).strip()})
        else:
            ids = [str(r[0]) for r in rcon.execute("SELECT file_id FROM files ORDER BY file_id").fetchall()]
    if limit and limit > 0:
        ids = ids[:limit]
    state_counts: Dict[str, Dict[str, int]] = {f: {s: 0 for s in FIELD_STATES} for f in FIELDS}
    reasons: Dict[str, Dict[str, int]] = {f: {} for f in FIELDS}
    changed_fields = 0
    files_with_changes = 0
    errors: List[Dict[str, str]] = []
    total = len(ids)
    with db.writer() as conn:
        for index, fid in enumerate(ids, 1):
            try:
                result = resolve_file(conn, fid, permissions=permissions, persist=True)
                if result["changes"]:
                    changed_fields += len(result["changes"])
                    files_with_changes += 1
                for field_name in FIELDS:
                    res = result["fields"][field_name]
                    state_counts[field_name][res["state"]] = state_counts[field_name].get(res["state"], 0) + 1
                    reasons[field_name][res["reason"]] = reasons[field_name].get(res["reason"], 0) + 1
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                errors.append({"file_id": fid, "error": f"{type(exc).__name__}: {exc}"})
            if progress_cb and (index == total or index % 25 == 0):
                progress_cb(index, total, fid)
    return {
        "resolver_version": RESOLVER_VERSION,
        "selected": total,
        "processed": total - len(errors),
        "errors": errors,
        "changed_fields": changed_fields,
        "files_with_changes": files_with_changes,
        "state_counts": state_counts,
        "reason_counts": reasons,
        "completed_utc": utc_iso(),
    }


# ---------------------------------------------------------------------------
# Direct search-style workflow (extraction/query assistance, never an oracle)
# ---------------------------------------------------------------------------


@dataclass
class SearchResult:
    provider: str
    source_family: str
    source_url: str = ""
    source_reference: str = ""
    artist: str = ""
    title: str = ""
    version: str = ""
    isrc: str = ""
    duration: Optional[float] = None
    bpm: Optional[Any] = None
    key: Optional[Any] = None
    genres: List[str] = field(default_factory=list)
    subgenres: List[str] = field(default_factory=list)
    confidence: str = "MEDIUM"
    verification: str = ""
    license_code: str = ""
    source_version: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


class SearchProvider:
    name = "base"
    requires_network = False
    required_secret = ""

    def available(self, config: Any = None) -> Tuple[bool, str]:
        return True, ""

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        raise NotImplementedError

    def cache_allowed(self, config: Any = None) -> bool:
        return True


class StaticSearchProvider(SearchProvider):
    """Offline deterministic provider used by tests and cache replay."""

    def __init__(self, name: str, results: Sequence[SearchResult], *, requires_network: bool = False, available_reason: str = "ok", cache_ok: bool = True):
        self.name = name
        self._results = list(results)
        self.requires_network = requires_network
        self._available_reason = available_reason
        self._cache_ok = cache_ok

    def available(self, config: Any = None) -> Tuple[bool, str]:
        if self._available_reason == "ok":
            return True, ""
        return False, self._available_reason

    def search_exact(self, artist: str, title: str, version: str = "", isrc: str = "", *, allow_network: bool = False) -> List[SearchResult]:
        if self.requires_network and not allow_network:
            return []
        return list(self._results)

    def cache_allowed(self, config: Any = None) -> bool:
        return self._cache_ok


def _extract_search_evidence_legacy_unused(
    conn: sqlite3.Connection,
    file_row: Mapping[str, Any],
    result: SearchResult,
    permissions: SourcePermissions,
    config: Any = None,
) -> Dict[str, Any]:
    """Verify recording identity and persist permitted evidence. Returns disposition record."""
    family = result.source_family or result.provider
    query_artist = str(file_row.get("embedded_artist") or "")
    query_title = str(file_row.get("embedded_title") or "")
    query_version = str(file_row.get("embedded_version") or "")
    # Determine identity verification. Duration is supporting evidence only, never a sole join key.
    title_artist_match = bool(query_artist and query_title and match_track(query_artist, query_title, result.title or query_title, [result.artist or query_artist]))
    version_compatible = versions_compatible(query_title or query_version, result.title or query_title)
    isrc_match = bool(
        str(file_row.get("embedded_isrc") or "").strip()
        and result.isrc
        and str(file_row.get("embedded_isrc")).strip().upper() == str(result.isrc).strip().upper()
    )
    duration_note = ""
    if file_row.get("duration") and result.duration:
        delta = abs(float(file_row["duration"]) - float(result.duration))
        duration_note = "duration_corroborates" if delta <= max(3.0, float(file_row["duration"]) * 0.02) else "duration_mismatch_supporting_only"
    if not title_artist_match and not isrc_match:
        return {"status": "held", "reason": "identity_mismatch", "provider": result.provider, "source_url": result.source_url}
    if not version_compatible:
        return {"status": "held", "reason": "version_conflict", "provider": result.provider, "source_url": result.source_url}
    verification = "ISRC supported" if isrc_match else ("Exact title/artist match" if title_artist_match else "Text only")
    if duration_note == "duration_corroborates":
        verification = verification + "; duration supported"
    identity_scope = "recording_exact" if (isrc_match or title_artist_match) else "unknown"
    allowed_any = False
    persisted_fields: List[str] = []
    blocked: List[Dict[str, str]] = []
    fields_to_add: List[Tuple[str, Any]] = []
    if result.bpm is not None:
        fields_to_add.append(("bpm", result.bpm))
    if result.key:
        fields_to_add.append(("key", result.key))
    for g in result.genres or []:
        fields_to_add.append(("genre", g))
    for s in result.subgenres or []:
        fields_to_add.append(("subgenre", s))
    now = utc_iso()
    for field_name, value in fields_to_add:
        ok, reason = permissions.family_state(family, field_name, "research")
        if not ok:
            blocked.append({"field": field_name, "reason": reason})
            continue
        normalized = _normalize_evidence_value(field_name, value)
        if not normalized:
            blocked.append({"field": field_name, "reason": "invalid_field_value"})
            continue
        provenance = {
            "search_query": {"artist": query_artist, "title": query_title, "version": query_version},
            "match_scope": "exact_version" if version_compatible else "broad",
            "identity_verification": verification,
            "duration_note": duration_note,
            "source_musical_notation": str(value) if field_name == "key" else "",
            "extracted_by": "direct_search_workflow",
        }
        add_evidence(
            conn, file_id=str(file_row["file_id"]), field_name=field_name, value=value,
            source_kind="research", provider=result.provider, source_family=family,
            source_reference=result.source_reference, source_url=result.source_url,
            source_version=result.source_version or RESOLVER_VERSION,
            license_code=result.license_code, identity_scope=identity_scope,
            verification=verification, confidence=result.confidence,
            provenance=provenance, observed_utc=now,
            content_version=str(file_row.get("content_version") or ""),
        )
        allowed_any = True
        persisted_fields.append(field_name)
    status = "accepted" if allowed_any else ("held" if blocked else "no_fields")
    return {
        "status": status,
        "provider": result.provider,
        "source_family": family,
        "source_url": result.source_url,
        "verification": verification,
        "duration_note": duration_note,
        "persisted_fields": sorted(set(persisted_fields)),
        "blocked_fields": blocked,
    }


def _extract_search_evidence(
    conn: sqlite3.Connection,
    file_row: Mapping[str, Any],
    result: SearchResult,
    permissions: SourcePermissions,
    config: Any = None,
) -> Dict[str, Any]:
    from .research_engine import extract_search_evidence
    return extract_search_evidence(conn, file_row, result, permissions, config=config)


def direct_search_research(
    db: V3Database,
    file_id: str,
    providers: Sequence[SearchProvider],
    **kwargs: Any,
) -> Dict[str, Any]:
    from .research_engine import direct_search_research as _impl
    return _impl(db, file_id, providers, **kwargs)


def _direct_search_research_legacy_unused(
    db: V3Database,
    file_id: str,
    providers: Sequence[SearchProvider],
    *,
    permissions: Optional[SourcePermissions] = None,
    allow_network: bool = False,
    dry_run: bool = True,
    config: Any = None,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """Exact-version search workflow for one exact file ID.

    Logs exact match scope, terms restriction, unavailable credentials, rate-limit/backoff/retry,
    cache use and terminal reason.  Never fabricates citations or values.
    """
    permissions = permissions or SourcePermissions.default()
    terminal_reasons: List[str] = []
    attempts: List[Dict[str, Any]] = []
    dispositions: List[Dict[str, Any]] = []
    with db.writer() as conn:
        file_row = _load_file(conn, file_id)
        if not file_row:
            return {"file_id": file_id, "status": "held", "terminal_reason": "unknown_file_id", "attempts": []}
        query = {
            "artist": str(file_row.get("embedded_artist") or ""),
            "title": str(file_row.get("embedded_title") or ""),
            "version": str(file_row.get("embedded_version") or ""),
            "isrc": str(file_row.get("embedded_isrc") or ""),
        }
        if not query["artist"] or not query["title"]:
            return {"file_id": file_id, "status": "held", "terminal_reason": "missing_identity_for_exact_query", "attempts": []}
        for provider in providers:
            avail, why = provider.available(config)
            if not avail:
                attempts.append({"provider": provider.name, "status": "unavailable", "terminal_reason": why})
                terminal_reasons.append(f"{provider.name}:{why}")
                continue
            if provider.requires_network and not allow_network:
                attempts.append({"provider": provider.name, "status": "skipped_offline", "terminal_reason": "network_not_enabled"})
                terminal_reasons.append(f"{provider.name}:network_not_enabled")
                continue
            cache_key = stable_fingerprint("direct_search", provider.name, query)
            cached = None
            if provider.cache_allowed(config):
                row = conn.execute(
                    "SELECT response_json, created_utc FROM provider_cache WHERE provider=? AND cache_key=?",
                    (provider.name, cache_key),
                ).fetchone()
                if row:
                    cached = row["response_json"]
            if cached:
                import json
                try:
                    raw_results = json.loads(cached)
                    results = [SearchResult(**r) for r in raw_results]
                    cache_hit = True
                except Exception:
                    results = []
                    cache_hit = False
            else:
                attempts_for_provider = 0
                results = []
                error = ""
                for retry in range(max_retries + 1):
                    attempts_for_provider += 1
                    try:
                        results = provider.search_exact(
                            query["artist"], query["title"], query["version"], query["isrc"],
                            allow_network=allow_network,
                        )
                        error = ""
                        break
                    except Exception as exc:  # noqa: BLE001
                        error = f"{type(exc).__name__}:{exc}"
                        if "rate" in error.lower() or "429" in error:
                            error = "rate_limited"
                        if "timeout" in error.lower():
                            error = "timeout"
                cache_hit = False
                attempts.append({"provider": provider.name, "status": "ok" if not error else "error", "retries": attempts_for_provider - 1, "error": error})
                if error:
                    terminal_reasons.append(f"{provider.name}:{error}")
                    continue
                if provider.cache_allowed(config) and not dry_run:
                    import json
                    conn.execute(
                        """INSERT OR REPLACE INTO provider_cache(provider, cache_key, response_json, created_utc, ttl_seconds)
                           VALUES (?,?,?,?,86400)""",
                        (provider.name, cache_key, json.dumps([r.__dict__ for r in results], default=str), utc_iso()),
                    )
            # Filter to exact version/edition matches before accepting.
            scope = "exact_version"
            q_base, q_ver_tokens, q_remix = extract_version_tokens(query["title"])
            for result in results:
                r_title = result.title or query["title"]
                r_base, r_ver_tokens, r_remix = extract_version_tokens(r_title)
                if not versions_compatible(query["title"], r_title) or r_base != q_base or r_ver_tokens != q_ver_tokens or r_remix != q_remix:
                    dispositions.append({"provider": result.provider, "status": "held", "reason": "version_conflict", "source_url": result.source_url, "query_scope": scope})
                    continue
                if dry_run:
                    dispositions.append({"provider": result.provider, "status": "dry_run", "source_url": result.source_url, "query_scope": scope, "cache_hit": cache_hit})
                    continue
                disp = _extract_search_evidence(conn, file_row, result, permissions, config)
                disp["cache_hit"] = cache_hit
                dispositions.append(disp)
        if not dry_run and any(d.get("status") == "accepted" for d in dispositions):
            resolved = resolve_file(conn, file_id, permissions=permissions, persist=True, actor="direct_search")
            final = resolved["fields"]
            status = "resolved" if any(final[f]["state"] in ("accepted", "verified") for f in FIELDS) else "held"
            terminal = "resolved_with_evidence" if status == "resolved" else "evidence_recorded_no_accepted_field"
        elif dispositions:
            status = "held"
            terminal = "; ".join(sorted({str(d.get("reason") or d.get("status")) for d in dispositions if d.get("reason") or d.get("status")})) or "no_eligible_evidence"
        else:
            status = "held"
            terminal = "; ".join(terminal_reasons) or "no_match_from_configured_providers"
        return {
            "file_id": file_id,
            "resolver_version": RESOLVER_VERSION,
            "query": query,
            "exact_match_scope": {"require_title_artist": True, "require_version": True, "duration_role": "supporting_only"},
            "attempts": attempts,
            "dispositions": dispositions,
            "status": status,
            "terminal_reason": terminal,
            "dry_run": bool(dry_run),
            "completed_utc": utc_iso(),
        }
