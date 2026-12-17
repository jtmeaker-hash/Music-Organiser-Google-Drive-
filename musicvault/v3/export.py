"""Accessible export location resolution and atomic no-overwrite writes.

Automatic exports land in a verified shared Android Downloads mount at
``<root>/MusicVault/<version>/results``.  Guest-visible rootfs lookalikes
(including ``~/storage/downloads``) are never classified as shared storage.
When no shared Android mount exists and no explicit override is given, results
are preserved in a clearly labelled private spool with a warning and a
one-command recovery path; a private spool is never labelled as shared.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import V3_PACKAGE_VERSION
from .util import canonical_json, safe_filename_component, sha256_text, utc_now


class ExportError(RuntimeError):
    def __init__(self, message: str, diagnostics: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


def _probe_dir(path: Path, *, create: bool) -> Dict[str, Any]:
    p = Path(path).expanduser()
    info: Dict[str, Any] = {
        "path": str(p),
        "exists": p.exists(),
        "is_dir": p.is_dir() if p.exists() else False,
        "writable": False,
        "probe_performed": False,
        "reason": "",
    }
    try:
        if not p.exists():
            if create:
                p.mkdir(parents=True, exist_ok=True)
                info["exists"] = True
                info["is_dir"] = p.is_dir()
                info["reason"] = "created_explicit_root"
            else:
                info["reason"] = "does_not_exist"
                return info
        if not p.is_dir():
            info["reason"] = "not_a_directory"
            return info
        probe = p / f".musicvault_write_probe_{os.getpid()}_{uuid.uuid4().hex[:10]}"
        fd = os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, b"ok")
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            probe.unlink()
        except OSError:
            pass
        info["writable"] = True
        info["probe_performed"] = True
        info["reason"] = "writable"
    except Exception as exc:  # noqa: BLE001 - diagnostics must report permission/mount failures
        info["reason"] = f"{type(exc).__name__}:{exc}"
        try:
            if 'probe' in locals() and probe.exists():
                probe.unlink()
        except Exception:
            pass
    return info


ANDROID_SHARED_MOUNTS: Tuple[Tuple[str, Path], ...] = (
    ("android_mnt_downloads", Path("/mnt/android-downloads")),
    ("android_emulated_download", Path("/storage/emulated/0/Download")),
    ("android_sdcard_download", Path("/sdcard/Download")),
    ("android_primary_download", Path("/storage/self/primary/Download")),
)
ANDROID_CANONICAL_MOUNT = "/mnt/android-downloads"
DEVICE_FILE_MANAGER_PATH = "/storage/emulated/0/Download"
RECOVERY_INSTRUCTION = (
    "After the Android shared Downloads bind is available, run "
    "`musicvault v3 recover-pending-exports` (or the menu option 'Recover pending exports'), "
    "or launch with `~/musicvault-v302.sh` which binds /storage/emulated/0/Download to "
    f"{ANDROID_CANONICAL_MOUNT}."
)
EXPLICIT_LABELS = {"explicit_out_dir", "config_or_env_export_root", "env_export_root", "explicit_override"}
_VERSION_COMPONENT_RE = re.compile(r"^\d+(?:\.\d+)+(?:[-+._A-Za-z0-9]*)?$")


def _normalize_export_root(raw: Path | str) -> Path:
    """Normalize a user-supplied root so MusicVault/<version>/results is not duplicated."""
    p = Path(raw).expanduser()
    parts = list(p.parts)
    if len(parts) >= 2 and parts[-1].lower() == "results":
        prev = parts[-2]
        if prev.lower() == "musicvault" or _VERSION_COMPONENT_RE.match(prev):
            parts.pop()
    if (
        len(parts) >= 2
        and _VERSION_COMPONENT_RE.match(parts[-1])
        and parts[-2].lower() == "musicvault"
    ):
        parts.pop()
    if len(parts) >= 2 and parts[-1].lower() == "musicvault":
        parts.pop()
    return Path(*parts) if parts else p


def _is_shared_mount(path: Path) -> bool:
    """Return True only when path is a real Android shared-storage mount.

    Guest-created lookalikes under the PRoot rootfs share the root filesystem
    device and are rejected.  Symlinks are resolved by stat, but the path must
    still identify the host shared storage (different st_dev from root, or the
    same file as the Android host path via /proc/<pid>/root).
    """
    p = Path(path).expanduser()
    try:
        if not p.is_dir():
            return False
        st = os.stat(p)
        try:
            root_st = os.stat("/")
            if st.st_dev != root_st.st_dev:
                return True
        except OSError:
            pass
        for pid in ("1", "self"):
            try:
                host_view = Path(f"/proc/{pid}/root") / str(p).lstrip("/")
                if host_view.exists() and os.path.samefile(p, host_view):
                    return True
            except OSError:
                continue
        return False
    except OSError:
        return False


def _matches_android_shared_root(path: Path) -> bool:
    p = Path(path).expanduser()
    for _label, known in ANDROID_SHARED_MOUNTS:
        try:
            if p.exists() and known.exists() and os.path.samefile(p, known) and _is_shared_mount(known):
                return True
        except OSError:
            continue
    return False


def _private_spool_root(config: Any) -> Path:
    cfg_dir = getattr(config, "config_dir", None) if config is not None else None
    if cfg_dir is None:
        cfg_dir = Path.home() / ".config" / "musicvault-v3"
    return Path(cfg_dir).expanduser() / "export_spool"


def _default_candidates(config: Any, out_dir: Optional[Path | str]) -> List[Tuple[str, Path, bool]]:
    candidates: List[Tuple[str, Path, bool]] = []
    if out_dir:
        candidates.append(("explicit_out_dir", _normalize_export_root(out_dir), True))
    cfg_root = ""
    if config is not None:
        cfg_root = str(config.get("V3_EXPORT_ROOT", "") or "").strip()
    env_root = str(os.environ.get("MUSICVAULT_EXPORT_ROOT", "") or "").strip()
    if cfg_root:
        candidates.append(("config_or_env_export_root", _normalize_export_root(cfg_root), True))
    if env_root and env_root != cfg_root:
        candidates.append(("env_export_root", _normalize_export_root(env_root), True))
    for label, path in ANDROID_SHARED_MOUNTS:
        candidates.append((label, path, False))
    # De-duplicate while preserving precedence.  Never include $HOME/storage/downloads
    # or other rootfs lookalikes as automatic shared candidates.
    out: List[Tuple[str, Path, bool]] = []
    seen = set()
    for label, path, create in candidates:
        key = str(path.expanduser().resolve(strict=False))
        if key in seen:
            continue
        seen.add(key)
        out.append((label, path.expanduser(), create))
    return out


def export_diagnostics(
    config: Any,
    out_dir: Optional[Path | str] = None,
    *,
    candidate_roots: Optional[Sequence[Tuple[str, Path, bool]]] = None,
) -> Dict[str, Any]:
    """Inspect export root candidates and mark only real Android mounts as shared."""
    custom = candidate_roots is not None
    raw = list(candidate_roots) if custom else _default_candidates(config, out_dir)
    candidates: List[Dict[str, Any]] = []
    selected = ""
    selected_info: Dict[str, Any] = {}
    explicit_present = False
    for label, path, create in raw:
        p = Path(path).expanduser()
        is_explicit = bool(create) or label in EXPLICIT_LABELS
        if is_explicit and label in EXPLICIT_LABELS:
            p = _normalize_export_root(p)
        if is_explicit:
            explicit_present = True
        info = _probe_dir(p, create=bool(create))
        info["source"] = label
        info["explicit"] = is_explicit
        # A path is shared only if it is a real Android mount.  Explicit temp
        # paths and rootfs lookalikes are never mislabelled as shared.
        info["mount_verified"] = _is_shared_mount(p) if info["is_dir"] else False
        info["shared_storage"] = bool(
            info["mount_verified"]
            and (
                any(p == known for _l, known in ANDROID_SHARED_MOUNTS)
                or _matches_android_shared_root(p)
            )
        )
        info["selected"] = False
        candidates.append(info)
        if not selected and info.get("writable") and not is_explicit and any(p == known for _l, known in ANDROID_SHARED_MOUNTS):
            if not info["mount_verified"]:
                info["reason"] = "rootfs_lookalike_not_shared_mount"
                info["writable"] = False
                continue
        if not selected and info.get("writable"):
            selected = info["path"]
            info["selected"] = True
            selected_info = info

    fallback_used = False
    warning = ""
    if not selected and not custom and not explicit_present:
        spool = _private_spool_root(config)
        info = _probe_dir(spool, create=True)
        info.update({
            "source": "private_spool_fallback",
            "explicit": False,
            "mount_verified": False,
            "shared_storage": False,
            "selected": False,
            "storage_kind": "private_spool",
        })
        candidates.append(info)
        if info.get("writable"):
            selected = info["path"]
            info["selected"] = True
            selected_info = info
            fallback_used = True
            warning = (
                "Android shared Downloads mount is unavailable; exports were preserved in the "
                f"private spool {selected} (NOT shared storage). {RECOVERY_INSTRUCTION}"
            )
            info["warning"] = warning

    selected_kind = ""
    if selected_info:
        if selected_info.get("storage_kind") == "private_spool":
            selected_kind = "private_spool"
        elif selected_info.get("shared_storage"):
            selected_kind = "shared_android"
        elif selected_info.get("explicit"):
            selected_kind = "explicit"
        else:
            selected_kind = "candidate"
    selected_shared = bool(selected_info.get("shared_storage"))
    host_path = ""
    if selected:
        if selected_kind == "shared_android":
            if selected == str(Path(ANDROID_CANONICAL_MOUNT)):
                host_path = DEVICE_FILE_MANAGER_PATH
            elif selected.startswith(str(Path(DEVICE_FILE_MANAGER_PATH))):
                host_path = selected
            else:
                host_path = DEVICE_FILE_MANAGER_PATH
        elif selected_kind == "explicit":
            host_path = selected if selected.startswith(str(Path(DEVICE_FILE_MANAGER_PATH))) else ""
    return {
        "selected_root": selected,
        "selected_source": selected_info.get("source", ""),
        "selected_kind": selected_kind,
        "selected_shared_storage": selected_shared,
        "selected_host_path": host_path,
        "shared_storage_selected": selected_shared,
        "fallback_used": fallback_used,
        "private_fallback_allowed": True,
        "private_spool_fallback_allowed": True,
        "private_spool_root": str(_private_spool_root(config)),
        "warning": warning,
        "recovery_action": RECOVERY_INSTRUCTION if fallback_used or not selected_shared else "",
        "candidates": candidates,
        "canonical_android_mount": ANDROID_CANONICAL_MOUNT,
        "device_file_manager_base": DEVICE_FILE_MANAGER_PATH,
        "explicit_alternative": (
            "Pass --out-dir <writable_dir> or set MUSICVAULT_EXPORT_ROOT / V3_EXPORT_ROOT. "
            f"The explicit root is normalized to avoid duplicated MusicVault/<version>/results segments."
        ),
        "probed_utc": utc_now().isoformat().replace("+00:00", "Z"),
    }


def resolve_export_root(
    config: Any,
    *,
    out_dir: Optional[Path | str] = None,
    candidate_roots: Optional[Sequence[Tuple[str, Path, bool]]] = None,
) -> Tuple[Path, Dict[str, Any]]:
    diag = export_diagnostics(config, out_dir, candidate_roots=candidate_roots)
    if not diag["selected_root"]:
        reasons = "; ".join(f"{c['source']}={c['path']} ({c['reason']})" for c in diag["candidates"])
        raise ExportError(
            "No accessible writable export directory was found. "
            f"{diag['explicit_alternative']} Checked: {reasons}",
            diagnostics=diag,
        )
    return Path(diag["selected_root"]), diag


def resolve_results_dir(
    config: Any,
    *,
    out_dir: Optional[Path | str] = None,
    candidate_roots: Optional[Sequence[Tuple[str, Path, bool]]] = None,
) -> Tuple[Path, Dict[str, Any]]:
    root, diag = resolve_export_root(config, out_dir=out_dir, candidate_roots=candidate_roots)
    version_dir = safe_filename_component(V3_PACKAGE_VERSION, "version")
    results = root / "MusicVault" / version_dir / "results"
    try:
        results.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError(
            f"Export root is writable but results directory could not be created: {results} ({exc}). "
            + diag["explicit_alternative"],
            diagnostics=diag,
        ) from exc
    diag["results_dir"] = str(results)
    diag["version_dir"] = version_dir
    diag["results_shared_storage"] = bool(diag.get("selected_shared_storage"))
    diag["results_storage_kind"] = diag.get("selected_kind")
    if diag.get("selected_host_path"):
        diag["device_file_manager_results_path"] = (
            str(Path(diag["selected_host_path"]) / "MusicVault" / version_dir / "results")
        )
    else:
        diag["device_file_manager_results_path"] = ""
    if diag.get("selected_kind") == "shared_android" and diag.get("selected_host_path"):
        diag["host_proof_note"] = (
            "Write/readback was verified in this execution environment only; confirm from native Termux with: "
            f"ls -l {diag['device_file_manager_results_path']}"
        )
    return results, diag


def verify_export_location(
    config: Any,
    *,
    out_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Verify write/readback in the resolved export location and report storage kind."""
    results, diag = resolve_results_dir(config, out_dir=out_dir)
    nonce = uuid.uuid4().hex
    payload = {
        "challenge": nonce,
        "version": V3_PACKAGE_VERSION,
        "results_dir": str(results),
        "storage_kind": diag.get("selected_kind"),
        "timestamp_utc": utc_now().isoformat().replace("+00:00", "Z"),
    }
    sentinel = results / f".musicvault_export_verify_{os.getpid()}_{nonce[:10]}.json"
    verified = False
    error = ""
    try:
        write_exclusive_json(sentinel, payload)
        readback = json.loads(sentinel.read_text(encoding="utf-8"))
        verified = readback.get("challenge") == nonce and readback.get("version") == V3_PACKAGE_VERSION
    except Exception as exc:  # noqa: BLE001 - verify must report failures without crashing
        error = f"{type(exc).__name__}:{exc}"
    finally:
        try:
            if sentinel.exists():
                sentinel.unlink()
        except OSError:
            pass
    kind = diag.get("selected_kind") or "unknown"
    if verified and kind == "shared_android":
        status = "PASS_GUEST_READBACK"
    elif verified and kind == "private_spool":
        status = "WARN_PRIVATE_SPOOL"
    elif verified:
        status = "PASS_EXPLICIT_NON_SHARED"
    else:
        status = "FAIL"
    return {
        "status": status,
        "write_readback_verified": verified,
        "error": error,
        "results_dir": str(results),
        "selected_kind": kind,
        "shared_storage": bool(diag.get("selected_shared_storage")),
        "device_file_manager_results_path": diag.get("device_file_manager_results_path", ""),
        "host_proof": "NOT_RUN_FROM_GUEST" if kind == "shared_android" else "NOT_APPLICABLE",
        "host_proof_command": (
            f"ls -l {diag.get('device_file_manager_results_path')}"
            if kind == "shared_android" else ""
        ),
        "warning": diag.get("warning", ""),
        "recovery_action": diag.get("recovery_action", ""),
        "diagnostics": diag,
    }


