"""Read-only, metadata-only measurement of screening, not an estimate of true recall."""
from collections import Counter, defaultdict
from datetime import timedelta
import json
import math
import re
import sqlite3

from ..calendar_utils import TZ_ET, get_execution_window, is_nyse_trading_day, prev_nyse_session_before
from .config import FilterConfig
from .dedup_filter import event_from_dict, rth, score_event_importance, validate_event_freshness
from .models import utcstamp
from .storage import stamp

WINDOWS = {'today':1,'7d':7,'30d':30,'60d':60,'24h':None}
BANDS = ('45–54','55–69')


def window_start(now, key):
    if key=='24h':
        return now-timedelta(hours=24)
    day=now.astimezone(TZ_ET).date()
    if key!='today':
        if not is_nyse_trading_day(day):
            day=prev_nyse_session_before(day)
        for _ in range(WINDOWS[key]-1):
            day=prev_nyse_session_before(day)
    return now.astimezone(TZ_ET).replace(year=day.year,month=day.month,day=day.day,hour=0,minute=0,second=0,microsecond=0)


def _band(score):
    return BANDS[0] if 45<=score<=54 else BANDS[1] if 55<=score<=69 else None


def _tag(value):
    return value if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',value) else 'UNKNOWN'


def _coverage(rows):
    n=len(rows)
    times=sorted(x['ms'] for x in rows if x['ms'] is not None and x['realtime'])
    duplicates=sum(not x['first'] for x in rows)
    fresh=sum(x['fresh']=='FRESH' for x in rows)
    return dict(raw_received=n,fresh=fresh,typed=sum(x['typed'] and x['fresh']=='FRESH' for x in rows),
                mapped=sum(x['mapped'] and x['fresh']=='FRESH' for x in rows),
                typed_and_mapped=sum(x['typed'] and x['mapped'] and x['fresh']=='FRESH' for x in rows),
                rule_qualified=sum(x['eligible'] for x in rows), unique_rule_clusters=len({x['cluster'] for x in rows if x['eligible']}),
                merged_records=duplicates, duplicate_proxy_pct=round(100*duplicates/n,2) if n else None,
                fresh_pct=round(100*fresh/n,2) if n else None, latency_n=len(times),
                p50_ingest_ms=times[math.ceil(len(times)*.50)-1] if times else None,
                p95_ingest_ms=times[math.ceil(len(times)*.95)-1] if times else None,
                score_bands={b:sum(x['band']==b and x['fresh']=='FRESH' and x['tier']!='media' for x in rows) for b in BANDS},
                freshness_losses=dict(Counter(x['expired_gate'] for x in rows if x['expired_gate'])))


