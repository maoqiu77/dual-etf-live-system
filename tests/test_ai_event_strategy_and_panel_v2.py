"""Offline strategy, frozen research, and panel contracts."""
from dataclasses import replace
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dual_etf_live import ops_panel as ops
from dual_etf_live.ai_event import backtest as bt, decision, pit_export as pit, scoreboard as sc, web_search as web
from dual_etf_live.ai_event.dedup_filter import rth_elapsed_minutes
from dual_etf_live.ai_event.models import AssetOpportunity, EventAnalysis, EventCluster, MacroFilterResult, PricedInAssessment, VerificationBundle
from dual_etf_live.ai_event.priced_in import assess_priced_in
from dual_etf_live.ai_event.technical import Bar, compute_technical_snapshot
from dual_etf_live.calendar_utils import TZ_ET
from tests.test_ai_event_execution_and_risk import quote
from tests.test_ai_event_monitor import CFG, NOW, event
from tests.test_ai_event_scoreboard_and_alpaca_pit import review_data
from tests.test_ai_event_web_search import DATA, EVENT, PRE, SECRET, URL, WS, sender
from tests.test_ops_panel import panel, rsa


def et(raw):
    return datetime.fromisoformat(raw).replace(tzinfo=TZ_ET)


@pytest.mark.parametrize('start,end,expected',[
    ('2025-02-03T10:00','2025-02-03T10:25',25),
    ('2025-02-03T16:10','2025-02-04T09:35',5),
    ('2025-07-03T12:55','2025-07-07T09:35',10),
    ('2025-02-03T11:00','2025-02-03T10:00',0),
    ('2025-02-03T11:00','2025-02-15T10:00',450),
])
def test_pricing_clock(start,end,expected):
    assert rth_elapsed_minutes(et(start),et(end))==expected


@pytest.mark.parametrize('price,status,divergence',[(101.5,'PARTIALLY_PRICED',False),
    (102.6,'PRICED_IN',False),(98.,'FRESH',True)])
def test_open_pricing_requires_real_move(price,status,divergence):
    result = assess_priced_in(reference=100,current=price,atr14=2,direction='LONG',delay_minutes=5)
    assert (result.status,result.divergence)==(status,divergence)


def make_bar(start,price=100.,*,high=None,low=None,volume=100):
    return Bar(start,start+sc.STEP,price,high or price+.2,low or price-.2,price,volume)


@pytest.mark.parametrize('side,breakout',[('LONG',101.),('SHORT',99.)])
def test_range_checks_causal_contiguous_bars_and_latest_close(side,breakout):
    start=et('2025-02-03T09:30')
    bars=[make_bar(start+i*sc.STEP) for i in range(6)]
    bars.append(make_bar(start+6*sc.STEP,breakout))
    assert not decision._range_break_ready(bars,start,side,start+6*sc.STEP)
    assert decision._range_break_ready(bars,start,side,start+7*sc.STEP)
    assert not decision._range_break_ready(bars[1:]+[make_bar(start+7*sc.STEP,breakout)],start,side,start+8*sc.STEP)
    assert not decision._range_break_ready(bars+[make_bar(start+7*sc.STEP)],start,side,start+8*sc.STEP)


