"""Hardened localhost-only FastAPI server & CLI launcher for MusicVault Local v0.1.1 Alpha.

Security & read-only guarantees:
- Binds strictly to ``127.0.0.1`` only (refuses non-loopback hosts).
- Validates ``Host`` and ``Origin`` headers on every request; rejects hostile/non-local origins (403).
- Rejects ALL mutating HTTP methods (POST/PUT/PATCH/DELETE -> 405).
- Strict CSP (``default-src 'self'``, no CDN, no inline scripts), ``X-Content-Type-Options: nosniff``,
  ``X-Frame-Options: DENY``, ``Referrer-Policy: no-referrer``, and ``Cache-Control: no-store`` on ``/api/*``.
- Local random session token bound via SameSite=Strict HttpOnly cookie (never in URL logs).
- Never serves ``.env``, ``token.json``, SQLite files, or arbitrary filesystem paths.
- Zero provider calls, zero cloud writes, zero job launches, zero DB mutations.
"""
from __future__ import annotations

import argparse
import pathlib
import secrets
import sqlite3
import sys
from typing import Any, Dict, Optional

import anyio
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from . import API_VERSION, APP_NAME, APP_VERSION, DEFAULT_HOST, DEFAULT_PORT
from .adapter import ReadOnlyEngineAdapter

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
_ALLOWED_METHODS = {"GET", "HEAD"}


def _host_is_local(raw_host: str) -> bool:
    host = (raw_host or "").strip().lower()
    if not host:
        return False
    # Strip optional :port (IPv4/hostname)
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
    demo_mode: bool = False,
    require_session_cookie: bool = False,
) -> FastAPI:
    """Create the hardened read-only FastAPI application bound to an explicit SQLite DB."""
    adapter = ReadOnlyEngineAdapter(
        db_path=db_path,
        config_dir=config_dir,
        export_dir=export_dir,
        report_dir=report_dir,
        demo_mode=demo_mode,
    )
    session_token = secrets.token_urlsafe(24)

    app = FastAPI(
        title=f"{APP_NAME} ({API_VERSION})",
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.adapter = adapter
    app.state.session_token = session_token
    app.state.client_disconnects = 0

    @app.middleware("http")
    async def security_guard_middleware(request: Request, call_next: Any) -> Response:
        # 1. Reject ALL mutating HTTP methods
        if request.method.upper() not in _ALLOWED_METHODS:
            return JSONResponse(
                status_code=405,
                content={"error": "method_not_allowed", "detail": "MusicVault Local v0.1.1 is strictly read-only (GET/HEAD only)."},
            )

        # 2. Validate Host header (DNS rebinding & hostile host protection)
        host_hdr = request.headers.get("host", "")
        if not _host_is_local(host_hdr):
            return JSONResponse(
                status_code=403,
                content={"error": "forbidden_host", "detail": "Non-local Host header rejected."},
            )

        # 3. Validate Origin header when present (no permissive CORS)
        origin_hdr = request.headers.get("origin", "")
        if origin_hdr and not _origin_is_local(origin_hdr):
            return JSONResponse(
                status_code=403,
                content={"error": "forbidden_origin", "detail": "Cross-origin browser request rejected."},
            )

        # 4. Optional SameSite=Strict session check on /api/*
        if require_session_cookie and request.url.path.startswith("/api/"):
            cookie_val = request.cookies.get("mv_local_session", "")
            hdr_val = request.headers.get("x-musicvault-session", "")
            if not (secrets.compare_digest(cookie_val, session_token) or secrets.compare_digest(hdr_val, session_token)):
                return JSONResponse(
                    status_code=401,
                    content={"error": "session_required", "detail": "Open the local app root first to establish a session."},
                )

        try:
            response: Response = await call_next(request)
        except _CLIENT_GONE_EXCEPTIONS:
            # A cancelled/disconnected client is normal on mobile; never a 500 traceback.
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
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    def _safe_api_call(fn: Any) -> Any:
        try:
            return fn()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail={"error": "database_missing", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"error": "invalid_or_unsupported", "message": str(exc)}) from exc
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
    def api_health() -> Dict[str, Any]:
        # Deliberately cheap and independent of the shared snapshot build.
        health = adapter.get_health()
        # The shell uses this pair to refuse to run against an incompatible server build.
        health["shell_api_contract"] = "v1"
        health["app_build"] = APP_VERSION
        return health

    @app.get("/api/v1/snapshot")
    def api_snapshot() -> Dict[str, Any]:
        """Cache/as-of diagnostics only; never triggers a library build."""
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

    return app


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="musicvault-local",
        description=(
            f"{APP_NAME} v{APP_VERSION} — Read-only mobile-first local web interface bound strictly to 127.0.0.1. "
            "Opens an existing SQLite database in read-only mode (never creates or mutates DB, Sheets, or Drive)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument("--db", type=str, required=True, help="Explicit path to existing SQLite DB (read-only; never created)")
    parser.add_argument("--config-dir", type=str, default="", help="Optional config directory for read-only policy & live_progress")
    parser.add_argument("--export-dir", type=str, default="", help="Optional export directory for read-only manifest status")
    parser.add_argument(
        "--report-dir",
        type=str,
        default="",
        help="Optional directory of dated benchmark JSON reports for the read-only Progress History view",
    )
    parser.add_argument("--host", type=str, default=DEFAULT_HOST, help="Bind host (must be 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default: 8765)")
    parser.add_argument("--demo-mode", action="store_true", help="Label UI explicitly as synthetic demo/fixture data")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_cli_parser().parse_args(argv)
    if args.host.strip() != "127.0.0.1":
        sys.stderr.write("[x] Refused: MusicVault Local v0.1.1 binds strictly to 127.0.0.1 only (no LAN/public binding).\n")
        return 2
    db_p = pathlib.Path(args.db).expanduser()
    if not db_p.exists() or not db_p.is_file():
        sys.stderr.write(f"[x] Refused: SQLite database not found (read-only app never creates a DB): {db_p}\n")
        return 2

    import uvicorn

    app = create_app(
        db_path=db_p,
        config_dir=pathlib.Path(args.config_dir).expanduser() if args.config_dir else None,
        export_dir=pathlib.Path(args.export_dir).expanduser() if args.export_dir else None,
        report_dir=pathlib.Path(args.report_dir).expanduser() if args.report_dir else None,
        demo_mode=bool(args.demo_mode),
        require_session_cookie=True,
    )
    print(f"Starting {APP_NAME} v{APP_VERSION} (read-only) at http://127.0.0.1:{args.port}/")
    print("Press Ctrl+C to stop cleanly.")
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(args.port),
        log_level="warning",
        # Bounded shutdown: a slow library build can never hold the process open indefinitely.
        timeout_graceful_shutdown=5,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
