// command palette (Ctrl+K) (split from app.js)
'use strict';
// Command Palette (Ctrl+K) + sol-search integration
let paletteOpen = false;
let paletteSelectedIndex = 0;
let paletteSearchHits = [];
let paletteSearchQuery = '';
let paletteSearchTimer = null;
let paletteSearchSeq = 0;
let paletteSearchState = '';

function openPalette() {
  paletteOpen = true;
  $('paletteModal').hidden = false;
  $('paletteInput').value = '';
  paletteSearchHits = [];
  paletteSearchQuery = '';
  paletteSearchState = '';
  renderPalette('');
  $('paletteInput').focus();
}

function closePalette() {
  paletteOpen = false;
  $('paletteModal').hidden = true;
  if (paletteSearchTimer) { clearTimeout(paletteSearchTimer); paletteSearchTimer = null; }
}

function _parsePaletteSearch(raw) {
  let text = (raw || '').trim();
  let mode = '';
  let project = '';
  const kwMatch = text.match(/^(?:kw:|keyword:|\?)\s*/i);
  if (kwMatch) { mode = 'keyword'; text = text.slice(kwMatch[0].length).trim(); }
  const projMatch = text.match(/\bin:([A-Za-z0-9._-]+)\b/i);
  if (projMatch) {
    project = projMatch[1];
    text = text.replace(projMatch[0], '').trim();
  }
  return { q: text, mode, project };
}

function _schedulePaletteSearch(raw) {
  if (paletteSearchTimer) { clearTimeout(paletteSearchTimer); paletteSearchTimer = null; }
  const parsed = _parsePaletteSearch(raw);
  if (parsed.q.length < 3) {
    paletteSearchHits = [];
    paletteSearchQuery = '';
    paletteSearchState = '';
    return;
  }
  const key = `${parsed.mode}|${parsed.project}|${parsed.q}`;
  if (key === paletteSearchQuery) return;
  paletteSearchState = 'searching';
  paletteSearchTimer = setTimeout(async () => {
    const mySeq = ++paletteSearchSeq;
    const params = new URLSearchParams({ q: parsed.q, k: '6' });
    if (parsed.project) params.set('project', parsed.project);
    if (parsed.mode) params.set('mode', parsed.mode);
    try {
      const r = await (await fetch(`/api/search?${params.toString()}`, { cache: 'no-store' })).json();
      if (mySeq !== paletteSearchSeq || !paletteOpen) return;
      paletteSearchQuery = key;
      paletteSearchHits = (r && r.ok && Array.isArray(r.hits)) ? r.hits : [];
      paletteSearchState = r && r.ok ? '' : (r?.why || 'index unavailable');
      renderPalette($('paletteInput')?.value || '');
    } catch {
      if (mySeq !== paletteSearchSeq || !paletteOpen) return;
      paletteSearchHits = [];
      paletteSearchState = 'search failed';
      renderPalette($('paletteInput')?.value || '');
    }
  }, 220);
}

if ($('cmdPaletteBtn')) $('cmdPaletteBtn').onclick = openPalette;
if ($('paletteModal')) {
  $('paletteModal').addEventListener('click', (e) => { if (e.target.id === 'paletteModal') closePalette(); });
}

addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    if (paletteOpen) closePalette(); else openPalette();
  } else if (e.key === 'Escape') {
    if (paletteOpen) closePalette();
    if ($('composerModal') && !$('composerModal').hidden) $('composerModal').hidden = true;
    if ($('gitModal') && !$('gitModal').hidden) $('gitModal').hidden = true;
    if ($('doctorModal') && !$('doctorModal').hidden) $('doctorModal').hidden = true;
  }
});

