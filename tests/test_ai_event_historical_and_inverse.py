from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from dual_etf_live.ai_event import historical_study as h
from tests.test_ai_event_strategy_and_panel_v2 import et,make_bar


def test_half_open_windows_and_duplicate_events():
    start=et('2025-01-01T00:00')
    end=start+timedelta(days=121)
    wins=list(h.iter_windows(start,end))
    assert len(wins)==3 and wins[-1][-1]==h.utcstamp(end)
    assert all(a[1]==b[0] for a,b in zip(wins,wins[1:]))
    e=SimpleNamespace(id='same',published_at=start)
    assert list(h.unique_events([e,e]))==[e]


def test_bar_cache_is_bounded_and_conflicting_vintage_rolls_back(tmp_path):
    at=et('2025-02-03T10:00')
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    b=make_bar(at)
    assert cache.store('SPY','intraday',at,b.end,[b])==1
    assert cache.has('SPY','intraday',at,b.end)
    assert cache.load('SPY','intraday',at,b.end)==[b]
    assert not cache.load('SPY','intraday',at,at)
    with pytest.raises(ValueError,match='CONFLICTING_BAR_REVISION'):
        cache.store('SPY','intraday',at,b.end,[make_bar(at,101.)])
    assert cache.load('SPY','intraday',at,b.end)==[b]


def test_no_provider_calls_after_incomplete_pagination():
    response=(200,{},b'{"bars":[{}],"next_page_token":"a"}')
    fetch=Mock(return_value=response)
    with pytest.raises(ValueError,match='REPEATED_PAGE_TOKEN'):
        list(h._alpaca_pages('v2/stocks/SPY/bars',{}, {},'bars',fetcher=fetch,limiter=Mock()))
    assert fetch.call_count==2


def test_split_keeps_holding_period_outside_boundaries():
    start,end=et('2025-01-01T00:00'),et('2025-09-01T00:00')
    days=h.session_days(start,end)
    splits=h.purged_splits(days)
    left,right=splits['development']
    event=lambda d:SimpleNamespace(published_at=h.get_execution_window(d).market_open_utc,
                           available_at=h.get_execution_window(d).market_open_utc)
    assert h.within_section([event(left),event(right)],splits['development'])==[event(left)]
    assert len([d for d in days if right<d<splits['validation'][0]])==3


def test_research_instrument_parameters_do_not_change_stable_defaults():
    from dual_etf_live.ai_event import backtest as bt
    from tests.test_ai_event_monitor import CFG
    events,bars=bt.demo_fixture()
    old=bt._replay(events,bars,CFG,15,True,())
    assert old==bt._replay(events,bars,CFG,15,True,(),spread_by_ticker={},min_rr_by_leverage={},ticker_override_by_event={})
    e=events[0]
    results=[]
    bt._replay([e],bars,CFG,15,True,{'PLTZ'},trace=results,ticker_override_by_event={e.id:'PLTZ'})
    assert results[0]['ticker']=='PLTZ' and results[0]['outcome']=='INELIGIBLE'


def test_rolling_index_does_not_return_future_publication_bar(tmp_path):
    at=et('2025-02-03T10:00')
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    b=make_bar(at)
    cache.store('SPY','intraday',at,b.end,[b])
    index=h.RollingIndex(cache,b.end)
    assert index.for_time(at).get(('SPY','intraday')).latest(at) is None
    assert index.for_time(b.end).get(('SPY','intraday')).latest(b.end)==b


def test_inverse_research_rejects_prelisting_and_requires_completed_warmup(tmp_path):
    from dual_etf_live.ai_event import inverse_study as inv
    at=et('2025-06-05T10:00')
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    index=h.RollingIndex(cache,at+timedelta(days=100))
    e=SimpleNamespace(underlying='PLTR',ticker='PLTD',available_at=at)
    assert inv._alternate(e,index,inv.ALTERNATIVES) is None
    e.available_at=et('2025-06-09T10:00')
    assert inv._alternate(e,index,inv.ALTERNATIVES) is None


def test_event_spans_merge_and_cap_windows():
    start,end=et('2025-01-01T00:00'),et('2025-06-01T00:00')
    cats=[SimpleNamespace(underlying='PLTR',published_at=et(f'2025-02-{i:02d}T10:00')) for i in (3,12,20,28)]
    spans=h.event_spans(cats,start,end)
    assert 'PLTZ' in spans and 'PLTD' in spans
    assert all(a<b and b-a<=timedelta(days=25) for a,b in spans['PLTZ'])
    assert all(a[1]<=b[0] for a,b in zip(spans['PLTZ'],spans['PLTZ'][1:]))


