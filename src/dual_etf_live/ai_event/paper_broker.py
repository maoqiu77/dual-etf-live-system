"""Paper execution against subsequent quotes. Never invokes a broker write API."""

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone

from ..calendar_utils import TZ_ET
from .dedup_filter import rth
from .models import PositionRecord, TradePlan, TradeReviewRecord, utcstamp
from .storage import dump, stamp
from .technical import quote_is_fresh


PAPER_LOCK = 'ai_event_paper.lock'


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

    def submit(self,plan,now,*,expected_watchlist_version=None):
        with self.store.lock(PAPER_LOCK,timeout=1), self.store.connect(write=True) as db:
            veto = self.risk.evaluate_pre_trade(plan,now,db=db)
            if veto:
                return veto
            watch = next(iter(self.store._payloads(db,'SELECT payload FROM watchlist_pool WHERE underlying=?',(plan.underlying,))),None)
            if (expected_watchlist_version is not None and (int(watch.get('version',0)) if watch else -1)!=expected_watchlist_version
                    or watch and watch['direction']!=plan.direction):
                return 'THESIS_SUPERSEDED'
            p = PositionRecord(plan.event_id,'paper',plan.ticker,plan.underlying,'WORKING',plan.qty,plan.entry,
                               now,plan.exit_deadline,plan.target,plan.stop,plan.stop_limit).to_dict()
            p.update(entry_deadline=stamp(plan.entry_deadline),protection='PAPER_VIRTUAL',entry_ts=None,
                     version=1,entry_quote_ts=None,last_quote_ts=None,canceled_at=None,expired_at=None,
                     reversal_triggered_at=None,reversal_trigger_version=None,
                     slippage_bps=self.cfg.backtest.slippage_bps,fees_per_order_usd=self.cfg.backtest.fees_per_order_usd)
            p.update({k:getattr(plan,k) for k in ('stop_order_type','entry_timing','leverage','underlying_entry',
                      'underlying_target','underlying_stop','etf_tp_pct','etf_sl_pct')})
            db.execute('INSERT INTO positions VALUES(?,?,?,?)',('paper:'+plan.event_id,'paper','WORKING',dump(p)))
            return 'WORKING'

    @staticmethod
    def _quote_time(q,now):
        if not quote_is_fresh(q,now):
            return None
        at = datetime.fromtimestamp(q.quote_time_ms/1000,timezone.utc)
        return at if at<=now and rth(now) and rth(at) and at.astimezone(TZ_ET).date()==now.astimezone(TZ_ET).date() else None

    def _validate_exit_quote(self,p,q,now,*,trigger_ts=None):
        at = self._quote_time(q,now)
        if at is None or q.bid_size<p['qty']:
            return None
        entry = utcstamp(p['entry_ts'])
        if at<entry or (now>entry and at<=entry):
            return None
        if p.get('entry_quote_ts') and now>entry and at<=utcstamp(p['entry_quote_ts']):
            return None
        if p.get('last_quote_ts') and at<utcstamp(p['last_quote_ts']):
            return None
        if trigger_ts and at<trigger_ts:
            return None
        return at

    def _build_exit_close(self,p,price,why,now,q_time):
        pnl = round((price-p['entry'])*p['qty']-2*p.get('fees_per_order_usd',self.cfg.backtest.fees_per_order_usd),4)
        p.pop('reversal_exit_pending',None)
        p.pop('thesis_warning',None)
        p.update(state='CLOSED',closed_at=stamp(now),last_quote_ts=stamp(q_time),pnl=pnl)
        return TradeReviewRecord(p['event_id'],'paper',p['ticker'],why,now,pnl,round(price,4),
                                 (now-utcstamp(p['entry_ts'])).total_seconds()/3600)

    def _fetch_quotes(self,tickers,fetch,timeout):
        if not tickers or fetch is None:
            return {}
        pool = ThreadPoolExecutor(max_workers=min(4,len(tickers)))
        try:
            futures = {pool.submit(fetch,t):t for t in tickers}
            done,_ = wait(futures,timeout=timeout)
            result = {}
            for f in done:
                try:
                    result[futures[f]] = f.result()
                except Exception:
                    continue
            return result
        finally:
            pool.shutdown(wait=False,cancel_futures=True)

    def reconcile_open_positions(self,quote_fetcher,now,*,clock=None,quote_timeout=2.0,notifications_out=None):
        updates = []
        with self.store.connect() as db:
            snapshot = self.store._payloads(db,"SELECT payload FROM positions WHERE mode='paper' AND state IN ('OPEN','WORKING')")
        tickers = {p['ticker'] for p in snapshot if rth(now) and (p['state']=='OPEN' or now<utcstamp(p['entry_deadline']))}
        quotes = self._fetch_quotes(tickers,quote_fetcher,quote_timeout)
        for snap in snapshot:
            review = None
            with self.store.lock(PAPER_LOCK,timeout=1), self.store.connect(write=True) as db:
                p = next(iter(self.store._payloads(db,"SELECT payload FROM positions WHERE id=? AND state IN ('OPEN','WORKING')",
                                                  ('paper:'+snap['event_id'],))),None)
                if not p:
                    continue
                current = max(now,clock()) if clock else now
                slip = p.get('slippage_bps',self.cfg.backtest.slippage_bps)/10000
                q = quotes.get(p['ticker'])
                if p['state']=='WORKING' and current>=utcstamp(p['entry_deadline']):
                    p.update(state='EXPIRED',expired_at=stamp(current))
                elif p['state']=='WORKING':
                    at = self._quote_time(q,current)
                    if at is None or at<=utcstamp(p['opened_at']) or q.ask_size<p['qty'] or q.ask_price*(1+slip)>p['entry']:
                        continue
                    p.update(state='OPEN',entry=round(q.ask_price*(1+slip),4),entry_ts=stamp(current),
                             entry_quote_ts=stamp(at),last_quote_ts=stamp(at))
                else:
                    at = self._validate_exit_quote(p,q,current)
                    if at is None:
                        continue
                    bid = q.bid_price
                    why,price = None,bid*(1-slip)
                    if bid<=p['stop']:
                        p['stop_triggered'] = True
                    trigger = p.get('reversal_triggered_at')
                    if p.get('reversal_exit_pending') and (not trigger or at>=utcstamp(trigger)):
                        why = 'THESIS_REVERSAL'
                    elif p.get('stop_triggered') and p.get('stop_order_type')=='STOP':
                        why = 'STOP'
                    elif p.get('stop_triggered') and price>=p['stop_limit']:
                        why = 'STOP_LIMIT'
                    elif not p.get('stop_triggered') and bid>=p['target']:
                        why,price = 'TAKE_PROFIT',p['target']
                    elif current>=utcstamp(p['exit_deadline']):
                        why = 'TIME_EXIT'
                    if why:
                        review = self._build_exit_close(p,price,why,current,at)
                    else:
                        p['last_quote_ts'] = stamp(at)
                p['version'] = int(p.get('version',0))+1
                self._persist(p,review,current,db=db)
            if p['state']!='OPEN' or snap['state']=='WORKING' or p.get('stop_triggered'):
                updates.append(p['state'])
            if review and review.exit_reason=='THESIS_REVERSAL' and notifications_out is not None:
                notifications_out.append(('THESIS_REVERSAL_CLOSED',p['event_id']))
        return updates

    def _persist(self,p,review,now,*,db):
        db.execute('UPDATE positions SET state=?,payload=? WHERE id=?',(p['state'],dump(p),'paper:'+p['event_id']))
        if review:
            if review.exit_reason=='THESIS_REVERSAL':
                from .scoreboard import make_reversal_exit_outcome
                self.store.insert_outcome(db,make_reversal_exit_outcome(p,review.exit_price,review.pnl,now,
                    slippage_bps=p.get("slippage_bps",self.cfg.backtest.slippage_bps),
                    fees_per_order_usd=p.get("fees_per_order_usd",self.cfg.backtest.fees_per_order_usd)))
            db.execute('INSERT INTO trade_reviews VALUES(?,?,?)',('paper:'+p['event_id'],stamp(now),dump(review)))
            session=f'paper-risk:{now.astimezone(TZ_ET).date()}'
            day=next(iter(self.store._payloads(db,'SELECT payload FROM daily_risk_state WHERE id=?',(session,))),
                     {'closed_trades':0,'realized_pnl':0.})
            day['closed_trades']+=1
            day['realized_pnl']=round(day['realized_pnl']+review.pnl,4)
            db.execute('INSERT OR REPLACE INTO daily_risk_state VALUES (?,?)',(session,dump(day)))

    def handle_thesis_change(self,underlying,new_direction,confidence,*,policy='close_only',min_confidence=.75,
                             quote_fetcher=None,now=None,divergence=False,trigger_version=None,db=None,
                             prefetched_quote=None,use_prefetched=False,notifications_out=None):
        if policy not in ('close_only','alert_only'):
            raise ValueError('UNSUPPORTED_REVERSAL_POLICY')
        if new_direction not in ('LONG','SHORT','WATCH'):
            return 'NONE'
        now = utcstamp(now or stamp())

        def active(conn):
            return next(iter(self.store._payloads(conn,"SELECT payload FROM positions WHERE mode='paper' AND state IN ('OPEN','WORKING') AND json_extract(payload,'$.underlying')=?",(underlying,))),None)

        if db is None:
            if not use_prefetched and quote_fetcher and rth(now) and new_direction!='WATCH' and policy=='close_only' and not divergence and confidence>=min_confidence:
                with self.store.connect() as conn:
                    pos = active(conn)
                if pos and pos['state']=='OPEN' and ('LONG' if pos['leverage']>0 else 'SHORT')!=new_direction:
                    q = self._fetch_quotes({pos['ticker']},quote_fetcher,2).get(pos['ticker'])
                    prefetched_quote = (pos['event_id'],pos['ticker'],q)
            notes = []
            with self.store.lock(PAPER_LOCK,timeout=1), self.store.connect(write=True) as conn:
                action = self.handle_thesis_change(underlying,new_direction,confidence,policy=policy,min_confidence=min_confidence,
                    now=now,divergence=divergence,trigger_version=trigger_version,db=conn,prefetched_quote=prefetched_quote,
                    use_prefetched=True,notifications_out=notes)
            if notifications_out is not None:
                notifications_out.extend(notes)
            return action

        p = active(db)
        if not p:
            return 'NONE'
        side = 'LONG' if p['leverage']>0 else 'SHORT'
        pending = bool(p.get('reversal_exit_pending'))
        review = note = None
        strong = confidence>=min_confidence and not divergence
        if policy=='alert_only':
            action = 'NONE' if side==new_direction else 'ALERT_ONLY'
        elif side==new_direction:
            action = 'NONE'
            if pending and strong and (not p.get('reversal_triggered_at') or now>utcstamp(p['reversal_triggered_at'])):
                pending = False
                for key in ('reversal_exit_pending','reversal_triggered_at','reversal_trigger_version','reversal_trigger_confidence'):
                    p.pop(key,None)
                db.execute('INSERT INTO audit_logs(at,kind,payload) VALUES(?,?,?)',
                           (stamp(now),'REVERSAL_PENDING_CLEARED',dump(dict(event_id=p['event_id'],trigger_version=trigger_version))))
        elif p['state']=='WORKING':
            action = 'REVERSAL_WATCH_ONLY'
            if strong:
                action = 'CANCELED_WORKING'
                p.update(state='EXPIRED',canceled_at=stamp(now),cancel_reason='THESIS_INVALIDATED' if new_direction=='WATCH' else 'THESIS_REVERSED')
        elif new_direction=='WATCH':
            action = 'WATCH_WARNING'
        elif not strong:
            action = 'REVERSAL_WATCH_ONLY'
        else:
            trigger = utcstamp(p['reversal_triggered_at']) if pending and p.get('reversal_triggered_at') else now
            q = None
            if prefetched_quote and prefetched_quote[:2]==(p['event_id'],p['ticker']):
                q = prefetched_quote[2]
            at = self._validate_exit_quote(p,q,now,trigger_ts=trigger)
            if at is not None:
                slip = p.get('slippage_bps',self.cfg.backtest.slippage_bps)/10000
                review = self._build_exit_close(p,q.bid_price*(1-slip),'THESIS_REVERSAL',now,at)
                action,note,pending = 'CLOSED_OPPOSITE','THESIS_REVERSAL_CLOSED',False
            else:
                if not pending:
                    note = 'THESIS_REVERSAL_PENDING'
                pending = True
                action = 'PENDING_REVERSAL_CLOSE'
                p.update(reversal_exit_pending=True,reversal_triggered_at=stamp(trigger),
                         reversal_trigger_confidence=confidence,reversal_trigger_version=trigger_version)
        if pending:
            p['thesis_warning'] = 'PENDING_REVERSAL_CLOSE'
        elif action in ('WATCH_WARNING','ALERT_ONLY','REVERSAL_WATCH_ONLY'):
            p['thesis_warning'] = action
        else:
            p.pop('thesis_warning',None)
        p['version'] = int(p.get('version',0))+1
        self._persist(p,review,now,db=db)
        if note and notifications_out is not None:
            notifications_out.append((note,p['event_id']))
        return action
