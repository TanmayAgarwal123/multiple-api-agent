import assert from 'node:assert/strict';
import { test } from 'node:test';
import { handle, LIMITS, optedOut, seal, unseal } from './core.mjs';
import R from './rules.mjs';

const KEYS = { DEEPGRAM_API_KEY: 'dg-secret', AWS_BEARER_TOKEN_BEDROCK: 'bedrock-secret' }, SITE = 'https://ava.example';
const say = (text) => ({ stop_reason: 'end_turn', content: [{ type: 'text', text }] });
const use = (name, input = {}, text) => ({ stop_reason: 'tool_use', content: [...(text ? [{ type: 'text', text }] : []), { type: 'tool_use', id: 't' + Math.random(), name, input }] });

function world({ replies = [], heard = 'Yes', env = {}, broken = [] } = {}) {
  const kv = new Map(), w = { asked: [], fetched: [], logs: [], time: Date.parse('2026-12-28T18:00:00Z') };
  w.d = {
    env: { ...KEYS, ...env }, now: () => w.time, log: (m) => w.logs.push(m),
    store: { set: async (k, v, o) => (o?.onlyIfNew && kv.has(k) ? { modified: false } : (kv.set(k, v), { modified: true })), list: async ({ prefix = '' } = {}) => ({ blobs: [...kv.keys()].filter((k) => k.startsWith(prefix)).map((key) => ({ key })) }), delete: async (k) => kv.delete(k) },
    claude: { messages: { create: async (q) => { w.asked.push(structuredClone(q)); const r = replies.shift(); if (!r) throw Error('Claude down'); return r; } } },
    fetch: async (url, init) => {
      w.fetched.push([url, init]); if (broken.some((b) => url.includes(b))) return new Response('dg-secret', { status: 500 });
      if (url.includes('/v1/listen')) return Response.json({ results: { channels: [{ alternatives: [{ transcript: heard }] }] } });
      if (url.includes('/v1/speak')) return new Response('sound');
      if (url.includes('nominatim')) return Response.json([{ lat: '33.4', lon: '-112', display_name: '1 Main St, Phoenix', place_rank: 30, address: { city: 'Phoenix', state: 'Arizona' } }]);
      if (url.includes('pvwatts')) return Response.json({ outputs: { ac_annual: 1700 } });
      throw Error('unexpected ' + url);
    },
  };
  w.kv = kv;
  w.post = async (fields = {}, { origin = SITE, ip = '1.1.1.1' } = {}) => {
    const form = new FormData(); for (const [k, v] of Object.entries(fields)) form.set(k, v);
    const r = await handle(new Request(SITE + '/api/live', { method: 'POST', body: form, headers: { origin } }), w.d, { ip, tz: 'America/Phoenix' }), body = await r.text();
    assert.ok(!/dg-secret|bedrock-secret/.test(body + JSON.stringify([...r.headers])), 'a key reached the visitor');
    const out = r.headers.get('content-type').includes('ndjson') ? body.trim().split('\n').map(JSON.parse) : [];
    return { status: r.status, out, said: out.filter((m) => m.type === 'say').map((m) => m.text), done: out.find((m) => m.type === 'done') };
  };
  return w;
}

test('a whole call: address, estimate, booking, goodbye', async () => {
  const w = world({ replies: [
    use('record_answers', { homeowner: 'yes' }), say('Great. What is the address?'),
    use('verify_address', { address: '1 Main St Phoenix' }, 'Let me look.'), use('estimate_savings', { monthly_bill_usd: 200 }), say('About twenty-four hundred dollars a year.'),
    use('record_answers', { roof_shaded: 'none' }), use('check_availability'), use('book_appointment', { slot_id: 1 }), say('Booked.'),
    use('end_call', { disposition: 'qualified' }, 'Bye!')] });
  let r = await w.post(); assert.deepEqual(r.said, [R.opening]); assert.match(R.opening, /AI assistant.*recorded.*stop calling/);
  r = await w.post({ state: r.done.state, text: 'yes I own it' }); assert.deepEqual(r.said, ['Great. What is the address?']);
  r = await w.post({ state: r.done.state, audio: new Blob(['RIFF']) }); assert.equal(r.out[0].text, 'Yes');
  assert.deepEqual(r.said, ['Let me look.', 'About twenty-four hundred dollars a year.']); assert.equal(r.done.facts.save, 2397);
  r = await w.post({ state: r.done.state, text: 'the first one' }); assert.match(r.done.facts.survey, /at 2:00 PM$/);
  r = await w.post({ state: r.done.state, text: 'thanks' }); assert.equal(r.done.end, 'qualified'); assert.deepEqual(r.said, ['Bye!']);
  assert.equal((await w.post({ state: r.done.state, text: 'hello?' })).status, 410);
  const q = w.asked.at(-1); assert.equal(q.model, 'anthropic.claude-haiku-5-5'); assert.ok(!q.system[0].text.includes('{{')); assert.match(q.system[0].text, /December 28, 2026/);
});

