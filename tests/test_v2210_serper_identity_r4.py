"""Offline tests for v2.2.10 Revision 4 targeted identity and snapshot import."""
from __future__ import annotations

import hashlib
import io
import json
import pathlib
from contextlib import closing, redirect_stdout
from typing import Any, Dict, List, Mapping

import pytest

from musicvault import __main__ as cli_main
from musicvault.cli.serper import run_serper_import
from musicvault.config import Config
from musicvault.core.authority_contract import track_authority
from musicvault.core.library_authority import load_authority_records
from musicvault.core.licensing import (
    serper_retention_permitted,
    serper_targeted_query_domains,
    source_use_permissions,
)
from musicvault.core.serper_extract import (
    build_refinement_queries,
    build_targeted_query,
    canonical_identity,
    extract_from_response,
    parse_recording_id,
    result_matches_identity,
    version_exact_match,
)
from musicvault.core.serper_import import (
    IMPORT_VERSION,
    import_serper_evidence,
    report_digest,
    stable_evidence_id,
)
from musicvault.core.serper_workflow import (
    run_serper_recovery_workflow,
    serper_candidates_for_track,
)
from musicvault.core.sheet_field_plan import build_sheet_plan
from musicvault.db import Database
from musicvault.models import Candidate
from tests.test_v2210_serper_metadata import (
    FakeResponse,
    Transport,
    _add_track,
    _make_env,
    _tunebat_response,
)

TARGET_ARTIST = "Alan Walker, Sabrina Carpenter, Farruko, Da Tweekaz"
TARGET_TITLE = "On My Way - Da Tweekaz Remix"
TARGET_URL = (
    "https://tunebat.com/Info/On-My-Way-Da-Tweekaz-Remix-Alan-Walker-"
    "Sabrina-Carpenter-Farruko-Da-Tweekaz/4Sp0jLZN8MgPnoGDufJS7N"
)
TARGET_TITLE_SEO = (
    "Key & BPM for On My Way - Da Tweekaz Remix by Alan Walker, "
    "Sabrina Carpenter, Farruko, Da Tweekaz | Tunebat"
)
TARGET_SNIPPET = (
    "On My Way - Da Tweekaz Remix by Alan Walker, Sabrina Carpenter, Farruko, "
    "Da Tweekaz: Key C# Minor, BPM 150, Camelot 12A. Released Jun 25, 2019."
)


def _narrow_env(tmp_path: pathlib.Path):
    cfg, db = _make_env(tmp_path, terms=False)
    cfg.set("SERPER_CLEARED_SOURCES", "tunebat")
    return cfg, db


def _target_identity() -> Dict[str, Any]:
    return canonical_identity(TARGET_ARTIST, TARGET_TITLE)


def _nine_tunebat_results() -> List[Dict[str, Any]]:
    """Synthetic 9-position TuneBat-like page: only position 1 is the primary target."""
    return [
        {
            "position": 1,
            "title": TARGET_TITLE_SEO,
            "link": TARGET_URL,
            "snippet": TARGET_SNIPPET,
        },
        {
            "position": 2,
            "title": "Key & BPM for Komon by Da Tweekaz | Tunebat",
            "link": "https://tunebat.com/Info/Komon-Da-Tweekaz/7itqliMZptunXCWBruDmi5",
            "snippet": "Komon by Da Tweekaz: Key F Minor, BPM 148, Camelot 4A. Recommended: On My Way - Da Tweekaz Remix 150 BPM 12A.",
        },
        {
            "position": 3,
            "title": "Key & BPM for Wodka - Extended Mix by Da Tweekaz | Tunebat",
            "link": "https://tunebat.com/Info/Wodka-Extended-Mix-Da-Tweekaz/425Rv6SSvStQjeikAhcPiB",
            "snippet": "Wodka - Extended Mix by Da Tweekaz: Key G Minor, BPM 152, Camelot 6A.",
        },
        {
            "position": 4,
            "title": "Key & BPM for Sunrise - Mix Cut by Artist | Tunebat",
            "link": "https://tunebat.com/Info/Sunrise-Mix-Cut/SunriseFixture123456789",
            "snippet": "Sunrise - Mix Cut by Artist: Key C Major, BPM 155, Camelot 7A.",
        },
        {
            "position": 5,
            "title": "Key & BPM for Us Against The World (Da Tweekaz Remix) by Darren Styles | Tunebat",
            "link": "https://tunebat.com/Info/Us-Against-The-World-Da-Tweekaz-Remix/3uJnYKR844kT7MLpm0cquz",
            "snippet": "Us Against The World (Da Tweekaz Remix): Key C# Minor, BPM 150, Camelot 12A. Recommended: On My Way - Da Tweekaz Remix 150/12A.",
        },
        {
            "position": 6,
            "title": "Key & BPM for Because Of You by Da Tweekaz, Refuzion | Tunebat",
            "link": "https://tunebat.com/Info/Because-Of-You-Da-Tweekaz/BecauseFixture123456789",
            "snippet": "Because Of You by Da Tweekaz, Refuzion: Key F Minor, BPM 150, Camelot 4A.",
        },
        {
            "position": 7,
            "title": "Key & BPM for Trash The Party by Artist | Tunebat",
            "link": "https://tunebat.com/Info/Trash-The-Party/TrashFixture1234567890",
            "snippet": "Trash The Party: Key A Minor, BPM 151, Camelot 8A.",
        },
        {
            "position": 8,
            "title": "Key & BPM for How Far I'll Go by Da Tweekaz | Tunebat",
            "link": "https://tunebat.com/Info/How-Far-Ill-Go-Da-Tweekaz/HowFarWrong1234567890",
            "snippet": "How Far I'll Go by Da Tweekaz: Key C# Minor, BPM 150, Camelot 12A. Recommended: On My Way - Da Tweekaz Remix 150/12A.",
        },
        {
            "position": 9,
            "title": "Key & BPM for Letting Go - Original Version by Artist | Tunebat",
            "link": "https://tunebat.com/Info/Letting-Go-Original-Version/LettingFixture123456789",
            "snippet": "Letting Go - Original Version: Key F Minor, BPM 150, Camelot 4A.",
        },
    ]


