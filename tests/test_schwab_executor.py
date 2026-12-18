from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from dual_etf_live.calendar_utils import TZ_BJT, TZ_UTC
from dual_etf_live.config import AppConfig, ExecutionConfig, PortfolioConfig, load_config
from dual_etf_live.notifier import build_execution_cards, build_signal_cards, build_token_expiry_cards
from dual_etf_live.portfolio import build_portfolio_plan
from dual_etf_live.schwab_executor import (
    ExecutionGuardError,
    ExecutionStateStore,
    TradeGuardConfig,
    build_limit_day_order,
    compute_protective_limit,
    compute_strict_own_cash,
    evaluate_execution_window,
    round_limit_price,
    run_schwab_execution,
    validate_live_quote,
)
from dual_etf_live.schwab_readonly import AccountSnapshot, QuoteSnapshot, SchwabConfig
from dual_etf_live.strategy_drawdown import run_drawdown_strategy
from dual_etf_live.strategy_ibs import run_ibs_strategy
from . import bundle as make_test_bundle


class FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, headers=None, text: str = ''):
        self.status_code = status_code
        self._json = json_data
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._json


class FakeSchwabClient:
    """In-memory mock of schwab-py Client verifying exact argument order & calls."""

    def __init__(
        self,
        *,
        account_type: str = 'MARGIN',
        cash_balance: float = 2348.91,
        buying_power: float = 12586.0,
        buying_power_non_margin: float = 3821.99,
        positions: list[dict] | None = None,
        quotes: dict[str, dict] | None = None,
        active_orders: list[dict] | None = None,
        order_outcomes: list[list[dict]] | None = None,
    ):
        self.account_type = account_type
        self.cash_balance = cash_balance
        self.buying_power = buying_power
        self.buying_power_non_margin = buying_power_non_margin
        self.positions = list(positions or [])
        self.quotes = quotes or {}
        self.active_orders = list(active_orders or [])
        self.order_outcomes = list(order_outcomes or [])
        self.preview_calls: list[tuple[str, dict]] = []
        self.place_calls: list[tuple[str, dict]] = []
        self.cancel_calls: list[tuple[str, str]] = []
        self._next_oid = 1000
        self._order_scripts: dict[str, list[dict]] = {}

    def get_account_numbers(self):
        return FakeResp(200, [{'accountNumber': '99990631', 'hashValue': 'HASH_TEST_0631'}])

    def get_account(self, account_hash, *, fields=None):
        assert account_hash == 'HASH_TEST_0631'
        return FakeResp(200, {
            'securitiesAccount': {
                'type': self.account_type,
                'accountNumber': '99990631',
                'isDayTrader': False,
                'roundTrips': 0,
                'currentBalances': {
                    'liquidationValue': self.cash_balance + 5000.0,
                    'cashBalance': self.cash_balance,
                    'availableFunds': self.buying_power_non_margin,
                    'cashAvailableForTrading': self.buying_power_non_margin,
                    'buyingPower': self.buying_power,
                    'buyingPowerNonMarginableTrade': self.buying_power_non_margin,
                },
                'positions': self.positions,
            }
        })

    def get_quotes(self, symbols, *, fields=None):
        return FakeResp(200, {s: self.quotes[s] for s in symbols if s in self.quotes})

    def get_orders_for_account(self, account_hash, **kwargs):
        assert account_hash == 'HASH_TEST_0631'
        return FakeResp(200, self.active_orders)

    def preview_order(self, account_hash, order_spec):
        self.preview_calls.append((account_hash, order_spec))
        return FakeResp(200, {'orderStrategy': {'status': 'ACCEPTED'}})

    def place_order(self, account_hash, order_spec):
        assert account_hash == 'HASH_TEST_0631'
        self.place_calls.append((account_hash, order_spec))
        self._next_oid += 1
        oid = str(self._next_oid)
        if self.order_outcomes:
            self._order_scripts[oid] = list(self.order_outcomes.pop(0))
        else:
            qty = order_spec['orderLegCollection'][0]['quantity']
            px = float(order_spec['price'])
            self._order_scripts[oid] = [{
                'status': 'FILLED',
                'filledQuantity': float(qty),
                'orderActivityCollection': [{'executionLegs': [{'quantity': float(qty), 'price': px}]}],
            }]
        return FakeResp(
            201,
            None,
            headers={'Location': f'https://api.schwabapi.com/trader/v1/accounts/{account_hash}/orders/{oid}'},
        )

    def get_order(self, order_id, account_hash):
        assert account_hash == 'HASH_TEST_0631'
        script = self._order_scripts[str(order_id)]
        state = script.pop(0) if len(script) > 1 else script[0]
        return FakeResp(200, state)

    def cancel_order(self, order_id, account_hash):
        assert account_hash == 'HASH_TEST_0631'
        self.cancel_calls.append((str(order_id), account_hash))
        return FakeResp(200, {})


def _make_quote_payload(symbol: str, bid: float, ask: float, close: float, quote_time_ms: int | None = None) -> dict:
    ts_ms = quote_time_ms if quote_time_ms is not None else int(datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC).timestamp() * 1000)
    return {
        'quote': {
            'bidPrice': bid,
            'askPrice': ask,
            'lastPrice': (bid + ask) / 2.0,
            'closePrice': close,
            'bidSize': 10,
            'askSize': 10,
            'quoteTime': ts_ms,
            'securityStatus': 'Normal',
        }
    }


