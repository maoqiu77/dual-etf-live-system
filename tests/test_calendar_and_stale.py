from datetime import date, datetime, timedelta
from unittest.mock import Mock
import pytest
import pandas as pd
import numpy as np
from dual_etf_live import calendar_utils as cal, market_data as md, cli
from dual_etf_live.config import AppConfig, PortfolioConfig, DataConfig, NotificationConfig
from . import frames,bundle


def local(day,hour):
    return datetime.fromisoformat(day).replace(hour=hour,tzinfo=cal.TZ_BJT).astimezone(cal.TZ_UTC)


@pytest.mark.parametrize('day',['2026-11-26','2026-07-03','2026-12-25','2026-05-25','2026-12-12','2026-01-01'])
def test_holiday_pre_open_silence(day):
    decision = cal.evaluate_schedule('pre_open_alert', local(day,21))
    assert not decision.should_run and decision.is_market_holiday_or_weekend


@pytest.mark.parametrize('day',['2026-07-04','2026-12-26','2026-12-13','2026-05-25'])
def test_consecutive_closed_days_digest_silent(day):
    digest = cal.evaluate_schedule('morning_digest', local(day, 11))
    assert not digest.should_run and digest.is_market_holiday_or_weekend


@pytest.mark.parametrize('fri,execution,opening,window',[
    ('2026-12-11','2026-12-14','22:30','22:31–22:33'),
    ('2026-05-22','2026-05-26','21:30','21:31–21:33'),
    ('2026-03-06','2026-03-09','21:30','21:31–21:33')])
def test_friday_to_next_session(fri,execution,opening,window):
    a = cal.evaluate_schedule('morning_digest',local(fri,11)+timedelta(days=1))
    b = cal.evaluate_schedule('pre_open_alert',local(execution,21))
    assert a.should_run and b.should_run and a.expected_signal_date==b.expected_signal_date==date.fromisoformat(fri)
    assert a.execution_window==b.execution_window and a.execution_window.execution_date.isoformat()==execution
    assert a.execution_window.open_bjt_str==opening
    assert a.execution_window.recommended_window_bjt_str==window


@pytest.mark.parametrize('reopen,expected_signal', [
    ('2026-12-14', '2026-12-11'),  # Normal Monday after weekend
    ('2026-05-26', '2026-05-22'),  # Tuesday after Memorial Day Monday
    ('2026-11-27', '2026-11-25'),  # Friday after Thanksgiving Thursday
    ('2026-01-02', '2025-12-31'),  # Friday after New Year's Day Thursday
    ('2026-12-28', '2026-12-24'),  # Monday after Christmas Friday
    ('2025-12-26', '2025-12-24'),  # Friday after Christmas Thursday
])
def test_reopen_morning_digest_recaps_last_close(reopen, expected_signal):
    digest = cal.evaluate_schedule('morning_digest', local(reopen, 11))
    assert digest.should_run and not digest.is_market_holiday_or_weekend
    assert digest.expected_signal_date == date.fromisoformat(expected_signal)
    assert digest.execution_window.execution_date == date.fromisoformat(reopen)


def test_early_close_and_buffer():
    now = datetime(2026,11,27,18,14,tzinfo=cal.TZ_UTC)
    assert cal.last_closed_nyse_session(now)==date(2026,11,25)
    assert cal.last_closed_nyse_session(now+timedelta(minutes=1))==date(2026,11,27)


@pytest.mark.parametrize('symbol',['SPY','QQQ','^VIX','GLD'])
def test_block_stale_critical_close(symbol):
    f = frames()
    f[symbol] = f[symbol].iloc[:-1]
    sleeps = []
    with pytest.raises(md.StaleMarketDataError) as err:
        md.fetch_live_market_data(date(2026,12,11),DataConfig(),fetcher=lambda s,*_:f[s],sleep_fn=sleeps.append)
    assert sleeps==[2.,4.,8.] and symbol in err.value.stale_details


def test_retry_recovery_and_lagged_irx():
    f = frames()
    f['^IRX'].iloc[-3:,0] = [-2.,5.,np.nan]
    attempts = []
    def get(s,*_):
        if s=='SPY':
            attempts.append(s)
            if len(attempts)==1:
                raise TimeoutError
            if len(attempts)==2:
                return f[s].iloc[:-1]
        return f[s]
    waits = []
    data = md.fetch_live_market_data(date(2026,12,11),DataConfig(),fetcher=get,sleep_fn=waits.append)
    assert waits==[2.,4.] and data.rf_daily.iloc[-2]==0. and data.rf_daily.iloc[-1]==.05/252
    assert data.irx_pct.iloc[-1]==5.


def test_unadjusted_quote_and_exclusive_end(monkeypatch):
    ticker = Mock()
    ticker.history.return_value = pd.DataFrame({'Open':[9.,11.], 'Close':[10.,12.], 'High':[11.,13.],
        'Low':[8.,9.],'Adj Close':[5.,6.]},index=pd.date_range('2026-12-10',periods=2,tz=cal.TZ_ET))
    monkeypatch.setattr(md.yf,'Ticker',lambda _:ticker)
    df = md._fetch_single_ticker_yf('SPY',date(2026,1,1),date(2026,12,10))
    assert len(df)==1 and df.raw_close.iloc[0]==10 and df.adj_high.iloc[0]==5.5
    assert ticker.history.call_args.kwargs['auto_adjust'] is False
    assert ticker.history.call_args.kwargs['end']=='2026-12-11'


