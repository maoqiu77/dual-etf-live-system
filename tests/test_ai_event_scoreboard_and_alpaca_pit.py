import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from dual_etf_live.ai_event import scoreboard as sc,pit_export as pit
from dual_etf_live.ai_event.backtest import demo_fixture,run_historical_backtest
from dual_etf_live.ai_event.technical import Bar
from dual_etf_live.calendar_utils import get_session_close_utc
from .test_ai_event_execution_and_risk import fixture,plan,quote
from .test_ai_event_web_search import worker,ASSET,PRE,NOW,CFG


def bar(end,px,opening=None):
    return Bar(end-sc.STEP,end,opening or px,max(px,opening or px),min(px,opening or px),px,100)


@pytest.mark.parametrize('sym,at,expected', [('SP500',PRE,PRE+timedelta(minutes=55)),('NVDA',NOW+timedelta(seconds=1),NOW+sc.STEP)])
def test_anchor_and_settlement(fixture,sym,at,expected):
    db=fixture.store
    x=dict(ASSET,underlying=sym)
    db.apply_watchlist_updates([x],trigger_kind='PREMARKET',trigger_event_id='a',now=at)
    db.backfill_watchlist_outcomes();db.backfill_watchlist_outcomes()
    row,=db.pending_signal_outcomes()
    assert sc.anchor(at)[0]==expected
    def bars(symbol,now,*,intraday):
        if intraday:
            return [bar(expected-sc.STEP,55),bar(expected,100,50),bar(expected+sc.STEP,150,100),bar(expected+6*sc.STEP,105)]
        return [bar(get_session_close_utc(NOW.date()+timedelta(days=i)),102 if symbol=='SPY' else 107) for i in range(4)]
    market=SimpleNamespace(bars=bars)
    assert sc.settle_signal_outcomes(db,market,at)==0
    assert not db.pending_signal_outcomes()[0].get('anchor_at')
    sc.settle_signal_outcomes(db,market,NOW+timedelta(days=2))
    db.record_signal_outcome(dict(row,plan_action='BUY'))
    assert db.pending_signal_outcomes()[0]['hit_t1']
    assert sc.settle_signal_outcomes(db,market,NOW+timedelta(days=4))==1
    result,=db.all_signal_outcomes()
    assert result['base_price']==100 and result['ret_30m_pct']==5 and result['plan_action']=='BUY'
    assert result['directional_score_t3_pct']==(2 if sym=='SP500' else 5)
    assert result['excess_t1_pct']==(None if sym=='SP500' else 5)
    assert not db.pending_signal_outcomes()


def test_wire_and_veto(fixture):
    w=worker(fixture)
    w._sync_watchlist([dict(ASSET,event_time=(NOW-timedelta(minutes=1)).isoformat())],'INTRADAY','event',NOW,legacy_would_stall=True)
    c=SimpleNamespace(id='event',headline='test',kind='corporate')
    w._track_plan(c,replace(plan(),action='WATCH',reason='PRICED_IN'))
    assert w.store.dashboard(NOW)['scoreboard']['summary']['legacy_rescued_count']==1
    assert all(x['veto_reason']=='PRICED_IN' for x in w.store.all_signal_outcomes())
    t=get_session_close_utc(NOW.date()+timedelta(days=3))
    m=SimpleNamespace(bars=lambda *a,**kw:[bar(NOW+2*sc.STEP,100),bar(t,95)])
    sc.settle_signal_outcomes(w.store,m,t)
    assert w.store.dashboard(t)['scoreboard']['summary']['veto_saved_rate_pct']==100


@pytest.mark.parametrize('px,saved',[(105,False),(98,True)])
def test_hold(fixture,px,saved):
    b=fixture.paper;t=NOW+timedelta(seconds=10)
    b.submit(plan(stop_order_type='STOP'),NOW)
    b.reconcile_open_positions(lambda _:quote(t,99,99.5),t)
    b.handle_thesis_change('NVDA','SHORT',.9,now=t,quote_fetcher=lambda _:quote(t,100,101))
    row,=fixture.store.pending_signal_outcomes()
    assert row['kind']=='REVERSAL_EXIT'
    sc.replay_hold(row,[bar(NOW+sc.STEP,100),bar(NOW+2*sc.STEP,px)],CFG,NOW+timedelta(hours=2))
    assert (row['saved_pnl_usd']>0)==saved


def test_news_vintages():
    x=dict(id=1,created_at=NOW.isoformat(),updated_at=NOW.isoformat(),headline='NVDA beats earnings estimates',symbols=['NVDA'])
    pages=[dict(news=[x,dict(x,id=2,updated_at=(NOW+timedelta(seconds=1)).isoformat()),dict(x,created_at=None)],next_page_token='p'),
           dict(news=[dict(x,id=3),dict(x,id=4,headline='random')])]
    fetch=Mock(side_effect=[(200,{},json.dumps(p)) for p in pages])
    rows,stats=pit.fetch_alpaca_historical_news('test','test',PRE,NOW,fetcher=fetch,limiter=Mock())
    assert len(rows)==1 and stats['skipped_edited']==stats['skipped_low_score']==stats['skipped_missing_time']==stats['skipped_dedup']==1
    assert fetch.call_args.kwargs['params']['page_token']=='p'
    assert pit.classify_wire_text_rule(x['headline'],'cuts guidance')=='WATCH'


