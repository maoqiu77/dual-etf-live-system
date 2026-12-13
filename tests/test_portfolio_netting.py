from types import SimpleNamespace
import pandas as pd
import pytest
from dual_etf_live.config import AppConfig, PortfolioConfig, CashManagementConfig, load_config
from dual_etf_live.portfolio import build_portfolio_plan, combine_strategy_weights
from dual_etf_live.market_data import LIVE_TRADABLE_ETFS


def make_plan(weights, actual=None, price=100., prior=100., capital=10000., buffer=0., sgov=False):
    idx = pd.date_range('2026-12-10',periods=2)
    w = pd.DataFrame(0.,index=idx,columns=LIVE_TRADABLE_ETFS)
    for s,pair in weights.items():
        w[s] = pair
    data = SimpleNamespace(raw_close=pd.DataFrame({s:[prior,price] for s in w},index=idx),
                           sgov_raw_close=pd.Series([100.,100.],index=idx),dates=idx)
    cfg = AppConfig(PortfolioConfig(capital,buffer),actual_shares=actual,cash_management=CashManagementConfig(sgov))
    return build_portfolio_plan(data,SimpleNamespace(weights=w),SimpleNamespace(weights=w),cfg)


def test_net_before_rounding():
    a = pd.DataFrame(0.,index=[0,1],columns=LIVE_TRADABLE_ETFS)
    b = a.copy()
    a['SPY'], a['QQQ'] = [.5,0.],[0.,.5]
    b['SPY'], b['GLD'], b['SHY'], b['TLT'] = [.5,1.],[.2,0.],[.1,0.],[.2,0.]
    net = combine_strategy_weights(a,b)
    assert net.SPY.tolist() == [.5,.5]
    assert net.iloc[0].to_dict()==dict(SPY=.5,QQQ=0.,GLD=.1,SHY=.05,TLT=.1)
    assert net.QQQ.iloc[-1]==.25


def test_raw_previous_close_and_buffer():
    p = make_plan({'SPY':(.5,.5)},price=705.,prior=680.,capital=30000.,buffer=.015)
    o = p.orders[0]
    assert (o.baseline_shares,o.target_shares,o.delta_shares)==(21,20,-1)
    assert o.action == 'HOLD' and o.noise_filtered is True
    assert p.has_trade_action is False and p.cash_dollars == 15900.

    changed = make_plan({'SPY':(.5,.45)},price=705.,prior=680.,capital=30000.,buffer=.015)
    sale = changed.orders[0]
    assert sale.action == 'SELL' and sale.noise_filtered is False
    assert sale.limit_price_low == pytest.approx(705*.999)

    actual = make_plan({'SPY':(.5,.5)},actual={'SPY':21},price=705.,prior=680.,capital=30000.,buffer=.015)
    correction = actual.orders[0]
    assert correction.action == 'SELL' and correction.delta_shares == -1
    assert correction.noise_filtered is False


def test_sell_first_and_actual_override():
    p = make_plan({'SPY':(.5,.5)},actual={'TLT':2,'GLD':1})
    assert [(o.ticker,o.action,o.delta_shares) for o in p.orders]==[
        ('GLD','SELL',-1),('TLT','SELL',-2),('SPY','BUY',50)]
    assert p.has_both_sell_and_buy and p.has_trade_action


@pytest.mark.parametrize('pair,capital,action,filtered', [
    ((.5,.5),10000,'HOLD',False), ((.5,.51),10000,'HOLD',True),
    ((.51,.5),10000,'HOLD',True), ((.5,.51),30000,'BUY',False),
    ((.5,.52),10000,'BUY',False), ((.01,0.),10000,'SELL',False), ((0.,.01),10000,'BUY',False)])
def test_strict_thresholds(pair,capital,action,filtered):
    p = make_plan({'SHY':pair},capital=capital)
    assert (p.orders[0].action,p.orders[0].noise_filtered)==(action,filtered)
    assert p.has_trade_action == (action!='HOLD')


def test_actual_drift_and_sgov():
    p = make_plan({'SPY':(0.,.5)},actual={'SPY':49})
    assert p.orders[0].noise_filtered and p.orders[0].delta_shares==1
    assert not p.sgov_order and p.cash_dollars==5000.
    p = make_plan({'SPY':(0.,.5)},buffer=.015,sgov=True)
    assert p.sgov_order.target_shares==49 and p.cash_dollars==200.
    assert p.sgov_order.action=='SELL' and p.orders[1].action=='BUY'


@pytest.mark.parametrize('setting',['actual_shares: {SPY: true}', 'actual_shares: {SPY: -1}',
    'actual_shares: {QQQ: 1.5}', 'actual_shares: {BAD: 3}', 'data: {max_retries: 2}',
    'execution: {min_trade_usd: .nan}', 'cash_management: {enable_sgov: "false"}',
    'data: {min_history_trading_days: 299}', 'typo: 1'])
def test_bad_configuration(tmp_path,setting):
    path = tmp_path/'config.yaml'
    path.write_text('portfolio: {capital_usd: 30000}\n'+setting)
    with pytest.raises(ValueError):
        load_config(path, tmp_path/'none')
