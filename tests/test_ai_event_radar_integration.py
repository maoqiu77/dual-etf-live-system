"""Offline cross-layer tests for the stock-first radar path."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re
import threading
from unittest.mock import Mock

import pytest

from dual_etf_live import ops_panel as ops
from dual_etf_live.ai_event import cli, monitor, radar_engine
from dual_etf_live.ai_event.config import (
    AiEventConfig, AiEventSecrets, RadarConfig, WebSearchConfig, load_ai_event_config,
    save_ai_event_settings,
)
from dual_etf_live.ai_event.models import utcstamp
from dual_etf_live.ai_event.storage import AiEventStore
from .test_ops_panel import panel, rsa


NOW = datetime(2026, 11, 30, 15, 3, tzinfo=timezone.utc)
BASE = 'https://research.example/v1'
KEY = 'private-model-key'
URL = 'https://www.bls.gov/schedule/2027/home.htm'
ENV = AiEventSecrets(ai_event_llm_base_url=BASE, ai_event_llm_api_key=KEY)
CFG = AiEventConfig(radar=RadarConfig(enabled=True, watchlist_symbols=('AAPL', 'NVDA')),
                    web_search=WebSearchConfig(enabled=True))


def _worker(tmp_path, cfg=CFG, **kwargs):
    store = AiEventStore(tmp_path / 'radar.db')
    return monitor.RadarMonitor(store, cfg, ENV, env=tmp_path/'local.env', **kwargs)


def _quiet():
    return radar_engine.RadarSearchResult(ok=True, status='COMPLETED', search_evidence=True,
                                           payload={'scan_summary': 'No material change.'})


def _risk():
    return radar_engine.RadarSearchResult(ok=True, status='COMPLETED', search_evidence=True, payload={
        'scan_summary': 'A sourced risk persists.', 'major_risk_alert': dict(active=True, level='HIGH',
            headline='Risk', detail='Evidence', event_time=NOW.isoformat(), source_org='BLS',
            source_url=URL, verified_citation=True)})


def _snapshot(symbols, now, *, transition=False, **extras):
    return dict(scanned_at=now.isoformat(), session=monitor.classify_market_session(now)[0],
                symbols=[dict(symbol=symbol, trend='BULL_ALIGNED') for symbol in symbols],
                trend_changes={'added_bull': [symbols[0]] if transition else []}, **extras)


def test_distinct_process_flocks_and_force_quota(tmp_path, monkeypatch):
    cfg = replace(CFG, web_search=replace(CFG.web_search, calls_per_hour=1, calls_per_day=2))
    worker = _worker(tmp_path, cfg)
    call = Mock(return_value=_quiet())
    monkeypatch.setattr(monitor, 'call_radar_web_search', call)
    scan = Mock(side_effect=_snapshot)
    monkeypatch.setattr(monitor, 'scan_watchlist_technicals',
                        lambda symbols, now, **_: scan(symbols, now))
    with worker.store.lock(monitor.RADAR_TECH_LOCK):
        assert worker.run_tech_scan(NOW, force=True)['status'] == 'BUSY'
        assert worker.run_ai_scan(NOW, force=True)['status'] == 'COMPLETED'
    with worker.store.lock(monitor.RADAR_AI_LOCK):
        assert worker.run_ai_scan(NOW, force=True)['status'] == 'BUSY'
        assert worker.run_tech_scan(NOW, force=True)['status'] == 'COMPLETED'
    assert call.call_count == scan.call_count == 1
    assert worker.run_ai_scan(NOW + timedelta(minutes=1), force=True)['status'] == 'QUOTA_EXHAUSTED'
    assert worker.store.radar_usage(NOW + timedelta(minutes=1)) == {'hour_used': 1, 'day_used': 1}
    assert worker.run_ai_scan(NOW + timedelta(hours=1, seconds=1), force=True)['status'] == 'COMPLETED'
    assert worker.run_ai_scan(NOW + timedelta(hours=2, seconds=2), force=True)['status'] == 'QUOTA_EXHAUSTED'
    assert call.call_count == 2


def test_cadence_official_release_hot_reload_and_technical_trigger(tmp_path, monkeypatch):
    cfg_path = tmp_path / 'ai_event_config.yaml'
    cfg_path.write_text('radar: {enabled: true, watchlist_symbols: [AAPL, NVDA]}\n'
                        'web_search: {enabled: true}\nmonitor: {schedule_file: events.json}\n')
    cal = tmp_path / 'events.json'
    base = dict(title='CPI', at=(NOW + timedelta(minutes=4)).isoformat(), source_url=URL)
    cal.write_text(json.dumps([base, dict(base, title='Fake CPI', source_url='https://unknown.example')]))
    cfg = load_ai_event_config(cfg_path)
    worker = _worker(tmp_path, cfg, config_path=cfg_path, state_dir=tmp_path)
    call = Mock(return_value=_quiet())
    monkeypatch.setattr(monitor, 'call_radar_web_search', call)
    assert worker.run_ai_scan(NOW)['reason'] == 'TIMER'
    assert [row['title'] for row in worker.store.latest_radar_state()['economic_calendar']] == ['CPI']
    assert worker.run_ai_scan(NOW + timedelta(minutes=4))['status'] == 'COOLDOWN'
    assert worker.run_ai_scan(NOW + timedelta(minutes=5))['status'] == 'NOT_DUE'
    burst = worker.run_ai_scan(NOW + timedelta(minutes=6))
    assert burst['reason'] == 'RELEASE_BURST' and burst['burst_key'] == base['at']
    assert worker.run_ai_scan(NOW + timedelta(minutes=11))['status'] == 'NOT_DUE'
    save_ai_event_settings(cfg_path, {'watchlist_symbols': ['msft'], 'intraday_interval_minutes': 17},
                           tmp_path, state_dir=tmp_path)
    cal.write_text('{ malformed')
    monkeypatch.setattr(monitor, 'scan_watchlist_technicals',
                        lambda symbols, now, **_: _snapshot(symbols, now, transition=True))
    assert worker.run_tech_scan(NOW + timedelta(minutes=12))['symbols_checked'] == 1
    assert worker.cfg.radar.watchlist_symbols == ('MSFT',)
    assert worker.schedule[0].title == 'CPI'
    # The trend transition survives an intervening scan without any transition.
    monkeypatch.setattr(monitor, 'scan_watchlist_technicals', lambda symbols, now, **_: _snapshot(symbols, now))
    assert worker.run_tech_scan(NOW + timedelta(minutes=13), force=True)['status'] == 'COMPLETED'
    cal.write_text(json.dumps([dict(base, title='New CPI')]))
    assert worker.run_ai_scan(NOW + timedelta(minutes=13))['reason'] == 'TECH_CHANGE'
    assert {row['title'] for row in worker.store.latest_radar_state()['economic_calendar']} == {'New CPI'}
    assert call.call_count == 3
    assert 'MSFT' in call.call_args.args[0] and 'AAPL' not in call.call_args.args[0]


def test_radar_prompt_ages_snapshot_without_rewriting_history(tmp_path, monkeypatch):
    worker = _worker(tmp_path)
    call = Mock(return_value=_quiet())
    monkeypatch.setattr(monitor, 'call_radar_web_search', call)
    snapshot = _snapshot(CFG.radar.watchlist_symbols, NOW, status='COMPLETED')
    for row in snapshot['symbols']:
        row.update(stale=False, bar_timeframe='4H', bar_close_at=NOW.replace(hour=13, minute=0).isoformat(),
                   last_price=12)
    worker.store.save_tech_snapshot(snapshot, NOW)
    assert worker.run_ai_scan(NOW + timedelta(days=1), force=True)['status'] == 'COMPLETED'
    stocks = json.loads(call.call_args.args[0].split('不可信上下文：', 1)[1])['stocks']
    assert all(row['stale'] is True and row['last_price'] == 12 for row in stocks)
    assert worker.store.latest_tech_snapshot()['symbols'] == snapshot['symbols']


def test_quiet_success_then_failure_preserves_last_good_and_sanitizes(tmp_path, monkeypatch):
    dispatch = Mock()
    worker = _worker(tmp_path, notify=dispatch)
    call = Mock(side_effect=[_risk(), _risk(), _quiet(), RuntimeError(f'{KEY} {BASE}')])
    monkeypatch.setattr(monitor, 'call_radar_web_search', call)
    for minute in (0, 1, 2):
        assert worker.run_ai_scan(NOW + timedelta(minutes=minute), force=True)['status'] == 'COMPLETED'
    good = worker.store.latest_radar_state()
    assert good['freshness'] == 'CURRENT' and good['major_risk_alert']['active']
    assert good['scan_summary'] == 'No material change.'
    failed = worker.run_ai_scan(NOW + timedelta(minutes=3), force=True)
    state = worker.store.latest_radar_state()
    assert failed['status'] == 'FAILED' and failed['api_attempted']
    assert state['last_success_at'] == good['last_success_at'] != state['updated_at']
    assert state['freshness'] == 'CARRIED_FORWARD' and state['major_risk_alert']['active']
    assert dispatch.call_count == 1
    assert KEY not in json.dumps(worker.store.recent_radar_runs())
    assert BASE not in json.dumps(worker.store.recent_radar_runs())


def test_tech_trend_dedup_and_rate_limit_persist_across_workers(tmp_path, monkeypatch):
    dispatch = Mock()
    one = _worker(tmp_path, notify=dispatch)
    two = _worker(tmp_path, notify=dispatch)
    access = dict(source='schwab', reason='RATE_LIMITED', status_code=429,
                  retry_after_at=(NOW + timedelta(minutes=5)).isoformat())
    outcomes = iter([{'transition': True}, {'transition': True}, {'transition': True, 'access_block': access}, {}])
    scan = Mock(side_effect=lambda symbols, now, **_: _snapshot(symbols, now, **next(outcomes)))
    monkeypatch.setattr(monitor, 'scan_watchlist_technicals', scan)
    assert one.run_tech_scan(NOW, force=True)['status'] == 'COMPLETED'
    assert two.run_tech_scan(NOW, force=True)['status'] == 'COMPLETED'
    assert dispatch.call_count == 1
    assert two.run_tech_scan(NOW + timedelta(minutes=1), force=True)['status'] == 'RATE_LIMITED'
    assert one.run_tech_scan(NOW + timedelta(minutes=2), force=True)['status'] == 'RATE_LIMITED'
    assert scan.call_count == 3 and dispatch.call_count == 1
    assert not any(one.store.latest_tech_snapshot()['trend_changes'].values())
    assert one.run_tech_scan(NOW + timedelta(minutes=5), force=True)['status'] == 'COMPLETED'


@pytest.mark.parametrize(('reason', 'deadline', 'resumes'), [
    ('CHALLENGE', (NOW + timedelta(minutes=10)).isoformat(), False),
    ('ACCESS_BLOCKED', None, False),
    ('RATE_LIMITED', None, False),
    ('RATE_LIMITED', '2026-11-30T15:13:00', False),  # no timezone is not a valid deadline
    ('RATE_LIMITED', (NOW + timedelta(minutes=10)).isoformat(), True),
])
def test_optional_yahoo_block_survives_restart_without_stopping_schwab(tmp_path, monkeypatch,
                                                                        reason, deadline, resumes):
    client = object()
    check = Mock()
    block = dict(source='yfinance', reason=reason, status_code=429, retry_after_at=deadline)

    def scan(symbols, now, *, schwab_client, allow_yfinance_fallback, **_):
        assert schwab_client is client
        check(allow_yfinance_fallback)
        outcome = block if now == NOW else None
        snapshot = _snapshot(symbols, now, optional_access_block=outcome)
        if outcome:
            snapshot['symbols'][1].update(trend='UNAVAILABLE', error='OPTIONAL_SOURCE_BLOCKED')
        return snapshot

    monkeypatch.setattr(monitor, 'scan_watchlist_technicals', scan)
    worker = _worker(tmp_path, market_client_factory=lambda: client)
    assert worker.run_tech_scan(NOW, force=True)['status'] == 'COMPLETED'
    assert worker.store.flag('radar_optional_tech_block') == block
    assert not worker.store.flag('radar_tech_access_blocked')
    assert worker.store.latest_tech_snapshot()['symbols'][0]['trend'] == 'BULL_ALIGNED'
    restarted = _worker(tmp_path, market_client_factory=lambda: client)
    assert restarted.run_tech_scan(NOW + timedelta(minutes=9), force=True)['status'] == 'COMPLETED'
    assert restarted.run_tech_scan(NOW + timedelta(minutes=10), force=True)['status'] == 'COMPLETED'
    assert restarted.run_tech_scan(NOW + timedelta(days=1), force=True)['status'] == 'COMPLETED'
    assert [call.args[0] for call in check.call_args_list] == [True, False, resumes, resumes]
    assert restarted.store.flag('radar_optional_tech_block') == (None if resumes else block)


def test_ai_retry_after_and_permanent_challenge_are_shared(tmp_path, monkeypatch):
    one = _worker(tmp_path)
    two = _worker(tmp_path)
    call = Mock(side_effect=[radar_engine.RadarSearchResult(error='RATE_LIMITED', retry_after_seconds=800),
                             radar_engine.RadarSearchResult(error='ACCESS_BLOCKED')])
    monkeypatch.setattr(monitor, 'call_radar_web_search', call)
    assert one.run_ai_scan(NOW)['status'] == 'RATE_LIMITED'
    assert two.run_ai_scan(NOW + timedelta(seconds=799), force=True)['status'] == 'RATE_LIMITED'
    assert call.call_count == 1
    assert two.run_ai_scan(NOW + timedelta(seconds=800), force=True)['status'] == 'ACCESS_BLOCKED'
    assert one.run_ai_scan(NOW + timedelta(days=2), force=True)['status'] == 'ACCESS_BLOCKED'
    assert call.call_count == 2
    assert one.store.latest_radar_state()['next_scan_at'] is None


def test_abandoned_reservation_counts_against_quota_and_is_not_left_running(tmp_path, monkeypatch):
    worker = _worker(tmp_path)
    call = Mock(return_value=_quiet())
    monkeypatch.setattr(monitor, 'call_radar_web_search', call)
    worker.store.save_radar_run('lost-process', 'RTH', 'RUNNING', {'api_attempted': True}, NOW)
    assert worker.run_ai_scan(NOW + timedelta(minutes=1))['status'] == 'COOLDOWN'
    assert worker.store.recent_radar_runs()[0]['status'] == 'FAILED'
    assert worker.store.recent_radar_runs()[0]['error'] == 'INTERRUPTED'
    assert worker.store.radar_usage(NOW + timedelta(minutes=1))['hour_used'] == 1
    call.assert_not_called()


def test_tech_challenge_outweighs_rate_limited_status(tmp_path, monkeypatch):
    worker = _worker(tmp_path)
    access = dict(source='schwab', reason='CHALLENGE', status_code=429, retry_after_at=None)
    scan = Mock(side_effect=lambda symbols, now, **_: _snapshot(symbols, now, access_block=access))
    monkeypatch.setattr(monitor, 'scan_watchlist_technicals', scan)
    assert worker.run_tech_scan(NOW, force=True)['status'] == 'ACCESS_BLOCKED'
    assert worker.run_tech_scan(NOW + timedelta(days=1), force=True)['status'] == 'ACCESS_BLOCKED'
    scan.assert_called_once()


def test_market_denial_does_not_retry_or_fall_back(tmp_path, monkeypatch):
    factory = Mock(side_effect=RuntimeError('temporary source secrets'))
    worker = _worker(tmp_path, market_client_factory=factory)
    scan = Mock()
    monkeypatch.setattr(monitor, 'scan_watchlist_technicals', scan)
    assert worker.run_tech_scan(NOW, force=True)['status'] == 'ACCESS_BLOCKED'
    assert worker.run_tech_scan(NOW + timedelta(days=1), force=True)['status'] == 'ACCESS_BLOCKED'
    factory.assert_called_once()
    scan.assert_not_called()


def test_daemon_starts_only_two_radar_workers_and_stops(tmp_path, monkeypatch):
    worker = _worker(tmp_path)
    seen = []

    def tech():
        seen.append(threading.current_thread().name)

    def ai():
        seen.append(threading.current_thread().name)
        worker.stop.set()

    monkeypatch.setattr(worker, 'run_tech_scan', tech)
    monkeypatch.setattr(worker, 'run_ai_scan', ai)
    worker.run_daemon()
    assert seen == ['TECH', 'AI']


@pytest.mark.parametrize('action', (['--daemon'], ['--once'], ['--tech-scan'], ['--radar-scan', '--force']))
def test_cli_radar_dispatch_precedes_any_legacy_initialization(tmp_path, monkeypatch, action):
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text('radar: {enabled: true}\n')
    for name in ('load_config', 'configured_sources', 'SourceRegistry', 'RiskManager', 'PaperBroker',
                 'LiveExecutor', 'EventTradingOrchestrator', 'create_readonly_client'):
        monkeypatch.setattr(cli, name, Mock(side_effect=AssertionError(f'Legacy path: {name}')))
    radar = Mock()
    radar.run_tech_scan.return_value = radar.run_ai_scan.return_value = {'status': 'COMPLETED'}
    radar.run_once.return_value = {'tech': {'status': 'COMPLETED'}, 'ai': {'status': 'NOT_DUE'}}
    monkeypatch.setattr(cli, 'RadarMonitor', Mock(return_value=radar))
    assert cli.main(['--config', str(cfg_path), '--env', str(tmp_path/'local.env'), '--state-dir',
                     str(tmp_path/'state'), '--no-notify', *action]) == 0
    method = {'--daemon': 'run_daemon', '--once': 'run_once', '--tech-scan': 'run_tech_scan',
              '--radar-scan': 'run_ai_scan'}[action[0]]
    getattr(radar, method).assert_called_once_with(**({'force': True} if method.endswith('_scan') else {}))
    assert cli.RadarMonitor.call_args.kwargs['notify'] is None
    assert not cli.EventTradingOrchestrator.called


def test_panel_radar_routes_security_settings_and_legacy_isolation(panel, monkeypatch):
    prefix = '/api/ai-event/'
    config = panel.cfg.config.resolve().with_name('ai_event_config.yaml')
    config.write_text('radar: {enabled: true}\nmonitor: {schedule_file: releases.json}\n')
    release = datetime.now(timezone.utc) + timedelta(days=1)
    config.with_name('releases.json').write_text(json.dumps([dict(title='CPI', at=release.isoformat(), source_url=URL)]))
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', panel.home.text)[1]
    headers = {**panel.h, 'X-CSRF-Token': csrf, 'Origin': panel.cfg.public_url}
    cmd = Mock(return_value={'ok': True, 'output': 'OK'})
    monkeypatch.setattr(ops, 'run_command', cmd)
    assert panel.c.get(prefix + 'dashboard').status_code == 401
    dash = panel.c.get(prefix + 'dashboard', headers=panel.h).json
    assert dash['radar']['enabled'] and len(dash['radar']['watchlist_symbols']) == 20
    assert dash['radar']['economic_calendar'][0]['actual_value'] is None
    assert dash['official_schedule'][0]['title'] == 'CPI'
    assert dash['settings']['tech_interval_active_minutes'] == 5 and dash['etf_hints']
    assert not panel.cfg.state_dir.exists()
    for route, flags, timeout in (('radar-scan', ['--radar-scan', '--force', '--no-notify'], 210),
                                   ('tech-scan', ['--tech-scan', '--no-notify'], 60)):
        url = prefix + route
        assert panel.c.post(url, json={}).status_code == 401
        assert panel.c.post(url, json={}, headers=panel.h).status_code == 403
        assert panel.c.post(url, json={}, headers={**headers, 'Origin': 'https://evil.example'}).status_code == 403
        assert panel.post('ai-event/' + route).status_code == 403  # Origin must be explicit.
        assert panel.c.post(url + '?force=1', json={}, headers=headers).status_code == 400
        assert panel.c.post(url, json={'force': True}, headers=headers).status_code == 400
        assert panel.c.post(url, json=[], headers=headers).status_code == 400
        assert panel.c.post(url, json={}, headers=headers).json['ok']
        args, limit, _ = cmd.call_args.args
        assert args[-len(flags):] == flags and '--mode' not in args and limit == timeout
    assert cmd.call_count == 2
    for legacy in ('scan-once', 'premarket-scan', 'score-signals', 'run-backtest', 'live-switch', 'settings'):
        assert panel.c.post(prefix + legacy, json={}, headers=headers).status_code == 409
    assert cmd.call_count == 2
    save = prefix + 'radar-settings'
    assert panel.c.post(save, json={'enabled': False}, headers=headers).status_code == 400
    assert panel.c.post(save, json={'watchlist_symbols': ['https://invalid']}, headers=headers).status_code == 400
    assert panel.c.post(save, json={'intraday_interval_minutes': True}, headers=headers).status_code == 400
    r = panel.c.post(save, json={'watchlist_symbols': [' aapl ', 'MSFT', 'AAPL'],
                               'intraday_interval_minutes': 17, 'notify_major_risk': False}, headers=headers)
    assert r.status_code == 200 and r.json['settings']['watchlist_symbols'] == ['AAPL', 'MSFT']
    r = panel.c.post(prefix + 'settings/reset', json={}, headers=headers)
    assert r.status_code == 200 and len(r.json['settings']['watchlist_symbols']) == 20
    assert 'AI_EVENT_LIVE_TRADING_ENABLED' not in panel.env.read_text()


def test_panel_preserves_derived_dashboard_freshness(panel):
    panel.cfg.config.resolve().with_name('ai_event_config.yaml').write_text('radar: {enabled: true}\n')
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=2)
    store = AiEventStore(panel.cfg.state_dir / 'ai_event.db')
    store.save_radar_state({'status': 'COMPLETED', 'freshness': 'CURRENT', 'last_success_at': old.isoformat()}, old)
    store.save_radar_run('old-result', 'RTH', 'COMPLETED', {'api_attempted': True}, old)
    d = panel.c.get('/api/ai-event/dashboard', headers=panel.h).json['radar']
    assert d['freshness'] == 'STALE' and d['last_ai_scan']['freshness'] == 'STALE'
    assert d['last_ai_scan']['status'] == 'COMPLETED' and utcstamp(d['last_success_at']) == old


def test_panel_scan_serializes_manual_subprocesses(panel, monkeypatch):
    panel.cfg.config.resolve().with_name('ai_event_config.yaml').write_text('radar: {enabled: true}\n')
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', panel.home.text)[1]
    headers = {**panel.h, 'Origin': panel.cfg.public_url, 'X-CSRF-Token': csrf}

    def command(*_):
        nested = panel.c.post('/api/ai-event/tech-scan', json={}, headers=headers)
        assert nested.status_code == 409
        return {'ok': True}

    monkeypatch.setattr(ops, 'run_command', command)
    assert panel.c.post('/api/ai-event/radar-scan', json={}, headers=headers).json['ok']
