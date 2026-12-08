"""v2.2.2 P1: HDRR structured provenance and manual-authority protection.

These tests are offline. They prove that an HDRR value is never accompanied by an empty
provenance array, that artist-derived and recording-level HDRR evidence stay distinct, and that an
automatic HDRR suggestion can never replace an explicitly user-confirmed subgenre.
"""
from __future__ import annotations

import pytest

from musicvault.core.artist_rules import (
    DEFAULT_PEYGAN_RULE,
    build_hdrr_provenance,
    evaluate_artist_rules,
)
from musicvault.core.subgenre_sync import (
    USER_SUBGENRE_HEADER,
    apply_subgenre_sync,
    plan_subgenre_sync,
)
from musicvault.db import Database
from musicvault.models import Candidate

from tests.test_v213_metadata_quality import _hdrr, _meta


class _Config:
    def __init__(self, *, enabled: bool = True, dry_run: bool = False):
        self._enabled = enabled
        self.dry_run = dry_run

    def get_bool(self, key: str, default: bool = False) -> bool:
        return self._enabled if key == "SUBGENRE_SYNC_APPLY_ENABLED" else default

    def get(self, key: str, default=None):
        return default


def _recording_hdrr(
    title: str = "Famous",
    artists=("Peygan & Firelite",),
    genres=("Euphoric",),
) -> Candidate:
    return Candidate(
        provider="HDRR",
        title=title,
        artists=list(artists),
        genre=list(genres),
        raw_source_genre=["Euphoric Hardstyle"],
        verification="ISRC supported",
        match_confidence="exact",
        source_family="hdrr",
        genre_evidence_kind="recording_specific",
        url="https://www.hdrr.info/tracks/famous",
        source_metadata={
            "genre_provenance_status": "track_level_catalogue_genre",
            "lookup_provenance": "fresh",
        },
    )


def _headers() -> list[str]:
    base = [""] * 27
    base[0], base[1] = "Title", "Artist"
    base[14] = "Drive ID"
    return base + [USER_SUBGENRE_HEADER]


def _row(file_id: str, user_value: str) -> list[str]:
    row = [""] * 28
    row[0], row[1] = "Track", "Artist"
    row[14] = file_id
    row[27] = user_value
    return row


def _record(
    file_id: str,
    *,
    accepted_subgenre: str = "Euphoric",
    confirmed_subgenre: str = "",
    suggested: str = "Euphoric",
    policy_provenance: str = "artist_derived",
) -> dict:
    return {
        "file_id": file_id,
        "name": "Track",
        "identity": {"artist": "Artist"},
        "fields": {
            "genre": {"value": "Hardstyle"},
            "subgenre": {"value": accepted_subgenre or None, "hint": suggested or None},
        },
        "user_confirmed_fields": ["subgenre"] if confirmed_subgenre else [],
        "hdrr_subgenre_policy": {
            "suggested_subgenre": suggested,
            "suggested_parent": "Hardstyle" if suggested else "",
            "provenance": policy_provenance if suggested else "",
            "raw_labels": ["Euphoric Hardstyle"] if suggested else [],
            "reason": "HDRR preferred subgenre policy" if suggested else "",
            "identity_provenance": "exact_track_page",
        },
    }


def _plan(monkeypatch, records, rows):
    from musicvault.core import subgenre_sync

    monkeypatch.setattr(
        subgenre_sync, "plan_validation", lambda *a, **k: {"records": records}
    )
    headers = _headers()
    data = [list(row) + [""] * max(0, len(headers) - len(row)) for row in rows]
    unique = {str(row[14]): (i + 2, row) for i, row in enumerate(rows)}
    return plan_subgenre_sync(
        None,
        _Config(),
        headers=headers,
        data_rows=data,
        unique_rows_by_id=unique,
    )


# ---------------------------------------------------------------------------------------------
# Structured provenance
# ---------------------------------------------------------------------------------------------

def test_artist_derived_hdrr_decision_has_non_empty_structured_provenance():
    meta = _meta("Peygan & Firelite", "Famous", 180.0)
    candidate = _hdrr(
        "Famous",
        ["Peygan & Firelite"],
        ["Euphoric Hardstyle"],
        match_confidence="exact",
        provenance_status="artist_level_genre_only",
    )

    evaluation = evaluate_artist_rules(
        meta, [candidate], [DEFAULT_PEYGAN_RULE], file_id="fid-famous"
    )
    provenance = evaluation["hdrr_provenance"]

    assert provenance, "an HDRR decision must never carry an empty provenance array"
    assert evaluation["structured_provenance"] == provenance
    record = provenance[0]
    assert record["source"] == "HDRR"
    assert record["evidence_kind"] == "artist_derived"
    assert record["artist_match"]
    assert record["raw_label"] == "Euphoric Hardstyle"
    assert record["reason"]
    assert "artist-derived" in record["reason"]
    assert record["rule_id"] == DEFAULT_PEYGAN_RULE.rule_id
    assert record["rule_name"] == DEFAULT_PEYGAN_RULE.artist_name
    assert record["version"] == "v2.2.2"


