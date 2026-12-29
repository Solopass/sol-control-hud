// ⚙ Settings: everything you can change about the app, the ticker and the local AI in one place.
// Reads GET /api/settings; each change is one POST (action "setting"), checked by settings_api.py on the server.
// Loaded after app.js and uses its helpers ($, esc, post, toast, setHTML).
'use strict';

function swRow(key, label, on, hint = '') {
  return `<label class="srow"><span><b>${esc(label)}</b>${hint ? `<span class="dim small">${esc(hint)}</span>` : ''}</span>`
    + `<input type="checkbox" class="switch" data-setting="${esc(key)}"${on ? ' checked' : ''}></label>`;
}

function infoRow(label, hint) {
  return `<div class="srow"><span><b>${esc(label)}</b><span class="dim small">${esc(hint)}</span></span></div>`;
}

function applyAppearance(ap) {
  if (!ap) return;
  if ('card_hover_lift' in ap) document.body.classList.toggle('opt-no-hover-lift', ap.card_hover_lift === false);
  if ('card_accents' in ap) document.body.classList.toggle('opt-no-card-accents', ap.card_accents === false);
  if ('xs_chip_style' in ap) document.body.classList.toggle('opt-no-xs-styled', ap.xs_chip_style === false);
  if ('frosted_glass' in ap) document.body.classList.toggle('opt-no-frosted', ap.frosted_glass === false);
}

