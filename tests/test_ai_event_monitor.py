from datetime import datetime,timedelta,timezone
from dataclasses import replace
from unittest.mock import MagicMock, Mock

import pytest

from dual_etf_live.ai_event.config import AiEventConfig, load_ai_event_config
from dual_etf_live.ai_event.calendar_watcher import compute_polling_mode,parse_bls_calendar
from dual_etf_live.ai_event.dedup_filter import validate_event_freshness,score_event_importance
from dual_etf_live.ai_event.models import RawEvent
from dual_etf_live.ai_event.sources import (Feed,SecEdgar8kSource,SourceRegistry,SourceError,parse_rss_or_atom)
from dual_etf_live.ai_event.storage import AiEventStore

NOW=datetime(2025,2,3,16,tzinfo=timezone.utc)
CFG=AiEventConfig()


def event(**kw):
    return replace(RawEvent('bls','bls.gov','official','A','Consumer Price Index: CPI rises 0.2%',
                             'https://www.bls.gov/news.release/cpi.htm',NOW-timedelta(seconds=20),NOW),**kw)


def test_feed_dedup_and_revision(tmp_path):
    db=AiEventStore(tmp_path/'ai_event.db')
    registry=SourceRegistry((),db,CFG.filter)
    first=event()
    assert registry.persist('bls',(first,),{'etag':'e1'},NOW)==1
    assert db.cursor('bls')['p95_ingest_ms'] is None
    assert registry.persist('bls',(first,),{'etag':'e1'},NOW)==0
    copy=event(source='cnbc',origin='cnbc',tier='media',external_id='B',title='BREAKING: Consumer Price Index: CPI rises 0.2%',
               url='https://www.cnbc.com/example?utm_content=test')
    registry.persist('cnbc',(copy,),{},NOW)
    assert len(db.pending())==1 and len(db.pending()[0]['evidence'])==2
    registry.persist('bls',(event(title='CORRECTED: Consumer Price Index: CPI rises 0.4%'),),{},NOW)
    assert len(db.pending())==2 and any(c['parent_id'] for c in db.pending())
    assert db.path.stat().st_mode & 0o777==0o600
    assert (db.cursor('bls')['etag'], db.cursor('bls')['p95_ingest_ms'])==('e1',20000)
    assert db.cursor('bls')['latency_sample']==[20000]  # Only the newly inserted correction.


def test_fuzzy_merge_same_material_claim(tmp_path):
    db=AiEventStore(tmp_path/'events.db')
    r=SourceRegistry((),db,CFG.filter)
    base=event(title='Nvidia reports quarterly earnings and strong revenue guidance')
    alt=event(source='pr',origin='wire',tier='issuer',external_id='R',url='https://example.com/earnings',
              title='Nvidia reports quarterly earnings and strong revenue guidance today')
    r.persist('test',[base,alt],{},NOW)
    assert len(db.pending())==1


def test_missing_stale_future_and_noise():
    assert validate_event_freshness(event(),NOW,CFG.filter)==('FRESH',20000)
    assert validate_event_freshness(event(published_at=None),NOW,CFG.filter)==('NO_TIMESTAMP',None)
    assert validate_event_freshness(event(published_at=NOW-timedelta(hours=2)),NOW,CFG.filter)[0]=='EXPIRED'
    assert validate_event_freshness(event(published_at=NOW+timedelta(minutes=2)),NOW,CFG.filter)[0]=='CLOCK_SKEW'
    assert score_event_importance(event(title='Opinion: CPI preview and what to expect'))[0]<55


@pytest.mark.parametrize('published,checked,status',[
    ('2025-02-03T08:30','2025-02-03T09:35','FRESH'),
    ('2025-02-03T08:30','2025-02-03T09:59:59','FRESH'),
    ('2025-02-03T08:30','2025-02-03T10:00','EXPIRED'),
    ('2025-02-03T08:30','2025-02-03T10:01','EXPIRED'),
    ('2025-02-03T09:31','2025-02-03T10:17','EXPIRED'),
    ('2025-02-03T09:30','2025-02-03T09:59','FRESH'),
    ('2025-02-03T05:34','2025-02-03T09:35','EXPIRED'),
    ('2025-01-31T15:00','2025-02-03T09:35','EXPIRED'),
    ('2025-07-07T08:30','2025-07-07T09:35','FRESH'),
])
def test_opening_freshness_handover(published,checked,status):
    from dual_etf_live.calendar_utils import TZ_ET
    publication=datetime.fromisoformat(published).replace(tzinfo=TZ_ET)
    now=datetime.fromisoformat(checked).replace(tzinfo=TZ_ET)
    assert validate_event_freshness(event(published_at=publication,received_at=publication+timedelta(seconds=20)),now,CFG.filter)==(status,20000)


