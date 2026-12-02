"""
MusicVault v2.0.6 regression & accuracy suite:
- First-party local acoustic BPM & Camelot key DSP (bounded WAV seeking, half-time/double-time, Slowtempo, noise rejection, HIGH corroboration, internal LOW retention)
- Per-provider terms clearance & licensing verification (`TERMS_CLEARED_PROVIDERS`, Discogs CC0 zero-cache check, AudioMeta block, SonoVault tier gate)
- Independent CC0 / first-party evidence sufficiency (unblocking `MusicBrainz + Discogs` and `Local Acoustic + AudioMeta`)
- SonoVault Section 7 rolling 30-day cache-TTL audit & transactional cleanup
- Expanded subgenre taxonomy without confidence inflation + strict track-specific precedence over artist-level rules
- Resumable single-folder (`--folder-id`) stage plan & idempotent acoustic batch execution
"""
from __future__ import annotations

import io
import json
import math
import random
import struct
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from musicvault.config import Config
from musicvault.core.acoustic import TARGET_SR, analyze_local_audio_file, analyze_pcm_windows
from musicvault.core.artist_rules import ArtistRule
from musicvault.core.inventory import scan_root
from musicvault.core.licensing import audit_and_cleanup_sonovault, resolve_cleared_families
from musicvault.core.rules import build_track_proposal, field_decision, planned_row
from musicvault.core.scan_orchestrator import build_resumable_scan_plan, execute_acoustic_batch
from musicvault.core.sheets_sync import build_tracks_write_preview
from musicvault.db import Database, DatabaseMigrationError
from musicvault.models import Candidate, TrackMetadata
from musicvault.services.sheets import validate_and_index_tracks_sheet


