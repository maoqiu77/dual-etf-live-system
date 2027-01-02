"""Serve only synthetic GET responses on loopback for ai_event_panel_probe.js.

Run from the repository root with python -B -m tests.ai_event_panel_fixture.
No real Access token, production database or application server is used.
"""
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import pytest

from dual_etf_live.ai_event.calendar_watcher import schedule_preview
from dual_etf_live.ai_event.scoreboard import build_scoreboard_summary
from dual_etf_live.calendar_utils import TZ_ET
from dual_etf_live.ops_panel import _load_research_baseline
from tests.test_ai_event_adversarial import baseline_fixture
from tests.test_ai_event_scoreboard_and_alpaca_pit import review_data
from tests.test_ops_panel import panel, rsa


def cases(base,baseline):
    at='2026-12-31T09:35:00-05:00'
    first=dict(title='苹果业务展望更新',source_url='https://www.apple.com/newsroom/',source_org='Apple',
               kind='earnings',summary='等待开盘区间确认。',event_time=at,symbols=['AAPL'],verified_citation=True,
               impact_level='high',actual_value='0.2%',previous_value='0.1%',daily_view='观察强度能否持续',
               intraday_view='观察开盘区间下沿是否守住',market_expectation='0.3%')
    second=dict(first,title='GDP 经济增长',source_url='https://www.bea.gov/news/schedule',kind='macro',
                event_time='2026-12-31T10:00:00-05:00',symbols=['SP500','NASDAQ100'],summary='等待增长数据。',
                actual_value='2.4%',impact_level='medium',source_org='BEA')
    third=dict(second,title='PCE 个人消费价格',actual_value='0.4%',summary='通胀预期待核验。')
    unknown=dict(first,title='时刻待定',source_url='javascript:alert(1)',event_time='',summary='待核验',
                 actual_value='UNVERIFIED_VALUE',verified_citation=False)
    assets=[dict(x,underlying=x['symbols'][0],direction=side,confidence=.82,hold_days=2,risks=['留意波动回升'],
                 rationale='仅作模拟跟踪。',pricing_hypothesis='观察跳空是否延续。',event_title=x['title'],in_catalog=True)
            for x,side in [(first,'SHORT'),(second,'LONG')]]
    plans=[dict(action='WATCH',reason='RR_BELOW_MINIMUM',ticker='AAPD',rr=1.4588,leverage=-1,rr_minimum=1.5,
                rr_buffer_pct=.5,rr_spread_bps=10,created_at=at,event_id='a')]
    rich=dict(base,briefing=dict(kind='premarket',status='COMPLETED',at=at,hour_used=0,day_used=1),
              recent_catalysts=[first,second,third,unknown],watchlist=assets,scoreboard=build_scoreboard_summary([review_data()]),
              research_baseline=baseline,plans=plans,
              events=[dict(id='a',headline=first['title'],kind='earnings',first_seen=at,subjects=['AAPL'],
                           state='ANALYZED',score=85,evidence=[{'source':'alpaca'}])],
              sources=[dict(source='bls',last_error='ACCESS_BLOCKED_HTTP_403'),
                       dict(source='fda-drugs',last_error='ACCESS_BLOCKED_HTTP_302'),
                       dict(source='alpaca',last_ok=at,realtime_seen=55,seen=70)],
              filter_funnel=dict(raw_received=160,clusters=120,
                                 by_state=dict(ANALYZED=7,AWAITING_EVIDENCE=3,LOW_SCORE=80,EXPIRED=30)),
              latest_backtest=dict(dataset='SYNTHETIC_DEMO_FIXTURE',results=[dict(latency_minutes=15,trades=5,
                  priced_in=3,unfilled=1,unresolved=0,level_vetoes=dict(RR_BELOW_MINIMUM=2),net_pnl_usd=1.2)]))
    from dual_etf_live.ai_event.shadow_sim import SHADOW_ARMS
    cohort=dict(candidates=3,passed=2,filled=1,pass_pct=66.67,fill_pct=33.33,pnl_usd=-.4,win_rate_pct=0)
    metrics=dict(net_pnl_usd=.7,closed=2,missing=1,unresolved=0,stop_pending=1,max_drawdown_pct=-.27,
                 series=[dict(date='2026-12-30',cumulative_pnl_usd=-.5),dict(date='2026-12-31',cumulative_pnl_usd=.7)])
    arm=dict(portfolio=metrics,single=metrics,attribution=dict(common_trades=1,added_trades=1,displaced_trades=0,
         paired_delta_usd=.3,added_pnl_usd=.4,dropped_pnl_usd=0))
    window=dict(raw_received=42,fresh=20,typed_and_mapped=7,unique_rule_clusters=3,score_bands={'45–54':6,'55–69':2},
        paper_closed=1,observed_sessions=2,zero_entry_observed_sessions=1,entries_per_observed_session=.5,
        by_side={'LONG':cohort,'SHORT':cohort},by_session={'rth':cohort,'outside':cohort},
        rejections=[dict(reason='RR_BELOW_MINIMUM',count=2,settled_t3=1,mean_t3=1.2)])
    rich['research_analytics']=dict(is_shadow_isolated=True,windows={'today':window,'7d':dict(window,raw_received=73),
        '30d':window,'60d':window},shadow_arms={k:arm for k in SHADOW_ARMS},
        reliability=dict(rating='INSUFFICIENT',shadow_signals=6,missing_pct=3.5,unresolved=1,stop_pending=1),
        source_quality=[dict(source='alpaca',raw_received=8,fresh_pct=90.,duplicate_proxy_pct=5.,directional_events=2)],
        rejected_followup=[dict(at=at,underlying='AAPL',direction='SHORT',reason='RR_BELOW_MINIMUM',t1=1.3,t3=-.2,
            arms={SHADOW_ARMS[3]:dict(status='CLOSED',pnl_usd=-.3,mfe_pct=.8,mae_pct=-1.5)})])
    broken=dict(rich,live_enabled='false',schedule_unavailable=True,settings={},
                official_schedule=[None,{},dict(title='FAKE_SCHEDULE',event_time='2027-01-10T10:00:00-05:00',
                                                source_org='FED',source_url='https://example.org')],
                recent_catalysts=[None,False,'c',{},dict(first,title='<img src=x onerror=alert(1)>',
                    source_url='http://127.0.0.1',market_expectation=['x'],impact_level={},event_time='broken',
                    actual_value='UNVERIFIED_VALUE')],
                watchlist=[None,42,dict(assets[0],event_time='broken',source_url='https://bad.internal/')],
                events=[None,True,{'state':'ANALYZED','evidence':None,'subjects':{}}],
                sources=[None,{'last_error':42}],analyses=[None,{},False,dict(verification=None,analysis=None,latency=None)],
                latest_backtest={'results':'broken'},scoreboard=dict(cohorts=[{}],by_timing=[{}],reviews=[
                    dict(postmortem=dict(variants={'BAD':dict(status='CLOSED',triggered=True)}))]),
                research_baseline=dict(strict_pit=False,start_utc='broken',trading_days=1))
    broken['research_analytics']=dict(is_shadow_isolated=True,windows={'today':dict(rejections=[None,{'reason':'<img>'}])},
        shadow_arms={'A_BASELINE': {'portfolio':{'series':[{'date':{},'cumulative_pnl_usd':[]}]}}},source_quality=[{'source':'<img>'}])
    legacy=dict(rich,research_analytics=None,scoreboard=dict(summary={},by_timing=None,reviews=[None,{}]),
                research_baseline={**baseline,'candidate_comparison':None,'splits':None},
                latest_backtest={'results':[None,{'latency_minutes':15}],'ablation':None},
                watchlist=[],recent_catalysts=[],official_schedule=[])
    longtext='ABCDEFGHIJKLMN'*18
    stress=dict(rich,recent_catalysts=[dict(first,title=longtext,summary=longtext,actual_value=longtext,
                previous_value=longtext,daily_view=longtext,symbols=['LONGSYMBOL1234567890','SPY'],
                source_url='https://'+('verylongsubdomain.'*6)+'example.com/news/article')],
                watchlist=[dict(assets[0],rationale=longtext,pricing_hypothesis=longtext,risks=[longtext])])
    stress['research_analytics']=dict(rich['research_analytics'],source_quality=[dict(source='X'*2000)],
        rejected_followup=[dict(underlying='X'*2000,arms={SHADOW_ARMS[3]:dict(status='X'*2000)})])
    return dict(rich=rich,broken=broken,legacy=legacy,empty=base,stress=stress)


