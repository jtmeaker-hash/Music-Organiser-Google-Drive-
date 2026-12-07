"""v2.1.7.1 live full-library audit corrections (offline, synthetic).

The first live audit produced evidence that no synthetic suite had covered:

* ``123,623`` single-character ``metadata:`` holds over ``2,270`` tracks — ``readiness_reasons`` is a
  comma-joined *string* and the audit iterated its characters;
* ``54`` tracks whose only readiness reason was ``subgenre:missing`` — an optional field blocked
  core completion (and its field action was a hold);
* ``108`` source tracks classified ready but only ``76`` with a resolved destination, plus ``208``
  held tracks that already have one — "classification-ready" and "route-ready" were conflated;
* ``221`` unresolved destinations from a second, weaker folder-name normaliser that ignored the
  taxonomy spelling aliases the router already accepts;
* real titles such as ``Final Call``/``Final Impact``/``Final Verdict`` flagged as workflow tags;
* ``2,030`` "missing acoustic evidence" tracks that included records whose BPM/key were already
  resolved, where no analysis was actually required.

Every fixture here is a sanitised shape of that evidence: synthetic exact IDs, a temporary SQLite
database and no Google client, network call or live write.
"""
from __future__ import annotations

import json

from musicvault.config import Config
from musicvault.core.inventory import scan_root
from musicvault.core.library_audit import (
    ACOUSTIC_ANALYSIS_DUE,
    ACOUSTIC_BLOCKED_FAILURE,
    ACOUSTIC_BLOCKED_INSUFFICIENT,
    ACOUSTIC_NO_WORK,
    ACOUSTIC_REANALYSIS_ANALYZER,
    PLACEMENT_PARENT_CORRECT,
    PLACEMENT_SOURCE_HELD,
    PLACEMENT_SOURCE_READY,
    ROUTE_BLOCKER_DESTINATION_MISSING,
    ROUTE_BLOCKER_DESTINATION_NESTED,
    ROUTE_BLOCKER_PARENT_HELD,
    _acoustic_workload,
    _filename_review,
    _outstanding_checks,
    _reason_tokens,
    audit_summary_payload,
    build_library_audit,
    write_audit_exports,
)
from musicvault.core.progress import (
    CONFLICT_LABEL,
    STATE_CONFLICT,
    STATE_MISSING,
    STATE_RESOLVED,
    STATE_RETAINED,
    DisplayField,
)
from musicvault.core.validation import (
    ACTION_OPTIONAL,
    core_fields_readiness,
    optional_field_gaps,
)
from musicvault.db import Database
from musicvault.models import Candidate, TrackMetadata

VAULT_HS = "VAULT_HS"
VAULT_HC = "VAULT_HC"
VAULT_DNB = "VAULT_DNB"


def _item(file_id: str, parent_id: str, name: str = "Artist - Track.flac"):
    return {
        "id": file_id,
        "name": name,
        "parents": [parent_id],
        "scanned_parent": parent_id,
        "md5Checksum": "v1",
        "mimeType": "audio/flac",
    }


class _Drive:
    def __init__(self, listings):
        self.listings = {str(k): list(v) for k, v in listings.items()}

    def scan_inventory(self, root_id):
        return iter(self.listings.get(str(root_id), []))


def _candidate(genre: str = "Hardstyle", *, verification: str = "Duration supported") -> Candidate:
    return Candidate(
        provider="SonoVault",
        title="Track",
        artists=["Artist"],
        duration=180.0,
        genre=[genre],
        bpm=150,
        key="6A",
        verification=verification,
        source_family="sonovault",
        match_confidence="exact",
        genre_evidence_kind="recording_specific",
        content_version="v1",
    )


def _seed(tmp_path, listings, *, genre="Hardstyle", research=True, exhausted=False):
    """One source/Vault library. Every file is fully hydrated; research is opt-in."""
    config = Config(tmp_path)
    db = Database(config.db_path)
    drive = _Drive(
        {
            config.source_folder_id: listings.get("source", []),
            config.vault_folder_id: listings.get("vault", []),
        }
    )
    scan_root(db, drive, config.source_folder_id, "source")
    scan_root(db, drive, config.vault_folder_id, "destination")
    seen = []
    for bucket in ("source", "vault"):
        for entry in listings.get(bucket, []):
            if entry["id"] not in seen:
                seen.append(entry["id"])
    for fid in seen:
        db.update_hydration_result(
            fid,
            "success",
            "v1",
            method="filename_hint",
            metadata=TrackMetadata(version="v1", artist="Artist", title="Track", duration=180.0),
        )
        if research:
            db.update_research_result(
                fid,
                status="success",
                version="v1",
                candidates=[_candidate(genre)] if genre else [],
                provider_calls={"_meta": {"lookup_complete": True}},
                research_incomplete=False,
            )
        if exhausted:
            with db._get_connection() as conn, conn:
                conn.execute(
                    "UPDATE tracks SET research_status='retryable_failure', research_attempts=3"
                    " WHERE file_id=?",
                    (fid,),
                )
    return config, db


