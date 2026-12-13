"""Run the actual frozen implementations against their own authorized snapshots."""
from datetime import date
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from dual_etf_live.market_data import (NYSE, REQUIRED_ETFS, MACRO_INDICES, LIVE_TRADABLE_ETFS,
                                       build_market_data_bundle)
from dual_etf_live.strategy_ibs import run_ibs_strategy
from dual_etf_live.strategy_drawdown import run_drawdown_strategy
from dual_etf_live.portfolio import combine_strategy_weights
from . import frames

ROOT = Path(__file__).resolve().parents[2]
SWING = ROOT/'etf-swing-research'
DD = ROOT/'drawdown-regime-research'
START, END = '2024-01-01', '2026-12-11'
DAYS = NYSE.valid_days(START, END).tz_localize(None)
COLS = list(LIVE_TRADABLE_ETFS)


def bits(label, got, expected):
    a, b = got.loc[START:END], expected.loc[START:END]
    assert len(DAYS) == 740 and a.index.equals(DAYS) and b.index.equals(DAYS)
    assert a.columns.equals(b.columns)
    x, y = a.to_numpy(), b.to_numpy()
    assert x.dtype == y.dtype == np.float64
    assert np.isfinite(x).all() and np.isfinite(y).all()
    error = np.max(np.abs(x-y))
    unequal = np.count_nonzero(x.view('uint64') != y.view('uint64'))
    print(f'{label}: {x.shape} max_abs_diff={error:.17g} bit_mismatches={unequal}')
    assert error < 1e-12
    np.testing.assert_array_equal(x.view('uint64'), y.view('uint64'))


@pytest.fixture(scope='module')
def research():
    if not SWING.exists() and not DD.exists():
        pytest.skip('独立克隆无同级研究仓库，未做外部验收')
    assert (SWING/'src').is_dir() and (DD/'src').is_dir()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys,'dont_write_bytecode',True)
        for root in (SWING, DD):
            mp.syspath_prepend(str(root/'src'))
        from etf_swing_research import strategies as swing, engine
        from drawdown_regime_research import config, data, regime, strategies as ref
        assert Path(swing.__file__).resolve().is_relative_to(SWING/'src')
        assert Path(ref.__file__).resolve().is_relative_to(DD/'src')
        mp.setenv(config.UNSEAL_ENV_VAR, config.UNSEAL_CONFIRM_TOKEN)
        md = data.load_market_data(end_date=END, allow_holdout=True)
        reg = regime.compute_regime_table(md)
        w = ref.wrap_full_cycle(ref.strat_flagship_long_only(md, reg), reg)
        f = {s:pd.read_parquet(config.HOLDOUT_DIR / (s.replace('^','IDX_')+'.parquet')).loc[:END]
             for s in REQUIRED_ETFS + MACRO_INDICES}
        assert len(f)==19 and 'IEF' not in f
        bundle = build_market_data_bundle(f, require_freshness=False)
        dd = run_drawdown_strategy(bundle)
        # Each original ETF was fetched independently: preserve its own adjusted OHLC bits.
        etf = {s:pd.read_parquet(SWING/'data/holdout'/f'{s}.parquet').loc[:END] for s in ('SPY','QQQ')}
        inputs = SimpleNamespace(dates=etf['SPY'].index, **{
            k:pd.DataFrame({s:v[k] for s,v in etf.items()}) for k in ('adj_close','adj_low','adj_high')})
        ibs = run_ibs_strategy(inputs)
        targets = pd.DataFrame(0., index=inputs.dates, columns=COLS)
        signals = {}
        for s, bars in etf.items():
            signals[s] = swing.generate_signals(bars,'S1_ibs_classic')
            # Exposure includes residual cash after integer rounding. Its sign is the
            # reference close state; use the independent slot's fixed 50% target.
            result = engine.run_single_etf_backtest(bars,s,'S1_ibs_classic',bars.index[0].date(),
                date.fromisoformat(END),execution_mode='close_same_day',cost_tier='zero',
                allow_holdout=True,authorization_reason='User requested frozen historical signal parity verification')
            targets[s] = (result.exposure_series > 0.).astype(float)*.5
        yield SimpleNamespace(ibs=ibs, targets=targets, signals=signals, dd=dd, ref=ref, w=w,
                              reg=reg, md=md, data=bundle, frames=f)


