from datetime import date, timedelta

import pytest

from dual_etf_live.portfolio_attribution import compute_external_attribution, _tx_et_date
from dual_etf_live.schwab_readonly import parse_account_snapshot, parse_transactions

TODAY = date(2026, 5, 15)


def day(age):
    return TODAY - timedelta(days=age)


def tx(age, qty, net, kind='TRADE', symbol='A', fee=0):
    items = [dict(instrument=dict(symbol=symbol, assetType='EQUITY'), amount=qty), dict(feeType='FEE', cost=-fee)]
    return dict(type=kind, tradeDate=day(age).isoformat(), transferItems=items, netAmount=net)


def run(qty, trades, prices, key='1m', asset='EQUITY', value=120):
    p = dict(instrument=dict(symbol='A', assetType=asset), longQuantity=max(qty, 0), shortQuantity=max(-qty, 0),
             marketValue=value, averagePrice=10)
    acct = parse_account_snapshot(dict(securitiesAccount=dict(positions=[p])), 'private')
    return compute_external_attribution(acct, acct.other_positions, parse_transactions(trades),
                                        {'A': {day(k): v for k, v in prices.items()}}, range_key=key, today_et=TODAY)


def test_add_and_dividend():
    data = run(10, [tx(3, 5, -51, fee=1), tx(2, 5, -55), tx(0, 0, 2, 'DIVIDEND_OR_INTEREST')],
               {3: 10, 2: 11, 1: 12, 0: 12}, 'inception')
    assert [r['daily_pnl'] for r in data['daily_series']] == [-1, 5, 10, 2]
    s = data['summary']
    assert s['period_pnl'] == 16 and s['fees_usd'] == 1 and s['dividend_usd'] == 2
    assert s['win_days'] == s['max_win_streak'] == 3 and s['loss_days'] == s['max_loss_streak'] == 1
    assert s['win_rate_pct'] == 75
    assert s['return_pct'] == pytest.approx(100*((50/51)*(110/105)*(120/110)*(122/120)-1))
    assert data['symbols'][0]['return_pct'] == pytest.approx(1600/106)


def test_closed_and_intraday_round_trip():
    trades = [tx(2, 10, -100), tx(1, -10, 95), tx(0, 1, -20, symbol='B'), tx(0, -1, 23, symbol='B')]
    acct = parse_account_snapshot(dict(securitiesAccount={}), 'private')
    data = compute_external_attribution(acct, [], parse_transactions(trades), {'A': {day(2): 10}, 'B': {TODAY: 50}}, today_et=TODAY)
    assert data['meta']['closed_symbol_count'] == 2
    assert data['summary']['period_pnl'] == -2
    assert [r['period_pnl'] for r in data['symbols']] == [3, -5]
    assert sum(r['contribution_pct'] for r in data['symbols']) == pytest.approx(-200/data['summary']['portfolio_avg_capital'])
    assert data['pnl_leaders']['top_losers'][0]['symbol'] == 'A'
    assert run(0, [tx(20,1,-10), tx(19,-1,13)], {20:11}, '1w')['symbols'] == []


def test_preexisting_and_ranges():
    prices = {40: 8, 10: 9, 5: 10, 4: 10, 0: 12}
    assert run(10, [], prices, '1w')['summary']['period_pnl'] == 30
    result = run(10, [], prices)
    assert result['summary']['period_pnl'] == 40 and result['summary']['flat_days'] == 1
    assert result['meta']['has_predated_positions']
    assert run(10, [tx(40,10,-75)], prices, 'inception')['summary']['period_pnl'] == 45
    short = run(-10, [], prices, value=-120)['symbols'][0]
    assert short['period_pnl'] == -40 and short['return_pct'] == -50


def test_options_and_transfer():
    option = run(1, [tx(10,1,-101)], {}, asset='OPTION')
    assert option['summary']['period_pnl'] == 19 and option['symbols'][0]['win_days'] is None
    assert option['daily_series'] == []
    assert run(1, [tx(10,1,-101)], {}, '1w', 'OPTION')['symbols'][0]['period_pnl'] is None
    result = run(10, [tx(1,10,0,'RECEIVE_AND_DELIVER')], {1:11, 0:12})
    assert result['meta']['has_transfers_or_splits'] and result['summary']['period_pnl'] == 10


def test_empty_single_day_and_et():
    assert run(0, [], {})['daily_series'] == []
    assert run(10, [tx(0,10,-100)], {0:12})['summary']['win_days'] == 1
    assert run(10, [tx(0,10,None)], {0:12})['summary']['period_pnl'] is None
    assert _tx_et_date(parse_transactions([{'time':'2026-05-16T01:20:00Z'}])[0]) == TODAY
    with pytest.raises(ValueError):
        run(0, [], {}, 'invalid')
