"""Private, bounded historical research over non-overlapping provider windows.

Archive publication/acceptance and reconstructed availability are proxies. Never
label snapshots as first-seen AI events, even when the bar clock is causal.
"""
from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict, defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from statistics import mean, pstdev
import time as clock
from functools import lru_cache

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day, nth_nyse_trading_day_after
from . import backtest as bt, entry_research as er, pit_export as pit
from .config import load_ai_event_config
from .dedup_filter import canonical_url, normalize_title, rth, score_event_importance, simhash
from .etf_universe import CATALOG, get_forbidden_dual_etf_tickers
from .models import RawEvent, utcstamp
from .sources import TokenBucketRateLimiter, get_body
from .storage import stamp
from .technical import Bar

STEP=timedelta(minutes=5)
FRAMES={'daily':'1Day','intraday':'5Min'}
REGISTRY_DATES={'AMDD':'2025-02-12','PLTD':'2024-12-11','PLTU':'2024-12-11','MUZ':'2026-06-09',
                'ANTC':'2026-11-23','ANTQ':'2026-11-23'}


def iter_windows(start,end,days=60):
    start,end=map(utcstamp,(start,end))
    if not start<end or type(days) is not int or not 1<=days<=60:
        raise ValueError('INVALID_STUDY_WINDOW')
    while start<end:
        stop=min(end,start+timedelta(days=days))
        yield start,stop
        start=stop


def _coerce_bar(row,frame):
    at=utcstamp(row['t'])
    if frame=='daily':
        day=at.astimezone(TZ_ET).date()
        if not is_nyse_trading_day(day):
            return None
        start,end=get_execution_window(day).market_open_utc,get_session_close_utc(day)
    else:
        start,end=at,at+STEP
        if at.minute%5 or at.second or at.microsecond:
            return None
    return Bar(start,end,*(row[key] for key in ('o','h','l','c','v')))


def _fast_utc(s):
    return datetime.fromisoformat(s) if s.endswith('Z') else utcstamp(s)


