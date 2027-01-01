"""Broker adapter. Preview proves schema acceptance, not execution readiness."""
from datetime import timedelta
from hashlib import sha256
import math
from uuid import uuid4

from ..calendar_utils import TZ_ET
from ..schwab_executor import (build_limit_day_order, extract_order_id_from_response,
    TERMINAL_ORDER_STATUSES, ExecutionGuardError, validate_preview_response)
from ..schwab_readonly import _check_http_ok, fetch_account_snapshot
from .config import read_ai_event_live_enabled
from .dedup_filter import rth
from .etf_universe import assert_not_dual_etf_ticker, get_forbidden_dual_etf_tickers
from .models import TradeReviewRecord, utcstamp
from .storage import dump, stamp
from .technical import quote_is_fresh

# Terminal/queued parent is never proof that an exact-quantity child is working.
_WORKING = frozenset({'WORKING','ACCEPTED','QUEUED','AWAITING_STOP_CONDITION'})


def build_entry_limit_order(symbol,qty,limit_price,forbidden=()):
    assert_not_dual_etf_ticker(symbol,forbidden)
    if type(qty) is not int or qty not in (1,2):
        raise ExecutionGuardError('AI_QUANTITY_LIMIT')
    return build_limit_day_order(symbol,'BUY',qty,limit_price)


def build_standalone_stop_limit_order(symbol,qty,stop,limit,forbidden=()):
    assert_not_dual_etf_ticker(symbol,forbidden)
    if type(qty) is not int or qty not in (1,2) or not 0<limit<stop or not math.isfinite(stop):
        raise ExecutionGuardError('INVALID_STOP')
    return dict(build_limit_day_order(symbol,'SELL',qty,limit),orderType='STOP_LIMIT',duration='GOOD_TILL_CANCEL',stopPrice=f'{stop:.2f}')


def build_standalone_stop_order(symbol,qty,stop,stop_limit=None,*,stop_order_type='STOP_LIMIT',forbidden=()):
    if stop_order_type=='STOP_LIMIT':
        if stop_limit is None:
            raise ExecutionGuardError('MISSING_STOP_LIMIT')
        return build_standalone_stop_limit_order(symbol,qty,stop,stop_limit,forbidden)
    assert_not_dual_etf_ticker(symbol,forbidden)
    if stop_order_type!='STOP' or type(qty) is not int or qty not in (1,2) or not math.isfinite(stop) or stop<.01:
        raise ExecutionGuardError('INVALID_STOP')
    result=build_limit_day_order(symbol,'SELL',qty,stop)
    result['stopPrice']=result.pop('price')
    result.update(orderType='STOP',duration='GOOD_TILL_CANCEL')
    return result


def build_oco_protection_order(symbol,qty,target,stop,stop_limit,forbidden=(),*,stop_order_type='STOP_LIMIT'):
    loss = build_standalone_stop_order(symbol,qty,stop,stop_limit,stop_order_type=stop_order_type,forbidden=forbidden)
    if not target>stop:
        raise ExecutionGuardError('INVALID_TARGET')
    profit = dict(build_limit_day_order(symbol,'SELL',qty,target),duration='GOOD_TILL_CANCEL')
    return dict(orderStrategyType='OCO',childOrderStrategies=[profit,loss])


def build_trigger_oco_bracket_order(plan,forbidden=(),*,stop_order_type=None):
    entry = build_entry_limit_order(plan.ticker,plan.qty,plan.entry,forbidden)
    if not plan.stop<plan.entry<plan.target:
        raise ExecutionGuardError('INVALID_BRACKET')
    bracket = build_oco_protection_order(plan.ticker,plan.qty,plan.target,plan.stop,plan.stop_limit,forbidden,
                                         stop_order_type=stop_order_type or plan.stop_order_type)
    return dict(entry,orderStrategyType='TRIGGER',childOrderStrategies=[bracket])


