"""Only non-secret settings belong in the YAML file."""
from dataclasses import dataclass, field, fields
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from dotenv import load_dotenv
import yaml

TRADABLE_ETFS = ('SPY', 'QQQ', 'GLD', 'TLT', 'SHY')
VALID_ACTUAL_SHARE_TICKERS = TRADABLE_ETFS + ('SGOV',)
_TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.-]{0,9}$')


@dataclass(frozen=True)
class PortfolioConfig:
    capital_usd: float
    cash_buffer: float = .015
    ibs_sleeve_weight: float = .5
    drawdown_sleeve_weight: float = .5


@dataclass(frozen=True)
class ExecutionConfig:
    min_trade_usd: float = 300.
    min_weight_change_pct: float = .015
    limit_offset_low_pct: float = .0005
    limit_offset_high_pct: float = .001
    symbol_map: dict[str, str] = field(default_factory=dict)
    timing: str = 'next_open'  # 'next_open' | 'close_same_day'


@dataclass(frozen=True)
class CashManagementConfig:
    enable_sgov: bool = False


@dataclass(frozen=True)
class DataConfig:
    lookback_calendar_days: int = 1500
    min_history_trading_days: int = 300
    max_retries: int = 3
    retry_backoff_seconds: float = 2.


def mask_secret(value: str | None) -> str:
    return '***' if value else '未设置'


@dataclass(frozen=True, repr=False)
class NotificationConfig:
    feishu_webhook_url: str | None = None
    feishu_webhook_secret: str | None = None
    dingtalk_webhook_url: str | None = None
    dingtalk_webhook_secret: str | None = None

    def __repr__(self) -> str:
        return 'NotificationConfig(' + ', '.join(
            f'{f.name}={mask_secret(getattr(self, f.name))}' for f in fields(self)) + ')'


@dataclass(frozen=True)
class AppConfig:
    portfolio: PortfolioConfig
    execution: ExecutionConfig = ExecutionConfig()
    cash_management: CashManagementConfig = CashManagementConfig()
    data: DataConfig = DataConfig()
    actual_shares: dict[str, int] | None = None
    notifications: NotificationConfig = NotificationConfig()

    def execution_ticker(self, strategy_ticker: str) -> str:
        return self.execution.symbol_map.get(strategy_ticker, strategy_ticker)

    def managed_execution_tickers(self) -> tuple[str, ...]:
        base = TRADABLE_ETFS + (('SGOV',) if self.cash_management.enable_sgov else ())
        return tuple(dict.fromkeys(self.execution_ticker(s) for s in base))

    def extra_execution_tickers(self) -> tuple[str, ...]:
        base_core = set(TRADABLE_ETFS) | ({'SGOV'} if self.cash_management.enable_sgov else set())
        return tuple(sorted({sym for sym in self.managed_execution_tickers() if sym not in base_core}))


def _validate_symbol_map(raw_map: object) -> dict[str, str]:
    if not isinstance(raw_map, dict):
        raise ValueError('execution.symbol_map 必须是映射字典')
    cleaned: dict[str, str] = {}
    for k, v in raw_map.items():
        if not isinstance(k, str) or k not in VALID_ACTUAL_SHARE_TICKERS:
            raise ValueError(f'execution.symbol_map 包含不受支持的源标的: {k!r}')
        if not isinstance(v, str) or not _TICKER_RE.match(v):
            raise ValueError(f'execution.symbol_map 目标标的代码无效: {v!r}')
        if v != k:
            cleaned[k] = v
    effective = {s: cleaned.get(s, s) for s in VALID_ACTUAL_SHARE_TICKERS}
    if len(set(effective.values())) != len(effective):
        raise ValueError('execution.symbol_map 存在目标标的冲突（不同策略标的不可映射到同一执行标的）')
    return cleaned