@pytest.fixture
def app(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz):
            return local('2026-12-14',21).astimezone(tz)
    monkeypatch.setattr(cli,'datetime',Clock)
    sender = Mock(return_value=[Mock(success=True)])
    monkeypatch.setattr(cli,'dispatch_notifications',sender)
    fetch = Mock()
    monkeypatch.setattr(cli,'fetch_live_market_data',fetch)
    def configure(actual=None):
        cfg = AppConfig(PortfolioConfig(30000.),actual_shares=actual,notifications=NotificationConfig('https://example.invalid'))
        monkeypatch.setattr(cli,'load_config',lambda _:cfg)
    configure()
    return sender,fetch,configure


def test_stale_only_alert(app):
    send,fetch,_ = app
    fetch.side_effect = md.StaleMarketDataError(date(2026,12,11),{'QQQ':'实际 2026-12-10'})
    assert cli.main(['--mode','pre_open_alert'])==1
    send.assert_called_once()
    cards = send.call_args.args[0]
    assert '切勿盲目下单' in cards.title and 'BUY' not in str(cards)
    assert '2026-12-10' in str(cards)


def test_pre_open_silence_trade_and_preview(app):
    send,fetch,configure = app
    fetch.return_value = bundle()
    args = ['--mode','pre_open_alert']
    assert cli.main(args)==0
    send.assert_not_called()
    configure({'SPY':0})
    assert cli.main(args+['--dry-run'])==0
    send.assert_not_called()
    assert cli.main(args)==0
    send.assert_called_once()
    assert '买入 SPY' in str(send.call_args.args[0])


def test_holiday_and_replay_guard(app, monkeypatch):
    send,fetch,_ = app
    monkeypatch.setattr(cli.datetime, 'now', staticmethod(lambda tz: local('2026-05-25', 11).astimezone(tz)))
    assert cli.main([])==0  # Memorial Day Monday
    assert cli.main(['--as-of','2025-04-08','--force'])==2
    fetch.assert_not_called()
    send.assert_not_called()


def test_invalid_prices_and_history():
    f = frames()
    with pytest.raises(md.StaleMarketDataError):
        md.build_market_data_bundle({s:x.tail(299) for s,x in f.items()})
    f['SHY'].iloc[-1,f['SHY'].columns.get_loc('raw_close')]=0.
    with pytest.raises(md.StaleMarketDataError):
        md.build_market_data_bundle(f)


@pytest.mark.parametrize('day,hour,price,split,ok', [
    ('2026-12-22',16,10,0,True), ('2026-11-27',13,10,0,True),
    ('2026-12-22',40,10,0,False), ('2026-12-22',15.5,10,0,False),
    ('2026-12-22',16,12,0,False), ('2026-12-22',16,10,2,False)])
def test_verified_close(monkeypatch, day, hour, price, split, ok):
    ts = pd.Timestamp(day, tz=cal.TZ_ET)
    end = ts.date()
    ticker = Mock()
    ticker.history.return_value = pd.DataFrame({'Open':[10,10], 'High':[11,11], 'Low':[9,9],
        'Close':[10,np.nan], 'Adj Close':[9,np.nan], 'Stock Splits':[0,split]},
        index=[pd.Timestamp(cal.prev_nyse_session_before(end), tz=cal.TZ_ET), ts])
    stamp = ts + timedelta(hours=hour)
    ticker.history_metadata = dict(regularMarketPrice=price, regularMarketTime=stamp.timestamp() if hour==13 else stamp)
    monkeypatch.setattr(md.yf,'Ticker',lambda _:ticker)
    frame = md._fetch_single_ticker_yf('SPY',end-timedelta(days=7),end)
    assert (frame.index[-1].date()==end) == ok
    if ok:
        assert frame.adj_close.iloc[-1] == 9 and frame.raw_close.iloc[-1] == 10
        assert frame.adj_high.iloc[-1] == pytest.approx(9.9)
    else:
        assert frame.attrs['dropped_actions'][end] == (0,split,0)


@pytest.mark.parametrize('case',['normal','dividend','anchor','gap','invalid','missing','split'])
def test_daily_recovery(case):
    f = frames()
    end = date(2026,12,11)
    symbol = 'SPY'
    frame = f[symbol] = f[symbol].iloc[:(-4 if case=='gap' else -1)].copy()
    frame['adj_close'] = frame.raw_close*.9
    raw = frame.raw_close.iloc[-1]
    div = 1 if case=='dividend' else 0
    frame.attrs['dropped_actions'] = {end:(div,2 if case=='split' else 0,0)}
    bars = {frame.index[-1].date():(100,110,90,105 if case=='anchor' else 100)}
    if case!='missing':
        bars[end] = (100,101,99,110 if case=='invalid' else 100)
    fallback = Mock(return_value=bars)
    def run():
        return md.fetch_live_market_data(end,DataConfig(),fetcher=lambda s,*_:f[s],sleep_fn=lambda _:None,
                                         fallback_ohlc_fetcher=fallback)
    if case in ('normal','dividend'):
        result = run()
        assert result.adj_close.SPY.iloc[-1] == pytest.approx(90/(1-div/raw))
        fallback.assert_called_once()
    else:
        with pytest.raises(md.StaleMarketDataError):
            run()
        if case == 'gap':
            fallback.assert_not_called()


