"""Forward-only research ledger. Never submits orders or invokes a model."""
from datetime import timedelta
from dataclasses import replace
from itertools import islice
import math
from functools import lru_cache
from statistics import mean

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day, nth_nyse_trading_day_after
from .config import AiEventConfig, _validate_config_dict
from .dedup_filter import rth
from .etf_universe import CATALOG, select_etf_candidates, normalize_underlying
from .bar_sim import step_position_bar
from .technical import calc_atr, intraday_rvol
from .models import utcstamp

STEP = timedelta(minutes=5)
SIM_VERSION = 2
TERMINAL = {'CLOSED','NOT_TRIGGERED','UNFILLED','MISSING_DATA'}
_DECISION_FIELDS = ('underlying_take_profit_pct','underlying_stop_loss_pct','stop_limit_buffer_pct','max_hold_trading_days')
_COST_FIELDS = ('slippage_bps','fees_per_order_usd')
SHADOW_PROFILES = (
    ('BASE_5_25',5.0,2.5,'STOP_LIMIT',None),
    ('CAND_3_15',3.0,1.5,'STOP_LIMIT',None),
    ('CAND_3_15_STOP',3.0,1.5,'STOP',None),
    ('CAND_ATR_1X',None,None,'STOP_LIMIT',1.0),
)
PROFILE_TIMINGS = ('A_IMMEDIATE','B_DELAY_15M')


def _mapping(value):
    return value if isinstance(value,dict) else {}


def _closed(v):
    return v.get('status')=='CLOSED' and _number(v.get('pnl_usd')) and _number(v.get('ret_pct'))


def _terminal(value):
    v = _mapping(value)
    status = v.get('status')
    return isinstance(status,str) and status in TERMINAL and (status!='CLOSED' or _closed(v))


def _parameters(cfg):
    return ({k:getattr(cfg.decision,k) for k in _DECISION_FIELDS} |
            {k:getattr(cfg.backtest,k) for k in _COST_FIELDS} |
            dict(stop_order_type=cfg.execution.stop_order_type,version=SIM_VERSION))


def _study_config(row,params):
    """Validate a saved study without silently filling damaged fields from today's settings."""
    if not isinstance(params,dict) or params.get('version',SIM_VERSION)!=SIM_VERSION:
        raise ValueError('INVALID_SIM_PARAMS')
    if 'fixed_instrument' in params:
        fixed = params['fixed_instrument']
        sign = 1 if row['direction']=='LONG' else -1
        allowed = [('UNDERLYING',row['reference_symbol'],sign,1)]
        allowed.extend(('ETF',s.ticker,1,abs(s.leverage))
                       for s in select_etf_candidates(row['underlying'],row['direction']))
        if (not isinstance(fixed,(list,tuple)) or len(fixed)!=4 or type(fixed[2]) is not int
                or type(fixed[3]) is not int or tuple(fixed) not in allowed):
            raise ValueError('INVALID_SIM_PARAMS')
    return _validate_config_dict(dict(decision={k:params[k] for k in _DECISION_FIELDS},
                                      execution=dict(stop_order_type=params['stop_order_type']),
                                      backtest={k:params[k] for k in _COST_FIELDS}))


def make_watchlist_outcome(item, *, trigger_kind, trigger_event_id, recorded_at, legacy_would_stall=False,
                           veto_reason='', plan_action='', from_direction='NONE', event_kind='', cfg=None, backfilled=False):
    sym = normalize_underlying(item['underlying'])
    ref = CATALOG[sym][0].reference if sym in CATALOG else sym
    row = {k:item.get(k) for k in ('underlying','direction','confidence','hold_days','event_title','event_time','source_org','source_url')}
    row.update(underlying=sym,raw_underlying=item.get('raw_underlying',item['underlying']),backfilled=backfilled)
    if cfg is not None:
        row['sim_params'] = _parameters(cfg)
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


