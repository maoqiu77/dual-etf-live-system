from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import stat

import pytest

from dual_etf_live import schwab_cli, schwab_readonly as sr


def test_load_schwab_config_and_secret_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        'SCHWAB_APP_KEY',
        'SCHWAB_APP_SECRET',
        'SCHWAB_CALLBACK_URL',
        'SCHWAB_TOKEN_PATH',
        'SCHWAB_ACCOUNT_HASH',
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / '.env'
    env_file.write_text(
        'SCHWAB_APP_KEY=super_secret_key_12345\n'
        'SCHWAB_APP_SECRET=super_secret_val_67890\n'
        'SCHWAB_CALLBACK_URL=https://127.0.0.1:8182\n'
        f'SCHWAB_TOKEN_PATH={tmp_path / ".schwab" / "token.json"}\n'
        'SCHWAB_ACCOUNT_HASH=ABCDEF1234567890HASH\n',
        encoding='utf-8',
    )

    cfg = sr.load_schwab_config(env_file)
    assert cfg.app_key == 'super_secret_key_12345'
    assert cfg.app_secret == 'super_secret_val_67890'
    assert cfg.callback_url == 'https://127.0.0.1:8182'
    assert cfg.account_hash == 'ABCDEF1234567890HASH'

    rep = repr(cfg)
    assert 'super_secret_key_12345' not in rep
    assert 'super_secret_val_67890' not in rep
    assert 'ABCDEF1234567890HASH' not in rep
    assert '***' in rep


def test_load_schwab_config_rejects_non_https_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ('SCHWAB_APP_KEY', 'SCHWAB_APP_SECRET', 'SCHWAB_CALLBACK_URL'):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / '.env'
    env_file.write_text(
        'SCHWAB_APP_KEY=k\n'
        'SCHWAB_APP_SECRET=s\n'
        'SCHWAB_CALLBACK_URL=http://127.0.0.1:8182\n',
        encoding='utf-8',
    )
    with pytest.raises(sr.SchwabReadOnlyError, match='HTTPS'):
        sr.load_schwab_config(env_file)


def test_secure_token_write_and_health_thresholds(tmp_path: Path) -> None:
    token_path = tmp_path / '.schwab' / 'token.json'
    created = 1_700_000_000
    sr.write_token_securely(
        token_path,
        {'creation_timestamp': created, 'token': {'access_token': 'secret_tok'}},
    )

    assert token_path.exists()
    file_mode = stat.S_IMODE(os.stat(token_path).st_mode)
    dir_mode = stat.S_IMODE(os.stat(token_path.parent).st_mode)
    assert file_mode == 0o600
    assert dir_mode == 0o700

    # Day 1 -> OK
    h_ok = sr.read_token_health(token_path, now_ts=created + 86400, warn_hours=48)
    assert h_ok.status == 'OK'
    assert h_ok.remaining_seconds == 6 * 86400

    # Day 6 -> WARNING (24h left <= 48h)
    h_warn = sr.read_token_health(token_path, now_ts=created + 6 * 86400, warn_hours=48)
    assert h_warn.status == 'WARNING'
    assert h_warn.remaining_seconds == 86400

    # Day 7 + 10s -> EXPIRED
    h_exp = sr.read_token_health(token_path, now_ts=created + 7 * 86400 + 10, warn_hours=48)
    assert h_exp.status == 'EXPIRED'
    assert h_exp.remaining_seconds == -10