def test_yahoo_metadata_mapping_and_rounded_low(monkeypatch):
    from types import MappingProxyType
    ticker = Mock()
    end = date(2026,12,22)
    ticker.history_metadata = MappingProxyType(dict(regularMarketPrice=10., regularMarketTime=cal.get_session_close_utc(end)))
    ticker.history.return_value = pd.DataFrame({'Open':[10.5], 'High':[11.], 'Low':[10.000003],
        'Close':[np.nan], 'Adj Close':[np.nan]}, index=[pd.Timestamp(end, tz=cal.TZ_ET)])
    monkeypatch.setattr(md.yf,'Ticker',lambda _:ticker)
    frame = md._fetch_single_ticker_yf('SPY',end-timedelta(days=7),end)
    assert frame.raw_low.iloc[-1] == frame.raw_close.iloc[-1] == frame.adj_low.iloc[-1] == 10.


@pytest.mark.parametrize('case', ['vix', 'vix_anchor', 'vix_invalid', 'irx'])
def test_index_daily_recovery(case):
    f = frames()
    end = date(2026, 12, 11)
    symbol = '^IRX' if case == 'irx' else '^VIX'
    frame = f[symbol] = f[symbol].iloc[:-1]
    fallback = Mock(return_value={frame.index[-1].date(): (16, 17, 15.5, 17 if case == 'vix_anchor' else 16),
                                  end: (17.5, 18.22, 17.08, 19 if case == 'vix_invalid' else 17.35)})
    if case == 'irx':
        assert not md._try_patch_frames_with_fallback(f, {symbol: 'stale'}, end, fallback)
        fallback.assert_not_called()
        return

    def run():
        return md.fetch_live_market_data(end, DataConfig(max_retries=0), fetcher=lambda s,*_: f[s],
                                         fallback_ohlc_fetcher=fallback)
    if case == 'vix':
        assert run().vix.iloc[-1] == pytest.approx(17.35)
    else:
        with pytest.raises(md.StaleMarketDataError, match='VIX'):
            run()
    fallback.assert_called_once()


def test_cboe_csv_parser_and_fallback():
    text = ''' date ,open,HIGH,low,CLOSE
12/09/2026,16,17,15,16
12/10/2026,16,17,15,17.01
2026-12-11,17,18,16,17.35
12/12/2026,16,17,15,16
bad,16,17,15,16
12/11/2026,16,17,15,NaN
12/11/2026,16,17,-1,16
12/11/2026,16,17,15,19
12/11/2026,16,17,15,bad'''
    start, end = date(2026,12,10), date(2026,12,11)
    expected = {start: (16,17.01,15,17.01), end: (17,18,16,17.35)}
    assert md.parse_cboe_daily_ohlc_csv(text, start_date=start, end_date=end) == expected
    session = Mock()
    ok = Mock(status_code=200, text=text)
    session.get.side_effect = [ok, ok, Mock(status_code=500), TimeoutError]
    fetch = md.make_cboe_index_fallback(session=session)
    assert fetch('SPY', start, end) == fetch('^IRX', start, end) == {}
    session.get.assert_not_called()
    assert fetch('^VIX', start, end) == fetch('^VIX3M', start, end) == expected
    assert fetch('^VIX', start, end) == fetch('^VIX', start, end) == {}


def test_compose_ohlc_fallbacks():
    start, end = date(2026,12,10), date(2026,12,11)
    bar = (16,17,15,16)
    full = {start: bar, end: bar}
    assert md.compose_ohlc_fallbacks(None) is None
    for result in (TimeoutError(), {}, {start: bar}, {end: bar}, full):
        first, second = Mock(side_effect=[result]), Mock(return_value=full)
        assert md.compose_ohlc_fallbacks(first, None, second)('^VIX', start, end) == full
        first.assert_called_once()
        assert second.call_count == int(result != full)


def test_fetch_clears_yf_cache_before_retries(monkeypatch):
    f = frames()
    clear = Mock()
    monkeypatch.setattr(md, '_clear_yf_cache', clear)
    calls = []
    def get(s, *_):
        if s == '^VIX':
            calls.append(clear.call_count)
            if len(calls) < 4:
                return f[s].iloc[:-1]
        return f[s]
    monkeypatch.setattr(md, '_fetch_single_ticker_yf', get)
    md.fetch_live_market_data(date(2026,12,11), DataConfig(), sleep_fn=lambda _: None)
    assert calls == [1,2,3,4]
