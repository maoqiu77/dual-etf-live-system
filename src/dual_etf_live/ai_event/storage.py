"""Dedicated, local SQLite WAL journal; no legacy state reads/writes."""
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from ..calendar_utils import TZ_ET
import fcntl
import json
import math
import os
from pathlib import Path
import sqlite3
import time
import re

from .models import utcstamp

SCHEMA = '''
CREATE TABLE IF NOT EXISTS signal_outcomes(id TEXT PRIMARY KEY,kind TEXT NOT NULL,underlying TEXT NOT NULL,direction TEXT NOT NULL,source_kind TEXT NOT NULL,recorded_at TEXT NOT NULL,settled_t3 INTEGER NOT NULL DEFAULT 0,payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS outcome_pending ON signal_outcomes(settled_t3,recorded_at);
CREATE INDEX IF NOT EXISTS outcome_kind ON signal_outcomes(kind,recorded_at DESC);
CREATE TABLE IF NOT EXISTS pending_web_results(event_id TEXT PRIMARY KEY,updated_at TEXT NOT NULL,status TEXT NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS briefing_runs(id TEXT PRIMARY KEY,kind TEXT,session_date TEXT,at TEXT,status TEXT,payload TEXT);
CREATE INDEX IF NOT EXISTS briefing_date ON briefing_runs(session_date,kind,at);
CREATE TABLE IF NOT EXISTS catalyst_events(id TEXT PRIMARY KEY,bucket TEXT,event_time TEXT,session_date TEXT,updated_at TEXT,payload TEXT);
CREATE INDEX IF NOT EXISTS catalyst_time ON catalyst_events(bucket,event_time);
CREATE TABLE IF NOT EXISTS watchlist_pool(underlying TEXT PRIMARY KEY,direction TEXT,in_catalog INTEGER,updated_at TEXT,payload TEXT);
CREATE INDEX IF NOT EXISTS pool_time ON watchlist_pool(direction,updated_at);
CREATE TABLE IF NOT EXISTS watchlist_transitions(id INTEGER PRIMARY KEY,at TEXT,underlying TEXT,from_direction TEXT,to_direction TEXT,payload TEXT);
CREATE INDEX IF NOT EXISTS transition_time ON watchlist_transitions(underlying,at DESC);
CREATE TABLE IF NOT EXISTS source_cursors (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS raw_events (id TEXT PRIMARY KEY, cluster_id TEXT, received TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS raw_received ON raw_events(received);
CREATE TABLE IF NOT EXISTS event_clusters (id TEXT PRIMARY KEY, first_seen TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS cluster_seen ON event_clusters(first_seen);
CREATE INDEX IF NOT EXISTS cluster_queue ON event_clusters(state, first_seen);
CREATE TABLE IF NOT EXISTS event_analyses (id TEXT PRIMARY KEY, at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trade_plans (id TEXT PRIMARY KEY, at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS positions (id TEXT PRIMARY KEY, mode TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, event_id TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trade_reviews (id TEXT PRIMARY KEY, at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily_risk_state (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS system_flags (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS backtest_runs (id INTEGER PRIMARY KEY, at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_logs (id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audits_kind_at ON audit_logs(kind, at);
CREATE TABLE IF NOT EXISTS radar_runs (id TEXT PRIMARY KEY, at TEXT NOT NULL, session TEXT NOT NULL, status TEXT NOT NULL, api_attempted INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS radar_runs_time ON radar_runs(at DESC);
CREATE INDEX IF NOT EXISTS radar_runs_attempt_time ON radar_runs(api_attempted, at DESC);
CREATE TABLE IF NOT EXISTS radar_tech_snapshots (id INTEGER PRIMARY KEY, at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS radar_tech_time ON radar_tech_snapshots(at DESC);
CREATE TABLE IF NOT EXISTS radar_state (id INTEGER PRIMARY KEY CHECK(id=1), at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS radar_alerts (fingerprint TEXT PRIMARY KEY, kind TEXT NOT NULL, at TEXT NOT NULL, payload TEXT NOT NULL);
'''


def dump(v):
    return json.dumps(v.to_dict() if hasattr(v, 'to_dict') else v, ensure_ascii=False, allow_nan=False)