def test_parse_cash_and_margin_accounts_and_positions() -> None:
    cash_payload = {
        'securitiesAccount': {
            'type': 'CASH',
            'accountNumber': '12345678',
            'isDayTrader': False,
            'roundTrips': 0,
            'currentBalances': {
                'liquidationValue': 20500.0,
                'cashBalance': 8500.0,
                'cashAvailableForTrading': 8500.0,
                'unsettledCash': 1500.0,
            },
            'positions': [
                {
                    'longQuantity': 10.0,
                    'shortQuantity': 0.0,
                    'averagePrice': 580.0,
                    'marketValue': 6000.0,
                    'instrument': {'symbol': 'SPY', 'assetType': 'ETF'},
                },
                {
                    'longQuantity': 5.0,
                    'shortQuantity': 0.0,
                    'averagePrice': 220.0,
                    'marketValue': 1200.0,
                    'instrument': {'symbol': 'AAPL', 'assetType': 'EQUITY'},
                },
            ],
        }
    }
    snap = sr.parse_account_snapshot(cash_payload, 'HASH_CASH_0001')
    assert snap.account_type == 'CASH'
    assert snap.account_number_masked == '****5678'
    assert snap.settled_funds == pytest.approx(7000.0)
    assert snap.settled_funds_source == '估算(cashBalance - |unsettledCash|)'
    assert snap.strategy_shares == {'SPY': 10}
    assert [p.symbol for p in snap.other_positions] == ['AAPL']
    assert snap.fractional_strategy_positions == []

    margin_payload = {
        'securitiesAccount': {
            'type': 'MARGIN',
            'accountNumber': '99887766',
            'currentBalances': {
                'liquidationValue': 50000.0,
                'cashBalance': 12000.0,
                'availableFunds': 12000.0,
                'buyingPower': 24000.0,
                'buyingPowerNonMarginableTrade': 12000.0,
                'settledFunds': 12000.0,
            },
            'positions': [
                {
                    'longQuantity': 10.5,
                    'shortQuantity': 0.0,
                    'averagePrice': 500.0,
                    'marketValue': 5250.0,
                    'instrument': {'symbol': 'QQQ', 'assetType': 'ETF'},
                },
            ],
        }
    }
    m_snap = sr.parse_account_snapshot(margin_payload, 'HASH_MARGIN_0002')
    assert m_snap.account_type == 'MARGIN'
    assert m_snap.buying_power == pytest.approx(24000.0)
    assert m_snap.settled_funds == pytest.approx(12000.0)
    assert m_snap.settled_funds_source == 'currentBalances.settledFunds'
    assert [p.symbol for p in m_snap.fractional_strategy_positions] == ['QQQ']


def test_parse_quotes_computes_spread() -> None:
    payload = {
        'SPY': {
            'quote': {
                'bidPrice': 600.00,
                'askPrice': 600.06,
                'lastPrice': 600.03,
                'closePrice': 599.50,
                'bidSize': 10,
                'askSize': 12,
                'quoteTime': 1700000000000,
            }
        }
    }
    quotes = sr.parse_quotes(payload, ['SPY', 'QQQ'])
    assert len(quotes) == 1
    q = quotes[0]
    assert q.symbol == 'SPY'
    assert q.spread_usd == pytest.approx(0.06)
    assert q.spread_bps == pytest.approx(0.06 / 600.03 * 10000.0)


def test_cli_token_only_works_without_api_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ('SCHWAB_APP_KEY', 'SCHWAB_APP_SECRET', 'SCHWAB_TOKEN_PATH'):
        monkeypatch.delenv(key, raising=False)

    tok_path = tmp_path / 'token.json'
    tok_path.write_text(json.dumps({'creation_timestamp': 4_000_000_000, 'token': {}}), encoding='utf-8')
    env_file = tmp_path / '.env'
    env_file.write_text(f'SCHWAB_TOKEN_PATH={tok_path}\n', encoding='utf-8')

    rc = schwab_cli.main(['--env', str(env_file), '--token-only'])
    out = capsys.readouterr().out
    assert rc == 0
    assert '[OK]' in out


def test_readonly_module_contains_zero_order_mutation_calls() -> None:
    src = inspect.getsource(sr)
    for forbidden in ('place_order', 'replace_order', 'cancel_order'):
        assert forbidden not in src


