# Atlantic testnet deployment and testing

This guide starts an **isolated test deployment** of the read-only bot on Pharos Atlantic, then exercises it
with automated tests and a real Telegram chat. It does not deploy a validator or a staking contract, sign
transactions through the bot, or establish that the bot is ready for production. A separate, opt-in runner
below can sign Atlantic testnet transactions from a dedicated wallet. The security review and live rollout
criteria in [tasks.md](../tasks.md) are still pending.

## 1. Before you start

- Use a Linux machine or VM with Docker Engine and the Compose plugin, and outbound HTTPS access to Telegram
  and Atlantic. Run the commands below from the root of this repository.
- Create a **new, separate** Telegram bot with [@BotFather](https://t.me/BotFather) using `/newbot`. Keep
  its token secret; never paste it into a chat, a Git commit, or a terminal command. See the
  [Telegram tutorial](https://core.telegram.org/bots/tutorial).
- Have a test Telegram account and, optionally, a **public** Atlantic wallet address with staking positions.
  Never give the bot a private key or recovery phrase. Wallet tracking is read-only and does not require funds.
- Do not share the mainnet bot token or database with this deployment. The database and its backups contain
  Telegram IDs and wallet addresses; restrict access to both.

## 2. Configure Atlantic

If `.env.atlantic` already exists, preserve and inspect it instead of overwriting it. Otherwise:

```sh
cp .env.example .env.atlantic
chmod 600 .env.atlantic
```

Edit `.env.atlantic` privately and set these values (replace placeholders; do not include angle brackets):

```dotenv
TELEGRAM_BOT_TOKEN=<your separate test bot token>
POSTGRES_PASSWORD=<a strong, unique password>
RPC_URLS=https://atlantic.dplabs-internal.com
CHAIN_ID=688689
APPROVED_IMPLEMENTATIONS=0xc23417b7De6552e047A55216eC3bBB9Af5430eEE
RPC_RATE_PER_S=0.75
RPC_MAX_CONCURRENCY=1
```

Leave `ADMIN_USER_IDS` empty for now if you do not know your numeric Telegram user ID; configure it in
step 5. Leave `UPGRADE_POLICY` at its default, `manual`. The testnet uses the same configured staking proxy,
Multicall3 address and pinned ABI as this project. The implementation above was previously structurally
probed, not verified as safe or confirmed by Pharos. The probe in step 3 checks whether it has changed.

The [official Atlantic network page](https://docs.pharos.xyz/getting-started/network/atlantic-testnet)
lists the RPC, chain ID, [explorer](https://atlantic.pharosscan.xyz/) and public RPC rate limit. The limit
is shared with other clients using your endpoint; the bot's RPC rate setting applies **per process**, not
to both processes combined.

## 3. Run automated checks before deployment

Use Python 3.12 or newer and install the project and test dependencies into a virtual environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
```

For PostgreSQL integration tests, install PostgreSQL 16 binaries at `/usr/lib/postgresql/16/bin`, set
`PG_BIN` to their directory, or set `TEST_DATABASE_URL` to a **dedicated disposable PostgreSQL 16 server**.
The test user must be able to create and drop databases; tests create temporary databases on that server.
Do not point this at the deployed bot database or a shared production server. Run as a non-root user:
PostgreSQL `initdb` refuses root. Tests that cannot find PostgreSQL are **skipped**, not passed.

```sh
python -m pytest -q tests/unit \
  tests/integration/test_bot_views.py tests/integration/test_monitoring_bot.py \
  tests/integration/test_alerts.py tests/integration/test_outbox.py \
  tests/integration/test_admin_approval.py tests/integration/test_gate.py \
  tests/integration/test_crash_injection.py tests/integration/test_caps.py \
  tests/integration/test_rediscovery.py
```

Check the final summary for failures **and skips**. These scenarios use a fake chain and fake Telegram;
they do not send real messages or validate Atlantic's current state. See the scenario table below.
For the entire offline suite, run `python -m pytest -q`; live tests are skipped unless enabled.

Now run the read-only public Atlantic compatibility probe:

```sh
python -m pytest -v tests/live/test_live_atlantic.py::test_live_atlantic_conformance --run-live
```

It checks the chain ID, current implementation and structural ABI compatibility at a pinned block.
It is hard-coded to the public Atlantic RPC and the implementation above: changing `.env.atlantic`
does **not** change what this test probes. A passing structural probe is not a security audit. If it
fails, or reports a new implementation, **stop**: investigate RPC availability and review the new
implementation and ABI before changing the allowlist. Do not approve it merely to make startup work.
The additional `test_live_atlantic_worker_bootstrap` test requires the disposable PostgreSQL setup above.

## 4. Start the isolated deployment

In the same shell define this shortcut; re-enter it in each new shell before using `dc`:

```sh
dc() { PHAROS_ENV_FILE=.env.atlantic docker compose --env-file .env.atlantic -p pharos-atlantic "$@"; }
dc up -d --build
dc ps
dc logs --tail=100 worker bot
```

Both `--env-file` and `PHAROS_ENV_FILE` matter: the first supplies Compose interpolation, including
the PostgreSQL password; the second supplies application settings. The project name creates separate
Compose resources and a separate PostgreSQL volume. Keep it consistent on every command. Do not set
`BACKUP_VOLUME` to a mainnet location, or reuse a mainnet database. Do not run another bot instance
with the same token.

Allow time for migrations, the initial chain sweep and health checks. `dc ps` should eventually show
the PostgreSQL, worker and bot services healthy; the backup service has no health check. In logs look
for repeated errors rather than expecting immediate readiness. Do not publish logs containing user data
or secrets. If startup fails, use `dc logs --tail=200 postgres worker bot` and the troubleshooting
section below.

## 5. Connect Telegram and enable admin access

1. Open a **private** chat with the test bot and send `/start`. The reply should identify **Atlantic
   testnet** and say it is read-only. Send `/help` and `/status`.
2. To find your numeric Telegram user ID without sending it to a third-party bot, start only your own
   private chat first, then run:

   ```sh
   dc exec -T postgres psql -U pharos -d pharos -c 'SELECT user_id, created_at FROM tg_user ORDER BY created_at;'
   ```

   The row created by your `/start` contains your ID. If other people have already started the bot,
   identify the correct row carefully; **do not guess**. IDs are private user data.
3. Add that numeric ID to `ADMIN_USER_IDS` in `.env.atlantic` (comma-separated for multiple admins),
   then run `dc up -d` to recreate services with the updated environment. Send `/admin status` in
   the private chat. It should show indexing, gate, RPC and outbox information. Administrators must
   have sent `/start` to receive direct operator alerts.
4. Send `/validators`, choose a displayed validator number, then `/validator <number>` and
   `/watch <number>`. Check `/watch` lists it. Use `/alerts` to ensure epoch-close digests are enabled.
   Optionally use `/wallet add <public-address> test` and `/positions`. Discovery may miss pools;
   `/addpool <wallet-address> <64-hex-character-pool-id>` adds one manually.

The bot starts from a current baseline, not complete chain history. First reconciliation is a silent
baseline, not a notification for every pre-existing position. `/stop` deletes the user's stored data;
do not use it until any delivery evidence you need has been checked.

## 6. Automated scenarios

The command in step 3 runs these repeatable scenarios without a live Telegram token:

| Scenario | Automated evidence | Expected result |
|---|---|---|
| Views, wallet discovery, closed gate and RPC outage | `test_bot_views.py` | Data is labelled with its block; unavailable data is not presented as zero or empty; discovery admits it may miss pools. |
| Alert UI and access | `test_monitoring_bot.py`, `test_caps.py` | Toggles and thresholds work; private/admin restrictions, caps and discovery cooldown are enforced. |
| Stake, withdrawals and digest | `test_alerts.py` | Thresholds, new/claimable withdrawals, boundary data, timeouts and replay deduplication behave as tested. |
| Telegram delivery | `test_outbox.py` | Fake Telegram receives a worker digest; rate limits, retries, blocking and 1,000 queued messages are exercised. |
| Upgrade and recovery | `test_gate.py`, `test_admin_approval.py`, `test_crash_injection.py` | A simulated upgrade closes the gate; approval/replay and transaction-boundary crashes are exercised. |
| Wallet rediscovery | `test_rediscovery.py` | Discovery changes and notifications are tested against the fake chain. |

These are not live fault drills and do not prove real Telegram delivery, a 30-minute outage recovery, or
six consecutive live epochs. A crash after Telegram accepts a message but before the bot records delivery
can still produce a duplicate.

## 7. Real Telegram and six-epoch check

Run the following on the isolated Atlantic deployment. Record the date, bot version, selected test account,
watch setup, epoch numbers and results in your own test log. Do not put tokens or wallet/user mappings in
public reports.

### Preparing a test wallet

Use a dedicated Atlantic wallet, not a wallet holding real assets or used by another process. Keep its
private key outside the bot and this repository. For controlled transaction scenarios, fund it with only
the testnet PROS needed for the planned delegations plus fees. The bot itself never signs or sends transactions.
I could not verify an official faucet; ask the Pharos team for a current source rather than relying on an
unverified faucet.

Choose a pool that accepts delegation, is not pending exit, has capacity and does not require an approver.
See the [official delegation guide](https://docs.pharos.xyz/native-staking/delegation). Add the public wallet
and pool in the private chat **before** creating test activity:

```text
/wallet add <public-wallet-address> test
/addpool <public-wallet-address> <64-hex-character-pool-id>
/positions
/alerts
```

In `/alerts`, enable the wallet's position-change alert and set a low threshold such as `0 bps`; keep
epoch-close digests enabled too. Allow the worker to reconcile the initially empty position before
delegating. Otherwise the first observed position becomes a silent baseline and an expected first-change
alert can be missed. Do not reuse the pool for a controlled run if the test wallet already has a position,
pending stake or an outstanding withdrawal in that pool.

Separate delegations to the same pool must wait for pending stake to become effective. A withdrawal request
is not a payout: wait for its actual unlock epoch before claiming, and note that requests cannot be cancelled.
The [official withdrawal instructions](https://docs.pharos.xyz/native-staking/stake-and-unstake) describe
the applicable restrictions; do not assume the unlock interval is the same as the six-epoch digest check.

### Automated account checks

The read-only checker runs inside the existing worker container, using its Atlantic configuration and database
connection. It does not need a wallet key or Telegram token from you. Replace the three placeholders with
the public wallet address, full pool ID and numeric Telegram user ID:

```sh
dc exec -T worker python - \
  --wallet 0xYOUR_WALLET --pool 0xYOUR_POOL_ID --user-id 123456789 \
  < scripts/atlantic_check.py
```

The JSON report checks the actual chain ID, open approved gate, matching implementation, heartbeats,
indexing lag, wallet and alert settings, and the worker's stake, effective-stake and pending-stake snapshot
against contract reads at the snapshot's block. A missing, stale or unavailable snapshot fails rather than
being treated as zero. The report's `change_marker` is the latest state-change ID: save it **before**
your next transaction. If a check fails, fix the setup and rerun. Exit codes: `0` all checks passed,
`1` a check failed or evidence is not ready, `2` invalid arguments, configuration or database failure.

After you manually submit a delegation or withdrawal request, wait for the worker and outbox to process it,
then rerun with the transaction hash and the previously saved marker:

```sh
dc exec -T worker python - \
  --wallet 0xYOUR_WALLET --pool 0xYOUR_POOL_ID --user-id 123456789 \
  --tx-hash 0xYOUR_TRANSACTION_HASH --after-change-id YOUR_SAVED_MARKER \
  < scripts/atlantic_check.py
```

This checks for the matching indexed staking event and a subsequent position or withdrawal change with all
associated alert pages recorded as sent to that user. It matches withdrawal request IDs, including zero.
Use a dedicated wallet and avoid overlapping transactions: a later matching change is **correlated** with
the transaction, not proof of causation. The checker does not independently verify the receipt or compare
the actual Telegram message. Check the transaction on the explorer and the message in Telegram.

To additionally check six consecutive new boundaries, add `--first-epoch NUMBER` to either command. For
each epoch it requires an event boundary after the baseline and watch creation, an emitted digest and all
expected pages marked sent for the selected user. Run it promptly before outbox retention removes evidence.
It cannot establish that settings were enabled throughout the run or detect a duplicate delivery of one
outbox row; visually check Telegram. `sent` means Telegram accepted the API call, not that you saw it.

**Transactions are not automated by this checker.** Create them separately with a testnet wallet; never put
a private key into the checker, Compose configuration, bot chat or repository.

### Opt-in automated transaction scenario

The separate runner automates **two 1-PROS delegations**, waits for each to become effective, then requests
a **0.5-PROS partial withdrawal**. It checks confirmed chain events and the selected user's indexed
notifications before moving on, and waits for the withdrawal's actual unlock epoch and claimability alert.
It never claims the withdrawal. Total maximum gas liability across its three transactions is **0.1 PROS**;
fund the dedicated wallet with at least **2.1 testnet PROS**. The withdrawal and remaining delegated stake
will still require manual handling. Withdrawal requests cannot be cancelled.

The bot remains read-only. The runner is a separate host process that decrypts the dedicated keystore in
memory and signs; do not use a wallet with real assets or share its password or recovery phrase. Install the
runner's optional dependencies in the virtual environment if step 3 has not already installed them:

```sh
python -m pip install -e '.[testnet]'
```

1. **Create or select a dedicated wallet.** To create a new encrypted keystore outside this repository:

   ```sh
   KEYSTORE="$HOME/.config/pharos-atlantic-test/wallet.json"
   python scripts/atlantic_runner.py create-wallet --keystore "$KEYSTORE"
   ```

   Enter and confirm a strong password when prompted in an interactive terminal; it is not echoed. Save
   the printed public address as `WALLET` below, keep the keystore and password safe, and fund that address.
   The command creates a private directory and owner-only file and refuses to overwrite an existing file.
   Alternatively, use an existing **dedicated** EOA's encrypted Ethereum keystore outside the repository,
   owned by you and readable only by you (`chmod 600`); set `KEYSTORE` to its absolute path. Never paste a
   private key into a shell command, bot chat, Compose configuration, repository or this assistant.

2. **Prepare the bot and pool.** Complete steps 4–5 and the wallet setup above. Choose an eligible, open
   pool with enough capacity and no approver. Add this wallet and pool, enable position changes at `0 bps`
   and epoch digests, and wait for an available zero-position snapshot. Run the read-only account checker
   above and resolve any failures. Use no other wallet software or automation with this account during the
   run. The runner stops if the pool already has stake, pending stake or an outstanding withdrawal for it.

   The public RPC limit is shared by all clients. During this scenario, set `RPC_RATE_PER_S=0.3` and
   `RPC_MAX_CONCURRENCY=1` in `.env.atlantic`, then run `dc up -d` and wait for healthy services again.
   Both bot and worker use the setting independently; the temporary checker and runner also make requests.
   Reduce other traffic if the provider rate-limits you. The runner itself uses the public Atlantic RPC;
   changing the bot's `RPC_URLS` does not change the runner's endpoint.

3. **Preview the exact plan.** Replace the sample values with your public address, full 32-byte pool ID
   (including `0x`) and numeric Telegram user ID from step 5:

   ```sh
   WALLET=0xYOUR_WALLET
   POOL=0xYOUR_64_HEX_CHARACTER_POOL_ID
   TG_USER_ID=123456789
   python scripts/atlantic_runner.py plan --wallet "$WALLET" --pool "$POOL" --user-id "$TG_USER_ID"
   ```

   This prints the network, wallet, pool, user, fixed amounts and an `approval_sha256` fingerprint; it
   neither asks for a password nor contacts the network. Review every field. If anything is wrong, stop.

4. **Approve and run.** Copy the fingerprint printed for this exact plan and enter the keystore password
   only at the runner's interactive prompt:

   ```sh
   APPROVAL=YOUR_PLAN_FINGERPRINT
   python scripts/atlantic_runner.py run \
     --wallet "$WALLET" --pool "$POOL" --user-id "$TG_USER_ID" \
     --keystore "$KEYSTORE" --approve "$APPROVAL" --wait-seconds 3600
   ```

   The runner verifies the Atlantic chain, pinned implementation and ABI, wallet, pool, balance, and bot
   preconditions; simulates each action before signing; and keeps a private, locked transaction journal at
   `~/.local/state/pharos-atlantic-runner/<wallet>/`. It waits for successful canonical receipts, 30-block
   depth behind both head and finalized, matching events, effective stake and bot delivery evidence.
   `--wait-seconds` limits the polling period per invocation (default 3600, maximum 86400), not the duration
   of individual network calls or preflight. It may take many epochs before the withdrawal unlocks.

5. **Resume and verify.** Exit `0` means the chain and bot checks completed; exit `3` means still pending:
   rerun the **same command**, with the same keystore, plan, approval and journal. Exit `2` means invalid
   input or an error: read the diagnostic, investigate, and resume the same journal only when safe. The
   runner retries an ambiguous submission using only the already-journaled signed bytes; it does not
   replace a transaction or increase its fee. If a transaction fails, the nonce changes unexpectedly, the
   journal is missing or corrupt, or a confirmed block changes, **stop and reconcile manually** using the
   explorer and wallet state. Do not delete, recreate, edit or restore an old journal to force a retry;
   preserve it as evidence. If it is lost, do not reuse that wallet for this run.

   Inspect the messages in Telegram and compare their amounts, pool and timing with the explorer. Database
   correlation and Telegram API acceptance are not proof that the human saw exactly one correct message.
   The offline tests simulate RPC and Telegram; **no live signed transaction has been validated by these
   tests**. Restore any desired RPC settings after the exercise.

| Scenario | Action | Pass condition |
|---|---|---|
| Basic views | Send `/start`, `/validators`, `/validator <number>`, `/epoch` and `/status`. | Replies identify Atlantic and show useful data with block/freshness labels; no unexpected errors. |
| Watches and settings | `/watch <number>`, `/watch`, then `/alerts`; toggle an alert and set a threshold by replying to its prompt, e.g. `100 bps`. | Watch is listed; setting is displayed after reopening `/alerts`. Re-enable any alerts needed below. |
| Wallet (optional) | `/wallet add <public-address> test`, `/wallet`, `/positions`; if needed use `/addpool`. | The address is listed; results include block/source information and warn that discovery may miss pools. |
| Invalid input | Send `/wallet add not-an-address` and `/validator` without an argument. | A useful validation/usage message appears; no crash or fake zero balance. |
| Authorization | From a non-admin private account send `/admin status`. | Access is denied and admin health details are not disclosed. |
| Six boundaries | Keep at least one watch in place, keep epoch digest enabled, and keep the bot running for six consecutive **new** boundaries. | Each boundary produces the expected digest in Telegram; compare with the database check below. Investigate missing, duplicate, delayed, or partial messages. |

The project previously observed roughly 30-minute Atlantic epochs; verify `/epoch` for current timing and
allow at least six actual boundaries plus processing time. Boundary reads can wait up to
`DIGEST_MAX_WAIT_S` (default 15 minutes). A boundary older than `MAX_ALERT_AGE_S` (default two hours)
may produce a delayed-changes notice instead of a digest. Watch eligibility is determined when a boundary
is recorded, so begin with the first boundary **after** the watch and alert setup. The first baseline
lookback is not a new digest.

### Database cross-check

After six boundaries, replace the two example numbers below with the test user's numeric ID from step 5
and the **first new epoch number after setup**. The query checks six consecutive numbers, not merely the
six latest rows. It is read-only; it includes additional pages of a multi-part digest.

```sh
dc exec -T postgres psql -X -v ON_ERROR_STOP=1 -U pharos -d pharos \
  -v user_id=123456789 -v first_epoch=1000 <<'SQL'
WITH expected AS (
  SELECT generate_series(:'first_epoch'::bigint, :'first_epoch'::bigint + 5) AS epoch_number
)
SELECT x.epoch_number, e.boundary_block, e.boundary_timestamp,
       e.source, d.status AS digest_status, d.detail,
       count(o.id) AS pages,
       count(o.id) FILTER (WHERE o.dedup_key = 'ec:' || :'user_id' || ':' || x.epoch_number) AS primary_pages,
       coalesce(max((o.payload->>'pages')::integer), 1) AS expected_pages,
       count(o.id) FILTER (WHERE o.status = 'sent') AS sent_pages,
       string_agg(o.dedup_key || '=' || o.status, ', ' ORDER BY o.id) AS outbox
FROM expected x
LEFT JOIN epoch e ON e.epoch_number = x.epoch_number
LEFT JOIN epoch_digest d ON d.epoch_number = x.epoch_number
LEFT JOIN notification_outbox o ON o.user_id = :'user_id'::bigint
  AND (o.dedup_key = 'ec:' || :'user_id' || ':' || x.epoch_number
       OR o.dedup_key LIKE 'ec:' || :'user_id' || ':' || x.epoch_number || ':p%')
GROUP BY x.epoch_number, e.boundary_block, e.boundary_timestamp, e.source, d.status, d.detail
ORDER BY x.epoch_number;
SQL
```

For each of the six rows expect an event boundary, `digest_status = emitted`, `primary_pages = 1`, and
`sent_pages = pages = expected_pages`. Inspect all displayed page keys for a contiguous sequence and
compare the actual messages in Telegram, including page count and content. A missing epoch or zero pages
is a failure to investigate, not a pass.
`sent` records Telegram API acceptance, not proof that the recipient saw exactly one message. The query
does not check independent chain history, catch a duplicate Telegram delivery of the same outbox row,
or assert digest values against direct pinned-block contract reads. These checks are still manual.
Outbox retention defaults to 30 days, so run the query promptly.

## 8. Troubleshooting and stopping

- **No Telegram reply:** confirm the separate token and private chat, inspect `dc logs --tail=200 bot`,
  and check no other process uses that token. Do not print or share the token.
- **Gate closed / verification pending:** inspect `/admin status` and worker logs. Check the current
  implementation and conformance report; review before an admin uses `/approve_impl <address>`.
  A rejected implementation remains rejected even if present in the environment allowlist.
- **RPC unavailable or slow:** verify Atlantic's published RPC and limit, check network access and logs,
  and allow time for rate limiting, retries and the initial sweep. Unavailable is not zero.
- **No digest:** confirm a watch and enabled digest existed before the boundary, the worker and bot are
  healthy, the gate is open, and the user has not blocked the bot. Inspect `/admin status` and the SQL
  output above for pending, retry, dead, suppressed or skipped entries.
- **Tests skipped:** install/configure PostgreSQL as in step 3; `--run-live` is required for live tests.

Stop the deployment without deleting data using `dc stop`; restart it with `dc up -d`. `dc down` removes
the containers but preserves named volumes by default. Do not use `down -v` unless you deliberately
intend to delete this test deployment's database and backups. For backup and restore, use the same
`dc` shortcut with the commands in the [backup runbook](./runbook-backup.md).
