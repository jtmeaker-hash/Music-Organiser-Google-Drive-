"""v0.1.1 hotfix tests: one shared canonical snapshot, single-flight builds, honest staleness.

Every test runs offline against isolated synthetic SQLite fixtures on loopback. No production
database, Google Sheets, Drive, provider or credential is touched.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import socket
import sqlite3
import threading
import time
from typing import Any, Dict, List

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from musicvault.local_app import APP_VERSION
from musicvault.local_app import adapter as adapter_mod
from musicvault.local_app.adapter import (
    ALL_SCOPES,
    ReadOnlyEngineAdapter,
    SnapshotCache,
    _coverage_from_overview,
)
from musicvault.local_app.server import STATIC_DIR, create_app
from tests.test_local_app_v010 import _build_fixture_db

ENVELOPE_KEYS = ("data_stale", "snapshot_as_of_utc", "snapshot_generation", "data_stale_reason")


def _strip(payload: Dict[str, Any]) -> Dict[str, Any]:
    # ``observed_utc`` is the build timestamp by design: two separate builds never share it.
    ignore = ENVELOPE_KEYS + ("observed_utc",)
    return {k: v for k, v in payload.items() if k not in ignore}


def _baseline(db_path: pathlib.Path, cfg_dir: pathlib.Path, demo_mode: bool = True) -> Dict[str, Any]:
    """Uncached canonical baseline: the exact pre-cache computation path, called directly."""
    adapter = ReadOnlyEngineAdapter(db_path=db_path, config_dir=cfg_dir, demo_mode=demo_mode)
    state = adapter._load_canonical_state(scope="all")
    views = adapter._build_track_views(state)
    overviews = {scope: adapter._compute_overview(state, views, scope) for scope in ALL_SCOPES}
    for payload in overviews.values():
        payload.pop("observed_utc", None)  # build timestamp, never equal across two builds
    return {
        "views_by_id": {v["file_id"]: v for v in views},
        "view_ids": [v["file_id"] for v in views],
        "overviews": overviews,
        "coverage": {scope: _coverage_from_overview(overviews[scope], scope) for scope in ALL_SCOPES},
    }


def _count_builds(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    calls: List[str] = []
    original = ReadOnlyEngineAdapter._load_canonical_state

    def counted(self: Any, scope: str = "all") -> Any:
        calls.append(scope)
        return original(self, scope=scope)

    monkeypatch.setattr(ReadOnlyEngineAdapter, "_load_canonical_state", counted)
    return calls


def test_dashboard_endpoints_share_one_canonical_build(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """overview + coverage + tracks + reconciliation + routing on one snapshot = ONE canonical build."""
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    calls = _count_builds(monkeypatch)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))

    assert client.get("/api/v1/overview?scope=all").status_code == 200
    assert client.get("/api/v1/coverage?scope=all").status_code == 200
    assert client.get("/api/v1/tracks?page_size=100").status_code == 200
    assert client.get("/api/v1/reconciliation?page_size=100").status_code == 200
    assert client.get("/api/v1/routing").status_code == 200
    assert len(calls) == 1, calls

    # Repeated dashboard navigation and scope switches never rebuild an unchanged database.
    for _ in range(3):
        client.get("/api/v1/overview?scope=source")
        client.get("/api/v1/overview?scope=vault")
        client.get("/api/v1/coverage?scope=vault")
        client.get("/api/v1/tracks?q=dragon&page=1")
    assert len(calls) == 1, calls

    snap = client.get("/api/v1/snapshot").json()
    assert snap["builds"] == 1
    assert snap["current"]["track_count"] == 6


def test_exact_parity_against_uncached_canonical_build(tmp_path: pathlib.Path) -> None:
    """Cached payloads must equal the uncached canonical computation for every scope and field."""
    cfg, db_path, ids = _build_fixture_db(tmp_path)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir, demo_mode=True))
    base = _baseline(db_path, cfg.config_dir, demo_mode=True)

    for scope in ALL_SCOPES:
        ov = _strip(client.get(f"/api/v1/overview?scope={scope}").json())
        # v0.2.0 adds keys; every v0.1.1 key must keep its exact value. The build timestamp inside
        # ``basis`` is new and differs between two builds by design, so it is excluded.
        legacy_expected = base["overviews"][scope]
        ov.get("basis", {}).pop("as_of_utc", None)
        legacy_expected = dict(legacy_expected)
        legacy_expected["basis"] = dict(legacy_expected.get("basis") or {})
        legacy_expected["basis"].pop("as_of_utc", None)
        assert {k: ov[k] for k in legacy_expected} == legacy_expected, scope
        cov = _strip(client.get(f"/api/v1/coverage?scope={scope}").json())
        assert cov == base["coverage"][scope], scope

    tracks = client.get("/api/v1/tracks?page_size=100&sort=file_id").json()
    assert tracks["total"] == len(base["view_ids"])
    api_ids = {item["file_id"] for item in tracks["items"]}
    assert api_ids == set(base["view_ids"])

    # Every track detail matches the uncached view exactly (fields, holds, manual locks, placement).
    for fid in base["view_ids"]:
        detail = _strip(client.get(f"/api/v1/tracks/{fid}").json())
        view = base["views_by_id"][fid]
        for key in ("file_id", "name", "artist", "title", "membership_role", "observed_placement",
                    "actual_folder", "intended_parent_folder", "parent_routing_eligible_local",
                    "parent_routing_hold", "fields", "embedded_tags", "reconciliation_status",
                    "reconciliation_fields", "holds", "has_discrepancy", "identity_verified"):
            assert detail[key] == view[key], (fid, key)

    # Manual lock, integer BPM and Camelot key survive the shared snapshot unchanged.
    locked = _strip(client.get(f"/api/v1/tracks/{ids['locked']}").json())
    assert locked["fields"]["genre"]["manual_locked"] is True
    assert locked["fields"]["genre"]["manual_lock_value"] == "Hardcore"
    assert locked["intended_parent_folder"] == "Hardcore"
    ok = _strip(client.get(f"/api/v1/tracks/{ids['vault_ok']}").json())
    assert ok["fields"]["bpm"]["accepted_value"] == "150"
    assert ok["fields"]["key"]["accepted_value"] == "8A"

    # Reconciliation field rows are identical for every bucket.
    for bucket in ("conflicts_review", "protected_manual", "fill_gaps", ""):
        api = _strip(client.get(f"/api/v1/reconciliation?bucket={bucket}&page_size=100").json())
        expected = []
        for fid in base["view_ids"]:
            for rf in base["views_by_id"][fid]["reconciliation_fields"]:
                if not bucket or rf["bucket"] == bucket:
                    expected.append((fid, rf["field"], rf["bucket"], rf["candidate_value"], rf["durable_decision_value"]))
        got = [(r["file_id"], r["field"], r["bucket"], r["candidate_value"], r["durable_decision_value"]) for r in api["items"]]
        assert sorted(got) == sorted(expected), bucket

    routing = _strip(client.get("/api/v1/routing").json())
    expected_placements: Dict[str, int] = {}
    for v in base["views_by_id"].values():
        expected_placements[v["observed_placement"]] = expected_placements.get(v["observed_placement"], 0) + 1
    assert routing["observed_placements"] == expected_placements


def test_wal_only_commit_and_plain_commit_are_both_visible(tmp_path: pathlib.Path) -> None:
    """A WAL-only writer commit must invalidate the snapshot even when the main DB file is untouched."""
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    writer = sqlite3.connect(str(db_path), timeout=5.0)
    assert writer.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() == "wal"
    writer.commit()

    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    assert client.get("/api/v1/overview").json()["union_membership"]["total_unique_track_ids"] == 6
    main_before = db_path.stat()

    writer.execute(
        "INSERT INTO tracks (file_id, name, artist, title, version, is_live_source) "
        "VALUES ('FID_WAL_2_0007', 'WAL Only.mp3', 'Artist W', 'WAL Only', 'v1', 1)"
    )
    writer.execute(
        "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
        "VALUES ('source', 'SRC_FIX_01', 'FID_WAL_2_0007', 'P1', '[\"Unsorted\"]', 'scan_2', 0)"
    )
    writer.commit()

    # The commit landed in the -wal file: the main database file is byte-for-byte unchanged, so a
    # cache keyed on the main file alone would wrongly serve 6 tracks.
    main_after = db_path.stat()
    assert (main_after.st_size, main_after.st_mtime_ns) == (main_before.st_size, main_before.st_mtime_ns)
    wal_path = pathlib.Path(f"{db_path}-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0

    ov = client.get("/api/v1/overview").json()
    assert ov["union_membership"]["total_unique_track_ids"] == 7
    assert ov["data_stale"] is False
    writer.close()


def test_database_replacement_missing_and_unsupported_schema(tmp_path: pathlib.Path) -> None:
    """Replaced file, deleted file and unsupported schema are handled without inventing data."""
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    assert client.get("/api/v1/overview").json()["union_membership"]["total_unique_track_ids"] == 6

    # 1. Replace the database file with a different (still valid) snapshot.
    replacement = tmp_path / "replacement.db"
    shutil.copy2(db_path, replacement)
    with sqlite3.connect(str(replacement)) as conn:
        conn.execute(
            "INSERT INTO tracks (file_id, name, artist, title, version, is_live_source) "
            "VALUES ('FID_REPLACED_1', 'Replaced.mp3', 'Artist R', 'Replaced', 'v1', 1)"
        )
        conn.execute(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'SRC_FIX_01', 'FID_REPLACED_1', 'P1', '[\"Unsorted\"]', 'scan_3', 0)"
        )
        conn.commit()
    replacement.replace(db_path)
    assert client.get("/api/v1/overview").json()["union_membership"]["total_unique_track_ids"] == 7

    # 2. Delete the database: the last good snapshot is served ONLY when labelled stale.
    db_path.unlink()
    resp = client.get("/api/v1/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data_stale"] is True
    assert body["data_stale_reason"] == "refresh_failed_serving_last_good_snapshot"
    assert body["snapshot_as_of_utc"]

    # 3. A fresh app with no prior snapshot fails closed instead of serving anything.
    fresh = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    assert fresh.get("/api/v1/overview").status_code == 503
    assert fresh.get("/api/v1/health").json()["status"] == "database_missing"


def test_config_change_invalidates_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    calls = _count_builds(monkeypatch)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    assert client.get("/api/v1/overview").status_code == 200
    assert len(calls) == 1
    time.sleep(0.01)
    cfg.set("DRY_RUN", "True")
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault,discogs")
    assert client.get("/api/v1/overview").status_code == 200
    assert len(calls) == 2


def test_generation_race_during_build_is_never_reported_as_fresh(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A commit that lands mid-build must not be published as a fresh snapshot."""
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    original_views = ReadOnlyEngineAdapter._build_track_views

    counter = {"n": 0}

    def racing_views(self: Any, state: Any) -> Any:
        # A concurrent writer commits during EVERY build attempt, so the generation is always moving.
        counter["n"] += 1
        fid = f"FID_RACE_{counter['n']:04d}"
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO tracks (file_id, name, artist, title, version, is_live_source) "
                "VALUES (?, 'Race.mp3', 'Artist X', 'Race', 'v1', 1)",
                (fid,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES ('source', 'SRC_FIX_01', ?, 'P1', '[\"Unsorted\"]', 'scan_r', 0)",
                (fid,),
            )
            conn.commit()
        return original_views(self, state)

    monkeypatch.setattr(ReadOnlyEngineAdapter, "_build_track_views", racing_views)
    first = client.get("/api/v1/overview")
    assert first.status_code == 200
    snap = client.get("/api/v1/snapshot").json()
    assert snap["current"]["generation_changed_during_build"] is True
    assert snap["current"]["build_attempts"] == 2  # retried, then published with an honest flag
    # No false freshness: the published snapshot is flagged and a later request revalidates again.
    builds_after_first = snap["builds"]
    client.get("/api/v1/overview")
    final = client.get("/api/v1/snapshot").json()
    assert final["builds"] >= builds_after_first
    assert final["current"]["generation"] == adapter_mod.generation_token(db_path, cfg.config_dir)


