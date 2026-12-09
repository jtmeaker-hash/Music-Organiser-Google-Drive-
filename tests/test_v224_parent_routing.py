"""v2.2.4 parent-genre routing effectiveness: reconciliation and safe plans.

Production shape: 2,295 tracks of which only 139 were field-level parent eligible, while 548 tracks
had a resolved parent genre that the routing rules did not call routable. This fixture pins the
distinct populations behind that gap:

* a resolved genre blocked only by unrelated provider activity (not a safeguard);
* a resolved genre held by the stale research gate (not a safeguard);
* a genuinely disputed parent genre (safeguard);
* a single release entry naming several parents (artificial conflict, no automatic pick);
* an unverified / filename-only recording identity (safeguard);
* excluded evidence, pending genre authority, specialist artist-level hints (safeguards);
* a missing destination folder (operational, proposed for creation only);
* an existing Vault track already placed, and a misplaced Vault track (in scope);
* an explicit user genre decision that wins over catalogue evidence.

No Drive, Sheet, provider or audio call is made; everything is local SQLite.
"""
from __future__ import annotations

import pytest

from musicvault.config import Config
from musicvault.core.parent_routing_audit import (
    CAT_ALREADY_PLACED,
    CAT_AWAITING_FOLDER,
    CAT_BROAD_RELEASE_TAG,
    CAT_DISPUTED_PARENT,
    CAT_EXCLUDED_EVIDENCE,
    CAT_FILENAME_IDENTITY_ONLY,
    CAT_MANUAL_LOCK,
    CAT_PENDING_PARENT_PROVIDER,
    CAT_READY_MOVE,
    CAT_SPECIALIST_GENRE,
    CAT_UNRELATED_PENDING_PROVIDER,
    audit_parent_routing,
    plan_safe_parent_routes,
    reconcile_blocked_resolved,
)
from musicvault.db import Database
from musicvault.models import Candidate

HS = "folder_hardstyle"
HC = "folder_hardcore"


def _cand(provider, family, genres, *, verification="Duration supported", kind="recording_specific"):
    return Candidate(
        provider=provider,
        title="Escape",
        artists=["Da Tweekaz"],
        duration=182.0,
        genre=list(genres),
        verification=verification,
        match_confidence="exact",
        source_family=family,
        genre_evidence_kind=kind,
    )


def _add_track(
    conn,
    fid,
    name,
    parent_id,
    *,
    artist="Da Tweekaz",
    title="Escape",
    origin="embedded",
    identity_confidence="verified_embedded",
    research_status="success",
    research_attempts=1,
    provider_json="{}",
    live_source=1,
):
    conn.execute(
        "INSERT INTO tracks (file_id, name, parent_id, artist, title, duration, version, "
        "research_status, research_version, research_attempts, hydration_status, is_live_source, "
        "quarantined, identity_origin, identity_confidence, provider_calls_json, content_stale) "
        "VALUES (?, ?, ?, ?, ?, 182.0, 'v1', ?, 'v1', ?, 'success', ?, 0, ?, ?, ?, 0)",
        (
            fid,
            name,
            parent_id,
            artist,
            title,
            research_status,
            research_attempts,
            live_source,
            origin,
            identity_confidence,
            provider_json,
        ),
    )


def _membership(conn, role, root_id, fid, parent_id):
    conn.execute(
        "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id) "
        "VALUES (?, ?, ?, ?, '[]', 1)",
        (role, root_id, fid, parent_id),
    )


