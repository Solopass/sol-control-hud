// Git history card: what the Git tool did, newest first (git_history.py, GET /api/git-history). View only.
'use strict';
const GH_PAGE = 300;
let ghLimit = GH_PAGE, ghProblems = false, ghSeq = 0;
const GH_RESULT = { ok: ['done', 'var(--green)'], blocked: ['blocked', 'var(--amber)'], failed: ['failed', 'var(--red)'], waiting: ['needs your OK', 'var(--cyan)'] };

function ghRow(e) {
  const [word, color] = GH_RESULT[e.result] || [e.result || '?', 'var(--dim)'];
  const at = new Date(e.at), known = !isNaN(at);
  const tip = [known ? at.toLocaleString() : '', e.branch && `branch ${e.branch}`, e.commit && `commit ${e.commit}`].filter(Boolean).join(' · ');
  return `<div class="ghrow" title="${esc(tip)}"><span class="meta">${known ? portWhen(at / 1000) : ''}</span>`
    + `<b>${esc(e.repo || 'all projects')}</b><span class="ghact">${esc(e.action)} <span style="color:${color}">${esc(word)}</span></span>`
    + `<span class="ghtext">${esc(e.text)}${e.who ? ` <span class="dim">· ${esc(e.who)}</span>` : ''}</span></div>`;
}
async function loadGitHistory() {
  if (typeof cardShown === 'function' && !cardShown('c-git-history')) return;   // hidden in this layout: not polled (layouts.js)
  const seq = ++ghSeq, pick = $('ghRepo'), repo = pick.value;
  let d;
  try {
    const r = await fetch(`/api/git-history?limit=${ghLimit}&problems=${ghProblems ? 1 : 0}&repo=${encodeURIComponent(repo)}`, { cache: 'no-store' });
    if (!r.ok) throw new Error(r.status);
    d = await r.json();
  } catch (e) {
    if (seq === ghSeq) $('ghCount').textContent = 'could not read the log';
    return;
  }
  if (seq !== ghSeq) return;                                                    // a newer request is on its way
  const opts = ['<option value="">All projects</option>', ...d.repos.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`)].join('');
  if (document.activeElement !== pick) { setHTML(pick, opts); pick.value = repo; }
  $('ghCount').textContent = `${d.total} ${ghProblems ? 'problem' : 'action'}${d.total === 1 ? '' : 's'}`;
  setHTML($('ghList'), d.entries.length ? d.entries.map(ghRow).join('')
    : `<div class="empty">${repo || ghProblems ? 'nothing matches this filter' : 'nothing yet: the next commit, push or pull shows up here'}</div>`);
  $('ghMore').hidden = d.entries.length >= d.total;
}
$('ghRepo').onchange = () => { ghLimit = GH_PAGE; $('ghList').scrollTop = 0; $('ghRepo').blur(); loadGitHistory(); };
$('ghProblems').onclick = () => {
  ghProblems = !ghProblems; ghLimit = GH_PAGE;
  $('ghProblems').setAttribute('aria-pressed', String(ghProblems));
  $('ghProblems').classList.toggle('on', ghProblems);
  $('ghList').scrollTop = 0;
  loadGitHistory();
};
$('ghMore').onclick = () => { ghLimit += GH_PAGE; loadGitHistory(); };
setInterval(() => { if (!document.hidden) loadGitHistory(); }, 15000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadGitHistory(); });
loadGitHistory();