@pytest.mark.parametrize('mode,wait,elapsed,expected',[
    ('delay_15m',0,14,'WAIT_FOR_ENTRY_TIMING'),('delay_15m',0,15,'DELAY_15M'),
    ('auto',20,19,'WAIT_FOR_ENTRY_TIMING'),('range_break',0,35,'RANGE_BREAK'),
])
def test_plan_preserves_deterministic_wait_and_limit(monkeypatch,mode,wait,elapsed,expected):
    published=et('2025-02-03T09:30')
    now=published+timedelta(minutes=elapsed)
    raw=event(published_at=published,received_at=published)
    cluster=EventCluster('v2',published,raw.title,'macro',('SP500',),85,'QUEUED',(raw,))
    asset=AssetOpportunity('SP500','LONG',.9,.9,1,'fixture')
    analysis=EventAnalysis('fixture','LONG',.9,(),(asset,),(),'fixture')
    cfg=replace(CFG,decision=replace(CFG.decision,entry_timing_mode=mode,min_rth_confirm_minutes=wait))
    monkeypatch.setattr(decision,'assess_asset_price',lambda *a,**k:(PricedInAssessment('FRESH'),quote(now,99.99,100.),''))
    monkeypatch.setattr(decision,'compute_technical_snapshot',lambda *a,**k:SimpleNamespace(timing='BREAKOUT_CONFIRM'))
    bars=[make_bar(published+i*sc.STEP,101 if i==6 else 100) for i in range(7)]
    result=decision.build_trade_plan(cluster,analysis,VerificationBundle((),.9,True,'fixture'),
        MacroFilterResult('NORMAL_BULL',('LONG',)),lambda _:quote(now,99.99,100.),lambda *a,**k:bars,cfg,(),now)
    assert result.reason==expected
    if expected!='WAIT_FOR_ENTRY_TIMING':
        assert (result.action,result.entry_timing,result.entry)==('BUY',expected,100.)


def test_technical_levels_use_regular_bars_after_second_close():
    start=et('2025-02-03T09:30')
    daily=[make_bar(start-timedelta(days=i)) for i in range(20,0,-1)]
    intraday=[make_bar(start-i*sc.STEP,high=110,low=90) for i in range(25,0,-1)]
    intraday.extend([make_bar(start),make_bar(start+sc.STEP)])
    now=start+2*sc.STEP
    tech=compute_technical_snapshot('SSO',daily,intraday,quote(now,99.99,100.),now)
    assert (tech.support,tech.resistance)==(99.8,100.2)


def test_shadow_profiles_pair_and_ignore_legacy_rows():
    row=review_data()
    pm=row['postmortem']
    assert set(pm['profile_variants'])=={k for k,*_ in sc.SHADOW_PROFILES}
    assert all(value['ticker']=='NVDA' for group in pm['profile_variants'].values() for value in group.values())
    legacy=dict(row,postmortem={k:v for k,v in pm.items() if k!='profile_variants'})
    board=sc.build_scoreboard_summary([row,legacy])
    paired=next(x for x in board['by_profile'] if x['key']=='CAND_3_15' and x['timing']=='A_IMMEDIATE')
    assert (paired['closed_count'],paired['paired_count'],paired['paired_delta_pct'])==(1,1,0.)


def test_frozen_comparison_without_market_or_model(tmp_path,monkeypatch):
    import socket

    fail=Mock(side_effect=AssertionError('unexpected network or model'))
    monkeypatch.setattr(socket.socket,'connect',fail)
    monkeypatch.setattr(pit,'analyze_event',fail)
    events,bars=bt.demo_fixture()
    start,end=NOW-timedelta(days=2),NOW+timedelta(days=25)
    catalysts=[pit.OfficialCatalyst(e.id,'fixture',e.underlying,e.published_at,'') for e in events]
    pit.write_pit_export(tmp_path,catalysts,events,bars,{},start,end,.15)
    for name in ('alpaca_extra_bars','alpaca_catalysts','alpaca_events'):
        (tmp_path/(name+'.jsonl')).touch()
    pit.write_alpaca_pit_manifest(tmp_path,dict(start_utc=start,end_utc=end,kept_catalysts=0,replay_events=0))
    report=pit.run_alpaca_offline_pit_replay(tmp_path,CFG)
    matrix=report['candidate_comparison']
    assert [x['latency_minutes'] for x in matrix['A_official_causal_proxy']['CAND_3_15']]==[1,5,15,60]
    halves=matrix['walk_forward']
    assert halves['first_half']['BASE_5_25'][0]['events']+halves['second_half']['BASE_5_25'][0]['events']==len(events)
    assert matrix['rth_vs_non_rth']['rth_release']['BASE_5_25'][0]['latency_minutes']==15
    assert not report['strict_pit'] and not fail.called


