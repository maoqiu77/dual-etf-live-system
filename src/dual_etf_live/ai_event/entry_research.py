"""Read-only timing and inverse ETF study of a frozen OHLCV export.

Run with python -B -m dual_etf_live.ai_event.entry_research PATH from the project.
Only aggregate diagnostics go to stdout. No store, credentials or broker required.
"""
from bisect import bisect_left
from collections import Counter
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from statistics import mean, median

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, nth_nyse_trading_day_after
from .backtest import _replay
from .config import load_ai_event_config
from .decision import _range_break_ready, compute_leveraged_etf_levels
from .dedup_filter import rth, validate_publication_freshness
from .etf_universe import CATALOG, get_forbidden_dual_etf_tickers
from .pit_export import (_combine_events, build_causal_replay_events, load_catalysts, load_frozen_replay,
                         _SNAPSHOT_DISCLOSURE)
from .scoreboard import STEP, _rth_bar_starts

TIMINGS = ('baseline','open_15m','range_break','skip_outside')
INVERSE = ('AAPL','MSFT','AMZN','GOOGL','META','AMD','PLTR')


def _day(t):
    return t.astimezone(TZ_ET).date()


def _cohort(e):
    if rth(e.published_at):
        return 'rth'
    return 'premarket' if _day(e.published_at)==_day(e.available_at) else 'overnight'


def _plan_time(event,index,timing,latency,end):
    """Keep the archived thesis and ETF. Change only the first eligible decision."""
    at = max(event.available_at,event.published_at+timedelta(minutes=latency))
    if rth(event.published_at) or timing=='baseline':
        return at,'available'
    if timing=='skip_outside':
        return None,'skip_outside'
    opening = get_execution_window(_day(event.available_at)).market_open_utc
    if timing=='open_15m':
        return max(opening+3*STEP,at),'available'
    if timing!='range_break':
        raise ValueError('INVALID_STUDY_TIMING')
    # First six bars establish the range. Require a completed breakout before
    # the 45-minute pool cutoff. Discard gaps instead of moving the grid.
    idx = index.get((CATALOG[event.underlying][0].reference,'intraday'))
    if idx is None:
        return None,'missing_range'
    first = bisect_left(idx.rth_starts,opening)
    for n in (7,8):
        t = opening+n*STEP
        if t>end:
            return None,'dataset_end'
        bars = idx.rth_bars[first:bisect_left(idx.rth_starts,t)]
        if len(bars)!=n or any(b.start!=opening+i*STEP or b.end!=b.start+STEP or b.volume<=0
                               for i,b in enumerate(bars)):
            return None,'missing_range'
        if t>=at and _range_break_ready(bars,event.published_at,event.direction,t):
            return t,'available'
    return None,'no_break'


def _schedule(events,data,cfg,timing,latency,eligibility):
    scheduled,skips = [],Counter()
    for e in events:
        at,why = _plan_time(e,data.index,timing,latency,data.end)
        if at is None:
            skips[why]+=1
            continue
        if at>data.end:
            skips['dataset_end']+=1
            continue
        if eligibility=='direct' and validate_publication_freshness(e.published_at,at,cfg.filter)[0]!='FRESH':
            skips['direct_expired']+=1
            continue
        if eligibility=='pool' and not rth(e.published_at) and at-e.published_at>timedelta(hours=cfg.web_search.premarket_lookback_hours):
            skips['pool_expired']+=1
            continue
        scheduled.append(replace(e,available_at=at))
    return scheduled,dict(skips)


def _closed(trace):
    return {x['id']:x['pnl'] for x in trace if x['outcome']=='CLOSED'}


def _performance(trace):
    pnl = list(_closed(trace).values())
    return dict(n=len(trace),closed=len(pnl),wins=sum(x>0 for x in pnl),pnl=round(sum(pnl),4),
                median_pnl=round(median(pnl),4) if pnl else None,
                ex_best=round(sum(pnl)-max(pnl),4) if pnl else None,
                stop_pending=sum(x.get('stop_pending_seen',False) for x in trace),
                exits=dict(Counter(x['exit_reason'] for x in trace if x.get('exit_reason'))),
                gates=dict(Counter(x['outcome'] for x in trace)))


