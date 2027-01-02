"""Validated event-worker settings, intentionally separate from config.yaml."""
from dataclasses import asdict, dataclass, field, fields
import fcntl
import math
import os
from pathlib import Path
import tempfile
import re
from urllib.parse import urlsplit
from dataclasses import replace
from ..llm_brief import load_llm_config, is_valid_model_id, LLM_REASONING_EFFORTS

from dotenv import dotenv_values
import yaml

LIVE_FLAG = 'AI_EVENT_LIVE_TRADING_ENABLED'
DEFAULT_RADAR_SYMBOLS = (
    'NVDA', 'TSLA', 'AAPL', 'MSFT', 'AMZN', 'GOOGL', 'META', 'AMD', 'AVGO', 'ASML',
    'MU', 'PLTR', 'VRT', 'VST', 'COIN', 'MSTR', 'SOFI', 'RIVN', 'NIO', 'CRCL',
)
RADAR_AI_INTERVAL_FIELDS = (
    'premarket_early_interval_minutes', 'premarket_peak_interval_minutes',
    'intraday_interval_minutes', 'afterhours_interval_minutes', 'overnight_interval_minutes',
)
_TICKER = re.compile(r'[A-Z][A-Z0-9.-]{0,9}')


def normalize_radar_symbols(value):
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 40:
        raise ValueError('雷达自选股须提供 1–40 个股票代码')
    symbols = []
    for token in value:
        symbol = token.strip().upper() if isinstance(token, str) and token.isascii() else ''
        if not _TICKER.fullmatch(symbol):
            raise ValueError('雷达自选股含无效股票代码')
        if symbol not in symbols:
            symbols.append(symbol)
    return tuple(symbols)


@dataclass(frozen=True)
class MonitorConfig:
    idle_seconds: int = 90
    active_seconds: int = 20
    burst_seconds: int = 5
    schedule_file: str = ''
    trading_day_only: bool = True
    preopen_minutes: int = 65
    postclose_minutes: int = 0


@dataclass(frozen=True)
class FilterConfig:
    min_pre_score: int = 55
    max_breaking_age_minutes: int = 45
    max_overnight_age_minutes: int = 240


@dataclass(frozen=True)
class AnalysisConfig:
    calls_per_hour: int = 20
    min_confidence: float = .68


@dataclass(frozen=True)
class DecisionConfig:
    priced_in_veto_threshold: float = .70
    min_rr_ratio: float = 1.5
    max_spread_bps: float = 35.
    max_hold_trading_days: int = 3
    entry_timing_mode: str = 'auto'
    min_rth_confirm_minutes: int = 0
    underlying_take_profit_pct: float = 5.0
    underlying_stop_loss_pct: float = 2.5
    stop_limit_buffer_pct: float = .5


@dataclass(frozen=True)
class RiskConfig:
    budget_usd: float = 500.
    default_shares: int = 1
    max_shares_per_trade: int = 2
    max_open_positions: int = 3
    max_daily_trades: int = 3
    max_daily_underlyings: int = 3
    max_daily_loss_usd: float = 40.
    max_daily_loss_pct: float = .08
    cooldown_minutes_per_ticker: int = 240
    pdt_guard_enabled: bool = True


@dataclass(frozen=True)
class ExecutionConfig:
    require_dedicated_account: bool = True
    protection_style: str = 'trigger_oco'
    allow_standalone_stop_fallback: bool = True
    min_paper_trades_before_live: int = 3
    min_paper_days_before_live: int = 5
    stop_order_type: str = 'STOP_LIMIT'


@dataclass(frozen=True)
class BacktestConfig:
    slippage_bps: float = 8.
    fees_per_order_usd: float = .02


@dataclass(frozen=True)
class WebSearchConfig:
    enabled: bool = False
    model: str = 'gpt-6.3-astra'
    timeout_seconds: float = 90.
    premarket_enabled: bool = True
    premarket_time_et: str = '08:40'
    premarket_lookback_hours: int = 48
    premarket_lookahead_days: int = 7
    intraday_enabled: bool = True
    intraday_min_score: int = 70
    calls_per_hour: int = 4
    calls_per_day: int = 12
    ticker_cooldown_minutes: int = 20
    reversal_policy: str = 'close_only'
    reversal_min_confidence: float = .75


