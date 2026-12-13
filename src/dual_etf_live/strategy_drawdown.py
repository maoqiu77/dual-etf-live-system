"""100% causal real-time market regime detector (strictly prefix-invariant)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from datetime import date
from .market_data import ALL_SECTOR_ETFS, BROAD_EQUITY_ETFS, LIVE_TRADABLE_ETFS, MarketDataBundle
from .calendar_utils import nth_nyse_trading_day_after, next_nyse_session_after

# Preserve reference summation layout, including the always-zero IEF column.
# No IEF quote is required; this padding avoids changing floating-point reduction order.
TRADABLE_TICKERS = list(BROAD_EQUITY_ETFS + ALL_SECTOR_ETFS + ('SHY', 'IEF', 'TLT', 'GLD'))

REGIME_NORMAL = 0
REGIME_DRAWDOWN_ACUTE = 1
REGIME_DRAWDOWN_REPAIR = 2


@dataclass(frozen=True)
class RegimeParams:
    """Compact causal parameters (<=3) for drawdown/low-level divergence regime detection."""

    dd_enter: float = -0.07  # SPY 52-week drawdown threshold to enter regime
    min_stress_enter: int = 3  # Minimum out of 5 causal stress signals to enter
    exit_confirm_days: int = 5  # Consecutive calm/reclaimed days required to exit


def compute_rsi(close: pd.Series, period: int = 2) -> pd.Series:
    """Wilder-style causal RSI (strictly prefix-invariant)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # When avg_loss == 0 and avg_gain > 0 -> RSI = 100; both 0 -> 50
    rsi = rsi.where(avg_loss > 0.0, np.where(avg_gain > 0.0, 100.0, 50.0))
    rsi[close.isna() | avg_gain.isna()] = np.nan
    return rsi


