// Campaigns and evidence page. Everything above the "page" marker is pure: data in, markup out.
class Safe {
  constructor(text) { this.text = text; }
}
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const markup = (v) => (v instanceof Safe ? v.text : Array.isArray(v) ? v.map(markup).join("") : esc(v));
// Tagged template: every value is escaped unless it is itself the result of html`...`.
const html = (parts, ...values) => new Safe(parts.reduce((out, part, i) => out + markup(values[i - 1]) + part));

const words = (s) => String(s ?? "").replace(/_/g, " ");
const when = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "–");
const STATUS_CHIPS = {
  running: "ok", done: "ok", queued: "info", claimed: "sun", paused: "bad", suppressed: "bad", exhausted: "muted", draft: "muted",
  not_queued: "muted", duplicate: "muted", error: "bad",
};
const chip = (status) => html`<span class="chip ${STATUS_CHIPS[status] ?? "info"}">${words(status)}</span>`;
const none = (text) => html`<p class="hint">${text}</p>`;

function evidenceLinks(callId) {
  if (!callId) return "–";
  const url = `/api/calls/${encodeURIComponent(callId)}/evidence`;
  return html`<a href="${url}?format=html" target="_blank" rel="noopener">View</a> · <a href="${url}?format=json" download>JSON</a>`;
}

function campaignRows(campaigns) {
  if (!campaigns.length) return none("No campaigns yet. Create one below, then import leads.");
  return html`<table><thead><tr><th>Name</th><th>Status</th><th>Mode</th><th>Leads</th></tr></thead><tbody>${campaigns.map((c) => html`<tr>
    <td><button class="btn" data-campaign="${c.id}">${c.name}</button></td><td>${chip(c.status)}</td><td>${c.mode}</td>
    <td>${Object.entries(c.items_by_state).map(([state, n]) => `${n} ${words(state)}`).join(", ") || "none"}</td></tr>`)}</tbody></table>`;
}

function funnelRows(stages) {
  return html`${stages.map((s) => {
    const share = s.of ? Math.round((100 * s.count) / s.of) : 0;
    return html`<span>${words(s.stage)}</span><span class="bar"><i style="width:${share}%"></i></span>
      <span class="mono">${s.count} of ${s.of} ${s.of_stage}</span>`;
  })}`;
}

function itemRows(items) {
  if (!items.length) return none("No leads in this campaign yet. Import a CSV file.");
  return html`<table><thead><tr><th>Lead</th><th>State</th><th>Attempts</th><th>Next attempt</th><th>Why</th><th>Evidence</th></tr></thead>
    <tbody>${items.map((i) => html`<tr><td>${i.lead_name}<br><span class="mono dim">${i.phone}</span></td><td>${chip(i.status)}</td>
    <td>${i.attempts}</td><td>${i.status === "queued" ? when(i.next_at) : "–"}</td><td>${i.reason || "–"}</td>
    <td class="nowrap">${evidenceLinks(i.last_call_id)}</td></tr>`)}</tbody></table>`;
}

function importRows(report) {
  const problems = report.rows.filter((r) => r.status !== "queued");
  return html`<p>${report.queued} queued, ${report.not_queued} stored but not queued, ${report.duplicate} duplicates, ${report.error} errors.</p>
    ${problems.length ? html`<table><tbody>${problems.slice(0, 200).map((r) => html`<tr><td class="nowrap">Row ${r.row}</td><td>${r.name}</td>
    <td>${chip(r.status)}</td><td>${r.detail}</td></tr>`)}</tbody></table>` : ""}`;
}

function decisionRows(decisions) {
  if (!decisions.length) return none("No gate decisions yet. Each call attempt adds one, whether it is allowed or not.");
  const label = (c) => (c.passed ? "✓" : c.enforced === false ? "advisory:" : "✗");
  const style = (c) => (c.passed ? "ok" : c.enforced === false ? "muted" : "bad");
  return html`<table><thead><tr><th>Time</th><th>Lead</th><th>Decision</th><th>Evidence</th></tr></thead><tbody>${decisions.map((d) => html`<tr>
    <td>${when(d.ts)}<br><span class="dim">${d.mode}</span></td><td>${d.lead_name}<br><span class="mono dim">${d.phone}</span></td>
    <td><span class="chip ${d.allowed ? "ok" : "bad"}">${d.allowed ? "allowed" : "blocked"}</span> ${d.reason}
      <div class="checks">${(d.checks ?? []).map((c) => html`<span class="chip ${style(c)}" title="${c.detail}">${label(c)} ${words(c.name)}</span>`)}</div></td>
    <td class="nowrap">${evidenceLinks(d.call_id)}</td></tr>`)}</tbody></table>`;
}

