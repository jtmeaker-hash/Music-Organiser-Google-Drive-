"""v2.2.6.2 parent routing / execution parity regressions.

The production gap: option 56 reported a parent movement preview that the existing approved
movement executor would not accept. These tests pin the three defects and the single contract:

1. The database stores the Vault membership role as ``destination``. A preview that looked only for
   a role spelled ``vault`` reported Vault files as ``unknown`` (or as source). The role is now
   normalised at the boundary, and an overlapping membership is a conflict, never a preference.
2. A source root can never satisfy a missing Vault genre folder. A destination is resolved strictly
   inside the configured Vault root.
3. ``ready_to_move`` must pass the real guarded executor preflight for the same exact IDs, or it is
   ``held_not_executable`` with the executor's own reason.

Every Drive and Sheet interaction is a local fake. No Google client, no network, no live move.
"""
from musicvault.cli import menu as menu_module
from musicvault.cli.v225 import run_parent_plan
from musicvault.core import parent_planner
from musicvault.core.folder_inventory import FolderInventory
from musicvault.core.library_authority import load_membership_evidence
from musicvault.core.library_scope import membership_role_contract
from musicvault.core.parent_route_batch import execute_parent_route_batch_plan

from tests.test_v217_parent_route_batch import FakeSheet, _setup, _snapshot

VAULT = "VAULT_ROOT"
SOURCE = "SOURCE_ROOT"


def _rows(file_ids):
    rows = []
    for n, fid in enumerate(file_ids):
        row = [""] * 29
        row[0], row[1], row[14] = f"Title {n}", "Artist", fid
        rows.append(row)
    return FakeSheet(rows)


# --- 1. Membership contract -------------------------------------------------------------------


def test_stored_destination_role_is_the_vault_and_is_not_a_source_file(tmp_path):
    config, db, _drive = _setup(tmp_path, files={"F1": ("01 Track.wav", ["VAULT"])})
    evidence = load_membership_evidence(db, ["F1"])["F1"]

    assert evidence["role"] == "vault"
    assert evidence["raw_roles"] == ["destination"]
    assert evidence["vault_parent_id"] == config.vault_folder_id
    assert evidence["source_parent_id"] == ""


def test_overlapping_membership_is_a_conflict_not_a_preference():
    both = membership_role_contract(
        [
            {"role": "source", "parent_id": "S1"},
            {"role": "destination", "parent_id": "V1"},
        ]
    )
    two_parents = membership_role_contract(
        [
            {"role": "destination", "parent_id": "V1"},
            {"role": "destination", "parent_id": "V2"},
        ]
    )
    unknown = membership_role_contract([{"role": "workspace", "parent_id": "X"}])
    missing = membership_role_contract([])

    assert both["role"] == "conflict" and both["conflict"] is True
    assert set(both["raw_roles"]) == {"source", "destination"}
    assert two_parents["role"] == "conflict"
    assert unknown["role"] == "unknown" and unknown["unknown_roles"] == ["workspace"]
    assert missing["role"] == "unknown" and missing["stored"] is False


def test_unknown_or_conflicting_membership_is_held_and_never_assumed():
    tracks = [
        _track("conflicted", membership_role="conflict"),
        _track("unmapped", membership_role="unknown"),
        _track("ok", membership_role="source"),
    ]
    plan = parent_planner.plan_parent_movements(
        tracks,
        inventory=_inventory,
        destination_root_only=True,
    )
    outcomes = {item["file_id"]: item["outcome"] for item in plan["proposals"]}

    assert outcomes["conflicted"] == parent_planner.OUTCOME_HELD_MEMBERSHIP
    assert outcomes["unmapped"] == parent_planner.OUTCOME_HELD_MEMBERSHIP
    assert outcomes["ok"] != parent_planner.OUTCOME_HELD_MEMBERSHIP
    assert plan["counts"]["held_for_membership"] == 2
    assert plan["counts"]["ready_to_move"] == 0
    assert plan["reconciliation"]["balanced"] is True


