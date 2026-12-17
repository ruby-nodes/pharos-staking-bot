# Deploy and operate the Pharos staking bot with Docker Compose

This guide is for operators deploying the bot with Compose on mainnet or Atlantic testnet. The bot
is read-only: it does not deploy validators, sign transactions or move funds. These instructions
describe the repository configuration; they are not evidence of a live deployment or production readiness.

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

1. In Telegram, open [@BotFather](https://t.me/BotFather) and send `/newbot`.
2. When prompted, choose a display name and a username. The username must end in `bot`; choose it
   carefully, as Telegram says it cannot be changed later. See Telegram's
   [bot creation instructions](https://core.telegram.org/bots/features#creating-a-new-bot).
3. Store the authentication token BotFather returns privately. Anyone with it can control the bot.
   Do not paste it into another chat, a shell command, or a Git commit. You will put it in the
   private environment file below.
4. Note the username so you can find and open the bot in Telegram. After the deployment starts, open
   its private chat and press **Start** or send `/start`.

Use separate bots and tokens for Atlantic and mainnet. Do not run multiple instances with the same token.

## 2. Choose a network

- **Atlantic testnet:** use `.env.atlantic` and the isolated `pharos-atlantic` Compose project below.
- **Mainnet:** use `.env`. [`.env.example`](../.env.example) supplies the mainnet RPC URL; the
  application defaults to chain ID `1672`.

Keep testnet and mainnet tokens, databases and backup locations separate. Do not repoint an existing
database or Compose project to a different network.

## 3. Configure the chosen network

If the chosen environment file already exists, preserve it and review it privately instead of
overwriting it. Otherwise copy the example using **one** of these blocks:

Mainnet:

```sh
cp .env.example .env
chmod 600 .env
```

Atlantic:

```sh
cp .env.example .env.atlantic
chmod 600 .env.atlantic
```

In the chosen file, set `TELEGRAM_BOT_TOKEN` and `POSTGRES_PASSWORD` to private values. Compose uses
the password for PostgreSQL and the application database URL. Both filenames are Git-ignored, but
still must not be shared or published. Restrict an existing file's permissions too.

### Atlantic settings and compatibility check

For mainnet, skip to the settings table below. For Atlantic, set the following in `.env.atlantic`:

```dotenv
RPC_URLS=https://atlantic.dplabs-internal.com
CHAIN_ID=688689
RPC_RATE_PER_S=0.75
RPC_MAX_CONCURRENCY=1
APPROVED_IMPLEMENTATIONS=
```

The [official Atlantic network page](https://docs.pharos.xyz/getting-started/network/atlantic-testnet)
lists the RPC and chain ID. The rate and concurrency settings apply per process; account for other
clients sharing the endpoint. The repository's Atlantic test uses the default staking proxy,
Multicall3 and pinned ABI, and tests implementation `0xc23417b7De6552e047A55216eC3bBB9Af5430eEE`.
This is historical structural-test evidence, not proof that the implementation is current or safe.
Before seeding `APPROVED_IMPLEMENTATIONS` with an independently reviewed address, run the read-only
compatibility check below. Do not approve an address merely to make startup work.

The empty approval list avoids seeding the application's default mainnet implementation. Existing
database decisions are separate from this setting. The check requires Python 3.12 or newer and the
project's development dependencies. Installation accesses the configured package source. If `.venv`
already exists, review it rather than recreating it; otherwise create it with the first command:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -v tests/live/test_live_atlantic.py::test_live_atlantic_conformance --run-live
```

This test contacts the public Atlantic RPC and checks its chain ID and implementation at a pinned
block. It uses hard-coded test settings, not `.env.atlantic`. If it fails or the implementation has
changed, stop and investigate; review the implementation and ABI before changing the allowlist. A
passing structural probe is not a security audit. For a reviewed matching implementation, set
`APPROVED_IMPLEMENTATIONS` in `.env.atlantic`; otherwise leave the gate unapproved.

Review these settings in [`.env.example`](../.env.example) and the
[configuration reference](../architecture.md#configuration):

| Setting | Operator guidance |
|---|---|
| `ADMIN_USER_IDS` | Comma-separated numeric Telegram user IDs. Configure only trusted admins; leave empty initially if you do not know their IDs. Step 5 explains discovery and activation. |
| `RPC_URLS` | Ordered, comma-separated HTTP(S) endpoints. Protect URLs containing keys. RPC rate and concurrency limits apply per process. |
| `UPGRADE_POLICY` | Defaults to `manual`. Review implementations before approval; a passing structural probe alone is not a safety review. |
| `APPROVED_IMPLEMENTATIONS` | Seeds approvals at worker startup. An admin rejection takes precedence over this list. Do not add an unreviewed address merely to make startup work. |
| `BACKUP_VOLUME`, `BACKUP_KEEP_DAYS`, `BACKUP_INTERVAL_S` | Backup destination and rotation; see the [backup runbook](./runbook-backup.md). |

## 4. Start the selected deployment

Define `dc` in each new shell, using **only the block for the selected network**. Both the Compose
interpolation file and the application environment file must match. Avoid conflicting environment
variables in the shell. For mainnet, this uses Compose's default project name:

```sh
dc() { PHAROS_ENV_FILE=.env docker compose --env-file .env "$@"; }
```

For Atlantic, the project name separates its Compose resources, including the database volume:

```sh
dc() { PHAROS_ENV_FILE=.env.atlantic docker compose --env-file .env.atlantic -p pharos-atlantic "$@"; }
```

Use the same selection for every command in this guide. Keep Atlantic's `BACKUP_VOLUME` separate from
mainnet's backup location. Then start and inspect the services:

```sh
dc up -d --build
dc ps
dc logs --tail=100 postgres worker bot
```

Compose starts `postgres`, `worker`, `bot` and `backup`. Worker and bot apply migrations on startup,
serialized by a database advisory lock. Allow time for migrations, the initial chain sweep and health
checks. PostgreSQL, worker and bot have health checks; backup does not. Application checks use
database heartbeats, so a healthy container alone does not establish correct chain data or delivery.

## 5. Connect Telegram, activate an admin and verify

1. Find the bot by the username chosen in BotFather. Open its private chat and press **Start** or
   send `/start`. Check that the welcome message names the intended network. Send `/help` and
   `/status`; investigate unavailable or stale data.
2. To discover your numeric Telegram user ID without a third-party bot, start only your own private
   chat first, then run this against the selected deployment:

   ```sh
   dc exec -T postgres psql -U pharos -d pharos -c 'SELECT user_id, created_at FROM tg_user ORDER BY created_at;'
   ```

   The row created by `/start` contains your ID. If other people have already started the bot,
   identify the correct row carefully; do not guess. IDs are private user data. For additional admins,
   compare the list before and after each trusted person starts a private chat; identify each ID
   before proceeding.
3. Add the trusted numeric IDs, separated by commas, to `ADMIN_USER_IDS` in the selected environment
   file. Recreate services with `dc up -d`. Each admin must send `/start` in their own private chat to
   receive operator alerts. Send `/admin status` as an admin; check worker, gate, RPC, indexing and
   outbox information, and confirm the indexed block advances over time.
4. Send `/validators`, choose a displayed validator number, and send `/validator <number>` and
   `/watch <number>` with that number substituted. Send `/watch` to check the list, then `/alerts`
   to check that epoch-close digests are enabled; use the toggle button if needed. Verify actual
   Telegram delivery after an epoch closes; the
   [Atlantic testing guide](./atlantic-testnet.md) covers the full six-epoch check. Optional:
   `/wallet add <public-address> test` and `/positions` track a public wallet; never provide its key.

The bot starts from a current baseline, not complete chain history. First reconciliation is a silent
baseline. `/stop` deletes the user's stored data; do not use it before checking any delivery evidence.

Changing the environment file requires recreating affected containers, for example with
`dc up -d`. Recheck health and status afterwards. Never share unredacted logs.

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
days by default. Check `dc logs backup` and arrange encrypted off-host copies. The
[backup and restore runbook](./runbook-backup.md) covers restore checks, recovery, data that cannot
be rebuilt and possible duplicate alerts. A real-deployment restore drill remains a rollout criterion.
Its `docker compose` commands must use the same network-specific `dc` selection defined above.
Do not delete Compose volumes as a troubleshooting shortcut.

## Troubleshooting

Use `dc ps` and `dc logs --tail=100 postgres worker bot backup` locally;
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
