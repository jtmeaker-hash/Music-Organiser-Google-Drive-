"""v2.2.9 RC2 targeted corrections.

Fix A - read-only completion/eligibility/preview surfaces must never seed artist rules, while the
        default rule still affects evaluation exactly as a persisting load would.
Fix B - placeholder embedded tags ('-', blank, punctuation-only, 'Unknown Artist') must never be
        treated as verified embedded identity, in either tag-extraction format or in hydration.

Every audio fixture here is a real, locally built file: no network, no shared audio dependency.
"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import wave
from pathlib import Path

import pytest
from mutagen.id3 import ID3, TIT2, TPE1
from mutagen.wave import WAVE

from musicvault.config import Config
from musicvault.core.artist_rules import (
    DEFAULT_PEYGAN_RULE,
    ensure_default_artist_rules,
    load_artist_rules,
)
from musicvault.core.audio import extract_embedded_tags_from_stream, extract_metadata_from_file
from musicvault.core.completion import build_completion_report
from musicvault.core.hydrator import apply_fallback_identity
from musicvault.core.matcher import (
    identity_components_complete,
    is_placeholder_identity_component,
    verify_recording_candidate,
)
from musicvault.core.validation import plan_validation
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata


# --------------------------------------------------------------------------- helpers


def _cfg(tmp_path: Path) -> Config:
    cfg = Config(tmp_path)
    cfg.set("SOURCE_FOLDER_ID", "src_root_rc2")
    cfg.set("VAULT_FOLDER_ID", "vlt_root_rc2")
    cfg.set("SHEET_ID", "sheet_rc2")
    cfg.set("DRY_RUN", "True")
    return cfg


def _closed_digest(db_path: Path) -> str:
    """Hash a fully checkpointed, closed database file (no WAL ambiguity)."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    return hashlib.sha256(db_path.read_bytes()).hexdigest()


