"use strict";

const state = {
  csrf: "",
  mutations: false,
  page: 1,
  pageSize: 50,
  total: 0,
  session: null,
};

const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmtPct = (n) => `${Number(n || 0).toFixed(1)}%`;

function toast(msg, ms = 3200) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function api(path, options = {}) {
  const opts = { method: options.method || "GET", credentials: "same-origin", headers: { "Accept": "application/json" } };
  if (opts.method !== "GET") {
    opts.headers["Content-Type"] = "application/json";
    if (state.csrf) opts.headers["X-MusicVault-CSRF"] = state.csrf;
  }
  if (options.body !== undefined) opts.body = JSON.stringify(options.body);
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch (_) { data = null; }
  if (!res.ok) {
    const detail = data && (data.detail || data.error) ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `HTTP ${res.status}`;
    throw new Error(detail);
  }
  return data;
}

function statusClass(s) { return ["verified","accepted","manual","candidate","held","conflict","missing"].includes(s) ? s : ""; }
function stateTag(s) { return `<span class="tag ${statusClass(s)}">${esc(s || "missing")}</span>`; }

function table(cols, rows, rowAttrs) {
  if (!rows || !rows.length) return `<div class="muted" style="padding:10px">No rows.</div>`;
  const head = cols.map((c) => `<th>${esc(c.label)}</th>`).join("");
  const body = rows.map((r, i) => {
    const attrs = rowAttrs ? rowAttrs(r, i) : "";
    return `<tr ${attrs}>${cols.map((c) => `<td>${c.render ? c.render(r) : esc(r[c.key] ?? "")}</td>`).join("")}</tr>`;
  }).join("");
  return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

function showTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
  if (name === "dashboard") loadDashboard();
  if (name === "library") loadTracks();
  if (name === "review") loadReview();
  if (name === "duplicates") loadDuplicates();
  if (name === "organisation") loadOrgStatus();
  if (name === "jobs") loadJobs();
  if (name === "settings") loadSettings();
}

async function loadHealth() {
  try {
    const h = await api("/api/v3/health");
    const pills = [];
    pills.push(`<span class="status-pill ${h.db && h.db.available && h.db.integrity_ok ? "ok" : "warn"}">${h.db && h.db.available ? "V3 DB" : "No V3 DB"}</span>`);
    pills.push(`<span class="status-pill ${h.mutations_enabled ? "warn" : ""}">Mutations ${h.mutations_enabled ? "ON" : "OFF"}</span>`);
    pills.push(`<span class="status-pill">Loopback</span>`);
    $("statusPills").innerHTML = pills.join("");
    state.mutations = !!h.mutations_enabled;
    if (h.authenticated_session && h.csrf_token) state.csrf = h.csrf_token;
    document.querySelectorAll("button[data-mutation]").forEach((b) => { b.disabled = !state.mutations; });
    const sess = await api("/api/v3/session");
    state.session = sess;
    state.csrf = sess.csrf_token;
    state.mutations = !!sess.mutations_enabled;
    document.querySelectorAll("button[data-mutation]").forEach((b) => { b.disabled = !state.mutations; });
  } catch (e) {
    $("statusPills").innerHTML = `<span class="status-pill warn">${esc(e.message)}</span>`;
  }
}

