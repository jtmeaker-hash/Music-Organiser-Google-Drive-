"""v2.1.2 targeted acoustic executor and skip-telemetry tests (fixtures only, zero live calls).

Reproduces the production defect from v2.1.1 without any Drive, provider or Sheets call:

* the validation planner schedules a bounded acoustic re-analysis for stale-analyzer evidence
  (``analyzer_version_stale:2.0.6.2->2.0.7``), but the executor's legacy "missing acoustic" SQL
  filter excluded every track that had *any* completed row at the current content version, so the
  stage reported ``selected=1, attempted=0, bytes=0`` with no per-ID reason;
* a selected-but-unattempted ID must now always carry an explicit reason (evidence already current,
  current-version failure, budget, missing audio source, run limit), and execution counters must
  reconcile with the requested/planned/eligible IDs;
* a stale completed row is replaced by exactly one current-analyzer analysis, preserving research
  attempts and unrelated candidates, while current-version LOW/decode failures stay held.

Every test uses a temporary SQLite database and an in-memory ranged Drive double that only implements
``open_range_reader``; any other Drive API attribute access fails the test.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from musicvault.cli.commands import run_validate
from musicvault.config import Config
from musicvault.core import validation as V
from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
from musicvault.core.artist_rules import ensure_default_artist_rules
from musicvault.core.scan_orchestrator import execute_acoustic_batch, select_tracks_for_orchestration
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.services.range_reader import DriveRangeReader, RangeFetchResult
from tests.test_v206_acoustic_licensing_and_orchestration import _write_synth_wav


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------

def _cfg(tmp_path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "root_source")
    cfg.set("VAULT_FOLDER_ID", "root_vault")
    return cfg


def _db(cfg: Config) -> Database:
    db = Database(cfg.db_path)
    ensure_default_artist_rules(db)
    return db


def _sql(db: Database, sql: str, params=()):
    with db._get_connection() as conn, conn:
        conn.execute(sql, params)


def _rows(db: Database, sql: str, params=()):
    with db._get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _member(db: Database, fid: str, role: str = "source", root: str = "root_source"):
    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO root_membership(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous)
            VALUES (?, ?, ?, 'folder_1', '["folder_1"]', 1, 0)
            ON CONFLICT(role, root_id, file_id) DO NOTHING
            """,
            (role, root, fid),
        )


