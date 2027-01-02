from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from dual_etf_live.ai_event import tech_scanner
from dual_etf_live.ai_event.config import (
    DEFAULT_RADAR_SYMBOLS, RadarConfig, load_ai_event_config, public_settings, save_ai_event_settings,
)
from dual_etf_live.ai_event.tech_scanner import (
    classify_market_session, diff_trend_changes, scan_watchlist_technicals,
)
from dual_etf_live.calendar_utils import NYSE, TZ_ET


UTC = timezone.utc
EMPTY_CHANGES = dict(added_bull=[], added_bear=[], exited_bull=[], exited_bear=[])


def _et(value):
    return datetime.fromisoformat(value).replace(tzinfo=TZ_ET)


def _ms(stamp):
    return int(stamp.timestamp() * 1_000)


def _make_candles(start, end, interval=30, *, sign=1):
    rows = []
    for day, hours in NYSE.schedule(start, end, start='pre', end='post').iterrows():
        current = hours.pre.to_pydatetime()
        post = hours.post.to_pydatetime()
        while current < post:
            close = 100 + sign * len(rows) * .01
            rows.append(dict(datetime=_ms(current), open=close, high=close + .1, low=close - .1, close=close))
            current += timedelta(minutes=interval)
    return rows


class _Schwab:
    def __init__(self, bars30, bars5=None, quotes=None, daily=None):
        self.bars30, self.bars5, self.daily = bars30, bars5, daily
        self.quotes = quotes or {}
        self.calls = []

    def get_quotes(self, symbols):
        self.calls.append(('quotes', symbols))
        return self.quotes

    def get_price_history_every_thirty_minutes(self, symbol, **kwargs):
        self.calls.append(('30m', symbol, kwargs))
        return self.bars30 if isinstance(self.bars30, _Response) else {'candles': self.bars30}

    def get_price_history_every_five_minutes(self, symbol, **kwargs):
        self.calls.append(('5m', symbol, kwargs))
        return self.bars5 if isinstance(self.bars5, _Response) else {'candles': self.bars5 or []}

    def get_price_history_every_day(self, symbol, **kwargs):
        self.calls.append(('1d', symbol, kwargs))
        return self.daily if isinstance(self.daily, _Response) else {'candles': self.daily or []}


class _Response:
    def __init__(self, status_code, text='', *, headers=None):
        self.status_code, self.text = status_code, text
        self.headers = headers or {}

    def json(self):
        return {'candles': []}


def test_session_dst_and_early_close():
    march = datetime(2025, 3, 7, 9, tzinfo=UTC)
    monday = datetime(2025, 3, 10, 8, tzinfo=UTC)
    assert classify_market_session(march)[0] == classify_market_session(monday)[0] == 'PREMARKET_EARLY'
    assert classify_market_session(march)[3].isoformat() == '2025-03-07T04:30:00-05:00'
    assert classify_market_session(monday)[3].isoformat() == '2025-03-10T04:30:00-04:00'
    custom = replace(RadarConfig(), premarket_peak_interval_minutes=17)
    assert classify_market_session(_et('2025-03-10T07:30'), custom)[2:] == (17, _et('2025-03-10T07:47'))
    assert classify_market_session(_et('2025-03-10T09:29'), custom)[3] == _et('2025-03-10T09:30')
    assert classify_market_session(_et('2025-11-28T12:59'))[0] == 'RTH'
    assert classify_market_session(_et('2025-11-28T13:00'))[0] == 'AFTER_HOURS'
    assert classify_market_session(_et('2025-11-28T20:00'))[0] == 'OVERNIGHT_OR_HOLIDAY'
    assert classify_market_session(_et('2025-11-27T10:00'))[0] == 'OVERNIGHT_OR_HOLIDAY'
    with pytest.raises(ValueError):
        classify_market_session(datetime(2025, 11, 28, 9))


