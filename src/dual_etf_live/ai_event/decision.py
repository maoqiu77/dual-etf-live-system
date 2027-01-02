"""Deterministic gates; models never select prices, quantities or ETF symbols."""
from datetime import datetime, timedelta, timezone
import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, nth_nyse_trading_day_after, is_nyse_trading_day, prev_nyse_session_before
from .dedup_filter import rth, rth_elapsed_minutes, cluster_first_published_at, validate_publication_freshness
from .etf_universe import CATALOG, select_etf_candidates, verify_etf_leverage_from_description
from .models import TradePlan, utcstamp
from .priced_in import assess_priced_in
from .technical import calc_atr, completed, compute_technical_snapshot, quote_is_fresh, intraday_rvol


def _cent(value,up=False):
    return float(Decimal(str(value)).quantize(Decimal('.01'),rounding=ROUND_CEILING if up else ROUND_FLOOR))


def make_levels(entry, atr, rr, spread_bps, slippage_bps):
    stop_distance = max(entry*.008,atr*.35)
    if stop_distance>entry*.04:
        return None
    stop = _cent(entry-stop_distance)
    stop_limit = _cent(stop-max(.01,entry*.002))
    roundtrip_cost = max(.01,entry*(spread_bps+2*slippage_bps)/10000)
    target = _cent(entry+(entry-stop_limit+roundtrip_cost)*rr+roundtrip_cost,up=True)
    ratio = (target-entry-roundtrip_cost)/(entry-stop_limit+roundtrip_cost)
    return target,stop,stop_limit,ratio


def compute_leveraged_etf_levels(*, entry, underlying_price, direction, leverage, underlying_tp_pct,
                                 underlying_sl_pct, spread_bps, slippage_bps, stop_limit_buffer_pct=.5,
                                 max_etf_sl_pct=.25, stop_order_type='STOP_LIMIT'):
    """ETF-price proxy for the underlying move, not a cross-symbol order trigger."""
    nums=(entry,underlying_price,underlying_tp_pct,underlying_sl_pct,spread_bps,slippage_bps,
          stop_limit_buffer_pct,max_etf_sl_pct)
    if (any(type(x) not in (float,int) or not math.isfinite(x) for x in nums)
            or not 0<entry or not 0<underlying_price or not 0<underlying_sl_pct<underlying_tp_pct<100
            or not 0<stop_limit_buffer_pct<100 or min(spread_bps,slippage_bps)<0
            or type(leverage) is not int or abs(leverage) not in (1,2,3)
            or direction not in ('LONG','SHORT') or (leverage>0)!=(direction=='LONG')
            or stop_order_type not in ('STOP','STOP_LIMIT')):
        return None
    one=Decimal(1)
    pct=lambda x: Decimal(str(x))/100
    mark,base=map(lambda v:Decimal(str(v)),(entry,underlying_price))
    tp,sl=pct(underlying_tp_pct)*abs(leverage),pct(underlying_sl_pct)*abs(leverage)
    if sl>Decimal(str(max_etf_sl_pct)) or sl>=1:
        return None
    target=_cent(mark*(one+tp),up=True)
    stop=_cent(mark*(one-sl))
    stop_limit=_cent(Decimal(str(stop))*(one-pct(stop_limit_buffer_pct)))
    if not 0<stop_limit<stop<entry<target:
        return None
    cost=max(.01,entry*(spread_bps+2*slippage_bps)/10000)
    rr=(target-entry-cost)/(entry-(stop if stop_order_type=='STOP' else stop_limit)+cost)
    side=1 if direction=='LONG' else -1
    ut=float(base*(one+side*pct(underlying_tp_pct)))
    us=float(base*(one-side*pct(underlying_sl_pct)))
    return target,stop,stop_limit,rr,round(ut,4),round(us,4),float(tp*100),float(sl*100)


def entry_limit(tech,quote,mode):
    if mode=='delay_15m':
        mode='auto'
    if ((tech.timing=='BREAKOUT_CONFIRM' and mode in ('auto','breakout_confirm'))
            or (mode=='range_break' and tech.timing in ('BREAKOUT_CONFIRM','PULLBACK_LIMIT'))):
        value=_cent(quote.ask_price,up=True)
        return value if value<=quote.ask_price*1.001 else None
    if tech.timing=='PULLBACK_LIMIT' and mode in ('auto','pullback_limit'):
        return _cent(min(quote.ask_price,max(quote.bid_price,min(tech.vwap,tech.ema9))))
    return None


