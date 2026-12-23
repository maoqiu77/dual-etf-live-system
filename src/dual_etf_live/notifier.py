"""Both channels share the same order text. Credentials are attached only at delivery."""
import base64
from dataclasses import dataclass
from datetime import datetime, date
import hashlib
import hmac
import math
import re
import time
from typing import Any
from urllib.parse import quote_plus

import requests

from .calendar_utils import ExecutionWindow
from .config import AppConfig, NotificationConfig
from .portfolio import OrderInstruction, PortfolioPlan
from .strategy_drawdown import DrawdownStrategyResult
from .strategy_ibs import IbsStrategyResult


def sign_feishu(secret: str, timestamp: int | None = None) -> tuple[str,str]:
    ts = str(int(time.time() if timestamp is None else timestamp))
    signature = hmac.digest(f'{ts}\n{secret}'.encode(), b'', 'sha256')
    return ts, base64.b64encode(signature).decode()


def sign_dingtalk(secret: str, timestamp_ms: int | None = None) -> tuple[str,str]:
    ts = str(int(time.time()*1000 if timestamp_ms is None else timestamp_ms))
    signature = hmac.new(secret.encode(), f'{ts}\n{secret}'.encode(), hashlib.sha256).digest()
    return ts, quote_plus(base64.b64encode(signature))


def build_dingtalk_signed_url(webhook_url: str, secret: str | None, timestamp_ms: int | None = None) -> str:
    if not secret:
        return webhook_url
    ts, sig = sign_dingtalk(secret, timestamp_ms)
    sep = '&' if '?' in webhook_url else '?'
    return f'{webhook_url}{sep}timestamp={ts}&sign={sig}'


@dataclass(frozen=True)
class Cards:
    title: str
    feishu: dict
    dingtalk: dict


def _plain_markdown(text: str) -> str:
    return re.sub(r"<font color='(?:red|grey)'>|</font>", '', text)


def _cards(title: str, color: str, blocks: list[str], footer_note: str | None = None) -> Cards:
    elements = []
    for block in blocks:
        if elements:
            elements.append({'tag': 'hr'})
        elements.append({'tag': 'markdown', 'content': block})
    if footer_note:
        elements.append({'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': footer_note}]})
    card = {'header': {'title': {'tag': 'plain_text', 'content': title}, 'template': color},
            'config': {'wide_screen_mode': True}, 'elements': elements}
    text = '### ' + title + '\n\n' + '\n\n'.join(
        _plain_markdown(block).replace('\n', '  \n') for block in blocks)
    if footer_note:
        text += '\n\n' + footer_note
    return Cards(title, {'msg_type': 'interactive', 'card': card},
                 {'msgtype': 'markdown', 'markdown': {'title': title, 'text': text}})


def _sleeve_weights(ticker: str, ibs: IbsStrategyResult, dd: DrawdownStrategyResult,
                    cfg: AppConfig, idx: int = -1) -> tuple[float, float]:
    p = cfg.portfolio
    w_ibs = p.ibs_sleeve_weight * float(ibs.weights[ticker].iloc[idx]) if ticker in ibs.weights.columns else 0.0
    w_dd = p.drawdown_sleeve_weight * float(dd.weights[ticker].iloc[idx]) if ticker in dd.weights.columns else 0.0
    return w_ibs, w_dd


def _split_shares(total: int, w1: float, w2: float) -> tuple[int, int]:
    if total <= 0 or w1 + w2 <= 0:
        return 0, 0
    s1 = min(max(int(math.floor(total * w1 / (w1 + w2) + 0.5)), 0), total)
    return s1, total - s1


