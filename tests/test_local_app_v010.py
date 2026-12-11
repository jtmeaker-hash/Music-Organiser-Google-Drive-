"""Comprehensive read-only, parity, security, WAL & packaging tests for MusicVault Local v0.1.0 Alpha.

All tests run 100% offline against isolated synthetic SQLite fixtures with zero cloud calls
and zero production mutations.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
from typing import Any, Dict, List, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from musicvault import __version__ as ENGINE_VERSION
from musicvault.config import Config
from musicvault.core.authority_contract import track_authority
from musicvault.core.library_authority import load_authority_records
from musicvault.db import Database
from musicvault.local_app import APP_VERSION
from musicvault.local_app.adapter import ReadOnlyEngineAdapter, open_readonly_sqlite
from musicvault.local_app.server import STATIC_DIR, create_app, main as local_app_main
from musicvault.models import Candidate, Track, TrackMetadata


def _build_fixture_db(tmp_path: pathlib.Path) -> Tuple[Config, pathlib.Path, Dict[str, str]]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(config_dir=cfg_dir)
    cfg.set("DRY_RUN", "True")
    cfg.set("SOURCE_FOLDER_ID", "SRC_FIX_01")
    cfg.set("VAULT_FOLDER_ID", "VLT_FIX_01")
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,hdrr")
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault")
    db = Database(cfg.db_path)

    ids = {
        "vault_ok": "FID_VAULT_OK_0001",
        "vault_wrong": "FID_VAULT_BAD_002",
        "source_ready": "FID_SRC_READY_003",
        "overlap": "FID_OVERLAP_00004",
        "locked": "FID_LOCKED_000005",
        "xss": "FID_XSS_TEST_0006",
    }

    def _ins(
        fid: str,
        name: str,
        artist: str,
        title: str,
        role: str,
        path: List[str],
        cands: Sequence[Candidate] = (),
        emb_bpm: Any = None,
        emb_key: Any = None,
        emb_genre: Any = None,
        isrc: str = "",
    ) -> None:
        t = Track(
            file_id=fid,
            name=name,
            size=8_000_000,
            md5=f"md5_{fid}",
            modified_time="2026-12-01T00:00:00Z",
            parent_id="P1",
            metadata=TrackMetadata(
                version="v1",
                artist=artist,
                title=title,
                duration=210.0,
                isrc=isrc,
                embedded_bpm=emb_bpm,
                embedded_key=emb_key,
                embedded_genre=emb_genre,
            ),
            is_live_source=(role == "source"),
        )
        db.save_track(t)
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES (?, ?, ?, 'P1', ?, 'scan_1', 0)",
                (role, "SRC_FIX_01" if role == "source" else "VLT_FIX_01", fid, json.dumps(path)),
            )
            conn.commit()
        if cands:
            for c in cands:
                c.content_version = "v1"
            db.save_candidates(fid, list(cands), content_version="v1")

    hs_cands = [
        Candidate(
            provider="MusicBrainz",
            source_family="musicbrainz",
            title="Dragonborn",
            artists=["Headhunterz"],
            duration=210.0,
            isrc="NL1000000001",
            bpm=150.0,
            key="8A",
            genre=["Hardstyle"],
            verification="ISRC supported",
            match_confidence=0.98,
        ),
        Candidate(
            provider="Discogs release",
            source_family="discogs",
            title="Dragonborn",
            artists=["Headhunterz"],
            duration=210.0,
            genre=["Hardstyle"],
            verification="Duration supported",
            match_confidence=0.96,
        ),
    ]
    _ins(ids["vault_ok"], "Headhunterz - Dragonborn.mp3", "Headhunterz", "Dragonborn", "destination", ["Hardstyle"], hs_cands, emb_bpm="150", emb_key="8A", emb_genre="Hardstyle", isrc="NL1000000001")
    _ins(ids["vault_wrong"], "Wildstylez - Encore.mp3", "Wildstylez", "Encore", "destination", ["Techno"], hs_cands, emb_genre="Hardstyle", isrc="NL1000000001")
    _ins(ids["source_ready"], "Sub Zero Project - Halo.mp3", "Sub Zero Project", "Halo", "source", ["Unsorted"], hs_cands, isrc="NL1000000001")
    _ins(ids["overlap"], "Overlap Track.mp3", "Artist O", "Overlap Track", "source", ["Unsorted"])
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('destination', 'VLT_FIX_01', ?, 'P2', '[\"Hardstyle\"]', 'scan_1', 0)",
            (ids["overlap"],),
        )
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, 'genre', 'Hardstyle', 'HIGH', 'HIGH_LOCKED', 'verified', '2026-12-10T00:00:00Z')",
            (ids["vault_ok"],),
        )
        conn.execute(
            "INSERT INTO scan_runs (scan_id, source_folder_id, started_utc, completed_utc, status, seen_count) "
            "VALUES (1, 'SRC_FIX_01', '2026-12-10T00:00:00Z', '2026-12-10T00:01:00Z', 'completed', 6)"
        )
        conn.commit()

    _ins(ids["locked"], "Locked Track.mp3", "Artist L", "Locked Track", "destination", ["Hardcore"], hs_cands, isrc="NL1000000001")
    db.set_manual_field_lock(ids["locked"], "genre", "Hardcore", source="manual", note="owner lock")

    _ins(ids["xss"], "<script>alert(1)</script>.mp3", "<img src=x onerror=alert(1)>", "Safe Title", "source", ["Unsorted"])

    return cfg, cfg.db_path, ids


def test_readonly_sqlite_refusal_missing_db_and_unsupported_schema(tmp_path: pathlib.Path) -> None:
    """Proves engine-level read-only enforcement, zero create-on-missing, and fail-closed schema checks."""
    missing_db = tmp_path / "does_not_exist.db"
    app_missing = create_app(db_path=missing_db, config_dir=tmp_path)
    client_m = TestClient(app_missing)
    h = client_m.get("/api/v1/health").json()
    assert h["status"] == "database_missing"
    assert not missing_db.exists()  # NEVER creates a missing DB!
    assert client_m.get("/api/v1/overview").status_code == 503
    assert not missing_db.exists()

    # Unsupported schema fails closed
    bad_schema_db = tmp_path / "bad_schema.db"
    c = sqlite3.connect(str(bad_schema_db))
    c.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
    c.execute("INSERT INTO schema_migrations (version) VALUES (99)")
    c.commit()
    c.close()
    app_bad = create_app(db_path=bad_schema_db, config_dir=tmp_path)
    client_b = TestClient(app_bad)
    assert client_b.get("/api/v1/health").json()["status"] == "schema_unsupported"
    assert client_b.get("/api/v1/overview").status_code == 400

    # Accidental write via open_readonly_sqlite raises OperationalError!
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    ro_conn = open_readonly_sqlite(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("CREATE TABLE evil (x INT)")
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("DELETE FROM tracks")
    finally:
        ro_conn.close()


def test_exact_engine_parity_denominators_reconciliation_routing_and_zero_db_mutation(tmp_path: pathlib.Path) -> None:
    """Asserts exact set equality between /api/v1 responses and canonical engine load_authority_records + byte-for-byte DB invariance."""
    cfg, db_path, ids = _build_fixture_db(tmp_path)
    pre_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    app = create_app(db_path=db_path, config_dir=cfg.config_dir, demo_mode=True)
    client = TestClient(app)

    # Canonical engine baseline on exact same read-only DB
    ro_db = Database(db_path, initialize=False, read_only=True)
    canon = load_authority_records(ro_db, cfg, scope="all")
    canon_ids = {str(t["file_id"]) for t in canon["tracks"]}
    canon_parent_ready = {
        str(t["file_id"]) for t in canon["tracks"] if track_authority(t)["parent_routing_eligible"]
    }

    # Health & overview parity
    health = client.get("/api/v1/health").json()
    assert health["status"] == "ok"
    assert health["app_version"] == APP_VERSION
    assert health["engine_version"] == ENGINE_VERSION
    assert health["read_only"] is True
    assert health["demo_mode"] is True

    ov = client.get("/api/v1/overview").json()
    assert ov["union_membership"]["total_unique_track_ids"] == len(canon_ids) == 6
    assert ov["union_membership"]["vault_only"] == 3
    assert ov["union_membership"]["source_only"] == 2
    assert ov["union_membership"]["overlap_conflict"] == 1
    assert ov["parent_routing"]["eligible_local_count"] == len(canon_parent_ready)
    assert ov["parent_routing"]["live_executable_ready_count"] is None  # unavailable != 0!
    assert ov["per_field_coverage"]["genre"]["sheet_synced_count"] is None

    # Exact-ID set equality on /api/v1/tracks
    tr = client.get("/api/v1/tracks?page_size=100").json()
    api_ids = {it["file_id"] for it in tr["items"]}
    assert api_ids == canon_ids

    # Exact-ID drilldown for routing_ready=true matches canonical engine set!
    tr_ready = client.get("/api/v1/tracks?routing_ready=true&page_size=100").json()
    assert {it["file_id"] for it in tr_ready["items"]} == canon_parent_ready

    # Exact-ID drilldown for overlap conflict
    tr_conf = client.get("/api/v1/tracks?membership=conflict").json()
    assert [it["file_id"] for it in tr_conf["items"]] == [ids["overlap"]]

    # Track detail for locked track preserves manual lock, intended parent folder, and integer BPM/Camelot
    det_lock = client.get(f"/api/v1/tracks/{ids['locked']}").json()
    assert det_lock["fields"]["genre"]["manual_locked"] is True
    assert det_lock["fields"]["genre"]["manual_lock_value"] == "Hardcore"
    assert det_lock["intended_parent_folder"] == "Hardcore"
    assert det_lock["observed_placement"] == "vault_correct_parent"
    det_ok = client.get(f"/api/v1/tracks/{ids['vault_ok']}").json()
    assert det_ok["fields"]["bpm"]["accepted_value"] == "150"
    assert det_ok["fields"]["key"]["accepted_value"] == "8A"

    # Reconciliation endpoint explicitly separates Vault tracks, protected_manual, and unavailable live Sheet
    recon = client.get("/api/v1/reconciliation?page_size=100").json()
    assert recon["live_sheet_observed"] is False
    assert recon["canonical_v229_legacy_reconciliation_available"] is False
    assert recon["bucket_counts"].get("protected_manual", 0) >= 1
    rec_one = client.get(f"/api/v1/reconciliation/{ids['locked']}").json()
    assert any(f["field"] == "genre" and f["bucket"] == "protected_manual" for f in rec_one["fields"])

    # Routing separates initial Source vs corrective Vault moves
    rt = client.get("/api/v1/routing").json()
    assert rt["executable_in_alpha"] is False
    assert rt["observed_placements"].get("vault_wrong_parent", 0) == 1
    assert rt["observed_placements"].get("vault_correct_parent", 0) == 2
    assert ids["vault_wrong"] in rt["corrective_sample_ids"]
    assert ids["source_ready"] in rt["initial_sample_ids"]

    # Sheet status, history, activity, glossary
    assert client.get("/api/v1/sheet-status").json()["live_sheet_read_available"] is False
    hist = client.get("/api/v1/history").json()
    assert hist["has_history"] is True
    assert len(hist["snapshots"]) == 1
    act = client.get("/api/v1/activity").json()
    assert any(r["normalized_state"] == "finished" for r in act["persisted_runs"])
    assert client.get("/api/v1/glossary").status_code == 200

    # Verify byte-for-byte DB invariance across ALL API requests!
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == pre_sha


def test_wal_concurrent_writer_visibility_without_blocking(tmp_path: pathlib.Path) -> None:
    """Verifies WAL mode concurrent writer commits are immediately visible to read-only API calls without locks."""
    cfg, db_path, _ = _build_fixture_db(tmp_path)
    writer = sqlite3.connect(str(db_path), timeout=5.0)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.commit()

    app = create_app(db_path=db_path, config_dir=cfg.config_dir)
    client = TestClient(app)
    assert client.get("/api/v1/overview").json()["union_membership"]["total_unique_track_ids"] == 6

    # Concurrent writer inserts a 7th track while API reader exists
    writer.execute(
        "INSERT INTO tracks (file_id, name, artist, title, version, is_live_source) "
        "VALUES ('FID_WAL_NEW_0007', 'WAL Track.mp3', 'Artist W', 'WAL Track', 'v1', 1)"
    )
    writer.execute(
        "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
        "VALUES ('source', 'SRC_FIX_01', 'FID_WAL_NEW_0007', 'P1', '[\"Unsorted\"]', 'scan_2', 0)"
    )
    writer.commit()

    assert client.get("/api/v1/overview").json()["union_membership"]["total_unique_track_ids"] == 7
    writer.close()


def test_security_host_origin_methods_traversal_csp_session_assets_and_cli(tmp_path: pathlib.Path) -> None:
    """Pins Host/Origin guards, 405 on mutations, traversal refusal, CSP/cache headers, session cookie, zero CDN, and CLI guards."""
    cfg, db_path, ids = _build_fixture_db(tmp_path)
    app = create_app(db_path=db_path, config_dir=cfg.config_dir, require_session_cookie=True)
    client = TestClient(app)

    # 1. Hostile Host header -> 403
    assert client.get("/api/v1/health", headers={"host": "evil.attacker.com"}).status_code == 403

    # 2. Cross-origin Origin header -> 403
    assert client.get("/api/v1/health", headers={"origin": "https://evil.attacker.com"}).status_code == 403

    # 3. ALL mutating HTTP methods -> 405
    for meth in ("post", "put", "patch", "delete"):
        assert getattr(client, meth)("/api/v1/tracks").status_code == 405

    # 4. Session cookie required on /api/* when enabled -> 401 before GET /, 200 after GET /
    assert client.get("/api/v1/health").status_code == 401
    r_root = client.get("/")
    assert r_root.status_code == 200
    assert "Content-Security-Policy" in r_root.headers
    assert "default-src 'self'" in r_root.headers["Content-Security-Policy"]
    assert r_root.headers["X-Frame-Options"] == "DENY"
    assert r_root.headers["X-Content-Type-Options"] == "nosniff"

    r_api = client.get("/api/v1/health")
    assert r_api.status_code == 200
    assert "no-store" in r_api.headers["Cache-Control"]

    # 5. Path traversal / secret files refused (404)
    for bad_path in (
        "/static/../server.py",
        "/static/../../.env",
        "/static/.env",
        "/static/token.json",
        "/static/musicvault.db",
    ):
        assert client.get(bad_path).status_code == 404

    # 6. Packaged static assets served cleanly with ZERO external CDN URLs
    assert client.get("/static/vendor/chart.umd.min.js").status_code == 200
    assert client.get("/manifest.webmanifest").status_code == 200
    sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert 'url.pathname.startsWith("/api/")' in sw_resp.text  # never caches API!

    for asset in ("index.html", "styles.css", "app.js", "sw.js"):
        txt = (STATIC_DIR / asset).read_text(encoding="utf-8")
        assert "https://" not in txt and "http://" not in txt, f"External URL found in {asset}"
        assert "innerHTML" not in txt, f"Unsafe innerHTML found in {asset}"

    # 7. CLI guards: non-loopback host refused, missing DB refused
    assert local_app_main(["--db", str(db_path), "--host", "0.0.0.0"]) == 2
    assert local_app_main(["--db", str(tmp_path / "missing.db")]) == 2


def test_reconciliation_edge_cases_and_optional_subgenre_acoustic_non_blocking(tmp_path: pathlib.Path) -> None:
    """Tests unresolved conflict bucket, unknown legacy provenance, optional subgenre/acoustic non-blocking, pagination & sort."""
    cfg, db_path, ids = _build_fixture_db(tmp_path)
    db = Database(db_path)

    # 1. Track with ONLY parent genre (no subgenre, no bpm, no key, no acoustic) -> parent routing STILL eligible!
    parent_only_id = "FID_PARENT_ONLY_008"
    db.save_track(
        Track(
            file_id=parent_only_id,
            name="Parent Only.mp3",
            size=5_000_000,
            md5="md5_po",
            modified_time="2026-12-01T00:00:00Z",
            parent_id="P1",
            metadata=TrackMetadata(version="v1", artist="Artist P", title="Parent Only", duration=200.0, isrc="NL9000000008"),
            is_live_source=True,
        )
    )
    db.save_candidates(
        parent_only_id,
        [
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Parent Only",
                artists=["Artist P"],
                duration=200.0,
                isrc="NL9000000008",
                genre=["Hardstyle"],
                verification="ISRC supported",
                match_confidence=0.98,
                content_version="v1",
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Parent Only",
                artists=["Artist P"],
                duration=200.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence=0.95,
                content_version="v1",
            ),
        ],
        content_version="v1",
    )

    # 2. Track with unknown legacy provenance (embedded tags only, zero candidates)
    legacy_id = "FID_LEGACY_ONLY_009"
    db.save_track(
        Track(
            file_id=legacy_id,
            name="Legacy Unknown.mp3",
            size=5_000_000,
            md5="md5_leg",
            modified_time="2026-12-01T00:00:00Z",
            parent_id="P1",
            metadata=TrackMetadata(
                version="v1",
                artist="Legacy Artist",
                title="Legacy Track",
                duration=200.0,
                embedded_bpm="140",
                embedded_key="9A",
                embedded_genre="Trance",
            ),
            is_live_source=False,
        )
    )

    # 3. Track with explicit unresolved conflict in metadata_conflicts
    conflict_id = "FID_CONFLICT_0010"
    db.save_track(
        Track(
            file_id=conflict_id,
            name="Conflict Track.mp3",
            size=5_000_000,
            md5="md5_cf",
            modified_time="2026-12-01T00:00:00Z",
            parent_id="P1",
            metadata=TrackMetadata(version="v1", artist="Artist C", title="Conflict Track", duration=200.0, isrc="NL9000000010"),
            is_live_source=False,
        )
    )
    with db._get_connection() as conn:
        for fid, role, path in (
            (parent_only_id, "source", '["Unsorted"]'),
            (legacy_id, "destination", '["Trance"]'),
            (conflict_id, "destination", '["Techno"]'),
        ):
            conn.execute(
                "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES (?, ?, ?, 'P1', ?, 'scan_1', 0)",
                (role, "SRC_FIX_01" if role == "source" else "VLT_FIX_01", fid, path),
            )
        conn.execute(
            "INSERT INTO metadata_conflicts (file_id, field_name, existing_value, incoming_value, existing_source, incoming_source, version, created_utc, resolved) "
            "VALUES (?, 'genre', 'Techno', 'Hardstyle', 'musicbrainz', 'discogs', 'v1', '2026-12-10T00:00:00Z', 0)",
            (conflict_id,),
        )
        conn.commit()

    app = create_app(db_path=db_path, config_dir=cfg.config_dir)
    client = TestClient(app)

    # Optional subgenre + missing BPM/Key/acoustic do NOT block independent parent genre routing!
    po_det = client.get(f"/api/v1/tracks/{parent_only_id}").json()
    assert po_det["fields"]["genre"]["accepted_value"] == "Hardstyle"
    assert po_det["fields"]["subgenre"]["accepted_value"] == ""
    assert po_det["fields"]["bpm"]["accepted_value"] == ""
    assert po_det["fields"]["key"]["accepted_value"] == ""
    assert po_det["acoustic_analysis"] is None
    assert po_det["parent_routing_eligible_local"] is True

    # Unknown legacy provenance preserved truthfully (not treated as wrong/low confidence)
    leg_rec = client.get(f"/api/v1/reconciliation/{legacy_id}").json()
    leg_by_field = {f["field"]: f for f in leg_rec["fields"]}
    assert leg_by_field["genre"]["bucket"] == "unknown_legacy_provenance"
    assert leg_by_field["bpm"]["bucket"] == "unknown_legacy_provenance"
    assert leg_by_field["key"]["bucket"] == "unknown_legacy_provenance"

    # Unresolved high-vs-high conflict routed to conflicts_review
    cf_rec = client.get(f"/api/v1/reconciliation/{conflict_id}").json()
    cf_by_field = {f["field"]: f for f in cf_rec["fields"]}
    assert cf_by_field["genre"]["bucket"] == "conflicts_review"

    # Pagination, allowlisted sort, invalid sort fallback, and XSS text safety
    p1 = client.get("/api/v1/tracks?page=1&page_size=3&sort=artist&order=asc").json()
    assert p1["total"] == 9
    assert len(p1["items"]) == 3
    p_bad_sort = client.get("/api/v1/tracks?sort=DROP_TABLE;").json()
    assert p_bad_sort["total"] == 9
    xss_det = client.get(f"/api/v1/tracks/{ids['xss']}").json()
    assert xss_det["name"] == "<script>alert(1)</script>.mp3"


def test_real_uvicorn_localhost_startup_health_and_clean_shutdown(tmp_path: pathlib.Path) -> None:
    """Spawns a real Uvicorn server on 127.0.0.1 ephemeral port and verifies live HTTP health, cookie, assets & shutdown."""
    import socket
    import threading
    import time

    import httpx
    import uvicorn

    cfg, db_path, _ = _build_fixture_db(tmp_path)
    app = create_app(db_path=db_path, config_dir=cfg.config_dir, require_session_cookie=True)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 10.0
        ready = False
        with httpx.Client(base_url=base, timeout=3.0) as http:
            while time.time() < deadline:
                try:
                    r = http.get("/")
                    if r.status_code == 200:
                        ready = True
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            assert ready, "Uvicorn did not become ready on 127.0.0.1"
            h = http.get("/api/v1/health")
            assert h.status_code == 200
            assert h.json()["status"] == "ok"
            assert h.json()["read_only"] is True
            assert http.get("/api/v1/overview").status_code == 200
            assert http.get("/static/vendor/chart.umd.min.js").status_code == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        assert not thread.is_alive()


def test_packaged_static_assets_and_version_discipline() -> None:
    """Verifies engine version/schema untouched and all required offline static assets are packaged."""
    from musicvault.db import SCHEMA_VERSION

    assert ENGINE_VERSION == "2.2.8.1"
    # v0.1.1 hotfix increments only the app version (engine release + schema stay unchanged).
    assert APP_VERSION == "0.1.1-alpha.1"
    assert SCHEMA_VERSION == 4

    required_assets = [
        "index.html",
        "styles.css",
        "app.js",
        "manifest.webmanifest",
        "sw.js",
        "icon.svg",
        "vendor/chart.umd.min.js",
        "vendor/CHARTJS_LICENSE.md",
    ]
    for rel in required_assets:
        p = STATIC_DIR / rel
        assert p.is_file() and p.stat().st_size > 0, f"Missing packaged static asset: {rel}"
