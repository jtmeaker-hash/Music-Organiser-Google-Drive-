"""v2.2.3.1 universal live progress reporting.

Release acceptance coverage for the shared progress system used by every long-running operation:

* immediate start confirmation, stage, per-item lines, counters, rate and ETA;
* **no fabricated percentage or ETA** when the denominator is unknown;
* a periodic heartbeat that keeps reporting during a deliberately slow provider call;
* explicit retry / rate-limit / timeout / stalled indicators;
* accurate ``completed`` / ``failed`` / ``interrupted`` / ``cancelled`` states;
* a second terminal can read the machine-readable status with **zero database writes**, including
  beside a read-only preview;
* no phantom active operations (a dead process is reported as ``interrupted``);
* large libraries stay accurate and the terminal output stays bounded;
* options 4 and 5 show live operations rather than only execution-journal snapshots;
* the real CLI and the real interactive menu are exercised.

Every fixture is local: no network, no Google client, no provider call.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core import live_progress
from musicvault.core.live_progress import (
    SCHEMA,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_INTERRUPTED,
    STATE_RUNNING,
    STATE_STALLED,
    LiveProgress,
    operation,
    progress_operation,
    read_live_operations,
    render_live_operations,
    status_directory,
)
from musicvault.db import Database

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------


def _cfg(tmp_path: Path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    return cfg


class Sink:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _record(
    directory: Path,
    *,
    pid: int,
    state: str = STATE_RUNNING,
    label: str = "research",
    age_seconds: float = 0.0,
    progress_age_seconds: float = 0.0,
    **overrides,
) -> Path:
    now = datetime.now(timezone.utc)
    updated = (now - timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    progressed = (now - timedelta(seconds=progress_age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {
        "schema": SCHEMA,
        "id": f"test{pid}",
        "pid": pid,
        "label": label,
        "operation": label,
        "state": state,
        "stage": "research queue",
        "stage_index": 2,
        "stages_seen": ["starting", "research queue"],
        "started_utc": updated,
        "updated_utc": updated,
        "finished_utc": "" if state == STATE_RUNNING else updated,
        "last_progress_utc": progressed,
        "total": 10,
        "processed": 4,
        "percent": 40.0,
        "rate_per_second": 0.5,
        "eta_seconds": 12.0,
        "elapsed_seconds": 8.0,
        "stalled": False,
        "current": {"name": "Da Tweekaz - Wolves.flac", "provider": "GetSongBPM", "operation": "GET track"},
        "counters": {
            "processed": 4,
            "eligible": 4,
            "held": 1,
            "recovered": 2,
            "skipped": 0,
            "failed": 1,
            "deferred": 0,
            "retries": 1,
            "rate_limits": 1,
            "timeouts": 0,
            "errors": 0,
        },
        "flags": {"retries": 1, "rate_limits": 1, "timeouts": 0, "errors": 0},
        "messages": ["rate_limited:GetSongBPM"],
        "detail": "",
        "database_writes": 0,
    }
    record.update(overrides)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"op-{pid}-{record['id']}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------------------------
# Terminal reporting
# ---------------------------------------------------------------------------------------------


def test_start_stage_items_report_counts_rate_eta_and_counters(tmp_path):
    sink = Sink()
    progress = LiveProgress(
        "Metadata research",
        total=10,
        write=sink,
        config=_cfg(tmp_path),
        heartbeat_seconds=0,
        min_emit_seconds=0,
    )
    progress.start()
    assert "▶ Metadata research started" in sink.lines[0]
    assert "total=10" in sink.lines[0]
    assert any("progress --live" in line for line in sink.lines)

    progress.set_stage("research queue")
    assert "stage 1: research queue" in sink.text

    for index in range(1, 6):
        progress.item(f"track-{index}", provider="GetSongBPM", counters={"recovered": 1})
    text = sink.text
    assert "5/10" in text and "50%" in text
    assert "track-5" in text
    assert "via GetSongBPM" in text
    assert "elapsed" in text and "rate" in text and "eta" in text
    assert "recovered=5" in text

    progress.retry("GetSongBPM", "HTTP 503", attempt=2, delay_seconds=3)
    progress.rate_limited("GetSongBPM", retry_after=30)
    progress.timeout("GetSongBPM", seconds=20)
    progress.note("provider cooldown until 12:40")
    text = sink.text
    assert "RETRY GetSongBPM attempt 2" in text
    assert "RATE LIMITED GetSongBPM" in text
    assert "TIMEOUT GetSongBPM" in text
    assert "provider cooldown" in text

    progress.finish()
    snapshot = progress.snapshot()
    assert snapshot["state"] == STATE_COMPLETED
    assert snapshot["flags"] == {"retries": 1, "rate_limits": 1, "timeouts": 1, "errors": 0}
    assert snapshot["database_writes"] == 0


def test_unknown_denominator_never_invents_percent_or_eta(tmp_path):
    sink = Sink()
    progress = LiveProgress(
        "Library audit",
        total=None,
        write=sink,
        config=_cfg(tmp_path),
        heartbeat_seconds=0,
        min_emit_seconds=0,
    )
    progress.start()
    progress.set_stage("evaluating tracks")
    progress.item("track-1")
    progress.item("track-2")

    assert progress.percent is None
    assert progress.eta_seconds is None
    assert "total unknown" in sink.text
    assert "%" not in sink.text.replace("0%", "")  # no percentage token at all
    snapshot = progress.snapshot()
    assert snapshot["percent"] is None
    assert snapshot["eta_seconds"] is None
    assert snapshot["total"] is None

    # Once a real denominator is measured, the numbers become available.
    progress.set_total(4)
    progress.item("track-3")
    progress.item("track-4")
    assert progress.percent == 100.0
    assert progress.snapshot()["percent"] == 100.0


def test_heartbeat_keeps_reporting_during_a_slow_provider_call(tmp_path):
    sink = Sink()
    progress = LiveProgress(
        "Acoustic analysis",
        total=100,
        write=sink,
        config=_cfg(tmp_path),
        heartbeat_seconds=0.05,
        stall_seconds=0.15,
        min_emit_seconds=0.0,
    )
    progress.start()
    progress.provider("Google Drive", "GET ranged audio")
    before = len(sink.lines)
    # A deliberately slow provider call: the main thread does nothing at all.
    time.sleep(0.3)
    beats = [line for line in sink.lines[before:] if "heartbeat" in line]
    assert beats, "a slow provider call must still produce heartbeats"
    assert "STALLED" in sink.text or progress.stalled
    assert progress.snapshot()["stalled"] is True

    progress.item("track-1", counters={"recovered": 1})
    assert progress.stalled is False
    progress.finish()
    assert progress.snapshot()["state"] == STATE_COMPLETED


def test_states_are_accurate_for_completed_failed_interrupted_and_cancelled(tmp_path):
    cfg = _cfg(tmp_path)
    sink = Sink()

    with operation(cfg, "completed op", write=sink, heartbeat_seconds=0) as progress:
        progress.item("t1")
    assert progress.snapshot()["state"] == STATE_COMPLETED

    with pytest.raises(RuntimeError):
        with operation(cfg, "failing op", write=sink, heartbeat_seconds=0) as failing:
            failing.item("t1")
            raise RuntimeError("provider exploded")
    assert failing.snapshot()["state"] == STATE_FAILED
    assert "provider exploded" in failing.snapshot()["detail"]

    with pytest.raises(KeyboardInterrupt):
        with operation(cfg, "interrupted op", write=sink, heartbeat_seconds=0) as interrupted:
            interrupted.item("t1")
            raise KeyboardInterrupt
    assert interrupted.snapshot()["state"] == STATE_INTERRUPTED

    with operation(cfg, "cancelled op", write=sink, heartbeat_seconds=0) as cancelled:
        cancelled.item("t1")
        cancelled.cancel("operator declined the preview")
    assert cancelled.snapshot()["state"] == STATE_CANCELLED


def test_large_library_is_accurate_and_keeps_output_bounded(tmp_path):
    sink = Sink()
    progress = LiveProgress(
        "Library preview",
        total=5000,
        write=sink,
        config=_cfg(tmp_path),
        heartbeat_seconds=0,
        min_emit_seconds=3600,  # only the final item is guaranteed to print
    )
    progress.start()
    for index in range(5000):
        progress.item(f"track-{index}", counters={"eligible": 1})
    progress.finish()

    assert progress.snapshot()["processed"] == 5000
    assert progress.snapshot()["percent"] == 100.0
    assert len(sink.lines) < 15, len(sink.lines)
    assert "5000/5000" in sink.text


def test_progress_operation_decorator_and_deep_notes(tmp_path):
    cfg = _cfg(tmp_path)
    sink = Sink()

    @progress_operation("Decorated plan", operation_name="decorated")
    def plan(config, limit=3):
        live_progress.note_item("deep-track", provider="SonoVault")
        live_progress.note("deep code can report without a parameter")
        return live_progress.current() is not None

    assert plan(cfg) is True
    assert live_progress.current() is None  # no leaked active operation
    report = read_live_operations(cfg)
    assert report["active"] == 0
    assert report["operations"][0]["state"] == STATE_COMPLETED
    assert report["operations"][0]["processed"] == 1
    assert report["operations"][0]["current"]["name"] == "deep-track"


# ---------------------------------------------------------------------------------------------
# Records, the reader and the second terminal
# ---------------------------------------------------------------------------------------------


def test_status_records_make_progress_readable_without_a_database_write(tmp_path):
    cfg = _cfg(tmp_path)
    assert not Path(cfg.db_path).exists()
    sink = Sink()

    with operation(cfg, "Metadata recovery plan", write=sink, heartbeat_seconds=0) as progress:
        progress.set_stage("evaluating stored evidence", total=2)
        progress.item("f1", counters={"recovered": 1})
        progress.item("f2", counters={"held": 1})
        read_mid_run = read_live_operations(cfg)
        assert read_mid_run["active"] == 1
        assert read_mid_run["operations"][0]["state"] == STATE_RUNNING
        assert read_mid_run["operations"][0]["processed"] == 2

    assert not Path(cfg.db_path).exists(), "monitoring must never create or mutate the database"
    files = list((status_directory(cfg)).glob("op-*.json"))
    assert files, "a status record must exist for a second terminal"
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["database_writes"] == 0
    assert payload["state"] == STATE_COMPLETED

    after = read_live_operations(cfg)
    assert after["active"] == 0
    assert after["operations"][0]["state"] == STATE_COMPLETED
    assert after["database_writes"] == 0


def test_reader_never_reports_a_dead_process_as_active(tmp_path):
    cfg = _cfg(tmp_path)
    directory = status_directory(cfg)
    _record(directory, pid=999_999, label="phantom research", state=STATE_RUNNING)

    report = read_live_operations(cfg)
    assert report["active"] == 0
    entry = report["operations"][0]
    assert entry["state"] == STATE_INTERRUPTED
    assert entry["recorded_state"] == STATE_RUNNING
    assert entry["active"] is False
    assert entry["pid_alive"] is False
    text = render_live_operations(report)
    assert "INTERRUPTED" in text
    assert "phantom research" in text


def test_reader_flags_a_stalled_but_live_operation(tmp_path):
    cfg = _cfg(tmp_path)
    directory = status_directory(cfg)
    _record(
        directory,
        pid=os.getpid(),
        label="stuck research",
        state=STATE_RUNNING,
        age_seconds=120,
        progress_age_seconds=120,
    )
    report = read_live_operations(cfg)
    assert report["active"] == 1
    entry = report["operations"][0]
    assert entry["state"] == STATE_STALLED
    assert entry["stalled"] is True
    assert entry["progress_age_seconds"] >= 100
    assert "[STALLED]" in render_live_operations(report)


def test_render_shows_stage_current_provider_counters_and_flags(tmp_path):
    cfg = _cfg(tmp_path)
    _record(status_directory(cfg), pid=os.getpid())
    text = render_live_operations(read_live_operations(cfg))
    assert "Active operations: 1" in text
    assert "research" in text
    assert "stage research queue" in text
    assert "4/10" in text and "40%" in text
    assert "Da Tweekaz - Wolves.flac" in text
    assert "via GetSongBPM" in text
    assert "held=1" in text and "recovered=2" in text and "failed=1" in text
    assert "retries=1" in text and "rate_limits=1" in text
    assert "last: rate_limited:GetSongBPM" in text


def test_disabled_progress_prints_nothing_and_writes_no_record(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    sink = Sink()
    monkeypatch.setenv("MUSICVAULT_PROGRESS", "off")
    with operation(cfg, "silent op", write=sink) as progress:
        progress.item("t1")
    assert sink.lines == []
    assert progress.enabled is False
    assert list(status_directory(cfg).glob("op-*.json")) == []


# ---------------------------------------------------------------------------------------------
# Real CLI and real menu
# ---------------------------------------------------------------------------------------------


def test_cli_progress_live_reads_a_second_terminal_status(tmp_path):
    cfg = _cfg(tmp_path)
    _record(status_directory(cfg), pid=os.getpid(), label="live research")
    export = tmp_path / "live.json"
    env = dict(os.environ)
    env["MUSICVAULT_CONFIG_DIR"] = str(tmp_path)
    env.pop("MUSICVAULT_PROGRESS", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "musicvault",
            "progress",
            "--live",
            "--once",
            "--export-json",
            str(export),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    output = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 0, output
    assert "live operations" in output
    assert "Active operations: 1" in output
    assert "live research" in output
    assert "stage research queue" in output
    assert "Da Tweekaz - Wolves.flac" in output
    assert "No local database yet" not in output
    # Machine-readable status for a second terminal or a script.
    payload = json.loads(export.read_text(encoding="utf-8"))
    assert payload["live"]["active"] == 1
    assert payload["live"]["operations"][0]["label"] == "live research"
    assert payload["live"]["database_writes"] == 0


def test_cli_progress_live_reports_no_phantom_when_nothing_runs(tmp_path):
    env = dict(os.environ)
    env["MUSICVAULT_CONFIG_DIR"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "musicvault", "progress", "--live", "--once"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    output = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 0, output
    assert "Active operations: 0" in output


def test_menu_option_four_and_five_show_live_operations(tmp_path, monkeypatch, capsys):
    from musicvault.cli import menu

    cfg = _cfg(tmp_path)
    Database(cfg.db_path)
    _record(status_directory(cfg), pid=os.getpid(), label="active parent plan", stage="evaluating candidates")

    monkeypatch.setattr(menu, "_confirm", lambda *args, **kwargs: False)
    menu._progress(cfg)
    out = capsys.readouterr().out
    assert "live operations" in out
    assert "Active operations: 1" in out
    assert "active parent plan" in out
    assert "musicvault progress --live --watch" in out

    monkeypatch.setattr(menu, "_ask", lambda *args, **kwargs: "")
    calls: dict = {}
    monkeypatch.setattr(
        menu,
        "run_master_progress",
        lambda *a, **k: calls.update({"called": True}) or {},
    )
    menu._master_progress(cfg, Database(cfg.db_path))
    out = capsys.readouterr().out
    assert "Active operations: 1" in out
    assert "active parent plan" in out
    assert calls.get("called") is True


def test_real_key_audit_action_reports_start_and_finish(tmp_path, capsys):
    from musicvault.cli.v223 import run_key_hold_audit

    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    run_key_hold_audit(cfg, db, scope="all")
    out = capsys.readouterr().out
    assert "▶ Key hold audit started" in out
    assert "■ Key hold audit completed" in out
    report = read_live_operations(cfg)
    entry = report["operations"][0]
    assert entry["state"] == STATE_COMPLETED
    assert entry["stage"] in ("classifying key holds", "starting")


def _research_stub(monkeypatch, tracks):
    """A deliberately slow provider: each track reports after a real pause."""
    from musicvault.cli import commands
    from musicvault.core.progress import ResearchProgressEvent
    from musicvault.core.researcher import ResearchRunSummary

    def fake_batch(**kwargs):
        callback = kwargs["progress_event_callback"]
        for index, track in enumerate(tracks, start=1):
            callback(
                ResearchProgressEvent(
                    kind="attempt",
                    index=index,
                    total=len(tracks),
                    name=track.name,
                    file_id=track.file_id,
                    status="success",
                    candidate_count=1,
                ),
                track,
            )
            time.sleep(0.05)
        summary = ResearchRunSummary()
        summary.attempted = len(tracks)
        summary.completed_tracks = len(tracks)
        summary.matched_verified = len(tracks)
        summary.queue_size = len(tracks)
        return summary

    monkeypatch.setattr(commands, "execute_research_batch", fake_batch)


def _research_tracks(db: Database, count: int = 2):
    from musicvault.models import Track, TrackMetadata

    tracks = []
    for index in range(1, count + 1):
        track = Track(
            f"f{index}",
            f"Da Tweekaz - T{index}.flac",
            is_live_source=True,
            metadata=TrackMetadata(
                version="v1", artist="Da Tweekaz", title=f"T{index}", duration=200.0
            ),
        )
        db.save_track(track)
        tracks.append(track)
    return tracks


def test_cli_research_reports_live_progress_with_a_slow_provider(tmp_path, monkeypatch, capsys):
    from musicvault.cli import commands

    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    tracks = _research_tracks(db)
    _research_stub(monkeypatch, tracks)

    commands.run_research(cfg, db, limit=2)

    out = capsys.readouterr().out
    assert "▶ Metadata research started" in out
    assert "■ Metadata research completed" in out
    record = read_live_operations(cfg)["operations"][0]
    assert record["state"] == STATE_COMPLETED
    assert record["processed"] == 2
    assert record["total"] == 2
    assert record["percent"] == 100.0


def test_menu_research_option_reports_live_progress(tmp_path, monkeypatch, capsys):
    from musicvault.cli import menu

    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)
    tracks = _research_tracks(db)
    _research_stub(monkeypatch, tracks)

    answers = iter(["2", "2", "", "0"])
    monkeypatch.setattr("builtins.input", lambda *args, **kwargs: next(answers))
    menu.main_menu(cfg, db)

    out = capsys.readouterr().out
    assert "▶ Metadata research started" in out
    assert "■ Metadata research completed" in out
    assert "live_progress" not in out  # no internal path leaks into operator output
    record = read_live_operations(cfg)["operations"][0]
    assert record["processed"] == 2
    assert record["state"] == STATE_COMPLETED


def test_interrupted_action_records_the_interrupted_state(tmp_path, monkeypatch, capsys):
    from musicvault.core import key_recovery_audit
    from musicvault.cli.v223 import run_key_hold_audit

    cfg = _cfg(tmp_path)
    db = Database(cfg.db_path)

    def _boom(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(key_recovery_audit, "classify_key_holds", _boom)
    with pytest.raises(KeyboardInterrupt):
        run_key_hold_audit(cfg, db, scope="all")
    out = capsys.readouterr().out
    assert "interrupted" in out
    entry = read_live_operations(cfg)["operations"][0]
    assert entry["state"] == STATE_INTERRUPTED
