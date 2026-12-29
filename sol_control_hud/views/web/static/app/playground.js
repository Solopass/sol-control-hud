// Quick AI Console — streaming SSE multi-turn workbench (split from app.js)
'use strict';

let _pgHistory = [];
let _pgLastCitations = [];
let _pgAbort = null;
let _pgSessionId = 0;

function initPlayground() {
  const sendBtn = $('pgSend');
  const abortBtn = $('pgAbortBtn');
  const promptEl = $('pgPrompt');
  const clearBtn = $('pgClear');
  const newChatBtn = $('pgNewChatBtn');
  const saveBtn = $('pgSaveNoteBtn');
  const copyBtn = $('pgCopyBtn');

  if (clearBtn) {
    clearBtn.onclick = () => {
      if (promptEl) promptEl.value = '';
      const box = $('pgOutputBox');
      if (box) box.hidden = true;
      const st = $('pgStatus');
      if (st) st.textContent = 'ready';
    };
  }

  if (newChatBtn) {
    newChatBtn.onclick = () => {
      _pgSessionId += 1;
      if (_pgAbort) { _pgAbort.abort(); _pgAbort = null; }
      _pgHistory = [];
      _pgLastCitations = [];
      const thread = $('pgThread');
      if (thread) { thread.innerHTML = ''; thread.hidden = true; }
      const box = $('pgOutputBox');
      if (box) box.hidden = true;
      const st = $('pgStatus');
      if (st) st.textContent = 'new chat';
    };
  }

  if (abortBtn) {
    abortBtn.onclick = () => {
      if (_pgAbort) {
        _pgAbort.abort();
        _pgAbort = null;
        const st = $('pgStatus');
        if (st) st.textContent = 'aborted';
      }
    };
  }

  if (saveBtn) {
    saveBtn.onclick = async () => {
      if (!_pgHistory.length) { toast('Nothing to save yet'); return; }
      const lines = _pgHistory.map((m) => `### ${m.role === 'user' ? 'You' : (m.model || 'AI')}\n\n${m.content}`);
      if (_pgLastCitations.length) {
        lines.push('### Citations\n' + _pgLastCitations.map((c) => `- \`${c.path}:${c.lines}\``).join('\n'));
      }
      const stamp = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 16);
      try {
        const res = await post('/api/note-create', {
          vault: 'OBVLT',
          file: `1Notebook/Answers/console-${stamp}.md`,
          text: lines.join('\n\n---\n\n'),
        });
        toast(res?.ok ? `Saved to 1Notebook/Answers/console-${stamp}.md` : (res?.why || 'Could not save note'));
      } catch (err) {
        toast('Save note failed: ' + err.message);
      }
    };
  }

  if (copyBtn) {
    copyBtn.onclick = () => {
      const text = $('pgResponseText')?.textContent || '';
      if (text && navigator.clipboard) {
        navigator.clipboard.writeText(text).then(() => toast('Copied response'));
      }
    };
  }

  if (promptEl) {
    promptEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        sendPlaygroundPrompt();
      }
    });
  }

  if (sendBtn) sendBtn.onclick = sendPlaygroundPrompt;

  const modelEl = $('pgModel');
  if (modelEl) {
    modelEl.addEventListener('change', syncPlaygroundContext);
    syncPlaygroundContext();
  }
}

function _renderPgThread() {
  const el = $('pgThread');
  if (!el) return;
  if (_pgHistory.length <= 2) { el.hidden = true; return; }
  el.hidden = false;
  const recent = _pgHistory.slice(-6, -2);
  setHTML(el, recent.map((m) =>
    `<div class="pg-turn pg-turn-${esc(m.role)}"><span class="dim small">${m.role === 'user' ? 'You' : esc(m.model || 'AI')}:</span> ${esc(String(m.content || '').slice(0, 180))}${String(m.content || '').length > 180 ? '…' : ''}</div>`
  ).join(''));
}

// Cloud (gemini) models never get local context: lock the checkbox and say why.
function syncPlaygroundContext() {
  const cloud = String($('pgModel')?.value || '').toLowerCase().startsWith('gemini');
  const box = $('pgUseContext');
  const hint = $('pgContextHint');
  if (box) box.disabled = cloud;
  if (hint) hint.hidden = !cloud;
}