def test_symbol_map_config_validation_and_mapping_plan(tmp_path: Path) -> None:
    cfg_path = tmp_path / 'config.yaml'
    cfg_path.write_text(
        'portfolio: {capital_usd: 1200}\n'
        'execution:\n'
        '  symbol_map: {SPY: SPYM, QQQ: QQQM, GLD: GLDM}\n'
        'actual_shares: {SPYM: 0, QQQM: 0}\n',
        encoding='utf-8',
    )
    cfg = load_config(cfg_path, tmp_path / 'no.env')
    assert cfg.execution_ticker('SPY') == 'SPYM'
    assert cfg.execution_ticker('TLT') == 'TLT'
    assert cfg.extra_execution_tickers() == ('GLDM', 'QQQM', 'SPYM')
    assert cfg.managed_execution_tickers() == ('SPYM', 'QQQM', 'GLDM', 'TLT', 'SHY')

    # Reject collision: mapping SPY to QQQ
    bad_path = tmp_path / 'bad.yaml'
    bad_path.write_text(
        'portfolio: {capital_usd: 1200}\n'
        'execution:\n'
        '  symbol_map: {SPY: QQQ}\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='冲突'):
        load_config(bad_path, tmp_path / 'no.env')

    # Reject non-zero source shares when mapped
    dup_path = tmp_path / 'dup.yaml'
    dup_path.write_text(
        'portfolio: {capital_usd: 1200}\n'
        'execution:\n'
        '  symbol_map: {SPY: SPYM}\n'
        'actual_shares: {SPY: 1, SPYM: 2}\n',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='不可填写源标的'):
        load_config(dup_path, tmp_path / 'no.env')

    # Plan sizing uses mapped SPYM ($84) and QQQM ($273) while keeping strategy attribution intact
    data = make_test_bundle(True)
    data.execution_raw_close = {
        'SPYM': pd.Series([84.0, 84.0], index=data.dates[-2:]),
        'QQQM': pd.Series([273.0, 273.0], index=data.dates[-2:]),
        'GLDM': pd.Series([73.0, 73.0], index=data.dates[-2:]),
    }
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    plan = build_portfolio_plan(data, ibs, dd, cfg)
    assert 'SPYM' in plan.targets and 'QQQM' in plan.targets
    assert plan.targets['SPYM'].strategy_ticker == 'SPY'
    assert plan.targets['SPYM'].target_shares > 0
    assert plan.targets['QQQM'].target_shares == 1  # floor(1200 * 0.985 * 0.25 / 273) = 1
    cards = build_signal_cards(
        plan, ibs, dd, cfg,
        evaluate_execution_window(datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC), TradeGuardConfig())[3],
        datetime(2026, 12, 14, 21, 0, tzinfo=TZ_BJT),
        'morning_digest',
    )
    assert '映射自 SPY' in str(cards.feishu)


def test_limit_rounding_and_quote_circuit_breakers() -> None:
    assert round_limit_price(84.111, 'BUY') == 84.12
    assert round_limit_price(84.119, 'SELL') == 84.11
    q = QuoteSnapshot('SPYM', 84.00, 84.02, 84.01, 84.01, 84.00, 10, 10, 0, 0.02, 2.38)
    buy_lim, buy_ref = compute_protective_limit('BUY', q, 0.0005)
    sell_lim, sell_ref = compute_protective_limit('SELL', q, 0.0005)
    assert buy_ref == 84.02 and buy_lim == 84.07
    assert sell_ref == 84.00 and sell_lim == 83.95

    guards = TradeGuardConfig(max_spread_bps=50.0, max_gap_pct=0.15)
    validate_live_quote(q, 84.00, guards)

    wide = QuoteSnapshot('SPYM', 80.00, 81.00, 80.50, 80.50, 80.00, 1, 1, 0, 1.00, 124.2)
    with pytest.raises(ExecutionGuardError, match='点差过大'):
        validate_live_quote(wide, 80.00, guards)

    gapped = QuoteSnapshot('SPYM', 100.00, 100.02, 100.01, 100.01, 84.00, 1, 1, 0, 0.02, 2.0)
    with pytest.raises(ExecutionGuardError, match='偏离'):
        validate_live_quote(gapped, 84.00, guards)


def test_zero_leverage_cash_cap_never_uses_margin() -> None:
    # Real user scenario: MARGIN account, cashBalance=$2348.91, buyingPower=$12586, nonMargin=$3821.99
    acct = AccountSnapshot(
        account_number_masked='****0631',
        account_hash='HASH',
        account_type='MARGIN',
        is_day_trader=False,
        round_trips=0,
        liquidation_value=8159.70,
        cash_balance=2348.91,
        cash_available_for_trading=3821.99,
        cash_available_for_withdrawal=None,
        settled_funds=None,
        settled_funds_source=None,
        unsettled_cash=None,
        buying_power=12586.00,
        buying_power_non_marginable=3821.99,
        available_funds=3821.99,
        positions=[],
    )
    cap = compute_strict_own_cash(acct, acct, 0.0, strategy_budget_remaining=6000.0)
    assert cap == pytest.approx(2348.91)  # Strictly capped to own cash, NOT $3821.99 or $12586!

    # If strategy budget is smaller ($1000), strategy budget wins
    cap_small = compute_strict_own_cash(acct, acct, 0.0, strategy_budget_remaining=1000.0)
    assert cap_small == pytest.approx(1000.0)

    # Cash account respects settled_funds to prevent GFV
    cash_acct = AccountSnapshot(
        account_number_masked='****1111',
        account_hash='HASH2',
        account_type='CASH',
        is_day_trader=False,
        round_trips=0,
        liquidation_value=5000.0,
        cash_balance=3000.0,
        cash_available_for_trading=3000.0,
        cash_available_for_withdrawal=1200.0,
        settled_funds=1200.0,
        settled_funds_source='settledFunds',
        unsettled_cash=1800.0,
        buying_power=None,
        buying_power_non_marginable=None,
        available_funds=None,
        positions=[],
    )
    assert compute_strict_own_cash(cash_acct, cash_acct, 0.0, strategy_budget_remaining=5000.0) == pytest.approx(1200.0)


