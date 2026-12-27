// Git history card: what the Git tool did, newest first (git_history.py, GET /api/git-history). View only.
'use strict';
const GH_PAGE = 300;
const GH_STORE = 'sol.gitHistoryFilters';
const GH_RANGES = ['today', 'week', 'month', 'all'];
const GH_RESULT = {
  ok: ['done', 'var(--green)'],
  blocked: ['blocked', 'var(--amber)'],
  failed: ['failed', 'var(--red)'],
  waiting: ['needs your OK', 'var(--cyan)'],
};

let ghLimit = GH_PAGE;
let ghProblems = false;
let ghRange = 'all';
let ghAction = '';
let ghWho = '';
let ghQuery = '';
let ghSeq = 0;
let ghLastEntries = [];
let ghSearchTimer = null;

function _ghLoadPrefs() {
  try {
    const saved = JSON.parse(localStorage.getItem(GH_STORE) || '{}');
    if (saved && typeof saved === 'object') {
      if (GH_RANGES.includes(saved.range)) ghRange = saved.range;
      ghProblems = !!saved.problems;
      if (typeof saved.action === 'string') ghAction = saved.action;
      if (typeof saved.who === 'string') ghWho = saved.who;
      if (typeof saved.repo === 'string' && $('ghRepo')) $('ghRepo').dataset.pending = saved.repo;
    }
  } catch { /* ignore storage errors */ }
}

function _ghSavePrefs() {
  try {
    const pick = $('ghRepo');
    localStorage.setItem(GH_STORE, JSON.stringify({
      range: ghRange,
      repo: pick ? pick.value : '',
      action: ghAction,
      who: ghWho,
      problems: ghProblems,
    }));
  } catch { /* ignore storage errors */ }
}

function _ghSyncButtons() {
  document.querySelectorAll('[data-gh-range]').forEach((b) => {
    const on = b.dataset.ghRange === ghRange;
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', String(on));
  });
  const prob = $('ghProblems');
  if (prob) {
    prob.setAttribute('aria-pressed', String(ghProblems));
    prob.classList.toggle('on', ghProblems);
  }
}

