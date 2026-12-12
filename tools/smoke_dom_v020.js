// Read-only DOM smoke test for the MusicVault Local v0.2.0 shell.
//
// Loads the real index.html + app.js in jsdom, serves captured REAL API payloads from a directory,
// and checks that each view renders content instead of staying blank. jsdom has no layout engine:
// this proves data binding and absence of runtime errors, NOT visual correctness or mobile fit.
//
// Usage:
//   npm install jsdom              # in a scratch directory, never in this repo
//   NODE_PATH=/path/to/node_modules node tools/smoke_dom_v020.js --api /tmp/mv_api
//
// The API directory must hold health.json, overview.json, coverage.json, tracks.json,
// track_detail.json, reconciliation.json, organisation.json, progress-history.json, activity.json,
// history.json, routing.json, sheet-status.json and glossary.json, captured from a running server.
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const args = process.argv.slice(2);
const apiArg = args.indexOf("--api");
const API = apiArg >= 0 ? args[apiArg + 1] : "/tmp/mv_bench_v020/api";
const REPO = path.resolve(__dirname, "..");
const STATIC = path.join(REPO, "musicvault/local_app/static");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const errors = [];

function payloadFor(url) {
  const p = new URL(url, "http://127.0.0.1:8872").pathname.replace(/^\/api\/v1\//, "");
  if (p.startsWith("tracks/")) return "track_detail";
  return p.split("/")[0];
}

(async () => {
  const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8872/",
    runScripts: "outside-only",
    pretendToBeVisual: true,
    beforeParse(window) {
      window.Chart = function () { return { destroy() {} }; };
      window.matchMedia = () => ({
        matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {},
      });
      window.fetch = async (input, opts) => {
        if (opts && opts.signal && opts.signal.aborted) {
          throw Object.assign(new Error("aborted"), { name: "AbortError" });
        }
        const file = payloadFor(String(input));
        const full = path.join(API, `${file}.json`);
        if (!fs.existsSync(full)) {
          errors.push(`missing payload for ${input} -> ${file}`);
          return { ok: false, status: 404, json: async () => ({ detail: "not found" }) };
        }
        const body = fs.readFileSync(full, "utf8");
        return { ok: true, status: 200, json: async () => JSON.parse(body) };
      };
      window.addEventListener("error", (e) => errors.push(`window error: ${e.message}`));
    },
  });
  const { window } = dom;
  window.console.error = (...a) => errors.push(`console.error: ${a.join(" ")}`);
  window.console.warn = (...a) => errors.push(`console.warn: ${a.join(" ")}`);
  window.eval(fs.readFileSync(path.join(STATIC, "app.js"), "utf8"));
  window.document.dispatchEvent(new window.Event("DOMContentLoaded", { bubbles: true }));
  await sleep(500);

  const $ = (id) => window.document.getElementById(id);
  const text = (id) => ($(id) ? $(id).textContent.replace(/\s+/g, " ").trim() : "<missing>");
  const click = async (sel) => {
    const el = window.document.querySelector(sel);
    if (!el) { errors.push(`missing selector ${sel}`); return; }
    el.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    await sleep(500);
  };

  const checks = [];
  const check = (name, ok, detail) => checks.push({ name, ok: !!ok, detail: String(detail).slice(0, 160) });

  check("health banner", text("badge-version").includes("0.2.0-alpha.1"), text("badge-version"));
  check("dashboard KPIs", $("dash-kpis").children.length >= 4, `${$("dash-kpis").children.length} cards`);
  check("basis label", text("dash-basis").includes("CURRENT LOCAL DB SNAPSHOT"), text("dash-basis"));
  check("metadata table rows", $("dash-metadata-table").querySelectorAll("tbody tr").length === 4, `${$("dash-metadata-table").querySelectorAll("tbody tr").length} rows`);
  check("placement bars", $("dash-placement").children.length >= 5, `${$("dash-placement").children.length} bars`);
  check("held reason chips", $("dash-held-reasons").children.length >= 1, `${$("dash-held-reasons").children.length} chips`);
  check("research block", text("dash-research").length > 5, text("dash-research"));
  check("dash status", $("dash-status").classList.contains("hidden") || /last good/i.test(text("dash-status")), text("dash-status"));

  await click('[data-view="library"]');
  check("library rows", $("lib-list").children.length > 0, `${$("lib-list").children.length} rows; ${text("lib-count")}`);
  const search = $("lib-search");
  if (search) {
    search.value = "artist";
    search.dispatchEvent(new window.Event("input", { bubbles: true }));
    await sleep(500);
  }

  await click('[data-view="reconciliation"]');
  check("reconciliation rows", $("recon-list").children.length > 0, `${$("recon-list").children.length} rows`);
  check("reconciliation counts", text("recon-counts").length > 5, text("recon-counts"));

  await click('[data-view="organisation"]');
  check("organisation tiles", $("org-tiles").children.length >= 8, `${$("org-tiles").children.length} tiles`);
  check("organisation quantity bars", $("org-quantities").children.length >= 5, `${$("org-quantities").children.length} bars`);
  check("organisation list", $("org-list").children.length > 0, `${$("org-list").children.length} rows`);
  check("organisation state chips", $("org-states").children.length >= 5, `${$("org-states").children.length} chips`);

  await click('[data-view="progress"]');
  check("progress files", $("progress-files").textContent.length > 10, text("progress-files"));
  check("progress series", $("progress-series").children.length >= 1, `${$("progress-series").children.length} series`);
  check("progress empty hidden", $("progress-empty").classList.contains("hidden"), "empty state hidden when data exists");

  await click('[data-view="activity"]');
  check("activity telemetry", text("activity-telemetry").length > 5, text("activity-telemetry"));
  check("activity live card", text("activity-live").length > 10, text("activity-live"));

  await click('[data-view="engine"]');
  check("engine caps", text("engine-health-card").length > 10, text("engine-health-card"));

  await click('[data-view="library"]');
  const firstRow = $("lib-list").children[0];
  if (firstRow) {
    firstRow.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    await sleep(500);
  }
  check("detail modal opens", !$("detail-modal").classList.contains("hidden"), "modal visible");
  check("detail has field content", text("detail-body").length > 80, text("detail-body").slice(0, 120));

  const buttonText = Array.from(window.document.querySelectorAll("button"))
    .map((b) => b.textContent.toLowerCase())
    .join(" | ");
  check("no mutation buttons", !/move|delete|apply|accept|write|approve/.test(buttonText), buttonText.slice(0, 160));

  const failed = checks.filter((c) => !c.ok);
  console.log(JSON.stringify({ checks, errors, failed: failed.length }, null, 2));
  process.exit(failed.length || errors.length ? 1 : 0);
})().catch((e) => {
  console.error("SMOKE CRASH", e);
  process.exit(2);
});