class BarCache:
    """Indexed 5m/1d windows. In-flight downloads are not marked complete."""
    def __init__(self,path,*,create=False):
        self.path=Path(path)
        if self.path.name=='ai_event.db' or self.path.is_symlink():
            raise ValueError('INVALID_RESEARCH_PATH')
        self.uri=self.path.absolute().as_uri()
        self._ro=None
        if create:
            self.path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            if not self.path.exists():
                self.path.touch(mode=0o600,exist_ok=False)
            with closing(sqlite3.connect(self.uri+'?mode=rw',uri=True)) as db:
                names={name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if names-{'bars','coverage'}:
                    raise ValueError('NOT_BAR_CACHE')
                db.executescript('''CREATE TABLE IF NOT EXISTS bars(symbol TEXT,frame TEXT,ended TEXT,started TEXT,
                 o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(symbol,frame,ended)) WITHOUT ROWID;
                 CREATE TABLE IF NOT EXISTS coverage(symbol TEXT,frame TEXT,started TEXT,ended TEXT,n INTEGER,
                 PRIMARY KEY(symbol,frame,started,ended)) WITHOUT ROWID;''')

    def _ro_conn(self):
        if self._ro is None:
            self._ro=sqlite3.connect(self.uri+'?mode=ro',uri=True)
        return self._ro

    def close(self):
        if self._ro is not None:
            self._ro.close()
            self._ro=None

    def load(self,symbol,frame,start,end):
        return [Bar(_fast_utc(a),_fast_utc(b),o,h,l,c,v) for a,b,o,h,l,c,v in self._ro_conn().execute('''
            SELECT started,ended,o,h,l,c,v FROM bars WHERE symbol=? AND frame=? AND ended>? AND ended<=? ORDER BY ended''',
            (symbol,frame,stamp(start),stamp(end)))]

    def latest(self,symbol,frame,at,*,min_start=None):
        sql='SELECT started,ended,o,h,l,c,v FROM bars WHERE symbol=? AND frame=? AND ended<=?'
        args=(symbol,frame,stamp(at))
        if min_start is not None:
            sql+=' AND ended>?'
            args+=(stamp(min_start),)
        row=self._ro_conn().execute(sql+' ORDER BY ended DESC LIMIT 1',args).fetchone()
        if row is None:
            return None
        a,b,*values=row
        return Bar(_fast_utc(a),_fast_utc(b),*values)

    def store(self,symbol,frame,start,end,bars):
        self.close()
        size=0
        with closing(sqlite3.connect(self.uri+'?mode=rw',uri=True)) as db,db:
            for b in bars:
                if not start<b.end<=end:
                    continue
                key=(symbol,frame,stamp(b.end),stamp(b.start),b.open,b.high,b.low,b.close,b.volume)
                inserted=db.execute('INSERT OR IGNORE INTO bars VALUES(?,?,?,?,?,?,?,?,?)',key).rowcount
                if not inserted and db.execute('SELECT * FROM bars WHERE symbol=? AND frame=? AND ended=?',key[:3]).fetchone()!=key:
                    raise ValueError('CONFLICTING_BAR_REVISION')
                size+=1
            db.execute('INSERT OR REPLACE INTO coverage VALUES (?,?,?,?,?)',(symbol,frame,stamp(start),stamp(end),size))
        return size

    def has(self,symbol,frame,start,end):
        return bool(self._ro_conn().execute('SELECT 1 FROM coverage WHERE symbol=? AND frame=? AND started=? AND ended=?',
                                           (symbol,frame,stamp(start),stamp(end))).fetchone())


def _alpaca_pages(path,headers,params,rows_key,*,fetcher=get_body,limiter=None,max_pages=240):
    limiter=limiter or TokenBucketRateLimiter(2)
    seen=set()
    for _ in range(max_pages):
        limiter.acquire()
        _,_,body=fetcher('https://data.alpaca.markets/'+path,headers=headers,params=dict(params),limit=8_000_000)
        payload=json.loads(body)
        rows=payload.get(rows_key) or []
        if not isinstance(rows,list):
            raise ValueError('INVALID_PROVIDER_ROWS')
        yield from rows
        token=payload.get('next_page_token')
        if not token:
            return
        if token in seen:
            raise ValueError('REPEATED_PAGE_TOKEN')
        seen.add(token)
        params=dict(params,page_token=token)
    raise ValueError('INCOMPLETE_PROVIDER_WINDOW')


def alpaca_headers(secrets):
    if not (secrets.alpaca_api_key and secrets.alpaca_api_secret):
        raise ValueError('ALPACA_NOT_CONFIGURED')
    return {'APCA-API-KEY-ID':secrets.alpaca_api_key,'APCA-API-SECRET-KEY':secrets.alpaca_api_secret}


def event_spans(catalysts,start,end):
    from .inverse_study import ALTERNATIVES
    spans=defaultdict(list)
    for c in catalysts:
        symbols={CATALOG[c.underlying][0].reference,'SPY'}|{x.ticker for x in CATALOG[c.underlying]}
        if c.underlying in ALTERNATIVES:
            symbols.add(ALTERNATIVES[c.underlying][0])
        available=pit.first_tradable_available_at(c.published_at)
        stop=min(end,get_session_close_utc(nth_nyse_trading_day_after(er._day(available),6)))
        for symbol in symbols:
            spans[symbol].append((max(start-timedelta(days=5),c.published_at-timedelta(days=5)),stop))
    result={}
    for symbol, ranges in spans.items():
        merged=[]
        for begin,stop in sorted(ranges):
            if begin>=stop:
                continue
            if merged and begin<=merged[-1][1]:
                merged[-1]=(merged[-1][0],max(stop,merged[-1][1]))
            else:
                merged.append((begin,stop))
        result[symbol]=[(a,b) for begin,stop in merged for a,b in iter_windows(begin,stop,25)]
    return result


def fill_cache(cache,symbols,start,end,headers,*,spans=None,fetcher=get_body,limiter=None):
    limiter=limiter or TokenBucketRateLimiter(3)
    for frame,timeframe in FRAMES.items():
        for symbol in sorted(symbols):
            if frame=='daily':
                windows=[(start-timedelta(days=45),end)]
            else:
                windows=spans.get(symbol,()) if spans is not None else iter_windows(start-timedelta(days=5),end,25)
            for begin,stop in windows:
                if cache.has(symbol,frame,begin,stop):
                    continue
                params=dict(timeframe=timeframe,limit=10000,feed='sip',adjustment='split',
                            start=stamp(begin-STEP if frame=='intraday' else begin-timedelta(days=1)),end=stamp(stop))
                rows=_alpaca_pages(f'v2/stocks/{symbol}/bars',headers,params,'bars',fetcher=fetcher,limiter=limiter)
                cache.store(symbol,frame,begin,stop,(b for x in rows if (b:=_coerce_bar(x,frame)) is not None))


def fetch_wire_windows(headers,start,end,*,fetcher=get_body,limiter=None):
    limiter=limiter or TokenBucketRateLimiter(3)
    counter={name:Counter() for name in ('old','new')}
    kept=[]
    seen=set()
    fingerprints=defaultdict(list)
    snapshots=Counter()
    refs={group[0].reference for group in CATALOG.values()}|{'GOOG'}
    for begin,stop in iter_windows(start,end,7):
        rows=_alpaca_pages('v1beta1/news',headers,dict(symbols=','.join(sorted(refs)),start=stamp(begin),end=stamp(stop),
                            limit=50,sort='asc',include_content='false'),'news',max_pages=200,fetcher=fetcher,limiter=limiter)
        for x in rows:
            try:
                pub,cns=pit._parse_precise_iso_ns(x.get('created_at'))
                _,uns=pit._parse_precise_iso_ns(x.get('updated_at'))
            except (ValueError,OverflowError):
                snapshots['missing_vintage']+=1
                continue
            if not begin<=pub<stop or x['id'] in seen or cns!=uns:
                snapshots['edited_or_duplicate_or_outside']+=1
                continue
            seen.add(x['id'])
            snapshots['unedited_snapshot']+=1
            raw=RawEvent('alpaca','benzinga','wire','wire-'+str(x['id']),x['headline'],canonical_url(x.get('url') or ''),
                         pub,pub,(x.get('summary') or '')[:700],tuple(x.get('symbols') or ()))
            for label in ('old','new'):
                points,kind,syms=score_event_importance(raw,legacy=label=='old')
                counter[label].update(k for k,f in [('typed',kind!='other'),('mapped',bool(syms)),('typed_and_mapped',kind!='other' and bool(syms)),
                    ('gte55',points>=55),('gte70',points>=70),('45–54',45<=points<55),('55–69',55<=points<70)] if f)
            if points<70 or not syms:
                continue
            h=simhash(normalize_title(raw.title))
            same=fingerprints[syms[0],int(pub.timestamp())//21600]
            if any((h^x0).bit_count()<=12 for x0 in same):
                snapshots['duplicate_candidate']+=1
                continue
            same.append(h)
            kept.append(pit.AlpacaCatalyst(raw.external_id,raw.source,syms[0],pub,raw.url,raw.title,raw.excerpt,kind,points,
                         x['created_at'],x['updated_at'],stamp()))
    return kept,dict(counts={k:dict(v) for k,v in counter.items()},coverage=dict(snapshots),strict_pit=False,
                     precision=None,recall=None,miss_rate=None)


class RollingIndex:
    """Cache daily history and bounded intraday chunks for replay."""
    def __init__(self,cache,end,max_keys=24):
        self.cache,self.end,self.max_keys=cache,end,max_keys
        self.lru=OrderedDict()
        self.daily={}
        self.at=None

    def for_time(self,at):
        self.at=at
        return self

    def get(self,key,default=None):
        if self.at is None:
            raise RuntimeError('REPLAY_CLOCK_REQUIRED')
        day=self.at.astimezone(TZ_ET).date()
        sym,frame=key
        if frame=='daily':
            if sym not in self.daily:
                bars=self.cache.load(sym,frame,datetime(1970,1,1,tzinfo=timezone.utc),self.end)
                self.daily[sym]=bt._prepare_bars({key:bars},{sym}).get(key,default)
            return self.daily[sym]
        bucket=day.toordinal()//60
        cache_key=(bucket,sym)
        if cache_key not in self.lru:
            start=min(self.at-timedelta(days=6),datetime.combine(date.fromordinal(bucket*60),time(),TZ_ET).astimezone(timezone.utc)-timedelta(days=10))
            end=min(self.end,max(get_session_close_utc(nth_nyse_trading_day_after(day,6)),
                                datetime.combine(date.fromordinal((bucket+1)*60),time(),TZ_ET).astimezone(timezone.utc)+timedelta(days=14)))
            bars=self.cache.load(sym,frame,start,end)
            self.lru[cache_key]=bt._prepare_bars({key:bars},{sym}).get(key,default)
            if len(self.lru)>self.max_keys:
                self.lru.popitem(last=False)
        else:
            self.lru.move_to_end(cache_key)
        return _bounded(self.lru[cache_key],self.at,self.end) if self.lru[cache_key] is not None else default


@dataclass(frozen=True)
class _BoundedIndex:
    inner: bt._BarIndex
    lo: datetime
    hi: datetime
    rth_bars: tuple
    rth_starts: tuple

    def latest(self,cutoff):
        bar=self.inner.latest(min(cutoff,self.hi))
        return bar if bar is not None and bar.end>self.lo else None

    def atr(self,cutoff):
        return self.inner.atr(min(cutoff,self.hi))


@lru_cache(maxsize=1024)
def _session_limits(day):
    opening=get_execution_window(day).market_open_utc if is_nyse_trading_day(day) else None
    return opening,get_session_close_utc(nth_nyse_trading_day_after(day,6))


def _bounded(inner,at,end):
    opening,limit=_session_limits(er._day(at))
    hi=min(end,limit)
    left=bisect_left(inner.rth_starts,opening or at)
    right=bisect_left(inner.rth_starts,hi)
    if right>left and inner.rth_bars[right-1].end>hi:
        right-=1
    return _BoundedIndex(inner,at-timedelta(days=6),hi,inner.rth_bars[left:right],inner.rth_starts[left:right])


class EventIndex:
    def __init__(self,frames,end):
        self._frames,self.end=frames,end
        self.at=None

    def for_time(self,at):
        self.at=at
        return self

    def get(self,key,default=None):
        if self.at is None:
            raise RuntimeError('REPLAY_CLOCK_REQUIRED')
        inner=self._frames.get(key)
        if inner is None:
            return default
        return inner if key[1]=='daily' else _bounded(inner,self.at,self.end)

    def __getitem__(self,key):
        inner=self.get(key)
        if inner is None:
            raise KeyError(key)
        return inner


def build_event_index(events,cache,end,*,include_alternatives=True):
    from .inverse_study import ALTERNATIVES
    daily={'SPY'}
    spans=defaultdict(set)
    points=defaultdict(dict)
    def add_session(symbol,day):
        if is_nyse_trading_day(day):
            start=get_execution_window(day).market_open_utc-timedelta(minutes=10)
            stop=min(end,get_session_close_utc(day))
            if start<stop:
                spans[symbol].add((start,stop))
    for e in events:
        ref=CATALOG[e.underlying][0].reference
        d0=er._day(e.available_at)
        decision=max(e.available_at,e.published_at+timedelta(minutes=15))
        d1=er._day(decision)
        base=cache.latest(ref,'intraday',min(e.published_at,end),min_start=e.published_at-timedelta(days=6))
        if base:
            points[ref][base.end]=base
        for day in {d0,d1}:
            add_session(ref,day)
        first=d1 if is_nyse_trading_day(d1) else nth_nyse_trading_day_after(d1,1)
        etf_days={d0,first,*(nth_nyse_trading_day_after(first,i) for i in range(1,7))}
        etfs={e.ticker}
        if include_alternatives and e.underlying in ALTERNATIVES:
            etfs.add(ALTERNATIVES[e.underlying][0])
        daily.update(etfs|{ref})
        for ticker in etfs:
            for day in etf_days:
                add_session(ticker,day)
    frames={(s,'daily'):cache.load(s,'daily',datetime(1970,1,1,tzinfo=timezone.utc),end) for s in daily}
    for symbol in spans.keys()|points.keys():
        merged=[]
        for left,right in sorted(spans[symbol]):
            if merged and left<=merged[-1][1]:
                merged[-1]=(merged[-1][0],max(right,merged[-1][1]))
            else:
                merged.append((left,right))
        values=points[symbol]
        for left,right in merged:
            values.update((b.end,b) for b in cache.load(symbol,'intraday',left,right))
        frames[symbol,'intraday']=values.values()
    return EventIndex(bt._prepare_bars(frames,daily),end)


def unique_events(events):
    seen=set()
    for e in sorted(events,key=lambda x:(x.published_at,x.id)):
        if e.id not in seen:
            seen.add(e.id)
            yield e


def catalysts_to_events(catalysts,cache,start,end,forbidden,*,text=False):
    """Re-use the existing causal thesis and eligibility builders on bounded frames."""
    skipped=Counter()
    result=[]
    daily_cache={}
    for c in unique_events(catalysts):
        if not start<=c.published_at<end:
            continue
        t=pit.first_tradable_available_at(c.published_at)
        if t>=end:
            skipped['AFTER_DATASET_END']+=1
            continue
        frames={}
        reference=CATALOG[c.underlying][0].reference
        symbols={s.ticker for s in CATALOG[c.underlying]}|{reference}
        for s in symbols:
            listing=REGISTRY_DATES.get(s)
            if listing and t.astimezone(TZ_ET).date().isoformat()<listing:
                continue
            if s not in daily_cache:
                daily_cache[s]=cache.load(s,'daily',start-timedelta(days=50),end)
            frames[s,'daily']=[b for b in daily_cache[s] if c.published_at-timedelta(days=45)<b.end<=t]
            times=(c.published_at,t) if s==reference else (t,)
            values={b.end:b for at in times if (b:=cache.latest(s,'intraday',at,min_start=c.published_at-timedelta(days=6)))}
            frames[s,'intraday']=sorted(values.values(),key=lambda b:b.end)
        if text:
            side=pit.classify_wire_text_rule(c.headline,c.summary)
            row=dict(id=c.id,verified=True,stance=side,confidence=1.,assets=[dict(underlying=c.underlying,direction=side,confidence=1.,strength=1.,hold_days=3)])
            events,reasons=pit._text_hypotheses([c],[row],frames,load_ai_event_config(),forbidden)
        else:
            events,reasons=pit.build_causal_replay_events([c],frames,t,forbidden=forbidden)
        result.extend(events)
        skipped.update(reasons)
    return list(pit._combine_events(result)),dict(skipped)


def session_days(start,end):
    first,last=(x.astimezone(TZ_ET).date() for x in (start,end-timedelta(microseconds=1)))
    return [first+timedelta(days=i) for i in range((last-first).days+1) if is_nyse_trading_day(first+timedelta(days=i))]


def purged_splits(days):
    def section(a,b):
        return (days[a],days[b-1]) if 0<=a<b<=len(days) else None
    n=len(days)
    cuts=(int(n*.60),int(n*.80))
    return {'development':section(0,cuts[0]),'validation':section(cuts[0]+3,cuts[1]),
            'holdout':section(cuts[1]+3,n)}


def within_section(events, section):
    if not section:
        return []
    start,end=section
    return [e for e in events if start<=er._day(e.published_at) and start<=er._day(e.available_at)
            and nth_nyse_trading_day_after(er._day(e.available_at),2)<=end]


def _trace_coverage(trace,index):
    if not hasattr(index,'for_time'):
        return er._coverage(trace,index)
    g=[]
    for x in trace:
        if x['outcome']=='CLOSED':
            index.for_time(x['available_at'])
            idx=index.get((x['ticker'],'intraday'))
            if er._coverage([x],{(x['ticker'],'intraday'):idx})['closed_with_gaps']:
                g.append(x['pnl'])
    return dict(closed_with_gaps=len(g),gap_pnl=round(sum(g),4),complete_path_pnl=round(sum(er._closed(trace).values())-sum(g),4))


def _stats(trace,days,budget,*,index=None):
    closed=sorted((x for x in trace if x['outcome']=='CLOSED'),key=lambda x:(x['exit_at'],x['id']))
    fills=[x for x in trace if x['outcome'] in ('CLOSED','UNRESOLVED')]
    distribution=Counter(er._day(x['entry_at']) for x in fills)
    pnl=[x['pnl'] for x in closed]
    wins=[x for x in pnl if x>0]
    losses=[-x for x in pnl if x<0]
    equity=peak=budget
    dd=0.
    run=longest=0
    for p in pnl:
        equity+=p
        peak=max(peak,equity)
        dd=min(dd,equity/peak-1)
        run=run+1 if p<0 else 0
        longest=max(run,longest)
    capital=[]
    for x in fills:
        capital.append((x['entry_at'],x['paid']))
        if x.get('exit_bar_start'):
            capital.append((x['exit_bar_start']+STEP,-x['paid']))
    current=peak_used=0.
    for _,delta in sorted(capital):
        current+=delta
        peak_used=max(peak_used,current)
    return dict(**er._performance(trace),**(_trace_coverage(trace,index) if index is not None else {}),filled=len(fills),
                sessions=len(days),zero_entry_sessions=sum(not distribution[d] for d in days),
                entries_per_session=len(fills)/len(days) if days else None,win_rate_pct=100*len(wins)/len(pnl) if pnl else None,
                profit_factor=sum(wins)/sum(losses) if losses else None, avg_win_loss=mean(wins)/mean(losses) if wins and losses else None,
                expected_pnl_usd=mean(pnl) if pnl else None,max_realized_drawdown_pct=100*dd,
                longest_loss_streak=longest,peak_filled_notional_per_share=peak_used,
                mean_entry_price=mean(x['paid'] for x in fills) if fills else None,
                unresolved=sum(x['outcome']=='UNRESOLVED' for x in fills))


def _market_regime(index, at):
    if hasattr(index,'for_time'):
        index.for_time(at)
    idx=index.get(('SPY','daily'))
    if not idx:
        return 'UNKNOWN'
    prices=[b.close for b in idx.bars if b.end<at][-21:]
    if len(prices)<21:
        return 'UNKNOWN'
    vol=pstdev(b/a-1 for a,b in zip(prices,prices[1:]))*252**.5
    return ('HIGH_VOL' if vol>=.20 else 'LOW_VOL')+'_'+('UP' if prices[-1]>prices[0] else 'DOWN')


def compare(events,index,cfg,start,end,forbidden,*,sources=None,kinds=None,fees_matrix=False,solo_cache=None):
    events=list(events)
    days=session_days(start,end)
    profile=dict(A_BASELINE={},B_OUTSIDE_15M=dict(timing='open_15m'),C_OUTSIDE_RANGE_BREAK=dict(timing='range_break'),
                 D_1X_BUFFER_025=dict(buffer=.25),E_MIN_RR_140=dict(rr=1.4),G_PRICED_IN_075=dict(priced=.75),NO_PRICED_IN=dict(veto=False))
    base=[]
    out={'F_CONF_60_68':dict(status='NOT_APPLICABLE',reason='NO_HISTORICAL_AI_CONFIDENCE')}
    ids={e.id:e for e in events}
    data=type('ReplaySlice',(),{'index':index,'end':end})()
    sched_cache={}
    def run(rows,*,timing='baseline',buffer=None,rr=None,priced=None,veto=True,spread=10.,extra_cfg=cfg):
        c=replace(extra_cfg,decision=replace(extra_cfg.decision,min_rr_ratio=rr or extra_cfg.decision.min_rr_ratio,
                             priced_in_veto_threshold=priced or extra_cfg.decision.priced_in_veto_threshold))
        scheduled,skips=[],Counter()
        if rows is events and timing in sched_cache:
            scheduled,skips=sched_cache[timing]
        else:
            for e in rows:
                if hasattr(index,'for_time'):
                    index.for_time(e.available_at)
                ss,sk=er._schedule([e],data,c,timing,15,'proxy')
                scheduled.extend(ss)
                skips.update(sk)
            if rows is events:
                sched_cache[timing]=scheduled,skips
        trace=[]
        bt._replay(scheduled,{},c,15,veto,forbidden,indexed=index,trace=trace,spread_bps=spread,
                   buffer_by_ticker={k:buffer for k in er._inverse_map()} if buffer else {})
        return trace,skips
    for name,opts in profile.items():
        trace,skips=run(events,**opts)
        if name=='A_BASELINE':
            base=trace
        groups=defaultdict(list)
        for row in trace:
            e=ids[row['id']]
            leverage=next(abs(s.leverage) for s in CATALOG[e.underlying] if s.ticker==e.ticker)
            score=row.get('priced_in')
            dimensions=(('side',e.direction),('session',er._cohort(e)),('leverage',str(leverage)),
                         ('market',_market_regime(index,row['available_at'])),
                         ('source',(sources or {}).get(e.id,'UNKNOWN')),
                         ('kind',(kinds or {}).get(e.id,'UNKNOWN')),
                         ('priced_in','UNKNOWN' if score is None else '<0.35' if score<.35 else '0.35–0.70' if score<.70
                          else '0.70–0.75' if score<.75 else '>=0.75'),
                         ('rr','UNKNOWN' if row.get('rr') is None else '<1.4' if row['rr']<1.4 else '1.4–1.5' if row['rr']<1.5 else '>=1.5'))
            for dimension,k in dimensions:
                groups[f'{dimension}:{k}'].append(row)
        independent=[]
        for event in events:
            key=(name,event.id)
            if solo_cache is not None and key in solo_cache:
                one=solo_cache[key]
            else:
                one,_=run([event],**opts)
                if solo_cache is not None:
                    solo_cache[key]=one
            independent.extend(one)
        out[name]=dict(portfolio=_stats(trace,days,cfg.risk.budget_usd,index=index),
                       single_signal=_stats(independent,days,cfg.risk.budget_usd,index=index),
                       skip_counts=skips,attribution=er._compare(base,trace),
                       strata={k:_stats(v,days,cfg.risk.budget_usd) for k,v in sorted(groups.items())})
    if fees_matrix:
        out['baseline_cost_sensitivity']={f'{slip}/{fee}/{spread}':_stats(run(events,spread=spread,extra_cfg=replace(cfg,
                    backtest=replace(cfg.backtest,slippage_bps=slip,fees_per_order_usd=fee)))[0],days,cfg.risk.budget_usd)
                    for slip in (8.,15.,25.) for fee in (.02,.05) for spread in (5.,10.,20.,35.)}
    return out


def main():
    import argparse
    from ..config import load_config
    from .config import load_ai_event_secrets
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--research-dir',type=Path,required=True)
    parser.add_argument('--production-root',type=Path,required=True)
    parser.add_argument('--start',default='2025-01-01T05:00:00Z')
    parser.add_argument('--end',default='2027-01-01T05:00:00Z')
    parser.add_argument('--wire-start',default='2026-05-01T04:00:00Z')
    parser.add_argument('--download',action='store_true')
    a=parser.parse_args()
    out,root=a.research_dir.resolve(),a.production_root.resolve()
    if out==root or out.is_relative_to(root):
        parser.error('research directory must be outside production')
    start,end,wire_start=map(utcstamp,(a.start,a.end,a.wire_start))
    if not start<wire_start<end or end-start>timedelta(days=732):
        parser.error('invalid research dates')
    cfg=load_ai_event_config(root/'ai_event_config.yaml')
    if cfg.mode!='paper':
        parser.error('paper only')
    forbidden=get_forbidden_dual_etf_tickers(load_config(root/'config.yaml',env_path='/dev/null'))
    if a.download:
        sec=load_ai_event_secrets(root/'.env')
        headers=alpaca_headers(sec)
        official=pit.fetch_sec_8k_events(sec.sec_edgar_user_agent,start,end-timedelta(microseconds=1))
        news,funnel=fetch_wire_windows(headers,wire_start,end)
        frozen=pit.load_catalysts(root/'.schwab/state/pit_replay_v2/catalysts.jsonl')
        frozen.extend(pit.load_catalysts(root/'.schwab/state/pit_replay_v2/alpaca_catalysts.jsonl'))
        spans=event_spans(official+news+frozen,start,end)
        cache=BarCache(out/'bars_cache.sqlite',create=True)
        pit._write(out/'historical_funnel.json',funnel)
        pit._write(out/'official.jsonl',(vars(x) for x in official),jsonl=True)
        pit._write(out/'wire.jsonl',(vars(x) for x in news),jsonl=True)
        print(json.dumps(dict(stage='bar_download',official=len(official),wire=len(news),symbols=len(spans),
                              bar_windows=sum(map(len,spans.values())),funnel=funnel)),flush=True)
        fill_cache(cache,spans,start,end,headers,spans=spans)
    else:
        cache=BarCache(out/'bars_cache.sqlite')
        official=pit.load_catalysts(out/'official.jsonl')
        news=[pit.AlpacaCatalyst(**(x|{'published_at':utcstamp(x['published_at'])})) for x in pit._read_rows(out/'wire.jsonl')]
    try:
        from .inverse_study import FOCUS, ALTERNATIVES, sample_spreads, run_inverse_study
        inverse={}
        spreads={}
        if a.download:
            dates=session_days(end-timedelta(days=20),end)[-5:]
            windows=[(datetime.combine(d,time(10),TZ_ET),datetime.combine(d,time(10,2),TZ_ET)) for d in dates]
            spreads=sample_spreads(headers,set(FOCUS.values())|{t for t,_ in ALTERNATIVES.values()},windows)
            pit._write(out/'spread_aggregates.json',spreads)
        elif (out/'spread_aggregates.json').exists():
            spreads=json.loads((out/'spread_aggregates.json').read_text())
        reports={}
        for key,cats,begin,text in [('OFFICIAL_24M_PROXY',official,start,False),('ALPACA_8M_COMBINED_PROXY',official+news,wire_start,False),
                                    ('ALPACA_8M_RULE_TEXT',news,wire_start,True)]:
            began=clock.perf_counter()
            events,skips=catalysts_to_events(cats,cache,begin,end,forbidden,text=text)
            index=build_event_index(events,cache,end)
            sources={c.id:c.source for c in cats}
            kinds={c.id:getattr(c,'kind',None) or ('sec_8k' if c.source=='sec-8k' else c.source) for c in cats}
            solo_cache={}
            days=session_days(begin,end)
            full=compare(events,index,cfg,begin,end,forbidden,sources=sources,kinds=kinds,solo_cache=solo_cache,fees_matrix=True)
            parts={}
            for name,window in purged_splits(days).items():
                if window:
                    left,right=window
                    lo=get_execution_window(left).market_open_utc
                    hi=get_session_close_utc(right)+timedelta(microseconds=1)
                    parts[name]=compare(within_section(events,window),index,cfg,lo,hi,forbidden,sources=sources,kinds=kinds,solo_cache=solo_cache)
            rolling=[]
            for i in range(60,len(days),30):
                win=(days[i],days[min(i+29,len(days)-1)])
                rolling.append(dict(start=win[0].isoformat(),end=win[1].isoformat(),arms=compare(within_section(events,win),index,cfg,
                               get_execution_window(win[0]).market_open_utc,get_session_close_utc(win[1])+timedelta(microseconds=1),forbidden,sources=sources,kinds=kinds,solo_cache=solo_cache)))
            inverse[key]=run_inverse_study(events,cache,cfg,begin,end,forbidden,spreads,index=index)
            print(json.dumps(dict(stage='replay_completed',dataset=key,signals=len(events),elapsed_sec=round(clock.perf_counter()-began,2))),flush=True)
            del index
            reports[key]=dict(strict_pit=False,news_vintage='CURRENT_SNAPSHOT_OR_SEC_ACCEPTANCE',bars='SIP_SPLIT_ADJUSTED',
                              n=len(events),skips=skips,full=full,chronological=parts,rolling_30_sessions=rolling)
        frozen=pit.load_frozen_replay(root/'.schwab/state/pit_replay_v2')
        frozen_rows=list(pit._combine_events(frozen.official+frozen.wire))
        overlap_end=min(frozen.end,end)
        if start<=frozen.start<overlap_end and all(e.available_at<overlap_end for e in frozen_rows):
            index=build_event_index(frozen_rows,cache,overlap_end)
            path=root/'.schwab/state/pit_replay_v2'
            frozen_cats=[*pit._read_rows(path/'catalysts.jsonl'),*pit._read_rows(path/'alpaca_catalysts.jsonl')]
            sources={row['id']:row['source'] for row in frozen_cats}
            kinds={row['id']:row.get('kind') or ('sec_8k' if row['source']=='sec-8k' else row['source']) for row in frozen_cats}
            reports['FROZEN_V2_SIP_OVERLAP']=dict(strict_pit=False,n=len(frozen_rows),
                full=compare(frozen_rows,index,cfg,frozen.start,overlap_end,forbidden,sources=sources,kinds=kinds))
            inverse['FROZEN_V2_SIP_OVERLAP']=run_inverse_study(frozen_rows,cache,cfg,frozen.start,overlap_end,forbidden,spreads,index=index)
        pit._write(out/'inverse_aggregates.json',inverse)
        pit._write(out/'historical_aggregates.json',reports)
        print(json.dumps({k:{'strict_pit':False,'n':v['n'],'baseline':v['full']['A_BASELINE']['portfolio']} for k,v in reports.items()}))
    finally:
        cache.close()


if __name__=='__main__':
    main()
