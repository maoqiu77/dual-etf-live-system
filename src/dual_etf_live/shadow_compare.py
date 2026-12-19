"""On-demand, close-only comparisons. No brokerage, order or persistence layer."""
import math

import numpy as np
import pandas as pd

from .portfolio import combine_strategy_weights, _resolve_execution_closes
from .strategy_drawdown import run_drawdown_strategy
from .strategy_ibs import run_ibs_strategy

SHADOW_RANGES = {'1m': (21, '近 1 月'), '3m': (63, '近 3 月'),
                 '6m': (126, '近半年'), '1y': (252, '近 1 年')}
P1_IDLE_FRAC = .50
P1_QQQ_VOL_TARGET = .20
P1_VOL_DEADBAND = .10
P1_QQQ_DD_CUT = -.10
P1_QQQ_EXIT_DAYS = 5
P1_QQQ_FAST_RECOVER = -.05
EQUITY = ['SPY', 'QQQ']


def compute_qqq_stress(qqq_close):
    q = qqq_close
    dd = q / q.rolling(252, min_periods=60).max() - 1
    short, long = q.rolling(50).mean(), q.rolling(200).mean()
    enter = (dd <= P1_QQQ_DD_CUT) & (q < short) & long.notna()
    calm = (q > short) & (q > long)
    leave = calm & ((dd > P1_QQQ_FAST_RECOVER) |
                    (calm.rolling(P1_QQQ_EXIT_DAYS).sum() == P1_QQQ_EXIT_DAYS))
    events = np.where(enter, 1., np.where(leave, 0., np.nan))
    return pd.Series(events, index=q.index).ffill().fillna(0).astype(bool)


def compute_qqq_vol_scale(qqq_close, in_dd):
    rv = qqq_close.pct_change(fill_method=None).rolling(20).std() * np.sqrt(252)
    raw = (P1_QQQ_VOL_TARGET / rv).clip(0, 1).fillna(1)
    current = raw.iloc[0]
    scales = []
    for x, reset in zip(raw, in_dd.ne(in_dd.shift()), strict=True):
        if reset or abs(x - current) >= P1_VOL_DEADBAND or x in (0, 1):
            current = x
        scales.append(current)
    return rv, pd.Series(scales, index=raw.index)


def compute_shadow_weights(bundle, ibs_res, dd_res, config):
    p = config.portfolio
    base = combine_strategy_weights(ibs_res.weights, dd_res.weights,
                                    p.ibs_sleeve_weight, p.drawdown_sleeve_weight)
    in_dd = dd_res.regime.in_drawdown_regime
    q = bundle.adj_close.QQQ
    _, scale = compute_qqq_vol_scale(q, in_dd)
    idle = (1 - base.sum(axis=1)).clip(lower=0)
    p1 = base.copy()
    p1['QQQ'] += idle * P1_IDLE_FRAC * scale * (~in_dd & ~compute_qqq_stress(q))
    tilt = combine_strategy_weights(ibs_res.weights, dd_res.weights, .25, .75)
    tilt.loc[in_dd] = base.loc[in_dd]
    weights = dict(b0=base, p1=p1, tilt=tilt)
    for w in weights.values():
        if (not w.index.equals(bundle.dates) or not np.isfinite(w.to_numpy()).all()
                or (w < 0).any().any() or (w.sum(axis=1) > 1 + 1e-12).any()):
            raise ValueError('影子权重或日期异常')
    return weights


def _targets(bundle, config, weights, reference):
    p = config.portfolio
    latest = pd.DataFrame({k: w.iloc[-1] for k, w in weights.items()})
    if config.cash_management.enable_sgov:
        latest.loc['SGOV'] = (1 - latest.sum()).clip(lower=0)
    cash = dict.fromkeys(weights, p.capital_usd)
    ref_cash = dict.fromkeys(weights, reference)
    rows = []
    for symbol, row in latest.iterrows():
        if symbol not in (*EQUITY, 'SGOV') and not row.any():
            continue
        ticker = config.execution_ticker(symbol)
        _, px = _resolve_execution_closes(bundle, symbol, ticker, bundle.dates[-2:], None)
        if not math.isfinite(px) or px <= 0:
            raise ValueError('执行标的价格异常')
        targets = {}
        for key, weight in row.items():
            shares = math.floor(p.capital_usd * (1 - p.cash_buffer) * weight / px)
            ref = math.floor(reference * (1 - p.cash_buffer) * weight / px)
            cash[key] -= shares * px
            ref_cash[key] -= ref * px
            targets[key] = dict(weight_pct=100 * weight, shares=shares, ref_shares=ref)
        rows.append(dict(symbol=symbol, ticker=ticker, close=px, **targets,
                         p1_delta_pp=float(100 * (row.p1 - row.b0)),
                         p1_delta_shares=targets['p1']['shares'] - targets['b0']['shares']))
    return rows, cash, ref_cash


