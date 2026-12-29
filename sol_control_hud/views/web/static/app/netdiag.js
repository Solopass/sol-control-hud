// Network Diagnostics card (collectors/net_diag.py)
'use strict';

let _ndLastPayload = null;

function _ndFmtMs(v) {
  if (v == null) return '–';
  if (v === -1) return '<span style="color:var(--red)">DROP</span>';
  if (v === -2) return '<span style="color:var(--red)">REFUSED</span>';
  if (v === -99) return '<span class="dim">skip</span>';
  const c = v > 40 ? 'var(--amber)' : 'var(--green)';
  return `<span style="color:${c}">${esc(String(v))} ms</span>`;
}

function _ndOptions() {
  const sel = $('ndInterval');
  const skip = $('ndSkipPihole');
  return {
    interval_ms: sel ? Number(sel.value) || 1000 : 1000,
    skip_pihole: skip ? Boolean(skip.checked) : false,
  };
}

function _ndAction(action, extra = {}, btn = null) {
  if (btn) btn.disabled = true;
  post('/api/action', { action, ...extra }).then((r) => {
    if (btn) btn.disabled = false;
    if (!r) return;
    if (r.why) toast(r.why);
    if (r.markdown && typeof openReader === 'function') {
      openReader(r.title || 'Network Report', r.markdown);
    }
  }).catch(() => {
    if (btn) btn.disabled = false;
  });
}

