"""Read-only stock technicals on completed New York wall-time bars."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
import math
import re
from time import monotonic

import pandas as pd

from ..calendar_utils import NYSE, TZ_ET
from .config import RadarConfig, normalize_radar_symbols

UTC = timezone.utc
DAY = timedelta(days=1)
FOUR_HOURS = timedelta(hours=4)
TRANSITIONS = ('added_bull', 'added_bear', 'exited_bull', 'exited_bear')
_SESSIONS = (
    ('PREMARKET_EARLY', '盘前早段', 'premarket_early_interval_minutes'),
    ('PREMARKET_PEAK', '盘前重点时段', 'premarket_peak_interval_minutes'),
    ('RTH', '常规交易', 'intraday_interval_minutes'),
    ('AFTER_HOURS', '盘后', 'afterhours_interval_minutes'),
    ('OVERNIGHT_OR_HOLIDAY', '夜间或休市', 'overnight_interval_minutes'),
)
_YF_ACCESS_DENIED = ContextVar('radar_yf_access_denied', default=None)
_ACCESS_STATUS = frozenset((401, 403, 407, 423, 429, 451, 511))
_CHALLENGE_TEXT = re.compile(
    r'captcha|turnstile|verify (?:that )?you are (?:a )?human|challenge-platform|proof.of.work|'
    r'cf-chl-|human verification|bot (?:check|detected)|checking your browser|'
    r'enable javascript and cookies to continue', re.I,
)
_RATE_TEXT = re.compile(r'too many requests|rate[ _-]?limit', re.I)
_ACCESS_TEXT = re.compile(
    r'access denied|forbidden|unauthorized|permission denied|'
    r'proxy(?:error| (?:authentication|blocked))|invalid[ _-]?(?:token|credential)|'
    r'token[ _-]?(?:expired|invalid)|authentication (?:failed|required)|login required', re.I,
)
_STATUS_TEXT = re.compile(r'\b(?:http(?: error| status)?|status(?: code)?)[: =]+(\d{3})\b', re.I)


def _et(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), TZ_ET)


def _now_et(now):
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError('scanner requires a timezone-aware datetime')
    return now.astimezone(TZ_ET)


@lru_cache(maxsize=12)
def _market_days(year):
    schedule = NYSE.schedule(f'{year-1}-06-01', f'{year+1}-02-01', start='pre', end='post')
    return {day.date(): tuple(row[k].to_pydatetime().astimezone(TZ_ET)
                              for k in ('market_open', 'market_close', 'post'))
            for day, row in schedule.iterrows()}


def market_session_bounds(now_utc):
    """Return the session code and inclusive/exclusive ET phase boundaries."""
    now = _now_et(now_utc)
    day = now.date()
    days = _market_days(day.year)
    hours = days.get(day)
    if hours:
        regular_open, regular_close, _ = hours
        edges = (_et(day, 4), _et(day, 7, 30), regular_open, regular_close, _et(day, 20))
        for idx, (start, end) in enumerate(zip(edges, edges[1:])):
            if start <= now < end:
                return _SESSIONS[idx][0], start, end
    past = next(d for d in reversed(days) if _et(d, 20) <= now)
    future = next(d for d in days if now < _et(d, 4))
    return _SESSIONS[-1][0], _et(past, 20), _et(future, 4)


def classify_market_session(now_utc, radar_cfg=None):
    """Return ``(code, label, cadence_minutes, next_checkpoint_et)``."""
    now = _now_et(now_utc)
    code, opened, closes = market_session_bounds(now)
    _, label, field = next(item for item in _SESSIONS if item[0] == code)
    cadence = getattr(radar_cfg or RadarConfig(), field)
    interval = timedelta(minutes=cadence)
    # Cadence uses elapsed time so the fall DST fold cannot duplicate a checkpoint.
    start_utc = opened.astimezone(UTC)
    elapsed = now.astimezone(UTC) - start_utc
    next_tick = start_utc + (elapsed // interval + 1) * interval
    return code, label, cadence, min(next_tick, closes.astimezone(UTC)).astimezone(TZ_ET)


@dataclass(frozen=True)
class _Bar:
    start: datetime
    end: datetime
    opened: float
    high: float
    low: float
    close: float


class _Blocked(RuntimeError):
    """Stop the scan on provider denial; retain only safe control metadata."""

    def __init__(self, reason, status=None, retry_after=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.retry_after = retry_after

    def outcome(self, source, received_at):
        retry = self.retry_after if self.reason == 'RATE_LIMITED' else None
        if isinstance(retry, int):
            try:
                retry = received_at + timedelta(seconds=retry)
            except OverflowError:
                retry = datetime.max.replace(tzinfo=UTC)
        return dict(source=source, reason=self.reason, status_code=self.status,
                    retry_after_at=retry.isoformat() if retry is not None else None)


class _Unavailable(RuntimeError):
    pass


def _header(response, name):
    headers = getattr(response, 'headers', None)
    if isinstance(headers, Mapping):
        return next((v for k, v in headers.items() if isinstance(k, str) and k.casefold() == name), None)
    return None


def _retry_after(response):
    value = _header(response, 'retry-after')
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r'[0-9]+', value):
        digits = value.lstrip('0')
        # Preserve arbitrarily long server lockouts without integer overflow.
        return int(digits or '0') if len(digits) <= 18 else datetime.max.replace(tzinfo=UTC)
    try:
        stamp = parsedate_to_datetime(value) if len(value) <= 100 else None
        return stamp.astimezone(UTC) if stamp is not None and stamp.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _access_error(status=None, text='', *, response=None):
    text = text[:32_768] if isinstance(text, str) else ''
    status = status if type(status) is int and 100 <= status <= 599 else None
    if status is None and (match := _STATUS_TEXT.search(text)):
        status = int(match.group(1))
    cf = _header(response, 'cf-mitigated')
    if (isinstance(cf, str) and cf.strip().casefold() == 'challenge') or _CHALLENGE_TEXT.search(text):
        return _Blocked('CHALLENGE', status)
    if status == 429:
        return _Blocked('RATE_LIMITED', status, _retry_after(response))
    if status in _ACCESS_STATUS or (status is not None and 300 <= status < 400) or _ACCESS_TEXT.search(text):
        return _Blocked('ACCESS_BLOCKED', status)
    if _RATE_TEXT.search(text):
        return _Blocked('RATE_LIMITED', status, _retry_after(response))
    return None


def _response_block(response):
    return _access_error(getattr(response, 'status_code', None), getattr(response, 'text', ''), response=response)


def _exception_block(exc):
    if isinstance(exc, _Blocked):
        return exc
    seen = set()
    strongest = None
    priority = {'RATE_LIMITED': 0, 'ACCESS_BLOCKED': 1, 'CHALLENGE': 2}
    while exc is not None and id(exc) not in seen and len(seen) < 8:
        seen.add(id(exc))
        response = getattr(exc, 'response', None)
        blocked = exc if isinstance(exc, _Blocked) else _response_block(response)
        if blocked is None:
            blocked = _access_error(getattr(exc, 'status_code', None), f'{type(exc).__name__}: {exc}')
        if blocked is not None:
            score = lambda b: (priority[b.reason], b.retry_after is not None, b.status is not None)
            if strongest is None or score(blocked) > score(strongest):
                strongest = blocked
        exc = exc.__cause__ or exc.__context__
    return strongest


def _error_parts(value, depth=0):
    # Limit inspection to error values; valid symbol prices and full candle
    # arrays must not be searched for strings resembling response statuses.
    if isinstance(value, str):
        return value[:1_024]
    if depth >= 3:
        return ''
    if isinstance(value, Mapping):
        parts = []
        for k, v in list(value.items())[:12]:
            key = str(k)[:100]
            if key.casefold() in ('httpstatus', 'status', 'statuscode', 'status_code', 'code') and type(v) is int:
                parts.append(f'HTTP {v}')
            else:
                parts.append(f'{key}: {_error_parts(v, depth + 1)}')
        return ' '.join(parts)
    if isinstance(value, list):
        return ' '.join(_error_parts(v, depth + 1) for v in value[:12])
    return ''


def _payload(response):
    if isinstance(response, Mapping):  # Allows a pre-decoded injected client.
        decoded = response
    else:
        if (blocked := _response_block(response)) is not None:
            raise blocked
        if getattr(response, 'status_code', None) != 200:
            raise _Unavailable()
        decoded = response.json()
    if not isinstance(decoded, Mapping):
        raise _Unavailable()
    details = ' '.join(_error_parts({key: decoded[key]}) for key in ('error', 'errors', 'message', 'status')
                       if key in decoded)
    if (blocked := _access_error(text=details, response=response)) is not None:
        raise blocked
    return decoded


@lru_cache(maxsize=1)
def _yf_session():
    # The library's normal endpoint is used with a supported custom session so
    # an access denial is raised *before* yfinance can retry by rotating cookies.
    from curl_cffi.requests import Session

    class StopOnDenied(Session):
        def request(self, method, url, *args, **options):
            if (blocked := _YF_ACCESS_DENIED.get()) is not None:
                raise blocked
            options['allow_redirects'] = False
            options['timeout'] = min(options.get('timeout') or 4, 4)
            try:
                response = super().request(method, url, *args, **options)
                if (blocked := _response_block(response)) is not None:
                    raise blocked
                return response
            except Exception as exc:
                if (blocked := _exception_block(exc)) is not None:
                    _YF_ACCESS_DENIED.set(blocked)
                    raise blocked from None
                raise

    # Keep the guard open: yfinance shares its HTTP session at module level.
    return StopOnDenied()


def _default_yf_fetcher(symbol, **kwargs):
    import yfinance as yf

    marker = _YF_ACCESS_DENIED.set(None)
    try:
        return yf.Ticker(symbol.replace('.', '-'), session=_yf_session()).history(
            **kwargs, auto_adjust=False, actions=False, timeout=4, raise_errors=True,
        )
    finally:
        # The SDK may translate an HTTP error during lookup into missing data.
        denied = _YF_ACCESS_DENIED.get()
        _YF_ACCESS_DENIED.reset(marker)
        if denied is not None:
            raise denied from None


def _number(value, *, positive=False):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and (not positive or result > 0) else None


def _ms_time(value):
    millis = _number(value, positive=True)
    if millis is None:
        return None
    try:
        return datetime.fromtimestamp(millis / 1000, UTC).astimezone(TZ_ET)
    except (OSError, OverflowError, ValueError):
        return None


def _bar(start, end, prices):
    vals = [_number(value, positive=True) for value in prices]
    if any(v is None for v in vals):
        return None
    opened, high, low, close = vals
    if low <= min(opened, close) <= max(opened, close) <= high:
        return _Bar(start, end, opened, high, low, close)
    return None


def _trade_window(stamp, days):
    day = stamp.date()
    hours = days.get(day)
    return (_et(day, 4), hours[2]) if hours else None


def _intraday_bar(stamp, prices, step, days, *, yahoo=False):
    window = _trade_window(stamp, days)
    if not window or not window[0] <= stamp < window[1]:
        return None
    end = min(stamp + step, window[1])
    if yahoo:
        # Yahoo 60m bars are separately anchored at the RTH/post-market
        # boundaries, so 09:00/15:30 candles can be shorter than 60 minutes.
        for edge in days[stamp.date()][:2]:
            if stamp < edge < end:
                end = edge
    return _bar(stamp, end, prices)


def _schwab_bars(raw, step, days, *, daily=False):
    result = []
    candles = raw.get('candles', [])
    if isinstance(candles, list):
        for row in candles:
            stamp = _ms_time(row.get('datetime')) if isinstance(row, Mapping) else None
            if stamp is not None:
                prices = (row.get(k) for k in ('open', 'high', 'low', 'close'))
                if daily:
                    # Schwab's daily-history candle timestamp labels the UTC
                    # calendar date; apply actual NYSE execution hours to it.
                    hours = days.get(stamp.astimezone(UTC).date())
                    candle = _bar(*hours[:2], prices) if hours else None
                else:
                    candle = _intraday_bar(stamp, prices, step, days)
                if candle:
                    result.append(candle)
    return result


def _yahoo_bars(frame, daily, days):
    if not isinstance(frame, pd.DataFrame) or not isinstance(frame.index, pd.DatetimeIndex):
        return []
    names = ['Open', 'High', 'Low', 'Close']
    if not all(k in frame for k in names):
        return []
    result = []
    for idx, *prices in frame[names].itertuples(name=None):
        if pd.isna(idx):
            continue
        if daily:
            day = idx.tz_convert(TZ_ET).date() if idx.tzinfo else idx.date()
            hours = days.get(day)
            candle = _bar(*hours[:2], prices) if hours else None
        elif idx.tzinfo is not None:
            candle = _intraday_bar(idx.tz_convert(TZ_ET).to_pydatetime(), prices, timedelta(hours=1), days, yahoo=True)
        else:
            candle = None  # Cannot safely infer a timezone for point-in-time bars.
        if candle:
            result.append(candle)
    return result


def _unique_completed(bars, now):
    by_start = {}
    conflicts = set()
    for row in bars:
        if row.end <= now:
            if row.start in by_start and by_start[row.start] != row:
                conflicts.add(row.start)
            by_start[row.start] = row
    return [by_start[t] for t in sorted(by_start.keys() - conflicts)]


def _bucket(stamp):
    return _et(stamp.date(), stamp.hour // 4 * 4)


def _four_hour_bars(bars, now, days, *, yahoo=False):
    groups = defaultdict(list)
    for row in bars:
        start = _bucket(row.start)
        _, market_close, _ = days[row.start.date()]
        end = start + FOUR_HOURS
        # A shortened RTH ends its final regular bucket at the actual close;
        # early post-market prints belong to a separate, optional fragment.
        if start < market_close < end:
            if row.start >= market_close:
                start = market_close
            else:
                end = market_close
        if row.end <= end <= now:
            groups[start, end].append(row)
    result = []
    for (start, end), rows in sorted(groups.items()):
        market_open, market_close, _ = days[start.date()]
        required_start, required_end = max(start, market_open), min(end, market_close)
        if required_start < required_end:
            if yahoo and market_open.minute:
                # A 60-minute candle anchored to the half-hour and straddling
                # a wall boundary cannot be split or assigned to either side.
                # Require complete coverage of the observable regular periods.
                if market_open < required_start < market_close:
                    required_start += timedelta(minutes=market_open.minute)
                if market_open < required_end < market_close:
                    required_end -= timedelta(minutes=60 - market_open.minute)
            covered_until = required_start
            for row in rows:
                if row.end <= required_start:
                    continue
                if row.start > covered_until:
                    break
                covered_until = max(covered_until, row.end)
            if covered_until < required_end:
                continue
        # Pre-/post-market has no mandatory print interval; where the wall
        # bucket has finished, only observed prices contribute to its OHLC.
        result.append(_Bar(start, end, rows[0].opened, max(r.high for r in rows),
                           min(r.low for r in rows), rows[-1].close))
    return result


def _expected_close(now, days, daily):
    dates = list(days)
    index = bisect_left(dates, now.date())
    for day in reversed(dates[:index + (now.date() in days)]):
        close = days[day][1]
        if close <= now:
            return close
        noon = _et(day, 12)
        if not daily and days[day][0] < noon <= now:
            return noon
    raise ValueError('no previous market session in calendar')


def _spans(n):
    if n >= 105:
        return 20, 50, 100
    if n >= 52:
        return 10, 20, 50
    if n >= 36:
        return 8, 20, 34
    return None


def _wilder(series, period=14):
    avg = sum(series[:period]) / period
    for value in series[period:]:
        avg = (avg * (period - 1) + value) / period
    return avg


def _indicators(bars, spans):
    close = pd.Series([bar.close for bar in bars], dtype=float)
    fast, mid, slow = (float(close.ewm(span=n, adjust=False).mean().iloc[-1]) for n in spans)
    moves = [b.close - a.close for a, b in zip(bars, bars[1:])]
    gains = _wilder([max(v, 0) for v in moves])
    losses = _wilder([max(-v, 0) for v in moves])
    rsi = 100 - 100 / (1 + gains / losses) if losses else (100.0 if gains else 50.0)
    atr = _wilder([max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close))
                   for a, b in zip(bars, bars[1:])])
    return fast, mid, slow, atr, rsi


def _setup(price, fast, mid, atr, rsi, trend):
    direction = {'BULL_ALIGNED': 1, 'BEAR_ALIGNED': -1}.get(trend)
    if direction is None:
        return 'NO_SETUP', '无明确形态'
    distance = (price - fast) * direction
    if distance > 1.75 * atr or (distance > 0.75 * atr and (rsi >= 75 if direction > 0 else rsi <= 25)):
        return 'OVEREXTENDED', '偏离均线过远'
    if abs(distance) <= 0.75 * atr and (price - mid) * direction >= 0:
        return ('PULLBACK_WATCH', '观察回踩') if direction > 0 else ('REBOUND_WATCH', '观察反抽')
    if distance >= 0:
        return 'TREND_HOLD', '趋势延续观察'
    return 'NO_SETUP', '无明确形态'


def _quote(entry, now, session):
    if not isinstance(entry, Mapping) or entry.get('realtime') is False:
        return None, None
    regular = entry.get('quote')
    if not isinstance(regular, Mapping):
        return None, None
    extended = entry.get('extended')
    candidates = []
    for is_regular, q in ((True, regular), (False, extended)):
        if isinstance(q, Mapping):
            px = _number(q.get('lastPrice'), positive=True)
            at = _ms_time(q.get('tradeTime') or q.get('quoteTime'))
            if px is not None and at is not None and at <= now:
                candidates.append((at, is_regular, px))
    if not candidates:
        return None, None
    at, is_regular, px = max(candidates)
    if session != 'OVERNIGHT_OR_HOLIDAY' and now - at > timedelta(minutes=15):
        return None, None
    base = _number(regular.get('closePrice'), positive=True)
    pct = 100 * (px / base - 1) if base else None
    if (reported := _number(regular.get('netPercentChange'))) is not None and is_regular:
        pct = reported
    return px, _number(pct)


def _bar_day_pct(source_bars, price, anchor_day, days):
    if anchor_day not in days:
        return None
    # Compare against actual prior regular close, not a stale session or an
    # after-hours print. Daily and intraday bars share the same anchor.
    previous_session = next((d for d in reversed(days) if d < anchor_day), None)
    close_at = days[previous_session][1] if previous_session else None
    prev = next((b.close for b in reversed(source_bars) if b.end == close_at), None)
    return _number(100 * (price / prev - 1)) if prev else None


def _empty_row(symbol, quote):
    return dict(symbol=symbol, data_source=None, bar_timeframe=None, bar_close_at=None,
                last_price=quote[0], day_change_pct=quote[1], ema_fast=None, ema_mid=None,
                ema_slow=None, atr14=None, atr14_pct=None, rsi14=None, trend='UNAVAILABLE',
                setup='UNAVAILABLE', setup_label='数据不可用', stale=True, error='NO_DATA')


def _analyze(symbol, source, raw, now, days, quote, *, daily=False):
    source_bars = _unique_completed(raw, now)
    if not source_bars:
        return _empty_row(symbol, quote)
    completed = source_bars if daily else _four_hour_bars(source_bars, now, days, yahoo=source == 'yfinance')
    price, day_pct = quote
    anchor_day = (now.date() if price is not None and now.date() in days and now.hour >= 4
                  else source_bars[-1].start.date())
    if price is None:
        price = source_bars[-1].close
    if day_pct is None:
        day_pct = _bar_day_pct(source_bars, price, anchor_day, days)
    row = _empty_row(symbol, (price, day_pct))
    row.update(data_source=source, bar_timeframe='1D' if daily else '4H')
    if not completed:
        row.update(error='INCOMPLETE_BARS')
        return row
    close_at = completed[-1].end
    # Optional extended candles can never hide a missing mandatory regular
    # bucket. E.g. a sparse 16–20 bucket cannot make a missing 12–16 fresh.
    required_close = _expected_close(now, days, daily)
    stale = not any(bar.end == required_close for bar in completed)
    row.update(bar_close_at=close_at.isoformat(), stale=stale)
    spans = _spans(len(completed))
    if spans is None:
        row['error'] = 'STALE_BARS' if stale else 'INSUFFICIENT_BARS'
        return row
    fast, mid, slow, atr, rsi = _indicators(completed, spans)
    if not all(math.isfinite(x) for x in (fast, mid, slow, atr, rsi)):
        row.update(error='INVALID_BARS')
        return row
    row.update(ema_fast=fast, ema_mid=mid, ema_slow=slow, atr14=atr, rsi14=rsi,
               atr14_pct=_number(100 * atr / price), error='STALE_BARS' if stale else None)
    if not stale:
        trend = 'BULL_ALIGNED' if fast > mid > slow else 'BEAR_ALIGNED' if fast < mid < slow else 'NEUTRAL'
        setup, label = _setup(price, fast, mid, atr, rsi, trend)
        row.update(trend=trend, setup=setup, setup_label=label)
    return row


def _snapshot_rows(snapshot):
    rows = snapshot.get('symbols', ()) if isinstance(snapshot, Mapping) else ()
    if isinstance(rows, Mapping):
        return {k: v for k, v in rows.items() if isinstance(v, Mapping)}
    if isinstance(rows, (list, tuple)):
        return {v['symbol']: v for v in rows if isinstance(v, Mapping) and isinstance(v.get('symbol'), str)}
    return {}


def diff_trend_changes(prev_snapshot, current_snapshot):
    """Compare confirmed 4H observations; stale/empty rows never emit exits."""
    changes = {key: [] for key in TRANSITIONS}
    if any(isinstance(scan, Mapping) and scan.get('access_block') for scan in (prev_snapshot, current_snapshot)):
        return changes
    previous = _snapshot_rows(prev_snapshot)
    for symbol, current in _snapshot_rows(current_snapshot).items():
        prior = previous.get(symbol)
        if not prior or prior.get('stale') or current.get('stale'):
            continue
        # Daily is a degraded display fallback, not comparable with a 4H signal.
        if any(row.get('bar_timeframe', '4H') != '4H' for row in (prior, current)):
            continue
        before, after = prior.get('trend'), current.get('trend')
        if ('UNAVAILABLE' in (before, after) or before is None or after is None or before == after):
            continue
        if before == 'BULL_ALIGNED':
            changes['exited_bull'].append(symbol)
        elif before == 'BEAR_ALIGNED':
            changes['exited_bear'].append(symbol)
        if after == 'BULL_ALIGNED':
            changes['added_bull'].append(symbol)
        elif after == 'BEAR_ALIGNED':
            changes['added_bear'].append(symbol)
    return changes


def _best_row(rows):
    def rank(row):
        # Prefer usable fresh 4H, then usable fresh daily, then whichever
        # source provides the strongest partial/stale observation.
        return (row['trend'] != 'UNAVAILABLE', not row['stale'], row['ema_fast'] is not None,
                row['bar_timeframe'] == '4H', row['bar_close_at'] or '')
    return max(rows, key=rank)


def scan_watchlist_technicals(symbols, now, *, schwab_client=None, prev_snapshot=None,
                              allow_yfinance_fallback=True, yf_fetcher=None):
    """Scan a watchlist; ``yf_fetcher`` accepts (symbol, **Ticker.history options).

    A top-level ``access_block`` means the attempt halted and must not be treated
    as a complete scan, even when some rows retain data from earlier requests.
    ``optional_access_block`` isolates an opt-in Yahoo denial from independent
    Schwab observations; callers must stop scheduling that source as indicated.
    """
    symbols = normalize_radar_symbols(symbols)
    now = _now_et(now)
    now_utc = now.astimezone(UTC)
    days = _market_days(now.year)
    session, _, _, checkpoint = classify_market_session(now)
    start_tick = monotonic()
    quotes = {}
    access_block = None

    def outcome(exc, source):
        blocked = _exception_block(exc)
        if blocked is not None:
            received_at = now_utc + timedelta(seconds=monotonic() - start_tick)
            return blocked.outcome(source, received_at)
        return None

    if schwab_client is not None:
        try:
            quotes = _payload(schwab_client.get_quotes(list(symbols)))
        except Exception as exc:
            access_block = outcome(exc, 'schwab')
    candidates_by_symbol = {}
    for symbol in symbols:
        quote = _quote(quotes.get(symbol), now, session)
        candidates = candidates_by_symbol[symbol] = [_empty_row(symbol, quote)]
        if schwab_client is None or access_block is not None:
            continue
        for method, mins, n_days in (('every_thirty_minutes', 30, 30), ('every_five_minutes', 5, 12),
                                     ('every_day', None, 180)):
            try:
                daily = mins is None
                load = getattr(schwab_client, f'get_price_history_{method}')
                payload = _payload(load(symbol, start_datetime=now_utc - n_days * DAY,
                                        end_datetime=now_utc, need_extended_hours_data=not daily))
                raw = _schwab_bars(payload, None if daily else timedelta(minutes=mins), days, daily=daily)
                row = _analyze(symbol, 'schwab', raw, now, days, quote, daily=daily)
                candidates.append(row)
                if row['trend'] != 'UNAVAILABLE':
                    break
            except Exception as exc:
                if (access_block := outcome(exc, 'schwab')) is not None:
                    break

    # Finish primary Schwab work before making any optional data request.
    # A Yahoo throttle must neither pause authorized Schwab work nor cause
    # calls to Schwab in response to a blocked Yahoo request.
    fetch = yf_fetcher or _default_yf_fetcher
    optional_access_block = None
    for symbol, candidates in candidates_by_symbol.items():
        if not allow_yfinance_fallback or access_block is not None or optional_access_block is not None:
            break
        if any(row['trend'] != 'UNAVAILABLE' for row in candidates):
            continue
        quote = candidates[0]['last_price'], candidates[0]['day_change_pct']
        for interval, n_days, prepost in (('60m', 60, True), ('1d', 90, False)):
            try:
                daily = interval == '1d'
                # Offset the 60-day limit by one minute for network latency.
                start = now_utc - n_days * DAY + timedelta(minutes=1)
                frame = fetch(symbol, interval=interval, start=start, end=now_utc, prepost=prepost)
                row = _analyze(symbol, 'yfinance', _yahoo_bars(frame, daily, days), now, days, quote, daily=daily)
                candidates.append(row)
                if row['trend'] != 'UNAVAILABLE':
                    break
            except Exception as exc:
                if (blocked := outcome(exc, 'yfinance')) is not None:
                    if schwab_client is None:
                        access_block = blocked
                    else:
                        optional_access_block = blocked
                    break

    rows = []
    for candidates in candidates_by_symbol.values():
        row = _best_row(candidates)
        # Preserve valid independent observations, but do not let optional
        # Yahoo-derived signals rest on a scan that Yahoo blocked partway.
        if access_block is not None and row['trend'] == 'UNAVAILABLE':
            row.update(error='ACCESS_BLOCKED', stale=True, trend='UNAVAILABLE',
                       setup='UNAVAILABLE', setup_label='数据不可用')
        elif optional_access_block is not None and (row['trend'] == 'UNAVAILABLE' or row['data_source'] == 'yfinance'):
            row.update(error='OPTIONAL_SOURCE_BLOCKED', stale=True, trend='UNAVAILABLE',
                       setup='UNAVAILABLE', setup_label='数据不可用')
        rows.append(row)
    snapshot = dict(scanned_at=now_utc.isoformat(), session=session, next_checkpoint_et=checkpoint.isoformat(),
                    symbols=rows, access_block=access_block, optional_access_block=optional_access_block)
    snapshot['trend_changes'] = diff_trend_changes(prev_snapshot, snapshot)
    return snapshot
