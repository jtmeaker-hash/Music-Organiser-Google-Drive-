"""Pytest isolation for MusicVault V3 tests: no real credentials or external network."""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(autouse=True)
def isolated_v3_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_home = tmp_path / "home"
    fake_config = fake_home / ".config"
    fake_exports = tmp_path / "exports"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_config.mkdir(parents=True, exist_ok=True)
    fake_exports.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_config))
    monkeypatch.setenv("MUSICVAULT_DEFAULT_EXPORT_DIR", str(fake_exports))
    for key in (
        "SONOVAULT_API_KEY", "AUDIOMETA_API_KEY", "DISCOGS_TOKEN", "SERPER_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLIENT_SECRETS_FILE",
    ):
        monkeypatch.delenv(key, raising=False)

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _blocked(self, address):
        if isinstance(address, tuple) and address and address[0] in ("127.0.0.1", "::1", "localhost"):
            return real_connect(self, address)
        if isinstance(address, (str, bytes)):
            return real_connect(self, address)
        raise RuntimeError(f"Blocked external network connection in tests: {address!r}")

    def _blocked_ex(self, address):
        if isinstance(address, tuple) and address and address[0] in ("127.0.0.1", "::1", "localhost"):
            return real_connect_ex(self, address)
        raise RuntimeError(f"Blocked external network connection in tests: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked_ex)
    yield fake_config
