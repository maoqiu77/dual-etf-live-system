from datetime import datetime, timedelta, timezone
from dual_etf_live.ai_event.shadow_sim import ShadowStore
from tests.test_ai_event_shadow_sim import signal
from tests.test_ops_panel import panel,rsa


def test_research_returns_empty_without_creating_state(panel):
    response=panel.c.get('/api/ai-event/dashboard',headers=panel.h)
    assert response.status_code==200
    report=response.json['research_analytics']
    assert report['is_shadow_isolated'] is True and not report['shadow_arms']
    assert not (panel.cfg.state_dir/'ai_event_shadow.db').exists()


def test_shadow_panel_is_read_only_and_omits_source_text(panel):
    file=panel.cfg.state_dir/'ai_event_shadow.db'
    store=ShadowStore(file)
    row=signal(datetime.now(timezone.utc)-timedelta(minutes=5),side='SHORT',ticker='AAPD')
    store.record_signal(row)
    before=file.read_bytes()
    report=panel.c.get('/api/ai-event/dashboard',headers=panel.h).json['research_analytics']
    assert 'private headline' not in str(report)
    assert len(report['shadow_arms'])==7 and report['reliability']['shadow_signals']==1
    assert file.read_bytes()==before and not (panel.cfg.state_dir/'ai_event.db').exists()


def test_corrupt_or_symlink_shadow_does_not_fail_entire_dashboard(panel,tmp_path):
    file=panel.cfg.state_dir/'ai_event_shadow.db'
    panel.cfg.state_dir.mkdir(parents=True,exist_ok=True)
    other=tmp_path/'outside';other.write_text('private news')
    for use_link in (True,False):
        if use_link:
            file.symlink_to(other)
        else:
            file.write_bytes(b'not a database')
        response=panel.c.get('/api/ai-event/dashboard',headers=panel.h)
        assert response.status_code==200 and not response.json['research_analytics']['shadow_arms']
        assert 'private news' not in response.text
        file.unlink()