def test_no_network(tmp_path,monkeypatch):
    import socket
    def deny(*a,**kw): pytest.fail('network or model called')
    monkeypatch.setattr(socket.socket,'connect',deny);monkeypatch.setattr(pit,'analyze_event',deny)
    events,bars=demo_fixture()
    end=NOW+timedelta(days=12)
    cats=[pit.OfficialCatalyst(e.id,"fixture",e.underlying,e.published_at,"") for e in events]
    pit.write_pit_export(tmp_path,cats,events,bars,{},PRE,end,.15)
    for k in ['ai_decisions','alpaca_extra_bars','alpaca_catalysts','alpaca_events']:
        (tmp_path/(k+'.jsonl')).touch()
    pit.write_alpaca_pit_manifest(tmp_path,dict(start_utc=PRE,end_utc=end,kept_catalysts=0,replay_events=0))
    report=pit.run_alpaca_offline_pit_replay(tmp_path,CFG)
    assert not report['strict_pit']
    assert len(report['unedited_snapshot_proxy_cohorts'])==4 and not report['non_strict_cached_references']['B_official_ai_cached']['strict_pit']
    row=report['unedited_snapshot_proxy_cohorts']['A_official_causal_proxy']['baseline']['results'][0]
    assert row['active_days']>0 and row['max_daily_trades']<=3


def review_data(move=0,breakout=False,side='LONG',now=None):
    at=NOW
    row=sc.make_watchlist_outcome(dict(ASSET,direction=side,hold_days=1),trigger_kind='INTRADAY',
                                  trigger_event_id='r',recorded_at=at-timedelta(seconds=1),from_direction='SHORT')
    prices=[bar(at-sc.STEP,100),bar(at,100)]
    for i in range(1,61):
        px=100+move if i<=6 else 100
        if breakout and i==7: px=102
        prices.append(bar(at+i*sc.STEP,px,100 if i==1 else px))
    tomorrow=NOW+timedelta(days=1)
    opening=sc.get_execution_window(tomorrow.date()).market_open_utc
    prices.extend(bar(opening+i*sc.STEP,100) for i in range(1,79))
    daily=[Bar(NOW-timedelta(days=i,hours=1),NOW-timedelta(days=i),100,101,99,100,10) for i in range(20,0,-1)]
    def lookup(sym,intra):
        if sym not in ('SPY','NVDA'): return {}
        return {b.end:b for b in (prices if intra else daily)}
    sc.score_row(row,lookup,now or tomorrow+timedelta(hours=6),cfg=CFG)
    return row


@pytest.mark.parametrize('move,expected',[(2,'EXHAUSTION'),(-1,'DIVERGENCE'),(.1,'WAIT_AND_SEE'),(.8,'DRIFT_CONFIRMED')])
def test_reaction_modes(move,expected):
    p=review_data(move)['postmortem']
    assert p['reaction_regime']==expected and p['atr14']==2 and p['window_minutes']==30
    assert review_data(-move,side='SHORT')['postmortem']['reaction_regime']==expected


def test_stop_before_recovery():
    path=[bar(NOW,97),bar(NOW+sc.STEP,106)]
    assert sc._path(path,100,1,2.5,5)==dict(mfe_pct=6,mae_pct=-3,stopped_before_working=True)
    assert not sc._path(path[::-1],100,1,2.5,5)['stopped_before_working']
    assert not sc._path(path[:1],100,1,2.5,5,[(NOW-sc.STEP,2)])['stopped_before_working']


def test_breakout_causality():
    partial=review_data(breakout=True,now=NOW+7*sc.STEP)['postmortem']
    assert not partial['variants']['D_RANGE_BREAK']['triggered'] and partial['best_timing'] is None
    p=review_data(breakout=True)['postmortem']
    a,b,c,d=[p['variants'][k] for k in sc.TIMINGS]
    assert sc.utcstamp(a['entry_at'])==NOW and sc.utcstamp(b['entry_at'])==NOW+3*sc.STEP
    assert sc.utcstamp(c['entry_at'])==PRE+timedelta(days=1,minutes=55)
    assert sc.utcstamp(d['entry_at'])==NOW+7*sc.STEP and d['entry_price']==100.08
    assert all(x['status']=='CLOSED' and x['pnl_usd']<0 for x in (a,b,c,d))
    assert p['best_timing']=='NO_TRADE'


def test_review_summary_and_unbroken_range():
    row=review_data()
    assert row['postmortem']['variants']['D_RANGE_BREAK']['status']=='NOT_TRIGGERED'
    board=sc.build_scoreboard_summary([row,dict(row,kind='PLAN_VETO')])
    assert len(board['reviews'])==2 and board['summary']['no_trade_best_count']==1
    assert sum(x['count'] for x in board['by_regime'])==1
    assert [x['closed_count'] for x in board['by_timing']]==[1,1,1,0]
    assert board['by_timing'][-1]['win_rate_pct'] is None
