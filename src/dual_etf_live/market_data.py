"""Build aligned daily bars without replacing missing critical closes."""
from dataclasses import dataclass, field
from datetime import date, timedelta
import time

import numpy as np
import pandas as pd
import yfinance as yf

from .config import DataConfig
from .calendar_utils import NYSE, prev_nyse_session_before

LIVE_TRADABLE_ETFS = ('SPY','QQQ','SHY','TLT','GLD')
BROAD_EQUITY_ETFS = ('SPY','QQQ','IWM','DIA')
DEFENSIVE_SECTOR_ETFS = ('XLP','XLU','XLV','XLE')
CYCLICAL_SECTOR_ETFS = ('XLF','XLK','XLI','XLY','XLB')
ALL_SECTOR_ETFS = DEFENSIVE_SECTOR_ETFS + CYCLICAL_SECTOR_ETFS
REQUIRED_ETFS = BROAD_EQUITY_ETFS + ALL_SECTOR_ETFS + ('SHY','TLT','GLD')
MACRO_INDICES = ('^VIX','^VIX3M','^IRX')
CRITICAL_FRESHNESS_TICKERS = ('SPY','QQQ','^VIX')
PRICE_FIELDS = ('adj_open','adj_high','adj_low','adj_close','raw_open','raw_high','raw_low','raw_close')


class MarketDataFetchError(RuntimeError):
    pass


class StaleMarketDataError(MarketDataFetchError):
    def __init__(self, expected_date: date, stale_details: dict[str, str]):
        self.expected_date = expected_date
        self.stale_details = stale_details
        super().__init__(f'期望 {expected_date}；' + '；'.join(f'{k}: {v}' for k,v in stale_details.items()))


@dataclass
class MarketDataBundle:
    dates: pd.DatetimeIndex
    adj_open: pd.DataFrame
    adj_high: pd.DataFrame
    adj_low: pd.DataFrame
    adj_close: pd.DataFrame
    raw_open: pd.DataFrame
    raw_high: pd.DataFrame
    raw_low: pd.DataFrame
    raw_close: pd.DataFrame
    vix: pd.Series
    vix3m: pd.Series
    irx_pct: pd.Series
    rf_daily: pd.Series
    sgov_raw_close: pd.Series | None = None
    execution_raw_close: dict[str, pd.Series] = field(default_factory=dict)


def _fetch_single_ticker_yf(ticker: str, start_date: date, end_date: date) -> pd.DataFrame:
    df = yf.Ticker(ticker).history(start=start_date.isoformat(), end=(end_date+timedelta(days=1)).isoformat(),
                                    interval='1d', auto_adjust=False, actions=True, repair=False, timeout=10)
    if df.empty:
        raise MarketDataFetchError('行情为空')
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert('America/New_York').tz_localize(None)
    df.index = idx.normalize()
    df = df[~df.index.duplicated(keep='last')].sort_index().loc[:pd.Timestamp(end_date)]
    out = pd.DataFrame(index=df.index)
    out['raw_close'] = df['Close'].astype(float)
    if ticker.startswith('^'):
        return out.dropna()
    out['adj_close'] = df['Adj Close'].astype(float)
    factor = out.adj_close / out.raw_close.replace(0., np.nan)
    for field_name in ('open','high','low'):
        out['raw_'+field_name] = df[field_name.title()].astype(float)
        out['adj_'+field_name] = out['raw_'+field_name] * factor
    return out.dropna(subset=['raw_close','adj_close'])


