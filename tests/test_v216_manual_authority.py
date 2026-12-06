"""v2.1.6 P0A/P0B: manual Sheet authority and one effective routing contract.

The pre-v2.1.6 candidate had a shared *description* of routing, but the executors did not consume
the same authority:

* ``build_move_plan`` passed an empty manual map to the resolver, so a durable ``USER_LOCKED``
  parent was ignored by the planner;
* ``build_parent_route_plan`` read neither the locks nor the ``User Genre``/``User Subgenre`` cells;
* ``plan_validation`` resolved a descriptive parent from every stored candidate, so a record could
  be ``parent_route_eligible`` in validation while the planner excluded the only evidence.

These tests pin the corrected behaviour. All Drive, Sheet and database access is faked or local:
no Google client, no network, no production write.
"""
from contextlib import closing

import pytest

from musicvault.config import Config
from musicvault.core.drive_moves import (
    build_move_plan,
    build_parent_route_plan,
    execute_parent_route_plan,
)
from musicvault.core.inventory import scan_root
from musicvault.core.manual_state import (
    REASON_INTENT_NOT_APPLIED,
    REASON_ROW_DUPLICATE,
    REASON_ROW_MISSING,
    REASON_SHEET_UNAVAILABLE,
    build_manual_snapshot,
)
from musicvault.core.routing import assess_route
from musicvault.core.validation import plan_validation
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata

VAULT_HS = "VAULT_HS"
VAULT_HC = "VAULT_HC"


class FakeDrive:
    def __init__(self, config, items, folders=None):
        self.source = config.source_folder_id
        self.vault = config.vault_folder_id
        self.items = {
            str(i["id"]): {"id": str(i["id"]), "name": i["name"], "parents": list(i["parents"])}
            for i in items
        }
        self.folders = {"Hardstyle": [VAULT_HS], "Hardcore": [VAULT_HC]} if folders is None else folders
        self.move_attempts = []
        self.writes = []

    def scan_inventory(self, root):
        if root != self.source:
            return
        for it in self.items.values():
            yield {
                "id": it["id"],
                "name": it["name"],
                "parents": list(it["parents"]),
                "scanned_parent": root,
                "md5Checksum": "v1",
            }

    def list_audio_children(self, parent_id):
        return [
            {"id": it["id"], "name": it["name"], "mimeType": "audio/flac", "parents": list(it["parents"])}
            for it in self.items.values()
            if parent_id in it["parents"]
        ]

    def get_children_folders(self, root):
        return {name: list(ids) for name, ids in self.folders.items()}

    def inspect_file(self, file_id):
        it = self.items[file_id]
        return {"id": it["id"], "name": it["name"], "parents": list(it["parents"]), "trashed": False}

    def move_file(self, file_id, new_parent_id, old_parent_id, allow_live_writes=False):
        assert allow_live_writes is True
        self.move_attempts.append((file_id, new_parent_id, old_parent_id))
        it = self.items[file_id]
        it["parents"] = [p for p in it["parents"] if p != old_parent_id] + [new_parent_id]
        return {"id": file_id, "name": it["name"], "parents": list(it["parents"])}


class FakeSheet:
    """Read-only Tracks surface. It records every method name so a test can prove no write path."""

    def __init__(self, rows=None, headers=None, fail=False):
        base = [""] * 27
        base[0], base[1], base[14] = "Title", "Artist", "Drive ID"
        self.headers = headers if headers is not None else base + ["User Genre", "User Subgenre"]
        self.rows = [list(r) for r in (rows or [])]
        self.fail = fail
        self.calls = []

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        self.calls.append("fetch_header_row")
        if self.fail:
            raise RuntimeError("simulated Sheets 503")
        return list(self.headers)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        self.calls.append("fetch_master_rows")
        if self.fail:
            raise RuntimeError("simulated Sheets 503")
        return [list(r) for r in self.rows]

    def update_cells(self, *args, **kwargs):  # pragma: no cover - existence is the assertion
        self.calls.append("update_cells")
        raise AssertionError("routing must never write a Sheet cell")


def _rows(file_ids, cells=None, extra_rows=()):
    rows = []
    for n, fid in enumerate(file_ids):
        row = [""] * 29
        row[0], row[1], row[14] = f"Title {n}", "Artist", fid
        genre, sub = (cells or {}).get(fid, ("", ""))
        row[27], row[28] = genre, sub
        rows.append(row)
    return rows + [list(r) for r in extra_rows]


def _sonovault(genre="Hardstyle", *, verification="Duration supported", version="v1"):
    return Candidate(
        provider="SonoVault",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        verification=verification,
        source_family="sonovault",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        content_version=version,
    )


