/* Deribit Engine control panel.
 *
 * Vanilla JS on purpose: no build step, no toolchain to keep current, and the
 * whole client is one readable file. State lives in `state`, every render is a
 * pure function of it, and polling is the only data source - a control panel
 * that refreshes twice a second does not need anything more elaborate.
 *
 * To add a bot setting you do not touch this file at all: add it to
 * FIELD_SPECS in webui/bot_config.py and the form renders it. */

const state = {
  bots: [],
  meta: null,
  selectedId: null,
  tab: 'overview',
  logCursor: 0,
  logLines: [],
  pendingLiveBotId: null,
  configSignature: null,
};

const $ = (id) => document.getElementById(id);

/* ── API ─────────────────────────────────────────────────── */

async function api(path, options = {}) {
  const res = await fetch(`/api${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.error || `Request failed (${res.status})`);
  return payload;
}

/* ── Utilities ───────────────────────────────────────────── */

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const num = (v, dp = 4) => (v === null || v === undefined ? '—' : Number(v).toFixed(dp));
const signed = (v, dp = 4) => (v === null || v === undefined ? '—' : (v >= 0 ? '+' : '') + Number(v).toFixed(dp));
const cls = (v) => (v === null || v === undefined ? '' : v > 0 ? 'pos' : v < 0 ? 'neg' : '');

function toast(message, kind = '') {
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = message;
  $('toasts').appendChild(el);
  setTimeout(() => el.remove(), 5000);
}

const selected = () => state.bots.find((b) => b.bot_id === state.selectedId) || null;

/* ── Sidebar ─────────────────────────────────────────────── */

function renderBotList() {
  const list = $('bot-list');
  if (!state.bots.length) {
    list.innerHTML = '<li class="muted" style="padding:10px 12px">No bots yet</li>';
    return;
  }
  list.innerHTML = state.bots
    .map((bot) => {
      const status = bot.runtime?.status || 'STOPPED';
      return `
        <li class="bot-item ${bot.bot_id === state.selectedId ? 'is-active' : ''}" data-id="${esc(bot.bot_id)}">
          <span class="dot ${esc(status)}"></span>
          <div class="bot-item-body">
            <div class="bot-item-name">${esc(bot.name)}</div>
            <div class="bot-item-sub">${esc(bot.currency)} · ${esc(bot.execution_mode)}</div>
          </div>
        </li>`;
    })
    .join('');

  list.querySelectorAll('.bot-item').forEach((el) =>
    el.addEventListener('click', () => selectBot(el.dataset.id)));
}

function selectBot(botId) {
  if (state.selectedId !== botId) {
    state.selectedId = botId;
    state.logCursor = 0;
    state.logLines = [];
  }
  render();
  refreshLogs();
}

/* ── Header ──────────────────────────────────────────────── */

function renderHeader() {
  const bot = selected();
  if (!bot) {
    $('bot-title').textContent = 'No bot selected';
    $('bot-meta').innerHTML = '';
    $('bot-actions').innerHTML = '';
    return;
  }
  const rt = bot.runtime || {};
  const status = rt.status || 'STOPPED';
  const statusPill = { RUNNING: 'pill-ok', ERROR: 'pill-danger', STARTING: 'pill-warn', STOPPING: 'pill-warn' }[status] || 'pill-idle';

  $('bot-title').textContent = bot.name;

  const chips = [
    `<span class="pill ${statusPill}">${esc(status)}</span>`,
    `<span class="pill ${bot.execution_mode === 'LIVE' ? 'pill-danger' : 'pill-accent'}">${bot.execution_mode === 'LIVE' ? 'LIVE TRADING' : 'PAPER'}</span>`,
    `<span class="pill pill-idle">${esc(bot.currency)}${bot.testnet ? ' · testnet' : ''}</span>`,
    `<span class="pill pill-idle">${bot.strategies.length} ${bot.strategies.length === 1 ? 'strategy' : 'strategies'}</span>`,
  ];
  if (rt.halted) chips.push(`<span class="pill pill-danger">HALTED</span>`);
  if (rt.last_error) chips.push(`<span class="pill pill-danger" title="${esc(rt.last_error)}">ERROR</span>`);
  $('bot-meta').innerHTML = chips.join('');

  const running = ['RUNNING', 'STARTING'].includes(status);
  const actions = [
    running
      ? `<button class="btn btn-stop" id="stop-btn">Stop bot</button>`
      : `<button class="btn btn-primary" id="start-btn">Start bot</button>`,
  ];
  if (rt.halted) actions.unshift(`<button class="btn btn-danger-ghost" id="reset-halt-btn">Clear halt</button>`);
  $('bot-actions').innerHTML = actions.join('');

  $('start-btn')?.addEventListener('click', () => startBot(bot));
  $('stop-btn')?.addEventListener('click', () => stopBot(bot));
  $('reset-halt-btn')?.addEventListener('click', () => resetHalt(bot));
}

/* ── Overview ────────────────────────────────────────────── */

function renderOverview() {
  const bot = selected();
  const rt = bot?.runtime || {};
  const pf = rt.portfolio;

  if (!pf) {
    $('stat-row').innerHTML =
      `<div class="stat"><div class="stat-label">Status</div><div class="stat-value" style="font-size:14px">${esc(rt.status || 'STOPPED')}</div>
       <div class="stat-sub">${rt.status === 'RUNNING' ? 'awaiting first snapshot' : 'start the bot to see metrics'}</div></div>`;
    $('health-body').innerHTML = '<div class="muted">No engine running.</div>';
    $('health-pill').innerHTML = '';
    $('alerts-body').innerHTML = '<div class="muted" style="padding:14px">No alerts.</div>';
    $('closes-body').innerHTML = '<div class="muted" style="padding:14px">No closed positions.</div>';
    return;
  }

  const perf = pf.performance || {};
  // P&L is denominated in the settlement currency, and BTC vs USDC differ by
  // five orders of magnitude - an unlabelled number is unreadable as soon as
  // an inverse and a linear bot share a dashboard.
  const ccy = pf.settlement_currency || 'coin';
  const winRate = perf.win_rate === null || perf.win_rate === undefined ? '—' : `${Math.round(perf.win_rate * 100)}%`;

  $('stat-row').innerHTML = `
    <div class="stat"><div class="stat-label">Open positions</div>
      <div class="stat-value">${pf.open_positions}</div>
      <div class="stat-sub">margin ${num(pf.total_margin)}</div></div>
    <div class="stat"><div class="stat-label">Realized today</div>
      <div class="stat-value ${cls(pf.realized_today)}">${signed(pf.realized_today)}</div>
      <div class="stat-sub">${esc(ccy)}</div></div>
    <div class="stat"><div class="stat-label">Cumulative</div>
      <div class="stat-value ${cls(pf.cumulative_realized)}">${signed(pf.cumulative_realized)}</div>
      <div class="stat-sub">peak ${num(pf.peak_equity)}</div></div>
    <div class="stat"><div class="stat-label">Closed trades</div>
      <div class="stat-value">${perf.closed ?? 0}</div>
      <div class="stat-sub">${perf.wins ?? 0}W / ${perf.losses ?? 0}L</div></div>
    <div class="stat"><div class="stat-label">Win rate</div>
      <div class="stat-value">${winRate}</div>
      <div class="stat-sub">${perf.unreconciled ? `${perf.unreconciled} unreconciled` : 'decided trades'}</div></div>
    <div class="stat"><div class="stat-label">Settlement</div>
      <div class="stat-value">${esc(ccy || '—')}</div>
      <div class="stat-sub">${esc((pf.settlement || '').toLowerCase() || 'unknown')}</div></div>
    <div class="stat"><div class="stat-label">Fees paid</div>
      <div class="stat-value">${pf.fees_paid ?? 0}</div>
      <div class="stat-sub">${esc(ccy)}, closed trades</div></div>`;

  const h = rt.health || {};
  const recon = rt.reconciliation;
  const pillClass ={ OK: 'pill-ok', DEGRADED: 'pill-warn', CRITICAL: 'pill-danger' }[h.status] || 'pill-idle';
  $('health-pill').innerHTML = `<span class="pill ${pillClass}">${esc(h.status || 'UNKNOWN')}</span>`;
  $('health-body').innerHTML = `
    <dl class="kv">
      <dt>Cycles</dt><dd>${h.cycles ?? 0}</dd>
      <dt>Last update</dt><dd>${h.seconds_since_update === null || h.seconds_since_update === undefined ? '—' : h.seconds_since_update + 's ago'}</dd>
      <dt>Cycle time</dt><dd>${h.last_cycle_sec !== null && h.last_cycle_sec !== undefined ? h.last_cycle_sec + 's' : '—'} (avg ${h.avg_cycle_sec ?? '—'}, max ${h.max_cycle_sec ?? '—'})</dd>
      <dt>Errors</dt><dd>${h.consecutive_errors ?? 0} consecutive</dd>
      ${rt.halted ? `<dt>Halt</dt><dd class="neg">${esc(rt.halt_reason || 'halted')}</dd>` : ''}
      ${recon ? `<dt>Book check</dt><dd class="${recon.is_clean ? '' : 'neg'}">${esc(recon.summary)}</dd>` : ''}
      ${(recon && !recon.is_clean ? recon.findings : []).map((f) => `<dt></dt><dd class="neg">${esc(f.detail)}</dd>`).join('')}
      ${Object.entries(h.detail || {}).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}
    </dl>`;

  const alerts = rt.alerts || [];
  $('alerts-body').innerHTML = alerts.length
    ? alerts.map((a) => `
        <div class="alert-row">
          <span class="sev sev-${esc(a.severity)}"></span>
          <span class="alert-code">${esc(a.code)}</span>
          <span class="alert-msg">${esc(a.message)}</span>
        </div>`).join('')
    : '<div class="muted" style="padding:14px">No alerts.</div>';

  const closes = pf.recent_closes || [];
  $('closes-body').innerHTML = closes.length
    ? `<table><thead><tr><th>Position</th><th>Strategy</th><th>Reason</th><th>Contracts</th><th>Realized</th><th>Fees</th><th>Closed</th></tr></thead>
       <tbody>${closes.map((c) => `
         <tr><td class="num">${esc(c.position_id)}</td><td>${esc(c.strategy)}</td>
         <td>${esc(c.reason || '—')}</td>
         <td class="num">${num(c.contracts, 2)}</td>
         <td class="num ${cls(c.realized_pnl)}">${c.realized_pnl === null ? 'unknown' : signed(c.realized_pnl, 6)}</td>
         <td class="num">${num(c.fees, 6)}</td>
         <td class="num">${esc((c.closed_at || '').slice(0, 19).replace('T', ' '))}</td></tr>`).join('')}
       </tbody></table>`
    : '<div class="muted" style="padding:14px">No closed positions yet.</div>';
}

function renderPositions() {
  const pf = selected()?.runtime?.portfolio;
  const positions = pf?.positions || [];
  $('pos-count').textContent = positions.length ? `${positions.length} open` : '';
  $('positions-body').innerHTML = positions.length
    ? `<table><thead><tr><th>Position</th><th>Strategy</th><th>Expiry</th><th>Contracts</th><th>Margin</th><th>Legs</th><th>Opened</th></tr></thead>
       <tbody>${positions.map((p) => `
         <tr><td class="num">${esc(p.position_id)}</td><td>${esc(p.strategy)}</td>
         <td class="num">${esc(p.expiry)}</td><td class="num">${num(p.contracts, 2)}</td>
         <td class="num">${num(p.margin)}</td>
         <td>${p.legs.map((l) => `<span class="pill pill-idle" style="margin-right:4px">${esc(l.side)} ${esc(l.contract)}</span>`).join('')}</td>
         <td class="num">${esc((p.opened_at || '').slice(0, 19).replace('T', ' '))}</td></tr>`).join('')}
       </tbody></table>`
    : '<div class="muted" style="padding:14px">No open positions.</div>';
}

/* ── Logs ────────────────────────────────────────────────── */

async function refreshLogs() {
  if (!state.selectedId) return;
  try {
    const { entries } = await api(`/bots/${state.selectedId}/logs?after=${state.logCursor}`);
    if (entries.length) {
      state.logCursor = entries[entries.length - 1].seq;
      state.logLines.push(...entries);
      if (state.logLines.length > 3000) state.logLines = state.logLines.slice(-3000);
      if (state.tab === 'logs') renderLogs();
    }
  } catch { /* transient poll failures are not worth surfacing */ }
}

function renderLogs() {
  const view = $('log-view');
  const min = $('log-level-filter').value;
  const rank = { DEBUG: 0, INFO: 1, WARNING: 2, ERROR: 3, CRITICAL: 4 };
  const lines = min ? state.logLines.filter((l) => (rank[l.level] ?? 1) >= rank[min]) : state.logLines;

  view.innerHTML = lines.length
    ? lines.map((l) => `
        <div class="log-line">
          <span class="log-ts">${esc(l.ts.slice(11, 19))}</span>
          <span class="log-lvl ${esc(l.level)}">${esc(l.level)}</span>
          <span class="log-src">${esc(l.logger)}</span>
          <span class="log-msg">${esc(l.message)}</span>
        </div>`).join('')
    : '<div class="muted" style="padding:14px">No log output yet.</div>';

  if ($('log-follow').checked) scrollLogsToBottom();
}

function scrollLogsToBottom() {
  const view = $('log-view');
  view.scrollTop = view.scrollHeight;
}

/* ── Config form ─────────────────────────────────────────── */

function renderConfig({ force = false } = {}) {
  const bot = selected();
  if (!bot || !state.meta) return;

  const running = ['RUNNING', 'STARTING'].includes(bot.runtime?.status);
  $('config-hint').textContent = running ? 'Stop the bot to edit its configuration.' : '';
  $('save-config-btn').disabled = running;
  $('delete-bot-btn').disabled = running;

  // The status poll re-renders twice a second. Rebuilding the form's HTML on
  // that cadence would discard whatever is half-typed in it, so the inputs
  // are only rebuilt when the form is actually showing a different bot (or a
  // save/reload explicitly asks for it). The enable/disable state above still
  // tracks the bot's status live.
  const signature = `${bot.bot_id}:${bot.updated_at}`;
  if (!force && state.configSignature === signature) return;
  state.configSignature = signature;

  const groups = {};
  state.meta.field_specs.forEach((spec) => (groups[spec.group] ||= []).push(spec));

  $('config-form').innerHTML = Object.entries(groups).map(([group, specs]) => `
    <fieldset class="fieldset">
      <h3>${esc(group)}</h3>
      <div class="fieldset-body">${specs.map((s) => fieldHtml(s, bot, running)).join('')}</div>
    </fieldset>`).join('');

  $('config-form').querySelectorAll('.strategy-chip input').forEach((cb) =>
    cb.addEventListener('change', (e) => e.target.closest('.strategy-chip').classList.toggle('is-on', e.target.checked)));
}

function fieldHtml(spec, bot, disabled) {
  const value = bot[spec.key];
  const dis = disabled ? 'disabled' : '';
  const help = spec.help ? `<span class="help">${esc(spec.help)}</span>` : '';

  if (spec.type === 'strategies') {
    return `<div class="field full-width"><label>${esc(spec.label)}</label>
      <div class="strategy-grid">${state.meta.strategies.map((name) => `
        <label class="strategy-chip ${(value || []).includes(name) ? 'is-on' : ''}">
          <input type="checkbox" data-strategy="${esc(name)}" ${(value || []).includes(name) ? 'checked' : ''} ${dis} />
          ${esc(name)}
        </label>`).join('')}</div>${help}</div>`;
  }
  if (spec.type === 'bool') {
    return `<div class="field"><label class="check">
      <input type="checkbox" data-key="${esc(spec.key)}" ${value ? 'checked' : ''} ${dis} /> ${esc(spec.label)}
    </label>${help}</div>`;
  }
  if (spec.type === 'select') {
    return `<div class="field"><label>${esc(spec.label)}</label>
      <select class="input" data-key="${esc(spec.key)}" ${dis}>
        ${spec.options.map((o) => `<option value="${esc(o)}" ${value === o ? 'selected' : ''}>${esc(o)}</option>`).join('')}
      </select>${help}</div>`;
  }
  const type = spec.type === 'number' ? 'number' : 'text';
  const step = spec.step ? `step="${spec.step}"` : '';
  return `<div class="field"><label>${esc(spec.label)}</label>
    <input class="input" type="${type}" ${step} data-key="${esc(spec.key)}"
           value="${value === null || value === undefined ? '' : esc(value)}" ${dis} />${help}</div>`;
}

function collectConfig() {
  const form = $('config-form');
  const payload = {};

  form.querySelectorAll('[data-key]').forEach((el) => {
    const key = el.dataset.key;
    if (el.type === 'checkbox') payload[key] = el.checked;
    else if (el.type === 'number') payload[key] = el.value === '' ? null : Number(el.value);
    else payload[key] = el.value;
  });

  payload.strategies = [...form.querySelectorAll('[data-strategy]')]
    .filter((cb) => cb.checked)
    .map((cb) => cb.dataset.strategy);

  return payload;
}

/* ── Actions ─────────────────────────────────────────────── */

async function startBot(bot) {
  if (bot.execution_mode === 'LIVE') return openLiveModal(bot);
  try {
    await api(`/bots/${bot.bot_id}/start`, { method: 'POST', body: {} });
    toast(`${bot.name} started in paper mode`, 'success');
    await refresh();
  } catch (e) { toast(e.message, 'error'); }
}

async function stopBot(bot) {
  try {
    toast(`Stopping ${bot.name}…`);
    await api(`/bots/${bot.bot_id}/stop`, { method: 'POST', body: {} });
    toast(`${bot.name} stopped`, 'success');
    await refresh();
  } catch (e) { toast(e.message, 'error'); }
}

async function resetHalt(bot) {
  try {
    await api(`/bots/${bot.bot_id}/reset-halt`, { method: 'POST', body: {} });
    toast('Risk halt cleared', 'success');
    await refresh();
  } catch (e) { toast(e.message, 'error'); }
}

/* Live start is gated behind typing LIVE - the same deliberate friction the
 * CLI's --live --confirm-live pair provides, so it cannot happen on one
 * mis-click. */
function openLiveModal(bot) {
  state.pendingLiveBotId = bot.bot_id;
  $('live-summary').innerHTML = `
    <dt>Bot</dt><dd>${esc(bot.name)}</dd>
    <dt>Market</dt><dd>${esc(bot.currency)}${bot.testnet ? ' (testnet)' : ' (mainnet)'}</dd>
    <dt>Strategies</dt><dd>${esc(bot.strategies.join(', '))}</dd>
    <dt>Per-trade margin</dt><dd>${num(bot.max_position_margin)} coin</dd>
    <dt>Portfolio margin</dt><dd>${num(bot.max_portfolio_margin)} coin</dd>
    <dt>Max drawdown</dt><dd>${num(bot.max_drawdown)} coin</dd>`;
  $('live-confirm-input').value = '';
  $('live-go').disabled = true;
  $('live-modal').hidden = false;
  $('live-confirm-input').focus();
}

async function confirmLiveStart() {
  const botId = state.pendingLiveBotId;
  $('live-modal').hidden = true;
  try {
    await api(`/bots/${botId}/start`, { method: 'POST', body: { confirm_live: true } });
    toast('LIVE trading started', 'success');
    await refresh();
  } catch (e) { toast(e.message, 'error'); }
}

async function createBot() {
  try {
    const bot = await api('/bots', { method: 'POST', body: { name: `Bot ${state.bots.length + 1}` } });
    await refresh();
    selectBot(bot.bot_id);
    switchTab('config');
    toast('Bot created — configure it, then start', 'success');
  } catch (e) { toast(e.message, 'error'); }
}

async function saveConfig() {
  const bot = selected();
  if (!bot) return;
  try {
    await api(`/bots/${bot.bot_id}`, { method: 'PUT', body: collectConfig() });
    toast('Configuration saved', 'success');
    await refresh();
  } catch (e) { toast(e.message, 'error'); }
}

async function deleteBot() {
  const bot = selected();
  if (!bot || !confirm(`Delete "${bot.name}"? Its saved positions and risk state stay on disk.`)) return;
  try {
    await api(`/bots/${bot.bot_id}`, { method: 'DELETE' });
    state.selectedId = null;
    toast('Bot deleted', 'success');
    await refresh();
  } catch (e) { toast(e.message, 'error'); }
}

async function openCredentials() {
  $('creds-modal').hidden = false;
  try {
    const { profiles } = await api('/credentials');
    const names = Object.keys(profiles);
    $('creds-list').innerHTML = names.length
      ? names.map((name) => `
          <div class="cred-row">
            <div><strong>${esc(name)}</strong>
              <div class="cred-hint">${esc(profiles[name].api_key_hint || '')} · ${profiles[name].testnet ? 'testnet' : 'mainnet'}</div>
            </div>
            <button class="btn btn-danger-ghost btn-sm" data-del="${esc(name)}">Remove</button>
          </div>`).join('')
      : '<div class="muted">No credential profiles configured.</div>';

    $('creds-list').querySelectorAll('[data-del]').forEach((btn) =>
      btn.addEventListener('click', async () => {
        await api(`/credentials/${btn.dataset.del}`, { method: 'DELETE' });
        openCredentials();
      }));
  } catch (e) { toast(e.message, 'error'); }
}

async function saveCredentials() {
  try {
    await api('/credentials', {
      method: 'POST',
      body: {
        profile: $('cred-profile').value.trim() || 'default',
        api_key: $('cred-key').value.trim(),
        api_secret: $('cred-secret').value.trim(),
        testnet: $('cred-testnet').checked,
      },
    });
    $('cred-key').value = '';
    $('cred-secret').value = '';
    toast('Credentials saved', 'success');
    openCredentials();
  } catch (e) { toast(e.message, 'error'); }
}

/* ── Render / polling ────────────────────────────────────── */

function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('is-active', t.dataset.tab === tab));
  ['overview', 'positions', 'logs', 'config'].forEach((name) => ($(`tab-${name}`).hidden = name !== tab));
  if (tab === 'logs') renderLogs();
  if (tab === 'config') renderConfig();
}

function render() {
  const bot = selected();
  renderBotList();
  renderHeader();

  $('empty-state').hidden = !!bot;
  $('tabs').hidden = !bot;
  if (!bot) {
    ['overview', 'positions', 'logs', 'config'].forEach((n) => ($(`tab-${n}`).hidden = true));
    return;
  }
  switchTab(state.tab);
  renderOverview();
  renderPositions();
}

async function refresh() {
  try {
    const [{ bots }, { bots: statuses }] = await Promise.all([api('/bots'), api('/status')]);
    state.bots = bots.map((b) => ({ ...b, runtime: statuses[b.bot_id] || b.runtime }));
    if (state.selectedId && !state.bots.some((b) => b.bot_id === state.selectedId)) state.selectedId = null;
    render();
  } catch (e) {
    console.error(e);
  }
}

async function init() {
  state.meta = await api('/meta');
  await refresh();

  $('new-bot-btn').addEventListener('click', createBot);
  $('empty-new-btn').addEventListener('click', createBot);
  $('settings-btn').addEventListener('click', openCredentials);
  $('creds-close').addEventListener('click', () => ($('creds-modal').hidden = true));
  $('cred-save').addEventListener('click', saveCredentials);
  $('save-config-btn').addEventListener('click', saveConfig);
  $('delete-bot-btn').addEventListener('click', deleteBot);
  $('log-level-filter').addEventListener('change', renderLogs);

  // Re-ticking Follow has to jump to the bottom straight away. Without this
  // the only thing that ever scrolled was renderLogs(), so on a quiet bot
  // the box just sat where you had scrolled it and Follow looked broken.
  $('log-follow').addEventListener('change', (e) => {
    if (e.target.checked) scrollLogsToBottom();
  });
  $('live-cancel').addEventListener('click', () => ($('live-modal').hidden = true));
  $('live-go').addEventListener('click', confirmLiveStart);
  $('live-confirm-input').addEventListener('input', (e) => ($('live-go').disabled = e.target.value.trim() !== 'LIVE'));

  $('stop-all-btn').addEventListener('click', async () => {
    if (!confirm('Stop every running bot?')) return;

    // Bots only notice a shutdown between chain snapshots, so this request
    // legitimately takes a few seconds. Say so and disable the button,
    // rather than leaving a dead-looking page and inviting a second click.
    const btn = $('stop-all-btn');
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Stopping…';
    toast('Stopping all bots — this can take a few seconds');
    try {
      await api('/stop-all', { method: 'POST', body: {} });
      toast('All bots stopped', 'success');
    } catch (e) {
      toast(e.message, 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = label;
      refresh();
    }
  });

  document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => switchTab(t.dataset.tab)));

  setInterval(refresh, 2000);
  setInterval(refreshLogs, 1000);
}

init().catch((e) => toast(`Failed to start: ${e.message}`, 'error'));
