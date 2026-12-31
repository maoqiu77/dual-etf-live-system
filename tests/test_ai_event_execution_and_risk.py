from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dual_etf_live.config import AppConfig,PortfolioConfig
from dual_etf_live.schwab_executor import ExecutionGuardError
from dual_etf_live.ai_event.config import AiEventSecrets
from dual_etf_live.ai_event.executor import LiveExecutor,build_trigger_oco_bracket_order
from dual_etf_live.ai_event.models import TradePlan
from dual_etf_live.ai_event.paper_broker import PaperBroker
from dual_etf_live.ai_event.risk import RiskManager
from dual_etf_live.ai_event.storage import AiEventStore
from .test_ai_event_monitor import CFG,NOW


def plan(**updates):
    return replace(TradePlan('event',NOW,'BUY','test','NVDA','NVDL','LONG',2,1,100.,104.,98.,97.5,1.5,
                             NOW+timedelta(seconds=90),NOW+timedelta(hours=1)),**updates)


def quote(now,bid,ask):
    return SimpleNamespace(ask_price=ask,bid_price=bid,quote_time_ms=round(now.timestamp()*1000),
                           spread_bps=10.,security_status='Normal',bid_size=100,ask_size=100)


@pytest.fixture
def fixture(tmp_path):
    store=AiEventStore(tmp_path/'ai_event.db')
    dual=AppConfig(PortfolioConfig(1200.))
    risk=RiskManager(store,CFG,dual)
    paper=PaperBroker(store,CFG,risk)
    return SimpleNamespace(store=store,risk=risk,paper=paper,dual=dual)


def test_paper_fills_later_quote_and_one_entry(fixture):
    p=plan()
    assert fixture.paper.submit(p,NOW)=='WORKING'
    assert fixture.paper.submit(p,NOW)=='EVENT_ALREADY_TRADED'
    assert fixture.paper.reconcile_open_positions(lambda s:quote(NOW,99.8,99.85),NOW)==[]
    t=NOW+timedelta(seconds=5)
    assert fixture.paper.reconcile_open_positions(lambda s:quote(t,99.8,99.85),t)==['OPEN']
    t+=timedelta(seconds=5)
    assert fixture.paper.reconcile_open_positions(lambda s:quote(t,90,91),t)==['OPEN']  # A gapped stop-limit is not a fill.
    t=NOW+timedelta(hours=1,seconds=2)
    assert fixture.paper.reconcile_open_positions(lambda s:quote(t,90,91),t)==['CLOSED']
    rows=fixture.store.dashboard()['reviews']
    assert len(rows)==1 and rows[0]['exit_reason']=='TIME_EXIT' and rows[0]['pnl']<0


def test_sizing_stop_and_underlying(fixture):
    assert fixture.risk.evaluate_pre_trade(plan(qty=2),NOW) is None
    assert fixture.risk.evaluate_pre_trade(plan(qty=3),NOW)=='SHARE_LIMIT'
    assert fixture.risk.evaluate_pre_trade(plan(ticker='SPY'),NOW)=='ETF_NOT_ALLOWED'
    assert fixture.risk.evaluate_pre_trade(plan(ticker='TSLL'),NOW)=='EXPOSURE_MISMATCH'
    assert fixture.risk.evaluate_pre_trade(plan(entry=550,target=560,stop=540,stop_limit=539),NOW)=='AI_BUDGET_LIMIT'
    assert fixture.risk.evaluate_pre_trade(plan(stop=80,stop_limit=81),NOW)=='INVALID_LEVELS'
    assert fixture.paper.submit(plan(),NOW)=='WORKING'
    assert fixture.risk.evaluate_pre_trade(plan(event_id='new'),NOW)=='UNDERLYING_COOLDOWN'


def test_bracket_payload_and_unknown_freeze(fixture,tmp_path):
    p=plan()
    spec=build_trigger_oco_bracket_order(p)
    assert spec['orderStrategyType']=='TRIGGER' and spec['orderType']=='LIMIT'
    oco=spec['childOrderStrategies'][0]
    assert oco['orderStrategyType']=='OCO'
    assert [(o['orderType'],o['orderLegCollection'][0]['instruction'],o['duration']) for o in oco['childOrderStrategies']]==[
        ('LIMIT','SELL','GOOD_TILL_CANCEL'),('STOP_LIMIT','SELL','GOOD_TILL_CANCEL')]
    client=Mock()
    client.place_order.side_effect=TimeoutError
    ex=LiveExecutor(client,CFG,fixture.dual,AiEventSecrets(),fixture.store,fixture.risk,tmp_path/'.env',Mock())
    assert ex._place('account',spec,'event','ENTRY',NOW) is None
    assert fixture.store.flag('execution_frozen') is True and ex._has_intent('event')
    assert client.place_order.call_count==1 and not client.cancel_order.called


