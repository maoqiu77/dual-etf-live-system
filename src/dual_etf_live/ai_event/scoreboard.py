"""Forward-only research ledger. Never submits orders or invokes a model."""
from datetime import timedelta
from functools import lru_cache
from statistics import mean

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day, nth_nyse_trading_day_after
from .config import AiEventConfig
from .dedup_filter import rth
from .etf_universe import CATALOG, select_etf_candidates
from .technical import calc_atr, intraday_rvol
from .models import utcstamp

STEP = timedelta(minutes=5)


def make_watchlist_outcome(item, *, trigger_kind, trigger_event_id, recorded_at, legacy_would_stall=False,
                           veto_reason='', plan_action='', from_direction='NONE', event_kind=''):
    sym = item['underlying']
    ref = CATALOG[sym][0].reference if sym in CATALOG else sym
    row = {k:item.get(k) for k in ('underlying','direction','confidence','hold_days','event_title','event_time','source_org','source_url')}
    return dict(row, from_direction=from_direction,event_kind=event_kind or item.get('kind') or 'other', id=f'sig:{trigger_kind}:{trigger_event_id}:{sym}', kind='WATCHLIST', source_kind=trigger_kind,
                reference_symbol=ref, in_catalog=sym in CATALOG, recorded_at=utcstamp(recorded_at).isoformat(),
                eval_metric='RAW_RETURN' if ref=='SPY' else 'SPY_EXCESS', legacy_would_stall=legacy_would_stall,
                veto_reason=veto_reason, plan_action=plan_action, settled_t3=False, settled_t1=False)


def make_plan_veto_outcome(cluster,underlying,direction,veto_reason,created_at,*,source_kind='INTRADAY',legacy_would_stall=False,
                           from_direction='NONE',event_kind=''):
    row = make_watchlist_outcome(dict(underlying=underlying,direction=direction,event_title=cluster.headline),
        trigger_kind=source_kind,trigger_event_id=cluster.id,recorded_at=created_at,legacy_would_stall=legacy_would_stall,
        veto_reason=veto_reason,plan_action='WATCH',from_direction=from_direction,
        event_kind=event_kind or getattr(cluster,'kind','other'))
    row['event_time'] = min((e.published_at for e in getattr(cluster,'evidence',()) if e.published_at),default=None)
    if row['event_time']:
        row['event_time'] = row['event_time'].isoformat()
    return dict(row,id=f'veto:{cluster.id}:{underlying}',kind='PLAN_VETO')


def make_reversal_exit_outcome(position,actual_exit_price,actual_pnl,closed_at):
    original = {'original_'+k:position[k] for k in ('target','stop','stop_limit','stop_order_type','exit_deadline')}
    at = utcstamp(closed_at).isoformat()
    return dict(original,id='rev:'+position['event_id'],kind='REVERSAL_EXIT',source_kind='PAPER',recorded_at=at,
                closed_at=at,underlying=position['underlying'],ticker=position['ticker'],qty=position['qty'],entry=position['entry'],
                direction='LONG' if position['leverage']>0 else 'SHORT',actual_exit_price=actual_exit_price,
                actual_pnl=actual_pnl,stop_triggered=position.get('stop_triggered',False),settled_t3=False)