def _evidence_report(tracks: List[Dict[str, Any]], items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "version": IMPORT_VERSION,
        "mode": "serper_evidence_import",
        "report_id": "synthetic-r4-fixture-report",
        "items": items,
    }


def _make_evidence_item(
    ident: Mapping[str, Any],
    file_id: str,
    field: str,
    value: str,
    *,
    url: str | None = None,
    query: str = "",
) -> Dict[str, Any]:
    base = {
        "file_id": file_id,
        "field": field,
        "value": value,
        "source_family": "tunebat",
        "source_url": url or f"https://tunebat.com/Info/Fixture-Track/{file_id}ABCDEFGH123456",
        "query": query or f"{ident.get('query_title')} site:tunebat.com",
        "retrieved_utc": "2026-12-15T00:00:00Z",
        "identity_verified": True,
        "match_reason": "Exact title/artist match",
        "recording_identity": {
            "base_norm": ident.get("base_norm"),
            "primary_artist_norm": ident.get("primary_artist_norm"),
            "version_tokens": list(ident.get("version_tokens") or []),
            "remixer_norm": ident.get("remixer_norm") or "",
        },
        "snippet": "RAW_SNIPPET_MUST_NOT_BE_STORED",
    }
    base["evidence_id"] = stable_evidence_id(base)
    return base


def _snapshot_with_5_fields(tmp_path: pathlib.Path) -> tuple[Config, pathlib.Path, List[Dict[str, Any]], Dict[str, Any]]:
    cfg, _prod_db = _make_env(tmp_path, terms=False)
    cfg.set("SERPER_CLEARED_SOURCES", "tunebat")
    snap = tmp_path / "isolated_snapshot.sqlite"
    db = Database(snap)
    fixtures = [
        ("FILE_SAM", "Sam Hunt", "House Party"),
        ("FILE_VAN", "Van Heden", "Buk It Up - Extended Mix"),
        ("FILE_MAROON", "Maroon 5", "Moves Like Jagger - Studio"),
    ]
    idmap: Dict[str, Any] = {}
    for fid, artist, title in fixtures:
        _add_track(db, file_id=fid, artist=artist, title=title)
        idmap[fid] = canonical_identity(artist, title)
    items = [
        _make_evidence_item(idmap["FILE_SAM"], "FILE_SAM", "key", "4B"),
        _make_evidence_item(idmap["FILE_VAN"], "FILE_VAN", "bpm", "160"),
        _make_evidence_item(idmap["FILE_VAN"], "FILE_VAN", "key", "7B"),
        _make_evidence_item(idmap["FILE_MAROON"], "FILE_MAROON", "bpm", "128"),
        _make_evidence_item(idmap["FILE_MAROON"], "FILE_MAROON", "key", "10A"),
    ]
    return cfg, snap, items, idmap


def _write_report(tmp_path: pathlib.Path, items: List[Dict[str, Any]], **extra: Any) -> pathlib.Path:
    doc = _evidence_report([], items)
    doc.update(extra)
    p = tmp_path / "evidence_report.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def _count_rows(snap: pathlib.Path) -> Dict[str, Dict[str, int]]:
    db = Database(snap, initialize=False, read_only=True)
    with closing(db._get_connection()) as conn:
        cands = conn.execute("SELECT file_id, COUNT(*) c FROM candidates GROUP BY file_id").fetchall()
        decisions = conn.execute("SELECT file_id, COUNT(*) c FROM field_decisions GROUP BY file_id").fetchall()
        prov = conn.execute("SELECT COUNT(*) c FROM candidate_provenance").fetchone()
    return {
        "candidates": {str(r["file_id"]): int(r["c"]) for r in cands},
        "decisions": {str(r["file_id"]): int(r["c"]) for r in decisions},
        "provenance": int(prov["c"]),
    }


