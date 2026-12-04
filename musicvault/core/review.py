"""Offline, labelled review export and scoring for user validation (v2.1.4 P1).

Nothing here is accuracy by itself. The export writes what the engine predicted plus blank
``user_confirmed_*`` columns; a person fills those in from their own listening/classification, and
``score_review_rows`` reports coverage, abstentions and errors stratified by how the prediction was
made. Blank labels are never imputed, and fixture guesses are never used as ground truth.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ..cli.formatting import sanitize_csv_cell
from .matcher import extract_version_tokens
from .genre import SUBGENRE_PARENT, canonical_genre, canonical_subgenre

REVIEW_COLUMNS = [
    "file_id",
    "name",
    "edition",
    "predicted_parent_genre",
    "predicted_subgenre",
    "subgenre_confidence",
    "identity_provenance",
    "genre_provenance",
    "source_family",
    "source_url",
    "review_state",
    "user_confirmed_subgenre",
    "user_confirmed_parent_genre",
    "user_notes",
]

STRATUM_EXACT_ARTIST = "exact_track_artist_derived"
STRATUM_EXACT_RECORDING = "exact_track_recording_specific"
STRATUM_OTHER = "artist_only_or_other"
STRATA = (STRATUM_EXACT_ARTIST, STRATUM_EXACT_RECORDING, STRATUM_OTHER)


def _edition(title: str) -> str:
    if not title:
        return ""
    _base, tokens, remixer = extract_version_tokens(title)
    if remixer or "remix" in tokens:
        return f"remix ({remixer})" if remixer else "remix"
    named = sorted(t.split(":", 1)[1] for t in tokens if t.startswith("edit:"))
    if named:
        return "edit (" + " / ".join(named) + ")"
    for token, label in (
        ("radioedit", "edit"),
        ("extendedmix", "extended"),
        ("originalmix", "original"),
    ):
        if token in tokens:
            return label
    other = sorted(tokens - {"originalmix"})
    return " / ".join(other) or "original"


def _subgenre_source(record: Dict[str, Any], predicted_subgenre: str) -> Dict[str, Any]:
    """Pick the accepted evidence row that actually produced the subgenre prediction."""
    used = record.get("evidence_used") or []
    for row in used:
        if predicted_subgenre and row.get("contributed_subgenre") == predicted_subgenre:
            return row
    for row in used:
        if predicted_subgenre and predicted_subgenre in (row.get("normalized_subgenres") or []):
            return row
    policy = record.get("hdrr_subgenre_policy") or {}
    if policy.get("selected") or policy.get("eligible"):
        return {
            "source_family": "hdrr",
            "url": policy.get("source_url") or "",
            "genre_provenance": policy.get("provenance") or "",
            "identity_provenance": policy.get("identity_provenance") or "",
        }
    return {}


def build_review_rows(records: Iterable[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Turn validation records into blank-label review rows (stable Drive ID join key)."""
    rows: List[Dict[str, str]] = []
    for record in records:
        fields = record.get("fields") or {}
        genre = fields.get("genre") or {}
        subgenre = fields.get("subgenre") or {}
        predicted_parent = str(genre.get("value") or "")
        predicted_sub = str(subgenre.get("value") or "")
        source = _subgenre_source(record, predicted_sub)
        policy = record.get("hdrr_subgenre_policy") or {}
        identity_provenance = str(
            source.get("identity_provenance")
            or policy.get("identity_provenance")
            or ("exact_track_page" if record.get("evidence_used") else "no_accepted_evidence")
        )
        genre_provenance = str(
            policy.get("provenance") or source.get("genre_provenance") or ""
        )
        rows.append(
            {
                "file_id": str(record.get("file_id") or ""),
                "name": str(record.get("name") or ""),
                "edition": _edition(str(record.get("name") or "")),
                "predicted_parent_genre": predicted_parent,
                "predicted_subgenre": predicted_sub,
                "subgenre_confidence": str(subgenre.get("confidence") or ""),
                "identity_provenance": identity_provenance,
                "genre_provenance": genre_provenance,
                "source_family": str(source.get("source_family") or policy.get("provenance") or ""),
                "source_url": str(source.get("url") or policy.get("source_url") or ""),
                "review_state": "pending_user_review",
                "user_confirmed_subgenre": "",
                "user_confirmed_parent_genre": "",
                "user_notes": "",
            }
        )
    return rows


def write_review_csv(path: Path, rows: Iterable[Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: sanitize_csv_cell(row.get(key, "")) for key in REVIEW_COLUMNS})