def compute_regime_ibs(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """Internal Bar Strength: (Close - Low) / (High - Low), invariant to total-return scaling."""
    rng = (high - low).replace(0.0, np.nan)
    return ((close - low) / rng).clip(0.0, 1.0)


def compute_regime_table(
    data: MarketDataBundle,
    params: RegimeParams | None = None,
) -> pd.DataFrame:
    """Compute strictly causal daily regime indicators and state machine.

    Every value at date t uses ONLY information observable at or before close of day t.
    """
    p = params or RegimeParams()
    idx = data.dates
    spy = data.adj_close["SPY"]
    qqq = data.adj_close["QQQ"]
    vix = data.vix
    vix3m = data.vix3m

    df = pd.DataFrame(index=idx)
    df["spy_close"] = spy
    df["qqq_close"] = qqq
    df["spy_ret1"] = spy.pct_change()
    df["spy_ret20"] = spy.pct_change(20)
    df["spy_ret63"] = spy.pct_change(63)
    df["spy_ret126"] = spy.pct_change(126)

    df["spy_sma20"] = spy.rolling(20, min_periods=20).mean()
    df["spy_sma50"] = spy.rolling(50, min_periods=50).mean()
    df["spy_sma200"] = spy.rolling(200, min_periods=200).mean()
    df["qqq_sma50"] = qqq.rolling(50, min_periods=50).mean()
    df["qqq_sma200"] = qqq.rolling(200, min_periods=200).mean()

    df["spy_high252"] = spy.rolling(252, min_periods=60).max()
    df["spy_dd252"] = spy / df["spy_high252"] - 1.0
    df["qqq_high252"] = qqq.rolling(252, min_periods=60).max()
    df["qqq_dd252"] = qqq / df["qqq_high252"] - 1.0

    # Realized annualized volatility (20d)
    df["spy_rv20"] = df["spy_ret1"].rolling(20, min_periods=20).std() * np.sqrt(252.0)

    # Volatility & VIX term structure
    df["vix"] = vix
    df["vix_sma10"] = vix.rolling(10, min_periods=10).mean()
    df["vix_sma20"] = vix.rolling(20, min_periods=20).mean()
    df["vix_sma60"] = vix.rolling(60, min_periods=60).mean()
    df["vix_ratio_60"] = vix / df["vix_sma60"]
    df["vix3m"] = vix3m
    df["vix_term_ratio"] = vix / vix3m.replace(0.0, np.nan)
    df["vix_inverted"] = (df["vix_term_ratio"] > 1.0).fillna(False)

    # Survivorship-free 9-sector breadth (all live since Dec 1998)
    sectors = [s for s in ALL_SECTOR_ETFS if s in data.adj_close.columns]
    sec_px = data.adj_close[sectors]
    sec_valid20 = sec_px.rolling(20, min_periods=20).mean()
    sec_valid50 = sec_px.rolling(50, min_periods=50).mean()
    sec_valid200 = sec_px.rolling(200, min_periods=200).mean()

    df["breadth_20"] = (sec_px > sec_valid20).sum(axis=1) / sec_valid20.notna().sum(axis=1).replace(0, np.nan)
    df["breadth_50"] = (sec_px > sec_valid50).sum(axis=1) / sec_valid50.notna().sum(axis=1).replace(0, np.nan)
    df["breadth_200"] = (sec_px > sec_valid200).sum(axis=1) / sec_valid200.notna().sum(axis=1).replace(0, np.nan)

    # Zweig-style ETF Breadth Thrust proxy over available broad + sector equity ETFs
    eq_cols = [c for c in (list(BROAD_EQUITY_ETFS) + sectors) if c in data.adj_close.columns]
    eq_rets = data.adj_close[eq_cols].pct_change()
    adv_frac = (eq_rets > 0).sum(axis=1) / eq_rets.notna().sum(axis=1).replace(0, np.nan)
    df["zbt_ema10"] = adv_frac.ewm(span=10, adjust=False).mean()
    # Causal thrust flag: was deeply washed out in past 12 trading days & surged strongly
    was_washed_zbt = (df["zbt_ema10"].rolling(12, min_periods=1).min() < 0.40)
    was_washed_b20 = (df["breadth_20"].rolling(15, min_periods=1).min() <= 0.15)
    df["breadth_thrust"] = (
        (was_washed_zbt & (df["zbt_ema10"] >= 0.615))
        | (was_washed_b20 & (df["breadth_20"] >= 0.75) & (df["spy_ret20"] > 0.0))
    ).fillna(False)

    # Short-term oscillators for SPY & QQQ
    df["spy_rsi2"] = compute_rsi(spy, 2)
    df["qqq_rsi2"] = compute_rsi(qqq, 2)
    df["spy_ibs"] = compute_regime_ibs(data.adj_high["SPY"], data.adj_low["SPY"], spy)
    df["qqq_ibs"] = compute_regime_ibs(data.adj_high["QQQ"], data.adj_low["QQQ"], qqq)

    # 5 causal stress components (0/1 each)
    c1_dd = (df["spy_dd252"] <= p.dd_enter).fillna(False)
    c2_below200 = (spy < df["spy_sma200"]).fillna(False)
    c3_multimonth = (
        (spy < df["spy_sma50"]) & ((df["spy_ret63"] < 0.0) | (df["spy_ret126"] < 0.0))
    ).fillna(False)
    c4_vol = ((vix >= 20.0) | (df["vix_ratio_60"] >= 1.15)).fillna(False)
    c5_breadth = ((df["breadth_50"] <= 0.45) | (df["breadth_200"] <= 0.55)).fillna(False)

    df["c1_dd"] = c1_dd
    df["c2_below200"] = c2_below200
    df["c3_multimonth"] = c3_multimonth
    df["c4_vol"] = c4_vol
    df["c5_breadth"] = c5_breadth
    df["stress_score"] = (
        c1_dd.astype(int)
        + c2_below200.astype(int)
        + c3_multimonth.astype(int)
        + c4_vol.astype(int)
        + c5_breadth.astype(int)
    )

    # Causal state machine with hysteresis (strictly forward recursion -> prefix invariant)
    n = len(df)
    in_dd = np.zeros(n, dtype=bool)
    regime_state = np.zeros(n, dtype=int)

    c1_arr = c1_dd.to_numpy()
    c2_arr = c2_below200.to_numpy()
    sustained_down_arr = (
        (spy < df["spy_sma50"]) & (df["spy_ret63"] < 0.0) & (df["spy_ret126"] < 0.0)
    ).fillna(False).to_numpy()
    score_arr = df["stress_score"].to_numpy()
    above200_arr = (spy > df["spy_sma200"]).fillna(False).to_numpy()
    above50_arr = (spy > df["spy_sma50"]).fillna(False).to_numpy()
    above20_arr = (spy > df["spy_sma20"]).fillna(False).to_numpy()
    dd_arr = df["spy_dd252"].fillna(0.0).to_numpy()
    b20_arr = df["breadth_20"].fillna(0.5).to_numpy()
    vix_below20_arr = (vix < df["vix_sma20"]).fillna(False).to_numpy()
    ret20_pos_arr = (df["spy_ret20"] > 0.0).fillna(False).to_numpy()
    valid_warmup = df["spy_sma200"].notna().to_numpy()

    streak = np.zeros(n, dtype=int)
    active = False
    calm_streak = 0
    for i in range(n):
        if not valid_warmup[i]:
            in_dd[i] = False
            regime_state[i] = REGIME_NORMAL
            continue

        if not active:
            # Require genuine structural damage (below 200MA OR sustained 3m+6m downtrend below 50MA)
            if c1_arr[i] and (c2_arr[i] or sustained_down_arr[i]) and score_arr[i] >= p.min_stress_enter:
                active = True
                calm_streak = 0
        else:
            # Exit when structural trend is restored and stress clears
            calm_day = (above200_arr[i] and above50_arr[i] and score_arr[i] <= 1)
            fast_recover = (above200_arr[i] and above50_arr[i] and dd_arr[i] > -0.03)
            if calm_day:
                calm_streak += 1
            else:
                calm_streak = 0
            if calm_streak >= p.exit_confirm_days or fast_recover:
                active = False
                calm_streak = 0

        streak[i] = calm_streak
        in_dd[i] = active
        if not active:
            regime_state[i] = REGIME_NORMAL
        else:
            is_repair = above20_arr[i] and b20_arr[i] >= 0.65 and (vix_below20_arr[i] or ret20_pos_arr[i])
            regime_state[i] = REGIME_DRAWDOWN_REPAIR if is_repair else REGIME_DRAWDOWN_ACUTE

    df["calm_streak"] = streak
    df["in_drawdown_regime"] = in_dd
    df["regime_state"] = regime_state
    return df


def _empty_weights(data: MarketDataBundle) -> pd.DataFrame:
    return pd.DataFrame(0.0, index=data.dates, columns=TRADABLE_TICKERS, dtype=float)


def _cap_gross_exposure(w_df: pd.DataFrame, max_gross: float = 1.0) -> pd.DataFrame:
    gross = w_df.abs().sum(axis=1)
    scale = np.where(gross > max_gross, max_gross / gross, 1.0)
    return w_df.mul(scale, axis=0)


def wrap_full_cycle(
    regime_weights: pd.DataFrame,
    regime: pd.DataFrame,
    normal_ticker: str = "SPY",
    normal_weight: float = 1.0,
) -> pd.DataFrame:
    """Combine Normal-regime core holding with Drawdown-regime strategy weights."""
    out = regime_weights.copy()
    in_dd = regime["in_drawdown_regime"].reindex(out.index).fillna(False).to_numpy()
    out.loc[~in_dd, :] = 0.0
    out.loc[~in_dd, normal_ticker] = normal_weight
    return out


def strat_f1_disciplined_bounce(
    data: MarketDataBundle,
    regime: pd.DataFrame,
    rsi_entry: float = 10.0,
    max_hold: int = 4,
    target_vol: float = 0.12,
    vix_stretch: float = 1.05,
    *, counters: dict | None = None,
) -> pd.DataFrame:
    """Family 1B: Bear-market oversold snapback with VIX stretch + strict time stop + vol sizing.

    Core parameters (<=3 active tuned; vix_stretch=1.05 fixed from Connors textbook):
      rsi_entry=10.0, max_hold=4, target_vol=0.12.
    Entry: in_drawdown_regime AND RSI(2) <= rsi_entry AND IBS <= 0.25 AND VIX >= 1.05 * SMA10(VIX).
    Size: clip(target_vol / rv20, 0.20, 0.80) locked at entry.
    Exit: Close > SMA(5) OR hold_days >= max_hold OR exits drawdown regime.
    """
    w = _empty_weights(data)
    spy = data.adj_close["SPY"]
    sma5 = spy.rolling(5, min_periods=5).mean().to_numpy()
    spy_a = spy.to_numpy()
    rsi2 = regime["spy_rsi2"].to_numpy()
    ibs = regime["spy_ibs"].to_numpy()
    rv20 = regime["spy_rv20"].to_numpy()
    vix = regime["vix"].to_numpy()
    vsma10 = regime["vix_sma10"].to_numpy()
    in_dd = regime["in_drawdown_regime"].to_numpy()

    pos = np.zeros(len(data.dates), dtype=float)
    hold_days = 0
    cur_size = 0.0

    for i in range(len(data.dates)):
        if not np.isfinite(spy_a[i]) or not np.isfinite(sma5[i]) or not np.isfinite(rsi2[i]):
            hold_days = 0
            cur_size = 0.0
            continue

        if cur_size > 0.0:
            hold_days += 1
            if spy_a[i] > sma5[i] or hold_days >= max_hold or not in_dd[i]:
                cur_size = 0.0
                hold_days = 0
        else:
            vix_ok = (vix_stretch <= 0.0) or (np.isfinite(vsma10[i]) and vix[i] >= vix_stretch * vsma10[i])
            if in_dd[i] and rsi2[i] <= rsi_entry and np.isfinite(ibs[i]) and ibs[i] <= 0.25 and vix_ok:
                vol = rv20[i] if (np.isfinite(rv20[i]) and rv20[i] > 0.05) else 0.25
                cur_size = float(np.clip(target_vol / vol, 0.20, 0.80))
                hold_days = 0

        pos[i] = cur_size

    if counters is not None:
        counters["hold_days"] = hold_days
    w["SPY"] = pos
    return w


def strat_f3_pure_haven_defensive(
    data: MarketDataBundle,
    regime: pd.DataFrame,
    trend_ma: int = 126,
    rebal_days: int = 10,
    alloc_budget: float = 0.60,
    *, counters: dict | None = None,
) -> pd.DataFrame:
    """Family 3C: Post-2022 BAA-inspired Trend-Filtered Pure Non-Equity Safe-Haven Sleeve.

    Core parameters (<=3): trend_ma=126, rebal_days=10, alloc_budget=0.60.
    Pool (strictly live non-equity safe havens): SHY, GLD, TLT + T-Bill Cash fallback.
    Qualification: Close > SMA(trend_ma) AND ret_63 > cash_ret_63.
    Automatically excludes falling bonds (e.g., 2022 TLT crash) and parks idle capital in T-bills.
    """
    candidates = ["SHY", "GLD", "TLT"]
    px = data.adj_close[candidates]
    rets63 = px.pct_change(63).to_numpy()
    sma = px.rolling(trend_ma, min_periods=trend_ma).mean().to_numpy()
    rv20 = (px.pct_change().rolling(20, min_periods=20).std() * np.sqrt(252.0)).to_numpy()

    cash_cum = (1.0 + data.rf_daily).cumprod()
    cr63 = (cash_cum / cash_cum.shift(63) - 1.0).to_numpy()

    px_np = px.to_numpy()
    in_dd = regime["in_drawdown_regime"].to_numpy()
    n = len(data.dates)
    c_idx = [TRADABLE_TICKERS.index(c) for c in candidates]
    out_arr = np.zeros((n, len(TRADABLE_TICKERS)), dtype=float)

    cur_alloc = np.zeros(len(candidates), dtype=float)
    days_since_rebal = rebal_days

    for i in range(n):
        if not in_dd[i]:
            cur_alloc[:] = 0.0
            days_since_rebal = rebal_days
            continue

        if days_since_rebal >= rebal_days:
            days_since_rebal = 0
            cur_alloc[:] = 0.0
            cr = cr63[i] if np.isfinite(cr63[i]) else 0.0
            scored: list[tuple[float, int, float]] = []
            for j in range(len(candidates)):
                if (
                    np.isfinite(px_np[i, j])
                    and np.isfinite(rets63[i, j])
                    and np.isfinite(sma[i, j])
                    and np.isfinite(rv20[i, j])
                    and rv20[i, j] > 1e-4
                ):
                    if rets63[i, j] > cr and px_np[i, j] > sma[i, j]:
                        score = (rets63[i, j] - cr) / max(rv20[i, j], 0.05)
                        scored.append((score, j, rv20[i, j]))

            if scored:
                scored.sort(key=lambda x: x[0], reverse=True)
                chosen = scored[:2]
                slot_cap = alloc_budget / 2.0
                for _, j, vol in chosen:
                    # Vol-budgeted defensive carry (target 8% portfolio vol * budget)
                    cur_alloc[j] = float(np.clip((0.08 * alloc_budget) / max(vol, 0.05), 0.0, slot_cap))
        else:
            days_since_rebal += 1

        for j, ci in enumerate(c_idx):
            out_arr[i, ci] = cur_alloc[j]

    if counters is not None:
        counters["rebal"] = days_since_rebal
    return pd.DataFrame(out_arr, index=data.dates, columns=TRADABLE_TICKERS)


@dataclass(frozen=True)
class HavenCandidateDiag:
    eligible: bool
    ret63: float
    excess: float
    rv20: float
    weight: float


@dataclass(frozen=True)
class BounceEngineDiag:
    rsi2: float
    ibs: float
    stretch: float
    above_sma5: bool
    weight: float
    hold_days: int
    force_exit_signal_date: date | None
    force_exit_exec_date: date | None


@dataclass(frozen=True)
class RegimeDiag:
    code: str
    stress_score: int
    calm_streak: int
    factors: tuple[bool, ...]
    dd252: float
    vix: float
    breadth50: float
    breadth200: float
    candidates: dict[str, HavenCandidateDiag]
    days_until_next_rebal: int | None
    next_rebal_date: date | None
    bounce: BounceEngineDiag


@dataclass
class DrawdownStrategyResult:
    weights: pd.DataFrame
    regime: pd.DataFrame
    haven: pd.DataFrame
    bounce: pd.DataFrame
    diagnostics: RegimeDiag


def run_drawdown_strategy(data: MarketDataBundle) -> DrawdownStrategyResult:
    reg = compute_regime_table(data)
    counters = {}
    haven = strat_f3_pure_haven_defensive(data, reg, counters=counters)
    bounce = strat_f1_disciplined_bounce(data, reg, counters=counters)
    full = wrap_full_cycle(_cap_gross_exposure(haven + bounce), reg)
    weights = full.loc[:, list(LIVE_TRADABLE_ETFS)]
    r, day = reg.iloc[-1], data.dates[-1].date()
    # Frozen reference tests the counter BEFORE incrementing on non-rebalance bars.
    left = 11 - counters['rebal'] if r.in_drawdown_regime else None
    rebalance = nth_nyse_trading_day_after(day, left) if left else None
    held = counters['hold_days']
    stop = nth_nyse_trading_day_after(day, 4-held) if bounce.SPY.iloc[-1] > 0 else None
    b = BounceEngineDiag(r.spy_rsi2, r.spy_ibs, r.vix/r.vix_sma10,
                         bool(r.spy_close > data.adj_close.SPY.rolling(5).mean().iloc[-1]),
                         weights.SPY.iloc[-1] if r.in_drawdown_regime else 0., held,
                         stop, next_nyse_session_after(stop) if stop else None)
    cash = (1. + data.rf_daily).cumprod().pct_change(63).iloc[-1]
    candidates = {}
    for symbol in ('SHY','GLD','TLT'):
        px = data.adj_close[symbol]
        ret = px.pct_change(63).iloc[-1]
        vol = px.pct_change().rolling(20).std().iloc[-1] * np.sqrt(252.)
        valid = px.iloc[-1] > px.rolling(126).mean().iloc[-1] and ret > cash and vol > 1e-4
        candidates[symbol] = HavenCandidateDiag(bool(valid), ret, ret-cash, vol, weights[symbol].iloc[-1])
    code = ('NORMAL_BULL','DRAWDOWN_ACUTE','DRAWDOWN_REPAIR')[int(r.regime_state)]
    factors = tuple(bool(r[k]) for k in ('c1_dd','c2_below200','c3_multimonth','c4_vol','c5_breadth'))
    diag = RegimeDiag(code, int(r.stress_score), int(r.calm_streak), factors, r.spy_dd252,
                      r.vix, r.breadth_50, r.breadth_200, candidates, left, rebalance, b)
    return DrawdownStrategyResult(weights, reg, haven, bounce, diag)
