"""Build a synthetic, deterministic MusicVault SQLite snapshot for local-app benchmarks.

This creates a NEW database file at an explicit path. It never opens or writes the owner's
production database. Use it to compare cold/warm API timings on a 2295-track library that has
the same shape as the owner's snapshot (837 Source + 1458 Vault), without any private data.

Usage:
    python tools/make_bench_db.py --out /tmp/mv_bench/musicvault_bench.db --tracks 2295
"""
from __future__ import annotations

import argparse
import json
import pathlib
import random
import sqlite3
import time

from musicvault.config import Config
from musicvault.db import Database
from musicvault.models import Candidate, Track, TrackMetadata

PARENTS = [
    "Hardstyle",
    "Hardcore",
    "Techno",
    "House",
    "Trance",
    "Drum & Bass",
    "Dubstep",
    "Electro",
]
SUBGENRES = {
    "Hardstyle": ["Rawstyle", "Euphoric"],
    "Hardcore": ["Frenchcore", "Uptempo"],
    "Techno": ["Peak Time", "Melodic"],
    "House": ["Tech House", "Deep House"],
    "Trance": ["Uplifting", "Psy"],
    "Drum & Bass": ["Liquid", "Neurofunk"],
    "Dubstep": ["Riddim", "Melodic"],
    "Electro": ["Electro House"],
}
KEYS = ["1A", "2A", "3A", "4A", "5A", "6A", "7A", "8A", "9A", "10A", "11A", "12A",
        "1B", "2B", "3B", "4B", "5B", "6B", "7B", "8B", "9B", "10B", "11B", "12B"]


