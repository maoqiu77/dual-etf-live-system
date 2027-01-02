from dataclasses import replace
from datetime import datetime, timedelta
import json
import sqlite3
from unittest.mock import Mock

import pytest
import requests

from dual_etf_live.ai_event import radar_engine as radar
from dual_etf_live.ai_event.calendar_watcher import ScheduledRelease
from dual_etf_live.ai_event.config import AiEventSecrets, RadarConfig, WebSearchConfig
from dual_etf_live.ai_event.notifier_cards import build_radar_risk_card, build_radar_trend_change_card
from dual_etf_live.ai_event.storage import AiEventStore


def t(value):
    return datetime.fromisoformat(value)


NOW = t('2026-11-30T15:06:00+00:00')
AT = NOW - timedelta(minutes=5)
URL = 'https://www.bls.gov/news.release/cpi.nr0.htm'
ISSUER = 'https://investor.nvidia.com/announcements/example'
SECRET = AiEventSecrets(ai_event_llm_base_url='https://approved.example/v1', ai_event_llm_api_key='private-key-not-for-output')
WS = WebSearchConfig(enabled=True)
CFG = RadarConfig(enabled=True, watchlist_symbols=('NVDA', 'AAPL'))


@pytest.mark.parametrize('instant,code,interval,next_et', [
    ('2026-11-30T08:59:00+00:00', 'OVERNIGHT_OR_HOLIDAY', 90, '2026-11-30T04:00:00-05:00'),
    ('2026-11-30T09:00:00+00:00', 'PREMARKET_EARLY', 30, '2026-11-30T04:30:00-05:00'),
    ('2026-11-30T12:30:00+00:00', 'PREMARKET_PEAK', 15, '2026-11-30T07:45:00-05:00'),
    ('2026-11-30T14:30:00+00:00', 'RTH', 15, '2026-11-30T09:45:00-05:00'),
    ('2026-11-27T18:00:00+00:00', 'AFTER_HOURS', 20, '2026-11-27T13:20:00-05:00'),
    ('2026-07-02T13:30:00+00:00', 'RTH', 15, '2026-07-02T09:45:00-04:00'),
    ('2026-07-03T14:00:00+00:00', 'OVERNIGHT_OR_HOLIDAY', 90, None),
    ('2026-11-28T16:00:00+00:00', 'OVERNIGHT_OR_HOLIDAY', 90, None),
    ('2026-11-28T01:00:00+00:00', 'OVERNIGHT_OR_HOLIDAY', 90, '2026-11-27T21:30:00-05:00'),
])
def test_et_session_clock(instant, code, interval, next_et):
    result = radar.classify_market_session(t(instant))
    assert result[0] == code and result[1] and result[2] == interval
    assert result[3] > t(instant)
    if next_et:
        assert result[3].isoformat() == next_et


def test_timer_release_cooldown_and_transition():
    schedule = [ScheduledRelease(NOW - timedelta(minutes=2), 'CPI', 'bls', URL),
                ScheduledRelease(NOW - timedelta(minutes=2), 'Core CPI', 'bls', URL)]
    assert not radar.should_run_radar_scan(NOW - timedelta(seconds=1), AT, schedule, CFG)
    assert radar.should_run_radar_scan(NOW, NOW - timedelta(minutes=4), schedule, CFG).reason == 'COOLDOWN'
    burst = radar.should_run_radar_scan(NOW, AT, schedule, CFG)
    assert burst and burst.reason == 'RELEASE_BURST'
    assert not radar.should_run_radar_scan(NOW + timedelta(minutes=5), NOW, schedule, CFG, last_burst_key=burst.burst_key)
    assert radar.should_run_radar_scan(NOW, AT, schedule, replace(CFG, release_burst_delay_minutes=3)).reason == 'NOT_DUE'
    assert radar.should_run_radar_scan(NOW, AT, (), replace(CFG, intraday_interval_minutes=5)).reason == 'TIMER'
    assert radar.should_run_radar_scan(NOW, AT, (), CFG, tech_change_at=NOW - timedelta(minutes=1)).reason == 'TECH_CHANGE'
    assert not radar.should_run_radar_scan(NOW, AT, (), CFG, tech_change_at=AT)
    assert not radar.should_run_radar_scan(NOW, AT, (), CFG, tech_change_at=NOW + timedelta(minutes=1))
    boundary = t('2026-11-30T12:30:00+00:00')
    assert radar.should_run_radar_scan(boundary, boundary - timedelta(minutes=10), (), CFG).reason == 'TIMER'


