# Deploy and operate the Pharos staking bot with Docker Compose

This guide is for operators of the existing Compose deployment. The bot is read-only: it does not
deploy validators, sign transactions or move funds. These instructions describe the repository
configuration; they are not evidence of a live deployment or production readiness.

**Before production:** follow the [Atlantic testing guide](./atlantic-testnet.md), including the
six-epoch delivery check. The [milestones](../tasks.md) also call for a mainnet delivery check,
security and privacy review, drills, and a private beta before public rollout. A structural contract
probe is not a security audit.

## Prerequisites

- A Linux machine or VM with Docker Engine and the Compose plugin, and outbound HTTPS access to
  Telegram and the chosen RPC endpoint. Run the commands below from the repository root.
- Access to this repository and permission to build images and run Compose. The image build installs
  Python dependencies; it requires access to the configured package source.
- A private place to store a Telegram bot token, a unique PostgreSQL password, and any RPC credentials.
  Never give the bot a wallet private key or recovery phrase.

The database and backups contain Telegram user IDs and wallet addresses. Restrict access, encrypt
off-host backups, and redact tokens, passwords, user IDs, wallet mappings and keyed RPC URLs from
diagnostics before sharing them.

## 1. Create a Telegram bot

Use [@BotFather](https://t.me/BotFather) and follow Telegram's
[bot tutorial](https://core.telegram.org/bots/tutorial), including `/newbot`. Save the token securely;
do not paste it into chat, a shell command, or a Git commit. Use a separate bot and token for Atlantic
testing and do not run multiple instances with the same token.

## 2. Choose a network

- **Atlantic testnet:** follow the [Atlantic guide](./atlantic-testnet.md) for its network settings,
  compatibility probe, isolated Compose project and testing. Use its Compose commands consistently
  rather than the mainnet commands below.
- **Mainnet:** [`.env.example`](../.env.example) supplies the mainnet RPC URL; the application
  defaults to chain ID `1672`. Continue below only for an intended mainnet deployment.

Keep testnet and mainnet tokens, databases and backup locations separate. Do not repoint an existing
database or Compose project to a different network.

## 3. Configure mainnet

If `.env` already exists, preserve it and review its settings privately. Otherwise copy the example:

```sh
cp .env.example .env
chmod 600 .env
```

In `.env`, set `TELEGRAM_BOT_TOKEN` and `POSTGRES_PASSWORD` to private values. Compose uses the
password for PostgreSQL and the application database URL. `.env` is Git-ignored, but still must not
be shared or published. Restrict an existing file's permissions too.

Review these settings in [`.env.example`](../.env.example) and the
[configuration reference](../architecture.md#configuration):

| Setting | Operator guidance |
|---|---|
| `ADMIN_USER_IDS` | Comma-separated numeric Telegram user IDs. Configure only trusted admins; they must send `/start` in a private chat to receive operator alerts. The [Atlantic guide](./atlantic-testnet.md#5-connect-telegram-and-enable-admin-access) describes how to identify an ID privately; use the commands for the correct Compose project. |
| `RPC_URLS` | Ordered, comma-separated HTTP(S) endpoints. Protect URLs containing keys. RPC rate and concurrency limits apply per process. |
| `UPGRADE_POLICY` | Defaults to `manual`. Review implementations before approval; a passing structural probe alone is not a safety review. |
| `APPROVED_IMPLEMENTATIONS` | Seeds approvals at worker startup. An admin rejection takes precedence over this list. Do not add an unreviewed address merely to make startup work. |
| `BACKUP_VOLUME`, `BACKUP_KEEP_DAYS`, `BACKUP_INTERVAL_S` | Backup destination and rotation; see the [backup runbook](./runbook-backup.md). |

## 4. Start and verify mainnet

```sh
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 postgres worker bot
```

Compose starts `postgres`, `worker`, `bot` and `backup`. Worker and bot apply migrations on startup,
serialized by a database advisory lock. Allow time for migrations, the initial chain sweep and health
checks. PostgreSQL, worker and bot have health checks; backup does not. Application checks use
database heartbeats, so a healthy container alone does not establish correct chain data or delivery.

In a private chat with your bot:

1. Send `/start`, then `/help` and `/status`. Check the network shown in the welcome message and
   investigate unavailable or stale data.
2. As a configured admin who has sent `/start`, send `/admin status`. Check the worker, gate, RPC,
   indexing and outbox information. Confirm the indexed block advances over time.
3. Use `/validators`, `/watch` and `/alerts` to set up a suitable test watch and digest. Check actual
   Telegram delivery; follow the [Atlantic guide](./atlantic-testnet.md) for the full delivery test.

Changing the environment file requires recreating affected containers, for example with
`docker compose up -d`. Recheck health and status afterwards. Never share unredacted logs.

## Operations

### Upgrades and the gate

An unapproved staking implementation closes the upgrade gate while the worker probes it; ingestion
and alerts pause. Admins who have started the bot can receive a direct message. With the default
manual policy, inspect `/admin status`, independently review the implementation and probe results,
then use `/approve_impl <address>` or `/reject_impl <address>` in a private chat. Decisions are
stored in the database; the worker applies the newest decision for an address.

On approval, the gate can reopen and ingestion resumes from the upgrade block. After rejection the
gate stays closed; the worker continues checking for a subsequent implementation. Events from the
rejected implementation's period are not ingested; the worker re-reads current state instead. Alerts
whose changes are older than `MAX_ALERT_AGE_S` (default two hours) are summarized in a delayed-changes
notice rather than sent individually. See [architecture](../architecture.md) for the design.

### Monitoring and alerts

- `/alerts` controls alert toggles and stake thresholds, such as `100 bps` or `12.5 PROS`.
  `EVAL_INTERVAL_S`, `ALERT_DEFAULT_BPS` and `DIGEST_MAX_WAIT_S` control evaluation, the default
  threshold and digest wait. `TG_GLOBAL_RATE` and `TG_PER_CHAT_RATE` limit delivery.
- A crash after Telegram accepts a message but before delivery is recorded can cause a duplicate.
  Check real messages as well as outbox status.
- Admin operator alerts cover gate changes, rejected implementations, worker halts, indexing lag,
  RPC outages and outbox problems. Conditions and repeat intervals are configurable with the
  `OPERATOR_*` settings in [`.env.example`](../.env.example).
- Per-user defaults are 20 watched validators and 10 wallets; wallet discovery has a 30-second
  cooldown. Wallet discovery can miss pools; users can add one with `/addpool`.
- `RPC_URLS` supports ordered failover and a circuit breaker per URL. Retryable rate-limit, timeout
  and transport failures move to the next available URL; reverts do not trigger failover. If all
  endpoints are unavailable, investigate provider health and configured limits.
- Optional Prometheus metrics are disabled unless `METRICS_PORT` is set. Inside Compose, use
  `METRICS_HOST=0.0.0.0` to reach the endpoint from the Compose network; do not publish it publicly.
- The worker applies retention to chain events, evaluated state changes and delivered or failed
  outbox rows. The three retention settings default to 30 days; see [`.env.example`](../.env.example).

### Backups and recovery

The backup service runs a database dump at startup and then daily by default, keeping dumps for 14
days by default. Check `docker compose logs backup` and arrange encrypted off-host copies. The
[backup and restore runbook](./runbook-backup.md) covers restore checks, recovery, data that cannot
be rebuilt and possible duplicate alerts. A real-deployment restore drill remains a rollout criterion.
Do not delete Compose volumes as a troubleshooting shortcut.

## Troubleshooting

Use `docker compose ps` and `docker compose logs --tail=100 postgres worker bot backup` locally;
redact sensitive material before sharing.

| Symptom | Check |
|---|---|
| A service exits or remains unhealthy | Check its logs, required environment settings and PostgreSQL health. Allow startup and migrations time to finish. Worker and bot health checks depend on fresh database heartbeats. |
| Worker cannot start or data is unavailable | Check RPC reachability and rate limits, the intended network and `CHAIN_ID`. The worker checks the chain ID and pinned ABI at startup. |
| Gate closed or data frozen | Check `/admin status` and worker logs. Investigate the implementation and probe; do not bypass review to restore service. |
| No bot response or alerts | Check token and bot logs privately, use a private chat, verify `/start`, watches and `/alerts`, and inspect outbox status. For operator messages, confirm the admin ID and that the admin has not blocked the bot. |
| Backup failure | Check backup logs and destination access; follow the [runbook](./runbook-backup.md) for restore testing and recovery. |

## Local development and tests

For development outside Compose, Python 3.12 or newer is required. Install with
`uv pip install -e '.[dev]'` or `pip install -e '.[dev]'`, configure `DATABASE_URL` and `RPC_URLS`
privately, then run `python -m pharos_worker` and `python -m pharos_bot` in separate processes.
The bot also needs `TELEGRAM_BOT_TOKEN`.

`pytest tests/unit` runs unit tests; `pytest` also selects integration tests, which need a disposable
PostgreSQL 16 cluster or a dedicated `TEST_DATABASE_URL`. Missing local PostgreSQL binaries cause
relevant tests to skip; `PG_BIN` overrides their default location. Never use a deployed database as
the test server. `pytest tests/live --run-live` opts into live RPC tests and contacts external
services. Fixture recording via `PYTHONPATH=src python scripts/record_fixtures.py` also contacts RPC.
Review the [Atlantic guide](./atlantic-testnet.md) before running its live or transaction scenarios.
