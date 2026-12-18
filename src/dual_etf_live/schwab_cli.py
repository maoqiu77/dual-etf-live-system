"""Read-only CLI for Charles Schwab OAuth authorization and diagnostics."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .config import TRADABLE_ETFS, VALID_ACTUAL_SHARE_TICKERS, load_config
from .notifier import build_token_expiry_cards, dispatch_notifications
from .schwab_readonly import (
    AccountRef,
    AccountSnapshot,
    QuoteSnapshot,
    SchwabReadOnlyError,
    TokenHealth,
    create_readonly_client,
    fetch_readonly_diagnostics,
    load_schwab_config,
    mask_hash,
    read_token_health,
    sanitize_text,
)


def _fmt_money(val: float | None) -> str:
    return f'${val:,.2f}' if val is not None else '—'


def _fmt_duration(seconds: int) -> str:
    if seconds <= 0:
        return '已过期'
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f'{days} 天 {hours} 小时'
    if hours > 0:
        return f'{hours} 小时 {minutes} 分钟'
    return f'{minutes} 分钟'


def render_token_report(health: TokenHealth, *, warn_hours: float = 48.0) -> str:
    badge = {'OK': '[OK]', 'WARNING': '[即将过期]', 'EXPIRED': '[已过期]'}.get(health.status, health.status)
    lines = [
        '=== 1. Token 状态（7 天硬过期监控） ===',
        f'文件位置  : {health.token_path}',
        f'状态      : {badge}',
        f'创建时间  : {health.created_at_bjt:%Y-%m-%d %H:%M:%S} (北京时间)',
        f'预计到期  : {health.expires_at_bjt:%Y-%m-%d %H:%M:%S} (北京时间)',
        f'剩余有效  : {_fmt_duration(health.remaining_seconds)}',
    ]
    if health.status == 'WARNING':
        lines.append(
            f'提示      : Refresh Token 将在 {warn_hours:g} 小时内到期，建议尽快执行 `uv run schwab-check --manual-auth --reauth`（或本机 `--reauth`）续签。'
        )
    elif health.status == 'EXPIRED':
        lines.append('提示      : Refresh Token 已过期，请执行 `uv run schwab-check --manual-auth --reauth` 重新登录。')
    return '\n'.join(lines)


def render_diagnostics_report(
    refs: list[AccountRef],
    account: AccountSnapshot,
    quotes: list[QuoteSnapshot],
    *,
    show_account_hash: bool = False,
    limit_low_pct: float = 0.0005,
    limit_high_pct: float = 0.0010,
    managed_display_tickers: tuple[str, ...] = TRADABLE_ETFS,
) -> str:
    lines: list[str] = []
    lines.append('=== 2. 账户列表与当前体检账户 ===')
    if len(refs) > 1:
        lines.append(f'检测到 {len(refs)} 个已授权账户（请在 .env 设置 SCHWAB_ACCOUNT_HASH 锁定策略专用账户）：')
    for idx, ref in enumerate(refs, 1):
        marker = '  <-- 当前检查' if ref.hash_value == account.account_hash else ''
        h_str = ref.hash_value if show_account_hash else mask_hash(ref.hash_value)
        lines.append(f'  [{idx}] 账号 {ref.account_number_masked} | hash={h_str}{marker}')
    if not show_account_hash and len(refs) > 1:
        lines.append('  （加参数 `--show-account-hash` 可显示完整 hashValue 供写入 .env）')

    lines.append('')
    lines.append('=== 3. 账户类型与资金（只读） ===')
    type_hint = {
        'CASH': 'CASH（现金账户：需严格遵守 T+1 交割，防 GFV 违规）',
        'MARGIN': 'MARGIN（保证金账户：自动执行层仍将强制 0 杠杆、不借钱）',
    }.get(account.account_type, account.account_type)
    lines.append(f'账户类型          : {type_hint}')
    if account.is_day_trader is not None or account.round_trips is not None:
        lines.append(f'PDT / 近5日T+0    : isDayTrader={account.is_day_trader}, roundTrips={account.round_trips}')
    lines.append(f'总资产 (Net Liq)  : {_fmt_money(account.liquidation_value)}')
    lines.append(f'账面现金          : {_fmt_money(account.cash_balance)}')
    lines.append(f'交易可用现金      : {_fmt_money(account.cash_available_for_trading)}')
    settled_suffix = f'  [{account.settled_funds_source}]' if account.settled_funds_source else ''
    lines.append(f'已交割资金参考    : {_fmt_money(account.settled_funds)}{settled_suffix}')
    lines.append(f'未交割现金        : {_fmt_money(account.unsettled_cash)}')
    if account.account_type == 'MARGIN':
        lines.append(f'保证金买力        : {_fmt_money(account.buying_power)}（策略仅使用自有预算，不使用杠杆）')
        if account.buying_power_non_marginable is not None:
            lines.append(f'非保证金可用资金  : {_fmt_money(account.buying_power_non_marginable)}')

    lines.append('')
    lines.append('=== 4. 策略标的实仓（自动同步预览） ===')
    managed_positions = [p for p in account.positions if p.is_strategy_managed]
    if not managed_positions:
        syms_label = '/'.join(managed_display_tickers)
        sample_pair = ', '.join(f'{s}: 0' for s in managed_display_tickers[:2])
        lines.append(f'当前无任何策略标的（{syms_label}）持仓。')
        lines.append(f'对应 config.yaml actual_shares: {{{sample_pair}}}')
    else:
        for pos in managed_positions:
            lines.append(
                f'  {pos.symbol:<5} 数量={pos.net_quantity:g} | 均价={_fmt_money(pos.average_price)} '
                f'| 市值={_fmt_money(pos.market_value)}'
            )
        shares_str = ', '.join(f'{k}: {v}' for k, v in sorted(account.strategy_shares.items()))
        lines.append(f'对应 config.yaml actual_shares: {{{shares_str}}}')
    if account.fractional_strategy_positions:
        syms = ', '.join(f'{p.symbol}({p.net_quantity})' for p in account.fractional_strategy_positions)
        lines.append(f'⚠️ 注意：检测到策略标的存在碎股 {syms}，自动执行层仅按整股运算，请先确认处理规则。')
    if account.other_positions:
        other_syms = ', '.join(f'{p.symbol}({p.net_quantity:g})' for p in account.other_positions)
        lines.append(f'账户内其他非策略持仓（自动执行绝不触碰）: {other_syms}')

    lines.append('')
    lines.append('=== 5. Market Data 实时盘口报价验收 ===')
    if not quotes:
        lines.append('未返回任何行情报价，请检查 Market Data Production 权限。')
    else:
        lines.append(
            f'{"代码":<6} {"买一 Bid":>10} {"卖一 Ask":>10} {"点差(bps)":>10} {"最新/收":>10}  '
            f'{"保护限价买示例":>18}'
        )
        for q in quotes:
            bid_s = _fmt_money(q.bid_price)
            ask_s = _fmt_money(q.ask_price)
            sp_s = f'{q.spread_bps:.1f}bp' if q.spread_bps is not None else '—'
            ref_px = q.last_price if q.last_price is not None else (q.mark_price if q.mark_price is not None else q.close_price)
            ref_s = _fmt_money(ref_px)
            if q.ask_price is not None and q.ask_price > 0:
                buy_lo = q.ask_price * (1.0 + limit_low_pct)
                buy_hi = q.ask_price * (1.0 + limit_high_pct)
                lim_s = f'${buy_lo:.2f}–${buy_hi:.2f}'
            else:
                lim_s = '—'
            lines.append(f'{q.symbol:<6} {bid_s:>10} {ask_s:>10} {sp_s:>10} {ref_s:>10}  {lim_s:>18}')

    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='嘉信（Charles Schwab）只读授权与连通体检工具（严禁任何下单操作）'
    )
    parser.add_argument('--env', default='.env', help='环境变量文件路径（默认 .env）')
    parser.add_argument('--config', default='config.yaml', help='策略配置文件路径（用于读取 SGOV 开关和限价偏移）')
    auth_group = parser.add_mutually_exclusive_group()
    auth_group.add_argument('--auth', action='store_true', help='拉起本机浏览器与本地 HTTPS 回调完成 OAuth 授权')
    auth_group.add_argument('--manual-auth', action='store_true', help='打印授权链接并手动粘贴回调 URL（适合远程/无浏览器环境）')
    parser.add_argument('--reauth', action='store_true', help='强制覆盖已有 Token 并重新授权（可与 --auth 或 --manual-auth 联用）')
    parser.add_argument('--token-only', action='store_true', help='仅离线检查本地 Token 剩余有效期，不访问 Schwab 接口')
    parser.add_argument('--notify-expiring', action='store_true', help='与 --token-only 联用：Token 即将到期或已过期时发飞书/钉钉提醒')
    parser.add_argument('--warn-hours', type=float, default=48.0, help='Token 剩余寿命低于此小时数时告警（默认 48）')
    parser.add_argument('--show-account-hash', action='store_true', help='在终端输出完整 accountHash 以便写入 .env')
    parser.add_argument('--check-close-quotes', action='store_true', help='额外验证尾盘模式所需的全套 16 ETF 与 $VIX/$VIX3M/$IRX 报价')
    parser.add_argument('--symbols', help='自定义报价测试标的，逗号分隔（默认读取策略 ETF 列表）')
    args = parser.parse_args(argv)

    if args.token_only:
        import os
        from dotenv import load_dotenv
        from .schwab_readonly import DEFAULT_TOKEN_PATH

        env_file = Path(args.env)
        if env_file.exists():
            load_dotenv(env_file, override=False, interpolate=False)
        token_path = Path(os.getenv('SCHWAB_TOKEN_PATH', str(DEFAULT_TOKEN_PATH)).strip() or str(DEFAULT_TOKEN_PATH)).expanduser()
        try:
            health = read_token_health(token_path, warn_hours=args.warn_hours)
        except SchwabReadOnlyError as exc:
            print(f'[Token 检查失败] {exc}', file=sys.stderr)
            if args.notify_expiring and Path(args.config).exists():
                try:
                    from datetime import datetime
                    from .calendar_utils import TZ_BJT
                    app_cfg = load_config(args.config, env_path=args.env)
                    cards = build_token_expiry_cards('EXPIRED', datetime.now(TZ_BJT), 0, args.warn_hours,
                                                     panel_url=os.getenv('OPS_PANEL_PUBLIC_URL', '').strip() or None)
                    dispatch_notifications(cards, app_cfg.notifications)
                except Exception:
                    pass
            return 1
        print(render_token_report(health, warn_hours=args.warn_hours))
        if health.status != 'OK' and args.notify_expiring and Path(args.config).exists():
            try:
                app_cfg = load_config(args.config, env_path=args.env)
                cards = build_token_expiry_cards(
                    health.status, health.expires_at_bjt, health.remaining_seconds, args.warn_hours,
                    panel_url=os.getenv('OPS_PANEL_PUBLIC_URL', '').strip() or None,
                )
                for res in dispatch_notifications(cards, app_cfg.notifications):
                    print(f'[提醒推送] {res.channel}: {res.message}')
            except Exception as exc:
                print(f'[提醒推送失败] {type(exc).__name__}', file=sys.stderr)
        return 0 if health.status == 'OK' else 1

    try:
        cfg = load_schwab_config(args.env)
    except SchwabReadOnlyError as exc:
        print(f'[配置错误] {exc}', file=sys.stderr)
        return 2

    # Load optional strategy config for SGOV flag, symbol_map, and limit offset display
    limit_low, limit_high = 0.0005, 0.0010
    default_symbols = list(TRADABLE_ETFS)
    managed_tickers = VALID_ACTUAL_SHARE_TICKERS
    if Path(args.config).exists():
        try:
            app_cfg = load_config(args.config, env_path=args.env)
            limit_low = app_cfg.execution.limit_offset_low_pct
            limit_high = app_cfg.execution.limit_offset_high_pct
            default_symbols = list(app_cfg.managed_execution_tickers())
            managed_tickers = tuple(dict.fromkeys(VALID_ACTUAL_SHARE_TICKERS + app_cfg.managed_execution_tickers()))
        except ValueError:
            pass

    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(',') if s.strip()]
    else:
        symbols = default_symbols

    if args.manual_auth:
        auth_mode = 'manual'
    elif args.auth or args.reauth:
        auth_mode = 'browser'
    else:
        auth_mode = 'existing'

    try:
        if auth_mode == 'browser':
            print(
                '即将启动本地 HTTPS 回调服务并打开浏览器登录嘉信主账户。\n'
                '提示：授权完成后浏览器跳回 https://127.0.0.1:8182 时会显示自签名证书安全提示，\n'
                '      核对地址确实是 127.0.0.1:8182 后，点「高级 → 继续前往 127.0.0.1」即可完成。'
            )
        client = create_readonly_client(cfg, auth_mode=auth_mode, reauth=args.reauth)
        health = read_token_health(cfg.token_path, warn_hours=args.warn_hours)
        print(render_token_report(health, warn_hours=args.warn_hours))
        print('')
        refs, account, quotes = fetch_readonly_diagnostics(
            client,
            configured_account_hash=cfg.account_hash,
            symbols=symbols,
            managed_tickers=managed_tickers,
        )
        print(
            render_diagnostics_report(
                refs,
                account,
                quotes,
                show_account_hash=args.show_account_hash,
                limit_low_pct=limit_low,
                limit_high_pct=limit_high,
                managed_display_tickers=tuple(default_symbols),
            )
        )
        if args.check_close_quotes:
            from .market_data import REQUIRED_ETFS
            from .schwab_readonly import (
                SCHWAB_MACRO_CANDIDATES,
                _check_http_ok,
                _import_schwab,
                fetch_macro_quotes_resilient,
                parse_quotes,
            )

            _, schwab_client_cls = _import_schwab()
            etf_syms = list(dict.fromkeys(list(REQUIRED_ETFS) + list(default_symbols)))
            raw_q = _check_http_ok(
                client.get_quotes(
                    etf_syms,
                    fields=[schwab_client_cls.Quote.Fields.QUOTE, schwab_client_cls.Quote.Fields.REFERENCE],
                ),
                '尾盘 16 ETF 行情检查',
            )
            qmap = {q.symbol: q for q in parse_quotes(raw_q, etf_syms)}
            macro_map = fetch_macro_quotes_resilient(
                client,
                keys=('^VIX', '^VIX3M', '^IRX'),
                secrets=(cfg.app_key, cfg.app_secret, cfg.account_hash),
            )
            print('\n=== 6. 尾盘模式全量信号行情验收（16 ETF + 宏观指数） ===')
            missing_etfs = [s for s in REQUIRED_ETFS if s not in qmap or (qmap[s].last_price or qmap[s].close_price or 0) <= 0]
            print(f'16 只信号 ETF : {len(REQUIRED_ETFS) - len(missing_etfs)}/{len(REQUIRED_ETFS)} 正常' + (f'（缺失: {missing_etfs}）' if missing_etfs else ' ✅'))
            for yf_sym, cands in SCHWAB_MACRO_CANDIDATES.items():
                hit = next((macro_map[c] for c in cands if c in macro_map), None)
                if hit:
                    px = hit.last_price or hit.mark_price or hit.close_price
                    extra = '（仅作参考：rf_daily 固定使用滞后 T-1 Yahoo ^IRX）' if yf_sym == '^IRX' else ''
                    print(f'  {yf_sym:<7} -> {hit.symbol:<8} 最新={px:.2f} (open={hit.open_price}, high={hit.high_price}, low={hit.low_price}) ✅{extra}')
                else:
                    note = '（可安全沿用 T-1）' if yf_sym != '^VIX' else ' ⚠️ 尾盘必需'
                    print(f'  {yf_sym:<7} -> 未返回（候选 {cands}）{note}')
        print('\n✅ 只读体检通过（未发起任何下单请求）。')
        return 0
    except SchwabReadOnlyError as exc:
        print(f'[Schwab 只读体检失败] {sanitize_text(str(exc), (cfg.app_key, cfg.app_secret, cfg.account_hash))}', file=sys.stderr)
        return 1
    except Exception as exc:
        safe = sanitize_text(str(exc), (cfg.app_key, cfg.app_secret, cfg.account_hash))
        print(f'[运行异常] {type(exc).__name__}: {safe}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