def _discogs(genre="Hardstyle"):
    return Candidate(
        provider="Discogs release",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        verification="Duration supported",
        source_family="discogs",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        content_version="v1",
    )


def _setup(tmp_path, file_ids, *, candidates=None):
    config = Config(tmp_path)
    db = Database(config.db_path)
    items = [
        {"id": fid, "name": f"Artist - Title {n}.flac", "parents": [config.source_folder_id]}
        for n, fid in enumerate(file_ids)
    ]
    drive = FakeDrive(config, items)
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    for n, fid in enumerate(file_ids):
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title=f"Title {n}", duration=180.0),
        )
        db.update_research_result(
            fid,
            status="success",
            version="v1",
            candidates=candidates if candidates is not None else [_sonovault()],
            provider_calls={"_meta": {"lookup_complete": True}},
            research_incomplete=False,
        )
    return config, db, drive


def _lock(db, file_id, field, value):
    with closing(db._get_connection()) as conn:
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?, ?, ?, 'USER', 'USER_LOCKED', 'test', '2026-01-01T00:00:00Z') "
            "ON CONFLICT(file_id, field_name) DO UPDATE SET "
            "value=excluded.value, level=excluded.level, state=excluded.state, reason=excluded.reason",
            (file_id, field, value),
        )
        conn.commit()


def _snapshot(config, db, file_ids, cells=None, extra_rows=(), fail=False):
    sheet = FakeSheet(_rows(file_ids, cells, extra_rows), fail=fail)
    snapshot = build_manual_snapshot(
        db, sheets=sheet, spreadsheet_id=config.sheet_id, file_ids=list(file_ids)
    )
    return snapshot, sheet


def _plan(config, db, drive, ids=("f1",), **kwargs):
    snapshot, sheet = _snapshot(config, db, list(ids), **kwargs)
    plan = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=list(ids),
        manual_snapshot=snapshot,
    )
    return plan, snapshot, sheet


def _execute(config, db, drive, plan, snapshot, *, ids=("f1",), journal=None):
    return execute_parent_route_plan(
        config,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        approve_file_ids=list(ids),
        journal_path=journal or (config.config_dir / "journal.json"),
        manual_snapshot=snapshot,
    )


# ---------------------------------------------------------------------------------------------
# A durable user lock is authoritative and actually consumed
# ---------------------------------------------------------------------------------------------

def test_locked_parent_is_authoritative_in_the_parent_route_plan(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    assert db.get_track("f1").metadata.version == "v1"
    _lock(db, "f1", "genre", "Hardcore")

    plan, snapshot, sheet = _plan(config, db, drive)

    assert plan["counts"]["items"] == 1, plan["holds"]
    item = plan["items"][0]
    assert item["parent_genre"] == "Hardcore"
    assert item["destination_parent_id"] == VAULT_HC
    assert item["manual"]["locked_genre"] == "Hardcore"
    assert plan["manual_snapshot"]["sheet_checked"] is True
    assert plan["move_authorized"] is False and plan["executable"] is False
    # A read is allowed; a write is not, and the planner never even loads a write method.
    assert "update_cells" not in sheet.calls
    assert drive.move_attempts == []


def test_normal_move_plan_honours_a_user_lock(tmp_path):
    """Regression: the planner used to pass an empty manual map and ignore the lock."""
    config, db, drive = _setup(tmp_path, ["f1"])
    _lock(db, "f1", "genre", "Hardcore")

    plan = build_move_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        max_items=5,
    )

    assert plan["counts"]["executable_items"] == 1, plan["holds"]
    item = plan["items"][0]
    assert item["destination_parent_id"] == VAULT_HC
    assert item["destination_name"] == "Hardcore"
    assert plan["manual_state"]["mode"] == "locks_only"
    assert plan["manual_state"]["sheet_checked"] is False


def test_move_plan_and_parent_route_plan_agree_on_the_effective_parent(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    _lock(db, "f1", "genre", "Hardcore")

    move_plan = build_move_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        max_items=5,
    )
    route_plan, _snapshot_, _sheet = _plan(config, db, drive)

    assert move_plan["items"][0]["destination_name"] == route_plan["items"][0]["parent_genre"]
    assert move_plan["items"][0]["destination_parent_id"] == route_plan["items"][0]["destination_parent_id"]


# ---------------------------------------------------------------------------------------------
# Manual exclusions are holds with distinct reasons - never a silent revert
# ---------------------------------------------------------------------------------------------

