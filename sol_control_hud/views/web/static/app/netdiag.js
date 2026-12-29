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

function _ndFmtMsPlain(v) {
  if (v == null) return '–';
  if (v === -1) return 'DROP';
  if (v === -2) return 'REFUSED';
  if (v === -99) return 'skip';
  return `${v}ms`;
}

function _ndOptions() {
  const sel = $('ndInterval');
  const skip = $('ndSkipPihole');
  return {
    interval_ms: sel ? Number(sel.value) || 1000 : 1000,
    skip_pihole: skip ? Boolean(skip.checked) : false,
  };
}

function _ndSparkline(history) {
  if (!Array.isArray(history) || history.length < 2) return '';
  const w = 260, h = 42, pad = 3;
  const maxMs = Math.max(
    40,
    ...history.flatMap((r) => [r.router_ms, r.pihole_ms, r.cf_ms, r.google_ms].filter((v) => v != null && v >= 0))
  );
  const xAt = (i) => pad + (i / Math.max(1, history.length - 1)) * (w - pad * 2);
  const yAt = (v) => pad + (1 - Math.min(v, maxMs) / maxMs) * (h - pad * 2);
  const poly = (key, color) => {
    const segs = [];
    let cur = [];
    history.forEach((r, i) => {
      const v = r[key];
      if (v != null && v >= 0) {
        cur.push(`${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`);
      } else {
        if (cur.length > 1) segs.push(cur);
        cur = [];
      }
    });
    if (cur.length > 1) segs.push(cur);
    return segs.map((pts) => `<polyline fill="none" stroke="${color}" stroke-width="1.5" stroke-linejoin="round" points="${pts.join(' ')}" />`).join('');
  };
  const drops = history.map((r, i) => {
    const isDrop = r.router_ms === -1 || r.pihole_ms === -1 || r.cf_ms === -1 || r.google_ms === -1;
    return isDrop ? `<line x1="${xAt(i).toFixed(1)}" y1="1" x2="${xAt(i).toFixed(1)}" y2="${h - 1}" stroke="var(--red)" stroke-width="1.5" stroke-opacity=".75" />` : '';
  }).join('');
  return `
    <div class="nd-spark-wrap">
      <svg class="nd-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="Recent latency sparkline">
        ${drops}
        ${poly('cf_ms', 'var(--cyan)')}
        ${poly('pihole_ms', 'var(--amber)')}
        ${poly('router_ms', 'var(--green)')}
      </svg>
      <div class="nd-legend dim small">
        <span><i style="background:var(--green)"></i>GW</span>
        <span><i style="background:var(--amber)"></i>PH</span>
        <span><i style="background:var(--cyan)"></i>1.1.1.1</span>
        <span><i style="background:var(--red)"></i>drop</span>
        <span class="nd-max">scale 0–${Math.round(maxMs)} ms (${history.length} pts)</span>
      </div>
    </div>
  `;
}

function _ndFmtAge(ageS, running) {
  if (ageS == null) return '';
  const txt = ageS < 60 ? `${ageS.toFixed(ageS < 10 ? 1 : 0)}s ago` : `${Math.round(ageS / 60)}m ago`;
  if (!running) return `<span class="nd-fresh dim">${txt}</span>`;
  const cls = ageS > 15 ? 'bad' : ageS > 5 ? 'warn' : 'ok';
  return `<span class="nd-fresh ${cls}">wrote ${txt}</span>`;
}

function _ndClockBadge(clk) {
  if (!clk) return '';
  if (!clk.ok) {
    return `<span class="nd-clock bad" title="${esc(clk.error || 'clock check failed')}">clock err</span>`;
  }
  const off = Number(clk.offset_s || 0);
  const sign = off >= 0 ? '+' : '';
  const cls = clk.tone === 'bad' ? 'bad' : clk.tone === 'warn' ? 'warn' : 'ok';
  return `<span class="nd-clock ${cls}" title="Remote - SOL offset (RTT ${esc(String(clk.rtt_ms ?? 0))} ms, checked ${esc(clk.checked_at || '')})">clock Δ ${sign}${off.toFixed(2)}s</span>`;
}

