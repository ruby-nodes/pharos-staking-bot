from __future__ import annotations

import json
import logging

import pytest

from pharos_common.logs import JsonFormatter, RedactingFilter, hash_user_id, redact, set_user_hash_key
from pharos_common.settings import Settings, load_settings

REQ = {"database_url": "postgresql://u:secretpw@db/x", "rpc_urls": "https://rpc.pharos.xyz"}


def make(**kw: object) -> Settings:
    return Settings(_env_file=None, **{**REQ, **kw})  # type: ignore[arg-type]


def test_defaults_match_architecture() -> None:
    s = make()
    assert s.chain_id == 1672 and s.log_window_blocks == 1000 and s.confirmation_lag_blocks == 30
    assert s.poll_interval_s == 15 and s.reconcile_pools_s == 300 and s.lookback_max_windows == 18
    assert s.multicall_max_calls == 50 and s.upgrade_policy == "manual"
    assert s.approved_implementations == ["0xcfc9b0dcdEDABf2CEfE34D49661C93ae18041e7A"]
    assert s.max_watch_validators == 20 and s.max_watch_wallets == 10 and s.discovery_cooldown_s == 30
    assert s.rpc_share("worker") == (4.0, 4) and s.rpc_share("bot") == (2.0, 2)
    assert s.database_url.get_secret_value().startswith("postgresql+asyncpg://")


@pytest.mark.parametrize(
    "over",
    [{"log_window_blocks": 1001}, {"rpc_urls": "ftp://x"}, {"staking_proxy": "0x1234"}, {"upgrade_policy": "auto"},
     {"abi_sha256": "abc"}, {"approved_implementations": "nope"}],
)
def test_invalid_config_rejected(over: dict) -> None:
    with pytest.raises(Exception):
        make(**over)


def test_load_settings_exits_without_leaking_secrets(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:topsecret@db/x")
    monkeypatch.setenv("RPC_URLS", "https://rpc.pharos.xyz")
    monkeypatch.setenv("LOG_WINDOW_BLOCKS", "5000")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij")
    with pytest.raises(SystemExit) as exc:
        load_settings("worker", env_file=None)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "LOG_WINDOW_BLOCKS" in err and "topsecret" not in err and "ABCDEFGH" not in err


def test_bot_requires_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setenv("RPC_URLS", "https://rpc.pharos.xyz")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        load_settings("bot", env_file=None)


def test_redaction_and_user_hash() -> None:
    assert "rpc.example" not in redact("calling https://rpc.example/key/abc123 failed")
    assert "ABCDEFGHIJ" not in redact("https://api.telegram.org/bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij/getMe")
    assert "ABCDEFGHIJ" not in redact("token 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij")
    set_user_hash_key("k1")
    a = hash_user_id(42)
    assert a != "42" and len(a) == 12 and a == hash_user_id(42)
    set_user_hash_key("k2")
    assert hash_user_id(42) != a


def test_json_log_line_is_redacted() -> None:
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "rpc %s down", ("https://secret.rpc/key",), None)
    rec.detail = "see https://secret.rpc/key"
    RedactingFilter().filter(rec)
    line = json.loads(JsonFormatter("worker").format(rec))
    assert "secret.rpc" not in json.dumps(line) and line["component"] == "worker"


def test_m3_operational_defaults() -> None:
    s = make()
    assert s.upgrade_policy == "manual" and s.max_alert_age_s == 7200  # decisions 1 and 4
    assert (s.chain_event_retention_days, s.state_change_retention_days, s.outbox_retention_days) == (30, 30, 30)
    assert s.retention_interval_s == 3600 and s.metrics_port is None and s.metrics_host == "127.0.0.1"
    assert (s.operator_lag_alert_s, s.operator_rpc_alert_s, s.operator_outbox_age_alert_s) == (600, 300, 600)
    assert s.operator_alert_interval_s == 3600 and s.operator_outbox_dead_alert == 10
    assert make(rpc_urls="https://a.example, https://b.example").rpc_urls == ["https://a.example", "https://b.example"]
    with pytest.raises(Exception):
        make(metrics_port=0)
