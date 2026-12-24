"""Isolated V3 configuration namespace.

V3 never reads or writes the legacy `~/.config/musicvault/.env` as its own config.  The legacy
path is only used as read-only migration input.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional

from . import LEGACY_SHEET_ID, V3_PACKAGE_VERSION, V3_SHEET_TITLE

DEFAULT_SOURCE_FOLDER_ID = "1m5jXhGCESHVcwXbAgAcbuuAPVI0Dt7j_"
DEFAULT_VAULT_FOLDER_ID = "1qqzURCAV4CYCs1xmYHQv0nZXhmfLCxmi"
DEFAULT_SHEET_ID = LEGACY_SHEET_ID


class V3ConfigError(RuntimeError):
    pass


def resolve_v3_config_dir(config_dir: Optional[Path | str] = None) -> Path:
    if config_dir:
        return Path(config_dir).expanduser()
    override = os.environ.get("MUSICVAULT_V3_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "musicvault-v3"


def legacy_config_dir() -> Path:
    override = os.environ.get("MUSICVAULT_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "musicvault"


class V3Config:
    """V3 settings with an explicit isolated namespace and safe defaults."""

    def __init__(self, config_dir: Optional[Path | str] = None, *, db_path: Optional[Path | str] = None):
        self.config_dir = resolve_v3_config_dir(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.config_dir, stat.S_IRWXU)
        except OSError:
            pass
        self.env_file = self.config_dir / ".env"
        self._data: Dict[str, str] = {}
        self._load()
        env_db = os.environ.get("MUSICVAULT_V3_DB", "").strip()
        config_db = (self.get("V3_DB_PATH") or "").strip()
        if db_path:
            self.db_path = Path(db_path).expanduser()
            self.db_source = "explicit_db_path"
        elif env_db:
            self.db_path = Path(env_db).expanduser()
            self.db_source = "env_MUSICVAULT_V3_DB"
        elif config_db:
            # Existing isolated V3 config may pin the operational DB path; selecting it
            # does not modify config or credentials and never selects the legacy DB.
            self.db_path = Path(config_db).expanduser()
            self.db_source = "config_V3_DB_PATH"
        else:
            self.db_path = self.config_dir / "musicvault_v3.db"
            self.db_source = "default_config_dir_db"
        self.token_path = self.config_dir / "token.json"
        self.client_secrets_path = Path(
            (self.get("GOOGLE_CLIENT_SECRETS_FILE") or str(self.config_dir / "client_secrets.json")).strip()
        ).expanduser()

    def _load(self) -> None:
        if not self.env_file.exists():
            return
        for line in self.env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            self._data[key.strip()] = value.strip().strip("'\"")

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        if key in os.environ:
            return os.environ[key]
        return self._data.get(key, default)

    def get_bool(self, key: str, default: bool = False) -> bool:
        val = self.get(key)
        if val is None:
            return default
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    def get_bool_explicit(self, key: str) -> Optional[bool]:
        """Return an explicit boolean only; missing or ambiguous values return None."""
        val = self.get(key)
        if val is None:
            return None
        raw = str(val).strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return None

    def set(self, key: str, value: str, *, save: bool = True) -> None:
        self._data[str(key)] = str(value)
        if save:
            self.save()

    def save(self) -> Path:
        lines = [
            "# MusicVault v3 configuration (isolated namespace)",
            "# File permissions: 0600. Never commit this file.",
            f"V3_VERSION={V3_PACKAGE_VERSION}",
            "",
        ]
        for key in sorted(self._data):
            lines.append(f"{key}={self._data[key]}")
        lines.append("")
        tmp = self.env_file.with_suffix(".tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        tmp.replace(self.env_file)
        try:
            os.chmod(self.env_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return self.env_file

    @property
    def sheet_id_v2(self) -> str:
        value = (self.get("V3_SHEET_ID", "") or "").strip()
        if value and value == LEGACY_SHEET_ID:
            raise V3ConfigError("Refusing legacy Sheet ID as V3 target.")
        return value

    @property
    def sheet_title(self) -> str:
        return (self.get("V3_SHEET_TITLE", V3_SHEET_TITLE) or V3_SHEET_TITLE).strip()

    @property
    def source_folder_id(self) -> str:
        return (self.get("SOURCE_FOLDER_ID", DEFAULT_SOURCE_FOLDER_ID) or DEFAULT_SOURCE_FOLDER_ID).strip()

    @property
    def vault_folder_id(self) -> str:
        return (self.get("VAULT_FOLDER_ID", DEFAULT_VAULT_FOLDER_ID) or DEFAULT_VAULT_FOLDER_ID).strip()

    @property
    def legacy_sheet_id(self) -> str:
        return (self.get("LEGACY_SHEET_ID", LEGACY_SHEET_ID) or LEGACY_SHEET_ID).strip()

    @property
    def mutations_enabled(self) -> bool:
        return self.get_bool("V3_MUTATIONS_ENABLED", False)

    @property
    def live_drive_authorised(self) -> bool:
        return self.get_bool("V3_LIVE_DRIVE_AUTHORISED", False)

    @property
    def dry_run(self) -> bool:
        return self.get_bool("DRY_RUN", True)

    @property
    def serper_terms_cleared(self) -> bool:
        return self.get_bool("SERPER_TERMS_CLEARED", False)

    @property
    def provider_terms_cleared(self) -> bool:
        return self.get_bool("PROVIDER_TERMS_CLEARED", False)

    @property
    def disabled_families(self) -> set:
        raw = self.get("DISABLED_RESEARCH_PROVIDERS", "sonovault") or ""
        out = {p.strip().lower().replace("-", "_").replace(" ", "_") for p in raw.split(",") if p.strip()}
        if self.get("SONOVAULT_PLAN_TIER", "free").strip().lower() != "paid":
            out.add("sonovault")
        return out

    @property
    def cleared_families(self) -> set:
        # The legacy operational policy cleared Discogs terms only; it is a non-secret policy flag,
        # not a credential.  Other providers stay held until the owner explicitly clears them.
        raw = self.get("TERMS_CLEARED_PROVIDERS", "discogs")
        if raw is None:
            raw = "discogs"
        return {p.strip().lower().replace("-", "_").replace(" ", "_") for p in raw.split(",") if p.strip()}

    @property
    def unverified_terms_override(self) -> bool:
        return self.get_bool("ALLOW_UNVERIFIED_TERMS_OVERRIDE", False)

    def secret_status(self) -> Dict[str, str]:
        """Return only SET/EMPTY status for known credentials. Never returns secret values."""
        names = [
            "GOOGLE_CLIENT_SECRETS_FILE", "GETSONGBPM_API_KEY", "DISCOGS_TOKEN", "SERPER_API_KEY",
            "OPENROUTER_API_KEY", "SONOVAULT_API_KEY", "AUDIOMETA_API_KEY",
        ]
        out: Dict[str, str] = {}
        for name in names:
            if name == "GOOGLE_CLIENT_SECRETS_FILE":
                out[name] = "SET" if Path(self.get(name) or self.client_secrets_path).exists() else "EMPTY"
            else:
                out[name] = "SET" if (self.get(name) or "").strip() else "EMPTY"
        out["TOKEN"] = "SET" if self.token_path.exists() else "EMPTY"
        return out

    def export_diagnostics(self, out_dir: Optional[Path | str] = None) -> Dict[str, Any]:
        """Return per-candidate writability/shared-mount diagnostics including spool fallback state."""
        from .export import export_diagnostics
        return export_diagnostics(self, out_dir=out_dir)

    def resolve_export_dir(
        self,
        run_stamp: Optional[str] = None,
        *,
        command: str = "export",
        cohort: str = "",
        out_dir: Optional[Path | str] = None,
        candidate_roots: Any = None,
    ) -> Path:
        """Resolve the accessible results directory.

        Returns ``<root>/MusicVault/<version>/results``.  A verified Android
        shared mount is preferred; otherwise files are preserved in a clearly
        labelled private spool with a warning and recovery command.  Explicit
        overrides are normalized and validated, never silently replaced.
        """
        from .export import resolve_results_dir
        results, _diag = resolve_results_dir(self, out_dir=out_dir, candidate_roots=candidate_roots)
        return results
