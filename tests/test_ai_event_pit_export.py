from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

import pytest

from dual_etf_live.ai_event import pit_export as pit
from dual_etf_live.ai_event.backtest import load_jsonl, run_historical_backtest
from dual_etf_live.ai_event.config import AiEventConfig
from dual_etf_live.ai_event.technical import Bar
from dual_etf_live.calendar_utils import TZ_ET


def et(value):
    return datetime.fromisoformat(value).replace(tzinfo=TZ_ET)


def test_edgar_submissions_use_causal_acceptance_and_dedup(monkeypatch):
    monkeypatch.setattr(pit,'CIK_TO_TICKER',{'1045810':'NVDA'})
    cols = dict(form=['8-K','8-K/A','8-K','8-K','10-Q','8-K'],
                items=['2.02,9.01','8.01','9.01','5.02','1.01','1.05'])
    cols['acceptanceDateTime'] = [f'2025-02-03T{v}Z' for v in
                                 ('14:00:12','14:04:00','14:05:00','14:06:00','14:12:00','15:06:00')]
    cols['accessionNumber'] = [f'0001045810-25-{i:06}' for i in range(6)]
    fetcher=Mock(return_value=(200,{},json.dumps({'filings':{'recent':cols}}).encode()))
    limiter=Mock()
    rows=pit.fetch_sec_8k_events('Example example@example.test',et('2025-02-03T08:20'),et('2025-02-03T10:00'),
                                 fetcher=fetcher,limiter=limiter)
    assert [row.id for row in rows]==['sec-'+cols['accessionNumber'][i] for i in (0,3)]
    assert rows[0].published_at==et('2025-02-03T09:00:12')
    assert rows[0].provenance.startswith('https://www.sec.gov/Archives/')
    limiter.acquire.assert_called_once()
    assert fetcher.call_args.args==('https://data.sec.gov/submissions/CIK0001045810.json',)


def test_macro_official_rss_filter_and_same_time_group():
    def rss(titles):
        items=''.join(f'<item><title>{title}</title><pubDate>Mon, 03 Feb 2025 {iso}:00 GMT</pubDate></item>'
                      for title,iso in titles)
        return f'<rss><channel>{items}</channel></rss>'.encode()

    fed=rss([('Minutes of the Federal Open Market Committee','19:00'),('Federal Reserve issues FOMC statement','19:00'),
             ('Federal Reserve announces revised tentative schedule','18:00')])
    bea=rss([('Personal Income and Outlays, January','13:30'),('GDP, Advance Estimate','13:30'),
             ('Gross Domestic Product by County','14:00'),('Personal Income and Outlays by State','16:00')])
    fetch=Mock(side_effect=lambda url,**kw:(200,{},fed if url==pit._FED else bea))
    rows=pit.fetch_fed_and_bea_events(et('2025-02-03T07:00'),et('2025-02-03T19:00'),fetcher=fetch)
    assert [(r.source,r.underlying,r.published_at) for r in rows]==[
        ('bea','SP500',et('2025-02-03T08:30')),('fed','SP500',et('2025-02-03T14:00'))]


@pytest.mark.parametrize('published,available',[
    ('2025-02-03T08:30','2025-02-03T09:35'),
    ('2025-02-03T10:00','2025-02-03T10:05'),
    ('2025-02-03T10:00:01','2025-02-03T10:10'),
    ('2025-02-03T15:36','2025-02-04T09:35'),
    ('2025-02-03T16:05','2025-02-04T09:35'),
    ('2025-02-01T11:00','2025-02-03T09:35'),
    ('2025-07-03T12:42','2025-07-07T09:35'),
    ('2025-07-07T08:30','2025-07-07T09:35'),
])
def test_first_tradable_at_does_not_cross_close_or_enter_before_data(published,available):
    assert pit.first_tradable_available_at(et(published))==et(available)


def candles_fixture():
    def c(t,px=100):
        return dict(datetime=int(t.timestamp()*1000),open=px,high=px+1,low=px-1,close=px,volume=100)
    t=et('2025-02-03T10:00')
    return [c(t),c(t,102),c(t+timedelta(minutes=1)),c(t+timedelta(minutes=5),-1),c(t+timedelta(minutes=10))]


def test_schwab_export_deduplicates_and_never_reads_account():
    t=et('2025-02-03T10:00')
    intraday=Mock(status_code=200); intraday.json.return_value={'candles':candles_fixture()}
    d=datetime(2025,1,31,tzinfo=timezone.utc)
    candle=dict(datetime=int(d.timestamp()*1000),open=100,high=110,low=90,close=100,volume=200)
    daily=Mock(status_code=200); daily.json.return_value={'candles':[candle,candle]}
    client=Mock(spec=['get_price_history_every_five_minutes','get_price_history_every_day'])
    client.get_price_history_every_five_minutes.return_value=intraday
    client.get_price_history_every_day.return_value=daily
    result=pit.fetch_schwab_bars(client,['SPY','SPY'],t-timedelta(days=10),t+timedelta(minutes=12),limiter=Mock())
    assert len(result['SPY','intraday'])==1 and result['SPY','intraday'][0].close==100
    assert result['SPY','daily'][0].end==et('2025-01-31T16:00')
    assert [call[0] for call in client.method_calls]==['get_price_history_every_five_minutes','get_price_history_every_day']