@dataclass(frozen=True)
class RadarConfig:
    enabled: bool = False
    watchlist_symbols: tuple = DEFAULT_RADAR_SYMBOLS
    tech_interval_active_minutes: int = 5
    tech_interval_idle_minutes: int = 30
    premarket_early_interval_minutes: int = 30
    premarket_peak_interval_minutes: int = 15
    intraday_interval_minutes: int = 15
    afterhours_interval_minutes: int = 20
    overnight_interval_minutes: int = 90
    release_burst_delay_minutes: int = 2
    min_trigger_cooldown_minutes: int = 5
    allow_yfinance_fallback: bool = True
    notify_major_risk: bool = True
    notify_trend_changes: bool = True


@dataclass(frozen=True)
class AiEventConfig:
    web_search: WebSearchConfig = WebSearchConfig()
    mode: str = 'paper'
    monitor: MonitorConfig = MonitorConfig()
    filter: FilterConfig = FilterConfig()
    analysis: AnalysisConfig = AnalysisConfig()
    decision: DecisionConfig = DecisionConfig()
    risk: RiskConfig = RiskConfig()
    execution: ExecutionConfig = ExecutionConfig()
    backtest: BacktestConfig = BacktestConfig()
    radar: RadarConfig = RadarConfig()


@dataclass(frozen=True)
class AiEventSecrets:
    ai_event_schwab_account_hash: str = field(default='', repr=False)
    schwab_account_hash: str = field(default='', repr=False)
    sec_edgar_user_agent: str = field(default='', repr=False)
    finnhub_api_key: str = field(default='', repr=False)
    alpaca_api_key: str = field(default='', repr=False)
    alpaca_api_secret: str = field(default='', repr=False)
    fmp_api_key: str = field(default='', repr=False)
    tavily_api_key: str = field(default='', repr=False)
    ai_event_llm_base_url: str = field(default='', repr=False)
    ai_event_llm_api_key: str = field(default='', repr=False)
    ai_event_llm_model: str = ''
    ai_event_llm_reasoning_effort: str = ''
    ai_event_llm_use_shared: str = ''
    ai_event_allow_shared_account: str = ''


def _read_env_sources(env_path):
    def clean(source):
        return {k:(v or '').strip() for k,v in source.items()}
    return clean(os.environ),clean(dotenv_values(env_path,interpolate=False))


def _pick_pair(process,file,base_key,secret_key):
    source = process if process.get(base_key) or process.get(secret_key) else file
    return source.get(base_key,''),source.get(secret_key,'')


def _valid_https_base(raw):
    base = raw.strip().rstrip('/')
    try:
        u = urlsplit(base)
        if (u.scheme=='https' and u.hostname and u.username is None and u.password is None
                and '?' not in base and '#' not in base and chr(92) not in base
                and not any(ord(c)<=32 or ord(c)==127 for c in base) and u.port!=0):
            return base
    except ValueError:
        pass
    return ''


def resolve_ai_llm_config(env_path,secrets,*,default_model=None,timeout_override=None):
    cfg = load_llm_config(env_path)
    base,key = secrets.ai_event_llm_base_url,secrets.ai_event_llm_api_key
    if not (base or key) and secrets.ai_event_llm_use_shared.casefold()=='true':
        base,key = _pick_pair(*_read_env_sources(env_path),'LLM_BASE_URL','LLM_API_KEY')
    base,key = _valid_https_base(base),key.strip()
    model,effort = secrets.ai_event_llm_model,secrets.ai_event_llm_reasoning_effort
    return replace(cfg,base_url=base if key else '',api_key=key if base else '',
                   model=model if is_valid_model_id(model) else default_model or cfg.model,
                   reasoning_effort=effort if effort in LLM_REASONING_EFFORTS else cfg.reasoning_effort,
                   timeout_seconds=timeout_override or cfg.timeout_seconds)


def load_ai_event_secrets(env_path='.env'):
    process,file = _read_env_sources(env_path)
    env = {**file,**process}
    env['AI_EVENT_LLM_BASE_URL'],env['AI_EVENT_LLM_API_KEY'] = _pick_pair(process,file,'AI_EVENT_LLM_BASE_URL','AI_EVENT_LLM_API_KEY')
    return AiEventSecrets(**{f.name:env.get(f.name.upper(),'') for f in fields(AiEventSecrets)})


def read_ai_event_live_enabled(env_path='.env'):
    return (dotenv_values(env_path, interpolate=False).get(LIVE_FLAG) or '').strip().lower() == 'true'


def update_ai_event_live_enabled(env_path, enabled, lock_dir):
    from ..ops_panel import _write_setting
    env_path = Path(env_path)
    if type(enabled) is not bool or env_path.is_symlink():
        raise ValueError('无效的 AI 实盘开关或路径')
    _write_setting(env_path, Path(lock_dir), LIVE_FLAG, str(enabled).lower(), '(?i:true|false)')


