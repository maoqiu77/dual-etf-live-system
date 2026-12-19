"""Optional morning commentary. Never serialize a broker object or order directly."""
from dataclasses import dataclass, replace
from datetime import date, timedelta
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values
import pandas as pd
import yfinance as yf

from .config import mask_secret
from .market_data import ALL_SECTOR_ETFS, BROAD_EQUITY_ETFS, DEFENSIVE_SECTOR_ETFS
from .portfolio_attribution import classify_external_asset

DEFAULT_LLM_BASE_URL = 'https://api.kbsfdxc.net/coding/v1'
DEFAULT_LLM_MODEL = 'gpt-6.2-sol'
LLM_MODEL_PRESETS = (DEFAULT_LLM_MODEL, 'gpt-6.3-astra', 'deepseek-v4.1-flash-1017',
                     'claude-sonnet-5-5', 'claude-haiku-5-5')
LLM_REASONING_EFFORTS = ('low', 'medium', 'high', 'none')
_MODEL_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}')


def is_valid_model_id(model):
    return isinstance(model, str) and bool(_MODEL_ID_RE.fullmatch(model))


def _settings(path, prefer_file):
    file = dotenv_values(path or '.env', interpolate=False)
    source = {**os.environ, **file} if prefer_file else {**file, **os.environ}
    return {k: (v or '').strip() for k, v in source.items() if k.startswith('LLM_')}


def resolve_llm_model_options(env_path=None, *, prefer_env_file=False):
    raw = _settings(env_path, prefer_env_file).get('LLM_MODELS', '')
    return tuple(dict.fromkeys(s.strip() for s in raw.split(',') if is_valid_model_id(s.strip()))) or LLM_MODEL_PRESETS


@dataclass(frozen=True, repr=False)
class LlmConfig:
    api_key: str = ''
    base_url: str = DEFAULT_LLM_BASE_URL
    model: str = DEFAULT_LLM_MODEL
    api_mode: str = 'auto'
    reasoning_effort: str = 'low'
    timeout_seconds: float = 30.
    max_output_tokens: int = 1200

    def __repr__(self):
        return f'LlmConfig(model={self.model}, api_key={mask_secret(self.api_key)})'

    @property
    def enabled(self):
        return bool(self.api_key)

    @property
    def base_url_display(self):
        url = urlsplit(self.base_url)
        return url.hostname + url.path


def load_llm_config(env_path: str | Path | None = None, *, prefer_env_file=False):
    env = _settings(env_path, prefer_env_file)
    def number(key, default, low, high):
        try:
            n = float(env.get(key, default))
            return min(high, max(low, n)) if math.isfinite(n) else default
        except ValueError:
            return default

    base = env.get('LLM_BASE_URL') or DEFAULT_LLM_BASE_URL
    try:
        url = urlsplit(base)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
            return LlmConfig()
    except ValueError:
        return LlmConfig()
    model, mode, effort = (env.get('LLM_'+key) for key in ('MODEL', 'API_MODE', 'REASONING_EFFORT'))
    effort = effort if effort in LLM_REASONING_EFFORTS else 'low'
    timeout, tokens = {'none': (45., 1200), 'low': (45., 1600), 'medium': (60., 3072), 'high': (90., 4096)}[effort]
    return LlmConfig(env.get('LLM_API_KEY', ''), base, model if is_valid_model_id(model) else DEFAULT_LLM_MODEL,
                     mode if mode in ('responses', 'chat_completions') else 'auto',
                     effort,
                     number('LLM_TIMEOUT_SECONDS', timeout, 5., 180.), int(number('LLM_MAX_OUTPUT_TOKENS', tokens, 256, 8192)))


def _round(x, digits=2):
    return round(float(x), digits) if x is not None and math.isfinite(x) else None


def _returns(px, periods=(1, 5, 20)):
    return {f'ret_{n}d_pct': _round(100*(px.iloc[-1]/px.iloc[-1-n]-1))
            if len(px) > n and px.iloc[-1-n] else None for n in periods}