test('an opt-out ends the call without asking the model', async () => {
  const w = world(), a = await w.post(), r = await w.post({ state: a.done.state, text: 'Please don’t call me again.' });
  assert.deepEqual([r.done.end, r.said, w.asked.length], ['dnc', [R.goodbye], 0]);
});
test('opt-out wording follows the Python agent', () => {
  for (const t of ['Stop calling me', 'take me off your list', 'do not call me again', 'leave us alone']) assert.ok(optedOut(t), t);
  for (const t of ['Not interested', 'Don’t call me before five', 'why don’t you call me tomorrow', 'yes']) assert.ok(!optedOut(t), t);
});
test('the model cannot book for someone who does not qualify', async () => {
  const w = world({ replies: [use('check_availability'), use('book_appointment', { slot_id: 0 }), say('What is your address?')] }), a = await w.post(), r = await w.post({ state: a.done.state, text: 'book me' });
  assert.equal(r.done.facts.survey, undefined); assert.ok(r.out.some((m) => m.name === 'book_appointment' && !m.ok));
});

test('changed, reused, late and foreign requests are refused', async () => {
  const w = world({ replies: [say('Hi.'), say('Hi.')] }), { state } = (await w.post()).done;
  const [body, sig] = state.split('.'), forged = Buffer.from(JSON.stringify({ ...JSON.parse(Buffer.from(body, 'base64url')), n: 0, until: 9e15 })).toString('base64url');
  assert.equal((await w.post({ state: forged + '.' + sig, text: 'x' })).status, 400);
  assert.equal((await w.post({ state: 'junk', text: 'x' })).status, 400);
  assert.equal(unseal(seal({ a: 1 }, 'one'), 'two'), null);
  assert.equal((await w.post({ state, text: 'x' }, { origin: 'https://evil.example' })).status, 403);
  assert.equal((await w.post({ state, text: 'x' })).status, 200);
  assert.equal((await w.post({ state, text: 'x' })).status, 409);
  assert.equal((await w.post({ state, audio: new Blob([new Uint8Array(LIMITS.audioBytes + 1)]) })).status, 413);
  w.time += LIMITS.minutes * 60_000 + 1; assert.equal((await w.post({ state, text: 'x' })).status, 410);
  assert.equal(w.asked.length, 1);
});
test('calls are capped per visitor and per day, also when they arrive together', async () => {
  let w = world(); const all = await Promise.all(Array.from({ length: 6 }, () => w.post())); assert.equal(all.filter((r) => r.status === 200).length, LIMITS.callsPerVisitor);
  w = world({ env: { LIVE_CALLS_PER_DAY: '4' } }); const many = await Promise.all(Array.from({ length: 9 }, (_, i) => w.post({}, { ip: '2.2.2.' + i }))); assert.equal(many.filter((r) => r.status === 200).length, 4);
  assert.ok([...w.kv.keys()].every((k) => !k.includes('2.2.2.')), 'addresses are not stored');
});
test('without keys, or with the limit at 0, it is off and calls nothing', async () => {
  for (const env of [{ DEEPGRAM_API_KEY: '' }, { AWS_BEARER_TOKEN_BEDROCK: '' }, { LIVE_CALLS_PER_DAY: '0' }]) {
    const w = world({ env }); assert.deepEqual(await (await handle(new Request(SITE + '/api/live'), w.d)).json(), { open: false }); assert.equal((await w.post()).status, 503); assert.equal(w.fetched.length, 0);
  }
});

test('a failure lets the visitor repeat the answer, and logs no secret', async () => {
  const w = world({ replies: [] }), a = await w.post(), r = await w.post({ state: a.done.state, text: 'yes' }); assert.match(r.said[0], /say it again/);
  w.d.claude.messages.create = async (q) => { w.asked.push(q); return say('Good.'); };
  assert.deepEqual((await w.post({ state: r.done.state, text: 'yes' })).said, ['Good.']); assert.equal(w.asked.at(-1).messages.filter((m) => m.content === 'yes').length, 1);
  const b = world({ broken: ['deepgram'] }), out = await b.post(); assert.equal(out.out[0].type, 'error'); assert.ok(b.logs.length && !b.logs.join().includes('secret'));
});
test('lost sound and a dead tool do not end the call', async () => {
  const w = world({ replies: [use('verify_address', { address: 'x' }), say('A specialist will check.')], broken: ['nominatim'] }), a = await w.post(), r = await w.post({ state: a.done.state, text: 'Phoenix' });
  assert.deepEqual(r.said, ['A specialist will check.']); assert.equal(r.done.end, null);
});
