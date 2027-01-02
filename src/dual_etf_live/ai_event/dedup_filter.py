"""Deterministic, version-aware first pass. Never calls a model."""
from dataclasses import replace
from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
import json
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day
from .etf_universe import CATALOG, CIK_TO_TICKER, extract_underlyings_from_text, normalize_underlying
from .models import EventCluster, RawEvent, utcstamp
from .storage import dump, stamp

_PREFIX = re.compile(r'^(?:(?:breaking|urgent|corrected|correction|update\s*\d*|exclusive)[:\s—–-]+)+', re.I)
_NOISE = re.compile(
    r'\b(?:opinion|recap|weekly roundup|stocks to watch|form 4|10b5-1|regular quarterly dividend|preview|what to expect|'
    r'class action|lead plaintiff|shareholder alert|investor alert|deadline alert|reminds (?:shareholders|investors)|law firm)\b',
    re.I,
)
SEC_ITEM_CODES = ('1.01','1.02','1.05','2.01','2.02','2.05','2.06','3.01','4.02','5.01','5.02','7.01','8.01')
_EXTRA_NOISE = re.compile(r'\b(?:price target|reiterates? (?:its )?rating|earnings (?:date|preview)|to report (?:its )?(?:quarterly |financial )?(?:results|earnings)|conference participation|investor conference|regular cash dividend)\b',re.I)
_KINDS = {
    'earnings': r'\bguidance\b|\bearnings\b|financial results|\breports? .*quarter|item\s+2\.02',
    'macro': (r'\bfomc\b|fed(?:eral reserve)? .*rates?|consumer price index|producer price index|\bcpi\b|\bppi\b|\bpce\b|'
              r'employment situation|nonfarm|\bgdp\b|personal income and outlays|monetary policy|employment cost index|'
              r'job openings and labor turnover|\b(?:u\.?s\.?|bls)\s+(?:nfp|eci|jolts)\b'),
    'policy': r'tariff|export controls?|executive order|sanctions?|trade ban|oil supply|opec',
    'regulatory': r'fda .*approv|complete response letter|\brecall\b|\brestatement\b|\b(?:sec|doj)\b.{0,40}\b(?:probe|charges?|investigation)',
    'corporate': r'acquisition|merger|resign|terminates?|material agreement|\bcontract\b|item\s+(?:1\.01|2\.05|4\.02|5\.02|7\.01|8\.01)',
}
_EXTRA_KINDS = {
    'earnings': r'\b(?:revenue outlook|sales outlook|quarterly deliveries|preliminary financial results|(?:beats?|misses?) (?:wall street|estimates))\b',
    'policy': r'\b(?:export restrictions?|export licensing|trade restrictions?|export ban|opec\+)\b',
    'regulatory': r'\b(?:antitrust (?:lawsuit|probe|investigation)|regulatory investigation|civil penalty|fda (?:clearance|approval)|item\s+4\.02)\b',
    'corporate': (r'\b(?:share repurchases?|stock buybacks?|spin[- ]off|definitive agreement|multi[- ]year contract|'
                  r'convertible (?:notes|debt)|reverse stock split|stock split|appoints? (?:a new )?(?:chief|ceo|cfo)|'
                  r'launch(?:es|ed) (?:its |a )?(?:new |next-generation )?(?:gpu|chip|processor|ai model)\b|'
                  r'item\s+(?:1\.02|1\.05|2\.01|2\.06|3\.01|5\.01))\b'),
}
_TOPIC = re.compile(r'\b(?:acquisition|merger|buyback|repurchase|contract|guidance|earnings|tariffs?|lawsuit|cpi|gdp|pce|fomc)\b',re.I)
_TIERS = {'official':35, 'sec':30, 'wire':25, 'issuer':20, 'aggregator':18, 'media':10}


def canonical_url(url, *, evidence_identity=False):
    try:
        p = urlsplit(url)
        if p.scheme.lower() != 'https' or not p.hostname or p.username or p.password or p.port not in (443,None):
            return ''
        tracking = {'gclid','fbclid','mc_cid','mc_eid','msclkid','yclid'}
        secrets = {'apikey','api_key','token','access_token','signature'}
        query = [(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True,max_num_fields=30)
                 if not k.lower().startswith('utm_') and k.lower() not in tracking
                 and (evidence_identity or k.lower() not in secrets)]
        return urlunsplit(('https',p.hostname.lower(),p.path or '/',urlencode(query),''))
    except ValueError:
        return ''


def normalize_title(text):
    t = unicodedata.normalize('NFKC', text)
    t = _PREFIX.sub('', t)
    t = re.sub(r'\((?:Reuters|Benzinga|AP|Bloomberg)\)', '', t, flags=re.I)
    return ' '.join(re.findall(r'[+-]?\d+(?:\.\d+)?%?|[^\W\d_]+', t.casefold()))