def test_execution_window_enforcement() -> None:
    guards = TradeGuardConfig(open_delay_minutes=1, window_minutes=15)
    # 2026-12-14 is Monday (EST = UTC-5, open at 14:30 UTC -> window 14:31–14:45 UTC)
    ok_early, _, _, _ = evaluate_execution_window(datetime(2026, 12, 14, 14, 30, 30, tzinfo=TZ_UTC), guards)
    ok_in, _, _, _ = evaluate_execution_window(datetime(2026, 12, 14, 14, 31, 5, tzinfo=TZ_UTC), guards)
    ok_late, _, _, _ = evaluate_execution_window(datetime(2026, 12, 14, 14, 46, 0, tzinfo=TZ_UTC), guards)
    ok_holiday, _, _, _ = evaluate_execution_window(datetime(2026, 12, 25, 14, 32, 0, tzinfo=TZ_UTC), guards)
    assert not ok_early
    assert ok_in
    assert not ok_late
    assert not ok_holiday


def test_live_dual_lock_and_preview_vs_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('SCHWAB_LIVE_TRADING_ENABLED', raising=False)
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    quotes = {
        'SPYM': _make_quote_payload('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _make_quote_payload('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _make_quote_payload('GLDM', 73.00, 73.02, 73.00),
        'TLT': _make_quote_payload('TLT', 80.60, 80.64, 80.64),
        'SHY': _make_quote_payload('SHY', 81.40, 81.44, 81.44),
    }
    client = FakeSchwabClient(
        cash_balance=2348.91,
        positions=[
            {'longQuantity': 35.0, 'shortQuantity': 0.0, 'marketValue': 2000.0, 'instrument': {'symbol': 'SNDQ', 'assetType': 'EQUITY'}},
        ],
        quotes=quotes,
    )
    guards = TradeGuardConfig(state_dir=tmp_path / 'state')
    in_win = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)

    # Live without --confirm-live fails
    with pytest.raises(ExecutionGuardError, match='--confirm-live'):
        run_schwab_execution(app_cfg, schwab_cfg, client, mode='live', confirm_live=False, guards=guards, now_utc=in_win, bundle=data)

    # Live without env var fails
    with pytest.raises(ExecutionGuardError, match='SCHWAB_LIVE_TRADING_ENABLED'):
        run_schwab_execution(app_cfg, schwab_cfg, client, mode='live', confirm_live=True, guards=guards, now_utc=in_win, bundle=data)

    # Dry-run calls neither preview nor place
    res_dry = run_schwab_execution(app_cfg, schwab_cfg, client, mode='dry-run', guards=guards, now_utc=in_win, bundle=data)
    assert res_dry.status == 'DRY_RUN'
    assert not client.preview_calls and not client.place_calls
    assert all(r.ticker != 'SNDQ' for r in res_dry.records)

    # Preview calls preview_order ONLY, never place_order
    res_prev = run_schwab_execution(app_cfg, schwab_cfg, client, mode='preview', guards=guards, now_utc=in_win, bundle=data)
    assert res_prev.status == 'PREVIEW_OK'
    assert len(client.preview_calls) > 0 and not client.place_calls


