/* Would Ava dial? The same table as the agent's gate (assets/rules.js), for a chosen state, day and hour. */
(() => {
const G = window.GATE = {
  /* hour is the clock in the state's main timezone. Every timezone in the state must be inside the hours. */
  open(rule, day, hour) { const h = rule.hours[day]; return !!h && rule.shift.every((s) => hour + s >= h[0] && hour + s < h[1]); },
};
if (typeof document === 'undefined') return;
const $ = (id) => document.getElementById(id), R = window.RULES;
const NAMES = { AL: 'Alabama', AK: 'Alaska', AZ: 'Arizona', AR: 'Arkansas', CA: 'California', CO: 'Colorado', CT: 'Connecticut', DE: 'Delaware', DC: 'Washington, DC', FL: 'Florida', GA: 'Georgia', HI: 'Hawaii', ID: 'Idaho', IL: 'Illinois', IN: 'Indiana', IA: 'Iowa', KS: 'Kansas', KY: 'Kentucky', LA: 'Louisiana', ME: 'Maine', MD: 'Maryland', MA: 'Massachusetts', MI: 'Michigan', MN: 'Minnesota', MS: 'Mississippi', MO: 'Missouri', MT: 'Montana', NE: 'Nebraska', NV: 'Nevada', NH: 'New Hampshire', NJ: 'New Jersey', NM: 'New Mexico', NY: 'New York', NC: 'North Carolina', ND: 'North Dakota', OH: 'Ohio', OK: 'Oklahoma', OR: 'Oregon', PA: 'Pennsylvania', RI: 'Rhode Island', SC: 'South Carolina', SD: 'South Dakota', TN: 'Tennessee', TX: 'Texas', UT: 'Utah', VT: 'Vermont', VA: 'Virginia', WA: 'Washington', WV: 'West Virginia', WI: 'Wisconsin', WY: 'Wyoming' };
const DAY = { weekday: 'a weekday', sunday: 'a Sunday', christmas: 'Christmas Day' };
const clock = (h) => { h = (h + 24) % 24; return `${h % 12 || 12}\u00a0${h < 12 ? 'am' : 'pm'}`; };
const st = { state: 'FL', day: 'weekday', hour: 20, consent: true, tried: 0 };

Object.entries(NAMES).sort((a, b) => a[1].localeCompare(b[1])).forEach(([k, v]) => $('gState').add(new Option(v, k)));
for (let h = 0; h < 24; h++) {
  const b = document.createElement('button'); b.type = 'button'; b.dataset.h = h;
  b.innerHTML = `<i></i><span>${h % 3 ? '' : clock(h)}</span>`; b.onclick = () => { st.hour = h; draw(); }; $('gHours').append(b);
}
$('gHours').onpointermove = (e) => { if (e.pointerType !== 'mouse' || e.buttons) { const b = document.elementFromPoint(e.clientX, e.clientY)?.closest('#gHours button'); if (b && +b.dataset.h !== st.hour) { st.hour = +b.dataset.h; draw(); } } };
$('gHours').onkeydown = (e) => { const d = { ArrowRight: 1, ArrowLeft: -1 }[e.key]; if (!d) return; e.preventDefault(); st.hour = (st.hour + d + 24) % 24; draw(); $('gHours').children[st.hour].focus(); };

function why(rule) {
  const h = rule.hours[st.day], name = NAMES[st.state];
  if (!st.consent) return 'There’s no written consent on file for this number. Nothing else can make up for that.';
  if (st.tried >= 3) return 'This number was already tried three times in the last 24 hours. She has to wait.';
  if (!h) return `She makes no calls to ${name} on ${DAY[st.day]}.`;
  if (G.open(rule, st.day, st.hour)) return `Consent is on file, she has attempts left, and ${clock(st.hour)} is inside her hours for ${name}: ${clock(h[0])} to ${clock(h[1])}.`;
  const out = rule.shift.filter((s) => st.hour + s < h[0] || st.hour + s >= h[1]);
  if (!out.includes(0)) return `${name} has two time zones. It’s ${clock(st.hour + out[0])} in part of the state, outside ${clock(h[0])} to ${clock(h[1])}, and she can’t tell which part they’re in.`;
  return `Her hours for ${name} are ${clock(h[0])} to ${clock(h[1])}, and it’s ${clock(st.hour)} there.`;
}
function draw() {
  const rule = R[st.state], ok = st.consent && st.tried < 3 && G.open(rule, st.day, st.hour);
  $('gate').dataset.ok = ok; $('gAns').textContent = ok ? 'She dials' : 'She won’t dial'; $('gWhy').textContent = why(rule);
  $('gState').value = st.state; $('gConsent').setAttribute('aria-checked', st.consent); $('gTried').setAttribute('aria-checked', st.tried >= 3);
  document.querySelectorAll('#gDays button').forEach((b) => b.setAttribute('aria-pressed', b.dataset.d === st.day));
  [...$('gHours').children].forEach((b, h) => { const o = G.open(rule, st.day, h); b.className = o ? 'open' : ''; b.tabIndex = h === st.hour ? 0 : -1; b.setAttribute('aria-pressed', h === st.hour); b.setAttribute('aria-label', `${clock(h)}, ${o ? 'inside' : 'outside'} calling hours`); });
}
$('gState').onchange = (e) => { st.state = e.target.value; draw(); };
$('gDays').onclick = (e) => { const d = e.target.dataset.d; if (d) { st.day = d; draw(); } };
$('gConsent').onclick = () => { st.consent = !st.consent; draw(); };
$('gTried').onclick = () => { st.tried = st.tried ? 0 : 3; draw(); };
draw();
})();