def fetch_optional_macro_snapshot(expected_date: date, *, fetcher=None, timeout=6):
    def history(symbol, start, end):
        return yf.Ticker(symbol).history(start=start.isoformat(), end=(end+timedelta(days=1)).isoformat(),
                                         interval='1d', auto_adjust=False, timeout=timeout)['Close']

    out = {}
    for key, symbols in [('us10y', ('^TNX',)), ('dxy', ('DX-Y.NYB', 'UUP')),
                         ('crude_oil', ('CL=F',)), ('btc', ('BTC-USD',))]:
        for symbol in symbols:
            try:
                px = (fetcher or history)(symbol, expected_date-timedelta(days=50), expected_date).copy()
                # Daily bars already carry exchange session labels. Preserve BTC's UTC calendar day.
                px.index = pd.DatetimeIndex(px.index).tz_localize(None).normalize()
                px = px.sort_index().dropna().loc[:pd.Timestamp(expected_date)]
                if px.empty or not math.isfinite(px.iloc[-1]):
                    continue
                latest_date = px.index[-1].date()
                if not 0 <= (expected_date - latest_date).days <= 3:
                    continue
                item = dict(symbol=symbol, as_of=latest_date.isoformat())
                if key == 'us10y':
                    item.update(yield_pct=_round(px.iloc[-1], 3), **{
                        f'chg_{n}d_bps': _round(px.diff(n).iloc[-1]*100) for n in (1, 5)})
                else:
                    item.update(close=_round(px.iloc[-1]), **_returns(px))
                    if key == 'dxy':
                        item['is_etf_proxy'] = symbol == 'UUP'
                out[key] = item
                break
            except Exception:
                continue
    return out


def _external(acct):
    positions = sorted(acct.other_positions, key=lambda p: abs(p.market_value or 0), reverse=True)
    def total(items, gross=False):
        values = [p.market_value for p in items]
        return None if None in values else sum(map(abs, values) if gross else values)

    def pct(value, base=acct.liquidation_value):
        return _round(100*value/base) if value is not None and base and base > 0 else None

    gross = total(positions, True)
    rows = []
    for p in positions:
        symbol = p.underlying_symbol if p.asset_type == 'OPTION' else p.symbol
        if not re.fullmatch('[A-Z][A-Z0-9.-]{0,14}', symbol or ''):
            symbol = '其他'
        if p.asset_type == 'OPTION' and p.put_call in ('PUT', 'CALL'):
            symbol += ' '+p.put_call
        rows.append(dict(symbol=symbol, category=classify_external_asset(p)[1], side='long' if p.net_quantity > 0 else 'short',
                         weight_external_pct=pct(abs(p.market_value), gross) if p.market_value is not None else None,
                         weight_account_pct=pct(p.market_value), open_pl_pct=_round(p.open_pl_pct), day_pl_pct=_round(p.day_pl_pct)))
    return dict(account_split_pct=dict(external_pct=pct(total(positions)), cash_pct=pct(acct.cash_balance),
                                       strategy_pct=pct(total(p for p in acct.positions if p.is_strategy_managed))),
                position_count=len(rows), winning_count=sum((p.open_pl or 0)>0 for p in positions),
                losing_count=sum((p.open_pl or 0)<0 for p in positions),
                concentration=dict(top1_symbol=rows[0]['symbol'] if gross else None, top1_pct=rows[0]['weight_external_pct'],
                                   top3_pct=pct(total(positions[:3], True), gross),
                                   single_over_25_symbols=[r['symbol'] for r in rows if (r['weight_external_pct'] or 0)>25]),
                has_external_etf=any(classify_external_asset(p)[0]=='ETF' for p in positions),
                top_holdings=rows[:12], remaining_count=max(0, len(rows)-12))


def short_term_rebound(px):
    if len(px) < 3 or not all(math.isfinite(x) and x > 0 for x in px.tail(3)):
        return False
    a, b, c = px.tail(3)
    return bool(c >= b and (c >= 1.01*b or c >= 1.008*a))


