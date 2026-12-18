"""Read-only, ET session based attribution. No account identifiers in the output."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import fsum
from typing import Any

from .calendar_utils import TZ_ET
from .schwab_readonly import AccountSnapshot, PositionSnapshot, TransactionSnapshot

ATTRIBUTION_RANGES = {'1w': (7, '近 1 周'), '1m': (30, '近 1 月'), '3m': (90, '近 3 月'),
                      '6m': (180, '近半年'), 'inception': (720, '开仓以来')}
PNL_EPS = 0.005


def _tx_et_date(tx: TransactionSnapshot) -> date | None:
    try:
        return date.fromisoformat(tx.trade_date[:10])
    except (TypeError, ValueError):
        pass
    try:
        stamp = datetime.fromisoformat(tx.time)
        return stamp.astimezone(TZ_ET).date() if stamp.tzinfo else stamp.date()
    except (TypeError, ValueError):
        return None


def classify_external_asset(pos) -> tuple[str, str]:
    asset, subtype = pos.asset_type, pos.asset_sub_type
    if asset == 'OPTION':
        return 'OPTION', '期权'
    if asset in ('ETF', 'COLLECTIVE_INVESTMENT') or subtype == 'ETF':
        return 'ETF', '策略外 ETF'
    if asset == 'EQUITY':
        return ('ADR', '中概 / ADR') if subtype == 'ADR' else ('EQUITY', '美股个股')
    if asset == 'MUTUAL_FUND':
        return 'MUTUAL_FUND', '共同基金'
    if asset in ('FIXED_INCOME', 'CASH_EQUIVALENT'):
        return 'FIXED_INCOME', '固收 / 现金等价物'
    return 'OTHER', '其他资产'


def _pct(value, base):
    return 100 * value / base if value is not None and base and base > 1e-9 else None


def _qty(n):
    return 0. if abs(n) < 1e-9 else n


@dataclass
class Flow:
    delta: float = 0.
    transfer: float = 0.
    net: float = 0.
    buys: float = 0.
    sells: float = 0.
    dividend: float = 0.
    fees: float = 0.
    incomplete: bool = False
    delivery: bool = False

    def add(self, tx):
        self.fees += tx.fees
        if tx.tx_type in ('TRADE', 'RECEIVE_AND_DELIVER'):
            self.incomplete |= tx.quantity is None
            self.delta += tx.quantity or 0.
        if tx.tx_type == 'RECEIVE_AND_DELIVER':
            self.delivery = True
            self.transfer += tx.quantity or 0.
        elif tx.tx_type == 'TRADE':
            # netAmount is already net of fees. Do not subtract fees again.
            self.incomplete |= tx.net_amount is None
            self.net += tx.net_amount or 0.
            if tx.action == 'BUY':
                self.buys += abs(tx.net_amount or 0.)
            else:
                self.sells += abs(tx.net_amount or 0.)
        elif tx.action == 'DIVIDEND':
            self.incomplete |= tx.net_amount is None
            self.dividend += tx.net_amount or 0.


def _day_counts(values):
    wins = losses = best = worst = up = down = 0
    for n in values:
        up = up + 1 if n > PNL_EPS else 0
        down = down + 1 if n < -PNL_EPS else 0
        wins += bool(up)
        losses += bool(down)
        best, worst = max(best, up), max(worst, down)
    return dict(win_days=wins, loss_days=losses, flat_days=len(values)-wins-losses,
                active_days=len(values), win_rate_pct=_pct(wins, wins+losses),
                max_win_streak=best, max_loss_streak=worst,
                max_win_day=max((v for v in values if v > PNL_EPS), default=None),
                max_loss_day=min((v for v in values if v < -PNL_EPS), default=None))


def _reconstruct(current, flows, dates):
    shares = {}
    after = current
    for d in reversed(dates):
        before = _qty(after - flows[d].delta) if d in flows else after
        shares[d] = before, after
        after = before
    return shares, after


def _symbol_result(sym, pos, asset, flows, shares, predates, prices, dates, start, inception, gross):
    held = pos is not None
    window = [d for d in dates if d >= start]
    events = {d: f for d, f in flows.items() if d >= start}
    if not held and not events:
        return None
    option = asset == 'OPTION'
    opening = shares[window[0]][0] if window else (pos.net_quantity if held else 0.)
    short = all(max(shares[d]) <= 0 for d in window) and any(min(shares[d]) < 0 for d in window)
    deployed = fsum(f.sells if short else f.buys for f in events.values())
    dividend = fsum(f.dividend for f in events.values())
    delivered = any(f.delivery for f in events.values())
    incomplete = any(f.incomplete for f in events.values())
    mv = pos.market_value if held else 0.
    daily = {}
    pnl, capital = None, 0.
    estimated = False
    if not option and prices and not incomplete:
        prev = None
        empty = Flow()
        for d in dates:
            price = prices.get(d, prev)
            if held and d == dates[-1] and pos.mark_price and pos.mark_price > 0:
                price = pos.mark_price
            before, after = shares[d]
            if d >= start and (before or after or d in events):
                f = events.get(d, empty)
                if (before and prev is None) or ((after or f.transfer) and price is None):
                    incomplete = True
                else:
                    initial = before * (prev or 0.)
                    final = (after - f.transfer) * (price or 0.)
                    daily[d] = (final - initial + f.net + f.dividend, abs(initial) + f.buys)
                    if d == window[0]:
                        capital = abs(initial)
            prev = price
        capital += deployed
        if daily and not incomplete:
            pnl = fsum(n for n, _ in daily.values())
    elif not incomplete and not delivered:
        if not opening and mv is not None:
            pnl = mv + fsum(f.net for f in events.values()) + dividend
            capital = deployed or (pos.cost_basis or 0. if held else 0.)
        elif inception and held and pos.open_pl is not None:
            pnl, capital, estimated = pos.open_pl, pos.cost_basis or 0., True
    counts = _day_counts([n for n, _ in daily.values()])
    key, label = classify_external_asset(pos) if held else (asset, '期权' if option else '已清仓')
    row = dict(symbol=sym, description=pos.description if held else None, category_key=key, category_label=label,
               is_held=held, status_label='已清仓' if not held else '期权' if option else '持仓',
               has_daily_history=bool(daily), predates_lookback=predates, has_transfer_or_split=delivered,
               current_market_value=mv, weight_external_pct=_pct(abs(mv) if mv is not None else None, gross),
               period_pnl=round(pnl, 2) if pnl is not None else None, return_pct=_pct(pnl, capital),
               dividend_usd=round(dividend, 2), fees_usd=round(fsum(f.fees for f in events.values()), 2),
               estimated_from_open_pl=estimated, incomplete=incomplete)
    for k in ('win_days', 'loss_days', 'flat_days', 'win_rate_pct'):
        row[k] = counts[k] if daily else None
    return row, daily, capital


def _aggregate(rows, totals, fallback_capital):
    series, bases, values = [], [], []
    running, factor = 0., 1.
    for d, (n, base) in sorted(totals.items()):
        running += n
        values.append(n)
        if base > 1e-9:
            bases.append(base)
            factor *= 1 + n / base
        series.append(dict(date=d.isoformat(), daily_pnl=round(n, 2), cum_pnl=round(running, 2)))
    avg = fsum(bases)/len(bases) if bases else fallback_capital
    known = [r for r in rows if r['period_pnl'] is not None]
    total = round(fsum(r['period_pnl'] for r in known), 2) if known or not rows else None
    for row in rows:
        row['contribution_pct'] = _pct(row['period_pnl'], avg)
    summary = dict(**_day_counts(values), period_pnl=total, portfolio_avg_capital=avg,
                   return_pct=(factor-1)*100 if bases else _pct(total, avg),
                   dividend_usd=round(fsum(r['dividend_usd'] for r in rows), 2),
                   fees_usd=round(fsum(r['fees_usd'] for r in rows), 2))
    leaders = dict(top_gainers=[r for r in known if r['period_pnl'] > 0][:3],
                   top_losers=[r for r in reversed(known) if r['period_pnl'] < 0][:3])
    return summary, series, leaders


def compute_external_attribution(acct: AccountSnapshot, external_positions: list[PositionSnapshot],
                                 transactions: list[TransactionSnapshot], price_history: dict[str, dict[date, float]],
                                 *, range_key: str = '1m', today_et: date | None = None, lookback_days: int = 720,
                                 history_limited: bool = False) -> dict[str, Any]:
    if range_key not in ATTRIBUTION_RANGES:
        raise ValueError('不支持的归因区间')
    today = today_et or datetime.now(TZ_ET).date()
    span, label = ATTRIBUTION_RANGES[range_key]
    lookback = min(360 if history_limited else 720, lookback_days)
    earliest = today - timedelta(days=lookback)
    positions = {p.symbol: p for p in external_positions if not p.is_strategy_managed and _qty(p.net_quantity)}
    assets = {s: p.asset_type for s, p in positions.items()}
    flows = defaultdict(lambda: defaultdict(Flow))
    missing_date = False
    for tx in transactions:
        if tx.is_strategy_managed or not tx.symbol or tx.tx_type not in ('TRADE','RECEIVE_AND_DELIVER','DIVIDEND_OR_INTEREST'):
            continue
        d = _tx_et_date(tx)
        if d is None:
            missing_date = True
        elif earliest <= d <= today:
            flows[tx.symbol][d].add(tx)
            assets.setdefault(tx.symbol, tx.asset_type or 'UNKNOWN')
    events = {d for group in flows.values() for d in group}
    dates = events | {d for s in assets for d in price_history.get(s, {}) if d <= today}
    if positions and today.weekday() < 5:
        dates.add(today)
    dates = sorted(dates)
    ledger = {s: _reconstruct(positions[s].net_quantity if s in positions else 0., flows[s], dates) for s in assets}
    start = max(earliest, today-timedelta(days=span))
    if range_key == 'inception' and not any(q for _, q in ledger.values()):
        start = min(events, default=start)
    ranked = sorted(positions.values(), key=lambda p: abs(p.market_value or 0), reverse=True)
    gross = fsum(abs(p.market_value) for p in ranked) if all(p.market_value is not None for p in ranked) else None
    concentration = {f'top{n}_pct': _pct(fsum(abs(p.market_value or 0) for p in ranked[:n]), gross) for n in (1,3,5)}
    concentration.update(top1_symbol=ranked[0].symbol if ranked else None,
                         single_over_25_symbols=[p.symbol for p in ranked if gross and abs(p.market_value) > gross*.25])
    rows, capital = [], 0.
    totals = defaultdict(lambda: [0., 0.])
    for sym, (shares, initial) in ledger.items():
        result = _symbol_result(sym, positions.get(sym), assets[sym], flows[sym], shares, bool(initial),
                                price_history.get(sym, {}), dates, start, range_key == 'inception', gross)
        if result is None:
            continue
        row, daily, base = result
        rows.append(row)
        capital += base
        for d, (n, b) in daily.items():
            totals[d][0] += n
            totals[d][1] += b
    rows.sort(key=lambda r: (r['period_pnl'] is None, -(r['period_pnl'] or 0), r['symbol']))
    summary, series, leaders = _aggregate(rows, totals, capital)
    meta = dict(range=range_key, range_label=label, start_date=start.isoformat(), end_date=today.isoformat(),
                lookback_days=lookback, history_limited=history_limited, missing_date=missing_date,
                has_options_excluded_from_days=any(r['category_key']=='OPTION' for r in rows),
                has_predated_positions=any(r['predates_lookback'] for r in rows),
                has_transfers_or_splits=any(r['has_transfer_or_split'] for r in rows),
                closed_symbol_count=sum(not r['is_held'] for r in rows))
    return dict(meta=meta, summary=summary, daily_series=series, concentration=concentration,
                pnl_leaders=leaders, symbols=rows)