def _order_attribution(o: OrderInstruction, ibs: IbsStrategyResult, dd: DrawdownStrategyResult,
                       cfg: AppConfig) -> str:
    sig_ticker = o.strategy_ticker or o.ticker
    if sig_ticker == 'SGOV':
        source = '闲置现金管理'
    else:
        w1_curr, w2_curr = _sleeve_weights(sig_ticker, ibs, dd, cfg, -1)
        w1_prev, w2_prev = _sleeve_weights(sig_ticker, ibs, dd, cfg, -2)
        qty = abs(o.delta_shares)
        if o.action == 'BUY':
            if o.baseline_shares == 0:
                a1, a2 = w1_curr, w2_curr
            else:
                d1, d2 = max(0.0, w1_curr - w1_prev), max(0.0, w2_curr - w2_prev)
                a1, a2 = (d1, d2) if d1 + d2 > 1e-12 else (w1_curr, w2_curr)
        else:
            if o.target_shares == 0:
                a1, a2 = (w1_prev, w2_prev) if w1_prev + w2_prev > 1e-12 else (0.0, 0.0)
            else:
                d1, d2 = max(0.0, w1_prev - w1_curr), max(0.0, w2_prev - w2_curr)
                a1, a2 = (d1, d2) if d1 + d2 > 1e-12 else (
                    (w1_curr, w2_curr) if w1_curr + w2_curr > 1e-12 else (w1_prev, w2_prev))
        if a1 > 1e-12 and a2 > 1e-12:
            s1, s2 = _split_shares(qty, a1, a2)
            source = f'来自策略一 {s1} 股，策略二 {s2} 股' if (s1 > 0 and s2 > 0) else '来自策略一、策略二合并'
        elif a1 > 1e-12:
            source = '来自策略一'
        elif a2 > 1e-12:
            source = '来自策略二'
        else:
            source = ''
    parts = []
    if o.action == 'SELL' and o.target_shares == 0:
        parts.append('全部清仓')
    if source:
        parts.append(source)
    if o.baseline_shares > 0 and o.target_shares > 0:
        parts.append(f'目标共 {o.target_shares} 股')
    return f'（{"，".join(parts)}）' if parts else ''


def _format_fill_price(price: Any) -> str | None:
    if type(price) not in (float, int) or not math.isfinite(price) or price <= 0:
        return None
    if abs(price * 100 - round(price * 100)) < 1e-6:
        return f'${price:.2f}'
    return f'${price:.4f}'.rstrip('0')


def _execution_recap_lines(execution_recap: dict | None) -> tuple[list[str], bool, bool]:
    if not isinstance(execution_recap, dict):
        return [], False, False
    status = str(execution_recap.get('status') or '').strip().upper()
    issue = status in ('PARTIAL', 'FAILED', 'UNKNOWN_OUTCOME')
    orders = [o for o in execution_recap.get('orders') or [] if isinstance(o, dict)
              and o.get('action') in ('BUY', 'SELL') and isinstance(o.get('ticker'), str) and o['ticker'].strip()]
    has_filled = any((o.get('filled') or 0) > 0 for o in orders)
    if not has_filled and not issue:
        return [], False, False
    lines = [f'**⚠️ 昨夜美东尾盘执行未完全成交（状态：{status}）**' if issue else '**⚡ 昨夜美东尾盘已自动成交**']
    for order in sorted(orders, key=lambda o: (o['action'] != 'SELL', o['ticker'])):
        ticker = order['ticker']
        side = '🔴 卖出' if order['action'] == 'SELL' else '🟢 买入'
        price = _format_fill_price(order.get('avg_price'))
        filled, requested = int(order.get('filled') or 0), int(order.get('requested') or 0)
        state = str(order.get('status') or '').strip().upper()
        if filled > 0 and filled >= requested and state in ('', 'FILLED'):
            detail = f'（成交均价 {price}）' if price else ''
            lines.append(f'- {side} **{ticker} · {filled} 股**{detail}')
        else:
            parts = [f'成交 {filled}/{requested} 股' if requested else f'成交 {filled} 股']
            if state:
                parts.append(f'状态 {state}')
            if price:
                parts.append(f'均价 {price}')
            lines.append(f'- {side} **{ticker}**（{"，".join(parts)}）')
    return lines, has_filled, issue


