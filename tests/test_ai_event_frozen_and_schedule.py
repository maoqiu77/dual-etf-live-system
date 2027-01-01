"""Offline integrity contracts for the frozen experiment and official schedule."""
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dual_etf_live.ai_event import backtest as bt, decision, entry_research as study, pit_export as pit
from dual_etf_live.ai_event.calendar_watcher import compute_polling_mode, load_schedule, schedule_preview
from dual_etf_live.ai_event.config import AiEventSecrets, load_ai_event_config
from dual_etf_live.ai_event.dedup_filter import score_event_importance
from dual_etf_live.ai_event.models import AssetOpportunity, EventAnalysis, EventCluster, MacroFilterResult, PricedInAssessment, VerificationBundle
from dual_etf_live.ai_event.monitor import EventTradingOrchestrator
from dual_etf_live.ai_event.sources import SourceRegistry
from dual_etf_live.ai_event.storage import AiEventStore
from dual_etf_live.calendar_utils import TZ_ET
from tests.test_ai_event_execution_and_risk import fixture, quote
from tests.test_ai_event_monitor import CFG, NOW, event
from tests.test_ai_event_pit_export import replay_fixture
from tests.test_ai_event_strategy_and_panel_v2 import et, make_bar
from tests.test_ai_event_web_search import worker

ROOT=Path(__file__).resolve().parents[1]
SCHEDULE=ROOT/'ai_event_schedule.json'


def test_official_calendar_dates_offsets_and_same_time_releases():
    # Independently checked annual BLS and BEA schedules and November 2026 FOMC revision.
    dates={'CPI':'0113 0211 0310 0413 0512 0610 0714 0811 0914 1014 1110 1210',
           'NFP':'0108 0205 0305 0402 0507 0604 0702 0806 0903 1008 1105 1203',
           'PPI':'0114 0212 0312 0414 0513 0611 0715 0810 0910 1015 1112 1215',
           'JOLTS':'0105 0202 0309 0330 0504 0602 0629 0803 0831 1005 1102 1201',
           'ECI':'0129 0430 0730 1029',
           'FOMC':'0127 0317 0428 0609 0728 0915 1117',
           'PCE':'0128 0225 0331 0429 0527 0625 0729 0825 0930 1028 1124 1222'}
    dates['GDP']=dates['PCE']
    items=load_schedule(SCHEDULE)
    assert Counter(e.source for e in items)=={'bea':24,'fed':7,'bls':52}
    assert len(set(e.at for e in items))==71
    assert [e.at for e in items]==sorted(e.at for e in items)
    raw=json.loads(SCHEDULE.read_text())
    for key,expected in dates.items():
        actual=[e.at.astimezone(TZ_ET) for e in items if e.title.split()[0]==key]
        assert [t.strftime('%m%d') for t in actual]==expected.split()
        assert all(t.year==2027 and t.strftime('%H:%M')=={'FOMC':'14:00','JOLTS':'10:00'}.get(key,'08:30') for t in actual)
    for e,row in zip(items,raw,strict=True):
        assert e.source_url and e.at.astimezone(TZ_ET).isoformat()==row['at']
        assert compute_polling_mode(e.at-timedelta(seconds=90),items)[0]=='BURST'
        assert compute_polling_mode(e.at+timedelta(minutes=11),items)[0]=='ACTIVE'
        assert not {'actual_value','market_expectation','previous_value'} & row.keys()
    upcoming=schedule_preview(SCHEDULE,et('2027-01-01T09:30'))
    assert len(upcoming)==8 and sum(x['within_week'] for x in upcoming)==2
    assert len([x for x in upcoming if x['event_time'].startswith('2027-01-28')])==2


def test_local_schedule_updates_without_config_edits_or_live_evidence(tmp_path):
    cfg_path=tmp_path/'ai_event_config.yaml'
    cfg_path.write_text('monitor:\n  schedule_file: releases.json\n')
    cfg=load_ai_event_config(cfg_path)
    file=tmp_path/'releases.json'
    file.write_text('[]')
    store=AiEventStore(tmp_path/'db')
    orchestrator=EventTradingOrchestrator(store,cfg,AiEventSecrets(),Mock(),None,config_path=cfg_path)
    orchestrator._refresh_config()
    file.write_bytes(SCHEDULE.read_bytes())
    orchestrator._refresh_config()
    assert len(orchestrator.schedule)==83
    file.write_text('[{"at":"2027-02-01T10:30:00","title":"NFP"}]')
    orchestrator._refresh_config()
    assert len(orchestrator.schedule)==83
    cfg_path.write_text('monitor:\n  schedule_file: replacement.json\n')
    orchestrator._refresh_config()
    assert len(orchestrator.schedule)==83
    other=tmp_path/'replacement.json'
    other.write_text('[{"at":"2027-01-08T08:30:00-05:00","title":"NFP","source_url":"https://fake.example"}]')
    orchestrator._refresh_config()
    assert len(orchestrator.schedule)==1 and not schedule_preview(other,et('2027-01-01T10:00'))
    assert not store.dashboard(NOW)['events']
    other.write_bytes(b'[]'+b' '*262144)
    with pytest.raises(ValueError):
        load_schedule(other)


