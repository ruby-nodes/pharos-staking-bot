# Pharos Staking Telegram Bot

Read-only Telegram bot for Pharos mainnet native staking (chain ID 1672). Scope and decisions: [project.md](./project.md);
design: [architecture.md](./architecture.md); plan: [tasks.md](./tasks.md). This is Milestone 1 (working slice): chain
access, upgrade gate, baseline, log ingestion, reconciliation, wallet discovery, and the validator, epoch, wallet and
position views. Alerts and outbox delivery arrive in Milestone 2.

## Layout

| Path | Contents |
|---|---|
| `src/pharos_chain` | JSON-RPC client (httpx), `Ok`/`Reverted`/`Unavailable` results, ABI loading with SHA-256 pin, capability manifest and strict decoders, Multicall3 reads with batch fallback, conformance probe, discovery |
| `src/pharos_store` | SQLAlchemy Core schema v1, repositories, snapshot row builders |
| `src/pharos_worker` | Upgrade gate, baseline, log windows, reconciliation, heartbeat |
| `src/pharos_bot` | Telegram handlers (python-telegram-bot), the HTML rendering boundary, views |
| `src/pharos_common` | Typed settings (pydantic-settings), JSON logging with redaction, health check |
| `alembic/` | Fresh baseline migration `0001` |
| `pharos_staking.json` | The only ABI (Pharos team), SHA-256 `ebda0285…0360`, checked at startup |
| `scripts/` | Fixture recorder and spikes S1 (RPC budget) and S2 (discovery coverage) |

## Run with Docker Compose

1. `cp .env.example .env`, then set `TELEGRAM_BOT_TOKEN` and `POSTGRES_PASSWORD` (and `RPC_URLS` if not the public RPC).
2. `docker compose up -d --build`

Services: `postgres` (16), `worker` and `bot`. Both application services apply migrations at start (serialised by an
advisory lock). Health checks read `component_heartbeat`. To approve a new contract implementation in this milestone,
add it to `APPROVED_IMPLEMENTATIONS` and restart the worker; ingestion then replays from the upgrade block.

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
