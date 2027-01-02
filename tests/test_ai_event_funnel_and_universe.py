from dataclasses import replace
import pytest

from dual_etf_live.ai_event.dedup_filter import score_event_importance, ingest
from dual_etf_live.ai_event.etf_universe import select_etf_candidates, get_forbidden_dual_etf_tickers
from dual_etf_live.ai_event.funnel_audit import compare_funnel_rules, BANDS
from dual_etf_live.ai_event.storage import AiEventStore
from tests.test_ai_event_monitor import NOW, CFG, event


@pytest.mark.parametrize('label,module',[('GOOG','GOOGL'),('QQQ','NASDAQ100'),('SPY','SP500'),('IBIT','BITCOIN')])
def test_provider_codes_are_normalized(label,module):
    e=event(source='alpaca',tier='wire',title='Company announces stock buyback',symbols=(' '+label.lower()+' ',))
    assert score_event_importance(e)==(75,'corporate',(module,))
    assert score_event_importance(e,legacy=True)[2]==()


@pytest.mark.parametrize('title,item,kind,sym',[('Micron (0000723125)','2.06','corporate','MU'),
    ('Super Micro Computer (0001375365)','1.05','corporate','SMCI'),('NVIDIA (0001045810)','4.02','regulatory','NVDA')])
def test_sec_uses_filer_and_item(title,item,kind,sym):
    e=event(source='sec-8k',tier='sec',title='8-K - '+title,excerpt='Item '+item)
    assert score_event_importance(e)==(80,kind,(sym,))


def test_material_alias_and_bounded_universe():
    params=dict(source='alpaca',tier='wire')
    assert 'AMZN' in score_event_importance(event(**params,title='AWS wins a multi-year contract'))[2]
    for headline in ('MU students launch a new service','The apple orchard wins a contract','A new strategy brings results'):
        assert not score_event_importance(event(**params,title=headline))[2]
    for sym in ('MU','SMCI','BITCOIN','SILVER','DOW30'):
        assert all(select_etf_candidates(sym,side,get_forbidden_dual_etf_tickers()) for side in ('LONG','SHORT'))


def test_fuzzy_merge_does_not_graft_thesis_from_remapped_subject(tmp_path):
    store=AiEventStore(tmp_path/'ai_event.db')
    a=event(source='pr-newswire',tier='issuer',title='Communications division wins multi-year contract with regional carrier',url='https://example.com/a')
    b=replace(a,external_id='b',title='Amazon communications division wins multi-year contract with regional carrier',url='https://example.com/b')
    with store.connect(write=True) as db:
        assert ingest(db,[a,b],NOW,CFG.filter)==2
    with store.connect(readonly=True) as db:
        assert db.execute('SELECT count(*) FROM event_clusters').fetchone()[0]==2


def test_audit_samples_store_only_codes_and_do_not_write(tmp_path):
    store=AiEventStore(tmp_path/'ai_event.db')
    raw=[event(source='alpaca',tier='wire',title='Confidential wire text about acquisition',external_id='one'),
         event(source='issuer',tier='issuer',title='Confidential company',symbols=('NVDA',),external_id='two'),
         event(source='fed',tier='official',title='Confidential monetary policy announcement',external_id='three')]
    with store.connect(write=True) as db:
        ingest(db,raw,NOW,CFG.filter)
    before=store.path.read_bytes()
    out=compare_funnel_rules(store,NOW)
    assert len(out['review_samples'][BANDS[0]])==len(out['review_samples'][BANDS[1]])==1
    assert out['recall'] is None and out['model_calls_made']==0 and 'Confidential' not in str(out)
    assert store.path.read_bytes()==before
