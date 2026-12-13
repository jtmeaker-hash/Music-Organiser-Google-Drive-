// Interactive DOM smoke test for MusicVault Local v0.3.0 (Move Review & Approval + v0.2.0 views).
//
// Loads real index.html + app.js in jsdom, exercises Dashboard, Move Review, filters, persistent
// checkbox selection across filters/pages, sticky batch tray, Mark Incorrect modal, Approved Queue,
// Execution & Exports, and Library/Organisation/History views with zero runtime errors.
//
// Usage:
//   mkdir -p /tmp/mv_jsdom && cd /tmp/mv_jsdom && npm install jsdom
//   NODE_PATH=/tmp/mv_jsdom/node_modules node tools/smoke_dom_v030.js --api /tmp/mv_v030_api
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const args = process.argv.slice(2);
const apiArg = args.indexOf("--api");
const API = apiArg >= 0 ? args[apiArg + 1] : "/tmp/mv_v030_api";
const REPO = path.resolve(__dirname, "..");
const STATIC = path.join(REPO, "musicvault/local_app/static");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const errors = [];
const postLog = [];

function payloadFor(url) {
  const u = new URL(url, "http://127.0.0.1:8873");
  const p = u.pathname.replace(/^\/api\/v1\//, "");
  if (p.startsWith("tracks/")) return "track_detail";
  if (p === "move-review/candidates") {
    if (u.searchParams.get("status") === "approved") return "move_review_approved";
    if (u.searchParams.get("page") === "2") return "move_review_page2";
    return "move_review_candidates";
  }
  if (p === "move-review/execution/history") return "move_review_history";
  if (p === "move-review/exports") return "move_review_exports";
  return p.split("/")[0];
}

(async () => {
  const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8873/",
    runScripts: "outside-only",
    pretendToBeVisual: true,
    beforeParse(window) {
      window.Chart = function () { return { destroy() {} }; };
      window.scrollTo = function () {};
      window.matchMedia = () => ({
        matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {},
      });
      window.fetch = async (input, opts) => {
        if (opts && opts.signal && opts.signal.aborted) {
          throw Object.assign(new Error("aborted"), { name: "AbortError" });
        }
        const method = (opts && opts.method) || "GET";
        if (method === "POST") {
          postLog.push({ url: String(input), headers: (opts && opts.headers) || {}, body: opts && opts.body });
          return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, action: "approve", updated_count: 1, skipped: [] }),
          };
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
  await sleep(300);

  const $ = (id) => window.document.getElementById(id);
  const text = (id) => ($(id) ? $(id).textContent.replace(/\s+/g, " ").trim() : "<missing>");
  const click = async (sel) => {
    const el = window.document.querySelector(sel);
    if (!el) { errors.push(`missing selector ${sel}`); return; }
    el.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    await sleep(250);
  };

  const checks = [];
  const check = (name, ok, detail) => checks.push({ name, ok: !!ok, detail: String(detail).slice(0, 160) });

  check("health banner v0.3.0", text("badge-version").includes("0.3.0-alpha.1"), text("badge-version"));
  check("dashboard KPIs preserved", $("dash-kpis").children.length >= 4, `${$("dash-kpis").children.length} cards`);

  // Switch to top-level Move Review tab
  await click('[data-view="move-review"]');
  check("move review visible", $("view-move-review").classList.contains("active"), "active");
  check("provenance strip rendered", text("mr-provenance").includes("unique IDs"), text("mr-provenance"));
  check("summary KPIs rendered", $("mr-summary-kpis").children.length === 8, `${$("mr-summary-kpis").children.length} cards`);
  check("status chips rendered", $("mr-status-chips").children.length >= 10, `${$("mr-status-chips").children.length} chips`);
  check("candidate cards rendered", $("mr-list").querySelectorAll(".mr-card").length > 0, `${$("mr-list").querySelectorAll(".mr-card").length} cards`);

  // Select first visible candidate via checkbox -> sticky batch tray appears
  const firstCb = $("mr-list").querySelector(".mr-checkbox");
  if (firstCb) {
    firstCb.checked = true;
    firstCb.dispatchEvent(new window.Event("change", { bubbles: true }));
    await sleep(100);
  }
  check("sticky batch tray opens on selection", !$("mr-batch-tray").classList.contains("hidden"), text("mr-tray-count"));
  check("selection disclaimer shown", text("mr-selection-summary").toLowerCase().includes("not authorization"), text("mr-selection-summary"));

  // Navigate to page 2 -> selection PERSISTS across pages & warns about off-page selected item!
  await click("#mr-next");
  check("selection persists across pagination", text("mr-selection-summary").includes("1 selected"), text("mr-selection-summary"));
  check("off-page selection explicitly called out", text("mr-selection-summary").includes("other pages/filters"), text("mr-selection-summary"));

  // Open Mark Incorrect modal from sticky tray
  await click("#mr-tray-reject");
  check("mark incorrect modal opens", !$("mr-reject-modal").classList.contains("hidden"), text("mr-reject-title"));
  await click("#mr-reject-close");
  check("mark incorrect modal closes", $("mr-reject-modal").classList.contains("hidden"), "hidden");

  // Switch to Approved Queue sub-tab & Execution/Exports sub-tab
  await click("#mr-tab-queue");
  check("approved queue panel visible", !$("mr-panel-queue").classList.contains("hidden"), "visible");
  check("batch tray hidden outside candidates subtab", $("mr-batch-tray").classList.contains("hidden"), "hidden");

  await click("#mr-tab-history");
  check("execution & exports panel visible", !$("mr-panel-history").classList.contains("hidden"), "visible");

  // Existing v0.2.0 views still work
  await click('[data-view="library"]');
  check("library view preserved", $("lib-list").children.length > 0, `${$("lib-list").children.length} rows`);
  await click('[data-view="organisation"]');
  check("organisation view preserved", $("org-tiles").children.length >= 8, `${$("org-tiles").children.length} tiles`);

  const failed = checks.filter((c) => !c.ok);
  console.log(JSON.stringify({ checks, errors, postLogCount: postLog.length, failed: failed.length }, null, 2));
  process.exit(failed.length || errors.length ? 1 : 0);
})().catch((e) => {
  console.error("SMOKE CRASH", e);
  process.exit(2);
});
