/* Ava, browser edition. Two kinds of call: a scripted one, where only the address search, aerial photo and solar model
   are live, and a real one, where /api/live runs Claude and Deepgram. */
(() => {
const $ = (s) => document.getElementById(s), el = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms)), usd = (n) => '$' + Math.round(n).toLocaleString('en-US');
const fmt = (s) => Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0');
const RATE = 0.30, MAX_KW = 15, MIN_BILL = 75;

/* ---------- canvas helpers ---------- */
function fit(cv) { const d = Math.min(devicePixelRatio || 1, 2), w = cv.clientWidth, h = cv.clientHeight; if (cv.width !== Math.round(w * d) || cv.height !== Math.round(h * d)) { cv.width = Math.round(w * d); cv.height = Math.round(h * d); } const g = cv.getContext('2d'); g.setTransform(d, 0, 0, d, 0, 0); g.clearRect(0, 0, w, h); return [g, w, h]; }
function drawPeaks(cv, up, down, prog, cUp, cDown, dim) {
  const [g, w, h] = fit(cv), n = Math.min(up.length, Math.floor(w / 5)), bw = w / n, mid = h / 2;
  for (let i = 0; i < n; i++) {
    const a = Math.floor(i * up.length / n), b = Math.max(a + 1, Math.floor((i + 1) * up.length / n));
    let u = 0, v = 0; for (let k = a; k < b; k++) { u = Math.max(u, up[k]); v = Math.max(v, down[k]); }
    g.globalAlpha = prog < 0 || i / n <= prog ? 1 : dim;
    const x = i * bw + bw * .2, bb = bw * .6;
    g.fillStyle = cUp; g.fillRect(x, mid - 2 - Math.max(2, u * (mid - 4)), bb, Math.max(2, u * (mid - 4)));
    g.fillStyle = cDown; g.fillRect(x, mid + 2, bb, Math.max(2, v * (mid - 4)));
  }
  g.globalAlpha = 1;
}

/* ---------- sample call in the hero ---------- */
const sample = new Audio('assets/sample-call.mp3'); sample.preload = 'none';
const sBtn = $('playSample'), sCv = $('sampleWave'), sCap = $('sampleCap'), S = window.SAMPLE, capIdle = sCap.textContent;
const drawSample = () => drawPeaks(sCv, S.lead, S.ava, sample.currentTime ? sample.currentTime / S.dur : -1, '#fff', '#0a0a0a', .35);
function sampleTick() { drawSample(); const t = sample.currentTime, l = S.lines.filter((x) => x.t <= t).pop(); if (l) sCap.textContent = (l.w === 'a' ? 'Ava: ' : 'Lead: ') + l.s; if (!sample.paused) requestAnimationFrame(sampleTick); }
const pauseSample = () => sample.pause();
sBtn.onclick = () => { if (sample.paused) { recAudio.pause(); sample.play(); } else sample.pause(); };
sample.onplay = () => { sBtn.textContent = 'Pause the sample'; sBtn.setAttribute('aria-pressed', 'true'); sampleTick(); };
sample.onpause = () => { sBtn.textContent = 'Hear a sample'; sBtn.setAttribute('aria-pressed', 'false'); };
sample.onended = () => { sample.currentTime = 0; sCap.textContent = capIdle; drawSample(); };
sCv.onclick = (e) => { const f = e.offsetX / sCv.clientWidth, go = () => { sample.currentTime = f * S.dur; }; if (sample.readyState) go(); else sample.addEventListener('loadedmetadata', go, { once: true }); sample.play(); };

/* ---------- audio engine: lead on the left channel, Ava on the right ---------- */
const A = { ctx: null, buf: {} };
function audioInit() {
  if (A.ctx) return A.ctx.resume();
  const c = A.ctx = new (window.AudioContext || window.webkitAudioContext)();
  A.ava = c.createGain(); A.lead = c.createGain(); A.merge = c.createChannelMerger(2); A.anA = c.createAnalyser(); A.anL = c.createAnalyser();
  A.anA.fftSize = A.anL.fftSize = 1024; A.ava.connect(c.destination); A.lead.connect(c.destination);
  A.ava.connect(A.anA); A.lead.connect(A.anL); A.ava.connect(A.merge, 0, 1); A.lead.connect(A.merge, 0, 0);
  A.out = c.createMediaStreamDestination(); A.merge.connect(A.out);
  return c.resume();
}
const clip = (id) => A.buf[id] ||= fetch(`assets/voice/${id}.mp3`).then((r) => { if (!r.ok) throw Error(id); return r.arrayBuffer(); }).then((b) => A.ctx.decodeAudioData(b)).catch((e) => { delete A.buf[id]; throw e; });
function playBuf(b, node, token) { return new Promise((res) => { const s = A.ctx.createBufferSource(); s.buffer = b; s.connect(node); s.onended = () => res(); C.srcs.add(s); s.addEventListener('ended', () => C.srcs.delete(s)); s.start(); }); }
function ring() { const c = A.ctx, t = c.currentTime + .05; for (const d of [0, .4]) for (const f of [400, 450]) { const o = c.createOscillator(), g = c.createGain(); o.frequency.value = f; g.gain.setValueAtTime(0, t + d); g.gain.linearRampToValueAtTime(.07, t + d + .02); g.gain.setValueAtTime(.07, t + d + .28); g.gain.linearRampToValueAtTime(0, t + d + .32); o.connect(g).connect(c.destination); o.start(t + d); o.stop(t + d + .35); } }

/* ---------- the call ---------- */
let C = { srcs: new Set(), live: false, token: 0 }, prefill = '';
const HUM = 'human', state = (s) => { $('call').dataset.state = s; };
class End extends Error { constructor(kind, ids) { super(kind); this.kind = kind; this.ids = ids; } }
function log(name, val, big) { const li = el('li', big ? 'big' : ''); li.append(el('b', '', name), el('span', '', val)); $('log').append(li); while ($('log').children.length > 6) $('log').firstChild.remove(); return li; }
const lineText = (id) => { const m = /^usd(\d+)$/.exec(id); return m ? usd(+m[1]) + ' a year.' : LINES.ava[id]; };
function say(who, text) { C.script.push({ who, text, at: (performance.now() - C.t0) / 1000 }); }

