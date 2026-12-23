// Process Radar (split from app.js)
'use strict';
// ---------- Process Radar (#c-procs)
let procSortMode = 'cpu';
let procFilterMine = false;
let lastProcData = null;

async function loadProcs() {
  if (document.hidden) return;
  if (typeof cardShown === 'function' && !cardShown('c-procs')) return;
  try {
    const r = await fetch('/api/top-processes', { cache: 'no-store' });
    if (!r.ok) throw new Error(r.status);
    const d = await r.json();
    if (!d.ok) {
      if ($('procStale')) $('procStale').hidden = false;
      return;
    }
    if ($('procStale')) $('procStale').hidden = true;
    lastProcData = d;
    renderProcTable(d);
  } catch (e) {
    if ($('procStale')) $('procStale').hidden = false;
  }
}

function sortedMyProcs(list) {
  const rows = [...(list || [])];
  if (procSortMode === 'mem') {
    rows.sort((a, b) => (b.mem_mb - a.mem_mb) || (b.cpu - a.cpu));
  } else if (procSortMode === 'gpu') {
    rows.sort((a, b) => ((b.chip ? 1 : 0) - (a.chip ? 1 : 0)) || (b.mem_mb - a.mem_mb) || (b.cpu - a.cpu));
  } else {
    rows.sort((a, b) => (b.cpu - a.cpu) || (b.mem_mb - a.mem_mb));
  }
  return rows;
}

function renderProcTable(data) {
  const tbody = $('procRows');
  if (!tbody) return;
  const card = $('c-procs');
  if (card) card.classList.toggle('proc-filter-mine', procFilterMine);

  const list = procFilterMine
    ? sortedMyProcs(data.my_procs)
    : (procSortMode === 'mem' ? data.top_mem : procSortMode === 'gpu' ? data.top_gpu : data.top_cpu);

  const summary = $('procSummary');
  if (summary) {
    summary.textContent = procFilterMine ? `my work (${(list || []).length})` : 'top resource users';
  }

  if (!list || !list.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">${procFilterMine ? 'No matching project or background processes' : 'No processes recorded'}</td></tr>`;
    return;
  }
  tbody.innerHTML = list.map((p) => {
    const chip = p.chip ? `<span class="dim" style="font-size:10px">${esc(p.chip)}</span>` : '<span class="dim">–</span>';
    const detail = p.detail ? ` <span class="dim proc-detail">${esc(p.detail)}</span>` : '';
    const title = p.detail ? `${p.name} — ${p.detail}` : p.name;
    const act = p.where === 'wsl'
      ? '<span class="dim" style="font-size:10px" title="Running inside WSL">WSL</span>'
      : `<button class="mini danger ghost" data-kill-pid="${p.pid}" data-proc-name="${esc(p.name)}" title="End task">✕</button>`;
    return `<tr>` +
      `<td class="dim" data-copy-pid="${p.pid}" style="cursor:pointer" title="Click to copy PID">${p.pid}</td>` +
      `<td class="proc-name-cell" title="${esc(title)}"><b>${esc(p.name)}</b>${detail}</td>` +
      `<td class="num" style="color:${p.cpu > 25 ? 'var(--amber)' : 'inherit'}">${p.cpu}%</td>` +
      `<td class="num">${Math.round(p.mem_mb)} MB</td>` +
      `<td>${chip}</td>` +
      `<td class="act">${act}</td>` +
      `</tr>`;
  }).join('');
}

function initProcs() {
  const table = $('procTable');
  if (table && !table._inited) {
    table._inited = true;
    table.addEventListener('click', async (e) => {
      const copyEl = e.target.closest('[data-copy-pid]');
      if (copyEl) {
        const pid = copyEl.dataset.copyPid;
        try {
          await navigator.clipboard.writeText(pid);
          if (typeof toast === 'function') toast(`Copied PID ${pid}`);
        } catch { /* ignore clipboard errors */ }
        return;
      }
      const btn = e.target.closest('[data-kill-pid]');
      if (!btn) return;
      const pid = parseInt(btn.dataset.killPid, 10);
      const name = btn.dataset.procName || 'process';
      if (!(await hudConfirm(`End process ${name} (PID ${pid})?`))) return;
      const r = await post('/api/action', { action: 'kill_process', target: String(pid) });
      if (r?.ok) {
        toast(`Ended ${name}`);
        loadProcs();
      } else {
        toast(r?.why || 'Could not end process');
      }
    });
  }

  const filterBtn = $('procFilterMine');
  if (filterBtn) {
    filterBtn.onclick = () => {
      procFilterMine = !procFilterMine;
      filterBtn.classList.toggle('active', procFilterMine);
      filterBtn.classList.toggle('ghost', !procFilterMine);
      if (lastProcData) renderProcTable(lastProcData);
      loadProcs();
    };
  }

  ['procSortCpu', 'procSortMem', 'procSortGpu'].forEach((id) => {
    const btn = $(id);
    if (!btn) return;
    btn.onclick = () => {
      ['procSortCpu', 'procSortMem', 'procSortGpu'].forEach((bId) => {
        const b = $(bId);
        if (b) {
          b.classList.remove('active');
          b.classList.add('ghost');
        }
      });
      btn.classList.add('active');
      btn.classList.remove('ghost');
      procSortMode = btn.dataset.sort;
      if (lastProcData) renderProcTable(lastProcData);
      loadProcs();
    };
  });

  const refreshBtn = $('procRefresh');
  if (refreshBtn) refreshBtn.onclick = loadProcs;
}