def test_live_sell_first_cancel_reprice_remaining_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('SCHWAB_LIVE_TRADING_ENABLED', 'true')
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    quotes = {
        'SPYM': _make_quote_payload('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _make_quote_payload('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _make_quote_payload('GLDM', 73.00, 73.02, 73.00),
        'TLT': _make_quote_payload('TLT', 80.60, 80.64, 80.64),
        'SHY': _make_quote_payload('SHY', 81.40, 81.44, 81.44),
    }

    # Holding 5 SHY (will SELL 5 first), plus non-strategy ASTS (must never be touched!)
    # First SELL order gets partially filled (2 of 5) while WORKING -> canceled -> 2nd order ONLY for remaining 3!
    client = FakeSchwabClient(
        cash_balance=1000.0,
        positions=[
            {'longQuantity': 5.0, 'shortQuantity': 0.0, 'marketValue': 407.2, 'instrument': {'symbol': 'SHY', 'assetType': 'ETF'}},
            {'longQuantity': 117.149, 'shortQuantity': 0.0, 'marketValue': 3000.0, 'instrument': {'symbol': 'ASTS', 'assetType': 'EQUITY'}},
        ],
        quotes=quotes,
        order_outcomes=[
            # Order 1 (SELL 5 SHY): stays WORKING until timeout, then after cancel confirms CANCELED with 2 filled
            [
                {'status': 'WORKING', 'filledQuantity': 2.0, 'orderActivityCollection': [{'executionLegs': [{'quantity': 2.0, 'price': 81.36}]}]},
                {'status': 'CANCELED', 'filledQuantity': 2.0, 'orderActivityCollection': [{'executionLegs': [{'quantity': 2.0, 'price': 81.36}]}]},
            ],
            # Order 2 (SELL remaining 3 SHY): fills cleanly
            [
                {'status': 'FILLED', 'filledQuantity': 3.0, 'orderActivityCollection': [{'executionLegs': [{'quantity': 3.0, 'price': 81.32}]}]},
            ],
        ],
    )
    guards = TradeGuardConfig(
        state_dir=tmp_path / 'state',
        poll_interval_seconds=0.0,
        first_wait_seconds=0.0,
        reprice_wait_seconds=0.0,
        cancel_wait_seconds=0.0,
    )
    t = [0.0]

    def fake_mono():
        t[0] += 1.0
        return t[0]

    in_win = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)
    res = run_schwab_execution(
        app_cfg, schwab_cfg, client,
        mode='live', confirm_live=True, guards=guards,
        now_utc=in_win, bundle=data, sleep_fn=lambda _: None, now_monotonic=fake_mono,
    )
    assert res.status == 'COMPLETED'
    # First placed order was SELL 5 SHY, second was SELL 3 SHY (remaining only!), followed by BUYs
    assert client.place_calls[0][1]['orderLegCollection'][0] == {
        'instruction': 'SELL', 'instrument': {'assetType': 'EQUITY', 'symbol': 'SHY'}, 'quantity': 5
    }
    assert client.place_calls[1][1]['orderLegCollection'][0] == {
        'instruction': 'SELL', 'instrument': {'assetType': 'EQUITY', 'symbol': 'SHY'}, 'quantity': 3
    }
    assert len(client.cancel_calls) == 1
    assert all(call[1]['orderLegCollection'][0]['instrument']['symbol'] != 'ASTS' for call in client.place_calls)

    # Render execution receipt card cleanly
    cards = build_execution_cards(res, datetime(2026, 12, 14, 22, 32, tzinfo=TZ_BJT))
    assert '自动执行完成' in cards.title and 'SHY' in str(cards.feishu)

    # Second run on same execution date MUST be blocked by idempotency ledger!
    prev_places = len(client.place_calls)
    res2 = run_schwab_execution(
        app_cfg, schwab_cfg, client,
        mode='live', confirm_live=True, guards=guards,
        now_utc=in_win, bundle=data, sleep_fn=lambda _: None, now_monotonic=fake_mono,
    )
    assert res2.status == 'BLOCKED'
    assert '防重复' in (res2.block_reason or '') or '重复下单' in (res2.block_reason or '')
    assert len(client.place_calls) == prev_places


def test_sell_failure_aborts_buy_and_active_broker_order_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('SCHWAB_LIVE_TRADING_ENABLED', 'true')
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    quotes = {
        'SPYM': _make_quote_payload('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _make_quote_payload('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _make_quote_payload('GLDM', 73.00, 73.02, 73.00),
        'TLT': _make_quote_payload('TLT', 80.60, 80.64, 80.64),
        'SHY': _make_quote_payload('SHY', 81.40, 81.44, 81.44),
    }
    in_win = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)

    # Case 1: Active broker order on SPYM blocks everything
    client_conflict = FakeSchwabClient(
        quotes=quotes,
        active_orders=[{
            'orderId': '555',
            'status': 'WORKING',
            'orderLegCollection': [{'instrument': {'symbol': 'SPYM'}}],
        }],
    )
    res_block = run_schwab_execution(
        app_cfg, schwab_cfg, client_conflict,
        mode='live', confirm_live=True,
        guards=TradeGuardConfig(state_dir=tmp_path / 'state1'),
        now_utc=in_win, bundle=data,
    )
    assert res_block.status == 'BLOCKED' and not client_conflict.place_calls

    # Case 2: SELL rejected -> BUY orders must NOT be submitted
    client_rej = FakeSchwabClient(
        positions=[{'longQuantity': 5.0, 'shortQuantity': 0.0, 'marketValue': 407.0, 'instrument': {'symbol': 'SHY', 'assetType': 'ETF'}}],
        quotes=quotes,
        order_outcomes=[[{'status': 'REJECTED', 'filledQuantity': 0.0}]],
    )
    res_rej = run_schwab_execution(
        app_cfg, schwab_cfg, client_rej,
        mode='live', confirm_live=True,
        guards=TradeGuardConfig(state_dir=tmp_path / 'state2', poll_interval_seconds=0.0, first_wait_seconds=0.0),
        now_utc=in_win, bundle=data, sleep_fn=lambda _: None,
    )
    assert len(client_rej.place_calls) == 1  # Only the SELL was attempted; zero BUYs placed
    assert all(r.status == 'SKIPPED' for r in res_rej.records if r.action == 'BUY')


def test_token_expiry_card_and_fractional_guard(tmp_path: Path) -> None:
    card = build_token_expiry_cards('WARNING', datetime(2026, 12, 25, 15, 47, tzinfo=TZ_BJT), 36 * 3600)
    assert card.feishu['card']['header']['template'] == 'yellow'
    assert '--manual-auth --reauth' in str(card.feishu)

    # Fractional managed position must fail-closed
    app_cfg = AppConfig(PortfolioConfig(1200.0), execution=ExecutionConfig(symbol_map={'SPY': 'SPYM'}))
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    client = FakeSchwabClient(
        positions=[{'longQuantity': 1.5, 'shortQuantity': 0.0, 'marketValue': 126.0, 'instrument': {'symbol': 'SPYM', 'assetType': 'ETF'}}],
        quotes={'SPYM': _make_quote_payload('SPYM', 84.0, 84.02, 84.0)},
    )
    with pytest.raises(ExecutionGuardError, match='碎股'):
        run_schwab_execution(
            app_cfg, schwab_cfg, client,
            mode='dry-run', guards=TradeGuardConfig(state_dir=tmp_path / 's'),
            now_utc=datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC),
            bundle=make_test_bundle(True),
        )


