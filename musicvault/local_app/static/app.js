(() => {
  "use strict";

  const COLD_TIMEOUT_MS = 90000;
  const REQUEST_TIMEOUT_MS = 20000;
  const SEARCH_DEBOUNCE_MS = 250;

  const state = {
    view: "dashboard",
    scope: "all",
    libPage: 1,
    reconBucket: "",
    charts: { coverage: null, membership: null, history: null },
    activityTimer: null,
    viewController: null,
    detailController: null,
    searchTimer: null,
    refreshing: false,
    dashboardController: null,
  };

  // ---------------------------------------------------------------------------------------------
  // Small DOM + request helpers (textContent only: no markup injection, no external URLs)
  // ---------------------------------------------------------------------------------------------

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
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
      const resp = await fetch(path, {
        credentials: "same-origin",
        cache: "no-store",
        signal: controller.signal,
      });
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
    const box = document.getElementById("global-error");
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
    const node = document.getElementById(id);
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

  function reloadView() {
    switchView(state.view);
  }

  // ---------------------------------------------------------------------------------------------
  // Navigation
  // ---------------------------------------------------------------------------------------------

  function switchView(viewName) {
    state.view = viewName;
    document.querySelectorAll(".view").forEach((s) => s.classList.remove("active"));
    const target = document.getElementById(`view-${viewName}`);
    if (target) target.classList.add("active");

    document.querySelectorAll(".nav-btn, .subnav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });

    if (state.activityTimer) {
      clearInterval(state.activityTimer);
      state.activityTimer = null;
    }

    if (viewName === "dashboard") loadDashboard();
    else if (viewName === "library") loadLibrary();
    else if (viewName === "reconciliation") loadReconciliation();
    else if (viewName === "engine") loadEngine();
    else if (viewName === "activity") {
      loadActivity();
      state.activityTimer = setInterval(() => {
        if (!document.hidden && state.view === "activity") loadActivity();
      }, 8000);
    } else if (viewName === "sheet") loadSheet();
    else if (viewName === "organisation") loadOrganisation();
    else if (viewName === "settings") loadSettings();
  }

  async function loadHealthBanner() {
    try {
      const h = await apiGet("/api/v1/health", { timeoutMs: 10000 });
      document.getElementById("badge-version").textContent = `app ${h.app_version} · eng ${h.engine_version}`;
      if (h.demo_mode) document.getElementById("badge-demo").classList.remove("hidden");
      const strip = document.getElementById("meta-strip");
      if (h.status === "ok") {
        strip.textContent = `DB: ${h.db_identity} · Schema v${h.schema_version} · Source: ${(h.source_timestamp_utc || "").slice(0, 19)}Z`;
      } else {
        strip.textContent = `DB Status: ${h.status}`;
        showError(h.error || h.status);
      }
    } catch (err) {
      if (isAbortError(err)) return;
      showError(err.message);
    }
  }

  function applyMeta(ov) {
    const strip = document.getElementById("meta-strip");
    if (!ov || !strip) return;
    const asOf = (ov.snapshot_as_of_utc || ov.observed_utc || "").slice(0, 19);
    strip.textContent = `DB: ${ov.db_identity} · Schema v${ov.schema_version} · Source: ${(ov.source_timestamp_utc || "").slice(0, 19)}Z · As of: ${asOf}Z`;
  }

  // ---------------------------------------------------------------------------------------------
  // Dashboard
  // ---------------------------------------------------------------------------------------------

  function renderKpis(ov) {
    const kpis = document.getElementById("dash-kpis");
    clear(kpis);
    const u = ov.union_membership;
    const cards = [
      { label: "Unique Track IDs", val: u.total_unique_track_ids, sub: `Source ${u.source_only} · Vault ${u.vault_only}`, onClick: () => drillLibrary({}) },
      { label: "Verified Identity", val: `${ov.identity_coverage.verified_count}/${ov.identity_coverage.denominator}`, sub: `${ov.identity_coverage.pct}% artist+title`, onClick: () => drillLibrary({}) },
      { label: "Parent Route (Local)", val: `${ov.parent_routing.eligible_local_count}/${ov.parent_routing.denominator}`, sub: "Live preflight unavailable", onClick: () => switchView("organisation") },
      { label: "Overlap / Unknown", val: `${u.overlap_conflict} / ${u.unknown_or_missing}`, sub: "Conflicts / unmapped", onClick: () => drillLibrary({ membership: u.overlap_conflict > 0 ? "conflict" : "unknown" }) },
    ];
    for (const c of cards) {
      const btn = el("button", "kpi");
      btn.type = "button";
      btn.append(el("span", "kpi-label", c.label), el("span", "kpi-val", c.val), el("span", "kpi-sub", c.sub));
      btn.addEventListener("click", c.onClick);
      kpis.appendChild(btn);
    }
  }

  function renderFieldTable(ov) {
    const ft = document.getElementById("dash-field-table");
    clear(ft);
    for (const fname of ["genre", "subgenre", "bpm", "key"]) {
      const m = ov.per_field_coverage[fname];
      const row = el("div", "row-card row-clickable");
      const top = el("div", "row-top");
      top.append(el("span", "row-title", fname.toUpperCase()));
      const pillCls = m.conflict_count > 0 ? "pill-amber" : "pill-green";
      top.append(el("span", `pill ${pillCls}`, `Usable ${m.accepted_usable_count}/${m.denominator} (${m.accepted_usable_pct}%)`));
      const meta = el("div", "row-meta", `Durable DB: ${m.durable_decision_count} · Locked: ${m.manual_locked_count} · Conflicts: ${m.conflict_count} · Live Sheet: unavailable`);
      row.append(top, meta);
      row.addEventListener("click", () => drillLibrary({ fieldState: fname === "key" ? "missing_key" : (fname === "bpm" ? "missing_bpm" : (fname === "genre" ? "missing_genre" : "")) }));
      ft.appendChild(row);
    }
  }

  function chartFallback(id, message, lines) {
    const box = document.getElementById(id);
    if (!box) return;
    clear(box);
    box.appendChild(el("div", "chart-fallback-title", message));
    for (const line of lines || []) box.appendChild(el("div", "chart-fallback-row", line));
    box.classList.remove("hidden");
  }

  function renderCharts(ov, cov) {
    const coverageCanvas = document.getElementById("chart-coverage");
    const membershipCanvas = document.getElementById("chart-membership");
    const haveChart = typeof window.Chart === "function" && coverageCanvas && membershipCanvas;
    if (!haveChart) {
      if (cov) {
        chartFallback("chart-coverage-fallback", "Chart unavailable (library did not load). Values:", [
          ...cov.chart_series.labels.map((label, i) => `${label}: usable ${cov.chart_series.accepted_counts[i]} / durable ${cov.chart_series.durable_counts[i]}`),
        ]);
      }
      if (ov) {
        const u = ov.union_membership;
        chartFallback("chart-membership-fallback", "Chart unavailable (library did not load). Values:", [
          `Vault only: ${u.vault_only}`,
          `Source only: ${u.source_only}`,
          `Overlap conflict: ${u.overlap_conflict}`,
          `Unknown: ${u.unknown_or_missing}`,
        ]);
      }
      return;
    }

    try {
      if (cov) {
        document.getElementById("chart-coverage-fallback").classList.add("hidden");
        if (state.charts.coverage) state.charts.coverage.destroy();
        state.charts.coverage = new window.Chart(coverageCanvas, {
          type: "bar",
          data: {
            labels: cov.chart_series.labels,
            datasets: [
              { label: "Usable / Accepted", data: cov.chart_series.accepted_counts, backgroundColor: "#2ea043" },
              { label: "Durable DB", data: cov.chart_series.durable_counts, backgroundColor: "#58a6ff" },
              { label: "Conflicts", data: cov.chart_series.conflict_counts, backgroundColor: "#f85149" },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: { labels: { color: "#f0f6fc" } } },
            scales: {
              x: { ticks: { color: "#8b949e" }, grid: { color: "#21262d" } },
              y: { beginAtZero: true, ticks: { color: "#8b949e" }, grid: { color: "#21262d" } },
            },
          },
        });
      }
    } catch (err) {
      chartFallback("chart-coverage-fallback", `Coverage chart failed: ${err.message}`, [
        "Field counts above remain available.",
      ]);
    }

    try {
      if (ov) {
        document.getElementById("chart-membership-fallback").classList.add("hidden");
        const u = ov.union_membership;
        if (state.charts.membership) state.charts.membership.destroy();
        state.charts.membership = new window.Chart(membershipCanvas, {
          type: "doughnut",
          data: {
            labels: ["Vault Only", "Source Only", "Overlap Conflict", "Unknown"],
            datasets: [{
              data: [u.vault_only, u.source_only, u.overlap_conflict, u.unknown_or_missing],
              backgroundColor: ["#2ea043", "#58a6ff", "#f85149", "#d29922"],
            }],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: { position: "bottom", labels: { color: "#f0f6fc" } } },
          },
        });
      }
    } catch (err) {
      chartFallback("chart-membership-fallback", `Membership chart failed: ${err.message}`, [
        "Membership counts in the KPI cards remain available.",
      ]);
    }
  }

  function renderMembershipLinks() {
    const mLinks = document.getElementById("dash-membership-links");
    clear(mLinks);
    for (const [label, mem] of [["Vault", "vault"], ["Source", "source"], ["Conflicts", "conflict"], ["Unknown", "unknown"]]) {
      const b = el("button", "chip-btn", `View ${label}`);
      b.type = "button";
      b.addEventListener("click", () => drillLibrary({ membership: mem }));
      mLinks.appendChild(b);
    }
  }

  async function loadDashboard(options) {
    const opts = options || {};
    const refresh = Boolean(opts.refresh);
    if (state.dashboardController) state.dashboardController.abort();
    const controller = new AbortController();
    state.dashboardController = controller;
    const signal = controller.signal;

    showError("");
    const status = document.getElementById("dash-status");
    if (status) {
      status.classList.remove("hidden");
      setStatus("dash-status", refresh ? "Refreshing library snapshot…" : "Loading library snapshot. The first load builds the whole library once.", "loading");
    }
    if (refresh) {
      const btn = document.getElementById("btn-refresh");
      btn.disabled = true;
      btn.classList.add("busy");
    }

    const scopeParam = `scope=${encodeURIComponent(state.scope)}`;
    const refreshParam = refresh ? "&refresh=1" : "";
    const coveragePath = `/api/v1/coverage?${scopeParam}`;

    let overview = null;
    let coverage = null;
    let errorMessage = "";

    // Start the coverage request in parallel for a cold/warm load. For a manual refresh the
    // overview request performs the single forced rebuild first, and coverage then reuses it.
    let coveragePromise = refresh ? null : apiGet(coveragePath, { signal, timeoutMs: COLD_TIMEOUT_MS });

    try {
      overview = await apiGet(`/api/v1/overview?${scopeParam}${refreshParam}`, {
        signal,
        timeoutMs: COLD_TIMEOUT_MS,
      });
      if (signal.aborted) return;
      applyMeta(overview);
      renderKpis(overview);
      renderFieldTable(overview);
      renderMembershipLinks();
      renderCharts(overview, null);
      const note = staleNote(overview);
      setStatus("dash-status", note, note ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      errorMessage = err.message;
      setStatus("dash-status", `Library overview unavailable: ${err.message}`, "error");
      showError(err.message);
    }

    try {
      coverage = coveragePromise ? await coveragePromise : await apiGet(coveragePath, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      renderCharts(overview, coverage);
    } catch (err) {
      if (!isAbortError(err)) {
        chartFallback("chart-coverage-fallback", `Coverage chart unavailable: ${err.message}`, [
          "Field counts from the overview stay visible above.",
        ]);
        if (!errorMessage) showError(err.message);
      }
    } finally {
      if (refresh) {
        const btn = document.getElementById("btn-refresh");
        btn.disabled = false;
        btn.classList.remove("busy");
      }
    }
  }

  function drillLibrary(options) {
    const opts = options || {};
    document.getElementById("lib-membership").value = opts.membership || "";
    document.getElementById("lib-state").value = opts.fieldState || "";
    document.getElementById("lib-recon").value = opts.recon || "";
    state.libPage = 1;
    switchView("library");
  }

  // ---------------------------------------------------------------------------------------------
  // Library
  // ---------------------------------------------------------------------------------------------

  async function loadLibrary() {
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    const signal = controller.signal;
    showError("");
    setStatus("lib-status", "Loading tracks…", "loading");
    try {
      const params = new URLSearchParams({
        q: document.getElementById("lib-search").value.trim(),
        membership: document.getElementById("lib-membership").value,
        field_state: document.getElementById("lib-state").value,
        reconciliation_status: document.getElementById("lib-recon").value,
        sort: document.getElementById("lib-sort").value,
        page: String(state.libPage),
        page_size: "25",
      });
      const data = await apiGet(`/api/v1/tracks?${params.toString()}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      document.getElementById("lib-count").textContent = `${data.total} tracks`;
      document.getElementById("lib-page-info").textContent = `Page ${data.page} / ${data.total_pages}`;
      document.getElementById("lib-prev").disabled = data.page <= 1;
      document.getElementById("lib-next").disabled = data.page >= data.total_pages;

      const list = document.getElementById("lib-list");
      clear(list);
      if (!data.items.length) {
        list.appendChild(el("div", "empty-state", "No tracks match the current filters."));
        setStatus("lib-status", "", "");
        return;
      }
      for (const t of data.items) {
        const card = el("div", "row-card row-clickable");
        const top = el("div", "row-top");
        const title = t.artist && t.title ? `${t.artist} — ${t.title}` : t.name;
        top.append(el("span", "row-title", title));
        const roleCls = t.membership_role === "vault" ? "pill-green" : (t.membership_role === "conflict" ? "pill-red" : "pill-amber");
        top.append(el("span", `pill ${roleCls}`, t.membership_role.toUpperCase()));
        const meta = el(
          "div",
          "row-meta",
          `Genre: ${t.genre || "—"} | Sub: ${t.subgenre || "—"} | BPM: ${t.bpm ?? "—"} | Key: ${t.key || "—"} | Reconcile: ${t.reconciliation_status}`
        );
        card.append(top, meta);
        card.addEventListener("click", () => openTrackDetail(t.file_id));
        list.appendChild(card);
      }
      const note = staleNote(data);
      setStatus("lib-status", note, note ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("lib-status", `Tracks unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  async function openTrackDetail(fileId) {
    if (state.detailController) state.detailController.abort();
    const controller = new AbortController();
    state.detailController = controller;
    const body = document.getElementById("detail-body");
    clear(body);
    body.appendChild(el("div", "muted", "Loading track detail…"));
    document.getElementById("detail-title").textContent = "Track Detail";
    document.getElementById("detail-modal").classList.remove("hidden");
    try {
      const d = await apiGet(`/api/v1/tracks/${encodeURIComponent(fileId)}`, {
        signal: controller.signal,
        timeoutMs: COLD_TIMEOUT_MS,
      });
      if (controller.signal.aborted) return;
      document.getElementById("detail-title").textContent = d.artist && d.title ? `${d.artist} — ${d.title}` : d.name;
      clear(body);

      const kvRows = [
        ["Stable Drive ID", d.file_id],
        ["Membership / Placement", `${d.membership_role} · ${d.observed_placement}`],
        ["Actual -> Intended Folder", `${d.actual_folder || "(none)"} -> ${d.intended_parent_folder || "(unresolved)"}`],
        ["Identity Verified", d.identity_verified ? "Yes" : "No (held)"],
        ["Parent Routing (Local)", d.parent_routing_eligible_local ? "Eligible locally (preflight needed)" : `Held: ${d.parent_routing_hold_explanation || d.parent_routing_hold}`],
        ["ISRC / Duration", `${d.isrc || "—"} · ${d.duration_seconds ? `${Math.round(d.duration_seconds)}s` : "—"}`],
        ["Snapshot as of", (d.snapshot_as_of_utc || "").slice(0, 19) + "Z"],
      ];
      for (const [k, v] of kvRows) {
        const row = el("div", "kv");
        row.append(el("span", "kv-k", k), el("span", "kv-v", v));
        body.appendChild(row);
      }

      body.appendChild(el("h2", "", "Canonical Fields & Locks"));
      for (const fname of ["genre", "subgenre", "bpm", "key"]) {
        const f = d.fields[fname];
        const card = el("div", "row-card");
        card.append(
          el("div", "row-title", `${fname.toUpperCase()}: ${f.accepted_value || "(unresolved)"} ${f.manual_locked ? "[LOCKED]" : ""}`),
          el("div", "row-meta", `Confidence: ${f.confidence || "—"} · Provenance: ${(f.provenance || []).join(", ") || "—"} · Durable DB: ${f.durable_value || "—"} (${f.durable_state || "none"})`),
          f.hold_reason ? el("div", "row-meta", `Hold (${f.hold_reason}): ${f.hold_explanation}`) : el("div", "row-meta", "No local field hold.")
        );
        body.appendChild(card);
      }

      body.appendChild(el("h2", "", `Candidates (${d.candidates.length})`));
      if (!d.candidates.length) {
        body.appendChild(el("div", "muted", "No stored provider candidates."));
      } else {
        for (const c of d.candidates) {
          const card = el("div", "row-card");
          const kind = c.genre_evidence_kind ? ` · basis=${c.genre_evidence_kind}` : "";
          card.append(
            el("div", "row-title", `${c.provider} (${c.verification || "unverified"}${kind})`),
            el("div", "row-meta", `Genres: ${(c.genres || []).join(", ") || "—"} · BPM: ${c.bpm ?? "—"} · Key: ${c.key || "—"} · Stale: ${c.is_stale}`)
          );
          body.appendChild(card);
        }
      }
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
  // Other views
  // ---------------------------------------------------------------------------------------------

  async function loadReconciliation() {
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    const signal = controller.signal;
    showError("");
    setStatus("recon-status", "Loading reconciliation buckets…", "loading");
    try {
      const q = state.reconBucket
        ? `?bucket=${encodeURIComponent(state.reconBucket)}&page_size=40`
        : "?page_size=40";
      const data = await apiGet(`/api/v1/reconciliation${q}`, { signal, timeoutMs: COLD_TIMEOUT_MS });
      if (signal.aborted) return;
      document.getElementById("recon-notice").textContent = data.availability_note;

      const bucketsEl = document.getElementById("recon-buckets");
      clear(bucketsEl);
      const allBtn = el("button", `chip-btn${state.reconBucket === "" ? " active" : ""}`, `All (${data.total})`);
      allBtn.type = "button";
      allBtn.addEventListener("click", () => { state.reconBucket = ""; loadReconciliation(); });
      bucketsEl.appendChild(allBtn);

      for (const [bname, cnt] of Object.entries(data.bucket_counts || {})) {
        const b = el("button", `chip-btn${state.reconBucket === bname ? " active" : ""}`, `${bname} (${cnt})`);
        b.type = "button";
        b.addEventListener("click", () => { state.reconBucket = bname; loadReconciliation(); });
        bucketsEl.appendChild(b);
      }

      const list = document.getElementById("recon-list");
      clear(list);
      setStatus("recon-status", staleNote(data), staleNote(data) ? "warn" : "");
      if (!data.items.length) {
        list.appendChild(el("div", "empty-state", "No field items in this reconciliation bucket."));
        return;
      }
      for (const it of data.items) {
        const card = el("div", "row-card row-clickable");
        const top = el("div", "row-top");
        top.append(el("span", "row-title", `${it.name} · ${it.field.toUpperCase()}`));
        top.append(el("span", "pill pill-amber", it.bucket));
        const meta = el(
          "div",
          "row-meta",
          `Role: ${it.membership_role} · Durable: ${it.durable_decision_value || "—"} · Candidate: ${it.candidate_value || "—"} · Sheet: unavailable`
        );
        const why = el("div", "row-meta", it.reason);
        card.append(top, meta, why);
        card.addEventListener("click", () => openTrackDetail(it.file_id));
        list.appendChild(card);
      }
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("recon-status", `Reconciliation unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  async function loadEngine() {
    abortView();
    const controller = new AbortController();
    state.viewController = controller;
    const signal = controller.signal;
    showError("");
    setStatus("engine-status", "Loading engine history…", "loading");
    try {
      const [h, hist, act] = await Promise.all([
        apiGet("/api/v1/health", { signal, timeoutMs: 10000 }),
        apiGet("/api/v1/history", { signal }),
        apiGet("/api/v1/activity", { signal }),
      ]);
      if (signal.aborted) return;
      const hc = document.getElementById("engine-health-card");
      clear(hc);
      hc.appendChild(el("h2", "", "Engine & Adapter Capabilities"));
      for (const [k, v] of Object.entries(h.capabilities || {})) {
        const row = el("div", "kv");
        row.append(el("span", "kv-k", k), el("span", "kv-v", String(v)));
        hc.appendChild(row);
      }
      if (h.snapshot_cache && h.snapshot_cache.current) {
        const c = h.snapshot_cache.current;
        const row = el("div", "kv");
        row.append(
          el("span", "kv-k", "Snapshot as of"),
          el("span", "kv-v", `${(c.as_of_utc || "").slice(0, 19)}Z · ${c.track_count} tracks · build ${c.build_ms} ms`)
        );
        hc.appendChild(row);
      }

      const empty = document.getElementById("history-empty");
      const wrap = document.getElementById("history-chart-wrap");
      if (!hist.has_history) {
        empty.classList.remove("hidden");
        wrap.classList.add("hidden");
      } else {
        empty.classList.add("hidden");
        wrap.classList.remove("hidden");
        if (typeof window.Chart === "function") {
          try {
            if (state.charts.history) state.charts.history.destroy();
            state.charts.history = new window.Chart(document.getElementById("chart-history"), {
              type: "line",
              data: {
                labels: hist.snapshots.map((s) => (s.timestamp_utc || s.run_id).slice(0, 16)),
                datasets: [{
                  label: "Recorded Run Items",
                  data: hist.snapshots.map((s) => s.value),
                  borderColor: "#58a6ff",
                  tension: 0.2,
                }],
              },
              options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: { legend: { labels: { color: "#f0f6fc" } } },
                scales: {
                  x: { ticks: { color: "#8b949e" } },
                  y: { beginAtZero: true, ticks: { color: "#8b949e" } },
                },
              },
            });
          } catch (err) {
            chartFallback("history-chart-fallback", `History chart failed: ${err.message}. Recorded runs are listed below.`, []);
            document.getElementById("history-chart-fallback").classList.remove("hidden");
          }
        } else {
          chartFallback("history-chart-fallback", "Chart unavailable. Recorded run history is still listed below.", []);
          document.getElementById("history-chart-fallback").classList.remove("hidden");
        }
      }

      const pc = document.getElementById("engine-providers-card");
      clear(pc);
      pc.appendChild(el("h2", "", "Recorded Provider Metrics"));
      const entries = Object.entries(act.provider_metrics || {});
      if (!entries.length) {
        pc.appendChild(el("div", "muted", "No provider metrics recorded in this database."));
      } else {
        for (const [prov, metrics] of entries) {
          const row = el("div", "kv");
          row.append(el("span", "kv-k", prov), el("span", "kv-v", JSON.stringify(metrics)));
          pc.appendChild(row);
        }
      }
      setStatus("engine-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("engine-status", `Engine history unavailable: ${err.message}`, "error");
      showError(err.message);
    }
  }

  async function loadActivity() {
    setStatus("activity-status", "Loading activity…", "loading");
    try {
      const act = await apiGet("/api/v1/activity", { timeoutMs: 10000 });
      const liveCard = document.getElementById("activity-live");
      clear(liveCard);
      liveCard.appendChild(el("h2", "", "Live Engine Operations"));
      if (!act.live_operations.length) {
        liveCard.appendChild(el("div", "muted", "No active live_progress operations detected."));
      } else {
        for (const op of act.live_operations) {
          liveCard.appendChild(el("div", "row-card", `${op.label || op.operation_name} · ${op.status} · ${op.processed || 0}/${op.total ?? "?"}`));
        }
      }
      const runsCard = document.getElementById("activity-runs");
      clear(runsCard);
      runsCard.appendChild(el("h2", "", "Persisted Historical Runs"));
      if (!act.persisted_runs.length) {
        runsCard.appendChild(el("div", "muted", "No persisted runs recorded."));
      } else {
        for (const r of act.persisted_runs) {
          const row = el("div", "kv");
          row.append(el("span", "kv-k", `${r.table} · ${r.run_id}`), el("span", "kv-v", `${r.normalized_state} (${r.raw_status})`));
          runsCard.appendChild(row);
        }
      }
      setStatus("activity-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("activity-status", `Activity unavailable: ${err.message}`, "error");
    }
  }

  async function loadSheet() {
    setStatus("sheet-status", "Loading sheet status…", "loading");
    try {
      const s = await apiGet("/api/v1/sheet-status");
      const box = document.getElementById("sheet-content");
      clear(box);
      box.append(
        el("h2", "", "Google Sheets Sync Status"),
        el("p", "card-sub", s.availability_note),
        el("div", "kv", `Recorded Sheet manifests: ${JSON.stringify(s.recorded_sheet_manifest_counts)}`)
      );
      setStatus("sheet-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("sheet-status", `Sheet status unavailable: ${err.message}`, "error");
    }
  }

  async function loadOrganisation() {
    setStatus("org-status", "Loading routing snapshot…", "loading");
    try {
      const r = await apiGet("/api/v1/routing", { timeoutMs: COLD_TIMEOUT_MS });
      const box = document.getElementById("org-content");
      clear(box);
      box.appendChild(el("h2", "", "Observed Folder Placements (Local DB Snapshot)"));
      box.appendChild(el("p", "card-sub", `Destination folder verification: ${r.destination_folder_verification}. Mutations disabled in alpha.`));
      for (const [k, v] of Object.entries(r.observed_placements || {})) {
        const row = el("div", "kv");
        row.append(el("span", "kv-k", k), el("span", "kv-v", String(v)));
        box.appendChild(row);
      }
      const rowI = el("div", "kv");
      rowI.append(el("span", "kv-k", "Initial Source moves (local eligible)"), el("span", "kv-v", String(r.initial_source_moves_local_eligible_count)));
      const rowC = el("div", "kv");
      rowC.append(el("span", "kv-k", "Corrective Vault moves (local eligible)"), el("span", "kv-v", String(r.corrective_vault_moves_local_eligible_count)));
      box.append(rowI, rowC);
      setStatus("org-status", staleNote(r), staleNote(r) ? "warn" : "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("org-status", `Routing snapshot unavailable: ${err.message}`, "error");
    }
  }

  async function loadSettings() {
    setStatus("settings-status", "Loading runtime info…", "loading");
    try {
      const [h, g] = await Promise.all([apiGet("/api/v1/health", { timeoutMs: 10000 }), apiGet("/api/v1/glossary")]);
      const rt = document.getElementById("settings-runtime");
      clear(rt);
      rt.appendChild(el("h2", "", "Sanitized Runtime Info"));
      for (const [k, v] of [
        ["App Version", h.app_version],
        ["Engine Version", h.engine_version],
        ["DB Identity", h.db_identity],
        ["Schema Version", String(h.schema_version ?? "unknown")],
        ["Mode", "Strictly Read-Only (127.0.0.1)"],
      ]) {
        const row = el("div", "kv");
        row.append(el("span", "kv-k", k), el("span", "kv-v", v));
        rt.appendChild(row);
      }

      const gl = document.getElementById("settings-glossary");
      clear(gl);
      gl.appendChild(el("h2", "", "Metric Glossary & Compatibility"));
      for (const item of g.glossary || []) {
        const card = el("div", "row-card");
        card.append(el("div", "row-title", item.term), el("div", "row-meta", item.definition));
        gl.appendChild(card);
      }
      setStatus("settings-status", "", "");
    } catch (err) {
      if (isAbortError(err)) return;
      setStatus("settings-status", `Runtime info unavailable: ${err.message}`, "error");
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Wiring
  // ---------------------------------------------------------------------------------------------

  function wireEvents() {
    document.querySelectorAll(".nav-btn, .subnav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    document.getElementById("btn-refresh").addEventListener("click", async () => {
      if (state.refreshing) return; // de-duplicate rapid taps
      state.refreshing = true;
      try {
        await loadHealthBanner();
        if (state.view === "dashboard") await loadDashboard({ refresh: true });
        else switchView(state.view);
      } finally {
        state.refreshing = false;
      }
    });

    document.getElementById("dash-scope").addEventListener("change", (e) => {
      state.scope = e.target.value;
      loadDashboard();
    });

    document.getElementById("lib-search").addEventListener("input", () => {
      if (state.searchTimer) clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => {
        state.libPage = 1;
        loadLibrary();
      }, SEARCH_DEBOUNCE_MS);
    });
    for (const id of ["lib-membership", "lib-state", "lib-recon", "lib-sort"]) {
      document.getElementById(id).addEventListener("change", () => {
        state.libPage = 1;
        loadLibrary();
      });
    }
    document.getElementById("lib-prev").addEventListener("click", () => {
      if (state.libPage > 1) { state.libPage -= 1; loadLibrary(); }
    });
    document.getElementById("lib-next").addEventListener("click", () => {
      state.libPage += 1;
      loadLibrary();
    });
    document.getElementById("detail-close").addEventListener("click", () => {
      if (state.detailController) state.detailController.abort();
      document.getElementById("detail-modal").classList.add("hidden");
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden && state.detailController) state.detailController.abort();
    });

    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    wireEvents();
    loadHealthBanner();
    loadDashboard();
  });
})();