def _compare(base,changed):
    a,b = _closed(base),_closed(changed)
    common = sorted(a.keys() & b.keys())
    delta = [b[k]-a[k] for k in common]
    return dict(net_delta=round(sum(b.values())-sum(a.values()),4),paired=len(common),
                paired_delta=round(sum(delta),4),improved=sum(v>1e-9 for v in delta),worse=sum(v< -1e-9 for v in delta),
                dropped=len(a)-len(common),dropped_pnl=round(sum(a[k] for k in sorted(a.keys()-b.keys())),4),
                added=len(b)-len(common),added_pnl=round(sum(b[k] for k in sorted(b.keys()-a.keys())),4))


def _coverage(trace,index):
    """Post-hoc data-quality audit, never used to select fills or free capital."""
    gaps=[]
    for x in trace:
        if x['outcome']!='CLOSED':
            continue
        idx=index[x['ticker'],'intraday']
        for t in _rth_bar_starts(x['entry_at'],x['exit_bar_start']):
            i=bisect_left(idx.rth_starts,t)
            if (i==len(idx.rth_starts) or idx.rth_starts[i]!=t or idx.rth_bars[i].end!=t+STEP
                    or idx.rth_bars[i].volume<=0):
                gaps.append(x['pnl'])
                break
    total=sum(_closed(trace).values())
    return dict(closed_with_gaps=len(gaps),gap_pnl=round(sum(gaps),4),
                complete_path_pnl=round(total-sum(gaps),4))


def _opening_drift(events,index):
    """Underlying returns after the opening signal, before any account gate."""
    groups={}
    for label in ('premarket','overnight','outside'):
        sample=[e for e in events if _cohort(e) in (('premarket','overnight') if label=='outside' else (label,))]
        rows=[]
        for e in sample:
            opening=get_execution_window(_day(e.available_at)).market_open_utc
            if e.available_at!=opening+STEP:
                continue
            idx=index[CATALOG[e.underlying][0].reference,'intraday']
            i=bisect_left(idx.rth_starts,opening)
            bars=idx.rth_bars[i:i+12]
            if len(bars)!=12 or any(b.start!=opening+j*STEP or b.end!=b.start+STEP or b.volume<=0
                                    for j,b in enumerate(bars)):
                continue
            side=1 if e.direction=='LONG' else -1
            first=bars[0].close
            rows.append([100*side*(first/bars[0].open-1),
                         *(100*side*(bars[k-1].close/first-1) for k in (3,6,12))])
        measures={}
        for i,key in enumerate(('open_to_0935','to_0945','to_1000','to_1030')):
            values=[r[i] for r in rows]
            measures[key]=dict(mean_pct=round(mean(values),4) if values else None,
                               median_pct=round(median(values),4) if values else None,
                               negative=sum(x<0 for x in values))
        aligned=[r for r in rows if r[0]>0]
        groups[label]=dict(n=len(sample),complete=len(rows),aligned_open=len(aligned),
                           reversed_to_1000=sum(r[2]<0 for r in aligned),measures=measures)
    return groups


def _inverse_map():
    return {spec.ticker:symbol for symbol in INVERSE for spec in CATALOG[symbol] if spec.leverage==-1}


def _run(events,data,cfg,forbidden,*,timing='baseline',latency=15,eligibility='proxy',buffer=None,spread=10.,exclude=False):
    rows,skips = _schedule(events,data,cfg,timing,latency,eligibility)
    inverse = _inverse_map()
    if exclude:
        skips['excluded_inverse']=sum(e.ticker in inverse for e in rows)
        rows=[e for e in rows if e.ticker not in inverse]
    trace=[]
    buffers={k:buffer for k in inverse} if buffer is not None else {}
    result=_replay(rows,data.bars,cfg,latency,True,forbidden,indexed=data.index,trace=trace,
                   buffer_by_ticker=buffers,spread_bps=spread)
    if len(events)!=len(trace)+sum(skips.values()):
        raise ValueError('STUDY_ACCOUNTING_MISMATCH')
    return result,trace,skips


