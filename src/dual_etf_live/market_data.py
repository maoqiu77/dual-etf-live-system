"""Build aligned daily bars without replacing missing critical closes."""
import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import math
from collections.abc import Callable, Mapping
import time

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from .config import DataConfig
from .calendar_utils import (NYSE, TZ_ET, TZ_UTC, get_session_close_utc, is_nyse_trading_day,
                             last_closed_nyse_session, prev_nyse_session_before)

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


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


CBOE_INDEX_CSV_URLS = {
    '^VIX': 'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv',
    '^VIX3M': 'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX3M_History.csv',
}
DailyBars = dict[date, tuple[float, float, float, float]]
OhlcFetcher = Callable[[str, date, date], DailyBars]


def _clear_yf_cache() -> None:
    # Historical requests share an LRU even across different Ticker instances.
    try:
        from yfinance.data import YfData
        clear = getattr(YfData().cache_get, 'cache_clear', None)
        if callable(clear):
            clear()
    except Exception:
        pass  # Optional yfinance internal API; freshness checks still apply.


def _parse_cboe_date(raw: str) -> date | None:
    for fmt in ('%m/%d/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def parse_cboe_daily_ohlc_csv(csv_text: str, *, start_date: date | None = None,
                              end_date: date | None = None) -> DailyBars:
    bars = {}
    for record in csv.DictReader(io.StringIO(csv_text)):
        row = {k.strip().upper(): v for k, v in record.items() if k}
        day = _parse_cboe_date(row.get('DATE') or '')
        if not day or (start_date and day < start_date) or (end_date and day > end_date):
            continue
        try:
            o, h, l, c = (float(row[k]) for k in ('OPEN', 'HIGH', 'LOW', 'CLOSE'))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(map(_positive, (o, h, l, c))) or h < l or max(o, c) > h * 1.005 or min(o, c) < l * .995:
            continue
        bars[day] = (o, max(h, o, c), min(l, o, c), c)
    return dict(sorted(bars.items()))


def fetch_cboe_daily_ohlc(symbol: str, start_date: date, end_date: date, *,
                          timeout: float = 10., session=None) -> DailyBars:
    url = CBOE_INDEX_CSV_URLS.get(symbol)
    if not url:
        return {}
    response = (session or requests).get(url, timeout=timeout)
    if response.status_code != 200:
        return {}
    return parse_cboe_daily_ohlc_csv(response.text, start_date=start_date, end_date=end_date)


def make_cboe_index_fallback(*, timeout: float = 10., session=None) -> OhlcFetcher:
    def fetch(symbol, start_date, end_date):
        try:
            return fetch_cboe_daily_ohlc(symbol, start_date, end_date, timeout=timeout, session=session)
        except Exception:
            return {}
    return fetch


def compose_ohlc_fallbacks(*fetchers: OhlcFetcher | None) -> OhlcFetcher | None:
    sources = [f for f in fetchers if f is not None]
    if not sources:
        return None

    def fetch(symbol, start_date, end_date):
        best = {}
        for source in sources:
            try:
                bars = source(symbol, start_date, end_date)
                if not isinstance(bars, dict) or not bars:
                    continue
                if end_date in bars and (start_date >= end_date or any(d < end_date for d in bars)):
                    return bars
                if not best:
                    best = bars
            except Exception:
                continue
        return best
    return fetch


def _extract_verified_yf_meta_close(meta: object, end_date: date, low_val: float, high_val: float) -> float | None:
    if not isinstance(meta, Mapping) or not is_nyse_trading_day(end_date):
        return None
    price, stamp = meta.get('regularMarketPrice'), meta.get('regularMarketTime')
    tol = max(1e-4, high_val * 1e-6)
    if not _positive(price) or not 0 < low_val <= high_val or not low_val-tol <= price <= high_val+tol:
        return None
    try:
        if isinstance(stamp, datetime) and stamp.tzinfo is not None:
            utc = stamp.astimezone(TZ_UTC)
        elif _positive(stamp):
            utc = datetime.fromtimestamp(stamp, TZ_UTC)
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    if utc.astimezone(TZ_ET).date() != end_date or utc < get_session_close_utc(end_date)-timedelta(seconds=60):
        return None
    for key, ref in [('regularMarketDayHigh', high_val), ('regularMarketDayLow', low_val)]:
        value = meta.get(key)
        if _positive(value) and abs(value-ref)/ref > .005:
            return None
    return float(price)


def _actions(df, ts):
    return tuple(float(df.at[ts, k]) if k in df and pd.notna(df.at[ts, k]) else 0.
                 for k in ('Dividends', 'Stock Splits', 'Capital Gains'))


def _resolve_repair_adj_factor(df, out, ts, end_date):
    div, split, cg = _actions(df, ts)
    if abs(split) > 1e-9 or not all(math.isfinite(x) and x >= 0 for x in (div, split, cg)):
        return None
    prev = out.loc[:ts].iloc[:-1].dropna(subset=['raw_close', 'adj_close'])
    if prev.empty or (div + cg > 0 and end_date >= last_closed_nyse_session()):
        return 1.
    raw, adj = float(prev.raw_close.iloc[-1]), float(prev.adj_close.iloc[-1])
    if not _positive(raw) or not _positive(adj) or div + cg >= raw * .2:
        return None
    factor = adj / raw
    if div + cg > 0:
        factor = min(1., factor / (1. - (div + cg) / raw))
    return factor if _positive(factor) and factor <= 1. + 1e-6 else None


