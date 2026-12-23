import base64
from datetime import datetime, date
import hashlib
import hmac
from urllib.parse import parse_qs, urlsplit, quote_plus
from unittest.mock import Mock
import pytest
import requests

from dual_etf_live import notifier as n, cli
from dual_etf_live.calendar_utils import TZ_BJT, get_execution_window
from dual_etf_live.config import AppConfig, PortfolioConfig, NotificationConfig
from dual_etf_live.strategy_ibs import run_ibs_strategy
from dual_etf_live.strategy_drawdown import run_drawdown_strategy
from dual_etf_live.portfolio import build_portfolio_plan
from . import bundle

NOW = datetime(2026,12,14,21,tzinfo=TZ_BJT)
URL = 'https://example.invalid/path?access_token=private-token'
SECRET = 'SEC-test-only'


def test_signatures():
    ts = 1700000000
    expected = hmac.new(f'{ts}\n{SECRET}'.encode(),b'',hashlib.sha256).digest()
    assert n.sign_feishu(SECRET,ts)==(str(ts),base64.b64encode(expected).decode())
    ms = ts*1000
    sig = base64.b64encode(hmac.digest(SECRET.encode(),f'{ms}\n{SECRET}'.encode(),'sha256')).decode()
    assert n.sign_dingtalk(SECRET,ms)==(str(ms),quote_plus(sig))
    for url in (URL,URL.split('?')[0]):
        result = n.build_dingtalk_signed_url(url,SECRET,ms)
        assert result.count('?')==1 and parse_qs(urlsplit(result).query)['sign']==[sig]
        assert n.build_dingtalk_signed_url(url,None)==url


def signal(trade,now=NOW,mode='morning_digest'):
    data = bundle(trade)
    cfg = AppConfig(PortfolioConfig(30000.),actual_shares={'SHY':10} if trade else None)
    ibs,dd = run_ibs_strategy(data),run_drawdown_strategy(data)
    plan = build_portfolio_plan(data,ibs,dd,cfg)
    return n.build_signal_cards(plan,ibs,dd,cfg,get_execution_window(NOW.date()),now,mode)


def test_signal_card_contents():
    cards = signal(True)
    assert cards.feishu['msg_type']=='interactive' and cards.dingtalk['msgtype']=='markdown'
    assert cards.feishu['card']['header']['template']=='red'
    assert '今晚开盘需操作' in cards.title
    elements = cards.feishu['card']['elements']
    assert [el['tag'] for el in elements] == ['markdown','hr','markdown','hr','markdown','note']
    orders, allocation, summary = [el['content'] for el in elements if el['tag']=='markdown']
    assert orders.index('先等所有卖单成交') < orders.index('卖出 SHY') < orders.index('买入 QQQ')
    assert '|' not in orders and '全部清仓' in orders
    assert '来自策略一）' in orders and '来自策略一 92 股，策略二 37 股' in orders
    assert 'SHY' not in allocation and 'GLD' not in allocation and 'SPY' in allocation
    assert '来自策略一（短线反转）。' in allocation
    assert '由两部分合并而成——策略一（短线反转）25.0% + 策略二（防御期超卖反弹）10.0%' in allocation
    assert '剩余现金约' in allocation
    lines = summary.splitlines()
    assert len(lines) == 5 and max(map(len, lines)) <= 50
    assert lines[0] == '**📊 策略状态速览**'
    for line, label in zip(lines[1:], ('短线反转','全周期防御','避险仓','超卖反弹'), strict=True):
        assert line.startswith(f'- **{label}**：')
    for jargon in ('DRAWDOWN_ACUTE','急性承压','退出冷静','反弹子仓','重平衡'):
        assert jargon not in summary
    footer = elements[-1]['elements'][0]['content']
    assert '成交后' in footer and '核对嘉信持仓' in footer and 'config.yaml' in footer
    ding = cards.dingtalk['markdown']['text']
    preview = n.render_dry_run_preview(cards.title,cards.feishu,cards.dingtalk)
    single = n.render_dry_run_preview(cards.title, cards.feishu, None)
    assert '飞书 Interactive Card' in single and '钉钉 Markdown' not in single
    assert '<font' in orders and '<font' not in ding and '</font>' not in ding
    assert '<font' not in preview and preview.count(footer)==2
    for body in (str(cards.feishu),ding):
        for value in ('🟢 买入','🔴 卖出','昨收','限价示例','短线反转','全周期防御',
                      '大盘走弱','风险','避险仓','再检查','超卖反弹','临时买 SPY','12-18','非清仓',
                      '22:31–22:33','卖一','买一','剩余现金约',footer):
            assert value in body
    weekend = signal(True,NOW.replace(day=12))
    assert '下个开盘' in weekend.title and '12-14（周一）' in str(weekend.feishu)
    green = signal(False)
    assert green.feishu['card']['header']['template']=='green'
    assert '继续持有：SPY' in str(green.feishu) and '限价示例' not in str(green.feishu)
    assert '非实仓' in str(green.feishu) and '大盘正常' in str(green.feishu)