async function loadDashboard() {
  try {
    const d = await api("/api/v3/dashboard");
    const cov = d.coverage || {};
    const cards = [];
    cards.push(stat("Exact Drive IDs", d.total_exact_ids));
    for (const f of ["genre", "subgenre", "bpm", "key"]) {
      const fcov = cov.fields && cov.fields[f];
      cards.push(stat(`${f} accepted+`, `${fcov ? fcov.accepted_equivalent : 0}`, `<div class="meter"><span style="width:${Math.min(100, Number(fcov ? fcov.coverage_percent : 0))}%"></span></div>${fcov ? fmtPct(fcov.coverage_percent) : "0%"} of exact IDs`));
    }
    cards.push(stat("Route-ready parent", d.organisation ? d.organisation.route_ready_with_parent : 0, "Planned/projected only"));
    cards.push(stat("Physical verified", d.organisation ? d.organisation.verified : 0, "No live moves before gate"));
    cards.push(stat("Unresolved conflicts", d.unresolved_conflicts));
    cards.push(stat("Manual locks", d.manual_locks));
    $("dashboardCards").innerHTML = cards.join("");

    const rows = [];
    for (const f of ["genre", "subgenre", "bpm", "key"]) {
      const fcov = cov.fields && cov.fields[f];
      if (!fcov) continue;
      rows.push({ field: f, accepted: fcov.counts.accepted, verified: fcov.counts.verified, manual: fcov.counts.manual, candidate: fcov.counts.candidate, held: fcov.counts.held, conflict: fcov.counts.conflict, missing: fcov.counts.missing, pct: fcov.coverage_percent });
    }
    $("coverageTable").innerHTML = table([
      { label: "Field", key: "field" },
      { label: "Accepted", key: "accepted" },
      { label: "Verified", key: "verified" },
      { label: "Manual", key: "manual" },
      { label: "Candidate", key: "candidate" },
      { label: "Held", key: "held" },
      { label: "Conflict", key: "conflict" },
      { label: "Missing", key: "missing" },
      { label: "Coverage", render: (r) => `${fmtPct(r.pct)}` },
    ], rows);

    const bench = await api("/api/v3/benchmarks");
    $("benchmarkList").innerHTML = table([
      { label: "Case", render: (r) => esc(r.label) },
      { label: "Present", render: (r) => r.present_in_db ? "yes" : "no" },
      { label: "BPM", render: (r) => esc(r.files && r.files.bpm ? `${r.files.bpm.value || "—"} (${r.files.bpm.state})` : "—") },
      { label: "Key", render: (r) => esc(r.files && r.files.key ? `${r.files.key.value || "—"} (${r.files.key.state})` : "—") },
      { label: "Parent", render: (r) => esc(r.files && r.files.genre ? `${r.files.genre.value || "—"} (${r.files.genre.state})` : "—") },
      { label: "Subgenre", render: (r) => esc(r.files && r.files.subgenre ? `${r.files.subgenre.value || "—"} (${r.files.subgenre.state})` : "—") },
    ], bench);
  } catch (e) { $("dashboardCards").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}

function stat(label, value, hint = "") {
  return `<div class="stat"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div>${hint ? `<div class="hint">${hint}</div>` : ""}</div>`;
}

async function loadTracks() {
  const params = new URLSearchParams({
    query: $("trackQuery").value.trim(),
    status: $("trackStatus").value,
    field: $("trackField").value,
    state: $("trackState").value,
    page: String(state.page),
    page_size: String(state.pageSize),
    sort: $("trackSort").value,
    order: "asc",
  });
  try {
    const d = await api(`/api/v3/tracks?${params.toString()}`);
    state.total = d.total;
    const rows = d.items || [];
    $("trackTable").innerHTML = table([
      { label: "Artist", key: "embedded_artist" },
      { label: "Title", key: "embedded_title" },
      { label: "Genre", render: (r) => r.genre ? `${esc(r.genre)} ${stateTag(r.genre_state)}` : stateTag(r.genre_state || "missing") },
      { label: "Subgenre", render: (r) => r.subgenre ? `${esc(r.subgenre)} ${stateTag(r.subgenre_state)}` : stateTag(r.subgenre_state || "missing") },
      { label: "BPM", render: (r) => r.bpm ? `${esc(r.bpm)} ${stateTag(r.bpm_state)}` : stateTag(r.bpm_state || "missing") },
      { label: "Key", render: (r) => r.key ? `${esc(r.key)} ${stateTag(r.key_state)}` : stateTag(r.key_state || "missing") },
      { label: "Status", render: (r) => stateTag(r.overall_status) },
      { label: "Route", render: (r) => esc(r.desired_path || "") },
    ], rows, (r) => `class="clickable" data-file-id="${esc(r.file_id)}"`);
    document.querySelectorAll("#trackTable tr[data-file-id]").forEach((tr) => tr.addEventListener("click", () => openTrack(tr.dataset.fileId)));
    const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
    $("trackPager").innerHTML = `<button class="small" id="prevPage" ${state.page <= 1 ? "disabled" : ""}>Prev</button><span>Page ${state.page} / ${pages} · ${state.total} IDs</span><button class="small" id="nextPage" ${state.page >= pages ? "disabled" : ""}>Next</button>`;
    $("prevPage") && $("prevPage").addEventListener("click", () => { state.page = Math.max(1, state.page - 1); loadTracks(); });
    $("nextPage") && $("nextPage").addEventListener("click", () => { state.page = Math.min(pages, state.page + 1); loadTracks(); });
  } catch (e) { $("trackTable").innerHTML = `<div class="muted" style="padding:10px">${esc(e.message)}</div>`; }
}

async function openTrack(fileId) {
  $("modal").classList.remove("hidden");
  $("modalTitle").textContent = "Track detail";
  $("modalBody").innerHTML = `<div class="muted">Loading…</div>`;
  try {
    const d = await api(`/api/v3/tracks/${encodeURIComponent(fileId)}`);
    const f = d.file || {};
    const dec = d.decisions || {};
    let html = `<dl class="kv"><dt>Drive ID</dt><dd>${esc(f.file_id)}</dd><dt>Artist / Title</dt><dd>${esc(f.embedded_artist)} — ${esc(f.embedded_title)}</dd><dt>Filename</dt><dd>${esc(f.file_name)}</dd><dt>Membership</dt><dd>${esc(f.membership_status)} · ${esc(f.observed_root_role)}</dd><dt>Observed path</dt><dd>${esc(f.observed_path)}</dd><dt>Drive link</dt><dd><a href="${esc(d.drive_link)}" target="_blank" rel="noopener">${esc(d.drive_link)}</a></dd></dl>`;
    html += `<h3>Field decisions</h3><div class="table-wrap">${table([
      { label: "Field", render: (r) => esc(r[0]) },
      { label: "Value", render: (r) => esc(r[1].value || "") },
      { label: "State", render: (r) => stateTag(r[1].state) },
      { label: "Confidence", render: (r) => esc(r[1].confidence || "") },
      { label: "Reason", render: (r) => esc(r[1].reason || "") },
      { label: "Revision", render: (r) => esc(r[1].revision) },
    ], Object.entries(dec))}</div>`;
    if (d.locks && Object.keys(d.locks).length) {
      html += `<h3>Manual locks (authoritative)</h3><div class="table-wrap">${table([
        { label: "Field", render: (r) => esc(r[0]) }, { label: "Value", render: (r) => esc(r[1].value) }, { label: "Actor", render: (r) => esc(r[1].actor) }, { label: "Note", render: (r) => esc(r[1].note || "") },
      ], Object.entries(d.locks))}</div>`;
      if (state.mutations) {
        html += `<div class="actions" style="margin-top:8px">` + Object.keys(d.locks).map((field) => `<button class="small ghost" data-clear-lock="${esc(field)}">Clear ${esc(field)} lock</button>`).join("") + `</div>`;
      }
    }
    const uf = d.user_fields || {};
    if (state.mutations) {
      html += `<h3>Owner fields (notes / optional energy & filth)</h3><div class="form-grid"><label>Notes<input id="ufNotes" maxlength="5000" value="${esc(uf.notes || "")}"></label><label>Energy<select id="ufEnergy"><option value="">(none)</option>${["LOW","MEDIUM","HIGH","1","2","3","4","5"].map((v) => `<option value="${v}" ${uf.energy === v ? "selected" : ""}>${v}</option>`).join("")}</select></label><label>Filth<select id="ufFilth"><option value="">(none)</option>${["LOW","MEDIUM","HIGH","1","2","3","4","5"].map((v) => `<option value="${v}" ${uf.filth === v ? "selected" : ""}>${v}</option>`).join("")}</select></label></div><div class="actions" style="margin-top:8px"><button class="small primary" id="saveUserFields">Save owner fields</button></div>`;
      html += `<h3>Set explicit manual lock</h3><div class="form-grid"><label>Field<select id="lockField"><option>genre</option><option>subgenre</option><option>bpm</option><option>key</option></select></label><label>Value<input id="lockValue" maxlength="160" placeholder="e.g. Hardstyle, Rawstyle, 155, 1A"></label><label>Note<input id="lockNote" maxlength="500"></label></div><div class="actions" style="margin-top:8px"><button class="small primary" id="setLockBtn">Set lock</button></div>`;
    }
    if (d.organisation) {
      html += `<h3>Organisation</h3><dl class="kv"><dt>Desired path</dt><dd>${esc(d.organisation.desired_path)}</dd><dt>Observed path</dt><dd>${esc(d.organisation.observed_path)}</dd><dt>Physical status</dt><dd>${stateTag(d.organisation.physical_status)}</dd><dt>Plan digest</dt><dd>${esc(d.organisation.plan_digest)}</dd></dl>`;
    }
    if (d.conflicts && d.conflicts.length) {
      html += `<h3>Visible conflicts</h3><div class="table-wrap">${table([
        { label: "Field", key: "field_name" }, { label: "Existing", key: "existing_value" }, { label: "Incoming", key: "incoming_value" }, { label: "Sources", render: (r) => esc(`${r.existing_source} vs ${r.incoming_source}`) }, { label: "Resolved", render: (r) => r.resolved ? "yes" : "no" },
      ], d.conflicts)}</div>`;
    }
    html += `<h3>Evidence (${(d.evidence || []).length})</h3><div class="table-wrap">${table([
      { label: "Field", key: "field_name" }, { label: "Value", key: "value_text" }, { label: "Family", key: "source_family" }, { label: "Provider", key: "provider" }, { label: "Confidence", key: "confidence" }, { label: "Scope", key: "identity_scope" }, { label: "Verification", key: "verification" }, { label: "Stale", render: (r) => r.is_stale ? "yes" : "no" },
    ], d.evidence || [])}</div>`;
    if (d.ledger && d.ledger.length) {
      html += `<h3>Migration / exclusion ledger</h3><div class="table-wrap">${table([
        { label: "Field", key: "field_name" }, { label: "Disposition", key: "disposition" }, { label: "Reason", key: "reason" },
      ], d.ledger)}</div>`;
    }
    html += `<h3>Recent history</h3><div class="table-wrap">${table([
      { label: "Field", key: "field_name" }, { label: "Old", render: (r) => esc(`${r.old_value || ""} (${r.old_state || ""})`) }, { label: "New", render: (r) => esc(`${r.new_value || ""} (${r.new_state || ""})`) }, { label: "Actor", key: "actor" }, { label: "Reason", key: "reason" },
    ], (d.history || []).slice(0, 20))}</div>`;
    $("modalBody").innerHTML = html;
    document.querySelectorAll("[data-clear-lock]").forEach((b) => b.addEventListener("click", async () => {
      try {
        await api("/api/v3/locks", { method: "POST", body: { file_id: fileId, field: b.dataset.clearLock, action: "clear" } });
        toast("Manual lock cleared");
        openTrack(fileId);
      } catch (e) { toast(e.message, 5000); }
    }));
    if ($("saveUserFields")) {
      $("saveUserFields").addEventListener("click", async () => {
        try {
          await api(`/api/v3/tracks/${encodeURIComponent(fileId)}/fields`, { method: "POST", body: { fields: { notes: $("ufNotes").value, energy: $("ufEnergy").value, filth: $("ufFilth").value } } });
          toast("Owner fields saved");
        } catch (e) { toast(e.message, 5000); }
      });
    }
    if ($("setLockBtn")) {
      $("setLockBtn").addEventListener("click", async () => {
        try {
          await api("/api/v3/locks", { method: "POST", body: { file_id: fileId, field: $("lockField").value, action: "set", value: $("lockValue").value, note: $("lockNote").value } });
          toast("Manual lock set (authoritative)");
          openTrack(fileId);
        } catch (e) { toast(e.message, 5000); }
      });
    }
  } catch (e) { $("modalBody").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}

async function loadReview() {
  try {
    const d = await api("/api/v3/review?limit=200");
    $("reviewCounts").innerHTML = Object.entries(d.counts || {}).map(([k,v]) => `<span class="chip">${esc(k)}: ${esc(v)}</span>`).join("") || `<span class="chip">No review items</span>`;
    $("reviewTable").innerHTML = table([
      { label: "Track", render: (r) => `<a href="#" data-open="${esc(r.file_id)}">${esc(r.embedded_artist || "")} — ${esc(r.embedded_title || r.file_name || r.file_id)}</a>` },
      { label: "Field", key: "field_name" }, { label: "Value (unverified)", key: "value" }, { label: "State", render: (r) => stateTag(r.state) }, { label: "Reason", key: "reason" },
      { label: "Actions", render: (r) => state.mutations ? `<button class="small primary" data-review="accept" data-fid="${esc(r.file_id)}" data-field="${esc(r.field_name)}">Accept</button> <button class="small ghost" data-review="hold" data-fid="${esc(r.file_id)}" data-field="${esc(r.field_name)}">Hold</button> <button class="small ghost" data-review="reject" data-fid="${esc(r.file_id)}" data-field="${esc(r.field_name)}">Reject</button>` : "" },
    ], d.items || []);
    document.querySelectorAll("[data-review]").forEach((b) => b.addEventListener("click", async (ev) => {
      ev.preventDefault();
      try {
        await api("/api/v3/review/action", { method: "POST", body: { file_id: b.dataset.fid, field: b.dataset.field, action: b.dataset.review } });
        toast(`Review ${b.dataset.review}: ${b.dataset.field}`);
        loadReview();
      } catch (e) { toast(e.message, 5000); }
    }));
    $("conflictTable").innerHTML = table([
      { label: "Track", render: (r) => `<a href="#" data-open="${esc(r.file_id)}">${esc(r.embedded_artist || "")} — ${esc(r.embedded_title || r.file_id)}</a>` },
      { label: "Field", key: "field_name" }, { label: "Existing", key: "existing_value" }, { label: "Incoming", key: "incoming_value" }, { label: "Sources", render: (r) => esc(`${r.existing_source} / ${r.incoming_source}`) },
    ], d.conflicts || []);
    document.querySelectorAll("[data-open]").forEach((a) => a.addEventListener("click", (ev) => { ev.preventDefault(); openTrack(a.dataset.open); }));
  } catch (e) { $("reviewTable").innerHTML = `<div class="muted" style="padding:10px">${esc(e.message)}</div>`; }
}

async function loadDuplicates() {
  try {
    const d = await api("/api/v3/duplicates");
    const groups = (d.exact_md5_groups || []).map((g) => `<div class="chip">MD5 ${esc(g.md5.slice(0,12))}… · ${esc(g.n)} files</div>`).join("");
    $("duplicateGroups").innerHTML = groups || `<div class="muted">No exact duplicate groups.</div>`;
    $("duplicateTable").innerHTML = table([
      { label: "File ID", key: "file_id" }, { label: "Duplicate ID", key: "duplicate_file_id" }, { label: "Kind", key: "kind" }, { label: "Artist", key: "embedded_artist" }, { label: "Title", key: "embedded_title" },
    ], d.links || []);
  } catch (e) { $("duplicateGroups").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}

let lastPlan = null;
async function loadPlan(persist = false) {
  try {
    const d = await api("/api/v3/organisation/plan");
    lastPlan = d;
    const c = d.counts || {};
    $("planSummary").innerHTML = [
      stat("Planned", c.planned || 0), stat("Verified", c.verified || 0), stat("Held", c.held || 0),
      stat("Source → Vault", c.source_planned || 0), stat("Vault corrections", c.vault_correction_planned || 0),
      stat("Folders to create", (d.folders || []).length),
    ].join("");
    $("planTable").innerHTML = `<div class="muted" style="margin-bottom:8px">Plan digest: ${esc(d.plan_digest)} · blocked reasons: ${esc(JSON.stringify(d.blocked_reasons || {}))}</div>` + table([
      { label: "File ID", key: "file_id" }, { label: "Artist / Title", render: (r) => esc(`${r.artist || ""} — ${r.title || r.file_name || ""}`) }, { label: "Desired route", key: "desired_path" }, { label: "Observed", key: "observed_path" }, { label: "Status", render: (r) => stateTag(r.status) }, { label: "Blockers", render: (r) => esc((r.blockers || []).join("; ")) },
    ], (d.items || []).slice(0, 500));
  } catch (e) { $("planSummary").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}

async function loadOrgStatus() {
  try {
    const d = await api("/api/v3/organisation/status");
    $("orgStatus").innerHTML = table([
      { label: "Journal", key: "journal_id" }, { label: "Operation", key: "operation" }, { label: "File ID", key: "file_id" }, { label: "Status", render: (r) => stateTag(r.status) }, { label: "After path", key: "after_path" }, { label: "Updated", key: "updated_utc" },
    ], (d.journal || []).slice(0, 50)) + `<div class="muted" style="margin-top:8px">Rollback manifests: ${esc((d.manifests || []).length)} · no live move executed by this app.</div>`;
  } catch (e) { $("orgStatus").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}

async function loadJobs() {
  try {
    const jobs = await api("/api/v3/jobs?limit=100");
    $("jobsTable").innerHTML = table([
      { label: "Job ID", key: "job_id" }, { label: "Type", key: "job_type" }, { label: "Status", render: (r) => stateTag(r.status) }, { label: "Stage", key: "stage" },
      { label: "Progress", render: (r) => `${esc(r.processed)} / ${esc(r.total)}` }, { label: "Updated", key: "updated_utc" },
      { label: "Actions", render: (r) => state.mutations ? `<button class="small ghost" data-job-detail="${esc(r.job_id)}">Details</button>` + (["running","queued"].includes(r.status) ? ` <button class="small ghost" data-job-pause="${esc(r.job_id)}">Pause</button> <button class="small ghost" data-job-cancel="${esc(r.job_id)}">Cancel</button>` : "") + (r.status === "paused" ? ` <button class="small ghost" data-job-resume="${esc(r.job_id)}">Resume</button>` : "") : "" },
    ], jobs || []);
    document.querySelectorAll("[data-job-detail]").forEach((b) => b.addEventListener("click", async () => {
      const d = await api(`/api/v3/jobs/${encodeURIComponent(b.dataset.jobDetail)}`);
      $("modal").classList.remove("hidden"); $("modalTitle").textContent = `Job ${d.job.job_id}`;
      $("modalBody").innerHTML = `<pre>${esc(JSON.stringify(d, null, 2))}</pre>`;
    }));
    document.querySelectorAll("[data-job-cancel]").forEach((b) => b.addEventListener("click", async () => { await api(`/api/v3/jobs/${encodeURIComponent(b.dataset.jobCancel)}/cancel`, {method:"POST", body:{}}); loadJobs(); }));
    document.querySelectorAll("[data-job-pause]").forEach((b) => b.addEventListener("click", async () => { await api(`/api/v3/jobs/${encodeURIComponent(b.dataset.jobPause)}/pause`, {method:"POST", body:{}}); loadJobs(); }));
    document.querySelectorAll("[data-job-resume]").forEach((b) => b.addEventListener("click", async () => { await api(`/api/v3/jobs/${encodeURIComponent(b.dataset.jobResume)}/resume`, {method:"POST", body:{}}); loadJobs(); }));
  } catch (e) { $("jobsTable").innerHTML = `<div class="muted" style="padding:10px">${esc(e.message)}</div>`; }
}

async function loadSettings() {
  try {
    const s = await api("/api/v3/settings");
    const kv = [
      ["App version", s.version], ["Database", s.db ? s.db.db_path : "not configured"],
      ["Schema", s.db ? `${s.db.schema_id} v${s.db.schema_version}` : "n/a"],
      ["Integrity", s.db && s.db.available ? (s.db.integrity_ok ? "ok" : "FAIL") : "n/a"],
      ["Config namespace", s.config_dir], ["Export root", s.export_root],
      ["Mutations", s.mutations_enabled ? "ON" : "OFF (default)"],
      ["Live Drive authorised", s.live_drive_authorised ? "yes" : "no (HOLD)"],
      ["Dry run", s.dry_run ? "yes" : "no"],
      ["No acoustic runtime", "yes"],
      ["Secrets", Object.entries(s.secrets || {}).map(([k,v]) => `${k}=${v}`).join(", ")],
    ];
    $("settingsView").innerHTML = `<dl class="kv">${kv.map(([k,v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
    const sh = await api("/api/v3/sheet/status");
    $("sheetView").innerHTML = `<dl class="kv"><dt>Title</dt><dd>${esc(sh.title)}</dd><dt>V3 Sheet ID</dt><dd>${esc(sh.v3_sheet_id || "not created yet")}</dd><dt>Distinct from legacy</dt><dd>${sh.distinct_from_legacy ? "yes" : "pending"}</dd><dt>Legacy Sheet writes</dt><dd>forbidden</dd></dl>`;
  } catch (e) { $("settingsView").innerHTML = `<div class="muted">${esc(e.message)}</div>`; }
}

async function startJob(jobType, params = {}) {
  try {
    const res = await api("/api/v3/jobs", { method: "POST", body: { job_type: jobType, params } });
    toast(`Job started: ${res.job_id}`);
    loadJobs();
  } catch (e) { toast(e.message, 5000); }
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
  $("trackFilters").addEventListener("submit", (ev) => { ev.preventDefault(); state.page = 1; loadTracks(); });
  $("refreshReview").addEventListener("click", loadReview);
  $("refreshJobs").addEventListener("click", loadJobs);
  $("loadPlan").addEventListener("click", () => loadPlan(false));
  $("persistPlan").addEventListener("click", async () => { if (!state.mutations) return toast("Mutations OFF"); try { await api("/api/v3/organisation/plan", { method: "POST", body: { persist: true } }); toast("Plan state saved"); loadOrgStatus(); } catch (e) { toast(e.message, 5000); } });
  $("startResolve").addEventListener("click", () => startJob("resolve_library", { confirm: true }));
  $("runExport").addEventListener("click", () => startJob("export_reports", {}));
  $("runBackup").addEventListener("click", () => startJob("backup", { label: "local-ui", confirm: true }));
  $("stageSheet").addEventListener("click", () => startJob("sheet_local_stage", { confirm: true }));
  $("closeModal").addEventListener("click", () => $("modal").classList.add("hidden"));
  $("modal").addEventListener("click", (ev) => { if (ev.target === $("modal")) $("modal").classList.add("hidden"); });
  loadHealth().then(() => showTab("dashboard"));
  setInterval(() => { if (document.getElementById("tab-jobs").classList.contains("active")) loadJobs(); }, 4000);
});