def _range_break_ready(prior_bars,publication,direction,now):
    """Require every fully observable five-minute bar since the event grid began."""
    now = utcstamp(now)
    if direction not in ('LONG','SHORT') or not rth(now):
        return False
    opening = get_execution_window(now.astimezone(TZ_ET).date()).market_open_utc
    start_ref = max(utcstamp(publication),opening)
    step = timedelta(minutes=5)
    offset,remainder = divmod(start_ref-opening,step)
    expected = opening+(offset+bool(remainder))*step
    count = (now-expected)//step
    if count<7:
        return False
    bars = sorted((b for b in prior_bars if expected<b.end<=now),key=lambda b:b.start)
    if len(bars)!=count or any(b.start!=expected+i*step or b.end!=b.start+step or b.volume<=0
                               for i,b in enumerate(bars)):
        return False
    base, latest = bars[:6], bars[-1]
    return latest.close>max(b.high for b in base) if direction=='LONG' else latest.close<min(b.low for b in base)


def _minimum_baseline(publication):
    day = publication.astimezone(TZ_ET).date()
    if is_nyse_trading_day(day):
        opening = get_execution_window(day).market_open_utc
        close = get_session_close_utc(day)
        if publication>=opening+timedelta(minutes=5):
            return min(publication,close)-timedelta(minutes=15)
    return get_session_close_utc(prev_nyse_session_before(day))-timedelta(minutes=15)


def publication_is_fresh(cluster,now,cfg):
    pub = cluster_first_published_at(cluster)
    if cluster.kind=='premarket_pool' or any(e.source=='web-search-premarket' for e in cluster.evidence):
        day = now.astimezone(TZ_ET).date()
        return (pub is not None and rth(now) and cluster.first_seen.astimezone(TZ_ET).date()==day
                and timedelta(minutes=5)<=now-get_execution_window(day).market_open_utc<timedelta(minutes=45)
                and timedelta(0)<=now-pub<=timedelta(hours=cfg.web_search.premarket_lookback_hours))
    return validate_publication_freshness(pub,now,cfg.filter)[0]=='FRESH'


def assess_asset_price(underlying,direction,publication,quote_fetcher,bar_fetcher,cfg,now,*,premarket=False):
    publication,now = utcstamp(publication),utcstamp(now)
    if publication>now:
        return None,None,'FUTURE_PUBLICATION_TIME'
    date = now.astimezone(TZ_ET).date()
    group = CATALOG[underlying]
    symbol = group[0].reference
    q = quote_fetcher(symbol)
    prior = bar_fetcher(symbol,now,intraday=True)
    base = [b for b in completed(prior,publication) if b.volume>0]
    minimum_end = _minimum_baseline(publication)
    atr = calc_atr(bar_fetcher(symbol,now,intraday=False),publication)
    if (not base or base[-1].end<minimum_end or not atr or not quote_is_fresh(q,now)):
        return None,q,'MISSING_EVENT_REFERENCE_OR_QUOTE'
    closed = completed(prior,now)
    recent = [b for b in closed if b.start.astimezone(TZ_ET).date()==date and rth(b.start)]
    v = sum(b.volume for b in recent)
    vwap = sum((b.high+b.low+b.close)/3*b.volume for b in recent)/v if v>0 else None
    benchmark = 0.
    if symbol == underlying and symbol not in ('SPY','QQQ','IWM','TLT','GLD','XLF','XBI','XLE','SOXX','USO'):
        benchmark_bars = bar_fetcher('SPY',now,intraday=True)
        bp,bc = ([b for b in completed(benchmark_bars,t) if b.volume>0] for t in (publication,now))
        if not bp or not bc or bp[-1].end<minimum_end or abs(bp[-1].end-base[-1].end)>timedelta(minutes=5) or now-bc[-1].end>timedelta(minutes=7):
            return None,q,'NO_TIMELY_BENCHMARK'
        benchmark = bc[-1].close/bp[-1].close-1.
    price = assess_priced_in(reference=base[-1].close,current=(q.bid_price+q.ask_price)/2,atr14=atr,direction=direction,
                            benchmark_return=benchmark,
                            delay_minutes=rth_elapsed_minutes(publication,now),rvol=intraday_rvol(closed,now),vwap=vwap,
                            threshold=cfg.decision.priced_in_veto_threshold)
    return price,q,''


