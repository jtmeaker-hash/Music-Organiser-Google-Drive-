"""Measure MusicVault Local read-only API latency against an isolated synthetic snapshot.

Runs a real Uvicorn server on 127.0.0.1 and uses real authenticated HTTP requests (cookie from
``GET /``). Reports cold, warm, concurrent and "health during cold build" timings, plus counted
canonical builds and SQLite SELECT statements per cold dashboard load.

The owner's production database is never opened: pass an isolated benchmark snapshot created by
``tools/make_bench_db.py``.

Usage:
    python tools/bench_http.py --db /tmp/mv_bench/musicvault_bench.db --label candidate \
        --out docs/benchmark_local_app_v0_1_1.json --repeats 3
"""
from __future__ import annotations

import argparse
import json
import pathlib
import socket
import sqlite3
import statistics
import threading
import time
from typing import Any, Dict, List

import httpx
import uvicorn

from musicvault.local_app import APP_VERSION
from musicvault.local_app import adapter as adapter_mod
from musicvault.local_app.server import create_app

ENDPOINTS = [
    ("overview", "/api/v1/overview?scope=all"),
    ("coverage", "/api/v1/coverage?scope=all"),
    ("tracks", "/api/v1/tracks?page_size=25"),
    ("reconciliation", "/api/v1/reconciliation?page_size=40"),
    ("routing", "/api/v1/routing"),
    # v0.2.0 views: measured with the same shared snapshot, never a rebuild per route.
    ("organisation", "/api/v1/organisation?page_size=25"),
    ("activity", "/api/v1/activity"),
]

COUNTED: Dict[str, int] = {"builds": 0, "completion_reports": 0, "selects": 0}


def _install_counters() -> Any:
    """Count canonical state builds and SELECT statements without changing any behaviour."""
    original_state = adapter_mod.ReadOnlyEngineAdapter._load_canonical_state
    original_completion = adapter_mod.build_completion_report
    original_connect = sqlite3.connect

    def counted_state(self: Any, scope: str = "all") -> Any:
        COUNTED["builds"] += 1
        return original_state(self, scope=scope)

    def counted_completion(*args: Any, **kwargs: Any) -> Any:
        COUNTED["completion_reports"] += 1
        return original_completion(*args, **kwargs)

    def counted_connect(*args: Any, **kwargs: Any) -> Any:
        conn = original_connect(*args, **kwargs)
        try:
            conn.set_trace_callback(_count_sql)
        except Exception:  # noqa: BLE001
            pass
        return conn

    adapter_mod.ReadOnlyEngineAdapter._load_canonical_state = counted_state
    adapter_mod.build_completion_report = counted_completion
    sqlite3.connect = counted_connect
    return (original_state, original_completion, original_connect)


def _count_sql(statement: str) -> None:
    if statement.lstrip().upper().startswith("SELECT"):
        COUNTED["selects"] += 1


REPORT_DIR: pathlib.Path | None = None


class Server:
    def __init__(self, db: pathlib.Path, port: int = 0) -> None:
        self.app = create_app(
            db_path=db,
            config_dir=db.parent / "cfg",
            report_dir=REPORT_DIR,
            require_session_cookie=True,
        )
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
            self.port = s.getsockname()[1]
        self.thread: threading.Thread | None = None
        self.server: uvicorn.Server | None = None

    def __enter__(self) -> "Server":
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="error", access_log=False
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 20.0
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("uvicorn did not start")

    def __exit__(self, *exc: Any) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=10.0)


def _client(port: int) -> httpx.Client:
    c = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120.0)
    root = c.get("/")
    assert root.status_code == 200, root.status_code
    return c


def _timed(client: httpx.Client, path: str) -> Dict[str, Any]:
    t0 = time.perf_counter()
    r = client.get(path)
    elapsed = time.perf_counter() - t0
    return {"status": r.status_code, "seconds": round(elapsed, 3), "bytes": len(r.content)}


def _rss_mb() -> float:
    try:
        import resource

        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    except Exception:  # noqa: BLE001
        return 0.0


def cold_run(db: pathlib.Path, lite: bool = False) -> Dict[str, Any]:
    """Fresh app instance: first dashboard load exactly as the browser does it (overview + coverage)."""
    out: Dict[str, Any] = {}
    COUNTED.update({"builds": 0, "completion_reports": 0, "selects": 0})
    with Server(db) as server:
        client = _client(server.port)
        t0 = time.perf_counter()
        ov = client.get("/api/v1/overview?scope=all")
        out["overview_seconds"] = round(time.perf_counter() - t0, 3)
        cov = client.get("/api/v1/coverage?scope=all")
        out["dashboard_cold_seconds"] = round(time.perf_counter() - t0, 3)
        out["overview_status"] = ov.status_code
        out["coverage_status"] = cov.status_code
        out["overview_bytes"] = len(ov.content)
        out["coverage_bytes"] = len(cov.content)
        out["builds_dashboard"] = COUNTED["builds"]
        out["completion_reports_dashboard"] = COUNTED["completion_reports"]
        out["selects_dashboard"] = COUNTED["selects"]
        out["rss_after_build_mb"] = _rss_mb()
        for name, path in (ENDPOINTS[:1] if lite else ENDPOINTS):
            r = _timed(client, path)
            out[f"{name}_warm_after_cold"] = r["seconds"]
            out[f"{name}_bytes"] = r["bytes"]
        out["total_unique_track_ids"] = ov.json().get("union_membership", {}).get("total_unique_track_ids")
    return out


