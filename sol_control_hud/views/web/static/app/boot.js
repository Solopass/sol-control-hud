// start-up: first load and timers (split from app.js)
'use strict';
(async function start() {
  try {
    const meta = await (await fetch('/api/meta', { cache: 'no-store' })).json();
    themes = meta.themes || {};
    $('theme').innerHTML = Object.entries(themes).map(([k, t]) => `<option value="${esc(k)}">${esc(t.name)}</option>`).join('');
    applyTheme(meta.theme);
    renderThemeMenu();
    const btn = $('themeMenuBtn'), pop = $('themePop');
    if (btn && pop) {
      const closePop = () => { pop.hidden = true; btn.setAttribute('aria-expanded', 'false'); };
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const open = pop.hidden;
        pop.hidden = !open;
        btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
      pop.addEventListener('click', (e) => {
        const card = e.target.closest('.theme-card');
        if (card && card.dataset.theme) {
          $('theme').value = card.dataset.theme;
          $('theme').dispatchEvent(new Event('change'));
          return;
        }
        const sw = e.target.closest('.accent-swatch');
        if (sw && sw.dataset.accent) {
          setAccentOverride(sw.dataset.accent);
        }
      });
      const picker = $('accentPicker');
      if (picker) picker.addEventListener('input', (e) => setAccentOverride(e.target.value));
      const reset = $('accentResetBtn');
      if (reset) reset.addEventListener('click', () => setAccentOverride(''));
      document.addEventListener('click', (e) => {
        if (!pop.hidden && !pop.contains(e.target) && !btn.contains(e.target)) closePop();
      });
      document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !pop.hidden) closePop(); });
    }
  } catch (e) { /* default colors */ }
  await loadHistory();
  loadControl();
  loadWeek();
  loadPorts();
  loadDisplays();
  loadGuard();
  await initVaults();
  loadNotes();
  loadOvernight();
  initPlayground();
  initProcs();
  initMediaControls();
  initQuickSearch();
  initTorlink();
  initVirusTotal();
  loadProcs();
  loadMediaSession();
  setInterval(() => { if (!document.hidden) loadOvernight(); }, 4000);
  setInterval(() => { if (!document.hidden) { loadProcs(); loadMediaSession(); } }, 4000);
  const widthBtn = $('qbWidthBtn');
  if (widthBtn) {
    const applyViewMode = (mode) => {
      const wide = mode === 'wide';
      document.body.classList.toggle('view-wide', wide);
      widthBtn.setAttribute('aria-pressed', wide ? 'true' : 'false');
      widthBtn.textContent = wide ? '◧ Half' : '⊞ Full';
      if (typeof packCards === 'function') requestAnimationFrame(packCards);
    };
    let savedMode = 'half';
    try { savedMode = localStorage.getItem('sch-view-mode') || 'half'; } catch (e) { /* storage optional */ }
    applyViewMode(savedMode);
    widthBtn.addEventListener('click', () => {
      const next = document.body.classList.contains('view-wide') ? 'half' : 'wide';
      try { localStorage.setItem('sch-view-mode', next); } catch (e) { /* storage optional */ }
      applyViewMode(next);
    });
  }
  if (!document.hidden) connect();
})();
