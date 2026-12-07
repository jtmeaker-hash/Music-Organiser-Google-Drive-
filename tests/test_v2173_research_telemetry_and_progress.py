"""v2.1.7.3 research telemetry, scope, audit and progress regressions (offline, synthetic).

These fixtures reproduce the Run #5 shape with synthetic exact IDs and a temporary SQLite database:
1,489 inspected records that produced no durable progress, 1,815 deferred enrichment rows, a
five-day-old "next retry" stamp and 93 terminal-looking records that no engine attempt ever produced.
No provider is contacted, no Google client is constructed and no row is written outside the
temporary database.

Coverage map (requested by the release brief):

* P1 — epoch-inspected vs actual attempts vs terminal outcomes vs globally due work; future-only
  retry telemetry; resume reopening overdue deferrals without repeating terminal research; legacy
  zero-attempt eligibility.
* P2 — mixed Source/Vault populations; `--scope source` does not silently research the Vault;
  placement never establishes metadata completeness.
* P3 — the phantom `all_core_fields_resolved` hold is gone and resolved records are counted.
* P4 — the monitor reads a database whose writer lock is held, cannot write, and reports unknown
  instead of zero.
* P5 — reported provider policy matches request and persistent-cache permission.
"""
from __future__ import annotations

import sqlite3
from argparse import Namespace
from datetime import datetime, timedelta, timezone

import pytest

from musicvault.cli.progress_report import collect_progress, render_progress, run_progress
from musicvault.config import Config
from musicvault.core.inventory import scan_root
from musicvault.core.library_audit import _outstanding_checks, build_library_audit
from musicvault.core.process import classify_pause_state, run_process
from musicvault.core.progress import STATE_MISSING, STATE_RESOLVED, DisplayField
from musicvault.core.provider_policy import (
    _OPEN_CACHE_FAMILIES,
    ProviderPolicy,
    effective_provider_policy,
)
from musicvault.db import Database, _utc_iso
from musicvault.db_lock import database_lock
from musicvault.models import Candidate, TrackMetadata
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus


# --------------------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------------------

def _item(file_id: str, root_id: str, title: str):
    return {
        "id": file_id,
        "name": f"{title}.flac",
        "parents": [root_id],
        "scanned_parent": root_id,
        "md5Checksum": "v1",
        "mimeType": "audio/flac",
    }


class Drive:
    """Minimal deterministic Drive listing keyed by the configured root IDs."""

    def __init__(self, source_root: str, vault_root: str, source, vault):
        self.source_root = source_root
        self.vault_root = vault_root
        self.source = list(source)
        self.vault = list(vault)

    def scan_inventory(self, root_id):
        return iter(self.source if root_id == self.source_root else self.vault)


def _library(tmp_path, source_titles, vault_titles=()):
    """One hydrated library: source and Vault listings, identities, no research evidence yet."""
    config = Config(tmp_path)
    db = Database(config.db_path)
    source = [_item(fid, config.source_folder_id, title) for fid, title in source_titles]
    vault = [_item(fid, config.vault_folder_id, title) for fid, title in vault_titles]
    drive = Drive(config.source_folder_id, config.vault_folder_id, source, vault)
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    for fid, title in list(source_titles) + list(vault_titles):
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(
                version="v1", artist="Artist", title=title, duration=180.0, identity_origin="embedded"
            ),
        )
    return config, db, drive


def _arguments(**changes):
    return Namespace(
        **{
            "scope": "all",
            "limit": 0,
            "batch_size": 10,
            "cooldown": 0,
            "concurrency": 1,
            "resume": False,
            "inventory_only": False,
            "dry_run": False,
            "file_id": [],
            "provider": "",
            **changes,
        }
    )


def _set(db: Database, file_id: str, **columns):
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with db._get_connection() as conn, conn:
        conn.execute(
            f"UPDATE tracks SET {assignments} WHERE file_id = ?", (*columns.values(), file_id)
        )