def anchor(t):
    day = t.astimezone(TZ_ET).date()
    if is_nyse_trading_day(day):
        opening = get_execution_window(day).market_open_utc
        if t<opening:
            return opening+STEP,'close'
        start = opening + ((t-opening)//STEP)*STEP
        if start<t:
            start += STEP
        if start<get_session_close_utc(day):
            return start,'open'
    return get_execution_window(nth_nyse_trading_day_after(day,1)).market_open_utc+STEP,'close'


def score_row(row,prices,now,*,cfg=None,forbidden=()):
    """prices(symbol, intraday) indexes completed bars by end timestamp."""
    at,field = anchor(utcstamp(row['recorded_at']))
    end = at+STEP if field=='open' else at
    if end>now:
        return
    ref = row['reference_symbol']
    day = at.astimezone(TZ_ET).date()
    def pair(t,intra,attr='close'):
        a,b = (prices(s,intra).get(t) for s in (ref,'SPY'))
        if not a or not b or min(a.volume,b.volume)<=0:
            return None
        return getattr(a,attr),getattr(b,attr)
    if not row.get('anchor_at'):
        base = pair(end,True,field)
        if not base:
            return
        row.update(anchor_at=at.isoformat(),base_price=base[0],spy_base_price=base[1])
    targets = {'t0':get_session_close_utc(day)}
    if at+6*STEP<=targets['t0']:
        targets['30m'] = at+6*STEP
    for n in (1,2,3):
        targets[f't{n}'] = get_session_close_utc(nth_nyse_trading_day_after(day,n))
    for key,t in targets.items():
        if t>now or row.get('settled_'+key):
            continue
        values = pair(t,key=='30m')
        if not values:
            continue
        raw = 100*(values[0]/row['base_price']-1)
        excess = None if ref=='SPY' else raw-100*(values[1]/row['spy_base_price']-1)
        row['ret_'+key+'_pct'] = round(raw,4)
        row['excess_'+key+'_pct'] = None if excess is None else round(excess,4)
        row['settled_'+key] = True
        if row['direction'] in ('LONG','SHORT'):
            side = 1 if row['direction']=='LONG' else -1
            value = round(side*(raw if excess is None else excess),4)
            row['directional_score_'+key+'_pct'] = value
            row['hit_'+key] = value>0
            if row['kind']=='PLAN_VETO':
                row['veto_saved_'+key] = side*raw<0

    if row['source_kind']!='PIT':
        cfg = cfg or AiEventConfig()
        cutoff = min(now,targets['t3'])
        bars = sorted((b for b in prices(ref,True).values() if b.end<=cutoff and b.volume>0),key=lambda b:b.start)
        daily = [b for b in prices(ref,False).values() if b.end<=at]
        review = _compute_reaction_and_path(row,bars,daily,cutoff,cfg)
        if row['direction'] in ('LONG','SHORT'):
            _simulate_timing_variants(row,review,bars,prices,cutoff,cfg,forbidden)
        row['postmortem'] = review


def replay_hold(row,bars,cfg,now):
    deadline = utcstamp(row['original_exit_deadline'])
    closed = utcstamp(row['closed_at'])
    slip = cfg.backtest.slippage_bps/10000
    stop,limit = row['original_stop'],row['original_stop_limit']
    pending = row['stop_triggered']
    # OHLC cannot identify tick order; stop first, never infer a gap recovery within a bar.
    for bar in sorted(bars,key=lambda b:b.start):
        if bar.start<closed or bar.end>now or not rth(bar.start) or not bar.volume:
            continue
        if bar.start>deadline:
            return
        if bar.start==deadline:
            why,price = 'TIME_EXIT',bar.open*(1-slip)
        elif pending or bar.low<=stop:
            bid = bar.open if pending else min(stop,bar.open)
            if row['original_stop_order_type']=='STOP':
                why,price = 'STOP',bid*(1-slip)
            elif bid*(1-slip)>=limit and (pending or bar.low>=limit):
                why,price = 'STOP_LIMIT',bid*(1-slip)
            else:
                pending = True
                continue
        elif bar.high>=row['original_target']:
            why,price = 'TAKE_PROFIT',row['original_target']
        else:
            continue
        pnl = round((price-row['entry'])*row['qty']-2*cfg.backtest.fees_per_order_usd,4)
        row.update(hold_exit_reason=why,hold_exit_price=round(price,4),hold_pnl=pnl,
                   saved_pnl_usd=round(row['actual_pnl']-pnl,4),settled_t3=True)
        return


def settle_signal_outcomes(store,market,now,*,cfg=None,max_items=40,forbidden=()):
    @lru_cache(None)
    def prices(sym,intra):
        try:
            return {b.end:b for b in market.bars(sym,now,intraday=intra) if b.end<=now}
        except Exception:
            return {}
    count = 0
    for row in store.pending_signal_outcomes(max_items):
        if row['kind']=='REVERSAL_EXIT':
            if now>=utcstamp(row['original_exit_deadline']):
                replay_hold(row,prices(row['ticker'],True).values(),cfg or AiEventConfig(),now)
        else:
            score_row(row,prices,now,cfg=cfg,forbidden=forbidden)
        if not row['settled_t3'] and now-utcstamp(row['recorded_at'])>timedelta(days=15):
            row['missing_data'] = True
        count += int(row['settled_t3'])
        store.update_signal_outcome(row['id'],row,settled_t3=int(row['settled_t3'] or row.get('missing_data',False)))
    return count


def average(values,scale=1):
    return round(mean(values)*scale,4) if values else None


def metrics(rows):
    result = dict(count=len(rows))
    for key in ('t1','t3'):
        scores = [r['directional_score_'+key+'_pct'] for r in rows if 'hit_'+key in r]
        result[key+'_n'] = len(scores)
        result[key+'_avg'] = average(scores)
        result[key+'_hit'] = average([s>0 for s in scores],100)
        result[key+'_raw'] = average([r['ret_'+key+'_pct'] for r in rows if r.get('settled_'+key) and 'ret_'+key+'_pct' in r])
    return result


def build_scoreboard_summary(rows):
    signals = [r for r in rows if r['kind']=='WATCHLIST']
    directional = [r for r in signals if r['direction']!='WATCH']
    veto = [r for r in rows if r['kind']=='PLAN_VETO']
    rev = [r for r in rows if r['kind']=='REVERSAL_EXIT']
    rescued = [r for r in directional if r['legacy_would_stall']]
    groups = {k:[r for r in directional if r['source_kind']==k] for k in ('PREMARKET','INTRADAY')}
    groups.update(LEGACY_RESCUED=rescued,WATCH_CONTROL=[r for r in signals if r['direction']=='WATCH'],PLAN_VETO=veto,REVERSAL_EXIT=rev)
    saves = [r['saved_pnl_usd'] for r in rev if 'saved_pnl_usd' in r]
    avoided = [r['veto_saved_t3'] for r in veto if 'veto_saved_t3' in r]
    summary = dict(metrics(directional),total_signals=len(signals),legacy_rescued_count=len(rescued),veto_count=len(veto),
                   veto_settled_count=len(avoided),veto_saved_rate_pct=average(avoided,100),reversal_count=len(rev),
                   reversal_settled_count=len(saves),reversal_saved_pnl_usd=round(sum(saves),4) if saves else None)
    reviews = [r for r in directional+veto if r.get('postmortem')]
    # Veto cards are separate diagnostics; do not double count a watchlist thesis.
    studies = [r for r in directional if r.get('postmortem')]
    modes,timings = [],[]
    for key in REGIMES:
        sample = [r for r in studies if r['postmortem'].get('reaction_regime')==key]
        paths = [r['postmortem'] for r in sample if r.get('settled_t3') and r['postmortem'].get('mfe_pct') is not None]
        modes.append(dict(metrics(sample),key=key,avg_mfe_pct=average([p['mfe_pct'] for p in paths]),
                          avg_mae_pct=average([p['mae_pct'] for p in paths]),
                          stopped_before_working_count=sum(p['stopped_before_working'] for p in paths)))
    for key in TIMINGS:
        variants = [r['postmortem']['variants'][key] for r in studies]
        done = [v for v in variants if v['status']=='CLOSED']
        timings.append(dict(key=key,triggered_count=sum(v['triggered'] for v in variants),closed_count=len(done),
            win_rate_pct=average([v['pnl_usd']>0 for v in done],100),avg_ret_pct=average([v['ret_pct'] for v in done]),
            total_pnl_usd=round(sum(v['pnl_usd'] for v in done),4) if done else None,
            avg_mae_pct=average([v['mae_pct'] for v in done if v['mae_pct'] is not None]),
            stopped_before_working_count=sum(v['stopped_before_working'] for v in done)))
    summary['no_trade_best_count'] = sum(r['postmortem']['best_timing']=='NO_TRADE' for r in studies)
    return dict(by_regime=modes,by_timing=timings,reviews=sorted(reviews,key=lambda r:r['recorded_at'],reverse=True)[:30],
                summary=summary,cohorts=[dict(metrics(v),key=k) for k,v in groups.items()],
                outcomes=sorted(rows,key=lambda r:r['recorded_at'],reverse=True)[:50])


REGIMES = ('EXHAUSTION','DIVERGENCE','WAIT_AND_SEE','DRIFT_CONFIRMED')
TIMINGS = ('A_IMMEDIATE','B_DELAY_15M','C_NEXT_OPEN','D_RANGE_BREAK')


def _regime(side,pre,move,total,aligned,rvol):
    if not side:
        return 'WATCH_NEUTRAL'
    pre,move,total = side*pre,side*move,side*total
    if pre<=-.45 or total<=-.45 or (move<=-.35 and aligned is False):
        return 'DIVERGENCE'
    if pre>=.75 or total>=.90:
        return 'EXHAUSTION'
    if .25<=total<.90 and move>=.15 and aligned is not False and (rvol is None or rvol>=1.15):
        return 'DRIFT_CONFIRMED'
    return 'WAIT_AND_SEE'


def _path(bars,base,side,sl,tp,recoveries=()):
    best = worst = 0.
    first_stop = None
    recovered = False
    for b in bars:
        low,high = sorted(side*100*(price/base-1) for price in (b.low,b.high))
        if first_stop and high>=tp:
            recovered = True
        if first_stop is None and best<tp and low<=-sl:
            first_stop = b.end
        best,worst = max(best,high),min(worst,low)
    if first_stop and any(t>first_stop and r>=1.5 for t,r in recoveries):
        recovered = True
    return dict(mfe_pct=round(best,4) if bars else None,mae_pct=round(worst,4) if bars else None,
                stopped_before_working=recovered)


def _compute_reaction_and_path(row,bars,daily,now,cfg):
    at,base = utcstamp(row['anchor_at']),row['base_price']
    day = at.astimezone(TZ_ET).date()
    side = {'LONG':1,'SHORT':-1}.get(row['direction'],0)
    before = min(at,utcstamp(row.get('event_time') or row['recorded_at']))
    pre = next((b for b in reversed(bars) if b.end<=before),None)
    if not pre:
        pre = max((b for b in daily if b.end<=before),key=lambda b:b.end,default=None)
    atr = calc_atr(daily,at) or None
    prior = 100*(base/pre.close-1) if pre else None
    pre_atr = (base-pre.close)/atr if atr and pre else None
    result = dict(atr14=atr,pre_move_pct=round(prior,4) if pre else None,
                  pre_move_atr=round(pre_atr,4) if pre_atr is not None else None,reaction_regime=None)
    path = [b for b in bars if b.start>=at and b.end<=now and rth(b.start)]
    if side:
        recoveries = [(get_session_close_utc(nth_nyse_trading_day_after(day,n)),side*row[f'ret_t{n}_pct'])
                      for n in (1,3) if row.get(f'settled_t{n}')]
        result.update(_path(path,base,side,cfg.decision.underlying_stop_loss_pct,cfg.decision.underlying_take_profit_pct,recoveries))
    end = min(at+6*STEP,get_session_close_utc(day))
    window = [b for b in path if b.end<=end]
    if now<end or not window or len(window)*STEP!=end-at:
        return result
    close = window[-1].close
    move = 100*(close/base-1)
    move_atr = (close-base)/atr if atr else None
    total = (close-pre.close)/atr if atr and pre else move_atr
    history = [b for b in bars if b.end<=end]
    rv = intraday_rvol(history,end)
    session = [b for b in history if b.start>=get_execution_window(day).market_open_utc and rth(b.start)]
    volume = sum(b.volume for b in session)
    vwap = sum((b.high+b.low+b.close)*b.volume/3 for b in session)/volume if volume else None
    aligned = side*(close-vwap)>=0 if side and vwap else None
    regime = _regime(side,pre_atr if pre_atr is not None else (prior or 0)/1.5,
                     move_atr if atr else move/1.5,total if atr else ((prior or 0)+move)/1.5,aligned,rv)
    return dict(result,reaction_regime=regime,event_range_low=min(b.low for b in window),event_range_high=max(b.high for b in window),
                window_minutes=len(window)*5,move_30m_pct=round(move,4),move_30m_atr=round(move_atr,4) if atr else None,
                total_initial_atr=round(total,4) if atr else None,rvol_30m=round(rv,3) if rv is not None else None,vwap_aligned=aligned)


def _variant(row,at,field,ref_bars,etf,prices,now,cfg):
    day = at.astimezone(TZ_ET).date()
    days = min(row.get('hold_days') or cfg.decision.max_hold_trading_days,cfg.decision.max_hold_trading_days)
    last = nth_nyse_trading_day_after(day,days-1) if days>1 else day
    deadline = get_session_close_utc(last)-3*STEP
    entry_end = at+STEP if field=='open' else at
    if entry_end>now:
        return dict(status='PENDING',triggered=False)
    if at>=deadline:
        return dict(status='NOT_TRIGGERED',triggered=False,pnl_usd=0.,ret_pct=0.)
    ticker,side,scale = row['reference_symbol'],1 if row['direction']=='LONG' else -1,1
    bars = ref_bars
    if etf:
        cand = prices(etf.ticker,True)
        if entry_end in cand and cand[entry_end].volume>0:
            bars = sorted((b for b in cand.values() if b.end<=now and b.volume>0),key=lambda b:b.start)
            ticker,side,scale = etf.ticker,1,abs(etf.leverage)
    entry = next((b for b in bars if b.end==entry_end),None)
    if not entry:
        return dict(status='MISSING_DATA',triggered=False)
    slip = cfg.backtest.slippage_bps/10000
    paid = getattr(entry,field)*(1+side*slip)
    tp,sl = cfg.decision.underlying_take_profit_pct*scale,cfg.decision.underlying_stop_loss_pct*scale
    target,stop = paid*(1+side*tp/100),paid*(1-side*sl/100)
    limit = stop*(1-side*cfg.decision.stop_limit_buffer_pct/100)
    path = [b for b in bars if at<=b.start<=deadline and rth(b.start)]
    v = dict(status='PENDING',triggered=True,ticker=ticker,is_etf=ticker!=row['reference_symbol'],entry_at=at.isoformat(),
             entry_price=round(paid,4),deadline=deadline.isoformat(),leverage=scale*(1 if row['direction']=='LONG' else -1))
    pending = False
    for i,b in enumerate(path):
        bad,good = (b.low,b.high) if side==1 else (b.high,b.low)
        when = b.end
        if b.start==deadline:
            why,price,when = 'TIME_EXIT',b.open*(1-side*slip),b.start
        elif pending or side*(bad-stop)<=0:
            px = b.open if pending or side*(b.open-stop)<0 else stop
            price = px*(1-side*slip)
            why = cfg.execution.stop_order_type
            if why=='STOP_LIMIT' and (side*(price-limit)<0 or (not pending and side*(bad-limit)<0)):
                pending = True
                continue
        elif b.start!=at and side*(good-target)>=0:
            why,price = 'TAKE_PROFIT',target
        else:
            continue
        pnl = side*(price-paid)-2*cfg.backtest.fees_per_order_usd
        observed = path[:i if why=='TIME_EXIT' else i+1]
        v.update(_path(observed,paid,side,sl,tp))
        v.update(status='CLOSED',exit_reason=why,exit_at=when.isoformat(),exit_price=round(price,4),
                 ret_pct=round(100*pnl/paid,4),pnl_usd=round(pnl,4),
                 stopped_before_working=why.startswith('STOP') and any(side*(x.close/paid-1)>=.015*scale or
                    side*((x.high if side==1 else x.low)/paid-1)>=tp/100 for x in path[i+1:]))
        return v
    if now>=deadline+STEP:
        v['status']='MISSING_DATA'
    return v


def _simulate_timing_variants(row,review,bars,prices,now,cfg,forbidden):
    at,field = anchor(utcstamp(row['recorded_at']))
    day = at.astimezone(TZ_ET).date()
    tomorrow = nth_nyse_trading_day_after(day,1)
    cutoff = get_session_close_utc(tomorrow)-4*STEP
    candidates = select_etf_candidates(row['underlying'],row['direction'],forbidden)
    etf = candidates[0] if candidates else None
    def simulate(t,attr):
        return _variant(row,t,attr,bars,etf,prices,now,cfg)
    def waiting(expired):
        return (dict(status='NOT_TRIGGERED',triggered=False,pnl_usd=0.,ret_pct=0.) if expired
                else dict(status='PENDING',triggered=False))
    path = [b for b in bars if b.start>=at and b.end<=now and rth(b.start)]
    stop = get_session_close_utc(day)-4*STEP
    delay = next((b.start for b in path if at+3*STEP<=b.start<stop),None)
    variants = dict(A_IMMEDIATE=simulate(at,field),B_DELAY_15M=simulate(delay,'open') if delay else waiting(now>=stop),
                    C_NEXT_OPEN=simulate(get_execution_window(tomorrow).market_open_utc+STEP,'close'))
    breakout = None
    if 'event_range_high' in review:
        for b in path:
            if b.start<at+6*STEP or b.end>cutoff:
                continue
            if (b.close>review['event_range_high'] if row['direction']=='LONG' else b.close<review['event_range_low']):
                breakout = b.end
                break
    nxt = next((b.start for b in path if breakout and breakout<=b.start<=cutoff),None)
    variants['D_RANGE_BREAK'] = simulate(nxt,'open') if nxt else waiting(now>=cutoff+STEP)
    if now>=cutoff+STEP and 'event_range_high' not in review:
        variants['D_RANGE_BREAK'] = dict(status='MISSING_DATA',triggered=False)
    closed = {k:v['pnl_usd'] for k,v in variants.items() if v['status']=='CLOSED'}
    best = None
    if closed and all(v['status'] in ('CLOSED','NOT_TRIGGERED') for v in variants.values()):
        best = max(closed,key=closed.get) if max(closed.values())>0 else 'NO_TRADE'
    review.update(variants=variants,best_timing=best)