def test_preview_does_not_grant_production(fixture,tmp_path):
    env=tmp_path/'.env'
    env.write_text('AI_EVENT_LIVE_TRADING_ENABLED=true\nSCHWAB_LIVE_TRADING_ENABLED=true\n')
    client=Mock()
    response=client.preview_order.return_value
    response.status_code=200
    response.json.return_value={'orderStrategy':{'status':'ACCEPTED'}}
    secrets=AiEventSecrets(ai_event_schwab_account_hash='new',schwab_account_hash='old')
    ex=LiveExecutor(client,CFG,fixture.dual,secrets,fixture.store,fixture.risk,env,Mock(),confirm=True)
    assert ex.verify_broker_capabilities(plan())=='PREVIEW_ACCEPTED_ONLY'
    assert fixture.store.flag('broker_preview_accepted') and not fixture.store.flag('broker_capability_verified')
    with pytest.raises(ExecutionGuardError,match='BROKER_PROTECTION_NOT_VERIFIED'):
        ex.execute_trade_plan(plan(),NOW,mode='live')
    assert not client.place_order.called
    ex.secrets=replace(secrets,ai_event_schwab_account_hash='old')
    with pytest.raises(ExecutionGuardError,match='DEDICATED_ACCOUNT_REQUIRED'):
        ex.readiness(NOW)


def test_live_cash_is_settled_and_not_margin_buying_power(fixture):
    from dual_etf_live.schwab_readonly import parse_account_snapshot
    from dual_etf_live.schwab_executor import ActiveOrdersInspection
    def account(settled,bal=2000):
        return parse_account_snapshot({'securitiesAccount':{'type':'CASH','currentBalances':{
            'cashBalance':bal,'settledFunds':settled,'buyingPower':100000.,'cashAvailableForTrading':bal}}},'acct')
    orders=ActiveOrdersInspection([],0.,False)
    assert fixture.risk.evaluate_pre_trade(plan(),NOW,mode='live',account=account(99),inspection=orders)=='OWN_SETTLED_CASH_LIMIT'
    assert fixture.risk.evaluate_pre_trade(plan(),NOW,mode='live',account=account(150),inspection=orders) is None
    assert fixture.risk.evaluate_pre_trade(plan(),NOW,mode='live',account=account(1250),inspection=orders,shared=True)=='OWN_SETTLED_CASH_LIMIT'


def test_time_exit_does_not_overlap_broker_stop(fixture,tmp_path,monkeypatch):
    client=Mock()
    identities=AiEventSecrets(ai_event_schwab_account_hash='new',schwab_account_hash='old')
    ex=LiveExecutor(client,CFG,fixture.dual,identities,fixture.store,fixture.risk,tmp_path/'.env',Mock())
    p={**plan().to_dict(),'state':'OPEN','opened_at':NOW.isoformat(),'entry_order':'1','account_fingerprint':ex._fingerprint('new')}
    inst={'instruction':'SELL','instrument':{'symbol':'NVDL'}}
    leg={'orderId':2,'filledQuantity':0,'status':'WORKING','orderLegCollection':[inst]}
    monkeypatch.setattr(ex,'_read',lambda acct,oid:{'orderId':1,'status':'FILLED','filledQuantity':1,'childOrderStrategies':[leg]})
    monkeypatch.setattr(ex,'_position',lambda *a:1)
    exit_limit=Mock()
    monkeypatch.setattr(ex,'_exit_limit',exit_limit)
    ex._manage('new',p,NOW+timedelta(hours=1))
    client.cancel_order.assert_called_once_with('2','new')
    exit_limit.assert_not_called()
    leg['status']='CANCELED'
    ex._manage('new',p,NOW+timedelta(hours=1,seconds=10))
    assert exit_limit.call_args.args[2]==1


