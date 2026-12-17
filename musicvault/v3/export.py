"""Accessible export location resolution and atomic no-overwrite writes.

Automatic exports must land in an accessible shared-storage Downloads location
(``<root>/MusicVault/<version>/results``).  There is deliberately no silent
fallback to the private V3 config directory: callers get an actionable error
with per-candidate diagnostics and can pass ``--out-dir`` or set
``MUSICVAULT_EXPORT_ROOT`` / ``V3_EXPORT_ROOT`` explicitly.
"""
from __future__ import annotations

import csv
import io
import json
import os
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


def _is_shared_root(path: Path) -> bool:
    low = str(path).replace("\\", "/").lower()
    return any(token in low for token in ("/storage/downloads", "/sdcard/download", "/storage/emulated", "/downloads"))


def _default_candidates(config: Any, out_dir: Optional[Path | str]) -> List[Tuple[str, Path, bool]]:
    candidates: List[Tuple[str, Path, bool]] = []
    if out_dir:
        candidates.append(("explicit_out_dir", Path(out_dir), True))
    cfg_root = ""
    if config is not None:
        cfg_root = str(config.get("V3_EXPORT_ROOT", "") or "").strip()
    env_root = str(os.environ.get("MUSICVAULT_EXPORT_ROOT", "") or "").strip()
    if cfg_root:
        candidates.append(("config_or_env_export_root", Path(cfg_root), True))
    if env_root and env_root != cfg_root:
        candidates.append(("env_export_root", Path(env_root), True))
    home = Path.home()
    for label, path in (
        ("termux_shared_downloads", home / "storage" / "downloads"),
        ("android_sdcard_download", Path("/sdcard/Download")),
        ("android_emulated_download", Path("/storage/emulated/0/Download")),
        ("user_downloads", home / "Downloads"),
    ):
        candidates.append((label, path, False))
    # De-duplicate while preserving precedence.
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
    """Inspect all export root candidates without falling back to private paths."""
    raw = list(candidate_roots) if candidate_roots is not None else _default_candidates(config, out_dir)
    candidates: List[Dict[str, Any]] = []
    selected = ""
    for label, path, create in raw:
        info = _probe_dir(Path(path), create=bool(create))
        info["source"] = label
        info["explicit"] = bool(create)
        info["shared_storage"] = _is_shared_root(Path(path))
        candidates.append(info)
        if not selected and info.get("writable"):
            selected = info["path"]
            info["selected"] = True
        else:
            info["selected"] = False
    return {
        "selected_root": selected,
        "candidates": candidates,
        "explicit_alternative": "Pass --out-dir <writable_dir> or set MUSICVAULT_EXPORT_ROOT / V3_EXPORT_ROOT.",
        "private_fallback_allowed": False,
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
    results = root / "MusicVault" / safe_filename_component(V3_PACKAGE_VERSION, "version") / "results"
    try:
        results.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError(
            f"Export root is writable but results directory could not be created: {results} ({exc}). "
            + diag["explicit_alternative"],
            diagnostics=diag,
        ) from exc
    diag["results_dir"] = str(results)
    diag["version_dir"] = safe_filename_component(V3_PACKAGE_VERSION, "version")
    return results, diag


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
    return {
        "export_dir": str(results_dir),
        "files": {"research_summary_json": str(json_path), "research_summary_csv": str(csv_path)},
        "diagnostics": diag,
        "printed_path_instruction": f"Research summary saved automatically to: {results_dir}",
    }