def _performance(bundle, weights, n, sgov):
    # Each return belongs to the allocation known at the previous close.
    if len(bundle.dates) <= n:
        raise ValueError('对照历史不足')
    dates = bundle.dates[-n:]
    returns = bundle.adj_close.pct_change(fill_method=None)
    curves = pd.DataFrame(index=dates)
    summary = {}
    for key, w in weights.items():
        held = w.shift().loc[dates]
        daily = (held * returns.loc[dates, w.columns]).sum(axis=1, skipna=False)
        if sgov:
            daily += (1 - held.sum(axis=1)).clip(lower=0) * bundle.rf_daily.loc[dates]
        nav = (1 + daily).cumprod()
        if not np.isfinite(nav).all():
            raise ValueError('对照收益异常')
        curves[key + '_pct'] = 100 * (nav - 1)
        drawdown = nav / nav.cummax().clip(lower=1) - 1
        summary[key] = dict(period_return_pct=float(100 * (nav.iloc[-1] - 1)),
                            max_drawdown_pct=float(100 * drawdown.min()),
                            avg_equity_pct=float(100 * held[EQUITY].sum(axis=1).mean()))
    for item in summary.values():
        item['excess_vs_b0_pct'] = item['period_return_pct'] - summary['b0']['period_return_pct']
    curves['date'] = dates.strftime('%Y-%m-%d')
    active = weights['p1'].QQQ > weights['b0'].QQQ
    return dict(series=curves.to_dict('records'), summary=summary, trading_days=n,
                start_date=bundle.dates[-n-1].date().isoformat(), theoretical_close_no_cost=True,
                p1_active_days=int(active.iloc[-n-1:-1].sum()))


def build_shadow_comparison_payload(bundle, config, *, range_key='3m', ref_capital_usd=10000.):
    n, label = SHADOW_RANGES[range_key]
    dd = run_drawdown_strategy(bundle)
    weights = compute_shadow_weights(bundle, run_ibs_strategy(bundle), dd, config)
    rows, cash, ref_cash = _targets(bundle, config, weights, ref_capital_usd)
    qrow = next(row for row in rows if row['symbol'] == 'QQQ')
    r = dd.regime.iloc[-1]
    q = bundle.adj_close.QQQ
    stress = bool(compute_qqq_stress(q).iloc[-1])
    rv, scale = compute_qqq_vol_scale(q, dd.regime.in_drawdown_regime)
    base = weights['b0'].iloc[-1]
    idle = max(0., 1 - float(base.sum()))
    status = ('全局防御，暂停增强' if r.in_drawdown_regime else 'QQQ 独立防御，暂停增强' if stress
              else '基准已满仓' if idle == 0 else '增强生效')
    labels = {'NORMAL_BULL': '正常牛市', 'DRAWDOWN_ACUTE': '急跌防御', 'DRAWDOWN_REPAIR': '回撤修复'}
    sgov = config.cash_management.enable_sgov
    return dict(signal_date=bundle.dates[-1].date().isoformat(), range=range_key, range_label=label,
                regime_code=dd.diagnostics.code, regime_label=labels[dd.diagnostics.code],
                stress_score=int(r.stress_score), spy_dd252_pct=float(100 * r.spy_dd252),
                qqq_dd252_pct=float(100 * r.qqq_dd252), qqq_stress=stress, status=status,
                qqq_rv20_pct=float(100 * rv.iloc[-1]), qqq_scale_pct=float(100 * scale.iloc[-1]),
                idle_pct=100 * idle, p1_added_qqq_pp=qrow['p1_delta_pp'],
                tilt_equity_delta_pp=float(100 * (weights['tilt'].iloc[-1] - base)[EQUITY].sum()),
                p1_qqq_buyable_at_capital=qrow['p1_delta_pp'] > 0 and qrow['p1_delta_shares'] > 0,
                capital_usd=config.portfolio.capital_usd, ref_capital_usd=ref_capital_usd,
                cash_buffer_pct=100 * config.portfolio.cash_buffer, enable_sgov=sgov,
                targets=rows, cash_usd=cash, ref_cash_usd=ref_cash,
                **_performance(bundle, weights, n, sgov))