def build_market_data_bundle(ticker_frames: dict[str,pd.DataFrame], expected_date: date | None = None,
                             min_history_days: int = 300, require_freshness: bool = True,
                             include_sgov: bool = False,
                             extra_execution_tickers: tuple[str, ...] = ()) -> MarketDataBundle:
    frames = ticker_frames
    etfs = REQUIRED_ETFS + (('SGOV',) if include_sgov else ())
    extras = tuple(s for s in dict.fromkeys(extra_execution_tickers) if s not in etfs)
    issues = {s:'缺失或为空' for s in etfs+MACRO_INDICES+extras if s not in frames or frames[s].empty}
    if issues:
        raise StaleMarketDataError(expected_date, issues)
    dates = pd.DatetimeIndex(frames['SPY'].index)
    if require_freshness:
        expected_date = expected_date or dates[-1].date()
        for s in etfs + ('^VIX',) + extras:
            latest = frames[s].raw_close.last_valid_index()
            if latest is None or latest.date() != expected_date or frames[s].index[-1].date() != expected_date:
                issues[s] = f'实际 {latest.date() if latest is not None else "无收盘价"}'
        if len(dates) < min_history_days:
            issues['SPY'] = f'仅 {len(dates)} 个交易日，预热不足'
        if issues:
            raise StaleMarketDataError(expected_date, issues)
        sessions = NYSE.valid_days(dates[0].date(), expected_date).tz_localize(None)
        if not dates.equals(sessions):
            issues['SPY'] = '交易日序列不完整或有额外日期'
    prices = {field_name: pd.DataFrame({s:frames[s][field_name] for s in etfs}, index=dates) for field_name in PRICE_FIELDS}
    macro = {s:frames[s].raw_close.reindex(dates).ffill(limit=3) for s in MACRO_INDICES}
    exec_closes: dict[str, pd.Series] = {}
    tail_dates = dates[-2:]
    for s in extras:
        series = frames[s].raw_close.reindex(tail_dates)
        if require_freshness and (not np.isfinite(series.iloc[-1]) or series.iloc[-1] <= 0):
            issues[s] = '执行映射标的收盘价缺失或非正'
        exec_closes[s] = series
    if require_freshness:
        for field_name, frame in prices.items():
            bad = (~np.isfinite(frame) | (frame <= 0)).any()
            for s in bad.index[bad]:
                issues[s] = field_name + ' 缺失或非正'
        for s in ('SPY','QQQ'):
            hi,lo,cl = (prices[k][s] for k in ('raw_high','raw_low','raw_close'))
            if (hi <= lo).any() or not cl.between(lo,hi).all():
                issues[s] = '日内高低收异常'
        for s,series in macro.items():
            if not np.isfinite(series.iloc[-min_history_days:]).all() or (s != '^IRX' and series.iloc[-1] <= 0):
                issues[s] = '宏观收盘价异常或缺失超过允许期限'
        if issues:
            raise StaleMarketDataError(expected_date, issues)
    irx = macro['^IRX']
    rf = (irx.shift(1).clip(lower=0.).fillna(0.) / 100.) / 252.
    return MarketDataBundle(dates=dates, **prices, vix=macro['^VIX'], vix3m=macro['^VIX3M'],
                            irx_pct=irx, rf_daily=rf.rename('rf_daily'),
                            sgov_raw_close=prices['raw_close'].get('SGOV'),
                            execution_raw_close=exec_closes)


def fetch_live_market_data(expected_date: date, config: DataConfig, include_sgov: bool = False,
                           fetcher=None, sleep_fn=time.sleep,
                           extra_execution_tickers: tuple[str, ...] = ()) -> MarketDataBundle:
    fetcher = fetcher or _fetch_single_ticker_yf
    start = expected_date - timedelta(days=config.lookback_calendar_days)
    short_start = expected_date - timedelta(days=30)
    core_symbols = REQUIRED_ETFS + MACRO_INDICES + (('SGOV',) if include_sgov else ())
    extras = tuple(s for s in dict.fromkeys(extra_execution_tickers) if s not in core_symbols)
    symbols = core_symbols + extras
    extra_set = set(extras)
    frames = {}
    for attempt in range(config.max_retries + 1):
        if attempt:
            sleep_fn(config.retry_backoff_seconds * 2**(attempt-1))
        errors = {}
        for symbol in symbols:
            if symbol in frames:
                continue
            try:
                sym_start = short_start if symbol in extra_set else start
                frames[symbol] = fetcher(symbol, sym_start, expected_date)
            except Exception as exc:
                errors[symbol] = f'下载失败 ({type(exc).__name__})'
        try:
            if errors:
                raise StaleMarketDataError(expected_date, errors)
            return build_market_data_bundle(frames, expected_date, config.min_history_trading_days,
                                            include_sgov=include_sgov,
                                            extra_execution_tickers=extras)
        except StaleMarketDataError as exc:
            if attempt == config.max_retries:
                raise
            for symbol in exc.stale_details:
                frames.pop(symbol, None)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
            if attempt == config.max_retries:
                raise MarketDataFetchError('行情格式异常') from exc
            frames.clear()
    raise MarketDataFetchError('超过重试次数')