def build_market_brief_context(bundle, ibs, dd, plan, cfg, *, macro_extra=None, account_snapshot=None):
    r, reg = dd.diagnostics, dd.regime.iloc[-1]
    equities = {}
    for s in BROAD_EQUITY_ETFS:
        px = bundle.adj_close[s]
        row = dict(close=_round(bundle.raw_close[s].iloc[-1]), **_returns(px, (1, 2, 5, 20)),
                   dd_52w_pct=_round(100*(px.iloc[-1]/px.tail(252).max()-1)))
        for n in (20, 50, 200):
            row[f'vs_sma{n}_pct'] = _round(100*(px.iloc[-1]/px.tail(n).mean()-1))
        if s in ibs.diagnostics:
            row.update(ibs=_round(ibs.diagnostics[s].ibs, 4), rsi2=_round(reg[s.lower()+'_rsi2']))
        equities[s] = row
    vol = dict(vix=_round(r.vix), vix3m=_round(reg.vix3m), vix_term_ratio=_round(reg.vix_term_ratio, 3),
               vix_inverted=bool(reg.vix_inverted), vix_below_sma20=bool(r.vix < reg.vix_sma20),
               breadth_thrust=bool(reg.breadth_thrust))
    for n in (20, 50, 200):
        vol[f'breadth_{n}_pct'] = _round(reg[f'breadth_{n}']*100)
    labels = dict(XLK='科技', XLF='金融', XLI='工业', XLY='可选消费', XLB='材料', XLP='必需消费', XLU='公用事业', XLV='医疗', XLE='能源')
    for n in (1, 5):
        vol[f'vix_chg_{n}d'] = _round(bundle.vix.diff(n).iloc[-1])
        moves = bundle.adj_close[list(ALL_SECTOR_ETFS)].pct_change(n).iloc[-1].sort_values()
        for tag, subset in [('top2', moves.tail(2)[::-1]), ('bottom2', moves.head(2))]:
            vol[f'sectors_{n}d_{tag}'] = [dict(symbol=s, name=labels[s], ret_pct=_round(v*100),
                style='防御' if s in DEFENSIVE_SECTOR_ETFS else '周期') for s, v in subset.items()]
    macro = dict(macro_extra or {}, irx_13w_yield_pct=_round(bundle.irx_pct.iloc[-1], 3))
    for s in ('TLT', 'SHY', 'GLD'):
        px = bundle.adj_close[s]
        macro[s.lower()] = dict(**_returns(px), above_sma126=bool(px.iloc[-1] > px.tail(126).mean()))
    short = {s: dict(held=d.curr_held, ibs=_round(d.ibs, 4), hold_days=d.hold_days, status_cn=d.status_cn,
                     entry_threshold=.20, exit_threshold=.80) for s,d in ibs.diagnostics.items()}
    factors = dict(zip(('回撤至少7%', '低于200日线', '中期动量偏弱', '波动率偏高', '行业广度不足'), r.factors, strict=True))
    spy, b = equities['SPY'], r.bounce
    defense = dict(regime=r.code, stress_score=r.stress_score,
        active_stress_factors=[k for k,v in factors.items() if v], cleared_stress_factors=[k for k,v in factors.items() if not v],
        repair_gap=dict(vs_sma20_pct=spy['vs_sma20_pct'], breadth_shortfall_pp=_round(max(0,65-reg.breadth_20*100)),
                        vol_or_momentum_ok=bool(vol['vix_below_sma20'] or reg.spy_ret20>0)),
        exit_defense_gap=dict(calm_streak=r.calm_streak, **{k:spy[k] for k in ('vs_sma50_pct','vs_sma200_pct','dd_52w_pct')}),
        haven_sleeve=dict(held_weights={s:_round(d.weight*100) for s,d in r.candidates.items() if d.weight},
                          eligible_today=[s for s,d in r.candidates.items() if d.eligible],
                          next_rebal_date=r.next_rebal_date and r.next_rebal_date.isoformat()),
        oversold_bounce=dict(active=bool(b.weight), hold_days=b.hold_days, rsi2=_round(b.rsi2), ibs=_round(b.ibs,4),
                             vix_stretch=_round(b.stretch,3), force_exit_exec_date=b.force_exit_exec_date and b.force_exit_exec_date.isoformat()))
    portfolio = dict(strategy_holdings={o.ticker:dict(action=o.action, target_weight_pct=_round(100*o.target_weight),
        baseline_budget_pct=_round(100*o.baseline_shares*o.raw_close/plan.capital_usd),
        target_budget_pct=_round(100*o.target_shares*o.raw_close/plan.capital_usd)) for o in plan.targets.values()},
        strategy_cash_weight_pct=_round(plan.cash_weight_pct,1),
        orders_summary=[dict(action=o.action,ticker=o.ticker,note=o.note) for o in plan.orders if o.action!='HOLD'])
    if account_snapshot and account_snapshot.other_positions:
        portfolio['external_account'] = _external(account_snapshot)
    return dict(meta=dict(signal_date=plan.signal_date.isoformat(), execution_timing=cfg.execution.timing,
                          has_trade_action=plan.has_trade_action, baseline_source=plan.baseline_source),
                equities=equities, short_term_rebound_in_defense=r.code!='NORMAL_BULL' and short_term_rebound(dd.regime.spy_close),
                volatility_and_breadth=vol, bonds_gold_and_macro=macro, portfolio=portfolio,
                strategy_state=dict(short_term_ibs=short, full_cycle_defense=defense))


