"""Adversarial cases for the event clocks, archived studies, evidence and the read-only panel."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from dual_etf_live import ops_panel as ops
from dual_etf_live.ai_event import decision, scoreboard as sc, web_search as web
from dual_etf_live.ai_event.dedup_filter import rth, rth_elapsed_minutes
from dual_etf_live.ai_event.models import AssetOpportunity, EventAnalysis, EventCluster, MacroFilterResult, VerificationBundle
from dual_etf_live.ai_event.priced_in import assess_priced_in
from dual_etf_live.ai_event.technical import compute_technical_snapshot
from tests.test_ai_event_execution_and_risk import quote
from tests.test_ai_event_monitor import CFG, NOW, event
from tests.test_ai_event_scoreboard_and_alpaca_pit import review_data
from tests.test_ai_event_strategy_and_panel_v2 import et, make_bar
from tests.test_ai_event_web_search import DATA, EVENT, PRE, SECRET, WS, sender


@pytest.mark.parametrize('start,end,minutes',[
    ('2025-03-07T15:55','2025-03-10T09:35',10),  # EST -> EDT
    ('2025-10-31T15:55','2025-11-03T09:35',10),  # EDT -> EST
    ('2025-11-28T09:30','2025-11-28T16:00',210),
    ('2025-11-28T12:59:30','2025-12-01T09:30:30',1),
    ('2026-12-31T16:00','2027-01-04T09:30',0),
])
def test_rth_dst_and_session_intersections(start,end,minutes):
    assert rth_elapsed_minutes(et(start),sc.utcstamp(et(end))) == minutes
    assert rth_elapsed_minutes(et(end),et(start)) == 0
    assert not rth(et('2025-11-28T13:00'))
    assert rth(et('2025-11-28T12:59:59'))


def test_pricing_clock_does_not_run_backwards_when_saturated():
    start=et('2025-02-03T10:00')
    elapsed=[rth_elapsed_minutes(start,start+timedelta(days=i)) for i in range(13)]
    assert elapsed == sorted(elapsed)
    with pytest.raises(ValueError):
        rth_elapsed_minutes(start.replace(tzinfo=None),start)


@pytest.mark.parametrize('issue',['gap','zero','duplicate','off_grid','short_bar','late'])
def test_breakout_must_have_a_continuous_grid_through_latest_close(issue):
    start=et('2025-11-28T09:30')
    bars=[make_bar(start+i*sc.STEP,101 if i==8 else 100) for i in range(9)]
    now=bars[-1].end
    assert decision._range_break_ready(reversed(bars),start,'LONG',now)
    if issue=='gap': del bars[7]
    if issue=='zero': bars[7]=replace(bars[7],volume=0)
    if issue=='duplicate': bars.append(bars[6])
    if issue=='off_grid':
        bars[-1]=make_bar(bars[-1].start+timedelta(seconds=30),101)
        now=bars[-1].end
    if issue=='short_bar': bars[7]=replace(bars[7],end=bars[7].end-timedelta(seconds=1))
    if issue=='late': now+=sc.STEP
    assert not decision._range_break_ready(bars,start,'LONG',now)


def test_midbar_publication_and_future_candle_cannot_move_the_range():
    start=et('2025-03-10T09:30')
    published=start+timedelta(microseconds=1)
    bars=[make_bar(start+i*sc.STEP,101 if i==7 else 100) for i in range(9)]
    bars[0]=replace(bars[0],high=120)
    assert not decision._range_break_ready(bars,published,'LONG',start+7*sc.STEP)
    assert decision._range_break_ready(bars,published,'LONG',start+8*sc.STEP)
    assert not decision._range_break_ready(bars,published,'LONG',start+9*sc.STEP)
    assert not decision._range_break_ready(bars,published,'LONG',et('2025-03-11T09:35'))
    assert not decision.entry_limit(SimpleNamespace(timing='UNFAVORABLE'),SimpleNamespace(ask_price=10),'range_break')


def test_delayed_premarket_pool_does_not_credit_yesterdays_rth():
    pub=et('2025-03-10T15:00')
    seen=et('2025-03-11T08:45')
    cluster=EventCluster('study',seen,'release','premarket_pool',('SP500',),90,'DEFERRED',
                         (event(published_at=pub,received_at=seen),),first_published_at=pub)
    asset=AssetOpportunity('SP500','LONG',.9,.9,1,'fixture')
    analysis=EventAnalysis('fixture','LONG',.9,(),(asset,),(),'fixture')
    cfg=replace(CFG,decision=replace(CFG.decision,entry_timing_mode='delay_15m'))
    def fail(*args,**kwargs):
        pytest.fail('premature quote or history request')
    plan=decision.build_trade_plan(cluster,analysis,VerificationBundle((),.9,True,'fixture'),
        MacroFilterResult('NORMAL_BULL',('LONG',)),fail,fail,cfg,(),et('2025-03-11T09:44:59'))
    assert plan.reason=='WAIT_FOR_ENTRY_TIMING'


def test_first_regular_candle_never_inherits_overnight_extremes():
    opening=et('2025-02-03T09:30')
    daily=[make_bar(opening-timedelta(days=i)) for i in range(20,0,-1)]
    bars=[make_bar(opening-i*sc.STEP,high=110,low=90) for i in range(25,0,-1)]+[make_bar(opening)]
    now=opening+sc.STEP
    tech=compute_technical_snapshot('SSO',daily,bars,quote(now,99.99,100.),now)
    assert (tech.support,tech.resistance)==(99.8,100.2)


@pytest.mark.parametrize('value',[False,float('nan'),[],{},'bad'])
def test_optional_pricing_input_cannot_create_a_false_fresh_signal(value):
    p=assess_priced_in(reference=100,current=104,atr14=2,direction='LONG',delay_minutes=5,rvol=value,vwap=value)
    assert p.status=='PRICED_IN'
    assert assess_priced_in(reference=100,current=101,atr14=2,direction='LONG',delay_minutes=5,threshold=value).status=='INSUFFICIENT_DATA'


@pytest.mark.parametrize('bad',[None,[],[1],'bad',{'BASE_5_25':[1]},
                                {'BASE_5_25':{'A_IMMEDIATE':None,'B_DELAY_15M':{'status':[]}}}])
def test_legacy_profiles_do_not_abort_or_rewrite_valid_terminal_results(bad):
    row=review_data()
    pm=row['postmortem']
    pm['profile_variants']=bad
    old=deepcopy(pm['variants'])
    def recheck():
        review=dict(atr14=2)
        sc._simulate_timing_variants(row,review,[],lambda *args:{},NOW+timedelta(days=4),CFG,())
        assert review['variants']==old
        row['postmortem']=dict(review,simulation_version=sc.SIM_VERSION)
        return json.dumps(review,sort_keys=True)
    assert recheck()==recheck()
    assert all(v['status']=='MISSING_DATA' for p in row['postmortem']['profile_variants'].values() for v in p.values())


def test_frozen_profile_atr_and_matching_instruments():
    row=review_data()
    pm=row['postmortem']
    frozen=deepcopy(pm['profile_variants'])
    frozen['CAND_3_15']['A_IMMEDIATE']['ticker']='DIFFERENT'
    pm['profile_variants']=frozen
    data=sc.build_scoreboard_summary([row])
    entry=next(p for p in data['by_profile'] if p['key']=='CAND_3_15' and p['timing']=='A_IMMEDIATE')
    assert entry['paired_count']==0 and entry['paired_delta_pct'] is None
    assert row['sim_params']['profile_atr14']==2
    for k in sc.PROFILE_TIMINGS:
        pm['profile_variants']['CAND_ATR_1X'][k]={'status':'PENDING'}
    review={}
    sc._simulate_timing_variants(row,review,[],lambda *args:{},NOW+timedelta(days=4),CFG,())
    assert {v['status'] for v in review['profile_variants']['CAND_ATR_1X'].values()}=={'MISSING_DATA'}


@pytest.mark.parametrize('value',[True,{},['a'],float('nan'),'x'*261,'\ud800','\x00'])
def test_bad_optional_metadata_is_local_to_the_field(tmp_path,value):
    recent=dict(EVENT,actual_value=value,previous_value='0.2%',intraday_view=value,impact_level=value)
    obj=dict(DATA,recent_events=[recent],upcoming_events=[dict(DATA['upcoming_events'][0],actual_value=value)])
    r=web.run_premarket_web_search(PRE,tmp_path/'absent',SECRET,WS,post=sender(obj))
    assert r.ok and len(r.watchlist)==2 and r.upcoming_events[0]['actual_value']==''
    assert r.recent_events[0]['actual_value']==r.recent_events[0]['intraday_view']==''
    assert r.recent_events[0]['previous_value']=='0.2%'
    json.dumps(r.recent_events,ensure_ascii=False).encode()


def test_numeric_zero_and_future_actual_are_handled_without_weakening_provenance(tmp_path):
    obj=dict(DATA,recent_events=[dict(EVENT,actual_value=0,previous_value=-1.2)],
             upcoming_events=[dict(DATA['upcoming_events'][0],actual_value='https://ignored.example/')])
    r=web.run_premarket_web_search(PRE,tmp_path/'absent',SECRET,WS,post=sender(obj))
    assert r.ok and r.recent_events[0]['actual_value']=='0' and r.recent_events[0]['previous_value']=='-1.2'
    assert not r.upcoming_events[0]['actual_value']
    assert not web._event(obj['recent_events'][0],{})['actual_value']


def baseline_fixture():
    keys=('A_official_causal_proxy','C1_alpaca_causal_proxy','E1_combined_causal_proxy')
    row=dict(latency_minutes=15,trades=9,net_pnl_usd=3.3,unfilled=-1,win_rate_pct=450)
    return dict(manifest={'start_utc':'2025-01-01T00:00:00Z','end_utc':'2025-02-01T00:00:00Z'},
        strict_pit=False,trading_days=20,unedited_snapshot_proxy_cohorts={k:{'baseline':{'results':[row]}} for k in keys})


def test_partial_matrices_bad_metrics_and_old_report_fallback(tmp_path):
    v2,old=[tmp_path/d for d in ('pit_replay_v2','pit_replay')]
    v2.mkdir(); old.mkdir()
    file=v2/'alpaca_pit_report.json'
    data=baseline_fixture()
    data['candidate_comparison']={'walk_forward':None,'rth_vs_non_rth':['bad']}
    key='E1_combined_causal_proxy'
    data['unedited_snapshot_proxy_cohorts'][key]['non_rth_release']=None
    file.write_text(json.dumps(data))
    result=ops._load_research_baseline(tmp_path)
    assert result and result['cohorts'][key]['baseline']==dict(latency_minutes=15,trades=9,net_pnl_usd=3.3)
    (old/file.name).write_text(file.read_text())
    for bad in (dict(data,strict_pit=True),dict(data,manifest=dict(data['manifest'],end_utc='2026-01-01T00:00:00Z')),
                dict(data,unedited_snapshot_proxy_cohorts={k:{} for k in data['unedited_snapshot_proxy_cohorts']})):
        file.write_text(json.dumps(bad))
        assert ops._load_research_baseline(tmp_path)['source_dir']=='pit_replay'


def test_generator_inputs_keep_the_same_cohort_for_every_replay():
    from dual_etf_live.ai_event import backtest as bt, pit_export as pit
    events,bars=bt.demo_fixture()
    index=bt._prepare_bars(bars,bt._replay_symbols(events))
    matrix=pit._candidate_matrix(iter(events),bars,CFG,index=index,forbidden=iter(['SSO']),latencies=iter([5,15]))
    assert all([(r['events'],r['latency_minutes']) for r in rs]==[(len(events),5),(len(events),15)] for rs in matrix.values())
    run=bt.run_historical_backtest(events,bars,CFG,latency_minutes_list=iter([5,15]),forbidden=iter(['SSO']))
    assert len(run.results)==len(run.ablation)==2


def test_completed_studies_are_not_reopened_when_profiles_arrive(tmp_path):
    from dual_etf_live.ai_event.storage import AiEventStore
    store=AiEventStore(tmp_path/'board.db')
    row=review_data()
    row['postmortem'].pop('profile_variants')
    store.record_signal_outcome(row)
    store.update_signal_outcome(row['id'],row,settled_t3=1)
    old=store.all_signal_outcomes()
    assert sc.settle_signal_outcomes(store,None,NOW+timedelta(days=20))==0
    assert store.all_signal_outcomes()==old
    assert all(x['paired_count']==0 for x in sc.build_scoreboard_summary(old)['by_profile'])


def test_malformed_active_profiles_do_not_block_settlement(tmp_path):
    from dual_etf_live.ai_event.storage import AiEventStore
    store=AiEventStore(tmp_path/'board.db')
    row=review_data()
    row['postmortem']['profile_variants']={'CAND_3_15':[],'CAND_ATR_1X':{'A_IMMEDIATE':None}}
    row.update({f'settled_{k}':True for k in ('30m','t0','t1','t2')})
    for k in ('t1','t2'):
        row[f'ret_{k}_pct']=0.
    store.record_signal_outcome(row)
    t=sc._targets(NOW)['t3']
    market=SimpleNamespace(bars=lambda *a,**kw:[make_bar(t-sc.STEP)])
    assert sc.settle_signal_outcomes(store,market,t)==1
    assert not store.pending_signal_outcomes()
    old=store.all_signal_outcomes()
    assert sc.settle_signal_outcomes(store,market,t+sc.STEP)==0 and store.all_signal_outcomes()==old


@pytest.mark.parametrize('bad',[None,[],{},dict(fixed_instrument=['ETF','WRONG',1,2]),
                                dict(fixed_instrument=[]),dict(slippage_bps='8'),dict(max_hold_trading_days=0)])
def test_broken_frozen_parameters_never_reprice_or_block_other_records(tmp_path,bad):
    from dual_etf_live.ai_event.storage import AiEventStore
    store=AiEventStore(tmp_path/'board.db')
    row=review_data()
    row.update({f'settled_{k}':True for k in ('30m','t0','t1','t2')})
    row.update(ret_t1_pct=0.,ret_t2_pct=0.)
    original=deepcopy(row['postmortem'])
    valid=deepcopy(row)
    valid['id']='valid'
    row['sim_params']={**row['sim_params'],**bad} if bad else bad
    store.record_signal_outcome(row)
    store.record_signal_outcome(valid)
    t=sc._targets(NOW)['t3']
    market=SimpleNamespace(bars=lambda *a,**kw:[make_bar(t-sc.STEP)])
    assert sc.settle_signal_outcomes(store,market,t)==2
    saved={r['id']:r for r in store.all_signal_outcomes()}
    assert saved[row['id']]['postmortem']==original
    assert saved[row['id']]['simulation_error']=='INVALID_SIM_PARAMS'
    assert 'simulation_error' not in saved['valid']
    assert not store.pending_signal_outcomes()


def test_corrupt_numeric_pair_does_not_match_boolean_instrument_fields():
    row=review_data()
    p=row['postmortem']['profile_variants']['CAND_3_15']['A_IMMEDIATE']
    p['leverage']=True
    detail=sc.build_scoreboard_summary([row])['by_profile']
    assert next(v for v in detail if v['key']=='CAND_3_15' and v['timing']=='A_IMMEDIATE')['paired_count']==0