class StubProvider:
    """A MusicBrainz-shaped stub. It never touches the network."""

    source_family = "musicbrainz"
    stats: dict = {}

    def __init__(self, status_for=None, retry_until_utc: str = ""):
        self.calls = []
        self.status_for = status_for or (lambda _title: ProviderStatus.EMPTY)
        self.retry_until_utc = retry_until_utc

    def can_request(self) -> bool:
        return True

    def remaining_cooldown_seconds(self) -> float:
        return 0.0

    def search_detailed(self, artist, title, isrc=""):
        self.calls.append(title)
        status = self.status_for(title)
        return [], ProviderCallOutcome(
            "MusicBrainz",
            status,
            request_made=False,
            retry_until_utc=self.retry_until_utc if status == ProviderStatus.COOLDOWN_DEFERRED else "",
        )


def _past(days: int = 5) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _future(hours: int = 3) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


# --------------------------------------------------------------------------------------------------
# P1 — Run #5 conditions
# --------------------------------------------------------------------------------------------------

def test_run5_shape_separates_inspected_attempts_terminal_and_due_work(tmp_path):
    """Overdue retry stamps plus cooldown deferrals must never report "0 eligible research"."""
    titles = [(f"DU{i:02d}", f"Deferred {i}") for i in range(6)]
    config, db, drive = _library(tmp_path, titles)
    for fid, _title in titles:
        # Run #5 shape: pending work, retry stamp already five days overdue.
        _set(db, fid, research_status="pending", research_next_retry_utc=_past())

    stub = StubProvider(
        status_for=lambda _t: ProviderStatus.COOLDOWN_DEFERRED,
        retry_until_utc=_past(),
    )
    result = run_process(
        config,
        db,
        drive,
        _arguments(),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )

    telemetry = result["research_telemetry"]
    assert result["status"] == "paused"
    assert result["eligible_research"] == len(titles)  # globally due, not epoch-relative
    assert result["epoch_eligible_research"] == 0  # this epoch inspected every row it could
    assert telemetry["globally_due_now"] == len(titles)
    assert telemetry["epoch_inspected"] == len(titles)
    assert telemetry["actual_attempts"] == 0
    assert telemetry["terminal_outcomes"] == {}
    assert telemetry["inspected_outcomes"] == {"pending": len(titles)}
    assert result["research_selected"] == 0
    # A five-day-old deadline is history; it is never reported as the next retry.
    assert result["next_retry_utc"] == ""
    assert result["ignored_past_retry_utc"] != ""
    assert "due now" in result["reason"]
    assert "none are due now" not in result["reason"]
    # The persisting deferral stamps are already overdue, so the backlog is due now, not future.
    assert result["progress_breakdown"]["deferred_enrichment_due_now"] == len(titles)
    assert result["enrichment_deferred_future"] == 0


def test_pause_state_names_due_deferrals_separately_from_future_ones():
    due = classify_pause_state(0, 0, deferred_enrichment=0, deferred_enrichment_due_now=12)
    assert due["status"] == "paused"
    assert "12 enrichment item(s) are due now" in due["reason"]
    assert due["breakdown"]["deferred_enrichment_due_now"] == 12

    future = classify_pause_state(
        0, 0, deferred_enrichment=4, deferred_next_due_utc=_future(), deferred_enrichment_due_now=0
    )
    assert "none are due now" in future["reason"]

    complete = classify_pause_state(0, 0, deferred_enrichment=0, deferred_enrichment_due_now=0)
    assert complete["status"] == "complete"


# --------------------------------------------------------------------------------------------------
# P1 — consecutive resume epochs and legacy zero-attempt eligibility
# --------------------------------------------------------------------------------------------------

