"""Self-contained operations panel. All dynamic API content is rendered as text."""

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="csrf-token" content="{{ csrf }}">
<title>双策略 ETF · 交易运维台</title>
<script nonce="{{ nonce }}">
(() => {
  let theme;
  try { theme = localStorage.getItem('ops-theme'); } catch {}
  document.documentElement.dataset.theme = ['dark','light'].includes(theme) ? theme :
    (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
})();
</script>
<style nonce="{{ nonce }}">
 :root, :root[data-theme=dark] {
  color-scheme:dark; --bg:#0a101a; --panel:#111c2b; --line:#2b394b; --text:#edf3fc;
  --muted:#a6b6ca; --mint:#67e6c0; --blue:#93c6ff; --amber:#ffd282; --red:#ff9b9d;
  --gain:#67e6a7; --loss:#ff909b; --soft:#192638; --ink:#062720; --hero:#153139;
  --shadow:#0002; --veil:#02060dbb; --cash:#889cb5; --code:#09111d;
}
:root[data-theme=light] {
  color-scheme:light; --bg:#f4f6fa; --panel:#fff; --line:#dce3ee; --text:#122338;
  --muted:#52657d; --mint:#006c61; --blue:#245daa; --amber:#905000; --red:#b82535;
  --gain:#087344; --loss:#be243c; --soft:#eef3f9; --ink:#fff; --hero:#e3f5f1;
  --shadow:#18447709; --veil:#0e203969; --cash:#8294ad; --code:#f1f5fa;
}
:root {
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; background:var(--bg); color:var(--text);
}
* {box-sizing:border-box}
[hidden] {display:none!important}
body,h1,h2,p,dl,dd,pre {margin:0}
header {position:sticky; top:0; z-index:5; background:var(--panel); border-bottom:1px solid var(--line)}
.wrap {width:min(1140px,92%); margin:auto}
.row,.actions,.heading,.brand {display:flex; align-items:center; gap:10px; flex-wrap:wrap}
.row,.heading {justify-content:space-between}
header .row {padding:15px 0; gap:8px 14px}
.brand {font-size:17px; font-weight:700; letter-spacing:.03em}
.brand svg {width:30px; height:30px}
.identity {font-size:13px; color:var(--muted); overflow-wrap:anywhere}
nav {display:flex; gap:22px; white-space:nowrap}
nav button {padding:9px 0; background:none; color:var(--muted); border:none; border-radius:0; border-bottom:3px solid transparent}
nav button[aria-selected=true] {color:var(--mint); border-color:currentColor}
.view,.stack {display:grid; gap:18px; grid-template-columns:minmax(0,1fr)}
main {padding:26px 0 64px}
.heading {margin-bottom:16px}
h1 {font-size:24px; letter-spacing:.03em}
h2,summary {font-size:17px; font-weight:650}
p,dt,.note {color:var(--muted); font-size:13px; overflow-wrap:anywhere}
p+p,.actions,.message:not(:empty) {margin-top:12px}
.message {overflow-wrap:anywhere; font-size:13px; color:var(--blue)}
.badge,.tag {display:inline-flex; align-items:center; gap:7px; padding:3px 10px; border-radius:20px;
  font-size:12px; font-weight:600; background:var(--soft); color:var(--blue)}
.badge:before {content:""; display:block; width:7px; height:7px; border-radius:50%; background:currentColor}
[data-tone=good] {color:var(--mint)}
[data-tone=warn] {color:var(--amber)}
[data-tone=bad] {color:var(--red)}
section,dialog {background:var(--panel); border:1px solid var(--line); border-radius:16px;
  padding:18px; min-width:0; scroll-margin-top:148px; box-shadow:0 6px 18px var(--shadow)}
#strategy-config {background:linear-gradient(110deg,var(--hero),var(--panel) 68%)}
.value {font-size:clamp(24px,6vw,32px); font-weight:650; letter-spacing:-.02em; overflow-wrap:anywhere}
.stats {display:grid; gap:12px; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); margin-bottom:18px}
dd {font-size:16px; font-weight:600; overflow-wrap:anywhere}
.facts {display:grid; grid-template-columns:auto 1fr; align-items:baseline; gap:8px 16px;
  padding:14px 0; margin-top:12px; border-block:1px solid var(--line)}
.facts dd {text-align:right; font-size:14px; font-weight:500}
progress {display:block; width:100%; height:7px; margin:12px 0; border:none; border-radius:8px;
  overflow:hidden; background:var(--line); accent-color:currentColor; color:var(--blue)}
progress::-webkit-progress-bar {background:var(--line)}
progress::-webkit-progress-value {background:currentColor; border-radius:8px}
progress::-moz-progress-bar {background:currentColor}
button,select,input,.button {font:inherit; color:inherit; background:var(--soft); border:1px solid var(--line);
  padding:9px 14px; border-radius:9px; min-height:44px; max-width:100%}
button,select,.button,summary {cursor:pointer}
button,.button {display:inline-flex; align-items:center; justify-content:center; gap:6px; font-weight:600; text-decoration:none}
button:hover:not(:disabled),select:hover,.button:hover {border-color:var(--mint)}
button:disabled,select:disabled {cursor:not-allowed; opacity:.52}
button.primary,.button {background:var(--mint); border-color:transparent; color:var(--ink)}
button.risk {color:var(--amber); border-color:var(--amber); background:var(--soft)}
:focus-visible {outline:3px solid var(--blue); outline-offset:3px}
.actions>* {flex:1 1 auto}
#auth-flow {border-top:1px solid var(--line); margin-top:16px; padding-top:16px}
label {display:block; margin:14px 0 6px}
input {font-size:16px; width:100%; background:var(--bg)}
.scroll,pre {overflow:auto; max-height:360px; overscroll-behavior:contain}
table {width:100%; border-collapse:collapse; white-space:nowrap; text-align:left; font-size:13px}
th,td {padding:11px 14px; border-bottom:1px solid var(--line)}
th {position:sticky; top:0; color:var(--muted); background:var(--soft); font-weight:500}
td:first-child {font-weight:600}
tbody tr:hover {background:var(--soft)}
.num {text-align:right}
.empty {padding:24px 0; text-align:center; color:var(--muted)}
pre {background:var(--code); color:var(--text); margin-top:14px; padding:14px; border-radius:8px;
  font:13px/1.65 ui-monospace,SFMono-Regular,Consolas,monospace; white-space:pre-wrap; overflow-wrap:anywhere}