@pytest.mark.parametrize('title',[
    'SueWallSt Reminds Shareholders of a Lead Plaintiff Deadline: NVDA Material Agreement',
    'INVESTOR ALERT: Pomerantz Law Firm announcement for NVDA earnings',
    'Securities Class Action concerning NVDA quarterly earnings',
])
def test_law_firm_promotions_do_not_qualify_even_with_watchlist_hit(title):
    assert score_event_importance(event(source='pr-newswire',tier='issuer',title=title))[0]<55
    for agency in ('SEC','DOJ'):
        score,kind,subjects=score_event_importance(event(source='sec-8k',tier='sec',title=f'{agency} charges involving NVDA'))
        assert score>=55 and kind=='regulatory' and subjects==('NVDA',)


def test_feed_formats_and_conditional_get(monkeypatch):
    from dual_etf_live.ai_event import sources
    rss=b'<rss version="2.0"><channel><item><guid>x</guid><title>Earnings</title><pubDate>Mon, 03 Feb 2025 15:00:00 GMT</pubDate></item></channel></rss>'
    atom=b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>abc</id><title>8-K - NVIDIA CORP (0001045810)</title><updated>2025-02-03T15:00:00Z</updated><summary>Item 2.02</summary></entry></feed>'
    assert parse_rss_or_atom(rss)[0]['published_at']==NOW-timedelta(hours=1)
    assert parse_rss_or_atom(atom)[0]['external_id']=='abc'
    with pytest.raises(SourceError):
        parse_rss_or_atom(b'<!DOCTYPE test [<!ENTITY x "abc">]><rss/>')
    fetch=Mock(return_value=(304,{},b''))
    monkeypatch.setattr(sources,'get_body',fetch)
    cfg=Feed('f','https://example.com/feed','official','example.com')
    assert cfg.read({'etag':'abc','modified':'y'},NOW)==((),{})
    assert fetch.call_args.kwargs['headers']['If-None-Match']=='abc'
    sec=SecEdgar8kSource('sec-8k','https://www.sec.gov/example','sec','sec.gov',user_agent='Project owner@example.com')
    assert sec.event(parse_rss_or_atom(atom)[0],NOW).symbols==('NVDA',)
    with pytest.raises(SourceError):
        replace(sec,user_agent='bot').read({},NOW)


def test_calendar_real_offset_and_next_window():
    scheduled=parse_bls_calendar('BEGIN:VEVENT\nSUMMARY:Consumer Price Index\nDTSTART;TZID=America/New_York:20250115T083000\nEND:VEVENT')
    t=scheduled[0].at
    assert t.hour==13 and compute_polling_mode(t-timedelta(seconds=90),scheduled)[:2]==('BURST',5)
    assert compute_polling_mode(NOW,scheduled)[:2]==('ACTIVE',20)
    weekend=NOW+timedelta(days=6)
    assert compute_polling_mode(weekend,scheduled)[:2]==('SLEEP',90)
    assert compute_polling_mode(weekend,scheduled,replace(CFG.monitor,trading_day_only=False))[:2]==('IDLE',90)
    assert parse_bls_calendar('BEGIN:VEVENT\nSUMMARY:Consumer Price Index\nDTSTART:20250115T083000\nEND:VEVENT')==()


def test_config_isolation(tmp_path):
    source=tmp_path/'ai.yml'
    assert load_ai_event_config(source).mode=='paper'
    source.write_text('risk:\n  default_shares: 2\n')
    assert load_ai_event_config(source).risk.default_shares==2
    for raw in ('risk:\n  default_shares: true\n','risk:\n  max_shares_per_trade: 3\n','portfolio: {}\n','decision:\n  min_rr_ratio: .nan\n'):
        source.write_text(raw)
        with pytest.raises(ValueError):
            load_ai_event_config(source)


