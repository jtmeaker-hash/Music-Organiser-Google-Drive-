"""
v2.0.8 research progress, export and provider-reliability tests.

Everything here is offline: provider sessions are faked, no Google client is constructed, the
isolated conftest HOME/config fixture is active, and external sockets are blocked. These tests prove
display/export behaviour and counting semantics; they do not claim live provider validation.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from musicvault.cli.commands import (
    _RESEARCH_CSV_FIELDS,
    _research_report_rows,
    run_research_status,
)
from musicvault.config import Config
from musicvault.core.progress import (
    STATE_CONFLICT,
    STATE_MISSING,
    STATE_RETAINED,
    ResearchProgressEvent,
    ResearchProgressReporter,
    resolve_display_fields,
    render_metadata_line,
    short_track_name,
    should_use_color,
)
from musicvault.core.researcher import execute_research_batch
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus
from musicvault.providers.hdrr import HDRRProvider
from musicvault.providers.musicbrainz import MusicBrainzProvider
from musicvault.providers.sonovault import SonoVaultProvider


class FakeHTTPResponse:
    def __init__(self, status_code: int, json_data: Any = None, headers: Optional[Dict[str, str]] = None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text or (json.dumps(json_data) if json_data is not None else "")

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        return self._json_data


def _candidate(provider: str, family: str, title: str = "Song", **kwargs: Any) -> Candidate:
    payload = dict(
        provider=provider,
        title=title,
        artists=["Artist"],
        duration=200.0,
        bpm=160.0,
        key="8A",
        genre=["Hardstyle", "euphoric hardstyle"],
        verification="ISRC supported",
        source_family=family,
        genre_evidence_kind="recording_specific",
        match_confidence="exact",
    )
    payload.update(kwargs)
    return Candidate(**payload)


def _meta(**kwargs: Any) -> TrackMetadata:
    payload = dict(artist="Artist", title="Song", duration=200.0, identity_origin="embedded", identity_confidence="verified_embedded")
    payload.update(kwargs)
    return TrackMetadata(**payload)


# --------------------------------------------------------------------------------------------------
# 1. Display resolution and rendering
# --------------------------------------------------------------------------------------------------


def test_resolved_metadata_line_uses_existing_taxonomy_and_integer_bpm():
    fields = resolve_display_fields(
        _meta(),
        [
            _candidate("SonoVault", "sonovault", bpm=160.4),
            _candidate("MusicBrainz", "musicbrainz", bpm=160.0),
        ],
    )

    assert fields["genre"].value == "Hardstyle"
    # Canonical taxonomy name (not free text): "Euphoric", not "Euphoric Hardstyle".
    assert fields["subgenre"].value == "Euphoric"
    assert fields["subgenre"].confidence == "HIGH"
    assert fields["key"].value == "8A"
    assert fields["bpm"].value == "160"
    assert re.fullmatch(r"\d+", fields["bpm"].value)
    assert render_metadata_line(fields) == "    - Hardstyle - Euphoric - 8A - 160"


def test_missing_conflict_retained_and_provisional_states_are_explicit():
    missing = resolve_display_fields(_meta(), [])
    assert missing["genre"].state == STATE_MISSING
    assert render_metadata_line(missing) == "    - Unknown - Unknown - Unknown - Unknown"

    # Retained: an unverified embedded tag is shown, but marked as retained instead of verified.
    retained = resolve_display_fields(_meta(embedded_bpm="174", embedded_key="Am"), [])
    assert retained["bpm"].value == "174" and retained["bpm"].state == STATE_RETAINED
    assert retained["key"].value == "8A" and retained["key"].state == STATE_RETAINED
    assert render_metadata_line(retained) == "    - Unknown - Unknown - 8A~ - 174~"

    conflict = resolve_display_fields(
        _meta(),
        [
            _candidate("SonoVault", "sonovault", genre=["Hardstyle", "euphoric hardstyle"]),
            _candidate("MusicBrainz", "musicbrainz", genre=["Hardstyle", "rawstyle"]),
        ],
    )
    assert conflict["subgenre"].state == STATE_CONFLICT
    assert render_metadata_line(conflict) == "    - Hardstyle - Conflict - 8A - 160"

    # A review-only single-source genre stays provisional and keeps its marker.
    provisional = resolve_display_fields(
        _meta(),
        [_candidate("HDRR", "hdrr", genre=["Hardstyle"], verification="Text only", genre_evidence_kind="artist_derived")],
    )
    assert provisional["genre"].value == ""
    assert provisional["genre"].state == STATE_MISSING
    assert "Unknown" in render_metadata_line(provisional)


def test_bpm_display_is_integer_only_and_never_extrapolated():
    assert resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", bpm=174.6)])["bpm"].value == "175"
    # Out-of-range or non-numeric values are not invented into a tempo.
    assert resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", bpm=900.0)])["bpm"].value == ""
    assert resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", bpm=None)])["bpm"].value == ""


def test_key_display_is_camelot_when_convertible_and_never_guessed():
    assert resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", key="A minor")])["key"].value == "8A"
    assert resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", key="1m")])["key"].value == "8A"
    assert resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", key="")])["key"].value == ""
    # An unparseable key is NOT converted to a guessed Camelot code; the resolver drops it.
    weird = resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault", key="weird")])
    assert weird["key"].value == ""
    assert weird["key"].state == STATE_MISSING


def test_colour_honours_no_color_and_non_tty(monkeypatch: pytest.MonkeyPatch):
    class Tty:
        def isatty(self) -> bool:
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("MUSICVAULT_NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert should_use_color(Tty()) is True

    monkeypatch.setenv("NO_COLOR", "1")
    assert should_use_color(Tty()) is False
    monkeypatch.delenv("NO_COLOR", raising=False)

    class Pipe:
        def isatty(self) -> bool:
            return False

    assert should_use_color(Pipe()) is False

    fields = resolve_display_fields(_meta(), [_candidate("SonoVault", "sonovault"), _candidate("MusicBrainz", "musicbrainz")])
    coloured = render_metadata_line(fields, color=True)
    assert "\x1b[32m" in coloured and "\x1b[0m" in coloured
    assert "\x1b[" not in render_metadata_line(fields, color=False)


def test_long_filenames_are_bounded_and_metadata_line_is_stable():
    long_name = "A" * 120 + ".flac"
    assert len(short_track_name(long_name)) == 44
    lines: List[str] = []
    reporter = ResearchProgressReporter(
        total=1,
        write=lines.append,
        color=False,
        started_at=0.0,
        clock=lambda: 12.5,
    )
    reporter.attempt(
        ResearchProgressEvent(
            kind="attempt",
            index=1,
            total=1,
            name=long_name,
            status="success",
            candidate_count=6,
            candidates=(_candidate("SonoVault", "sonovault"),),
        ),
        _meta(),
    )
    assert lines[0] == f"  [1/1] {'A' * 44} -> success (6 candidates, 12.5s)"
    assert lines[1] == "    - Hardstyle - Euphoric - 8A - 160"


def test_formatting_performs_no_database_network_or_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    db = Database(tmp_path / "progress_guard.db")

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("progress formatting must not read the database, call providers or write")

    monkeypatch.setattr(Database, "get_candidates", _forbidden)
    monkeypatch.setattr(Database, "update_research_result", _forbidden)
    monkeypatch.setattr(Database, "record_research_deferral", _forbidden)

    class ForbiddenSession:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("progress formatting must not perform network calls")

    sono = SonoVaultProvider(api_key="k", db=None, default_delay=0.0)
    monkeypatch.setattr(sono, "session", ForbiddenSession())

    cands = [_candidate("SonoVault", "sonovault")]
    meta = _meta()
    fields = resolve_display_fields(meta, cands)
    assert fields["genre"].value == "Hardstyle"

    lines: List[str] = []
    reporter = ResearchProgressReporter(total=2, write=lines.append, started_at=0.0, clock=lambda: 1.0)
    reporter.attempt(
        ResearchProgressEvent(kind="attempt", index=1, total=2, name="x.flac", status="success", candidate_count=1, candidates=tuple(cands)),
        meta,
    )
    reporter.deferred(
        ResearchProgressEvent(kind="deferred", index=2, total=2, name="y.flac", reason_code="provider_cooldown"),
        meta,
    )
    assert len(lines) >= 3
    assert db.get_track("missing") is None  # database untouched and still usable


# --------------------------------------------------------------------------------------------------
# 2. Progress reporter behaviour
# --------------------------------------------------------------------------------------------------


def test_reporter_logs_deferred_positions_with_reason_retry_and_range_digest():
    lines: List[str] = []
    reporter = ResearchProgressReporter(total=4, write=lines.append, started_at=0.0, clock=lambda: 5.0)
    for idx in (2, 3, 4):
        reporter.deferred(
            ResearchProgressEvent(
                kind="deferred",
                index=idx,
                total=4,
                name=f"Track {idx}.flac",
                reason_code="provider_cooldown",
                retry_until_utc="2026-12-03T12:00:00+00:00",
            ),
            _meta(),
        )
    assert "-> deferred (provider cooldown)" in lines[0]
    assert "retry_after=2026-12-03T12:00:00+00:00" in lines[0]
    assert "reason=provider_cooldown" in lines[0]
    assert reporter.totals.deferred == 3
    digest = reporter.finish()
    assert digest == ["  deferred [2-4] (provider cooldown) reason=provider_cooldown"]


def test_reporter_eta_requires_measured_progress_and_is_labelled_current_pass():
    lines: List[str] = []
    clock = {"t": 0.0}
    reporter = ResearchProgressReporter(
        total=10, write=lines.append, started_at=0.0, clock=lambda: clock["t"], totals_every=100
    )
    clock["t"] = 10.0
    reporter.attempt(
        ResearchProgressEvent(kind="attempt", index=1, total=10, name="a", status="success", candidate_count=0),
        _meta(),
    )
    assert reporter.eta_seconds() is None  # one attempt is not a measurement

    clock["t"] = 20.0
    reporter.attempt(
        ResearchProgressEvent(kind="attempt", index=2, total=10, name="b", status="partial", candidate_count=0),
        _meta(),
    )
    assert reporter.eta_seconds() == pytest.approx(80.0)
    assert reporter.totals.summary().startswith("success=1 partial=1")


def test_running_totals_are_emitted_periodically():
    lines: List[str] = []
    reporter = ResearchProgressReporter(
        total=10, write=lines.append, started_at=0.0, clock=lambda: 1.0, totals_every=2
    )
    for idx in range(1, 5):
        reporter.attempt(
            ResearchProgressEvent(kind="attempt", index=idx, total=10, name=f"t{idx}", status="success", candidate_count=0),
            _meta(),
        )
    running = [ln for ln in lines if ln.strip().startswith("running:")]
    assert len(running) == 2
    assert "success=2" in running[0] and "success=4" in running[1]


# --------------------------------------------------------------------------------------------------
# 3. Counting semantics (run 03: attempted 45 vs +42 attempts; deferred 96 vs +99 deferrals)
# --------------------------------------------------------------------------------------------------


class _StubProvider:
    """Minimal provider double: no HTTP, explicit outcomes per (title)."""

    def __init__(self, name: str, outcomes: Dict[str, ProviderCallOutcome], candidates: Optional[Dict[str, List[Candidate]]] = None):
        self.name = name
        self.outcomes = outcomes
        self.candidates = candidates or {}
        self.stats = {"calls": 0, "cache_hits": 0, "skipped_cooldown": 0, "skipped_blocked": 0, "skipped_budget": 0}
        self.cooldown_until_utc = ""

    def can_request(self) -> bool:
        return True

    def search_detailed(self, artist: str, title: str, isrc: Optional[str] = None):
        out = self.outcomes[title]
        if out.request_made:
            self.stats["calls"] += 1
        return list(self.candidates.get(title, [])), out


def _seed_ready_tracks(db: Database, titles: Dict[str, str]) -> None:
    scan = db.begin_scan_run("SRC_ROOT")
    for fid, title in titles.items():
        db.reconcile_scanned_file(
            scan,
            "SRC_ROOT",
            {"id": fid, "name": f"{title}.flac", "md5Checksum": f"md5-{fid}", "scanned_parent": "SRC_ROOT"},
        )
        db.update_hydration_result(
            fid,
            status="success",
            version=f"md5-{fid}",
            method="embedded_ranged",
            metadata=TrackMetadata(
                version=f"md5-{fid}",
                artist="Artist",
                title=title,
                duration=200.0,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
        with db._get_connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)"
                " VALUES ('source', 'SRC_ROOT', ?, 'SRC_ROOT', '[]', 0, 0)",
                (fid,),
            )
    db.complete_scan_run(scan, "SRC_ROOT", len(titles))


def test_attempted_and_deferral_counters_reconcile_without_double_counting(tmp_path: Path):
    cfg = Config()
    db = Database(cfg.db_path)
    _seed_ready_tracks(db, {"T1": "Song A", "T2": "Song B", "T3": "Song C"})

    cool = ProviderCallOutcome(provider="SonoVault", status=ProviderStatus.COOLDOWN_DEFERRED, request_made=False)
    mb = _StubProvider(
        "MusicBrainz",
        {
            "Song A": ProviderCallOutcome(provider="MusicBrainz", status=ProviderStatus.EMPTY, request_made=True),
            "Song B": ProviderCallOutcome(provider="MusicBrainz", status=ProviderStatus.OK, request_made=True),
            "Song C": ProviderCallOutcome(provider="MusicBrainz", status=ProviderStatus.COOLDOWN_DEFERRED, request_made=False),
        },
        candidates={
            "Song B": [
                Candidate(
                    provider="MusicBrainz",
                    title="Song B",
                    artists=["Artist"],
                    duration=200.0,
                    genre=["Hardstyle"],
                    verification="Duration supported",
                    source_family="musicbrainz",
                )
            ]
        },
    )
    # SonoVault made a real call for Song A yet still returned a pure cooldown deferral: the exact
    # shape that produces "attempted +1 but research_attempts unchanged" and "deferral +1 but not
    # deferred_without_attempt".
    # Song B is a clean completion (no retryable provider), so it consumes one track attempt.
    clean = ProviderCallOutcome(provider="SonoVault", status=ProviderStatus.EMPTY, request_made=False)
    sono = _StubProvider(
        "SonoVault",
        {
            "Song A": ProviderCallOutcome(provider="SonoVault", status=ProviderStatus.COOLDOWN_DEFERRED, request_made=True),
            "Song B": clean,
            "Song C": cool,
        },
    )
    events: List[ResearchProgressEvent] = []
    summary = execute_research_batch(
        cfg,
        db,
        limit=10,
        enable_wikidata_fallback=False,
        providers_override={"mb": mb, "sono": sono},
        progress_event_callback=lambda ev, tr: events.append(ev),
    )

    assert summary.queue_size == 3
    assert summary.attempted == 2
    assert summary.deferred_without_attempt == 1
    assert summary.attempts_consumed == 1
    assert summary.attempted_with_deferral == 1
    assert summary.unattempted_in_queue == 0
    assert summary.run_exit_reason == "queue_exhausted"
    assert summary.attempted == summary.attempts_consumed + summary.attempted_with_deferral
    assert summary.queue_size == summary.attempted + summary.deferred_without_attempt + summary.unattempted_in_queue
    assert summary.deferred_reason_counts == {"provider_cooldown": 1}

    # Persisted counters agree with the accounting identity (no forced equality, no double counting).
    with db._get_connection() as conn:
        attempts = conn.execute("SELECT COALESCE(SUM(research_attempts), 0) FROM tracks").fetchone()[0]
        deferrals = conn.execute("SELECT COALESCE(SUM(research_deferrals), 0) FROM tracks").fetchone()[0]
    assert attempts == summary.attempts_consumed == 1
    assert deferrals == summary.attempted_with_deferral + summary.deferred_without_attempt == 2

    deferred_events = [e for e in events if e.kind == "deferred"]
    assert len(deferred_events) == 1 and deferred_events[0].file_id == "T3"
    assert deferred_events[0].reason_code == "provider_cooldown"
    assert deferred_events[0].index == 3 and deferred_events[0].total == 3
    # Per-track provider answers are counted separately from HTTP calls. Song C never reached a
    # provider, so it appears in the deferral total but not in any provider outcome bucket.
    assert summary.provider_outcome_counts["MusicBrainz"] == {"empty": 1, "ok": 1}
    assert summary.provider_outcome_counts["SonoVault"] == {"cooldown_deferred": 1, "empty": 1}


def test_attempt_limit_and_pause_are_not_counted_as_attempts(tmp_path: Path):
    cfg = Config()
    db = Database(cfg.db_path)
    _seed_ready_tracks(db, {"T1": "Song A", "T2": "Song B"})

    def _ok(provider: str):
        return ProviderCallOutcome(provider=provider, status=ProviderStatus.EMPTY, request_made=True)

    mb = _StubProvider("MusicBrainz", {"Song A": _ok("MusicBrainz"), "Song B": _ok("MusicBrainz")})
    summary = execute_research_batch(
        cfg,
        db,
        limit=1,
        enable_wikidata_fallback=False,
        providers_override={"mb": mb},
    )
    # The database queue is itself bounded by --limit, so every fetched position was processed while
    # the run still stopped on the attempt limit (more work may be due).
    assert summary.queue_size == 1
    assert summary.attempted == 1
    assert summary.deferred_without_attempt == 0
    assert summary.unattempted_in_queue == 0
    assert summary.run_exit_reason == "attempt_limit_reached"
    assert summary.attempted == summary.attempts_consumed + summary.attempted_with_deferral


# --------------------------------------------------------------------------------------------------
# 4. Provider reliability
# --------------------------------------------------------------------------------------------------


def test_http_400_is_a_request_error_not_a_provider_cooldown(tmp_path: Path):
    db = Database(tmp_path / "reqerr.db")
    prov = SonoVaultProvider(api_key="sv_key", db=db, default_delay=0.0)
    prov.session.get = lambda *a, **kw: FakeHTTPResponse(
        400,
        {"error": "invalid query"},
        # Gateways attach rate-limit headers to every response; a 400 must not become a cooldown.
        headers={"RateLimit-Reset": "60", "X-RateLimit-Remaining": "0"},
    )
    outcome = prov.request_detailed("https://api.sonovault.now/v1/tracks/search", params={"artist": "a"})

    assert outcome.status == ProviderStatus.REQUEST_ERROR
    assert outcome.request_made is True
    assert outcome.retry_until_utc == ""
    assert prov.cooldown_until_utc == ""
    assert prov.can_request() is True
    assert prov.stats["request_errors"] == 1
    assert prov.stats["rate_limited"] == 0
    assert prov.pacing_telemetry()["request_errors"] == 1


def test_http_429_still_sets_a_rate_limit_cooldown(tmp_path: Path):
    db = Database(tmp_path / "rl.db")
    prov = SonoVaultProvider(api_key="sv_key", db=db, default_delay=0.0)
    prov.session.get = lambda *a, **kw: FakeHTTPResponse(429, {"error": "slow down"}, headers={"Retry-After": "30"})
    outcome = prov.request_detailed("https://api.sonovault.now/v1/tracks/search")

    assert outcome.status == ProviderStatus.RATE_LIMITED
    assert prov.remaining_cooldown_seconds() > 0
    assert prov.stats["rate_limited"] == 1


def test_musicbrainz_adaptive_backoff_is_bounded_and_never_lowers_the_floor():
    prov = MusicBrainzProvider(contact="t@example.com", db=None)
    assert prov.pacing_floor_seconds == pytest.approx(1.1)
    before = prov._effective_pacing_delay()

    prov._on_rate_limit_observed(503, True)

    assert prov._effective_pacing_delay() >= before
    assert prov._effective_pacing_delay() == pytest.approx(2.0)
    assert prov.stats["adaptive_rate_limit_backoff"] == 1
    # The published floor is never lowered, even if a caller asks for a faster pace.
    prov.default_delay = 0.0
    assert prov._effective_pacing_delay() == pytest.approx(1.1)


def test_hdrr_counts_local_catalogue_lookups_separately_from_http(tmp_path: Path):
    db = Database(tmp_path / "hdrr.db")
    prov = HDRRProvider(contact="t@example.com", db=db, offline_only=True)

    assert prov._get_cached_artist_by_name("Nobody") is None
    assert prov.stats["local_lookups"] == 1 and prov.stats["local_hits"] == 0

    now = datetime.now(timezone.utc).isoformat()
    with db._get_connection() as conn:
        conn.execute(
            """INSERT INTO hdrr_artists (artist_slug, name, norm_name, fetched_utc, ttl_seconds, tracked_releases, catalogue_complete)
               VALUES ('artist-slug', 'Artist', 'artist', ?, 86400, 1, 1)""",
            (now,),
        )
    assert prov._get_cached_artist_by_name("Artist") is not None
    assert prov.stats["local_lookups"] == 2 and prov.stats["local_hits"] == 1
    assert prov.stats.get("calls", 0) == 0  # local hits are not HTTP calls
    tele = prov.pacing_telemetry()
    assert tele["local_lookups"] == 2 and tele["local_hits"] == 1


# --------------------------------------------------------------------------------------------------
# 5. Scope reconciliation (2,295 unique library records vs 902 live source records)
# --------------------------------------------------------------------------------------------------


def _set_research(db: Database, file_id: str, **columns: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in columns)
    with db._get_connection() as conn:
        conn.execute(f"UPDATE tracks SET {sets} WHERE file_id = ?", (*columns.values(), file_id))


def test_research_scope_report_has_mutually_exclusive_reconciling_buckets(tmp_path: Path):
    cfg = Config()
    db = Database(cfg.db_path)
    _seed_ready_tracks(
        db,
        {
            "S1": "Complete",
            "S2": "Due",
            "S3": "Deferred",
            "S4": "No Identity",
            "Q1": "Quarantined",
            "D1": "Destination One",
            "D2": "Destination Two",
        },
    )
    version_of = {}
    with db._get_connection() as conn:
        for row in conn.execute("SELECT file_id, version FROM tracks"):
            version_of[row["file_id"]] = row["version"]

    _set_research(db, "S1", research_status="success", research_incomplete=0, research_version=version_of["S1"])
    _set_research(db, "S3", research_status="retryable_failure", research_incomplete=1, research_attempts=1)
    _set_research(db, "S4", artist="", title="", identity_confidence="unresolved")
    _set_research(db, "Q1", quarantined=1, quarantine_reason="checkpoint_only")
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    _set_research(db, "S3", research_next_retry_utc=future)

    for fid in ("D1", "D2"):
        _set_research(db, fid, is_live_source=0)
        with db._get_connection() as conn:
            conn.execute("DELETE FROM root_membership WHERE file_id = ?", (fid,))
            conn.execute(
                "INSERT OR IGNORE INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)"
                " VALUES ('destination', 'VAULT_ROOT', ?, 'VAULT_ROOT', '[]', 0, 0)",
                (fid,),
            )

    report = db.research_scope_report()
    buckets = report["buckets"]

    assert report["reconciles"] is True
    assert report["bucket_total"] == report["total_records"] == 7
    assert buckets["live_source_researched_complete"] == 1
    assert buckets["live_source_eligible_due"] == 1
    assert buckets["live_source_deferred_retry"] == 1
    assert buckets["live_source_missing_identity"] == 1
    assert buckets["quarantined"] == 1
    assert buckets["destination_only_not_research_scope"] == 2
    assert report["live_source_records"] == 4  # S1-S4; Q1 is counted as quarantined instead
    assert report["source_membership_file_ids"] == 5
    assert report["destination_membership_file_ids"] == 2
    assert report["unique_library_file_ids"] == 7


def test_research_status_command_is_read_only_and_explains_outstanding_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    cfg = Config()
    db = Database(cfg.db_path)
    _seed_ready_tracks(db, {"T1": "Song A"})
    out = tmp_path / "research_status.json"

    payload = run_research_status(cfg, db, export_json=out)

    text = capsys.readouterr().out
    assert "RESEARCH STATUS" in text
    assert "0 network calls" in text
    assert "read-only" in text
    assert payload["scope"]["reconciles"] is True
    assert payload["queue"]["due_now"] == 1
    assert "eligible track(s) are due now" in text

    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["schema"] == "v2.0.9_research_status"
    assert saved["providers"]["providers"]["audiometa"]["configured"] is False
    assert saved["providers"]["providers"]["musicbrainz"]["configured"] is True

    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


# --------------------------------------------------------------------------------------------------
# 6. Additive exports
# --------------------------------------------------------------------------------------------------


def test_exports_add_resolved_fields_without_dropping_existing_columns(tmp_path: Path):
    cfg = Config()
    db = Database(cfg.db_path)
    _seed_ready_tracks(db, {"T1": "Song A", "T2": "=cmd|' /C calc'!A0"})
    db.update_research_result(
        file_id="T1",
        status="success",
        version="md5-T1",
        candidates=[
            Candidate(
                provider="SonoVault",
                title="Song A",
                artists=["Artist"],
                duration=200.0,
                bpm=160.0,
                key="8A",
                genre=["Hardstyle", "euphoric hardstyle"],
                verification="ISRC supported",
                source_family="sonovault",
                genre_evidence_kind="recording_specific",
                content_version="md5-T1",
            ),
            Candidate(
                provider="MusicBrainz",
                title="Song A",
                artists=["Artist"],
                duration=200.0,
                bpm=160.0,
                key="8A",
                genre=["Hardstyle", "euphoric hardstyle"],
                verification="ISRC supported",
                source_family="musicbrainz",
                genre_evidence_kind="recording_specific",
                content_version="md5-T1",
            ),
        ],
        provider_calls={"MusicBrainz": {"status": "ok", "matches": 1, "request_made": True}},
    )

    csv_rows, json_rows = _research_report_rows(db, verbose=True, run_events={"T1": {"attempt_state": "attempted"}})

    # Pre-existing columns are preserved.
    for legacy in ("file_id", "name", "artist", "title", "research_status", "research_incomplete", "attempts", "deferrals", "next_retry_utc", "candidates_count"):
        assert legacy in csv_rows[0]
    # New columns exist on every row and are stable.
    assert set(_RESEARCH_CSV_FIELDS) <= set(csv_rows[0])
    row_t1 = next(r for r in csv_rows if r["file_id"] == "T1")
    assert row_t1["genre"] == "Hardstyle"
    assert row_t1["subgenre"] == "Euphoric"
    assert row_t1["key"] == "8A"
    assert row_t1["bpm"] == "160"
    assert row_t1["core_fields_ready"] is True
    assert row_t1["resolution_status"] == "recording_verified"
    assert row_t1["run_attempt_state"] == "attempted"

    row_t2 = next(r for r in csv_rows if r["file_id"] == "T2")
    assert row_t2["genre"] == "" and row_t2["bpm"] == ""  # unknown stays empty in CSV
    assert row_t2["core_fields_ready"] is False and "missing" in row_t2["readiness_reasons"]

    json_t2 = next(r for r in json_rows if r["file_id"] == "T2")
    assert json_t2["fields"]["genre"]["value"] is None  # structured export uses null, not "Unknown"
    assert json_t2["fields"]["genre"]["state"] == "missing"
    json_t1 = next(r for r in json_rows if r["file_id"] == "T1")
    assert json_t1["fields"]["subgenre"] == {
        "value": "Euphoric",
        "confidence": "HIGH",
        "state": "resolved",
        "provenance": json_t1["fields"]["subgenre"]["provenance"],
        "hint": None,
    }

    from musicvault.cli.formatting import export_safe_csv

    out = tmp_path / "research.csv"
    export_safe_csv(out, _RESEARCH_CSV_FIELDS, csv_rows, ())
    text = out.read_text(encoding="utf-8")
    assert "'=cmd|' /C calc'!A0" in text  # formula injection neutralised


def test_json_summary_keeps_existing_schema_and_adds_scope(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from musicvault.cli.commands import run_research

    cfg = Config()
    db = Database(cfg.db_path)
    _seed_ready_tracks(db, {"T1": "Song A"})
    out_json = tmp_path / "research.json"
    out_csv = tmp_path / "research.csv"

    class Stub:
        name = "MusicBrainz"
        stats = {"calls": 1, "cache_hits": 0}
        cooldown_until_utc = ""

        def can_request(self) -> bool:
            return True

        def search_detailed(self, artist: str, title: str, isrc: Optional[str] = None):
            return [], ProviderCallOutcome(provider="MusicBrainz", status=ProviderStatus.EMPTY, request_made=True)

    summary = run_research(
        cfg,
        db,
        limit=1,
        enable_wikidata=False,
        export_json=out_json,
        export_csv=out_csv,
        providers_override={"mb": Stub()},
    )
    assert summary.attempted == 1
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    # Existing summary keys survive.
    for key in ("live_total", "eligible_queue_size", "attempted", "matched_verified", "provider_telemetry", "no_work_reason"):
        assert key in payload
    assert payload["schema"] == "v2.0.8_research"
    assert payload["scope_reconciliation"]["reconciles"] is True
    assert payload["tracks"][0]["run_attempt_state"] == "attempted"
    assert "attempted = attempts_consumed + attempted_with_deferral" in payload["counting_semantics"]["attempted_with_deferral"]
    assert out_csv.exists()
    header = out_csv.read_text(encoding="utf-8").splitlines()[0]
    assert header.split(",")[:10] == ["file_id", "name", "artist", "title", "research_status", "research_incomplete", "attempts", "deferrals", "next_retry_utc", "candidates_count"]
