"""Official event timestamps and Schwab OHLCV for a causal price-response experiment.

This does not reconstruct historical news arrival, production AI decisions, or NBBO.
The export is private research data; future bar values do not select a signal.
"""
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile

from ..calendar_utils import (TZ_ET, get_execution_window, get_session_close_utc,
                              is_nyse_trading_day, nth_nyse_trading_day_after)
from ..schwab_readonly import _check_http_ok
from .backtest import ReplayEvent, _prepare_bars, _replay_symbols, run_historical_backtest
from .dedup_filter import rth
from .etf_universe import CATALOG, CIK_TO_TICKER, select_etf_candidates
from .models import utcstamp
from .sources import _SEC_LIMITER, TokenBucketRateLimiter, get_body, parse_rss_or_atom
from .technical import Bar

_FED = 'https://www.federalreserve.gov/feeds/press_monetary.xml'
_BEA = 'https://apps.bea.gov/rss/rss.xml'
_HTTP_UA = 'DualEtfEventMonitor/1.0'
_SEC_ITEMS = frozenset('1.01 1.05 2.02 2.05 4.02 5.02 7.01 8.01'.split())
_FED_CATALYST = re.compile(r'FOMC statement|Minutes of the Federal Open Market Committee|release economic projections', re.I)
_BEA_CATALYST = re.compile(r'^(?:Personal Income and Outlays\b|Gross Domestic Product\b|GDP,)', re.I)
_BEA_LOCAL = re.compile(r'\b(?:by (?:state|county)|metropolitan|CNMI|USVI|Outdoor Recreation|Multinational)\b', re.I)
_MARKET_LIMITER = TokenBucketRateLimiter(1)
_STEP = timedelta(minutes=5)
_DATASET = 'REAL_SCHWAB_PIT_CAUSAL_MOVE_REPLAY'


@dataclass(frozen=True)
class OfficialCatalyst:
    id: str
    source: str
    underlying: str
    published_at: datetime
    provenance: str


def _within(start, stop, at):
    return start <= at <= stop