def test_position_analytics_and_quotes():
    from unittest.mock import Mock
    client = Mock()
    client.get_account_numbers.return_value.status_code = 200
    client.get_account_numbers.return_value.json.return_value = [{'hashValue': 'another'}, {'hashValue': 'locked'}]
    client.get_account.return_value.status_code = 200
    client.get_account.return_value.json.return_value = {'securitiesAccount': {'positions': [
        dict(instrument=dict(symbol='A', assetType='EQUITY'), longQuantity=3, averagePrice=10,
             marketValue=33, longOpenProfitLoss=2),
        dict(instrument=dict(symbol='B', assetType='EQUITY'), longQuantity=.5, averageLongPrice=100, marketValue=45),
        dict(instrument=dict(symbol='C', assetType='EQUITY'), shortQuantity=2, averageShortPrice=40, marketValue=-70),
        dict(instrument=dict(symbol='D', assetType='OPTION', putCall='call', underlyingSymbol='spy'),
             longQuantity=1, averagePrice=2, marketValue=300),
    ]}}
    positions = sr.fetch_account_snapshot(client, configured_account_hash='locked').other_positions
    assert client.get_account.call_args.args == ('locked',)
    assert [p.open_pl for p in positions] == [2, -5, 10, 100]
    assert [p.mark_price for p in positions] == [11, 90, 35, 3]
    assert positions[2].open_pl_pct == 12.5
    assert (positions[3].underlying_symbol, positions[3].put_call, positions[3].cost_basis) == ('SPY', 'CALL', 200)
    client.get_quotes.return_value.status_code = 200
    client.get_quotes.return_value.json.return_value = {'A': {'assetSubType': 'ETF', 'quote': {'mark': 12},
                                                             'reference': {'description': 'Test Fund'}}}
    enriched = sr.enrich_positions_with_quotes(client, positions)
    assert (enriched[0].asset_sub_type, enriched[0].description, enriched[0].mark_price) == ('ETF', 'Test Fund', 11)
    from dataclasses import replace
    missing = replace(positions[0], mark_price=None, market_value=None)
    assert sr.enrich_positions_with_quotes(client, [missing])[0].mark_price == 12
    assert enriched[1:] == positions[1:]
    client.get_quotes.side_effect = IOError
    assert sr.enrich_positions_with_quotes(client, positions) == positions


def test_order_history():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock
    client = Mock()
    response = client.get_orders_for_account.return_value
    response.status_code = 200
    leg = dict(instruction='BUY', instrument=dict(symbol='AAPL', assetType='EQUITY'))
    response.json.return_value = [
        dict(orderId=12345678, quantity=4, filledQuantity=1, price=20, status='WORKING', orderLegCollection=[leg]),
        dict(status='FILLED', orderLegCollection=[leg], orderActivityCollection=[
            dict(executionLegs=[dict(price=10, quantity=3), dict(price=12, quantity=1)])]),
        dict(status='CANCELED', orderLegCollection=[dict(leg, instrument=dict(symbol='SPY', assetType='ETF'))]),
        dict(status='WORKING', quantity=1, orderLegCollection=[leg]),
    ]
    now = datetime.now(timezone.utc)
    first, second, third, fourth = sr.fetch_account_orders(client, 'locked', days=900, now_utc=now)
    assert client.get_orders_for_account.call_args.kwargs['from_entered_datetime'] == now - timedelta(days=360)
    assert first.order_id_masked == '****5678' and first.is_active and first.estimated_open_buy_usd == 60
    assert not second.is_active and second.avg_fill_price == 10.5
    assert third.is_strategy_managed and not third.is_active
    assert fourth.is_open_buy and fourth.estimated_open_buy_usd is None
    assert sr.parse_orders(None) == []


def test_transaction_history():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock
    client = Mock()
    response = client.get_transactions.return_value
    response.status_code = 200
    item = dict(instrument=dict(symbol='SPY', assetType='ETF'), amount=2, price=100)
    response.json.return_value = [
        dict(type='TRADE', netAmount=-201, transferItems=[dict(feeType='COMMISSION', cost=-1), item]),
        dict(type='TRADE', netAmount=110, transferItems=[dict(item, amount=-1)]),
        dict(type='DIVIDEND_OR_INTEREST', transferItems=[item], netAmount=5),
        dict(type='DIVIDEND_OR_INTEREST', netAmount=2), dict(type='ACH_RECEIPT', netAmount=100),
        dict(type='WIRE_OUT', netAmount=-10), dict(type='JOURNAL', netAmount=1),
    ]
    now = datetime.now(timezone.utc)
    rows = sr.fetch_account_transactions(client, 'locked', days=0, now_utc=now)
    assert client.get_transactions.call_args.kwargs['start_date'] == now - timedelta(days=1)
    assert [row.action for row in rows] == ['BUY', 'SELL', 'DIVIDEND', 'INTEREST', 'DEPOSIT', 'WITHDRAWAL', 'DEPOSIT']
    assert rows[0].fees == 1 and rows[0].price == 100
    assert all(t.is_strategy_managed for t in rows[:3]) and not any(t.is_strategy_managed for t in rows[3:])
    assert sr.parse_transactions({}) == []