def _orders(plan: PortfolioPlan, ibs: IbsStrategyResult, dd: DrawdownStrategyResult,
            cfg: AppConfig, window: ExecutionWindow, tonight: bool, mode: str,
            execution_recap: dict | None = None) -> str:
    when = '今晚' if tonight else f'{window.execution_date:%m-%d}（{window.weekday_cn}）'
    season = '夏令时' if window.is_dst else '冬令时'
    if plan.baseline_source == 'schwab_live':
        baseline = '对比嘉信实时实仓'
    elif plan.baseline_source == 'actual_shares':
        baseline = '对比实际持仓'
    else:
        baseline = f'对比 {plan.prev_signal_date} 理论目标（非实仓）'
    minimal = mode == 'pre_open_alert'
    if minimal and not plan.has_trade_action:
        return '✅ **本次无买卖指令**'
    rows = []
    if plan.has_trade_action:
        if cfg.execution.timing == 'close_same_day':
            rows.append('⏰ **自动执行已切换为美东尾盘**（15:55–15:59 ET，半日盘 12:55–12:59 ET）')
            rows.append("<font color='grey'>以下为按昨收核算的理论差异，实际调仓以当日尾盘实时信号为准</font>")
        else:
            rows.append(f'⏰ **{when} {window.recommended_window_bjt_str} 下单**')
            rows.append(f"<font color='grey'>北京时间 · {window.open_bjt_str} 开盘（{season}）</font>")
    if not minimal:
        rows.append(f"<font color='grey'>晨报 · {baseline}</font>")
    recap, filled, issue = _execution_recap_lines(execution_recap)
    rows.extend(recap)
    if plan.has_both_sell_and_buy:
        rows.append("<font color='red'>**⚠️ 先等所有卖单成交，再挂买单**</font>")
    holds = []
    for o in plan.orders:
        if o.action == 'HOLD':
            if minimal:
                continue
            # A filtered rebalance leaves the baseline holding unchanged.
            note = '（微小漂移忽略）' if o.noise_filtered else ''
            holds.append(f'{o.ticker} {o.baseline_shares} 股{note}')
            continue
        side = '🔴 卖出' if o.action == 'SELL' else '🟢 买入'
        attr = _order_attribution(o, ibs, dd, cfg)
        mapped = f' [映射自 {o.strategy_ticker}]' if o.strategy_ticker and o.strategy_ticker != o.ticker else ''
        rows.append(f'- **{side} {o.ticker} · {abs(o.delta_shares)} 股**{mapped}{attr}')
        rows.append(f"  <font color='grey'>昨收 ${o.raw_close:.2f} · 限价示例 "
                    f'${o.limit_price_low:.2f}–${o.limit_price_high:.2f}</font>')
    if not plan.has_trade_action and (filled or issue):
        if issue:
            prefix = '⚠️ **请核对昨夜尾盘异常订单**，'
        elif plan.baseline_source != 'schwab_live':
            prefix = '⚠️ **未同步嘉信实仓，请核对持仓**，基准：'
        elif any(o.noise_filtered for o in plan.orders):
            prefix = '✅ **微小偏差未触发调仓**，'
        else:
            prefix = '✅ **实仓已与昨收目标对齐，无需补单**，'
        rows.append(prefix + ('当前持有：' + '、'.join(holds) if holds else ('当前空仓' if issue else '当前空仓观望')))
    elif holds:
        prefix = '⚪ **保持不动**：' if plan.has_trade_action else '✅ **本次无买卖指令**，继续持有：'
        rows.append(prefix + '、'.join(holds))
    elif not plan.has_trade_action:
        rows.append('✅ **本次无买卖指令**，保持美元现金观望')
    if plan.has_trade_action and not (
        cfg.execution.timing == 'close_same_day' and plan.baseline_source == 'schwab_live' and mode == 'morning_digest'
    ):
        e = cfg.execution
        offset = f'{e.limit_offset_low_pct:.2%}–{e.limit_offset_high_pct:.2%}'
        rules = []
        if any(o.action == 'BUY' for o in plan.orders):
            rules.append(f'买单按实时卖一价上浮 {offset}')
        if any(o.action == 'SELL' for o in plan.orders):
            rules.append(f'卖单按实时买一价下浮 {offset}')
        rows.append('💡 嘉信选 **Limit（限价）+ Day（当日）**：' + '，'.join(rules))
    return '\n'.join(rows)


