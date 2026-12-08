"""v2.2.1 live-recovery regressions: scope, history, MBID, acceptance and bounded runs.

Every fixture is synthetic and offline. No real provider, Drive or Sheet client is constructed.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from musicvault.config import Config
from musicvault.core.key_recovery import (
    collect_key_states,
    evaluate_key_state,
    research_key_candidates,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus


def _track(
    db: Database, fid: str, *, role: str = "source", version: str = "v1", duration: float = 0.0, **extra
) -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"{fid}.flac",
            is_live_source=role == "source",
            metadata=TrackMetadata(version=version, artist="Artist", title=fid, duration=duration),
        )
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership "
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?, ?, ?, '', '[]', 1, 0)",
            (role, f"root_{role}", fid),
        )
        for key, value in extra.items():
            conn.execute(f"UPDATE tracks SET {key}=? WHERE file_id=?", (value, fid))


def _candidate(
    key: str = "8A",
    *,
    provider: str = "GetSongBPM",
    family: str = "getsongbpm",
    confidence: str = "MEDIUM",
    verification: str = "ISRC supported",
    version: str = "v1",
    metadata: dict | None = None,
) -> Candidate:
    return Candidate(
        provider=provider,
        title="Artist - fid",
        artists=["Artist"],
        key=key,
        source_family=family,
        verification=verification,
        content_version=version,
        match_confidence="exact",
        source_metadata={"key_confidence": confidence, **(metadata or {})},
    )


def test_full_library_scope_uses_the_destination_role_and_counts_2295(tmp_path):
    db = Database(tmp_path / "lib.db")
    with db._get_connection() as conn:
        conn.executemany(
            "INSERT INTO tracks (file_id, name, is_live_source, quarantined) VALUES (?, ?, ?, 0)",
            [(f"S{i}", f"S{i}.flac", 1) for i in range(900)]
            + [(f"V{i}", f"V{i}.flac", 0) for i in range(1395)],
        )
        conn.executemany(
            "INSERT INTO root_membership "
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?, ?, ?, '', '[]', 1, 0)",
            [("source", "src", f"S{i}") for i in range(900)]
            + [("destination", "vault", f"V{i}") for i in range(1395)],
        )
    config = Config(tmp_path)
    all_states = collect_key_states(config, db, scope="all")
    source_states = collect_key_states(config, db, scope="source")
    vault_states = collect_key_states(config, db, scope="vault")
    assert len(all_states) == 2295
    assert len(source_states) == 900
    assert len(vault_states) == 1395
    assert sum(1 for s in vault_states if s.in_vault) == 1395
    assert all(not s.in_source for s in vault_states)


def test_completed_general_provider_history_is_reused_by_key_recovery(tmp_path):
    db = Database(tmp_path / "lib.db")
    _track(
        db,
        "f1",
        research_version="v1",
        provider_calls_json=json.dumps({"GetSongBPM": {"status": "success"}}),
    )

    class _ShouldNotRun:
        calls = 0

        def search_detailed(self, artist, title, isrc=None):
            self.calls += 1
            raise AssertionError("completed provider history must be reused, not repeated")

    client = _ShouldNotRun()
    result = research_key_candidates(
        Config(tmp_path), db, providers_override={"getsongbpm": client}, dry_run=False
    )
    assert client.calls == 0
    assert result["targets"] == []
    assert result["attempts"] == []


def test_identity_verified_musicbrainz_id_is_discovered_and_reused(tmp_path):
    db = Database(tmp_path / "lib.db")
    _track(db, "f1", duration=200.0)

    class _MB:
        calls = 0

        def search_detailed(self, artist, title, isrc=None):
            self.calls += 1
            return [
                Candidate(
                    provider="MusicBrainz",
                    title=title,
                    artists=[artist],
                    duration=200.0,
                    source_family="musicbrainz",
                    # MusicBrainz search candidates are text-only until identity is checked.
                    verification="Text only",
                    content_version="v1",
                    source_metadata={"recording_id": "mbid-123"},
                )
            ], ProviderCallOutcome(provider="MusicBrainz", status=ProviderStatus.OK, request_made=True)

    class _AB:
        def __init__(self):
            self.mbids = []

        def lookup_mbid(self, mbid):
            self.mbids.append(mbid)
            return [_candidate(provider="AcousticBrainz", family="acousticbrainz")], ProviderCallOutcome(
                provider="AcousticBrainz", status=ProviderStatus.OK, request_made=True
            )

    mb, ab = _MB(), _AB()
    result = research_key_candidates(
        Config(tmp_path),
        db,
        providers_override={"acousticbrainz": ab},
        musicbrainz_override=mb,
        dry_run=False,
    )
    assert mb.calls == 1
    assert ab.mbids == ["mbid-123"]
    assert result["network_requests"] == 2
    assert any(c.source_metadata.get("recording_id") == "mbid-123" for c in db.get_candidates("f1"))

    # A later run reuses the cached recording identifier and does not search MusicBrainz again.
    mb2, ab2 = _MB(), _AB()
    research_key_candidates(
        Config(tmp_path),
        db,
        providers_override={"acousticbrainz": ab2},
        musicbrainz_override=mb2,
        dry_run=False,
    )
    assert mb2.calls == 0
    # The completed AcousticBrainz work is itself reused; no lookup is repeated.
    assert ab2.mbids == []
    assert any(c.source_metadata.get("recording_id") == "mbid-123" for c in db.get_candidates("f1"))


def test_medium_key_is_accepted_only_with_verified_identity_and_clear_licence(tmp_path):
    verified = evaluate_key_state(
        {"file_id": "f1", "version": "v1"},
        [_candidate("8A", confidence="MEDIUM", verification="ISRC supported")],
    )
    assert verified.status == "verified"
    assert verified.confidence == "MEDIUM"
    assert verified.accepted is True
    assert "provider_ISRC supported_MEDIUM" in verified.acceptance_reason

    text_only = evaluate_key_state(
        {"file_id": "f2", "version": "v1"},
        [_candidate("8A", confidence="MEDIUM", verification="Text only")],
    )
    assert text_only.status == "provisional"
    assert text_only.accepted is False
    assert text_only.rejection_reason == "" or text_only.accepted is False

    sono = evaluate_key_state(
        {"file_id": "f3", "version": "v1"},
        [
            _candidate(
                "8A",
                provider="SonoVault",
                family="sonovault",
                confidence="MEDIUM",
                verification="ISRC supported",
            )
        ],
        config=SimpleNamespace(provider_terms_cleared=False, sonovault_plan_tier="free"),
    )
    assert sono.status == "provisional"
    assert sono.accepted is False
    assert sono.candidate_keys[0]["decision"] == "terms_gated_not_cleared"


def test_conflict_diagnostics_expose_competing_evidence_and_reasons(tmp_path):
    state = evaluate_key_state(
        {"file_id": "f1", "version": "v1"},
        [
            _candidate("9A", provider="SonoVault", family="sonovault", metadata={"recording_id": "r1"}),
            _candidate("9B", provider="AudioMeta", family="audiometa", metadata={"track_id": "t1"}),
        ],
    )
    assert state.status == "conflict"
    assert state.conflicts
    detail = state.conflicts[0]
    assert detail["keys"] == ["9B"] or detail["keys"] == ["9A"]
    assert detail["chosen"]
    assert detail["competing"]
    for item in detail["competing"]:
        assert item["provider"]
        assert item["key"]
        assert item["confidence"]
        assert item["content_version"] == "v1"
        assert item["verification"]
        assert item["decision"]


class _BoundedProvider:
    def __init__(self, statuses=None):
        self.calls = []
        self.statuses = list(statuses or [])

    def search_detailed(self, artist, title, isrc=None):
        self.calls.append(title)
        status = self.statuses.pop(0) if self.statuses else ProviderStatus.OK
        if status != ProviderStatus.OK:
            return [], ProviderCallOutcome(provider="GetSongBPM", status=status, request_made=True)
        return [_candidate("8A")], ProviderCallOutcome(
            provider="GetSongBPM", status=ProviderStatus.OK, request_made=True
        )


def test_bounded_runs_advance_and_preserve_budget_exhaustion(tmp_path):
    db = Database(tmp_path / "lib.db")
    for i in range(30):
        _track(db, f"f{i:02d}")
    client = _BoundedProvider([ProviderStatus.BUDGET_EXHAUSTED] * 25)
    first = research_key_candidates(
        Config(tmp_path), db, providers_override={"getsongbpm": client}, limit=25, dry_run=False
    )
    assert len(first["targets"]) == 25
    assert first["attempts"][0]["providers"][0]["status"] == "budget_exhausted"

    second_client = _BoundedProvider()
    second = research_key_candidates(
        Config(tmp_path), db, providers_override={"getsongbpm": second_client}, limit=25, dry_run=False
    )
    # The five never-attempted files advance to the front, followed by retries of the 20
    # budget-exhausted files; the bounded run does not simply repeat the first 25 IDs.
    assert len(second["targets"]) == 25
    assert second["targets"][:5] == [f"f{i:02d}" for i in range(25, 30)]
    assert set(second["targets"]) != set(first["targets"])
    assert len(second_client.calls) == 25


def test_research_only_execution_works_while_global_dry_run_is_true(tmp_path):
    db = Database(tmp_path / "lib.db")
    _track(db, "f1")
    client = _BoundedProvider()
    config = Config(tmp_path)
    assert config.dry_run is True
    result = research_key_candidates(
        config,
        db,
        providers_override={"getsongbpm": client},
        dry_run=True,
        execute_research=True,
    )
    assert len(client.calls) == 1
    assert result["dry_run"] is False
    assert result["research_only"] is True
    assert db.get_candidates("f1")



def test_key_recovery_cli_exposes_research_only_execution():
    from musicvault.__main__ import build_parser

    args = build_parser().parse_args(["key-recovery", "--execute-research", "--limit", "25"])
    assert args.execute_research is True
    assert args.limit == 25


def test_provider_report_includes_optional_key_providers(tmp_path):
    from musicvault.core.provider_policy import provider_report

    db = Database(tmp_path / "lib.db")
    with db._get_connection() as conn:
        report = provider_report(conn, Config(tmp_path))
    assert "getsongbpm" in report
    assert "acousticbrainz" in report
