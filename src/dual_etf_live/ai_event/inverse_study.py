"""Research-only inverse ETF comparison; alternatives never enter production catalog."""
from datetime import date, timedelta
from math import ceil
from statistics import median

from . import backtest as bt, entry_research as er
from .historical_study import RollingIndex, _alpaca_pages, _stats, session_days
from .sources import TokenBucketRateLimiter, get_body
from .storage import stamp

FOCUS = dict(AAPL='AAPD',MSFT='MSFD',AMZN='AMZD',GOOGL='GGLS',META='METD',AMD='AMDD',PLTR='PLTD')
ALTERNATIVES = dict(PLTR=('PLTZ',date(2025,6,6)), AMD=('DAMD',date(2025,11,14)),
                    META=('METQ',date(2026,8,18)), AMZN=('AMZO',date(2026,3,24)))
ALTERNATIVE_LEVERAGE = {t:-2 for t,_ in ALTERNATIVES.values()}


def sample_spreads(headers, symbols, windows, *, fetcher=get_body, limiter=None):
    limiter=limiter or TokenBucketRateLimiter(2)
    result={}
    for ticker in sorted(symbols):
        daily=[]
        count=0
        for start,end in windows:
            if not er.rth(start) or not er.rth(end-timedelta(microseconds=1)) or er._day(start)!=er._day(end):
                raise ValueError('QUOTE_WINDOW_NOT_RTH')
            rows=_alpaca_pages(f'v2/stocks/{ticker}/quotes',headers,dict(start=stamp(start),end=stamp(end),feed='sip',limit=10000),
                               'quotes',fetcher=fetcher,limiter=limiter,max_pages=10)
            points=[10000*(x['ap']-x['bp'])/((x['ap']+x['bp'])/2) for x in rows if 0<x.get('bp',0)<=x.get('ap',0)]
            if points:
                daily.append(median(points))
                count+=len(points)
        ordered=sorted(daily)
        result[ticker]=dict(n=count,sessions=len(daily),median_bps=median(ordered) if ordered else None,
                            p90_of_session_medians_bps=ordered[ceil(.9*len(ordered))-1] if ordered else None)
    return result


def _alternate(e, index, enabled):
    if e.underlying not in enabled or FOCUS.get(e.underlying)!=e.ticker:
        return None
    ticker,listed=ALTERNATIVES[e.underlying]
    if er._day(e.available_at)<listed:
        return None
    if hasattr(index,'for_time'):
        index.for_time(e.available_at)
    daily=index.get((ticker,'daily'))
    intra=index.get((ticker,'intraday'))
    latest=intra.latest(e.available_at) if intra else None
    if not daily or sum(b.end<=e.available_at and er._day(b.start)>=listed for b in daily.bars)<15:
        return None
    if not latest or latest.volume<=0 or e.available_at-latest.end>timedelta(minutes=7):
        return None
    return ticker


def run_inverse_study(events,cache,cfg,start,end,forbidden,spreads,*,index=None):
    events=list(events)
    index=index if index is not None else RollingIndex(cache,end,max_keys=128)
    days=session_days(start,end)
    focus=lambda e: FOCUS.get(e.underlying)==e.ticker
    core=frozenset(('PLTR','AMD'))
    variants={
        'keep_baseline':{},'leverage_scaled_buffer':dict(buffer_by_leverage={1:.25,2:.50,3:.75}),
        'separate_1x_min_rr_140':dict(min_rr_by_leverage={1:1.4}),
        'separate_1x_min_rr_135':dict(min_rr_by_leverage={1:1.35}),
        'verified_2x_alternatives_core':dict(ticker_override_by_event={e.id:t for e in events if (t:=_alternate(e,index,core))}),
        'verified_2x_alternatives_extended':dict(ticker_override_by_event={e.id:t for e in events if (t:=_alternate(e,index,ALTERNATIVES))}),
        'observe_only_or_exclude':{},
    }
    report={}
    ids={e.id:e for e in events}
    observed={ticker:val['median_bps'] for ticker,val in spreads.items() if val.get('median_bps') is not None}
    for label,costs in [('fixed_10bps',{}),('sampled_rth_median_sensitivity',observed)]:
        runs={}
        for name,options in variants.items():
            acct=[]
            solo=[]
            rows=[e for e in events if name!='observe_only_or_exclude' or not focus(e)]
            kw=dict(indexed=index,spread_by_ticker=costs,leverage_by_ticker=ALTERNATIVE_LEVERAGE,**options)
            bt._replay(rows,{},cfg,15,True,forbidden,trace=acct,**kw)
            for e in rows:
                bt._replay([e],{},cfg,15,True,forbidden,trace=solo,**kw)
            if name=='keep_baseline':
                base=acct
            runs[name]=dict(portfolio=_stats(acct,days,cfg.risk.budget_usd,index=index),
                single=_stats(solo,days,cfg.risk.budget_usd,index=index),
                focus_by_underlying={sym:_stats([x for x in acct if focus(ids[x['id']]) and ids[x['id']].underlying==sym],
                                                days,cfg.risk.budget_usd,index=index) for sym in FOCUS},
                attribution=er._compare(base,acct),excluded=len(events)-len(rows),
                substitutions=len(options.get('ticker_override_by_event',{})))
        report[label]=runs
    return dict(strict_pit=False,spreads=spreads,results=report,disclosure='Fixed and sampled spread cases are sensitivity, not event-time NBBO; unmeasured names use 10 bps.')