# --- 2. Vault-only destination ----------------------------------------------------------------


def test_source_folder_never_satisfies_a_missing_vault_destination():
    inventory = FolderInventory()
    inventory.seed(SOURCE, {"Hardstyle": ["SRC_HS"]})  # a same-named folder in the source tree
    inventory.seed(VAULT, {"Hardcore": ["V_HC"]})  # the Vault has no Hardstyle folder yet

    strict = parent_planner.plan_parent_movements(
        [_track("f1")],
        inventory=inventory,
        roots={"source": SOURCE, "vault": VAULT},
        destination_root_id=VAULT,
        destination_root_only=True,
    )
    legacy = parent_planner.plan_parent_movements(
        [_track("f1")],
        inventory=inventory,
        roots={"source": SOURCE, "vault": VAULT},
        destination_root_id=VAULT,
        destination_root_only=False,
    )

    assert strict["destination_policy"] == "vault_root_only"
    assert strict["proposals"][0]["outcome"] == parent_planner.OUTCOME_MISSING_FOLDER
    assert strict["proposals"][0]["create_folder"] is True
    assert strict["proposals"][0]["destination_folder_id"] == ""
    assert strict["counts"]["ready_to_move"] == 0
    # The old multi-root fallback did resolve the source folder; the policy boundary removes it.
    assert legacy["proposals"][0]["destination_folder_id"] == "SRC_HS"


def test_correct_nested_vault_placement_is_a_no_op_not_a_flattening_move():
    inventory = FolderInventory()
    inventory.seed(VAULT, {"Hardstyle": ["V_HS"]})
    inventory.seed("V_HS", {"Rawstyle": ["V_HS_SUB"]})
    plan = parent_planner.plan_parent_movements(
        [_track("f1", current="V_HS_SUB")],
        inventory=inventory,
        roots={"vault": VAULT},
        destination_root_id=VAULT,
        destination_root_only=True,
    )
    assert plan["proposals"][0]["outcome"] == parent_planner.OUTCOME_NEEDS_VERIFICATION
    verified = parent_planner.plan_parent_movements(
        [_track("f1", current="V_HS_SUB")],
        inventory=inventory,
        roots={"vault": VAULT},
        destination_root_id=VAULT,
        destination_root_only=True,
        verify=lambda fid: {
            "verified": True,
            "current_folder_id": "V_HS_SUB",
            "origin": "vault",
            "ancestry_chain": ["V_HS", "VAULT"],
        },
    )
    assert verified["proposals"][0]["outcome"] == parent_planner.OUTCOME_ALREADY_PLACED
    assert verified["proposals"][0]["placement"] == "nested_under_destination"
    assert verified["counts"]["ready_to_move"] == 0


# --- 3. Ready means executable ----------------------------------------------------------------


def test_ready_item_the_executor_holds_is_demoted_with_the_executor_reason():
    ready = parent_planner.plan_parent_movements(
        [_track("f1", current="S_FOLDER")],
        inventory=_inventory,
        roots={"vault": VAULT},
        destination_root_id=VAULT,
        destination_root_only=True,
        verify=lambda fid: {"verified": True, "current_folder_id": "S_FOLDER"},
    )
    assert ready["counts"]["ready_to_move"] == 1

    gated = parent_planner.apply_execution_parity(
        ready,
        executable_ids=[],
        reasons={"f1": "not_in_live_source: the live parent chain did not resolve"},
    )

    assert gated["counts"]["ready_to_move"] == 0
    assert gated["counts"]["held_not_executable"] == 1
    assert gated["proposals"][0]["outcome"] == parent_planner.OUTCOME_HELD_NOT_EXECUTABLE
    assert gated["proposals"][0]["outcome_before_parity"] == parent_planner.OUTCOME_READY
    assert "not_in_live_source" in gated["proposals"][0]["execution_hold"]
    assert gated["parity"] == {
        "checked": True,
        "executable": 0,
        "held_after_check": 1,
        "detail": "",
        "contract": "ready means accepted by the guarded parent-route executor preflight",
    }
    assert gated["safety"]["ready_means_executable"] is True
    assert gated["reconciliation"]["balanced"] is True


