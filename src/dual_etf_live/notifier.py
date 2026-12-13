"""Both channels share the same order text. Credentials are attached only at delivery."""
import base64
from dataclasses import dataclass
from datetime import datetime, date
import hashlib
import hmac
import time
from urllib.parse import quote_plus

import requests

from .calendar_utils import ExecutionWindow, format_execution_hint_cn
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


def _cards(title: str, color: str, blocks: list[str]) -> Cards:
    elements = []
    for block in blocks:
        if elements:
            elements.append({'tag':'hr'})
        elements.append({'tag':'markdown','content':block})
    card = {'header':{'title':{'tag':'plain_text','content':title},'template':color},
            'config':{'wide_screen_mode':True}, 'elements':elements}
    text = '### ' + title + '\n\n' + '\n\n'.join(b.replace('\n','  \n') for b in blocks)
    return Cards(title, {'msg_type':'interactive','card':card},
                 {'msgtype':'markdown','markdown':{'title':title,'text':text}})


def build_signal_cards(plan: PortfolioPlan, ibs: IbsStrategyResult, dd: DrawdownStrategyResult,
                       cfg: AppConfig, window: ExecutionWindow, now_bjt: datetime, mode: str) -> Cards:
    title = '✅【今日无操作】双策略状态简报'
    if plan.has_trade_action:
        when = '今晚' if window.execution_date == now_bjt.date() else '下个交易日'
        title = f'🚨【{when}开盘需操作】双策略信号'
    title += f'（美股收盘日 {plan.signal_date}）'
    label = '早间全量日报' if mode == 'morning_digest' else '盘前操作提醒'
    timing = f'**① {label} · {window.execution_date}**\n' + format_execution_hint_cn(window, now_bjt)
    baseline = ('实际持仓 actual_shares（未列视为 0）' if plan.baseline_source == 'actual_shares'
                else f'{plan.prev_signal_date} 理论目标，非实仓')
    rows = [f'**② 嘉信合并净单** · 对比{baseline}']
    if plan.has_both_sell_and_buy:
        rows.append('**⚠️ 操作顺序：先执行所有 SELL 卖单，确认成交后再挂 BUY 买单**')
    rows.append('标的 | 指令 | 净变动股数 | 目标总股数 | 昨收参考价 | 下单建议（限价区间）')
    for o in plan.orders:
        qty = '0' if o.action == 'HOLD' else f'{o.delta_shares:+d}'
        rows.append(f'**{o.ticker} | {o.action} | {qty}** | {o.target_shares} | ${o.raw_close:.2f} | {o.order_hint}')
    if not plan.orders:
        rows.append('全部保持 USD 现金观望')
    rows.append('核对实际持仓、未成交单与可用资金；按开盘实时盘口重算，勿照抄昨收。')
    p = cfg.portfolio
    lines = [f'**③ S1_IBS（{p.ibs_sleeve_weight:.0%}）**']
    for s, d in ibs.diagnostics.items():
        hit = '<0.20' if d.entry_signal else '>0.80' if d.exit_signal else '中性'
        lines.append(f'{s} IBS {d.ibs:.4f}（{hit}）· {d.status_cn} · 组合 {p.ibs_sleeve_weight*d.sleeve_weight:.1%}')
    r = dd.diagnostics
    regime = {'NORMAL_BULL':'正常','DRAWDOWN_ACUTE':'急性承压','DRAWDOWN_REPAIR':'修复观察'}[r.code]
    lines += [f'**Flagship_LO（{p.drawdown_sleeve_weight:.0%}）· {r.code} {regime}**',
              f'压力 {r.stress_score}/5 · 退出冷静 {r.calm_streak}/5 · C1–C5 '+''.join('●' if v else '○' for v in r.factors),
              f'SPY 回撤 {r.dd252:.2%} · VIX {r.vix:.2f} · 行业广度 50/200 日 {r.breadth50:.0%}/{r.breadth200:.0%}']
    countdown = (f'距重平衡 {r.days_until_next_rebal} 个交易日（{r.next_rebal_date}）'
                 if r.next_rebal_date else '未启动，进入下跌体制当日重平衡')
    lines.append('**引擎 A · 避险（10 日计数）** '+countdown)
    for s, h in r.candidates.items():
        lines.append(f'{s} {"合格" if h.eligible else "不合格"} · 63 日超额 {h.excess:+.2%} · 子仓 {h.weight:.1%}')
    b = r.bounce
    lines.append(f'**引擎 B · SPY 反弹** 子仓 {b.weight:.1%}\nRSI(2) {b.rsi2:.2f} · IBS {b.ibs:.4f} · '
                 f'VIX 拉伸 {b.stretch:.3f}× · {"高于" if b.above_sma5 else "未高于"} SMA5')
    if b.force_exit_signal_date:
        lines.append(f'下一开盘进入第 {b.hold_days+1}/4 日；若未提前退出，{b.force_exit_signal_date} 收盘满 4 日，'
                     f'{b.force_exit_exec_date} 开盘强平该子仓，以合并净单为准。')
    allocation = [f'**④ 资金 ${plan.capital_usd:,.2f} · 缓冲 {plan.cash_buffer:.1%}**', '策略权重 → 整股目标市值']
    allocation += [f'{o.ticker} {o.target_weight:.2%} → ${o.target_shares*o.raw_close:,.2f}' for o in plan.targets.values()]
    allocation.append(f'USD 现金（含缓冲和取整余额）{plan.cash_weight_pct:.2f}% · ${plan.cash_dollars:,.2f}')
    return _cards(title, 'red' if plan.has_trade_action else 'green',
                  [timing, '\n'.join(rows), '\n'.join(lines), '\n'.join(allocation)])


def build_error_cards(expected: date, details: dict[str,str]) -> Cards:
    return _cards('⚠️【数据异常·切勿盲目下单】行情核验失败', 'yellow', [
        f'双策略监控 · 期望 NYSE 收盘日 {expected}，已阻断交易指令。',
        '\n'.join(f'{s}：{detail}' for s, detail in details.items()),
        '**严禁基于旧数据盲目下单，请人工检查 Yahoo Finance 行情与嘉信盘口。**'])


def build_test_cards(cfg: AppConfig, now_bjt: datetime) -> Cards:
    p, n = cfg.portfolio, cfg.notifications
    channels = ' '.join(name for name,url in [('飞书',n.feishu_webhook_url),('钉钉',n.dingtalk_webhook_url)] if url)
    return _cards('🔔【推送连通性测试成功】双策略实盘监控系统','blue', [
        f'{now_bjt:%Y-%m-%d %H:%M:%S} BJT · 渠道：{channels or "未配置"}',
        f'配置资金 ${p.capital_usd:,.2f} · S1_IBS {p.ibs_sleeve_weight:.0%} · Flagship_LO {p.drawdown_sleeve_weight:.0%} · '
        f'SGOV {"开" if cfg.cash_management.enable_sgov else "关"}',
        '仅在手机群内收到此卡才说明该渠道 Webhook 及已开启的加签通过。无交易指令。'])


def render_dry_run_preview(title: str, feishu_payload: dict, dingtalk_payload: dict, extra_banner='') -> str:
    card = feishu_payload['card']
    body = '\n'.join(el.get('content','─'*32) for el in card['elements'])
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
