"""MusicVault Local v0.3.0 Alpha — Mobile-first local library workbench & Move Review surface.

Independent application package wrapped around the canonical MusicVault Python engine.
Does NOT alter engine package version (``2.2.8.1``), SQLite schema (``SCHEMA_VERSION = 4``),
queue contracts, or CLI behavior.

v0.3.0 adds the phone-friendly Move Review & Approval surface, persistent server-side rejections
blocking both Local and CLI execution, canonical manual correction preview/apply, and guarded
batch execution over the existing ``master_parent`` / ``parent_route_batch`` engine. Strictly
read-only by default; mutations require explicit opt-in flags plus session + CSRF verification.
"""
from __future__ import annotations

APP_NAME = "MusicVault Local"
APP_VERSION = "0.3.0-alpha.1"
API_VERSION = "v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
