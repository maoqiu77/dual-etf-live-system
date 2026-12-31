from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import Mock

import pytest
import requests
from dual_etf_live.ai_event import monitor,web_search as web
from dual_etf_live.ai_event.config import AiEventSecrets,WebSearchConfig,resolve_ai_llm_config
from dual_etf_live.ai_event.decision import assess_asset_price,build_trade_plan
from dual_etf_live.ai_event.dedup_filter import cluster_from_dict
from dual_etf_live.ai_event.models import MacroFilterResult
from dual_etf_live.ai_event.sources import SourceRegistry
from dual_etf_live.ai_event.technical import Bar
from dual_etf_live.llm_brief import load_llm_config
from .test_ai_event_execution_and_risk import fixture,plan,quote
from .test_ai_event_monitor import NOW,CFG,event

WS=WebSearchConfig(enabled=True)
SECRET=AiEventSecrets(ai_event_llm_base_url='https://api.example.org',ai_event_llm_api_key='fictional-credential')
URL='https://example.org/news'
PRE=NOW-timedelta(hours=2,minutes=20)
ASSET=dict(underlying='NVDA',direction='LONG',confidence=.9,strength=.8,hold_days=2,rationale='growth',risks=[],pricing_hypothesis='test',event_index=0)
EVENT=dict(title='release',event_time=(PRE-timedelta(minutes=10)).isoformat(),source_url=URL,source_org='issuer',summary='test',symbols=['NVDA'],kind='earnings')
DATA=dict(summary='test',recent_events=[EVENT],upcoming_events=[dict(EVENT,event_time=(NOW+timedelta(days=1)).isoformat())],watchlist=[ASSET,dict(ASSET,underlying='XYZ')])


def reply(obj=DATA):
    output=[dict(type='web_search_call',status='completed',action=dict(sources=[dict(url=URL)])),
            dict(type='message',content=[dict(text='sources\n```json\n'+json.dumps(obj)+'\n```',annotations=[dict(type='url_citation',url=URL+'/?utm_source=a')])])]
    return dict(status='completed',output=output)


def sender(obj=DATA):
    response=Mock(status_code=200)
    response.json.return_value=reply(obj)
    return Mock(return_value=response)


def worker(fixture):
    return monitor.EventTradingOrchestrator(fixture.store,replace(CFG,web_search=WS),SECRET,
        SourceRegistry((),fixture.store,CFG.filter),fixture.paper,env=fixture.store.path.parent/'missing')


def test_isolation(tmp_path,monkeypatch):
    monkeypatch.delenv('LLM_API_KEY',raising=False)
    env=tmp_path/'settings'
    env.write_text('LLM_API_KEY=original\n')
    assert resolve_ai_llm_config(env,SECRET).api_key==SECRET.ai_event_llm_api_key
    assert not resolve_ai_llm_config(env,replace(SECRET,ai_event_llm_api_key='')).enabled
    assert load_llm_config(env).api_key=='original'
    assert not resolve_ai_llm_config(env,replace(SECRET,ai_event_llm_base_url='https://user@host')).enabled


def test_provenance(tmp_path):
    data=reply()
    assert web.inspect_web_search_response(200,data)['search_evidence']
    data['output'][0]['status']='failed'
    assert not web.inspect_web_search_response(200,data)['search_evidence']
    data=reply();data['output'][0]['action']['sources'][0]['url']=URL+'2'
    assert not web.inspect_web_search_response(200,data)['search_evidence']
    post=sender(dict(DATA,recent_events=[dict(EVENT,source_url=URL+'2')]))
    r=web.run_premarket_web_search(PRE,tmp_path/'missing',SECRET,WS,post=post)
    assert not r.watchlist and not r.recent_events[0]['source_url']
    assert post.call_args.kwargs['json']['tool_choice']=='required' and not post.call_args.kwargs['allow_redirects']
    assert post.call_args.kwargs['timeout']==(10,90.)
    assert not web.run_premarket_web_search(PRE,tmp_path/'missing',SECRET,WS,post=sender(dict(DATA,watchlist=[dict(ASSET,strength=True)]))).ok
    err=Mock(side_effect=requests.Timeout(SECRET.ai_event_llm_api_key))
    r=web.run_premarket_web_search(PRE,tmp_path/'missing',SECRET,WS,post=err)
    assert not r.ok and SECRET.ai_event_llm_api_key not in repr(r)


def test_briefing(fixture,monkeypatch):
    w=worker(fixture); post=sender();monkeypatch.setattr(web.requests,'post',post)
    for t in [PRE-timedelta(minutes=1),PRE-timedelta(days=1),NOW]:
        assert w.run_premarket_briefing(lambda:t)['status']=='SKIPPED'
    assert w.run_premarket_briefing(lambda:PRE)['watchlist_count']==2
    assert w.run_premarket_briefing(lambda:PRE)['status']=='SKIPPED' and post.call_count==1
    d=w.store.dashboard(PRE)
    assert len(d['plans'])==1 and d['upcoming_catalysts'] and d['recent_catalysts']
    assert len(d['watchlist_transitions'])==2 and len(w.remote)==1
    w.market=Mock();evaluate=Mock(return_value=replace(plan(),action='WATCH',reason='PRICED_IN'))
    monkeypatch.setattr(monitor,'build_trade_plan',evaluate)
    w._review_open(lambda:PRE+timedelta(minutes=54));evaluate.assert_not_called()
    w._review_open(lambda:PRE+timedelta(minutes=55));evaluate.assert_called_once()
    assert evaluate.call_args.args[0].subjects==('NVDA',)