def _sender(payload, *, status='completed', call_status='completed', sources=None, annotations=None):
    srcs = [URL, ISSUER] if sources is None else sources
    ann = srcs if annotations is None else annotations
    return Mock(return_value=Mock(status_code=200, json=Mock(return_value=dict(status=status, output=[
        None, dict(type='web_search_call', status=call_status, action={'sources': [None, *[dict(url=url) for url in srcs]]}),
        dict(type='message', content=[False, dict(type='output_text', text='```json\n' + json.dumps(payload) + '\n```',
                  annotations=[None, *[dict(type='url_citation', url=url) for url in ann]])]),
    ], usage={'input_tokens': 42, 'output_tokens': 'no'}))))


def _run(tmp_path, sender):
    return radar.call_radar_web_search('research', tmp_path/'absent', SECRET, WS, post=sender, now_utc=NOW)


def _payload():
    event_time = AT.isoformat()
    good = dict(id='cpi', title='CPI', event_time=event_time, risk_level='HIGH', source_org='BLS',
                source_url=URL + '?utm_source=tracker#here', actual_value='2.1%', release_status='PUBLISHED',
                previous_value='2.0%', mapped_stocks=[False, dict(symbol='NVDA', rationale='通胀传导',
                     entry_status='HOLD_OFF', source_url=ISSUER), dict(symbol='AAPL', rationale='无证据',
                     source_url='https://unmatched.example/test')])
    alert = dict(active=True, level='HIGH', headline='CPI shock', event_time=event_time, source_url=URL)
    stock = dict(symbol='NVDA', event_title='Disclosure', event_time=event_time, source_url=ISSUER,
                 confidence=.7, entry_status='WAIT_PULLBACK', verified_citation=False)
    future = dict(good, id='future', event_time=(NOW + timedelta(minutes=5)).isoformat())
    pending = dict(good, id='pending', event_time=event_time, release_status='SCHEDULED')
    unproven = dict(good, id='unproven', release_status='')
    return dict(scan_summary='本轮有发现', major_risk_alert=alert, hold_off_symbols=['NVDA', 'AAPL'],
                macro_events=[None, list(), good, future, pending, unproven, dict(good, id='fake', source_url='javascript:evil')],
                stock_states={'NVDA': stock, 'AAPL': stock, 'META': 'invalid'},
                economic_calendar=[dict(good, linked_macro_id='cpi', source_url=URL, actual_value='FABRICATED'),
                                   dict(future, linked_macro_id='cpi', actual_value='IMPOSSIBLE')])


def test_responses_api_verifies_per_item_and_keeps_valid_siblings(tmp_path):
    sender = _sender(_payload())
    result = _run(tmp_path, sender)
    assert result.ok and result.search_evidence and not result.error
    assert result.matched_citations == (ISSUER, URL)
    assert result.usage == {'input_tokens': 42}
    assert sender.call_count == 1
    args, kw = sender.call_args
    assert args == ('https://approved.example/v1/responses',)
    assert kw['allow_redirects'] is False and kw['timeout'] == (10, WS.timeout_seconds)
    assert kw['json']['tool_choice'] == 'required' and kw['json']['tools'][0]['type'] == 'web_search'
    assert kw['json']['include'] == ['web_search_call.action.sources']
    out = result.payload
    assert out['major_risk_alert']['verified_citation'] and len(out['stock_states']) == 1
    assert out['stock_states']['NVDA']['verified_citation']
    assert out['hold_off_symbols'] == ['NVDA']
    assert [event['id'] for event in out['macro_events']] == ['cpi', 'unproven']
    assert out['macro_events'][1]['actual_value'] is None
    assert out['macro_events'][0]['mapped_stocks'][0]['citation_scope'] == 'MATCHED_TOOL_SOURCE_NOT_INDEPENDENTLY_VERIFIED'
    assert out['economic_calendar'][0]['actual_value'] == '2.1%'
    assert out['economic_calendar'][1]['actual_value'] is None


