"""Deterministic NYSE bars for offline tests. No broker or robot access."""
import numpy as np
import pandas as pd
from dual_etf_live.market_data import REQUIRED_ETFS, MACRO_INDICES, PRICE_FIELDS, NYSE, build_market_data_bundle


def frames(bounce=False):
    idx = NYSE.valid_days('2024-12-01','2026-12-11').tz_localize(None)[-400:]
    base = np.linspace(90., 100., len(idx))
    if bounce:
        base[-1] = 80.
    df = pd.DataFrame({k:base.copy() for k in PRICE_FIELDS}, index=idx)
    for prefix in ('raw_', 'adj_'):
        df[prefix+'high'] += 1.
        df[prefix+'low'] -= 1.
        if bounce:
            df.loc[idx[-1],prefix+'low'] = 79.95
    out = {s:df.copy() for s in REQUIRED_ETFS}
    for s in MACRO_INDICES:
        out[s] = pd.DataFrame({'raw_close': 4. if s=='^IRX' else 16.}, index=idx)
    if bounce:
        out['^VIX'].iloc[-1,0] = 40.
    return out


def bundle(bounce=False):
    return build_market_data_bundle(frames(bounce))