def _write_synth_wav(
    path: Path,
    bpm: float,
    chord_seq: list[list[float]],
    dur_s: float = 38.0,
    sr: int = 22050,
    half_time_kick: bool = False,
) -> Path:
    n = int(dur_s * sr)
    beat_p = 60.0 / (bpm * 0.5 if half_time_kick else bpm)
    sub_p = 60.0 / bpm
    pcm = bytearray()
    for i in range(n):
        t = i / float(sr)
        pb = t % beat_p
        kick = math.exp(-pb * 28.0) * math.sin(2.0 * math.pi * (110.0 * math.exp(-pb * 18.0) + 45.0) * pb)
        ph = t % sub_p
        hat = 0.18 * math.exp(-ph * 75.0) * math.sin(2.0 * math.pi * 1850.0 * ph)
        chord = chord_seq[int(t / 2.0) % len(chord_seq)]
        bass = 0.24 * math.sin(2.0 * math.pi * (chord[0] * 0.5) * t)
        harm = bass + sum(0.16 * math.sin(2.0 * math.pi * f * t) + 0.06 * math.sin(4.0 * math.pi * f * t) for f in chord)
        val = max(-0.98, min(0.98, 0.52 * kick + hat + harm))
        pcm.extend(struct.pack("<h", int(val * 32767.0)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    return path


def test_v206_local_acoustic_bpm_key_octave_and_noise_rejection(tmp_path: Path):
    # 1. Unassisted 150 BPM + A minor (8A: Am - Dm - E - Am) WAV file
    wav_150 = _write_synth_wav(
        tmp_path / "hardstyle_150_8a.wav",
        150.0,
        [[220.0, 261.63, 329.63], [146.83, 174.61, 220.0], [164.81, 207.65, 246.94], [220.0, 261.63, 329.63]],
    )
    res_150 = analyze_local_audio_file(wav_150, file_id="f150")
    assert res_150.bpm == 150
    assert res_150.bpm_confidence == "MEDIUM"
    # Standalone uncorroborated acoustic key is retained in `acoustic_analyses`, NOT promoted to Candidate/Tracks!
    assert res_150.key == "8A"
    assert res_150.key_confidence == "LOW"
    from musicvault.models import Track
    cand_uncorr = res_150.to_candidate(Track(file_id="f150", name="hardstyle_150_8a.wav"))
    assert cand_uncorr is not None
    assert cand_uncorr.bpm == 150.0
    assert cand_uncorr.key is None

    # Corroborated by independent metadata -> promotes BOTH BPM and Key to HIGH!
    res_150_high = analyze_local_audio_file(
        wav_150, file_id="f150h", corroborating_bpms=[150.0], corroborating_keys=["8A"]
    )
    assert res_150_high.bpm_confidence == "HIGH"
    assert res_150_high.key_confidence == "HIGH"
    cand_corr = res_150_high.to_candidate(Track(file_id="f150h", name="hardstyle_150_8a.wav"))
    assert cand_corr is not None
    assert cand_corr.bpm == 150.0
    assert cand_corr.key == "8A"

    # Conflicting reference BPM/Key -> downgraded to LOW and flagged for review!
    res_conflict = analyze_local_audio_file(
        wav_150, file_id="f150c", corroborating_bpms=[125.0], corroborating_keys=["3B"]
    )
    assert res_conflict.bpm_confidence == "LOW"
    assert "conflicts" in res_conflict.bpm_reason
    assert res_conflict.key_confidence == "LOW"
    assert "conflicts" in res_conflict.key_reason
    assert res_conflict.to_candidate(Track(file_id="f150c", name="hardstyle_150_8a.wav")) is None

    # 2. Half-time 77.5 BPM kick under Hardstyle -> corrected to 155 BPM; under Slowtempo -> preserved!
    wav_ht = _write_synth_wav(
        tmp_path / "halftime_77_5.wav",
        155.0,
        [[220.0, 261.63, 329.63]],
        half_time_kick=True,
    )
    res_ht = analyze_local_audio_file(wav_ht, file_id="fht", parent_genre="Hardstyle")
    assert res_ht.bpm == 155
    assert res_ht.bpm_confidence == "MEDIUM"

    wav_slow = _write_synth_wav(tmp_path / "slow_85.wav", 85.0, [[220.0, 261.63, 329.63]])
    res_slow = analyze_local_audio_file(wav_slow, file_id="fslow", parent_genre="Hardstyle", subgenre="Slowtempo")
    assert res_slow.bpm == 85
    assert res_slow.bpm_confidence == "MEDIUM"

    # 3. Atonal white noise -> rejected as LOW on both BPM and Key (Candidate is None!)
    import array
    rng = random.Random(99)
    noise = array.array("f", [rng.uniform(-0.25, 0.25) for _ in range(int(18.0 * TARGET_SR))])
    res_noise = analyze_pcm_windows([noise, noise], file_id="fnoise")
    assert res_noise.bpm_confidence == "LOW"
    assert res_noise.key_confidence == "LOW"
    from musicvault.models import Track
    assert res_noise.to_candidate(Track(file_id="fnoise", name="noise.wav")) is None


def test_v206_per_provider_licensing_verification_and_cc0_sufficiency(tmp_path: Path):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)

    # Default: only open/first-party families cleared
    with db._get_connection() as conn:
        cleared0, audit0 = resolve_cleared_families(cfg, conn=conn)
    assert {"musicbrainz", "local_acoustic", "embedded", "manual", "artist_rule", "hdrr"} <= cleared0
    assert "discogs" not in cleared0
    assert "audiometa" not in cleared0
    assert "sonovault" not in cleared0

    # Requesting discogs + audiometa + sonovault in TERMS_CLEARED_PROVIDERS:
    # - discogs passes (CC0 factual, 0 raw provider_cache rows)
    # - audiometa blocked (unverified proprietary without ALLOW_UNVERIFIED_TERMS_OVERRIDE)
    # - sonovault blocked on free tier (Section 7)
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,audiometa,sonovault")
    with db._get_connection() as conn:
        cleared1, audit1 = resolve_cleared_families(cfg, conn=conn)
    assert "discogs" in cleared1
    assert "audiometa" not in cleared1
    assert "sonovault" not in cleared1
    assert audit1["audiometa"]["cleared"] is False
    assert audit1["sonovault"]["cleared"] is False

    # If raw discogs payload exists in provider_cache, licensing verification fails closed!
    with db._get_connection() as conn, conn:
        conn.execute(
            "INSERT INTO provider_cache(cache_key, provider, response_json, created_utc) VALUES ('k1', 'Discogs', '{}', '2026-12-01T00:00:00Z')"
        )
        cleared_fail, audit_fail = resolve_cleared_families(cfg, conn=conn)
        assert "discogs" not in cleared_fail
        assert "raw payload" in audit_fail["discogs"]["reason"]

    # Independent CC0 / First-Party Evidence Sufficiency:
    # MusicBrainz (CC0) + Discogs (un-cleared) agreeing on 'Hardstyle' -> writes MEDIUM_PROVISIONAL citing musicbrainz, NOT TERMS_HOLD!
    meta = TrackMetadata(artist="Headhunterz", title="Dragonborn", duration=215.0)
    c_mb = Candidate(
        provider="MusicBrainz",
        title="Dragonborn",
        artists=["Headhunterz"],
        duration=215.0,
        genre=["hardstyle"],
        verification="Duration supported",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    c_dc = Candidate(
        provider="Discogs release",
        title="Dragonborn",
        artists=["Headhunterz"],
        duration=215.0,
        genre=["Hardstyle"],
        verification="Duration supported",
        source_family="discogs",
        genre_evidence_kind="recording_specific",
    )
    c_ac = Candidate(
        provider="Local Acoustic DSP",
        title="Dragonborn",
        artists=["Headhunterz"],
        duration=215.0,
        bpm=150.0,
        verification="Duration supported",
        source_family="local_acoustic",
    )
    c_am = Candidate(
        provider="AudioMeta",
        title="Dragonborn",
        artists=["Headhunterz"],
        duration=215.0,
        bpm=150.0,
        key="8A",
        verification="Duration supported",
        source_family="audiometa",
    )
    cands = [c_mb, c_dc, c_ac, c_am]
    prop = build_track_proposal(meta, cands, file_id="f_suff")
    old_row = ["Dragonborn", "Headhunterz", "Unclassified", "Needs Review", "", ""] + [""] * 21
    new_row, decs, changed = planned_row(
        cands, prop, old_row, save_medium=True, provider_terms_cleared=False
    )
    assert new_row[2] == "Hardstyle"
    assert decs["genre"] == "MEDIUM_PROVISIONAL"  # Open CC0 MusicBrainz alone is MEDIUM!
    assert new_row[4] == "150"
    assert decs["bpm"] == "MEDIUM_PROVISIONAL"    # First-party local_acoustic alone is MEDIUM!
    assert decs["key"] == "TERMS_HOLD"            # Key came ONLY from AudioMeta -> stays TERMS_HOLD!
    assert set(changed) == {"genre", "bpm"}


def test_v206_sonovault_section7_ttl_audit_and_cleanup(tmp_path: Path):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    expired_ts = (now - timedelta(days=35)).isoformat()
    fresh_ts = (now - timedelta(days=5)).isoformat()

    with db._get_connection() as conn, conn:
        conn.execute(
            """
            INSERT INTO candidates(file_id, provider, title, artists_json, bpm, verification, created_utc, updated_utc, content_version, is_stale, match_confidence, source_family)
            VALUES ('f_old', 'SonoVault', 'Old', '["A"]', 150.0, 'Duration supported', ?, ?, 'v1', 0, 'exact', 'sonovault')
            """,
            (expired_ts, expired_ts),
        )
        old_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO candidate_provenance(candidate_id, raw_source_genre_json, genre_evidence_kind, source_metadata_json) VALUES (?, '[]', 'recording_specific', '{}')",
            (old_id,),
        )
        conn.execute(
            """
            INSERT INTO candidates(file_id, provider, title, artists_json, bpm, verification, created_utc, updated_utc, content_version, is_stale, match_confidence, source_family)
            VALUES ('f_new', 'SonoVault', 'New', '["B"]', 155.0, 'Duration supported', ?, ?, 'v2', 0, 'exact', 'sonovault')
            """,
            (fresh_ts, fresh_ts),
        )

    dry = audit_and_cleanup_sonovault(db, cfg, apply=False, now_utc=now)
    assert dry["candidates_audit"]["total_sonovault_candidates"] == 2
    assert dry["candidates_audit"]["expired_past_ttl_count"] == 1
    assert dry["candidates_audit"]["within_ttl_count"] == 1
    assert dry["cleanup_actions"]["purged_candidates"] == 0

    with pytest.raises(DatabaseMigrationError):
        audit_and_cleanup_sonovault(db, cfg, apply=True, now_utc=now)

    bak = db.create_verified_backup("pre_sv_test")
    app = audit_and_cleanup_sonovault(db, cfg, apply=True, verified_backup_path=bak, now_utc=now)
    assert app["cleanup_actions"]["purged_candidates"] == 1
    assert app["cleanup_actions"]["purged_candidate_provenance"] == 1

    dry_after = audit_and_cleanup_sonovault(db, cfg, apply=False, now_utc=now)
    assert dry_after["candidates_audit"]["total_sonovault_candidates"] == 1
    assert dry_after["candidates_audit"]["expired_past_ttl_count"] == 0


def test_v206_expanded_subgenres_and_track_evidence_precedence_over_artist_rules():
    # 1. Newly mapped unambiguous subgenres promote cleanly at MEDIUM without inflating multi-style releases
    meta_dp = TrackMetadata(artist="Kordhell", title="Land of Fire", duration=140.0)
    c_dp = Candidate(
        provider="MusicBrainz",
        title="Land of Fire",
        artists=["Kordhell"],
        duration=140.0,
        genre=["drift phonk"],
        verification="Duration supported",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    prop_dp = build_track_proposal(meta_dp, [c_dp], file_id="f_dp")
    assert prop_dp["genre"] == "Hip-Hop"
    assert prop_dp["subgenre"] == "Drift Phonk"
    assert field_decision([c_dp], "subgenre", prop_dp)[0] == "MEDIUM"

    # Multi-subgenre release ('Electro House' + 'Progressive House') abstains on subgenre instead of guessing!
    c_multi = Candidate(
        provider="Discogs release",
        title="Club Mix",
        artists=["Artist"],
        duration=200.0,
        genre=["House", "Electro House", "Progressive House"],
        verification="Duration supported",
        source_family="discogs",
        genre_evidence_kind="recording_specific",
    )
    prop_multi = build_track_proposal(TrackMetadata(artist="Artist", title="Club Mix", duration=200.0), [c_multi])
    assert prop_multi["genre"] == "House"
    assert prop_multi["subgenre"] == ""
    assert field_decision([c_multi], "subgenre", prop_multi)[0] == "LOW"

    # 2. Track-specific recording evidence takes precedence over artist-level explicit_override rule!
    ar_default = ArtistRule(
        rule_id="AR-TEST-01",
        artist_name="TestArtist",
        enabled=True,
        approval_status="approved",
        verification_status="user_verified",
        explicit_override_genre="Hardstyle",
        explicit_override_subgenre="Rawstyle",
        track_exceptions=[{"match_type": "title", "match_value": "Special VIP", "allowed": "Hardcore>Uptempo"}],
    )
    c_house = Candidate(
        provider="MusicBrainz",
        title="Side Project",
        artists=["TestArtist"],
        duration=190.0,
        genre=["house", "electro house"],
        verification="Duration supported",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    prop_side = build_track_proposal(
        TrackMetadata(artist="TestArtist", title="Side Project", duration=190.0),
        [c_house],
        artist_rules=[ar_default],
    )
    # Recording-verified track-level House/Electro House beats artist-level Hardstyle/Rawstyle default!
    assert prop_side["genre"] == "House"
    assert prop_side["subgenre"] == "Electro House"

    # When NO track-specific catalogue genre exists, artist-level rule fills cleanly;
    # and when track-specific exception ('Special VIP') matches, track_exception overrides!
    prop_fallback = build_track_proposal(
        TrackMetadata(artist="TestArtist", title="Unknown ID", duration=180.0),
        [],
        artist_rules=[ar_default],
    )
    assert prop_fallback["genre"] == "Hardstyle"
    assert prop_fallback["subgenre"] == "Rawstyle"

    c_house_vip = Candidate(
        provider="MusicBrainz",
        title="Special VIP",
        artists=["TestArtist"],
        duration=180.0,
        genre=["house", "electro house"],
        verification="Duration supported",
        source_family="musicbrainz",
        genre_evidence_kind="recording_specific",
    )
    prop_exc = build_track_proposal(
        TrackMetadata(artist="TestArtist", title="Special VIP", duration=180.0),
        [c_house_vip],
        artist_rules=[ar_default],
    )
    assert prop_exc["genre"] == "Hardcore"
    assert prop_exc["subgenre"] == "Uptempo"


def test_v206_single_folder_resumable_orchestration_and_idempotent_acoustic_batch(tmp_path: Path):
    cfg = Config(tmp_path)
    db = Database(cfg.db_path)

    class TwoFolderDrive:
        def scan_inventory(self, root):
            if root == cfg.source_folder_id:
                yield {"id": "f_target_1", "name": "Track1.wav", "parents": ["folder_A"], "scanned_parent": "folder_A", "md5Checksum": "m1"}
                yield {"id": "f_target_2", "name": "Track2.wav", "parents": ["folder_A"], "scanned_parent": "folder_A", "md5Checksum": "m2"}
                yield {"id": "f_other_1", "name": "Other.wav", "parents": ["folder_B"], "scanned_parent": "folder_B", "md5Checksum": "m3"}
            else:
                return
                yield

    scan_root(db, TwoFolderDrive(), cfg.source_folder_id, "source")
    scan_root(db, TwoFolderDrive(), cfg.vault_folder_id, "destination")
    for fid, ver in (("f_target_1", "m1"), ("f_target_2", "m2"), ("f_other_1", "m3")):
        db.update_hydration_result(fid, "success", ver, method="embedded_ranged", metadata=TrackMetadata(version=ver, artist="DJ", title=fid, duration=38.0))

    w1 = _write_synth_wav(tmp_path / "t1.wav", 150.0, [[220.0, 261.63, 329.63], [174.61, 220.0, 261.63]])
    w2 = _write_synth_wav(tmp_path / "t2.wav", 128.0, [[261.63, 329.63, 392.0], [196.0, 246.94, 293.66]])

    plan_before = build_resumable_scan_plan(db, cfg, scope="source", folder_id="folder_A")
    assert plan_before["total_selected"] == 2
    ac_stage_b = next(s for s in plan_before["stages"] if s["stage"] == "acoustic")
    assert ac_stage_b["pending"] == 2

    batch1 = execute_acoustic_batch(
        cfg, db, None, scope="source", folder_id="folder_A", limit=10,
        local_files_by_id={"f_target_1": w1, "f_target_2": w2},
    )
    assert batch1["attempted"] == 2
    assert batch1["candidates_promoted"] == 2
    assert db.get_acoustic_analysis("f_other_1") is None  # Strictly isolated to folder_A!

    # Second run without --force is 100% idempotent (0 tracks re-analyzed)
    batch2 = execute_acoustic_batch(
        cfg, db, None, scope="source", folder_id="folder_A", limit=10,
        local_files_by_id={"f_target_1": w1, "f_target_2": w2},
    )
    assert batch2["attempted"] == 0

    plan_after = build_resumable_scan_plan(db, cfg, scope="source", folder_id="folder_A")
    ac_stage_a = next(s for s in plan_after["stages"] if s["stage"] == "acoustic")
    assert ac_stage_a["completed"] == 2
    assert ac_stage_a["pending"] == 0
