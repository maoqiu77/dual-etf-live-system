"""Loopback-only operations console behind Cloudflare Access. No order endpoint."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dotenv import dotenv_values
from flask import Flask, g, make_response, redirect, render_template_string, request
from joserfc import jwk, jwt
import requests
from werkzeug.exceptions import HTTPException
from werkzeug.serving import make_server, WSGIRequestHandler

from .calendar_utils import TZ_BJT
from .config import load_config
from .notifier import build_live_switch_cards, build_token_reauth_success_cards, dispatch_notifications
from .schwab_readonly import (
    _import_schwab, create_readonly_client, fetch_readonly_diagnostics, load_schwab_config,
    make_secure_token_writer, read_token_health, sanitize_text, SchwabReadOnlyError,
)

LIVE = 'SCHWAB_LIVE_TRADING_ENABLED'
UNITS = ('dual-etf-trade.service', 'dual-etf-morning.service', 'dual-etf-ops.service')
COOKIE = '__Host-ops-csrf'


@dataclass(frozen=True)
class OpsPanelConfig:
    config: Path
    env: Path
    state_dir: Path
    host: str
    port: int
    public_url: str
    callback: str
    team_domain: str
    aud: str
    allowed_emails: tuple[str, ...]


def load_ops_panel_config(config='config.yaml', env='.env', state_dir='.schwab/state', host=None, port=None):
    file_values = dotenv_values(env, interpolate=False)

    def get(key, default=''):
        return (os.getenv(key, file_values.get(key)) or default).strip()

    team = re.sub('^https?://', '', get('CF_ACCESS_TEAM_DOMAIN').lower()).rstrip('/')
    aud = get('CF_ACCESS_AUD')
    if not aud or not re.fullmatch(r'[a-z0-9-]+\.cloudflareaccess\.com', team):
        raise ValueError('请同时配置有效的 CF_ACCESS_TEAM_DOMAIN 和 CF_ACCESS_AUD，不提供匿名模式')
    emails = tuple(x.strip().lower() for x in get('CF_ACCESS_ALLOWED_EMAILS').split(',') if x.strip())
    public = get('OPS_PANEL_PUBLIC_URL').rstrip('/')
    if public and not re.fullmatch(r'https://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', public):
        raise ValueError('OPS_PANEL_PUBLIC_URL 只能是 HTTPS 域名')
    callback = get('OPS_PANEL_SCHWAB_CALLBACK_URL')
    if callback and (not public or callback != public + '/schwab/callback'):
        raise ValueError('自动回调必须使用面板 HTTPS 域名和 /schwab/callback')
    bind = host or get('OPS_PANEL_HOST', '127.0.0.1')
    number = int(port if port is not None else get('OPS_PANEL_PORT', '8787'))
    if bind != '127.0.0.1' or not 1 <= number <= 65535:
        raise ValueError('请使用 127.0.0.1 和有效端口')
    return OpsPanelConfig(Path(config), Path(env), Path(state_dir), bind, number, public,
                          callback, team, aud, emails)


class AccessAuthError(Exception):
    def __init__(self, status_code, reason):
        super().__init__(reason)
        self.status_code = status_code


class CloudflareAccessVerifier:
    def __init__(self, cfg):
        self.cfg = cfg
        self.issuer = f'https://{cfg.team_domain}'
        self._keys = None
        self._fetched = self._attempt = -math.inf
        self._lock = threading.Lock()

    def keys(self, force=False):
        with self._lock:
            now = time.monotonic()
            fresh = now - self._fetched < 3600
            if (force or not fresh) and now - self._attempt >= 60:
                self._attempt = now
                response = requests.get(self.issuer + '/cdn-cgi/access/certs', timeout=5, allow_redirects=False)
                response.raise_for_status()
                self._keys = jwk.KeySet.import_key_set({'keys': response.json()['keys']})
                self._fetched = now
            if now - self._fetched >= 3600:
                raise ValueError('JWKS unavailable')
            return self._keys

    def verify(self, token):
        if not token:
            raise AccessAuthError(401, '请通过 Cloudflare Access 登录')
        try:
            try:
                decoded = jwt.decode(token, self.keys(), algorithms=['RS256'])
            except Exception:
                decoded = jwt.decode(token, self.keys(force=True), algorithms=['RS256'])
            c = decoded.claims
            aud = c['aud'] if isinstance(c['aud'], list) else [c['aud']]
            now = time.time()
            exp, nbf = c['exp'], c.get('nbf', 0)
            email = c['email'].strip().lower()
            sub = c['sub']
            if (c['iss'] != self.issuer or self.cfg.aud not in aud or not email
                    or not isinstance(sub, str) or not sub
                    or not all(type(v) in (int, float) and math.isfinite(v) for v in (exp, nbf))
                    or exp + 30 <= now or nbf > now + 30
                    or (self.cfg.allowed_emails and email not in self.cfg.allowed_emails)):
                raise ValueError
            return {'sub': sub, 'email': email}
        except Exception:
            raise AccessAuthError(403, 'Access 身份无效、已过期或不在允许名单中') from None


def read_live_trading_enabled(env_path):
    flag = dotenv_values(env_path, interpolate=False).get(LIVE, os.getenv(LIVE, 'false'))
    return (flag or '').strip().lower() == 'true'


def update_live_trading_enabled(env_path: Path, enabled: bool, lock_dir: Path):
    if type(enabled) is not bool or env_path.is_symlink():
        raise ValueError('无效的开关或配置路径')
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(lock_dir / 'env.lock', os.O_CREAT | os.O_RDWR, 0o600), 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = env_path.read_bytes()
        lines = original.decode().splitlines(keepends=True)
        value = str(enabled).lower()
        # Only replace standalone booleans; do not silently rewrite ambiguous dotenv syntax.
        pattern = re.compile(rf'^([ \t]*(?:export[ \t]+)?{LIVE}[ \t]*=[ \t]*)([\'"]?)(?:true|false)\2([ \t]*(?:#.*)?(?:\r?\n)?)$', re.I)
        matches = [(i, m) for i, line in enumerate(lines) if (m := pattern.fullmatch(line))]
        if len(matches) > 1:
            raise ValueError('开关配置重复')
        if matches:
            i, m = matches[0]
            lines[i] = m[1] + m[2] + value + m[2] + m[3]
        elif LIVE not in dotenv_values(env_path, interpolate=False):
            lines.append(('' if not lines or lines[-1].endswith('\n') else '\n') + f'{LIVE}={value}\n')
        else:
            raise ValueError('开关格式异常')
        fd, path = tempfile.mkstemp(dir=env_path.parent, prefix='.ops-env-')
        try:
            with os.fdopen(fd, 'wb') as tmp:
                tmp.write(''.join(lines).encode())
                tmp.flush()
                os.fsync(tmp.fileno())
            before = dotenv_values(env_path, interpolate=False)
            after = dotenv_values(path, interpolate=False)
            if (after != {**before, LIVE: value} or env_path.read_bytes() != original):
                raise ValueError('配置有冲突')
            os.replace(path, env_path)  # mkstemp creates 0600
            os.chmod(env_path, 0o600)
        finally:
            Path(path).unlink(missing_ok=True)


def token_summary(path):
    try:
        health = read_token_health(path)
    except (SchwabReadOnlyError, ValueError, OverflowError, OSError):
        return {'status': 'UNAVAILABLE', 'remaining_seconds': 0, 'expires_at_bjt': None}
    return {'status': health.status, 'expires_at_bjt': health.expires_at_bjt.isoformat(),
            'remaining_seconds': health.remaining_seconds}


@dataclass(frozen=True)
class PendingAuth:
    context: Any
    mode: str
    created: float
    owner: str


class SchwabReauthManager:
    def __init__(self, broker, callback, notify):
        self.broker, self.callback, self.notify = broker, callback, notify
        self.pending = {}
        self.lock = threading.Lock()
        self.exchange = threading.Lock()

    def start(self, mode, owner):
        if mode not in ('manual', 'auto') or (mode == 'auto' and not self.callback):
            raise ValueError
        target = self.callback if mode == 'auto' else self.broker.callback_url
        auth, _ = _import_schwab()
        ctx = auth.get_auth_context(self.broker.app_key, target, state=secrets.token_urlsafe(32))
        with self.lock:
            now = time.monotonic()
            self.pending = {k: p for k, p in self.pending.items() if now - p.created < 600 and p.owner != owner}
            if len(self.pending) >= 10:
                raise ValueError
            self.pending[ctx.state] = PendingAuth(ctx, mode, now, owner)
        return dict(state=ctx.state, mode=mode, authorization_url=ctx.authorization_url,
                    callback_url=target, expires_in_seconds=600)

    def complete_manual(self, received_url, expected_state, owner):
        parsed = urlsplit(received_url.strip())
        target = urlsplit(self.broker.callback_url)
        if (parsed.scheme != 'https' or parsed.netloc != target.netloc or parsed.fragment
                or (parsed.path or '/') != (target.path or '/')):
            raise ValueError
        return self._complete('manual', parsed.query, expected_state, owner)

    def complete_auto_callback(self, state, raw_query_string, owner):
        return self._complete('auto', raw_query_string, state, owner)

    def _complete(self, mode, query, expected_state, owner):
        args = parse_qs(query, keep_blank_values=True, max_num_fields=16)
        if ('error' in args or len(args.get('state', [])) != 1 or len(args.get('code', [])) != 1
                or not args['code'][0] or not args['state'][0]):
            raise ValueError
        state = args['state'][0]
        if expected_state is not None and state != expected_state:
            raise ValueError
        with self.lock:
            p = self.pending.get(state)
            if not p or p.mode != mode or p.owner != owner or time.monotonic() - p.created >= 600:
                raise ValueError
            del self.pending[state]
        with self.exchange:
            auth, _ = _import_schwab()
            # Stage the SDK token in memory: a login for another account must not replace the active file.
            staged = {}
            client = auth.client_from_received_url(
                api_key=self.broker.app_key, app_secret=self.broker.app_secret, auth_context=p.context,
                received_url=p.context.callback_url + '?' + query,
                token_write_func=lambda data, *a, **kw: staged.update(data))
            if not self.broker.account_hash or not staged.get('token', {}).get('refresh_token'):
                raise ValueError
            response = client.get_account_numbers()
            response.raise_for_status()
            if not any(a.get('hashValue') == self.broker.account_hash for a in response.json()):
                raise ValueError
            make_secure_token_writer(self.broker.token_path, use_lock=True)(staged)
            health = read_token_health(self.broker.token_path)
        notified = self.notify(build_token_reauth_success_cards(health.expires_at_bjt, health.remaining_seconds, mode))
        return dict(token=token_summary(self.broker.token_path), notified=notified)


def load_ledger(state_dir):
    try:
        records = json.loads((state_dir / 'executions.json').read_text())
    except FileNotFoundError:
        return []
    return [dict(date=day, status=row.get('status'),
                 orders=[{k: order.get(k) for k in ('ticker', 'action', 'filled', 'status')}
                         for order in row.get('orders', [])])
            for day, row in sorted(records.items(), reverse=True)[:30]]


def run_command(command, timeout, redactions):
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired:
        return dict(ok=False, output='执行超时，进程已停止。')
    except OSError:
        return dict(ok=False, output='系统命令不可用，请检查 Linux 服务或权限。')
    text = sanitize_text(proc.stdout + '\n' + proc.stderr, redactions)
    text = re.sub(r'(?i)(access_token|refresh_token|client_secret|authorization|code|state|token|hashValue)[\s\'":=]+[^\s\'"&,]+', r'\1=***', text)
    text = re.sub(r'https?://\S+', '[链接已隐藏]', text)
    text = re.sub(r'eyJ[\w-]+\.[\w-]+\.[\w-]+', '[JWT]', text)
    return dict(ok=proc.returncode == 0, output=text.strip()[-64000:])


def create_app(cfg: OpsPanelConfig | None = None):
    from .ops_panel_ui import PAGE
    cfg = cfg or load_ops_panel_config()
    verifier = CloudflareAccessVerifier(cfg)
    broker = load_schwab_config(cfg.env)
    settings = load_config(cfg.config, env_path=cfg.env)
    redactions = (broker.app_key, broker.app_secret, broker.account_hash, cfg.aud,
                  *vars(settings.notifications).values())
    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=16384)
    secret = secrets.token_bytes(32)
    flight = threading.Lock()

    def notify(cards):
        try:
            deliveries = dispatch_notifications(cards, settings.notifications)
            return bool(deliveries) and all(d.success for d in deliveries)
        except Exception:
            return False

    auth = SchwabReauthManager(broker, cfg.callback, notify)

    def signed_csrf(salt):
        msg = (g.identity['sub'] + ':' + salt).encode()
        return salt + '.' + hmac.digest(secret, msg, 'sha256').hex()

    @app.before_request
    def protect():
        g.nonce = secrets.token_urlsafe(24)
        if request.path == '/healthz':
            return
        token = request.headers.get('Cf-Access-Jwt-Assertion') or request.cookies.get('CF_Authorization')
        g.identity = verifier.verify(token)
        cookie = request.cookies.get(COOKIE, '')
        valid = cookie.isascii() and hmac.compare_digest(cookie, signed_csrf(cookie.partition('.')[0]))
        g.csrf = cookie if valid else signed_csrf(secrets.token_urlsafe(32))
        if request.method == 'POST':
            header = request.headers.get('X-CSRF-Token', '')
            if (not valid or not header.isascii() or not hmac.compare_digest(cookie, header)
                    or (cfg.public_url and request.headers.get('Origin', cfg.public_url) != cfg.public_url)):
                return {'error': '请求校验失败，请刷新页面'}, 403
            g.body = request.get_json(silent=True)
            if not isinstance(g.body, dict):
                return {'error': '需要 JSON 对象'}, 400

    @app.after_request
    def secure(resp):
        resp.headers.update({'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff',
                             'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                             'Content-Security-Policy': "default-src 'none'; connect-src 'self'; "
                             f"style-src 'nonce-{g.nonce}'; script-src 'nonce-{g.nonce}'; "
                             "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"})
        return resp

    @app.errorhandler(Exception)
    def failure(exc):
        # Do not relay broker exception text, callback URLs or journal details to the client.
        if isinstance(exc, AccessAuthError):
            return {'error': str(exc)}, exc.status_code
        if isinstance(exc, HTTPException):
            return {'error': '无效请求'}, exc.code
        if request.endpoint in ('start', 'complete', 'callback'):
            return {'error': '授权失败，请检查账户、回调配置并重新发起授权'}, 400
        return {'error': '操作失败，请在服务器上核查配置和服务状态'}, 500

    @app.get('/healthz')
    def health():
        return {'ok': True}

    @app.get('/')
    def home():
        resp = make_response(render_template_string(PAGE, nonce=g.nonce, csrf=g.csrf, email=g.identity['email']))
        resp.set_cookie(COOKIE, g.csrf, secure=True, httponly=True, samesite='Lax', path='/')
        return resp

    @app.get('/api/overview')
    def overview():
        current = load_config(cfg.config, env_path=cfg.env)
        timers = run_command(['systemctl', 'list-timers', 'dual-etf-*', '--no-pager', '--full'], 5, redactions)
        return dict(token=token_summary(broker.token_path), enabled=read_live_trading_enabled(cfg.env),
                    capital_usd=current.portfolio.capital_usd, timing=current.execution.timing,
                    symbol_map=current.execution.symbol_map, managed_tickers=current.managed_execution_tickers(),
                    auto_callback=bool(cfg.callback), ledger=load_ledger(cfg.state_dir), timers=timers['output'])

    @app.get('/api/account')
    def account():
        if not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        tickers = load_config(cfg.config, env_path=cfg.env).managed_execution_tickers()
        _, acct, _ = fetch_readonly_diagnostics(create_readonly_client(broker),
            configured_account_hash=broker.account_hash, symbols=list(tickers), managed_tickers=tuple(tickers))
        return dict(account_number_masked=acct.account_number_masked, liquidation_value=acct.liquidation_value,
                    cash_balance=acct.cash_balance, settled_funds=acct.settled_funds,
                    positions=[dict(symbol=p.symbol, net_quantity=p.net_quantity, average_price=p.average_price,
                                    market_value=p.market_value) for p in acct.positions if p.is_strategy_managed])

    @app.post('/api/live-switch')
    def switch():
        enabled = g.body.get('enabled')
        if type(enabled) is not bool or g.body.get('confirm') is not True:
            return {'error': '请明确确认要切换的状态'}, 400
        if enabled and not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        update_live_trading_enabled(cfg.env, enabled, cfg.state_dir)
        cards = build_live_switch_cards(enabled, g.identity['email'], datetime.now(TZ_BJT))
        return dict(enabled=enabled, notified=notify(cards))

    @app.post('/api/reauth/start')
    def start():
        if not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        return auth.start(g.body.get('mode'), g.identity['sub'])

    @app.post('/api/reauth/complete')
    def complete():
        return auth.complete_manual(g.body['received_url'], g.body.get('state'), g.identity['sub'])

    @app.get('/schwab/callback')
    def callback():
        if request.method != 'GET':
            return {'error': 'GET only'}, 405
        auth.complete_auto_callback(request.args['state'], request.query_string.decode('ascii'), g.identity['sub'])
        return redirect('/?reauth=ok', code=303)

    @app.post('/api/run-check')
    def check():
        mode = g.body.get('mode')
        if mode not in ('dry-run', 'preview'):
            return {'error': '只允许演练或预检'}, 400
        if not flight.acquire(blocking=False):
            return {'error': '已有检查在运行'}, 409
        try:
            return run_command([sys.executable, '-m', 'dual_etf_live.trade_cli', '--config', str(cfg.config),
                                '--env', str(cfg.env), '--state-dir', str(cfg.state_dir), '--mode', mode,
                                '--no-notify'], 90, redactions)
        finally:
            flight.release()

    @app.get('/api/logs')
    def logs():
        unit = request.args.get('unit', UNITS[0])
        if unit not in UNITS:
            return {'error': '不支持的服务'}, 400
        lines = min(300, max(20, request.args.get('lines', 80, type=int)))
        result = run_command(['journalctl', '-u', unit, '-n', str(lines), '--no-pager'], 5, redactions)
        if not result['ok'] or not result['output'] or '-- No entries --' in result['output']:
            result['output'] = '未读到日志，请检查服务是否运行和 journal 读取权限。'
        return result

    return app


class QuietHandler(WSGIRequestHandler):
    def log(self, *args, **kwargs):
        # Request lines may contain OAuth codes. Do not send them to journald.
        pass


def main():
    parser = argparse.ArgumentParser(description='私有交易控制台（必须配置 Cloudflare Access）')
    parser.add_argument('--config', default='config.yaml')
    parser.add_argument('--env', default='.env')
    parser.add_argument('--state-dir', default='.schwab/state')
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    cfg = load_ops_panel_config(**vars(parser.parse_args()))
    with make_server(cfg.host, cfg.port, create_app(cfg), threaded=True, request_handler=QuietHandler) as server:
        server.serve_forever()
