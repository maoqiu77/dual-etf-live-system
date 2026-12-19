"""CLI entrypoint for Charles Schwab automated strategy execution (`uv run live-trade`)."""
from __future__ import annotations

import argparse
import os
from datetime import datetime
from pathlib import Path
import sys

from .calendar_utils import TZ_BJT, TZ_UTC
from .config import load_config
from .market_data import MarketDataFetchError
from .notifier import (
    build_error_cards,
    build_execution_cards,
    build_execution_error_cards,
    build_token_expiry_cards,
    dispatch_notifications,
    render_dry_run_preview,
)
from .schwab_executor import (
    ExecutionGuardError,
    TradeGuardConfig,
    run_schwab_execution,
)
from .schwab_readonly import (
    SchwabReadOnlyError,
    create_readonly_client,
    load_schwab_config,
    read_token_health,
    sanitize_text,
)


def _is_oauth_token_error(exc: Exception) -> bool:
    cls_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return (
        'oauth' in cls_name
        or 'invalid_grant' in msg
        or 'refresh_token' in msg
        or 'http 401' in msg
    )


def _send_and_log(cards, notifications) -> bool:
    if not (notifications.feishu_webhook_url or notifications.dingtalk_webhook_url):
        return False
    results = dispatch_notifications(cards, notifications)
    for d in results:
        print(f'[通知] {d.channel}: {d.message}')
    if results and not all(d.success for d in results):
        print('[警告] 部分通知渠道发送失败', file=sys.stderr)
        return False
    return bool(results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='双策略嘉信自动执行器（默认 dry-run，实盘需双重开关确认）'
    )
    parser.add_argument('--config', default='config.yaml', help='策略配置文件路径')
    parser.add_argument('--env', default='.env', help='密钥环境变量文件路径')
    parser.add_argument(
        '--mode',
        choices=('dry-run', 'preview', 'live'),
        default='dry-run',
        help='dry-run（本地演练）| preview（Schwab previewOrder 校验不下单）| live（实盘下单）',
    )
    parser.add_argument('--confirm-live', action='store_true', help='实盘下单必需显式确认开关')
    parser.add_argument('--scheduled', action='store_true', help='定时任务模式（休市日 preview 也静默退出）')
    parser.add_argument('--notify', action='store_true', help='向飞书/钉钉推送执行回执卡片（live/preview 默认推送）')
    parser.add_argument('--no-notify', action='store_true', help='强制禁止外发通知，仅终端打印')
    parser.add_argument('--open-delay-minutes', type=int, default=1, help='常规开盘后等待分钟数（默认 1）')
    parser.add_argument('--window-minutes', type=int, default=15, help='开盘后允许下单截止分钟数（默认 15）')
    parser.add_argument('--close-lead-minutes', type=int, default=5, help='尾盘模式收盘前提前启动分钟数（默认 5）')
    parser.add_argument('--close-cutoff-seconds', type=int, default=15, help='尾盘模式收盘前最后停单秒数（默认 15）')
    parser.add_argument('--max-spread-bps', type=float, default=50.0, help='盘口点差熔断阈值 bps（默认 50）')
    parser.add_argument('--max-gap-pct', type=float, default=0.15, help='相对昨收极端跳空熔断比例（默认 0.15）')
    parser.add_argument('--state-dir', default='.schwab/state', help='幂等锁与执行账本目录')
    args = parser.parse_args(argv)

    now_utc = datetime.now(TZ_UTC)
    now_bjt = now_utc.astimezone(TZ_BJT)
    should_notify = (args.mode in ('live', 'preview') or args.notify) and not args.no_notify

    try:
        app_cfg = load_config(args.config, env_path=args.env)
        schwab_cfg = load_schwab_config(args.env)
    except (ValueError, SchwabReadOnlyError) as exc:
        print(f'[配置错误] {exc}', file=sys.stderr)
        return 2

    panel_url = os.getenv('OPS_PANEL_PUBLIC_URL', '').strip() or None
    secrets = (
        schwab_cfg.app_key,
        schwab_cfg.app_secret,
        schwab_cfg.account_hash,
        app_cfg.notifications.feishu_webhook_url,
        app_cfg.notifications.feishu_webhook_secret,
        app_cfg.notifications.dingtalk_webhook_url,
        app_cfg.notifications.dingtalk_webhook_secret,
    )

    guards = TradeGuardConfig(
        open_delay_minutes=args.open_delay_minutes,
        window_minutes=args.window_minutes,
        close_lead_minutes=args.close_lead_minutes,
        close_cutoff_seconds=args.close_cutoff_seconds,
        max_spread_bps=args.max_spread_bps,
        max_gap_pct=args.max_gap_pct,
        state_dir=Path(args.state_dir),
    )

    try:
        token_health = read_token_health(schwab_cfg.token_path)
        if token_health.status == 'EXPIRED':
            print('[Token 过期] 嘉信 Refresh Token 已过期，无法执行自动交易，请尽快续签。', file=sys.stderr)
            if should_notify:
                cards = build_token_expiry_cards(
                    token_health.status, token_health.expires_at_bjt, token_health.remaining_seconds, panel_url=panel_url
                )
                _send_and_log(cards, app_cfg.notifications)
            return 1

        client = create_readonly_client(schwab_cfg, auth_mode='existing')
        result = run_schwab_execution(
            app_cfg,
            schwab_cfg,
            client,
            mode=args.mode,
            confirm_live=args.confirm_live,
            scheduled=args.scheduled,
            guards=guards,
        )
    except MarketDataFetchError as exc:
        expected = getattr(exc, 'expected_date', now_utc.date())
        details = getattr(exc, 'stale_details', {'行情': sanitize_text(str(exc), secrets)})
        print(f'[行情异常已阻断] {sanitize_text(str(exc), secrets)}', file=sys.stderr)
        if should_notify:
            _send_and_log(build_error_cards(expected, details), app_cfg.notifications)
        return 1
    except (ExecutionGuardError, SchwabReadOnlyError) as exc:
        safe_msg = sanitize_text(str(exc), secrets)
        print(f'[安全拦截] {safe_msg}', file=sys.stderr)
        if should_notify:
            if _is_oauth_token_error(exc):
                _send_and_log(build_token_expiry_cards('EXPIRED', now_bjt, 0, panel_url=panel_url), app_cfg.notifications)
            else:
                _send_and_log(
                    build_execution_error_cards(now_bjt.date(), '安全风控拦截', {'原因': safe_msg}),
                    app_cfg.notifications,
                )
        return 1
    except Exception as exc:
        safe_msg = sanitize_text(str(exc), secrets)
        print(f'[执行异常] {type(exc).__name__}: {safe_msg}', file=sys.stderr)
        if should_notify:
            if _is_oauth_token_error(exc):
                _send_and_log(build_token_expiry_cards('EXPIRED', now_bjt, 0, panel_url=panel_url), app_cfg.notifications)
            else:
                _send_and_log(
                    build_execution_error_cards(
                        now_bjt.date(),
                        '运行时异常',
                        {'异常类型': type(exc).__name__, '摘要': safe_msg[:200]},
                    ),
                    app_cfg.notifications,
                )
        return 1

    cards = build_execution_cards(result, now_bjt)
    if result.status == 'BLOCKED' and result.block_reason:
        if 'NYSE 休市' in result.block_reason or (
            args.scheduled
            and result.block_reason.startswith(('[非半日盘静默]', '[半日盘已收盘静默]'))
        ):
            print(f'[静默退出] {result.block_reason}')
            return 0

    ding_preview = cards.dingtalk if app_cfg.notifications.dingtalk_webhook_url else None
    if should_notify and (app_cfg.notifications.feishu_webhook_url or app_cfg.notifications.dingtalk_webhook_url):
        if result.status == 'NO_ACTION' and args.mode == 'preview' and not args.notify:
            print(render_dry_run_preview(cards.title, cards.feishu, ding_preview, '[PREVIEW · 无调仓静默]'))
            return 0
        _send_and_log(cards, app_cfg.notifications)
    else:
        print(render_dry_run_preview(cards.title, cards.feishu, ding_preview, f'[{args.mode.upper()} · 未外发]'))

    return 0 if result.status in ('COMPLETED', 'NO_ACTION', 'DRY_RUN', 'PREVIEW_OK') else 1


if __name__ == '__main__':
    raise SystemExit(main())
