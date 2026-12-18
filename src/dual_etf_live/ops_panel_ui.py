"""Self-contained operations panel. All dynamic API content is rendered as text."""

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="csrf-token" content="{{ csrf }}">
<title>双策略 ETF · 交易运维台</title>
<style nonce="{{ nonce }}">
:root {
  color-scheme:dark; --bg:#0a101a; --panel:#111c2b; --line:#28374b; --text:#edf3fc;
  --muted:#a0b1c7; --mint:#67e6c0; --blue:#93c6ff; --amber:#ffd282; --red:#ff9b9d;
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; background:var(--bg); color:var(--text);
}
* {box-sizing:border-box}
[hidden] {display:none!important}
body,h1,h2,p,dl,dd,pre {margin:0}
body {background:radial-gradient(ellipse at 25% 0,#142637 0,transparent 40rem)}
header {background:#0d1622; border-bottom:1px solid var(--line)}
.wrap {width:min(1140px,92%); margin:auto}
.row,.actions,.heading,.brand {display:flex; align-items:center; gap:10px; flex-wrap:wrap}
.row,.heading {justify-content:space-between}
header .row {padding:15px 0; gap:8px 14px}
.brand {font-size:17px; font-weight:700; letter-spacing:.03em}
.brand svg {width:30px; height:30px}
.identity {font-size:13px; color:var(--muted); overflow-wrap:anywhere}
nav {display:flex; gap:20px; overflow-x:auto; white-space:nowrap; font-weight:500}
nav a {color:var(--muted); text-decoration:none; padding:12px 0; border-bottom:2px solid transparent}
nav a:hover,nav a:focus-visible {color:var(--mint); border-color:currentColor}
main {padding:22px 0 56px; display:grid; gap:16px; grid-template-columns:minmax(0,1fr)}
.heading {margin-bottom:16px}
h1 {font-size:24px; letter-spacing:.03em}
h2,summary {font-size:17px; font-weight:650}
p,dt,.note {color:var(--muted); font-size:13px; overflow-wrap:anywhere}
p+p,.actions,.message:not(:empty) {margin-top:12px}
.message {overflow-wrap:anywhere; font-size:13px; color:var(--blue)}
[data-tone=good] {color:var(--mint)}
[data-tone=warn] {color:var(--amber)}
[data-tone=bad] {color:var(--red)}
.badge,.tag {display:inline-flex; align-items:center; gap:7px; padding:3px 10px; border-radius:20px;
  font-size:12px; font-weight:600; background:#203249; color:var(--blue)}
.badge:before {content:""; display:block; width:7px; height:7px; border-radius:50%; background:currentColor}
.badge[data-tone=good] {background:#12352f; color:var(--mint)}
.badge[data-tone=warn] {background:#3b3020; color:var(--amber)}
.badge[data-tone=bad] {background:#412533; color:var(--red)}
section,details,dialog {background:var(--panel); border:1px solid var(--line); border-radius:16px;
  padding:18px; min-width:0; scroll-margin-top:16px; box-shadow:0 6px 18px #0001}
section:target,details:target {border-color:#458677}
#strategy {background:linear-gradient(115deg,#152f39 0%,#132434 55%,var(--panel)); border-color:#294654}
.value {font-size:clamp(24px,6vw,32px); font-weight:650; letter-spacing:-.02em; overflow-wrap:anywhere}
.stats {display:grid; gap:12px; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); margin-bottom:18px}
dd {font-size:16px; font-weight:600; overflow-wrap:anywhere}
.facts {display:grid; grid-template-columns:auto 1fr; align-items:baseline; gap:8px 16px;
  padding:14px 0; margin-top:12px; border-block:1px solid var(--line)}
.facts dd {text-align:right; font-size:14px; font-weight:500}
progress {display:block; width:100%; height:7px; margin:12px 0; border:none; border-radius:8px;
  overflow:hidden; background:#28384c; accent-color:currentColor; color:var(--blue)}
progress::-webkit-progress-bar {background:#28384c}
progress::-webkit-progress-value {background:currentColor; border-radius:8px}
progress::-moz-progress-bar {background:currentColor}
button,select,input,.button {font:inherit; color:inherit; background:#1c2a3e; border:1px solid #364860;
  padding:9px 14px; border-radius:9px; min-height:44px; max-width:100%}
button,select,.button,summary {cursor:pointer}
button,.button {display:inline-flex; align-items:center; justify-content:center; gap:6px; font-weight:600; text-decoration:none}
button:hover:not(:disabled),select:hover,.button:hover {filter:brightness(1.2)}
button:disabled,select:disabled {cursor:not-allowed; opacity:.52}
button.primary,.button {background:var(--mint); border-color:transparent; color:#09251f}
button.risk {color:var(--amber); border-color:#765835; background:#382d20}
:focus-visible {outline:3px solid var(--blue); outline-offset:3px}
.actions>* {flex:1 1 auto}
#auth-flow {border-top:1px solid var(--line); margin-top:16px; padding-top:16px}
label {display:block; margin:14px 0 6px}
input {font-size:16px; width:100%; background:var(--bg)}
.scroll,pre {overflow:auto; max-height:360px; overscroll-behavior:contain}
table {width:100%; border-collapse:collapse; white-space:nowrap; text-align:left; font-size:13px}
th,td {padding:11px 14px; border-bottom:1px solid var(--line)}
th {position:sticky; top:0; color:var(--muted); background:#192638; font-weight:500}
td:first-child {font-weight:600}
tbody tr:hover {background:#162334}
.num {text-align:right}
.empty {padding:24px 0; text-align:center; color:var(--muted)}
pre {background:#09111d; color:#c5d7eb; margin-top:14px; padding:14px; border-radius:8px;
  font:13px/1.65 ui-monospace,SFMono-Regular,Consolas,monospace; white-space:pre-wrap; overflow-wrap:anywhere}
pre:empty {display:none}
dialog {width:min(92%,430px); color:var(--text); padding:24px}
dialog::backdrop {background:#02060dcc}
dialog p {font-size:15px; margin-top:12px}
dialog .actions {margin-top:24px}
@media(min-width:680px) {
  .identity {margin-left:auto}
  nav {gap:32px}
  main {padding-top:32px; gap:20px}
  section,details {padding:24px}
  .actions>* {flex:0 1 auto}
  .stats {grid-template-columns:repeat(3,minmax(0,1fr))}
}
@media(min-width:880px) {
  main {grid-template-columns:minmax(0,1.12fr) minmax(0,1fr)}
  .wide {grid-column:1/-1}
  #strategy,#reauth {display:flex; flex-direction:column}
  #strategy>.actions,#auth-options {margin-top:auto; padding-top:16px}
}
</style>
</head>
<body>
<header>
  <div class="wrap">
    <div class="row">
      <div class="brand">
        <svg viewBox="0 0 32 32" fill="none" aria-hidden="true">
          <path d="M2 26 12 6h8L10 26Z" fill="#67e6c0"/>
          <path d="M14 26 24 6h6L20 26Z" fill="#93c6ff"/>
        </svg>双策略 ETF
      </div>
      <span class="badge" id="mode">读取中</span>
      <span class="identity">{{ email }}</span>
    </div>
    <nav aria-label="面板导航">
      <a href="#overview">总览</a><a href="#reauth">授权</a><a href="#account">账户</a>
      <a href="#ledger">执行记录</a><a href="#check">检查</a><a href="#logs">日志</a>
    </nav>
  </div>
</header>
<main class="wrap" id="overview">
  <div class="wide">
    <div class="row">
      <div><h1>交易运维台</h1><p id="updated">正在读取策略状态…</p></div>
      <button id="refresh" type="button">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <path d="M14 2v4h-4M14 6a6 6 0 1 0 0 4"/>
        </svg>刷新总览
      </button>
    </div>
    <div class="message" role="alert" id="overview-error"></div>
    <noscript>请启用 JavaScript 后使用运维台。</noscript>
  </div>
  <section id="strategy">
    <div class="heading"><h2>策略配置</h2><span class="tag">USD</span></div>
    <p>策略预算（非账户余额）</p><div class="value" id="capital">—</div>
    <dl class="facts">
      <dt>执行时点</dt><dd id="timing">—</dd>
      <dt>托管标的</dt><dd id="tickers">—</dd>
      <dt>标的映射</dt><dd id="mapping">—</dd>
    </dl>
    <div class="actions"><button type="button" id="switch" disabled>切换模式</button><span id="mode-note" class="note"></span></div>
    <div class="message" role="status" id="switch-result"></div>
  </section>
  <section id="reauth">
    <div class="heading"><h2>嘉信授权</h2><span class="badge" id="health">读取中</span></div>
    <p>剩余有效时间</p>
    <div class="value" id="remaining">—</div>
    <progress id="lifetime" max="604800" value="0" aria-label="七天授权剩余时间"></progress>
    <p>到期时间（北京）<br><strong id="expires">—</strong></p>
    <div class="actions" id="auth-options">
      <button type="button" class="primary" id="manual" disabled>手动授权</button>
      <button type="button" id="auto" hidden>自动回调授权</button>
    </div>
    <div id="auth-flow" hidden>
      <p id="auth-help"></p>
      <div class="actions">
        <a class="button" id="authorize" rel="noopener noreferrer">前往嘉信授权 ↗</a>
        <button type="button" id="cancel-auth">取消</button>
      </div>
      <div id="paste" hidden>
        <label for="received">粘贴跳转后的完整回调网址</label>
        <input type="password" id="received" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="https://…" aria-describedby="paste-help">
        <p id="paste-help">即使页面无法打开，也可复制地址栏中的网址。请勿分享该网址。</p>
        <div class="actions"><button class="primary" type="button" id="complete" disabled>提交并更新授权</button></div>
      </div>
      <p id="auth-expiry"></p>
    </div>
    <div class="message" id="auth-result" role="status"></div>
  </section>
  <section class="wide" id="account">
    <div class="row">
      <div><h2>账户与策略持仓</h2><p id="account-note">按需读取嘉信账户快照，金额单位为美元。</p></div>
      <button type="button" id="load-account">读取账户</button>
    </div>
    <div class="message" role="status" id="account-result"></div>
    <div id="balances" hidden>
      <dl class="stats">
        <div><dt>账户净值</dt><dd id="net">—</dd></div>
        <div><dt>现金余额</dt><dd id="cash">—</dd></div>
        <div><dt>已结算资金</dt><dd id="settled">—</dd></div>
      </dl>
      <div class="scroll" tabindex="0" role="region" aria-label="当前持仓">
        <table><thead><tr><th>标的</th><th class="num">净持仓</th><th class="num">平均成本</th><th class="num">市值</th></tr></thead>
          <tbody id="positions"></tbody></table>
      </div>
    </div>
  </section>
  <section class="wide" id="ledger">
    <div class="heading"><h2>执行记录</h2><span class="note">按交易日列示</span></div>
    <div class="scroll" tabindex="0" role="region" aria-label="交易执行记录">
      <table><thead><tr><th>日期</th><th>执行状态</th><th>标的</th><th>方向</th><th class="num">已成交</th><th>订单状态</th></tr></thead>
        <tbody id="entries"></tbody></table>
    </div>
  </section>
  <section id="check">
    <div class="heading"><h2>交易检查</h2><span class="tag">只读</span></div>
    <p>本地演练生成计划，嘉信预检调用券商校验。两者均不会下单。</p>
    <div class="actions">
      <button type="button" id="dry-run">本地演练</button>
      <button type="button" id="preview">嘉信预检</button>
    </div>
    <div class="message" id="check-result" role="status"></div>
    <pre id="check-output" tabindex="0"></pre>
  </section>
  <section id="logs">
    <div class="heading"><h2>服务日志</h2></div>
    <div class="actions">
      <select id="unit" aria-label="选择服务">
        <option value="dual-etf-trade.service">交易执行</option>
        <option value="dual-etf-morning.service">早间简报</option>
        <option value="dual-etf-ops.service">运维面板</option>
      </select>
      <button type="button" id="load-logs">读取日志</button>
    </div>
    <div class="message" id="logs-result" role="status"></div>
    <pre id="logs-output" tabindex="0"></pre>
  </section>
  <details class="wide"><summary>定时任务</summary><pre id="timers" tabindex="0"></pre></details>
</main>
<dialog id="confirmation" aria-labelledby="question" aria-describedby="effect schedule">
  <h2 id="question"></h2>
  <p id="effect"></p>
  <p id="schedule" data-tone="warn">变更从下一次定时任务调用起生效，不影响正在运行的任务，也不会撤销或修改已提交的订单。</p>
  <div class="actions">
    <button type="button" id="cancel" autofocus>取消</button>
    <button type="button" id="confirm"></button>
  </div>
</dialog>
<script nonce="{{ nonce }}">
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const clock = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', dateStyle:'short', timeStyle:'medium'});
  const money = new Intl.NumberFormat('en-US', {style:'currency', currency:'USD'});
  const usd = n => Number.isFinite(n) ? money.format(n) : '—';
  const text = (id, value) => { $(id).textContent = value ?? '—'; };
  function message(id, value, tone = '') {
    text(id, value);
    $(id).dataset.tone = tone;
  }
  function disable(ids, busy) {
    for (const id of ids) $(id).disabled = busy;
  }
  function receipt(id, title, notified) {
    message(id, title + (notified ? '，通知已发送。' : '，但通知未送达。'), notified ? 'good' : 'warn');
  }
  async function api(path, body) {
    const options = {method:'GET', credentials:'same-origin', cache:'no-store', redirect:'error',
                     headers:{Accept:'application/json'}};
    if (body !== undefined) {
      options.method = 'POST';
      options.headers['Content-Type'] = 'application/json';
      options.headers['X-CSRF-Token'] = csrf;
      options.body = JSON.stringify(body);
    }
    let response, data;
    try {
      response = await fetch(path, options);
      data = await response.json();
    } catch {
      throw new Error('未收到有效响应，请检查网络或重新登录。');
    }
    if (!response.ok || data?.error) throw new Error(data?.error || `请求失败（${response.status}）`);
    return data;
  }
  function rows(id, values, numericColumns, empty) {
    const body = $(id);
    body.replaceChildren();
    if (!values.length) {
      const cell = body.insertRow().insertCell();
      cell.colSpan = body.closest('table').tHead.rows[0].cells.length;
      cell.className = 'empty';
      cell.textContent = empty;
    }
    for (const valuesRow of values) {
      const row = body.insertRow();
      valuesRow.forEach((value, index) => {
        const cell = row.insertCell();
        if (numericColumns.includes(index)) cell.className = 'num';
        cell.textContent = value ?? '—';
      });
    }
  }

  let enabled = null;
  let tokenDeadline = null;
  let pending = null;
  const secondsLeft = deadline => Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
  function duration(seconds) {
    const days = Math.floor(seconds / 86400);
    const time = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60];
    return (days ? `${days} 天 ` : '') + time.map(n => String(n).padStart(2,'0')).join(':');
  }
  function tick() {
    if (tokenDeadline !== null) {
      const remaining = secondsLeft(tokenDeadline);
      text('remaining', duration(remaining));
      $('lifetime').value = remaining;
      if (!remaining) {
        message('health', '已过期', 'bad');
        $('lifetime').dataset.tone = 'bad';
      }
    }
    if (pending) {
      const seconds = secondsLeft(pending.deadline);
      text('auth-expiry', `本次授权还剩 ${duration(seconds)}`);
      if (!seconds) {
        clearFlow();
        message('auth-result', '本次链接已过期，请重新发起授权。', 'warn');
      }
    }
  }
  function renderToken(token) {
    const status = token?.status?.toUpperCase();
    const valid = status !== 'UNAVAILABLE' && Number.isFinite(token?.remaining_seconds);
    tokenDeadline = valid ? Date.now() + token.remaining_seconds * 1000 : null;
    const tone = status === 'OK' ? 'good' : status === 'WARNING' ? 'warn' : 'bad';
    const labels = {OK:'有效', WARNING:'即将过期', EXPIRED:'已过期', MISSING:'未授权', UNAVAILABLE:'授权不可用', ERROR:'授权异常'};
    message('health', labels[status] || status || '未知', tone);
    text('expires', token?.expires_at_bjt?.replace('T',' ').slice(0,19) || '—');
    text('remaining', '—');
    $('lifetime').dataset.tone = tone;
    $('lifetime').value = 0;
    tick();
  }
  function renderMode(value) {
    enabled = value;
    $('switch').disabled = !!pending || typeof value !== 'boolean';
    $('switch').classList.toggle('risk', value === false);
    if (typeof value !== 'boolean') {
      message('mode', '状态未知', 'warn');
      text('switch', '切换模式');
      text('mode-note', '请刷新后确认当前模式');
      return;
    }
    message('mode', value ? '实盘交易' : '预览模式', value ? 'warn' : '');
    text('mode-note', value ? '定时任务可提交真实订单' : '定时任务仅预览，不下单');
    text('switch', value ? '关闭实盘' : '开启实盘');
  }
  async function refresh() {
    disable(['refresh','switch','manual','auto'], true);
    text('overview-error', '');
    text('updated', '正在刷新…');
    try {
      const data = await api('/api/overview');
      text('capital', usd(data.capital_usd));
      const timing = {next_open:'下一交易日开盘', close_same_day:'当日收盘'};
      text('timing', timing[data.timing] || data.timing);
      text('tickers', data.managed_tickers.join(' · ') || '无');
      text('mapping', Object.entries(data.symbol_map).map(([a,b]) => `${a} → ${b}`).join(' · ') || '使用原标的');
      const ledger = data.ledger.flatMap(day => (day.orders.length ? day.orders : [{}]).map(order => [
        day.date, day.status, order.ticker, order.action, order.filled, order.status
      ]));
      rows('entries', ledger, [4], '暂无执行记录');
      text('timers', data.timers || '暂无定时任务信息');
      renderToken(data.token);
      renderMode(data.enabled);
      $('auto').hidden = data.auto_callback !== true;
      disable(['manual','auto'], false);
      text('updated', `更新于 ${clock.format(new Date())} · 北京时间`);
    } catch (error) {
      renderMode(null);
      text('updated', '刷新失败 · 已显示的数据可能过期');
      message('overview-error', error.message, 'bad');
    } finally {
      $('refresh').disabled = false;
    }
  }

  const dialog = $('confirmation');
  $('switch').addEventListener('click', () => {
    if (typeof enabled !== 'boolean') return;
    const action = enabled ? '关闭实盘' : '开启实盘';
    text('question', `确认${action}？`);
    text('effect', enabled ? '将切换为预览模式，不再提交新订单。' :
      `将允许策略以 ${$('capital').textContent} 的预算提交真实订单，可能产生实际亏损。`);
    text('confirm', `确认${action}`);
    $('confirm').className = enabled ? 'primary' : 'risk';
    dialog.showModal();
  });
  $('cancel').addEventListener('click', () => dialog.close());
  $('confirm').addEventListener('click', async () => {
    const target = !enabled;
    dialog.close();
    disable(['switch','refresh','manual','auto'], true);
    message('switch-result', '正在保存模式…');
    try {
      const result = await api('/api/live-switch', {enabled:target, confirm:true});
      if (result.enabled !== target) throw new Error('返回的模式与请求不符。');
      renderMode(result.enabled);
      receipt('switch-result', target ? '已开启实盘' : '已切换至预览', result.notified);
    } catch (error) {
      renderMode(null);
      message('switch-result', `${error.message} 请刷新总览核实结果。`, 'bad');
    } finally {
      disable(['refresh','manual','auto'], false);
    }
  });

  // Keep OAuth state only for the active exchange; never navigate to pasted input.
  function clearFlow() {
    pending = null;
    $('received').value = '';
    $('authorize').removeAttribute('href');
    $('auth-flow').hidden = true;
    $('auth-options').hidden = false;
    $('switch').disabled = typeof enabled !== 'boolean';
    $('refresh').disabled = false;
    $('complete').disabled = true;
  }
  async function start(mode) {
    if (mode === 'auto' && $('auto').hidden) return;
    disable(['manual','auto','refresh','switch'], true);
    message('auth-result', '正在生成授权链接…');
    try {
      const flow = await api('/api/reauth/start', {mode});
      const link = new URL(flow.authorization_url);
      if (link.protocol !== 'https:' || link.username || link.password || flow.mode !== mode ||
          !flow.state || !Number.isFinite(flow.expires_in_seconds) || flow.expires_in_seconds <= 0) {
        throw new Error('授权链接无效，请重新发起。');
      }
      pending = {state:flow.state, deadline:Date.now() + flow.expires_in_seconds * 1000};
      const manual = mode === 'manual';
      $('authorize').href = link.href;
      $('authorize').target = manual ? '_blank' : '_self';
      $('auth-options').hidden = true;
      $('auth-flow').hidden = false;
      $('paste').hidden = !manual;
      text('auth-help', manual ? `在新标签页完成授权，确认跳转地址以 ${flow.callback_url} 开头后返回此页。` :
        '完成嘉信授权后，浏览器将自动返回运维台。');
      text('auth-result', '');
      tick();
      $('authorize').focus();
    } catch (error) {
      clearFlow();
      message('auth-result', error.message, 'bad');
    } finally {
      disable(['manual','auto'], false);
      $('refresh').disabled = !!pending;
      $('switch').disabled = !!pending || typeof enabled !== 'boolean';
    }
  }
  $('manual').addEventListener('click', () => start('manual'));
  $('auto').addEventListener('click', () => start('auto'));
  $('cancel-auth').addEventListener('click', clearFlow);
  $('received').addEventListener('input', () => { $('complete').disabled = !$('received').value.trim(); });
  $('complete').addEventListener('click', async () => {
    tick();
    if (!pending || $('paste').hidden) return;
    const payload = {received_url:$('received').value.trim(), state:pending.state};
    clearFlow();
    disable(['manual','auto','refresh','switch'], true);
    message('auth-result', '正在验证回调…');
    try {
      const result = await api('/api/reauth/complete', payload);
      renderToken(result.token);
      receipt('auth-result', '授权已更新', result.notified);
    } catch (error) {
      message('auth-result', `${error.message} 请刷新核实授权状态。`, 'bad');
    } finally {
      disable(['manual','auto','refresh'], false);
      $('switch').disabled = typeof enabled !== 'boolean';
    }
  });
  window.addEventListener('pagehide', clearFlow);
  if (new URLSearchParams(location.search).get('reauth') === 'ok') {
    message('auth-result', '自动授权已返回，请核对授权有效期。', 'good');
    history.replaceState(null, '', location.pathname + '#reauth');
    $('reauth').scrollIntoView();
  }

  $('load-account').addEventListener('click', async () => {
    $('load-account').disabled = true;
    $('balances').hidden = true;
    message('account-result', '正在读取账户…');
    try {
      const data = await api('/api/account');
      text('net', usd(data.liquidation_value));
      text('cash', usd(data.cash_balance));
      text('settled', usd(data.settled_funds));
      rows('positions', data.positions.map(p => [p.symbol, p.net_quantity, usd(p.average_price), usd(p.market_value)]),
           [1,2,3], '当前无策略持仓');
      text('account-note', `账户 ${data.account_number_masked} · ${clock.format(new Date())} 北京时间 · USD`);
      text('account-result', '');
      text('load-account', '刷新账户');
      $('balances').hidden = false;
    } catch (error) {
      message('account-result', error.message, 'bad');
    } finally {
      $('load-account').disabled = false;
    }
  });
  async function readOutput(kind, controls, path, body) {
    const status = `${kind}-result`;
    const output = `${kind}-output`;
    disable(controls, true);
    text(output, '');
    const label = body ? $(body.mode).textContent : '日志读取';
    message(status, `${label}中…`);
    try {
      const result = await api(path, body);
      text(output, result.output || '无输出');
      if (result.ok === false) message(status, `${label}未通过`, 'bad');
      else message(status, `${label}完成`, 'good');
    } catch (error) {
      message(status, error.message, 'bad');
    } finally {
      disable(controls, false);
    }
  }
  const checks = ['dry-run','preview'];
  for (const mode of checks) {
    $(mode).addEventListener('click', () => readOutput('check', checks, '/api/run-check', {mode}));
  }
  $('unit').addEventListener('change', () => {
    text('logs-output', '');
    text('logs-result', '');
  });
  $('load-logs').addEventListener('click', () => {
    readOutput('logs', ['load-logs','unit'], `/api/logs?unit=${encodeURIComponent($('unit').value)}`);
  });
  $('refresh').addEventListener('click', refresh);
  setInterval(tick, 1000);
  refresh();
})();
</script>
</body>
</html>
"""