def build(out: pathlib.Path, tracks: int, source_share: float, seed: int) -> dict:
    rng = random.Random(seed)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    cfg_dir = out.parent / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(config_dir=cfg_dir)
    cfg.set("DRY_RUN", "True")
    cfg.set("SOURCE_FOLDER_ID", "SRC_BENCH_01")
    cfg.set("VAULT_FOLDER_ID", "VLT_BENCH_01")
    cfg.set("TERMS_CLEARED_PROVIDERS", "discogs,hdrr,musicbrainz")
    cfg.set("DISABLED_RESEARCH_PROVIDERS", "sonovault")

    db = Database(out)
    n_source = int(round(tracks * source_share))
    n_vault = tracks - n_source
    rows = []
    membership = []
    candidates = []
    decisions = []
    conflicts = []
    acoustics = []
    locks = []
    t0 = time.time()

    for i in range(tracks):
        fid = f"FID_BENCH_{i:06d}"
        is_source = i < n_source
        parent = rng.choice(PARENTS)
        sub = rng.choice(SUBGENRES[parent]) if rng.random() < 0.55 else ""
        artist = f"Artist {rng.randint(1, 400)}"
        title = f"Track {i:05d}"
        has_emb = rng.random() < 0.8
        emb_bpm = str(rng.randint(120, 180)) if has_emb and rng.random() < 0.7 else None
        emb_key = rng.choice(KEYS) if has_emb and rng.random() < 0.65 else None
        emb_genre = parent if has_emb and rng.random() < 0.6 else None
        rows.append(
            {
                "file_id": fid,
                "name": f"{artist} - {title}.mp3",
                "size": 6_000_000 + i,
                "md5": f"md5_{i:06d}",
                "modified_time": "2026-12-01T00:00:00Z",
                "parent_id": f"PARENT_{i % 50}",
                "observed_parent_id": "SRC_BENCH_01" if is_source else "VLT_BENCH_01",
                "artist": artist,
                "title": title,
                "duration": 200.0 + (i % 90),
                "isrc": f"NL{rng.randint(1000000, 9999999)}" if rng.random() < 0.4 else "",
                "embedded_bpm": emb_bpm,
                "embedded_key": emb_key,
                "embedded_genre": emb_genre,
                "identity_confidence": None,
                "audio_format": "mp3",
                "hydration_status": "completed" if rng.random() < 0.9 else "pending",
                "research_status": "complete" if rng.random() < 0.6 else "partial",
                "quarantined": 1 if rng.random() < 0.03 else 0,
                "content_stale": 1 if rng.random() < 0.04 else 0,
                "version": "v1",
                "provider_calls_json": (
                    json.dumps({"musicbrainz": "completed", "discogs": "completed"})
                    if rng.random() < 0.5
                    else ""
                ),
                "last_scanned_utc": "2026-11-30T00:00:00Z",
            }
        )
        role = "source" if is_source else "destination"
        root = "SRC_BENCH_01" if is_source else "VLT_BENCH_01"
        if is_source:
            path = ["Unsorted"]
        else:
            path = [parent] + ([sub] if sub else [])
        membership.append((role, root, fid, f"PARENT_{i % 50}", json.dumps(path), "scan_bench", 0))
        # a small number of Source tracks also appear under the Vault root (membership conflict)
        if is_source and rng.random() < 0.02:
            membership.append(("destination", "VLT_BENCH_01", fid, "PARENT_X",
                               json.dumps([parent]), "scan_bench", 0))

        r = rng.random()
        if r < 0.70:
            candidates.append((fid, "MusicBrainz", artist, title, 200.0, parent, None,
                               "ISRC supported", "musicbrainz", 0.97, 0))
            if rng.random() < 0.85:
                candidates.append((fid, "Discogs release", artist, title, 200.0, parent, None,
                                   "Duration supported", "discogs", 0.95, 0))
            if rng.random() < 0.5:
                candidates.append((fid, "HDRR", artist, title, None, parent, None,
                                   "Text only", "hdrr", 0.55, 0))
        if rng.random() < 0.06:
            candidates.append((fid, "SonoVault", artist, title, 200.0, parent, None,
                               "Text only", "sonovault", 0.5, 0))

        if rng.random() < 0.45:
            decisions.append((fid, "genre", parent, "HIGH", "VERIFIED", "catalogue", "2026-11-01T00:00:00Z"))
        if sub and rng.random() < 0.30:
            decisions.append((fid, "subgenre", sub, "MEDIUM", "VERIFIED", "catalogue", "2026-11-01T00:00:00Z"))
        if rng.random() < 0.55:
            decisions.append((fid, "bpm", str(rng.randint(120, 180)), "HIGH", "VERIFIED", "acoustic", "2026-11-01T00:00:00Z"))
        if rng.random() < 0.50:
            decisions.append((fid, "key", rng.choice(KEYS), "MEDIUM", "VERIFIED", "acoustic", "2026-11-01T00:00:00Z"))
        if rng.random() < 0.04:
            conflicts.append((fid, "genre", parent, "Techno", "musicbrainz", "discogs", "v1",
                              "2026-11-01T00:00:00Z", 0))
        if rng.random() < 0.40:
            acoustics.append((fid, "v1", "completed", 150.0, rng.randint(140, 160), "HIGH", "", 0, 0.8,
                              0.2, "8A", "8A", "HIGH", "", 0.9, 0.1, 60.0, 18, 2_000_000, 1200.0,
                              "ffmpeg", "", "2026-11-01T00:00:00Z", "2.2.8", 0, 0, "", "", 0, 0))
        if rng.random() < 0.07:
            locks.append((fid, "genre", parent, "manual", "owner lock", "owner"))
        if rng.random() < 0.05:
            locks.append((fid, "bpm", str(rng.randint(120, 180)), "manual", "owner lock", "owner"))

    with sqlite3.connect(str(out)) as conn:
        cols = list(rows[0].keys())
        conn.executemany(
            f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [tuple(r[c] for c in cols) for r in rows],
        )
        conn.executemany(
            "INSERT INTO root_membership (role, root_id, file_id, parent_id, path_json, scan_id, ambiguous) "
            "VALUES (?,?,?,?,?,?,?)",
            membership,
        )
        conn.executemany(
            "INSERT INTO candidates (file_id, provider, title, artists_json, duration, genre_json, key, "
            "verification, source_family, match_confidence, is_stale, created_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?, '2026-11-01T00:00:00Z')",
            [(c[0], c[1], c[3], json.dumps([c[2]]), c[4], json.dumps([c[5]]), c[6], c[7], c[8], c[9], c[10])
             for c in candidates],
        )
        conn.executemany(
            "INSERT INTO field_decisions (file_id, field_name, value, level, state, reason, updated_utc) "
            "VALUES (?,?,?,?,?,?,?)",
            decisions,
        )
        conn.executemany(
            "INSERT INTO metadata_conflicts (file_id, field_name, existing_value, incoming_value, "
            "existing_source, incoming_source, version, created_utc, resolved) VALUES (?,?,?,?,?,?,?,?,?)",
            conflicts,
        )
        conn.executemany(
            "INSERT INTO acoustic_analyses (file_id, content_version, status, raw_bpm, bpm, bpm_confidence, "
            "bpm_reason, octave_corrected, bpm_prominence, bpm_window_spread, raw_key, key, key_confidence, "
            "key_reason, key_correlation, key_margin, seconds_analyzed, windows_analyzed, bytes_transferred, "
            "analysis_ms, decode_method, error_text, analyzed_utc, analyzer_version, range_requests, "
            "hydration_bytes, embedded_bpm_ref, embedded_key_ref, bpm_disagreement, key_disagreement) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            acoustics,
        )
        conn.executemany(
            "INSERT INTO manual_field_locks (file_id, field_name, value, source, note, actor, created_utc, "
            "updated_utc) VALUES (?,?,?,?,?,?, '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')",
            locks,
        )
        for i in range(8):
            conn.execute(
                "INSERT INTO scan_runs (scan_id, source_folder_id, started_utc, completed_utc, status, seen_count) "
                "VALUES (?, 'SRC_BENCH_01', ?, ?, 'completed', ?)",
                (i + 1, f"2026-11-{i + 1:02d}T00:00:00Z", f"2026-11-{i + 1:02d}T00:05:00Z", tracks),
            )
        for i in range(6):
            conn.execute(
                "INSERT INTO validation_runs (scope, mode, status, started_utc, updated_utc) "
                "VALUES ('library', 'validate', 'completed', ?, ?)",
                (f"2026-11-{i + 1:02d}T00:05:00Z", f"2026-11-{i + 1:02d}T00:10:00Z"),
            )
        for i in range(6):
            conn.execute(
                "INSERT INTO replay_runs (run_id, mode, scope, offline, dry_run, status, total_selected, "
                "processed_count, started_utc, updated_utc) "
                "VALUES (?, 'replay', 'library', 1, 1, 'completed', ?, ?, ?, ?)",
                (f"rep_{i}", 100, 80, f"2026-11-{i + 1:02d}T00:00:00Z", f"2026-11-{i + 1:02d}T00:20:00Z"),
            )
        for prov in ("musicbrainz", "discogs", "hdrr"):
            for metric, value in (("requests", 500), ("failures", 3), ("cache_hits", 120)):
                conn.execute(
                    "INSERT INTO provider_metrics (provider, metric, value) VALUES (?,?,?)",
                    (prov, metric, value),
                )
        conn.commit()
        check = conn.execute("PRAGMA journal_mode").fetchone()[0]
    return {
        "db": str(out),
        "tracks": tracks,
        "source": n_source,
        "vault": n_vault,
        "candidates": len(candidates),
        "decisions": len(decisions),
        "acoustic_rows": len(acoustics),
        "locks": len(locks),
        "conflicts": len(conflicts),
        "journal_mode": check,
        "bytes": out.stat().st_size,
        "build_seconds": round(time.time() - t0, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Create an isolated synthetic MusicVault bench DB.")
    parser.add_argument("--out", required=True)
    parser.add_argument("--tracks", type=int, default=2295)
    parser.add_argument("--source-share", type=float, default=837 / 2295)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    info = build(pathlib.Path(args.out).expanduser(), args.tracks, args.source_share, args.seed)
    print(json.dumps(info, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