def _by_id(report):
    return {record["file_id"]: record for record in report["records"]}


def _fields(**overrides):
    base = {
        "genre": DisplayField(field="genre", value="Hardstyle", confidence="HIGH", state=STATE_RESOLVED),
        "subgenre": DisplayField(field="subgenre", value="", confidence="", state=STATE_MISSING),
        "bpm": DisplayField(field="bpm", value="150", confidence="HIGH", state=STATE_RESOLVED),
        "key": DisplayField(field="key", value="6A", confidence="HIGH", state=STATE_RESOLVED),
    }
    base.update(overrides)
    return base


def _serialized(fields):
    return {
        name: {
            "value": item.value or None,
            "confidence": item.confidence or None,
            "state": item.state,
            "provenance": "",
            "reason": item.reason or None,
        }
        for name, item in fields.items()
    }


def _record(*, fields=None, actions=None, readiness="", currency="missing", name="Artist - Track.flac"):
    fields = fields if fields is not None else _fields()
    actions = actions if actions is not None else {
        "genre": {"action": "reuse", "reason": "field_resolved_by_evidence"},
        "subgenre": {"action": ACTION_OPTIONAL, "reason": "optional_field_blank"},
        "bpm": {"action": "reuse", "reason": "field_resolved_by_evidence"},
        "key": {"action": "reuse", "reason": "field_resolved_by_evidence"},
    }
    return {
        "file_id": "F1",
        "name": name,
        "fields": _serialized(fields),
        "field_actions": actions,
        "readiness_reasons": readiness,
        "acoustic_evidence": {"currency": currency, "present": currency != "missing"},
    }


# --------------------------------------------------------------- optional subgenre (P0)

def test_blank_optional_subgenre_alone_never_blocks_core_completion():
    ready, reasons = core_fields_readiness(_fields())
    assert ready is True
    assert reasons == "all_core_fields_resolved"
    assert optional_field_gaps(_fields()) == ["subgenre:missing_optional"]


def test_optional_subgenre_conflict_and_unverified_values_are_still_genuine_states():
    conflict = _fields(
        subgenre=DisplayField(
            field="subgenre", value=CONFLICT_LABEL, confidence="HIGH", state=STATE_CONFLICT
        )
    )
    ready, reasons = core_fields_readiness(conflict)
    assert ready is False and "subgenre:conflict" in reasons

    retained = _fields(
        subgenre=DisplayField(
            field="subgenre", value="Rawstyle", confidence="LOW", state=STATE_RETAINED
        )
    )
    ready, reasons = core_fields_readiness(retained)
    assert ready is False and "subgenre:retained_unverified" in reasons


def test_optional_field_action_is_not_a_hold(tmp_path):
    config, db = _seed(tmp_path, {"source": [_item("SRC1", "SOURCE")], "vault": []})
    report = build_library_audit(db, config, scope="all")
    record = _by_id(report)["SRC1"]
    assert record["verification"]["core_fields_ready"] is True
    assert record["verification"]["readiness_reasons"] == ["all_core_fields_resolved"]
    assert [gap["reason"] for gap in record["outstanding"]["optional_gaps"]] == [
        "subgenre:missing_optional"
    ]
    assert "subgenre:missing_optional" not in record["holds"].__str__()
    assert not [
        hold
        for hold in record["holds"]
        if hold["axis"] == "metadata" and hold["field"] == "subgenre"
    ]


# --------------------------------------------------------------- audit reason parsing (P0)

def test_reason_tokens_are_complete_structured_values_never_characters():
    assert _reason_tokens("genre:missing,bpm:conflict") == ["genre:missing", "bpm:conflict"]
    assert _reason_tokens("genre:missing, genre:missing") == ["genre:missing"]
    assert _reason_tokens(["subgenre:conflict", "subgenre:conflict"]) == ["subgenre:conflict"]
    assert _reason_tokens(None) == []


