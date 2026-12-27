// chart range and this week (split from app.js)
'use strict';
// ---------- phase D: chart range + this week
document.querySelectorAll('#range button').forEach((b) => b.onclick = () => {
  range = b.dataset.range;
  document.querySelectorAll('#range button').forEach((x) => x.classList.toggle('on', x === b));
  loadHistory();
});
setInterval(() => { if (range !== '1h' && !document.hidden) loadHistory(); }, 60000);
async function loadWeek() {
  if (document.hidden) return;
  if (typeof cardShown === 'function' && !cardShown('c-week')) return;   // hidden in this layout: not polled (layouts.js)
  let w; try { w = await (await fetch('/api/week', { cache: 'no-store' })).json(); } catch (e) { return; }
  const chains = Object.entries(w.chains || {}).map(([k, n]) => `${n} ${k}`).join(', ') || 'none';
  const stat = (v, label, color) => `<div><b style="color:${color || 'var(--text)'}">${v ?? '–'}</b><span>${label}</span></div>`;
  setHTML($('weekStats'), [
    stat(w.away_hours, `Away hours (${w.away_runs} runs)`, 'var(--cyan)'),
    stat(w.jobs_done, 'jobs done', 'var(--green)'),
    stat(w.jobs_failed, 'jobs failed', w.jobs_failed ? 'var(--red)' : 'var(--dim)'),
    stat(w.crashes, 'crash events', w.crashes ? 'var(--red)' : 'var(--green)'),
    stat(w.hotspot_max != null ? `${Math.round(w.hotspot_max)}°` : null, 'hottest hotspot', w.hotspot_max >= 95 ? 'var(--red)' : 'var(--text)'),
    stat(w.vram_max != null ? `${w.vram_max} GB` : null, 'peak VRAM'),
    stat(w.spills ? `${w.spills_slow}/${w.spills}` : 0, 'spills that slowed answers', w.spills_slow ? 'var(--amber)' : 'var(--green)'),
  ].join(''));
  const disks = Object.entries(w.disks || {}).map(([d, g]) => `<span style="color:${g <= -5 ? 'var(--red)' : g >= 5 ? 'var(--green)' : 'var(--dim)'}">${esc(d)}: ${g > 0 ? '+' : ''}${g} GB</span>`).join(' · ');
  setHTML($('weekDisks'), `Chains: ${esc(chains)}${disks ? ' · Disks: ' + disks : ''}`);
  $('weekCover').textContent = w.covered_hours < 24 * w.days ? `from ${w.covered_hours} h of history so far` : `last ${w.days} days`;
  loadWeekTrends();
}
let _weekTrendRange = '24h';
function _weekSparkSvg(vals, color) {
  const clean = vals.map((v, i) => (v == null ? null : [i, v])).filter(Boolean);
  if (clean.length < 2) return '<span class="dim">not enough data</span>';
  const W = 120, H = 26;
  const xs = clean.map((p) => p[0]), ys = clean.map((p) => p[1]);
  const maxX = Math.max(1, vals.length - 1);
  const minY = Math.min(...ys), maxY = Math.max(...ys);
  const spanY = Math.max(1e-6, maxY - minY);
  const pts = clean.map(([i, v]) => `${((i / maxX) * W).toFixed(1)},${(H - 2 - ((v - minY) / spanY) * (H - 4)).toFixed(1)}`).join(' ');
  return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" style="display:block"><polyline fill="none" stroke="${color}" stroke-width="1.5" points="${pts}"/></svg>`;
}
async function loadWeekTrends() {
  if (document.hidden) return;
  const anchor = $('weekDisks');
  if (!anchor) return;
  let box = $('weekTrends');
  if (!box) {
    box = document.createElement('div');
    box.id = 'weekTrends';
    box.style.cssText = 'margin-top:8px;padding-top:6px;border-top:1px solid var(--line);font-size:11px;';
    anchor.after(box);
  }
  let s;
  try { s = await (await fetch(`/api/history?range=${_weekTrendRange}`, { cache: 'no-store' })).json(); } catch { return; }
  if (!s || !Array.isArray(s.t) || s.t.length < 2) { setHTML(box, ''); return; }
  const card = (label, arr, unit, color) => {
    const nums = (arr || []).filter((v) => typeof v === 'number' && !isNaN(v));
    if (!nums.length) return '';
    const avg = nums.reduce((a, b) => a + b, 0) / nums.length;
    const peak = Math.max(...nums);
    return `<div style="display:flex;flex-direction:column;gap:2px;min-width:124px">`
      + `<div style="display:flex;justify-content:space-between;gap:6px"><span class="dim">${label}</span><span>${avg.toFixed(0)} / <b>${peak.toFixed(0)}</b>${unit}</span></div>`
      + _weekSparkSvg(arr, color)
      + `</div>`;
  };
  const toggle = `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">`
    + `<span class="dim">Trends (avg / peak)</span>`
    + `<span style="display:flex;gap:4px">`
    + `<button class="mini${_weekTrendRange === '24h' ? ' on' : ''}" data-wt-range="24h">24h</button>`
    + `<button class="mini${_weekTrendRange === '7d' ? ' on' : ''}" data-wt-range="7d">7d</button>`
    + `</span></div>`;
  const row = [
    card('VRAM', s.vram, ' GB', 'var(--cyan)'),
    card('Hotspot', s.hotspot, '°', 'var(--amber)'),
    card('GPU', s.gpu, '%', 'var(--green)'),
    card('CPU', s.cpu, '%', 'var(--text)'),
  ].filter(Boolean).join('');
  setHTML(box, toggle + `<div style="display:flex;flex-wrap:wrap;gap:10px">${row}</div>`);
  box.querySelectorAll('[data-wt-range]').forEach((b) => {
    b.onclick = () => { _weekTrendRange = b.dataset.wtRange; loadWeekTrends(); };
  });
}
setInterval(() => { if (!document.hidden) loadWeek(); }, 300000);
// a tab opened in the background skipped its first load: fill the card as soon as it's looked at, not 5 min later
document.addEventListener('visibilitychange', () => { if (!document.hidden && !$('weekStats')?.children.length) loadWeek(); });

