// Tor Link · Pop!_OS card: drag/drop .torrent or .magnet/.txt, or paste magnet link
'use strict';

let _torlinkPoposOnline = null;
let _torlinkTimer = null;
let _torlinkSimTimer = null;
const _torlinkTrack = new Map(); // id -> { item, baseBytes, baseAt, rateBps }

function _torlinkFmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(2)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${Math.round(n)} B`;
}

function _torlinkFmtSpeed(bps) {
  const n = Number(bps) || 0;
  if (n <= 0) return '';
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)} MB/s`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KB/s`;
  return `${Math.round(n)} B/s`;
}

function _torlinkSyncTrack(data) {
  const list = data?.downloads || [];
  const now = Date.now();
  const seen = new Set();

  for (const d of list) {
    const id = d.id || d.name;
    seen.add(id);
    const prev = _torlinkTrack.get(id);
    const curBytes = Number(d.downloadedBytes) || 0;
    const reportedSpeed = Number(d.speed) || 0;
    const serverAvg = d.avgSpeed1m != null ? Number(d.avgSpeed1m) : null;
    let rateBps = serverAvg != null && Number.isFinite(serverAvg) ? serverAvg : reportedSpeed;

    if (serverAvg == null && prev && prev.baseAt && now > prev.baseAt + 5000) {
      const dt = (now - prev.baseAt) / 1000;
      const measured = Math.max(0, (curBytes - prev.baseBytes) / dt);
      if (d.status === 'downloading') {
        rateBps = measured > 0 && reportedSpeed > 0
          ? measured * 0.8 + reportedSpeed * 0.2
          : (measured || reportedSpeed);
      } else {
        rateBps = 0;
      }
    } else if (d.status !== 'downloading') {
      rateBps = 0;
    }

    _torlinkTrack.set(id, { item: d, baseBytes: curBytes, baseAt: now, rateBps });
  }

  for (const id of _torlinkTrack.keys()) {
    if (!seen.has(id)) _torlinkTrack.delete(id);
  }
}

function _torlinkSimValues(entry, now) {
  const d = entry.item;
  const total = Number(d.totalBytes) || 0;
  if (d.status !== 'downloading' || entry.rateBps <= 0) {
    return { bytes: entry.baseBytes, pct: Number(d.pct) || 0, speed: 0 };
  }
  const elapsed = Math.min(62, Math.max(0, (now - entry.baseAt) / 1000));
  let simBytes = entry.baseBytes + entry.rateBps * elapsed;
  if (total > 0) {
    const cap = entry.baseBytes >= total ? total : Math.min(total * 0.995, total);
    if (simBytes > cap) simBytes = cap;
  }
  const pct = total > 0 ? Math.min(100, Math.max(0, (simBytes * 100) / total)) : (Number(d.pct) || 0);
  return { bytes: simBytes, pct, speed: entry.rateBps };
}

function _torlinkRenderDownloads(data) {
  const box = $('torlinkDownloads');
  if (!box) return;
  if (data) _torlinkSyncTrack(data);
  const list = data?.downloads || Array.from(_torlinkTrack.values(), (e) => e.item);
  if (!list.length) {
    setHTML(box, data?.ok === false
      ? `<div class="dim small">${esc(data.why || 'Could not read downloads')}</div>`
      : '');
    _torlinkStopSim();
    return;
  }
  const now = Date.now();
  let anyActive = false;
  const html = list.map((d) => {
    const id = d.id || d.name;
    const entry = _torlinkTrack.get(id) || { item: d, baseBytes: Number(d.downloadedBytes) || 0, baseAt: now, rateBps: Number(d.speed) || 0 };
    if (d.status === 'downloading' && entry.rateBps > 0) anyActive = true;
    const sim = _torlinkSimValues(entry, now);
    const sizeText = d.totalBytes > 0
      ? `${_torlinkFmtBytes(sim.bytes)} / ${_torlinkFmtBytes(d.totalBytes)}`
      : _torlinkFmtBytes(sim.bytes);
    const meta = [esc(d.status || 'downloading'), sizeText];
    if (d.peers > 0) meta.push(`${d.peers} peers`);
    const avgVal = d.avgSpeed1m != null ? Number(d.avgSpeed1m) : sim.speed;
    const avgText = d.status === 'downloading'
      ? `1m avg: ${_torlinkFmtSpeed(avgVal) || '0 B/s'}`
      : esc(d.status || 'idle');
    return `<div class="torlink-dl" data-dl-id="${esc(id)}">`
      + `<div class="torlink-dl-top"><span class="torlink-dl-name" title="${esc(d.name)}">${esc(d.name)}</span>`
      + `<span class="torlink-dl-pct">${sim.pct.toFixed(1)}%</span></div>`
      + `<div class="torlink-bar"><div class="torlink-bar-fill" style="width:${sim.pct.toFixed(2)}%"></div></div>`
      + `<div class="torlink-dl-meta dim"><span class="torlink-dl-info">${meta.join(' · ')}</span><span>${avgText}</span></div>`
      + `</div>`;
  }).join('');
  setHTML(box, html);
  if (anyActive) _torlinkStartSim();
  else _torlinkStopSim();
}

function _torlinkTickSim() {
  if (document.hidden || (typeof cardShown === 'function' && !cardShown('c-torlink'))) return;
  const box = $('torlinkDownloads');
  if (!box) return;
  const now = Date.now();
  for (const row of box.querySelectorAll('.torlink-dl[data-dl-id]')) {
    const entry = _torlinkTrack.get(row.dataset.dlId);
    if (!entry || entry.item.status !== 'downloading' || entry.rateBps <= 0) continue;
    const d = entry.item;
    const sim = _torlinkSimValues(entry, now);
    const pctEl = row.querySelector('.torlink-dl-pct');
    const fillEl = row.querySelector('.torlink-bar-fill');
    const infoEl = row.querySelector('.torlink-dl-info');
    if (pctEl) pctEl.textContent = `${sim.pct.toFixed(1)}%`;
    if (fillEl) fillEl.style.width = `${sim.pct.toFixed(2)}%`;
    if (infoEl) {
      const sizeText = d.totalBytes > 0
        ? `${_torlinkFmtBytes(sim.bytes)} / ${_torlinkFmtBytes(d.totalBytes)}`
        : _torlinkFmtBytes(sim.bytes);
      const meta = [d.status || 'downloading', sizeText];
      if (d.peers > 0) meta.push(`${d.peers} peers`);
      infoEl.textContent = meta.join(' · ');
    }
  }
}

function _torlinkStartSim() {
  if (_torlinkSimTimer) return;
  _torlinkSimTimer = setInterval(_torlinkTickSim, 1000);
}

function _torlinkStopSim() {
  if (!_torlinkSimTimer) return;
  clearInterval(_torlinkSimTimer);
  _torlinkSimTimer = null;
}

function loadTorlinkDownloads(force = false) {
  const url = force ? '/api/torlink/downloads?refresh=1' : '/api/torlink/downloads';
  return fetch(url, { cache: 'no-store' })
    .then((r) => r.json())
    .then((data) => _torlinkRenderDownloads(data))
    .catch(() => {});
}

function _torlinkSetStatus(msg, ok = true) {
  const el = $('torlinkStatus');
  if (!el) return;
  el.textContent = msg || '';
  el.className = `torlink-status small ${ok ? 'dim' : 'err'}`;
}

function _torlinkSendPayload(body, label) {
  const drop = $('torlinkDrop');
  if (drop) drop.classList.add('busy');
  _torlinkSetStatus(`Sending ${label} to Pop!_OS…`, true);
  return post('/api/action', body).then((r) => {
    if (drop) drop.classList.remove('busy');
    if (!r) return;
    if (r.why) toast(r.why);
    _torlinkSetStatus(r.why || (r.ok ? 'Sent' : 'Failed'), Boolean(r.ok));
    if (r.ok) setTimeout(() => loadTorlinkDownloads(true), 3000);
  }).catch((err) => {
    if (drop) drop.classList.remove('busy');
    _torlinkSetStatus(String(err || 'Request failed'), false);
  });
}

function _torlinkHandleFile(file) {
  if (!file) return;
  const name = file.name || 'download';
  if (/\.torrent$/i.test(name)) {
    const reader = new FileReader();
    reader.onload = () => {
      const res = typeof reader.result === 'string' ? reader.result : '';
      const b64 = res.includes(',') ? res.split(',', 2)[1] : res;
      if (!b64) {
        _torlinkSetStatus('Could not read .torrent file', false);
        return;
      }
      _torlinkSendPayload({ action: 'torlink_send', filename: name, torrent_b64: b64 }, name);
    };
    reader.onerror = () => _torlinkSetStatus('Failed to read .torrent file', false);
    reader.readAsDataURL(file);
    return;
  }
  if (/\.(magnet|txt)$/i.test(name)) {
    file.text().then((txt) => {
      const line = (txt || '').trim().split(/\r?\n/)[0].trim();
      if (!line) {
        _torlinkSetStatus('File is empty', false);
        return;
      }
      _torlinkSendPayload({ action: 'torlink_send', magnet: line }, name);
    }).catch(() => _torlinkSetStatus('Failed to read magnet file', false));
    return;
  }
  _torlinkSetStatus('Drop a .torrent, .magnet, or .txt link file', false);
}

function renderTorlink(p) {
  if (typeof cardShown === 'function' && !cardShown('c-torlink')) return;
  const servers = p?.linux_servers?.servers || [];
  const popos = servers.find((s) => s.id === 'popos');
  const pill = $('torlinkPill');
  if (!pill || !popos) return;
  _torlinkPoposOnline = Boolean(popos.online);
  pill.textContent = popos.online ? 'ONLINE' : popos.locked ? 'LOCKED' : 'OFFLINE';
  pill.className = `pill ${popos.online ? 'ok' : popos.locked ? 'warn' : 'dim'}`;
}

function initTorlink() {
  const drop = $('torlinkDrop');
  const fileIn = $('torlinkFile');
  const magIn = $('torlinkMagnet');
  const sendBtn = $('torlinkSendBtn');
  const openBtn = $('torlinkOpenBtn');

  if (drop && fileIn) {
    drop.addEventListener('click', () => fileIn.click());
    drop.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        fileIn.click();
      }
    });
    drop.addEventListener('dragenter', (e) => {
      e.preventDefault();
      drop.classList.add('over');
    });
    drop.addEventListener('dragover', (e) => {
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
      drop.classList.add('over');
    });
    drop.addEventListener('dragleave', (e) => {
      if (!drop.contains(e.relatedTarget)) drop.classList.remove('over');
    });
    drop.addEventListener('drop', (e) => {
      e.preventDefault();
      drop.classList.remove('over');
      const files = e.dataTransfer?.files;
      if (files && files.length) {
        _torlinkHandleFile(files[0]);
        return;
      }
      const text = (e.dataTransfer?.getData('text/uri-list') || e.dataTransfer?.getData('text/plain') || '').trim();
      if (text) {
        _torlinkSendPayload({ action: 'torlink_send', magnet: text }, 'magnet link');
      }
    });
    fileIn.addEventListener('change', () => {
      const f = fileIn.files?.[0];
      if (f) _torlinkHandleFile(f);
      fileIn.value = '';
    });
  }

  const sendMagnet = () => {
    const val = (magIn?.value || '').trim();
    if (!val) {
      _torlinkSetStatus('Paste a magnet:? link or info hash first', false);
      return;
    }
    _torlinkSendPayload({ action: 'torlink_send', magnet: val }, 'magnet link').then(() => {
      if (magIn) magIn.value = '';
    });
  };
  if (sendBtn) sendBtn.addEventListener('click', sendMagnet);
  if (magIn) {
    magIn.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        sendMagnet();
      }
    });
  }

  if (openBtn) {
    openBtn.addEventListener('click', () => {
      _torlinkSendPayload({ action: 'torlink_open' }, 'Tor Link');
    });
  }

  const refreshBtn = $('torlinkRefreshBtn');
  if (refreshBtn) {
    refreshBtn.addEventListener('click', () => {
      refreshBtn.disabled = true;
      loadTorlinkDownloads(true).finally(() => { refreshBtn.disabled = false; });
    });
  }

  loadTorlinkDownloads(false);
  if (!_torlinkTimer) {
    _torlinkTimer = setInterval(() => {
      if (!document.hidden) loadTorlinkDownloads(false);
    }, 60000);
  }
}