@pytest.mark.parametrize('keywords', [
    {'status': 'failed'}, {'call_status': 'searching'}, {'annotations': []},
    {'sources': ['http://www.bls.gov/']}, {'sources': ['https://local.internal/']},
    {'sources': ['https://www.bls.gov/news?a=1&api_key=do-not-persist']},
    {'sources': ['https://username@www.bls.gov/']}, {'sources': ['https://www.bls.gov/%2Fmalicious.example']},
])
def test_reject_absent_or_unsafe_evidence(tmp_path, keywords):
    result = _run(tmp_path, _sender(_payload(), **keywords))
    assert not result.ok and result.error == 'WEB_SEARCH_NO_EVIDENCE'
    assert not result.payload and 'do-not-persist' not in repr(result)


def test_no_material_change_and_secret_never_leaks(tmp_path):
    quiet = _run(tmp_path, _sender({'scan_summary': 'unsupported assertion', 'macro_events': []}))
    assert quiet.ok and '未发现' in quiet.payload['scan_summary']
    key = SECRET.ai_event_llm_api_key
    for post in (_sender({'scan_summary': key}), Mock(side_effect=requests.Timeout(key)),
                 Mock(return_value=Mock(status_code=302, text=key))):
        result = _run(tmp_path, post)
        assert not result.ok and key not in repr(result)
        assert post.call_count == 1


def test_access_challenge_and_retry_after_fail_closed(tmp_path):
    for status, headers, text, error, retry in [
        (429, {'Retry-After': '60'}, 'rate limited', 'RATE_LIMITED', 60),
        (429, {'Retry-After': 'Mon, 30 Nov 2026 15:08:00 GMT'}, '', 'RATE_LIMITED', 120),
        (429, {'Retry-After': '900000'}, '', 'RATE_LIMITED', 86400),
        (403, {}, 'forbidden', 'ACCESS_BLOCKED', None),
        (429, {'Retry-After': '20'}, '<html>Checking your browser</html>', 'ACCESS_BLOCKED', None),
        (429, {'cf-mitigated': 'challenge', 'Retry-After': '60'}, '', 'ACCESS_BLOCKED', None),
        (503, {'Retry-After': '30'}, '<!doctype html><head><title>Please wait</title></head>', 'ACCESS_BLOCKED', None),
        (503, {}, 'upstream service unavailable', 'HTTP_ERROR', None),
        (200, {}, '<html>verify you are human</html>', 'ACCESS_BLOCKED', None),
    ]:
        sender = Mock(return_value=Mock(status_code=status, headers=headers, text=text,
                                       json=Mock(side_effect=ValueError('not json'))))
        result = _run(tmp_path, sender)
        assert not result.ok and result.error == error and result.retry_after_seconds == retry
        assert sender.call_count == 1


@pytest.mark.parametrize('status_code,envelope', [
    (200, {'status': 'failed', 'error': {'message': 'Verify you are human'}}),
    (200, {'status': 'incomplete', 'incomplete_details': {'reason': 'challenge_required'}}),
    (429, {'error': {'code': 'captcha_required'}}),
    (503, {'error': 'Checking your browser'}),
])
def test_json_provider_challenge_does_not_retry(tmp_path, status_code, envelope):
    sender = Mock(return_value=Mock(status_code=status_code, headers={'Retry-After': '20'}, text='',
                                     json=Mock(return_value=envelope)))
    result = _run(tmp_path, sender)
    assert result.error == 'ACCESS_BLOCKED' and result.retry_after_seconds is None and sender.call_count == 1


def test_prompt_schedule_is_context_without_prediction_as_actual():
    prompt = radar.build_radar_prompt(NOW, radar.classify_market_session(NOW), {}, {},
                    [{'title': 'CPI', 'event_time': NOW.isoformat(), 'actual_value': 'MUST_NOT_LEAK'}])
    assert '关税' in prompt and '传导' in prompt and '周末' in prompt and '绕过' in prompt
    assert 'MUST_NOT_LEAK' not in prompt and 'CPI' in prompt