def test_retry(fixture,monkeypatch):
    post=Mock(side_effect=requests.Timeout());monkeypatch.setattr(web.requests,'post',post)
    w=worker(fixture)
    for m in [0,2,5,11]:
        w.run_premarket_briefing(lambda:PRE+timedelta(minutes=m))
    assert post.call_count==2


@pytest.mark.parametrize('minutes,reason',[(1,'WAIT_FOR_RTH'),(60,'WEB_SEARCH_STALE_EVENT')])
def test_wire(fixture,monkeypatch,minutes,reason):
    w=worker(fixture)
    obj=dict(summary='test',source_url=URL,source_org='issuer',verified=True,stance='LONG',confidence=.9,
             first_published_at=(NOW-timedelta(minutes=minutes)).isoformat(),assets=[ASSET],paths=['growth'],risks=[],pricing_hypothesis='gap')
    post=sender(obj);monkeypatch.setattr(web.requests,'post',post)
    e=event(source='alpaca',tier='wire',title='NVDA earnings',url=URL)
    w.registry.persist('alpaca',[e],{},NOW)
    c=cluster_from_dict(w.store.pending()[0]);assert c.score>=70
    assert not w._can_intraday_web_search(replace(c,score=69),NOW)
    p=w.analyze_pending(lambda:NOW)[0]
    assert p.reason==('MARKET_DATA_NOT_CONFIGURED' if minutes==1 else reason)
    assert bool(w.store.current_watchlist_map())==(minutes==1)
    assert not w._can_intraday_web_search(c,NOW) and post.call_count==1
    for i in range(3): assert w._reserve(NOW,str(i),'intraday_web_search')
    assert not w._reserve(NOW,'extra','intraday_web_search')
    for h in (1,2):
        for i in range(4): assert w._reserve(NOW+timedelta(hours=h,minutes=h),f'{h}-{i}','intraday_web_search')
    assert not w._reserve(NOW+timedelta(hours=4),'day','intraday_web_search')


def test_transitions(fixture):
    for side in ['SHORT','LONG','WATCH']:
        fixture.store.apply_watchlist_updates([dict(ASSET,direction=side)],trigger_kind='INTRADAY',trigger_event_id='a',now=NOW)
    assert [(x['from_direction'],x['to_direction']) for x in fixture.store.dashboard(NOW)['watchlist_transitions']]==[
        ('LONG','WATCH'),('SHORT','LONG'),('NONE','SHORT')]


@pytest.mark.parametrize('mode',['cancel','close','pending','watch'])
def test_reversal(fixture,mode):
    b=fixture.paper;b.submit(plan(),NOW)
    t=NOW+timedelta(seconds=10)
    if mode!='cancel': b.reconcile_open_positions(lambda _:quote(t,99.,99.5),t)
    if mode=='pending': t+=timedelta(hours=6)
    result=b.handle_thesis_change('NVDA','WATCH' if mode=='watch' else 'SHORT',.85,now=t,quote_fetcher=lambda _:quote(t,99.,100.))
    if mode=='cancel': assert result=='CANCELED_WORKING'
    elif mode=='watch': assert result=='WATCH_WARNING' and fixture.store.dashboard(t)['positions']
    else:
        if mode=='pending':
            assert result=='PENDING_REVERSAL_CLOSE'
            t=NOW+timedelta(days=1);b.reconcile_open_positions(lambda _:quote(t,99.,100.),t)
        else:
            assert result=='CLOSED_OPPOSITE' and b.submit(plan(event_id='other'),t)=='UNDERLYING_COOLDOWN'
        assert fixture.store.dashboard(t)['reviews'][0]['exit_reason']=='THESIS_REVERSAL'


def test_weekend_reference_and_price_veto(fixture,monkeypatch):
    w=worker(fixture);pub=PRE-timedelta(days=1);now=PRE+timedelta(minutes=55)
    monkeypatch.setattr(web.requests,'post',sender(dict(DATA,recent_events=[dict(EVENT,event_time=pub.isoformat())])))
    w.run_premarket_briefing(lambda:PRE)
    def bar(t): return Bar(t-timedelta(minutes=5),t,100,101,99,100,100)
    daily=[bar(pub-timedelta(days=i)) for i in range(25,1,-1)]
    def bars(sym,t,*,intraday): return [bar(pub-timedelta(hours=40)),bar(now)] if intraday else daily
    w.market=Mock(bars=bars,quote=lambda s:quote(now,105,105.01) if s=='NVDA' else quote(now,100,100.01))
    w.market.macro_filter.return_value=MacroFilterResult('NORMAL_BULL',('LONG',))
    w._review_open(lambda:now)
    assert w.store.dashboard(now)['plans'][0]['reason']=='PRICED_IN'
