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
#ai-research-curve svg {display:block;width:100%;height:auto;margin:10px 0}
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
#view-ai-event h3 {margin:0; font-size:14px; font-weight:650}
.ai-overview {background:linear-gradient(110deg,var(--hero),var(--panel) 64%)}
#ai-stats {margin-bottom:0}
#ai-settings-drawer .stats>div {min-width:0}
#ai-settings-drawer label {overflow-wrap:anywhere; word-break:break-word; line-break:anywhere}
@media(max-width:440px) { #ai-settings-drawer .stats {grid-template-columns:minmax(0,1fr)}}
#ai-settings-drawer select {width:100%;min-width:0}
#ai-stats>div {padding:11px 12px; border:1px solid var(--line); border-radius:10px; background:var(--panel)}
.ai-source-grid {display:grid; grid-template-columns:repeat(auto-fill,minmax(min(215px,100%),1fr)); gap:10px; margin:12px 0}
.ai-source-card {display:grid; gap:4px; min-width:0; padding:9px 11px; border:1px solid var(--line); border-radius:10px; background:var(--soft)}
.ai-source-card[data-state=blocked] {opacity:.8}
.ai-source-top,.ai-card-head,.ai-meta {display:flex; flex-wrap:wrap; align-items:center; gap:4px 8px}
.ai-source-top strong {flex:1 1 auto; font-size:13px}
.ai-dot {width:8px; height:8px; border-radius:50%; background:currentColor; flex:none}
.ai-cards {display:grid; gap:10px; max-height:460px; overflow:auto; overscroll-behavior:contain; padding:4px}
.ai-card {min-width:0; padding:14px 16px; border:1px solid var(--line); border-radius:12px; background:var(--soft)}
#view-ai-event .ai-card-title {font-size:15px; overflow-wrap:anywhere; margin:6px 0}
.ai-card-head time {margin-left:auto}
.ai-card-body {margin-top:8px; color:var(--text)}
.ai-card-details {margin-top:8px}
.ai-card-details summary {font-size:13px; padding:7px 0}
.ai-card-details p+p {margin-top:4px}
.ai-meta {font-size:12px; color:var(--muted); overflow-wrap:anywhere}
.ai-pill {display:inline-flex; align-items:center; padding:2px 8px; border:1px solid var(--line); border-radius:20px; background:var(--panel); color:var(--muted); font-size:12px; font-weight:600; white-space:nowrap}
.ai-pill[data-tone=good] {color:var(--mint)} .ai-pill[data-tone=warn] {color:var(--amber)} .ai-pill[data-tone=bad] {color:var(--red)}
.ai-pill[data-tone=gain] {color:var(--gain)} .ai-pill[data-tone=loss] {color:var(--loss)}
.ai-empty-banner {margin:8px 0; padding:9px 12px; border:1px dashed var(--line); border-radius:9px; background:var(--soft)}
.ai-subhead {margin:14px 0 4px}
.ai-filters {margin:0}
.ai-title-col,.ai-reason {max-width:380px; min-width:140px; white-space:normal; overflow-wrap:anywhere}
.ai-title-col .ai-meta {margin-top:4px}
.ai-compact-wrap .scroll {margin:8px 0 4px}
.ai-drawer {margin-top:0; border:0}
.ai-drawer>summary {padding:0}
.ai-drawer[open]>summary {margin-bottom:12px}
.ai-drawer-meta {display:inline-block; margin-left:6px; font-weight:400}
@media(max-width:540px) {
  .ai-card {padding:11px 12px}
  .ai-source-grid {grid-template-columns:repeat(2,minmax(0,1fr)); gap:7px}
  .ai-source-top {gap:3px 5px}
  .ai-drawer-meta {display:block; margin:4px 0 0}
}
@media(max-width:320px) {.ai-source-grid {grid-template-columns:minmax(0,1fr)}}
main.wrap:has(#view-ai-event:not([hidden])) {width:min(1380px,96%)}
#view-ai-event[data-radar=false] #ai-legacy-drawer,
#view-ai-event[data-radar=false] .ai-legacy-content {display:contents}
#ai-legacy-drawer,.ai-radar-drawer {background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:12px 16px; margin:0}
.ai-legacy-content,.ai-radar-stack {display:grid; gap:18px; grid-template-columns:minmax(0,1fr)}
.ai-radar-intro {margin:8px 0 12px}
.ai-radar-metrics,.ai-radar-facts {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(158px,100%),1fr)); gap:8px}
.ai-radar-metrics>div,.ai-radar-facts>div {background:var(--soft); border:1px solid var(--line); border-radius:9px; padding:8px 10px; min-width:0}
.ai-radar-metrics dd,.ai-radar-facts dd {font-size:14px}
#ai-radar-alert {border-inline-start:4px solid var(--red); background:var(--panel)}
#ai-radar-alert[data-level=medium] {border-inline-start-color:var(--amber)}
#ai-radar-stocks-section {scroll-margin-top:148px}
#ai-radar-trend-changes {display:flex; flex-wrap:wrap; gap:5px 14px; margin:10px 0; padding:8px 10px; border-radius:9px; background:var(--soft); overflow-wrap:anywhere}
#ai-radar-stock-grid {display:grid; grid-template-columns:repeat(auto-fill,minmax(min(220px,100%),1fr)); gap:9px; margin-top:12px}
.ai-radar-tile {width:100%; text-align:start; min-width:0; display:grid; gap:6px; justify-content:stretch; align-content:start; padding:11px 13px; overflow-wrap:anywhere}
.ai-radar-tile .ai-pill,.ai-radar-stack .ai-pill,#ai-stock-modal .ai-pill {white-space:normal}
.ai-radar-tile .ai-card-head {justify-content:space-between}
.ai-radar-tile strong {font-size:16px}
.ai-radar-tile small,.ai-radar-muted {display:block; color:var(--muted); font-weight:400; font-size:12px; overflow-wrap:anywhere}
.ai-radar-layout {display:grid; grid-template-columns:minmax(0,1fr); gap:14px; align-items:start}
@media(min-width:900px) {.ai-radar-layout {grid-template-columns:minmax(0,1.65fr) minmax(0,1fr)}}
.ai-radar-list,.ai-radar-mapped {display:grid; gap:8px; margin-top:12px; grid-template-columns:minmax(0,1fr)}
.ai-radar-mapped {grid-template-columns:repeat(auto-fit,minmax(min(185px,100%),1fr)); margin-top:4px}
.ai-radar-card {display:grid; gap:7px; grid-template-columns:minmax(0,1fr); min-width:0; overflow-wrap:anywhere; background:var(--soft); border:1px solid var(--line); border-radius:10px; padding:10px 12px; scroll-margin-top:148px}
.ai-radar-card p+p {margin-top:0}
.ai-radar-card.is-highlight {outline:2px solid var(--mint); outline-offset:1px}
.ai-radar-mapped .ai-radar-card {background:var(--panel)}
.ai-radar-mapped button {justify-self:start; min-width:55px; padding-inline:9px}
.ai-radar-disclaimer {font-size:12px; color:var(--muted); overflow-wrap:anywhere}
.ai-radar-drawer input:not([type=checkbox]) {display:block; width:100%; min-width:0}
.ai-radar-options {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(160px,100%),1fr)); gap:8px; margin:12px 0}
.ai-radar-options label,.ai-radar-drawer label {display:block; overflow-wrap:anywhere}
.ai-radar-checks {display:flex; flex-wrap:wrap; gap:4px 12px}
.ai-radar-checks label {display:inline-flex; align-items:center; gap:7px}
.ai-radar-checks input {min-height:32px; accent-color:var(--mint)}
#ai-stock-modal {width:min(92%,620px); max-height:90dvh; overflow:auto; overflow-wrap:anywhere; padding:clamp(13px,3vw,23px)}
#ai-stock-modal p {margin-top:6px; font-size:13px}
#ai-stock-modal .ai-radar-facts {margin:8px 0; grid-template-columns:repeat(auto-fit,minmax(min(120px,100%),1fr))}
#ai-stock-modal-content {display:grid; gap:8px; margin-top:8px; grid-template-columns:minmax(0,1fr)}
#ai-stock-modal-disclaimer {border-top:1px solid var(--line); padding-top:8px}
@media(max-width:440px) {.ai-radar-stack,.ai-legacy-content {gap:12px} .ai-radar-metrics {grid-template-columns:minmax(0,1fr)}}
#view-ai-event .ai-desk-grid {display:grid; grid-template-columns:minmax(0,1fr); gap:18px; align-items:start}
#view-ai-event .ai-desk-grid>section {min-width:0; padding:clamp(14px,2vw,23px)}
.ai-desk-events {background:linear-gradient(145deg,var(--panel),var(--bg))}
.ai-cal-col {background:linear-gradient(150deg,var(--soft),var(--panel))}
.ai-desk-events .statline,.ai-cal-col .statline {margin:10px 0}
#ai-watchlist {display:grid; gap:12px}
.ai-event-card {background:var(--soft); border:1px solid var(--line); border-radius:14px; padding:14px 16px; display:grid; gap:9px; min-width:0}
.ai-event-head,.ai-asset-head {display:flex; flex-wrap:wrap; gap:5px 8px; align-items:center; min-width:0}
#view-ai-event .ai-event-head h3 {font-size:15px; overflow-wrap:anywhere}
.ai-event-head time {margin-left:auto; color:var(--muted); font-size:11px; white-space:normal}
.ai-event-summary,.ai-asset-body {color:var(--text); line-height:1.55}
.ai-asset-grid {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(230px,100%),1fr)); gap:9px}
.ai-asset-tile {background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:10px 12px; display:grid; align-content:start; gap:5px; min-width:0}
.ai-asset-head>div>span {font-weight:700}
.ai-asset-head .ai-meta {margin-left:auto}
.ai-event-card p+p {margin-top:0}
.ai-event-head a,.ai-asset-tile a,#ai-catalysts a {overflow-wrap:anywhere; font-size:12px}
.ai-desk-events details {border-top:1px solid var(--line); margin-top:14px; padding-top:10px}
#ai-catalyst-filters {gap:5px}
#ai-catalyst-filters button {padding:5px 7px; min-height:32px; font-size:12px}
#ai-catalysts .scroll {max-height:440px; border:0; margin-top:0}
#ai-catalysts table {white-space:normal; table-layout:fixed; font-size:12px}
#ai-catalysts th,#ai-catalysts td {padding:9px 4px; overflow-wrap:anywhere; vertical-align:top}
#ai-catalysts th {white-space:nowrap}
#ai-catalysts th:first-child {width:48%}
#ai-catalysts th:nth-child(2),#ai-catalysts th:nth-child(3) {width:18%}
#ai-catalysts th:nth-child(4) {width:16%}
.ai-calendar-event {display:grid; gap:4px; min-width:0}
.ai-calendar-meta {display:flex; flex-wrap:wrap; gap:3px 5px; color:var(--muted); font-size:11px}
.ai-calendar-meta time,.ai-calendar-chip {max-width:100%; overflow-wrap:anywhere}
.ai-calendar-chip {border:1px solid var(--line); border-radius:6px; padding:0 3px}
#ai-catalysts .ai-calendar-event>a {display:block; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; font-size:11px}
#ai-catalysts .ai-jump {padding:3px 4px; min-height:26px; white-space:nowrap; font-size:11px}
.ai-event-card {scroll-margin-top:140px; overflow-wrap:anywhere; grid-template-columns:minmax(0,1fr)}
.ai-asset-tile {grid-template-columns:minmax(0,1fr)}
.ai-asset-head>* {min-width:0}
.ai-event-card.is-highlight {outline:2px solid var(--mint); outline-offset:1px}
.ai-exp-bar {display:flex; flex-wrap:wrap; gap:4px 12px; padding:5px 8px; background:var(--panel); border-radius:7px}
.ai-obs-grid {display:grid; grid-template-columns:max-content minmax(0,1fr); gap:4px 9px; margin:0; font-size:12px}
.ai-obs-grid dt {font-weight:650; color:var(--blue)}
.ai-obs-grid dd {margin:0; overflow-wrap:anywhere}
#ai-score-detail-drawer,#ai-plans-drawer,#ai-monitor-drawer {border-top:1px solid var(--line); margin-top:12px; padding-top:10px}
@media(min-width:1040px) {
  #view-ai-event .ai-desk-grid {grid-template-columns:minmax(0,1.68fr) minmax(370px,1fr)}
  .ai-cal-col {position:sticky; top:126px}
}
@media(max-width:540px) {.ai-event-card {padding:11px} .ai-event-head time {width:100%; margin-left:0}}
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
      <!--email_off--><span class="identity">{{ email }}</span><!--/email_off-->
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
  <div class="view" id="view-ai-event" role="tabpanel" aria-labelledby="tab-ai-event" data-radar="false" hidden>
    <section class="ai-overview" aria-labelledby="ai-title">
      <div class="row">
        <h1 id="ai-title">AI 短线交易</h1><span class="badge" id="ai-mode">读取中</span>
        <div class="row" aria-label="数据操作">
          <button id="ai-radar-scan" class="primary" type="button" hidden>扫描 AI 事件</button>
          <button id="ai-tech-scan" type="button" hidden>更新技术面</button>
          <button id="ai-refresh" type="button">刷新</button>
        </div>
      </div>
      <p id="ai-legacy-intro">独立模拟账本，不影响原双策略。事件卡同时显示美东和北京时间。</p>
      <div id="ai-legacy-overview-home"><dl class="stats" id="ai-stats"></dl><p class="ai-meta" id="ai-briefing-meta"></p></div>
      <p class="ai-radar-intro" id="ai-radar-intro" hidden>股票优先 · 根据已收盘的 4H 技术数据和事件线索辅助研判；不生成订单。时间同时显示美东和北京时间。</p>
      <dl class="ai-radar-metrics" id="ai-radar-metrics" hidden></dl>
      <div class="message" id="ai-status" role="status"></div>
      <div class="message" id="ai-radar-action-status" role="status" hidden></div>
    </section>
    <div class="ai-radar-stack" id="ai-radar-main" hidden>
      <section id="ai-radar-alert" aria-labelledby="ai-radar-alert-heading" hidden>
        <div class="row"><h2 id="ai-radar-alert-heading">重大风险提醒</h2><div class="ai-meta">
          <span id="ai-radar-alert-level" class="badge"></span><span id="ai-radar-alert-freshness" class="badge" data-tone="warn" hidden>待复核</span>
        </div></div>
        <div id="ai-radar-alert-content" role="status" aria-atomic="true"></div>
      </section>
      <section id="ai-radar-stocks-section" aria-labelledby="ai-radar-stocks-heading">
        <div class="row"><h2 id="ai-radar-stocks-heading">股票技术面与催化</h2><span class="note" id="ai-radar-stock-count"></span></div>
        <div id="ai-radar-trend-changes" aria-label="趋势变化"></div>
        <div class="statline" id="ai-radar-stock-filters" role="group" aria-label="筛选股票"></div>
        <div id="ai-radar-stock-grid"></div>
      </section>
      <div class="ai-radar-layout">
        <section aria-labelledby="ai-radar-macro-heading">
          <h2 id="ai-radar-macro-heading">宏观风险与关联股票</h2>
          <div id="ai-radar-macro-events" class="ai-radar-list"></div>
        </section>
        <section aria-labelledby="ai-radar-calendar-heading" class="ai-cal-col">
          <h2 id="ai-radar-calendar-heading">经济日历</h2>
          <div id="ai-radar-calendar-filters" class="statline" role="group" aria-label="筛选经济日历"></div>
          <div id="ai-radar-calendar" class="ai-radar-list"></div>
          <p>发布前不展示实际值；「见分析」跳转到相关风险卡。</p>
        </section>
      </div>
      <details id="ai-radar-settings-drawer" class="ai-radar-drawer">
        <summary>雷达设置</summary>
        <form id="ai-radar-settings-form">
          <label>监测股票（逗号或空格分隔）<input id="ai-radar-watchlist" name="watchlist_symbols" type="text" required autocomplete="off" spellcheck="false"></label>
          <div class="ai-radar-options">
            <label>盘前早段 AI（分钟）<input name="premarket_early_interval_minutes" type="number" min="1" step="1" required></label>
            <label>盘前活跃 AI（分钟）<input name="premarket_peak_interval_minutes" type="number" min="1" step="1" required></label>
            <label>盘中 AI（分钟）<input name="intraday_interval_minutes" type="number" min="1" step="1" required></label>
            <label>盘后 AI（分钟）<input name="afterhours_interval_minutes" type="number" min="1" step="1" required></label>
            <label>隔夜 AI（分钟）<input name="overnight_interval_minutes" type="number" min="1" step="1" required></label>
            <label>活跃时段技术面（分钟）<input name="tech_interval_active_minutes" type="number" min="1" step="1" required></label>
          </div>
          <div class="ai-radar-checks">
            <label><input name="notify_major_risk" type="checkbox">重大风险通知</label>
            <label><input name="notify_trend_changes" type="checkbox">趋势变化通知</label>
          </div>
          <div class="actions">
            <button class="primary" id="ai-radar-save-settings" type="submit" disabled>保存雷达设置</button>
            <button id="ai-radar-reset-settings" type="button" disabled>恢复默认设置</button>
          </div>
          <p>恢复默认会清除服务器上的 AI 设置覆盖（含旧版参数）。</p>
          <div class="message" id="ai-radar-settings-result" role="status"></div>
        </form>
      </details>
      <details id="ai-radar-runs-drawer" class="ai-radar-drawer">
        <summary>最近扫描记录</summary><div id="ai-radar-runs" class="ai-radar-list"></div>
      </details>
    </div>
    <dialog id="ai-stock-modal" aria-labelledby="ai-stock-modal-title" aria-describedby="ai-stock-modal-disclaimer">
      <div class="row"><h2 id="ai-stock-modal-title">股票详情</h2><button id="ai-stock-modal-close" type="button" autofocus>关闭</button></div>
      <div id="ai-stock-modal-content"></div>
      <p id="ai-stock-modal-disclaimer" class="ai-radar-disclaimer">仅供研判参考，不构成投资建议或交易指令；不会自动下单，ETF 映射也仅供参考。</p>
    </dialog>
    <details id="ai-legacy-drawer" open>
      <summary id="ai-legacy-summary" hidden>旧版模拟与研究 · 独立于语义雷达</summary>
      <p id="ai-legacy-readonly" hidden>仅保留旧版数据与研究记录；雷达模式下旧版执行和调试操作已停用。</p>
      <div class="ai-legacy-content">
    <section id="ai-legacy-overview" aria-label="旧版模拟概览" hidden></section>
    <section aria-labelledby="ai-trade-heading" class="ai-compact-wrap">
      <h2 id="ai-trade-heading">持仓与执行</h2>
      <div id="ai-positions"></div>
      <details id="ai-plans-drawer" class="ai-drawer">
        <summary>最近交易计划 <span class="note ai-drawer-meta" id="ai-plans-brief"></span></summary>
        <div class="statline ai-filters" id="ai-plan-filters" role="group" aria-label="筛选交易计划"></div>
        <div id="ai-plans"></div>
      </details>
    </section>
    <div class="ai-desk-grid">
      <section aria-labelledby="ai-pool-heading" class="ai-desk-events">
        <h2 id="ai-pool-heading">催化事件与关联标的</h2>
        <p>方向为 1–3 个交易日研判。有 ETF 映射不等于获准入场。</p>
        <div class="statline" id="ai-pool-filters" role="group" aria-label="筛选关联标的"></div>
        <div id="ai-watchlist"></div>
        <details id="ai-transitions-drawer" class="ai-drawer">
          <summary>多空状态变更轨迹 <span class="note ai-drawer-meta" id="ai-transitions-brief"></span></summary>
          <div id="ai-transitions"></div>
        </details>
      </section>
      <section class="ai-cal-col" aria-labelledby="ai-catalysts-heading">
        <h2 id="ai-catalysts-heading">催化日历</h2>
        <div class="statline" id="ai-catalyst-filters" role="group" aria-label="事件时间范围"></div>
        <div id="ai-catalysts"></div>
        <p>官方排期仅提示预计时间，发布前不填实际值。点击域名核对原文，点击「见分析」定位研判卡。</p>
      </section>
    </div>
    <section class="ai-compact-wrap" aria-label="监测明细">
      <details id="ai-analysis-drawer" class="ai-drawer">
        <summary>AI 事件研判明细 <span class="note ai-drawer-meta" id="ai-analysis-summary"></span></summary>
        <div id="ai-analysis" class="ai-cards" role="region" aria-label="AI 研判列表" tabindex="0"></div>
      </details>
      <details id="ai-monitor-drawer" class="ai-drawer">
        <summary>信源与 24 小时筛选结果 <span class="note ai-drawer-meta" id="ai-monitor-brief"></span></summary>
        <p id="ai-funnel"></p>
        <p id="ai-calendar-health" data-tone="warn"></p>
        <div class="ai-source-grid" id="ai-sources"></div>
        <div class="statline ai-filters" id="ai-event-filters" role="group" aria-label="筛选事件"></div>
        <div id="ai-events"></div>
      </details>
    </section>
    <section>
      <details id="ai-settings-drawer" class="ai-drawer">
        <summary>交易参数与风控设置 <span class="note ai-drawer-meta" id="ai-settings-brief"></span></summary>
      <p>百分比按正股方向设置；ETF 委托价为估算，按 ETF 自身报价触发。保存只影响新计划，不改已有挂单和持仓。</p>
      <div class="stats">
        <div><label for="ai-tp-pct">正股止盈（%）</label><input id="ai-tp-pct" type="number" step="0.1" min="0.5" max="25" required></div>
        <div><label for="ai-sl-pct">正股止损（%）</label><input id="ai-sl-pct" type="number" step="0.1" min="0.5" max="10" required></div>
        <div><label for="ai-timing-mode">进场方式</label><select id="ai-timing-mode"><option value="auto">自动选择</option><option value="pullback_limit">回调限价</option><option value="breakout_confirm">突破确认后限价</option><option value="delay_15m">常规盘满 15 分钟再确认</option><option value="range_break">30 分钟事件区间突破</option></select></div>
        <div><label for="ai-stop-type">止损类型</label><select id="ai-stop-type"><option value="STOP_LIMIT">止损限价（跳空可不成交）</option><option value="STOP">止损市价（成交价不保证）</option></select></div>
        <div><label for="ai-shares">每笔股数</label><select id="ai-shares"><option value="1">1 股</option><option value="2">2 股</option></select></div>
        <div><label for="ai-hold-days">最长持仓（交易日）</label><select id="ai-hold-days"><option value="1">1 天</option><option value="2">2 天</option><option value="3">3 天</option></select></div>
        <div><label for="ai-budget">独立预算（USD）</label><input id="ai-budget" type="number" step="0.01" min="0.01" max="1000000" required></div>
        <div><label for="ai-daily-loss">单日亏损金额上限（USD）</label><input id="ai-daily-loss" type="number" step="0.01" min="0.01" max="1000000" required></div>
      </div>
      <p id="ai-risk-cap"></p>
      <details id="ai-advanced-settings"><summary>更多风控与监测参数</summary>
        <div class="stats">
          <div><label for="ai-confirm-min">最低常规盘确认等待（分钟）</label><input id="ai-confirm-min" type="number" min="0" max="60" step="1" required></div>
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
      </details>
    </section>
    <section aria-labelledby="ai-scoreboard-heading" class="ai-compact-wrap">
      <h2 id="ai-scoreboard-heading">前瞻信号计分板与反事实对照</h2>
      <p>盘前从开盘首根完整 5 分钟线收盘计，盘中从信号后的下一根线开盘计。方向分为相对 SPY 的涨跌幅差，看空取反；SPY 自身用绝对涨跌幅。观望只看原始收益，缺失值不计入胜率。</p>
      <dl class="stats" id="ai-scoreboard-stats"></dl>
      <h3>四种进场时机对照</h3>
      <p class="ai-meta" id="ai-timing-note"></p><div id="ai-timing-summary"></div>
      <h3 class="ai-subhead">前瞻配对参数对照</h3>
      <p>不下单。同一信号、同一工具；配对差仅统计基准与候选均已平仓的信号。B 从信号计分锚点起算，不等于策略的常规盘等待。</p>
      <div id="ai-profile-summary"></div>
      <h3 class="ai-subhead">市场反应模式</h3><div id="ai-regime-summary"></div>
      <details id="ai-score-detail-drawer" class="ai-drawer">
        <summary>分组统计、复盘卡与跟踪明细</summary>
        <div id="ai-scoreboard-cohorts"></div>
        <p>联网补证是盘中信号的子集。拦截有效不等于避免的实际亏损；反转贡献只计确定的持有对照。</p>
        <div class="row ai-subhead"><h3>事件复盘卡</h3><span class="note" id="ai-postmortem-count"></span></div>
        <div id="ai-postmortem-cards" class="ai-cards" role="region" aria-label="自动事件复盘卡列表" tabindex="0"></div>
        <h3 class="ai-subhead">最近 50 条跟踪明细</h3><div class="statline" id="ai-scoreboard-filters" role="group" aria-label="筛选计分明细"></div>
        <div id="ai-scoreboard-outcomes"></div>
      </details>
      <details id="ai-research-baseline-drawer" class="ai-drawer">
        <summary>离线基线与分段对照（最长 60 天）</summary>
        <div id="ai-research-baseline"></div>
      </details>
    </section>
    <section id="ai-research-analytics" aria-labelledby="ai-research-heading">
      <div class="row"><h2 id="ai-research-heading">影子研究视图</h2><span class="tag">独立账本 · 不占正常模拟仓位与资金</span></div>
      <p>影子撮合是已完成 5 分钟柱代理，不是 90 秒逐笔成交。缺失和未结不作零收益处理。</p>
      <div class="statline" id="ai-research-windows" role="group" aria-label="研究统计区间">
        <button type="button" data-window="today" aria-pressed="true">今日</button><button type="button" data-window="7d">近 7 个交易日</button>
        <button type="button" data-window="30d">近 30 个交易日</button><button type="button" data-window="60d">近 60 个交易日</button>
      </div>
      <p id="ai-research-note" role="status"></p><dl class="stats" id="ai-research-stats"></dl>
      <h3>漏斗与方向（影子 A 组单信号）</h3><div id="ai-research-cohorts"></div>
      <details><summary>拦截排行与后续表现</summary><div id="ai-research-rejections"></div><div id="ai-research-followup"></div>
        <p>同一信号可能出现在多个研究组；金额不可加总为实际错失收益。</p></details>
      <details><summary>影子 A–G：全期累计已实现盈亏与风险</summary><div id="ai-research-curve"></div><div id="ai-research-arms"></div></details>
      <details><summary>近 60 个交易日信源质量</summary><div id="ai-research-sources"></div></details>
    </section>
    <section aria-labelledby="ai-tools-heading" class="ai-compact-wrap">
      <h2 id="ai-tools-heading">模拟复盘与工具</h2><div id="ai-reviews"></div>
      <details id="ai-tools-drawer"><summary>离线回放与手动调试工具</summary>
        <div class="actions">
          <button id="ai-score-now" type="button">更新信号计分板</button>
          <button id="ai-premarket-scan" type="button">运行一次盘前联网扫描（模拟）</button>
          <button id="ai-scan" type="button">运行一次模拟扫描</button>
          <button id="ai-backtest" type="button">运行合成样本回放</button>
        </div>
        <div class="message" id="ai-tools-status" role="status"></div>
        <p id="ai-replay-note">合成样本仅验功能，不代表历史业绩。</p><div id="ai-replay"></div>
      </details>
    </section>
    <section class="danger"><details id="ai-danger-switch-drawer"><summary>AI 独立实盘许可</summary>
      <p id="ai-switch-note">当前版本必须完成独立账户和保护单验收后才可开通实盘。</p>
      <button id="ai-live-switch" disabled>暂停 AI 新入场</button></details></section>
      </div>
    </details>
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
    if (view !== 'ai-event' && $('ai-stock-modal').open) $('ai-stock-modal').close();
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
  function showAiScale() {
    const tp=$('ai-tp-pct').valueAsNumber, sl=$('ai-sl-pct').valueAsNumber;
    if (!Number.isFinite(tp) || !Number.isFinite(sl)) { $('ai-scale-preview').dataset.tone=''; text('ai-scale-preview',''); return; }
    const labels=['1x','2x（如 NVDL、ANTQ）','3x（如 SOXL、TQQQ）'];
    const buffer=$('ai-stop-buffer').valueAsNumber, min=$('ai-min-rr').valueAsNumber;
    const stopLimit=$('ai-stop-type').value==='STOP_LIMIT';
    const ratios=labels.map((label,i)=>{
      const factor=i+1, target=tp*factor, stop=sl*factor, cost=.26;
      const risk=stop+(stopLimit?buffer*(1-stop/100):0)+cost;
      return {label,target,stop,rr:(target-cost)/risk};
    });
    const warn=Number.isFinite(min) && ratios[0].rr<min;
    $('ai-scale-preview').dataset.tone=warn?'warn':'';
    text('ai-scale-preview',ratios.map(({label,target,stop,rr})=>`${label}：+${+target.toFixed(2)}% / −${+stop.toFixed(2)}% · 净 R:R ${Number.isFinite(rr)?rr.toFixed(2):'—'}`).join('；')+
      '（假设点差 10 bps、单边滑点 8 bps；未计价格取整与手续费）'+(warn?'。1x 低于最低净盈亏比，可能被拦截。':''));
  }
  const aiFields = {
    'ai-tp-pct':'underlying_take_profit_pct','ai-sl-pct':'underlying_stop_loss_pct',
    'ai-timing-mode':'entry_timing_mode','ai-confirm-min':'min_rth_confirm_minutes','ai-stop-type':'stop_order_type','ai-shares':'default_shares',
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
    const complete=Object.entries(aiFields).every(([id,k])=>['entry_timing_mode','stop_order_type'].includes(k)
      ? [...$(id).options].some(o=>o.value===s[k]) : k==='trading_day_only' ? typeof s[k]==='boolean' : Number.isFinite(s[k]));
    lastAiSettings=complete?s:null;
    text('ai-settings-brief',`止盈 +${aiPercent(s.underlying_take_profit_pct)} / 止损 −${aiPercent(s.underlying_stop_loss_pct)} · 预算 ${aiUsd(s.budget_usd)} · 日限 ${s.max_daily_trades} 笔 · ${s.has_overrides ? '服务器覆盖' : '默认参数'}`);
    for (const [id,key] of Object.entries(aiFields)) {
      $(id).value=key==='trading_day_only' ? (s[key]===true?'trading_day':s[key]===false?'24h':'') : s[key]??'';
    }
    if (!complete) text('ai-settings-brief','当前设置不完整，请刷新后再编辑。');
    $('ai-save-settings').disabled=!complete;
    $('ai-reset-settings').disabled=!complete || !s.has_overrides;
    showAiScale();
    showAiRiskCap();
  }
  for (const id of ['ai-tp-pct','ai-sl-pct','ai-stop-type','ai-stop-buffer','ai-min-rr']) $(id).oninput=showAiScale;
  for (const id of ['ai-budget','ai-daily-loss']) $(id).oninput=showAiRiskCap;
  async function sendAiSettings(updates, reset=false) {
    if (radarEnabled) return;
    disable(['ai-save-settings','ai-reset-settings'],true);
    try {
      const {settings}=await api('/api/ai-event/settings'+(reset ? '/reset' : ''),updates);
      fillAiSettings(settings);
      message('ai-settings-result',reset ? '已清除服务器覆盖，恢复仓库默认值。' : '已保存到服务器，服务将自动重读。','good');
      await loadAi();
    } catch (e) { message('ai-settings-result',e.message,'bad'); }
    finally {
      $('ai-save-settings').disabled=radarEnabled||!lastAiSettings;
      $('ai-reset-settings').disabled=radarEnabled||!lastAiSettings?.has_overrides;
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
  const aiSourceNames = {fed:'美联储 Fed',bls:'劳工部 BLS',bea:'商务部 BEA','white-house':'白宫',
    'fda-drugs':'FDA 药品','pr-newswire':'PR Newswire',cnbc:'CNBC','sec-8k':'SEC 8-K',
    finnhub:'Finnhub',alpaca:'Alpaca 新闻','alpaca-ws':'Alpaca 实时流'};
  const aiEventStates = {ANALYZED:['已分析','good'],QUEUED:['待分析','warn'],DEFERRED:['待时机','warn'],
    AWAITING_EVIDENCE:['待核实','warn'],LOW_SCORE:['低分跳过'],EXPIRED:['已过期'],NO_TIMESTAMP:['缺少时间'],CLOCK_SKEW:['时间异常','bad']};
  const aiKinds = {earnings:'财报',macro:'宏观',policy:'政策',regulatory:'监管',corporate:'公司',other:'其他'};
  const aiPricedIn = {FRESH:'未充分定价',PRICED_IN:'已定价否决',INSUFFICIENT_DATA:'行情不足'};
  const aiVerifyReasons = {WEB_SEARCH_VERIFIED:'联网核实',WEB_SEARCH_NO_EVIDENCE:'引用不匹配',WEB_SEARCH_UNVERIFIED:'首发或来源不明',WEB_SEARCH_STALE_EVENT:'首发已过期',THESIS_SUPERSEDED:'研判已更新',PRIMARY_DOCUMENT_RETRIEVED:'已核实原文',AWAITING_PRIMARY_DOCUMENT:'未获一手原文',EXPIRED:'已过期'};
  const aiPlanReasons = {...aiVerifyReasons,...aiPricedIn,ANALYSIS_WATCH:'研判后观望',PULLBACK_LIMIT:'回调限价',
    BREAKOUT_CONFIRM:'突破确认',DELAY_15M:'延迟 15 分钟确认',RANGE_BREAK:'30 分钟区间突破',WAIT_FOR_RTH:'等待常规盘',WAIT_FOR_ENTRY_TIMING:'等待进场时机',MACRO_VETO:'宏观风控否决',
    EVENT_PRICE_DIVERGENCE:'价格走势与事件方向背离',NO_APPROVED_ASSET:'无获准标的',NO_LIQUID_ETF_OR_ENTRY:'缺少合适的 ETF 或入场价',
    LEVERAGE_MISMATCH:'ETF 杠杆不符',RR_BELOW_MINIMUM:'净盈亏比低于门槛',RISK_REWARD_OR_LEVELS_VETO:'盈亏比或止盈止损不达标',MARKET_DATA_NOT_CONFIGURED:'未配置行情',
    MARKET_INPUT_UNAVAILABLE:'行情暂不可用',ENTRY_WINDOW_CLOSED:'入场窗口已结束',EVENT_EXPIRED_OR_UNKNOWN_TIME:'事件过期或时间不明',
    NOT_VERIFIED:'核实未达门槛',DIRECTION_OR_CONFIDENCE_VETO:'方向或置信度未达门槛',MISSING_EVENT_REFERENCE_OR_QUOTE:'缺少事件参考价或报价',
    NO_TIMELY_BENCHMARK:'缺少及时的对照行情',EVENT_REVISION_REVIEW_ONLY:'事件修订，仅复核'};
  const aiStances = {LONG:['看多','gain'],SHORT:['看空','loss'],WATCH:['观望']};
  const aiPosStates = {WORKING:'挂单中',OPEN:'持仓中',CLOSED:'已平仓',EXPIRED:'委托超时',INTENT:'待确认',UNKNOWN:'结果待确认',
    SUBMIT_UNKNOWN:'提交结果待确认',RECONCILIATION_REQUIRED:'需对账',EXIT_WORKING:'离场委托中',PARTIAL:'部分成交',
    SUBMITTING:'提交中',ENTRY_PENDING:'入场待成交',EXIT_PENDING:'离场待成交'};
  const aiProtection = {PAPER_VIRTUAL:'模拟保护',NATIVE_OCO:'券商组合保护',TRIGGER_OCO:'入场触发组合保护',
    POST_FILL_OCO:'成交后组合保护',STANDALONE_STOP:'独立止损',UNVERIFIED:'保护待核实',
    UNCONFIRMED:'保护待确认',PARTIAL_ENTRY_NEEDS_CHECK:'部分成交待核对',NO_FILL:'未成交',POSITION_FLAT:'已无持仓',
    PENDING_CONFIRMATION:'等待确认保护',FALLBACK_PENDING:'独立保护待确认',BROKER_STOP_ACTIVE:'券商止损在单',UNKNOWN:'保护状态未知'};
  const aiExitReasons = {THESIS_REVERSAL:'研判反转平仓',TAKE_PROFIT:'止盈',STOP_LIMIT:'止损限价',STOP:'止损市价',TIME_EXIT:'到期平仓'};
  const aiModes = {paper:'模拟',preview:'预检',live:'实盘'};
  const aiDatasets = {SYNTHETIC_DEMO_FIXTURE:'合成样本',RECORDED_BUY_SUBSET_PIT_REPLAY:'已记录的买入计划',
    USER_SUPPLIED_PIT_REPLAY:'外部时点数据'};
  const aiClock = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',
    hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  const aiMoney = new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',minimumFractionDigits:0,maximumFractionDigits:2});
  const aiUsd = n => Number.isFinite(n) ? aiMoney.format(n) : '—';
  const aiPercent = n => Number.isFinite(n) ? `${+n.toFixed(2)}%` : '—';
  const aiCount = n => Number.isSafeInteger(n) && n>=0 ? n : '—';
  const aiText = s => typeof s==='string' ? s.trim() : '';
  const mappedAi = (labels,key,fallback) => typeof key==='string' && Object.hasOwn(labels,key) ? labels[key] : fallback;
  function fmtLatency(v) {
    if (!Number.isFinite(v) || v<0) return '—';
    if (v<1000) return `${Math.round(v)} 毫秒`;
    if (v<60_000) return `${(v/1000).toFixed(1)} 秒`;
    if (v<3_600_000) return `${v<600_000 ? (v/60_000).toFixed(1) : Math.round(v/60_000)} 分钟`;
    if (v<86_400_000) return `${(v/3_600_000).toFixed(1)} 小时`;
    return `${(v/86_400_000).toFixed(1)} 天`;
  }
  function timeNode(raw) {
    const date=new Date(raw);
    if (!raw || !Number.isFinite(date.getTime())) return '—';
    const parts = d => Object.fromEntries(aiClock.formatToParts(d).map(p=>[p.type,p.value]));
    const at=parts(date), now=parts(new Date());
    const sameYear=at.year===now.year, sameDay=sameYear && at.month===now.month && at.day===now.day;
    const day=`${at.month}-${at.day}`, hm=`${at.hour}:${at.minute}`;
    const node=el('time',sameDay ? hm : sameYear ? `${day} ${hm}` : `${at.year}-${day}`);
    node.dateTime=date.toISOString();
    node.title=`${clock.format(date)} 北京时间`;
    return node;
  }
  function cleanHeadline(title) {
    if (typeof title!=='string' || !title.trim()) return '未记录事件标题';
    return /^8-K(?:\/A)?\b/i.test(title) ? title.replace(/(?:\s+\((?:\d{6,10}|Filer|Subject)\))+\s*$/i,'') : title;
  }
  function aiPill(label,tone='') {
    const badge=el('span',label,'ai-pill');
    badge.dataset.tone=tone;
    return badge;
  }
  function aiCodeLabel(labels,code,fallback) {
    const node=el('span',mappedAi(labels,code,fallback));
    if (code) node.title=code;
    return node;
  }
  function aiEmpty(id,label) { $(id).replaceChildren(el('p',label,'ai-empty-banner')); }
  const aiFocusStates = new Set(['ANALYZED','QUEUED','DEFERRED','AWAITING_EVIDENCE']);
  let aiEventFilter='focus', aiPlanFilter='all';
  const aiEventChoices = [
    ['focus','重点关注',e=>aiFocusStates.has(e.state)||e.subjects?.length>0],
    ['all','全部',()=>true],['analyzed','已分析',e=>e.state==='ANALYZED'],
    ['low','低分或过期',e=>['LOW_SCORE','EXPIRED'].includes(e.state)]
  ];
  const aiPlanChoices = [['all','全部',()=>true],['buy','买入计划',p=>p.action==='BUY'],['watch','观望',p=>p.action==='WATCH']];
  function renderAiFilters(id,choices,selected,data,setFilter) {
    const group=$(id);
    if (!group.childElementCount) for (const [key] of choices) {
      const btn=el('button');
      btn.type='button';
      btn.onclick=()=>setFilter(key);
      group.append(btn);
    }
    choices.forEach(([key,label,matches],i)=>{
      const btn=group.children[i];
      btn.textContent=`${label} ${data.filter(matches).length}`;
      btn.setAttribute('aria-pressed',String(key===selected));
    });
    return data.filter(choices.find(([key])=>key===selected)[2]);
  }
  function relatedAiTitle(id,verification) {
    const event=aiData.events.find(e=>e.id===id);
    const evidence=verification ?? aiData.analyses.find(a=>a.event_id===id)?.verification;
    return cleanHeadline(event?.headline ?? evidence?.evidence?.[0]?.title);
  }
  function aiSourceState(s) {
    const error=typeof s.last_error==='string'?s.last_error:s.last_error?'UNKNOWN':'';
    if (error.startsWith('ACCESS_BLOCKED')) return ['blocked','已停采','bad','源站访问受限'];
    if (error==='OUTSIDE_MONITOR_WINDOW') return ['idle','暂停','', '监测窗口外'];
    if (error) return ['error','采集异常','warn','请核对信源'];
    if (s.last_ok) return ['ok','最近采集成功','good',''];
    return ['idle','等待采集','','尚无采集记录'];
  }
  function renderAiSources(sources) {
    if (!sources.length) { aiEmpty('ai-sources','尚无信源运行记录'); return; }
    $('ai-sources').replaceChildren(...sources.map(s=>{
      const [state,status,tone,reason]=aiSourceState(s);
      const card=el('div',null,'ai-source-card');
      const top=el('div',null,'ai-source-top');
      const dot=el('span',null,'ai-dot');
      dot.dataset.tone=tone;
      dot.setAttribute('aria-hidden','true');
      card.dataset.state=state;
      top.append(dot,el('strong',mappedAi(aiSourceNames,s.source,'其他信源')),el('small',status));
      const t=timeNode(s.last_ok);
      const meta=el('div',null,'ai-meta');
      if (reason) meta.append(reason);
      else if (s.realtime_seen>0) meta.append(`实时 ${s.realtime_seen} 条`,Number.isFinite(s.p95_ingest_ms) ? `· p95 ${fmtLatency(s.p95_ingest_ms)}` : '');
      else meta.append(s.bootstrap_seen>0 ? `预热 ${s.bootstrap_seen} 条 · 等待增量` : '暂无实时增量');
      if (s.last_ok) meta.append('·',t);
      card.title=[s.source,s.last_error,`p50 ${fmtLatency(s.p50_ingest_ms)}`,`p95 ${fmtLatency(s.p95_ingest_ms)}`,t.title].filter(Boolean).join(' · ');
      card.append(top,meta);
      return card;
    }));
  }
  function renderAiEvents() {
    const events=renderAiFilters('ai-event-filters',aiEventChoices,aiEventFilter,aiData.events,key=>{
      aiEventFilter=key; renderAiEvents();
    });
    if (!events.length) { aiEmpty('ai-events',aiEventFilter==='focus' ? '暂无重点事件，可切换到「全部」查看。' : '当前筛选无事件。'); return; }
    const plans=new Map(aiData.plans.map(p=>[p.event_id,p]));
    table('ai-events',['收到时间','事件','来源','评分','状态'],events.map(e=>{
      const title=el('div',cleanHeadline(e.headline),'ai-title-col');
      const meta=el('div',null,'ai-meta');
      meta.append(mappedAi(aiKinds,e.kind,'其他'),...(e.subjects??[]).map(t=>aiPill(aiSym(t))));
      title.append(meta);
      const state=el('div',aiPill(...mappedAi(aiEventStates,e.state,['待确认'])));
      state.title=e.state;
      const pricing=plans.get(e.id)?.priced_in?.status;
      if (pricing) state.append(el('small',mappedAi(aiPricedIn,pricing,'定价待确认')));
      const first=e.evidence[0];
      const source=el('div',first ? mappedAi(aiSourceNames,first.source,'其他信源') : '—');
      if (e.evidence.length>1) source.append(el('small',`${e.evidence.length} 则报道`));
      return [timeNode(e.first_seen),title,source,e.score,state];
    }),[3]);
  }
  function renderAiPositions(data) {
    if (!data.length) { aiEmpty('ai-positions','当前空仓 · 暂无持仓或活跃挂单'); return; }
    table('ai-positions',['ETF / 模式','股数','成交 / 限价','状态','保护方式'],data.map(p=>[
      pair(p.ticker,mappedAi(aiModes,p.mode,'未知模式')),p.filled_qty ?? p.qty,usd(p.entry),
      pair(aiCodeLabel(aiPosStates,p.state,'状态待确认'),mappedAi(thesisActions,p.thesis_warning,'')),p.protection ? aiCodeLabel(aiProtection,p.protection,'保护待核实') : '—'
    ]),[1,2]);
  }
  function renderAiPlans() {
    const data=renderAiFilters('ai-plan-filters',aiPlanChoices,aiPlanFilter,aiData.plans,key=>{
      aiPlanFilter=key; renderAiPlans();
    });
    if (!data.length) { aiEmpty('ai-plans','当前筛选无交易计划。'); return; }
    table('ai-plans',['时间','关联事件','结论','ETF / 数量','买入限价','止盈 / 止损','最晚离场'],data.map(p=>{
      const buy=p.action==='BUY';
      const code=buy && p.entry_timing || p.reason;
      const conclusion=el('div',aiPill(buy?'买入计划':'观望',buy?'good':''),'ai-reason');
      const why=el('small',mappedAi(aiPlanReasons,code,code ? '其他原因' : ''));
      if (code) why.title=code;
      conclusion.append(why);
      if (!buy && code==='RR_BELOW_MINIMUM' && Number.isFinite(p.rr) && Number.isFinite(p.rr_minimum)) {
        const charges=[Number.isFinite(p.rr_spread_bps)?`点差 ${+p.rr_spread_bps.toFixed(2)} bps`:'',
          Number.isFinite(p.rr_buffer_pct)?`缓冲 ${aiPercent(p.rr_buffer_pct)}`:''].filter(Boolean);
        const instrument=[aiText(p.ticker),Number.isInteger(p.leverage)?`${p.leverage}x`:''].filter(Boolean).join(' ');
        conclusion.append(el('small',`${instrument?instrument+' · ':''}${p.rr.toFixed(3)} < ${p.rr_minimum.toFixed(3)}`),
          el('small',charges.join(' · ')));
      }
      const levels=p.target ? pair(`${usd(p.target)} / ${usd(p.stop)}`,p.stop_order_type==='STOP'?'止损市价':'止损限价') : '—';
      if (p.target && p.underlying_target) levels.title=`正股参考止盈 / 止损：${usd(p.underlying_target)} / ${usd(p.underlying_stop)}`;
      return [timeNode(p.created_at),el('div',relatedAiTitle(p.event_id),'ai-title-col'),conclusion,
              buy && p.ticker ? `${p.ticker} ${p.leverage}x · ${p.qty} 股` : '—',buy ? usd(p.entry || null) : '—',levels,timeNode(p.exit_deadline)];
    }),[4,5]);
  }
  function renderAiAnalysis(data) {
    const verified=data.filter(x=>x.verification.verified).length;
    text('ai-analysis-summary',data.length ? `${data.length} 条研判 · ${verified} 条已核实` : '');
    if (!data.length) { aiEmpty('ai-analysis','暂无研判，事件通过筛选后会显示在这里。'); return; }
    const events=new Map(aiData.events.map(e=>[e.id,e])), plans=new Map(aiData.plans.map(p=>[p.event_id,p]));
    $('ai-analysis').replaceChildren(...data.map(x=>{
      const a=x.analysis, v=x.verification, l=x.latency;
      const card=el('article',null,'ai-card');
      const head=el('div',aiPill(...mappedAi(aiStances,a.stance,['待确认'])),'ai-card-head');
      if (a.confidence>0) head.append(el('small',`置信度 ${aiPercent(Math.round(a.confidence*100))}`));
      if (l.backlog) head.append(aiPill('积压补分析'));
      const at=plans.get(x.event_id)?.created_at ?? events.get(x.event_id)?.first_seen ?? v.evidence[0]?.published_at;
      if (at) head.append(timeNode(at));
      const title=el('h3',relatedAiTitle(x.event_id,v),'ai-card-title');
      const info=el('div',mappedAi(aiVerifyReasons,v.reason,v.verified?'已核实':'待核实'),'ai-meta');
      const origins=[...new Set(v.evidence.map(e=>e.origin).filter(Boolean))];
      if (origins.length) info.append(`· ${origins.join('、')}`);
      if (Number.isFinite(l.verification_ms)) info.append(`· 核实 ${fmtLatency(l.verification_ms)}`);
      if (Number.isFinite(l.analysis_ms)) info.append(`· 分析 ${fmtLatency(l.analysis_ms)}`);
      card.append(head,title,info);
      if (a.summary) {
        const summaryCode={MODEL_OUTPUT_REJECTED:'模型输出未通过校验',MODEL_UNAVAILABLE:'模型暂不可用',AI_NOT_CONFIGURED:'未配置模型',
          EVIDENCE_NOT_VERIFIED:'证据尚未核实',...aiVerifyReasons};
        card.append(el('p',mappedAi(summaryCode,a.summary,a.summary),'ai-card-body'));
      }
      const lines=[['影响路径',a.paths.map(p=>p.chain).filter(Boolean).join('；')],
        ['关注标的',a.assets.map(p=>`${aiSym(p.underlying)} ${mappedAi(aiStances,p.direction,['未知'])[0]} ${aiPercent(Math.round(p.confidence*100))} · ${aiCount(p.hold_days)} 日`).join('；')],
        ['定价假设',a.pricing_hypothesis],['风险',a.risks.filter(Boolean).join('；')]].filter(([,value])=>value);
      if (lines.length) {
        const details=el('details',el('summary','查看影响、标的与风险'),'ai-card-details');
        for (const [label,value] of lines) details.append(el('p',`${label}：${value}`));
        card.append(details);
      }
      return card;
    }));
  }
  let poolFilter='all', catalystFilter='all';
  const thesisActions={NONE:'—',CANCELED_WORKING:'撤销挂单',CLOSED_OPPOSITE:'已平反向仓',PENDING_REVERSAL_CLOSE:'等待平仓',
    REVERSAL_WATCH_ONLY:'反转待确认',WATCH_WARNING:'降为观望，保留保护',ALERT_ONLY:'仅提示',DOWNGRADED_TO_WATCH:'降为观望'};
  const safeArr = v => Array.isArray(v) ? v.filter(x=>x!=null) : [];
  const safeObj = v => (v && typeof v==='object' && !Array.isArray(v)) ? v : {};
  const records = v => safeArr(v).filter(x=>safeObj(x)===x);
  const unsafeSourceSuffixes=['.local','.localhost','.internal','.localdomain','.lan','.home','.home.arpa',
    '.corp','.intranet','.private','.arpa'];
  function aiSourceUrl(x) {
    try {
      if (x.verified_citation===false) return null;
      const raw=x.source_url;
      if (typeof raw!=='string' || raw.length>2048 || raw.includes(String.fromCharCode(92)) ||
          [...raw].some(c=>c.charCodeAt(0)<=32 || c.charCodeAt(0)===127)) return null;
      const url=new URL(raw);
      const host=url.hostname;
      if (url.protocol==='https:' && !url.username && !url.password && (!url.port || url.port==='443') &&
          /^(?:[a-z0-9-]+\.)+[a-z]{2,63}$/.test(host) && !unsafeSourceSuffixes.some(s=>host.endsWith(s))) {
        return url;
      }
    } catch {}
    return null;
  }
  function aiLink(x) {
    const url=aiSourceUrl(x);
    if (!url) return '来源待核实';
    const a=el('a',url.hostname+' ↗');
    a.href=url.href; a.target='_blank'; a.rel='noopener noreferrer'; a.title=url.hostname;
    return a;
  }
  const aiSymbolMap={SP500:'SPY',NASDAQ100:'QQQ',SEMICONDUCTORS:'SOXX',FINANCIALS:'XLF',ENERGY:'XLE',
    CRUDE_OIL:'USO',BIOTECH:'XBI',SMALL_CAP:'IWM',LONG_TREASURY:'TLT',GOLD:'GLD',BITCOIN:'IBIT',SILVER:'SLV',DOW30:'DIA'};
  const aiSym=s=>mappedAi(aiSymbolMap,s,aiText(s)||'—');
  function aiSymNode(s) {
    const label=aiSym(s);
    const node=el('span',label);
    if (s && label!==s) node.title=s;
    return node;
  }
  const aiClockEt = new Intl.DateTimeFormat('zh-CN',{timeZone:'America/New_York',month:'2-digit',day:'2-digit',
    hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
  function deskTime(raw,calendar,zone) {
    const stamp=deskTimeKey(raw);
    if (stamp===null) return '';
    const date=new Date(stamp);
    const p=Object.fromEntries(calendar.formatToParts(date).map(x=>[x.type,x.value]));
    return `${p.month}-${p.day} ${p.hour}:${p.minute} ${zone}`;
  }
  const etTimeLabel=raw=>deskTime(raw,aiClockEt,'ET') || '时间待定';
  const dualTimeLabel=raw=>[deskTime(raw,aiClockEt,'ET'),deskTime(raw,aiClock,'北京')].filter(Boolean).join(' / ') || '时间待定';
  const deskTimeKey=raw=>typeof raw==='string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d.*(?:Z|[+-]\d\d:\d\d)$/.test(raw)
    && Number.isFinite(Date.parse(raw))?Date.parse(raw):null;
  function eventMatches(card,row) {
    const at=deskTimeKey(row.event_time), prior=deskTimeKey(card.event_time);
    const title=cleanHeadline(row.title || row.event_title);
    if (at!==prior) return false;
    const href=aiSourceUrl(row)?.href;
    const other=aiSourceUrl(card)?.href;
    if (href && other && href!==other) return false;
    if ((card.kind==='macro' || row.kind==='macro') && title!==card.title) return false;
    return (title!=='未记录事件标题' && title===card.title) || !!(at!==null && href && other===href);
  }
  const eventKey=card=>JSON.stringify([deskTimeKey(card.event_time),aiSourceUrl(card)?.href,card.title]);
  const catalystFields=['impact_level','market_expectation','actual_value','previous_value','daily_view','intraday_view'];
  function catalystValue(row,k) {
    if (row.verified_citation!==true || !aiSourceUrl(row) || typeof row[k]!=='string' || row[k].length>260) return '';
    if (k==='actual_value' && (deskTimeKey(row.event_time)===null || deskTimeKey(row.event_time)>(deskTimeKey(aiData.as_of)??Date.now()))) return '';
    const value=row[k].trim();
    return ['未知','待核查','未公布','未发布','—'].includes(value) || /https?:\/\//i.test(value) ? '' : value;
  }
  function groupDeskEvents(catalysts,pool,showUnlinked) {
    const cards=[];
    for (const row of [...catalysts,...pool]) {
      let card=cards.find(x=>eventMatches(x,row));
      if (!card) {
        card={title:cleanHeadline(row.title || row.event_title),event_time:row.event_time,kind:row.kind,
              summary:row.summary,source_url:aiSourceUrl(row)?.href,assets:[]};
        cards.push(card);
      }
      card.summary ||= row.summary;
      card.kind ||= row.kind;
      card.event_time ||= row.event_time;
      card.source_url ||= aiSourceUrl(row)?.href;
      for (const key of catalystFields) card[key] ||= catalystValue(row,key);
      if (row.underlying && !card.assets.some(x=>aiSym(x.underlying)===aiSym(row.underlying))) card.assets.push(row);
    }
    return cards.filter(x=>showUnlinked || x.assets.length).sort((a,b)=>(deskTimeKey(b.event_time)??0)-(deskTimeKey(a.event_time)??0));
  }
  const deskDirection={LONG:['多头','gain'],SHORT:['空头','loss'],WATCH:['观望']};
  function renderDeskCard(card,latest) {
    const article=el('article',null,'ai-event-card');
    article.dataset.eventKey=eventKey(card);
    article.tabIndex=-1;
    const headline=el('div',null,'ai-event-head');
    const impact=mappedAi({high:['高影响','warn'],medium:['中影响',''],low:['低影响','']},card.impact_level,null);
    if (impact) headline.append(aiPill(...impact));
    headline.append(aiPill(mappedAi(aiKinds,card.kind,'事件')),el('h3',card.title));
    const headerLink=aiSourceUrl(card)?.href;
    if (headerLink) headline.append(aiLink(card));
    const time=el('time',dualTimeLabel(card.event_time));
    if (deskTimeKey(card.event_time)!==null) time.dateTime=new Date(card.event_time).toISOString();
    headline.append(time);
    article.append(headline);
    if (card.summary) article.append(el('p',card.summary,'ai-event-summary'));
    const data=el('div',null,'ai-exp-bar ai-meta');
    for (const [key,label] of [['market_expectation','市场预期'],['actual_value','实际'],['previous_value','前值']]) {
      if (card[key]) data.append(el('span',`${label}：${card[key]}`));
    }
    if (data.childElementCount) article.append(data);
    const obs=el('dl',null,'ai-obs-grid');
    for (const [key,label] of [['daily_view','日线'],['intraday_view','盘中']]) {
      if (card[key] && card[key]!==card.summary) obs.append(el('dt',label),el('dd',card[key]));
    }
    if (obs.childElementCount) article.append(obs);
    if (card.assets.length) {
      const grid=el('div',null,'ai-asset-grid');
      const linked=new Set(headerLink?[headerLink]:[]);
      for (const x of card.assets) {
        const tile=el('div',null,'ai-asset-tile');
        const head=el('div',null,'ai-asset-head');
        const conf=Number.isFinite(x.confidence)?aiPercent(Math.round(x.confidence*100)):'';
        const hold=Number.isFinite(x.hold_days)?`${x.hold_days} 日`:'';
        head.append(pair(aiSymNode(x.underlying),x.in_catalog?'有 ETF 映射':'池外观察'),
          aiPill(...mappedAi(deskDirection,x.direction,['待确认'])),el('span',[conf,hold].filter(Boolean).join(' · '),'ai-meta'));
        const aiEtfHint=safeObj(aiData.etf_hints);
        const hint=safeArr(safeObj(aiEtfHint[x.underlying])[x.direction])[0];
        if (x.in_catalog && hint && typeof hint.ticker==='string' && Number.isInteger(hint.leverage)) {
          const label=el('small',`${hint.ticker} ${hint.leverage>0?'+':''}${hint.leverage}x`);
          label.title='映射预览，非入场许可';
          head.firstChild.querySelector('small').replaceChildren(label.textContent);
          head.firstChild.querySelector('small').title=label.title;
        }
        const move=latest.get(aiSym(x.underlying));
        if (move && move.to_direction===x.direction && move.from_direction && move.from_direction!=='NONE' && move.from_direction!==move.to_direction)
          head.append(aiPill(`${mappedAi(deskDirection,move.from_direction,['未知'])[0]} → ${mappedAi(deskDirection,move.to_direction,['未知'])[0]}`));
        tile.append(head);
        if (x.rationale && x.rationale!==card.summary) tile.append(el('p',x.rationale,'ai-asset-body'));
        if (x.pricing_hypothesis && ![x.rationale,card.summary].includes(x.pricing_hypothesis))
          tile.append(el('p',x.pricing_hypothesis,'ai-meta'));
        const risks=[...new Set(safeArr(x.risks).filter(r=>typeof r==='string' && r.trim()))];
        if (risks.length) tile.append(el('p','风险：'+risks.join('；'),'ai-meta'));
        const link=aiSourceUrl(x)?.href;
        if (link && !linked.has(link)) { tile.append(aiLink(x)); linked.add(link); }
        grid.append(tile);
      }
      article.append(grid);
    }
    return article;
  }
  function jumpToCatalyst(row) {
    const find=()=>{
      const cards=groupDeskEvents(aiData.recent_catalysts,aiData.watchlist,true);
      const card=cards.find(x=>eventMatches(x,row));
      return card && [...$('ai-watchlist').children].find(node=>node.dataset.eventKey===eventKey(card));
    };
    let target=find();
    if (!target && poolFilter!=='all') { poolFilter='all'; renderResearch(); target=find(); }
    if (!target) return;
    for (const card of $('ai-watchlist').children) card.classList.toggle('is-highlight',card===target);
    target.focus({preventScroll:true});
    target.scrollIntoView({block:'start',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'});
  }
  function renderResearch() {
    const d=aiData, b=safeObj(d.briefing), c=safeObj(d.briefing_config);
    const status=mappedAi({COMPLETED:'已完成',RUNNING:'进行中',FAILED:'失败'},b.status,'未运行');
    text('ai-briefing-meta',aiText(c.premarket_time_et)?`${b.kind==='premarket_manual'?'手动研究 / ':''}盘前 ${c.premarket_time_et} ET · ${c.enabled?status:'联网已关闭'} ${timeLabel(b.at)} · 配额 ${aiCount(b.day_used??0)}/${aiCount(c.calls_per_day)} 今日 · ${aiCount(b.hour_used??0)}/${aiCount(c.calls_per_hour)} 近一小时`:'');
    const side=k=>aiPill(...mappedAi(aiStances,k,['未入池']));
    const pool=renderAiFilters('ai-pool-filters',[['all','全部',()=>true],['long','看多',x=>x.direction==='LONG'],
      ['short','看空',x=>x.direction==='SHORT'],['watch','观望',x=>x.direction==='WATCH'],
      ['other','池外',x=>!x.in_catalog]],poolFilter,safeArr(d.watchlist),k=>{poolFilter=k;renderResearch();});
    const transitions=safeArr(d.watchlist_transitions);
    const recent=safeArr(d.recent_catalysts), upcoming=safeArr(d.upcoming_catalysts);
    const latest=new Map();
    for (const x of transitions) if (!latest.has(aiSym(x.underlying))) latest.set(aiSym(x.underlying),x);
    const cards=groupDeskEvents(recent,pool,poolFilter==='all');
    if (cards.length) $('ai-watchlist').replaceChildren(...cards.map(x=>renderDeskCard(x,latest)));
    else aiEmpty('ai-watchlist',poolFilter==='all'?'暂未收到可展示的催化。':'当前筛选暂无关联标的。');
    text('ai-transitions-brief',`${transitions.length} 条`);
    table('ai-transitions',['变更时间','标的','状态变化','触发事件','模拟仓动作'],transitions.map(x=>{
      const move=el('div',side(x.from_direction)); move.append(' → ',side(x.to_direction));
      return [timeNode(x.at),aiSymNode(x.underlying),move,el('span',cleanHeadline(x.event_title),'ai-title-col'),mappedAi(thesisActions,x.position_action,'—')];
    }),[]);
    const asOf=deskTimeKey(d.as_of)??Date.now();
    const future=(x,days)=>deskTimeKey(x.event_time)>asOf && deskTimeKey(x.event_time)<=asOf+days*86400000;
    const official=d.official_schedule.filter(x=>future(x,30) && aiText(x.title) &&
      aiSourceUrl(x)?.hostname===mappedAi({BLS:'www.bls.gov',BEA:'www.bea.gov',FED:'www.federalreserve.gov'},x.source_org,''))
      .map(x=>({...x,upcoming:true,scheduled:true}));
    const calendar=[...official,...upcoming.filter(x=>!official.some(o=>o.title===x.title &&
        deskTimeKey(o.event_time)===deskTimeKey(x.event_time) && aiSourceUrl(o)?.href===aiSourceUrl(x)?.href))
      .map(x=>({...x,upcoming:true,scheduled:false})),...recent.map(x=>({...x,upcoming:false,scheduled:false}))];
    const events=renderAiFilters('ai-catalyst-filters',[['all','全部',()=>true],
      ['next','未来 1 周',x=>x.upcoming && future(x,7)],
      ['recent','近 2 天',x=>!x.upcoming],['scheduled','官方 30 天',x=>x.scheduled]],
      catalystFilter,calendar,k=>{catalystFilter=k;renderResearch();});
    events.sort((a,b)=>Number(b.upcoming)-Number(a.upcoming) || (a.upcoming
      ? (deskTimeKey(a.event_time)??Infinity)-(deskTimeKey(b.event_time)??Infinity)
      : (deskTimeKey(b.event_time)??0)-(deskTimeKey(a.event_time)??0)));
    table('ai-catalysts',['事件 · 美东时间','实际','预测','前值'],events.map(x=>{
      const main=el('div',el('strong',cleanHeadline(x.title)),'ai-calendar-event');
      const time=el('time',etTimeLabel(x.event_time));
      if (deskTimeKey(x.event_time)!==null) time.dateTime=new Date(x.event_time).toISOString();
      const meta=el('div',time,'ai-calendar-meta');
      meta.append(el('span',x.scheduled?`${x.source_org} 排期`:mappedAi(aiKinds,x.kind,'其他'),'ai-calendar-chip'));
      for (const sym of new Set(safeArr(x.symbols).filter(s=>typeof s==='string').map(aiSym)))
        meta.append(el('span',sym,'ai-calendar-chip'));
      main.append(meta);
      if (aiSourceUrl(x)) main.append(aiLink(x));
      const jump=el('button','见分析','ai-jump');
      jump.type='button'; jump.setAttribute('aria-label',`查看研判：${cleanHeadline(x.title)}`);
      jump.onclick=()=>jumpToCatalyst(x);
      if (!x.upcoming) main.append(jump);
      return [main,x.upcoming?'—':catalystValue(x,'actual_value') || '—',
              catalystValue(x,'market_expectation') || '—',catalystValue(x,'previous_value') || '—'];
    }),[],'暂无所选日程');
  }
  let scoreFilter='all';
  const regimes={EXHAUSTION:['即时透支','warn'],DIVERGENCE:['消息背离','bad'],WAIT_AND_SEE:['犹豫等待确认',''],DRIFT_CONFIRMED:['顺向延续','good'],WATCH_NEUTRAL:['观望中性','']};
  const timings={A_IMMEDIATE:'A 立即进场',B_DELAY_15M:'B 延迟 15 分钟',C_NEXT_OPEN:'C 次日 09:35 ET',D_RANGE_BREAK:'D 区间突破',NO_TRADE:'不交易最优'};
  function renderPostmortems(board) {
    const {by_regime,by_timing,reviews:rows,summary}=safeObj(board);
    const modes=records(by_regime),times=records(by_timing),reviews=records(rows),s=safeObj(summary);
    table('ai-regime-summary',['反应模式','样本','T+1 胜率 / 均分','T+3 胜率 / 均分','分类后 T+1 / T+3 胜率','平均 MFE / MAE','先止损后兑现'],modes.map(x=>[
      aiPill(...mappedAi(regimes,x.key,[x.key||'未知',''])),x.count,pair(aiPercent(x.t1_hit),aiPercent(x.t1_avg)),pair(aiPercent(x.t3_hit),aiPercent(x.t3_avg)),
      pair(aiPercent(x.post_30m_t1_hit),aiPercent(x.post_30m_t3_hit)),pair(aiPercent(x.avg_mfe_pct),aiPercent(x.avg_mae_pct)),x.stopped_before_working_count]));
    text('ai-timing-note',`不交易最优 ${s.no_trade_best_count??'—'} 次 · 仅汇总方向入池信号，拦截卡不重复计数。每次假设 1 股，含滑点和手续费。工具预先固定，缺行情不改标。底层 1 倍单独对照，按净收益率比较。旧版撮合结果不纳入排名。`);
    table('ai-timing-summary',['进场方式','已触发 / 已结束','胜率','平均收益','模拟净盈亏','平均 MAE','先止损后兑现'],times.map(x=>[
      mappedAi(timings,x.key,'未知'),`${aiCount(x.triggered_count)} / ${aiCount(x.closed_count)}`,aiPercent(x.win_rate_pct),aiPercent(x.avg_ret_pct),aiUsd(x.total_pnl_usd),aiPercent(x.avg_mae_pct),x.stopped_before_working_count]));
    text('ai-postmortem-count',`最近 ${reviews.length} 条 · 事后对照，不下单`);
    if (!reviews.length) { aiEmpty('ai-postmortem-cards','等待方向信号及首根完整行情线。'); return; }
    $('ai-postmortem-cards').replaceChildren(...reviews.map(x=>{
      const p=safeObj(x.postmortem), card=el('article',null,'ai-card'), head=el('div',aiSymNode(x.underlying),'ai-card-head');
      const from=mappedAi(aiStances,x.from_direction,['未入池'])[0];
      head.append(aiPill(x.kind==='PLAN_VETO'?'拦截 · '+mappedAi(aiStances,x.direction,['未知'])[0]:from+' → '+mappedAi(aiStances,x.direction,['未知'])[0]),
        aiPill(...mappedAi(regimes,p.reaction_regime,['待确认',''])),aiPill(x.missing_data?'行情缺失':x.settled_t3?'T+3 已结算':'跟踪中'),timeNode(x.recorded_at));
      if(p.stopped_before_working) head.append(aiPill('先止损后兑现','warn'));
      const detail=el('details',el('summary','查看进场对照 · '+mappedAi(timings,p.best_timing,'尚无完整结论')),'ai-card-details');
      for(const [k,value] of Object.entries(safeObj(p.variants))) {
        const v=safeObj(value);
        const status=mappedAi({CLOSED:'已结束',PENDING:v.triggered?'持有中':'等待中',NOT_TRIGGERED:'未触发',MISSING_DATA:'行情不足'},v.status,'未知');
        const entry=v.triggered?` · ${aiText(v.ticker)||'—'} ${v.is_etf?'ETF':'底层模拟'} · ${timeLabel(v.entry_at)} 入场 ${aiUsd(v.entry_price)}`:'';
        const exit=v.status==='CLOSED'?` · ${timeLabel(v.exit_at)} ${mappedAi(aiExitReasons,v.exit_reason,'其他原因')} ${aiUsd(v.exit_price)} · ${aiPercent(v.ret_pct)} / ${aiUsd(v.pnl_usd)} · MAE ${aiPercent(v.mae_pct)}`:'';
        detail.append(el('p',`${mappedAi(timings,k,'未知时机')} · ${status}${entry}${exit}`));
      }
      card.append(head,el('h3',x.event_title,'ai-card-title'),el('p',`首发 ${timeLabel(x.event_time)} · 评估起点 ${timeLabel(x.anchor_at)} · ${mappedAi(aiKinds,x.event_kind,'其他')} · ${aiPlanReasons[x.veto_reason]||''}`),
        el('p',`首发前至评估 ${aiPercent(p.pre_move_pct)} · 随后 ${p.window_minutes??30} 分钟 ${aiPercent(p.move_30m_pct)} · 相对量 ${p.rvol_30m??'—'} · MFE / MAE ${aiPercent(p.mfe_pct)} / ${aiPercent(p.mae_pct)}`),detail);
      return card;
    }));
  }
  const profileNames={BASE_5_25:'基准 5% / 2.5%',CAND_3_15:'候选 3% / 1.5%',
    CAND_3_15_STOP:'3% / 1.5% · 市价止损',CAND_ATR_1X:'ATR 1 倍 · 自适应止损',CAND_3_15_PI85:'3% / 1.5% · 定价阈值 0.85'};
  function renderAiProfiles(profiles) {
    const rows=records(profiles).filter(x=>Number.isInteger(x.triggered_count) && Number.isInteger(x.closed_count)
      && (x.triggered_count>0 || x.closed_count>0));
    if (!rows.length) { aiEmpty('ai-profile-summary','暂无已触发的配对样本，等待完整行情。'); return; }
    table('ai-profile-summary',['参数档','进场','触发 / 平仓','胜率','平均收益','模拟净盈亏','相对基准（百分点 / 配对数）'],rows.map(x=>[
      mappedAi(profileNames,x.key,'未知档'),mappedAi(timings,x.timing,'未知时机'),`${x.triggered_count} / ${x.closed_count}`,
      aiPercent(x.win_rate_pct),aiPercent(x.avg_ret_pct),aiUsd(x.total_pnl_usd),
      `${Number.isFinite(x.paired_delta_pct)?x.paired_delta_pct.toFixed(2):'—'} / ${x.paired_count??0}`]));
  }
  function renderResearchBaseline(value) {
    const d=safeObj(value), names={A_official_causal_proxy:'官方价格代理',C1_alpaca_causal_proxy:'Alpaca 价格代理',
      E1_combined_causal_proxy:'合并价格代理'}, target=$('ai-research-baseline');
    if (!Number.isInteger(d.trading_days) || d.trading_days<1 || d.trading_days>60 || d.strict_pit!==false
      || deskTimeKey(d.start_utc)===null || !(deskTimeKey(d.end_utc)>deskTimeKey(d.start_utc))) {
      aiEmpty('ai-research-baseline','暂无可用的离线基线报告。'); return;
    }
    const note=el('p',`${etTimeLabel(d.start_utc)} 至 ${etTimeLabel(d.end_utc)} · ${d.trading_days} 个交易日 · 未编辑历史快照代理`);
    note.title=d.selection_bias_disclosure || '';
    const detail=el('div'); detail.id='ai-baseline-table';
    target.replaceChildren(note,el('p','按首发后至少 15 分钟回放，盘外可能在开盘后第 5 分钟决策。排除编辑稿存在事后选择偏差。各段独立撮合，不可相加。旧报告的原始设置另列，缺值以横线显示。'),detail);
    const values=[];
    const cell=x=>Number.isInteger(x?.trades) && x.trades>=0 ? `${aiUsd(x.net_pnl_usd)} / ${x.trades} 笔`:'—';
    for (const [group,label] of Object.entries(names)) {
      const profiles=safeObj(safeObj(d.candidate_comparison)[group]);
      const cohort=safeObj(safeObj(d.cohorts)[group]);
      values.push([label,cell(profiles.BASE_5_25),cell(profiles.CAND_3_15),cell(profiles.CAND_3_15_PI85),cell(profiles.CAND_3_15_STOP),cell(cohort.baseline)]);
    }
    const splits={rth_release:'合并 · 盘中发布',non_rth_release:'合并 · 盘外发布',first_half:'合并 · 前半段',second_half:'合并 · 后半段'};
    for (const [group,label] of Object.entries(splits)) {
      const p=safeObj(safeObj(d.splits)[group]);
      const fallback=safeObj(safeObj(d.cohorts).E1_combined_causal_proxy)[group];
      values.push([label,cell(p.BASE_5_25),cell(p.CAND_3_15),cell(p.CAND_3_15_PI85),cell(p.CAND_3_15_STOP),cell(fallback)]);
    }
    table(detail.id,['样本 · 净盈亏 / 平仓数',...['BASE_5_25','CAND_3_15','CAND_3_15_PI85','CAND_3_15_STOP'].map(k=>profileNames[k]),'报告原始设置'],values);
  }
  function renderScores(board) {
    const {summary,cohorts:groups,outcomes:rowsData}=safeObj(board);
    const s=safeObj(summary),cohorts=records(groups),outcomes=records(rowsData);
    renderPostmortems(board);
    renderAiProfiles(board?.by_profile);
    const names={PREMARKET:'盘前',INTRADAY:'盘中',MANUAL_SCAN:'手动研究',LEGACY_RESCUED:'其中：联网补证',WATCH_CONTROL:'观望',PLAN_VETO:'拦截',REVERSAL_EXIT:'反转平仓'};
    stats('ai-scoreboard-stats',[
      ['T+1 / T+3 方向胜率',`${aiPercent(s.t1_hit)} / ${aiPercent(s.t3_hit)}`,`已计分 ${s.t1_n??'—'} / ${s.t3_n??'—'} 条`],
      ['联网补证方向信号',s.legacy_rescued_count??'—',`全部方向信号 ${s.count??'—'} 条`],
      ['T+3 拦截有效率',aiPercent(s.veto_saved_rate_pct),`已计分 ${s.veto_settled_count??'—'} / ${s.veto_count??'—'} · 盈亏比拦截 ${s.rr_veto_count??'—'} 条`],
      ['反转平仓净贡献',aiUsd(s.reversal_saved_pnl_usd),`已结算 ${s.reversal_settled_count??'—'} / ${s.reversal_count??'—'}`]]);
    table('ai-scoreboard-cohorts',['分组','样本','T+1 / T+3 已计方向','T+1 胜率 / 均分','T+3 胜率 / 均分','原始涨跌 T+1 / T+3'],cohorts.map(x=>[
      mappedAi(names,x.key,'其他'),x.count,`${aiCount(x.t1_n)} / ${aiCount(x.t3_n)}`,pair(aiPercent(x.t1_hit),aiPercent(x.t1_avg)),pair(aiPercent(x.t3_hit),aiPercent(x.t3_avg)),pair(aiPercent(x.t1_raw),aiPercent(x.t3_raw))]));
    const rows=renderAiFilters('ai-scoreboard-filters',[['all','全部',()=>true],['pool','入池',x=>x.kind==='WATCHLIST'],['veto','拦截',x=>x.kind==='PLAN_VETO'],['rev','反转',x=>x.kind==='REVERSAL_EXIT']],scoreFilter,outcomes,k=>{scoreFilter=k;renderScores(aiData.scoreboard);});
    table('ai-scoreboard-outcomes',['记录时间','标的 / 方向','分组 / 决策','30 分钟','当日','T+1','T+2','T+3','反转实际 / 持有 / 贡献'],rows.map(x=>[
      timeNode(x.recorded_at),pair(aiSymNode(x.underlying),mappedAi(aiStances,x.direction,['未知'])[0]),pair(names[x.kind]||names[x.source_kind],x.missing_data?'行情缺失':aiPlanReasons[x.veto_reason]||x.plan_action),
      ...['30m','t0','t1','t2','t3'].map(k=>aiPercent(x['directional_score_'+k+'_pct']??x['ret_'+k+'_pct'])),
      x.kind==='REVERSAL_EXIT'?[x.actual_pnl,x.hold_pnl,x.hold_counterfactual_status==='DETERMINISTIC'?x.saved_pnl_usd:null].map(aiUsd).join(' / '):'—']));
  }
  let researchWindow='today';
  const researchArms={A_BASELINE:'A 基线',B_OUTSIDE_15M:'B 盘外开盘 +15 分钟',C_OUTSIDE_RANGE_BREAK:'C 盘外开盘突破',
    D_1X_BUFFER_025:'D 反向 1x 缓冲',E_MIN_RR_140:'E 净盈亏比 1.4',F_CONF_60_68:'F 置信度观察',G_PRICED_IN_075:'G 提前定价 0.75'};
  const researchCodes=s=>typeof s==='string' && /^[A-Za-z0-9_.-]{1,80}$/.test(s)?s:'—';
  const researchNumber=n=>Number.isFinite(n)?+n.toFixed(3):'—';
  const armItems=d=>Object.entries(researchArms).filter(([k])=>Object.keys(safeObj(d[k])).length);
  function researchCurve(arms) {
    const sets=armItems(arms).map(([k,name])=>[name,records(arms[k]?.portfolio?.series).filter(p=>
      typeof p.date==='string' && /^\d{4}-\d\d-\d\d$/.test(p.date) && Number.isFinite(p.cumulative_pnl_usd)).slice(-120)]);
    const dates=[...new Set(sets.flatMap(([,r])=>r.map(x=>x.date)))].sort();
    if (!dates.length) { aiEmpty('ai-research-curve','还没有已实现的影子组合收益。'); return; }
    const values=sets.flatMap(([,r])=>r.map(x=>x.cumulative_pnl_usd));
    const hi=Math.max(.01,...values),lo=Math.min(0,...values),y=n=>12+94*(hi-n)/(hi-lo);
    const svg=svgNode('svg',{viewBox:'0 0 620 126',role:'img','aria-label':'影子 A 到 G 组累计已实现盈亏'});
    svg.append(svgNode('line',{x1:12,x2:610,y1:y(0),y2:y(0),class:'axis'}));
    const colors=['var(--mint)','var(--blue)','var(--amber)','var(--red)','var(--cash)','var(--gain)','var(--text)'];
    sets.forEach(([name,rows],i)=>{
      if (!rows.length) return;
      const at=new Map(rows.map(x=>[x.date,x.cumulative_pnl_usd]));
      let last=0;
      const points=[`12,${y(0)}`,...dates.map((date,j)=>{last=at.get(date)??last;return `${12+598*(j+1)/dates.length},${y(last)}`;})];
      const line=svgNode('polyline',{points:points.join(' '),fill:'none',stroke:colors[i],
        'stroke-width':2,'vector-effect':'non-scaling-stroke','stroke-dasharray':i===0?'none':`${i+2} ${i%3+2}`});
      const label=svgNode('title',{});label.textContent=name;line.append(label);svg.append(line);
    });
    $('ai-research-curve').replaceChildren(svg,el('p',`${dates[0]} 至 ${dates.at(-1)} · 美元 · 方案数值见下表`));
  }
  function renderResearchAnalytics(value) {
    const d=safeObj(value), w=safeObj(safeObj(d.windows)[researchWindow]);
    const quality=safeObj(d.reliability), arms=safeObj(d.shadow_arms), bands=safeObj(w.score_bands);
    const valid=d.is_shadow_isolated===true;
    text('ai-research-note',!valid || !Object.keys(w).length ? '暂无所选区间的完整研究数据。' :
      `原始接收 ${aiCount(w.raw_received)} → 新鲜 ${aiCount(w.fresh)} → 识别类型且匹配 ${aiCount(w.typed_and_mapped)} → 规则候选簇 ${aiCount(w.unique_rule_clusters)}；候选不等于核实或研判。`);
    stats('ai-research-stats',[
      ['近门槛新鲜消息',`${aiCount(bands['45–54'])} / ${aiCount(bands['55–69'])}`,'45–54 分 / 55–69 分，不降低线上门槛'],
      ['正常模拟 · 已平仓',aiCount(w.paper_closed),'与影子收益分开统计'],
      ['正常模拟 · 日均入场',researchNumber(w.entries_per_observed_session),`零成交观测日 ${aiCount(w.zero_entry_observed_sessions)} / ${aiCount(w.observed_sessions)}`],
      ['影子 · 证据强度',mappedAi({INSUFFICIENT:'样本不足',PRELIMINARY:'初步证据'},quality.rating,'待核实'),
      `样本 ${aiCount(quality.shadow_signals)} · 缺线 ${aiPercent(quality.missing_pct)} · 未结 ${aiCount(quality.unresolved)} · 止损挂起 ${aiCount(quality.stop_pending)}`]]);
    const side=safeObj(w.by_side), session=safeObj(w.by_session);
    const groups=[['看多',side.LONG],['看空',side.SHORT],['盘中发布',session.rth],['盘外发布',session.outside]];
    table('ai-research-cohorts',['分组','候选','生产通过 / 比率','影子成交 / 比率','影子已实现净额 / 胜率'],groups.filter(([,v])=>safeObj(v)===v).map(([k,v])=>
      [k,aiCount(v.candidates),pair(aiCount(v.passed),aiPercent(v.pass_pct)),pair(aiCount(v.filled),aiPercent(v.fill_pct)),pair(aiUsd(v.pnl_usd),aiPercent(v.win_rate_pct))]));
    table('ai-research-rejections',['拦截原因','次数','T+3 有效样本','T+3 方向均分'],records(w.rejections).slice(0,30).map(r=>[
      mappedAi(aiPlanReasons,r.reason,researchCodes(r.reason)),aiCount(r.count),aiCount(r.settled_t3),aiPercent(r.mean_t3)]));
    table('ai-research-followup',['决策时间','标的 / 方向','拦截','T+1 / T+3','影子组','结算 / 净额','MFE / MAE'],
      records(d.rejected_followup).slice(0,30).flatMap(r=>armItems(safeObj(r.arms)).map(([id,name])=>{
        const x=safeObj(r.arms[id]);
        return [timeNode(r.at),pair(researchCodes(r.underlying),mappedAi(aiStances,r.direction,['未知'])[0]),
         mappedAi(aiPlanReasons,r.reason,researchCodes(r.reason)),pair(aiPercent(r.t1),aiPercent(r.t3)),name,
         pair(researchCodes(x.status),aiUsd(x.pnl_usd)),pair(aiPercent(x.mfe_pct),aiPercent(x.mae_pct))];
      })));
    researchCurve(arms);
    table('ai-research-arms',['组别','单信号已实现','共享组合已实现','共同 / 新增 / 不再成交','共同差 / 新增净额 / 不再发生的净额','回撤','止损挂起 / 缺线 / 未结'],
      armItems(arms).map(([id,name])=>{
        const a=arms[id],p=safeObj(a.portfolio),v=safeObj(a.attribution),single=safeObj(a.single);
        return [name,pair(aiUsd(single.net_pnl_usd),`${aiCount(single.closed)} 笔平仓`),pair(aiUsd(p.net_pnl_usd),`${aiCount(p.closed)} 笔平仓`),
          [v.common_trades,v.added_trades,v.displaced_trades].map(aiCount).join(' / '),
          [v.paired_delta_usd,v.added_pnl_usd,v.dropped_pnl_usd].map(aiUsd).join(' / '),aiPercent(p.max_drawdown_pct),
          [p.stop_pending,p.missing,p.unresolved].map(aiCount).join(' / ')];
      }));
    table('ai-research-sources',['信源','已接收','新鲜率','合并比例（代理）','延迟 p50 / p95','方向事件贡献'],records(d.source_quality).slice(0,40).map(x=>[
      pair(mappedAi(aiSourceNames,x.source,researchCodes(x.source)),x.blocked===true?'停采':''),aiCount(x.raw_received),aiPercent(x.fresh_pct),
      aiPercent(x.duplicate_proxy_pct),pair(fmtLatency(x.p50_ingest_ms),fmtLatency(x.p95_ingest_ms)),aiCount(x.directional_events)]));
  }
  for (const button of $('ai-research-windows').querySelectorAll('button')) {
    button.onclick=()=>{
      researchWindow=button.dataset.window;
      for (const b of $('ai-research-windows').children) b.setAttribute('aria-pressed',String(b===button));
      renderResearchAnalytics(aiData?.research_analytics);
    };
  }
  const radarEntryLabels={OBSERVE:['观望'],WAIT_PULLBACK:['等待回踩','good'],WAIT_REBOUND:['等待反抽','bad'],
    HOLD_OFF:['暂缓','warn'],WAIT_FIRST_BAR:['等待首根完整柱','warn'],WATCH:['重点观察','good']};
  const radarTrendLabels={BULL_ALIGNED:['多头排列','good'],BEAR_ALIGNED:['空头排列','bad'],NEUTRAL:['未形成排列'],UNAVAILABLE:['技术待更新','warn']};
  const radarSetupLabels={PULLBACK_WATCH:'观察回踩',REBOUND_WATCH:'观察反抽',TREND_HOLD:'观察趋势延续',
    OVEREXTENDED:'价格偏离均线',NO_SETUP:'暂无形态',UNAVAILABLE:'技术待更新'};
  const radarTrendChanges=[['added_bull','新进多头'],['added_bear','新进空头'],['exited_bull','退出多头'],['exited_bear','退出空头']];
  const radarDirectionLabels={LONG:['偏多','good'],SHORT:['偏空','bad'],BULLISH:['偏多','good'],BEARISH:['偏空','bad'],
    NEUTRAL:['中性'],MIXED:['分化'],UNKNOWN:['方向待核实']};
  const radarStockChoices=[['all','全部',()=>true],['bull','多头排列',x=>x.tech.trend==='BULL_ALIGNED'],
    ['bear','空头排列',x=>x.tech.trend==='BEAR_ALIGNED'],['setup','回踩·反抽',x=>['PULLBACK_WATCH','REBOUND_WATCH'].includes(x.tech.setup)||
      ['WAIT_PULLBACK','WAIT_REBOUND'].includes(x.state.entry_status)],['hold','暂缓',x=>x.entry==='HOLD_OFF'],
    ['event','有事件催化',x=>!!aiText(x.state.event_title)||x.macro.length>0]];
  const radarCalendarChoices=[['all','全部',()=>true],['upcoming','即将公布',x=>x.upcoming===true],
    ['past','已公布 / 历史',x=>x.upcoming===false],['linked','有关联研判',x=>radarMacros.has(radarValue(x.linked_macro_id))]];
  const radarIntervalKeys=['premarket_early_interval_minutes','premarket_peak_interval_minutes','intraday_interval_minutes',
    'afterhours_interval_minutes','overnight_interval_minutes','tech_interval_active_minutes'];
  const radarNotifyKeys=['notify_major_risk','notify_trend_changes'];
  const radarForm=$('ai-radar-settings-form'), radarStockModal=$('ai-stock-modal');
  const radarField=key=>radarForm.elements.namedItem(key);
  const radarSymbol=v=>/^[A-Z][A-Z0-9.-]{0,9}$/.test(aiText(v).toUpperCase())?aiText(v).toUpperCase():'';
  const radarSymbols=v=>[...new Set(safeArr(v).map(radarSymbol).filter(Boolean))];
  const radarValue=v=>aiText(v)||(Number.isFinite(v)?String(v):'');
  const radarNum=v=>Number.isFinite(v)?String(+v.toFixed(2)):'—';
  const radarChange=v=>Number.isFinite(v)?(v>0?'+':'')+aiPercent(v):'—';
  const radarStatusNames={COMPLETED:'完成',OK:'完成',SUCCESS:'完成',ERROR:'失败',FAILED:'失败',RUNNING:'运行中',
    SKIPPED:'跳过',RATE_LIMITED:'配额受限',QUOTA_EXHAUSTED:'配额已用尽',NOT_DUE:'尚未到期',COOLDOWN:'冷却中',DISABLED:'已停用'};
  const radarAiFreshness={CURRENT:['当前周期结果','good'],CARRIED_FORWARD:['沿用上次结果','warn'],STALE:['结果已过时','warn'],UNKNOWN:['新鲜度未知','warn']};
  const radarFresh=x=>deskTimeKey(x.bar_close_at)===null?['行情不可用','warn']:
    x.stale===true?['数据已过时','warn']:aiText(x.error)?['行情不完整','warn']:
    x.stale===false?['数据新鲜','good']:['新鲜度待核实','warn'];
  const radarFrame=x=>x.bar_timeframe==='1D'?'1D 日线回退':x.bar_timeframe==='4H'?'4H':'4H 数据待更新';
  const radarModeItems=['ai-radar-scan','ai-tech-scan','ai-radar-intro','ai-radar-metrics','ai-radar-main','ai-radar-action-status','ai-legacy-summary','ai-legacy-readonly'];
  const radarLegacyActions=['ai-score-now','ai-premarket-scan','ai-scan','ai-backtest','ai-live-switch','ai-save-settings','ai-reset-settings'];
  let radarEnabled=false, radarBusy=false, radarSettingsReady=false, radarSettingsOverrides=false, radarSettingsDirty=false;
  let radarStockFilter='all', radarCalendarFilter='all', radarCalendar=[], radarStocks=new Map(), radarMacros=new Map();
  let radarStockOpener=null, radarModalSymbol='';
  for (const key of radarIntervalKeys) {
    radarField(key).min=key==='tech_interval_active_minutes'?'1':'5';
    radarField(key).max=key==='tech_interval_active_minutes'?'120':'240';
  }
  function radarTime(raw) {
    const stamp=deskTimeKey(raw);
    if (stamp===null) return '时间待定';
    const time=el('time',dualTimeLabel(raw));
    time.dateTime=new Date(stamp).toISOString();
    return time;
  }
  function radarParagraph(parent,label,value) {
    const content=radarValue(value);
    if (content) parent.append(el('p',`${label}：${content}`));
  }
  function radarListText(v) {
    return aiText(v)||safeArr(v).map(aiText).filter(Boolean).join('；');
  }
  function radarFacts(items,cls='ai-radar-facts') {
    const dl=el('dl',null,cls);
    for (const [label,value,detail,style] of items) {
      const item=el('div');
      const dd=el('dd',value||'—',style);
      for (const line of Array.isArray(detail)?detail:[detail]) if (line) dd.append(el('small',line,'ai-radar-muted'));
      item.append(el('dt',label),dd);
      dl.append(item);
    }
    return dl;
  }
  function radarCitation(row) {
    const box=el('p',null,'ai-meta'), org=aiText(row.source_org);
    if (org) box.append(el('span',org));
    const url=row.verified_citation===true && aiSourceUrl(row);
    if (url) box.append(aiLink(row),el('span','引用匹配 · 请核对原文'));
    else box.append(el('span','引用待核实'));
    return box;
  }
  function radarStockData(radar) {
    const tech=new Map(records(radar.last_tech_scan?.symbols).map(row=>[radarSymbol(row.symbol),row]));
    const states=new Map(Object.entries(safeObj(radar.stock_states)).map(([symbol,row])=>[radarSymbol(symbol)||radarSymbol(row?.symbol),safeObj(row)]));
    const hold=new Set(radarSymbols(radar.hold_off_symbols));
    const macro=new Map();
    for (const event of records(radar.macro_events)) {
      for (const row of records(event.mapped_stocks)) {
        const symbol=radarSymbol(row.symbol);
        if (!symbol) continue;
        if (!macro.has(symbol)) macro.set(symbol,[]);
        macro.get(symbol).push({event,row});
      }
    }
    const watchlist=radarSymbols(radar.watchlist_symbols), known=new Set(watchlist);
    if (!known.size) for (const symbol of [...tech.keys(),...states.keys(),...hold]) if (symbol) known.add(symbol);
    return new Map([...known].map(symbol=>{
      const state=states.get(symbol)||{}, linked=macro.get(symbol)||[], t=tech.get(symbol)||{};
      return [symbol,{symbol,state,tech:t,macro:linked,entry:hold.has(symbol)?'HOLD_OFF':state.entry_status||linked[0]?.row.entry_status||'OBSERVE'}];
    }));
  }
  function radarStockLabels(x) {
    const badges=el('div',null,'ai-meta');
    badges.append(aiPill(...mappedAi(radarTrendLabels,x.tech.trend,radarTrendLabels.UNAVAILABLE)),
      aiPill(...mappedAi(radarEntryLabels,x.entry,radarEntryLabels.OBSERVE)), aiPill(...radarFresh(x.tech)));
    return badges;
  }
  function radarEtf(x) {
    return radarSymbol(x.state.mapped_etf)||radarSymbol(x.state.etf_ticker)||radarSymbol(x.tech.mapped_etf)||radarSymbol(x.macro[0]?.row.mapped_etf);
  }
  function radarStockCards() {
    const grid=$('ai-radar-stock-grid'), items=[...radarStocks.values()];
    const visible=renderAiFilters('ai-radar-stock-filters',radarStockChoices,radarStockFilter,items,key=>{
      radarStockFilter=key; radarStockCards();
    });
    text('ai-radar-stock-count',`${visible.length} / ${items.length} 只股票`);
    if (!visible.length) return aiEmpty(grid.id,items.length?'没有符合此筛选的股票。':'暂无股票数据，请更新技术面或设置监测名单。');
    grid.replaceChildren(...visible.map(x=>{
      const tile=el('button',null,'ai-radar-tile'), top=el('span',null,'ai-card-head');
      tile.type='button'; tile.dataset.symbol=x.symbol;
      tile.setAttribute('aria-label',`查看股票详情：${x.symbol}`); tile.setAttribute('aria-haspopup','dialog');
      const quote=[aiUsd(x.tech.last_price),radarChange(x.tech.day_change_pct)].filter(v=>v!=='—').join(' · ');
      top.append(el('strong',x.symbol),el('span',quote||'行情待更新',tint(x.tech.day_change_pct)));
      const chips=el('span',null,'ai-meta'); chips.append(...radarStockLabels(x).children);
      const frame=radarFrame(x.tech), setup=aiText(x.tech.setup_label)||mappedAi(radarSetupLabels,x.tech.setup,'');
      tile.append(top,chips,el('small',[deskTimeKey(x.tech.bar_close_at)!==null?`${frame} 已收盘柱`:frame,setup].filter(Boolean).join(' · ')));
      const etf=radarEtf(x);
      if (etf) tile.append(el('small',`ETF 映射：${etf}（仅供参考）`));
      const event=aiText(x.state.event_title)||aiText(x.macro[0]?.event.title);
      if (event) tile.append(el('small',`催化：${event.slice(0,144)}`));
      tile.addEventListener('click',()=>openRadarStock(x.symbol,tile));
      return tile;
    }));
  }
  function openRadarStock(symbol,opener,related) {
    const x=radarStocks.get(symbol)||{symbol,tech:{},state:{},macro:related?[related]:[],entry:related?.row.entry_status||'OBSERVE'};
    if (!radarEnabled) return;
    radarStockOpener=opener;
    radarModalSymbol=symbol;
    renderRadarStockModal(x);
    if (!radarStockModal.open) radarStockModal.showModal();
    radarStockModal.scrollTop=0;
  }
  function renderRadarStockModal(x) {
    const {symbol,tech,state,macro}=x, content=$('ai-stock-modal-content');
    text('ai-stock-modal-title',`${symbol} · 股票详情`);
    const facts=radarFacts([['现价',aiUsd(tech.last_price)],['日涨跌',radarChange(tech.day_change_pct),'',tint(tech.day_change_pct)],
      ['EMA 快线',radarNum(tech.ema_fast)],['EMA 中线',radarNum(tech.ema_mid)],['EMA 慢线',radarNum(tech.ema_slow)],
      ['ATR(14)',radarNum(tech.atr14)],['ATR / 现价',aiPercent(tech.atr14_pct)],['RSI(14)',radarNum(tech.rsi14)]]);
    const techMeta=el('p',`${radarFrame(tech)} · 收盘：`,'ai-meta');
    techMeta.append(radarTime(tech.bar_close_at));
    if (aiText(tech.data_source)) techMeta.append(el('span',`行情来源：${tech.data_source}`));
    content.replaceChildren(radarStockLabels(x),facts,techMeta);
    radarParagraph(content,'技术形态',aiText(tech.setup_label)||mappedAi(radarSetupLabels,tech.setup,''));
    radarParagraph(content,'行情提示',tech.error);
    const etf=radarEtf(x); if (etf) radarParagraph(content,'ETF 映射（仅供参考）',etf);
    content.append(el('h3','事件线索与影响'));
    const times=el('div',null,'ai-meta');
    times.append(el('span','宏观核查：'),radarTime(state.macro_checked_at),el('span','个股核查：'),radarTime(state.stock_checked_at));
    content.append(times);
    const checks=el('div',null,'ai-meta');
    if (state.impact_direction||state.direction) checks.append(aiPill(...mappedAi(radarDirectionLabels,state.impact_direction||state.direction,['方向待核实'])));
    if (Number.isFinite(state.confidence)&&state.confidence>=0&&state.confidence<=1) checks.append(aiPill(`研判置信度 ${aiPercent(state.confidence*100)}`));
    if (checks.childElementCount) content.append(checks);
    if (aiText(state.event_title)) {
      content.append(el('h3',state.event_title));
      const time=el('p',`${mappedAi(aiKinds,state.event_kind,'个股事件')} · `,'ai-meta');
      time.append(radarTime(state.event_time)); content.append(time,radarCitation(state));
    }
    radarParagraph(content,'披露摘要',state.disclosure_summary);
    radarParagraph(content,'影响分析',state.impact_analysis);
    radarParagraph(content,'观察点',radarListText(state.key_checkpoints));
    radarParagraph(content,'风险',radarListText(state.risks));
    for (const {event,row} of macro) {
      const related=el('div',null,'ai-radar-card');
      related.append(el('h3',aiText(event.title)||'相关宏观事件'),radarTime(event.event_time));
      radarParagraph(related,'关联影响',row.rationale); radarParagraph(related,'风险',radarListText(row.risks));
      related.append(radarCitation(row.source_url?row:event)); content.append(related);
    }
    if (!aiText(state.event_title)&&!aiText(state.impact_analysis)&&!macro.length) content.append(el('p','暂无可展示的事件线索。'));
  }
  $('ai-stock-modal-close').addEventListener('click',()=>radarStockModal.close());
  let radarBackdropDown=false;
  radarStockModal.addEventListener('pointerdown',e=>{radarBackdropDown=e.target===radarStockModal;});
  radarStockModal.addEventListener('click',e=>{
    if (radarBackdropDown && e.target===radarStockModal) {
      const {left,right,top,bottom}=radarStockModal.getBoundingClientRect();
      if (e.clientX<left||e.clientX>right||e.clientY<top||e.clientY>bottom) radarStockModal.close();
    }
    radarBackdropDown=false;
  });
  radarStockModal.addEventListener('close',()=>{
    if (radarStockOpener?.isConnected && radarStockOpener.getClientRects().length) radarStockOpener.focus({preventScroll:true});
    else if (radarEnabled && !$('view-ai-event').hidden) {
      const tile=[...$('ai-radar-stock-grid').children].find(b=>b.dataset.symbol===radarModalSymbol);
      (tile||$('ai-refresh')).focus({preventScroll:true});
    }
    radarStockOpener=null; radarModalSymbol=''; radarBackdropDown=false;
  });
  function radarRisk(level) {
    return mappedAi({critical:['极高','bad'],high:['高风险','bad'],major:['重大','bad'],medium:['中风险','warn'],
      low:['低风险','good'],info:['信息']},aiText(level).toLowerCase(),['风险待评估']);
  }
  function renderRadarAlert(radar) {
    const alert=safeObj(radar.major_risk_alert), box=$('ai-radar-alert-content');
    $('ai-radar-alert').hidden=alert.active!==true;
    $('ai-radar-alert-freshness').hidden=!['RECHECK_REQUIRED','STALE'].includes(alert.freshness);
    box.replaceChildren();
    if (alert.active!==true) return;
    const [label,tone]=radarRisk(alert.level);
    $('ai-radar-alert').dataset.level=aiText(alert.level).toLowerCase();
    message('ai-radar-alert-level',label,tone);
    box.append(el('h3',aiText(alert.headline)||'请复核当前市场风险'));
    radarParagraph(box,'风险说明',alert.detail);
    radarParagraph(box,'观察提示',alert.affected_action);
    const when=el('p',null,'ai-meta'); when.append(radarTime(alert.event_time));
    box.append(when,radarCitation(alert));
  }
  function radarMacroCard(event) {
    const box=el('article',null,'ai-radar-card'); box.tabIndex=-1;
    const meta=el('div',null,'ai-card-head');
    meta.append(aiPill(...radarRisk(event.risk_level)),aiPill(mappedAi(aiKinds,event.kind,'宏观线索')),radarTime(event.event_time));
    box.append(meta,el('h3',aiText(event.title)||'未命名宏观事件'),radarCitation(event));
    radarParagraph(box,'摘要',event.summary);
    const values=[['实际',radarValue(event.actual_value)],['预期',radarValue(event.market_expectation)],['前值',radarValue(event.previous_value)]];
    if (values.some(([,v])=>v)) box.append(radarFacts(values));
    radarParagraph(box,'日线观察',event.daily_view);
    radarParagraph(box,'盘中观察',event.intraday_view);
    const mapped=el('div',null,'ai-radar-mapped');
    for (const row of records(event.mapped_stocks)) {
      const symbol=radarSymbol(row.symbol);
      if (!symbol) continue;
      const tile=el('div',null,'ai-radar-card'), button=el('button',symbol), chips=el('div',null,'ai-meta');
      button.type='button'; button.setAttribute('aria-haspopup','dialog'); button.setAttribute('aria-label',`查看关联股票：${symbol}`);
      button.addEventListener('click',()=>openRadarStock(symbol,button,{event,row}));
      chips.append(aiPill(...mappedAi(radarDirectionLabels,row.direction,['方向待核实'])),
        aiPill(...mappedAi(radarEntryLabels,row.entry_status,radarEntryLabels.OBSERVE)));
      tile.append(button,chips);
      radarParagraph(tile,'关联影响',row.rationale);
      radarParagraph(tile,'风险',radarListText(row.risks));
      if (row.source_url||row.verified_citation===true) tile.append(radarCitation(row));
      mapped.append(tile);
    }
    if (mapped.childElementCount) box.append(el('h4','关联股票'),mapped);
    return box;
  }
  function renderRadarMacros(events) {
    radarMacros=new Map();
    const list=$('ai-radar-macro-events'), cards=[];
    for (const event of records(events)) {
      if (!aiText(event.title)) continue;
      const id=radarValue(event.id), card=radarMacroCard(event);
      if (id && !radarMacros.has(id)) {
        card.id=`ai-radar-macro-card-${cards.length+1}`;
        radarMacros.set(id,card);
      }
      cards.push(card);
    }
    if (cards.length) list.replaceChildren(...cards);
    else aiEmpty(list.id,'暂无宏观风险分析。');
  }
  function renderRadarCalendar() {
    const visible=renderAiFilters('ai-radar-calendar-filters',radarCalendarChoices,radarCalendarFilter,radarCalendar,key=>{
      radarCalendarFilter=key; renderRadarCalendar();
    });
    const list=$('ai-radar-calendar');
    if (!visible.length) return aiEmpty(list.id,'此范围暂无经济日历事件。');
    list.replaceChildren(...visible.map(event=>{
      const card=el('article',null,'ai-radar-card'), meta=el('div',null,'ai-card-head');
      meta.append(aiPill(event.upcoming===true?'待公布':event.upcoming===false?'历史':'状态待核实'),radarTime(event.event_time));
      card.append(meta,el('h3',event.title),radarFacts([['实际',event.upcoming===true?'':radarValue(event.actual_value)],
        ['预期',radarValue(event.market_expectation)],['前值',radarValue(event.previous_value)]]),radarCitation(event));
      const target=radarMacros.get(radarValue(event.linked_macro_id));
      if (target) {
        const button=el('button','见分析'); button.type='button'; button.setAttribute('aria-label',`见分析：${event.title}`);
        button.setAttribute('aria-controls',target.id);
        button.addEventListener('click',()=>{
          for (const node of radarMacros.values()) node.classList.toggle('is-highlight',node===target);
          target.scrollIntoView({block:'start'}); target.focus({preventScroll:true});
        });
        card.append(el('div',button));
      }
      return card;
    }));
  }
  function renderRadarRuns(runs) {
    const area=$('ai-radar-runs'), rows=records(runs).slice(0,20);
    if (!rows.length) return aiEmpty(area.id,'暂无雷达扫描记录。');
    area.replaceChildren(...rows.map(run=>{
      const box=el('article',null,'ai-radar-card'), line=el('div',null,'ai-card-head');
      const status=aiText(run.status).toUpperCase();
      line.append(aiPill(mappedAi(radarStatusNames,status,status||'状态待核实')),radarTime(run.at||run.scanned_at));
      box.append(line);
      radarParagraph(box,'时段',run.session_label||run.session);
      radarParagraph(box,'模型',run.model);
      radarParagraph(box,'摘要',run.scan_summary);
      radarParagraph(box,'错误',run.error);
      return box;
    }));
  }
  function radarActionButtons() {
    disable(['ai-radar-scan','ai-tech-scan'],radarBusy||!radarEnabled);
    $('ai-radar-save-settings').disabled=radarBusy||!radarSettingsReady;
    $('ai-radar-reset-settings').disabled=radarBusy||!radarSettingsOverrides;
  }
  function fillRadarSettings(d,radar) {
    const settings={...d.settings,...safeObj(d.settings.radar),...safeObj(radar.settings)};
    const symbols=radarSymbols(settings.watchlist_symbols||radar.watchlist_symbols);
    radarSettingsReady=symbols.length>0&&radarIntervalKeys.every(k=>Number.isInteger(settings[k])&&
      settings[k]>=Number(radarField(k).min)&&settings[k]<=Number(radarField(k).max))&&
      radarNotifyKeys.every(k=>typeof settings[k]==='boolean');
    radarSettingsOverrides=settings.has_overrides===true||d.settings.has_overrides===true;
    if (!radarSettingsDirty) {
      radarField('watchlist_symbols').value=symbols.join(', ');
      for (const k of radarIntervalKeys) radarField(k).value=Number.isInteger(settings[k])?settings[k]:'';
      for (const k of radarNotifyKeys) radarField(k).checked=settings[k]===true;
    }
    radarActionButtons();
  }
  function renderRadar(d) {
    const radar=safeObj(d.radar), enabled=radar.enabled===true, legacy=$('ai-legacy-drawer');
    const legacySwitch=$('ai-live-switch');
    if (enabled!==radarEnabled) {
      legacy.open=!enabled;
      const summary=$(enabled?'ai-legacy-overview':'ai-legacy-overview-home');
      summary.append($('ai-stats'),$('ai-briefing-meta'));
      $('ai-legacy-overview').hidden=!enabled;
      $('ai-legacy-overview-home').hidden=enabled;
      if (!enabled) {
        radarStockModal.close(); radarSettingsDirty=false;
        disable(radarLegacyActions.slice(0,4),false);
      }
    }
    radarEnabled=enabled;
    $('view-ai-event').dataset.radar=String(enabled);
    for (const id of radarModeItems) $(id).hidden=!enabled;
    $('ai-legacy-intro').hidden=enabled;
    text('ai-title',enabled?'股票研判雷达':'AI 短线交易');
    text('tab-ai-event',enabled?'AI 语义雷达':'AI 短线交易');
    if (!enabled) {
      legacySwitch.disabled=d.live_enabled!==true;
      return;
    }
    disable(radarLegacyActions,true);
    message('ai-mode','AI 语义雷达 · 纯研判不下单','good');
    const tech=safeObj(radar.last_tech_scan), ai=safeObj(radar.last_ai_scan), status=aiText(ai.status).toUpperCase();
    const used=(a,b)=>`${aiCount(a)} / ${aiCount(b)}`;
    const interval=Number.isSafeInteger(radar.current_interval_minutes)&&radar.current_interval_minutes>0?`AI 每 ${radar.current_interval_minutes} 分钟`:'频率待定';
    const session=aiText(radar.session_label)||aiText(radar.session)||'时段待定';
    const aiDetail=[mappedAi(radarStatusNames,status,status),aiText(ai.model),Number.isFinite(ai.latency_ms)&&fmtLatency(ai.latency_ms)].filter(Boolean).join(' · ');
    const [freshLabel,freshTone]=mappedAi(radarAiFreshness,ai.freshness,
      mappedAi(radarAiFreshness,radar.freshness,radarAiFreshness.UNKNOWN));
    const freshness=aiPill(freshLabel,freshTone);
    freshness.id='ai-radar-ai-freshness';
    const lastSuccess=el('span','上次成功：');
    lastSuccess.id='ai-radar-last-success';
    lastSuccess.append(radarTime(deskTimeKey(ai.last_success_at)===null?radar.last_success_at:ai.last_success_at));
    const metrics=radarFacts([['当前美东时段',session,interval],['最近技术扫描',radarTime(tech.scanned_at),'4H 优先 · 日线为回退参考'],
      ['最近 AI 扫描',radarTime(ai.at),[aiDetail,freshness,lastSuccess]],['下次 AI 扫描',radarTime(radar.next_scan_at)],
      ['AI 扫描配额',`${used(ai.hour_used,ai.calls_per_hour)} 小时`,`${used(ai.day_used,ai.calls_per_day)} 每日`]],'');
    $('ai-radar-metrics').replaceChildren(...metrics.children);
    if (aiText(ai.error)) message('ai-status',`最近 AI 扫描：${ai.error}`,'warn');
    else message('ai-status',aiText(ai.scan_summary));
    renderRadarAlert(radar);
    radarStocks=radarStockData(radar);
    const changes=radarTrendChanges.map(([key,label])=>[label,radarSymbols(tech.trend_changes?.[key])]).filter(([,symbols])=>symbols.length);
    $('ai-radar-trend-changes').replaceChildren(el('strong','4H 趋势变化'),...changes.map(([label,symbols])=>el('span',`${label}：${symbols.join('、')}`)),
      ...(!changes.length?[el('span','暂无变化记录','ai-radar-muted')]:[]));
    radarStockCards();
    renderRadarMacros(radar.macro_events);
    radarCalendar=records(radar.economic_calendar).filter(row=>aiText(row.title));
    renderRadarCalendar();
    renderRadarRuns(radar.recent_runs);
    fillRadarSettings(d,radar);
    if (radarStockModal.open && radarStocks.has(radarModalSymbol)) renderRadarStockModal(radarStocks.get(radarModalSymbol));
  }
  radarForm.addEventListener('input',()=>{radarSettingsDirty=true;});
  async function radarPost(endpoint,payload,status,done,settings=false) {
    if (radarBusy||!radarEnabled) return;
    radarBusy=true; radarActionButtons();
    message(status,'请求中…');
    try {
      const result=await api(`/api/ai-event/${endpoint}`,payload);
      if (result?.ok===false) { message(status,'操作未完成，请查看扫描状态。','warn'); await loadAi(); return; }
      if (settings) radarSettingsDirty=false;
      const refreshed=await loadAi();
      message(status,refreshed?done:'操作已受理；重新读取面板失败。',refreshed?'good':'warn');
    } catch (e) { message(status,e.message,'bad'); }
    finally { radarBusy=false; radarActionButtons(); }
  }
  $('ai-radar-scan').addEventListener('click',()=>radarPost('radar-scan',{},'ai-radar-action-status','AI 扫描请求已处理。'));
  $('ai-tech-scan').addEventListener('click',()=>radarPost('tech-scan',{},'ai-radar-action-status','技术面扫描请求已处理。'));
  radarForm.addEventListener('submit',e=>{
    e.preventDefault();
    if (!radarSettingsReady||!radarForm.reportValidity()) return;
    const input=radarField('watchlist_symbols').value.trim().split(/[,，\s]+/).filter(Boolean);
    const symbols=radarSymbols(input);
    if (!symbols.length||symbols.length>40||input.some(s=>!radarSymbol(s))) {
      message('ai-radar-settings-result','请输入 1–40 只有效的股票代码。','bad'); radarField('watchlist_symbols').focus(); return;
    }
    const settings={watchlist_symbols:symbols};
    for (const key of radarIntervalKeys) settings[key]=radarField(key).valueAsNumber;
    for (const key of radarNotifyKeys) settings[key]=radarField(key).checked;
    return radarPost('radar-settings',settings,'ai-radar-settings-result','已保存雷达设置。',true);
  });
  $('ai-radar-reset-settings').addEventListener('click',()=>{
    if (window.confirm('清除服务器上的 AI 设置覆盖，恢复当前版本默认值？（包含旧版参数）'))
      return radarPost('settings/reset',{},'ai-radar-settings-result','已恢复默认设置。',true);
  });
  let aiHadBuyPlans=false;
  function renderAi(input) {
    const d={...safeObj(input)};
    const missingResearch=!Array.isArray(d.watchlist) || !d.scoreboard?.summary;
    for (const key of ['positions','plans','analyses','sources','events','reviews','watchlist','watchlist_transitions',
      'recent_catalysts','upcoming_catalysts','official_schedule']) d[key]=records(d[key]);
    d.events=d.events.map(e=>({...e,evidence:records(e.evidence),subjects:safeArr(e.subjects).filter(s=>typeof s==='string')}));
    d.analyses=d.analyses.map(x=>{
      const a=safeObj(x.analysis), v=safeObj(x.verification);
      return {...x,latency:safeObj(x.latency),verification:{...v,evidence:records(v.evidence)},
        analysis:{...a,paths:records(a.paths),assets:records(a.assets),risks:safeArr(a.risks).filter(r=>typeof r==='string')}};
    });
    for (const key of ['settings','flags','latency']) d[key]=safeObj(d[key]);
    aiData=d;
    try { renderResearchAnalytics(d.research_analytics); } catch { renderResearchAnalytics(null); }
    renderAiPositions(d.positions);
    $('ai-live-switch').disabled=d.live_enabled!==true;
    fillAiSettings(d.settings);
    text('ai-config-sync',d.last_config_sync ? `最近热加载：${timeLabel(d.last_config_sync)}（北京）` : '保存后由服务自动重读，无需重启。');
    message('ai-mode',mappedAi({paper:'模拟 · 不实盘下单',preview:'预检 · 不下单',live:'实盘配置 · 需验收'},d.mode,'模式待核实'),'warn');
    const l=d.latency, blocked=d.sources.filter(s=>aiSourceState(s)[0]==='blocked').length;
    const healthy=d.sources.filter(s=>aiSourceState(s)[0]==='ok').length;
    const realtime=d.sources.reduce((sum,s)=>sum+(aiCount(s.realtime_seen)==='—'?0:s.realtime_seen),0);
    stats('ai-stats',[
      ['模拟进度',`${aiCount(d.paper_observation_days)} / ${aiCount(d.settings.min_paper_days_before_live)} 个观测日`,
       `平仓 ${aiCount(d.paper_closed_trades)} / ${aiCount(d.settings.min_paper_trades_before_live)} 笔 · 持仓与挂单 ${d.positions.length} 笔`],
      ['独立预算',aiUsd(d.budget_usd),(d.flags.execution_frozen||d.flags.watchdog_frozen)?'入场已冻结，需对账':`日亏上限 ${aiUsd(d.max_daily_loss_usd)} · 每日 ${aiCount(d.max_daily_trades)} 笔`,
       (d.flags.execution_frozen||d.flags.watchdog_frozen)?'loss':''],
      ['信源健康',d.sources.length?`${healthy} / ${d.sources.length} 正常`:'等待采集',`实时 ${realtime} 条 · 停采 ${blocked} 个`],
      ['实时采集 p95',Number.isFinite(l.ingest_ms?.p95)?fmtLatency(l.ingest_ms.p95):'等待增量',
       Number.isFinite(l.analysis_ms?.p95)?`AI 分析 p95 ${fmtLatency(l.analysis_ms.p95)}`:'暂无分析样本']
    ]);
    if (l.ingest_ms) $('ai-stats').lastElementChild.title=`实时采集 p50 ${fmtLatency(l.ingest_ms.p50)} · ${l.ingest_ms.n} 个样本`;
    const buys=d.plans.filter(p=>p.action==='BUY').length;
    text('ai-plans-brief',`${buys} 个买入计划 · ${d.plans.length} 条记录`);
    if (buys && !aiHadBuyPlans) $('ai-plans-drawer').open=true;
    aiHadBuyPlans=buys>0;
    const funnel=safeObj(d.filter_funnel),states=safeObj(funnel.by_state);
    const hasTotals=Number.isInteger(funnel.clusters) && Number.isInteger(funnel.raw_received);
    text('ai-monitor-brief',hasTotals?`${funnel.raw_received} 条消息 · ${funnel.clusters} 个事件`:`显示 ${d.events.length} 条事件`);
    text('ai-funnel',hasTotals?`按首次收录时间统计，明细显示最近 ${d.events.length} 条。`+
      Object.entries(states).map(([k,n])=>`${mappedAi(aiEventStates,k,['其他'])[0]} ${n}`).join(' · '):'');
    const stopped=safeArr(d.blocked_calendars).filter(x=>['BLS','FINNHUB','FMP'].includes(x));
    text('ai-calendar-health',stopped.length?`远程日历停采 ${stopped.join('、')}。本地排期仅提示时间，发布结果仍需核验。`:'');
    renderAiPlans();
    renderAiAnalysis(d.analyses);
    renderAiSources(d.sources);
    renderAiEvents();
    if (d.reviews.length) table('ai-reviews',['结束时间','ETF / 模式','离场原因','净结果'],d.reviews.map(r=>[
      timeNode(r.closed_at),pair(r.ticker,mappedAi(aiModes,r.mode,'未知模式')),aiCodeLabel(aiExitReasons,r.exit_reason,'其他原因'),
      el('span',signed(r.pnl),tint(r.pnl))
    ]),[3]);
    else aiEmpty('ai-reviews','暂无模拟平仓记录。');
    const replay=d.latest_backtest;
    text('ai-replay-note',replay ? `${mappedAi(aiDatasets,replay.dataset,'回放样本')} · 回放结果不是实际业绩。` : '尚无回放；合成样本仅用于验功能。');
    const ablation=new Map(records(replay?.ablation).map(r=>[r.latency_minutes,r]));
    if (records(replay?.results).length) table('ai-replay',['延迟（分）','成交','定价否决','盈亏比拦截','未成交','未结','样本净结果','过滤前净结果'],records(replay.results).map(r=>[
      r.latency_minutes,r.trades,r.priced_in,r.level_vetoes ? r.level_vetoes.RR_BELOW_MINIMUM??0 : '—',
      r.unfilled,r.unresolved,aiUsd(r.net_pnl_usd),aiUsd(ablation.get(r.latency_minutes)?.net_pnl_usd)
    ]),[0,1,2,3,4,5,6,7]);
    else $('ai-replay').replaceChildren();
    text('ai-switch-note',typeof d.live_enabled!=='boolean' ? 'AI 实盘许可状态待核实。' : d.live_enabled ? 'AI 实盘许可标志目前为开启；关闭只停止新入场，不撤已有保护。' :
      'AI 实盘许可已关闭。当前版本仅开放模拟与预检；预检通过不等于保护单已验收。');
    const warnings=[];
    if (d.schedule_unavailable) warnings.push('官方排期暂不可用');
    try { renderResearch(); } catch {
      for (const id of ['ai-watchlist','ai-catalysts','ai-transitions']) aiEmpty(id,'关注池暂不可用');
      warnings.push('关注池暂不可用');
    }
    try { renderScores(d.scoreboard); } catch { renderScores({}); warnings.push('计分板暂不可用'); }
    try { renderResearchBaseline(d.research_baseline); } catch { aiEmpty('ai-research-baseline','离线基线暂不可用。'); }
    if (missingResearch || d.scoreboard?.summary?.corrupt_rows_count ||
        d.scoreboard?.summary?.incomplete_postmortem_count) warnings.push('部分研究数据缺失或未完成');
    message('ai-status',warnings.join('；'),warnings.length?'warn':'');
    renderRadar(d);
  }
  async function loadAi() {
    try { renderAi(await api('/api/ai-event/dashboard')); return true; }
    catch (e) { message('ai-status',(aiData?'刷新失败（显示可能为旧数据）：':'')+e.message,'bad'); return false; }
  }
  $('ai-refresh').onclick = loadAi;
  for (const [id,endpoint] of [['ai-score-now','score-signals'],['ai-premarket-scan','premarket-scan'],['ai-scan','scan-once'],['ai-backtest','run-backtest']]) {
    $(id).onclick = async () => {
      if (radarEnabled) return;
      disable(['ai-score-now','ai-premarket-scan','ai-scan','ai-backtest'],true);
      message('ai-tools-status','运行中…');
      try {
        const result = await api(`/api/ai-event/${endpoint}`,{});
        let report={};
        try { report=JSON.parse(result.output); } catch {}
        const labels={NO_MARKET_DATA:'未配置行情客户端，未执行计分。',NO_DUE_SAMPLES:'当前无到期计分样本。',
          COMPLETED:report.skipped>0?`已扫描 ${report.scanned} 条，${report.skipped} 条缺少行情。`:'运行完成，已刷新结果。'};
        message('ai-tools-status',mappedAi(labels,report.status,result.ok ? '运行完成，已刷新结果。' : '运行未完成，请检查服务日志。'),result.ok ? 'good' : 'warn');
        await loadAi();
      } catch (e) { message('ai-tools-status',e.message,'bad'); }
      finally { disable(['ai-score-now','ai-premarket-scan','ai-scan','ai-backtest'],radarEnabled); }
    };
  }
  $('ai-live-switch').onclick = async () => {
    if (radarEnabled) return;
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