def test_worker_never_calls_ai_for_idle_noise_or_duplicate(tmp_path,monkeypatch):
    from dual_etf_live.ai_event import monitor
    from dual_etf_live.ai_event.analyzer import watch
    from dual_etf_live.ai_event.config import AiEventSecrets
    from dual_etf_live.ai_event.models import VerificationBundle
    db=AiEventStore(tmp_path/'events.db')
    r=SourceRegistry((),db,CFG.filter)
    w=monitor.EventTradingOrchestrator(db,CFG,AiEventSecrets(),r,None)
    verify=Mock(return_value=VerificationBundle((),.9,True,'primary'))
    llm=Mock(return_value=watch('NO_EDGE'))
    monkeypatch.setattr(monitor,'verify_event',verify)
    monkeypatch.setattr(monitor,'analyze_event',llm)
    def clock(): return NOW
    assert w.analyze_pending(clock)==[]
    r.persist('bls',[event(title='Opinion: What to expect from CPI preview')],{},NOW)
    assert w.analyze_pending(clock)==[]
    llm.assert_not_called()
    r.persist('bls',[event()],{},NOW)
    assert len(w.analyze_pending(clock))==1
    r.persist('bls',[event()],{},NOW)
    assert w.analyze_pending(clock)==[]
    assert llm.call_count==verify.call_count==1


def test_sec_submissions_use_issuer_cik_and_matching_accession(monkeypatch):
    import json
    from dual_etf_live.ai_event import sources
    accession='0001193125-25-123456'
    data={'filings':{'recent':{'accessionNumber':['0001193125-25-123455',accession],'items':['1.01','2.02']}}}
    mocked=Mock(return_value=(200,{},json.dumps(data).encode()))
    monkeypatch.setattr(sources,'get_body',mocked)
    feed=SecEdgar8kSource('sec-8k','https://www.sec.gov/example','sec','sec.gov',user_agent='Project owner@example.com')
    sample=event(source='sec-8k',origin='sec.gov',tier='sec',external_id=accession,symbols=('NVDA',),excerpt='')
    (result,),blocked=feed._enrich([sample],{})
    assert not blocked and 'Item 2.02' in result.excerpt and '1.01' not in result.excerpt
    assert mocked.call_args.args[0]=='https://data.sec.gov/submissions/CIK0001045810.json'


def test_monitor_boundaries_and_verified_schedule():
    from pathlib import Path
    from zoneinfo import ZoneInfo
    from dual_etf_live.ai_event.calendar_watcher import load_schedule
    east=ZoneInfo('America/New_York')
    releases=load_schedule(Path(__file__).resolve().parents[1]/'ai_event_schedule.json')
    decisions=[e for e in releases if e.source=='fed']
    assert len(decisions)==7 and all(e.at.astimezone(east).hour==14 for e in decisions)
    for clock,label in [('2025-02-03T08:24:59','SLEEP'),('2025-02-03T08:25:00','ACTIVE'),
                        ('2025-02-03T15:59:59','ACTIVE'),('2025-02-03T16:00:00','SLEEP'),
                        ('2025-11-28T12:59:59','ACTIVE'),('2025-11-28T13:00:00','SLEEP'),
                        ('2025-12-25T11:00:00','SLEEP'),('2025-07-07T08:25:00','ACTIVE')]:
        assert compute_polling_mode(datetime.fromisoformat(clock).replace(tzinfo=east),releases)[0]==label


def test_sleep_avoids_network_and_paper_day_is_unique(tmp_path,monkeypatch):
    from dual_etf_live.ai_event import monitor
    from dual_etf_live.ai_event.config import AiEventSecrets,save_ai_event_settings
    db=AiEventStore(tmp_path/'events.db')
    registry=Mock()
    registry.collect.return_value=0
    remote=Mock(return_value=((),()))
    monkeypatch.setattr(monitor,'refresh_release_calendar',remote)
    config_path=tmp_path/'ai_event_config.yaml'
    w=monitor.EventTradingOrchestrator(db,CFG,AiEventSecrets(),registry,None,config_path=config_path)
    before=NOW-timedelta(hours=4)
    assert w.run_once(before)=={'ingested':0,'decisions':[]}
    registry.collect.assert_not_called()
    remote.assert_not_called()
    w.collect(NOW); w.collect(NOW+timedelta(minutes=1))
    assert db.dashboard(NOW)['paper_observation_days']==1
    save_ai_event_settings(config_path,{'underlying_take_profit_pct':6.5,'trading_day_only':False},tmp_path)
    assert w.collect(before)==0
    assert w.cfg.decision.underlying_take_profit_pct==6.5
    assert registry.collect.call_count==3