def test_unchecked_parity_holds_every_ready_item():
    ready = parent_planner.plan_parent_movements(
        [_track("f1", current="S_FOLDER")],
        inventory=_inventory,
        roots={"vault": VAULT},
        destination_root_id=VAULT,
        destination_root_only=True,
        verify=lambda fid: {"verified": True, "current_folder_id": "S_FOLDER"},
    )
    gated = parent_planner.apply_execution_parity(
        ready, executable_ids=[], checked=False, detail="the Tracks sheet was not read"
    )
    assert gated["counts"]["ready_to_move"] == 0
    assert gated["proposals"][0]["execution_hold"] == "the Tracks sheet was not read"
    assert gated["parity"]["checked"] is False


# --- 4. Real option-56 entry point, real executor ---------------------------------------------


def test_parent_plan_preview_ready_ids_pass_the_real_executor_and_move_once(tmp_path):
    config, db, drive = _setup(
        tmp_path,
        files={
            "F_SRC": ("01 Source.wav", ["SOURCE"]),
            "F_VAULT": ("02 Vault.wav", ["VAULT_HC"]),
        },
        folders={"VAULT_HS": ("Hardstyle", ["VAULT"])},
    )
    sheets = _rows(["F_SRC", "F_VAULT"])

    payload = run_parent_plan(
        config,
        db,
        scope="all",
        verify_limit=4,
        drive=drive,
        sheets=sheets,
    )
    plan = payload["plan"]
    outcomes = {item["file_id"]: item for item in plan["proposals"]}

    # The Vault file is recognised as a Vault member through the stored "destination" role.
    assert plan["reconciliation"]["by_source"] == {"source": 1, "vault": 1, "unknown": 0}
    assert plan["destination_policy"] == "vault_root_only"
    assert outcomes["F_SRC"]["outcome"] == parent_planner.OUTCOME_READY
    assert outcomes["F_VAULT"]["outcome"] == parent_planner.OUTCOME_READY

    executable = payload["executable_plan"]
    accepted = {item["file_id"]: item for item in executable["items"]}
    assert set(accepted) == {"F_SRC", "F_VAULT"}
    assert plan["counts"]["ready_to_move"] == 2
    assert plan["counts"]["held_not_executable"] == 0
    assert plan["parity"]["checked"] is True
    assert accepted["F_SRC"]["route_kind"] == "source_to_vault"
    assert accepted["F_VAULT"]["route_kind"] == "vault_correction"
    assert accepted["F_SRC"]["destination_parent_id"] == "VAULT_HS"
    assert accepted["F_VAULT"]["destination_parent_id"] == "VAULT_HS"

    # Observed telemetry from the one run, never a second modelled benchmark.
    telemetry = payload["telemetry"]
    assert telemetry["modelled_before_calls"] == 2
    assert telemetry["observed_verification_calls"] == 2
    assert telemetry["observed_folder_reads"] >= 1
    assert telemetry["measured"] is True
    assert telemetry["evidence"] == "modelled_before_vs_observed_after"

    # The production executor accepts exactly these IDs and moves each file once.
    result = execute_parent_route_batch_plan(
        config,
        db,
        drive,
        executable,
        executable["plan_sha256"],
        approve_file_ids=["F_SRC", "F_VAULT"],
        sheets=sheets,
    )
    assert result["counts"]["moved"] == 2
    assert drive.moves == [
        ("F_SRC", "VAULT_HS", config.source_folder_id),
        ("F_VAULT", "VAULT_HS", "VAULT_HC"),
    ]

    # A fresh preview sees the verified new placement: no ready item, no second move.
    again = run_parent_plan(config, db, scope="all", verify_limit=4, drive=drive, sheets=sheets)
    assert again["plan"]["counts"]["ready_to_move"] == 0
    assert again["plan"]["counts"]["already_correctly_placed"] == 2
    assert again["plan"]["parity"]["checked"] is False  # no ready ID, so no preflight was needed