def test_sheet_selection_must_be_applied_before_it_can_authorise(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])

    plan, snapshot, _sheet = _plan(config, db, drive, cells={"f1": ("Hardcore", "")})

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == [REASON_INTENT_NOT_APPLIED]
    assert snapshot["files"]["f1"]["status"] == "held"

    # After the existing manual-classify apply writes the lock, the same intent routes.
    _lock(db, "f1", "genre", "Hardcore")
    applied, _snap, _sheet = _plan(config, db, drive, cells={"f1": ("Hardcore", "")})
    assert applied["counts"]["items"] == 1
    assert applied["items"][0]["parent_genre"] == "Hardcore"


def test_conflicting_sheet_parent_and_lock_is_held(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    _lock(db, "f1", "genre", "Hardcore")

    plan, snapshot, _sheet = _plan(config, db, drive, cells={"f1": ("Hardstyle", "")})

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == ["manual_conflict"]
    assert snapshot["files"]["f1"]["status"] == "held"


def test_incompatible_locked_subgenre_holds_rather_than_being_rewritten(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    _lock(db, "f1", "genre", "Hardstyle")
    _lock(db, "f1", "subgenre", "Gabber")  # belongs to Hardcore

    plan, snapshot, _sheet = _plan(config, db, drive)

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == ["manual_pair_conflict"]
    assert snapshot["files"]["f1"]["locked_subgenre"] == "Gabber"
    # The incompatible selection is reported, never silently rewritten to the machine parent.
    with closing(db._get_connection()) as conn:
        row = conn.execute(
            "SELECT value FROM field_decisions WHERE file_id='f1' AND field_name='subgenre'"
        ).fetchone()
    assert row["value"] == "Gabber"


def test_compatible_locked_subgenre_is_preserved_not_rewritten(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    _lock(db, "f1", "genre", "Hardstyle")
    _lock(db, "f1", "subgenre", "Euphoric")

    plan, snapshot, _sheet = _plan(config, db, drive)
    assert plan["counts"]["items"] == 1, plan["holds"]
    assert plan["items"][0]["subgenre"] == "Euphoric"
    assert plan["items"][0]["subgenre_relocation"] == "separate_follow_up_plan"

    result = _execute(config, db, drive, plan, snapshot, journal=tmp_path / "j.json")

    assert result["status"] == "applied"
    with closing(db._get_connection()) as conn:
        row = conn.execute(
            "SELECT value, state FROM field_decisions WHERE file_id='f1' AND field_name='subgenre'"
        ).fetchone()
    assert (row["value"], row["state"]) == ("Euphoric", "USER_LOCKED")


def test_a_blank_subgenre_is_not_a_hold(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])

    plan, _snapshot_, _sheet = _plan(config, db, drive)

    assert plan["counts"]["items"] == 1
    assert plan["items"][0]["subgenre_review_outstanding"] is True


def test_missing_sheet_row_is_held_not_treated_as_unlocked(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    snapshot = build_manual_snapshot(
        db, sheets=FakeSheet([]), spreadsheet_id=config.sheet_id, file_ids=["f1"]
    )

    plan = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1"],
        manual_snapshot=snapshot,
    )

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == [REASON_ROW_MISSING]


def test_duplicate_sheet_row_is_held(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    duplicate = [""] * 29
    duplicate[0], duplicate[1], duplicate[14] = "Other", "Artist", "f1"
    snapshot, _sheet = _snapshot(config, db, ["f1"], extra_rows=[duplicate])

    plan = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1"],
        manual_snapshot=snapshot,
    )

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == [REASON_ROW_DUPLICATE]


def test_an_unreadable_sheet_is_a_hold_not_an_empty_manual_state(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])

    failed_plan, snapshot, _sheet = _plan(config, db, drive, fail=True)
    assert failed_plan["counts"]["items"] == 0
    assert [h["reason"] for h in failed_plan["holds"]] == [REASON_SHEET_UNAVAILABLE]
    assert snapshot["sheet_checked"] is False

    no_snapshot = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1"],
    )
    assert no_snapshot["counts"]["items"] == 0
    assert [h["reason"] for h in no_snapshot["holds"]] == [REASON_SHEET_UNAVAILABLE]


def test_a_locks_only_snapshot_cannot_authorise_a_parent_route(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    _lock(db, "f1", "genre", "Hardcore")
    locks_only = build_manual_snapshot(db, file_ids=["f1"])
    assert locks_only["mode"] == "locks_only"

    plan = build_parent_route_plan(
        db,
        config,
        drive,
        source_folder_id=config.source_folder_id,
        vault_folder_id=config.vault_folder_id,
        file_ids=["f1"],
        manual_snapshot=locks_only,
    )

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == [REASON_SHEET_UNAVAILABLE]


def test_an_invalid_sheet_classification_is_held_with_its_own_reason(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])

    plan, _snapshot_, _sheet = _plan(config, db, drive, cells={"f1": ("Not A Genre", "")})

    assert plan["counts"]["items"] == 0
    assert [h["reason"] for h in plan["holds"]] == ["manual_parent_invalid"]