function _ndBuildSummary(d) {
  const v = d.verdict || {};
  const rc = d.root_cause || {};
  const rem = d.remote || {};
  const fl = d.flight || {};
  const latest = rc.latest || {};
  const causes = Object.entries(rc.causes || {}).slice(0, 6).map(([k, n]) => `${k}=${n}`).join(', ') || 'none';
  const bm = (rc.bookmarks || []).slice(-1)[0];
  const lastAnom = (rc.anomalies || []).slice(-1)[0];
  const lines = [
    `Network Diagnostics Summary`,
    `Verdict: ${v.label || '–'} — ${v.detail || ''}`,
  ];
  if (d.clock_skew && d.clock_skew.ok) {
    const off = Number(d.clock_skew.offset_s || 0);
    lines.push(`Clock offset (remote - SOL): ${off >= 0 ? '+' : ''}${off.toFixed(2)}s (RTT ${d.clock_skew.rtt_ms ?? 0} ms)`);
  }
  if (latest.ts) {
    const rx = latest.rx_mbps ?? 0;
    const tx = latest.tx_mbps ?? 0;
    lines.push(`Latest (${latest.ts}): GW=${_ndFmtMsPlain(latest.router_ms)} PH=${_ndFmtMsPlain(latest.pihole_ms)} DNS=${_ndFmtMsPlain(latest.dns_ms)} CF=${_ndFmtMsPlain(latest.cf_ms)} G=${_ndFmtMsPlain(latest.google_ms)} Rx/Tx=${rx}/${tx}Mbps [${latest.cause || 'OK'}]`);
  }
  if (rem.latest) {
    const rl = rem.latest;
    lines.push(`Remote latest (${rl.ts}): gw=${rl.gw} 8.8.8.8=${rl.wan} rx_dropped=${rl.rx_dropped ?? '–'} (delta +${rem.rx_dropped_delta || 0})`);
  }
  lines.push(`Top causes: ${causes}`);
  if (bm) lines.push(`Last bookmark (${bm.ts}): ${bm.snapshot || 'no snapshot'}`);
  if (lastAnom) lines.push(`Last anomaly (${lastAnom.ts}): ${lastAnom.cause}`);
  if (rc.path) lines.push(`SOL CSV: ${rc.path}`);
  if (fl.path) lines.push(`Flight log: ${fl.path}`);
  if (rem.path) lines.push(`Remote mirror: ${rem.path}`);
  if (d.has_ssh && d.remote_log) lines.push(`Remote host log: ${d.remote_log}`);
  return lines.join('\n');
}

function _ndRestoreBtn(btn) {
  if (!btn) return;
  if (btn.id === 'ndMarkBtn') {
    const runningRc = Boolean(_ndLastPayload && _ndLastPayload.net_diag && _ndLastPayload.net_diag.running && _ndLastPayload.net_diag.running.root_cause);
    btn.disabled = !runningRc;
    return;
  }
  btn.disabled = false;
}

function _ndAction(action, extra = {}, btn = null) {
  if (btn) btn.disabled = true;
  post('/api/action', { action, ...extra }).then((r) => {
    _ndRestoreBtn(btn);
    if (!r) return;
    if (r.why) toast(r.why);
    if (r.markdown && typeof openReader === 'function') {
      openReader(r.title || 'Network Report', r.markdown);
    }
  }).catch(() => {
    _ndRestoreBtn(btn);
  });
}

