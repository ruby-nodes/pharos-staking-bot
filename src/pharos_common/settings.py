from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

from eth_utils import is_hex_address, to_checksum_address
from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PINNED_ABI_SHA256 = "ebda028504f88e623fee4a974edc1fb92a57a3e6c68bfc6d7bc7dcdee9f10360"
APPROVED_IMPLEMENTATION_SEED = "0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A"

DEFAULT_RPC_SHARE = {"worker": (4.0, 4), "bot": (2.0, 2)}


def _split(value: object) -> object:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return value


def _address(value: str) -> str:
    if not is_hex_address(value):
        raise ValueError("must be a 0x-prefixed 20-byte hex address")
    return to_checksum_address(value)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    telegram_bot_token: SecretStr | None = None
    admin_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    tg_global_rate: float = Field(25.0, gt=0)
    tg_per_chat_rate: float = Field(1.0, gt=0)

    database_url: SecretStr

    rpc_urls: Annotated[list[str], NoDecode]
    chain_id: int = 1672
    staking_proxy: str = "0x4100000000000000000000000000000000000000"
    multicall3: str = "0xcA11bde05977b3631167028862bE2a173976CA11"
    abi_path: Path = Path("pharos_staking.json")
    abi_sha256: str = PINNED_ABI_SHA256

    approved_implementations: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [APPROVED_IMPLEMENTATION_SEED]
    )
    upgrade_policy: Literal["manual", "auto_structural"] = "manual"

    poll_interval_s: float = Field(15.0, gt=0)
    log_window_blocks: int = Field(1000, ge=1, le=1000)
    confirmation_lag_blocks: int = Field(30, ge=0, le=10_000)
    reconcile_pools_s: float = Field(300.0, gt=0)
    reconcile_positions_s: float = Field(300.0, gt=0)
    lookback_max_windows: int = Field(18, ge=0, le=100)

    rpc_rate_per_s: float | None = Field(None, gt=0)
    rpc_max_concurrency: int | None = Field(None, ge=1, le=64)
    rpc_timeout_s: float = Field(15.0, gt=0)
    rpc_max_retries: int = Field(3, ge=0, le=10)
    multicall_max_calls: int = Field(50, ge=2, le=500)
    breaker_failure_threshold: int = Field(5, ge=1)
    breaker_reset_s: float = Field(30.0, gt=0)

    # Decision 4: an alert whose underlying change (block time) is older than this is not sent individually;
    # each affected user gets one "delayed changes" summary instead.
    max_alert_age_s: int = Field(7200, gt=0)
    eval_interval_s: float = Field(60.0, gt=0)
    # Decision 2 (provisional): 100 bps (1%) and no absolute floor; users override per subscription.
    alert_default_bps: int = Field(100, ge=0, le=10_000)
    # How long an epoch-close digest waits for reconciliation at the boundary before it is sent with
    # "unavailable" for the entities that could not be read.
    digest_max_wait_s: float = Field(900.0, gt=0)
    outbox_max_attempts: int = Field(8, ge=1, le=100)
    outbox_lease_s: float = Field(120.0, gt=0)
    outbox_poll_s: float = Field(2.0, gt=0)
    # Decision 7: per-user caps and the per-user discovery cooldown.
    max_watch_validators: int = Field(20, ge=1)
    max_watch_wallets: int = Field(10, ge=1)
    discovery_cooldown_s: float = Field(30.0, ge=0)
    refresh_cooldown_s: float = Field(30.0, ge=0)

    # Decision 10: operator alerts go to every ADMIN_USER_IDS user who has started the bot.
    operator_alert_interval_s: float = Field(3600.0, gt=0)
    operator_lag_alert_s: float = Field(600.0, gt=0)
    operator_rpc_alert_s: float = Field(300.0, gt=0)
    operator_outbox_age_alert_s: float = Field(600.0, gt=0)
    operator_outbox_dead_alert: int = Field(10, ge=1)

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    chain_event_retention_days: int = Field(30, ge=1)
    outbox_retention_days: int = Field(30, ge=1)
    state_change_retention_days: int = Field(30, ge=1)
    retention_interval_s: float = Field(3600.0, gt=0)
    # Optional Prometheus text endpoint; unset means disabled.
    metrics_port: int | None = Field(None, ge=1, le=65535)
    metrics_host: str = "127.0.0.1"
    heartbeat_max_age_s: float = Field(180.0, gt=0)

    @field_validator("admin_user_ids", "rpc_urls", "approved_implementations", mode="before")
    @classmethod
    def _split_lists(cls, v: object) -> object:
        return _split(v)

    @field_validator("rpc_urls")
    @classmethod
    def _check_urls(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("at least one RPC URL is required")
        for url in v:
            if not url.startswith(("http://", "https://")):
                raise ValueError("RPC URLs must be http(s) URLs")
        return v

    @field_validator("staking_proxy", "multicall3")
    @classmethod
    def _check_address(cls, v: str) -> str:
        return _address(v)

    @field_validator("approved_implementations")
    @classmethod
    def _check_impls(cls, v: list[str]) -> list[str]:
        return [_address(a) for a in v]

    @field_validator("abi_sha256")
    @classmethod
    def _check_hash(cls, v: str) -> str:
        v = v.lower()
        if len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("must be a 64-character hex SHA-256")
        return v

    @field_validator("database_url")
    @classmethod
    def _check_db(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value()
        if raw.startswith("postgresql://") or raw.startswith("postgres://"):
            raw = "postgresql+asyncpg://" + raw.split("://", 1)[1]
        if not raw.startswith("postgresql+asyncpg://"):
            raise ValueError("must be a PostgreSQL URL (postgresql+asyncpg://...)")
        return SecretStr(raw)

    def rpc_share(self, component: str) -> tuple[float, int]:
        rate, conc = DEFAULT_RPC_SHARE.get(component, (2.0, 2))
        return (self.rpc_rate_per_s or rate, self.rpc_max_concurrency or conc)


def load_settings(component: str, env_file: str | None = ".env") -> Settings:
    try:
        settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as exc:
        lines = [f"invalid configuration for {component}:"]
        for err in exc.errors(include_input=False, include_url=False):
            loc = ".".join(str(p) for p in err.get("loc", ())).upper() or "?"
            lines.append(f"  {loc}: {err.get('msg')}")
        print("\n".join(lines), file=sys.stderr)
        raise SystemExit(2) from None
    if component == "bot" and settings.telegram_bot_token is None:
        print(f"invalid configuration for {component}:\n  TELEGRAM_BOT_TOKEN: required", file=sys.stderr)
        raise SystemExit(2)
    return settings