def test_deferred_entry_rechecks_quotes_not_ai(tmp_path,monkeypatch):
    from dual_etf_live.ai_event import monitor
    from dual_etf_live.ai_event.config import AiEventSecrets
    from dual_etf_live.ai_event.dedup_filter import cluster_from_dict
    from dual_etf_live.ai_event.models import EventAnalysis,LatencyMetrics,TradePlan,VerificationBundle
    db=AiEventStore(tmp_path/'events.db')
    registry=SourceRegistry((),db,CFG.filter)
    registry.persist('bls',[event()],{},NOW)
    cluster=cluster_from_dict(db.pending()[0])
    db.save_decision(cluster,VerificationBundle((),.9,True,'verified'),EventAnalysis('event','LONG',.9,(),(),(),'test'),
                     TradePlan(cluster.id,NOW,reason='WAIT_FOR_ENTRY_TIMING'),LatencyMetrics(),state='DEFERRED')
    worker=monitor.EventTradingOrchestrator(db,CFG,AiEventSecrets(),registry,Mock(),market=Mock())
    evaluator=Mock(side_effect=[TradePlan(cluster.id,NOW,reason='WAIT_FOR_ENTRY_TIMING'),
                                TradePlan(cluster.id,NOW+timedelta(seconds=16),reason='PRICED_IN')])
    llm=Mock()
    monkeypatch.setattr(monitor,'build_trade_plan',evaluator)
    monkeypatch.setattr(monitor,'analyze_event',llm)
    worker.analyze_pending(lambda:NOW)
    worker.analyze_pending(lambda:NOW+timedelta(seconds=5))
    worker.analyze_pending(lambda:NOW+timedelta(seconds=16))
    assert evaluator.call_count==2
    llm.assert_not_called()
    assert db.dashboard(NOW)['plans'][0]['reason']=='PRICED_IN'


def test_runtime_overrides_reload_without_touching_base(tmp_path):
    from types import SimpleNamespace
    from dual_etf_live.ai_event.config import (AiEventSecrets, reset_ai_event_settings, save_ai_event_settings,
                                               settings_override_path)
    from dual_etf_live.ai_event.monitor import EventTradingOrchestrator
    state=tmp_path/'.schwab'/'state'
    base=tmp_path/'ai_event_config.yaml'
    original=b'# versioned defaults\nrisk:\n  budget_usd: 300\n'
    base.write_bytes(original)
    db=AiEventStore(state/'ai_event.db')
    paper=SimpleNamespace(risk=SimpleNamespace())
    executor=SimpleNamespace()
    registry=SimpleNamespace()
    worker=EventTradingOrchestrator(db,load_ai_event_config(base),AiEventSecrets(),registry,paper,
                                   executor=executor,config_path=base)
    worker._refresh_config()
    assert db.dashboard()['last_config_sync'] is None
    save_ai_event_settings(base,{'underlying_take_profit_pct':7,'budget_usd':400},state,state_dir=state)
    override=settings_override_path(state)
    assert override.stat().st_mode & 0o777==0o600
    assert base.read_bytes()==original and load_ai_event_config(base).risk.budget_usd==300
    worker._refresh_config()
    assert worker.cfg.risk.budget_usd==400 and worker.cfg.decision.underlying_take_profit_pct==7
    assert worker.cfg is paper.cfg is paper.risk.cfg is executor.cfg and registry.filter_cfg is worker.cfg.filter
    assert db.dashboard()['last_config_sync'] is not None
    override.write_text('mode: live\n')
    with pytest.raises(ValueError):
        load_ai_event_config(base,state_dir=state)
    worker._refresh_config()
    assert worker.cfg.mode=='paper' and worker.cfg.risk.budget_usd==400
    reset_ai_event_settings(base,state,state_dir=state)
    worker._refresh_config()
    assert worker.cfg.risk.budget_usd==300 and worker.cfg.decision.underlying_take_profit_pct==5
    assert base.read_bytes()==original and not override.exists()


def test_runtime_does_not_follow_override_symlink(tmp_path):
    from dual_etf_live.ai_event.config import reset_ai_event_settings, save_ai_event_settings, settings_override_path
    base=tmp_path/'base.yaml'
    base.write_text('mode: paper\n')
    state=tmp_path/'state'
    state.mkdir()
    settings_override_path(state).symlink_to(base)
    for fn in (lambda: load_ai_event_config(base,state_dir=state),
               lambda: save_ai_event_settings(base,{'default_shares':2},state,state_dir=state),
               lambda: reset_ai_event_settings(base,state,state_dir=state)):
        with pytest.raises(ValueError):
            fn()
    assert base.read_text()=='mode: paper\n'


