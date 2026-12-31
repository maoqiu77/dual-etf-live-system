"""Targeted evidence retrieval; model outputs never cause network requests."""
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import ipaddress
import re
import socket
from urllib.parse import parse_qs, urlsplit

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
    _SKIP = frozenset(('script','style','noscript','svg','template','nav','footer','aside','form'))
    _VOID = frozenset(('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.article_parts, self.content_parts = [], [], []
        self.stack = []
        self.hidden_depth = self.article_depth = self.content_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._VOID:
            return
        attrs=dict(attrs)
        ignored=tag in self._SKIP or (tag=='header' and not self.article_depth)
        name=(attrs.get('id') or '').lower()
        visible=not (ignored or self.hidden_depth)
        article=visible and (tag in ('main','article') or (attrs.get('role') or '').lower()=='main'
                            or name in ('article','main-content'))
        content=visible and name=='content'
        self.stack.append((tag,ignored,article,content))
        self.hidden_depth+=ignored
        self.article_depth+=article
        self.content_depth+=content

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]!=tag:
                continue
            # HTML may omit some nested end tags. Unwind to the matching container.
            for _,ignored,article,content in self.stack[i:]:
                self.hidden_depth-=ignored
                self.article_depth-=article
                self.content_depth-=content
            del self.stack[i:]
            break

    def handle_data(self,data):
        if not self.hidden_depth and (text:=' '.join(data.split())):
            self.parts.append(text)
            if self.article_depth:
                self.article_parts.append(text)
            if self.content_depth:
                self.content_parts.append(text)

    def full_text(self):
        return ' '.join(self.parts)

    def extracted_text(self):
        for parts in (self.article_parts,self.content_parts):
            text=' '.join(parts)
            if len(text)>=200:
                return text
        return self.full_text()


_SEC_INDEX = re.compile(r'(?P<folder>/Archives/edgar/data/\d{1,10}/(?P<dir>\d{18})/)(?P<accession>\d{10}-\d{2}-\d{6})-index\.html?',re.I)
_SEC_FILE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,149}\.(?:html?|txt)',re.I)
_SEC_SKIP = re.compile(r'(?:^R\d+\.|financial[_-]?report|filing[_-]?summary|-index\.)',re.I)
_SEC_EXHIBIT = re.compile(r'ex99|99[-_]1',re.I)


class FilingLinks(HTMLParser):
    """Read document type and links from a single EDGAR filing's table rows."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows=[]
        self.row=None
        self.cell=None

    def handle_starttag(self, tag, attrs):
        if tag=='tr':
            self.row=([],[])
        elif self.row is not None:
            if tag=='td':
                self.cell=[]
            elif tag=='a':
                href=dict(attrs).get('href')
                if href:
                    self.row[0].append(href)

    def handle_endtag(self, tag):
        if tag=='td' and self.row is not None and self.cell is not None:
            self.row[1].append(' '.join(self.cell).strip().upper())
            self.cell=None
        elif tag=='tr' and self.row is not None:
            self.rows.append(self.row)
            self.row=self.cell=None

    def handle_data(self,data):
        if self.cell is not None and data.strip():
            self.cell.append(data.strip())


def _sec_document(href, folder):
    if chr(92) in href or any(ord(c)<=32 for c in href):
        return None
    try:
        u=urlsplit(href)
        if u.netloc and (u.scheme!='https' or u.netloc.lower()!='www.sec.gov') or u.scheme and not u.netloc or u.fragment:
            return None
        if u.path in ('/ix','/ixviewer/doc/action'):
            q=parse_qs(u.query,max_num_fields=3)
            if set(q)!={'doc'} or len(q['doc'])!=1:
                return None
            path=q['doc'][0]
        elif u.query:
            return None
        else:
            path=u.path if u.path.startswith('/') else folder+u.path
    except ValueError:
        return None
    name=path.removeprefix(folder)
    if not path.startswith(folder) or not _SEC_FILE.fullmatch(name) or _SEC_SKIP.search(name):
        return None
    return 'https://www.sec.gov'+path,name


def _filing_documents(html, index):
    parser=FilingLinks()
    parser.feed(html)
    exhibit=main=None
    for hrefs,cells in parser.rows:
        for href in hrefs:
            if not (doc:=_sec_document(href,index['folder'])):
                continue
            url,name=doc
            if 'EX-99.1' in cells or _SEC_EXHIBIT.search(name):
                exhibit=exhibit or url
            elif '8-K' in cells or '8-K/A' in cells:
                main=main or url
    return exhibit,main


def _visible_text(body,headers):
    content=headers.get('Content-Type','').casefold()
    if 'html' not in content and 'text/plain' not in content:
        return '', '', ''
    document=body.decode('utf-8',errors='replace')
    parser=VisibleText()
    parser.feed(document)
    return parser.extracted_text(), document, parser.full_text()


def retrieve_primary_text(source, origin, url, title, *, sec_user_agent='', sec_limiter=None):
    """Retrieve allowlisted original documents; never follow redirects or cross filings."""
    entry=PRIMARY.get(source)
    if not entry:
        return None
    expected,hosts,paths=entry
    if origin!=expected or not any(urlsplit(url).path.startswith(p) for p in paths):
        return None
    safe=validate_safe_public_https_url(url,hosts=hosts)
    is_sec=source=='sec-8k'
    if is_sec:
        if not sec_user_agent:
            return None
        if sec_limiter is None:
            from .sources import _SEC_LIMITER
            sec_limiter=_SEC_LIMITER
        sec_limiter.acquire()
    headers={'User-Agent':sec_user_agent if is_sec else 'DualEtfEventMonitor/1.0'}
    _, meta, body=get_body(safe,limit=262144,headers=headers)
    text, document, full_text=_visible_text(body,meta)
    if len(text)<80:
        return None
    terms={word for word in normalize_title(title).split() if len(word)>3}
    if title and (not terms or len(terms & set(normalize_title(full_text[:20000]).split()))<min(3,len(terms))):
        return None
    if not is_sec or not (index:=_SEC_INDEX.fullmatch(urlsplit(safe).path)):
        return text[:6500]
    if index['dir']!=index['accession'].replace('-',''):
        return None
    parts=[text[:800]]
    for link,label,cap in zip(_filing_documents(document,index),('Exhibit 99.1','Form 8-K'),(4500,6500),strict=True):
        if not link:
            continue
        file_url=validate_safe_public_https_url(link,hosts=hosts)
        sec_limiter.acquire()
        try:
            _, file_meta, file_body=get_body(file_url,limit=1_048_576,headers=headers)
        except SourceError as exc:
            if exc.code not in ('HTTP_404','RESPONSE_LIMIT'):
                raise
            continue
        contents,_,_=_visible_text(file_body,file_meta)
        if len(contents)>=80:
            parts.append(f'{label}: {contents[:cap]}')
    return '\n\n'.join(parts)[:6500] if len(parts)>1 else None


def _retrieve(event,user_agent,sec_limiter):
    return retrieve_primary_text(event.source,event.origin,event.url,event.title,
                                 sec_user_agent=user_agent,sec_limiter=sec_limiter)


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
