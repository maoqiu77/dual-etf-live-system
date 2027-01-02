"""Serve synthetic read-only panel responses on loopback for ai_event_panel_probe.js.

The probe intercepts its four intended POSTs and mocks responses in Chromium.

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


def radar_cases(rich, broken, stress, at):
    tech=dict(symbol='AAPL',data_source='Alpaca SIP',bar_timeframe='4H',bar_close_at=at,last_price=254.18,
              day_change_pct=1.42,ema_fast=250.12,ema_mid=245.67,ema_slow=240.32,atr14=3.2,
              atr14_pct=1.26,rsi14=58.71,trend='BULL_ALIGNED',setup='PULLBACK_WATCH',setup_label='观察回踩',stale=False)
    row=dict(symbol='AAPL',direction='LONG',entry_status='WAIT_PULLBACK',rationale='关注贴近长均线时的承接。',
             risks=['波动抬升'],source_url='https://www.bls.gov/news.release/cpi.nr0.htm',verified_citation=True)
    sec=dict(symbol='AAPL',direction='LONG',entry_status='WAIT_PULLBACK',event_title='苹果更新公司业务展望',
             event_time=at,event_kind='corporate',source_org='Apple',source_url='https://www.apple.com/newsroom/',
             verified_citation=True,disclosure_summary='服务收入保持增长。',impact_direction='LONG',
             impact_analysis='观察服务收入趋势能否支持估值。',key_checkpoints=['已收盘柱复核','行业相对表现'],
             risks=['供应节奏变化'],confidence=.78,macro_checked_at=at,stock_checked_at=at,mapped_etf='AAPU')
    cpi=dict(id='cpi',risk_level='high',kind='macro',title='美国 CPI 通胀数据高于预期',event_time=at,
             source_org='美国劳工统计局 BLS',source_url=row['source_url'],verified_citation=True,
             summary='短端利率与成长股估值可能承受波动。',market_expectation='0.2%',actual_value='0.4%',
             previous_value='0.1%',daily_view='观察日线是否跌破区间',intraday_view='等待波动回落',mapped_stocks=[row])
    pmi=dict(id='pmi',risk_level='medium',kind='macro',title='美国制造业 PMI',event_time=at,
             source_org='ISM',source_url='https://www.ismworld.org/',verified_citation=True,
             summary='扩张边界附近，注意分项。',actual_value=50.1,market_expectation=49.9,previous_value=49.7,
             mapped_stocks=[dict(row,symbol='NVDA',direction='SHORT',entry_status='WAIT_REBOUND')])
    nfp=dict(title='美国非农就业人数',event_time='2027-01-08T08:30:00-05:00',source_org=cpi['source_org'],
             source_url='https://www.bls.gov/schedule/news_release/empsit.htm',verified_citation=True,
             actual_value='UNVERIFIED_VALUE',market_expectation='18 万',previous_value='20 万',upcoming=True)
    calendar=[nfp,{**cpi,'upcoming':False,'linked_macro_id':'cpi'},{**pmi,'upcoming':False,'linked_macro_id':'pmi'}]
    ai=dict(at=at,status='COMPLETED',model='fixture-search-model',latency_ms=3400,scan_summary='宏观与公司披露已汇总，等待下一次核查。',
            hour_used=2,day_used=9,calls_per_hour=12,calls_per_day=80)
    tech_scan=dict(scanned_at=at,symbols=[tech,dict(tech,symbol='NVDA',last_price=165.5,day_change_pct=-2.1,
                   trend='BEAR_ALIGNED',setup='REBOUND_WATCH',setup_label='观察反抽',stale=True),
                   dict(tech,symbol='TSLA',last_price=390.01,day_change_pct=0.,trend='NEUTRAL',setup='NO_SETUP',setup_label=''),
                   dict(tech,symbol='MSFT',last_price=None,trend='UNAVAILABLE',setup='UNAVAILABLE',setup_label='',
                        bar_close_at=None,error='暂无已收盘 4H 数据')],
                   trend_changes=dict(added_bull=['AAPL'],added_bear=['NVDA'],exited_bull=['TSLA'],exited_bear=[]))
    alert=dict(active=True,level='high',headline='通胀意外触发市场风险提示',detail='实际值高于市场预期，关注利率波动。',
               affected_action='先观察波动回落',event_time=at,source_org=cpi['source_org'],source_url=row['source_url'],
               verified_citation=True)
    radar=dict(enabled=True,mode_label='AI 语义雷达',session='intraday',session_label='美东盘中',current_interval_minutes=15,
               next_scan_at='2026-12-31T09:45:00-05:00',watchlist_symbols=['AAPL','NVDA','TSLA','MSFT'],
               last_tech_scan=tech_scan,last_ai_scan=ai,major_risk_alert=alert,hold_off_symbols=['TSLA'],macro_events=[cpi,pmi],
               stock_states=dict(AAPL=sec,NVDA=dict(symbol='NVDA',entry_status='WAIT_REBOUND'),MSFT=dict(symbol='MSFT',entry_status='WAIT_FIRST_BAR')),
               economic_calendar=calendar,recent_runs=[dict(ai,session_label='美东盘中'),dict(at=at,status='RATE_LIMITED')])
    settings=dict(watchlist_symbols=radar['watchlist_symbols'],premarket_early_interval_minutes=30,
                  premarket_peak_interval_minutes=15,intraday_interval_minutes=15,afterhours_interval_minutes=30,
                  overnight_interval_minutes=60,tech_interval_active_minutes=10,notify_major_risk=True,
                  notify_trend_changes=False,has_overrides=True)
    rich.update(radar=dict(radar, last_ai_scan=dict(ai, freshness='CURRENT', last_success_at=at)),
                settings=dict(rich['settings'],**settings),live_enabled=True)
    xss='<img src=x onerror=window.radarXSS=1>'
    broken['radar']=dict(radar,major_risk_alert=dict(alert,headline=xss,event_time='broken',source_url='https://example.org',freshness='RECHECK_REQUIRED'),
                         last_ai_scan=dict(ai,status='FAILED',model=[],error=xss,freshness='CARRIED_FORWARD',
                           last_success_at='2026-12-31T08:50:00-05:00'),last_tech_scan=dict(symbols=[None,False,
                           dict(tech,last_price={},day_change_pct=[],bar_timeframe={},bar_close_at='broken',error=xss)]),
                         stock_states=dict(AAPL=dict(sec,event_title=xss,source_url='javascript:alert(1)',confidence={},
                           event_time={},impact_analysis=xss,risks=[None,1,xss],key_checkpoints={'bad':1})),
                         macro_events=[None,'bad',{},dict(cpi,title=xss,source_url='http://127.0.0.1',
                           mapped_stocks=[False,{},dict(row,source_url='https://bad.internal/')])],
                         economic_calendar=[None,{},dict(nfp,title=xss,source_url='https://unverified.example.com',
                           verified_citation=False),dict(pmi,source_url='https://missing-citation.example.com',
                           verified_citation=None,actual_value=[],market_expectation={})])
    longtext='ABCDEFGHIJKLMNOPQRSTUVWX'*35
    stress['radar']=dict(radar,freshness='STALE',last_success_at='2026-12-30T15:00:00-05:00',
                         last_ai_scan=dict(ai,model=longtext),major_risk_alert=dict(alert,detail=longtext,freshness='STALE'),
                         macro_events=[dict(cpi,summary=longtext,title=longtext,daily_view=longtext,
                           mapped_stocks=[dict(row,symbol=f'SYN{i:02}',rationale=longtext) for i in range(32)])],
                         watchlist_symbols=[f'SYN{i:02}' for i in range(40)],
                         stock_states={f'SYN{i:02}':dict(sec,symbol=f'SYN{i:02}',event_title=longtext,impact_analysis=longtext) for i in range(40)},
                         economic_calendar=[dict(nfp,title=longtext,market_expectation=longtext),calendar[1]])
    stress['settings']=dict(stress['settings'],**dict(settings,watchlist_symbols=stress['radar']['watchlist_symbols']))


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
    radar_cases(rich, broken, stress, at)
    legacy.pop('radar',None)
    unknown=dict(rich,radar=dict(rich['radar'],last_ai_scan=dict(at=at,status='FAILED',freshness={},last_success_at='invalid')))
    return dict(rich=rich,broken=broken,legacy=legacy,empty=dict(base,radar={}),stress=stress,unknown=unknown)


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
