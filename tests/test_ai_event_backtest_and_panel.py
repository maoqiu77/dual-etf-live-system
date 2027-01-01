from unittest.mock import Mock

from dual_etf_live.ai_event.backtest import demo_fixture,run_historical_backtest
from .test_ai_event_monitor import CFG
from .test_ops_panel import panel,rsa


def test_demo_replay_claims_and_latency():
    result=run_historical_backtest(*demo_fixture(),CFG,dataset='SYNTHETIC_DEMO_FIXTURE')
    assert result.dataset=='SYNTHETIC_DEMO_FIXTURE'
    assert [r['latency_minutes'] for r in result.results]==[1,5,15,60]
    assert result.results[0]['trades']>0 and result.results[-1]['priced_in']>0
    assert result.ablation[-1]['priced_in']==0
    assert len(result.to_dict()['results'])==4


def test_dashboard_access_and_switch_isolation(panel,monkeypatch):
    from dual_etf_live import ops_panel as ops
    prefix='/api/ai-event/'
    assert panel.c.get(prefix+'dashboard').status_code==401
    dashboard=panel.c.get(prefix+'dashboard',headers=panel.h)
    assert dashboard.status_code==200 and dashboard.json['mode']=='paper' and not dashboard.json['live_enabled']
    assert not panel.cfg.state_dir.exists()
    assert 'id="tab-ai-event"' in panel.home.text
    assert panel.c.post(prefix+'live-switch',headers=panel.h,json={'enabled':True,'confirm':True}).status_code==403
    assert panel.post('ai-event/live-switch',enabled=True,confirm=True).status_code==409
    original=panel.env.read_text()
    assert panel.post('ai-event/live-switch',enabled=False,confirm=True).json['enabled'] is False
    assert panel.env.read_text()==original+'AI_EVENT_LIVE_TRADING_ENABLED=false\n'
    audit=Mock(return_value=dict(ok=True,output='OK'))
    monkeypatch.setattr(ops,'run_command',audit)
    for name,flag in (('scan-once','--once'),('run-backtest','--backtest')):
        assert panel.post('ai-event/'+name,mode='live').json['ok']
        args=audit.call_args.args[0]
        assert args[-4:]==['--mode','paper',flag,'--no-notify'] and '--confirm-live' not in args


def test_ai_panel_prioritizes_trade_and_monitoring_over_tools(panel):
    import re

    page=panel.home.text
    ai=page[page.index('id="view-ai-event"'):page.index('id="view-ops"')]
    ids=('ai-stats','ai-positions','ai-plan-filters','ai-plans','ai-analysis','ai-sources',
         'ai-event-filters','ai-events','ai-settings-drawer','ai-reviews','ai-tools-drawer','ai-danger-switch-drawer')
    indexes=[ai.index(f'id="{name}"') for name in ids]
    assert indexes==sorted(indexes)
    assert 'class="ai-desk-grid"' in ai and 'class="ai-cal-col"' in ai
    assert ai.index('id="ai-watchlist"') < ai.index('id="ai-catalysts"') < ai.index('id="ai-analysis"')
    for name in ('ai-plans-drawer','ai-transitions-drawer','ai-analysis-drawer','ai-monitor-drawer',
                 'ai-score-detail-drawer','ai-settings-drawer','ai-tools-drawer','ai-danger-switch-drawer'):
        drawer=re.search(fr'<details[^>]+\bid="{name}"[^>]*>',ai).group()
        assert not re.search(r'\sopen(?:\s|=|>)',drawer)
    for name in ('ai-plan-filters','ai-event-filters'):
        assert re.search(fr'id="{name}" role="group" aria-label="[^"]+"',ai)
    assert 'id="ai-settings-brief"' in ai and 'id="ai-tools-status"' in ai


