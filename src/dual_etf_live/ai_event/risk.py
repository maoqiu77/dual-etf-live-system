"""Independent admission checks. An exit must never depend on entry budget."""
from datetime import timedelta
import math
import json

from ..calendar_utils import TZ_ET
from ..schwab_executor import compute_strict_own_cash, ExecutionGuardError
from .dedup_filter import rth
from .etf_universe import assert_not_dual_etf_ticker, get_forbidden_dual_etf_tickers, select_etf_candidates
from .models import utcstamp


class RiskManager:
    def __init__(self,store,cfg,dual_cfg):
        self.store,self.cfg,self.dual_cfg=store,cfg,dual_cfg

    def evaluate_pre_trade(self,plan,now,*,mode='paper',account=None,inspection=None,shared=False,db=None):
        cfg = self.cfg.risk
        if (plan.action!='BUY' or not rth(now) or not plan.entry_deadline or not plan.exit_deadline
                or not plan.created_at<=now<plan.entry_deadline<plan.exit_deadline):
            return 'ENTRY_NOT_ACTIONABLE'
        if type(plan.qty) is not int or not 1<=plan.qty<=cfg.max_shares_per_trade<=2:
            return 'SHARE_LIMIT'
        try:
            forbidden = get_forbidden_dual_etf_tickers(self.dual_cfg)
            assert_not_dual_etf_ticker(plan.ticker,forbidden)
            if plan.ticker not in {s.ticker for s in select_etf_candidates(plan.underlying,plan.direction,forbidden)}:
                return 'EXPOSURE_MISMATCH'
        except ValueError:
            return 'ETF_NOT_ALLOWED'
        if not 0<plan.stop_limit<plan.stop<plan.entry<plan.target or not math.isfinite(plan.target):
            return 'INVALID_LEVELS'
        if db is None:
            with self.store.connect() as conn:
                return self.evaluate_pre_trade(plan,now,mode=mode,account=account,inspection=inspection,shared=shared,db=conn)
        flags = {key:value for key,value in db.execute("SELECT id,payload FROM system_flags WHERE id IN ('watchdog_frozen','execution_frozen')")}
        if json.loads(flags.get('watchdog_frozen','false')):
            return 'WATCHDOG_FROZEN'
        if mode=='live' and json.loads(flags.get('execution_frozen','false')):
            return 'EXECUTION_FROZEN'
        day = now.astimezone(TZ_ET).date()
        all_positions = self.store._payloads(db,'SELECT payload FROM positions WHERE mode=?',(mode,))
        active = [p for p in all_positions if p['state'] not in ('CLOSED','EXPIRED','REJECTED')]
        if len(active)>=cfg.max_open_positions:
            return 'POSITION_LIMIT'
        spent = 0.
        daily_trades = 0
        opened_underlyings_today = set()
        realized_losses = 0.
        for p in all_positions:
            if p['event_id']==plan.event_id:
                return 'EVENT_ALREADY_TRADED'
            opened = utcstamp(p['opened_at'])
            daily_trades += opened.astimezone(TZ_ET).date()==day
            if opened.astimezone(TZ_ET).date()==day and p['state']!='REJECTED':
                opened_underlyings_today.add(p['underlying'])
            if p in active:
                spent += p['qty']*p['entry']+self.cfg.backtest.fees_per_order_usd
            if p.get('closed_at') and utcstamp(p['closed_at']).astimezone(TZ_ET).date()==day:
                realized_losses += max(0.,-(p.get('pnl') or 0.))
            if p['ticker']==plan.ticker or p['underlying']==plan.underlying:
                anchor_raw = p.get('closed_at') or p.get('canceled_at') or p.get('expired_at')
                anchor = utcstamp(anchor_raw) if anchor_raw else opened
                if p in active or now-anchor<timedelta(minutes=cfg.cooldown_minutes_per_ticker):
                    return 'UNDERLYING_COOLDOWN'
        if plan.underlying not in opened_underlyings_today and len(opened_underlyings_today)>=cfg.max_daily_underlyings:
            return 'DAILY_UNDERLYING_LIMIT'
        if daily_trades>=cfg.max_daily_trades:
            return 'DAILY_TRADE_LIMIT'
        if realized_losses>=min(cfg.max_daily_loss_usd,cfg.max_daily_loss_pct*cfg.budget_usd):
            return 'DAILY_LOSS_LIMIT'
        amount = plan.qty*plan.entry+self.cfg.backtest.fees_per_order_usd
        if spent+amount>cfg.budget_usd:
            return 'AI_BUDGET_LIMIT'
        if mode!='live':
            return None
        if account is None or inspection is None or inspection.has_unpriced_non_strategy_buy or inspection.managed_conflicts:
            return 'ACCOUNT_OR_ORDER_CONFLICT'
        if any(p.symbol==plan.ticker and (p.long_quantity>0 or p.short_quantity>0) for p in account.positions):
            return 'EXISTING_BROKER_POSITION'
        if (account.account_type not in ('CASH','MARGIN') or account.settled_funds is None
                or account.settled_funds_source not in ('currentBalances.settledFunds','currentBalances.cashAvailableForWithdrawal')):
            return 'SETTLED_FUNDS_NOT_CONFIRMED'
        if cfg.pdt_guard_enabled and account.account_type=='MARGIN' and (
                account.liquidation_value is None or account.round_trips is None or
                (account.liquidation_value<25000 and (account.is_day_trader or account.round_trips>=3))):
            return 'ACCOUNT_DAY_TRADING_RESTRICTION'
        reserve = 0.
        if shared:
            close = get_session_close_for_blackout(day)
            if close-timedelta(minutes=10)<=now<close or (self.dual_cfg.execution.timing=='next_open'
                    and now.astimezone(TZ_ET).hour==9 and 30<=now.astimezone(TZ_ET).minute<46):
                return 'LEGACY_EXECUTION_BLACKOUT'
            old = [p for p in account.positions if p.symbol in self.dual_cfg.managed_execution_tickers()]
            if any(p.market_value is None or p.market_value<0 for p in old):
                return 'LEGACY_BUDGET_UNKNOWN'
            reserve = max(0.,self.dual_cfg.portfolio.capital_usd-sum(p.market_value for p in old))
        try:
            pending = inspection.non_strategy_open_buy_usd
            cash = compute_strict_own_cash(account,account,0.,strategy_budget_remaining=1e9,reserved_non_strategy_buy_usd=pending)
            if min(cash,account.settled_funds-pending)-reserve<amount+1:
                return 'OWN_SETTLED_CASH_LIMIT'
        except ExecutionGuardError:
            return 'OWN_SETTLED_CASH_LIMIT'
        return None


def get_session_close_for_blackout(day):
    from ..calendar_utils import get_session_close_utc
    return get_session_close_utc(day)
