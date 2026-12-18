"""Net first, then budget, round once and reconcile the single account."""
from dataclasses import dataclass
from datetime import date
import math
from typing import Literal

import numpy as np
import pandas as pd
from .config import AppConfig
from .market_data import LIVE_TRADABLE_ETFS, MarketDataBundle, MarketDataFetchError
from .strategy_ibs import IbsStrategyResult
from .strategy_drawdown import DrawdownStrategyResult


@dataclass(frozen=True)
class OrderInstruction:
    ticker: str
    action: Literal['BUY','SELL','HOLD']
    delta_shares: int
    baseline_shares: int
    target_shares: int
    raw_close: float
    prev_weight: float
    target_weight: float
    delta_weight: float
    delta_usd: float
    target_dollars: float
    noise_filtered: bool
    note: str
    limit_price_low: float | None
    limit_price_high: float | None
    order_hint: str
    strategy_ticker: str | None = None


@dataclass(frozen=True)
class PortfolioPlan:
    signal_date: date
    prev_signal_date: date
    capital_usd: float
    cash_buffer: float
    investable_usd: float
    enable_sgov: bool
    baseline_source: str
    orders: list[OrderInstruction]
    has_trade_action: bool
    has_both_sell_and_buy: bool
    allocated_dollars: float
    allocated_weight_pct: float
    cash_dollars: float
    cash_weight_pct: float
    sgov_order: OrderInstruction | None
    targets: dict[str,OrderInstruction]


def combine_strategy_weights(ibs_weights: pd.DataFrame, dd_weights: pd.DataFrame,
                             ibs_sleeve_weight: float = .5, dd_sleeve_weight: float = .5) -> pd.DataFrame:
    cols = list(LIVE_TRADABLE_ETFS)
    return ibs_sleeve_weight * ibs_weights[cols] + dd_sleeve_weight * dd_weights[cols]


def _order(symbol: str, prev: float, weight: float, yesterday: float, px: float,
           budget: float, cfg: AppConfig, strategy_ticker: str | None = None) -> OrderInstruction:
    if not math.isfinite(px) or px <= 0:
        raise MarketDataFetchError(f'{symbol} 收盘价无效')
    if not math.isfinite(yesterday) or yesterday <= 0:
        yesterday = px
    target = math.floor(budget * weight / px)
    if cfg.actual_shares is None:
        base = math.floor(budget * prev / yesterday)
    else:
        base = cfg.actual_shares.get(symbol, 0)
        prev = base * px / budget
    delta = target - base
    amount, change = abs(delta)*px, abs(weight-prev)
    e = cfg.execution
    partial = delta != 0 and target > 0 and base > 0
    # Only the theoretical baseline may ignore a rounding change at constant weight.
    price_only_drift = cfg.actual_shares is None and partial and change < 1e-12
    noise = price_only_drift or (partial and amount < e.min_trade_usd
                                 and change < e.min_weight_change_pct)
    low = high = None
    if noise or not delta:
        action = 'HOLD'
        note = '微小漂移忽略' if noise else ('维持当前仓位' if target else '空仓观望')
        hint = note
    else:
        a, b = e.limit_offset_low_pct, e.limit_offset_high_pct
        if delta > 0:
            action, note, quote = 'BUY', '新建仓位' if not base else '加仓调整', '卖一 Ask+'
            low, high = px*(1+a), px*(1+b)
        else:
            action, note, quote = 'SELL', '全部清仓' if not target else '减仓调整', '买一 Bid−'
            low, high = px*(1-b), px*(1-a)
        hint = f'Limit Day {quote}{a:.2%}–{b:.2%}（昨收示例 ${low:.2f}–${high:.2f}）'
    return OrderInstruction(symbol, action, delta, base, target, px, prev, weight, change, amount,
                            budget*weight, noise, note, low, high, hint, strategy_ticker=strategy_ticker)


def _resolve_execution_closes(
    bundle: MarketDataBundle,
    strategy_symbol: str,
    exec_symbol: str,
    tail_idx: pd.DatetimeIndex,
    overrides: dict[str, tuple[float, float]] | None,
) -> tuple[float, float]:
    if overrides and exec_symbol in overrides:
        return overrides[exec_symbol]
    if exec_symbol == strategy_symbol:
        px = bundle.sgov_raw_close if strategy_symbol == 'SGOV' else bundle.raw_close[strategy_symbol]
        y, t = px.loc[tail_idx].tolist()
        return float(y), float(t)
    exec_map = getattr(bundle, 'execution_raw_close', None) or {}
    if exec_symbol in exec_map:
        series = exec_map[exec_symbol].reindex(tail_idx)
        t_val = float(series.iloc[-1]) if pd.notna(series.iloc[-1]) else float('nan')
        y_val = float(series.iloc[-2]) if len(series) >= 2 and pd.notna(series.iloc[-2]) else t_val
        return y_val, t_val
    if exec_symbol in bundle.raw_close.columns:
        y, t = bundle.raw_close[exec_symbol].loc[tail_idx].tolist()
        return float(y), float(t)
    raise MarketDataFetchError(f'缺少映射执行标的 {exec_symbol}（原 {strategy_symbol}）的收盘价')


def build_portfolio_plan(bundle: MarketDataBundle, ibs_res: IbsStrategyResult,
                         dd_res: DrawdownStrategyResult, config: AppConfig,
                         execution_close_overrides: dict[str, tuple[float, float]] | None = None) -> PortfolioPlan:
    p = config.portfolio
    budget = p.capital_usd * (1-p.cash_buffer)
    w = combine_strategy_weights(ibs_res.weights, dd_res.weights, p.ibs_sleeve_weight,
                                 p.drawdown_sleeve_weight).tail(2).copy()
    if (len(w) != 2 or not w.index.equals(bundle.dates[-2:]) or not np.isfinite(w).all().all()
            or (w < 0).any().any() or (w.sum(axis=1) > 1 + 1e-9).any()):
        raise MarketDataFetchError('权重或日期异常')
    enabled = config.cash_management.enable_sgov
    if enabled:
        if bundle.sgov_raw_close is None:
            raise MarketDataFetchError('缺少 SGOV 收盘价')
        w['SGOV'] = (1-w.sum(axis=1)).clip(lower=0.)
    targets = {}
    for symbol in w:
        exec_symbol = config.execution_ticker(symbol)
        y_close, t_close = _resolve_execution_closes(
            bundle, symbol, exec_symbol, w.index, execution_close_overrides
        )
        mapped_from = symbol if exec_symbol != symbol else None
        targets[exec_symbol] = _order(
            exec_symbol, *w[symbol].tolist(), y_close, t_close, budget, config, strategy_ticker=mapped_from
        )
    orders = [o for o in targets.values() if o.target_shares or o.baseline_shares]
    orders.sort(key=lambda o: (('SELL','BUY','HOLD').index(o.action), o.ticker))
    actions = {o.action for o in orders} - {'HOLD'}
    allocated = sum(o.target_shares*o.raw_close for o in orders)
    cash = p.capital_usd - allocated
    sgov_key = config.execution_ticker('SGOV')
    return PortfolioPlan(w.index[-1].date(), w.index[-2].date(), p.capital_usd, p.cash_buffer, budget,
                         enabled, 'actual_shares' if config.actual_shares is not None else 'prev_theoretical',
                         orders, bool(actions), len(actions)==2, allocated, 100*allocated/p.capital_usd,
                         cash, 100*cash/p.capital_usd, targets.get(sgov_key), targets)