def _dd_defense_context(dd: DrawdownStrategyResult) -> str:
    r = dd.diagnostics
    state = '处于防御状态' if r.code == 'DRAWDOWN_ACUTE' else f'处于修复期（转稳 {r.calm_streak}/5 天）'
    held = '、'.join(f'{s} {h.weight:.0%}' for s, h in r.candidates.items() if h.weight > 0)
    haven = f'避险仓配置 {held}' if held else '避险仓暂未入选'
    parts = [f'目前大盘风险 {r.stress_score}/5 {state}', haven]
    b = r.bounce
    if b.force_exit_exec_date:
        parts.append(f'超卖反弹已是第 {b.hold_days+1}/4 天、最晚 {b.force_exit_exec_date:%m-%d} 结束')
    return '，'.join(parts)


def _allocation(plan: PortfolioPlan, ibs: IbsStrategyResult, dd: DrawdownStrategyResult, cfg: AppConfig) -> str:
    rows = [f'**💰 目标资金分布**（资金 ${plan.capital_usd:,.0f} · 缓冲 {plan.cash_buffer:.1%}）']
    r = dd.diagnostics
    held_items = [o for o in plan.targets.values() if o.target_shares > 0 or o.target_weight > 0]
    held_items.sort(key=lambda o: ((o.strategy_ticker or o.ticker) == 'SGOV', o.ticker))
    for o in held_items:
        amt = o.target_shares * o.raw_close
        sig_ticker = o.strategy_ticker or o.ticker
        mapped = f'（映射自 {o.strategy_ticker}）' if o.strategy_ticker and o.strategy_ticker != o.ticker else ''
        head = f'- **{o.ticker} {o.target_shares} 股**{mapped}（权重 {o.target_weight:.1%}，约 ${amt:,.0f}）：'
        if sig_ticker == 'SGOV':
            detail = '闲置现金管理。'
        else:
            w1, w2 = _sleeve_weights(sig_ticker, ibs, dd, cfg, -1)
            if w1 > 1e-12 and w2 > 1e-12:
                if r.code == 'NORMAL_BULL':
                    detail = f'由两部分合并而成——策略一（短线反转）{w1:.1%} + 策略二（正常底仓）{w2:.1%}。'
                else:
                    detail = (f'由两部分合并而成——策略一（短线反转）{w1:.1%} + '
                              f'策略二（防御期超卖反弹）{w2:.1%}（{_dd_defense_context(dd)}）。')
            elif w1 > 1e-12:
                detail = '来自策略一（短线反转）。'
            elif w2 > 1e-12:
                if sig_ticker == 'SPY':
                    if r.code == 'NORMAL_BULL':
                        detail = '来自策略二（全周期防御 · 正常底仓）。'
                    else:
                        detail = f'来自策略二（防御期超卖反弹，{_dd_defense_context(dd)}）。'
                else:
                    detail = '来自策略二（防御期避险仓）。'
            else:
                detail = '策略配置。'
        rows.append(head + detail)
    ibs_idle = cfg.portfolio.ibs_sleeve_weight * max(0.0, 1.0 - float(ibs.weights.iloc[-1].sum())) > 1e-9
    dd_idle = cfg.portfolio.drawdown_sleeve_weight * max(0.0, 1.0 - float(dd.weights.iloc[-1].sum())) > 1e-9
    if plan.enable_sgov:
        cash_note = '预留缓冲及整股取整余款（其余闲置现金已配 SGOV）。'
    elif ibs_idle and dd_idle:
        cash_note = '留给策略一短线机会、策略二避险仓/后续调仓的预留预算及整股取整余款。'
    elif dd_idle:
        cash_note = '留给策略二避险仓/后续调仓的预留预算及整股取整余款。'
    elif ibs_idle:
        cash_note = '留给策略一短线反转后续进场的预留预算及整股取整余款。'
    else:
        cash_note = '预留缓冲及整股取整余款。'
    rows.append(f'- **剩余现金约 ${plan.cash_dollars:,.0f}**（{plan.cash_weight_pct:.1f}%）：{cash_note}')
    return '\n'.join(rows)


