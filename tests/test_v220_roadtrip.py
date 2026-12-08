"""v2.2.0 Roadtrip regressions: key recovery, licensing, folders, reliability, migration.

All fixtures are synthetic and offline. No Google client is constructed, no provider request is
made, and every write goes to a temporary SQLite database or temporary journal.
"""
from __future__ import annotations

import array
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from musicvault.config import Config
from musicvault.core.acoustic import (
    ACOUSTIC_ANALYZER_VERSION,
    TARGET_SR,
    _CAMELOT_MAJOR,
    _CAMELOT_MINOR,
    _score_chroma_to_camelot,
    _window_harmonic_chroma,
    estimate_tuning_cents,
)
from musicvault.core.camelot import (
    CAMELOT_DROPDOWN_VALUES,
    camelot_relation,
    camelot_to_musical,
    canonical_camelot,
    is_canonical_camelot,
    keys_conflict,
)
from musicvault.core.key_recovery import (
    collect_key_states,
    evaluate_key_state,
    key_coverage,
    key_override_report,
    plan_key_recovery,
    set_key_override,
)
from musicvault.core.key_sync import (
    apply_key_locks,
    apply_key_sheet_updates,
    build_key_sync_plan,
    resolve_key_columns,
)
from musicvault.core.provider_registry import (
    get_provider,
    key_providers,
    provider_for_family,
    providers_for_missing_fields,
    registry_report,
)
from musicvault.core.reliability import (
    classify_hydration_stall,
    progress_honesty,
    research_revisit_guard,
)
from musicvault.core.vault_folders import (
    canonical_destination,
    execute_folder_creation,
    plan_folder_creation,
)
from musicvault.db import SCHEMA_VERSION, Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.providers.acousticbrainz import AcousticBrainzProvider
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus
from musicvault.providers.getsongbpm import GetSongBPMProvider


# ---------------------------------------------------------------------------
# Camelot vocabulary and conflicts
# ---------------------------------------------------------------------------

def test_camelot_vocabulary_is_exactly_the_24_musical_keys():
    assert len(CAMELOT_DROPDOWN_VALUES) == 24
    assert len(set(CAMELOT_DROPDOWN_VALUES)) == 24
    assert CAMELOT_DROPDOWN_VALUES[0] == "1A"
    assert CAMELOT_DROPDOWN_VALUES[-1] == "12B"
    assert all(is_canonical_camelot(value) for value in CAMELOT_DROPDOWN_VALUES)


def test_camelot_canonicalisation_accepts_real_world_spellings():
    assert canonical_camelot("8a") == "8A"
    assert canonical_camelot(" A minor ") == "8A"
    assert canonical_camelot("Am") == "8A"
    assert canonical_camelot("C major") == "8B"
    assert canonical_camelot("H") == ""  # never guess an unknown token
    assert camelot_to_musical("8A") == "A minor"


def test_camelot_conflict_keeps_neighbours_and_relatives_apart():
    assert keys_conflict("8A", "8B")
    assert not keys_conflict("8A", "8a")
    assert camelot_relation("9A", "8A") in ("adjacent", "adjacent_fifth", "neighbour", "compatible")


# ---------------------------------------------------------------------------
# Provider licensing and field-based selection
# ---------------------------------------------------------------------------

def test_provider_registry_records_licence_identity_and_persistence():
    gsb = get_provider("getsongbpm")
    assert gsb is not None
    assert gsb.persistence == "cc_by_attribution"
    assert gsb.requires_attribution and "CC BY 4.0" in gsb.licence
    assert gsb.identity == "exact_recording"
    assert gsb.supplies("key") and gsb.supplies("bpm")

    beatport = get_provider("beatport")
    assert beatport is not None and beatport.usable_for("key") is False
    assert "not" in beatport.persistence.lower() or "forbid" in beatport.persistence.lower()

    tunebat = get_provider("tunebat")
    assert tunebat is not None and tunebat.usable_for("key") is False

    brainz = get_provider("acousticbrainz")
    assert brainz is not None and brainz.licence.startswith("CC0") and brainz.usable_for("key")


def test_provider_selection_uses_missing_fields_and_local_analysis_leads(tmp_path):
    plan = providers_for_missing_fields(["key"], Config(tmp_path), require_credential=False)
    names = [item["provider"] for item in plan["key"]]
    assert names[0] == "local_acoustic"
    assert "beatport" not in names and "tunebat" not in names
    assert "getsongbpm" in names

    order = [p.key for p in key_providers(Config(tmp_path), require_credential=False)]
    assert order[0] == "local_acoustic"


