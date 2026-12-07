"""v2.1.7.2 hotfix: the approved row-recovery append reaches the controlled writer.

The live v2.1.7.1 apply was refused because ``run_sheet_row_repair`` handed the *read-only*
``SheetsService`` to the executor. These tests exercise the real command handler with the default
service resolution (``GoogleAuthManager`` and both Sheets classes patched at the command module,
no override passed in), so a regression that wires the preview service into the append fails here.

Everything is offline: no Google client, no network, no real spreadsheet.
"""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout

import pytest

import musicvault.cli.commands as commands
from musicvault.cli.commands import run_sheet_row_repair
from musicvault.core.sheet_row_recovery import execute_row_recovery_plan
from musicvault.services.sheets import ControlledSheetsService
from tests.test_v217_sheet_row_recovery import LIVE_HEADERS, _setup

SOURCE = [
    ("SRC_LIVE_001", "Alpha", "Artist One"),
    ("SRC_LIVE_002", "Bravo", "Artist Two"),
]


class _ReadOnlySheet:
    """Mirror of ``SheetsService``: it has reads and no write method at all."""

    def __init__(self, backend):
        self.backend = backend

    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        return self.backend.read_values(spreadsheet_id, range_name)

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return self.backend.fetch_header_row(spreadsheet_id, range_name)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return self.backend.fetch_master_rows(spreadsheet_id, range_name)

    def get_spreadsheet_metadata(self, spreadsheet_id):
        return self.backend.get_spreadsheet_metadata(spreadsheet_id)

    def read_data_validation_span(self, spreadsheet_id, sheet_title, a1_range):
        return self.backend.read_data_validation_span(spreadsheet_id, sheet_title, a1_range)


class _ControlledSheet:
    """Mirror of ``ControlledSheetsService``: the same sheet plus both write transports."""

    def __init__(self, backend):
        self.backend = backend
        self.once_calls = 0
        self.retrying_calls = 0

    def read_values(self, spreadsheet_id, range_name, value_render_option=None):
        return self.backend.read_values(spreadsheet_id, range_name)

    def fetch_header_row(self, spreadsheet_id, range_name="Tracks!1:1"):
        return self.backend.fetch_header_row(spreadsheet_id, range_name)

    def fetch_master_rows(self, spreadsheet_id, range_name="Tracks!A2:AA"):
        return self.backend.fetch_master_rows(spreadsheet_id, range_name)

    def get_spreadsheet_metadata(self, spreadsheet_id):
        return self.backend.get_spreadsheet_metadata(spreadsheet_id)

    def read_data_validation_span(self, spreadsheet_id, sheet_title, a1_range):
        return self.backend.read_data_validation_span(spreadsheet_id, sheet_title, a1_range)

    def write_values_raw(self, spreadsheet_id, range_name, values):
        self.retrying_calls += 1
        return self.backend.write_values_raw(spreadsheet_id, range_name, values)

    def write_values_raw_once(self, spreadsheet_id, range_name, values):
        self.once_calls += 1
        return self.backend.write_values_raw(spreadsheet_id, range_name, values)


class _Auth:
    def __init__(self, config):
        self.config = config

    def get_credentials(self):
        return object()


def _patch_default_resolution(monkeypatch, backend, created):
    """Patch the command module's default resolution, as an installed CLI would resolve it."""

    def _read_service(creds):
        created["read"] = _ReadOnlySheet(backend)
        return created["read"]

    def _controlled_service(creds):
        created["write"] = _ControlledSheet(backend)
        return created["write"]

    monkeypatch.setattr(commands, "GoogleAuthManager", _Auth)
    monkeypatch.setattr(commands, "SheetsService", _read_service)
    monkeypatch.setattr(commands, "ControlledSheetsService", _controlled_service)


def _preview(config, db):
    with redirect_stdout(io.StringIO()):
        return run_sheet_row_repair(config, db, scope="all")


def _apply(config, db, plan, *, ids=None, digest=None, journal=None):
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        payload = run_sheet_row_repair(
            config,
            db,
            scope="all",
            apply=True,
            approval_hash=plan["plan_sha256"] if digest is None else digest,
            approve_file_ids=list(ids if ids is not None else [i["file_id"] for i in plan["items"]]),
            journal_path=journal,
        )
    return payload, buffer.getvalue()


