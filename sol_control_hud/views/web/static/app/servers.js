// Linux Servers card (collectors/linux_servers.py)
'use strict';

let _srvLastOutput = { server: '', label: '', text: '', ok: true };
let _srvLastPayload = null;
const _srvOpenLogins = new Set();
const _srvRevealed = new Set();
const _srvLoginValues = new Map();

function _srvAction(body, btn) {
  if (btn) btn.disabled = true;
  post('/api/action', body).then((r) => {
    if (btn) btn.disabled = false;
    if (!r) return;
    if (r.why) toast(r.why);
    if (r.output != null && r.output !== '') {
      _srvLastOutput = {
        server: body.server || '',
        label: btn?.textContent?.trim() || body.cmd || body.action,
        text: String(r.output),
        ok: Boolean(r.ok),
      };
      _renderSrvOutput();
    }
  }).catch(() => {
    if (btn) btn.disabled = false;
  });
}

function _renderSrvOutput() {
  const box = $('srvOutBox');
  const title = $('srvOutTitle');
  const pre = $('srvOutPre');
  if (!box || !pre) return;
  if (!_srvLastOutput.text) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  if (title) title.textContent = `${_srvLastOutput.server} · ${_srvLastOutput.label}`;
  pre.textContent = _srvLastOutput.text;
  pre.className = _srvLastOutput.ok ? 'srv-pre' : 'srv-pre err';
}

function _srvContainerHtml(srv, c) {
  const up = c.state === 'running';
  const dot = up ? 'var(--green)' : 'var(--dim)';
  const actBtn = up
    ? `<button class="mini danger ghost" data-srv-act="server_container" data-srv="${esc(srv.id)}" data-c="${esc(c.name)}" data-op="stop" title="Stop ${esc(c.name)}">⏹</button>`
    : `<button class="mini go" data-srv-act="server_container" data-srv="${esc(srv.id)}" data-c="${esc(c.name)}" data-op="start" title="Start ${esc(c.name)}">▶</button>`;
  const rstBtn = `<button class="mini ghost" data-srv-act="server_container" data-srv="${esc(srv.id)}" data-c="${esc(c.name)}" data-op="restart" title="Restart ${esc(c.name)}">🔄</button>`;
  const link = (srv.links || []).find((l) => l.container === c.name && l.url);
  const nameHtml = link
    ? `<a class="srv-link" href="${esc(link.url)}" target="_blank" rel="noopener" title="Open ${esc(link.label)} in browser">${esc(c.name)} ↗</a>`
    : `<span class="srv-cname">${esc(c.name)}</span>`;
  return `<div class="srv-citem"><span class="srv-dot" style="background:${dot}"></span>${nameHtml}<span class="dim small">${esc(c.status)}</span><span class="srv-cacts">${actBtn}${rstBtn}</span></div>`;
}

function _srvLoginsHtml(s) {
  const logins = s.logins || [];
  if (!logins.length || !_srvOpenLogins.has(s.id)) return '';
  const rows = logins.map((item, idx) => {
    const key = `${s.id}:${idx}`;
    const hasPw = Boolean(item.password);
    const revealed = _srvRevealed.has(key);
    _srvLoginValues.set(`${key}:u`, item.username || '');
    _srvLoginValues.set(`${key}:p`, item.password || '');
    const userHtml = item.username
      ? `<code class="srv-login-val">${esc(item.username)}</code><button class="mini ghost" data-srv-copy="${esc(key)}:u" title="Copy username">📋</button>`
      : '';
    const pwHtml = hasPw
      ? `<code class="srv-login-val">${revealed ? esc(item.password) : '••••••••'}</code>`
        + `<button class="mini ghost" data-srv-reveal="${esc(key)}" title="${revealed ? 'Hide' : 'Reveal'} password">${revealed ? '🙈' : '👁'}</button>`
        + `<button class="mini ghost" data-srv-copy="${esc(key)}:p" title="Copy password">📋</button>`
      : '<span class="dim small">no password</span>';
    return `<div class="srv-login-row">`
      + `<span class="srv-login-lbl">${esc(item.label || 'Login')}</span>`
      + `<span class="srv-login-fields">${userHtml}${pwHtml}</span>`
      + `</div>`;
  }).join('');
  return `<div class="srv-logins">${rows}</div>`;
}

