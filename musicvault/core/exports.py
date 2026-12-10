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

EXPORTS_VERSION = "v2.2.5_exports"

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
