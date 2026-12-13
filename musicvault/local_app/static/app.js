(() => {
  "use strict";

  // The shell refuses to render against a different server build, so a cached old service-worker
  // shell can never show numbers with a new, incompatible API.
  const APP_VERSION = "0.3.0-alpha.1";
  const API_VERSION = "v1";
  const COLD_TIMEOUT_MS = 90000;
  const REQUEST_TIMEOUT_MS = 20000;
  const SEARCH_DEBOUNCE_MS = 250;
  const PAGE_SIZE = 25;
  const FIELDS = ["genre", "subgenre", "bpm", "key"];
  const FIELD_LABELS = { genre: "Parent genre", subgenre: "Subgenre (optional)", bpm: "BPM", key: "Key" };
  const STATE_LABELS = {
    membership_conflict: "Membership conflict",
    membership_unknown: "Membership unknown",
    source_waiting: "Source (not routed)",
    source_path_unknown: "Source, path unknown",
    vault_correct_parent: "Vault, parent correct",
    vault_correct_nested: "Vault, parent correct (nested)",
    vault_correction_ready: "Vault, correction eligible",
    vault_correction_held: "Vault, correction held",
    vault_unclassified: "Vault, no parent genre",
    vault_placement_unknown: "Vault, path unknown",
  };

  const state = {
    view: "dashboard",
    scope: "all",
    compatible: true,
    fields: {},
    charts: { coverage: null, membership: null, history: null, progress: [] },
    activityTimer: null,
    viewController: null,
    detailController: null,
    dashboardController: null,
    searchTimer: null,
    refreshing: false,
    libPage: 1,
    libState: { membership: "", scope: "", placement: "", fieldState: "", confidence: "", recon: "", sort: "name", order: "asc", genre: "", subgenre: "", key: "", bpmMin: "", bpmMax: "", missing: [], conflicts: false, caveats: false },
    reconState: { bucket: "", field: "", confidence: "", page: 1 },
    orgState: { state: "", page: 1 },
    csrfToken: "",
    reviewWritesEnabled: false,
    liveMovesEnabled: false,
    mrSubtab: "candidates",
    mrPage: 1,
    mrPageSize: 25,
    mrFilters: { q: "", status: "", routeScope: "", proposedGenre: "", currentGenre: "", confidence: "", provider: "", missingFolder: "", sort: "destination", order: "asc" },
    mrSelected: new Set(),
    mrLastData: null,
    mrTaxonomy: { parents: [], subgenres_by_parent: {} },
    mrRejectTargets: [],
    mrPendingCorrectionHash: "",
    mrManifest: null,
    mrSelectedFolderKeys: new Set(),
    mrActiveJobId: "",
    mrJobTimer: null,
    mrBusy: false,
  };

  // ---------------------------------------------------------------------------------------------
  // DOM helpers (textContent only: no markup injection, no external resources)
  // ---------------------------------------------------------------------------------------------

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function $(id) {
    return document.getElementById(id);
  }

  function kvRow(key, value) {
    const row = el("div", "kv");
    row.append(el("span", "kv-k", key), el("span", "kv-v", value === null || value === undefined || value === "" ? "unavailable" : value));
    return row;
  }

  function isAbortError(err) {
    return Boolean(err) && (err.name === "AbortError" || err.name === "TimeoutError");
  }

  function abortView() {
    if (state.viewController) {
      state.viewController.abort();
      state.viewController = null;
    }
  }

  async function apiGet(path, options) {
    const opts = options || {};
    const controller = new AbortController();
    const timeoutMs = opts.timeoutMs || REQUEST_TIMEOUT_MS;
    const timer = setTimeout(() => {
      const timeoutErr = new Error("timeout");
      timeoutErr.name = "TimeoutError";
      controller.abort(timeoutErr);
    }, timeoutMs);
    const parent = opts.signal;
    const relay = () => controller.abort();
    if (parent) {
      if (parent.aborted) controller.abort();
      else parent.addEventListener("abort", relay, { once: true });
    }
    try {
      const resp = await fetch(path, { credentials: "same-origin", cache: "no-store", signal: controller.signal });
      if (!resp.ok) {
        let detail = `HTTP ${resp.status}`;
        try {
          const body = await resp.json();
          const d = body && body.detail;
          detail = (d && (d.message || d.error)) || d || (body && body.error) || detail;
        } catch (_) {
          /* response was not JSON */
        }
        throw new Error(detail);
      }
      return await resp.json();
    } catch (err) {
      if (err && err.name === "TimeoutError") {
        const timeoutErr = new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`);
        timeoutErr.name = "TimeoutError";
        throw timeoutErr;
      }
      throw err;
    } finally {
      clearTimeout(timer);
      if (parent) parent.removeEventListener("abort", relay);
    }
  }

  async function apiPost(path, payload, options) {
    const opts = options || {};
    const controller = new AbortController();
    const timeoutMs = opts.timeoutMs || REQUEST_TIMEOUT_MS;
    const timer = setTimeout(() => {
      const timeoutErr = new Error("timeout");
      timeoutErr.name = "TimeoutError";
      controller.abort(timeoutErr);
    }, timeoutMs);
    try {
      const headers = { "Content-Type": "application/json" };
      if (state.csrfToken) headers["X-MusicVault-CSRF"] = state.csrfToken;
      const resp = await fetch(path, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers,
        body: JSON.stringify(payload || {}),
        signal: controller.signal,
      });
      if (!resp.ok) {
        let detail = `HTTP ${resp.status}`;
        try {
          const body = await resp.json();
          const d = body && body.detail;
          detail = (d && (d.message || d.error)) || d || (body && body.detail) || (body && body.error) || detail;
          if (typeof detail === "object") detail = JSON.stringify(detail);
        } catch (_) {
          /* response was not JSON */
        }
        throw new Error(String(detail));
      }
      return await resp.json();
    } finally {
      clearTimeout(timer);
    }
  }

  function showError(msg) {
    const box = $("global-error");
    if (!box) return;
    if (!msg) {
      box.classList.add("hidden");
      clear(box);
      return;
    }
    clear(box);
    box.appendChild(el("span", "alert-text", `Read error: ${msg}`));
    const retry = el("button", "btn-secondary btn-retry", "Retry");
    retry.type = "button";
    retry.id = "err-retry";
    retry.addEventListener("click", () => {
      showError("");
      reloadView();
    });
    box.appendChild(retry);
    box.classList.remove("hidden");
  }

  function setStatus(id, text, kind) {
    const node = $(id);
    if (!node) return;
    if (!text) {
      node.classList.add("hidden");
      node.textContent = "";
      return;
    }
    node.textContent = text;
    node.className = `view-status view-status-${kind || "loading"}`;
    node.classList.remove("hidden");
  }

  function staleNote(payload) {
    if (!payload) return "";
    if (payload.data_stale) {
      return "Showing the last good snapshot; the refresh failed. Numbers may be behind the database.";
    }
    return "";
  }

  function pct(count, denominator) {
    if (!denominator) return "0%";
    return `${Math.round((count / denominator) * 1000) / 10}%`;
  }

  function sliceUtc(value) {
    return String(value || "").slice(0, 19);
  }

  function reloadView() {
    switchView(state.view);
  }

  function blockShell(health) {
    state.compatible = false;
    const box = $("shell-incompatible");
    clear(box);
    box.appendChild(
      el(
        "span",
        "alert-text",
        `This app shell is ${APP_VERSION}, but the server reports ${health && health.app_version ? health.app_version : "an unknown build"}. Restart the local server, then reload this page. Nothing was read.`
      )
    );
    box.classList.remove("hidden");
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker
        .getRegistrations()
        .then((regs) => regs.forEach((r) => r.unregister()))
        .catch(() => {});
    }
  }

  async function ensureCompatible() {
    const health = await apiGet("/api/v1/health", { timeoutMs: 10000 });
    if (health.api_version !== API_VERSION || health.app_version !== APP_VERSION) {
      blockShell(health);
      return null;
    }
    state.compatible = true;
    return health;
  }

  // ---------------------------------------------------------------------------------------------
  // Navigation
  // ---------------------------------------------------------------------------------------------

  const VIEW_LOADERS = {
    dashboard: () => loadDashboard(),
    "move-review": () => loadMoveReview(),
    library: () => loadLibrary(),
    reconciliation: () => loadReconciliation(),
    organisation: () => loadOrganisation(),
    progress: () => loadProgressHistory(),
    engine: () => loadEngine(),
    activity: () => loadActivity(),
    sheet: () => loadSheet(),
    settings: () => loadSettings(),
  };

  function switchView(viewName) {
    if (!state.compatible) return;
    state.view = viewName;
    document.querySelectorAll(".view").forEach((s) => s.classList.remove("active"));
    const target = $(`view-${viewName}`);
    if (target) target.classList.add("active");
    document.querySelectorAll(".nav-btn, .subnav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    if (state.activityTimer) {
      clearInterval(state.activityTimer);
      state.activityTimer = null;
    }
    if (state.mrJobTimer && viewName !== "move-review") {
      clearInterval(state.mrJobTimer);
      state.mrJobTimer = null;
    }
    updateBatchTrayVisibility();
    if (viewName === "activity") {
      state.activityTimer = setInterval(() => {
        if (!document.hidden && state.view === "activity") loadActivity();
      }, 8000);
    }
    const loader = VIEW_LOADERS[viewName];
    if (loader) loader();
    window.scrollTo({ top: 0, behavior: "auto" });
  }

  async function loadHealthBanner() {
    try {
      const h = await ensureCompatible();
      if (!h) return null;
      state.csrfToken = h.csrf_token || "";
      state.reviewWritesEnabled = Boolean(h.review_writes_enabled);
      state.liveMovesEnabled = Boolean(h.live_moves_enabled);
      $("badge-version").textContent = `app ${h.app_version} · eng ${h.engine_version}`;
      const roBadge = $("badge-readonly");
      if (roBadge) {
        if (state.liveMovesEnabled) {
          roBadge.textContent = "LIVE MOVES ON";
          roBadge.className = "pill pill-amber";
        } else if (state.reviewWritesEnabled) {
          roBadge.textContent = "REVIEW WRITES";
          roBadge.className = "pill pill-blue";
        } else {
          roBadge.textContent = "READ-ONLY";
          roBadge.className = "pill pill-green";
        }
      }
      if (h.demo_mode) $("badge-demo").classList.remove("hidden");
      const strip = $("meta-strip");
      const modeTxt = state.liveMovesEnabled ? "guarded live moves" : state.reviewWritesEnabled ? "review writes" : "read-only";
      if (h.status === "ok") {
        strip.textContent = `DB: ${h.db_identity} · Schema v${h.schema_version} · Source ${sliceUtc(h.source_timestamp_utc)}Z · ${modeTxt}`;
      } else {
        strip.textContent = `DB status: ${h.status}`;
        showError(h.error || h.status);
      }
      return h;
    } catch (err) {
      if (isAbortError(err)) return null;
      showError(err.message);
      return null;
    }
  }

  function applyMeta(ov) {
    if (!ov) return;
    const strip = $("meta-strip");
    if (!strip) return;
    strip.textContent = `DB: ${ov.db_identity} · Schema v${ov.schema_version} · Source ${sliceUtc(ov.source_timestamp_utc)}Z · snapshot ${sliceUtc(ov.snapshot_as_of_utc || ov.observed_utc)}Z`;
  }

  // ---------------------------------------------------------------------------------------------
  // Charts
  // ---------------------------------------------------------------------------------------------

  const chartTheme = {
    legend: { labels: { color: "#f0f6fc" } },
    x: { ticks: { color: "#8b949e" }, grid: { color: "#21262d" } },
    y: { beginAtZero: true, ticks: { color: "#8b949e" }, grid: { color: "#21262d" } },
  };

  function chartFallback(id, message, lines) {
    const box = $(id);
    if (!box) return;
    clear(box);
    box.appendChild(el("div", "chart-fallback-title", message));
    for (const line of lines || []) box.appendChild(el("div", "chart-fallback-row", line));
    box.classList.remove("hidden");
  }

  function hideFallback(id) {
    const box = $(id);
    if (box) box.classList.add("hidden");
  }

  function destroyChart(key) {
    if (state.charts[key]) {
      state.charts[key].destroy();
      state.charts[key] = null;
    }
  }

  function destroyProgressCharts() {
    for (const chart of state.charts.progress) chart.destroy();
    state.charts.progress = [];
  }

  // ---------------------------------------------------------------------------------------------
  // Dashboard
  // ---------------------------------------------------------------------------------------------

  function renderBasis(ov) {
    const box = $("dash-basis");
    clear(box);
    const b = ov.basis || {};
    box.appendChild(el("span", "pill pill-green", b.label || "CURRENT LOCAL DB SNAPSHOT"));
    box.appendChild(el("span", "basis-text", `As of ${sliceUtc(b.as_of_utc)}Z · scope ${ov.scope} · generation ${ov.snapshot_generation || "?"}`));
    box.appendChild(el("span", "pill pill-amber", "Live data: not read"));
  }

  function kpiCard(label, value, sub, onClick) {
    const btn = el("button", "kpi");
    btn.type = "button";
    btn.append(el("span", "kpi-label", label), el("span", "kpi-val", value), el("span", "kpi-sub", sub));
    if (onClick) btn.addEventListener("click", onClick);
    return btn;
  }

  function renderKpis(ov) {
    const kpis = $("dash-kpis");
    clear(kpis);
    const u = ov.union_membership || {};
    const p = ov.placement || {};
    const caveats = ov.identity_caveats || {};
    const routing = ov.routing || {};
    const den = ov.scoped_denominator || 0;
    kpis.append(
      kpiCard("Unique track IDs", u.total_unique_track_ids ?? "unavailable", `Source ${u.source_only ?? "?"} · Vault ${u.vault_only ?? "?"} · overlap ${u.overlap_conflict ?? "?"}`, () => drillLibrary({})),
      kpiCard("Identity caveats", `${caveats.count ?? "?"}/${den}`, `${caveats.count ? "Review placeholder or blank identity" : "No placeholder identity found"}`, () => drillLibrary({ caveats: true })),
      kpiCard("Parent placement", `${p.correct_parent_placement ?? "?"}/${den}`, `${p.correction_needed ?? "?"} need correction · ${p.unknown_placement ?? "?"} unknown`, () => switchView("organisation")),
      kpiCard("Classification eligible", `${routing.classification_eligible_count ?? "?"}/${den}`, "Live preflight: unavailable", () => switchView("organisation"))
    );
  }

  function renderMetadataTable(ov) {
    const tbody = $("dash-metadata-table").querySelector("tbody");
    clear(tbody);
    const metadata = ov.metadata_state || {};
    for (const fname of FIELDS) {
      const m = metadata[fname] || {};
      const tr = el("tr");
      const th = el("th", "", FIELD_LABELS[fname]);
      th.scope = "row";
      tr.appendChild(th);
      const cells = [
        m.populated_count === null || m.populated_count === undefined ? "not recorded" : m.populated_count,
        m.accepted_not_durable_count ?? "?",
        m.accepted_count ?? "?",
        m.durable_count ?? "?",
        "unavailable",
        (ov.per_field_coverage && ov.per_field_coverage[fname] ? ov.per_field_coverage[fname].conflict_count : "?") ?? "?",
      ];
      for (const value of cells) tr.appendChild(el("td", value === "unavailable" || value === "not recorded" ? "muted" : "", value));
      if (fname === "subgenre") tr.classList.add("row-optional");
      tbody.appendChild(tr);
    }
    $("dash-metadata-note").textContent =
      "Proposed = a canonical value exists without a stored durable decision. Accepted = resolved under policy. Durable = stored in the database. Written in Sheet needs a live read-back and is unavailable here. Subgenre is optional: a blank subgenre is not a failure.";
  }

  function barRow(label, count, denominator, definition, onClick) {
    const row = el("div", onClick ? "bar-row bar-clickable" : "bar-row");
    const top = el("div", "bar-top");
    top.append(el("span", "bar-label", label));
    top.append(el("span", "bar-value", denominator === null || denominator === undefined ? `${count}` : `${count} / ${denominator} · ${pct(count, denominator)}`));
    const track = el("div", "bar-track");
    const fill = el("div", "bar-fill");
    fill.style.width = `${denominator ? Math.min(100, Math.round((count / denominator) * 100)) : 0}%`;
    track.appendChild(fill);
    row.append(top, track);
    if (definition) row.appendChild(el("div", "bar-def", definition));
    if (onClick) {
      row.setAttribute("role", "button");
      row.tabIndex = 0;
      row.addEventListener("click", onClick);
      row.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          onClick();
        }
      });
    }
    return row;
  }

  function renderPlacement(ov) {
    const box = $("dash-placement");
    clear(box);
    const p = ov.placement || {};
    const den = p.denominator || 0;
    const defs = p.quantity_definitions || {};
    box.append(
      barRow("Physical Source", p.physical_source ?? 0, den, defs.physical_source),
      barRow("Physical Vault", p.physical_vault ?? 0, den, defs.physical_vault),
      barRow("Physical unknown", p.physical_unknown ?? 0, den, defs.physical_unknown),
      barRow("Correct parent placement", p.correct_parent_placement ?? 0, den, defs.correct_parent_placement, () => switchView("organisation")),
      barRow("Correction needed", p.correction_needed ?? 0, den, defs.correction_needed, () => drillOrganisation("vault_correction_ready")),
      barRow("Unknown placement", p.unknown_placement ?? 0, den, defs.unknown_placement, () => drillOrganisation("vault_placement_unknown")),
      barRow("Classification eligible", p.classification_eligible ?? 0, den, defs.classification_eligible),
      barRow("Destination resolved", p.destination_resolved ?? 0, den, defs.destination_resolved),
      barRow("Live preflight ready", 0, null, "Unavailable: no live Drive preflight runs in this read-only candidate.")
    );
    const heldRow = box.lastChild;
    heldRow.querySelector(".bar-value").textContent = "unavailable";
    heldRow.classList.add("bar-unavailable");
    box.appendChild(barRow("Held (any reason)", p.held ?? 0, den, defs.held, () => drillLibrary({ holdReason: "" })));
    box.appendChild(el("p", "muted small", p.exclusivity_note || ""));
    $("dash-placement-sub").textContent =
      `Observed from the local DB snapshot (${den} tracks in scope). Physical Source, Vault and unknown are exclusive; classification, destination and held overlap and are never added.`;

    const heldBox = $("dash-held-reasons");
    clear(heldBox);
    const byReason = p.held_by_reason || {};
    const entries = Object.entries(byReason);
    if (!entries.length) {
      heldBox.appendChild(el("span", "muted", "No organisation holds recorded in this scope."));
    } else {
      for (const [code, count] of entries) {
        const chip = el("button", "chip-btn", `${code.replace(/_/g, " ")} (${count})`);
        chip.type = "button";
        chip.addEventListener("click", () => drillLibrary({ holdReason: code }));
        heldBox.appendChild(chip);
      }
    }
  }

  function renderResearch(ov) {
    const box = $("dash-research");
    clear(box);
    const r = ov.research || {};
    box.append(
      kvRow("Research terminal (recorded)", `${r.terminal_count ?? "?"} / ${ov.scoped_denominator ?? "?"}`),
      kvRow("Research not terminal", r.not_terminal_count ?? "?"),
      kvRow("Not recorded / unknown", r.unknown_or_unrecorded_count ?? "?"),
      kvRow("Terminal outcomes", (r.terminal_states || []).join(", ") || "none recorded")
    );
    box.appendChild(el("p", "muted small", r.definition || ""));
  }

  function renderCaveats(ov) {
    const box = $("dash-caveats");
    clear(box);
    const c = ov.identity_caveats || {};
    box.appendChild(kvRow("Tracks with identity caveats", `${c.count ?? "?"} / ${c.denominator ?? "?"}`));
    const byCode = c.by_code || {};
    const entries = Object.entries(byCode);
    if (!entries.length) {
      box.appendChild(el("div", "muted", "No blank or placeholder artist/title detected."));
    } else {
      const chips = el("div", "chip-row");
      for (const [code, count] of entries) {
        const chip = el("button", "chip-btn", `${code.replace(/_/g, " ")} (${count})`);
        chip.type = "button";
        chip.addEventListener("click", () => drillLibrary({ caveats: true }));
        chips.appendChild(chip);
      }
      box.appendChild(chips);
    }
    box.appendChild(el("p", "muted small", c.note || ""));
  }

  function renderFieldTable(ov) {
    const ft = $("dash-field-table");
    clear(ft);
    for (const fname of FIELDS) {
      const m = (ov.per_field_coverage || {})[fname] || {};
      const row = el("div", "row-card row-clickable");
      const top = el("div", "row-top");
      top.append(el("span", "row-title", FIELD_LABELS[fname]));
      const pillCls = m.conflict_count > 0 ? "pill-amber" : "pill-green";
      top.append(el("span", `pill ${pillCls}`, `Usable ${m.accepted_usable_count ?? "?"}/${m.denominator ?? "?"} (${m.accepted_usable_pct ?? 0}%)`));
      row.append(
        top,
        el("div", "row-meta", `Durable DB: ${m.durable_decision_count ?? "?"} · Locked: ${m.manual_locked_count ?? "?"} · Conflicts: ${m.conflict_count ?? "?"} · Live Sheet: unavailable`)
      );
      const missingState = fname === "key" ? "missing_key" : fname === "bpm" ? "missing_bpm" : fname === "genre" ? "missing_genre" : "";
      row.addEventListener("click", () => drillLibrary({ fieldState: missingState }));
      ft.appendChild(row);
    }
  }

  function renderCharts(ov, cov) {
    if (typeof window.Chart === "function" && $("chart-coverage") && $("chart-membership")) {
      drawCharts(ov, cov);
      return;
    }
    if (cov && cov.chart_series) {
      chartFallback("chart-coverage-fallback", "Chart unavailable. Exact values:", cov.chart_series.labels.map((label, i) => `${label}: accepted ${cov.chart_series.accepted_counts[i]} / durable ${cov.chart_series.durable_counts[i]}`));
    }
    if (ov) {
      const u = ov.union_membership || {};
      chartFallback("chart-membership-fallback", "Chart unavailable. Exact values:", [
        `Vault only: ${u.vault_only}`,
        `Source only: ${u.source_only}`,
        `Overlap conflict: ${u.overlap_conflict}`,
        `Unknown: ${u.unknown_or_missing}`,
      ]);
    }
  }

  function drawCharts(ov, cov) {
    try {
      if (cov && cov.chart_series) {
        hideFallback("chart-coverage-fallback");
        destroyChart("coverage");
        state.charts.coverage = new window.Chart($("chart-coverage"), {
          type: "bar",
          data: {
            labels: cov.chart_series.labels,
            datasets: [
              { label: "Accepted", data: cov.chart_series.accepted_counts, backgroundColor: "#2ea043" },
              { label: "Durable DB", data: cov.chart_series.durable_counts, backgroundColor: "#58a6ff" },
              { label: "Conflicts", data: cov.chart_series.conflict_counts, backgroundColor: "#f85149" },
              { label: "Manual locks", data: cov.chart_series.locked_counts, backgroundColor: "#d29922" },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: chartTheme.legend },
            scales: { x: chartTheme.x, y: chartTheme.y },
          },
        });
      }
    } catch (err) {
      chartFallback("chart-coverage-fallback", `Coverage chart failed: ${err.message}`, ["Field counts above remain available."]);
    }

    try {
      if (ov) {
        hideFallback("chart-membership-fallback");
        const u = ov.union_membership || {};
        destroyChart("membership");
        state.charts.membership = new window.Chart($("chart-membership"), {
          type: "doughnut",
          data: {
            labels: ["Vault only", "Source only", "Overlap conflict", "Unknown"],
            datasets: [{ data: [u.vault_only, u.source_only, u.overlap_conflict, u.unknown_or_missing], backgroundColor: ["#2ea043", "#58a6ff", "#f85149", "#d29922"] }],
          },
          options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { position: "bottom", labels: chartTheme.legend.labels } } },
        });
      }
    } catch (err) {
      chartFallback("chart-membership-fallback", `Membership chart failed: ${err.message}`, ["Membership counts in the KPI cards remain available."]);
    }
  }

  function renderMembershipLinks() {
    const links = $("dash-membership-links");
    clear(links);
    for (const [label, mem] of [["Vault", "vault"], ["Source", "source"], ["Conflicts", "conflict"], ["Unknown", "unknown"]]) {
      const b = el("button", "chip-btn", `View ${label}`);
      b.type = "button";
      b.addEventListener("click", () => drillLibrary({ membership: mem }));
      links.appendChild(b);
    }
  }

  async function loadDashboard(options) {
    if (!state.compatible) return;
    const opts = options || {};
    const refresh = Boolean(opts.refresh);
    if (state.dashboardController) state.dashboardController.abort();
    const controller = new AbortController();
    state.dashboardController = controller;
    const signal = controller.signal;

    showError("");
    setStatus("dash-status", refresh ? "Refreshing library snapshot…" : "Loading library snapshot. The first load builds the whole library once.", "loading");
    if (refresh) {
      const btn = $("btn-refresh");
      btn.disabled = true;
      btn.classList.add("busy");
    }

    const scopeParam = `scope=${encodeURIComponent(state.scope)}`;
    const refreshParam = refresh ? "&refresh=1" : "";
    let overview = null;
    let coverage = null;
    let failed = "";

    try {
      overview = await apiGet(`/api/v1/overview?${scopeParam}${refreshParam}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      applyMeta(overview);
      renderBasis(overview);
      renderKpis(overview);
      renderMetadataTable(overview);
      renderPlacement(overview);
      renderResearch(overview);
      renderCaveats(overview);
      renderMembershipLinks();
      renderFieldTable(overview);
      renderCharts(overview, null);
      const note = staleNote(overview);
      setStatus("dash-status", note, note ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      failed = err.message;
      setStatus("dash-status", `Library overview unavailable: ${err.message}`, "error");
      showError(err.message);
    }

    try {
      coverage = await apiGet(`/api/v1/coverage?${scopeParam}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      renderCharts(overview, coverage);
    } catch (err) {
      if (!isAbortError(err)) {
        chartFallback("chart-coverage-fallback", `Coverage chart unavailable: ${err.message}`, ["Field counts from the overview stay visible above."]);
        if (!failed) showError(err.message);
      }
    } finally {
      if (refresh) {
        const btn = $("btn-refresh");
        btn.disabled = false;
        btn.classList.remove("busy");
      }
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Library
  // ---------------------------------------------------------------------------------------------

  function readLibraryFilters() {
    const s = state.libState;
    s.holdReason = "";
    s.membership = $("lib-membership").value;
    s.scope = $("lib-scope").value;
    s.placement = $("lib-placement").value;
    s.fieldState = $("lib-state").value;
    s.confidence = $("lib-confidence").value;
    s.recon = $("lib-recon").value;
    s.sort = $("lib-sort").value;
    s.order = $("lib-order").value;
    s.genre = $("lib-genre").value.trim();
    s.subgenre = $("lib-subgenre").value.trim();
    s.key = $("lib-key").value.trim();
    s.bpmMin = $("lib-bpm-min").value.trim();
    s.bpmMax = $("lib-bpm-max").value.trim();
    s.conflicts = $("lib-conflicts").checked;
    s.caveats = $("lib-caveats").checked;
    s.missing = ["genre", "subgenre", "bpm", "key"].filter((f) => $(`lib-missing-${f}`).checked);
  }

  function writeLibraryFilters() {
    const s = state.libState;
    $("lib-search").value = s.query || "";
    $("lib-membership").value = s.membership;
    $("lib-scope").value = s.scope;
    $("lib-placement").value = s.placement;
    $("lib-state").value = s.fieldState;
    $("lib-confidence").value = s.confidence;
    $("lib-recon").value = s.recon;
    $("lib-sort").value = s.sort;
    $("lib-order").value = s.order;
    $("lib-genre").value = s.genre;
    $("lib-subgenre").value = s.subgenre;
    $("lib-key").value = s.key;
    $("lib-bpm-min").value = s.bpmMin;
    $("lib-bpm-max").value = s.bpmMax;
    $("lib-conflicts").checked = Boolean(s.conflicts);
    $("lib-caveats").checked = Boolean(s.caveats);
    for (const f of ["genre", "subgenre", "bpm", "key"]) $(`lib-missing-${f}`).checked = s.missing.indexOf(f) !== -1;
  }

  function libraryRow(t) {
    const card = el("div", "row-card row-clickable");
    const top = el("div", "row-top");
    const title = t.artist && t.title ? `${t.artist} — ${t.title}` : t.name;
    top.append(el("span", "row-title", title));
    const roleCls = t.membership_role === "vault" ? "pill-green" : t.membership_role === "conflict" ? "pill-red" : "pill-amber";
    top.append(el("span", `pill ${roleCls}`, String(t.membership_role || "unknown").toUpperCase()));
    top.append(el("span", "pill pill-muted", STATE_LABELS[t.placement_state] || t.placement_state || "unknown"));
    if (t.identity_caveats && t.identity_caveats.length) top.append(el("span", "pill pill-red", "IDENTITY CAVEAT"));
    card.append(
      top,
      el("div", "row-meta", `Genre: ${t.genre || "—"} · Subgenre: ${t.subgenre || "— (optional)"} · BPM: ${t.bpm ?? "—"} · Key: ${t.key || "—"} · Reconcile: ${t.reconciliation_status || "—"}`)
    );
    if (t.identity_caveats && t.identity_caveats.length) {
      const chipRow = el("div", "chip-row chip-row-tight");
      for (const cav of t.identity_caveats) chipRow.appendChild(el("span", "chip-static", cav.code.replace(/_/g, " ")));
      card.appendChild(chipRow);
    }
    card.addEventListener("click", () => openTrackDetail(t.file_id));
    return card;
  }

  async function loadLibrary() {
    if (!state.compatible) return;
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    const signal = controller.signal;
    showError("");
    setStatus("lib-status", "Loading tracks…", "loading");
    try {
      const s = state.libState;
      s.query = $("lib-search").value.trim();
      const params = new URLSearchParams({
        q: s.query,
        membership: s.membership,
        scope: s.scope,
        placement: s.placement,
        field_state: s.fieldState,
        confidence: s.confidence,
        reconciliation_status: s.recon,
        sort: s.sort,
        order: s.order,
        genre: s.genre,
        subgenre: s.subgenre,
        key: s.key,
        page: String(state.libPage),
        page_size: String(PAGE_SIZE),
      });
      if (s.bpmMin !== "") params.set("bpm_min", s.bpmMin);
      if (s.bpmMax !== "") params.set("bpm_max", s.bpmMax);
      if (s.missing.length) params.set("missing", s.missing.join(","));
      if (s.conflicts) params.set("conflicts", "1");
      if (s.caveats) params.set("identity_caveats", "1");
      if (s.holdReason) params.set("hold_reason", s.holdReason);
      const data = await apiGet(`/api/v1/tracks?${params.toString()}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      $("lib-count").textContent = `${data.total} tracks`;
      $("lib-page-info").textContent = `Page ${data.page} / ${data.total_pages}`;
      $("lib-prev").disabled = data.page <= 1;
      $("lib-next").disabled = data.page >= data.total_pages;
      const list = $("lib-list");
      clear(list);
      if (!data.items.length) {
        list.appendChild(el("div", "empty-state", "No tracks match the current filters. Clear a filter and try again."));
        setStatus("lib-status", "", "");
        return;
      }
      for (const t of data.items) list.appendChild(libraryRow(t));
      const note = staleNote(data);
      setStatus("lib-status", note, note ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("lib-status", `Tracks unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  function drillLibrary(options) {
    const opts = options || {};
    const s = state.libState;
    s.membership = opts.membership || "";
    s.fieldState = opts.fieldState || "";
    s.recon = opts.recon || "";
    s.caveats = Boolean(opts.caveats);
    s.conflicts = Boolean(opts.conflicts);
    s.placement = opts.placement || "";
    s.query = opts.query || "";
    s.holdReason = opts.holdReason || "";
    state.libPage = 1;
    switchView("library");
    writeLibraryFilters();
    if (opts.holdReason) {
      setStatus("lib-status", `Filtered by hold reason: ${opts.holdReason.replace(/_/g, " ")}. Use Clear filters to remove it.`, "warn");
    }
  }

  async function openTrackDetail(fileId) {
    if (state.detailController) state.detailController.abort();
    const controller = new AbortController();
    state.detailController = controller;
    const body = $("detail-body");
    clear(body);
    body.appendChild(el("div", "muted", "Loading track detail…"));
    $("detail-title").textContent = "Track Detail";
    $("detail-modal").classList.remove("hidden");
    try {
      const d = await apiGet(`/api/v1/tracks/${encodeURIComponent(fileId)}`, { signal: controller.signal, timeoutMs: COLD_TIMEOUT_MS });
      if (controller.signal.aborted) return;
      $("detail-title").textContent = d.artist && d.title ? `${d.artist} — ${d.title}` : d.name;
      clear(body);

      const kvRows = [
        ["File name", d.name],
        ["Artist", d.artist || "blank"],
        ["Title", d.title || "blank"],
        ["Exact Drive file ID", d.file_id],
        ["Membership", d.membership_role],
        ["Placement", `${STATE_LABELS[d.placement_state] || d.placement_state} (${d.observed_placement})`],
        ["Current folder", d.actual_folder || "not recorded"],
        ["Nested folder", d.actual_subfolder || "none"],
        ["Intended parent", d.intended_parent_folder || "unresolved"],
        ["Identity verified", d.identity_verified ? "Yes" : "No"],
        ["Parent routing (local)", d.parent_routing_eligible_local ? "Classification eligible (live preflight needed)" : `Held: ${d.parent_routing_hold_explanation || d.parent_routing_hold || "unknown"}`],
        ["ISRC", d.isrc || "—"],
        ["Duration", d.duration_seconds ? `${Math.round(d.duration_seconds)}s` : "—"],
        ["Snapshot as of", `${sliceUtc(d.snapshot_as_of_utc)}Z`],
      ];
      for (const [k, v] of kvRows) body.appendChild(kvRow(k, v));

      if (d.identity_caveats && d.identity_caveats.length) {
        body.appendChild(el("h2", "", "Identity caveats"));
        for (const cav of d.identity_caveats) body.appendChild(el("div", "row-card", `${cav.code.replace(/_/g, " ")}: ${cav.detail}`));
      }

      if (d.organisation_holds && d.organisation_holds.length) {
        body.appendChild(el("h2", "", `Organisation holds (${d.organisation_holds.length})`));
        for (const hold of d.organisation_holds) body.appendChild(el("div", "row-card", `${hold.code}: ${hold.detail}`));
      }

      body.appendChild(el("h2", "", "Canonical fields"));
      for (const fname of FIELDS) {
        const f = (d.fields || {})[fname] || {};
        const card = el("div", "row-card");
        card.append(
          el("div", "row-title", `${FIELD_LABELS[fname]}: ${f.accepted_value || "(unresolved)"}${f.manual_locked ? " [LOCKED]" : ""}`),
          el("div", "row-meta", `Confidence: ${f.confidence || "—"} · Durable DB: ${f.durable_value || "—"} (${f.durable_state || "none"})`),
          el("div", "row-meta", `Provenance: ${(f.provenance || []).join(", ") || "—"}`),
          el("div", "row-meta", `Embedded tag: ${(d.embedded_tags || {})[fname === "subgenre" ? "genre" : fname] || "—"}`),
          el("div", "row-meta", `Sheet value: ${f.sheet_observed_value ? f.sheet_observed_value : "not read in this candidate"}`)
        );
        if (f.hold_reason) card.appendChild(el("div", "row-meta row-hold", `Hold (${f.hold_reason}): ${f.hold_explanation || ""}`));
        const alts = (d.field_alternatives || {})[fname] || [];
        if (alts.length) {
          const altBox = el("div", "alt-list");
          for (const alt of alts) {
            altBox.appendChild(
              el("div", "alt-row", `${alt.value} · ${alt.provider} · ${alt.evidence_kind}${alt.matches_accepted_value ? " · matches accepted" : ""} · ${sliceUtc(alt.created_utc) || "no date"}`)
            );
          }
          card.appendChild(altBox);
        }
        body.appendChild(card);
      }

      body.appendChild(el("h2", "", `Provider candidates (${(d.candidates || []).length})`));
      if (!d.candidates || !d.candidates.length) {
        body.appendChild(el("div", "muted", "No stored provider candidates."));
      } else {
        for (const c of d.candidates) {
          body.appendChild(
            el("div", "row-card", `${c.provider} · ${c.verification || "unverified"} · genres ${(c.genres || []).join(", ") || "—"} · BPM ${c.bpm ?? "—"} · Key ${c.key || "—"} · stale ${c.is_stale ? "yes" : "no"}`)
          );
        }
      }

      if (d.acoustic_analysis) {
        body.appendChild(el("h2", "", "Acoustic analysis"));
        body.appendChild(
          el("div", "row-card", `BPM ${d.acoustic_analysis.bpm ?? "—"} (${d.acoustic_analysis.bpm_confidence || "?"}) · Key ${d.acoustic_analysis.key || "—"} · analyzer ${d.acoustic_analysis.analyzer_version || "?"} · ${d.acoustic_analysis.status || ""}`)
        );
      }

      if (d.processing_history && d.processing_history.length) {
        body.appendChild(el("h2", "", "Recent processing history"));
        for (const ev of d.processing_history) body.appendChild(el("div", "kv", `${ev.event_type} · ${sliceUtc(ev.created_utc)}`));
      }

      body.appendChild(el("p", "muted small", "Read-only view. No value can be accepted, written, moved or synced from this app."));
    } catch (err) {
      if (isAbortError(err)) return;
      clear(body);
      body.appendChild(el("div", "alert alert-red", `Track detail unavailable: ${err.message}`));
      const retry = el("button", "btn-secondary", "Retry");
      retry.type = "button";
      retry.addEventListener("click", () => openTrackDetail(fileId));
      body.appendChild(retry);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Reconciliation
  // ---------------------------------------------------------------------------------------------

  function reconRow(it) {
    const card = el("div", "row-card row-clickable");
    const top = el("div", "row-top");
    top.append(el("span", "row-title", `${it.name} · ${String(it.field).toUpperCase()}`));
    const prCls = it.review_priority === "high" ? "pill-red" : it.review_priority === "medium" ? "pill-amber" : "pill-muted";
    top.append(el("span", `pill ${prCls}`, `${it.review_priority} priority`));
    top.append(el("span", "pill pill-muted", it.bucket));
    card.append(
      top,
      el("div", "row-meta", `Existing durable: ${it.durable_decision_value || "—"} · Proposed: ${it.candidate_value || "—"} · Embedded: ${it.embedded_value || "—"} · Sheet: unavailable`),
      el("div", "row-meta", `Confidence: ${it.confidence || "—"} · Provenance: ${(it.provenance || []).join(", ") || "—"}${it.manual_locked ? " · MANUAL LOCK" : ""}`),
      el("div", "row-meta", it.reason)
    );
    card.addEventListener("click", () => openTrackDetail(it.file_id));
    return card;
  }

  async function loadReconciliation() {
    if (!state.compatible) return;
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    const signal = controller.signal;
    showError("");
    setStatus("recon-status", "Loading reconciliation…", "loading");
    try {
      const rs = state.reconState;
      const params = new URLSearchParams({ page: String(rs.page), page_size: String(PAGE_SIZE) });
      if (rs.bucket) params.set("bucket", rs.bucket);
      if (rs.field) params.set("field", rs.field);
      if (rs.confidence) params.set("confidence", rs.confidence);
      const data = await apiGet(`/api/v1/reconciliation?${params.toString()}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      $("recon-notice").textContent = data.availability_note;

      const counts = $("recon-counts");
      clear(counts);
      counts.append(
        kvRow("Field rows in current filter", data.track_counts ? data.track_counts.field_rows_in_filter : data.total),
        kvRow("Distinct tracks in current filter", data.track_counts ? data.track_counts.distinct_tracks_in_filter : "unavailable"),
        kvRow("Field rows overall", data.total)
      );
      if (data.track_counts && data.track_counts.note) counts.appendChild(el("p", "muted small", data.track_counts.note));

      const bucketsEl = $("recon-buckets");
      clear(bucketsEl);
      const allBtn = el("button", `chip-btn${rs.bucket === "" ? " active" : ""}`, `All fields (${data.total})`);
      allBtn.type = "button";
      allBtn.addEventListener("click", () => {
        state.reconState.bucket = "";
        state.reconState.page = 1;
        loadReconciliation();
      });
      bucketsEl.appendChild(allBtn);
      for (const [name, count] of Object.entries(data.bucket_counts || {})) {
        const trackCount = (data.bucket_track_counts || {})[name];
        const b = el("button", `chip-btn${rs.bucket === name ? " active" : ""}`, `${name.replace(/_/g, " ")} · ${count} fields · ${trackCount ?? "?"} tracks`);
        b.type = "button";
        b.addEventListener("click", () => {
          state.reconState.bucket = name;
          state.reconState.page = 1;
          $("recon-bucket-select").value = name;
          loadReconciliation();
        });
        bucketsEl.appendChild(b);
      }

      $("recon-bucket-select").value = rs.bucket;
      $("recon-field").value = rs.field;
      $("recon-confidence").value = rs.confidence;
      $("recon-page-info").textContent = `Page ${data.page} / ${data.total_pages}`;
      $("recon-prev").disabled = data.page <= 1;
      $("recon-next").disabled = data.page >= data.total_pages;

      const list = $("recon-list");
      clear(list);
      if (!data.items.length) {
        list.appendChild(el("div", "empty-state", "No field items match this filter."));
      } else {
        for (const it of data.items) list.appendChild(reconRow(it));
      }
      const note = staleNote(data);
      setStatus("recon-status", note, note ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("recon-status", `Reconciliation unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Organisation
  // ---------------------------------------------------------------------------------------------

  function drillOrganisation(stateKey) {
    state.orgState.state = stateKey || "";
    state.orgState.page = 1;
    switchView("organisation");
  }

  function renderOrganisationSummary(data) {
    const tiles = $("org-tiles");
    clear(tiles);
    const s = data.summary || {};
    const den = s.denominator || 0;
    const tile = (label, count) => {
      const card = el("div", "kpi kpi-static");
      card.append(el("span", "kpi-label", label), el("span", "kpi-val", `${count ?? "?"}`), el("span", "kpi-sub", `of ${den} tracks`));
      return card;
    };
    tiles.append(
      tile("Physical Source", s.physical_source),
      tile("Physical Vault", s.physical_vault),
      tile("Physical unknown", s.physical_unknown),
      tile("Correct parent placement", s.correct_parent_placement),
      tile("Correction needed", s.correction_needed),
      tile("Unknown placement", s.unknown_placement),
      tile("Classification eligible", s.classification_eligible),
      tile("Destination resolved", s.destination_resolved),
      tile("Already correct", s.already_correctly_placed)
    );
    const unavailable = el("div", "kpi kpi-static kpi-unavailable");
    unavailable.append(el("span", "kpi-label", "Live preflight ready"), el("span", "kpi-val", "unavailable"), el("span", "kpi-sub", "No live Drive check runs here"));
    tiles.appendChild(unavailable);
    const held = tile("Held (any reason)", s.held);
    tiles.appendChild(held);

    const box = $("org-quantities");
    clear(box);
    const defs = data.quantity_definitions || {};
    box.append(
      barRow("Correct parent placement", s.correct_parent_placement ?? 0, den, defs.correct_parent_placement),
      barRow("Correction needed", s.correction_needed ?? 0, den, defs.correction_needed),
      barRow("Unknown placement", s.unknown_placement ?? 0, den, defs.unknown_placement),
      barRow("Classification eligible", s.classification_eligible ?? 0, den, defs.classification_eligible),
      barRow("Destination resolved", s.destination_resolved ?? 0, den, defs.destination_resolved)
    );
    box.appendChild(el("p", "muted small", s.exclusivity_note || ""));

    const states = $("org-states");
    clear(states);
    const defs2 = data.state_definitions || {};
    for (const [key, def] of Object.entries(defs2)) {
      const count = (s.state_counts || {})[key] || 0;
      const chip = el("button", `chip-btn${state.orgState.state === key ? " active" : ""}`, `${def.label} (${count})`);
      chip.type = "button";
      chip.addEventListener("click", () => {
        state.orgState.state = state.orgState.state === key ? "" : key;
        state.orgState.page = 1;
        loadOrganisation();
      });
      states.appendChild(chip);
    }

    const holds = $("org-holds");
    clear(holds);
    const byReason = s.held_by_reason || {};
    const entries = Object.entries(byReason);
    holds.appendChild(el("h3", "", "Hold reasons (non-exclusive)"));
    if (!entries.length) holds.appendChild(el("div", "muted", "No holds recorded."));
    for (const [code, count] of entries) holds.appendChild(kvRow(code.replace(/_/g, " "), count));
    if (data.hold_definitions) {
      for (const [code, detail] of Object.entries(data.hold_definitions)) {
        if (byReason[code]) holds.appendChild(el("p", "muted small", `${code}: ${detail}`));
      }
    }
  }

  function organisationRow(it) {
    const card = el("div", "row-card row-clickable");
    const top = el("div", "row-top");
    top.append(el("span", "row-title", it.artist && it.title ? `${it.artist} — ${it.title}` : it.name));
    top.append(el("span", "pill pill-muted", STATE_LABELS[it.placement_state] || it.placement_state));
    card.append(
      top,
      el("div", "row-meta", `Physical: ${it.actual_folder || "not recorded"}${it.actual_subfolder ? ` / ${it.actual_subfolder}` : ""} · Intended: ${it.intended_parent_folder || "unresolved"} · Eligible: ${it.parent_routing_eligible_local ? "yes" : "no"}`)
    );
    if (it.holds && it.holds.length) {
      const chips = el("div", "chip-row chip-row-tight");
      for (const hold of it.holds) chips.appendChild(el("span", "chip-static", hold.code.replace(/_/g, " ")));
      card.appendChild(chips);
    }
    card.addEventListener("click", () => openTrackDetail(it.file_id));
    return card;
  }

  async function loadOrganisation() {
    if (!state.compatible) return;
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    const signal = controller.signal;
    showError("");
    setStatus("org-status", "Loading organisation snapshot…", "loading");
    try {
      const os = state.orgState;
      const params = new URLSearchParams({ scope: state.scope, page: String(os.page), page_size: String(PAGE_SIZE) });
      if (os.state) params.set("state", os.state);
      const data = await apiGet(`/api/v1/organisation?${params.toString()}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      renderOrganisationSummary(data);
      $("org-page-info").textContent = `Page ${data.page} / ${data.total_pages} · ${data.total} tracks in state filter`;
      $("org-prev").disabled = data.page <= 1;
      $("org-next").disabled = data.page >= data.total_pages;
      const list = $("org-list");
      clear(list);
      if (!data.items.length) list.appendChild(el("div", "empty-state", "No tracks in this placement state for the current scope."));
      for (const it of data.items) list.appendChild(organisationRow(it));
      const note = staleNote(data);
      setStatus("org-status", note, note ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("org-status", `Organisation unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Progress History
  // ---------------------------------------------------------------------------------------------

  function renderProgress(data) {
    const filesBox = $("progress-files");
    clear(filesBox);
    filesBox.appendChild(el("h2", "", "Authorised report files"));
    if (!data.files || !data.files.length) {
      filesBox.appendChild(el("div", "muted", "No dated report file was found. No history is invented."));
    } else {
      for (const f of data.files) {
        filesBox.appendChild(
          el("div", "row-card", `${f.file} · captured ${sliceUtc(f.capture_utc)}Z · denominator ${f.denominator ?? "unknown"} · ${f.scope} · ${f.environment.device || f.environment.cpu_arch || "environment not recorded"}`)
        );
      }
    }
    $("progress-notice").textContent = data.report_dir_supplied
      ? "Observations come only from dated report files. Charts show comparable observations only; single points are baselines, not trends. Current snapshot numbers stay on the Dashboard."
      : "No report directory was supplied to the server, so history cannot be read. Start the server with --report-dir to enable this view.";

    const seriesBox = $("progress-series");
    clear(seriesBox);
    destroyProgressCharts();
    const series = data.series || [];
    if (!series.length) {
      $("progress-empty").classList.remove("hidden");
    } else {
      $("progress-empty").classList.add("hidden");
    }
    series.forEach((s, index) => {
      const card = el("div", "card");
      const head = el("div", "row-top");
      head.append(el("h2", "", s.measure.replace(/_/g, " ")));
      head.append(el("span", "pill pill-muted", s.chartable ? "comparable series" : "baseline only"));
      card.appendChild(head);
      card.appendChild(el("p", "card-sub", `${s.definition} Denominator: ${s.denominator ?? "unknown"} · Scope: ${s.scope}`));
      const points = s.points || [];
      const list = el("div", "kv-list");
      for (const p of points) {
        list.appendChild(kvRow(`${sliceUtc(p.capture_utc)}Z · ${p.app_version || "app ?"} · engine ${p.engine_version || "?"}`, `${p.value}s`));
      }
      card.appendChild(list);
      if (s.chartable && typeof window.Chart === "function") {
        const canvasId = `chart-progress-${index}`;
        const wrap = el("div", "chart-wrap chart-sm");
        const canvas = el("canvas");
        canvas.id = canvasId;
        wrap.appendChild(canvas);
        card.appendChild(wrap);
        try {
          const chart = new window.Chart(canvas, {
            type: "line",
            data: {
              labels: points.map((p) => sliceUtc(p.capture_utc)),
              datasets: [{ label: s.measure.replace(/_/g, " "), data: points.map((p) => p.value), borderColor: "#58a6ff", backgroundColor: "rgba(88,166,255,0.25)", tension: 0.2, fill: false }],
            },
            options: { responsive: true, maintainAspectRatio: false, plugins: { legend: chartTheme.legend }, scales: { x: chartTheme.x, y: chartTheme.y } },
          });
          state.charts.progress.push(chart);
        } catch (err) {
          card.appendChild(el("div", "chart-fallback", `Chart failed: ${err.message}. Values are listed above.`));
        }
      } else if (s.chartable) {
        card.appendChild(el("div", "chart-fallback", "Chart unavailable. Values are listed above."));
      } else {
        card.appendChild(el("p", "muted small", "One observation only. Shown as a labelled baseline; no trend is claimed."));
      }
      seriesBox.appendChild(card);
    });

    const disc = $("progress-discontinuities");
    clear(disc);
    disc.appendChild(el("h2", "", "Discontinuities and notes"));
    const items = (data.discontinuities || []).concat((data.notes || []).map((n) => ({ reason: "note", detail: n })));
    if (!items.length) disc.appendChild(el("div", "muted", "No discontinuity is recorded for these observations."));
    for (const d of items) disc.appendChild(el("div", "row-card", `${d.reason.replace(/_/g, " ")}: ${d.detail}`));
  }

  async function loadProgressHistory() {
    if (!state.compatible) return;
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    showError("");
    setStatus("progress-status", "Loading dated report history…", "loading");
    try {
      const data = await apiGet("/api/v1/progress-history", { signal: controller.signal });
      if (controller.signal.aborted) return;
      renderProgress(data);
      setStatus("progress-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("progress-status", `Progress history unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Engine
  // ---------------------------------------------------------------------------------------------

  function renderEngine(health, hist, act) {
    const hc = $("engine-health-card");
    clear(hc);
    hc.appendChild(el("h2", "", "Runtime"));
    hc.append(
      kvRow("App version", health.app_version),
      kvRow("Engine version", health.engine_version),
      kvRow("API contract", health.api_version),
      kvRow("Schema", health.schema_version ?? "unknown"),
      kvRow("DB identity", health.db_identity),
      kvRow("Status", health.status),
      kvRow("Checked", `${sliceUtc(health.checked_utc)}Z`)
    );
    if (health.snapshot_cache && health.snapshot_cache.current) {
      const c = health.snapshot_cache.current;
      hc.appendChild(kvRow("Snapshot", `${c.track_count} tracks · build ${c.build_ms} ms · as of ${sliceUtc(c.as_of_utc)}Z`));
    }

    const list = $("engine-history-list");
    clear(list);
    if (!hist.has_history) {
      $("history-empty").classList.remove("hidden");
      $("history-chart-wrap").classList.add("hidden");
    } else {
      $("history-empty").classList.add("hidden");
      for (const s of hist.snapshots) {
        list.appendChild(kvRow(`${s.kind} ${s.run_id} · ${sliceUtc(s.timestamp_utc)}Z`, `${s.metric_label}: ${s.value}${s.denominator ? ` / ${s.denominator}` : ""} (${s.status})`));
      }
      if (typeof window.Chart === "function" && $("chart-history")) {
        try {
          destroyChart("history");
          state.charts.history = new window.Chart($("chart-history"), {
            type: "line",
            data: {
              labels: hist.snapshots.map((s) => sliceUtc(s.timestamp_utc || s.run_id)),
              datasets: [{ label: "Recorded run items", data: hist.snapshots.map((s) => s.value), borderColor: "#58a6ff", tension: 0.2 }],
            },
            options: { responsive: true, maintainAspectRatio: false, plugins: { legend: chartTheme.legend }, scales: { x: chartTheme.x, y: chartTheme.y } },
          });
        } catch (err) {
          chartFallback("history-chart-fallback", `History chart failed: ${err.message}`, ["Recorded runs are listed above."]);
        }
      }
    }

    const pc = $("engine-providers-card");
    clear(pc);
    pc.appendChild(el("h2", "", "Recorded provider metrics"));
    const entries = Object.entries(act.provider_metrics || {});
    if (!entries.length) pc.appendChild(el("div", "muted", "No provider metrics recorded in this database."));
    for (const [prov, metrics] of entries) pc.appendChild(kvRow(prov, JSON.stringify(metrics)));

    const caps = $("engine-caps-card");
    clear(caps);
    caps.appendChild(el("h2", "", "Capabilities (read-only boundary)"));
    for (const [k, v] of Object.entries(health.capabilities || {})) caps.appendChild(kvRow(k, String(v)));
  }

  async function loadEngine() {
    if (!state.compatible) return;
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    showError("");
    setStatus("engine-status", "Loading engine information…", "loading");
    try {
      const [health, hist, act] = await Promise.all([
        apiGet("/api/v1/health", { signal: controller.signal, timeoutMs: 10000 }),
        apiGet("/api/v1/history", { signal: controller.signal }),
        apiGet("/api/v1/activity", { signal: controller.signal }),
      ]);
      if (controller.signal.aborted) return;
      renderEngine(health, hist, act);
      setStatus("engine-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("engine-status", `Engine information unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Activity
  // ---------------------------------------------------------------------------------------------

  function operationCard(op) {
    const card = el("div", "row-card");
    const top = el("div", "row-top");
    top.append(el("span", "row-title", op.label || op.operation || "operation"));
    const cls = op.state === "running" ? "pill-green" : op.state === "stalled" ? "pill-amber" : op.state === "failed" ? "pill-red" : "pill-muted";
    top.append(el("span", `pill ${cls}`, String(op.state || "unknown").toUpperCase()));
    if (op.stalled) top.append(el("span", "pill pill-amber", "STALLED"));
    card.appendChild(top);
    const stage = op.stage ? `${op.stage} ${op.stage_processed ?? "?"}${op.stage_total ? `/${op.stage_total}` : " (total unknown)"}` : "stage not reported";
    card.appendChild(el("div", "row-meta", `${stage} · processed ${op.processed ?? "?"}${op.total ? `/${op.total}` : " (total unknown)"} · ${op.percent === null || op.percent === undefined ? "percent unknown" : `${op.percent}%`}`));
    card.appendChild(
      el("div", "row-meta", `heartbeat ${op.heartbeat_age_seconds === null || op.heartbeat_age_seconds === undefined ? "unknown" : `${op.heartbeat_age_seconds}s ago`} · rate ${op.rate_per_second === null || op.rate_per_second === undefined ? "unknown" : `${op.rate_per_second}/s`} · ETA ${op.eta_seconds === null || op.eta_seconds === undefined ? "unknown" : `${op.eta_seconds}s`}`)
    );
    if (op.refusal_reason) card.appendChild(el("div", "row-meta row-hold", `Refused: ${op.refusal_reason}`));
    for (const msg of op.messages || []) card.appendChild(el("div", "row-meta", msg));
    return card;
  }

  async function loadActivity() {
    if (!state.compatible) return;
    setStatus("activity-status", "Loading activity…", "loading");
    try {
      const act = await apiGet("/api/v1/activity", { timeoutMs: 10000 });
      const tele = $("activity-telemetry");
      clear(tele);
      tele.append(
        kvRow("App snapshot", (act.telemetry || {}).app_snapshot || "unknown"),
        kvRow("Engine live progress", (act.telemetry || {}).engine_live_progress || "unknown"),
        kvRow("Persisted runs", (act.telemetry || {}).persisted_runs || "unknown"),
        kvRow("Latest completion", act.persisted && act.persisted.latest_completion_utc ? `${sliceUtc(act.persisted.latest_completion_utc)}Z` : "none recorded"),
        kvRow("Latest error", act.persisted && act.persisted.latest_error ? `${act.persisted.latest_error} (${sliceUtc(act.persisted.latest_error_utc)}Z)` : "none recorded")
      );

      const liveCard = $("activity-live");
      clear(liveCard);
      const live = act.live || {};
      liveCard.appendChild(el("h2", "", `Live engine operations (${live.active_count ?? 0} active)`));
      if (!live.available) {
        liveCard.appendChild(el("div", "muted", live.unavailable_reason || "Live telemetry directory not present. This is not zero activity."));
      } else if (!live.operations || !live.operations.length) {
        liveCard.appendChild(el("div", "muted", "No active or recent live operation is recorded."));
      } else {
        for (const op of live.operations) liveCard.appendChild(operationCard(op));
      }

      const runsCard = $("activity-runs");
      clear(runsCard);
      runsCard.appendChild(el("h2", "", "Persisted historical runs"));
      const runs = (act.persisted && act.persisted.runs) || [];
      if (!runs.length) runsCard.appendChild(el("div", "muted", "No persisted runs recorded."));
      for (const r of runs) runsCard.appendChild(kvRow(`${r.table} · ${r.run_id}`, `${r.normalized_state} (${r.raw_status}) · ${sliceUtc(r.timestamp_utc)}Z`));
      setStatus("activity-status", act.note || "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("activity-status", `Activity unavailable: ${err.message}`, "error");
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Sheet and Info
  // ---------------------------------------------------------------------------------------------

  async function loadSheet() {
    if (!state.compatible) return;
    setStatus("sheet-status", "Loading sheet status…", "loading");
    try {
      const s = await apiGet("/api/v1/sheet-status");
      const box = $("sheet-content");
      clear(box);
      box.append(el("h2", "", "Google Sheets sync status"));
      box.appendChild(el("p", "card-sub", s.availability_note));
      box.appendChild(kvRow("Live Sheet read", s.live_sheet_read_available ? "available" : "unavailable"));
      box.appendChild(kvRow("Recorded Sheet manifests", JSON.stringify(s.recorded_sheet_manifest_counts || {})));
      box.appendChild(kvRow("Local exports", s.recent_local_exports_count ?? "unavailable"));
      setStatus("sheet-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("sheet-status", `Sheet status unavailable: ${err.message}`, "error");
    }
  }

  async function loadSettings() {
    if (!state.compatible) return;
    setStatus("settings-status", "Loading runtime info…", "loading");
    try {
      const [h, g] = await Promise.all([apiGet("/api/v1/health", { timeoutMs: 10000 }), apiGet("/api/v1/glossary")]);
      const rt = $("settings-runtime");
      clear(rt);
      rt.appendChild(el("h2", "", "Sanitized runtime information"));
      rt.append(
        kvRow("App version", h.app_version),
        kvRow("Engine version", h.engine_version),
        kvRow("DB identity", h.db_identity),
        kvRow("Schema version", String(h.schema_version ?? "unknown")),
        kvRow("Mode", "Strictly read-only, loopback only")
      );
      const gl = $("settings-glossary");
      clear(gl);
      gl.appendChild(el("h2", "", "Metric glossary"));
      for (const item of g.glossary || []) {
        const card = el("div", "row-card");
        card.append(el("div", "row-title", item.term), el("div", "row-meta", item.definition));
        gl.appendChild(card);
      }
      gl.appendChild(el("h2", "", "Compatibility"));
      for (const [k, v] of Object.entries(g.compatibility_matrix || {})) gl.appendChild(kvRow(k, v));
      setStatus("settings-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("settings-status", `Runtime info unavailable: ${err.message}`, "error");
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Move Review & Approval (v0.3.0)
  // ---------------------------------------------------------------------------------------------

  const MR_STATUS_META = {
    ready: { label: "Ready", pill: "pill-blue" },
    missing_folder: { label: "Missing folder", pill: "pill-amber" },
    approved: { label: "Approved", pill: "pill-green" },
    rejected: { label: "Rejected", pill: "pill-red" },
    deferred: { label: "Deferred", pill: "pill-muted" },
    stale: { label: "Stale — re-review", pill: "pill-amber" },
    corrected: { label: "Corrected — review", pill: "pill-blue" },
    already_correct: { label: "Already correct", pill: "pill-green" },
    held: { label: "Held", pill: "pill-amber" },
    executing: { label: "Executing", pill: "pill-blue" },
    moved: { label: "Moved", pill: "pill-green" },
    failed: { label: "Failed", pill: "pill-red" },
    unknown_outcome: { label: "Unknown — reconcile", pill: "pill-red" },
    unknown: { label: "Unknown", pill: "pill-muted" },
  };

  function mrStatusMeta(st) {
    return MR_STATUS_META[st] || { label: st || "unknown", pill: "pill-muted" };
  }

  function mrSwitchSubtab(tab) {
    state.mrSubtab = tab;
    document.querySelectorAll("[data-mr-tab]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mrTab === tab);
    });
    for (const name of ["candidates", "queue", "history"]) {
      const panel = $(`mr-panel-${name}`);
      if (panel) panel.classList.toggle("hidden", name !== tab);
    }
    updateBatchTrayVisibility();
    if (tab === "queue") loadMoveReviewQueue();
    if (tab === "history") loadMoveReviewHistoryAndExports();
  }

  function updateBatchTrayVisibility() {
    const tray = $("mr-batch-tray");
    if (!tray) return;
    const show = state.view === "move-review" && state.mrSubtab === "candidates" && state.mrSelected.size > 0;
    tray.classList.toggle("hidden", !show);
    const totalSel = state.mrSelected.size;
    const pageIds = (state.mrLastData && state.mrLastData.page_file_ids) || [];
    let onPage = 0;
    for (const id of pageIds) {
      if (state.mrSelected.has(id)) onPage += 1;
    }
    const offPage = Math.max(0, totalSel - onPage);
    const summaryText = totalSel
      ? `${totalSel} selected (${onPage} on this page${offPage ? `, ${offPage} on other pages/filters` : ""}) · Selection is not authorization`
      : "0 selected · Checkbox selection is not authorization";
    const sumNode = $("mr-selection-summary");
    if (sumNode) sumNode.textContent = summaryText;
    const trayCount = $("mr-tray-count");
    if (trayCount) trayCount.textContent = `${totalSel} track${totalSel === 1 ? "" : "s"} selected`;
    const trayNote = $("mr-tray-note");
    if (trayNote) {
      trayNote.textContent = offPage
        ? `Includes ${offPage} outside current page/filter · Selection is not authorization`
        : "Checkbox selection is not authorization";
    }
    const disabled = !state.reviewWritesEnabled || state.mrBusy;
    for (const bid of ["mr-tray-approve", "mr-tray-reject", "mr-tray-defer", "mr-tray-undo"]) {
      const b = $(bid);
      if (b) b.disabled = disabled;
    }
  }

  function mrPopulateSelect(selectId, values, emptyLabel, currentValue) {
    const sel = $(selectId);
    if (!sel) return;
    clear(sel);
    const def = el("option", "", emptyLabel);
    def.value = "";
    sel.appendChild(def);
    for (const v of values || []) {
      const opt = el("option", "", v);
      opt.value = v;
      sel.appendChild(opt);
    }
    sel.value = currentValue || "";
  }

  function mrSyncTaxonomyDropdowns() {
    const parents = (state.mrTaxonomy && state.mrTaxonomy.parents) || [];
    mrPopulateSelect("mr-correct-parent", parents, "None / unknown (do not invent)", $("mr-correct-parent") ? $("mr-correct-parent").value : "");
    mrUpdateSubgenreDropdown();
  }

  function mrUpdateSubgenreDropdown() {
    const parentVal = $("mr-correct-parent") ? $("mr-correct-parent").value : "";
    const byParent = (state.mrTaxonomy && state.mrTaxonomy.subgenres_by_parent) || {};
    const subs = parentVal ? (byParent[parentVal] || []) : [];
    mrPopulateSelect("mr-correct-subgenre", subs, parentVal ? "None (parent-only)" : "Select a parent genre first", "");
  }

  function mrQueryParams(extra) {
    const f = state.mrFilters;
    const params = new URLSearchParams();
    params.set("page", String(state.mrPage));
    params.set("page_size", String(state.mrPageSize));
    params.set("sort", f.sort || "destination");
    params.set("order", f.order || "asc");
    if (f.q) params.set("q", f.q);
    if (f.status) params.set("status", f.status);
    if (f.routeScope) params.set("route_scope", f.routeScope);
    if (f.proposedGenre) params.set("proposed_genre", f.proposedGenre);
    if (f.currentGenre) params.set("current_genre", f.currentGenre);
    if (f.confidence) params.set("confidence", f.confidence);
    if (f.provider) params.set("provider", f.provider);
    if (f.missingFolder) params.set("missing_folder", f.missingFolder);
    if (extra) {
      for (const [k, v] of Object.entries(extra)) params.set(k, String(v));
    }
    return params.toString();
  }

  function mrRenderCandidateCard(row) {
    const selected = state.mrSelected.has(row.file_id);
    const card = el("div", `row-card mr-card${selected ? " mr-card-selected" : ""}`);
    card.dataset.fileId = row.file_id;

    const head = el("div", "mr-card-head");
    const chkWrap = el("label", "mr-checkbox-wrap");
    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.className = "mr-checkbox";
    chk.checked = selected;
    chk.setAttribute("aria-label", `Select ${row.name || row.file_id}`);
    chk.addEventListener("change", () => {
      if (chk.checked) state.mrSelected.add(row.file_id);
      else state.mrSelected.delete(row.file_id);
      card.classList.toggle("mr-card-selected", chk.checked);
      updateBatchTrayVisibility();
    });
    chkWrap.appendChild(chk);

    const main = el("div", "mr-card-main");
    const top = el("div", "row-top");
    const displayTitle = row.artist && row.title ? `${row.artist} — ${row.title}` : (row.title || row.name || row.file_id);
    top.appendChild(el("span", "row-title", displayTitle));
    const sm = mrStatusMeta(row.effective_status);
    top.appendChild(el("span", `pill ${sm.pill}`, sm.label));
    main.appendChild(top);

    const subMeta = el("div", "row-meta");
    if (row.name) subMeta.appendChild(el("span", "", `File: ${row.name}`));
    if (row.mix_version) subMeta.appendChild(el("span", "pill pill-muted", `Mix: ${row.mix_version}`));
    subMeta.appendChild(el("span", "", `ID: ${row.file_id.length > 14 ? `${row.file_id.slice(0, 6)}…${row.file_id.slice(-4)}` : row.file_id}`));
    main.appendChild(subMeta);

    const routeLine = el("div", "mr-route-line");
    routeLine.appendChild(el("span", "", row.current_path || "Unknown/"));
    if (row.destination_path) {
      routeLine.appendChild(el("span", "mr-route-arrow", "→"));
      routeLine.appendChild(el("strong", "", row.destination_path));
      if (row.proposed_subgenre) routeLine.appendChild(el("span", "muted small", ` (subgenre: ${row.proposed_subgenre})`));
    } else if (row.proposed_parent) {
      routeLine.appendChild(el("span", "mr-route-arrow", "→"));
      routeLine.appendChild(el("strong", "", `Vault/${row.proposed_parent}/`));
    }
    if (row.missing_folder) routeLine.appendChild(el("span", "pill pill-amber", "MISSING FOLDER"));
    if (row.is_nested_correct) routeLine.appendChild(el("span", "pill pill-green", "NESTED PRESERVED"));
    main.appendChild(routeLine);

    const chips = el("div", "chip-row chip-row-tight");
    if (row.route_kind && row.route_kind !== "none") {
      chips.appendChild(el("span", "chip-static", row.route_kind === "vault_correction" ? "Vault correction" : "Source → Vault"));
    }
    if (row.genre_confidence) {
      const cPill = row.genre_confidence === "HIGH" ? "pill-green" : row.genre_confidence === "MEDIUM" ? "pill-amber" : "pill-muted";
      chips.appendChild(el("span", `pill ${cPill}`, `${row.genre_confidence} conf`));
    }
    if (row.genre_source_families && row.genre_source_families.length) {
      chips.appendChild(el("span", "chip-static", `Source: ${row.genre_source_families.join(", ")}`));
    }
    if (row.genre_evidence_kind) {
      chips.appendChild(el("span", "chip-static", `Lineage: ${row.genre_evidence_kind}`));
    }
    if (row.identity_status) {
      chips.appendChild(el("span", "chip-static", `Identity: ${row.identity_status}`));
    }
    if (row.bpm) chips.appendChild(el("span", "chip-static", `${row.bpm} BPM`));
    if (row.key) chips.appendChild(el("span", "chip-static", `Key ${row.key}`));
    if (row.manual && row.manual.manual_locked) {
      chips.appendChild(el("span", "pill pill-blue", `Locked: ${row.manual.locked_genre || row.manual.locked_subgenre}`));
    }
    main.appendChild(chips);

    if (row.blockers && row.blockers.length) {
      const bText = row.blockers.map((b) => `${b.code}: ${b.detail}`).join(" | ");
      main.appendChild(el("div", "row-meta row-hold", `Blocker: ${bText}`));
    }
    if (row.review && row.review.stale && row.review.stale_reasons && row.review.stale_reasons.length) {
      main.appendChild(el("div", "row-meta row-hold", `Re-review needed: ${row.review.stale_reasons.join(", ")}`));
    }
    if (row.effective_status === "rejected" && row.review) {
      const cat = row.review.rejection_category ? `[${row.review.rejection_category}] ` : "";
      const note = row.review.reason ? row.review.reason : "Blocked across Local & CLI for this proposal";
      main.appendChild(el("div", "row-meta row-hold", `Rejected: ${cat}${note}`));
    }

    head.append(chkWrap, main);
    card.appendChild(head);

    const actions = el("div", "mr-card-actions");
    const canWrite = state.reviewWritesEnabled && !state.mrBusy;
    if (row.reviewable && row.effective_status !== "approved") {
      const bApp = el("button", "btn-primary btn-sm", "Approve");
      bApp.type = "button";
      bApp.disabled = !canWrite;
      bApp.addEventListener("click", () => mrSubmitAction([row.file_id], "approve"));
      actions.appendChild(bApp);
    }
    if (row.reviewable || row.effective_status === "approved") {
      const bRej = el("button", "btn-danger btn-sm", "Mark Incorrect");
      bRej.type = "button";
      bRej.disabled = !canWrite;
      bRej.addEventListener("click", () => mrOpenRejectModal([row]));
      actions.appendChild(bRej);

      const bDef = el("button", "btn-secondary btn-sm", "Defer");
      bDef.type = "button";
      bDef.disabled = !canWrite;
      bDef.addEventListener("click", () => mrSubmitAction([row.file_id], "defer"));
      actions.appendChild(bDef);
    }
    if (row.review && row.review.stored_status && row.review.stored_status !== "reopened") {
      const bUndo = el("button", "btn-secondary btn-sm", "Undo / Reopen");
      bUndo.type = "button";
      bUndo.disabled = !canWrite;
      bUndo.addEventListener("click", () => mrSubmitAction([row.file_id], "reopen"));
      actions.appendChild(bUndo);
    }
    const bDet = el("button", "btn-secondary btn-sm", "Details");
    bDet.type = "button";
    bDet.addEventListener("click", () => mrOpenRowDetail(row));
    actions.appendChild(bDet);

    if (row.drive_url) {
      const lnk = el("a", "mr-drive-link", "Open in Drive");
      lnk.href = row.drive_url;
      lnk.target = "_blank";
      lnk.rel = "noopener noreferrer";
      actions.appendChild(lnk);
    }

    card.appendChild(actions);
    return card;
  }

  function mrOpenRowDetail(row) {
    $("detail-title").textContent = row.name || row.file_id;
    const body = $("detail-body");
    clear(body);
    body.appendChild(el("h3", "", "Exact identity & proposal"));
    body.append(
      kvRow("Exact File ID", row.file_id),
      kvRow("Filename", row.name),
      kvRow("Artist / Title", `${row.artist || "—"} / ${row.title || "—"}`),
      kvRow("Mix / Version", row.mix_version || "original / unspecified"),
      kvRow("Content Version", row.content_version || "unknown"),
      kvRow("Membership / Route", `${row.membership_role} · ${row.route_kind}`),
      kvRow("Current Path", row.current_path),
      kvRow("Proposed Destination", row.destination_path || "none"),
      kvRow("Proposed Parent / Subgenre", `${row.proposed_parent || "—"} / ${row.proposed_subgenre || "(optional/none)"}`),
      kvRow("BPM / Key", `${row.bpm || "unknown"} / ${row.key || "unknown"}`),
      kvRow("Engine Bucket / Status", `${row.engine_bucket} / ${row.effective_status}`),
      kvRow("Blocked in Engine", row.blocked_in_engine ? "YES (active persistent rejection)" : "no")
    );
    body.appendChild(el("h3", "", "Evidence lineage & digests"));
    body.append(
      kvRow("Genre Confidence", row.genre_confidence || "unknown"),
      kvRow("Evidence Lineage", row.genre_evidence_kind || "unknown"),
      kvRow("Provider Families", (row.genre_source_families || []).join(", ") || "none"),
      kvRow("Identity Verification", row.identity_status || "unknown"),
      kvRow("Proposal Digest", row.proposal_digest || "—"),
      kvRow("Decision Digest", row.decision_digest || "(offline local preview)"),
      kvRow("Evidence Digest", row.evidence_digest || "—")
    );
    if (row.candidates_summary && row.candidates_summary.length) {
      body.appendChild(el("h3", "", "Stored candidate evidence"));
      for (const c of row.candidates_summary) {
        body.appendChild(
          kvRow(
            `${c.provider} (${c.source_family})`,
            `${(c.genres || []).join(", ") || "—"} · ${c.verification || "—"}`
          )
        );
      }
    }
    if (row.blockers && row.blockers.length) {
      body.appendChild(el("h3", "", "Engine blockers"));
      for (const b of row.blockers) body.appendChild(kvRow(b.code, b.detail));
    }
    if (row.review && row.review.history && row.review.history.length) {
      body.appendChild(el("h3", "", `Review audit history (${row.review.history_count})`));
      for (const h of row.review.history) {
        body.appendChild(
          kvRow(
            `${sliceUtc(h.utc)}Z · ${h.action}`,
            `${h.previous_status || "none"} → ${h.new_status}${h.reason ? ` (${h.reason})` : ""}`
          )
        );
      }
    }
    if (row.drive_url) {
      const lnk = el("a", "mr-drive-link mr-top-gap", "Open file in Google Drive");
      lnk.href = row.drive_url;
      lnk.target = "_blank";
      lnk.rel = "noopener noreferrer";
      body.appendChild(lnk);
    }
    $("detail-modal").classList.remove("hidden");
  }

  function mrRenderMoveReview(data) {
    state.mrLastData = data;
    const caps = data.capabilities || {};
    state.mrTaxonomy = caps.taxonomy || state.mrTaxonomy;
    mrSyncTaxonomyDropdowns();

    const pill = $("mr-mode-pill");
    if (pill) {
      if (caps.live_execution_ready) {
        pill.textContent = "GUARDED LIVE READY";
        pill.className = "pill pill-amber";
      } else if (caps.review_writes_enabled) {
        pill.textContent = "REVIEW WRITES · PREVIEW ONLY";
        pill.className = "pill pill-blue";
      } else {
        pill.textContent = "READ-ONLY PREVIEW";
        pill.className = "pill pill-green";
      }
    }
    const refBtn = $("mr-btn-refresh-live");
    if (refBtn) refBtn.disabled = !caps.live_transports_connected || !caps.review_writes_enabled;

    const prov = $("mr-provenance");
    if (prov) {
      const ep = data.engine_partition_counts || {};
      const recBadge = data.partitions_reconciled ? "reconciled" : "check mismatch";
      prov.textContent =
        `${data.source_label} · ${data.is_live ? "LIVE" : "CACHED/LOCAL"} · ` +
        `Refreshed ${sliceUtc(data.refreshed_utc)}Z · ` +
        `${data.unique_file_ids} unique IDs (${recBadge}: ` +
        `ready ${ep.ready || 0}, deferred ${ep.deferred || 0}, missing-folder ${ep.missing_folder || 0}, ` +
        `already-correct ${ep.already_correct || 0}, held ${ep.held || 0}, unknown ${ep.unknown || 0})`;
    }

    const notice = $("mr-notice");
    if (notice) {
      if (!caps.review_writes_enabled) {
        notice.textContent =
          "Read-only mode: you can inspect, search, filter, and select candidates, but saving approvals/rejections requires starting with --enable-review-writes.";
        notice.classList.remove("hidden");
      } else if (!caps.live_execution_ready && caps.live_blocker) {
        notice.textContent = `Preview/export-only execution mode: ${caps.live_blocker}`;
        notice.classList.remove("hidden");
      } else {
        notice.classList.add("hidden");
      }
    }

    const qTab = $("mr-tab-queue");
    if (qTab) qTab.textContent = `Approved Queue (${data.approved_queue_count || 0})`;

    // KPI summary cards (exact-ID mutually exclusive totals)
    const kpis = $("mr-summary-kpis");
    clear(kpis);
    const es = data.effective_status_counts || {};
    const ep = data.engine_partition_counts || {};
    const kpiSpecs = [
      { label: "Total Unique IDs", val: data.unique_file_ids, sub: "Source + Vault union", st: "" },
      { label: "Ready to Review", val: es.ready || 0, sub: `Deferred: ${es.deferred || 0}`, st: "ready" },
      { label: "Missing Folder", val: es.missing_folder || 0, sub: `${(data.proposed_folders || []).length} proposed folder(s)`, st: "missing_folder" },
      { label: "Approved Queue", val: es.approved || 0, sub: "Awaiting explicit execute", st: "approved" },
      { label: "Rejected (Blocked)", val: es.rejected || 0, sub: "Blocks Local & CLI", st: "rejected" },
      { label: "Already Correct", val: ep.already_correct || 0, sub: "Nested preserved", st: "already_correct" },
      { label: "Held / Blocked", val: ep.held || 0, sub: `Stale: ${es.stale || 0}`, st: "held" },
      { label: "Moved / Failed", val: `${es.moved || 0} / ${es.failed || 0}`, sub: `Unknown: ${es.unknown_outcome || 0}`, st: "moved" },
    ];
    for (const k of kpiSpecs) {
      const btn = el("button", "kpi");
      btn.type = "button";
      btn.append(el("span", "kpi-label", k.label), el("span", "kpi-val", String(k.val)), el("span", "kpi-sub", k.sub));
      btn.addEventListener("click", () => {
        state.mrFilters.status = k.st;
        state.mrPage = 1;
        loadMoveReview();
      });
      kpis.appendChild(btn);
    }

    // Status filter chips
    const chips = $("mr-status-chips");
    clear(chips);
    const chipOrder = [
      ["", `All (${data.unique_file_ids})`],
      ["ready", `Ready (${es.ready || 0})`],
      ["missing_folder", `Missing folder (${es.missing_folder || 0})`],
      ["approved", `Approved (${es.approved || 0})`],
      ["rejected", `Rejected (${es.rejected || 0})`],
      ["deferred", `Deferred (${es.deferred || 0})`],
      ["stale", `Stale (${es.stale || 0})`],
      ["corrected", `Corrected (${es.corrected || 0})`],
      ["already_correct", `Already correct (${es.already_correct || 0})`],
      ["held", `Held (${es.held || 0})`],
      ["moved", `Moved (${es.moved || 0})`],
      ["failed", `Failed (${es.failed || 0})`],
      ["unknown_outcome", `Unknown outcome (${es.unknown_outcome || 0})`],
    ];
    for (const [val, label] of chipOrder) {
      const b = el("button", `chip-btn${state.mrFilters.status === val ? " active" : ""}`, label);
      b.type = "button";
      b.addEventListener("click", () => {
        state.mrFilters.status = val;
        state.mrPage = 1;
        loadMoveReview();
      });
      chips.appendChild(b);
    }

    // Facet dropdowns
    const facets = data.facets || {};
    mrPopulateSelect("mr-proposed-genre", facets.proposed_genres, "All proposed genres", state.mrFilters.proposedGenre);
    mrPopulateSelect("mr-current-genre", facets.current_folders, "All current folders", state.mrFilters.currentGenre);
    mrPopulateSelect("mr-provider", facets.providers, "All sources/providers", state.mrFilters.provider);

    // Candidate list (grouped by destination when sort === "destination")
    const list = $("mr-list");
    clear(list);
    const items = data.items || [];
    if (!items.length) {
      list.appendChild(el("div", "empty-state", "No tracks match the current Move Review filters."));
    } else {
      let lastGroup = null;
      const groupByDest = state.mrFilters.sort === "destination";
      for (const row of items) {
        if (groupByDest) {
          const grp = row.destination_path || "(No proposed destination)";
          if (grp !== lastGroup) {
            lastGroup = grp;
            const gh = el("div", "mr-group-header");
            gh.append(
              el("span", "", grp),
              el("span", "muted small", row.missing_folder ? "Missing folder proposal" : "Destination group")
            );
            list.appendChild(gh);
          }
        }
        list.appendChild(mrRenderCandidateCard(row));
      }
    }

    $("mr-page-info").textContent = `Page ${data.page} of ${data.total_pages} (${data.total} matching of ${data.unique_file_ids})`;
    $("mr-prev").disabled = data.page <= 1;
    $("mr-next").disabled = data.page >= data.total_pages;
    const selPageBtn = $("mr-select-page");
    if (selPageBtn) selPageBtn.textContent = `Select page (${items.length} visible)`;
    const selMatchBtn = $("mr-select-matching");
    if (selMatchBtn) selMatchBtn.textContent = `Select all matching (${data.total})`;
    updateBatchTrayVisibility();
  }

  async function loadMoveReview(opts) {
    if (!state.compatible) return;
    const options = opts || {};
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    showError("");
    setStatus("mr-status", "Loading Move Review candidate pool…", "loading");
    try {
      const qs = mrQueryParams(options.refreshLive ? { refresh_live: "true" } : null);
      const data = await apiGet(`/api/v1/move-review/candidates?${qs}`, {
        signal: controller.signal,
        timeoutMs: COLD_TIMEOUT_MS,
      });
      if (controller.signal.aborted) return;
      mrRenderMoveReview(data);
      setStatus("mr-status", staleNote(data), data.data_stale ? "warn" : "");
      if (state.mrSubtab === "queue") await loadMoveReviewQueue();
      if (state.mrSubtab === "history") await loadMoveReviewHistoryAndExports();
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("mr-status", `Move Review load failed: ${err.message}`, "error");
      showError(err.message);
    }
  }

  async function mrSubmitAction(fileIds, action, extra) {
    if (!state.reviewWritesEnabled || state.mrBusy) return;
    if (!fileIds || !fileIds.length) return;
    state.mrBusy = true;
    updateBatchTrayVisibility();
    setStatus("mr-status", `Saving ${action} for ${fileIds.length} track(s)…`, "loading");
    try {
      const payload = Object.assign({ file_ids: fileIds, action }, extra || {});
      const res = await apiPost("/api/v1/move-review/actions", payload);
      const skipNote = res.skipped && res.skipped.length ? ` (${res.skipped.length} skipped as ineligible)` : "";
      setStatus("mr-status", `Saved ${res.action} for ${res.updated_count} track(s)${skipNote}.`, "");
      await loadMoveReview();
    } catch (err) {
      setStatus("mr-status", `Review action failed: ${err.message}`, "error");
    } finally {
      state.mrBusy = false;
      updateBatchTrayVisibility();
    }
  }

  function mrOpenRejectModal(rows) {
    state.mrRejectTargets = rows || [];
    state.mrPendingCorrectionHash = "";
    const sum = $("mr-reject-summary");
    if (rows.length === 1) {
      const r = rows[0];
      sum.textContent = `Rejecting proposal "${r.proposed_parent || "none"}" for ${r.name || r.file_id}. Reason is optional; rejection persists across refreshes/replans and blocks both Local and CLI.`;
    } else {
      sum.textContent = `Rejecting current parent proposals for ${rows.length} selected tracks. Reason is optional; no replacement metadata is invented.`;
    }
    $("mr-reject-category").value = "";
    $("mr-reject-reason").value = "";
    $("mr-correct-parent").value = "";
    mrUpdateSubgenreDropdown();
    const prevBtn = $("mr-correct-preview-btn");
    if (prevBtn) prevBtn.classList.toggle("hidden", rows.length !== 1);
    const prevBox = $("mr-correct-preview-box");
    if (prevBox) {
      clear(prevBox);
      prevBox.classList.add("hidden");
    }
    $("mr-reject-modal").classList.remove("hidden");
  }

  function mrCloseRejectModal() {
    $("mr-reject-modal").classList.add("hidden");
    state.mrRejectTargets = [];
    state.mrPendingCorrectionHash = "";
  }

  async function mrPreviewManualCorrection() {
    if (state.mrRejectTargets.length !== 1) return;
    const row = state.mrRejectTargets[0];
    const parent = $("mr-correct-parent").value;
    const sub = $("mr-correct-subgenre").value;
    const box = $("mr-correct-preview-box");
    clear(box);
    box.classList.remove("hidden");
    if (!parent && !sub) {
      box.appendChild(el("div", "alert alert-amber", "Choose a canonical parent genre (and optional subgenre) before previewing a manual lock."));
      return;
    }
    try {
      const plan = await apiPost("/api/v1/move-review/corrections/preview", {
        file_id: row.file_id,
        parent_genre: parent,
        subgenre: sub,
        allow_overwrite_locked: false,
      });
      state.mrPendingCorrectionHash = plan.preview_hash || "";
      if (plan.holds && plan.holds.length) {
        for (const h of plan.holds) {
          box.appendChild(el("div", "alert alert-red", `${h.action}: ${h.reason}`));
        }
        return;
      }
      if (!plan.changes || !plan.changes.length) {
        box.appendChild(el("div", "alert alert-amber", "No manual lock change needed (already matches)."));
        return;
      }
      const ch = plan.changes[0];
      box.appendChild(el("h3", "", "Manual Lock Correction Preview (separate confirmation required)"));
      box.append(
        kvRow("Track", `${ch.name} (${ch.file_id})`),
        kvRow("New USER_LOCKED Parent", ch.new_parent || "—"),
        kvRow("New USER_LOCKED Subgenre", ch.new_subgenre || "(optional / none)"),
        kvRow("Destination Preview", (ch.destination_preview && ch.destination_preview.path) || "—"),
        kvRow("Preview Digest", plan.preview_hash),
        kvRow("Google Sheets", (plan.sheet_sync && plan.sheet_sync.detail) || "Separate safe Sheet sync required")
      );
      const confirmBtn = el("button", "btn-primary mr-top-gap", "Confirm & Lock Manual Correction (does NOT auto-approve move)");
      confirmBtn.type = "button";
      confirmBtn.addEventListener("click", async () => {
        confirmBtn.disabled = true;
        try {
          const res = await apiPost("/api/v1/move-review/corrections/apply", {
            preview_hash: state.mrPendingCorrectionHash,
            confirm_apply: true,
          });
          if (!res.applied) {
            box.appendChild(el("div", "alert alert-red", `Refused: ${res.refused || "apply_failed"}`));
            return;
          }
          mrCloseRejectModal();
          setStatus("mr-status", "Manual correction locked. Fresh proposal generated — review it before approving or executing.", "");
          await loadMoveReview();
        } catch (err) {
          box.appendChild(el("div", "alert alert-red", `Apply failed: ${err.message}`));
          confirmBtn.disabled = false;
        }
      });
      box.appendChild(confirmBtn);
    } catch (err) {
      box.appendChild(el("div", "alert alert-red", `Preview failed: ${err.message}`));
    }
  }

  async function loadMoveReviewQueue() {
    const qList = $("mr-queue-list");
    if (!qList) return;
    clear(qList);
    try {
      const data = await apiGet("/api/v1/move-review/candidates?status=approved&page=1&page_size=200&include_matching_ids=true");
      const items = data.items || [];
      const qTab = $("mr-tab-queue");
      if (qTab) qTab.textContent = `Approved Queue (${data.total || 0})`;
      if (!items.length) {
        qList.appendChild(el("div", "empty-state", "Approved review queue is empty. Approve reviewed candidates first."));
        return;
      }
      for (const r of items) {
        const card = el("div", "row-card");
        const top = el("div", "row-top");
        top.append(el("span", "row-title", r.name || r.file_id), el("span", "pill pill-green", "APPROVED"));
        card.appendChild(top);
        card.appendChild(el("div", "row-meta", `${r.current_path} → ${r.destination_path || r.proposed_parent} · ID ${r.file_id}`));
        qList.appendChild(card);
      }
    } catch (err) {
      qList.appendChild(el("div", "alert alert-red", `Failed to load approved queue: ${err.message}`));
    }
  }

  async function mrBuildExecutionManifest(explicitIds) {
    const card = $("mr-manifest-card");
    const body = $("mr-manifest-body");
    clear(body);
    card.classList.remove("hidden");
    body.appendChild(el("div", "muted", "Generating fresh canonical master-parent-plan and validating review snapshots…"));
    try {
      let targetIds = explicitIds;
      if (!targetIds || !targetIds.length) {
        const count = Math.max(1, parseInt($("mr-exec-count").value || "10", 10));
        const qData = await apiGet("/api/v1/move-review/candidates?status=approved&page=1&page_size=200&include_matching_ids=true");
        targetIds = (qData.matching_file_ids || []).slice(0, count);
      }
      if (!targetIds.length) {
        clear(body);
        body.appendChild(el("div", "alert alert-amber", "No approved tracks selected for execution manifest."));
        return;
      }
      const batchSize = Math.max(1, Math.min(25, parseInt($("mr-exec-batch-size").value || "25", 10)));
      const enforceLic = Boolean($("mr-exec-enforce-licensing") && $("mr-exec-enforce-licensing").checked);
      const manifest = await apiPost("/api/v1/move-review/execution/plan", {
        file_ids: targetIds,
        batch_size: batchSize,
        enforce_licensing: enforceLic,
        field_level: true,
      }, { timeoutMs: COLD_TIMEOUT_MS });
      state.mrManifest = manifest;
      state.mrSelectedFolderKeys = new Set();
      mrRenderExecutionManifest(manifest);
    } catch (err) {
      clear(body);
      body.appendChild(el("div", "alert alert-red", `Execution manifest failed: ${err.message}`));
    }
  }

  function mrRenderExecutionManifest(m) {
    const body = $("mr-manifest-body");
    clear(body);
    const pol = m.policy || {};
    body.append(
      kvRow("Mode", m.mode),
      kvRow("Plan SHA-256", m.plan_sha256 || "(preview/export only)"),
      kvRow("Requested / Ready", `${m.requested_count} requested · ${m.ready_count ?? (m.items || []).length} ready`),
      kvRow("Internal Batches", `${m.internal_batch_count} batch(es) × max ${m.internal_batch_size} files`),
      kvRow("Policy", `field_level=${pol.field_level_eligibility} · enforce_licensing=${pol.enforce_licensing} · sheet_checked=${pol.manual_sheet_checked ?? false}`)
    );
    if (pol.backup_note) {
      body.appendChild(el("div", "alert alert-amber mr-top-gap", pol.backup_note));
    }

    if (m.invalidated_approvals && m.invalidated_approvals.length) {
      body.appendChild(el("h3", "", `Invalidated / Stale Approvals Returned to Review (${m.invalidated_approvals.length})`));
      for (const inv of m.invalidated_approvals) {
        body.appendChild(el("div", "alert alert-red", `${inv.file_id}: ${(inv.reasons || []).join(", ")}`));
      }
    }

    if (m.holds && m.holds.length) {
      body.appendChild(el("h3", "", `Held / Refused (${m.holds.length})`));
      for (const h of m.holds) {
        body.appendChild(kvRow(h.file_id || "plan", `${h.reason}: ${h.detail || ""}`));
      }
    }

    if (m.proposed_folders && m.proposed_folders.length) {
      body.appendChild(el("h3", "", `Separate Missing-Folder Creation Proposals (${m.proposed_folders.length})`));
      body.appendChild(el("p", "card-sub", "Folder creation is separate from track approval. Only explicitly checked folder keys will be created."));
      for (const pf of m.proposed_folders) {
        const lbl = el("label", "mr-inline-check");
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.addEventListener("change", () => {
          if (cb.checked) state.mrSelectedFolderKeys.add(pf.folder_key);
          else state.mrSelectedFolderKeys.delete(pf.folder_key);
        });
        lbl.append(cb, el("span", "", `Create Vault/${pf.path}/ (${(pf.file_ids || []).length} track(s)) · key ${pf.folder_key}`));
        body.appendChild(lbl);
      }
    }

    const items = m.items || [];
    if (items.length) {
      body.appendChild(el("h3", "", `Exact Move Manifest (${items.length} row(s))`));
      for (const it of items) {
        const row = el("div", "row-card");
        row.append(
          el("div", "row-title", `${it.name || it.file_id} (${it.route_kind || "move"})`),
          el("div", "row-meta", `${it.current_path} → ${it.destination_path} · ID ${it.file_id}`)
        );
        body.appendChild(row);
      }
    }

    if (!m.live_execution_available) {
      body.appendChild(el("div", "alert alert-amber mr-top-gap", `Preview/export-only mode: ${m.blocker || "Live execution is disabled."}`));
      if (m.cli_handoff) {
        body.appendChild(el("div", "mr-code-box", m.cli_handoff));
      }
      return;
    }

    if (!items.length && !(m.proposed_folders && m.proposed_folders.length)) {
      body.appendChild(el("div", "alert alert-amber mr-top-gap", "No executable items remain in this manifest."));
      return;
    }

    const confirmWrap = el("label", "mr-inline-check mr-top-gap");
    const confirmCb = document.createElement("input");
    confirmCb.type = "checkbox";
    confirmCb.id = "mr-exec-confirm-check";
    confirmWrap.append(confirmCb, el("span", "", "I verified the exact plan digest, file IDs, and destinations above."));
    body.appendChild(confirmWrap);

    const execBtn = el("button", "btn-danger mr-top-gap", `Execute Approved Batch (${items.length} file(s))`);
    execBtn.type = "button";
    execBtn.id = "mr-btn-execute-now";
    execBtn.disabled = true;
    confirmCb.addEventListener("change", () => {
      execBtn.disabled = !confirmCb.checked;
    });
    const idempotencyKey = `exec_${m.plan_sha256}_${Date.now()}`;
    execBtn.addEventListener("click", async () => {
      if (!confirmCb.checked) return;
      execBtn.disabled = true;
      execBtn.textContent = "Starting guarded execution…";
      try {
        const approveIds = items.map((i) => i.file_id);
        const folderKeys = Array.from(state.mrSelectedFolderKeys);
        const job = await apiPost("/api/v1/move-review/execution/start", {
          plan_sha256: m.plan_sha256,
          approve_file_ids: approveIds,
          approve_folder_keys: folderKeys,
          batch_size: m.internal_batch_size || 25,
          confirm_execute: true,
          idempotency_key: idempotencyKey,
          run_async: true,
        }, { timeoutMs: COLD_TIMEOUT_MS });
        state.mrActiveJobId = job.job_id;
        mrSwitchSubtab("history");
        mrPollActiveJob();
      } catch (err) {
        body.appendChild(el("div", "alert alert-red mr-top-gap", `Execution refused: ${err.message}`));
        execBtn.disabled = false;
        execBtn.textContent = `Execute Approved Batch (${items.length} file(s))`;
      }
    });
    body.appendChild(execBtn);
  }

  function mrRenderJobProgress(job) {
    const card = $("mr-active-job-card");
    const body = $("mr-active-job-body");
    if (!card || !body) return;
    card.classList.remove("hidden");
    clear(body);
    const p = job.progress || {};
    const total = Number(p.total || (job.file_ids || []).length || 0);
    const completed = Number(p.completed || 0);
    const pctDone = total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;

    const top = el("div", "row-top");
    top.append(
      el("strong", "", `Job ${job.job_id} (${job.manifest_id})`),
      el("span", `pill ${job.status === "running" ? "pill-blue" : job.status === "applied" ? "pill-green" : "pill-amber"}`, String(job.status || "").toUpperCase())
    );
    body.appendChild(top);

    const bar = el("div", "mr-progress-bar");
    const fill = el("div", "mr-progress-fill");
    fill.style.width = `${pctDone}%`;
    bar.appendChild(fill);
    body.appendChild(bar);

    const rateTxt = p.throughput_per_minute === null || p.throughput_per_minute === undefined ? "—" : `${p.throughput_per_minute} items/min`;
    body.append(
      kvRow("Terminal progress", `${completed} / ${total} (${pctDone}%)`),
      kvRow("Outcomes", `moved=${p.moved || 0} · held=${p.held || 0} · failed=${p.failed || 0} · skipped=${p.skipped || 0}`),
      kvRow("Elapsed / Throughput", `${p.elapsed_seconds ?? 0}s · ${rateTxt}`),
      kvRow("Pre-execution SQLite Backup", job.backup ? `${job.backup.filename} (integrity=${job.backup.integrity_check})` : "—")
    );
    if (job.error) body.appendChild(el("div", "alert alert-red", job.error));
    if (job.status === "running") {
      const stopBtn = el("button", "btn-danger btn-sm mr-top-gap", job.cancel_requested ? "Stopping at safe boundary…" : "Stop After Current Batch");
      stopBtn.type = "button";
      stopBtn.disabled = Boolean(job.cancel_requested);
      stopBtn.addEventListener("click", async () => {
        stopBtn.disabled = true;
        await apiPost(`/api/v1/move-review/execution/${encodeURIComponent(job.job_id)}/cancel`, {});
        mrPollActiveJob();
      });
      body.appendChild(stopBtn);
    }
  }

  async function mrPollActiveJob() {
    if (!state.mrActiveJobId) return;
    try {
      const job = await apiGet(`/api/v1/move-review/execution/${encodeURIComponent(state.mrActiveJobId)}`);
      mrRenderJobProgress(job);
      if (job.status === "running") {
        if (!state.mrJobTimer) {
          state.mrJobTimer = setInterval(mrPollActiveJob, 1500);
        }
      } else {
        if (state.mrJobTimer) {
          clearInterval(state.mrJobTimer);
          state.mrJobTimer = null;
        }
        await loadMoveReviewHistoryAndExports();
        await loadMoveReview();
      }
    } catch (_) {
      if (state.mrJobTimer) {
        clearInterval(state.mrJobTimer);
        state.mrJobTimer = null;
      }
    }
  }

  async function loadMoveReviewHistoryAndExports() {
    const hList = $("mr-history-list");
    const eList = $("mr-exports-list");
    if (!hList || !eList) return;
    try {
      const [hist, exps] = await Promise.all([
        apiGet("/api/v1/move-review/execution/history"),
        apiGet("/api/v1/move-review/exports"),
      ]);
      clear(eList);
      const exportItems = exps.exports || [];
      if (!exportItems.length) {
        eList.appendChild(el("div", "muted", "No exported Move Review artifacts yet."));
      } else {
        for (const item of exportItems) {
          const row = el("div", "kv");
          const lnk = el("a", "mr-drive-link", item.filename);
          lnk.href = item.download_url;
          lnk.setAttribute("download", item.filename);
          row.append(lnk, el("span", "kv-v", `${item.size_bytes} B · ${sliceUtc(item.modified_utc)}Z`));
          eList.appendChild(row);
        }
      }

      clear(hList);
      const runs = hist.persisted_journals || [];
      if (!runs.length) {
        hList.appendChild(el("div", "empty-state", "No master parent execution journals recorded yet."));
      } else {
        for (const r of runs) {
          const card = el("div", "row-card");
          const top = el("div", "row-top");
          top.append(
            el("span", "row-title", r.manifest_id),
            el("span", `pill ${r.status === "applied" ? "pill-green" : r.status === "partial" ? "pill-amber" : "pill-muted"}`, String(r.status || "").toUpperCase())
          );
          card.appendChild(top);
          const c = r.counts || {};
          card.appendChild(
            el("div", "row-meta", `moved=${c.moved || 0} · already_correct=${c.already_correct || 0} · held=${c.held || 0} · failed=${c.failed || 0} · unknown=${c.unknown || 0} · batches=${r.batches || 0} · ${sliceUtc(r.updated_utc)}Z`)
          );
          const actRow = el("div", "mr-card-actions");
          const rbBtn = el("button", "btn-secondary btn-sm", "Rollback Preview");
          rbBtn.type = "button";
          rbBtn.addEventListener("click", async () => {
            try {
              const rb = await apiGet(`/api/v1/move-review/execution/${encodeURIComponent(r.manifest_id)}/rollback-preview`);
              $("detail-title").textContent = `Rollback Preview · ${r.manifest_id}`;
              const dBody = $("detail-body");
              clear(dBody);
              dBody.append(
                kvRow("Rollback Digest", rb.plan_sha256 || "—"),
                kvRow("Restorable Items", String((rb.items || []).length))
              );
              for (const it of rb.items || []) {
                dBody.appendChild(kvRow(it.file_id, `${it.current_parent_id} → ${it.original_parent_id} (${it.restore_kind})`));
              }
              $("detail-modal").classList.remove("hidden");
            } catch (err) {
              setStatus("mr-status", `Rollback preview unavailable: ${err.message}`, "error");
            }
          });
          actRow.appendChild(rbBtn);
          if (state.liveMovesEnabled && (c.unknown || 0) > 0) {
            const recBtn = el("button", "btn-secondary btn-sm", "Reconcile Unknown");
            recBtn.type = "button";
            recBtn.addEventListener("click", async () => {
              recBtn.disabled = true;
              try {
                await apiPost(`/api/v1/move-review/execution/${encodeURIComponent(r.manifest_id)}/reconcile`, {});
                await loadMoveReviewHistoryAndExports();
              } catch (err) {
                setStatus("mr-status", `Reconcile failed: ${err.message}`, "error");
              } finally {
                recBtn.disabled = false;
              }
            });
            actRow.appendChild(recBtn);
          }
          card.appendChild(actRow);
          hList.appendChild(card);
        }
      }
    } catch (err) {
      hList.appendChild(el("div", "alert alert-red", `History load failed: ${err.message}`));
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Wiring
  // ---------------------------------------------------------------------------------------------

  function resetLibraryPageAndLoad() {
    readLibraryFilters();
    state.libPage = 1;
    loadLibrary();
  }

  function wireEvents() {
    if (state.wired) return;
    state.wired = true;
    document.querySelectorAll(".nav-btn, .subnav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    $("btn-refresh").addEventListener("click", async () => {
      if (state.refreshing) return;
      state.refreshing = true;
      try {
        await loadHealthBanner();
        if (!state.compatible) return;
        if (state.view === "dashboard") await loadDashboard({ refresh: true });
        else switchView(state.view);
      } finally {
        state.refreshing = false;
      }
    });

    $("dash-scope").addEventListener("change", (e) => {
      state.scope = e.target.value;
      loadDashboard();
    });

    $("lib-search").addEventListener("input", () => {
      if (state.searchTimer) clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(resetLibraryPageAndLoad, SEARCH_DEBOUNCE_MS);
    });
    for (const id of ["lib-membership", "lib-scope", "lib-placement", "lib-state", "lib-confidence", "lib-recon", "lib-sort", "lib-order", "lib-bpm-min", "lib-bpm-max"]) {
      $(id).addEventListener("change", resetLibraryPageAndLoad);
    }
    for (const id of ["lib-genre", "lib-subgenre", "lib-key"]) {
      $(id).addEventListener("change", resetLibraryPageAndLoad);
    }
    for (const f of ["genre", "subgenre", "bpm", "key"]) {
      $(`lib-missing-${f}`).addEventListener("change", resetLibraryPageAndLoad);
    }
    $("lib-conflicts").addEventListener("change", resetLibraryPageAndLoad);
    $("lib-caveats").addEventListener("change", resetLibraryPageAndLoad);
    $("lib-prev").addEventListener("click", () => {
      if (state.libPage > 1) {
        state.libPage -= 1;
        loadLibrary();
      }
    });
    $("lib-next").addEventListener("click", () => {
      state.libPage += 1;
      loadLibrary();
    });

    $("recon-field").addEventListener("change", (e) => {
      state.reconState.field = e.target.value;
      state.reconState.page = 1;
      loadReconciliation();
    });
    $("recon-confidence").addEventListener("change", (e) => {
      state.reconState.confidence = e.target.value;
      state.reconState.page = 1;
      loadReconciliation();
    });
    $("recon-bucket-select").addEventListener("change", (e) => {
      state.reconState.bucket = e.target.value;
      state.reconState.page = 1;
      loadReconciliation();
    });
    $("recon-prev").addEventListener("click", () => {
      if (state.reconState.page > 1) {
        state.reconState.page -= 1;
        loadReconciliation();
      }
    });
    $("recon-next").addEventListener("click", () => {
      state.reconState.page += 1;
      loadReconciliation();
    });

    $("org-prev").addEventListener("click", () => {
      if (state.orgState.page > 1) {
        state.orgState.page -= 1;
        loadOrganisation();
      }
    });
    $("org-next").addEventListener("click", () => {
      state.orgState.page += 1;
      loadOrganisation();
    });

    // Move Review wiring
    document.querySelectorAll("[data-mr-tab]").forEach((btn) => {
      btn.addEventListener("click", () => mrSwitchSubtab(btn.dataset.mrTab));
    });
    if ($("mr-btn-refresh-live")) {
      $("mr-btn-refresh-live").addEventListener("click", async () => {
        if (!state.reviewWritesEnabled) return;
        setStatus("mr-status", "Refreshing live Drive + Sheets preflight…", "loading");
        try {
          await apiPost("/api/v1/move-review/refresh-live", {}, { timeoutMs: COLD_TIMEOUT_MS });
          await loadMoveReview();
        } catch (err) {
          setStatus("mr-status", `Live refresh failed: ${err.message}`, "error");
        }
      });
    }
    if ($("mr-search")) {
      $("mr-search").addEventListener("input", () => {
        if (state.searchTimer) clearTimeout(state.searchTimer);
        state.searchTimer = setTimeout(() => {
          state.mrFilters.q = $("mr-search").value.trim();
          state.mrPage = 1;
          loadMoveReview();
        }, SEARCH_DEBOUNCE_MS);
      });
    }
    const mrSelectMap = [
      ["mr-route-scope", "routeScope"],
      ["mr-proposed-genre", "proposedGenre"],
      ["mr-current-genre", "currentGenre"],
      ["mr-confidence", "confidence"],
      ["mr-provider", "provider"],
      ["mr-missing-folder", "missingFolder"],
      ["mr-sort", "sort"],
      ["mr-order", "order"],
    ];
    for (const [id, key] of mrSelectMap) {
      if ($(id)) {
        $(id).addEventListener("change", (e) => {
          state.mrFilters[key] = e.target.value;
          state.mrPage = 1;
          loadMoveReview();
        });
      }
    }
    if ($("mr-page-size")) {
      $("mr-page-size").addEventListener("change", (e) => {
        state.mrPageSize = Math.max(1, parseInt(e.target.value || "25", 10));
        state.mrPage = 1;
        loadMoveReview();
      });
    }
    if ($("mr-prev")) {
      $("mr-prev").addEventListener("click", () => {
        if (state.mrPage > 1) {
          state.mrPage -= 1;
          loadMoveReview();
        }
      });
    }
    if ($("mr-next")) {
      $("mr-next").addEventListener("click", () => {
        state.mrPage += 1;
        loadMoveReview();
      });
    }
    if ($("mr-select-page")) {
      $("mr-select-page").addEventListener("click", () => {
        const ids = (state.mrLastData && state.mrLastData.page_file_ids) || [];
        for (const id of ids) state.mrSelected.add(id);
        if (state.mrLastData) mrRenderMoveReview(state.mrLastData);
      });
    }
    if ($("mr-select-matching")) {
      $("mr-select-matching").addEventListener("click", async () => {
        try {
          const qs = mrQueryParams({ include_matching_ids: "true", page: 1, page_size: 1 });
          const res = await apiGet(`/api/v1/move-review/candidates?${qs}`, { timeoutMs: COLD_TIMEOUT_MS });
          for (const id of res.matching_file_ids || []) state.mrSelected.add(id);
          if (state.mrLastData) mrRenderMoveReview(state.mrLastData);
        } catch (err) {
          setStatus("mr-status", `Select all matching failed: ${err.message}`, "error");
        }
      });
    }
    if ($("mr-clear-selection")) {
      $("mr-clear-selection").addEventListener("click", () => {
        state.mrSelected.clear();
        if (state.mrLastData) mrRenderMoveReview(state.mrLastData);
      });
    }
    if ($("mr-tray-clear")) {
      $("mr-tray-clear").addEventListener("click", () => {
        state.mrSelected.clear();
        if (state.mrLastData) mrRenderMoveReview(state.mrLastData);
      });
    }
    if ($("mr-tray-approve")) {
      $("mr-tray-approve").addEventListener("click", () => mrSubmitAction(Array.from(state.mrSelected), "approve"));
    }
    if ($("mr-tray-defer")) {
      $("mr-tray-defer").addEventListener("click", () => mrSubmitAction(Array.from(state.mrSelected), "defer"));
    }
    if ($("mr-tray-undo")) {
      $("mr-tray-undo").addEventListener("click", () => mrSubmitAction(Array.from(state.mrSelected), "reopen"));
    }
    if ($("mr-tray-reject")) {
      $("mr-tray-reject").addEventListener("click", () => {
        const items = (state.mrLastData && state.mrLastData.items) || [];
        const byId = new Map(items.map((r) => [r.file_id, r]));
        const targets = Array.from(state.mrSelected).map((id) => byId.get(id) || { file_id: id, name: id });
        mrOpenRejectModal(targets);
      });
    }
    if ($("mr-reject-close")) $("mr-reject-close").addEventListener("click", mrCloseRejectModal);
    if ($("mr-reject-modal")) {
      $("mr-reject-modal").addEventListener("click", (ev) => {
        if (ev.target === $("mr-reject-modal")) mrCloseRejectModal();
      });
    }
    if ($("mr-correct-parent")) $("mr-correct-parent").addEventListener("change", mrUpdateSubgenreDropdown);
    if ($("mr-correct-preview-btn")) $("mr-correct-preview-btn").addEventListener("click", mrPreviewManualCorrection);
    if ($("mr-reject-confirm")) {
      $("mr-reject-confirm").addEventListener("click", async () => {
        const ids = state.mrRejectTargets.map((r) => r.file_id);
        const extra = {
          rejection_category: $("mr-reject-category").value,
          reason: $("mr-reject-reason").value.trim(),
          suggested_parent: $("mr-correct-parent").value,
          suggested_subgenre: $("mr-correct-subgenre").value,
        };
        mrCloseRejectModal();
        await mrSubmitAction(ids, "reject", extra);
      });
    }
    if ($("mr-btn-build-manifest")) {
      $("mr-btn-build-manifest").addEventListener("click", () => mrBuildExecutionManifest([]));
    }
    if ($("mr-btn-select-approved-queue")) {
      $("mr-btn-select-approved-queue").addEventListener("click", () => {
        mrBuildExecutionManifest(Array.from(state.mrSelected));
      });
    }
    document.querySelectorAll("[data-export-kind]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!state.reviewWritesEnabled) {
          setStatus("mr-status", "Exporting artifacts requires --enable-review-writes.", "warn");
          return;
        }
        try {
          const res = await apiPost("/api/v1/move-review/exports", {
            kind: btn.dataset.exportKind,
            fmt: btn.dataset.exportFmt,
          });
          setStatus("mr-status", `Exported ${res.filename} (${res.size_bytes} B).`, "");
          await loadMoveReviewHistoryAndExports();
        } catch (err) {
          setStatus("mr-status", `Export failed: ${err.message}`, "error");
        }
      });
    });

    $("detail-close").addEventListener("click", closeDetail);
    $("detail-modal").addEventListener("click", (ev) => {
      if (ev.target === $("detail-modal")) closeDetail();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if ($("mr-reject-modal") && !$("mr-reject-modal").classList.contains("hidden")) mrCloseRejectModal();
        else if (!$("detail-modal").classList.contains("hidden")) closeDetail();
      }
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden && state.detailController) state.detailController.abort();
    });

    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
  }

  function closeDetail() {
    if (state.detailController) state.detailController.abort();
    $("detail-modal").classList.add("hidden");
  }

  document.addEventListener("DOMContentLoaded", async () => {
    wireEvents();
    writeLibraryFilters();
    const health = await loadHealthBanner();
    if (health) switchView("dashboard");
  });
})();
