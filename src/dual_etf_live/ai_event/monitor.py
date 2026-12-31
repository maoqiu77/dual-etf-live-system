"""Continuously ingest independently from model/market and execution work."""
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
from .decision import build_trade_plan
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
                if events:
                    self.remote=events
                if errors:
                    self.store.audit('CALENDAR_SOURCE_UNAVAILABLE',{'sources':errors})
            finally:
                self.calendar_due=time.monotonic()+3600

    def check_exits(self,now):
        if self.market and (self._monitoring(now) or rth(now)):
            self.paper.reconcile_open_positions(self.market.quote,now)
        if self.mode=='live' and self.executor:
            self.executor.reconcile_live_positions(now)

    def _process(self,cluster,clock):
        started=time.monotonic()
        now=clock()
        fresh=[(e,ms) for e in cluster.evidence if (res:=validate_event_freshness(e,now,self.cfg.filter))[0]=='FRESH' for ms in [res[1]]]
        if not fresh:
            p=TradePlan(cluster.id,now,reason='EVENT_EXPIRED_OR_UNKNOWN_TIME')
            self.store.save_decision(cluster,VerificationBundle((),0.,False,'EXPIRED'),watch('EXPIRED'),p,LatencyMetrics(),state='EXPIRED')
            return p
        verified=verify_event(cluster,now,self.cfg.filter,sec_user_agent=self.secrets.sec_edgar_user_agent,sec_limiter=self.sec_limiter)
        after_verify=time.monotonic()
        if not verified.verified:
            p=TradePlan(cluster.id,clock(),reason=verified.reason)
            self.store.save_decision(cluster,verified,watch(verified.reason),p,
                LatencyMetrics(verification_ms=round((after_verify-started)*1000)),state='AWAITING_EVIDENCE')
            return p
        now=clock()
        if not self._monitoring(now):
            return None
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
        self.store.save_decision(cluster,verified,result,p,latency,state='DEFERRED' if p.reason in ('WAIT_FOR_RTH','WAIT_FOR_ENTRY_TIMING') else 'ANALYZED')
        self._dispatch(p,clock())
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
            if not self.market:
                p=TradePlan(c.id,now,reason='MARKET_DATA_NOT_CONFIGURED')
            else:
                try:
                    still_fresh=any(validate_event_freshness(e,now,self.cfg.filter)[0]=='FRESH' for e in c.evidence)
                    macro=self.market.macro_filter(now) if still_fresh else MacroFilterResult('DATA_UNAVAILABLE')
                    p=build_trade_plan(c,a,v,macro,self.market.quote,self.market.bars,self.cfg,self.paper.risk_forbidden,clock())
                except Exception:
                    p=TradePlan(c.id,clock(),reason='MARKET_INPUT_UNAVAILABLE')
            latency=LatencyMetrics(**d['latency'])
            self.store.save_decision(c,v,a,p,latency,state='DEFERRED' if p.reason=='WAIT_FOR_ENTRY_TIMING' else 'ANALYZED')
            self._dispatch(p,clock())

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
        workers=[('ANALYSIS_WORKER',self.analyze_pending,5),('EXIT_WATCHDOG',lambda:self.check_exits(utcnow()),5),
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