def build_trade_plan(cluster, analysis, verification, macro, quote_fetcher, bar_fetcher, cfg, forbidden_tickers, now, *, diagnostics_out=None):
    facts = diagnostics_out
    rr_facts = None
    if facts is not None:
        facts.update(macro_regime=macro.regime,macro_penalty=macro.penalty,macro_directions=macro.directions,macro_max_days=macro.max_days)
    def watch(reason,**values):
        return TradePlan(cluster.id,now,reason=reason,**values)
    if cluster.parent_id:
        return watch('EVENT_REVISION_REVIEW_ONLY')
    pool = cluster.kind=='premarket_pool' or any(e.source=='web-search-premarket' for e in cluster.evidence)
    if pool:
        day = now.astimezone(TZ_ET).date()
        if not rth(now) or cluster.first_seen.astimezone(TZ_ET).date()!=day:
            return watch('EVENT_EXPIRED_OR_UNKNOWN_TIME')
        elapsed = now-get_execution_window(day).market_open_utc
        if elapsed<timedelta(minutes=5):
            return watch('WAIT_FOR_ENTRY_TIMING')
    if not publication_is_fresh(cluster,now,cfg):
        return watch('EVENT_EXPIRED_OR_UNKNOWN_TIME')
    if not verification.verified or verification.confidence<cfg.analysis.min_confidence:
        return watch('NOT_VERIFIED')
    if analysis.stance=='WATCH' or analysis.confidence<cfg.analysis.min_confidence:
        if facts is not None:
            facts.update(rejection_threshold=cfg.analysis.min_confidence,rejection_actual=analysis.confidence)
        return watch('ANALYSIS_WATCH')
    if not rth(now):
        return watch('WAIT_FOR_RTH')
    date = now.astimezone(TZ_ET).date()
    opening_bar_pending = now < get_execution_window(date).market_open_utc + timedelta(minutes=6)
    entry_deadline = min(get_session_close_utc(date)-timedelta(minutes=20),now+timedelta(seconds=90))
    if now>=entry_deadline:
        return watch('ENTRY_WINDOW_CLOSED')
    if not macro.directions:
        return watch('MACRO_VETO')
    publication = cluster_first_published_at(cluster)
    mode = cfg.decision.entry_timing_mode
    required_wait = max(cfg.decision.min_rth_confirm_minutes,15 if mode=='delay_15m' else 0)
    # Overnight pool items can have accumulated RTH time on a previous day.
    # Confirmation must take place in today's entry session.
    if required_wait and rth_elapsed_minutes(max(publication,get_execution_window(date).market_open_utc),now)<required_wait:
        return watch('WAIT_FOR_ENTRY_TIMING')
    reason, details = 'NO_APPROVED_ASSET',{}
    rr_veto = None
    for a in sorted(analysis.assets,key=lambda x:x.strength*x.confidence,reverse=True)[:5]:
        details = dict(underlying=a.underlying,direction=a.direction)
        if facts is not None:
            for key in ('etf_ticker','bid','ask','bid_size','ask_size','spread_bps','quote_at','entry_limit',
                        'target_price','stop_price','stop_limit_price','net_rr','underlying_price','rejection_threshold','rejection_actual'):
                facts.pop(key,None)
            facts.update(details)
        if a.direction!=analysis.stance:
            reason = 'STANCE_ASSET_MISMATCH'
            continue
        if a.direction not in macro.directions or min(a.confidence,analysis.confidence)-macro.penalty<cfg.analysis.min_confidence:
            reason = 'DIRECTION_OR_CONFIDENCE_VETO'
            if facts is not None:
                facts.update(rejection_threshold=cfg.analysis.min_confidence,
                             rejection_actual=min(a.confidence,analysis.confidence)-macro.penalty)
            continue
        group = CATALOG.get(a.underlying,())
        if not group:
            continue
        price,q,failure = assess_asset_price(a.underlying,a.direction,publication,quote_fetcher,bar_fetcher,cfg,now,premarket=pool)
        if failure:
            reason = failure
            continue
        symbol = group[0].reference
        details['priced_in'] = price
        if facts is not None:
            facts['underlying_price'] = (q.bid_price+q.ask_price)/2
            if price.status=='PRICED_IN':
                facts.update(rejection_threshold=cfg.decision.priced_in_veto_threshold,rejection_actual=price.score)
        if price.status in ('PRICED_IN','INSUFFICIENT_DATA') or price.divergence:
            # Do not replace a vetoed top event thesis with a weaker correlated proxy.
            return watch('EVENT_PRICE_DIVERGENCE' if price.divergence else price.status,**details)
        if mode=='range_break' and not _range_break_ready(bar_fetcher(symbol,now,intraday=True),publication,a.direction,now):
            return watch('WAIT_FOR_ENTRY_TIMING',**details)
        candidates = []
        leverage_conflict = False
        for asset in select_etf_candidates(a.underlying,a.direction,forbidden_tickers):
            quote = quote_fetcher(asset.ticker)
            if quote_is_fresh(quote,now) and quote.spread_bps<=cfg.decision.max_spread_bps:
                try:
                    verify_etf_leverage_from_description(asset.ticker,asset.leverage,getattr(quote,'description',None))
                except ValueError:
                    leverage_conflict=True
                    continue
                candidates.append((quote.spread_bps,abs(asset.leverage),asset.ticker,asset,quote))
        reason = 'LEVERAGE_MISMATCH' if leverage_conflict and not candidates else 'NO_LIQUID_ETF_OR_ENTRY'
        waiting_timing = False
        for _,_,_,asset,quote in sorted(candidates):
            tech = compute_technical_snapshot(asset.ticker,bar_fetcher(asset.ticker,now,intraday=False),
                        bar_fetcher(asset.ticker,now,intraday=True),quote,now,max_spread=cfg.decision.max_spread_bps)
            entry = entry_limit(tech,quote,mode) if tech else None
            if (tech and not entry) or (tech is None and opening_bar_pending):
                waiting_timing = True
            if not entry or entry<=1 or entry*cfg.risk.default_shares+cfg.backtest.fees_per_order_usd>cfg.risk.budget_usd:
                continue
            underlying_entry=(q.bid_price+q.ask_price)/2
            levels=compute_leveraged_etf_levels(entry=entry,underlying_price=underlying_entry,
                       direction=a.direction,leverage=asset.leverage,underlying_tp_pct=cfg.decision.underlying_take_profit_pct,
                       underlying_sl_pct=cfg.decision.underlying_stop_loss_pct,spread_bps=quote.spread_bps,
                       slippage_bps=cfg.backtest.slippage_bps,stop_limit_buffer_pct=cfg.decision.stop_limit_buffer_pct,
                       stop_order_type=cfg.execution.stop_order_type)
            if not levels:
                reason='RISK_REWARD_OR_LEVELS_VETO'
                continue
            if facts is not None:
                quote_at = datetime.fromtimestamp(quote.quote_time_ms/1000,timezone.utc)
                facts.update(etf_ticker=asset.ticker,bid=quote.bid_price,ask=quote.ask_price,
                             bid_size=quote.bid_size,ask_size=quote.ask_size,spread_bps=quote.spread_bps,quote_at=quote_at,
                             entry_limit=entry,target_price=levels[0],stop_price=levels[1],stop_limit_price=levels[2],net_rr=levels[3])
            if levels[3]+1e-9<cfg.decision.min_rr_ratio:
                reason='RR_BELOW_MINIMUM'
                # Keep the highest-ranked failed check for the WATCH record.
                # A subsequent eligible ETF can still pass all the normal gates.
                if rr_veto is None:
                    if facts is not None:
                        rr_facts = dict(facts,rejection_threshold=cfg.decision.min_rr_ratio,rejection_actual=levels[3])
                    rr_veto=watch(reason,**details,ticker=asset.ticker,leverage=asset.leverage,rr=levels[3],
                                  rr_minimum=cfg.decision.min_rr_ratio,rr_spread_bps=quote.spread_bps,
                                  rr_buffer_pct=cfg.decision.stop_limit_buffer_pct if cfg.execution.stop_order_type=='STOP_LIMIT' else None,
                                  stop_order_type=cfg.execution.stop_order_type)
                continue
            target,stop,stop_limit,rr,ut,us,et,es = levels
            days = min(cfg.decision.max_hold_trading_days,macro.max_days,a.hold_days)
            exit_day = nth_nyse_trading_day_after(date,days-1) if days>1 else date
            expiry = get_session_close_utc(exit_day)-timedelta(minutes=15)
            plan_timing = {'delay_15m':'DELAY_15M','range_break':'RANGE_BREAK'}.get(mode,tech.timing)
            return TradePlan(cluster.id,now,'BUY',plan_timing,a.underlying,asset.ticker,a.direction,asset.leverage,
                             cfg.risk.default_shares,entry,target,stop,stop_limit,rr,entry_deadline,expiry,price,
                             entry_timing=plan_timing,underlying_entry=underlying_entry,underlying_target=ut,
                             underlying_stop=us,etf_tp_pct=et,etf_sl_pct=es,stop_order_type=cfg.execution.stop_order_type)
        if waiting_timing and reason=='NO_LIQUID_ETF_OR_ENTRY':
            return watch('WAIT_FOR_ENTRY_TIMING',**details)
    if facts is not None and rr_facts is not None:
        facts.clear()
        facts.update(rr_facts)
    return rr_veto or watch(reason,**details)