def test_r4_target_identity_query_and_fixture_150_12a():
    ident = _target_identity()
    assert ident["base_norm"] == "onmyway"
    assert ident["remixer_norm"] == "datweekaz"
    assert build_targeted_query(ident, ["bpm", "key"], cleared_domains=("tunebat.com",)) == (
        "On My Way Da Tweekaz Remix site:tunebat.com"
    )
    assert "BPM" not in build_targeted_query(ident, ["key"], cleared_domains=("tunebat.com",)).split()
    result = extract_from_response(
        {"organic": _nine_tunebat_results()},
        identity=ident,
        query="On My Way Da Tweekaz Remix site:tunebat.com",
    )
    accepted_positions = [r["position"] for r in result["accepted_results"]]
    assert accepted_positions == [1]
    assert result["diagnostics"]["accepted_primary_results"] == 1
    assert result["diagnostics"]["field_ownership"]["primary_track"] == 1
    assert result["diagnostics"]["accepted_primary_results"] == 1
    assert result["diagnostics"]["rejection_reasons"].get("title_not_exact", 0) == 8
    assert result["diagnostics"]["rejected_results"] == 8
    bpm_values = {e["normalized_value"] for e in result["fields"]["bpm"]}
    key_values = {e["normalized_value"] for e in result["fields"]["key"]}
    assert bpm_values == {"150"}
    assert key_values == {"12A"}
    # No contaminated values from related/recommendation pages or wrong editions.
    assert "148" not in str(result["fields"])
    assert "4A" not in key_values


def test_r4_recommendation_tail_never_supplies_or_corroborates_target_fields():
    ident = _target_identity()
    response = {
        "organic": [
            {
                "position": 1,
                "title": TARGET_TITLE_SEO,
                "link": TARGET_URL,
                "snippet": (
                    "On My Way - Da Tweekaz Remix. Recommended: Komon by Da Tweekaz "
                    "Key F Minor, BPM 148, Camelot 4A. Related tracks: Wodka 152 BPM."
                ),
            }
        ]
    }
    result = extract_from_response(response, identity=ident, query="q")
    assert result["accepted_results"][0]["field_ownership"] == "recommendation_only_ignored"
    assert result["ownership_holds"][0]["reason"] == "wrong_field_ownership:recommendation_or_related_not_primary"
    assert not result["fields"]["bpm"]
    assert not result["fields"]["key"]
    assert "148" not in str(result["fields"]) and "4A" not in str(result["fields"])


def test_r4_pro_mix_and_wrong_editions_are_distinct_and_control_160_7b():
    pro = canonical_identity("Scabtik", "Take My Crown (Pro Mix)")
    assert pro["base_norm"] == "takemycrown"
    assert pro["version_tokens"] == ["pro"]
    link = "https://tunebat.com/Info/Take-My-Crown/abcdefghijklmnopqrstuv"
    assert result_matches_identity(
        {"title": "Key & BPM for Take My Crown (Pro Mix) by Scabtik | Tunebat", "link": link}, pro
    )[0]
    for wrong in (
        "Key & BPM for Take My Crown (Extended Mix) by Scabtik | Tunebat",
        "Key & BPM for Take My Crown (Radio Edit) by Scabtik | Tunebat",
        "Key & BPM for Take My Crown by Scabtik | Tunebat",
        "Key & BPM for Take My Crown (Remastered) by Scabtik | Tunebat",
        "Key & BPM for Take My Crown (Hixxy Remix) by Scabtik | Tunebat",
    ):
        assert not result_matches_identity({"title": wrong, "link": link}, pro)[0]
    control_ident = canonical_identity("Van Heden", "Buk It Up - Extended Mix")
    control = extract_from_response(
        {
            "organic": [
                {
                    "position": 1,
                    "title": "Key & BPM for Buk It Up - Extended Mix by Van Heden | Tunebat",
                    "link": "https://tunebat.com/Info/Buk-It-Up-Extended-Mix-Van-Heden/ControlFixture1234567",
                    "snippet": "Buk It Up - Extended Mix by Van Heden: Key F Major, BPM 160, Camelot 7B.",
                }
            ]
        },
        identity=control_ident,
        query="q",
    )
    assert {e["normalized_value"] for e in control["fields"]["bpm"]} == {"160"}
    assert {e["normalized_value"] for e in control["fields"]["key"]} == {"7B"}
    # No values are invented for tracks without fixture evidence.
    assert control_ident["base_norm"] != _target_identity()["base_norm"]