def revision_signal(title, version=''):
    return '|'.join((version, *re.findall(
        r'(?<!\w)[+-]?\d+(?:\.\d+)?%?|\b(?:Q[1-4]|raises?|cuts?|up|down|beats?|miss(?:es)?|approved?|rejects?|not|suspend\w*|correct\w*|withdraw\w*)\b',
        title.lower(), flags=re.I)))


def simhash(text):
    weights = [0]*64
    for token in set(text.split()):
        bits = int.from_bytes(sha256(token.encode()).digest()[:8], 'big')
        for i in range(64):
            weights[i] += 1 if bits & (1 << i) else -1
    return sum(1 << i for i,v in enumerate(weights) if v > 0)


@lru_cache(maxsize=512)
def _rth_bounds(session):
    if not is_nyse_trading_day(session):
        return None
    return get_execution_window(session).market_open_utc, get_session_close_utc(session)


def rth(now):
    now = utcstamp(now)
    bounds = _rth_bounds(now.astimezone(TZ_ET).date())
    return bounds is not None and bounds[0] <= now < bounds[1]


def rth_elapsed_minutes(start_utc, end_utc):
    """Elapsed NYSE minutes for pricing, capped monotonically at 450 minutes.

    Session labels are Eastern dates. Intersect the actual open/close instants
    in UTC, including early closes, before applying the research clock cap.
    """
    start, end = utcstamp(start_utc), utcstamp(end_utc)
    if end <= start:
        return 0.0
    day, last = (t.astimezone(TZ_ET).date() for t in (start,end))
    elapsed = 0.0
    while day <= last:
        if bounds := _rth_bounds(day):
            elapsed += max(0.,(min(end,bounds[1])-max(start,bounds[0])).total_seconds()/60)
            if elapsed>=450.:
                return 450.
        day += timedelta(days=1)
    return elapsed


def cluster_first_published_at(cluster):
    if cluster.first_published_at:
        return utcstamp(cluster.first_published_at)
    return min((utcstamp(e.published_at) for e in cluster.evidence if e.published_at),default=None)


def validate_publication_freshness(published_at, now, cfg, *, received_at=None, max_future_seconds=0):
    if published_at is None:
        return 'NO_TIMESTAMP', None
    now = utcstamp(now)
    publication = utcstamp(published_at)
    ingested = (utcstamp(received_at)-publication).total_seconds() if received_at is not None else 0
    age = (now-publication).total_seconds()
    minutes = cfg.max_overnight_age_minutes
    if rth(now):
        opening = get_execution_window(now.astimezone(TZ_ET).date()).market_open_utc
        if not (publication < opening and now < opening + timedelta(minutes=30)):
            minutes = cfg.max_breaking_age_minutes
    if ingested < -max_future_seconds or age < -max_future_seconds:
        return 'CLOCK_SKEW', None
    return ('EXPIRED' if age > minutes*60 else 'FRESH'), round(max(0, ingested)*1000)


def validate_event_freshness(event,now,cfg,*,max_future_seconds=60):
    return validate_publication_freshness(event.published_at,now,cfg,received_at=event.received_at,
                                          max_future_seconds=max_future_seconds)


def score_event_importance(event, *, legacy=False):
    text = f'{event.title} {event.excerpt[:700]}'
    filing = (event.source=='sec-8k' and event.tier=='sec'
              and re.match(r'^\s*8-K(?:/A)?\b.*?\((\d{4,10})\)',event.title,re.I))
    if filing:
        # EDGAR titles contain issuer names such as "... ENERGY INC". Their
        # words are not sector tickers. A known filer ID outranks text aliases.
        symbol = CIK_TO_TICKER.get(filing.group(1).lstrip('0'))
        subjects = (symbol,) if symbol and not (legacy and symbol in ('MU','SMCI')) else ()
    else:
        provider = event.symbols if legacy else tuple(normalize_underlying(s.strip().upper()) for s in event.symbols if isinstance(s,str))
        subjects = tuple(dict.fromkeys(s for s in (*provider, *extract_underlyings_from_text(text,legacy=legacy)) if s in CATALOG and not (legacy and s in ('MU','SMCI','BITCOIN','SILVER','DOW30'))))
    kind = next((k for k, pattern in _KINDS.items() if re.search(pattern, text, re.I)), 'other')
    if not legacy:
        if re.search(r'\bitem\s+4\.02\b',text,re.I) and event.tier=='sec':
            kind='regulatory'
        elif kind=='other':
            kind=next((k for k,p in _EXTRA_KINDS.items() if re.search(p,text,re.I)), 'other')
    if event.source=='bls' and event.tier=='official' and re.search(r'\b(?:NFP|JOLTS|ECI)\b',event.title):
        kind = 'macro'
    score = _TIERS.get(event.tier,0) + (30 if kind != 'other' else 0) + (20 if subjects else 0)
    if _NOISE.search(event.title) or not legacy and _EXTRA_NOISE.search(event.title):
        score -= 75
    if (event.tier == 'media' or (event.tier == 'sec' and (kind == 'other' or not subjects))
            or (event.tier in ('wire','issuer') and not subjects and kind != 'macro')):
        score = min(score, 49)
    return max(0, min(score,100)), kind, subjects