def _strategy_summary(ibs: IbsStrategyResult, dd: DrawdownStrategyResult, cfg: AppConfig) -> str:
    slots = ibs.diagnostics
    if all(d.prev_held and d.curr_held for d in slots.values()):
        short = '策略持有 SPY、QQQ，暂未到卖点'
    elif all(not d.prev_held and not d.curr_held for d in slots.values()):
        short = 'SPY、QQQ 均空仓，暂未到买点'
    else:
        states = {(False, True): '低位触发买入', (True, False): '高位触发卖出',
                  (True, True): '继续持有', (False, False): '空仓观望'}
        short = '；'.join(f'{s} {states[d.prev_held, d.curr_held]}' for s, d in slots.items())
    lines = ['**📊 策略状态速览**', f'- **短线反转**：{short}']
    r = dd.diagnostics
    risk = f'风险 {r.stress_score}/5'
    if r.code == 'NORMAL_BULL':
        lines.append(f'- **全周期防御**：🟢 大盘正常（{risk}），该策略全配 SPY')
        return '\n'.join(lines)

    if r.code == 'DRAWDOWN_ACUTE':
        from .llm_brief import short_term_rebound
        px = dd.regime.get('spy_close', ())
        if short_term_rebound(px):
            defense = f'🔴 中期防御（{risk} · 短线反弹）'
        elif len(px) >= 2 and px.iloc[-1] >= px.iloc[-2]:
            defense = f'🔴 中期防御（{risk} · 低位震荡）'
        else:
            defense = f'🔴 大盘走弱（{risk}），已开启防御'
    else:
        defense = f'🟠 大盘修复中（{risk}），继续防御'
    if r.calm_streak or r.code == 'DRAWDOWN_REPAIR':
        defense += f'（转稳 {r.calm_streak}/5 天）'
    lines.append(f'- **全周期防御**：{defense}')

    held = '、'.join(f'{s} {h.weight:.0%}' for s, h in r.candidates.items() if h.weight > 0)
    haven = f'配置 {held}' if held else '暂未买美债或黄金'
    lines.append(f'- **避险仓**：{haven}，{r.next_rebal_date:%m-%d} 再检查')
    b = r.bounce
    if b.force_exit_signal_date:
        bounce = f'临时买 SPY（第 {b.hold_days+1}/4 天），最晚 {b.force_exit_exec_date:%m-%d} 结束，非清仓'
    else:
        bounce = '暂未触发，等待恐慌急跌机会'
    lines.append(f'- **超卖反弹**：{bounce}')
    return '\n'.join(lines)