pre:empty {display:none}
dialog {width:min(92%,430px); color:var(--text); padding:24px}
dialog::backdrop {background:var(--veil)}
dialog p {font-size:15px; margin-top:12px}
dialog .actions {margin-top:24px}
#theme {padding:8px; margin-left:auto; min-width:42px}
#theme svg {width:20px; height:20px; fill:none; stroke:currentColor; stroke-width:1.7; stroke-linecap:round}
[data-theme=light] .sun,[data-theme=dark] .moon {display:none}
.small,small {display:block; color:var(--muted); font-size:12px; font-weight:400}
.gain {color:var(--gain)} .loss {color:var(--loss)}
.notice {background:var(--soft); color:var(--amber); padding:12px 16px; border-radius:10px; margin-bottom:14px}
a {color:var(--blue)}
summary {font-size:15px; padding:12px 0}
details, #mode-note {margin-top:12px; border-top:1px solid var(--line)}
#mode-note {padding-top:12px}
.danger {border:1px dashed var(--red)} .danger summary {color:var(--red)}
#ack {width:18px; min-height:18px; vertical-align:middle}
#timers {scroll-margin-top:150px}
.stats {gap:16px; grid-template-columns:repeat(2,minmax(0,1fr)); margin:16px 0}
.stats dd {font-size:clamp(17px,2vw,23px); letter-spacing:-.02em}
.statline {margin:14px 0; gap:8px; display:flex; flex-wrap:wrap; align-items:center}
.statline button {border-radius:18px; font-size:13px; padding:5px 12px; min-height:36px}
[aria-pressed=true] {color:var(--mint); border-color:var(--mint)}
#search {width:190px; font-size:14px}
#allocation svg,.meter {display:block; width:100%; height:9px; border-radius:5px; overflow:hidden}
.meter {width:78px; height:5px; margin:5px 0 0 auto}
.track {fill:var(--line)} .ext {color:var(--mint)} .managed {color:var(--blue)} .cash {color:var(--cash)}
rect:not(.track) {fill:currentColor}
.ranks {margin:18px 0; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px}
.ranks .row {padding:8px 0; border-bottom:1px solid var(--line); overflow-wrap:anywhere}
.ranks strong {font-size:13px}
.scroll {margin:14px 0; border:1px solid var(--line); border-radius:10px}
.scroll tr:last-child td {border:0}
.name {max-width:200px; white-space:normal; overflow-wrap:anywhere}
#overview-error:not(:empty) {margin-bottom:14px}
@media(min-width:680px) {
  .actions>* {flex:0 1 auto} nav {gap:34px}
  .stats {grid-template-columns:repeat(4,minmax(0,1fr))}
  section {padding:24px}
  #strategy-config {display:grid; grid-template-columns:1fr 1.65fr; align-items:center; gap:28px}
  .facts {margin:0; border:0; padding:0 0 0 24px; border-left:1px solid var(--line)}
}
#shadow-chart svg {display:block; width:100%; margin:12px 0}
#shadow-chart .p1 {stroke:var(--mint)}
#shadow-chart .tilt {stroke:var(--amber); stroke-dasharray:6 4}
#shadow-compare .tilt {color:var(--amber)}
#attr-ranges {margin:0}
#attr-ranges [aria-pressed=true] {background:var(--mint); color:var(--ink)}
#attr-include-closed {width:16px; min-height:16px; vertical-align:middle; accent-color:var(--mint)}
#attr-data label {margin:0; font-size:13px}
#attr-chart svg {width:100%; height:155px; display:block; margin:10px 0}
.axis {stroke:var(--muted); stroke-width:.7}
.bar-gain {color:var(--gain)} .bar-loss {color:var(--loss)}
#attr-chart rect {opacity:.68}
.cum-line {stroke:var(--blue); fill:none; stroke-width:2; stroke-linejoin:round; vector-effect:non-scaling-stroke}
.cum-dot {fill:var(--blue)} .chart-label {fill:var(--muted); font-size:12px}
#attr-notes {margin-top:8px; color:var(--amber)}
.ranks .meter {margin:0; width:100%} .ranks>div {min-width:0}
.ranks .row {gap:2px 10px} .ranks .row>span {overflow-wrap:anywhere; min-width:0}
@media(max-width:540px) {.ranks {grid-template-columns:minmax(0,1fr)} #attr-chart svg {height:auto}}
@media(max-width:679px) {
  .identity {display:none} .brand {font-size:15px} .brand svg {width:22px}
  header .row {gap:5px; padding:8px 0} .badge {padding:3px 6px; font-size:11px}
  nav {justify-content:space-between; flex-wrap:wrap; gap:6px} h1 {font-size:21px}
  .wrap {width:94%} section {padding:15px} .view,.stack {gap:12px}
  #header-auth {order:4} #theme {order:5}
  #search {width:100%} .statline {gap:6px} .ranks {gap:10px}
  button,select {padding:8px 10px} #theme {min-width:36px; padding:6px}
}
</style>
</head>
<body>
<header>
  <div class="wrap">
    <div class="row">
      <div class="brand">
        <svg viewBox="0 0 32 32" fill="none" aria-hidden="true">
          <path d="M2 26 12 6h8L10 26Z" fill="var(--mint)"/>
          <path d="M14 26 24 6h6L20 26Z" fill="var(--blue)"/>
        </svg>双策略 ETF
      </div>
      <span class="badge" id="mode">读取中</span>
      <span class="badge" id="header-auth">授权状态</span>
      <button id="theme" aria-label="切换浅色或深色主题">
        <svg viewBox="0 0 24 24" class="sun" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/></svg>
        <svg viewBox="0 0 24 24" class="moon" aria-hidden="true"><path d="M21 14A9 9 0 0 1 10 3a9 9 0 1 0 11 11Z"/></svg>
      </button>
      <span class="identity">{{ email }}</span>
    </div>
    <nav role="tablist" aria-label="面板导航">
      <button role="tab" id="tab-strategy" aria-controls="view-strategy" aria-selected="true">我的策略</button>
      <button role="tab" id="tab-external" aria-controls="view-external" aria-selected="false">策略外持仓</button>
      <button role="tab" id="tab-ai-event" aria-controls="view-ai-event" aria-selected="false">AI 短线交易</button>
      <button role="tab" id="tab-ops" aria-controls="view-ops" aria-selected="false">运维与设置</button>
    </nav>
  </div>
</header>
<main class="wrap">
  <div class="notice" id="warning" hidden><span id="warning-text"></span>　<a href="#reauth">前往运维页续签 →</a></div>
  <div class="message" role="alert" id="overview-error"></div>
  <noscript>请启用 JavaScript 后使用运维台。</noscript>
  <div class="view" id="view-strategy" role="tabpanel" aria-labelledby="tab-strategy">
    <div class="row">
      <div><h1>我的策略</h1><p id="updated">正在读取策略状态…</p></div>
      <button id="refresh" type="button">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <path d="M14 2v4h-4M14 6a6 6 0 1 0 0 4"/>
        </svg>刷新总览
      </button>
    </div>
  <section id="strategy-config">
    <div><p>策略预算 · USD（非账户余额）</p><div class="value" id="capital">—</div>
      <strong id="mode-note" class="small"></strong><p>实盘开关与授权续签位于「运维与设置」。</p></div>
    <dl class="facts">
      <dt>执行时点</dt><dd id="timing">—</dd>
      <dt>托管标的</dt><dd id="tickers">—</dd>
      <dt>标的映射</dt><dd id="mapping">—</dd>
    </dl>
  </section>
  <section class="wide" id="account">
    <div class="row">
      <div><h2>账户与策略持仓</h2><p id="account-note">按需读取嘉信账户快照，金额单位为美元。</p></div>
      <button type="button" id="load-account">读取策略实仓</button>
    </div>
    <div class="message" role="status" id="account-result"></div>
    <div id="balances" hidden>
      <dl class="stats">
        <div><dt>账户净值</dt><dd id="net">—</dd></div>
        <div><dt>策略持仓市值</dt><dd id="strategy-value">—</dd></div>
        <div><dt>现金余额</dt><dd id="cash">—</dd></div>
        <div><dt>已结算资金</dt><dd id="settled">—</dd></div>
      </dl>
      <div class="scroll" tabindex="0" role="region" aria-label="当前持仓">
        <table><thead><tr><th>标的</th><th class="num">净持仓</th><th class="num">现价 / 均价</th><th class="num">市值 / 成本</th><th class="num">浮动盈亏</th></tr></thead>
          <tbody id="positions"></tbody></table>
      </div>
    </div>
  </section>
  <section class="wide" id="ledger">
    <div class="heading"><h2>策略执行记录</h2><span class="note">最近 30 个执行日</span></div>
    <div class="scroll" tabindex="0" role="region" aria-label="交易执行记录">
      <table><thead><tr><th>日期</th><th>执行状态</th><th>标的</th><th>方向</th><th class="num">已成交</th><th>订单状态</th></tr></thead>
        <tbody id="entries"></tbody></table>
    </div>
  </section>
  <section class="wide" id="shadow-compare">
    <div class="heading"><h2>方案 B 影子对比</h2><span class="tag">仅观察 · 不下单</span></div>
    <p>B0 按当前配置运行。P1 在正常期用一半闲置资金增强 QQQ，受独立风控与波动率限制。Tilt 在正常期改用 25% IBS / 75% Flagship。全局防御时两者均回到 B0。</p>
    <div class="statline" id="shadow-ranges">
      <button data-range="1m" aria-pressed="false">近 1 月</button>
      <button data-range="3m" aria-pressed="true">近 3 月</button>
      <button data-range="6m" aria-pressed="false">近半年</button>
      <button data-range="1y" aria-pressed="false">近 1 年</button>
      <button id="load-shadow">读取影子对比</button>
    </div>
    <div class="message" id="shadow-result" role="status">按需读取公开行情，以最近已确认的美股收盘为准。</div>
    <div id="shadow-data" hidden>
      <dl class="stats" id="shadow-stats"></dl>
      <p id="shadow-budget"></p>
      <div class="message" id="shadow-buyability"></div>
      <div id="shadow-table"></div>
      <p class="note">整股为按映射标的收盘价向下取整的目标，不是账户持仓或买卖指令；未应用交易门槛。剩余现金含缓冲。</p>
      <div class="statline"><strong>理论累计收益</strong><span class="managed">━ B0 当前</span><span class="ext">━ P1 方案 B</span><span class="tilt">┄ Tilt 对照</span></div>
      <div id="shadow-chart"></div>
      <div id="shadow-perf"></div>
      <p class="note">按前一日目标权重和信号 ETF 复权收盘价模拟，不含现金缓冲、整股取整、交易成本、滑点与税费。不是尾盘实际成交或账户收益，不改变 B0 实盘执行。</p>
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
  </div>
  <div class="view" id="view-external" role="tabpanel" aria-labelledby="tab-external" hidden>
    <div class="row">
      <div><h1>策略外持仓</h1><p>同一嘉信账户 · 只读 · USD。按当前托管代码划分，同代码的手动持仓也归入策略。</p></div>
      <button class="primary" id="sync">同步账户持仓</button>
    </div>
    <div id="sync-result" role="status" class="message">同步后查看资产分布、持仓明细和盈亏贡献。</div>
    <div class="stack" id="portfolio" hidden>
      <section>
        <div class="notice" id="reservation" hidden></div><p id="etf-notice" hidden>检测到策略外 ETF，请核对是否与策略敞口重叠。</p>
        <div class="row"><h2>账户资产分布</h2><span id="account-id" class="note"></span></div>
        <dl class="stats" id="portfolio-stats"></dl>
        <div id="allocation"></div><div id="legend" class="statline"></div>
        <p>市值与浮动盈亏按嘉信实时估值统计。买单占款仅估计近 60 天提交的委托。</p>
      </section>
      <section>
        <div class="row"><h2>策略外持仓明细</h2><div class="row">
          <input id="search" type="search" placeholder="搜索代码或名称" aria-label="搜索代码或名称">
          <select id="sort" aria-label="持仓排序"><option value="market_value">按市值</option><option value="open_pl">按浮盈额</option>
            <option value="open_pl_pct">按浮盈率</option><option value="weight_external_pct">按占比</option></select>
        </div></div>
        <div class="statline" id="filters"></div><div id="holdings"></div>
        <p>浮盈优先用嘉信未实现盈亏，缺失时按市值与平均成本估算，期权按标准每张 100 股。现价优先按嘉信持仓市值折算（含盘前/盘后及夜盘估值），缺失时回退实时行情。集中度和策略外占比按绝对市值计算，缺失值显示为 —。</p>
      </section>
      <section id="attribution-card">
        <div class="row"><h2>累积盈亏贡献与集中度</h2>
          <div class="statline" id="attr-ranges" role="group" aria-label="盈亏统计区间">
            <button data-range="1w">近 1 周</button><button data-range="1m" aria-pressed="true">近 1 月</button>
            <button data-range="3m">近 3 月</button><button data-range="6m">近半年</button>
            <button data-range="inception" title="最长 720 天">开仓以来</button><button id="attr-refresh">刷新</button>
          </div>
        </div>
        <div id="attr-result" role="status" class="message"></div>
        <div id="attr-data" hidden>
          <dl class="stats" id="attr-stats"></dl>
          <p id="heavy" data-tone="warn"></p>
          <div id="attr-chart"></div>
          <div class="row"><p><span class="gain">■</span><span class="loss">■</span> 每日盈亏　<span class="managed">━ 累积盈亏</span> · USD</p><small id="attr-dates"></small></div>
          <p id="attr-notes"></p>
          <div class="ranks"><div><strong class="gain">盈利贡献前三</strong><div id="gainers"></div></div>
            <div><strong class="loss">亏损拖累前三</strong><div id="losers"></div></div></div>
          <div class="row"><strong>分标的区间归因</strong><div class="row">
            <label><input type="checkbox" id="attr-include-closed" checked> 包含已清仓标的</label>
            <select id="attr-sort" aria-label="归因排序"><option value="period_pnl">按累积盈亏</option>
              <option value="return_pct">按区间收益率</option><option value="contribution_pct">按组合贡献</option>
              <option value="win_days">按盈利天数</option><option value="win_rate_pct">按日胜率</option></select>
          </div></div>
          <div id="attr-table"></div>
          <p>按美东日期统计，盘中为估算。日胜率 = 盈利天数 ÷ 盈亏天数，持平日不计。盈亏含股息，成交净额已扣费。开仓以来最多回看 720 天。</p>
          <p>单票收益率按期初市值与区间买入额之和计算（纯空头用卖出额）。组合收益率按日复合估算，贡献按区间平均资金计算，两者不直接相加对比。清仓筛选只影响表格。</p>
        </div>
      </section>
    </div>
    <section>
      <div class="row"><h2>交易订单</h2><div class="row">
        <select id="orders-days" aria-label="订单区间"><option value="7">近 7 天</option><option value="30" selected>近 30 天</option><option value="90">近 90 天</option><option value="360">近 360 天</option></select>
        <select id="orders-scope" aria-label="订单范围"><option value="external">仅策略外</option><option value="all">全账户</option></select>
        <button id="load-orders">读取订单</button></div></div>
      <div id="orders-result" class="message" role="status"></div>
      <div id="orders-data" hidden><div class="statline" id="order-counts"></div>
        <div id="active-orders"></div><strong>历史订单</strong><div id="past-orders"></div>
        <p>按下单时间查询，最多读取 500 条，历史表取前 200 条中的非活跃订单。组合单均价为各腿成交加权价。</p>
      </div>
    </section>
    <section>
      <div class="row"><h2>区间成交与现金流</h2><div class="row">
        <select id="transactions-days" aria-label="流水区间"><option value="30">近 30 天</option><option value="90" selected>近 90 天</option><option value="180">近 180 天</option><option value="360">近 360 天</option></select>
        <select id="transactions-scope" aria-label="流水范围"><option value="external">仅策略外</option><option value="all">全账户</option></select>
        <button id="load-transactions">读取交易流水</button></div></div>
      <div id="transactions-result" class="message" role="status"></div>
      <div id="transactions-data" hidden>
        <dl class="stats" id="flow-stats"></dl><p id="transfers"></p>
        <p>使用嘉信净额，手续费不重复扣减。交易净现金流不是已实现盈亏。无标的的息款和出入金是全账户数据，不归属具体策略。</p>
        <div class="statline"><button id="by-symbol" aria-pressed="true">按标的汇总</button><button id="by-time" aria-pressed="false">流水明细</button></div>
        <div id="grouped"></div><div id="individual" hidden></div><p>按标的展示前 50 项，明细展示最近 150 条。</p>
      </div>
    </section>
  </div>
  <div class="view" id="view-ai-event" role="tabpanel" aria-labelledby="tab-ai-event" hidden>
    <section>
      <div class="heading"><h1>AI 短线交易</h1><span class="badge" id="ai-mode">读取中</span></div>
      <p>默认仅交易日盘前和盘中监测，常规盘评估入场。独立预算、独立账本，不修改原双策略。</p>
      <dl class="stats" id="ai-stats"></dl>
      <div class="actions">
        <button id="ai-refresh">刷新状态</button><button id="ai-scan">运行一次模拟扫描</button>
        <button id="ai-backtest">运行合成样本回放</button>
      </div>
      <div class="message" id="ai-status" role="status"></div>
    </section>
    <section>
      <div class="heading"><h2>过去 24 小时的事件</h2><label for="ai-filter">筛选状态</label>
        <select id="ai-filter"><option value="">全部</option><option value="ANALYZED">已分析</option><option value="AWAITING_EVIDENCE">待核实</option><option value="EXPIRED">已过期</option></select></div>
      <div class="statline" id="ai-sources"></div><div id="ai-events"></div>
    </section>
    <section>
      <h2>交易参数与止盈止损设置</h2>
      <p>百分比按正股方向设置；ETF 委托价为估算，按 ETF 自身报价触发。保存只影响新计划，不改已有挂单和持仓。</p>
      <div class="stats">
        <div><label for="ai-tp-pct">正股止盈（%）</label><input id="ai-tp-pct" type="number" step="0.1" min="0.5" max="25" required></div>
        <div><label for="ai-sl-pct">正股止损（%）</label><input id="ai-sl-pct" type="number" step="0.1" min="0.5" max="10" required></div>
        <div><label for="ai-timing-mode">进场方式</label><select id="ai-timing-mode"><option value="auto">自动选择</option><option value="pullback_limit">回调限价</option><option value="breakout_confirm">突破确认后限价</option></select></div>
        <div><label for="ai-stop-type">止损类型</label><select id="ai-stop-type"><option value="STOP_LIMIT">止损限价（跳空可不成交）</option><option value="STOP">止损市价（成交价不保证）</option></select></div>
        <div><label for="ai-shares">每笔股数</label><select id="ai-shares"><option value="1">1 股</option><option value="2">2 股</option></select></div>
        <div><label for="ai-hold-days">最长持仓（交易日）</label><select id="ai-hold-days"><option value="1">1 天</option><option value="2">2 天</option><option value="3">3 天</option></select></div>
        <div><label for="ai-budget">独立预算（USD）</label><input id="ai-budget" type="number" step="0.01" min="0.01" max="1000000" required></div>
        <div><label for="ai-daily-loss">单日亏损金额上限（USD）</label><input id="ai-daily-loss" type="number" step="0.01" min="0.01" max="1000000" required></div>
      </div>
      <p id="ai-risk-cap"></p>
      <details id="ai-advanced-settings"><summary>更多风控与监测参数</summary>
        <div class="stats">
          <div><label for="ai-max-positions">最大同时持仓数</label><input id="ai-max-positions" type="number" min="1" max="20" step="1" required></div>
          <div><label for="ai-daily-trades">每日最多入场次数</label><input id="ai-daily-trades" type="number" min="1" max="100" step="1" required></div>
          <div><label for="ai-daily-underlyings">每日最多底层标的</label><input id="ai-daily-underlyings" type="number" min="1" max="10" step="1" required></div>
          <div><label for="ai-cooldown">同标的冷却（分钟）</label><input id="ai-cooldown" type="number" min="1" max="1440" step="1" required></div>
          <div><label for="ai-window-mode">监控时段</label><select id="ai-window-mode"><option value="trading_day">交易日盘前 + 盘中</option><option value="24h">全天监测</option></select></div>
          <div><label for="ai-preopen-min">提前监测（分钟）</label><input id="ai-preopen-min" type="number" min="0" max="180" step="1" required></div>
          <div><label for="ai-stop-buffer">止损限价缓冲（%）</label><input id="ai-stop-buffer" type="number" min="0.1" max="3" step="0.1" required></div>
          <div><label for="ai-priced-in">定价过滤否决阈值（0–1）</label><input id="ai-priced-in" type="number" min="0.001" max="1" step="any" required></div>
          <div><label for="ai-min-rr">最低净盈亏比</label><input id="ai-min-rr" type="number" min="1" max="10" step="any" required></div>
          <div><label for="ai-min-conf">AI 最低置信度（0–1）</label><input id="ai-min-conf" type="number" min="0.5" max="1" step="any" required></div>
          <div><label for="ai-max-spread">最大盘口点差（bps）</label><input id="ai-max-spread" type="number" min="0.1" max="100" step="any" required></div>
        </div>
      </details>
      <p id="ai-scale-preview" aria-live="polite"></p>
      <p id="ai-config-sync">服务器将保存并自动重读参数，不需要重启，也不改仓库默认配置。</p>
      <div class="actions"><button type="button" class="primary" id="ai-save-settings" disabled>保存短线参数</button>
        <button type="button" id="ai-reset-settings" disabled>恢复默认参数</button></div>
      <div class="message" id="ai-settings-result" role="status"></div>
    </section>
    <section><h2>已核实事件与影响路径</h2><div id="ai-analysis"></div></section>
    <section><h2>计划、持仓与保护</h2><div id="ai-plans"></div><div id="ai-positions"></div></section>
    <section><h2>模拟复盘与延迟对照</h2><div id="ai-reviews"></div>
      <p id="ai-replay-note">合成样本仅验功能，不代表历史业绩。</p><div id="ai-replay"></div></section>
    <section class="danger"><details id="ai-danger-switch-drawer"><summary>AI 独立实盘许可</summary>
      <p id="ai-switch-note">当前版本必须完成独立账户和保护单验收后才可开通实盘。</p>
      <button id="ai-live-switch" disabled>暂停 AI 新入场</button></details></section>
  </div>
  <div class="view" id="view-ops" role="tabpanel" aria-labelledby="tab-ops" hidden>
    <h1>运维与设置</h1>
  <section id="logs">
    <div class="heading"><h2>服务日志</h2></div>
    <div class="actions">
      <select id="unit" aria-label="选择服务">
        <option value="dual-etf-trade.service">交易执行</option>
        <option value="dual-etf-morning.service">早间简报</option>
        <option value="dual-etf-ops.service">运维面板</option>
        <option value="dual-etf-ai-event.service">AI 短线监测</option>
      </select>
      <button type="button" id="load-logs">读取日志</button>
    </div>
    <div class="message" id="logs-result" role="status"></div>
    <pre id="logs-output" tabindex="0"></pre>
    <details><summary>定时任务</summary><pre id="timers" tabindex="0"></pre></details>
  </section>
  <section id="reauth">
    <div class="heading"><h2>嘉信授权</h2><span class="badge" id="health">读取中</span></div>
    <p>剩余有效时间</p>
    <div class="value" id="remaining">—</div>
    <progress id="lifetime" max="604800" value="0" aria-label="七天授权剩余时间"></progress>
    <p>到期时间（北京）<br><strong id="expires">—</strong></p>
    <details id="reauth-drawer"><summary>重新授权 / 续签</summary>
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
    </details>
    <div class="message" id="auth-result" role="status"></div>
  </section>
  <section id="llm-settings">
    <div class="heading"><h2>早间简报 AI 模型</h2><span class="badge" id="llm-status">读取中</span></div>
    <p id="llm-meta"></p>
    <p>仅用于晨报解读，不参与交易。测试只发送固定短句，不保存选择；保存后下次晨报生效。</p>
    <label for="llm-model">选择模型</label>
    <div class="actions">
      <select id="llm-model" aria-label="选择早间简报 AI 模型" disabled></select>
    </div>
    <label for="llm-effort">思考深度（仅 GPT 推理模型生效）</label>
    <div class="actions">
      <select id="llm-effort" aria-label="选择思考深度" disabled></select>
      <button type="button" class="primary" id="llm-save" disabled>保存设置</button>
      <button type="button" id="llm-test" disabled>测试连通</button>
    </div>
    <div class="message" id="llm-result" role="status"></div>
  </section>
  <section class="danger">
    <h2>危险操作区 · 实盘交易开关</h2>
    <details id="danger-switch-drawer"><summary>展开实盘开关控制</summary>
      <p id="danger-note"></p>
      <div class="actions"><button type="button" id="switch" disabled>切换模式</button></div>
    </details>
    <div class="message" role="status" id="switch-result"></div>
  </section>
  </div>
</main>
<dialog id="confirmation" aria-labelledby="question" aria-describedby="effect schedule">
  <h2 id="question"></h2>
  <p id="effect"></p>
  <p id="schedule" data-tone="warn">变更从下一次定时任务调用起生效，不影响正在运行的任务，也不会撤销或修改已提交的订单。</p>
  <label id="ack-label" hidden><input type="checkbox" id="ack"> 我已知晓将以当前策略预算提交真实订单</label>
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
        cell.append(value ?? '—');
      });
    }
  }

  $('theme').onclick = () => {
    const root = document.documentElement;
    root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('ops-theme', root.dataset.theme); } catch {}
  };
  const tabs = ['strategy','external','ai-event','ops'];
  function route() {
    const hash = location.hash.slice(1);
    const view = ['ops','reauth','logs','llm-settings','timers'].includes(hash) ? 'ops' : tabs.includes(hash) ? hash : 'strategy';
    for (const key of tabs) {
      $('view-'+key).hidden = key !== view;
      $('tab-'+key).setAttribute('aria-selected', String(key === view));
      $('tab-'+key).tabIndex = key === view ? 0 : -1;
    }
    if (view === 'ai-event') loadAi();
    if (dialog.open) dialog.close();
    $('danger-switch-drawer').open = false;
    $('reauth-drawer').open = hash === 'reauth' || !!pending;
    if (hash === 'timers') $('timers').parentElement.open = true;
    if (['reauth','logs','llm-settings','timers','check','account','ledger','shadow-compare'].includes(hash)) $(hash).scrollIntoView();
    else window.scrollTo(0,0);
  }
  tabs.forEach((name,i) => {
    const tab = $('tab-'+name);
    tab.onclick = () => location.hash = name;
    tab.onkeydown = e => {
      if (!['ArrowRight','ArrowLeft'].includes(e.key)) return;
      const target = $('tab-'+tabs[(i+(e.key==='ArrowRight'?1:tabs.length-1))%tabs.length]);
      target.click(); target.focus();
    };
  });
  window.addEventListener('hashchange', route);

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
      const warn = remaining <= 172800;
      $('warning').hidden = !warn;
      message('header-auth', !remaining ? '授权过期' : `授权剩 ${remaining >= 86400 ? Math.floor(remaining/86400)+'天' : Math.ceil(remaining/3600)+'小时'}`, !remaining ? 'bad' : warn ? 'warn' : 'good');
      if (warn) {
        text('warning-text', remaining ? '嘉信授权将在 48 小时内到期。' : '嘉信授权已过期。');
        message('health', '即将过期', 'warn');
        $('lifetime').dataset.tone = 'warn';
      }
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
    message('header-auth', labels[status] || '授权未知', tone);
    $('warning').hidden = true;
    text('expires', token?.expires_at_bjt?.replace('T',' ').slice(0,19) || '—');
    text('remaining', '—');
    $('lifetime').dataset.tone = tone;
    $('lifetime').value = 0;
    tick();
  }
  function renderMode(value) {
    enabled = value;
    text('danger-note', value === true ? '当前为实盘模式，定时任务可提交真实订单。' : value === false ? '当前为预览模式，定时任务不会下单。' : '状态未知，请刷新总览。');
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
  let llmConfig;
  const modelSelect = $('llm-model');
  const effortSelect = $('llm-effort');
  const effortLabels = {low:'低（low · 较快）', medium:'中（medium · 均衡）', high:'高（high · 深度分析）', none:'关闭指定（none · 模型默认）'};
  function modelControls() {
    effortSelect.disabled = false;
    modelSelect.disabled = false;
    $('llm-save').disabled = modelSelect.value === llmConfig.model && effortSelect.value === llmConfig.reasoning_effort;
    $('llm-test').disabled = !llmConfig.configured;
  }
  function renderLlm(info) {
    llmConfig = info;
    message('llm-status', info.configured ? '已配置' : '未启用', info.configured ? 'good' : 'warn');
    text('llm-meta', `当前：${info.model} · ${info.reasoning_effort} · ${info.base_url_host} · ${info.api_mode}` +
      (info.configured ? '' : ' · 请在服务器配置密钥'));
    modelSelect.replaceChildren(...info.options.map(name => new Option(name,name)));
    modelSelect.value = info.model;
    effortSelect.replaceChildren(...info.reasoning_options.map(key => new Option(effortLabels[key],key)));
    effortSelect.value = info.reasoning_effort;
    modelControls();
  }
  modelSelect.onchange = effortSelect.onchange = () => { modelControls(); text('llm-result',''); };
  async function modelAction(save) {
    const model = modelSelect.value;
    disable(['llm-model','llm-effort','llm-save','llm-test'], true);
    message('llm-result', save ? '正在保存…' : '正在测试…');
    try {
      const result = await api(save ? '/api/llm-settings' : '/api/llm-test', save ? {model, reasoning_effort:effortSelect.value} : {model});
      if (!save && result.ok !== true) throw new Error(result.error || '连通测试未通过');
      if (save) renderLlm(result);
      message('llm-result', save ? `已保存 ${result.model} · ${result.reasoning_effort}` : `${model} 连通正常 · ${result.api_mode} · ${result.latency_ms} ms`, 'good');
    } catch(e) { message('llm-result', e.message, 'bad'); }
    finally { modelControls(); }
  }
  $('llm-save').onclick = () => modelAction(true);
  $('llm-test').onclick = () => modelAction(false);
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
      renderLlm(data.llm);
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
    $('ack-label').hidden = enabled;
    $('ack').checked = false;
    $('confirm').disabled = !enabled;
    dialog.showModal();
  });
  $('ack').onchange = () => { $('confirm').disabled = !enabled && !$('ack').checked; };
  $('cancel').addEventListener('click', () => dialog.close());
  $('confirm').addEventListener('click', async () => {
    if (!dialog.open || typeof enabled !== 'boolean' || (!enabled && !$('ack').checked)) return;
    const target = !enabled;
    dialog.close();
    $('danger-switch-drawer').open = false;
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
    // The router opens the authorization section without starting OAuth.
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
      text('strategy-value', usd(data.strategy_market_value));
      rows('positions', data.positions.map(p => [p.symbol, p.net_quantity, prices(p),
           pair(usd(p.market_value), usd(p.cost_basis)), profit(p.open_pl,p.open_pl_pct)]), [1,2,3,4], '当前无策略持仓');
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
  const pct = n => Number.isFinite(n) ? `${n.toFixed(2)}%` : '—';
  const tint = n => n > 0 ? 'gain' : n < 0 ? 'loss' : '';
  const signed = n => (n > 0 ? '+' : '') + usd(n);
  function el(tag, value, cls='') {
    const node = document.createElement(tag);
    node.className = cls;
    if (value != null) node.append(value);
    return node;
  }
  function pair(first, second, cls='') {
    const box = el('div', first, cls);
    box.append(el('small',second,cls));
    return box;
  }
  const profit = (n, rate) => pair(signed(n),pct(rate),tint(n));
  const prices = p => pair(usd(p.mark_price),usd(p.average_price));
  const tags = (id, items) => $(id).replaceChildren(...items.map(t => el('span',t,'tag')));
  function stats(id, values) {
    $(id).replaceChildren(...values.map(([title,value,detail,cls]) => {
      const block = el('div');
      block.append(el('dt',title),el('dd',value,cls),el('small',detail));
      return block;
    }));
  }
  function table(id, headings, values, numeric=[], empty='暂无记录') {
    const wrap = el('div',null,'scroll');
    wrap.tabIndex = 0;
    const grid = el('table');
    const header = grid.createTHead().insertRow();
    headings.forEach((name,i) => header.append(el('th',name,numeric.includes(i)?'num':'')));
    const body = grid.createTBody();
    body.id = id+'-body';
    wrap.append(grid);
    $(id).replaceChildren(wrap);
    rows(body.id,values,numeric,empty);
  }
  function svgNode(tag, attrs) {
      const node = document.createElementNS('http://www.w3.org/2000/svg',tag);
      for (const [key,value] of Object.entries(attrs)) node.setAttribute(key,value);
      return node;
    }
  function bar(segments, cls='meter') {
    const svg = svgNode('svg',{viewBox:'0 0 100 8',preserveAspectRatio:'none',class:cls,'aria-hidden':'true'});
    for (const [x,width,color] of [[0,100,'track'],...segments]) {
      svg.append(svgNode('rect',{x,y:0,width,height:8,class:color}));
    }
    return svg;
  }
  let portfolio, filter = '';
  function renderHoldings() {
    const search = $('search').value.trim().toUpperCase();
    const field = $('sort').value;
    const match = p => !filter || (filter === 'win' ? p.open_pl > 0 : filter === 'loss' ? p.open_pl < 0 : p.category_key === filter);
    const list = portfolio.positions.filter(p => match(p) && [p.symbol,p.description,p.underlying_symbol].some(v => v?.toUpperCase().includes(search)));
    const sortValue = p => p[field] == null ? -Infinity : field === 'market_value' ? Math.abs(p[field]) : p[field];
    list.sort((a,b) => sortValue(b)-sortValue(a));
    const max = list.reduce((m,p) => Math.max(m,Math.abs(p.open_pl || 0)),1);
    table('holdings',['标的','净持仓','现价 / 均价','市值 / 成本','策略外 / 账户','浮动盈亏'],list.map(p => {
      const name = pair(p.symbol,p.description || [p.underlying_symbol,p.put_call].filter(Boolean).join(' '));
      name.className = 'name';
      name.append(el('span',p.category_label,'tag'));
      const pnl = profit(p.open_pl,p.open_pl_pct);
      const width = 50*Math.abs(p.open_pl)/max;
      if (p.open_pl != null) pnl.append(bar([[p.open_pl < 0 ? 50-width : 50,width,tint(p.open_pl)]]));
      return [name,p.net_quantity,prices(p),pair(usd(p.market_value),usd(p.cost_basis)),pair(pct(p.weight_external_pct),pct(p.weight_account_pct)),pnl];
    }),[1,2,3,4,5],'没有符合条件的持仓');
  }
  let activeRange = '1m', attribution, attrRequest = 0;
  const signedPct = n => (n > 0 ? '+' : '') + pct(n);
  function renderChart(series) {
    const chart = $('attr-chart');
    chart.replaceChildren();
    if (!series.length) { text('attr-chart','暂无可用日线'); text('attr-dates',''); return; }
    const svg = svgNode('svg',{viewBox:'0 0 640 160',role:'img','aria-label':'每日盈亏柱与累积盈亏折线（美元）'});
    const values = series.flatMap(d => [d.daily_pnl,d.cum_pnl]);
    const hi = Math.max(0,...values), lo = Math.min(0,...values);
    const y = v => hi === lo ? 80 : 14 + (hi-v)*132/(hi-lo);
    const step = 560/series.length, width = step*.72;
    const x = i => 70+(i+.5)*step;
    for (const n of new Set([0,hi,lo])) {
      if (n && Math.abs(y(n)-y(0)) < 14) continue;
      const label = svgNode('text',{x:63,y:y(n)+4,'text-anchor':'end',class:'chart-label'});
      label.textContent = n.toLocaleString('en-US',{maximumFractionDigits:Math.abs(n)<10?2:0});
      svg.append(label);
    }
    svg.append(svgNode('line',{x1:70,x2:630,y1:y(0),y2:y(0),class:'axis'}));
    const points = [];
    series.forEach((d,i) => {
      const v = d.daily_pnl;
      const rect = svgNode('rect',{x:x(i)-width/2,y:Math.min(y(0),y(v)),width,height:Math.abs(y(0)-y(v)),class:v>=0?'bar-gain':'bar-loss'});
      const title = svgNode('title',{});
      title.textContent = `${d.date} · 当日 ${signed(v)} · 累积 ${signed(d.cum_pnl)}`;
      rect.append(title); svg.append(rect);
      points.push(`${x(i)},${y(d.cum_pnl)}`);
    });
    const last = series[series.length-1];
    svg.append(svgNode('polyline',{points:points.join(' '),class:'cum-line'}),
      svgNode('circle',{cx:x(series.length-1),cy:y(last.cum_pnl),r:3,class:'cum-dot'}));
    chart.append(svg);
    text('attr-dates',`${series[0].date} → ${last.date} · 图中合计 ${signed(last.cum_pnl)}`);
  }
  function renderAttributionTable() {
    const field = $('attr-sort').value;
    const list = attribution.symbols.filter(r => $('attr-include-closed').checked || r.is_held);
    list.sort((a,b) => (b[field] ?? -Infinity) - (a[field] ?? -Infinity));
    table('attr-table',['标的','区间盈亏','区间收益率','组合贡献','盈利天','亏损天','日胜率','股息'],list.map(r => {
      const name = pair(r.symbol,r.status_label+(r.predates_lookback?' · 早于流水起点':'')+(r.estimated_from_open_pl?' · 仅浮盈':''));
      name.className='name';
      return [name,el('strong',signed(r.period_pnl),tint(r.period_pnl)),el('span',signedPct(r.return_pct),tint(r.return_pct)),
        el('span',signedPct(r.contribution_pct),tint(r.contribution_pct)),r.win_days,r.loss_days,pct(r.win_rate_pct),usd(r.dividend_usd)];
    }),[1,2,3,4,5,6,7],'所选区间暂无匹配标的');
  }
  function renderAttribution(data) {
    attribution = data;
    const {summary:s,meta:m,concentration:c,pnl_leaders:leaders,symbols} = data;
    const partial = symbols.some(r => r.period_pnl == null);
    stats('attr-stats',[
      [partial?'区间累积盈亏 · 部分':'区间累积盈亏',signed(s.period_pnl),`含股息 ${usd(s.dividend_usd)} · 费 ${usd(s.fees_usd)}`,tint(s.period_pnl)],
      ['盈利 / 亏损天数',s.active_days?`${s.win_days} 盈 / ${s.loss_days} 亏`:'—',`日胜率 ${pct(s.win_rate_pct)} · 单日最佳 ${signed(s.max_win_day)} / 最差 ${signed(s.max_loss_day)}`],
      ['区间组合收益率',signedPct(s.return_pct),`${m.start_date} → ${m.end_date} · 已清仓 ${m.closed_symbol_count} 项`,tint(s.return_pct)],
      ['当前持仓集中度',`${c.top1_symbol || '—'} ${pct(c.top1_pct)}`,`前三 ${pct(c.top3_pct)} · 前五 ${pct(c.top5_pct)}`]
    ]);
    text('heavy',c.single_over_25_symbols.length?'当前单项占比超过 25%：'+c.single_over_25_symbols.join('、'):'');
    const notes = [];
    if (m.history_limited) notes.push('早期流水读取失败，最多回看 360 天。');
    if (m.missing_date) notes.push('有流水缺少日期，结果可能不完整。');
    if (m.has_predated_positions) notes.push('部分持仓早于流水起点，仅统计可查区间。');
    if (m.has_transfers_or_splits) notes.push('检测到转入转出或拆股，请核对数量及价格调整。');
    if (symbols.some(r => !r.has_daily_history)) notes.push('期权等无日线标的不计入图表、日胜率与逐日复合收益，可核算的盈亏仍计入合计。');
    if (partial) notes.push('缺少期初价或流水不完整的标的显示为 —，不计入盈亏合计。');
    text('attr-notes',notes.join(' '));
    renderChart(data.daily_series);
    const max = Math.max(.01,...symbols.map(r => Math.abs(r.period_pnl || 0)));
    for (const key of ['gainers','losers']) {
      const rows = leaders['top_'+key];
      $(key).replaceChildren(...rows.map(r => {
        const n = r.period_pnl, line = el('div',null,'row');
        line.append(el('span',r.symbol+(r.is_held?'':' · 已清仓')),el('strong',`${signed(n)} (${signedPct(r.contribution_pct)})`,tint(n)),
          bar([[0,100*Math.abs(n)/max,tint(n)]]));
        return line;
      }));
      if (!rows.length) text(key,'—');
    }
    renderAttributionTable();
  }
  const ranges = $('attr-ranges').querySelectorAll('[data-range]');
  const shadowKeys = ['b0','p1','tilt'];
  const pp = n => (n > 0 ? '+' : '') + n.toFixed(2) + ' 个百分点';
  function renderShadowChart(d) {
    const points = [{b0_pct:0,p1_pct:0,tilt_pct:0}, ...d.series];
    const values = points.flatMap(p => shadowKeys.map(k => p[k+'_pct']));
    const low = Math.min(0,...values), high = Math.max(.01,...values);
    const width = Math.max(310,$('shadow-chart').clientWidth || $('shadow-compare').clientWidth - 48);
    const x = i => 60 + i*(width-70)/(points.length-1);
    const y = v => 14 + 150*(high-v)/(high-low);
    const svg = svgNode('svg',{viewBox:`0 0 ${width} 198`,role:'img','aria-label':'B0、P1 和 Tilt 理论累计收益率，具体区间收益见下表'});
    function label(left,top,value,anchor) {
      const t = svgNode('text',{x:left,y:top,'text-anchor':anchor,class:'chart-label'});
      t.textContent = value;
      svg.append(t);
    }
    for (const v of new Set([high,0,low])) {
      if (v && Math.abs(y(v)-y(0)) < 16) continue;
      svg.append(svgNode('line',{x1:60,x2:width-10,y1:y(v),y2:y(v),class:v?'axis':'axis zero',opacity:v ? .35 : 1}));
      label(55,y(v)+4,pct(v),'end');
    }
    for (const k of shadowKeys) {
      const coords = points.map((p,i) => `${x(i)},${y(p[k+'_pct'])}`).join(' ');
      svg.append(svgNode('polyline',{points:coords,class:'cum-line '+k}));
    }
    label(60,190,d.start_date,'start');
    label(width-10,190,d.signal_date,'end');
    $('shadow-chart').replaceChildren(svg);
  }
  function renderShadow(d) {
    const excess = d.summary.p1.excess_vs_b0_pct;
    const q = d.targets.find(r => r.symbol === 'QQQ');
    stats('shadow-stats',[
      [d.signal_date+' · 压力分 '+d.stress_score,d.regime_label,'SPY / QQQ 252 日回撤 '+pct(d.spy_dd252_pct)+' / '+pct(d.qqq_dd252_pct)],
      ['QQQ 独立风控',d.qqq_stress?'防御':'正常',`20 日年化波动 ${pct(d.qqq_rv20_pct)} · 缩放 ${pct(d.qqq_scale_pct)}`],
      ['P1 新增 QQQ',pp(d.p1_added_qqq_pp),`${d.status} · 基准闲置 ${pct(d.idle_pct)}`],
      [d.range_label+' · P1 相对 B0',pp(excess),`增强 ${d.p1_active_days} / ${d.trading_days} 个交易日`,tint(excess)]
    ]);
    text('shadow-budget',`配置资金 ${usd(d.capital_usd)} · 缓冲 ${pct(d.cash_buffer_pct)} · ${d.enable_sgov?'SGOV 开启，曲线以短债利率估算闲置收益':'SGOV 关闭，闲置现金不计息'} · Tilt 股票仓位变化 ${pp(d.tilt_equity_delta_pp)}`);
    const insufficient = d.p1_added_qqq_pp > 0 && !d.p1_qqq_buyable_at_capital;
    message('shadow-buyability',insufficient ? `P1 理论增仓，但按配置资金取整后 ${q.ticker} 目标未增加 1 股。` :
      d.p1_qqq_buyable_at_capital ? `按配置资金，P1 比 B0 多持 ${q.p1_delta_shares} 股 ${q.ticker}。` : '当前没有额外 QQQ 仓位。',insufficient?'warn':'');
    const target = t => pair(pct(t.weight_pct),t.shares+' 股');
    const rows = d.targets.map(r => [pair(r.ticker,r.symbol),usd(r.close),target(r.b0),target(r.p1),
      pair(pp(r.p1_delta_pp),(r.p1_delta_shares>0?'+':'')+r.p1_delta_shares+' 股'),target(r.tilt),
      shadowKeys.map(k => r[k].ref_shares).join(' / ')]);
    rows.push(['剩余现金','—',usd(d.cash_usd.b0),usd(d.cash_usd.p1),signed(d.cash_usd.p1-d.cash_usd.b0),usd(d.cash_usd.tilt),shadowKeys.map(k => usd(d.ref_cash_usd[k])).join(' / ')]);
    table('shadow-table',['执行 / 信号','收盘','B0','P1','P1 − B0','Tilt',usd(d.ref_capital_usd)+' 参考股数 · B0 / P1 / Tilt'],rows,[1,2,3,4,5,6]);
    renderShadowChart(d);
    table('shadow-perf',['方案','区间收益','最大回撤','相对 B0','平均股票仓位'],shadowKeys.map((k,i) => {
      const m = d.summary[k];
      return [['B0 当前','P1 方案 B','Tilt 对照'][i],signedPct(m.period_return_pct),pct(m.max_drawdown_pct),pp(m.excess_vs_b0_pct),pct(m.avg_equity_pct)];
    }),[1,2,3,4]);
  }
  let shadowRequest = 0, shadowRange = '3m', shadowLoaded = false;
  const shadowRanges = $('shadow-ranges').querySelectorAll('[data-range]');
  async function loadShadow(key,force=false) {
    const seq = ++shadowRequest;
    shadowRange = key;
    shadowRanges.forEach(b => b.setAttribute('aria-pressed',String(b.dataset.range === key)));
    $('load-shadow').disabled = true;
    $('shadow-data').hidden = true;
    message('shadow-result','正在读取已确认收盘行情…');
    try {
      const data = await api(`/api/shadow-compare?range=${key}${force?'&force=1':''}`);
      if (seq !== shadowRequest) return;
      renderShadow(data);
      $('shadow-data').hidden = false;
      shadowLoaded = true;
      text('load-shadow','刷新影子对比');
      message('shadow-result',`${data.start_date} 至 ${data.signal_date} · ${data.trading_days} 个交易日`);
    } catch (e) {
      if (seq === shadowRequest) message('shadow-result',e.message+' 请稍后重试。','bad');
    } finally { if (seq === shadowRequest) $('load-shadow').disabled = false; }
  }
  shadowRanges.forEach(b => b.onclick = () => loadShadow(b.dataset.range));
  $('load-shadow').onclick = () => loadShadow(shadowRange,shadowLoaded);
  async function loadAttribution(key,force=false) {
    const seq = ++attrRequest;
    activeRange = key;
    ranges.forEach(b => b.setAttribute('aria-pressed',String(b.dataset.range === key)));
    $('attr-refresh').disabled = true;
    $('attr-data').hidden = true;
    message('attr-result','正在核对历史流水和日线…');
    try {
      const data = await api(`/api/external-attribution?range=${key}${force?'&force=1':''}`);
      if (seq !== attrRequest) return;
      renderAttribution(data);
      $('attr-data').hidden = false;
      text('attr-result','');
    } catch (e) {
      if (seq === attrRequest) message('attr-result',e.message+' 可单独刷新归因。','bad');
    } finally { if (seq === attrRequest) $('attr-refresh').disabled = false; }
  }
  ranges.forEach(b => b.onclick = () => loadAttribution(b.dataset.range));
  $('attr-refresh').onclick = () => loadAttribution(activeRange,true);
  $('attr-sort').onchange = $('attr-include-closed').onchange = renderAttributionTable;
  function renderPortfolio(data) {
    portfolio = data;
    const s = data.summary, {by_category} = data.analysis;
    text('account-id',`嘉信 ${s.account_number_masked} · 账户净值 ${usd(s.liquidation_value)}`);
    $('etf-notice').hidden = !s.has_external_etf;
    $('reservation').hidden = s.external_open_buy_usd === 0 && !s.has_unpriced_open_buy;
    text('reservation',s.external_open_buy_usd == null ? '未能读取挂单，现金占用未知。' :
      `策略外买单预计占用 ${usd(s.external_open_buy_usd)}，可能影响策略可用现金。`+(s.has_unpriced_open_buy?'另有未定价买单未计入。':''));
    stats('portfolio-stats',[
      ['策略外市值',usd(s.external_market_value),`${s.position_count} 项 · 占净值 ${pct(s.external_weight_of_account_pct)}`],
      ['持仓成本',usd(s.external_cost_basis),`盈利 ${s.winning_count} · 亏损 ${s.losing_count}`],
      ['浮动盈亏',signed(s.external_open_pl),pct(s.external_open_pl_pct),tint(s.external_open_pl)],
      ['账户现金',usd(s.cash_balance),`已结算 ${usd(s.settled_funds)}`]
    ]);
    const allocation = [['策略外',s.external_market_value,'ext'],['策略内',s.strategy_market_value,'managed'],['现金',s.cash_balance,'cash']];
    const total = allocation.reduce((sum,[,v]) => sum+v,0);
    $('legend').replaceChildren(...allocation.map(([k,v,color]) => el('span',`● ${k} ${usd(v)}`,color)));
    let offset = 0;
    $('allocation').replaceChildren();
    if (total > 0 && allocation.every(([,v]) => Number.isFinite(v) && v>=0)) {
      $('allocation').append(bar(allocation.map(([,v,color]) => {
        const width = v*100/total;
        offset += width;
        return [offset-width,width,color];
      }),''));
    }
    filter = '';
    const choices = [['','全部'],['win','盈利'],['loss','亏损'],...by_category.map(g => [g.key,g.label])];
    $('filters').replaceChildren(...choices.map(([key,label]) => {
      const button = el('button',label);
      button.setAttribute('aria-pressed',String(key === filter));
      button.onclick = () => {
        filter = key;
        for (const b of $('filters').children) b.setAttribute('aria-pressed',String(b===button));
        renderHoldings();
      };
      return button;
    }));
    renderHoldings();
  }
  $('sort').onchange = $('search').oninput = renderHoldings;
  $('sync').onclick = async () => {
    $('sync').disabled = true;
    $('portfolio').hidden = true;
    message('sync-result','正在读取嘉信持仓和挂单…');
    try {
      renderPortfolio(await api('/api/external-portfolio'));
      $('portfolio').hidden = false;
      loadAttribution(activeRange);
      message('sync-result',`持仓同步于 ${clock.format(new Date())} 北京时间 · 订单和流水按下方所选区间单独读取`);
    } catch (e) { message('sync-result',e.message,'bad'); }
    finally { $('sync').disabled = false; }
  };

  function timeLabel(raw) {
    if (!raw) return '—';
    const date = new Date(raw);
    return isNaN(date) || raw.length === 10 ? raw : clock.format(date);
  }
  const actions = {BUY:'买入',SELL:'卖出',BUY_TO_OPEN:'买入开仓',SELL_TO_OPEN:'卖出开仓',BUY_TO_CLOSE:'买入平仓',
    SELL_TO_CLOSE:'卖出平仓',BUY_TO_COVER:'买入回补',SELL_SHORT:'卖空',DIVIDEND:'股息',INTEREST:'息款',DEPOSIT:'入金',WITHDRAWAL:'出金'};
  function renderOrders(data) {
    tags('order-counts',[`活跃 ${data.active_count}`,`已成交 ${data.filled_count}`,`已撤单 ${data.canceled_count}`]);
    if (data.possibly_truncated) $('order-counts').append('达到读取上限，请缩短区间。');
    const active = $('active-orders');
    active.hidden = !data.active_count;
    if (data.active_count) {
      table('active-orders',['活跃挂单','方向','限价 / 止损','剩余量','策略外买单占款','状态'],
        data.active_orders.map(o => [o.symbol,actions[o.instruction] || o.instruction,pair(usd(o.limit_price),usd(o.stop_price)),
          o.remaining_quantity,usd(o.estimated_open_buy_usd),el('span',o.status,'tag')]),[2,3,4]);
      active.dataset.tone = 'warn';
    }
    table('past-orders',['下单时间（北京）','标的','方向','类型','委托价 / 成交均价','成交 / 委托量','状态'],
      data.orders.filter(o => !o.is_active).map(o => [timeLabel(o.entered_time),o.symbol,actions[o.instruction] || o.instruction,
        o.order_type,pair(usd(o.limit_price ?? o.stop_price),usd(o.avg_fill_price)),`${o.filled_quantity} / ${o.quantity}`,el('span',o.status,'tag')]),[4,5]);
  }
  function renderFlows(data) {
    const s = data.summary;
    stats('flow-stats',[
      ['累计买入',usd(s.buy_total_usd),`${s.buy_count} 笔`],['累计卖出',usd(s.sell_total_usd),`${s.sell_count} 笔`],
      ['交易净现金流',signed(s.net_trade_cashflow_usd),`手续费 ${usd(s.total_fees_usd)}`],
      ['股息与利息',usd(s.dividend_and_interest_usd),`股息 ${usd(s.dividend_usd)} · 息款 ${usd(s.interest_usd)}`]
    ]);
    text('transfers',`入金 ${usd(s.deposit_usd)} · 出金 ${usd(s.withdrawal_usd)}`+
      (s.missing_amount_count ? ` · ${s.missing_amount_count} 条缺少净额，未计入金额` : ''));
    table('grouped',['标的','买入 / 笔数','卖出 / 笔数','股息','手续费','净现金流'],data.by_symbol.map(t => [t.symbol,
      pair(usd(t.buy_usd),t.buy_count),pair(usd(t.sell_usd),t.sell_count),usd(t.dividend_usd),usd(t.fees_usd),signed(t.net_cashflow_usd)]),[1,2,3,4,5]);
    table('individual',['时间（北京）','标的','类型','数量','价格','手续费','净额'],data.transactions.map(t => [timeLabel(t.time || t.trade_date),
      t.symbol,actions[t.action] || t.tx_type,t.quantity,usd(t.price),usd(t.fees),signed(t.net_amount)]),[3,4,5,6]);
  }
  for (const key of ['by-symbol','by-time']) {
    $(key).onclick = () => {
      const grouped = key === 'by-symbol';
      $('grouped').hidden = !grouped;
      $('individual').hidden = grouped;
      $('by-symbol').setAttribute('aria-pressed',String(grouped));
      $('by-time').setAttribute('aria-pressed',String(!grouped));
    };
  }
  for (const [key,render] of [['orders',renderOrders],['transactions',renderFlows]]) {
    const controls = ['load-'+key,key+'-scope',key+'-days'];
    const [button,scope,days] = controls.map($);
    const reset = () => { $(key+'-data').hidden = true; text(key+'-result',''); };
    scope.onchange = days.onchange = reset;
    button.onclick = async () => {
      reset(); disable(controls,true);
      message(key+'-result','正在读取…');
      try {
        render(await api(`/api/${key}?scope=${scope.value}&days=${days.value}`));
        $(key+'-data').hidden = false;
        message(key+'-result',`读取于 ${clock.format(new Date())} 北京时间`);
      } catch (e) { message(key+'-result',e.message,'bad'); }
      finally { disable(controls,false); }
    };
  }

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
  let aiData = null;
  const timingNames = {PULLBACK_LIMIT:'回调限价', BREAKOUT_CONFIRM:'突破确认'};
  function showAiScale() {
    const tp=$('ai-tp-pct').valueAsNumber, sl=$('ai-sl-pct').valueAsNumber;
    if (!Number.isFinite(tp) || !Number.isFinite(sl)) { text('ai-scale-preview',''); return; }
    const labels=['1x','2x（如 NVDL、ANTQ）','3x（如 SOXL、TQQQ）'];
    text('ai-scale-preview',labels.map((label,i)=>`${label}：+${+(tp*(i+1)).toFixed(2)}% / −${+(sl*(i+1)).toFixed(2)}%`).join(' · ')+'（仅为日内估算）');
  }
  const aiFields = {
    'ai-tp-pct':'underlying_take_profit_pct','ai-sl-pct':'underlying_stop_loss_pct',
    'ai-timing-mode':'entry_timing_mode','ai-stop-type':'stop_order_type','ai-shares':'default_shares',
    'ai-hold-days':'max_hold_trading_days','ai-budget':'budget_usd','ai-daily-loss':'max_daily_loss_usd',
    'ai-max-positions':'max_open_positions','ai-daily-trades':'max_daily_trades','ai-daily-underlyings':'max_daily_underlyings',
    'ai-cooldown':'cooldown_minutes_per_ticker','ai-window-mode':'trading_day_only','ai-preopen-min':'preopen_minutes',
    'ai-stop-buffer':'stop_limit_buffer_pct','ai-priced-in':'priced_in_veto_threshold','ai-min-rr':'min_rr_ratio',
    'ai-min-conf':'min_confidence','ai-max-spread':'max_spread_bps'
  };
  let lastAiSettings=null;
  function showAiRiskCap() {
    const budget=$('ai-budget').valueAsNumber, loss=$('ai-daily-loss').valueAsNumber;
    const pct=lastAiSettings?.max_daily_loss_pct;
    if (![budget,loss,pct].every(Number.isFinite)) { text('ai-risk-cap',''); return; }
    text('ai-risk-cap',`有效日亏损上限：${usd(Math.min(loss,budget*pct))}（金额限制与预算的 ${+(pct*100).toFixed(2)}% 取较低者）。`);
  }
  function fillAiSettings(s) {
    lastAiSettings=s;
    for (const [id,key] of Object.entries(aiFields)) {
      $(id).value=key==='trading_day_only' ? (s[key] ? 'trading_day' : '24h') : s[key];
    }
    $('ai-save-settings').disabled=false;
    $('ai-reset-settings').disabled=!s.has_overrides;
    showAiScale();
    showAiRiskCap();
  }
  for (const id of ['ai-tp-pct','ai-sl-pct']) $(id).oninput=showAiScale;
  for (const id of ['ai-budget','ai-daily-loss']) $(id).oninput=showAiRiskCap;
  async function sendAiSettings(updates, reset=false) {
    disable(['ai-save-settings','ai-reset-settings'],true);
    try {
      const {settings}=await api('/api/ai-event/settings'+(reset ? '/reset' : ''),updates);
      fillAiSettings(settings);
      message('ai-settings-result',reset ? '已清除服务器覆盖，恢复仓库默认值。' : '已保存到服务器，服务将自动重读。','good');
      await loadAi();
    } catch (e) { message('ai-settings-result',e.message,'bad'); }
    finally {
      $('ai-save-settings').disabled=!lastAiSettings;
      $('ai-reset-settings').disabled=!lastAiSettings?.has_overrides;
    }
  }
  $('ai-save-settings').onclick=()=>{
    const updates={};
    for (const [id,key] of Object.entries(aiFields)) {
      const input=$(id);
      if (!input.checkValidity()) {
        const details=input.closest('details');
        if (details) details.open=true;
        input.reportValidity();
        return;
      }
      const value=key==='trading_day_only' ? input.value==='trading_day' :
        typeof lastAiSettings[key]==='number' ? Number(input.value) : input.value;
      if (value!==lastAiSettings[key]) updates[key]=value;
    }
    if ($('ai-tp-pct').valueAsNumber<=$('ai-sl-pct').valueAsNumber) { message('ai-settings-result','止盈必须大于止损。','bad'); return; }
    if ($('ai-daily-loss').valueAsNumber>$('ai-budget').valueAsNumber) { message('ai-settings-result','日亏损金额上限不能大于独立预算。','bad'); return; }
    if (!Object.keys(updates).length) { message('ai-settings-result','没有需要保存的修改。'); return; }
    return sendAiSettings(updates);
  };
  $('ai-reset-settings').onclick=()=>{
    if (window.confirm('清除 AI 短线的服务器覆盖，恢复当前版本的默认参数？不影响已有挂单或持仓。')) return sendAiSettings({},true);
  };
  function renderAiEvents() {
    if (!aiData) return;
    const status = $('ai-filter').value;
    const plans = new Map(aiData.plans.map(p => [p.event_id,p]));
    table('ai-events',['首次收到（北京）','事件','来源','分数','报道数','状态 / 定价'],
      aiData.events.filter(e => !status || e.state === status).map(e => {
        const first = e.evidence[0];
        return [timeLabel(e.first_seen),el('span',e.headline,'name'),first?.source,e.score,e.evidence.length,
                pair(e.state,plans.get(e.id)?.priced_in?.status)];
      }),[3,4],'暂无事件；请确认独立服务与来源状态');
  }
  function renderAi(d) {
    aiData = d;
    fillAiSettings(d.settings);
    text('ai-config-sync',`${d.settings.has_overrides ? '使用服务器覆盖参数' : '使用仓库默认参数'} · 最近一次热加载：${d.last_config_sync ? timeLabel(d.last_config_sync) : '尚无记录'}。保存不改仓库文件，无需重启。`);
    message('ai-mode', d.mode === 'paper' ? '模拟 · 不下单' : d.mode === 'preview' ? '预检 · 不下单' : '实盘配置 · 需验收', 'warn');
    const ms = x => Number.isFinite(x) ? `${x} ms` : '—';
    stats('ai-stats',[
      ['独立预算',usd(d.budget_usd),`持仓上限 ${d.max_positions} · 日入场上限 ${d.max_daily_trades}`],
      ['日亏损上限',usd(d.max_daily_loss_usd),d.flags.execution_frozen ? '已冻结入场，需对账' : '只限制新入场'],
      ['实时采集 p95',ms(d.latency.ingest_ms?.p95),d.latency.ingest_ms ?
        `实时 p50 ${ms(d.latency.ingest_ms.p50)} · n=${d.latency.ingest_ms.n}` :
        `等待实时增量样本${d.latency.backlog_count ? ` · 已排除 ${d.latency.backlog_count} 条冷启动/积压分析` : ''}`],
      ['分析 p95',ms(d.latency.analysis_ms?.p95),`端到端 p95 ${ms(d.latency.end_to_end_ms?.p95)}`],
      ['模拟进度',`${d.paper_observation_days} / ${d.settings.min_paper_days_before_live} 个观测日`,`平仓 ${d.paper_closed_trades} / ${d.settings.min_paper_trades_before_live} 笔 · ${d.settings.trading_day_only ? `开盘前 ${d.settings.preopen_minutes} 分钟起` : '全天监测'}`]
    ]);
    tags('ai-sources',d.sources.map(s=>`${s.source} · ${s.last_error || (s.last_ok ? timeLabel(s.last_ok) : '未收到')} · 累计 ${s.seen ?? 0}（实时 ${s.realtime_seen ?? 0}）· 实时 p95 ${ms(s.p95_ingest_ms)}`));
    renderAiEvents();
    table('ai-analysis',['事实与证据','影响链','多空底层','风险与定价假设'],d.analyses.map(x=>[
      pair(x.analysis.summary,x.verification.reason + ' · ' + x.verification.evidence.map(e=>e.origin).join('、'),'name'),
      el('span',x.analysis.paths.map(p=>p.chain).join('；'),'name'),
      el('span',x.analysis.assets.map(a=>`${a.underlying} ${a.direction} ${Math.round(a.confidence*100)}% · ${a.hold_days} 日`).join('；'),'name'),
      el('span',[x.analysis.pricing_hypothesis,...x.analysis.risks].filter(Boolean).join('；'),'name')
    ]));
    table('ai-plans',['时间','结论 / 进场方式','标的','买入限价','正股参考止盈 / 止损','ETF 止盈 / 止损','最晚离场'],d.plans.map(p=>[
      timeLabel(p.created_at),pair(p.action,timingNames[p.entry_timing] || p.reason),p.ticker ? `${p.ticker} · ${p.leverage}x · ${p.qty} 股` : p.underlying,
      usd(p.entry || null),p.underlying_target ? pair(usd(p.underlying_target),usd(p.underlying_stop)) : '—',
      p.target ? pair(`${usd(p.target)} / ${usd(p.stop)}`,p.stop_order_type==='STOP' ? '止损市价' : '止损限价') : '—',timeLabel(p.exit_deadline)
    ]),[3,4,5]);
    table('ai-positions',['类别','ETF','股数','成交 / 限价','状态','保护'],d.positions.map(p=>[
      p.mode,p.ticker,p.filled_qty ?? p.qty,usd(p.entry),p.state,p.protection
    ]),[2,3]);
    table('ai-reviews',['结束时间','ETF','类别','离场原因','净结果'],d.reviews.map(r=>[
      timeLabel(r.closed_at),r.ticker,r.mode,r.exit_reason,usd(r.pnl)
    ]),[4]);
    const replay=d.latest_backtest;
    text('ai-replay-note',replay ? `${replay.dataset} · 合成样本不构成收益证据` : '尚无回放；合成样本仅用于验功能。');
    table('ai-replay',['延迟（分）','成交','定价否决','未成交','样本净结果','过滤前净结果'],(replay?.results || []).map((r,i)=>[
      r.latency_minutes,r.trades,r.priced_in,r.unfilled,usd(r.net_pnl_usd),usd(replay.ablation[i]?.net_pnl_usd)
    ]),[0,1,2,3,4,5]);
    $('ai-live-switch').disabled = !d.live_enabled;
    text('ai-switch-note',d.live_enabled ? 'AI 实盘许可标志目前为开启；关闭只停止新入场，不撤已有保护。' :
      'AI 实盘许可已关闭。当前版本仅开放模拟与预检；预检通过不等于保护单已验收。');
  }
  async function loadAi() {
    try { renderAi(await api('/api/ai-event/dashboard')); }
    catch (e) { message('ai-status',e.message,'bad'); }
  }
  $('ai-filter').onchange = renderAiEvents;
  $('ai-refresh').onclick = loadAi;
  for (const [id,endpoint] of [['ai-scan','scan-once'],['ai-backtest','run-backtest']]) {
    $(id).onclick = async () => {
      disable(['ai-scan','ai-backtest'],true);
      message('ai-status','运行中…');
      try {
        const result = await api(`/api/ai-event/${endpoint}`,{});
        message('ai-status',result.ok ? '运行完成，已刷新结果。' : '运行未完成，请检查服务日志。',result.ok ? 'good' : 'warn');
        await loadAi();
      } catch (e) { message('ai-status',e.message,'bad'); }
      finally { disable(['ai-scan','ai-backtest'],false); }
    };
  }
  $('ai-live-switch').onclick = async () => {
    if (!window.confirm('关闭 AI 实盘新入场？不会取消已有保护订单。')) return;
    try {
      await api('/api/ai-event/live-switch',{enabled:false,confirm:true});
      message('ai-status','已关闭 AI 实盘新入场。','good');
      await loadAi();
    } catch (e) { message('ai-status',e.message,'bad'); }
  };
  $('refresh').addEventListener('click', refresh);
  route();
  setInterval(tick, 1000);
  refresh();
})();
</script>
</body>
</html>
"""