def test_unreadable_schedule_retains_last_good_version_and_recovers(tmp_path):
    cfg_path=tmp_path/'ai_event_config.yaml'
    cfg_path.write_text('monitor:\n  schedule_file: releases.json\n')
    file=tmp_path/'releases.json'
    file.write_text('[]')
    store=AiEventStore(tmp_path/'db')
    worker=EventTradingOrchestrator(store,load_ai_event_config(cfg_path),AiEventSecrets(),Mock(),None,config_path=cfg_path)
    worker._refresh_config()
    cfg_path.write_text('monitor:\n  schedule_file: releases.json/nested\n')
    worker._refresh_config()
    worker._refresh_config()
    assert worker.cfg.monitor.schedule_file=='releases.json' and worker.schedule==()
    assert store.recent_count('CONFIG_RELOAD_REJECTED',NOW-timedelta(days=1))==1
    file.write_bytes(SCHEDULE.read_bytes())
    cfg_path.write_text('monitor:\n  schedule_file: releases.json\n')
    worker._refresh_config()
    assert len(worker.schedule)==83


def test_no_unrelated_filer_from_ambiguous_names_and_known_labor_triggers():
    title='8-K - EXAMPLE ENERGY INC (0000000012) (Filer)'
    raw=event(source='sec-8k',tier='sec',title=title,excerpt='Item 1.01')
    assert score_event_importance(raw)==(49,'corporate',())
    assert score_event_importance(replace(raw,title='8-K - NVIDIA CORP (0001045810)'))==(80,'corporate',('NVDA',))
    for label in ('NFP','JOLTS','ECI','Job Openings and Labor Turnover','Employment Cost Index'):
        assert score_event_importance(event(title=label))[1]=='macro'
    assert score_event_importance(event(title='NFP outlook: what to expect'))[0]<55
    assert score_event_importance(event(source='alpaca',tier='wire',title='ECI launches new service'))[1]=='other'


def test_funnel_counts_full_day_and_only_public_flags(tmp_path):
    store=AiEventStore(tmp_path/'db')
    registry=SourceRegistry((),store,CFG.filter)
    samples=[event(title=f'CPI release {i}%',external_id=f'k-{i}',url=f'https://www.bls.gov/news.release/{i}',version=str(i))
             for i in range(106)]
    registry.persist('bls',samples,{},NOW)
    store.set_flag('blocked_calendars',['BLS','unrecognized'])
    d=store.dashboard(NOW)
    assert d['blocked_calendars']==['BLS']
    assert len(d['events'])==100
    assert d['filter_funnel']==dict(raw_received=106,clusters=106,by_state={'QUEUED':106})
    assert store.dashboard(NOW+timedelta(hours=25))['filter_funnel']['clusters']==0


def test_coincident_macro_releases_keep_distinct_facts_through_updates(tmp_path):
    store=AiEventStore(tmp_path/'db')
    at=et('2027-01-28T08:30')
    common=dict(kind='macro',source_url='https://www.bea.gov/news/schedule',event_time=at.isoformat())
    gdp=dict(common,title='GDP',actual_value='2.0%')
    pce=dict(common,title='PCE',actual_value='0.2%')
    for rows in ([gdp,pce],[dict(pce,actual_value='0.3%'),gdp]):
        store.upsert_catalysts(rows,bucket='RECENT',session_date='2027-01-28',now=at)
    recent=store.dashboard(at)['recent_catalysts']
    assert len(recent)==2 and {r['title']:r['actual_value'] for r in recent}=={'GDP':'2.0%','PCE':'0.3%'}


def test_scheduled_burst_cannot_resume_blocked_feeds(tmp_path):
    store=AiEventStore(tmp_path/'db')
    sources=[]
    for source,code in [('bls',403),('fda-drugs',302)]:
        cursor=dict(last_error=f'ACCESS_BLOCKED_HTTP_{code}')
        store.set_cursor(source,cursor)
        feed=Mock()
        feed.name=source
        sources.append(feed)
    registry=SourceRegistry(sources,store,CFG.filter)
    release=next(item for item in load_schedule(SCHEDULE) if item.source=='bls')
    assert registry.collect(release.at,'BURST',5,release)==0
    for feed in sources:
        feed.read.assert_not_called()