def fetch_sec_8k_events(sec_user_agent, start_utc, end_utc, *, fetcher=None, limiter=None):
    if not re.fullmatch(r'.{2,150}\s+[^\s@]+@[^\s@]+\.[^\s@]+', sec_user_agent):
        raise ValueError('SEC_CONTACT_USER_AGENT_REQUIRED')
    fetch, limiter = fetcher or get_body, limiter or _SEC_LIMITER
    rows = []
    for cik, symbol in sorted(CIK_TO_TICKER.items()):
        url = f'https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json'
        limiter.acquire()
        _, _, body = fetch(url, headers={'User-Agent': sec_user_agent}, limit=2_000_000)
        recent = json.loads(body)['filings']['recent']
        for form, raw_at, items, acc in zip(*(recent[k] for k in (
                'form', 'acceptanceDateTime', 'items', 'accessionNumber')), strict=True):
            if (form not in ('8-K', '8-K/A') or not re.fullmatch(r'\d{10}-\d{2}-\d{6}', acc or '')
                    or not _SEC_ITEMS.intersection(re.findall(r'(?<![\d.])\d\.\d{2}(?![\d.])', items or ''))):
                continue
            try:
                at = utcstamp(raw_at)
            except (ValueError, TypeError):
                continue
            if _within(start_utc, end_utc, at):
                filing = f'https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace("-", "")}/{acc}-index.htm'
                rows.append(OfficialCatalyst('sec-'+acc, 'sec-8k', symbol, at, filing))
    distinct = {}
    for item in sorted(rows, key=lambda e:(e.published_at,e.id)):
        distinct.setdefault((item.underlying, int(item.published_at.timestamp())//300), item)
    return list(distinct.values())


def fetch_fed_and_bea_events(start_utc, end_utc, *, fetcher=None):
    fetch = fetcher or get_body
    result = {}
    for source, url in (('fed', _FED), ('bea', _BEA)):
        _, _, body = fetch(url, headers={'User-Agent':_HTTP_UA})
        for row in parse_rss_or_atom(body):
            at, title = row['published_at'], row['title']
            if at is None or not _within(start_utc, end_utc, at):
                continue
            if source=='fed' and not _FED_CATALYST.search(title):
                continue
            if source=='bea' and (not _BEA_CATALYST.search(title) or _BEA_LOCAL.search(title)):
                continue
            key = source, at
            item = OfficialCatalyst(f'{source}-{at.isoformat()}', source, 'SP500', at, row['url'] or url)
            result.setdefault(key,item)
    return sorted(result.values(),key=lambda e:(e.published_at,e.id))


def first_tradable_available_at(published_at, *, confirm_minutes=5):
    """Hypothetical decision time, not historical receipt time. Use NYSE calendar."""
    t = utcstamp(published_at)
    if type(confirm_minutes) is not int or not 5 <= confirm_minutes <= 60:
        raise ValueError('INVALID_CONFIRM_MINUTES')
    day = t.astimezone(TZ_ET).date()
    if is_nyse_trading_day(day):
        opening = get_execution_window(day).market_open_utc
        deadline = get_session_close_utc(day)-timedelta(minutes=20)
        if t < opening:
            return opening+_STEP
        if t < deadline:
            target = t+timedelta(minutes=confirm_minutes)
            seconds = math.ceil(target.timestamp()/300)*300
            aligned = datetime.fromtimestamp(seconds,timezone.utc)
            if aligned < deadline:
                return aligned
    next_day = nth_nyse_trading_day_after(day,1)
    return get_execution_window(next_day).market_open_utc+_STEP


def _normalized_bars(candles, *, intraday, start, end):
    found = {}
    for c in candles:
        try:
            label = datetime.fromtimestamp(c['datetime']/1000,timezone.utc)
            if intraday:
                if label.second or label.microsecond or label.minute%5:
                    continue
                a, b = label, label+_STEP
            else:
                date = label.date()  # Schwab labels the session by UTC date.
                if not is_nyse_trading_day(date):
                    continue
                a, b = get_execution_window(date).market_open_utc,get_session_close_utc(date)
            if a < start or b > end:
                continue
            bar = Bar(a,b,*(float(c[k]) for k in ('open','high','low','close','volume')))
        except (ValueError,TypeError,KeyError,OverflowError,OSError):
            continue
        found.setdefault(a,bar)
    return sorted(found.values(),key=lambda b:b.start)


def fetch_schwab_bars(client, symbols, start_utc, end_utc, *, limiter=None):
    """Only request market history. Abort permission/rate failures without retrying."""
    bars = {}
    limiter = limiter or _MARKET_LIMITER
    for symbol in sorted(set(symbols)):
        for intraday, method, days in ((True,client.get_price_history_every_five_minutes,5),
                                       (False,client.get_price_history_every_day,45)):
            start = start_utc-timedelta(days=days)
            limiter.acquire()
            raw = _check_http_ok(method(symbol,start_datetime=start,end_datetime=end_utc,
                                        need_extended_hours_data=intraday), 'PIT market history')
            if not isinstance(raw.get('candles'),list):
                raise ValueError('INVALID_MARKET_RESPONSE')
            frame = 'intraday' if intraday else 'daily'
            bars[symbol,frame] = _normalized_bars(raw['candles'],intraday=intraday,start=start,end=end_utc)
    return bars


def _coverage_info(values):
    return dict(count=len(values), first_start=values[0].start.isoformat() if values else None,
                last_end=values[-1].end.isoformat() if values else None)


def build_causal_replay_events(catalysts, bars, end_utc, *, min_move_pct=.15, forbidden=()):
    if type(min_move_pct) not in (float,int) or not math.isfinite(min_move_pct) or not 0 <= min_move_pct <= 100:
        raise ValueError('INVALID_MIN_MOVE_PCT')
    index = {}
    for key, values in bars.items():
        ordered = sorted(values,key=lambda b:b.end)
        index[key] = ordered,[b.end for b in ordered]

    def last(symbol, frame, at):
        values, ends = index.get((symbol,frame),([],[]))
        n = bisect_right(ends,at)
        return (values[n-1] if n else None),n

    skip, events = Counter(), []
    for item in sorted(catalysts,key=lambda c:(c.published_at,c.id)):
        t = first_tradable_available_at(item.published_at)
        if t > end_utc:
            skip['decision_after_dataset_end'] += 1
            continue
        reference = CATALOG[item.underlying][0].reference
        base,_ = last(reference,'intraday',item.published_at)
        current,_ = last(reference,'intraday',t)
        _, n_daily = last(reference,'daily',item.published_at)
        if (not base or not current or current.end<=base.end or t-current.end>timedelta(minutes=7)
                or n_daily<15):
            skip['missing_reference_history'] += 1
            continue
        move = (current.close/base.close-1)*100
        if not move or abs(move)<min_move_pct:
            skip['initial_move_below_threshold'] += 1
            continue
        direction = 'LONG' if move>0 else 'SHORT'
        for spec in select_etf_candidates(item.underlying,direction,forbidden):
            etf,_ = last(spec.ticker,'intraday',t)
            _, n_etf = last(spec.ticker,'daily',t)
            if etf and etf.volume>0 and t-etf.end<=timedelta(minutes=7) and n_etf>=15:
                events.append(ReplayEvent(item.id,item.published_at,t,item.underlying,direction,spec.ticker,3))
                break
        else:
            skip['missing_eligible_etf_history'] += 1
    return events, dict(skip)


def _json_default(x):
    if isinstance(x,datetime):
        return utcstamp(x).isoformat()
    raise TypeError('UNSUPPORTED_EXPORT_FIELD')


def _write(path, data, *, jsonl=False):
    fd, tmp = tempfile.mkstemp(prefix='.pit-',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as dest:
            if jsonl:
                for row in data:
                    dest.write(json.dumps(row,default=_json_default,allow_nan=False)+'\n')
            else:
                json.dump(data,dest,default=_json_default,ensure_ascii=False,allow_nan=False,indent=2)
                dest.write('\n')
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write_pit_export(out, catalysts, events, bars, skips, start, end, min_move_pct):
    out = Path(out)
    out.mkdir(mode=0o700,parents=True,exist_ok=True)
    sources = Counter(e.source for e in catalysts)
    source_by_id = {e.id:e.source for e in catalysts}
    source_selected = Counter(source_by_id[e.id] for e in events)
    manifest = dict(dataset=_DATASET,start_utc=start,end_utc=end,events_official=len(catalysts),
                    official_events_by_source=dict(sources),replay_events_by_source=dict(source_selected),
                    official_rth=sum(rth(e.published_at) for e in catalysts),replay_events=len(events),
                    replay_rth=sum(rth(e.published_at) for e in events),skipped=skips,min_move_pct=min_move_pct,
                    bar_coverage={f'{s}:{f}':_coverage_info(v) for (s,f),v in sorted(bars.items())},
                    sources=dict(sec='EDGAR recent submissions acceptance timestamps; not first market disclosure',
                                 fed='Published timestamps in current Fed monetary RSS; not exhaustive',
                                 bea='Published timestamps in current BEA RSS; not exhaustive',
                                 bars='Schwab historical OHLCV; not historical NBBO or archived feed vintages'),
                    methodology='Signal direction is a causal observed price move; availability time is modeled, not logged receipt.')
    _write(out/'catalysts.jsonl',(asdict(c) for c in catalysts),jsonl=True)
    _write(out/'events.jsonl',(asdict(e) for e in events),jsonl=True)
    _write(out/'bars.jsonl',(dict(symbol=s,frame=f,**asdict(b)) for (s,f),rows in sorted(bars.items()) for b in rows),jsonl=True)
    _write(out/'manifest.json',manifest)
    return manifest


def run_parameter_sweep(events,bars,base_cfg,*,forbidden=()):
    events = list(events)
    index = _prepare_bars(bars,_replay_symbols(events))

    def run(rows,cfg=base_cfg,*,ablation=False):
        return run_historical_backtest(rows,bars,cfg,dataset=_DATASET,forbidden=forbidden,
                                       compare_without_priced_in=ablation,_indexed=index).to_dict()
    baseline = run(events,ablation=True)
    thresholds = {str(v):run(events,replace(base_cfg,decision=replace(base_cfg.decision,priced_in_veto_threshold=v)))['results']
                  for v in (.55,.70,.85)}
    thresholds['off'] = baseline['ablation']
    return dict(baseline=baseline, cohorts={
        'rth_release':run([e for e in events if rth(e.published_at)]),
        'non_rth_release':run([e for e in events if not rth(e.published_at)])},
        tp_sl={f'{tp:g}/{sl:g}':run(events,replace(base_cfg,decision=replace(base_cfg.decision,
               underlying_take_profit_pct=tp,underlying_stop_loss_pct=sl)))['results']
               for tp,sl in ((3.,1.5),(5.,2.5),(6.,3.),(8.,3.))},
        priced_in=thresholds,
        hold_days={str(n):run(events,replace(base_cfg,decision=replace(base_cfg.decision,max_hold_trading_days=n)))['results']
                   for n in (1,2,3)},
        stop_type={kind:run(events,replace(base_cfg,execution=replace(base_cfg.execution,stop_order_type=kind)))['results']
                   for kind in ('STOP_LIMIT','STOP')})


def write_replay_report(output, events, bars, cfg, *, forbidden=(), manifest=None):
    path = Path(output)
    report = dict(manifest=manifest,**run_parameter_sweep(events,bars,cfg,forbidden=forbidden))
    _write(path/'report.json',report)
    return report['baseline']


def export_pit(client, sec_user_agent, start, end, output, cfg, *, min_move_pct=.15, forbidden=(), run_sweep=False):
    catalysts = sorted(fetch_sec_8k_events(sec_user_agent,start,end)+fetch_fed_and_bea_events(start,end),
                       key=lambda c:(c.published_at,c.id))
    symbols = set()
    for underlying in {c.underlying for c in catalysts}:
        symbols.add(CATALOG[underlying][0].reference)
        for direction in ('LONG','SHORT'):
            symbols.update(s.ticker for s in select_etf_candidates(underlying,direction,forbidden))
    bars = fetch_schwab_bars(client,symbols,start,end)
    events, skips = build_causal_replay_events(catalysts,bars,end,min_move_pct=min_move_pct,forbidden=forbidden)
    manifest = write_pit_export(output,catalysts,events,bars,skips,start,end,min_move_pct)
    if run_sweep:
        write_replay_report(output,events,bars,cfg,forbidden=forbidden,manifest=manifest)
    return manifest
