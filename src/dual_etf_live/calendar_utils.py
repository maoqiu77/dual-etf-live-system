"""NYSE session labels are dates, not UTC midnights converted to ET."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd
import pandas_market_calendars as mcal

TZ_UTC = ZoneInfo('UTC')
TZ_ET = ZoneInfo('America/New_York')
TZ_BJT = ZoneInfo('Asia/Shanghai')
NYSE = mcal.get_calendar('NYSE')
DAY = timedelta(days=1)


@dataclass(frozen=True)
class ExecutionWindow:
    execution_date: date
    market_open_utc: datetime
    market_open_et: datetime
    market_open_bjt: datetime
    is_dst: bool
    tz_label_cn: str
    open_bjt_str: str
    recommended_window_bjt_str: str
    weekday_cn: str


@dataclass(frozen=True)
class ScheduleDecision:
    should_run: bool
    reason: str
    expected_signal_date: date
    execution_window: ExecutionWindow
    is_market_holiday_or_weekend: bool


@lru_cache(maxsize=32)
def _schedule(year: int) -> pd.DataFrame:
    return NYSE.schedule(f'{year-1}-12-01', f'{year+1}-03-01')


def is_nyse_trading_day(d: date) -> bool:
    return pd.Timestamp(d) in _schedule(d.year).index


def last_closed_nyse_session(now_utc: datetime | None = None, settle_buffer_minutes: int = 15) -> date:
    now = now_utc or datetime.now(TZ_UTC)
    cal = _schedule(now.year)
    return cal.index[cal.market_close <= now - timedelta(minutes=settle_buffer_minutes)][-1].date()


def nth_nyse_trading_day_after(d: date, n: int) -> date:
    if n < 1:
        raise ValueError('n 须为正数')
    idx = _schedule(d.year).index
    future = idx[idx > pd.Timestamp(d)]
    if len(future) < n:
        future = NYSE.valid_days(d + DAY, d + (3*n+30)*DAY)
    return future[n-1].date()


def next_nyse_session_after(d: date) -> date:
    return nth_nyse_trading_day_after(d, 1)


def prev_nyse_session_before(d: date) -> date:
    idx = _schedule(d.year).index
    past = idx[idx < pd.Timestamp(d)]
    if len(past) == 0:
        past = NYSE.valid_days(d - 30 * DAY, d - DAY)
    return past[-1].date()


def get_session_close_utc(session_date: date) -> datetime:
    if not is_nyse_trading_day(session_date):
        raise ValueError('该日 NYSE 休市')
    return _schedule(session_date.year).at[pd.Timestamp(session_date), 'market_close'].to_pydatetime()


def get_execution_window(execution_date: date) -> ExecutionWindow:
    if not is_nyse_trading_day(execution_date):
        raise ValueError('该日 NYSE 休市')
    utc = _schedule(execution_date.year).at[pd.Timestamp(execution_date), 'market_open'].to_pydatetime()
    et, bj = utc.astimezone(TZ_ET), utc.astimezone(TZ_BJT)
    dst = bool(et.dst())
    times = '–'.join((bj + timedelta(minutes=i)).strftime('%H:%M') for i in (1,3))
    return ExecutionWindow(execution_date, utc, et, bj, dst, '美东夏令时 EDT' if dst else '美东冬令时 EST',
                           bj.strftime('%H:%M'), times, '周' + '一二三四五六日'[execution_date.weekday()])


def format_execution_hint_cn(window: ExecutionWindow, now_bjt: datetime | None = None) -> str:
    label = '今晚美股常规开盘：' if now_bjt and window.execution_date == now_bjt.date() else (
        f'下个美股常规开盘：{window.execution_date}（{window.weekday_cn}）')
    return (f'{label}{window.open_bjt_str} BJT（{window.tz_label_cn}），'
            f'建议 {window.recommended_window_bjt_str} BJT 下保护性限价单')


def evaluate_schedule(mode: str, now_utc: datetime | None = None, as_of: date | None = None) -> ScheduleDecision:
    now = now_utc or datetime.now(TZ_UTC)
    latest = last_closed_nyse_session(now)
    if as_of and (as_of > latest or not is_nyse_trading_day(as_of)):
        raise ValueError('历史回放日期必须是已收盘的 NYSE 交易日')
    signal = as_of or latest
    window = get_execution_window(next_nyse_session_after(signal))
    if as_of:
        return ScheduleDecision(True, '历史回放', signal, window, False)
    if mode == 'morning_digest':
        today_bjt = now.astimezone(TZ_BJT).date()
        yesterday_bjt = today_bjt - DAY
        if is_nyse_trading_day(yesterday_bjt):
            target = yesterday_bjt
            ready = target == latest
            holiday_reason = ''
        else:
            # Revisit the last confirmed close on the first NYSE session after any weekend or holiday.
            target = today_bjt
            ready = target == window.execution_date
            holiday_reason = f'昨日（{yesterday_bjt}）与今日（{today_bjt}）NYSE 均休市，静默退出'
    elif mode == 'pre_open_alert':
        target = now.astimezone(TZ_ET).date()
        ready = target == window.execution_date
        holiday_reason = f'今晚（{target}）NYSE 休市，静默退出'
    else:
        raise ValueError('未知模式')
    holiday = not is_nyse_trading_day(target)
    if holiday:
        reason = holiday_reason
    elif now >= window.market_open_utc or not ready:
        reason = '尚未确认收盘或已错过盘前窗口，静默退出'
    else:
        return ScheduleDecision(True, '交易日核验通过', signal, window, False)
    return ScheduleDecision(False, reason, signal, window, holiday)