def _parse(raw, cls):
    allowed = {f.name: f.type for f in fields(cls)}
    if not isinstance(raw, dict) or set(raw) - allowed.keys():
        raise ValueError(f'{cls.__name__}: 未知字段或结构错误')
    for k, v in raw.items():
        t = allowed[k]
        if t is float and type(v) in (float, int) and math.isfinite(v):
            continue
        if cls is RadarConfig and k == 'watchlist_symbols':
            raw = {**raw, k: normalize_radar_symbols(v)}
        elif t not in (float, int, str, bool):
            raw = {**raw, k: _parse(v, t)}
        elif t is float or type(v) is not t:
            raise ValueError(f'{cls.__name__}.{k}: 类型或数值错误')
    return cls(**raw)


def _validate_config_dict(raw):
    c = _parse(raw, AiEventConfig)
    m, f, a, d, r, e, b = c.monitor, c.filter, c.analysis, c.decision, c.risk, c.execution, c.backtest
    radar = c.radar
    if not (all(5 <= getattr(radar, fld) <= 240 for fld in RADAR_AI_INTERVAL_FIELDS)
            and 1 <= radar.tech_interval_active_minutes <= 120
            and 1 <= radar.tech_interval_idle_minutes <= 120
            and 0 <= radar.release_burst_delay_minutes <= 15
            and 1 <= radar.min_trigger_cooldown_minutes <= 30):
        raise ValueError('雷达间隔配置超出允许范围')
    w = c.web_search
    if not (is_valid_model_id(w.model) and 60 <= w.timeout_seconds <= 180
            and re.fullmatch(r'0[78]:[0-5][0-9]|09:[01][0-9]|09:20',w.premarket_time_et)
            and 1 <= w.premarket_lookback_hours <= 168 and 1 <= w.premarket_lookahead_days <= 14
            and 55 <= w.intraday_min_score <= 100 and 1 <= w.calls_per_hour <= min(w.calls_per_day,30)
            and w.calls_per_day <= 200 and 1 <= w.ticker_cooldown_minutes <= 240
            and w.reversal_policy in ('close_only','alert_only') and .5 <= w.reversal_min_confidence <= 1):
        raise ValueError('联网配置超出允许范围')
    if not (c.mode in ('paper', 'preview', 'live')
            and 3 <= m.burst_seconds <= m.active_seconds <= m.idle_seconds <= 900
            and 0 <= m.preopen_minutes <= 180 and 0 <= m.postclose_minutes <= 120
            and 0 < f.min_pre_score <= 100
            and 0 < f.max_breaking_age_minutes <= f.max_overnight_age_minutes <= 1440
            and 1 <= a.calls_per_hour <= 120 and .5 <= a.min_confidence <= 1
            and 0 < d.priced_in_veto_threshold <= 1 and 1 <= d.min_rr_ratio <= 10
            and 1 <= d.max_hold_trading_days <= 3 and 0 < d.max_spread_bps <= 100
            and d.entry_timing_mode in ('auto','pullback_limit','breakout_confirm','delay_15m','range_break')
            and 0 <= d.min_rth_confirm_minutes <= 60
            and .5 <= d.underlying_take_profit_pct <= 25 and .5 <= d.underlying_stop_loss_pct <= 10
            and d.underlying_take_profit_pct > d.underlying_stop_loss_pct and .1 <= d.stop_limit_buffer_pct <= 3
            and 0 < r.budget_usd <= 1_000_000 and 1 <= r.default_shares <= r.max_shares_per_trade <= 2
            and 1 <= r.max_open_positions <= 20 and 1 <= r.max_daily_trades <= 100
            and 1 <= r.max_daily_underlyings <= 10
            and 0 < r.max_daily_loss_pct <= 1 and 0 < r.max_daily_loss_usd <= r.budget_usd
            and 1 <= r.cooldown_minutes_per_ticker <= 1440
            and e.protection_style in ('trigger_oco', 'post_fill_oco')
            and e.min_paper_trades_before_live >= 1 and e.min_paper_days_before_live >= 5
            and e.stop_order_type in ('STOP','STOP_LIMIT')
            and 0 <= b.slippage_bps <= 100 and 0 <= b.fees_per_order_usd <= 10):
        raise ValueError('AI 短线配置超出允许范围')
    return c


