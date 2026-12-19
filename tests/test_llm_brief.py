from datetime import date
import json
from types import SimpleNamespace as Obj
from unittest.mock import Mock
import pandas as pd
from dual_etf_live import llm_brief as ai
from dual_etf_live.config import AppConfig, PortfolioConfig
from dual_etf_live.portfolio import build_portfolio_plan
from dual_etf_live.schwab_readonly import parse_account_snapshot
from dual_etf_live.strategy_ibs import run_ibs_strategy
from dual_etf_live.strategy_drawdown import run_drawdown_strategy
from . import bundle


def test_config(tmp_path, monkeypatch):
    env = tmp_path/'.env'
    env.write_text('LLM_API_KEY=fake-key\nLLM_MODEL=claude-sonnet-5-5\nLLM_TIMEOUT_SECONDS=500')
    monkeypatch.setenv('LLM_MODEL','gpt-6.3-astra')
    assert ai.load_llm_config(env).model == 'gpt-6.3-astra'
    cfg = ai.load_llm_config(env, prefer_env_file=True)
    assert cfg.model == 'claude-sonnet-5-5' and cfg.timeout_seconds == 180
    assert 'fake-key' not in repr(cfg) and '***' in repr(cfg)
    assert set(ai.LLM_MODEL_PRESETS) == {'gpt-6.2-sol','gpt-6.3-astra','deepseek-v4.1-flash-1017','claude-sonnet-5-5','claude-haiku-5-5'}
    monkeypatch.setenv('LLM_MODELS','alpha, bad model,alpha,beta')
    assert ai.resolve_llm_model_options(env) == ('alpha','beta')


def test_macro():
    def fetch(symbol, start, end):
        if symbol=='DX-Y.NYB':
            raise TimeoutError
        return pd.Series([4,4.1,77], index=pd.date_range('2026-12-17',periods=3,tz='UTC'))
    m = ai.fetch_optional_macro_snapshot(date(2026,12,18),fetcher=fetch)
    assert m['dxy']['is_etf_proxy'] and m['us10y']['chg_1d_bps']==10
    assert m['btc']['close']==m['crude_oil']['close']==4.1
    older = lambda *args: fetch(*args).iloc[:2]
    assert ai.fetch_optional_macro_snapshot(date(2026,12,21),fetcher=older)['btc']['as_of']=='2026-12-18'
    assert not ai.fetch_optional_macro_snapshot(date(2026,12,25),fetcher=older)


def test_context():
    data = bundle(True)
    cfg = AppConfig(PortfolioConfig(12345))
    ibs,dd = run_ibs_strategy(data),run_drawdown_strategy(data)
    plan = build_portfolio_plan(data,ibs,dd,cfg)
    dd.regime.loc[dd.regime.index[-3:],'spy_close'] = [80,81,82]
    acct = parse_account_snapshot(dict(securitiesAccount=dict(accountNumber='987654321',currentBalances=dict(liquidationValue=23456),
        positions=[dict(instrument=dict(symbol='AAPL',assetType='EQUITY'),longQuantity=789,marketValue=11728)])), 'private-id')
    ctx = ai.build_market_brief_context(data,ibs,dd,plan,cfg,macro_extra={'btc':{}}, account_snapshot=acct)
    assert ctx['short_term_rebound_in_defense'] and set(ctx['equities'])=={'QQQ','DIA','SPY','IWM'}
    assert 'btc' in ctx['bonds_gold_and_macro'] and 'SPY' in ctx['portfolio']['strategy_holdings']
    d = ctx['strategy_state']['full_cycle_defense']
    assert len(d['active_stress_factors']+d['cleared_stress_factors'])==5
    ext = ctx['portfolio']['external_account']
    assert ext['top_holdings'][0]['weight_account_pct']==50 and ext['concentration']['top1_symbol']=='AAPL'
    raw = json.dumps(ctx,allow_nan=False)
    for bad in ('private-id','987654321','23456','11728','12345','quantity','market_value','account_number'):
        assert bad not in raw


def error(code, message):
    exc = RuntimeError(message)
    exc.status_code = code
    return exc


