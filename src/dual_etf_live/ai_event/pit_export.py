"""Official event timestamps and Schwab OHLCV for a causal price-response experiment.

This does not reconstruct historical news arrival, production AI decisions, or NBBO.
The export is private research data; future bar values do not select a signal.
"""
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import tempfile

from ..calendar_utils import (TZ_ET, get_execution_window, get_session_close_utc,
                              is_nyse_trading_day, nth_nyse_trading_day_after)
from ..schwab_readonly import _check_http_ok
from .analyzer import analyze_event
from .backtest import ReplayEvent, _prepare_bars, _replay_symbols, load_jsonl, run_historical_backtest
from .dedup_filter import rth
from .etf_universe import CATALOG, CIK_TO_TICKER, select_etf_candidates
from .models import EventCluster, VerificationBundle, utcstamp
from .sources import SourceError, _SEC_LIMITER, TokenBucketRateLimiter, get_body, parse_rss_or_atom
from .technical import Bar
from .verifier import PRIMARY, retrieve_primary_text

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


_BASE_FILES = ('catalysts.jsonl','events.jsonl','bars.jsonl')
_WIRE_FILES = ('alpaca_extra_bars.jsonl','alpaca_catalysts.jsonl','alpaca_events.jsonl','manifest.json')
_SNAPSHOT_DISCLOSURE = ('Current historical snapshot only. Excluding edited stories uses information that may postdate the window; '
                        'provider publication time is not the observed first receipt time.')


def _file_sha256(path):
    with path.open('rb') as file:
        digest = sha256()
        for block in iter(lambda:file.read(1024*1024),b''):
            digest.update(block)
        return digest.hexdigest()


def _validate_files(out,manifest,files):
    digests = manifest.get('file_sha256')
    if not isinstance(digests,dict) or any(not isinstance(digests.get(name),str) for name in files):
        raise ValueError('MISSING_INTEGRITY_MANIFEST')
    if any(_file_sha256(out/name)!=digests[name] for name in files):
        raise ValueError('INTEGRITY_MISMATCH')


def _window(manifest,max_days=60):
    start,end = (utcstamp(manifest[k]) for k in ('start_utc','end_utc'))
    if not timedelta(0)<end-start<=timedelta(days=min(60,max_days)):
        raise ValueError('WINDOW_EXCEEDS_LIMIT')
    return start,end


def write_alpaca_pit_manifest(out_dir,manifest):
    out = Path(out_dir)
    frozen = dict(manifest,file_sha256={name:_file_sha256(out/name) for name in _WIRE_FILES},
                  exported_at_utc=datetime.now(timezone.utc).isoformat(),selection_bias_disclosure=_SNAPSHOT_DISCLOSURE)
    _write(out/'alpaca_manifest.json',frozen)
    return frozen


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
    manifest['file_sha256'] = {name:_file_sha256(out/name) for name in _BASE_FILES}
    _write(out/'manifest.json',manifest)
    return manifest


def _candidate_matrix(events,bars,cfg,*,forbidden,index,latencies=(1,5,15,60)):
    """Fixed research profiles; none of these writes runtime settings."""
    events,latencies,forbidden = tuple(events),tuple(latencies),frozenset(forbidden)
    base = replace(cfg,decision=replace(cfg.decision,underlying_take_profit_pct=5.,underlying_stop_loss_pct=2.5,
                                        priced_in_veto_threshold=.70),
                   execution=replace(cfg.execution,stop_order_type='STOP_LIMIT'))
    tight = replace(base,decision=replace(base.decision,underlying_take_profit_pct=3.,underlying_stop_loss_pct=1.5))
    profiles = dict(BASE_5_25=base,CAND_3_15=tight,
                    CAND_3_15_PI85=replace(tight,decision=replace(tight.decision,priced_in_veto_threshold=.85)),
                    CAND_3_15_STOP=replace(tight,execution=replace(tight.execution,stop_order_type='STOP')))
    return {key:run_historical_backtest(events,bars,profile,forbidden=forbidden,_indexed=index,
                latency_minutes_list=latencies,compare_without_priced_in=False,dataset=_DATASET).to_dict()['results']
            for key,profile in profiles.items()}