def _timings(events,data,cfg,forbidden,**options):
    ids={e.id:_cohort(e) for e in events}
    groups={k:{key for key,cohort in ids.items() if k==cohort} for k in ('rth','premarket','overnight')}
    groups['outside'] = groups['premarket'] | groups['overnight']
    runs={}
    def select(trace,group):
        return [x for x in trace if x['id'] in groups[group]]
    for timing in TIMINGS:
        result,trace,skips=_run(events,data,cfg,forbidden,timing=timing,**options)
        if timing=='baseline':
            baseline=trace
        runs[timing]=dict(events=len(ids),skipped=skips,metrics=result,**_coverage(trace,data.index),
            composition={k:_performance(select(trace,k)) for k in groups},change=_compare(baseline,trace),
            outside_change=_compare(select(baseline,'outside'),select(trace,'outside')))
    return runs


def _buffer_study(events,data,cfg,forbidden):
    mapping=_inverse_map()
    focus=[e for e in events if e.ticker in mapping]
    buffers=(cfg.decision.stop_limit_buffer_pct,cfg.decision.stop_limit_buffer_pct/2)
    result={}
    for label,buffer,exclude in [('fixed',buffers[0],False),('half_1x',buffers[1],False),('exclude_1x',None,True)]:
        stats,trace,skips=_run(events,data,cfg,forbidden,buffer=buffer,exclude=exclude)
        if label=='fixed':
            baseline=trace
        sub=[x for x in trace if x['ticker'] in mapping]
        result[label]=dict(metrics=stats,skipped=skips,inverse=_performance(sub),change=_compare(baseline,trace),
                           **_coverage(trace,data.index),inverse_coverage=_coverage(sub,data.index),
                           by_underlying={s:_performance([x for x in sub if x['ticker']==t]) for t,s in mapping.items()})
    # Isolate the mathematical gate on the same decisions, before portfolio,
    # priced-in and liquidity checks. Use cent rounding and the observed close.
    gates={}
    for spread in (5.,10.,20.,35.):
        for buffer in buffers:
            values=[]
            for e in focus:
                at=max(e.available_at,e.published_at+timedelta(minutes=15))
                ref=data.index[e.underlying,'intraday'].latest(at)
                etf=data.index[e.ticker,'intraday'].latest(at)
                if not ref or not etf or at-min(ref.end,etf.end)>timedelta(minutes=7):
                    continue
                levels=compute_leveraged_etf_levels(entry=round(etf.close*(1+2*cfg.backtest.slippage_bps/10000),2),
                    underlying_price=ref.close,direction='SHORT',leverage=-1,spread_bps=spread,
                    slippage_bps=cfg.backtest.slippage_bps,underlying_tp_pct=cfg.decision.underlying_take_profit_pct,
                    underlying_sl_pct=cfg.decision.underlying_stop_loss_pct,stop_limit_buffer_pct=buffer,
                    stop_order_type=cfg.execution.stop_order_type)
                if levels:
                    values.append(levels[3])
            gates[f'{spread:g}bps_buffer_{buffer:g}']=dict(eligible=len(values),
                passed=sum(v+1e-9>=cfg.decision.min_rr_ratio for v in values),
                median_rr=round(median(values),4) if values else None)
    return dict(runs=result,gate_only=gates)


def _purged_halves(events,data,cfg):
    # Remove signals whose full allowed holding window could overlap the split
    # or dataset end. No outcome or fill information enters this selection.
    split=data.start+(data.end-data.start)/2
    parts={'first':[],'second':[]}
    for e in events:
        d=_day(e.available_at)
        n=min(e.hold_days,cfg.decision.max_hold_trading_days)
        close=get_session_close_utc(nth_nyse_trading_day_after(d,n-1) if n>1 else d)
        if close<=split:
            parts['first'].append(e)
        elif e.published_at>=split and close<=data.end:
            parts['second'].append(e)
    return parts


