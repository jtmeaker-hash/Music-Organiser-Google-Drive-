(() => {
  "use strict";

  // The shell refuses to render against a different server build, so a cached old service-worker
  // shell can never show numbers with a new, incompatible API.
  const APP_VERSION = "0.2.0-alpha.1";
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
      $("badge-version").textContent = `app ${h.app_version} · eng ${h.engine_version}`;
      if (h.demo_mode) $("badge-demo").classList.remove("hidden");
      const strip = $("meta-strip");
      if (h.status === "ok") {
        strip.textContent = `DB: ${h.db_identity} · Schema v${h.schema_version} · Source ${sliceUtc(h.source_timestamp_utc)}Z · read-only`;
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
  // Wiring
  // ---------------------------------------------------------------------------------------------

  function resetLibraryPageAndLoad() {
    readLibraryFilters();
    state.libPage = 1;
    loadLibrary();
  }

  function wireEvents() {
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

    $("detail-close").addEventListener("click", closeDetail);
    $("detail-modal").addEventListener("click", (ev) => {
      if (ev.target === $("detail-modal")) closeDetail();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !$("detail-modal").classList.contains("hidden")) closeDetail();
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
