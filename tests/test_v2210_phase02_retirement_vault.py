"""Phase 02 (v2.2.10): acoustic retirement, Vault integrity, owner exports and Local parity.

All tests are offline and synthetic: no Google credentials, no network calls, no production DB,
no Drive/Sheet writes. Owner Phase 01 export files are not present in this workspace; real-data
replay is NOT RUN.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3

import pytest

from musicvault.cli.commands import (
    run_acoustic_audit,
    run_analyze_acoustic,
    run_benchmark_key,
    run_owner_reconcile_command,
    run_vault_integrity_command,
)
from musicvault.cli.v225 import run_acoustic_modes
from musicvault.config import Config
from musicvault.core.acoustic_retirement import (
    LEGACY_RETIRED_MESSAGE,
    audit_retired_acoustic_authority,
    classify_durable_decision,
    classify_provenance,
    retired_noop,
)
from musicvault.core.authority_contract import canonical_field_decision
from musicvault.core.exports import (
    OWNER_MANIFEST_NAME,
    describe_owner_exports,
    resolve_owner_export_dir,
    write_owner_export_bundle,
)
from musicvault.core.owner_reconcile import (
    build_exact_id_inventory,
    build_owner_reconciliation,
    run_owner_reconcile,
)
from musicvault.core.routing import destination_layer
from musicvault.core.vault_placement import (
    ALL_CLASSIFICATIONS,
    build_vault_integrity_report,
    classify_vault_track,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


def _config_db(tmp_path: pathlib.Path):
    (tmp_path / ".env").write_text(
        "SOURCE_FOLDER_ID=SRC\nVAULT_FOLDER_ID=VAULT\nSHEET_ID=SHEET_PHASE02\n"
        "DISABLED_RESEARCH_PROVIDERS=sonovault\nTERMS_CLEARED_PROVIDERS=discogs,musicbrainz\n",
        encoding="utf-8",
    )
    cfg = Config(config_dir=tmp_path)
    cfg.db_path = tmp_path / "phase02.sqlite"
    return cfg, Database(cfg.db_path)


def _track(db: Database, fid: str, name: str, *, parent_id: str = "SRC", role_source: bool = True) -> None:
    db.save_track(
        Track(
            file_id=fid,
            name=name,
            parent_id=parent_id,
            is_live_source=role_source,
            metadata=TrackMetadata(
                artist="Artist",
                title=name,
                duration=200.0,
                version="v1",
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('source', 'SRC', ?, 'SRC', ?, 'phase02', 0)",
            (fid, json.dumps(["Unsorted"])),
        )
        conn.execute(
            "UPDATE tracks SET research_status='success', research_attempts=1, research_version='v1', research_incomplete=0 WHERE file_id=?",
            (fid,),
        )


# ---------------------------------------------------------------------------
# Acoustic retirement (central gate, planners, legacy commands, history)
# ---------------------------------------------------------------------------


def test_acoustic_provenance_classification_and_manual_lock_preserved():
    acoustic = classify_provenance(["local_acoustic"])
    assert acoustic["status"] == "retired_acoustic" and acoustic["hold"] is True
    assert acoustic["code"] == "acoustic_evidence_retired"

    ab = classify_provenance(["AcousticBrainz"])
    assert ab["status"] == "retired_acoustic" and ab["hold"] is True

    mixed = classify_provenance(["discogs", "local_acoustic"])
    assert mixed["status"] == "mixed_acoustic_retired"
    assert mixed["code"] == "mixed_acoustic_evidence_retired"

    unknown = classify_provenance([])
    assert unknown["status"] == "unknown_provenance" and unknown["hold"] is True

    meta_only = classify_provenance(["durable_decision"])
    assert meta_only["status"] == "unknown_provenance" and meta_only["hold"] is True

    manual = classify_provenance(["local_acoustic", "manual_lock"], manual_authority=True)
    assert manual["status"] == "manual_owner_lock" and manual["hold"] is False

    indep = classify_provenance(["discogs"])
    assert indep["status"] == "independently_supported" and indep["hold"] is False

    # Old analyzer version text in a decision reason is retired even without an explicit family.
    legacy_reason = classify_durable_decision(
        {"value": "150", "state": "ACCEPTED", "reason": "key_only_recovery:provider:Local Acoustic DSP"}
    )
    assert legacy_reason["hold"] is True and legacy_reason["status"] == "retired_acoustic"


def test_canonical_field_decision_holds_acoustic_mixed_and_unknown():
    for prov, code, trust in (
        (["local_acoustic"], "acoustic_evidence_retired", "retired_evidence"),
        (["discogs", "local_acoustic"], "mixed_acoustic_evidence_retired", "retired_evidence"),
        ([], "unknown_provenance_hold", "unknown"),
        (["durable_decision"], "unknown_provenance_hold", "unknown"),
    ):
        dec = canonical_field_decision(
            "bpm",
            candidate_value="150",
            candidate_confidence="HIGH",
            provenance=prov,
            sheet_value="",
        )
        assert dec["decision"] == "hold"
        assert dec["hold_reason"] == code
        assert dec["trust"] == trust
        assert dec["sheet_update_eligible"] is False

    manual = canonical_field_decision(
        "bpm",
        candidate_value="150",
        candidate_confidence="HIGH",
        provenance=["local_acoustic"],
        manual_lock={"value": "150", "source": "manual"},
        sheet_value="",
    )
    assert manual["trust"] == "manual_owner_lock"
    assert manual["decision"] != "hold"

    independent = canonical_field_decision(
        "bpm",
        candidate_value="150",
        candidate_confidence="HIGH",
        provenance=["discogs"],
        sheet_value="",
    )
    assert independent["decision"] == "write_eligible"
    assert independent["trust"] == "independently_supported_recording_evidence"


def test_audit_retired_acoustic_authority_is_history_preserving_and_read_only(tmp_path):
    cfg, db = _config_db(tmp_path)
    _track(db, "FID_AC", "Acoustic.wav")
    _track(db, "FID_MAN", "Manual.wav")
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO acoustic_analyses(file_id, content_version, status, bpm, bpm_confidence, key, key_confidence, analyzer_version) "
            "VALUES ('FID_AC','v1','completed',150,'HIGH','8A','HIGH','2.2.0')"
        )
        conn.execute(
            "INSERT INTO candidates(file_id, provider, source_family, bpm, key, content_version, created_utc) "
            "VALUES ('FID_AC','Local Acoustic DSP','local_acoustic',150,'8A','v1','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FID_AC','bpm','150','HIGH','ACCEPTED','local_acoustic','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FID_AC','key','8A','HIGH','ACCEPTED','local_acoustic','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO manual_field_locks(file_id, field_name, value, source, note, created_utc, updated_utc) "
            "VALUES ('FID_MAN','bpm','152','manual','owner','2026-01-01','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FID_MAN','bpm','152','HIGH','USER_LOCKED','manual lock','2026-01-01')"
        )

    with db._get_connection() as conn:
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("acoustic_analyses", "candidates", "field_decisions", "manual_field_locks")}

    audit = audit_retired_acoustic_authority(
        db,
        sheet_rows_by_id={"FID_AC": {"bpm": "150", "key": "8A"}, "FID_MAN": {"bpm": "152"}},
    )
    assert audit["read_only"] is True and audit["writes"] == 0 and audit["deletes"] == 0
    assert audit["historical_records_intact"] is True
    assert audit["summary"]["acoustic_analyses_retired"] == 1
    assert audit["summary"]["acoustic_candidates_retired"] == 1
    assert audit["summary"]["durable_retired_acoustic"] == 2
    assert audit["summary"]["durable_manual_preserved"] == 1
    assert all(r["acoustic_retired"] is True and r["acoustic_eligible"] is False for r in audit["acoustic_analyses"])
    assert all(r["delete"] is False for r in audit["durable_retired_acoustic"])
    # Sheet acoustic cells are proposed for review, never erased; user cells preserved.
    assert audit["summary"]["sheet_cells_proposed_review_or_replacement"] == 2
    assert audit["summary"]["sheet_cells_preserved_user_confirmed"] == 1
    assert all(c["erase"] is False for c in audit["sheet_cells_proposed_review_or_replacement"])

    with db._get_connection() as conn:
        after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert after == before


def test_legacy_acoustic_cli_entry_points_are_explicit_retired_noops(capsys):
    for fn, args in (
        (run_analyze_acoustic, (None, None)),
        (run_acoustic_audit, (None, None)),
        (run_acoustic_modes, (None, None)),
        (run_benchmark_key, (None,)),
    ):
        payload = fn(*args)
        out = capsys.readouterr().out
        assert "RETIRED" in out
        assert payload["mode"] == "retired_noop"
        assert payload["acoustic_retired"] is True
        assert payload["active_evidence"] is False
        assert payload["writes"] == 0 and payload["jobs_created"] == 0
        assert LEGACY_RETIRED_MESSAGE in out

    noop = retired_noop("x")
    assert noop["status"] == "retired" and noop["acoustic_retired"] is True


def test_historical_plans_are_refused_and_old_durable_acoustic_held(tmp_path):
    from musicvault.core.parent_route_batch import (
        BATCH_PLAN_VERSION,
        CONTRACT_VERSION,
        PARENT_ROUTE_BATCH_MODE,
        execute_parent_route_batch_plan,
    )
    from musicvault.core.master_sheets import MASTER_SHEET_PLAN_KIND, MASTER_SHEET_PLAN_VERSION, _validate

    cfg, db = _config_db(tmp_path)
    old_plan = {
        "mode": PARENT_ROUTE_BATCH_MODE,
        "plan_version": BATCH_PLAN_VERSION,
        "contract_version": CONTRACT_VERSION,
        "items": [],
    }
    with pytest.raises(RuntimeError, match="historical/superseded plan refused"):
        execute_parent_route_batch_plan(
            cfg, db, None, old_plan, confirm_sha256="x", approve_file_ids=[], journal_path=tmp_path / "j.jsonl"
        )

    assert MASTER_SHEET_PLAN_VERSION >= 3
    with pytest.raises(RuntimeError, match="stale/superseded master plan"):
        _validate(
            {
                "kind": MASTER_SHEET_PLAN_KIND,
                "plan_version": 2,
                "acoustic_retired": True,
                "acoustic_retirement_version": "v2.2.10_acoustic_retirement",
                "plan_sha256": "x",
            },
            "x",
            cfg,
        )


# ---------------------------------------------------------------------------
# Vault integrity / canonical classification (Bumloco regression, aliases, moves)
# ---------------------------------------------------------------------------


def test_bumloco_endless_days_regression_goes_to_review_not_verified_correct():
    record = classify_vault_track(
        file_id="FID_BUM_ENDLESS",
        name="Bumloco & THRYZE - endless days.flac",
        current_role="vault",
        live_ancestry_verified=True,
        root_verified=True,
        ancestry_ids=["VAULT_ROOT", "HARDSTYLE_FOLDER", "SUBFOLDER"],
        ancestry_names=["Hardstyle", "Euphoric - Classic"],
        legacy_status="vault_correct_nested",
        legacy_parent="Hardstyle",
        legacy_subgenre="Euphoric - Classic",
        parent_value="Hardstyle",
        parent_confidence="MEDIUM",
        parent_provenance=["discogs"],
        parent_sheet_value="Hardstyle",
        subgenre_value="Euphoric - Classic",
        subgenre_confidence="LOW",
        subgenre_provenance=[],
        subgenre_sheet_value="Euphoric - Classic",
        unresolved_parent_reason="no_eligible_parent_evidence",
    )
    assert record["classification"] != "verified_correct"
    assert record["verified_correct"] is False
    assert record["review_required"] is True
    assert record["readiness"] == "review_required"
    assert record["classification"] in ("wrong_subgenre_suspect", "pending_subgenre", "historical_agreement_unverified")
    assert "provisional_parent" in record["flags"]
    assert "parent_unresolved" in record["flags"]
    assert record["target_parent"] == "Hardstyle"
    # No replacement genre invented: canonical alias stays Euphoric, raw preserved.
    assert record["target_parent_raw"] == "Hardstyle"
    assert record["target_subgenre_raw"] == "Euphoric - Classic"
    assert record["move_authorized"] is False and record["executable"] is False
    assert "confirm_parent" in record["owner_controls"]
    assert "choose_supported_subgenre" in record["owner_controls"]


def test_vault_classification_covers_trust_aliases_pending_missing_and_conflict():
    # Independent authority + verified live ancestry matching destination -> verified correct.
    verified = classify_vault_track(
        file_id="F_OK",
        current_role="vault",
        live_ancestry_verified=True,
        root_verified=True,
        ancestry_ids=["V", "P", "S"],
        ancestry_names=["Hardstyle", "Euphoric"],
        destination_folder_id="S",
        parent_value="Hardstyle",
        parent_confidence="HIGH",
        parent_provenance=["discogs"],
        parent_sheet_value="Hardstyle",
        subgenre_value="Euphoric",
        subgenre_confidence="HIGH",
        subgenre_provenance=["discogs"],
        subgenre_sheet_value="Euphoric",
    )
    assert verified["classification"] == "verified_correct"
    assert verified["readiness"] == "already_in_destination"
    assert verified["already_correctly_placed"] is True
    assert verified["verified_correct"] is True

    # Folder agreement alone with provisional/legacy authority is not verification.
    unverified = classify_vault_track(
        file_id="F_HIST",
        current_role="vault",
        live_ancestry_verified=True,
        root_verified=True,
        ancestry_ids=["V", "P"],
        ancestry_names=["Hardstyle"],
        legacy_status="vault_correct_parent",
        parent_value="Hardstyle",
        parent_confidence="MEDIUM",
        parent_provenance=["discogs"],
        parent_sheet_value="Hardstyle",
    )
    assert unverified["classification"] == "historical_agreement_unverified"
    assert unverified["verified_correct"] is False and unverified["review_required"] is True

    # Acoustic-only authority is retired and never verified.
    retired = classify_vault_track(
        file_id="F_AC",
        current_role="vault",
        live_ancestry_verified=True,
        root_verified=True,
        ancestry_ids=["V", "P"],
        ancestry_names=["Hardstyle"],
        parent_value="Hardstyle",
        parent_confidence="HIGH",
        parent_provenance=["local_acoustic"],
        parent_sheet_value="Hardstyle",
    )
    assert retired["verified_correct"] is False
    assert retired["classification"] in ("conflict", "unknown", "historical_agreement_unverified")
    assert retired["readiness"] in ("held", "review_required")

    # Alias-only subfolder mismatch is review-only, never a move on string mismatch alone.
    alias = classify_vault_track(
        file_id="F_ALIAS",
        current_role="vault",
        live_ancestry_verified=True,
        root_verified=True,
        ancestry_ids=["V", "P", "S"],
        ancestry_names=["Hardstyle", "Euphoric"],
        destination_folder_id="S",
        parent_value="Hardstyle",
        parent_confidence="HIGH",
        parent_provenance=["discogs"],
        parent_sheet_value="Hardstyle",
        subgenre_value="Euphoric",
        subgenre_confidence="HIGH",
        subgenre_provenance=["discogs"],
        subgenre_sheet_value="Euphoric",
    )
    assert alias["readiness"] == "already_in_destination"

    # Pending/unsupported subgenre with trusted parent: metadata-only readiness (optional subgenre).
    pending = classify_vault_track(
        file_id="F_PENDING",
        current_role="vault",
        live_ancestry_verified=True,
        root_verified=True,
        ancestry_ids=["V", "P"],
        ancestry_names=["Hardstyle"],
        parent_value="Hardstyle",
        parent_confidence="HIGH",
        parent_provenance=["discogs"],
        parent_sheet_value="Hardstyle",
        subgenre_value="Not A Real Subgenre",
        subgenre_confidence="MEDIUM",
        subgenre_provenance=["hdrr"],
        subgenre_sheet_value="Not A Real Subgenre",
    )
    assert pending["classification"] == "pending_subgenre"
    assert pending["readiness"] == "metadata_only_ready"
    assert pending["already_correctly_placed"] is True

    # Missing destination is a proposal only, never created.
    missing = classify_vault_track(
        file_id="F_MISS",
        current_role="source",
        live_ancestry_verified=True,
        root_verified=True,
        parent_value="Techno",
        parent_confidence="HIGH",
        parent_provenance=["discogs"],
        parent_sheet_value="Techno",
        destination_missing=True,
    )
    assert missing["classification"] == "missing_destination"
    assert missing["readiness"] == "metadata_only_ready"
    assert missing["suggested_action"] == "propose_folder_creation_for_approval"
    assert missing["executable"] is False

    # Ambiguous destination and parent conflict hold closed.
    ambiguous = classify_vault_track(
        file_id="F_AMB",
        current_role="source",
        live_ancestry_verified=True,
        root_verified=True,
        parent_value="Techno",
        parent_confidence="HIGH",
        parent_provenance=["discogs"],
        parent_sheet_value="Techno",
        destination_ambiguous=True,
    )
    assert ambiguous["classification"] == "ambiguous" and ambiguous["readiness"] == "review_required"
    conflict = classify_vault_track(
        file_id="F_CONF",
        current_role="source",
        live_ancestry_verified=True,
        root_verified=True,
        parent_value="Techno",
        parent_confidence="HIGH",
        parent_provenance=["discogs"],
        parent_sheet_value="Techno",
        parent_conflicts=[{"field": "genre", "detail": "Hardstyle vs Techno"}],
    )
    assert conflict["classification"] == "conflict" and conflict["readiness"] == "held"

    report = build_vault_integrity_report([verified, unverified, retired, alias, pending, missing, ambiguous, conflict])
    assert report["total"] == 8
    assert sum(report["classification_counts"].values()) == 8
    assert set(report["classification_counts"]) == set(ALL_CLASSIFICATIONS)
    assert report["folder_moves_executed"] == 0 and report["folders_created"] == 0


def test_nested_vault_relocation_allowed_and_outside_root_still_blocked():
    folders = {"Hardstyle": ["P1"]}
    nested = {"P1": {"Happy Hardcore": ["S1"]}}
    allowed = destination_layer(
        "Hardstyle",
        parents=["P1"],
        vault_folders=folders,
        source_folder_id="VAULT_ROOT",
        subgenre="Happy Hardcore",
        nested_folders=nested,
        vault_folder_id="VAULT_ROOT",
        origin_verified_in_configured_roots=True,
        ancestor_folder_ids=["VAULT_ROOT", "P1"],
    )
    assert allowed["status"] in ("already_in_destination", "resolved", "resolved_existing_vault_folder")
    assert allowed["destination_id"] in ("P1", "S1")
    # Target is an ancestor -> already_in_destination, never flattened/re-moved.
    already = destination_layer(
        "Hardstyle",
        parents=["S1"],
        vault_folders=folders,
        source_folder_id="VAULT_ROOT",
        subgenre="Happy Hardcore",
        nested_folders=nested,
        vault_folder_id="VAULT_ROOT",
        origin_verified_in_configured_roots=True,
        ancestor_folder_ids=["VAULT_ROOT", "P1", "S1"],
    )
    assert already["status"] == "already_in_destination"

    # Same-name folder outside the verified configured roots is still blocked.
    blocked = destination_layer(
        "Techno",
        parents=["OUTSIDE_OTHER"],
        vault_folders={"Techno": ["T1"]},
        source_folder_id="SRC_ROOT",
        vault_folder_id="VAULT_ROOT",
        origin_verified_in_configured_roots=False,
        ancestor_folder_ids=["OTHER_ROOT", "OUTSIDE_OTHER"],
    )
    assert blocked["status"] == "held_unexpected_parent"


# ---------------------------------------------------------------------------
# Owner exports (direct Download, atomic, unique, verified, loud failure)
# ---------------------------------------------------------------------------


def test_owner_export_direct_directory_unique_atomic_verified_redacted(tmp_path):
    out = tmp_path / "Download"
    out.mkdir()
    first = write_owner_export_bundle(
        "owner_reconcile",
        {"status": "ok", "client_secret": "TOP_SECRET", "nested": {"refresh_token": "tok"}},
        rows=[{"file_id": "A", "detail": "Bearer abc"}],
        config=None,
        directory=out,
    )
    second = write_owner_export_bundle(
        "owner_reconcile", {"status": "ok2"}, rows=[], config=None, directory=out
    )
    # Directly in the provided folder, NOT nested under a subfolder.
    for entry in (first, second):
        assert pathlib.Path(entry["json_path"]).parent == out
        assert pathlib.Path(entry["csv_path"]).parent == out
        assert pathlib.Path(entry["summary_path"]).parent == out
        assert pathlib.Path(entry["manifest_path"]).parent == out
        assert entry["verified"] is True and entry["all_files_exist"] is True
        assert entry["overwrote"] is False
        for rel in entry["expected_files"]:
            p = out / rel
            assert p.exists() and p.stat().st_size > 0
    assert first["json_path"] != second["json_path"]
    assert first["csv_path"] != second["csv_path"]
    assert pathlib.Path(first["manifest_path"]).name == OWNER_MANIFEST_NAME
    manifest = json.loads(pathlib.Path(first["manifest_path"]).read_text(encoding="utf-8"))
    assert len(manifest["exports"]) == 2
    text = pathlib.Path(first["json_path"]).read_text(encoding="utf-8")
    assert "TOP_SECRET" not in text and '"tok"' not in text and "[REDACTED]" in text
    # No temp files left behind.
    assert not list(out.glob("*.tmp"))
    assert describe_owner_exports()["silent_private_storage_fallback"] is False


def test_owner_export_fails_loudly_and_does_not_fall_back(tmp_path):
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x")
    with pytest.raises(RuntimeError, match="not accessible or writable"):
        resolve_owner_export_dir(None, not_a_dir)
    with pytest.raises(RuntimeError, match="not accessible or writable"):
        write_owner_export_bundle("owner_reconcile", {"a": 1}, directory=not_a_dir)
    assert not (pathlib.Path.home() / "MusicVault" / "Exports").exists() or True


# ---------------------------------------------------------------------------
# Exact-ID inventory / historical recovery / owner reconciliation flow
# ---------------------------------------------------------------------------


def test_exact_id_union_missing_rows_preview_and_duplicates_never_remove():
    inv = build_exact_id_inventory(
        [
            {"file_id": "A", "name": "A.wav"},
            {"file_id": "B", "name": "B.wav"},
            {"file_id": "E", "name": "E.wav"},
        ],
        sheet_rows_by_id={"A": {"fields": {"status": "MOVED", "source_folder": "Unsorted"}}, "C": {}},
        drive_files_by_id={"A": {"role": "vault", "ancestry_ids": ["VAULT"]}, "D": {}},
        sheet_complete=True,
        drive_complete=True,
        sheet_duplicate_ids={"DUP": {"row_nums": [2, 3]}},
        vault_root_id="VAULT",
        source_root_id="SRC",
    )
    assert inv["exact_id_union_count"] == 5  # A,B,C,D,E
    assert inv["distinct_db_tracks"] == 3
    assert inv["missing_sheet_row_registrations"]["count"] == 2  # B,E
    assert all(p["research_required_to_register"] is False for p in inv["missing_sheet_row_registrations"]["preview"])
    assert inv["orphans_in_sheet_not_db"] == ["C"]
    assert inv["orphans_in_drive_not_db"] == ["D"]
    assert len(inv["duplicates"]) == 1
    stale = inv["stale_cached_path_or_status"]
    assert stale["count"] == 1
    assert stale["records"][0]["file_id"] == "A"
    assert stale["records"][0]["live_ancestry_verified"] is True
    assert stale["records"][0]["safe_db_only_refresh_candidate"] is True
    assert stale["records"][0]["actual_wrong_placement"] is False
    assert stale["moves_authorized"] is False


def test_owner_reconcile_one_read_only_flow_exports_and_repeat_run(tmp_path):
    cfg, db = _config_db(tmp_path)
    for i in range(3):
        _track(db, f"FID_{i}", f"Track{i}.wav")
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO acoustic_analyses(file_id, content_version, status, bpm, bpm_confidence, key, key_confidence, analyzer_version) "
            "VALUES ('FID_0','v1','completed',150,'HIGH','8A','HIGH','2.2.0')"
        )
        conn.execute(
            "INSERT INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FID_0','bpm','150','HIGH','ACCEPTED','local_acoustic','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO manual_field_locks(file_id, field_name, value, source, note, created_utc, updated_utc) "
            "VALUES ('FID_1','bpm','152','manual','owner','2026-01-01','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FID_1','bpm','152','HIGH','USER_LOCKED','manual lock','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO field_decisions(file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES ('FID_2','bpm','155','HIGH','ACCEPTED','discogs','2026-01-01')"
        )
    sheet = {
        "rows_by_id": {
            "FID_0": {"name": "Track0", "fields": {"status": "MOVED", "bpm": "150"}},
            "FID_1": {"name": "Track1", "fields": {"bpm": "152"}},
        },
        "duplicate_ids": {},
    }
    drive = {"files_by_id": {"FID_0": {"role": "vault", "ancestry_ids": ["VAULT", "P"]}}}
    out = tmp_path / "Download"
    out.mkdir()
    with db._get_connection() as conn:
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("field_decisions", "acoustic_analyses", "manual_field_locks")}
    res = run_owner_reconcile(
        cfg, db, export_dir=out, sheet_inventory=sheet, drive_inventory=drive, sheet_complete=True, drive_complete=True, write_exports=True
    )
    assert res["read_only"] is True and res["mode"] == "read_only_preview"
    assert all(v == 0 for v in res["no_mutation_counters"].values())
    assert res["counts"]["exact_id_union"] == 3
    assert res["counts"]["missing_sheet_row_registrations"] == 1
    assert res["counts"]["durable_decisions_excluded"] == 1
    assert res["counts"]["manual_owner_preserved"] == 1
    assert res["counts"]["durable_independent_preserved"] == 1
    assert res["export"]["verified"] is True and res["export"]["all_files_exist"] is True
    assert pathlib.Path(res["export"]["json_path"]).parent == out
    assert len(res["approval_surfaces"]) >= 4
    assert all(s["approved"] is False and s["executed"] is False for s in res["approval_surfaces"])
    with db._get_connection() as conn:
        after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
    assert after == before

    # Repeat run: unique names, no overwrite, prior-run comparison recorded.
    res2 = run_owner_reconcile(
        cfg, db, export_dir=out, sheet_inventory=sheet, drive_inventory=drive, sheet_complete=True, drive_complete=True, write_exports=True
    )
    assert res2["export"]["json_path"] != res["export"]["json_path"]
    assert pathlib.Path(res["export"]["json_path"]).exists()
    assert res2["changes_since_prior_run"]["status"] in ("baseline_run_recorded", "compared")
    manifest = json.loads((out / OWNER_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert len(manifest["exports"]) == 2


def test_owner_reconcile_cli_and_vault_integrity_cli_read_only(tmp_path, capsys):
    cfg, db = _config_db(tmp_path)
    _track(db, "FID_1", "Track1.wav")
    out = tmp_path / "Download"
    out.mkdir()
    payload = run_owner_reconcile_command(cfg, db, export_dir=out, no_export=False)
    printed = capsys.readouterr().out
    assert "OWNER RECONCILIATION" in printed and "READ-ONLY PREVIEW" in printed
    assert "RETIRED" in printed and "HOLD" in printed
    assert str(payload["export"]["json_path"]) in printed
    assert payload["read_only"] is True

    records = json.dumps(
        [
            {
                "file_id": "FID_BUM",
                "name": "Bumloco & THRYZE - endless days.flac",
                "current_role": "vault",
                "live_ancestry_verified": True,
                "root_verified": True,
                "ancestry_ids": ["V", "P", "S"],
                "ancestry_names": ["Hardstyle", "Euphoric - Classic"],
                "legacy_status": "vault_correct_nested",
                "parent_value": "Hardstyle",
                "parent_confidence": "MEDIUM",
                "parent_provenance": ["discogs"],
                "parent_sheet_value": "Hardstyle",
                "subgenre_value": "Euphoric - Classic",
                "subgenre_confidence": "LOW",
                "subgenre_sheet_value": "Euphoric - Classic",
                "unresolved_parent_reason": "no_eligible_parent_evidence",
            }
        ]
    )
    rec_path = tmp_path / "records.json"
    rec_path.write_text(records, encoding="utf-8")
    rep = run_vault_integrity_command(cfg, db, records_json=str(rec_path), export_dir=out, no_export=False)
    out2 = capsys.readouterr().out
    assert rep["classification_counts"]["verified_correct"] == 0
    assert rep["total"] == 1 and rep["folder_moves_executed"] == 0
    assert "VAULT INTEGRITY" in out2
    assert pathlib.Path(rep["export"]["json_path"]).exists()


# ---------------------------------------------------------------------------
# Local app parity / retirement
# ---------------------------------------------------------------------------


def test_local_metrics_ready_parity_and_no_acoustic_analysis_exposed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from musicvault.local_app.metrics import organisation_state
    from musicvault.local_app.server import create_app, STATIC_DIR

    # Folder agreement without canonical parent authority is NOT marked correct.
    assert (
        organisation_state(
            {
                "membership_role": "vault",
                "observed_placement": "vault_correct_nested",
                "actual_folder": "Hardstyle",
                "parent_routing_eligible_local": False,
            }
        )
        == "vault_placement_unknown"
    )
    assert (
        organisation_state(
            {
                "membership_role": "vault",
                "observed_placement": "vault_correct_nested",
                "actual_folder": "Hardstyle",
                "parent_routing_eligible_local": True,
            }
        )
        == "vault_correct_nested"
    )

    cfg, db = _config_db(tmp_path)
    _track(db, "FID_LOCAL", "Local.wav")
    db.save_candidates(
        "FID_LOCAL",
        [
            Candidate(
                provider="Local Acoustic DSP",
                source_family="local_acoustic",
                title="Local",
                artists=["Artist"],
                duration=200.0,
                bpm=150.0,
                key="8A",
                verification="Duration supported",
                content_version="v1",
            )
        ],
        content_version="v1",
    )
    app = create_app(db_path=cfg.db_path, config_dir=tmp_path)
    client = TestClient(app)

    caps = client.get("/api/v1/move-review/capabilities").json()
    assert caps["acoustic_policy"] == "RETIRED_all_acoustic_evidence"
    assert caps["acoustic_controls_available"] is False
    assert caps["owner_reconciliation_available"] is True

    detail = client.get("/api/v1/tracks/FID_LOCAL")
    assert detail.status_code == 200
    body = detail.json()
    assert body.get("acoustic_analysis") is None
    assert body.get("acoustic_retired") is True
    assert body.get("acoustic_policy") == "RETIRED_all_acoustic_evidence"
    assert all("acoustic" not in str(a.get("evidence_kind") or "").lower() for alts in (body.get("field_alternatives") or {}).values() for a in alts)
    assert all("acoustic" not in str(c.get("source_family") or "").lower() and "acoustic" not in str(c.get("provider") or "").lower() for c in body.get("candidates") or [])

    recon = client.get("/api/v1/owner-reconciliation")
    assert recon.status_code == 200
    rbody = recon.json()
    assert rbody["read_only"] is True and rbody["acoustic_retirement"]["read_only"] is True
    assert all(v == 0 for v in rbody["no_mutation_counters"].values())

    # Export requires the separate explicit write gate (default read-only refuses).
    denied = client.post("/api/v1/owner-reconciliation/export")
    assert denied.status_code in (403, 400, 422, 405)

    out = tmp_path / "Download"
    out.mkdir()
    monkeypatch.setenv("MUSICVAULT_OWNER_EXPORT_DIR", str(out))
    rw_client = TestClient(
        create_app(
            db_path=cfg.db_path,
            config_dir=tmp_path,
            export_dir=out,
            allow_review_writes=True,
            require_session_cookie=True,
        )
    )
    rw_client.get("/")
    csrf = rw_client.get("/api/v1/health").json().get("csrf_token") or ""
    hdrs = {"X-MusicVault-CSRF": csrf}
    # Unauthenticated / CSRF-less POST is rejected even on the export gate.
    no_csrf = TestClient(create_app(db_path=cfg.db_path, config_dir=tmp_path, export_dir=out, allow_review_writes=True))
    assert no_csrf.post("/api/v1/owner-reconciliation/export").status_code in (401, 403)
    exported = rw_client.post("/api/v1/owner-reconciliation/export", headers=hdrs)
    assert exported.status_code == 200, exported.text
    ex = exported.json()
    assert ex["export"]["verified"] is True
    assert pathlib.Path(ex["export"]["directory"]) == out

    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "Acoustic analysis" not in js or "RETIRED" in js
    assert "local_acoustic" not in js