def append_live_close_bar(
    bundle: MarketDataBundle,
    session_date: date,
    etf_ohlc: dict[str, tuple[float, float, float, float]],
    macro_values: dict[str, float | None],
    extra_exec_closes: dict[str, float] | None = None,
) -> MarketDataBundle:
    """Append today's provisional live close OHLC bar onto a T-1 MarketDataBundle.

    Used strictly by `execution.timing == 'close_same_day'` during the final minutes
    before NYSE regular close (15:55-15:59 ET or 12:55-12:59 ET on half-days).
    """
    ts = pd.Timestamp(session_date)
    if ts in bundle.dates:
        raise MarketDataFetchError(f'历史行情已包含 {session_date}，不可重复追加尾盘实时柱')
    expected_prev = prev_nyse_session_before(session_date)
    actual_prev = bundle.dates[-1].date()
    if actual_prev != expected_prev:
        raise StaleMarketDataError(
            expected_prev,
            {'SPY': f'尾盘基准历史日为 {actual_prev}，期望紧邻上一交易日 {expected_prev}'},
        )

    cols = list(bundle.raw_close.columns)
    row_o, row_h, row_l, row_c = {}, {}, {}, {}
    issues: dict[str, str] = {}
    for sym in cols:
        bar = etf_ohlc.get(sym)
        if bar is None:
            issues[sym] = '缺少尾盘实时 OHLC'
            continue
        o, h, l, c = bar
        if not all(np.isfinite(x) and x > 0 for x in (o, h, l, c)):
            issues[sym] = '尾盘实时 OHLC 存在非正或无效数值'
            continue
        if h < l:
            issues[sym] = '尾盘实时最高价低于最低价，行情异常'
            continue
        h_adj = max(h, o, c)
        l_adj = min(l, o, c)
        if sym in ('SPY', 'QQQ') and h_adj <= l_adj:
            issues[sym] = '尾盘实时高低价相等，无法计算有效 IBS'
            continue
        row_o[sym], row_h[sym], row_l[sym], row_c[sym] = float(o), float(h_adj), float(l_adj), float(c)

    vix_val = macro_values.get('^VIX')
    if vix_val is None or not np.isfinite(vix_val) or vix_val <= 0:
        issues['^VIX'] = '缺少有效的实时 $VIX 报价'
    if issues:
        raise StaleMarketDataError(session_date, issues)

    vix3m_raw = macro_values.get('^VIX3M')
    vix3m_val = float(vix3m_raw) if (vix3m_raw is not None and np.isfinite(vix3m_raw) and vix3m_raw > 0) else float(bundle.vix3m.iloc[-1])
    prev_irx = float(bundle.irx_pct.iloc[-1])
    irx_raw = macro_values.get('^IRX')
    if irx_raw is not None and np.isfinite(irx_raw):
        irx_val = float(irx_raw)
        # CBOE $IRX is quoted at 10x percentage yield (e.g. 42.5 for 4.25%); normalize to Yahoo ^IRX 1x scale.
        if irx_val > 20.0 and prev_irx < 15.0:
            irx_val /= 10.0
    else:
        irx_val = prev_irx

    new_dates = bundle.dates.append(pd.DatetimeIndex([ts]))

    def _concat_df(df: pd.DataFrame, row: dict[str, float]) -> pd.DataFrame:
        return pd.concat([df, pd.DataFrame([row], index=[ts], columns=cols)])

    raw_open = _concat_df(bundle.raw_open, row_o)
    raw_high = _concat_df(bundle.raw_high, row_h)
    raw_low = _concat_df(bundle.raw_low, row_l)
    raw_close = _concat_df(bundle.raw_close, row_c)
    # On the most recent trading day T, Yahoo's total-return adjustment factor is 1.0 (adj == raw).
    adj_open = _concat_df(bundle.adj_open, row_o)
    adj_high = _concat_df(bundle.adj_high, row_h)
    adj_low = _concat_df(bundle.adj_low, row_l)
    adj_close = _concat_df(bundle.adj_close, row_c)

    vix = pd.concat([bundle.vix, pd.Series([float(vix_val)], index=[ts])])
    vix3m = pd.concat([bundle.vix3m, pd.Series([vix3m_val], index=[ts])])
    irx_pct = pd.concat([bundle.irx_pct, pd.Series([irx_val], index=[ts])])
    rf_daily = ((irx_pct.shift(1).clip(lower=0.0).fillna(0.0) / 100.0) / 252.0).rename('rf_daily')

    exec_closes = dict(bundle.execution_raw_close)
    for sym, px in (extra_exec_closes or {}).items():
        if not np.isfinite(px) or px <= 0:
            raise MarketDataFetchError(f'映射执行标的 {sym} 尾盘实时价无效')
        prev_s = exec_closes.get(sym)
        if prev_s is not None and not prev_s.empty:
            exec_closes[sym] = pd.concat([prev_s, pd.Series([float(px)], index=[ts])])
        else:
            exec_closes[sym] = pd.Series([float(px)], index=[ts])

    return MarketDataBundle(
        dates=new_dates,
        adj_open=adj_open,
        adj_high=adj_high,
        adj_low=adj_low,
        adj_close=adj_close,
        raw_open=raw_open,
        raw_high=raw_high,
        raw_low=raw_low,
        raw_close=raw_close,
        vix=vix,
        vix3m=vix3m,
        irx_pct=irx_pct,
        rf_daily=rf_daily,
        sgov_raw_close=raw_close.get('SGOV'),
        execution_raw_close=exec_closes,
    )