def test_parent_plan_without_sheet_read_holds_ready_items_and_moves_nothing(tmp_path):
    config, db, drive = _setup(tmp_path, files={"F_SRC": ("01 Source.wav", ["SOURCE"])})
    payload = run_parent_plan(
        config,
        db,
        scope="all",
        verify_limit=2,
        drive=drive,
        sheets=object(),  # not a usable Tracks surface: the snapshot is unavailable
    )
    plan = payload["plan"]
    assert plan["counts"]["ready_to_move"] == 0
    assert plan["counts"]["held_not_executable"] == 1
    assert plan["proposals"][0]["execution_hold"].startswith("manual_")
    # The guarded planner still ran and reported its own hold; it accepted no item.
    assert (payload.get("executable_plan") or {}).get("items") == []
    assert drive.moves == []


def test_parent_plan_reports_live_ancestry_failure_instead_of_ready(tmp_path):
    config, db, drive = _setup(tmp_path, files={"F_OUT": ("01 Outside.wav", ["SOURCE"])})
    sheets = _rows(["F_OUT"])
    # Move the exact ID outside both configured roots before the preview reads it.
    drive.nodes["F_OUT"]["parents"] = ["ELSEWHERE"]
    drive.nodes["ELSEWHERE"] = {
        "id": "ELSEWHERE",
        "name": "Elsewhere",
        "parents": [],
        "mimeType": "application/vnd.google-apps.folder",
        "trashed": False,
    }
    payload = run_parent_plan(
        config, db, scope="all", verify_limit=2, drive=drive, sheets=sheets
    )
    item = payload["plan"]["proposals"][0]

    assert item["outcome"] == parent_planner.OUTCOME_HELD_MEMBERSHIP
    assert "outside_configured_roots" in item["detail"]
    assert payload["plan"]["counts"]["ready_to_move"] == 0
    assert payload["plan"]["counts"]["held_for_membership"] == 1
    assert payload.get("executable_plan") is None or not payload["executable_plan"]["items"]
    assert drive.moves == []


# --- 5. Menu 56 defaults to no move -----------------------------------------------------------


def test_menu_option_56_previews_then_defaults_to_no_move(tmp_path, monkeypatch, capsys):
    config, db, drive = _setup(
        tmp_path,
        files={"F_SRC": ("01 Source.wav", ["SOURCE"])},
        folders={"VAULT_HS": ("Hardstyle", ["VAULT"])},
    )
    answers = iter(["all", "2", "F_SRC"])
    monkeypatch.setattr(menu_module, "_ask", lambda prompt, default="": next(answers))
    monkeypatch.setattr(menu_module, "_confirm", lambda prompt: False)
    monkeypatch.setattr(
        menu_module,
        "run_parent_plan",
        lambda *a, **k: run_parent_plan(config, db, drive=drive, sheets=_rows(["F_SRC"]), **k),
    )
    captured = {}

    def no_execute(*args, **kwargs):
        captured["called"] = True
        return {}

    monkeypatch.setattr(menu_module, "run_parent_route_batch_execute", no_execute)

    menu_module._parent_plan_menu(config, db)

    output = capsys.readouterr().out
    assert "read-only" in output.lower()
    assert "digest" in output.lower()
    assert captured == {}
    assert drive.moves == []


# --- helpers ----------------------------------------------------------------------------------


class _SeededInventory(FolderInventory):
    pass


_inventory = FolderInventory()
_inventory.seed(VAULT, {"Hardstyle": ["V_HS"]})


def _track(
    file_id,
    *,
    genre="Hardstyle",
    current="",
    membership_role=None,
    destination="",
):
    return {
        "file_id": file_id,
        "name": f"{file_id}.wav",
        "parent_genre": genre,
        "parent_confidence": "HIGH",
        "parent_provenance": ["catalogue"],
        "identity_verified": True,
        "current_folder_id": current,
        "current_folder_path": "",
        "source_root": membership_role or "source",
        "membership_role": membership_role,
        "destination_root": "vault",
    }