def test_state_preserves_risk_across_weekend_and_failed_scan(tmp_path):
    out = _run(tmp_path, _sender(_payload())).payload
    friday = t('2026-11-27T18:00:00+00:00')
    alert = dict(out['major_risk_alert'], event_time=friday.isoformat())
    first = radar.merge_radar_state({}, dict(out, major_risk_alert=alert, macro_events=[], stock_states={}), friday, [])
    first['hold_off_symbols'] = ['NVDA']
    saturday = friday + timedelta(days=1)
    monday = t('2026-11-30T14:31:00+00:00')
    weekend = radar.merge_radar_state(first, {'status': 'FAILED', 'major_risk_alert': {'active': False}}, saturday, [])
    assert weekend['status'] == 'FAILED' and weekend['last_success_at'] == friday.isoformat()
    assert weekend['major_risk_alert']['freshness'] == 'CARRIED_FORWARD'
    next_open = radar.merge_radar_state(weekend, {'scan_summary': '无新重大变化'}, monday,
                     [{'title': 'PCE', 'event_time': saturday.isoformat(), 'actual_value': 'NOT AN ACTUAL', 'source_url': URL}])
    assert next_open['major_risk_alert']['freshness'] == 'RECHECK_REQUIRED'
    assert next_open['major_risk_alert']['active'] and next_open['hold_off_symbols'] == ['NVDA']
    assert next_open['economic_calendar'][0]['actual_value'] is None
    resolved = radar.merge_radar_state(next_open,
        {'major_risk_alert': dict(alert, resolved=True, event_time=monday.isoformat())}, monday, [])
    assert resolved['major_risk_alert']['status'] == 'RESOLVED' and not resolved['major_risk_alert']['active']
    for i in range(27):
        resolved = radar.merge_radar_state(resolved, {'status': 'FAILED'}, monday + timedelta(minutes=i), [])
    assert len(resolved['history']) == 20


def test_change_dedupe_and_card_plaintext(tmp_path):
    out = _run(tmp_path, _sender(_payload())).payload
    state = radar.merge_radar_state({}, out, NOW, ())
    changes = dict(added_bull=['NVDA', 'NVDA'], added_bear=[], scanned_at=NOW.isoformat())
    decision = radar.detect_alertable_changes({}, state, changes)
    assert decision['major_risk']['active'] and decision['trend_changes'] == {'added_bull': ['NVDA']}
    next_state = dict(state, major_risk_alert=dict(state['major_risk_alert'], headline='Rephrased headline'))
    same = radar.detect_alertable_changes(dict(state, last_tech_scan_at=NOW.isoformat()), next_state, changes)
    assert same == dict(major_risk=None, trend_changes={}, major_risk_fingerprint=None, trend_fingerprint=None)
    store = AiEventStore(tmp_path/'airadar.db')
    key = decision['trend_fingerprint']
    assert store.record_radar_alert_if_new(key, 'TREND', changes, NOW)
    assert not store.record_radar_alert_if_new(key, 'TREND', changes, NOW)
    card = build_radar_risk_card(dict(decision['major_risk'], detail='[evil](https://evil.example)<at id="all">!'), ['NVDA'])
    assert 'https://' not in str(card) and '<at' not in str(card) and 'NVDA' in str(card)
    trend_card = build_radar_trend_change_card(decision['trend_changes'], 'test')
    assert '新进多头排列：NVDA' in str(trend_card) and '纯研判，不下单' in str(trend_card)


def test_store_dashboard_backcompat_and_quota(tmp_path):
    path = tmp_path/'state.db'
    store = AiEventStore(path, create=False)
    empty = store.radar_dashboard(NOW, CFG, WS)
    assert not path.exists() and empty['enabled'] and empty['last_ai_scan']['status'] == 'NOT_RUN'
    with sqlite3.connect(path) as legacy:
        legacy.execute('CREATE TABLE legacy_fixture(k TEXT PRIMARY KEY)')
    assert store.radar_dashboard(NOW, CFG, WS)['recent_runs'] == []
    store = AiEventStore(path)
    store.save_tech_snapshot({'symbols': []}, NOW)
    store.save_radar_state({'scan_summary': 'state', 'hold_off_symbols': ['NVDA']}, NOW)
    store.save_radar_state({'scan_summary': 'old'}, AT)
    store.save_radar_run('attempt', 'RTH', 'COMPLETED', {'model': 'configured'}, AT)
    store.save_radar_run('skip', 'RTH', 'SKIPPED', {}, NOW)
    assert store.latest_radar_state()['scan_summary'] == 'state'
    view = store.radar_dashboard(NOW, CFG, WS)
    assert view['watchlist_symbols'] == ['NVDA', 'AAPL'] and view['session'] == 'RTH'
    assert view['last_tech_scan']['scanned_at'] and view['hold_off_symbols'] == ['NVDA']
    assert view['last_ai_scan']['hour_used'] == view['last_ai_scan']['day_used'] == 1
    assert [item['run_id'] for item in view['recent_runs']] == ['skip', 'attempt']
    assert view['last_ai_scan']['calls_per_day'] == WS.calls_per_day
    assert AiEventStore(path, create=False).latest_radar_state()['scan_summary'] == 'state'


