"""MusicVault v3.0.3.1 CLI entrypoint (non-acoustic clean foundation)."""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import __version__
from .v3.cli import add_v3_parser, run_v3_command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="musicvault",
        description=(
            "MusicVault v3.0.3.1 controlled release: fresh V3 database, non-acoustic metadata resolver, "
            "native Sheet V2, safe organisation, Local app and owner cutover. No acoustic subsystem exists."
        ),
    )
    parser.add_argument("--version", action="version", version=f"musicvault {__version__}")
    sub = parser.add_subparsers(dest="command")
    add_v3_parser(sub)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "v3":
        return run_v3_command(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
