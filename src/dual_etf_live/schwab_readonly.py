"""Strictly read-only Charles Schwab OAuth and account/market diagnostics.

This module intentionally contains ZERO order-placement, order-replacement,
or order-cancellation calls. It only supports OAuth token creation/refresh,
account, position, order history, transaction and market quote queries.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
import warnings

from dotenv import load_dotenv

from .calendar_utils import TZ_BJT
from .config import TRADABLE_ETFS, VALID_ACTUAL_SHARE_TICKERS, mask_secret

REFRESH_TOKEN_LIFETIME_SECONDS = 7 * 24 * 3600
DEFAULT_CALLBACK_URL = 'https://127.0.0.1:8182'
DEFAULT_TOKEN_PATH = Path('.schwab/token.json')
_MANAGED_ASSET_TYPES = frozenset({'EQUITY', 'ETF', 'COLLECTIVE_INVESTMENT', 'MUTUAL_FUND'})
SCHWAB_MACRO_CANDIDATES: dict[str, tuple[str, ...]] = {
    '^VIX': ('$VIX', '$VIX.X'),
    '^VIX3M': ('$VIX3M', '$VIX3M.X'),
    '^IRX': ('$IRX', '$IRX.X'),
}

_URL_ACCOUNT_HASH_RE = re.compile(r'(/accounts/)([A-Za-z0-9_-]{6,})')
_BEARER_RE = re.compile(r'(Bearer\s+)[^\s"\']+', re.IGNORECASE)
_QUERY_SECRET_RE = re.compile(r'((?:access_token|refresh_token|sign|code|client_secret)=)[^&\s"\']+', re.IGNORECASE)
_ACCT_NUM_RE = re.compile(r'("accountNumber"\s*:\s*")([^"]+)(")')


class SchwabReadOnlyError(RuntimeError):
    """Raised when Schwab config, token, or read-only API calls fail."""


@dataclass(frozen=True, repr=False)
class SchwabConfig:
    app_key: str
    app_secret: str
    callback_url: str = DEFAULT_CALLBACK_URL
    token_path: Path = DEFAULT_TOKEN_PATH
    account_hash: str | None = None

    def __repr__(self) -> str:
        return (
            f'SchwabConfig(app_key={mask_secret(self.app_key)}, '
            f'app_secret={mask_secret(self.app_secret)}, '
            f'callback_url={self.callback_url!r}, '
            f'token_path={str(self.token_path)!r}, '
            f'account_hash={mask_secret(self.account_hash)})'
        )


@dataclass(frozen=True)
class TokenHealth:
    token_path: Path
    created_at_utc: datetime
    expires_at_utc: datetime
    age_seconds: int
    remaining_seconds: int
    status: str  # 'OK' | 'WARNING' | 'EXPIRED'

    @property
    def created_at_bjt(self) -> datetime:
        return self.created_at_utc.astimezone(TZ_BJT)

    @property
    def expires_at_bjt(self) -> datetime:
        return self.expires_at_utc.astimezone(TZ_BJT)


@dataclass(frozen=True)
class AccountRef:
    account_number_masked: str
    hash_value: str


@dataclass(frozen=True)
class PositionSnapshot:
    symbol: str
    asset_type: str
    long_quantity: float
    short_quantity: float
    net_quantity: float
    average_price: float | None
    market_value: float | None
    day_pl: float | None
    day_pl_pct: float | None
    is_strategy_managed: bool
    description: str | None = None
    underlying_symbol: str | None = None
    put_call: str | None = None
    open_pl: float | None = None
    open_pl_pct: float | None = None
    cost_basis: float | None = None
    mark_price: float | None = None
    asset_sub_type: str | None = None


@dataclass(frozen=True)
class AccountSnapshot:
    account_number_masked: str
    account_hash: str
    account_type: str  # 'CASH' | 'MARGIN' | 'UNKNOWN'
    is_day_trader: bool | None
    round_trips: int | None
    liquidation_value: float | None
    cash_balance: float | None
    cash_available_for_trading: float | None
    cash_available_for_withdrawal: float | None
    settled_funds: float | None
    settled_funds_source: str | None
    unsettled_cash: float | None
    buying_power: float | None
    buying_power_non_marginable: float | None
    available_funds: float | None
    positions: list[PositionSnapshot]
    margin_balance: float | None = None
    short_balance: float | None = None
    pending_deposits: float | None = None
    is_in_call: bool | None = None
    cash_debit_call_value: float | None = None
    cash_balance_is_current: bool = True

    @property
    def strategy_shares(self) -> dict[str, int]:
        """Integer share counts aggregated per strategy-managed ETF."""
        totals: dict[str, float] = {}
        for pos in self.positions:
            if not pos.is_strategy_managed:
                continue
            totals[pos.symbol] = totals.get(pos.symbol, 0.0) + pos.net_quantity
        shares: dict[str, int] = {}
        for sym, qty in totals.items():
            if abs(qty - round(qty)) > 1e-6:
                shares[sym] = int(math.floor(qty))
            else:
                shares[sym] = int(round(qty))
        return shares

    @property
    def fractional_strategy_positions(self) -> list[PositionSnapshot]:
        totals: dict[str, list[PositionSnapshot]] = {}
        for p in self.positions:
            if p.is_strategy_managed:
                totals.setdefault(p.symbol, []).append(p)
        fractional: list[PositionSnapshot] = []
        for sym, items in totals.items():
            net = sum(p.net_quantity for p in items)
            if abs(net - round(net)) > 1e-6:
                fractional.append(items[0])
        return fractional

    @property
    def other_positions(self) -> list[PositionSnapshot]:
        return [p for p in self.positions if not p.is_strategy_managed and abs(p.net_quantity) > 1e-9]


@dataclass(frozen=True)
class QuoteSnapshot:
    symbol: str
    bid_price: float | None
    ask_price: float | None
    last_price: float | None
    mark_price: float | None
    close_price: float | None
    bid_size: int | None
    ask_size: int | None
    quote_time_ms: int | None
    spread_usd: float | None
    spread_bps: float | None
    security_status: str | None = None
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    trade_time_ms: int | None = None
    description: str | None = None
    asset_main_type: str | None = None
    asset_sub_type: str | None = None
    net_change: float | None = None
    net_percent_change: float | None = None


def mask_account_number(raw: str | None) -> str:
    if not raw:
        return '****'
    s = str(raw).strip()
    if len(s) <= 4:
        return '*' * len(s)
    return '*' * (len(s) - 4) + s[-4:]


def mask_hash(raw: str | None) -> str:
    if not raw:
        return '未设置'
    s = str(raw).strip()
    if len(s) <= 12:
        return '***'
    return f'{s[:6]}...{s[-6:]}'


def sanitize_text(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Redact credentials, account hashes, account numbers, and bearer tokens from any text."""
    out = str(text)
    for sec in secrets:
        if sec and len(sec) >= 4:
            out = out.replace(sec, '***')
    out = _URL_ACCOUNT_HASH_RE.sub(r'\1***', out)
    out = _BEARER_RE.sub(r'\1***', out)
    out = _QUERY_SECRET_RE.sub(r'\1***', out)
    out = _ACCT_NUM_RE.sub(r'\1****\3', out)
    return out


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def load_schwab_config(env_path: str | Path | None = None) -> SchwabConfig:
    """Load Schwab API settings strictly from environment / .env file."""
    target_env = Path(env_path) if env_path else Path('.env')
    if target_env.exists():
        load_dotenv(target_env, override=False, interpolate=False)

    app_key = os.getenv('SCHWAB_APP_KEY', '').strip()
    app_secret = os.getenv('SCHWAB_APP_SECRET', '').strip()
    callback_url = os.getenv('SCHWAB_CALLBACK_URL', DEFAULT_CALLBACK_URL).strip() or DEFAULT_CALLBACK_URL
    token_path_raw = os.getenv('SCHWAB_TOKEN_PATH', str(DEFAULT_TOKEN_PATH)).strip() or str(DEFAULT_TOKEN_PATH)
    account_hash = os.getenv('SCHWAB_ACCOUNT_HASH', '').strip() or None

    missing = []
    if not app_key:
        missing.append('SCHWAB_APP_KEY')
    if not app_secret:
        missing.append('SCHWAB_APP_SECRET')
    if missing:
        raise SchwabReadOnlyError(
            f'缺少必填环境变量: {", ".join(missing)}。请先复制到本地 .env 后重试（勿提交到 Git）。'
        )

    parsed = urlsplit(callback_url)
    if parsed.scheme != 'https' or not parsed.hostname:
        raise SchwabReadOnlyError(
            f'SCHWAB_CALLBACK_URL 必须是完整 HTTPS 地址（如 {DEFAULT_CALLBACK_URL}），当前值无效。'
        )

    token_path = Path(token_path_raw).expanduser()
    return SchwabConfig(
        app_key=app_key,
        app_secret=app_secret,
        callback_url=callback_url,
        token_path=token_path,
        account_hash=account_hash,
    )


