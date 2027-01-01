"""Continuously ingest independently from model/market and execution work."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import signal
import threading
import time

from ..calendar_utils import TZ_ET, is_nyse_trading_day
from .analyzer import analyze_event, watch
from .calendar_watcher import compute_polling_mode, in_monitor_window, load_schedule, refresh_release_calendar
from .config import load_ai_event_config, settings_override_path
from .storage import dump, stamp
from .scoreboard import make_watchlist_outcome,make_plan_veto_outcome,settle_signal_outcomes,build_scoreboard_summary
from .decision import build_trade_plan, assess_asset_price
from .config import resolve_ai_llm_config
from .web_search import run_premarket_web_search,run_intraday_web_search
from .etf_universe import CATALOG
from .models import EventCluster,RawEvent,AssetOpportunity,EventAnalysis,ImpactPath,utcstamp
from ..calendar_utils import get_execution_window
from .dedup_filter import cluster_from_dict, rth, validate_event_freshness
from .models import LatencyMetrics, MacroFilterResult, TradePlan, VerificationBundle
from .sources import AlpacaNewsStreamSource, _SEC_LIMITER
from .verifier import verify_event


def utcnow():
    return datetime.now(timezone.utc)


class EventTradingOrchestrator:
    def __init__(self,store,cfg,secrets,registry,paper,*,market=None,executor=None,env='.env',mode='paper',alert=None,config_path=None,state_dir=None):
        self.store,self.cfg,self.secrets,self.registry,self.paper=store,cfg,secrets,registry,paper
        self.market,self.executor,self.env,self.mode=market,executor,env,mode
        self.notify=alert or (lambda *a:None)
        self.config_path=Path(config_path).resolve() if config_path else None
        self.state_dir=Path(state_dir).resolve() if state_dir is not None else store.path.parent.resolve()
        self._config_lock=threading.Lock()
        self._config_version=None
        self._config_loaded=False
        self._observed=set()
        self._next_timing_check=None
        self.schedule=self._load_schedule(cfg)
        self.remote=()
        self.calendar_due=float('-inf')
        self.sec_limiter=_SEC_LIMITER
        self.wake,self.stop=threading.Event(),threading.Event()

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
                return info.st_ino,info.st_mtime_ns,info.st_size

            version=(file_version(self.config_path),file_version(override))
            if version==self._config_version:
                return
            try:
                cfg=load_ai_event_config(self.config_path,state_dir=self.state_dir)
                schedule=self._load_schedule(cfg)
            except (ValueError,OSError,KeyError,TypeError,OverflowError) as exc:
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

    def check_exits(self,now):
        if self.market and (self._monitoring(now) or rth(now)):
            self.paper.reconcile_open_positions(self.market.quote,now)
        if self.mode=='live' and self.executor:
            self.executor.reconcile_live_positions(now)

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

    def _sync_watchlist(self,items,kind,event_id,now,*,legacy_would_stall=False):
        actions = {}
        ws = self.cfg.web_search
        with self.store.connect() as db:
            positions = self.store._payloads(db,"SELECT payload FROM positions WHERE mode='paper' AND state IN ('OPEN','WORKING')")
        active = {x['underlying']:x for x in positions}
        for item in items:
            sym,side = item['underlying'],item['direction']
            if sym not in active or sym not in CATALOG:
                continue
            divergence = False
            if active[sym]['state']=='OPEN' and side!='WATCH' and rth(now):
                try:
                    price,_,failure = assess_asset_price(sym,side,utcstamp(item['event_time']),self.market.quote,
                        self.market.bars,self.cfg,now,premarket=kind=='PREMARKET')
                    divergence = bool(failure or not price or price.divergence or price.status=='INSUFFICIENT_DATA')
                except Exception:
                    divergence = True
            actions[sym] = self.paper.handle_thesis_change(sym,side,item['confidence'],policy=ws.reversal_policy,
                min_confidence=ws.reversal_min_confidence,quote_fetcher=self.market.quote if self.market else None,
                now=now,divergence=divergence)
        changes = self.store.apply_watchlist_updates(items,trigger_kind=kind,trigger_event_id=event_id,now=now,position_actions=actions)

        prev_map = {c['underlying']:c['from_direction'] for c in changes}
        for x in items:
            self.store.record_signal_outcome(make_watchlist_outcome(x,trigger_kind=kind,trigger_event_id=event_id,
                recorded_at=now,legacy_would_stall=legacy_would_stall,from_direction=prev_map.get(x['underlying'],x['direction']),
                event_kind=x.get('kind') or 'other'))
        return changes

    def score_signals(self,clock=utcnow):
        if self.mode!='paper':
            return {}
        with self.store.lock('ai_event_score.lock'):
            self.store.backfill_watchlist_outcomes()
            n = settle_signal_outcomes(self.store,self.market,clock(),cfg=self.cfg,forbidden=self.paper.risk_forbidden if self.paper else ()) if self.market else 0
            return dict(settled=n,summary=build_scoreboard_summary(self.store.all_signal_outcomes(-1))['summary'])

    def _track_plan(self,c,p):
        if self.mode!='paper' or not p.underlying or p.direction not in ('LONG','SHORT'):
            return
        pool = c.kind=='premarket_pool'
        kind = 'PREMARKET' if pool else 'INTRADAY'
        key = f'sig:{kind}:{c.id}:{p.underlying}'
        if pool:
            key = 'sig:PREMARKET:'+c.evidence[0].external_id+':'+p.underlying
        veto = p.reason in ('PRICED_IN','EVENT_PRICE_DIVERGENCE','WEB_SEARCH_STALE_EVENT')
        with self.store.connect(write=True) as db:
            self.store.mark_outcome(db,key,dict(plan_action=p.action,veto_reason=p.reason if veto else ''))
            if veto:
                self.store.insert_outcome(db,make_plan_veto_outcome(c,p.underlying,p.direction,p.reason,p.created_at,source_kind=kind))

    def _defer_pool(self,x,day,now,model,run_id):
        sym = x['underlying']
        if sym not in CATALOG or x['direction']=='WATCH' or x['confidence']<self.cfg.analysis.min_confidence:
            return
        key = f'premarket:{day}:{sym}'
        e = RawEvent('web-search-premarket',x['source_org'],'research',run_id,x['event_title'],x['source_url'],
                     utcstamp(x['event_time']),now,symbols=(sym,))
        c = EventCluster(key,now,e.title,'premarket_pool',(sym,),90,'DEFERRED',(e,))
        v = VerificationBundle((dict(id='W1',title=e.title,origin=e.origin,url=e.url,published_at=x['event_time']),),
                               x['confidence'],True,'WEB_SEARCH_VERIFIED')
        asset = AssetOpportunity(sym,x['direction'],x['strength'],x['confidence'],x['hold_days'],x['rationale'])
        a = EventAnalysis(e.title,asset.direction,asset.confidence,(ImpactPath(asset.rationale,('W1',)),),
                          (asset,),tuple(x['risks']),model,x['pricing_hypothesis'])
        self.store.save_decision(c,v,a,TradePlan(key,now,reason='WAIT_FOR_RTH'),LatencyMetrics(),state='DEFERRED',upsert_cluster=True)

    def run_premarket_briefing(self,clock=utcnow,*,force=False):
        self._refresh_config()
        ws = self.cfg.web_search
        start = clock()
        et = start.astimezone(TZ_ET)
        day = et.date().isoformat()
        scheduled = ws.premarket_enabled and is_nyse_trading_day(et.date()) and ws.premarket_time_et<=et.strftime('%H:%M')<='09:20'
        if self.mode!='paper' or not ws.enabled or not (scheduled or force):
            return dict(status='SKIPPED')
        with self.store.lock('ai_event_briefing.lock'):
            runs = self.store.briefing_attempts('premarket',day)
            if not force and (len(runs)>=2 or any(r['status']=='COMPLETED' for r in runs) or
                              runs and start-utcstamp(runs[0]['at'])<timedelta(minutes=5)):
                return dict(status='SKIPPED')
            key = f'premarket:{day}:{len(runs)+1}'
            if not self._reserve(start,key,'premarket'):
                return dict(status='QUOTA')
            r = run_premarket_web_search(start,self.env,self.secrets,ws)
            report = self._report(r,day)
            now = clock()
            if r.ok and r.search_evidence:
                for bucket,items in [('RECENT',r.recent_events),('UPCOMING',r.upcoming_events)]:
                    self.store.upsert_catalysts(items,bucket=bucket,session_date=day,now=now)
                self.remote = tuple(dict.fromkeys((*self.remote,*self.store.upcoming_scheduled_releases(now))))
                kinds = {(e['title'],e['event_time']):e['kind'] for e in r.recent_events}
                items = [dict(x,kind=kinds.get((x['event_title'],x['event_time']),'other')) for x in r.watchlist]
                changes = self._sync_watchlist(items,'PREMARKET',key,now)
                if scheduled:
                    for x in r.watchlist:
                        self._defer_pool(x,day,now,r.model,key)
                report.update(recent_count=len(r.recent_events),upcoming_count=len(r.upcoming_events),
                              watchlist_count=len(r.watchlist),transitions_count=len(changes))
            self.store.record_briefing_run(key,'premarket',day,r.status,report,start)
            return report

    def _can_intraday_web_search(self,cluster,now):
        ws = self.cfg.web_search
        return (self.mode=='paper' and ws.enabled and ws.intraday_enabled and rth(now) and not cluster.parent_id
                and cluster.score>=ws.intraday_min_score and resolve_ai_llm_config(self.env,self.secrets).enabled
                and self._reserve(now,'intraday:'+cluster.id,'intraday_web_search',cluster.subjects))

    def _process(self,cluster,clock):
        started=time.monotonic()
        now=clock()
        fresh=[(e,ms) for e in cluster.evidence if (res:=validate_event_freshness(e,now,self.cfg.filter))[0]=='FRESH' for ms in [res[1]]]
        if not fresh:
            p=TradePlan(cluster.id,now,reason='EVENT_EXPIRED_OR_UNKNOWN_TIME')
            self.store.save_decision(cluster,VerificationBundle((),0.,False,'EXPIRED'),watch('EXPIRED'),p,LatencyMetrics(),state='EXPIRED')
            return p
        verified=verify_event(cluster,now,self.cfg.filter,sec_user_agent=self.secrets.sec_edgar_user_agent,sec_limiter=self.sec_limiter)
        initial_verified = verified.verified
        after_verify=time.monotonic()
        now=clock()
        result = None
        if self._can_intraday_web_search(cluster,now):
            day = now.astimezone(TZ_ET).date().isoformat()
            web = run_intraday_web_search(cluster,verified.evidence,now,self.env,self.secrets,self.cfg.web_search)
            self.store.record_briefing_run('intraday:'+cluster.id,'intraday_web_search',day,web.status,self._report(web,day),now)
            now = clock()
            if web.ok and web.search_evidence and web.first_published_at and web.verification.verified:
                corrected = tuple(replace(e,published_at=web.first_published_at) for e in cluster.evidence)
                cluster = replace(cluster,evidence=corrected)
                if not rth(now) or validate_event_freshness(corrected[0],now,self.cfg.filter)[0]!='FRESH':
                    p = TradePlan(cluster.id,now,reason='WEB_SEARCH_STALE_EVENT')
                    for asset in web.analysis.assets:
                        self._track_plan(cluster,replace(p,underlying=asset.underlying,direction=asset.direction))
                    self.store.save_decision(cluster,web.verification,watch(p.reason),p,LatencyMetrics(),state='EXPIRED',upsert_cluster=True)
                    return p
                verified,result = web.verification,web.analysis
                self.store.upsert_catalysts([web.catalyst_event],bucket='INTRADAY',session_date=day,now=now)
                items = [dict(x,kind=cluster.kind,confidence=min(x['confidence'],result.confidence)) for x in web.all_assets]
                self._sync_watchlist(items,'INTRADAY',cluster.id,now,legacy_would_stall=not initial_verified)
            elif not verified.verified or web.error=='WEB_SEARCH_UNVERIFIED':
                verified = VerificationBundle((),0.,False,web.error or 'WEB_SEARCH_NO_EVIDENCE')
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
        if self.market and rth(now) and result.stance!='WATCH':
            try:
                macro=self.market.macro_filter(now)
                now=clock()  # Macro cache warm-up may take time; don't decide using an old clock.
                p=build_trade_plan(cluster,result,verified,macro,self.market.quote,self.market.bars,
                                   self.cfg,self.paper.risk_forbidden,now)
            except Exception:
                p=TradePlan(cluster.id,clock(),reason='MARKET_INPUT_UNAVAILABLE')
        else:
            why=('WAIT_FOR_RTH' if result.stance!='WATCH' and not rth(now) else
                  'MARKET_DATA_NOT_CONFIGURED' if not self.market and result.stance!='WATCH' else 'ANALYSIS_WATCH')
            p=TradePlan(cluster.id,now,reason=why)
        realtime_fresh=[(e,ms) for e,ms in fresh if e.ingest_kind not in ('bootstrap','backlog')]
        sample_fresh=realtime_fresh or fresh
        publication=min(e.published_at for e,_ in sample_fresh)
        elapsed=round(max(0,(clock()-publication).total_seconds())*1000)
        latency=LatencyMetrics(min(ms for _,ms in sample_fresh),round((after_verify-started)*1000),
                               round((after_ai-after_verify)*1000),elapsed,backlog=not realtime_fresh)
        self.store.save_decision(cluster,verified,result,p,latency,upsert_cluster=verified.reason=='WEB_SEARCH_VERIFIED',state='DEFERRED' if p.reason in ('WAIT_FOR_RTH','WAIT_FOR_ENTRY_TIMING') else 'ANALYZED')
        self._dispatch(p,clock())
        self._track_plan(cluster,p)
        return p

    def _dispatch(self,p,now):
        if p.action=='BUY':
            try:
                code=self.paper.submit(p,now) if self.mode=='paper' else self.executor.execute_trade_plan(p,now,mode=self.mode)
            except Exception as exc:
                code='ENTRY_GUARDED_OR_UNAVAILABLE'
                self.store.audit('ENTRY_EXCEPTION',{'type':type(exc).__name__,'event_id':p.event_id})
            self.store.audit('ENTRY_DECISION',{'event_id':p.event_id,'reason':code},now)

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
        from .models import AssetOpportunity, EventAnalysis, ImpactPath
        with self.store.connect() as db:
            rows=db.execute("SELECT c.payload,a.payload FROM event_clusters c JOIN event_analyses a USING(id) WHERE c.state='DEFERRED' LIMIT 30").fetchall()
        import json
        for raw,info in rows:
            c=cluster_from_dict(json.loads(raw))
            d=json.loads(info)
            v=VerificationBundle(**d['verification'])
            a=d['analysis']
            a=EventAnalysis(**{**a,'paths':tuple(ImpactPath(**p) for p in a['paths']),'assets':tuple(AssetOpportunity(**x) for x in a['assets'])})
            pool = c.kind=='premarket_pool'
            if pool and now<get_execution_window(now.astimezone(TZ_ET).date()).market_open_utc+timedelta(minutes=5):
                continue
            if v.reason=='WEB_SEARCH_VERIFIED' and self.mode!='paper':
                continue
            current = self.store.current_watchlist_map()
            if any(x.underlying in current and current[x.underlying]['direction']!=x.direction
                   and utcstamp(current[x.underlying]['updated_at'])>=c.first_seen for x in a.assets):
                p=TradePlan(c.id,now,reason='THESIS_SUPERSEDED')
            elif not self.market:
                p=TradePlan(c.id,now,reason='MARKET_DATA_NOT_CONFIGURED')
            else:
                try:
                    still_fresh=pool or any(validate_event_freshness(e,now,self.cfg.filter)[0]=='FRESH' for e in c.evidence)
                    macro=self.market.macro_filter(now) if still_fresh else MacroFilterResult('DATA_UNAVAILABLE')
                    p=build_trade_plan(c,a,v,macro,self.market.quote,self.market.bars,self.cfg,self.paper.risk_forbidden,clock())
                except Exception:
                    p=TradePlan(c.id,clock(),reason='MARKET_INPUT_UNAVAILABLE')
            latency=LatencyMetrics(**d['latency'])
            self.store.save_decision(c,v,a,p,latency,state='DEFERRED' if p.reason=='WAIT_FOR_ENTRY_TIMING' else 'ANALYZED')
            self._dispatch(p,clock())
            self._track_plan(c,p)

    def run_once(self,now=None):
        clock=(lambda: now) if now else utcnow
        self.update_calendar(clock())
        n=self.collect(clock())
        self.check_exits(clock())
        return dict(ingested=n,decisions=[p.to_dict() for p in self.analyze_pending(clock)])

    def run_daemon(self):
        def guarded(label, fn):
            try:
                fn()
            except Exception as exc:
                self.store.audit(label,{'type':type(exc).__name__})
        def task(label, fn, interval):
            while not self.stop.is_set():
                guarded(label,fn)
                (self.wake.wait if label=='ANALYSIS_WORKER' else self.stop.wait)(interval)
        threads=[]
        workers=[('SCOREBOARD_WORKER',self.score_signals,1800),('BRIEFING_WORKER',self.run_premarket_briefing,30),('PLAN_EVAL_WORKER',lambda:self._review_open(utcnow),15),
                 ('ANALYSIS_WORKER',self.analyze_pending,5),('EXIT_WATCHDOG',lambda:self.check_exits(utcnow()),5),
                 ('CALENDAR_WORKER',lambda:self.update_calendar(utcnow()),30)]
        # A blocked RSS origin must not prevent a timely fetch from another origin.
        for source in self.registry.sources:
            registry=type(self.registry)((source,),self.store,self.cfg.filter)
            workers.append(('SOURCE_WORKER',lambda r=registry:self.collect(utcnow(),r),1))
        for label,fn,interval in workers:
            threads.append(threading.Thread(target=task,args=(label,fn,interval),daemon=True))
        for source in self.registry.sources:
            if isinstance(source,AlpacaNewsStreamSource):
                def push(e):
                    n=self.registry.persist('alpaca-ws',(e,),{},utcnow(),realtime_stream=True)
                    if n:
                        self.wake.set()
                def stream_health(value):
                    self.store.audit('STREAM_HEALTH',{'status':value})
                    with self.store.connect(write=True) as db:
                        payload=next(iter(self.store._payloads(db,'SELECT payload FROM source_cursors WHERE id=?',('alpaca-ws',))),{})
                        payload.update(last_error=None if value=='CONNECTED' else value)
                        if value=='CONNECTED':
                            payload['last_ok']=stamp()
                        db.execute('INSERT OR REPLACE INTO source_cursors VALUES(?,?)',('alpaca-ws',dump(payload)))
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
            self.stop.wait()
        finally:
            self.stop.set()
            self.wake.set()
            for t in threads:
                t.join(timeout=10)