def test_outstanding_metadata_keeps_one_structured_hold_per_field():
    record = _record(
        fields=_fields(
            genre=DisplayField(field="genre", value="", state=STATE_MISSING),
            bpm=DisplayField(field="bpm", value="", state=STATE_MISSING),
            key=DisplayField(field="key", value="", state=STATE_MISSING),
        ),
        actions={
            "genre": {"action": "research_due", "reason": "research_stage_pending"},
            "subgenre": {"action": ACTION_OPTIONAL, "reason": "optional_field_blank"},
            "bpm": {"action": "acoustic_due", "reason": "not_analyzed"},
            "key": {"action": "acoustic_due", "reason": "not_analyzed"},
        },
        readiness="genre:missing,bpm:missing,key:missing,subgenre:missing",
    )
    checks = _outstanding_checks(record)
    assert [item["code"] for item in checks["metadata"]] == [
        "genre:missing",
        "bpm:missing",
        "key:missing",
    ]
    assert checks["metadata_outstanding_count"] == 3
    for item in checks["metadata"]:
        assert len(item["code"]) > 1
        assert item["field"] in ("genre", "bpm", "key")
        assert item["action"] and item["reason"]


def test_audit_holds_never_contain_single_character_codes(tmp_path):
    config, db = _seed(
        tmp_path,
        {
            "source": [_item("SRC1", "SOURCE"), _item("SRC2", "SOURCE")],
            "vault": [_item("V1", VAULT_HC)],
        },
        research=False,
    )
    report = build_library_audit(db, config, scope="all", vault_folders={"Hardcore": [VAULT_HC]})
    assert report["holds"]
    for key in report["holds"]:
        assert len(key.split(":", 1)[-1]) > 1, key
    for record in report["records"]:
        for hold in record["holds"]:
            assert len(str(hold["code"])) > 1
            assert hold["axis"] and hold["field"]


# --------------------------------------------------------------- parent decision consistency (P0)

def test_classification_ready_is_separate_from_route_ready(tmp_path):
    config, db = _seed(
        tmp_path, {"source": [_item("SRC1", "SOURCE")], "vault": []}, genre="Hardstyle"
    )
    without_folder = build_library_audit(
        db, config, scope="all", vault_folders={"Hardcore": [VAULT_HC]}
    )
    record = _by_id(without_folder)["SRC1"]
    assert record["placement"] == PLACEMENT_SOURCE_READY
    assert record["classification_ready"] is True
    assert record["route_parent"] == "Hardstyle"
    assert record["route_ready"] is False
    assert record["route_blocker"] == ROUTE_BLOCKER_DESTINATION_MISSING
    source = without_folder["routing"]["source"]
    assert source["classification_ready"] == 1
    assert source["route_ready"] == 0
    assert source["classification_ready_without_resolved_destination"] == 1
    assert source["blockers"][ROUTE_BLOCKER_DESTINATION_MISSING] == 1

    with_folder = build_library_audit(
        db, config, scope="all", vault_folders={"Hardstyle": [VAULT_HS]}
    )
    record = _by_id(with_folder)["SRC1"]
    assert record["route_ready"] is True
    assert record["route_blocker"] == ""
    assert record["destination"]["destination_id"] == VAULT_HS
    assert with_folder["routing"]["source"]["route_ready"] == 1


def test_held_track_with_an_accepted_parent_and_existing_folder_is_not_routable(tmp_path):
    config, db = _seed(
        tmp_path,
        {"source": [_item("SRC1", "SOURCE")], "vault": []},
        genre="Hardstyle",
        exhausted=True,
    )
    report = build_library_audit(db, config, scope="all", vault_folders={"Hardstyle": [VAULT_HS]})
    record = _by_id(report)["SRC1"]
    assert record["placement"] == PLACEMENT_SOURCE_HELD
    assert record["accepted_parent"] == "Hardstyle"
    assert record["route_parent"] == "Hardstyle"
    assert record["destination"]["exists"] is True
    # The hold is legitimate: a resolved destination never makes an ineligible route eligible.
    assert record["classification_ready"] is False
    assert record["route_ready"] is False
    assert record["route_blocker"] == ROUTE_BLOCKER_PARENT_HELD
    assert record["route_blocker_detail"] == "research_not_terminal"
    source = report["routing"]["source"]
    assert source["held_with_resolved_destination"] == 1
    assert source["route_ready"] == 0