def test_consecutive_resume_epochs_reopen_deferred_and_never_repeat_terminal_research(tmp_path):
    config, db, drive = _library(tmp_path, [("DEFER", "Deferred"), ("DONE", "Done")])

    def status_for(title: str):
        return ProviderStatus.COOLDOWN_DEFERRED if title == "Deferred" else ProviderStatus.EMPTY

    stub = StubProvider(status_for=status_for)
    first = run_process(
        config,
        db,
        drive,
        _arguments(),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )
    assert first["research_telemetry"]["epoch"] == 1
    assert sorted(stub.calls) == ["Deferred", "Done"]
    assert first["research_telemetry"]["actual_attempts"] == 1

    second = run_process(
        config,
        db,
        drive,
        _arguments(resume=True),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )
    assert second["run_id"] == first["run_id"]
    assert second["research_telemetry"]["epoch"] == 2
    # The overdue deferred track is reopened in the new epoch...
    assert stub.calls.count("Deferred") == 2
    # ...and the terminal no_match track is not researched again.
    assert stub.calls.count("Done") == 1
    assert second["research_telemetry"]["actual_attempts"] == 0

    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM process_runs").fetchone()[0] == 1


def test_legacy_zero_attempt_records_are_eligible_and_not_counted_as_complete(tmp_path):
    titles = [(f"LEG{i}", f"Legacy {i}") for i in range(3)]
    config, db, drive = _library(tmp_path, titles)
    for fid, _title in titles:
        # The v2.1 migration backfill: a terminal status with no engine attempt.
        _set(
            db,
            fid,
            research_status="success",
            research_attempts=0,
            research_version="v1",
            research_next_retry_utc="",
            provider_calls_json="{}",
        )

    before = db.get_research_work_breakdown(scope="all")
    assert before["totals"]["legacy_zero_attempt"] == 3
    assert before["totals"]["terminal_complete"] == 0
    assert before["totals"]["completion_percent"] == 0.0
    assert db.get_live_tracks_for_research(1, count_only=True, scope="all") == 3
    assert db.get_live_tracks_for_research(
        1, count_only=True, scope="all", queue_class="unattempted"
    ) == 3

    stub = StubProvider()
    result = run_process(
        config,
        db,
        drive,
        _arguments(),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )
    assert len(stub.calls) == 3
    assert result["research_selected"] == 3

    after = db.get_research_work_breakdown(scope="all")
    assert after["totals"]["legacy_zero_attempt"] == 0
    assert after["totals"]["terminal_complete"] == 3
    assert after["totals"]["completion_percent"] == 100.0

    # Eligibility was corrected without a forced refresh: a later pass issues no provider call.
    rerun = run_process(
        config,
        db,
        drive,
        _arguments(),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )
    assert len(stub.calls) == 3
    assert rerun["research_telemetry"]["actual_attempts"] == 0
    assert rerun["research_selected"] == 0


def test_past_and_future_retry_stamps_are_reported_separately(tmp_path):
    config, db, _drive = _library(tmp_path, [("PAST", "Past"), ("FUTURE", "Future")])
    future = _future()
    watermark = _utc_iso()
    for fid, retry in (("PAST", _past()), ("FUTURE", future)):
        _set(
            db,
            fid,
            research_status="retryable_failure",
            research_incomplete=1,
            research_attempts=1,
            research_version="v1",
            research_next_retry_utc=retry,
            research_last_utc=watermark,
        )

    queue = db.get_research_queue_diagnostics(scope="all")
    assert queue["due_now"] == 1
    assert queue["deferred_retry_not_due"] == 1
    assert queue["earliest_next_retry_utc"] == future

    summary = db.get_last_research_run_summary()
    assert summary["next_retry_utc"] == future
    assert summary["future_retry_count"] == 1
    assert summary["stale_past_retry_count"] == 1


# --------------------------------------------------------------------------------------------------
# P2 — source/Vault equivalence and scope agreement
# --------------------------------------------------------------------------------------------------

def test_scope_all_researches_source_and_vault_equivalently(tmp_path):
    config, db, drive = _library(
        tmp_path, [("SRC1", "Source One")], [("VLT1", "Vault One")]
    )
    stub = StubProvider()
    result = run_process(
        config,
        db,
        drive,
        _arguments(scope="all"),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )
    assert sorted(stub.calls) == ["Source One", "Vault One"]
    assert result["scope"] == "all"
    roots = result["research_by_root"]
    assert roots["source"]["terminal_complete"] == 1
    assert roots["vault"]["terminal_complete"] == 1
    assert roots["source"]["completion_percent"] == 100.0
    assert roots["vault"]["completion_percent"] == 100.0


