"""Shared OHLC assumptions, independent of research or broker state."""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class BarStepResult:
    exited: bool
    stop_pending: bool
    reason: str = ''
    price: float = 0.
    when: datetime | None = None
    exited_at_open: bool = False
    intrabar_ambiguous: bool = False


def step_position_bar(bar,*,side,entry_price,target,stop,stop_limit,stop_order_type,slip,deadline,stop_pending,entry_mode):
    def exit_at(reason,price,*,opening=False,ambiguous=False):
        return BarStepResult(True,False,reason,price,bar.start if opening else bar.end,opening,ambiguous)

    def sale(price):
        return price*(1-side*slip)

    if bar.start>=deadline:
        return exit_at('TIME_EXIT',sale(bar.open),opening=True)
    if entry_mode=='PRIOR_OPEN':
        if stop_pending or side*(bar.open-stop)<=0:
            price = sale(bar.open)
            if stop_order_type=='STOP' or side*(price-stop_limit)>=0:
                return exit_at(stop_order_type,price,opening=True)
            return BarStepResult(False,True)  # Don't assume a same-bar recovery through the limit.
        if side*(bar.open-target)>=0:
            return exit_at('TAKE_PROFIT',target,opening=True)

    bad,good = (bar.low,bar.high) if side==1 else (bar.high,bar.low)
    hit_stop = stop_pending or side*(bad-stop)<=0
    hit_target = not stop_pending and entry_mode!='INTRABAR_LIMIT' and side*(good-target)>=0
    if hit_stop:
        bound = min if side==1 else max
        px = bound(stop,bar.open,entry_price) if entry_mode!='PRIOR_OPEN' else bound(stop,bar.open)
        if stop_order_type=='STOP_LIMIT' and (side*(sale(px)-stop_limit)<0 or side*(bad-stop_limit)<0):
            return BarStepResult(False,True,intrabar_ambiguous=hit_target)
        return exit_at(stop_order_type,sale(px),ambiguous=hit_target)
    if hit_target:
        return exit_at('TAKE_PROFIT',target)
    return BarStepResult(False,stop_pending)
