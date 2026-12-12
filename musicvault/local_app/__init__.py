"""MusicVault Local v0.2.0 Alpha — Mobile-first, strictly read-only local visual application.

Independent application package wrapped around the canonical MusicVault Python engine.
Does NOT alter engine package version, SQLite schema, queue contracts, or CLI behavior.

v0.2.0 adds library intelligence and usability on top of the v0.1.1 shared snapshot: explicit
metadata provenance states, identity caveats, an Organisation view, a dated Progress History view
and richer live activity. Still strictly read-only.
"""
from __future__ import annotations

APP_NAME = "MusicVault Local"
APP_VERSION = "0.2.0-alpha.1"
API_VERSION = "v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