def test_provenance_is_present_even_when_no_artist_rule_matches():
    meta = _meta("Some Artist", "Some Track", 150.0)
    candidate = _hdrr(
        "Some Track",
        ["Some Artist"],
        ["Rawstyle"],
        match_confidence="exact",
        provenance_status="artist_level_genre_only",
    )

    evaluation = evaluate_artist_rules(meta, [candidate], [])

    assert evaluation["matched_rules"] == []
    assert evaluation["hdrr_provenance"]
    assert evaluation["hdrr_provenance"][0]["evidence_kind"] == "artist_derived"
    assert evaluation["hdrr_provenance"][0]["raw_label"] == "Rawstyle"
    assert evaluation["hdrr_provenance"][0]["reason"]


def test_recording_level_hdrr_evidence_is_distinct_from_artist_derived():
    meta = _meta("Peygan & Firelite", "Famous", 180.0)
    artist = _hdrr(
        "Famous",
        ["Peygan & Firelite"],
        ["Euphoric Hardstyle"],
        match_confidence="exact",
        provenance_status="artist_level_genre_only",
    )
    recording = _recording_hdrr()

    provenance = build_hdrr_provenance(
        [artist, recording], meta=meta, matched_rules=[DEFAULT_PEYGAN_RULE]
    )

    kinds = {record["evidence_kind"] for record in provenance}
    assert kinds == {"artist_derived", "recording"}
    recording_record = next(r for r in provenance if r["evidence_kind"] == "recording")
    artist_record = next(r for r in provenance if r["evidence_kind"] == "artist_derived")
    assert recording_record["genre_provenance_status"] == "track_level_catalogue_genre"
    assert "recording-level" in recording_record["reason"]
    assert artist_record["genre_provenance_status"] == "artist_level_genre_only"
    assert "not recording evidence" in artist_record["reason"]


def test_subgenre_plan_propagates_provenance_and_manual_authority(monkeypatch):
    plan = _plan(
        monkeypatch,
        [_record("id-1", accepted_subgenre="Euphoric", suggested="Rawstyle")],
        [_row("id-1", "Rawstyle")],
    )

    assert plan["counts"]["changes"] == 1
    change = plan["changes"][0]
    assert change["source"] == "manual_sheet"
    assert change["provenance"]
    assert change["provenance"][0]["evidence_kind"] == "artist_derived"
    assert change["provenance"][0]["raw_label"] == "Euphoric Hardstyle"
    assert change["provenance"][0]["reason"]


def test_legacy_policy_without_structured_list_still_gets_a_record(monkeypatch):
    record = _record("id-1", accepted_subgenre="", suggested="Rawstyle")
    record["hdrr_subgenre_policy"] = {
        "suggested_subgenre": "Rawstyle",
        "suggested_parent": "Hardstyle",
        "provenance": "recording_specific",
        "raw_labels": ["Rawstyle"],
        "reason": "exact HDRR track page",
        "identity_provenance": "exact_track_page",
    }
    plan = _plan(monkeypatch, [record], [_row("id-1", "Rawstyle")])

    change = plan["changes"][0]
    assert change["provenance"]
    assert change["provenance"][0]["evidence_kind"] == "recording"
    assert change["provenance"][0]["raw_label"] == "Rawstyle"


# ---------------------------------------------------------------------------------------------
# Manual authority
# ---------------------------------------------------------------------------------------------

def test_user_confirmed_subgenre_survives_automated_hdrr_suggestion(monkeypatch, tmp_path):
    plan = _plan(
        monkeypatch,
        [
            _record(
                "id-1",
                accepted_subgenre="Euphoric",
                confirmed_subgenre="Rawstyle",
                suggested="Euphoric",
            )
        ],
        [_row("id-1", "Rawstyle")],
    )

    change = plan["changes"][0]
    assert change["manual_authority"] == "user_confirmed"
    assert change["new_subgenre"] == "Rawstyle"
    assert change["new_subgenre"] != change["suggested_subgenre"]

    db = Database(tmp_path / "mv.db")
    journal = tmp_path / "journal.jsonl"
    applied = apply_subgenre_sync(
        db,
        _Config(),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(journal),
        allow_writes=True,
    )
    assert applied["applied"] is True
    with db._get_connection() as conn:
        row = conn.execute(
            "SELECT value, level, state, reason FROM field_decisions "
            "WHERE file_id='id-1' AND field_name='subgenre'"
        ).fetchone()
    assert dict(row) == {
        "value": "Rawstyle",
        "level": "USER",
        "state": "USER_LOCKED",
        "reason": "user_confirmed_sheet_subgenre",
    }
    assert "Euphoric" not in journal.read_text(encoding="utf-8")


def test_apply_refuses_a_non_manual_change(monkeypatch, tmp_path):
    plan = _plan(monkeypatch, [_record("id-1")], [_row("id-1", "Rawstyle")])
    plan["changes"][0]["source"] = "hdrr_suggestion"
    db = Database(tmp_path / "mv.db")

    result = apply_subgenre_sync(
        db,
        _Config(),
        plan,
        approval_hash=plan["preview_hash"],
        journal_path=str(tmp_path / "journal.jsonl"),
        allow_writes=True,
    )

    assert result["applied"] is False
    assert result["refused"] == "non_manual_source"
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM field_decisions").fetchone()[0] == 0
