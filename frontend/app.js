/* Meridian Finance AI assistant - web client (no build step). */
(function () {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const inr = (x) => '₹' + Number(x).toLocaleString('en-IN', { maximumFractionDigits: 0 });
  const fmtDate = (iso) => iso ? new Date(iso.slice(0, 10) + 'T00:00:00').toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' }) : '-';
  const fmtMs = (ms) => ms == null ? '-' : ms >= 1000 ? (ms / 1000).toFixed(2) + ' s' : Math.round(ms) + ' ms';

  const S = { token: null, session: null, ws: null, current: null, voice: null, voiceOn: false, turnChannel: 'text',
              pendingCards: {}, opsOpen: false, selectedTrace: null, reconnect: 0 };

  // ------------------------------------------------------------------ API
  async function api(path, opts = {}) {
    const r = await fetch(path, { ...opts, headers: { 'Content-Type': 'application/json', ...(S.token ? { Authorization: 'Bearer ' + S.token } : {}), ...(opts.headers || {}) } });
    if (r.status === 401 && S.token) { logout(); throw new Error('Session expired'); }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  }

  // ------------------------------------------------------------------ login
  let chosen = null;
  async function initLogin() {
    const saved = sessionStorage.getItem('bm_token');
    if (saved) { S.token = saved; try { S.session = await api('/api/session'); return enterApp(); } catch (_) { S.token = null; sessionStorage.removeItem('bm_token'); } }
    const d = await api('/api/demo/customers');
    $('#personas').innerHTML = d.customers.map(c => `<button class="persona" data-id="${c.customer_id}"><b>${esc(c.name)} <span class="muted">· ${c.customer_id}</span></b><span>${esc(c.persona)}</span></button>`).join('');
    $$('.persona').forEach(b => b.onclick = () => { $$('.persona').forEach(x => x.classList.remove('sel')); b.classList.add('sel'); chosen = b.dataset.id; $('#loginBtn').disabled = false; });
  }
  $('#loginBtn').onclick = async () => {
    $('#loginErr').textContent = '';
    try {
      const r = await api('/api/auth/login', { method: 'POST', body: JSON.stringify({ customer_id: chosen, otp: $('#otp').value }) });
      S.token = r.token; S.session = r.session; sessionStorage.setItem('bm_token', r.token); enterApp();
    } catch (e) { $('#loginErr').textContent = e.message; }
  };
  function logout() {
    if (S.voice) S.voice.stop();
    if (S.token) fetch('/api/auth/logout', { method: 'POST', headers: { Authorization: 'Bearer ' + S.token } }).catch(() => {});
    sessionStorage.removeItem('bm_token'); S.token = null; if (S.ws) { S.ws.onclose = null; S.ws.close(); }
    location.reload();
  }
  $('#logoutBtn').onclick = logout;

  function enterApp() {
    $('#login').classList.add('hidden'); $('#app').classList.remove('hidden');
    $('#userName').textContent = S.session.customer_name;
    renderSessionChrome(); connect(); loadAccount();
    welcome();
  }

  function renderSessionChrome() {
    const s = S.session;
    $('#engineBadge').textContent = s.engine === 'llm' ? `Engine: Claude · ${s.model}` : 'Engine: deterministic (no LLM key)';
    $('#workflows').innerHTML = s.available_packs.map(p => `<button class="wf ${s.packs.includes(p.id) ? 'on' : ''}" data-id="${p.id}" title="${esc(p.tagline)}">${esc(p.name)}</button>`).join('');
    $$('.wf').forEach(b => b.onclick = async () => {
      const on = new Set(S.session.packs); on.has(b.dataset.id) ? on.delete(b.dataset.id) : on.add(b.dataset.id);
      S.session = await api('/api/session/packs', { method: 'POST', body: JSON.stringify({ packs: [...on] }) });
      renderSessionChrome(); loadAccount();
    });
    const sugg = Object.values(s.suggestions || {}).flat();
    $('#suggestions').innerHTML = sugg.map(q => `<button class="chip" title="${esc(q)}">${esc(q)}</button>`).join('');
    $$('#suggestions .chip').forEach(c => c.onclick = () => send(c.title, 'text'));
  }

  function welcome() {
    if ($('#messages').children.length) return;
    const first = S.session.customer_name.split(' ')[0];
    const m = newAssistant();
    m.text.innerHTML = md(`Hi ${first}, I'm your Meridian assistant. I can see your ${S.session.products.join(' and ') || 'accounts'}. ` +
      `Ask me anything about your EMIs, payments, prepayment or foreclosure, or your card. You can type, or tap the mic for a live voice conversation.`);
  }

  // ------------------------------------------------------------------ websocket
  function connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(S.token)}`);
    S.ws = ws;
    ws.onopen = () => { setConn('connected', 'ok'); S.reconnect = 0; };
    ws.onclose = (e) => {
      setConn('reconnecting', 'bad');
      if (e.code === 4401) return logout();
      setTimeout(connect, Math.min(5000, 500 * 2 ** S.reconnect++));
    };
    ws.onmessage = (e) => onEvent(JSON.parse(e.data));
  }
  function setConn(t, cls) { const b = $('#connBadge'); b.textContent = t; b.className = 'badge dot ' + cls; }
  function wsSend(o) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(o)); }

  // ------------------------------------------------------------------ messages
  function scroll() { const m = $('#messages'); m.scrollTop = m.scrollHeight; }

  function addUser(text, channel) {
    const el = document.createElement('div');
    el.className = 'msg user';
    el.innerHTML = `<div class="bubble">${esc(text)}${channel === 'voice' ? '<span class="via">🎙 spoken</span>' : ''}</div>`;
    $('#messages').appendChild(el); scroll();
  }

  function newAssistant() {
    const el = document.createElement('div');
    el.className = 'msg assistant';
    el.innerHTML = `<div class="avatar">M</div><div class="assistant-body"><div class="notices"></div><div class="activity"></div><div class="bubble"></div><div class="cards"></div><div class="meta"></div></div>`;
    $('#messages').appendChild(el); scroll();
    return { el, activity: $('.activity', el), text: $('.bubble', el), cards: $('.cards', el), meta: $('.meta', el), notices: $('.notices', el), raw: '', tools: {} };
  }

  function md(t) {
    const lines = esc(t).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').split('\n');
    let html = '', inList = false, para = [];
    const flushP = () => { if (para.length) { html += `<p>${para.join('<br>')}</p>`; para = []; } };
    for (const l of lines) {
      if (/^\s*[-•]\s+/.test(l)) { flushP(); if (!inList) { html += '<ul>'; inList = true; } html += `<li>${l.replace(/^\s*[-•]\s+/, '')}</li>`; }
      else { if (inList) { html += '</ul>'; inList = false; } if (l.trim() === '') flushP(); else para.push(l); }
    }
    flushP(); if (inList) html += '</ul>';
    return html;
  }

  function send(text, channel) {
    text = (text || '').trim(); if (!text) return;
    addUser(text, channel);
    S.turnChannel = channel;
    S.sentAt = performance.now();
    S.current = null;
    wsSend({ type: 'user_message', text, channel });
  }

  $('#composer').onsubmit = (e) => { e.preventDefault(); const v = $('#input').value; $('#input').value = ''; autosize(); send(v, 'text'); };
  $('#input').addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); $('#composer').requestSubmit(); } });
  const autosize = () => { const t = $('#input'); t.style.height = 'auto'; t.style.height = Math.min(140, t.scrollHeight) + 'px'; };
  $('#input').addEventListener('input', autosize);

  // ------------------------------------------------------------------ server events
  function onEvent(ev) {
    switch (ev.type) {
      case 'ready': break;
      case 'turn_start': {
        S.current = newAssistant(); S.current.turnId = ev.turn_id; S.current.firstText = null;
        S.current.text.innerHTML = '<span class="typing"><span></span><span></span><span></span></span>';
        S.current.typing = true;
        break;
      }
      case 'tool_start': {
        const c = S.current; if (!c) break;
        const a = document.createElement('span'); a.className = 'act';
        a.innerHTML = `<span class="spin"></span>${esc(ev.label)}…`;
        c.activity.appendChild(a); c.tools[ev.id] = a;
        if (S.voice && S.voiceOn && S.turnChannel === 'voice') S.voice.toolStarted(ev.label);
        scroll(); break;
      }
      case 'tool_end': {
        const a = S.current && S.current.tools[ev.id]; if (!a) break;
        a.className = 'act ' + (ev.ok ? 'done' : 'err');
        const label = a.textContent.replace('…', '');
        a.innerHTML = `${ev.ok ? '✓' : '⚠'} ${esc(label)} <span class="ms">${fmtMs(ev.ms)}</span>${ev.stale ? '<span class="stale">cached</span>' : ''}`;
        if (!ev.ok) a.title = ev.error;
        break;
      }
      case 'card': if (S.current) { S.current.cards.appendChild(renderCard(ev.card)); scroll(); } break;
      case 'notice': if (S.current) S.current.notices.innerHTML += `<div class="notice">${esc(ev.text)}</div>`; break;
      case 'text_delta': {
        const c = S.current; if (!c) break;
        if (c.typing) { c.typing = false; c.text.innerHTML = ''; }
        if (c.firstText == null) { c.firstText = performance.now() - (S.sentAt || performance.now()); if (S.turnChannel === 'text') metric('text.first_text_ms', c.firstText); }
        c.raw += ev.text; c.text.innerHTML = md(c.raw);
        if (S.voice && S.voiceOn && S.turnChannel !== 'text') S.voice.speakDelta(ev.text);
        scroll(); break;
      }
      case 'action_result': {
        const card = document.querySelector(`[data-action="${ev.action_id}"]`);
        if (card) updateActionCard(card, ev);
        break;
      }
      case 'account_updated': loadAccount(); break;
      case 'turn_cancelled': if (S.current) { S.current.typing = false; if (!S.current.raw) S.current.text.innerHTML = '<span class="muted">(interrupted)</span>'; S.current.meta.innerHTML = '<span>interrupted by you</span>'; } break;
      case 'turn_end': {
        const c = S.current; if (!c) break;
        if (c.typing) { c.typing = false; if (!c.raw) c.text.innerHTML = ''; }
        if (ev.status !== 'cancelled') {
          const m = ev.marks || {};
          c.meta.innerHTML = `<span>first answer <b>${fmtMs(m.first_text)}</b></span><span>total <b>${fmtMs(m.total)}</b></span>` +
            (c.firstText != null ? `<span>client-observed <b>${fmtMs(c.firstText)}</b></span>` : '') + `<span>engine ${esc(ev.engine)}</span>`;
        }
        if (S.voice && S.voiceOn && S.turnChannel === 'voice') { S.voice.flush(); if (!S.voice.speaking && !S.voice.queue.length) S.voice.setState('listening'); }
        if (S.opsOpen) refreshOps();
        break;
      }
      case 'error': { const m = S.current || newAssistant(); m.notices.innerHTML += `<div class="notice">${esc(ev.text)}</div>`; break; }
    }
  }

  // ------------------------------------------------------------------ cards
  function sourcesHtml(sources) {
    if (!sources || !sources.length) return '';
    const seen = new Set();
    const chips = sources.filter(s => { const k = s.system + s.record; if (seen.has(k)) return false; seen.add(k); return true; }).map(s => {
      if (s.system === 'policy') return `<span class="src policy" title="${esc(s.title + ': ' + s.text)}">Policy ${esc(s.record)}</span>`;
      const t = s.fetched_at ? new Date(s.fetched_at * 1000).toLocaleTimeString() : '';
      return `<span class="src ${s.stale ? 'stale' : ''}" title="${s.cached ? 'served from cache' : 'live'}${s.stale ? ' (STALE - system unavailable)' : ''}">${esc(s.system.toUpperCase())} · ${esc(s.record)}${t ? ' · ' + t : ''}${s.stale ? ' · stale' : ''}</span>`;
    }).join('');
    return `<div class="sources">${chips}</div>`;
  }

  function renderCard(c) {
    const el = document.createElement('div');
    el.className = 'card ' + (c.type === 'action' ? 'action' : '');
    let body = '';
    if (c.type === 'table') {
      body = (c.highlight ? `<div class="hl"><span>${esc(c.highlight.label)}</span><b>${esc(c.highlight.value)}</b></div>` : '') +
        `<table class="t"><thead><tr>${c.columns.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${c.rows.map(r => `<tr>${r.map(x => `<td>${esc(x)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    } else if (c.type === 'kv') {
      body = `<table class="t"><tbody>${c.rows.map(r => `<tr><td class="muted">${esc(r[0])}</td><td><b>${esc(r[1])}</b></td></tr>`).join('')}</tbody></table>`;
    } else if (c.type === 'policy') {
      body = c.clauses.map(p => `<p><span class="pill">${esc(p.record)}</span> <b>${esc(p.title)}</b></p><p class="muted" style="font-size:13px">${esc(p.text)}</p>`).join('');
    } else if (c.type === 'document') {
      body = `<a class="doc-link" target="_blank" href="${esc(c.url)}?token=${encodeURIComponent(S.token)}">📄 Open ${esc(c.title)}</a>`;
    } else if (c.type === 'notice') {
      body = `<p>${esc(c.body)}</p>`;
    } else if (c.type === 'action') {
      el.dataset.action = c.action_id;
      body = `<div class="action-summary">${esc(c.summary)}</div><table class="t"><tbody>${c.rows.map(r => `<tr><td class="muted">${esc(r[0])}</td><td>${esc(r[1])}</td></tr>`).join('')}</tbody></table>` +
        (c.warnings || []).map(w => `<div class="warn">⚠ ${esc(w)}</div>`).join('') +
        `<div class="action-btns"><button class="primary" data-d="confirm">Confirm</button><button data-d="cancel">Cancel</button><span class="muted">or say "yes, confirm" · expires in 5 min</span></div>`;
    }
    if (c.notes && c.notes.length) body += `<ul class="notes">${c.notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul>`;
    const badge = c.type === 'action' ? '<span class="pill amber">Awaiting your confirmation</span>' : c.badge ? `<span class="pill ${/not yet/i.test(c.badge) ? 'red' : /charges apply/i.test(c.badge) ? 'amber' : 'green'}">${esc(c.badge)}</span>` : '';
    el.innerHTML = `<div class="card-h"><b>${esc(c.title || '')}</b>${badge}</div><div class="card-b">${body}</div>${sourcesHtml(c.sources)}`;
    $$('[data-d]', el).forEach(b => b.onclick = () => {
      $$('[data-d]', el).forEach(x => x.disabled = true);
      S.turnChannel = S.voiceOn ? 'voice_ui' : 'text'; S.sentAt = performance.now();
      wsSend({ type: 'action_decision', action_id: c.action_id, decision: b.dataset.d });
    });
    return el;
  }

  function updateActionCard(card, ev) {
    const pill = $('.card-h .pill', card);
    const btns = $('.action-btns', card);
    const map = { completed: ['green', 'Completed' + (ev.reference ? ' · ' + ev.reference : '')], cancelled: ['red', 'Cancelled'], failed: ['red', 'Failed - retry available'], expired: ['red', 'Expired'], invalid: ['red', 'Not available'] };
    const [cls, txt] = map[ev.status] || ['amber', ev.status];
    if (pill) { pill.className = 'pill ' + cls; pill.textContent = txt; }
    if (btns) {
      if (ev.status === 'failed') $$('[data-d]', btns).forEach(x => x.disabled = false);
      else btns.innerHTML = ev.link ? `<a class="doc-link" target="_blank" href="${esc(ev.link)}">Payment link →</a>` : '';
    }
  }

  // ------------------------------------------------------------------ account panel
  async function loadAccount() {
    let d;
    try { d = await api('/api/overview'); } catch (e) { $('#accountBody').innerHTML = `<p class="error">${esc(e.message)}</p>`; return; }
    let h = '';
    for (const l of (d.loans && d.loans.loans) || []) {
      const total = l.emis_paid + l.emis_remaining;
      h += `<div class="acc-card"><h4>${esc(l.product_name)}</h4><div class="sub">${l.loan_id} · ${l.current_rate_pct}% ${l.rate_type}${l.benchmark ? ` (${l.benchmark} ${l.benchmark_rate_pct}% + ${l.spread_pct}%)` : ''}</div>
        <div class="muted" style="font-size:12px">Outstanding principal</div><div class="big-num">${inr(l.principal_outstanding)}</div>
        <div class="progress"><i style="width:${(100 * l.emis_paid / total).toFixed(0)}%"></i></div><div class="muted" style="font-size:11.5px">${l.emis_paid} of ${total} EMIs paid</div>
        <div class="kv2"><span>Next EMI</span><b>${inr(l.next_due_amount)}</b><span>Due on</span><b>${fmtDate(l.next_due_date)}</b><span>Auto-debit</span><span>${esc(l.mandate.bank)} ${esc(l.mandate.account)}</span></div></div>`;
    }
    const pays = (d.loans && d.loans.recent_payments) || [];
    if (pays.length) h += `<div class="acc-card"><h4>Recent loan payments</h4><ul class="mini-list">${pays.map(p => `<li><span>${fmtDate(p.date)} · ${inr(p.amount)}</span><span class="st ${p.status === 'failed' ? 'failed' : ''}">${p.status === 'failed' ? 'failed ' + p.failure_code : 'paid'}</span></li>`).join('')}</ul></div>`;
    for (const c of (d.cards && d.cards.cards) || []) {
      h += `<div class="acc-card"><h4>${esc(c.product)} card</h4><div class="sub">${esc(c.masked)} · ${esc(c.network)} · <span class="st ${c.status === 'Blocked' ? 'failed' : ''}">${esc(c.status)}</span></div>
        <div class="muted" style="font-size:12px">Statement balance</div><div class="big-num">${inr(c.statement_balance)}</div>
        <div class="kv2"><span>Minimum due</span><b>${inr(c.min_due)}</b><span>Due on</span><b>${fmtDate(c.due_date)}</b><span>Available limit</span><span>${inr(c.available_limit)}</span></div></div>`;
    }
    const reqs = d.requests || [];
    if (reqs.length) h += `<div class="acc-card"><h4>Service requests</h4><ul class="mini-list">${reqs.map(r => `<li><span>${esc(r.request_id)} · ${esc(r.type.replace(/_/g, ' ').toLowerCase())}</span><span class="st ${/closed|completed|approved/i.test(r.status) ? '' : 'open'}">${esc(r.status.split(' - ')[0])}</span></li>`).join('')}</ul></div>`;
    for (const k of Object.keys(d)) if (d[k] && d[k].error) h += `<div class="notice">${esc(k)}: ${esc(d[k].error)}</div>`;
    $('#accountBody').innerHTML = h || '<p class="muted">No accounts.</p>';
  }
  $('#refreshAcc').onclick = loadAccount;

  // ------------------------------------------------------------------ voice
  function metric(name, ms) { api('/api/metrics/client', { method: 'POST', body: JSON.stringify({ name, ms }) }).catch(() => {}); }

  function voiceState(s) {
    const orb = $('#orb'); orb.className = 'orb ' + s;
    $('#voiceState').textContent = { listening: 'Listening… speak naturally, interrupt any time', thinking: 'Working on it…', speaking: 'Speaking - just talk to interrupt', off: 'Voice off' }[s] || s;
  }
  function startVoice() {
    if (!S.voice) S.voice = new VoiceController({
      onFinal: (t) => send(t, 'voice'),
      onInterim: (t) => { $('#interim').textContent = t; },
      onBargeIn: (ms) => { metric('voice.barge_in_stop_ms', ms); },
      onCancelOnly: () => { wsSend({ type: 'cancel' }); },
      onState: voiceState,
      onMetric: metric,
      onError: (m) => { alert(m); stopVoice(); },
    });
    if (!S.voice.start()) return;
    S.voiceOn = true; $('#voiceBar').classList.remove('hidden'); $('#micBtn').classList.add('on');
    greetVoice();
  }
  function greetVoice() {
    const first = (S.session.customer_name || '').split(' ')[0];
    const text = S.voiceGreeted
      ? `I'm listening, ${first}. What else can I help you with?`
      : `Hi ${first}, I'm your Meridian assistant. I can help with your EMIs, payments, prepayment, foreclosure, or your card. How can I help you today?`;
    S.voiceGreeted = true;
    const m = newAssistant(); m.raw = text; m.text.innerHTML = md(text);
    m.meta.innerHTML = '<span>voice greeting</span>';
    S.voice.greet(text);
  }
  function stopVoice() { if (S.voice) S.voice.stop(); S.voiceOn = false; $('#voiceBar').classList.add('hidden'); $('#micBtn').classList.remove('on'); }
  $('#micBtn').onclick = () => S.voiceOn ? stopVoice() : startVoice();
  $('#voiceOffBtn').onclick = stopVoice;
  $('#interruptBtn').onclick = () => { if (S.voice) S.voice.stopSpeaking(); wsSend({ type: 'cancel' }); voiceState('listening'); };

  // ------------------------------------------------------------------ ops console
  $('#opsBtn').onclick = () => {
    S.opsOpen = !S.opsOpen;
    $('#ops').classList.toggle('hidden', !S.opsOpen);
    $('.layout').classList.toggle('with-ops', S.opsOpen);
    if (S.opsOpen) refreshOps();
  };
  $$('.ops-tabs button').forEach(b => b.onclick = () => {
    $$('.ops-tabs button').forEach(x => x.classList.toggle('active', x === b));
    $$('[data-pane]').forEach(p => p.classList.toggle('hidden', p.dataset.pane !== b.dataset.tab));
    refreshOps();
  });
  const activeTab = () => $('.ops-tabs button.active').dataset.tab;

  async function refreshOps() {
    const tab = activeTab();
    try {
      if (tab === 'trace') await renderTraces();
      if (tab === 'metrics') await renderMetrics();
      if (tab === 'systems') await renderSystems();
      if (tab === 'audit') await renderAudit();
      if (tab === 'platform') await renderPlatform();
    } catch (e) { console.warn(e); }
  }

  async function renderTraces() {
    const { traces } = await api('/api/traces?limit=15&mine=1');
    if (!S.selectedTrace && traces[0]) S.selectedTrace = traces[0].trace_id;
    $('#traceList').innerHTML = '<h5>Recent turns</h5>' + traces.map(t => `<div class="tr-item ${t.trace_id === S.selectedTrace ? 'sel' : ''}" data-id="${t.trace_id}">
      <span class="tx">${t.channel === 'voice' ? '🎙 ' : ''}${esc(t.text)}</span><span class="muted">${fmtMs(t.marks.first_text)} / ${fmtMs(t.marks.total)}</span></div>`).join('');
    $$('.tr-item').forEach(x => x.onclick = () => { S.selectedTrace = x.dataset.id; renderTraces(); });
    const t = traces.find(x => x.trace_id === S.selectedTrace) || traces[0];
    if (!t) { $('#traceDetail').innerHTML = '<p class="muted">No turns yet.</p>'; return; }
    const total = Math.max(t.marks.total || 1, 1);
    const rows = t.spans.map(s => `<div class="wf-row"><span class="lbl" title="${esc(s.name)} ${esc(JSON.stringify(s.attrs))}">${esc(s.name)}</span><div class="wf-track">
      <div class="wf-bar k-${s.kind} ${s.status !== 'ok' ? 'k-error' : ''}" style="left:${(100 * s.start_ms / total).toFixed(2)}%;width:${Math.max(0.5, 100 * (s.dur_ms || 0) / total).toFixed(2)}%" title="${s.dur_ms} ms"></div>
      ${t.marks.first_text ? `<div class="wf-mark" style="left:${(100 * t.marks.first_text / total).toFixed(2)}%" title="first text"></div>` : ''}</div></div>`).join('');
    $('#traceDetail').innerHTML = `<h5>Waterfall · ${esc(t.engine)} · ${t.status}</h5>
      <div class="legend"><span><i class="k-llm"></i>LLM</span><span><i class="k-tool"></i>tool</span><span><i class="k-system"></i>backend call</span><span><i class="k-action"></i>action</span><span><i style="background:var(--red)"></i>first text</span></div>
      <div class="kv2" style="margin-bottom:8px"><span>First event (ack)</span><b>${fmtMs(t.marks.first_event)}</b><span>First text</span><b>${fmtMs(t.marks.first_text)}</b><span>Total</span><b>${fmtMs(t.marks.total)}</b><span>Spans</span><b>${t.spans.length}</b></div>${rows || '<p class="muted">No spans.</p>'}`;
  }

  async function renderMetrics() {
    const m = await api('/api/metrics');
    const H = m.histograms;
    const pick = (keys) => keys.filter(k => H[k]).map(k => `<tr><td>${esc(k)}</td><td>${H[k].count}</td><td>${fmtMs(H[k].p50)}</td><td>${fmtMs(H[k].p95)}</td><td>${fmtMs(H[k].p99)}</td></tr>`).join('');
    const conv = pick(['turn.text.first_text_ms', 'turn.text.total_ms', 'turn.voice.first_text_ms', 'turn.voice.total_ms', 'client.text.first_text_ms', 'client.voice.first_audio_ms', 'client.voice.response_ms', 'client.voice.barge_in_stop_ms', 'llm.ttft_ms', 'llm.round_ms']);
    const sys = pick(Object.keys(H).filter(k => /^system\.[a-z]+\.ms$/.test(k)));
    const tools = pick(Object.keys(H).filter(k => /^tool\./.test(k)));
    const C = m.counters;
    const cnt = Object.keys(C).filter(k => /retry|stale|circuit|fallback|failed|coalesced|cache_hit|preempted|barge|cancelled|error/.test(k)).map(k => `<tr><td>${esc(k)}</td><td>${C[k]}</td></tr>`).join('');
    const head = '<tr><th>metric</th><th>n</th><th>p50</th><th>p95</th><th>p99</th></tr>';
    $('#metricsBody').innerHTML = `<div class="ctrl"><span class="muted">Live server + client measurements · ${m.sessions} session(s)</span><button class="small" id="mreset">Reset</button></div>
      <h5>Conversation</h5><table class="m">${head}${conv}</table><h5>Backend systems (incl. retries)</h5><table class="m">${head}${sys}</table>
      <h5>Tools</h5><table class="m">${head}${tools}</table><h5>Resilience counters</h5><table class="m"><tr><th>counter</th><th>value</th></tr>${cnt}</table>`;
    $('#mreset').onclick = async () => { await api('/api/ops/metrics/reset', { method: 'POST' }); renderMetrics(); };
  }

  async function renderSystems() {
    const h = await api('/api/ops/health');
    const ch = h.chaos;
    $('#chaosBody').innerHTML = `<h5>Chaos controls (simulated enterprise systems)</h5>
      <div class="ctrl"><span>Latency &amp; failure injection</span><label><input type="checkbox" id="chEn" ${ch.enabled ? 'checked' : ''}/> enabled</label></div>
      <div class="ctrl"><span>Latency multiplier</span><select id="chLat">${[0.5, 1, 2, 4].map(v => `<option ${v == ch.latency_multiplier ? 'selected' : ''}>${v}</option>`).join('')}</select></div>
      <div class="ctrl"><span>Failure-rate multiplier</span><select id="chFail">${[0, 1, 3, 8].map(v => `<option ${v == ch.failure_multiplier ? 'selected' : ''}>${v}</option>`).join('')}</select></div>`;
    $('#healthBody').innerHTML = `<h5>Systems · circuit breakers</h5><div class="sys-grid">${h.systems.map(s => `<div class="sys"><b>${s.system}</b><div class="state ${s.breaker}">${s.breaker}</div>
      <div class="muted">timeout ${s.timeout_s}s · ${s.retries} retries · cache ${s.cache_ttl_s}s</div><label><input type="checkbox" data-down="${s.system}" ${ch.down.includes(s.system) ? 'checked' : ''}/> take down</label></div>`).join('')}</div>
      <p class="muted" style="margin-top:10px">Try: take <b>payments</b> down, then ask about failed payments - cached data is served and flagged as stale; with no cache the assistant degrades gracefully.</p>`;
    const post = (b) => api('/api/ops/chaos', { method: 'POST', body: JSON.stringify(b) }).then(renderSystems);
    $('#chEn').onchange = (e) => post({ enabled: e.target.checked });
    $('#chLat').onchange = (e) => post({ latency_multiplier: +e.target.value });
    $('#chFail').onchange = (e) => post({ failure_multiplier: +e.target.value });
    $$('[data-down]').forEach(x => x.onchange = () => post({ down: $$('[data-down]').filter(y => y.checked).map(y => y.dataset.down) }));
  }

  async function renderAudit() {
    const { audit } = await api('/api/ops/audit');
    $('#auditBody').innerHTML = '<h5>Action audit log</h5>' + (audit.map(a => `<div class="audit-row"><b>${esc(a.event)}</b> · ${esc(a.action)} · ${esc(a.action_id)} · ${new Date(a.ts * 1000).toLocaleTimeString()}<br><span class="muted">${esc(a.summary)}${a.reference ? ' → ' + esc(a.reference) : ''}${a.error ? ' · error: ' + esc(a.error) : ''}</span></div>`).join('') || '<p class="muted">No actions yet.</p>');
  }

  async function renderPlatform() {
    const { packs } = await api('/api/packs');
    $('#platformBody').innerHTML = `<h5>Reusable platform capabilities (shared by every pack)</h5>
      <div class="pack"><div class="tags">${['Resilient connectors (timeout · retry · circuit breaker · bulkhead · single-flight · stale cache)', 'Versioned policy knowledge', 'Deterministic calculators', 'Action framework (confirm · idempotency · audit)', 'Session context & slots', 'Claude tool-use engine', 'Deterministic engine + LLM fallback', 'Streaming text + voice', 'Tracing & latency metrics', 'Scoped auth & PII redaction'].map(t => `<span class="tag">${t}</span>`).join('')}</div></div>
      <h5>Workflow packs</h5>${packs.map(p => `<div class="pack"><b>${esc(p.name)}</b> <span class="muted">(${p.id}${p.requires.length ? ', requires ' + p.requires.join(', ') : ''})</span><div class="muted">${esc(p.tagline)}</div>
      <div class="tags">${p.tools.map(t => `<span class="tag">${t}</span>`).join('')}${p.actions.map(t => `<span class="tag a">action: ${t}</span>`).join('')}${p.intents.map(t => `<span class="tag i">intent: ${t}</span>`).join('')}</div></div>`).join('')}`;
  }

  initLogin();
})();
