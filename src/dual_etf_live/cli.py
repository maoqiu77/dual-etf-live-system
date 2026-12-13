"""Side effects are confined to the live fetch and the final delivery gate."""
import argparse
from datetime import date, datetime

from .calendar_utils import TZ_UTC, TZ_BJT, evaluate_schedule
from .config import load_config, NotificationConfig
from .market_data import fetch_live_market_data, MarketDataFetchError
from .strategy_drawdown import run_drawdown_strategy
from .strategy_ibs import run_ibs_strategy
from .portfolio import build_portfolio_plan
from .notifier import (Cards, build_test_cards, build_signal_cards, build_error_cards,
                       dispatch_notifications, render_dry_run_preview)


def _deliver(cards: Cards, channels: NotificationConfig, dry: bool, banner: str) -> int:
    if dry or not (channels.feishu_webhook_url or channels.dingtalk_webhook_url):
        if not dry:
            print('未配置渠道，请在 .env 或 GitHub Secrets 填写至少一个 Webhook 地址。')
        print(render_dry_run_preview(cards.title, cards.feishu, cards.dingtalk,
                                     '[DRY-RUN · 未发送] '+banner if dry else '[未发送]'))
        return 0 if dry else 1
    results = dispatch_notifications(cards, channels)
    for result in results:
        print(result.channel, result.message)
    return 0 if results and all(r.success for r in results) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='双策略收盘监控 · 仅推送，不交易')
    parser.add_argument('--config', default='config.yaml')
    parser.add_argument('--mode', choices=('morning_digest','pre_open_alert'), default='morning_digest')
    parser.add_argument('--dry-run', action='store_true', help='只在终端预览，不外发')
    parser.add_argument('--test-notify', action='store_true', help='跳过行情，发送连通性测试')
    parser.add_argument('--force', action='store_true', help='手工解除休市或无操作静音，不绕过行情校验')
    parser.add_argument('--as-of', type=date.fromisoformat, help='历史收盘日 YYYY-MM-DD，仅干跑')
    args = parser.parse_args(argv)
    if args.as_of and not args.dry_run:
        print('--as-of 历史回放仅允许与 --dry-run 联用，严禁向实盘群推送历史交易信号')
        return 2
    now = datetime.now(TZ_UTC)
    bj = now.astimezone(TZ_BJT)
    try:
        cfg = load_config(args.config)
        if args.test_notify:
            return _deliver(build_test_cards(cfg, bj), cfg.notifications, args.dry_run, '测试卡片预览')
        decision = evaluate_schedule(args.mode, now, args.as_of)
    except (ValueError, OverflowError):
        print('配置或回放日期无效，请检查 YAML 字段、数值、Webhook 格式及 NYSE 已收盘日期。')
        return 2
    window = decision.execution_window
    if not decision.should_run:
        print(decision.reason)
        if not args.dry_run and (not args.force or now >= window.market_open_utc):
            return 0
    expected = decision.expected_signal_date
    try:
        bundle = fetch_live_market_data(expected, cfg.data, include_sgov=cfg.cash_management.enable_sgov)
        ibs = run_ibs_strategy(bundle)
        dd = run_drawdown_strategy(bundle)
        plan = build_portfolio_plan(bundle, ibs, dd, cfg)
    except MarketDataFetchError as exc:
        details = getattr(exc, 'stale_details', {'行情':'下载、格式或计算异常'})
        print(f'行情核验失败：期望 {expected}，交易信号已阻断。')
        _deliver(build_error_cards(expected, details), cfg.notifications, args.dry_run, '行情异常')
        return 1
    send = args.mode == 'morning_digest' or plan.has_trade_action
    if not send and not (args.dry_run or args.force):
        print('[pre_open_alert] 无调仓指令（has_trade_action=False），静音退出。')
        return 0
    if not args.dry_run and datetime.now(TZ_UTC) >= window.market_open_utc:
        print('已过开盘时间，阻断过期提醒。')
        return 1
    cards = build_signal_cards(plan, ibs, dd, cfg, window, bj, args.mode)
    status = '历史回放' if args.as_of else ('发送' if decision.should_run and send else '静默')
    banner = f'{args.mode} · 正常调度：{status} · {decision.reason} · has_trade_action={plan.has_trade_action}'
    return _deliver(cards, cfg.notifications, args.dry_run, banner)


if __name__ == '__main__':
    raise SystemExit(main())
