"""Hardened localhost-only FastAPI server & CLI launcher for MusicVault Local v0.3.0 Alpha.

Security & read-only guarantees:
- Binds strictly to ``127.0.0.1`` only (refuses non-loopback hosts).
- Validates ``Host``, ``Origin``, and ``Sec-Fetch-Site`` headers on every request; rejects hostile
  or cross-origin requests (403).
- Strictly READ-ONLY by default: rejects ALL mutating HTTP methods (POST/PUT/PATCH/DELETE -> 405).
- Explicit write opt-in (``--enable-review-writes`` or ``--enable-live-moves``) enables ONLY
  explicitly allowlisted ``/api/v1/move-review/*`` POST endpoints, each authenticated with BOTH the
  ``SameSite=Strict`` HttpOnly session cookie (or ``X-MusicVault-Session``) AND a per-session
  ``X-MusicVault-CSRF`` token, plus strict typed Pydantic input validation.
- Strict CSP (``default-src 'self'``, no CDN, no inline scripts), ``X-Content-Type-Options: nosniff``,
  ``X-Frame-Options: DENY``, ``Referrer-Policy: no-referrer``, and ``Cache-Control: no-store`` on ``/api/*``.
- Never serves ``.env``, ``token.json``, SQLite files, or arbitrary filesystem paths.
"""
from __future__ import annotations

import argparse
import pathlib
import secrets
import sqlite3
import sys
from typing import Any, Callable, Dict, List, Optional

import anyio
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..config import Config
from . import API_VERSION, APP_NAME, APP_VERSION, DEFAULT_HOST, DEFAULT_PORT
from .adapter import ReadOnlyEngineAdapter
from .move_review_service import MAX_REVIEW_PAGE_SIZE, MoveReviewService

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
ALLOWED_STATIC_FILES = {
    # The shell (HTML/JS/CSS) must always revalidate so a new candidate is never masked by a cached
    # old build. Vendored assets are content-stable and may be cached longer.
    "index.html": ("text/html; charset=utf-8", "no-cache"),
    "styles.css": ("text/css; charset=utf-8", "no-cache"),
    "app.js": ("application/javascript; charset=utf-8", "no-cache"),
    "manifest.webmanifest": ("application/manifest+json; charset=utf-8", "no-cache"),
    "sw.js": ("application/javascript; charset=utf-8", "no-cache"),
    "icon.svg": ("image/svg+xml", "public, max-age=86400"),
    "vendor/chart.umd.min.js": ("application/javascript; charset=utf-8", "public, max-age=86400"),
    "vendor/CHARTJS_LICENSE.md": ("text/plain; charset=utf-8", "public, max-age=86400"),
}

# Connection-level failures raised when a mobile browser drops a slow request. They are expected
# behaviour, not server faults, so they are answered (and counted) instead of logging tracebacks.
_CLIENT_GONE_EXCEPTIONS = (anyio.WouldBlock, anyio.ClosedResourceError, anyio.BrokenResourceError)

_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver"}
_ALLOWED_ORIGIN_PREFIXES = ("http://127.0.0.1", "http://localhost", "http://testserver")
_READ_ONLY_METHODS = {"GET", "HEAD"}
_MOVE_REVIEW_POST_PREFIX = "/api/v1/move-review/"
_OWNER_EXPORT_POST_PATH = "/api/v1/owner-reconciliation/export"


# ---------------------------------------------------------------------------
# Strict typed request models for opt-in Move Review mutations
# ---------------------------------------------------------------------------


class ReviewActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_ids: List[str] = Field(..., min_length=1, max_length=5000)
    action: str = Field(..., pattern="^(approve|reject|defer|reopen|undo|clear_approval)$")
    rejection_category: str = Field(default="", max_length=32)
    reason: str = Field(default="", max_length=500)
    suggested_parent: str = Field(default="", max_length=64)
    suggested_subgenre: str = Field(default="", max_length=64)


class CorrectionPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(..., min_length=1, max_length=128)
    parent_genre: str = Field(default="", max_length=64)
    subgenre: str = Field(default="", max_length=64)
    allow_overwrite_locked: bool = False


class CorrectionApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_hash: str = Field(..., min_length=16, max_length=128)
    confirm_apply: bool = False


class ExecutionPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_ids: List[str] = Field(..., min_length=1, max_length=5000)
    batch_size: int = Field(default=25, ge=1, le=25)
    enforce_licensing: Optional[bool] = None
    field_level: bool = True


class ExecutionStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_sha256: str = Field(..., min_length=16, max_length=128)
    approve_file_ids: List[str] = Field(default_factory=list, max_length=5000)
    approve_folder_keys: List[str] = Field(default_factory=list, max_length=500)
    batch_size: int = Field(default=25, ge=1, le=25)
    confirm_execute: bool = False
    idempotency_key: str = Field(default="", max_length=128)
    run_async: bool = False


class ExportCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(default="review_report", pattern="^(review_report|review_labels|approved_queue|rejected_list)$")
    fmt: str = Field(default="json", pattern="^(json|csv)$")


def _host_is_local(raw_host: str) -> bool:
    host = (raw_host or "").strip().lower()
    if not host:
        return False
    hostname = host.split(":", 1)[0]
    return hostname in _ALLOWED_HOSTS


def _origin_is_local(raw_origin: str) -> bool:
    orig = (raw_origin or "").strip().lower()
    if not orig:
        return True
    for pref in _ALLOWED_ORIGIN_PREFIXES:
        if orig == pref or orig.startswith(pref + ":"):
            return True
    return False


