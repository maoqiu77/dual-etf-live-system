from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from dual_etf_live.ai_event import shadow_sim as sh
from dual_etf_live.ai_event.models import AssetOpportunity, EventAnalysis, EventCluster, TradePlan, VerificationBundle
from dual_etf_live.ai_event.storage import AiEventStore, stamp
from tests.test_ai_event_monitor import CFG, event
from tests.test_ai_event_strategy_and_panel_v2 import et, make_bar


def signal(at, *, side='LONG', underlying='AAPL', ticker='AAPU', price=100., conf=.9, ident='signal', cfg=CFG, pub=None):
    pub = pub or at-timedelta(minutes=4)
    rec = pub+timedelta(seconds=1)
    c = EventCluster(ident,rec,'private headline','earnings',(underlying,),85,'ANALYZED',
                     (event(published_at=pub,received_at=rec),))
    a = EventAnalysis('private summary',side,conf,(),(AssetOpportunity(underlying,side,1.,conf,1,'private'),),(),'model')
    p = TradePlan(ident,at,underlying=underlying,direction=side,ticker=ticker,
                  reason='RR_BELOW_MINIMUM' if side=='SHORT' else '')
    d = dict(etf_ticker=ticker,bid=price-.10,ask=price,spread_bps=10.,bid_size=100,ask_size=100,
             entry_limit=price,quote_at=stamp(at),macro_regime='NORMAL_BULL',macro_penalty=0.,
             macro_directions=['LONG','SHORT'],macro_max_days=3,underlying_price=100.,priced_in_score=.2)
    return sh.build_shadow_signal(c,VerificationBundle((),.88,True,'fixture'),a,p,cfg,
                                  verified_at=rec+timedelta(seconds=1),diagnostics=d)


def state(store, arm='A_BASELINE'):
    with store.connect() as conn:
        return sh._load(conn.execute('SELECT payload FROM shadow_arm_results WHERE arm=?',(arm,)).fetchone()[0])


def market(bars):
    return SimpleNamespace(bars=lambda s,now,intraday: bars if intraday else [])


def test_shadow_isolated_and_resume_without_rewriting_fills(tmp_path):
    paper=AiEventStore(tmp_path/'ai_event.db')
    original=paper.path.read_bytes()
    path=tmp_path/'ai_event_shadow.db'
    ledger=sh.ShadowStore(path)
    assert ledger.path.stat().st_mode & 0o777==0o600
    at=et('2025-02-03T10:00')
    row=signal(at)
    bars=[make_bar(at+sh.STEP,99.9),make_bar(at+2*sh.STEP,111.)]
    assert ledger.record_signal(row) and not ledger.record_signal(row)
    assert 'private' not in str(row)
    sh.settle_shadow_signals(ledger,market(bars),at+sh.STEP)
    assert state(ledger)['status']=='PENDING'
    sh.settle_shadow_signals(ledger,market(bars),at+2*sh.STEP)
    before=state(ledger)
    assert before['status']=='FILLED' and before['quote_observed_at_arm_time']
    restart=sh.ShadowStore(path)
    sh.settle_shadow_signals(restart,market([replace(bars[0],open=100)]+bars[1:]),at+3*sh.STEP)
    done=state(restart)
    assert (done['status'],done['entry_price'],done['exit_reason'])==('CLOSED',before['entry_price'],'TAKE_PROFIT')
    sh.settle_shadow_signals(restart,market([]),at+4*sh.STEP)
    assert state(restart)==done and paper.path.read_bytes()==original
    assert not (tmp_path/'ai_event_paper.lock').exists()
    assert sh.simulate_shadow_portfolios(restart,now=at+4*sh.STEP)['arms']['A_BASELINE']['portfolio']['closed']==1
    assert restart.verify_integrity()['ok']


def test_stop_limit_gap_never_assumes_recovery(tmp_path):
    at=et('2025-11-28T09:35')
    ledger=sh.ShadowStore(tmp_path/'shadow.db')
    ledger.record_signal(signal(at))
    b=[make_bar(at+sh.STEP,99.9),make_bar(at+2*sh.STEP,93.,high=120.)]
    sh.settle_shadow_signals(ledger,market(b),at+3*sh.STEP)
    first=state(ledger)
    assert first['status']=='STOP_PENDING' and first['stop_pending_seen']
    assert sh.utcstamp(first['exit_deadline']).astimezone(sh.TZ_ET).strftime('%H:%M')=='12:45'
    sh.settle_shadow_signals(ledger,market(b+[make_bar(at+3*sh.STEP,96.)]),at+4*sh.STEP)
    assert state(ledger)['exit_reason']=='STOP_LIMIT'


