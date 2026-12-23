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
  // Zero-loss Card Tab Groups: collapse overlapping visible cards into one tabbed slot
  // without removing any DOM id, loader, preset entry, or feature.
  const CARD_TAB_GROUPS = [
    { key: 'ports-procs', items: [['c-ports', 'Localhost'], ['c-procs', 'Processes']] },
    { key: 'health-suite', items: [['c-health', 'HUD health'], ['c-stab', 'Stability'], ['c-svc', 'Services']] },
    { key: 'overnight-suite', items: [['c-overnight', 'Overnight'], ['c-ask', 'Ask'], ['c-awayq', 'Queue']] },
    { key: 'deck-suite', items: [['c-deck', 'Deck'], ['c-pad', 'iPad 2']] },
  ];
  const syncCardTabs = () => {
    for (const g of CARD_TAB_GROUPS) {
      const members = g.items.map(([id, label]) => ({ id, label, el: $(id) })).filter((m) => m.el);
      const visible = members.filter((m) => !m.el.hidden);
      if (visible.length < 2) {
        for (const m of members) {
          m.el.classList.remove('card-tab-hidden');
          const oldBar = m.el.querySelector(':scope > .card-tabs');
          if (oldBar) oldBar.remove();
        }
        continue;
      }
      let activeId = visible[0].id;
      try {
        const saved = localStorage.getItem(`sch-card-tab-${g.key}`);
        if (saved && visible.some((m) => m.id === saved)) activeId = saved;
      } catch (e) { /* storage optional */ }
      for (const m of members) {
        const oldBar = m.el.querySelector(':scope > .card-tabs');
        if (oldBar) oldBar.remove();
        if (m.el.hidden) {
          m.el.classList.remove('card-tab-hidden');
          continue;
        }
        const isActive = m.id === activeId;
        m.el.classList.toggle('card-tab-hidden', !isActive);
        if (isActive) {
          const bar = document.createElement('div');
          bar.className = 'card-tabs';
          bar.setAttribute('role', 'tablist');
          for (const t of visible) {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = `card-tab-btn${t.id === activeId ? ' on' : ''}`;
            b.setAttribute('role', 'tab');
            b.setAttribute('aria-selected', t.id === activeId ? 'true' : 'false');
            b.textContent = t.label;
            b.addEventListener('click', () => {
              try { localStorage.setItem(`sch-card-tab-${g.key}`, t.id); } catch (e) { /* storage optional */ }
              syncCardTabs();
              const fnName = (typeof LOADERS === 'object' && LOADERS) ? LOADERS[t.id] : null;
              if (fnName && typeof window[fnName] === 'function') window[fnName]();
              if (typeof packCards === 'function') requestAnimationFrame(packCards);
            });
            bar.appendChild(b);
          }
          m.el.prepend(bar);
        }
      }
    }
    if (typeof packCards === 'function') requestAnimationFrame(packCards);
  };
  syncCardTabs();
  window.activateCardTab = (cardId) => {
    for (const g of CARD_TAB_GROUPS) {
      if (g.items.some(([id]) => id === cardId)) {
        try { localStorage.setItem(`sch-card-tab-${g.key}`, cardId); } catch (e) { /* storage optional */ }
        syncCardTabs();
        const fnName = (typeof LOADERS === 'object' && LOADERS) ? LOADERS[cardId] : null;
        if (fnName && typeof window[fnName] === 'function') window[fnName]();
        break;
      }
    }
  };
  const tabGrid = document.querySelector('main.grid');
  if (tabGrid && typeof MutationObserver === 'function') {
    let tabTimer = null;
    const obs = new MutationObserver((muts) => {
      if (!muts.some((m) => m.target.matches?.('article.card'))) return;
      clearTimeout(tabTimer);
      tabTimer = setTimeout(syncCardTabs, 60);
    });
    obs.observe(tabGrid, { subtree: true, attributes: true, attributeFilter: ['hidden'] });
  }
  if (!document.hidden) connect();
})();