async function loadSettings() {
  let d;
  try { d = await (await fetch('/api/settings', { cache: 'no-store' })).json(); } catch (e) { return; }
  const a = d.app || {}, t = d.ticker || {}, ap = d.appearance || {};
  applyAppearance(ap);
  let html = '<section><h3>App</h3>'
    + swRow('ticker_shown', 'Show the taskbar ticker', a.ticker_shown, 'when hidden it stays in the tray')
    + swRow('start_at_login', 'Start when Windows starts', a.start_at_login)
    + swRow('dashboard_at_start', 'Open this dashboard when it starts', a.dashboard_at_start)
    + swRow('notify', 'Notifications', a.notify, 'Away results, chain failures, crashes, disks filling, VRAM spills, stuck media jobs')
    + `<div class="srow"><span><b>Weekly machine digest</b><span class="dim small">Sundays 20:00 in 1Notebook/Digests, beside the Weekly digest chain's note</span></span><button class="mini" data-digest-now>Write it now</button></div>`
    + `<div class="srow"><span><b>Theme</b><span class="dim small">the ticker uses the same one</span></span><select id="setTheme">${$('theme').innerHTML}</select></div>`
    + '<div class="srow"><span><b>Restart SOL Control HUD</b><span class="dim small">cleanly restart the background HUD process and reconnect</span></span><button class="mini danger" data-restart-hud>🔄 Restart HUD</button></div>'
    + '</section>'
    + '<section><h3>Appearance</h3>'
    + swRow('appearance:card_hover_lift', 'Card hover lift & glow', ap.card_hover_lift !== false, 'tactile elevation and ambient glow when hovering over cards')
    + swRow('appearance:card_accents', 'Category color accents', ap.card_accents !== false, 'color-coded top edge accent line for hardware, AI, dev, and health')
    + swRow('appearance:xs_chip_style', 'Styled XS status strips', ap.xs_chip_style !== false, 'subsystem accent line and alert indicators on compact 1-line cards')
    + swRow('appearance:frosted_glass', 'Frosted glass menus', ap.frosted_glass !== false, 'backdrop blur effect on dropdowns, edit bar, and modals')
    + '</section>';
  if (t.available) {
    const preset = t.presets.find((p) => p.key === t.preset);
    html += '<section><h3>Ticker</h3>'
      + `<div class="srow"><span><b>Performance</b><span class="dim small">${esc(preset ? preset.desc : 'your own mix, set in the ticker dialog')}</span></span>`
      + `<select data-setting="preset">${t.presets.map((p) => `<option value="${p.key}"${p.key === t.preset ? ' selected' : ''}>${esc(p.name)}</option>`).join('')}`
      + `${t.preset === 'custom' ? '<option value="" selected disabled>Custom</option>' : ''}</select></div>`
      + `<div class="srow"><span><b>Seconds per slide</b></span><input type="number" min="2" max="60" value="${t.interval_seconds}" data-setting="interval_seconds" class="snum"></div>`
      + `<div class="srow"><span><b>Text size</b></span><select data-setting="font_scale">${t.font_scales.map((f) => `<option value="${f.key}"${f.key === t.font_scale ? ' selected' : ''}>${esc(f.name)}</option>`).join('')}</select></div>`
      + swRow('auto_hide_fullscreen', 'Hide during fullscreen games and videos', t.auto_hide_fullscreen)
      + swRow('alerts_pulse', 'Pulse on alerts', t.alerts_pulse)
      + swRow('alerts_sound', 'Sound on alerts', t.alerts_sound)
      + `<div class="srow col"><span><b>Slides</b><span class="dim small">what the ticker rotates through</span></span><div class="schips">`
      + t.slides.map((s) => `<label><input type="checkbox" data-setting="slide:${s.tag}"${s.on ? ' checked' : ''}>${esc(s.label)}</label>`).join('')
      + '</div></div></section>';
  }
  const g = d.gpu || {};
  if (g.available && (g.apps || []).length) {
    const CHIP = { intel: 'Intel (frees the AMD card)', amd: 'AMD card', auto: 'Windows decides' };
    html += '<section><h3>Graphics chip per app</h3>'
      + (g.intel_available
        ? '<div class="srow"><span><b>Move everyday apps to the Intel chip</b><span class="dim small">leaves the AMD card to the local AI and games; restart each app after a change</span></span><button class="mini go" data-gpu-all="intel">Move all to Intel</button></div>'
        : '<div class="srow warnrow"><span><b>The Intel graphics chip is off</b><span class="dim small">enable iGPU Multi-Monitor in the BIOS first (Advanced → System Agent → Graphics Configuration). Until then these choices change nothing.</span></span></div>')
      + g.apps.map((a) => `<div class="srow"><span><b>${esc(a.label)}</b><span class="dim small">${esc(a.about)}${a.running ? ' · running: restart it after a change' : ''}</span></span>`
        + `<select data-setting="gpu:${a.key}">${['intel', 'amd', 'auto'].map((c) => `<option value="${c}"${a.choice === c ? ' selected' : ''}${c === 'intel' && !g.intel_available ? ' disabled' : ''}>${CHIP[c]}</option>`).join('')}`
        + `${a.choice === 'mixed' ? '<option value="" selected disabled>mixed</option>' : ''}</select></div>`).join('')
      + '</section>';
  }
  const ar = d.alert_rules || {};
  html += '<section><h3>Alert Rules</h3>'
    + `<div class="srow"><span><b>GPU hotspot alert (°C)</b><span class="dim small">warn when hotspot crosses this temp (60–110)</span></span><input type="number" min="60" max="110" value="${ar.gpu_hotspot_c ?? 95}" data-setting="alert_rule:gpu_hotspot_c" class="snum"></div>`
    + `<div class="srow"><span><b>RAM usage alert (%)</b><span class="dim small">warn above this system memory % (50–99)</span></span><input type="number" min="50" max="99" value="${ar.ram_percent ?? 90}" data-setting="alert_rule:ram_percent" class="snum"></div>`
    + `<div class="srow"><span><b>Disk min free (GB)</b><span class="dim small">warn when any drive drops below (5–500)</span></span><input type="number" min="5" max="500" value="${ar.disk_min_free_gb ?? 20}" data-setting="alert_rule:disk_min_free_gb" class="snum"></div>`
    + `<div class="srow"><span><b>Disk rapid fill (GB/hr)</b><span class="dim small">warn on fast space loss (1–200)</span></span><input type="number" min="1" max="200" step="0.5" value="${ar.disk_fast_gb_hr ?? 10}" data-setting="alert_rule:disk_fast_gb_hr" class="snum"></div>`
    + `<div class="srow"><span><b>Claude weekly warn (%)</b><span class="dim small">highlight weekly quota usage (10–100)</span></span><input type="number" min="10" max="100" value="${ar.claude_weekly_warn_pct ?? 85}" data-setting="alert_rule:claude_weekly_warn_pct" class="snum"></div>`
    + `<div class="srow"><span><b>Watched containers</b><span class="dim small">comma-separated Docker names to alert if stopped</span></span><input type="text" value="${esc((ar.watched_containers || []).join(', '))}" placeholder="e.g. caddy, plex" data-setting="alert_rule:watched_containers" class="stext"></div>`
    + '<div class="srow"><span><b>Reset alert rules</b><span class="dim small">restore default thresholds</span></span><button class="mini ghost" data-alert-rules-reset>Reset to defaults</button></div>'
    + '</section>';
  html += '<section><h3>Local AI</h3>'
    + swRow('hud_heal', 'Let the HUD reload a spilled model too', a.hud_heal,
      'off by default: the AI watcher already does it, and waits while a chain or chat uses the model')
    + infoRow('AI on / off, load and unload models', 'on the Local AI card')
    + infoRow('Chain schedules', 'the ⏱ button on each chain in the Chains card')
    + '</section>';
  setHTML($('settingsBody'), html);
  const th = $('setTheme');
  if (th) {
    th.value = $('theme').value;
    th.onchange = () => { $('theme').value = th.value; $('theme').dispatchEvent(new Event('change')); };
  }
}