def test_schwab_batch_quotes_completed_bars_and_dst():
    now = _et('2025-03-10T12:05')
    candles = _make_candles('2025-02-03', '2025-03-10')
    # Make the still-open sub-bar large, and prove it cannot affect either
    # completed 4H indicators or the fallback price for the unquoted symbol.
    for candle in candles:
        if candle['datetime'] >= _ms(_et('2025-03-10T12:00')):
            candle.update(open=9_000, high=9_100, low=8_900, close=9_000)
    quotes = {'NVDA': {'realtime': True, 'quote': {'lastPrice': 109, 'closePrice': 100,
                                                 'tradeTime': _ms(now - timedelta(minutes=1))}}}
    market = _Schwab(candles, quotes=quotes)
    snapshot = scan_watchlist_technicals([' nvda ', 'AMD', 'NVDA'], now, schwab_client=market,
                                        allow_yfinance_fallback=False)
    assert market.calls == [('quotes', ['NVDA', 'AMD']), *[
        ('30m', symbol, dict(start_datetime=now.astimezone(UTC) - timedelta(days=30),
                             end_datetime=now.astimezone(UTC), need_extended_hours_data=True))
        for symbol in ('NVDA', 'AMD')]]
    assert snapshot['scanned_at'] == '2025-03-10T16:05:00+00:00'
    assert snapshot['session'] == 'RTH'
    assert snapshot['next_checkpoint_et'] == '2025-03-10T12:15:00-04:00'
    assert snapshot['trend_changes'] == EMPTY_CHANGES
    assert snapshot['access_block'] is None
    nvda, amd = snapshot['symbols']
    assert nvda['last_price'] == 109 and nvda['day_change_pct'] == pytest.approx(9)
    assert amd['last_price'] < 200 and amd['day_change_pct'] is not None
    for row in snapshot['symbols']:
        assert row['data_source'] == 'schwab' and row['bar_timeframe'] == '4H'
        assert row['bar_close_at'] == '2025-03-10T12:00:00-04:00'
        assert row['trend'] == 'BULL_ALIGNED' and not row['stale'] and row['error'] is None
        assert row['ema_slow'] < row['ema_mid'] < row['ema_fast'] < 200
        assert row['rsi14'] == 100 and row['atr14'] > 0
    json.dumps(snapshot, allow_nan=False)


def test_stale_partial_and_empty_do_not_fake_trend_exits():
    now = _et('2025-03-10T12:31')
    full = _make_candles('2025-02-14', '2025-03-10')
    prior = scan_watchlist_technicals(['NVDA'], now, schwab_client=_Schwab(full), allow_yfinance_fallback=False)
    assert prior['symbols'][0]['trend'] == 'BULL_ALIGNED'
    partial = [row for row in full if row['datetime'] != _ms(_et('2025-03-10T11:30'))]
    scan = scan_watchlist_technicals(['NVDA'], now, schwab_client=_Schwab(partial), prev_snapshot=prior,
                                    allow_yfinance_fallback=False)
    row = scan['symbols'][0]
    assert row['bar_close_at'] == '2025-03-10T08:00:00-04:00'
    assert row['ema_fast'] is not None and row['stale'] and row['error'] == 'STALE_BARS'
    assert row['trend'] == row['setup'] == 'UNAVAILABLE'
    assert scan['trend_changes'] == EMPTY_CHANGES
    missing = scan_watchlist_technicals(['NVDA'], now, allow_yfinance_fallback=False, prev_snapshot=prior)
    assert missing['trend_changes'] == EMPTY_CHANGES
    assert missing['symbols'][0]['error'] == 'NO_DATA'
    assert missing['symbols'][0]['last_price'] is None


def test_30m_support_failure_falls_back_to_5m():
    now = _et('2025-03-07T12:31')
    market = _Schwab(_Response(400, 'Invalid frequency'), _make_candles('2025-02-24', '2025-03-07', 5, sign=-1))
    row, = scan_watchlist_technicals(['AMD'], now, schwab_client=market, allow_yfinance_fallback=False)['symbols']
    assert row['trend'] == 'BEAR_ALIGNED'
    assert market.calls[-1][0:2] == ('5m', 'AMD')
    assert market.calls[-1][-1]['start_datetime'] == now.astimezone(UTC) - timedelta(days=12)
    assert market.calls[-1][-1]['need_extended_hours_data'] is True