def test_save_ai_settings_access_bounds_and_persistence(panel):
    import re
    from dual_etf_live.ai_event.config import load_ai_event_config,settings_override_path
    endpoint='/api/ai-event/settings'
    initial=panel.env.read_text()
    base=panel.cfg.config.resolve().with_name('ai_event_config.yaml')
    original=b'# committed defaults\ndecision:\n  underlying_take_profit_pct: 7.5\n'
    base.write_bytes(original)
    assert panel.c.post(endpoint,json={}).status_code==401
    assert panel.c.post(endpoint,headers=panel.h,json={}).status_code==403
    csrf=re.search(r'name="csrf-token" content="([^"]+)"',panel.home.text)[1]
    headers={**panel.h,'X-CSRF-Token':csrf,'Origin':panel.cfg.public_url}
    payload={'underlying_take_profit_pct':6.,'underlying_stop_loss_pct':3.,'entry_timing_mode':'breakout_confirm',
             'default_shares':2,'stop_order_type':'STOP','trading_day_only':True,
             'max_hold_trading_days':2,'budget_usd':260.,'max_daily_loss_usd':23.,'max_open_positions':1,
             'max_daily_trades':2,'max_daily_underlyings':1,'cooldown_minutes_per_ticker':60,'preopen_minutes':55,
             'stop_limit_buffer_pct':.7,'priced_in_veto_threshold':.71,'min_rr_ratio':1.7,
             'min_confidence':.73,'max_spread_bps':23.}
    assert panel.c.post(endpoint,headers={**headers,'Origin':'https://other.example'},json=payload).status_code==403
    assert panel.c.post(endpoint,headers=headers,json={**payload,'underlying_stop_loss_pct':10.}).status_code==400
    assert panel.c.post(endpoint,headers=headers,json={**payload,'stop_order_type':'MARKET'}).status_code==400
    assert panel.c.post(endpoint,headers=headers,json={**payload,'mode':'live'}).status_code==400
    assert panel.c.post(endpoint,headers=headers,json={**payload,'budget_usd':20.}).status_code==400
    assert panel.c.post(endpoint,headers=headers,json={**payload,'min_paper_days_before_live':1}).status_code==400
    override=settings_override_path(panel.cfg.state_dir)
    assert not override.exists()
    reply=panel.c.post(endpoint,headers=headers,json=payload)
    assert reply.status_code==200
    assert all(reply.json['settings'][key]==value for key,value in payload.items())
    assert reply.json['settings']['has_overrides']
    cfg=load_ai_event_config(base,state_dir=panel.cfg.state_dir)
    assert cfg.mode=='paper' and cfg.decision.underlying_take_profit_pct==6.
    assert base.read_bytes()==original and override.stat().st_mode & 0o777==0o600
    assert panel.c.get('/api/ai-event/dashboard',headers=panel.h).json['settings']['stop_order_type']=='STOP'
    # A failed edit cannot mutate existing overrides; valid incremental edits preserve the rest.
    old_override=override.read_bytes()
    assert panel.c.post(endpoint,headers=headers,json={'max_daily_loss_usd':300}).status_code==400
    assert override.read_bytes()==old_override
    assert panel.c.post(endpoint,headers=headers,json={'preopen_minutes':61}).json['settings']['budget_usd']==260.
    assert panel.c.post(endpoint+'/reset',json={}).status_code==401
    assert panel.c.post(endpoint+'/reset',headers=panel.h,json={}).status_code==403
    assert panel.c.post(endpoint+'/reset',headers={**headers,'Origin':'https://other.example'},json={}).status_code==403
    reset=panel.c.post(endpoint+'/reset',headers=headers,json={})
    assert reset.status_code==200 and reset.json['settings']['underlying_take_profit_pct']==7.5
    assert not reset.json['settings']['has_overrides'] and not override.exists()
    assert base.read_bytes()==original and panel.env.read_text()==initial


def test_research_panel(panel,monkeypatch):
    import re
    from dual_etf_live import ops_panel as ops
    path='/api/ai-event/premarket-scan'
    d=panel.c.get('/api/ai-event/dashboard',headers=panel.h).json
    assert {'briefing','briefing_config','watchlist','watchlist_transitions','recent_catalysts','upcoming_catalysts'}<=d.keys()
    assert panel.c.post(path,json={}).status_code==401
    assert panel.c.post(path,json={},headers=panel.h).status_code==403
    assert panel.post('ai-event/premarket-scan').status_code==403
    csrf=re.search(r'name="csrf-token" content="([^"]+)"',panel.home.text)[1]
    headers={**panel.h,'Origin':panel.cfg.public_url,'X-CSRF-Token':csrf}
    run=Mock(return_value={'ok':True})
    monkeypatch.setattr(ops,'run_command',run)
    assert panel.c.post(path,json={'mode':'live'},headers=headers).status_code==400
    assert panel.c.post(path,json={},headers=headers).json['ok']
    assert run.call_args.args[0][-5:]==['--mode','paper','--premarket-scan','--force','--no-notify']


def test_score_panel(panel,monkeypatch):
    import re
    from dual_etf_live import ops_panel as ops
    path='/api/ai-event/score-signals'
    assert not panel.c.get('/api/ai-event/dashboard',headers=panel.h).json['scoreboard']['outcomes']
    assert panel.c.post(path,json={}).status_code==401
    assert panel.c.post(path,json={},headers=panel.h).status_code==403
    assert panel.post('ai-event/score-signals').status_code==403
    csrf=re.search(r'name="csrf-token" content="([^"]+)"',panel.home.text)[1]
    headers={**panel.h,'Origin':panel.cfg.public_url,'X-CSRF-Token':csrf}
    run=Mock(return_value={'ok':True});monkeypatch.setattr(ops,'run_command',run)
    assert panel.c.post(path,json={},headers=headers).json['ok']
    assert run.call_args.args[0][-4:]==['--mode','paper','--score-signals','--no-notify']


def test_ai_reference_tickers(panel):
    from dual_etf_live.ai_event.etf_universe import CATALOG
    page = panel.home.text
    assert 'const aiSymbolMap=' in page
    for name, specs in CATALOG.items():
        if name != specs[0].reference:
            assert f"{name}:'{specs[0].reference}'" in page
    assert 'pair(aiSymNode(x.underlying),x.in_catalog' in page
    assert 'timeNode(x.at),aiSymNode(x.underlying),move' in page


def test_postmortem_panel(panel):
    board=panel.c.get('/api/ai-event/dashboard',headers=panel.h).json['scoreboard']
    assert len(board['by_regime'])==len(board['by_timing'])==4 and board['reviews']==[]
    for name in ('ai-regime-summary','ai-timing-summary','ai-postmortem-cards'):
        assert f'id="{name}"' in panel.home.text
