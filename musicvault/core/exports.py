"""Automatic export management (v2.2.5, Workstream I).

Production finding (v2.2.4): every audit asked the operator to type a JSON and a CSV path, so files
were scattered across root storage and previous exports were overwritten.

This module gives every production audit one export path:

* a configurable directory, defaulting to the Android/Termux location
  ``/sdcard/Download/MusicVault/Exports/``;
* a writable fallback for other environments;
* descriptive names that carry the version, the operation and the batch or run number;
* JSON and CSV written together, never overwriting an earlier export;
* a manifest in the export directory;
* the exact final path printed by the caller.

The module writes only inside the resolved export directory.
"""
from __future__ import annotations

import csv
import io
import json
import os
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

EXPORTS_VERSION = "v2.2.10_exports"

DEFAULT_EXPORT_DIR = "/sdcard/Download/MusicVault/Exports/"
FALLBACK_DIR_NAME = "MusicVault/Exports"
MANIFEST_NAME = "export_manifest.json"
_TEST_DEFAULT_EXPORT_ENV = "MUSICVAULT_DEFAULT_EXPORT_DIR"


def _effective_default_export_dir() -> str:
    """Return the active default export directory, honouring test-isolation override env."""
    env_override = str(os.environ.get(_TEST_DEFAULT_EXPORT_ENV, "") or "").strip()
    if env_override:
        return env_override
    return DEFAULT_EXPORT_DIR


def version_tag(version: Any) -> str:
    """``2.2.5`` -> ``225``; ``v2.2.5`` -> ``225``."""
    text = str(version or "").strip().lower().lstrip("v")
    return "".join(ch for ch in text if ch.isdigit())


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def candidate_dirs(config: Any = None, override: Any = None) -> List[Dict[str, str]]:
    """Ordered export directory candidates with their source label."""
    out: List[Dict[str, str]] = []
    if override:
        out.append({"path": str(override), "source": "explicit_override"})
    configured = ""
    getter = getattr(config, "get", None)
    if callable(getter):
        configured = str(getter("EXPORT_DIR", "") or "")
    if configured:
        out.append({"path": configured, "source": "configured"})
    out.append({"path": _effective_default_export_dir(), "source": "default"})
    out.append({"path": str(Path.home() / FALLBACK_DIR_NAME), "source": "home_fallback"})
    if config is not None and getattr(config, "config_dir", None):
        out.append({"path": str(Path(config.config_dir) / "exports"), "source": "config_fallback"})
    out.append({"path": str(Path.cwd() / "exports"), "source": "working_directory_fallback"})
    seen = set()
    unique = []
    for entry in out:
        if entry["path"] in seen:
            continue
        seen.add(entry["path"])
        unique.append(entry)
    return unique


def resolve_export_dir(
    config: Any = None,
    override: Any = None,
    *,
    create: bool = True,
) -> Dict[str, Any]:
    """Return the first writable export directory, and say which one it is."""
    tried = []
    for entry in candidate_dirs(config, override):
        path = Path(entry["path"]).expanduser()
        ok = _writable(path) if create else path.is_dir()
        tried.append({**entry, "writable": ok})
        if ok:
            return {
                "version": EXPORTS_VERSION,
                "path": str(path),
                "source": entry["source"],
                "writable": True,
                "created": create,
                "tried": tried,
                "default": _effective_default_export_dir(),
            }
    raise RuntimeError(
        "no writable export directory was found; set EXPORT_DIR to a writable path "
        f"(tried: {', '.join(item['path'] for item in tried)})"
    )