async function sendPlaygroundPrompt() {
  const promptEl = $('pgPrompt');
  const prompt = promptEl?.value?.trim();
  if (!prompt) return;
  const model = $('pgModel')?.value || 'sol-fast';
  const useContext = Boolean($('pgUseContext')?.checked);
  const sendBtn = $('pgSend');
  const abortBtn = $('pgAbortBtn');
  const statusEl = $('pgStatus');
  const box = $('pgOutputBox');
  const respEl = $('pgResponseText');
  const thoughtWrap = $('pgThoughtWrap');
  const thoughtText = $('pgThoughtText');
  const metaModel = $('pgMetaModel');
  const metaSpeed = $('pgMetaSpeed');
  const citeBox = $('pgCitations');

  if (_pgAbort) _pgAbort.abort();
  const controller = new AbortController();
  _pgAbort = controller;
  const sessionId = _pgSessionId;

  const userTurn = { role: 'user', content: prompt };
  _pgHistory.push(userTurn);
  if (promptEl) promptEl.value = '';
  _renderPgThread();

  if (sendBtn) sendBtn.disabled = true;
  if (abortBtn) abortBtn.hidden = false;
  if (statusEl) statusEl.textContent = 'streaming…';
  if (box) box.hidden = false;
  if (respEl) respEl.textContent = '';
  if (thoughtText) thoughtText.textContent = '';
  if (thoughtWrap) thoughtWrap.hidden = true;
  if (citeBox) citeBox.hidden = true;
  if (metaModel) metaModel.textContent = model;
  if (metaSpeed) metaSpeed.textContent = '– tok/s';

  let accText = '';
  let accThought = '';
  _pgLastCitations = [];

  try {
    const resp = await fetch('/api/playground/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, messages: _pgHistory, use_context: useContext }),
      signal: controller.signal,
    });
    if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split('\n\n');
      buf = parts.pop() || '';
      for (const chunk of parts) {
        const line = chunk.split('\n').find((l) => l.startsWith('data: '));
        if (!line) continue;
        let ev;
        try { ev = JSON.parse(line.slice(6)); } catch (e) { continue; }
        if (ev.type === 'context') {
          _pgLastCitations = Array.isArray(ev.citations) ? ev.citations : [];
          if (citeBox && _pgLastCitations.length) {
            setHTML(citeBox, _pgLastCitations.map((c) =>
              `<span class="pg-citation-chip" title="${esc(c.path)}:${esc(c.lines)}&#10;${esc(c.snippet)}">📍 ${esc(String(c.path).split(/[\\/]/).pop())}:${esc(c.lines)}</span>`
            ).join(''));
            citeBox.hidden = false;
          }
          if (ev.context_note && statusEl) statusEl.textContent = ev.context_note;
        } else if (ev.type === 'thought') {
          accThought += ev.delta || '';
          if (thoughtText && thoughtWrap) { thoughtText.textContent = accThought; thoughtWrap.hidden = false; }
        } else if (ev.type === 'token') {
          accText += ev.delta || '';
          if (respEl) respEl.textContent = accText;
        } else if (ev.type === 'done') {
          if (sessionId === _pgSessionId) {
            if (statusEl) statusEl.textContent = `done in ${ev.elapsed_s}s`;
            if (metaModel && ev.model) metaModel.textContent = ev.model;
            if (metaSpeed) metaSpeed.textContent = `${ev.tok_s || '–'} tok/s (${ev.elapsed_s}s)`;
            _pgHistory.push({ role: 'assistant', content: accText, model: ev.model || model });
          }
        } else if (ev.type === 'error') {
          if (sessionId === _pgSessionId) {
            if (_pgHistory[_pgHistory.length - 1] === userTurn) _pgHistory.pop();
            if (statusEl) statusEl.textContent = 'error';
            if (respEl) respEl.textContent = `Error: ${ev.why || 'Unknown error'}`;
          }
        }
      }
    }
    if (sessionId === _pgSessionId && !accText && statusEl?.textContent === 'streaming…') statusEl.textContent = 'done';
  } catch (err) {
    if (sessionId === _pgSessionId) {
      if (err.name === 'AbortError') {
        if (statusEl) statusEl.textContent = 'aborted';
        if (accText) _pgHistory.push({ role: 'assistant', content: accText, model });
        else if (_pgHistory[_pgHistory.length - 1] === userTurn) _pgHistory.pop();
      } else {
        if (_pgHistory[_pgHistory.length - 1] === userTurn) _pgHistory.pop();
        if (statusEl) statusEl.textContent = 'network error';
        if (respEl) respEl.textContent = `Error: ${err}`;
      }
    }
  } finally {
    if (_pgAbort === controller) _pgAbort = null;
    if (sendBtn) sendBtn.disabled = false;
    if (abortBtn) abortBtn.hidden = true;
  }
}
