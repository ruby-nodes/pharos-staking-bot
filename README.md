# Pharos Staking Telegram Bot

Read-only Telegram bot for Pharos mainnet native staking (chain ID 1672). Scope and decisions: [project.md](./project.md);
design: [architecture.md](./architecture.md); plan: [tasks.md](./tasks.md). The bot indexes and reconciles staking
state and provides validator, delegator, epoch, and wallet views. Milestone 2 adds configurable alerts, epoch-close
digests, wallet rediscovery notices, and Telegram outbox delivery. Milestone 3 adds the admin approval workflow for
contract upgrades, RPC failover, operator alerts, optional metrics, retention, backups and per-user caps; its
security review and rollout are still pending (see [tasks.md](./tasks.md)).

## Layout

| Path | Contents |
|---|---|
| `src/pharos_chain` | JSON-RPC client (httpx), `Ok`/`Reverted`/`Unavailable` results, ABI loading with SHA-256 pin, capability manifest and strict decoders, Multicall3 reads with batch fallback, conformance probe, discovery |
| `src/pharos_store` | SQLAlchemy Core schema v1, repositories, snapshot row builders |
| `src/pharos_worker` | Upgrade gate and admin decisions, baseline, log windows, reconciliation, alerts and digests, operator alerts, retention, heartbeat |
| `src/pharos_bot` | Telegram handlers (python-telegram-bot), the HTML rendering boundary, views |
| `src/pharos_common` | Typed settings (pydantic-settings), JSON logging with redaction, health check, optional metrics endpoint |
| `alembic/` | Baseline migration `0001`, monitoring migration `0002`, reliability migration `0003` |
| `pharos_staking.json` | The only ABI (Pharos team), SHA-256 `ebda0285…0360`, checked at startup |
| `scripts/` | Fixture recorder, spikes S1 (RPC budget) and S2 (discovery coverage), `backup.sh` and `restore_check.sh` |
| `docs/` | [Backup and restore runbook](./docs/runbook-backup.md) |

## Run with Docker Compose

1. `cp .env.example .env`, then set `TELEGRAM_BOT_TOKEN` and `POSTGRES_PASSWORD` (and `RPC_URLS` if not the public RPC).
2. `docker compose up -d --build`

Services: `postgres` (16), `worker`, `bot` and `backup` (daily `pg_dump` with rotation, see the
[runbook](./docs/runbook-backup.md)). Both application services apply migrations at start (serialised by an
advisory lock). Health checks read `component_heartbeat`.

When the staking proxy is upgraded to an implementation that is not approved, the worker closes the upgrade gate,
probes the new implementation and sends each admin a direct message. With `UPGRADE_POLICY=manual` (the default), an
admin reviews `/admin status` and sends `/approve_impl <address>` or `/reject_impl <address>` in a private chat. The
decision is stored in the database; on its next poll the worker reopens the gate and replays from the upgrade block,
or keeps it closed. Adding the address to `APPROVED_IMPLEMENTATIONS` and restarting the worker also approves it,
unless an admin rejected it. Alerts held by the pause whose change is older than `MAX_ALERT_AGE_S` (2 h) are not sent
one by one; each affected user gets one "delayed changes" notice instead.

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
(or `/status`) to check worker, RPC and outbox health and any implementation awaiting a decision.

Each user can watch up to `MAX_WATCH_VALIDATORS` (20) validators and track up to `MAX_WATCH_WALLETS` (10) wallets,
and wallet discovery runs at most once per `DISCOVERY_COOLDOWN_S` (30 s) per user. Commands over a cap explain the
limit and change nothing.

## Operations

- **RPC failover:** `RPC_URLS` is an ordered, comma-separated list. Each URL has its own circuit breaker
  (`BREAKER_FAILURE_THRESHOLD`, `BREAKER_RESET_S`); a URL that rate-limits, times out or fails is skipped and
  retried after the reset interval. Reverts never fail over. If every URL is down, data is shown as unavailable.
  The public endpoint is the default.
- **Operator alerts:** admins (`ADMIN_USER_IDS`, after they have sent `/start`) get direct messages when the gate
  closes or reopens, an implementation is rejected, the worker halts, indexing lags more than 10 minutes, no RPC URL
  answers for 5 minutes, or the outbox backs up or fails. Repeats of one kind are limited to one per hour
  (`OPERATOR_*` settings in [`.env.example`](./.env.example)).
- **Metrics:** set `METRICS_PORT` to serve Prometheus text metrics at `/metrics` from each process (off by default,
  no extra dependency). Use `METRICS_HOST=0.0.0.0` inside Compose and do not publish the port publicly.
- **Retention:** the worker deletes `chain_event`, evaluated `state_change` and delivered or failed outbox rows after
  `CHAIN_EVENT_RETENTION_DAYS`, `STATE_CHANGE_RETENTION_DAYS` and `OUTBOX_RETENTION_DAYS` (30 days each), never rows
  at or after the log cursor or a pending upgrade block.
- **Backups:** see [docs/runbook-backup.md](./docs/runbook-backup.md) for backups, restores, restore checks and what
  can be rebuilt from the chain.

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
unknown blocks, skewed heads, a broken Multicall3 and implementation changes, and can serve several RPC URLs with
separate faults. `tests/integration/test_crash_injection.py` crashes the worker and the outbox sender at every
transaction boundary and checks that a restart reaches the same database state. `tests/integration/test_backup.py`
runs the backup and restore-check scripts with the PostgreSQL 16 client tools.

Re-record fixtures with `PYTHONPATH=src python scripts/record_fixtures.py` (about 60 throttled requests).
