"""Consistent read-only SQLite snapshot helpers for the owner Stage A path.

Uses the SQLite online backup API through Python, so the owner path works on Termux even when the
`sqlite3` command-line tool is not installed. The source is opened read-only; only the destination
snapshot is written. No MusicVault import, no network, no configuration read.

Commands:
  backup SRC DEST   copy SRC into a new DEST with the backup API (refuses to overwrite DEST)
  check DB          print quick_check, integrity_check and user_version
  counts DB         print tracks, artist_rules and artist_rules_audit row counts
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

COUNT_TABLES = ("tracks", "artist_rules", "artist_rules_audit")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup(src: Path, dest: Path) -> int:
    if not src.is_file():
        print(f"HOLD: source database not found: {src}")
        return 1
    if dest.exists():
        print(f"HOLD: destination already exists: {dest}")
        return 1
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    print(f"snapshot={dest}")
    print(f"sha256={_sha256(dest)}")
    return 0


def check(db: Path) -> int:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for pragma in ("quick_check", "integrity_check", "user_version"):
            value = conn.execute(f"PRAGMA {pragma}").fetchone()[0]
            print(f"{pragma}={value}")
    finally:
        conn.close()
    return 0


def counts(db: Path) -> int:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        existing = {
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in COUNT_TABLES:
            if table not in existing:
                print(f"{table}=missing")
                continue
            print(f"{table}={conn.execute(f'SELECT COUNT(*) FROM \"{table}\"').fetchone()[0]}")
    finally:
        conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("src")
    b.add_argument("dest")
    c = sub.add_parser("check")
    c.add_argument("db")
    n = sub.add_parser("counts")
    n.add_argument("db")
    args = ap.parse_args()
    if args.command == "backup":
        return backup(Path(args.src), Path(args.dest))
    if args.command == "check":
        return check(Path(args.db))
    return counts(Path(args.db))


if __name__ == "__main__":
    sys.exit(main())
