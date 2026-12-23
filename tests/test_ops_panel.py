"""Offline panel checks: no deployed Access tenant, brokerage or systemd required."""
from datetime import datetime
import json
import os
import re
import time
from types import SimpleNamespace
from unittest.mock import Mock

from joserfc import jwk, jwt
import pytest

from dual_etf_live import ops_panel as ops, schwab_readonly as sr
from dual_etf_live.notifier import build_token_expiry_cards, build_token_reauth_success_cards, build_live_switch_cards


@pytest.fixture(scope='module')
def rsa():
    return jwk.RSAKey.generate_key(2048, parameters={'kid': 'test'})


@pytest.fixture
def panel(tmp_path, monkeypatch, rsa):
    monkeypatch.chdir(tmp_path)
    env = tmp_path / '.env'
    config = tmp_path / 'config.yaml'
    config.write_text('portfolio:\n  capital_usd: 500\n')
    env.write_text('''# keep comments
SCHWAB_APP_KEY=test-app
SCHWAB_APP_SECRET=fake-secret
SCHWAB_ACCOUNT_HASH=locked-account
SCHWAB_CALLBACK_URL=https://127.0.0.1:8182
SCHWAB_TOKEN_PATH=.schwab/token.json
SCHWAB_LIVE_TRADING_ENABLED=false  # keep flag comment
CF_ACCESS_TEAM_DOMAIN=https://test.cloudflareaccess.com/
CF_ACCESS_AUD=test-aud
CF_ACCESS_ALLOWED_EMAILS=owner@example.com
OPS_PANEL_PUBLIC_URL=https://ops.example.com
OPS_PANEL_SCHWAB_CALLBACK_URL=https://ops.example.com/schwab/callback
''')
    for key in [*ops.dotenv_values(env), 'OPS_PANEL_HOST', 'OPS_PANEL_PORT']:
        monkeypatch.setenv(key, '')
        monkeypatch.delenv(key)
    cfg = ops.load_ops_panel_config()
    response = Mock()
    response.json.return_value = {'keys': [rsa.as_dict(private=False)]}
    network = Mock(return_value=response)
    monkeypatch.setattr(ops.requests, 'get', network)
    notify = Mock(return_value=[SimpleNamespace(success=True)])
    monkeypatch.setattr(ops, 'dispatch_notifications', notify)
    command = Mock(return_value=SimpleNamespace(returncode=0, stdout='timer data', stderr=''))
    monkeypatch.setattr(ops.subprocess, 'run', command)
    app = ops.create_app(cfg)
    c = app.test_client()

    def sign(**overrides):
        claims = {'sub': 'user', 'iss': 'https://test.cloudflareaccess.com', 'aud': ['test-aud'],
                  'email': 'Owner@example.com', 'exp': time.time() + 1200, **overrides}
        return jwt.encode({'kid': 'test', 'alg': 'RS256'}, claims, rsa)

    token = sign()
    headers = {'Cf-Access-Jwt-Assertion': token}
    home = c.get('/', headers=headers)
    assert home.status_code == 200, home.data
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', home.text)[1]

    def post(path, **body):
        return c.post('/api/' + path, json=body, headers={**headers, 'X-CSRF-Token': csrf})

    return SimpleNamespace(c=c, sign=sign, token=token, h=headers, post=post, env=env, cfg=cfg,
                           home=home, notify=notify, network=network, command=command)


def test_access(panel):
    assert panel.c.get('/healthz').json == {'ok': True}
    for path in ('/', '/api/shadow-compare', '/api/overview', '/api/logs', '/schwab/callback', '/api/account',
                 '/api/external-portfolio', '/api/external-attribution', '/api/orders', '/api/transactions'):
        assert panel.c.get(path).status_code == 401
    assert 'owner@example.com' in panel.home.text
    assert 'no-store' in panel.home.headers['Cache-Control']
    assert 'nonce-' in panel.home.headers['Content-Security-Policy']
    assert 'HttpOnly' in panel.home.headers['Set-Cookie']
    assert panel.c.post('/api/live-switch', headers=panel.h, json={'enabled': True, 'confirm': True}).status_code == 403
    assert not ops.read_live_trading_enabled(panel.env)
    panel.c.set_cookie('CF_Authorization', panel.sign(aud='test-aud'))
    assert panel.c.get('/').status_code == 200
    assert panel.network.call_count == 1
    assert panel.network.call_args.args[0] == 'https://test.cloudflareaccess.com/cdn-cgi/access/certs'