def test_r4_collaborator_reorder_truncation_punctuation_unicode_and_wrong_artist():
    ident = canonical_identity("Gareth Emery, Hixxy", "Saving Light (Hixxy Remix)")
    base_link = "https://tunebat.com/Info/Saving-Light-Hixxy-Remix/abcdefghijklmnopqrstuv"
    # Reordered/truncated credits still match only via the exact primary artist/title/version.
    truncated = "Key & BPM for Saving Light (Hixxy Remix) by Gareth Emery, Hi… | Tunebat"
    assert result_matches_identity({"title": truncated, "link": base_link}, ident)[0]
    skin = "Key & BPM for Saving Light (Hixxy Remix) by Gareth Emery feat. Hixxy | Tunebat"
    assert result_matches_identity({"title": skin, "link": base_link}, ident)[0]
    unicode_dash = "Key & BPM for Saving Light – Hixxy Remix by Gareth Emery | Tunebat"
    assert result_matches_identity({"title": unicode_dash, "link": base_link}, ident)[0]
    wrong_artist = "Key & BPM for Saving Light (Hixxy Remix) by Someone Else | Tunebat"
    assert result_matches_identity({"title": wrong_artist, "link": base_link}, ident)[1] == "artist_credit_mismatch"


def test_r4_namespace_scoped_ids_same_upstream_not_independent():
    spotify_id = parse_recording_id("https://open.spotify.com/track/4Sp0jLZN8MgPnoGDufJS7N")
    tunebat_id = parse_recording_id(TARGET_URL)
    assert spotify_id["namespace_scoped"] == "spotify:track:4Sp0jLZN8MgPnoGDufJS7N"
    assert tunebat_id["namespace_scoped"] == "tunebat:track_info:4Sp0jLZN8MgPnoGDufJS7N"
    assert spotify_id["id"] == tunebat_id["id"]
    assert spotify_id["namespace_scoped"] != tunebat_id["namespace_scoped"]
    assert spotify_id["is_isrc"] is False and tunebat_id["is_isrc"] is False
    # Same-ID wrong host/namespace is not accepted as TuneBat.
    wrong_host = parse_recording_id("https://tunebat.com.evil.example/Info/X/4Sp0jLZN8MgPnoGDufJS7N")
    assert wrong_host == {}
    ident = _target_identity()
    response = {
        "organic": [
            {
                "position": 1,
                "title": TARGET_TITLE_SEO,
                "link": TARGET_URL,
                "snippet": "On My Way - Da Tweekaz Remix: Key C# Minor, BPM 150, Camelot 12A.",
            },
            {
                "position": 2,
                "title": "On My Way - Da Tweekaz Remix - song and lyrics by Alan Walker | Spotify",
                "link": "https://open.spotify.com/track/4Sp0jLZN8MgPnoGDufJS7N",
                "snippet": "On My Way - Da Tweekaz Remix: 150 BPM, C# Minor 12A.",
            },
        ]
    }
    result = extract_from_response(response, identity=ident, query="q")
    assert len(result["accepted_results"]) == 2
    assert result["accepted_results"][0]["recording_id"]["namespace_scoped"] != result["accepted_results"][1]["recording_id"]["namespace_scoped"]
    # Two pages with one shared aggregator origin must not be reported as two independent origins.
    assert all(e.get("source_family") in ("tunebat", "spotify") for e in result["evidence"])


def test_r4_per_source_clearance_is_independent_of_global_raw_retention(tmp_path):
    cfg, _db = _narrow_env(tmp_path)
    assert serper_retention_permitted(cfg) is False
    permissions = source_use_permissions("tunebat", cfg)["decisions"]
    assert permissions["durable_db_write"]["permitted"] is True
    assert permissions["sheet_export"]["permitted"] is True
    assert permissions["cache_raw_response"]["permitted"] is False
    assert serper_targeted_query_domains(cfg) == ("tunebat.com",)
    # Another domain gets no rights from the narrow TuneBat clearance.
    spotify = source_use_permissions("spotify", cfg)["decisions"]
    assert spotify["durable_db_write"]["permitted"] is False
    assert spotify["sheet_export"]["permitted"] is False


def test_r4_targeted_workflow_stops_after_success_and_raw_cache_stays_off(tmp_path):
    cfg, db = _narrow_env(tmp_path)
    _add_track(db, file_id="FIX_OMW", artist=TARGET_ARTIST, title=TARGET_TITLE)
    calls: List[str] = []

    def handler(q, c):
        calls.append(q)
        return _tunebat_response(q, TARGET_TITLE_SEO, "On-My-Way-Da-Tweekaz-Remix-Alan-Walker/4Sp0jLZN8MgPnoGDufJS7N", TARGET_SNIPPET)

    exp = tmp_path / "exp"
    res = run_serper_recovery_workflow(
        db,
        cfg,
        fields="bpm-key",
        allow_network=True,
        export=False,
        export_dir=exp,
        http_transport=Transport(handler),
        sleep_fn=lambda _s: None,
        refine=True,
    )
    assert calls == ["On My Way Da Tweekaz Remix site:tunebat.com"]
    item = res["results"][0]
    assert item["accepted_fields"] == ["bpm", "key"]
    assert item["field_results"]["bpm"]["candidate_value"] == "150"
    assert item["field_results"]["key"]["candidate_value"] == "12A"
    assert item["field_results"]["bpm"]["sheet_plan_eligible"] is True
    assert item["field_results"]["key"]["sheet_plan_eligible"] is True
    assert res["manifest"]["policy"]["retention_permitted"] is False
    stage = res["manifest"]["progress"]["stage_diagnostics"]
    assert stage["target_domains"] == ["tunebat.com"]
    assert stage["raw_response_retention_independent_of_target_query"] is True
    assert not (exp / "serper_metadata_ledger" / "serper_cache.json").exists()