def test_cache_reopens_after_interleaved_writes(tmp_path):
    at=et('2025-02-03T10:00')
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    first,second=make_bar(at),make_bar(at+timedelta(minutes=5))
    assert not cache.has('SPY','intraday',at,first.end)
    handle=cache._ro
    cache.store('SPY','intraday',at,first.end,[first])
    assert cache.has('SPY','intraday',at,first.end) and cache._ro is not handle
    cache.store('SPY','intraday',first.end,second.end,[second])
    assert cache.load('SPY','intraday',at,second.end)==[first,second]
    cache.close()
    assert cache._ro is None
    assert cache.load('SPY','intraday',at,second.end)==[first,second]
    cache.close()


def test_bucketed_frames_match_direct_completed_bars(tmp_path):
    at=et('2025-02-03T10:00')
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    previous,future=make_bar(at-timedelta(minutes=5)),make_bar(at)
    index=h.RollingIndex(cache,future.end)
    for frame in h.FRAMES:
        cache.store('SPY',frame,previous.start,future.end,[previous,future])
        indexed=index.for_time(at).get(('SPY',frame))
        assert indexed.latest(at)==cache.load('SPY',frame,previous.start,at)[-1]==previous
        view=index.for_time(future.end).get(('SPY',frame))
        assert view.latest(future.end)==future
    cache.close()


def test_compare_includes_strata_and_reuses_equivalent_solo_stats():
    from tests.test_ai_event_monitor import CFG
    events,bars=h.bt.demo_fixture()
    events=events[:1]
    index=h.bt._prepare_bars(bars,h.bt._replay_symbols(events))
    at=events[0].available_at
    args=(events,index,CFG,at,at+timedelta(days=3),())
    kinds={events[0].id:'earnings'}
    expected=h.compare(*args,kinds=kinds)
    solo={}
    assert h.compare(*args,kinds=kinds,solo_cache=solo)==expected
    assert solo and h.compare(*args,kinds=kinds,solo_cache=solo)==expected
    strata=expected['A_BASELINE']['strata']
    assert 'kind:earnings' in strata and 'priced_in:<0.35' in strata


def test_latest_obeys_completed_bar_and_lower_bound(tmp_path):
    at=et('2025-02-03T10:00')
    first,future=make_bar(at-timedelta(minutes=5)),make_bar(at)
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    cache.store('SPY','intraday',first.start,future.end,[first,future])
    assert cache.latest('SPY','intraday',at)==first
    assert cache.latest('SPY','intraday',at,min_start=at) is None
    assert cache.latest('SPY','intraday',future.end)==future
    cache.close()


@pytest.mark.parametrize('bars_resume', [True,False])
def test_event_index_matches_rolling_across_deadline_gap(tmp_path,bars_resume):
    from dataclasses import replace
    from tests.test_ai_event_monitor import CFG
    events,frames=h.bt.demo_fixture()
    original=events[0]
    at=original.available_at
    event=replace(original,published_at=at-timedelta(hours=18),hold_days=3)
    other=replace(event,id='later',published_at=at+timedelta(days=28,hours=-18),available_at=at+timedelta(days=28))
    start,end=event.published_at-timedelta(days=1),other.available_at+timedelta(days=7)
    recovery=h.nth_nyse_trading_day_after(h.er._day(at),4)
    recovery_bar=make_bar(h.get_execution_window(recovery).market_open_utc)
    frames['SPY','intraday']=[make_bar(event.published_at-timedelta(minutes=5)),*frames['SPY','intraday']]
    frames['SSO','intraday']=[b for b in frames['SSO','intraday'] if b.start<at+timedelta(minutes=20)]
    frames['SSO','intraday'] += ([recovery_bar] if bars_resume else [])+[make_bar(other.available_at)]
    cache=h.BarCache(tmp_path/'bars_cache.sqlite',create=True)
    for key in {(s,f) for s in ('SPY','SSO') for f in h.FRAMES}:
        cache.store(*key,start-timedelta(days=40),end,frames[key])
    rows=[event,other]
    index=h.build_event_index(rows,cache,end)
    rolling=h.RollingIndex(cache,end)
    assert h.compare(rows,index,CFG,start,end,())==h.compare(rows,rolling,CFG,start,end,())
    trace=[]
    h.bt._replay(rows,{},CFG,15,True,(),indexed=index,trace=trace)
    assert trace[0]['outcome']==('CLOSED' if bars_resume else 'UNRESOLVED')
    if bars_resume:
        assert trace[0]['exit_reason']=='TIME_EXIT'
        assert trace[0]['exit_at']==recovery_bar.start
    assert index.for_time(other.available_at).get(('SPY','intraday')).latest(other.published_at) is None
    cache.close()