@pytest.mark.parametrize('local,utc_hour',[('2025-03-10T09:35',13),('2025-11-03T09:35',14)])
def test_open_delay_dst_waits_and_does_not_reuse_old_quote(tmp_path,local,utc_hour):
    at=et(local)
    ledger=sh.ShadowStore(tmp_path/'shadow.db')
    ledger.record_signal(signal(at,pub=at-timedelta(minutes=15)))
    sh.settle_shadow_signals(ledger,market([]),at+sh.STEP)
    assert state(ledger,sh.SHADOW_ARMS[1])['status']=='PENDING'
    sh.settle_shadow_signals(ledger,market([]),at+2*sh.STEP)
    assert state(ledger,sh.SHADOW_ARMS[1])['reason']=='MISSING_DECISION_BARS'
    assert sh.utcstamp(at).hour==utc_hour and not state(ledger,sh.SHADOW_ARMS[1])['quote_observed_at_arm_time']


def test_missing_first_candle_blocks_later_touch(tmp_path):
    at=et('2025-02-03T10:00')
    ledger=sh.ShadowStore(tmp_path/'shadow.db')
    ledger.record_signal(signal(at))
    sh.settle_shadow_signals(ledger,market([make_bar(at+2*sh.STEP,95.)]),at+3*sh.STEP)
    assert state(ledger)['gap_at']==stamp(at+sh.STEP)
    sh.settle_shadow_signals(ledger,market([]),at+timedelta(days=12))
    assert state(ledger)['status']=='MISSING_DATA' and 'entry_at' not in state(ledger)
    assert ledger.dashboard_summary(at+timedelta(days=12))['arms']['A_BASELINE']['portfolio']['net_pnl_usd'] is None


def test_only_snapshotted_parameters_and_confidence_gate(tmp_path):
    at=et('2025-02-03T10:00')
    ledger=sh.ShadowStore(tmp_path/'shadow.db')
    ledger.record_signal(signal(at,conf=.65))
    sh.settle_shadow_signals(ledger,market([]),at)
    assert state(ledger)['status']=='VETOED'
    assert state(ledger,sh.SHADOW_ARMS[5])['rr_threshold']==1.5


def test_account_releases_only_observable_capital_and_attribution():
    at=et('2025-02-03T10:00')
    cfg=replace(CFG,risk=replace(CFG.risk,max_open_positions=1))
    first=signal(at,ident='a',cfg=cfg)
    second=signal(at+sh.STEP,ident='b',underlying='NVDA',ticker='NVDL',cfg=cfg)
    done=dict(status='CLOSED',entry_bar_at=stamp(at+sh.STEP),decision_at=stamp(at),reserved=100.,
              completed_at=stamp(at+2*sh.STEP),exit_at=stamp(at+sh.STEP),pnl_usd=-2.)
    gain=dict(done,decision_at=stamp(at+sh.STEP),pnl_usd=1.)
    base,gates=sh._portfolio([(first,done),(second,gain)])
    alt,_=sh._portfolio([(second,gain)])
    assert gates=={'POSITION_LIMIT':1}
    a=sh._attribution(base,alt)
    assert a['net_delta_usd']==a['added_pnl_usd']-a['dropped_pnl_usd']+a['paired_delta_usd']==3.
    assert a['added_trades']==a['displaced_trades']==1


def test_corrupt_params_and_invalid_source_journal(tmp_path):
    prod=AiEventStore(tmp_path/'wrong.db')
    with pytest.raises(ValueError,match='NOT_SHADOW_LEDGER'):
        sh.ShadowStore(prod.path)
    shadow=sh.ShadowStore(tmp_path/'shadow.db')
    at=et('2025-02-03T10:00')
    shadow.record_signal(signal(at))
    with shadow.connect(write=True) as conn:
        conn.execute("UPDATE shadow_signals SET payload=json_remove(payload,'$.sim_params')")
    assert not shadow.verify_integrity()['ok']
    sh.settle_shadow_signals(shadow,market([]),at)
    assert state(shadow)['reason']=='INVALID_SHADOW_PARAMS'