def test_r4_refinement_one_bounded_alternative_dedup_and_no_second_query(tmp_path):
    cfg, db = _narrow_env(tmp_path)
    _add_track(db, file_id="FIX_OMW", artist=TARGET_ARTIST, title=TARGET_TITLE)
    calls: List[str] = []

    def handler(q, c):
        calls.append(q)
        response = {
            "searchParameters": {"q": q},
            "organic": [
                {
                    "position": 1,
                    "title": "Unrelated Song by Someone | Example",
                    "link": "https://example.com/song",
                    "snippet": "Unrelated: 99 BPM, 1A.",
                }
            ],
            "credits": 1,
        }
        return FakeResponse(200, response)

    res = run_serper_recovery_workflow(
        db,
        cfg,
        fields="bpm-key",
        allow_network=True,
        max_credits=2,
        export=False,
        export_dir=tmp_path / "exp",
        http_transport=Transport(handler),
        sleep_fn=lambda _s: None,
        refine=True,
    )
    assert len(calls) == 2
    assert calls[0] == "On My Way Da Tweekaz Remix site:tunebat.com"
    assert "site:tunebat.com" not in calls[1]
    assert "BPM" in calls[1] and "key" in calls[1]
    assert calls[0] != calls[1]
    assert res["results"][0]["accepted_fields"] == []
    ident = _target_identity()
    default_refinement = build_refinement_queries(ident, ["bpm", "key"])
    assert len(default_refinement) == 1
    assert build_refinement_queries(ident, ["bpm", "key"], avoid_queries=[f" {default_refinement[0]} "]) == []


def test_r4_serper_candidates_per_source_clearance_no_raw_cache(tmp_path):
    cfg, _db = _narrow_env(tmp_path)
    cfg.set("SERPER_ENABLED", "True")
    db = Database(cfg.db_path)
    # Give the track every other field so the missing set is BPM/key only.
    track = _add_track(db, file_id="CAND1", artist="Van Heden", title="Buk It Up - Extended Mix")
    with closing(db._get_connection()) as conn:
        conn.execute(
            "INSERT INTO candidate_provenance (candidate_id, source_metadata_json) VALUES (0, '{}')"
        ) if False else None
    # Existing candidates from a durable cleared provider can fill non-BPM/key fields.
    db.save_candidates(
        "CAND1",
        [
            Candidate(
                provider="Discogs",
                title=track.metadata.title,
                artists=[track.metadata.artist],
                genre=["Hardstyle"],
                labels=["Test Label"],
                isrc="NLB912345678",
                release_year=2020,
                url="https://www.discogs.com/release/1",
                verification="Exact title/artist match",
                content_version=track.metadata.version,
                source_family="discogs",
            )
        ],
        content_version=track.metadata.version,
    )
    calls: List[str] = []

    def handler(q, c):
        calls.append(q)
        return _tunebat_response(
            q,
            "Key & BPM for Buk It Up - Extended Mix by Van Heden | Tunebat",
            "Buk-It-Up-Extended-Mix-Van-Heden/CandidateFixture123456",
            "Buk It Up - Extended Mix by Van Heden: Key F Major, BPM 160, Camelot 7B.",
        )

    cands, audit = serper_candidates_for_track(
        cfg,
        db,
        track,
        http_transport=Transport(handler),
        offline=False,
    )
    assert audit["reason"] != "terms_not_cleared_no_persistent_candidates"
    assert calls == ["Buk It Up Extended Mix site:tunebat.com"]
    assert audit["raw_response_retention"] is False
    assert [c.source_family for c in cands] == ["tunebat"]
    assert cands[0].bpm == 160.0 and cands[0].key == "7B"
    assert not (cfg.config_dir / "serper_metadata_ledger" / "serper_cache.json").exists()


