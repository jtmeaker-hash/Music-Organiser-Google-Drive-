"""Regression coverage for MusicVault v3.0.1 research, identity, routing, export and installer repairs."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from musicvault.v3 import V3_PACKAGE_VERSION
from musicvault.v3.config import V3Config
from musicvault.v3.export import (
    ExportError,
    export_diagnostics,
    resolve_results_dir,
    write_exclusive_json,
    write_json_unique,
)
from musicvault.v3.metrics import dashboard_metrics
from musicvault.v3.migrate import migrate_legacy
from musicvault.v3.providers import (
    HDRRProvider,
    HTTPProvider,
    MusicBrainzProvider,
    ProviderError,
    build_default_providers,
    make_provider,
    provider_catalog,
)
from musicvault.v3.research_engine import evaluate_search_result
from musicvault.v3.resolver import (
    SearchResult,
    SourcePermissions,
    StaticSearchProvider,
    direct_search_research,
    resolve_file,
)
from musicvault.v3.schema import V3Database, add_evidence, set_field_decision
from musicvault.v3.service import V3Service, V3ServiceHold
from musicvault.v3.util import extract_version_tokens
from v3_helpers import make_legacy_db


def _fresh_db(tmp_path: Path, name: str = "v3.db") -> tuple[V3Database, Path]:
    path = tmp_path / name
    db = V3Database(path, initialize=True)
    return db, path


def _insert_file(db: V3Database, fid: str, artist: str = "Artist", title: str = "Song", *,
                 md5: str = "", size: int = 100, root_role: str = "source",
                 parent_id: str = "", path: list[str] | None = None,
                 root_id: str = "src-root", membership: str = "active") -> None:
    with db.writer() as conn:
        conn.execute(
            """INSERT INTO files(file_id, file_name, md5, size, embedded_artist, embedded_title,
               membership_status, observed_root_role, observed_parent_id, observed_path)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (fid, f"{fid}.flac", md5, size, artist, title, membership, root_role, parent_id, "/".join(path or [])),
        )
        if parent_id and path:
            role = "vault" if root_role == "vault" else "source"
            conn.execute(
                """INSERT INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id)
                   VALUES (?,?,?,?,?,1)""",
                (role, root_id, fid, parent_id, json.dumps(path)),
            )


# ---------------------------------------------------------------------------
# Research identity / historical policy / provider wiring
# ---------------------------------------------------------------------------


def test_historical_cached_sonovault_resolves_while_fresh_sonovault_is_blocked(tmp_path):
    db, _ = _fresh_db(tmp_path)
    _insert_file(db, "save_light", "Saving Light", "Saving Light (Hixxy Remix)", root_role="vault", parent_id="p1", path=["Hardstyle"])
    with db.writer() as conn:
        add_evidence(conn, file_id="save_light", field_name="bpm", value=171, source_kind="embedded_tag", provider="embedded", source_family="embedded_tag", source_reference="emb", confidence="MEDIUM", identity_scope="recording_exact", verification="embedded tag")
        add_evidence(conn, file_id="save_light", field_name="key", value="12A", source_kind="embedded_tag", provider="embedded", source_family="embedded_tag", source_reference="emb", confidence="MEDIUM", identity_scope="recording_exact", verification="embedded tag")
        for field, value in (("bpm", 170), ("key", "9A"), ("genre", "Hardstyle"), ("subgenre", "HappyHardcore")):
            add_evidence(conn, file_id="save_light", field_name=field, value=value, source_kind="catalogue", provider="SonoVault", source_family="sonovault", source_reference=f"sono-{field}", source_url="https://example.invalid/sono", confidence="HIGH", identity_scope="recording_exact", verification="ISRC supported")
    perms = SourcePermissions.from_policy(terms_cleared=False, cleared_families=(), disabled_families=("sonovault",))
    with db.writer() as conn:
        res = resolve_file(conn, "save_light", permissions=perms, persist=True)
        fields = {str(r["field_name"]): dict(r) for r in conn.execute("SELECT * FROM field_decisions WHERE file_id='save_light'").fetchall()}
    assert fields["bpm"]["value"] == "170" and fields["bpm"]["state"] in ("verified", "accepted")
    assert fields["key"]["state"] == "conflict" and fields["key"]["value"] == ""
    assert fields["genre"]["value"] == "Hardstyle" and fields["genre"]["state"] in ("verified", "accepted")
    assert fields["subgenre"]["value"] == "HappyHardcore"
    assert res["fields"]["bpm"]["value"] == "170"

    # A fresh direct-search SonoVault candidate obeys the live disabled policy and cannot persist.
    paid = SearchResult(
        provider="SonoVault", source_family="sonovault", source_url="https://example.invalid/fresh",
        source_reference="fresh1", artist="Saving Light", title="Saving Light (Hixxy Remix)", version="Hixxy Remix",
        bpm=170, key="9A", genres=["Hardcore"], subgenres=["HappyHardcore"], confidence="HIGH",
        verification="Exact title/artist match",
    )
    dry = direct_search_research(db, "save_light", [StaticSearchProvider("SonoVault", [paid])], permissions=perms, dry_run=True)
    assert dry["dispositions"] and dry["dispositions"][0]["status"] == "blocked"
    assert dry["dispositions"][0]["reason"] == "provider_disabled_by_policy"
    with db.reader() as conn:
        assert conn.execute("SELECT COUNT(*) FROM evidence WHERE file_id='save_light' AND source_reference='fresh1'").fetchone()[0] == 0