def test_nested_destination_is_not_presented_as_executable_readiness(tmp_path):
    config, db = _seed(tmp_path, {"source": [_item("SRC1", "SRC_ROOT")], "vault": []})
    report = build_library_audit(
        db,
        config,
        scope="all",
        # A parent-genre folder that exists only one level down (the read-only case that used to be
        # reported as executable readiness).
        vault_folders={"Dance & Club": ["VAULT_DC"], "Hardstyle": ["VAULT_NESTED"]},
        vault_folder_parents={"VAULT_NESTED": "VAULT_DC"},
    )
    record = _by_id(report)["SRC1"]
    # Read-only: the nested folder exists and is a legitimate placement target to describe...
    assert record["destination"]["exists"] is True
    assert record["destination"]["nested_only"] is True
    assert record["destination"]["executor_supported"] is False
    # ...but it is not executable readiness, because the executors move only into Vault/<Parent>.
    assert record["classification_ready"] is True
    assert record["route_ready"] is False
    assert record["route_blocker"] == ROUTE_BLOCKER_DESTINATION_NESTED
    assert report["routing"]["route_ready"] == 0
    assert report["routing"]["nested_destination_only"] == 1
    assert report["routing"]["destination_executor_supported"] == 0
    assert report["routing"]["destination_resolved_read_only"] == 1


def test_top_level_destination_is_executable_readiness(tmp_path):
    config, db = _seed(tmp_path, {"source": [_item("SRC1", "SRC_ROOT")], "vault": []})
    report = build_library_audit(
        db,
        config,
        scope="all",
        vault_folders={"Dance & Club": ["VAULT_DC"], "Hardstyle": ["VAULT_NESTED"]},
        vault_folder_parents={"VAULT_NESTED": "VAULT_DC"},
    )
    direct = build_library_audit(
        db, config, scope="all", vault_folders={"Hardstyle": [VAULT_HS]}
    )
    assert _by_id(direct)["SRC1"]["destination"]["executor_supported"] is True
    assert _by_id(direct)["SRC1"]["destination"]["nested_only"] is False
    assert _by_id(direct)["SRC1"]["route_ready"] is True
    assert report["routing"]["destination_executor_supported"] == 0


# --------------------------------------------------------------- destination resolution (P1)

def test_destination_uses_the_shared_taxonomy_aliases(tmp_path):
    config, db = _seed(
        tmp_path,
        {"source": [], "vault": [_item("V1", VAULT_DNB)]},
        genre="Drum & Bass",
    )
    report = build_library_audit(
        db, config, scope="all", vault_folders={"Drum and Bass": [VAULT_DNB]}
    )
    record = _by_id(report)["V1"]
    assert record["destination"]["status"] == "resolved_existing_vault_folder"
    assert record["destination"]["destination_id"] == VAULT_DNB
    assert record["placement"] == PLACEMENT_PARENT_CORRECT


# --------------------------------------------------------------- filename false positives (P1)

def test_real_titles_are_not_workflow_tags_but_genuine_markers_still_are():
    for name in (
        "Artist - Final Call.flac",
        "Artist - Final Impact.flac",
        "Artist - Final Verdict.flac",
        "Final Call.flac",
        "Artist - The Final Mixdown.mp3",
    ):
        assert _filename_review(name)["review_required"] is False, name

    for name in (
        "Artist - Track_final_mix.flac",
        "Artist - Track (Final Master).flac",
        "Artist - Track Final Mix.flac",
        "Artist - Track final master.wav",
    ):
        assert "workflow_tag" in _filename_review(name)["clutter_tags"], name


# --------------------------------------------------------------- acoustic workload (P1)

def test_resolved_fields_need_no_acoustic_analysis_even_without_a_row():
    checks = _outstanding_checks(_record(currency="missing"))
    acoustic = checks["acoustic"]
    assert acoustic["category"] == ACOUSTIC_NO_WORK
    assert acoustic["required"] is False
    assert checks["bpm_key"] == [] and checks["bpm_key_outstanding"] is False


def test_unresolved_fields_with_missing_evidence_are_genuine_work():
    record = _record(
        fields=_fields(bpm=DisplayField(field="bpm", value="", state=STATE_MISSING)),
        actions={
            "genre": {"action": "reuse", "reason": "field_resolved_by_evidence"},
            "subgenre": {"action": ACTION_OPTIONAL, "reason": "optional_field_blank"},
            "bpm": {"action": "acoustic_due", "reason": "not_analyzed"},
            "key": {"action": "reuse", "reason": "field_resolved_by_evidence"},
        },
        currency="missing",
    )
    checks = _outstanding_checks(record)
    assert checks["acoustic"]["category"] == ACOUSTIC_ANALYSIS_DUE
    assert checks["acoustic"]["retry_eligible"] is True
    assert checks["acoustic"]["fields_unresolved"] == ["bpm"]
    assert "analysis_due_missing_evidence" in checks["bpm_key"]
    assert "bpm_unresolved" in checks["bpm_key"]