def test_rr_block_is_visible_but_never_a_buy(fixture,monkeypatch):
    w=worker(fixture)
    pub=NOW-timedelta(minutes=6)
    raw=event(title='AAPL results',published_at=pub,received_at=pub)
    cluster=EventCluster('veto_case',pub,raw.title,'earnings',('AAPL',),85,'QUEUED',(raw,))
    asset=AssetOpportunity('AAPL','SHORT',.9,.9,1,'fixture')
    analysis=EventAnalysis('fixture','SHORT',.9,(),(asset,),(),'fixture')
    monkeypatch.setattr(decision,'assess_asset_price',lambda *a,**k:(PricedInAssessment('FRESH'),quote(NOW,100,100.1),''))
    monkeypatch.setattr(decision,'compute_technical_snapshot',lambda *a,**k:SimpleNamespace(timing='BREAKOUT_CONFIRM'))
    plan=decision.build_trade_plan(cluster,analysis,VerificationBundle((),.9,True,'fixture'),
        MacroFilterResult('NORMAL_BULL',('SHORT',)),lambda s:quote(NOW,99.9,100),lambda *a,**kw:[],CFG,(),NOW)
    assert (plan.reason,plan.action,plan.ticker,plan.leverage,plan.qty)==('RR_BELOW_MINIMUM','WATCH','AAPD',-1,0)
    assert plan.rr<plan.rr_minimum==1.5 and (plan.rr_spread_bps,plan.rr_buffer_pct)==(10,.5)
    for _ in range(2):
        w._track_plan(cluster,plan)
    assert w.store.dashboard(NOW)['scoreboard']['summary']['rr_veto_count']==1
    assert not w.store.dashboard(NOW)['positions']


def test_study_timing_preserves_first_availability_and_fails_closed_on_gaps():
    opening=et('2025-03-10T09:30')
    pub=opening-timedelta(hours=1)
    e=bt.ReplayEvent('study',pub,opening+study.STEP,'AAPL','SHORT','AAPD')
    bars=[make_bar(opening+i*study.STEP,99 if i==7 else 100) for i in range(9)]
    def plan(data,mode,evt=e):
        idx=bt._prepare_bars({('AAPL','intraday'):data},{'AAPL'})
        return study._plan_time(evt,idx,mode,15,opening+timedelta(hours=1))
    assert plan(bars,'baseline')[0]==opening+study.STEP
    assert plan(bars,'open_15m')[0]==opening+3*study.STEP
    assert plan(bars,'open_15m',replace(e,available_at=opening+5*study.STEP))[0]==opening+5*study.STEP
    assert plan(bars,'range_break')[0]==opening+8*study.STEP
    assert plan(bars[:8],'range_break')==plan(bars,'range_break')
    assert plan(bars[:6]+bars[7:],'range_break')==(None,'missing_range')
    assert plan(bars,'skip_outside')==(None,'skip_outside')
    assert plan(bars,'range_break',replace(e,published_at=opening))[0]==opening+3*study.STEP
    assert study._compare([dict(id='a',outcome='CLOSED',pnl=1.)],
                          [dict(id='b',outcome='CLOSED',pnl=-1.)])['paired']==0


def test_study_rebuilds_without_writes_and_rejects_tampering(tmp_path,monkeypatch):
    t,source,bars=replay_fixture()
    start,end=t-timedelta(days=1),t+timedelta(hours=6)
    events,skips=pit.build_causal_replay_events([source],bars,end)
    pit.write_pit_export(tmp_path,[source],events,bars,skips,start,end,.15)
    for name in ('alpaca_extra_bars','alpaca_catalysts','alpaca_events'):
        (tmp_path/(name+'.jsonl')).touch()
    pit.write_alpaca_pit_manifest(tmp_path,dict(start_utc=start,end_utc=end,kept_catalysts=0,replay_events=0,forbidden=[]))
    snapshot={f.name:f.read_bytes() for f in tmp_path.iterdir()}
    monkeypatch.setattr(pit,'_write',Mock(side_effect=AssertionError('no report writes')))
    report=study.run_study(tmp_path,CFG,iter(()))
    assert not report['strict_pit'] and report['combined']['events']==1
    assert report['assumptions']['buffer_pct']==.5
    assert report['leave_one_underlying_out']['open_15m']==dict(n=1,positive=0,lo=0.,hi=0.)
    assert snapshot=={f.name:f.read_bytes() for f in tmp_path.iterdir()}
    with pytest.raises(ValueError,match='PAPER_STUDY_ONLY'):
        study.run_study(tmp_path,replace(CFG,mode='live'),())
    (tmp_path/'events.jsonl').write_text('')
    with pytest.raises(ValueError,match='INTEGRITY_MISMATCH'):
        study.run_study(tmp_path,CFG,())
