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


def signal(trade,now=NOW):
    data = bundle(trade)
    cfg = AppConfig(PortfolioConfig(30000.),actual_shares={'SHY':10} if trade else None)
    ibs,dd = run_ibs_strategy(data),run_drawdown_strategy(data)
    plan = build_portfolio_plan(data,ibs,dd,cfg)
    return n.build_signal_cards(plan,ibs,dd,cfg,get_execution_window(NOW.date()),now,'pre_open_alert')


def test_signal_card_contents():
    cards = signal(True)
    assert cards.feishu['msg_type']=='interactive' and cards.dingtalk['msgtype']=='markdown'
    assert cards.feishu['card']['header']['template']=='red'
    assert '今晚开盘需操作' in cards.title
    for body in (cards.feishu,cards.dingtalk):
        for value in ('先执行所有 SELL','下单建议','目标总股数','净变动股数','S1_IBS','Flagship_LO',
                      'DRAWDOWN_ACUTE','满 4 日','2026-12-17','2026-12-18','距重平衡 11',
                      '22:31–22:33','卖一','买一','压力','退出冷静','USD 现金'):
            assert value in str(body)
    assert '下个交易日' in signal(True,NOW.replace(day=12)).title
    assert signal(False).feishu['card']['header']['template']=='green'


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