@pytest.mark.parametrize('invalid', [dict(iss='other'), dict(aud=['other']), dict(email='other@example.com'),
                                     dict(exp=1), dict(exp='never'), dict(nbf=time.time()+3600), dict(sub='')])
def test_reject_invalid_access(panel, invalid):
    assert panel.c.get('/', headers={'Cf-Access-Jwt-Assertion': panel.sign(**invalid)}).status_code == 403


def test_signature(panel):
    prefix, sig = panel.token.rsplit('.', 1)
    tampered = prefix + '.' + ('B' if sig[0] == 'A' else 'A') + sig[1:]
    assert panel.c.get('/', headers={'Cf-Access-Jwt-Assertion': tampered}).status_code == 403


@pytest.mark.parametrize('override', [{'CF_ACCESS_AUD': ''}, {'CF_ACCESS_TEAM_DOMAIN': ''},
                                      {'CF_ACCESS_TEAM_DOMAIN': 'bad.example.com'}, {'OPS_PANEL_HOST': '0.0.0.0'},
                                      {'OPS_PANEL_SCHWAB_CALLBACK_URL': 'https://other.example.com/schwab/callback'}])
def test_fail_closed(panel, monkeypatch, override):
    for k, v in override.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError):
        ops.load_ops_panel_config()


def test_live_switch(panel):
    original = panel.env.read_bytes()
    for body in ({'enabled': True}, {'enabled': 'false', 'confirm': True}, {'enabled': True, 'confirm': 1}):
        assert panel.post('live-switch', **body).status_code == 400
    assert panel.post('live-switch', enabled=True, confirm=True).json == {'enabled': True, 'notified': True}
    assert panel.env.read_bytes() == original.replace(b'=false', b'=true')
    assert panel.env.stat().st_mode & 0o777 == 0o600
    assert ops.read_live_trading_enabled(panel.env)
    assert os.environ[ops.LIVE] == 'false'
    assert panel.c.get('/api/overview', headers=panel.h).json['enabled']
    assert 'owner@example.com' in str(panel.notify.call_args)
    panel.notify.side_effect = RuntimeError
    assert panel.post('live-switch', enabled=False, confirm=True).json == {'enabled': False, 'notified': False}
    assert original == panel.env.read_bytes()


@pytest.fixture
def exchange(panel, monkeypatch):
    sdk, _ = ops._import_schwab()
    client = Mock()
    client.get_account_numbers.return_value.json.return_value = [{'hashValue': 'locked-account'}]

    def finish(**kw):
        kw['token_write_func']({'creation_timestamp': int(time.time()), 'token': {'refresh_token': 'fake-refresh'}})
        return client

    call = Mock(side_effect=finish)
    monkeypatch.setattr(sdk, 'client_from_received_url', call)
    return SimpleNamespace(call=call, client=client)


def test_manual(panel, exchange):
    state = panel.post('reauth/start', mode='manual').json['state']
    url = 'https://127.0.0.1:8182/?code=fake&state=' + state
    for bad in (url.replace('8182', '8183'), url + '&state=x', url.replace('state=', 'other=')):
        assert panel.post('reauth/complete', state=state, received_url=bad).status_code == 400
    result = panel.post('reauth/complete', state=state, received_url=url)
    assert result.json['token']['status'] == 'OK' and 'fake-refresh' not in result.text
    assert (panel.env.parent / '.schwab/token.json').stat().st_mode & 0o777 == 0o600
    assert panel.post('reauth/complete', state=state, received_url=url).status_code == 400
    assert exchange.call.call_count == 1


def test_auto(panel, exchange):
    state = panel.post('reauth/start', mode='auto').json['state']
    url = '/schwab/callback?code=opaque%2Bvalue&state=' + state
    result = panel.c.get(url, headers=panel.h)
    assert result.status_code == 303 and result.location == '/?reauth=ok'
    assert exchange.call.call_args.kwargs['received_url'] == 'https://ops.example.com' + url
    assert panel.c.get(url, headers=panel.h).status_code == 400


