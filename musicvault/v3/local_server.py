"""MusicVault V3 Local — mobile-friendly loopback control centre.

Security:
- loopback bind only (127.0.0.1/localhost/::1);
- Host/Origin/Sec-Fetch-Site validation;
- authenticated state-changing requests require a SameSite=Strict HttpOnly session cookie
  (or X-MusicVault-Session header) AND a per-session X-MusicVault-CSRF header;
- mutations are disabled by default and gated by V3_MUTATIONS_ENABLED / --enable-mutations;
- strict CSP without inline scripts; static allowlist; never serves config/token/DB files;
- no acoustic UI, counters, tasks or endpoints.
"""
from __future__ import annotations

import argparse
import pathlib
import secrets
import sys
from typing import Any, Dict, List, Optional

try:
    from fastapi import FastAPI, HTTPException, Query, Request, Response
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from pydantic import BaseModel, ConfigDict, Field
    _LOCAL_APP_AVAILABLE = True
    _LOCAL_APP_IMPORT_ERROR = ""
except Exception as _exc:  # optional [local-app] extra must not break core CLI/installer checks
    _LOCAL_APP_AVAILABLE = False
    _LOCAL_APP_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

    class BaseModel:  # type: ignore[no-redef]
        pass

    class ConfigDict(dict):  # type: ignore[no-redef]
        pass

    def Field(default=None, **kwargs):  # type: ignore[no-redef]
        return default

    def Query(default=None, **kwargs):  # type: ignore[no-redef]
        return default

    class HTTPException(Exception):  # type: ignore[no-redef]
        def __init__(self, status_code: int = 500, detail: str = ""):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class FastAPI:  # type: ignore[no-redef]
        pass

    Request = Response = FileResponse = HTMLResponse = JSONResponse = object  # type: ignore[assignment,misc]

from .. import __version__ as PACKAGE_VERSION
from . import V3_PACKAGE_VERSION
from .config import V3Config
from .service import V3Service, V3ServiceError, V3ServiceHold
from .util import utc_iso

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static_local"
ALLOWED_STATIC = {
    "index.html": ("text/html; charset=utf-8", "no-cache"),
    "app.js": ("application/javascript; charset=utf-8", "no-cache"),
    "styles.css": ("text/css; charset=utf-8", "no-cache"),
    "icon.svg": ("image/svg+xml", "public, max-age=86400"),
}
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver", "::1"}
ALLOWED_ORIGIN_PREFIXES = ("http://127.0.0.1", "http://localhost", "http://testserver", "http://[::1]")
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class V3ActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_ids: List[str] = Field(default_factory=list, max_length=5000)
    confirm: bool = False


class LockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: str = Field(..., min_length=1, max_length=160)
    field: str = Field(..., pattern="^(genre|subgenre|bpm|key)$")
    action: str = Field(..., pattern="^(set|clear)$")
    value: str = Field(default="", max_length=160)
    note: str = Field(default="", max_length=500)


class UserFieldsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: Dict[str, str] = Field(default_factory=dict)
    note: str = Field(default="", max_length=500)


class ReviewActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: str = Field(..., min_length=1, max_length=160)
    field: str = Field(..., pattern="^(genre|subgenre|bpm|key)$")
    action: str = Field(..., pattern="^(accept|reject|hold)$")
    value: str = Field(default="", max_length=160)
    note: str = Field(default="", max_length=500)


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_type: str = Field(..., pattern="^(resolve_library|plan_organisation|export_reports|backup|sheet_local_stage|validate_migration)$")
    params: Dict[str, Any] = Field(default_factory=dict)


class OrganisationPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persist: bool = False
    vault_root_id: str = Field(default="", max_length=160)
    source_root_id: str = Field(default="", max_length=160)


class OrganisationExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_digest: str = Field(..., min_length=8, max_length=128)
    confirm: bool = False
    vault_root_id: str = Field(default="", max_length=160)
    source_root_id: str = Field(default="", max_length=160)


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_stamp: str = Field(default="", max_length=80)
    out_dir: str = Field(default="", max_length=500)


class BackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(default="local", max_length=80)


class RestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_path: str = Field(..., min_length=1, max_length=500)
    confirm: bool = False


class SheetStageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_stamp: str = Field(default="", max_length=80)


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: str = Field(..., min_length=1, max_length=160)
    allow_network: bool = False
    dry_run: bool = True
    mode: str = Field(default="", max_length=20)
    confirm_persist: bool = False
    max_files: int = Field(default=1, ge=1, le=10)
    providers: List[str] = Field(default_factory=list, max_length=10)


def _host_ok(raw: str) -> bool:
    host = (raw or "").strip().lower()
    if not host:
        return False
    if host.startswith("["):
        name = host.split("]", 1)[0].lstrip("[")
    else:
        name = host.split(":", 1)[0]
    return name in ALLOWED_HOSTS


