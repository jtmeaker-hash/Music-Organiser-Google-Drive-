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


def _encode_wav_to_flac_with_tags(
    wav_path: Path,
    flac_path: Path,
    tags: dict[str, str] | None = None,
    inject_picture_bytes: int = 0,
    build_seektable: bool = True,
) -> Path:
    import shutil
    import subprocess
    from musicvault.core.acoustic import (
        _parse_flac_utf8_uint,
        inspect_flac_stream_metadata,
        resolve_ffmpeg_binary,
        validate_flac_frame_header,
    )

    ff = resolve_ffmpeg_binary()
    if not ff:
        raise RuntimeError(
            "This test needs a working ffmpeg to build FLAC fixtures; install ffmpeg or set "
            "FFMPEG_BINARY to a capability-validated binary"
        )
    cmd = [ff, "-y", "-v", "error", "-i", str(wav_path)]
    for k, v in (tags or {}).items():
        cmd.extend(["-metadata", f"{k}={v}"])
    cmd.append(str(flac_path))
    subprocess.run(cmd, check=True, timeout=30)

    raw = flac_path.read_bytes()
    meta = inspect_flac_stream_metadata(io.BytesIO(raw), known_size=len(raw))
    assert meta is not None
    si = meta["streaminfo"]
    audio_off = meta["audio_data_offset"]
    audio_body = raw[audio_off:]

    extra_blocks: list[tuple[int, bytes]] = []
    if build_seektable and not meta["seekpoints"]:
        # Scan real encoded FLAC frames to construct an exact RFC 9639 SEEKTABLE (btype=3)
        st_buf = bytearray()
        min_bs = int(si["min_blocksize"])
        step_bytes = max(8192, len(audio_body) // 16)
        probe = 0
        last_s = -1
        while probe + 16 < len(audio_body):
            idx = audio_body.find(b"\xff", probe)
            if idx < 0 or idx + 16 >= len(audio_body):
                break
            if (audio_body[idx + 1] & 0xFC) == 0xF8 and validate_flac_frame_header(audio_body, idx, si):
                u_res = _parse_flac_utf8_uint(audio_body, idx + 4)
                if u_res is not None:
                    num_val = u_res[0]
                    samp_num = num_val if (audio_body[idx + 1] & 0x01) else num_val * min_bs
                    if samp_num > last_s:
                        st_buf.extend(struct.pack(">QQH", samp_num, idx, min_bs))
                        last_s = samp_num
                        probe = idx + step_bytes
                        continue
            probe = idx + 1
        if st_buf:
            extra_blocks.append((3, bytes(st_buf)))

    if inject_picture_bytes > 0:
        extra_blocks.append((6, b"\xaa" * inject_picture_bytes))

    if extra_blocks:
        # Parse existing metadata blocks and append SEEKTABLE / PICTURE before audio_body
        pos = 4
        orig_blocks: list[tuple[int, bytes]] = []
        while pos < audio_off:
            bh = raw[pos : pos + 4]
            is_last = bool(bh[0] & 0x80)
            bt = bh[0] & 0x7F
            bl = (bh[1] << 16) | (bh[2] << 8) | bh[3]
            orig_blocks.append((bt, raw[pos + 4 : pos + 4 + bl]))
            pos += 4 + bl
            if is_last:
                break
        # Place SEEKTABLE right after STREAMINFO (and PICTURE after SEEKTABLE, BEFORE VORBIS_COMMENT!)
        all_blocks = [orig_blocks[0]] + extra_blocks + orig_blocks[1:]
        rebuilt = bytearray(b"fLaC")
        for i_b, (bt, bd) in enumerate(all_blocks):
            fl = (0x80 if i_b == len(all_blocks) - 1 else 0x00) | bt
            ln = len(bd)
            rebuilt.extend(bytes([fl, (ln >> 16) & 0xFF, (ln >> 8) & 0xFF, ln & 0xFF]))
            rebuilt.extend(bd)
        rebuilt.extend(audio_body)
        flac_path.write_bytes(bytes(rebuilt))
    return flac_path


def _strip_or_corrupt_flac_seektable(flac_bytes: bytes, *, corrupt: bool = False) -> bytes:
    """Remove SEEKTABLE (or corrupt its sample monotonicity) and optionally inject fake 0xFFF8 bytes before audio."""
    assert flac_bytes[:4] == b"fLaC"
    pos = 4
    blocks: list[tuple[int, bytes]] = []
    while pos + 4 <= len(flac_bytes):
        hdr = flac_bytes[pos : pos + 4]
        is_last = bool(hdr[0] & 0x80)
        btype = hdr[0] & 0x7F
        blen = (hdr[1] << 16) | (hdr[2] << 8) | hdr[3]
        body = flac_bytes[pos + 4 : pos + 4 + blen]
        pos += 4 + blen
        if btype == 3:
            if corrupt and len(body) >= 36:
                # Make second seekpoint sample_number smaller than first (non-monotonic corruption!)
                b_mut = bytearray(body)
                struct.pack_into(">QQH", b_mut, 0, 500000, 1000, 4096)
                struct.pack_into(">QQH", b_mut, 18, 100, 500, 4096)
                blocks.append((btype, bytes(b_mut)))
        else:
            blocks.append((btype, body))
        if is_last:
            break
    audio_tail = flac_bytes[pos:]
    # Inject fake 0xFFF8 sync markers at the start of audio_tail to prove bare sync bytes never fool frame validation!
    bogus_sync = b"\xff\xf8\x99\x18\x00\x99\xde\xad\xbe\xef\xff\xf9\xf0\x0f\x00\x00"
    out = bytearray(b"fLaC")
    for idx, (bt, bd) in enumerate(blocks):
        flag = (0x80 if idx == len(blocks) - 1 else 0x00) | bt
        ln = len(bd)
        out.extend(bytes([flag, (ln >> 16) & 0xFF, (ln >> 8) & 0xFF, ln & 0xFF]))
        out.extend(bd)
    out.extend(bogus_sync)
    out.extend(audio_tail)
    return bytes(out)


def _make_memory_drive_service(files_by_id: dict[str, bytes]):
    from musicvault.services.range_reader import DriveRangeReader, RangeFetchResult

    class MemoryRangedDrive:
        def open_range_reader(
            self,
            file_id: str,
            budget,
            known_size: int = 0,
            expected_md5: str = "",
            block_size: int = 65536,
            max_file_bytes: int = 10 * 1024 * 1024,
        ):
            blob = files_by_id[file_id]
            total = len(blob)

            def _fetcher(start: int, end: int, max_allowed: int) -> RangeFetchResult:
                real_end = min(end, total - 1)
                chunk = blob[start : real_end + 1]
                budget.record(len(chunk))
                return RangeFetchResult(
                    status_code=206,
                    headers={"content-range": f"bytes {start}-{real_end}/{total}", "etag": f'"etag-{file_id}"'},
                    data=chunk,
                    bytes_transferred=len(chunk),
                )

            raw = DriveRangeReader(
                fetcher=_fetcher,
                known_size=known_size or total,
                block_size=block_size,
                max_file_bytes=max_file_bytes,
            )
            return io.BufferedReader(raw, buffer_size=block_size)

    return MemoryRangedDrive()


def test_v206_flac_midfile_seeking_seektable_framesync_corrupt_and_short_tracks(tmp_path: Path):
    from musicvault.core.acoustic import (
        analyze_drive_track_ranged,
        inspect_flac_stream_metadata,
        validate_flac_frame_header,
    )
    from musicvault.models import Track
    from musicvault.services.range_reader import ByteBudgetTracker

    # Build a 72-second WAV with a 20-second beatless intro (0..20s) followed by 155 BPM + 8A drops (20..72s)
    sr = 22050
    n_intro = 20 * sr
    pcm = bytearray(b"\x00\x00" * n_intro)
    beat_wav = _write_synth_wav(
        tmp_path / "drop_52s.wav",
        155.0,
        [[220.0, 261.63, 329.63], [146.83, 174.61, 220.0]],
        dur_s=52.0,
        sr=sr,
    )
    with wave.open(str(beat_wav), "rb") as wf:
        pcm.extend(wf.readframes(wf.getnframes()))
    intro_drop_wav = tmp_path / "anthem_intro_then_155.wav"
    with wave.open(str(intro_drop_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))

    # Encode to FLAC with a 384 KiB PICTURE block to verify cover art is skipped via seek!
    flac_seek = _encode_wav_to_flac_with_tags(
        intro_drop_wav,
        tmp_path / "anthem_seektable.flac",
        tags={"ARTIST": "DJ Anthem", "TITLE": "Festival Intro", "INITIALKEY": "Am", "BPM": "155"},
        inject_picture_bytes=393216,
    )
    raw_seek = flac_seek.read_bytes()

    # 1. Validated SEEKTABLE mid-file jump skips 20s beatless intro AND skips 384 KiB PICTURE block
    flac_no_st = _strip_or_corrupt_flac_seektable(raw_seek, corrupt=False)
    flac_bad_st = _strip_or_corrupt_flac_seektable(raw_seek, corrupt=True)

    # Confirm bare fake sync bytes injected at start of flac_no_st fail validate_flac_frame_header!
    meta_no_st = inspect_flac_stream_metadata(io.BytesIO(flac_no_st), known_size=len(flac_no_st))
    assert meta_no_st is not None
    a_off = meta_no_st["audio_data_offset"]
    assert flac_no_st[a_off : a_off + 2] == b"\xff\xf8"
    assert validate_flac_frame_header(flac_no_st, a_off, meta_no_st["streaminfo"]) is False

    # Confirm corrupt SEEKTABLE is detected and rejected cleanly
    meta_bad_st = inspect_flac_stream_metadata(io.BytesIO(flac_bad_st), known_size=len(flac_bad_st))
    assert meta_bad_st is not None
    assert meta_bad_st["seekpoints_rejected"] > 0
    assert meta_bad_st["seekpoints"] == []

    # Short 16s FLAC + malformed FLAC
    short_wav = _write_synth_wav(tmp_path / "short_16s.wav", 150.0, [[220.0, 261.63, 329.63]], dur_s=16.0, sr=sr)
    short_flac = _encode_wav_to_flac_with_tags(short_wav, tmp_path / "short_16s.flac")

    drive = _make_memory_drive_service({
        "f_seek": raw_seek,
        "f_nost": flac_no_st,
        "f_badst": flac_bad_st,
        "f_short": short_flac.read_bytes(),
        "f_corrupt": b"fLaC\x80\x00\x00\x22" + b"\x00" * 120,
    })

    b1 = ByteBudgetTracker(max_bytes=32 * 1024 * 1024)
    r_seek = analyze_drive_track_ranged(
        Track(file_id="f_seek", name="anthem.flac", size=len(raw_seek)),
        drive, b1, hydrate_header=True,
    )
    assert r_seek.bpm == 155
    assert r_seek.bpm_confidence == "MEDIUM"
    assert r_seek.decode_method in ("flac_seektable_ranged", "flac_hybrid_seektable_framesync")
    assert r_seek.hydration_bytes <= 131072  # Skipped 384 KiB PICTURE block even when VORBIS_COMMENT followed PICTURE!
    assert r_seek.hydrated_metadata.artist == "DJ Anthem"
    assert 2 <= r_seek.range_requests <= 5

    r_nost = analyze_drive_track_ranged(
        Track(file_id="f_nost", name="anthem_nost.flac", size=len(flac_no_st)),
        drive, b1, hydrate_header=True,
    )
    assert r_nost.bpm == 155
    assert r_nost.bpm_confidence == "MEDIUM"
    assert r_nost.decode_method == "flac_framesync_ranged"

    r_badst = analyze_drive_track_ranged(
        Track(file_id="f_badst", name="anthem_badst.flac", size=len(flac_bad_st)),
        drive, b1,
    )
    assert r_badst.bpm == 155
    assert r_badst.bpm_confidence == "MEDIUM"

    r_short = analyze_drive_track_ranged(
        Track(file_id="f_short", name="short.flac", size=short_flac.stat().st_size),
        drive, b1,
    )
    assert r_short.bpm == 150
    assert r_short.decode_method == "flac_short_single_window"

    r_corrupt = analyze_drive_track_ranged(
        Track(file_id="f_corrupt", name="broken.flac", size=128),
        drive, b1,
    )
    assert r_corrupt.status == "decode_error"


def test_v206_combined_hydration_key_policy_disagreements_and_versioned_reanalysis(tmp_path: Path):
    from musicvault.core.acoustic import ACOUSTIC_ANALYZER_VERSION
    from musicvault.services.range_reader import HydrationTransportError

    cfg = Config(tmp_path)
    db = Database(cfg.db_path)

    wav_base = _write_synth_wav(
        tmp_path / "base_150_8a.wav",
        150.0,
        [[220.0, 261.63, 329.63], [146.83, 174.61, 220.0], [164.81, 207.65, 246.94], [220.0, 261.63, 329.63]],
        dur_s=48.0,
    )
    flac_agree = _encode_wav_to_flac_with_tags(
        wav_base, tmp_path / "agree.flac",
        tags={"ARTIST": "DJ Test", "TITLE": "Agree Track", "INITIALKEY": "A minor", "BPM": "150"},
    ).read_bytes()
    flac_disagree = _encode_wav_to_flac_with_tags(
        wav_base, tmp_path / "disagree.flac",
        tags={"ARTIST": "DJ Test", "TITLE": "Disagree Track", "INITIALKEY": "3B", "BPM": "126"},
    ).read_bytes()

    class FolderDrive:
        def scan_inventory(self, root):
            if root == cfg.vault_folder_id:
                yield {"id": "f_agree", "name": "Agree.flac", "size": str(len(flac_agree)), "parents": ["hs_folder"], "scanned_parent": "hs_folder", "md5Checksum": "v1"}
                yield {"id": "f_disagree", "name": "Disagree.flac", "size": str(len(flac_disagree)), "parents": ["hs_folder"], "scanned_parent": "hs_folder", "md5Checksum": "v2"}
                yield {"id": "f_outside", "name": "Outside.flac", "size": str(len(flac_agree)), "parents": ["other_folder"], "scanned_parent": "other_folder", "md5Checksum": "v3"}
            else:
                return
                yield

    scan_root(db, FolderDrive(), cfg.source_folder_id, "source")
    scan_root(db, FolderDrive(), cfg.vault_folder_id, "destination")

    mem_drive = _make_memory_drive_service({
        "f_agree": flac_agree,
        "f_disagree": flac_disagree,
        "f_outside": flac_agree,
    })

    # 1. Run combined header hydration + acoustic analysis on hs_folder ONLY
    run1 = execute_acoustic_batch(
        cfg, db, mem_drive, scope="destination", folder_id="hs_folder", limit=10, hydrate_headers=True
    )
    assert run1["attempted"] == 2
    assert run1["hydrated_tracks"] == 2
    assert db.get_acoustic_analysis("f_outside") is None  # Strictly 0 mutations outside hs_folder!

    # Verify `f_agree`: hydrated artist/title/key normalized ("A minor" -> "8A"), BPM=150 MEDIUM.
    # v2.0.6.4: a genuine Am-Dm-E-Am progression clears the calibrated STANDALONE certainty gate,
    # so it is HIGH without catalogue corroboration (the agreed embedded tag never promotes on its
    # own - the disagreeing `f_disagree` case below must still stay LOW).
    t_agree = db.get_track("f_agree")
    assert t_agree.hydration_status == "success"
    assert t_agree.metadata.artist == "DJ Test"
    assert t_agree.metadata.embedded_key == "8A"
    aa_agree = db.get_acoustic_analysis("f_agree")
    assert aa_agree["bpm"] == 150 and aa_agree["bpm_confidence"] == "MEDIUM"
    assert aa_agree["key"] == "8A" and aa_agree["key_confidence"] == "HIGH"
    assert aa_agree["key_disagreement"] == 0
    assert aa_agree["embedded_key_ref"] == "8A"
    cands_agree = [c for c in db.get_candidates("f_agree") if c.source_family == "local_acoustic"]
    assert len(cands_agree) == 1 and cands_agree[0].bpm == 150.0 and cands_agree[0].key == "8A"

    # Verify `f_disagree`: disagreeing embedded BPM (126 vs 150) & Key (3B vs 8A) flagged & held LOW!
    aa_dis = db.get_acoustic_analysis("f_disagree")
    assert aa_dis["bpm_disagreement"] == 1 and aa_dis["bpm_confidence"] == "LOW"
    assert aa_dis["key_disagreement"] == 1 and aa_dis["key_confidence"] == "LOW"
    assert [c for c in db.get_candidates("f_disagree") if c.source_family == "local_acoustic"] == []

    # 2. Normal idempotency: second run attempts 0 tracks
    run2 = execute_acoustic_batch(cfg, db, mem_drive, scope="destination", folder_id="hs_folder", limit=10)
    assert run2["attempted"] == 0

    # 3. Simulate older analyzer_version='1.0' on `f_agree` + add reliable catalogue key="8A" corroboration!
    with db._get_connection() as conn, conn:
        conn.execute("UPDATE acoustic_analyses SET analyzer_version = '1.0' WHERE file_id = 'f_agree'")
        db._merge_candidates_conn(
            conn,
            "f_agree",
            "v1",
            [
                Candidate(
                    provider="MusicBrainz",
                    title="Agree Track",
                    artists=["DJ Test"],
                    duration=t_agree.metadata.duration,
                    key="8A",
                    verification="Duration supported",
                    content_version="v1",
                    match_confidence="exact",
                    source_family="musicbrainz",
                )
            ],
            "2026-12-02T00:00:00Z",
        )

    # v2.1.2: the normal path uses the canonical evidence rule, so a stale-analyzer completed row is
    # NOT "already analysed": it is reanalyzed exactly once without --reanalyze-outdated, and the
    # following run is idle again. (v2.1.1 skipped it silently, which is the defect v2.1.2 fixes.)
    run_norm = execute_acoustic_batch(cfg, db, mem_drive, scope="destination", folder_id="hs_folder", limit=10)
    assert run_norm["attempted"] == 1
    assert run_norm["per_file"][0]["evidence_currency_before"] == "stale_analyzer"
    assert db.get_acoustic_analysis("f_agree")["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION
    run_norm_idle = execute_acoustic_batch(
        cfg, db, mem_drive, scope="destination", folder_id="hs_folder", limit=10
    )
    assert run_norm_idle["attempted"] == 0

    # Re-stamp the row as stale to exercise the explicit --reanalyze-outdated path below.
    with db._get_connection() as conn, conn:
        conn.execute("UPDATE acoustic_analyses SET analyzer_version = '1.0' WHERE file_id = 'f_agree'")

    # Unscoped --reanalyze-outdated raises ValueError to prevent accidental full-library reanalysis
    with pytest.raises(ValueError, match="requires explicit --folder-id"):
        execute_acoustic_batch(cfg, db, mem_drive, scope="destination", reanalyze_outdated=True)

    # Scoped --reanalyze-outdated revisits ONLY `f_agree` (1 track), reuses cached hydration, and promotes corroborated 8A to HIGH!
    run_re = execute_acoustic_batch(
        cfg, db, mem_drive, scope="destination", folder_id="hs_folder", limit=10, reanalyze_outdated=True
    )
    assert run_re["attempted"] == 1
    assert run_re["cached_hydration_reused"] == 1
    assert run_re["hydrated_tracks"] == 0
    aa_re = db.get_acoustic_analysis("f_agree")
    assert aa_re["analyzer_version"] == ACOUSTIC_ANALYZER_VERSION
    assert aa_re["key_confidence"] == "HIGH"
    cands_re = [c for c in db.get_candidates("f_agree") if c.source_family == "local_acoustic"]
    assert len(cands_re) == 1 and cands_re[0].key == "8A"

    # Subsequent --reanalyze-outdated run is 100% idempotent (0 tracks)
    run_re2 = execute_acoustic_batch(
        cfg, db, mem_drive, scope="destination", folder_id="hs_folder", limit=10, reanalyze_outdated=True
    )
    assert run_re2["attempted"] == 0

    # 4. A Range transport failure persists an explicit decode_error row. Under the canonical
    #    v2.1.2 rule that is a current-version failure: it is held (never retried automatically on
    #    the same bytes/analyzer), and only an explicit operator override re-attempts it.
    class FlakyDrive:
        def open_range_reader(self, *args, **kwargs):
            raise HydrationTransportError("Simulated transient HTTP 503 on Range request")

    with db._get_connection() as conn, conn:
        conn.execute("DELETE FROM acoustic_analyses WHERE file_id = 'f_outside'")
    run_fail = execute_acoustic_batch(
        cfg, db, FlakyDrive(), scope="destination", folder_id="other_folder", limit=5
    )
    assert run_fail["attempted"] == 1
    assert db.get_acoustic_analysis("f_outside")["status"] == "decode_error"
    run_held = execute_acoustic_batch(
        cfg, db, mem_drive, scope="destination", folder_id="other_folder", limit=5
    )
    assert run_held["attempted"] == 0
    assert run_held["per_file"][0]["reason"] == "current_version_failure:decode_error"
    # --force is the explicit, bounded operator override for a held current-version failure.
    run_recover = execute_acoustic_batch(
        cfg, db, mem_drive, scope="destination", folder_id="other_folder", limit=5, force=True
    )
    assert run_recover["attempted"] == 1
    assert db.get_acoustic_analysis("f_outside")["status"] == "completed"


def test_v206_3_three_window_breakdown_tolerance_and_triplet_screening(tmp_path: Path):
    import array
    from musicvault.core.acoustic import extract_wav_windows_from_stream

    # 1. Breakdown tolerance: 1 beatless breakdown window + 2 agreeing 155 BPM windows -> MEDIUM (2-of-3 consensus)
    w155 = _write_synth_wav(tmp_path / "w155.wav", 155.0, [[220.0, 261.63, 329.63]], dur_s=38.0)
    with open(w155, "rb") as fh:
        wins155, _ = extract_wav_windows_from_stream(fh)
    assert len(wins155) == 3
    silent_win = array.array("f", [0.0] * len(wins155[0]))

    res_bd1 = analyze_pcm_windows([silent_win, wins155[1], wins155[2]], file_id="bd1")
    assert res_bd1.bpm == 155
    assert res_bd1.bpm_confidence == "MEDIUM"
    assert res_bd1.agreeing_windows == 2
    assert res_bd1.breakdown_windows == 1

    # 2 breakdown windows -> insufficient agreeing windows -> LOW
    res_bd2 = analyze_pcm_windows([silent_win, silent_win, wins155[2]], file_id="bd2")
    assert res_bd2.bpm_confidence == "LOW"
    assert res_bd2.agreeing_windows == 1
    assert res_bd2.breakdown_windows == 2

    # 2. Legitimate 190 BPM 4/4 track under Hardstyle is preserved at MEDIUM (no automatic genre halving!)
    w190 = _write_synth_wav(tmp_path / "w190.wav", 190.0, [[220.0, 261.63, 329.63]], dur_s=38.0)
    res_190 = analyze_local_audio_file(w190, file_id="f190", parent_genre="Hardstyle")
    assert res_190.bpm == 190
    assert res_190.bpm_confidence == "MEDIUM"

    # 3. 4:3 triplet-subdivision track (142.5 BPM base + strong 190 BPM 4:3 triplet pulses) -> held at LOW for review
    sr = 22050
    dur_s = 38.0
    n = int(dur_s * sr)
    p142 = 60.0 / 142.5
    p190 = 60.0 / 190.0
    pcm = bytearray()
    for i in range(n):
        t = i / float(sr)
        pb = t % p142
        pt = t % p190
        kick = 0.45 * math.exp(-pb * 28.0) * math.sin(2.0 * math.pi * 65.0 * pb)
        trip = 0.55 * math.exp(-pt * 32.0) * math.sin(2.0 * math.pi * 160.0 * pt)
        val = max(-0.98, min(0.98, kick + trip))
        pcm.extend(struct.pack("<h", int(val * 32767.0)))
    trip_wav = tmp_path / "triplet_142_190.wav"
    with wave.open(str(trip_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
    res_trip = analyze_local_audio_file(trip_wav, file_id="ftrip")
    assert res_trip.bpm_confidence == "LOW"
    assert "triplet" in res_trip.bpm_reason.lower()
    assert any(alt.get("kind") == "4:3_triplet_subdivision" for alt in res_trip.alternate_tempos)
