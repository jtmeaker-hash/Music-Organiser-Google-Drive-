"""MusicVault Local v0.1.1 Alpha — Mobile-first, strictly read-only local visual application.

Independent application package wrapped around the canonical MusicVault Python engine.
Does NOT alter engine package version, SQLite schema, queue contracts, or CLI behavior.

v0.1.1 is a performance & reliability hotfix: one shared canonical snapshot per database
 generation, single-flight recomputation, explicit loading/stale/error states in the browser.
"""
from __future__ import annotations

APP_NAME = "MusicVault Local"
APP_VERSION = "0.1.1-alpha.1"
API_VERSION = "v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