def test_scope_source_never_silently_researches_the_vault(tmp_path):
    config, db, drive = _library(
        tmp_path, [("SRC1", "Source One")], [("VLT1", "Vault One")]
    )
    stub = StubProvider()
    result = run_process(
        config,
        db,
        drive,
        _arguments(scope="source"),
        policy=ProviderPolicy(config),
        providers_override={"mb": stub},
    )
    assert stub.calls == ["Source One"]
    assert result["research_by_root"]["vault"]["terminal_complete"] == 0
    # Diagnostics resolved through the same contract agree with the scheduler.
    assert db.get_live_tracks_for_research(1, count_only=True, scope="source") == 0
    assert db.get_live_tracks_for_research(1, count_only=True, scope="vault") == 1


def test_placement_in_the_vault_is_not_metadata_completeness(tmp_path):
    config, db, _drive = _library(tmp_path, [], [("VLT1", "Vault One")])
    breakdown = db.get_research_work_breakdown(scope="all")
    assert breakdown["roots"]["vault"]["pending_due"] == 1
    assert breakdown["roots"]["vault"]["terminal_complete"] == 0
    assert breakdown["roots"]["vault"]["completion_percent"] == 0.0
    assert breakdown["totals"]["work_remaining"] == 1


# --------------------------------------------------------------------------------------------------
# P3 — phantom hold
# --------------------------------------------------------------------------------------------------

def _resolved_fields():
    return {
        "genre": DisplayField(field="genre", value="Hardstyle", confidence="HIGH", state=STATE_RESOLVED),
        "subgenre": DisplayField(field="subgenre", value="", confidence="", state=STATE_MISSING),
        "bpm": DisplayField(field="bpm", value="150", confidence="HIGH", state=STATE_RESOLVED),
        "key": DisplayField(field="key", value="6A", confidence="HIGH", state=STATE_RESOLVED),
    }


def _serialized(fields):
    return {
        name: {
            "value": item.value or None,
            "confidence": item.confidence or None,
            "state": item.state,
            "provenance": "",
            "reason": item.reason or None,
        }
        for name, item in fields.items()
    }


def test_resolved_record_has_no_phantom_metadata_hold():
    checks = _outstanding_checks(
        {
            "file_id": "F1",
            "name": "Artist - Track.flac",
            "fields": _serialized(_resolved_fields()),
            "field_actions": {
                "genre": {"action": "reuse", "reason": "field_resolved_by_evidence"},
                "subgenre": {"action": "optional_blank", "reason": "optional_field_blank"},
                "bpm": {"action": "reuse", "reason": "field_resolved_by_evidence"},
                "key": {"action": "reuse", "reason": "field_resolved_by_evidence"},
            },
            "readiness_reasons": "all_core_fields_resolved",
            "acoustic_evidence": {"currency": "current", "present": True},
        }
    )
    assert checks["metadata"] == []
    assert checks["metadata_outstanding_count"] == 0
    assert [gap["reason"] for gap in checks["optional_gaps"]] == ["subgenre:missing_optional"]


def _candidate():
    return Candidate(
        provider="SonoVault",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=["Hardstyle"],
        bpm=150,
        key="6A",
        verification="Duration supported",
        source_family="sonovault",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        content_version="v1",
    )


def test_fully_resolved_audit_counts_a_verified_record_without_a_phantom_hold(tmp_path):
    config, db, _drive = _library(tmp_path, [("SRC1", "Track")])
    db.update_research_result(
        "SRC1",
        status="success",
        version="v1",
        candidates=[_candidate()],
        provider_calls={"_meta": {"lookup_complete": True}},
        research_incomplete=False,
    )
    report = build_library_audit(db, config, scope="all")
    record = {entry["file_id"]: entry for entry in report["records"]}["SRC1"]
    assert record["verification"]["core_fields_ready"] is True
    assert record["outstanding"]["metadata_outstanding_count"] == 0
    assert record["outstanding"]["metadata"] == []
    assert not [
        hold for hold in record["holds"] if "all_core_fields_resolved" in str(hold)
    ]
    assert not [
        hold for hold in record["holds"] if hold.get("axis") == "metadata"
    ]


