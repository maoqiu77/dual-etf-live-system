"""Offline checks; no live account or network."""
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

from dual_etf_live import shadow_compare as sc
from dual_etf_live.config import AppConfig, PortfolioConfig, ExecutionConfig, CashManagementConfig
from dual_etf_live.market_data import build_market_data_bundle
from . import bundle, frames

CFG = AppConfig(PortfolioConfig(1200))


def weights(data, config=CFG):
    return sc.compute_shadow_weights(data, sc.run_ibs_strategy(data), sc.run_drawdown_strategy(data), config)


def test_stress_and_recovery():
    q = pd.Series([100.] * 200 + [89.] * 150 + [94.] * 5 + [88., 101.])
    stress = sc.compute_qqq_stress(q)
    assert not stress.iloc[:200].any() and stress.iloc[200:354].all()
    assert stress.iloc[354:].tolist() == [False, True, False]
    pd.testing.assert_series_equal(stress[:320], sc.compute_qqq_stress(q[:320]))


def test_volatility_band_and_regime_reset():
    q = pd.Series(100 * np.cumprod(1 + np.tile([.03, -.03], 40)))
    q.iloc[-1] *= .99
    defense = pd.Series(False, index=q.index)
    rv, scale = sc.compute_qqq_vol_scale(q, defense)
    assert 0 < scale.iloc[-1] == scale.iloc[-2] < 1
    assert 0 < abs(.2 / rv.iloc[-1] - scale.iloc[-1]) < .1
    defense.iloc[-1] = True
    assert sc.compute_qqq_vol_scale(q, defense)[1].iloc[-1] == pytest.approx(.2 / rv.iloc[-1])


def test_bull_defense_and_prefix():
    bull, crash = weights(bundle()), weights(bundle(True))
    assert bull['p1'].QQQ.iloc[-1] == .25 and bull['tilt'].SPY.iloc[-1] == .75
    for key, w in crash.items():
        pd.testing.assert_frame_equal(w.iloc[:-1], bull[key].iloc[:-1])
        pd.testing.assert_series_equal(w.iloc[-1], crash['b0'].iloc[-1])
        assert (w >= 0).all().all() and w.sum(axis=1).max() <= 1
    custom = weights(bundle(), AppConfig(PortfolioConfig(1200, .015, .6, .4)))
    assert custom['b0'].SPY.iloc[-1] == .4 and custom['p1'].QQQ.iloc[-1] == .3


@pytest.mark.parametrize('price,extra', [(310., 0), (250., 1)])
def test_real_mapping_and_sgov(price, extra):
    data = frames()
    data['SGOV'] = data['SHY'].copy()
    data['QQQM'] = data['QQQ'].tail(2).assign(raw_close=price)
    b = build_market_data_bundle(data, include_sgov=True, extra_execution_tickers=('QQQM',))
    cfg = AppConfig(CFG.portfolio, ExecutionConfig(symbol_map={'QQQ': 'QQQM'}), CashManagementConfig(True))
    d = sc.build_shadow_comparison_payload(b, cfg)
    json.dumps(d, allow_nan=False)
    q = next(r for r in d['targets'] if r['ticker'] == 'QQQM')
    assert q['close'] == price and q['p1_delta_shares'] == extra
    assert q['p1']['ref_shares'] > q['b0']['ref_shares']
    assert d['p1_qqq_buyable_at_capital'] is bool(extra)
    assert d['p1_active_days'] == 63
    for key in ('b0', 'p1', 'tilt'):
        assert sum(r[key]['weight_pct'] for r in d['targets']) == 100
        for cap, shares, cash in [(1200, 'shares', 'cash_usd'), (10000, 'ref_shares', 'ref_cash_usd')]:
            spent = sum(r[key][shares] * r['close'] for r in d['targets'])
            assert spent <= cap * .985 and d[cash][key] == pytest.approx(cap - spent)
    b.execution_raw_close['QQQM'] = pd.Series(np.nan, index=b.dates[-2:])
    with pytest.raises(ValueError, match='价格'):
        sc.build_shadow_comparison_payload(b, cfg)


def test_prior_close_and_initial_drawdown():
    b = bundle()
    w = weights(b)
    for frame in w.values():
        frame.loc[:, :] = 0.
        frame.loc[b.dates[-3], 'SPY'] = .5
    b.adj_close.loc[b.dates[-3:], 'SPY'] = [100., 80., 160.]
    for sgov in (False, True):
        d = sc._performance(b, w, 2, sgov)
        carry = .04 / 252 if sgov else 0
        first = .9 + .5 * carry
        assert d['summary']['b0']['max_drawdown_pct'] == pytest.approx(100 * (first - 1))
        assert d['series'][-1]['p1_pct'] == pytest.approx(100 * (first * (1 + carry) - 1))


def test_local_frozen_weights(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    src = root / 'dual-strategy-upgrade-research/src'
    if not src.exists() or not (root / 'drawdown-regime-research/data/sealed_holdout/SPY.parquet').exists():
        pytest.skip('本地冻结研究快照不可用')
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    monkeypatch.syspath_prepend(str(src))
    from upgrade_research.data import load
    from upgrade_research.idle_overlay import build_round3
    data = load(final=True)
    names = dict(b0='B0_Zero', p1='P1_Idle_QQQ_QG_f50', tilt='P3_Ctrl_Tilt_2575')
    expected, _, _ = build_round3(data, only=[names['p1'], names['tilt']])
    for key, w in weights(data).items():
        actual = w.loc['2024':'2026-12-11']
        ref = expected[names[key]].loc['2024':'2026-12-11', w.columns]
        assert len(actual) == 740 and actual.index.equals(ref.index)
        err = np.abs(actual.to_numpy() - ref.to_numpy()).max()
        print(f'{key}: 740 sessions max_abs_diff={err}')
        assert err < 1e-12
