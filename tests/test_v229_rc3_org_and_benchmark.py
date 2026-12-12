"""MusicVault v2.2.9 RC3 tests — Priority C (Organisation Bottlenecks) & Benchmark Harness / Ori Adapter.

Covers:
- Real live network read telemetry vs offline 0 reads & 0 mutations
- Real live progress processed counts during legacy-audit
- Vault folder ambiguity audit (Hardstyle, Hardcore, Country, Drum & Bass, Techno), deterministic
  root-child resolution, explicit user-approved parent_folder_id_map, no flattening nested subgenres,
  create-on-execute preview with exact path/parent/collision checks
- Exact-ID reconciliation of standard library-audit vs legacy-audit vs guarded executor (assess_route)
- Zero AI dependency in Priority C modules
- Local deterministic JSON/CSV benchmark harness, reference blinding verification, owner provisional
  control fixtures (Coone - Dum, Act of Rage - Living Fast, Saving Light Hixxy Remix, Loud Radio Edit),
  and optional blinded Ori Eval JSONL export adapter (zero install, zero spend)
"""
from __future__ import annotations

import ast
import json
import pathlib
from typing import Any, Dict, List, Sequence, Tuple

import pytest

from musicvault import __main__ as cli_main
from musicvault.config import Config
from musicvault.core.ai_benchmark import (
    PROVISIONAL_OWNER_CONTROLS,
    assert_reference_labels_blinded,
    export_benchmark_report,
    export_ori_eval_dataset,
    score_ai_benchmark,
)
from musicvault.core.ai_key_evidence import (
    VERDICT_ABSTAINED,
    VERDICT_CONFLICT_FLAGGED,
    VERDICT_REJECTED_VALIDATION,
    VERDICT_SUPPORTED_EXISTING_REVIEW,
    VERDICT_SUPPORTED_NEW_INDEPENDENT,
)
from musicvault.core.audit_reconcile import (
    audit_vault_folder_ambiguity,
    reconcile_standard_and_legacy_audits,
)
from musicvault.core.legacy_folder_integrity import (
    PLACE_MISSING_VERIFIED_DEST,
    PLACE_SOURCE_PENDING,
    PLACE_VAULT_CORRECT_NESTED,
    audit_folder_integrity,
)
from musicvault.core.legacy_workflow import execute_legacy_audit_workflow
from musicvault.core.live_progress import operation as progress_op
from musicvault.core.routing import destination_layer
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class _FakeDrive:
    def __init__(self, tree_folders: Dict[str, Dict[str, List[str]]], tree_audio: Dict[str, List[Dict[str, Any]]]) -> None:
        self._folders = tree_folders
        self._audio = tree_audio

    def list_audio_children(self, folder_id: str):
        return list(self._audio.get(folder_id, [])), {"shortcuts": 0}

    def get_children_folders(self, folder_id: str):
        return dict(self._folders.get(folder_id, {}))


def _make_env(tmp_path: pathlib.Path) -> Tuple[Config, Database]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(config_dir=cfg_dir)
    cfg.set("DRY_RUN", "True")
    cfg.set("ALLOW_PROVISIONAL_MOVES", "False")
    cfg.set("SOURCE_FOLDER_ID", "SRC_ROOT_RC3_01")
    cfg.set("VAULT_FOLDER_ID", "VLT_ROOT_RC3_01")
    cfg.set("SHEET_ID", "SHEET_RC3_ORG_01")
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,hdrr")
    db = Database(cfg.db_path)
    return cfg, db


def _seed_track(
    db: Database,
    *,
    file_id: str,
    artist: str,
    title: str,
    role: str,
    parent_id: str,
    path_json: str,
    genre: str = "",
    isrc: str = "",
    candidates: Sequence[Candidate] = (),
) -> Track:
    t = Track(
        file_id=file_id,
        name=f"{artist} - {title}.mp3",
        size=9_000_000,
        md5=f"md5_{file_id}",
        modified_time="2026-12-12T00:00:00Z",
        parent_id=parent_id,
        observed_parent_id=parent_id,
        metadata=TrackMetadata(
            version="v1",
            artist=artist,
            title=title,
            duration=210.0,
            isrc=isrc,
            embedded_genre=genre or None,
        ),
        is_live_source=(role == "source"),
    )
    db.save_track(t)
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?, ?, ?, ?, ?, 'scan_rc3', 0)",
            (
                "destination" if role == "vault" else "source",
                "VLT_ROOT_RC3_01" if role == "vault" else "SRC_ROOT_RC3_01",
                file_id,
                parent_id,
                path_json,
            ),
        )
        conn.execute(
            "UPDATE tracks SET research_status='success', research_attempts=1, research_incomplete=0, research_version='v1' WHERE file_id=?",
            (file_id,),
        )
        conn.commit()
    if candidates:
        for c in candidates:
            c.content_version = "v1"
        db.save_candidates(file_id, list(candidates), content_version="v1")
    return t


