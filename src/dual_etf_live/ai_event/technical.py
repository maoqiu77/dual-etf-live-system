"""Market inputs for the new strategy; no changes to the frozen strategies."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math

import pandas as pd

from ..calendar_utils import TZ_ET, last_closed_nyse_session, get_execution_window, get_session_close_utc, is_nyse_trading_day
from ..market_data import fetch_live_market_data
from ..schwab_readonly import _check_http_ok, _import_schwab, parse_quotes, make_schwab_ohlc_fallback
from ..strategy_drawdown import compute_rsi, run_drawdown_strategy
from .dedup_filter import rth
from .models import MacroFilterResult, TechnicalSnapshot, utcstamp


@dataclass(frozen=True)
class Bar:
    start: datetime
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self):
        if (utcstamp(self.start)>=utcstamp(self.end) or not all(math.isfinite(x) for x in (self.open,self.high,self.low,self.close,self.volume))
                or min(self.open,self.close)<self.low or max(self.open,self.close)>self.high or self.low<=0 or self.volume<0):
            raise ValueError('INVALID_BAR')


def completed(bars, cutoff):
    results = sorted((b for b in bars if b.end<=cutoff), key=lambda b:b.end)
    if any(a.end>b.start for a,b in zip(results,results[1:])):
        raise ValueError('OVERLAPPING_BARS')
    return results


def calc_atr(bars,cutoff):
    d = completed(bars,cutoff)
    if len(d)<15:
        return None
    return sum(max(b.high-b.low,abs(b.high-a.close),abs(b.low-a.close)) for a,b in zip(d[-15:-1],d[-14:]))/14


def intraday_rvol(bars,now):
    today = now.astimezone(TZ_ET).date()
    end_wall = now.astimezone(TZ_ET).time().replace(tzinfo=None)
    volumes = {}
    for bar in bars:
        end = bar.end.astimezone(TZ_ET)
        if end.time().replace(tzinfo=None)<=end_wall and rth(bar.start):
            v,n = volumes.get(end.date(),(0.,0))
            volumes[end.date()] = v+bar.volume,n+1
    v,n = volumes.get(today,(0.,0))
    past = [y for day,(y,length) in volumes.items() if day<today and length==n and y>0][-10:]
    return v/(sum(past)/len(past)) if len(past)>=3 else None


def quote_is_fresh(quote,now,max_age=15):
    if quote is None or quote.security_status is None or quote.security_status.casefold()!='normal':
        return False
    try:
        age = (now-datetime.fromtimestamp(quote.quote_time_ms/1000,timezone.utc)).total_seconds()
        return (-2<=age<=max_age and quote.ask_price>=quote.bid_price>0 and math.isfinite(quote.ask_price)
                and math.isfinite(quote.spread_bps) and quote.spread_bps>=0
                and quote.bid_size is not None and quote.bid_size>0 and quote.ask_size is not None and quote.ask_size>0)
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def compute_technical_snapshot(symbol,daily,intraday,quote,now,*,max_spread=35.):
    bars = completed(intraday,now)
    session = now.astimezone(TZ_ET).date()
    today = [b for b in bars if b.start.astimezone(TZ_ET).date()==session and rth(b.start)]
    atr = calc_atr(daily,now)
    if (len(bars)<22 or not today or not atr or (now-today[-1].end)>timedelta(minutes=7)
            or not quote_is_fresh(quote,now)):
        return None
    vol = sum(b.volume for b in today)
    if vol<=0:
        return None
    vwap = sum((b.high+b.low+b.close)/3*b.volume for b in today)/vol
    closes = pd.Series([b.close for b in bars[-100:]])
    e9,e21 = (float(closes.ewm(span=n,adjust=False).mean().iloc[-1]) for n in (9,21))
    px = (quote.bid_price+quote.ask_price)/2
    deviation = px-vwap
    r2,r14 = (float(compute_rsi(closes, n).iloc[-1]) for n in (2,14))
    rvol = intraday_rvol(bars,now)
    window = today[-6:] if len(today)>=2 else bars[-6:]
    prior_high = max(b.high for b in window)
    timing = ('ILLIQUID' if quote.spread_bps>max_spread else 'OVEREXTENDED' if deviation>.50*atr or r14>82
              else 'BREAKOUT_CONFIRM' if px>=vwap and e9>=e21 and px>=prior_high*.999 and (rvol is None or rvol>=1.05)
              else 'PULLBACK_LIMIT' if e9>=e21 and -.15*atr<=deviation<=.35*atr else 'UNFAVORABLE')
    return TechnicalSnapshot(vwap,e9,e21,r2,r14,atr,100*atr/px,rvol,100*deviation/vwap,
                             min(b.low for b in window),prior_high,quote.spread_bps,timing)


def compute_macro_filter(bundle,live_vix=None):
    if bundle is None:
        return MacroFilterResult('DATA_UNAVAILABLE')
    diag = run_drawdown_strategy(bundle).diagnostics
    vix = max(diag.vix,live_vix) if live_vix is not None else diag.vix
    if not math.isfinite(vix) or vix<=0:
        return MacroFilterResult('DATA_UNAVAILABLE')
    if vix>=40:
        return MacroFilterResult('EXTREME_PANIC')
    if diag.code=='DRAWDOWN_ACUTE':
        return MacroFilterResult('DRAWDOWN_ACUTE',('SHORT',),.08,1)
    if vix>=25 or diag.stress_score>=3:
        return MacroFilterResult('ELEVATED_VOL',('LONG','SHORT'),.12,1)
    return MacroFilterResult('NORMAL_BULL',('LONG','SHORT'),0.,3)


class SchwabMarketData:
    def __init__(self,client,dual_cfg):
        self.client,self.dual_cfg = client,dual_cfg
        self.cache = {}
        self.macro = None
        self.macro_retry_after = None

    def quote(self,symbol):
        _, sdk = _import_schwab()
        raw = _check_http_ok(self.client.get_quotes([symbol],fields=[sdk.Quote.Fields.QUOTE,sdk.Quote.Fields.REFERENCE]),'AI 行情')
        if raw.get(symbol,{}).get('realtime') is not True:
            return None
        return next(iter(parse_quotes(raw,[symbol])),None)

    def bars(self,symbol,now,*,intraday):
        key = symbol,intraday
        cached = self.cache.get(key)
        if cached and now<cached[0]:
            return cached[1]
        date = last_closed_nyse_session(now)
        fn = self.client.get_price_history_every_five_minutes if intraday else self.client.get_price_history_every_day
        raw = _check_http_ok(fn(symbol,start_datetime=now-timedelta(days=12 if intraday else 50),
                                end_datetime=now,need_extended_hours_data=intraday),'AI 历史行情')
        bars = []
        for c in raw.get('candles',[]):
            t = datetime.fromtimestamp(c['datetime']/1000,timezone.utc)
            if intraday:
                start,end = t,t+timedelta(minutes=5)
            else:
                d = t.date()
                if d>date or not is_nyse_trading_day(d):
                    continue
                start,end = get_execution_window(d).market_open_utc,get_session_close_utc(d)
            bars.append(Bar(start,end,*[float(c[k]) for k in ('open','high','low','close','volume')]))
        values = completed(bars,now)
        self.cache[key] = (now+timedelta(seconds=15 if intraday else 900),values)
        if len(self.cache)>512:
            self.cache.pop(next(iter(self.cache)))
        return values

    def macro_filter(self,now):
        date = last_closed_nyse_session(now)
        if self.macro is None or self.macro[0]!=date:
            if self.macro_retry_after and now<self.macro_retry_after:
                return compute_macro_filter(None)
            try:
                bundle = fetch_live_market_data(date,self.dual_cfg.data,fallback_ohlc_fetcher=make_schwab_ohlc_fallback(self.client))
                self.macro = (date,compute_macro_filter(bundle))
            except Exception:
                self.macro_retry_after = now+timedelta(minutes=5)
                return compute_macro_filter(None)
        return self.macro[1]
