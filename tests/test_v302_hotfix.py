"""Targeted v3.0.2 hotfix tests: export mount safety, spool recovery, Sheet diff and telemetry."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from musicvault.v3 import V3_PACKAGE_VERSION, export as export_mod
from musicvault.v3.config import V3Config
from musicvault.v3.export import (
    ExportError,
    export_diagnostics,
    recover_pending_exports,
    resolve_results_dir,
    verify_export_location,
    write_exclusive_json,
    write_json_unique,
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_v302_default_never_selects_rootfs_lookalike_and_spools_with_warning(tmp_path, monkeypatch):
    home = tmp_path / "home"
    lookalike = home / "storage" / "downloads"
    lookalike.mkdir(parents=True)
    (lookalike / "MusicVault" / "3.0.1" / "results").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    # Simulate an Android-like environment where no real shared mount exists.
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("android_mnt_downloads", tmp_path / "missing_mnt"),))
    cfg = V3Config(config_dir=tmp_path / "cfg")
    diag = export_diagnostics(cfg)
    assert diag["selected_kind"] == "private_spool"
    assert diag["fallback_used"] is True
    assert diag["shared_storage_selected"] is False
    assert str(lookalike) not in diag["selected_root"]
    assert "private spool" in diag["warning"]
    assert "recover-pending-exports" in diag["recovery_action"]
    results, diag2 = resolve_results_dir(cfg)
    assert results.is_relative_to(tmp_path / "cfg" / "export_spool")
    assert diag2["results_shared_storage"] is False
    ver = verify_export_location(cfg)
    assert ver["status"] == "WARN_PRIVATE_SPOOL"
    assert ver["shared_storage"] is False
    assert ver["device_file_manager_results_path"] == ""


def test_v302_rootfs_lookalike_named_android_path_is_rejected(tmp_path, monkeypatch):
    fake = tmp_path / "fake_android_download"
    (fake / "Download").mkdir(parents=True)
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("android_fake", fake / "Download"),))
    monkeypatch.setattr(export_mod, "_is_shared_mount", lambda p: False)
    cfg = V3Config(config_dir=tmp_path / "cfg")
    diag = export_diagnostics(cfg)
    fake_info = [c for c in diag["candidates"] if c["source"] == "android_fake"][0]
    assert fake_info["shared_storage"] is False
    assert fake_info["writable"] is False
    assert fake_info["reason"] == "rootfs_lookalike_not_shared_mount"
    assert diag["selected_kind"] == "private_spool"


def test_v302_explicit_override_normalization_and_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", ())
    cfg = V3Config(config_dir=tmp_path / "cfg")
    base = tmp_path / "override"
    variants = [
        base,
        base / "MusicVault",
        base / "MusicVault" / V3_PACKAGE_VERSION,
        base / "MusicVault" / V3_PACKAGE_VERSION / "results",
    ]
    expected = base / "MusicVault" / V3_PACKAGE_VERSION / "results"
    for variant in variants:
        results, diag = resolve_results_dir(cfg, out_dir=variant)
        assert results == expected, variant
        assert diag["selected_kind"] == "explicit"
        assert diag["shared_storage_selected"] is False
        assert str(results).count("MusicVault") == 1
        assert str(results).count("/results") == 1

    # Explicit invalid path must fail loudly, never silently spool.
    invalid = tmp_path / "not_a_dir"
    invalid.write_text("x", encoding="utf-8")
    with pytest.raises(ExportError) as excinfo:
        resolve_results_dir(cfg, out_dir=invalid)
    assert "not_a_directory" in str(excinfo.value) or "No accessible" in str(excinfo.value)
    assert not (cfg.config_dir / "export_spool").exists()


def test_v302_symlink_alias_and_shared_mount_detection(tmp_path, monkeypatch):
    real = tmp_path / "real_downloads"
    real.mkdir()
    alias = tmp_path / "alias_downloads"
    alias.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("android_real", real),))
    monkeypatch.setattr(export_mod, "_is_shared_mount", lambda p: os.path.samefile(p, real))
    cfg = V3Config(config_dir=tmp_path / "cfg")
    diag = export_diagnostics(cfg)
    selected = [c for c in diag["candidates"] if c.get("selected")][0]
    assert selected["shared_storage"] is True
    assert diag["selected_kind"] == "shared_android"
    results, diag2 = resolve_results_dir(cfg, out_dir=alias)
    assert (real / "MusicVault" / V3_PACKAGE_VERSION / "results").is_dir()
    assert diag2["shared_storage_selected"] is True


def test_v302_atomic_unique_and_spool_recovery_collision(tmp_path, monkeypatch):
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("missing", tmp_path / "none"),))
    cfg = V3Config(config_dir=tmp_path / "cfg")
    spool_results, diag = resolve_results_dir(cfg)
    assert diag["selected_kind"] == "private_spool"
    p1 = write_json_unique(spool_results, "dashboard", {"n": 1}, run_stamp="same", cohort="all")
    p2 = write_json_unique(spool_results, "dashboard", {"n": 2}, run_stamp="same", cohort="all")
    assert p1 != p2
    with pytest.raises(FileExistsError):
        write_exclusive_json(p1, {"n": 3})
    assert json.loads(p1.read_text(encoding="utf-8"))["n"] == 1

    # Held while the target is still the private spool.
    held = recover_pending_exports(cfg)
    assert held["status"] == "HELD_IN_PRIVATE_SPOOL"
    assert held["pending_count"] == 2
    assert p1.exists() and p2.exists()

    # Pre-create a colliding destination file; recovery must use a unique name and verify hashes.
    target = tmp_path / "target"
    collision = target / p1.relative_to(cfg.config_dir / "export_spool")
    collision.parent.mkdir(parents=True)
    collision.write_text("existing", encoding="utf-8")
    before = _sha(p1)
    res = recover_pending_exports(cfg, out_dir=target)
    assert res["status"] == "RECOVERED" and res["all_verified"] is True
    assert res["pending_count"] == 2 and len(res["moved_files"]) == 2
    assert collision.read_text(encoding="utf-8") == "existing"  # never overwritten
    moved = {Path(m["source"]).name: m for m in res["moved_files"]}
    assert before == moved[p1.name]["sha256"]
    assert Path(moved[p1.name]["destination"]) != collision
    assert Path(moved[p1.name]["destination"]).exists()
    assert not p1.exists() and not p2.exists()
    again = recover_pending_exports(cfg, out_dir=target)
    assert again["status"] == "NO_PENDING_EXPORTS"


def test_v302_reports_service_spools_then_warns_and_cli_parsers(tmp_path, monkeypatch):
    from musicvault.__main__ import build_parser
    from musicvault.v3.service import V3Service

    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("missing", tmp_path / "none"),))
    _db, cfg = _migrated_sheet_fixture(tmp_path)
    svc = V3Service(cfg)
    exp = svc.export_reports(run_stamp="spool_test")
    assert exp["selected_kind"] == "private_spool"
    assert "private spool" in exp["warning"]
    assert Path(exp["export_dir"]).is_relative_to(tmp_path / "cfg" / "export_spool")
    assert Path(exp["files"]["dashboard_json"]).exists()

    parser = build_parser()
    args = parser.parse_args(["v3", "verify-export-location", "--json"])
    assert args.v3_command == "verify-export-location" and args.json is True
    args2 = parser.parse_args(["v3", "recover-pending-exports", "--out-dir", str(tmp_path / "x")])
    assert args2.v3_command == "recover-pending-exports" and args2.out_dir == str(tmp_path / "x")
    args3 = parser.parse_args(["v3", "reports", "--out-dir", str(tmp_path / "x")])
    assert args3.v3_command == "reports"


def _migrated_sheet_fixture(tmp_path):
    from musicvault.v3.migrate import migrate_legacy
    from musicvault.v3.schema import V3Database
    from v3_helpers import make_legacy_db

    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive")
    cfg = V3Config(tmp_path / "cfg", db_path=target)
    return V3Database(target, initialize=False), cfg


def test_v302_sheet_placeholder_version_and_apostrophe_not_overwritten(tmp_path):
    from musicvault.v3.sheet_v2 import (
        FakeSheetTransport, KEY_TO_COL, TAB_TRACKS, TITLE, build_projection_rows,
        enqueue_projection_diff, ensure_sheet_v2, flush_outbox, projection_diff_report,
    )

    db, cfg = _migrated_sheet_fixture(tmp_path)
    with db.writer() as c:
        c.execute(
            "UPDATE files SET embedded_version='embedded', embedded_title=?, observed_path='- .wav' WHERE file_id='f2'",
            ("Living Fast (Hixxy Remix)",),
        )
        c.execute("UPDATE organisation_state SET observed_path='- .wav' WHERE file_id='f2'")
    tr = FakeSheetTransport()
    res = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    sid = res["spreadsheet_id"]
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    ridx = next(i for i, row in enumerate(grid) if row and row[0] == "f2")
    # Simulate live Sheet: literal placeholder version and formula-escaped actual_location.
    grid[ridx][KEY_TO_COL["version"]] = "embedded"
    grid[ridx][KEY_TO_COL["actual_location"]] = "'- .wav"
    grid[ridx][KEY_TO_COL["revision"]] = 3
    with db.writer() as c:
        c.execute(
            "UPDATE sync_state SET last_observed_value='embedded' WHERE spreadsheet_id=? AND file_id='f2' AND column_name='version'",
            (sid,),
        )
        c.execute(
            "UPDATE sync_state SET last_observed_value='3' WHERE spreadsheet_id=? AND file_id='f2' AND column_name='revision'",
            (sid,),
        )
    rows = build_projection_rows(db)
    f2 = next(r for r in rows if r.file_id == "f2")
    assert f2.version_placeholder is True and f2.values["version"] == "remix:hixxy"
    enq = enqueue_projection_diff(db, tr, sid)
    assert enq["placeholder_version_preserved"] >= 1
    assert enq["format_normalization_ignored"] >= 1
    with db.reader() as c:
        assert c.execute(
            "SELECT COUNT(*) FROM sync_outbox WHERE file_id='f2' AND field_name IN ('version','actual_location','revision')"
        ).fetchone()[0] == 0
    # Resume/resync must preserve placeholder and apostrophe formatting and report parity.
    res2 = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert res2["status"] == "completed"
    assert res2["resync"]["tracks_engine_cells_candidates"] == 0
    assert res2["resync"]["tracks_non_semantic_cells_preserved"].get("placeholder_version_preserved", 0) >= 1
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    ridx = next(i for i, row in enumerate(grid) if row and row[0] == "f2")
    assert grid[ridx][KEY_TO_COL["version"]] == "embedded"
    assert grid[ridx][KEY_TO_COL["actual_location"]] == "'- .wav"
    rep = projection_diff_report(db, grid)
    assert rep["placeholder_version_preserved"] >= 1
    assert rep["format_normalization_ignored"] >= 1
    assert rep["semantic_diffs"] == 0
    assert any(
        d["file_id"] == "f2" and d["key"] == "actual_location"
        and d["classification"] == "format_normalization_ignored"
        for d in rep["diffs"]
    )
    assert any(
        d["file_id"] == "f2" and d["key"] == "version"
        and d["classification"] == "placeholder_version_preserved"
        for d in rep["diffs"]
    )

    # A genuine semantic DB change still enqueues and flushes safely.
    with db.writer() as c:
        c.execute(
            "UPDATE field_decisions SET value='Techno', state='accepted', revision=2 WHERE file_id='f2' AND field_name='genre'"
        )
    enq2 = enqueue_projection_diff(db, tr, sid)
    assert enq2["enqueued"] >= 1
    fl = flush_outbox(db, tr, sid)
    assert fl["applied"] >= 1 and fl["conflicts"] == 0
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    ridx = next(i for i, row in enumerate(grid) if row and row[0] == "f2")
    assert grid[ridx][KEY_TO_COL["genre"]] == "Techno"
    assert grid[ridx][KEY_TO_COL["version"]] == "embedded"


def test_v302_sheet_stale_edit_and_revision_race_conflict(tmp_path):
    from musicvault.v3.sheet_v2 import (
        FakeSheetTransport, KEY_TO_COL, TAB_TRACKS, TITLE, enqueue_projection_diff,
        ensure_sheet_v2, flush_outbox,
    )

    db, cfg = _migrated_sheet_fixture(tmp_path)
    tr = FakeSheetTransport()
    res = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    sid = res["spreadsheet_id"]
    grid = tr.spreadsheets[sid]["tabs"][TAB_TRACKS]
    ridx = next(i for i, row in enumerate(grid) if row and row[0] == "f2")
    # Stale edit: change target cell after enqueue, before flush.
    with db.writer() as c:
        c.execute("UPDATE field_decisions SET value='Techno', state='accepted', revision=2 WHERE file_id='f2' AND field_name='genre'")
    enqueue_projection_diff(db, tr, sid)
    grid[ridx][KEY_TO_COL["genre"]] = "Hardcore"
    fl = flush_outbox(db, tr, sid)
    assert fl["conflicts"] >= 1
    assert grid[ridx][KEY_TO_COL["genre"]] == "Hardcore"
    with db.reader() as c:
        st = c.execute("SELECT status FROM sync_outbox WHERE file_id='f2' AND field_name='genre' ORDER BY outbox_id DESC LIMIT 1").fetchone()[0]
        assert st == "conflict"
    # Revision race: restore cell, enqueue fresh change, bump Sheet revision before flush.
    with db.writer() as c:
        c.execute("DELETE FROM sync_outbox WHERE file_id='f2'")
        c.execute("UPDATE field_decisions SET value='Techno', state='accepted', revision=3 WHERE file_id='f2' AND field_name='genre'")
    grid[ridx][KEY_TO_COL["genre"]] = "Hardstyle"
    with db.writer() as c:
        c.execute("UPDATE sync_state SET last_observed_value='Hardstyle' WHERE spreadsheet_id=? AND file_id='f2' AND column_name='genre'", (sid,))
    enq_race = enqueue_projection_diff(db, tr, sid)
    assert enq_race["enqueued"] >= 1
    grid[ridx][KEY_TO_COL["revision"]] = int(grid[ridx][KEY_TO_COL["revision"]]) + 1
    fl2 = flush_outbox(db, tr, sid)
    assert fl2["conflicts"] >= 1
    assert grid[ridx][KEY_TO_COL["genre"]] == "Hardstyle"
    with db.reader() as c:
        j = c.execute("SELECT detail_json FROM sheet_edit_journal WHERE row_file_id='f2' AND result='conflict' ORDER BY journal_id DESC LIMIT 1").fetchone()
        assert j and "revision_changed_before_flush" in str(j[0])


def test_v302_env_and_config_export_root_work_without_out_dir_and_do_not_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", ())
    base = tmp_path / "envroot"
    monkeypatch.setenv("MUSICVAULT_EXPORT_ROOT", str(base / "MusicVault"))
    cfg = V3Config(tmp_path / "cfg")
    expected = base / "MusicVault" / V3_PACKAGE_VERSION / "results"
    results, diag = resolve_results_dir(cfg)
    assert results == expected
    assert diag["selected_source"] == "env_export_root"
    assert diag["selected_kind"] == "explicit"
    assert diag["shared_storage_selected"] is False
    assert str(results).count("MusicVault") == 1

    # Explicit --out-dir remains the highest-precedence override and is normalized.
    override = tmp_path / "override"
    results2, diag2 = resolve_results_dir(
        cfg, out_dir=override / "MusicVault" / V3_PACKAGE_VERSION / "results"
    )
    assert results2 == override / "MusicVault" / V3_PACKAGE_VERSION / "results"
    assert diag2["selected_source"] == "explicit_out_dir"
    assert str(results2).count("MusicVault") == 1

    # Persistent V3_EXPORT_ROOT in the isolated config works when the environment is unset.
    monkeypatch.delenv("MUSICVAULT_EXPORT_ROOT", raising=False)
    cfg2 = V3Config(tmp_path / "cfg2")
    cfg2.set("V3_EXPORT_ROOT", str(expected), save=True)
    results3, diag3 = resolve_results_dir(V3Config(tmp_path / "cfg2"))
    assert results3 == expected
    assert diag3["selected_source"] == "config_or_env_export_root"
    assert diag3["selected_kind"] == "explicit"


def test_v302_verify_export_location_shared_vs_private(tmp_path, monkeypatch):
    shared = tmp_path / "shared_downloads"
    shared.mkdir()
    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("android_test_shared", shared),))
    monkeypatch.setattr(export_mod, "_is_shared_mount", lambda p: p.exists() and os.path.samefile(p, shared))
    cfg = V3Config(tmp_path / "cfg")
    res = verify_export_location(cfg)
    assert res["status"] == "PASS_GUEST_READBACK"
    assert res["write_readback_verified"] is True
    assert res["shared_storage"] is True
    assert res["selected_kind"] == "shared_android"
    assert res["host_proof"] == "NOT_RUN_FROM_GUEST"
    assert "ls -l " in res["host_proof_command"]
    results_dir = Path(res["results_dir"])
    assert results_dir == shared / "MusicVault" / V3_PACKAGE_VERSION / "results"
    assert not list(results_dir.glob(".musicvault_export_verify_*"))

    monkeypatch.setattr(export_mod, "ANDROID_SHARED_MOUNTS", (("android_missing", tmp_path / "missing"),))
    res2 = verify_export_location(V3Config(tmp_path / "cfg2"))
    assert res2["status"] == "WARN_PRIVATE_SPOOL"
    assert res2["shared_storage"] is False
    assert "private spool" in res2["warning"]


def test_v302_resolve_preview_is_read_only_and_matches_persist(tmp_path):
    from musicvault.v3.service import V3Service

    _db, cfg = _migrated_sheet_fixture(tmp_path)
    svc = V3Service(cfg)
    before = _sha(cfg.db_path)
    preview = svc.resolve(file_ids=["f2"], preview=True)
    assert preview["mode"] == "preview" and preview["preview"] is True and preview["persist"] is False
    assert preview["processed"] == 1
    assert preview["changed_fields"] == 0 and preview["files_with_changes"] == 0
    assert _sha(cfg.db_path) == before
    preview_fields = preview["results"][0]["fields"]

    persisted = svc.resolve(file_ids=["f2"], preview=False)
    assert persisted["status"] == "completed"
    persist_fields = persisted["results"][0]["fields"]
    signature = lambda fields: {
        f: (v.get("value"), v.get("state"), v.get("confidence")) for f, v in fields.items()
    }
    assert signature(preview_fields) == signature(persist_fields)


def test_v302_research_telemetry_separates_network_files_retries_and_http_calls():
    from musicvault.v3.research_engine import _summarize_attempts

    attempts = [
        {
            "provider": "MusicBrainz", "status": "error", "network_attempted": True,
            "request_count": 2, "raw_request_count": 2, "direct_http_requests": 1,
            "retry_http_requests": 1, "provider_invocations": 2, "budget_exhausted": True,
        },
        {"provider": "Discogs release", "status": "unavailable", "network_attempted": False},
        {"provider": "HDRR", "status": "ok", "network_attempted": True, "cache_hit": True,
         "request_count": 0, "raw_request_count": 0, "direct_http_requests": 0,
         "retry_http_requests": 0, "provider_invocations": 1},
    ]
    s = _summarize_attempts(attempts, [])
    assert s["provider_attempts"] == 2  # provider/file evaluations, not HTTP calls
    assert s["network_attempts"] == 2 and s["network_files"] == 2
    assert s["raw_request_count"] == 2
    assert s["direct_http_requests"] == 1 and s["retry_http_requests"] == 1
    assert s["provider_invocations"] == 3 and s["budget_exhausted"] == 1
    assert s["cache_hits"] == 1 and s["providers_unavailable"] == 1 and s["provider_errors"] == 1


def test_v302_duplicate_identity_classifier_holds_version_artist_and_exact_md5():
    from musicvault.v3.duplicate_identity import (
        AUTO_ACTION_NONE, ST_DIFF_ARTIST, ST_EXACT_MD5, ST_HOLD_IDENTITY,
        ST_HOLD_VERSION, classify_incoming,
    )

    incoming = [
        {"file_id": "in1", "name": "Same Song (Extended Mix) - Artist.flac", "md5": "m1", "size": 100,
         "artist": "Artist", "title": "Same Song (Extended Mix)"},
        {"file_id": "in2", "name": "Other Song - Artist2.flac", "md5": "m2", "size": 100,
         "artist": "Artist2", "title": "Other Song"},
        {"file_id": "in3", "name": "Hold On - Hartshorn.flac", "md5": "m3", "size": 100,
         "artist": "Hartshorn", "title": "Hold On"},
        {"file_id": "in4", "name": "Hold On - Jakka-B.flac", "md5": "m4", "size": 100,
         "artist": "Jakka-B", "title": "Hold On"},
    ]
    existing = [
        {"file_id": "lib1", "name": "Same Song (Extended Mix).wav", "md5": "m1", "size": 100,
         "artist": "Artist", "title": "Same Song (Extended Mix)"},
        {"file_id": "lib2", "name": "Same Song (Original Mix).wav", "md5": "m5", "size": 200,
         "artist": "Artist", "title": "Same Song (Original Mix)"},
        {"file_id": "lib3", "name": "Same Song (Extended Mix).mp3", "md5": "m6", "size": 90,
         "artist": "Artist", "title": "Same Song (Extended Mix)"},
        {"file_id": "lib4", "name": "Other Song.wav", "md5": "m7", "size": 200,
         "artist": "Different", "title": "Other Song"},
    ]
    res = classify_incoming(incoming, existing)
    by_pair = {
        (p["file_a"]["file_id"], p["file_b"]["file_id"]): p
        for p in res["cross_library_candidate_pairs"] + res["intra_batch_candidate_pairs"]
    }
    assert by_pair[("in1", "lib1")]["status"] == ST_EXACT_MD5
    assert by_pair[("in1", "lib2")]["status"] == ST_HOLD_VERSION
    assert by_pair[("in1", "lib3")]["status"] == ST_HOLD_IDENTITY
    assert by_pair[("in2", "lib4")]["status"] == ST_DIFF_ARTIST
    assert by_pair[("in3", "in4")]["status"] == ST_DIFF_ARTIST
    assert res["auto_delete_permitted"] is False
    assert res["auto_action"] == AUTO_ACTION_NONE
    assert all(p["auto_action"] == AUTO_ACTION_NONE for p in by_pair.values())
    assert res["coverage"]["unique_pairs"] == res["unique_pair_count"]


def test_v302_pcm_decoded_pair_helper_is_bounded_and_never_auto_actions(tmp_path):
    import math
    import shutil
    import subprocess
    import wave

    from musicvault.v3.duplicate_identity import (
        AUTO_ACTION_NONE, ST_PCM_MATCH, ST_PCM_NOT_RUN, analyze_pcm_pair,
    )

    wav_path = tmp_path / "tone.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        frames = bytearray()
        import struct
        for i in range(800):
            frames += struct.pack("<h", int(10000 * math.sin(2 * math.pi * 440 * i / 8000)))
        wf.writeframes(bytes(frames))
    flac_path = tmp_path / "tone.flac"
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        res = analyze_pcm_pair(wav_path, flac_path)
        assert res["status"] == ST_PCM_NOT_RUN
        assert res["auto_action"] == AUTO_ACTION_NONE
        return
    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(wav_path), str(flac_path)], check=True)
    res = analyze_pcm_pair(wav_path, flac_path, max_total_bytes=10_000_000, timeout_seconds=30)
    assert res["status"] == ST_PCM_MATCH
    assert res["pcm_sha256_a"] == res["pcm_sha256_b"]
    assert res["decoded_bytes_a"] == res["decoded_bytes_b"]
    assert res["auto_action"] == AUTO_ACTION_NONE
    assert res["auto_delete_permitted"] is False
    capped = analyze_pcm_pair(wav_path, flac_path, max_total_bytes=10)
    assert capped["status"] == ST_PCM_NOT_RUN and capped["reason"] == "size_cap_exceeded"


def test_v302_flush_outbox_same_row_revision_then_engine_cells_no_false_race(tmp_path):
    """Real Reader copies expose a stale-row snapshot after a revision cell write."""
    from musicvault.v3.service import V3Service
    from musicvault.v3.sheet_v2 import FakeSheetTransport, TAB_TRACKS, TITLE, ensure_sheet_v2, sync_sheet_v2

    class CopyingSheetTransport(FakeSheetTransport):
        def get_values(self, spreadsheet_id, ranges, *args, **kwargs):
            got = super().get_values(spreadsheet_id, ranges, *args, **kwargs)
            return {k: [list(r) for r in rows] for k, rows in got.items()}

    _db, cfg = _migrated_sheet_fixture(tmp_path)
    from musicvault.v3.migrate import migrate_legacy
    from musicvault.v3.schema import V3Database
    from v3_helpers import make_legacy_db

    legacy = make_legacy_db(tmp_path / "legacy2.db")
    target = tmp_path / "v3b.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive2")
    cfg = V3Config(tmp_path / "cfg2", db_path=target)
    db = V3Database(target, initialize=False)
    tr = CopyingSheetTransport()
    created = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert created["status"] == "completed" and created["readback"]["ok"] is True
    with db.writer() as c:
        c.execute(
            "UPDATE field_decisions SET value='Techno', state='accepted', confidence='HIGH', revision=2 "
            "WHERE file_id='f2' AND field_name='genre'"
        )
    res = sync_sheet_v2(db, cfg, tr)
    assert res["projection"]["enqueued"] >= 2, res["projection"]
    assert res["outbox_after"]["conflicts"] == 0, res["outbox_after"]
    assert res["outbox_after"]["failed"] == 0 and res["outbox_after"]["applied"] >= 2
    grid = tr.spreadsheets[created["spreadsheet_id"]]["tabs"][TAB_TRACKS]
    from musicvault.v3.sheet_v2 import KEY_TO_COL

    ridx = next(i for i, row in enumerate(grid) if row and row[0] == "f2")
    assert grid[ridx][KEY_TO_COL["genre"]] == "Techno"
    assert int(grid[ridx][KEY_TO_COL["revision"]]) == 2
    assert "genre=accepted" in grid[ridx][KEY_TO_COL["authority"]]