def test_pre_open_alert_minimal_card():
    cards = signal(True, mode='pre_open_alert')
    elements = cards.feishu['card']['elements']
    assert [el['tag'] for el in elements] == ['markdown', 'note']
    footer = elements[-1]['elements'][0]['content']
    assert '核对嘉信' in footer
    for body in (str(cards.feishu), cards.dingtalk['markdown']['text']):
        assert body.index('先等所有卖单成交') < body.index('🔴 卖出') < body.index('🟢 买入')
        for value in ('22:31–22:33', '限价示例', '实时卖一价', '实时买一价', '来自策略一', footer):
            assert value in body
        for hidden in ('目标资金分布', '剩余现金约', '策略状态速览', '短线反转', '全周期防御',
                       '避险仓', '超卖反弹', '保持不动', '继续持有'):
            assert hidden not in body

    data = bundle()
    cfg = AppConfig(PortfolioConfig(30000.), actual_shares={'SPY':146, 'QQQ':2})
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    plan = build_portfolio_plan(data, ibs, dd, cfg)
    assert plan.targets['SPY'].action == 'HOLD'
    mixed = n.build_signal_cards(plan, ibs, dd, cfg, get_execution_window(NOW.date()), NOW, 'pre_open_alert')
    for body in (str(mixed.feishu), mixed.dingtalk['markdown']['text']):
        assert '🔴 卖出 QQQ' in body and 'SPY' not in body and '保持不动' not in body

    quiet = signal(False, mode='pre_open_alert')
    for body in (str(quiet.feishu), quiet.dingtalk['markdown']['text']):
        assert '本次无买卖指令' in body and '继续持有' not in body and 'SPY' not in body


def test_hold_and_cash_wording():
    data = bundle()
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    def first_block(cash, actual):
        cfg = AppConfig(PortfolioConfig(cash),actual_shares=actual)
        plan = build_portfolio_plan(data,ibs,dd,cfg)
        card = n.build_signal_cards(plan,ibs,dd,cfg,get_execution_window(NOW.date()),NOW,'morning_digest')
        return card.feishu['card']['elements'][0]['content']
    assert '保持美元现金观望' in first_block(100.,{'SPY':0})
    mixed = first_block(30000.,{'SPY':146,'QQQ':2})
    assert '保持不动' in mixed and 'SPY 146 股（微小漂移忽略）' in mixed
    assert '🔴 卖出 QQQ' in mixed and '🟢 买入' not in mixed


def test_strategy_attribution_split_and_partial_adjustments():
    assert n._split_shares(3, 0.25, 0.217) == (2, 1)
    assert n._split_shares(129, 0.25, 0.10) == (92, 37)
    data = bundle(True)
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    cfg = AppConfig(PortfolioConfig(6000.), actual_shares={'SPY': 2, 'QQQ': 2})
    # Force a partial sell from strategy 2 only while strategy 1 stays constant.
    ibs_adj = type(ibs)(ibs.weights.copy(), ibs.diagnostics, ibs.signals)
    dd_adj = type(dd)(dd.weights.copy(), dd.regime, dd.haven, dd.bounce, dd.diagnostics)
    ibs_adj.weights.iloc[-2:, ibs_adj.weights.columns.get_loc('SPY')] = 0.5
    ibs_adj.weights.iloc[-2:, ibs_adj.weights.columns.get_loc('QQQ')] = 0.5
    dd_adj.weights.iloc[-2, dd_adj.weights.columns.get_loc('SPY')] = 0.5
    dd_adj.weights.iloc[-1, dd_adj.weights.columns.get_loc('SPY')] = 0.0
    plan = build_portfolio_plan(data, ibs_adj, dd_adj, AppConfig(PortfolioConfig(6000.), actual_shares={'SPY': 30, 'QQQ': 18}))
    card = n.build_signal_cards(plan, ibs_adj, dd_adj, cfg, get_execution_window(NOW.date()), NOW, 'morning_digest')
    orders_text = card.feishu['card']['elements'][0]['content']
    assert '🔴 卖出 SPY' in orders_text and '来自策略二，目标共' in orders_text


def test_error_and_connectivity_cards():
    error = n.build_error_cards(date(2026,12,11),{'SPY':'缺失'})
    assert error.feishu['card']['header']['template']=='yellow' and '切勿盲目下单' in error.title
    test = n.build_test_cards(AppConfig(PortfolioConfig(30000.)),NOW)
    assert test.feishu['card']['header']['template']=='blue' and '推送连通性' in test.title


