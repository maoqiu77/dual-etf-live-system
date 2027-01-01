"""Release scheduling; unknown times never become guessed release times."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
import re
import stat

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day
from .config import MonitorConfig
from .models import utcstamp


@dataclass(frozen=True)
class ScheduledRelease:
    at: datetime
    title: str
    source: str
    source_url: str = ''


_SCHEDULE_SOURCES = {
    'bls': {'https://www.bls.gov/schedule/2027/home.htm'},
    'bea': {'https://www.bea.gov/news/schedule'},
    'fed': {'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm',
            'https://www.federalreserve.gov/newsevents/pressreleases/monetary20261112a.htm'},
}


def release_source(title):
    t = title.casefold()
    if (re.search(r'\b(?:cpi|ppi|nfp|eci|jolts)\b',t)
            or any(x in t for x in ('nonfarm','employment situation','consumer price index','producer price index',
                                    'employment cost index','job openings and labor turnover'))):
        return 'bls'
    if any(x in t for x in ('pce','gdp','gross domestic product','personal income and outlays')):
        return 'bea'
    if any(x in t for x in ('fomc','fed interest rate decision','federal reserve')):
        return 'fed'
    return ''


def in_monitor_window(now_utc, cfg):
    now = utcstamp(now_utc)
    today = now.astimezone(TZ_ET).date()
    if not is_nyse_trading_day(today):
        return False
    start = get_execution_window(today).market_open_utc-timedelta(minutes=cfg.preopen_minutes)
    end = get_session_close_utc(today)+timedelta(minutes=cfg.postclose_minutes)
    return start <= now < end


def compute_polling_mode(now_utc, upcoming_events, cfg=MonitorConfig()):
    now = utcstamp(now_utc)
    if cfg.trading_day_only and not in_monitor_window(now,cfg):
        return 'SLEEP', cfg.idle_seconds, None
    during = [e for e in upcoming_events if e.at-timedelta(minutes=2)<=now<=e.at+timedelta(minutes=10)]
    if during:
        return 'BURST', cfg.burst_seconds, min(during,key=lambda e: abs(e.at-now))
    if cfg.trading_day_only:
        return 'ACTIVE', cfg.active_seconds, None
    today = now.astimezone(TZ_ET).date()
    if is_nyse_trading_day(today):
        opening = get_execution_window(today).market_open_utc
        closing = get_session_close_utc(today)
        if opening-timedelta(hours=2)<=now<=closing+timedelta(hours=4):
            return 'ACTIVE', cfg.active_seconds, None
    return 'IDLE', cfg.idle_seconds, None


def load_schedule(path):
    if not path:
        return ()
    with os.fdopen(os.open(path,os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError('发布日历必须为普通文件')
        content = f.read(262145)
        if len(content)>262144:
            raise ValueError('发布日历过大')
        data = json.loads(content)
    if not isinstance(data,list) or len(data)>2000:
        raise ValueError('发布日历格式错误')
    result = []
    for row in data:
        if (not isinstance(row,dict) or not isinstance(row.get('title'),str) or not row['title'].strip()
                or not isinstance(row.get('at'),str)):
            raise ValueError('发布日历条目格式错误')
        title = row['title'].strip()[:160]
        source = release_source(title) or 'corporate'
        url = row.get('source_url')
        public = url if isinstance(url,str) and url in _SCHEDULE_SOURCES.get(source,()) else ''
        result.append(ScheduledRelease(utcstamp(row['at']),title,source,public))
    return tuple(result)


def schedule_preview(path,now):
    """Only dated, sourced calendar entries. They never constitute evidence of a release."""
    now = utcstamp(now)
    until = now+timedelta(days=30)
    items = sorted(load_schedule(path),key=lambda e:e.at)
    return [dict(title=e.title,event_time=e.at.isoformat(),kind='macro',source_org=e.source.upper(),
                 source_url=e.source_url,within_week=e.at<=now+timedelta(days=7))
            for e in items if e.source_url and now<e.at<=until][:100]


def parse_bls_calendar(text):
    out = []
    for part in text.replace('\r\n ', '').split('BEGIN:VEVENT')[1:]:
        event = part.partition('END:VEVENT')[0].splitlines()
        label = next((v.partition(':')[2] for v in event if v.startswith('SUMMARY:')), '')
        field = next((v for v in event if v.startswith('DTSTART')), '')
        if release_source(label) != 'bls':
            continue
        tag, _, value = field.partition(':')
        try:
            if value.endswith('Z'):
                at = utcstamp(datetime.strptime(value, '%Y%m%dT%H%M%S%z'))
            elif tag.endswith('TZID=America/New_York'):
                at = utcstamp(datetime.strptime(value, '%Y%m%dT%H%M%S').replace(tzinfo=TZ_ET))
            else:
                continue
        except ValueError:
            continue
        out.append(ScheduledRelease(at, label[:160], 'bls'))
    return tuple(out)


def parse_provider_calendar(rows, *, documented_timezone=None):
    """FMP/Finnhub or authorized calendar JSON; do not infer timezone or BMO hour."""
    result = []
    for row in rows[:2000]:
        title = str(row.get('event') or row.get('title') or '')
        source = release_source(title)
        date = str(row.get('time') or row.get('date') or '')
        if not source or len(date)<16 or row.get('country', 'US') not in ('US','United States'):
            continue
        try:
            at = datetime.fromisoformat(date)
            if at.tzinfo is None and documented_timezone is not None:
                at = at.replace(tzinfo=documented_timezone)
            result.append(ScheduledRelease(utcstamp(at),title[:160],source))
        except ValueError:
            continue
    return tuple(result)


def refresh_release_calendar(secrets, now, *, blocked=()):
    """Best-effort documented calendars. Each entitlement fails independently."""
    from datetime import timezone
    from .sources import SourceError, get_body
    events, errors = [], []
    if 'BLS' not in blocked:
        try:
            _,_,body = get_body('https://www.bls.gov/schedule/news_release/bls.ics')
            events.extend(parse_bls_calendar(body.decode()))
        except Exception as exc:
            errors.append('BLS_ACCESS_BLOCKED' if isinstance(exc,SourceError) and exc.code.startswith('ACCESS_BLOCKED')
                          else 'BLS_CALENDAR_UNAVAILABLE')
    for label, url, key, header, tz in (
        ('finnhub','https://finnhub.io/api/v1/calendar/economic',secrets.finnhub_api_key,'X-Finnhub-Token',timezone.utc),
        ('fmp','https://financialmodelingprep.com/stable/economic-calendar',secrets.fmp_api_key,'apikey',timezone.utc),
    ):
        if not key or label.upper() in blocked:
            continue
        try:
            params={'from':now.date().isoformat(),'to':(now+timedelta(days=14)).date().isoformat()}
            headers={header:key} if label=='finnhub' else {}
            if label=='fmp':
                params[header]=key
            _,_,body=get_body(url,headers=headers,params=params)
            rows=json.loads(body)
            if label=='finnhub':
                rows=rows['economicCalendar']
            events.extend(parse_provider_calendar(rows,documented_timezone=tz))
        except Exception as exc:
            suffix = 'ACCESS_BLOCKED' if isinstance(exc,SourceError) and exc.code.startswith('ACCESS_BLOCKED') else 'CALENDAR_UNAVAILABLE'
            errors.append(f'{label.upper()}_{suffix}')
    return events,errors