MORNING_BRIEF_SYSTEM_PROMPT = '''请像给熟悉的投资者写晨报，不复述规则或罗列数字。只据快照，用自然中文写以下三行，共200–320字。不要使用 # 标题、表格、竖线、代码块或免责声明；严格保留三行开头的“- **指数与宏观**：”、“- **策略状态解读**：”、“- **持仓与应对建议**：”前缀。breadth_20/50/200 是 9 大行业 ETF 站上对应均线的比例，非个股比例。不要输出英文字段或状态码（如schwab_live、external_account、DRAWDOWN_ACUTE）。不编造金额、新闻或因果，不下买卖指令，不干预自动交易。
- **指数与宏观**：用SPY、QQQ、DIA、IWM分别观察标普、纳指100、道指和小盘。区分两日累计与连续上涨、短线反弹与中期反转，不断言见底。只挑有意义的波动率、美债、美元、原油或比特币变化。UUP仅为美元代理。非信号日数据注明日期。
- **策略状态解读**：用收盘位置、广度和实际压力项解释策略为何行动或等待，不背诵IBS公式与阈值。市场反弹不等于策略触发，修复不等于解除防御。
- **持仓与应对建议**：策略目标现金不等于账户余额。仅schwab_live代表实仓。若有external_account，结合重仓集中度或与盘面的关联，给一个具体观察重点，区分全账户与策略外占比。缺失则不推断其他持仓。'''


def sanitize_brief_markdown(raw, max_chars=900):
    text = re.sub(r'```\w*|<[^>\n]*>', '', raw)
    text = re.sub(r'(?m)^#+ +(.+)$', r'**\1**', text)
    text = re.sub(r'(?m)^\* ', '- ', text)
    text = '\n'.join(line.strip() for line in text.splitlines() if line.strip())
    if len(text) < 20 or re.search(r'https?://|\]\(', text, re.I):
        return None
    lines = text.splitlines()
    if len(lines) == 3 and not any(line.startswith(('- ', '**')) for line in lines):
        prefixes = ('- **指数与宏观**：', '- **策略状态解读**：', '- **持仓与应对建议**：')
        text = '\n'.join(prefix + line for prefix, line in zip(prefixes, lines, strict=True))
    return text if len(text) <= max_chars else text[:max_chars-1].rstrip() + '…'


def _responses(client, params):
    while True:
        try:
            response = client.responses.create(**params)
            if params.get('stream'):
                return ''.join(e.delta for e in response if e.type == 'response.output_text.delta')
            status = getattr(response, 'status', None)
            if status == 'failed':
                raise ValueError('failed')
            text = getattr(response,'output_text',None) or ''.join(
                part.text for item in getattr(response, 'output', []) for part in getattr(item, 'content', [])
                if getattr(part, 'type', '') == 'output_text')
            if status == 'incomplete' and not text.strip():
                raise ValueError('incomplete')
            return text
        except Exception as exc:
            if getattr(exc, 'status_code', None) not in (400,422):
                raise
            if 'store' in str(exc).lower() and 'store' in params:
                del params['store']
            elif 'stream' in str(exc).lower() and 'stream' not in params:
                params['stream'] = True
            elif 'reasoning' in params:
                del params['reasoning']
            else:
                raise