_EDITABLE = {
    'underlying_take_profit_pct':'decision', 'underlying_stop_loss_pct':'decision',
    'entry_timing_mode':'decision', 'min_rth_confirm_minutes':'decision', 'stop_limit_buffer_pct':'decision',
    'max_hold_trading_days':'decision', 'priced_in_veto_threshold':'decision',
    'min_rr_ratio':'decision', 'max_spread_bps':'decision', 'min_confidence':'analysis',
    'budget_usd':'risk', 'default_shares':'risk', 'max_open_positions':'risk',
    'max_daily_trades':'risk', 'max_daily_underlyings':'risk', 'max_daily_loss_usd':'risk',
    'cooldown_minutes_per_ticker':'risk', 'stop_order_type':'execution',
    'trading_day_only':'monitor', 'preopen_minutes':'monitor',
    **{name: 'radar' for name in (*RADAR_AI_INTERVAL_FIELDS, 'watchlist_symbols',
                                 'tech_interval_active_minutes', 'notify_major_risk', 'notify_trend_changes')},
}


def settings_override_path(state_dir):
    return Path(state_dir) / 'ai_event_settings.yaml'


def _load_yaml(path, fallback, *, reject_symlink=False):
    path = Path(path)
    if reject_symlink and path.is_symlink():
        raise ValueError('无效的短线配置路径')
    try:
        value = yaml.safe_load(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return fallback
    except yaml.YAMLError as exc:
        raise ValueError('短线 YAML 配置无效') from exc
    if not isinstance(value, dict):
        raise ValueError('短线配置必须是映射')
    return value


def _validated_overrides(updates):
    if not isinstance(updates, dict) or set(updates)-_EDITABLE.keys():
        raise ValueError('无效短线设置字段')
    return updates


def _read_overrides(state_dir):
    return _validated_overrides(_load_yaml(settings_override_path(state_dir), {}, reject_symlink=True))


def _merge_overrides(base, updates):
    result = dict(base)
    for name, value in updates.items():
        section = _EDITABLE[name]
        options = result.get(section, {})
        if not isinstance(options, dict):
            raise ValueError(f'{section}: 配置结构错误')
        result[section] = {**options, name: value}
    return result


def load_ai_event_config(config_path='ai_event_config.yaml', env_path='.env', *, state_dir=None):
    del env_path  # Never load or mutate the legacy process environment.
    base = _load_yaml(config_path, asdict(AiEventConfig()))
    if state_dir is not None:
        base = _merge_overrides(base, _read_overrides(state_dir))
    return _validate_config_dict(base)


def public_settings(cfg, *, has_overrides=False):
    result = {name:getattr(getattr(cfg,section),name) for name,section in _EDITABLE.items()}
    result.update(min_paper_days_before_live=cfg.execution.min_paper_days_before_live,
                  min_paper_trades_before_live=cfg.execution.min_paper_trades_before_live,
                  postclose_minutes=cfg.monitor.postclose_minutes,
                  max_daily_loss_pct=cfg.risk.max_daily_loss_pct, has_overrides=has_overrides)
    return result


def _settings_lock(lock_dir):
    lock_dir = Path(lock_dir)
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.fdopen(os.open(lock_dir/'ai_config.lock', os.O_CREAT|os.O_NOFOLLOW|os.O_RDWR, 0o600), 'r+')


def _atomic_yaml(path, content):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.ai-config-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as dest:
            yaml.safe_dump(content, dest, sort_keys=False, allow_unicode=True)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save_ai_event_settings(config_path, updates, lock_dir, *, state_dir=None):
    """Validate merged settings before persisting; GCP writes only runtime overrides."""
    if not _validated_overrides(updates):
        raise ValueError('至少提供一项短线参数')
    path = Path(config_path) if state_dir is None else settings_override_path(state_dir)
    with _settings_lock(lock_dir) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError('无效的短线配置路径')
        base = _load_yaml(config_path, asdict(AiEventConfig()))
        if state_dir is None:
            validated = _validate_config_dict(_merge_overrides(base, updates))
            content = asdict(validated)
        else:
            content = {**_read_overrides(state_dir), **updates}
            validated = _validate_config_dict(_merge_overrides(base, content))
            if 'watchlist_symbols' in content:
                content['watchlist_symbols'] = list(validated.radar.watchlist_symbols)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _atomic_yaml(path, content)
        return validated


def reset_ai_event_settings(config_path, lock_dir, *, state_dir):
    path = settings_override_path(state_dir)
    with _settings_lock(lock_dir) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError('无效的短线配置路径')
        defaults = load_ai_event_config(config_path)
        path.unlink(missing_ok=True)
        return defaults
