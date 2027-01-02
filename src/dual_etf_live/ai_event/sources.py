"""Bounded RSS/Atom and licensed news APIs, with durable incremental reads."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import math
import re
import ssl
import time
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urljoin, urlsplit

import requests

from .dedup_filter import SEC_ITEM_CODES, ingest, validate_event_freshness
from .etf_universe import CIK_TO_TICKER
from .models import RawEvent, utcstamp
from .storage import dump, stamp


_BLOCKED_REDIRECT = re.compile(r'(?:abuse[-_]?detection|apology|captcha|access[-_]?denied|bot[-_]?check|blocked)', re.I)
_STEADY_STATE_GAP = timedelta(minutes=10)
_INCREMENTAL_GRACE = timedelta(minutes=10)


class SourceError(Exception):
    def __init__(self, code, retry=0):
        self.code, self.retry = code, retry
        super().__init__(code)


class TokenBucketRateLimiter:
    """A conservative host budget (no burst credits)."""
    def __init__(self, rate):
        from threading import Lock
        self.interval, self.next_at, self.lock = 1/rate, 0., Lock()

    def acquire(self):
        with self.lock:
            now = time.monotonic()
            if self.next_at > now:
                time.sleep(self.next_at-now)
            self.next_at = time.monotonic() + self.interval


def parse_time(value):
    if value is None or isinstance(value,bool):
        return None
    try:
        if isinstance(value,(int,float)):
            return datetime.fromtimestamp(value, timezone.utc)
        try:
            return utcstamp(value)
        except ValueError:
            return utcstamp(parsedate_to_datetime(value))
    except (TypeError,ValueError,OverflowError,OSError):
        return None


def plain(text, limit=500):
    from html import unescape
    return ' '.join(unescape(re.sub(r'<[^>]*>', ' ', str(text or ''))).split())[:limit]


def parse_rss_or_atom(xml_text):
    if isinstance(xml_text, str):
        xml_text = xml_text.encode()
    if b'\0' in xml_text or re.search(br'<!\s*(?:DOCTYPE|ENTITY)', xml_text, re.I):
        raise SourceError('UNSAFE_XML')
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise SourceError('INVALID_XML') from None
    def tag(el):
        return el.tag.rsplit('}',1)[-1].lower()
    if tag(root) not in ('rss','feed','rdf'):
        raise SourceError('NOT_A_FEED')
    result = []
    for node in (n for n in root.iter() if tag(n) in ('entry','item')):
        if len(result)>=250:
            break
        values = {tag(e): ''.join(e.itertext()).strip() for e in node}
        link = next((e.get('href') for e in node if tag(e)=='link' and e.get('rel','alternate')=='alternate' and e.get('href')),
                    values.get('link',''))
        published = parse_time(values.get('published') or values.get('pubdate') or values.get('date'))
        updated = parse_time(values.get('updated'))
        title = plain(values.get('title'))
        if title:
            result.append(dict(title=title,url=link[:2048], external_id=(values.get('id') or values.get('guid') or link)[:512],
                               published_at=published, updated_at=updated,
                               excerpt=plain(values.get('summary') or values.get('description'),1500)))
    return result


def get_body(url, *, headers=None, params=None, session=None, limit=524288, max_redirects=0):
    deadline = time.monotonic() + 12
    current, seen, redirects = url, {url}, 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SourceError('RESPONSE_LIMIT')
        with (session or requests).get(current, headers=headers, params=params if not redirects else None,
                                       timeout=(min(3,remaining),min(8,remaining)), allow_redirects=False,
                                       stream=True) as response:
            code = response.status_code
            if response.headers.get('cf-mitigated','').casefold() == 'challenge' or code in (401,403):
                raise SourceError(f'ACCESS_BLOCKED_HTTP_{code}')
            location = response.headers.get('Location')
            if code in (301,302,303,307,308) and location:
                try:
                    target = urljoin(current, location.strip())
                    cur, nxt = urlsplit(current), urlsplit(target)
                    if _BLOCKED_REDIRECT.search(unquote(nxt.path)) or _BLOCKED_REDIRECT.search(unquote(nxt.query)):
                        raise SourceError(f'ACCESS_BLOCKED_HTTP_{code}')
                    safe = (nxt.scheme == 'https' and nxt.hostname and nxt.hostname == cur.hostname
                            and nxt.username is None and nxt.password is None and nxt.port in (None,443)
                            and '\\' not in location and not any(ord(c)<=32 or ord(c)==127 for c in location))
                except ValueError:
                    safe = False
                if safe and redirects < max_redirects and target not in seen and time.monotonic()<deadline:
                    seen.add(target)
                    current = target
                    redirects += 1
                    continue
                raise SourceError(f'HTTP_{code}')
            retry = response.headers.get('Retry-After','')
            no_retry = 0
            if code in (429,503):
                if retry.isdecimal() and len(retry)<=8:
                    no_retry = int(retry)
                elif retry and (dt:=parse_time(retry)):
                    no_retry = math.ceil((dt-datetime.now(timezone.utc)).total_seconds())
                no_retry = max(120,no_retry)
            if code not in (200,304):
                raise SourceError(f'HTTP_{code}',no_retry)
            if time.monotonic()>deadline:
                raise SourceError('RESPONSE_LIMIT')
            body = bytearray()
            if code == 200:
                for chunk in response.iter_content(16384):
                    body.extend(chunk)
                    if len(body)>limit or time.monotonic()>deadline:
                        raise SourceError('RESPONSE_LIMIT')
            return code, response.headers, bytes(body)


@dataclass(frozen=True)
class Feed:
    name: str
    url: str
    tier: str
    origin: str
    minimum_seconds: int = 20
    schedule_group: str = ''
    user_agent: str = ''
    max_bytes: int = 524_288

    def read(self, cursor, now):
        headers = {'User-Agent': self.user_agent or 'DualEtfEventMonitor/1.0'}
        for k,h in [('etag','If-None-Match'),('modified','If-Modified-Since')]:
            if cursor.get(k):
                headers[h] = cursor[k]
        code, meta, body = get_body(self.url,headers=headers,limit=self.max_bytes,max_redirects=2)
        if code == 304:
            return (), {}
        received = datetime.now(timezone.utc)
        events = tuple(self.event(row, received) for row in parse_rss_or_atom(body))
        return events, {'etag':meta.get('ETag'), 'modified':meta.get('Last-Modified')}

    def event(self, row, received):
        return RawEvent(self.name,self.origin,self.tier,received_at=received,**row)


class OfficialGovRssSource(Feed):
    pass


class CorporateWireRssSource(Feed):
    pass


class FinancialMediaRssSource(Feed):
    pass


_SEC_LIMITER = TokenBucketRateLimiter(5)
SEC_ITEMS = re.compile(r'\b(?:Items?\s*)?('+'|'.join(map(re.escape,SEC_ITEM_CODES))+r')\b',re.I)


class SecEdgar8kSource(Feed):
    def _enrich(self,events,cursor):
        if cursor.get('submissions_blocked'):
            return events, True
        # Only ask for a watchlist issuer already discovered in the EDGAR feed.
        # The accession must agree; never attach a later filing based on similar title.
        seen={}
        output=[]
        blocked=False
        for event in events:
            accession=re.search(r'\b\d{10}-\d{2}-\d{6}\b',event.external_id) or re.search(r'\b\d{10}-\d{2}-\d{6}\b',event.url)
            if not event.symbols or not accession or SEC_ITEMS.search(event.excerpt) or blocked:
                output.append(event)
                continue
            cik=next(k for k,v in CIK_TO_TICKER.items() if v==event.symbols[0]).zfill(10)
            if cik not in seen and len(seen)<4:
                try:
                    _SEC_LIMITER.acquire()
                    _,_,body=get_body(f'https://data.sec.gov/submissions/CIK{cik}.json',
                                     headers={'User-Agent':self.user_agent},limit=1_500_000)
                    filing=json.loads(body)['filings']['recent']
                    seen[cik]=dict(zip(filing['accessionNumber'],filing['items'],strict=True))
                except SourceError as exc:
                    if exc.code.startswith('ACCESS_BLOCKED'):
                        blocked=True
                    seen[cik]={}
                except (OSError, ValueError, TypeError, KeyError):
                    seen[cik]={}
            items=SEC_ITEMS.findall(seen.get(cik,{}).get(accession[0],'') or '')
            output.append(replace(event,excerpt=' '.join('Item '+i for i in items)+'. '+event.excerpt) if items else event)
        return tuple(output),blocked

    def read(self, cursor, now):
        if not re.fullmatch(r'.{2,150}\s+[^\s@]+@[^\s@]+\.[^\s@]+',self.user_agent):
            raise SourceError('SEC_CONTACT_USER_AGENT_REQUIRED',3600)
        _SEC_LIMITER.acquire()
        events,updates=super().read(cursor,now)
        events,blocked=self._enrich(events,cursor)
        return events,dict(updates,submissions_blocked=blocked)

    def event(self, row, received):
        title = row['title']
        cik = re.search(r'\((\d{4,10})\)', title)
        ticker = CIK_TO_TICKER.get(cik.group(1).lstrip('0')) if cik else None
        items = SEC_ITEMS.findall(row['excerpt'])
        if items:
            row = {**row,'excerpt':' '.join(f'Item {i}' for i in items)+'. '+row['excerpt']}
        # EDGAR Latest Filings uses Atom updated as the filing acceptance time.
        row = {**row, 'published_at':row['published_at'] or row['updated_at']}
        return RawEvent(self.name,self.origin,self.tier,received_at=received,symbols=(ticker,) if ticker else (),**row)


class FinnhubNewsSource:
    name, minimum_seconds, schedule_group = 'finnhub', 60, ''

    def __init__(self, api_key):
        self.key = api_key

    def read(self, cursor, now):
        _, _, body = get_body('https://finnhub.io/api/v1/news',headers={'X-Finnhub-Token':self.key},params={'category':'general'})
        rows = json.loads(body)
        if not isinstance(rows,list):
            raise SourceError('INVALID_PAYLOAD')
        received = datetime.now(timezone.utc)
        return tuple(RawEvent(self.name,plain(row.get('source') or 'unknown',80),'aggregator',str(row['id']),
                              plain(row['headline']),str(row.get('url',''))[:2048],parse_time(row.get('datetime')),
                              received,plain(row.get('summary'),1000),tuple(str(row.get('related','')).split(',')[:20]))
                     for row in rows[:150] if isinstance(row,dict) and 'id' in row and row.get('headline')), {}


class AlpacaNewsStreamSource:
    name, minimum_seconds, schedule_group = 'alpaca', 60, ''

    def __init__(self,key,secret):
        self.key, self.secret = key, secret

    def event(self,row):
        return RawEvent(self.name,'benzinga','wire',str(row['id']),plain(row['headline']),str(row.get('url',''))[:2048],
                        parse_time(row.get('created_at')),datetime.now(timezone.utc),plain(row.get('summary'),1000),
                        tuple(str(s) for s in (row.get('symbols') or [])[:20]),parse_time(row.get('updated_at')))

    def read(self,cursor,now):
        end = now-timedelta(seconds=2)
        previous = parse_time(cursor.get('covered_until')) or end-timedelta(minutes=15)
        start = max(end-timedelta(hours=6),previous-timedelta(minutes=2))
        params = {'start':stamp(start),'end':stamp(end),'sort':'asc','limit':50}
        headers = {'APCA-API-KEY-ID':self.key,'APCA-API-SECRET-KEY':self.secret}
        events = []
        for _ in range(12):
            _,_,body = get_body('https://data.alpaca.markets/v1beta1/news',headers=headers,params=params)
            data = json.loads(body)
            events.extend(self.event(row) for row in data['news'])
            token = data.get('next_page_token')
            if not token:
                return events, {'covered_until':stamp(end), 'backfill_truncated':previous<end-timedelta(hours=6)}
            params['page_token'] = token
        raise SourceError('BACKFILL_PAGE_LIMIT',120)

    def listen(self, push, stop, health, *, window_open=lambda: True):
        # Library is already frozen in the repository's dependency tree.
        from websockets.sync.client import connect
        backoff = 2
        while not stop.is_set():
            if not window_open():
                stop.wait(5)
                continue
            try:
                with connect('wss://stream.data.alpaca.markets/v1beta1/news', ssl=ssl.create_default_context(),
                             open_timeout=8, close_timeout=2, max_size=524288, ping_interval=20, ping_timeout=15) as ws:
                    ws.recv(timeout=8)
                    if stop.is_set() or not window_open():
                        continue
                    ws.send(json.dumps({'action':'auth','key':self.key,'secret':self.secret}))
                    if not any(m.get('msg')=='authenticated' for m in json.loads(ws.recv(timeout=8))):
                        raise SourceError('STREAM_AUTH',120)
                    if stop.is_set() or not window_open():
                        continue
                    ws.send(json.dumps({'action':'subscribe','news':['*']}))
                    while not stop.is_set() and window_open():
                        try:
                            batch = json.loads(ws.recv(timeout=5))
                        except TimeoutError:
                            continue
                        if any(row.get('T')=='error' for row in batch):
                            raise SourceError('STREAM_ERROR',120)
                        if any(row.get('T')=='subscription' for row in batch):
                            health('CONNECTED')
                            backoff = 2
                        for row in batch:
                            if row.get('T')=='n' and window_open():
                                push(self.event(row))
                if not stop.is_set() and not window_open():
                    health('OUTSIDE_MONITOR_WINDOW')
            except Exception as exc:
                health(exc.code if isinstance(exc,SourceError) else 'STREAM_DISCONNECTED')
                stop.wait(max(backoff, exc.retry if isinstance(exc,SourceError) else 0))
                backoff = min(300,backoff*2)


def configured_sources(secrets):
    sources = [OfficialGovRssSource(*row) for row in (
        ('fed','https://www.federalreserve.gov/feeds/press_all.xml','official','federalreserve.gov',5,'fed'),
        ('bls','https://www.bls.gov/feed/bls_latest.rss','official','bls.gov',15,'bls'),
        ('bea','https://apps.bea.gov/rss/rss.xml','official','bea.gov',15,'bea'),
        ('fda-drugs','https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/drugs/rss.xml','official','fda.gov',60,''),
    )]
    sources.append(OfficialGovRssSource('white-house','https://www.whitehouse.gov/news/feed/',
                                        'official','whitehouse.gov',60,max_bytes=2_097_152))
    sources += [CorporateWireRssSource('pr-newswire','https://www.prnewswire.com/rss/news-releases-list.rss','issuer','prnewswire',30,'corporate'),
                FinancialMediaRssSource('cnbc','https://www.cnbc.com/id/100003114/device/rss/rss.html','media','cnbc',90)]
    if secrets.sec_edgar_user_agent:
        sources.append(SecEdgar8kSource('sec-8k','https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&count=100&output=atom',
                                        'sec','sec.gov',20,'corporate',secrets.sec_edgar_user_agent))
    if secrets.finnhub_api_key:
        sources.append(FinnhubNewsSource(secrets.finnhub_api_key))
    if secrets.alpaca_api_key and secrets.alpaca_api_secret:
        sources.append(AlpacaNewsStreamSource(secrets.alpaca_api_key,secrets.alpaca_api_secret))
    return tuple(sources)


class SourceRegistry:
    def __init__(self, sources, store, filter_cfg):
        self.sources,self.store,self.filter_cfg = sources,store,filter_cfg

    def persist(self,name,events,updates,now,*,realtime_stream=False):
        with self.store.connect(write=True) as db:
            old = next(iter(self.store._payloads(db,'SELECT payload FROM source_cursors WHERE id=?',(name,))),{})
            prev_ok = parse_time(old.get('last_ok'))
            cold = not realtime_stream and prev_ok is None
            catchup = not realtime_stream and prev_ok is not None and now-prev_ok > _STEADY_STATE_GAP

            def classify(event):
                if cold:
                    return 'bootstrap'
                if catchup:
                    return 'backlog'
                _, ms = validate_event_freshness(event,now,self.filter_cfg)
                if ms is None:
                    return 'backlog'
                if realtime_stream:
                    return 'realtime' if ms <= 600_000 else 'backlog'
                return 'realtime' if utcstamp(event.published_at) >= prev_ok-_INCREMENTAL_GRACE else 'backlog'

            tagged = (replace(event,ingest_kind=classify(event)) for event in events)
            new, inserted = ingest(db,tagged,now,self.filter_cfg,return_new=True)
            latencies = [ms for event in inserted if event.ingest_kind == 'realtime'
                         and (ms:=validate_event_freshness(event,now,self.filter_cfg)[1]) is not None]
            sample = (old.get('latency_sample',[])+latencies)[-128:]
            sorted_sample = sorted(sample)
            metrics = {f'p{p}_ingest_ms':sorted_sample[math.ceil(len(sorted_sample)*p/100)-1] if sorted_sample else None for p in (50,95)}
            cursor = dict(old, **updates)
            for kind in ('bootstrap','backlog','realtime'):
                key = f'{kind}_seen'
                cursor[key] = old.get(key,0)+sum(event.ingest_kind == kind for event in inserted)
            cursor.update(metrics,last_ok=stamp(now),last_error=None,seen=old.get('seen',0)+new,latency_sample=sample,failures=0,
                          last_latency_ms=latencies[-1] if latencies else old.get('last_latency_ms'),
                          primed_at=stamp(now) if cold or catchup else old.get('primed_at') or stamp(now))
            db.execute('INSERT OR REPLACE INTO source_cursors VALUES (?,?)',(name,dump(cursor)))
        return new

    def collect(self,now,mode,seconds,scheduled=None):
        due = []
        for source in self.sources:
            cursor = self.store.cursor(source.name)
            if str(cursor.get('last_error') or '').startswith('ACCESS_BLOCKED_'):
                continue
            if mode=='BURST' and source.schedule_group != scheduled.source:
                interval = max(20,source.minimum_seconds)
            elif mode=='ACTIVE' and source.schedule_group=='fed':
                interval = max(20,seconds)
            else:
                interval = max(seconds,source.minimum_seconds)
            last = parse_time(cursor.get('attempted'))
            retry = parse_time(cursor.get('retry_at'))
            if (not last or (now-last).total_seconds()>=interval) and (not retry or retry<=now):
                due.append((source,cursor))
        def scan(item):
            source,cursor = item
            try:
                events,updates = source.read(cursor,now)
                captured = max([now] + [e.received_at for e in events])
                return self.persist(source.name,events,dict(updates,attempted=stamp(now),retry_at=None),captured)
            except Exception as exc:
                failures = min(10,cursor.get('failures',0)+1)
                delay = max(10*2**min(5,failures),exc.retry if isinstance(exc,SourceError) else 0)
                self.store.set_cursor(source.name,dict(cursor,attempted=stamp(now),failures=failures,
                        retry_at=stamp(now+timedelta(seconds=delay)),last_error=exc.code if isinstance(exc,SourceError) else type(exc).__name__))
                return 0
        if len(due)<=1:
            return sum(map(scan,due))
        with ThreadPoolExecutor(max_workers=6) as pool:
            return sum(pool.map(scan,due))
