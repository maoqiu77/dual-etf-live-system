"""Continuously ingest independently from model/market and execution work."""
from dataclasses import replace
from inspect import Parameter, signature
import json
import logging
from queue import Queue, Full
from datetime import datetime, timedelta, timezone
from pathlib import Path
import signal
import threading
import time
from uuid import uuid4

from ..calendar_utils import TZ_ET, is_nyse_trading_day
from .analyzer import analyze_event, watch
from .calendar_watcher import compute_polling_mode, in_monitor_window, load_schedule, refresh_release_calendar
from .config import load_ai_event_config, settings_override_path
from .storage import dump, stamp
from .paper_broker import PAPER_LOCK
from .scoreboard import make_watchlist_outcome,make_plan_veto_outcome,settle_signal_outcomes,build_scoreboard_summary
from .decision import build_trade_plan, assess_asset_price
from .shadow_sim import ShadowStore, build_shadow_signal, settle_shadow_signals, simulate_shadow_portfolios
from .config import resolve_ai_llm_config
from .web_search import run_premarket_web_search,run_intraday_web_search
from .etf_universe import CATALOG
from .models import EventCluster,RawEvent,AssetOpportunity,EventAnalysis,ImpactPath,utcstamp
from ..calendar_utils import get_execution_window
from .dedup_filter import cluster_from_dict, rth, validate_event_freshness
from .models import LatencyMetrics, MacroFilterResult, TradePlan, VerificationBundle
from .notifier_cards import build_radar_risk_card, build_radar_trend_change_card
from .radar_engine import (build_radar_prompt, call_radar_web_search, classify_market_session,
                           detect_alertable_changes, merge_radar_state, project_tech_snapshot, should_run_radar_scan)
from .tech_scanner import scan_watchlist_technicals
from .sources import AlpacaNewsStreamSource, _SEC_LIMITER
from .verifier import verify_event


def _call_build_trade_plan(fn,*args,diagnostics_out=None):
    if diagnostics_out is not None and any(p.name=='diagnostics_out' or p.kind==Parameter.VAR_KEYWORD
                                            for p in signature(fn).parameters.values()):
        return fn(*args,diagnostics_out=diagnostics_out)
    return fn(*args)


def utcnow():
    return datetime.now(timezone.utc)


def _analysis_from_dict(data):
    return EventAnalysis(**{**data,'paths':tuple(ImpactPath(**p) for p in data['paths']),
                            'assets':tuple(AssetOpportunity(**x) for x in data['assets'])})


