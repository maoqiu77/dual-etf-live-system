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

from .models import utcstamp

SCHEMA = '''
CREATE TABLE IF NOT EXISTS signal_outcomes(id TEXT PRIMARY KEY,kind TEXT NOT NULL,underlying TEXT NOT NULL,direction TEXT NOT NULL,source_kind TEXT NOT NULL,recorded_at TEXT NOT NULL,settled_t3 INTEGER NOT NULL DEFAULT 0,payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS outcome_pending ON signal_outcomes(settled_t3,recorded_at);
CREATE INDEX IF NOT EXISTS outcome_kind ON signal_outcomes(kind,recorded_at DESC);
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
    def lock(self, filename='ai_event.lock'):
        fd = os.open(self.path.parent / filename, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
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

    def recent_count(self, kind, since):
        with self.connect() as db:
            return db.execute('SELECT count(*) FROM audit_logs WHERE kind=? AND at>=?', (kind, stamp(since))).fetchone()[0]

    def pending(self):
        with self.connect() as db:
            return self._payloads(db, "SELECT payload FROM event_clusters WHERE state='QUEUED' ORDER BY first_seen LIMIT 100")

    def save_decision(self, cluster, verification, analysis, plan, latency, *, state='ANALYZED', market=None, upsert_cluster=False):
        with self.connect(write=True) as db:
            if upsert_cluster:
                db.execute('INSERT OR REPLACE INTO event_clusters VALUES (?,?,?,?)',(cluster.id,stamp(cluster.first_seen),state,dump(cluster)))
            else:
                db.execute('UPDATE event_clusters SET state=? WHERE id=?', (state, cluster.id))
            db.execute('INSERT OR REPLACE INTO event_analyses VALUES (?,?,?)', (cluster.id, stamp(plan.created_at), dump({
                'event_id': cluster.id, 'verification': verification.to_dict(), 'analysis': analysis.to_dict(),
                'latency': latency.to_dict(), 'market': market})))
            db.execute('INSERT OR REPLACE INTO trade_plans VALUES (?,?,?)', (cluster.id, stamp(plan.created_at), dump(plan)))

    def save_backtest(self, summary):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO backtest_runs(at,payload) VALUES (?,?)', (stamp(), dump(summary)))

    def record_briefing_run(self,run_id,kind,session_date,status,payload,at=None):
        with self.connect(write=True) as db:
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
                key = sha256(dump([bucket=='UPCOMING',x['source_url'] or x['title'],at,x['title'] if not at else '']).encode()).hexdigest()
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

    def apply_watchlist_updates(self,items,*,trigger_kind,trigger_event_id,now,position_actions=None):
        from .etf_universe import CATALOG
        changes = []
        at = stamp(now)
        with self.connect(write=True) as db:
            for item in items:
                sym,new = item['underlying'],item['direction']
                old = next(iter(self._payloads(db,'SELECT payload FROM watchlist_pool WHERE underlying=?',(sym,))),{})
                prev = old.get('direction','NONE')
                action = (position_actions or {}).get(sym,'NONE')
                row = dict(item,in_catalog=sym in CATALOG,trigger_kind=trigger_kind,trigger_event_id=trigger_event_id,
                           updated_at=at,previous_direction=prev if prev!=new else old.get('previous_direction'),
                           last_transition_at=at if prev!=new else old.get('last_transition_at'))
                db.execute('INSERT OR REPLACE INTO watchlist_pool VALUES(?,?,?,?,?)',(sym,new,int(sym in CATALOG),at,dump(row)))
                if prev!=new or action!='NONE':
                    change = dict(row,from_direction=prev,to_direction=new,at=at,previous_confidence=old.get('confidence'),
                                  previous_rationale=old.get('rationale'),position_action=action)
                    db.execute('INSERT INTO watchlist_transitions VALUES(NULL,?,?,?,?,?)',(at,sym,prev,new,dump(change)))
                    changes.append(change)
        return changes

    @staticmethod
    def insert_outcome(db,row):
        db.execute('INSERT OR IGNORE INTO signal_outcomes VALUES(?,?,?,?,?,?,0,?)',
                   (row['id'],row['kind'],row['underlying'],row['direction'],row['source_kind'],stamp(row['recorded_at']),dump(row)))

    def record_signal_outcome(self,row):
        with self.connect(write=True) as db:
            self.insert_outcome(db,row)
            meta = {k:row[k] for k in ('plan_action','veto_reason') if row.get(k)}
            if meta:
                self.mark_outcome(db,row['id'],meta)

    @staticmethod
    def mark_outcome(db,key,meta):
        db.execute('UPDATE signal_outcomes SET payload=json_patch(payload,?) WHERE id=? AND settled_t3=0',(dump(meta),key))

    def update_signal_outcome(self,key,payload,*,settled_t3=0):
        with self.connect(write=True) as db:
            existing = db.execute('SELECT payload FROM signal_outcomes WHERE id=? AND settled_t3=0',(key,)).fetchone()
            if existing:
                old = json.loads(existing[0])
                old.update({k:v for k,v in payload.items() if k not in ('plan_action','veto_reason')})
                db.execute('UPDATE signal_outcomes SET payload=?,settled_t3=? WHERE id=?',(dump(old),settled_t3,key))

    def pending_signal_outcomes(self,limit=50):
        with self.connect() as db:
            return self._payloads(db,'SELECT payload FROM signal_outcomes WHERE settled_t3=0 ORDER BY recorded_at LIMIT ?',(limit,))

    def all_signal_outcomes(self,limit=300):
        with self.connect() as db:
            return self._payloads(db,'SELECT payload FROM signal_outcomes ORDER BY recorded_at DESC LIMIT ?',(limit,))

    def backfill_watchlist_outcomes(self):
        from .scoreboard import make_watchlist_outcome
        for x in self.current_watchlist_map().values():
            self.record_signal_outcome(make_watchlist_outcome(x,trigger_kind=x['trigger_kind'],
                trigger_event_id=x['trigger_event_id'],recorded_at=x['updated_at'],
                from_direction=x.get('previous_direction') or 'NONE',event_kind=x.get('kind') or 'other'))

    def _research_dashboard(self,db,now):
        from .scoreboard import build_scoreboard_summary
        exists = db and db.execute("SELECT 1 FROM sqlite_master WHERE name='signal_outcomes'").fetchone()
        board = build_scoreboard_summary(self._payloads(db,'SELECT payload FROM signal_outcomes') if exists else [])
        empty = dict(scoreboard=board,watchlist=[],watchlist_transitions=[],recent_catalysts=[],upcoming_catalysts=[],briefing={})
        if not db or not db.execute("SELECT 1 FROM sqlite_master WHERE name='briefing_runs'").fetchone():
            return empty
        usage = self.web_search_quota_usage(now)
        latest = next(iter(self._payloads(db,"SELECT payload FROM briefing_runs WHERE kind='premarket' ORDER BY at DESC LIMIT 1")),{})
        return dict(scoreboard=board,briefing=dict(latest,hour_used=usage['hour_count'],day_used=usage['day_count']),
            watchlist=self._payloads(db,"SELECT payload FROM watchlist_pool WHERE updated_at>=? ORDER BY in_catalog DESC,direction='WATCH',updated_at DESC LIMIT 50",(stamp(now-timedelta(days=5)),)),
            watchlist_transitions=self._payloads(db,'SELECT payload FROM watchlist_transitions ORDER BY id DESC LIMIT 50'),
            recent_catalysts=self._payloads(db,"SELECT payload FROM catalyst_events WHERE bucket!='UPCOMING' AND event_time>=? ORDER BY event_time DESC LIMIT 30",(stamp(now-timedelta(hours=48)),)),
            upcoming_catalysts=self._payloads(db,"SELECT payload FROM catalyst_events WHERE bucket='UPCOMING' AND (event_time>=? OR (event_time IS NULL AND updated_at>=?)) ORDER BY event_time IS NULL,event_time LIMIT 30",(stamp(now),stamp(now-timedelta(days=1)))))

    def dashboard(self, now=None):
        now = now or datetime.now(timezone.utc)
        empty = dict(**self._research_dashboard(None,now),events=[], analyses=[], plans=[], positions=[], reviews=[], sources=[],
                     latest_backtest=None, latency={}, flags={}, paper_observation_days=0, paper_closed_trades=0, last_config_sync=None)
        if not self.path.exists():
            return empty
        with self.connect(readonly=True) as db:
            events = []
            for state, raw in db.execute('SELECT state,payload FROM event_clusters WHERE first_seen>=? ORDER BY first_seen DESC LIMIT 100',
                                        (stamp(now-timedelta(hours=24)),)):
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
                paper_closed_trades=closed, last_config_sync=sync[0] if sync else None,
                plans=self._payloads(db, 'SELECT payload FROM trade_plans ORDER BY at DESC LIMIT 50'),
                positions=positions,
                reviews=self._payloads(db, 'SELECT payload FROM trade_reviews ORDER BY at DESC LIMIT 50'),
                sources=[dict(source=k, **{x: v for x,v in json.loads(p).items() if x in ('last_ok','last_error','seen','last_latency_ms','p50_ingest_ms','p95_ingest_ms',
                                                                                      'bootstrap_seen','backlog_seen','realtime_seen','primed_at')})
                         for k,p in db.execute('SELECT id,payload FROM source_cursors ORDER BY id')],
                latest_backtest=next(iter(self._payloads(db, 'SELECT payload FROM backtest_runs ORDER BY id DESC LIMIT 1')), None),
                flags={k: bool(json.loads(v)) for k,v in db.execute("SELECT id,payload FROM system_flags WHERE id IN ('execution_frozen', 'broker_capability_verified')")})
