// SunPeak Voice Ops dashboard: leads, live call view, event timeline, results.
const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const words = (s) => String(s ?? "").replace(/_/g, " ");

const TOOL_LABELS = {
  verify_address: ["Geocode address", "OpenStreetMap"],
  record_answers: ["Record answers", "facts"],
  estimate_savings: ["Solar estimate", "solar model"],
  check_availability: ["Survey slots", "Cal.com"],
  book_appointment: ["Book site survey", "Cal.com"],
  transfer_to_human: ["Warm transfer", "Twilio"],
  add_to_dnc: ["Add to do-not-call", "DNC list"],
  decline_recording: ["Stop recording", "agent"],
  end_call: ["End call", "agent"],
};
const STEP_LABELS = {
  summary: ["Summary + lead score", "LLM"],
  crm: ["CRM sync", "HubSpot"],
  email: ["Email recording", "Resend"],
  slack: ["Slack alert", "Slack"],
};

const CALL_CHIPS = {
  completed: "ok", blocked: "bad", failed: "bad", in_progress: "sun", processing: "info", dialing: "info", no_answer: "muted",
};
const TRANSFER_LABELS = {
  connected: ["ok", "Transfer accepted"],
  no_answer: ["bad", "Nobody accepted the transfer"],
  failed: ["bad", "Transfer failed"],
};

const DELAY_PARTS = {
  turn_end: "deciding the caller has finished", stt: "Deepgram", claude: "Claude", tools: "tools",
  first_sentence: "first sentence", voice: "Cartesia", other: "other",
};

const state = {
  ws: null,
  refresh: null,
  status: null,
  callId: null,
  live: false,
  pc: null,
  startedAt: null,
  timer: null,
  latencies: [],
  delayParts: [],
  tools: 0,
  turns: 0,
  pending: {}, // tool/step name -> timeline <li>
};