def replay_fixture():
    t=et('2025-02-03T10:00')
    source=pit.OfficialCatalyst('fed-test','fed','SP500',t,pit._FED)
    frames={}
    for sym in ('SPY','SSO','UPRO','SDS'):
        frames[sym,'daily']=[Bar(t-timedelta(days=d,hours=1),t-timedelta(days=d)+timedelta(hours=5),100,102,98,100,1000)
                             for d in range(1,21)]
        frames[sym,'intraday']=[]
        for i in range(-2,70):
            px=100+(.3 if i>=0 and sym=='SPY' else 0.)
            a=t+timedelta(minutes=5*i)
            frames[sym,'intraday'].append(Bar(a,a+timedelta(minutes=5),px,px+.12,px-.12,px,1000))
    return t, source, frames


def test_future_bar_changes_cannot_alter_event_direction_or_ticker():
    t,source,bars=replay_fixture()
    end=t+timedelta(hours=6)
    events,_=pit.build_causal_replay_events([source],bars,end,forbidden=('SSO',))
    assert len(events)==1 and (events[0].direction,events[0].ticker)==('LONG','UPRO')
    available=events[0].available_at
    # Even the first not-yet-complete candle is unknown at the decision time.
    changed={k:[replace(b,open=500,high=540,low=480,close=503) if b.end>available else b
                for b in series] for k,series in bars.items()}
    assert pit.build_causal_replay_events([source],changed,end,forbidden=('SSO',))[0]==events


def test_private_pit_export_round_trips_and_runs_parameter_sweep(tmp_path):
    t,source,bars=replay_fixture()
    start,end=t-timedelta(days=1),t+timedelta(hours=6)
    events,skips=pit.build_causal_replay_events([source],bars,end)
    m=pit.write_pit_export(tmp_path,[source],events,bars,skips,start,end,.15)
    e,b=load_jsonl(tmp_path/'events.jsonl'),load_jsonl(tmp_path/'bars.jsonl',bars=True)
    assert e==events and m['official_events_by_source']=={'fed':1}
    assert not m['skipped'] and m['bar_coverage']['SSO:daily']['count']==20
    assert (tmp_path/'bars.jsonl').stat().st_mode & 0o777 == 0o600
    cfg=AiEventConfig()
    one_day=replace(cfg,decision=replace(cfg.decision,max_hold_trading_days=1))
    assert run_historical_backtest(e,b,one_day).results[0]['trades']==1
    report=pit.run_parameter_sweep(e,b,cfg)
    assert [row['latency_minutes'] for row in report['baseline']['results']]==[1,5,15,60]
    assert report['hold_days']['3']==report['baseline']['results']
    assert report['hold_days']['1'][0]['trades']==1
    assert set(report['stop_type'])=={'STOP','STOP_LIMIT'}
    assert report['cohorts']['non_rth_release']['results'][0]['events']==0


def test_cli_offline_export_does_not_create_ai_database(tmp_path,capsys):
    from dual_etf_live.ai_event.cli import main
    assert main(['--export-pit','--offline','--state-dir',str(tmp_path)])==1
    assert capsys.readouterr().err.strip()=='BROKER_CLIENT_REQUIRED'
    assert not list(tmp_path.iterdir())


def test_indexed_replay_keeps_preoptimization_results():
    from hashlib import sha256
    from dual_etf_live.ai_event.backtest import demo_fixture

    def signature(data):
        return sha256(json.dumps(data,sort_keys=True,separators=(',',':')).encode()).hexdigest()

    cfg=AiEventConfig()
    demo=run_historical_backtest(*demo_fixture(),cfg).to_dict()
    assert signature(demo)=='c28600f50c07b2b76fad2ab60f6f3ac4370aac0f685353dd74bec33d3ed6b45d'
    assert demo['results'][-1]['priced_in']>0 and demo['ablation'][-1]['priced_in']==0

    t,source,bars=replay_fixture()
    events,_=pit.build_causal_replay_events([source],bars,t+timedelta(hours=6))
    sweep=pit.run_parameter_sweep(events,bars,cfg)
    # Same results as the original evaluator; cohorts omit unused ablations.
    assert signature(sweep)=='259f0c1e1dd7b5cf7268d7b429978109c33a9a9ade3efcd0e63290b7d08e40c2'
    etf=(events[0].ticker,'intraday')
    bad={**bars,etf:[*bars[etf],bars[etf][0]]}
    with pytest.raises(ValueError,match='OVERLAPPING_BARS'):
        run_historical_backtest(events,bad,cfg)
    # First full regular-session entry bar is missing from ETF data.
    available=events[0].available_at
    partial={**bars,etf:[b for b in bars[etf] if not available<b.start<=available+timedelta(minutes=7)]}
    assert run_historical_backtest(events,partial,cfg).results[0]['unfilled']==1


def test_offline_cli_sweep_reuses_export_and_persists_baseline(tmp_path,capsys):
    from dual_etf_live.ai_event.cli import main
    from dual_etf_live.ai_event.storage import AiEventStore

    t,source,bars=replay_fixture()
    end=t+timedelta(hours=6)
    events,skips=pit.build_causal_replay_events([source],bars,end)
    pit.write_pit_export(tmp_path,[source],events,bars,skips,t-timedelta(days=1),end,.15)
    code=main(['--backtest','--events',str(tmp_path/'events.jsonl'),'--bars',str(tmp_path/'bars.jsonl'),
               '--run-sweep','--offline','--state-dir',str(tmp_path)])
    assert code==0
    baseline=json.loads(capsys.readouterr().out)
    report=json.loads((tmp_path/'report.json').read_text())
    assert report['manifest']['replay_events']==1
    assert report['baseline']['results']==baseline['results']
    assert AiEventStore(tmp_path/'ai_event.db',create=False).dashboard()['latest_backtest']==baseline