def test_registry_report_is_secret_free_and_marks_unconfigured_providers(tmp_path):
    report = registry_report(Config(tmp_path))
    assert report["providers"]
    text = repr(report)
    assert "api_key" not in text or "your" not in text
    gsb = next(row for row in report["providers"] if row["key"] == "getsongbpm")
    assert gsb["configured"] is False
    assert gsb["verdict"] == "available_but_not_configured"


def test_provider_families_resolve_to_registry_entries():
    assert provider_for_family("getsongbpm").key == "getsongbpm"
    assert provider_for_family("acousticbrainz").key == "acousticbrainz"


# ---------------------------------------------------------------------------
# Provider parsing (no network)
# ---------------------------------------------------------------------------

def test_getsongbpm_parses_open_key_tempo_and_versions():
    provider = GetSongBPMProvider(api_key="test-key")
    candidate = provider._parse_item_to_candidate(
        {
            "title": "Journey (Extended Mix)",
            "artist": "Artist",
            "tempo": "150.4",
            "open_key": "8A",
            "url": "https://getsongbpm.example/song/1",
        }
    )
    assert candidate is not None
    assert candidate.key == "8A"
    assert candidate.bpm == 150.4
    assert candidate.source_family == "getsongbpm"
    meta = candidate.source_metadata
    assert meta["licence"] == "CC BY 4.0"
    assert meta["attribution"]
    assert any(token.startswith("extended") for token in meta["version_tokens"])


def test_getsongbpm_accepts_musical_key_of_and_rejects_incomplete_rows():
    provider = GetSongBPMProvider(api_key="test-key")
    musical = provider._parse_item_to_candidate(
        {"title": "T", "artist": "A", "key_of": "A minor"}
    )
    assert musical is not None and musical.key == "8A"
    assert provider._parse_item_to_candidate({"title": "T"}) is None


def test_acousticbrainz_parses_cc0_low_level_features(monkeypatch):
    provider = AcousticBrainzProvider()

    def fake_request(*args, **kwargs):
        return ProviderCallOutcome(
            provider="AcousticBrainz",
            status=ProviderStatus.OK,
            http_status=200,
            data={
                "rhythm": {"bpm": 152.0},
                "tonal": {"key_key": "A", "key_scale": "minor"},
            },
            request_made=True,
        )

    monkeypatch.setattr(provider, "request_detailed", fake_request)
    candidates, outcome = provider.lookup_mbid("00000000-0000-0000-0000-000000000000")
    assert outcome.status == ProviderStatus.OK
    assert len(candidates) == 1
    assert candidates[0].key == "8A"
    assert candidates[0].bpm == 152.0
    assert candidates[0].source_metadata["licence"] == "CC0"


def test_acousticbrainz_refuses_without_a_recording_id():
    provider = AcousticBrainzProvider()
    candidates, outcome = provider.lookup_mbid("")
    assert candidates == []
    assert outcome.status == ProviderStatus.REQUEST_ERROR


# ---------------------------------------------------------------------------
# Key recovery states, conflicts and routing independence
# ---------------------------------------------------------------------------

def _candidate(key: str, provider: str = "SonoVault", family: str = "getsongbpm") -> Candidate:
    return Candidate(
        provider=provider,
        title="Track",
        artists=["Artist"],
        key=key,
        source_family=family,
        verification="exact_recording",
    )


def test_acoustic_high_key_is_verified_alone():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "in_source": True,
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.2.0",
        },
        [],
    )
    assert state.status == "verified"
    assert state.current_key == "8A"
    assert state.accepted is True
    assert state.routing_blocker is False


def test_conflicting_acoustic_and_provider_keys_are_held_not_applied():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.2.0",
        },
        [_candidate("8B")],
    )
    assert state.status == "conflict"
    assert state.accepted is False
    assert any(c["kind"] == "provider_disagreement" for c in state.conflicts)


def test_missing_key_never_blocks_parent_routing():
    state = evaluate_key_state({"file_id": "f1"}, [])
    assert state.status == "missing"
    assert state.to_dict()["routing_blocker"] is False
    assert state.to_dict()["parent_routing_allowed"] is True


def test_manual_lock_wins_and_records_disagreement():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.2.0",
        },
        [],
        {"value": "8b", "source": "sheet"},
    )
    assert state.status == "locked"
    assert state.current_key == "8B"
    assert any(c["kind"] == "manual_vs_acoustic" for c in state.conflicts)


