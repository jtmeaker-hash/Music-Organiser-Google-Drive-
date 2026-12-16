"""Pure, read-only display metrics for MusicVault Local v0.2.0.

This module holds *presentation* logic only. It never changes engine policy, never decides
acceptance, and never writes anything. Every quantity carries an explicit definition so the UI can
show a numerator, a denominator and a reason instead of an invented percentage.

Three groups live here:

* identity caveats -- a conservative, display-only placeholder detector for owner review. It never
  downgrades an engine decision and never rewrites a stored value.
* organisation states -- one mutually exclusive physical-placement state per track, derived from the
  canonical membership role and the canonical parent-routing eligibility.
* report history -- parsing of authorised, dated benchmark/report JSON files into comparable
  observations. No observation is invented; a missing measure stays missing.
"""
from __future__ import annotations

import json
import pathlib
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

# ------------------------------------------------------------------------------------------------
# Identity caveats (display only; engine identity/accepted values are never changed)
# ------------------------------------------------------------------------------------------------

#: Punctuation-only or explicit placeholder words. Legitimate names with punctuation inside them
#: (``A-RIZE``, ``D-Block & S-te-Fan``, ``Mr. Traxx``) are NOT matched.
PLACEHOLDER_IDENTITY_TOKENS = frozenset(
    {
        "-",
        "--",
        "---",
        "?",
        "??",
        "???",
        "_",
        "n/a",
        "n.a.",
        "na",
        "tba",
        "unknown",
        "unknown artist",
        "unknown title",
        "no artist",
        "no title",
    }
)

IDENTITY_CAVEAT_DEFINITIONS: Dict[str, str] = {
    "missing_artist": "Artist is blank in the local database. Identity is not verified by this app.",
    "missing_title": "Title is blank in the local database. Identity is not verified by this app.",
    "placeholder_artist": "Artist is a punctuation-only or explicit placeholder value (for example '-'). Review the file.",
    "placeholder_title": "Title is a punctuation-only or explicit placeholder value (for example '-'). Review the file.",
}

#: Not terminal: the engine may still attempt research for this recording.
NON_TERMINAL_RESEARCH_STATES = frozenset({"pending", "retryable_failure", "in_progress", "running"})
#: Recorded terminal research outcomes. Terminal means the attempt ended; it does not mean the
#: metadata is complete or correct.
TERMINAL_RESEARCH_STATES = frozenset({"success", "no_match", "partial"})


def normalise_identity_text(value: Any) -> str:
    """Trim surrounding whitespace/zero-width padding. Never alter inner characters."""
    return str(value or "").replace("\u200b", "").replace("\ufeff", "").strip()


def is_placeholder_identity_component(value: Any) -> bool:
    """True for blank, punctuation-only or explicit placeholder identity text."""
    text = normalise_identity_text(value)
    if not text:
        return True
    if text.lower() in PLACEHOLDER_IDENTITY_TOKENS:
        return True
    # Punctuation-only (e.g. "--?" or "***") is a placeholder. A hyphen INSIDE a name is not.
    return not any(ch.isalnum() for ch in text)


def identity_caveats(artist: Any, title: Any) -> List[Dict[str, str]]:
    """Return ordered display caveats for one track. Empty list means no identity caveat."""
    out: List[Dict[str, str]] = []
    artist_text = normalise_identity_text(artist)
    title_text = normalise_identity_text(title)
    if not artist_text:
        out.append({"code": "missing_artist", "field": "artist", "detail": IDENTITY_CAVEAT_DEFINITIONS["missing_artist"]})
    elif is_placeholder_identity_component(artist_text):
        out.append({"code": "placeholder_artist", "field": "artist", "detail": IDENTITY_CAVEAT_DEFINITIONS["placeholder_artist"]})
    if not title_text:
        out.append({"code": "missing_title", "field": "title", "detail": IDENTITY_CAVEAT_DEFINITIONS["missing_title"]})
    elif is_placeholder_identity_component(title_text):
        out.append({"code": "placeholder_title", "field": "title", "detail": IDENTITY_CAVEAT_DEFINITIONS["placeholder_title"]})
    return out


# ------------------------------------------------------------------------------------------------
# Organisation states (mutually exclusive physical placement)
# ------------------------------------------------------------------------------------------------