function _ghDayLabel(d) {
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const that = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const diffDays = Math.round((today - that) / 86400000);
  if (diffDays === 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
}

function _ghDayKey(e) {
  const at = new Date(e.at);
  if (isNaN(at)) return 'unknown';
  return `${at.getFullYear()}-${String(at.getMonth() + 1).padStart(2, '0')}-${String(at.getDate()).padStart(2, '0')}`;
}

function ghRow(e, policyMap) {
  const [word, color] = GH_RESULT[e.result] || [e.result || '?', 'var(--dim)'];
  const at = new Date(e.at), known = !isNaN(at);
  const repoName = e.repo || '';
  const pol = repoName && policyMap ? (policyMap[repoName] || '') : '';
  const polHtml = pol ? ` <span class="gh-pol" title="Push policy: ${esc(pol)}">${esc(pol)}</span>` : '';
  const tip = [
    known ? at.toLocaleString() : '',
    e.branch && `branch ${e.branch}`,
    e.commit && `commit ${e.commit} (click to copy)`,
    pol && `policy ${pol}`,
  ].filter(Boolean).join(' · ');
  const copyCls = e.commit ? ' copyable' : '';
  const copyAttr = e.commit ? ` data-gh-copy="${esc(e.commit)}"` : '';
  return `<div class="ghrow${copyCls}"${copyAttr} title="${esc(tip)}"><span class="meta">${known ? portWhen(at / 1000) : ''}</span>`
    + `<b>${esc(repoName || 'all projects')}${polHtml}</b><span class="ghact">${esc(e.action)} <span style="color:${color}">${esc(word)}</span></span>`
    + `<span class="ghtext">${esc(e.text)}${e.who ? ` <span class="dim">· ${esc(e.who)}</span>` : ''}</span></div>`;
}

function _ghRenderSummary(summary) {
  const el = $('ghSummary');
  if (!el) return;
  if (!summary) { el.hidden = true; return; }
  const parts = [];
  if (summary.commits) parts.push(`<span><b>${summary.commits}</b> commit${summary.commits === 1 ? '' : 's'}</span>`);
  if (summary.pushes) parts.push(`<span><b>${summary.pushes}</b> push${summary.pushes === 1 ? '' : 'es'}</span>`);
  if (summary.blocked) parts.push(`<button class="gh-pill warn" data-gh-jump-prob="1" title="Show problems only"><b>${summary.blocked}</b> blocked</button>`);
  if (summary.failed) parts.push(`<button class="gh-pill fail" data-gh-jump-prob="1" title="Show problems only"><b>${summary.failed}</b> failed</button>`);
  if (summary.waiting) parts.push(`<button class="gh-pill wait" data-gh-jump-prob="1" title="Show problems only"><b>${summary.waiting}</b> needs OK</button>`);
  if (!parts.length) { el.hidden = true; return; }
  el.hidden = false;
  setHTML(el, parts.join(''));
  el.querySelectorAll('[data-gh-jump-prob]').forEach((btn) => {
    btn.onclick = () => {
      ghProblems = true;
      ghLimit = GH_PAGE;
      _ghSyncButtons();
      _ghSavePrefs();
      $('ghList').scrollTop = 0;
      loadGitHistory();
    };
  });
}

let _ghAttFetchedAt = 0;
async function loadGitAttention(force = false) {
  if (document.hidden) return;
  if (typeof cardShown === 'function' && !cardShown('c-git-history')) return;
  if (!force && Date.now() - _ghAttFetchedAt < 60000) return;
  const anchor = $('ghSummary');
  if (!anchor) return;
  let el = $('ghAttention');
  if (!el) {
    el = document.createElement('div');
    el.id = 'ghAttention';
    el.style.cssText = 'display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:6px;font-size:11.5px;';
    anchor.before(el);
  }
  let h;
  try { h = await (await fetch('/api/hygiene-summary', { cache: 'no-store' })).json(); } catch { return; }
  _ghAttFetchedAt = Date.now();
  if (!h || !h.ok) { el.hidden = true; return; }
  const parts = [];
  if (h.grade) {
    const gColor = h.grade === 'A' ? 'var(--green)' : h.grade === 'B' ? 'var(--cyan)' : 'var(--amber)';
    parts.push(`<span class="gh-pill" title="Workspace hygiene grade (${esc(h.generated_at || '')})"><b style="color:${gColor}">${esc(h.grade)}</b> ${esc(h.score ?? '')}</span>`);
  }
  const addChips = (arr, label, cls, fmt) => {
    if (!arr?.length) return;
    const names = arr.slice(0, 4).map(fmt).join(', ');
    const more = arr.length > 4 ? ` +${arr.length - 4}` : '';
    const first = arr[0]?.repo || '';
    parts.push(`<button class="gh-pill ${cls}" data-gh-att-repo="${esc(first)}" title="${esc(arr.map(fmt).join('\n'))}"><b>${arr.length}</b> ${label}: ${esc(names + more)}</button>`);
  };
  addChips(h.dirty, 'dirty', 'warn', (x) => `${x.repo} (${x.count})`);
  addChips(h.ahead, 'unpushed', 'wait', (x) => `${x.repo} (+${x.count})`);
  addChips(h.behind, 'behind', 'fail', (x) => `${x.repo} (-${x.count})`);
  if (!parts.length) { el.hidden = true; return; }
  el.hidden = false;
  setHTML(el, parts.join(''));
  el.querySelectorAll('[data-gh-att-repo]').forEach((btn) => {
    btn.onclick = () => {
      const repo = btn.dataset.ghAttRepo;
      const pick = $('ghRepo');
      if (repo && pick && [...pick.options].some((o) => o.value === repo)) {
        pick.value = repo;
        ghLimit = GH_PAGE;
        _ghSavePrefs();
        loadGitHistory();
      } else if (repo && navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(repo).then(() => toast(`Copied ${repo}`)).catch(() => {});
      }
    };
  });
}

function _ghSyncSelect(sel, defaultLabel, items, wanted) {
  if (!sel || document.activeElement === sel) return;
  const opts = [`<option value="">${esc(defaultLabel)}</option>`, ...items.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`)].join('');
  setHTML(sel, opts);
  sel.value = wanted && items.includes(wanted) ? wanted : '';
}

function _ghExportCsv() {
  if (!ghLastEntries.length) {
    if (typeof toast === 'function') toast('Nothing to export');
    return;
  }
  const cols = ['at', 'repo', 'action', 'result', 'branch', 'commit', 'who', 'text'];
  const escCsv = (v) => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const lines = [cols.join(','), ...ghLastEntries.map((e) => cols.map((c) => escCsv(e[c])).join(','))];
  const blob = new Blob([lines.join('\n') + '\n'], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `git-history-${ghRange}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function loadGitHistory() {
  if (typeof cardShown === 'function' && !cardShown('c-git-history')) return;   // hidden in this layout: not polled (layouts.js)
  loadGitAttention();
  const seq = ++ghSeq;
  const pick = $('ghRepo');
  const repo = pick.dataset.pending !== undefined ? pick.dataset.pending : pick.value;
  const params = new URLSearchParams({
    limit: String(ghLimit),
    problems: ghProblems ? '1' : '0',
    range: ghRange,
    repo,
    action: ghAction,
    who: ghWho,
    q: ghQuery,
  });
  let d;
  try {
    const r = await fetch(`/api/git-history?${params.toString()}`, { cache: 'no-store' });
    if (!r.ok) throw new Error(r.status);
    d = await r.json();
  } catch {
    if (seq === ghSeq) {
      $('ghCount').textContent = 'could not read the log';
      if ($('ghStale')) $('ghStale').hidden = false;
    }
    return;
  }
  if (seq !== ghSeq) return;                                                    // a newer request is on its way
  if ($('ghStale')) $('ghStale').hidden = true;
  delete pick.dataset.pending;
  _ghSyncSelect(pick, 'All projects', d.repos || [], repo);
  _ghSyncSelect($('ghAction'), 'All actions', d.actions || [], ghAction);
  _ghSyncSelect($('ghWho'), 'All sources', d.sources || [], ghWho);
  let droppedStale = false;
  if (repo && document.activeElement !== pick && !(d.repos || []).includes(repo)) {
    pick.value = '';
    droppedStale = true;
  }
  if (ghAction && document.activeElement !== $('ghAction') && !(d.actions || []).includes(ghAction)) {
    ghAction = '';
    droppedStale = true;
  }
  if (ghWho && document.activeElement !== $('ghWho') && !(d.sources || []).includes(ghWho)) {
    ghWho = '';
    droppedStale = true;
  }
  if (droppedStale) {
    _ghSavePrefs();
    return loadGitHistory();
  }
  ghLastEntries = d.entries || [];
  $('ghCount').textContent = `${d.total} ${ghProblems ? 'problem' : 'action'}${d.total === 1 ? '' : 's'}`;
  _ghRenderSummary(d.summary);
  if (!ghLastEntries.length) {
    const filtered = !!(pick.value || ghProblems || ghAction || ghWho || ghQuery || ghRange !== 'all');
    setHTML($('ghList'), `<div class="empty">${filtered ? 'nothing matches this filter' : 'nothing yet: the next commit, push or pull shows up here'}</div>`);
  } else {
    let lastDay = '';
    const html = [];
    for (const e of ghLastEntries) {
      const dk = _ghDayKey(e);
      if (dk !== lastDay) {
        lastDay = dk;
        const at = new Date(e.at);
        const label = isNaN(at) ? 'Earlier' : _ghDayLabel(at);
        html.push(`<div class="gh-day">${esc(label)}</div>`);
      }
      html.push(ghRow(e, d.policy || {}));
    }
    setHTML($('ghList'), html.join(''));
    $('ghList').querySelectorAll('[data-gh-copy]').forEach((row) => {
      row.onclick = async () => {
        const sha = row.dataset.ghCopy;
        if (!sha) return;
        try {
          await navigator.clipboard.writeText(sha);
          if (typeof toast === 'function') toast(`Copied commit ${sha}`);
        } catch { /* ignore clipboard errors */ }
      };
    });
  }
  $('ghMore').hidden = ghLastEntries.length >= d.total;
}

_ghLoadPrefs();
_ghSyncButtons();

document.querySelectorAll('[data-gh-range]').forEach((b) => {
  b.onclick = () => {
    const next = b.dataset.ghRange;
    if (!GH_RANGES.includes(next)) return;
    ghRange = next;
    ghLimit = GH_PAGE;
    _ghSyncButtons();
    _ghSavePrefs();
    $('ghList').scrollTop = 0;
    loadGitHistory();
  };
});
$('ghRepo').onchange = () => { ghLimit = GH_PAGE; $('ghList').scrollTop = 0; $('ghRepo').blur(); _ghSavePrefs(); loadGitHistory(); };
if ($('ghAction')) $('ghAction').onchange = () => { ghAction = $('ghAction').value; ghLimit = GH_PAGE; $('ghList').scrollTop = 0; $('ghAction').blur(); _ghSavePrefs(); loadGitHistory(); };
if ($('ghWho')) $('ghWho').onchange = () => { ghWho = $('ghWho').value; ghLimit = GH_PAGE; $('ghList').scrollTop = 0; $('ghWho').blur(); _ghSavePrefs(); loadGitHistory(); };
if ($('ghQuery')) {
  $('ghQuery').oninput = () => {
    clearTimeout(ghSearchTimer);
    ghSearchTimer = setTimeout(() => {
      ghQuery = $('ghQuery').value.trim();
      ghLimit = GH_PAGE;
      $('ghList').scrollTop = 0;
      loadGitHistory();
    }, 180);
  };
  $('ghQuery').onkeydown = (ev) => {
    if (ev.key === 'Escape' && $('ghQuery').value) {
      ev.stopPropagation();
      clearTimeout(ghSearchTimer);
      $('ghQuery').value = '';
      ghQuery = '';
      ghLimit = GH_PAGE;
      loadGitHistory();
    }
  };
}
$('ghProblems').onclick = () => {
  ghProblems = !ghProblems;
  ghLimit = GH_PAGE;
  _ghSyncButtons();
  _ghSavePrefs();
  $('ghList').scrollTop = 0;
  loadGitHistory();
};
if ($('ghExport')) $('ghExport').onclick = _ghExportCsv;
$('ghMore').onclick = () => { ghLimit += GH_PAGE; loadGitHistory(); };
window.focusGitHistoryRepo = (repoName) => {
  const name = String(repoName || '').trim();
  const pick = $('ghRepo');
  if (!name || !pick) return;
  pick.dataset.pending = name;
  ghLimit = GH_PAGE;
  if ($('ghList')) $('ghList').scrollTop = 0;
  const card = $('c-git-history');
  if (card && typeof card.scrollIntoView === 'function') {
    card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  loadGitHistory().then(_ghSavePrefs);
};
setInterval(() => { if (!document.hidden) loadGitHistory(); }, 15000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadGitHistory(); });
loadGitHistory();