def test_p0_1_non_terminal_buy_aborts_remaining_buys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('SCHWAB_LIVE_TRADING_ENABLED', 'true')
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    in_win = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)
    now_ms = int(in_win.timestamp() * 1000)

    def _fresh_q(sym, bid, ask, close):
        q = _make_quote_payload(sym, bid, ask, close)
        q['quote']['quoteTime'] = now_ms
        q['quote']['securityStatus'] = 'Normal'
        return q

    quotes = {
        'SPYM': _fresh_q('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _fresh_q('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _fresh_q('GLDM', 73.00, 73.02, 73.00),
        'TLT': _fresh_q('TLT', 80.60, 80.64, 80.64),
        'SHY': _fresh_q('SHY', 81.40, 81.44, 81.44),
    }

    # First BUY (QQQM) stays PENDING_CANCEL after cancel timeout with 0 filled -> second BUY (SPYM) MUST be SKIPPED!
    client = FakeSchwabClient(
        cash_balance=1200.0,
        quotes=quotes,
        order_outcomes=[[
            {'status': 'WORKING', 'filledQuantity': 0.0},
            {'status': 'PENDING_CANCEL', 'filledQuantity': 0.0},
        ]],
    )
    guards = TradeGuardConfig(
        state_dir=tmp_path / 'state_p0_1',
        poll_interval_seconds=0.0,
        first_wait_seconds=0.0,
        cancel_wait_seconds=0.0,
    )
    t = [0.0]

    def fake_mono():
        t[0] += 1.0
        return t[0]

    res = run_schwab_execution(
        app_cfg, schwab_cfg, client,
        mode='live', confirm_live=True, guards=guards,
        now_utc=in_win, bundle=data, sleep_fn=lambda _: None, now_monotonic=fake_mono,
    )
    # Only 1 BUY order placed; remaining BUY(s) MUST be SKIPPED to prevent margin borrowing
    assert len(client.place_calls) == 1
    assert any(not r.is_terminal for r in res.records)
    assert any(r.status == 'SKIPPED' and '终态' in r.note for r in res.records)


def test_p0_2_cash_cap_margin_debit_intraday_drop_unknown_and_open_buys() -> None:
    # 1. Negative cashBalance (-$500) + $1000 sell proceeds -> true own cash = $500 (NOT $1000!)
    acct_neg = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 8000.0,
        cash_balance=-500.0, cash_available_for_trading=3500.0, cash_available_for_withdrawal=None,
        settled_funds=None, settled_funds_source=None, unsettled_cash=None,
        buying_power=12000.0, buying_power_non_marginable=3500.0, available_funds=3500.0,
        positions=[], cash_balance_is_current=True,
    )
    assert compute_strict_own_cash(acct_neg, acct_neg, 1000.0, strategy_budget_remaining=5000.0) == pytest.approx(500.0)

    # 2. Negative marginBalance (-$300) subtracted from cashBalance ($1000) -> $700
    acct_mdeb = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 8000.0,
        cash_balance=1000.0, cash_available_for_trading=3500.0, cash_available_for_withdrawal=None,
        settled_funds=None, settled_funds_source=None, unsettled_cash=None,
        buying_power=12000.0, buying_power_non_marginable=3500.0, available_funds=3500.0,
        positions=[], margin_balance=-300.0, cash_balance_is_current=True,
    )
    assert compute_strict_own_cash(acct_mdeb, acct_mdeb, 0.0, strategy_budget_remaining=5000.0) == pytest.approx(700.0)

    # 3. Intraday manual cash drop ($500 -> $300) during $400 sell -> $300 + $400 = $700 (NOT $900!)
    acct_init = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 8000.0,
        cash_balance=500.0, cash_available_for_trading=3500.0, cash_available_for_withdrawal=None,
        settled_funds=None, settled_funds_source=None, unsettled_cash=None,
        buying_power=12000.0, buying_power_non_marginable=3500.0, available_funds=3500.0,
        positions=[], cash_balance_is_current=True,
    )
    acct_dropped = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 7800.0,
        cash_balance=300.0, cash_available_for_trading=3300.0, cash_available_for_withdrawal=None,
        settled_funds=None, settled_funds_source=None, unsettled_cash=None,
        buying_power=11800.0, buying_power_non_marginable=3300.0, available_funds=3300.0,
        positions=[], cash_balance_is_current=True,
    )
    assert compute_strict_own_cash(acct_init, acct_dropped, 400.0, strategy_budget_remaining=5000.0) == pytest.approx(700.0)

    # 4. Open non-strategy BUY ($2000 on ASTS) deducted from $2348.91 -> $348.91
    acct_ok = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 8159.70,
        cash_balance=2348.91, cash_available_for_trading=3821.99, cash_available_for_withdrawal=None,
        settled_funds=None, settled_funds_source=None, unsettled_cash=None,
        buying_power=12586.0, buying_power_non_marginable=3821.99, available_funds=3821.99,
        positions=[], cash_balance_is_current=True,
    )
    assert compute_strict_own_cash(
        acct_ok, acct_ok, 0.0, strategy_budget_remaining=1000.0, reserved_non_strategy_buy_usd=2000.0
    ) == pytest.approx(348.91)

    # 5. Fail-closed on UNKNOWN type, is_in_call, or stale initialBalances fallback
    acct_unknown = AccountSnapshot(
        '****0631', 'H', 'UNKNOWN', False, 0, 8000.0, 1000.0, 1000.0, None, None, None, None, None, None, 1000.0, [],
    )
    with pytest.raises(ExecutionGuardError, match='无法识别账户类型'):
        compute_strict_own_cash(acct_unknown, acct_unknown, 0.0, strategy_budget_remaining=1000.0)

    acct_call = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 8000.0, 1000.0, 1000.0, None, None, None, None, None, None, 1000.0, [],
        is_in_call=True,
    )
    with pytest.raises(ExecutionGuardError, match='追缴'):
        compute_strict_own_cash(acct_call, acct_call, 0.0, strategy_budget_remaining=1000.0)

    acct_stale = AccountSnapshot(
        '****0631', 'H', 'MARGIN', False, 0, 8000.0, 1000.0, 1000.0, None, None, None, None, None, None, 1000.0, [],
        cash_balance_is_current=False,
    )
    with pytest.raises(ExecutionGuardError, match='currentBalances'):
        compute_strict_own_cash(acct_stale, acct_stale, 0.0, strategy_budget_remaining=1000.0)