def test_optional_research_fields_are_bounded_and_source_gated(tmp_path):
    facts=dict(actual_value='18.8 万',market_expectation='19.2 万',previous_value='18.2 万',impact_level='HIGH',daily_view='观察收盘',intraday_view='观察开盘')
    obj=dict(DATA,recent_events=[dict(EVENT,**facts)])
    result=web.run_premarket_web_search(PRE,tmp_path/'missing',SECRET,WS,post=sender(obj))
    assert result.ok and result.recent_events[0]['actual_value']=='18.8 万' and result.recent_events[0]['impact_level']=='high'
    assert result.upcoming_events[0]['actual_value']==''
    assert web._event(dict(EVENT,**facts),set())['actual_value']==''
    assert web._event(EVENT,{URL})['market_expectation']==''
    bad=dict(obj,recent_events=[dict(EVENT,actual_value='https://malicious.example/')])
    assert not web.run_premarket_web_search(PRE,tmp_path/'missing',SECRET,WS,post=sender(bad)).ok


def test_readonly_research_dashboard_handles_invalid_and_linked_files(panel,tmp_path):
    base=panel.cfg.state_dir/'pit_replay_v2'
    base.mkdir(parents=True)
    file=base/'alpaca_pit_report.json'
    cohorts=('A_official_causal_proxy','C1_alpaca_causal_proxy','E1_combined_causal_proxy')
    row=dict(latency_minutes=15,trades=9,net_pnl_usd=3.3,unexpected='omit')
    fixture=dict(manifest={'start_utc':'2025-01-01T00:00:00Z','end_utc':'2025-02-01T00:00:00Z'},
        strict_pit=False,trading_days=20,unedited_snapshot_proxy_cohorts={k:{'baseline':{'results':[row]}} for k in cohorts})
    outside=tmp_path/'outside.json'; outside.write_text(json.dumps(fixture))
    file.symlink_to(outside)
    assert ops._load_research_baseline(panel.cfg.state_dir) is None
    file.unlink(); file.write_text(outside.read_text())
    data=panel.c.get('/api/ai-event/dashboard',headers=panel.h).json
    assert data['research_baseline']['cohorts'][cohorts[0]]['baseline']==dict(latency_minutes=15,trades=9,net_pnl_usd=3.3)
    assert data['etf_hints']['NASDAQ100']['SHORT'][0]['ticker']=='QID'
    assert not (panel.cfg.state_dir/'ai_event.db').exists()
    file.write_text('{')
    assert panel.c.get('/api/ai-event/dashboard',headers=panel.h).json['research_baseline'] is None
    file.write_bytes(b' '* (2*1024*1024+1))
    assert ops._load_research_baseline(panel.cfg.state_dir) is None


def test_new_options_and_panel_contract(panel):
    import re

    page=panel.home.text
    assert '<!--email_off--><span class="identity">owner@example.com</span><!--/email_off-->' in page
    assert "['事件 · 美东时间','实际','预测','前值']" in page and 'article.dataset.eventKey' in page
    assert 'id="ai-profile-summary"' in page and 'id="ai-research-baseline-drawer"' in page
    path='/api/ai-event/settings'
    headers={**panel.h,'Origin':panel.cfg.public_url,'X-CSRF-Token':re.search(r'name="csrf-token" content="([^"]+)"',page)[1]}
    for wrong in (-1,61,True,1.5):
        assert panel.c.post(path,headers=headers,json={'min_rth_confirm_minutes':wrong}).status_code==400
    for mode in ('delay_15m','range_break'):
        response=panel.c.post(path,headers=headers,json={'entry_timing_mode':mode,'min_rth_confirm_minutes':15})
        assert response.json['settings']['entry_timing_mode']==mode
    reset=panel.c.post(path+'/reset',headers=headers,json={}).json['settings']
    assert (reset['entry_timing_mode'],reset['min_rth_confirm_minutes'])==('auto',0)