def _counts(db_path: Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        conn.close()


def _mp3(path: Path, artist: str | None, title: str | None) -> bytes:
    """Valid MPEG1 Layer3 frames plus ID3v2 tags (same shape as the Stage 3 fixture)."""
    frame = b"\xff\xfb\x90\x64" + (b"\x00" * 413)
    path.write_bytes(frame * 40)
    tags = ID3()
    if artist is not None:
        tags.add(TPE1(encoding=3, text=[artist]))
    if title is not None:
        tags.add(TIT2(encoding=3, text=[title]))
    tags.save(path)
    return path.read_bytes()


def _wav_with_id3(path: Path, artist: str | None, title: str | None) -> bytes:
    """Real PCM WAV carrying trailing ID3v2 tags (second supported format)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 800)
    buf.seek(0)
    wav = WAVE(buf)
    if wav.tags is None:
        wav.add_tags()
    if artist is not None:
        wav.tags.add(TPE1(encoding=3, text=[artist]))
    if title is not None:
        wav.tags.add(TIT2(encoding=3, text=[title]))
    wav.save(buf)
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def _add_track(db: Database, file_id: str, artist: str, title: str, genre: str = "Hardstyle") -> None:
    db.save_track(
        Track(
            file_id=file_id,
            name=f"{artist} - {title}.flac",
            size=10_000_000,
            md5=f"md5_{file_id}",
            modified_time="2026-12-01T00:00:00Z",
            parent_id="vlt_root_rc2",
            metadata=TrackMetadata(
                version="v1",
                artist=artist,
                title=title,
                duration=210.0,
                embedded_genre=genre,
                identity_origin="embedded",
                identity_confidence="verified_embedded",
                raw_artist=artist,
                raw_title=title,
            ),
            is_live_source=False,
        )
    )
    with db._get_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO root_membership "
            "(role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES ('destination', 'vlt_root_rc2', ?, 'vlt_hardstyle', '[\"Hardstyle\"]', 's1', 0)",
            (file_id,),
        )
        conn.commit()


# --------------------------------------------------------------------------- Fix B: policy


@pytest.mark.parametrize(
    "value",
    ["", "   ", "-", "--", "???", "...", "_", "N/A", "n.a.", "Unknown Artist", "unknown", " no title "],
)
def test_placeholder_values_are_rejected(value):
    assert is_placeholder_identity_component(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "A-RIZE",
        "D-Block & S-te-Fan",
        "Mr. Traxx",
        "The AssassinZ Archives",
        "Headhunterz",
        "B-Freqz",
        "Toneshifterz",
        "Wildstylez & Noisecontrollers",
        "NV'D",
    ],
)
def test_legitimate_names_are_accepted(value):
    assert is_placeholder_identity_component(value) is False


def test_components_complete_needs_both_real_values():
    assert identity_components_complete("Headhunterz", "Dragonborn") is True
    assert identity_components_complete("The AssassinZ Archives", "-") is False
    assert identity_components_complete("", "Dragonborn") is False
    assert identity_components_complete("Headhunterz", "  ") is False


# --------------------------------------------------------------------------- Fix B: MP3


@pytest.mark.parametrize("title", ["-", "", "   ", "???", "N/A"])
def test_mp3_placeholder_title_is_not_verified_embedded(tmp_path: Path, title: str):
    path = tmp_path / "The AssassinZ Archives - .mp3"
    data = _mp3(path, "The AssassinZ Archives", title)

    stream_meta, recognized = extract_embedded_tags_from_stream(io.BytesIO(data), "track.mp3")
    assert recognized is True
    assert stream_meta.identity_confidence != "verified_embedded"
    assert stream_meta.identity_confidence == "unresolved"
    assert stream_meta.title == ""
    assert stream_meta.artist == "The AssassinZ Archives"
    assert stream_meta.raw_artist == "The AssassinZ Archives"
    # Raw provenance is preserved even when the component is rejected as identity.
    assert stream_meta.raw_title == title.strip()

    file_meta = extract_metadata_from_file(path)
    assert file_meta.identity_confidence != "verified_embedded"


def test_mp3_placeholder_artist_is_not_verified_embedded(tmp_path: Path):
    path = tmp_path / "track.mp3"
    data = _mp3(path, "-", "Real Title")
    meta, _ = extract_embedded_tags_from_stream(io.BytesIO(data), "track.mp3")
    assert meta.identity_confidence == "unresolved"
    assert meta.artist == ""
    assert meta.raw_artist == "-"
    assert meta.title == "Real Title"


def test_mp3_valid_embedded_identity_is_unchanged(tmp_path: Path):
    path = tmp_path / "track.mp3"
    data = _mp3(path, "D-Block & S-te-Fan", "Ghost (Radio Edit)")
    meta, _ = extract_embedded_tags_from_stream(io.BytesIO(data), "track.mp3")
    assert meta.identity_confidence == "verified_embedded"
    assert meta.artist == "D-Block & S-te-Fan"
    assert meta.title == "Ghost (Radio Edit)"


def test_mp3_empty_title_keeps_filename_fallback_non_verified(tmp_path: Path):
    path = tmp_path / "The AssassinZ Archives - ID3 Title From Filename.mp3"
    _mp3(path, "The AssassinZ Archives", "")
    meta = extract_metadata_from_file(path)
    assert meta.identity_confidence != "verified_embedded"
    assert meta.identity_confidence in ("title_only", "filename_ambiguous")


def test_wav_placeholder_title_second_format(tmp_path: Path):
    path = tmp_path / "The AssassinZ Archives - .wav"
    data = _wav_with_id3(path, "The AssassinZ Archives", "-")
    meta, recognized = extract_embedded_tags_from_stream(io.BytesIO(data), path.name)
    assert recognized is True
    assert meta.identity_confidence == "unresolved"
    assert meta.raw_title == "-"


# --------------------------------------------------------------------------- Fix B: hydration


def test_hydrator_never_promotes_placeholder_title(tmp_path: Path):
    path = tmp_path / "track.mp3"
    data = _mp3(path, "The AssassinZ Archives", "-")
    stream_meta, _ = extract_embedded_tags_from_stream(io.BytesIO(data), "track.mp3")

    final_meta, status, method = apply_fallback_identity(
        stream_meta, "The AssassinZ Archives - Filename Title.mp3"
    )
    assert final_meta.identity_confidence != "verified_embedded"
    assert status != "success"
    assert method != "embedded"


def test_hydrator_never_re_promotes_filename_identity(tmp_path: Path):
    """A filename fallback result must never be labelled verified embedded by the hydrator."""
    meta = TrackMetadata(
        version="v1",
        artist="The AssassinZ Archives",
        title="Filename Title",
        duration=200.0,
        identity_origin="filename fallback",
        identity_confidence="title_only",
    )
    final_meta, status, method = apply_fallback_identity(meta, "whatever.mp3")
    assert final_meta.identity_confidence != "verified_embedded"
    assert status != "success"
    assert method != "embedded"


def test_hydrator_keeps_verified_embedded_regression(tmp_path: Path):
    meta = TrackMetadata(
        version="v1",
        artist="Headhunterz",
        title="Dragonborn",
        duration=210.0,
        identity_origin="embedded",
        identity_confidence="verified_embedded",
    )
    final_meta, status, method = apply_fallback_identity(meta, "Headhunterz - Dragonborn.flac")
    assert final_meta.identity_confidence == "verified_embedded"
    assert status == "success"
    assert method == "embedded"


def test_hydrator_sheet_identity_still_used_for_placeholder_tag(tmp_path: Path):
    path = tmp_path / "track.mp3"
    data = _mp3(path, "The AssassinZ Archives", "-")
    stream_meta, _ = extract_embedded_tags_from_stream(io.BytesIO(data), "track.mp3")
    final_meta, status, method = apply_fallback_identity(
        stream_meta, "The AssassinZ Archives - .mp3", ("Sheet Artist", "Sheet Title")
    )
    assert final_meta.identity_confidence == "sheet_exact_id"
    assert final_meta.identity_origin == "sheet_exact_id"
    assert method == "sheet_exact_id"


# --------------------------------------------------------------------------- Fix B: downstream


def test_recording_verifier_does_not_verify_placeholder_query():
    state = verify_recording_candidate(
        query_artist="The AssassinZ Archives",
        query_title="-",
        identity_confidence="title_only",
        local_isrc="",
        local_duration=210.0,
        candidate_title="-",
        candidate_artists=["The AssassinZ Archives"],
        candidate_isrc="NL-RC2-26-00001",
        candidate_duration=210.0,
    )
    assert state == "Title-only review"


# --------------------------------------------------------------------------- Fix A


def _peygan_db(cfg: Config) -> Database:
    db = Database(cfg.db_path)
    _add_track(db, "F_PEYGAN_1", "Peygan", "Famous", genre="Euphoric Hardstyle")
    db.save_candidates(
        "F_PEYGAN_1",
        [
            Candidate(
                provider="MusicBrainz",
                source_family="musicbrainz",
                title="Famous",
                artists=["Peygan"],
                duration=210.0,
                isrc="NL-RC2-26-00002",
                genre=["Euphoric Hardstyle"],
                verification="ISRC supported",
                match_confidence=0.97,
            )
        ],
        content_version="v1",
    )
    return db


def test_read_only_load_injects_default_without_writing(tmp_path: Path):
    cfg = _cfg(tmp_path)
    _peygan_db(cfg)
    db = Database(cfg.db_path)
    before = _closed_digest(cfg.db_path)

    rules = load_artist_rules(db=db, config=cfg, active_only=True, seed_defaults=False, ephemeral_defaults=True)

    assert [r.rule_id for r in rules] == [DEFAULT_PEYGAN_RULE.rule_id]
    after = _closed_digest(cfg.db_path)
    assert after == before
    counts = _counts(cfg.db_path)
    assert counts.get("artist_rules", 0) == 0
    assert counts.get("artist_rules_audit", 0) == 0


def test_seed_defaults_false_without_ephemeral_returns_no_default(tmp_path: Path):
    cfg = _cfg(tmp_path)
    _peygan_db(cfg)
    db = Database(cfg.db_path)
    before = _closed_digest(cfg.db_path)

    rules = load_artist_rules(db=db, config=cfg, active_only=True, seed_defaults=False)
    assert rules == []
    assert _closed_digest(cfg.db_path) == before


def test_explicit_initialization_still_seeds_and_is_idempotent(tmp_path: Path):
    cfg = _cfg(tmp_path)
    _peygan_db(cfg)
    db = Database(cfg.db_path)

    first = load_artist_rules(db=db, config=cfg)
    assert [r.rule_id for r in first] == [DEFAULT_PEYGAN_RULE.rule_id]
    counts = _counts(cfg.db_path)
    assert counts["artist_rules"] == 1
    assert counts["artist_rules_audit"] == 1

    load_artist_rules(db=db, config=cfg)
    again = _counts(cfg.db_path)
    assert again["artist_rules"] == 1
    assert again["artist_rules_audit"] == 1


def _strip_volatile(value):
    """Drop run timestamps so two evaluations of the same state compare byte-for-byte."""
    volatile = ("utc", "now", "generated")
    if isinstance(value, dict):
        return {
            k: _strip_volatile(v)
            for k, v in sorted(value.items())
            if not any(token in k.lower() for token in volatile)
        }
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def _rule_sensitive(records: list[dict]) -> dict:
    return {r["file_id"]: _strip_volatile(r) for r in records}


def test_plan_validation_is_read_only_and_keeps_default_rule_semantics(tmp_path: Path):
    (tmp_path / "unseeded").mkdir()
    unseeded_cfg = _cfg(tmp_path / "unseeded")
    unseeded_db = _peygan_db(unseeded_cfg)
    before = _closed_digest(unseeded_cfg.db_path)
    unseeded_plan = plan_validation(unseeded_db, unseeded_cfg, scope="library")
    assert _closed_digest(unseeded_cfg.db_path) == before
    assert _counts(unseeded_cfg.db_path).get("artist_rules", 0) == 0

    (tmp_path / "seeded").mkdir()
    seeded_cfg = _cfg(tmp_path / "seeded")
    seeded_db = _peygan_db(seeded_cfg)
    ensure_default_artist_rules(seeded_db)
    seeded_plan = plan_validation(seeded_db, seeded_cfg, scope="library")

    assert _rule_sensitive(unseeded_plan["records"]) == _rule_sensitive(seeded_plan["records"])
    # The injected default must still change the evaluation: dropping it (empty rule list) must
    # produce a different record for the same track. Otherwise the parity above would be hollow.
    without_rules = plan_validation(unseeded_db, unseeded_cfg, scope="library", artist_rules=[])
    assert _rule_sensitive(unseeded_plan["records"]) != _rule_sensitive(without_rules["records"])


def test_plan_validation_requests_read_only_artist_rules(tmp_path: Path, monkeypatch):
    from musicvault.core import artist_rules as ar_module

    cfg = _cfg(tmp_path)
    db = _peygan_db(cfg)
    seen: dict = {}
    real = ar_module.load_artist_rules

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ar_module, "load_artist_rules", spy)
    plan_validation(db, cfg, scope="library")
    assert seen.get("seed_defaults") is False
    assert seen.get("ephemeral_defaults") is True


def test_completion_report_does_not_write(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = _peygan_db(cfg)
    before = _closed_digest(cfg.db_path)
    counts_before = _counts(cfg.db_path)

    report = build_completion_report(db, cfg, scope="all")

    assert report["denominator"] == 1
    assert _closed_digest(cfg.db_path) == before
    assert _counts(cfg.db_path) == counts_before
    assert _counts(cfg.db_path).get("artist_rules", 0) == 0


def test_completion_report_repeat_calls_are_stable(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = _peygan_db(cfg)
    before = _closed_digest(cfg.db_path)
    first = build_completion_report(db, cfg, scope="all")
    second = build_completion_report(db, cfg, scope="all")
    assert _closed_digest(cfg.db_path) == before
    assert json.dumps(_strip_volatile(first), sort_keys=True, default=str) == json.dumps(
        _strip_volatile(second), sort_keys=True, default=str
    )