def _collect(db, start, now, cfg):
    records=[]
    corrupt=0
    aliases=Counter()
    for ident, cluster, when, raw, earliest in db.execute('''SELECT r.id,r.cluster_id,r.received,r.payload,c.first_seen
                 FROM raw_events r LEFT JOIN event_clusters c ON r.cluster_id=c.id
                 WHERE r.received BETWEEN ? AND ? ORDER BY r.received,r.id''',(stamp(start),stamp(now))):
        try:
            e=event_from_dict(json.loads(raw))
            t=utcstamp(when)
            before, old_kind, old_syms=score_event_importance(e,legacy=True)
            score, kind, syms=score_event_importance(e)
            # The previous revision could tolerate slight provider clock skew. Record rather than hide it.
            freshness,ms=validate_event_freshness(e,t,cfg)
            old_ok=freshness=='FRESH' and e.tier!='media' and before>=cfg.min_pre_score
            new_ok=freshness=='FRESH' and e.tier!='media' and score>=cfg.min_pre_score
            why=[]
            if not syms:
                why.append('SEC_OUT_OF_UNIVERSE' if e.source=='sec-8k' else 'MISSING_SUBJECT')
            if kind=='other':
                why.append('MISSING_KIND')
            if e.tier=='media':
                why.append('MEDIA_CAP')
            if score==0 and kind!='other':
                why.append('POSSIBLE_NOISE_PENALTY')
            expired_gate=None
            if freshness=='EXPIRED' and (score>=cfg.min_pre_score or syms) and e.published_at:
                pub=utcstamp(e.published_at)
                if rth(t) and pub<get_execution_window(t.astimezone(TZ_ET).date()).market_open_utc and t-pub<=timedelta(minutes=cfg.max_overnight_age_minutes):
                    expired_gate='OPENING_HANDOVER'
                elif not rth(pub) and t-pub>timedelta(minutes=cfg.max_overnight_age_minutes):
                    expired_gate='OUTSIDE_MAX_AGE'
                else:
                    expired_gate='OTHER_AGE'
            aliases.update(_tag(v) for v in e.symbols)
            records.append(dict(id=ident,cluster=cluster,source=_tag(e.source),tier=_tag(e.tier),at=t,
                first=bool(earliest and stamp(t)==stamp(earliest)),fresh=freshness,ms=ms,realtime=e.ingest_kind=='realtime',
                mapped=bool(syms),typed=kind!='other',kind=kind,score=score,band=_band(score),eligible=new_ok,
                old_eligible=old_ok,old_mapped=bool(old_syms),old_typed=old_kind!='other',reason_codes=why,
                expired_gate=expired_gate,subject_count=len(syms)))
        except (ValueError,KeyError,TypeError,OverflowError,RecursionError):
            corrupt+=1
    # Exactly one earliest stored copy per cluster. Older clusters stay duplicates even outside the selected window.
    seen=set()
    for x in records:
        x['first']=x['first'] and x['cluster'] not in seen
        seen.add(x['cluster'])
    return records,corrupt,aliases


def compare_funnel_rules(store, now, *, cfg=None, window='24h', sample_per_band=20):
    """Deterministic stratified review IDs; the operator labels against authorized evidence privately."""
    cfg=cfg or FilterConfig()
    now=utcstamp(now)
    with store.connect(readonly=True) as db:
        db.execute('PRAGMA query_only=ON')
        records,corrupt,aliases=_collect(db,window_start(now,window),now,cfg)
    shortlisted={b:{} for b in BANDS}
    for x in sorted(records,key=lambda x:x['id']):
        if x['band'] in BANDS and x['fresh']=='FRESH' and x['tier']!='media':
            shortlist=shortlisted[x['band']]
            if len(shortlist)<sample_per_band:
                shortlist.setdefault(x['cluster'],{k:x[k] for k in ('id','source','kind','score','subject_count','reason_codes')})
    old=sum(x['old_eligible'] for x in records)
    new=sum(x['eligible'] for x in records)
    fresh=[x for x in records if x['fresh']=='FRESH']
    old_clusters={x['cluster'] for x in records if x['old_eligible']}
    new_clusters={x['cluster'] for x in records if x['eligible']}
    return dict(window=window,corrupt_rows=corrupt,after=_coverage(records),before=dict(rule_qualified=old,
                typed=sum(x['old_typed'] for x in fresh),mapped=sum(x['old_mapped'] for x in fresh),
                typed_and_mapped=sum(x['old_typed'] and x['old_mapped'] for x in fresh)), eligibility_delta=new-old,
                old_unique_rule_clusters=len(old_clusters),new_unique_rule_clusters=len(new_clusters),
                added_rule_clusters=len(new_clusters-old_clusters),removed_rule_clusters=len(old_clusters-new_clusters),
                review_samples={b:list(v.values()) for b,v in shortlisted.items()},provider_tags=aliases.most_common(20),
                model_calls_made=0,ai_cost_delta=None,ai_latency_delta_ms=None,
                precision=None,recall=None,miss_rate=None,disclosure='No human labels; screen candidates and stored cluster counts are not verified signals or actual model calls.')


