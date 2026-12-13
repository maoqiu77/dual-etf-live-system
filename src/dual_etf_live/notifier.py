"""Both channels share the same order text. Credentials are attached only at delivery."""
import base64
from dataclasses import dataclass
from datetime import datetime, date
import hashlib
import hmac
import re
import time
from urllib.parse import quote_plus

import requests

from .calendar_utils import ExecutionWindow
from .config import AppConfig, NotificationConfig
from .portfolio import PortfolioPlan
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


def _orders(plan: PortfolioPlan, cfg: AppConfig, window: ExecutionWindow,
            tonight: bool, mode: str) -> str:
    when = '今晚' if tonight else f'{window.execution_date:%m-%d}（{window.weekday_cn}）'
    season = '夏令时' if window.is_dst else '冬令时'
    baseline = ('对比实际持仓' if plan.baseline_source == 'actual_shares'
                else f'对比 {plan.prev_signal_date} 理论目标（非实仓）')
    minimal = mode == 'pre_open_alert'
    if minimal and not plan.has_trade_action:
        return '✅ **本次无买卖指令**'
    rows = []
    if plan.has_trade_action:
        rows.append(f'⏰ **{when} {window.recommended_window_bjt_str} 下单**')
        rows.append(f"<font color='grey'>北京时间 · {window.open_bjt_str} 开盘（{season}）</font>")
    if not minimal:
        rows.append(f"<font color='grey'>晨报 · {baseline}</font>")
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
        side = '🔴 卖出 (SELL)' if o.action == 'SELL' else '🟢 买入 (BUY)'
        note = f'{o.note}，' if o.action == 'SELL' else ''
        rows.append(f'- **{side} {o.ticker} · {abs(o.delta_shares)} 股**'
                    f'（{note}目标共 {o.target_shares} 股 · 约 ${o.delta_usd:,.0f}）')
        rows.append(f"  <font color='grey'>昨收 ${o.raw_close:.2f} · 限价示例 "
                    f'${o.limit_price_low:.2f}–${o.limit_price_high:.2f}</font>')
    if holds:
        prefix = '⚪ **保持不动**：' if plan.has_trade_action else '✅ **本次无买卖指令**，继续持有：'
        rows.append(prefix + '、'.join(holds))
    elif not plan.has_trade_action:
        rows.append('✅ **本次无买卖指令**，保持美元现金观望')
    if plan.has_trade_action:
        e = cfg.execution
        offset = f'{e.limit_offset_low_pct:.2%}–{e.limit_offset_high_pct:.2%}'
        rules = []
        if any(o.action == 'BUY' for o in plan.orders):
            rules.append(f'买单按实时卖一价上浮 {offset}')
        if any(o.action == 'SELL' for o in plan.orders):
            rules.append(f'卖单按实时买一价下浮 {offset}')
        rows.append('💡 嘉信选 **Limit（限价）+ Day（当日）**：' + '，'.join(rules))
    return '\n'.join(rows)


def _allocation(plan: PortfolioPlan) -> str:
    rows = [f'**💰 目标资金分布**（资金 ${plan.capital_usd:,.0f} · 缓冲 {plan.cash_buffer:.1%}）']
    for o in plan.targets.values():
        if o.target_shares > 0 or o.target_weight > 0:
            rows.append(f'- **{o.ticker}**：{o.target_shares} 股（约 ${o.target_shares * o.raw_close:,.0f}，'
                        f'策略权重 {o.target_weight:.1%}）')
    rows.append(f'- **美元现金**：${plan.cash_dollars:,.0f}（占 {plan.cash_weight_pct:.1f}%，含缓冲及取整余款）')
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
                       cfg: AppConfig, window: ExecutionWindow, now_bjt: datetime, mode: str) -> Cards:
    tonight = window.execution_date == now_bjt.date()
    title = '✅ 今日无需操作 · 双策略简报'
    if plan.has_trade_action:
        title = f'🚨 {"今晚" if tonight else "下个"}开盘需操作 · 双策略信号'
    blocks = [_orders(plan, cfg, window, tonight, mode)]
    if mode == 'morning_digest':
        blocks.extend([_allocation(plan), _strategy_summary(ibs, dd, cfg)])
    if plan.baseline_source == 'actual_shares':
        footer = ('仅作手动下单参考，下单前请核对嘉信持仓与实时盘口；成交后更新实仓，'
                  '或在持仓对齐后改回 actual_shares: null，免逐笔记账。')
    else:
        footer = '仅作手动下单参考，下单前请核对嘉信实际股数与实时盘口，按「目标共 X 股」核对差额。'
    return _cards(f'{title}（{plan.signal_date}）', 'red' if plan.has_trade_action else 'green', blocks, footer)


def build_error_cards(expected: date, details: dict[str,str]) -> Cards:
    return _cards('⚠️【数据异常·切勿盲目下单】双策略行情核验失败', 'yellow', [
        f'双策略监控 · 期望 NYSE 收盘日 {expected}，已阻断交易指令。',
        '\n'.join(f'{s}：{detail}' for s, detail in details.items()),
        '**严禁基于旧数据盲目下单，请人工检查 Yahoo Finance 行情与嘉信盘口。**'])


def build_test_cards(cfg: AppConfig, now_bjt: datetime) -> Cards:
    p, n = cfg.portfolio, cfg.notifications
    channels = ' '.join(name for name,url in [('飞书',n.feishu_webhook_url),('钉钉',n.dingtalk_webhook_url)] if url)
    return _cards('🔔 推送连通性测试成功 · 双策略监控','blue', [
        f'{now_bjt:%Y-%m-%d %H:%M:%S} BJT · 渠道：{channels or "未配置"}',
        f'配置资金 ${p.capital_usd:,.2f} · S1_IBS {p.ibs_sleeve_weight:.0%} · Flagship_LO {p.drawdown_sleeve_weight:.0%} · '
        f'SGOV {"开" if cfg.cash_management.enable_sgov else "关"}',
        '仅在手机群内收到此卡才说明该渠道 Webhook 及已开启的加签通过。无交易指令。'])


def render_dry_run_preview(title: str, feishu_payload: dict, dingtalk_payload: dict, extra_banner='') -> str:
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
    return (f'{extra_banner}\n━━ 飞书 Interactive Card · {card["header"]["template"]} ━━\n{title}\n{body}'
            f'\n\n━━ 钉钉 Markdown ━━\n{dingtalk_payload["markdown"]["text"]}')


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
