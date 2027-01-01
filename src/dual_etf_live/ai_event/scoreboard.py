"""Forward-only research ledger. Never submits orders or invokes a model."""
from datetime import timedelta
from functools import lru_cache
from statistics import mean

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day, nth_nyse_trading_day_after
from .config import AiEventConfig
from .dedup_filter import rth
from .etf_universe import CATALOG
from .models import utcstamp

STEP = timedelta(minutes=5)


def make_watchlist_outcome(item, *, trigger_kind, trigger_event_id, recorded_at, legacy_would_stall=False,
                           veto_reason='', plan_action=''):
    sym = item['underlying']
    ref = CATALOG[sym][0].reference if sym in CATALOG else sym
    row = {k:item.get(k) for k in ('underlying','direction','confidence','hold_days','event_title','event_time','source_org','source_url')}
    return dict(row, id=f'sig:{trigger_kind}:{trigger_event_id}:{sym}', kind='WATCHLIST', source_kind=trigger_kind,
                reference_symbol=ref, in_catalog=sym in CATALOG, recorded_at=utcstamp(recorded_at).isoformat(),
                eval_metric='RAW_RETURN' if ref=='SPY' else 'SPY_EXCESS', legacy_would_stall=legacy_would_stall,
                veto_reason=veto_reason, plan_action=plan_action, settled_t3=False, settled_t1=False)


def make_plan_veto_outcome(cluster,underlying,direction,veto_reason,created_at,*,source_kind='INTRADAY',legacy_would_stall=False):
    row = make_watchlist_outcome(dict(underlying=underlying,direction=direction,event_title=cluster.headline),
        trigger_kind=source_kind,trigger_event_id=cluster.id,recorded_at=created_at,legacy_would_stall=legacy_would_stall,
        veto_reason=veto_reason,plan_action='WATCH')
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


def score_row(row,prices,now):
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


def settle_signal_outcomes(store,market,now,*,cfg=None,max_items=40):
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
            score_row(row,prices,now)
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
    return dict(summary=summary,cohorts=[dict(metrics(v),key=k) for k,v in groups.items()],
                outcomes=sorted(rows,key=lambda r:r['recorded_at'],reverse=True)[:50])