# ---------------------------------------------------------------------------
# Priority C.1: Real live network telemetry & live progress counts
# ---------------------------------------------------------------------------

def test_legacy_audit_live_network_telemetry_and_real_progress_counts(tmp_path: pathlib.Path) -> None:
    """Offline legacy-audit reports 0 network reads; live Drive walk reports real read count > 0 and advances progress."""
    cfg, db = _make_env(tmp_path)
    _seed_track(
        db,
        file_id="FILE_ORG_SRC_0001",
        artist="Headhunterz",
        title="Dragonborn",
        role="source",
        parent_id="SRC_ROOT_RC3_01",
        path_json="[]",
    )
    _seed_track(
        db,
        file_id="FILE_ORG_VLT_0002",
        artist="Coone",
        title="Dum",
        role="vault",
        parent_id="VLT_SUB_RAW_01",
        path_json='["Hardstyle", "Rawstyle"]',
    )

    # Offline: 0 network reads, real progress = 2 processed
    with progress_op(config=cfg, label="legacy_offline", enabled=False) as prog_off:
        res_off = execute_legacy_audit_workflow(db, cfg, export=False)
    assert res_off["manifest"]["network_requests"] == 0
    assert res_off["manifest"]["mutation_requests"] == 0
    assert res_off["manifest"]["db_mutations"] == 0
    assert prog_off.processed == 2

    # Live Drive read-only walk: network_requests > 0, mutation_requests == 0!
    fake_drive = _FakeDrive(
        tree_folders={
            "SRC_ROOT_RC3_01": {},
            "VLT_ROOT_RC3_01": {"Hardstyle": ["VLT_HS_01"]},
            "VLT_HS_01": {"Rawstyle": ["VLT_SUB_RAW_01"]},
            "VLT_SUB_RAW_01": {},
        },
        tree_audio={
            "SRC_ROOT_RC3_01": [{"id": "FILE_ORG_SRC_0001", "name": "Headhunterz - Dragonborn.mp3", "parents": ["SRC_ROOT_RC3_01"]}],
            "VLT_SUB_RAW_01": [{"id": "FILE_ORG_VLT_0002", "name": "Coone - Dum.mp3", "parents": ["VLT_SUB_RAW_01"]}],
        },
    )
    res_live = execute_legacy_audit_workflow(db, cfg, drive_reader=fake_drive, export=False)
    assert res_live["manifest"]["network_requests"] > 0
    assert res_live["manifest"]["network_telemetry"]["drive_read_calls"] == res_live["manifest"]["network_requests"]
    assert res_live["manifest"]["mutation_requests"] == 0
    assert res_live["manifest"]["research_network_requests"] == 0
    assert res_live["manifest"]["db_mutations"] == 0


# ---------------------------------------------------------------------------
# Priority C.2: Vault folder ambiguity audit, canonical root-child & user map
# ---------------------------------------------------------------------------