def mock_feed_reply(code, *, location=None, body=b''):
    reply=Mock(status_code=code,headers={'Location':location} if location else {})
    reply.iter_content.side_effect=lambda n: (body[i:i+n] for i in range(0,len(body),n))
    manager=MagicMock()
    manager.__enter__.return_value=reply
    return manager


def test_redirects_default_off_and_bounded_same_host():
    from dual_etf_live.ai_event.sources import get_body
    url='https://www.prnewswire.com/rss/news-releases-list.rss/'
    redirects=[mock_feed_reply(301,location=url.rstrip('/')),mock_feed_reply(200,body=b'<rss/>')]
    client=Mock()
    client.get.side_effect=redirects
    assert get_body(url,session=client,max_redirects=2,params={'a':1})==(200,{},b'<rss/>')
    assert client.get.call_args.args==(url.rstrip('/'),)
    assert client.get.call_args.kwargs['params'] is None
    assert all(call.kwargs['allow_redirects'] is False for call in client.get.call_args_list)
    client.reset_mock(side_effect=True)
    client.get.return_value=redirects[0]
    with pytest.raises(SourceError,match='^HTTP_301$'):
        get_body(url,session=client)
    client.get.assert_called_once()


@pytest.mark.parametrize('locations',[
    ('https://other.example/feed',), ('http://example.com/feed',), ('/a',),
    ('/b','/a'), ('/b','/c','/d'), ('https://user@example.com/feed',),
    ('https://example.com:8443/feed',), ('/b\tfoo',),
])
def test_unsafe_or_excess_feed_redirects(locations):
    from dual_etf_live.ai_event.sources import get_body
    client=Mock()
    client.get.side_effect=[mock_feed_reply(302,location=loc) for loc in locations]
    with pytest.raises(SourceError,match='^HTTP_302$'):
        get_body('https://example.com/a',session=client,max_redirects=2)
    assert client.get.call_count==len(locations)


def test_fda_access_block_stops_polling(tmp_path,monkeypatch):
    from dual_etf_live.ai_event import sources
    from dual_etf_live.ai_event.config import AiEventSecrets
    fda=next(f for f in sources.configured_sources(AiEventSecrets()) if f.name=='fda-drugs')
    req=Mock(return_value=mock_feed_reply(302,location='/apology_objects/abuse-detection-apology.html'))
    monkeypatch.setattr(sources.requests,'get',req)
    db=AiEventStore(tmp_path/'events.db')
    registry=SourceRegistry((fda,),db,CFG.filter)
    assert registry.collect(NOW,'ACTIVE',20)==0
    assert db.cursor(fda.name)['last_error']=='ACCESS_BLOCKED_HTTP_302'
    assert registry.collect(NOW+timedelta(minutes=30),'ACTIVE',20)==0
    req.assert_called_once()


def test_white_house_accepts_larger_feed_and_releases(monkeypatch):
    from dual_etf_live.ai_event import sources, verifier
    from dual_etf_live.ai_event.config import AiEventSecrets
    feed=next(f for f in sources.configured_sources(AiEventSecrets()) if f.name=='white-house')
    assert feed.max_bytes==2_097_152
    xml=(b'<rss xmlns:content="urn:test"><channel><item><title>New tariff</title>'
         b'<link>https://www.whitehouse.gov/releases/new-tariff/</link><description>Summary</description>'
         b'<content:encoded>'+b'x'*600_000+b'</content:encoded></item></channel></rss>')
    req=Mock(side_effect=lambda *a,**k: mock_feed_reply(200,body=xml))
    monkeypatch.setattr(sources.requests,'get',req)
    with pytest.raises(SourceError,match='^RESPONSE_LIMIT$'):
        sources.get_body(feed.url)
    (item,),_=feed.read({},NOW)
    assert item.excerpt=='Summary'
    monkeypatch.setattr(verifier,'validate_safe_public_https_url',lambda url,**kwargs:url)
    page=Mock(return_value=(200,{'Content-Type':'text/html'},b'<p>New tariff is published. '+b'This is a test of the approved official releases path. '*3+b'</p>'))
    monkeypatch.setattr(verifier,'get_body',page)
    assert verifier._retrieve(item,'',None)
    assert 'max_redirects' not in page.call_args.kwargs