def test_embedded_tag_is_not_independent_corroboration(tmp_path):
    db, _ = _fresh_db(tmp_path)
    _insert_file(db, "f_corr", "Act of Rage", "Living Fast")
    with db.writer() as conn:
        add_evidence(conn, file_id="f_corr", field_name="bpm", value=158, source_kind="embedded_tag", provider="embedded", source_family="embedded_tag", source_reference="emb", confidence="HIGH", identity_scope="recording_exact")
        add_evidence(conn, file_id="f_corr", field_name="bpm", value=158, source_kind="catalogue", provider="GetSongBPM", source_family="getsongbpm", source_reference="cat", confidence="HIGH", identity_scope="recording_exact", verification="Exact title/artist match")
    with db.writer() as conn:
        resolve_file(conn, "f_corr", permissions=SourcePermissions.default(), persist=True)
        dec = dict(conn.execute("SELECT * FROM field_decisions WHERE file_id='f_corr' AND field_name='bpm'").fetchone())
    assert dec["value"] == "158"
    assert dec["state"] == "accepted"  # one external source is not independent corroboration
    assert "independent_lineage" not in dec["reason"]


def test_identity_evaluation_rejects_copied_query_and_bad_isrc(tmp_path):
    db, _ = _fresh_db(tmp_path)
    _insert_file(db, "f_id", "Act of Rage", "Living Fast")
    with db.reader() as conn:
        row = dict(conn.execute("SELECT * FROM files WHERE file_id='f_id'").fetchone())
    perms = SourcePermissions.from_policy(terms_cleared=True, cleared_families=("getsongbpm",))
    # Result with actual identity/provenance is eligible.
    good = SearchResult(provider="Cat", source_family="getsongbpm", source_url="https://example.invalid/x", source_reference="r",
                        artist="Act of Rage", title="Living Fast", version="v1", bpm=158, confidence="HIGH")
    ev = evaluate_search_result(row, good, perms)
    assert ev["status"] == "eligible" and ev["identity_score"] >= 60
    # Missing response identity is rejected; query fields are never copied into the candidate.
    blank = SearchResult(provider="Cat", source_family="getsongbpm", source_url="https://example.invalid/x", source_reference="r", artist="", title="", bpm=999)
    ev_blank = evaluate_search_result(row, blank, perms)
    assert ev_blank["status"] == "rejected" and ev_blank["reason"] == "missing_result_identity"
    assert ev_blank["candidate_values"]["bpm"] == 999
    # ISRC mismatch rejects even when title/artist match.
    with db.writer() as conn:
        conn.execute("UPDATE files SET embedded_isrc='NLABC1234567' WHERE file_id='f_id'")
    with db.reader() as conn:
        row2 = dict(conn.execute("SELECT * FROM files WHERE file_id='f_id'").fetchone())
    mismatch = SearchResult(provider="Cat", source_family="getsongbpm", source_url="https://example.invalid/x", source_reference="r2",
                            artist="Act of Rage", title="Living Fast", version="v1", isrc="NLZZZ9999999", bpm=158, confidence="HIGH")
    ev_isrc = evaluate_search_result(row2, mismatch, perms)
    assert ev_isrc["status"] == "rejected" and ev_isrc["reason"] == "isrc_mismatch"