def test_p0_3_get_order_crash_locks_ledger_and_cancels_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('SCHWAB_LIVE_TRADING_ENABLED', 'true')
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    in_win = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)
    now_ms = int(in_win.timestamp() * 1000)

    def _fresh_q(sym, bid, ask, close):
        q = _make_quote_payload(sym, bid, ask, close)
        q['quote']['quoteTime'] = now_ms
        q['quote']['securityStatus'] = 'Normal'
        return q

    quotes = {
        'SPYM': _fresh_q('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _fresh_q('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _fresh_q('GLDM', 73.00, 73.02, 73.00),
        'TLT': _fresh_q('TLT', 80.60, 80.64, 80.64),
        'SHY': _fresh_q('SHY', 81.40, 81.44, 81.44),
    }

    class CrashPollClient(FakeSchwabClient):
        def get_order(self, order_id, account_hash):
            raise RuntimeError(f'ReadTimeout on https://api.schwabapi.com/trader/v1/accounts/{account_hash}/orders/{order_id}')

    client = CrashPollClient(cash_balance=1200.0, quotes=quotes)
    guards = TradeGuardConfig(
        state_dir=tmp_path / 'state_p0_3',
        poll_interval_seconds=0.0,
        first_wait_seconds=10.0,
    )
    with pytest.raises(RuntimeError):
        run_schwab_execution(
            app_cfg, schwab_cfg, client,
            mode='live', confirm_live=True, guards=guards,
            now_utc=in_win, bundle=data, sleep_fn=lambda _: None,
        )

    # Best-effort cancel was attempted AND ledger persisted order_id + UNKNOWN_OUTCOME + sanitized error!
    assert len(client.cancel_calls) == 1
    store = ExecutionStateStore(guards.state_dir)
    rec = store.get_live_record(in_win.date())
    assert rec is not None
    assert rec['submission_attempted'] is True
    assert rec['status'] == 'UNKNOWN_OUTCOME'
    assert len(rec['submitted_order_ids']) == 1
    assert 'HASH_TEST_0631' not in rec['error']

    # Re-run MUST be blocked by ledger!
    res2 = run_schwab_execution(
        app_cfg, schwab_cfg, client,
        mode='live', confirm_live=True, guards=guards,
        now_utc=in_win, bundle=data, sleep_fn=lambda _: None,
    )
    assert res2.status == 'BLOCKED'


def test_p0_4_preview_order_rejects_http_200_validation_errors(tmp_path: Path) -> None:
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    quotes = {
        'SPYM': _make_quote_payload('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _make_quote_payload('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _make_quote_payload('GLDM', 73.00, 73.02, 73.00),
        'TLT': _make_quote_payload('TLT', 80.60, 80.64, 80.64),
        'SHY': _make_quote_payload('SHY', 81.40, 81.44, 81.44),
    }

    class RejectPreviewClient(FakeSchwabClient):
        def preview_order(self, account_hash, order_spec):
            self.preview_calls.append((account_hash, order_spec))
            return FakeResp(200, {
                'orderStrategy': {'status': 'REJECTED'},
                'orderValidationResult': {
                    'rejects': [{'message': 'Insufficient settled funds'}],
                    'warns': [{'message': 'Test warning'}],
                },
            })

    client = RejectPreviewClient(cash_balance=2000.0, quotes=quotes)
    res = run_schwab_execution(
        app_cfg, schwab_cfg, client,
        mode='preview', guards=TradeGuardConfig(state_dir=tmp_path / 's'),
        now_utc=datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC), bundle=data,
    )
    assert res.status == 'PREVIEW_REJECTED'
    assert all(r.status == 'PREVIEW_REJECTED' for r in res.records)


def test_p0_5_sanitization_and_p1_3_quote_guards_and_p2_1_symbol_map(tmp_path: Path) -> None:
    from dual_etf_live.schwab_readonly import sanitize_text
    from dual_etf_live.schwab_executor import inspect_active_broker_orders, parse_order_fill_info

    # P0-5: sanitize secrets, account hashes, bearer tokens, query tokens
    raw = 'ERR https://api.schwabapi.com/trader/v1/accounts/REALHASH123456/orders Bearer secret_jwt access_token=tok999'
    clean = sanitize_text(raw, secrets=('my_app_secret',))
    assert 'REALHASH123456' not in clean and 'secret_jwt' not in clean and 'tok999' not in clean

    # P1-3: spread_bps=None must raise ExecutionGuardError (not TypeError!), Halted / zero size / stale quoteTime
    guards = TradeGuardConfig(max_spread_bps=50.0, max_quote_age_seconds=120)
    open_utc = datetime(2026, 12, 14, 14, 30, tzinfo=TZ_UTC)
    now_utc = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)

    q_none_sp = QuoteSnapshot('SPYM', 84.0, 84.02, 84.01, 84.01, 84.0, 10, 10, int(now_utc.timestamp() * 1000), 0.02, None, 'Normal')
    with pytest.raises(ExecutionGuardError, match='点差无法计算'):
        validate_live_quote(q_none_sp, 84.0, guards, now_utc=now_utc, market_open_utc=open_utc, strict_live=True)

    q_halted = QuoteSnapshot('SPYM', 84.0, 84.02, 84.01, 84.01, 84.0, 10, 10, int(now_utc.timestamp() * 1000), 0.02, 2.4, 'Halted')
    with pytest.raises(ExecutionGuardError, match='securityStatus=Halted'):
        validate_live_quote(q_halted, 84.0, guards, now_utc=now_utc, market_open_utc=open_utc, strict_live=True)

    q_zero_sz = QuoteSnapshot('SPYM', 84.0, 84.02, 84.01, 84.01, 84.0, 0, 10, int(now_utc.timestamp() * 1000), 0.02, 2.4, 'Normal')
    with pytest.raises(ExecutionGuardError, match='挂单量为 0'):
        validate_live_quote(q_zero_sz, 84.0, guards, now_utc=now_utc, market_open_utc=open_utc, strict_live=True)

    q_preopen = QuoteSnapshot('SPYM', 84.0, 84.02, 84.01, 84.01, 84.0, 10, 10, int((open_utc.timestamp() - 300) * 1000), 0.02, 2.4, 'Normal')
    with pytest.raises(ExecutionGuardError, match='早于今日开盘'):
        validate_live_quote(q_preopen, 84.0, guards, now_utc=now_utc, market_open_utc=open_utc, strict_live=True)

    # P1-6 + P0-2: inspect_active_broker_orders handles non-strategy limit & market BUYs and UTC conversion
    c_open = FakeSchwabClient(active_orders=[
        {'orderId': '1', 'status': 'WORKING', 'remainingQuantity': 10, 'price': 25.0,
         'orderLegCollection': [{'instruction': 'BUY', 'instrument': {'symbol': 'ASTS'}, 'quantity': 10}]},
        {'orderId': '2', 'status': 'WORKING', 'remainingQuantity': 5,
         'orderLegCollection': [{'instruction': 'BUY', 'instrument': {'symbol': 'ANT'}, 'quantity': 5}]},
    ])
    info = inspect_active_broker_orders(c_open, 'HASH_TEST_0631', {'SPYM'}, datetime(2026, 12, 14, 22, 32, tzinfo=TZ_BJT))
    assert info.managed_conflicts == []
    assert info.non_strategy_open_buy_usd == pytest.approx(250.0)
    assert info.has_unpriced_non_strategy_buy is True

    # P2-4: parse_order_fill_info ignores non-FILL activities
    st, qty, px = parse_order_fill_info({
        'status': 'FILLED',
        'filledQuantity': 2.0,
        'orderActivityCollection': [
            {'activityType': 'CANCEL', 'executionType': 'CANCELED', 'executionLegs': [{'quantity': 5.0, 'price': 999.0}]},
            {'activityType': 'EXECUTION', 'executionType': 'FILL', 'executionLegs': [{'quantity': 2.0, 'price': 84.05}]},
        ],
    })
    assert st == 'FILLED' and qty == 2 and px == pytest.approx(84.05)

    # P2-1: SGOV->BIL does not fetch BIL when enable_sgov=False, fetches BIL when enable_sgov=True; source actual_shares rejected
    p1 = tmp_path / 'sgov_map.yaml'
    p1.write_text('portfolio: {capital_usd: 1200}\nexecution: {symbol_map: {SGOV: BIL}}\n', encoding='utf-8')
    cfg_sgov_off = load_config(p1, tmp_path / 'no.env')
    assert cfg_sgov_off.extra_execution_tickers() == ()
    p1_on = tmp_path / 'sgov_map_on.yaml'
    p1_on.write_text(
        'portfolio: {capital_usd: 1200}\ncash_management: {enable_sgov: true}\nexecution: {symbol_map: {SGOV: BIL}}\n',
        encoding='utf-8',
    )
    cfg_sgov_on = load_config(p1_on, tmp_path / 'no.env')
    assert cfg_sgov_on.extra_execution_tickers() == ('BIL',)

    p2 = tmp_path / 'src_shares.yaml'
    p2.write_text('portfolio: {capital_usd: 1200}\nexecution: {symbol_map: {SPY: SPYM}}\nactual_shares: {SPY: 5}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='不可填写源标的'):
        load_config(p2, tmp_path / 'no.env')

    # P3-2: Concurrent lock contention
    store = ExecutionStateStore(tmp_path / 'lock_test')
    with store.acquire_lock():
        with pytest.raises(ExecutionGuardError, match='文件锁占用'):
            with store.acquire_lock():
                pass


def test_p1_7_zero_fill_sell_rejection_is_failed_and_trade_cli_expired_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dual_etf_live import trade_cli

    monkeypatch.setenv('SCHWAB_LIVE_TRADING_ENABLED', 'true')
    app_cfg = AppConfig(
        PortfolioConfig(1200.0),
        execution=ExecutionConfig(symbol_map={'SPY': 'SPYM', 'QQQ': 'QQQM', 'GLD': 'GLDM'}),
    )
    schwab_cfg = SchwabConfig('k', 's', token_path=tmp_path / 'token.json')
    data = make_test_bundle(True)
    in_win = datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC)
    now_ms = int(in_win.timestamp() * 1000)

    def _fresh_q(sym, bid, ask, close):
        q = _make_quote_payload(sym, bid, ask, close)
        q['quote']['quoteTime'] = now_ms
        q['quote']['securityStatus'] = 'Normal'
        return q

    quotes = {
        'SPYM': _fresh_q('SPYM', 84.00, 84.02, 84.00),
        'QQQM': _fresh_q('QQQM', 272.90, 273.00, 273.00),
        'GLDM': _fresh_q('GLDM', 73.00, 73.02, 73.00),
        'TLT': _fresh_q('TLT', 80.60, 80.64, 80.64),
        'SHY': _fresh_q('SHY', 81.40, 81.44, 81.44),
    }
    client = FakeSchwabClient(
        positions=[{'longQuantity': 5.0, 'shortQuantity': 0.0, 'marketValue': 407.0, 'instrument': {'symbol': 'SHY', 'assetType': 'ETF'}}],
        quotes=quotes,
        order_outcomes=[[{'status': 'REJECTED', 'filledQuantity': 0.0}]],
    )
    res = run_schwab_execution(
        app_cfg, schwab_cfg, client,
        mode='live', confirm_live=True,
        guards=TradeGuardConfig(state_dir=tmp_path / 'state_rej', poll_interval_seconds=0.0, first_wait_seconds=0.0),
        now_utc=in_win, bundle=data, sleep_fn=lambda _: None,
    )
    assert res.status == 'FAILED'

    # trade_cli exits 1 on expired token cleanly
    tok = tmp_path / 'exp_tok.json'
    tok.write_text('{"creation_timestamp": 1000000000, "token": {}}', encoding='utf-8')
    env_f = tmp_path / '.env'
    env_f.write_text(
        f'SCHWAB_APP_KEY=k\nSCHWAB_APP_SECRET=s\nSCHWAB_TOKEN_PATH={tok}\n',
        encoding='utf-8',
    )
    cfg_f = tmp_path / 'config.yaml'
    cfg_f.write_text('portfolio: {capital_usd: 1200}\n', encoding='utf-8')
    for k in ('SCHWAB_APP_KEY', 'SCHWAB_APP_SECRET', 'SCHWAB_TOKEN_PATH'):
        monkeypatch.delenv(k, raising=False)
    rc = trade_cli.main(['--config', str(cfg_f), '--env', str(env_f), '--mode', 'dry-run', '--no-notify'])
    assert rc == 1


