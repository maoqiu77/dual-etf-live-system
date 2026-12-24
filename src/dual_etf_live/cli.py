"""Side effects are confined to the live fetch and the final delivery gate."""
import argparse
import json
import re
from pathlib import Path
from dataclasses import replace
from datetime import date, datetime

from .calendar_utils import TZ_UTC, TZ_BJT, evaluate_schedule
from .config import load_config, NotificationConfig
from .market_data import compose_ohlc_fallbacks, make_cboe_index_fallback, fetch_live_market_data, MarketDataFetchError
from .strategy_drawdown import run_drawdown_strategy
from .strategy_ibs import run_ibs_strategy
from .portfolio import build_portfolio_plan
from .notifier import (Cards, build_test_cards, build_signal_cards, build_error_cards,
                       dispatch_notifications, render_dry_run_preview)


def _deliver(cards: Cards, channels: NotificationConfig, dry: bool, banner: str) -> int:
    if dry or not (channels.feishu_webhook_url or channels.dingtalk_webhook_url):
        if not dry:
            print('未配置渠道，请在 .env 或 GitHub Secrets 填写至少一个 Webhook 地址。')
        print(render_dry_run_preview(cards.title, cards.feishu,
                                     cards.dingtalk if channels.dingtalk_webhook_url else None,
                                     '[DRY-RUN · 未发送] '+banner if dry else '[未发送]'))
        return 0 if dry else 1
    results = dispatch_notifications(cards, channels)
    for result in results:
        print(result.channel, result.message)
    return 0 if results and all(r.success for r in results) else 1


def _try_load_schwab_snapshot(cfg, env_path, *, enrich=False):
    """Optionally read live strategy-managed share counts from Schwab (read-only)."""
    from .schwab_readonly import (
        SchwabReadOnlyError,
        _check_http_ok,
        _import_schwab,
        create_readonly_client, enrich_positions_with_quotes,
        load_schwab_config,
        parse_account_refs,
        parse_account_snapshot,
        select_account_ref,
    )
    try:
        s_cfg = load_schwab_config(env_path)
        if not s_cfg.token_path.exists():
            return None
        client = create_readonly_client(s_cfg, auth_mode='existing')
        _, schwab_client_cls = _import_schwab()
        refs = parse_account_refs(_check_http_ok(client.get_account_numbers(), '获取账户列表'))
        if len(refs) > 1 and not s_cfg.account_hash:
            print('[警告] 检测到多个嘉信账户且未设置 SCHWAB_ACCOUNT_HASH，跳过实仓同步。')
            return None
        ref = select_account_ref(refs, s_cfg.account_hash)
        payload = _check_http_ok(
            client.get_account(ref.hash_value, fields=[schwab_client_cls.Account.Fields.POSITIONS]),
            '读取嘉信实仓',
            secrets=(ref.hash_value,),
        )
        managed = cfg.managed_execution_tickers()
        acct = parse_account_snapshot(payload, ref.hash_value, managed_tickers=managed)
        shares = acct.strategy_shares
        if enrich and acct.other_positions:
            try:
                extra = enrich_positions_with_quotes(client, acct.other_positions, secrets=(ref.hash_value,))
                acct = replace(acct, positions=[p for p in acct.positions if p.is_strategy_managed] + list(extra))
            except Exception:
                pass  # Raw broker snapshot remains usable.
        return {sym: shares.get(sym, 0) for sym in managed}, acct, client
    except (SchwabReadOnlyError, Exception) as exc:
        print(f'[警告] 同步嘉信实仓失败，回退使用 config.yaml 持仓（{type(exc).__name__}）。')
        return None


def _build_cli_schwab_fallback(env_path, existing_client=None):
    from .schwab_readonly import create_readonly_client, load_schwab_config, make_schwab_ohlc_fallback

    def lazy_client():
        cfg = load_schwab_config(env_path)
        return create_readonly_client(cfg, auth_mode='existing') if cfg.token_path.exists() else None

    return make_schwab_ohlc_fallback(existing_client if existing_client is not None else lazy_client)