def build_signal_cards(plan: PortfolioPlan, ibs: IbsStrategyResult, dd: DrawdownStrategyResult,
                       cfg: AppConfig, window: ExecutionWindow, now_bjt: datetime, mode: str,
                       *, ai_brief: str | None = None, ai_model: str | None = None,
                       execution_recap: dict | None = None) -> Cards:
    tonight = window.execution_date == now_bjt.date()
    title = '✅ 今日无需操作 · 双策略简报'
    if plan.has_trade_action:
        if cfg.execution.timing == 'close_same_day':
            title = '📋 昨收目标与实仓有差异 · 双策略复盘'
        else:
            title = f'🚨 {"今晚" if tonight else "下个"}开盘需操作 · 双策略信号'
    if mode != 'morning_digest' or cfg.execution.timing != 'close_same_day':
        execution_recap = None
    blocks = [_orders(plan, ibs, dd, cfg, window, tonight, mode, execution_recap)]
    if mode == 'morning_digest':
        blocks.extend([_allocation(plan, ibs, dd, cfg), _strategy_summary(ibs, dd, cfg)])
        if ai_brief and ai_brief.strip():
            model = f'模型：{ai_model} · ' if ai_model else ''
            note = f"<font color='grey'>{model}仅供复盘参考，实盘以策略规则为准</font>"
            blocks.append(f'**🧠 盘面与持仓简评**\n{ai_brief.strip()}\n{note}')
    if plan.baseline_source == 'schwab_live':
        if cfg.execution.timing == 'close_same_day':
            footer = '实仓已从嘉信 API 实时同步；自动执行已切换为美东尾盘（15:55–15:59 ET，半日盘 12:55–12:59 ET）。'
        else:
            footer = '实仓已从嘉信 API 实时同步；开盘窗口将按自动化规则核验盘口与零杠杆现金后执行。'
    elif plan.baseline_source == 'actual_shares':
        footer = '仅作手动下单参考，下单前请核对嘉信持仓与实时盘口；成交后请确认云端已更新 config.yaml 实际持仓。'
    else:
        footer = '仅作手动下单参考，下单前请核对嘉信实际股数与实时盘口；如有偏离请更新云端 config.yaml 实际持仓。'
    card_color = 'green'
    if plan.has_trade_action:
        card_color = 'yellow' if (cfg.execution.timing == 'close_same_day' and mode == 'morning_digest') else 'red'
    elif execution_recap:
        _, filled, issue = _execution_recap_lines(execution_recap)
        if issue:
            title, card_color = '⚠️ 尾盘执行异常 · 双策略复盘', 'yellow'
        elif filled:
            title = '✅ 尾盘已调仓 · 双策略复盘'
    return _cards(f'{title}（{plan.signal_date}）', card_color, blocks, footer)


def build_error_cards(expected: date, details: dict[str,str]) -> Cards:
    return _cards('⚠️【数据异常·切勿盲目下单】双策略行情核验失败', 'yellow', [
        f'双策略监控 · 期望 NYSE 收盘日 {expected}，已阻断交易指令。',
        '\n'.join(f'{s}：{detail}' for s, detail in details.items()),
        '**严禁基于旧数据盲目下单，请人工检查 Yahoo Finance 行情与嘉信盘口。**'])


def build_execution_error_cards(exec_date: date, headline: str, details: dict[str, str]) -> Cards:
    return _cards(f'🚨【自动执行异常】{headline}（{exec_date}）', 'red', [
        '\n'.join(f'- **{k}**：{v}' for k, v in details.items()),
        '请登录嘉信客户端核对当日订单与持仓，并在服务器执行 `journalctl -u dual-etf-trade.service -n 100` 查看完整日志。',
    ], '双策略嘉信自动执行器 · 安全告警（敏感字段已脱敏）。')


def build_test_cards(cfg: AppConfig, now_bjt: datetime) -> Cards:
    p, n = cfg.portfolio, cfg.notifications
    channels = ' '.join(name for name,url in [('飞书',n.feishu_webhook_url),('钉钉',n.dingtalk_webhook_url)] if url)
    return _cards('🔔 推送连通性测试成功 · 双策略监控','blue', [
        f'{now_bjt:%Y-%m-%d %H:%M:%S} BJT · 渠道：{channels or "未配置"}',
        f'配置资金 ${p.capital_usd:,.2f} · S1_IBS {p.ibs_sleeve_weight:.0%} · Flagship_LO {p.drawdown_sleeve_weight:.0%} · '
        f'SGOV {"开" if cfg.cash_management.enable_sgov else "关"}',
        '仅在手机群内收到此卡才说明该渠道 Webhook 及已开启的加签通过。无交易指令。'])