def _shadow_details(shadow, start, now):
    from .etf_universe import CATALOG
    from .shadow_sim import SHADOW_ARMS, _load
    by_signal={}
    detail=[]
    with shadow.connect() as db:
        shadow._check_version(db)
        for ident,raw,arm,value in db.execute('''SELECT s.id,s.payload,r.arm,r.payload FROM shadow_signals s
                LEFT JOIN shadow_arm_results r ON r.signal_id=s.id AND r.updated_at<=?
                WHERE s.decided_at BETWEEN ? AND ? ORDER BY s.decided_at DESC,s.id''', (stamp(now),stamp(start),stamp(now))):
            try:
                if ident not in by_signal:
                    s=_load(raw)
                    at=utcstamp(s['decided_at'])
                    if s['underlying'] not in CATALOG or s['direction'] not in ('LONG','SHORT'):
                        continue
                    r=s.get('followup',{})
                    reasons=s.get('risk_veto_reason') or s.get('rejection_reason')
                    by_signal[ident]=dict(event_id=s['event_id'],at=at,underlying=s['underlying'],ticker=_tag(s['etf_ticker']),
                        direction=s['direction'],release_session=_tag(s['release_session']),source=_tag(s.get('source')),
                        reason=_tag(reasons) if reasons else None, results={},
                        t1=(r.get('t1') or {}).get('directional_pct'),t3=(r.get('t3') or {}).get('directional_pct'))
                s=by_signal[ident]
                if arm in SHADOW_ARMS:
                    v=_load(value)
                    s['results'][arm]={k:v.get(k) for k in ('status','pnl_usd','mfe_pct','mae_pct','entry_at','gap_at','stop_pending_seen')}
            except (KeyError,ValueError,TypeError,AttributeError,RecursionError):
                continue
    for s in by_signal.values():
        if s['reason'] and len(detail)<30:
            # Show all closed alternatives rather than selecting the best performer.
            detail.append({k:s[k] for k in ('underlying','ticker','direction','reason','t1','t3')} |
                          dict(at=stamp(s['at']),arms=s['results']))
    return list(by_signal.values()),detail


def _cohorts(signals):
    from .shadow_sim import SHADOW_ARMS
    def row(items):
        # One event per directional cohort, using the most recent decision seen in the window.
        unique={x['event_id']:x for x in reversed(items)}
        rows=list(unique.values())
        base=[s['results'].get(SHADOW_ARMS[0],{}) for s in rows]
        complete=[v['pnl_usd'] for v in base if v.get('status')=='CLOSED' and type(v.get('pnl_usd')) in (int,float)]
        n=len(rows)
        passed=sum(not x['reason'] for x in rows)
        filled=sum(bool(x.get('entry_at')) for x in base)
        return dict(candidates=n,passed=passed,filled=filled,pass_pct=100*passed/n if n else None,
                    fill_pct=100*filled/n if n else None,pnl_usd=sum(complete) if complete else None,
                    win_rate_pct=100*sum(v>0 for v in complete)/len(complete) if complete else None)
    return dict(by_side={k:row([x for x in signals if x['direction']==k]) for k in ('LONG','SHORT')},
                by_session={k:row([x for x in signals if (x['release_session']=='rth')==(k=='rth')]) for k in ('rth','outside')})