def _walk(order):
    yield order
    for child in order.get('childOrderStrategies') or []:
        yield from _walk(child)


def _legs(order,symbol,side):
    legs = order.get('orderLegCollection') or []
    return len(legs)==1 and legs[0].get('instruction')==side and legs[0].get('instrument',{}).get('symbol')==symbol


def _qty(raw):
    v = float(raw)
    if not math.isfinite(v) or v not in (0,1,2):
        raise ValueError('BROKER_QUANTITY_UNKNOWN')
    return int(v)


def _fill_notional(orders):
    total = 0.
    for order in orders:
        filled = _qty(order.get('filledQuantity'))
        legs = [leg for activity in order.get('orderActivityCollection', [])
                if activity.get('activityType')=='EXECUTION' and activity.get('executionType')=='FILL'
                for leg in activity.get('executionLegs', [])]
        if sum(_qty(leg['quantity']) for leg in legs)!=filled:
            raise ExecutionGuardError('MISSING_FILL_DETAILS')
        for leg in legs:
            px=float(leg['price'])
            if not math.isfinite(px) or px<=0:
                raise ExecutionGuardError('INVALID_FILL_PRICE')
            total+=px*_qty(leg['quantity'])
    return total


class LiveExecutor:
    def __init__(self,client,config,dual_cfg,secrets,store,risk,env_path,quote,*,confirm=False,alert=None):
        self.client,self.cfg,self.dual_cfg,self.secrets,self.store,self.risk = client,config,dual_cfg,secrets,store,risk
        self.env,self.quote,self.confirm,self.alert=env_path,quote,confirm,alert or (lambda *a:None)
        self.forbidden=get_forbidden_dual_etf_tickers(dual_cfg)

    def _scope(self):
        a,b = self.secrets.ai_event_schwab_account_hash,self.secrets.schwab_account_hash
        if a and b and a!=b:
            return a,False
        # Without explicit prior opt-in, no fallback to the legacy account in live mode.
        if (a and b and a==b and not self.cfg.execution.require_dedicated_account
                and self.secrets.ai_event_allow_shared_account.casefold()=='true'):
            return a,True
        raise ExecutionGuardError('DEDICATED_ACCOUNT_REQUIRED')

    @staticmethod
    def _fingerprint(account):
        return sha256(account.encode()).hexdigest()

    def _spec(self,plan):
        return (build_trigger_oco_bracket_order(plan,self.forbidden) if self.cfg.execution.protection_style=='trigger_oco'
                else build_entry_limit_order(plan.ticker,plan.qty,plan.entry,self.forbidden))

    def _preview(self,account,spec):
        result = _check_http_ok(self.client.preview_order(account,spec),'AI 预检',secrets=(account,))
        if not isinstance(result,dict) or not isinstance(result.get('orderStrategy'),dict):
            raise ExecutionGuardError('UNCONFIRMED_PREVIEW')
        if validate_preview_response(result,'AI 预检',secrets=(account,)):
            raise ExecutionGuardError('PREVIEW_HAS_WARNINGS')

    def verify_broker_capabilities(self,plan):
        a,_ = self._scope()
        self._preview(a,self._spec(plan))
        if self.cfg.execution.protection_style=='post_fill_oco':
            self._preview(a,build_oco_protection_order(plan.ticker,plan.qty,plan.target,plan.stop,plan.stop_limit,self.forbidden,stop_order_type=plan.stop_order_type))
        # Never promote a preview response to evidence of actual child activation/partial fills.
        self.store.set_flag('broker_preview_accepted',True)
        return 'PREVIEW_ACCEPTED_ONLY'

    def readiness(self,now):
        account,shared=self._scope()
        if not self.confirm or not read_ai_event_live_enabled(self.env) or not rth(now):
            raise ExecutionGuardError('LIVE_DISABLED_OR_OUTSIDE_RTH')
        if self.store.flag('execution_frozen',False):
            raise ExecutionGuardError('RECONCILIATION_REQUIRED')
        verified = self.store.flag('broker_capability_verified')
        if not isinstance(verified,dict) or verified.get('account_fingerprint')!=self._fingerprint(account) or verified.get('style')!=self.cfg.execution.protection_style or not verified.get('execution_evidence_id'):
            raise ExecutionGuardError('BROKER_PROTECTION_NOT_VERIFIED')
        with self.store.connect() as db:
            reviewed = self.store._payloads(db,'SELECT payload FROM trade_reviews')
            days = self.store._payloads(db,"SELECT payload FROM daily_risk_state WHERE id LIKE 'paper-observation:%'")
        if (sum(r['mode']=='paper' for r in reviewed)<self.cfg.execution.min_paper_trades_before_live
                or len(days)<self.cfg.execution.min_paper_days_before_live):
            raise ExecutionGuardError('PAPER_VALIDATION_NOT_COMPLETE')
        return account,shared

    def _orders(self,account,now):
        response = self.client.get_orders_for_account(account,max_results=500,from_entered_datetime=now-timedelta(days=60),to_entered_datetime=now+timedelta(minutes=1))
        data = _check_http_ok(response,'AI 对账',secrets=(account,))
        if not isinstance(data,list) or len(data)>=500 or any(not isinstance(o,dict) for o in data):
            raise ExecutionGuardError('ORDER_LIST_UNVERIFIED')
        return [o for root in data for o in _walk(root)]

    def _position(self,account,symbol):
        snap=fetch_account_snapshot(self.client,configured_account_hash=account,managed_tickers=(symbol,))
        positions=[p for p in snap.positions if p.symbol==symbol]
        if any(p.short_quantity!=0 or p.asset_type not in ('EQUITY','ETF','COLLECTIVE_INVESTMENT') for p in positions):
            raise ExecutionGuardError('POSITION_OWNERSHIP_UNVERIFIED')
        return _qty(sum(p.long_quantity for p in positions))

    def _read(self,account,oid):
        data = _check_http_ok(self.client.get_order(oid,account),'AI 订单核实',secrets=(account,))
        if not isinstance(data,dict) or str(data.get('orderId'))!=str(oid):
            raise ExecutionGuardError('ORDER_ID_MISMATCH')
        return data

    def _freeze(self,event_id,code):
        self.store.set_flag('execution_frozen',True)
        self.store.audit(code,{'event_id':event_id})
        self.alert('RECONCILIATION_REQUIRED',event_id)

    def _place(self,account, spec, event_id, role, now):
        intent=uuid4().hex
        obj=dict(role=role,event_id=event_id,at=stamp(now),status='INTENT')
        with self.store.connect(write=True) as db:
            db.execute('INSERT INTO orders VALUES(?,?,?,?)',(intent,event_id,'INTENT',dump(obj)))
        try:
            response=self.client.place_order(account,spec)
            # Unstructured 4xx/5xx and network errors are never treated as proof of no order.
            oid=extract_order_id_from_response(response,expected_account_hash=account,secrets=(account,))
        except Exception:
            oid=None
            obj.update(status='RECONCILIATION_REQUIRED')
        else:
            obj.update(status='SUBMITTED',order_id=oid)
        with self.store.connect(write=True) as db:
            db.execute('UPDATE orders SET status=?,payload=? WHERE id=?',(obj['status'],dump(obj),intent))
        if not oid:
            self._freeze(event_id,'UNKNOWN_SUBMISSION')
            try:
                self._orders(account,now)
                fetch_account_snapshot(self.client,configured_account_hash=account)
            except Exception:
                self.store.audit('RECONCILIATION_READ_FAILED',{'event_id':event_id})
        return oid

    def _has_intent(self,event_id=None):
        with self.store.connect() as db:
            rows=db.execute('SELECT event_id,status FROM orders').fetchall()
        return any((event_id is not None and e==event_id) or s in ('INTENT','RECONCILIATION_REQUIRED') for e,s in rows)

    def _has_unresolved(self,event_id):
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM orders WHERE event_id=? AND status IN ('INTENT','RECONCILIATION_REQUIRED') LIMIT 1",(event_id,)).fetchone() is not None

    def _save(self,p):
        with self.store.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO positions VALUES(?,?,?,?)',('live:'+p['event_id'],'live',p['state'],dump(p)))

    def execute_trade_plan(self,plan,now,*,mode='preview',clock=None):
        from datetime import datetime, timezone
        clock = clock or (lambda: datetime.now(timezone.utc))
        if plan.action!='BUY':
            return 'WATCH'
        if mode=='preview':
            account = self.secrets.ai_event_schwab_account_hash or self.secrets.schwab_account_hash
            if not account:
                return 'ACCOUNT_REQUIRED'
            self._preview(account,self._spec(plan))
            return 'PREVIEW_OK_ONLY'
        if mode!='live':
            raise ExecutionGuardError('INVALID_MODE')
        with self.store.lock('ai_event_live.lock', timeout=1.0):
            account,shared=self.readiness(now)
            if self._has_intent(plan.event_id):
                return 'INTENT_EXISTS'
            from ..schwab_executor import inspect_active_broker_orders
            acct=fetch_account_snapshot(self.client,configured_account_hash=account,managed_tickers=tuple(self.dual_cfg.managed_execution_tickers()))
            current=self._orders(account,now)
            if any(o.get('status') not in TERMINAL_ORDER_STATUSES and any(
                   x.get('instrument',{}).get('symbol')==plan.ticker for x in o.get('orderLegCollection',())) for o in current):
                return 'ORDER_CONFLICT'
            inspection=inspect_active_broker_orders(self.client,account,{plan.ticker},now,secrets=(account,))
            veto=self.risk.evaluate_pre_trade(plan,now,mode='live',account=acct,inspection=inspection,shared=shared)
            if veto:
                return veto
            spec=self._spec(plan)
            self._preview(account,spec)
            q=self.quote(plan.ticker)
            now=clock()
            self.readiness(now)
            if (now>=plan.entry_deadline or not quote_is_fresh(q,now) or q.spread_bps>self.cfg.decision.max_spread_bps
                    or q.bid_price<=plan.stop or q.ask_price>=plan.target):
                return 'STALE_OR_INVALID_ENTRY'
            p=dict(plan.to_dict(),state='SUBMITTING',mode='live',opened_at=stamp(now),protection='UNCONFIRMED',account_fingerprint=self._fingerprint(account))
            self._save(p)
            oid=self._place(account,spec,plan.event_id,'ENTRY',now)
            p.update(state='ENTRY_PENDING' if oid else 'RECONCILIATION_REQUIRED',entry_order=oid)
            self._save(p)
            return p['state']

    def _active_sells(self,account,p,now):
        return [o for o in self._orders(account,now) if _legs(o,p['ticker'],'SELL') and o.get('status') not in TERMINAL_ORDER_STATUSES]

    def _exit_limit(self,account,p,qty,now):
        if not rth(now) or qty<=0 or self._position(account,p['ticker'])!=qty or self._active_sells(account,p,now):
            raise ExecutionGuardError('SELL_QUANTITY_OR_ACTIVE_ORDER_UNCERTAIN')
        q=self.quote(p['ticker'])
        if not quote_is_fresh(q,now):
            raise ExecutionGuardError('EXIT_QUOTE_UNAVAILABLE')
        assert_not_dual_etf_ticker(p['ticker'],self.forbidden)
        oid=self._place(account,build_limit_day_order(p['ticker'],'SELL',qty,q.bid_price*.997),p['event_id'],'EXIT',now)
        p.update(state='EXIT_PENDING' if oid else 'RECONCILIATION_REQUIRED',exit_order=oid)

    def _manage(self,account,p,now):
        if p.get('account_fingerprint')!=self._fingerprint(account):
            raise ExecutionGuardError('POSITION_ACCOUNT_MISMATCH')
        if not p.get('entry_order') or not p.get('event_id') or self._has_unresolved(p['event_id']):
            raise ExecutionGuardError('INTENT_NEEDS_RECONCILIATION')
        ticker=p['ticker']
        stop_type=p.get('stop_order_type','STOP_LIMIT')
        assert_not_dual_etf_ticker(ticker,self.forbidden)
        entry=self._read(account,p['entry_order'])
        entry_fill=_qty(entry.get('filledQuantity'))
        terminal=entry.get('status') in TERMINAL_ORDER_STATUSES
        if not terminal:
            if entry_fill:
                p['protection']='PARTIAL_ENTRY_NEEDS_CHECK'
                self.alert('PARTIAL_FILL_UNVERIFIED',p['event_id'])
            if now>=utcstamp(p['entry_deadline']) and not p.get('entry_cancel_requested'):
                p['entry_cancel_requested']=True
                self._save(p)
                self.client.cancel_order(p['entry_order'],account)
            return
        if not entry_fill:
            p.update(state='EXPIRED',protection='NO_FILL')
            return
        tree = list(_walk(entry))[1:]
        protection_root = self._read(account,p['protection_order']) if p.get('protection_order') else None
        if protection_root:
            tree += list(_walk(protection_root))
        fallback = self._read(account,p['fallback_order']) if p.get('fallback_order') else None
        if fallback:
            tree.append(fallback)
        sells = [x for x in tree if _legs(x,ticker,'SELL')]
        if p.get('exit_order'):
            exit_order=self._read(account,p['exit_order'])
            if not _legs(exit_order,ticker,'SELL'):
                raise ExecutionGuardError('UNEXPECTED_EXIT_SYMBOL')
            sells.append(exit_order)
        if len({str(o.get('orderId')) for o in sells})!=len(sells):
            raise ExecutionGuardError('EXIT_IDS_NOT_UNIQUE')
        exit_fill=sum(_qty(o.get('filledQuantity')) for o in sells)
        qty=entry_fill-exit_fill
        if qty<0 or self._position(account,ticker)!=qty:
            raise ExecutionGuardError('BROKER_POSITION_MISMATCH')
        active=[o for o in sells if o.get('status') not in TERMINAL_ORDER_STATUSES]
        if qty==0:
            if active or self._active_sells(account,p,now):
                raise ExecutionGuardError('UNEXPECTED_ACTIVE_EXIT')
            cost = _fill_notional([entry])
            proceeds = _fill_notional(sells)
            pnl = round(proceeds - cost - 2*self.cfg.backtest.fees_per_order_usd,4)
            p.update(state='CLOSED',protection='POSITION_FLAT',closed_at=stamp(now),filled_qty=entry_fill,pnl=pnl)
            review = TradeReviewRecord(p['event_id'],'live',ticker,'BROKER_EXIT_ESTIMATED_FEES',now,pnl,
                                       proceeds/entry_fill,(now-utcstamp(p['opened_at'])).total_seconds()/3600)
            with self.store.connect(write=True) as db:
                db.execute('INSERT OR REPLACE INTO trade_reviews VALUES (?,?,?)',('live:'+p['event_id'],stamp(now),dump(review)))
            return
        if p.get('exit_order'):
            if exit_order.get('status') in TERMINAL_ORDER_STATUSES:
                raise ExecutionGuardError('TIME_EXIT_INCOMPLETE')
            return
        if now>=utcstamp(p['exit_deadline']):
            if not rth(now):
                self.alert('OVERDUE_OUTSIDE_RTH',p['event_id'])
                return
            for leg in active:
                oid=str(leg.get('orderId') or '')
                if not oid.isdecimal():
                    raise ExecutionGuardError('NO_CHILD_ORDER_ID')
                if oid not in p.get('cancel_requested',[]):
                    p.setdefault('cancel_requested',[]).append(oid)
                    self._save(p)
                    self.client.cancel_order(oid,account)
            if not active:
                self._exit_limit(account,p,qty,now)
            return
        if not sells and self.cfg.execution.protection_style=='post_fill_oco' and not p.get('protection_order'):
            if self._active_sells(account,p,now):
                raise ExecutionGuardError('UNTRACKED_EXIT_FOUND')
            spec=build_oco_protection_order(ticker,qty,p['target'],p['stop'],p['stop_limit'],self.forbidden,stop_order_type=stop_type)
            p['protection_order']=self._place(account,spec,p['event_id'],'OCO',now)
            if not p['protection_order']:
                raise ExecutionGuardError('PROTECTION_OUTCOME_UNKNOWN')
            p['protection']='PENDING_CONFIRMATION'
            return
        # A known terminal rejection with no fills is materially different from a timeout.
        rejected = (protection_root is not None and protection_root.get('status')=='REJECTED'
                    and all(o.get('status')=='REJECTED' and _qty(o.get('filledQuantity'))==0 for o in sells if o is not fallback))
        if rejected and not active and rth(now) and not self._active_sells(account,p,now):
            if self.cfg.execution.allow_standalone_stop_fallback and not fallback and not p.get('fallback_order'):
                stop_spec=build_standalone_stop_order(ticker,qty,p['stop'],p['stop_limit'],stop_order_type=stop_type,forbidden=self.forbidden)
                p['fallback_order']=self._place(account,stop_spec,p['event_id'],'FALLBACK_STOP',now)
                if not p['fallback_order']:
                    raise ExecutionGuardError('FALLBACK_UNKNOWN')
                p['protection']='FALLBACK_PENDING'
                return
            if fallback and fallback.get('status')=='REJECTED' and _qty(fallback.get('filledQuantity'))==0:
                self.alert('RECONCILIATION_REQUIRED',p['event_id'])
                self._exit_limit(account,p,qty,now)
                return
        stops=[x for x in active if x.get('orderType')==stop_type and x.get('status') in _WORKING
               and _qty(x.get('remainingQuantity'))==qty and abs(float(x.get('stopPrice'))-p['stop'])<.005
               and (stop_type=='STOP' or abs(float(x.get('price'))-p['stop_limit'])<.005)]
        targets=[x for x in active if x.get('orderType')=='LIMIT' and x.get('status') in _WORKING
                 and _qty(x.get('remainingQuantity'))==qty and abs(float(x.get('price'))-p['target'])<.005]
        if len(stops)!=1 or (fallback is None and len(targets)!=1):
            raise ExecutionGuardError('ACTIVE_PROTECTION_NOT_CONFIRMED')
        p.update(state='OPEN',protection='BROKER_STOP_ACTIVE',filled_qty=entry_fill)
        if not rth(now):
            q=self.quote(ticker)
            if quote_is_fresh(q,now) and q.bid_price<=p['stop']:
                self.alert('EXTENDED_HOURS_STOP_BREACH',p['event_id'])

    def reconcile_live_positions(self,now):
        # Existing protection and exits are not gated by the new-entry switch.
        with self.store.lock('ai_event_live.lock', timeout=1.0):
            with self.store.connect() as db:
                rows=self.store._payloads(db,"SELECT payload FROM positions WHERE mode='live' AND state NOT IN ('CLOSED','EXPIRED')")
            if not rows:
                return 0
            account,_=self._scope()
            for p in rows:
                try:
                    self._manage(account,p,now)
                except Exception:
                    if p['state']!='RECONCILIATION_REQUIRED':
                        self._freeze(p['event_id'], 'POSITION_PROTECTION_UNCERTAIN')
                    p.update(state='RECONCILIATION_REQUIRED',protection='UNKNOWN')
                self._save(p)
            return len(rows)
