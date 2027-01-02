"""Independent worker CLI; default paper, no network for status or demo replay."""
import argparse
from datetime import datetime, timedelta, timezone
import math
import json
from pathlib import Path
import sys

from ..config import load_config
from ..notifier import dispatch_notifications
from ..schwab_readonly import create_readonly_client, load_schwab_config, SchwabReadOnlyError
from .backtest import demo_fixture,load_jsonl,load_recorded_events,run_historical_backtest
from .config import load_ai_event_config, load_ai_event_secrets, read_ai_event_live_enabled, settings_override_path
from .etf_universe import get_forbidden_dual_etf_tickers
from .executor import LiveExecutor
from .monitor import EventTradingOrchestrator
from .notifier_cards import build_event_card
from .paper_broker import PaperBroker, plan_from_dict
from .risk import RiskManager
from .sources import SourceRegistry, configured_sources
from .storage import AiEventStore
from .technical import SchwabMarketData


def _show(data):
    print(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False))


def main(argv=None):
    parser=argparse.ArgumentParser(description='AI 短线事件监测与模拟交易')
    parser.add_argument('--config',default='ai_event_config.yaml')
    parser.add_argument('--dual-config',default='config.yaml')
    parser.add_argument('--env',default='.env')
    parser.add_argument('--state-dir',default='.schwab/state')
    parser.add_argument('--mode',choices=('paper','preview','live'))
    parser.add_argument('--confirm-live',action='store_true')
    parser.add_argument('--no-notify',action='store_true')
    parser.add_argument('--offline',action='store_true',help='不初始化嘉信客户端；不影响公共事件源')
    action=parser.add_mutually_exclusive_group(required=True)
    for name in ('once','daemon','check-exits','verify-broker','backtest','status','export-pit','premarket-scan','score-signals','export-alpaca-pit','alpaca-replay','shadow-report'):
        action.add_argument('--'+name,action='store_true')
    parser.add_argument('--force',action='store_true',help='仅模拟盘手动扫描，仍受调用配额限制')
    parser.add_argument('--events',type=Path,help='PIT 假设 JSONL')
    parser.add_argument('--bars',type=Path,help='PIT 行情 JSONL')
    parser.add_argument('--recorded',action='store_true',help='从 SQLite 读已记录的 BUY 决策')
    parser.add_argument('--event-id',help='使用已记录的计划做预检；不会认证生产保护能力')
    parser.add_argument('--days',type=int,default=60,help='时点回放导出区间，最多 60 个日历日')
    parser.add_argument('--out-dir',type=Path,help='时点回放私有数据目录，默认 state-dir/pit_replay')
    parser.add_argument('--min-move-pct',type=float,default=.15,help='方向代理的最小初始价格变化百分比')
    parser.add_argument('--run-sweep',action='store_true',help='导出后在同目录写入参数敏感性报告')
    parser.add_argument('--ai-research',action='store_true',help='使用同目录官方公开原文做独立 AI 研究，最多 40 次模型调用')
    args=parser.parse_args(argv)
    if args.force and not args.premarket_scan:
        parser.error('--force 仅用于 --premarket-scan')
    if (args.events or args.bars or args.recorded) and (not args.backtest or not args.bars or (bool(args.events)==args.recorded)):
        parser.error('PIT 回放需 --backtest --bars 并二选一 --events 或 --recorded')
    if args.verify_broker and not args.event_id:
        parser.error('--verify-broker 需要 --event-id')
    if args.export_pit and (not 1 <= args.days <= 60 or not math.isfinite(args.min_move_pct) or not 0 <= args.min_move_pct <= 100):
        parser.error('回放区间须为 1–60 日，最小涨跌幅须在 0–100 之间')
    if ((args.out_dir and not (args.export_alpaca_pit or args.alpaca_replay)) or args.days!=60 or args.min_move_pct!=.15) and not args.export_pit:
        parser.error('导出参数需要 --export-pit')
    if args.run_sweep and not (args.export_pit or args.backtest and args.events and args.bars):
        parser.error('扫描参数需要 --export-pit 或 --backtest --events --bars')
    if args.ai_research and (not (args.backtest and args.events and args.bars) or args.run_sweep or args.offline):
        parser.error('AI 研究需要 --backtest --events --bars，不可混用离线模式或参数扫描')
    now=datetime.now(timezone.utc)
    db=Path(args.state_dir)/'ai_event.db'
    try:
        cfg=load_ai_event_config(args.config,state_dir=args.state_dir)
        mode=args.mode or cfg.mode
        if (args.score_signals or args.premarket_scan) and (mode!='paper' or args.confirm_live or args.offline):
            parser.error('联网扫描仅允许 paper 模式')
        if args.shadow_report:
            from .shadow_sim import ShadowStore
            shadow = ShadowStore(Path(args.state_dir)/'ai_event_shadow.db',create=False)
            integrity = shadow.verify_integrity()
            report = shadow.dashboard_summary(now) if integrity['ok'] else None
            _show(dict(integrity=integrity,report=report))
            return int(not integrity['ok'])
        if args.status:
            store=AiEventStore(db,create=False)
            metrics=store.dashboard(now)
            override=settings_override_path(args.state_dir)
            _show(dict(mode=mode,live_enabled=read_ai_event_live_enabled(args.env),
                       state_exists=db.exists(),pending_sources=metrics['sources'],flags=metrics['flags'],
                       has_overrides=override.exists(),settings_override_path=override.name,
                       last_config_sync=metrics['last_config_sync']))
            return 0
        dual=load_config(args.dual_config,env_path=args.env)
        if args.alpaca_replay or args.export_alpaca_pit:
            from .pit_export import export_alpaca_pit,run_alpaca_offline_pit_replay
            if mode!='paper' or args.confirm_live or (args.export_alpaca_pit and args.offline):
                parser.error('仅模拟研究，离线模式禁止下载')
            out=args.out_dir or Path(args.state_dir)/'pit_replay'
            forbidden=get_forbidden_dual_etf_tickers(dual)
            if args.alpaca_replay:
                report=run_alpaca_offline_pit_replay(out,cfg,forbidden=forbidden)
                _show(dict(days=report['trading_days'],rules=report['rule_counts']))
            else:
                client=create_readonly_client(load_schwab_config(args.env),auth_mode='existing')
                _show(export_alpaca_pit(out,load_ai_event_secrets(args.env),client,forbidden=forbidden))
            return 0
        if args.export_pit:
            from .pit_export import export_pit

            if args.offline:
                print('BROKER_CLIENT_REQUIRED',file=sys.stderr)
                return 1
            try:
                client=create_readonly_client(load_schwab_config(args.env),auth_mode='existing')
            except (SchwabReadOnlyError,ValueError,OSError):
                print('BROKER_CLIENT_REQUIRED',file=sys.stderr)
                return 1
            out=args.out_dir or Path(args.state_dir)/'pit_replay'
            manifest=export_pit(client,load_ai_event_secrets(args.env).sec_edgar_user_agent,
                now-timedelta(days=args.days),now,out,cfg,min_move_pct=args.min_move_pct,
                forbidden=get_forbidden_dual_etf_tickers(dual),run_sweep=args.run_sweep)
            summary={k:manifest[k] for k in ('dataset','official_events_by_source','replay_events','skipped')}
            _show(summary)
            return 0
        if args.ai_research:
            from .pit_export import load_catalysts, run_ai_text_research

            folder=args.events.parent
            result=run_ai_text_research(load_catalysts(folder/'catalysts.jsonl'),load_jsonl(args.bars,bars=True),
                                        cfg,args.env,load_ai_event_secrets(args.env),folder,
                                        forbidden=get_forbidden_dual_etf_tickers(dual),proxy_events=load_jsonl(args.events))
            _show(result)
            failures=result['status_counts'].get('MODEL_UNAVAILABLE',0)+result['status_counts'].get('AI_NOT_CONFIGURED',0)
            return int(bool(result['official_fetch_halt']) or failures>result['llm_calls']*.2)
        store=AiEventStore(db)
        if args.backtest:
            if args.bars:
                events=load_recorded_events(store) if args.recorded else load_jsonl(args.events)
                bars=load_jsonl(args.bars,bars=True)
                label='RECORDED_BUY_SUBSET_PIT_REPLAY' if args.recorded else 'USER_SUPPLIED_PIT_REPLAY'
            else:
                events,bars=demo_fixture()
                label='SYNTHETIC_DEMO_FIXTURE'
            forbidden=get_forbidden_dual_etf_tickers(dual)
            if args.run_sweep:
                from .pit_export import write_replay_report

                folder=args.events.parent
                manifest_path=folder/'manifest.json'
                manifest=None
                if args.events.name=='events.jsonl' and args.bars.resolve()==(folder/'bars.jsonl').resolve() and manifest_path.is_file():
                    manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
                baseline=write_replay_report(folder,events,bars,cfg,forbidden=forbidden,manifest=manifest)
                baseline['dataset']=label
                store.save_backtest(baseline)
                _show(baseline)
                return 0
            result=run_historical_backtest(events,bars,cfg,dataset=label,forbidden=forbidden)
            store.save_backtest(result)
            _show(result.to_dict())
            return 0
        secrets=load_ai_event_secrets(args.env)
        client=None
        if not args.offline:
            try:
                client=create_readonly_client(load_schwab_config(args.env),auth_mode='existing')
            except (SchwabReadOnlyError,ValueError,OSError):
                pass
        if (mode in ('live','preview') or args.verify_broker) and client is None:
            raise ValueError('BROKER_CLIENT_REQUIRED')
        market=SchwabMarketData(client,dual) if client else None
        risk=RiskManager(store,cfg,dual)
        paper=PaperBroker(store,cfg,risk)
        def notify(code,event_id):
            if not args.no_notify:
                dispatch_notifications(build_event_card(code,event_id),dual.notifications)
        ex=LiveExecutor(client,cfg,dual,secrets,store,risk,args.env,market.quote,confirm=args.confirm_live,alert=notify) if client else None
        if args.verify_broker:
            with store.connect() as conn:
                p=next(iter(store._payloads(conn,'SELECT payload FROM trade_plans WHERE id=?',(args.event_id,))),None)
            if not p or p['action']!='BUY':
                raise ValueError('BUY_PLAN_REQUIRED')
            _show({'result':ex.verify_broker_capabilities(plan_from_dict(p))})
            return 0
        if mode=='live':
            ex._scope()
            if not args.confirm_live and not args.check_exits:
                raise ValueError('LIVE_CONFIRMATION_REQUIRED')
        worker=EventTradingOrchestrator(store,cfg,secrets,SourceRegistry(configured_sources(secrets),store,cfg.filter),paper,
                                         market=market,executor=ex,mode=mode,env=args.env,alert=notify,config_path=args.config,state_dir=args.state_dir)
        if args.score_signals:
            report=worker.score_signals()
            _show(report)
            return 0 if report.get('ok',True) else 1
        if args.premarket_scan:
            report=worker.run_premarket_briefing(force=args.force)
            _show(report)
            return int(report['status']!='COMPLETED')
        if args.daemon:
            with store.lock('ai_event_monitor.lock'):
                worker.run_daemon()
        elif args.check_exits:
            worker.check_exits(now)
        else:
            with store.lock('ai_event_monitor.lock'):
                result=worker.run_once()
            _show({'mode':mode,'ingested':result['ingested'],'decision_count':len(result['decisions'])})
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        # Credentials and URLs can appear in dependency exceptions; don't print their text.
        print(f'AI 短线操作未完成（{type(exc).__name__}）。请核对独立配置、数据源与验收状态。',file=sys.stderr)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
