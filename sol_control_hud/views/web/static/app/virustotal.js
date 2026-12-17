// VirusTotal card: drag/drop file or paste path/SHA-256 for hash lookup + optional upload
'use strict';

let _vtLastFile = null;
let _vtLastPath = '';

function _vtSetPill(text, cls) {
  const pill = $('vtPill');
  if (!pill) return;
  pill.textContent = text;
  pill.className = `pill ${cls}`;
}

async function _vtSha256File(file) {
  const buf = await file.arrayBuffer();
  const hashBuf = await crypto.subtle.digest('SHA-256', buf);
  return Array.from(new Uint8Array(hashBuf)).map((b) => b.toString(16).padStart(2, '0')).join('');
}

function _vtRenderQuota(q) {
  const el = $('vtQuota');
  if (!el || !q) return;
  el.textContent = `Quota: ${q.min_used}/${q.min_limit} min · ${q.day_used}/${q.day_limit} day · ${q.month_used}/${q.month_limit.toLocaleString()} mo`;
}

function _vtRenderResult(r) {
  const box = $('vtResult');
  const upBtn = $('vtUploadBtn');
  if (r?.quota) _vtRenderQuota(r.quota);
  if (!box) return;

  if (!r || !r.ok) {
    _vtSetPill('ERR', 'err');
    setHTML(box, `<span style="color:var(--red)">${esc(r?.why || 'Request failed')}</span>`);
    if (upBtn) upBtn.hidden = true;
    return;
  }

  if (r.pending) {
    _vtSetPill('SCANNING', 'warn');
    setHTML(box, `<span>${esc(r.why || 'Scanning…')}</span>`);
    if (upBtn) upBtn.hidden = true;
    return;
  }

  if (!r.found) {
    _vtSetPill('UNSEEN', 'warn');
    const canUpload = Boolean(_vtLastFile && _vtLastFile.size <= 32 * 1024 * 1024) || Boolean(_vtLastPath);
    if (upBtn) upBtn.hidden = !canUpload;
    setHTML(box, `<span>${esc(r.why || 'Not in VirusTotal yet')}</span>`);
    return;
  }

  if (upBtn) upBtn.hidden = true;
  const cls = r.malicious > 0 ? 'err' : r.suspicious > 0 ? 'warn' : 'ok';
  _vtSetPill(r.verdict || (r.malicious > 0 ? 'FLAGGED' : 'CLEAN'), cls);
  const namePart = r.name ? `<b>${esc(r.name)}</b> · ` : '';
  const linkPart = r.url ? ` <a href="${esc(r.url)}" target="_blank" rel="noopener">VT ↗</a>` : '';
  setHTML(box, `${namePart}<span>${esc(r.why || '')}</span>${linkPart}`);
}

async function _vtPoll(analysisId, sha256, filename) {
  for (let i = 0; i < 15; i += 1) {
    await new Promise((res) => setTimeout(res, 8000));
    const r = await post('/api/action', {
      action: 'vt_poll',
      analysis_id: analysisId,
      sha256,
      filename,
    });
    _vtRenderResult(r);
    if (!r || !r.ok || !r.pending) return;
  }
}

async function _vtUploadCurrent() {
  const drop = $('vtDrop');
  if (drop) drop.classList.add('busy');
  _vtSetPill('UPLOADING', 'warn');
  try {
    let r;
    if (_vtLastFile) {
      if (_vtLastFile.size > 32 * 1024 * 1024) {
        _vtRenderResult({ ok: false, why: 'File exceeds 32 MB HUD upload limit' });
        return;
      }
      const b64 = await new Promise((resolve, reject) => {
        const rd = new FileReader();
        rd.onload = () => resolve(typeof rd.result === 'string' ? rd.result : '');
        rd.onerror = () => reject(new Error('Failed to read file'));
        rd.readAsDataURL(_vtLastFile);
      });
      r = await post('/api/action', { action: 'vt_upload', filename: _vtLastFile.name, file_b64: b64 });
    } else if (_vtLastPath) {
      r = await post('/api/action', { action: 'vt_upload', target: _vtLastPath });
    } else {
      _vtRenderResult({ ok: false, why: 'No file selected to upload' });
      return;
    }
    _vtRenderResult(r);
    if (r && r.ok && r.pending && r.analysis_id) {
      await _vtPoll(r.analysis_id, r.sha256 || '', r.name || '');
    }
  } finally {
    if (drop) drop.classList.remove('busy');
  }
}

async function _vtHandleFile(file) {
  if (!file) return;
  _vtLastFile = file;
  _vtLastPath = '';
  const drop = $('vtDrop');
  if (drop) drop.classList.add('busy');
  _vtSetPill('HASHING', 'warn');
  try {
    const sha256 = await _vtSha256File(file);
    const r = await post('/api/action', { action: 'vt_check', sha256, filename: file.name });
    _vtRenderResult(r);
    if (r && r.ok && !r.found && $('vtAutoUpload')?.checked && file.size <= 32 * 1024 * 1024) {
      await _vtUploadCurrent();
    }
  } catch (err) {
    _vtRenderResult({ ok: false, why: String(err || 'Failed to hash file') });
  } finally {
    if (drop) drop.classList.remove('busy');
  }
}

async function _vtCheckInput() {
  const inp = $('vtInput');
  const val = (inp?.value || '').trim();
  if (!val) {
    _vtRenderResult({ ok: false, why: 'Enter a file path or 64-char SHA-256 hash' });
    return;
  }
  _vtLastFile = null;
  _vtLastPath = /^[0-9a-fA-F]{64}$/.test(val) ? '' : val;
  _vtSetPill('CHECKING', 'warn');
  const r = await post('/api/action', { action: 'vt_check', target: val });
  _vtRenderResult(r);
  if (r && r.ok && !r.found && $('vtAutoUpload')?.checked && _vtLastPath) {
    await _vtUploadCurrent();
  }
}

function initVirusTotal() {
  const drop = $('vtDrop');
  const fileIn = $('vtFile');
  const inp = $('vtInput');
  const checkBtn = $('vtCheckBtn');
  const uploadBtn = $('vtUploadBtn');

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
      if (files && files.length) _vtHandleFile(files[0]);
    });
    fileIn.addEventListener('change', () => {
      const f = fileIn.files?.[0];
      if (f) _vtHandleFile(f);
      fileIn.value = '';
    });
  }

  if (checkBtn) checkBtn.addEventListener('click', _vtCheckInput);
  if (inp) {
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        _vtCheckInput();
      }
    });
  }
  if (uploadBtn) uploadBtn.addEventListener('click', _vtUploadCurrent);
  post('/api/action', { action: 'vt_quota' }).then((r) => { if (r?.quota) _vtRenderQuota(r.quota); }).catch(() => {});
}