def _section(raw: dict, name: str, cls):
    values = raw.get(name, {})
    if not isinstance(values, dict) or set(values) - {f.name for f in fields(cls)}:
        raise ValueError(f'{name} 配置结构或字段名错误')
    parsed = {}
    for f in fields(cls):
        if f.name not in values:
            continue
        val = values[f.name]
        if cls is ExecutionConfig and f.name == 'symbol_map':
            parsed[f.name] = _validate_symbol_map(val)
            continue
        if f.type is float:
            valid = type(val) in (int, float) and math.isfinite(val)
        else:
            valid = type(val) is f.type
        if not valid:
            raise ValueError(f'{name}.{f.name} 类型错误或数值非有限')
        parsed[f.name] = val
    return cls(**parsed)


def load_config(config_path: str | Path = 'config.yaml', env_path: str | Path | None = None) -> AppConfig:
    path = Path(config_path)
    env = path.with_name('.env')
    load_dotenv(env_path or (env if env.exists() else Path('.env')), override=False, interpolate=False)
    try:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError('无法读取配置，请检查 YAML 路径和缩进') from exc
    if not isinstance(raw, dict) or set(raw) - {'portfolio','execution','cash_management','data','actual_shares'}:
        raise ValueError('配置顶层结构或字段名错误')
    if not isinstance(raw.get('portfolio'), dict) or 'capital_usd' not in raw['portfolio']:
        raise ValueError('请填写 portfolio.capital_usd')
    p = _section(raw, 'portfolio', PortfolioConfig)
    e = _section(raw, 'execution', ExecutionConfig)
    c = _section(raw, 'cash_management', CashManagementConfig)
    d = _section(raw, 'data', DataConfig)
    if p.capital_usd <= 0 or not 0 <= p.cash_buffer < .5:
        raise ValueError('capital_usd 须为正，cash_buffer 须在 [0,0.5)')
    a, b = p.ibs_sleeve_weight, p.drawdown_sleeve_weight
    if min(a,b) < 0 or a+b > 1+1e-9:
        raise ValueError('权重须非负且合计不超过 1')
    if e.min_trade_usd < 0 or not 0 <= e.min_weight_change_pct <= 1:
        raise ValueError('防抖阈值无效')
    if not 0 <= e.limit_offset_low_pct <= e.limit_offset_high_pct <= .05:
        raise ValueError('限价偏移区间无效')
    if e.timing not in ('next_open', 'close_same_day'):
        raise ValueError('execution.timing 仅支持 next_open 或 close_same_day')
    if d.min_history_trading_days < 300 or d.lookback_calendar_days < 450:
        raise ValueError('至少回看 450 自然日、预热 300 交易日')
    if d.max_retries < 3 or d.retry_backoff_seconds < 0:
        raise ValueError('max_retries 至少 3，退避时间非负')
    shares = raw.get('actual_shares')
    valid_share_tickers = set(VALID_ACTUAL_SHARE_TICKERS) | set(e.symbol_map.values())
    if shares is not None:
        if not isinstance(shares, dict) or any(
            s not in valid_share_tickers or type(v) is not int or v < 0 for s, v in shares.items()
        ):
            raise ValueError('actual_shares 仅允许受支持的大写 ETF 和非负整数股数')
        for src, dst in e.symbol_map.items():
            if shares.get(src, 0) > 0:
                raise ValueError(
                    f'已配置执行映射 {src} -> {dst}，actual_shares 请使用执行标的 {dst}，不可填写源标的 {src} 的非零持仓'
                )
    n = NotificationConfig(**{f.name: os.getenv(f.name.upper(), '').strip() or None
                              for f in fields(NotificationConfig)})
    for url in (n.feishu_webhook_url, n.dingtalk_webhook_url):
        if url and (urlsplit(url).scheme != 'https' or not urlsplit(url).hostname):
            raise ValueError('Webhook 需要完整 HTTPS 地址')
    return AppConfig(p,e,c,d,shares or None,n)