def _fetch_single_ticker_yf(ticker: str, start_date: date, end_date: date) -> pd.DataFrame:
    ticker_obj = yf.Ticker(ticker)
    df = ticker_obj.history(start=start_date.isoformat(), end=(end_date+timedelta(days=1)).isoformat(),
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
    ts = pd.Timestamp(end_date)
    is_index = ticker.startswith('^')
    if not is_index:
        out['adj_close'] = df['Adj Close'].astype(float)
    dropped = {t.date(): _actions(df, t) for t in out.index[out.isna().any(axis=1)]}
    if end_date in dropped and {'High', 'Low'} <= set(df):
        lo, hi = float(df.at[ts, 'Low']), float(df.at[ts, 'High'])
        if _positive(lo) and _positive(hi) and hi >= lo and (is_index or ('Open' in df and _positive(float(df.at[ts, 'Open'])))):
            close = float(out.at[ts, 'raw_close'])
            if pd.isna(close):
                close = _extract_verified_yf_meta_close(getattr(ticker_obj, 'history_metadata', None), end_date, lo, hi)
            tol = max(1e-4, hi * 1e-6)
            if _positive(close) and lo-tol <= close <= hi+tol:
                adjustment = 1. if is_index else _resolve_repair_adj_factor(df, out, ts, end_date)
                if adjustment is not None:
                    out.at[ts, 'raw_close'] = close
                    if not is_index:
                        out.at[ts, 'adj_close'] = close * adjustment
                        # Yahoo rounds daily extrema to float32, unlike regularMarketPrice.
                        df.at[ts, 'High'] = max(hi, close)
                        df.at[ts, 'Low'] = min(lo, close)
                    dropped.pop(end_date)
    if dropped:
        out.attrs['dropped_actions'] = dropped
    if is_index:
        return out.dropna()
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


def _try_patch_frames_with_fallback(frames, stale_details, expected_date, fallback_ohlc_fetcher,
                                    *, max_missing_sessions=3) -> list[str]:
    patched = []
    for symbol in stale_details:
        is_index = symbol.startswith('^')
        if is_index and symbol not in CBOE_INDEX_CSV_URLS:
            continue
        if symbol not in frames or frames[symbol].empty:
            continue
        frame = frames[symbol]
        last = frame.index[-1].date()
        if last >= expected_date:
            continue
        missing = NYSE.valid_days(last + timedelta(days=1), expected_date).tz_localize(None)
        if not 1 <= len(missing) <= max_missing_sessions or missing[-1].date() != expected_date:
            continue
        try:
            candles = fallback_ohlc_fetcher(symbol, last - timedelta(days=7), expected_date)
            if not isinstance(candles, dict) or last not in candles:
                continue
            anchor = candles[last]
            raw = float(frame.raw_close.iloc[-1])
            if len(anchor) != 4 or not all(map(_positive, anchor)) or not _positive(raw):
                continue
            if abs(anchor[3]-raw)/raw > (.02 if is_index else .01):
                continue
            if not is_index:
                factor = float(frame.adj_close.iloc[-1]) / raw
                if not _positive(factor) or factor > 1.+1e-6:
                    continue
            actions = frame.attrs.get('dropped_actions', {})
            rows = []
            for day in missing.date:
                o, h, l, c = candles[day]
                if not all(map(_positive, (o, h, l, c))) or h < l or min(o,c) < l-1e-6 or max(o,c) > h+1e-6:
                    break
                if is_index:
                    rows.append({'raw_close': float(c)})
                    continue
                div, split, cg = actions.get(day, (0., 0., 0.))
                if not all(math.isfinite(x) and x >= 0 for x in (div, split, cg)) or abs(split) > 1e-9 or div+cg >= raw*.2:
                    break
                if div+cg > 0:
                    factor = min(1., factor / (1. - (div+cg)/raw))
                rows.append(dict(raw_open=o, raw_high=h, raw_low=l, raw_close=c,
                                 adj_open=o*factor, adj_high=h*factor, adj_low=l*factor, adj_close=c*factor))
                raw = c
            if len(rows) != len(missing):
                continue
            combined = pd.concat([frame, pd.DataFrame(rows, index=missing, columns=frame.columns)])
            frames[symbol] = combined[~combined.index.duplicated(keep='last')].sort_index()
            patched.append(symbol)
        except (KeyError, ValueError, TypeError, IndexError, AttributeError, ArithmeticError):
            continue  # Never append a partial series.
    return patched


def fetch_live_market_data(expected_date: date, config: DataConfig, include_sgov: bool = False,
                           fetcher=None, sleep_fn=time.sleep,
                           extra_execution_tickers: tuple[str, ...] = (),
                           fallback_ohlc_fetcher: Callable[[str, date, date], dict[date, tuple[float, float, float, float]]] | None = None) -> MarketDataBundle:
    use_default_yf = fetcher is None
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
        if use_default_yf:
            _clear_yf_cache()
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
                if fallback_ohlc_fetcher is not None:
                    patched = _try_patch_frames_with_fallback(frames, exc.stale_details, expected_date, fallback_ohlc_fetcher)
                    if patched:
                        bundle = build_market_data_bundle(frames, expected_date, config.min_history_trading_days,
                                                          include_sgov=include_sgov, extra_execution_tickers=extras)
                        print(f'[行情兜底] Yahoo 缺失 {expected_date} 收盘价，已使用备用日线补全 {len(patched)} 只标的：{", ".join(patched)}')
                        return bundle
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