@pytest.mark.parametrize(('now', 'last'), [
    ('2025-03-10T21:00', '2025-03-10T16:00:00-04:00'),
    ('2025-03-11T07:15', '2025-03-10T16:00:00-04:00'),
    ('2025-11-28T15:30', '2025-11-28T13:00:00-05:00'),
    ('2025-11-29T10:00', '2025-11-28T13:00:00-05:00'),
    ('2025-12-01T07:15', '2025-11-28T13:00:00-05:00'),
    ('2025-11-27T12:31', '2025-11-26T16:00:00-05:00'),
])
def test_fresh_regular_close_needs_no_extended_prints(now, last):
    now = _et(now)
    candles = _make_candles((now - timedelta(days=48)).date(), now.date())

    def keep(row):
        stamp = datetime.fromtimestamp(row['datetime'] / 1000, UTC).astimezone(TZ_ET)
        regular_close = 13 if stamp.date().isoformat() == '2025-11-28' else 16
        return (9 <= stamp.hour < regular_close and (stamp.hour > 9 or stamp.minute >= 30))

    candles = [row for row in candles if keep(row)]
    market = _Schwab(candles)
    row, = scan_watchlist_technicals(['VST'], now, schwab_client=market, allow_yfinance_fallback=False)['symbols']
    assert row['bar_close_at'] == last
    assert row['trend'] == 'BULL_ALIGNED' and row['bar_timeframe'] == '4H'
    assert not row['stale'] and row['error'] is None
    assert [call[0] for call in market.calls] == ['quotes', '30m']


def test_sparse_completed_extended_bucket_uses_only_observed_nonfuture_candles():
    candles = _make_candles('2025-02-03', '2025-03-10')
    begin = _ms(_et('2025-03-10T16:00'))
    sparse = [row for row in candles if row['datetime'] < begin]
    sparse.append(dict(datetime=_ms(_et('2025-03-10T16:30')), open=160, high=160.1, low=159.9, close=160))
    sparse.append(dict(datetime=_ms(_et('2025-03-10T19:30')), open=900, high=900.1, low=899.9, close=900))
    before, = scan_watchlist_technicals(['VST'], _et('2025-03-10T19:45'), schwab_client=_Schwab(sparse),
                                       allow_yfinance_fallback=False)['symbols']
    after, = scan_watchlist_technicals(['VST'], _et('2025-03-10T20:00'), schwab_client=_Schwab(sparse),
                                      allow_yfinance_fallback=False)['symbols']
    assert before['bar_close_at'] == '2025-03-10T16:00:00-04:00' and before['last_price'] == 160
    assert after['bar_close_at'] == '2025-03-10T20:00:00-04:00' and after['last_price'] == 900
    assert after['ema_fast'] > before['ema_fast'] and not after['stale']


def test_extended_prints_never_hide_missing_regular_coverage():
    now = _et('2025-03-10T20:31')
    candles = _make_candles('2025-02-03', '2025-03-10')
    partial = [row for row in candles if row['datetime'] != _ms(_et('2025-03-10T14:30'))]
    row, = scan_watchlist_technicals(['VST'], now, schwab_client=_Schwab(partial),
                                    allow_yfinance_fallback=False)['symbols']
    assert row['bar_close_at'] == '2025-03-10T20:00:00-04:00'
    assert row['stale'] and row['error'] == 'STALE_BARS' and row['trend'] == 'UNAVAILABLE'


def _schwab_daily_candles(start, end):
    result = []
    for i, day in enumerate(NYSE.schedule(start, end).index):
        close = 100.0 + i * .25
        result.append(dict(datetime=_ms(day.tz_localize(UTC)), open=close, high=close + .1,
                           low=close - .1, close=close))
    return result