def test_key_coverage_is_counted_separately_from_accuracy():
    states = [
        evaluate_key_state({"file_id": "a", "acoustic_key": "8A", "acoustic_confidence": "HIGH", "acoustic_status": "completed", "analyzer_version": "2.2.0"}, []),
        evaluate_key_state({"file_id": "b"}, []),
    ]
    coverage = key_coverage(states)
    assert coverage["total"] == 2
    assert coverage["usable_total"] == 1
    assert coverage["missing"] == 1
    assert "accuracy_note" in coverage and "usable_percent" in coverage


def test_manual_override_persists_and_clears_without_losing_research(tmp_path):
    db = Database(tmp_path / "lib.db")
    db.save_track(Track(file_id="f1", name="A - T.flac", metadata=TrackMetadata(artist="A", title="T")))

    result = set_key_override(db, "f1", "8a", note="test")
    assert result["key"] == "8A" and result["locked"] is True
    report = key_override_report(db)
    assert report["count"] == 1 and report["items"][0]["key"] == "8A"

    with pytest.raises(ValueError):
        set_key_override(db, "f1", "not-a-key")

    from musicvault.core.key_recovery import clear_key_override

    cleared = clear_key_override(db, "f1")
    assert cleared["cleared"] is True
    assert cleared["research_preserved"] is True
    assert key_override_report(db)["count"] == 0


def test_key_recovery_plan_is_read_only_and_reports_all_24_values(tmp_path):
    db = Database(tmp_path / "lib.db")
    db.save_track(Track(file_id="f1", name="A - T.flac", metadata=TrackMetadata(artist="A", title="T")))
    plan = plan_key_recovery(Config(tmp_path), db)
    assert plan["read_only"] is True
    assert plan["camelot_values"] == CAMELOT_DROPDOWN_VALUES
    assert plan["preview_hash"]


def test_key_sync_plan_refuses_duplicate_key_headers(tmp_path):
    db = Database(tmp_path / "lib.db")
    headers = ["Drive ID", "User Key", "User Key", "Suggested Key"]
    plan = build_key_sync_plan(db, headers=headers, data_rows=[])
    assert any(hold["action"] == "duplicate_key_headers" for hold in plan["holds"])
    assert plan["changes"] == []


def test_key_sync_apply_refuses_without_approval_or_gate(tmp_path):
    db = Database(tmp_path / "lib.db")
    plan = {"preview_hash": "abc", "changes": []}
    refused = apply_key_locks(Config(tmp_path), db, plan, approval_hash="wrong")
    assert refused["status"] == "refused"

    class _Gated:
        dry_run = False
        key_sync_apply_enabled = False

    still_refused = apply_key_locks(_Gated(), db, plan, approval_hash="abc")
    assert still_refused["status"] == "refused"


def test_key_sheet_updates_require_a_gate_and_write_nothing_elsewhere(tmp_path):
    refused = apply_key_sheet_updates(
        Config(tmp_path), {"updates": [{"range": "Tracks!K2", "value": "8A"}]}, None, approval_hash="x"
    )
    assert refused["status"] == "refused"


def test_resolve_key_columns_finds_the_four_key_columns():
    columns = resolve_key_columns(
        ["Drive ID", "Title", "User Key", "Suggested Key", "Key Source", "Key Sync State"]
    )
    assert columns["id_col"] == 0
    assert columns["user_key_col"] == 2
    assert columns["suggested_key_col"] == 3
    assert columns["key_source_col"] == 4
    assert columns["key_state_col"] == 5


# ---------------------------------------------------------------------------
# Vault folder planning, deduplication and gated creation
# ---------------------------------------------------------------------------

def test_subgenre_is_optional_and_must_belong_to_the_parent():
    full = canonical_destination("Hardstyle", "Rawstyle")
    assert full["segments"] == ["Hardstyle", "Rawstyle"]
    assert full["valid"] is True

    foreign = canonical_destination("Hardstyle", "Techno")
    assert foreign["segments"] == ["Hardstyle"]

    parent_only = canonical_destination("Hardstyle", "")
    assert parent_only["segments"] == ["Hardstyle"]