def _walk_forward_split(events,bars,cfg,*,forbidden,index,latencies=(15,)):
    """Chronological sensitivity within one export, not independent validation."""
    latencies,forbidden = tuple(latencies),frozenset(forbidden)
    ordered = sorted(events,key=lambda e:e.published_at)
    cutoff = ordered[len(ordered)//2].published_at if ordered else None
    parts = dict(first_half=[e for e in ordered if e.published_at<cutoff],
                 second_half=[e for e in ordered if e.published_at>=cutoff])
    return dict(split_at=cutoff.isoformat() if cutoff else None,
                **{key:_candidate_matrix(rows,bars,cfg,forbidden=forbidden,index=index,latencies=latencies)
                   for key,rows in parts.items()})


def run_parameter_sweep(events,bars,base_cfg,*,forbidden=()):
    events,forbidden = list(events),frozenset(forbidden)
    index = _prepare_bars(bars,_replay_symbols(events))

    def run(rows,cfg=base_cfg,*,ablation=False,atr=None):
        return run_historical_backtest(rows,bars,cfg,dataset=_DATASET,forbidden=forbidden,
                                       compare_without_priced_in=ablation,_indexed=index,atr_stop_mult=atr).to_dict()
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
        atr_stop={str(mult):run(events,atr=mult)['results'] for mult in (.75,1.,1.5)},
        walk_forward=_walk_forward_split(events,bars,base_cfg,forbidden=forbidden,index=index),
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


_AI_DATASET = 'OFFLINE_AI_TEXT_HYPOTHESIS_REPLAY'
_AI_ORIGINAL_LIMITER = TokenBucketRateLimiter(2)
_AI_CACHE_VERSION = 2


def load_catalysts(path):
    return [OfficialCatalyst(id=d['id'],source=d['source'],underlying=d['underlying'],
                             published_at=utcstamp(d['published_at']),provenance=d['provenance'])
            for d in (json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip())]


def _analysis_rows(catalysts, env_path, secrets, target, reuse_cache, max_calls):
    if type(max_calls) is not int or not 0<=max_calls<=40:
        raise ValueError('INVALID_RESEARCH_CALL_BUDGET')
    cached={}
    if reuse_cache and target.is_file():
        for line in target.read_text(encoding='utf-8').splitlines():
            row=json.loads(line)
            if row.get('version')==_AI_CACHE_VERSION:
                cached[(row['id'],row['published_at'],row.get('provenance'))]=row
    rows=[]
    calls=0
    refused=None
    research_secrets=replace(secrets,ai_event_llm_reasoning_effort='low')
    for event in catalysts:
        when=event.published_at.isoformat()
        key=event.id,when,event.provenance
        if key in cached:
            rows.append(cached[key])
            continue
        entry=PRIMARY.get(event.source)
        row=dict(version=_AI_CACHE_VERSION,id=event.id,source=event.source,underlying=event.underlying,
                 published_at=when,provenance=event.provenance,verified=False,text_len=0,stance='WATCH',
                 confidence=0.,assets=[],model=None,status='DOCUMENT_UNAVAILABLE')
        if entry is None:
            rows.append(row)
            continue
        if calls>=max_calls and refused is None:
            rows.append(dict(row,status='CALL_BUDGET'))
            continue
        if refused is None:
            try:
                text=retrieve_primary_text(event.source,entry[0],event.provenance,'',
                        sec_user_agent=secrets.sec_edgar_user_agent,sec_limiter=_AI_ORIGINAL_LIMITER)
            except SourceError as exc:
                text=None
                if exc.code.startswith('ACCESS_BLOCKED_') or exc.code in ('HTTP_429','HTTP_503'):
                    refused=exc.code
                    row['status']='OFFICIAL_SOURCE_BLOCKED'
            except (OSError,ValueError,TimeoutError):
                text=None
        else:
            rows.append(dict(row,status='OFFICIAL_FETCH_HALTED'))
            continue
        if text:
            title={'sec-8k':'Official SEC Form 8-K','fed':'Official Federal Reserve release',
                   'bea':'Official BEA release'}.get(event.source,'Official release')
            cluster=EventCluster(event.id,event.published_at,title,'macro' if event.source in ('fed','bea') else 'corporate',
                                 (event.underlying,),0,'QUEUED',())
            evidence=dict(id='E1',title=title,origin=entry[0],published_at=when,text=text)
            bundle=VerificationBundle((evidence,),.88,True,'PRIMARY_DOCUMENT_RETRIEVED')
            calls+=1
            analysis=analyze_event(cluster,bundle,env_path,research_secrets)
            row.update(verified=True,text_len=len(text),stance=analysis.stance,confidence=analysis.confidence,
                       assets=[asdict(a) for a in analysis.assets],model=analysis.model,
                       summary=analysis.summary,risks=list(analysis.risks[:2]),
                       status=analysis.summary if analysis.summary in ('MODEL_UNAVAILABLE','AI_NOT_CONFIGURED','MODEL_OUTPUT_REJECTED')
                       else 'ANALYZED')
            if row['status']=='ANALYZED':
                cached[key]=row
                _write(target,cached.values(),jsonl=True)
        rows.append(row)
    return rows,calls,refused


def _text_hypotheses(catalysts, rows, bars, cfg, forbidden):
    candidates={c.id:c for c in catalysts}
    result=[]
    mapping=Counter()
    for row in rows:
        if not row['verified'] or row['stance'] not in ('LONG','SHORT') or row['confidence']<cfg.analysis.min_confidence:
            continue
        catalyst=candidates[row['id']]
        direction=row['stance']
        assets=sorted((a for a in row['assets'] if a['underlying']==catalyst.underlying and a['direction']==direction
                       and a['confidence']>=cfg.analysis.min_confidence),key=lambda a:a['confidence']*a['strength'],reverse=True)
        if not assets:
            mapping['no_same_underlying_qualified_asset']+=1
            continue
        t=first_tradable_available_at(catalyst.published_at,confirm_minutes=5)
        for spec in select_etf_candidates(catalyst.underlying,direction,forbidden):
            done=[b for b in bars.get((spec.ticker,'intraday'),()) if b.end<=t]
            daily=sum(b.end<=t for b in bars.get((spec.ticker,'daily'),()))
            if done and daily>=15:
                last=max(done,key=lambda b:b.end)
                if last.volume>0 and t-last.end<=timedelta(minutes=7):
                    result.append(ReplayEvent(catalyst.id,catalyst.published_at,t,catalyst.underlying,direction,
                                              spec.ticker,assets[0]['hold_days']))
                    break
        else:
            mapping['missing_eligible_etf_history']+=1
    return result,dict(mapping)


def _research_comparisons(proxy, hypotheses, bars, cfg, forbidden):
    all_events=proxy+hypotheses
    index=_prepare_bars(bars,_replay_symbols(all_events))

    def run(events,config=cfg,*,atr=None,ablation=False):
        return run_historical_backtest(events,bars,config,dataset=_AI_DATASET,forbidden=forbidden,
                                       compare_without_priced_in=ablation,_indexed=index,atr_stop_mult=atr).to_dict()

    groups={}
    for name,events in (('A1_price_proxy',proxy),('A2_price_proxy_ex_mstr',[e for e in proxy if e.underlying!='MSTR']),
                        ('B_offline_ai_text',hypotheses)):
        base=run(events,ablation=True)
        groups[name]=dict(baseline=base,one_slot=run(events,replace(cfg,risk=replace(cfg.risk,max_open_positions=1)))['results'],
            fixed_6_3=run(events,replace(cfg,decision=replace(cfg.decision,underlying_take_profit_pct=6.,underlying_stop_loss_pct=3.)))['results'],
            atr={str(x):run(events,atr=x)['results'] for x in (.75,1.)},
            protection={f'{style}/{stop}':run(events,replace(cfg,execution=replace(cfg.execution,protection_style=style,
                             stop_order_type=stop)))['results'] for style in ('trigger_oco','post_fill_oco') for stop in ('STOP_LIMIT','STOP')})
    return groups


def run_ai_text_research(catalysts, bars, base_cfg, env_path, secrets, output_dir, *, forbidden=(),
                         reuse_cache=True, max_calls=40, proxy_events=None):
    """Research only: modern model hypotheses from official documents, never account or OHLCV inputs."""
    out=Path(output_dir)
    out.mkdir(mode=0o700,parents=True,exist_ok=True)
    catalysts=sorted(catalysts,key=lambda c:(c.published_at,c.id))
    if proxy_events is None:
        proxy_events=load_jsonl(out/'events.jsonl')
    rows,calls,refused=_analysis_rows(catalysts,env_path,secrets,out/'ai_decisions.jsonl',reuse_cache,max_calls)
    hypotheses,skips=_text_hypotheses(catalysts,rows,bars,base_cfg,forbidden)
    _write(out/'ai_events.jsonl',(asdict(e) for e in hypotheses),jsonl=True)
    summary=dict(dataset=_AI_DATASET,catalysts=len(catalysts),llm_calls=calls,official_fetch_halt=refused,
                 status_counts=dict(Counter(row['status'] for row in rows)),
                 stance_counts=dict(Counter(row['stance'] for row in rows if row['status']=='ANALYZED')),
                 signals=len(hypotheses),signal_mapping_skips=skips)
    _write(out/'research_report.json',dict(summary=summary,decisions=rows,
        cohorts=_research_comparisons(list(proxy_events),hypotheses,bars,base_cfg,forbidden)))
    return summary


@dataclass(frozen=True)
class AlpacaCatalyst(OfficialCatalyst):
    headline: str
    summary: str
    kind: str
    score: int
    created_at_raw: str = ''
    updated_at_raw: str = ''
    exported_at: str = ''
    version: int = 1


_ISO_NS = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})')