class EventTradingOrchestrator:
    def __init__(self,store,cfg,secrets,registry,paper,*,market=None,executor=None,env='.env',mode='paper',alert=None,config_path=None,state_dir=None,shadow_store=None):
        self.store,self.cfg,self.secrets,self.registry,self.paper=store,cfg,secrets,registry,paper
        self.market,self.executor,self.env,self.mode=market,executor,env,mode
        self.notify=alert or (lambda *a:None)
        self.config_path=Path(config_path).resolve() if config_path else None
        self.state_dir=Path(state_dir).resolve() if state_dir is not None else store.path.parent.resolve()
        self._config_lock=threading.Lock()
        self._config_version=None
        self._schedule_file=cfg.monitor.schedule_file
        self._config_loaded=False
        self._observed=set()
        self._next_timing_check=None
        self.schedule=self._load_schedule(cfg)
        self.remote=()
        self.calendar_due=float('-inf')
        self.sec_limiter=_SEC_LIMITER
        self.wake,self.stop=threading.Event(),threading.Event()
        self._health_lock = threading.Lock()
        self._worker_health = {}
        self._entry_frozen_reason = None
        self._watchdog_stale_seconds = 30.0
        self._notified_keys = set()
        self._notice_queue = Queue(maxsize=128)
        self._daemon_running = False
        self.shadow = shadow_store if mode=='paper' else None
        if mode=='paper' and self.shadow is None:
            try:
                self.shadow = ShadowStore(store.path.with_name('ai_event_shadow.db'))
            except Exception as exc:
                logging.getLogger(__name__).warning('SHADOW_INIT_FAILED %s',type(exc).__name__)

    def _load_schedule(self,cfg):
        filename=cfg.monitor.schedule_file
        if filename and self.config_path:
            filename=self.config_path.parent / filename
        return load_schedule(filename)

    def _refresh_config(self):
        if self.config_path is None:
            return
        with self._config_lock:
            override = settings_override_path(self.state_dir)
            def file_version(path):
                try:
                    info=path.stat(follow_symlinks=False)
                except FileNotFoundError:
                    return None
                except (OSError,ValueError) as exc:
                    # Let the guarded load reject this version once. A repaired
                    # path will have a different signature and be retried.
                    return ('unavailable',type(exc).__name__,getattr(exc,'errno',None))
                return info.st_ino,info.st_mtime_ns,info.st_ctime_ns,info.st_size

            def schedule_version():
                path=self._schedule_file
                return file_version(self.config_path.parent/path) if path else None
            version=(file_version(self.config_path),file_version(override),schedule_version())
            if version==self._config_version:
                return
            try:
                cfg=load_ai_event_config(self.config_path,state_dir=self.state_dir)
                self._schedule_file=cfg.monitor.schedule_file
                version=(*version[:2],schedule_version())
                schedule=self._load_schedule(cfg)
            except (ValueError,OSError,KeyError,TypeError,OverflowError,RecursionError) as exc:
                self._config_version=version
                self.store.audit('CONFIG_RELOAD_REJECTED',{'type':type(exc).__name__})
                return
            self._config_version=version
            self.cfg,self.schedule=cfg,schedule
            if self.paper:
                self.paper.cfg,self.paper.risk.cfg=cfg,cfg
            if self.executor:
                self.executor.cfg=cfg
            self.registry.filter_cfg=cfg.filter
            if self._config_loaded:
                self.store.audit('CONFIG_RELOADED',{'has_overrides':version[1] is not None})
            self._config_loaded=True

    def _monitoring(self,now):
        return not self.cfg.monitor.trading_day_only or in_monitor_window(now,self.cfg.monitor)

    def _record_observation(self,now):
        date=now.astimezone(TZ_ET).date()
        if self.mode!='paper' or not is_nyse_trading_day(date) or not in_monitor_window(now,self.cfg.monitor):
            return
        key=f'paper-observation:{date}'
        with self._config_lock:
            if key not in self._observed:
                with self.store.connect(write=True) as db:
                    db.execute('INSERT OR REPLACE INTO daily_risk_state VALUES (?,?)',
                               (key,dump({'observed':True,'last_seen':stamp(now)})))
                self._observed={key}

    def collect(self, now, registry=None):
        self._refresh_config()
        mode,seconds,event=compute_polling_mode(now,(*self.schedule,*self.remote),self.cfg.monitor)
        if mode=='SLEEP':
            return 0
        registry=registry or self.registry
        registry.filter_cfg=self.cfg.filter
        added=registry.collect(now,mode,seconds,event)
        self._record_observation(now)
        if added:
            self.wake.set()
        return added

    def update_calendar(self,now):
        self._refresh_config()
        if not self._monitoring(now):
            return
        if time.monotonic()>=self.calendar_due:
            try:
                blocked=set(self.store.flag('blocked_calendars',[]))
                events,errors=refresh_release_calendar(self.secrets,now,blocked=blocked)
                blocked.update(e.removesuffix('_ACCESS_BLOCKED') for e in errors if e.endswith('_ACCESS_BLOCKED'))
                if blocked:
                    self.store.set_flag('blocked_calendars',sorted(blocked))
                self.remote=tuple(events)+self.store.upcoming_scheduled_releases(now)
                if errors:
                    self.store.audit('CALENDAR_SOURCE_UNAVAILABLE',{'sources':errors})
            finally:
                self.calendar_due=time.monotonic()+3600

    def _entries_frozen(self):
        with self._health_lock:
            last = self._worker_health.get('EXIT_WATCHDOG',{}).get('last_ok_mono')
            return bool(self._entry_frozen_reason or (self._daemon_running and
                        (last is None or time.monotonic()-last>self._watchdog_stale_seconds)))

    def _freeze_entries(self,reason):
        with self._health_lock:
            changed = self._entry_frozen_reason!=reason
            self._entry_frozen_reason = reason
        if changed:
            logging.getLogger(__name__).error('%s',reason)
            self._notify_once(reason,'watchdog')

    def _notify_once(self,code,event_id):
        if self._daemon_running:
            try:
                self._notice_queue.put_nowait((code,event_id))
            except Full:
                logging.getLogger(__name__).warning('AI_NOTICE_QUEUE_FULL')
            return
        self._deliver_notice(code,event_id)

    def _deliver_notice(self,code,event_id):
        key = code,event_id
        with self._health_lock:
            if key in self._notified_keys:
                return
            self._notified_keys.add(key)
        notice = dict(code=code,event_id=event_id)
        try:
            if not code.startswith('EXIT_WATCHDOG_'):
                with self.store.connect() as db:
                    if db.execute("SELECT 1 FROM audit_logs WHERE kind='NOTIFICATION_SENT' AND json_extract(payload,'$.code')=? AND json_extract(payload,'$.event_id')=? LIMIT 1",key).fetchone():
                        return
            self.notify(code,event_id)
        except Exception as exc:
            self.store.safe_audit('NOTIFY_FAILED',dict(notice,type=type(exc).__name__))
        else:
            self.store.safe_audit('NOTIFICATION_SENT',notice)

    def check_exits(self,now):
        live_error = paper_error = None
        if self.mode=='live' and self.executor:
            try:
                self.executor.reconcile_live_positions(now)
            except Exception as exc:
                live_error = exc
        notes = []
        try:
            if self.market and self.paper and (self._monitoring(now) or rth(now)):
                self.paper.reconcile_open_positions(self.market.quote,now,
                    clock=utcnow if self._daemon_running else None,notifications_out=notes)
        except Exception as exc:
            paper_error = exc
        finally:
            for note in notes:
                self._notify_once(*note)
        if live_error:
            logging.getLogger(__name__).error('LIVE_RECONCILE_ERROR %s',type(live_error).__name__)
        if paper_error:
            logging.getLogger(__name__).error('PAPER_RECONCILE_ERROR %s',type(paper_error).__name__)
        if live_error or paper_error:
            raise live_error or paper_error

    def _reserve(self,now,run_id,kind,symbols=()):
        ws = self.cfg.web_search
        with self.store.lock('ai_event_quota.lock'):
            usage = self.store.web_search_quota_usage(now)
            if usage['day_count']>=ws.calls_per_day or usage['hour_count']>=ws.calls_per_hour:
                return False
            if symbols and self.store.recent_ticker_web_search(symbols,now-timedelta(minutes=ws.ticker_cooldown_minutes)):
                return False
            self.store.audit('WEB_SEARCH_ATTEMPT',dict(symbols=symbols,run_id=run_id),now)
            self.store.record_briefing_run(run_id,kind,usage['session_date'],'RUNNING',{},now)
            return True

    @staticmethod
    def _report(r,day):
        return dict(status=r.status,session_date=day,http=r.http,model=r.model,search_evidence=r.search_evidence,
                    latency_ms=r.latency_ms,matched_citations=len(r.matched_citations),usage=r.usage,error=r.error)

    def _sync_watchlist(self,items,kind,event_id,now,*,legacy_would_stall=False,allow_position_actions=True,clock=None):
        from contextlib import nullcontext
        ws = self.cfg.web_search
        with self.store.connect() as db:
            positions = self.store._payloads(db,"SELECT payload FROM positions WHERE mode='paper' AND state='OPEN'")
        active = {x['underlying']:x for x in positions}
        items = [x for x in items if x.get('event_time') and utcstamp(x['event_time'])<=now]
        market_inputs,notes = {},[]
        evaluated_at = max(now,clock()) if clock else now
        if allow_position_actions and self.paper and rth(evaluated_at):
            for item in items:
                sym,side = item['underlying'],item['direction']
                p = active.get(sym)
                if sym not in CATALOG or side=='WATCH':
                    continue
                needs_price = p and (('LONG' if p['leverage']>0 else 'SHORT')!=side or p.get('reversal_exit_pending'))
                if not needs_price:
                    continue
                divergence,quote = True,None
                if self.market:
                    try:
                        price,_,failure = assess_asset_price(sym,side,utcstamp(item['event_time']),self.market.quote,
                            self.market.bars,self.cfg,evaluated_at,premarket=kind=='PREMARKET')
                        divergence = bool(failure or not price or price.divergence or price.status=='INSUFFICIENT_DATA')
                        if not divergence and ws.reversal_policy=='close_only' and item['confidence']>=ws.reversal_min_confidence:
                            q = self.paper._fetch_quotes({p['ticker']},self.market.quote,2).get(p['ticker'])
                            quote = (p['event_id'],p['ticker'],q)
                    except Exception:
                        divergence = True
                market_inputs[sym] = divergence,quote
        with (self.store.lock(PAPER_LOCK,timeout=1) if self.paper else nullcontext()), self.store.connect(write=True) as db:
            current = max(now,clock()) if clock else now
            if kind=='INTRADAY':
                from .dedup_filter import validate_publication_freshness
                items = [x for x in items if rth(current) and
                         validate_publication_freshness(utcstamp(x['event_time']),current,self.cfg.filter)[0]=='FRESH']
            def on_update(item,version):
                sym = item['underlying']
                if not allow_position_actions or not self.paper or sym not in CATALOG:
                    return 'NONE'
                divergence,quote = market_inputs.get(sym,(rth(current),None))
                # An order can have filled during market I/O; don't arm a newly opened
                # position using a different position's inputs. Working orders need no quote.
                if sym not in market_inputs:
                    opened = db.execute("SELECT 1 FROM positions WHERE mode='paper' AND state='OPEN' AND json_extract(payload,'$.underlying')=?",(sym,)).fetchone()
                    divergence = bool(opened and rth(current))
                return self.paper.handle_thesis_change(sym,item['direction'],item['confidence'],policy=ws.reversal_policy,
                    min_confidence=ws.reversal_min_confidence,now=current,divergence=divergence,trigger_version=version,
                    db=db,prefetched_quote=quote,use_prefetched=True,notifications_out=notes)

            prior = {k:json.loads(v) for k,v in db.execute('SELECT underlying,payload FROM watchlist_pool')}
            items = [x for x in items if not prior.get(x['underlying'],{}).get('updated_at') or
                     now>=utcstamp(prior[x['underlying']]['updated_at'])]
            outcomes = [make_watchlist_outcome(x,trigger_kind=kind,trigger_event_id=event_id,recorded_at=current,
                        legacy_would_stall=legacy_would_stall,from_direction=prior.get(x['underlying'],{}).get('direction','NONE'),
                        event_kind=x.get('kind') or 'other',cfg=self.cfg) for x in items]
            changes = self.store.apply_watchlist_updates(items,trigger_kind=kind,trigger_event_id=event_id,
                        now=now,position_actions=on_update,db=db,outcomes=outcomes)
        for note in notes:
            self._notify_once(*note)
        return changes

    def score_signals(self,clock=utcnow):
        if self.mode!='paper':
            return {}
        with self.store.lock('ai_event_score.lock'):
            self.store.backfill_watchlist_outcomes()
            with self.store.connect() as db:
                pending = db.execute('SELECT count(*) FROM signal_outcomes WHERE settled_t3=0').fetchone()[0]
            stats = {}
            if not self.market:
                status,settled,scanned,skipped,reason = 'NO_MARKET_DATA',0,0,pending,'MARKET_CLIENT_UNAVAILABLE'
            else:
                settled = settle_signal_outcomes(self.store,self.market,clock(),cfg=self.cfg,
                    forbidden=self.paper.risk_forbidden if self.paper else (),stats_out=stats)
                scanned,skipped = stats['scanned'],stats['skipped_missing_data']
                status,reason = ('COMPLETED' if scanned else 'NO_DUE_SAMPLES'),('MISSING_MARKET_BARS' if skipped else '')
            if self.shadow is not None and self.market:
                try:
                    as_of = clock()
                    settle_shadow_signals(self.shadow,self.market,as_of,forbidden=self.paper.risk_forbidden if self.paper else ())
                    simulate_shadow_portfolios(self.shadow,now=as_of)
                except Exception as exc:
                    logging.getLogger(__name__).warning('SHADOW_SETTLEMENT_FAILED %s',type(exc).__name__)
            return dict(status=status,ok=bool(self.market),settled=settled,pending=pending,scanned=scanned,skipped=skipped,
                        skip_reason=reason,summary=build_scoreboard_summary(self.store.all_signal_outcomes(-1))['summary'])

    def _capture_shadow(self,cluster,verified,analysis,plan,verified_at,facts,dispatch):
        if self.shadow is None:
            return
        try:
            row = build_shadow_signal(cluster,verified,analysis,plan,self.cfg,verified_at=verified_at,diagnostics=facts,
                forbidden=self.paper.risk_forbidden if self.paper else (),risk_veto_reason=dispatch.get('reason'))
            if row is not None:
                self.shadow.record_signal(row)
        except Exception as exc:
            logging.getLogger(__name__).warning('SHADOW_CAPTURE_FAILED %s',type(exc).__name__)

    def _track_plan(self,c,p):
        if self.mode!='paper' or not p.underlying or p.direction not in ('LONG','SHORT'):
            return
        pool = c.kind=='premarket_pool'
        kind = 'PREMARKET' if pool else 'INTRADAY'
        key = f'sig:{kind}:{c.id}:{p.underlying}'
        if pool:
            key = 'sig:PREMARKET:'+c.evidence[0].external_id+':'+p.underlying
        veto = p.reason in ('PRICED_IN','EVENT_PRICE_DIVERGENCE','WEB_SEARCH_STALE_EVENT',
                            'RR_BELOW_MINIMUM','RISK_REWARD_OR_LEVELS_VETO')
        with self.store.connect(write=True) as db:
            self.store.mark_outcome(db,key,dict(plan_action=p.action,veto_reason=p.reason if veto else ''))
            if veto:
                self.store.insert_outcome(db,make_plan_veto_outcome(c,p.underlying,p.direction,p.reason,p.created_at,source_kind=kind))

    def _defer_pool(self,x,day,now,model,run_id):
        sym = x['underlying']
        if (sym not in CATALOG or x['direction']=='WATCH' or x['confidence']<self.cfg.analysis.min_confidence
                or not x.get('source_url') or not x.get('verified_citation')
                or not x.get('event_time') or utcstamp(x['event_time'])>now):
            return
        key = f'premarket:{day}:{sym}'
        e = RawEvent('web-search-premarket',x['source_org'],'research',run_id,x['event_title'],x['source_url'],
                     utcstamp(x['event_time']),now,symbols=(sym,))
        c = EventCluster(key,now,e.title,'premarket_pool',(sym,),90,'DEFERRED',(e,),first_published_at=e.published_at)
        v = VerificationBundle((dict(id='W1',title=e.title,origin=e.origin,url=e.url,published_at=x['event_time']),),
                               x['confidence'],True,'WEB_SEARCH_VERIFIED')
        asset = AssetOpportunity(sym,x['direction'],x['strength'],x['confidence'],x['hold_days'],x['rationale'])
        a = EventAnalysis(e.title,asset.direction,asset.confidence,(ImpactPath(asset.rationale,('W1',)),),
                          (asset,),tuple(x['risks']),model,x['pricing_hypothesis'])
        self.store.save_decision(c,v,a,TradePlan(key,now,reason='WAIT_FOR_RTH'),LatencyMetrics(),state='DEFERRED',upsert_cluster=True,market={'verified_at':stamp(now)} if self.shadow else None)

    def run_premarket_briefing(self,clock=utcnow,*,force=False,apply_actions=False):
        self._refresh_config()
        ws = self.cfg.web_search
        start = clock()
        et = start.astimezone(TZ_ET)
        day = et.date().isoformat()
        scheduled = ws.premarket_enabled and is_nyse_trading_day(et.date()) and ws.premarket_time_et<=et.strftime('%H:%M')<='09:20'
        if self.mode!='paper' or not ws.enabled or not (scheduled or force):
            return dict(status='SKIPPED')
        scheduled = scheduled and not force
        kind = 'premarket' if scheduled else 'premarket_manual'
        with self.store.lock('ai_event_briefing.lock'):
            runs = self.store.briefing_attempts(kind,day)
            if not force and (len(runs)>=2 or any(r['status']=='COMPLETED' for r in runs) or
                              runs and start-utcstamp(runs[0]['at'])<timedelta(minutes=5)):
                return dict(status='SKIPPED')
            key = f'{kind}:{day}:{len(runs)+1}'
            if not self._reserve(start,key,kind):
                return dict(status='QUOTA')
            r = run_premarket_web_search(start,self.env,self.secrets,ws)
            report = self._report(r,day)
            now = clock()
            if r.ok and r.search_evidence:
                if scheduled:
                    for bucket,items in [('RECENT',r.recent_events),('UPCOMING',r.upcoming_events)]:
                        self.store.upsert_catalysts(items,bucket=bucket,session_date=day,now=now)
                    self.remote = tuple(dict.fromkeys((*self.remote,*self.store.upcoming_scheduled_releases(now))))
                kinds = {(e['title'],e['event_time']):e['kind'] for e in r.recent_events}
                items = [dict(x,kind=kinds.get((x['event_title'],x['event_time']),'other')) for x in r.watchlist]
                changes = []
                if (scheduled and now.astimezone(TZ_ET).date()==et.date() and now<get_execution_window(et.date()).market_open_utc):
                    changes = self._sync_watchlist(items,'PREMARKET',key,now,clock=clock)
                    for x in items:
                        self._defer_pool(x,day,now,r.model,key)
                elif force and apply_actions and rth(now):
                    changes = self._sync_watchlist(items,'MANUAL_SCAN',key,now,clock=clock)
                elif force:
                    report.update(research_watchlist=items,research_recent=list(r.recent_events),research_upcoming=list(r.upcoming_events))
                report.update(recent_count=len(r.recent_events),upcoming_count=len(r.upcoming_events),
                              watchlist_count=len(r.watchlist),transitions_count=len(changes))
            self.store.record_briefing_run(key,kind,day,r.status,report,start)
            return report

    def _can_intraday_web_search(self,cluster,now):
        ws = self.cfg.web_search
        return (self.mode=='paper' and ws.enabled and ws.intraday_enabled and rth(now) and not cluster.parent_id
                and cluster.score>=ws.intraday_min_score and resolve_ai_llm_config(self.env,self.secrets).enabled
                and self._reserve(now,'intraday:'+cluster.id,'intraday_web_search',cluster.subjects))

    def _process(self,cluster,clock):
        started=time.monotonic()
        now=clock()
        from .dedup_filter import cluster_first_published_at,validate_publication_freshness
        pending = self.store.get_pending_web_result(cluster.id)
        fresh=[(e,ms) for e in cluster.evidence if (res:=validate_event_freshness(e,now,self.cfg.filter))[0]=='FRESH' for ms in [res[1]]]
        publication = cluster_first_published_at(cluster)
        if not pending and (not fresh or validate_publication_freshness(publication,now,self.cfg.filter)[0]!='FRESH'):
            p=TradePlan(cluster.id,now,reason='EVENT_EXPIRED_OR_UNKNOWN_TIME')
            self.store.save_decision(cluster,VerificationBundle((),0.,False,'EXPIRED'),watch('EXPIRED'),p,LatencyMetrics(),state='EXPIRED')
            return p
        result = None
        verified_at = None
        after_verify = time.monotonic()
        if not pending:
            verified=verify_event(cluster,now,self.cfg.filter,sec_user_agent=self.secrets.sec_edgar_user_agent,sec_limiter=self.sec_limiter)
            after_verify=time.monotonic()
            now=clock()
            verified_at = now
            if self._can_intraday_web_search(cluster,now):
                day = now.astimezone(TZ_ET).date().isoformat()
                web = run_intraday_web_search(cluster,verified.evidence,now,self.env,self.secrets,self.cfg.web_search)
                now=clock()
                with self.store.connect(write=True) as db:
                    if web.ok and web.search_evidence and web.first_published_at and web.verification.verified:
                        pending = dict(published_at=web.first_published_at.isoformat(),verification=web.verification.to_dict(),
                                       analysis=web.analysis.to_dict(),items=web.all_assets,catalyst=web.catalyst_event,
                                       initial_verified=verified.verified,completed_at=stamp(now),day=day,
                                       future_at_completion=web.first_published_at>now)
                        self.store.write_pending_web_result(db,cluster.id,pending,at=now)
                    elif not verified.verified or web.error=='WEB_SEARCH_UNVERIFIED':
                        verified = VerificationBundle((),0.,False,web.error or 'WEB_SEARCH_NO_EVIDENCE')
                    self.store.record_briefing_run('intraday:'+cluster.id,'intraday_web_search',day,web.status,self._report(web,day),now,db=db)
        if pending:
            verified_at = utcstamp(pending['completed_at'])
            verified = VerificationBundle(**pending['verification'])
            result = _analysis_from_dict(pending['analysis'])
            pub = utcstamp(pending['published_at'])
            # A later claimed release cannot extend a window already fixed by the feed.
            first = min(pub,publication) if publication else pub
            if (pending.get('future_at_completion') or pub>now or not rth(now) or
                    validate_publication_freshness(first,now,self.cfg.filter)[0]!='FRESH'):
                p = TradePlan(cluster.id,now,reason='WEB_SEARCH_STALE_EVENT')
                self.store.save_decision(cluster,verified,watch(p.reason),p,LatencyMetrics(),state='EXPIRED')
                self.store.mark_pending_web_result(cluster.id,'EXPIRED',now)
                return p
            cluster = replace(cluster,first_published_at=first)
            self.store.upsert_catalysts([pending['catalyst']],bucket='INTRADAY',session_date=pending['day'],now=now)
            if result.stance in ('LONG','SHORT') and result.paths and min(result.confidence,verified.confidence)>=self.cfg.analysis.min_confidence:
                items = [dict(x,kind=cluster.kind,event_time=first.isoformat(),confidence=min(x['confidence'],result.confidence))
                         for x in pending['items'] if x['direction']==result.stance and x['confidence']>=self.cfg.analysis.min_confidence]
                self._sync_watchlist(items,'INTRADAY',cluster.id,utcstamp(pending['completed_at']),
                                     legacy_would_stall=not pending['initial_verified'],clock=clock)
        if not verified.verified:
            p=TradePlan(cluster.id,clock(),reason=verified.reason)
            self.store.save_decision(cluster,verified,watch(verified.reason),p,
                LatencyMetrics(verification_ms=round((after_verify-started)*1000)),state='AWAITING_EVIDENCE')
            return p
        if not self._monitoring(now):
            return None
        if result is None:
            if self.store.recent_count('MODEL_ATTEMPT',now-timedelta(hours=1))>=self.cfg.analysis.calls_per_hour:
                return None
            self.store.audit('MODEL_ATTEMPT',{'event_id':cluster.id},now)
            result=analyze_event(cluster,verified,self.env,self.secrets)
        after_ai=time.monotonic()
        now=clock()
        current = self.store.current_watchlist_map()
        facts = {}
        if self.market and rth(now) and result.stance!='WATCH':
            try:
                macro=self.market.macro_filter(now)
                now=clock()  # Macro cache warm-up may take time; don't decide using an old clock.
                p=_call_build_trade_plan(build_trade_plan,cluster,result,verified,macro,self.market.quote,self.market.bars,
                                   self.cfg,self.paper.risk_forbidden,now,diagnostics_out=facts if self.shadow else None)
            except Exception:
                p=TradePlan(cluster.id,clock(),reason='MARKET_INPUT_UNAVAILABLE')
        else:
            why=('WAIT_FOR_RTH' if result.stance!='WATCH' and not rth(now) else
                  'MARKET_DATA_NOT_CONFIGURED' if not self.market and result.stance!='WATCH' else 'ANALYSIS_WATCH')
            p=TradePlan(cluster.id,now,reason=why)
        realtime_fresh=[(e,ms) for e,ms in fresh if e.ingest_kind not in ('bootstrap','backlog')]
        sample_fresh=realtime_fresh or fresh
        publication=cluster_first_published_at(cluster)
        elapsed=round(max(0,(clock()-publication).total_seconds())*1000) if publication else None
        latency=LatencyMetrics(min((ms for _,ms in sample_fresh),default=None),round((after_verify-started)*1000),
                               round((after_ai-after_verify)*1000),elapsed,backlog=not realtime_fresh)
        dispatch = {}
        p=self._submit_current(p,cluster,current,clock(),dispatch_out=dispatch)
        self.store.save_decision(cluster,verified,result,p,latency,upsert_cluster=bool(pending),
            market={'verified_at':stamp(verified_at)} if self.shadow and verified_at is not None else None,state='DEFERRED' if p.reason in ('WAIT_FOR_RTH','WAIT_FOR_ENTRY_TIMING') else 'ANALYZED')
        self._track_plan(cluster,p)
        self._capture_shadow(cluster,verified,result,p,verified_at,facts,dispatch)
        if pending:
            self.store.mark_pending_web_result(cluster.id,'APPLIED',clock())
        return p

    def _submit_current(self,p,cluster,current,now,*,dispatch_out=None):
        from .decision import publication_is_fresh
        if p.action!='BUY':
            return p
        if not publication_is_fresh(cluster,now,self.cfg):
            return replace(p,action='WATCH',reason='EVENT_EXPIRED_OR_UNKNOWN_TIME')
        prior = current.get(p.underlying)
        expected = int(prior.get('version',0)) if prior else -1
        code = self._dispatch(p,now,expected_watchlist_version=expected)
        if dispatch_out is not None and code != 'WORKING':
            dispatch_out['reason'] = code
        if code in ('THESIS_SUPERSEDED','WATCHDOG_FROZEN'):
            return replace(p,action='WATCH',reason=code)
        return p

    def _dispatch(self,p,now,*,expected_watchlist_version=None):
        if p.action=='BUY':
            try:
                if self._entries_frozen():
                    code='WATCHDOG_FROZEN'
                elif self.mode=='paper':
                    code=self.paper.submit(p,now,expected_watchlist_version=expected_watchlist_version)
                else:
                    code=self.executor.execute_trade_plan(p,now,mode=self.mode)
            except Exception as exc:
                code='ENTRY_GUARDED_OR_UNAVAILABLE'
                self.store.safe_audit('ENTRY_EXCEPTION',{'type':type(exc).__name__,'event_id':p.event_id})
            self.store.safe_audit('ENTRY_DECISION',{'event_id':p.event_id,'reason':code},now)
            return code

    def analyze_pending(self,clock=utcnow,limit=8):
        # Source batches can keep arriving while this worker owns the analysis lock.
        self.wake.clear()
        self._refresh_config()
        if not self._monitoring(clock()):
            return []
        with self.store.lock_analysis():
            self._review_open(clock)
            results=[]
            for raw in self.store.pending()[:limit]:
                if not self._monitoring(clock()):
                    break
                p=self._process(cluster_from_dict(raw),clock)
                if p is None:
                    break
                results.append(p)
            return results

    def _review_open(self,clock):
        try:
            with self.store.lock('ai_event_eval.lock'):
                self._evaluate_deferred(clock)
        except BlockingIOError:
            return

    def _evaluate_deferred(self,clock):
        now=clock()
        if not rth(now) or (self._next_timing_check and now<self._next_timing_check):
            return
        self._next_timing_check=now+timedelta(seconds=15)
        with self.store.connect() as db:
            rows=db.execute("SELECT c.payload,a.payload FROM event_clusters c JOIN event_analyses a USING(id) WHERE c.state='DEFERRED' LIMIT 30").fetchall()
        from .decision import publication_is_fresh
        for raw,info in rows:
            c=cluster_from_dict(json.loads(raw))
            d=json.loads(info)
            v=VerificationBundle(**d['verification'])
            verified_at = (d.get('market') or {}).get('verified_at')
            facts = {}
            a=_analysis_from_dict(d['analysis'])
            pool = c.kind=='premarket_pool'
            if pool and now<get_execution_window(now.astimezone(TZ_ET).date()).market_open_utc+timedelta(minutes=5):
                continue
            if v.reason=='WEB_SEARCH_VERIFIED' and self.mode!='paper':
                continue
            current = self.store.current_watchlist_map()
            origin_id = c.evidence[0].external_id if pool else c.id
            if any(x.underlying in current and utcstamp(current[x.underlying]['updated_at'])>=c.first_seen
                   and (current[x.underlying]['direction']!=x.direction or
                        (v.reason=='WEB_SEARCH_VERIFIED' and current[x.underlying].get('trigger_event_id')!=origin_id))
                   for x in a.assets):
                p=TradePlan(c.id,now,reason='THESIS_SUPERSEDED')
            elif not self.market:
                p=TradePlan(c.id,now,reason='MARKET_DATA_NOT_CONFIGURED')
            else:
                try:
                    still_fresh=publication_is_fresh(c,now,self.cfg)
                    macro=self.market.macro_filter(now) if still_fresh else MacroFilterResult('DATA_UNAVAILABLE')
                    p=_call_build_trade_plan(build_trade_plan,c,a,v,macro,self.market.quote,self.market.bars,self.cfg,self.paper.risk_forbidden,clock(),
                                       diagnostics_out=facts if self.shadow else None)
                except Exception:
                    p=TradePlan(c.id,clock(),reason='MARKET_INPUT_UNAVAILABLE')
            latency=LatencyMetrics(**d['latency'])
            dispatch = {}
            p=self._submit_current(p,c,current,clock(),dispatch_out=dispatch)
            self.store.save_decision(c,v,a,p,latency,market=d.get('market'),state='DEFERRED' if p.reason=='WAIT_FOR_ENTRY_TIMING' else 'ANALYZED')
            self._track_plan(c,p)
            self._capture_shadow(c,v,a,p,verified_at,facts,dispatch)

    def run_once(self,now=None):
        clock=(lambda: now) if now else utcnow
        self.update_calendar(clock())
        n=self.collect(clock())
        self.check_exits(clock())
        return dict(ingested=n,decisions=[p.to_dict() for p in self.analyze_pending(clock)])

    def run_daemon(self):
        self._daemon_running = True
        self._entry_frozen_reason = 'EXIT_WATCHDOG_STARTING'
        started = time.monotonic()

        def task(label,fn,interval):
            while not self.stop.is_set():
                with self._health_lock:
                    health = self._worker_health.setdefault(label,{})
                    health['last_started_mono'] = time.monotonic()
                try:
                    fn()
                    if label=='EXIT_WATCHDOG':
                        with self._health_lock:
                            reason = self._entry_frozen_reason
                        if reason and self.store.flag('watchdog_frozen',False):
                            self.store.set_flag('watchdog_frozen',False)
                    with self._health_lock:
                        health.update(last_ok_mono=time.monotonic(),consecutive_errors=0)
                        recovered = label=='EXIT_WATCHDOG' and self._entry_frozen_reason
                        if recovered:
                            self._entry_frozen_reason = None
                            self._notified_keys = {k for k in self._notified_keys if k[1]!='watchdog'}
                    if recovered:
                        self.store.safe_audit('EXIT_WATCHDOG_RECOVERED',{})
                except Exception as exc:
                    with self._health_lock:
                        health['consecutive_errors'] = health.get('consecutive_errors',0)+1
                    if label=='EXIT_WATCHDOG':
                        self._freeze_entries('EXIT_WATCHDOG_UNHEALTHY')
                    self.store.safe_audit(label,{'type':type(exc).__name__})
                    if label=='EXIT_WATCHDOG':
                        try:
                            self.store.set_flag('watchdog_frozen',True)
                        except Exception:
                            pass
                (self.wake.wait if label=='ANALYSIS_WORKER' else self.stop.wait)(interval)

        def notifications():
            from queue import Empty
            while not self.stop.is_set():
                try:
                    note = self._notice_queue.get(timeout=.5)
                except Empty:
                    continue
                self._deliver_notice(*note)

        threads=[]
        watched={}
        restarts=[]
        workers=[('SCOREBOARD_WORKER',self.score_signals,1800),('BRIEFING_WORKER',self.run_premarket_briefing,30),('PLAN_EVAL_WORKER',lambda:self._review_open(utcnow),15),
                 ('ANALYSIS_WORKER',self.analyze_pending,5),('EXIT_WATCHDOG',lambda:self.check_exits(utcnow()),5),
                 ('CALENDAR_WORKER',lambda:self.update_calendar(utcnow()),30)]
        # A blocked RSS origin must not prevent a timely fetch from another origin.
        for source in self.registry.sources:
            registry=type(self.registry)((source,),self.store,self.cfg.filter)
            workers.append(('SOURCE_WORKER',lambda r=registry:self.collect(utcnow(),r),1))
        for label,fn,interval in workers:
            thread = threading.Thread(target=task,args=(label,fn,interval),name=label,daemon=True)
            threads.append(thread)
            watched[thread] = (label,fn,interval)
        threads.append(threading.Thread(target=notifications,name='AI_NOTIFICATIONS',daemon=True))
        for source in self.registry.sources:
            if isinstance(source,AlpacaNewsStreamSource):
                def push(e):
                    n=self.registry.persist('alpaca-ws',(e,),{},utcnow(),realtime_stream=True)
                    if n:
                        self.wake.set()
                def stream_health(value):
                    try:
                        self.store.safe_audit('STREAM_HEALTH',{'status':value})
                        with self.store.connect(write=True) as db:
                            payload=next(iter(self.store._payloads(db,'SELECT payload FROM source_cursors WHERE id=?',('alpaca-ws',))),{})
                            payload.update(last_error=None if value=='CONNECTED' else value)
                            if value=='CONNECTED':
                                payload['last_ok']=stamp()
                            db.execute('INSERT OR REPLACE INTO source_cursors VALUES(?,?)',('alpaca-ws',dump(payload)))
                    except Exception as exc:
                        self.store.safe_audit('STREAM_HEALTH_ERROR',{'type':type(exc).__name__})
                def window_open():
                    self._refresh_config()
                    return self._monitoring(utcnow())
                threads.append(threading.Thread(target=source.listen,args=(push,self.stop,stream_health),
                                                kwargs={'window_open':window_open},daemon=True))
        for signum in (signal.SIGINT,signal.SIGTERM):
            signal.signal(signum,lambda *_:(self.stop.set(),self.wake.set()))
        for thread in threads:
            thread.start()
        try:
            dead_reported = set()
            while not self.stop.wait(1):
                now = time.monotonic()
                for thread,(label,fn,interval) in list(watched.items()):
                    if not thread.is_alive():
                        if label!='EXIT_WATCHDOG':
                            if thread not in dead_reported:
                                logging.getLogger(__name__).error('AI_WORKER_DEAD %s',label)
                                dead_reported.add(thread)
                            continue
                        self._freeze_entries('EXIT_WATCHDOG_DEAD')
                        restarts = [at for at in restarts if now-at<300]
                        if len(restarts)>=5:
                            raise RuntimeError('EXIT_WATCHDOG_UNRECOVERABLE')
                        restarts.append(now)
                        with self._health_lock:
                            self._worker_health[label] = {}
                        started=now
                        replacement=threading.Thread(target=task,args=(label,fn,interval),name=label,daemon=True)
                        del watched[thread]
                        watched[replacement]=(label,fn,interval)
                        threads.append(replacement)
                        replacement.start()
                    elif label=='EXIT_WATCHDOG':
                        with self._health_lock:
                            last = self._worker_health.get(label,{}).get('last_ok_mono',started)
                        if now-last>self._watchdog_stale_seconds:
                            self._freeze_entries('EXIT_WATCHDOG_STALE')
        finally:
            self.stop.set()
            self.wake.set()
            for t in threads:
                t.join(timeout=10)