// ------------------------------------------------------------------ API
async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (res.status === 401) showLogin();
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${res.status})`);
  }
  return res.json();
}

// ---------------------------------------------------------------- login
function showLogin() {
  if (!$("#login").open) $("#login").showModal();
}

$("#login").addEventListener("cancel", (e) => e.preventDefault()); // Escape must not reveal an empty dashboard

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#login-error").textContent = "";
  const res = await fetch("/api/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: $("#login-token").value.trim() }),
  }).catch(() => null);
  if (!res?.ok) {
    $("#login-error").textContent = !res ? "The server did not answer."
      : res.status === 429 ? "Too many attempts. Wait a minute and try again." : "That token is not correct.";
    return;
  }
  $("#login-token").value = "";
  $("#login").close();
  start();
});

// --------------------------------------------------------------- header
async function loadStatus() {
  const s = (state.status = await api("/api/status"));
  const pills = [];
  for (const [k, ok] of Object.entries(s.voice)) pills.push(`<span class="pill ${ok ? "live" : "missing"}">${k}</span>`);
  for (const [k, mode] of Object.entries(s.integrations)) pills.push(`<span class="pill ${mode === "live" ? "live" : ""}" title="${mode}">${k} · ${mode}</span>`);
  $("#integrations").innerHTML = pills.join("");
}

// ---------------------------------------------------------------- leads
async function loadLeads() {
  const leads = await api("/api/leads");
  const tpl = $("#lead-tpl");
  const box = $("#leads");
  box.innerHTML = "";
  for (const lead of leads) {
    const el = tpl.content.cloneNode(true);
    el.querySelector(".lead-name").textContent = lead.name;
    el.querySelector(".lead-meta").textContent = `${lead.phone} · ${lead.local_time ?? "?"} local`;
    const chip = el.querySelector(".chip");
    chip.textContent = lead.callable ? "callable" : "phone blocked";
    chip.className = `chip ${lead.callable ? "ok" : "bad"}`;
    const failed = lead.compliance.filter((c) => !c.passed && c.enforced !== false).map((c) => c.detail);
    el.querySelector(".lead-reason").textContent = failed.length ? failed.join(" · ") : lead.address;
    el.querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => startCall(lead, b.dataset.mode));
      if (b.dataset.mode === "phone" && state.status && !state.status.phone_ready) b.title = "Twilio not configured";
    });
    box.appendChild(el);
  }
}

async function loadCalls() {
  const calls = await api("/api/calls");
  $("#calls").innerHTML = calls.length
    ? calls.map((c) => {
        const cls = CALL_CHIPS[c.status] || "";
        const score = c.status === "completed" && c.summary?.score != null ? ` · ${c.summary.score}` : "";
        const result = c.status === "no_answer" ? c.outcome : c.disposition;
        return `<div class="call-row ${c.id === state.callId ? "active" : ""}" data-id="${c.id}">
          <span class="who">${esc(c.lead_name)}</span><span class="chip ${cls}">${esc(words(c.status))}${score}</span>
          <span class="when">${new Date(c.created_at).toLocaleTimeString()} · ${esc(c.mode)}${result ? " · " + esc(words(result)) : ""}</span>
        </div>`;
      }).join("")
    : `<div class="hint" style="padding:4px 4px">No calls yet.</div>`;
  document.querySelectorAll(".call-row").forEach((r) => r.addEventListener("click", () => openCall(r.dataset.id)));
}

// ------------------------------------------------------------ call flow
function resetView(title, sub) {
  $("#call-title").textContent = title;
  $("#call-sub").textContent = sub;
  $("#transcript").innerHTML = "";
  $("#timeline").innerHTML = "";
  $("#result").hidden = true;
  Object.assign(state, { latencies: [], delayParts: [], tools: 0, turns: 0, pending: {} });
  renderCost(null);
  renderMetrics();
}

async function startCall(lead, mode) {
  if (state.live) return alert("A call is already in progress.");
  resetView(`Calling ${lead.name}`, { phone: `Dialing ${lead.phone} via Twilio…`, browser: "Browser session: allow your microphone.", simulated: "Dry run: scripted lead, real APIs." }[mode]);
  let res;
  try {
    res = await api("/api/calls", { method: "POST", body: JSON.stringify({ lead_id: lead.id, mode }) });
  } catch (e) {
    $("#call-sub").textContent = e.message;
    return;
  }
  state.callId = res.call_id;
  await openCall(res.call_id, { keepView: true });
  if (res.status !== "dialing") {
    $("#call-sub").textContent = res.reason;
    loadCalls();
    return;
  }
  setLive(true);
  $("#hangup").hidden = mode === "simulated";
  if (mode === "browser") {
    try {
      await connectBrowser(res.call_id);
    } catch (e) {
      $("#call-sub").textContent = `Could not start audio: ${e.message}`;
      endBrowser();
      setLive(false);
      // Give the number up now; otherwise the next call waits for the server's timeout.
      await api(`/api/calls/${res.call_id}/hangup`, { method: "POST" }).catch(() => {});
    }
  }
  loadCalls();
}

async function connectBrowser(callId) {
  const pc = (state.pc = new RTCPeerConnection({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }] }));
  const mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  // Pipecat's SmallWebRTC expects transceiver 0 = audio, 1 = video.
  pc.addTransceiver(mic.getAudioTracks()[0], { direction: "sendrecv", streams: [mic] });
  pc.addTransceiver("video", { direction: "sendrecv" });
  pc.createDataChannel("chat");
  pc.ontrack = (e) => { if (e.track.kind === "audio") $("#remote-audio").srcObject = new MediaStream([e.track]); };
  pc.onconnectionstatechange = () => {
    if (["disconnected", "failed", "closed"].includes(pc.connectionState)) endBrowser();
  };
  await pc.setLocalDescription(await pc.createOffer());
  await new Promise((resolve) => {
    if (pc.iceGatheringState === "complete") return resolve();
    const check = () => pc.iceGatheringState === "complete" && resolve();
    pc.addEventListener("icegatheringstatechange", check);
    setTimeout(resolve, 2500);
  });
  const answer = await api(`/api/offer?call_id=${encodeURIComponent(callId)}`, {
    method: "POST",
    body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type }),
  });
  await pc.setRemoteDescription(answer);
  state.mic = mic;
}

function endBrowser() {
  if (state.pc) { state.pc.close(); state.pc = null; }
  if (state.mic) { state.mic.getTracks().forEach((t) => t.stop()); state.mic = null; }
}

function setLive(live) {
  state.live = live;
  $("#hangup").hidden = !live;
  clearInterval(state.timer);
  const t = $("#call-timer");
  t.classList.toggle("running", live);
  if (live) {
    state.startedAt = Date.now();
    t.textContent = "00:00";
    state.timer = setInterval(() => {
      const s = Math.floor((Date.now() - state.startedAt) / 1000);
      t.textContent = `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
    }, 500);
  }
}

$("#hangup").addEventListener("click", async () => {
  try { await api(`/api/calls/${state.callId}/hangup`, { method: "POST" }); } catch { endBrowser(); setLive(false); }
});

