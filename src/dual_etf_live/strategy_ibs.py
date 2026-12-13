"""S1: independent states at the close, before execution on the next open."""
from dataclasses import dataclass
import numpy as np
import pandas as pd
from .market_data import LIVE_TRADABLE_ETFS, MarketDataBundle


@dataclass(frozen=True)
class IbsTickerDiagnostic:
    ibs: float
    entry_signal: bool
    exit_signal: bool
    prev_held: bool
    curr_held: bool
    hold_days: int
    sleeve_weight: float
    status_cn: str


@dataclass
class IbsStrategyResult:
    weights: pd.DataFrame
    diagnostics: dict[str,IbsTickerDiagnostic]
    signals: dict[str,pd.DataFrame]


def compute_ibs_series(adj_high: pd.Series, adj_low: pd.Series, adj_close: pd.Series) -> pd.Series:
    spread = adj_high - adj_low
    return pd.Series(np.where(spread > 0., (adj_close-adj_low)/spread, np.nan),
                     index=adj_close.index, name='ibs', dtype='float64')


def run_ibs_strategy(bundle: MarketDataBundle) -> IbsStrategyResult:
    weights = pd.DataFrame(0., index=bundle.dates, columns=LIVE_TRADABLE_ETFS)
    diagnostics, signals = {}, {}
    for s in ('SPY','QQQ'):
        ibs = compute_ibs_series(bundle.adj_high[s], bundle.adj_low[s], bundle.adj_close[s])
        buy, sell = (ibs < .20).fillna(False), (ibs > .80).fillna(False)
        signals[s] = pd.DataFrame(dict(ibs=ibs, entry_signal=buy, exit_signal=sell))
        held, days = False, 0
        pos = np.zeros(len(ibs))
        for i, (enter, exit_) in enumerate(zip(buy, sell)):
            prev = held
            if held:
                held = not exit_
                days = days + 1 if held else 0
            elif enter:
                held = True
            pos[i] = .5 if held else 0.
        weights[s] = pos
        status = ('新开仓' if held else '清仓') if held != prev else (f'持仓已满{days}日' if held else '空仓')
        diagnostics[s] = IbsTickerDiagnostic(float(ibs.iloc[-1]), bool(enter), bool(exit_), prev,
                                              held, days, float(pos[-1]), status)
    return IbsStrategyResult(weights, diagnostics, signals)