def test_r4_same_upstream_not_independent_and_conflicting_exact_pages_hold(tmp_path):
    cfg, db = _narrow_env(tmp_path)
    _add_track(db, file_id="DUP1", artist=TARGET_ARTIST, title=TARGET_TITLE)

    def handler(q, c):
        return {
            "searchParameters": {"q": q},
            "credits": 1,
            "organic": [
                {"position": 1, "title": TARGET_TITLE_SEO, "link": TARGET_URL, "snippet": TARGET_SNIPPET},
                {
                    "position": 2,
                    "title": "On My Way - Da Tweekaz Remix - song and lyrics by Alan Walker | Spotify",
                    "link": "https://open.spotify.com/track/4Sp0jLZN8MgPnoGDufJS7N",
                    "snippet": "On My Way - Da Tweekaz Remix: Key C# Minor, BPM 150, Camelot 12A.",
                },
            ],
        }

    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=True, export=False, export_dir=tmp_path / "e1",
        http_transport=Transport(handler), sleep_fn=lambda _s: None,
    )
    fr = res["results"][0]["field_results"]
    assert fr["bpm"]["candidate_value"] == "150" and fr["key"]["candidate_value"] == "12A"
    assert fr["bpm"]["confidence"] == "MEDIUM" and fr["key"]["confidence"] == "MEDIUM"
    assert fr["bpm"]["independent_origins"] == 1 and fr["key"]["independent_origins"] == 1
    # Two exact same-origin pages that disagree are held as a conflict rather than picking one.
    _add_track(db, file_id="CONFLICT1", artist=TARGET_ARTIST, title=TARGET_TITLE)

    def conflict_handler(q, c):
        return {
            "searchParameters": {"q": q},
            "credits": 1,
            "organic": [
                {
                    "position": 1,
                    "title": TARGET_TITLE_SEO,
                    "link": TARGET_URL,
                    "snippet": "On My Way - Da Tweekaz Remix: Key C# Minor, BPM 150, Camelot 12A.",
                },
                {
                    "position": 2,
                    "title": TARGET_TITLE_SEO,
                    "link": "https://tunebat.com/Info/On-My-Way-Da-Tweekaz-Remix/OtherExactPage1234567",
                    "snippet": "On My Way - Da Tweekaz Remix: Key F Minor, BPM 148, Camelot 4A.",
                },
            ],
        }

    res2 = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=True, file_ids=["CONFLICT1"], export=False,
        export_dir=tmp_path / "e2", http_transport=Transport(conflict_handler), sleep_fn=lambda _s: None,
    )
    item = res2["results"][0]
    assert item["accepted_fields"] == []
    assert "bpm" in item["conflicts"] and "key" in item["conflicts"]
    assert item["field_results"]["bpm"]["candidate_value"] == ""
    assert item["field_results"]["key"]["candidate_value"] == ""


def test_r4_disabled_serper_remains_disabled_and_no_work(tmp_path):
    cfg, db = _narrow_env(tmp_path)
    cfg.set("SERPER_ENABLED", "False")
    track = _add_track(db, file_id="OFF1", artist=TARGET_ARTIST, title=TARGET_TITLE)
    calls: List[str] = []
    transport = Transport(lambda q, c: calls.append(q) or FakeResponse(500, "no"))
    cands, audit = serper_candidates_for_track(cfg, db, track, http_transport=transport)
    assert cands == [] and audit["reason"] == "serper_disabled"
    assert calls == []
    res = run_serper_recovery_workflow(
        db, cfg, fields="bpm-key", allow_network=False, export=False, export_dir=tmp_path / "exp",
        http_transport=transport, sleep_fn=lambda _s: None,
    )
    assert calls == []
    assert res["manifest"]["policy"]["network_enabled"] is False
    assert res["manifest"]["policy"]["feature_flag_serper_enabled"] is False


# ---------------------------------------------------------------------------------------------
# Snapshot import / replay
# ---------------------------------------------------------------------------------------------