ORGANISATION_STATE_DEFINITIONS: Dict[str, Dict[str, str]] = {
    "membership_conflict": {
        "label": "Membership conflict",
        "definition": "The same exact Drive file ID appears in Source and Vault (or in more than one parent). Placement is not assumed.",
        "group": "unknown_placement",
    },
    "membership_unknown": {
        "label": "Membership unknown",
        "definition": "No canonical root membership row is available for this track. The physical location stays unknown.",
        "group": "unknown_placement",
    },
    "source_waiting": {
        "label": "Source (not routed yet)",
        "definition": "Physical location is the Source root. The file has not been moved into the Vault by this app.",
        "group": "physical_source",
    },
    "source_path_unknown": {
        "label": "Source, path unknown",
        "definition": "Physical location is the Source root but no scanned parent path is recorded.",
        "group": "unknown_placement",
    },
    "vault_correct_parent": {
        "label": "Vault, parent correct",
        "definition": "Physical location is the Vault and the recorded parent folder matches the canonical intended parent genre.",
        "group": "correct_parent_placement",
    },
    "vault_correct_nested": {
        "label": "Vault, parent correct (nested)",
        "definition": "Physical location is the Vault, the parent folder matches the canonical intended parent genre, and a nested subfolder is present. Subgenre is complementary and optional.",
        "group": "correct_parent_placement",
    },
    "vault_correction_ready": {
        "label": "Vault, parent correction needed (classification eligible)",
        "definition": "Vault parent folder differs from the canonical intended parent genre, and the track is classification eligible. A live Drive preflight is still required before any move.",
        "group": "correction_needed",
    },
    "vault_correction_held": {
        "label": "Vault, parent mismatch (held)",
        "definition": "Vault parent folder differs from the recorded parent genre, but the track is not classification eligible, so no correction is authorised.",
        "group": "correction_needed",
    },
    "vault_unclassified": {
        "label": "Vault, no parent genre",
        "definition": "Physical location is the Vault but no canonical parent genre has resolved. Destination is not resolved.",
        "group": "unknown_placement",
    },
    "vault_placement_unknown": {
        "label": "Vault, path unknown",
        "definition": "Physical location is the Vault but no scanned parent path is recorded, so correctness cannot be judged.",
        "group": "unknown_placement",
    },
}

ORGANISATION_HOLD_DEFINITIONS: Dict[str, str] = {
    "membership_conflict": "Exact file ID appears in Source and Vault (or several parents); placement is not assumed.",
    "membership_unknown": "No canonical membership row exists, so the physical location is unknown.",
    "missing_artist": "Artist is blank, so identity cannot be trusted for organisation.",
    "missing_title": "Title is blank, so identity cannot be trusted for organisation.",
    "placeholder_artist": "Artist is a placeholder value such as '-'. Review before organising.",
    "placeholder_title": "Title is a placeholder value such as '-'. Review before organising.",
    "destination_unresolved": "No canonical intended parent folder is resolved, so no destination exists.",
    "parent": "A canonical parent-genre routing hold is recorded for this track (see the engine reason code).",
    "field_conflict": "At least one metadata field has conflicting evidence and needs review.",
    "field_hold": "A field-level canonical hold (for example tempo conflict or provider restriction).",
}

ORGANISATION_QUANTITY_DEFINITIONS: Dict[str, str] = {
    "physical_source": "Tracks whose canonical membership role is Source (exact Drive file ID).",
    "physical_vault": "Tracks whose canonical membership role is Vault.",
    "physical_unknown": "Tracks with conflicting or unknown membership. Never counted as Source or Vault.",
    "correct_parent_placement": "Vault tracks whose recorded parent folder matches the canonical intended parent genre. Subgenre is optional and not required.",
    "correction_needed": "Vault tracks whose parent folder differs from the recorded parent genre. Split into classification-eligible and held; nothing is moved.",
    "unknown_placement": "Tracks whose physical location or folder correctness cannot be established. Never treated as correct.",
    "classification_eligible": "Tracks the canonical engine marks parent-routing eligible. This is not permission to move a file.",
    "destination_resolved": "Tracks with a non-empty canonical intended parent folder. This is not verified against live Drive folders.",
    "live_preflight_ready": "Tracks with a completed live Drive destination preflight. Unavailable in this read-only candidate: reported as null, never 0.",
    "held": "Tracks with at least one blocking hold reason (identity caveat, membership conflict/unknown, canonical parent hold, field conflict). Non-exclusive: one track can have several reasons.",
    "already_correctly_placed": "Equal to correct_parent_placement: the file needs no organisational change.",
}