def create_app(
    *,
    db_path: pathlib.Path | str,
    config_dir: Optional[pathlib.Path | str] = None,
    export_dir: Optional[pathlib.Path | str] = None,
    report_dir: Optional[pathlib.Path | str] = None,
    review_state_path: Optional[pathlib.Path | str] = None,
    plan_path: Optional[pathlib.Path | str] = None,
    demo_mode: bool = False,
    require_session_cookie: bool = False,
    allow_review_writes: bool = False,
    allow_live_moves: bool = False,
    enforce_licensing: bool = False,
    drive_factory: Optional[Callable[[Config], Any]] = None,
    sheets_factory: Optional[Callable[[Config], Any]] = None,
) -> FastAPI:
    """Create the hardened localhost FastAPI application bound to an explicit SQLite DB.

    Strictly read-only by default (``allow_review_writes=False``, ``allow_live_moves=False``).
    """
    adapter = ReadOnlyEngineAdapter(
        db_path=db_path,
        config_dir=config_dir,
        export_dir=export_dir,
        report_dir=report_dir,
        demo_mode=demo_mode,
    )
    writes_enabled = bool(allow_review_writes or allow_live_moves)
    move_review = MoveReviewService(
        adapter=adapter,
        db_path=db_path,
        config_dir=config_dir,
        export_dir=export_dir,
        review_state_path=review_state_path,
        plan_path=plan_path,
        allow_review_writes=writes_enabled,
        allow_live_moves=bool(allow_live_moves),
        demo_mode=demo_mode,
        drive_factory=drive_factory,
        sheets_factory=sheets_factory,
        enforce_licensing_default=bool(enforce_licensing),
    )
    session_token = secrets.token_urlsafe(24)
    csrf_token = secrets.token_urlsafe(24)

    app = FastAPI(
        title=f"{APP_NAME} ({API_VERSION})",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.adapter = adapter
    app.state.move_review = move_review
    app.state.session_token = session_token
    app.state.csrf_token = csrf_token
    app.state.client_disconnects = 0

    def _has_valid_session(request: Request) -> bool:
        cookie_val = request.cookies.get("mv_local_session", "")
        hdr_val = request.headers.get("x-musicvault-session", "")
        return bool(
            (cookie_val and secrets.compare_digest(cookie_val, session_token))
            or (hdr_val and secrets.compare_digest(hdr_val, session_token))
        )

    @app.middleware("http")
    async def security_guard_middleware(request: Request, call_next: Any) -> Response:
        method = request.method.upper()
        path = request.url.path

        # 1. Method guard: strictly GET/HEAD in read-only mode; POST only on allowlisted
        #    /api/v1/move-review/* routes when write-capable mode is explicitly opted in.
        is_allowed_post = bool(
            writes_enabled
            and method == "POST"
            and (path.startswith(_MOVE_REVIEW_POST_PREFIX) or path == _OWNER_EXPORT_POST_PATH)
        )
        if method not in _READ_ONLY_METHODS and not is_allowed_post:
            detail = (
                "MusicVault Local is strictly read-only (GET/HEAD only)."
                if not writes_enabled
                else "Only explicitly opted-in /api/v1/move-review/* POST routes allow mutations."
            )
            return JSONResponse(
                status_code=405,
                content={"error": "method_not_allowed", "detail": detail},
            )

        # 2. Validate Host header (DNS rebinding & hostile host protection)
        host_hdr = request.headers.get("host", "")
        if not _host_is_local(host_hdr):
            return JSONResponse(
                status_code=403,
                content={"error": "forbidden_host", "detail": "Non-local Host header rejected."},
            )

        # 3. Validate Origin and Sec-Fetch-Site headers (no permissive CORS)
        origin_hdr = request.headers.get("origin", "")
        if origin_hdr and not _origin_is_local(origin_hdr):
            return JSONResponse(
                status_code=403,
                content={"error": "forbidden_origin", "detail": "Cross-origin browser request rejected."},
            )
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return JSONResponse(
                status_code=403,
                content={"error": "forbidden_fetch_site", "detail": "Cross-site browser request rejected."},
            )

        # 4. Session + CSRF guard:
        #    - Always enforced on ALL mutating POST requests (even if require_session_cookie=False).
        #    - Enforced on /api/* GET requests when require_session_cookie=True.
        if method == "POST":
            if not _has_valid_session(request):
                return JSONResponse(
                    status_code=401,
                    content={"error": "session_required", "detail": "Authenticated local session required for mutations."},
                )
            csrf_hdr = request.headers.get("x-musicvault-csrf", "")
            if not csrf_hdr or not secrets.compare_digest(csrf_hdr, csrf_token):
                return JSONResponse(
                    status_code=403,
                    content={"error": "csrf_required", "detail": "Valid X-MusicVault-CSRF token required."},
                )
        elif require_session_cookie and path.startswith("/api/"):
            if not _has_valid_session(request):
                return JSONResponse(
                    status_code=401,
                    content={"error": "session_required", "detail": "Open the local app root first to establish a session."},
                )

        try:
            response: Response = await call_next(request)
        except _CLIENT_GONE_EXCEPTIONS:
            app.state.client_disconnects += 1
            return JSONResponse(
                status_code=499,
                content={"error": "client_disconnected", "detail": "Request was cancelled by the client."},
            )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; font-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    def _safe_api_call(fn: Any, *, map_runtime_errors: bool = False) -> Any:
        try:
            return fn()
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"error": "write_mode_disabled", "message": str(exc)}) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail={"error": "database_missing", "message": str(exc)}) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_or_unsupported", "message": str(exc)}) from exc
        except RuntimeError as exc:
            if not map_runtime_errors:
                raise
            msg = str(exc)
            code = 409 if ("lock" in msg.lower() or "concurrent" in msg.lower() or "duplicate" in msg.lower()) else 400
            raise HTTPException(status_code=code, detail={"error": "operation_refused", "message": msg}) from exc
        except sqlite3.OperationalError as exc:
            raise HTTPException(status_code=503, detail={"error": "database_busy_or_unreadable", "message": str(exc)}) from exc

    # --- Static PWA Shell (strict allowlist; never serves arbitrary files, .env, token.json, or DB!) ---
    @app.get("/")
    def serve_index() -> Response:
        idx = STATIC_DIR / "index.html"
        if not idx.exists():
            raise HTTPException(status_code=404, detail="Frontend assets missing")
        resp = FileResponse(idx, media_type="text/html; charset=utf-8")
        resp.set_cookie(
            key="mv_local_session",
            value=session_token,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return resp

    @app.get("/static/{asset_path:path}")
    def serve_static(asset_path: str) -> Response:
        clean = asset_path.lstrip("/")
        if clean not in ALLOWED_STATIC_FILES or ".." in clean or "\\" in clean:
            raise HTTPException(status_code=404, detail="Asset not found")
        target = (STATIC_DIR / clean).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")
        mime, cache_ctl = ALLOWED_STATIC_FILES[clean]
        resp = FileResponse(target, media_type=mime)
        resp.headers["Cache-Control"] = cache_ctl
        return resp

    @app.get("/sw.js")
    def serve_sw() -> Response:
        return serve_static("sw.js")

    @app.get("/manifest.webmanifest")
    def serve_manifest() -> Response:
        return serve_static("manifest.webmanifest")

    # --- Versioned Read-Only JSON API (/api/v1/*) ---
    @app.get("/api/v1/health")
    def api_health(request: Request) -> Dict[str, Any]:
        health = adapter.get_health()
        health["shell_api_contract"] = "v1"
        health["app_build"] = APP_VERSION
        health["read_only"] = not writes_enabled
        health["review_writes_enabled"] = writes_enabled
        health["live_moves_enabled"] = bool(allow_live_moves)
        # CSRF token is exposed ONLY when write mode is enabled AND the caller has a valid session
        # (or when session cookie is not required in test client), never in URLs or cookies.
        if writes_enabled and (_has_valid_session(request) or not require_session_cookie):
            health["csrf_token"] = csrf_token
        return health

    @app.get("/api/v1/snapshot")
    def api_snapshot() -> Dict[str, Any]:
        return {
            "app_version": APP_VERSION,
            "generation": adapter.generation_token(),
            **adapter.snapshot_stats(),
        }

    @app.get("/api/v1/overview")
    def api_overview(
        scope: str = Query(default="all", pattern="^(all|source|vault|destination)$"),
        refresh: bool = Query(default=False),
    ) -> Dict[str, Any]:
        return _safe_api_call(lambda: adapter.get_overview(scope=scope, refresh=refresh))

    @app.get("/api/v1/coverage")
    def api_coverage(
        scope: str = Query(default="all", pattern="^(all|source|vault|destination)$"),
        refresh: bool = Query(default=False),
    ) -> Dict[str, Any]:
        return _safe_api_call(lambda: adapter.get_coverage(scope=scope, refresh=refresh))

    @app.get("/api/v1/tracks")
    def api_tracks(
        q: str = Query(default="", max_length=120),
        membership: str = Query(default="", max_length=32),
        scope: str = Query(default="", pattern="^(|all|source|vault)$"),
        genre: str = Query(default="", max_length=64),
        subgenre: str = Query(default="", max_length=64),
        field_state: str = Query(default="", max_length=32),
        confidence: str = Query(default="", max_length=16),
        routing_ready: Optional[bool] = Query(default=None),
        hold_reason: str = Query(default="", max_length=64),
        discrepancy: bool = Query(default=False),
        reconciliation_status: str = Query(default="", max_length=64),
        bpm_min: Optional[int] = Query(default=None, ge=0, le=400),
        bpm_max: Optional[int] = Query(default=None, ge=0, le=400),
        key: str = Query(default="", max_length=8),
        missing: str = Query(default="", max_length=64),
        conflicts: bool = Query(default=False),
        identity_caveats: bool = Query(default=False),
        placement: str = Query(default="", max_length=64),
        sort: str = Query(default="name", max_length=32),
        order: str = Query(default="asc", pattern="^(asc|desc)$"),
        page: int = Query(default=1, ge=1, le=10000),
        page_size: int = Query(default=25, ge=1, le=100),
    ) -> Dict[str, Any]:
        missing_fields = [m for m in missing.split(",") if m.strip() in ("genre", "subgenre", "bpm", "key")]
        return _safe_api_call(
            lambda: adapter.list_tracks(
                q=q,
                membership=membership,
                scope=scope,
                genre=genre,
                subgenre=subgenre,
                field_state=field_state,
                confidence=confidence,
                routing_ready=routing_ready,
                hold_reason=hold_reason,
                discrepancy_only=discrepancy,
                reconciliation_status=reconciliation_status,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
                key=key,
                missing_fields=missing_fields,
                conflicts_only=conflicts,
                identity_caveats_only=identity_caveats,
                placement=placement,
                sort=sort,
                order=order,
                page=page,
                page_size=page_size,
            )
        )

    @app.get("/api/v1/tracks/{stable_id}")
    def api_track_detail(stable_id: str) -> Dict[str, Any]:
        res = _safe_api_call(lambda: adapter.get_track_detail(stable_id))
        if res is None:
            raise HTTPException(status_code=404, detail={"error": "track_not_found", "file_id": stable_id})
        return res

    @app.get("/api/v1/reconciliation")
    def api_reconciliation(
        bucket: str = Query(default="", max_length=64),
        field: str = Query(default="", max_length=32),
        confidence: str = Query(default="", max_length=16),
        page: int = Query(default=1, ge=1, le=10000),
        page_size: int = Query(default=25, ge=1, le=100),
    ) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: adapter.get_reconciliation(
                bucket=bucket, field=field, confidence=confidence, page=page, page_size=page_size
            )
        )

    @app.get("/api/v1/organisation")
    def api_organisation(
        scope: str = Query(default="all", pattern="^(all|source|vault|destination)$"),
        state: str = Query(default="", max_length=64),
        page: int = Query(default=1, ge=1, le=10000),
        page_size: int = Query(default=25, ge=1, le=100),
    ) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: adapter.get_organisation(scope=scope, state=state, page=page, page_size=page_size)
        )

    @app.get("/api/v1/progress-history")
    def api_progress_history() -> Dict[str, Any]:
        return _safe_api_call(adapter.get_progress_history)

    @app.get("/api/v1/reconciliation/{stable_id}")
    def api_reconciliation_detail(stable_id: str) -> Dict[str, Any]:
        res = _safe_api_call(lambda: adapter.get_reconciliation_track(stable_id))
        if res is None:
            raise HTTPException(status_code=404, detail={"error": "track_not_found", "file_id": stable_id})
        return res

    @app.get("/api/v1/routing")
    def api_routing() -> Dict[str, Any]:
        return _safe_api_call(adapter.get_routing)

    @app.get("/api/v1/sheet-status")
    def api_sheet_status() -> Dict[str, Any]:
        return _safe_api_call(adapter.get_sheet_status)

    @app.get("/api/v1/history")
    def api_history() -> Dict[str, Any]:
        return _safe_api_call(adapter.get_history)

    @app.get("/api/v1/activity")
    def api_activity() -> Dict[str, Any]:
        return _safe_api_call(adapter.get_activity)

    @app.get("/api/v1/glossary")
    def api_glossary() -> Dict[str, Any]:
        return adapter.get_glossary()

    # --- Move Review & Guarded Batch Execution API (/api/v1/move-review/*) ---
    @app.get("/api/v1/move-review/candidates")
    def api_move_review_candidates(
        q: str = Query(default="", max_length=120),
        status: str = Query(default="", max_length=160),
        engine_bucket: str = Query(default="", max_length=120),
        proposed_genre: str = Query(default="", max_length=64),
        current_genre: str = Query(default="", max_length=64),
        route_scope: str = Query(default="", max_length=32),
        confidence: str = Query(default="", max_length=16),
        provider: str = Query(default="", max_length=64),
        missing_folder: str = Query(default="", pattern="^(|only|exclude|all)$"),
        destination: str = Query(default="", max_length=128),
        sort: str = Query(default="destination", max_length=32),
        order: str = Query(default="asc", pattern="^(asc|desc)$"),
        page: int = Query(default=1, ge=1, le=10000),
        page_size: int = Query(default=25, ge=1, le=MAX_REVIEW_PAGE_SIZE),
        refresh_live: bool = Query(default=False),
        include_matching_ids: bool = Query(default=False),
    ) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: move_review.list_candidates(
                q=q,
                status=status,
                engine_bucket=engine_bucket,
                proposed_genre=proposed_genre,
                current_genre=current_genre,
                route_scope=route_scope,
                confidence=confidence,
                provider=provider,
                missing_folder=missing_folder,
                destination=destination,
                sort=sort,
                order=order,
                page=page,
                page_size=page_size,
                refresh_live=refresh_live,
                include_matching_ids=include_matching_ids,
            )
        )

    @app.get("/api/v1/move-review/capabilities")
    def api_move_review_capabilities() -> Dict[str, Any]:
        return _safe_api_call(move_review.capabilities)

    @app.get("/api/v1/move-review/execution/history")
    def api_move_review_execution_history() -> Dict[str, Any]:
        return _safe_api_call(move_review.list_execution_history)

    @app.get("/api/v1/move-review/execution/{job_id}")
    def api_move_review_execution_job(job_id: str) -> Dict[str, Any]:
        res = _safe_api_call(lambda: move_review.get_execution_job(job_id))
        if res is None:
            raise HTTPException(status_code=404, detail={"error": "job_not_found", "job_id": job_id})
        return res

    @app.get("/api/v1/move-review/execution/{manifest_id}/rollback-preview")
    def api_move_review_rollback_preview(manifest_id: str) -> Dict[str, Any]:
        return _safe_api_call(lambda: move_review.get_rollback_preview(manifest_id), map_runtime_errors=True)

    @app.get("/api/v1/move-review/exports")
    def api_move_review_exports_list() -> Dict[str, Any]:
        return _safe_api_call(move_review.list_exports)

    @app.get("/api/v1/move-review/exports/{filename}")
    def api_move_review_export_download(filename: str) -> Response:
        try:
            target = move_review.resolve_export_file(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_filename", "message": str(exc)}) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"error": "export_not_found", "message": str(exc)}) from exc
        mime = "text/csv; charset=utf-8" if target.suffix == ".csv" else "application/json; charset=utf-8"
        resp = FileResponse(target, media_type=mime, filename=target.name)
        resp.headers["Content-Disposition"] = f'attachment; filename="{target.name}"'
        return resp

    # --- Opt-In State-Changing Move Review Endpoints (405 in default read-only mode) ---
    @app.post("/api/v1/move-review/actions")
    def api_move_review_actions(body: ReviewActionRequest) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: move_review.apply_review_action(
                file_ids=body.file_ids,
                action=body.action,
                rejection_category=body.rejection_category,
                reason=body.reason,
                suggested_parent=body.suggested_parent,
                suggested_subgenre=body.suggested_subgenre,
            )
        )

    @app.post("/api/v1/move-review/refresh-live")
    def api_move_review_refresh_live() -> Dict[str, Any]:
        return _safe_api_call(move_review.refresh_live_plan)

    @app.post("/api/v1/move-review/corrections/preview")
    def api_move_review_correction_preview(body: CorrectionPreviewRequest) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: move_review.preview_correction(
                file_id=body.file_id,
                parent_genre=body.parent_genre,
                subgenre=body.subgenre,
                allow_overwrite_locked=body.allow_overwrite_locked,
            )
        )

    @app.post("/api/v1/move-review/corrections/apply")
    def api_move_review_correction_apply(body: CorrectionApplyRequest) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: move_review.apply_correction(
                preview_hash=body.preview_hash,
                confirm_apply=body.confirm_apply,
            )
        )

    @app.post("/api/v1/move-review/execution/plan")
    def api_move_review_execution_plan(body: ExecutionPlanRequest) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: move_review.build_execution_plan(
                file_ids=body.file_ids,
                batch_size=body.batch_size,
                enforce_licensing=body.enforce_licensing,
                field_level=body.field_level,
            ),
            map_runtime_errors=True,
        )

    @app.post("/api/v1/move-review/execution/start")
    def api_move_review_execution_start(body: ExecutionStartRequest) -> Dict[str, Any]:
        return _safe_api_call(
            lambda: move_review.start_execution(
                plan_sha256=body.plan_sha256,
                approve_file_ids=body.approve_file_ids,
                approve_folder_keys=body.approve_folder_keys,
                batch_size=body.batch_size,
                confirm_execute=body.confirm_execute,
                idempotency_key=body.idempotency_key,
                run_async=body.run_async,
            ),
            map_runtime_errors=True,
        )

    @app.post("/api/v1/move-review/execution/{job_id}/cancel")
    def api_move_review_execution_cancel(job_id: str) -> Dict[str, Any]:
        return _safe_api_call(lambda: move_review.cancel_execution(job_id), map_runtime_errors=True)

    @app.post("/api/v1/move-review/execution/{manifest_id}/reconcile")
    def api_move_review_execution_reconcile(manifest_id: str) -> Dict[str, Any]:
        return _safe_api_call(lambda: move_review.reconcile_execution(manifest_id), map_runtime_errors=True)

    @app.post("/api/v1/move-review/exports")
    def api_move_review_exports_create(body: ExportCreateRequest) -> Dict[str, Any]:
        return _safe_api_call(lambda: move_review.create_export(kind=body.kind, fmt=body.fmt))

    @app.get("/api/v1/owner-reconciliation")
    def api_owner_reconciliation_preview() -> Dict[str, Any]:
        """Read-only parity preview of the single owner reconciliation flow (no exports/writes)."""
        return _safe_api_call(move_review.owner_reconciliation_preview)

    @app.post("/api/v1/owner-reconciliation/export")
    def api_owner_reconciliation_export() -> Dict[str, Any]:
        """Explicit separate gate: create verified owner export bundle via central Download utility."""
        return _safe_api_call(move_review.create_owner_reconciliation_export, map_runtime_errors=True)

    return app


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="musicvault-local",
        description=(
            f"{APP_NAME} v{APP_VERSION} — Mobile-first local web interface bound strictly to 127.0.0.1. "
            "Strictly read-only by default; opt in explicitly for Move Review persistence or guarded live moves."
        ),
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument("--db", type=str, required=True, help="Explicit path to existing SQLite DB (never created)")
    parser.add_argument("--config-dir", type=str, default="", help="Optional config directory for policy, review ledger & live_progress")
    parser.add_argument("--export-dir", type=str, default="", help="Optional export directory for versioned manifests/journals/reports")
    parser.add_argument(
        "--report-dir",
        type=str,
        default="",
        help="Optional directory of dated benchmark JSON reports for the read-only Progress History view",
    )
    parser.add_argument(
        "--plan",
        type=str,
        default="",
        help="Optional path to an exported canonical master/batch parent plan JSON for Move Review",
    )
    parser.add_argument(
        "--review-state",
        type=str,
        default="",
        help="Optional explicit path to the canonical move_review_state.json ledger",
    )
    parser.add_argument("--host", type=str, default=DEFAULT_HOST, help="Bind host (must be 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8765)")
    parser.add_argument("--demo-mode", action="store_true", help="Label UI explicitly as synthetic demo/fixture data")
    parser.add_argument(
        "--enable-review-writes",
        action="store_true",
        help="Opt in to server-side Move Review approvals, persistent rejections, manual corrections, and exports (NO live Drive moves)",
    )
    parser.add_argument(
        "--enable-live-moves",
        action="store_true",
        help="Opt in to guarded live Drive batch execution (implies --enable-review-writes; explicit confirmation still required per run)",
    )
    parser.add_argument(
        "--enforce-licensing",
        action="store_true",
        help="Enforce provider licensing clearance in Move Review execution preflight",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_cli_parser().parse_args(argv)
    if args.host.strip() != "127.0.0.1":
        sys.stderr.write("[x] Refused: MusicVault Local binds strictly to 127.0.0.1 only (no LAN/public binding).\n")
        return 2
    db_p = pathlib.Path(args.db).expanduser()
    if not db_p.exists() or not db_p.is_file():
        sys.stderr.write(f"[x] Refused: SQLite database not found (never creates a DB): {db_p}\n")
        return 2

    import uvicorn

    app = create_app(
        db_path=db_p,
        config_dir=pathlib.Path(args.config_dir).expanduser() if args.config_dir else None,
        export_dir=pathlib.Path(args.export_dir).expanduser() if args.export_dir else None,
        report_dir=pathlib.Path(args.report_dir).expanduser() if args.report_dir else None,
        review_state_path=pathlib.Path(args.review_state).expanduser() if args.review_state else None,
        plan_path=pathlib.Path(args.plan).expanduser() if args.plan else None,
        demo_mode=bool(args.demo_mode),
        require_session_cookie=True,
        allow_review_writes=bool(args.enable_review_writes or args.enable_live_moves),
        allow_live_moves=bool(args.enable_live_moves),
        enforce_licensing=bool(args.enforce_licensing),
    )
    mode_label = (
        "guarded live moves enabled"
        if args.enable_live_moves
        else ("review writes enabled, NO live moves" if args.enable_review_writes else "read-only")
    )
    print(f"Starting {APP_NAME} v{APP_VERSION} ({mode_label}) at http://127.0.0.1:{args.port}/")
    print("Press Ctrl+C to stop cleanly.")
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(args.port),
        log_level="warning",
        timeout_graceful_shutdown=5,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