def test_latency_only_counts_unique_steady_state_messages(tmp_path):
    db=AiEventStore(tmp_path/'events.db')
    registry=SourceRegistry((),db,CFG.filter)
    name='sec-8k'
    old=event(source=name,external_id='old',published_at=NOW.replace(year=2013))
    assert registry.persist(name,[old],{},NOW)==1
    c=db.cursor(name)
    assert (c['bootstrap_seen'],c['seen'],c['latency_sample'],c['p50_ingest_ms'],c['p95_ingest_ms'])==(1,1,[],None,None)
    t=NOW+timedelta(minutes=1)
    assert registry.persist(name,[replace(old,received_at=t)],{},t)==0
    assert db.cursor(name)['latency_sample']==[]
    recent=event(source=name,external_id='recent',received_at=t,published_at=t-timedelta(seconds=32))
    assert registry.persist(name,[recent],{},t)==1
    assert registry.persist(name,[replace(recent,received_at=t+timedelta(minutes=1))],{},t+timedelta(minutes=1))==0
    t+=timedelta(hours=12)
    catchup=event(source=name,external_id='gap',received_at=t,published_at=t-timedelta(minutes=30))
    assert registry.persist(name,[catchup],{},t)==1
    historical=event(source=name,external_id='late-old',received_at=t,published_at=t-timedelta(hours=1))
    assert registry.persist(name,[historical],{},t)==1
    c=db.cursor(name)
    assert (c['seen'],c['bootstrap_seen'],c['backlog_seen'],c['realtime_seen'])==(4,1,2,1)
    assert c['latency_sample']==[32_000] and c['p50_ingest_ms']==c['p95_ingest_ms']==32_000


def test_dashboard_keeps_processing_times_but_excludes_backlog_ingest(tmp_path,monkeypatch):
    from dual_etf_live.ai_event import monitor
    from dual_etf_live.ai_event.analyzer import watch
    from dual_etf_live.ai_event.config import AiEventSecrets
    from dual_etf_live.ai_event.models import VerificationBundle
    db=AiEventStore(tmp_path/'events.db')
    registry=SourceRegistry((),db,CFG.filter)
    worker=monitor.EventTradingOrchestrator(db,CFG,AiEventSecrets(),registry,None)
    monkeypatch.setattr(monitor,'verify_event',Mock(return_value=VerificationBundle((),.9,True,'primary')))
    monkeypatch.setattr(monitor,'analyze_event',Mock(return_value=watch('NO_EDGE')))
    registry.persist('bls',[event()],{},NOW)
    assert len(worker.analyze_pending(lambda:NOW))==1
    metrics=db.dashboard(NOW)['latency']
    assert metrics['backlog_count']==1 and metrics['ingest_ms'] is None and metrics['end_to_end_ms'] is None
    assert metrics['verification_ms']['n']==metrics['analysis_ms']['n']==1
    t=NOW+timedelta(minutes=1)
    recent=event(external_id='new',title='Employment Situation: unemployment rate at 4.5%',
                 received_at=t,published_at=t-timedelta(seconds=32))
    registry.persist('bls',[recent],{},t)
    assert len(worker.analyze_pending(lambda:t))==1
    metrics=db.dashboard(t)['latency']
    assert metrics['ingest_ms']==metrics['end_to_end_ms']=={'n':1,'p50':32_000,'p95':32_000}
    assert metrics['verification_ms']['n']==metrics['analysis_ms']['n']==2


def test_sec_out_of_universe_scoring_leaves_official_policy_unchanged():
    unknown=event(source='sec-8k',tier='sec',title='8-K - Example REIT',excerpt='Item 1.01')
    assert score_event_importance(unknown)==(49,'corporate',())
    score,_,subjects=score_event_importance(replace(unknown,title='8-K - NVIDIA CORP',symbols=('NVDA',)))
    assert score>=55 and subjects==('NVDA',)
    policy=event(source='white-house',tier='official',title='Executive order regarding tariffs')
    assert score_event_importance(policy)==(65,'policy',())


@pytest.mark.parametrize('tier,title,excerpt',[
    ('wire','Petrobras Concludes Acquisition of Regional Asset',''),
    ('wire','SABESP Reports Social Tariff Expansion',''),
    ('issuer','European issuer reports earnings',''),
])
def test_non_macro_wire_and_issuer_without_subjects_are_demoted(tier,title,excerpt):
    assert score_event_importance(event(source='alpaca',tier=tier,title=title,excerpt=excerpt))[0]==49
    headline='United States Federal Reserve announces monetary policy decision'
    assert score_event_importance(event(source='alpaca',tier='wire',title=headline))[0]>=55
    assert score_event_importance(event(source='alpaca',tier='wire',title='NVDA earnings results'))[0]>=55