@pytest.mark.parametrize('code,confidence',[('RR_BELOW_MINIMUM',.9),('PRICED_IN',.9),('ANALYSIS_WATCH',.65),('POSITION_LIMIT',.9)])
def test_monitor_captures_without_extra_paper_admission(tmp_path,monkeypatch,code,confidence):
    from unittest.mock import Mock
    from dual_etf_live.ai_event import monitor
    from dual_etf_live.ai_event.config import AiEventSecrets
    from dual_etf_live.ai_event.models import MacroFilterResult
    at=et('2025-02-03T10:00')
    pub=at-timedelta(minutes=2)
    raw=event(published_at=pub,received_at=pub)
    c=EventCluster('evt',pub,'test','earnings',('AAPL',),85,'ANALYZED',(raw,))
    v=VerificationBundle((),.88,True,'fixture')
    a=EventAnalysis('test','LONG',confidence,(),(AssetOpportunity('AAPL','LONG',1.,confidence,1,'test'),),(),'model')
    store=AiEventStore(tmp_path/'ai_event.db')
    paper=Mock(risk_forbidden=())
    paper.submit.return_value='POSITION_LIMIT'
    quotes=Mock()
    m=SimpleNamespace(quote=quotes,bars=Mock(),macro_filter=lambda now: MacroFilterResult('NORMAL_BULL',('LONG',)))
    worker=monitor.EventTradingOrchestrator(store,CFG,AiEventSecrets(),Mock(),paper,market=m)
    monkeypatch.setattr(monitor,'verify_event',lambda *a,**kw:v)
    monkeypatch.setattr(monitor,'analyze_event',lambda *x:a)
    def plan(c,*args,diagnostics_out=None):
        diagnostics_out.update(macro_regime='NORMAL_BULL',macro_directions=['LONG'],macro_penalty=0.)
        return TradePlan(c.id,at,action='BUY' if code=='POSITION_LIMIT' else 'WATCH',reason=code,
                         underlying='AAPL',ticker='AAPU',direction='LONG',leverage=2)
    monkeypatch.setattr(monitor,'build_trade_plan',plan)
    assert worker._process(c,lambda:at).reason==code
    quotes.assert_not_called()
    assert paper.submit.call_count==(code=='POSITION_LIMIT')
    with worker.shadow.connect() as db:
        row=sh._load(db.execute('SELECT payload FROM shadow_signals').fetchone()[0])
    assert (row['risk_veto_reason'] if code=='POSITION_LIMIT' else row['rejection_reason'])==code
    assert not row['live_quote_captured'] and row['ai_confidence']==confidence
    with store.connect(readonly=True) as db:
        assert all(not db.execute(f'SELECT 1 FROM {tbl}').fetchone() for tbl in ('positions','orders','daily_risk_state'))
    worker.shadow.record_signal=Mock(side_effect=OSError)
    assert worker._process(c,lambda:at).reason==code
    worker.check_exits(at)
    paper.reconcile_open_positions.assert_called_once()


def test_shadow_cli_reads_without_mutating(tmp_path,capsys):
    from dual_etf_live.ai_event.cli import main
    p=tmp_path/'ai_event_shadow.db'
    sh.ShadowStore(p)
    original=p.read_bytes()
    assert main(['--shadow-report','--state-dir',str(tmp_path)])==0
    assert 'OHLCV_5M_BAR_PROXY' in capsys.readouterr().out
    assert p.read_bytes()==original and not (tmp_path/'ai_event.db').exists()


def test_all_arm_profiles_and_opening_breakout(tmp_path):
    at=et('2025-02-03T09:35')
    ledger=sh.ShadowStore(tmp_path/'ai_event_shadow.db')
    row=signal(at,side='SHORT',ticker='AAPD',pub=at-timedelta(minutes=10))
    row['pool']=True
    ledger.record_signal(row)
    o=at-sh.STEP
    ref=[make_bar(o+i*sh.STEP,99. if i==6 else 100.) for i in range(9)]
    ref.append(make_bar(o-2*sh.STEP))
    daily=[make_bar(o-timedelta(days=i),high=102.,low=98.) for i in range(1,22)]
    m=SimpleNamespace(bars=lambda sym,now,intraday: (ref if sym=='AAPL' else [make_bar(o+i*sh.STEP) for i in range(9)]) if intraday else daily)
    sh.settle_shadow_signals(ledger,m,o+8*sh.STEP)
    assert state(ledger)['reason']=='RR_BELOW_MINIMUM'
    assert state(ledger,sh.SHADOW_ARMS[3])['buffer_pct']==.25
    assert state(ledger,sh.SHADOW_ARMS[4])['rr_threshold']==1.4
    assert state(ledger,sh.SHADOW_ARMS[6])['priced_in_threshold']==.75
    assert state(ledger,sh.SHADOW_ARMS[1])['decision_at']==stamp(o+3*sh.STEP)
    br=state(ledger,sh.SHADOW_ARMS[2])
    assert br['decision_at']==stamp(o+7*sh.STEP) and not br['quote_observed_at_arm_time']
    assert len(ledger.dashboard_summary(o+8*sh.STEP)['arms'])==7