def _load_execution_recap(config_path: str | Path, signal_date: date, state_dir: str | Path | None = None) -> dict | None:
    directory = Path(state_dir) if state_dir else Path(config_path).resolve().parent / '.schwab' / 'state'
    try:
        data = json.loads((directory / 'executions.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    day = signal_date.isoformat()
    entry = data.get(day) if isinstance(data, dict) else None
    if not isinstance(entry, dict) or entry.get('signal_date') not in (None, day):
        return None
    status = str(entry.get('status') or '').strip().upper()
    orders = []
    for o in entry['orders'] if isinstance(entry.get('orders'), list) else []:
        if not isinstance(o, dict) or o.get('action') not in ('BUY', 'SELL'):
            continue
        if not isinstance(o.get('ticker'), str) or not re.fullmatch('[A-Z][A-Z0-9.-]{0,11}', o['ticker']):
            continue
        if any(type(o[k]) is not int or o[k] < 0 for k in ('filled','requested') if o.get(k) is not None):
            continue
        order = {k: o.get(k) for k in ('ticker','action','requested','filled','avg_price','status')}
        if not re.fullmatch('[A-Z_]{0,32}', str(order['status'] or '')):
            continue
        orders.append(order)
    if not orders and status not in ('PARTIAL', 'FAILED', 'UNKNOWN_OUTCOME'):
        return None
    return dict(status=status, orders=orders)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='双策略收盘监控 · 仅推送，不交易')
    parser.add_argument('--config', default='config.yaml')
    parser.add_argument('--state-dir', default=None, help='可选执行账本目录，用于尾盘模式晨报回显成交')
    parser.add_argument('--env', default=None, help='可选环境变量文件路径')
    parser.add_argument('--mode', choices=('morning_digest','pre_open_alert'), default='morning_digest')
    parser.add_argument('--dry-run', action='store_true', help='不发机器人；已配置时仍调用 AI')
    parser.add_argument('--no-llm', action='store_true', help='不调用 AI 或额外宏观行情')
    parser.add_argument('--test-notify', action='store_true', help='跳过行情，发送连通性测试')
    parser.add_argument('--force', action='store_true', help='手工解除休市或无操作静音，不绕过行情校验')
    parser.add_argument('--use-schwab-positions', action='store_true', help='从嘉信只读接口同步真实持仓作为基线')
    parser.add_argument('--as-of', type=date.fromisoformat, help='历史收盘日 YYYY-MM-DD，仅干跑')
    args = parser.parse_args(argv)
    if args.as_of and not args.dry_run:
        print('--as-of 历史回放仅允许与 --dry-run 联用，严禁向实盘群推送历史交易信号')
        return 2
    now = datetime.now(TZ_UTC)
    bj = now.astimezone(TZ_BJT)
    try:
        cfg = load_config(args.config, env_path=args.env) if args.env else load_config(args.config)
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
    llm = broker_snapshot = client = None
    if args.mode == 'morning_digest' and not args.no_llm:
        try:
            from .llm_brief import load_llm_config
            env = Path(args.config).with_name('.env')
            llm = load_llm_config(args.env or (env if env.exists() else '.env'))
        except Exception:
            print('[晨报] AI 配置不可用，保留规则卡片。')
    if args.use_schwab_positions and not args.as_of:
        snapshot = _try_load_schwab_snapshot(cfg, args.env, enrich=bool(llm and llm.enabled))
        if snapshot is not None:
            broker_shares, broker_snapshot, client = snapshot
            cfg = replace(cfg, actual_shares=broker_shares)
    try:
        bundle = fetch_live_market_data(
            expected,
            cfg.data,
            fallback_ohlc_fetcher=None if args.as_of else compose_ohlc_fallbacks(
                _build_cli_schwab_fallback(args.env, client), make_cboe_index_fallback(),
            ),
            include_sgov=cfg.cash_management.enable_sgov,
            extra_execution_tickers=cfg.extra_execution_tickers(),
        )
        ibs = run_ibs_strategy(bundle)
        dd = run_drawdown_strategy(bundle)
        plan = build_portfolio_plan(bundle, ibs, dd, cfg)
        if broker_snapshot is not None:
            plan = replace(plan, baseline_source='schwab_live')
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
    brief = None
    if llm and llm.enabled:
        try:
            from .llm_brief import fetch_optional_macro_snapshot, build_market_brief_context, generate_morning_brief
            context = build_market_brief_context(bundle, ibs, dd, plan, cfg,
                macro_extra=fetch_optional_macro_snapshot(expected), account_snapshot=broker_snapshot)
            brief = generate_morning_brief(context, llm)
        except Exception:
            print('[晨报] AI 分析不可用，保留规则卡片。')
        if not args.dry_run and datetime.now(TZ_UTC) >= window.market_open_utc:
            print('已过开盘时间，阻断过期提醒。')
            return 1
    execution_recap = None
    if args.mode == 'morning_digest' and cfg.execution.timing == 'close_same_day' and not args.as_of:
        execution_recap = _load_execution_recap(args.config, plan.signal_date, args.state_dir)
    cards = build_signal_cards(plan, ibs, dd, cfg, window, bj, args.mode,
                               execution_recap=execution_recap, ai_brief=brief and brief.text, ai_model=brief and brief.model)
    status = '历史回放' if args.as_of else ('发送' if decision.should_run and send else '静默')
    banner = f'{args.mode} · 正常调度：{status} · {decision.reason} · has_trade_action={plan.has_trade_action}'
    return _deliver(cards, cfg.notifications, args.dry_run, banner)


if __name__ == '__main__':
    raise SystemExit(main())