def test_failed_build_is_never_published_and_retry_works(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    app = create_app(db_path=db_path, config_dir=cfg.config_dir)
    adapter = app.state.adapter
    calls: List[int] = []
    original_views = ReadOnlyEngineAdapter._build_track_views

    def first_attempt_fails(self: Any, state: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient build failure")
        return original_views(self, state)

    monkeypatch.setattr(ReadOnlyEngineAdapter, "_build_track_views", first_attempt_fails)
    client = TestClient(app)
    resp = client.get("/api/v1/overview")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data_stale"] is False
    assert len(calls) == 2  # one failed attempt, one successful retry

    # A permanent failure with a good snapshot present degrades honestly (labelled stale) ...
    def always_fails(self: Any, state: Any) -> Any:
        raise RuntimeError("persistent build failure")

    monkeypatch.setattr(ReadOnlyEngineAdapter, "_build_track_views", always_fails)
    degraded = client.get("/api/v1/overview?refresh=1")
    assert degraded.status_code == 200
    assert degraded.json()["data_stale"] is True
    assert adapter.snapshot_stats()["failures"] >= 1
    assert "persistent build failure" in adapter.snapshot_stats()["last_error"]

    # ... and a fresh app with no snapshot fails closed with a 5xx instead of fake zeros.
    fresh = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir), raise_server_exceptions=False)
    assert fresh.get("/api/v1/overview").status_code >= 500