async function changeSetting(el) {
  const key = el.dataset.setting, value = el.type === 'checkbox' ? el.checked : el.value;
  if (key.startsWith('appearance:')) {
    const target = key.split(':')[1];
    applyAppearance({ [target]: value });
  }
  const r = await post('/api/action', { action: 'setting', target: key, value });
  toast(r.why || (r.ok ? 'saved' : 'that did not work'));
  setTimeout(loadSettings, 700);           // the ticker applies it on its own thread
}

$('settingsBody').addEventListener('click', async (e) => {
  const ar = e.target.closest('[data-alert-rules-reset]');
  if (ar) {
    ar.disabled = true;
    const r = await post('/api/action', { action: 'setting', target: 'alert_rules:reset', value: true });
    toast(r.why || 'Alert rules reset');
    loadSettings();
    return;
  }
  const d = e.target.closest('[data-digest-now]');
  if (d) {
    d.disabled = true;
    const r = await post('/api/action', { action: 'digest_now' });
    toast(r.why || (r.ok ? 'written' : 'that did not work'));
    d.disabled = false;
    return;
  }
  const b = e.target.closest('[data-gpu-all]');
  if (!b) return;
  if (!(await hudConfirm('Move all listed apps to the Intel chip?\n\nEach one switches the next time it starts, so restart them afterwards. Games are not affected.'))) return;
  b.disabled = true;
  const r = await post('/api/action', { action: 'setting', target: 'gpu:all', value: b.dataset.gpuAll });
  toast(r.why || (r.ok ? 'saved' : 'that did not work'));
  loadSettings();
});
$('settingsBody').addEventListener('change', (e) => {
  const el = e.target.closest('[data-setting]');
  if (el) changeSetting(el);
});
async function requestRestart() {
  if (!(await hudConfirm('Restart SOL Control HUD now?'))) return;
  toast('Restarting HUD… reconnecting shortly');
  $('settingsModal').hidden = true;
  await post('/api/action', { action: 'restart' });
}
const srb = $('settingsRestartBtn');
if (srb) srb.onclick = requestRestart;
$('settingsBody').addEventListener('click', (e) => {
  if (e.target.closest('[data-restart-hud]')) requestRestart();
});
$('settingsBtn').onclick = (e) => {
  if (e.ctrlKey || e.metaKey) {
    requestRestart();
    return;
  }
  $('settingsModal').hidden = false;
  loadSettings();
};
$('settingsClose').onclick = () => { $('settingsModal').hidden = true; };
$('settingsModal').addEventListener('click', (e) => { if (e.target.id === 'settingsModal') $('settingsModal').hidden = true; });
addEventListener('keydown', (e) => { if (e.key === 'Escape') $('settingsModal').hidden = true; });
loadSettings();