# --------------------------------------------------------------------------------------------------
# P4 — live progress beside a held writer lock
# --------------------------------------------------------------------------------------------------

def test_progress_reads_while_the_writer_lock_is_held_and_cannot_write(tmp_path, capsys):
    config, db, _drive = _library(
        tmp_path, [(f"SRC{i}", f"Source {i}") for i in range(4)], [("VLT1", "Vault One")]
    )
    _set(db, "SRC0", research_status="success", research_attempts=1, research_version="v1")
    audit_before = _count(db, "audit_log")
    tracks_before = _count(db, "tracks")

    with database_lock(config.db_path):
        monitor = Database(config.db_path, initialize=False, read_only=True)
        snapshot = collect_progress(monitor, config)
        rendered = render_progress(snapshot, width=200)

    assert snapshot["read_only"] is True
    assert snapshot["lock_held"] is False
    assert snapshot["research"]["totals"]["terminal_complete"] == 1
    assert snapshot["research"]["totals"]["pending_due"] == 4
    assert snapshot["research"]["roots"]["vault"]["research_eligible"] == 1
    assert "progress (read-only" in rendered
    assert "unknown" in rendered

    # `mode=ro` makes a write impossible, and the monitor wrote nothing.
    with pytest.raises(sqlite3.OperationalError):
        with monitor._get_connection() as conn:
            conn.execute(
                "INSERT INTO audit_log (event_type, created_utc) VALUES ('x', 'now')"
            )
    assert _count(db, "audit_log") == audit_before
    assert _count(db, "tracks") == tracks_before


def _count(db: Database, table: str) -> int:
    with db._get_connection() as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_progress_reports_unknown_instead_of_zero_when_unmeasured(tmp_path):
    config = Config(tmp_path)
    db = Database(config.db_path)
    snapshot = collect_progress(
        Database(config.db_path, initialize=False, read_only=True), config
    )
    assert snapshot["process"]["available"] is False
    assert snapshot["process"]["epoch_inspected"] is None
    assert snapshot["acoustic"]["bpm_yield_percent"] is None
    assert snapshot["acoustic"]["average_analysis_ms"] is None
    assert snapshot["acoustic"]["budget"] == "unknown"
    assert snapshot["eta"]["research_seconds"] is None
    rendered = render_progress(snapshot, width=200)
    assert "unknown" in rendered
    assert "0.0%" not in rendered
    assert db is not None


def test_progress_eta_uses_measured_throughput_for_an_active_run(tmp_path):
    config, db, _drive = _library(tmp_path, [(f"SRC{i}", f"Source {i}") for i in range(8)])
    started = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    state = {
        "roots": {},
        "epoch": 1,
        "telemetry": {
            "research": {
                "scope": "all",
                "started_utc": started,
                "inspected": 4,
                "attempts": 4,
            }
        },
    }
    import json

    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO process_runs(selection, phase, state_json, updated_utc) VALUES ('s', 'research', ?, ?)",
            (json.dumps(state), _utc_iso()),
        )
        run_id = conn.execute("SELECT MAX(id) FROM process_runs").fetchone()[0]
        for index in range(4):
            conn.execute(
                "INSERT OR IGNORE INTO process_work(run_id, file_id, version, researched) VALUES (?, ?, 'v1', 1)",
                (run_id, f"SRC{index}"),
            )

    engine = {"available": True, "status": "active", "engine_jobs": [{"pid": 4242}]}
    snapshot = collect_progress(db, config, engine=engine)
    assert snapshot["engine"]["active"] is True
    assert snapshot["process"]["epoch_inspected"] == 4
    assert snapshot["process"]["actual_attempts"] == 4
    assert snapshot["eta"]["research_seconds"] is not None
    assert snapshot["eta"]["research_seconds"] > 0
    assert "measured" in snapshot["eta"]["research_basis"]
    assert "ERROR" not in render_progress(snapshot, width=200)