def build_panel_analytics(store, shadow_store, now):
    """Aggregate summaries only; no payload texts, metadata free text, or raw links."""
    now=utcstamp(now)
    starts={key:window_start(now,key) for key in WINDOWS}
    windows={}
    sources=[]
    corrupt=0
    try:
        if store.path.is_symlink() or store.path.stat().st_size>512*1024*1024:
            raise ValueError('INVALID_RESEARCH_SOURCE')
        with store.connect(readonly=True) as db:
            db.execute('PRAGMA query_only=ON')
            records,corrupt,_=_collect(db,min(starts.values()),now,FilterConfig())
            for key,start in starts.items():
                counts=_coverage([x for x in records if x['at']>=start])
                args=(stamp(start),stamp(now))
                counts['stored_cluster_states']={_tag(k):n for k,n in db.execute(
                    'SELECT state,count(*) FROM event_clusters WHERE first_seen BETWEEN ? AND ? GROUP BY state', args)}
                counts['analyses']=db.execute('SELECT count(*) FROM event_analyses WHERE at BETWEEN ? AND ?',args).fetchone()[0]
                counts['paper_closed']=db.execute("SELECT count(*) FROM trade_reviews WHERE at BETWEEN ? AND ? AND id LIKE 'paper:%'",args).fetchone()[0]
                counts['paper_daily_entries']=[dict(date=day,entries=n) for day,n in sorted(Counter(
                     utcstamp(at).astimezone(TZ_ET).date().isoformat() for at, in db.execute("SELECT json_extract(payload,'$.entry_ts') FROM positions WHERE mode='paper' AND json_valid(payload)")
                     if at and start<=utcstamp(at)<=now).items())]
                observed = {key.removeprefix('paper-observation:') for key, in db.execute("SELECT id FROM daily_risk_state WHERE id LIKE 'paper-observation:%'")
                            if start.astimezone(TZ_ET).date().isoformat()<=key.removeprefix('paper-observation:')<=now.astimezone(TZ_ET).date().isoformat()}
                days={x['date'] for x in counts['paper_daily_entries']}
                counts.update(observed_sessions=len(observed),zero_entry_observed_sessions=len(observed-days),
                    entries_per_observed_session=sum(x['entries'] for x in counts['paper_daily_entries'] if x['date'] in observed)/len(observed) if observed else None)
                windows[key]=counts
            by_source=defaultdict(list)
            for x in records:
                by_source[x['source']].append(x)
            cursors={_tag(k):_tag(json.loads(raw).get('last_error')) for k,raw in db.execute('SELECT id,payload FROM source_cursors WHERE json_valid(payload)')}
            for source in sorted(by_source.keys()|cursors.keys()):
                quality=_coverage(by_source[source])
                sources.append(dict(source=source,blocked=cursors.get(source,'').startswith('ACCESS_BLOCKED_'),**quality))
    except (OSError,sqlite3.Error,ValueError,KeyError,TypeError,AttributeError,OverflowError,RecursionError):
        windows={}
        sources=[]
        corrupt+=1
    shadow=None
    shadow_rows=[]
    detail=[]
    if shadow_store:
        try:
            if shadow_store.path.stat().st_size>512*1024*1024:
                raise ValueError('SHADOW_LEDGER_TOO_LARGE')
            shadow=shadow_store.dashboard_summary(now)
            shadow_rows,detail=_shadow_details(shadow_store,starts['60d'],now)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            corrupt+=1
            shadow=None
    for window,counts in windows.items():
        selected=[r for r in shadow_rows if r['at']>=starts[window]]
        counts.update(_cohorts(selected))
        reason_groups=defaultdict(list)
        for r in selected:
            if r['reason']:
                reason_groups[r['reason']].append(r)
        counts['rejections']=[]
        for reason,rows in sorted(reason_groups.items(),key=lambda x:(-len(x[1]),x[0]))[:30]:
            t3=[r['t3'] for r in rows if type(r['t3']) in (int,float)]
            counts['rejections'].append(dict(reason=reason,count=len(rows),settled_t3=len(t3),mean_t3=sum(t3)/len(t3) if t3 else None))
    for source in sources:
        source['directional_events']=len({r['event_id'] for r in shadow_rows if r['source']==source['source']})
    base=(shadow or {}).get('arms',{}).get('A_BASELINE',{}).get('single',{})
    samples=base.get('candidates',0)
    return dict(windows=windows,source_quality=sources,shadow_arms=(shadow or {}).get('arms',{}),
                shadow_disclosure=(shadow or {}).get('disclosure'),is_shadow_isolated=True,
                reliability=dict(rating='INSUFFICIENT' if samples<30 else 'PRELIMINARY',
                                 evidence='PROSPECTIVE_SIGNAL_BAR_PROXY',shadow_signals=(shadow or {}).get('signals',0),
                                 missing_pct=100*base.get('missing',0)/samples if samples else None,
                                 unresolved=base.get('unresolved'),stop_pending=base.get('stop_pending'),
                                 corrupt_rows=corrupt+(shadow or {}).get('corrupt_rows',0)),rejected_followup=detail)