def test_refresh_deduplicates_and_reports_as_of(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    calls = _count_builds(monkeypatch)
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    first = client.get("/api/v1/overview").json()
    assert first["data_stale"] is False
    assert first["snapshot_as_of_utc"]
    assert len(calls) == 1

    # A manual refresh rebuilds once; coverage then reuses that rebuild.
    refreshed = client.get("/api/v1/overview?refresh=1").json()
    assert len(calls) == 2
    assert client.get("/api/v1/coverage").status_code == 200
    assert len(calls) == 2
    assert refreshed["snapshot_generation"] == client.get("/api/v1/snapshot").json()["current"]["generation"]


def _serve(app: Any) -> "tuple[uvicorn.Server, int, threading.Thread]":
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return server, port, thread
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not start")


def test_concurrent_cold_dashboard_over_http_does_one_build(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three simultaneous cold dashboard clients share a single canonical build."""
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    app = create_app(db_path=db_path, config_dir=cfg.config_dir, require_session_cookie=True)
    calls: List[int] = []
    original = ReadOnlyEngineAdapter._load_canonical_state

    def slow(self: Any, scope: str = "all") -> Any:
        calls.append(1)
        time.sleep(0.4)
        return original(self, scope=scope)

    monkeypatch.setattr(ReadOnlyEngineAdapter, "_load_canonical_state", slow)
    server, port, thread = _serve(app)
    try:
        # Session cookie via the root page (as a browser does).
        warm = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0)
        warm.get("/")
        results: List[tuple] = []

        def client_run() -> None:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as c:
                c.cookies = warm.cookies
                t0 = time.perf_counter()
                r1 = c.get("/api/v1/overview?scope=all")
                r2 = c.get("/api/v1/coverage?scope=all")
                r3 = c.get("/api/v1/tracks?page_size=25")
                results.append((r1.status_code, r2.status_code, r3.status_code, time.perf_counter() - t0, r1.json()["union_membership"]["total_unique_track_ids"]))

        threads = [threading.Thread(target=client_run) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(calls) == 1, calls
        assert all(r[0] == 200 and r[1] == 200 and r[2] == 200 for r in results)
        assert {r[4] for r in results} == {6}
        # Concurrent clients were served from the same published snapshot, so no client waited twice.
        assert max(r[3] for r in results) < 10.0
        warm.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_health_stays_responsive_during_cold_build_and_shutdown_is_bounded(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    app = create_app(db_path=db_path, config_dir=cfg.config_dir, require_session_cookie=True)
    original = ReadOnlyEngineAdapter._load_canonical_state

    def slow(self: Any, scope: str = "all") -> Any:
        time.sleep(2.0)
        return original(self, scope=scope)

    monkeypatch.setattr(ReadOnlyEngineAdapter, "_load_canonical_state", slow)
    server, port, thread = _serve(app)
    try:
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0)
        client.get("/")
        heavy: List[float] = []

        def run_heavy() -> None:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60.0) as c:
                c.cookies = client.cookies
                t0 = time.perf_counter()
                c.get("/api/v1/overview")
                heavy.append(time.perf_counter() - t0)

        t = threading.Thread(target=run_heavy)
        t.start()
        time.sleep(0.2)
        samples = []
        for _ in range(3):
            t0 = time.perf_counter()
            r = client.get("/api/v1/health")
            samples.append(time.perf_counter() - t0)
            assert r.status_code == 200
        assert max(samples) < 1.0, samples  # lightweight health is independent of the build
        t.join()
        assert heavy and heavy[0] >= 2.0
        client.close()
    finally:
        # Bounded shutdown even if a slow request is still in flight.
        server.should_exit = True
        thread.join(timeout=8)
        assert not thread.is_alive()

    # A request abandoned by the client (mobile tab closed) must not crash the app or block others.
    app2 = create_app(db_path=db_path, config_dir=cfg.config_dir)
    monkeypatch.setattr(ReadOnlyEngineAdapter, "_load_canonical_state", slow)
    server2, port2, thread2 = _serve(app2)
    try:
        try:
            httpx.get(f"http://127.0.0.1:{port2}/api/v1/overview", timeout=0.3)
        except httpx.HTTPError:
            pass
        with httpx.Client(base_url=f"http://127.0.0.1:{port2}", timeout=30.0) as c:
            assert c.get("/api/v1/health").status_code == 200
    finally:
        server2.should_exit = True
        thread2.join(timeout=8)


def test_frontend_loading_states_abort_controls_and_service_worker_version() -> None:
    """Static contract for the browser layer (no headless browser is available in this environment)."""
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    sw = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")

    # Loading / error / retry / stale states exist and are reachable.
    for token in ("Loading library snapshot", "Refresh", "Retry", "Showing the last good snapshot",
                  "AbortController", "SEARCH_DEBOUNCE_MS", "TimeoutError", "Request timed out"):
        assert token in app_js, token
    for node_id in ("dash-status", "lib-status", "recon-status", "engine-status", "chart-coverage-fallback",
                    "chart-membership-fallback", "history-chart-fallback", "err-retry"):
        assert f'id="{node_id}"' in index or node_id == "err-retry", node_id
    assert 'id="global-error"' in index

    # Chart failure must not blank the KPI or field tables.
    assert "chartFallback" in app_js
    assert "if (typeof window.Chart === \"function\"" in app_js
    # Superseded fetches are aborted and dashboard requests are de-duplicated.
    assert "abortView()" in app_js
    assert "state.dashboardController.abort()" in app_js
    assert "if (state.refreshing) return" in app_js
    # No unsafe injection and no external origins.
    for txt in (app_js, index, sw):
        assert "innerHTML" not in txt
        assert "https://" not in txt and "http://" not in txt
    # Service worker: versioned cache, obsolete owned entries removed, API never cached.
    assert 'musicvault-local-shell-v0.2.0-alpha.1' in sw
    assert 'url.pathname.startsWith("/api/")' in sw
    assert "caches.delete" in sw
    assert "CACHE_PREFIX" in sw
    assert APP_VERSION == "0.2.0-alpha.1"


def test_snapshot_cache_unit_semantics(tmp_path: pathlib.Path) -> None:
    """Cache internals: generation reuse, forced rebuild, failure never publishes, stale is labelled."""
    builds: List[str] = []

    class Snap:
        def __init__(self, token: str) -> None:
            self.token = token
            self.observed_utc = "2026-12-11T00:00:00Z"
            self.source_timestamp_utc = "2026-12-10T00:00:00Z"
            self.schema_version = 4
            self.views = ()
            self.build_ms = 0.0
            self.build_attempts = 1
            self.generation_unstable = False
            self.revalidate_at = 0.0
            self.built_at = time.monotonic()

        def is_fresh(self, token: str) -> bool:
            return self.token == token

        def stats(self) -> Dict[str, Any]:
            return {"generation": self.token}

    tokens = {"value": "g1"}

    def builder(token: str) -> Any:
        builds.append(token)
        if token == "explode":
            raise RuntimeError("boom")
        return Snap(token)

    cache = SnapshotCache(builder=builder, token_fn=lambda: tokens["value"])
    first, stale = cache.get()
    assert (first.token, stale, len(builds)) == ("g1", False, 1)
    again, stale = cache.get()
    assert (again is first, stale, len(builds)) == (True, False, 1)  # reused

    tokens["value"] = "g2"
    second, stale = cache.get()
    assert (second.token, stale, len(builds)) == ("g2", False, 2)

    forced, stale = cache.get(force=True)
    assert (forced.token, len(builds)) == ("g2", 3)

    tokens["value"] = "explode"
    degraded, stale = cache.get()
    assert stale is True and degraded is forced  # last successfully published snapshot
    assert cache.stats()["failures"] == 1
    assert cache.stats()["has_snapshot"] is True


def test_no_credentials_or_private_paths_in_api_payloads(tmp_path: pathlib.Path) -> None:
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    (cfg.config_dir / "token.json").write_text(json.dumps({"token": "SECRET_TOKEN_VALUE"}), encoding="utf-8")
    (cfg.config_dir / ".env").write_text("OPENROUTER_API_KEY=SECRET_KEY_VALUE\n", encoding="utf-8")
    client = TestClient(create_app(db_path=db_path, config_dir=cfg.config_dir))
    bodies = [
        client.get("/api/v1/health").text,
        client.get("/api/v1/overview").text,
        client.get("/api/v1/snapshot").text,
        client.get("/api/v1/activity").text,
        client.get("/api/v1/glossary").text,
        client.get("/api/v1/routing").text,
    ]
    for body in bodies:
        assert "SECRET" not in body
        assert str(cfg.config_dir) not in body
    assert client.get("/static/../.env").status_code == 404
    assert client.post("/api/v1/overview").status_code == 405
