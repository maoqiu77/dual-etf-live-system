"""Quantify how much of the reaction already happened; missing is not fresh."""
import math
from .models import PricedInAssessment


def assess_priced_in(*, reference, current, atr14, direction, delay_minutes, rvol=None,
                     vwap=None, benchmark_return=0., threshold=.70):
    def finite(v):
        return type(v) in (float,int) and math.isfinite(v)
    values = (reference,current,atr14,delay_minutes,benchmark_return,threshold)
    if (not all(map(finite,values)) or min(values[:3])<=0 or delay_minutes<0
            or not 0<threshold<=1 or direction not in ('LONG','SHORT')):
        return PricedInAssessment('INSUFFICIENT_DATA')
    side = 1 if direction=='LONG' else -1
    move = (current/reference-1)-benchmark_return
    signed = side*move
    move_atr = signed/(atr14/reference)
    divergence = signed < -max(.006,min(.015,.45*atr14/reference))
    deviation = max(0., side*(current-vwap)/atr14) if finite(vwap) and vwap>0 else 0.
    volume = min(1.,max(0., (rvol-1)/2)) if finite(rvol) else 0.
    score = (.75*min(1.,max(0.,move_atr)/1.25) + .15*min(1.,delay_minutes/45)
             + .10*min(1.,deviation+.5*volume))
    status = 'PRICED_IN' if score>=threshold else 'PARTIALLY_PRICED' if score>=.35 else 'FRESH'
    return PricedInAssessment(status,round(score,6),divergence,100*move,move_atr,delay_minutes)
