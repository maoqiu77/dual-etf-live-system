"""Loopback-only operations console behind Cloudflare Access. No order endpoint."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import fcntl
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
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

from .calendar_utils import TZ_BJT, TZ_UTC, last_closed_nyse_session
from .market_data import compose_ohlc_fallbacks, make_cboe_index_fallback, fetch_live_market_data
from .shadow_compare import SHADOW_RANGES, build_shadow_comparison_payload
from .portfolio_attribution import ATTRIBUTION_RANGES, classify_external_asset, compute_external_attribution
from .config import load_config
from .llm_brief import LLM_REASONING_EFFORTS, load_llm_config, resolve_llm_model_options, is_valid_model_id, test_llm_connection
from .notifier import build_live_switch_cards, build_token_reauth_success_cards, dispatch_notifications
from .schwab_readonly import (
    make_schwab_ohlc_fallback,
    _import_schwab, create_readonly_client, fetch_readonly_diagnostics, load_schwab_config,
    enrich_positions_with_quotes, fetch_account_orders, fetch_account_snapshot, fetch_account_transactions,
    fetch_account_transactions_range, fetch_daily_price_histories,
    make_secure_token_writer, read_token_health, sanitize_text, SchwabReadOnlyError,
)

LLM_EFFORT_KEY = 'LLM_REASONING_EFFORT'
LLM_MODEL_KEY = 'LLM_MODEL'
LIVE = 'SCHWAB_LIVE_TRADING_ENABLED'
UNITS = ('dual-etf-trade.service', 'dual-etf-morning.service', 'dual-etf-ops.service', 'dual-etf-ai-event.service')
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
    _write_setting(env_path, lock_dir, LIVE, str(enabled).lower(), '(?i:true|false)')


def read_llm_settings(env_path):
    cfg = load_llm_config(env_path, prefer_env_file=True)
    models = resolve_llm_model_options(env_path, prefer_env_file=True)
    return dict(configured=cfg.enabled, model=cfg.model, options=list(dict.fromkeys((*models, cfg.model))),
                reasoning_options=list(LLM_REASONING_EFFORTS),
                api_mode=cfg.api_mode, reasoning_effort=cfg.reasoning_effort, base_url_host=urlsplit(cfg.base_url).hostname)


def update_llm_model(env_path, model, lock_dir):
    if not is_valid_model_id(model) or env_path.is_symlink():
        raise ValueError('模型或配置路径无效')
    _write_setting(env_path, lock_dir, LLM_MODEL_KEY, model, '[A-Za-z0-9._:/-]*')


def update_llm_reasoning_effort(env_path, effort, lock_dir):
    if effort not in LLM_REASONING_EFFORTS or env_path.is_symlink():
        raise ValueError('思考深度或配置路径无效')
    _write_setting(env_path, lock_dir, LLM_EFFORT_KEY, effort, '(?i:none|low|medium|high)')


def _write_setting(env_path, lock_dir, key, value, allowed):
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(lock_dir / 'env.lock', os.O_CREAT | os.O_RDWR, 0o600), 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = env_path.read_bytes()
        lines = original.decode().splitlines(keepends=True)
        pattern = re.compile(rf'^([ \t]*(?:export[ \t]+)?{key}[ \t]*=[ \t]*)([\'"]?)(?:{allowed})\2([ \t]*(?:#.*)?(?:\r?\n)?)$')
        matches = [(i, m) for i, line in enumerate(lines) if (m := pattern.fullmatch(line))]
        if len(matches) > 1:
            raise ValueError('配置项配置重复')
        if matches:
            i, m = matches[0]
            lines[i] = m[1] + m[2] + value + m[2] + m[3]
        elif key not in dotenv_values(env_path, interpolate=False):
            lines.append(('' if not lines or lines[-1].endswith('\n') else '\n') + f'{key}={value}\n')
        else:
            raise ValueError('配置项格式异常')
        fd, path = tempfile.mkstemp(dir=env_path.parent, prefix='.ops-env-')
        try:
            with os.fdopen(fd, 'wb') as tmp:
                tmp.write(''.join(lines).encode())
                tmp.flush()
                os.fsync(tmp.fileno())
            before = dotenv_values(env_path, interpolate=False)
            after = dotenv_values(path, interpolate=False)
            if (after != {**before, key: value} or env_path.read_bytes() != original):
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
    text = re.sub(r'(?i)(access_token|refresh_token|client_secret|api_key|authorization|code|state|token|hashValue)[\s\'":=]+[^\s\'"&,]+', r'\1=***', text)
    text = re.sub(r'https?://\S+', '[链接已隐藏]', text)
    text = re.sub(r'eyJ[\w-]+\.[\w-]+\.[\w-]+', '[JWT]', text)
    return dict(ok=proc.returncode == 0, output=text.strip()[-64000:])


def _pct(value, base):
    return 100 * value / base if value is not None and base is not None and base > 1e-9 else None


def _total(items, key, *, absolute=False):
    values = [getattr(item, key, None) for item in items]
    if None in values:
        return None  # A missing price or P&L is not a zero.
    return math.fsum(map(abs, values) if absolute else values)


def _fields(item, names):
    return {key: getattr(item, key, None) for key in names.split()}


def _serialize_position(pos, *, ext_mv_total=None, acct_liq=None):
    row = _fields(pos, 'symbol asset_type asset_sub_type description underlying_symbol put_call net_quantity '
                       'average_price market_value mark_price cost_basis open_pl open_pl_pct day_pl day_pl_pct')
    key, label = classify_external_asset(pos)
    value = pos.market_value
    row.update(category_key=key, category_label=label, weight_account_pct=_pct(value, acct_liq),
               weight_external_pct=_pct(abs(value) if value is not None else None, ext_mv_total))
    return row


def _serialize_order(order):
    return _fields(order, 'order_id_masked symbol asset_type underlying_symbol instruction order_type duration '
                          'status is_active is_strategy_managed quantity filled_quantity remaining_quantity '
                          'limit_price stop_price avg_fill_price estimated_open_buy_usd entered_time close_time leg_count')


def _serialize_transaction(tx):
    # Broker free-text descriptions can contain transfer details and account numbers.
    return _fields(tx, 'time trade_date tx_type symbol asset_type action quantity price net_amount fees is_strategy_managed')


def build_external_portfolio_payload(acct, external_positions, active_orders=()):
    positions = sorted(external_positions, key=lambda p: abs(p.market_value or 0), reverse=True)
    strategy = [p for p in acct.positions if p.is_strategy_managed]
    active = [o for o in active_orders or () if o.is_active and not o.is_strategy_managed]
    buys = [o for o in active if o.is_open_buy]
    net = acct.liquidation_value
    managed = _total(strategy, 'market_value')
    value = _total(positions, 'market_value')
    gross = _total(positions, 'market_value', absolute=True)
    basis = _total(positions, 'cost_basis')
    pnl, day = _total(positions, 'open_pl'), _total(positions, 'day_pl')
    previous = None
    if value is not None and day is not None and gross == value:
        previous = value - day
    known = [p.open_pl for p in positions if p.open_pl is not None]
    winners = sum(v > 0 for v in known)
    rows = [_serialize_position(p, ext_mv_total=gross, acct_liq=net) for p in positions]
    groups = {}
    for p in positions:
        groups.setdefault(classify_external_asset(p), []).append(p)
    categories = []
    for (key, label), items in groups.items():
        cost, gain = _total(items, 'cost_basis'), _total(items, 'open_pl')
        categories.append(dict(key=key, label=label, count=len(items), market_value=_total(items, 'market_value'),
                               weight_pct=_pct(_total(items, 'market_value', absolute=True), gross),
                               cost_basis=cost, open_pl=gain, open_pl_pct=_pct(gain, cost), day_pl=_total(items, 'day_pl')))
    categories.sort(key=lambda c: abs(c['market_value'] or 0), reverse=True)
    summary = dict(account_number_masked=acct.account_number_masked, account_type=acct.account_type,
                   liquidation_value=net, cash_balance=acct.cash_balance, settled_funds=acct.settled_funds,
                   unsettled_cash=acct.unsettled_cash, strategy_market_value=managed, external_market_value=value,
                   external_cost_basis=basis, external_open_pl=pnl, external_open_pl_pct=_pct(pnl, basis),
                   external_day_pl=day, external_day_pl_pct=_pct(day, previous),
                   external_weight_of_account_pct=_pct(value, net), strategy_weight_of_account_pct=_pct(managed, net),
                   cash_weight_of_account_pct=_pct(acct.cash_balance, net), position_count=len(rows),
                   winning_count=winners, losing_count=sum(v < 0 for v in known), flat_count=known.count(0),
                   win_rate_pct=_pct(winners, len(known)), has_external_etf=any(k == 'ETF' for k, _ in groups),
                   external_open_buy_usd=sum(o.estimated_open_buy_usd or 0 for o in buys) if active_orders is not None else None,
                   external_active_order_count=len(active) if active_orders is not None else None,
                   has_unpriced_open_buy=any(o.estimated_open_buy_usd is None for o in buys))
    concentration = {f'top{n}_pct': _pct(_total(positions[:n], 'market_value', absolute=True), gross)
                     for n in (1, 3, 5)}
    concentration.update(top1_symbol=rows[0]['symbol'] if rows else None,
                         single_over_25_symbols=[r['symbol'] for r in rows if (r['weight_external_pct'] or 0) > 25])
    leaders = {}
    for prefix, field in [('top', 'open_pl'), ('day', 'day_pl')]:
        for direction, sign in [('gainers', 1), ('losers', -1)]:
            ranked = [p for p in positions if (getattr(p, field) or 0) * sign > 0]
            ranked.sort(key=lambda p: -sign * getattr(p, field))
            leaders[f'{prefix}_{direction}'] = [_fields(p, 'symbol open_pl open_pl_pct day_pl day_pl_pct market_value')
                                                 for p in ranked[:3]]
    return dict(summary=summary, positions=rows,
                analysis=dict(by_category=categories, concentration=concentration, pnl_leaders=leaders))


def build_orders_payload(orders, *, scope, days):
    selected = [o for o in orders if scope == 'all' or not o.is_strategy_managed]
    active = [_serialize_order(o) for o in selected if o.is_active]
    return dict(scope=scope, days=days, total_count=len(selected), active_count=len(active),
                filled_count=sum(o.status == 'FILLED' for o in selected),
                canceled_count=sum(o.status == 'CANCELED' for o in selected), active_orders=active,
                orders=[_serialize_order(o) for o in selected[:200]], possibly_truncated=len(orders) >= 500)


def build_transactions_payload(txs, *, scope, days):
    selected = [t for t in txs if scope == 'all' or not t.is_strategy_managed]
    groups = {}
    totals = dict(total_count=len(selected), trade_count=0, buy_count=0, sell_count=0, buy_total_usd=0.,
                  sell_total_usd=0., net_trade_cashflow_usd=0., dividend_usd=0., interest_usd=0.,
                  deposit_usd=0., withdrawal_usd=0., total_fees_usd=0., missing_amount_count=0)
    for tx in selected:
        row = None
        amount = tx.net_amount or 0.0
        totals['missing_amount_count'] += tx.net_amount is None
        totals['total_fees_usd'] += tx.fees
        if tx.symbol:
            row = groups.setdefault(tx.symbol, dict(symbol=tx.symbol, buy_count=0, sell_count=0, buy_usd=0.,
                                                    sell_usd=0., dividend_usd=0., net_cashflow_usd=0., fees_usd=0.))
            row['fees_usd'] += tx.fees
            row['net_cashflow_usd'] += amount
        action = tx.action.lower()
        if action in ('buy', 'sell'):
            totals['trade_count'] += 1
            totals[action + '_count'] += 1
            totals[action + '_total_usd'] += abs(amount)
            totals['net_trade_cashflow_usd'] += amount
            if row:
                row[action + '_count'] += 1
                row[action + '_usd'] += abs(amount)
        elif action in ('dividend', 'interest'):
            totals[action + '_usd'] += amount
            if row and action == 'dividend':
                row['dividend_usd'] += amount
        elif action in ('deposit', 'withdrawal'):
            totals[action + '_usd'] += abs(amount)
    totals['dividend_and_interest_usd'] = totals['dividend_usd'] + totals['interest_usd']
    ranked = sorted(groups.values(), key=lambda r: r['buy_usd'] + r['sell_usd'] + abs(r['dividend_usd']), reverse=True)
    return dict(scope=scope, days=days, summary=totals, by_symbol=ranked[:50],
                transactions=[_serialize_transaction(t) for t in selected[:150]])


def _load_research_baseline(state_dir):
    """Read only bounded aggregate metrics from the optional frozen replay report."""
    from .ai_event.models import utcstamp
    from .ai_event.pit_export import _SNAPSHOT_DISCLOSURE

    limit = 2*1024*1024
    cohorts = ('A_official_causal_proxy','C1_alpaca_causal_proxy','E1_combined_causal_proxy')
    profiles = ('BASE_5_25','CAND_3_15','CAND_3_15_PI85','CAND_3_15_STOP')
    counts = ('events','trades','unresolved','unfilled')

    def mapping(obj):
        return obj if isinstance(obj,dict) else {}

    def row15(rows):
        if not isinstance(rows,list):
            return None
        matches = [r for r in rows if mapping(r).get('latency_minutes')==15]
        if len(matches)!=1:
            return None
        row = matches[0]
        result = {k:v for k in counts if type(v:=row.get(k)) is int and 0<=v<2**53}
        for k,lo,hi in (('win_rate_pct',0,100),('max_drawdown_pct',-100,0),('net_pnl_usd',-1e12,1e12)):
            if type(v:=row.get(k)) in (int,float) and lo<=v<=hi:
                result[k] = v
        if 'trades' not in result or result['trades']>result.get('events',math.inf):
            return None
        return dict(result,latency_minutes=15)

    def matrix(obj):
        return {k:row15(obj.get(k)) for k in profiles} if isinstance(obj,dict) else {}

    for name in ('pit_replay_v2','pit_replay'):
        try:
            directory = os.open(Path(state_dir)/name,os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open('alpaca_pit_report.json',os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,dir_fd=directory)
                with os.fdopen(fd,'rb') as file:
                    info = os.fstat(file.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size>limit:
                        continue
                    content = file.read(limit+1)
                    if len(content)>limit:
                        continue
            finally:
                os.close(directory)
            report = json.loads(content)
            manifest,days = report['manifest'],report['trading_days']
            start,end = [utcstamp(manifest[k]) for k in ('start_utc','end_utc')]
            if (not timedelta(0)<end-start<=timedelta(days=60) or type(days) is not int
                    or not 0<days<=min(60,(end-start).days+2) or report.get('strict_pit') is not False):
                continue
            groups = report['unedited_snapshot_proxy_cohorts']
            if not isinstance(groups,dict):
                continue
            results = {key:{k:row15(mapping(mapping(groups.get(key)).get(k)).get('results'))
                            for k in ('baseline','rth_release','non_rth_release')} for key in cohorts}
            if not any(group['baseline'] for group in results.values()):
                continue
            candidates = mapping(report.get('candidate_comparison'))
            splits = {key:matrix(mapping(candidates.get(section)).get(key)) for section,keys in
                      (('walk_forward',('first_half','second_half')),('rth_vs_non_rth',('rth_release','non_rth_release')))
                      for key in keys}
            return dict(source_dir=name,start_utc=start.isoformat(),end_utc=end.isoformat(),trading_days=days,
                        strict_pit=False,selection_bias_disclosure=_SNAPSHOT_DISCLOSURE,
                        cohorts=results,candidate_comparison={key:matrix(candidates.get(key)) for key in cohorts},splits=splits)
        except (OSError,ValueError,KeyError,TypeError,AttributeError,OverflowError,RecursionError):
            continue
    return None


def create_app(cfg: OpsPanelConfig | None = None):
    from .ops_panel_ui import PAGE
    from .ai_event.config import load_ai_event_config, load_ai_event_secrets, read_ai_event_live_enabled, update_ai_event_live_enabled
    from .ai_event.config import public_settings, reset_ai_event_settings, save_ai_event_settings, settings_override_path
    from .ai_event.notifier_cards import build_ai_live_switch_card
    from .ai_event.etf_universe import CATALOG, get_forbidden_dual_etf_tickers, select_etf_candidates
    from .ai_event.storage import AiEventStore
    cfg = cfg or load_ops_panel_config()
    verifier = CloudflareAccessVerifier(cfg)
    broker = load_schwab_config(cfg.env)
    settings = load_config(cfg.config, env_path=cfg.env)
    redactions = (broker.app_key, broker.app_secret, broker.account_hash, cfg.aud,
                  load_llm_config(cfg.env, prefer_env_file=True).api_key, *vars(settings.notifications).values())
    ai_credentials = load_ai_event_secrets(cfg.env)
    redactions += tuple(getattr(ai_credentials, k) for k in ('ai_event_llm_api_key','finnhub_api_key', 'alpaca_api_key', 'alpaca_api_secret',
                         'fmp_api_key', 'tavily_api_key', 'ai_event_schwab_account_hash', 'sec_edgar_user_agent'))
    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=16384)
    secret = secrets.token_bytes(32)
    flight = threading.Lock()
    llm_flight = threading.Lock()
    ai_flight = threading.Lock()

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
                    llm=read_llm_settings(cfg.env), capital_usd=current.portfolio.capital_usd, timing=current.execution.timing,
                    symbol_map=current.execution.symbol_map, managed_tickers=current.managed_execution_tickers(),
                    auto_callback=bool(cfg.callback), ledger=load_ledger(cfg.state_dir), timers=timers['output'])

    shadow_lock = threading.Lock()
    shadow_cache = {}

    @app.get('/api/shadow-compare')
    def shadow_compare():
        key = request.args.get('range', '3m')
        if key not in SHADOW_RANGES:
            return {'error': '不支持的对照区间'}, 400
        current = load_config(cfg.config, env_path=cfg.env)
        expected = last_closed_nyse_session(datetime.now(TZ_UTC))
        identity = (expected, current.portfolio, current.data, current.cash_management.enable_sgov,
                    tuple(sorted(current.execution.symbol_map.items())))
        with shadow_lock:
            if (request.args.get('force') == '1' or shadow_cache.get('identity') != identity
                    or time.monotonic() >= shadow_cache['expires']):
                schwab_fallback = (make_schwab_ohlc_fallback(lambda: create_readonly_client(broker), secrets=redactions)
                                   if broker.token_path.exists() else None)
                fallback = compose_ohlc_fallbacks(schwab_fallback, make_cboe_index_fallback())
                bundle = fetch_live_market_data(expected, current.data,
                                                fallback_ohlc_fetcher=fallback,
                                                include_sgov=current.cash_management.enable_sgov,
                                                extra_execution_tickers=current.extra_execution_tickers())
                shadow_cache.update(identity=identity, bundle=bundle, expires=time.monotonic() + 900)
            bundle = shadow_cache['bundle']
        return build_shadow_comparison_payload(bundle, current, range_key=key)

    @app.get('/api/account')
    def account():
        if not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        tickers = load_config(cfg.config, env_path=cfg.env).managed_execution_tickers()
        _, acct, _ = fetch_readonly_diagnostics(create_readonly_client(broker),
            configured_account_hash=broker.account_hash, symbols=list(tickers), managed_tickers=tuple(tickers))
        strategy = [p for p in acct.positions if p.is_strategy_managed]
        return dict(account_number_masked=acct.account_number_masked, liquidation_value=acct.liquidation_value,
                    cash_balance=acct.cash_balance, settled_funds=acct.settled_funds,
                    account_type=getattr(acct, 'account_type', None), unsettled_cash=getattr(acct, 'unsettled_cash', None),
                    strategy_market_value=_total(strategy, 'market_value'), strategy_open_pl=_total(strategy, 'open_pl'),
                    strategy_day_pl=_total(strategy, 'day_pl'), external_count=len(getattr(acct, 'other_positions', [])),
                    positions=[_fields(p, 'symbol net_quantity average_price market_value mark_price cost_basis '
                                          'day_pl day_pl_pct open_pl open_pl_pct') for p in strategy])

    @app.get('/api/external-portfolio')
    def external_portfolio():
        if not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        tickers = load_config(cfg.config, env_path=cfg.env).managed_execution_tickers()
        client = create_readonly_client(broker)
        acct = fetch_account_snapshot(client, configured_account_hash=broker.account_hash, managed_tickers=tickers)
        positions = enrich_positions_with_quotes(client, acct.other_positions, secrets=redactions)
        try:
            orders = fetch_account_orders(client, broker.account_hash, days=60, managed_tickers=tickers)
        except Exception:
            orders = None  # Distinguish an unavailable estimate from no open buys.
        return build_external_portfolio_payload(acct, positions, orders)

    attribution_lock = threading.Lock()
    tx_cache, price_cache = {}, {}

    @app.get('/api/external-attribution')
    def attribution():
        if not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        key = request.args.get('range', '1m')
        if key not in ATTRIBUTION_RANGES:
            return {'error': '不支持的归因区间'}, 400
        force = request.args.get('force') == '1'
        tickers = load_config(cfg.config, env_path=cfg.env).managed_execution_tickers()
        client = create_readonly_client(broker)
        acct = fetch_account_snapshot(client, configured_account_hash=broker.account_hash, managed_tickers=tickers)
        positions = enrich_positions_with_quotes(client, acct.other_positions, secrets=redactions)
        # Bound to the locked account for this app. Invalidate classification after config or share changes.
        signature = (tickers, tuple((p.symbol, p.net_quantity) for p in positions))
        with attribution_lock:
            now = time.monotonic()
            if force or tx_cache.get('key') != signature or now >= tx_cache['expiry']:
                result = fetch_account_transactions_range(client, broker.account_hash, days=720, managed_tickers=tickers)
                tx_cache.update(key=signature, expiry=now+300, result=result)
            txs, limited = tx_cache['result']
            symbols = {p.symbol for p in positions if p.asset_type != 'OPTION'}
            symbols.update(t.symbol for t in txs if t.symbol and not t.is_strategy_managed and t.asset_type != 'OPTION')
            stale = [s for s in symbols if force or s not in price_cache or now >= price_cache[s][0]]
            if stale:
                histories = fetch_daily_price_histories(client, sorted(stale), days=740, secrets=redactions)
                for sym in stale:
                    price_cache[sym] = now+900, histories.get(sym, {})
            prices = {s: price_cache[s][1] for s in symbols}
            for sym in price_cache.keys() - symbols:
                del price_cache[sym]
        return compute_external_attribution(acct, positions, txs, prices, range_key=key, history_limited=limited)

    def history(fetch, build, default_days):
        if not broker.account_hash:
            return {'error': '请先锁定嘉信账户'}, 409
        scope = request.args.get('scope', 'external')
        days = request.args.get('days', str(default_days))
        if scope not in ('external', 'all') or not re.fullmatch('[0-9]{1,3}', days) or not 1 <= int(days) <= 360:
            return {'error': '范围须为 external 或 all，天数须为 1 到 360'}, 400
        tickers = load_config(cfg.config, env_path=cfg.env).managed_execution_tickers()
        records = fetch(create_readonly_client(broker), broker.account_hash, days=int(days), managed_tickers=tickers)
        return build(records, scope=scope, days=int(days))

    @app.get('/api/orders')
    def orders():
        return history(fetch_account_orders, build_orders_payload, 30)

    @app.get('/api/transactions')
    def transactions():
        return history(fetch_account_transactions, build_transactions_payload, 90)

    @app.post('/api/llm-settings')
    def save_llm():
        model = g.body.get('model')
        if model not in resolve_llm_model_options(cfg.env, prefer_env_file=True):
            return {'error': '请选择列表内的模型'}, 400
        effort = g.body.get('reasoning_effort')
        if 'reasoning_effort' in g.body and effort not in LLM_REASONING_EFFORTS:
            return {'error': '无效的思考深度'}, 400
        update_llm_model(cfg.env, model, cfg.state_dir)
        if effort is not None:
            update_llm_reasoning_effort(cfg.env, effort, cfg.state_dir)
        return read_llm_settings(cfg.env)

    @app.post('/api/llm-test')
    def check_llm():
        model = g.body.get('model')
        if 'model' in g.body and model not in resolve_llm_model_options(cfg.env, prefer_env_file=True):
            return {'error': '请选择列表内的模型'}, 400
        llm = load_llm_config(cfg.env, prefer_env_file=True)
        if not llm.enabled:
            return {'error': '请在服务器 .env 配置 LLM_API_KEY 和有效的 HTTPS 地址'}, 409
        if not llm_flight.acquire(blocking=False):
            return {'error': '已有模型测试在运行'}, 409
        try:
            return test_llm_connection(llm, model_override=model)
        finally:
            llm_flight.release()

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

    ai_config_path = cfg.config.resolve().with_name('ai_event_config.yaml')

    def ai_config():
        return load_ai_event_config(ai_config_path, state_dir=cfg.state_dir)

    def ai_store():
        return AiEventStore(cfg.state_dir / 'ai_event.db', create=False)

    @app.get('/api/ai-event/dashboard')
    def ai_dashboard():
        from .ai_event.calendar_watcher import schedule_preview
        ai = ai_config()
        as_of = datetime.now(TZ_UTC)
        store = ai_store()
        result = store.dashboard(as_of)
        result['radar'] = store.radar_dashboard(as_of, radar_cfg=ai.radar, ws_cfg=ai.web_search)
        result['as_of'] = as_of.isoformat()
        result['official_schedule'] = []
        if ai.monitor.schedule_file:
            try:
                result['official_schedule'] = schedule_preview(ai_config_path.parent/ai.monitor.schedule_file,as_of)
            except (ValueError,OSError,TypeError,OverflowError,RecursionError):
                result['schedule_unavailable'] = True
        if ai.radar.enabled:
            state = store.latest_radar_state()
            if state.get('access_blocked') or state.get('status') == 'AI_NOT_CONFIGURED':
                result['radar']['next_scan_at'] = None
            result['radar']['freshness'] = state.get('freshness', 'UNKNOWN')
            result['radar']['last_success_at'] = state.get('last_success_at')
            if not result['radar']['economic_calendar']:
                result['radar']['economic_calendar'] = [dict(row, upcoming=True, verified_citation=False,
                    actual_value=None, market_expectation=None, previous_value=None, linked_macro_id=None)
                    for row in result['official_schedule']]
        result['research_baseline'] = _load_research_baseline(cfg.state_dir)
        from .ai_event.funnel_audit import build_panel_analytics
        from .ai_event.shadow_sim import ShadowStore
        try:
            shadow = ShadowStore(cfg.state_dir/'ai_event_shadow.db',create=False)
        except (OSError,ValueError):
            shadow = None
        result['research_analytics'] = build_panel_analytics(ai_store(),shadow,as_of)
        forbidden = get_forbidden_dual_etf_tickers(settings)
        result['etf_hints'] = {underlying:{direction:[dict(ticker=e.ticker,leverage=e.leverage) for e in
            select_etf_candidates(underlying,direction,forbidden)[:1]] for direction in ('LONG','SHORT')} for underlying in CATALOG}
        result['briefing_config'] = _fields(ai.web_search,'enabled premarket_time_et calls_per_hour calls_per_day reversal_policy')
        result.update(mode=ai.mode, live_enabled=read_ai_event_live_enabled(cfg.env), budget_usd=ai.risk.budget_usd,
                      settings=public_settings(ai,has_overrides=settings_override_path(cfg.state_dir).exists()),
                      max_positions=ai.risk.max_open_positions, max_daily_trades=ai.risk.max_daily_trades,
                      max_daily_loss_usd=min(ai.risk.max_daily_loss_usd, ai.risk.budget_usd*ai.risk.max_daily_loss_pct))
        def scrub(value):
            if isinstance(value, dict):
                return {k: scrub(v) for k,v in value.items()}
            if isinstance(value, list):
                return [scrub(v) for v in value]
            if isinstance(value,float) and not math.isfinite(value):
                return None
            return sanitize_text(value, redactions) if isinstance(value, str) else value
        return scrub(result)

    @app.post('/api/ai-event/settings')
    def ai_settings():
        if cfg.public_url and request.headers.get('Origin') != cfg.public_url:
            return {'error': '请求来源不匹配'}, 403
        if ai_config().radar.enabled:
            return {'error': '语义雷达已启用，请使用雷达设置'}, 409
        try:
            ai = save_ai_event_settings(ai_config_path,g.body,cfg.state_dir,state_dir=cfg.state_dir)
        except (ValueError,OverflowError):
            return {'error': '短线参数无效；请核对数值范围、止盈是否大于止损、日亏损上限是否超出预算'},400
        return {'settings':public_settings(ai,has_overrides=True)}

    @app.post('/api/ai-event/settings/reset')
    def ai_reset_settings():
        if cfg.public_url and request.headers.get('Origin') != cfg.public_url:
            return {'error': '请求来源不匹配'}, 403
        if g.body:
            return {'error': '恢复默认不接受其他参数'},400
        try:
            ai=reset_ai_event_settings(ai_config_path,cfg.state_dir,state_dir=cfg.state_dir)
        except ValueError:
            return {'error': '无法恢复默认，请核对服务器配置'},400
        return {'settings':public_settings(ai)}

    def run_ai_task(flag,*extra,timeout=None,radar=False):
        if not ai_flight.acquire(blocking=False):
            return {'error': '已有 AI 短线检查在运行'}, 409
        try:
            return run_command([sys.executable, '-m', 'dual_etf_live.ai_event.cli', '--config', str(ai_config_path),
                '--dual-config', str(cfg.config), '--env', str(cfg.env), '--state-dir', str(cfg.state_dir),
                *([] if radar else ['--mode', 'paper']), flag, *extra, '--no-notify'],
                timeout if timeout is not None else (150 if extra else 120), redactions)
        finally:
            ai_flight.release()

    radar_fields = frozenset({
        'watchlist_symbols', 'tech_interval_active_minutes', 'premarket_early_interval_minutes',
        'premarket_peak_interval_minutes', 'intraday_interval_minutes', 'afterhours_interval_minutes',
        'overnight_interval_minutes', 'notify_major_risk', 'notify_trend_changes',
    })

    def radar_request_error():
        origin = cfg.public_url or f'http://{cfg.host}:{cfg.port}'
        if request.headers.get('Origin') != origin:
            return {'error': '请求来源不匹配'}, 403
        if request.args:
            return {'error': '不接受查询参数'}, 400
        if not ai_config().radar.enabled:
            return {'error': '语义雷达未启用'}, 409
        return None

    def radar_action(flag, *extra, timeout):
        if error := radar_request_error():
            return error
        if g.body:
            return {'error': '不接受扫描参数'}, 400
        return run_ai_task(flag, *extra, timeout=timeout, radar=True)

    @app.post('/api/ai-event/radar-scan')
    def ai_radar_scan():
        return radar_action('--radar-scan', '--force', timeout=210)

    @app.post('/api/ai-event/tech-scan')
    def ai_tech_scan():
        return radar_action('--tech-scan', timeout=60)

    @app.post('/api/ai-event/radar-settings')
    def ai_radar_settings():
        if error := radar_request_error():
            return error
        if not g.body or set(g.body) - radar_fields:
            return {'error': '雷达设置字段无效'}, 400
        try:
            ai = save_ai_event_settings(ai_config_path, g.body, cfg.state_dir, state_dir=cfg.state_dir)
        except (ValueError, OverflowError):
            return {'error': '雷达设置无效，请核对股票代码及扫描间隔'}, 400
        return {'settings': public_settings(ai, has_overrides=True)}

    @app.post('/api/ai-event/score-signals')
    def ai_score():
        if ai_config().radar.enabled:
            return {'error': '语义雷达已启用；旧版交易监测动作已停用'}, 409
        if cfg.public_url and request.headers.get('Origin') != cfg.public_url:
            return {'error':'请求来源不匹配'},403
        if request.args:
            return {'error':'不接受查询参数'},400
        if g.body:
            return {'error':'不接受参数'},400
        return run_ai_task('--score-signals')

    @app.post('/api/ai-event/premarket-scan')
    def ai_premarket():
        if ai_config().radar.enabled:
            return {'error': '语义雷达已启用；旧版交易监测动作已停用'}, 409
        if cfg.public_url and request.headers.get('Origin') != cfg.public_url:
            return {'error':'请求来源不匹配'},403
        if request.args:
            return {'error':'不接受查询参数'},400
        if g.body:
            return {'error':'不接受扫描参数'},400
        return run_ai_task('--premarket-scan','--force')

    @app.post('/api/ai-event/scan-once')
    def ai_scan():
        if ai_config().radar.enabled:
            return {'error': '语义雷达已启用；旧版交易监测动作已停用'}, 409
        # The daemon owns the incremental cursor when running, to avoid competing scans.
        monitor = dotenv_values(cfg.env, interpolate=False).get('AI_EVENT_MONITOR_ENABLED') or ''
        if monitor.strip().lower() == 'true':
            return {'error': '请让常驻监测服务接管采集；本页可刷新进度'}, 409
        return run_ai_task('--once')

    @app.post('/api/ai-event/run-backtest')
    def ai_backtest():
        if ai_config().radar.enabled:
            return {'error': '语义雷达已启用；旧版交易监测动作已停用'}, 409
        return run_ai_task('--backtest')

    @app.post('/api/ai-event/live-switch')
    def ai_switch():
        if ai_config().radar.enabled:
            return {'error': '语义雷达已启用；旧版交易监测动作已停用'}, 409
        enabled = g.body.get('enabled')
        if type(enabled) is not bool or g.body.get('confirm') is not True:
            return {'error': '请明确确认要切换的状态'}, 400
        if enabled:
            # Paper/PIT and account-specific protection qualification need operator
            # verification outside this release. Do not arm from a preview response.
            return {'error': '本版本尚未完成实盘资格验收；仅可模拟或预检'}, 409
        update_ai_event_live_enabled(cfg.env, False, cfg.state_dir)
        return dict(enabled=False, notified=notify(build_ai_live_switch_card(False)))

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