def test_responses():
    c = Mock()
    cfg = ai.LlmConfig('fake-key')
    call = c.responses.create
    prose = '策略已清仓，当前无需加仓，关注反弹能否延续至更多行业。'
    assert ai.sanitize_brief_markdown(prose)==prose
    assert not ai.sanitize_brief_markdown(prose+'https://example.invalid')
    call.side_effect = [error(400,'reasoning'),error(400,'store'),error(400,'stream required'),[Obj(type='response.output_text.delta',delta=prose)]]
    assert ai.generate_morning_brief({},cfg,client=c).text==prose
    assert call.call_args_list[0].kwargs['input'].startswith(ai.MORNING_BRIEF_SYSTEM_PROMPT)
    assert call.call_args_list[0].kwargs['max_output_tokens']==1200
    assert 'store' not in call.call_args.kwargs
    assert call.call_args_list[0].kwargs['reasoning']=={'effort':'low'}
    assert 'reasoning' not in call.call_args.kwargs and call.call_args.kwargs['stream']
    call.side_effect = [Obj(output_text='好的，连通正常。'),Obj(output_text='连通正常')]
    assert ai.test_llm_connection(cfg,client=c)['ok']
    assert call.call_args.kwargs['max_output_tokens']==256 and 'reasoning' not in call.call_args.kwargs
    assert ai.test_llm_connection(cfg,client=c,model_override='claude-haiku-5-5')['ok']
    assert 'reasoning' not in call.call_args.kwargs


def test_fallback(capsys):
    cfg = ai.LlmConfig('fake-key')
    c = Mock()
    c.responses.create.side_effect = error(404,'missing')
    c.chat.completions.create.return_value.choices = [Obj(finish_reason='stop',message=Obj(content='* 盘面震荡，短期表现和中期结构存在差异，<b>关注行业广度</b>。'))]
    result = ai.generate_morning_brief({},cfg,client=c)
    assert result.api_mode_used=='chat_completions' and result.text.startswith('- ') and '<b>' not in result.text
    c.responses.create.side_effect = TimeoutError('fake-key')
    assert ai.generate_morning_brief({},cfg,client=c) is None
    assert 'fake-key' not in str(ai.test_llm_connection(cfg,client=c))+capsys.readouterr().out
    assert c.chat.completions.create.call_count==1


def test_digest_preview(tmp_path, monkeypatch, capsys):
    from dual_etf_live import cli
    env = tmp_path / '.env'
    env.write_text('LLM_API_KEY=offline\n')
    monkeypatch.setenv('LLM_API_KEY', 'offline')
    monkeypatch.setattr(cli,'load_config',lambda *a, **kw: AppConfig(PortfolioConfig(1200)))
    monkeypatch.setattr(cli,'fetch_live_market_data',Mock(return_value=bundle()))
    macro = Mock(return_value={})
    generate = Mock(return_value=ai.LlmBriefResult('模拟解读','gpt-6.2-sol','responses',5))
    monkeypatch.setattr(ai,'fetch_optional_macro_snapshot',macro)
    monkeypatch.setattr(ai,'generate_morning_brief',generate)
    args=['--mode','morning_digest','--dry-run','--env',str(env)]
    assert cli.main(args)==0
    preview=capsys.readouterr().out
    assert preview.count('策略状态速览')==preview.count('🧠 盘面与持仓简评')==1
    assert '钉钉 Markdown' not in preview
    assert cli.main(args+['--no-llm'])==0
    assert '模拟解读' not in capsys.readouterr().out
    macro.assert_called_once()
    generate.assert_called_once()


def test_effort_defaults(tmp_path, monkeypatch):
    for key in ('LLM_TIMEOUT_SECONDS','LLM_MAX_OUTPUT_TOKENS','LLM_REASONING_EFFORT'):
        monkeypatch.delenv(key,raising=False)
    env = tmp_path/'.env'
    for effort, seconds, tokens in [('low',45,1600),('high',90,4096)]:
        env.write_text(f'LLM_REASONING_EFFORT={effort}\n')
        cfg = ai.load_llm_config(env)
        assert (cfg.timeout_seconds,cfg.max_output_tokens)==(seconds,tokens)
    invoke = Mock(return_value=('正常','responses'))
    monkeypatch.setattr(ai,'_invoke_llm',invoke)
    ai.test_llm_connection(ai.LlmConfig('dummy',timeout_seconds=10))
    assert invoke.call_args.args[0].timeout_seconds==45


def test_plain_paragraph_labels():
    plain = '三大指数同步反弹。\n九大行业中仅四个站上均线。\n关注持仓集中度。'
    expected = '- **指数与宏观**：三大指数同步反弹。\n- **策略状态解读**：九大行业中仅四个站上均线。\n- **持仓与应对建议**：关注持仓集中度。'
    assert ai.sanitize_brief_markdown(plain) == expected
    assert ai.sanitize_brief_markdown(expected) == expected
