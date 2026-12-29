// Power-user keyboard shortcuts & persistent notification drawer (Phase 2.1 & 2.4)
'use strict';

function _isTypingTarget(el) {
  if (!el) return false;
  const tag = String(el.tagName || '').toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (el.isContentEditable) return true;
  return false;
}

function toggleAlertDrawer(forceOpen) {
  const drawer = $('alertDrawer');
  if (!drawer) return;
  const open = typeof forceOpen === 'boolean' ? forceOpen : drawer.hidden;
  drawer.hidden = !open;
  if (open) loadAlertHistory();
}

function toggleShortcutsModal(forceOpen) {
  const modal = $('shortcutsModal');
  if (!modal) return;
  const open = typeof forceOpen === 'boolean' ? forceOpen : modal.hidden;
  modal.hidden = !open;
}

async function loadAlertHistory() {
  try {
    const res = await (await fetch('/api/alerts', { cache: 'no-store' })).json();
    if (!res?.ok) return;
    const badge = $('qbAlertBadge');
    const items = Array.isArray(res.items) ? res.items : [];
    const unread = Number(res.unread || 0);
    if (badge) {
      badge.hidden = unread <= 0;
      badge.textContent = unread > 99 ? '99+' : String(unread);
      const top = items.find((it) => !it.read && it.level === 'error')
        ? 'bad'
        : items.find((it) => !it.read && it.level === 'warning') ? 'warn' : 'ok';
      badge.className = `alert-badge ${top}`;
    }
    const list = $('alertDrawerList');
    if (!list) return;
    const filter = $('alertLevelFilter')?.value || 'all';
    const shown = filter === 'all' ? items : items.filter((it) => it.level === filter);
    if (!shown.length) {
      setHTML(list, '<div class="empty">no alerts recorded</div>');
      return;
    }
    const snoozed = res.snoozed_until || {};
    const fmt = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
    setHTML(list, shown.map((it) => {
      const snz = snoozed[it.kind] ? `<span class="dim small">snoozed</span>` : '';
      const snzBtn = it.kind !== 'crash'
        ? `<button class="mini ghost" data-alert-snooze="${esc(it.kind)}" title="Snooze this alert kind for 1 hour">Snooze 1h</button>`
        : '';
      return `<div class="alert-item level-${esc(it.level)}${it.read ? ' read' : ''}" data-alert-card="${esc(it.card_id || '')}">`
        + `<div class="alert-item-head"><span class="pill ${it.level === 'error' ? 'bad' : it.level === 'warning' ? 'warn' : 'ok'}">${esc(it.level)}</span>`
        + `<b>${esc(it.title)}</b><span class="dim small">${esc(fmt(it.at))}</span>${snz}</div>`
        + `<div class="dim small">${esc(it.text)}</div>`
        + `<div class="alert-item-acts">${snzBtn}</div>`
        + `</div>`;
    }).join(''));
  } catch (e) { /* optional polling */ }
}

function initShortcutsAndAlerts() {
  const bell = $('qbAlertBell');
  if (bell) bell.onclick = () => toggleAlertDrawer();
  const closeBtn = $('alertDrawerClose');
  if (closeBtn) closeBtn.onclick = () => toggleAlertDrawer(false);
  const markBtn = $('alertMarkReadBtn');
  if (markBtn) markBtn.onclick = async () => { await post('/api/action', { action: 'alerts_mark_read' }); loadAlertHistory(); };
  const clearBtn = $('alertClearBtn');
  if (clearBtn) clearBtn.onclick = async () => { await post('/api/action', { action: 'alerts_clear' }); loadAlertHistory(); };
  const lvl = $('alertLevelFilter');
  if (lvl) lvl.onchange = () => loadAlertHistory();

  const drawerList = $('alertDrawerList');
  if (drawerList) {
    drawerList.addEventListener('click', async (e) => {
      const snz = e.target.closest('[data-alert-snooze]');
      if (snz) {
        e.stopPropagation();
        const r = await post('/api/action', { action: 'alerts_snooze', kind: snz.dataset.alertSnooze, minutes: 60 });
        if (r?.why) toast(r.why);
        loadAlertHistory();
        return;
      }
      const row = e.target.closest('[data-alert-card]');
      if (row && row.dataset.alertCard && typeof window.jumpToCard === 'function') {
        toggleAlertDrawer(false);
        window.jumpToCard(row.dataset.alertCard);
      }
    });
  }

  const scClose = $('shortcutsModalClose');
  if (scClose) scClose.onclick = () => toggleShortcutsModal(false);
  const scModal = $('shortcutsModal');
  if (scModal) scModal.addEventListener('click', (e) => { if (e.target.id === 'shortcutsModal') toggleShortcutsModal(false); });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if ($('alertDrawer') && !$('alertDrawer').hidden) toggleAlertDrawer(false);
      if ($('shortcutsModal') && !$('shortcutsModal').hidden) toggleShortcutsModal(false);
      return;
    }
    if (_isTypingTarget(e.target)) return;
    if (e.key === '?' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      toggleShortcutsModal();
      return;
    }
    if (e.altKey && !e.ctrlKey && !e.metaKey) {
      const k = e.key.toLowerCase();
      if (k === 'f') {
        e.preventDefault();
        $('qbWidthBtn')?.click();
      } else if (k === 'a') {
        e.preventDefault();
        if (typeof window.jumpToCard === 'function') window.jumpToCard('c-playground');
        setTimeout(() => $('pgPrompt')?.focus(), 80);
      } else if (k === 'n') {
        e.preventDefault();
        toggleAlertDrawer();
      } else if (k >= '1' && k <= '6') {
        const pills = document.querySelectorAll('#qbPresets .qb-pill');
        const idx = parseInt(k, 10) - 1;
        if (pills[idx]) { e.preventDefault(); pills[idx].click(); }
      }
    }
  });

  loadAlertHistory();
  setInterval(() => { if (!document.hidden) loadAlertHistory(); }, 20000);
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { _isTypingTarget };
} else {
  initShortcutsAndAlerts();
}