def test_schwab_daily_180d_precedes_yahoo_and_excludes_open_daily_bar():
    now = _et('2025-01-06T12:31')
    daily = _schwab_daily_candles('2024-07-10', '2025-01-06')
    daily[-1].update(open=900, high=910, low=890, close=900)
    market = _Schwab([], daily=daily)
    fetched = []
    row, = scan_watchlist_technicals(['VST'], now, schwab_client=market,
                                    yf_fetcher=lambda *_a, **_k: fetched.append('unexpected'))['symbols']
    assert [call[0] for call in market.calls] == ['quotes', '30m', '5m', '1d'] and not fetched
    assert market.calls[-1][-1] == dict(start_datetime=now.astimezone(UTC) - timedelta(days=180),
                                        end_datetime=now.astimezone(UTC), need_extended_hours_data=False)
    assert row['bar_timeframe'] == '1D' and row['data_source'] == 'schwab'
    assert row['bar_close_at'] == '2025-01-03T16:00:00-05:00' and row['last_price'] < 150
    assert row['trend'] == 'BULL_ALIGNED' and not row['stale']


def _yf_frame(start, end, *, interval):
    points = []
    for day, hours in NYSE.schedule(start, end, start='pre', end='post').iterrows():
        if interval == '1d':
            points.append(day.tz_localize(TZ_ET))
            continue
        for a, b in zip(('pre', 'market_open', 'market_close'), ('market_open', 'market_close', 'post')):
            points.extend(pd.date_range(hours[a], hours[b], freq='h', inclusive='left'))
    values = [100 + i * .1 for i in range(len(points))]
    return pd.DataFrame(dict(Open=values, High=[v + .2 for v in values], Low=[v - .2 for v in values], Close=values),
                        index=pd.DatetimeIndex(points))


def test_yahoo_hourly_off_session_and_half_hour_clipped_buckets():
    now = _et('2025-03-10T12:15')
    frame = _yf_frame('2025-01-15', '2025-03-10', interval='60m')
    frame.loc[_et('2025-03-10T11:30'), :] = [9999, 10000, 9998, 9999]
    calls = []

    def fetch(symbol, **kwargs):
        calls.append((symbol, kwargs))
        return frame

    row, = scan_watchlist_technicals(['TSLA'], now, yf_fetcher=fetch)['symbols']
    assert len(calls) == 1
    symbol, kwargs = calls[0]
    assert symbol == 'TSLA' and kwargs['prepost'] and kwargs['interval'] == '60m'
    assert kwargs['end'] - kwargs['start'] == timedelta(days=60, minutes=-1)
    assert row['last_price'] < 200 and row['ema_fast'] < 200
    assert row['trend'] == 'BULL_ALIGNED' and row['bar_timeframe'] == '4H'
    assert row['bar_close_at'] == '2025-03-10T12:00:00-04:00'


def test_yahoo_daily_fallback_excludes_unclosed_session():
    now = _et('2025-03-10T12:31')
    calls = []

    def fetch(symbol, **kwargs):
        calls.append(kwargs)
        return (_yf_frame('2024-12-10', '2025-03-10', interval='1d')
                if kwargs['interval'] == '1d' else pd.DataFrame())

    row, = scan_watchlist_technicals(['TSLA'], now, yf_fetcher=fetch)['symbols']
    assert [(c['interval'], c['prepost']) for c in calls] == [('60m', True), ('1d', False)]
    assert row['data_source'] == 'yfinance' and row['bar_timeframe'] == '1D'
    assert row['bar_close_at'] == '2025-03-07T16:00:00-05:00'
    assert row['day_change_pct'] > 0 and not row['stale']


@pytest.mark.parametrize('response', [_Response(403), _Response(429), _Response(503, 'Verify you are human')])
def test_no_alternate_frequency_or_provider_after_access_block(response):
    market = _Schwab(response)
    fetched = []
    result = scan_watchlist_technicals(['TSLA', 'NVDA'], _et('2025-03-10T12:31'), schwab_client=market,
                                      yf_fetcher=lambda *_a, **_k: fetched.append('unexpected'))
    assert [c[0] for c in market.calls] == ['quotes', '30m'] and not fetched
    assert all(row['error'] == 'ACCESS_BLOCKED' for row in result['symbols'])
    assert result['access_block']['source'] == 'schwab'
    assert result['access_block']['status_code'] == response.status_code