function renderNetDiag(p) {
  if (p) _ndLastPayload = p;
  if (typeof cardShown === 'function' && !cardShown('c-netdiag')) return;
  const d = (_ndLastPayload && _ndLastPayload.net_diag) || {};
  const pill = $('ndPill');
  const body = $('ndBody');
  if (!pill || !body) return;

  const card = $('c-netdiag');
  const hacts = card ? card.querySelector('.nd-hacts') : null;
  const startAllBtn = $('ndStartAllBtn');
  const stopAllBtn = $('ndStopAllBtn');
  const markBtn = $('ndMarkBtn');
  const quickBar = card ? card.querySelector('.nd-quick') : null;

  if (!d.configured) {
    pill.textContent = 'SETUP';
    pill.className = 'pill dim';
    if (hacts) hacts.hidden = true;
    if (startAllBtn) startAllBtn.hidden = true;
    if (stopAllBtn) stopAllBtn.hidden = true;
    if (markBtn) markBtn.disabled = true;
    if (quickBar) quickBar.hidden = true;
    setHTML(body, '<div class="empty">Add <code>data/net-diag.json</code> to enable headless diagnostics.</div>');
    return;
  }

  if (hacts) hacts.hidden = false;
  if (quickBar) {
    quickBar.hidden = false;
    quickBar.querySelectorAll('[data-nd-term], [data-nd-ssh]').forEach((el) => {
      el.hidden = !d.has_ssh;
    });
  }

  const run = d.running || {};
  const meta = d.meta || {};
  const errs = d.errors || {};
  const activeCount = [run.root_cause, run.flight, run.remote].filter(Boolean).length;
  const totalWatchers = d.has_ssh ? 3 : 2;
  pill.textContent = activeCount ? `REC ${activeCount}/${totalWatchers}` : 'IDLE';
  pill.className = `pill ${activeCount === totalWatchers ? 'ok' : activeCount > 0 ? 'cyan' : 'dim'}`;

  const intervalSel = $('ndInterval');
  const skipChk = $('ndSkipPihole');
  if (intervalSel) {
    intervalSel.disabled = Boolean(run.root_cause);
    intervalSel.title = run.root_cause
      ? 'Stop the Root-Cause recorder to change capture rate'
      : 'Root-cause capture rate';
  }
  if (skipChk) {
    skipChk.disabled = Boolean(run.root_cause);
    skipChk.title = run.root_cause
      ? 'Stop the Root-Cause recorder to change Pi-hole probing'
      : 'Skip probing Pi-hole';
  }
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
  const rcFresh = _ndFmtAge(rc.age_s, Boolean(run.root_cause));
  const rcMeta = run.root_cause && meta.root_cause
    ? `running since ${esc(meta.root_cause.started_at || '')} · ${meta.root_cause.interval_ms || 1000} ms${rcMark} ${rcFresh}`
    : errs.root_cause ? `<span style="color:var(--red)">${esc(errs.root_cause)}</span>`
    : (rc.samples ? `last: ${rc.samples} samples${rcMark} ${rcFresh}` : 'stopped');
  const flFresh = _ndFmtAge(fl.age_s, Boolean(run.flight));
  const flMeta = run.flight && meta.flight
    ? `running since ${esc(meta.flight.started_at || '')} · ${(fl.events || []).length} events ${flFresh}`
    : errs.flight ? `<span style="color:var(--red)">${esc(errs.flight)}</span>`
    : ((fl.events || []).length ? `last: ${(fl.events || []).length} events ${flFresh}` : 'stopped');
  const remFresh = _ndFmtAge(rem.age_s, Boolean(run.remote));
  const remRxDelta = Number(rem.rx_dropped_delta || 0);
  const remRxTxt = rem.rx_dropped_last != null
    ? ` · rx_drop <span style="color:${remRxDelta > 0 ? 'var(--red)' : 'inherit'}">+${remRxDelta}</span>`
    : '';
  const remLiveTxt = rem.latest
    ? ` · gw=${esc(rem.latest.gw)} wan=${esc(rem.latest.wan)}${remRxTxt}`
    : '';
  const remMeta = run.remote && meta.remote
    ? `running since ${esc(meta.remote.started_at || '')} · ${rem.samples || 0} ticks · ${rem.count || 0} drops${remLiveTxt} ${remFresh}`
    : errs.remote ? `<span style="color:var(--red)">${esc(errs.remote)}</span>`
    : (rem.file ? `last: ${rem.samples || 0} ticks · ${rem.count || 0} drops${remRxTxt} ${remFresh}` : (d.has_ssh ? 'stopped' : 'no ssh_target'));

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
      <div class="nd-metric"><span>Rx / Tx</span><b>${esc(String(latest.rx_mbps ?? 0))} / ${esc(String(latest.tx_mbps ?? 0))} <span class="dim small">Mbps</span></b></div>
      <div class="nd-cause ${(() => { const c = String(latest.cause || 'OK'); return c === 'OK' ? 'ok' : /DROP|LOSS|TIMEOUT|REFUSED|DNS_STALL/.test(c) ? 'bad' : 'warn'; })()}">${esc(String(latest.cause || 'OK'))}</div>
    </div>
    ${_ndSparkline(rc.history || [])}
  ` : '<div class="dim small nd-live-empty">No root-cause CSV samples yet. Start a recorder above.</div>';

  const lastBm = (rc.bookmarks || []).slice(-1)[0];
  const snapHtml = lastBm ? `
    <div class="nd-snap">
      <span class="nd-snap-lbl">★ Last bookmark <b>${esc(lastBm.ts || '')}</b></span>
      <code class="nd-snap-val">${esc(lastBm.snapshot || 'no socket snapshot')}</code>
    </div>
  ` : '';

  const causeEntries = Object.entries(rc.causes || {}).slice(0, 6);
  const causesHtml = causeEntries.length
    ? `<div class="nd-causes">${causeEntries.map(([k, n]) => `<span class="nd-chip">${esc(k)} <b>${n}</b></span>`).join('')}</div>`
    : '';

  const anomalies = [];
  for (const a of (rc.anomalies || []).slice(-5)) {
    const cause = String(a.cause || '');
    anomalies.push({ ts: a.ts, src: 'RC', cls: /DROP|LOSS|TIMEOUT|REFUSED|DNS_STALL/.test(cause) ? 'bad' : cause.includes('USER_MARK') ? 'mark' : 'warn', text: cause });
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

  const clockBadge = _ndClockBadge(d.clock_skew);
  const pathsHtml = (rc.path || rem.path || d.remote_log) ? `
    <div class="nd-paths dim small">
      ${rc.path ? `<div title="${esc(rc.path)}"><span>SOL:</span> <code>${esc(rc.path)}</code></div>` : ''}
      ${rem.path ? `<div title="${esc(rem.path)}"><span>Mirror:</span> <code>${esc(rem.path)}</code></div>` : ''}
      ${d.has_ssh && d.remote_log ? `<div title="${esc(d.remote_log)}"><span>${esc(d.remote_label || 'Remote')}:</span> <code>${esc(d.remote_log)}</code></div>` : ''}
    </div>
  ` : '';

  setHTML(body, `
    <div class="nd-verdict ${vCls}">
      <div class="nd-verdict-top">
        <div class="nd-verdict-lbl"><b>${esc(v.label)}</b> ${clockBadge}</div>
        <button class="mini ghost" data-nd-copy="1" title="Copy verdict, clock offset, latest stats, causes, snapshot, and paths">📋 Copy summary</button>
      </div>
      <span class="small">${esc(v.detail)}</span>
    </div>
    ${watchersHtml}
    ${liveHtml}
    ${snapHtml}
    ${causesHtml}
    <div class="nd-sub">Recent anomalies</div>
    ${evHtml}
    <div class="nd-sub">Logs &amp; Markdown reports <button class="mini ghost" data-nd-act="netdiag_open_logs" title="Open logs folder in Explorer" style="margin-left:auto">Folder ↗</button></div>
    ${pathsHtml}
    ${filesHtml}
  `);
}

if (typeof document !== 'undefined') {
  document.addEventListener('click', (e) => {
    const copyBtn = e.target.closest('[data-nd-copy]');
    if (copyBtn) {
      const text = _ndBuildSummary((_ndLastPayload && _ndLastPayload.net_diag) || {});
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => toast('copied network summary')).catch(() => toast('clipboard copy failed'));
      } else {
        toast('clipboard unavailable');
      }
      return;
    }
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
}