def test_provider_registry_real_adapters_and_metadata():
    import tempfile
    cfg = V3Config(config_dir=tempfile.mkdtemp(prefix="v301_cfg_"))
    providers = build_default_providers(cfg)
    assert [p.name for p in providers] == ["HDRR", "MusicBrainz", "Discogs release", "AudioMeta", "SonoVault", "GetSongBPM"]
    cat = provider_catalog(cfg)
    by_family = {c["family"]: c for c in cat}
    assert by_family["hdrr"]["enabled"] is True
    assert by_family["musicbrainz"]["enabled"] is True
    assert by_family["beatport"]["enabled"] is False and "partner_api" in by_family["beatport"]["reason"]
    assert by_family["local_acoustic"]["enabled"] is False
    # Secret diagnostics expose only SET/EMPTY, never values.
    serialized = json.dumps(cat, default=str)
    assert all("EMPTY" in str(v) or "SET" in str(v) for c in cat for v in (c.get("credentials") or {}).values())
    assert "sk-" not in serialized


def test_audiometa_fake_http_search_detail_and_no_query_field_copy(tmp_path, monkeypatch):
    cfg = V3Config(config_dir=tmp_path / "cfg")
    monkeypatch.setenv("AUDIOMETA_API_KEY", "unit-test-key-not-real")
    calls = []

    class FakeResp:
        def __init__(self, payload=None, text=""):
            self.status_code = 200
            self.headers = {}
            self._payload = payload
            self.text = text

        def json(self):
            if self._payload is None:
                raise ValueError("no json")
            return self._payload

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {})))
        if url.endswith("/search"):
            return FakeResp({"tracks": [{"id": "t1", "name": "Living Fast", "artists": [{"name": "Act of Rage"}]}]})
        if url.endswith("/tracks/t1"):
            return FakeResp({"data": {
                "name": "Living Fast", "artists": [{"name": "Act of Rage"}], "duration_ms": 240000,
                "external_ids": {"isrc": "NLABC1234567"},
                "audio_features": {"tempo": 158.2, "key": 6, "mode": 0},
            }})
        return FakeResp({})

    prov = make_provider("audiometa", config=cfg, http_get=fake_get)
    results = prov.search_exact("Act of Rage", "Living Fast", "", "", allow_network=True)
    assert len(results) == 1
    r = results[0]
    assert r.artist == "Act of Rage" and r.title == "Living Fast"
    assert r.bpm == 158.2 and r.key == "11A"
    assert r.source_url.endswith("/tracks/t1")
    assert len(calls) == 2 and "unit-test-key-not-real" not in json.dumps(prov.last_diagnostics)
    # Mismatched provider artist is rejected by the adapter, not relabeled from the query.
    def fake_mismatch(url, params=None, headers=None, timeout=None):
        return FakeResp({"tracks": [{"id": "t2", "name": "Other Song", "artists": [{"name": "Other Artist"}]}]})
    prov2 = make_provider("audiometa", config=cfg, http_get=fake_mismatch)
    assert prov2.search_exact("Act of Rage", "Living Fast", "", "", allow_network=True) == []
    assert prov2.last_diagnostics["rejected"].get("title_artist_or_version_mismatch", 0) >= 1


