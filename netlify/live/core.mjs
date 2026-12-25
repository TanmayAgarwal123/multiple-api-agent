/* One live call with Ava, for the showcase page. The keys stay here: the visitor's browser sends an answer and gets
   words and sound back. The call's state travels with the browser, signed, so it can be read but not changed. Each
   turn and each call can be used once, which is what caps the cost.

   Prompt, tools and opt-out rules come from the Python agent through rules.mjs. */
import { createHash, createHmac, timingSafeEqual } from 'node:crypto';
import R from './rules.mjs';

export const LIMITS = { callsPerVisitor: 3, turns: 30, minutes: 6, audioBytes: 640_000, textChars: 300, sayChars: 600, rounds: 5 };
const VOICE = 'aura-2-thalia-en', KEYTERMS = ['SunPeak Solar', 'Ava', 'kilowatt', 'homeowner'];
const SORRY = 'Sorry, I missed that. Could you say it again?';

/* ---------- opt-out: the Python agent's own patterns ---------- */
const OPT_OUT = R.optOut.map((p) => new RegExp(p)), OR_EVER = new RegExp(R.orEver, 'g');
const normalise = (t) => t.toLowerCase().replaceAll('\u2019', "'").replace(/\b(do|did|wo|ca|does|would|should)n'?t\b/g, '$1nt')
  .replace(/\bdo not\b(?! call (?:list|registry))/g, 'dont').replaceAll("'", '').replace(/[^a-z0-9 ]+/g, ' ').trim().split(/\s+/).join(' ');
export function optedOut(text) {
  const parts = [text, ...text.split(/[.!?]+/)].map(normalise);
  parts.push(...parts.map((p) => p.replace(OR_EVER, ' ever')));
  return OPT_OUT.some((re) => parts.some((p) => re.test(p)));
}

/* ---------- signed state ---------- */
const mac = (body, secret) => createHmac('sha256', secret).update(body).digest('base64url');
export function seal(state, secret) { const body = Buffer.from(JSON.stringify(state)).toString('base64url'); return body + '.' + mac(body, secret); }
export function unseal(token, secret) {
  const [body, sig = ''] = String(token).split('.'), want = Buffer.from(mac(body, secret)), got = Buffer.from(sig);
  return want.length === got.length && timingSafeEqual(want, got) ? JSON.parse(Buffer.from(body, 'base64url')) : null;
}
const once = async (store, key) => (await store.set(key, '1', { onlyIfNew: true })).modified;
async function claimSlot(store, prefix, limit) {
  const used = (await store.list({ prefix })).blobs.length;
  for (let i = used; i < limit; i++) if (await once(store, prefix + i)) return i;
  return -1;
}

/* ---------- the outside services ---------- */
class Refused extends Error { constructor(status, reason) { super(reason); this.status = status; } }
async function call(d, service, url, init, ms = 8000) {
  const r = await d.fetch(url, { ...init, signal: AbortSignal.timeout(ms) });
  if (!r.ok) throw Error(`${service} answered ${r.status}`);  // never the body: it can repeat what was sent
  return r;
}
async function hear(d, wav) {
  const q = new URLSearchParams({ model: 'nova-3', smart_format: 'true' }); KEYTERMS.forEach((k) => q.append('keyterm', k));
  const r = await call(d, 'Deepgram', 'https://api.deepgram.com/v1/listen?' + q, { method: 'POST', body: wav, headers: { Authorization: 'Token ' + d.env.DEEPGRAM_API_KEY, 'Content-Type': 'audio/wav' } });
  return ((await r.json()).results?.channels?.[0]?.alternatives?.[0]?.transcript || '').trim();
}
async function voice(d, text) {
  const r = await call(d, 'Deepgram voice', `https://api.deepgram.com/v1/speak?model=${VOICE}`, { method: 'POST', body: JSON.stringify({ text }), headers: { Authorization: 'Token ' + d.env.DEEPGRAM_API_KEY, 'Content-Type': 'application/json' } });
  return Buffer.from(await r.arrayBuffer()).toString('base64');
}

/* ---------- tools, with the same rules as agent/tools.py ---------- */
const missing = (f) => [['homeowner', f.homeowner === 'yes'], ['verified_address', !!f.address], ['in_service_area', !!f.address?.in_area],
  ['minimum_bill', (f.bill || 0) >= R.minBill], ['roof_not_heavily_shaded', ['none', 'partly'].includes(f.shade)]].filter(([, ok]) => !ok).map(([n]) => n);
const ruledOut = (f) => f.homeowner === 'no' || f.shade === 'heavily' || f.address?.in_area === false || (f.bill != null && f.bill < R.minBill);
const TOOLS = {
  async verify_address(d, s, { address }) {
    const q = new URLSearchParams({ q: String(address || '').slice(0, 200), format: 'jsonv2', addressdetails: '1', limit: '1', countrycodes: 'us' });
    const hit = (await (await call(d, 'OpenStreetMap', 'https://nominatim.openstreetmap.org/search?' + q, { headers: { 'User-Agent': 'voice-agent-demo/1.0' } })).json())[0];
    if (!hit) return { ok: false, error: 'address not found', hint: 'ask them to repeat the street and city' };
    const a = hit.address || {}, state = R.states[(a.state || '').toLowerCase()] || '', in_area = R.serviceStates.includes(state);
    const name = [a.house_number && a.road ? a.house_number + ' ' + a.road : a.road, a.city || a.town || a.village || a.county || hit.name, a.state].filter(Boolean).join(', ');
    s.facts.address = { name, state, lat: +hit.lat, lon: +hit.lon, rank: hit.place_rank, in_area };
    return { ok: true, formatted_address: hit.display_name, state, in_service_area: in_area };
  },
  async record_answers(d, s, a) {
    const f = s.facts, before = JSON.stringify(f), owner = String(a.homeowner ?? '').toLowerCase(), shade = String(a.roof_shaded ?? '').toLowerCase();
    if (['yes', 'no', 'unknown'].includes(owner)) f.homeowner = owner;
    if (['none', 'partly', 'heavily'].includes(shade)) f.shade = shade;
    if (a.roof_age_years != null && a.roof_age_years >= 0 && a.roof_age_years <= 200) f.roofAge = +a.roof_age_years;
    if (a.timeline) f.timeline = String(a.timeline).slice(0, 200);
    return before === JSON.stringify(f) ? { ok: false, error: 'nothing new to record' } : { ok: true, still_missing_to_book: missing(f) };
  },
  async estimate_savings(d, s, a) {
    const bill = Number(a.monthly_bill_usd), f = s.facts;
    if (!(bill > 0 && bill <= R.maxBill)) return { ok: false, error: 'need a realistic monthly bill amount greater than zero' };
    f.bill = bill; if (!f.address) return { ok: false, error: 'verify the address first' };
    const q = new URLSearchParams({ api_key: d.env.NREL_API_KEY || 'DEMO_KEY', lat: f.address.lat, lon: f.address.lon, system_capacity: 1, azimuth: 180, tilt: 20, array_type: 1, module_type: 0, losses: 14 });
    const y = (await (await call(d, 'NREL', 'https://developer.nlr.gov/api/pvwatts/v8.json?' + q)).json()).outputs?.ac_annual;
    if (!(y > 0)) throw Error('NREL had no data');
    const usage = bill * 12 / R.rate; f.kw = Math.min(Math.round(usage / y * 10) / 10, R.maxKw); f.save = Math.round(Math.min(f.kw * y, usage) * R.rate);
    return { ok: true, recommended_system_kw: f.kw, estimated_annual_savings_usd: f.save, caveat: 'before system cost and financing', assumed_rate: R.rate, meets_minimum_bill: bill >= R.minBill };
  },
  async check_availability(d, s) {
    s.slots = []; const day = new Date(d.now());
    while (s.slots.length < 4) { day.setUTCDate(day.getUTCDate() + 1); if (day.getUTCDay() % 6 && day - d.now() > 36 * 36e5) for (const h of ['10:00 AM', '2:00 PM']) s.slots.push(day.toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric', timeZone: 'UTC' }) + ' at ' + h); }
    return { ok: true, slots: s.slots.map((when, slot_id) => ({ slot_id, when })) };
  },
  async book_appointment(d, s, { slot_id }) {
    const m = missing(s.facts); if (m.length) return { ok: false, error: 'not qualified to book yet', missing: m };
    if (!Number.isInteger(slot_id) || !s.slots?.[slot_id]) return { ok: false, error: 'unknown slot_id; call check_availability first' };
    s.facts.survey = s.slots[slot_id]; return { ok: true, confirmed_for: s.facts.survey };
  },
  async transfer_to_human(d, s) { s.end = 'human'; return { ok: true, status: 'simulated transfer (no phone call); say goodbye briefly' }; },
  async add_to_dnc(d, s) { s.end = 'dnc'; return { ok: true }; },
  async decline_recording(d, s) { s.facts.notRecorded = true; return { ok: true, status: 'not recording; any audio already saved is deleted. Tell them so and continue' }; },
  async end_call(d, s, { disposition: k }) {
    if (s.end !== 'dnc' && s.end !== 'human') s.end = k === 'dnc_request' ? 'dnc' : k === 'qualified' ? (ruledOut(s.facts) ? 'not_qualified' : 'qualified') : ['not_qualified', 'callback'].includes(k) ? k : 'hangup';
    return { ok: true, status: 'ending call' };
  },
};

/* ---------- one answer in, Ava's reply out ---------- */
async function reply(d, s, heard, send, ms) {
  // Speech is made while the next step runs, and sent in the order she said it.
  let line = Promise.resolve(), spoke = false;
  const say = (full) => { const text = full.slice(0, LIMITS.sayChars), t = d.now(), sound = voice(d, text).then((a) => { ms.voice ??= d.now() - t; return a; }, (e) => { d.log(e.message); return null; }); spoke = true; line = line.then(async () => send({ type: 'say', text, audio: await sound })); };
  if (optedOut(heard)) { s.end = 'dnc'; say(R.goodbye); return line; }
  s.messages.push({ role: 'user', content: heard });
  const model = d.env.ANTHROPIC_CALL_MODEL || R.model;
  for (let round = 0; ; round++) {
    const t = d.now(), m = await d.claude.messages.create({
      model: 'anthropic.' + model, max_tokens: 1024, messages: s.messages, tools: R.tools,
      system: [{ type: 'text', text: R.prompt.replace('{{now}}', s.when), cache_control: { type: 'ephemeral' } }],
      ...(model.includes('haiku-4') ? {} : { output_config: { effort: 'low' } }),  // the older Haiku has no effort setting
    });
    ms.claude ??= d.now() - t;
    const calls = m.content.filter((b) => b.type === 'tool_use');
    if (m.stop_reason === 'refusal' || !m.content.length || (calls.length && m.stop_reason !== 'tool_use')) { if (!spoke) throw Error('Claude gave no usable reply: ' + m.stop_reason); break; }
    s.messages.push({ role: 'assistant', content: m.content });
    const text = m.content.filter((b) => b.type === 'text').map((b) => b.text).join(' ').trim();
    if (calls.some((b) => b.name === 'add_to_dnc' || b.input?.disposition === 'dnc_request')) { s.end = 'dnc'; say(R.goodbye); break; }
    if (text) say(text);
    if (!calls.length) break;
    const results = await Promise.all(calls.map(async (b) => {
      const at = d.now(); let out;
      try { out = TOOLS[b.name] ? await TOOLS[b.name](d, s, b.input || {}) : { ok: false, error: 'no such tool' }; } catch (e) { d.log(e.message); out = { ok: false, error: 'service unavailable' }; }
      send({ type: 'tool', name: b.name, ok: out.ok, ms: d.now() - at, facts: s.facts });
      return { type: 'tool_result', tool_use_id: b.id, content: JSON.stringify(out) };
    }));
    s.messages.push({ role: 'user', content: results });
    if (s.end || round + 1 >= LIMITS.rounds) { if (!spoke) say(s.end === 'human' ? 'Of course. One moment, I’m passing you to an advisor. Goodbye.' : s.end ? 'Thanks for your time. Goodbye.' : SORRY); break; }
  }
  return line;
}

const ready = (env) => !!(env.DEEPGRAM_API_KEY && env.AWS_BEARER_TOKEN_BEDROCK) && perDay(env) > 0;
const perDay = (env) => { const n = parseInt(env.LIVE_CALLS_PER_DAY ?? '20', 10); return n > 0 ? Math.min(n, 500) : 0; };
const secretOf = (env) => createHash('sha256').update('ava-live|' + env.DEEPGRAM_API_KEY + '|' + env.AWS_BEARER_TOKEN_BEDROCK).digest();

async function begin(d, visitor) {
  const day = new Date(d.now()).toISOString().slice(0, 10), who = mac(visitor.ip || 'unknown', secretOf(d.env)).slice(0, 22);
  if (await claimSlot(d.store, `${day}/visitor/${who}/`, LIMITS.callsPerVisitor) < 0) throw new Refused(429, 'You’ve had your live calls for today. The scripted call still works.');
  const n = await claimSlot(d.store, `${day}/all/`, perDay(d.env));
  if (n < 0) throw new Refused(429, 'Today’s live calls are used up. The scripted call still works.');
  if (n === 0) d.later?.(tidy(d.store, day));
  let when; try { when = new Date(d.now()).toLocaleString('en-US', { timeZone: visitor.tz, dateStyle: 'full', timeStyle: 'short' }) + ` (${visitor.tz})`; } catch { when = new Date(d.now()).toUTCString(); }
  return { id: `${day}/turn/${crypto.randomUUID()}/`, n: 0, until: d.now() + LIMITS.minutes * 60_000, when, facts: {}, slots: [],
    messages: [{ role: 'user', content: '(The call connects.)' }, { role: 'assistant', content: R.opening }] };
}
async function tidy(store, day) {  // yesterday's counters stay, for calls running over midnight
  const keep = new Date(Date.parse(day) - 864e5).toISOString().slice(0, 10);
  for (const b of (await store.list()).blobs) if (b.key.slice(0, 10) < keep) await store.delete(b.key);
}

export async function handle(req, d, visitor = {}) {
  const deny = (status, reason) => Response.json({ reason }, { status, headers: { 'cache-control': 'no-store' } });
  if (req.method === 'GET') return Response.json({ open: ready(d.env) }, { headers: { 'cache-control': 'no-store' } });
  if (req.method !== 'POST') return deny(405, 'Not allowed.');
  if (!ready(d.env)) return deny(503, 'The live call is switched off.');
  if (req.headers.get('origin') !== new URL(req.url).origin) return deny(403, 'Not allowed.');  // no use from other sites
  if (+(req.headers.get('content-length') || 0) > 2_000_000) return deny(413, 'Too long.');
  const secret = secretOf(d.env); let s, text = '', audio = null;
  try {
    const form = await req.formData();
    if (form.get('state')) {
      s = unseal(form.get('state'), secret);
      if (!s) return deny(400, 'This call is not valid.');
      if (s.end || d.now() > s.until || s.n >= LIMITS.turns) return deny(410, 'This call has reached its time limit.');
      text = String(form.get('text') || '').trim().slice(0, LIMITS.textChars); const a = form.get('audio');
      if (a && typeof a !== 'string') { if (a.size > LIMITS.audioBytes) return deny(413, 'That answer was too long.'); audio = await a.arrayBuffer(); }
      if (!text && !audio) return deny(400, 'Nothing was said.');
      if (!await once(d.store, s.id + s.n)) return deny(409, 'That answer was already used.');
      s.n++;
    } else s = await begin(d, visitor);
  } catch (e) { if (e instanceof Refused) return deny(e.status, e.message); d.log(e.message); return deny(500, 'The live call isn’t working right now.'); }

  const enc = new TextEncoder();
  return new Response(new ReadableStream({
    async start(c) {
      const send = (o) => c.enqueue(enc.encode(JSON.stringify(o) + '\n')), ms = {}, before = structuredClone(s);
      try {
        if (!s.n) send({ type: 'say', text: R.opening, audio: await voice(d, R.opening) });
        else {
          if (audio) { const t = d.now(); text = (await hear(d, audio)).slice(0, 600); ms.deepgram = d.now() - t; }
          send({ type: 'heard', text });
          if (text) await reply(d, s, text, send, ms);
        }
        send({ type: 'done', state: seal(s, secret), end: s.end || null, facts: s.facts, ms });
      } catch (e) {  // the conversation goes back to before this answer, so the visitor can repeat it
        d.log(e.message);
        if (!before.n) send({ type: 'error', reason: 'The live call isn’t working right now. The scripted call still works.' });
        else { send({ type: 'say', text: SORRY, audio: await voice(d, SORRY).catch(() => null) }); send({ type: 'done', state: seal(before, secret), end: null, facts: before.facts, ms }); }
      }
      c.close();
    },
  }), { headers: { 'content-type': 'application/x-ndjson', 'cache-control': 'no-store' } });
}
