"""Automated Charles Schwab execution engine with strict safety guards.

Safety invariants:
1. Default mode is dry-run; live mode requires BOTH explicit CLI confirmation
   AND environment variable SCHWAB_LIVE_TRADING_ENABLED=true.
2. Live orders are strictly confined to NYSE regular open window (T+1 open),
   re-checked even after market-data fetches complete.
3. Zero-leverage cash hard-lock: strictly reads currentBalances, preserves
   signed cash/margin debits, deducts open non-strategy BUY orders, and never
   uses Margin buying power.
4. Strict ticker whitelist: only reads/trades strategy-managed ETFs, verified
   again immediately before every preview_order / place_order call.
5. Sell-first barrier: all SELL orders must fully fill before any BUY starts;
   any non-terminal BUY immediately halts remaining BUYs.
6. Safe protective LIMIT DAY (NORMAL session) orders only; never MARKET or
   short-sell; unfilled orders use cancel -> verify terminal -> re-order
   remaining quantity only (at most once).
7. Double idempotency defense: early exclusive flock + pre-submission atomic
   state ledger (recording every order_id immediately) + 60-day broker open
   order check prevent duplicate orders on the same day.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import fcntl
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Iterable, Literal

from .calendar_utils import (
    ExecutionWindow,
    TZ_BJT,
    TZ_ET,
    TZ_UTC,
    get_execution_window,
    is_nyse_trading_day,
    last_closed_nyse_session,
    next_nyse_session_after,
)
from .config import AppConfig
from .market_data import MarketDataBundle, fetch_live_market_data
from .portfolio import OrderInstruction, PortfolioPlan, build_portfolio_plan
from .schwab_readonly import (
    AccountSnapshot,
    QuoteSnapshot,
    SchwabConfig,
    SchwabReadOnlyError,
    _check_http_ok,
    _import_schwab,
    parse_account_refs,
    parse_account_snapshot,
    parse_quotes,
    sanitize_text,
    select_account_ref,
)
from .strategy_drawdown import run_drawdown_strategy
from .strategy_ibs import run_ibs_strategy

TradeMode = Literal['dry-run', 'preview', 'live']

ACTIVE_ORDER_STATUSES = frozenset({
    'AWAITING_PARENT_ORDER',
    'AWAITING_CONDITION',
    'AWAITING_STOP_CONDITION',
    'AWAITING_MANUAL_REVIEW',
    'ACCEPTED',
    'AWAITING_UR_OUT',
    'PENDING_ACTIVATION',
    'QUEUED',
    'WORKING',
    'PENDING_CANCEL',
    'PENDING_REPLACE',
    'NEW',
    'AWAITING_RELEASE_TIME',
    'PENDING_ACKNOWLEDGEMENT',
    'PENDING_RECALL',
})
TERMINAL_ORDER_STATUSES = frozenset({'FILLED', 'CANCELED', 'REJECTED', 'EXPIRED', 'REPLACED'})
BLOCKING_LEDGER_STATUSES = frozenset({'COMPLETED', 'RUNNING', 'PARTIAL', 'UNKNOWN_OUTCOME'})
_ORDER_ID_RE = re.compile(r'/accounts/([^/]+)/orders/(\d+)/?(?:\?.*)?$')


class ExecutionGuardError(RuntimeError):
    """Raised when a safety/risk guard blocks order execution."""


@dataclass(frozen=True)
class TradeGuardConfig:
    open_delay_minutes: int = 1
    window_minutes: int = 15
    max_spread_bps: float = 50.0
    max_gap_pct: float = 0.15
    max_quote_age_seconds: int = 120
    poll_interval_seconds: float = 3.0
    first_wait_seconds: float = 45.0
    reprice_wait_seconds: float = 45.0
    cancel_wait_seconds: float = 20.0
    allow_one_reprice: bool = True
    cash_fee_buffer_usd: float = 1.0
    state_dir: Path = Path('.schwab/state')


@dataclass(frozen=True)
class ActiveOrdersInspection:
    managed_conflicts: list[dict[str, Any]]
    non_strategy_open_buy_usd: float
    has_unpriced_non_strategy_buy: bool


@dataclass(frozen=True)
class OrderExecutionRecord:
    ticker: str
    strategy_ticker: str | None
    action: Literal['BUY', 'SELL']
    requested_shares: int
    adjusted_shares: int
    filled_shares: int
    limit_price: float | None
    avg_fill_price: float | None
    reference_quote: float | None  # Initial arrival Ask (BUY) or Bid (SELL)
    slippage_bps: float | None
    status: str  # DRY_RUN | PREVIEW_OK | PREVIEW_REJECTED | FILLED | PARTIAL | CANCELED | REJECTED | SKIPPED | ERROR
    order_ids: tuple[str, ...] = ()
    note: str = ''
    is_terminal: bool = True


@dataclass(frozen=True)
class TradeRunResult:
    mode: TradeMode
    status: str  # COMPLETED | NO_ACTION | BLOCKED | PARTIAL | FAILED | DRY_RUN | PREVIEW_OK | PREVIEW_REJECTED
    signal_date: date
    execution_date: date
    window: ExecutionWindow
    account_type: str
    account_number_masked: str
    cash_before_usd: float | None
    cash_after_usd: float | None
    records: list[OrderExecutionRecord]
    warnings: list[str]
    block_reason: str | None = None
    post_positions: dict[str, int] | None = None


def round_limit_price(price: float, side: Literal['BUY', 'SELL']) -> float:
    """Round limit price to exact cents: ceiling for BUY, floor for SELL."""
    if not math.isfinite(price) or price <= 0:
        raise ExecutionGuardError(f'无效限价: {price}')
    dec = Decimal(str(price))
    rounding = ROUND_CEILING if side == 'BUY' else ROUND_FLOOR
    rounded = float(dec.quantize(Decimal('0.01'), rounding=rounding))
    if rounded <= 0:
        raise ExecutionGuardError(f'取整后限价非正: {rounded}')
    return rounded


def compute_protective_limit(
    side: Literal['BUY', 'SELL'],
    quote: QuoteSnapshot,
    offset_pct: float,
) -> tuple[float, float]:
    """Return (limit_price, reference_quote) using Ask*(1+offset) or Bid*(1-offset)."""
    if side == 'BUY':
        ref = quote.ask_price
        if ref is None or not math.isfinite(ref) or ref <= 0:
            raise ExecutionGuardError(f'{quote.symbol} 缺少有效卖一价 (Ask)')
        return round_limit_price(ref * (1.0 + offset_pct), 'BUY'), ref
    ref = quote.bid_price
    if ref is None or not math.isfinite(ref) or ref <= 0:
        raise ExecutionGuardError(f'{quote.symbol} 缺少有效买一价 (Bid)')
    return round_limit_price(ref * (1.0 - offset_pct), 'SELL'), ref


def validate_live_quote(
    quote: QuoteSnapshot,
    prev_close: float,
    guards: TradeGuardConfig,
    *,
    now_utc: datetime | None = None,
    market_open_utc: datetime | None = None,
    strict_live: bool = False,
) -> None:
    """Reject missing/crossed/halted/stale quotes, wide spreads, or extreme gaps."""
    if quote.security_status and quote.security_status.lower() != 'normal':
        raise ExecutionGuardError(
            f'{quote.symbol} 交易状态异常（securityStatus={quote.security_status}），已熔断'
        )
    if quote.bid_price is None or quote.ask_price is None:
        raise ExecutionGuardError(f'{quote.symbol} 缺少实时 Bid/Ask 盘口报价，已熔断')
    if quote.bid_price <= 0 or quote.ask_price <= 0 or quote.ask_price < quote.bid_price:
        raise ExecutionGuardError(
            f'{quote.symbol} 盘口报价异常（Bid={quote.bid_price}, Ask={quote.ask_price}），已熔断'
        )
    if quote.spread_bps is None or not math.isfinite(quote.spread_bps):
        raise ExecutionGuardError(f'{quote.symbol} 盘口点差无法计算，已熔断')
    if quote.spread_bps > guards.max_spread_bps:
        raise ExecutionGuardError(
            f'{quote.symbol} 盘口点差过大（{quote.spread_bps:.1f}bp > {guards.max_spread_bps:.1f}bp），已熔断'
        )
    if strict_live:
        if quote.bid_size is not None and quote.bid_size <= 0:
            raise ExecutionGuardError(f'{quote.symbol} 买一挂单量为 0，盘口异常，已熔断')
        if quote.ask_size is not None and quote.ask_size <= 0:
            raise ExecutionGuardError(f'{quote.symbol} 卖一挂单量为 0，盘口异常，已熔断')
        if quote.quote_time_ms is not None and quote.quote_time_ms > 0:
            quote_dt = datetime.fromtimestamp(quote.quote_time_ms / 1000.0, tz=timezone.utc)
            if market_open_utc is not None and quote_dt < market_open_utc - timedelta(seconds=5):
                raise ExecutionGuardError(
                    f'{quote.symbol} 盘口时间戳早于今日开盘（可能仍为盘前/停牌旧价），已熔断'
                )
            if now_utc is not None:
                age_s = (now_utc.astimezone(timezone.utc) - quote_dt).total_seconds()
                if age_s > guards.max_quote_age_seconds:
                    raise ExecutionGuardError(
                        f'{quote.symbol} 盘口报价已陈旧（延迟 {age_s:.0f}s > {guards.max_quote_age_seconds}s），已熔断'
                    )
    if math.isfinite(prev_close) and prev_close > 0:
        mid = (quote.bid_price + quote.ask_price) / 2.0
        gap = abs(mid - prev_close) / prev_close
        if gap > guards.max_gap_pct:
            raise ExecutionGuardError(
                f'{quote.symbol} 实时价 (${mid:.2f}) 相对昨收 (${prev_close:.2f}) 偏离 {gap:.1%}，'
                f'超过熔断上限 {guards.max_gap_pct:.0%}'
            )


def evaluate_execution_window(
    now_utc: datetime,
    guards: TradeGuardConfig,
) -> tuple[bool, str, date, ExecutionWindow]:
    """Check whether now_utc is inside today's NYSE regular open execution window."""
    now = now_utc.astimezone(TZ_UTC)
    signal_date = last_closed_nyse_session(now)
    exec_date = next_nyse_session_after(signal_date)
    window = get_execution_window(exec_date)
    today_et = now.astimezone(TZ_ET).date()
    if not is_nyse_trading_day(today_et):
        return False, f'今日（{today_et} 美东）NYSE 休市，不执行交易', signal_date, window
    if today_et != exec_date:
        return False, f'当前美东日期 {today_et} 与计划执行日 {exec_date} 不一致（可能尚未收盘结算或刚过收盘）', signal_date, window

    earliest = window.market_open_utc + timedelta(minutes=guards.open_delay_minutes)
    latest = window.market_open_utc + timedelta(minutes=guards.window_minutes)
    if now < earliest:
        return (
            False,
            f'尚未到达开盘执行窗口（需在 {earliest.astimezone(TZ_BJT):%H:%M:%S}–{latest.astimezone(TZ_BJT):%H:%M:%S} BJT 之间）',
            signal_date,
            window,
        )
    if now > latest:
        return (
            False,
            f'已超过开盘执行窗口（截止 {latest.astimezone(TZ_BJT):%H:%M:%S} BJT），严禁盘中迟单追价',
            signal_date,
            window,
        )
    return True, '处于 NYSE 常规开盘执行窗口', signal_date, window