def test_stale_evidence_is_a_reanalysis_and_current_evidence_is_blocked():
    stale = _record(currency="stale_analyzer")
    stale["fields"]["bpm"] = _serialized(
        _fields(bpm=DisplayField(field="bpm", value="", state=STATE_MISSING))
    )["bpm"]
    assert _acoustic_workload(stale)["category"] == ACOUSTIC_REANALYSIS_ANALYZER
    assert _acoustic_workload(stale)["retry_eligible"] is True

    failed = _record(currency="failed")
    failed["fields"]["bpm"] = _serialized(
        _fields(bpm=DisplayField(field="bpm", value="", state=STATE_MISSING))
    )["bpm"]
    assert _acoustic_workload(failed)["category"] == ACOUSTIC_BLOCKED_FAILURE
    assert _acoustic_workload(failed)["retry_eligible"] is False

    current = _record(currency="current")
    current["fields"]["key"] = _serialized(
        _fields(key=DisplayField(field="key", value="", state=STATE_MISSING))
    )["key"]
    assert _acoustic_workload(current)["category"] == ACOUSTIC_BLOCKED_INSUFFICIENT


def test_retained_embedded_values_are_reported_as_retained_not_resolved():
    record = _record(
        fields=_fields(
            bpm=DisplayField(field="bpm", value="150", confidence="LOW", state=STATE_RETAINED)
        ),
        currency="missing",
    )
    workload = _acoustic_workload(record)
    assert workload["category"] == ACOUSTIC_ANALYSIS_DUE
    assert workload["retained_values"] == ["bpm"]
    assert workload["fields_unresolved"] == ["bpm"]


# --------------------------------------------------------------- completion reporting (P1)

def test_progress_axes_carry_explicit_denominators_per_population(tmp_path):
    config, db = _seed(
        tmp_path,
        {
            "source": [_item("SRC1", "SOURCE"), _item("SRC2", "SOURCE")],
            "vault": [_item("V1", VAULT_HS)],
        },
        research=False,
    )
    # Only SRC1 has terminal research; the others were never researched in this fixture.
    db.update_research_result(
        "SRC1",
        status="success",
        version="v1",
        candidates=[_candidate("Hardstyle")],
        provider_calls={"_meta": {"lookup_complete": True}},
        research_incomplete=False,
    )
    report = build_library_audit(db, config, scope="all", vault_folders={"Hardstyle": [VAULT_HS]})
    progress = report["progress"]
    axes = progress["axes"]
    assert axes["metadata_core_ready"]["denominator"] == report["totals"]["records_audited"] == 3
    assert axes["metadata_core_ready"]["numerator"] == 1
    assert axes["metadata_core_ready"]["percent"] == 33.3
    assert progress["by_scope"]["source"]["denominator"] == 2
    assert progress["by_scope"]["vault"]["denominator"] == 1

    research = report["research"]
    assert research["terminal_total"] == 1
    assert research["core_metadata_resolved"] == 1
    assert research["terminal_status_counts"]["success"] == 1
    assert research["state_counts"]["pending"] == 2
    # A terminal outcome is never counted as successful metadata resolution by itself.
    assert report["manual"]["sheet_checked"] is False
    assert report["manual"]["unmeasured"] == 3


def test_compact_summary_export_has_no_per_record_rows(tmp_path):
    config, db = _seed(
        tmp_path,
        {"source": [_item("SRC1", "SOURCE")], "vault": [_item("V1", VAULT_HS)]},
    )
    report = build_library_audit(db, config, scope="all", vault_folders={"Hardstyle": [VAULT_HS]})
    payload = audit_summary_payload(report)
    assert payload["records_omitted"] is True
    assert "records" not in payload and "samples" not in payload
    assert payload["progress"]["axes"]["fully_verified"]["denominator"] == 2
    assert payload["routing"]["source"]["classification_ready"] == 1

    path = tmp_path / "out" / "summary.json"
    written = write_audit_exports(report, summary_path=path)
    assert written["summary"] == str(path)
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["records_omitted"] is True
    assert loaded["totals"]["records_audited"] == 2