def organisation_state(view: Mapping[str, Any]) -> str:
    """Derive the one mutually exclusive organisation state for a canonical track view."""
    role = str(view.get("membership_role") or "unknown")
    placement = str(view.get("observed_placement") or "")
    has_folder = bool(str(view.get("actual_folder") or ""))
    if role == "conflict":
        return "membership_conflict"
    if role == "unknown":
        return "membership_unknown"
    if role == "source":
        return "source_waiting" if has_folder else "source_path_unknown"
    if placement == "vault_correct_nested":
        # Canonical parity: folder agreement alone is never verified correctness. A correct-looking
        # Vault folder without canonical parent-routing authority is held, not marked correct.
        return "vault_correct_nested" if view.get("parent_routing_eligible_local") else "vault_placement_unknown"
    if placement == "vault_correct_parent":
        return "vault_correct_parent" if view.get("parent_routing_eligible_local") else "vault_placement_unknown"
    if placement == "vault_wrong_parent":
        return "vault_correction_ready" if view.get("parent_routing_eligible_local") else "vault_correction_held"
    if placement == "vault_unclassified_parent":
        return "vault_unclassified"
    if not has_folder and role == "vault":
        return "vault_placement_unknown"
    return "vault_placement_unknown"


def organisation_holds(view: Mapping[str, Any]) -> List[Dict[str, str]]:
    """Blocking reasons for one track, in a stable order. Non-exclusive by design."""
    holds: List[Dict[str, str]] = []
    role = str(view.get("membership_role") or "unknown")
    if role == "conflict":
        holds.append({"code": "membership_conflict", "detail": "Exact file ID appears in Source and Vault (or several parents)."})
    elif role == "unknown":
        holds.append({"code": "membership_unknown", "detail": "No canonical membership row, so placement is unknown."})
    for cav in view.get("identity_caveats") or []:
        holds.append({"code": str(cav.get("code") or "identity_caveat"), "detail": str(cav.get("detail") or "")})
    parent_hold = str(view.get("parent_routing_hold") or "")
    if parent_hold:
        holds.append(
            {
                "code": f"parent:{parent_hold}",
                "detail": str(view.get("parent_routing_hold_explanation") or parent_hold.replace("_", " ")),
            }
        )
    if not str(view.get("intended_parent_folder") or "") and role in ("vault",):
        holds.append({"code": "destination_unresolved", "detail": "No canonical intended parent folder is resolved."})
    for fname, fdata in (view.get("fields") or {}).items():
        if fdata.get("has_conflict"):
            holds.append({"code": f"field_conflict:{fname}", "detail": f"Conflicting evidence for {fname}."})
        hold = str(fdata.get("hold_reason") or "")
        if hold in ("conflict", "tempo_conflict") and not fdata.get("has_conflict"):
            holds.append({"code": f"field_hold:{fname}:{hold}", "detail": str(fdata.get("hold_explanation") or hold)})
    return holds


def organisation_hold_codes(view: Mapping[str, Any]) -> List[str]:
    return [h["code"] for h in organisation_holds(view)]


# ------------------------------------------------------------------------------------------------
# Research terminality (recorded column, display only)
# ------------------------------------------------------------------------------------------------


def research_terminality(statuses: Iterable[Any]) -> Dict[str, Any]:
    """Count recorded research statuses by terminality. Unknown is never terminal."""
    by_status: Dict[str, int] = {}
    terminal = 0
    not_terminal = 0
    unknown = 0
    for raw in statuses:
        status = str(raw or "").strip().lower()
        key = status or "(not recorded)"
        by_status[key] = by_status.get(key, 0) + 1
        if status in TERMINAL_RESEARCH_STATES:
            terminal += 1
        elif status in NON_TERMINAL_RESEARCH_STATES:
            not_terminal += 1
        else:
            unknown += 1
    return {
        "terminal_count": terminal,
        "not_terminal_count": not_terminal,
        "unknown_or_unrecorded_count": unknown,
        "by_status": by_status,
        "terminal_states": sorted(TERMINAL_RESEARCH_STATES),
        "non_terminal_states": sorted(NON_TERMINAL_RESEARCH_STATES),
        "definition": (
            "Recorded terminal outcomes (success, no_match, partial) mean the research attempt ended. "
            "They do not mean that every metadata field is resolved. Pending/retryable outcomes and "
            "unrecorded rows are counted separately and are never treated as terminal."
        ),
    }