def test_wrong_account(panel, exchange):
    exchange.client.get_account_numbers.return_value.json.return_value = [{'hashValue': 'wrong'}]
    state = panel.post('reauth/start', mode='auto').json['state']
    result = panel.c.get('/schwab/callback?code=secret-value&state=' + state, headers=panel.h)
    assert result.status_code == 400 and 'secret-value' not in result.text
    assert not (panel.env.parent / '.schwab/token.json').exists()


def test_expired_state(panel, exchange, monkeypatch):
    state = panel.post('reauth/start', mode='auto').json['state']
    now = time.monotonic()
    monkeypatch.setattr(ops.time, 'monotonic', lambda: now + 601)
    assert panel.c.get('/schwab/callback?code=x&state=' + state, headers=panel.h).status_code == 400
    assert not exchange.call.called


def test_restricted_checks_and_logs(panel):
    assert panel.post('run-check', mode='live').status_code == 400
    assert panel.c.get('/api/logs?unit=sshd', headers=panel.h).status_code == 400
    assert not panel.command.called
    panel.command.return_value.stdout = 'fake-secret code=secret-code Bearer fake-access https://example.com/token'
    for mode in ('dry-run', 'preview'):
        response = panel.post('run-check', mode=mode)
        assert response.json['ok'] and 'secret' not in response.text and 'fake-access' not in response.text
        args = panel.command.call_args.args[0]
        assert args[-3:] == ['--mode', mode, '--no-notify'] and '--confirm-live' not in args
        assert panel.command.call_args.kwargs['timeout'] == 90
    response = panel.c.get('/api/logs?lines=900', headers=panel.h)
    assert 'secret' not in response.text and 'fake-access' not in response.text
    assert '300' in panel.command.call_args.args[0]


def test_overview(panel):
    panel.cfg.state_dir.mkdir(parents=True)
    entry = {'status': 'RUNNING', 'error': 'private', 'orders': [{'ticker': 'SPY', 'order_ids': ['private']}]}
    (panel.cfg.state_dir / 'executions.json').write_text(json.dumps({'2026-01-01': entry, '2026-02-01': entry}))
    response = panel.c.get('/api/overview', headers=panel.h)
    assert response.json['ledger'][0]['date'] == '2026-02-01'
    assert response.json['token']['status'] == 'UNAVAILABLE' and 'private' not in response.text


def test_account(panel, monkeypatch):
    acct = SimpleNamespace(account_number_masked='****0001', account_hash='secret', cash_balance=1,
                           settled_funds=1, liquidation_value=2, positions=[])
    monkeypatch.setattr(ops, 'create_readonly_client', Mock())
    monkeypatch.setattr(ops, 'fetch_readonly_diagnostics', Mock(return_value=([], acct, [])))
    response = panel.c.get('/api/account', headers=panel.h)
    assert response.json['cash_balance'] == 1 and 'secret' not in response.text


