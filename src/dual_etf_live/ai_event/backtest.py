"""PIT replay of timestamped catalyst hypotheses and actual ETF OHLCV.

The demo is deliberately synthetic. External replay is a reduced execution
experiment, not a reconstruction of LLM output or full production performance.
"""
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

from ..calendar_utils import TZ_ET, get_session_close_utc, get_execution_window, nth_nyse_trading_day_after
from .bar_sim import step_position_bar
from .decision import compute_leveraged_etf_levels
from .dedup_filter import rth, rth_elapsed_minutes
from .etf_universe import CATALOG, select_etf_candidates
from .models import BacktestSummary, utcstamp
from .priced_in import assess_priced_in
from .technical import Bar, calc_atr


@dataclass(frozen=True)
class ReplayEvent:
    id: str
    published_at: datetime
    available_at: datetime
    underlying: str
    direction: str
    ticker: str
    hold_days: int = 1
    exit_deadline: datetime | None = None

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
                result.append(ReplayEvent(**{**row,'published_at':utcstamp(row['published_at']),'available_at':utcstamp(row['available_at']),
                                             'exit_deadline':utcstamp(row['exit_deadline']) if row.get('exit_deadline') else None}))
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
        publication=utcstamp(c['first_published_at']) if c.get('first_published_at') else min(timestamps,default=None)
        at,deadline = utcstamp(p['created_at']),utcstamp(p['exit_deadline'])
        if publication is not None and publication<=at<deadline:
            days = _inclusive_trading_days(at.astimezone(TZ_ET).date(),deadline.astimezone(TZ_ET).date())
            result.append(ReplayEvent(c['id'],publication,at,p['underlying'],p['direction'],p['ticker'],days,deadline))
    return result


def _inclusive_trading_days(start,end):
    return 1+sum(nth_nyse_trading_day_after(start,n)<=end for n in (1,2))


@dataclass(frozen=True)
class _BarIndex:
    bars: tuple=()
    ends: tuple=()
    rth_bars: tuple=()
    rth_starts: tuple=()

    def latest(self, cutoff):
        end = bisect_right(self.ends,cutoff)
        return self.bars[end-1] if end else None

    def atr(self, cutoff):
        end = bisect_right(self.ends,cutoff)
        return calc_atr(self.bars[max(0,end-15):end],cutoff)


_EMPTY_INDEX = _BarIndex()


def _prepare_bars(bars,symbols):
    result = {}
    for key, values in bars.items():
        sym,frame = key
        if sym not in symbols:
            continue
        ordered = tuple(sorted(values,key=lambda b:b.end))
        if any(a.end>b.start for a,b in zip(ordered,ordered[1:])):
            raise ValueError('OVERLAPPING_BARS')
        session_bars = tuple(b for b in ordered if rth(b.start)) if frame=='intraday' else ()
        result[key] = _BarIndex(ordered,tuple(b.end for b in ordered),session_bars,tuple(b.start for b in session_bars))
    return result


def _replay_symbols(events):
    return {symbol for e in events for symbol in (CATALOG[e.underlying][0].reference,e.ticker)}


@dataclass(frozen=True)
class _Exposure:
    underlying: str
    ticker: str
    reserved: float
    release_at: datetime | None


def _research_levels(cfg, atr, current, multiplier):
    if multiplier is None:
        return cfg.decision.underlying_take_profit_pct,cfg.decision.underlying_stop_loss_pct
    if type(multiplier) not in (int,float) or not math.isfinite(multiplier) or multiplier<=0:
        raise ValueError('INVALID_ATR_STOP_MULT')
    stop=min(6.,max(1.5,multiplier*atr/current*100))
    return round(2*stop,4),stop