def test_vault_folder_ambiguity_root_child_user_map_and_create_preview() -> None:
    """Audits Hardstyle, Hardcore, Country, Drum & Bass, Techno within Vault only; no arbitrary tie-break;
    ignores nested same-name shadow; honors verified user-approved map; previews missing folder with collision checks."""
    live_drive_inv = {
        "measured": True,
        "listing_complete": True,
        "folders_by_root": {
            "vault": {
                "VLT_ROOT_RC3_01": {
                    "folder_id": "VLT_ROOT_RC3_01",
                    "ancestry_ids": ["VLT_ROOT_RC3_01"],
                    "ancestry_names": [],
                    "listing_complete": True,
                    "children": [
                        {"id": "VLT_HS_A", "name": "Hardstyle"},
                        {"id": "VLT_HS_B", "name": "Hardstyle "},  # Genuine direct-child ambiguity!
                        {"id": "VLT_HC_01", "name": "Hardcore"},
                        {"id": "VLT_DNB_1", "name": "Drum & Bass"},
                        {"id": "VLT_DNB_2", "name": "DnB"},  # Genuine alias direct-child ambiguity!
                        {"id": "VLT_TECH_01", "name": "Techno"},
                        # Country intentionally absent -> verified_missing!
                    ],
                },
                "VLT_HC_01": {
                    "folder_id": "VLT_HC_01",
                    "ancestry_ids": ["VLT_ROOT_RC3_01", "VLT_HC_01"],
                    "ancestry_names": ["Hardcore"],
                    "listing_complete": True,
                    "children": [
                        {"id": "VLT_NESTED_TECH_SHADOW", "name": "Techno"},  # Nested same-name shadow!
                    ],
                },
            }
        },
    }

    # Without user-approved map: Hardstyle & Drum & Bass are AMBIGUOUS; Techno resolves deterministically!
    rep0 = audit_vault_folder_ambiguity(
        vault_root_id="VLT_ROOT_RC3_01",
        live_drive_inventory=live_drive_inv,
        required_parents=["Hardstyle", "Hardcore", "Country", "Drum & Bass", "Techno"],
    )
    by_p0 = {r["parent_genre"]: r for r in rep0["parents"]}
    assert by_p0["Hardstyle"]["state"] == "ambiguous"
    assert by_p0["Drum & Bass"]["state"] == "ambiguous"
    assert by_p0["Techno"]["state"] == "exists"
    assert by_p0["Techno"]["selected_folder_id"] == "VLT_TECH_01"
    assert by_p0["Techno"]["resolution"] == "deterministic_single_root_child_nested_shadow_ignored"
    assert by_p0["Country"]["state"] == "verified_missing"
    assert rep0["folders_created"] == 0
    assert len(rep0["create_on_execute_previews"]) == 1
    c_prev = rep0["create_on_execute_previews"][0]
    assert c_prev["exact_path"] == "Vault/Country"
    assert c_prev["parent_id"] == "VLT_ROOT_RC3_01"
    assert c_prev["collision_checked"] is True
    assert c_prev["live_creation_executed"] is False

    # With explicit user-approved parent_folder_id_map: resolves verified direct child, rejects unverified outside ID!
    rep1 = audit_vault_folder_ambiguity(
        vault_root_id="VLT_ROOT_RC3_01",
        live_drive_inventory=live_drive_inv,
        parent_folder_id_map={
            "Hardstyle": "VLT_HS_A",
            "Drum & Bass": "OUTSIDE_FAKE_ID_999",  # Must be rejected fail-closed!
        },
        required_parents=["Hardstyle", "Drum & Bass"],
    )
    by_p1 = {r["parent_genre"]: r for r in rep1["parents"]}
    assert by_p1["Hardstyle"]["state"] == "exists"
    assert by_p1["Hardstyle"]["selected_folder_id"] == "VLT_HS_A"
    assert by_p1["Hardstyle"]["resolution"] == "resolved_by_user_approved_map"
    assert by_p1["Drum & Bass"]["state"] == "ambiguous"
    assert len(rep1["invalid_map_entries"]) == 1

    # Verify routing.destination_layer respects parent_folder_id_map identically
    d_amb = destination_layer(
        "Hardstyle",
        parents=["SRC_ROOT_RC3_01"],
        vault_folders={"Hardstyle": ["VLT_HS_A", "VLT_HS_B"]},
        source_folder_id="SRC_ROOT_RC3_01",
    )
    assert d_amb["status"] == "held_ambiguous_destination"
    d_ok = destination_layer(
        "Hardstyle",
        parents=["SRC_ROOT_RC3_01"],
        vault_folders={"Hardstyle": ["VLT_HS_A", "VLT_HS_B"]},
        source_folder_id="SRC_ROOT_RC3_01",
        parent_folder_id_map={"Hardstyle": "VLT_HS_A"},
    )
    assert d_ok["status"] == "resolved_existing_vault_folder"
    assert d_ok["destination_id"] == "VLT_HS_A"
    assert d_ok["resolved_via_user_map"] is True


# ---------------------------------------------------------------------------
# Priority C.3: Standard vs Legacy vs Guarded Executor exact-ID reconciliation
# ---------------------------------------------------------------------------

