"""v2.2.2 metadata reconciliation: every stage difference is attributable, never promoted."""
from __future__ import annotations

from musicvault.__main__ import build_parser
from musicvault.config import Config
from musicvault.core.metadata_reconciliation import build_metadata_reconciliation
from musicvault.db import Database
from musicvault.models import Track, TrackMetadata


def _track(db: Database, fid: str, role: str = "source", root_id: str = "") -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=f"{fid}.flac",
            is_live_source=role == "source",
            metadata=TrackMetadata(version="v1", artist="Artist", title=fid),
        )
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership "
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?, ?, ?, '', '[]', 1, 0)",
            (role, root_id or f"root_{role}", fid),
        )


def test_reconciliation_covers_both_roots_and_attributes_every_field(tmp_path):
    db = Database(tmp_path / "lib.db")
    _track(db, "S1", "source")
    _track(db, "V1", "destination")
    report = build_metadata_reconciliation(db, Config(tmp_path), scope="all")

    assert report["read_only"] is True
    assert report["network_requests"] == 0 and report["db_mutations"] == 0
    assert report["records_evaluated"] == 2
    for name in ("genre", "subgenre", "bpm", "key"):
        item = report["fields"][name]
        assert item["total"] == 2
        assert (
            item["accepted_resolved"]
            + item["retained_user_lock"]
            + item["provisional"]
            + item["conflicting"]
            + item["retained_unverified"]
            + item["missing"]
            + item["unreadable_reason"]
        ) == 2
        assert item["write_ready"] <= item["accepted_resolved"]
    assert sum(report["key_reconciliation"]["cross_tab"].values()) == 2
    # A difference is explained, never resolved by promoting weak evidence.
    assert report["key_reconciliation"]["explanations"]
    assert report["classification"]["nested_routing_supported"] is True


def test_reconciliation_reports_locked_values_without_counting_them_writable(tmp_path):
    db = Database(tmp_path / "lib.db")
    config = Config(tmp_path)
    _track(db, "V1", "destination", root_id=config.vault_folder_id)
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO field_decisions "
            "(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('V1', 'genre', 'Hardcore', 'USER', 'USER_LOCKED', 'operator', '2026-01-01')"
        )
    report = build_metadata_reconciliation(db, config, scope="all")
    genre = report["fields"]["genre"]
    assert genre["retained_user_lock"] == 1
    assert genre["write_ready"] == 0
    assert report["write_vs_review"]["writable_metadata_fields"]["genre"]["excluded_locked"] == 1


def test_cli_exposes_operator_and_reconciliation_workflows():
    parser = build_parser()
    commands = parser._subparsers._group_actions[0].choices
    assert "manual-subgenre-confirm" in commands
    assert "metadata-report" in commands
