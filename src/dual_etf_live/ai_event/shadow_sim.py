"""Separate research journal; completed-bar proxy, never a broker or model client."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3

from ..calendar_utils import TZ_ET, get_execution_window, get_session_close_utc, is_nyse_trading_day, nth_nyse_trading_day_after
from .bar_sim import step_position_bar
from .config import _validate_config_dict
from .decision import _range_break_ready, compute_leveraged_etf_levels
from .dedup_filter import cluster_first_published_at, rth, rth_elapsed_minutes, validate_publication_freshness
from .etf_universe import CATALOG, select_etf_candidates
from .models import utcstamp
from .priced_in import assess_priced_in
from .scoreboard import STEP, _rth_bar_starts
from .storage import dump, stamp
from .technical import calc_atr

SHADOW_SCHEMA_VERSION = SHADOW_LEDGER_VERSION = 1
SHADOW_ARMS = ('A_BASELINE', 'B_OUTSIDE_15M', 'C_OUTSIDE_RANGE_BREAK', 'D_1X_BUFFER_025',
               'E_MIN_RR_140', 'F_CONF_60_68', 'G_PRICED_IN_075')
FILL_MODEL = 'OHLCV_5M_BAR_PROXY'
DISCLOSURE = '5m completed-bar limit-fill proxy; not 90s tick NBBO'
TERMINAL = frozenset(('CLOSED', 'UNFILLED', 'MISSING_DATA', 'EXPIRED', 'VETOED', 'UNRESOLVED'))
ACCOUNT_GATES = frozenset(('POSITION_LIMIT', 'DAILY_TRADE_LIMIT', 'DAILY_UNDERLYING_LIMIT',
                           'UNDERLYING_COOLDOWN', 'DAILY_LOSS_LIMIT', 'AI_BUDGET_LIMIT'))
SCHEMA = '''
CREATE TABLE IF NOT EXISTS shadow_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shadow_signals(id TEXT PRIMARY KEY, event_id TEXT NOT NULL, underlying TEXT NOT NULL,
 direction TEXT NOT NULL, decided_at TEXT NOT NULL, settled INTEGER NOT NULL DEFAULT 0,
 next_eval_at TEXT NOT NULL DEFAULT '', ledger_version INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS shadow_due ON shadow_signals(settled,next_eval_at,decided_at);
CREATE INDEX IF NOT EXISTS shadow_decisions ON shadow_signals(decided_at DESC);
CREATE TABLE IF NOT EXISTS shadow_arm_results(signal_id TEXT NOT NULL REFERENCES shadow_signals(id),
 arm TEXT NOT NULL,status TEXT NOT NULL,updated_at TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(signal_id,arm));
CREATE TABLE IF NOT EXISTS shadow_portfolio_snapshots(arm TEXT PRIMARY KEY,ledger_version INTEGER NOT NULL,
 updated_at TEXT NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shadow_audit_logs(id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL,payload TEXT NOT NULL);
'''


def _number(value, low=-math.inf, high=math.inf):
    return type(value) in (int, float) and low <= value <= high and abs(value) < 1e15


def _code(value):
    return value if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', value) else None


def _load(raw):
    result = json.loads(raw)
    dump(result)  # Reject nonfinite numbers, including overflowing exponent literals.
    return result


class ShadowStore:
    def __init__(self, path, *, create=True):
        self.path = Path(path)
        if self.path.name == 'ai_event.db' or self.path.is_symlink():
            raise ValueError('INVALID_SHADOW_PATH')
        if create:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self.lock():
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                try:
                    if os.fstat(fd).st_nlink != 1:
                        raise ValueError('INVALID_SHADOW_PATH')
                finally:
                    os.close(fd)
                with self.connect(write=True) as db:
                    tables = {n for n, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if tables and 'shadow_meta' not in tables:
                        raise ValueError('NOT_SHADOW_LEDGER')
                    if tables:
                        self._check_version(db)
                    db.executescript(SCHEMA)
                    db.execute("INSERT OR IGNORE INTO shadow_meta VALUES ('schema_version',?)", (str(SHADOW_SCHEMA_VERSION),))
                    db.execute("INSERT OR IGNORE INTO shadow_meta VALUES ('ledger_version',?)", (str(SHADOW_LEDGER_VERSION),))
                with self.connect(write=True) as db:
                    db.execute('PRAGMA journal_mode=WAL')

    @contextmanager
    def connect(self, *, write=False):
        if self.path.is_symlink() or self.path.stat().st_nlink != 1:
            raise ValueError('INVALID_SHADOW_PATH')
        target = self.path.absolute().as_uri() + ('?mode=rw' if write else '?mode=ro')
        with closing(sqlite3.connect(target, uri=True, timeout=.25)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            if not write:
                db.execute('PRAGMA query_only=ON')
            yield db

    @contextmanager
    def lock(self):
        fd = os.open(self.path.with_name('ai_event_shadow.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _check_version(db):
        versions = dict(db.execute('SELECT key,value FROM shadow_meta'))
        if versions != dict(schema_version=str(SHADOW_SCHEMA_VERSION), ledger_version=str(SHADOW_LEDGER_VERSION)):
            raise ValueError('UNSUPPORTED_SHADOW_VERSION')

    def record_signal(self, signal):
        _config(signal)
        with self.connect(write=True) as db:
            self._check_version(db)
            inserted = db.execute('INSERT OR IGNORE INTO shadow_signals VALUES (?,?,?,?,?,0,?,?,?)', (
                signal['id'], signal['event_id'], signal['underlying'], signal['direction'], signal['decided_at'],
                signal['decided_at'], SHADOW_LEDGER_VERSION, dump(signal))).rowcount
            if not inserted and (reason := signal.get('risk_veto_reason')) in ACCOUNT_GATES:
                existing = db.execute('SELECT payload FROM shadow_signals WHERE id=?', (signal['id'],)).fetchone()
                previous = _load(existing[0])
                if not previous.get('risk_veto_reason'):
                    previous['risk_veto_reason'] = reason
                    db.execute('UPDATE shadow_signals SET payload=? WHERE id=?', (dump(previous),signal['id']))
            return bool(inserted)

    def verify_integrity(self):
        try:
            with self.connect() as db:
                db.execute('BEGIN')
                self._check_version(db)
                if db.execute('PRAGMA quick_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchone():
                    return dict(ok=False, code='SQLITE_INTEGRITY')
                for ident, version, raw in db.execute('SELECT id,ledger_version,payload FROM shadow_signals'):
                    row = _load(raw)
                    _config(row)
                    if ident != row['id'] or version != SHADOW_LEDGER_VERSION:
                        raise ValueError
                for name, status, when, raw in db.execute('SELECT arm,status,updated_at,payload FROM shadow_arm_results'):
                    row = _load(raw)
                    if name not in SHADOW_ARMS or row['status'] != status or row['fill_model'] != FILL_MODEL:
                        raise ValueError
                    if row.get('exit_at') and not utcstamp(row['entry_at']) <= utcstamp(row['exit_at']) <= utcstamp(when):
                        raise ValueError
                for version, raw in db.execute('SELECT ledger_version,payload FROM shadow_portfolio_snapshots'):
                    dif = _load(raw)['attribution']
                    if version != SHADOW_LEDGER_VERSION or not math.isclose(dif['net_delta_usd'],
                        dif['paired_delta_usd'] + dif['added_pnl_usd'] - dif['dropped_pnl_usd'], abs_tol=1e-6, rel_tol=0):
                        raise ValueError
                for raw, in db.execute('SELECT payload FROM shadow_audit_logs'):
                    _load(raw)
            return dict(ok=True, version=SHADOW_LEDGER_VERSION)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return dict(ok=False, code='SHADOW_LEDGER_UNAVAILABLE_OR_INVALID')

    def dashboard_summary(self, now=None, window_days=None):
        return simulate_shadow_portfolios(self, now=now or datetime.now(timezone.utc), window_days=window_days, persist=False)


def build_shadow_signal(cluster, verification, analysis, plan, cfg, *, verified_at=None, diagnostics=None,
                        forbidden=(), risk_veto_reason=None):
    """Freeze numeric and enumerated metadata only. Never copy evidence text or URLs."""
    if cfg.mode != 'paper' or not verification.verified or analysis.stance not in ('LONG', 'SHORT') or cluster.parent_id:
        return None
    assets = [a for a in analysis.assets if a.direction == analysis.stance and a.underlying in CATALOG
              and select_etf_candidates(a.underlying, a.direction, forbidden)]
    d = diagnostics or {}
    if not assets or not (pub := cluster_first_published_at(cluster)) or not cluster.evidence:
        return None
    asset = max(assets, key=lambda a: (a.underlying == (plan.underlying or d.get('underlying')), a.strength*a.confidence))
    choices = select_etf_candidates(asset.underlying, asset.direction, forbidden)
    spec = next((x for x in choices if x.ticker == (plan.ticker or d.get('etf_ticker'))), choices[0])
    first = min(cluster.evidence, key=lambda e: utcstamp(e.received_at))
    at, recv = utcstamp(plan.created_at), utcstamp(first.received_at)
    checked = utcstamp(verified_at) if verified_at is not None else None
    day = at.astimezone(TZ_ET).date()
    release = 'rth' if rth(pub) else 'premarket' if (is_nyse_trading_day(day) and pub.astimezone(TZ_ET).date() == day
            and pub < get_execution_window(day).market_open_utc) else 'overnight'
    data = {k:d[k] for k in ('underlying_price','priced_in_score','macro_penalty','rejection_threshold','rejection_actual',
            'bid','ask','spread_bps','bid_size','ask_size','entry_limit','target_price','stop_price','stop_limit_price','net_rr')
            if _number(d.get(k))}
    for key in ('macro_regime','priced_in_status'):
        data[key] = _code(d.get(key))
    directions = [x for x in d.get('macro_directions', ()) if x in ('LONG','SHORT')]
    price = plan.priced_in
    if price is not None:
        data.update(priced_in_status=price.status, priced_in_score=price.score, priced_in_divergence=price.divergence)
    if plan.action == 'BUY':
        data.update(entry_limit=plan.entry, target_price=plan.target, stop_price=plan.stop,
                    stop_limit_price=plan.stop_limit, net_rr=plan.rr)
    if d.get('etf_ticker') != spec.ticker:
        for key in ('bid','ask','spread_bps','bid_size','ask_size'):
            data.pop(key,None)
    quote_at = utcstamp(d['quote_at']) if d.get('quote_at') else None
    observed = (d.get('etf_ticker') == spec.ticker and quote_at is not None and
                timedelta(0) <= at-quote_at <= timedelta(seconds=15) and all(k in data for k in ('bid','ask','spread_bps')))
    day = at.astimezone(TZ_ET).date()
    return dict(data,id=f'{cluster.id}:{asset.underlying}:{asset.direction}:{stamp(at)}',event_id=cluster.id,
                underlying=asset.underlying,reference_symbol=spec.reference,direction=asset.direction,
                etf_ticker=spec.ticker,etf_leverage=spec.leverage,source=_code(first.source),tier=_code(first.tier),
                event_kind=_code(cluster.kind),published_at=stamp(pub),received_at=stamp(recv),
                verified_at=stamp(checked) if checked is not None else None,decided_at=stamp(at),
                clock_skew=not (pub<=recv<=at and (checked is None or recv<=checked<=at)),release_session=release,
                verified=True,verification_confidence=verification.confidence,ai_confidence=analysis.confidence,
                asset_confidence=asset.confidence,macro_directions=directions,macro_max_days=d.get('macro_max_days'),
                priced_in_divergence=bool(data.get('priced_in_divergence')),
                prod_action=plan.action,rejection_reason=_code(plan.reason) if plan.action!='BUY' else None,
                risk_veto_reason=_code(risk_veto_reason),live_quote_captured=observed,
                quote_at=stamp(quote_at) if observed else None,hold_days=asset.hold_days,
                stop_order_type=cfg.execution.stop_order_type,stop_limit_buffer_pct=cfg.decision.stop_limit_buffer_pct,
                pool=cluster.kind=='premarket_pool',decision_session=day.isoformat(),
                ledger_version=SHADOW_LEDGER_VERSION, sim_params=asdict(cfg))


def _config(row):
    checked = row.get('verified_at')
    at = utcstamp(row['decided_at'])
    pub, rec = map(utcstamp, (row['published_at'],row['received_at']))
    skew = not (pub <= rec <= at and (checked is None or rec <= utcstamp(checked) <= at))
    if (row['ledger_version'] != SHADOW_LEDGER_VERSION or row['clock_skew'] != skew
            or not all(_number(row.get(k),0,1) for k in ('ai_confidence','asset_confidence','verification_confidence'))):
        raise ValueError('INVALID_SHADOW_PARAMS')
    cfg = _validate_config_dict(row['sim_params'])
    match = any((s.ticker,s.leverage,s.reference)==(row['etf_ticker'],row['etf_leverage'],row['reference_symbol'])
                for s in select_etf_candidates(row['underlying'],row['direction']))
    if cfg.mode != 'paper' or not match or type(row['hold_days']) is not int or not 1<=row['hold_days']<=3:
        raise ValueError('INVALID_SHADOW_PARAMS')
    return cfg


def _result(status='PENDING',reason=None,**fields):
    return dict(status=status,reason=reason,quote_observed_at_arm_time=False,fill_model=FILL_MODEL) | fields


def _fresh(row, at, cfg):
    pub = utcstamp(row['published_at'])
    if row.get('pool'):
        day = at.astimezone(TZ_ET).date()
        minutes = at-get_execution_window(day).market_open_utc
        return (day.isoformat()==row['decision_session'] and timedelta(minutes=5)<=minutes<timedelta(minutes=45)
                and timedelta(0)<=at-pub<=timedelta(hours=cfg.web_search.premarket_lookback_hours))
    return validate_publication_freshness(pub, at, cfg.filter)[0]=='FRESH'


def _plan(row, arm, cfg, bars, now, forbidden):
    at = utcstamp(row['decided_at'])
    pub = utcstamp(row['published_at'])
    if row['clock_skew'] or not row['verified'] or not row.get('verified_at'):
        return _result('VETOED','UNVERIFIED_CLOCK_CHAIN')
    if row['etf_ticker'] in forbidden:
        return _result('VETOED','ETF_NOT_ALLOWED')
    if row.get('risk_veto_reason') in ('WATCHDOG_FROZEN','THESIS_SUPERSEDED','ENTRY_GUARDED_OR_UNAVAILABLE'):
        return _result('VETOED',row['risk_veto_reason'])
    cutoff = cfg.analysis.min_confidence
    study_conf = min(cutoff,.60) if arm == SHADOW_ARMS[5] else cutoff
    # F never changes verification admission or the direction restrictions.
    if not _number(row.get('verification_confidence'), cutoff, 1):
        return _result('VETOED','NOT_VERIFIED')
    if not rth(at):
        return _result('PENDING','AWAITING_RTH_SNAPSHOT')
    if row.get('macro_regime') is None:
        return _result('PENDING','MISSING_MACRO')
    if row['direction'] not in row['macro_directions']:
        return _result('VETOED','MACRO_VETO')
    penalty = row.get('macro_penalty')
    if not _number(penalty,0,1):
        return _result('PENDING','MISSING_MACRO')
    conf = min(row['ai_confidence'],row['asset_confidence'])-penalty
    if not _number(conf, study_conf, 1):
        return _result('VETOED','DIRECTION_OR_CONFIDENCE_VETO', confidence_threshold=study_conf, effective_confidence=conf)
    reason = row.get('rejection_reason')
    if reason and reason not in (ACCOUNT_GATES | {'PRICED_IN','RR_BELOW_MINIMUM','ANALYSIS_WATCH',
            'DIRECTION_OR_CONFIDENCE_VETO','WAIT_FOR_ENTRY_TIMING','WAIT_FOR_RTH'}):
        return _result('VETOED', reason)
    day = at.astimezone(TZ_ET).date()
    opening, close = get_execution_window(day).market_open_utc, get_session_close_utc(day)
    delayed = row['release_session']!='rth' and arm in SHADOW_ARMS[1:3]
    if delayed and arm == SHADOW_ARMS[1]:
        at = max(at,opening+3*STEP)
    elif delayed:
        # No intrabar trigger or search before the signal is available.
        grid = bars(row['reference_symbol'],True)
        t = opening+7*STEP
        missing = False
        while t < close-timedelta(minutes=20) and _fresh(row,t,cfg) and t<=now:
            if t >= at:
                valid = all((b:=grid.get(opening+i*STEP)) is not None and b.volume>0 for i in range((t-opening)//STEP))
                missing |= not valid
                if valid and _range_break_ready(grid.values(),pub,row['direction'],t):
                    at = t
                    break
            t += STEP
        else:
            if t<=now:
                return _result('MISSING_DATA' if missing else 'EXPIRED','INCOMPLETE_OPENING_RANGE' if missing else 'NO_FRESH_RANGE_BREAK')
            return _result()
    if at>now:
        return _result()
    if not _fresh(row,at,cfg) or at>=close-timedelta(minutes=20):
        return _result('EXPIRED','PUBLICATION_OR_ENTRY_WINDOW')
    same_time = at==utcstamp(row['decided_at']) and not delayed
    timed_proxy = (delayed or (reason in ('PRICED_IN','ANALYSIS_WATCH','DIRECTION_OR_CONFIDENCE_VETO')
                   and not row.get('live_quote_captured')))
    if reason in ('WAIT_FOR_ENTRY_TIMING','WAIT_FOR_RTH') and not delayed:
        return _result('PENDING','AWAITING_ELIGIBLE_SNAPSHOT')
    threshold = .75 if arm == SHADOW_ARMS[6] else cfg.decision.priced_in_veto_threshold
    if same_time and row.get('priced_in_divergence'):
        return _result('VETOED','EVENT_PRICE_DIVERGENCE')
    if same_time and reason=='PRICED_IN' and arm != SHADOW_ARMS[6]:
        return _result('VETOED','PRICED_IN', priced_in_threshold=threshold, priced_in_score=row.get('priced_in_score'))
    price = row.get('priced_in_score') if same_time else None
    ref = row.get('underlying_price') if same_time else None
    if not _number(price,0,1) or not _number(ref,0):
        ref_grid = bars(row['reference_symbol'], True)
        prev = max((b for b in ref_grid.values() if b.end<=pub and b.volume>0),key=lambda b:b.end,default=None)
        cur = max((b for b in ref_grid.values() if b.end<=at and b.volume>0 and rth(b.start)),key=lambda b:b.end,default=None)
        atr = calc_atr(bars(row['reference_symbol'],False).values(),pub)
        if not prev or not cur or not atr or cur.end < at-STEP:
            return _result('PENDING','MISSING_DECISION_BARS')
        ref = cur.close
        assessment = assess_priced_in(reference=prev.close,current=ref,atr14=atr,direction=row['direction'],
                           delay_minutes=rth_elapsed_minutes(pub,at),threshold=threshold)
        if assessment.divergence:
            return _result('VETOED','EVENT_PRICE_DIVERGENCE')
        price = assessment.score
    if price is None:
        return _result('PENDING','MISSING_PRICED_IN')
    if price>=threshold:
        return _result('VETOED','PRICED_IN',priced_in_threshold=threshold,priced_in_score=price)
    observed = same_time and row.get('live_quote_captured') is True and _number(row.get('entry_limit'),1)
    slip = cfg.backtest.slippage_bps/10000
    if observed:
        limit, spread = row['entry_limit'],row['spread_bps']
    elif timed_proxy or reason in (None,'RR_BELOW_MINIMUM'):
        grid = bars(row['etf_ticker'],True)
        c = max((b for b in grid.values() if b.end<=at and rth(b.start)),key=lambda b:b.end,default=None)
        if not c or c.end<at-STEP or c.volume<=0:
            return _result('PENDING','MISSING_ETF_DECISION_BAR')
        spread = 10.
        limit = round(c.close*(1+spread/20000+2*slip),2)
    else:
        return _result('PENDING','MISSING_ETF_DECISION_BAR')
    buffer = (.25 if arm == SHADOW_ARMS[3] and row['etf_leverage']==-1 and cfg.execution.stop_order_type=='STOP_LIMIT'
              else cfg.decision.stop_limit_buffer_pct)
    rr = 1.4 if arm == SHADOW_ARMS[4] else cfg.decision.min_rr_ratio
    levels = compute_leveraged_etf_levels(entry=limit,underlying_price=ref,direction=row['direction'],leverage=row['etf_leverage'],
                underlying_tp_pct=cfg.decision.underlying_take_profit_pct,underlying_sl_pct=cfg.decision.underlying_stop_loss_pct,
                spread_bps=spread,slippage_bps=cfg.backtest.slippage_bps,stop_limit_buffer_pct=buffer,
                stop_order_type=cfg.execution.stop_order_type)
    meta = dict(quote_observed_at_arm_time=bool(observed), priced_in_score=price, priced_in_threshold=threshold,
                decision_at=stamp(at), spread_bps=spread, entry_limit=limit, buffer_pct=buffer, rr_threshold=rr,
                pricing_inputs='CAPTURED' if observed else 'BAR_PROXY_NO_LIVE_TECHNICAL_GATE')
    if not levels or limit<=1 or spread>cfg.decision.max_spread_bps:
        return _result('VETOED','INVALID_LEVELS_OR_SPREAD',**meta)
    target, stop, stop_limit, net_rr = levels[:4]
    meta.update(target_price=target,stop_price=stop,stop_limit_price=stop_limit,net_rr=net_rr)
    if net_rr+1e-9 < rr:
        return _result('VETOED','RR_BELOW_MINIMUM',**meta)
    hold = min(row['hold_days'],row.get('macro_max_days') or 1,cfg.decision.max_hold_trading_days)
    exit_day = day if hold==1 else nth_nyse_trading_day_after(day,hold-1)
    deadline = get_session_close_utc(exit_day)-timedelta(minutes=15)
    start = opening+((at-opening)//STEP+1)*STEP
    if start>=min(deadline,close):
        return _result('EXPIRED','NO_FULL_ENTRY_BAR',**meta)
    return _result(**meta, entry_bar_at=stamp(start), exit_deadline=stamp(deadline), next_bar_at=stamp(start),
                   reserved=limit*cfg.risk.default_shares+cfg.backtest.fees_per_order_usd)


def _advance(result, row, cfg, bars, now, stale):
    if 'entry_bar_at' not in result:
        return result if not stale or result['status']!='PENDING' else dict(result,status='MISSING_DATA')
    result = dict(result)
    grid = bars(row['etf_ticker'],True)
    cursor, deadline = map(utcstamp,(result['next_bar_at'],result['exit_deadline']))
    slip, fee = cfg.backtest.slippage_bps/10000,cfg.backtest.fees_per_order_usd
    for start in _rth_bar_starts(cursor, now-STEP):
        b = grid.get(start)
        if not b or b.volume<=0:
            result['gap_at'] = stamp(start)
            if stale:
                status = 'UNRESOLVED' if 'entry_at' in result else 'UNFILLED' if b else 'MISSING_DATA'
                result.update(status=status,reason='MISSING_BAR' if not b else 'ZERO_VOLUME')
                if status != 'UNRESOLVED':
                    result['completed_at'] = stamp(now)
            return result
        result.pop('gap_at',None)
        result['next_bar_at'] = stamp(b.end)
        if 'entry_at' not in result:
            limit = result['entry_limit']
            if b.low*(1+slip)>limit:
                return dict(result,status='UNFILLED', completed_at=stamp(b.end),reason='LIMIT_NOT_REACHED')
            mode = 'BAR_OPEN' if b.open*(1+slip)<=limit else 'INTRABAR_LIMIT'
            paid = min(limit,b.open*(1+slip))
            result.update(entry_at=stamp(b.start if mode=='BAR_OPEN' else b.end),entry_price=paid,
                          entry_observable_at=stamp(b.end),status='FILLED',mfe_pct=0.,mae_pct=0.)
            if cfg.execution.protection_style == 'post_fill_oco':
                levels = compute_leveraged_etf_levels(entry=paid,underlying_price=paid,direction=row['direction'],
                    leverage=row['etf_leverage'],underlying_tp_pct=cfg.decision.underlying_take_profit_pct,
                    underlying_sl_pct=cfg.decision.underlying_stop_loss_pct,spread_bps=result['spread_bps'],
                    slippage_bps=cfg.backtest.slippage_bps,stop_limit_buffer_pct=result['buffer_pct'],
                    stop_order_type=cfg.execution.stop_order_type)
                if not levels:
                    return dict(result,status='UNRESOLVED',reason='INVALID_POST_FILL_LEVELS')
                result.update(zip(('target_price','stop_price','stop_limit_price'),levels[:3]))
        else:
            paid, mode = result['entry_price'],'PRIOR_OPEN'
        step = step_position_bar(b,side=1,entry_price=paid,target=result['target_price'],stop=result['stop_price'],
                stop_limit=result['stop_limit_price'],stop_order_type=cfg.execution.stop_order_type,slip=slip,
                deadline=deadline,stop_pending=result['status']=='STOP_PENDING',entry_mode=mode)
        if step.exited or mode=='INTRABAR_LIMIT':
            # Exit/limit-fill candle extrema cannot be ordered relative to the fill.
            point = step.price if step.exited else b.close
            low=high=100*(point/paid-1)
            result['extrema_partial'] = True
        else:
            low,high = 100*(b.low/paid-1),100*(b.high/paid-1)
        result['mfe_pct'] = max(result['mfe_pct'],high)
        result['mae_pct'] = min(result['mae_pct'],low)
        if step.exited:
            when = max(step.when,utcstamp(result['entry_at']))
            pnl = round((step.price-paid)*cfg.risk.default_shares-2*fee,8)
            return dict(result,status='CLOSED',exit_at=stamp(when),completed_at=stamp(b.end),exit_reason=step.reason,
                        exit_price=step.price,pnl_usd=pnl,intrabar_ambiguous=step.intrabar_ambiguous)
        result['status'] = 'STOP_PENDING' if step.stop_pending else 'FILLED'
        if step.stop_pending:
            result['stop_pending_seen'] = True
    return result


def _horizons(row, bars, now, followup, stale):
    at = utcstamp(row['decided_at'])
    day = at.astimezone(TZ_ET).date()
    ref, bench = row['reference_symbol'], 'SPY'
    def prior(symbol):
        return max((b for b in bars(symbol,True).values() if b.end<=at and b.volume>0),key=lambda b:b.end,default=None)
    if 'base_prices' not in followup:
        bases = [prior(s) for s in (ref,bench)]
        if all(x and at-x.end<=STEP for x in bases):
            followup['base_prices'] = [b.close for b in bases]
    targets = {f't{n}':get_session_close_utc(nth_nyse_trading_day_after(day,n)) for n in (1,2,3)}
    for key, when in targets.items():
        if key in followup or when>now:
            continue
        pair = [next((b for b in bars(s, False).values() if b.end==when and b.volume>0),None) for s in (ref,bench)]
        if 'base_prices' in followup and all(pair):
            a,b = [100*(bar.close/value-1) for bar,value in zip(pair,followup['base_prices'],strict=True)]
            followup[key] = dict(raw_pct=a,excess_pct=a-b if ref!=bench else None,
                                 directional_pct=(a-b if ref!=bench else a)*(1 if row['direction']=='LONG' else -1))
        elif stale:
            followup[key] = None
    return all(key in followup for key in targets)


def settle_shadow_signals(shadow_store, market, now, *, cfg=None, forbidden=(), max_items=60):
    del cfg  # Frozen config is the only source of decision parameters.
    now = utcstamp(now)
    forbidden = frozenset(forbidden)
    cache = {}

    def bars(symbol,intraday):
        key = symbol,intraday
        if key not in cache:
            grid = {}
            duplicates = set()
            try:
                for b in market.bars(symbol,now,intraday=intraday):
                    if b.end>now or (intraday and (b.end!=b.start+STEP or b.start.minute%5 or b.start.second or b.start.microsecond)):
                        continue
                    if b.start in grid:
                        duplicates.add(b.start)
                    grid[b.start] = b
            except Exception:
                grid.clear()
            cache[key] = {t:b for t,b in grid.items() if t not in duplicates}
        return cache[key]

    with shadow_store.lock():
        with shadow_store.connect() as db:
            shadow_store._check_version(db)
            selected = db.execute('SELECT id,payload FROM shadow_signals WHERE settled=0 AND next_eval_at<=? '
                              'ORDER BY next_eval_at,decided_at,id LIMIT ?', (stamp(now),max_items)).fetchall()
        for ident, raw in selected:
            invalid = False
            try:
                row = _load(raw)
                frozen = _config(row)
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                invalid = True
            with shadow_store.connect() as db:
                saved = {arm:_load(data) for arm,data in db.execute('SELECT arm,payload FROM shadow_arm_results WHERE signal_id=?',(ident,))}
            results = {}
            if invalid:
                done = True
                followup = None
            else:
                stale = now-utcstamp(row['decided_at'])>timedelta(days=11)
                followup = dict(row.get('followup',{}))
                done = _horizons(row,bars,now,followup,stale)
            for arm in SHADOW_ARMS:
                old = saved.get(arm,{})
                if old.get('status') in TERMINAL:
                    continue
                if invalid:
                    result = _result('MISSING_DATA','INVALID_SHADOW_PARAMS')
                else:
                    plan = old if 'entry_bar_at' in old else _plan(row,arm,frozen,bars,now,forbidden)
                    result = _advance(plan,row,frozen,bars,now,stale)
                results[arm] = result
            final = saved | results
            done = done and all(v['status'] in TERMINAL for v in final.values())
            with shadow_store.connect(write=True) as db:
                for arm,result in results.items():
                    if result != saved.get(arm):
                        db.execute('INSERT OR REPLACE INTO shadow_arm_results VALUES (?,?,?,?,?)',
                                   (ident,arm,result['status'],stamp(now),dump(result)))
                # Keep original input immutable (capture can add its risk code concurrently).
                if invalid:
                    db.execute('UPDATE shadow_signals SET settled=1 WHERE id=?', (ident,))
                else:
                    db.execute("UPDATE shadow_signals SET settled=?,next_eval_at=?,payload=json_set(payload,'$.followup',json(?)) WHERE id=?",
                               (int(done),stamp(now+STEP),dump(followup),ident))
    return len(selected)


def _stats(rows,budget):
    counts = Counter(x['status'] for _,x in rows)
    closes = sorted((x for _,x in rows if x['status']=='CLOSED'),key=lambda x:x['completed_at'])
    vals = [x['pnl_usd'] for x in closes]
    up, down = sum(x for x in vals if x>0),-sum(x for x in vals if x<0)
    equity=peak=budget
    drawdown=0.
    streak=worst=0
    days=defaultdict(float)
    for x in closes:
        pnl=x['pnl_usd']
        equity+=pnl
        peak=max(peak,equity)
        drawdown=min(drawdown,equity/peak-1)
        streak=streak+1 if pnl<0 else 0
        worst=max(worst,streak)
        days[utcstamp(x['exit_at']).astimezone(TZ_ET).date().isoformat()]+=pnl
    cum=0.
    curve=[]
    for day,pnl in sorted(days.items()):
        cum+=pnl
        curve.append(dict(date=day,cumulative_pnl_usd=round(cum,8)))
    return dict(candidates=len(rows),filled=sum('entry_at' in x for _,x in rows),closed=len(closes),
        net_pnl_usd=round(sum(vals),8) if vals else None, win_rate_pct=100*sum(x>0 for x in vals)/len(vals) if vals else None,
        profit_factor=up/down if down else None, max_drawdown_pct=100*drawdown if vals else None,
        max_consecutive_losses=worst,stop_pending=sum(x.get('stop_pending_seen',False) for _,x in rows),
        missing=counts['MISSING_DATA']+sum('gap_at' in x and x['status']!='MISSING_DATA' for _,x in rows),
        unresolved=sum(counts[k] for k in ('PENDING','FILLED','STOP_PENDING','UNRESOLVED')),status_counts=dict(counts),series=curve)


def _portfolio(rows):
    active, accepted, loss = [], [], []
    days, seen, cooldown = defaultdict(list), set(), {}
    gates = Counter()
    ordered = sorted(((s,v) for s,v in rows if 'entry_bar_at' in v),key=lambda x:(x[1]['decision_at'],x[0]['id']))
    for s,v in ordered:
        at = v['decision_at']
        cfg = _config(s).risk
        day = utcstamp(at).astimezone(TZ_ET).date()
        active = [(s0,p) for s0,p in active if not p.get('completed_at') or p['completed_at']>at]
        keys = (s['underlying'],s['etf_ticker'])
        if s['event_id'] in seen:
            code='EVENT_ALREADY_TRADED'
        elif len(active)>=cfg.max_open_positions:
            code='POSITION_LIMIT'
        elif any(s0['underlying']==keys[0] or s0['etf_ticker']==keys[1] for s0,_ in active) or any(
                k in cooldown and utcstamp(at)<utcstamp(cooldown[k])+timedelta(minutes=cfg.cooldown_minutes_per_ticker) for k in keys):
            code='UNDERLYING_COOLDOWN'
        elif len({x for x in days[day]}|{keys[0]})>cfg.max_daily_underlyings:
            code='DAILY_UNDERLYING_LIMIT'
        elif len(days[day])>=cfg.max_daily_trades:
            code='DAILY_TRADE_LIMIT'
        elif sum(pnl for t,d,pnl in loss if t<=at and d==day)>=min(cfg.max_daily_loss_usd,cfg.max_daily_loss_pct*cfg.budget_usd):
            code='DAILY_LOSS_LIMIT'
        elif math.fsum(p['reserved'] for _,p in active)+v['reserved']>cfg.budget_usd:
            code='AI_BUDGET_LIMIT'
        else:
            code=None
        if code:
            gates[code]+=1
            continue
        seen.add(s['event_id'])
        active.append((s,v))
        days[day].append(keys[0])
        accepted.append((s,v))
        for k in keys:
            cooldown[k]=v.get('completed_at',at)
        if v['status']=='CLOSED' and v['pnl_usd']<0:
            loss.append((v['completed_at'],utcstamp(v['exit_at']).astimezone(TZ_ET).date(),-v['pnl_usd']))
    return accepted,dict(gates)


def _attribution(base, changed):
    def closed(rows):
        return {s['event_id']:(s,v['pnl_usd']) for s,v in rows if v['status']=='CLOSED'}
    a,b=closed(base),closed(changed)
    common=sorted(a.keys() & b.keys())
    added,dropped=sorted(b.keys()-a.keys()),sorted(a.keys()-b.keys())
    delta=[b[k][1]-a[k][1] for k in common]
    groups=defaultdict(lambda:dict(count=0,pnl_usd=0.))
    for k in added:
        row,pnl=b[k]
        group=groups[row.get('rejection_reason') or row.get('risk_veto_reason') or 'NO_CAPTURED_PRODUCTION_VETO']
        group['count']+=1
        group['pnl_usd']+=pnl
    return dict(common_trades=len(common),added_trades=len(added),displaced_trades=len(dropped),
                improved=sum(x>1e-8 for x in delta),worse=sum(x< -1e-8 for x in delta),
                paired_delta_usd=round(math.fsum(delta),8),added_pnl_usd=round(math.fsum(b[k][1] for k in added),8),
                dropped_pnl_usd=round(math.fsum(a[k][1] for k in dropped),8),
                net_delta_usd=round(math.fsum([v[1] for v in b.values()]+[-v[1] for v in a.values()]),8), added_by_reason=dict(groups))


def simulate_shadow_portfolios(shadow_store, market_or_bars=None, now=None, *, cfg=None, window_days=None, persist=True):
    del market_or_bars, cfg  # Portfolio accounting uses exactly the persisted single-signal paths.
    now = utcstamp(now or datetime.now(timezone.utc))
    by_arm = defaultdict(list)
    corrupt=0
    rows=[]
    try:
        with shadow_store.connect() as db:
            shadow_store._check_version(db)
            for idx, raw, arm, result in db.execute('SELECT s.id,s.payload,r.arm,r.payload FROM shadow_signals s '
                           'LEFT JOIN shadow_arm_results r ON r.signal_id=s.id AND r.updated_at<=? '
                           'WHERE s.decided_at<=? ORDER BY s.decided_at,s.id', (stamp(now),stamp(now))):
                try:
                    row=_load(raw)
                    _config(row)
                    if not rows or rows[-1]['id']!=idx:
                        rows.append(row)
                    if arm in SHADOW_ARMS:
                        value=_load(result)
                        # Do not publish a past-as-of snapshot from a path settled later.
                        if value.get('completed_at') and utcstamp(value['completed_at'])>now:
                            continue
                        by_arm[arm].append((row,value))
                except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                    corrupt+=1
    except (FileNotFoundError, sqlite3.Error, ValueError, OSError):
        return None
    start = None if window_days is None else now-timedelta(days=window_days)
    def visible(items):
        return items if start is None else [(s,v) for s,v in items if utcstamp(s['decided_at'])>=start]
    budget = _config(rows[0]).risk.budget_usd if rows else 500.
    accounts = {arm:_portfolio(by_arm[arm]) for arm in SHADOW_ARMS}
    baseline=visible(accounts[SHADOW_ARMS[0]][0])
    arms={}
    for arm in SHADOW_ARMS:
        one=visible(by_arm[arm])
        chosen,gates=accounts[arm]
        results=visible(chosen)
        arms[arm]=dict(single=_stats(one,budget),portfolio=_stats(results,budget),risk_vetoes=gates,
                       attribution=_attribution(baseline,results),observed_quotes=sum(v['quote_observed_at_arm_time'] for _,v in one),
                       confidence_band=_stats([(s,v) for s,v in one if .60<=min(s['ai_confidence'],s['asset_confidence'])<.68],budget))
    summary=dict(version=SHADOW_LEDGER_VERSION,fill_model=FILL_MODEL,disclosure=DISCLOSURE,strict_pit=False,
                 evidence='PROSPECTIVE_SIGNAL_BAR_PROXY',corrupt_rows=corrupt,signals=sum(start is None or utcstamp(s['decided_at'])>=start for s in rows),arms=arms)
    if persist and start is None:
        with shadow_store.lock(), shadow_store.connect(write=True) as db:
            for arm,value in arms.items():
                db.execute('INSERT INTO shadow_portfolio_snapshots VALUES (?,?,?,?) ON CONFLICT(arm) DO UPDATE '
                           'SET updated_at=excluded.updated_at,payload=excluded.payload WHERE updated_at<=excluded.updated_at',
                           (arm, SHADOW_LEDGER_VERSION,stamp(now),dump(value)))
    return summary