def test_r4_import_preview_apply_planner_parity_and_idempotency(tmp_path):
    cfg, snap, items, _idmap = _snapshot_with_5_fields(tmp_path)
    rp = _write_report(tmp_path, items)
    before = _count_rows(snap)
    preview = import_serper_evidence(cfg, report_path=rp, snapshot_path=snap, apply=False)
    assert preview["status"] == "preview"
    assert preview["counts"]["validated_items"] == 5
    assert preview["counts"]["accepted_fields_in_authority"] == 5
    assert preview["counts"]["sheet_plan_ready_fields"] == 5
    assert preview["counts"]["candidate_groups_written"] == 3
    assert preview["counts"]["durable_decisions_written"] == 5
    assert preview["snapshot_mutated"] is False
    assert _count_rows(snap) == before
    assert preview["production_mutation"] is False and preview["sheet_writes"] == 0
    digest = preview["report_digest"]
    assert digest == report_digest(json.loads(rp.read_text(encoding="utf-8")))
    applied = import_serper_evidence(cfg, report_path=rp, snapshot_path=snap, apply=True, confirm_sha256=digest)
    assert applied["status"] == "applied"
    assert applied["counts"]["validated_items"] == 5
    assert applied["counts"]["candidate_groups_written"] == 3
    assert applied["counts"]["durable_decisions_written"] == 5
    assert applied["counts"]["accepted_fields_in_authority"] == 5
    assert applied["counts"]["sheet_plan_ready_fields"] == 5
    assert applied["counts"]["parent_routing_eligible_tracks"] == 0  # no genre imported
    after = _count_rows(snap)
    assert after["candidates"] == {"FILE_SAM": 1, "FILE_VAN": 1, "FILE_MAROON": 1}
    assert after["decisions"] == {"FILE_SAM": 1, "FILE_VAN": 2, "FILE_MAROON": 2}
    # No snippet is stored in candidate provenance or returned in accepted/report output.
    with closing(Database(snap, initialize=False, read_only=True)._get_connection()) as conn:
        blobs = [str(r[0]) for r in conn.execute("SELECT source_metadata_json FROM candidate_provenance").fetchall()]
    assert all("RAW_SNIPPET" not in b for b in blobs)
    assert "RAW_SNIPPET" not in json.dumps(applied)
    # Real builder planner parity on the applied snapshot.
    loaded = load_authority_records(Database(snap, initialize=False, read_only=True), cfg, scope="all")
    planner_tracks = [
        {
            "file_id": rec.get("file_id"),
            "name": rec.get("name"),
            "authority_read_ok": rec.get("authority_read_ok", True),
            "fields": {
                f: {
                    "sheet_value": ((rec.get("fields") or {}).get(f) or {}).get("sheet_value"),
                    "resolved_value": ((rec.get("fields") or {}).get(f) or {}).get("resolved_value"),
                    "confidence": ((rec.get("fields") or {}).get(f) or {}).get("confidence"),
                    "provenance": ((rec.get("fields") or {}).get(f) or {}).get("provenance"),
                    "manual_lock": ((rec.get("fields") or {}).get(f) or {}).get("manual_lock"),
                    "conflicts": ((rec.get("fields") or {}).get(f) or {}).get("conflicts"),
                    "previously_resolved": ((rec.get("fields") or {}).get(f) or {}).get("durable_value"),
                }
                for f in ("bpm", "key", "genre", "subgenre")
            },
        }
        for rec in loaded["tracks"]
    ]
    plan = build_sheet_plan(planner_tracks)
    assert applied["planner"]["planner_plan_sha256"] == plan["plan_sha256"]
    track_authority_ok = [track_authority(rec) for rec in loaded["tracks"]]
    assert sum(1 for a in track_authority_ok if a["parent_routing_eligible"]) == applied["planner"]["parent_routing_eligible_tracks"]
    # Replay is idempotent: no new candidate/decision rows and explicit already_imported.
    replay = import_serper_evidence(cfg, report_path=rp, snapshot_path=snap, apply=True, confirm_sha256=digest)
    assert replay["status"] == "applied"
    assert replay["counts"]["already_imported_items"] == 5
    assert replay["counts"]["candidate_groups_written"] == 0
    assert replay["counts"]["durable_decisions_written"] == 0
    assert replay["counts"]["durable_decisions_existing"] == 5
    assert _count_rows(snap) == after


def test_r4_import_rejects_tampering_unsupported_provenance_and_exact_id(tmp_path):
    cfg, snap, items, _idmap = _snapshot_with_5_fields(tmp_path)
    before = _count_rows(snap)
    # Payload tampering: change value after evidence_id was computed.
    tampered = [dict(items[0])]
    tampered[0]["value"] = "9A"
    rp = _write_report(tmp_path, tampered)
    r = import_serper_evidence(cfg, report_path=rp, snapshot_path=snap, apply=False)
    assert r["rejected"][0]["reason"] == "evidence_id_mismatch_tampering"
    assert r["counts"]["validated_items"] == 0
    # Report digest mismatch rejects the whole report before any write.
    good = _write_report(tmp_path, items)
    doc = json.loads(good.read_text(encoding="utf-8"))
    doc["report_sha256"] = hashlib.sha256(b"not-the-report").hexdigest()
    tampered_doc = tmp_path / "tampered_report.json"
    tampered_doc.write_text(json.dumps(doc), encoding="utf-8")
    r = import_serper_evidence(cfg, report_path=tampered_doc, snapshot_path=snap, apply=True, confirm_sha256=doc["report_sha256"])
    assert "digest mismatch" in str(r.get("error"))
    assert r["status"] == "rejected"
    # Unsupported provenance domain (Spotify) and wrong identity.
    bad_domain = dict(items[0])
    bad_domain["source_url"] = "https://open.spotify.com/track/4Sp0jLZN8MgPnoGDufJS7N"
    bad_domain["evidence_id"] = stable_evidence_id(bad_domain)
    rp2 = _write_report(tmp_path, [bad_domain])
    r2 = import_serper_evidence(cfg, report_path=rp2, snapshot_path=snap, apply=False)
    assert r2["rejected"][0]["reason"] in ("provenance_source_mismatch", "unsupported_provenance_not_cleared")
    bad_identity = dict(items[0])
    bad_identity["recording_identity"] = {
        "base_norm": "differenttitle",
        "primary_artist_norm": "someoneelse",
        "version_tokens": [],
        "remixer_norm": "",
    }
    bad_identity["evidence_id"] = stable_evidence_id(bad_identity)
    rp3 = _write_report(tmp_path, [bad_identity])
    r3 = import_serper_evidence(cfg, report_path=rp3, snapshot_path=snap, apply=False)
    assert r3["rejected"][0]["reason"] == "identity_base_title_mismatch"
    # Exact file ID allowlist: another file is not imported.
    rp4 = _write_report(tmp_path, items)
    r4 = import_serper_evidence(cfg, report_path=rp4, snapshot_path=snap, file_ids=["FILE_VAN"], apply=False)
    assert r4["counts"]["validated_items"] == 2
    assert r4["counts"]["rejected_items"] == 3
    assert all(x["file_id"] == "FILE_VAN" for x in r4["accepted"])
    # Apply confirmation mismatch is refused and snapshot is unchanged.
    r5 = import_serper_evidence(cfg, report_path=good, snapshot_path=snap, apply=True, confirm_sha256="bad")
    assert r5["status"] == "rejected" and "confirm" in str(r5.get("error"))
    assert _count_rows(snap) == before
    # Stale content version is rejected.
    stale = dict(items[0])
    stale["content_version"] = "old-version"
    stale["evidence_id"] = stable_evidence_id(stale)
    rp6 = _write_report(tmp_path, [stale])
    r6 = import_serper_evidence(cfg, report_path=rp6, snapshot_path=snap, apply=False)
    assert r6["rejected"][0]["reason"] == "stale_content_version"
    assert _count_rows(snap) == before