# ---------------------------------------------------------------------------------------------
# Approval binding: a change after preview invalidates the plan
# ---------------------------------------------------------------------------------------------

def test_a_manual_change_changes_the_plan_digest(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    before, _s1, _sh1 = _plan(config, db, drive)
    _lock(db, "f1", "subgenre", "Euphoric")
    after, _s2, _sh2 = _plan(config, db, drive)

    # The approval binds the authority snapshot, so a change cannot reuse an older approval.
    assert before["items"][0]["manual"]["snapshot"] != after["items"][0]["manual"]["snapshot"]
    assert before["items"][0]["decision_digest"] != after["items"][0]["decision_digest"]
    assert before["plan_sha256"] != after["plan_sha256"]


def test_a_lock_applied_after_preview_makes_execution_stale_without_a_move(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan, snapshot, _sheet = _plan(config, db, drive)
    assert plan["counts"]["items"] == 1

    # The user applies a different parent between preview and execution. Execution re-reads the
    # current Sheet/locks; reusing the preview snapshot here would hide the change.
    _lock(db, "f1", "genre", "Hardcore")

    result = execute_parent_route_plan(
        config,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        approve_file_ids=["f1"],
        journal_path=tmp_path / "j.json",
        sheets=FakeSheet(_rows(["f1"])),
    )

    assert result["status"] == "failed"
    assert result["counts"]["stale_plan"] == 1
    assert drive.move_attempts == []


def test_a_sheet_edit_after_preview_is_stale_at_execution(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan, _snapshot_, _sheet = _plan(config, db, drive)

    edited, _snap2 = _snapshot(config, db, ["f1"], cells={"f1": ("", "Euphoric")})
    result = _execute(config, db, drive, plan, edited, journal=tmp_path / "j.json")

    assert result["counts"]["stale_plan"] == 1 or result["counts"]["held_recheck"] == 1
    assert drive.move_attempts == []


def test_execute_holds_when_the_sheet_cannot_be_read(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan, _snapshot_, _sheet = _plan(config, db, drive)

    result = execute_parent_route_plan(
        config,
        db,
        drive,
        plan,
        plan["plan_sha256"],
        approve_file_ids=["f1"],
        journal_path=tmp_path / "j.json",
        sheets=FakeSheet(fail=True),
    )

    assert result["counts"]["held_recheck"] == 1
    assert result["status"] == "failed"
    assert drive.move_attempts == []


def test_an_exact_approval_set_is_still_required_with_manual_authority(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan, snapshot, _sheet = _plan(config, db, drive)

    with pytest.raises(RuntimeError, match="approvals must name exactly"):
        execute_parent_route_plan(
            config,
            db,
            drive,
            plan,
            plan["plan_sha256"],
            approve_file_ids=["f1", "f2"],
            journal_path=tmp_path / "j.json",
            manual_snapshot=snapshot,
        )
    assert drive.move_attempts == []


def test_a_hold_never_mutates_drive_or_sheet(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    plan, snapshot, sheet = _plan(config, db, drive, cells={"f1": ("Hardcore", "")})

    assert plan["counts"]["items"] == 0
    assert drive.move_attempts == []
    assert drive.writes == []
    assert sheet.calls == ["fetch_header_row", "fetch_master_rows"]


# ---------------------------------------------------------------------------------------------
# P0B: one effective-routing evaluation across validation and the planner
# ---------------------------------------------------------------------------------------------

def _validation_record(config, db, file_id):
    plan = plan_validation(db, config, scope="library", sample_limit=0, file_ids=[file_id])
    records = [r for r in plan["records"] if r["file_id"] == file_id]
    assert len(records) == 1, plan.get("unknown_ids")
    return records[0]


def test_parity_for_an_eligible_corroborated_parent(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"], candidates=[_sonovault(), _discogs()])
    record = _validation_record(config, db, "f1")
    routing = assess_route(db.get_track("f1"), db.get_candidates("f1"), research_state="complete")

    assert record["parent_route_eligible"] is True
    assert routing["parent_route"]["eligible"] is True
    assert record["accepted_parent"] == routing["parent_route"]["parent"] == "Hardstyle"
    assert "parent_route_contract" not in record


def test_parity_when_the_only_evidence_is_policy_disabled(tmp_path, monkeypatch):
    config, db, drive = _setup(tmp_path, ["f1"])
    monkeypatch.setenv("DISABLED_RESEARCH_PROVIDERS", "sonovault")

    record = _validation_record(config, db, "f1")
    routing = assess_route(
        db.get_track("f1"),
        db.get_candidates("f1"),
        disabled_families={"sonovault"},
        research_state="complete",
    )
    plan, _snap, _sheet = _plan(config, db, drive)

    assert record["parent_route_eligible"] is False
    assert record["parent_route_reason"] == "parent_evidence_excluded"
    assert record["parent_route_descriptive_eligible"] is True  # it was eligible before filtering
    assert record["parent_route_contract"]["excluded"]["by_reason"] == {
        "provider_disabled_by_policy": 1
    }
    assert routing["parent_route"]["reason"] == "parent_evidence_excluded"
    assert [h["reason"] for h in plan["holds"]] == ["parent_evidence_excluded"]


def test_parity_when_the_only_evidence_is_content_stale(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    with closing(db._get_connection()) as conn:
        conn.execute("UPDATE candidates SET content_version='v0' WHERE file_id='f1'")
        conn.commit()

    record = _validation_record(config, db, "f1")
    routing = assess_route(db.get_track("f1"), db.get_candidates("f1"), research_state="complete")
    plan, _snap, _sheet = _plan(config, db, drive)

    assert record["parent_route_eligible"] is False
    assert record["parent_route_reason"] == "parent_evidence_excluded"
    assert record["parent_route_contract"]["excluded"]["by_reason"] == {
        "content_version_mismatch": 1
    }
    assert routing["parent_route"]["reason"] == "parent_evidence_excluded"
    assert [h["reason"] for h in plan["holds"]] == ["parent_evidence_excluded"]


def test_parity_for_a_single_source_medium_parent(tmp_path):
    config, db, drive = _setup(tmp_path, ["f1"])
    record = _validation_record(config, db, "f1")
    plan, _snap, _sheet = _plan(config, db, drive)

    assert record["parent_route_eligible"] is True
    assert record["accepted_parent"] == "Hardstyle"
    assert plan["items"][0]["explicit_review_required"] is True
    assert plan["items"][0]["parent_genre"] == record["accepted_parent"]


def test_parity_for_a_disputed_recording_parent(tmp_path):
    conflicting = [_sonovault(genre="Hardstyle"), _discogs(genre="Hardcore")]
    config, db, drive = _setup(tmp_path, ["f1"], candidates=conflicting)

    record = _validation_record(config, db, "f1")
    routing = assess_route(
        db.get_track("f1"), db.get_candidates("f1"), research_state="complete"
    )
    plan, _snap, _sheet = _plan(config, db, drive)

    assert record["parent_route_eligible"] is False
    assert routing["parent_route"]["eligible"] is False
    assert record["parent_route_reason"] == routing["parent_route"]["reason"]
    assert plan["counts"]["items"] == 0


def test_decision_digest_is_deterministic_and_ignores_cosmetic_fields(tmp_path):
    config, db, _drive = _setup(tmp_path, ["f1"])
    track = db.get_track("f1")
    candidates = db.get_candidates("f1")

    first = assess_route(track, candidates, research_state="complete")
    second = assess_route(track, candidates, research_state="complete")
    assert first["decision_digest"] == second["decision_digest"]
    assert first["checked_utc"] != "" and "name" not in first["decision_digest"]

    # A changed manual snapshot is a semantic change and must move the digest.
    snapshot, _sheet = _snapshot(config, db, ["f1"], cells={"f1": ("", "Euphoric")})
    with_manual = assess_route(
        track,
        candidates,
        research_state="complete",
        manual_state=snapshot["files"]["f1"],
    )
    assert with_manual["decision_digest"] != first["decision_digest"]
    assert with_manual["manual"]["sheet_checked"] is True


def test_digest_changes_with_the_destination_folder(tmp_path):
    config, db, _drive = _setup(tmp_path, ["f1"])
    track = db.get_track("f1")
    candidates = db.get_candidates("f1")
    folders = {"Hardstyle": [VAULT_HS]}

    first = assess_route(
        track, candidates, research_state="complete",
        parents=[config.source_folder_id], vault_folders=folders,
        source_folder_id=config.source_folder_id,
    )
    second = assess_route(
        track, candidates, research_state="complete",
        parents=[config.source_folder_id], vault_folders={"Hardstyle": ["OTHER"]},
        source_folder_id=config.source_folder_id,
    )

    assert first["destination"]["destination_id"] == VAULT_HS
    assert second["destination"]["destination_id"] == "OTHER"
    assert first["decision_digest"] != second["decision_digest"]

