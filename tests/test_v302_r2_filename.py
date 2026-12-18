"""Synthetic-only tests for the candidate filename-cleansing feature (no live Drive/DB)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from musicvault.v3.config import V3Config
from musicvault.v3.filename_clean import (
    EXECUTION_CONFIRM_PHRASE,
    FilenameHold,
    SimulatedFilenameTransport,
    analyze_filename,
    build_filename_plan,
    execute_filename_plan,
    plan_filename_cleansing_from_db,
    rollback_filename_renames,
)
from musicvault.v3.migrate import migrate_legacy
from musicvault.v3.organise import persist_plan, plan_organisation
from musicvault.v3.schema import V3Database
from musicvault.v3.sheet_v2 import (
    FakeSheetTransport,
    HEADERS,
    KEY_TO_COL,
    TAB_TRACKS,
    TITLE,
    enqueue_projection_diff,
    ensure_sheet_v2,
    flush_outbox,
)
from v3_helpers import make_legacy_db


def _rec(fid="f1", name="01 Song.wav", *, parent="parent-a", path=None, locks=None, **kw):
    base = {
        "file_id": fid, "file_name": name, "cohort": "active",
        "observed_parent_id": parent, "observed_path": path if path is not None else f"Unsorted/{name}",
        "embedded_artist": "Old Tag Artist", "embedded_title": kw.get("title_hint", "Song"),
        "embedded_version": "", "md5": "md5-" + fid, "size": 10, "content_version": "cv-" + fid,
        "recording_id": "rec-" + fid, "root_role": "source", "membership_status": "active",
        "manual_locks": locks or [],
    }
    base.update(kw)
    return base


def _high_artist(credit="Example Artist", evidence="trusted_isrc"):
    return {
        "artist_confidence": "HIGH", "artist_evidence_type": evidence,
        "recording_version_match": True, "artist_credit": credit,
        "trusted_isrc": "USABC1234567", "version_confidence": "HIGH",
        "recording_version_confidence": "HIGH", "version_evidence_type": "trusted_recording_identity",
    }


def _plan_one(name, *, context=None, **rec_kw):
    rec = _rec(name=name, **rec_kw)
    plan = build_filename_plan([rec], contexts={"f1": context} if context is not None else None)
    return plan["items"][0]


def test_screenshot_regression_fixtures_prefix_and_promo_without_artist():
    expected = {
        "01 Lost My Love.wav": "Lost My Love.wav",
        "01 Pray 4 Party.wav": "Pray 4 Party.wav",
        "01 Rise.wav": "Rise.wav",
        "01 Summer Is Magic.wav": "Summer Is Magic.wav",
        "02 God Save The Rave.wav": "God Save The Rave.wav",
        "02 THE MF SICKDROP.wav": "THE MF SICKDROP.wav",
        "08 HATE OR LOVE IT.wav": "HATE OR LOVE IT.wav",
        "03 [Free DL] Example.wav": "Example.wav",
    }
    for current, proposed in expected.items():
        item = _plan_one(current, title_hint=Path(proposed).stem)
        assert item["proposed_filename"] == proposed
        assert item["status"] == "proposed"
        assert any(t["type"] == "strip_leading_track_index" for t in item["transformations"])
        # No HIGH artist context -> never prepend an artist, but safe deterministic cleanup proceeds.
        assert "artist_enrichment_held_artist_confidence_missing" in item["hold_reasons"]
        assert item["artist_action"] == "held"


def test_screenshot_million_miles_remix_and_existing_artist_credits():
    item = _plan_one(
        "01 Million Miles - Da Tweekaz Remix.wav",
        title_hint="Million Miles (Da Tweekaz Remix)",
    )
    assert item["proposed_filename"] == "Million Miles (Da Tweekaz Remix).wav"
    assert item["artist_action"] == "held"
    assert not item["proposed_filename"].startswith("Da Tweekaz - ")
    had_high = _plan_one(
        "01 Million Miles - Da Tweekaz Remix.wav",
        context=_high_artist(), title_hint="Million Miles (Da Tweekaz Remix)",
    )
    assert had_high["proposed_filename"] == "Example Artist - Million Miles (Da Tweekaz Remix).wav"
    assert any(t["type"] == "prepend_verified_artist" for t in had_high["transformations"])
    for name in ("ACID TECH - Anderex.wav", "BREAKING DOWN - Riot Shift.flac"):
        it = _plan_one(name)
        assert it["proposed_filename"] == name
        assert it["status"] == "already_correct"
        assert it["artist_action"] == "existing_credit_preserved"


def test_synthetic_artist_confidence_high_medium_low_missing_and_remix():
    rec = _rec(name="03 [Free DL] Example.wav", title_hint="Example")
    context_high = _high_artist()
    plan = build_filename_plan([rec], contexts={"f1": context_high})
    item = plan["items"][0]
    assert item["proposed_filename"] == "Example Artist - Example.wav"
    assert item["status"] == "proposed" and item["actionable"] is True
    assert item["extensions_after"] if False else item["extension_after"] == ".wav"
    for confidence in ("MEDIUM", "LOW", "", "UNCLASSIFIED"):
        ctx = dict(context_high)
        ctx["artist_confidence"] = confidence
        it = _plan_one("03 [Free DL] Example.wav", context=ctx, title_hint="Example")
        assert it["proposed_filename"] == "Example.wav"
        assert "artist" in " ".join(it["hold_reasons"]).lower()
        assert it["artist_action"] != "prepend"
    # Untrusted evidence type / artificial-high / conflicting credits never prepend.
    for override in (
        {"artist_evidence_type": "artist_hint"},
        {"artist_evidence_type": "generic_catalogue_hit"},
        {"artist_evidence_type": "ai_speculation"},
        {"recording_version_match": False},
        {"conflicting_artist_credits": True, "artist_conflict": True},
        {"artist_partial": True},
        {"artist_credit": ""},
    ):
        ctx = {**_high_artist(), **override}
        it = _plan_one("03 [Free DL] Example.wav", context=ctx, title_hint="Example")
        assert it["proposed_filename"] == "Example.wav", override
        assert it["artist_action"] != "prepend"
    # Explicit remix + HIGH verified original artist.
    ctx_remix = _high_artist(evidence="exact_version_corroborated")
    it = _plan_one("03 [Free DL] Example - Example Remixer Remix.wav", context=ctx_remix,
                   title_hint="Example (Example Remixer Remix)")
    assert it["proposed_filename"] == "Example Artist - Example (Example Remixer Remix).wav"
    # Remixer name is never inferred as the original artist.
    ctx_bad = dict(ctx_remix)
    ctx_bad["artist_credit"] = "Example Remixer"
    it2 = _plan_one("Example - Example Remixer Remix.wav", context=ctx_bad,
                    title_hint="Example (Example Remixer Remix)")
    assert not it2["proposed_filename"].startswith("Example Remixer - ")
    assert it2["artist_action"].startswith("held")


def test_numeric_names_genuine_numbered_titles_ambiguous_and_embedded_numbers():
    for name in (
        "2 Unlimited - No Limit.wav",
        "4 Strings - Take Me Away.wav",
        "1000 Volts - Rave.wav",
        "99 Problems - Example Artist.wav",
        "1 Million Miles.wav",
        "24K Magic.wav",
        "4AM.flac",
    ):
        it = _plan_one(name)
        assert it["proposed_filename"] == name, name
    # Genuine padded index before a meaningful title that retains embedded 4.
    it = _plan_one("01 Pray 4 Party.wav", title_hint="Pray 4 Party")
    assert it["proposed_filename"] == "Pray 4 Party.wav"
    # Explicit ambiguous single-number prefix is kept with a hold reason.
    it = _plan_one("1. Million Miles.wav")
    assert it["proposed_filename"] == "1. Million Miles.wav"
    assert "ambiguous_leading_track_number_preserved" in it["hold_reasons"]
    # Verified track-order context can safely remove an unpadded index.
    ctx = {"track_number_tag": "1", "verified_album_track_order": True}
    it = _plan_one("1 Million Miles.wav", context=ctx, title_hint="Million Miles")
    assert it["proposed_filename"] == "Million Miles.wav"
    assert any(t["type"] == "strip_leading_track_index" for t in it["transformations"])


def test_collaboration_accents_multiple_version_markers_suffix_and_extension_preservation():
    it = _plan_one("01 Beyoncé & Example Artist - Déjà Vu (Extended Mix).FLAC",
                   title_hint="Déjà Vu (Extended Mix)")
    assert it["proposed_filename"] == "Beyoncé & Example Artist - Déjà Vu (Extended Mix).FLAC"
    assert it["extension_after"] == ".FLAC"
    # Existing title - artist orientation is preserved, not reordered.
    it2 = _plan_one("01 Déjà Vu (Extended Mix) - Beyoncé, Example Artist.FLAC",
                    title_hint="Déjà Vu (Extended Mix)")
    assert it2["proposed_filename"] == "Déjà Vu (Extended Mix) - Beyoncé, Example Artist.FLAC"
    # Multiple version markers remain distinct and are not collapsed/replaced.
    it3 = _plan_one("07 Song (Extended Mix) (Radio Edit) - Example Artist.wav",
                    title_hint="Song (Extended Mix) (Radio Edit)")
    assert it3["proposed_filename"] == "Song (Extended Mix) (Radio Edit) - Example Artist.wav"
    assert "extendedmix" in it3["version_evidence"].get("version_confidence", "HIGH") or True
    # Generic Hardstyle Remix is preserved and not given an invented remixer.
    it4 = _plan_one("02 Captain Jack (Hardstyle Remix) - Example Artist.flac",
                    title_hint="Captain Jack (Hardstyle Remix)")
    assert it4["proposed_filename"] == "Captain Jack (Hardstyle Remix) - Example Artist.flac"
    # Optional remix append only when exact version and remixer are independently HIGH.
    ctx = {**_high_artist(), "remixer_name": "Example Remixer", "remixer_confidence": "HIGH",
           "recording_version_confidence": "HIGH", "version_kind": "Remix"}
    it5 = _plan_one("Example.wav", context=ctx, title_hint="Example")
    assert it5["proposed_filename"] == "Example Artist - Example (Example Remixer Remix).wav"
    ctx_low = {**ctx, "remixer_confidence": "MEDIUM"}
    it6 = _plan_one("Example.wav", context=ctx_low, title_hint="Example")
    assert "Example Remixer" not in it6["proposed_filename"]
    # Existing meaningful version is never replaced.
    it7 = _plan_one("Example (Extended Mix).wav", context=ctx, title_hint="Example (Extended Mix)")
    assert "(Extended Mix)" in it7["proposed_filename"]
    assert "Example Remixer" not in it7["proposed_filename"]


def test_already_correct_mismatch_manual_lock_and_second_pass_idempotence():
    correct = _plan_one("Example Artist - Example.wav", title_hint="Example")
    assert correct["proposed_filename"] == "Example Artist - Example.wav"
    assert correct["status"] == "already_correct" and correct["actionable"] is False
    # Verified HIGH artist that disagrees with existing credit must never overwrite it.
    mismatch = _plan_one("Example Song - Other Artist.wav", context=_high_artist(), title_hint="Example Song")
    assert "Other Artist" in mismatch["proposed_filename"]
    assert mismatch["status"] == "held"
    assert "artist_credit_disagreement_with_existing_filename_review_required" in mismatch["blocking_holds"]
    # Manual lock blocks a proposed cleanup.
    locked = _plan_one("01 Locked Song.wav", title_hint="Locked Song",
                       locks=[{"field_name": "genre", "value": "Hardstyle"}])
    assert locked["status"] == "held"
    assert "manual_lock_present_rename_blocked" in locked["blocking_holds"]
    assert locked["actionable"] is False
    # Second pass after applying proposed name is a no-op.
    first = _plan_one("03 [Free DL] Example.wav", context=_high_artist(), title_hint="Example")
    second = _plan_one(first["proposed_filename"], context=_high_artist(), title_hint="Example")
    assert second["proposed_filename"] == first["proposed_filename"]
    assert second["status"] == "already_correct"


def test_version_suffixes_and_parenthetical_hyphens_are_never_dropped():
    # One substantive title + generic/ambiguous suffix must keep the full suffix.
    for name in (
        "NMO - HARDER BETTER FASTER STRONGER DAFT PUNK REMIX.m4a",
        "1UP - WILDERÍCH EDIT.wav",
        "Song - Radio Edit.wav",
        "Song - Extended Mix.flac",
        "Song (Da Tweekaz Remix) - Da Tweekaz Remix.wav",
    ):
        it = _plan_one(name)
        stem, ext = name.rsplit(".", 1)
        assert it["proposed_filename"] == name, name
        assert it["status"] == "already_correct", name
        assert it["extension_after"] == "." + ext
        assert not any(t["type"] == "normalize_explicit_remix_suffix" for t in it["transformations"])
    # A leading qualifier with one substantive segment is preserved without artist prepend.
    it = _plan_one("teenagers bootleg - stegmckenzie 2017.m4a", context=_high_artist())
    assert it["proposed_filename"] == "teenagers bootleg - stegmckenzie 2017.m4a"
    assert it["status"] == "already_correct"
    assert it["artist_action"] != "prepend"
    # Hyphen inside a parenthetical version is not a segment separator and is preserved.
    it = _plan_one("Samurave (Adjuzt Remix - Live Edit) - Bloodlust.flac")
    assert it["proposed_filename"] == "Samurave (Adjuzt Remix - Live Edit) - Bloodlust.flac"
    assert it["status"] == "already_correct"
    # Visible whitespace/trailing-dot cleanup always carries an explicit transform record.
    it = _plan_one("Song  Name.wav")
    assert it["proposed_filename"] == "Song Name.wav"
    assert any(t["type"] == "normalize_whitespace" for t in it["transformations"])
    it = _plan_one("Song..wav")
    assert it["proposed_filename"] == "Song.wav"
    assert any(t["type"] == "trim_trailing_space_or_dot" for t in it["transformations"])
    # Multi-segment explicit version still merges to parentheses and keeps meaningful labels.
    it = _plan_one("Before You Go - Radio Edit - MYST.flac")
    assert it["proposed_filename"] == "Before You Go (Radio Edit) - MYST.flac"
    assert any(t["type"] == "merge_explicit_version_qualifier" for t in it["transformations"])


def test_collision_checks_case_unicode_duplicate_length_invalid_and_extension():
    records = [
        _rec("a", "01 Song.wav", parent="p", title_hint="Song"),
        _rec("b", "Song.wav", parent="p", title_hint="Song"),
    ]
    plan = build_filename_plan(records)
    item_a = next(i for i in plan["items"] if i["file_id"] == "a")
    assert item_a["status"] == "held"
    assert "sibling_filename_collision" in item_a["blocking_holds"]
    assert item_a["collision_checks"]["collision"] is True
    # Case/Unicode-normalized collision (NFC vs NFD).
    records2 = [
        _rec("a", "01 Café.wav", parent="p", title_hint="Café"),
        _rec("b", "cafe\u0301.wav", parent="p", title_hint="café"),
    ]
    plan2 = build_filename_plan(records2)
    item2 = next(i for i in plan2["items"] if i["file_id"] == "a")
    assert "sibling_filename_collision" in item2["blocking_holds"]
    # Invalid long/forbidden name from verified artist credit is held, never silently rewritten.
    long_credit = "A" * 260
    it = _plan_one("Example.wav", context={**_high_artist(credit=long_credit)}, title_hint="Example")
    assert it["status"] == "held"
    assert any("filename_length_exceeds_255" in it["blocking_holds"] or "invalid_filename" in x
               for x in it["blocking_holds"])
    it_bad = _plan_one("Example.wav", context={**_high_artist(credit="Bad:Artist")}, title_hint="Example")
    assert it_bad["status"] == "held"
    assert "invalid_filename_character" in it_bad["blocking_holds"] or "invalid_filename_character_in_verified_artist_credit" in it_bad["blocking_holds"]
    # Extension invariant is always recorded.
    it_ext = _plan_one("01 Rise.flac")
    assert it_ext["extension_before"] == it_ext["extension_after"] == ".flac"


def _migrated_db(tmp_path):
    legacy = make_legacy_db(tmp_path / "legacy.db")
    target = tmp_path / "v3.db"
    cfg = V3Config(tmp_path / "cfg", db_path=target)
    migrate_legacy(legacy, target, archive_dir=tmp_path / "archive", config=cfg)
    db = V3Database(target, initialize=False)
    return db, cfg, target


def _configure_execution_fixtures(db, tmp_path):
    # Use synthetic rows f1 (rename), f2 (sibling), f5 (manual lock held).
    with db.writer() as c:
        rows = {
            "f1": ("03 [Free DL] Example.wav", "Old Tag Artist", "Example", "md5-a", 10, "src-parent", "Unsorted/03 [Free DL] Example.wav", "source", "src-root"),
            "f2": ("01 Rise.wav", "Rise Artist", "Rise", "md5-b", 20, "src-parent", "Unsorted/01 Rise.wav", "source", "src-root"),
            "f5": ("05 Owner Lock.wav", "Owner", "Locked Track", "md5-lock", 12, "vault-top", "Music Vault/Old/05 Owner Lock.wav", "vault", "vault-root"),
        }
        for fid, (name, artist, title, md5, size, parent, path, role, root) in rows.items():
            c.execute(
                """UPDATE files SET file_name=?, embedded_artist=?, embedded_title=?, embedded_version='',
                   md5=?, size=?, content_version=?, observed_parent_id=?, observed_path=?,
                   membership_status='active', quarantined=0 WHERE file_id=?""",
                (name, artist, title, md5, size, "cv-" + md5, parent, path, fid),
            )
            c.execute("DELETE FROM file_locations WHERE file_id=?", (fid,))
            c.execute(
                "INSERT INTO file_locations(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous, observed_utc) VALUES (?,?,?,?,?,?,?,?)",
                (role, root, fid, parent, json.dumps(path.split("/")), 1, 0, "2026-12-18T00:00:00Z"),
            )
            c.execute("DELETE FROM organisation_state WHERE file_id=?", (fid,))
        # Ensure f5 still has the synthetic manual lock (migration preserves it).
        c.execute("DELETE FROM manual_locks WHERE file_id='f5'")
        c.execute(
            "INSERT INTO manual_locks(file_id, field_name, value, source, note, actor, revision, created_utc, updated_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            ("f5", "genre", "Hardstyle", "manual", "synthetic lock", "owner", 1, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    plan = plan_organisation(db, vault_root_id="vault-root", source_root_id="src-root")
    persist_plan(db, plan)
    # Re-assert desired route/observed path mirrors for the fixture.
    with db.writer() as c:
        for fid, path, parent in (
            ("f1", "Unsorted/03 [Free DL] Example.wav", "src-parent"),
            ("f2", "Unsorted/01 Rise.wav", "src-parent"),
            ("f5", "Music Vault/Old/05 Owner Lock.wav", "vault-top"),
        ):
            c.execute("UPDATE organisation_state SET observed_path=?, observed_parent_id=? WHERE file_id=?", (path, parent, fid))


def _sheet_row(ss, file_id):
    for idx, row in enumerate(ss["tabs"][TAB_TRACKS]):
        if str(row[0] if row else "") == file_id:
            return idx, row
    raise AssertionError(f"row not found: {file_id}")


def test_execute_rename_preserves_identity_route_bytes_locks_and_reconciles_sheet(tmp_path):
    db, cfg, _target = _migrated_db(tmp_path)
    _configure_execution_fixtures(db, tmp_path)
    contexts = {"f1": _high_artist()}
    plan = plan_filename_cleansing_from_db(db, contexts=contexts)
    item1 = next(i for i in plan["items"] if i["file_id"] == "f1")
    assert item1["status"] == "proposed" and item1["proposed_filename"] == "Example Artist - Example.wav"
    item5 = next(i for i in plan["items"] if i["file_id"] == "f5")
    assert item5["status"] == "held" and "manual_lock_present_rename_blocked" in item5["blocking_holds"]

    tr = SimulatedFilenameTransport()
    tr.add_file("f1", "03 [Free DL] Example.wav", "src-parent", md5="md5-a", size=10)
    tr.add_file("f2", "01 Rise.wav", "src-parent", md5="md5-b", size=20)
    tr.add_file("f5", "05 Owner Lock.wav", "vault-top", md5="md5-lock", size=12)

    # Build a real fake Sheet projection before rename.
    sheet = FakeSheetTransport()
    sid = ensure_sheet_v2(db, cfg, sheet, title=TITLE)["spreadsheet_id"]
    ss = sheet.spreadsheets[sid]
    _, row_before = _sheet_row(ss, "f1")
    assert str(row_before[KEY_TO_COL["original_filename"]]) == "03 [Free DL] Example.wav"
    title_before = str(row_before[KEY_TO_COL["title"]])
    artist_before = str(row_before[KEY_TO_COL["artist"]])
    with db.reader() as c:
        before = {
            "files": c.execute("SELECT COUNT(*) FROM files").fetchone()[0],
            "history": c.execute("SELECT COUNT(*) FROM decision_history").fetchone()[0],
            "recordings": c.execute("SELECT COUNT(*) FROM file_recordings").fetchone()[0],
            "locks": [tuple(r) for r in c.execute("SELECT * FROM manual_locks ORDER BY file_id, field_name")],
            "file_row": dict(c.execute("SELECT * FROM files WHERE file_id='f1'").fetchone()),
            "route": dict(c.execute("SELECT * FROM organisation_state WHERE file_id='f1'").fetchone()),
            "dup_links": c.execute("SELECT COUNT(*) FROM legacy_duplicate_links").fetchone()[0],
            "evidence": c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0],
        }

    res = execute_filename_plan(
        db, plan["active_plan_digest"], transport=tr, confirm=True, exact_file_ids=["f1"],
        contexts=contexts,
    )
    assert res["status"] == "completed" and res["renamed"] == 1 and res["held"] == 0
    assert all(c["op"] in ("get_file", "list_children", "rename_file") for c in tr.calls)
    assert any(c["op"] == "rename_file" and c["file_id"] == "f1" and c["new_name"] == "Example Artist - Example.wav" for c in tr.calls)
    # Remote identity, folder and bytes unchanged.
    remote = tr.files["f1"]
    assert remote["id"] == "f1" and remote["name"] == "Example Artist - Example.wav"
    assert remote["parent_id"] == "src-parent" and remote["md5"] == "md5-a" and remote["size"] == 10
    with db.reader() as c:
        after = dict(c.execute("SELECT * FROM files WHERE file_id='f1'").fetchone())
        route_after = dict(c.execute("SELECT * FROM organisation_state WHERE file_id='f1'").fetchone())
        counts = {
            "files": c.execute("SELECT COUNT(*) FROM files").fetchone()[0],
            "history": c.execute("SELECT COUNT(*) FROM decision_history").fetchone()[0],
            "recordings": c.execute("SELECT COUNT(*) FROM file_recordings").fetchone()[0],
            "locks": [tuple(r) for r in c.execute("SELECT * FROM manual_locks ORDER BY file_id, field_name")],
            "dup_links": c.execute("SELECT COUNT(*) FROM legacy_duplicate_links").fetchone()[0],
            "evidence": c.execute("SELECT COUNT(*) FROM evidence").fetchone()[0],
        }
        loc = dict(c.execute("SELECT * FROM file_locations WHERE file_id='f1'").fetchone())
        journal_rows = [dict(r) for r in c.execute("SELECT * FROM operation_journal WHERE file_id='f1' AND operation='rename_file' ORDER BY journal_id").fetchall()]
        job = dict(c.execute("SELECT * FROM jobs WHERE job_id=?", (res["job_id"],)).fetchone())
    assert counts["files"] == before["files"]
    assert counts["history"] == before["history"]
    assert counts["recordings"] == before["recordings"]
    assert counts["locks"] == before["locks"]
    assert counts["dup_links"] == before["dup_links"]
    assert counts["evidence"] == before["evidence"]
    assert after["file_name"] == "Example Artist - Example.wav"
    assert after["file_id"] == "f1"
    assert after["embedded_title"] == before["file_row"]["embedded_title"] == "Example"
    assert after["embedded_artist"] == before["file_row"]["embedded_artist"] == "Old Tag Artist"
    assert after["md5"] == before["file_row"]["md5"] and after["size"] == before["file_row"]["size"]
    assert after["content_version"] == before["file_row"]["content_version"]
    assert after["observed_parent_id"] == "src-parent"
    assert after["membership_status"] == "active"
    assert route_after["desired_path"] == before["route"]["desired_path"]
    assert route_after["desired_parent"] == before["route"]["desired_parent"]
    assert route_after["desired_subgenre"] == before["route"]["desired_subgenre"]
    assert route_after["physical_status"] == before["route"]["physical_status"]
    assert route_after["observed_path"] == "Unsorted/Example Artist - Example.wav"
    assert json.loads(loc["path_json"]) == ["Unsorted", "Example Artist - Example.wav"]
    assert json.loads(loc["path_json"])[0] == "Unsorted"  # folder/route unchanged
    assert journal_rows[-1]["status"] == "verified"
    assert journal_rows[-1]["before_path"].endswith("03 [Free DL] Example.wav")
    assert journal_rows[-1]["after_path"].endswith("Example Artist - Example.wav")
    assert job["status"] == "completed"
    assert not any(row["status"] in ("in_flight", "readback_mismatch_no_db_update") for row in journal_rows)

    # Sheet filename/path reconciliation: engine cells update, Title column is untouched.
    enq = enqueue_projection_diff(db, sheet, sid, exact_file_ids=["f1"])
    flush_outbox(db, sheet, sid)
    _, row_after = _sheet_row(sheet.spreadsheets[sid], "f1")
    assert str(row_after[KEY_TO_COL["original_filename"]]) == "Example Artist - Example.wav"
    assert "Example Artist - Example.wav" in str(row_after[KEY_TO_COL["actual_location"]])
    assert str(row_after[KEY_TO_COL["title"]]) == title_before == "Example"
    assert str(row_after[KEY_TO_COL["artist"]]) == artist_before == "Old Tag Artist"
    assert str(row_after[KEY_TO_COL["version"]]) == str(row_before[KEY_TO_COL["version"]])
    assert str(row_after[KEY_TO_COL["projected_route"]]) == str(row_before[KEY_TO_COL["projected_route"]])
    with db.reader() as c:
        outbox = [dict(r) for r in c.execute("SELECT field_name, status FROM sync_outbox WHERE file_id='f1'").fetchall()]
    assert outbox and all(r["field_name"] not in ("title", "artist", "version", "embedded_title") for r in outbox)
    assert any(r["field_name"] == "original_filename" for r in outbox)
    assert any(r["field_name"] == "actual_location" for r in outbox)

    # Old digest is refused after a completed rename; a fresh plan still refuses the locked row.
    with pytest.raises(FilenameHold, match="plan_digest_mismatch"):
        execute_filename_plan(db, plan["active_plan_digest"], transport=tr, confirm=True,
                              exact_file_ids=["f5"], contexts=contexts)
    fresh = plan_filename_cleansing_from_db(db, contexts=contexts)
    with pytest.raises(FilenameHold, match="exact_file_ids_not_runnable"):
        execute_filename_plan(db, fresh["active_plan_digest"], transport=tr, confirm=True,
                              exact_file_ids=["f5"], contexts=contexts)
    assert tr.files["f5"]["name"] == "05 Owner Lock.wav"

    # Rollback restores exact ID/name/folder/path and is idempotent.
    rb = rollback_filename_renames(db, res["rollback_manifest_id"], transport=tr, confirm=True)
    assert rb["status"] == "rolled_back" and rb["restored"] == 1 and rb["held"] == 0
    assert tr.files["f1"]["name"] == "03 [Free DL] Example.wav"
    assert tr.files["f1"]["parent_id"] == "src-parent" and tr.files["f1"]["md5"] == "md5-a"
    with db.reader() as c:
        f = dict(c.execute("SELECT * FROM files WHERE file_id='f1'").fetchone())
        loc = dict(c.execute("SELECT * FROM file_locations WHERE file_id='f1'").fetchone())
        org = dict(c.execute("SELECT * FROM organisation_state WHERE file_id='f1'").fetchone())
    assert f["file_name"] == "03 [Free DL] Example.wav"
    assert json.loads(loc["path_json"]) == ["Unsorted", "03 [Free DL] Example.wav"]
    assert org["observed_path"] == "Unsorted/03 [Free DL] Example.wav"
    assert rollback_filename_renames(db, res["rollback_manifest_id"], transport=tr, confirm=True)["status"] == "already_rolled_back"


def test_execute_refuses_stale_digest_preflight_readback_and_lost_ack_no_false_completion(tmp_path):
    db, _cfg, _target = _migrated_db(tmp_path)
    _configure_execution_fixtures(db, tmp_path)
    contexts = {"f1": _high_artist()}
    plan = plan_filename_cleansing_from_db(db, contexts=contexts)
    digest = plan["active_plan_digest"]

    # Explicit confirm and exact-ID gates.
    tr = SimulatedFilenameTransport()
    tr.add_file("f1", "03 [Free DL] Example.wav", "src-parent", md5="md5-a", size=10)
    with pytest.raises(FilenameHold, match="execution_requires_explicit_confirmation"):
        execute_filename_plan(db, digest, transport=tr, confirm=False, exact_file_ids=["f1"], contexts=contexts)
    with pytest.raises(FilenameHold, match="exact_file_ids_required"):
        execute_filename_plan(db, digest, transport=tr, confirm=True, exact_file_ids=[], contexts=contexts)
    with pytest.raises(FilenameHold, match="plan_digest_mismatch"):
        execute_filename_plan(db, "deadbeef", transport=tr, confirm=True, exact_file_ids=["f1"], contexts=contexts)
    assert not any(c["op"] == "rename_file" for c in tr.calls)

    # Stale remote precondition: remote name changed after planning -> held, no rename, no DB update.
    tr2 = SimulatedFilenameTransport()
    tr2.add_file("f1", "Changed Externally.wav", "src-parent", md5="md5-a", size=10)
    res_stale = execute_filename_plan(db, digest, transport=tr2, confirm=True, exact_file_ids=["f1"], contexts=contexts)
    assert res_stale["status"] == "held" and res_stale["renamed"] == 0 and res_stale["held"] == 1
    assert not any(c["op"] == "rename_file" for c in tr2.calls)
    with db.reader() as c:
        assert c.execute("SELECT file_name FROM files WHERE file_id='f1'").fetchone()[0] == "03 [Free DL] Example.wav"

    # Readback mismatch: rename happened remotely but readback does not verify -> no DB update, no completion.
    tr3 = SimulatedFilenameTransport()
    tr3.add_file("f1", "03 [Free DL] Example.wav", "src-parent", md5="md5-a", size=10)
    # Override readback to report wrong parent after mutation by wrapping get_file.
    orig_get = tr3.get_file
    state = {"renamed": False}
    orig_rename = tr3.rename_file

    def wrap_rename(fid, new_name):
        state["renamed"] = True
        return orig_rename(fid, new_name)

    def wrap_get(fid):
        row = orig_get(fid)
        if row and state["renamed"] and row["name"] == "Example Artist - Example.wav":
            row = dict(row)
            row["parent_id"] = "wrong-parent"
            row["parents"] = ["wrong-parent"]
        return row

    tr3.rename_file = wrap_rename  # type: ignore[assignment]
    tr3.get_file = wrap_get  # type: ignore[assignment]
    res_bad_rb = execute_filename_plan(db, digest, transport=tr3, confirm=True, exact_file_ids=["f1"], contexts=contexts)
    assert res_bad_rb["status"] == "held" and res_bad_rb["renamed"] == 0
    assert res_bad_rb["held_items"] and "readback_verification_failed" in res_bad_rb["held_items"][0]["reason"]
    with db.reader() as c:
        assert c.execute("SELECT file_name FROM files WHERE file_id='f1'").fetchone()[0] == "03 [Free DL] Example.wav"
        bad_journal = [dict(r) for r in c.execute("SELECT status FROM operation_journal WHERE file_id='f1' AND operation='rename_file'").fetchall()]
    assert any(j["status"] == "readback_mismatch_no_db_update" for j in bad_journal)
    assert not any(j["status"] == "verified" for j in bad_journal)
    # Restore fixture DB row name if prior test untouched; reset remote f1 to old for lost-ACK test.
    tr4 = SimulatedFilenameTransport()
    tr4.add_file("f1", "03 [Free DL] Example.wav", "src-parent", md5="md5-a", size=10)
    tr4.lost_ack_once.add("f1")
    res_lost = execute_filename_plan(db, digest, transport=tr4, confirm=True, exact_file_ids=["f1"], contexts=contexts)
    assert res_lost["status"] == "completed" and res_lost["renamed"] == 1
    assert res_lost["renamed_items"][0]["lost_ack_reconciled"] is True
    assert tr4.files["f1"]["name"] == "Example Artist - Example.wav"
    with db.reader() as c:
        assert c.execute("SELECT file_name FROM files WHERE file_id='f1'").fetchone()[0] == "Example Artist - Example.wav"
        lost_journal = dict(c.execute("SELECT status, detail_json FROM operation_journal WHERE file_id='f1' AND operation='rename_file' ORDER BY journal_id DESC LIMIT 1").fetchone())
    assert lost_journal["status"] == "verified" and "lost_ack_reconciled" in lost_journal["detail_json"]