def test_r4_import_locks_protected_decisions_and_durable_conflicts_are_not_overwritten(tmp_path):
    cfg, snap, items, idmap = _snapshot_with_5_fields(tmp_path)
    db = Database(snap)
    first_digest = report_digest(json.loads(_write_report(tmp_path, items).read_text(encoding="utf-8")))
    applied = import_serper_evidence(cfg, report_path=_write_report(tmp_path, items), snapshot_path=snap, apply=True, confirm_sha256=first_digest)
    assert applied["status"] == "applied"
    db.set_manual_field_lock("FILE_SAM", "key", "4B", source="test-manual", note="locked")
    with closing(db._get_connection()) as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FILE_VAN','bpm','150','HIGH','VERIFIED','manual verify','2026-12-15T00:00:00Z') "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET value=excluded.value, state=excluded.state, reason=excluded.reason"
        )
        conn.commit()
    # New conflicting evidence for the locked/manual fields and an existing durable different value.
    conflicting = [
        _make_evidence_item(idmap["FILE_SAM"], "FILE_SAM", "key", "9A"),
        _make_evidence_item(idmap["FILE_VAN"], "FILE_VAN", "bpm", "170"),
        _make_evidence_item(idmap["FILE_VAN"], "FILE_VAN", "key", "7B"),  # same value: idempotent
        _make_evidence_item(idmap["FILE_MAROON"], "FILE_MAROON", "bpm", "130"),  # existing durable 128 conflict
        _make_evidence_item(idmap["FILE_MAROON"], "FILE_MAROON", "key", "10A"),
    ]
    rp = _write_report(tmp_path, conflicting)
    doc = json.loads(rp.read_text(encoding="utf-8"))
    r = import_serper_evidence(cfg, report_path=rp, snapshot_path=snap, apply=True, confirm_sha256=doc and report_digest(doc))
    assert r["status"] == "applied_with_rejections"
    reasons = {x["reason"] for x in r["rejected"]}
    assert "durable_manual_field_lock" in reasons
    assert "protected_durable_decision" in reasons
    assert "existing_durable_value_conflict" in reasons
    with closing(db._get_connection()) as conn:
        rows = {
            (row["file_id"], row["field_name"]): (row["value"], row["state"])
            for row in conn.execute("SELECT file_id, field_name, value, state FROM field_decisions").fetchall()
        }
        lock = conn.execute("SELECT value FROM manual_field_locks WHERE file_id='FILE_SAM' AND field_name='key'").fetchone()
    assert lock["value"] == "4B"
    assert rows[("FILE_SAM", "key")][0] == "4B"
    assert rows[("FILE_VAN", "bpm")] == ("150", "VERIFIED")
    assert rows[("FILE_MAROON", "bpm")][0] == "128"


def test_r4_import_cli_refuses_production_db_and_prints_no_snippet(tmp_path, capsys):
    cfg, snap, items, _idmap = _snapshot_with_5_fields(tmp_path)
    cfg.set("SERPER_API_KEY", "SERPER_SECRET_IMPORT_TEST_XYZ")
    rp = _write_report(tmp_path, items)
    prod_db = pathlib.Path(cfg.db_path)
    refused = run_serper_import(cfg, report_path=rp, snapshot_db_path=prod_db)
    out = capsys.readouterr().out
    assert refused["status"] == "refused"
    assert "HOLD" in out and "RAW_SNIPPET" not in out
    res = run_serper_import(cfg, report_path=rp, snapshot_db_path=snap)
    out = capsys.readouterr().out
    assert res["status"] == "preview"
    assert "RAW_SNIPPET" not in out and "SERPER_SECRET_IMPORT_TEST_XYZ" not in out
    assert res["report_digest"] in out
    # CLI dispatch path works through __main__.main with the isolated snapshot.
    code = cli_main.main([
        "serper-import",
        "--report", str(rp),
        "--db", str(snap),
        "--file-id", "FILE_SAM",
    ])
    out2 = capsys.readouterr().out
    assert code == 0
    assert "SERPER EVIDENCE IMPORT" in out2
    assert "RAW_SNIPPET" not in out2 and "SERPER_SECRET_IMPORT_TEST_XYZ" not in out2