@pytest.mark.parametrize('send,key',[(n.send_feishu,'code'),(n.send_feishu,'StatusCode'),(n.send_dingtalk,'errcode')])
def test_http_success_business_failure_and_no_leaks(send,key):
    session = Mock()
    response = session.post.return_value
    response.status_code=200
    response.json.return_value={key:0}
    payload = {'text':'demo'}
    send(URL,payload,SECRET,session=session)
    call = session.post.call_args
    assert call.kwargs['allow_redirects'] is False and 'sign' not in payload
    if key=='errcode':
        assert '&timestamp=' in call.args[0] and '&sign=' in call.args[0]
    else:
        assert {'timestamp','sign'} <= set(call.kwargs['json'])
    for status,body in [(500,{key:0}),(200,{key:1}),(200,{})]:
        response.status_code=status
        response.json.return_value=body
        with pytest.raises(n.DeliveryError):
            send(URL,payload,SECRET,session=session)
    session.post.side_effect=requests.Timeout(URL+SECRET)
    with pytest.raises(n.DeliveryError) as err:
        send(URL,payload,SECRET,session=session)
    assert SECRET not in str(err.value) and 'private-token' not in str(err.value)


def test_test_notify_both_channels_and_masking(monkeypatch,capsys):
    cfg = AppConfig(PortfolioConfig(30000.),notifications=NotificationConfig(URL,SECRET,URL,SECRET))
    monkeypatch.setattr(cli,'load_config',lambda _:cfg)
    post = Mock(side_effect=[requests.Timeout(URL),Mock(status_code=200,json=lambda:{'errcode':0})])
    monkeypatch.setattr(n.requests,'post',post)
    assert cli.main(['--test-notify','--dry-run'])==0 and not post.called
    assert cli.main(['--test-notify'])==1 and post.call_count==2
    text = repr(cfg)+capsys.readouterr().out
    assert 'private-token' not in text and SECRET not in text and '钉钉 接口确认成功' in text


def test_rebound_digest_only():
    data = bundle(True)
    cfg = AppConfig(PortfolioConfig(1200.))
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    plan = build_portfolio_plan(data,ibs,dd,cfg)
    dd.regime.loc[dd.regime.index[-3:], 'spy_close'] = [80,81,82]
    summary = n._strategy_summary(ibs,dd,cfg)
    assert '中期防御' in summary and '短线反弹' in summary and max(map(len,summary.splitlines()))<=50
    for mode in ('morning_digest','pre_open_alert'):
        cards = n.build_signal_cards(plan,ibs,dd,cfg,get_execution_window(NOW.date()),NOW,mode,
                                    ai_brief='关注广度',ai_model='gpt-6.2-sol')
        for body in (str(cards.feishu),str(cards.dingtalk)):
            assert ('关注广度' in body and 'gpt-6.2-sol' in body)==(mode=='morning_digest')


@pytest.mark.parametrize('case', ['filled', 'partial', 'diff', 'pre_open'])
def test_close_recap(case):
    from dataclasses import replace
    from dual_etf_live.config import ExecutionConfig
    data = bundle()
    cfg = AppConfig(PortfolioConfig(1200.), execution=ExecutionConfig(timing='close_same_day'))
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    dd.weights.iloc[-1] = 0.
    dd.weights.loc[data.dates[-1], 'SHY'] = .4
    cfg = replace(cfg, actual_shares={'SHY': 1 if case=='diff' else 2})
    plan = replace(build_portfolio_plan(data, ibs, dd, cfg), baseline_source='schwab_live')
    partial = case == 'partial'
    recap = dict(status='PARTIAL' if partial else 'COMPLETED', orders=[dict(ticker='SHY', action='BUY',
        requested=2, filled=1 if partial else 2, avg_price=81.075, status='PARTIAL' if partial else 'FILLED', order_ids=['hidden-id'])])
    mode = 'pre_open_alert' if case=='pre_open' else 'morning_digest'
    card = n.build_signal_cards(plan,ibs,dd,cfg,get_execution_window(NOW.date()),NOW,mode,execution_recap=recap)
    text = card.dingtalk['markdown']['text']
    assert '<font' not in text and 'hidden-id' not in str(card)
    assert card.feishu['card']['header']['template'] == ('yellow' if case in ('diff','partial') else 'green')
    if case=='pre_open':
        assert '尾盘已自动成交' not in text and '81.075' not in text
    elif partial:
        assert '尾盘执行异常' in card.title and '成交 1/2 股' in text and '无需补单' not in text
    elif case=='diff':
        assert '昨收目标与实仓有差异' in card.title and text.index('已自动成交') < text.index('限价示例')
    else:
        assert '尾盘已调仓 · 双策略复盘' in card.title and '今日无需操作' not in text
        assert '昨夜美东尾盘已自动成交' in text and '实仓已与昨收目标对齐，无需补单' in text
        assert '🟢 买入 **SHY · 2 股**（成交均价 $81.075）' in text


def test_recap_ledger(tmp_path):
    import json
    day = date(2026,12,22)
    path = tmp_path / 'executions.json'
    def load():
        return cli._load_execution_recap('config.yaml', day, tmp_path)
    assert load() is None
    path.write_text('{')
    assert load() is None
    entry = dict(status='COMPLETED', orders=[dict(ticker='SHY', action='BUY', filled=2, order_ids=['hidden-id'])])
    path.write_text(json.dumps({str(day):entry}))
    assert load()['orders'][0]['filled']==2 and 'order_ids' not in str(load())
    entry['signal_date'] = '2026-12-21'
    path.write_text(json.dumps({str(day):entry}))
    assert load() is None
