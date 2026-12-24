"""MusicVault v3 clean-foundation package.

This package contains the V3 database schema, migration tooling, non-acoustic metadata
resolver, Sheet V2 service, classification/organisation engine, Local app and CLI helpers.
The active V3 runtime has no acoustic analysis subsystem.
"""
from __future__ import annotations

V3_PACKAGE_VERSION = "3.0.3.2"
V3_SCHEMA_VERSION = 300
V3_SCHEMA_ID = "musicvault_v3_clean_foundation"
V3_SHEET_TITLE = "Music Vault - Master Library V2"
LEGACY_SHEET_ID = "1Dl1UR35uyEC0g7lHKYL1gEbxu7LV2I1t6mHw2QSWUPE"

__all__ = [
    "V3_PACKAGE_VERSION",
    "V3_SCHEMA_VERSION",
    "V3_SCHEMA_ID",
    "V3_SHEET_TITLE",
    "LEGACY_SHEET_ID",
]