function renderLinuxServers(p) {
  if (p) _srvLastPayload = p;
  if (typeof cardShown === 'function' && !cardShown('c-servers')) return;
  const data = (_srvLastPayload && _srvLastPayload.linux_servers) || {};
  const servers = data.servers || [];
  _srvLoginValues.clear();
  const pill = $('srvPill');
  const list = $('srvList');
  if (!pill || !list) return;

  const total = servers.length;
  const up = data.online_count || 0;
  pill.textContent = total ? `${up}/${total} UP` : 'none';
  pill.className = `pill ${total && up === total ? 'ok' : up > 0 ? 'warn' : 'dim'}`;

  if (!servers.length) {
    setHTML(list, '<div class="empty">No servers configured in data/linux-servers.json</div>');
    return;
  }

  const html = servers.map((s) => {
    const stateCls = s.online ? 'ok' : s.locked ? 'warn' : 'dim';
    const stateLbl = s.online ? 'ONLINE' : s.locked ? 'LOCKED' : 'OFFLINE';
    const meta = [];
    if (s.ip) meta.push(s.ip);
    if (s.online && s.mem_used_gb != null && s.mem_total_gb != null) meta.push(`${s.mem_used_gb}/${s.mem_total_gb}G RAM`);
    if (s.online && s.load1 != null) meta.push(`load ${s.load1}`);
    if (s.online && s.uptime) meta.push(`up ${s.uptime}`);

    const hostBtns = [];
    if (!s.online && s.can_wake) {
      hostBtns.push(`<button class="mini go" data-srv-act="server_wake" data-srv="${esc(s.id)}">${s.locked ? '🔓 Unlock' : '☀ Wake'}</button>`);
    }
    if (s.online && s.ssh_target) {
      hostBtns.push(`<button class="mini ghost" data-srv-act="server_ssh" data-srv="${esc(s.id)}" title="Open SSH terminal">⌘ SSH</button>`);
    }
    if (s.online && s.can_moonlight) {
      hostBtns.push(`<button class="mini go" data-srv-act="server_moonlight" data-srv="${esc(s.id)}" title="Connect desktop via Moonlight">🖥 Moonlight</button>`);
    }
    if (s.online && s.can_sleep) {
      hostBtns.push(`<button class="mini danger ghost" data-srv-act="server_sleep" data-srv="${esc(s.id)}" title="Suspend server">💤</button>`);
    }
    if (s.online && s.ssh_target) {
      hostBtns.push(`<button class="mini ghost" data-srv-act="server_reboot" data-srv="${esc(s.id)}" data-confirm="Reboot ${esc(s.name)}?" title="Reboot">🔄</button>`);
      hostBtns.push(`<button class="mini danger ghost" data-srv-act="server_poweroff" data-srv="${esc(s.id)}" data-confirm="Power off ${esc(s.name)}?" title="Power off">⏻</button>`);
    }
    if ((s.logins || []).length) {
      const open = _srvOpenLogins.has(s.id);
      hostBtns.push(`<button class="mini ${open ? 'go' : 'ghost'}" data-srv-logins="${esc(s.id)}" title="Admin logins &amp; passwords">🔑</button>`);
    }

    const containers = s.containers || [];
    const cNames = new Set(containers.map((c) => c.name));
    const standaloneLinks = (s.links || []).filter((l) => l.url && (!l.container || !cNames.has(l.container)));
    const linksHtml = standaloneLinks.map((l) =>
      `<a class="mini ghost srv-weblink" href="${esc(l.url)}" target="_blank" rel="noopener">↗ ${esc(l.label)}</a>`
    ).join('');

    const containersHtml = containers.length
      ? `<div class="srv-clist">${containers.map((c) => _srvContainerHtml(s, c)).join('')}</div>`
      : (s.online && s.ssh_target ? '<div class="dim small" style="margin-top:4px">No Docker containers</div>' : '');

    const cmdsHtml = (s.commands || []).length
      ? `<div class="srv-cmds">${(s.commands || []).map((cmd) =>
          `<button class="mini ghost" data-srv-act="server_cmd" data-srv="${esc(s.id)}" data-cmd="${esc(cmd.id)}">${esc(cmd.label)}</button>`
        ).join('')}</div>`
      : '';

    const titleInner = `<b>${esc(s.name)}</b> <span class="pill ${stateCls}">${stateLbl}</span> <span class="dim small">${esc(s.role)}</span>`;
    const titleHtml = s.can_moonlight
      ? `<button type="button" class="srv-title-btn" data-srv-act="server_moonlight" data-srv="${esc(s.id)}" title="Open Moonlight (${esc(s.name)})">${titleInner}</button>`
      : titleInner;

    return `<div class="srv-item">`
      + `<div class="srv-head">`
      + `<div>${titleHtml}<div class="dim small">${esc(meta.join(' · '))}</div></div>`
      + `<div class="srv-hacts">${linksHtml}${hostBtns.join('')}</div>`
      + `</div>`
      + containersHtml
      + cmdsHtml
      + _srvLoginsHtml(s)
      + `</div>`;
  }).join('');

  setHTML(list, html);
  _renderSrvOutput();
}

if (typeof document !== 'undefined') {
  document.addEventListener('click', (e) => {
    const loginBtn = e.target.closest('[data-srv-logins]');
    if (loginBtn) {
      const sid = loginBtn.getAttribute('data-srv-logins') || '';
      if (_srvOpenLogins.has(sid)) _srvOpenLogins.delete(sid);
      else _srvOpenLogins.add(sid);
      renderLinuxServers();
      return;
    }
    const revealBtn = e.target.closest('[data-srv-reveal]');
    if (revealBtn) {
      const key = revealBtn.getAttribute('data-srv-reveal') || '';
      if (_srvRevealed.has(key)) _srvRevealed.delete(key);
      else _srvRevealed.add(key);
      renderLinuxServers();
      return;
    }
    const copyBtn = e.target.closest('[data-srv-copy]');
    if (copyBtn) {
      const key = copyBtn.getAttribute('data-srv-copy') || '';
      const val = _srvLoginValues.get(key) || '';
      if (val && navigator.clipboard) {
        navigator.clipboard.writeText(val).then(() => toast('Copied to clipboard')).catch(() => {});
      }
      return;
    }
    const btn = e.target.closest('[data-srv-act]');
    if (!btn) return;
    const msg = btn.getAttribute('data-confirm');
    if (msg && !confirm(msg)) return;
    const action = btn.getAttribute('data-srv-act');
    const server = btn.getAttribute('data-srv') || '';
    const body = { action, server };
    if (action === 'server_container') {
      body.container = btn.getAttribute('data-c') || '';
      body.op = btn.getAttribute('data-op') || '';
    } else if (action === 'server_cmd') {
      body.cmd = btn.getAttribute('data-cmd') || '';
    }
    _srvAction(body, btn);
  });
  const closeOut = $('srvOutClear');
  if (closeOut) {
    closeOut.addEventListener('click', () => {
      _srvLastOutput = { server: '', label: '', text: '', ok: true };
      _renderSrvOutput();
    });
  }
}