def stamp(t=None):
    return utcstamp(t or datetime.now(timezone.utc)).isoformat(timespec='microseconds')


class AiEventStore:
    def __init__(self, db_path=Path('.schwab/state/ai_event.db'), *, create=True):
        self.path = Path(db_path)
        if create:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            with self.connect() as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.executescript(SCHEMA)
            with self.connect(write=True) as db:
                if 'next_eval_at' not in {row[1] for row in db.execute('PRAGMA table_info(signal_outcomes)')}:
                    db.execute("ALTER TABLE signal_outcomes ADD COLUMN next_eval_at TEXT NOT NULL DEFAULT ''")
                db.execute('CREATE INDEX IF NOT EXISTS outcome_next_eval ON signal_outcomes(settled_t3,next_eval_at,recorded_at)')

    @contextmanager
    def connect(self, *, write=False, readonly=False):
        target = self.path.absolute().as_uri() + '?mode=ro' if readonly else self.path
        with closing(sqlite3.connect(target, timeout=5, uri=readonly)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA busy_timeout=5000')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @contextmanager
    def lock(self, filename='ai_event.lock', *, timeout=0.0):
        fd = os.open(self.path.parent / filename, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    time.sleep(min(.02, remaining))
            yield
        finally:
            os.close(fd)

    def lock_analysis(self):
        return self.lock('ai_event_analysis.lock')

    @staticmethod
    def _payloads(db, query, params=()):
        return [json.loads(raw) for raw, in db.execute(query, params)]

    def cursor(self, source):
        with self.connect() as db:
            rows = self._payloads(db, 'SELECT payload FROM source_cursors WHERE id=?', (source,))
        return next(iter(rows), {})

    def set_cursor(self, source, value):
        with self.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO source_cursors VALUES (?,?)', (source, dump(value)))

    def flag(self, key, default=None):
        with self.connect() as db:
            return next(iter(self._payloads(db, 'SELECT payload FROM system_flags WHERE id=?', (key,))), default)

    def set_flag(self, key, value):
        with self.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO system_flags VALUES (?,?)', (key, dump(value)))

    def audit(self, kind, payload, at=None):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO audit_logs(at,kind,payload) VALUES(?,?,?)', (stamp(at), kind, dump(payload)))

    def safe_audit(self, kind, payload, at=None):
        try:
            self.audit(kind, payload, at)
        except Exception as exc:
            try:
                clean = {k: v for k, v in payload.items() if k in ('type', 'code', 'reason', 'status')
                         and isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9_]{1,80}',v)}
                line = dump(dict(at=stamp(at),kind=kind,error_type=type(exc).__name__,**clean)) + '\n'
                fd = os.open(self.path.parent/'ai_event_fallback.log',
                             os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,0o600)
                try:
                    os.fchmod(fd,0o600)
                    os.write(fd,line.encode())
                finally:
                    os.close(fd)
            except Exception:
                pass

    def save_pending_web_result(self,event_id,payload,*,status='PENDING',at=None):
        with self.connect(write=True) as db:
            self.write_pending_web_result(db,event_id,payload,status=status,at=at)

    @staticmethod
    def write_pending_web_result(db,event_id,payload,*,status='PENDING',at=None):
        db.execute('INSERT OR REPLACE INTO pending_web_results VALUES(?,?,?,?)',
                   (event_id,stamp(at),status,dump(payload)))

    def get_pending_web_result(self,event_id):
        with self.connect() as db:
            return next(iter(self._payloads(db,"SELECT payload FROM pending_web_results WHERE event_id=? AND status='PENDING'",(event_id,))),None)

    def mark_pending_web_result(self,event_id,status,at=None):
        with self.connect(write=True) as db:
            db.execute('UPDATE pending_web_results SET status=?,updated_at=? WHERE event_id=?',(status,stamp(at),event_id))

    def recent_count(self, kind, since):
        with self.connect() as db:
            return db.execute('SELECT count(*) FROM audit_logs WHERE kind=? AND at>=?', (kind, stamp(since))).fetchone()[0]

    def pending(self):
        with self.connect() as db:
            return self._payloads(db, "SELECT payload FROM event_clusters WHERE state='QUEUED' ORDER BY first_seen LIMIT 100")

    def save_decision(self, cluster, verification, analysis, plan, latency, *, state='ANALYZED', market=None, upsert_cluster=False):
        with self.connect(write=True) as db:
            if upsert_cluster:
                row = cluster.to_dict()
                old = next(iter(self._payloads(db,'SELECT payload FROM event_clusters WHERE id=?',(cluster.id,))),{})
                if old:
                    key = lambda e: (e['source'],e['external_id'],e['url'],e['received_at'])
                    evidence = {key(e):e for e in old['evidence']}
                    for e in row['evidence']:
                        evidence.setdefault(key(e),e)
                    publications = [utcstamp(p) for p in (old.get('first_published_at'),row.get('first_published_at')) if p]
                    row.update(evidence=list(evidence.values())[:16],score=max(old['score'],row['score']),
                               subjects=list(dict.fromkeys(old['subjects']+row['subjects'])),
                               first_published_at=min(publications).isoformat() if publications else None,
                               first_seen=old['first_seen'])
                row.update(state=state,version=int(old.get('version',0))+1)
                db.execute('INSERT OR REPLACE INTO event_clusters VALUES (?,?,?,?)',
                           (cluster.id,stamp(row['first_seen']),state,dump(row)))
            else:
                db.execute('UPDATE event_clusters SET state=? WHERE id=?', (state, cluster.id))
            db.execute('INSERT OR REPLACE INTO event_analyses VALUES (?,?,?)', (cluster.id, stamp(plan.created_at), dump({
                'event_id': cluster.id, 'verification': verification.to_dict(), 'analysis': analysis.to_dict(),
                'latency': latency.to_dict(), 'market': market})))
            db.execute('INSERT OR REPLACE INTO trade_plans VALUES (?,?,?)', (cluster.id, stamp(plan.created_at), dump(plan)))

    def save_backtest(self, summary):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO backtest_runs(at,payload) VALUES (?,?)', (stamp(), dump(summary)))

    def record_briefing_run(self,run_id,kind,session_date,status,payload,at=None,*,db=None):
        if db is None:
            with self.connect(write=True) as conn:
                return self.record_briefing_run(run_id,kind,session_date,status,payload,at,db=conn)
        db.execute('INSERT OR REPLACE INTO briefing_runs VALUES(?,?,?,?,?,?)',
                       (run_id,kind,session_date,stamp(at),status,dump(dict(payload,status=status,at=stamp(at),session_date=session_date))))

    def briefing_attempts(self,kind,session_date):
        with self.connect() as db:
            return [dict(id=i,at=t,status=s) for i,t,s in db.execute(
                'SELECT id,at,status FROM briefing_runs WHERE kind=? AND session_date=? ORDER BY at DESC',(kind,session_date))]

    def has_completed_briefing(self,kind,session_date):
        return any(x['status']=='COMPLETED' for x in self.briefing_attempts(kind,session_date))

    def web_search_quota_usage(self,now):
        local = now.astimezone(TZ_ET)
        day = local.replace(hour=0,minute=0,second=0,microsecond=0)
        return dict(hour_count=self.recent_count('WEB_SEARCH_ATTEMPT',utcstamp(now)-timedelta(hours=1)),
                    day_count=self.recent_count('WEB_SEARCH_ATTEMPT',day),session_date=local.date().isoformat())

    def recent_ticker_web_search(self,symbols,since):
        with self.connect() as db:
            rows = self._payloads(db,"SELECT payload FROM audit_logs WHERE kind='WEB_SEARCH_ATTEMPT' AND at>=?",(stamp(since),))
        return any(set(symbols).intersection(x.get('symbols',())) for x in rows)

    def upsert_catalysts(self,items,*,bucket,session_date,now):
        with self.connect(write=True) as db:
            for x in items:
                at = stamp(x['event_time']) if x['event_time'] else None
                identity = [bucket=='UPCOMING',x['source_url'] or x['title'],at,x['title'] if not at else '']
                key = sha256(dump(identity).encode()).hexdigest()
                if at and x.get('kind')=='macro' and x['source_url']:
                    # GDP and PCE can share both a publication time and a source
                    # page. Preserve the legacy key for the first title seen.
                    prior = db.execute('SELECT payload FROM catalyst_events WHERE id=?',(key,)).fetchone()
                    if prior and json.loads(prior[0]).get('title')!=x['title']:
                        identity[-1] = x['title']
                        key = sha256(dump(identity).encode()).hexdigest()
                db.execute('INSERT OR REPLACE INTO catalyst_events VALUES(?,?,?,?,?,?)',
                           (key,bucket,at,session_date,stamp(now),dump(dict(x,bucket=bucket))))

    def upcoming_scheduled_releases(self,now):
        from .calendar_watcher import ScheduledRelease,release_source
        with self.connect() as db:
            rows = self._payloads(db,"SELECT payload FROM catalyst_events WHERE bucket='UPCOMING' AND event_time>=?",
                                  (stamp(now-timedelta(minutes=15)),))
        return tuple(ScheduledRelease(utcstamp(x['event_time']),x['title'],release_source(x['title']) or 'corporate')
                     for x in rows if x['source_url'])

    def current_watchlist_map(self):
        with self.connect() as db:
            return {k:json.loads(v) for k,v in db.execute('SELECT underlying,payload FROM watchlist_pool')}

    def apply_watchlist_updates(self,items,*,trigger_kind,trigger_event_id,now,position_actions=None,db=None,outcomes=None):
        from .etf_universe import CATALOG
        changes = []
        at = stamp(now)
        if db is None:
            with self.connect(write=True) as conn:
                return self.apply_watchlist_updates(items,trigger_kind=trigger_kind,trigger_event_id=trigger_event_id,
                                                    now=now,position_actions=position_actions,db=conn,outcomes=outcomes)
        for item in items:
            sym,new = item['underlying'],item['direction']
            old = next(iter(self._payloads(db,'SELECT payload FROM watchlist_pool WHERE underlying=?',(sym,))),{})
            if old.get('updated_at') and utcstamp(now)<utcstamp(old['updated_at']):
                continue
            prev = old.get('direction','NONE')
            version = int(old.get('version',0))+1
            action = (position_actions(item,version) if callable(position_actions)
                      else (position_actions or {}).get(sym,'NONE'))
            row = dict(item,in_catalog=sym in CATALOG,trigger_kind=trigger_kind,trigger_event_id=trigger_event_id,
                       updated_at=at,version=version,previous_direction=prev if prev!=new else old.get('previous_direction'),
                       last_transition_at=at if prev!=new else old.get('last_transition_at'))
            db.execute('INSERT OR REPLACE INTO watchlist_pool VALUES(?,?,?,?,?)',(sym,new,int(sym in CATALOG),at,dump(row)))
            if prev!=new or action!='NONE':
                change = dict(row,from_direction=prev,to_direction=new,at=at,previous_confidence=old.get('confidence'),
                              previous_rationale=old.get('rationale'),position_action=action)
                db.execute('INSERT INTO watchlist_transitions VALUES(NULL,?,?,?,?,?)',(at,sym,prev,new,dump(change)))
                changes.append(change)
        for outcome in outcomes or ():
            self.upsert_outcome(db,outcome)
        return changes

    @staticmethod
    def insert_outcome(db,row,*,next_eval_at=''):
        db.execute('INSERT OR IGNORE INTO signal_outcomes(id,kind,underlying,direction,source_kind,recorded_at,settled_t3,payload,next_eval_at) VALUES(?,?,?,?,?,?,0,?,?)',
                   (row['id'],row['kind'],row['underlying'],row['direction'],row['source_kind'],stamp(row['recorded_at']),dump(row),next_eval_at))

    @classmethod
    def upsert_outcome(cls,db,row):
        raw = db.execute('SELECT payload FROM signal_outcomes WHERE id=?',(row['id'],)).fetchone()
        if not raw:
            cls.insert_outcome(db,row)
            return
        old = json.loads(raw[0])
        patch = {k:row[k] for k in ('plan_action','veto_reason') if row.get(k)}
        if row.get('legacy_would_stall'):
            patch['legacy_would_stall'] = True
        if old.get('backfilled') and not row.get('backfilled'):
            patch.update({k:row[k] for k in ('from_direction','event_kind','direction','confidence','hold_days',
                         'event_title','event_time','source_org','source_url','sim_params') if row.get(k) is not None and not (k=='sim_params' and old.get(k))})
            patch['backfilled'] = False
        if patch:
            db.execute('UPDATE signal_outcomes SET direction=?,payload=? WHERE id=?',
                       (patch.get('direction',old['direction']),dump(old|patch),row['id']))

    def record_signal_outcome(self,row):
        with self.connect(write=True) as db:
            self.upsert_outcome(db,row)

    @staticmethod
    def mark_outcome(db,key,meta):
        db.execute('UPDATE signal_outcomes SET payload=json_patch(payload,?) WHERE id=? AND settled_t3=0',(dump(meta),key))

    def update_signal_outcome(self,key,payload,*,settled_t3=0,next_eval_at=None):
        with self.connect(write=True) as db:
            existing = db.execute('SELECT payload,next_eval_at FROM signal_outcomes WHERE id=? AND settled_t3=0',(key,)).fetchone()
            if existing:
                old = json.loads(existing[0])
                old.update({k:v for k,v in payload.items() if k not in ('plan_action','veto_reason')
                            and not (k=='legacy_would_stall' and old.get(k))})
                db.execute('UPDATE signal_outcomes SET payload=?,settled_t3=?,next_eval_at=? WHERE id=?',
                           (dump(old),settled_t3,existing[1] if next_eval_at is None else next_eval_at,key))

    def pending_signal_outcomes(self,limit=50,*,now=None):
        sql = 'SELECT payload FROM signal_outcomes WHERE settled_t3=0'
        args = ()
        if now is not None:
            sql += ' AND next_eval_at<=?'
            args = (stamp(now),)
        with self.connect() as db:
            return self._payloads(db,sql+' ORDER BY next_eval_at,recorded_at LIMIT ?',(*args,limit))

    def all_signal_outcomes(self,limit=300):
        with self.connect() as db:
            return self._payloads(db,'SELECT payload FROM signal_outcomes ORDER BY recorded_at DESC LIMIT ?',(limit,))

    def backfill_watchlist_outcomes(self):
        from .scoreboard import make_watchlist_outcome
        for x in self.current_watchlist_map().values():
            self.record_signal_outcome(make_watchlist_outcome(x,trigger_kind=x['trigger_kind'],
                trigger_event_id=x['trigger_event_id'],recorded_at=x['updated_at'],
                from_direction=x.get('previous_direction') or 'NONE',event_kind=x.get('kind') or 'other')|{'backfilled':True})

    @staticmethod
    def _radar_table(db, table):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()

    def _radar_read(self, table, query, params=()):
        if not self.path.is_file():
            return []
        with self.connect(readonly=True) as db:
            return self._payloads(db, query, params) if self._radar_table(db, table) else []

    def save_tech_snapshot(self, snapshot, at):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO radar_tech_snapshots(at,payload) VALUES(?,?)',
                       (stamp(at), dump(dict(snapshot, scanned_at=snapshot.get('scanned_at') or stamp(at)))))
            db.execute('DELETE FROM radar_tech_snapshots WHERE id IN '
                       '(SELECT id FROM radar_tech_snapshots ORDER BY at DESC,id DESC LIMIT -1 OFFSET 250)')

    def latest_tech_snapshot(self):
        return next(iter(self._radar_read('radar_tech_snapshots',
            'SELECT payload FROM radar_tech_snapshots ORDER BY at DESC,id DESC LIMIT 1')), {})

    def save_radar_run(self, run_id, session, status, payload, at):
        at = stamp(at)
        non_attempt = {'SKIPPED', 'COOLDOWN', 'QUOTA_EXHAUSTED', 'DISABLED', 'NOT_DUE', 'AI_NOT_CONFIGURED'}
        attempted = payload.get('api_attempted')
        if type(attempted) is not bool:
            attempted = status not in non_attempt
        row = dict(payload, run_id=run_id, session=session, status=status, at=at, api_attempted=attempted)
        with self.connect(write=True) as db:
            db.execute('INSERT INTO radar_runs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                       'at=excluded.at,session=excluded.session,status=excluded.status,'
                       'api_attempted=max(radar_runs.api_attempted,excluded.api_attempted),payload=excluded.payload',
                       (run_id, at, session, status, int(attempted), dump(row)))
            db.execute('DELETE FROM radar_runs WHERE at<?', (stamp(utcstamp(at) - timedelta(days=30)),))

    def save_radar_state(self, state, at):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO radar_state VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET '
                       'at=excluded.at,payload=excluded.payload WHERE excluded.at>=radar_state.at',
                       (stamp(at), dump(state)))

    def latest_radar_state(self):
        return next(iter(self._radar_read('radar_state', 'SELECT payload FROM radar_state WHERE id=1')), {})

    def recent_radar_runs(self, limit=15):
        return self._radar_read('radar_runs', 'SELECT payload FROM radar_runs ORDER BY at DESC,rowid DESC LIMIT ?',
                                (max(0, min(int(limit), 100)),))

    def record_radar_alert_if_new(self, fingerprint, kind, payload, at):
        if not isinstance(fingerprint, str) or not fingerprint:
            return False
        with self.connect(write=True) as db:
            return db.execute('INSERT OR IGNORE INTO radar_alerts VALUES(?,?,?,?)',
                              (fingerprint, kind, stamp(at), dump(payload))).rowcount == 1

    def radar_usage(self, now):
        """Count separate radar attempts in the rolling hour and US/Eastern date."""
        now = utcstamp(now)
        if not self.path.is_file():
            return dict(hour_used=0, day_used=0)
        with self.connect(readonly=True) as db:
            if not self._radar_table(db, 'radar_runs'):
                return dict(hour_used=0, day_used=0)
            day = now.astimezone(TZ_ET).replace(hour=0, minute=0, second=0, microsecond=0)
            query = 'SELECT count(*) FROM radar_runs WHERE api_attempted=1 AND at>=? AND at<=?'
            return dict(hour_used=db.execute(query, (stamp(now - timedelta(hours=1)), stamp(now))).fetchone()[0],
                        day_used=db.execute(query, (stamp(day), stamp(now))).fetchone()[0])

    def radar_dashboard(self, now, radar_cfg=None, ws_cfg=None):
        from .radar_engine import _at, classify_market_session, merge_radar_state, project_tech_snapshot, should_run_radar_scan

        def get(key, default=None):
            return radar_cfg.get(key, default) if isinstance(radar_cfg, dict) else getattr(radar_cfg, key, default)

        now = utcstamp(now)
        session, label, interval, checkpoint = classify_market_session(now, radar_cfg)
        enabled = get('enabled', False) is True
        runs = self.recent_radar_runs()
        last_attempt = next(iter(self._radar_read('radar_runs',
            'SELECT payload FROM radar_runs WHERE api_attempted=1 AND at<=? ORDER BY at DESC,rowid DESC LIMIT 1',
            (stamp(now),))), {})
        state = self.latest_radar_state()
        latest = runs[0] if runs else {}
        last_success = _at(state.get('last_success_at'))
        if last_success is None or last_success > now:
            freshness = 'UNKNOWN'
        elif now - last_success >= timedelta(minutes=2 * interval):
            freshness = 'STALE'
        elif state.get('status') == 'COMPLETED':
            freshness = 'CURRENT'
        else:
            freshness = 'CARRIED_FORWARD'
        projected_state = merge_radar_state(state, None, now, ())
        next_at = state.get('next_scan_at')
        try:
            valid_next = next_at and utcstamp(next_at) >= now
        except (ValueError, TypeError, OverflowError):
            valid_next = False
        if not valid_next:
            decision = should_run_radar_scan(now, last_attempt.get('at'), state.get('economic_calendar'), radar_cfg,
                                             last_burst_key=state.get('last_burst_key'))
            next_at = decision.next_scan_at.astimezone(TZ_ET).isoformat() if last_attempt else checkpoint.isoformat()
        last_ai = {key: latest.get(key) for key in ('at', 'status', 'model', 'latency_ms', 'error', 'scan_summary')}
        last_ai['status'] = last_ai['status'] or 'NOT_RUN'
        last_ai.update(self.radar_usage(now), calls_per_hour=getattr(ws_cfg, 'calls_per_hour', None),
                       calls_per_day=getattr(ws_cfg, 'calls_per_day', None),
                       freshness=freshness, last_success_at=last_success.isoformat() if last_success else None)
        if state.get('access_blocked') or state.get('status') == 'AI_NOT_CONFIGURED':
            next_at = None
        return dict(enabled=enabled, mode_label='AI 语义雷达 · 纯研判不下单', session=session, session_label=label,
                    current_interval_minutes=interval, next_scan_at=next_at if enabled else None,
                    watchlist_symbols=list(get('watchlist_symbols', ())), freshness=freshness,
                    last_success_at=last_ai['last_success_at'],
                    last_tech_scan=project_tech_snapshot(self.latest_tech_snapshot(), now, radar_cfg), last_ai_scan=last_ai,
                    major_risk_alert=projected_state['major_risk_alert'],
                    hold_off_symbols=state.get('hold_off_symbols', []), macro_events=projected_state['macro_events'],
                    stock_states=projected_state['stock_states'], economic_calendar=[
                        dict(row, upcoming=event_at > now) for row in state.get('economic_calendar', [])
                        if isinstance(row, dict) and (event_at := _at(row.get('event_time'))) is not None],
                    recent_runs=runs)

    def _research_dashboard(self,db,now):
        from .scoreboard import build_scoreboard_summary
        exists = db and db.execute("SELECT 1 FROM sqlite_master WHERE name='signal_outcomes'").fetchone()
        rows = []
        if exists:
            for raw, in db.execute('SELECT payload FROM signal_outcomes'):
                try:
                    rows.append(json.loads(raw))
                except (ValueError,TypeError):
                    rows.append(None)
        board = build_scoreboard_summary(rows)
        empty = dict(scoreboard=board,watchlist=[],watchlist_transitions=[],recent_catalysts=[],upcoming_catalysts=[],briefing={})
        if not db or not db.execute("SELECT 1 FROM sqlite_master WHERE name='briefing_runs'").fetchone():
            return empty
        usage = self.web_search_quota_usage(now)
        latest = next(iter(self._payloads(db,"SELECT payload FROM briefing_runs WHERE kind IN ('premarket','premarket_manual') ORDER BY at DESC LIMIT 1")),{})
        return dict(scoreboard=board,briefing=dict(latest,hour_used=usage['hour_count'],day_used=usage['day_count']),
            watchlist=self._payloads(db,"SELECT payload FROM watchlist_pool WHERE updated_at>=? ORDER BY in_catalog DESC,direction='WATCH',updated_at DESC LIMIT 50",(stamp(now-timedelta(days=5)),)),
            watchlist_transitions=self._payloads(db,'SELECT payload FROM watchlist_transitions ORDER BY id DESC LIMIT 50'),
            recent_catalysts=self._payloads(db,"SELECT payload FROM catalyst_events WHERE bucket!='UPCOMING' AND event_time>=? ORDER BY event_time DESC LIMIT 30",(stamp(now-timedelta(hours=48)),)),
            upcoming_catalysts=self._payloads(db,"SELECT payload FROM catalyst_events WHERE bucket='UPCOMING' AND (event_time>=? OR (event_time IS NULL AND updated_at>=?)) ORDER BY event_time IS NULL,event_time LIMIT 30",(stamp(now),stamp(now-timedelta(days=1)))))

    def dashboard(self, now=None):
        now = now or datetime.now(timezone.utc)
        empty = dict(**self._research_dashboard(None,now),events=[], analyses=[], plans=[], positions=[], reviews=[], sources=[],
                     latest_backtest=None, latency={}, flags={}, paper_observation_days=0, paper_closed_trades=0,
                     last_config_sync=None,filter_funnel=None,blocked_calendars=[])
        if not self.path.exists():
            return empty
        with self.connect(readonly=True) as db:
            since = stamp(now-timedelta(hours=24))
            window = (since,stamp(now))
            raw_count = db.execute('SELECT count(*) FROM raw_events WHERE received BETWEEN ? AND ?',window).fetchone()[0]
            states = dict(db.execute('SELECT state,count(*) FROM event_clusters WHERE first_seen BETWEEN ? AND ? GROUP BY state',window))
            funnel = dict(raw_received=raw_count,clusters=sum(states.values()),by_state=states)
            blocked = next(iter(self._payloads(db,"SELECT payload FROM system_flags WHERE id='blocked_calendars'")),[])
            blocked = [k for k in blocked if k in ('BLS','FINNHUB','FMP')] if isinstance(blocked,list) else []
            events = []
            for state, raw in db.execute('SELECT state,payload FROM event_clusters WHERE first_seen BETWEEN ? AND ? ORDER BY first_seen DESC LIMIT 100',
                                        window):
                item = json.loads(raw)
                item['state'] = state
                # Expose headline metadata, not raw syndicated excerpts.
                item['evidence'] = [{k: e[k] for k in ('source', 'origin', 'published_at', 'received_at')} for e in item['evidence']]
                events.append(item)
            analyses = self._payloads(db, 'SELECT payload FROM event_analyses ORDER BY at DESC LIMIT 50')
            latency = {'backlog_count':sum(bool(a['latency'].get('backlog')) for a in analyses)}
            for key in ('ingest_ms', 'verification_ms', 'analysis_ms', 'end_to_end_ms'):
                values = sorted(a['latency'][key] for a in analyses if a['latency'].get(key) is not None
                                and (key not in ('ingest_ms','end_to_end_ms') or not a['latency'].get('backlog')))
                latency[key] = dict(n=len(values), p50=values[math.ceil(.5*len(values))-1], p95=values[math.ceil(.95*len(values))-1]) if values else None
            for a in analyses:
                a.pop('market', None)
                for evidence in a['verification']['evidence']:
                    evidence.pop('text', None)
            positions = self._payloads(db, "SELECT payload FROM positions WHERE state NOT IN ('CLOSED','EXPIRED') LIMIT 50")
            positions = [{k: p[k] for k in ('mode','ticker','state','thesis_warning','qty','filled_qty','entry','protection','entry_timing',
                          'leverage','underlying_target','underlying_stop','etf_tp_pct','etf_sl_pct','stop_order_type') if k in p}
                         for p in positions]
            counted = db.execute("SELECT count(*) FROM daily_risk_state WHERE id LIKE 'paper-observation:%'").fetchone()[0]
            closed = db.execute("SELECT count(*) FROM trade_reviews WHERE id LIKE 'paper:%'").fetchone()[0]
            sync = db.execute("SELECT at FROM audit_logs WHERE kind='CONFIG_RELOADED' ORDER BY id DESC LIMIT 1").fetchone()
            return dict(**self._research_dashboard(db,now),events=events, analyses=analyses, latency=latency, paper_observation_days=counted,
                filter_funnel=funnel,blocked_calendars=blocked,
                paper_closed_trades=closed, last_config_sync=sync[0] if sync else None,
                plans=self._payloads(db, 'SELECT payload FROM trade_plans ORDER BY at DESC LIMIT 50'),
                positions=positions,
                reviews=self._payloads(db, 'SELECT payload FROM trade_reviews ORDER BY at DESC LIMIT 50'),
                sources=[dict(source=k, **{x: v for x,v in json.loads(p).items() if x in ('last_ok','last_error','seen','last_latency_ms','p50_ingest_ms','p95_ingest_ms',
                                                                                      'bootstrap_seen','backlog_seen','realtime_seen','primed_at')})
                         for k,p in db.execute('SELECT id,payload FROM source_cursors ORDER BY id')],
                latest_backtest=next(iter(self._payloads(db, 'SELECT payload FROM backtest_runs ORDER BY id DESC LIMIT 1')), None),
                flags={k: bool(json.loads(v)) for k,v in db.execute("SELECT id,payload FROM system_flags WHERE id IN ('execution_frozen', 'broker_capability_verified', 'watchdog_frozen')")})