def test_yahoo_challenge_prevents_daily_fallback_and_remaining_symbols():
    calls = []

    def fetch(symbol, **kwargs):
        calls.append((symbol, kwargs['interval']))
        raise RuntimeError('CAPTCHA verification required')

    result = scan_watchlist_technicals(['NVDA', 'TSLA'], _et('2025-03-10T12:31'), yf_fetcher=fetch)
    assert calls == [('NVDA', '60m')]
    assert all(row['error'] == 'ACCESS_BLOCKED' for row in result['symbols'])


@pytest.mark.parametrize(('header', 'deadline'), [
    ('120', '2025-03-10T16:33:07+00:00'),
    ('Mon, 10 Mar 2025 16:48:00 GMT', '2025-03-10T16:48:00+00:00'),
    ('sensitive-not-a-deadline', None),
])
def test_schwab_rate_limit_reports_only_sanitized_metadata_and_stops(monkeypatch, header, deadline):
    ticks = iter((100.0, 107.0))
    monkeypatch.setattr(tech_scanner, 'monotonic', lambda: next(ticks))
    response = _Response(429, 'hidden body', headers={'rEtRy-AfTeR': header, 'Authorization': 'sensitive'})
    market = _Schwab(response)
    fetched = []
    result = scan_watchlist_technicals(['AMD', 'NVDA'], _et('2025-03-10T12:31'), schwab_client=market,
                                      yf_fetcher=lambda *_a, **_k: fetched.append('unexpected'))
    assert result['access_block'] == dict(source='schwab', reason='RATE_LIMITED', status_code=429,
                                          retry_after_at=deadline)
    assert [c[0] for c in market.calls] == ['quotes', '30m'] and not fetched
    assert 'sensitive' not in json.dumps(result) and 'hidden body' not in json.dumps(result)


def test_challenge_with_rate_limit_status_never_suggests_scheduled_retry():
    response = _Response(429, headers={'CF-Mitigated': 'challenge', 'Retry-After': '60'})
    market = _Schwab(response)
    result = scan_watchlist_technicals(['AMD'], _et('2025-03-10T12:31'), schwab_client=market,
                                      allow_yfinance_fallback=False)
    assert result['access_block'] == dict(source='schwab', reason='CHALLENGE', status_code=429,
                                          retry_after_at=None)


def test_predecoded_denial_stops_before_history_or_other_provider():
    market = _Schwab([], quotes={'errors': [{'code': 403, 'message': 'Access denied'}]})
    fetched = []
    result = scan_watchlist_technicals(['AMD'], _et('2025-03-10T12:31'), schwab_client=market,
                                      yf_fetcher=lambda *_a, **_k: fetched.append('unexpected'))
    assert result['access_block'] == dict(source='schwab', reason='ACCESS_BLOCKED', status_code=403,
                                          retry_after_at=None)
    assert market.calls == [('quotes', ['AMD'])] and not fetched