def _signed_own_cash(acct: AccountSnapshot) -> float:
    """Signed non-margin cash before clamping: subtracts margin/short/unsettled debits."""
    base = acct.cash_balance if acct.cash_balance is not None else 0.0
    debit_margin = min(0.0, acct.margin_balance) if acct.margin_balance is not None else 0.0
    debit_short = min(0.0, acct.short_balance) if acct.short_balance is not None else 0.0
    debit_unsettled = min(0.0, acct.unsettled_cash) if acct.unsettled_cash is not None else 0.0
    return base + debit_margin + debit_short + debit_unsettled


def compute_strict_own_cash(
    initial_account: AccountSnapshot,
    refreshed_account: AccountSnapshot,
    realized_sell_proceeds: float,
    *,
    strategy_budget_remaining: float,
    reserved_non_strategy_buy_usd: float = 0.0,
) -> float:
    """Compute strict zero-leverage cash cap (never uses margin borrowing).

    Fails closed on UNKNOWN account types, margin/debit calls, or missing
    currentBalances.cashBalance. Never clamps negative margin debits before
    adding sell proceeds, and deducts open non-strategy BUY orders.
    """
    if refreshed_account.account_type not in ('CASH', 'MARGIN'):
        raise ExecutionGuardError(f'无法识别账户类型（{refreshed_account.account_type}），零杠杆保护已阻断买入')
    if refreshed_account.is_in_call is True or (refreshed_account.cash_debit_call_value or 0.0) > 0:
        raise ExecutionGuardError('账户处于保证金/现金追缴状态（isInCall / debitCall），已阻断买入')
    if refreshed_account.cash_balance is None or not refreshed_account.cash_balance_is_current:
        raise ExecutionGuardError('缺少实时 currentBalances.cashBalance，无法确认自有现金，已阻断买入')

    init_signed = _signed_own_cash(initial_account)
    curr_signed = _signed_own_cash(refreshed_account)
    init_raw = initial_account.cash_balance if initial_account.cash_balance is not None else 0.0
    curr_raw = refreshed_account.cash_balance

    if refreshed_account.account_type == 'CASH':
        own_cash = curr_signed - max(0.0, reserved_non_strategy_buy_usd)
        if refreshed_account.settled_funds is not None:
            own_cash = min(own_cash, refreshed_account.settled_funds - max(0.0, reserved_non_strategy_buy_usd))
        if refreshed_account.cash_available_for_trading is not None:
            own_cash = min(own_cash, refreshed_account.cash_available_for_trading)
        return max(0.0, min(own_cash, max(0.0, strategy_budget_remaining)))

    # MARGIN: strictly own cash only, zero margin loan.
    if realized_sell_proceeds > 0 and curr_raw <= init_raw + 0.01:
        # Use min(curr_signed, init_signed) so an intraday manual cash drop is never ignored
        # and a negative starting margin debit is subtracted before adding sell proceeds.
        own_cash = min(curr_signed, init_signed) + realized_sell_proceeds
    else:
        own_cash = curr_signed

    own_cash -= max(0.0, reserved_non_strategy_buy_usd)
    if refreshed_account.available_funds is not None:
        own_cash = min(own_cash, max(0.0, refreshed_account.available_funds))
    elif refreshed_account.cash_available_for_trading is not None:
        own_cash = min(own_cash, max(0.0, refreshed_account.cash_available_for_trading))

    return max(0.0, min(own_cash, max(0.0, strategy_budget_remaining)))


