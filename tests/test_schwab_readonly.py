from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import stat

import pytest

from dual_etf_live import schwab_cli, schwab_readonly as sr


def test_load_schwab_config_and_secret_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        'SCHWAB_APP_KEY',
        'SCHWAB_APP_SECRET',
        'SCHWAB_CALLBACK_URL',
        'SCHWAB_TOKEN_PATH',
        'SCHWAB_ACCOUNT_HASH',
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / '.env'
    env_file.write_text(
        'SCHWAB_APP_KEY=super_secret_key_12345\n'
        'SCHWAB_APP_SECRET=super_secret_val_67890\n'
        'SCHWAB_CALLBACK_URL=https://127.0.0.1:8182\n'
        f'SCHWAB_TOKEN_PATH={tmp_path / ".schwab" / "token.json"}\n'
        'SCHWAB_ACCOUNT_HASH=ABCDEF1234567890HASH\n',
        encoding='utf-8',
    )

    cfg = sr.load_schwab_config(env_file)
    assert cfg.app_key == 'super_secret_key_12345'
    assert cfg.app_secret == 'super_secret_val_67890'
    assert cfg.callback_url == 'https://127.0.0.1:8182'
    assert cfg.account_hash == 'ABCDEF1234567890HASH'

    rep = repr(cfg)
    assert 'super_secret_key_12345' not in rep
    assert 'super_secret_val_67890' not in rep
    assert 'ABCDEF1234567890HASH' not in rep
    assert '***' in rep


def test_load_schwab_config_rejects_non_https_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ('SCHWAB_APP_KEY', 'SCHWAB_APP_SECRET', 'SCHWAB_CALLBACK_URL'):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / '.env'
    env_file.write_text(
        'SCHWAB_APP_KEY=k\n'
        'SCHWAB_APP_SECRET=s\n'
        'SCHWAB_CALLBACK_URL=http://127.0.0.1:8182\n',
        encoding='utf-8',
    )
    with pytest.raises(sr.SchwabReadOnlyError, match='HTTPS'):
        sr.load_schwab_config(env_file)


def test_secure_token_write_and_health_thresholds(tmp_path: Path) -> None:
    token_path = tmp_path / '.schwab' / 'token.json'
    created = 1_700_000_000
    sr.write_token_securely(
        token_path,
        {'creation_timestamp': created, 'token': {'access_token': 'secret_tok'}},
    )

    assert token_path.exists()
    file_mode = stat.S_IMODE(os.stat(token_path).st_mode)
    dir_mode = stat.S_IMODE(os.stat(token_path.parent).st_mode)
    assert file_mode == 0o600
    assert dir_mode == 0o700

    # Day 1 -> OK
    h_ok = sr.read_token_health(token_path, now_ts=created + 86400, warn_hours=48)
    assert h_ok.status == 'OK'
    assert h_ok.remaining_seconds == 6 * 86400

    # Day 6 -> WARNING (24h left <= 48h)
    h_warn = sr.read_token_health(token_path, now_ts=created + 6 * 86400, warn_hours=48)
    assert h_warn.status == 'WARNING'
    assert h_warn.remaining_seconds == 86400

    # Day 7 + 10s -> EXPIRED
    h_exp = sr.read_token_health(token_path, now_ts=created + 7 * 86400 + 10, warn_hours=48)
    assert h_exp.status == 'EXPIRED'
    assert h_exp.remaining_seconds == -10


def test_parse_cash_and_margin_accounts_and_positions() -> None:
    cash_payload = {
        'securitiesAccount': {
            'type': 'CASH',
            'accountNumber': '12345678',
            'isDayTrader': False,
            'roundTrips': 0,
            'currentBalances': {
                'liquidationValue': 20500.0,
                'cashBalance': 8500.0,
                'cashAvailableForTrading': 8500.0,
                'unsettledCash': 1500.0,
            },
            'positions': [
                {
                    'longQuantity': 10.0,
                    'shortQuantity': 0.0,
                    'averagePrice': 580.0,
                    'marketValue': 6000.0,
                    'instrument': {'symbol': 'SPY', 'assetType': 'ETF'},
                },
                {
                    'longQuantity': 5.0,
                    'shortQuantity': 0.0,
                    'averagePrice': 220.0,
                    'marketValue': 1200.0,
                    'instrument': {'symbol': 'AAPL', 'assetType': 'EQUITY'},
                },
            ],
        }
    }
    snap = sr.parse_account_snapshot(cash_payload, 'HASH_CASH_0001')
    assert snap.account_type == 'CASH'
    assert snap.account_number_masked == '****5678'
    assert snap.settled_funds == pytest.approx(7000.0)
    assert snap.settled_funds_source == '估算(cashBalance - |unsettledCash|)'
    assert snap.strategy_shares == {'SPY': 10}
    assert [p.symbol for p in snap.other_positions] == ['AAPL']
    assert snap.fractional_strategy_positions == []

    margin_payload = {
        'securitiesAccount': {
            'type': 'MARGIN',
            'accountNumber': '99887766',
            'currentBalances': {
                'liquidationValue': 50000.0,
                'cashBalance': 12000.0,
                'availableFunds': 12000.0,
                'buyingPower': 24000.0,
                'buyingPowerNonMarginableTrade': 12000.0,
                'settledFunds': 12000.0,
            },
            'positions': [
                {
                    'longQuantity': 10.5,
                    'shortQuantity': 0.0,
                    'averagePrice': 500.0,
                    'marketValue': 5250.0,
                    'instrument': {'symbol': 'QQQ', 'assetType': 'ETF'},
                },
            ],
        }
    }
    m_snap = sr.parse_account_snapshot(margin_payload, 'HASH_MARGIN_0002')
    assert m_snap.account_type == 'MARGIN'
    assert m_snap.buying_power == pytest.approx(24000.0)
    assert m_snap.settled_funds == pytest.approx(12000.0)
    assert m_snap.settled_funds_source == 'currentBalances.settledFunds'
    assert [p.symbol for p in m_snap.fractional_strategy_positions] == ['QQQ']


def test_parse_quotes_computes_spread() -> None:
    payload = {
        'SPY': {
            'quote': {
                'bidPrice': 600.00,
                'askPrice': 600.06,
                'lastPrice': 600.03,
                'closePrice': 599.50,
                'bidSize': 10,
                'askSize': 12,
                'quoteTime': 1700000000000,
            }
        }
    }
    quotes = sr.parse_quotes(payload, ['SPY', 'QQQ'])
    assert len(quotes) == 1
    q = quotes[0]
    assert q.symbol == 'SPY'
    assert q.spread_usd == pytest.approx(0.06)
    assert q.spread_bps == pytest.approx(0.06 / 600.03 * 10000.0)


def test_cli_token_only_works_without_api_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ('SCHWAB_APP_KEY', 'SCHWAB_APP_SECRET', 'SCHWAB_TOKEN_PATH'):
        monkeypatch.delenv(key, raising=False)

    tok_path = tmp_path / 'token.json'
    tok_path.write_text(json.dumps({'creation_timestamp': 4_000_000_000, 'token': {}}), encoding='utf-8')
    env_file = tmp_path / '.env'
    env_file.write_text(f'SCHWAB_TOKEN_PATH={tok_path}\n', encoding='utf-8')

    rc = schwab_cli.main(['--env', str(env_file), '--token-only'])
    out = capsys.readouterr().out
    assert rc == 0
    assert '[OK]' in out


def test_readonly_module_contains_zero_order_mutation_calls() -> None:
    src = inspect.getsource(sr)
    for forbidden in ('place_order', 'replace_order', 'cancel_order'):
        assert forbidden not in src