def test_reentrant_token_lock_schwab_live_header_and_option_multiplier(tmp_path: Path) -> None:
    from dataclasses import replace as dc_replace
    from dual_etf_live.schwab_readonly import token_file_lock
    from dual_etf_live.schwab_executor import inspect_active_broker_orders

    # Re-entrant token_file_lock must not self-deadlock
    tok = tmp_path / '.schwab' / 'token.json'
    with token_file_lock(tok):
        with token_file_lock(tok):
            assert tok.parent.exists()

    # Non-strategy OPTION BUY multiplies notional by 100
    c_opt = FakeSchwabClient(active_orders=[{
        'orderId': '9', 'status': 'WORKING', 'remainingQuantity': 2, 'price': 3.5,
        'orderLegCollection': [{'instruction': 'BUY_TO_OPEN', 'instrument': {'symbol': 'ASTS_OPT', 'assetType': 'OPTION'}, 'quantity': 2}],
    }])
    info = inspect_active_broker_orders(c_opt, 'HASH_TEST_0631', {'SPYM'}, datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC))
    assert info.non_strategy_open_buy_usd == pytest.approx(700.0)

    # schwab_live baseline renders consistent header & footer wording
    data = make_test_bundle(True)
    cfg = AppConfig(PortfolioConfig(1200.0), actual_shares={'SPY': 0})
    ibs, dd = run_ibs_strategy(data), run_drawdown_strategy(data)
    plan = dc_replace(build_portfolio_plan(data, ibs, dd, cfg), baseline_source='schwab_live')
    cards = build_signal_cards(
        plan, ibs, dd, cfg,
        evaluate_execution_window(datetime(2026, 12, 14, 14, 32, tzinfo=TZ_UTC), TradeGuardConfig())[3],
        datetime(2026, 12, 14, 21, 0, tzinfo=TZ_BJT),
        'morning_digest',
    )
    body = str(cards.feishu)
    assert '对比嘉信实时实仓' in body and '非实仓' not in body and '嘉信 API 实时同步' in body