def export_filename(
    operation: str,
    version: Any,
    *,
    batch: Optional[int] = None,
    run: Optional[int] = None,
    ext: str = "json",
    timestamp: Optional[datetime] = None,
) -> str:
    """Build a descriptive, unique-by-default export name.

    ``completion_pre`` + ``2.2.5`` -> ``completion_pre_225.json``;
    ``research`` + batch 1 -> ``research_225_batch01.json``.
    """
    op = str(operation or "export").strip().replace(" ", "_")
    tag = version_tag(version) or "unknown"
    parts = [op, tag]
    if batch is not None:
        parts.append(f"batch{int(batch):02d}")
    if run is not None:
        parts.append(f"run{int(run):02d}")
    if timestamp is not None:
        parts.append(timestamp.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    return "_".join(parts) + f".{str(ext or 'json').lstrip('.')}"


def _unique_path(directory: Path, name: str) -> Path:
    target = directory / name
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    index = 2
    while True:
        candidate = directory / f"{stem}_r{index:02d}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def _flatten_rows(rows: Iterable[Mapping[str, Any]]) -> tuple:
    """Flatten nested rows into a CSV header and string cells."""
    records = [dict(row) for row in rows or []]
    header: List[str] = []
    for record in records:
        for key in record:
            if key not in header:
                header.append(str(key))
    cells = []
    for record in records:
        cells.append(
            {
                key: (
                    json.dumps(value, sort_keys=True, ensure_ascii=False)
                    if isinstance(value, (dict, list, tuple))
                    else ("" if value is None else str(value))
                )
                for key, value in record.items()
            }
        )
    return header, cells


def _atomic_write_text(path: Path, text: str) -> None:
    """Write one file through a temporary sibling and an atomic replace."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def write_export_pair(
    operation: str,
    payload: Any,
    *,
    version: Any,
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
    batch: Optional[int] = None,
    run: Optional[int] = None,
    directory: Any = None,
    config: Any = None,
    timestamp: Optional[datetime] = None,
    manifest: bool = True,
) -> Dict[str, Any]:
    """Write JSON and CSV together, never overwriting, and record them in the manifest.

    The JSON is written first through an atomic replace; the CSV shares the JSON stem, so a pair is
    always recognisable as one export. A checksum of the JSON is recorded in the manifest.
    """
    resolved = resolve_export_dir(config, directory)
    folder = Path(resolved["path"])
    stamp = timestamp or datetime.now(timezone.utc)
    json_path = _unique_path(folder, export_filename(operation, version, batch=batch, run=run, ext="json", timestamp=stamp))
    json_text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    _atomic_write_text(json_path, json_text)
    checksum = sha256(json_text.encode("utf-8")).hexdigest()

    csv_path = None
    row_list = list(rows or [])
    if row_list:
        csv_target = json_path.with_suffix(".csv")
        header, cells = _flatten_rows(row_list)
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=header)
        writer.writeheader()
        writer.writerows(cells)
        _atomic_write_text(csv_target, buffer.getvalue())
        csv_path = csv_target

    result = {
        "version": EXPORTS_VERSION,
        "operation": str(operation),
        "version_tag": version_tag(version),
        "batch": batch,
        "run": run,
        "directory": str(folder),
        "directory_source": resolved["source"],
        "json_path": str(json_path),
        "csv_path": str(csv_path) if csv_path else "",
        "rows": len(row_list),
        "sha256": checksum,
        "overwrote": False,
        "manifest_updated": False,
    }
    if manifest:
        result["manifest_updated"] = _update_manifest(folder, result, stamp)
    return result


def _update_manifest(folder: Path, entry: Mapping[str, Any], stamp: datetime) -> bool:
    path = folder / MANIFEST_NAME
    data: Dict[str, Any] = {"version": EXPORTS_VERSION, "exports": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("exports"), list):
                data = loaded
        except (OSError, ValueError):
            data = {"version": EXPORTS_VERSION, "exports": []}
    data["exports"].append(
        {
            "operation": entry.get("operation"),
            "version": entry.get("version_tag"),
            "batch": entry.get("batch"),
            "run": entry.get("run"),
            "json_path": entry.get("json_path"),
            "csv_path": entry.get("csv_path"),
            "rows": entry.get("rows"),
            "sha256": entry.get("sha256"),
            "written_utc": stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    try:
        _atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True))
        return True
    except OSError:
        return False


def read_manifest(directory: Any) -> Dict[str, Any]:
    path = Path(directory) / MANIFEST_NAME
    if not path.exists():
        return {"version": EXPORTS_VERSION, "exports": []}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": EXPORTS_VERSION, "exports": []}
    return loaded if isinstance(loaded, dict) else {"version": EXPORTS_VERSION, "exports": []}


def describe() -> Dict[str, Any]:
    """Export contract for the report and the menu."""
    return {
        "version": EXPORTS_VERSION,
        "default_directory": DEFAULT_EXPORT_DIR,
        "fallbacks": [FALLBACK_DIR_NAME, "config exports", "working directory exports"],
        "naming": "{operation}_{version}[_batchNN][_runNN].{json|csv}",
        "examples": [
            export_filename("completion_pre", "2.2.5"),
            export_filename("research", "2.2.5", batch=1),
            export_filename("master_parent_plan", "2.2.5"),
            export_filename("completion_post", "2.2.5"),
        ],
        "writes_json_and_csv_together": True,
        "never_overwrites": True,
        "manifest": MANIFEST_NAME,
        "custom_override": "EXPORT_DIR or an explicit path",
    }


# -------------------------------------------------------------------------------------------------
# v2.2.10 owner export contract (direct /sdcard/Download, atomic, verified, no silent fallback)
# -------------------------------------------------------------------------------------------------
import time as _time
import uuid as _uuid

OWNER_EXPORT_VERSION = "v2.2.10_owner_exports"
OWNER_MANIFEST_NAME = "MusicVault_owner_export_manifest.json"
_OWNER_DIR_ENV = "MUSICVAULT_OWNER_EXPORT_DIR"
_SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "cookie",
    "private_key",
)


def _owner_candidate_dir(config: Any = None, override: Any = None) -> Dict[str, str]:
    """Pick ONE owner export directory. There is no silent private-storage fallback."""
    if override is not None and str(override).strip():
        return {"path": str(override).strip(), "source": "explicit_override"}
    env_owner = str(os.environ.get(_OWNER_DIR_ENV, "") or "").strip()
    if env_owner:
        return {"path": env_owner, "source": "env_owner_export_dir"}
    getter = getattr(config, "get", None)
    if callable(getter):
        configured = str(getter("OWNER_EXPORT_DIR", "") or "").strip()
        if configured:
            return {"path": configured, "source": "configured_owner_export_dir"}
    test_override = str(os.environ.get(_TEST_DEFAULT_EXPORT_ENV, "") or "").strip()
    if test_override:
        return {"path": test_override, "source": "test_isolation_override"}
    # Native Termux exposes /sdcard as a symlink to /storage/emulated/0; Debian PRoot bind-mounts
    # both. Prefer the readable, owner-visible Download folder directly (not a nested app folder).
    for candidate in ("/sdcard/Download", "/storage/emulated/0/Download"):
        path = Path(candidate)
        if path.is_dir():
            return {"path": str(path), "source": "owner_download"}
    return {"path": "/sdcard/Download", "source": "owner_download"}


def resolve_owner_export_dir(config: Any = None, override: Any = None) -> Dict[str, Any]:
    """Return the writable owner Download directory or fail loudly. Never falls back silently.

    Supported: Android Termux ``/sdcard/Download``, Debian PRoot ``/storage/emulated/0/Download``
    and an explicit override (argument, ``MUSICVAULT_OWNER_EXPORT_DIR`` or config
    ``OWNER_EXPORT_DIR``). If the path is not accessible/writable this raises ``RuntimeError``;
    exports are never redirected to private app storage.
    """
    chosen = _owner_candidate_dir(config, override)
    path = Path(chosen["path"]).expanduser()
    try:
        if not path.exists():
            # Explicit owner override may point at a not-yet-created folder; create only that
            # folder itself and only if its parent exists/writable.
            if chosen["source"] == "owner_download":
                raise OSError(f"owner Download directory does not exist: {path}")
            path.mkdir(parents=True, exist_ok=False)
        if not path.is_dir():
            raise OSError(f"owner export path is not a directory: {path}")
        probe = path / f".mv_write_probe_{os.getpid()}_{_uuid.uuid4().hex[:6]}"
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
            fh.flush()
            os.fsync(fh.fileno())
        probe.unlink()
    except OSError as exc:
        raise RuntimeError(
            f"Owner export directory is not accessible or writable: {path} "
            f"(source={chosen['source']}): {exc}. Provide a writable override with "
            "--export-dir or MUSICVAULT_OWNER_EXPORT_DIR; private app storage is not used silently."
        ) from exc
    return {
        "version": OWNER_EXPORT_VERSION,
        "path": str(path),
        "source": chosen["source"],
        "writable": True,
        "direct_download": str(path) in ("/sdcard/Download", "/storage/emulated/0/Download"),
    }


def _redact_value(value: Any, config: Any = None) -> Any:
    if isinstance(value, Mapping):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            k = str(key)
            kl = k.casefold()
            if any(part in kl for part in _SENSITIVE_KEY_PARTS):
                out[k] = "[REDACTED]"
            else:
                out[k] = _redact_value(item, config)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, config) for item in value]
    if isinstance(value, str):
        redactor = getattr(config, "redact", None)
        if callable(redactor):
            try:
                return redactor(value)
            except Exception:
                return value
        if value.startswith(("ya29.", "Bearer ", "AIza", "sk-", "ghp_", "github_pat_")):
            return "[REDACTED]"
    return value


def _atomic_create_text(path: Path, text: str) -> None:
    """Atomically create a NEW file (never overwrite) using temp + hard link."""
    folder = path.parent
    temp = folder / f".{path.name}.{os.getpid()}.{_uuid.uuid4().hex[:8]}.tmp"
    data = text.encode("utf-8")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(temp, path)
    except FileExistsError:
        raise
    except OSError:
        # Filesystems without hard links: exclusive create is still non-overwriting but not atomic.
        try:
            fallback_fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fallback_fd, data)
                os.fsync(fallback_fd)
            finally:
                os.close(fallback_fd)
        finally:
            temp.unlink(missing_ok=True)
        return
    finally:
        temp.unlink(missing_ok=True)


def _owner_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_operation(operation: Any) -> str:
    raw = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(operation or "owner_reconcile"))
    return raw.strip("_")[:48] or "owner_reconcile"


def write_owner_export_bundle(
    operation: str,
    payload: Mapping[str, Any],
    *,
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
    summary: str = "",
    version: Any = "2.2.10",
    config: Any = None,
    directory: Any = None,
    timestamp: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Write owner JSON, CSV, summary and manifest directly to Download, atomically and verified.

    * Unique descriptive timestamped run names (timestamp + random suffix) so repeat runs collide
      neither in name nor content; every file is created exclusively and never overwritten.
    * Explicit ``--export-dir``/env override supports tests and custom storage; inaccessible
      Download fails loudly (no silent fallback).
    * Secret material is redacted before writing.
    * File existence and exact byte size (and SHA-256) are verified after writing.
    """
    resolved = resolve_owner_export_dir(config, directory)
    folder = Path(resolved["path"])
    stamp_dt = timestamp or datetime.now(timezone.utc)
    stamp = stamp_dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    tag = version_tag(version) or "2210"
    op = _safe_operation(operation)

    safe_payload = _redact_value(dict(payload), config)
    row_list = [_redact_value(dict(r), config) for r in (rows or [])]
    if not summary:
        summary_lines = [
            f"MusicVault owner export: {op}",
            f"Version: {version}",
            f"Run UTC: {stamp}",
            f"Directory: {folder}",
        ]
        for key in ("status", "mode", "read_only", "total", "track_count"):
            if key in safe_payload:
                summary_lines.append(f"{key}: {safe_payload[key]}")
        if "counts" in safe_payload and isinstance(safe_payload["counts"], Mapping):
            for key, value in list(safe_payload["counts"].items())[:40]:
                summary_lines.append(f"count.{key}: {value}")
        summary = "\n".join(summary_lines) + "\n"
    safe_summary = _redact_value(str(summary), config)

    # Reserve one unique run base; retry on (very unlikely) collision, never overwrite.
    for attempt in range(8):
        nonce = _uuid.uuid4().hex[:8]
        base = f"MusicVault_{op}_{tag}_{stamp}_{nonce}"
        json_path = folder / f"{base}.json"
        csv_path = folder / f"{base}.csv"
        summary_path = folder / f"{base}_summary.txt"
        if not (json_path.exists() or csv_path.exists() or summary_path.exists()):
            break
    else:
        raise RuntimeError("could not allocate a unique owner export name")

    json_text = json.dumps(safe_payload, indent=2, sort_keys=True, ensure_ascii=False, default=str)
    header, cells = _flatten_rows(row_list)
    if not header:
        header = ["status", "detail"]
        cells = [{"status": str(safe_payload.get("status", "ok")), "detail": str(safe_payload.get("operation", op))}]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(cells)
    csv_text = buf.getvalue()

    written: List[Dict[str, Any]] = []
    for path, text in ((json_path, json_text), (csv_path, csv_text), (summary_path, safe_summary)):
        data = text.encode("utf-8")
        try:
            _atomic_create_text(path, text)
        except OSError as exc:
            raise RuntimeError(f"Failed to write owner export file {path}: {exc}") from exc
        if not path.exists():
            raise RuntimeError(f"Owner export verification failed: file missing after write: {path}")
        size = path.stat().st_size
        if size != len(data):
            raise RuntimeError(
                f"Owner export verification failed: {path} size {size} != expected {len(data)}"
            )
        written.append(
            {
                "kind": path.suffix.lstrip(".").replace("txt", "summary"),
                "path": str(path),
                "relative_path": path.name,
                "size_bytes": size,
                "sha256": sha256(data).hexdigest(),
            }
        )

    entry = {
        "run_id": base,
        "operation": op,
        "version": str(version),
        "version_tag": tag,
        "directory": str(folder),
        "directory_source": resolved["source"],
        "direct_download": resolved.get("direct_download", False),
        "written_utc": stamp_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": written,
        "json_path": str(json_path),
        "csv_path": str(csv_path),
        "summary_path": str(summary_path),
        "rows": len(row_list),
        "verified": True,
        "overwrote": False,
    }

    manifest_path = folder / OWNER_MANIFEST_NAME
    manifest: Dict[str, Any] = {"version": OWNER_EXPORT_VERSION, "exports": []}
    if manifest_path.exists():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("exports"), list):
                manifest = loaded
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Owner export manifest is unreadable: {manifest_path}: {exc}") from exc
    manifest["exports"].append(entry)
    manifest_tmp = folder / f".{OWNER_MANIFEST_NAME}.{os.getpid()}.{_uuid.uuid4().hex[:6]}.tmp"
    manifest_text = json.dumps(_redact_value(manifest, config), indent=2, sort_keys=True, default=str)
    try:
        manifest_tmp.write_text(manifest_text, encoding="utf-8")
        os.replace(manifest_tmp, manifest_path)
    except OSError as exc:
        manifest_tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Failed to update owner export manifest {manifest_path}: {exc}") from exc
    if not manifest_path.exists() or manifest_path.stat().st_size != len(manifest_text.encode("utf-8")):
        raise RuntimeError(f"Owner export manifest verification failed: {manifest_path}")

    entry = dict(entry)
    entry["manifest_path"] = str(manifest_path)
    entry["manifest_verified"] = True
    entry["expected_files"] = [item["relative_path"] for item in written] + [OWNER_MANIFEST_NAME]
    entry["all_files_exist"] = all((folder / name).exists() for name in entry["expected_files"])
    return entry


def describe_owner_exports() -> Dict[str, Any]:
    return {
        "version": OWNER_EXPORT_VERSION,
        "default_directories": ["/sdcard/Download", "/storage/emulated/0/Download"],
        "override": _OWNER_DIR_ENV + " or --export-dir",
        "naming": "MusicVault_{operation}_{version}_{UTCtimestamp}_{nonce}.{json|csv} + _summary.txt",
        "manifest": OWNER_MANIFEST_NAME,
        "atomic": True,
        "never_overwrites": True,
        "verified_existence_and_size": True,
        "silent_private_storage_fallback": False,
        "secret_redaction": True,
    }