RADAR_TECH_LOCK = 'ai_event_radar_tech.lock'
RADAR_AI_LOCK = 'ai_event_radar_ai.lock'
_TREND_KEYS = ('added_bull', 'added_bear', 'exited_bull', 'exited_bear')
_RADAR_ERRORS = frozenset({'AI_NOT_CONFIGURED', 'RATE_LIMITED', 'ACCESS_BLOCKED', 'HTTP_ERROR',
                           'WEB_SEARCH_OUTPUT_REJECTED', 'WEB_SEARCH_NO_EVIDENCE', 'WEB_SEARCH_UNAVAILABLE'})
_RELOAD_ERRORS = (ValueError, OSError, TypeError, KeyError, OverflowError, RecursionError)


class RadarMonitor:
    """Two read-only workers; locks also cover manual calls from separate processes."""

    def __init__(self, store, cfg, secrets, *, env='.env', config_path=None, state_dir=None,
                 market_client_factory=None, notify=None, clock=utcnow, offline=False):
        self.store, self.cfg, self.secrets = store, cfg, secrets
        self.env = env
        self.config_path = Path(config_path) if config_path is not None else None
        self.state_dir = Path(state_dir) if state_dir is not None else store.path.parent
        self.market_client_factory, self.notify = market_client_factory, notify
        self.clock, self.offline = clock, offline
        self.stop = threading.Event()
        self._tech_ready = threading.Event()
        self._config_lock = threading.Lock()
        self._config_version = None
        self._calendar_version = None
        self._client = None
        self._schedule_file = cfg.monitor.schedule_file
        self.schedule = ()
        self._refresh_config()

    @staticmethod
    def _version(path):
        if path is None:
            return None
        try:
            info = path.stat(follow_symlinks=False)
            return info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size
        except OSError as exc:
            return type(exc).__name__, exc.errno

    def _schedule_path(self):
        if not self._schedule_file:
            return None
        return (self.config_path.parent if self.config_path is not None else Path.cwd()) / self._schedule_file

    def _refresh_config(self):
        with self._config_lock:
            config_paths = (self.config_path, settings_override_path(self.state_dir) if self.config_path else None)
            version = tuple(map(self._version, config_paths))
            if self.config_path is not None and version != self._config_version:
                try:
                    self.cfg = load_ai_event_config(self.config_path, state_dir=self.state_dir)
                except _RELOAD_ERRORS as exc:
                    self.store.safe_audit('RADAR_CONFIG_RELOAD_REJECTED', {'type': type(exc).__name__})
                else:
                    if self._config_version is not None:
                        self.store.safe_audit('RADAR_CONFIG_RELOADED', {})
                self._config_version = version
            self._schedule_file = self.cfg.monitor.schedule_file
            path = self._schedule_path()
            calendar_version = (path, self._version(path))
            if calendar_version != self._calendar_version:
                try:
                    # Only sourced official releases can trigger a burst. No remote
                    # calendar poller or model-supplied URL is used by this worker.
                    self.schedule = tuple(row for row in load_schedule(path) if row.source_url)
                except _RELOAD_ERRORS as exc:
                    self.store.safe_audit('RADAR_CALENDAR_RELOAD_REJECTED', {'type': type(exc).__name__})
                self._calendar_version = calendar_version
            return self.cfg, self.schedule

    @staticmethod
    def _calendar_window(now, schedule):
        return tuple(sorted((row for row in schedule if now - timedelta(days=7) <= row.at <= now + timedelta(days=30)),
                            key=lambda row: row.at))

    def _deliver(self, cards):
        if self.notify is not None:
            try:
                self.notify(cards)
            except Exception as exc:
                self.store.safe_audit('RADAR_NOTIFY_FAILED', {'type': type(exc).__name__})

    def run_tech_scan(self, now=None, *, force=False):
        try:
            with self.store.lock(RADAR_TECH_LOCK):
                return self._run_tech_scan(utcstamp(now or self.clock()), force)
        except BlockingIOError:
            return {'status': 'BUSY'}

    def _run_tech_scan(self, now, force):
        cfg, _ = self._refresh_config()
        radar = cfg.radar
        if not radar.enabled:
            return {'status': 'DISABLED'}
        if self.store.flag('radar_tech_access_blocked', False) is True:
            return {'status': 'ACCESS_BLOCKED'}
        retry_at = self.store.flag('radar_tech_retry_at')
        if retry_at and now < utcstamp(retry_at):
            return {'status': 'RATE_LIMITED'}
        prev = self.store.latest_tech_snapshot()
        session, _, _, _ = classify_market_session(now, radar)
        minutes = self._tech_scan_interval(radar, session)
        old_symbols = tuple(row['symbol'] for row in prev.get('symbols', []))
        if (not force and old_symbols == radar.watchlist_symbols and prev.get('session') == session
                and now < utcstamp(prev['scanned_at']) + timedelta(minutes=minutes)):
            return {'status': 'NOT_DUE'}
        if not self.offline and self._client is None and self.market_client_factory is not None:
            try:
                self._client = self.market_client_factory()
            except Exception as exc:
                # The factory returns None only for absent local credentials. An
                # error initializing existing authorization must not switch venues.
                self.store.set_flag('radar_tech_access_blocked', True)
                self.store.safe_audit('RADAR_TECH_ACCESS_BLOCKED', {'type': type(exc).__name__})
                snapshot = dict(scanned_at=now.isoformat(), session=session, status='ACCESS_BLOCKED',
                                symbols=[dict(row, stale=True, error='ACCESS_BLOCKED')
                                         for row in prev.get('symbols', [])], trend_changes={})
                self.store.save_tech_snapshot(snapshot, now)
                return {'status': 'ACCESS_BLOCKED'}
        optional_block = self.store.flag('radar_optional_tech_block')
        if self._optional_retry_elapsed(optional_block, now):
            self.store.set_flag('radar_optional_tech_block', None)
            optional_block = None
        snapshot = scan_watchlist_technicals(radar.watchlist_symbols, now, schwab_client=self._client,
                    prev_snapshot=prev, allow_yfinance_fallback=(radar.allow_yfinance_fallback and not self.offline
                                                                 and optional_block is None))
        rows = snapshot['symbols']
        access_block = snapshot.get('access_block') or {}
        optional_outcome = snapshot.get('optional_access_block')
        if optional_outcome:
            # Isolate the optional source without discarding valid independent
            # Schwab prices or stopping further calls to the authorized client.
            self.store.set_flag('radar_optional_tech_block', optional_outcome)
        if access_block or any(row.get('error') == 'ACCESS_BLOCKED' for row in rows):
            snapshot['trend_changes'] = {key: [] for key in _TREND_KEYS}
            if access_block.get('reason') == 'RATE_LIMITED':
                snapshot['status'] = 'RATE_LIMITED'
                retry_after = access_block.get('retry_after_at')
                if retry_after is None:
                    retry_after = (now + timedelta(minutes=radar.min_trigger_cooldown_minutes)).isoformat()
                self.store.set_flag('radar_tech_retry_at', retry_after)
            else:
                snapshot['status'] = 'ACCESS_BLOCKED'
                self.store.set_flag('radar_tech_access_blocked', True)
        else:
            snapshot['status'] = ('COMPLETED' if any(row.get('trend') not in ('UNAVAILABLE', None) for row in rows)
                                  else 'DATA_UNAVAILABLE')
        self.store.save_tech_snapshot(snapshot, now)
        changes = {**snapshot['trend_changes'], 'scanned_at': snapshot['scanned_at']}
        if any(changes.get(key) for key in _TREND_KEYS):
            self.store.set_flag('radar_latest_trend_change', changes)
            alerts = detect_alertable_changes({}, {}, changes)
            if (self.store.record_radar_alert_if_new(alerts['trend_fingerprint'], 'TREND_CHANGE',
                    alerts['trend_changes'], now) and radar.notify_trend_changes):
                self._deliver(build_radar_trend_change_card(alerts['trend_changes'], ''))
        return {'status': snapshot['status'], 'scanned_at': snapshot['scanned_at'], 'symbols_checked': len(rows)}

    @staticmethod
    def _optional_retry_elapsed(block, now):
        if not isinstance(block, dict) or block.get('reason') != 'RATE_LIMITED':
            return False
        retry_after = block.get('retry_after_at')
        if not isinstance(retry_after, str):
            return False
        try:
            return utcstamp(retry_after) <= now
        except (ValueError, OverflowError):
            # Missing or invalid deadlines require operator review, just as a
            # denial/challenge does. No ordinary retry is safe to schedule.
            return False

    def _last_api_attempt(self, now):
        # Use the persisted reservation, even if a child exited before recording
        # its response. Skipped/manual status rows must not mask an older attempt.
        with self.store.connect(readonly=True) as db:
            row = db.execute('SELECT payload FROM radar_runs WHERE api_attempted=1 AND at<=? '
                             'ORDER BY at DESC,rowid DESC LIMIT 1', (stamp(now),)).fetchone()
        return json.loads(row[0]) if row else {}

    def _quota_reset(self, now, usage, ws):
        resets = []
        if usage['hour_used'] >= ws.calls_per_hour:
            with self.store.connect(readonly=True) as db:
                row = db.execute('SELECT at FROM radar_runs WHERE api_attempted=1 AND at>=? AND at<=? '
                                 'ORDER BY at DESC,rowid DESC LIMIT 1 OFFSET ?',
                                 (stamp(now-timedelta(hours=1)), stamp(now), ws.calls_per_hour-1)).fetchone()
            resets.append(utcstamp(row[0]) + timedelta(hours=1, microseconds=1) if row else now + timedelta(hours=1))
        if usage['day_used'] >= ws.calls_per_day:
            local = now.astimezone(TZ_ET)
            resets.append(local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
        return max(resets) if resets else None

    def run_ai_scan(self, now=None, *, force=False):
        try:
            with self.store.lock(RADAR_AI_LOCK):
                return self._run_ai_scan(utcstamp(now or self.clock()), force, live_time=now is None)
        except BlockingIOError:
            return {'status': 'BUSY', 'api_attempted': False}

    def _run_ai_scan(self, now, force, *, live_time):
        cfg, schedule = self._refresh_config()
        radar, ws = cfg.radar, cfg.web_search
        if not radar.enabled or self.offline:
            return {'status': 'DISABLED', 'api_attempted': False}
        official = self._calendar_window(now, schedule)
        upcoming = [row for row in official if row.at >= now - timedelta(minutes=45)]
        session = classify_market_session(now, radar)
        previous = self.store.latest_radar_state()
        tech = self.store.latest_tech_snapshot()
        changes = self.store.flag('radar_latest_trend_change', {})
        burst_key = self.store.flag('radar_last_burst_key')
        last = self._last_api_attempt(now)
        if last.get('status') == 'RUNNING':
            # Under the AI flock, a reservation still marked RUNNING has no
            # surviving owner (e.g. the panel's subprocess timed out).
            self.store.save_radar_run(last['run_id'], last['session'], 'FAILED',
                                      {**last, 'error': 'INTERRUPTED'}, last['at'])
            previous = merge_radar_state(previous, {'status': 'FAILED'}, now, official)
            self.store.save_radar_state(previous, now)
        decision = should_run_radar_scan(now, last.get('at'), upcoming, radar, tech_change_at=changes.get('scanned_at'),
                                         last_burst_key=burst_key)
        block = self.store.flag('radar_ai_access_blocked', False) is True
        retry_at = self.store.flag('radar_ai_retry_at')
        retry_at = utcstamp(retry_at) if retry_at else None
        usage = self.store.radar_usage(now)
        quota_at = self._quota_reset(now, usage, ws)
        next_scan_at = decision.next_scan_at
        if retry_at is not None:
            next_scan_at = max(next_scan_at, retry_at)
        if quota_at is not None:
            next_scan_at = max(next_scan_at, quota_at)
        run_id = uuid4().hex
        meta = {'reason': 'MANUAL' if force else decision.reason, 'api_attempted': False}

        def finish(status, *, payload=None, error=None, record=True):
            at = max(now, utcstamp(self.clock())) if live_time else now
            summary = payload.get('scan_summary') if payload is not None else None
            if summary:
                meta['scan_summary'] = summary
            if record:
                self.store.save_radar_run(run_id, session[0], status, {**meta, 'error': error}, now)
            # Keep the official calendar current independently of new AI scans.
            state = merge_radar_state(previous, {**(payload or {}), 'status': status}, at, official)
            if not record:
                state = dict(previous, economic_calendar=state['economic_calendar'])
            if record or state != previous or previous.get('next_scan_at') != self._iso(next_scan_at):
                state.update(next_scan_at=self._iso(next_scan_at), last_burst_key=burst_key,
                             access_blocked=block, last_tech_scan_at=tech.get('scanned_at'),
                             trend_changes=tech.get('trend_changes', {}))
                self.store.save_radar_state(state, at)
                if payload is not None:
                    alerts = detect_alertable_changes(previous, state, {})
                    if self.store.record_radar_alert_if_new(alerts['major_risk_fingerprint'], 'MAJOR_RISK',
                                                           alerts['major_risk'], at) and radar.notify_major_risk:
                        self._deliver(build_radar_risk_card(alerts['major_risk'], state['hold_off_symbols']))
            return {'status': status, **meta, 'error': error}

        if block:
            next_scan_at = None
            return finish('ACCESS_BLOCKED', error='ACCESS_BLOCKED', record=force)
        if retry_at and now < retry_at:
            return finish('RATE_LIMITED', error='RATE_LIMITED', record=force)
        if quota_at is not None:
            return finish('QUOTA_EXHAUSTED', error='QUOTA_EXHAUSTED', record=force)
        if not decision and not force:
            return finish(decision.reason, record=False)
        model = resolve_ai_llm_config(self.env, self.secrets, default_model=ws.model, timeout_override=ws.timeout_seconds)
        if not ws.enabled or not model.enabled:
            # Report the transition once; don't emit one row on every daemon tick.
            had_no_model = previous.get('status') == 'AI_NOT_CONFIGURED'
            next_scan_at = None
            return finish('AI_NOT_CONFIGURED', error='AI_NOT_CONFIGURED', record=force or not had_no_model)

        # Reserve against quota before contacting the API, under the same lock.
        # Avoid storing prompts, raw responses, exception text or endpoint URLs.
        if decision.burst_key:
            burst_key = decision.burst_key
            self.store.set_flag('radar_last_burst_key', burst_key)
            meta['burst_key'] = burst_key
        tech_prompt = project_tech_snapshot(tech, now, radar)
        latest_rows = {row['symbol']: row for row in tech_prompt.get('symbols', [])}
        tech_prompt['symbols'] = [latest_rows.get(symbol) or {'symbol': symbol, 'stale': True}
                                  for symbol in radar.watchlist_symbols]
        session_info = dict(code=session[0], label=session[1], interval_minutes=session[2],
                            next_checkpoint_et=session[3].isoformat())
        prompt = build_radar_prompt(now, session_info, tech_prompt, previous, upcoming)
        meta['api_attempted'] = True
        self.store.save_radar_run(run_id, session[0], 'RUNNING', meta, now)
        next_scan_at = should_run_radar_scan(now, now, upcoming, radar, last_burst_key=burst_key).next_scan_at
        try:
            result = call_radar_web_search(prompt, self.env, self.secrets, ws, now_utc=now)
        except Exception as exc:
            self.store.safe_audit('RADAR_API_FAILED', {'type': type(exc).__name__})
            return finish('FAILED', error='WEB_SEARCH_UNAVAILABLE')
        model_label = model.model if model.api_key not in model.model and '://' not in model.model else ''
        meta.update(model=model_label, latency_ms=result.latency_ms)
        if result.ok and result.status == 'COMPLETED' and result.search_evidence:
            return finish('COMPLETED', payload=result.payload)
        error = result.error if result.error in _RADAR_ERRORS else 'WEB_SEARCH_UNAVAILABLE'
        status = 'FAILED'
        if error == 'ACCESS_BLOCKED':
            block, next_scan_at, status = True, None, 'ACCESS_BLOCKED'
            self.store.set_flag('radar_ai_access_blocked', True)
        elif error == 'RATE_LIMITED':
            status = 'RATE_LIMITED'
            delay = (result.retry_after_seconds if result.retry_after_seconds is not None
                     else radar.min_trigger_cooldown_minutes * 60)
            # Measure from receipt, not from the start of a potentially slow request.
            receipt = max(now, utcstamp(self.clock())) if live_time else now
            retry_at = receipt + timedelta(seconds=delay)
            self.store.set_flag('radar_ai_retry_at', retry_at.isoformat())
            next_scan_at = max(next_scan_at, retry_at)
        return finish(status, error=error)

    @staticmethod
    def _tech_scan_interval(radar, session):
        return (radar.tech_interval_idle_minutes if session == 'OVERNIGHT_OR_HOLIDAY'
                else radar.tech_interval_active_minutes)

    @staticmethod
    def _iso(value):
        return value.astimezone(TZ_ET).isoformat() if value is not None else None

    def run_once(self, now=None):
        """Run technicals then one cadence-eligible research check, without legacy actions."""
        return {'tech': self.run_tech_scan(now, force=True), 'ai': self.run_ai_scan(now)}

    def run_daemon(self):
        def loop(scan, delay, *, tech=False):
            if not tech:
                self._tech_ready.wait(5)
            while not self.stop.is_set():
                try:
                    scan()
                except Exception as exc:
                    self.store.safe_audit('RADAR_WORKER_FAILED', {'worker': threading.current_thread().name,
                                                                'type': type(exc).__name__})
                finally:
                    if tech:
                        self._tech_ready.set()
                self.stop.wait(delay)

        def stop(*_):
            self.stop.set()
            self._tech_ready.set()

        workers = [threading.Thread(target=loop, args=(self.run_tech_scan, 15), kwargs={'tech': True},
                                    name='TECH', daemon=True),
                   threading.Thread(target=loop, args=(self.run_ai_scan, 10), name='AI', daemon=True)]
        handlers = {}
        try:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGINT, signal.SIGTERM):
                    handlers[signum] = signal.signal(signum, stop)
            for worker in workers:
                worker.start()
            self.stop.wait()
        finally:
            stop()
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=5)
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