def _token_lock_path(token_path: Path) -> Path:
    return Path(token_path).with_name(Path(token_path).name + '.lock')


_LOCK_STATE = threading.local()


@contextmanager
def token_file_lock(token_path: Path):
    """Re-entrant per-thread cross-process advisory flock protecting OAuth token read/refresh/write."""
    path = Path(token_path).resolve()
    held: dict[Path, int] = getattr(_LOCK_STATE, 'held', None)
    if held is None:
        held = {}
        _LOCK_STATE.held = held
    if held.get(path, 0) > 0:
        held[path] += 1
        try:
            yield
        finally:
            held[path] -= 1
        return

    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    lock_path = _token_lock_path(path)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[path] = 1
        try:
            yield
        finally:
            held.pop(path, None)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def write_token_securely(token_path: Path, token_data: dict[str, Any]) -> None:
    """Atomically write token JSON with 0600 permissions inside a 0700 directory."""
    path = Path(token_path)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass

    fd, tmp_name = tempfile.mkstemp(prefix='.token.', suffix='.tmp', dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(token_data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def make_secure_token_writer(token_path: Path, *, use_lock: bool = True) -> Callable[..., None]:
    """Return a schwab-py compatible token_write_func that enforces atomic 0600 writes."""
    def _writer(token: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        if use_lock:
            with token_file_lock(token_path):
                write_token_securely(token_path, token)
        else:
            write_token_securely(token_path, token)
    return _writer


def read_token_health(
    token_path: Path,
    *,
    now_ts: float | None = None,
    warn_hours: float = 48.0,
) -> TokenHealth:
    """Inspect creation_timestamp from a schwab-py token file without exposing any secret."""
    path = Path(token_path)
    if not path.exists():
        raise SchwabReadOnlyError(f'Token 文件不存在: {path}')
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise SchwabReadOnlyError(f'无法读取或解析 Token 文件: {path}') from exc

    if not isinstance(raw, dict) or 'creation_timestamp' not in raw:
        raise SchwabReadOnlyError('Token 文件缺少 creation_timestamp，可能已损坏，请重新授权。')

    created_ts = _to_float(raw.get('creation_timestamp'))
    if created_ts is None or created_ts <= 0:
        raise SchwabReadOnlyError('Token 文件中的 creation_timestamp 无效，请重新授权。')

    current = time.time() if now_ts is None else now_ts
    age = max(0, int(current - created_ts))
    remaining = REFRESH_TOKEN_LIFETIME_SECONDS - age
    created_utc = datetime.fromtimestamp(created_ts, tz=timezone.utc)
    expires_utc = created_utc + timedelta(seconds=REFRESH_TOKEN_LIFETIME_SECONDS)

    if remaining <= 0:
        status = 'EXPIRED'
    elif remaining <= int(warn_hours * 3600):
        status = 'WARNING'
    else:
        status = 'OK'

    return TokenHealth(
        token_path=path,
        created_at_utc=created_utc,
        expires_at_utc=expires_utc,
        age_seconds=age,
        remaining_seconds=remaining,
        status=status,
    )


def _import_schwab():
    """Import schwab-py while suppressing known noisy upstream deprecation banners."""
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='.*schwab-py 2.0 is coming.*')
        warnings.filterwarnings('ignore', message='.*httpx module is deprecated.*')
        warnings.filterwarnings('ignore', message='.*websockets\\.legacy is deprecated.*')
        import schwab.auth as schwab_auth
        from schwab.client import Client as SchwabClient
    return schwab_auth, SchwabClient


def _wrap_session_refresh_with_lock(session: Any, token_path: Path) -> None:
    """Serialize OAuth refresh_token calls across processes to avoid refresh-token rotation races."""
    orig_refresh = getattr(session, 'refresh_token', None)
    if not callable(orig_refresh):
        return

    def _locked_refresh(url: str, refresh_token: str | None = None, **kwargs: Any):
        with token_file_lock(token_path):
            # Re-read disk token: if a peer process already refreshed it recently, reuse it
            try:
                disk_raw = json.loads(token_path.read_text(encoding='utf-8'))
                disk_tok = disk_raw.get('token') if isinstance(disk_raw, dict) else None
                if isinstance(disk_tok, dict):
                    disk_exp = _to_float(disk_tok.get('expires_at'))
                    if disk_exp is not None and disk_exp > time.time() + 300:
                        session.token = disk_tok
                        return disk_tok
                    if disk_tok.get('refresh_token'):
                        refresh_token = disk_tok['refresh_token']
            except Exception:
                pass
            return orig_refresh(url, refresh_token=refresh_token, **kwargs)

    session.refresh_token = _locked_refresh


def create_readonly_client(
    cfg: SchwabConfig,
    *,
    auth_mode: str = 'existing',  # 'existing' | 'browser' | 'manual'
    reauth: bool = False,
    callback_timeout: float = 300.0,
    interactive: bool = True,
):
    """Build an authenticated schwab-py Client using locked, atomic 0600 token persistence."""
    schwab_auth, _ = _import_schwab()
    writer_locked = make_secure_token_writer(cfg.token_path, use_lock=True)

    if auth_mode == 'existing' and not reauth:
        if not cfg.token_path.exists():
            raise SchwabReadOnlyError(
                f'尚未找到本地 Token 文件（{cfg.token_path}）。\n'
                '请先执行首次 OAuth 授权：\n'
                '  uv run schwab-check --auth          # 自动拉起本地 HTTPS 回调\n'
                '  uv run schwab-check --manual-auth   # 浏览器登录后手动粘贴回调 URL（适合远程/无浏览器环境）'
            )

        def _loader() -> dict[str, Any]:
            with token_file_lock(cfg.token_path):
                return json.loads(cfg.token_path.read_text(encoding='utf-8'))

        # Inside _locked_refresh, token_file_lock is already held -> use unlocked atomic writer inside session
        writer_unlocked = make_secure_token_writer(cfg.token_path, use_lock=False)
        client = schwab_auth.client_from_access_functions(
            api_key=cfg.app_key,
            app_secret=cfg.app_secret,
            token_read_func=_loader,
            token_write_func=writer_unlocked,
            asyncio=False,
            enforce_enums=True,
        )
        _wrap_session_refresh_with_lock(getattr(client, 'session', None), cfg.token_path)
        return client

    cfg.token_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cfg.token_path.parent, 0o700)
    except OSError:
        pass

    if auth_mode == 'manual':
        client = schwab_auth.client_from_manual_flow(
            api_key=cfg.app_key,
            app_secret=cfg.app_secret,
            callback_url=cfg.callback_url,
            token_path=str(cfg.token_path),
            token_write_func=writer_locked,
            enforce_enums=True,
        )
        _wrap_session_refresh_with_lock(getattr(client, 'session', None), cfg.token_path)
        return client

    if auth_mode == 'browser':
        client = schwab_auth.client_from_login_flow(
            api_key=cfg.app_key,
            app_secret=cfg.app_secret,
            callback_url=cfg.callback_url,
            token_path=str(cfg.token_path),
            token_write_func=writer_locked,
            enforce_enums=True,
            callback_timeout=callback_timeout,
            interactive=interactive,
        )
        _wrap_session_refresh_with_lock(getattr(client, 'session', None), cfg.token_path)
        return client

    raise SchwabReadOnlyError(f'不支持的认证模式: {auth_mode}')


def _check_http_ok(resp: Any, action_label: str, *, secrets: Iterable[str | None] = ()) -> Any:
    status = getattr(resp, 'status_code', None)
    if status != 200:
        body = ''
        try:
            body = sanitize_text(str(resp.text)[:240], secrets=secrets)
        except Exception:
            pass
        raise SchwabReadOnlyError(f'{action_label} 失败（HTTP {status}）: {body}')
    try:
        return resp.json()
    except Exception as exc:
        raise SchwabReadOnlyError(f'{action_label} 返回的 JSON 无法解析') from exc


def parse_account_refs(payload: Any) -> list[AccountRef]:
    if not isinstance(payload, list):
        raise SchwabReadOnlyError('get_account_numbers 返回格式异常')
    refs: list[AccountRef] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        hash_val = str(item.get('hashValue', '')).strip()
        acct_num = str(item.get('accountNumber', '')).strip()
        if not hash_val:
            continue
        refs.append(AccountRef(mask_account_number(acct_num), hash_val))
    if not refs:
        raise SchwabReadOnlyError('未查到任何已授权的嘉信账户，请检查 OAuth 授权页面是否勾选了账户。')
    return refs


def select_account_ref(refs: list[AccountRef], configured_hash: str | None) -> AccountRef:
    if configured_hash:
        for ref in refs:
            if ref.hash_value == configured_hash:
                return ref
        raise SchwabReadOnlyError(
            'SCHWAB_ACCOUNT_HASH 未匹配任何已授权账户。请核对 .env 中的 SCHWAB_ACCOUNT_HASH，'
            '或先清空后运行 `uv run schwab-check --show-account-hash` 查看可用账户。'
        )
    return refs[0]


def _code(value: Any) -> str:
    return value.strip().upper() if isinstance(value, str) else ''


def parse_account_snapshot(
    payload: dict[str, Any],
    account_hash: str,
    *,
    managed_tickers: tuple[str, ...] = VALID_ACTUAL_SHARE_TICKERS,
) -> AccountSnapshot:
    sec = payload.get('securitiesAccount') if isinstance(payload, dict) else None
    if not isinstance(sec, dict):
        raise SchwabReadOnlyError('账户详情返回中缺少 securitiesAccount 字段')

    acct_type = str(sec.get('type') or 'UNKNOWN').strip().upper()
    acct_num_masked = mask_account_number(sec.get('accountNumber'))
    is_day_trader = sec.get('isDayTrader') if isinstance(sec.get('isDayTrader'), bool) else None
    round_trips = _to_int(sec.get('roundTrips'))

    cur = sec.get('currentBalances') if isinstance(sec.get('currentBalances'), dict) else {}
    init = sec.get('initialBalances') if isinstance(sec.get('initialBalances'), dict) else {}

    def _pick_cur(*keys: str) -> float | None:
        for k in keys:
            val = _to_float(cur.get(k))
            if val is not None:
                return val
        return None

    def _pick_any(*keys: str) -> float | None:
        val = _pick_cur(*keys)
        if val is not None:
            return val
        for k in keys:
            val = _to_float(init.get(k))
            if val is not None:
                return val
        return None

    liquidation_value = _pick_any('liquidationValue', 'accountValue')
    cur_cash = _pick_cur('cashBalance', 'totalCash')
    cash_balance_is_current = cur_cash is not None
    cash_balance = cur_cash if cash_balance_is_current else _pick_any('cashBalance', 'totalCash')

    cash_avail_trade = _pick_cur('cashAvailableForTrading', 'availableFunds')
    if cash_avail_trade is None:
        cash_avail_trade = _pick_any('cashAvailableForTrading', 'availableFunds')
    cash_avail_withdraw = _pick_cur('cashAvailableForWithdrawal')
    unsettled_cash = _pick_cur('unsettledCash')
    buying_power = _pick_cur('buyingPower')
    if buying_power is None:
        buying_power = _pick_any('buyingPower')
    buying_power_non_margin = _pick_cur('buyingPowerNonMarginableTrade', 'availableFundsNonMarginableTrade')
    available_funds = _pick_cur('availableFunds')
    margin_balance = _pick_cur('marginBalance')
    short_balance = _pick_cur('shortBalance')
    pending_deposits = _pick_cur('pendingDeposits')
    cash_debit_call_value = _pick_cur('cashDebitCallValue', 'regTCall', 'maintenanceCall')
    is_in_call = cur.get('isInCall') if isinstance(cur.get('isInCall'), bool) else (
        init.get('isInCall') if isinstance(init.get('isInCall'), bool) else None
    )

    settled_funds: float | None = None
    settled_source: str | None = None
    if _to_float(cur.get('settledFunds')) is not None:
        settled_funds = _to_float(cur.get('settledFunds'))
        settled_source = 'currentBalances.settledFunds'
    elif cash_avail_withdraw is not None:
        settled_funds = cash_avail_withdraw
        settled_source = 'currentBalances.cashAvailableForWithdrawal'
    elif cur_cash is not None and unsettled_cash is not None:
        settled_funds = max(0.0, cur_cash - abs(unsettled_cash))
        settled_source = '估算(cashBalance - |unsettledCash|)'

    raw_positions = sec.get('positions') if isinstance(sec.get('positions'), list) else []
    managed_set = set(managed_tickers)
    positions: list[PositionSnapshot] = []
    for item in raw_positions:
        if not isinstance(item, dict):
            continue
        inst = item.get('instrument') if isinstance(item.get('instrument'), dict) else {}
        symbol = str(inst.get('symbol') or '').strip().upper()
        if not symbol:
            continue
        asset_type = str(inst.get('assetType') or 'UNKNOWN').strip().upper()
        long_qty = _to_float(item.get('longQuantity')) or 0.0
        short_qty = _to_float(item.get('shortQuantity')) or 0.0
        net_qty = long_qty - short_qty
        is_managed = symbol in managed_set and asset_type in _MANAGED_ASSET_TYPES
        avg = _to_float(item.get('averagePrice'))
        if avg is None:
            avg = _to_float(item.get('averageLongPrice' if long_qty > 0 else 'averageShortPrice'))
        units = abs(net_qty) * (100 if asset_type == 'OPTION' else 1)
        basis = avg * units if avg is not None and abs(net_qty) > 1e-9 else None
        value = _to_float(item.get('marketValue'))
        long_pl = _to_float(item.get('longOpenProfitLoss'))
        short_pl = _to_float(item.get('shortOpenProfitLoss'))
        pnl = None
        if long_qty and short_qty:
            if long_pl is not None and short_pl is not None:
                pnl = long_pl + short_pl
        elif long_qty:
            pnl = long_pl
        elif short_qty:
            pnl = short_pl
        if pnl is None and basis is not None and value is not None:
            pnl = value - basis if net_qty > 0 else basis - abs(value)
        positions.append(
            PositionSnapshot(
                symbol=symbol,
                asset_type=asset_type,
                long_quantity=long_qty,
                short_quantity=short_qty,
                net_quantity=net_qty,
                average_price=avg, market_value=value,
                description=inst.get('description'),
                underlying_symbol=_code(inst.get('underlyingSymbol')) or None,
                put_call=_code(inst.get('putCall')) or None,
                asset_sub_type=_code(inst.get('assetSubType')) or None,
                cost_basis=basis, open_pl=pnl,
                open_pl_pct=100 * pnl / basis if pnl is not None and basis and basis > 1e-9 else None,
                mark_price=abs(value) / units if value is not None and abs(net_qty) > 1e-9 else None,
                day_pl=_to_float(item.get('currentDayProfitLoss')),
                day_pl_pct=_to_float(item.get('currentDayProfitLossPercentage')),
                is_strategy_managed=is_managed,
            )
        )
    positions.sort(key=lambda p: (not p.is_strategy_managed, p.symbol))

    return AccountSnapshot(
        account_number_masked=acct_num_masked,
        account_hash=account_hash,
        account_type=acct_type,
        is_day_trader=is_day_trader,
        round_trips=round_trips,
        liquidation_value=liquidation_value,
        cash_balance=cash_balance,
        cash_available_for_trading=cash_avail_trade,
        cash_available_for_withdrawal=cash_avail_withdraw,
        settled_funds=settled_funds,
        settled_funds_source=settled_source,
        unsettled_cash=unsettled_cash,
        buying_power=buying_power,
        buying_power_non_marginable=buying_power_non_margin,
        available_funds=available_funds,
        positions=positions,
        margin_balance=margin_balance,
        short_balance=short_balance,
        pending_deposits=pending_deposits,
        is_in_call=is_in_call,
        cash_debit_call_value=cash_debit_call_value,
        cash_balance_is_current=cash_balance_is_current,
    )


def parse_quotes(payload: Any, symbols: list[str]) -> list[QuoteSnapshot]:
    if not isinstance(payload, dict):
        raise SchwabReadOnlyError('get_quotes 返回格式异常')
    results: list[QuoteSnapshot] = []
    for sym in symbols:
        entry = payload.get(sym)
        if not isinstance(entry, dict):
            continue
        q = entry.get('quote') if isinstance(entry.get('quote'), dict) else {}
        ref = entry.get('reference') if isinstance(entry.get('reference'), dict) else {}
        bid = _to_float(q.get('bidPrice'))
        ask = _to_float(q.get('askPrice'))
        last = _to_float(q.get('lastPrice'))
        mark = _to_float(q.get('mark'))
        close = _to_float(q.get('closePrice'))
        open_px = _to_float(q.get('openPrice'))
        high_px = _to_float(q.get('highPrice'))
        low_px = _to_float(q.get('lowPrice'))
        sec_status_raw = q.get('securityStatus') or ref.get('securityStatus')
        sec_status = str(sec_status_raw).strip() if sec_status_raw else None
        spread_usd = None
        spread_bps = None
        if bid is not None and ask is not None and bid > 0 and ask > 0:
            spread_usd = ask - bid
            mid = (ask + bid) / 2.0
            if mid > 0:
                spread_bps = spread_usd / mid * 10000.0
        results.append(
            QuoteSnapshot(
                symbol=sym,
                bid_price=bid,
                ask_price=ask,
                last_price=last,
                mark_price=mark,
                close_price=close,
                bid_size=_to_int(q.get('bidSize')),
                ask_size=_to_int(q.get('askSize')),
                quote_time_ms=_to_int(q.get('quoteTime')),
                spread_usd=spread_usd,
                spread_bps=spread_bps,
                security_status=sec_status,
                open_price=open_px,
                high_price=high_px,
                low_price=low_px,
                trade_time_ms=_to_int(q.get('tradeTime')),
                description=ref.get('description'),
                asset_main_type=_code(entry.get('assetMainType')) or None,
                asset_sub_type=_code(entry.get('assetSubType')) or None,
                net_change=_to_float(q.get('netChange')),
                net_percent_change=_to_float(q.get('netPercentChange')),
            )
        )
    return results


def _fetch_account(client, configured_account_hash, managed_tickers):
    _, schwab_client_cls = _import_schwab()

    refs_payload = _check_http_ok(client.get_account_numbers(), '获取账户列表')
    refs = parse_account_refs(refs_payload)
    selected = select_account_ref(refs, configured_account_hash)

    acct_payload = _check_http_ok(
        client.get_account(
            selected.hash_value,
            fields=[schwab_client_cls.Account.Fields.POSITIONS],
        ),
        '获取账户余额与持仓',
        secrets=(selected.hash_value,),
    )
    account = parse_account_snapshot(acct_payload, selected.hash_value, managed_tickers=managed_tickers)

    return refs, account


def fetch_account_snapshot(client, *, configured_account_hash=None,
                           managed_tickers=VALID_ACTUAL_SHARE_TICKERS) -> AccountSnapshot:
    return _fetch_account(client, configured_account_hash, managed_tickers)[1]


def fetch_readonly_diagnostics(
    client: Any,
    *,
    configured_account_hash: str | None = None,
    symbols: list[str] | None = None,
    managed_tickers: tuple[str, ...] = VALID_ACTUAL_SHARE_TICKERS,
) -> tuple[list[AccountRef], AccountSnapshot, list[QuoteSnapshot]]:
    refs, account = _fetch_account(client, configured_account_hash, managed_tickers)
    _, schwab_client_cls = _import_schwab()
    quote_symbols = list(dict.fromkeys(s.strip().upper() for s in (symbols or list(TRADABLE_ETFS)) if s.strip()))
    quotes_payload = _check_http_ok(
        client.get_quotes(
            quote_symbols,
            fields=[schwab_client_cls.Quote.Fields.QUOTE, schwab_client_cls.Quote.Fields.REFERENCE],
        ),
        '获取实时盘口报价',
    )
    quotes = parse_quotes(quotes_payload, quote_symbols)
    return refs, account, quotes


def fetch_macro_quotes_resilient(
    client: Any,
    keys: tuple[str, ...] = ('^VIX', '^VIX3M'),
    *,
    secrets: Iterable[str | None] = (),
) -> dict[str, QuoteSnapshot]:
    """Fetch Schwab macro index quotes without allowing unsupported .X aliases to HTTP-400 a batch.

    First queries primary symbols (e.g. $VIX, $VIX3M); for any missing index, probes
    candidates individually inside try/except so legacy/unsupported aliases never break
    other indices or the ETF quote batch.
    """
    _, schwab_client_cls = _import_schwab()
    fields = [schwab_client_cls.Quote.Fields.QUOTE, schwab_client_cls.Quote.Fields.REFERENCE]

    def _has_price(q: QuoteSnapshot) -> bool:
        return any(
            v is not None and math.isfinite(v) and v > 0
            for v in (q.last_price, q.mark_price, q.close_price)
        )

    out: dict[str, QuoteSnapshot] = {}
    primaries = [SCHWAB_MACRO_CANDIDATES[k][0] for k in keys if k in SCHWAB_MACRO_CANDIDATES]
    if primaries:
        try:
            payload = _check_http_ok(
                client.get_quotes(primaries, fields=fields),
                '获取宏观指数行情',
                secrets=secrets,
            )
            for q in parse_quotes(payload, primaries):
                if _has_price(q):
                    out[q.symbol] = q
        except Exception:
            pass

    for k in keys:
        cands = SCHWAB_MACRO_CANDIDATES.get(k, ())
        if any(c in out for c in cands):
            continue
        for c in cands:
            try:
                payload = _check_http_ok(
                    client.get_quotes([c], fields=fields),
                    f'探测宏观指数 {c}',
                    secrets=secrets,
                )
                for q in parse_quotes(payload, [c]):
                    if _has_price(q):
                        out[q.symbol] = q
                if c in out:
                    break
            except Exception:
                continue
    return out


def enrich_positions_with_quotes(client, positions, *, secrets=()) -> list[PositionSnapshot]:
    positions = list(positions)
    symbols = list(dict.fromkeys(p.symbol for p in positions
                                 if p.asset_type in _MANAGED_ASSET_TYPES or p.asset_type == 'OPTION'))
    quotes = {}
    for i in range(0, len(symbols), 50):
        batch = symbols[i:i + 50]
        try:
            _, sdk = _import_schwab()
            resp = client.get_quotes(batch, fields=[sdk.Quote.Fields.QUOTE, sdk.Quote.Fields.REFERENCE])
            payload = _check_http_ok(resp, '读取持仓报价', secrets=secrets)
            quotes.update((q.symbol, q) for q in parse_quotes(payload, batch))
        except Exception:
            # Quotes are optional; retain the account snapshot for this batch.
            continue
    result = []
    for p in positions:
        q = quotes.get(p.symbol)
        if q:
            px = q.mark_price or q.last_price or q.close_price
            p = replace(p, description=p.description or q.description,
                        asset_sub_type=p.asset_sub_type or q.asset_sub_type,
                        # Keep valuation and market value on the same broker snapshot.
                        mark_price=p.mark_price if p.mark_price is not None and p.mark_price > 0
                        else (px if px and px > 0 else None))
        result.append(p)
    return result


ACTIVE_ORDER_STATUSES = frozenset({
    'AWAITING_PARENT_ORDER', 'AWAITING_CONDITION', 'AWAITING_STOP_CONDITION',
    'AWAITING_MANUAL_REVIEW', 'ACCEPTED', 'AWAITING_UR_OUT', 'PENDING_ACTIVATION',
    'QUEUED', 'WORKING', 'PENDING_CANCEL', 'PENDING_REPLACE', 'NEW',
    'AWAITING_RELEASE_TIME', 'PENDING_ACKNOWLEDGEMENT', 'PENDING_RECALL',
})
_BUY_SIDES = frozenset({'BUY', 'BUY_TO_OPEN', 'BUY_TO_COVER'})


@dataclass(frozen=True)
class OrderSnapshot:
    order_id_masked: str
    symbol: str
    description: str | None
    asset_type: str
    underlying_symbol: str | None
    instruction: str
    order_type: str
    duration: str
    status: str
    is_active: bool
    is_strategy_managed: bool
    quantity: float
    filled_quantity: float
    remaining_quantity: float
    limit_price: float | None
    stop_price: float | None
    avg_fill_price: float | None
    estimated_open_buy_usd: float | None
    entered_time: str | None
    close_time: str | None
    leg_count: int = 1

    @property
    def is_open_buy(self):
        return self.is_active and self.remaining_quantity > 0 and bool(_BUY_SIDES.intersection(self.instruction.split(' / ')))


def _records(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _instrument(item):
    inst = item.get('instrument')
    return inst if isinstance(inst, dict) else {}


def _fill_price(order):
    amount = count = 0.0
    for activity in _records(order.get('orderActivityCollection')):
        for fill in _records(activity.get('executionLegs')):
            qty, price = _to_float(fill.get('quantity')), _to_float(fill.get('price'))
            if qty and qty > 0 and price is not None:
                amount += qty * price
                count += qty
    return amount / count if count else None


def parse_orders(payload: Any, *, managed_tickers=VALID_ACTUAL_SHARE_TICKERS) -> list[OrderSnapshot]:
    orders = []
    for raw in _records(payload):
        legs = _records(raw.get('orderLegCollection'))
        if not legs:
            continue
        instruments = [_instrument(leg) for leg in legs]
        primary = instruments[0]
        symbols = [_code(inst.get('symbol')) for inst in instruments]
        assets = [_code(inst.get('assetType')) for inst in instruments]
        managed = any(s in managed_tickers and a in _MANAGED_ASSET_TYPES for s, a in zip(symbols, assets))
        sides = [_code(leg.get('instruction')) for leg in legs]
        qty = _to_float(raw.get('quantity'))
        if qty is None:
            qty = _to_float(legs[0].get('quantity')) or 0.0
        filled = _to_float(raw.get('filledQuantity')) or 0.0
        remaining = _to_float(raw.get('remainingQuantity'))
        remaining = max(0.0, qty - filled if remaining is None else remaining)
        status = _code(raw.get('status'))
        active = status in ACTIVE_ORDER_STATUSES
        limit, stop = _to_float(raw.get('price')), _to_float(raw.get('stopPrice'))
        px = limit or stop
        estimate = None
        if active and not managed and remaining and _BUY_SIDES.intersection(sides) and px and px > 0:
            estimate = remaining * px * (100 if 'OPTION' in assets else 1)
        orders.append(OrderSnapshot(
            order_id_masked=mask_account_number(str(raw.get('orderId') or '')),
            symbol=' / '.join(dict.fromkeys(symbols)), description=primary.get('description'),
            asset_type=assets[0], underlying_symbol=_code(primary.get('underlyingSymbol')) or None,
            instruction=' / '.join(dict.fromkeys(sides)), order_type=_code(raw.get('orderType')),
            duration=_code(raw.get('duration')), status=status, is_active=active, is_strategy_managed=managed,
            quantity=qty, filled_quantity=filled, remaining_quantity=remaining, limit_price=limit,
            stop_price=stop, avg_fill_price=_fill_price(raw), estimated_open_buy_usd=estimate,
            entered_time=raw.get('enteredTime'), close_time=raw.get('closeTime'), leg_count=len(legs)))
    return sorted(orders, key=lambda o: o.entered_time or o.close_time or '', reverse=True)


def _history_window(days, now_utc):
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return now - timedelta(days=max(1, min(int(days), 360))), now + timedelta(minutes=5)


def fetch_account_orders(client, account_hash, *, days=30, managed_tickers=VALID_ACTUAL_SHARE_TICKERS,
                         now_utc=None, max_results=500, secrets=()) -> list[OrderSnapshot]:
    start, end = _history_window(days, now_utc)
    response = client.get_orders_for_account(account_hash, max_results=max_results,
                                             from_entered_datetime=start, to_entered_datetime=end)
    payload = _check_http_ok(response, '读取委托', secrets=(account_hash, *secrets))
    if not isinstance(payload, list):
        raise SchwabReadOnlyError('委托格式异常')
    return parse_orders(payload, managed_tickers=managed_tickers)


@dataclass(frozen=True)
class TransactionSnapshot:
    time: str | None
    trade_date: str | None
    tx_type: str
    symbol: str | None
    asset_type: str | None
    description: str | None
    action: str
    quantity: float | None
    price: float | None
    net_amount: float | None
    fees: float
    is_strategy_managed: bool
    activity_id: str | None = None


def _transaction_action(kind, symbol, quantity, net):
    if kind == 'TRADE':
        if quantity:
            return 'BUY' if quantity > 0 else 'SELL'
        return 'SELL' if (net or 0) > 0 else 'BUY'
    if kind == 'DIVIDEND_OR_INTEREST':
        return 'DIVIDEND' if symbol else 'INTEREST'
    if kind in ('ACH_RECEIPT', 'WIRE_IN', 'CASH_RECEIPT'):
        return 'DEPOSIT'
    if kind in ('ACH_DISBURSEMENT', 'WIRE_OUT', 'CASH_DISBURSEMENT'):
        return 'WITHDRAWAL'
    if kind in ('ELECTRONIC_FUND', 'JOURNAL') and net:
        return 'DEPOSIT' if net > 0 else 'WITHDRAWAL'
    return 'OTHER'


def parse_transactions(payload: Any, *, managed_tickers=VALID_ACTUAL_SHARE_TICKERS) -> list[TransactionSnapshot]:
    transactions = []
    for raw in _records(payload):
        fees = 0.0
        security = {}
        for item in _records(raw.get('transferItems')):
            inst = _instrument(item)
            if item.get('feeType'):
                fees += abs(_to_float(item.get('cost')) or 0.0)
            elif not security and _code(inst.get('assetType')) != 'CURRENCY' and _code(inst.get('symbol')):
                security = item
        inst = _instrument(security)
        symbol = _code(inst.get('symbol')) or None
        asset = _code(inst.get('assetType')) or None
        kind = _code(raw.get('type'))
        qty, net = _to_float(security.get('amount')), _to_float(raw.get('netAmount'))
        managed = symbol in managed_tickers and (asset in _MANAGED_ASSET_TYPES or kind == 'DIVIDEND_OR_INTEREST')
        transactions.append(TransactionSnapshot(
            time=raw.get('time'), trade_date=raw.get('tradeDate'), tx_type=kind, symbol=symbol, asset_type=asset,
            description=inst.get('description') or raw.get('description'),
            action=_transaction_action(kind, symbol, qty, net), quantity=qty, price=_to_float(security.get('price')),
            net_amount=net, fees=fees, is_strategy_managed=managed,
            activity_id=str(raw.get('activityId') or '').strip() or None))
    return sorted(transactions, key=lambda t: t.time or t.trade_date or '', reverse=True)


def fetch_account_transactions(client, account_hash, *, days=90, managed_tickers=VALID_ACTUAL_SHARE_TICKERS,
                               now_utc=None, secrets=()) -> list[TransactionSnapshot]:
    start, end = _history_window(days, now_utc)
    response = client.get_transactions(account_hash, start_date=start, end_date=end)
    payload = _check_http_ok(response, '读取交易流水', secrets=(account_hash, *secrets))
    if not isinstance(payload, list):
        raise SchwabReadOnlyError('流水格式异常')
    return parse_transactions(payload, managed_tickers=managed_tickers)


def fetch_account_transactions_range(client, account_hash, *, days=720, managed_tickers=VALID_ACTUAL_SHARE_TICKERS,
                                     now_utc=None, secrets=()) -> tuple[list[TransactionSnapshot], bool]:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    result, seen = [], set()
    days = min(720, max(1, int(days)))
    for offset in range(0, days, 360):
        try:
            batch = fetch_account_transactions(client, account_hash, days=min(360, days-offset),
                                               now_utc=now-timedelta(days=offset), managed_tickers=managed_tickers,
                                               secrets=secrets)
        except Exception:
            if not offset:
                raise
            return result, True
        # The five-minute overlap must not double-count fills. Keep identical anonymous fills within a batch.
        keys = set()
        for tx in batch:
            key = (tx.activity_id,) if tx.activity_id else (
                tx.time, tx.trade_date, tx.tx_type, tx.symbol, tx.quantity, tx.net_amount)
            if key not in seen and not (tx.activity_id and key in keys):
                result.append(tx)
            keys.add(key)
        seen.update(keys)
    return sorted(result, key=lambda t: t.time or t.trade_date or '', reverse=True), False


def parse_daily_price_history(payload: Any) -> dict[date, float]:
    closes = {}
    for candle in _records(payload.get('candles') if isinstance(payload, dict) else None):
        ms, close = _to_float(candle.get('datetime')), _to_float(candle.get('close'))
        if ms is None or close is None or close <= 0:
            continue
        try:
            # Daily timestamps label sessions; midnight UTC must not shift into the prior ET day.
            closes[datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date()] = close
        except (ValueError, OverflowError, OSError):
            continue
    return dict(sorted(closes.items()))


def fetch_daily_price_history(client, symbol, *, days=740, now_utc=None, secrets=()) -> dict[date, float]:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    response = client.get_price_history_every_day(
        symbol, start_datetime=now-timedelta(days=min(760, max(7, int(days)))),
        end_datetime=now+timedelta(days=1), need_extended_hours_data=False)
    return parse_daily_price_history(_check_http_ok(response, '读取历史日线', secrets=secrets))


def fetch_daily_price_histories(client, symbols, *, days=740, now_utc=None, secrets=()) -> dict[str, dict[date, float]]:
    histories = {}
    for symbol in dict.fromkeys(symbols):
        try:
            histories[symbol] = fetch_daily_price_history(client, symbol, days=days, now_utc=now_utc, secrets=secrets)
        except Exception:
            histories[symbol] = {}
    return histories


DailyBars = dict[date, tuple[float, float, float, float]]


def parse_daily_ohlc_history(payload: Any) -> DailyBars:
    bars = {}
    for candle in _records(payload.get('candles') if isinstance(payload, dict) else None):
        ms, o, h, l, c = (_to_float(candle.get(k)) for k in ('datetime','open','high','low','close'))
        if None in (ms, o, h, l, c) or min(o, h, l, c) <= 0 or h < l:
            continue
        if max(o, c) > h * 1.005 or min(o, c) < l * .995:
            continue
        try:
            day = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date()
        except (ValueError, OverflowError, OSError):
            continue
        bars[day] = (o, max(h, o, c), min(l, o, c), c)
    return dict(sorted(bars.items()))


def fetch_daily_ohlc_history(client, symbol: str, *, start_date: date, end_date: date,
                             secrets: Iterable[str | None] = ()) -> DailyBars:
    start = datetime.combine(start_date, datetime.min.time(), timezone.utc) - timedelta(days=1)
    end = datetime.combine(end_date, datetime.min.time(), timezone.utc) + timedelta(days=2, seconds=-1)
    response = client.get_price_history_every_day(symbol, start_datetime=start, end_datetime=end,
                                                  need_extended_hours_data=False)
    return parse_daily_ohlc_history(_check_http_ok(response, f'读取 {symbol} 历史日线 OHLC', secrets=secrets))


def make_schwab_ohlc_fallback(client_or_factory: Any, *, secrets: Iterable[str | None] = ()) -> Callable[[str, date, date], DailyBars]:
    resolved = False
    client = None

    def fetch(symbol, start_date, end_date):
        nonlocal resolved, client
        if symbol == '^IRX':
            return {}  # Broker yield units may differ by 10x.
        if not resolved:
            resolved = True
            try:
                client = client_or_factory() if callable(client_or_factory) else client_or_factory
            except Exception:
                return {}
        if client is None:
            return {}
        best = {}
        for candidate in SCHWAB_MACRO_CANDIDATES.get(symbol, (symbol,)):
            try:
                bars = fetch_daily_ohlc_history(client, candidate, start_date=start_date,
                                                end_date=end_date, secrets=secrets)
                if end_date in bars and (start_date >= end_date or any(d < end_date for d in bars)):
                    return bars
                if bars and not best:
                    best = bars
            except Exception:
                continue  # Unsupported aliases must not prevent trying the next source.
        return best

    return fetch
