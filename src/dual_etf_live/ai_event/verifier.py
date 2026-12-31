"""Targeted evidence retrieval; model outputs never cause network requests."""
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import ipaddress
import socket
from urllib.parse import urlsplit

from .dedup_filter import canonical_url, normalize_title, validate_event_freshness
from .sources import SourceError, get_body

from .models import VerificationBundle

# Do not fetch arbitrary wire links or search-result URLs. These exact public
# endpoints have independently controlled, trusted DNS; redirects are rejected.
PRIMARY = {
    'fed': ('federalreserve.gov', ('www.federalreserve.gov',), ('/newsevents/', '/monetarypolicy/')),
    'bls': ('bls.gov', ('www.bls.gov',), ('/news.release/',)),
    'bea': ('bea.gov', ('www.bea.gov',), ('/news/',)),
    'white-house': ('whitehouse.gov', ('www.whitehouse.gov',), ('/presidential-actions/', '/fact-sheets/', '/briefings-statements/', '/releases/')),
    'fda-drugs': ('fda.gov', ('www.fda.gov',), ('/drugs/', '/news-events/press-announcements/')),
    'sec-8k': ('sec.gov', ('www.sec.gov',), ('/Archives/edgar/data/',)),
}


def validate_safe_public_https_url(url, *, hosts, resolver=socket.getaddrinfo):
    parsed = urlsplit(url)
    if (parsed.scheme!='https' or parsed.hostname not in hosts or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None,443) or '\\' in url
            or any(ord(c)<=32 for c in url)):
        raise ValueError('UNTRUSTED_URL')
    peers = resolver(parsed.hostname,443,type=socket.SOCK_STREAM)
    if not peers or any((not (ip:=ipaddress.ip_address(row[4][0])).is_global) or ip.is_multicast or ip.is_reserved for row in peers):
        raise ValueError('UNTRUSTED_ADDRESS')
    return url


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], []

    def handle_starttag(self, tag, attrs):
        if tag in ('script','style','noscript','svg','template'):
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1]==tag:
            self.hidden.pop()

    def handle_data(self,data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def _retrieve(event,user_agent,sec_limiter):
    origin,hosts,paths = PRIMARY[event.source]
    if event.origin!=origin or not any(urlsplit(event.url).path.startswith(p) for p in paths):
        return None
    url = validate_safe_public_https_url(event.url,hosts=hosts)
    if event.source == 'sec-8k':
        if not user_agent:
            return None
        sec_limiter.acquire()
    _, headers, body = get_body(url,limit=262144,headers={'User-Agent':user_agent or 'DualEtfEventMonitor/1.0'})
    if 'html' not in headers.get('Content-Type','').casefold() and 'text/plain' not in headers.get('Content-Type','').casefold():
        return None
    parser = VisibleText()
    parser.feed(body.decode('utf-8',errors='replace'))
    text = ' '.join(parser.parts)
    if len(text)<80:
        return None
    terms = {s for s in normalize_title(event.title).split() if len(s)>3}
    if not terms or len(terms & set(normalize_title(text[:20000]).split())) < min(3,len(terms)):
        return None
    return text[:6500]


def verify_event(cluster, now, cfg, *, sec_user_agent='', sec_limiter=None, fetcher=None):
    from .sources import TokenBucketRateLimiter
    sec_limiter = sec_limiter or TokenBucketRateLimiter(5)
    candidates = [e for e in cluster.evidence if e.source in PRIMARY and e.url and validate_event_freshness(e,now,cfg)[0]=='FRESH']
    candidates = list({e.url:e for e in reversed(candidates)}.values())[:3]
    def read(e):
        try:
            text = (fetcher or _retrieve)(e,sec_user_agent,sec_limiter)
            return (e,text) if text else None
        except (OSError, ValueError, SourceError, TimeoutError):
            return None
    with ThreadPoolExecutor(max_workers=3) as pool:
        verified = [item for item in pool.map(read,candidates) if item]
    published = {e.url for e,_ in verified}
    evidence = tuple(dict(id=f'E{i}',title=e.title,origin=e.origin,url=canonical_url(e.url),
                          published_at=e.published_at.isoformat(),text=text)
                     for i,(e,text) in enumerate(verified,1))
    # Syndication, source-name metadata and raw RSS summaries are not independent verification.
    return VerificationBundle(evidence,.88 if published else 0.,bool(published),
                              'PRIMARY_DOCUMENT_RETRIEVED' if published else 'AWAITING_PRIMARY_DOCUMENT')