def test_ui_security_and_structure(panel):
    page = panel.home.text
    nonce = re.search(r"script-src 'nonce-([^']+)'", panel.home.headers['Content-Security-Policy'])[1]
    assert re.findall(r'<(?:script|style)(.*?)>', page) == [f' nonce="{nonce}"'] * 3
    assert not re.search(r'innerHTML|\sstyle\s*=|\.style\.', page)
    assert all(t in page for t in ('我的策略', '策略外持仓', '运维与设置', 'ops-theme', 'id="theme"'))
    assert 'id="ack"' in page and 'id="confirm"' in page
    normal, operations = page.split('id="view-ops"')
    for drawer, button in [('danger-switch-drawer', 'switch'), ('reauth-drawer', 'manual')]:
        assert f'id="{button}"' not in normal
        assert f'id="{button}"' in operations.split(f'<details id="{drawer}">')[1].split('</details>')[0]
    ids = re.findall(r' id="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    assert set(re.findall(r"(?:\$|text|message)\('([\w-]+)'[,)]", page)) <= set(ids)


def test_holdings_cost_view(panel):
    page = panel.home.text
    assert page.count('现价 / 均价') == page.count('市值 / 成本') == 2
    assert '持仓成本' in page and '浮动盈亏' in page
    assert '当日盈亏' not in page and 'day_pl' not in page


def test_external_portfolio(panel, monkeypatch):
    def position(symbol, value, cost, kind='EQUITY', subtype=None):
        return dict(instrument=dict(symbol=symbol, assetType=kind, assetSubType=subtype),
                    longQuantity=1, marketValue=value, averagePrice=cost, currentDayProfitLoss=1)
    acct = sr.parse_account_snapshot({'securitiesAccount': {'accountNumber': '12345678',
        'currentBalances': {'liquidationValue': 2000, 'cashBalance': 900}, 'positions': [
            position('SPY', 100, 99), position('AAPL', 600, 500), position('TSM', 200, 250, subtype='ADR'),
            position('VTI', 150, 150, 'ETF'), position('OPT', 50, .25, 'OPTION')]}}, 'locked-account')
    orders = sr.parse_orders([dict(orderLegCollection=[dict(instruction='BUY', instrument=dict(symbol=s, assetType='EQUITY'))],
                                  status='WORKING', quantity=5, price=20) for s in ('SPY', 'XYZ')])
    monkeypatch.setattr(ops, 'create_readonly_client', Mock())
    monkeypatch.setattr(ops, 'fetch_account_snapshot', Mock(return_value=acct))
    monkeypatch.setattr(ops, 'enrich_positions_with_quotes', Mock(return_value=acct.other_positions))
    monkeypatch.setattr(ops, 'fetch_account_orders', Mock(return_value=orders))
    monkeypatch.setattr(ops, 'fetch_readonly_diagnostics', Mock(return_value=([], acct, [])))
    account = panel.c.get('/api/account', headers=panel.h).json
    assert account['strategy_market_value'] == 100 and account['external_count'] == 4
    assert account['positions'][0]['open_pl'] == 1 and len(account['positions']) == 1
    response = panel.c.get('/api/external-portfolio', headers=panel.h)
    assert 'locked-account' not in response.text and '12345678' not in response.text
    s, a = response.json['summary'], response.json['analysis']
    assert s['external_market_value'] == 1000 and s['external_open_pl'] == 75 and s['external_day_pl'] == 4
    assert s['external_open_buy_usd'] == 100 and s['has_external_etf'] and s['winning_count'] == 2
    assert [c['key'] for c in a['by_category']] == ['EQUITY', 'ADR', 'ETF', 'OPTION']
    assert a['concentration'] == dict(top1_symbol='AAPL', top1_pct=60, top3_pct=95, top5_pct=100,
                                      single_over_25_symbols=['AAPL'])
    assert a['pnl_leaders']['top_gainers'][0]['symbol'] == 'AAPL'
    assert a['pnl_leaders']['top_losers'][0]['symbol'] == 'TSM'
    ops.fetch_account_orders.side_effect = RuntimeError('private')
    assert panel.c.get('/api/external-portfolio', headers=panel.h).json['summary']['external_open_buy_usd'] is None


def test_orders_and_transactions(panel, monkeypatch):
    monkeypatch.setattr(ops, 'create_readonly_client', Mock())
    for endpoint in ('orders', 'transactions'):
        for query in ('scope=other', 'days=-1', 'days=a', 'days=361', 'days=0'):
            assert panel.c.get('/api/'+endpoint+'?'+query, headers=panel.h).status_code == 400
    aapl = dict(symbol='AAPL', assetType='EQUITY')
    spy = dict(symbol='SPY', assetType='ETF')
    orders = sr.parse_orders([dict(orderId=123456789, status='FILLED', orderLegCollection=[dict(instrument=i)])
                              for i in (spy, aapl)])
    txs = sr.parse_transactions([
        dict(type='TRADE', transferItems=[dict(instrument=aapl, amount=1), dict(feeType='FEE', cost=-1)], netAmount=-51),
        dict(type='TRADE', transferItems=[dict(instrument=aapl, amount=-1)], netAmount=60),
        dict(type='DIVIDEND_OR_INTEREST', transferItems=[dict(instrument=aapl)], netAmount=2),
        dict(type='DIVIDEND_OR_INTEREST', transferItems=[dict(instrument=spy)], netAmount=4),
        dict(type='DIVIDEND_OR_INTEREST', netAmount=3), dict(type='WIRE_IN', netAmount=200, description='private'),
    ])
    for name, data in [('orders', orders), ('transactions', txs)]:
        fetch = Mock(return_value=data)
        monkeypatch.setattr(ops, 'fetch_account_'+name, fetch)
        external = panel.c.get('/api/'+name, headers=panel.h)
        full = panel.c.get('/api/'+name+'?scope=all&days=7', headers=panel.h)
        assert fetch.call_args.args[1] == 'locked-account' and fetch.call_args.kwargs['days'] == 7
        assert all(s not in full.text for s in ('123456789', 'locked-account', 'private'))
        if name == 'orders':
            assert external.json['filled_count'] == 1 and full.json['filled_count'] == 2
        else:
            totals = external.json['summary']
            assert totals['buy_total_usd'] == 51 and totals['sell_total_usd'] == 60 and totals['net_trade_cashflow_usd'] == 9
            assert totals['dividend_usd'] == 2 and totals['interest_usd'] == 3 and totals['total_fees_usd'] == 1
            assert full.json['summary']['dividend_usd'] == 6 and external.json['by_symbol'][0]['net_cashflow_usd'] == 11
        fetch.side_effect = IOError('private')
        failed = panel.c.get('/api/'+name, headers=panel.h)
        assert failed.status_code == 500 and 'private' not in failed.text


def test_unlocked_account(panel, monkeypatch):
    monkeypatch.setattr(ops, 'load_schwab_config', lambda path: sr.SchwabConfig('test', 'test'))
    client = ops.create_app(panel.cfg).test_client()
    for name in ('account', 'external-portfolio', 'external-attribution', 'orders', 'transactions'):
        assert client.get('/api/'+name, headers=panel.h).status_code == 409


def test_external_attribution(panel, monkeypatch):
    p = dict(instrument=dict(symbol='AAPL', assetType='EQUITY'), longQuantity=2, marketValue=200)
    acct = sr.parse_account_snapshot(dict(securitiesAccount=dict(positions=[p])), 'locked-account')
    txs = sr.parse_transactions([dict(activityId='secret-id', type='TRADE', netAmount=-180,
        tradeDate=datetime.now(ops.TZ_BJT).date().isoformat(), transferItems=[dict(instrument=p['instrument'],amount=2)])])
    fetch = Mock(return_value=(txs,False))
    prices = Mock(return_value={'AAPL': {}})
    monkeypatch.setattr(ops, 'create_readonly_client', Mock())
    monkeypatch.setattr(ops, 'fetch_account_snapshot', Mock(return_value=acct))
    monkeypatch.setattr(ops, 'enrich_positions_with_quotes', Mock(return_value=acct.other_positions))
    monkeypatch.setattr(ops, 'fetch_account_transactions_range', fetch)
    monkeypatch.setattr(ops, 'fetch_daily_price_histories', prices)
    def get(query):
        return panel.c.get('/api/external-attribution?'+query, headers=panel.h)
    assert get('range=bad').status_code == 400
    for key in ('1w','1m','3m','6m','inception'):
        resp = get('range='+key)
        assert resp.status_code == 200 and resp.json['meta']['range'] == key
        assert 'secret-id' not in resp.text and 'locked-account' not in resp.text
        assert resp.json['symbols'][0]['symbol'] == 'AAPL' and 'daily_series' in resp.json
    assert fetch.call_count == prices.call_count == 1
    assert get('force=1').status_code == 200 and fetch.call_count == prices.call_count == 2
    fetch.side_effect = RuntimeError('private')
    resp = get('force=1')
    assert resp.status_code == 500 and 'private' not in resp.text


def test_cards():
    now = datetime.now(ops.TZ_BJT)
    for url in (None, 'http://example.com'):
        assert '#reauth' not in str(build_token_expiry_cards('WARNING', now, 1000, panel_url=url))
    cards = build_token_expiry_cards('WARNING', now, 1000, panel_url='https://ops.example.com/')
    assert 'https://ops.example.com/#reauth' in str(cards.feishu) and 'SSH' in str(cards.dingtalk)
    assert '自动回跳' in str(build_token_reauth_success_cards(now, 100, 'auto'))
    assert '暂停' in build_live_switch_cards(False, 'operator', now).title


def test_llm_panel(panel, monkeypatch):
    monkeypatch.delenv('LLM_API_KEY',raising=False)
    monkeypatch.delenv('LLM_MODELS',raising=False)
    assert panel.post('llm-test').status_code==409
    for endpoint in ('llm-test','llm-settings'):
        assert panel.post(endpoint,model='invalid').status_code==400
        assert panel.c.post('/api/'+endpoint,headers=panel.h,json={}).status_code==403
    original=panel.env.read_text()
    assert panel.post('llm-settings',model='gpt-6.3-astra').json['model']=='gpt-6.3-astra'
    assert panel.env.read_text()==original+'LLM_MODEL=gpt-6.3-astra\n'
    panel.env.write_text(original+'LLM_API_KEY=private-key\nLLM_MODEL="gpt-6.3-astra" # keep\n')
    assert panel.post('llm-settings',model='claude-haiku-5-5').status_code==200
    assert panel.env.read_text().endswith('LLM_MODEL="claude-haiku-5-5" # keep\n')
    assert panel.env.stat().st_mode & 0o777 == 0o600
    info=panel.c.get('/api/overview',headers=panel.h)
    assert info.json['llm']['model']=='claude-haiku-5-5' and 'private-key' not in info.text
    for success in (True, False):
        monkeypatch.setattr(ops,'test_llm_connection',Mock(return_value=dict(ok=success)))
        result=panel.post('llm-test',model='gpt-6.2-sol')
        assert result.json['ok']==success and 'private-key' not in result.text
        assert ops.read_llm_settings(panel.env)['model']=='claude-haiku-5-5'


def test_panel_effort(panel, monkeypatch):
    monkeypatch.delenv('LLM_MODELS',raising=False)
    assert 'id="llm-effort"' in panel.home.text
    before=panel.env.read_bytes()
    assert panel.post('llm-settings',model='gpt-6.2-sol',reasoning_effort='bad').status_code==400
    assert panel.env.read_bytes()==before
    result=panel.post('llm-settings',model='gpt-6.2-sol',reasoning_effort='high')
    assert result.status_code==200 and 'LLM_REASONING_EFFORT=high' in panel.env.read_text()
    assert panel.c.get('/api/overview',headers=panel.h).json['llm']['reasoning_effort']=='high'


def test_shadow_compare(panel, monkeypatch):
    from . import bundle
    b = bundle()
    fetch, broker = Mock(return_value=b), Mock(side_effect=AssertionError('broker'))
    monkeypatch.setattr(ops, 'fetch_live_market_data', fetch)
    monkeypatch.setattr(ops, 'create_readonly_client', broker)
    monkeypatch.setattr(ops, 'last_closed_nyse_session', lambda now: b.dates[-1].date())
    strategy = panel.home.text.split('id="view-strategy"')[1].split('id="view-external"')[0]
    assert strategy.index('id="ledger"') < strategy.index('id="shadow-compare"') < strategy.index('id="check"')
    assert '仅观察 · 不下单' in strategy and '读取影子对比' in strategy

    def get(query=''):
        return panel.c.get('/api/shadow-compare' + query, headers=panel.h)

    assert get('?range=bad').status_code == 400
    fetch.assert_not_called()
    for key, n in [('3m', 63), ('1m', 21), ('6m', 126), ('1y', 252)]:
        response = get('' if key == '3m' else '?range=' + key)
        assert response.status_code == 200 and 'no-store' in response.headers['Cache-Control']
        d = response.json
        assert d['range'] == key and len(d['series']) == d['trading_days'] == n
        assert d['capital_usd'] == 500 and d['p1_added_qqq_pp'] == 25
        assert set(d['summary']) == {'b0', 'p1', 'tilt'} and d['theoretical_close_no_cost']
    assert fetch.call_count == 1 and fetch.call_args.args[0] == b.dates[-1].date()
    assert get('?force=1').status_code == 200 and fetch.call_count == 2
    fetch.side_effect = RuntimeError('private-price-error')
    error = get('?force=1')
    assert error.status_code == 500 and 'private-price-error' not in error.text
    broker.assert_not_called()
    panel.notify.assert_not_called()
    panel.command.assert_not_called()