// ------------------------------------------------------- render history
async function openCall(id, { keepView = false } = {}) {
  const call = await api(`/api/calls/${id}`);
  state.callId = id;
  if (!keepView) resetView(call.lead?.name ?? "Call", `${call.mode} call · ${call.status}`);
  else { $("#timeline").innerHTML = ""; $("#transcript").innerHTML = ""; }
  for (const ev of call.events) handleEvent(ev, { replay: true });
  if (call.cost) renderCost(call.cost);
  if (call.summary && Object.keys(call.summary).length) renderResult(call);
  document.querySelectorAll(".call-row").forEach((r) => r.classList.toggle("active", r.dataset.id === id));
}

// --------------------------------------------------------- live events
function connectEvents() {
  const ws = (state.ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/events`));
  ws.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    if (ev.call_id === state.callId) handleEvent(ev);
    if (["call_ended", "postcall_finished", "call_blocked", "call_failed", "call_connected"].includes(ev.kind)) loadCalls();
  };
  ws.onclose = () => { state.ws = null; setTimeout(reconnect, 1500); };
}

async function reconnect() {
  try {
    await loadStatus(); // shows the token form if the session has ended
  } catch {
    if (!$("#login").open) setTimeout(reconnect, 3000);
    return;
  }
  if (!state.ws) connectEvents();
}

function addEvent(cls, title, source, body, t) {
  const li = document.createElement("li");
  li.className = `ev ${cls}`;
  li.innerHTML = `<div class="ev-head"><span class="ev-title">${esc(title)}${source ? ` <span class="dim">· ${esc(source)}</span>` : ""}</span><span class="ev-t">${t != null ? `+${Number(t).toFixed(1)}s` : ""}</span></div><div class="ev-body">${body ?? ""}</div>`;
  $("#timeline").appendChild(li);
  li.scrollIntoView({ block: "nearest" });
  return li;
}

function updateEvent(li, cls, body, extra) {
  li.className = `ev ${cls}`;
  li.querySelector(".ev-body").innerHTML = body;
  if (extra) li.querySelector(".ev-t").textContent = extra;
}

function toolSummary(tool, r) {
  if (!r.ok) return `<span style="color:var(--bad)">${esc(r.error)}</span>`;
  switch (tool) {
    case "verify_address": return `${esc(r.formatted_address)} — <b style="color:${r.in_service_area ? "var(--ok)" : "var(--bad)"}">${r.in_service_area ? "in service area" : "outside service area"}</b>`;
    case "estimate_savings": return `<b style="color:var(--sun)">$${Number(r.estimated_annual_savings_usd).toLocaleString()}/yr</b> · ${r.recommended_system_kw} kW · ${r.bill_offset_percent}% offset`;
    case "check_availability": return r.slots.map((s) => esc(s.when)).join("<br>");
    case "book_appointment": return `Confirmed: <b>${esc(r.confirmed_for)}</b> <code>${esc(r.booking_id)}</code>`;
    default: return esc(r.status ?? "done");
  }
}

function handleEvent(ev, { replay = false } = {}) {
  const d = ev.data || {};
  switch (ev.kind) {
    case "compliance_check":
      addEvent(d.allowed ? "ok" : "bad", "Compliance gate", "TCPA",
        `<div class="checks">${d.checks.map((c) => `<span class="chip ${c.passed ? "ok" : c.enforced === false ? "muted" : "bad"}" title="${esc(c.detail)}">${c.passed ? "✓" : c.enforced === false ? "advisory:" : "✗"} ${esc(words(c.name))}</span>`).join("")}</div>`);
      break;
    case "call_blocked":
      addEvent("bad", "Call blocked — never dialed", "", esc(d.reason));
      $("#call-sub").textContent = `Blocked: ${d.reason}`;
      $("#call-title").textContent = $("#call-title").textContent.replace(/^Calling /, "Blocked: ");
      break;
    case "call_failed":
      addEvent("bad", "Call failed", "", esc(d.reason));
      if (!replay) setLive(false);
      break;
    case "crm_lookup":
      addEvent("info", "CRM lookup", d.mode === "live" ? "HubSpot" : "mock CRM", d.error ? esc(d.error) : d.found ? `Existing contact · status ${esc(d.status)}` : "New lead — no prior record", d.t);
      break;
    case "dialing":
      addEvent("info", "Dialing", "Twilio", `<code>${esc(d.twilio_sid)}</code>`, d.t);
      break;
    case "twilio_status":
      addEvent("info", `Twilio: ${d.status}`, "", d.duration ? `${esc(d.duration)}s` : "");
      break;
    case "call_connected":
      addEvent("ok", "Connected", { phone: "PSTN", browser: "WebRTC", simulated: "dry run" }[d.mode] ?? d.mode,
        d.mode === "simulated" ? "Scripted lead · real tools + delivery · no voice" : "Pipeline: Deepgram → Claude → Cartesia", d.t);
      if (!replay) $("#call-sub").textContent = d.mode === "simulated" ? "Dry run in progress" : "Live — Ava is speaking";
      break;
    case "transcript":
      addBubble(d.role, d.text, d.interrupted, d.t);
      break;
    case "latency":
      // Older calls have other names and a shorter measure: it left out the wait to be sure the caller had finished.
      state.latencies.push(d.reply_delay_ms ?? d.response_start_ms ?? d.voice_to_voice_ms);
      if (d.parts) state.delayParts.push(d.parts);
      renderMetrics();
      break;
    case "cost":
      renderCost(d);
      break;
    case "tool_started": {
      state.tools++;
      renderMetrics();
      const [label, src] = TOOL_LABELS[d.tool] || [d.tool, ""];
      state.pending[d.tool] = addEvent("sun", label, src, `<code>${esc(JSON.stringify(d.args))}</code>`, d.t);
      break;
    }
    case "tool_finished":
    case "tool_failed": {
      const li = state.pending[d.tool] || addEvent("", d.tool, "", "", d.t);
      const ok = ev.kind === "tool_finished" && d.ok !== false;
      const body = ev.kind === "tool_failed" ? `<span style="color:var(--bad)">${esc(d.error)}</span>` : toolSummary(d.tool, d.result);
      updateEvent(li, ok ? "ok" : "bad", body, `${d.ms} ms`);
      if (d.tool === "end_call" || d.tool === "add_to_dnc" || d.tool === "transfer_to_human") $("#m-dispo").textContent = d.tool === "end_call" ? "…" : d.tool.replace(/_/g, " ");
      break;
    }
    case "disclosure":
      addEvent(d.delivered ? "ok" : "bad", d.delivered ? "Disclosure spoken" : "Disclosure interrupted", "", `attempt ${esc(d.attempt)}`, d.t);
      break;
    case "recording_started":
      addEvent("info", "Recording started", "", "after the full disclosure", d.t);
      break;
    case "recording_declined":
      addEvent("info", "Recording declined", "", "stopped, audio deleted", d.t);
      break;
    case "opt_out":
      addEvent("bad", "Opt-out: number suppressed", "", d.phrase ? `heard “${esc(d.phrase)}”` : `from ${esc(d.source)}`, d.t);
      break;
    case "voicemail_detected":
      addEvent("info", "Voicemail detected", "", d.message_left ? "message left" : "hung up without a message", d.t);
      break;
    case "transfer_result": {
      const [cls, title] = TRANSFER_LABELS[d.status] || ["info", `Transfer: ${d.status}`];
      addEvent(cls, title, "", d.status === "connected" ? "" : "The lead needs a call back.");
      break;
    }
    case "stale_booking":
      addEvent("bad", "Old booking not cancelled", "", `cancel <code>${esc(d.booking_id)}</code> by hand`, d.t);
      break;
    case "call_ending":
      addEvent("info", "Hanging up", "", `by ${esc(d.reason)}`, d.t);
      break;
    case "recording_saved":
      addEvent("ok", "Recording saved", "stereo WAV", `${d.seconds}s · lead left / agent right`, d.t);
      break;
    case "call_ended":
      addEvent("info", "Call ended", "", `disposition <b>${esc(words(d.disposition || "–"))}</b> · ${d.turns} turns${d.reason ? ` · ${esc(d.reason)}` : ""}`, d.t);
      $("#m-dispo").textContent = d.disposition || "–";
      if (!replay) { setLive(false); endBrowser(); $("#call-sub").textContent = "Call over — delivering recording…"; }
      break;
    case "postcall_started":
      addEvent("info", "Post-call pipeline", "", d.steps.join(" → "));
      break;
    case "postcall_step": {
      const [label, src] = STEP_LABELS[d.step] || [d.step, ""];
      const key = `step:${d.step}`;
      if (d.status === "running") state.pending[key] = addEvent("sun", label, src, "running…");
      else updateEvent(state.pending[key] || addEvent("", label, src, ""), stepClass(d.status), esc(d.detail));
      break;
    }
    case "postcall_finished":
      addEvent(d.ok ? "ok" : "bad", d.ok ? "Post-call work finished" : "Delivery incomplete", "", d.ok ? "Each step above shows its result." : "Use retry from the result card.");
      if (!replay) openCall(ev.call_id);
      break;
    case "pipeline_error":
      addEvent("bad", "Pipeline error", "", "See server logs.");
      break;
  }
}

function addBubble(role, text, interrupted, t) {
  const box = $("#transcript");
  const b = document.createElement("div");
  b.className = `bubble ${role === "agent" ? "agent" : "lead"} ${interrupted ? "interrupted" : ""}`;
  b.innerHTML = `<div class="who"><span>${role === "agent" ? "Ava (AI)" : "Lead"}</span><span class="mono">+${Number(t).toFixed(1)}s</span></div><div class="text">${esc(text)}</div>`;
  box.appendChild(b);
  box.scrollTop = box.scrollHeight;
  state.turns++;
  renderMetrics();
}

function renderMetrics() {
  const l = state.latencies;
  $("#m-latency").textContent = l.length ? `${Math.round(l.reduce((a, b) => a + b, 0) / l.length)} ms` : "–";
  const p = state.delayParts;
  $("#m-latency").title = p.length
    ? ["From the caller's last sound to Ava's first, on average:", ...Object.entries(DELAY_PARTS)
        .map(([k, name]) => [name, Math.round(p.reduce((sum, parts) => sum + (parts[k] || 0), 0) / p.length)])
        .filter(([, ms]) => ms).map(([name, ms]) => `${name}: ${ms} ms`)].join("\n")
    : "";
  $("#m-tools").textContent = state.tools;
  $("#m-turns").textContent = state.turns;
}

function renderCost(cost) {
  const el = $("#m-cost");
  el.textContent = cost ? `$${cost.total_usd.toFixed(3)}` : "–";
  el.title = cost
    ? [...Object.entries(cost.usd).map(([k, v]) => `${k}: $${v.toFixed(4)}`),
       ...cost.unpriced.map((m) => `${m}: no price known`), `list prices of ${cost.prices_as_of}`].join("\n")
    : "";
}

const stepClass = (status) => ({ ok: "ok", skipped: "muted" })[status] || "bad";

function renderResult(call) {
  const s = call.summary;
  const est = call.facts?.solar_estimate;
  const appt = call.facts?.appointment;
  const color = s.score >= 70 ? "var(--ok)" : s.score >= 40 ? "var(--sun)" : "var(--bad)";
  const facts = [
    ["Qualified", s.qualified ? "Yes" : "No"],
    ["Homeowner", s.homeowner],
    ["Bill", s.monthly_bill_usd ? `$${Math.round(s.monthly_bill_usd)}/mo` : "–"],
    ["Savings", est ? `$${est.annual_savings_usd.toLocaleString()}/yr` : "–"],
    ["Survey", appt?.spoken ?? "–"],
    ["Timeline", s.timeline],
  ];
  const delivery = Object.entries(call.delivery || {}).map(([k, v]) => `<span class="chip ${stepClass(v.status)}" title="${esc(v.detail)}">${{ ok: "✓", skipped: "skipped" }[v.status] || "✗"} ${esc(k)}${v.in_doubt ? " (may already be delivered)" : ""}</span>`).join("");
  const failed = Object.values(call.delivery || {}).some((v) => v.status === "failed");
  const r = $("#result");
  r.innerHTML = `
    <div class="score" style="--p:${s.score};--c:${color}"><span>${s.score}</span></div>
    <div>
      <h3>${esc(call.disposition || "Result")} <span class="dim">· next: ${esc(s.next_action)}</span></h3>
      <p>${esc(s.summary)}</p>
      <dl class="facts">${facts.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>
      <div class="delivery">${delivery}${failed ? `<button class="btn" id="retry">Retry failed</button>` : ""}</div>
      ${call.recording_url ? `<audio controls src="${esc(call.recording_url)}"></audio>` : ""}
    </div>`;
  r.hidden = false;
  $("#m-dispo").textContent = call.disposition || "–";
  const retry = $("#retry");
  if (retry) retry.onclick = async () => {
    retry.disabled = true;
    try {
      await api(`/api/calls/${call.id}/retry`, { method: "POST" });
    } catch (e) {
      $("#call-sub").textContent = e.message;
    }
    openCall(call.id);
  };
}

// ----------------------------------------------------------------- boot
$("#transcript").innerHTML = `<div class="empty">Start a call with a lead. The live transcript shows up here, and every API call appears in the timeline on the right.</div>`;

async function start() {
  try {
    await loadStatus();
    await Promise.all([loadLeads(), loadCalls()]);
  } catch {
    if (!$("#login").open) setTimeout(start, 3000); // the server is not up yet
    return;
  }
  if (!state.ws) connectEvents();
  clearInterval(state.refresh);
  state.refresh = setInterval(() => loadLeads().catch(() => {}), 30000); // local times / calling windows move
}
start();