def test_folder_plan_deduplicates_case_and_detects_duplicate_folders():
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[
            {"file_id": "f1", "parent": "Hardstyle", "subgenre": "Rawstyle"},
            {"file_id": "f2", "parent": "hardstyle"},
            {"file_id": "f3", "parent": "Techno"},
            {"file_id": "f4", "parent": "House"},
        ],
        existing_folders={
            "HARDSTYLE": ["hardstyle-id"],
            # A same-named root folder must NOT satisfy a nested subgenre destination.
            "rawstyle": ["wrong-root-id"],
            "Hardstyle/Rawstyle": ["rawstyle-id"],
            "House": ["house-1", "house-2"],
        },
    )
    by_name = {item["folder_name"]: item for item in plan["items"]}
    assert by_name["Hardstyle"]["status"] == "exists"
    assert by_name["Rawstyle"]["status"] == "exists"
    assert by_name["Rawstyle"]["path"] == "Hardstyle/Rawstyle"
    assert by_name["Rawstyle"]["folder_id"] == "rawstyle-id"
    assert by_name["Techno"]["status"] == "create_on_apply"
    assert by_name["House"]["status"] == "duplicate_existing_conflict"
    assert plan["counts"]["create"] == 1
    assert plan["policy"]["moves_files"] is False


def test_folder_execute_requires_exact_approval_and_gate(tmp_path):
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[{"file_id": "f1", "parent": "Techno"}],
    )

    class _Drive:
        def get_children_folders(self, parent_id):
            return {}

        def create_folder_once(self, *args, **kwargs):
            return "new-id"

    refused = execute_folder_creation(
        Config(tmp_path), None, plan, _Drive(), approval_hash="wrong", journal_path=tmp_path / "j.jsonl"
    )
    assert refused["status"] == "refused"


def test_folder_execute_creates_once_and_verifies_readback(tmp_path):
    db = Database(tmp_path / "lib.db")
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[{"file_id": "f1", "parent": "Techno"}],
    )
    key = plan["items"][0]["folder_key"]

    class _Drive:
        def __init__(self):
            self.calls = []
            self.listing = {}

        def get_children_folders(self, parent_id):
            return dict(self.listing)

        def create_folder_once(self, parent_id, name, allow_live_writes=False):
            self.calls.append((parent_id, name, allow_live_writes))
            self.listing[name] = ["new-id"]
            return "new-id"

    config = SimpleNamespace(dry_run=False, vault_folder_apply_enabled=True)
    drive = _Drive()
    result = execute_folder_creation(
        config,
        db,
        plan,
        drive,
        approval_hash=plan["preview_hash"],
        journal_path=tmp_path / "folders.jsonl",
        approve_folder_keys=[key],
    )
    assert result["status"] == "completed"
    assert result["created"][0]["folder_id"] == "new-id"
    assert len(drive.calls) == 1
    assert db.get_vault_folder_creations("vault")
    assert result["moves_files"] is False


# ---------------------------------------------------------------------------
# Reliability: stalls, revisits, honest progress
# ---------------------------------------------------------------------------

