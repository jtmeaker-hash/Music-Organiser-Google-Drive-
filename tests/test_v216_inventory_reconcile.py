"""v2.1.6 P1A: read-only source/destination membership reconciliation.

Every case runs against an in-memory Drive double. The double raises if any mutation method is
called, so a passing test also proves the reconciler never writes.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from musicvault.config import Config
from musicvault.core.inventory_reconcile import classify_source_membership
from musicvault.db import Database
from musicvault.models import Track, TrackMetadata

SRC = "SRC_ROOT"
VAULT = "VAULT_ROOT"
FOLDER_MIME = "application/vnd.google-apps.folder"
AUDIO_MIME = "audio/flac"


class FakeHttpError(Exception):
    def __init__(self, status: int, message: str = "drive error"):
        super().__init__(message)
        self.resp = SimpleNamespace(status=status)


class _Exec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, num_retries: int = 0):
        return self._fn()


class _Files:
    def __init__(self, drive: "FakeDrive"):
        self.drive = drive

    def list(self, **kwargs):
        query = str(kwargs.get("q") or "")
        match = re.search(r"'([^']+)' in parents", query)
        folder_id = match.group(1) if match else ""
        token = kwargs.get("pageToken")

        def _run():
            return self.drive.page(folder_id, token)

        return _Exec(_run)


class _Service:
    def __init__(self, drive: "FakeDrive"):
        self.drive = drive

    def files(self):
        return _Files(self.drive)


class FakeDrive:
    """Tree-backed Drive double with real pagination and mutation guards."""

    def __init__(self, tree, *, page_size=2, inspect_errors=None, fail_listing=(), extra_files=None):
        self.tree = tree
        self.page_size = page_size
        self.inspect_errors = dict(inspect_errors or {})
        self.fail_listing = set(fail_listing)
        self.extra_files = dict(extra_files or {})
        self.service = _Service(self)
        self.list_calls = []
        self.mutations = []
        self.pages_served = 0

    # ---- listing ---------------------------------------------------------
    def page(self, folder_id, token):
        if folder_id in self.fail_listing:
            raise FakeHttpError(500, f"listing failed for {folder_id}")
        self.list_calls.append((folder_id, token))
        self.pages_served += 1
        entries = list(self.tree.get(folder_id) or [])
        start = int(token) if token else 0
        chunk = entries[start : start + self.page_size]
        next_token = str(start + self.page_size) if start + self.page_size < len(entries) else None
        return {"files": chunk, "nextPageToken": next_token}

    # Wrapper fallbacks, used only when a double has no `.service.files`.
    def list_audio_children(self, parent_id):
        return [
            item
            for item in (self.tree.get(parent_id) or [])
            if item.get("mimeType") != FOLDER_MIME
        ]

    def get_children_folders(self, parent_id):
        found = {}
        for item in self.tree.get(parent_id) or []:
            if item.get("mimeType") == FOLDER_MIME:
                found.setdefault(item["name"], []).append(item["id"])
        return found

    # ---- metadata --------------------------------------------------------
    def inspect_file(self, file_id):
        if file_id in self.inspect_errors:
            raise self.inspect_errors[file_id]
        for entries in self.tree.values():
            for item in entries:
                if item.get("id") == file_id:
                    return {
                        "id": file_id,
                        "name": item.get("name", ""),
                        "parents": list(item.get("parents") or []),
                        "mimeType": item.get("mimeType", ""),
                        "trashed": bool(item.get("trashed")),
                    }
        if file_id in self.extra_files:
            return dict(self.extra_files[file_id])
        raise FakeHttpError(404, f"file not found: {file_id}")

    # ---- mutation guards -------------------------------------------------
    def move_file(self, *args, **kwargs):
        self.mutations.append("move_file")
        raise AssertionError("reconciliation must never move a file")

    def ensure_folder(self, *args, **kwargs):
        self.mutations.append("ensure_folder")
        raise AssertionError("reconciliation must never create a folder")

    def update_file(self, *args, **kwargs):
        self.mutations.append("update_file")
        raise AssertionError("reconciliation must never update a file")


def _audio(file_id, parents, name=None, mime=AUDIO_MIME):
    return {"id": file_id, "name": name or f"{file_id}.flac", "mimeType": mime, "parents": list(parents)}


def _folder(file_id, parents, name=None):
    return {"id": file_id, "name": name or file_id, "mimeType": FOLDER_MIME, "parents": list(parents)}


def _config(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_FOLDER_ID", SRC)
    monkeypatch.setenv("VAULT_FOLDER_ID", VAULT)
    return Config(tmp_path)


def _seed(db, file_ids):
    for fid in file_ids:
        db.save_track(
            Track(
                fid,
                f"{fid}.flac",
                is_live_source=True,
                configured_source_id=SRC,
                metadata=TrackMetadata(version="v1", artist="Artist", title=fid),
            )
        )


def _tree():
    return {
        SRC: [
            _audio("A1", [SRC, "OTHER_PARENT"]),
            _audio("A2", [SRC]),
            _folder("SRC_DEEP", [SRC], "Nested"),
            {"id": "ART", "name": "cover.jpg", "mimeType": "image/jpeg", "parents": [SRC]},
            _audio("LISTED_ONLY", [SRC]),
        ],
        "SRC_DEEP": [_audio("N1", ["SRC_DEEP"])],
        VAULT: [_folder("V_PARENT", [VAULT], "Hardstyle")],
        "V_PARENT": [_audio("VAULT_FILE", ["V_PARENT"])],
    }


def test_counts_reconcile_and_each_classification_is_evidence_based(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    inventory = ["A1", "A2", "N1", "VAULT_FILE", "UN1", "UN2", "UN3", "UN4", "UN5", "UN6"]
    _seed(db, inventory)

    extra = {
        "UN1": {"id": "UN1", "name": "UN1.flac", "parents": [SRC], "mimeType": AUDIO_MIME, "trashed": True},
        "UN4": {"id": "UN4", "name": "UN4.pdf", "parents": [SRC], "mimeType": "application/pdf", "trashed": False},
        "UN5": {"id": "UN5", "name": "UN5.flac", "parents": ["SOMEWHERE_ELSE"], "mimeType": AUDIO_MIME, "trashed": False},
    }
    drive = FakeDrive(
        _tree(),
        inspect_errors={
            "UN2": FakeHttpError(404),
            "UN3": FakeHttpError(403),
            "UN6": RuntimeError("transport reset"),
        },
        extra_files=extra,
    )

    report = classify_source_membership(db, config, drive, sample_limit=50)

    counts = report["counts"]
    assert counts["inventory_source_tracks"] == 10
    assert counts["direct_listing_audio_items"] == 3  # A1, A2, LISTED_ONLY (not cover.jpg)
    assert counts["matched_direct"] == 2
    assert counts["matched_recursive_only"] == 1  # N1
    # Not a direct child: N1 (recursive only), VAULT_FILE and the six UN ids.
    assert counts["inventory_not_listed_total"] == 8
    assert counts["matched_direct"] + counts["inventory_not_listed_total"] == counts["inventory_source_tracks"]
    assert counts["reconciled"] is True
    assert counts["listed_not_in_inventory_total"] == 1

    by_id = {row["file_id"]: row for row in report["items"]}
    assert by_id["N1"]["classification"] == "matched_recursive_only"
    assert counts["sampled_classifications"]["matched_recursive_only"] == 1
    assert by_id["VAULT_FILE"]["classification"] == "elsewhere_under_vault"
    assert by_id["UN1"]["classification"] == "trashed"
    assert by_id["UN2"]["classification"] == "inaccessible"
    assert by_id["UN2"]["evidence"]["reason"] == "not_found"
    assert by_id["UN2"]["evidence"]["http_status"] == 404
    assert by_id["UN3"]["classification"] == "inaccessible"
    assert by_id["UN3"]["evidence"]["reason"] == "forbidden"
    assert by_id["UN4"]["classification"] == "non_audio_or_filtered"
    assert by_id["UN5"]["classification"] == "unknown"
    assert by_id["UN5"]["evidence"]["reason"] == "parents_outside_known_roots"
    assert by_id["UN6"]["classification"] == "unknown"
    assert by_id["UN6"]["evidence"]["reason"] == "inspect_error"
    assert counts["sampled_classifications"]["unknown"] == 2

    # A 404 is never rewritten as deletion anywhere in the payload.
    assert "deleted" not in str(report).lower()
    assert report["move_authorized"] is False and report["executable"] is False
    assert report["write_performed"] is False
    assert drive.mutations == []


def test_listed_but_not_inventoried_rows_are_reported(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    _seed(db, ["A1"])

    report = classify_source_membership(db, config, FakeDrive(_tree()))
    rows = {row["file_id"]: row for row in report["listed_not_in_inventory"]}
    assert set(rows) == {"A2", "LISTED_ONLY"}
    assert rows["A2"]["classification"] == "not_in_inventory"
    assert rows["A2"]["evidence"]["reason"] == "listed_by_drive_but_not_present_in_stored_inventory"
    assert report["counts"]["listed_not_in_inventory_total"] == 2


def test_samples_are_capped_but_counts_cover_every_id(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    ids = [f"UN{i}" for i in range(9)]
    _seed(db, ids)

    report = classify_source_membership(db, config, FakeDrive({SRC: [], VAULT: []}), sample_limit=3)
    assert report["counts"]["inventory_not_listed_total"] == 9
    assert report["counts"]["sampled_unmatched"] == 3
    assert len(report["items"]) == 3
    assert report["counts"]["reconciled"] is True


def test_pagination_is_followed_and_pages_are_counted(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    _seed(db, ["A1"])

    tree = {SRC: [_audio(f"P{i}", [SRC]) for i in range(5)], VAULT: []}
    drive = FakeDrive(tree, page_size=2)
    report = classify_source_membership(db, config, drive)

    assert report["counts"]["direct_listing_audio_items"] == 5
    assert report["roots"]["direct_pages_fetched"] == 3
    assert report["roots"]["direct_pagination_exposed"] is True
    # The recursive walk re-lists the root, so it also made three pages.
    assert report["roots"]["recursive_source_walk"]["pages_fetched"] == 3


def test_repeated_page_token_fails_closed_as_an_error(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    _seed(db, ["A1"])

    class LoopingService:
        def files(self):
            class Files:
                def list(self, **kwargs):
                    class Exec:
                        def execute(self, num_retries=0):
                            return {"files": [], "nextPageToken": "same-token"}

                    return Exec()

            return Files()

    drive = FakeDrive({SRC: [], VAULT: []})
    drive.service = LoopingService()
    report = classify_source_membership(db, config, drive)

    assert any("repeated a listing page token" in (e["error"] or "") for e in report["listing_errors"])
    assert report["counts"]["direct_listing_audio_items"] == 0
    assert report["counts"]["reconciled"] is True


def test_incomplete_listing_is_unknown_not_absence(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    _seed(db, ["N1"])

    tree = _tree()
    drive = FakeDrive(tree, fail_listing={"SRC_DEEP"})
    report = classify_source_membership(db, config, drive)

    assert any(err["folder_id"] == "SRC_DEEP" for err in report["listing_errors"])
    row = {r["file_id"]: r for r in report["items"]}["N1"]
    # Its parent is under the source tree but no page returned it: unknown, not "deleted".
    assert row["classification"] == "unknown"
    assert row["evidence"]["reason"] == "parent_under_source_but_not_listed"


def test_output_is_deterministic_for_identical_input(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    _seed(db, ["A1", "UN1", "UN2"])

    first = classify_source_membership(db, config, FakeDrive(_tree()))
    second = classify_source_membership(db, config, FakeDrive(_tree()))
    first.pop("created_utc")
    second.pop("created_utc")
    assert first == second


def test_roots_are_required_and_must_differ(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    drive = FakeDrive({SRC: [], VAULT: []})
    with pytest.raises(ValueError):
        classify_source_membership(db, config, drive, sample_limit=0)

    same_root = SimpleNamespace(source_folder_id=SRC, vault_folder_id=SRC)
    with pytest.raises(ValueError):
        classify_source_membership(db, same_root, drive)


def test_wrapper_fallback_works_without_a_service_resource(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    db = Database(config.db_path)
    _seed(db, ["A1", "N1"])

    drive = FakeDrive(_tree())
    drive.service = None  # forces list_audio_children/get_children_folders
    report = classify_source_membership(db, config, drive)

    assert report["counts"]["matched_direct"] == 1
    assert report["roots"]["direct_pagination_exposed"] is False
    assert any("pagination_not_exposed" in (e["error"] or "") for e in report["listing_errors"])