def test_hdrr_local_exact_artist_hint_and_live_html_guard(tmp_path):
    db, _ = _fresh_db(tmp_path)
    with db.writer() as conn:
        base, _, _ = extract_version_tokens("Living Fast")
        conn.execute(
            """INSERT INTO hdrr_artists(artist_slug,name,norm_name,genres_json,fetched_utc)
               VALUES ('act-of-rage','Act of Rage','actofrage','["Rawstyle"]','2026-01-01T00:00:00Z')"""
        )
        conn.execute(
            """INSERT INTO hdrr_tracks(track_slug,title,norm_title,base_title,artists_json,raw_genre_slug,raw_genre_label,updated_utc)
               VALUES ('living-fast','Living Fast','livingfast',?,?,?,?,'2026-01-01T00:00:00Z')""",
            (base, json.dumps(["Act of Rage"]), "rawstyle", "Rawstyle"),
        )
        conn.execute(
            """INSERT INTO hdrr_artists(artist_slug,name,norm_name,genres_json,fetched_utc)
               VALUES ('peygan','PEYGAN','peygan','["Frenchcore","Hardcore"]','2026-01-01T00:00:00Z')"""
        )
    _insert_file(db, "f_peygan", "PEYGAN", "Bouncin 2 Tha Beat")
    cfg = V3Config(config_dir=tmp_path / "cfg")
    prov = HDRRProvider(config=cfg, http_get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("offline network call")))
    with db.reader() as conn:
        prov.bind_cache(conn)
        hits = prov.search_exact("Act of Rage", "Living Fast", "", "", allow_network=False)
        assert len(hits) == 1
        assert hits[0].source_family == "hdrr" and hits[0].genres == ["Hardstyle"] and hits[0].subgenres == ["Rawstyle"]
        assert hits[0].source_url.startswith("https://www.hdrr.info/tracks/")
        assert prov.last_diagnostics["network_attempted"] is False
        prov2 = HDRRProvider(config=cfg, http_get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("offline network call")))
        prov2.bind_cache(conn)
        assert prov2.search_exact("PEYGAN", "Bouncin 2 Tha Beat", "", "", allow_network=False) == []
        assert prov2.last_diagnostics["lookup_result"] == "artist_found_no_exact_track"
        assert prov2.last_diagnostics["artist_genres"] == ["Frenchcore", "Hardcore"]
        assert prov2.last_diagnostics["network_attempted"] is False
    # End-to-end offline direct search surfaces artist hint as advisory only.
    prov3 = HDRRProvider(config=cfg, http_get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("offline network call")))
    rep = direct_search_research(db, "f_peygan", [prov3], permissions=SourcePermissions.default(), allow_network=False, dry_run=True)
    assert rep["dispositions"] == []
    assert rep["advisory_hints"] and rep["advisory_hints"][0]["artist_genres"] == ["Frenchcore", "Hardcore"]
    assert rep["advisory_hints"][0]["advisory_only"] is True
    assert rep["attempts"][0]["network_attempted"] is False

    # Live HTML path uses the text fetch, parses LD+JSON, and rejects anti-bot pages.
    calls = []
    html = ('<html><script type="application/ld+json">'
            '{"@type":"MusicRecording","name":"Live Track","byArtist":{"name":"Act of Rage"},'
            '"isrcCode":"NLABC1234567","genre":"Rawstyle"}</script></html>')

    class TextResp:
        status_code = 200
        headers = {}
        text = html

    def fake_html_get(url, params=None, headers=None, timeout=None):
        calls.append(url)
        return TextResp()

    prov_live = HDRRProvider(config=cfg, http_get=fake_html_get)
    with db.reader() as conn:
        prov_live.bind_cache(conn)
        live = prov_live.search_exact("Act of Rage", "Live Track", "", "", allow_network=True)
    assert len(live) == 1 and live[0].subgenres == ["Rawstyle"]
    assert prov_live.last_diagnostics["network_attempted"] is True and calls == ["https://www.hdrr.info/tracks/live-track"]
    prov_bot = HDRRProvider(config=cfg, http_get=lambda *a, **k: SimpleNamespace(status_code=200, headers={}, text="Just a moment... cf-turnstile"))
    with db.reader() as conn:
        prov_bot.bind_cache(conn)
        with pytest.raises(ProviderError, match="anti_bot_gate"):
            prov_bot.search_exact("Act of Rage", "Live Track", "", "", allow_network=True)
    with pytest.raises(ProviderError, match="hdrr_disallowed"):
        HDRRProvider._allowed_hdrr_path("https://hdrr.info/api/tracks/x")


def test_musicbrainz_legacy_cache_replay_is_offline(tmp_path):
    db, _ = _fresh_db(tmp_path)
    cfg = V3Config(config_dir=tmp_path / "cfg")
    query = 'recording:"Living Fast" AND artist:"Act of Rage"'
    params = {"query": query, "fmt": "json", "limit": 15}
    keys = HTTPProvider._legacy_cache_keys(MusicBrainzProvider.BASE, params)
    payload = {"recordings": [{"id": "mb-rec-1", "title": "Living Fast", "length": 240000, "artist-credit": [{"name": "Act of Rage"}]}]}
    with db.writer() as conn:
        conn.execute(
            "INSERT INTO provider_cache(provider, cache_key, response_json, created_utc, ttl_seconds) VALUES (?,?,?,?,86400)",
            ("musicbrainz", keys[1], json.dumps(payload), "2026-01-01T00:00:00Z"),
        )
    prov = MusicBrainzProvider(config=cfg, http_get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("cache replay attempted network")))
    with db.reader() as conn:
        prov.bind_cache(conn)
        results = prov.search_exact("Act of Rage", "Living Fast", "", "", allow_network=False)
    assert len(results) == 1 and results[0].source_family == "musicbrainz"
    assert prov.last_diagnostics["cache_hit"] is True and prov.last_diagnostics["network_attempted"] is False
    assert prov.request_count == 0