def event_from_dict(d):
    return RawEvent(**{**d, 'symbols':tuple(d['symbols']), 'received_at':utcstamp(d['received_at']),
                       'published_at':utcstamp(d['published_at']) if d['published_at'] else None,
                       'updated_at':utcstamp(d['updated_at']) if d['updated_at'] else None})


def cluster_from_dict(d):
    return EventCluster(**{**d, 'first_seen':utcstamp(d['first_seen']), 'subjects':tuple(d['subjects']),
                           'first_published_at':utcstamp(d['first_published_at']) if d.get('first_published_at') else None,
                           'evidence':tuple(event_from_dict(e) for e in d['evidence'])})


def ingest(db, events, now, cfg, *, return_new=False):
    """Run in the caller's transaction, including cursor advancement."""
    rows = list(db.execute('SELECT state,payload FROM event_clusters WHERE first_seen>=? ORDER BY first_seen DESC LIMIT 750',
                           (stamp(now-timedelta(hours=6)),)))
    clusters = [replace(cluster_from_dict(json.loads(raw)), state=state) for state,raw in rows]
    accepted = 0
    inserted = []
    for event in events:
        title = normalize_title(event.title)
        if not title:
            continue
        url = canonical_url(event.url)
        event = replace(event, url=url)
        base = f'{event.source}\n{event.external_id or url or title}'
        revision = revision_signal(event.title, event.version)
        # Rolling government URLs and generic titles can repeat next month.
        issued = stamp(event.published_at) if event.published_at and event.tier in ('official','sec') else ''
        digest = sha256(f'{base}\n{title}\n{revision}\n{issued}'.encode()).hexdigest()
        if db.execute('SELECT 1 FROM raw_events WHERE id=?', (digest,)).fetchone():
            continue
        score, kind, subjects = score_event_importance(event)
        freshness, _ = validate_event_freshness(event, now, cfg)
        ready = score >= cfg.min_pre_score and freshness == 'FRESH' and event.tier != 'media'
        match = parent = None
        tokens = set(title.split())
        h = simhash(title)
        for c in clusters:
            if c.kind != kind or (subjects and c.subjects and not set(subjects).intersection(c.subjects)):
                continue
            same_ref = any((event.external_id and (ev.source, ev.external_id) == (event.source,event.external_id))
                           or (url and ev.url == url) for ev in c.evidence)
            if c.revision_key != revision:
                if same_ref:
                    parent = c.parent_id or c.id
                continue
            original = normalize_title(c.headline)
            other = set(original.split())
            common = tokens & other
            similarity = len(common)/len(tokens | other)
            same_subject = bool(set(subjects) & set(c.subjects))
            matching_topics = set(_TOPIC.findall(title)) == set(_TOPIC.findall(original))
            if same_ref or title == original or (matching_topics and bool(subjects)==bool(c.subjects) and len(common)>=4 and ((similarity>=.55 and (h^simhash(original)).bit_count()<=24)
                                                  or (same_subject and similarity>=.40 and (h^simhash(original)).bit_count()<=20))):
                match = c
                break
        if match:
            first_pub = cluster_first_published_at(match) or event.published_at
            if event.published_at and event.tier in ('official','sec') and first_pub:
                first_pub = min(first_pub,event.published_at)
            can_queue = ready and validate_publication_freshness(first_pub,now,cfg)[0]=='FRESH'
            state = 'QUEUED' if can_queue and match.state in ('LOW_SCORE','NO_TIMESTAMP','CLOCK_SKEW','EXPIRED','AWAITING_EVIDENCE') else match.state
            evidence = match.evidence
            if len(evidence) < 16:
                evidence += (event,)
            cluster = replace(match, evidence=evidence, first_published_at=first_pub, score=max(score,match.score), state=state,
                              subjects=tuple(dict.fromkeys((*match.subjects,*subjects))))
            clusters.remove(match)
        else:
            state = 'QUEUED' if ready else freshness if freshness != 'FRESH' else 'LOW_SCORE'
            cluster = EventCluster(digest, now, event.title, kind, subjects, score, state, (event,), revision, parent, event.published_at)
        accepted += 1
        clusters.append(cluster)
        db.execute('INSERT INTO raw_events VALUES (?,?,?,?)', (digest,cluster.id,stamp(event.received_at),dump(event)))
        db.execute('INSERT OR REPLACE INTO event_clusters VALUES (?,?,?,?)', (cluster.id,stamp(cluster.first_seen),cluster.state,dump(cluster)))
        if return_new:
            inserted.append(event)
    return (accepted, inserted) if return_new else accepted