def recover_pending_exports(
    config: Any,
    *,
    out_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Copy verified private-spool exports into a verified shared/explicit destination."""
    spool_root = _private_spool_root(config)
    pending: List[Path] = []
    if spool_root.is_dir():
        for p in sorted(spool_root.rglob("*")):
            if p.is_file() and not p.is_symlink():
                pending.append(p)
    base = {
        "source_root": str(spool_root),
        "pending_count": len(pending),
        "auto_delete_permitted": False,
        "moved_files": [],
        "failed_files": [],
    }
    if not pending:
        return {**base, "status": "NO_PENDING_EXPORTS", "all_verified": True}
    try:
        target_root, diag = resolve_export_root(config, out_dir=out_dir)
    except ExportError as exc:
        return {
            **base,
            "status": "HELD_IN_PRIVATE_SPOOL",
            "all_verified": False,
            "error": str(exc),
            "warning": getattr(exc, "diagnostics", {}).get("warning", "") or diag_warning(config),
            "recovery_action": RECOVERY_INSTRUCTION,
        }
    if diag.get("selected_kind") == "private_spool":
        return {
            **base,
            "status": "HELD_IN_PRIVATE_SPOOL",
            "all_verified": False,
            "results_dir": str(target_root / "MusicVault" / V3_PACKAGE_VERSION / "results"),
            "warning": diag.get("warning", ""),
            "recovery_action": diag.get("recovery_action", RECOVERY_INSTRUCTION),
            "diagnostics": diag,
        }
    moved: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for src in pending:
        try:
            rel = src.relative_to(spool_root)
            dest = target_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = src.read_bytes()
            src_sha = hashlib.sha256(data).hexdigest()
            written = None
            candidate = dest
            for attempt in range(8):
                try:
                    written = write_exclusive_bytes(candidate, data)
                    break
                except FileExistsError:
                    candidate = dest.with_name(
                        f"{dest.stem}__recovered_{hashlib.sha256((str(rel) + str(attempt)).encode()).hexdigest()[:8]}{dest.suffix}"
                    )
            if written is None:
                raise ExportError(f"Could not allocate unique recovery filename for {rel}")
            dst_sha = hashlib.sha256(written.read_bytes()).hexdigest()
            ok = dst_sha == src_sha and written.stat().st_size == len(data)
            if not ok:
                failed.append({"source": str(src), "destination": str(written), "reason": "sha_mismatch"})
                continue
            src.unlink()
            moved.append({
                "source": str(src),
                "destination": str(written),
                "size": len(data),
                "sha256": dst_sha,
                "verified": True,
                "source_removed_after_verification": True,
            })
        except Exception as exc:  # noqa: BLE001
            failed.append({"source": str(src), "reason": f"{type(exc).__name__}:{exc}"})
    # Clean empty spool directories, never non-empty ones.
    if spool_root.exists():
        for d in sorted((p for p in spool_root.rglob("*") if p.is_dir()), key=lambda x: len(x.parts), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass
        try:
            spool_root.rmdir()
        except OSError:
            pass
    status = "RECOVERED" if not failed else ("PARTIAL" if moved else "FAILED")
    return {
        **base,
        "status": status,
        "all_verified": bool(moved) and not failed,
        "target_root": str(target_root),
        "target_results_dir": str(target_root / "MusicVault" / safe_filename_component(V3_PACKAGE_VERSION, "version") / "results"),
        "target_kind": diag.get("selected_kind"),
        "moved_files": moved,
        "failed_files": failed,
        "warning": diag.get("warning", ""),
        "recovery_action": diag.get("recovery_action", ""),
        "diagnostics": diag,
    }


def diag_warning(config: Any) -> str:
    try:
        return str(export_diagnostics(config).get("warning", ""))
    except Exception:  # noqa: BLE001
        return ""


def unique_output_path(
    out_dir: Path | str,
    command: str,
    *,
    run_stamp: Optional[str] = None,
    cohort: str = "",
    ext: str = "json",
    timestamp: Optional[datetime] = None,
    nonce: str = "",
) -> Path:
    now = timestamp or utc_now()
    date_part = now.strftime("%Y%m%d")
    time_part = now.strftime("%H%M%S")
    micro = now.strftime("%f")
    cmd = safe_filename_component(command, "export").replace(" ", "-")
    coh = safe_filename_component(cohort or "all", "all").replace(" ", "-")
    run = safe_filename_component(run_stamp or f"{date_part}T{time_part}Z", "run").replace(" ", "-")
    token = safe_filename_component(nonce, str(int(micro))) if nonce else str(int(micro))
    base = f"{cmd}_{coh}_{date_part}_{time_part}_{run}_{token}"
    digest = sha256_text("|".join((cmd, coh, date_part, time_part, run, token)))[:8]
    filename = f"{base[:220]}_{digest}.{str(ext or 'json').lstrip('.')}"
    return Path(out_dir) / filename


def write_exclusive_bytes(path: Path | str, data: bytes) -> Path:
    """Atomically write a new file without ever replacing an existing path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(str(tmp), str(p))
        except FileExistsError:
            raise
        except OSError:
            # Some Android/FUSE filesystems do not support hard links.  O_EXCL still
            # guarantees that the final path is created atomically without overwrite.
            fdf = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fdf, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
            except BaseException:
                try:
                    p.unlink()
                except OSError:
                    pass
                raise
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return p


def write_exclusive_text(path: Path | str, text: str) -> Path:
    return write_exclusive_bytes(path, text.encode("utf-8"))


def write_exclusive_json(path: Path | str, payload: Any) -> Path:
    return write_exclusive_text(
        path,
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n",
    )


def _csv_safe(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    if text.startswith(("=", "+", "-", "@")) and not text.startswith(("http://", "https://")):
        return "'" + text
    return text


def render_csv_text(rows: Iterable[Mapping[str, Any]], columns: Optional[Sequence[str]] = None) -> str:
    materialized = [dict(r) for r in rows]
    cols = list(columns) if columns else sorted({k for row in materialized for k in row})
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for row in materialized:
        writer.writerow({c: _csv_safe(row.get(c, "")) for c in cols})
    return buf.getvalue()


def write_exclusive_csv(
    path: Path | str,
    rows: Iterable[Mapping[str, Any]],
    columns: Optional[Sequence[str]] = None,
) -> Path:
    return write_exclusive_text(path, render_csv_text(rows, columns))


def write_json_unique(
    out_dir: Path | str,
    command: str,
    payload: Any,
    *,
    run_stamp: Optional[str] = None,
    cohort: str = "",
    ext: str = "json",
) -> Path:
    now = utc_now()
    for attempt in range(8):
        path = unique_output_path(
            out_dir, command, run_stamp=run_stamp, cohort=cohort, ext=ext,
            timestamp=now, nonce=f"{attempt}" if attempt else "",
        )
        try:
            return write_exclusive_json(path, payload)
        except FileExistsError:
            continue
    raise ExportError(f"Could not allocate a unique export filename in {out_dir} for {command}.")


def write_csv_unique(
    out_dir: Path | str,
    command: str,
    rows: Iterable[Mapping[str, Any]],
    columns: Optional[Sequence[str]] = None,
    *,
    run_stamp: Optional[str] = None,
    cohort: str = "",
) -> Path:
    now = utc_now()
    materialized = [dict(r) for r in rows] if not isinstance(rows, list) else rows
    for attempt in range(8):
        path = unique_output_path(
            out_dir, command, run_stamp=run_stamp, cohort=cohort, ext="csv",
            timestamp=now, nonce=f"{attempt}" if attempt else "",
        )
        try:
            return write_exclusive_csv(path, materialized, columns)
        except FileExistsError:
            continue
    raise ExportError(f"Could not allocate a unique export filename in {out_dir} for {command}.")


def compact_summary(result: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a small, terminal-friendly summary for research/report exports."""
    summary = dict(result.get("summary") or {})
    out = {
        "status": result.get("status"),
        "mode": result.get("mode"),
        "run_id": result.get("run_id"),
        "dry_run": result.get("dry_run"),
        "network_allowed": result.get("network_allowed"),
        "files": summary.get("files", len(result.get("reports") or [])),
        "summary": summary,
    }
    if result.get("export"):
        out["export"] = result["export"]
    return out


def research_csv_rows(result: Mapping[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for report in result.get("reports") or []:
        fid = str(report.get("file_id") or "")
        query = report.get("query") or {}
        base = {
            "run_id": result.get("run_id") or "",
            "mode": result.get("mode") or "",
            "dry_run": bool(result.get("dry_run")),
            "file_id": fid,
            "artist": query.get("artist") or "",
            "title": query.get("title") or "",
            "terminal_reason": report.get("terminal_reason") or "",
            "file_status": report.get("status") or "",
        }
        disps = report.get("dispositions") or []
        attempts = report.get("attempts") or []
        if not attempts and not disps:
            rows.append({**base, "provider": "", "attempt_status": "not_attempted", "reason": report.get("terminal_reason") or ""})
            continue
        for att in attempts:
            provider = str(att.get("provider") or att.get("provider_name") or "")
            matching = [d for d in disps if str(d.get("provider") or "") == provider]
            if not matching:
                rows.append({
                    **base, "provider": provider,
                    "attempt_status": att.get("status") or "",
                    "reason": att.get("terminal_reason") or att.get("error") or "",
                    "cache_hit": bool(att.get("cache_hit")),
                    "cache_source": att.get("cache_source") or "",
                    "network_attempted": bool(att.get("network_attempted")),
                    "request_count": att.get("request_count", att.get("requests", 0)),
                    "lookup_result": att.get("lookup_result") or "",
                    "artist_hints_advisory": canonical_json(att.get("artist_hints") or []),
                    "disposition_status": "",
                    "candidate_bpm": "", "candidate_key": "", "candidate_genre": "", "candidate_subgenre": "",
                    "identity_score": "", "identity_scope": "", "verification": "",
                    "persisted_fields": "", "blocked_reasons": "",
                })
            for disp in matching:
                cand = disp.get("candidate_values") or disp.get("candidates") or {}
                rows.append({
                    **base, "provider": provider,
                    "attempt_status": att.get("status") or "",
                    "reason": disp.get("reason") or att.get("terminal_reason") or "",
                    "cache_hit": bool(disp.get("cache_hit", att.get("cache_hit"))),
                    "cache_source": disp.get("cache_source") or att.get("cache_source") or "",
                    "network_attempted": bool(att.get("network_attempted")),
                    "request_count": att.get("request_count", att.get("requests", 0)),
                    "lookup_result": att.get("lookup_result") or "",
                    "artist_hints_advisory": canonical_json(att.get("artist_hints") or []),
                    "disposition_status": disp.get("status") or "",
                    "candidate_bpm": cand.get("bpm", disp.get("bpm", "")),
                    "candidate_key": cand.get("key", disp.get("key", "")),
                    "candidate_genre": cand.get("genre", disp.get("genre", "")),
                    "candidate_subgenre": cand.get("subgenre", disp.get("subgenre", "")),
                    "identity_score": disp.get("identity_score", ""),
                    "identity_scope": disp.get("identity_scope", ""),
                    "verification": disp.get("verification", ""),
                    "persisted_fields": ",".join(disp.get("persisted_fields") or []),
                    "blocked_reasons": canonical_json(disp.get("blocked_fields") or []),
                })
    if not rows:
        rows.append({"run_id": result.get("run_id") or "", "mode": result.get("mode") or "", "file_id": "", "file_status": result.get("status") or "", "terminal_reason": result.get("terminal_reason") or ""})
    return rows


def export_research_summary(
    result: Mapping[str, Any],
    config: Any,
    *,
    run_stamp: Optional[str] = None,
    cohort: str = "",
    out_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    results_dir, diag = resolve_results_dir(config, out_dir=out_dir)
    report_list = list(result.get("reports") or [])
    cohort_value = cohort or (f"files-{len(report_list)}" if report_list else "none")
    payload = dict(result)
    payload.pop("export", None)
    json_path = write_json_unique(
        results_dir, "research-summary", payload, run_stamp=run_stamp, cohort=cohort_value, ext="json"
    )
    rows = research_csv_rows(result)
    cols = [
        "run_id", "mode", "dry_run", "file_id", "artist", "title", "provider", "attempt_status",
        "disposition_status", "reason", "terminal_reason", "file_status", "cache_hit", "cache_source",
        "network_attempted", "request_count", "lookup_result", "artist_hints_advisory",
        "candidate_bpm", "candidate_key", "candidate_genre", "candidate_subgenre",
        "identity_score", "identity_scope", "verification", "persisted_fields", "blocked_reasons",
    ]
    csv_path = write_csv_unique(
        results_dir, "research-summary", rows, cols, run_stamp=run_stamp, cohort=cohort_value
    )
    out = {
        "export_dir": str(results_dir),
        "files": {"research_summary_json": str(json_path), "research_summary_csv": str(csv_path)},
        "diagnostics": diag,
        "selected_kind": diag.get("selected_kind"),
        "shared_storage": bool(diag.get("selected_shared_storage")),
        "device_file_manager_results_path": diag.get("device_file_manager_results_path", ""),
        "printed_path_instruction": f"Research summary saved automatically to: {results_dir}",
    }
    if diag.get("warning"):
        out["warning"] = diag["warning"]
        out["recovery_action"] = diag.get("recovery_action", RECOVERY_INSTRUCTION)
    return out
