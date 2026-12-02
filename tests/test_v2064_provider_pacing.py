"""
v2.0.6.4 provider pacing, cooldown and resumability tests.

These assert the guarantees that matter operationally:
- real requests are spaced by the provider's effective interval, while cache hits cost nothing;
- server-mandated waits (Retry-After delta-seconds and HTTP-date) stay authoritative and are never
  shortened or jittered;
- client-side exponential backoff with jitter applies to transient failures only;
- a persisted cooldown is honoured by a freshly constructed client and reported as deferred;
- the usability/telemetry helpers never touch the network.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from musicvault.db import Database
from musicvault.providers.base import BaseProvider, ProviderStatus


class FakeClock:
    """Deterministic monotonic + UTC clock whose only advancement is via injected sleep."""

    def __init__(self, start: float = 0.0):
        self.t = float(start)
        self.sleeps = []

    def mono(self) -> float:
        return self.t

    def now_utc(self) -> datetime:
        return datetime(2026, 12, 2, tzinfo=timezone.utc) + timedelta(seconds=self.t)

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.t += max(0.0, float(delay))


class FakeResp:
    def __init__(self, code: int, payload=None, headers=None):
        self.status_code = code
        self._payload = {} if payload is None else payload
        self.headers = headers or {}
        self.ok = 200 <= code < 300
        self.text = self._payload if isinstance(self._payload, str) else json.dumps(self._payload)

    def json(self):
        return self._payload


def _client(clock: FakeClock, *, delay: float = 1.0, db=None, **kwargs) -> BaseProvider:
    return BaseProvider(
        "Discogs",
        db=db,
        default_delay=delay,
        clock_mono=clock.mono,
        clock_utc=clock.now_utc,
        sleep_fn=clock.sleep,
        **kwargs,
    )


# --- Interval pacing ---------------------------------------------------------------------------


def test_real_requests_are_spaced_and_cache_hits_are_free(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=2.0)
    hits = []

    def get(url, **kwargs):
        hits.append(clock.t)
        return FakeResp(200, {"ok": True})

    monkeypatch.setattr(provider.session, "get", get)

    first = provider.request_detailed("https://x.test/a", use_cache=True)
    assert first.status == ProviderStatus.OK and first.request_made
    second = provider.request_detailed("https://x.test/b", use_cache=True)
    assert second.status == ProviderStatus.OK and second.request_made

    assert len(hits) == 2
    # Second real request waits the full effective interval; it is never issued back-to-back.
    assert hits[1] - hits[0] >= 2.0 - 1e-6
    assert any(abs(delay - 2.0) < 1e-6 for delay in clock.sleeps)

    # A cache hit must not consume the interval or sleep again.
    sleeps_before = len(clock.sleeps)
    cached = provider.request_detailed("https://x.test/a", use_cache=True)
    assert cached.from_cache is True
    assert cached.request_made is False
    assert len(clock.sleeps) == sleeps_before
    assert len(hits) == 2


def test_configured_delay_cannot_go_below_provider_floor():
    class Floored(BaseProvider):
        MIN_REQUIRED_DELAY_SECONDS = 1.1

    sub_floor = Floored("MusicBrainz", default_delay=0.0, sleep_fn=lambda _d: None)
    assert sub_floor.pacing_floor_seconds == 1.1
    assert sub_floor._effective_pacing_delay() == 1.1

    faster_request = Floored("MusicBrainz", default_delay=0.05, sleep_fn=lambda _d: None)
    assert faster_request._effective_pacing_delay() == 1.1

    # The provider floor cannot be lowered by constructor override.
    overridden = Floored("MusicBrainz", default_delay=0.0, sleep_fn=lambda _d: None)
    overridden.default_delay = 0.0
    assert overridden._effective_pacing_delay() == 1.1


# --- Server-mandated waits ---------------------------------------------------------------------


def test_retry_after_delta_seconds_is_authoritative_and_never_shortened(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=0.0, max_retry_sleep_seconds=0.0)
    monkeypatch.setattr(
        provider.session, "get", lambda *a, **k: FakeResp(429, {}, headers={"Retry-After": "45"})
    )

    outcome = provider.request_detailed("https://x.test/rl", use_cache=False)
    assert outcome.status == ProviderStatus.RATE_LIMITED
    assert outcome.retry_after_seconds == 45.0
    assert provider.remaining_cooldown_seconds() == pytest.approx(45.0, abs=0.01)


def test_retry_after_http_date_is_honoured(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=0.0, max_retry_sleep_seconds=0.0)
    reset_at = clock.now_utc() + timedelta(seconds=120)
    header = reset_at.strftime("%a, %d %b %Y %H:%M:%S GMT")
    monkeypatch.setattr(
        provider.session, "get", lambda *a, **k: FakeResp(429, {}, headers={"Retry-After": header})
    )

    outcome = provider.request_detailed("https://x.test/rl-date", use_cache=False)
    assert outcome.status == ProviderStatus.RATE_LIMITED
    assert outcome.retry_after_seconds == pytest.approx(120.0, abs=2.0)


def test_rate_limit_wait_is_not_jittered(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=0.0, max_retry_sleep_seconds=0.0)
    monkeypatch.setattr(provider.session, "get", lambda *a, **k: FakeResp(429, {}, headers={}))

    # No server header: deterministic 2.0 * 2**0. Jitter must never apply to rate-limit waits.
    for _ in range(5):
        clock.t = 0.0
        fresh = _client(clock, delay=0.0, max_retry_sleep_seconds=0.0)
        monkeypatch.setattr(fresh.session, "get", lambda *a, **k: FakeResp(429, {}, headers={}))
        outcome = fresh.request_detailed("https://x.test/no-header", use_cache=False)
        assert outcome.retry_after_seconds == 2.0


def test_server_error_honours_server_retry_after_over_client_backoff(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=0.0, max_retry_sleep_seconds=0.0)
    monkeypatch.setattr(
        provider.session, "get", lambda *a, **k: FakeResp(522, "origin timeout", headers={"Retry-After": "90"})
    )

    outcome = provider.request_detailed("https://x.test/522", use_cache=False)
    assert outcome.status == ProviderStatus.SERVER_ERROR
    # The server's 90s wins outright; our jittered backoff cannot shorten it.
    assert outcome.retry_after_seconds == 90.0


# --- Transient backoff jitter ------------------------------------------------------------------


def test_transient_backoff_grows_and_is_jittered_within_bounds():
    provider = BaseProvider("Discogs", default_delay=0.0, sleep_fn=lambda _d: None)
    for attempt, base in ((0, 1.5), (1, 3.0), (2, 6.0)):
        samples = [provider._transient_backoff(1.5, attempt) for _ in range(60)]
        assert min(samples) >= base * 0.85 - 1e-9
        assert max(samples) <= base * 1.15 + 1e-9
        # Jitter must actually vary, otherwise the client-side retry simply synchronises again.
        assert len({round(value, 6) for value in samples}) > 1


def test_transient_backoff_never_decreases_with_attempt():
    provider = BaseProvider("Discogs", default_delay=0.0, sleep_fn=lambda _d: None)
    for attempt in range(4):
        low = min(provider._transient_backoff(2.0, attempt) for _ in range(50))
        high = max(provider._transient_backoff(2.0, attempt + 1) for _ in range(50))
        assert high > low


# --- Cooldown persistence and resumability -----------------------------------------------------


def test_persisted_cooldown_is_honoured_by_a_new_client(tmp_path, monkeypatch):
    db = Database(tmp_path / "library.db")
    clock = FakeClock()
    first = BaseProvider(
        "MusicBrainz",
        db=db,
        default_delay=0.0,
        max_retry_sleep_seconds=0.0,
        clock_mono=clock.mono,
        clock_utc=clock.now_utc,
        sleep_fn=clock.sleep,
    )
    monkeypatch.setattr(
        first.session, "get", lambda *a, **k: FakeResp(429, {}, headers={"Retry-After": "300"})
    )
    assert first.request_detailed("https://x.test/persist", use_cache=False).status == ProviderStatus.RATE_LIMITED
    assert first.can_request() is False

    # Fresh process: no in-memory state, only the persisted operational row.
    restarted = BaseProvider(
        "MusicBrainz",
        db=db,
        default_delay=0.0,
        clock_mono=clock.mono,
        clock_utc=clock.now_utc,
        sleep_fn=clock.sleep,
    )
    assert restarted.can_request() is False
    verdict = restarted.provider_usability()
    assert verdict["usable"] is False
    assert verdict["retry_after_seconds"] == pytest.approx(300.0, abs=1.0)
    assert verdict["retry_until_utc"]
    assert verdict["kind"]


def test_deferred_outcome_reports_cooldown_instead_of_blocking(tmp_path, monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=0.0, max_retry_sleep_seconds=0.0)
    monkeypatch.setattr(
        provider.session, "get", lambda *a, **k: FakeResp(429, {}, headers={"Retry-After": "60"})
    )
    provider.request_detailed("https://x.test/one", use_cache=False)
    sleeps_before = len(clock.sleeps)

    deferred = provider.request_detailed("https://x.test/two", use_cache=False)
    assert deferred.status == ProviderStatus.COOLDOWN_DEFERRED
    assert deferred.deferred_by_cooldown is True
    assert deferred.request_made is False
    assert deferred.retry_after_seconds > 0
    # A deferred call must not sleep through the cooldown.
    assert len(clock.sleeps) == sleeps_before


# --- Helpers never touch the network -----------------------------------------------------------


def test_usability_and_telemetry_never_call_network(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=5.0)

    def boom(*args, **kwargs):
        raise AssertionError("usability/telemetry must not perform a network request")

    monkeypatch.setattr(provider.session, "get", boom)
    monkeypatch.setattr(provider.session, "request", boom)

    verdict = provider.provider_usability()
    assert verdict["usable"] is True
    assert verdict["pacing_wait_seconds"] == 0.0
    assert verdict["next_allowed_request_utc"]

    telemetry = provider.pacing_telemetry()
    assert telemetry["provider"] == "Discogs"
    assert telemetry["effective_pacing_seconds"] == 5.0
    assert telemetry["cooldown_active"] is False
    assert telemetry["requests_made"] == 0


def test_telemetry_reports_cache_hits_and_counts(monkeypatch):
    clock = FakeClock()
    provider = _client(clock, delay=0.0)
    monkeypatch.setattr(provider.session, "get", lambda *a, **k: FakeResp(200, {"ok": True}))

    provider.request_detailed("https://x.test/t1", use_cache=True)
    provider.request_detailed("https://x.test/t1", use_cache=True)

    telemetry = provider.pacing_telemetry()
    assert telemetry["cache_hits"] == 1
    assert telemetry["requests_made"] == 1
    assert telemetry["skipped_cooldown"] == 0
    assert telemetry["next_allowed_request_utc"]


# --- Restart pacing must respect the provider floor --------------------------------------------


def test_restart_pacing_uses_the_effective_interval_not_the_raw_configuration(tmp_path):
    """
    Regression: `_load_persisted_operational_state` replayed `last_request_utc` against
    `default_delay`, so a client configured below the provider floor could pace faster than the
    provider allows after a restart. The restored deadline must use the effective interval.
    """
    db = Database(tmp_path / "library.db")

    class Floored(BaseProvider):
        MIN_REQUIRED_DELAY_SECONDS = 2.0
        # Deliberately no constructor clamp: the guarantee belongs to the pacing layer.

    clock = FakeClock(start=500.0)
    db.set_provider_operational_state(
        "MusicBrainz",
        last_request_utc=(clock.now_utc() - timedelta(seconds=0.5)).isoformat(),
        last_status=ProviderStatus.OK.value,
    )
    restarted = Floored(
        "MusicBrainz",
        db=db,
        default_delay=0.4,
        clock_mono=clock.mono,
        clock_utc=clock.now_utc,
        sleep_fn=clock.sleep,
    )
    # The constructor itself does not clamp the configured delay ...
    assert restarted.default_delay == pytest.approx(0.4)
    # ... but the restored pacing deadline must still be measured against the published floor.
    assert restarted._effective_pacing_delay() == pytest.approx(2.0)
    verdict = restarted.provider_usability()
    assert verdict["ready_now"] is False
    assert verdict["pacing_wait_seconds"] == pytest.approx(1.5, abs=0.05)


def test_legacy_saved_state_without_status_still_restores_floor_pacing(tmp_path):
    """Older operational rows carry only `last_request_utc`; they must still restore pacing."""
    db = Database(tmp_path / "library.db")

    class Floored(BaseProvider):
        MIN_REQUIRED_DELAY_SECONDS = 1.2

    clock = FakeClock(start=900.0)
    db.set_provider_operational_state(
        "Discogs",
        last_request_utc=(clock.now_utc() - timedelta(seconds=1.0)).isoformat(),
    )
    restarted = Floored(
        "Discogs",
        db=db,
        default_delay=0.1,
        clock_mono=clock.mono,
        clock_utc=clock.now_utc,
        sleep_fn=clock.sleep,
    )
    # `can_request` covers availability only; pacing is reported by the usability helper.
    assert restarted.can_request() is True
    assert restarted.provider_usability()["ready_now"] is False
    assert restarted.provider_usability()["pacing_wait_seconds"] == pytest.approx(0.2, abs=0.05)


def test_restored_cooldown_still_dominates_pacing_after_restart(tmp_path):
    db = Database(tmp_path / "library.db")
    clock = FakeClock()
    future = clock.now_utc() + timedelta(seconds=90)
    db.set_provider_operational_state(
        "MusicBrainz",
        cooldown_until_utc=future.isoformat(),
        last_status=ProviderStatus.RATE_LIMITED.value,
        reason="rate limited",
    )
    restarted = BaseProvider(
        "MusicBrainz",
        db=db,
        default_delay=0.1,
        clock_mono=clock.mono,
        clock_utc=clock.now_utc,
        sleep_fn=clock.sleep,
    )
    assert restarted.can_request() is False
    verdict = restarted.provider_usability()
    assert verdict["usable"] is False
    assert verdict["retry_after_seconds"] == pytest.approx(90.0, abs=2.0)
    assert verdict["pacing_wait_seconds"] == 0.0