# ------------------------------------------------------------------------------------------------
# Authorised report history (read-only, dated observations only)
# ------------------------------------------------------------------------------------------------

#: Only these filename prefixes are read. Nothing else in a report directory is opened.
ALLOWED_REPORT_PREFIXES = ("benchmark_local_app_", "progress_history_")
MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_REPORT_FILES = 40

MEASURE_DEFINITIONS: Dict[str, str] = {
    "cold_dashboard_seconds": (
        "Median wall-clock time for a first dashboard load over loopback HTTP after a server restart, "
        "including the one canonical snapshot build."
    ),
    "warm_navigation_seconds": (
        "Median wall-clock time for a repeat view/endpoint request served from the shared snapshot "
        "after the first build, without a database generation change."
    ),
}


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _candidate_blocks(doc: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """Pick dated measurement blocks: keys named ``candidate_*`` / ``baseline_*``."""
    blocks: List[Mapping[str, Any]] = []
    for key, value in doc.items():
        if not isinstance(value, Mapping):
            continue
        if key.startswith("candidate_") or key.startswith("baseline_"):
            if "app_version" in value or "cold_dashboard_median" in value:
                blocks.append(value)
    return blocks


def _warm_navigation_median(block: Mapping[str, Any]) -> Optional[float]:
    warm = block.get("warm")
    if not isinstance(warm, Mapping) or not warm:
        return None
    medians: List[float] = []
    for entry in warm.values():
        if isinstance(entry, Mapping):
            value = _as_float(entry.get("median"))
            if value is not None:
                medians.append(value)
    if not medians:
        return None
    medians.sort()
    mid = len(medians) // 2
    return medians[mid] if len(medians) % 2 else (medians[mid - 1] + medians[mid]) / 2.0


def parse_report_file(path: pathlib.Path) -> Optional[Dict[str, Any]]:
    """Parse one authorised benchmark report into dated observations, or None if unusable."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > MAX_REPORT_BYTES:
            return None
        with path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, Mapping):
        return None
    schema = str(doc.get("schema") or "")
    if not schema.startswith("musicvault-local-benchmark/"):
        return None
    capture = str(doc.get("generated_utc") or "").strip()
    if not capture:
        return None
    snapshot = doc.get("snapshot") if isinstance(doc.get("snapshot"), Mapping) else {}
    denominator = _as_float(snapshot.get("stored_tracks"))
    scope = "synthetic snapshot (all stored tracks)" if denominator else "scope not recorded"
    environment = doc.get("environment") if isinstance(doc.get("environment"), Mapping) else {}
    engine_version = str(environment.get("engine_version") or "").strip() or None
    observations: List[Dict[str, Any]] = []
    for block in _candidate_blocks(doc):
        label = str(block.get("label") or "")
        app_version = str(block.get("app_version") or "")
        for measure in MEASURE_DEFINITIONS:
            value = _as_float(block.get(measure))
            if measure == "cold_dashboard_seconds" and value is None:
                # Published reports store the median directly (``cold_dashboard_median``) and the
                # raw trial list separately. Use the recorded median only; never recompute silently.
                value = _as_float(block.get("cold_dashboard_median"))
            if measure == "warm_navigation_seconds":
                value = _warm_navigation_median(block)
            if value is None:
                continue
            observations.append(
                {
                    "measure": measure,
                    "value": round(value, 3),
                    "capture_utc": capture,
                    "label": label,
                    "app_version": app_version,
                    "engine_version": engine_version,
                    "denominator": int(denominator) if denominator else None,
                    "scope": scope,
                    "source_file": path.name,
                    "definition": MEASURE_DEFINITIONS[measure],
                }
            )
    if not observations:
        return None
    return {
        "file": path.name,
        "capture_utc": capture,
        "schema": schema,
        "denominator": int(denominator) if denominator else None,
        "scope": scope,
        "environment": {
            "cpu_arch": str(environment.get("cpu_arch") or ""),
            "python": str(environment.get("python") or ""),
            "device": str(environment.get("device") or ""),
        },
        "observations": observations,
    }


def summarise_report_history(report_dir: Optional[pathlib.Path]) -> Dict[str, Any]:
    """Read authorised report JSON files and build comparable series only.

    Two observations are comparable when they share the measure, the definition, the denominator
    and the scope. Engine or app version changes are recorded on each point and flagged, but they do
    not create a false trend. A series with a single point is a baseline, not a chart.
    """
    base: Dict[str, Any] = {
        "available": False,
        "report_dir_supplied": report_dir is not None,
        "as_of_utc": "",
        "files": [],
        "observations": [],
        "series": [],
        "discontinuities": [],
        "measure_definitions": dict(MEASURE_DEFINITIONS),
        "notes": [],
    }
    if report_dir is None:
        base["notes"].append("No report directory was supplied. History is not read.")
        return base
    directory = pathlib.Path(report_dir)
    if not directory.is_dir():
        base["notes"].append("Configured report directory does not exist. No history was read.")
        return base

    parsed: List[Dict[str, Any]] = []
    skipped: List[str] = []
    candidates = [
        entry
        for entry in sorted(directory.iterdir())
        if entry.name.endswith(".json") and entry.name.startswith(ALLOWED_REPORT_PREFIXES)
    ]
    if len(candidates) > MAX_REPORT_FILES:
        candidates = candidates[-MAX_REPORT_FILES:]
    for entry in candidates:
        name = entry.name
        doc = parse_report_file(entry)
        if doc is None:
            skipped.append(name)
            continue
        parsed.append(doc)
    if not parsed:
        base["available"] = True
        base["notes"].append("No dated MusicVault Local benchmark report was found in the report directory.")
        if skipped:
            base["notes"].append(f"Skipped unreadable or unrelated report files: {', '.join(sorted(skipped))}.")
        return base

    parsed.sort(key=lambda d: d["capture_utc"])
    observations: List[Dict[str, Any]] = []
    for doc in parsed:
        observations.extend(doc["observations"])
    observations.sort(key=lambda o: (o["measure"], o["capture_utc"]))

    series: Dict[tuple, Dict[str, Any]] = {}
    for obs in observations:
        key = (obs["measure"], obs["definition"], obs["denominator"], obs["scope"])
        bucket = series.setdefault(
            key,
            {
                "measure": obs["measure"],
                "definition": obs["definition"],
                "denominator": obs["denominator"],
                "scope": obs["scope"],
                "points": [],
            },
        )
        bucket["points"].append(
            {
                "capture_utc": obs["capture_utc"],
                "value": obs["value"],
                "label": obs["label"],
                "app_version": obs["app_version"],
                "engine_version": obs["engine_version"],
            }
        )

    series_list: List[Dict[str, Any]] = []
    discontinuities: List[Dict[str, Any]] = []
    for bucket in sorted(series.values(), key=lambda b: b["measure"]):
        points = bucket["points"]
        bucket["chartable"] = len(points) >= 2
        bucket["baseline_only"] = len(points) == 1
        bucket["engine_version_changed"] = len({p["engine_version"] for p in points}) > 1
        bucket["app_version_changed"] = len({p["app_version"] for p in points}) > 1
        if bucket["engine_version_changed"]:
            discontinuities.append(
                {
                    "measure": bucket["measure"],
                    "reason": "engine_version_changed",
                    "detail": "The engine version differs between observations; compare with caution and do not read the change as an app speed-up.",
                    "engine_versions": sorted({str(p["engine_version"]) for p in points}),
                }
            )
        series_list.append(bucket)

    for measure in MEASURE_DEFINITIONS:
        groups = [s for s in series_list if s["measure"] == measure]
        if len(groups) > 1:
            discontinuities.append(
                {
                    "measure": measure,
                    "reason": "definition_or_denominator_changed",
                    "detail": "Observations for this measure use different scopes or denominators, so they are kept in separate series.",
                    "series_count": len(groups),
                }
            )

    base.update(
        {
            "available": True,
            "as_of_utc": parsed[-1]["capture_utc"],
            "files": [
                {
                    "file": d["file"],
                    "capture_utc": d["capture_utc"],
                    "denominator": d["denominator"],
                    "scope": d["scope"],
                    "environment": d["environment"],
                }
                for d in parsed
            ],
            "observations": observations,
            "series": series_list,
            "discontinuities": discontinuities,
        }
    )
    if skipped:
        base["notes"].append(f"Skipped unreadable or unrelated report files: {', '.join(sorted(skipped))}.")
    if not any(s["chartable"] for s in series_list):
        base["notes"].append("No two comparable observations exist yet. Only a single baseline point is shown; no trend is claimed.")
    return base