def test_daily_prices_and_partial_failure():
    from datetime import date, datetime, timezone
    from unittest.mock import Mock
    ms = datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp()*1000
    candles = [dict(datetime=ms, close=10), dict(datetime=ms+29*3600000, close=11),
               dict(datetime=ms, close='nan'), dict(datetime=ms, close=-1)]
    response = Mock(status_code=200)
    response.json.return_value = dict(candles=candles)
    client = Mock()
    client.get_price_history_every_day.side_effect = [IOError, response]
    result = sr.fetch_daily_price_histories(client, ['BAD','A'])
    assert result == {'BAD': {}, 'A': {date(2026,1,5):10, date(2026,1,6):11}}
    assert client.get_price_history_every_day.call_args.kwargs['need_extended_hours_data'] is False


def test_extended_history_chunks():
    from unittest.mock import Mock
    from datetime import timedelta
    client = Mock()
    recent = Mock(status_code=200)
    older = Mock(status_code=200)
    row = dict(type='TRADE', activityId=1234, time='2025-01-01T00:00:00Z')
    recent.json.return_value = [row]
    older.json.return_value = [row, dict(row, activityId=5678)]
    client.get_transactions.side_effect = [recent, older, recent, IOError, IOError]
    result, limited = sr.fetch_account_transactions_range(client, 'locked', days=999)
    assert [tx.activity_id for tx in result] == ['1234', '5678'] and not limited
    one, two = client.get_transactions.call_args_list
    assert one.kwargs['start_date']-two.kwargs['start_date'] == timedelta(days=360)
    assert sr.fetch_account_transactions_range(client,'locked') == (result[:1], True)
    with pytest.raises(IOError):
        sr.fetch_account_transactions_range(client, 'locked')


def test_ohlc_fallback_lazy_and_validated():
    from datetime import date, datetime, timezone
    from unittest.mock import Mock
    day = date(2026,12,11)
    ms = datetime(2026,12,11,tzinfo=timezone.utc).timestamp()*1000
    bar = dict(datetime=ms, open=100, high=101, low=99, close=101.01)
    payload = dict(candles=[bar, dict(bar,high=98), dict(bar,close=103), dict(bar,low=None), dict(bar,open=-1)])
    expected = {day:(100,101.01,99,101.01)}
    assert sr.parse_daily_ohlc_history(payload) == expected
    factory = Mock()
    get = factory.return_value.get_price_history_every_day
    resp = Mock(status_code=200)
    resp.json.return_value = payload
    get.side_effect = [resp,resp,IOError]
    fetch = sr.make_schwab_ohlc_fallback(factory)
    factory.assert_not_called()
    assert fetch('SPY',day,day) == fetch('QQQ',day,day) == expected
    assert get.call_args.kwargs['need_extended_hours_data'] is False
    assert fetch('GLD',day,day) == {}
    factory.assert_called_once()
    fail = Mock(side_effect=ValueError)
    fetch = sr.make_schwab_ohlc_fallback(fail)
    assert fetch('SPY',day,day) == fetch('GLD',day,day) == {}
    fail.assert_called_once()


@pytest.mark.parametrize('failure', ['400', 'empty', 'missing_end', 'missing_anchor'])
def test_ohlc_fallback_macro_candidates(failure):
    from datetime import date, datetime, timezone
    from unittest.mock import Mock
    start, end = date(2026,12,10), date(2026,12,11)
    factory = Mock()
    fetch = sr.make_schwab_ohlc_fallback(factory)
    assert fetch('^IRX', start, end) == {}
    factory.assert_not_called()
    bars = [dict(datetime=datetime(2026,12,d,tzinfo=timezone.utc).timestamp()*1000,
                 open=16, high=18, low=15, close=17) for d in (10,11)]
    bad = Mock(status_code=400 if failure == '400' else 200)
    bad.json.return_value = {'candles': {'missing_end': bars[:1], 'missing_anchor': bars[1:]}.get(failure, [])}
    good = Mock(status_code=200)
    good.json.return_value = {'candles': bars}
    get = factory.return_value.get_price_history_every_day
    get.side_effect = [bad, good]
    assert set(fetch('^VIX', start, end)) == {start, end}
    assert [c.args[0] for c in get.call_args_list] == ['$VIX', '$VIX.X']
    factory.assert_called_once()