def _parse_precise_iso_ns(raw):
    m = _ISO_NS.fullmatch(raw) if isinstance(raw,str) else None
    if m is None:
        raise ValueError('INVALID_PROVIDER_TIMESTAMP')
    whole = utcstamp(m[1]+m[3])
    epoch = whole-datetime(1970,1,1,tzinfo=timezone.utc)
    ns = int((m[2] or '').ljust(9,'0'))
    return whole+timedelta(microseconds=ns//1000),(epoch.days*86400+epoch.seconds)*10**9+ns


def fetch_alpaca_historical_news(api_key,api_secret,start_utc,end_utc,*,symbols=None,fetcher=None,limiter=None,max_pages=200):
    from .dedup_filter import canonical_url,normalize_title,score_event_importance,simhash
    from .models import RawEvent
    if not api_key or not api_secret:
        raise ValueError('ALPACA_NOT_CONFIGURED')
    limiter = limiter or TokenBucketRateLimiter(3)
    symbols = symbols or sorted({specs[0].reference for specs in CATALOG.values()})
    params = dict(symbols=','.join(symbols),start=start_utc.isoformat(),end=end_utc.isoformat(),sort='asc',limit=50,include_content='false')
    headers = {'APCA-API-KEY-ID':api_key,'APCA-API-SECRET-KEY':api_secret}
    stats = Counter(raw_fetched=0,skipped_missing_time=0,skipped_edited=0,skipped_low_score=0,skipped_dedup=0)
    candidates = []
    exported_at = datetime.now(timezone.utc).isoformat()
    for _ in range(max_pages):
        limiter.acquire()
        _,_,body = (fetcher or get_body)('https://data.alpaca.markets/v1beta1/news',headers=headers,params=dict(params),limit=2000000)
        page = json.loads(body)
        for row in page['news']:
            stats['raw_fetched'] += 1
            try:
                t,created_ns = _parse_precise_iso_ns(row.get('created_at'))
            except (ValueError,OverflowError):
                stats['skipped_missing_time'] += 1
                continue
            if not start_utc<=t<=end_utc:
                stats['skipped_missing_time'] += 1
                continue
            try:
                _,updated_ns = _parse_precise_iso_ns(row.get('updated_at'))
            except (ValueError,OverflowError):
                updated_ns = None
            if updated_ns!=created_ns:
                stats['skipped_edited'] += 1
                continue
            event = RawEvent('alpaca','benzinga','wire','wire-'+str(row['id']),row['headline'],canonical_url(row.get('url') or ''),
                             t,t,(row.get('summary') or '')[:700],tuple(row.get('symbols') or ()))
            score,kind,subjects = score_event_importance(event)
            if score<70 or not subjects:
                stats['skipped_low_score'] += 1
                continue
            candidates.append(AlpacaCatalyst(event.external_id,'alpaca',subjects[0],t,event.url,event.title,event.excerpt,kind,score,
                                               row['created_at'],row['updated_at'],exported_at))
        if not page.get('next_page_token'):
            break
        params['page_token'] = page['next_page_token']
    else:
        raise ValueError('INCOMPLETE_NEWS_EXPORT')
    kept,seen = [],set()
    fingerprints = {}
    for x in sorted(candidates,key=lambda c:(c.published_at,c.id)):
        key = x.underlying,int(x.published_at.timestamp())//21600
        h = simhash(normalize_title(x.headline))
        hashes = fingerprints.setdefault(key,[])
        if x.id in seen or any((h^prior).bit_count()<=12 for prior in hashes):
            stats['skipped_dedup'] += 1
            continue
        hashes.append(h)
        seen.add(x.id)
        kept.append(x)
    return kept,dict(stats,kept_catalysts=len(kept))


def export_alpaca_pit(out_dir,secrets,client,*,forbidden=()):
    out = Path(out_dir)
    baseline = json.loads((out/'manifest.json').read_text())
    start,end = _window(baseline)
    _validate_files(out,baseline,_BASE_FILES)
    wire,counts = fetch_alpaca_historical_news(secrets.alpaca_api_key,secrets.alpaca_api_secret,start,end)
    bars = load_jsonl(out/'bars.jsonl',bars=True)
    needed = {'SPY'}
    for sym in {x.underlying for x in wire}:
        needed.add(CATALOG[sym][0].reference)
        for direction in ('LONG','SHORT'):
            needed.update(x.ticker for x in select_etf_candidates(sym,direction,forbidden))
    missing = {s for s in needed if not all(bars.get((s,f)) for f in ('daily','intraday'))}
    extra = fetch_schwab_bars(client,missing,start,end) if missing else {}
    extra = {k:v for k,v in extra.items() if not bars.get(k)}
    bars.update(extra)
    proxy,skips = build_causal_replay_events(wire,bars,end,forbidden=forbidden)
    manifest = dict(counts,start_utc=start.isoformat(),end_utc=end.isoformat(),extra_symbols=len(missing),
                    replay_events=len(proxy),proxy_skips=skips,score_floor=70,min_move_pct=.15,forbidden=sorted(set(forbidden)))
    _write(out/'alpaca_extra_bars.jsonl',(dict(symbol=s,frame=f,**asdict(b)) for (s,f),values in extra.items() for b in values),jsonl=True)
    _write(out/'alpaca_catalysts.jsonl',(asdict(x) for x in wire),jsonl=True)
    _write(out/'alpaca_events.jsonl',(asdict(x) for x in proxy),jsonl=True)
    return write_alpaca_pit_manifest(out,manifest)


def classify_wire_text_rule(headline,summary):
    text = (headline+' '+summary).lower()
    positive = re.search(r'\b(beats?|raises? (?:\w+ ){0,3}guidance|approved|approval|wins? (?:\w+ ){0,3}contract|buyback|upgrades?)\b',text)
    negative = re.search(r'\b(misses|missed|cuts? (?:\w+ ){0,3}guidance|probe|charges|recall|restatement|downgrades?|rejects?|denied)\b',text)
    if bool(positive)==bool(negative):
        return 'WATCH'
    return 'LONG' if positive else 'SHORT'


def _combine_events(events):
    last = {}
    for e in sorted(events,key=lambda x:(x.available_at,x.published_at,x.id)):
        prior = last.get(e.underlying)
        if prior and abs(e.published_at-prior)<=timedelta(minutes=30):
            continue
        last[e.underlying] = e.published_at
        yield e


@dataclass(frozen=True)
class FrozenReplay:
    manifest: dict
    base: dict
    start: datetime
    end: datetime
    days: int
    bars: dict
    index: dict
    official: list
    wire: list
    news: list


def load_frozen_replay(out_dir,*,max_window_days=60):
    """Verify the export without writing reports or reading model responses."""
    out = Path(out_dir)
    manifest = json.loads((out/'alpaca_manifest.json').read_text())
    base = json.loads((out/'manifest.json').read_text())
    start,end = _window(manifest,max_window_days)
    if (start,end)!=_window(base,max_window_days):
        raise ValueError('WINDOW_MISMATCH')
    _validate_files(out,manifest,_WIRE_FILES)
    _validate_files(out,base,_BASE_FILES)
    first,last = (t.astimezone(TZ_ET).date() for t in (start,end))
    days = sum(is_nyse_trading_day(first+timedelta(days=i)) for i in range((last-first).days+1))
    bars = load_jsonl(out/'bars.jsonl',bars=True)
    extra = load_jsonl(out/'alpaca_extra_bars.jsonl',bars=True)
    if any(bars.get(key) for key in extra):
        raise ValueError('OVERLAPPING_EXPORT_FRAMES')
    bars.update(extra)
    bars = {k:[b for b in values if b.end<=end] for k,values in bars.items()}
    index = _prepare_bars(bars,{s for s,f in bars})
    official = load_jsonl(out/'events.jsonl')
    wire = load_jsonl(out/'alpaca_events.jsonl')
    news = [AlpacaCatalyst(**dict(x,published_at=utcstamp(x['published_at'])))
            for x in _read_rows(out/'alpaca_catalysts.jsonl')]
    if days<=0:
        raise ValueError('NO_TRADING_DAYS')
    official_catalysts = load_catalysts(out/'catalysts.jsonl')
    if (len(news)!=manifest.get('kept_catalysts') or len(wire)!=manifest.get('replay_events') or
            len(official)!=base.get('replay_events') or len(official_catalysts)!=base.get('events_official')):
        raise ValueError('COUNT_MISMATCH')

    def verify_links(catalysts,events):
        linked = {(c.id,c.underlying,c.published_at) for c in catalysts}
        if (len({c.id for c in catalysts})!=len(catalysts) or len({e.id for e in events})!=len(events)
                or any(not start<=c.published_at<=end for c in catalysts)
                or any((e.id,e.underlying,e.published_at) not in linked or e.available_at>end for e in events)):
            raise ValueError('UNLINKED_PROXY_EVENT')

    verify_links(official_catalysts,official)
    verify_links(news,wire)
    for x in news:
        pub,created = _parse_precise_iso_ns(x.created_at_raw)
        _,updated = _parse_precise_iso_ns(x.updated_at_raw)
        if x.version!=1 or x.source!='alpaca' or pub!=x.published_at or created!=updated or not x.exported_at:
            raise ValueError('INVALID_SNAPSHOT_VINTAGE')
    rebuilt,_ = build_causal_replay_events(news,bars,end,min_move_pct=manifest.get('min_move_pct',.15),
                                           forbidden=manifest.get('forbidden',()))
    if rebuilt!=wire:
        raise ValueError('UNLINKED_PROXY_EVENT')
    return FrozenReplay(manifest,base,start,end,days,bars,index,official,wire,news)


def _read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def run_alpaca_offline_pit_replay(out_dir,cfg,*,forbidden=(),max_window_days=60):
    """Write the full offline report. Cached model output is shown separately."""
    from .scoreboard import make_watchlist_outcome,score_row,metrics
    out,forbidden = Path(out_dir),frozenset(forbidden)
    data = load_frozen_replay(out,max_window_days=max_window_days)
    manifest,days,end,bars,index = data.manifest,data.days,data.end,data.bars,data.index
    official,wire,news = data.official,data.wire,data.news
    prices = {k:{b.end:b for b in values} for k,values in bars.items()}
    def lookup(sym,intra):
        return prices.get((sym,'intraday' if intra else 'daily'),{})

    rules = []
    for x in news:
        side = classify_wire_text_rule(x.headline,x.summary)
        rules.append(dict(id=x.id,verified=True,stance=side,confidence=1.,assets=[dict(underlying=x.underlying,
                         direction=side,confidence=1.,strength=1.,hold_days=3)]))
    text,skips = _text_hypotheses(news,rules,bars,cfg,forbidden)
    def run(events):
        result = run_historical_backtest(events,bars,cfg,forbidden=forbidden,_indexed=index,dataset='FROZEN_OHLCV').to_dict()
        for x in result['results']+result['ablation']:
            x['avg_trades_day'] = round(x['trades']/days,4)
        return result
    def group(events,signals=None):
        outcomes = []
        if signals is None:
            signals = [(x.id,x.underlying,x.direction,x.available_at) for x in events]
        for key,sym,direction,at in signals:
            row = make_watchlist_outcome(dict(underlying=sym,direction=direction),trigger_kind='PIT',trigger_event_id=key,recorded_at=at)
            score_row(row,lookup,end)
            outcomes.append(row)
        return dict(baseline=run(events),rth_release=run([e for e in events if rth(e.published_at)]),
                    non_rth_release=run([e for e in events if not rth(e.published_at)]),
                    signals=metrics([x for x in outcomes if x['direction']!='WATCH']),
                    watch=metrics([x for x in outcomes if x['direction']=='WATCH']))
    rule_signals = [(x.id,x.underlying,r['stance'],first_tradable_available_at(x.published_at)) for x,r in zip(news,rules)]
    combined = list(_combine_events(official+wire))
    proxy_cohorts = dict(A_official_causal_proxy=official,C1_alpaca_causal_proxy=wire,E1_combined_causal_proxy=combined)
    groups = {key:group(rows) for key,rows in proxy_cohorts.items()}
    groups['C2_alpaca_rule_text'] = group(text,rule_signals)
    candidates = {key:_candidate_matrix(rows,bars,cfg,forbidden=forbidden,index=index) for key,rows in proxy_cohorts.items()}
    candidates['walk_forward'] = _walk_forward_split(combined,bars,cfg,forbidden=forbidden,index=index)
    candidates['rth_vs_non_rth'] = {key:_candidate_matrix([e for e in combined if rth(e.published_at)==regular],bars,cfg,
                                           forbidden=forbidden,index=index,latencies=(15,))
                                   for key,regular in (('rth_release',True),('non_rth_release',False))}
    refs = {}
    if (out/'ai_decisions.jsonl').exists():
        cached = _read_rows(out/'ai_decisions.jsonl')
        eligible,unused = _text_hypotheses(load_catalysts(out/'catalysts.jsonl'),cached,bars,cfg,forbidden)
        refs['B_official_ai_cached'] = dict(group(eligible),strict_pit=False)
    report = dict(manifest=manifest,trading_days=days,rule_counts=dict(Counter(r['stance'] for r in rules)),rule_skips=skips,
                  unedited_snapshot_proxy_cohorts=groups,candidate_comparison=candidates,
                  non_strict_cached_references=refs,strict_pit=False,
                  snapshot_unedited_proxy=True,selection_bias_disclosure=_SNAPSHOT_DISCLOSURE,
                  integrity_note='Digests verify against the supplied frozen manifests, not historical first-version arrival or manifest authenticity.')
    _write(out/'alpaca_pit_report.json',report)
    return report