def test_s1_ibs_bitwise(research):
    r = research
    for s in ('SPY','QQQ'):
        got, expected = r.ibs.signals[s], r.signals[s]
        bits(s+' IBS', got[['ibs']], expected[['ibs']])
        for k in ('entry_signal','exit_signal'):
            pd.testing.assert_series_equal(got.loc[START:END,k], expected.loc[START:END,k])
    bits('S1_IBS', r.ibs.weights, r.targets)


def test_flagship_lo_bitwise(research):
    r = research
    for field in ('regime_state','in_drawdown_regime','stress_score','c1_dd','c2_below200',
                  'c3_multimonth','c4_vol','c5_breadth'):
        pd.testing.assert_series_equal(r.dd.regime[field],r.reg[field])
    np.testing.assert_array_equal(r.data.rf_daily, r.md.rf_daily)
    assert r.reg.loc[START:END,'in_drawdown_regime'].any()
    bits('Haven',r.dd.haven,r.ref.strat_f3_pure_haven_defensive(r.md,r.reg))
    bits('Bounce',r.dd.bounce,r.ref.strat_f1_disciplined_bounce(r.md,r.reg))
    assert (r.w.drop(columns=COLS)==0.).all().all()
    bits('Flagship_LO', r.dd.weights,r.w[COLS])


def test_combined_bitwise(research):
    r = research
    # Production uses ONE common 19-symbol feed. Compare that path against
    # independent swing and drawdown baselines, not the live legs themselves.
    live_ibs = run_ibs_strategy(r.data)
    bits('S1 on shared feed',live_ibs.weights,r.targets)
    got = combine_strategy_weights(live_ibs.weights,r.dd.weights)
    expected = .5*r.targets.loc[START:END] + .5*r.w.loc[START:END,COLS]
    bits('50/50',got,expected)


@pytest.mark.parametrize('cut',['2025-04-08','2026-12-10','2026-12-11'])
def test_prefix_and_400_day_warmup(research,cut):
    r = research
    for n in (None,400):
        start = r.data.dates[r.data.dates <= pd.Timestamp(cut)][-n] if n else r.data.dates[0]
        f = {s:x.loc[start:cut] for s,x in r.frames.items()}
        data = build_market_data_bundle(f,require_freshness=False)
        dd = run_drawdown_strategy(data)
        ibs = run_ibs_strategy(data)
        assert dd.regime.regime_state.iloc[-1] == r.reg.at[pd.Timestamp(cut),'regime_state']
        assert np.max(np.abs(dd.weights.iloc[-1]-r.w.loc[cut,COLS])) < 1e-12
        np.testing.assert_array_equal(ibs.weights.iloc[-1],r.targets.loc[cut])
        if n is None:
            np.testing.assert_array_equal(dd.weights,r.dd.weights.loc[:cut])


def test_synthetic_prefix_and_frozen_thresholds():
    raw = frames(True)
    df = raw['SPY']
    df.loc[df.index[-6:-1],'adj_low'] = 90.
    df.loc[df.index[-6:-1],'adj_high'] = 100.
    df.loc[df.index[-6:-1],'adj_close'] = [92.,91.,92.,98.,99.]
    full = build_market_data_bundle(raw)
    prefix = build_market_data_bundle({s:x.iloc[:-1] for s,x in raw.items()})
    np.testing.assert_array_equal(run_ibs_strategy(prefix).weights.SPY.tail(), [0.,.5,.5,.5,0.])
    for run in (run_drawdown_strategy,run_ibs_strategy):
        pd.testing.assert_frame_equal(run(full).weights.iloc[:-1],run(prefix).weights)