def _jackknife(events,data,cfg,forbidden,key):
    """Re-run the account excluding each decision day or underlying in turn."""
    samples={k:[] for k in (*TIMINGS[1:],'half_1x','exclude_1x')}
    for group in sorted({key(e) for e in events}):
        rows=[e for e in events if key(e)!=group]
        def net(**options):
            return _run(rows,data,cfg,forbidden,**options)[0]['net_pnl_usd']
        base=net()
        for timing in TIMINGS[1:]:
            samples[timing].append(net(timing=timing)-base)
        samples['half_1x'].append(net(buffer=cfg.decision.stop_limit_buffer_pct/2)-base)
        samples['exclude_1x'].append(net(exclude=True)-base)
    return {k:dict(n=len(v),positive=sum(x>1e-9 for x in v),lo=round(min(v),4),hi=round(max(v),4))
            for k,v in samples.items() if v}


def run_study(directory,cfg,forbidden):
    if cfg.mode!='paper':
        raise ValueError('PAPER_STUDY_ONLY')
    forbidden=frozenset(forbidden)
    data=load_frozen_replay(directory)
    official,_=build_causal_replay_events(load_catalysts(Path(directory)/'catalysts.jsonl'),data.bars,data.end,
        min_move_pct=data.base['min_move_pct'],forbidden=forbidden)
    if official!=data.official or sorted(forbidden)!=sorted(data.manifest.get('forbidden',())):
        raise ValueError('EXPORT_OR_UNIVERSE_MISMATCH')
    events=list(_combine_events(data.official+data.wire))
    if len({e.id for e in events})!=len(events):
        raise ValueError('DUPLICATE_EVENT_ID')
    def sample(rows):
        return dict(events=len(rows),timings=_timings(rows,data,cfg,forbidden),inverse=_buffer_study(rows,data,cfg,forbidden))
    groups={'rth':[e for e in events if rth(e.published_at)],'outside':[e for e in events if not rth(e.published_at)]}
    assumptions=dict(latency_minutes=15,spread_bps=10,slippage_bps=cfg.backtest.slippage_bps,
        fee_usd=cfg.backtest.fees_per_order_usd,shares=cfg.risk.default_shares,budget_usd=cfg.risk.budget_usd,
        take_profit_pct=cfg.decision.underlying_take_profit_pct,stop_loss_pct=cfg.decision.underlying_stop_loss_pct,
        stop_type=cfg.execution.stop_order_type,buffer_pct=cfg.decision.stop_limit_buffer_pct,
        min_rr=cfg.decision.min_rr_ratio,priced_in=cfg.decision.priced_in_veto_threshold,
        min_move_pct=data.base['min_move_pct'],wire_min_move_pct=data.manifest.get('min_move_pct',.15))
    return dict(strict_pit=False,disclosure=_SNAPSHOT_DISCLOSURE,start=data.start.isoformat(),end=data.end.isoformat(),
        assumptions=assumptions,
        sessions=data.days,bars=sum(map(len,data.bars.values())),counts=dict(Counter(map(_cohort,events))),
        opening_drift=_opening_drift(events,data.index),combined=sample(events),
        isolated={k:_timings(rows,data,cfg,forbidden) for k,rows in groups.items()},
        halves={k:sample(rows) for k,rows in _purged_halves(events,data,cfg).items()},
        eligibility={k:_timings(events,data,cfg,forbidden,eligibility=k) for k in ('pool','direct')},
        other_latency={str(n):_timings(events,data,cfg,forbidden,latency=n) for n in (5,60)},
        leave_one_day_out=_jackknife(events,data,cfg,forbidden,lambda e:_day(e.available_at)),
        leave_one_underlying_out=_jackknife(events,data,cfg,forbidden,lambda e:e.underlying))


def main():
    import argparse
    from ..config import load_config
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('export',type=Path)
    args=parser.parse_args()
    # Deliberately ignore active overrides and skip .env for a reproducible comparison.
    forbidden=get_forbidden_dual_etf_tickers(load_config('config.yaml',env_path='/dev/null'))
    report=run_study(args.export,load_ai_event_config(),forbidden)
    print(json.dumps(report,sort_keys=True,allow_nan=False))


if __name__=='__main__':
    main()