function getPaletteItems(query) {
  const q = query.toLowerCase().trim();
  const items = [
    { label: 'Run SOL System Doctor (Health Check)', cat: 'System', run: () => { closePalette(); openDoctorModal(); } },
    { label: 'Wake Local AI (Desk Mode)', cat: 'AI', run: () => { closePalette(); post('/api/action', { action: 'ai_power', target: 'on' }).then((r) => toast(r.why)); } },
    { label: 'New Scratch Note / Composer', cat: 'Action', run: () => { closePalette(); $('notesComposeBtn')?.click(); } },
    { label: 'Inspect & Acknowledge Crashes', cat: 'Action', run: () => { closePalette(); post('/api/action', { action: 'ack_crashes' }).then((r) => toast(r.why)); } },
    { label: 'Unload All Local AI Models', cat: 'AI', run: () => { closePalette(); post('/api/action', { action: 'models_unload_all' }).then((r) => toast(r.why)); } },
    { label: 'Start Away Mode + Sleep', cat: 'System', run: () => { closePalette(); post('/api/action', { action: 'away-sleep' }).then((r) => toast(r.why)); } },
  ];

  // Build model load items dynamically from live control.desk_models (no hardcoded model names/descriptions)
  const deskModels = Array.isArray(control?.desk_models) ? control.desk_models : [];
  if (deskModels.length) {
    for (const m of deskModels) {
      const id = typeof m === 'string' ? m : (m.id || m.name || '');
      if (!id) continue;
      const desc = typeof m === 'object' ? (m.note || m.description || m.label || '') : '';
      const label = desc ? `Load ${id} (${desc})` : `Load ${id}`;
      items.push({
        label,
        cat: 'Model',
        run: () => { closePalette(); post('/api/action', { action: 'model', target: id, op: 'load' }).then((r) => toast(r.why)); }
      });
    }
  } else {
    const liveModels = Array.isArray(control?.models) ? control.models : [];
    for (const m of liveModels) {
      const id = typeof m === 'string' ? m : (m.id || m.name || '');
      if (!id) continue;
      items.push({
        label: `Load ${id}`,
        cat: 'Model',
        run: () => { closePalette(); post('/api/action', { action: 'model', target: id, op: 'load' }).then((r) => toast(r.why)); }
      });
    }
  }

  if (control?.chains) {
    for (const c of control.chains) {
      items.push({
        label: `Run Chain: ${c.name}`,
        cat: 'Chain',
        run: () => { closePalette(); post('/api/action', { action: 'chain', target: c.name, op: 'run' }).then((r) => toast(r.why)); }
      });
    }
  }

  if (typeof launchpadPaletteItems === 'function') items.push(...launchpadPaletteItems());   // launchpad.js
  if (typeof layoutPaletteItems === 'function') items.push(...layoutPaletteItems());         // layouts.js

  for (const n of allNotesCache) {
    items.push({
      label: `Note: ${n.title} (${n.vault})`,
      cat: 'Note',
      run: () => { closePalette(); post('/api/action', { action: 'open_note', vault: n.vault, file: n.file }).then((r) => toast(r.why)); }
    });
  }

  const filtered = q ? items.filter((it) => it.label.toLowerCase().includes(q) || it.cat.toLowerCase().includes(q)) : items;

  const parsed = _parsePaletteSearch(query);
  if (parsed.q.length >= 3 && paletteSearchHits.length) {
    for (const h of paletteSearchHits) {
      const loc = `${h.path}:${h.start}-${h.end}`;
      const shortPath = String(h.path || '').replace(/^D:\\(?:Workspace|OBVLT)\\/i, '');
      const snip = String(h.snippet || '').replace(/\s+/g, ' ').trim().slice(0, 90);
      const badge = h.mode === 'keyword' ? 'Search · kw' : 'Search';
      const score = typeof h.score === 'number' ? ` ${h.score.toFixed(2)}` : '';
      filtered.push({
        label: `${shortPath}:${h.start}${score}${snip ? ' — ' + snip : ''}`,
        cat: badge,
        run: () => {
          closePalette();
          if (navigator.clipboard?.writeText) navigator.clipboard.writeText(loc).catch(() => {});
          const m = String(h.path || '').match(/^D:\\OBVLT\\(.+\.md)$/i);
          if (m) {
            post('/api/action', { action: 'open_note', vault: 'OBVLT', file: m[1].replace(/\\/g, '/') })
              .then((r) => toast(r?.why || `Copied ${loc}`));
          } else {
            toast(`Copied ${loc}`);
          }
        },
      });
    }
  }
  return filtered;
}

function renderPalette(query) {
  const items = getPaletteItems(query).slice(0, 20);
  paletteSelectedIndex = Math.min(paletteSelectedIndex, Math.max(0, items.length - 1));
  const hint = paletteSearchState === 'searching'
    ? '<div class="empty">searching local index…</div>'
    : (paletteSearchState ? `<div class="empty">${esc(paletteSearchState)}</div>` : '');
  if (!items.length) {
    setHTML($('paletteList'), hint || '<div class="empty">no matching commands or notes (type 3+ chars to search index; prefix kw: or in:repo)</div>');
    return;
  }
  const html = items.map((it, idx) => `
    <div class="palette-item ${idx === paletteSelectedIndex ? 'selected' : ''}" data-idx="${idx}">
      <span>${esc(it.label)}</span>
      <span class="cat">${esc(it.cat)}</span>
    </div>
  `).join('') + hint;
  setHTML($('paletteList'), html);
}

if ($('paletteInput')) {
  $('paletteInput').oninput = (e) => {
    paletteSelectedIndex = 0;
    _schedulePaletteSearch(e.target.value);
    renderPalette(e.target.value);
  };

  $('paletteInput').onkeydown = (e) => {
    const items = getPaletteItems($('paletteInput').value).slice(0, 20);
    if (!items.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      paletteSelectedIndex = (paletteSelectedIndex + 1) % items.length;
      renderPalette($('paletteInput').value);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      paletteSelectedIndex = (paletteSelectedIndex - 1 + items.length) % items.length;
      renderPalette($('paletteInput').value);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (items[paletteSelectedIndex]) {
        items[paletteSelectedIndex].run();
      }
    }
  };
}

if ($('paletteList')) {
  $('paletteList').addEventListener('click', (e) => {
    const itemEl = e.target.closest('.palette-item');
    if (!itemEl) return;
    const idx = parseInt(itemEl.dataset.idx, 10);
    const items = getPaletteItems($('paletteInput').value).slice(0, 20);
    if (items[idx]) items[idx].run();
  });
}

setInterval(() => { if (!document.hidden) loadNotes(); }, 15000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadNotes(); });

