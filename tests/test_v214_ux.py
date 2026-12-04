"""v2.1.4 P4: live-engine detection and the consolidated `run` entrypoint (no Drive, no writes)."""
from __future__ import annotations

import argparse

from musicvault.core.process import detect_engine_jobs
from musicvault.__main__ import build_parser


def _table():
    return [
        {"pid": 10, "argv": ["tmux", "new-session", "-s", "musicvault_prod"]},
        {"pid": 11, "argv": ["tmux: server", "new-session", "-s", "musicvault_prod"]},
        {"pid": 12, "argv": ["/usr/bin/python3", "-m", "musicvault", "run", "--scope", "all"]},
        {"pid": 13, "argv": ["/usr/bin/python3", "-m", "musicvault", "status"]},
        {"pid": 14, "argv": ["/usr/bin/python3", "-m", "musicvault", "--version"]},
        {"pid": 15, "argv": ["bash", "-lc", "musicvault run"]},
        {"pid": 16, "argv": ["/opt/musicvault/.venv/bin/musicvault", "research"]},
    ]


def test_tmux_session_is_not_an_engine_job():
    result = detect_engine_jobs(_table)
    assert result["available"] is True
    assert result["status"] == "active"
    assert result["engine_job_count"] == 2
    assert sorted(job["subcommand"] for job in result["engine_jobs"]) == ["research", "run"]
    assert result["tmux_session_count"] == 2
    assert {s["session"] for s in result["tmux_sessions"]} == {"musicvault_prod"}
    # Quick read-only commands are not jobs.
    assert all(job["subcommand"] not in ("status", "--version") for job in result["engine_jobs"])


def test_unreadable_process_table_is_unknown_not_idle():
    def _denied():
        raise PermissionError("proot: /proc not readable")

    result = detect_engine_jobs(_denied)
    assert result["available"] is False
    assert result["status"] == "unknown"
    assert result["engine_jobs"] == []
    assert "not readable" in result["reason"]


def test_idle_is_only_reported_when_the_table_was_actually_read():
    result = detect_engine_jobs(lambda: [{"pid": 20, "argv": ["bash"]}])
    assert result["available"] is True
    assert result["status"] == "idle"
    assert result["engine_job_count"] == 0


def test_run_entrypoint_defaults_resume_with_acoustic_enabled():
    parser = build_parser()
    args = parser.parse_args(["run"])
    assert args.command == "run"
    assert args.scope == "all"
    assert args.no_acoustic is False
    assert args.fresh is False
    assert args.dry_run is False
    assert args.max_acoustic_mib == 64.0


def test_run_status_reports_engine_jobs(tmp_path):
    from musicvault.cli.commands import run_status
    from tests.test_v212_acoustic_executor import _cfg, _db

    cfg = _cfg(tmp_path)
    db = _db(cfg)
    report = run_status(cfg, db)
    assert "engine_jobs" in report
    assert report["engine_jobs"]["status"] in ("active", "idle", "unknown")
