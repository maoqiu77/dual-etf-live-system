"""Regression tests derived from the 377dd5e audit; fixtures only, no broker or network."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from datetime import timedelta as td
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from dual_etf_live.ai_event import backtest as bt
from dual_etf_live.ai_event import cli, decision, monitor
from dual_etf_live.ai_event import pit_export as pit
from dual_etf_live.ai_event import scoreboard as sc
from dual_etf_live.ai_event import web_search as web
from dual_etf_live.ai_event.config import (
    AiEventSecrets,
    load_ai_event_secrets,
    resolve_ai_llm_config,
)
from dual_etf_live.ai_event.models import (
    EventCluster,
    LatencyMetrics,
    MacroFilterResult,
    PricedInAssessment,
    VerificationBundle,
    utcstamp,
)
from dual_etf_live.ai_event.storage import AiEventStore
from dual_etf_live.ai_event.technical import Bar
from dual_etf_live.calendar_utils import (
    TZ_ET,
)
from tests import test_ai_event_execution_and_risk as broker_fixtures
from tests import test_ops_panel as panel_fixtures
from tests.test_ai_event_execution_and_risk import plan, quote
from tests.test_ai_event_monitor import event
from tests.test_ai_event_web_search import (
    ASSET,
    CFG,
    DATA,
    EVENT,
    NOW,
    PRE,
    SECRET,
    URL,
    WS,
    reply,
    sender,
    worker,
)

# Publish the existing isolated pytest fixtures without changing their source.
fixture = broker_fixtures.fixture
rsa, panel = panel_fixtures.rsa, panel_fixtures.panel

STEP = sc.STEP
UTC = timezone.utc


def et(hm, day="2025-02-03"):
    return datetime.fromisoformat(day + "T" + hm).replace(tzinfo=TZ_ET).astimezone(UTC)


def bar(end, px=100.0, *, opening=None, low=None, high=None, vol=100):
    o = px if opening is None else opening
    return Bar(
        end - STEP,
        end,
        o,
        max(o, px) if high is None else high,
        min(o, px) if low is None else low,
        px,
        vol,
    )


def wire(w, monkeypatch, *, published=None, at=NOW, direction="LONG", stance=None, paths=None):
    obj = dict(
        summary="sample",
        source_url=URL,
        source_org="issuer",
        verified=True,
        stance=stance or direction,
        confidence=0.9,
        first_published_at=(published or at - td(seconds=30)).isoformat(),
        assets=[dict(ASSET, direction=direction)],
        paths=["growth"] if paths is None else paths,
        risks=[],
        pricing_hypothesis="gap",
    )
    post = sender(obj)
    monkeypatch.setattr(web.requests, "post", post)
    e = event(
        source="alpaca",
        tier="wire",
        title="NVDA earnings",
        url=URL,
        published_at=at - td(seconds=20),
        received_at=at,
    )
    w.registry.persist("alpaca", [e], {}, at)
    return post


def open_position(fixture, **extra):
    assert fixture.paper.submit(plan(**extra), NOW) == "WORKING"
    t = NOW + td(seconds=5)
    assert fixture.paper.reconcile_open_positions(lambda _: quote(t, 99.4, 99.5), t) == ["OPEN"]
    return t


def get_position(fixture):
    with fixture.store.connect() as db:
        return json.loads(db.execute("SELECT payload FROM positions LIMIT 1").fetchone()[0])


def test_H1_key_binding(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("LLM_", "AI_EVENT_LLM_")):
            monkeypatch.delenv(key)
    env = tmp_path / "local.env"
    env.write_text(
        "LLM_BASE_URL=https://legacy.example/v1\nLLM_API_KEY=fixture_a\nAI_EVENT_LLM_API_KEY=fixture_b\n"
    )
    cfg = resolve_ai_llm_config(env, load_ai_event_secrets(env))
    assert not cfg.enabled
    # A base-only override to a different service does reject the general key.
    assert not resolve_ai_llm_config(
        env, AiEventSecrets(ai_event_llm_base_url="https://other.example")
    ).enabled
    assert not resolve_ai_llm_config(env, AiEventSecrets()).enabled
    assert resolve_ai_llm_config(env, AiEventSecrets(ai_event_llm_use_shared="true")).api_key == "fixture_a"
    # A process-only endpoint or key never pairs with a file-only counterpart.
    monkeypatch.setenv("LLM_BASE_URL", "https://process.example/v1")
    mixed = resolve_ai_llm_config(env, load_ai_event_secrets(env))
    assert not mixed.enabled
    assert not resolve_ai_llm_config(env, AiEventSecrets(ai_event_llm_use_shared="true")).enabled
    monkeypatch.setenv("AI_EVENT_LLM_BASE_URL", "https://process.example/v1")
    assert not resolve_ai_llm_config(env, load_ai_event_secrets(env)).enabled


def test_H2_uncited_source_cannot_become_verified(fixture, monkeypatch):
    w = worker(fixture)
    extra = "https://other.example/release"
    obj = dict(DATA, recent_events=[dict(EVENT, source_url=extra)])
    payload = reply(obj)
    payload["output"][0]["action"]["sources"].append({"url": extra})
    post = sender()
    post.return_value.json.return_value = payload
    monkeypatch.setattr(web.requests, "post", post)
    monkeypatch.setattr(web.requests, "get", Mock(side_effect=AssertionError("unexpected GET")))
    assert w.run_premarket_briefing(lambda: PRE)["watchlist_count"] == 0
    assert post.call_count == 1 and not post.call_args.kwargs["allow_redirects"]
    d = w.store.dashboard(PRE)
    assert not d["analyses"] and not d["plans"]
    assert d["recent_catalysts"][0]["source_url"] == ""
    assert web.inspect_web_search_response(200, payload)["matched_citations"] == (URL,)
    assert not web.requests.get.called


def test_H2_url_identity_and_implicit_event_zero(tmp_path):
    assert web._url(URL + "?ref=one") != web._url(URL + "?ref=two")
    assert web._url(URL + "?key=&ref=x&utm_source=y") == URL + "?key=&ref=x"
    a = dict(ASSET)
    del a["event_index"]
    r = web.run_premarket_web_search(
        PRE, tmp_path / "noenv", SECRET, WS, post=sender(dict(DATA, watchlist=[a]))
    )
    assert not r.ok and r.error=="WEB_SEARCH_OUTPUT_REJECTED"


@pytest.mark.parametrize(
    "offset,accepted", [(30, False), (60, False), (61, False), (-2701, False), (-2700, True)]
)
def test_H3_future_publication(fixture, monkeypatch, offset, accepted):
    w = worker(fixture)
    wire(w, monkeypatch, published=NOW + td(seconds=offset))
    (p,) = w.analyze_pending(lambda: NOW)
    assert bool(w.store.current_watchlist_map()) == accepted
    assert (p.reason == "WEB_SEARCH_STALE_EVENT") != accepted


@pytest.mark.parametrize("time,accepted", [("09:59:59", True), ("10:00", False)])
def test_M1_overnight_exception(fixture, monkeypatch, time, accepted):
    w = worker(fixture)
    t = et(time)
    wire(w, monkeypatch, published=et("08:00"), at=t)
    w.analyze_pending(lambda: t)
    assert bool(w.store.current_watchlist_map()) == accepted


def test_H4_watch_with_no_paths_keeps_position(fixture, monkeypatch):
    w = worker(fixture)
    t = open_position(fixture) + td(seconds=2)
    wire(w, monkeypatch, at=t, direction="SHORT", stance="WATCH", paths=[])
    w.market = NS(quote=lambda s: quote(t, 99, 99.01), bars=Mock())
    monkeypatch.setattr(
        monitor, "assess_asset_price", lambda *a, **k: (PricedInAssessment("FRESH"), None, "")
    )
    (p,) = w.analyze_pending(lambda: t)
    d = w.store.dashboard(t)
    assert p.reason == "ANALYSIS_WATCH" and d["analyses"][0]["analysis"]["stance"] == "WATCH"
    assert not d["watchlist"] and not d["reviews"] and get_position(fixture)["state"]=="OPEN"


def test_M2_weekend_missing_prior_session():
    now = et("09:35")
    pub = et("12:00", "2025-02-02")
    thu = et("16:00", "2025-01-30")
    fri = et("16:00", "2025-01-31")

    def run(include_friday):
        def bars(s, t, *, intraday):
            if not intraday:
                return [bar(pub - td(days=i), high=101, low=99) for i in range(25, 2, -1)]
            return (
                [bar(thu)]
                + ([bar(fri, 105 if s == "NVDA" else 100)] if include_friday else [])
                + [bar(now, 105 if s == "NVDA" else 100)]
            )

        return decision.assess_asset_price(
            "NVDA", "LONG", pub, lambda s: quote(now, 105, 105.01), bars, CFG, now, premarket=True
        )

    assert run(True)[0].status == "FRESH"
    assessment, _, failure = run(False)
    assert assessment is None and failure == "MISSING_EVENT_REFERENCE_OR_QUOTE"


def test_M3_force_preserves_scheduled_slot(fixture, monkeypatch):
    w = worker(fixture)
    t = et("08:00")
    post = sender(dict(DATA, recent_events=[dict(EVENT, event_time=et("07:50").isoformat())]))
    monkeypatch.setattr(web.requests, "post", post)
    assert w.run_premarket_briefing(lambda: t, force=True)["status"] == "COMPLETED"
    assert not w.store.dashboard(t)["watchlist"]
    assert w.run_premarket_briefing(lambda: PRE)["status"] == "COMPLETED"
    d = w.store.dashboard(PRE)
    assert len(d["watchlist"]) == 2 and len(d["plans"])==1 and post.call_count == 2


def test_M3_force_weekend_cannot_arm_exit(fixture, monkeypatch):
    w = worker(fixture)
    friday = et("11:00", "2025-02-07")
    p = plan(
        created_at=friday,
        entry_deadline=friday + td(seconds=90),
        exit_deadline=et("15:45", "2025-02-10"),
    )
    assert fixture.paper.submit(p, friday) == "WORKING"
    fill = friday + td(seconds=5)
    assert fixture.paper.reconcile_open_positions(lambda _: quote(fill, 99.4, 99.5), fill) == ["OPEN"]
    t = et("10:00", "2025-02-08")
    post = sender(
        dict(
            DATA,
            recent_events=[dict(EVENT, event_time=(t - td(minutes=3)).isoformat())],
            watchlist=[dict(ASSET, direction="SHORT")],
        )
    )
    monkeypatch.setattr(web.requests, "post", post)
    assert w.run_premarket_briefing(lambda: t, force=True)["status"] == "COMPLETED"
    assert not get_position(fixture).get("reversal_exit_pending")
    assert not w.store.dashboard(t)["reviews"]


def test_H5_pending_exit_survives_weaker_opposite_signal(fixture):
    t = open_position(fixture) + td(seconds=1)
    b = fixture.paper
    assert b.handle_thesis_change("NVDA", "SHORT", 0.91, now=t) == "PENDING_REVERSAL_CLOSE"
    assert get_position(fixture)["reversal_exit_pending"]
    assert b.handle_thesis_change("NVDA", "SHORT", 0.60, now=t + td(seconds=1)) == "REVERSAL_WATCH_ONLY"
    assert get_position(fixture).get("reversal_exit_pending")
    assert b.handle_thesis_change("NVDA", "WATCH", .95, now=t+td(seconds=2))=="WATCH_WARNING"
    assert get_position(fixture).get("reversal_exit_pending")
    t += td(seconds=3)
    b.reconcile_open_positions(lambda _: quote(t, 99, 99.01), t)
    assert get_position(fixture)["state"] == "CLOSED"


@pytest.mark.parametrize(
    "direction,ticker,leverage,reverse", [("LONG", "NVDL", 2, "SHORT"), ("SHORT", "NVD", -2, "LONG")]
)
def test_H6_reversal_rejects_pre_entry_pre_trigger_and_shallow_quotes(fixture,direction,ticker,leverage,reverse):
    entry=open_position(fixture,direction=direction,ticker=ticker,leverage=leverage,qty=2)
    b=fixture.paper
    trigger=entry+td(seconds=3)
    assert b.handle_thesis_change('NVDA',reverse,.91,now=trigger,
                 quote_fetcher=lambda _:quote(NOW,102,102.1))=='PENDING_REVERSAL_CLOSE'
    t=trigger+td(seconds=2)
    assert b.reconcile_open_positions(lambda _:quote(trigger-td(seconds=1),99,100),t)==[]
    shallow=quote(t,102,102.1)
    shallow.bid_size=1
    assert b.reconcile_open_positions(lambda _:shallow,t)==[]
    assert get_position(fixture)['reversal_exit_pending']
    assert b.reconcile_open_positions(lambda _:quote(t,102,102.1),t)==['CLOSED']
    row=get_position(fixture)
    assert row['pnl']==round((102*(1-.0008)-row['entry'])*2-.04,4)
    assert b.handle_thesis_change('NVDA',reverse,.91,now=t)=='NONE'
    assert len(fixture.store.dashboard(t)['reviews'])==1


def test_H6_pending_rejects_premarket_quote_after_bell(fixture):
    open_position(fixture, exit_deadline=NOW + td(days=1))
    b = fixture.paper
    assert b.handle_thesis_change("NVDA", "SHORT", 0.9, now=et("17:00")) == "PENDING_REVERSAL_CLOSE"
    pre = et("09:29:58", "2025-02-04")
    t = pre + td(seconds=3)
    assert b.reconcile_open_positions(lambda _: quote(pre, 99.0, 99.1), t) == []
    assert b.reconcile_open_positions(lambda _: quote(t, 99.0, 99.1), t) == ["CLOSED"]
    assert fixture.store.dashboard(t)["reviews"][0]["exit_reason"] == "THESIS_REVERSAL"


def test_M4_alert_only_never_cancels(fixture):
    b=fixture.paper
    assert b.submit(plan(),NOW)=='WORKING'
    assert b.handle_thesis_change('NVDA','SHORT',.1,now=NOW+td(seconds=1),policy='alert_only')=='ALERT_ONLY'
    assert get_position(fixture)['state']=='WORKING'


def test_M4_short_cooldown_after_cancel(fixture):
    b = fixture.paper
    b.risk.cfg = replace(CFG, risk=replace(CFG.risk, cooldown_minutes_per_ticker=1))
    assert b.submit(plan(), NOW) == "WORKING"
    t = NOW + td(seconds=65)
    assert b.handle_thesis_change("NVDA", "SHORT", 0.91, now=t) == "CANCELED_WORKING"
    assert (
        b.submit(plan(event_id="inverse", ticker="NVD", leverage=-2, direction="SHORT"), t) == "UNDERLYING_COOLDOWN"
    )


def test_M4_close_and_flip_rejected(fixture,tmp_path):
    from dual_etf_live.ai_event.config import load_ai_event_config
    cfg=tmp_path/'invalid.yaml'
    cfg.write_text('web_search:\n  reversal_policy: close_and_flip\n')
    with pytest.raises(ValueError):
        load_ai_event_config(cfg)
    with pytest.raises(ValueError,match='UNSUPPORTED_REVERSAL_POLICY'):
        fixture.paper.handle_thesis_change('NVDA','SHORT',.9,policy='close_and_flip',now=NOW)


def watch_row(at=NOW, sym="NVDA", side="LONG", days=1, key="signal"):
    return sc.make_watchlist_outcome(
        dict(ASSET, underlying=sym, direction=side, hold_days=days),
        trigger_kind="INTRADAY",
        trigger_event_id=key,
        recorded_at=at-td(microseconds=1),
    )


def score_path(*, asset_vol=100, side="LONG", missing=(), final=None, at=NOW):
    # Close 7 is the first close beyond the 6-bar range, and bar 8 is the putative entry.
    bars = [
        bar(at + i * STEP, (102 if side == "LONG" else 98) if i == 7 else 100.0)
        for i in range(-1, 65)
        if i not in missing
    ]
    ticker = "NVDL" if side == "LONG" else "NVD"
    proxy = [bar(at + i * STEP, 50.0, vol=(asset_vol if i == 8 else 100)) for i in range(-1, 65) if i not in missing]

    def px(s, intra):
        return {b.end: b for b in (proxy if s == ticker else bars) if intra}

    row = watch_row(at=at, side=side)
    sc.score_row(row, px, final or et("16:00"), cfg=CFG)
    return row["postmortem"]["variants"]


@pytest.mark.parametrize("side,etf", [("LONG", "NVDL"), ("SHORT", "NVD")])
def test_H7_future_volume_cannot_change_instrument(side, etf):
    before = score_path(side=side, final=NOW + 7 * STEP)["D_RANGE_BREAK"]
    assert not before["triggered"]
    v = score_path(side=side, asset_vol=100)["D_RANGE_BREAK"]
    z = score_path(side=side, asset_vol=0)["D_RANGE_BREAK"]
    assert v["entry_at"] == z["entry_at"] == et("11:35").isoformat()
    assert v["ticker"] == z["ticker"] == etf and z["status"] == "UNFILLED"
    assert abs(v["leverage"]) == abs(z["leverage"]) == 2


def test_M5_missing_entry_bars_do_not_shift_timing():
    variants = score_path(missing=(4, 8))
    assert variants["B_DELAY_15M"]["status"] == "MISSING_DATA"
    d = score_path(missing=(8,))["D_RANGE_BREAK"]
    assert d["entry_at"] == et("11:35").isoformat() and d["status"]=="MISSING_DATA"


def test_M5_missing_cross_not_deemed_no_trade():
    at = NOW
    bars = [bar(at + i * STEP) for i in range(7)]
    row = watch_row()
    sc.score_row(
        row, lambda s, i: {b.end: b for b in bars} if i else {}, et("16:00", "2025-02-04"), cfg=CFG
    )
    assert row["postmortem"]["variants"]["D_RANGE_BREAK"]["status"] == "MISSING_DATA"


def test_M5_same_boundary_and_partial_range():
    assert sc.anchor(et("11:00:00")) == (et("11:05"), "open")
    assert sc.anchor(et("11:00:00.000001")) == (et("11:05"), "open")
    assert sc.anchor(et("08:40")) == (et("09:35"), "close")
    at = et("15:55")
    tmr = et("09:30", "2025-02-04")
    bars = [bar(at + STEP), bar(tmr + STEP, 102.0), bar(tmr + 2 * STEP)]
    row = watch_row(at=et("15:54"))
    sc.score_row(row, lambda s, i: {b.end: b for b in bars} if i else {}, tmr + 2 * STEP, cfg=CFG)
    pm = row["postmortem"]
    assert pm.get("window_end") is None
    assert pm["variants"]["D_RANGE_BREAK"]["status"] == "PENDING"


def test_H8_close_entry_checks_next_bar_tp():
    at = et("09:35")
    bars = [bar(at), bar(at + STEP, 100, high=107), bar(at + 2 * STEP, 96, low=95)]
    cfg = replace(CFG, execution=replace(CFG.execution, stop_order_type="STOP"))
    v = sc._variant(watch_row(), at, "close", bars, None, None, NOW, cfg)
    assert v["exit_reason"] == "TAKE_PROFIT" and v["pnl_usd"] > 0
    assert v["entry_price"] * 1.05 < bars[1].high and bars[1].low > v["entry_price"] * 0.975


def hold_row(t=NOW, **extra):
    return (
        dict(
            original_exit_deadline=et("15:45").isoformat(),
            closed_at=t.isoformat(),
            original_stop=98.0,
            original_stop_limit=97.5,
            original_stop_order_type="STOP",
            original_target=104.0,
            stop_triggered=False,
            entry=100.0,
            qty=1,
            actual_pnl=0.0,
            settled_t3=False,
        )
        | extra
    )


def test_H8_known_open_before_stop():
    b = bar(NOW + STEP, 100, opening=106, high=107, low=96)
    row = hold_row()
    sc.replay_hold(row, [b], CFG, NOW + STEP)
    assert row["hold_exit_reason"] == "TAKE_PROFIT" and row["saved_pnl_usd"] == -3.96
    assert b.open > row["original_target"]
    cfg = replace(CFG, execution=replace(CFG.execution, stop_order_type="STOP"))
    v = sc._variant(
        watch_row(),
        NOW,
        "open",
        [bar(NOW + STEP), replace(b, start=NOW + STEP, end=NOW + 2 * STEP)],
        None,
        None,
        NOW + 2 * STEP,
        cfg,
    )
    assert v["exit_reason"] == "TAKE_PROFIT" and not v["exit_bar_extrema_uncertain"]
    assert v["mae_pct"] > -.1 and v["mfe_pct"] == 5.0


def test_M6_counterfactual_midbar_marks_unknown_path():
    row = hold_row(t=NOW + td(seconds=10))
    sc.replay_hold(
        row, [bar(NOW + STEP, 100, low=90), bar(NOW + 2 * STEP, 104, high=106)], CFG, NOW + 2 * STEP
    )
    assert row["hold_exit_reason"] == "AMBIGUOUS_MIDBAR" and "saved_pnl_usd" not in row
    assert row["hold_pnl_low"]<0<row["hold_pnl_high"]
    assert row["settled_t3"] and not row.get("missing_data")


def test_M6_after_deadline_replay_excluded():
    row = hold_row(t=et("15:46"))
    sc.replay_hold(row, [bar(et("15:50")), bar(et("15:55"))], CFG, et("16:00"))
    assert row["settled_t3"] and row["hold_counterfactual_status"]=="EXCLUDED_AFTER_DEADLINE"


def test_M7_repair_after_t3(fixture):
    t3 = et("16:00", "2025-02-06")
    t1 = et("16:00", "2025-02-04")
    book = fixture.store
    book.record_signal_outcome(watch_row())
    daily = [bar(t3, 103)]
    market = NS(bars=lambda s, t, *, intraday: [bar(NOW + STEP)] if intraday else daily)
    assert sc.settle_signal_outcomes(book, market, t3) == 1
    daily.append(bar(t1, 101))
    assert sc.settle_signal_outcomes(book, market, t3 + 3*STEP) == 0
    (row,) = book.all_signal_outcomes()
    assert row["settled_t1"] and row["settled_t3"]


def test_M7_score_starvation(fixture):
    for i in range(41):
        fixture.store.record_signal_outcome(
            watch_row(NOW + td(seconds=i), key=f"k{i}", sym="NVDA" if i < 40 else "TSLA")
        )
    market = NS(bars=Mock(return_value=[]))
    for delta in (td(days=5), td(days=10)):
        sc.settle_signal_outcomes(fixture.store, market, NOW + delta)
    assert any(c.args[0] == "TSLA" for c in market.bars.call_args_list)


def two_events(*, missing_first=False):
    # Both event decisions are recorded before 11:05. The first ETF has data through 11:00 in both cases.
    items = []
    bars = {}
    for n, s, t in [(1, "NVDA", "NVDL"), (2, "TSLA", "TSLL")]:
        items.append(bt.ReplayEvent(str(n), NOW, NOW + td(minutes=n), s, "LONG", t))
        for sym in [s, t]:
            bars[sym, "daily"] = [bar(NOW - td(days=i), high=101, low=99) for i in range(23, 1, -1)]
            bars[sym, "intraday"] = [bar(NOW)]
            if sym == "NVDL" and missing_first:
                continue
            bars[sym, "intraday"] += [
                bar(NOW + STEP),
                bar(NOW + 2 * STEP),
                bar(NOW + 3 * STEP, 111, opening=100, high=112),
            ]
    return items, bars


def test_H9_future_bar_cannot_change_preexisting_capacity():
    cfg = replace(CFG, risk=replace(CFG.risk, max_open_positions=1))
    events, bars = two_events()
    _, missing = two_events(missing_first=True)
    for k in bars:
        assert [b for b in bars[k] if b.end <= et("11:02")] == [
            b for b in missing[k] if b.end <= et("11:02")
        ]
    future = bt._replay(events, bars, cfg, 1, True, ())
    gap = bt._replay(events, missing, cfg, 1, True, ())
    assert future["risk_vetoes"] == {"POSITION_LIMIT": 1} and gap["risk_vetoes"] == {"POSITION_LIMIT": 1}
    assert future["filled"] == 1 and gap["filled"] == 0 and gap["unfilled"] == 1


def test_M8_recorded_horizon_counts_trading_days(fixture):
    plans = [
        (et("11:00"), et("15:45", "2025-02-04")),
        (et("11:00", "2025-02-07"), et("15:45", "2025-02-10")),
    ]
    for i, (start, end) in enumerate(plans):
        c = EventCluster(
            str(i),
            start,
            "headline",
            "earnings",
            ("NVDA",),
            90,
            "ANALYZED",
            (event(published_at=start, received_at=start),),
        )
        fixture.store.save_decision(
            c,
            VerificationBundle((), 0.9, True, "test"),
            monitor.watch("sample"),
            plan(
                event_id=str(i),
                created_at=start,
                entry_deadline=start + td(seconds=90),
                exit_deadline=end,
            ),
            LatencyMetrics(),
            upsert_cluster=True,
        )
    assert {e.id: e.hold_days for e in bt.load_recorded_events(fixture.store)} == {"0": 2, "1": 2}


def test_M8_daily_loss_limit_uses_completed_closes():
    cfg = replace(
        CFG,
        execution=replace(CFG.execution, stop_order_type="STOP"),
        risk=replace(CFG.risk, max_daily_loss_usd=1.0),
    )
    events, bars = two_events()
    bars["NVDL", "intraday"][3] = bar(NOW + 3 * STEP, 94, opening=100, low=93)
    events[1] = replace(events[1], available_at=NOW + td(minutes=16))
    for s in ("TSLA", "TSLL"):
        bars[s, "intraday"] = [bar(NOW + i * STEP) for i in range(6)] + [
            bar(NOW + 6 * STEP, 112.0, opening=100.0)
        ]
    first = bt._replay(events[:1], bars, cfg, 1, True, ())
    both = bt._replay(events, bars, cfg, 1, True, ())
    assert first["net_pnl_usd"] < -1.0 and both["filled"] == 1
    assert both["risk_vetoes"]=={"DAILY_LOSS_LIMIT":1}


def make_wire_folder(tmp_path,*,days=60):
    events,bars=two_events()
    start,end=NOW-td(days=days-3),NOW+td(days=3)
    pub=NOW-STEP
    bars['NVDA','intraday']=[bar(pub,99.8),*bars['NVDA','intraday']]
    pit.write_pit_export(tmp_path,[],[],bars,{},start,end,.15)
    news=pit.AlpacaCatalyst('wire-1','alpaca','NVDA',pub,URL,'NVDA beats earnings','original','earnings',75,
                           pub.isoformat(),pub.isoformat(),end.isoformat())
    proxy,_=pit.build_causal_replay_events([news],bars,end)
    assert len(proxy)==1
    pit._write(tmp_path/'alpaca_catalysts.jsonl',[asdict(news)],jsonl=True)
    pit._write(tmp_path/'alpaca_events.jsonl',map(asdict,proxy),jsonl=True)
    pit._write(tmp_path/'alpaca_extra_bars.jsonl',[],jsonl=True)
    pit.write_alpaca_pit_manifest(tmp_path,dict(start_utc=start,end_utc=end,kept_catalysts=1,replay_events=1))
    return news,events


def test_H10_edited_frozen_text_and_unlinked_proxy(tmp_path,monkeypatch):
    news,events=make_wire_folder(tmp_path)
    def deny(*args,**kwargs): pytest.fail('offline replay attempted network access')
    monkeypatch.setattr(pit,'analyze_event',deny)
    monkeypatch.setattr(pit,'get_body',deny)
    monkeypatch.setattr(cli,'create_readonly_client',deny)
    args=['--alpaca-replay','--offline','--out-dir',str(tmp_path),'--env',str(tmp_path/'noenv')]
    assert cli.main(args)==0
    report=json.loads((tmp_path/'alpaca_pit_report.json').read_text())
    assert report['rule_counts']=={'LONG':1} and not report['strict_pit']
    manifest=report['manifest']
    news_file=tmp_path/'alpaca_catalysts.jsonl'
    pit._write(news_file,[asdict(replace(news,headline='NVDA cuts guidance'))],jsonl=True)
    with pytest.raises(ValueError,match='INTEGRITY_MISMATCH'):
        pit.run_alpaca_offline_pit_replay(tmp_path,CFG)
    pit._write(news_file,[asdict(news)],jsonl=True)
    pit._write(tmp_path/'alpaca_events.jsonl',[asdict(replace(events[1],id='unrelated-id'))],jsonl=True)
    with pytest.raises(ValueError,match='INTEGRITY_MISMATCH'):
        pit.run_alpaca_offline_pit_replay(tmp_path,CFG)
    pit.write_alpaca_pit_manifest(tmp_path,manifest)
    with pytest.raises(ValueError,match='UNLINKED_PROXY_EVENT'):
        pit.run_alpaca_offline_pit_replay(tmp_path,CFG)


def test_H10_window_restricted_to_sixty_days(tmp_path):
    make_wire_folder(tmp_path,days=90)
    with pytest.raises(ValueError,match='WINDOW_EXCEEDS_LIMIT'):
        pit.run_alpaca_offline_pit_replay(tmp_path,CFG)


def test_H10_snapshot_selection_uses_future_edit():
    row = dict(
        id=1,
        created_at=NOW.isoformat(),
        updated_at=NOW.isoformat(),
        headline="NVDA beats earnings",
        summary="x",
        symbols=["NVDA"],
    )

    def fetch(x):
        return pit.fetch_alpaca_historical_news(
            "fixture",
            "fixture",
            PRE,
            NOW + STEP,
            fetcher=Mock(return_value=(200, {}, json.dumps(dict(news=[x])))),
            limiter=Mock(),
        )

    assert len(fetch(row)[0]) == 1
    after, stats = fetch(dict(row, updated_at=(NOW + td(days=1)).isoformat()))
    assert not after and stats["skipped_edited"] == 1


@contextmanager
def busy_file(store, name="ai_event_paper.lock"):
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with store.lock(name):
            ready.set()
            release.wait(12)

    with ThreadPoolExecutor(1) as pool:
        f = pool.submit(hold)
        try:
            assert ready.wait(5)
            yield
        finally:
            release.set()
            f.result(timeout=5)


def test_H11_completed_web_result_retried(fixture, monkeypatch):
    w = worker(fixture)
    t = NOW + td(seconds=3)
    assert fixture.paper.submit(plan(), NOW) == "WORKING"
    post = wire(w, monkeypatch, at=t, direction="SHORT")
    with busy_file(fixture.store):
        with pytest.raises(BlockingIOError):
            w.analyze_pending(lambda: t)
    assert w.store.has_completed_briefing("intraday_web_search", t.date().isoformat())
    assert w.store.pending() and not w.store.current_watchlist_map()
    (out,) = w.analyze_pending(lambda: t + td(seconds=5))
    assert post.call_count == 1 and out.reason == "MARKET_DATA_NOT_CONFIGURED"
    assert not w.store.pending() and get_position(fixture)["state"] == "EXPIRED"


def test_H11_paper_failure_does_not_skip_live_check(fixture):
    w = worker(fixture)
    w.mode = "live"
    w.executor = Mock()
    w.market = Mock()
    w.paper = Mock()
    w.paper.reconcile_open_positions.side_effect = BlockingIOError
    with pytest.raises(BlockingIOError):
        w.check_exits(NOW)
    w.executor.reconcile_live_positions.assert_called_once_with(NOW)


def test_H11_slow_quote_does_not_lock_other_symbols(fixture):
    b = fixture.paper
    assert b.submit(plan(), NOW) == "WORKING"
    assert b.submit(plan(event_id="tsla", ticker="TSLL", underlying="TSLA"), NOW) == "WORKING"
    first = threading.Event()
    gate = threading.Event()
    calls = []

    def quotes(s):
        calls.append(s)
        first.set()
        gate.wait(5)
        return None

    with ThreadPoolExecutor(1) as pool:
        f = pool.submit(b.reconcile_open_positions, quotes, NOW + td(seconds=3))
        try:
            assert first.wait(3)
            assert b.handle_thesis_change("TSLA", "SHORT", 0.99, now=NOW + td(seconds=4))=="CANCELED_WORKING"
        finally:
            gate.set()
            f.result(timeout=3)
    assert len(calls) == 2


def test_H12_new_thesis_blocks_old_plan(fixture, monkeypatch):
    w = worker(fixture)
    w.market = Mock()
    now = et("09:36")
    old = dict(
        ASSET, event_time=EVENT["event_time"], source_org="issuer", event_title="release", source_url=URL, verified_citation=True
    )
    w._sync_watchlist([old], "PREMARKET", "morning", PRE)
    w._defer_pool(old, PRE.date().isoformat(), PRE, "model", "morning")
    checking = threading.Event()
    gate = threading.Event()

    def hold_plan(c, *args):
        checking.set()
        gate.wait(5)
        return plan(
            event_id=c.id, created_at=now, entry_deadline=now + td(seconds=90), exit_deadline=et("15:45")
        )

    monkeypatch.setattr(monitor, "build_trade_plan", hold_plan)
    with ThreadPoolExecutor(1) as pool:
        f = pool.submit(w._review_open, lambda: now + td(seconds=2) if gate.is_set() else now)
        try:
            assert checking.wait(3)
            w._sync_watchlist([dict(old, direction="SHORT")], "INTRADAY", "later", now + td(seconds=1))
        finally:
            gate.set()
            f.result(timeout=3)
    assert w.store.current_watchlist_map()["NVDA"]["direction"] == "SHORT"
    assert not w.store.dashboard(now)["positions"]
    assert w.store.dashboard(now)["plans"][0]["reason"]=="THESIS_SUPERSEDED"


def test_H13_sqlite_busy_freezes_and_recovers_watchdog(fixture,monkeypatch):
    w=worker(fixture)
    t=open_position(fixture)+td(seconds=3)
    w.market=NS(quote=lambda s:quote(t,105,105.1))
    monkeypatch.setattr(monitor,'utcnow',lambda:t)
    for method in ('run_premarket_briefing','score_signals','_review_open','analyze_pending','update_calendar'):
        monkeypatch.setattr(w,method,lambda *args: None)
    monkeypatch.setattr(monitor.signal,'signal',lambda *args: None)
    caught=[]
    monkeypatch.setattr(threading,'excepthook',caught.append)
    daemon=threading.Thread(target=w.run_daemon,daemon=True)

    def wait_for(predicate,seconds):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            if predicate(): return True
            threading.Event().wait(.02)
        return False

    try:
        with fixture.store.connect(write=True):
            daemon.start()
            assert wait_for(lambda:w._entry_frozen_reason=='EXIT_WATCHDOG_UNHEALTHY',7)
            assert w._entries_frozen()
            log=fixture.store.path.parent/'ai_event_fallback.log'
            assert wait_for(log.exists,7)
            assert 'OperationalError' in log.read_text()
            assert get_position(fixture)['state']=='OPEN'
        assert wait_for(lambda:get_position(fixture)['state']=='CLOSED' and not w._entries_frozen(),10)
        assert not caught and daemon.is_alive()
    finally:
        w.stop.set()
        w.wake.set()
        daemon.join(5)


def test_quota_concurrent_web_attempts(fixture):
    w = worker(fixture)

    def take(i):
        try:
            return w._reserve(NOW, str(i), "intraday_web_search")
        except BlockingIOError:
            return False

    with ThreadPoolExecutor(12) as pool:
        taken = sum(pool.map(take, range(24)))
    taken += sum(take(i) for i in range(24, 30))
    assert w.store.web_search_quota_usage(NOW)["hour_count"] == taken == 4
    with busy_file(w.store, "ai_event_quota.lock"):
        with pytest.raises(BlockingIOError):
            w._reserve(NOW, "busy", "intraday_web_search")


def test_H3_reprint_cannot_override_verified_expiration(fixture, monkeypatch):
    w = worker(fixture)
    original = NOW - td(minutes=44)
    post = wire(w, monkeypatch, published=original)
    current = [NOW]
    opening = et("09:30")

    def quotes(s):
        if s in ("NVDA", "NVDL"):
            return quote(current[0], 100.02, 100.04)

    def history(s, t, *, intraday):
        if intraday:
            return [bar(opening + STEP * i, high=100.1, low=99.9) for i in range(-30, 19)]
        return [bar(opening - td(days=i), high=101, low=99) for i in range(25, 0, -1)]

    w.market = NS(
        quote=quotes,
        bars=history,
        macro_filter=lambda t: MacroFilterResult("NORMAL_BULL", ("LONG", "SHORT"), max_days=3),
    )
    with monkeypatch.context() as first:
        first.setattr(
            decision, "compute_technical_snapshot", lambda *args, **kwargs: NS(timing="UNFAVORABLE")
        )
        (p,) = w.analyze_pending(lambda: current[0])
        assert p.reason == "WAIT_FOR_ENTRY_TIMING"
    current[0] = t = NOW + td(minutes=2)
    raw = event(
        source="alpaca",
        tier="wire",
        external_id="other",
        title="NVDA earnings",
        url=URL,
        published_at=t - td(seconds=20),
        received_at=t,
    )
    assert w.registry.persist("alpaca", [raw], {}, t) == 1
    w._review_open(lambda: t)
    d = w.store.dashboard(t)
    assert len(d["events"]) == 1 and len(d["events"][0]["evidence"]) == 2 and post.call_count == 1
    assert utcstamp(d["analyses"][0]["verification"]["evidence"][0]["published_at"]) == original
    assert utcstamp(d["events"][0]["first_published_at"])==original
    assert d["plans"][0]["reason"]=="EVENT_EXPIRED_OR_UNKNOWN_TIME"
    assert not d["positions"]


def test_M9_stale_snapshot_preserves_merged_evidence(fixture, monkeypatch):
    w = worker(fixture)
    post = wire(w, monkeypatch)
    original = post.return_value

    def while_waiting(*args, **kwargs):
        second = event(
            source="alpaca",
            tier="wire",
            external_id="other",
            title="NVDA earnings",
            url=URL,
            published_at=NOW - td(seconds=5),
            received_at=NOW,
        )
        assert w.registry.persist("alpaca", [second], {}, NOW) == 1
        assert len(w.store.pending()[0]["evidence"]) == 2
        return original

    post.side_effect = while_waiting
    w.analyze_pending(lambda: NOW)
    with w.store.connect() as db:
        assert db.execute("select count(*) from raw_events").fetchone()[0] == 2
    assert len(w.store.dashboard(NOW)["events"][0]["evidence"]) == 2


def test_M9_older_update_cannot_replace_latest(fixture):
    s = fixture.store
    s.apply_watchlist_updates(
        [dict(ASSET, direction="SHORT")],
        trigger_kind="INTRADAY",
        trigger_event_id="new",
        now=NOW + td(seconds=1),
    )
    s.apply_watchlist_updates([ASSET], trigger_kind="PREMARKET", trigger_event_id="old", now=NOW)
    assert s.current_watchlist_map()["NVDA"]["trigger_event_id"] == "new"


def test_M10_formal_result_repairs_backfill_without_losing_returns(fixture):
    store=fixture.store
    row=watch_row(key='rescued')
    store.record_signal_outcome(dict(row,backfilled=True,settled_t1=True,directional_score_t1_pct=2.))
    store.record_signal_outcome(dict(row,legacy_would_stall=True))
    store.update_signal_outcome(row['id'],dict(legacy_would_stall=False))
    saved,=store.all_signal_outcomes()
    assert saved['legacy_would_stall'] and not saved['backfilled']
    assert saved['settled_t1'] and saved['directional_score_t1_pct']==2.


def test_H10_submicrosecond_edit_detected():
    record = dict(
        id=1,
        created_at="2025-02-03T15:00:00.123456001Z",
        updated_at="2025-02-03T15:00:00.123456999Z",
        headline="NVDA beats earnings",
        summary="x",
        symbols=["NVDA"],
    )
    rows, stats = pit.fetch_alpaca_historical_news(
        "fixture",
        "fixture",
        PRE,
        NOW,
        fetcher=Mock(return_value=(200, {}, json.dumps(dict(news=[record])))),
        limiter=Mock(),
    )
    assert len(rows) == 0 and stats["skipped_edited"] == 1


def test_M11_regime_distinguishes_post_classification_return():
    # 11:00-11:30 gains 0.8%, then completely flat. The regime becomes known at 11:30.
    row = watch_row()
    t1 = et("16:00", "2025-02-04")

    def px(s, intraday):
        price = 100.8 if s == "NVDA" else 100.0
        if intraday:
            return {
                b.end: b
                for b in [bar(NOW)]
                + [bar(NOW + i * STEP, price, opening=100 if i == 1 else price) for i in range(1, 7)]
            }
        history = [bar(NOW - td(days=i), high=101, low=99) for i in range(25, 0, -1)]
        return {b.end: b for b in history + [bar(t1, price)]}

    sc.score_row(row, px, t1, cfg=CFG)
    p = row["postmortem"]
    assert (
        p["reaction_regime"] == "DRIFT_CONFIRMED"
        and p["move_30m_pct"] == row["directional_score_t1_pct"] == 0.8
    )
    group = next(
        g for g in sc.build_scoreboard_summary([row])["by_regime"] if g["key"] == "DRIFT_CONFIRMED"
    )
    assert group["t1_hit"] == 100
    assert row["post_30m_directional_score_t1_pct"]==0
    assert group["post_30m_t1_hit"]==0


def test_M11_old_trades_not_repriced_under_new_settings():
    row = watch_row()
    deadline = et("15:45")
    bars = [bar(NOW + i*STEP,100,high=111 if i==2 else 101) for i in range(1,58)]

    def px(s, intra):
        return {b.end: b for b in bars} if intra and s in ("SPY", "NVDA") else {}

    sc.score_row(row, px, deadline + STEP, cfg=CFG)
    v0 = row["postmortem"]["variants"]["A_IMMEDIATE"]
    changed = replace(
        CFG, decision=replace(CFG.decision, underlying_take_profit_pct=3.0, underlying_stop_loss_pct=1.5)
    )
    sc.score_row(row, px, deadline + 2 * STEP, cfg=changed)
    v1 = row["postmortem"]["variants"]["A_IMMEDIATE"]
    assert v0["status"] == "CLOSED" and v0 == v1


def test_M12_panel_partial_postmortem_isolated(panel):
    s = AiEventStore(panel.cfg.state_dir / "ai_event.db")
    row = watch_row()
    row["postmortem"] = {"reaction_regime": "WAIT_AND_SEE"}
    s.record_signal_outcome(row)
    response=panel.c.get("/api/ai-event/dashboard", headers=panel.h)
    assert response.status_code==200 and response.json["scoreboard"]["summary"]["incomplete_postmortem_count"]==1


def test_panel_new_origin_and_query_guards(panel, monkeypatch):
    import re

    from dual_etf_live import ops_panel as ops

    csrf = re.search(r'name="csrf-token" content="([^"]+)"', panel.home.text)[1]
    headers = {**panel.h, "Origin": panel.cfg.public_url, "X-CSRF-Token": csrf}
    command = Mock(return_value={"ok": True})
    monkeypatch.setattr(ops, "run_command", command)
    for action in ("premarket-scan", "score-signals"):
        path = "/api/ai-event/" + action
        assert (
            panel.c.post(
                path, headers={**headers, "Origin": "https://other.example"}, json={}
            ).status_code
            == 403
        )
        assert panel.c.post(path, headers=headers, json=["x"]).status_code == 400
        assert panel.c.post(path, headers=headers, json={"mode": "live"}).status_code == 400
        assert panel.c.post(path + "?mode=live", headers=headers, json={}).status_code == 400
        assert panel.c.post(path, headers=headers, json={}).status_code == 200
        argv = command.call_args.args[0]
        assert argv[argv.index("--mode") + 1] == "paper" and "--confirm-live" not in argv


def test_M13_internal_hostname_and_ticker_aliases(tmp_path):
    u = "https://internal.example.local/doc"
    assert not web._url(u) and not web._url("https://localhost:8443/doc")
    assert not web._url("https://127.0.0.1/doc") and not web._url("https://[::1]/doc")
    obj = dict(DATA, watchlist=[dict(ASSET, underlying="SP500"), dict(ASSET, underlying="SPY")])
    r = web.run_premarket_web_search(PRE, tmp_path / "noenv", SECRET, WS, post=sender(obj))
    assert len(r.watchlist) == 1 and r.watchlist[0]["underlying"]=="SP500"
    rows = [
        sc.make_watchlist_outcome(x, trigger_kind="PREMARKET", trigger_event_id="alias", recorded_at=PRE)
        for x in r.watchlist
    ]
    assert rows[0]["reference_symbol"] == "SPY"
    assert sc.build_scoreboard_summary(rows)["summary"]["count"] == 1


def test_M14_no_market_score_command_reports_failure(tmp_path, monkeypatch, capsys):
    from dual_etf_live.schwab_readonly import SchwabReadOnlyError

    AiEventStore(tmp_path / "ai_event.db").record_signal_outcome(watch_row())
    monkeypatch.setattr(cli, "load_schwab_config", Mock(side_effect=SchwabReadOnlyError("fixture")))
    out = cli.main(["--score-signals", "--config", str(tmp_path / "legacy.yaml"),
                    "--env", str(tmp_path / "none"), "--state-dir", str(tmp_path)])
    assert out == 1 and json.loads(capsys.readouterr().out)["status"] == "NO_MARKET_DATA"


def test_M14_reversal_cards_deduplicated_after_commit(fixture):
    w=worker(fixture)
    w.notify=Mock()
    open_position(fixture,exit_deadline=NOW+td(days=1))
    item=dict(ASSET,direction='SHORT',event_time=et('16:55').isoformat())
    w._sync_watchlist([item],'PREMARKET','a',et('17:00'))
    w._sync_watchlist([item],'PREMARKET','b',et('17:01'))
    assert get_position(fixture)['reversal_exit_pending']
    assert w.notify.call_args_list==[(('THESIS_REVERSAL_PENDING','event'),{})]
    t=et('09:30:05','2025-02-04')
    w.market=NS(quote=lambda s:quote(t,99,100))
    w.notify.side_effect=RuntimeError('fixture notification delivery fails')
    w.check_exits(t)
    w.check_exits(t)
    assert get_position(fixture)['state']=='CLOSED'
    assert w.notify.call_count==2
    assert w.notify.call_args.args==('THESIS_REVERSAL_CLOSED','event')


def test_H4_inconsistent_main_stance_can_buy_inverse():
    from dual_etf_live.ai_event.analyzer import parse_analysis

    asset = {
        k: v
        for k, v in ASSET.items()
        if k in {"underlying", "strength", "confidence", "hold_days", "rationale"}
    }
    obj = dict(
        summary="statement",
        verified=True,
        stance="LONG",
        confidence=0.90,
        paths=[dict(chain="test", evidence_ids=["E1"])],
        assets=[dict(asset, direction="SHORT")],
        risks=[],
        pricing_hypothesis="hypothesis",
    )
    v = VerificationBundle((dict(id="E1"),), 0.9, True, "PRIMARY_DOCUMENT_RETRIEVED")
    a = parse_analysis(json.dumps(obj), v, "model")
    c = EventCluster("direction", NOW, "NVDA earnings", "earnings", ("NVDA",), 90, "QUEUED", (event(),))

    def bars(s, t, *, intraday):
        return (
            [bar(t - i * STEP, high=100.1, low=99.9) for i in range(30, -1, -1)]
            if intraday
            else [bar(t - td(days=i), high=101, low=99) for i in range(25, 0, -1)]
        )

    p = decision.build_trade_plan(
        c,
        a,
        v,
        MacroFilterResult("NORMAL_BULL", ("LONG", "SHORT"), max_days=3),
        lambda s: quote(NOW, 100.02, 100.04) if s in ("NVDA", "NVD") else None,
        bars,
        CFG,
        (),
        NOW,
    )
    assert a.stance == "WATCH" and p.action == "WATCH"


def test_H9_aligned_export_events_do_not_leak_bar_availability():
    _, frames = two_events()
    cats = [
        pit.OfficialCatalyst(str(i), "fixture", sym, NOW - STEP, "")
        for i, sym in enumerate(("NVDA", "TSLA"))
    ]
    for sym in ("NVDA", "TSLA"):
        frames[sym, "intraday"] = [bar(NOW - STEP, 99.8)] + frames[sym, "intraday"]
    events, _ = pit.build_causal_replay_events(cats, frames, NOW + td(hours=1))
    assert len(events) == 2 and all(e.available_at == NOW for e in events)
    missing = {**frames, ("NVDL", "intraday"): [bar(NOW), bar(NOW + STEP)]}
    same, _ = pit.build_causal_replay_events(cats, missing, NOW + td(hours=1))
    assert same == events
    cfg = replace(CFG, risk=replace(CFG.risk, max_open_positions=1))
    assert bt._replay(events, frames, cfg, 5, True, ())["risk_vetoes"] == {"POSITION_LIMIT": 1}
    assert bt._replay(events, missing, cfg, 5, True, ())["risk_vetoes"] == {"POSITION_LIMIT":1}


def test_H10_full_offline_export_replay_on_synthetic_window(tmp_path, monkeypatch):
    from dual_etf_live.ai_event.etf_universe import select_etf_candidates

    start = NOW - td(days=54)
    end = NOW + td(days=6)
    _, frames = two_events()
    frames["NVDA", "intraday"] = [bar(NOW - STEP, 99.8)] + frames["NVDA", "intraday"]
    for s in ["SPY"] + [
        spec.ticker for side in ("LONG", "SHORT") for spec in select_etf_candidates("NVDA", side)
    ]:
        for f in ("intraday", "daily"):
            frames.setdefault((s, f), frames["NVDA", f])
    pit.write_pit_export(tmp_path, [], [], frames, {}, start, end, 0.15)
    row = dict(
        id=1,
        created_at=(NOW - STEP).isoformat(),
        updated_at=(NOW - STEP).isoformat(),
        headline="NVDA beats earnings",
        summary="x",
        symbols=["NVDA"],
    )
    incoming = [row, dict(row, id=2, updated_at=NOW.isoformat()), dict(row, id=3, updated_at=None)]
    stub = Mock(return_value=(200, {}, json.dumps(dict(news=incoming))))
    monkeypatch.setattr(pit, "get_body", stub)
    deny = Mock(side_effect=AssertionError("external dependency attempted"))
    monkeypatch.setattr(pit, "fetch_schwab_bars", deny)
    manifest = pit.export_alpaca_pit(
        tmp_path, AiEventSecrets(alpaca_api_key="fixture", alpaca_api_secret="fixture"), None
    )
    assert (
        stub.call_count == 1
        and manifest["kept_catalysts"] == 1
        and manifest["skipped_edited"] == 2
        and manifest["replay_events"] == 1
    )
    monkeypatch.setattr(pit, "get_body", deny)
    monkeypatch.setattr(pit, "analyze_event", deny)
    monkeypatch.setattr(cli, "create_readonly_client", deny)
    assert (
        cli.main(
            [
                "--alpaca-replay",
                "--out-dir",
                str(tmp_path),
                "--env",
                str(tmp_path / "noenv"),
                "--state-dir",
                str(tmp_path / "private"),
            ]
        )
        == 0
    )
    report = json.loads((tmp_path / "alpaca_pit_report.json").read_text())
    assert (
        report["rule_counts"] == {"LONG": 1}
        and len(report["unedited_snapshot_proxy_cohorts"]) == 4
        and not deny.called
    )
    assert json.loads((tmp_path / "alpaca_catalysts.jsonl").read_text())["updated_at_raw"]==row["updated_at"]
    assert report["strict_pit"] is False and report["selection_bias_disclosure"]


def test_legacy_score_queue_migrates_in_place(tmp_path):
    import sqlite3
    path=tmp_path/'existing.db'
    sample=watch_row()
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE signal_outcomes(id TEXT PRIMARY KEY, kind TEXT NOT NULL, underlying TEXT NOT NULL, '
                   'direction TEXT NOT NULL, source_kind TEXT NOT NULL, recorded_at TEXT NOT NULL, '
                   'settled_t3 INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL)')
        db.execute('INSERT INTO signal_outcomes VALUES(?,?,?,?,?,?,0,?)',
                   (*[sample[k] for k in ('id','kind','underlying','direction','source_kind','recorded_at')],json.dumps(sample)))
    migrated=AiEventStore(path)
    assert migrated.pending_signal_outcomes(now=NOW)==[sample]
    with migrated.connect() as db:
        assert any(row[1]=='next_eval_at' for row in db.execute('PRAGMA table_info(signal_outcomes)'))
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_web_results'").fetchone()
    assert AiEventStore(path).all_signal_outcomes()==[sample]
