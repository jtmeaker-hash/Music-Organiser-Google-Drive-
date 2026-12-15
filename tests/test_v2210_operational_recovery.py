"""Synthetic offline tests for v2.2.10 exact-ID operational BPM/key recovery.

All fixtures are synthetic. No real provider, Sheet, Drive or Serper client is constructed.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.metadata_recovery import (
    ATTRIBUTION,
    BENCHMARK_IDS,
    DEFAULT_SELECTION_SHA256,
    export_metadata_recovery_report,
    run_metadata_recovery,
    verify_selection,
)
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata
from musicvault.providers.base import ProviderCallOutcome, ProviderStatus
from musicvault.providers.getsongbpm import GetSongBPMProvider


def _candidate(
    title: str,
    *,
    artist: str = "Artist",
    duration: float = 200.0,
    bpm: float | None = 174.0,
    key: str | None = "8A",
    url: str = "https://getsongbpm.com/song/test",
    attribution_ok: bool = True,
    raw_key: str = "8A",
    raw_open_key: str = "8A",
    raw_key_of: str = "A minor",
) -> Candidate:
    metadata = {
        "evidence_origin": "getsongbpm_song_search",
        "raw_key": raw_key,
        "raw_open_key": raw_open_key,
        "raw_key_of": raw_key_of,
        "licence": "CC BY 4.0",
        "attribution": ATTRIBUTION,
        "persistence": "allowed_with_attribution",
        "identity_scope": "song_entity",
    }
    if not attribution_ok:
        metadata = {"evidence_origin": "getsongbpm_song_search"}
    return Candidate(
        provider="GetSongBPM",
        title=title,
        artists=[artist],
        duration=duration,
        bpm=bpm,
        key=key,
        source_family="getsongbpm",
        match_confidence="exact",
        url=url,
        source_metadata=metadata,
    )


def _setup_config(tmp_path: Path, *, terms: bool = True, api_key: str | None = "test-secret-key-123") -> Config:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(cfg_dir)
    cfg.set("SOURCE_FOLDER_ID", "src-root")
    cfg.set("VAULT_FOLDER_ID", "vault-root")
    if terms:
        cfg.set("TERMS_CLEARED_PROVIDERS", "getsongbpm")
    if api_key is not None:
        cfg.set("GETSONGBPM_API_KEY", api_key)
    cfg.set("SERPER_ENABLED", "False")
    cfg.set("SERPER_TERMS_CLEARED", "False")
    return cfg


def _make_tracks(cfg: Config, specs: list[dict]) -> Database:
    db = Database(Path(cfg.db_path))
    for index, spec in enumerate(specs):
        fid = spec["file_id"]
        role = spec.get("role", "source")
        meta = TrackMetadata(
            version=spec.get("version", "v1"),
            artist=spec.get("artist", "Artist"),
            title=spec.get("title", f"Song {index}"),
            duration=float(spec.get("duration", 200.0)),
            isrc=spec.get("isrc", ""),
            embedded_bpm=spec.get("embedded_bpm", ""),
            embedded_key=spec.get("embedded_key", ""),
            identity_confidence=spec.get("identity_confidence", "verified_embedded"),
        )
        db.save_track(
            Track(
                file_id=fid,
                name=f"{fid}.flac",
                is_live_source=role == "source",
                metadata=meta,
            )
        )
        with db._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO root_membership "
                "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
                "VALUES (?, ?, ?, '', '[]', 1, 0)",
                (role, "src-root" if role == "source" else "vault-root", fid),
            )
    return db


def _write_selection(tmp_path: Path, entries: list[dict]) -> tuple[Path, Path, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    ids_path = tmp_path / "pilot_ids.txt"
    ids_path.write_text("\n".join(entry["file_id"] for entry in entries) + "\n", encoding="utf-8")
    payload = {"version": "v2.2.10_synthetic", "selection": entries}
    selection_path = tmp_path / "pilot_selection.json"
    raw = json.dumps(payload, indent=2).encode("utf-8")
    selection_path.write_bytes(raw)
    return ids_path, selection_path, hashlib.sha256(raw).hexdigest()


def _fake_provider(handler):
    class _Fake:
        def __init__(self) -> None:
            self.api_key = "test-secret-key-123"
            self.request_count = 0
            self.max_requests = 50
            self.calls: list[tuple[str, str]] = []

        def search_detailed(self, artist, title, isrc=None):
            self.calls.append((artist, title))
            self.request_count += 1
            return handler(artist, title, len(self.calls))

    return _Fake()


def _ok(candidates):
    return candidates, ProviderCallOutcome(
        provider="GetSongBPM",
        status=ProviderStatus.OK,
        http_status=200,
        data={"search": [{} for _ in candidates]},
        request_made=True,
    )


def test_selection_hash_ids_roles_fields_and_benchmark_fail_closed(tmp_path):
    # Verify the exact owner-shape verifier on a synthetic 25-entry manifest.
    entries = []
    for i in range(25):
        fid = f"P{i:02d}"
        entries.append(
            {
                "file_id": fid,
                "role": "source" if i < 13 else "vault",
                "requested_fields": ["bpm", "key"] if i < 18 else ["key"],
                "artist": "Artist",
                "title": f"Song {i}",
            }
        )
    ids_path, sel_path, sha = _write_selection(tmp_path, entries)
    selection = verify_selection(
        ids_file=ids_path,
        selection_json=sel_path,
        expected_selection_sha256=sha,
        expected_count=25,
        enforce_pilot_shape=True,
    )
    assert len(selection["ids"]) == 25
    assert selection["roles"] == {"source": 13, "vault": 12}
    assert selection["requested_fields_total"] == 43
    assert selection["requested_fields_by_field"] == {"bpm": 18, "key": 25}

    # Wrong hash fails closed.
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        verify_selection(
            ids_file=ids_path,
            selection_json=sel_path,
            expected_selection_sha256="0" * 64,
            expected_count=25,
        )

    # Duplicate ID file fails closed.
    bad_ids = tmp_path / "dupes.txt"
    bad_ids.write_text("P00\nP00\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        verify_selection(ids_file=bad_ids, expected_selection_sha256="", expected_count=2)

    # Benchmark ID is always excluded.
    with pytest.raises(ValueError, match="benchmark"):
        verify_selection(
            file_ids=[next(iter(BENCHMARK_IDS)), "P01"],
            expected_selection_sha256="",
            expected_count=2,
        )

    # Wrong requested-field shape fails closed when pilot shape is enforced.
    broken = json.loads(sel_path.read_text(encoding="utf-8"))
    broken["selection"][0]["requested_fields"] = ["bpm"]
    broken_path = tmp_path / "broken_selection.json"
    raw = json.dumps(broken).encode("utf-8")
    broken_path.write_bytes(raw)
    with pytest.raises(ValueError, match="requested-field split"):
        verify_selection(
            ids_file=ids_path,
            selection_json=broken_path,
            expected_selection_sha256=hashlib.sha256(raw).hexdigest(),
            expected_count=25,
            enforce_pilot_shape=True,
        )

    # Selection JSON must match the IDs file exactly.
    out_of_order = entries[::-1]
    ids2, sel2, sha2 = _write_selection(tmp_path / "other", out_of_order[:2])
    with pytest.raises(ValueError, match="does not exactly match"):
        verify_selection(
            ids_file=ids_path,
            selection_json=sel2,
            expected_selection_sha256=sha2,
            expected_count=25,
        )
    assert ids2.exists()


def test_missing_selected_db_id_and_role_mismatch_fail_closed(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(
        cfg,
        [
            {"file_id": "ID0", "role": "source", "title": "Song 0"},
            {"file_id": "ID1", "role": "destination", "title": "Song 1"},
        ],
    )
    with pytest.raises(ValueError, match="missing from the database"):
        run_metadata_recovery(
            cfg,
            db,
            file_ids=["ID0", "NOPE"],
            expected_selection_sha256="",
            expected_count=2,
            dry_run=True,
        )
    entries = [
        {"file_id": "ID0", "role": "vault", "requested_fields": ["bpm", "key"]},
        {"file_id": "ID1", "role": "vault", "requested_fields": ["bpm", "key"]},
    ]
    ids_path, sel_path, sha = _write_selection(tmp_path, entries)
    with pytest.raises(ValueError, match="role verification failed"):
        run_metadata_recovery(
            cfg,
            db,
            ids_file=ids_path,
            selection_json=sel_path,
            expected_selection_sha256=sha,
            expected_count=2,
            dry_run=True,
        )


def test_dry_run_makes_zero_network_calls_and_zero_db_writes(tmp_path, monkeypatch):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(
        cfg,
        [
            {"file_id": "ID0", "role": "source", "title": "Song 0"},
            {"file_id": "ID1", "role": "destination", "title": "Song 1"},
        ],
    )
    before = Path(cfg.db_path).read_bytes()

    def _forbidden(*args, **kwargs):
        raise AssertionError("dry-run must not construct a provider or make any network call")

    monkeypatch.setattr("musicvault.core.metadata_recovery._make_provider", _forbidden)
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        fields="bpm-key",
        dry_run=True,
        allow_network=False,
    )
    assert report["status"] == "dry_run_ok"
    assert report["exit_code"] == 0
    assert report["network_requests_made"] == 0
    assert report["provider"]["requests_total"] == 0
    assert report["serper"]["calls"] == 0
    assert report["serper"]["credits_spent"] == 0
    assert report["serper"]["enabled"] is False
    assert report["serper"]["terms_cleared"] is False
    assert report["safety"]["production_remains_hold"] is True
    assert report["metrics"]["requested_fields_total"] == 4
    assert report["metrics"]["attempted_fields"] == 0
    assert Path(cfg.db_path).read_bytes() == before


def test_exact_id_isolation_provider_filter_attribution_and_planner_parity(tmp_path, monkeypatch):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(
        cfg,
        [
            {"file_id": "ID0", "role": "source", "title": "Song 0"},
            {"file_id": "ID1", "role": "destination", "title": "Song 1"},
            {"file_id": "UNRELATED", "role": "source", "title": "Other Song"},
        ],
    )

    fake = _fake_provider(lambda artist, title, n: _ok([_candidate(title, artist=artist)]))
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        fields="bpm-key",
        dry_run=False,
        allow_network=True,
        provider_client=fake,
    )
    assert report["status"] == "completed"
    assert report["exit_code"] == 0
    assert fake.calls == [("Artist", "Song 0"), ("Artist", "Song 1")]
    assert all("Other" not in title for _, title in fake.calls)
    assert db.get_candidates("UNRELATED") == []
    assert report["metrics"]["requested_fields_total"] == 4
    assert report["metrics"]["attempted_fields"] == 4
    assert report["metrics"]["success_fields"] == 4
    assert report["metrics"]["newly_usable_medium"] == 4
    assert report["metrics"]["newly_usable_high"] == 0
    assert report["metrics"]["durable_in_snapshot"] == 4
    assert report["metrics"]["sheet_ready_baseline_fields"] == 0
    assert report["metrics"]["sheet_ready_post_fields"] == 4
    assert report["metrics"]["newly_sheet_ready_fields"] == 4
    assert report["provider"]["only_provider"] == "GetSongBPM"
    assert report["provider"]["provider_filter"] == "getsongbpm"
    assert report["provider"]["requests_total"] == 2
    assert report["safety"]["other_provider_calls"] == 0
    assert report["safety"]["serper_calls"] == 0
    assert report["persistence"]["status"] == "committed"
    assert report["persistence"]["transaction"] == "committed"
    assert report["persistence"]["protected_rows_unchanged"] is True
    assert report["persistence"]["integrity_after_ok"] is True
    assert report["persistence"]["backup_path"]
    assert Path(report["persistence"]["backup_path"]).exists()

    # Persisted candidate carries visible CC BY 4.0 attribution/backlink provenance.
    stored = db.get_candidates("ID0")
    assert len(stored) == 1
    assert stored[0].source_family == "getsongbpm"
    assert stored[0].source_metadata["licence"] == "CC BY 4.0"
    assert "https://getsongbpm.com" in stored[0].source_metadata["attribution"]
    assert stored[0].source_metadata["persistence"] == "allowed_with_attribution"
    assert stored[0].source_metadata["raw_open_key"] == "8A"

    # Existing read-only Sheet planner parity on an exact 2-track library.
    from musicvault.cli.v225 import run_sheet_field_plan

    with db._get_connection() as conn:
        conn.execute("DELETE FROM root_membership WHERE file_id = 'UNRELATED'")
        conn.execute("DELETE FROM tracks WHERE file_id = 'UNRELATED'")
    direct_plan = run_sheet_field_plan(cfg, db, scope="library")
    assert direct_plan["plan_sha256"] == report["post"]["sheet_plan_sha256"]
    assert direct_plan["writes"] == 4
    assert report["sheet_plan_contract"]["planner"] == "musicvault.core.sheet_field_plan.build_sheet_plan"
    assert report["sheet_plan_contract"]["live_sheet_read"] is False

    # Export attribution is visible in summary JSON/CSV and sanitized.
    out = export_metadata_recovery_report(report, cfg, tmp_path / "reports")
    assert out["readback_ok"] is True
    summary_text = Path(out["summary_md"]).read_text(encoding="utf-8")
    assert "GetSongBPM (CC BY 4.0)" in summary_text
    assert "https://getsongbpm.com" in summary_text
    serialized = Path(out["report_json"]).read_text(encoding="utf-8")
    assert "test-secret-key-123" not in serialized
    assert "test-secret-key-123" not in summary_text
    manual_csv = Path(out["manual_review_csv"]).read_text(encoding="utf-8")
    assert "file_id" in manual_csv
    manifest = json.loads(Path(out["manifest_json"]).read_text(encoding="utf-8"))
    assert manifest["readback_ok"] is True
    assert manifest["attribution"]["backlink"] == "https://getsongbpm.com"
    assert all(item["readback_ok"] for item in manifest["files"])


def test_missing_credential_terms_and_auth_rate_quota_stops_make_no_writes(tmp_path, monkeypatch):
    # Missing credential: no provider construction, no network, fail closed.
    cfg = _setup_config(tmp_path / "nokey", api_key=None)
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    before = Path(cfg.db_path).read_bytes()
    monkeypatch.setattr(
        "musicvault.core.metadata_recovery._make_provider",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not construct provider")),
    )
    rep = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
    )
    assert rep["status"] == "provider_not_configured"
    assert rep["exit_code"] == 2
    assert rep["network_requests_made"] == 0
    assert Path(cfg.db_path).read_bytes() == before
    monkeypatch.undo()

    # Terms not cleared: no network and each requested field is a terms hold.
    cfg_terms = _setup_config(tmp_path / "terms", terms=False)
    db_terms = _make_tracks(
        cfg_terms, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}]
    )
    before_terms = Path(cfg_terms.db_path).read_bytes()
    rep_terms = run_metadata_recovery(
        cfg_terms,
        db_terms,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
    )
    assert rep_terms["status"] == "terms_hold"
    assert rep_terms["exit_code"] == 2
    assert rep_terms["provider"]["terms_cleared"] is False
    assert rep_terms["metrics"]["terms_holds"] == 4
    assert rep_terms["network_requests_made"] == 0
    assert Path(cfg_terms.db_path).read_bytes() == before_terms

    # Auth / rate / quota stop immediately after the first lookup and roll back nothing.
    for status, expected_reason in (
        (ProviderStatus.AUTH_ERROR, "provider_auth_error"),
        (ProviderStatus.RATE_LIMITED, "provider_rate_limited"),
        (ProviderStatus.QUOTA_EXCEEDED, "provider_quota_exceeded"),
    ):
        case_dir = tmp_path / f"stop_{status.value}"
        cfg_stop = _setup_config(case_dir)
        db_stop = _make_tracks(
            cfg_stop,
            [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}],
        )
        before_stop = Path(cfg_stop.db_path).read_bytes()

        def _stop_handler(artist, title, n, _status=status):
            return [], ProviderCallOutcome(
                provider="GetSongBPM",
                status=_status,
                http_status=401 if _status == ProviderStatus.AUTH_ERROR else 429,
                error="stop-now",
                error_kind="test_stop",
                request_made=True,
            )

        fake = _fake_provider(_stop_handler)
        rep_stop = run_metadata_recovery(
            cfg_stop,
            db_stop,
            file_ids=["ID0", "ID1"],
            expected_selection_sha256="",
            expected_count=2,
            dry_run=False,
            allow_network=True,
            provider_client=fake,
        )
        assert rep_stop["status"] == "provider_stop"
        assert rep_stop["exit_code"] == 2
        assert rep_stop["stop_reason"] == expected_reason
        assert len(fake.calls) == 1
        assert rep_stop["provider"]["initial_requests"] == 1
        assert rep_stop["provider"]["refinement_requests"] == 0
        assert rep_stop["persistence"]["status"] == "not_attempted"
        assert Path(cfg_stop.db_path).read_bytes() == before_stop
        assert db_stop.get_candidates("ID0") == []


def test_request_budget_and_provider_pacing_with_real_client(tmp_path):
    cfg = _setup_config(tmp_path)
    specs = [
        {
            "file_id": f"ID{i:02d}",
            "role": "source" if i < 13 else "destination",
            "title": f"Song {i} (Radio Edit)",
            "version": "v1",
        }
        for i in range(25)
    ]
    db = _make_tracks(cfg, specs)
    calls: list[dict] = []
    sleeps: list[float] = []
    clock = [0.0]

    class _Resp:
        ok = True
        status_code = 200
        headers: dict = {}
        text = '{"search": []}'

        def json(self):
            return {"search": []}

    provider = GetSongBPMProvider(
        api_key="test-secret-key-123",
        max_requests=50,
        db=None,
        default_delay=1.25,
        sleep_fn=lambda seconds: (sleeps.append(float(seconds)), clock.__setitem__(0, clock[0] + float(seconds))),
        clock_mono=lambda: clock[0],
    )

    def _fake_get(url, params=None, headers=None, timeout=20):
        calls.append({"url": url, "params": dict(params or {})})
        return _Resp()

    provider.session.get = _fake_get
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=[spec["file_id"] for spec in specs],
        expected_selection_sha256="",
        expected_count=25,
        fields="bpm-key",
        dry_run=False,
        allow_network=True,
        max_initial=25,
        max_refinements=25,
        provider_client=provider,
    )
    assert report["status"] == "completed"
    assert len(calls) == 50
    assert report["provider"]["initial_requests"] == 25
    assert report["provider"]["refinement_requests"] == 25
    assert report["provider"]["requests_total"] == 50
    assert report["provider"]["initial_request_cap"] == 25
    assert report["provider"]["refinement_request_cap"] == 25
    # One initial request per exact ID and at most one bounded refinement per exact ID.
    assert len({c["params"]["lookup"] for c in calls}) == 50
    assert any("Radio Edit" in c["params"]["lookup"] for c in calls)
    # Provider pacing floor is enforced (default 1.25s > 1.2s floor).
    assert len(sleeps) == 49
    assert all(value >= 1.2 for value in sleeps)
    assert all(value == pytest.approx(1.25) for value in sleeps)
    # Secret never appears in report.
    assert "test-secret-key-123" not in json.dumps(report, sort_keys=True)


def test_attribution_missing_is_terms_hold_and_not_persisted(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    fake = _fake_provider(
        lambda artist, title, n: _ok([_candidate(title, artist=artist, attribution_ok=False)])
    )
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=fake,
    )
    assert report["status"] == "completed"
    assert report["metrics"]["terms_holds"] == 4
    assert report["metrics"]["newly_usable_medium"] == 0
    assert report["persistence"]["status"] == "nothing_to_persist"
    assert db.get_candidates("ID0") == []
    assert all(row["source_authority"].startswith("No authoritative") for row in report["manual_review_rows"])
    assert all("attribution_or_licence_metadata_missing" in row["reason"] for row in report["manual_review_rows"])


def test_open_key_conversion_integer_bpm_and_visible_backlink(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(
        cfg,
        [
            {"file_id": "ID0", "title": "Song 0"},
            {"file_id": "ID1", "title": "Song 1"},
        ],
    )

    def handler(artist, title, n):
        key = "1m" if title == "Song 0" else "1d"
        cand = _candidate(
            title,
            artist=artist,
            bpm=174.4,
            key=key,
            raw_key=key,
            raw_open_key=key,
            raw_key_of="",
        )
        return _ok([cand])

    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=_fake_provider(handler),
    )
    assert report["status"] == "completed"
    tracks = {t["file_id"]: t for t in report["tracks"]}
    assert tracks["ID0"]["field_results"]["bpm"]["post_value"] == "174"
    assert tracks["ID0"]["field_results"]["key"]["post_value"] == "8A"
    assert tracks["ID1"]["field_results"]["key"]["post_value"] == "8B"
    assert db.get_candidates("ID0")[0].key == "8A"
    assert db.get_candidates("ID0")[0].source_metadata["raw_open_key"] == "1m"
    assert db.get_candidates("ID1")[0].key == "8B"
    assert report["attribution"]["text"] == ATTRIBUTION
    assert report["attribution"]["backlink"] == "https://getsongbpm.com"


def test_edition_safety_rejects_radio_edit_for_extended_mix(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(
        cfg,
        [
            {"file_id": "ID0", "title": "Song 0 (Extended Mix)", "duration": 260.0},
            {"file_id": "ID1", "title": "Song 1 (Original Mix)", "duration": 200.0},
        ],
    )

    def handler(artist, title, n):
        # Wrong edition for both local tracks.
        wrong = "Song 0 (Radio Edit)" if "Song 0" in title else "Song 1 (Extended Mix)"
        return _ok([_candidate(wrong, artist=artist, duration=260.0 if "Song 0" in wrong else 200.0)])

    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=_fake_provider(handler),
    )
    assert report["metrics"]["success_fields"] == 0
    assert report["metrics"]["newly_usable_medium"] + report["metrics"]["newly_usable_high"] == 0
    assert report["metrics"]["conflict_holds"] == 4
    assert db.get_candidates("ID0") == []
    assert db.get_candidates("ID1") == []
    assert report["manual_review_rows"]
    assert all(row["outcome"] == "conflict_hold" for row in report["manual_review_rows"])


def test_conflicting_key_abstains_while_valid_bpm_resolves(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])

    def handler(artist, title, n):
        if title == "Song 0":
            return _ok(
                [
                    _candidate(title, artist=artist, bpm=174.0, key="8A", url="https://getsongbpm.com/song/a"),
                    _candidate(title, artist=artist, bpm=174.0, key="9A", url="https://getsongbpm.com/song/b"),
                ]
            )
        return _ok([_candidate(title, artist=artist, bpm=174.0, key="8A")])

    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=_fake_provider(handler),
    )
    tracks = {t["file_id"]: t for t in report["tracks"]}
    bpm = tracks["ID0"]["field_results"]["bpm"]
    key = tracks["ID0"]["field_results"]["key"]
    assert bpm["outcome"] == "newly_usable"
    assert bpm["post_value"] == "174"
    assert key["outcome"] == "conflict_hold"
    assert key["reason"] == "key_conflict"
    assert key["conflict_values"] == ["8A", "9A"]
    assert key["post_value"] == ""
    assert report["metrics"]["newly_usable_medium"] == 3  # BPM+key on ID1, BPM on ID0
    assert report["metrics"]["conflict_holds"] == 1
    assert report["metrics"]["durable_in_snapshot"] == 3
    # Manual review row for the conflicting key includes both permitted candidate values and links.
    row = next(r for r in report["manual_review_rows"] if r["file_id"] == "ID0" and r["missing_field"] == "key")
    assert "8A" in row["permitted_proposed_values"] and "9A" in row["permitted_proposed_values"]
    assert "getsongbpm.com/song/a" in row["source_links"]
    assert "getsongbpm.com/song/b" in row["source_links"]
    assert "key-override" in row["override_path"]


def test_manual_lock_and_typed_bpm_are_preserved_and_corroboration_separated(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(
        cfg,
        [
            {"file_id": "ID0", "role": "source", "title": "Song 0", "embedded_bpm": "174"},
            {"file_id": "ID1", "role": "destination", "title": "Song 1", "embedded_bpm": "165"},
        ],
    )
    db.set_manual_field_lock("ID0", "bpm", "174", source="manual_override", note="owner verified typed BPM")
    db.set_manual_field_lock("ID1", "bpm", "165", source="manual_override", note="owner verified typed BPM")
    entries = [
        {"file_id": "ID0", "role": "source", "requested_fields": ["bpm", "key"]},
        {"file_id": "ID1", "role": "destination", "requested_fields": ["bpm", "key"]},
    ]
    ids_path, sel_path, sha = _write_selection(tmp_path, entries)

    def handler(artist, title, n):
        return _ok([_candidate(title, artist=artist, bpm=174.0 if title == "Song 0" else 180.0, key="8A")])

    report = run_metadata_recovery(
        cfg,
        db,
        ids_file=ids_path,
        selection_json=sel_path,
        expected_selection_sha256=sha,
        expected_count=2,
        fields="bpm-key",
        dry_run=False,
        allow_network=True,
        provider_client=_fake_provider(handler),
    )
    tracks = {t["file_id"]: t for t in report["tracks"]}
    assert tracks["ID0"]["field_results"]["bpm"]["outcome"] == "corroborative"
    assert tracks["ID0"]["field_results"]["bpm"]["post_value"] == "174"
    assert tracks["ID1"]["field_results"]["bpm"]["outcome"] == "manual_lock_preserved"
    assert tracks["ID1"]["field_results"]["bpm"]["post_value"] == "165"
    assert report["persistence"]["protected_rows_unchanged"] is True
    locks = db.get_manual_field_locks(["ID0", "ID1"])
    assert locks["ID0"]["bpm"]["value"] == "174"
    assert locks["ID1"]["bpm"]["value"] == "165"
    assert report["metrics"]["corroborative_fields"] == 1
    assert report["metrics"]["conflict_holds"] == 1
    # Locked BPM columns are never proposed as Sheet writes.
    assert tracks["ID1"]["field_results"]["bpm"]["sheet_ready_post"] is False
    assert tracks["ID0"]["field_results"]["bpm"]["sheet_ready_post"] is False
    row = next(
        r for r in report["manual_review_rows"] if r["file_id"] == "ID1" and r["missing_field"] == "bpm"
    )
    assert "set_manual_field_lock" in row["override_path"]
    assert row["outcome"] == "manual_lock_preserved"


def test_half_double_tempo_button_uses_existing_tempo_resolver_without_genre_guess(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    # Give ID0 an authoritative Hardstyle parent from a recording-specific catalogue candidate.
    hardstyle = Candidate(
        provider="MusicBrainz",
        title="Song 0",
        artists=["Artist"],
        duration=200.0,
        source_family="musicbrainz",
        verification="Duration supported",
        match_confidence="exact",
        genre=["Hardstyle"],
        source_metadata={"evidence_origin": "musicbrainz_recording", "genre_evidence_kind": "recording_specific"},
    )
    db.save_candidates("ID0", [hardstyle], content_version="v1")

    def handler(artist, title, n):
        if title == "Song 0":
            return _ok(
                [
                    _candidate(title, artist=artist, bpm=87.0, key="8A", url="https://getsongbpm.com/song/slow"),
                    _candidate(title, artist=artist, bpm=174.0, key="8A", url="https://getsongbpm.com/song/fast"),
                ]
            )
        return _ok([_candidate(title, artist=artist, bpm=87.0, key="8A")])

    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=_fake_provider(handler),
    )
    tracks = {t["file_id"]: t for t in report["tracks"]}
    bpm0 = tracks["ID0"]["field_results"]["bpm"]
    assert bpm0["outcome"] == "newly_usable"
    assert bpm0["post_value"] == "174"
    assert bpm0["tempo_resolution"]["octave_adjusted"] is True
    # Without an authoritative uptempo parent genre, 87 is not guessed into 174.
    bpm1 = tracks["ID1"]["field_results"]["bpm"]
    assert bpm1["post_value"] == "87"


def test_production_config_and_db_path_guard_refuses_live_without_mutation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    prod_cfg_dir = home / ".config" / "musicvault"
    prod_cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MUSICVAULT_CONFIG_DIR", str(prod_cfg_dir))
    cfg = Config(prod_cfg_dir)
    cfg.set("SOURCE_FOLDER_ID", "src-root")
    cfg.set("VAULT_FOLDER_ID", "vault-root")
    cfg.set("TERMS_CLEARED_PROVIDERS", "getsongbpm")
    cfg.set("GETSONGBPM_API_KEY", "test-secret-key-123")
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    before = Path(cfg.db_path).read_bytes()
    fake = _fake_provider(lambda artist, title, n: _ok([_candidate(title, artist=artist)]))
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=fake,
    )
    assert report["status"] == "production_guard_stop"
    assert report["exit_code"] == 2
    assert fake.calls == []
    assert Path(cfg.db_path).read_bytes() == before
    assert report["safety"]["production_db_written"] is False


def test_prior_owner_snapshot_path_is_refused_for_live_persistence(tmp_path, monkeypatch):
    import musicvault.core.metadata_recovery as recovery_module

    prior_dir = tmp_path / "prior_owner_config"
    prior_dir.mkdir()
    monkeypatch.setattr(recovery_module, "PRIOR_OWNER_SNAPSHOT_DIR", prior_dir)
    cfg = Config(prior_dir)
    cfg.set("SOURCE_FOLDER_ID", "src-root")
    cfg.set("VAULT_FOLDER_ID", "vault-root")
    cfg.set("TERMS_CLEARED_PROVIDERS", "getsongbpm")
    cfg.set("GETSONGBPM_API_KEY", "test-secret-key-123")
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    before = Path(cfg.db_path).read_bytes()
    fake = _fake_provider(lambda artist, title, n: _ok([_candidate(title, artist=artist)]))
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=fake,
    )
    assert report["status"] == "production_guard_stop"
    assert report["stop_reason"] == "production_config_or_db_refused"
    assert report["exit_code"] == 2
    assert fake.calls == []
    assert Path(cfg.db_path).read_bytes() == before


def test_transaction_rollback_preserves_db_on_persistence_failure(tmp_path, monkeypatch):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    before = Path(cfg.db_path).read_bytes()

    def _explode(self, conn, file_id, current_version, incoming_candidates, now_iso):
        conn.execute(
            "INSERT INTO candidates (file_id, provider, title, artists_json, verification, created_utc) "
            "VALUES (?, 'GetSongBPM', 'partial', '[]', 'Duration supported', ?)",
            (file_id, now_iso),
        )
        raise RuntimeError("simulated persistence failure")

    monkeypatch.setattr(Database, "_merge_candidates_conn", _explode)
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=False,
        allow_network=True,
        provider_client=_fake_provider(lambda artist, title, n: _ok([_candidate(title, artist=artist)])),
    )
    assert report["status"] == "persistence_failed"
    assert report["exit_code"] == 2
    assert report["persistence"]["status"] == "rolled_back"
    assert "simulated persistence failure" in report["persistence"]["error"]
    assert report["persistence"]["backup_path"]
    assert Path(report["persistence"]["backup_path"]).exists()
    assert db.get_candidates("ID0") == []
    assert db.get_candidates("ID1") == []
    assert db.get_track("ID0") is not None and db.get_track("ID1") is not None
    assert db.verify_integrity()[0] is True


def test_exports_partial_copy_failure_is_visible_and_copy_never_overwrites(tmp_path):
    cfg = _setup_config(tmp_path)
    db = _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    report = run_metadata_recovery(
        cfg,
        db,
        file_ids=["ID0", "ID1"],
        expected_selection_sha256="",
        expected_count=2,
        dry_run=True,
    )
    out_dir = tmp_path / "reports"
    good_download = tmp_path / "Download"
    good_exports = tmp_path / "Download" / "MusicVault" / "Exports"
    bad_copy_target = tmp_path / "not_a_directory"
    bad_copy_target.write_text("file blocks mkdir", encoding="utf-8")

    first = export_metadata_recovery_report(
        report,
        cfg,
        out_dir,
        [bad_copy_target, good_download, good_exports],
    )
    assert len(first["files"]) == 5
    assert len(first["copies"]) == 8  # 4 files x 2 working targets; bad target is reported
    assert first["copy_errors"]
    assert first["readback_ok"] is False
    assert all(item["readback_ok"] for item in first["files"])
    assert all(item["readback_ok"] for item in first["copies"])
    assert len(first["manifest_copies"]) == 2
    assert all(item["readback_ok"] for item in first["manifest_copies"])
    manifest = json.loads(Path(first["manifest_json"]).read_text(encoding="utf-8"))
    assert manifest["copy_errors"]
    assert len(manifest["copies"]) == 8
    for copy in first["copies"]:
        target = Path(copy["target_path"])
        assert target.exists()
        assert hashlib.sha256(target.read_bytes()).hexdigest() == copy["source_sha256"]
        assert copy["overwritten"] is False

    # Re-exporting the same run never overwrites existing context-named copies or outputs.
    existing = Path(first["copies"][0]["target_path"])
    original = existing.read_bytes()
    second = export_metadata_recovery_report(report, cfg, out_dir, [good_download, good_exports])
    assert second["readback_ok"] is True
    assert existing.read_bytes() == original
    new_targets = [Path(c["target_path"]) for c in second["copies"]]
    assert any("__2" in p.name for p in new_targets)
    assert all(p.exists() for p in new_targets)
    assert all(p.read_bytes() != b"" for p in new_targets)
    assert len(second["files"]) == 5
    assert all(f["readback_ok"] for f in second["files"])


def test_cli_dry_run_read_only_wiring_and_android_style_copy(tmp_path):
    cfg = _setup_config(tmp_path)
    _make_tracks(cfg, [{"file_id": "ID0", "title": "Song 0"}, {"file_id": "ID1", "title": "Song 1"}])
    out_dir = tmp_path / "reports"
    download = tmp_path / "Download"
    exports = tmp_path / "Download" / "MusicVault" / "Exports"
    env = {
        **dict(__import__("os").environ),
        "MUSICVAULT_CONFIG_DIR": str(cfg.config_dir),
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "musicvault",
            "recover-metadata",
            "--file-id",
            "ID0",
            "--file-id",
            "ID1",
            "--expected-selection-sha256",
            "",
            "--expected-count",
            "2",
            "--fields",
            "bpm-key",
            "--dry-run",
            "--output-dir",
            str(out_dir),
            "--copy-to-dir",
            str(download),
            "--copy-to-dir",
            str(exports),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DRY-RUN (zero network)" in proc.stdout
    assert "Serper calls / credits:     0 / 0" in proc.stdout
    assert list(out_dir.glob("*_report.json"))
    assert list(out_dir.glob("*_manifest.json"))
    assert list(download.glob("*_report.json"))
    assert list(exports.glob("*_report.json"))
    manifest_path = next(out_dir.glob("*_manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["readback_ok"] is True
    assert manifest["safety"]["production_db_written"] is False
    assert manifest["serper"]["credits_spent"] == 0
