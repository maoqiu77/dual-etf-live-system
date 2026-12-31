"""Paper execution against subsequent quotes. Never invokes a broker write API."""

from ..calendar_utils import TZ_ET
from .dedup_filter import rth
from .models import PositionRecord, TradePlan, TradeReviewRecord, utcstamp
from .storage import dump, stamp
from .technical import quote_is_fresh


def plan_from_dict(data):
    from .models import PricedInAssessment
    data = dict(data)
    for k in ('created_at','entry_deadline','exit_deadline'):
        if data.get(k):
            data[k] = utcstamp(data[k])
    if data.get('priced_in'):
        data['priced_in'] = PricedInAssessment(**data['priced_in'])
    return TradePlan(**data)


class PaperBroker:
    def __init__(self,store,cfg,risk):
        from .etf_universe import get_forbidden_dual_etf_tickers
        self.store,self.cfg,self.risk=store,cfg,risk
        self.risk_forbidden = get_forbidden_dual_etf_tickers(risk.dual_cfg)

    def submit(self,plan,now):
        with self.store.lock():
            veto = self.risk.evaluate_pre_trade(plan,now)
            if veto:
                return veto
            p = PositionRecord(plan.event_id,'paper',plan.ticker,plan.underlying,'WORKING',plan.qty,plan.entry,
                               now,plan.exit_deadline,plan.target,plan.stop,plan.stop_limit).to_dict()
            p.update(entry_deadline=stamp(plan.entry_deadline),protection='PAPER_VIRTUAL',entry_ts=None)
            p.update({k:getattr(plan,k) for k in ('stop_order_type','entry_timing','leverage','underlying_entry',
                      'underlying_target','underlying_stop','etf_tp_pct','etf_sl_pct')})
            with self.store.connect(write=True) as db:
                db.execute('INSERT INTO positions VALUES(?,?,?,?)',('paper:'+plan.event_id,'paper','WORKING',dump(p)))
            return 'WORKING'

    def reconcile_open_positions(self,quote_fetcher,now):
        updates = []
        slip = self.cfg.backtest.slippage_bps/10000
        with self.store.lock():
            with self.store.connect() as db:
                positions = self.store._payloads(db,"SELECT payload FROM positions WHERE mode='paper' AND state IN ('WORKING','OPEN')")
            for p in positions:
                review = None
                if p['state']=='WORKING' and now>=utcstamp(p['entry_deadline']):
                    p.update(state='EXPIRED')
                elif not rth(now):
                    continue
                else:
                    try:
                        q = quote_fetcher(p['ticker'])
                    except Exception:
                        continue
                    if not quote_is_fresh(q,now):
                        continue
                    quote_at = q.quote_time_ms/1000
                    if p['state']=='WORKING':
                        fill = q.ask_price*(1+slip)
                        if quote_at<=utcstamp(p['opened_at']).timestamp() or fill>p['entry'] or q.ask_size<p['qty']:
                            continue
                        p.update(state='OPEN',entry=round(fill,4),entry_ts=stamp(now))
                    else:
                        bid = q.bid_price
                        why = None
                        if bid<=p['stop']:
                            p['stop_triggered'] = True
                        if p.get('stop_triggered') and p.get('stop_order_type')=='STOP':
                            why,price = 'STOP',bid*(1-slip)
                        elif p.get('stop_triggered') and p['stop_limit']<=bid and bid*(1-slip)>=p['stop_limit']:
                            why,price = 'STOP_LIMIT',bid*(1-slip)
                        elif not p.get('stop_triggered') and bid>=p['target']:
                            why,price = 'TAKE_PROFIT',p['target']
                        elif now>=utcstamp(p['exit_deadline']):
                            why,price = 'TIME_EXIT',bid*(1-slip)
                        if why is None and not p.get('stop_triggered'):
                            continue
                        if why:
                            pnl = (price-p['entry'])*p['qty']-2*self.cfg.backtest.fees_per_order_usd
                            p.update(state='CLOSED',closed_at=stamp(now),pnl=round(pnl,4))
                            review = TradeReviewRecord(p['event_id'],'paper',p['ticker'],why,now,round(pnl,4),round(price,4),
                                                       (now-utcstamp(p['entry_ts'])).total_seconds()/3600)
                with self.store.connect(write=True) as db:
                    db.execute('UPDATE positions SET state=?,payload=? WHERE id=?',(p['state'],dump(p),'paper:'+p['event_id']))
                    if review:
                        db.execute('INSERT INTO trade_reviews VALUES(?,?,?)',('paper:'+p['event_id'],stamp(now),dump(review)))
                        session=f'paper-risk:{now.astimezone(TZ_ET).date()}'
                        day=next(iter(self.store._payloads(db,'SELECT payload FROM daily_risk_state WHERE id=?',(session,))),
                                 {'closed_trades':0,'realized_pnl':0.})
                        day['closed_trades']+=1
                        day['realized_pnl']=round(day['realized_pnl']+review.pnl,4)
                        db.execute('INSERT OR REPLACE INTO daily_risk_state VALUES (?,?)',(session,dump(day)))
                updates.append(p['state'])
        return updates
