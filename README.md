# Pharos Staking Telegram Bot

Read-only Telegram bot for Pharos mainnet native staking (chain ID 1672). Scope and decisions: [project.md](./project.md);
design: [architecture.md](./architecture.md); plan: [tasks.md](./tasks.md). The bot indexes and reconciles staking
state and provides validator, delegator, epoch, and wallet views. Milestone 2 adds configurable alerts, epoch-close
digests, wallet rediscovery notices, and Telegram outbox delivery.

## Layout

| Path | Contents |
|---|---|
| `src/pharos_chain` | JSON-RPC client (httpx), `Ok`/`Reverted`/`Unavailable` results, ABI loading with SHA-256 pin, capability manifest and strict decoders, Multicall3 reads with batch fallback, conformance probe, discovery |
| `src/pharos_store` | SQLAlchemy Core schema v1, repositories, snapshot row builders |
| `src/pharos_worker` | Upgrade gate, baseline, log windows, reconciliation, heartbeat |
| `src/pharos_bot` | Telegram handlers (python-telegram-bot), the HTML rendering boundary, views |
| `src/pharos_common` | Typed settings (pydantic-settings), JSON logging with redaction, health check |
| `alembic/` | Baseline migration `0001` and monitoring migration `0002` |
| `pharos_staking.json` | The only ABI (Pharos team), SHA-256 `ebda0285…0360`, checked at startup |
| `scripts/` | Fixture recorder and spikes S1 (RPC budget) and S2 (discovery coverage) |

## Run with Docker Compose

1. `cp .env.example .env`, then set `TELEGRAM_BOT_TOKEN` and `POSTGRES_PASSWORD` (and `RPC_URLS` if not the public RPC).
2. `docker compose up -d --build`

Services: `postgres` (16), `worker` and `bot`. Both application services apply migrations at start (serialised by an
advisory lock). Health checks read `component_heartbeat`. To approve a new contract implementation in this milestone,
add it to `APPROVED_IMPLEMENTATIONS` and restart the worker; ingestion then replays from the upgrade block.

## Validate M2 on Atlantic testnet first

Copy [`.env.example`](./.env.example) to `.env.atlantic`, fill in a **separate Telegram bot token** and a PostgreSQL
password, and set:

```dotenv
RPC_URLS=https://atlantic.dplabs-internal.com
CHAIN_ID=688689
APPROVED_IMPLEMENTATIONS=0xc23417b7De6552e047A55216eC3bBB9Af5430eEE
RPC_RATE_PER_S=0.75
RPC_MAX_CONCURRENCY=1
```

The staking proxy, Multicall3 address and pinned ABI are unchanged. The allowlisted address above passed the
live Atlantic conformance probe; if Atlantic upgrades, probe the new implementation before approving it.

Run the probe before starting an isolated Compose project:

```sh
pytest tests/live/test_live_atlantic.py --run-live
PHAROS_ENV_FILE=.env.atlantic docker compose --env-file .env.atlantic -p pharos-atlantic up -d --build
```

The separate Compose project creates a fresh PostgreSQL volume. Do not reuse the mainnet database or point an
existing project at a different network. Atlantic currently has 30-minute epochs, so plan for about three hours
for the six-epoch delivery check. Use `/watch` or `/wallet add` to track at least one entity and check that epoch
digests are enabled in `/alerts`. For six consecutive boundaries after setup, compare the Telegram digests with
stored `epoch` rows and confirm the matching `notification_outbox` entries are `sent`. Repeat on mainnet before
marking M2 complete.

## Monitoring

Use `/alerts` to toggle alerts or reply with a stake threshold such as `100 bps` (1%) or `12.5 PROS`.
`EVAL_INTERVAL_S` controls evaluation cadence and `ALERT_DEFAULT_BPS` sets the default threshold. A digest waits
up to `DIGEST_MAX_WAIT_S` for readable boundary data before marking missing fields unavailable.
`TG_GLOBAL_RATE` and `TG_PER_CHAT_RATE` limit delivery. An expired sending lease is retried, so a crash after
Telegram accepts a message but before delivery is recorded can cause a duplicate. Admins can use `/admin status`
to check worker and outbox health.

## Run locally

```sh
uv pip install -e '.[dev]'          # or: pip install -e '.[dev]'
export DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/pharos RPC_URLS=https://rpc.pharos.xyz
python -m pharos_worker
TELEGRAM_BOT_TOKEN=... python -m pharos_bot
```

## Tests

```sh
pytest                      # unit + integration; integration starts a throwaway PostgreSQL 16 cluster
                            # from /usr/lib/postgresql/16/bin (override with PG_BIN) or uses TEST_DATABASE_URL
pytest tests/unit           # unit tests only (recorded mainnet fixtures in tests/fixtures)
pytest tests/live --run-live   # opt-in, throttled tests against https://rpc.pharos.xyz
```

Integration tests use a fake JSON-RPC endpoint (`tests/fakechain.py`) that can return 429/-32011, timeouts, reverts,
unknown blocks, skewed heads, a broken Multicall3 and implementation changes.

Re-record fixtures with `PYTHONPATH=src python scripts/record_fixtures.py` (about 60 throttled requests).