function renderNetDiag(p) {
  if (p) _ndLastPayload = p;
  if (typeof cardShown === 'function' && !cardShown('c-netdiag')) return;
  const d = (_ndLastPayload && _ndLastPayload.net_diag) || {};
  const pill = $('ndPill');
  const body = $('ndBody');
  if (!pill || !body) return;

  if (!d.configured) {
    pill.textContent = 'SETUP';
    pill.className = 'pill dim';
    setHTML(body, '<div class="empty">Add <code>data/net-diag.json</code> to enable headless diagnostics.</div>');
    return;
  }

  const run = d.running || {};
  const meta = d.meta || {};
  const errs = d.errors || {};
  const activeCount = [run.root_cause, run.flight, run.remote].filter(Boolean).length;
  const totalWatchers = d.has_ssh ? 3 : 2;
  pill.textContent = activeCount ? `REC ${activeCount}/${totalWatchers}` : 'IDLE';
  pill.className = `pill ${activeCount === totalWatchers ? 'ok' : activeCount > 0 ? 'cyan' : 'dim'}`;

  const startAllBtn = $('ndStartAllBtn');
  const stopAllBtn = $('ndStopAllBtn');
  const markBtn = $('ndMarkBtn');
  if (startAllBtn) startAllBtn.hidden = activeCount === totalWatchers;
  if (stopAllBtn) stopAllBtn.hidden = activeCount === 0;
  if (markBtn) {
    markBtn.disabled = !run.root_cause;
    markBtn.title = run.root_cause
      ? 'Drop a USER_MARK bookmark and snapshot active TCP/UDP sockets'
      : 'Start the Root-Cause recorder first to drop bookmarks';
  }

  const v = d.verdict || { tone: 'dim', label: 'No drops recorded', detail: '' };
  const vCls = v.tone === 'bad' ? 'bad' : v.tone === 'warn' ? 'warn' : v.tone === 'ok' ? 'ok' : 'dim';
  const rc = d.root_cause || {};
  const fl = d.flight || {};
  const rem = d.remote || {};
  const latest = rc.latest || null;

  const dot = (on, err) => `<span class="nd-dot" style="background:${on ? 'var(--cyan)' : err ? 'var(--red)' : 'var(--dim)'}"></span>`;
  const rcMark = d.last_mark_at ? ` · mark ${esc(d.last_mark_at)}` : '';
  const rcMeta = run.root_cause && meta.root_cause
    ? `running since ${esc(meta.root_cause.started_at || '')} · ${meta.root_cause.interval_ms || 1000} ms${rcMark}`
    : errs.root_cause ? `<span style="color:var(--red)">${esc(errs.root_cause)}</span>`
    : (rc.samples ? `last: ${rc.samples} samples${rcMark}` : 'stopped');
  const flMeta = run.flight && meta.flight
    ? `running since ${esc(meta.flight.started_at || '')} · ${(fl.events || []).length} events`
    : errs.flight ? `<span style="color:var(--red)">${esc(errs.flight)}</span>`
    : ((fl.events || []).length ? `last: ${(fl.events || []).length} events` : 'stopped');
  const remMeta = run.remote && meta.remote
    ? `running since ${esc(meta.remote.started_at || '')} · ${rem.count || 0} drops`
    : errs.remote ? `<span style="color:var(--red)">${esc(errs.remote)}</span>`
    : (rem.file ? `last: ${rem.count || 0} drops` : (d.has_ssh ? 'stopped' : 'no ssh_target'));

  const watchersHtml = `
    <div class="nd-watchers">
      <div class="nd-wrow">
        ${dot(run.root_cause, errs.root_cause)}
        <div class="nd-winfo"><b>Root-Cause Recorder</b><span class="dim small">${rcMeta}</span></div>
        <div class="nd-wacts">
          ${run.root_cause
            ? '<button class="mini danger" data-nd-act="netdiag_stop_rc">■ Stop</button>'
            : '<button class="mini go" data-nd-act="netdiag_start_rc">▶ Start</button>'}
        </div>
      </div>
      <div class="nd-wrow">
        ${dot(run.flight, errs.flight)}
        <div class="nd-winfo"><b>Flight Recorder</b><span class="dim small">${flMeta}</span></div>
        <div class="nd-wacts">
          ${run.flight
            ? '<button class="mini danger" data-nd-act="netdiag_stop_flight">■ Stop</button>'
            : '<button class="mini go" data-nd-act="netdiag_start_flight">▶ Start</button>'}
        </div>
      </div>
      ${d.has_ssh ? `
      <div class="nd-wrow">
        ${dot(run.remote, errs.remote)}
        <div class="nd-winfo"><b>Remote WAN (${esc(d.remote_label || 'SSH')})</b><span class="dim small">${remMeta}</span></div>
        <div class="nd-wacts">
          ${run.remote
            ? '<button class="mini danger" data-nd-act="netdiag_stop_remote">■ Stop</button>'
            : '<button class="mini go" data-nd-act="netdiag_start_remote">▶ Start</button>'}
        </div>
      </div>` : ''}
    </div>
  `;

  const liveHtml = latest ? `
    <div class="nd-live">
      <div class="nd-metric"><span>GW</span><b>${_ndFmtMs(latest.router_ms)}</b></div>
      <div class="nd-metric"><span>Pi-hole</span><b>${_ndFmtMs(latest.pihole_ms)}</b></div>
      <div class="nd-metric"><span>DNS</span><b>${_ndFmtMs(latest.dns_ms)}</b></div>
      <div class="nd-metric"><span>1.1.1.1</span><b>${_ndFmtMs(latest.cf_ms)}</b></div>
      <div class="nd-metric"><span>8.8.8.8</span><b>${_ndFmtMs(latest.google_ms)}</b></div>
      <div class="nd-metric"><span>Rx / Tx</span><b>${latest.rx_mbps ?? 0} / ${latest.tx_mbps ?? 0} <span class="dim small">Mbps</span></b></div>
      <div class="nd-cause ${latest.cause === 'OK' ? 'ok' : latest.cause.includes('DROP') || latest.cause.includes('LOSS') || latest.cause.includes('TIMEOUT') ? 'bad' : 'warn'}">${esc(latest.cause)}</div>
    </div>
  ` : '<div class="dim small nd-live-empty">No root-cause CSV samples yet. Start a recorder above.</div>';

  const causeEntries = Object.entries(rc.causes || {}).slice(0, 6);
  const causesHtml = causeEntries.length
    ? `<div class="nd-causes">${causeEntries.map(([k, n]) => `<span class="nd-chip">${esc(k)} <b>${n}</b></span>`).join('')}</div>`
    : '';

  const anomalies = [];
  for (const a of (rc.anomalies || []).slice(-5)) {
    anomalies.push({ ts: a.ts, src: 'RC', cls: /DROP|LOSS|TIMEOUT|REFUSED/.test(a.cause) ? 'bad' : a.cause.includes('USER_MARK') ? 'mark' : 'warn', text: a.cause });
  }
  for (const e of (fl.events || []).slice(-4)) {
    anomalies.push({ ts: e.ts, src: 'FL', cls: e.kind === 'EVENT' ? 'mark' : 'warn', text: `${e.kind}: ${e.detail}` });
  }
  for (const r of (rem.events || []).slice(-3)) {
    anomalies.push({ ts: r.ts, src: 'REM', cls: 'bad', text: r.detail });
  }
  anomalies.sort((a, b) => String(a.ts || '').localeCompare(String(b.ts || '')));
  const evHtml = anomalies.length
    ? `<div class="nd-events">${anomalies.slice(-8).reverse().map((ev) =>
        `<div class="nd-ev ${ev.cls}"><span class="dim">${esc(ev.ts)}</span><span class="nd-src">${ev.src}</span><span class="nd-etxt">${esc(ev.text)}</span></div>`
      ).join('')}</div>`
    : '<div class="dim small" style="margin-top:6px">No recent anomalies.</div>';

  const files = d.files || [];
  const filesHtml = files.length
    ? `<div class="nd-files">${files.slice(0, 6).map((f) => {
        const lbl = f.kind === 'report' ? 'View MD' : 'Open MD';
        return `<div class="nd-file">
          <span class="nd-fname" title="${esc(f.mtime)} · ${f.size_kb} KB">${esc(f.name)}</span>
          <span class="dim small">${f.size_kb} KB</span>
          <button class="mini ghost" data-nd-md="${esc(f.name)}" title="Open as Markdown report in HUD viewer">${lbl}</button>
        </div>`;
      }).join('')}</div>`
    : '<div class="dim small">No logs in folder yet.</div>';

  setHTML(body, `
    <div class="nd-verdict ${vCls}">
      <b>${esc(v.label)}</b>
      <span class="small">${esc(v.detail)}</span>
    </div>
    ${watchersHtml}
    ${liveHtml}
    ${causesHtml}
    <div class="nd-sub">Recent anomalies</div>
    ${evHtml}
    <div class="nd-sub">Logs &amp; Markdown reports <button class="mini ghost" data-nd-act="netdiag_open_logs" title="Open logs folder in Explorer" style="margin-left:auto">Folder ↗</button></div>
    ${filesHtml}
  `);
}

document.addEventListener('click', (e) => {
  const actBtn = e.target.closest('[data-nd-act]');
  if (actBtn) {
    const action = actBtn.dataset.ndAct;
    const opts = action === 'netdiag_start_all' || action === 'netdiag_start_rc' ? _ndOptions() : {};
    _ndAction(action, opts, actBtn);
    return;
  }
  const termBtn = e.target.closest('[data-nd-term]');
  if (termBtn) {
    _ndAction('netdiag_terminal', { mode: termBtn.dataset.ndTerm }, termBtn);
    return;
  }
  const mdBtn = e.target.closest('[data-nd-md]');
  if (mdBtn) {
    _ndAction('netdiag_open_md', { file: mdBtn.dataset.ndMd || '' }, mdBtn);
  }
});