function consentRows(leads) {
  return html`<table><tbody>${leads.map((lead) => {
    const check = lead.compliance.find((c) => c.name === "consent");
    return html`<tr><td>${lead.name}</td><td><span class="chip ${check.passed ? "ok" : "bad"}">${check.passed ? "on file" : "missing"}</span>
      <div class="hint">${check.detail}</div></td></tr>`;
  })}</tbody></table>`;
}

function dncRows(entries) {
  if (!entries.length) return none("The list is empty.");
  return html`<table><tbody>${entries.map((e) => html`<tr><td class="mono">${e.phone}</td><td>${e.reason}
    <div class="hint">${when(e.created_at)}</div></td></tr>`)}</tbody></table>`;
}

function registryView(r) {
  const v = r.version;
  const policy = r.policy === "optional"
    ? html`<p class="hint">Demo setting: DNC_REGISTRY_POLICY=optional. Without a file the check shows as NOT CHECKED and does not block.</p>`
    : html`<p class="hint">Phone calls are blocked without a file that is at most ${r.max_age_days} days old and covers the area code.</p>`;
  if (!v) return html`<p><span class="chip ${r.policy === "optional" ? "muted" : "bad"}">no file loaded</span></p>${policy}`;
  return html`<p><span class="chip ${r.stale ? "bad" : "ok"}">${r.stale ? "out of date" : "current"}</span>
    ${v.numbers.toLocaleString()} numbers, downloaded ${v.downloaded_on} (${r.age_days} days ago)</p>
    <p class="hint">Area codes: ${v.area_codes.join(", ")}</p>${policy}`;
}

function auditView(a) {
  return html`<p><span class="chip ${a.ok ? "ok" : "bad"}">${a.ok ? "chain verified" : `broken at entry ${a.first_bad_seq}`}</span> ${a.entries} entries</p>
    <p class="hint">Keep a copy of this head hash somewhere else. It is what makes a rebuilt log detectable.</p><div class="hash">${a.head}</div>`;
}

// ------------------------------------------------------------------ page
const $ = (sel) => document.querySelector(sel);
const state = { campaign: null, timer: null };
const show = (sel, safe) => { $(sel).innerHTML = safe instanceof Safe ? safe.text : esc(safe); };

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (res.status === 401 && !$("#login").open) $("#login").showModal();
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = Array.isArray(body.detail) ? body.detail.map((d) => `${d.loc?.at(-1)}: ${d.msg}`).join("; ") : body.detail;
    throw new Error(detail || `Request failed (${res.status})`);
  }
  return body;
}
const post = (path, data) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data ?? {}) });

function message(text, bad = false) {
  const el = $("#message");
  el.textContent = text;
  el.hidden = !text;
  el.classList.toggle("bad", bad);
}

async function loadCampaigns() {
  show("#campaigns", campaignRows(await api("/api/campaigns")));
  if (state.campaign === null) return;
  const c = await api(`/api/campaigns/${state.campaign}`);
  $("#campaign-panel").hidden = false;
  $("#campaign-title").textContent = c.name;
  $("#campaign-label").textContent = c.label || `${c.mode} campaign, up to ${c.max_attempts} attempts on days ${c.day_offsets.join(", ")}`;
  $("#campaign-reason").textContent = c.reason;
  $("#campaign-reason").hidden = !c.reason;
  $("#campaign-start").disabled = c.status === "running";
  $("#campaign-pause").disabled = c.status !== "running";
  show("#funnel", funnelRows(c.funnel));
  show("#items", itemRows(c.items));
}

async function loadLeads() {
  const leads = await api("/api/leads");
  show("#consent", consentRows(leads));
  const select = $("#consent-form").lead;
  if (select.options.length !== leads.length) select.replaceChildren(...leads.map((l) => new Option(`${l.name} ${l.phone}`, l.id)));
  state.phones = Object.fromEntries(leads.map((l) => [l.id, l.phone]));
}

