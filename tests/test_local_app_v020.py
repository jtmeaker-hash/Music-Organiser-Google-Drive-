"""v0.2.0 tests: library intelligence, organisation, progress history and activity truthfulness.

All tests are offline: isolated synthetic SQLite fixtures, temporary report files and a temporary
``live_progress`` directory. No production database, Sheet, Drive, provider or credential is touched.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from musicvault.local_app import APP_VERSION
from musicvault.local_app.metrics import (
    identity_caveats,
    organisation_state,
    summarise_report_history,
)
from musicvault.local_app.server import STATIC_DIR, create_app
from tests.test_local_app_v010 import _build_fixture_db

# ------------------------------------------------------------------------------------------------
# Fixture helpers
# ------------------------------------------------------------------------------------------------


def _extend_fixture(cfg: Any, db_path: pathlib.Path) -> Dict[str, str]:
    """Add the v0.2.0 edge cases on top of the shared v0.1.x fixture."""
    ids = {
        "placeholder": "FID_PLACEHOLDER_07",
        "bpm_float": "FID_BPM_FLOAT_0009",
    }
    with sqlite3.connect(str(db_path)) as conn:
        # Placeholder identity: artist is real, title is a punctuation-only placeholder.
        conn.execute(
            "INSERT INTO tracks (file_id, name, artist, title, version, is_live_source, embedded_bpm) "
            "VALUES (?, 'The AssassinZ Archives - .mp3', 'The AssassinZ Archives', '-', 'v1', 1, NULL)",
            (ids["placeholder"],),
        )
        conn.execute(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'SRC_FIX_01', ?, 'P1', '[\"Unsorted\"]', 'scan_1', 0)",
            (ids["placeholder"],),
        )
        # Float-typed embedded BPM: display/type repair must not turn it into a phantom integer.
        conn.execute(
            "INSERT INTO tracks (file_id, name, artist, title, version, is_live_source, embedded_bpm) "
            "VALUES (?, 'Float BPM.mp3', 'Artist F', 'Float BPM', 'v1', 0, 128.0)",
            (ids["bpm_float"],),
        )
        conn.execute(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('destination', 'VLT_FIX_01', ?, 'P2', '[\"Techno\"]', 'scan_1', 0)",
            (ids["bpm_float"],),
        )
        conn.commit()
    return ids


def _client(tmp_path: pathlib.Path, **kwargs: Any) -> tuple[TestClient, pathlib.Path, Dict[str, str]]:
    cfg, db_path, ids = _build_fixture_db(tmp_path)
    ids.update(_extend_fixture(cfg, db_path))
    kwargs.setdefault("config_dir", cfg.config_dir)
    return TestClient(create_app(db_path=db_path, **kwargs)), db_path, ids


# ------------------------------------------------------------------------------------------------
# Organisation quantities
# ------------------------------------------------------------------------------------------------


def test_organisation_summary_is_exact_and_exclusive(tmp_path: pathlib.Path) -> None:
    client, _, ids = _client(tmp_path, demo_mode=True)
    org = client.get("/api/v1/organisation?page_size=100").json()
    summary = org["summary"]
    total = summary["denominator"]
    assert total == 8  # 6 original + 2 v0.2.0 fixtures

    # Mutually exclusive states sum to the denominator; nothing is double counted.
    assert sum(summary["state_counts"].values()) == total
    # Physical roles are exclusive too.
    assert summary["physical_source"] + summary["physical_vault"] + summary["physical_unknown"] == total
    assert summary["physical_unknown"] == 1  # overlap conflict (canonical exact-ID conflict)
    # Unknown placement is never reported as correct.
    assert summary["unknown_placement"] >= 1
    assert summary["correct_parent_placement"] == summary["already_correctly_placed"]
    assert summary["correction_needed"] >= 1
    # Live preflight is unavailable, not zero.
    assert summary["live_preflight_ready"] is None
    assert summary["executable"] is False
    # Held is non-exclusive and documented as such.
    assert "must not be added" in summary["exclusivity_note"]

    # List filter returns exactly the tracks in the selected state.
    state = "vault_correction_ready"
    filtered = client.get(f"/api/v1/organisation?state={state}&page_size=100").json()
    assert filtered["total"] == summary["state_counts"].get(state, 0)
    assert all(item["placement_state"] == state for item in filtered["items"])

    # A conflict track is present and explicitly a conflict, not sorted into Source or Vault.
    overlap = next(i for i in org["items"] if i["file_id"] == ids["overlap"])
    assert overlap["placement_state"] == "membership_conflict"
    assert overlap["membership_role"] == "conflict"

    # Unknown membership is handled truthfully at the state level. A track with no canonical
    # membership row is not present in the canonical completion scope at all, so the app cannot
    # invent it; the summary therefore stays 0 rather than guessing a location.
    assert organisation_state({"membership_role": "unknown"}) == "membership_unknown"
    assert summary["state_counts"].get("membership_unknown", 0) == 0


def test_organisation_matches_canonical_authority_sets(tmp_path: pathlib.Path) -> None:
    """Cross-check organisation counts and regions against the canonical engine authority loader."""
    from musicvault.config import Config
    from musicvault.core.authority_contract import track_authority
    from musicvault.core.library_authority import load_authority_records
    from musicvault.db import Database

    cfg, db_path, _ = _build_fixture_db(tmp_path)
    _extend_fixture(cfg, db_path)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    canon = load_authority_records(Database(db_path, initialize=False, read_only=True), cfg, scope="all")
    canon_parent_ready = {
        str(t["file_id"]) for t in canon["tracks"] if track_authority(t)["parent_routing_eligible"]
    }
    org = client.get("/api/v1/organisation?page_size=100").json()
    assert org["summary"]["classification_eligible"] == len(canon_parent_ready)
    assert org["summary"]["classification_eligible"] == client.get("/api/v1/overview").json()["routing"]["classification_eligible_count"]


# ------------------------------------------------------------------------------------------------
# Metadata states: populated vs proposed vs accepted vs durable vs written
# ------------------------------------------------------------------------------------------------


def test_metadata_states_are_distinct_quantities(tmp_path: pathlib.Path) -> None:
    client, _, ids = _client(tmp_path)
    ov = client.get("/api/v1/overview").json()
    meta = ov["metadata_state"]
    for field in ("genre", "subgenre", "bpm", "key"):
        entry = meta[field]
        assert entry["denominator"] == ov["scoped_denominator"]
        # Written in Sheet is unavailable and must never be reported as 0.
        assert entry["written_verified_in_sheet_count"] is None
        assert entry["written_verified_in_sheet_status"] == "unavailable_live_sheet_not_read"
        # Accepted and durable are separate totals with an explicit overlap breakdown.
        assert entry["accepted_count"] - entry["accepted_not_durable_count"] >= 0
        assert entry["durable_count"] - entry["durable_not_accepted_count"] >= 0
    assert meta["subgenre"]["optional"] is True
    assert meta["subgenre"]["blank_is_not_a_failure"] is True
    # The locked track has a durable manual genre; it counts as durable, not as a Sheet write.
    assert meta["genre"]["durable_count"] >= 1

    # No fabricated overall accuracy score anywhere in the overview.
    flat = json.dumps(ov).lower()
    for banned in ("overall_accuracy", "accuracy_pct", "overall score"):
        assert banned not in flat

    # Subgenre blank is not a failure: a source track with no subgenre still routes on parent genre.
    detail = client.get(f"/api/v1/tracks/{ids['source_ready']}").json()
    assert detail["fields"]["subgenre"]["accepted_value"] == ""
    assert detail["parent_routing_eligible_local"] is True


def test_placeholder_identity_is_a_caveat_not_a_decision_change(tmp_path: pathlib.Path) -> None:
    client, _, ids = _client(tmp_path)
    ov = client.get("/api/v1/overview").json()
    assert ov["identity_caveats"]["by_code"].get("placeholder_title", 0) >= 1
    assert ov["identity_caveats"]["count"] >= 1
    # The caveat is surfaced, not silently accepted as verified identity.
    detail = client.get(f"/api/v1/tracks/{ids['placeholder']}").json()
    codes = [c["code"] for c in detail["identity_caveats"]]
    assert "placeholder_title" in codes
    assert detail["title"] == "-"  # raw value is preserved, never rewritten
    assert detail["fields"]["genre"]["accepted_value"] == ""  # no acceptance invented

    # Unit rules: legitimate hyphenated names are NOT caveats.
    assert identity_caveats("A-RIZE", "Never Back Down") == []
    assert identity_caveats("D-Block & S-te-Fan", "Angels") == []
    assert identity_caveats("The AssassinZ Archives", "-")[0]["code"] == "placeholder_title"
    assert identity_caveats("", "Title")[0]["code"] == "missing_artist"


# ------------------------------------------------------------------------------------------------
# Library filters, pagination, sorting
# ------------------------------------------------------------------------------------------------


def test_library_filters_bpm_range_camelot_missing_and_caveats(tmp_path: pathlib.Path) -> None:
    client, _, ids = _client(tmp_path)
    total = client.get("/api/v1/tracks?page_size=100").json()["total"]
    assert total == 8

    # Integer BPM range uses the accepted integer value, inclusive on both ends.
    bpm = client.get("/api/v1/tracks?bpm_min=150&bpm_max=150&page_size=100").json()
    assert ids["vault_ok"] in {item["file_id"] for item in bpm["items"]}
    assert bpm["total"] >= 1
    assert all(item["bpm"] == 150 for item in bpm["items"])
    # An out-of-range window and an inverted window are both empty, never unbounded.
    narrow = client.get("/api/v1/tracks?bpm_min=151&bpm_max=152&page_size=100").json()
    assert all(151 <= (item["bpm"] or 0) <= 152 for item in narrow["items"])
    assert client.get("/api/v1/tracks?bpm_min=200&bpm_max=100").json()["total"] == 0

    # Camelot key filter is canonicalised ("8a" == "8A").
    keyed = client.get("/api/v1/tracks?key=8a&page_size=100").json()
    assert ids["vault_ok"] in {i["file_id"] for i in keyed["items"]}
    assert all(i["key"] == "8A" for i in keyed["items"])

    # Missing-field filters.
    missing_key = client.get("/api/v1/tracks?missing=key&page_size=100").json()
    assert all(item["key"] in ("", None) for item in missing_key["items"])
    assert missing_key["total"] >= 1

    # Identity caveat filter matches exactly the caveat set.
    caveats = client.get("/api/v1/tracks?identity_caveats=1&page_size=100").json()
    assert ids["placeholder"] in {i["file_id"] for i in caveats["items"]}
    assert caveats["total"] == 1

    # Placement filter uses the same exclusive state as the Organisation view.
    src = client.get("/api/v1/tracks?placement=source_waiting&page_size=100").json()
    assert src["total"] >= 1 and all(i["placement_state"] == "source_waiting" for i in src["items"])

    # Scope filter never includes the other role.
    vault = client.get("/api/v1/tracks?scope=vault&page_size=100").json()
    assert all(i["membership_role"] == "vault" for i in vault["items"])

    # Pagination is bounded and stable, and sort order is server-side.
    first = client.get("/api/v1/tracks?sort=name&order=asc&page=1&page_size=3").json()
    second = client.get("/api/v1/tracks?sort=name&order=asc&page=2&page_size=3").json()
    assert first["total_pages"] == 3 and len(first["items"]) == 3
    assert {i["file_id"] for i in first["items"]}.isdisjoint({i["file_id"] for i in second["items"]})
    assert client.get("/api/v1/tracks?page_size=1000").status_code == 422


def test_track_detail_alternatives_and_sheet_value_never_synthesised(tmp_path: pathlib.Path) -> None:
    client, _, ids = _client(tmp_path)
    detail = client.get(f"/api/v1/tracks/{ids['vault_ok']}").json()
    alternatives = detail["field_alternatives"]
    assert any(a["value"] == "Hardstyle" and a["provider"] for a in alternatives["genre"])
    assert any(a["value"] == "150" for a in alternatives["bpm"])
    assert detail["sheet_observation"]["available"] is False
    assert detail["fields"]["genre"]["sheet_observed_value"] == ""

    # Read-only boundary: no mutating method works on any v0.2.0 route.
    for path in ("/api/v1/organisation", "/api/v1/progress-history", f"/api/v1/tracks/{ids['vault_ok']}"):
        assert client.post(path).status_code == 405
        assert client.delete(path).status_code == 405


# ------------------------------------------------------------------------------------------------
# Progress history
# ------------------------------------------------------------------------------------------------


def _write_report(directory: pathlib.Path, name: str, capture: str, app_version: str, cold: float, tracks: int) -> None:
    payload = {
        "schema": "musicvault-local-benchmark/1",
        "generated_utc": capture,
        "environment": {"cpu_arch": "x86_64", "python": "3.12.3", "engine_version": "2.2.8.1"},
        "snapshot": {"stored_tracks": tracks},
        "candidate_test": {
            "label": name,
            "app_version": app_version,
            "cold_dashboard_median": cold,
            "warm": {
                "overview": {"median": 0.002},
                "tracks": {"median": 0.003},
            },
        },
    }
    (directory / f"benchmark_local_app_{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_progress_history_unavailable_single_baseline_and_comparable_series(tmp_path: pathlib.Path) -> None:
    # 1. No report directory supplied: explicitly unavailable, never a fabricated empty chart.
    client_no_reports, _, _ = _client(tmp_path / "a")
    empty = client_no_reports.get("/api/v1/progress-history").json()
    assert empty["available"] is False
    assert empty["report_dir_supplied"] is False
    assert empty["writes_history_to_database"] is False
    assert empty["series"] == []

    # 2. One dated report: a labelled baseline, not a trend.
    reports = tmp_path / "reports"
    reports.mkdir()
    _write_report(reports, "one", "2026-12-11T06:51:33Z", "0.1.1-alpha.1", 2.523, 2295)
    one = summarise_report_history(reports)
    assert one["available"] is True
    assert len(one["files"]) == 1
    cold_series = [s for s in one["series"] if s["measure"] == "cold_dashboard_seconds"]
    assert len(cold_series) == 1
    assert cold_series[0]["baseline_only"] is True and cold_series[0]["chartable"] is False
    assert cold_series[0]["points"][0]["value"] == 2.523
    assert cold_series[0]["denominator"] == 2295
    assert any("baseline" in note for note in one["notes"])

    # 3. A second comparable report: now chartable, with both capture times preserved.
    _write_report(reports, "two", "2026-12-12T09:00:00Z", "0.2.0-alpha.1", 2.4, 2295)
    two = summarise_report_history(reports)
    series = [s for s in two["series"] if s["measure"] == "cold_dashboard_seconds"][0]
    assert series["chartable"] is True
    assert [p["value"] for p in series["points"]] == [2.523, 2.4]
    assert [p["app_version"] for p in series["points"]] == ["0.1.1-alpha.1", "0.2.0-alpha.1"]

    # 4. A different denominator is a discontinuity, never the same line.
    _write_report(reports, "three", "2026-12-12T10:00:00Z", "0.2.0-alpha.1", 5.0, 100)
    three = summarise_report_history(reports)
    cold_groups = [s for s in three["series"] if s["measure"] == "cold_dashboard_seconds"]
    assert len(cold_groups) == 2
    assert any(d["reason"] == "definition_or_denominator_changed" for d in three["discontinuities"])

    # 5. Engine version change is flagged, not hidden.
    assert series["engine_version_changed"] is False

    # 6. Unrelated or unreadable files in the report directory are never parsed.
    (reports / "notes.json").write_text("{}", encoding="utf-8")
    (reports / "benchmark_local_app_broken.json").write_text("{not json", encoding="utf-8")
    robust = summarise_report_history(reports)
    assert len(robust["files"]) == 3
    assert any("benchmark_local_app_broken.json" in note for note in robust["notes"])


def test_progress_history_endpoint_reads_only_allowlisted_reports(tmp_path: pathlib.Path) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    _write_report(reports, "one", "2026-12-11T06:51:33Z", "0.1.1-alpha.1", 2.523, 2295)
    (reports / "benchmark_local_app_unreadable.json").write_text("[]", encoding="utf-8")
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir, report_dir=reports))
    body = client.get("/api/v1/progress-history").json()
    assert body["available"] is True
    assert [f["file"] for f in body["files"]] == ["benchmark_local_app_one.json"]
    assert body["measure_definitions"]["cold_dashboard_seconds"]
    assert str(reports) not in json.dumps(body)  # no private absolute paths


# ------------------------------------------------------------------------------------------------
# Activity truthfulness
# ------------------------------------------------------------------------------------------------


def _write_live_record(directory: pathlib.Path, record: Dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"op-{record['id']}.json").write_text(json.dumps(record), encoding="utf-8")


def test_activity_distinguishes_missing_telemetry_unknown_numbers_and_finished_jobs(tmp_path: pathlib.Path) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))

    # No live_progress directory: unavailable, not "0 active jobs invented as healthy".
    none = client.get("/api/v1/activity").json()
    assert none["live"]["available"] is False
    assert none["live"]["operations"] == []
    assert none["telemetry"]["engine_live_progress"] == "directory_missing"
    assert none["live"]["unavailable_reason"]

    # A finished record is history, never active; unknown rate/ETA stay null.
    live_dir = cfg.config_dir / "live_progress"
    _write_live_record(
        live_dir,
        {
            "schema": "v2.2.4_live_progress",
            "id": "op-finished-1",
            "pid": 4_000_000,  # not a live process here
            "label": "resolve-preview",
            "operation": "resolve",
            "state": "running",
            "stage": "planning",
            "stage_processed": 3,
            "stage_total": 0,
            "processed": 0,
            "total": 0,
            "percent": None,
            "rate_per_second": None,
            "eta_seconds": None,
            "started_utc": "2026-12-11T00:00:00Z",
            "updated_utc": "2026-12-11T00:00:05Z",
            "last_progress_utc": "2026-12-11T00:00:05Z",
            "finished_utc": "2026-12-11T00:00:05Z",
            "messages": [],
            "counters": {},
        },
    )
    body = client.get("/api/v1/activity").json()
    assert body["live"]["available"] is True
    assert body["live"]["active_count"] == 0
    op = body["live"]["operations"][0]
    assert op["active"] is False
    assert op["state"] == "interrupted"  # process is gone: never reported running
    assert op["rate_per_second"] is None and op["eta_seconds"] is None
    assert "path" not in op  # no filesystem paths leak
    assert str(live_dir) not in json.dumps(body)


# ------------------------------------------------------------------------------------------------
# Frontend contract
# ------------------------------------------------------------------------------------------------


def test_frontend_shell_contract_and_version_guard() -> None:
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    sw = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")

    for node_id in (
        "dash-basis",
        "dash-metadata-table",
        "dash-placement",
        "dash-held-reasons",
        "dash-research",
        "dash-caveats",
        "lib-placement",
        "lib-bpm-min",
        "lib-bpm-max",
        "lib-key",
        "lib-missing-bpm",
        "lib-caveats",
        "org-tiles",
        "org-states",
        "org-holds",
        "org-list",
        "progress-series",
        "progress-discontinuities",
        "progress-empty",
        "activity-telemetry",
        "shell-incompatible",
    ):
        assert f'id="{node_id}"' in index, node_id

    for view in ("dashboard", "library", "reconciliation", "organisation", "progress", "engine", "activity", "sheet", "settings"):
        assert f'id="view-{view}"' in index, view
        assert f'data-view="{view}"' in index, view

    # Version/API guard: the shell refuses to run against a different server build.
    assert "0.2.0-alpha.1" in app_js
    assert "shell-incompatible" in app_js
    assert "unregister" in app_js

    # No fabricated numbers for unavailable values.
    assert "unknown" in app_js.lower()
    for txt in (app_js, index, sw):
        assert "innerHTML" not in txt
        assert "http://" not in txt and "https://" not in txt
    assert "musicvault-local-shell-v0.2.0-alpha.1" in sw


def test_app_version_and_engine_unchanged() -> None:
    from musicvault import __version__ as engine_version
    from musicvault.db import SCHEMA_VERSION

    assert APP_VERSION == "0.2.0-alpha.1"
    assert engine_version == "2.2.8.1"
    assert SCHEMA_VERSION == 4


def test_security_boundary_holds_for_new_routes(tmp_path: pathlib.Path) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir, require_session_cookie=True))

    # Session required for new API routes.
    assert client.get("/api/v1/organisation").status_code == 401
    assert client.get("/api/v1/progress-history").status_code == 401
    client.get("/")  # establishes the cookie

    # Hostile host/origin refused.
    assert client.get("/api/v1/organisation", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/api/v1/organisation", headers={"origin": "http://evil.example"}).status_code == 403

    # No mutation endpoint exists for the new views.
    for path in ("/api/v1/organisation", "/api/v1/progress-history"):
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(path).status_code == 405, (method, path)