def build_limit_day_order(
    symbol: str,
    side: Literal['BUY', 'SELL'],
    quantity: int,
    limit_price: float,
    *,
    allowed_symbols: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build a Schwab NORMAL-session, DAY, SINGLE equity LIMIT order dict."""
    if allowed_symbols is not None and symbol not in set(allowed_symbols):
        raise ExecutionGuardError(f'标的 {symbol} 不在策略白名单中，严禁下单')
    if quantity <= 0 or type(quantity) is not int:
        raise ExecutionGuardError(f'订单数量必须是正整数: {symbol} qty={quantity}')
    px = round_limit_price(limit_price, side)
    return {
        'session': 'NORMAL',
        'duration': 'DAY',
        'orderType': 'LIMIT',
        'price': f'{px:.2f}',
        'orderLegCollection': [
            {
                'instruction': side,
                'instrument': {'assetType': 'EQUITY', 'symbol': symbol},
                'quantity': quantity,
            }
        ],
        'orderStrategyType': 'SINGLE',
    }


def validate_preview_response(preview_json: Any, label: str, *, secrets: Iterable[str | None] = ()) -> list[str]:
    """Validate Schwab previewOrder HTTP 200 JSON body for rejects, warnings, and alerts."""
    if not isinstance(preview_json, dict):
        raise ExecutionGuardError(f'{label} 预检返回格式异常')
    warnings_out: list[str] = []
    val = preview_json.get('orderValidationResult')
    if isinstance(val, dict):
        rejects = val.get('rejects') or []
        if rejects:
            msgs = [
                sanitize_text(str(item.get('message') if isinstance(item, dict) else item), secrets=secrets)
                for item in rejects
            ]
            raise ExecutionGuardError(f'{label} 被嘉信预检拒绝: {"; ".join(msgs)}')
        for key in ('warns', 'alerts', 'reviews'):
            items = val.get(key) or []
            for item in items:
                msg = item.get('message') if isinstance(item, dict) else str(item)
                if msg:
                    warnings_out.append(f'[Schwab预检-{key}] {sanitize_text(str(msg), secrets=secrets)}')
    strat = preview_json.get('orderStrategy')
    if isinstance(strat, dict):
        st = str(strat.get('status') or '').strip().upper()
        if st in ('REJECTED', 'INVALID'):
            raise ExecutionGuardError(f'{label} 预检策略状态被拒: {st}')
    return warnings_out


def extract_order_id_from_response(
    resp: Any,
    *,
    expected_account_hash: str | None = None,
    secrets: Iterable[str | None] = (),
) -> str:
    status = getattr(resp, 'status_code', None)
    if status not in (200, 201):
        body = ''
        try:
            body = sanitize_text(str(resp.text)[:240], secrets=secrets)
        except Exception:
            pass
        raise ExecutionGuardError(f'下单接口返回异常（HTTP {status}）: {body}')
    headers = getattr(resp, 'headers', None) or {}
    loc = str(headers.get('Location') or headers.get('location') or '').strip()
    match = _ORDER_ID_RE.search(loc)
    if not match:
        raise ExecutionGuardError(f'下单响应缺少有效 Location 订单号: {sanitize_text(loc, secrets=secrets)!r}')
    resp_hash, order_id = match.group(1), match.group(2)
    if expected_account_hash and resp_hash != expected_account_hash:
        raise ExecutionGuardError('下单响应中的账户哈希与目标账户不一致，已阻断')
    return order_id


def parse_order_fill_info(order_json: dict[str, Any]) -> tuple[str, int, float | None]:
    """Extract (status, filled_shares, avg_fill_price) from Schwab get_order JSON."""
    status = str(order_json.get('status') or 'UNKNOWN').strip().upper()
    filled_raw = order_json.get('filledQuantity')
    filled = int(round(float(filled_raw))) if filled_raw is not None else 0

    total_qty = 0.0
    total_notional = 0.0
    for act in order_json.get('orderActivityCollection') or []:
        if not isinstance(act, dict):
            continue
        act_type = str(act.get('activityType') or '').strip().upper()
        exec_type = str(act.get('executionType') or '').strip().upper()
        if act_type and act_type != 'EXECUTION':
            continue
        if exec_type and exec_type != 'FILL':
            continue
        for leg in act.get('executionLegs') or []:
            if not isinstance(leg, dict):
                continue
            q = float(leg.get('quantity') or 0.0)
            p = float(leg.get('price') or 0.0)
            if q > 0 and p > 0:
                total_qty += q
                total_notional += q * p
    if total_qty > 0:
        return status, filled, total_notional / total_qty
    price_fallback = order_json.get('price')
    if filled > 0 and price_fallback is not None:
        try:
            px = float(price_fallback)
            if math.isfinite(px) and px > 0:
                return status, filled, px
        except (TypeError, ValueError):
            pass
    return status, filled, None


def inspect_active_broker_orders(
    client: Any,
    account_hash: str,
    managed_tickers: set[str],
    now_utc: datetime,
    *,
    secrets: Iterable[str | None] = (),
) -> ActiveOrdersInspection:
    """Query Schwab 60-day active orders (UTC-normalized) for managed conflicts & non-strategy BUY exposure."""
    utc_now = now_utc.astimezone(TZ_UTC)
    resp = client.get_orders_for_account(
        account_hash,
        from_entered_datetime=utc_now - timedelta(days=60),
        to_entered_datetime=utc_now + timedelta(minutes=5),
    )
    payload = _check_http_ok(resp, '查询活跃委托单', secrets=secrets)
    if not isinstance(payload, list):
        return ActiveOrdersInspection([], 0.0, False)

    conflicts: list[dict[str, Any]] = []
    non_strategy_buy_usd = 0.0
    has_unpriced_buy = False

    for order in payload:
        if not isinstance(order, dict):
            continue
        status = str(order.get('status') or '').strip().upper()
        if status not in ACTIVE_ORDER_STATUSES:
            continue
        legs = order.get('orderLegCollection') or []
        order_symbols: set[str] = set()
        order_has_non_strategy_buy = False
        order_has_option_buy = False
        buy_qty_total = 0.0
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            inst = leg.get('instrument') or {}
            sym = str(inst.get('symbol') or '').strip().upper()
            asset_t = str(inst.get('assetType') or '').strip().upper()
            if sym:
                order_symbols.add(sym)
            instr = str(leg.get('instruction') or '').strip().upper()
            if sym and sym not in managed_tickers and instr in ('BUY', 'BUY_TO_OPEN', 'BUY_TO_COVER'):
                order_has_non_strategy_buy = True
                if asset_t == 'OPTION':
                    order_has_option_buy = True
                leg_qty = float(leg.get('quantity') or 0.0)
                if leg_qty > 0:
                    buy_qty_total += leg_qty

        if order_symbols & managed_tickers:
            conflicts.append({
                'orderId': str(order.get('orderId', '')),
                'status': status,
                'symbols': sorted(order_symbols & managed_tickers),
            })
        elif order_has_non_strategy_buy:
            rem_qty_raw = order.get('remainingQuantity')
            if rem_qty_raw is not None:
                rem_qty = max(0.0, float(rem_qty_raw))
            else:
                filled_q = float(order.get('filledQuantity') or 0.0)
                total_q = float(order.get('quantity') or buy_qty_total)
                rem_qty = max(0.0, total_q - filled_q)
            if rem_qty > 0:
                px_raw = order.get('price') or order.get('stopPrice')
                try:
                    px = float(px_raw) if px_raw is not None else 0.0
                except (TypeError, ValueError):
                    px = 0.0
                if math.isfinite(px) and px > 0:
                    multiplier = 100.0 if order_has_option_buy else 1.0
                    non_strategy_buy_usd += rem_qty * px * multiplier
                else:
                    has_unpriced_buy = True

    return ActiveOrdersInspection(conflicts, non_strategy_buy_usd, has_unpriced_buy)


class ExecutionStateStore:
    """Atomic 0600 execution ledger with flock to guarantee single-run idempotency."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.ledger_path = self.state_dir / 'executions.json'
        self.lock_path = self.state_dir / 'trade.lock'

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass

    @contextmanager
    def acquire_lock(self):
        self._ensure_dir()
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(self.lock_path, 0o600)
        except OSError:
            pass
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ExecutionGuardError('检测到另一交易进程正在运行（文件锁占用），已阻断防重复下单') from exc
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def load_all(self) -> dict[str, Any]:
        if not self.ledger_path.exists():
            return {}
        try:
            data = json.loads(self.ledger_path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            raise ExecutionGuardError(f'无法读取本地执行账本 {self.ledger_path}，安全阻断') from exc

    def get_live_record(self, exec_date: date) -> dict[str, Any] | None:
        return self.load_all().get(exec_date.isoformat())

    def save_live_record(self, exec_date: date, entry: dict[str, Any]) -> None:
        self._ensure_dir()
        data = self.load_all()
        data[exec_date.isoformat()] = entry
        fd, tmp_name = tempfile.mkstemp(prefix='.exec.', suffix='.tmp', dir=str(self.state_dir))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.ledger_path)
            os.chmod(self.ledger_path, 0o600)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


def _check_account_integrity(account: AccountSnapshot, app_cfg: AppConfig) -> list[str]:
    """Fail-closed on fractional or short managed positions; warn on alias overlap."""
    warnings: list[str] = []
    if account.fractional_strategy_positions:
        syms = ', '.join(f'{p.symbol}={p.net_quantity}' for p in account.fractional_strategy_positions)
        raise ExecutionGuardError(f'策略标的检测到非整数碎股（{syms}），API 仅支持整股，请先人工处理')
    for pos in account.positions:
        if pos.is_strategy_managed and pos.net_quantity < -1e-6:
            raise ExecutionGuardError(f'策略标的 {pos.symbol} 存在空头持仓 ({pos.net_quantity})，策略严禁做空，已阻断')
    held_symbols = {p.symbol for p in account.positions if abs(p.net_quantity) > 1e-6}
    for src, dst in app_cfg.execution.symbol_map.items():
        if src in held_symbols and dst != src:
            warnings.append(
                f'账户中仍持有未映射标的 {src}（当前映射执行标的为 {dst}）；自动执行器仅操作 {dst}，不会触碰 {src}。'
            )
    return warnings


def _poll_order_until(
    client: Any,
    account_hash: str,
    order_id: str,
    timeout_seconds: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
    now_monotonic: Callable[[], float],
    *,
    secrets: Iterable[str | None] = (),
) -> tuple[str, int, float | None]:
    deadline = now_monotonic() + timeout_seconds
    last = ('UNKNOWN', 0, None)
    consecutive_errors = 0
    while True:
        try:
            resp = client.get_order(order_id, account_hash)
            data = _check_http_ok(resp, f'查询订单 {order_id}', secrets=secrets)
            consecutive_errors = 0
        except Exception:
            consecutive_errors += 1
            if consecutive_errors >= 3 or now_monotonic() >= deadline:
                raise
            sleep_fn(max(0.5, poll_interval))
            continue
        status, filled, avg_px = parse_order_fill_info(data)
        last = (status, filled, avg_px)
        if status in TERMINAL_ORDER_STATUSES:
            return last
        if now_monotonic() >= deadline:
            return last
        sleep_fn(poll_interval)


def _cancel_and_confirm_terminal(
    client: Any,
    account_hash: str,
    order_id: str,
    guards: TradeGuardConfig,
    sleep_fn: Callable[[float], None],
    now_monotonic: Callable[[], float],
    *,
    secrets: Iterable[str | None] = (),
) -> tuple[str, int, float | None]:
    try:
        client.cancel_order(order_id, account_hash)
    except Exception:
        # Order may already have filled or encountered transient network issue; poll to confirm truth.
        pass
    return _poll_order_until(
        client,
        account_hash,
        order_id,
        guards.cancel_wait_seconds,
        guards.poll_interval_seconds,
        sleep_fn,
        now_monotonic,
        secrets=secrets,
    )


def _execute_single_live_order(
    client: Any,
    account_hash: str,
    order: OrderInstruction,
    qty: int,
    initial_quote: QuoteSnapshot,
    app_cfg: AppConfig,
    guards: TradeGuardConfig,
    managed_set: set[str],
    remaining_cash_cap: float | None,
    sleep_fn: Callable[[float], None],
    now_monotonic: Callable[[], float],
    *,
    market_open_utc: datetime,
    now_utc_fn: Callable[[], datetime],
    on_before_submit: Callable[[], None] | None = None,
    on_order_submitted: Callable[[str, str, str, int, float], None] | None = None,
    secrets: Iterable[str | None] = (),
) -> OrderExecutionRecord:
    """Execute one BUY or SELL with protective LIMIT DAY + at most 1 safe cancel-reprice."""
    side: Literal['BUY', 'SELL'] = order.action  # type: ignore[assignment]
    limit_px, initial_ref_px = compute_protective_limit(
        side, initial_quote, app_cfg.execution.limit_offset_low_pct
    )

    order_spec = build_limit_day_order(order.ticker, side, qty, limit_px, allowed_symbols=managed_set)
    if on_before_submit:
        on_before_submit()
    place_resp = client.place_order(account_hash, order_spec)
    order_id = extract_order_id_from_response(
        place_resp, expected_account_hash=account_hash, secrets=secrets
    )
    order_ids = [order_id]
    if on_order_submitted:
        on_order_submitted(order_id, order.ticker, side, qty, limit_px)

    try:
        status, filled, avg_px = _poll_order_until(
            client,
            account_hash,
            order_id,
            guards.first_wait_seconds,
            guards.poll_interval_seconds,
            sleep_fn,
            now_monotonic,
            secrets=secrets,
        )
    except Exception:
        # Best-effort cancel of potentially live order before surfacing polling error
        try:
            client.cancel_order(order_id, account_hash)
        except Exception:
            pass
        raise

    total_filled = filled
    est_avg = avg_px if (avg_px is not None and avg_px > 0) else limit_px
    weighted_notional = (est_avg * filled) if filled > 0 else 0.0
    is_terminal = status in TERMINAL_ORDER_STATUSES

    # If still working after first wait and reprice is allowed: cancel -> confirm terminal -> re-order remaining
    if not is_terminal and guards.allow_one_reprice and total_filled < qty:
        c_status, c_filled, c_avg = _cancel_and_confirm_terminal(
            client, account_hash, order_id, guards, sleep_fn, now_monotonic, secrets=secrets
        )
        total_filled = c_filled
        c_est_avg = c_avg if (c_avg is not None and c_avg > 0) else limit_px
        weighted_notional = (c_est_avg * c_filled) if c_filled > 0 else 0.0
        status = c_status
        is_terminal = status in TERMINAL_ORDER_STATUSES

        if not is_terminal:
            return OrderExecutionRecord(
                ticker=order.ticker,
                strategy_ticker=order.strategy_ticker,
                action=side,
                requested_shares=abs(order.delta_shares),
                adjusted_shares=qty,
                filled_shares=total_filled,
                limit_price=limit_px,
                avg_fill_price=(weighted_notional / total_filled) if total_filled > 0 else None,
                reference_quote=initial_ref_px,
                slippage_bps=None,
                status='PARTIAL' if total_filled > 0 else 'ERROR',
                order_ids=tuple(order_ids),
                note=f'撤单后订单仍处于 {status}，停止补单以防重复成交，请人工核查',
                is_terminal=False,
            )

        remaining = qty - total_filled
        if remaining > 0 and status == 'CANCELED':
            _, schwab_client_cls = _import_schwab()
            q_payload = _check_http_ok(
                client.get_quotes(
                    [order.ticker],
                    fields=[schwab_client_cls.Quote.Fields.QUOTE, schwab_client_cls.Quote.Fields.REFERENCE],
                ),
                f'改价前重查 {order.ticker} 盘口',
                secrets=secrets,
            )
            fresh_list = parse_quotes(q_payload, [order.ticker])
            if not fresh_list:
                return OrderExecutionRecord(
                    ticker=order.ticker,
                    strategy_ticker=order.strategy_ticker,
                    action=side,
                    requested_shares=abs(order.delta_shares),
                    adjusted_shares=qty,
                    filled_shares=total_filled,
                    limit_price=limit_px,
                    avg_fill_price=(weighted_notional / total_filled) if total_filled > 0 else None,
                    reference_quote=initial_ref_px,
                    slippage_bps=None,
                    status='PARTIAL' if total_filled > 0 else 'CANCELED',
                    order_ids=tuple(order_ids),
                    note='撤单成功，但改价前无法获取最新盘口，已停止补单',
                    is_terminal=True,
                )
            fresh_q = fresh_list[0]
            try:
                validate_live_quote(
                    fresh_q,
                    order.raw_close,
                    guards,
                    now_utc=now_utc_fn(),
                    market_open_utc=market_open_utc,
                    strict_live=True,
                )
                new_limit, _ = compute_protective_limit(
                    side, fresh_q, app_cfg.execution.limit_offset_high_pct
                )
            except ExecutionGuardError as exc:
                return OrderExecutionRecord(
                    ticker=order.ticker,
                    strategy_ticker=order.strategy_ticker,
                    action=side,
                    requested_shares=abs(order.delta_shares),
                    adjusted_shares=qty,
                    filled_shares=total_filled,
                    limit_price=limit_px,
                    avg_fill_price=(weighted_notional / total_filled) if total_filled > 0 else None,
                    reference_quote=initial_ref_px,
                    slippage_bps=None,
                    status='PARTIAL' if total_filled > 0 else 'CANCELED',
                    order_ids=tuple(order_ids),
                    note=f'撤单成功，改价被风控拦截：{exc}',
                    is_terminal=True,
                )

            if side == 'BUY' and remaining_cash_cap is not None:
                avail_for_rem = max(0.0, remaining_cash_cap - weighted_notional - guards.cash_fee_buffer_usd)
                max_rem = int(math.floor(avail_for_rem / new_limit))
                remaining = min(remaining, max_rem)
                if remaining <= 0:
                    return OrderExecutionRecord(
                        ticker=order.ticker,
                        strategy_ticker=order.strategy_ticker,
                        action=side,
                        requested_shares=abs(order.delta_shares),
                        adjusted_shares=qty,
                        filled_shares=total_filled,
                        limit_price=new_limit,
                        avg_fill_price=(weighted_notional / total_filled) if total_filled > 0 else None,
                        reference_quote=initial_ref_px,
                        slippage_bps=None,
                        status='PARTIAL' if total_filled > 0 else 'CANCELED',
                        order_ids=tuple(order_ids),
                        note='撤单成功，但最新限价超出零杠杆现金上限，停止补买',
                        is_terminal=True,
                    )

            limit_px = new_limit
            spec2 = build_limit_day_order(order.ticker, side, remaining, new_limit, allowed_symbols=managed_set)
            if on_before_submit:
                on_before_submit()
            resp2 = client.place_order(account_hash, spec2)
            oid2 = extract_order_id_from_response(
                resp2, expected_account_hash=account_hash, secrets=secrets
            )
            order_ids.append(oid2)
            if on_order_submitted:
                on_order_submitted(oid2, order.ticker, side, remaining, new_limit)

            try:
                s2, f2, avg2 = _poll_order_until(
                    client,
                    account_hash,
                    oid2,
                    guards.reprice_wait_seconds,
                    guards.poll_interval_seconds,
                    sleep_fn,
                    now_monotonic,
                    secrets=secrets,
                )
            except Exception:
                try:
                    client.cancel_order(oid2, account_hash)
                except Exception:
                    pass
                raise

            if s2 not in TERMINAL_ORDER_STATUSES:
                s2, f2, avg2 = _cancel_and_confirm_terminal(
                    client, account_hash, oid2, guards, sleep_fn, now_monotonic, secrets=secrets
                )
            total_filled += f2
            if f2 > 0:
                est_avg2 = avg2 if (avg2 is not None and avg2 > 0) else new_limit
                weighted_notional += est_avg2 * f2
            is_terminal = s2 in TERMINAL_ORDER_STATUSES
            status = 'FILLED' if total_filled == qty else ('PARTIAL' if total_filled > 0 else s2)
    elif not is_terminal:
        c_status, c_filled, c_avg = _cancel_and_confirm_terminal(
            client, account_hash, order_id, guards, sleep_fn, now_monotonic, secrets=secrets
        )
        total_filled = c_filled
        c_est_avg = c_avg if (c_avg is not None and c_avg > 0) else limit_px
        weighted_notional = (c_est_avg * c_filled) if c_filled > 0 else 0.0
        is_terminal = c_status in TERMINAL_ORDER_STATUSES
        status = 'FILLED' if total_filled == qty else ('PARTIAL' if total_filled > 0 else c_status)

    final_avg = (weighted_notional / total_filled) if total_filled > 0 else None
    slippage_bps = None
    if final_avg is not None and initial_ref_px > 0:
        if side == 'BUY':
            slippage_bps = (final_avg - initial_ref_px) / initial_ref_px * 10000.0
        else:
            slippage_bps = (initial_ref_px - final_avg) / initial_ref_px * 10000.0

    final_status = 'FILLED' if total_filled == qty else ('PARTIAL' if total_filled > 0 else status)
    note = ''
    if not is_terminal:
        note = f'目标 {qty} 股，成交 {total_filled} 股，但撤单未确认终态（{status}），请人工核查'
    elif final_status != 'FILLED':
        note = f'目标 {qty} 股，实际成交 {total_filled} 股（终态 {status}）'
    return OrderExecutionRecord(
        ticker=order.ticker,
        strategy_ticker=order.strategy_ticker,
        action=side,
        requested_shares=abs(order.delta_shares),
        adjusted_shares=qty,
        filled_shares=total_filled,
        limit_price=limit_px,
        avg_fill_price=final_avg,
        reference_quote=initial_ref_px,
        slippage_bps=slippage_bps,
        status=final_status,
        order_ids=tuple(order_ids),
        note=note,
        is_terminal=is_terminal,
    )


def run_schwab_execution(
    app_cfg: AppConfig,
    schwab_cfg: SchwabConfig,
    client: Any,
    *,
    mode: TradeMode = 'dry-run',
    confirm_live: bool = False,
    scheduled: bool = False,
    guards: TradeGuardConfig = TradeGuardConfig(),
    now_utc: datetime | None = None,
    bundle: MarketDataBundle | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_monotonic: Callable[[], float] = time.monotonic,
) -> TradeRunResult:
    """Orchestrate a full safe dry-run, previewOrder, or live Schwab execution."""
    fixed_clock = now_utc is not None
    now = (now_utc or datetime.now(TZ_UTC)).astimezone(TZ_UTC)

    def _current_utc() -> datetime:
        return now if fixed_clock else datetime.now(TZ_UTC)

    secrets = (schwab_cfg.app_key, schwab_cfg.app_secret, schwab_cfg.account_hash)
    warnings: list[str] = []

    # 1. Dual live-trading lock check
    if mode == 'live':
        if not confirm_live:
            raise ExecutionGuardError('实盘模式必须显式传入 --confirm-live')
        if os.getenv('SCHWAB_LIVE_TRADING_ENABLED', '').strip().lower() != 'true':
            raise ExecutionGuardError(
                '实盘总开关未开启：请在 .env 中设置 SCHWAB_LIVE_TRADING_ENABLED=true 后再执行实盘模式'
            )

    in_window, window_reason, signal_date, window = evaluate_execution_window(now, guards)
    if (mode == 'live' or (scheduled and 'NYSE 休市' in window_reason)) and not in_window:
        return TradeRunResult(
            mode=mode,
            status='BLOCKED',
            signal_date=signal_date,
            execution_date=window.execution_date,
            window=window,
            account_type='UNKNOWN',
            account_number_masked='****',
            cash_before_usd=None,
            cash_after_usd=None,
            records=[],
            warnings=[],
            block_reason=window_reason,
        )
    if not in_window:
        warnings.append(f'非开盘实盘窗口（{window_reason}）；当前为 {mode} 演练模式，继续校验。')

    # 2. Acquire exclusive trade.lock EARLY in live mode (before any broker/market calls!)
    store = ExecutionStateStore(guards.state_dir)
    lock_cm = store.acquire_lock() if mode == 'live' else nullcontext()

    with lock_cm:
        if mode == 'live':
            existing = store.get_live_record(window.execution_date)
            if existing and (
                existing.get('status') in BLOCKING_LEDGER_STATUSES
                or existing.get('submission_attempted') is True
            ):
                return TradeRunResult(
                    mode='live',
                    status='BLOCKED',
                    signal_date=signal_date,
                    execution_date=window.execution_date,
                    window=window,
                    account_type='UNKNOWN',
                    account_number_masked='****',
                    cash_before_usd=None,
                    cash_after_usd=None,
                    records=[],
                    warnings=warnings,
                    block_reason=(
                        f'执行日 {window.execution_date} 本地账本已有实盘记录'
                        f'（status={existing.get("status")}, submitted={existing.get("submission_attempted")}），'
                        '已阻断防止当日重复下单'
                    ),
                )

        # 3. Resolve Schwab account & check open orders (60-day lookback)
        _, schwab_client_cls = _import_schwab()
        refs = parse_account_refs(_check_http_ok(client.get_account_numbers(), '获取账户列表', secrets=secrets))
        if len(refs) > 1 and not schwab_cfg.account_hash:
            raise ExecutionGuardError(
                f'检测到 {len(refs)} 个已授权嘉信账户，自动执行模式必须在 .env 明确设置 SCHWAB_ACCOUNT_HASH 锁定目标账户'
            )
        selected_ref = select_account_ref(refs, schwab_cfg.account_hash)
        account_hash = selected_ref.hash_value
        all_secrets = secrets + (account_hash,)

        managed_exec = app_cfg.managed_execution_tickers()
        managed_set = set(managed_exec)

        def _fetch_account() -> AccountSnapshot:
            payload = _check_http_ok(
                client.get_account(account_hash, fields=[schwab_client_cls.Account.Fields.POSITIONS]),
                '获取嘉信账户余额与实仓',
                secrets=all_secrets,
            )
            return parse_account_snapshot(payload, account_hash, managed_tickers=managed_exec)

        def _fetch_quotes(syms: list[str], label: str = '获取策略标的实时盘口') -> dict[str, QuoteSnapshot]:
            q_payload = _check_http_ok(
                client.get_quotes(
                    syms,
                    fields=[schwab_client_cls.Quote.Fields.QUOTE, schwab_client_cls.Quote.Fields.REFERENCE],
                ),
                label,
                secrets=all_secrets,
            )
            return {q.symbol: q for q in parse_quotes(q_payload, syms)}

        # 4. Run frozen dual-strategy signal engine FIRST (slow yfinance download runs before live quote checks)
        initial_quotes = _fetch_quotes(list(managed_exec), '获取映射标的昨收参考价')
        if bundle is None:
            missing_extra = tuple(
                s for s in app_cfg.extra_execution_tickers()
                if s not in initial_quotes or initial_quotes[s].close_price is None or initial_quotes[s].close_price <= 0
            )
            bundle = fetch_live_market_data(
                signal_date,
                app_cfg.data,
                include_sgov=app_cfg.cash_management.enable_sgov,
                extra_execution_tickers=missing_extra,
            )

        # Re-verify execution window AFTER potentially slow market data fetch
        if mode == 'live':
            still_in_win, win_msg, _, _ = evaluate_execution_window(_current_utc(), guards)
            if not still_in_win:
                return TradeRunResult(
                    mode='live',
                    status='BLOCKED',
                    signal_date=signal_date,
                    execution_date=window.execution_date,
                    window=window,
                    account_type='UNKNOWN',
                    account_number_masked=selected_ref.account_number_masked,
                    cash_before_usd=None,
                    cash_after_usd=None,
                    records=[],
                    warnings=warnings,
                    block_reason=f'行情下载完成后复核窗口失败：{win_msg}',
                )

        # Fetch fresh account snapshot & fresh quotes right after market data completes
        account = _fetch_account()
        warnings.extend(_check_account_integrity(account, app_cfg))
        quotes_map = _fetch_quotes(list(managed_exec), '获取策略标的实时盘口')
        active_info = inspect_active_broker_orders(
            client, account_hash, managed_set, _current_utc(), secrets=all_secrets
        )
        if active_info.non_strategy_open_buy_usd > 0:
            warnings.append(
                f'检测到账户内存在未成交的非策略买单约 ${active_info.non_strategy_open_buy_usd:,.2f}，'
                '已从零杠杆可用自有现金中预先扣除。'
            )

        exec_overrides: dict[str, tuple[float, float]] = {}
        for exec_sym in app_cfg.extra_execution_tickers():
            q = quotes_map.get(exec_sym) or initial_quotes.get(exec_sym)
            if q and q.close_price is not None and q.close_price > 0:
                exec_overrides[exec_sym] = (q.close_price, q.close_price)

        broker_actual_shares = {sym: account.strategy_shares.get(sym, 0) for sym in managed_exec}
        live_cfg = replace(app_cfg, actual_shares=broker_actual_shares)
        ibs_res = run_ibs_strategy(bundle)
        dd_res = run_drawdown_strategy(bundle)
        plan: PortfolioPlan = build_portfolio_plan(
            bundle,
            ibs_res,
            dd_res,
            live_cfg,
            execution_close_overrides=exec_overrides or None,
        )

        trade_orders = [o for o in plan.orders if o.action in ('SELL', 'BUY')]
        if not trade_orders:
            return TradeRunResult(
                mode=mode,
                status='NO_ACTION',
                signal_date=plan.signal_date,
                execution_date=window.execution_date,
                window=window,
                account_type=account.account_type,
                account_number_masked=account.account_number_masked,
                cash_before_usd=account.cash_balance,
                cash_after_usd=account.cash_balance,
                records=[],
                warnings=warnings,
                post_positions=broker_actual_shares,
            )

        # 5. Validate quotes before touching any broker order endpoint
        for o in trade_orders:
            q = quotes_map.get(o.ticker)
            if q is None:
                raise ExecutionGuardError(f'缺少 {o.ticker} 实时行情，已阻断')
            if mode == 'live':
                validate_live_quote(
                    q,
                    o.raw_close,
                    guards,
                    now_utc=_current_utc(),
                    market_open_utc=window.market_open_utc,
                    strict_live=True,
                )
            else:
                try:
                    validate_live_quote(q, o.raw_close, guards, strict_live=False)
                except ExecutionGuardError as exc:
                    warnings.append(f'[盘口提示] {exc}（实盘模式将自动阻断）')

        sell_orders = [o for o in trade_orders if o.action == 'SELL']
        buy_orders = [o for o in trade_orders if o.action == 'BUY']

        def _current_strategy_mv(acct: AccountSnapshot) -> float:
            total = 0.0
            for p in acct.positions:
                if not p.is_strategy_managed or p.net_quantity <= 0:
                    continue
                if p.market_value is not None and p.market_value > 0:
                    total += p.market_value
                else:
                    q = quotes_map.get(p.symbol)
                    px = (q.last_price or q.close_price or 0.0) if q else 0.0
                    total += p.net_quantity * px
            return total

        # 6. Non-live modes: dry-run or Schwab previewOrder (strictly inspecting preview JSON!)
        if mode in ('dry-run', 'preview'):
            records: list[OrderExecutionRecord] = []
            preview_rejected = False
            est_sell_proceeds = 0.0
            for o in sell_orders:
                q = quotes_map[o.ticker]
                qty = abs(o.delta_shares)
                lim_px, ref_px = compute_protective_limit('SELL', q, app_cfg.execution.limit_offset_low_pct)
                est_sell_proceeds += qty * lim_px
                if mode == 'preview':
                    spec = build_limit_day_order(o.ticker, 'SELL', qty, lim_px, allowed_symbols=managed_set)
                    p_json = _check_http_ok(
                        client.preview_order(account_hash, spec),
                        f'预检卖单 {o.ticker} x {qty}',
                        secrets=all_secrets,
                    )
                    try:
                        p_warns = validate_preview_response(p_json, f'卖单 {o.ticker}', secrets=all_secrets)
                        warnings.extend(p_warns)
                        st, note = 'PREVIEW_OK', 'Schwab previewOrder 校验通过（未下单）'
                    except ExecutionGuardError as exc:
                        preview_rejected = True
                        st, note = 'PREVIEW_REJECTED', str(exc)
                else:
                    st, note = 'DRY_RUN', '本地演练（未调用券商下单接口）'
                records.append(OrderExecutionRecord(
                    o.ticker, o.strategy_ticker, 'SELL', qty, qty, 0, lim_px, None, ref_px, None, st, (), note
                ))

            if buy_orders and active_info.has_unpriced_non_strategy_buy:
                warnings.append('检测到账户内有无限价（如市价）非策略买单，为防融资透支已暂停买入计算。')
                for o in buy_orders:
                    records.append(OrderExecutionRecord(
                        o.ticker, o.strategy_ticker, 'BUY', abs(o.delta_shares), 0, 0,
                        None, None, None, None, 'SKIPPED', (), '存在无限价非策略买单，已跳过'
                    ))
            else:
                held_mv_after_sell = max(0.0, _current_strategy_mv(account) - est_sell_proceeds)
                strat_budget_rem = max(0.0, app_cfg.portfolio.capital_usd - held_mv_after_sell)
                rem_cash = compute_strict_own_cash(
                    account,
                    account,
                    est_sell_proceeds,
                    strategy_budget_remaining=strat_budget_rem,
                    reserved_non_strategy_buy_usd=active_info.non_strategy_open_buy_usd,
                )
                for o in buy_orders:
                    q = quotes_map[o.ticker]
                    req_qty = abs(o.delta_shares)
                    lim_px, ref_px = compute_protective_limit('BUY', q, app_cfg.execution.limit_offset_low_pct)
                    max_affordable = int(math.floor(max(0.0, rem_cash - guards.cash_fee_buffer_usd) / lim_px))
                    adj_qty = min(req_qty, max_affordable)
                    if adj_qty < req_qty:
                        warnings.append(
                            f'{o.ticker} 受零杠杆自有现金/预算上限（可用 ${rem_cash:,.2f}）约束，'
                            f'买入股数从 {req_qty} 调整为 {adj_qty} 股（绝不使用 Margin 融资）。'
                        )
                    if adj_qty <= 0:
                        records.append(OrderExecutionRecord(
                            o.ticker, o.strategy_ticker, 'BUY', req_qty, 0, 0, lim_px, None, ref_px, None,
                            'SKIPPED', (), '自有现金或策略预算不足 1 股，已跳过（绝不融资）'
                        ))
                        continue
                    rem_cash = max(0.0, rem_cash - adj_qty * lim_px)
                    if mode == 'preview':
                        spec = build_limit_day_order(o.ticker, 'BUY', adj_qty, lim_px, allowed_symbols=managed_set)
                        p_json = _check_http_ok(
                            client.preview_order(account_hash, spec),
                            f'预检买单 {o.ticker} x {adj_qty}',
                            secrets=all_secrets,
                        )
                        try:
                            p_warns = validate_preview_response(p_json, f'买单 {o.ticker}', secrets=all_secrets)
                            warnings.extend(p_warns)
                            st, note = 'PREVIEW_OK', 'Schwab previewOrder 校验通过（未下单）'
                        except ExecutionGuardError as exc:
                            preview_rejected = True
                            st, note = 'PREVIEW_REJECTED', str(exc)
                    else:
                        st, note = 'DRY_RUN', '本地演练（未调用券商下单接口）'
                    records.append(OrderExecutionRecord(
                        o.ticker, o.strategy_ticker, 'BUY', req_qty, adj_qty, 0, lim_px, None, ref_px, None, st, (), note
                    ))

            run_status = (
                'PREVIEW_REJECTED' if preview_rejected else ('PREVIEW_OK' if mode == 'preview' else 'DRY_RUN')
            )
            return TradeRunResult(
                mode=mode,
                status=run_status,
                signal_date=plan.signal_date,
                execution_date=window.execution_date,
                window=window,
                account_type=account.account_type,
                account_number_masked=account.account_number_masked,
                cash_before_usd=account.cash_balance,
                cash_after_usd=account.cash_balance,
                records=records,
                warnings=warnings,
                post_positions=broker_actual_shares,
            )

        # 7. LIVE MODE: Active order conflict check + pre-submission durable ledger
        if active_info.managed_conflicts:
            return TradeRunResult(
                mode='live',
                status='BLOCKED',
                signal_date=plan.signal_date,
                execution_date=window.execution_date,
                window=window,
                account_type=account.account_type,
                account_number_masked=account.account_number_masked,
                cash_before_usd=account.cash_balance,
                cash_after_usd=account.cash_balance,
                records=[],
                warnings=warnings,
                block_reason=f'嘉信账户已有未结策略委单 {active_info.managed_conflicts}，已阻断防重复挂单',
                post_positions=broker_actual_shares,
            )

        ledger_entry: dict[str, Any] = {
            'status': 'RUNNING',
            'submission_attempted': False,
            'signal_date': plan.signal_date.isoformat(),
            'started_at_utc': _current_utc().isoformat(),
            'submitted_order_ids': [],
            'orders': [],
        }
        store.save_live_record(window.execution_date, ledger_entry)

        def _mark_before_submit() -> None:
            ledger_entry['submission_attempted'] = True
            store.save_live_record(window.execution_date, ledger_entry)

        def _record_submitted_oid(oid: str, sym: str, side: str, qty_s: int, lpx: float) -> None:
            ledger_entry['submission_attempted'] = True
            ledger_entry['submitted_order_ids'].append({
                'order_id': oid,
                'ticker': sym,
                'side': side,
                'qty': qty_s,
                'limit_price': lpx,
                'at_utc': _current_utc().isoformat(),
            })
            store.save_live_record(window.execution_date, ledger_entry)

        records = []
        realized_sell_proceeds = 0.0
        sell_all_filled = True

        try:
            # Phase A: SELL orders first (refresh quote right before EACH SELL!)
            for o in sell_orders:
                qty = abs(o.delta_shares)
                fresh_sell_map = _fetch_quotes([o.ticker], f'卖单前刷新 {o.ticker} 实时盘口')
                fresh_sell_q = fresh_sell_map.get(o.ticker)
                if fresh_sell_q is None:
                    raise ExecutionGuardError(f'卖单前缺少 {o.ticker} 实时盘口')
                validate_live_quote(
                    fresh_sell_q,
                    o.raw_close,
                    guards,
                    now_utc=_current_utc(),
                    market_open_utc=window.market_open_utc,
                    strict_live=True,
                )
                rec = _execute_single_live_order(
                    client,
                    account_hash,
                    o,
                    qty,
                    fresh_sell_q,
                    app_cfg,
                    guards,
                    managed_set,
                    remaining_cash_cap=None,
                    sleep_fn=sleep_fn,
                    now_monotonic=now_monotonic,
                    market_open_utc=window.market_open_utc,
                    now_utc_fn=_current_utc,
                    on_before_submit=_mark_before_submit,
                    on_order_submitted=_record_submitted_oid,
                    secrets=all_secrets,
                )
                records.append(rec)
                if rec.filled_shares > 0:
                    fill_px = rec.avg_fill_price if rec.avg_fill_price is not None else (rec.limit_price or 0.0)
                    realized_sell_proceeds += rec.filled_shares * fill_px
                if rec.status != 'FILLED' or not rec.is_terminal:
                    sell_all_filled = False

            # Barrier: never place BUY orders if any SELL did not completely fill
            if not sell_all_filled and buy_orders:
                warnings.append('存在未完全成交的卖单，按纪律已中止后续全部买单，请人工核查。')
                for o in buy_orders:
                    records.append(OrderExecutionRecord(
                        o.ticker, o.strategy_ticker, 'BUY', abs(o.delta_shares), 0, 0,
                        None, None, None, None, 'SKIPPED', (), '前置卖单未全部成交，已中止买入'
                    ))
            elif buy_orders:
                # Re-check non-strategy open BUY exposure and refreshed balances before Phase B
                post_sell_active = inspect_active_broker_orders(
                    client, account_hash, managed_set, _current_utc(), secrets=all_secrets
                )
                if post_sell_active.has_unpriced_non_strategy_buy:
                    warnings.append('检测到账户存在无限价（如市价）非策略买单，为防融资透支已中止买入。')
                    for o in buy_orders:
                        records.append(OrderExecutionRecord(
                            o.ticker, o.strategy_ticker, 'BUY', abs(o.delta_shares), 0, 0,
                            None, None, None, None, 'SKIPPED', (), '存在无限价非策略买单，已中止买入'
                        ))
                else:
                    refreshed = _fetch_account()
                    held_mv = _current_strategy_mv(refreshed)
                    strat_budget_rem = max(0.0, app_cfg.portfolio.capital_usd - held_mv)
                    rem_cash = compute_strict_own_cash(
                        account,
                        refreshed,
                        realized_sell_proceeds,
                        strategy_budget_remaining=strat_budget_rem,
                        reserved_non_strategy_buy_usd=post_sell_active.non_strategy_open_buy_usd,
                    )

                    buy_halted_reason: str | None = None
                    for o in buy_orders:
                        req_qty = abs(o.delta_shares)
                        if buy_halted_reason is not None:
                            records.append(OrderExecutionRecord(
                                o.ticker, o.strategy_ticker, 'BUY', req_qty, 0, 0,
                                None, None, None, None, 'SKIPPED', (), buy_halted_reason
                            ))
                            continue

                        try:
                            fresh_map = _fetch_quotes([o.ticker], f'买单前获取 {o.ticker} 实时盘口')
                            fresh_q = fresh_map.get(o.ticker)
                            if fresh_q is None:
                                raise ExecutionGuardError(f'买单前缺少 {o.ticker} 实时行情')
                            validate_live_quote(
                                fresh_q,
                                o.raw_close,
                                guards,
                                now_utc=_current_utc(),
                                market_open_utc=window.market_open_utc,
                                strict_live=True,
                            )
                            lim_px, ref_px = compute_protective_limit(
                                'BUY', fresh_q, app_cfg.execution.limit_offset_low_pct
                            )
                        except (ExecutionGuardError, SchwabReadOnlyError) as exc:
                            warnings.append(f'买单 {o.ticker} 被风控或行情异常拦截：{exc}')
                            records.append(OrderExecutionRecord(
                                o.ticker, o.strategy_ticker, 'BUY', req_qty, 0, 0,
                                None, None, None, None, 'ERROR', (), str(exc)
                            ))
                            continue

                        max_affordable = int(math.floor(max(0.0, rem_cash - guards.cash_fee_buffer_usd) / lim_px))
                        adj_qty = min(req_qty, max_affordable)
                        if adj_qty < req_qty:
                            warnings.append(
                                f'{o.ticker} 受零杠杆自有现金/预算上限（可用 ${rem_cash:,.2f}）约束，'
                                f'买入股数从 {req_qty} 减至 {adj_qty} 股（绝不融资）。'
                            )
                        if adj_qty <= 0:
                            records.append(OrderExecutionRecord(
                                o.ticker, o.strategy_ticker, 'BUY', req_qty, 0, 0,
                                lim_px, None, ref_px, None, 'SKIPPED', (), '自有现金或策略预算不足 1 股，已跳过'
                            ))
                            continue

                        rec = _execute_single_live_order(
                            client,
                            account_hash,
                            o,
                            adj_qty,
                            fresh_q,
                            app_cfg,
                            guards,
                            managed_set,
                            remaining_cash_cap=rem_cash,
                            sleep_fn=sleep_fn,
                            now_monotonic=now_monotonic,
                            market_open_utc=window.market_open_utc,
                            now_utc_fn=_current_utc,
                            on_before_submit=_mark_before_submit,
                            on_order_submitted=_record_submitted_oid,
                            secrets=all_secrets,
                        )
                        records.append(rec)

                        # P0-1 HARD BARRIER: non-terminal BUY leaves live open exposure -> abort all remaining BUYs
                        if not rec.is_terminal:
                            buy_halted_reason = f'前置买单 {o.ticker} 撤单未确认终态，为防融资透支已中止后续买入'
                            warnings.append(buy_halted_reason)
                            continue

                        if rec.filled_shares > 0:
                            actual_px = rec.avg_fill_price if rec.avg_fill_price is not None else (rec.limit_price or lim_px)
                            rem_cash = max(0.0, rem_cash - rec.filled_shares * actual_px)

            post_acct = _fetch_account()
            post_pos = {sym: post_acct.strategy_shares.get(sym, 0) for sym in managed_exec}

            any_filled = any(r.filled_shares > 0 for r in records)
            any_non_terminal = any(not r.is_terminal for r in records)
            any_bad = any(r.status in ('REJECTED', 'CANCELED', 'ERROR', 'PARTIAL') for r in records)
            any_skipped = any(r.status == 'SKIPPED' for r in records)

            if not any_non_terminal and not any_bad and not any_skipped:
                final_status = 'COMPLETED'
            elif any_filled or (any_skipped and not any_bad and not any_non_terminal):
                final_status = 'PARTIAL'
            else:
                final_status = 'FAILED'

            ledger_entry.update({
                'status': final_status,
                'finished_at_utc': _current_utc().isoformat(),
                'orders': [
                    {
                        'ticker': r.ticker,
                        'action': r.action,
                        'requested': r.requested_shares,
                        'adjusted': r.adjusted_shares,
                        'filled': r.filled_shares,
                        'avg_price': r.avg_fill_price,
                        'status': r.status,
                        'is_terminal': r.is_terminal,
                        'order_ids': list(r.order_ids),
                    }
                    for r in records
                ],
            })
            store.save_live_record(window.execution_date, ledger_entry)
            return TradeRunResult(
                mode='live',
                status=final_status,
                signal_date=plan.signal_date,
                execution_date=window.execution_date,
                window=window,
                account_type=post_acct.account_type,
                account_number_masked=post_acct.account_number_masked,
                cash_before_usd=account.cash_balance,
                cash_after_usd=post_acct.cash_balance,
                records=records,
                warnings=warnings,
                post_positions=post_pos,
            )
        except Exception as exc:
            safe_err = sanitize_text(f'{type(exc).__name__}: {exc}', secrets=all_secrets)
            if ledger_entry.get('submission_attempted'):
                err_status = 'PARTIAL' if any(r.filled_shares > 0 for r in records) else 'UNKNOWN_OUTCOME'
            else:
                err_status = 'FAILED'
            ledger_entry.update({
                'status': err_status,
                'failed_at_utc': _current_utc().isoformat(),
                'error': safe_err,
                'orders': [
                    {
                        'ticker': r.ticker,
                        'action': r.action,
                        'filled': r.filled_shares,
                        'status': r.status,
                        'is_terminal': r.is_terminal,
                        'order_ids': list(r.order_ids),
                    }
                    for r in records
                ],
            })
            store.save_live_record(window.execution_date, ledger_entry)
            raise