def _invoke_llm(llm_cfg, instructions, user_input, *, max_output_tokens=None, client=None):
    if not llm_cfg.enabled:
        raise ValueError('missing key')
    if client is None:
        from openai import OpenAI
        with OpenAI(api_key=llm_cfg.api_key, base_url=llm_cfg.base_url, timeout=llm_cfg.timeout_seconds, max_retries=1) as sdk:
            return _invoke_llm(llm_cfg, instructions, user_input, max_output_tokens=max_output_tokens, client=sdk)
    limit = max_output_tokens or llm_cfg.max_output_tokens
    model = llm_cfg.model
    if llm_cfg.api_mode != 'chat_completions':
        combined_input = f'{instructions}\n\n{user_input}' if instructions else user_input
        params = dict(model=model, instructions=instructions, input=combined_input, max_output_tokens=limit, store=False)
        if llm_cfg.reasoning_effort != 'none' and model.lower().startswith(('gpt-', 'o1', 'o3', 'o4', 'codex')):
            params['reasoning'] = dict(effort=llm_cfg.reasoning_effort)
        try:
            text = _responses(client, params).strip()
            if text or llm_cfg.api_mode == 'responses':
                return text, 'responses'
        except Exception as exc:
            if llm_cfg.api_mode != 'auto' or getattr(exc,'status_code',None) not in (400,404,405,422,501):
                raise
    args = dict(model=model, messages=[dict(role='system',content=instructions),dict(role='user',content=user_input)])
    try:
        reply = client.chat.completions.create(**args, max_tokens=limit)
    except Exception as exc:
        if getattr(exc,'status_code',None) != 400 or 'max_tokens' not in str(exc):
            raise
        reply = client.chat.completions.create(**args, max_completion_tokens=limit)
    if reply.choices[0].finish_reason == 'length':
        raise ValueError('incomplete')
    return reply.choices[0].message.content.strip(), 'chat_completions'


@dataclass(frozen=True)
class LlmBriefResult:
    text: str
    model: str
    api_mode_used: str
    latency_ms: int


def _safe_reason(exc):
    status = getattr(exc, 'status_code', None)
    return type(exc).__name__ + (f' HTTP {status}' if isinstance(status, int) else '')


def generate_morning_brief(context, llm_cfg, *, client=None):
    if not llm_cfg.enabled:
        return None
    start = time.monotonic()
    try:
        raw, mode = _invoke_llm(llm_cfg, MORNING_BRIEF_SYSTEM_PROMPT,
                                json.dumps(context, ensure_ascii=False, allow_nan=False), client=client)
        text = sanitize_brief_markdown(raw)
        if text and llm_cfg.api_key not in text:
            return LlmBriefResult(text, llm_cfg.model, mode, round((time.monotonic()-start)*1000))
    except Exception as exc:
        print(f'[晨报] AI 不可用（{_safe_reason(exc)}），保留规则卡片。')
        return None
    print('[晨报] AI 输出无效，保留规则卡片。')
    return None


def test_llm_connection(llm_cfg, *, model_override=None, client=None):
    cfg = replace(llm_cfg, model=model_override or llm_cfg.model, reasoning_effort='none', timeout_seconds=min(60., max(45., llm_cfg.timeout_seconds)))
    start = time.monotonic()
    result = dict(model=cfg.model, ok=False)
    try:
        text, mode = _invoke_llm(cfg, '仅执行连通测试。', '请只回复：连通正常', max_output_tokens=256, client=client)
        if not text.strip() or cfg.api_key in text:
            raise ValueError
        result.update(ok=True, api_mode=mode, reply=text.strip()[:40])
    except Exception as exc:
        result.update(error=f'测试失败（{_safe_reason(exc)}），请检查模型权限、密钥和接口模式。')
    return dict(result, latency_ms=round((time.monotonic()-start)*1000))