def test_yahoo_block_not_masked_by_partial_data_or_prior_valid_symbol():
    now = _et('2025-03-10T12:15')
    full = _yf_frame('2025-01-15', '2025-03-10', interval='60m')
    stale = full[full.index < _et('2025-03-10T08:00')]
    calls = []

    def fetch(symbol, **kwargs):
        calls.append((symbol, kwargs['interval']))
        if symbol == 'AMD':
            return full
        if kwargs['interval'] == '60m':
            return stale
        cause = RuntimeError('hidden provider body')
        cause.response = _Response(429, headers={'Retry-After': 'Mon, 10 Mar 2025 16:48:00 GMT'})
        raise ValueError('history adapter failed') from cause

    result = scan_watchlist_technicals(['AMD', 'TSLA', 'NVDA'], now, yf_fetcher=fetch,
                                      prev_snapshot={'symbols': [dict(symbol='AMD', trend='BEAR_ALIGNED')]})
    assert calls == [('AMD', '60m'), ('TSLA', '60m'), ('TSLA', '1d')]
    assert result['access_block'] == dict(source='yfinance', reason='RATE_LIMITED', status_code=429,
                                          retry_after_at='2025-03-10T16:48:00+00:00')
    good, retained, skipped = result['symbols']
    assert good['trend'] == 'BULL_ALIGNED'
    assert retained['ema_fast'] is not None and retained['error'] == 'ACCESS_BLOCKED' and retained['stale']
    assert skipped['error'] == 'ACCESS_BLOCKED' and skipped['last_price'] is None
    assert result['trend_changes'] == EMPTY_CHANGES


def test_optional_yahoo_429_keeps_schwab_data_and_never_retries():
    now = _et('2025-03-10T12:31')
    candles = _make_candles('2025-02-03', '2025-03-10')
    calls = []

    class MixedSchwab(_Schwab):
        def get_price_history_every_thirty_minutes(self, symbol, **kwargs):
            calls.append(('schwab', symbol, '30m'))
            return {'candles': candles if symbol == 'AMD' else []}

        def get_price_history_every_five_minutes(self, symbol, **kwargs):
            calls.append(('schwab', symbol, '5m'))
            return {'candles': []}

        def get_price_history_every_day(self, symbol, **kwargs):
            calls.append(('schwab', symbol, '1d'))
            return {'candles': []}

    def fetch(symbol, **kwargs):
        calls.append(('yfinance', symbol, kwargs['interval']))
        cause = RuntimeError('hidden provider body')
        cause.response = _Response(429, headers={'Retry-After': 'Mon, 10 Mar 2025 16:48:00 GMT'})
        raise cause

    result = scan_watchlist_technicals(['TSLA', 'AMD', 'NVDA'], now, schwab_client=MixedSchwab([]),
                                      yf_fetcher=fetch,
                                      prev_snapshot={'symbols': [dict(symbol='AMD', trend='BEAR_ALIGNED')]})
    assert calls == [('schwab', 'TSLA', '30m'), ('schwab', 'TSLA', '5m'), ('schwab', 'TSLA', '1d'),
                     ('schwab', 'AMD', '30m'), ('schwab', 'NVDA', '30m'), ('schwab', 'NVDA', '5m'),
                     ('schwab', 'NVDA', '1d'), ('yfinance', 'TSLA', '60m')]
    assert result['access_block'] is None
    assert result['optional_access_block'] == dict(source='yfinance', reason='RATE_LIMITED', status_code=429,
                                                   retry_after_at='2025-03-10T16:48:00+00:00')
    failed, healthy, skipped = result['symbols']
    assert healthy['trend'] == 'BULL_ALIGNED' and healthy['data_source'] == 'schwab' and not healthy['stale']
    assert failed['error'] == skipped['error'] == 'OPTIONAL_SOURCE_BLOCKED'
    assert result['trend_changes'] == dict(added_bull=['AMD'], added_bear=[], exited_bull=[], exited_bear=['AMD'])


@pytest.mark.parametrize('transport_raises', [False, True])
def test_yfinance_sdk_cannot_retry_or_hide_transport_denial(monkeypatch, transport_raises):
    import curl_cffi.requests
    import yfinance

    called = []

    def request(self, method, url, **kwargs):
        called.append((method, url, kwargs['allow_redirects']))
        response = _Response(403, 'hidden provider credentials')
        if transport_raises:
            exc = RuntimeError('hidden transport credentials')
            exc.response = response
            raise exc
        return response

    def ticker(_symbol, *, session):
        def history(**kwargs):
            # Simulate the SDK translating a transport block to empty data,
            # including an attempt to retry with another method.
            for endpoint in ('initial', 'alternate'):
                try:
                    session.request('GET', endpoint, allow_redirects=True)
                except RuntimeError:
                    pass
            return pd.DataFrame()
        return SimpleNamespace(history=history)

    monkeypatch.setattr(curl_cffi.requests.Session, 'request', request)
    monkeypatch.setattr(yfinance, 'Ticker', ticker)
    result = scan_watchlist_technicals(['AMD', 'NVDA'], _et('2025-03-10T12:31'))
    assert called == [('GET', 'initial', False)]
    assert result['access_block'] == dict(source='yfinance', reason='ACCESS_BLOCKED', status_code=403,
                                          retry_after_at=None)
    assert 'credentials' not in json.dumps(result)