def _origin_ok(raw: str) -> bool:
    orig = (raw or "").strip().lower()
    if not orig:
        return True
    return any(orig == p or orig.startswith(p + ":") for p in ALLOWED_ORIGIN_PREFIXES)


def create_app(
    *,
    config: Optional[V3Config] = None,
    config_dir: Optional[pathlib.Path | str] = None,
    db_path: Optional[pathlib.Path | str] = None,
    service: Optional[V3Service] = None,
    enable_mutations: bool = False,
    session_token: Optional[str] = None,
    csrf_token: Optional[str] = None,
) -> FastAPI:
    if not _LOCAL_APP_AVAILABLE:
        raise RuntimeError(
            "Local app optional dependencies are missing. Install with: pip install 'musicvault[local-app]' "
            f"({_LOCAL_APP_IMPORT_ERROR})"
        )
    if service is None:
        cfg = config or V3Config(config_dir=config_dir, db_path=db_path)
        service = V3Service(cfg, db_path=db_path)
    config_obj = service.config
    app = FastAPI(title="MusicVault V3 Local", version=V3_PACKAGE_VERSION, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.state.config = config_obj
    app.state.session_token = session_token or secrets.token_urlsafe(24)
    app.state.csrf_token = csrf_token or secrets.token_urlsafe(24)
    app.state.allow_mutations = bool(enable_mutations or config_obj.mutations_enabled)

    def _session_valid(request: Request) -> bool:
        cookie_val = request.cookies.get("mv3_session", "")
        hdr_val = request.headers.get("x-musicvault-session", "")
        expected = app.state.session_token
        return bool(
            (cookie_val and secrets.compare_digest(cookie_val, expected))
            or (hdr_val and secrets.compare_digest(hdr_val, expected))
        )

    @app.middleware("http")
    async def security_guard(request: Request, call_next):
        if not _host_ok(request.headers.get("host", "")):
            return JSONResponse(status_code=403, content={"error": "forbidden_host", "detail": "Only loopback hosts are allowed."})
        origin = request.headers.get("origin", "")
        if origin and not _origin_ok(origin):
            return JSONResponse(status_code=403, content={"error": "forbidden_origin", "detail": "Cross-origin request rejected."})
        sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return JSONResponse(status_code=403, content={"error": "forbidden_fetch_site", "detail": "Cross-site fetch rejected."})
        if request.method.upper() in WRITE_METHODS:
            if not app.state.allow_mutations:
                return JSONResponse(status_code=403, content={"error": "mutations_disabled", "detail": "Local mutations are disabled. Start with --enable-mutations or set V3_MUTATIONS_ENABLED=True."})
            if not _session_valid(request):
                return JSONResponse(status_code=401, content={"error": "authentication_required", "detail": "Valid session cookie or X-MusicVault-Session header required."})
            csrf = request.headers.get("x-musicvault-csrf", "")
            if not csrf or not secrets.compare_digest(csrf, app.state.csrf_token):
                return JSONResponse(status_code=403, content={"error": "csrf_required", "detail": "Valid X-MusicVault-CSRF header required."})
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def _run(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except (V3ServiceHold, V3ServiceError) as exc:
            raise HTTPException(status_code=409 if isinstance(exc, V3ServiceHold) else 400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Internal error: {type(exc).__name__}")

    # -- static shell -----------------------------------------------------
    @app.get("/")
    def index() -> Response:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        resp = HTMLResponse(html)
        resp.set_cookie("mv3_session", app.state.session_token, httponly=True, samesite="strict", path="/")
        return resp

    @app.get("/static/{asset}")
    def static_asset(asset: str) -> Response:
        if asset not in ALLOWED_STATIC:
            raise HTTPException(status_code=404, detail="Unknown static asset")
        media, cache = ALLOWED_STATIC[asset]
        path = STATIC_DIR / asset
        if not path.exists():
            raise HTTPException(status_code=404, detail="Static asset missing")
        resp = FileResponse(path, media_type=media)
        resp.headers["Cache-Control"] = cache
        return resp

    # -- session / health -------------------------------------------------
    @app.get("/api/v3/health")
    def api_health(request: Request) -> Dict[str, Any]:
        h = _run(service.health)
        h["authenticated_session"] = _session_valid(request)
        h["mutations_enabled"] = app.state.allow_mutations
        if _session_valid(request):
            h["csrf_token"] = app.state.csrf_token
        return h

    @app.get("/api/v3/session")
    def api_session(request: Request) -> Dict[str, Any]:
        if not _session_valid(request):
            raise HTTPException(status_code=401, detail="Valid session required")
        return {
            "csrf_token": app.state.csrf_token,
            "mutations_enabled": app.state.allow_mutations,
            "live_drive_authorised": bool(config_obj.live_drive_authorised),
            "sheet_title": config_obj.sheet_title,
        }

    # -- read views -------------------------------------------------------
    @app.get("/api/v3/dashboard")
    def dashboard() -> Dict[str, Any]:
        return _run(service.dashboard)

    @app.get("/api/v3/coverage")
    def coverage() -> Dict[str, Any]:
        return _run(service.coverage)

    @app.get("/api/v3/taxonomy")
    def taxonomy() -> Dict[str, Any]:
        return _run(service.taxonomy)

    @app.get("/api/v3/benchmarks")
    def benchmarks() -> List[Dict[str, Any]]:
        return _run(service.benchmarks)

    @app.get("/api/v3/tracks")
    def tracks(
        query: str = Query(default="", max_length=200),
        status: str = Query(default="", max_length=32),
        field: str = Query(default="", max_length=32),
        state: str = Query(default="", max_length=32),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=500),
        sort: str = Query(default="file_id", max_length=32),
        order: str = Query(default="asc", pattern="^(asc|desc)$"),
    ) -> Dict[str, Any]:
        return _run(service.list_tracks, query=query, status=status, field=field, state=state, page=page, page_size=page_size, sort=sort, order=order)

    @app.get("/api/v3/tracks/{file_id}")
    def track_detail(file_id: str) -> Dict[str, Any]:
        return _run(service.track_detail, file_id)

    @app.get("/api/v3/review")
    def review(limit: int = Query(default=200, ge=1, le=2000)) -> Dict[str, Any]:
        return _run(service.review_queue, limit=limit)

    @app.get("/api/v3/duplicates")
    def duplicates() -> Dict[str, Any]:
        return _run(service.duplicates)

    @app.get("/api/v3/organisation/plan")
    def org_plan(vault_root_id: str = Query(default="", max_length=160), source_root_id: str = Query(default="", max_length=160)) -> Dict[str, Any]:
        return _run(service.organisation_plan, vault_root_id=vault_root_id, source_root_id=source_root_id, persist=False)

    @app.get("/api/v3/organisation/status")
    def org_status() -> Dict[str, Any]:
        return _run(service.organisation_jobs)

    @app.get("/api/v3/jobs")
    def jobs(limit: int = Query(default=100, ge=1, le=500)) -> List[Dict[str, Any]]:
        return _run(service.jobs, limit=limit)

    @app.get("/api/v3/jobs/{job_id}")
    def job_detail(job_id: str) -> Dict[str, Any]:
        return _run(service.job_detail, job_id)

    @app.get("/api/v3/settings")
    def settings() -> Dict[str, Any]:
        h = _run(service.health)
        h["allow_mutations_runtime"] = app.state.allow_mutations
        return h

    @app.get("/api/v3/sheet/status")
    def sheet_status() -> Dict[str, Any]:
        return {
            "title": config_obj.sheet_title,
            "v3_sheet_id": config_obj.get("V3_SHEET_ID", "") or "",
            "legacy_sheet_id_forbidden": True,
            "distinct_from_legacy": bool(config_obj.get("V3_SHEET_ID", "") and config_obj.get("V3_SHEET_ID", "") != config_obj.legacy_sheet_id),
            "local_staging_available": True,
            "live_creation_requires_cli_owner_gate": True,
        }

    # -- guarded mutations ------------------------------------------------
    @app.post("/api/v3/locks")
    def locks(body: LockRequest) -> Dict[str, Any]:
        if body.action == "set":
            return _run(service.set_lock, body.file_id, body.field, body.value, note=body.note)
        return _run(service.clear_lock, body.file_id, body.field)

    @app.post("/api/v3/tracks/{file_id}/fields")
    def update_track_fields(file_id: str, body: UserFieldsRequest) -> Dict[str, Any]:
        return _run(service.update_user_fields, file_id, body.fields, note=body.note)

    @app.post("/api/v3/review/action")
    def review_action(body: ReviewActionRequest) -> Dict[str, Any]:
        return _run(service.review_action, body.file_id, body.field, body.action, value=body.value, note=body.note)

    @app.post("/api/v3/jobs")
    def create_job(body: JobRequest) -> Dict[str, Any]:
        if body.job_type in ("backup", "sheet_local_stage") and not bool(body.params.get("confirm", True)):
            raise HTTPException(status_code=409, detail="Explicit confirm required")
        params = dict(body.params)
        if body.job_type == "resolve_library" and not params.get("confirm"):
            # resolve_library job is guarded by mutations gate already; confirm optional.
            params.setdefault("confirm", True)
        return _run(service.start_job, body.job_type, params, wait=False)

    @app.post("/api/v3/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> Dict[str, Any]:
        return _run(service.cancel_job, job_id)

    @app.post("/api/v3/jobs/{job_id}/pause")
    def pause_job(job_id: str) -> Dict[str, Any]:
        return _run(service.pause_job, job_id)

    @app.post("/api/v3/jobs/{job_id}/resume")
    def resume_job(job_id: str) -> Dict[str, Any]:
        return _run(service.resume_job, job_id)

    @app.post("/api/v3/organisation/plan")
    def org_plan_persist(body: OrganisationPlanRequest) -> Dict[str, Any]:
        return _run(service.organisation_plan, vault_root_id=body.vault_root_id, source_root_id=body.source_root_id, persist=bool(body.persist))

    @app.post("/api/v3/organisation/execute")
    def org_execute(body: OrganisationExecuteRequest) -> Dict[str, Any]:
        if not body.confirm:
            raise HTTPException(status_code=409, detail="Explicit confirm=true required for physical move execution")
        if not config_obj.live_drive_authorised:
            raise HTTPException(status_code=409, detail="HOLD: live Drive moves are disabled (V3_LIVE_DRIVE_AUTHORISED=False). Candidate phase only plans/previews.")
        raise HTTPException(status_code=409, detail="HOLD: live move execution requires the explicit guided owner CLI cutover workflow with a verified Drive transport.")

    @app.post("/api/v3/resolve")
    def resolve(body: V3ActionRequest) -> Dict[str, Any]:
        job = _run(service.start_job, "resolve_library", {"file_ids": body.file_ids, "confirm": True}, wait=False)
        return job

    @app.post("/api/v3/export")
    def export(body: ExportRequest) -> Dict[str, Any]:
        return _run(service.export_reports, body.run_stamp or None, out_dir=body.out_dir or None)

    @app.post("/api/v3/backup")
    def backup(body: BackupRequest) -> Dict[str, Any]:
        return _run(service.backup, body.label)

    @app.post("/api/v3/restore")
    def restore(body: RestoreRequest) -> Dict[str, Any]:
        return _run(service.restore_backup, body.backup_path, confirm=body.confirm)

    @app.post("/api/v3/sheet/local-stage")
    def sheet_local_stage(body: SheetStageRequest) -> Dict[str, Any]:
        return _run(service.stage_local_sheet, None, body.run_stamp or None)

    @app.post("/api/v3/research")
    def research(body: ResearchRequest) -> Dict[str, Any]:
        mode = body.mode or ("preview" if body.allow_network else "offline")
        return _run(
            service.targeted_research, body.file_id, providers=None,
            provider_names=body.providers or None, mode=mode,
            allow_network=bool(body.allow_network), dry_run=body.dry_run,
            confirm_persist=bool(body.confirm_persist), max_files=body.max_files,
            export_summary=False,
        )

    return app


def build_cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="musicvault-local", description="MusicVault V3 Local — loopback mobile-friendly control centre (no acoustic features).")
    p.add_argument("--config-dir", default="", help="Isolated V3 config directory (default ~/.config/musicvault-v3).")
    p.add_argument("--db", default="", help="Explicit V3 SQLite DB path (never a legacy V2 DB).")
    p.add_argument("--host", default="127.0.0.1", help="Loopback bind host only (default 127.0.0.1).")
    p.add_argument("--port", type=int, default=8765, help="Bind port (default 8765).")
    p.add_argument("--enable-mutations", action="store_true", help="Opt in to guarded state-changing endpoints for this process.")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_cli_parser().parse_args(argv)
    host = str(args.host or "127.0.0.1").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(f"Refusing non-loopback bind host: {host!r}. Use 127.0.0.1.", file=sys.stderr)
        return 2
    if not _LOCAL_APP_AVAILABLE:
        print(
            "Local app optional dependencies are missing. Install with: pip install 'musicvault[local-app]' "
            f"({_LOCAL_APP_IMPORT_ERROR})",
            file=sys.stderr,
        )
        return 1
    cfg = V3Config(config_dir=args.config_dir or None, db_path=args.db or None)
    service = V3Service(cfg)
    app = create_app(service=service, enable_mutations=args.enable_mutations)
    try:
        import uvicorn
    except Exception as exc:
        print("uvicorn is required for the Local app: pip install 'musicvault[local-app]'", file=sys.stderr)
        return 1
    print(f"MusicVault V3 Local: http://{host}:{args.port}/  (loopback only; mutations={'ON' if app.state.allow_mutations else 'OFF'}; no acoustic runtime)")
    print(f"V3 DB: {service.db_path}")
    print(f"Config: {cfg.config_dir} (isolated V3 namespace)")
    uvicorn.run(app, host="127.0.0.1" if host in ("localhost", "127.0.0.1") else host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