def test_run_progress_once_writes_no_database_row(tmp_path, capsys):
    config, db, _drive = _library(tmp_path, [("SRC1", "Source One")])
    audit_before = _count(db, "audit_log")
    monitor = Database(config.db_path, initialize=False, read_only=True)
    assert run_progress(config, monitor, once=True) == 0
    assert "MusicVault" in capsys.readouterr().out
    assert _count(db, "audit_log") == audit_before


# --------------------------------------------------------------------------------------------------
# P5 — reported provider policy matches actual permissions
# --------------------------------------------------------------------------------------------------

def test_open_cache_map_matches_each_provider_class():
    from musicvault.providers.audiometa import AudioMetaProvider
    from musicvault.providers.discogs import DiscogsProvider
    from musicvault.providers.hdrr import HDRRProvider
    from musicvault.providers.musicbrainz import MusicBrainzProvider
    from musicvault.providers.sonovault import SonoVaultProvider

    for family, klass in (
        ("musicbrainz", MusicBrainzProvider),
        ("hdrr", HDRRProvider),
        ("sonovault", SonoVaultProvider),
        ("audiometa", AudioMetaProvider),
        ("discogs", DiscogsProvider),
    ):
        assert _OPEN_CACHE_FAMILIES[family] is bool(klass.ALLOWS_OPEN_PERSISTENT_CACHE)


def test_effective_policy_matches_request_and_persistent_cache_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("SONOVAULT_API_KEY", "test-key")
    monkeypatch.delenv("PROVIDER_TERMS_CLEARED", raising=False)
    config = Config(tmp_path)

    musicbrainz = effective_provider_policy(config, "musicbrainz")
    assert musicbrainz["allows_fresh_calls"] is True
    assert musicbrainz["allows_requests"] is True
    assert musicbrainz["allows_persistent_cache"] is True
    assert musicbrainz["effective_state"] == "active"

    sonovault = effective_provider_policy(config, "sonovault")
    # Terms govern durable storage in this engine, not a transient catalogue query.
    assert sonovault["allows_fresh_calls"] is True
    assert sonovault["allows_persistent_cache"] is False
    assert sonovault["cache_evidence_usable"] is False
    assert sonovault["effective_state"] == "fallback_only"

    monkeypatch.setenv("DISCOGS_TOKEN", "test-token")
    discogs = effective_provider_policy(Config(tmp_path), "discogs")
    assert discogs["allows_fresh_calls"] is True
    assert discogs["allows_persistent_cache"] is False
    assert discogs["effective_state"] == "fresh_calls_only"

    monkeypatch.setenv("DISABLED_RESEARCH_PROVIDERS", "musicbrainz")
    disabled = effective_provider_policy(Config(tmp_path), "musicbrainz")
    assert disabled["allows_fresh_calls"] is False
    assert disabled["allows_persistent_cache"] is False
    assert disabled["effective_state"] == "disabled_by_policy"


def test_policy_permits_and_reported_fresh_calls_agree(tmp_path, monkeypatch):
    monkeypatch.setenv("SONOVAULT_API_KEY", "test-key")
    monkeypatch.setenv("DISCOGS_TOKEN", "test-token")
    monkeypatch.setenv("DISABLED_RESEARCH_PROVIDERS", "discogs")
    config = Config(tmp_path)
    policy = ProviderPolicy(config)
    for family in ("musicbrainz", "hdrr", "sonovault", "discogs"):
        assert policy.permits(family) is effective_provider_policy(config, family)["allows_fresh_calls"]
    # A provider that is not configured has no object to call, so the report cannot promise calls.
    monkeypatch.delenv("SONOVAULT_API_KEY", raising=False)
    monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
    bare = Config(tmp_path / "bare")
    assert ProviderPolicy(bare).permits("sonovault") is True
    assert effective_provider_policy(bare, "sonovault")["allows_fresh_calls"] is False