# ---------------------------------------------------------------------------
# Service/CLI research modes, journals, exports, exact-ID isolation
# ---------------------------------------------------------------------------


def _migrated_fixture(tmp_path: Path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive")
    cfg = V3Config(config_dir=tmp_path / "cfg")
    cfg.set("V3_EXPORT_ROOT", str(tmp_path / "exports"), save=True)
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,getsongbpm", save=True)
    return target, cfg


def _good_static() -> StaticSearchProvider:
    good = SearchResult(
        provider="OfflineCat", source_family="getsongbpm", source_url="https://example.invalid/good",
        source_reference="r1", artist="Act of Rage", title="Living Fast", version="v1",
        bpm=158, key="11A", genres=["Hardstyle"], confidence="HIGH", verification="ISRC supported",
    )
    return StaticSearchProvider("OfflineCat", [good])


def test_service_research_modes_no_write_preview_confirm_gated_persist_and_journal(tmp_path):
    target, cfg = _migrated_fixture(tmp_path)
    svc = V3Service(cfg, db_path=target)
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            ev_before = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            cache_before = conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0]

    # Offline mode with real configured adapters: zero network, zero DB writes.
    offline = svc.targeted_research("f2", providers=None, mode="offline", export_summary=False)
    assert offline["mode"] == "offline" and offline["dry_run"] is True and offline["network_allowed"] is False
    # Preview/offline reject persist confirmation instead of silently ignoring it.
    with pytest.raises(V3ServiceHold, match="offline_mode_is_preview_only"):
        svc.targeted_research("f2", mode="offline", confirm_persist=True, export_summary=False)
    with pytest.raises(V3ServiceHold, match="preview_mode_never_persists"):
        svc.targeted_research("f2", providers=[_good_static()], mode="preview", confirm_persist=True, export_summary=False)
    for rep in offline["reports"]:
        for att in rep["attempts"]:
            assert att["network_attempted"] is False
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == ev_before
            assert conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0] == cache_before

    # Network-enabled preview calls the adapter (fake injected), but writes no evidence/cache/journal.
    provider = _good_static()
    calls = {"n": 0}
    orig = provider.search_exact

    def counted(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    provider.search_exact = counted  # type: ignore[method-assign]
    preview = svc.targeted_research(
        "f2", providers=[provider], mode="preview", allow_network=True,
        export_summary=True, run_stamp="pytest_preview", cohort="bench",
    )
    assert calls["n"] == 1 and preview["status"] == "preview"
    rep0 = preview["reports"][0]
    assert rep0["dry_run"] is True
    assert rep0["dispositions"] and rep0["dispositions"][0]["status"] == "dry_run"
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == ev_before
            assert conn.execute("SELECT COUNT(*) FROM provider_cache").fetchone()[0] == cache_before
    exp = preview["export"]
    assert exp and Path(exp["files"]["research_summary_json"]).exists()
    assert Path(exp["files"]["research_summary_csv"]).exists()
    assert "pytest_preview" in Path(exp["files"]["research_summary_json"]).name
    assert f"/MusicVault/{V3_PACKAGE_VERSION}/results" in exp["export_dir"]

    # Persist requires explicit confirmation; rejected call makes no changes.
    with pytest.raises(V3ServiceHold, match="confirm_persist"):
        svc.targeted_research("f2", providers=[_good_static()], mode="persist")
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == ev_before

    provider = _good_static()
    first = svc.targeted_research(
        "f2", providers=[provider], mode="persist", confirm_persist=True,
        export_summary=True, run_stamp="pytest_persist", cohort="one",
    )
    assert first["status"] == "resolved" and first["persist"] is True
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            ev_after = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            assert ev_after > ev_before
            bpm = conn.execute("SELECT value FROM field_decisions WHERE file_id='f2' AND field_name='bpm'").fetchone()[0]
            assert bpm == "158"
            assert conn.execute("SELECT COUNT(*) FROM provider_cache WHERE provider='OfflineCat'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM research_runs WHERE run_id=?", (first["run_id"],)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM research_journal WHERE run_id=?", (first["run_id"],)).fetchone()[0] >= 1

    # No-op rerun reuses cache; evidence row count remains stable.
    second = svc.targeted_research(
        "f2", providers=[provider], mode="persist", confirm_persist=True,
        export_summary=False,
    )
    assert any(d.get("cache_hit") for rep in second["reports"] for d in rep["dispositions"])
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == ev_after


def test_service_research_exact_id_cap_unknown_and_manual_lock_precedence(tmp_path):
    target, cfg = _migrated_fixture(tmp_path)
    svc = V3Service(cfg, db_path=target)
    with pytest.raises(V3ServiceHold, match="max_files_exceeded"):
        svc.targeted_research(file_ids=["f2", "f3", "f4"], providers=[_good_static()], mode="persist", confirm_persist=True, max_files=2)
    with pytest.raises(V3ServiceHold, match="unknown_file_ids"):
        svc.targeted_research("f2,does-not-exist", providers=[_good_static()], mode="persist", confirm_persist=True)
    # Manual lock remains authoritative even after research evidence.
    svc.set_lock("f2", "bpm", "160")
    svc.targeted_research("f2", providers=[_good_static()], mode="persist", confirm_persist=True)
    with svc.db(read_only=True) as db:
        with db.reader() as conn:
            dec = dict(conn.execute("SELECT * FROM field_decisions WHERE file_id='f2' AND field_name='bpm'").fetchone())
        assert dec["value"] == "160" and dec["state"] == "manual"


def test_cli_research_offline_compact_and_auto_export(tmp_path):
    target, cfg = _migrated_fixture(tmp_path)
    out_dir = tmp_path / "cli_exports"
    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)
    proc = subprocess.run(
        [
            sys.executable, "-m", "musicvault", "v3", "research",
            "--file-id", "f2", "--mode", "offline", "--provider", "hdrr",
            "--out-dir", str(out_dir), "--db", str(target), "--config-dir", str(cfg.config_dir),
            "--run-stamp", "pytestcli",
        ],
        capture_output=True, text=True, timeout=60, env=env, cwd=repo_root,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Research summary saved automatically to" in proc.stdout
    assert len(proc.stdout) < 8000  # compact terminal output, not a giant JSON dump
    results_dir = out_dir / "MusicVault" / V3_PACKAGE_VERSION / "results"
    json_files = list(results_dir.glob("research-summary_files-1_*_pytestcli_*.json"))
    csv_files = list(results_dir.glob("research-summary_files-1_*_pytestcli_*.csv"))
    assert len(json_files) == 1 and len(csv_files) == 1
    payload = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert payload["mode"] == "offline" and len(payload["reports"]) == 1
    for att in payload["reports"][0]["attempts"]:
        assert att["network_attempted"] is False


# ---------------------------------------------------------------------------
# Routing/dashboard contract, duplicates, export, installer
# ---------------------------------------------------------------------------


def _decision(conn, fid: str, field: str, value: str, state: str) -> None:
    set_field_decision(conn, fid, field, value, state, "HIGH", "test", ["test"])


def test_routing_contract_parent_first_optional_subgenre_and_dashboard_parity(tmp_path):
    db, db_path = _fresh_db(tmp_path)
    _insert_file(db, "src1", root_role="source", parent_id="src-parent-1", path=["Unsorted"], root_id="src-root")
    _insert_file(db, "vault_corr", root_role="vault", parent_id="vault-old-parent", path=["Old"], root_id="vault-root")
    _insert_file(db, "vault_ok", root_role="vault", parent_id="folder-hs-raw", path=["Hardstyle", "Rawstyle"], root_id="vault-root")
    _insert_file(db, "held1", root_role="source", parent_id="src-parent-4", path=["Unsorted"], root_id="src-root")
    with db.writer() as conn:
        # src1: accepted Hardstyle parent + conflicting Rawstyle subgenre -> route parent only (advisory).
        _decision(conn, "src1", "genre", "Hardstyle", "accepted")
        _decision(conn, "src1", "subgenre", "Rawstyle", "conflict")
        # vault_corr: accepted parent but currently in wrong folder -> planned vault correction.
        _decision(conn, "vault_corr", "genre", "Techno", "accepted")
        # vault_ok: already at target hardstyle/rawstyle -> verified.
        _decision(conn, "vault_ok", "genre", "Hardstyle", "accepted")
        _decision(conn, "vault_ok", "subgenre", "Rawstyle", "accepted")
    plan = dashboard_metrics(db, vault_root_id="vault-root", source_root_id="src-root")
    rc = plan["routing_contract"]
    assert plan["total_exact_ids"] == 4
    assert rc["actionable_total"] == 4 and sum(rc["actionable_buckets"].values()) == 4
    assert rc["actionable_buckets"] == {
        "planned_source": 1, "planned_vault_correction": 1, "verified_at_target": 1, "held": 1,
    }
    assert rc["route_ready"] == 3
    assert rc["route_ready"] == rc["planner_counts"]["planned"] + rc["planner_counts"]["verified"]
    assert rc["advisory_overlaps"]["subgenre_not_accepted_ignored_for_parent_routing"] >= 1
    assert rc["planner_counts"]["total"] == 4 and rc["holds"].get("parent_not_accepted", 0) >= 1

    cfg = V3Config(config_dir=tmp_path / "cfg")
    cfg.set("VAULT_FOLDER_ID", "vault-root", save=True)
    cfg.set("SOURCE_FOLDER_ID", "src-root", save=True)
    cfg.set("V3_EXPORT_ROOT", str(tmp_path / "exports"), save=True)
    svc = V3Service(cfg, db_path=db_path)
    svc_plan = svc.organisation_plan()
    dash = svc.dashboard()
    assert svc_plan["counts"]["total"] == 4
    assert dash["routing_contract"]["planner_matches_dashboard"] is True
    assert dash["routing_contract"]["route_ready"] == svc_plan["counts"]["planned"] + svc_plan["counts"]["verified"]
    src_item = next(i for i in svc_plan["items"] if i["file_id"] == "src1")
    assert src_item["status"] == "planned" and src_item["desired_parent"] == "Hardstyle"
    assert src_item["desired_subgenre"] == "" and src_item["desired_path"] == "Hardstyle"
    assert any("subgenre_not_accepted" in a for a in src_item["advisories"])
    assert not any(b.startswith("subgenre_not_accepted") for b in src_item["blockers"])


def test_duplicates_classification_distinguishes_exact_near_and_alternate_versions(tmp_path):
    db, db_path = _fresh_db(tmp_path)
    _insert_file(db, "a", "Artist A", "Same Song", md5="md5-exact", size=1000)
    _insert_file(db, "b", "Artist A", "Same Song", md5="md5-exact", size=1000)
    _insert_file(db, "c", "Artist B", "Track One", md5="md5-c", size=2000)
    _insert_file(db, "d", "Artist B", "Track One", md5="md5-d", size=1600)
    _insert_file(db, "e", "Artist C", "Song (Original Mix)", md5="md5-e", size=3000)
    _insert_file(db, "f", "Artist C", "Song (Extended Mix)", md5="md5-f", size=3400)
    with db.writer() as conn:
        conn.execute("INSERT INTO legacy_duplicate_links(file_id, duplicate_file_id, kind) VALUES ('a','b','exact_md5')")
        conn.execute("INSERT INTO legacy_duplicate_links(file_id, duplicate_file_id, kind) VALUES ('c','d','same_recording')")
        conn.execute("INSERT INTO legacy_duplicate_links(file_id, duplicate_file_id, kind) VALUES ('e','f','fuzzy')")
    cfg = V3Config(config_dir=tmp_path / "cfg")
    dup = V3Service(cfg, db_path=db_path).duplicates()
    by_pair = {(l["file_id"], l["duplicate_file_id"]): l for l in dup["links"]}
    assert by_pair[("a", "b")]["classification"] == "confirmed_duplicate"
    assert by_pair[("c", "d")]["classification"] == "near_duplicate_candidate"
    assert by_pair[("c", "d")]["needs_review"] is True
    assert by_pair[("e", "f")]["classification"] == "alternate_version_not_duplicate"
    assert dup["auto_delete_permitted"] is False
    assert dup["exact_md5_groups"] and dup["exact_md5_groups"][0]["classification"] == "confirmed_duplicate"
    assert all(l["auto_action"] in ("none_no_auto_delete", "none_requires_review", "preserve_distinct") for l in dup["links"])


def test_export_resolution_diagnostics_unique_atomic_no_overwrite_and_health(tmp_path):
    cfg = V3Config(config_dir=tmp_path / "cfg")
    (tmp_path / "shared_downloads").mkdir()
    diag = export_diagnostics(cfg, candidate_roots=[
        ("missing_root", tmp_path / "does_not_exist", False),
        ("shared_downloads", tmp_path / "shared_downloads", False),
    ])
    assert diag["selected_root"] == str(tmp_path / "shared_downloads")
    assert diag["private_fallback_allowed"] is True and any(c["selected"] for c in diag["candidates"])
    assert diag["shared_storage_selected"] is False  # temp test dir is not an Android shared mount
    results_dir, _ = resolve_results_dir(cfg, out_dir=tmp_path / "explicit_exports")
    assert results_dir == (tmp_path / "explicit_exports" / "MusicVault" / V3_PACKAGE_VERSION / "results")
    p1 = write_json_unique(results_dir, "dashboard", {"n": 1}, run_stamp="run-2026", cohort="cohort-x")
    p2 = write_json_unique(results_dir, "dashboard", {"n": 2}, run_stamp="run-2026", cohort="cohort-x")
    assert p1 != p2 and p1.exists() and p2.exists()
    name = p1.name
    assert name.startswith("dashboard_cohort-x_") and "run-2026" in name
    assert re.search(r"_\d{8}_\d{6}_", name)
    assert json.loads(p1.read_text(encoding="utf-8"))["n"] == 1
    assert json.loads(p2.read_text(encoding="utf-8"))["n"] == 2
    with pytest.raises(FileExistsError):
        write_exclusive_json(p1, {"n": 3})
    assert json.loads(p1.read_text(encoding="utf-8"))["n"] == 1

    # No writable candidate => explicit actionable error, never silent private fallback.
    with pytest.raises(ExportError) as excinfo:
        cfg.resolve_export_dir(candidate_roots=[("missing", tmp_path / "nope", False)])
    assert excinfo.value.diagnostics["candidates"][0]["writable"] is False
    assert "MUSICVAULT_EXPORT_ROOT" in str(excinfo.value)

    db, db_path = _fresh_db(tmp_path)
    svc = V3Service(cfg, db_path=db_path)
    def boom(*a, **k):
        raise ExportError("No accessible writable export directory was found.", diagnostics={"candidates": [], "private_fallback_allowed": False})
    import types
    svc.config.resolve_export_dir = types.MethodType(boom, svc.config)  # type: ignore[method-assign]
    health = svc.health()
    assert health["export_root"] == "" and "No accessible writable" in health["export_error"]
    assert health["export_diagnostics"]["private_fallback_allowed"] is False


def test_installer_help_dry_run_and_preservation_checks(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    installer = repo_root / "install.sh"
    help_run = subprocess.run(["bash", str(installer), "--help"], capture_output=True, text=True, timeout=30)
    assert help_run.returncode == 0
    low = help_run.stdout.lower()
    assert "--with-local-app" in low and "pip check" in low and "fastapi" in low and "optional" in low
    home = tmp_path / "home"
    os_release = tmp_path / "os-release"
    os_release.write_text('ID=testlinux\nID_LIKE=\nPRETTY_NAME=Test Linux\n', encoding="utf-8")
    env = os.environ.copy()
    env.update({
        "HOME": str(home),
        "MUSICVAULT_OS_RELEASE": str(os_release),
        "MUSICVAULT_PYTHON_BIN": sys.executable,
    })
    dry = subprocess.run(
        ["bash", str(installer), "--venv", "--dry-run", "--skip-os-deps"],
        capture_output=True, text=True, timeout=30, env=env, cwd=repo_root,
    )
    assert dry.returncode == 0, dry.stderr
    assert "[DRY-RUN]" in dry.stdout
    assert "never --no-deps" in dry.stdout or "pip install --no-build-isolation -e" in dry.stdout
    assert "--no-deps" not in dry.stdout.replace("never --no-deps", "")
    assert not (home / ".config" / "musicvault").exists()  # installer never creates legacy/V3 config or secrets
    assert not (home / ".config" / "musicvault-v3").exists()
    assert not any(home.rglob(".env"))
    detect = subprocess.run(["bash", str(installer), "--detect-only"], capture_output=True, text=True, timeout=30, env=env, cwd=repo_root)
    assert detect.returncode == 0 and "CHECKOUT_DIR=" in detect.stdout and f"EXPECTED_VERSION={V3_PACKAGE_VERSION}" in detect.stdout