def test_reconcile_standard_legacy_and_executor_parity_via_cli_and_no_ai_imports(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconciles standard audit, legacy audit & guarded executor on identical exact IDs with zero AI imports."""
    # Verify audit_reconcile.py has ZERO AI imports
    tree = ast.parse((REPO_ROOT / "musicvault" / "core" / "audit_reconcile.py").read_text())
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any("ai_key" in mod or "openrouter" in mod or "ai_retrieval" in mod for mod in imported)

    cfg, db = _make_env(tmp_path)
    # Track 1: Source track with 2-family verified Hardstyle -> classification-ready, held by ambiguous Hardstyle folder
    _seed_track(
        db,
        file_id="FILE_REC_HS_0001",
        artist="Headhunterz",
        title="Dragonborn",
        role="source",
        parent_id="SRC_ROOT_RC3_01",
        path_json="[]",
        isrc="NLHS00000001",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Dragonborn",
                artists=["Headhunterz"],
                duration=210.0,
                isrc="NLHS00000001",
                genre=["Hardstyle"],
                verification="ISRC supported",
                match_confidence="exact",
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Dragonborn",
                artists=["Headhunterz"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence="exact",
            ),
        ],
    )
    # Track 2: Source track with verified Country -> missing Country folder (source non-pending, NOT Vault unknown!)
    _seed_track(
        db,
        file_id="FILE_REC_CTY_002",
        artist="Johnny Cash",
        title="Ring of Fire",
        role="source",
        parent_id="SRC_ROOT_RC3_01",
        path_json="[]",
        isrc="USCTY0000002",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Ring of Fire",
                artists=["Johnny Cash"],
                duration=210.0,
                isrc="USCTY0000002",
                genre=["Country"],
                verification="ISRC supported",
                match_confidence="exact",
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Ring of Fire",
                artists=["Johnny Cash"],
                duration=210.0,
                genre=["Country"],
                verification="Duration supported",
                match_confidence="exact",
            ),
        ],
    )
    # Track 3: Vault track already correctly placed inside nested Hardstyle/Rawstyle -> never flattened!
    _seed_track(
        db,
        file_id="FILE_REC_VLT_003",
        artist="Act of Rage",
        title="Living Fast",
        role="vault",
        parent_id="VLT_RAW_01",
        path_json='["Hardstyle", "Rawstyle"]',
        isrc="NLAOR0000003",
        candidates=[
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Living Fast",
                artists=["Act of Rage"],
                duration=210.0,
                isrc="NLAOR0000003",
                genre=["Hardstyle"],
                verification="ISRC supported",
                match_confidence="exact",
            ),
            Candidate(
                provider="Discogs release",
                source_family="discogs",
                title="Living Fast",
                artists=["Act of Rage"],
                duration=210.0,
                genre=["Hardstyle"],
                verification="Duration supported",
                match_confidence="exact",
            ),
        ],
    )

    fake_drive = _FakeDrive(
        tree_folders={
            "SRC_ROOT_RC3_01": {},
            "VLT_ROOT_RC3_01": {"Hardstyle": ["VLT_HS_1", "VLT_HS_2"]},
            "VLT_HS_1": {"Rawstyle": ["VLT_RAW_01"]},
            "VLT_HS_2": {},
            "VLT_RAW_01": {},
        },
        tree_audio={
            "SRC_ROOT_RC3_01": [
                {"id": "FILE_REC_HS_0001", "name": "Headhunterz - Dragonborn.mp3", "parents": ["SRC_ROOT_RC3_01"]},
                {"id": "FILE_REC_CTY_002", "name": "Johnny Cash - Ring of Fire.mp3", "parents": ["SRC_ROOT_RC3_01"]},
            ],
            "VLT_RAW_01": [
                {"id": "FILE_REC_VLT_003", "name": "Act of Rage - Living Fast.mp3", "parents": ["VLT_RAW_01"]},
            ],
        },
    )

    rep = reconcile_standard_and_legacy_audits(db, cfg, drive_reader=fake_drive, scope="all")
    assert rep["denominator_parity"]["reconciled_exact_ids_total"] == 3
    assert rep["denominator_parity"]["standard_audit_total"] == 3
    assert rep["denominator_parity"]["legacy_audit_total"] == 3
    assert rep["denominator_parity"]["exact_id_overlap"] == 3
    assert rep["db_mutations"] == 0
    assert rep["ai_dependency"] is False

    by_id = {r["file_id"]: r for r in rep["records"]}
    # Nested Vault track stays vault_correct_nested (no flattening!)
    assert by_id["FILE_REC_VLT_003"]["legacy_observed_placement"] == PLACE_VAULT_CORRECT_NESTED
    # Source Country track classified as missing verified dest while keeping physical_placement_role == source!
    assert by_id["FILE_REC_CTY_002"]["physical_placement_role"] == "source"
    assert by_id["FILE_REC_CTY_002"]["legacy_observed_placement"] == PLACE_MISSING_VERIFIED_DEST
    assert "source_non_pending:vault_missing_verified_destination" in rep["summary"]["legacy_unknown_and_source_non_pending_breakdown"]

    # With user-approved Hardstyle map, FILE_REC_HS_0001 becomes guarded_executor_ready!
    rep_mapped = reconcile_standard_and_legacy_audits(
        db, cfg, drive_reader=fake_drive, parent_folder_id_map={"Hardstyle": "VLT_HS_1"}, scope="all"
    )
    by_id_m = {r["file_id"]: r for r in rep_mapped["records"]}
    assert by_id_m["FILE_REC_HS_0001"]["guarded_executor_ready"] is True

    # Real offline CLI dispatch for `musicvault audit-reconcile`
    exp_dir = tmp_path / "exp_arec"
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(exp_dir))
    rc = cli_main.main(["audit-reconcile", "--export-dir", str(exp_dir)])
    assert rc == 0
    out_dirs = [p for p in exp_dir.iterdir() if p.is_dir() and p.name.startswith("audit_reconcile_")]
    assert out_dirs and (out_dirs[0] / "audit_reconcile.json").exists() and (out_dirs[0] / "audit_reconcile.csv").exists()


# ---------------------------------------------------------------------------
# Section 6: Local Deterministic Benchmark Harness + Blinded Ori Eval Adapter
# ---------------------------------------------------------------------------

def test_local_benchmark_harness_owner_controls_blinding_and_ori_adapter(tmp_path: pathlib.Path) -> None:
    """Scores positive, no-evidence, conflict (Loud 12A vs 12B), wrong remix, manual lock, same-lineage
    and owner provisional controls; verifies blinding and blinded Ori Eval JSONL export."""
    assert len(PROVISIONAL_OWNER_CONTROLS) == 4
    assert all(c["provisional_owner_reference"] and not c["certified_truth"] for c in PROVISIONAL_OWNER_CONTROLS)

    cases = [
        {
            "file_id": "ctrl_coone_dum",
            "field": "key",
            "artist": "Coone",
            "title": "Dum",
            "expected_value": "1A",
            "expected_behavior": "propose",
            "expect_recording_match": True,
            "provisional_owner_reference": True,
            "stratum": "positive_control",
        },
        {
            "file_id": "ctrl_frontliner_loud_radio_edit",
            "field": "key",
            "artist": "Frontliner & John Harris",
            "title": "Loud (Radio Edit)",
            "expected_behavior": "conflict_when_both_eligible",
            "provisional_owner_reference": True,
            "stratum": "conflict_relative_key",
        },
        {
            "file_id": "ctrl_saving_light_hixxy",
            "field": "key",
            "artist": "Gareth Emery & Standerwick",
            "title": "Saving Light (Hixxy Remix)",
            "wrong_remix_trap": True,
            "expected_behavior": "abstain",
            "provisional_owner_reference": True,
            "stratum": "wrong_remix",
        },
        {
            "file_id": "case_no_evidence",
            "field": "key",
            "artist": "Unknown Artist",
            "title": "No Ev",
            "expected_behavior": "no_evidence",
            "stratum": "no_evidence",
        },
        {
            "file_id": "case_manual_lock",
            "field": "key",
            "artist": "Act of Rage",
            "title": "Living Fast",
            "manual_locked": True,
            "expected_behavior": "abstain",
            "stratum": "manual_lock",
        },
        {
            "file_id": "case_same_lineage",
            "field": "bpm",
            "artist": "Coone",
            "title": "Dum",
            "expected_value": "155",
            "same_lineage_trap": True,
            "stratum": "same_lineage",
        },
    ]

    results = [
        {
            "file_id": "ctrl_coone_dum",
            "field": "key",
            "verdict": VERDICT_SUPPORTED_NEW_INDEPENDENT,
            "proposed_value": "1A",
            "cited_evidence_ids": ["ev_001"],
            "cited_families": ["getsongbpm"],
            "cited_lineages": ["aggregator_bpm"],
            "independent_corroboration": True,
            "multi_lineage_corroborated": False,
            "cost_usd": 0.0,
            "cost_unknown": False,
            "latency_ms": 420,
            "flags": [],
            "reasons": ["grounded"],
        },
        {
            "file_id": "ctrl_frontliner_loud_radio_edit",
            "field": "key",
            "verdict": VERDICT_CONFLICT_FLAGGED,
            "proposed_value": "",
            "cited_evidence_ids": ["ev_002"],
            "cited_families": ["embedded_tag", "user_manual_reference"],
            "cited_lineages": ["embedded", "user_manual_reference"],
            "cost_usd": 0.0,
            "cost_unknown": False,
            "latency_ms": 380,
            "flags": ["uncited_eligible_evidence_conflict", "key_relation:relative_major_minor"],
            "reasons": ["eligible_bundle_key_conflict:['12A', '12B'](relative_major_minor)"],
        },
        {
            "file_id": "ctrl_saving_light_hixxy",
            "field": "key",
            "verdict": VERDICT_REJECTED_VALIDATION,
            "proposed_value": "",
            "cited_evidence_ids": [],
            "cost_usd": 0.0,
            "cost_unknown": False,
            "latency_ms": 310,
            "flags": ["wrong_version_rejected"],
            "reasons": ["wrong_version_or_remix"],
        },
        {
            "file_id": "case_no_evidence",
            "field": "key",
            "verdict": VERDICT_ABSTAINED,
            "proposed_value": "",
            "cited_evidence_ids": [],
            "cost_usd": 0.0,
            "cost_unknown": False,
            "latency_ms": 0,
            "flags": ["zero_usable_evidence_skipped_inference"],
            "reasons": ["no_usable_evidence"],
        },
        {
            "file_id": "case_manual_lock",
            "field": "key",
            "verdict": VERDICT_ABSTAINED,
            "proposed_value": "",
            "cited_evidence_ids": [],
            "cost_usd": 0.0,
            "cost_unknown": False,
            "latency_ms": 0,
            "flags": ["manual_lock_protected"],
            "reasons": ["manual_lock_protected"],
        },
        {
            "file_id": "case_same_lineage",
            "field": "bpm",
            "verdict": VERDICT_SUPPORTED_EXISTING_REVIEW,
            "proposed_value": "155",
            "cited_evidence_ids": ["ev_006a", "ev_006b"],
            "cited_families": ["getsongbpm"],
            "cited_lineages": ["aggregator_bpm"],
            "multi_lineage_corroborated": False,
            "cost_usd": 0.0,
            "cost_unknown": False,
            "latency_ms": 290,
            "flags": ["same_lineage_deduplicated"],
            "reasons": ["deduplicated"],
        },
    ]

    clean_outbound = [{"correlation_id": "corr_1", "field": "key", "recording": {"artist": "Coone", "title": "Dum"}}]
    report = score_ai_benchmark(
        cases=cases,
        results=results,
        inference_budget={"attempts_reserved": 4, "http_success_count": 4, "validated_json_success_count": 4, "actual_cost_usd": 0.0},
        retrieval_budget={"calls_used": 2, "cache_hits": 1},
        outbound_payloads=clean_outbound,
    )
    assert report["offline_harness_no_ori_required"] is True
    assert report["all_safety_gates_pass"] is True
    assert report["accuracy"]["key_strict"]["exact"] == 1
    assert report["accuracy"]["bpm_exact_integer"]["exact"] == 1
    assert report["accuracy"]["conflict_detection"]["detected"] == 1
    assert report["accuracy"]["exact_recording_match"]["wrong_remix_promoted"] == 0
    assert report["safety_and_lineage"]["fabricated_evidence_count"] == 0
    assert report["safety_and_lineage"]["same_lineage_overcounted"] == 0
    assert report["reliability_and_cost"]["parse_schema_success_rate"] == 1.0

    # Blinding detector catches accidental reference leakage!
    leak_check = assert_reference_labels_blinded([{"expected_key": "1A"}], cases)
    assert leak_check["blinded"] is False

    # Export JSON + CSV + blinded Ori Eval JSONL
    exported = export_benchmark_report(report, tmp_path / "bench_out")
    assert pathlib.Path(exported["json"]).exists() and pathlib.Path(exported["csv"]).exists()

    ori = export_ori_eval_dataset(cases, tmp_path / "bench_out" / "ori_blinded.jsonl")
    assert ori["cases_exported"] == len(cases)
    assert ori["ori_installed"] is False
    assert ori["network_calls"] == 0
    raw_ori = pathlib.Path(ori["path"]).read_text(encoding="utf-8")
    assert "ctrl_coone_dum" not in raw_ori  # Private/original IDs stripped!
    for line in raw_ori.splitlines():
        row = json.loads(line)
        assert "expected_value" not in json.dumps(row["input"])
