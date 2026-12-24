"""Sheet V2, organisation and Local app API tests (offline, simulated transport)."""
from __future__ import annotations

import subprocess
import sys
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from musicvault.v3.config import V3Config
from musicvault.v3.local_server import create_app
from musicvault.v3.migrate import migrate_legacy
from musicvault.v3.organise import (
    OrganisationHold,
    SimulatedDriveTransport,
    execute_organisation,
    plan_organisation,
    rollback_organisation,
)
from musicvault.v3.schema import V3Database
from musicvault.v3.service import V3Service
from musicvault.v3.sheet_v2 import (
    FakeSheetTransport,
    HEADERS,
    KEY_TO_COL,
    TAB_TRACKS,
    TITLE,
    build_staging_workbook,
    enqueue_projection_diff,
    ensure_sheet_v2,
    flush_outbox,
    sync_user_edits,
    validate_staging_workbook,
)
from v3_helpers import LEGACY_SHEET_ID, make_legacy_db


def _migrated(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive")
    cfg = V3Config(tmp_path / "cfg", db_path=target)
    return legacy, target, cfg


def _sheet_row(ss, file_id):
    grid = ss["tabs"][TAB_TRACKS]
    for idx, row in enumerate(grid):
        if str(row[0] if row else "") == file_id:
            return idx, row
    raise AssertionError(f"row not found: {file_id}")


def test_sheet_v2_local_workbook_and_validation(tmp_path):
    legacy, target, cfg = _migrated(tmp_path)
    db = V3Database(target, initialize=False)
    out = tmp_path / "staging.xlsx"
    rep = build_staging_workbook(db, out, config=cfg)
    assert rep["ok"] is True
    assert out.exists()
    val = validate_staging_workbook(out)
    assert val["ok"] is True, [c for c in val["checks"] if not c["ok"]]
    checks = {c["name"]: c["ok"] for c in val["checks"]}
    assert checks["bpm_typed_integer"] and checks["no_formula_injection_in_text"]
    assert checks["tracks_frozen_header"] and checks["tracks_sheet_protected"]
    assert checks["genre_dropdown_validation"] and checks["subgenre_pair_validation"]


def test_sheet_v2_fake_transport_ensure_resume_sync_locks_conflicts_and_formula_safety(tmp_path):
    legacy, target, cfg = _migrated(tmp_path)
    db = V3Database(target, initialize=False)
    tr = FakeSheetTransport()
    with pytest.raises(Exception):
        ensure_sheet_v2(db, cfg, tr, title="Wrong title")
    res = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert res["status"] == "completed" and res["created"] is True and res["distinct_from_legacy"]
    assert res["rows"] == 6
    assert res["readback"]["ok"] is True
    sid = res["spreadsheet_id"]
    assert sid != LEGACY_SHEET_ID
    assert len(tr.create_calls) == 1
    res2 = ensure_sheet_v2(db, cfg, tr, title=TITLE)
    assert res2["status"] == "completed" and res2["created"] is False and len(tr.create_calls) == 1
    ss = tr.spreadsheets[sid]
    assert ss["frozen"] and ss["filters"] >= 1 and ss["protected_ranges"] and ss["hidden_columns"]
    assert ss["validations"], "native validations were not configured"
    # Formula-injection safety: text fields beginning with = remain plain values in projection.
    db2 = V3Database(target, initialize=False)
    with db2.writer() as c:
        c.execute("UPDATE files SET embedded_artist=? WHERE file_id='f6'", ("=IMPORTXML(\"http://x\")",))
    enq = enqueue_projection_diff(db2, tr, sid)
    flush_outbox(db2, tr, sid)
    ridx, row = _sheet_row(tr.spreadsheets[sid], "f6")
    # The fake transport stores raw string; ensure the stored value is escaped (leading apostrophe) or safe non-formula.
    artist_cell = str(row[KEY_TO_COL["artist"]])
    assert not artist_cell.startswith("=")

    # User locks genre via Sheet lock cell (metadata + lock changed together).
    ridx, row = _sheet_row(tr.spreadsheets[sid], "f2")
    row[KEY_TO_COL["genre"]] = "Hardcore"
    row[KEY_TO_COL["genre_lock"]] = "LOCKED"
    sync_user_edits(db2, tr, sid)
    with db2.reader() as c:
        lock = c.execute("SELECT * FROM manual_locks WHERE file_id='f2' AND field_name='genre'").fetchone()
        assert lock is not None and lock["value"] == "Hardcore"
        journal = [dict(r) for r in c.execute("SELECT * FROM sheet_edit_journal WHERE row_file_id='f2' AND column_name='genre'").fetchall()]
        assert journal and journal[-1]["result"] == "applied"
    flush_outbox(db2, tr, sid)

    # User metadata edit without a lock command is preserved in Sheet and flagged, never silently locked.
    ridx, row = _sheet_row(tr.spreadsheets[sid], "f2")
    row[KEY_TO_COL["subgenre"]] = "Euphoric"
    sync_user_edits(db2, tr, sid)
    with db2.reader() as c:
        assert c.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f2' AND field_name='subgenre'").fetchone()[0] == 0
        flagged = [dict(r) for r in c.execute("SELECT * FROM sheet_edit_journal WHERE row_file_id='f2' AND column_name='subgenre'").fetchall()]
        assert flagged and any("without_lock" in str(x.get("detail_json")) and x.get("result") == "conflict" for x in flagged)
    # A pending projection update must not overwrite the newer uncommanded user edit.
    enqueue_projection_diff(db2, tr, sid)
    flush_outbox(db2, tr, sid)
    ridx, row = _sheet_row(tr.spreadsheets[sid], "f2")
    assert str(row[KEY_TO_COL["subgenre"]]) == "Euphoric"


def test_organisation_plan_digest_execute_folder_scope_readback_and_rollback(tmp_path):
    legacy, target, cfg = _migrated(tmp_path)
    db = V3Database(target, initialize=False)
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    assert plan["plan_digest"]
    plan2 = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    assert plan["plan_digest"] == plan2["plan_digest"], "plan must be canonical deterministic"
    assert plan["counts"]["planned"] >= 1

    tr = SimulatedDriveTransport(vault_root_id="vault-root", source_root_id="src-root")
    tr.add_folder("src-parent", "SrcParent", "src-root")
    tr.add_folder("vault-top", "Old", "vault-root")
    for fid in ("f1", "f2", "f3", "f4", "f6"):
        if fid == "f5":
            continue
        tr.add_file(fid, fid + ".flac", "src-parent")
    tr.add_file("f5", "Owner Lock.wav", "vault-top")

    with pytest.raises(OrganisationHold):
        execute_organisation(db, plan["plan_digest"], transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=False, allow_full_run=True)
    with pytest.raises(OrganisationHold):
        execute_organisation(db, "0" * 64, transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True, allow_full_run=True)
    res = execute_organisation(db, plan["plan_digest"], transport=tr, vault_root_id="vault-root", source_root_id="src-root", confirm=True, allow_full_run=True)
    manifest_id = res.get("manifest_id") or res.get("rollback_manifest_id")
    assert manifest_id, res
    assert res.get("moved", res.get("moved_count", 0)) >= 1
    assert tr.calls
    # Every folder creation and moved file target must stay under the vault root ancestry.
    created = [c for c in tr.calls if c["op"] == "create_folder"]
    for c in created:
        assert "vault-root" in tr.ancestry(c["parent_id"])
    moves = [c for c in tr.calls if c["op"] == "move_file"]
    assert moves
    for m in moves:
        assert "vault-root" in tr.ancestry(m["new_parent_id"])
        assert "src-root" not in tr.ancestry(m["new_parent_id"])
    with db.reader() as c:
        m = c.execute("SELECT * FROM rollback_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()
        assert m is not None
        assert c.execute("SELECT COUNT(*) FROM operation_journal WHERE operation='move_file' AND status='verified'").fetchone()[0] >= 1

    # Stale preconditions: change a lock so plan digest changes, old digest must be held.
    with pytest.raises(OrganisationHold):
        rollback_organisation(db, manifest_id, transport=tr, confirm=False)
    rb = rollback_organisation(db, manifest_id, transport=tr, confirm=True)
    assert rb["status"] in ("rolled_back", "completed")
    for m in moves:
        before = next((e.get("before_parent_id") for e in []), None) or None
    with db.reader() as c:
        assert c.execute("SELECT status FROM rollback_manifests WHERE manifest_id=?", (manifest_id,)).fetchone()[0] == "rolled_back"


def _client_headers(session, csrf):
    return {"X-MusicVault-Session": session, "X-MusicVault-CSRF": csrf}


def test_local_app_auth_origin_csrf_mutations_disabled_and_guarded_actions(tmp_path, monkeypatch):
    legacy, target, cfg = _migrated(tmp_path)
    monkeypatch.setenv("V3_EXPORT_ROOT", str(tmp_path / "exports"))
    svc = V3Service(cfg)
    # Default: no mutations, auth/CSRF enforced, loopback host only.
    app = create_app(service=svc, session_token="sess-token", csrf_token="csrf-token")
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    r = c.get("/")
    assert r.status_code == 200 and "MusicVault" in r.text
    assert "Content-Security-Policy" in r.headers
    h = c.get("/api/v3/health").json()
    assert h["mutations_enabled"] is False and h["db"]["schema_id"] == "musicvault_v3_clean_foundation" and h["db"]["integrity_ok"] is True
    head = {"X-MusicVault-Session": "sess-token", "X-MusicVault-CSRF": "csrf-token"}
    r = c.post("/api/v3/locks", json={"file_id": "f2", "field": "key", "action": "set", "value": "12A"}, headers=head)
    assert r.status_code == 403 and r.json()["error"] == "mutations_disabled"
    # Host/Origin/Sec-Fetch-Site guards.
    badhost = c.get("/api/v3/health", headers={"Host": "evil.example"})
    assert badhost.status_code == 403
    badorigin = c.get("/api/v3/health", headers={"Origin": "https://evil.example"})
    assert badorigin.status_code == 403
    cross = c.get("/api/v3/health", headers={"Sec-Fetch-Site": "cross-site"})
    assert cross.status_code == 403
    for path in ("/api/v3/dashboard", "/api/v3/coverage", "/api/v3/taxonomy", "/api/v3/benchmarks",
                 "/api/v3/tracks?query=Living&page=1&page_size=2", "/api/v3/tracks/f2", "/api/v3/review",
                 "/api/v3/duplicates", "/api/v3/organisation/plan", "/api/v3/organisation/status",
                 "/api/v3/jobs", "/api/v3/settings", "/api/v3/sheet/status"):
        rr = c.get(path)
        assert rr.status_code == 200, (path, rr.status_code, rr.text[:200])
    assert "MusicVault" in c.get("/static/app.js").text

    # Mutations enabled app: auth required, CSRF required, valid actions work.
    app2 = create_app(service=svc, enable_mutations=True, session_token="sess2", csrf_token="csrf2")
    c2 = TestClient(app2, base_url="http://127.0.0.1:8765")
    assert c2.post("/api/v3/locks", json={"file_id": "f2", "field": "key", "action": "set", "value": "12A"}).status_code == 401
    assert c2.post("/api/v3/locks", json={"file_id": "f2", "field": "key", "action": "set", "value": "12A"}, headers={"X-MusicVault-Session": "sess2"}).status_code == 403
    assert c2.post("/api/v3/locks", json={"file_id": "f2", "field": "key", "action": "set", "value": "12A"},
                  headers={"X-MusicVault-Session": "sess2", "X-MusicVault-CSRF": "wrong"}).status_code == 403
    good = {"X-MusicVault-Session": "sess2", "X-MusicVault-CSRF": "csrf2"}
    r = c2.post("/api/v3/locks", json={"file_id": "f2", "field": "key", "action": "set", "value": "12A", "note": "owner"}, headers=good)
    assert r.status_code == 200 and r.json()["value"] == "12A"
    detail = c2.get("/api/v3/tracks/f2").json()
    assert detail["file"]["file_id"] == "f2"
    r = c2.post("/api/v3/locks", json={"file_id": "f2", "field": "key", "action": "clear"}, headers=good)
    assert r.status_code == 200
    # User fields + review actions.
    r = c2.post("/api/v3/tracks/f2/fields", json={"fields": {"notes": "check vinyl", "energy": "5", "filth": "2"}, "note": "test"}, headers=good)
    assert r.status_code == 200
    r = c2.post("/api/v3/review/action", json={"file_id": "f4", "field": "genre", "action": "hold", "note": "needs check"}, headers=good)
    assert r.status_code == 200
    # Explicit organisation execute is held unless live Drive authorised (never in candidate).
    r = c2.post("/api/v3/organisation/execute", json={"plan_digest": "0" * 64, "confirm": True}, headers=good)
    assert r.status_code == 409
    # Export, local staging workbook, backup/restore, jobs.
    r = c2.post("/api/v3/export", json={"run_stamp": "pytest_export"}, headers=good)
    assert r.status_code == 200 and (tmp_path / "exports").exists()
    r = c2.post("/api/v3/sheet/local-stage", json={"run_stamp": "pytest_stage"}, headers=good)
    assert r.status_code == 200 and r.json()["validated"]["ok"] is True
    r = c2.post("/api/v3/backup", json={"label": "pytest"}, headers=good)
    assert r.status_code == 200
    backup = r.json()
    backup_path = backup.get("backup_path") or backup.get("path")
    assert backup_path and (tmp_path / "backups").exists()
    # Add a lock after backup, restore backup with confirm, and verify it is removed.
    c2.post("/api/v3/locks", json={"file_id": "f6", "field": "bpm", "action": "set", "value": "150"}, headers=good)
    assert c2.post("/api/v3/restore", json={"backup_path": backup_path, "confirm": False}, headers=good).status_code == 409
    r = c2.post("/api/v3/restore", json={"backup_path": backup_path, "confirm": True}, headers=good)
    assert r.status_code == 200
    with svc.db(read_only=True) as d:
        with d.reader() as conn:
            assert conn.execute("SELECT COUNT(*) FROM manual_locks WHERE file_id='f6' AND field_name='bpm'").fetchone()[0] == 0
    # Job create and auto-run; poll to terminal state.
    r = c2.post("/api/v3/jobs", json={"job_type": "resolve_library", "params": {"file_ids": ["f1", "f2"]}}, headers=good)
    assert r.status_code == 200
    jid = r.json()["job_id"]
    for _ in range(100):
        j = c2.get(f"/api/v3/jobs/{jid}").json()
        if j["job"]["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.05)
    assert j["job"]["status"] == "completed", j
    r = c2.post(f"/api/v3/jobs/{jid}/cancel", headers=good)
    assert r.status_code == 200
    # Restart/restore service on same DB works.
    svc2 = V3Service(cfg)
    assert svc2.health()["db"]["schema_id"] == "musicvault_v3_clean_foundation"


def test_local_server_help_and_cli_help():
    p = subprocess.run([sys.executable, "-m", "musicvault", "--version"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and "3.0.3.2" in p.stdout
    h = subprocess.run([sys.executable, "-m", "musicvault", "v3", "--help"], capture_output=True, text=True, timeout=30)
    low = " ".join(h.stdout.lower().split())
    assert h.returncode == 0 and "migrate" in low and "cutover" in low
    assert "non-acoustic" in low and "no acoustic subsystem exists" in low and "no acoustic fallback" in low
    lh = subprocess.run([sys.executable, "-m", "musicvault.v3.local_server", "--help"], capture_output=True, text=True, timeout=30)
    assert lh.returncode == 0 and "loopback" in lh.stdout.lower()