def _replay(events,bars,cfg,delay,veto,forbidden,*,indexed=None,atr_stop_mult=None,
            trace=None,buffer_by_ticker=None,spread_bps=10.,spread_by_ticker=None,min_rr_by_leverage=None,
            buffer_by_leverage=None,ticker_override_by_event=None,leverage_by_ticker=None):
    """Simulate one account. Optional per-event diagnostics stay in memory."""
    if indexed is None:
        events = list(events)
        indexed = _prepare_bars(bars,_replay_symbols(events) | set((ticker_override_by_event or {}).values()))

    def frame(symbol,name):
        return indexed.get((symbol,name),_EMPTY_INDEX)
    qty=cfg.risk.default_shares
    trades=[]
    seen=set()
    stats=dict(events=len(events),trades=0,priced_in=0,divergence=0,unfilled=0,watch=0,unresolved=0)
    slip=cfg.backtest.slippage_bps/10000
    fee=cfg.backtest.fees_per_order_usd
    active_positions=[]
    cooldown={}
    session_underlyings={}
    filled_days=Counter()
    session_trades=Counter()
    cooldown_period=timedelta(minutes=cfg.risk.cooldown_minutes_per_ticker)
    risk_vetoes=Counter()
    level_vetoes=Counter()
    realized_closes=[]

    def veto_risk(code):
        stats['watch']+=1
        risk_vetoes[code]+=1
        observation['outcome']=code
    for event in sorted(events,key=lambda e:(max(e.available_at,e.published_at+timedelta(minutes=delay)),e.id)):
        available=max(event.available_at,event.published_at+timedelta(minutes=delay))
        ticker=(ticker_override_by_event or {}).get(event.id,event.ticker)
        if hasattr(indexed,'for_time'):
            indexed.for_time(available)
        observation=dict(id=event.id,available_at=available,ticker=ticker,outcome='INELIGIBLE')
        if trace is not None:
            trace.append(observation)
        if event.id in seen or ticker in forbidden or not rth(available):
            stats['watch']+=1
            continue
        seen.add(event.id)
        session=available.astimezone(TZ_ET).date()
        seen_underlyings=session_underlyings.setdefault(session,set())
        active_positions=[p for p in active_positions if p.release_at is None or p.release_at>available]
        if len(active_positions)>=cfg.risk.max_open_positions:
            veto_risk('POSITION_LIMIT')
            continue
        exposure_keys=(('underlying',event.underlying),('ticker',ticker))
        if (any(p.underlying==event.underlying or p.ticker==ticker for p in active_positions)
                or any(cooldown.get(key,available)<=available<cooldown.get(key,available)+cooldown_period
                       for key in exposure_keys if key in cooldown)):
            veto_risk('UNDERLYING_COOLDOWN')
            continue
        if event.underlying not in seen_underlyings and len(seen_underlyings)>=cfg.risk.max_daily_underlyings:
            veto_risk('DAILY_UNDERLYING_LIMIT')
            continue
        if session_trades[session]>=cfg.risk.max_daily_trades:
            veto_risk('DAILY_TRADE_LIMIT')
            continue
        if sum(max(0.,-pnl) for at,day,pnl in realized_closes if day==session and at<=available)>=min(
                cfg.risk.max_daily_loss_usd,cfg.risk.max_daily_loss_pct*cfg.risk.budget_usd):
            veto_risk('DAILY_LOSS_LIMIT')
            continue
        reference=CATALOG[event.underlying][0].reference
        reference_bars=frame(reference,'intraday')
        etf_bars=frame(ticker,'intraday')
        base=reference_bars.latest(event.published_at)
        current=reference_bars.latest(available)
        etf_current=etf_bars.latest(available)
        atr=frame(reference,'daily').atr(event.published_at)
        etf_atr=frame(ticker,'daily').atr(available)
        if not base or not current or not etf_current or not atr or not etf_atr or available-current.end>timedelta(minutes=7) or available-etf_current.end>timedelta(minutes=7):
            observation['outcome']='MISSING_DATA'
            stats['watch']+=1
            continue
        price=assess_priced_in(reference=base.close,current=current.close,atr14=atr,direction=event.direction,
                    delay_minutes=rth_elapsed_minutes(event.published_at,available),threshold=cfg.decision.priced_in_veto_threshold)
        observation['priced_in'] = price.score
        if price.divergence:
            observation['outcome']='DIVERGENCE'
            stats['divergence']+=1
            continue
        if price.status=='PRICED_IN' and veto:
            observation['outcome']='PRICED_IN'
            stats['priced_in']+=1
            continue
        limit=round(etf_current.close*(1+2*slip),2)
        leverage=(leverage_by_ticker or {}).get(ticker)
        if leverage is None:
            leverage=next((spec.leverage for spec in CATALOG[event.underlying] if spec.ticker==ticker),None)
        if type(leverage) is not int or abs(leverage) not in (1,2,3) or (leverage>0)!=(event.direction=='LONG'):
            raise ValueError('INVALID_RESEARCH_LEVERAGE')
        spread=(spread_by_ticker or {}).get(ticker,spread_bps)
        minimum=(min_rr_by_leverage or {}).get(abs(leverage),cfg.decision.min_rr_ratio)
        tp_pct,sl_pct=_research_levels(cfg,atr,current.close,atr_stop_mult)
        buffer=(buffer_by_ticker or {}).get(ticker,(buffer_by_leverage or {}).get(abs(leverage),cfg.decision.stop_limit_buffer_pct))

        def levels_for(entry):
            return compute_leveraged_etf_levels(entry=entry,underlying_price=current.close,direction=event.direction,
                     leverage=leverage,underlying_tp_pct=tp_pct,underlying_sl_pct=sl_pct,spread_bps=spread,
                     slippage_bps=cfg.backtest.slippage_bps,stop_limit_buffer_pct=buffer,
                     stop_order_type=cfg.execution.stop_order_type)

        levels=levels_for(limit)
        observation.update(limit=limit,rr=levels[3] if levels else None)
        if not levels or levels[3]+1e-9<minimum:
            code='RR_BELOW_MINIMUM' if levels else 'INVALID_LEVELS'
            observation['outcome']=code
            level_vetoes[code]+=1
            stats['watch']+=1
            continue
        reserved=qty*limit+fee
        if sum(p.reserved for p in active_positions)+reserved>cfg.risk.budget_usd:
            veto_risk('AI_BUDGET_LIMIT')
            continue
        tp,stop,stop_limit=levels[:3]
        session_bars=etf_bars.rth_bars
        step = timedelta(minutes=5)
        opening = get_execution_window(session).market_open_utc
        entry_start = opening + ((available-opening)//step+1)*step
        entry_date = session
        days=min(event.hold_days,cfg.decision.max_hold_trading_days)
        exit_date=entry_date if days==1 else nth_nyse_trading_day_after(entry_date,days-1)
        deadline=event.exit_deadline or (get_session_close_utc(exit_date)-timedelta(minutes=15))
        observation.update(entry_at=entry_start,outcome='UNFILLED')
        if entry_start>=min(deadline,get_session_close_utc(session)):
            stats['unfilled']+=1
            continue
        session_trades[session]+=1
        seen_underlyings.add(event.underlying)
        for key in exposure_keys:
            cooldown[key]=available
        expiry=entry_start+step
        k=bisect_left(etf_bars.rth_starts,entry_start)
        entry_bar = session_bars[k] if k<len(session_bars) and session_bars[k].start==entry_start else None
        if not entry_bar or entry_bar.volume<=0 or entry_bar.low*(1+slip)>limit:
            stats['unfilled']+=1
            active_positions.append(_Exposure(event.underlying,ticker,reserved,expiry))
            cooldown.update({key:expiry for key in exposure_keys})
            continue
        filled_days[entry_date]+=1
        paid=min(limit,entry_bar.open*(1+slip))
        observation.update(paid=paid,outcome='UNRESOLVED',stop_pending_seen=False)
        if cfg.execution.protection_style=='post_fill_oco':
            levels=levels_for(paid)
            if not levels:
                stats['unresolved']+=1
                active_positions.append(_Exposure(event.underlying,ticker,reserved,None))
                continue
            tp,stop,stop_limit=levels[:3]
        close=None
        stop_pending=False
        for i in range(k,len(session_bars)):
            bar=session_bars[i]
            if bar.volume<=0:
                continue
            entry_mode = ('BAR_OPEN' if bar.open*(1+slip)<=limit else 'INTRABAR_LIMIT') if i==k else 'PRIOR_OPEN'
            mark = step_position_bar(bar,side=1,entry_price=paid,target=tp,stop=stop,stop_limit=stop_limit,
                                     stop_order_type=cfg.execution.stop_order_type,slip=slip,deadline=deadline,
                                     stop_pending=stop_pending,entry_mode=entry_mode)
            stop_pending = mark.stop_pending
            if stop_pending:
                observation['stop_pending_seen']=True
            if mark.exited:
                # A fill uses completed OHLCV (including the volume check), so its
                # risk impact cannot be known before this bar is observable.
                close=(mark.when,mark.price,bar.end)
                break
        if close is None:
            stats['unresolved']+=1
            active_positions.append(_Exposure(event.underlying,ticker,reserved,None))
            continue
        when,sale,observable_at=close
        pnl=(sale-paid)*qty-2*fee
        observation.update(outcome='CLOSED',pnl=pnl,exit_at=when,exit_bar_start=bar.start,exit_reason=mark.reason)
        active_positions.append(_Exposure(event.underlying,ticker,reserved,observable_at))
        cooldown.update({key:observable_at for key in exposure_keys})
        realized_closes.append((observable_at,when.astimezone(TZ_ET).date(),pnl))
        trades.append((when,pnl,paid*qty,(when-entry_bar.start).total_seconds()/3600))
    trades.sort(key=lambda t:t[0])
    pnl=[p for _,p,_,_ in trades]
    stats['risk_vetoes']=dict(risk_vetoes)
    stats['level_vetoes']=dict(level_vetoes)
    gains=sum(x for x in pnl if x>0)
    losses=-sum(x for x in pnl if x<0)
    capital=peak=cfg.risk.budget_usd
    worst=0.
    for x in pnl:
        capital+=x
        peak=max(peak,capital)
        worst=min(worst,capital/peak-1)
    n=len(trades)
    return dict(stats,active_days=len(filled_days),max_daily_trades=max(filled_days.values(),default=0),filled=sum(filled_days.values()),latency_minutes=delay,trades=n,win_rate_pct=round(100*sum(x>0 for x in pnl)/n,2) if n else None,
                net_pnl_usd=round(sum(pnl),4),profit_factor=round(gains/losses,4) if losses else None,
                avg_return_pct=round(100*sum(p/c for _,p,c,_ in trades)/n,3) if n else None,
                avg_hold_hours=round(sum(h for _,_,_,h in trades)/n,3) if n else None,max_drawdown_pct=round(100*worst,3))


def run_historical_backtest(events,price_bars_by_symbol,cfg,*,dataset='USER_SUPPLIED_PIT_REPLAY',
                            latency_minutes_list=(1,5,15,60),compare_without_priced_in=True,forbidden=(),_indexed=None,atr_stop_mult=None):
    events=list(events)
    latency_minutes_list,forbidden=tuple(latency_minutes_list),frozenset(forbidden)
    index=_prepare_bars(price_bars_by_symbol,_replay_symbols(events)) if _indexed is None else _indexed
    rows=tuple(_replay(events,price_bars_by_symbol,cfg,d,True,forbidden,indexed=index,atr_stop_mult=atr_stop_mult) for d in latency_minutes_list)
    baseline=tuple(_replay(events,price_bars_by_symbol,cfg,d,False,forbidden,indexed=index,atr_stop_mult=atr_stop_mult)
                   for d in latency_minutes_list) if compare_without_priced_in else ()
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