def _stratum(identity_provenance: str, genre_provenance: str) -> str:
    if identity_provenance == "exact_track_page":
        if genre_provenance == "recording_specific":
            return STRATUM_EXACT_RECORDING
        if genre_provenance in ("artist_derived", "artist_derived_provenance_hint_only"):
            return STRATUM_EXACT_ARTIST
    return STRATUM_OTHER


def read_review_rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def score_review_rows(rows: Iterable[Dict[str, str]]) -> Dict[str, Any]:
    """Score user-confirmed labels against predictions, stratifying how each was predicted.

    Exact subgenre agreement and parent-level agreement are reported separately. Rows whose
    ``user_confirmed_*`` cells are blank are *unlabelled* (coverage), never counted as correct.
    """
    totals = {
        "rows": 0,
        "labelled": 0,
        "exact_correct": 0,
        "exact_errors": 0,
        "parent_correct": 0,
        "parent_errors": 0,
        "abstentions": 0,
        "unknown_user_labels": 0,
    }
    by_stratum: Dict[str, Dict[str, int]] = {name: dict(totals) for name in STRATA}
    duplicates: List[str] = []
    seen: set = set()

    for row in rows:
        file_id = str(row.get("file_id") or "").strip()
        if file_id and file_id in seen:
            duplicates.append(file_id)
        seen.add(file_id)
        stratum = _stratum(
            str(row.get("identity_provenance") or "").strip(),
            str(row.get("genre_provenance") or "").strip(),
        )
        buckets = (totals, by_stratum[stratum])
        for bucket in buckets:
            bucket["rows"] += 1

        raw_user_sub = str(row.get("user_confirmed_subgenre") or "").strip()
        raw_user_parent = str(row.get("user_confirmed_parent_genre") or "").strip()
        if not raw_user_sub and not raw_user_parent:
            continue
        user_sub = canonical_subgenre(raw_user_sub) if raw_user_sub else ""
        user_parent = canonical_genre(raw_user_parent) if raw_user_parent else ""
        if user_sub and not user_parent:
            user_parent = SUBGENRE_PARENT.get(user_sub, "")
        if not user_sub and not user_parent:
            for bucket in buckets:
                bucket["labelled"] += 1
                bucket["unknown_user_labels"] += 1
            continue

        predicted_sub = canonical_subgenre(str(row.get("predicted_subgenre") or ""))
        predicted_parent = canonical_genre(str(row.get("predicted_parent_genre") or ""))

        for bucket in buckets:
            bucket["labelled"] += 1

        if not predicted_sub:
            for bucket in buckets:
                bucket["abstentions"] += 1
        elif user_sub:
            for bucket in buckets:
                if predicted_sub == user_sub:
                    bucket["exact_correct"] += 1
                else:
                    bucket["exact_errors"] += 1

        if predicted_parent and user_parent:
            for bucket in buckets:
                if predicted_parent == user_parent:
                    bucket["parent_correct"] += 1
                else:
                    bucket["parent_errors"] += 1

    def ratios(bucket: Dict[str, int]) -> Dict[str, Any]:
        labelled = bucket["labelled"]
        return {
            **bucket,
            "coverage": round(labelled / bucket["rows"], 4) if bucket["rows"] else 0.0,
            "exact_accuracy": (
                round(bucket["exact_correct"] / (bucket["exact_correct"] + bucket["exact_errors"]), 4)
                if (bucket["exact_correct"] + bucket["exact_errors"])
                else None
            ),
            "parent_accuracy": (
                round(
                    bucket["parent_correct"] / (bucket["parent_correct"] + bucket["parent_errors"]),
                    4,
                )
                if (bucket["parent_correct"] + bucket["parent_errors"])
                else None
            ),
        }

    return {
        "rows": totals["rows"],
        "labelled_rows": totals["labelled"],
        "unlabelled_rows": totals["rows"] - totals["labelled"],
        "coverage": round(totals["labelled"] / totals["rows"], 4) if totals["rows"] else 0.0,
        "overall": ratios(totals),
        "by_stratum": {name: ratios(bucket) for name, bucket in by_stratum.items()},
        "duplicate_file_ids": sorted(set(duplicates)),
        "limitations": [
            "Agreement is only as independent as the person filling the user_confirmed_* columns.",
            "Blank labels are unlabelled coverage, never treated as correct.",
            "This is not a production accuracy measurement and does not tune any threshold.",
        ],
    }