def _track(
    db: Database,
    fid: str,
    *,
    version: str = "f351eee70a40d420c1762104501675f1",
    role: str = "source",
    size: int = 0,
    live: bool = True,
) -> None:
    db.save_track(
        Track(
            fid,
            f"Alaguan - Come Set Me Free (Radio Mix) [{fid}].wav",
            size=size,
            is_live_source=live,
            metadata=TrackMetadata(
                version=version,
                artist="Alaguan",
                title="Come Set Me Free (Radio Mix)",
                duration=141.6,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _member(db, fid, role=role, root="root_source" if role == "source" else "root_vault")
    _sql(
        db,
        "UPDATE tracks SET hydration_status='success', hydration_version=?, "
        "hydration_method='embedded_ranged', hydration_attempts=1 WHERE file_id=?",
        (version, fid),
    )


def _cand(*, bpm=170.0, key=None, verification="Duration supported"):
    return Candidate(
        "MusicBrainz",
        "Come Set Me Free (Radio Mix)",
        ["Alaguan"],
        duration=141.6,
        bpm=bpm,
        key=key,
        genre=["Happy Hardcore"],
        verification=verification,
        source_family="musicbrainz",
    )


def _researched(db: Database, fid: str, *, version="f351eee70a40d420c1762104501675f1", candidates=None):
    cands = [_cand()] if candidates is None else list(candidates)
    db.update_research_result(fid, "success", version, candidates=cands, provider_calls={})


def _analysis(
    db: Database,
    fid: str,
    *,
    version="f351eee70a40d420c1762104501675f1",
    status="completed",
    bpm=170,
    key="",
    bpm_confidence="MEDIUM",
    key_confidence="LOW",
    analyzer_version=ACOUSTIC_ANALYZER_VERSION,
):
    db.save_acoustic_analysis(
        {
            "file_id": fid,
            "content_version": version,
            "status": status,
            "bpm": bpm,
            "bpm_confidence": bpm_confidence,
            "key": key,
            "key_confidence": key_confidence,
            "analyzer_version": analyzer_version,
        }
    )


class _MemoryDrive:
    """Read-only ranged Drive double. Only ``open_range_reader`` exists."""

    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self.range_calls: list[str] = []

    def open_range_reader(
        self,
        file_id: str,
        budget,
        known_size: int = 0,
        expected_md5: str = "",
        block_size: int = 65536,
        max_file_bytes: int = 10 * 1024 * 1024,
    ):
        self.range_calls.append(file_id)
        blob = self.files[file_id]
        total = len(blob)

        def _fetch(start: int, end: int, max_allowed: int) -> RangeFetchResult:
            real_end = min(end, total - 1)
            chunk = blob[start : real_end + 1]
            budget.record(len(chunk))
            return RangeFetchResult(
                status_code=206,
                headers={
                    "content-range": f"bytes {start}-{real_end}/{total}",
                    "etag": f'"etag-{file_id}"',
                },
                data=chunk,
                bytes_transferred=len(chunk),
            )

        raw = DriveRangeReader(
            fetcher=_fetch,
            known_size=known_size or total,
            block_size=block_size,
            max_file_bytes=max_file_bytes,
        )
        return io.BufferedReader(raw, buffer_size=block_size)

    def __getattr__(self, name):  # pragma: no cover - only hit on an unexpected API call
        raise AssertionError(f"unexpected Google Drive API call: {name}")


class _NoProviders:
    """Any provider construction/use is a failure in an acoustic-only run."""

    def __getattr__(self, name):  # pragma: no cover - only hit on an unexpected provider use
        raise AssertionError(f"unexpected provider access: {name}")


@pytest.fixture(scope="module")
def wav_blob(tmp_path_factory) -> bytes:
    path = tmp_path_factory.mktemp("v212_audio") / "come_set_me_free_170.wav"
    _write_synth_wav(
        path,
        170.0,
        [[220.0, 261.63, 329.63], [146.83, 174.61, 220.0]],
        dur_s=90.0,
        sr=22050,
    )
    return path.read_bytes()


def _plan(db: Database, cfg: Config, fid: str):
    plan = V.plan_validation(db, cfg, scope="library", file_ids=[fid])
    return {r["file_id"]: r for r in plan["records"]}[fid]


def _acoustic_rows(db: Database, fid: str):
    return _rows(db, "SELECT * FROM acoustic_analyses WHERE file_id=?", (fid,))


def _candidate_rows(db: Database, fid: str):
    return _rows(
        db,
        "SELECT c.* FROM candidates c WHERE c.file_id=? AND COALESCE(c.is_stale,0)=0 ORDER BY c.id",
        (fid,),
    )


# ---------------------------------------------------------------------------------------------
# Root cause: planner vs executor eligibility
# ---------------------------------------------------------------------------------------------

def test_planner_and_executor_agree_that_stale_analyzer_evidence_is_due(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    _track(db, fid)
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    record = _plan(db, cfg, fid)
    assert record["pending_stage"] == V.STAGE_ACOUSTIC
    assert record["acoustic_evidence"]["currency"] == "stale_analyzer"
    assert record["acoustic_evidence"]["retryable"] is True

    with db._get_connection() as conn:
        queue = select_tracks_for_orchestration(
            conn, db, cfg, file_ids=[fid], limit=1, only_missing_acoustic=True
        )
    assert [t.file_id for t in queue] == [fid], (
        "the executor's missing-acoustic filter must use the canonical evidence rule, "
        "not 'any completed row at this content version'"
    )


def test_stale_completed_evidence_is_reanalyzed_once_with_current_analyzer(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    current_fid = "1M_current_already_current"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    _track(db, current_fid, size=len(wav_blob))
    _researched(db, current_fid)
    _analysis(db, current_fid, key="8A", key_confidence="HIGH")

    drive = _MemoryDrive({fid: wav_blob, current_fid: wav_blob})
    result = run_validate(
        cfg,
        db,
        scope="library",
        limit=1,
        file_ids=[fid, current_fid],
        max_mib=16,
        max_file_mib=16,
        drive_override=drive,
        providers_override=_NoProviders(),
        quiet=True,
    )

    acoustic = result["stages"][V.STAGE_ACOUSTIC]
    assert acoustic["selected"] == 1, "only the stale-evidence ID is planner-pending"
    assert acoustic["planned_count"] == 1
    assert acoustic["eligible_count"] == 1
    assert acoustic["attempted"] == 1
    assert acoustic["completed"] == 1
    assert acoustic["failed"] == 0
    assert acoustic["bytes"] > 0
    assert acoustic["reconciles"] is True

    # Exactly the allowed ID reached the encoder/analyzer, exactly once.
    assert drive.range_calls == [fid]

    row = _acoustic_rows(db, fid)[0]
    assert row["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION
    assert row["content_version"] == "f351eee70a40d420c1762104501675f1"
    assert row["status"] == "completed"
    assert row["bpm"] is not None
    assert isinstance(row["bpm"], int)

    after = _plan(db, cfg, fid)
    assert after["acoustic_evidence"]["currency"] == "current"
    assert after["acoustic_evidence"]["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION

    # Existing trusted research metadata and its attempt count are untouched.
    track = _rows(db, "SELECT research_status, research_attempts FROM tracks WHERE file_id=?", (fid,))[0]
    assert track["research_status"] == "success"
    assert int(track["research_attempts"]) == 1
    genres = [c for c in _candidate_rows(db, fid) if (c["source_family"] or "") == "musicbrainz"]
    assert genres and json.loads(genres[0]["genre_json"]) == ["Happy Hardcore"]

    # Any new acoustic candidate is stamped with the current analyzer, never the stale one.
    for cand in _candidate_rows(db, fid):
        if (cand["source_family"] or "") == "local_acoustic":
            prov = _rows(
                db,
                "SELECT source_metadata_json FROM candidate_provenance WHERE candidate_id=?",
                (cand["id"],),
            )
            meta = json.loads(prov[0]["source_metadata_json"]) if prov else {}
            assert meta.get("analyzer_version") == ACOUSTIC_ANALYZER_VERSION


def test_second_run_is_idempotent_and_does_not_touch_research(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "1M_d5a7WsCtQ2AvZih5qMfLNuOyFydra3"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")
    drive = _MemoryDrive({fid: wav_blob})

    first = run_validate(
        cfg, db, scope="library", limit=1, file_ids=[fid], max_mib=16, max_file_mib=16,
        drive_override=drive, providers_override=_NoProviders(), quiet=True,
    )
    assert first["stages"][V.STAGE_ACOUSTIC]["attempted"] == 1
    candidates_after_first = len(_candidate_rows(db, fid))

    second = run_validate(
        cfg, db, scope="library", limit=1, file_ids=[fid], max_mib=16, max_file_mib=16,
        drive_override=drive, providers_override=_NoProviders(), quiet=True,
    )
    assert second["batch"]["selected"] == 0
    assert second["stages"][V.STAGE_ACOUSTIC]["selected"] == 0
    assert drive.range_calls == [fid], "no second transfer for current evidence"
    assert len(_candidate_rows(db, fid)) == candidates_after_first
    assert _rows(db, "SELECT research_attempts FROM tracks WHERE file_id=?", (fid,))[0]["research_attempts"] == 1
    assert "skipped" in second["stages"][V.STAGE_ACOUSTIC]


# ---------------------------------------------------------------------------------------------
# Holds: current evidence and current-version failures never spin
# ---------------------------------------------------------------------------------------------

def test_current_evidence_is_skipped_with_explicit_reason(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "current_low_key"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, key="", key_confidence="LOW")  # current analyzer, unresolved key

    record = _plan(db, cfg, fid)
    assert record["verdict"] == V.VERDICT_HELD
    assert record["verdict_reason"] == "acoustic_evidence_insufficient_no_retry"

    drive = _MemoryDrive({fid: wav_blob})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[fid], limit=1, max_mib=8, max_file_mib=8
    )
    assert summary["attempted"] == 0
    assert summary["skipped"] == 1
    assert summary["per_file"][0]["reason"] == "existing_current_evidence"
    assert summary["per_file"][0]["analyzer_before"] == ACOUSTIC_ANALYZER_VERSION
    assert summary["reconciles"] is True
    assert drive.range_calls == []


def test_current_version_decode_failure_is_held_not_retried(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "current_decode_failure"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, status="decode_error", bpm=None, bpm_confidence="LOW")

    record = _plan(db, cfg, fid)
    assert record["verdict"] == V.VERDICT_HELD
    assert "decode_error" in record["verdict_reason"]

    drive = _MemoryDrive({fid: wav_blob})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[fid], limit=1, max_mib=8, max_file_mib=8
    )
    assert summary["attempted"] == 0
    assert summary["skipped"] == 1
    assert summary["per_file"][0]["reason"] == "current_version_failure:decode_error"
    assert drive.range_calls == []


def test_missing_and_changed_content_evidence_are_both_eligible(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    missing = "no_previous_analysis"
    changed = "content_changed_since_analysis"
    _track(db, missing, size=len(wav_blob))
    _researched(db, missing)
    _track(db, changed, size=len(wav_blob))
    _researched(db, changed)
    _analysis(db, changed, version="previous_content_version")

    assert _plan(db, cfg, missing)["pending_stage"] == V.STAGE_ACOUSTIC
    assert _plan(db, cfg, changed)["acoustic_evidence"]["currency"] == "stale_content"

    drive = _MemoryDrive({missing: wav_blob, changed: wav_blob})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[missing, changed], limit=2, max_mib=32, max_file_mib=16
    )
    assert summary["attempted"] == 2
    assert summary["completed"] == 2
    assert summary["reconciles"] is True
    assert sorted(drive.range_calls) == sorted([missing, changed])


# ---------------------------------------------------------------------------------------------
# Selected-but-unattempted reasons and reconciliation
# ---------------------------------------------------------------------------------------------

def test_four_selected_zero_eligible_each_has_a_reason(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    ids = [f"budget_{i}" for i in range(4)]
    for fid in ids:
        _track(db, fid, size=len(wav_blob))
        _researched(db, fid)
        _analysis(db, fid, analyzer_version="2.0.6.2")

    drive = _MemoryDrive({fid: wav_blob for fid in ids})
    result = run_validate(
        cfg, db, scope="library", limit=4, file_ids=ids,
        max_mib=0.05, max_file_mib=16,
        drive_override=drive, providers_override=_NoProviders(), quiet=False,
    )

    acoustic = result["stages"][V.STAGE_ACOUSTIC]
    assert acoustic["selected"] == 4
    assert acoustic["planned_count"] == 4
    assert acoustic["eligible_count"] == 4
    assert acoustic["attempted"] == 0
    assert acoustic["deferred"] == 4
    assert acoustic["reconciles"] is True
    assert acoustic["skip_reason_counts"] == {"total_byte_budget_exhausted": 4}

    unattempted = {u["file_id"]: u["reason"] for u in acoustic["unattempted"]}
    assert set(unattempted) == set(ids)
    assert set(unattempted.values()) == {"total_byte_budget_exhausted"}

    # The run is a visible no-op, not a silent empty skip.
    assert result["execution"]["totals"]["attempted"] == 0
    assert result["execution"]["totals"]["deferred"] == 4
    assert result["execution"]["no_op_stages"] == ["acoustic"]

    # Nothing was persisted as an outcome for a deferred ID.
    for fid in ids:
        assert _acoustic_rows(db, fid)[0]["analyzer_version"] == "2.0.6.2"


def test_run_limit_and_unknown_ids_are_reported_not_silent(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    ids = ["limit_a", "limit_b"]
    for fid in ids:
        _track(db, fid, size=len(wav_blob))
        _researched(db, fid)
        _analysis(db, fid, analyzer_version="2.0.6.2")

    drive = _MemoryDrive({fid: wav_blob for fid in ids})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=ids, limit=1, max_mib=32, max_file_mib=16
    )
    assert summary["attempted"] == 1
    assert summary["deferred"] == 1
    deferred = [p for p in summary["per_file"] if p["outcome"] == "deferred"]
    assert deferred and deferred[0]["reason"] == "run_limit_reached"
    assert summary["reconciles"] is True

    # Unknown IDs never expand the allowlist and never reach the executor.
    unknown = run_validate(
        cfg, db, scope="library", limit=1, file_ids=["does_not_exist"],
        drive_override=_MemoryDrive({}), quiet=True,
    )
    assert unknown["error"] == "no_known_file_ids"
    assert unknown["selection"]["known_selected"] == 0


def test_out_of_scope_known_id_does_nothing(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "unmapped_known_id"
    db.save_track(
        Track(
            fid,
            "Alaguan - Come Set Me Free (Radio Mix).wav",
            size=len(wav_blob),
            metadata=TrackMetadata(
                version="v1",
                artist="Alaguan",
                title="Come Set Me Free (Radio Mix)",
                identity_origin="embedded",
                identity_confidence="verified_embedded",
            ),
        )
    )
    _sql(db, "UPDATE tracks SET hydration_status='success', hydration_version='v1' WHERE file_id=?", (fid,))

    plan = V.plan_validation(db, cfg, scope="library", file_ids=[fid])
    record = {r["file_id"]: r for r in plan["records"]}[fid]
    assert record["scope_state"].startswith("excluded_")
    assert record["verdict"] == V.VERDICT_EXCLUDED

    drive = _MemoryDrive({fid: wav_blob})
    result = run_validate(
        cfg, db, scope="library", limit=1, file_ids=[fid],
        drive_override=drive, providers_override=_NoProviders(), quiet=True,
    )
    assert result["batch"]["selected"] == 0
    assert result["stages"][V.STAGE_ACOUSTIC]["skipped"] == "no_track_needs_stage"
    assert drive.range_calls == []


def test_missing_audio_source_is_a_skip_that_persists_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "no_drive_no_local"
    _track(db, fid)
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    summary = execute_acoustic_batch(
        cfg, db, None, scope="all", file_ids=[fid], limit=1, max_mib=8, max_file_mib=8
    )
    assert summary["attempted"] == 0
    assert summary["skipped"] == 1
    assert summary["per_file"][0]["reason"] == "missing_audio_source"
    assert summary["reconciles"] is True
    assert _acoustic_rows(db, fid)[0]["analyzer_version"] == "2.0.6.2"


def test_per_file_cap_is_an_explicit_attempted_failure(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "over_per_file_cap"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    drive = _MemoryDrive({fid: wav_blob})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[fid], limit=1, max_mib=64, max_file_mib=0.125
    )
    assert summary["attempted"] == 1
    assert summary["completed"] == 0
    assert summary["failed"] == 1
    assert summary["bytes_transferred"] > 0
    entry = summary["per_file"][0]
    assert entry["status"] == "range_cap_exceeded"
    assert entry["size_over_per_file_cap"] is True
    assert entry["evidence_currency_after"] == "failed"
    row = _acoustic_rows(db, fid)[0]
    assert row["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION
    assert row["status"] == "range_cap_exceeded"
    assert summary["budget"]["per_file_cap_bytes"] == 131072
    assert summary["budget"]["total_cap_bytes"] == 64 * 1024 * 1024


def test_unknown_file_size_is_reported_and_still_attempted(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "unknown_size"
    _track(db, fid, size=0)
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    drive = _MemoryDrive({fid: wav_blob})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[fid], limit=1, max_mib=16, max_file_mib=16
    )
    entry = summary["per_file"][0]
    assert entry["size_known"] is False
    assert entry["size_bytes"] == 0
    assert entry["outcome"] == "attempted"
    assert summary["completed"] == 1


# ---------------------------------------------------------------------------------------------
# Scope, read-only diagnostics and no unrelated work
# ---------------------------------------------------------------------------------------------

def test_vault_track_is_analyzed_by_the_same_executor(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "vault_track"
    _track(db, fid, role="destination", live=False, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    drive = _MemoryDrive({fid: wav_blob})
    result = run_validate(
        cfg, db, scope="library", limit=1, file_ids=[fid], max_mib=16, max_file_mib=16,
        drive_override=drive, providers_override=_NoProviders(), quiet=True,
    )
    assert result["records"][0]["location"] == V.LOCATION_DESTINATION
    assert result["stages"][V.STAGE_ACOUSTIC]["attempted"] == 1
    assert _acoustic_rows(db, fid)[0]["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION


def test_dry_run_is_read_only_and_exports_size_eligibility_and_budget(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "dry_run_id"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")
    before = _rows(db, "SELECT * FROM acoustic_analyses ORDER BY file_id")

    export = tmp_path / "dry_run.json"
    result = run_validate(
        cfg, db, scope="library", limit=1, file_ids=[fid], dry_run=True,
        max_mib=64, max_file_mib=64, export_json=export, quiet=True,
    )
    assert result["mode"] == "dry_run"
    assert result["budget"]["max_mib"] == 64
    assert result["budget"]["max_file_mib"] == 64

    record = result["records"][0]
    assert record["pending_stage"] == V.STAGE_ACOUSTIC
    assert record["file_size_bytes"] == len(wav_blob)
    assert record["size_known"] is True
    assert record["acoustic_execution_eligible"] is True
    assert record["acoustic_execution_reason"].startswith("analyzer_version_stale:2.0.6.2->")

    payload = json.loads(export.read_text())
    row = payload["records"][0]
    assert row["file_size_bytes"] == len(wav_blob)
    assert row["size_known"] is True
    assert row["acoustic_execution_eligible"] is True
    assert payload["budget"]["max_file_mib"] == 64

    assert _rows(db, "SELECT * FROM acoustic_analyses ORDER BY file_id") == before


def _write_silence(path: Path, dur_s: float = 60.0, sr: int = 22050) -> bytes:
    import wave

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * int(dur_s * sr))
    return path.read_bytes()


def test_completed_low_result_supersedes_old_candidate_as_stale(tmp_path):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "low_after_reanalysis"
    version = "f351eee70a40d420c1762104501675f1"
    _track(db, fid)
    _researched(db, fid)
    _analysis(db, fid, bpm=170, key="8A", key_confidence="HIGH", analyzer_version="2.0.6.2")
    with db._get_connection() as conn, conn:
        db._merge_candidates_conn(
            conn,
            fid,
            version,
            [
                Candidate(
                    "Local Acoustic DSP",
                    "Come Set Me Free (Radio Mix)",
                    ["Alaguan"],
                    duration=141.6,
                    bpm=170.0,
                    key="8A",
                    verification="Duration supported",
                    content_version=version,
                    match_confidence="exact",
                    source_family="local_acoustic",
                    source_metadata={"analyzer_version": "2.0.6.2"},
                )
            ],
            "2026-12-02T00:00:00Z",
        )

    blob = _write_silence(tmp_path / "silence.wav")
    drive = _MemoryDrive({fid: blob})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[fid], limit=1, max_mib=16, max_file_mib=16
    )
    assert summary["attempted"] == 1
    row = _acoustic_rows(db, fid)[0]
    assert row["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION
    assert row["status"] == "completed"
    assert (row["bpm_confidence"], row["key_confidence"]) == ("LOW", "LOW")

    # The old 2.0.6.2 candidate is preserved for audit but is no longer active/current evidence.
    old = _rows(db, "SELECT * FROM candidates WHERE file_id=? AND source_family='local_acoustic'", (fid,))
    assert old and all(int(c["is_stale"]) == 1 for c in old)
    assert [c for c in db.get_candidates(fid) if c.source_family == "local_acoustic"] == []
    record = _plan(db, cfg, fid)
    assert record["acoustic_evidence"]["currency"] == "current"
    assert record["verdict"] == V.VERDICT_HELD
    assert record["verdict_reason"] == "acoustic_evidence_insufficient_no_retry"


def test_refused_evidence_is_never_promoted_as_current(tmp_path, wav_blob):
    cfg = _cfg(tmp_path)
    db = _db(cfg)
    fid = "low_result"
    _track(db, fid, size=len(wav_blob))
    _researched(db, fid)
    _analysis(db, fid, analyzer_version="2.0.6.2")

    # A silent/atonal fixture yields no promotable BPM or key: the stale row is superseded, the
    # current row stays LOW, and the track is held rather than re-queued.
    drive = _MemoryDrive({fid: b"RIFF" + b"\x00" * 64})
    summary = execute_acoustic_batch(
        cfg, db, drive, scope="all", file_ids=[fid], limit=1, max_mib=8, max_file_mib=8
    )
    assert summary["attempted"] == 1
    row = _acoustic_rows(db, fid)[0]
    assert row["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION
    assert row["status"] != "completed"
    record = _plan(db, cfg, fid)
    assert record["acoustic_evidence"]["currency"] == "failed"
    assert record["acoustic_evidence"]["retryable"] is False
    assert record["verdict"] == V.VERDICT_HELD