async function refresh() {
  await Promise.all([
    loadCampaigns(),
    loadLeads(),
    api("/api/decisions").then((d) => show("#decisions", decisionRows(d))),
    api("/api/dnc").then((d) => show("#dnc", dncRows(d))),
    api("/api/registry").then((r) => show("#registry", registryView(r))),
    api("/api/audit/verify").then((a) => show("#audit", auditView(a))),
  ]);
}

// Runs an action, then shows its result and the new state.
async function act(action, done) {
  try {
    const result = await action();
    message(typeof done === "function" ? done(result) : done);
    await refresh();
    return true;
  } catch (e) {
    message(e.message, true);
    return false;
  }
}

function onSubmit(sel, handler) {
  $(sel).addEventListener("submit", async (e) => {
    e.preventDefault();
    const buttons = e.target.querySelectorAll("button");
    buttons.forEach((b) => { b.disabled = true; });
    try {
      if (await handler(e.target, e.submitter)) e.target.reset();
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
    }
  });
}

$("#campaigns").addEventListener("click", (e) => {
  const button = e.target.closest("[data-campaign]");
  if (!button) return;
  state.campaign = Number(button.dataset.campaign);
  show("#import-report", "");
  loadCampaigns().catch((err) => message(err.message, true));
});
$("#campaign-start").addEventListener("click", () =>
  act(() => post(`/api/campaigns/${state.campaign}/start`), (c) => (c.status === "running" ? "Campaign started." : c.reason)));
$("#campaign-pause").addEventListener("click", () =>
  act(() => post(`/api/campaigns/${state.campaign}/pause`), "Paused. Calls in progress go on."));

onSubmit("#campaign-form", (f) => act(async () => {
  const days = f.day_offsets.value.split(",").map((d) => Number(d.trim()));
  const c = await post("/api/campaigns", {
    name: f.elements.name.value, mode: f.mode.value, day_offsets: days, max_attempts: days.length, max_concurrent: Number(f.max_concurrent.value),
  });
  state.campaign = c.id;
}, "Campaign created. Import leads, then start it."));

onSubmit("#import-form", (f) => act(async () => {
  const report = await api(`/api/campaigns/${state.campaign}/import`, { method: "POST", body: new FormData(f) });
  show("#import-report", importRows(report));
  return report;
}, (r) => `Import finished: ${r.queued} queued.`));

onSubmit("#registry-form", (f) => act(() => api("/api/registry", { method: "POST", body: new FormData(f) }),
  (v) => `Registry file loaded: ${v.numbers.toLocaleString()} numbers.`));

onSubmit("#consent-form", (f) => act(() => post(`/api/leads/${f.lead.value}/consent`, {
  phone: state.phones[f.lead.value],
  seller: f.seller.value,
  text: f.elements.text.value,
  source_url: f.source_url.value,
  captured_at: new Date(f.captured_at.value).toISOString(),
  ai_voice_disclosed: f.ai_voice_disclosed.checked,
  not_condition_of_purchase: f.not_condition_of_purchase.checked,
}), (c) => (c.satisfies_gate ? "Consent recorded." : `Recorded, but calls stay blocked: ${c.problem}.`)));

onSubmit("#dnc-form", (f, button) => {
  const body = { phone: f.phone.value, reason: f.reason.value };
  return button?.value === "remove"
    ? act(() => post("/api/dnc/remove", body), (r) => `${r.phone} may be called again.`)
    : act(() => post("/api/dnc", body), (r) => (r.added ? `${r.phone} will not be called again.` : `${r.phone} was already on the list.`));
});

$("#login").addEventListener("cancel", (e) => e.preventDefault());
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#login-error").textContent = "";
  const res = await fetch("/api/login", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: $("#login-token").value.trim() }),
  }).catch(() => null);
  if (!res?.ok) {
    $("#login-error").textContent = !res ? "The server did not answer."
      : res.status === 429 ? "Too many attempts. Wait a minute and try again." : "That token is not correct.";
    return;
  }
  $("#login-token").value = "";
  $("#login").close();
  message("");
  start();
});

async function start() {
  clearInterval(state.timer);
  try {
    await refresh();
  } catch (e) {
    if ($("#login").open) return;
    message(e.message, true);
  }
  state.timer = setInterval(() => { if (!document.hidden && !$("#login").open) refresh().catch(() => {}); }, 5000);
}
start();