def make_reversal_exit_outcome(position,actual_exit_price,actual_pnl,closed_at,*,slippage_bps=None,fees_per_order_usd=None):
    original = {'original_'+k:position[k] for k in ('target','stop','stop_limit','stop_order_type','exit_deadline')}
    at = utcstamp(closed_at).isoformat()
    original.update({k:v for k,v in (('original_slippage_bps',slippage_bps),('original_fees_per_order_usd',fees_per_order_usd)) if v is not None})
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
        start = opening + ((t-opening)//STEP+1)*STEP
        if start<get_session_close_utc(day):
            return start,'open'
    return get_execution_window(nth_nyse_trading_day_after(day,1)).market_open_utc+STEP,'close'


def _rth_bar_starts(start_at,end_inclusive=None):
    day = start_at.astimezone(TZ_ET).date()
    if not is_nyse_trading_day(day):
        day = nth_nyse_trading_day_after(day,1)
    while True:
        opening = get_execution_window(day).market_open_utc
        close = get_session_close_utc(day)
        if end_inclusive is not None and opening>end_inclusive:
            return
        t = opening+max(0,(start_at-opening)//STEP)*STEP
        if t<start_at:
            t += STEP
        while t<close and (end_inclusive is None or t<=end_inclusive):
            yield t
            t += STEP
        day = nth_nyse_trading_day_after(day,1)


def _next_rth_bar_start(t):
    return next(_rth_bar_starts(t))


def _targets(at):
    day = at.astimezone(TZ_ET).date()
    starts = list(islice(_rth_bar_starts(at),6))
    return {'30m':starts[-1]+STEP,'t0':get_session_close_utc(day),
            **{f't{n}':get_session_close_utc(nth_nyse_trading_day_after(day,n)) for n in (1,2,3)}}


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
    targets = _targets(at)
    if row['source_kind']=='PIT' and targets['30m']>targets['t0']:
        targets.pop('30m')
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
        params = row.setdefault('sim_params',_parameters(cfg))
        try:
            cfg = _study_config(row,params)
        except (ValueError,KeyError,TypeError,OverflowError):
            # Preserve any terminal variants and settle independent directional
            # horizons. Never choose a replacement instrument after the event.
            row.update(simulation_error='INVALID_SIM_PARAMS',missing_data=True)
            return
        cutoff = min(now,targets['t3'])
        bars = sorted((b for b in prices(ref,True).values() if b.end<=cutoff),key=lambda b:b.start)
        daily = [b for b in prices(ref,False).values() if b.end<=at]
        review = _compute_reaction_and_path(row,bars,daily,cutoff,cfg)
        if review.get('window_end'):
            after = utcstamp(review['window_end'])
            base = pair(after,True)
            if base:
                row.update(post_30m_base_price=base[0],post_30m_spy_base_price=base[1],post_30m_at=after.isoformat())
                side = {'LONG':1,'SHORT':-1}.get(row['direction'],0)
                for key,t in targets.items():
                    if key=='30m' or not after<t<=now or 'post_30m_ret_'+key+'_pct' in row:
                        continue
                    values = pair(t,False)
                    if not values:
                        continue
                    raw = 100*(values[0]/base[0]-1)
                    excess = None if ref=='SPY' else raw-100*(values[1]/base[1]-1)
                    row['post_30m_ret_'+key+'_pct'] = round(raw,4)
                    row['post_30m_excess_'+key+'_pct'] = None if excess is None else round(excess,4)
                    if side:
                        score=round(side*(raw if excess is None else excess),4)
                        row['post_30m_directional_score_'+key+'_pct'] = score
                        row['post_30m_hit_'+key] = score>0
        if row['direction'] in ('LONG','SHORT'):
            _simulate_timing_variants(row,review,bars,prices,cutoff,cfg,forbidden)
        row['postmortem'] = dict(review,simulation_version=SIM_VERSION)


def replay_hold(row,bars,cfg,now):
    deadline,closed = (utcstamp(row[k]) for k in ('original_exit_deadline','closed_at'))
    if closed>=deadline:
        row.update(hold_exit_reason='AFTER_ORIGINAL_DEADLINE',hold_counterfactual_status='EXCLUDED_AFTER_DEADLINE',settled_t3=True)
        return
    slip = row.get('original_slippage_bps',cfg.backtest.slippage_bps)/10000
    fee = row.get('original_fees_per_order_usd',cfg.backtest.fees_per_order_usd)
    entry,stop,target = (row[k] for k in ('entry','original_stop','original_target'))
    pending = row.get('stop_triggered',False)
    valid = sorted((b for b in bars if b.end<=now and b.volume>0 and rth(b.start) and b.start<=deadline),key=lambda b:b.start)

    def step(b,state):
        return step_position_bar(b,side=1,entry_price=entry,target=target,stop=stop,stop_limit=row['original_stop_limit'],
                                 stop_order_type=row['original_stop_order_type'],slip=slip,deadline=deadline,
                                 stop_pending=state,entry_mode='PRIOR_OPEN')

    def pnl(price):
        return round((price-entry)*row['qty']-2*fee,4)

    def run(state):
        for b in valid:
            if b.start<closed:
                continue
            result = step(b,state)
            if result.exited:
                return result
            state = result.stop_pending
        return None

    partial = next((b for b in valid if b.start<closed<b.end),None)
    later = run(pending)
    if partial and (pending or partial.low<=stop or partial.high>=target):
        if later is None and now<deadline+STEP:
            return
        first = step(partial,pending)
        possible = [pnl(r.price) for r in (first,later) if r and r.exited]
        if partial.high>=target and not pending:
            possible.append(pnl(target))
        if partial.low<=stop and row['original_stop_order_type']=='STOP':
            possible.append(pnl(partial.low*(1-slip)))
        row.update(hold_exit_reason='AMBIGUOUS_MIDBAR',hold_counterfactual_status='AMBIGUOUS_MIDBAR',
                   hold_ambiguous=True,settled_t3=True)
        if possible and later:
            lo,hi = min(possible),max(possible)
            row.update(hold_pnl_low=lo,hold_pnl_high=hi,saved_pnl_usd_low=round(row['actual_pnl']-hi,4),
                       saved_pnl_usd_high=round(row['actual_pnl']-lo,4))
        return
    if later:
        result = pnl(later.price)
        row.update(hold_exit_reason=later.reason,hold_exit_price=round(later.price,4),hold_pnl=result,
                   hold_counterfactual_status='CONSERVATIVE_INTRABAR' if later.intrabar_ambiguous else 'DETERMINISTIC',
                   hold_ambiguous=later.intrabar_ambiguous,settled_t3=True)
        if not later.intrabar_ambiguous:
            row['saved_pnl_usd'] = round(row['actual_pnl']-result,4)


def settle_signal_outcomes(store,market,now,*,cfg=None,max_items=40,forbidden=(),stats_out=None):
    @lru_cache(None)
    def prices(sym,intra):
        try:
            return {b.end:b for b in market.bars(sym,now,intraday=intra) if b.end<=now}
        except Exception:
            return {}
    from .storage import stamp
    count = 0
    stats = dict(scanned=0,settled=0,skipped_missing_data=0,skipped_not_due=0)
    for row in store.pending_signal_outcomes(max_items,now=now):
        stats['scanned'] += 1
        created = utcstamp(row['recorded_at'])
        was_settled = row.get('settled_t3',False)
        if row['kind']=='REVERSAL_EXIT':
            due = {'hold':utcstamp(row['original_exit_deadline'])}
            if now>=due['hold']:
                replay_hold(row,prices(row['ticker'],True).values(),cfg or AiEventConfig(),now)
            incomplete = [] if row.get('settled_t3') else ['hold']
        else:
            due = _targets(anchor(created)[0])
            score_row(row,prices,now,cfg=cfg,forbidden=forbidden)
            incomplete = [k for k in due if not row.get('settled_'+k)]
            if row['source_kind']!='PIT' and row['direction'] in ('LONG','SHORT') and not row.get('simulation_error'):
                review = _mapping(row.get('postmortem'))
                variants = _mapping(review.get('variants'))
                if not all(_terminal(variants.get(k)) for k in TIMINGS):
                    incomplete.append('postmortem')
                profiles = _mapping(review.get('profile_variants'))
                if not all(_terminal(_mapping(profiles.get(p)).get(k))
                           for p,*_ in SHADOW_PROFILES for k in PROFILE_TIMINGS):
                    incomplete.append('profile_variants')
        done = not incomplete
        late = [k for k in incomplete if k in due and due[k]<=now]
        future = [due[k] for k in incomplete if k in due and due[k]>now]
        next_eval = ''
        if not done and now-created>timedelta(days=11):
            done = True
            row.update(missing_data=True,missing_horizons=incomplete)
        if late:
            stats['skipped_missing_data'] += 1
        elif not done:
            stats['skipped_not_due'] += 1
        if not done:
            if late or not future:
                tries = row['eval_attempts'] = row.get('eval_attempts',0)+1
                future.append(now+min(timedelta(hours=6),timedelta(minutes=5)*2**min(tries,6)))
            next_eval = stamp(min(future))
        count += int(bool(row.get('settled_t3')) and not was_settled)
        store.update_signal_outcome(row['id'],row,settled_t3=int(done),next_eval_at=next_eval)
    stats['settled'] = count
    if stats_out is not None:
        stats_out.update(stats)
    return count


def average(values,scale=1):
    return round(mean(values)*scale,4) if values else None


def _number(value):
    return (type(value) is int and abs(value)<2**53) or (type(value) is float and math.isfinite(value))


def metrics(rows,*,prefix=''):
    result = dict(count=len(rows)) if not prefix else {}
    for key in ('t1','t3'):
        scores = [r[prefix+'directional_score_'+key+'_pct'] for r in rows
                  if _number(r.get(prefix+'directional_score_'+key+'_pct'))]
        result[prefix+key+'_n'] = len(scores)
        result[prefix+key+'_avg'] = average(scores)
        result[prefix+key+'_hit'] = average([s>0 for s in scores],100)
        result[prefix+key+'_raw'] = average([r[prefix+'ret_'+key+'_pct'] for r in rows if _number(r.get(prefix+'ret_'+key+'_pct'))])
    return result


def build_scoreboard_summary(rows):
    valid = [r for r in rows if isinstance(r,dict) and isinstance(r.get('recorded_at'),str)
             and r.get('kind') in ('WATCHLIST','PLAN_VETO','REVERSAL_EXIT') and r.get('direction') in ('LONG','SHORT','WATCH')]
    signals = [r for r in valid if r['kind']=='WATCHLIST']
    directional = [r for r in signals if r['direction']!='WATCH']
    veto = [r for r in valid if r['kind']=='PLAN_VETO']
    rev = [r for r in valid if r['kind']=='REVERSAL_EXIT']
    rescued = [r for r in directional if r.get('legacy_would_stall')]
    groups = {k:[r for r in directional if r.get('source_kind')==k] for k in ('PREMARKET','INTRADAY','MANUAL_SCAN')}
    groups.update(LEGACY_RESCUED=rescued,WATCH_CONTROL=[r for r in signals if r['direction']=='WATCH'],PLAN_VETO=veto,REVERSAL_EXIT=rev)
    saves = [r['saved_pnl_usd'] for r in rev if r.get('hold_counterfactual_status')=='DETERMINISTIC' and _number(r.get('saved_pnl_usd'))]
    avoided = [r['veto_saved_t3'] for r in veto if type(r.get('veto_saved_t3')) is bool]
    summary = dict(metrics(directional),total_signals=len(signals),legacy_rescued_count=len(rescued),veto_count=len(veto),
                   rr_veto_count=sum(r.get('veto_reason')=='RR_BELOW_MINIMUM' for r in veto),
                   veto_settled_count=len(avoided),veto_saved_rate_pct=average(avoided,100),reversal_count=len(rev),
                   reversal_settled_count=len(saves),reversal_saved_pnl_usd=round(sum(saves),4) if saves else None,
                   reversal_ambiguous_count=sum(bool(r.get('hold_ambiguous')) for r in rev),corrupt_rows_count=len(rows)-len(valid))
    def complete(p):
        return (isinstance(p,dict) and p.get('simulation_version')==SIM_VERSION and isinstance(p.get('variants'),dict)
                and all(isinstance(p['variants'].get(k),dict) for k in TIMINGS))

    reviews = [r for r in directional+veto if complete(r.get('postmortem'))]
    summary['incomplete_postmortem_count'] = sum(bool(r.get('simulation_error')) or
        ('postmortem' in r and not complete(r['postmortem'])) for r in directional+veto)
    studies = [r for r in directional if not r.get('simulation_error') and complete(r.get('postmortem'))]
    modes,timings = [],[]
    for key in REGIMES:
        sample = [r for r in studies if r['postmortem'].get('reaction_regime')==key]
        paths = [r['postmortem'] for r in sample if r.get('settled_t3')]
        modes.append(dict(metrics(sample),**metrics(sample,prefix='post_30m_'),key=key,
                          avg_mfe_pct=average([p['mfe_pct'] for p in paths if _number(p.get('mfe_pct'))]),
                          avg_mae_pct=average([p['mae_pct'] for p in paths if _number(p.get('mae_pct'))]),
                          stopped_before_working_count=sum(bool(p.get('stopped_before_working')) for p in paths)))
    for key in TIMINGS:
        variants = [r['postmortem']['variants'][key] for r in studies]
        done = [v for v in variants if _closed(v)]
        timings.append(dict(key=key,triggered_count=sum(bool(v.get('triggered')) for v in variants),closed_count=len(done),
            win_rate_pct=average([v['pnl_usd']>0 for v in done],100),avg_ret_pct=average([v['ret_pct'] for v in done]),
            total_pnl_usd=round(sum(v['pnl_usd'] for v in done),4) if done else None,
            avg_mae_pct=average([v['mae_pct'] for v in done if _number(v.get('mae_pct')) and not v.get('exit_bar_extrema_uncertain')]),
            stopped_before_working_count=sum(bool(v.get('stopped_before_working')) for v in done)))
    summary['no_trade_best_count'] = sum(r['postmortem'].get('best_timing')=='NO_TRADE' for r in studies)

    def profile_variant(r,key,timing):
        p = _mapping(r['postmortem'].get('profile_variants'))
        return _mapping(_mapping(p.get(key)).get(timing))

    def paired(v,base):
        fields = ('ticker','is_etf','leverage','entry_at','entry_price')
        return (all(_closed(x) and x.get('triggered') is True and type(x.get('is_etf')) is bool
                    and type(x.get('leverage')) is int and 1<=abs(x['leverage'])<=3
                    and isinstance(x.get('ticker'),str) and x['ticker']
                    and isinstance(x.get('entry_at'),str) and x['entry_at']
                    and _number(x.get('entry_price')) and x['entry_price']>0 for x in (v,base))
                and all(v[k]==base[k] for k in fields))

    profiles = []
    for key,*_ in SHADOW_PROFILES:
        for timing in PROFILE_TIMINGS:
            pairs = [(profile_variant(r,key,timing),profile_variant(r,'BASE_5_25',timing)) for r in studies]
            done = [v for v,_ in pairs if _closed(v)]
            delta = [v['ret_pct']-base['ret_pct'] for v,base in pairs if paired(v,base)]
            profiles.append(dict(key=key,timing=timing,triggered_count=sum(v.get('triggered') is True for v,_ in pairs),
                closed_count=len(done),paired_count=len(delta),paired_delta_pct=average(delta),
                win_rate_pct=average([v['pnl_usd']>0 for v in done],100),avg_ret_pct=average([v['ret_pct'] for v in done]),
                total_pnl_usd=round(sum(v['pnl_usd'] for v in done),4) if done else None,
                avg_mae_pct=average([v['mae_pct'] for v in done if _number(v.get('mae_pct')) and not v.get('exit_bar_extrema_uncertain')]),
                stopped_before_working_count=sum(bool(v.get('stopped_before_working')) for v in done)))
    return dict(by_regime=modes,by_timing=timings,by_profile=profiles,reviews=sorted(reviews,key=lambda r:r['recorded_at'],reverse=True)[:30],
                summary=summary,cohorts=[dict(metrics(v),key=k) for k,v in groups.items()],
                outcomes=sorted(valid,key=lambda r:r['recorded_at'],reverse=True)[:50])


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
    expected = list(islice(_rth_bar_starts(at),6))
    end = expected[-1]+STEP
    by_start = {b.start:b for b in path if b.volume>0 and b.end==b.start+STEP}
    if now<end or any(t not in by_start for t in expected):
        return result
    window = [by_start[t] for t in expected]
    close = window[-1].close
    move = 100*(close/base-1)
    move_atr = (close-base)/atr if atr else None
    total = (close-pre.close)/atr if atr and pre else move_atr
    history = [b for b in bars if b.end<=end]
    rv = intraday_rvol(history,end)
    session = [b for b in history if b.start.astimezone(TZ_ET).date()==end.astimezone(TZ_ET).date() and rth(b.start)]
    volume = sum(b.volume for b in session)
    vwap = sum((b.high+b.low+b.close)*b.volume/3 for b in session)/volume if volume else None
    aligned = side*(close-vwap)>=0 if side and vwap else None
    regime = _regime(side,pre_atr if pre_atr is not None else (prior or 0)/1.5,
                     move_atr if atr else move/1.5,total if atr else ((prior or 0)+move)/1.5,aligned,rv)
    return dict(result,reaction_regime=regime,event_range_low=min(b.low for b in window),event_range_high=max(b.high for b in window),
                window_minutes=30,window_end=end.isoformat(),late_session_span=expected[-1].astimezone(TZ_ET).date()!=day,move_30m_pct=round(move,4),move_30m_atr=round(move_atr,4) if atr else None,
                total_initial_atr=round(total,4) if atr else None,rvol_30m=round(rv,3) if rv is not None else None,vwap_aligned=aligned)


def _variant(row,at,field,ref_bars,etf,prices,now,cfg,*,instrument=None):
    day = at.astimezone(TZ_ET).date()
    days = min(row.get('hold_days') or cfg.decision.max_hold_trading_days,cfg.decision.max_hold_trading_days)
    last = nth_nyse_trading_day_after(day,days-1) if days>1 else day
    deadline = get_session_close_utc(last)-3*STEP
    entry_end = at+STEP if field=='open' else at
    signed = 1 if row['direction']=='LONG' else -1
    if instrument is None:
        instrument = (('ETF',etf.ticker,1,abs(etf.leverage)) if etf else ('UNDERLYING',row['reference_symbol'],signed,1))
    kind,ticker,side,scale = instrument
    v = dict(status='PENDING',triggered=False,ticker=ticker,is_etf=kind=='ETF',entry_at=at.isoformat(),
             deadline=deadline.isoformat(),leverage=signed*scale)
    if at>=deadline:
        return dict(v,status='NOT_TRIGGERED',pnl_usd=0.,ret_pct=0.)
    if entry_end>now:
        return v
    bars = sorted(prices(ticker,True).values(),key=lambda b:b.start) if kind=='ETF' else ref_bars
    by_start = {b.start:b for b in bars if b.end==b.start+STEP}
    entry = by_start.get(entry_end-STEP)
    if entry is None:
        return dict(v,status='MISSING_DATA')
    if entry.volume<=0:
        return dict(v,status='UNFILLED')
    slip = cfg.backtest.slippage_bps/10000
    paid = getattr(entry,field)*(1+side*slip)
    tp,sl = cfg.decision.underlying_take_profit_pct*scale,cfg.decision.underlying_stop_loss_pct*scale
    target,stop = paid*(1+side*tp/100),paid*(1-side*sl/100)
    limit = stop*(1-side*cfg.decision.stop_limit_buffer_pct/100)
    v.update(triggered=True,entry_price=round(paid,4))
    pending = False
    observed = []
    for start in _rth_bar_starts(at,deadline):
        if start+STEP>now:
            break
        b = by_start.get(start)
        if not b:
            return dict(v,status='MISSING_DATA')
        if b.volume<=0:
            continue
        step = step_position_bar(b,side=side,entry_price=paid,target=target,stop=stop,stop_limit=limit,
                                 stop_order_type=cfg.execution.stop_order_type,slip=slip,deadline=deadline,stop_pending=pending,
                                 entry_mode='BAR_OPEN' if start==at and field=='open' else 'PRIOR_OPEN')
        pending = step.stop_pending
        if not step.exited:
            observed.append(b)
            continue
        pnl = side*(step.price-paid)-2*cfg.backtest.fees_per_order_usd
        before = _path(observed,paid,side,sl,tp)
        v.update(pre_exit_mfe_pct=before['mfe_pct'],pre_exit_mae_pct=before['mae_pct'],
                 exit_bar_extrema_uncertain=not step.exited_at_open,intrabar_ambiguous=step.intrabar_ambiguous)
        if step.exited_at_open:
            move = side*100*(step.price/paid-1)
            v.update(mfe_pct=round(max(before['mfe_pct'] or 0,move),4),mae_pct=round(min(before['mae_pct'] or 0,move),4))
        else:
            v.update(_path(observed+[b],paid,side,sl,tp))
        v.update(status='CLOSED',exit_reason=step.reason,exit_at=step.when.isoformat(),exit_price=round(step.price,4),
                 ret_pct=round(100*pnl/paid,4),pnl_usd=round(pnl,4),
                 stopped_before_working=step.reason.startswith('STOP') and any(
                    x.start>b.start and x.end<=now and (side*(x.close/paid-1)>=.015*scale or
                    side*((x.high if side==1 else x.low)/paid-1)>=tp/100) for x in bars))
        return v
    if now>=deadline+STEP:
        v['status']='MISSING_DATA'
    return v


def _simulate_timing_variants(row,review,bars,prices,now,cfg,forbidden):
    recorded = utcstamp(row['recorded_at'])
    at,field = anchor(recorded)
    day = at.astimezone(TZ_ET).date()
    tomorrow = nth_nyse_trading_day_after(day,1)
    cutoff = get_session_close_utc(tomorrow)-4*STEP
    candidates = select_etf_candidates(row['underlying'],row['direction'],forbidden)
    ref = ('UNDERLYING',row['reference_symbol'],1 if row['direction']=='LONG' else -1,1)
    params = row['sim_params']
    if 'fixed_instrument' not in params:
        fixed = ref
        if candidates:
            etf = candidates[0]
            if any(b.end<=recorded and b.volume>0 for intraday in (True,False) for b in prices(etf.ticker,intraday).values()):
                fixed = ('ETF',etf.ticker,1,abs(etf.leverage))
        params['fixed_instrument'] = fixed
    # Close anchors describe the reaction; execution starts at the next observable open.
    close_entry = get_execution_window(tomorrow).market_open_utc+STEP
    targets = dict(A_IMMEDIATE=(at,field),B_DELAY_15M=(at+3*STEP,'open'),C_NEXT_OPEN=(close_entry,'open'))
    missing = False
    if review.get('window_end'):
        grid = {b.start:b for b in bars if b.volume>0 and b.end==b.start+STEP}
        for t in _rth_bar_starts(utcstamp(review['window_end']),cutoff-STEP):
            if t+STEP>now:
                break
            b = grid.get(t)
            if b is None:
                missing = True
                break
            if b.close>review['event_range_high'] if row['direction']=='LONG' else b.close<review['event_range_low']:
                targets['D_RANGE_BREAK'] = (_next_rth_bar_start(b.end),'open')
                break
    elif now>=_targets(at)['30m']:
        missing = True
    waiting = dict(status='MISSING_DATA' if missing else 'NOT_TRIGGERED' if now>=cutoff else 'PENDING',triggered=False)
    previous = _mapping(row.get('postmortem'))
    if previous.get('simulation_version')!=SIM_VERSION:
        previous = {}

    def run(instrument,prior,study=cfg,timings=TIMINGS):
        results = {}
        for key in timings:
            old = _mapping(prior).get(key)
            if _terminal(old):
                results[key] = old
            elif key in targets:
                t,attr = targets[key]
                results[key] = (_variant(row,t,attr,bars,None,prices,now,study,instrument=instrument)
                                if key!='B_DELAY_15M' or rth(t) else dict(status='NOT_TRIGGERED',triggered=False))
            else:
                results[key] = dict(waiting)
        return results

    variants = run(params['fixed_instrument'],previous.get('variants',{}))
    closed = {k:v['ret_pct'] for k,v in variants.items() if v['status']=='CLOSED'}
    best = None
    if closed and all(v['status'] in ('CLOSED','NOT_TRIGGERED','UNFILLED') for v in variants.values()):
        best = max(closed,key=closed.get) if max(closed.values())>0 else 'NO_TRADE'
    profiles = {}
    prior_profiles = _mapping(previous.get('profile_variants'))
    # A later fetch can have shorter or revised daily history. The ATR for a
    # pending profile must remain the one available when its study began.
    params.setdefault('profile_atr14',previous.get('atr14',review.get('atr14')))
    for key,tp,sl,stop_type,mult in SHADOW_PROFILES:
        prior = _mapping(prior_profiles.get(key))
        if mult is not None:
            atr,base = params['profile_atr14'],row.get('base_price')
            if not (_number(atr) and atr>0 and _number(base) and base>0):
                profiles[key] = {k:prior[k] if _terminal(prior.get(k)) else dict(status='MISSING_DATA',triggered=False)
                                 for k in PROFILE_TIMINGS}
                continue
            sl = round(min(4.0,max(1.5,mult*atr/base*100)),4)
            tp = round(2*sl,4)
        study = replace(cfg,decision=replace(cfg.decision,underlying_take_profit_pct=tp,underlying_stop_loss_pct=sl),
                        execution=replace(cfg.execution,stop_order_type=stop_type))
        profiles[key] = run(params['fixed_instrument'],prior,study,PROFILE_TIMINGS)
    review.update(variants=variants,underlying_variants=run(ref,previous.get('underlying_variants',{})),
                  best_timing=best,profile_variants=profiles)