async function speak(ids, text) {
  const tk = ++C.token; const full = text || ids.map(lineText).join(' ');
  $('avaLine').textContent = full; $('avaState').textContent = 'Speaking'; say('Ava', full); const entry = C.script.at(-1);
  try { const bs = await Promise.all(ids.map((i) => clip('a-' + i))); for (const b of bs) { if (tk !== C.token) break; await playBuf(b, A.ava); } }
  catch { await sleep(900 + full.length * 45); }
  if (tk !== C.token) { entry.cut = true; return false; }
  $('avaState').textContent = 'Listening'; return true;
}
function hush() { C.token++; for (const s of C.srcs) { try { s.stop(); } catch {} } C.srcs.clear(); }

const GLOBAL = [
  [/\b(stop calling|remove me|do not call|don'?t call|unsubscribe|leave me alone)\b/i, 'stop'],
  [/\b(robot|bot|a\.?i\.?|real voice|are you (real|human))\b/i, 'robot'],
  [/\b(human|person|agent|representative|someone real|manager)\b/i, 'human'],
  [/\b(how much|cost|price|pricing|expensive)\b/i, 'price'],
];
/* Ask something; chips, typing and speech all resolve the same promise, and answering early interrupts Ava. */
async function ask(ids, chips, parse, text) {
  let tries = 0, say1 = ids, t1 = text;
  for (;;) {
    showChips(chips);
    const got = new Promise((r) => { C.answer = r; });
    speak(say1, t1).then((done) => { if (done && C.live && C.answer) listen(); });
    const a = await got; C.answer = null; hush(); unlisten(); showChips([]);
    if (a.hang) throw new End('hangup');
    say('You', a.text); $('youLine').textContent = '“' + a.text + '”';
    if (a.clip) { $('youState').textContent = 'Speaking'; try { await playBuf(await clip('l-' + a.clip), A.lead); } catch {} $('youState').textContent = 'The lead, left channel'; if (!C.live) throw new End('hangup'); }
    await sleep(220);
    const g = a.key || GLOBAL.find(([re]) => re.test(a.text))?.[1];
    if (g === 'stop') throw new End('dnc', ['dnc']);
    if (g === 'human') throw new End('human', ['human']);
    if (g === 'robot' || g === 'price') { say1 = [g, ...ids.filter((i) => !['hello', 'good', 'found', 'foundplain', 'mapdown'].includes(i) && !/^(usd|kw)/.test(i) && i !== 'save')]; if (ids[0] === 'hello') { say1 = [g]; t1 = LINES.ava[g] + ' Do you have two minutes?'; } else if (say1.length === 1) say1 = [g]; else t1 = null; chips = chips.filter((c) => c.key !== g); continue; }
    const v = parse(a);
    if (v != null) return v;
    if (++tries > 3) throw new End('busy', ['busy']);
    say1 = ['again']; t1 = null;
  }
}
const chip = (text, val, c, key) => ({ text, val, clip: c, key });
const ALT = { robot: chip('Are you a robot?', null, 'robot', 'robot'), stop: chip('Stop calling me', null, 'stop', 'stop'), human: chip('Get me a person', null, 'human', 'human'), price: chip('How much is it?', null, 'price', 'price') };
const yes = /\b(yes|yeah|yep|yup|sure|ok|okay|go ahead|i do|we do|own|bought|of course|fine)\b/i, no = /\b(no|nope|nah|not|don'?t|rent|renting|busy|later)\b/i;
const yn = (a) => a.val ?? (no.test(a.text) ? 'no' : yes.test(a.text) ? 'yes' : null);
function money(a) {
  if (a.val) return a.val; let t = a.text.toLowerCase().replace(/[$,]/g, ''); const m = t.match(/\d+(\.\d+)?/); if (m) return +m[0];
  const w = { one: 1, a: 1, two: 2, three: 3, four: 4, five: 5, six: 6 }, h = t.match(/\b(one|a|two|three|four|five|six) hundred/); if (h) return w[h[1]] * 100 + (/fifty/.test(t) ? 50 : 0);
  const tn = { forty: 40, fifty: 50, sixty: 60, seventy: 70, eighty: 80, ninety: 90 }; for (const k in tn) if (t.includes(k)) return tn[k]; return null;
}
async function getJSON(url, ms = 8000) { const ac = new AbortController(), k = setTimeout(() => ac.abort(), ms); try { const r = await fetch(url, { signal: ac.signal }); if (!r.ok) throw Error('HTTP ' + r.status); return await r.json(); } finally { clearTimeout(k); } }
async function geocode(q) {
  const t = performance.now(), j = await getJSON('https://nominatim.openstreetmap.org/search?format=jsonv2&addressdetails=1&limit=1&q=' + encodeURIComponent(q)), ms = Math.round(performance.now() - t), r = j[0];
  if (!r) return { ms }; const d = r.address || {};
  return { ms, lat: +r.lat, lon: +r.lon, us: d.country_code === 'us', rank: r.place_rank, name: [d.house_number && d.road ? d.house_number + ' ' + d.road : d.road, d.city || d.town || d.village || d.county || r.name, d.state].filter(Boolean).join(', ') };
}
async function solar(lat, lon) {
  const t = performance.now();
  try { const j = await getJSON(`https://developer.nlr.gov/api/pvwatts/v8.json?api_key=DEMO_KEY&lat=${lat}&lon=${lon}&system_capacity=1&azimuth=180&tilt=20&array_type=1&module_type=0&losses=14`); if (!(j.outputs?.ac_annual > 0)) throw Error('no data'); return { y: j.outputs.ac_annual, ms: Math.round(performance.now() - t), live: true }; }
  catch { return { y: Math.max(1100, 1900 - (Math.abs(lat) - 25) * 30), live: false }; }
}
function aerial(g) {
  const box = $('roof').getBoundingClientRect(), W = Math.min(1600, Math.round(box.width * 1.25)), H = Math.round(W * box.height / box.width);
  const hw = g.rank >= 28 ? .0021 : g.rank >= 26 ? .003 : .011, hh = hw * (H / W) * Math.cos(g.lat * Math.PI / 180);
  const url = (w) => `https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/export?bbox=${g.lon - hw},${g.lat - hh},${g.lon + hw},${g.lat + hh}&bboxSR=4326&imageSR=3857&size=${w},${Math.round(w * H / W)}&format=jpg&f=image`;
  const t = performance.now(), call = C, load = (src) => new Promise((ok, bad) => { const im = new Image(); im.onload = () => ok(src); im.onerror = bad; im.src = src; });
  /* The photo server is sometimes slow, so send a second and third request if the first one stalls. */
  const local = g.rank < 26 && ['phoenix', 'austin', 'denver'].find((c) => g.name.toLowerCase().startsWith(c));
  const tries = local ? [load(`assets/${local}.jpg`)] : [load(url(W)), sleep(2500).then(() => load(url(W - 80))), sleep(5500).then(() => load(url(W - 160)))];
  return Promise.race([Promise.any(tries), sleep(15000).then(() => null)]).catch(() => null).then((src) => {
    if (!src || C !== call || !C.live) return false;
    const r = $('roof'); r.style.backgroundImage = `url("${src}")`; r.setAttribute('aria-label', 'Aerial photo of ' + g.name); r.classList.add('on'); state('roof'); $('callh').textContent = 'There you are'; return local ? 'Loaded' : Math.round(performance.now() - t) + ' ms';
  });
}
function slots() { const o = [], d = new Date(); d.setDate(d.getDate() + 1); while (o.length < 2) { d.setDate(d.getDate() + 1); if (d.getDay() % 6) o.push({ id: `d${d.getDay()}${o.length ? 'pm' : 'am'}`, label: d.toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric' }) + (o.length ? ' at 2 pm' : ' at 10 am'), short: d.toLocaleDateString('en-US', { weekday: 'long' }) + (o.length ? ', 2 pm' : ', 10 am') }); } return o; }

async function run() {
  const F = C.facts;
  const h = new Date(), hr = h.getHours(), okHour = hr >= 8 && hr < 21, tm = h.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
  log('Consent', 'You pressed the button'); await sleep(350); log('Do-not-call list', 'Not on it'); await sleep(350);
  log('Your local time', okHour ? tm + ', fine to call' : tm + ', too late to cold call'); ring(); await sleep(1100); if (!C.live) throw new End('hangup');
  C.t0 = performance.now(); C.timer = setInterval(() => { $('clock').textContent = fmt((performance.now() - C.t0) / 1000); }, 500); startRec();
  $('callsub').textContent = okHour ? 'You’re connected.' : 'You’re connected. On a cold call at this hour, Ava would refuse to dial.';
  if (await ask(['hello'], [chip('Sure, go ahead', 'yes', 'yes'), chip('Now’s not a good time', 'no', 'busy'), ALT.robot, ALT.stop], yn) === 'no') throw new End('callback', ['busy']);
  if (await ask(['own'], [chip('Yes, we own it', 'yes', 'own'), chip('No, I rent', 'no', 'rent'), ALT.human], yn) === 'no') { F.homeowner = 'No'; throw new End('not_qualified', ['rent']); }
  F.homeowner = 'Yes';
  let g, q = ['address'], down = false;
  for (let n = 0; ; n++) {
    const cs = [chip('Phoenix, Arizona', 'Phoenix, Arizona', 'phoenix'), chip('Austin, Texas', 'Austin, Texas', 'austin'), chip('Denver, Colorado', 'Denver, Colorado', 'denver')];
    if (prefill) cs.unshift(chip(prefill, prefill));
    $('typeIn').placeholder = 'Any US city or street address';
    const where = await ask(q, cs, (a) => a.val || (a.text.trim().length > 2 ? a.text.replace(/^(it'?s|i'?m|i live|we live|we'?re)?\s*(in|at)?\s+/i, '') : null));
    $('typeIn').placeholder = 'Type anything';
    const row = log('Finding the address', 'OpenStreetMap'), p = geocode(where).catch(() => null); await speak(['looking']); g = await p;
    if (!C.live) throw new End('hangup');
    if (!g) { row.lastChild.textContent = 'No answer'; down = true; g = { lat: 33.45, lon: -112.07, name: where }; break; }
    if (g.lat == null) { row.lastChild.textContent = 'No match'; if (n > 1) { down = true; g = { lat: 33.45, lon: -112.07, name: where }; break; } q = ['notfound']; continue; }
    row.lastChild.textContent = g.ms + ' ms'; F.address = g.name;
    if (!g.us) { throw new End('not_qualified', ['outside']); }
    break;
  }
  F.address = g.name; let sun = solar(g.lat, g.lon), seen = false;
  if (!down) { const row = log('Aerial photo', 'USGS'), pic = aerial(g); pic.then((ms) => { row.lastChild.textContent = ms || 'No answer'; }); $('callsub').textContent = g.name; seen = !!await Promise.race([pic, sleep(3500)]); if (!C.live) throw new End('hangup'); if (seen) await sleep(600); }
  const bill = await ask([down ? 'mapdown' : seen ? 'found' : 'foundplain'], [chip('About $120', 120, 'b120'), chip('About $200', 200, 'b200'), chip('About $350', 350, 'b350'), chip('Maybe $40', 40, 'b40'), ALT.price], (a) => { const v = money(a); return v > 0 ? v : null; });
  F.bill = bill; if (bill < MIN_BILL) throw new End('not_qualified', ['lowbill']);
  const row = log('Solar model', 'NREL PVWatts'); await Promise.all([speak(['math']), sun]); sun = await sun; if (!C.live) throw new End('hangup');
  row.lastChild.textContent = sun.live ? sun.ms + ' ms' : 'Busy, using a latitude estimate';
  const usage = bill * 12 / RATE, kw = Math.min(Math.round(usage / sun.y * 10) / 10, MAX_KW), save = Math.round(Math.min(kw * sun.y, usage) * RATE);
  F.kw = kw; F.save = save; F.live = sun.live; log(kw + ' kW of panels', usd(save) + ' a year', true);
  const kid = 'kw' + Math.min(30, Math.max(2, Math.round(kw * 2))), sid = 'usd' + Math.min(10000, Math.max(300, Math.round(save / 100) * 100));
  if (await ask(['good', kid, 'save', sid, 'estimate'], [chip('No, sun all day', 'no', 'sun'), chip('Yes, big trees', 'yes', 'shade'), ALT.price, ALT.human], (a) => a.val ?? (/\b(sun|clear|not|no|nope|little)\b/i.test(a.text) ? 'no' : /\b(yes|yeah|shad|tree)/i.test(a.text) ? 'yes' : null)) === 'yes') { F.roof = 'Heavily shaded'; throw new End('not_qualified', ['shaded']); }
  F.roof = 'Little shade';
  const [s1, s2] = slots(); log('Survey slots', 'Sample calendar');
  const pick = await ask(['fit', s1.id, 'or', s2.id, 'which'], [chip(s1.short, 0, 'first'), chip(s2.short, 1, 'second'), ALT.human], (a) => { if (a.val != null) return a.val; const t = a.text.toLowerCase(); return /first|morning|ten|10/.test(t) || t.includes(s1.short.split(',')[0].toLowerCase()) ? 0 : /second|afternoon|two|2|later/.test(t) || t.includes(s2.short.split(',')[0].toLowerCase()) ? 1 : null; });
  const s = pick ? s2 : s1; F.survey = s.label; log('Survey booked', s.short, true);
  throw new End('qualified', ['booked', s.id, 'bye']);
}

/* ---------- the real AI: one answer goes to /api/live, words and sound come back ---------- */
const TOOL = { verify_address: ['Finding the address', 'OpenStreetMap'], record_answers: ['Noted your answer', ''], estimate_savings: ['Solar model', 'NREL PVWatts'], check_availability: ['Survey slots', 'Sample calendar'], book_appointment: ['Survey booked', 'Sample calendar'], decline_recording: ['Recording', 'Off'], end_call: ['Ending the call', ''], transfer_to_human: ['Transfer', 'Sample advisor line'], add_to_dnc: ['Do-not-call list', 'Number added'] };
const plainNote = 'Tap, type or talk. Cut her off any time.';
function pcm16(chunks, rate) {  // mono wav at 16 kHz
  const n = chunks.reduce((a, c) => a + c.length, 0), all = new Float32Array(n); let o = 0; for (const c of chunks) { all.set(c, o); o += c.length; }
  const k = rate / 16000, m = Math.floor(n / k), b = new DataView(new ArrayBuffer(44 + m * 2)), s = (at, x) => [...x].forEach((c, i) => b.setUint8(at + i, c.charCodeAt(0)));
  s(0, 'RIFF'); b.setUint32(4, 36 + m * 2, true); s(8, 'WAVEfmt '); b.setUint32(16, 16, true); b.setUint16(20, 1, true); b.setUint16(22, 1, true); b.setUint32(24, 16000, true); b.setUint32(28, 32000, true); b.setUint16(32, 2, true); b.setUint16(34, 16, true); s(36, 'data'); b.setUint32(40, m * 2, true);
  for (let i = 0; i < m; i++) { const a = Math.floor(i * k), z = Math.max(a + 1, Math.floor((i + 1) * k)); let v = 0; for (let j = a; j < z; j++) v += all[j]; b.setInt16(44 + i * 2, Math.max(-1, Math.min(1, v / (z - a))) * 32767, true); }
  return new Blob([b.buffer], { type: 'audio/wav' });
}
/* Decides when you start and stop talking. While Ava speaks it takes a louder voice to cut her off. */
function hearing(onStart, onEnd) {
  const node = A.ctx.createScriptProcessor(2048, 1, 1), mute = A.ctx.createGain(), sec = 2048 / A.ctx.sampleRate;
  let pre = [], buf = null, floor = .004, loud = 0, quiet = 0, len = 0; mute.gain.value = 0; C.micSrc.connect(node); node.connect(mute); mute.connect(A.ctx.destination);
  node.onaudioprocess = (e) => {
    if (!C.ears) { pre = []; buf = null; loud = 0; return; }
    const x = new Float32Array(e.inputBuffer.getChannelData(0)); let p = 0; for (const v of x) p += v * v; const rms = Math.sqrt(p / x.length), bar = Math.max(C.talking ? .035 : .01, floor * 3.5);
    if (!buf) {
      pre.push(x); if (pre.length * sec > .45) pre.shift(); if (rms < bar) { floor = floor * .95 + rms * .05; loud = 0; return; }
      loud += sec; if (loud > (C.talking ? .25 : .12)) { buf = pre; pre = []; quiet = 0; len = 0; onStart(); }
    } else { buf.push(x); len += sec; quiet = rms < bar * .7 ? quiet + sec : 0; if (quiet > .7 || len > 14) { const b = buf; buf = null; loud = 0; onEnd(pcm16(b, A.ctx.sampleRate)); } }
  };
  return () => { node.onaudioprocess = null; C.micSrc?.disconnect(node); node.disconnect(); mute.disconnect(); };
}
async function runLive() {
  const F = C.facts; let state0 = '', seenAt = '', t = 0, closeEars = null;
  /* Sends one answer, plays the reply as it arrives and returns the reason if the call is over. */
  const turn = async (answer) => {
    const form = new FormData(), tk = ++C.token; if (state0) form.set('state', state0); if (answer?.text) form.set('text', answer.text); if (answer?.wav) form.set('audio', answer.wav, 'answer.wav');
    const sent = performance.now(), r = await fetch('/api/live', { method: 'POST', body: form }); if (!r.ok) throw Error((await r.json().catch(() => ({}))).reason || 'The live call isn’t working right now.');
    let end = null, play = Promise.resolve(), first = 0, rest = '', done = false; const rd = r.body.getReader(), dec = new TextDecoder();
    const on = (m) => {
      if (m.type === 'error') throw Error(m.reason);
      if (m.type === 'heard') { if (m.text) { if (!answer.text) say('You', m.text); $('youLine').textContent = '“' + m.text + '”'; } }
      if (m.type === 'say') play = play.then(async () => {
        if (tk !== C.token || !C.live) return; $('avaLine').textContent = m.text; $('avaState').textContent = 'Speaking'; say('Ava', m.text); const entry = C.script.at(-1);
        C.talking = true; try { if (!m.audio) throw 0; const b = await A.ctx.decodeAudioData(Uint8Array.from(atob(m.audio), (c) => c.charCodeAt(0)).buffer); if (tk === C.token) { first ||= performance.now(); await playBuf(b, A.ava); } } catch { if (tk === C.token) await sleep(900 + m.text.length * 45); }
        if (tk !== C.token) entry.cut = true; else C.talking = false;
      });
      if (m.type === 'tool') {
        const f = m.facts, [a, b] = TOOL[m.name] || [m.name, '']; log(a, m.ok ? [b, m.ms > 20 ? m.ms + ' ms' : ''].filter(Boolean).join(', ') : 'No luck');
        if (m.name === 'decline_recording') { try { C.rec?.stop(); } catch {} C.rec = null; C.chunks = []; C.noRec = true; }
        if (m.name === 'verify_address' && m.ok && f.address.name !== seenAt) { seenAt = f.address.name; $('callsub').textContent = seenAt; aerial(f.address); }
        if (m.name === 'estimate_savings' && m.ok) log(f.kw + ' kW of panels', usd(f.save) + ' a year', true);
      }
      if (m.type === 'done') { done = true; state0 = m.state; end = m.end; const f = m.facts; Object.assign(F, { homeowner: { yes: 'Yes', no: 'No' }[f.homeowner], address: f.address?.name, bill: f.bill, kw: f.kw, save: f.save, live: true, roof: { none: 'No shade', partly: 'Partly shaded', heavily: 'Heavily shaded' }[f.shade], survey: f.survey }); F.ms = m.ms; }
    };
    for (;;) { const { value, done: over } = await rd.read(); rest += dec.decode(value || new Uint8Array(), { stream: !over }); const lines = rest.split('\n'); rest = lines.pop(); for (const l of lines) if (l) on(JSON.parse(l)); if (over) break; }
    if (!done) throw Error('The line dropped.');
    await play; if (first && answer) log('Reply time', ((first - (answer.at || sent)) / 1000).toFixed(1) + ' s' + (F.ms.claude ? `, Claude ${(F.ms.claude / 1000).toFixed(1)} s` : ''));
    if (tk === C.token) C.talking = false; return end;
  };
  C.t0 = performance.now(); C.timer = setInterval(() => { $('clock').textContent = fmt((performance.now() - C.t0) / 1000); }, 500);
  $('callsub').textContent = 'You’re connected to the real AI.'; await turn(null); if (!C.live) throw new End('hangup');
  startRec();  // only after the opening, which says the call is recorded
  const chips = [chip('Sure, go ahead'), chip('Are you a robot?', null, null, 'robot'), chip('Stop calling me', null, null, 'stop')];
  const inbox = []; let wake = null; const push = (a) => { showChips(chips.slice(1)); inbox.push(a); wake?.(); };
  if (micOn) { C.ears = true; closeEars = hearing(() => { hush(); C.talking = false; $('youState').textContent = 'Listening to you'; }, (wav) => { $('youState').textContent = 'The lead, left channel'; push({ wav, at: performance.now() }); }); }
  C.closeEars = () => { C.ears = false; closeEars?.(); };
  C.answer = (a) => { hush(); C.talking = false; if (a.text) { say('You', a.text); $('youLine').textContent = '“' + a.text + '”'; } push(a); };
  showChips(chips); $('avaState').textContent = 'Listening';
  for (;;) {
    while (!inbox.length) await new Promise((r) => { wake = r; });
    const a = inbox.shift(); if (a.hang || !C.live) throw new End('hangup');
    $('avaState').textContent = 'Thinking'; const end = await turn({ ...a, at: a.at || performance.now() }); if (!C.live) throw new End('hangup');
    if (end) throw new End(end); if (!inbox.length) $('avaState').textContent = 'Listening';
  }
}
fetch('/api/live').then((r) => (r.ok ? r.json() : null)).then((j) => { if (j?.open) $('startLive').hidden = $('liveNote').hidden = false; }).catch(() => {});

async function startCall(live) {
  live = live === true;
  if (C.live || C.closing) return; pauseSample(); recAudio.pause();
  try { await audioInit(); } catch {}
  C = { srcs: new Set(), live: true, token: 0, script: [], facts: {}, t0: performance.now(), mic: C.mic, micSrc: C.micSrc };
  $('log').replaceChildren(); $('roof').classList.remove('on'); $('result').hidden = true; $('callh').textContent = 'Ava is calling'; $('callsub').textContent = 'Checking she’s allowed to.'; state('live');
  $('youLine').textContent = plainNote; $('avaLine').textContent = 'Ringing'; $('typeForm').hidden = false; $('hang').disabled = false; $('clock').textContent = '0:00';
  ['hello', 'own', 'address', 'looking', 'found', 'foundplain', 'robot'].forEach((i) => clip('a-' + i).catch(() => {})); liveLoop();
  C.real = live; $('mic').parentElement.hidden = live; if (live) { $('callsub').textContent = 'Allow your microphone, or type your answers.'; if (!micOn && navigator.mediaDevices) await micToggle(); }
  let end, why = ''; try { await (live ? runLive() : run()); } catch (e) { if (!(e instanceof End)) { console.error(e); end = new End('hangup'); if (live) why = e.message; } else end = e; }
  if (live) { C.closeEars?.(); C.answer = null; if (micOn) await micToggle(); $('mic').parentElement.hidden = false; }
  showChips([]); $('hang').disabled = true; $('typeForm').hidden = true; C.closing = true;
  if (end.kind === 'dnc' && !live) log('Do-not-call list', 'Number added', true); if (end.kind === 'human' && !live) log('Transfer', 'Sample advisor line', true);
  if (end.ids) await speak(end.ids); await sleep(250); await finish(end.kind); if (why) $('callsub').textContent = why; C.closing = false;
}
function startRec() {
  C.chunks = []; if (!window.MediaRecorder || !A.out) return;
  const type = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg;codecs=opus'].find((t) => MediaRecorder.isTypeSupported(t));
  try { C.rec = new MediaRecorder(A.out.stream, { mimeType: type, audioBitsPerSecond: 160000 }); C.rec.ondataavailable = (e) => e.data.size && C.chunks.push(e.data); C.rec.start(1000); } catch { C.rec = null; }
}

/* ---------- answers ---------- */
function showChips(list) { $('chips').replaceChildren(...list.map((c) => { const b = el('button', 'chip' + (c.key ? ' alt' : ''), c.text); b.onclick = () => C.answer?.(c); return b; })); }
$('typeForm').onsubmit = (e) => { e.preventDefault(); const v = $('typeIn').value.trim(); if (!v || !C.answer) return; $('typeIn').value = ''; C.answer({ text: v }); };
$('hang').onclick = () => { C.live = false; hush(); C.answer?.({ hang: true }); };
const SR = window.SpeechRecognition || window.webkitSpeechRecognition; let micOn = false, sr = null;
if (!SR) { $('mic').hidden = true; $('micNote').textContent = 'Voice answers work in Chrome, Edge and Safari.'; }
const micToggle = $('mic').onclick = async () => {
  if (micOn) { micOn = false; unlisten(); C.mic?.getTracks().forEach((t) => t.stop()); C.micSrc?.disconnect(); C.mic = null; $('micNote').textContent = 'Off'; }
  else {
    try { await audioInit(); C.mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } }); C.micSrc = A.ctx.createMediaStreamSource(C.mic); C.micSrc.connect(A.merge, 0, 0); C.micSrc.connect(A.anL); micOn = true; $('micNote').textContent = 'On. Answer when she stops talking.'; if (C.live && !C.real && C.answer && $('avaState').textContent === 'Listening') listen(); }
    catch { $('micNote').textContent = 'The browser blocked the microphone. Tapping and typing still work.'; }
  }
  $('mic').textContent = micOn ? 'Turn the microphone off' : 'Use my microphone'; $('mic').setAttribute('aria-pressed', micOn);
};
function listen() {
  if (!micOn || !SR || sr) return; const r = sr = new SR(); r.lang = 'en-US'; r.interimResults = true; $('youState').textContent = 'Listening to you';
  r.onresult = (e) => { const x = e.results[e.results.length - 1], t = x[0].transcript.trim(); $('youLine').textContent = '“' + t + '”'; if (x.isFinal && t) C.answer?.({ text: t }); };
  r.onend = () => { if (sr !== r) return; sr = null; if (C.live && C.answer && micOn) setTimeout(listen, 250); };
  r.onerror = (e) => { if (e.error === 'not-allowed' || e.error === 'service-not-allowed') { micOn = false; $('micNote').textContent = 'Speech recognition isn’t available here. Tapping and typing still work.'; } };
  try { r.start(); } catch { sr = null; }
}
function unlisten() { const r = sr; sr = null; try { r?.abort(); } catch {} $('youState').textContent = 'The lead, left channel'; }

/* ---------- live waveform ---------- */
const hist = { l: Array(220).fill(0), a: Array(220).fill(0) }, td = new Float32Array(1024);
const level = (an) => { if (!an) return 0; an.getFloatTimeDomainData(td); let m = 0; for (const v of td) m = Math.max(m, Math.abs(v)); return Math.min(1, m * 1.25); };
let loop = false, last = 0;
function liveLoop(t = 0) { if (t === 0) { if (loop) return; loop = true; } if (t - last > 45) { last = t; hist.l.push(level(A.anL)); hist.a.push(level(A.anA)); hist.l.shift(); hist.a.shift(); drawPeaks($('liveWave'), hist.l, hist.a, -1, '#fff', '#ff3b1f', 1); } if (C.live || C.closing) requestAnimationFrame(liveLoop); else loop = false; }

/* ---------- after the call ---------- */
const recAudio = new Audio(); let R = null;
const LABEL = { qualified: 'Qualified, survey booked', not_qualified: 'Not a fit', callback: 'Call back later', dnc: 'Asked not to be called', human: 'Sent to a person', hangup: 'Hung up', busy: 'Call back later' };
function wav(l, r, rate) { const n = l.length, b = new DataView(new ArrayBuffer(44 + n * 4)), s = (o, x) => [...x].forEach((c, i) => b.setUint8(o + i, c.charCodeAt(0))); s(0, 'RIFF'); b.setUint32(4, 36 + n * 4, true); s(8, 'WAVEfmt '); b.setUint32(16, 16, true); b.setUint16(20, 1, true); b.setUint16(22, 2, true); b.setUint32(24, rate, true); b.setUint32(28, rate * 4, true); b.setUint16(32, 4, true); b.setUint16(34, 16, true); s(36, 'data'); b.setUint32(40, n * 4, true); for (let i = 0; i < n; i++) { b.setInt16(44 + i * 4, Math.max(-1, Math.min(1, l[i])) * 32767, true); b.setInt16(46 + i * 4, Math.max(-1, Math.min(1, r[i])) * 32767, true); } return new Blob([b.buffer], { type: 'audio/wav' }); }
async function finish(kind) {
  clearInterval(C.timer); const F = C.facts, secs = C.script.length ? (performance.now() - C.t0) / 1000 : 0; C.live = false;
  if (C.rec?.state === 'recording') await new Promise((r) => { C.rec.onstop = r; C.rec.stop(); });
  $('avaState').textContent = 'Call ended'; $('callh').textContent = 'Call ended'; $('callsub').textContent = LABEL[kind] + '. Everything below was made from this call.'; $('youLine').textContent = 'Your recording and record are ready below.';
  showChips([]); const again = el('button', 'chip', 'Call me again'); again.onclick = () => startCall(C.real); $('chips').append(again); state('done');
  if (!C.script.length) return;
  let score = { qualified: 70, human: 65, callback: 40, busy: 40, not_qualified: 15, dnc: 0, hangup: 30 }[kind] + (F.survey ? 20 : 0) + (F.bill >= 150 ? 10 : 0); score = Math.min(100, score);
  const next = { qualified: 'Confirm the survey by text the day before', human: 'Advisor picks up the call', callback: 'Try again at a better time', busy: 'Try again at a better time', not_qualified: 'No follow-up needed', dnc: 'Never call this number', hangup: 'Review and follow up' }[kind];
  const facts = [['Outcome', LABEL[kind]], ['Homeowner', F.homeowner || 'Not asked'], ['Address', F.address || 'Not asked'], ['Monthly bill', F.bill ? usd(F.bill) : 'Not asked'], ['Estimate', F.kw ? `${F.kw} kW, ${usd(F.save)} a year` : 'None'], ['Roof', F.roof || 'Not asked'], ['Survey', F.survey || 'None'], ['Next step', next]];
  $('facts').replaceChildren(...facts.map(([k, v]) => { const d = el('div'); d.append(el('dt', '', k), el('dd', '', v)); return d; }));
  $('resSum').textContent = F.survey ? `A ${usd(F.bill)} bill in ${F.address}, a ${F.kw} kW system, and a survey on ${F.survey}. In the full agent this goes to the CRM, email and Slack.` : `${LABEL[kind]} after ${Math.round(secs)} seconds. In the full agent this goes to the CRM, email and Slack.`;
  $('trans').replaceChildren(...C.script.map((l) => { const p = el('p'); p.append(el('b', '', l.who + ': '), l.text + (l.cut ? ' (interrupted)' : '')); return p; }));
  URL.revokeObjectURL($('dlJson').href); $('dlJson').href = URL.createObjectURL(new Blob([JSON.stringify({ outcome: kind, score, ...Object.fromEntries(facts), solar_source: F.kw ? (F.live ? 'NREL PVWatts v8' : 'latitude estimate') : null, transcript: C.script.map(({ who, text, at, cut }) => ({ who, text, at: +at.toFixed(1), interrupted: !!cut })) }, null, 2)], { type: 'application/json' }));
  $('result').hidden = false; R = null; $('recPlay').disabled = $('dlWav').hidden = true; $('recCap').textContent = 'Preparing the recording';
  $('result').scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
  const t0 = performance.now(); (function up() { const k = Math.min(1, (performance.now() - t0) / 1100); $('score').textContent = Math.round(score * (1 - (1 - k) ** 3)); if (k < 1) requestAnimationFrame(up); })();
  try {
    if (!C.chunks?.length) throw Error('no recording');
    const b = await A.ctx.decodeAudioData(await new Blob(C.chunks, { type: C.rec.mimeType }).arrayBuffer()), rate = 24000, k = b.sampleRate / rate, n = Math.floor(b.length / k);
    const down = (ch) => { const s = b.getChannelData(ch), o = new Float32Array(n); for (let i = 0; i < n; i++) { const a = Math.floor(i * k), z = Math.max(a + 1, Math.floor((i + 1) * k)); let v = 0; for (let j = a; j < z; j++) v += s[j]; o[i] = v / (z - a); } return o; };
    const l = down(0), r = down(b.numberOfChannels > 1 ? 1 : 0), N = 300, pk = (s) => Array.from({ length: N }, (_, i) => { let m = 0; for (let j = Math.floor(i * n / N); j < Math.floor((i + 1) * n / N); j++) m = Math.max(m, Math.abs(s[j])); return Math.min(1, m * 1.2); });
    R = { l: pk(l), a: pk(r), dur: b.duration }; if (recAudio.src) URL.revokeObjectURL(recAudio.src); recAudio.src = $('dlWav').href = URL.createObjectURL(wav(l, r, rate));
    $('recCap').textContent = `${fmt(b.duration)} in stereo. You’re in white on the left channel, Ava’s in red on the right.`; $('recPlay').disabled = $('dlWav').hidden = false; drawRec();
  } catch { $('recCap').textContent = C.noRec ? 'You asked not to be recorded, so there is no recording.' : 'There’s no recording of this call, but the transcript and record are here.'; }
}
const drawRec = () => R && drawPeaks($('recWave'), R.l, R.a, recAudio.currentTime ? recAudio.currentTime / R.dur : -1, '#fff', '#ff3b1f', .35);
const recTick = () => { drawRec(); if (!recAudio.paused) requestAnimationFrame(recTick); };
$('recPlay').onclick = () => { if (recAudio.paused) { pauseSample(); recAudio.play(); } else recAudio.pause(); };
recAudio.onplay = () => { $('recPlay').textContent = 'Pause'; recTick(); }; recAudio.onpause = () => { $('recPlay').textContent = 'Play your call'; }; recAudio.onended = () => { recAudio.currentTime = 0; drawRec(); };
$('recWave').onclick = (e) => { if (!R) return; recAudio.currentTime = e.offsetX / $('recWave').clientWidth * R.dur; recAudio.play(); };
const toCall = () => $('call').scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
$('start').onclick = () => startCall(); $('startLive').onclick = () => startCall(true); $('again').onclick = () => { toCall(); startCall(C.real); };
document.querySelector('[data-startcall]').onclick = (e) => { e.preventDefault(); toCall(); startCall(); };
$('ctaForm').onsubmit = (e) => { e.preventDefault(); prefill = $('ctaIn').value.trim() || 'Phoenix, Arizona'; toCall(); startCall(); };

/* ---------- how it works ---------- */
const row = (a, b, bad) => `<div class="row${bad ? ' bad' : ''}"><span>${a}</span><b>${b}</b></div>`;
const STAGES = [
  ['Check', 'First she checks', 'she’s allowed', 'Nine checks run before any number is dialed. One failure and the call never happens.', `<p class="t">James Carter, Texas</p>${row('Consent on file', 'Yes')}${row('Do-not-call list', 'On it', 1)}${row('Valid number', 'Yes')}${row('Calling hours', '5:48 pm, fine')}<p>Blocked. Ava doesn’t dial.</p>`],
  ['Talk', 'Then she talks', 'like a person', 'She asks one question at a time, and stops the moment you cut in.', `<p class="t">Maria Lopez, Phoenix</p><p class="bub r">Roughly what’s your average monthly electric bill?</p><p class="bub l">Around two hundred dollars, more in the summer.</p><p class="bub r">Let me run the numbers for your roof.</p>`],
  ['Look up', 'She looks it up', 'mid-sentence', 'Claude picks the tool. The code calls the real service and hands back the answer.', `<p class="t">Tools used on one dry run</p>${row('Find the address', '295 ms')}${row('Model the sunlight', '1,017 ms')}${row('System size', '4.6 kW')}${row('Yearly saving', '$2,400')}<p>Timings are from a real run against the live map and solar services.</p>`],
  ['Deliver', 'Then sales gets', 'the whole story', 'Each delivery is tracked alone, so a retry never sends the same email twice.', `<p class="t">After she hangs up</p>${row('Summary and score', '100')}${row('CRM record', 'Updated')}${row('Email with recording', 'Sent')}${row('Slack post', 'Sent')}<p>From the same dry run, using stand-in accounts.</p>`]];
function setStage(i) { const s = STAGES[i]; $('stage').value = i; $('stage').setAttribute('aria-valuetext', s[0]); $('fill').style.transform = `scaleX(${i / 3})`; $('howA').textContent = s[1]; $('howB').textContent = s[2]; $('howP').textContent = s[3]; const f = $('frag'); f.classList.remove('swap'); f.innerHTML = s[4]; [...f.children].forEach((c, k) => c.style.setProperty('--i', k)); void f.offsetWidth; f.classList.add('swap'); [...$('names').children].forEach((b, k) => b.setAttribute('aria-current', k === i)); }
$('stage').oninput = (e) => setStage(+e.target.value); [...$('names').children].forEach((b, i) => { b.onclick = () => setStage(i); }); setStage(0);

/* ---------- try to break her ---------- */
[['The lead never said yes', 'She doesn’t dial. No consent on file means the call is blocked, and the dashboard shows why.', 1],
 ['It’s 9:40 pm where they live', 'She doesn’t dial. Every state has its own hours, and none of them go past 9 pm where the lead lives.', 0],
 ['The solar service goes down', 'She says a specialist will follow up with that number, then carries on with the next question.', 1],
 ['They say “stop calling me”', 'Code hears it, even if the AI misses it. The number is blocked for good and the call ends.', 0],
 ['Slack fails after the call', 'The CRM and email still go out. A retry sends only the Slack post, never a second email.', 0]].forEach(([q, a, on], i) => {
  const d = el('div', `band c${i}${on ? ' on' : ''}`), h = el('h3', '', q), b = el('button', 'sw'), t = el('div', 'then'); h.id = 'b' + i; b.setAttribute('role', 'switch'); b.setAttribute('aria-labelledby', h.id); b.setAttribute('aria-checked', !!on); t.append(el('p', '', a)); t.setAttribute('aria-live', 'polite'); t.inert = !on;
  b.onclick = () => { const o = d.classList.toggle('on'); b.setAttribute('aria-checked', o); t.inert = !o; }; d.append(h, b, t); $('bands').append(d);
});

/* ---------- entrances and redraws ---------- */
document.querySelectorAll('.tile,.band,.bhead,.gate-c,.ghours,.vs-w,.vs-n,.proof-p,details,.ft,.how-l h2,.how-l p,.frag,.cta h2,.cta form,.cta p,.faq h2').forEach((e) => { if (!e.hasAttribute('data-reveal')) e.setAttribute('data-reveal', ''); });
document.querySelectorAll('.tiles,.qs,.foot').forEach((p) => [...p.children].forEach((c, i) => c.style.setProperty('--i', i % 4)));
const io = new IntersectionObserver((es) => es.forEach((e) => { if (e.isIntersecting) { e.target.classList.add('is-in'); io.unobserve(e.target); setTimeout(() => e.target.removeAttribute('data-reveal'), 1500); } }), { rootMargin: '0px 0px -6% 0px' });
document.querySelectorAll('[data-reveal]').forEach((e) => io.observe(e));
const redraw = () => { drawSample(); drawRec(); drawPeaks($('liveWave'), hist.l, hist.a, -1, '#fff', '#ff3b1f', 1); }; addEventListener('resize', redraw); redraw();
})();
