"""v2.2.0 pre-publication acceptance: evidence preservation, licensing, nested folders.

Every fixture is offline and synthetic. No Drive/Sheets/Google client is constructed, no provider
request is made and every write lands in a temporary SQLite database or journal.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from musicvault.__main__ import build_parser
from musicvault.config import Config
from musicvault.core.acoustic_audit import audit_acoustic_evidence
from musicvault.core.acoustic_evidence import (
    ACOUSTIC_FIELD_MIN_VERSIONS,
    acoustic_field_action,
    analyzer_version_supports_field,
    assess_acoustic_evidence,
    candidate_analyzer_version_is_current,
    candidate_field_compatibility,
)
from musicvault.core.key_recovery import evaluate_key_state, research_key_candidates
from musicvault.core.library_audit import (
    ACOUSTIC_BLOCKED_INSUFFICIENT,
    ACOUSTIC_REANALYSIS_ANALYZER,
    _acoustic_workload,
)
from musicvault.core.provider_registry import get_provider
from musicvault.core.sheets_sync import _acoustic_candidates_for_write
from musicvault.core.vault_folders import (
    execute_folder_creation,
    normalize_folder_mapping,
    plan_folder_creation,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus, canonical_provider_family
from musicvault.providers.getsongbpm import GetSongBPMProvider


# ---------------------------------------------------------------------------
# P0: field-specific analyzer compatibility
# ---------------------------------------------------------------------------

def test_bpm_from_2_0_7_is_current_while_its_key_needs_reanalysis():
    evidence = assess_acoustic_evidence(
        {
            "status": "completed",
            "analyzer_version": "2.0.7",
            "content_version": "v1",
            "bpm_confidence": "HIGH",
            "key_confidence": "HIGH",
        },
        "v1",
    )
    assert evidence.bpm_currency == "current"
    assert evidence.key_currency == "stale_analyzer"
    assert evidence.bpm_compatible is True and evidence.key_compatible is False
    # The whole-row currency remains stale for scheduling/audit, but BPM is not retried as missing.
    action, reason = acoustic_field_action(evidence, False, "bpm")
    assert action == "held", reason
    action, reason = acoustic_field_action(evidence, False, "key")
    assert action == "acoustic_due" and "field_analyzer_version_stale:key" in reason


def test_field_minimum_versions_are_explicit_and_ordered():
    assert ACOUSTIC_FIELD_MIN_VERSIONS == {"bpm": "2.0.7", "key": "2.2.0"}
    assert analyzer_version_supports_field("2.0.7", "bpm")
    assert not analyzer_version_supports_field("2.0.7", "key")
    assert analyzer_version_supports_field("2.2.0", "bpm")
    assert analyzer_version_supports_field("2.2.0", "key")
    assert not analyzer_version_supports_field("", "bpm")


def _acoustic_candidate(version: str, key: str = "8A", bpm: float = 150.0) -> Candidate:
    return Candidate(
        provider="Local Acoustic DSP",
        title="T",
        artists=["A"],
        bpm=bpm,
        key=key,
        verification="Duration supported",
        source_family="local_acoustic",
        source_metadata={
            "analyzer_version": version,
            "bpm_confidence": "HIGH",
            "key_confidence": "HIGH",
        },
    )


def test_stale_acoustic_key_is_dropped_but_bpm_is_written():
    kept, dropped, bpm_only = _acoustic_candidates_for_write(
        [_acoustic_candidate("2.0.7"), _acoustic_candidate("2.0.6.4"), _acoustic_candidate("2.2.0")]
    )
    assert dropped == 1 and bpm_only == 1
    assert len(kept) == 2
    old = next(c for c in kept if c.source_metadata["analyzer_version"] == "2.0.7")
    assert old.bpm == 150.0 and old.key is None
    assert "key_dropped_reason" in old.source_metadata
    fresh = next(c for c in kept if c.source_metadata["analyzer_version"] == "2.2.0")
    assert fresh.key == "8A"


def test_candidate_compatibility_is_field_scoped():
    meta = {"analyzer_version": "2.0.7"}
    assert candidate_field_compatibility(meta) == {"bpm": True, "key": False}
    assert candidate_analyzer_version_is_current(meta, "bpm") is True
    assert candidate_analyzer_version_is_current(meta, "key") is False
    assert candidate_analyzer_version_is_current({"analyzer_version": "2.2.0"}) is True


def test_audit_reports_bpm_and_key_currency_separately(tmp_path):
    db = Database(tmp_path / "lib.db")
    db.save_track(
        Track(
            file_id="old",
            name="A - T.flac",
            metadata=TrackMetadata(version="v1", artist="A", title="T"),
        )
    )
    db.save_track(
        Track(
            file_id="new",
            name="A - T2.flac",
            metadata=TrackMetadata(version="v1", artist="A", title="T2"),
        )
    )
    common = {
        "status": "completed",
        "content_version": "v1",
        "bpm": 150,
        "key": "8A",
        "bpm_confidence": "HIGH",
        "key_confidence": "HIGH",
    }
    db.save_acoustic_analysis({"file_id": "old", "analyzer_version": "2.0.7", **common})
    db.save_acoustic_analysis({"file_id": "new", "analyzer_version": "2.2.0", **common})

    with db._get_connection() as conn:
        payload = audit_acoustic_evidence(conn, sample_limit=10)
    assert payload["analyses"]["bpm_stale_analyzer_version"] == 0
    assert payload["analyses"]["key_stale_analyzer_version"] == 1
    assert payload["analyses"]["by_field_currency"]["bpm"]["current"] == 2
    assert payload["analyses"]["by_field_currency"]["key"]["stale_analyzer"] == 1
    assert payload["reanalysis"]["files_requiring_targeted_key_reanalysis"] == 1
    assert payload["reanalysis"]["files_requiring_targeted_bpm_reanalysis"] == 0


def test_library_audit_does_not_reanalyze_a_compatible_bpm_gap():
    record = {
        "fields": {
            "bpm": {"value": None, "confidence": None, "state": "missing", "reason": ""},
            "key": {"value": "8A", "confidence": "HIGH", "state": "verified", "reason": ""},
        },
        "acoustic_evidence": {
            "currency": "stale_analyzer",
            "bpm_currency": "current",
            "key_currency": "current",
        },
    }
    workload = _acoustic_workload(record)
    assert workload["fields_unresolved"] == ["bpm"]
    assert workload["category"] == ACOUSTIC_BLOCKED_INSUFFICIENT
    assert workload["field_currencies"]["bpm"] == "current"

    key_gap = {
        "fields": {
            "bpm": {"value": "150", "confidence": "HIGH", "state": "verified", "reason": ""},
            "key": {"value": None, "confidence": None, "state": "missing", "reason": ""},
        },
        "acoustic_evidence": {
            "currency": "stale_analyzer",
            "bpm_currency": "current",
            "key_currency": "stale_analyzer",
        },
    }
    workload = _acoustic_workload(key_gap)
    assert workload["category"] == ACOUSTIC_REANALYSIS_ANALYZER
    assert workload["fields_unresolved"] == ["key"]


def test_old_acoustic_key_is_retained_and_flagged_for_optional_reanalysis():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.0.7",
        },
        [],
    )
    # Historical acceptance is not erased just because a better analyzer exists.
    assert state.status == "verified"
    assert state.accepted is True
    assert state.current_key == "8A"
    assert state.acoustic_key == "8A"
    assert state.acoustic_confidence == "HIGH"
    assert state.acoustic_key_current is False
    assert state.key_reanalysis_eligible is True
    assert any("acoustic_key_older_analyzer_reanalysis_available" in reason for reason in state.reasons)
    assert state.routing_blocker is False


def test_old_acoustic_key_still_participates_in_conflict_safeguards():
    state = evaluate_key_state(
        {
            "file_id": "f1",
            "acoustic_key": "8A",
            "acoustic_confidence": "HIGH",
            "acoustic_status": "completed",
            "analyzer_version": "2.0.7",
        },
        [
            Candidate(
                provider="SonoVault",
                title="Track",
                artists=["Artist"],
                key="8B",
                source_family="getsongbpm",
                verification="exact_recording",
            )
        ],
    )
    assert state.status == "conflict"
    assert state.accepted is False
    assert any(c["kind"] == "provider_disagreement" for c in state.conflicts)


# ---------------------------------------------------------------------------
# P0: schema migration preservation, idempotency and backup integrity
# ---------------------------------------------------------------------------

def _downgrade_to_v3(db: Database) -> None:
    with db._get_connection() as conn:
        conn.execute("DROP TABLE vault_folder_creations")
        conn.execute("DROP TABLE key_research_work")
        conn.execute("DROP TABLE key_research_runs")
        conn.execute("DROP TABLE manual_field_locks")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 4")
        # get_schema_version() derives from schema_migrations, so a real v3 row is required.
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_utc, backup_path, notes) "
            "VALUES (3, '2026-01-01T00:00:00Z', '', 'v3_fixture')"
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()


def test_v3_migration_preserves_research_candidates_and_decisions(tmp_path):
    path = tmp_path / "lib.db"
    db = Database(path)
    db.save_track(
        Track(
            file_id="f1",
            name="Artist - Title.flac",
            is_live_source=True,
            metadata=TrackMetadata(version="v1", artist="Artist", title="Title", duration=200.0),
        )
    )
    db.save_candidates(
        "f1",
        [
            Candidate(
                provider="SonoVault",
                title="Title",
                artists=["Artist"],
                bpm=150.0,
                key="8A",
                source_family="sonovault",
                verification="ISRC supported",
            )
        ],
        content_version="v1",
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('f1','genre','Hardstyle','HIGH','HIGH_LOCKED','research','2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('f1','key','8B','USER','USER_LOCKED','manual','2026-01-01T00:00:00Z')"
        )
    _downgrade_to_v3(db)

    migrated = Database(path)
    assert migrated.get_schema_version() == 4
    candidates = migrated.get_candidates("f1")
    assert [(c.provider, c.key, c.bpm) for c in candidates] == [("SonoVault", "8A", 150.0)]
    with migrated._get_connection() as conn:
        decisions = {
            row["field_name"]: (row["value"], row["state"])
            for row in conn.execute("SELECT * FROM field_decisions WHERE file_id='f1'").fetchall()
        }
        track = conn.execute("SELECT * FROM tracks WHERE file_id='f1'").fetchone()
    assert decisions["genre"] == ("Hardstyle", "HIGH_LOCKED")
    assert decisions["key"] == ("8B", "USER_LOCKED")
    assert track is not None and track["artist"] == "Artist"

    backups = sorted(tmp_path.glob("lib.db.pre_v220_schema4_*.sqlite"))
    assert backups, "a verified pre-migration backup must exist"
    backup = sqlite3.connect(str(backups[-1]))
    try:
        assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert backup.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
        assert backup.execute("SELECT key FROM candidates WHERE file_id='f1'").fetchone()[0] == "8A"
    finally:
        backup.close()

    # Re-opening a schema-4 database is a true no-op: one migration record, no second backup.
    before = len(list(tmp_path.glob("lib.db.pre_v220_schema4_*.sqlite")))
    again = Database(path)
    assert again.get_schema_version() == 4
    with again._get_connection() as conn:
        rows = conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=4").fetchone()[0]
    assert rows == 1
    assert len(list(tmp_path.glob("lib.db.pre_v220_schema4_*.sqlite"))) == before


# ---------------------------------------------------------------------------
# P1: licensing, family unification and non-repeating research
# ---------------------------------------------------------------------------

def test_getsongbpm_and_getsongkey_are_one_family():
    assert canonical_provider_family("GetSongKEY") == "getsongbpm"
    assert canonical_provider_family("GetSongBPM / GetSongKEY") == "getsongbpm"
    provider = get_provider("getsongbpm")
    assert provider.aliases == ("getsongkey",)
    assert "3,000 requests/hour" in provider.rate_limit
    assert "https://getsongbpm.com/about" in provider.evidence_urls
    assert "https://getsongkey.com/about" in provider.evidence_urls
    assert provider.persistence == "cc_by_attribution"
    assert provider.attribution


def test_getsongbpm_pacing_credential_and_cache_policy():
    provider = GetSongBPMProvider(api_key="secret-test-key")
    assert provider.MIN_REQUIRED_DELAY_SECONDS >= 1.2  # 3,000/hour floor
    assert provider.default_delay >= provider.MIN_REQUIRED_DELAY_SECONDS
    assert provider.can_persist_cache() is False  # generic cache cannot carry attribution
    # The credential is registered as a secret and is redacted from diagnostics.
    assert "secret-test-key" not in provider._redact("api_key=secret-test-key")


class _FakeKeyProvider:
    def __init__(self, key: str = "8A"):
        self.key = key
        self.calls = 0

    def search_detailed(self, artist, title, isrc=None):
        self.calls += 1
        return (
            [
                Candidate(
                    provider="GetSongBPM",
                    title=title,
                    artists=[artist],
                    key=self.key,
                    source_family="getsongbpm",
                    verification="ISRC supported",
                    match_confidence="exact",
                    source_metadata={"licence": "CC BY 4.0", "key_confidence": "LOW"},
                )
            ],
            ProviderCallOutcome(
                provider="GetSongBPM", status=ProviderStatus.OK, request_made=True
            ),
        )


def _research_track(db: Database) -> None:
    db.save_track(
        Track(
            file_id="f1",
            name="Artist - Title.flac",
            is_live_source=True,
            metadata=TrackMetadata(version="v1", artist="Artist", title="Title", duration=200.0),
        )
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership "
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source','src','f1','','[]',0,0)"
        )


def test_completed_provider_work_is_not_repeated_but_a_new_provider_is_tried(tmp_path):
    db = Database(tmp_path / "lib.db")
    _research_track(db)
    config = Config(tmp_path)
    first = _FakeKeyProvider("8A")
    result = research_key_candidates(
        config, db, providers_override={"getsongbpm": first}, dry_run=False
    )
    assert first.calls == 1
    assert result["attempts"][0]["providers"][0]["request_made"] is True

    second = _FakeKeyProvider("8A")
    result = research_key_candidates(
        config, db, providers_override={"getsongbpm": second}, dry_run=False
    )
    assert second.calls == 0, "completed provider work at the same content version must not repeat"
    assert result["targets"] == [], "a fully completed file is not re-selected by a later run"
    assert result["attempts"] == []

    # A newly introduced provider has no work row, so it is queried exactly once.
    newcomer = _FakeKeyProvider("8B")
    result = research_key_candidates(
        config,
        db,
        providers_override={"getsongbpm": _FakeKeyProvider("8A"), "newprovider": newcomer},
        dry_run=False,
    )
    assert newcomer.calls == 1
    assert db.get_key_research_run()["status"] == "completed"


# ---------------------------------------------------------------------------
# P2: nested folder execution and operator mapping
# ---------------------------------------------------------------------------

class _NestedDrive:
    def __init__(self, root_id: str = "vault"):
        self.root_id = root_id
        self.listing = {}
        self.calls = []
        self._next = 1

    def get_children_folders(self, parent_id):
        return dict(self.listing.get(parent_id, {}))

    def create_folder_once(self, parent_id, name, allow_live_writes=False):
        self.calls.append((parent_id, name, allow_live_writes))
        folder_id = f"id-{self._next}"
        self._next += 1
        self.listing.setdefault(parent_id, {})[name] = [folder_id]
        return folder_id


def test_nested_folder_creation_uses_the_parent_id_not_the_root(tmp_path):
    db = Database(tmp_path / "lib.db")
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[{"file_id": "f1", "parent": "Hardstyle", "subgenre": "Rawstyle"}],
    )
    create_keys = [item["folder_key"] for item in plan["items"] if item["status"] == "create_on_apply"]
    assert len(create_keys) == 2
    config = SimpleNamespace(dry_run=False, vault_folder_apply_enabled=True)
    drive = _NestedDrive()
    result = execute_folder_creation(
        config,
        db,
        plan,
        drive,
        approval_hash=plan["preview_hash"],
        journal_path=tmp_path / "folders.jsonl",
        approve_folder_keys=create_keys,
    )
    assert result["status"] == "completed"
    assert drive.calls[0] == ("vault", "Hardstyle", True)
    parent_id = drive.listing["vault"]["Hardstyle"][0]
    assert drive.calls[1] == (parent_id, "Rawstyle", True)
    assert {c["path"] for c in result["created"]} == {"Hardstyle", "Hardstyle/Rawstyle"}
    assert len(result["nested_created"]) == 1

    # Re-planning now finds both folders in their real parents; nothing is created again.
    existing = {"Hardstyle": drive.listing["vault"]["Hardstyle"], "Hardstyle/Rawstyle": drive.listing[parent_id]["Rawstyle"]}
    replanned = plan_folder_creation(
        vault_folder_id="vault",
        records=[{"file_id": "f1", "parent": "Hardstyle", "subgenre": "Rawstyle"}],
        existing_folders=existing,
    )
    assert replanned["counts"]["create"] == 0
    assert replanned["counts"]["exists"] == 2


def test_nested_child_is_held_when_its_parent_cannot_be_resolved(tmp_path):
    db = Database(tmp_path / "lib.db")
    plan = plan_folder_creation(
        vault_folder_id="vault",
        records=[{"file_id": "f1", "parent": "Hardstyle", "subgenre": "Rawstyle"}],
    )
    create_keys = [item["folder_key"] for item in plan["items"] if item["status"] == "create_on_apply"]

    class _FailingParent(_NestedDrive):
        def create_folder_once(self, parent_id, name, allow_live_writes=False):
            self.calls.append((parent_id, name, allow_live_writes))
            raise RuntimeError("transport down")

    config = SimpleNamespace(dry_run=False, vault_folder_apply_enabled=True)
    result = execute_folder_creation(
        config,
        db,
        plan,
        _FailingParent(),
        approval_hash=plan["preview_hash"],
        journal_path=tmp_path / "folders.jsonl",
        approve_folder_keys=create_keys,
    )
    assert result["status"] == "partial"
    assert any("parent folder was not created" in u["reason"] for u in result["unknown"])
    assert result["moves_files"] is False


def test_operator_mapping_resolves_ambiguous_destination_and_is_hash_bound():
    records = [{"file_id": "f1", "parent": "Hardstyle X"}]
    unmapped = plan_folder_creation(vault_folder_id="vault", records=records)
    mapped = plan_folder_creation(
        vault_folder_id="vault",
        records=records,
        folder_mapping={"aliases": {"Hardstyle X": "Hardstyle/Rawstyle"}},
    )
    assert unmapped["counts"]["mapped_records"] == 0
    assert mapped["counts"]["mapped_records"] == 1
    assert mapped["mapping"]["applied"][0]["destination"] == "Hardstyle/Rawstyle"
    assert {i["path"] for i in mapped["items"]} == {"Hardstyle", "Hardstyle/Rawstyle"}
    assert mapped["preview_hash"] != unmapped["preview_hash"]

    # A subgenre that does not belong to the mapped parent is dropped, never flattened into it.
    foreign = normalize_folder_mapping({"aliases": {"X": {"parent": "Hardstyle", "subgenre": "Techno"}}})
    assert foreign["x"]["segments"] == ["Hardstyle"]


def test_folder_mapping_rejects_unusable_targets():
    assert normalize_folder_mapping({"aliases": {"X": "A/B/C"}}) == {}


# ---------------------------------------------------------------------------
# P4: CLI surface
# ---------------------------------------------------------------------------

def test_new_commands_and_mapping_flag_parse():
    parser = build_parser()
    parsed = parser.parse_args(["vault-folder-plan", "--mapping", "mapping.json", "--export-json", "f.json"])
    assert parsed.mapping == "mapping.json"
    for command in (
        "providers",
        "reliability",
        "key-recovery",
        "key-override",
        "key-sync",
        "vault-folder-plan",
        "progress",
    ):
        assert parser.parse_args([command]).command == command
    assert (
        parser.parse_args(
            ["vault-folder-execute", "--plan", "f.json", "--confirm-sha256", "x", "--journal", "j.jsonl"]
        ).command
        == "vault-folder-execute"
    )


def test_acoustic_evidence_categories_reconcile_with_the_library(tmp_path):
    from musicvault.cli.progress_report import collect_progress

    db = Database(tmp_path / "lib.db")
    for index in range(5):
        db.save_track(
            Track(
                file_id=f"f{index}",
                name=f"Artist - Title {index}.flac",
                is_live_source=True,
                metadata=TrackMetadata(version="v1", artist="Artist", title=f"Title {index}"),
            )
        )
    rows = [
        ("f0", "2.2.0", "completed"),
        ("f1", "2.2.0", "completed"),
        ("f2", "2.0.7", "completed"),
        ("f3", "2.2.0", "failed"),
    ]
    for fid, version, status in rows:
        db.save_acoustic_analysis(
            {
                "file_id": fid,
                "content_version": "v1",
                "status": status,
                "analyzer_version": version,
                "bpm": 150 if status == "completed" else None,
                "bpm_confidence": "HIGH" if status == "completed" else "LOW",
                "raw_key": "8A",
                "key": "8A" if version == "2.2.0" and status == "completed" else "",
                "key_confidence": "HIGH" if version == "2.2.0" and status == "completed" else "LOW",
                "error_text": "" if status == "completed" else "decode failed",
            }
        )
    snapshot = collect_progress(
        db, Config(tmp_path), engine={"available": False, "engine_jobs": []}
    )
    acoustic = snapshot["acoustic"]
    assert acoustic["analyses_total"] == 4
    assert acoustic["current_analyzer"] == 2
    assert acoustic["older_analyzer"] == 1
    assert acoustic["failed"] == 1
    assert acoustic["library_total"] == 5
    assert acoustic["missing_evidence"] == 1
    assert acoustic["categories_reconcile"] is True


def test_migration_impact_preview_is_read_only_and_reports_pending_work(tmp_path):
    from musicvault.core.migration_impact import build_migration_impact

    path = tmp_path / "lib.db"
    db = Database(path)
    before = db.get_schema_version()
    _downgrade_to_v3(db)
    impact = build_migration_impact(path)
    assert impact["schema_version"] == 3
    assert impact["target_schema_version"] == 4
    assert impact["migration_required"] is True
    assert impact["backup_required"] is True
    assert set(impact["tables_to_add"]) >= {"key_research_work", "vault_folder_creations"}
    assert impact["mutations_performed"] is False
    # Reading the preview must not migrate or create a backup.
    assert Database(path, initialize=False).get_schema_version() == 3
    assert not list(tmp_path.glob("*.pre_v220_schema4_*"))


def test_nested_subgenre_destination_is_executable_and_parent_remains_the_fallback():
    from musicvault.core.routing import destination_layer

    vault = {"Hardstyle": ["hs"], "Hardcore": ["hc"]}
    nested = {"hs": {"Rawstyle": ["hs-raw"], "Xtra Raw": ["hs-xtra"]}}
    resolved = destination_layer(
        "Hardstyle",
        parents=["source"],
        vault_folders=vault,
        source_folder_id="source",
        subgenre="Rawstyle",
        nested_folders=nested,
    )
    assert resolved["status"] == "resolved_existing_vault_folder"
    assert resolved["destination_id"] == "hs-raw"
    assert resolved["nested"] is True

    fallback = destination_layer(
        "Hardstyle",
        parents=["source"],
        vault_folders=vault,
        source_folder_id="source",
        subgenre="Rawstyle",
        nested_folders={},
    )
    assert fallback["destination_id"] == "hs"
    assert fallback["nested"] is False

    inside = destination_layer(
        "Hardstyle",
        parents=["hs-raw"],
        vault_folders=vault,
        source_folder_id="source",
        subgenre="Rawstyle",
        nested_folders=nested,
    )
    assert inside["status"] == "already_in_destination"
    assert inside["destination_id"] == "hs-raw"

    ambiguous = destination_layer(
        "Hardstyle",
        parents=["source"],
        vault_folders=vault,
        source_folder_id="source",
        subgenre="Rawstyle",
        nested_folders={"hs": {"Rawstyle": ["a", "b"]}},
    )
    assert ambiguous["status"] == "held_ambiguous_destination"
    assert ambiguous["destination_id"] == ""


def test_new_provider_recovers_a_terminal_track_without_repeating_completed_work(tmp_path):
    from musicvault.core.provider_policy import ProviderPolicy

    db = Database(tmp_path / "lib.db")

    def _track(fid: str) -> None:
        db.save_track(
            Track(
                file_id=fid,
                name="Artist - Title.flac",
                is_live_source=True,
                metadata=TrackMetadata(version="v1", artist="Artist", title="Title"),
            )
        )
        db.update_research_result(
            fid,
            status="success",
            version="v1",
            candidates=[],
            provider_calls={"GetSongBPM": {"status": "not_configured"}},
            research_incomplete=False,
        )

    _track("new")
    _track("done")
    _track("legacy")
    _track("retry")
    with db._get_connection() as conn:
        conn.execute(
            "UPDATE tracks SET research_attempts=1, provider_calls_json=? WHERE file_id='done'",
            ('{"GetSongBPM": {"status": "success"}}',),
        )
        # Terminal record created before GetSongBPM existed: no GetSongBPM audit key at all.
        conn.execute(
            "UPDATE tracks SET research_attempts=1, provider_calls_json=? WHERE file_id='legacy'",
            ('{"MusicBrainz": {"status": "success"}}',),
        )
        # A transient provider failure must stay on the normal retry path.
        conn.execute(
            "UPDATE tracks SET research_status='retryable_failure', research_attempts=1, "
            "research_incomplete=1, provider_calls_json=? WHERE file_id='retry'",
            ('{"GetSongBPM": {"status": "retryable_failure"}}',),
        )

    class _Provider:
        def can_request(self):
            return True

    policy = object.__new__(ProviderPolicy)
    policy.providers = {"getsongbpm": _Provider()}
    policy.provider = ""
    policy.required = {"getsongbpm"}
    policy.disabled = set()
    policy.fallback = set()
    policy.permits = lambda family: True
    condition = policy.enrichment_condition()
    selected = db.get_live_tracks_for_research(
        limit=10, enrichment_condition=condition, scope="source"
    )
    ids = {t.file_id for t in selected}
    assert "new" in ids, "a provider that was not configured at research time must get one recovery attempt"
    assert "legacy" in ids, "a terminal record with no provider audit entry must get one recovery attempt"
    assert "retry" in ids, "a transient provider failure must remain retryable"
    assert "done" not in ids, "completed provider work must not be repeated"


def test_progress_reconciles_the_exact_production_acoustic_counts(tmp_path):
    from musicvault.cli.progress_report import collect_progress

    db = Database(tmp_path / "lib.db")
    with db._get_connection() as conn:
        conn.executemany(
            "INSERT INTO tracks (file_id, name, is_live_source, quarantined) VALUES (?, ?, 1, 0)",
            [(f"t{i}", f"Track {i}.flac") for i in range(2295)],
        )
        rows = (
            [(f"c{i}", "completed", "2.2.0") for i in range(1066)]
            + [(f"o{i}", "completed", "2.0.7") for i in range(45)]
            + [(f"x{i}", "failed", "2.2.0") for i in range(43)]
        )
        conn.executemany(
            "INSERT INTO acoustic_analyses (file_id, status, analyzer_version) VALUES (?, ?, ?)",
            rows,
        )
    acoustic = collect_progress(
        db, Config(tmp_path), engine={"available": False, "engine_jobs": []}
    )["acoustic"]
    assert acoustic["current_analyzer"] == 1066
    assert acoustic["older_analyzer"] == 45
    assert acoustic["failed"] == 43
    assert acoustic["missing_evidence"] == 1141
    assert acoustic["library_total"] == 2295
    assert acoustic["analyses_total"] == 1154
    assert acoustic["categories_reconcile"] is True


def test_migration_keeps_an_accepted_old_key_usable_and_flags_reanalysis(tmp_path):
    from musicvault.core.key_recovery import evaluate_key_state

    path = tmp_path / "lib.db"
    db = Database(path)
    db.save_track(
        Track(
            file_id="oldkey",
            name="Artist - Old.flac",
            metadata=TrackMetadata(version="v1", artist="Artist", title="Old"),
        )
    )
    db.save_acoustic_analysis(
        {
            "file_id": "oldkey",
            "content_version": "v1",
            "status": "completed",
            "analyzer_version": "2.0.7",
            "bpm": 150,
            "bpm_confidence": "HIGH",
            "raw_key": "8A",
            "key": "8A",
            "key_confidence": "HIGH",
        }
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('oldkey', 'key', '8A', 'HIGH', 'VERIFIED', 'acoustic', '2026-01-01T00:00:00Z')"
        )
    _downgrade_to_v3(db)
    migrated = Database(path)
    assert migrated.get_schema_version() == 4
    with migrated._get_connection() as conn:
        analysis = dict(
            conn.execute("SELECT * FROM acoustic_analyses WHERE file_id='oldkey'").fetchone()
        )
        decision = dict(
            conn.execute(
                "SELECT value, state FROM field_decisions WHERE file_id='oldkey' AND field_name='key'"
            ).fetchone()
        )
    state = evaluate_key_state(
        {
            "file_id": "oldkey",
            "acoustic_key": analysis["key"],
            "acoustic_confidence": analysis["key_confidence"],
            "acoustic_status": analysis["status"],
            "analyzer_version": analysis["analyzer_version"],
        },
        [],
    )
    assert decision == {"value": "8A", "state": "VERIFIED"}
    assert state.accepted is True and state.current_key == "8A"
    assert state.acoustic_key_current is False
    assert state.key_reanalysis_eligible is True


def test_migrate_preview_cli_never_initializes_or_migrates(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import musicvault.__main__ as cli

    path = tmp_path / "lib.db"
    db = Database(path)
    _downgrade_to_v3(db)
    assert Database(path, initialize=False).get_schema_version() == 3
    monkeypatch.setattr(
        cli, "Config", lambda: SimpleNamespace(db_path=path, redact=lambda value: value)
    )
    assert cli.main(["migrate", "--preview"]) == 0
    assert Database(path, initialize=False).get_schema_version() == 3
    assert not list(tmp_path.glob("*.pre_v220_schema4_*"))