def _build_library(tmp_path):
    config = Config(tmp_path)
    db = Database(config.db_path)
    source_root = config.source_folder_id
    vault_root = config.vault_folder_id

    with db._get_connection() as conn:
        # 1. Source track with a resolved, recording-verified parent and an existing folder.
        _add_track(conn, "fid_ready", "Ready.flac", source_root)
        _membership(conn, "source", source_root, "fid_ready", source_root)
        # 2. Resolved parent, held only because a BPM provider is pending.
        _add_track(
            conn,
            "fid_unrelated",
            "Unrelated.flac",
            source_root,
            research_status="pending",
            provider_json='{"GetSongBPM": {"status": "rate_limited", "retryable": true}}',
        )
        _membership(conn, "source", source_root, "fid_unrelated", source_root)
        # 3. Two independent recording sources name different parents: a real dispute.
        _add_track(conn, "fid_disputed", "Disputed.flac", source_root)
        _membership(conn, "source", source_root, "fid_disputed", source_root)
        # 4. One release entry lists two styles: artificial cross-parent conflict.
        _add_track(conn, "fid_broad", "Broad.flac", source_root)
        _membership(conn, "source", source_root, "fid_broad", source_root)
        # 5. Filename-only identity: the parent evidence cannot be trusted for a move.
        _add_track(
            conn,
            "fid_filename",
            "Filename.flac",
            source_root,
            origin="filename",
            identity_confidence="filename_parsed",
        )
        _membership(conn, "source", source_root, "fid_filename", source_root)
        # 6. Every stored candidate is excluded by staleness.
        _add_track(conn, "fid_excluded", "Excluded.flac", source_root)
        _membership(conn, "source", source_root, "fid_excluded", source_root)
        # 7. Specialist HDRR hint only; a recording-verified catalogue row supplies identity.
        _add_track(conn, "fid_specialist", "Specialist.flac", source_root)
        _membership(conn, "source", source_root, "fid_specialist", source_root)
        # 8. A genre authority (MusicBrainz) is still pending: a real safeguard.
        _add_track(
            conn,
            "fid_pending_parent",
            "Pending.flac",
            source_root,
            research_status="pending",
            provider_json='{"MusicBrainz": {"status": "timeout", "retryable": true}}',
        )
        _membership(conn, "source", source_root, "fid_pending_parent", source_root)
        # 9. Existing Vault track already in the correct folder.
        _add_track(conn, "fid_placed", "Placed.flac", HS, live_source=0)
        _membership(conn, "destination", vault_root, "fid_placed", HS)
        # 10. Misplaced existing Vault track: in Hardcore, resolves to Hardstyle.
        _add_track(conn, "fid_misplaced", "Misplaced.flac", HC, live_source=0)
        _membership(conn, "destination", vault_root, "fid_misplaced", HC)
        # 11. Resolved parent whose folder does not exist yet.
        _add_track(conn, "fid_missing_folder", "Missing.flac", source_root)
        _membership(conn, "source", source_root, "fid_missing_folder", source_root)
        # 12. Explicit user decision: the route must follow the user, not the catalogue.
        _add_track(conn, "fid_locked", "Locked.flac", source_root)
        _membership(conn, "source", source_root, "fid_locked", source_root)
        conn.execute(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, "
            "updated_utc) VALUES ('fid_locked', 'genre', 'Hardcore', 'HIGH', 'USER_LOCKED', "
            "'user_selected', '2026-12-01T00:00:00Z')"
        )
        # 13. A protected cell that the resolver cannot see: the audit must report the lock, not a route.
        _add_track(conn, "fid_protected", "Protected.flac", source_root)
        _membership(conn, "source", source_root, "fid_protected", source_root)
        conn.execute(
            "INSERT INTO manual_field_locks (file_id, field_name, value, source, note, actor, "
            "created_utc, updated_utc) VALUES ('fid_protected', 'genre', 'Hardcore', 'sheet', "
            "'protected cell', 'user', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
        )

    db.save_candidates("fid_ready", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1")
    db.save_candidates(
        "fid_unrelated", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1"
    )
    db.save_candidates(
        "fid_disputed",
        [
            _cand("SonoVault", "sonovault", ["Hardstyle"]),
            _cand("Discogs", "discogs", ["Hardcore"]),
        ],
        content_version="v1",
    )
    db.save_candidates(
        "fid_broad",
        [_cand("SonoVault", "sonovault", ["Happy Hardcore", "Hardcore"])],
        content_version="v1",
    )
    db.save_candidates(
        "fid_filename",
        [_cand("SonoVault", "sonovault", ["Hardstyle"], verification="Text only")],
        content_version="v1",
    )
    db.save_candidates(
        "fid_excluded", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1"
    )
    db.save_candidates(
        "fid_specialist",
        [
            _cand("SonoVault", "sonovault", [], verification="Duration supported"),
            _cand("HDRR", "hdrr", ["Hardstyle"], verification="Text only", kind="artist_derived"),
        ],
        content_version="v1",
    )
    db.save_candidates(
        "fid_pending_parent",
        [_cand("SonoVault", "sonovault", ["Hardstyle"])],
        content_version="v1",
    )
    db.save_candidates("fid_placed", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1")
    db.save_candidates(
        "fid_misplaced", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1"
    )
    db.save_candidates(
        "fid_missing_folder", [_cand("SonoVault", "sonovault", ["Drum & Bass"])], content_version="v1"
    )
    db.save_candidates("fid_locked", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1")
    db.save_candidates(
        "fid_protected", [_cand("SonoVault", "sonovault", ["Hardstyle"])], content_version="v1"
    )
    with db._get_connection() as conn:
        conn.execute("UPDATE candidates SET is_stale = 1 WHERE file_id = 'fid_excluded'")

    vault_folders = {"Hardstyle": [HS], "Hardcore": [HC]}
    return config, db, vault_folders


@pytest.fixture()
def audited(tmp_path):
    config, db, vault_folders = _build_library(tmp_path)
    report = audit_parent_routing(db, config, scope="all", vault_folders=vault_folders)
    return config, db, vault_folders, report


def _by_id(report):
    return {item["file_id"]: item for item in report["items"]}


def test_every_track_has_exactly_one_category(audited):
    _config, db, _folders, report = audited
    assert report["tracks"] == 13
    assert report["reconciliation"]["categorised"] == report["tracks"]
    assert report["reconciliation"]["balanced"] is True
    assert sum(report["categories"].values()) == report["tracks"]
    # Every stored track was classified: no record disappeared and no ID was invented.
    stored = {t.file_id for t in db.get_all_tracks(live_only=False)}
    assert {item["file_id"] for item in report["items"]} == stored


def test_production_populations_are_reconciled_by_exact_file_id(audited):
    _config, _db, _folders, report = audited
    items = _by_id(report)
    categories = {fid: item["category"] for fid, item in items.items()}

    assert categories["fid_ready"] == CAT_READY_MOVE
    assert categories["fid_unrelated"] == CAT_UNRELATED_PENDING_PROVIDER
    assert categories["fid_disputed"] == CAT_DISPUTED_PARENT
    assert categories["fid_broad"] == CAT_BROAD_RELEASE_TAG
    assert categories["fid_filename"] == CAT_FILENAME_IDENTITY_ONLY
    assert categories["fid_excluded"] == CAT_EXCLUDED_EVIDENCE
    assert categories["fid_specialist"] == CAT_SPECIALIST_GENRE
    assert categories["fid_pending_parent"] == CAT_PENDING_PARENT_PROVIDER
    assert categories["fid_placed"] == CAT_ALREADY_PLACED
    assert categories["fid_misplaced"] == CAT_READY_MOVE
    assert categories["fid_missing_folder"] == CAT_AWAITING_FOLDER
    assert categories["fid_locked"] == CAT_READY_MOVE  # the explicit user value is applied
    assert categories["fid_protected"] == CAT_MANUAL_LOCK

    # The unrelated-pending case is a limitation, not a safeguard; the disputed one is genuine.
    legitimacy = report["category_legitimacy"]
    assert legitimacy[CAT_UNRELATED_PENDING_PROVIDER]["legitimate"] is False
    assert legitimacy[CAT_DISPUTED_PARENT]["legitimate"] is True
    assert legitimacy[CAT_PENDING_PARENT_PROVIDER]["legitimate"] is True
    assert report["totals"]["illegitimate_blocks"] == 1


def test_unrelated_provider_activity_does_not_block_a_valid_parent_decision(audited):
    _config, _db, _folders, report = audited
    items = _by_id(report)
    unrelated = items["fid_unrelated"]
    assert unrelated["parent_resolved"] is True
    assert unrelated["identity_verified"] is True
    assert unrelated["field_level_eligible"] is True
    assert unrelated["provider_activity"]["pending_unrelated"] == ["getsongbpm"]
    assert unrelated["provider_activity"]["pending_parent"] == []
    assert unrelated["safe_route"] is True

    reconciliation = reconcile_blocked_resolved(report)
    group = reconciliation["unrelated_provider_activity"]
    assert group["count"] == 1
    assert group["legitimate"] is False
    assert group["file_ids"] == ["fid_unrelated"]
    assert group["families"] == {"getsongbpm": 1}
    assert group["families_are_genre_authorities"] == []
    assert group["routable_in_safe_plan"] == 1


def test_pending_genre_authority_is_a_real_safeguard(audited):
    _config, _db, _folders, report = audited
    item = _by_id(report)["fid_pending_parent"]
    assert item["provider_activity"]["pending_parent"] == ["musicbrainz"]
    assert item["safe_route"] is False
    assert item["legitimate_block"] is True
    reconciliation = reconcile_blocked_resolved(report)
    assert reconciliation["causes"][CAT_PENDING_PARENT_PROVIDER]["count"] == 1
    assert "musicbrainz" in item["genre_authority_families"]


def test_broad_release_tags_are_detected_but_never_auto_resolved(audited):
    _config, _db, _folders, report = audited
    item = _by_id(report)["fid_broad"]
    assert item["parent_conflict"]["single_source_multi_parent"] is True
    assert item["safe_route"] is False
    reconciliation = reconcile_blocked_resolved(report)
    broad = reconciliation["broad_release_tag_conflicts"]
    assert broad["count"] == 1
    assert broad["artificial_single_source"] == 1
    assert broad["auto_routed"] == 0
    assert broad["file_ids"] == ["fid_broad"]


def test_disputed_identity_and_excluded_evidence_stay_held(audited):
    _config, _db, _folders, report = audited
    items = _by_id(report)
    for fid in ("fid_disputed", "fid_filename", "fid_excluded", "fid_specialist"):
        assert items[fid]["safe_route"] is False, fid
        assert items[fid]["legitimate_block"] is True, fid
    plan = plan_safe_parent_routes(report)
    planned = {entry["file_id"] for entry in plan["items"]}
    assert not planned & {"fid_disputed", "fid_filename", "fid_excluded", "fid_specialist"}


def test_existing_vault_tracks_and_misplacement_remain_in_scope(audited):
    _config, _db, _folders, report = audited
    items = _by_id(report)
    assert items["fid_placed"]["location"] == "destination_only"
    assert items["fid_misplaced"]["location"] == "destination_only"
    assert report["location"]["destination_only"] == 2
    plan = plan_safe_parent_routes(report)
    routes = {entry["file_id"]: entry for entry in plan["items"]}
    assert "fid_placed" not in routes  # already correct: no re-move
    assert routes["fid_misplaced"]["route_kind"] == "vault_correction"
    assert routes["fid_misplaced"]["destination_id"] == HS
    assert routes["fid_misplaced"]["current_parent_id"] == HC


def test_safe_plan_routes_only_eligible_tracks_and_never_lowers_policy(audited):
    _config, _db, _folders, report = audited
    plan = plan_safe_parent_routes(report)
    planned = {entry["file_id"] for entry in plan["items"]}
    assert planned == {"fid_ready", "fid_unrelated", "fid_misplaced", "fid_missing_folder", "fid_locked"}
    policy = plan["policy"]
    assert policy["thresholds_lowered"] is False
    assert policy["identity_protection_removed"] is False
    assert policy["subgenre_required"] is False
    assert policy["require_resolved_parent"] is True
    assert policy["folder_creation_at_plan_time"] is False
    assert plan["read_only"] is True and plan["writes"] == 0 and plan["drive_moves"] == 0
    assert all(entry["level"] in ("HIGH", "MEDIUM") for entry in plan["items"])
    # A subgenre is never present in this fixture, and that never blocks a parent route.
    assert all(not entry.get("subgenre") for entry in plan["items"])


def test_missing_folder_is_proposed_not_created(audited):
    _config, _db, _folders, report = audited
    plan = plan_safe_parent_routes(report)
    folders = {entry["folder_name"]: entry for entry in plan["folders_to_create"]}
    assert "Drum & Bass" in folders
    assert folders["Drum & Bass"]["created"] is False
    assert folders["Drum & Bass"]["requires_explicit_approval"] is True
    item = next(entry for entry in plan["items"] if entry["file_id"] == "fid_missing_folder")
    assert item["requires_folder_creation"] is True
    assert item["destination_id"] == ""
    assert "Hardstyle" not in folders  # an existing folder is never re-proposed


def test_explicit_user_genre_decision_takes_precedence(audited):
    _config, _db, _folders, report = audited
    item = _by_id(report)["fid_locked"]
    assert item["parent"] == "Hardcore"
    assert item["manual_lock"]["locked"] is True
    assert item["manual_lock"]["value"] == "Hardcore"
    plan = plan_safe_parent_routes(report)
    entry = next(entry for entry in plan["items"] if entry["file_id"] == "fid_locked")
    assert entry["parent"] == "Hardcore"
    assert entry["destination_id"] == HC


def test_low_confidence_is_never_silently_approved():
    # A plan-level unit check: a LOW item cannot enter the plan even though every other gate passes.
    audit = {
        "vault_root": "vault",
        "items": [
            {
                "file_id": "low1",
                "name": "Low.flac",
                "parent_resolved": True,
                "safe_route": True,
                "parent": "Hardstyle",
                "parent_level": "LOW",
                "identity_verified": True,
                "location": "source_only",
                "category": "ready_move",
                "manual_lock": {"locked": False},
                "parent_conflict": {"state": "resolved"},
                "destination": {"destination_id": "hs", "current_parent_id": "src"},
            },
            {
                "file_id": "med1",
                "name": "Med.flac",
                "parent_resolved": True,
                "safe_route": True,
                "parent": "Hardstyle",
                "parent_level": "MEDIUM",
                "identity_verified": True,
                "location": "source_only",
                "category": "ready_move",
                "manual_lock": {"locked": False},
                "parent_conflict": {"state": "resolved"},
                "destination": {"destination_id": "hs", "current_parent_id": "src"},
            },
        ],
    }
    plan = plan_safe_parent_routes(audit)
    assert [entry["file_id"] for entry in plan["items"]] == ["med1"]
    assert plan["summary"]["skipped"]["confidence_outside_approval_levels"] == 1
    strict = plan_safe_parent_routes(audit, approve_levels=("HIGH",))
    assert strict["items"] == []


def test_plan_digest_is_stable_and_policy_bound(audited):
    _config, _db, _folders, report = audited
    first = plan_safe_parent_routes(report)
    second = plan_safe_parent_routes(report)
    assert first["plan_sha256"] == second["plan_sha256"]
    assert first["approval"]["digest"] == f"sha256:{first['plan_sha256']}"
    wider = plan_safe_parent_routes(report, require_identity=False)
    assert wider["plan_sha256"] != first["plan_sha256"]
    assert wider["policy"]["require_identity"] is False


def test_destination_is_not_checked_when_no_folder_map_is_supplied(tmp_path):
    config, db, _folders = _build_library(tmp_path)
    report = audit_parent_routing(db, config, scope="all")
    assert report["folder_map_supplied"] is False
    items = _by_id(report)
    assert items["fid_ready"]["category"] == "destination_not_checked"
    assert items["fid_ready"]["destination"]["status"] == "not_checked"
    # Without a folder map nothing is guessed and no move is proposed.
    plan = plan_safe_parent_routes(report)
    assert plan["items"] == []