def test_store_dashboard_projects_staleness_without_changing_saved_evidence(tmp_path):
    store = AiEventStore(tmp_path/'freshness.db')
    source = _run(tmp_path, _sender(_payload())).payload
    state = radar.merge_radar_state({}, source, NOW, ())
    store.save_radar_state(state, NOW)
    store.save_radar_run('completed', 'RTH', 'COMPLETED', {'scan_summary': state['scan_summary']}, NOW)
    current_bar = '2026-11-30T13:00:00+00:00'  # Most recent 4H close, 08:00 ET.
    row = dict(symbol='NVDA', bar_timeframe='4H', bar_close_at=current_bar, last_price=123.4, stale=False)
    store.save_tech_snapshot({'symbols': [row], 'scanned_at': NOW.isoformat()}, NOW)
    current = store.radar_dashboard(NOW, CFG, WS)
    assert current['freshness'] == current['last_ai_scan']['freshness'] == 'CURRENT'
    assert current['last_tech_scan']['symbols'][0]['stale'] is False
    assert store.radar_dashboard(NOW + timedelta(minutes=10), CFG, WS)['last_tech_scan']['freshness'] == 'STALE'
    future = NOW + timedelta(days=1)
    aged = store.radar_dashboard(future, CFG, WS)
    assert aged['freshness'] == aged['last_ai_scan']['freshness'] == 'STALE'
    assert aged['last_ai_scan']['status'] == 'COMPLETED' and aged['last_success_at'] == NOW.isoformat()
    tech_row = aged['last_tech_scan']['symbols'][0]
    assert tech_row['stale'] and tech_row['error'] == 'STALE_SCAN'
    assert tech_row['last_price'] == row['last_price'] and tech_row['bar_close_at'] == current_bar
    assert aged['major_risk_alert']['active'] and aged['major_risk_alert']['freshness'] == 'RECHECK_REQUIRED'
    assert aged['hold_off_symbols'] == ['NVDA']
    assert store.latest_tech_snapshot()['symbols'][0]['stale'] is False
    assert store.latest_radar_state() == state


def test_tech_projection_detects_new_bar_before_scan_timer_expires():
    before = t('2026-11-30T16:59:00+00:00')
    after = before + timedelta(minutes=2)
    stored = {'scanned_at': before.isoformat(), 'symbols': [dict(symbol='NVDA', stale=False,
              bar_timeframe='4H', bar_close_at='2026-11-30T13:00:00+00:00')]}
    assert radar.project_tech_snapshot(stored, before, CFG)['symbols'][0]['stale'] is False
    projected = radar.project_tech_snapshot(stored, after, CFG)['symbols'][0]
    assert projected['stale'] and projected['error'] == 'STALE_BARS'


@pytest.mark.parametrize('reason', ['ACCESS_BLOCKED', 'RATE_LIMITED'])
def test_tech_projection_does_not_mark_partial_blocked_scan_fresh(reason):
    snapshot = {'scanned_at': NOW.isoformat(), 'symbols': [dict(symbol='NVDA', stale=False, last_price=105,
                bar_timeframe='4H', bar_close_at='2026-11-30T13:00:00+00:00')], 'access_block': {'reason': reason}}
    projected = radar.project_tech_snapshot(snapshot, NOW, CFG)
    assert projected['freshness'] == 'STALE'
    assert projected['symbols'][0]['error'] == reason and projected['symbols'][0]['stale']
    assert projected['symbols'][0]['last_price'] == 105
    assert radar.project_tech_snapshot(dict(snapshot, symbols=[]), NOW, CFG)['freshness'] == 'UNKNOWN'