def test_only_confirmed_same_timeframe_transitions():
    def snapshot(values):
        return {'symbols': [dict(symbol=sym, trend=trend, bar_timeframe=tf, stale=stale)
                            for sym, trend, tf, stale in values]}

    before = snapshot([('NVDA', 'BULL_ALIGNED', '4H', False), ('AMD', 'BEAR_ALIGNED', '4H', False),
                       ('CRCL', 'BEAR_ALIGNED', '4H', True), ('COIN', 'BULL_ALIGNED', '4H', False)])
    after = snapshot([('NVDA', 'BEAR_ALIGNED', '4H', False), ('AMD', 'NEUTRAL', '4H', False),
                      ('CRCL', 'BULL_ALIGNED', '4H', False), ('COIN', 'BEAR_ALIGNED', '1D', False),
                      ('TSLA', 'BULL_ALIGNED', '4H', False)])
    assert diff_trend_changes(before, after) == dict(added_bull=[], added_bear=['NVDA'], exited_bull=['NVDA'],
                                                    exited_bear=['AMD'])


def test_config_bounds_normalization_and_persistence(tmp_path):
    base = tmp_path / 'worker.yaml'
    assert not load_ai_event_config(base).radar.enabled
    assert load_ai_event_config(base).radar.watchlist_symbols == DEFAULT_RADAR_SYMBOLS
    base.write_text('radar:\n  enabled: true\n  intraday_interval_minutes: 240\n'
                    'web_search:\n  timeout_seconds: 180\n  calls_per_day: 200\n')
    state_dir = tmp_path / 'state'
    cfg = save_ai_event_settings(base, {'watchlist_symbols': (' msft ', 'nvda', 'MSFT', 'brk.b'),
                                       'tech_interval_active_minutes': 1, 'notify_major_risk': False},
                                 tmp_path, state_dir=state_dir)
    assert load_ai_event_config(base, state_dir=state_dir) == cfg
    assert public_settings(cfg)['watchlist_symbols'] == ('MSFT', 'NVDA', 'BRK.B')
    assert yaml.safe_load((state_dir / 'ai_event_settings.yaml').read_text())['watchlist_symbols'] == ['MSFT', 'NVDA', 'BRK.B']
    for key, value in [('watchlist_symbols', []), ('watchlist_symbols', ['A'] * 41),
                       ('watchlist_symbols', ['A', 'A@B']), ('watchlist_symbols', ['ϹOIN']),
                       ('watchlist_symbols', ['NIO', True]), ('watchlist_symbols', 'NVDA'),
                       ('intraday_interval_minutes', 4), ('intraday_interval_minutes', 241),
                       ('tech_interval_active_minutes', 121), ('notify_major_risk', 0)]:
        with pytest.raises(ValueError):
            save_ai_event_settings(base, {key: value}, tmp_path, state_dir=state_dir)
    assert load_ai_event_config(base, state_dir=state_dir) == cfg
    actual = load_ai_event_config()
    assert actual.radar.enabled and actual.radar.watchlist_symbols == DEFAULT_RADAR_SYMBOLS
    assert not actual.radar.allow_yfinance_fallback and RadarConfig().allow_yfinance_fallback
    assert (actual.web_search.timeout_seconds, actual.web_search.calls_per_hour, actual.web_search.calls_per_day) == (120, 12, 96)
