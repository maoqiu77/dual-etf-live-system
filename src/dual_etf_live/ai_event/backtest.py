"""PIT replay of timestamped catalyst hypotheses and actual ETF OHLCV.

The demo is deliberately synthetic. External replay is a reduced execution
experiment, not a reconstruction of LLM output or full production performance.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

from ..calendar_utils import TZ_ET, get_session_close_utc, nth_nyse_trading_day_after
from .decision import compute_leveraged_etf_levels
from .dedup_filter import rth
from .etf_universe import select_etf_candidates
from .models import BacktestSummary, utcstamp
from .priced_in import assess_priced_in
from .technical import Bar, calc_atr, completed


@dataclass(frozen=True)
class ReplayEvent:
    id: str
    published_at: datetime
    available_at: datetime
    underlying: str
    direction: str
    ticker: str
    hold_days: int = 1

    def __post_init__(self):
        if self.published_at>self.available_at or type(self.hold_days) is not int or not 1<=self.hold_days<=3:
            raise ValueError('INVALID_EVENT_TIME_OR_HOLD')
        if self.ticker not in {s.ticker for s in select_etf_candidates(self.underlying,self.direction)}:
            raise ValueError('WRONG_REPLAY_INSTRUMENT')


def load_jsonl(path, *, bars=False):
    result={} if bars else []
    with Path(path).open(encoding='utf-8') as f:
        for line in f:
            if len(line)>65536:
                raise ValueError('REPLAY_LINE_TOO_LONG')
            if not line.strip():
                continue
            row=json.loads(line)
            if bars:
                s=row.pop('symbol')
                frame=row.pop('frame')
                if frame not in ('daily','intraday'):
                    raise ValueError('UNKNOWN_BAR_FRAME')
                bar=Bar(**{**row,'start':utcstamp(row['start']),'end':utcstamp(row['end'])})
                result.setdefault((s,frame),[]).append(bar)
            else:
                result.append(ReplayEvent(**{**row,'published_at':utcstamp(row['published_at']),'available_at':utcstamp(row['available_at'])}))
    return result


def load_recorded_events(store):
    """Use recorded decision availability, not future model reconstruction."""
    with store.connect(readonly=True) as db:
        rows=db.execute('SELECT c.payload,p.payload FROM event_clusters c JOIN trade_plans p USING(id)').fetchall()
    result=[]
    for cluster,plan in rows:
        c,p=json.loads(cluster),json.loads(plan)
        if p['action']!='BUY':
            continue
        timestamps=[utcstamp(e['published_at']) for e in c['evidence'] if e['published_at'] is not None]
        if timestamps:
            result.append(ReplayEvent(c['id'],min(timestamps),utcstamp(p['created_at']),p['underlying'],p['direction'],p['ticker'],
                    min(3,max(1,1+sum((utcstamp(p['created_at'])+timedelta(days=i)).astimezone(TZ_ET).date()<utcstamp(p['exit_deadline']).astimezone(TZ_ET).date() for i in (1,2))))))
    return result


def _replay(events,bars,cfg,delay,veto,forbidden):
    from .etf_universe import CATALOG
    qty=cfg.risk.default_shares
    trades=[]
    seen=set()
    stats=dict(events=len(events),trades=0,priced_in=0,divergence=0,unfilled=0,watch=0,unresolved=0)
    slip=cfg.backtest.slippage_bps/10000
    fee=cfg.backtest.fees_per_order_usd
    busy_until=None
    session_underlyings={}
    for event in sorted(events,key=lambda e:(max(e.available_at,e.published_at+timedelta(minutes=delay)),e.id)):
        available=max(event.available_at,event.published_at+timedelta(minutes=delay))
        if (event.id in seen or event.ticker in forbidden or not rth(available)
                or busy_until is not None and available<=busy_until):
            stats['watch']+=1
            continue
        seen.add(event.id)
        session=available.astimezone(TZ_ET).date()
        seen_underlyings=session_underlyings.setdefault(session,set())
        if event.underlying not in seen_underlyings and len(seen_underlyings)>=cfg.risk.max_daily_underlyings:
            stats['watch']+=1
            continue
        reference=CATALOG[event.underlying][0].reference
        base=completed(bars.get((reference,'intraday'),()),event.published_at)
        current=completed(bars.get((reference,'intraday'),()),available)
        etf_current=completed(bars.get((event.ticker,'intraday'),()),available)
        atr=calc_atr(bars.get((reference,'daily'),()),event.published_at)
        etf_atr=calc_atr(bars.get((event.ticker,'daily'),()),available)
        if not base or not current or not etf_current or not atr or not etf_atr or available-current[-1].end>timedelta(minutes=7) or available-etf_current[-1].end>timedelta(minutes=7):
            stats['watch']+=1
            continue
        price=assess_priced_in(reference=base[-1].close,current=current[-1].close,atr14=atr,direction=event.direction,
                    delay_minutes=(available-event.published_at).total_seconds()/60,threshold=cfg.decision.priced_in_veto_threshold)
        if price.divergence:
            stats['divergence']+=1
            continue
        if price.status=='PRICED_IN' and veto:
            stats['priced_in']+=1
            continue
        limit=round(etf_current[-1].close*(1+2*slip),2)
        leverage=next(spec.leverage for spec in CATALOG[event.underlying] if spec.ticker==event.ticker)
        levels=compute_leveraged_etf_levels(entry=limit,underlying_price=current[-1].close,direction=event.direction,
                 leverage=leverage,underlying_tp_pct=cfg.decision.underlying_take_profit_pct,
                 underlying_sl_pct=cfg.decision.underlying_stop_loss_pct,spread_bps=10.,
                 slippage_bps=cfg.backtest.slippage_bps,stop_limit_buffer_pct=cfg.decision.stop_limit_buffer_pct,
                 stop_order_type=cfg.execution.stop_order_type)
        if not levels or levels[3]+1e-9<cfg.decision.min_rr_ratio or qty*limit+fee>cfg.risk.budget_usd:
            stats['watch']+=1
            continue
        tp,stop,stop_limit=levels[:3]
        future=sorted((b for b in bars.get((event.ticker,'intraday'),()) if b.start>available and rth(b.start)),key=lambda b:b.start)
        # Place limit for one full bar only. No fills at the event/decision bar.
        if not future or future[0].start-available>timedelta(minutes=7):
            stats['unfilled']+=1
            continue
        entry_bar=future[0]
        entry_date=entry_bar.start.astimezone(TZ_ET).date()
        days=min(event.hold_days,cfg.decision.max_hold_trading_days)
        exit_date=entry_date if days==1 else nth_nyse_trading_day_after(entry_date,days-1)
        deadline=get_session_close_utc(exit_date)-timedelta(minutes=15)
        if entry_bar.start>=deadline or entry_bar.volume<=0 or entry_bar.low*(1+slip)>limit:
            stats['unfilled']+=1
            continue
        seen_underlyings.add(event.underlying)
        paid=min(limit,entry_bar.open*(1+slip)) if entry_bar.open*(1+slip)<=limit else limit
        close=None
        stop_pending=False
        for bar in future:
            if bar.volume<=0:
                continue
            if bar.start>=deadline:
                close=(bar.start,bar.open*(1-slip),'time')
                break
            was_triggered=stop_pending
            if bar.low<=stop:
                stop_pending=True
            if stop_pending:
                if cfg.execution.stop_order_type=='STOP':
                    close=(bar.end,min(stop,bar.open)*(1-slip),'stop_market')
                    break
                if was_triggered and bar.open>=stop_limit or bar.open>=stop_limit and bar.low>=stop_limit:
                    close=(bar.end, max(stop_limit,min(bar.open,stop)*(1-slip)), 'stop')
                    break
                # If the path gapped through the limit, do not assume recovery within the same bar.
                if bar.start!=entry_bar.start and bar.open>=stop_limit and bar.open<=stop:
                    close=(bar.end, max(stop_limit,bar.open*(1-slip)), 'stop')
                    break
            elif bar.start!=entry_bar.start and bar.high>=tp:
                close=(bar.end,tp,'target')
                break
        if close is None:
            stats['unresolved']+=1
            busy_until=datetime.max.replace(tzinfo=timezone.utc)
            continue
        when,sale,_=close
        busy_until=when
        trades.append(((sale-paid)*qty-2*fee,paid*qty,(when-entry_bar.start).total_seconds()/3600))
    pnl=[p for p,_,_ in trades]
    gains=sum(x for x in pnl if x>0)
    losses=-sum(x for x in pnl if x<0)
    capital=peak=cfg.risk.budget_usd
    worst=0.
    for x in pnl:
        capital+=x
        peak=max(peak,capital)
        worst=min(worst,capital/peak-1)
    n=len(trades)
    return dict(stats,latency_minutes=delay,trades=n,win_rate_pct=round(100*sum(x>0 for x in pnl)/n,2) if n else None,
                net_pnl_usd=round(sum(pnl),4),profit_factor=round(gains/losses,4) if losses else None,
                avg_return_pct=round(100*sum(p/c for p,c,_ in trades)/n,3) if n else None,
                avg_hold_hours=round(sum(h for _,_,h in trades)/n,3) if n else None,max_drawdown_pct=round(100*worst,3))


def run_historical_backtest(events,price_bars_by_symbol,cfg,*,dataset='USER_SUPPLIED_PIT_REPLAY',
                            latency_minutes_list=(1,5,15,60),compare_without_priced_in=True,forbidden=()):
    events=list(events)
    rows=tuple(_replay(events,price_bars_by_symbol,cfg,d,True,forbidden) for d in latency_minutes_list)
    baseline=tuple(_replay(events,price_bars_by_symbol,cfg,d,False,forbidden) for d in latency_minutes_list) if compare_without_priced_in else ()
    return BacktestSummary(dataset,rows,tuple(dict(b,pnl_delta_with_filter=round(a['net_pnl_usd']-b['net_pnl_usd'],4))
                                             for a,b in zip(rows,baseline)))


def demo_fixture():
    # Fictitious trajectories attached to real symbol mappings solely for testability.
    events=[]
    frames={}
    for i,(underlying,reference,ticker,direction) in enumerate([
        ('SP500','SPY','SSO','LONG'),('NASDAQ100','QQQ','QID','SHORT'),('NVDA','NVDA','NVDL','LONG'),
        ('TSLA','TSLA','TSLS','SHORT'),('CRUDE_OIL','USO','UCO','LONG'),('BIOTECH','XBI','LABD','SHORT'),('ANT','ANT','ANTQ','SHORT')]):
        t=datetime(2025,2,3+i+(2 if i>=5 else 0),15,0,tzinfo=timezone.utc)
        events.append(ReplayEvent(f'fixture-{i}',t,t,underlying,direction,ticker))
        side=1 if direction=='LONG' else -1
        for sym in (reference,ticker):
            daily=[Bar(t-timedelta(days=k,hours=2),t-timedelta(days=k)+timedelta(hours=3),100,101,99,100,1000) for k in range(20,0,-1)]
            bars=[]
            for j in range(-3,74):
                start=t+timedelta(minutes=5*j)
                if sym==reference:
                    px=100+(side*min(2.6,max(0,j)*(.42 if i%2 else .04)))
                else:
                    px=100+max(0,j-5)*(.32 if i%3 else -.18)
                bars.append(Bar(start,start+timedelta(minutes=5),px,px+.14,px-.12,px,250))
            frames[sym,'daily']=daily
            frames[sym,'intraday']=bars
    return events,frames