def test_hydration_stall_classification_distinguishes_causes():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    pending = classify_hydration_stall({"file_id": "a", "hydration_status": "pending", "hydration_attempts": 0}, now)
    assert pending["code"] == "pending_never_attempted"

    successful = classify_hydration_stall({"file_id": "b", "hydration_status": "success"}, now)
    assert successful["stalled"] is False

    overdue = classify_hydration_stall(
        {
            "file_id": "c",
            "hydration_status": "retryable_failure",
            "hydration_attempts": 2,
            "next_hydrate_retry_utc": (now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        now,
    )
    assert overdue["stalled"] is True
    assert overdue["code"] == "past_retry_without_attempt"


def test_research_revisit_guard_does_not_repeat_terminal_work():
    assert research_revisit_guard("success", 2, content_version="v1", researched_version="v1")["revisit"] is False
    assert research_revisit_guard("success", 2, content_version="v2", researched_version="v1")["revisit"] is True
    assert research_revisit_guard("success", 2, force=True)["revisit"] is True
    assert research_revisit_guard("success", 0)["reason"] == "legacy_zero_attempt"


def test_progress_is_unknown_rather_than_a_fabricated_zero():
    unknown = progress_honesty(0, 0)
    assert unknown["percent"] is None and unknown["eta_seconds"] is None
    measured = progress_honesty(25, 100, measured_units_per_second=5)
    assert measured["percent"] == 25.0
    assert measured["eta_seconds"] == 15


# ---------------------------------------------------------------------------
# Schema 4 migration
# ---------------------------------------------------------------------------

def test_schema_is_four_and_migrates_a_v3_database_additively(tmp_path):
    assert SCHEMA_VERSION == 4
    path = tmp_path / "lib.db"
    db = Database(path)
    with db._get_connection() as conn:
        conn.execute("DROP TABLE vault_folder_creations")
        conn.execute("DROP TABLE key_research_work")
        conn.execute("DROP TABLE key_research_runs")
        conn.execute("DROP TABLE manual_field_locks")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 4")
        conn.execute("PRAGMA user_version = 3")

    migrated = Database(path)
    assert migrated.get_schema_version() == 4
    with migrated._get_connection() as conn:
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    assert {"manual_field_locks", "key_research_runs", "key_research_work", "vault_folder_creations"} <= names


def test_schema_four_adds_no_destructive_column_changes(tmp_path):
    db = Database(tmp_path / "lib.db")
    with db._get_connection() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tracks)").fetchall()}
    # The live schema's identity and evidence columns survive the additive migration.
    assert {"file_id", "name", "hydration_status", "hydration_version"} <= columns


# ---------------------------------------------------------------------------
# Acoustic key improvement: tuning correction for detuned, kick-heavy material
# ---------------------------------------------------------------------------

def _midi_freq(note: int, detune_cents: float = 0.0) -> float:
    return 440.0 * (2.0 ** ((note - 69) / 12.0)) * (2.0 ** (detune_cents / 1200.0))


def _synth_key_chord(root_pc: int, mode: str, detune_cents: float = 0.0, seconds: float = 6.6):
    root = 48 + root_pc
    third = 4 if mode == "major" else 3
    notes = [root - 12, root, root + third, root + 7, root + 12]
    n = int(seconds * TARGET_SR)
    out = array.array("f", [0.0]) * n
    for index, note in enumerate(notes):
        freq = _midi_freq(note, detune_cents)
        omega = 2.0 * math.pi * freq / TARGET_SR
        amp = 0.28 / (1.0 + 0.35 * index)
        for i in range(n):
            out[i] += amp * (math.sin(omega * i) + 0.18 * math.sin(2.0 * omega * i))
    # Hardstyle-style kick: 52 Hz body every 500 ms.
    period = int(0.5 * TARGET_SR)
    for start in range(0, n, period):
        for i in range(min(int(0.09 * TARGET_SR), n - start)):
            t = i / TARGET_SR
            out[start + i] += 0.55 * math.exp(-35.0 * t) * math.sin(2.0 * math.pi * 52.0 * t)
    return out


def test_analyzer_version_is_bumped_for_the_new_detector():
    assert ACOUSTIC_ANALYZER_VERSION == "2.2.0"


def test_tuning_estimator_recovers_a_detuned_master():
    from musicvault.core.acoustic import _FFT_N, _rfft_mag_2048

    samples = _synth_key_chord(9, "minor", detune_cents=35.0)
    # Mirror the analyser's 2x decimation and framing so the estimator sees the real spectra.
    dec = [
        0.125 * samples[2 * i]
        + 0.375 * samples[2 * i + 1]
        + 0.375 * samples[2 * i + 2]
        + 0.125 * samples[2 * i + 3]
        for i in range((len(samples) - 4) // 2)
    ]
    spectra = [
        _rfft_mag_2048(dec[pos : pos + _FFT_N])
        for pos in range(0, len(dec) - _FFT_N, 2480)
    ]
    assert 20.0 <= estimate_tuning_cents(spectra) <= 50.0


@pytest.mark.parametrize("root_pc,mode", [(9, "minor"), (0, "major"), (2, "minor")])
def test_detuned_kick_heavy_material_still_resolves_to_its_key(root_pc, mode):
    chromas = []
    for phase in range(3):
        samples = _synth_key_chord(root_pc, mode, detune_cents=30.0)
        # Rotate the frame alignment by one second per window to avoid a fixed-grid artefact.
        shift = int(phase * 0.7 * TARGET_SR)
        chroma = _window_harmonic_chroma(samples[shift:] + samples[:shift])
        if chroma is not None:
            chromas.append(chroma)
    assert chromas
    _, camelot, confidence, reason, _, _, _ = _score_chroma_to_camelot(chromas)
    expected = _CAMELOT_MAJOR[root_pc] if mode == "major" else _CAMELOT_MINOR[root_pc]
    assert camelot == expected, reason
    assert confidence in ("HIGH", "MEDIUM"), reason