def test_default_resolution_presents_preview_read_only_and_applies_via_the_controlled_writer(
    tmp_path, monkeypatch
):
    config, db, backend = _setup(
        tmp_path, source=SOURCE, sheet_rows=[], headers=LIVE_HEADERS, row_count=3100
    )
    created: dict = {}
    _patch_default_resolution(monkeypatch, backend, created)

    plan = _preview(config, db)

    assert plan["status"] == "preview"
    assert [i["file_id"] for i in plan["items"]] == ["SRC_LIVE_001", "SRC_LIVE_002"]
    assert "read" in created
    assert not hasattr(created["read"], "write_values_raw")
    assert backend.write_count == 0
    # A preview never resolves a write-capable client.
    assert "write" not in created

    journal = tmp_path / "row_recovery.json"
    payload, text = _apply(config, db, plan, journal=journal)

    assert "write" in created, "the approved append must resolve the controlled Sheets service"
    assert isinstance(created["write"], _ControlledSheet)
    assert created["write"].once_calls == 1
    assert created["write"].retrying_calls == 0

    apply_report = payload["apply"]
    assert apply_report["status"] == "applied"
    assert apply_report["counts"]["appended"] == 2
    assert apply_report["verification"]["verified"] == {"SRC_LIVE_001": 2, "SRC_LIVE_002": 3}
    assert apply_report["verification"]["write_requests"] == 1
    assert apply_report["verification"]["retried"] is False
    assert apply_report["verification"]["write_transport"] == "single_attempt"
    assert apply_report["verification"]["header_unchanged"] is True
    assert apply_report["wrote"] is True

    # Exactly one append, exactly one row per exact ID, on the correct rows only.
    assert backend.write_count == 1
    assert backend.writes[0]["range"] == "'Tracks'!A2:O3"
    appended = [row for row in backend.rows if len(row) > 14 and str(row[14]).strip()]
    assert [row[14] for row in appended] == ["SRC_LIVE_001", "SRC_LIVE_002"]
    assert appended[0][0] == "Artist One - Alpha.flac"
    assert appended[0][13] == ""  # no Drive URL source: blank, never invented

    # The durable journal carries the same single-attempt record.
    assert journal.is_file()
    saved = json.loads(journal.read_text(encoding="utf-8"))
    assert saved["status"] == "applied"
    assert saved["wrote"] is True
    assert saved["write_transport"] == "single_attempt"
    assert set(saved["items"]) == {"SRC_LIVE_001", "SRC_LIVE_002"}
    assert "single_attempt" in text
    assert "Rows appended:              2" in text


def test_executor_still_refuses_a_service_without_the_controlled_write(tmp_path, monkeypatch):
    config, db, backend = _setup(
        tmp_path, source=SOURCE, sheet_rows=[], headers=LIVE_HEADERS, row_count=3100
    )
    created: dict = {}
    _patch_default_resolution(monkeypatch, backend, created)
    plan = _preview(config, db)

    read_only = _ReadOnlySheet(backend)
    with pytest.raises(RuntimeError, match="controlled Sheets service"):
        execute_row_recovery_plan(
            config,
            db,
            read_only,
            plan,
            plan["plan_sha256"],
            approve_file_ids=[i["file_id"] for i in plan["items"]],
            journal_path=str(tmp_path / "j.json"),
        )
    assert backend.write_count == 0
    assert not (tmp_path / "j.json").is_file()


def test_dry_run_apply_never_resolves_or_calls_a_writer(tmp_path, monkeypatch):
    config, db, backend = _setup(
        tmp_path, source=SOURCE, sheet_rows=[], headers=LIVE_HEADERS, row_count=3100
    )
    created: dict = {}
    _patch_default_resolution(monkeypatch, backend, created)
    plan = _preview(config, db)

    config.set("DRY_RUN", "True")
    with pytest.raises(RuntimeError, match="DRY_RUN is enabled"):
        _apply(config, db, plan, journal=tmp_path / "dry.json")

    assert "write" not in created
    assert backend.write_count == 0
    assert not (tmp_path / "dry.json").is_file()


def test_missing_approval_digest_or_id_set_can_never_write(tmp_path, monkeypatch):
    config, db, backend = _setup(
        tmp_path, source=SOURCE, sheet_rows=[], headers=LIVE_HEADERS, row_count=3100
    )
    created: dict = {}
    _patch_default_resolution(monkeypatch, backend, created)
    plan = _preview(config, db)
    ids = [i["file_id"] for i in plan["items"]]
    journal = tmp_path / "refused.json"

    # A missing journal and a missing digest are refused before any service is resolved.
    with pytest.raises(RuntimeError, match="--journal"):
        _apply(config, db, plan, journal=None)
    with pytest.raises(RuntimeError, match="--approval-hash"):
        _apply(config, db, plan, digest="", journal=journal)
    assert "write" not in created

    # One ID short, an unknown extra ID, and a wrong digest each refuse without writing.
    with pytest.raises(RuntimeError, match="approvals must name exactly the planned IDs"):
        _apply(config, db, plan, ids=ids[:1], journal=journal)
    with pytest.raises(RuntimeError, match="approvals must name exactly the planned IDs"):
        _apply(config, db, plan, ids=ids + ["SRC_UNKNOWN_999"], journal=journal)
    with pytest.raises(RuntimeError, match="does not match the approved plan digest"):
        _apply(config, db, plan, digest="0" * 64, journal=journal)

    assert created["write"].once_calls == 0
    assert created["write"].retrying_calls == 0
    assert backend.write_count == 0
    assert not journal.is_file()


def test_single_attempt_writer_does_not_ask_the_client_to_retry():
    """The executor's one-attempt claim depends on the transport, so pin both behaviours."""
    calls = []

    class _Request:
        def execute(self, **kwargs):
            calls.append(kwargs)
            return {"updatedRows": 1}

    class _Values:
        def update(self, **_kwargs):
            return _Request()

    class _Spreadsheets:
        def values(self):
            return _Values()

    class _Service:
        def spreadsheets(self):
            return _Spreadsheets()

    service = ControlledSheetsService.__new__(ControlledSheetsService)
    service.service = _Service()

    service.write_values_raw("sid", "'Tracks'!A3:O3", [["x"]])
    service.write_values_raw_once("sid", "'Tracks'!A3:O3", [["x"]])

    assert calls == [{"num_retries": 3}, {}]