def test_market_stop_gap_and_optional_single_underlying(fixture):
    p=plan(stop_order_type='STOP')
    stop_leg=build_trigger_oco_bracket_order(p)['childOrderStrategies'][0]['childOrderStrategies'][1]
    assert stop_leg['orderType']=='STOP' and stop_leg['stopPrice']=='98.00' and 'price' not in stop_leg
    assert fixture.paper.submit(p,NOW)=='WORKING'
    another=plan(event_id='other',underlying='ANT',ticker='ANTQ',direction='SHORT')
    narrowed=replace(CFG,risk=replace(CFG.risk,max_daily_underlyings=1))
    assert RiskManager(fixture.store,narrowed,fixture.dual).evaluate_pre_trade(another,NOW)=='DAILY_UNDERLYING_LIMIT'
    assert fixture.risk.evaluate_pre_trade(another,NOW) is None
    t=NOW+timedelta(seconds=5)
    assert fixture.paper.reconcile_open_positions(lambda s:quote(t,99.8,99.85),t)==['OPEN']
    t+=timedelta(seconds=5)
    assert fixture.paper.reconcile_open_positions(lambda s:quote(t,90,91),t)==['CLOSED']
    review=fixture.store.dashboard()['reviews'][0]
    assert review['exit_reason']=='STOP' and review['exit_price']<90


def test_three_distinct_entries_and_no_fourth_after_release(fixture):
    assert (CFG.risk.max_open_positions,CFG.risk.max_daily_underlyings,CFG.risk.max_daily_trades)==(3,3,3)
    for i,(underlying,ticker) in enumerate((('NVDA','NVDL'),('ANT','ANTC'),('TSLA','TSLL'))):
        assert fixture.paper.submit(plan(event_id=f'event-{i}',underlying=underlying,ticker=ticker),NOW)=='WORKING'
    fourth=plan(event_id='fourth',underlying='AAPL',ticker='AAPU')
    assert fixture.risk.evaluate_pre_trade(fourth,NOW)=='POSITION_LIMIT'
    t=NOW+timedelta(seconds=90)
    assert fixture.paper.reconcile_open_positions(lambda _:None,t)==['EXPIRED']*3
    fourth=replace(fourth,created_at=t,entry_deadline=t+timedelta(seconds=90))
    assert fixture.risk.evaluate_pre_trade(fourth,t)=='DAILY_UNDERLYING_LIMIT'
    wider=replace(CFG,risk=replace(CFG.risk,max_daily_underlyings=4))
    assert RiskManager(fixture.store,wider,fixture.dual).evaluate_pre_trade(fourth,t)=='DAILY_TRADE_LIMIT'


def test_five_observation_days_and_three_closed_trades(fixture,tmp_path):
    from dual_etf_live.ai_event.storage import dump,stamp
    env=tmp_path/'.env'
    env.write_text('AI_EVENT_LIVE_TRADING_ENABLED=true\n')
    assert (CFG.execution.min_paper_days_before_live,CFG.execution.min_paper_trades_before_live)==(5,3)
    identities=AiEventSecrets(ai_event_schwab_account_hash='new',schwab_account_hash='old')
    ex=LiveExecutor(Mock(),CFG,fixture.dual,identities,fixture.store,fixture.risk,env,Mock(),confirm=True)
    fixture.store.set_flag('broker_capability_verified',{'account_fingerprint':ex._fingerprint('new'),
                           'style':'trigger_oco','execution_evidence_id':'offline-fixture'})
    with fixture.store.connect(write=True) as db:
        for i in range(4):
            db.execute('INSERT INTO daily_risk_state VALUES (?,?)',(f'paper-observation:{i}',dump({'observed':True})))
        for i in range(3):
            db.execute('INSERT INTO trade_reviews VALUES (?,?,?)',(f'paper:{i}',stamp(NOW),dump({'mode':'paper'})))
    with pytest.raises(ExecutionGuardError,match='PAPER_VALIDATION_NOT_COMPLETE'):
        ex.readiness(NOW)
    with fixture.store.connect(write=True) as db:
        db.execute('INSERT INTO daily_risk_state VALUES (?,?)',('paper-observation:4',dump({'observed':True})))
    assert ex.readiness(NOW)==('new',False)
    env.write_text('AI_EVENT_LIVE_TRADING_ENABLED=false\n')
    with pytest.raises(ExecutionGuardError,match='LIVE_DISABLED'):
        ex.readiness(NOW)
    ex.client.place_order.assert_not_called()
