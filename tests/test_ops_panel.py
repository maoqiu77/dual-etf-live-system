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

from dual_etf_live import ops_panel as ops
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
    for path in ('/', '/api/overview', '/api/logs', '/schwab/callback', '/api/account'):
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


def test_cards():
    now = datetime.now(ops.TZ_BJT)
    for url in (None, 'http://example.com'):
        assert '#reauth' not in str(build_token_expiry_cards('WARNING', now, 1000, panel_url=url))
    cards = build_token_expiry_cards('WARNING', now, 1000, panel_url='https://ops.example.com/')
    assert 'https://ops.example.com/#reauth' in str(cards.feishu) and 'SSH' in str(cards.dingtalk)
    assert '自动回跳' in str(build_token_reauth_success_cards(now, 100, 'auto'))
    assert '暂停' in build_live_switch_cards(False, 'operator', now).title