def build_token_expiry_cards(
    status: str,
    expires_at_bjt: datetime,
    remaining_seconds: int,
    warn_hours: float = 48.0,
    *, panel_url: str | None = None,
) -> Cards:
    expired = status == 'EXPIRED' or remaining_seconds <= 0
    color = 'red' if expired else 'yellow'
    title = (
        '🚨【立即续签】嘉信 API Token 已过期 · 自动交易暂停'
        if expired
        else '⏰【续签提醒】嘉信 API Token 即将到期 · 请 48h 内续签'
    )
    if expired:
        rem_text = '已过期'
    else:
        hrs = remaining_seconds / 3600.0
        rem_text = f'剩余约 {hrs:.1f} 小时（阈值 {warn_hours:g} 小时）'
    blocks = [
        f'**到期时间**：{expires_at_bjt:%Y-%m-%d %H:%M:%S} BJT（{rem_text}）',
        '打开 GCP 控制台 → `us-stock-dca-vm` → 点击 **SSH**，粘贴执行：\n'
        '`cd /opt/dual-etf-live-system && uv run schwab-check --manual-auth --reauth`\n'
        '按提示打开链接登录嘉信主账户并贴回跳转后的 `https://127.0.0.1:8182/?code=...` 即可（约 30 秒）。',
    ]
    if panel_url and panel_url.startswith('https://'):
        blocks.insert(1, f'手机续签：[打开私有交易控制台]({panel_url.rstrip("/")}/#reauth)')
    return _cards(title, color, blocks, '嘉信 Refresh Token 固定 7 天过期，必须人工浏览器重新授权。')