def cold_single(db: pathlib.Path, path: str, label: str) -> Dict[str, Any]:
    COUNTED.update({"builds": 0, "completion_reports": 0, "selects": 0})
    with Server(db) as server:
        client = _client(server.port)
        r = _timed(client, path)
        r["builds"] = COUNTED["builds"]
        r["completion_reports"] = COUNTED["completion_reports"]
        r["selects"] = COUNTED["selects"]
        return {label: r}


def warm_and_concurrent(db: pathlib.Path, repeats: int, lite: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {"warm": {}, "concurrent": {}, "health_during_cold": {}}
    with Server(db) as server:
        client = _client(server.port)
        client.get("/api/v1/overview?scope=all")  # prime
        selected = ENDPOINTS[:1] if lite else ENDPOINTS
        for name, path in selected + [("track_detail", None)]:
            if path is None:
                continue
            samples = [_timed(client, path)["seconds"] for _ in range(repeats)]
            out["warm"][name] = {
                "median": round(statistics.median(samples), 3),
                "min": min(samples),
                "max": max(samples),
                "status": _timed(client, path)["status"],
            }
        if not lite:
            # Also sample tab-switch style requests: library search and source-scope overview
            samples = [_timed(client, "/api/v1/tracks?q=dragon&page=1&page_size=25")["seconds"] for _ in range(repeats)]
            out["warm"]["search"] = {"median": round(statistics.median(samples), 3), "min": min(samples), "max": max(samples)}
            samples = [_timed(client, "/api/v1/overview?scope=vault")["seconds"] for _ in range(repeats)]
            out["warm"]["overview_vault_scope"] = {
                "median": round(statistics.median(samples), 3), "min": min(samples), "max": max(samples)
            }

        # Concurrent warm: 3 clients hit overview + coverage at the same instant
        def worker(results: List[float]) -> None:
            t0 = time.perf_counter()
            with httpx.Client(base_url=f"http://127.0.0.1:{server.port}", timeout=120.0) as c:
                c.cookies = client.cookies
                c.get("/api/v1/overview?scope=all")
                c.get("/api/v1/coverage?scope=all")
            results.append(time.perf_counter() - t0)

        results: List[float] = []
        clients = 2 if lite else 3
        threads = [threading.Thread(target=worker, args=(results,)) for _ in range(clients)]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        out["concurrent"][f"{clients}x_dashboard_seconds"] = round(time.perf_counter() - t0, 3)
        out["concurrent"]["per_client_max"] = round(max(results), 3)
    return out


def health_during_cold(db: pathlib.Path) -> Dict[str, Any]:
    """Health must stay responsive while the first full build runs."""
    with Server(db) as server:
        client = _client(server.port)
        results: Dict[str, Any] = {}

        def heavy() -> None:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.port}", timeout=120.0) as c:
                c.cookies = client.cookies
                t0 = time.perf_counter()
                c.get("/api/v1/overview?scope=all")
                results["heavy_seconds"] = round(time.perf_counter() - t0, 3)

        t = threading.Thread(target=heavy)
        t.start()
        time.sleep(0.05)
        samples = [_timed(client, "/api/v1/health")["seconds"] for _ in range(3)]
        t.join()
        results["health_seconds"] = samples
        results["health_median"] = round(statistics.median(samples), 3)
        results["health_max"] = max(samples)
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--report-dir", default="", help="Optional dated report directory for Progress History")
    parser.add_argument("--lite", action="store_true", help="Reduced sampling for very slow baselines")
    args = parser.parse_args()
    db = pathlib.Path(args.db).expanduser().resolve()
    global REPORT_DIR
    REPORT_DIR = pathlib.Path(args.report_dir).expanduser().resolve() if args.report_dir else None
    original = _install_counters()
    try:
        report: Dict[str, Any] = {
            "label": args.label,
            "app_version": APP_VERSION,
            "db": db.name,
            "db_bytes": db.stat().st_size,
            "cold": [cold_run(db, lite=args.lite) for _ in range(args.repeats)],
            "warm": warm_and_concurrent(db, args.repeats, lite=args.lite),
            "health_during_cold": health_during_cold(db),
            "cold_single_endpoint": [] if args.lite else [
                cold_single(db, "/api/v1/overview?scope=all", "overview_cold") for _ in range(2)
            ],
            "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    finally:
        (
            adapter_mod.ReadOnlyEngineAdapter._load_canonical_state,
            adapter_mod.build_completion_report,
            sqlite3.connect,
        ) = original
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    cold = report["cold"]
    warm_medians = [
        entry["median"] for entry in report["warm"]["warm"].values() if isinstance(entry.get("median"), (int, float))
    ]
    print(json.dumps({
        "label": args.label,
        "cold_dashboard": [c["dashboard_cold_seconds"] for c in cold],
        "cold_dashboard_median": round(statistics.median(c["dashboard_cold_seconds"] for c in cold), 3),
        "warm_navigation_median": round(statistics.median(warm_medians), 3) if warm_medians else None,
        "rss_after_build_mb": [c.get("rss_after_build_mb") for c in cold],
        "cold_builds_per_dashboard": [c["builds_dashboard"] for c in cold],
        "completion_reports": [c["completion_reports_dashboard"] for c in cold],
        "selects": [c["selects_dashboard"] for c in cold],
        "warm_overview_median": report["warm"]["warm"]["overview"]["median"],
        "warm_coverage_median": report["warm"]["warm"].get("coverage", {}).get("median"),
        "warm_tracks_median": report["warm"]["warm"].get("tracks", {}).get("median"),
        "warm_search_median": report["warm"]["warm"].get("search", {}).get("median"),
        "concurrent_dashboard": report["warm"]["concurrent"],
        "health_during_cold_median": report["health_during_cold"]["health_median"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