def fixture():
    root=Path(__file__).resolve().parents[1]
    with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patch:
        tmp=Path(directory)
        for name in ('ai_event_schedule.json','ai_event_config.yaml'):
            shutil.copyfile(root/name,tmp/name)
        f=panel.__wrapped__(tmp,patch,rsa.__wrapped__())
        base=f.c.get('/api/ai-event/dashboard',headers=f.h).json
        overview=f.c.get('/api/overview',headers=f.h).json
        assert base['mode']=='paper' and not base['live_enabled'] and 'error' not in overview
        now=datetime(2027,1,1,6,tzinfo=TZ_ET)
        base.update(as_of=now.isoformat(),official_schedule=schedule_preview(tmp/'ai_event_schedule.json',now),
                    blocked_calendars=['BLS'])
        folder=tmp/'.schwab/state/pit_replay_v2'
        folder.mkdir(parents=True,exist_ok=True)
        report=baseline_fixture()
        common=dict(BASE_5_25=[dict(latency_minutes=15,net_pnl_usd=1.2,trades=5)],
                    CAND_3_15=[dict(latency_minutes=15,net_pnl_usd=-.88,trades=4)])
        report['candidate_comparison']=dict(E1_combined_causal_proxy=common,
                                            walk_forward=dict(first_half=common,second_half=None))
        (folder/'alpaca_pit_report.json').write_text(json.dumps(report))
        return f.home.data,f.home.headers['Content-Security-Policy'],overview,cases(base,_load_research_baseline(folder.parent))


def main():
    html,csp,overview,variants=fixture()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path=urlsplit(self.path)
            cookie=SimpleCookie(self.headers.get('Cookie',''))
            key=cookie['fixture'].value if 'fixture' in cookie else 'rich'
            if path.path=='/':
                key=parse_qs(path.query).get('case',['rich'])[0]
                if key not in variants:
                    return self.send_error(404)
                content=html
            elif path.path=='/api/overview':
                content=json.dumps(overview).encode()
            elif path.path=='/api/ai-event/dashboard' and key in variants:
                content=json.dumps(variants[key],allow_nan=False).encode()
            elif path.path=='/favicon.ico':
                self.send_response(204)
                return self.end_headers()
            else:
                return self.send_error(404)
            self.send_response(200)
            if path.path=='/':
                self.send_header('Set-Cookie',f'fixture={key}; SameSite=Strict; HttpOnly; Path=/')
                self.send_header('Content-Security-Policy',csp)
            self.send_header('Content-Type','text/html;charset=utf-8' if path.path=='/' else 'application/json')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self,*args):
            pass

    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as server:
        print(f'http://127.0.0.1:{server.server_port}/?case=rich#ai-event',flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__=='__main__':
    main()