def build_token_reauth_success_cards(expires_at_bjt: datetime, remaining_seconds: int, mode: str) -> Cards:
    days, hours = divmod(remaining_seconds // 3600, 24)
    source = '自动回跳续签' if mode == 'auto' else '网页粘贴续签'
    return _cards('嘉信 API Token 续签成功', 'green', [
        f'{source} · 预计到期：{expires_at_bjt:%Y-%m-%d %H:%M:%S} BJT（剩余 {days} 天 {hours} 小时）'])


def build_live_switch_cards(enabled: bool, actor: str, now_bjt: datetime) -> Cards:
    action = '开启' if enabled else '暂停'
    return _cards(f'实盘定时下单已{action}', 'green' if enabled else 'yellow', [
        f'私有控制台 · {actor} · {now_bjt:%Y-%m-%d %H:%M:%S} BJT',
        '从下一次定时启动生效，不影响运行中的任务及已有委托。'])


def build_execution_cards(result, now_bjt: datetime) -> Cards:
    mode_tag = {'dry-run': '[DRY-RUN 演练]', 'preview': '[PREVIEW 预检]', 'live': '[LIVE 实盘]'}[result.mode]
    status_meta = {
        'COMPLETED': ('✅ 自动执行完成', 'green'),
        'NO_ACTION': ('✅ 今日无需调仓', 'green'),
        'DRY_RUN': ('🧪 自动执行演练完成', 'blue'),
        'PREVIEW_OK': ('🔍 嘉信预检通过（未下单）', 'blue'),
        'PREVIEW_REJECTED': ('🚨 嘉信预检被拒 · 请排查原因', 'red'),
        'PARTIAL': ('⚠️ 自动执行部分完成 · 请人工复核', 'yellow'),
        'BLOCKED': ('🛑 自动执行已安全阻断', 'yellow'),
        'FAILED': ('🚨 自动执行失败 · 请人工核查', 'red'),
    }
    headline, color = status_meta.get(result.status, (f'执行状态 {result.status}', 'yellow'))
    title = f'{headline} {mode_tag}（{result.execution_date}）'

    summary_lines = [
        f'**信号日**：{result.signal_date} · **执行日**：{result.execution_date} · **时间**：{now_bjt:%H:%M:%S} BJT',
        f'**账户**：`{result.account_number_masked}`（{result.account_type} · 零杠杆现金硬锁）',
    ]
    if result.cash_before_usd is not None:
        after_s = f' → ${result.cash_after_usd:,.2f}' if result.cash_after_usd is not None else ''
        summary_lines.append(f'**账面自有现金**：${result.cash_before_usd:,.2f}{after_s}')
    if result.block_reason:
        summary_lines.append(f"<font color='red'>**阻断原因**：{result.block_reason}</font>")

    blocks = ['\n'.join(summary_lines)]

    if result.records:
        order_lines = ['**📋 委托明细**']
        for r in result.records:
            side = '🔴 卖出' if r.action == 'SELL' else '🟢 买入'
            mapped = f' (映射自 {r.strategy_ticker})' if r.strategy_ticker and r.strategy_ticker != r.ticker else ''
            px_part = f'限价 ${r.limit_price:.2f}' if r.limit_price is not None else '未定限价'
            if r.avg_fill_price is not None:
                slip = f' · 滑点 {r.slippage_bps:+.1f}bp' if r.slippage_bps is not None else ''
                px_part += f' · 成交均价 ${r.avg_fill_price:.2f}{slip}'
            order_lines.append(
                f'- **{side} {r.ticker}{mapped}**：计划 {r.requested_shares} / 调整 {r.adjusted_shares} / '
                f'成交 {r.filled_shares} 股 · `{r.status}`'
            )
            detail = px_part + (f' · {r.note}' if r.note else '')
            order_lines.append(f"  <font color='grey'>{detail}</font>")
        blocks.append('\n'.join(order_lines))

    if result.post_positions is not None:
        held = [f'{k}: {v}' for k, v in sorted(result.post_positions.items()) if v > 0]
        pos_str = '、'.join(held) if held else '策略标的空仓'
        blocks.append(f'**📦 当前策略实仓**：{pos_str}')

    if result.warnings:
        warn_lines = ['**⚠️ 提示与告警**'] + [f'- {w}' for w in result.warnings]
        blocks.append('\n'.join(warn_lines))

    footer = '双策略嘉信自动执行器 · 仅操作白名单策略 ETF，绝不使用 Margin 融资。'
    return _cards(title, color, blocks, footer)


def render_dry_run_preview(title: str, feishu_payload: dict, dingtalk_payload: dict | None = None, extra_banner='') -> str:
    card = feishu_payload['card']
    lines = []
    for el in card['elements']:
        if el['tag'] == 'note':
            lines.extend(item['content'] for item in el['elements'])
        elif el['tag'] == 'hr':
            lines.append('─' * 32)
        else:
            lines.append(_plain_markdown(el['content']))
    body = '\n'.join(lines)
    preview = f'{extra_banner}\n━━ 飞书 Interactive Card · {card["header"]["template"]} ━━\n{title}\n{body}'
    if dingtalk_payload is not None:
        preview += f'\n\n━━ 钉钉 Markdown ━━\n{dingtalk_payload["markdown"]["text"]}'
    return preview


class DeliveryError(RuntimeError):
    pass


def _post(url, payload, timeout, session, keys) -> dict:
    try:
        response = (session or requests).post(url, json=payload, timeout=timeout, allow_redirects=False)
        if response.status_code != 200:
            raise DeliveryError('HTTP 请求失败')
        data = response.json()
        code = next((data[k] for k in keys if k in data), None)
        if type(code) is not int or code != 0:
            raise DeliveryError('机器人未确认成功，请检查权限、加签与安全设置')
        return data
    except DeliveryError:
        raise
    except Exception:
        raise DeliveryError('网络或响应格式异常') from None


def send_feishu(webhook_url, payload, secret=None, timeout=15, session=None) -> dict:
    body = payload.copy()
    if secret:
        body['timestamp'], body['sign'] = sign_feishu(secret)
    return _post(webhook_url, body, timeout, session, ('code','StatusCode'))


def send_dingtalk(webhook_url, payload, secret=None, timeout=15, session=None) -> dict:
    return _post(build_dingtalk_signed_url(webhook_url, secret), payload, timeout, session, ('errcode',))


@dataclass(frozen=True)
class DeliveryResult:
    channel: str
    success: bool
    message: str


def dispatch_notifications(cards: Cards, n: NotificationConfig) -> list[DeliveryResult]:
    results = []
    for name, send, url, secret, body in (
        ('飞书', send_feishu, n.feishu_webhook_url, n.feishu_webhook_secret, cards.feishu),
        ('钉钉', send_dingtalk, n.dingtalk_webhook_url, n.dingtalk_webhook_secret, cards.dingtalk),
    ):
        if url:
            try:
                send(url, body, secret)
                results.append(DeliveryResult(name, True, '接口确认成功'))
            except DeliveryError as exc:
                results.append(DeliveryResult(name, False, str(exc)))
    return results
