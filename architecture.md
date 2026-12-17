# Architecture

Status: **Approved** on 2026-11-30, except items listed under [Open decisions](#open-decisions). Product scope and decisions are in [project.md](./project.md); the delivery plan is in [tasks.md](./tasks.md).

Evidence labels used below: **verified** means checked against live mainnet or the repository on 2026-11-30; **docs** means the [Pharos native staking developer guide](https://docs.pharos.xyz/native-staking/developer-guide.md); **assumption** means a starting value to be confirmed.

# Architecture decisions

| ID | Decision |
|---|---|
| AD-01 | Two application processes plus PostgreSQL: a **worker** (chain ingestion, reconciliation, rule evaluation, outbox writes) and a **bot** (Telegram I/O, commands, outbox delivery, rate-limited on-demand reads). |
| AD-02 | **Events are triggers; reads are values.** Events mark entities dirty. Balances are never computed by adding event amounts; values always come from reads at a pinned block. |
| AD-03 | Pinned-block reads through **Multicall3 `aggregate3`** with `allowFailure=true`, falling back to JSON-RPC batches pinned to the same block number. |
| AD-04 | A thin JSON-RPC client (httpx) with `eth-abi`/`eth-utils` is recommended. web3.py v7 remains acceptable if it supports the error classification and block pinning below; the implementer decides. |
| AD-05 | **Fail-closed ABI conformance and upgrade gate**, with an allowlist of approved implementation addresses. |
| AD-06 | Baseline at a pinned block with no backfill. A bounded lookback of at most about one epoch finds only the last `EpochChange`. |
| AD-07 | Poll proxy logs **without a topic filter**, in windows of at most 1,000 blocks, behind a finality-based lag. Unknown topics are stored, counted and reported. |
| AD-08 | Wallet discovery is a union of six sources with per-source outcomes, including a probe of every known pool. It is never reported as complete. |
| AD-09 | Alerts come from **diffs between snapshots**, recorded in the same transaction as the snapshot, and delivered through a deduplicated PostgreSQL outbox. |
| AD-10 | Telegram uses **HTML parse mode** with escaping at a single rendering boundary, long polling, and private chats only. |
| AD-11 | Integer-only amounts: `NUMERIC(78,0)` with `CHECK (value >= 0)`, `bytea` for pool IDs and addresses, and `timestamptz` for all times. |
| AD-12 | Fresh schema with a new Alembic baseline. The old schema, old partial ABI and old data are not migrated. |

# Chain facts the design relies on

- Chain ID `1672`; staking proxy `0x4100000000000000000000000000000000000000`; ChainConfig contract returned by `cfg()` at `0x3100…0000`; Multicall3 at `0xcA11bde05977b3631167028862bE2a173976CA11` (verified).
- The proxy was upgraded at block **24,449,559** from `0x9C6791f6dc5BA11a3919D72b496eD059E4f81cF4` to `0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A` (verified). All 125 function selectors in the team ABI and 34 of its 37 event topics appear in both implementations' bytecode. `OwnerNominated`, `OwnershipTransferred` and `StakeCancelled` were not found in either and may never be emitted. A revert message about V5 withdrawal request slots changed, so V5 request IDs may be reused.
- Epochs last 14,400 s (`chain.epoch_duration` = `14400000` ms in ChainConfig), roughly 14,300 blocks at about 1 s per block. `EpochChange.timestamp` is in **seconds**. About 48 `ValidatorReward` events are emitted per epoch boundary (verified).
- `getAllValidators` returned 49 pools; about 108 addresses appear across `getPoolDelegators` (verified). `getAllValidators` does not include every historical pool (docs).
- `getUserValidators` omits pending-only and withdrawal-only positions (verified and docs) and may run out of gas (docs). In a check of all listed participants, every V5 withdrawal was absent from `getUserValidators` and present in `getPoolDelegators` (verified).
- The public RPC rejects `eth_getLogs` ranges over 1,000 blocks and returns HTTP 429 with code `-32011` on bursts, without `Retry-After` (verified). The `finalized` block tag is accepted and tracks head closely (verified); Pharos finality guarantees are not documented.

# Components and process model

```
            ┌───────────────────── single VM (Docker Compose) ─────────────────────┐
 Telegram ◄─┤ bot process                       worker process                      │
  Bot API   │  • long polling (private chats)    • log ingestion (cursor)           ├─► Pharos RPC
            │  • commands and callbacks          • reconciler (dirty + periodic)    │   (ordered URLs)
            │  • on-demand reads (rate-limited)  • conformance and upgrade gate     │
            │  • outbox sender (rate-limited)    • epoch tracker                    │
            │  • admin commands                  • rule evaluator → outbox          │
            │           │                        • participant index, rediscovery   │
            │           └──────────► PostgreSQL 16 ◄──────────┘                     │
            └──────────────────────────────────────────────────────────────────────┘
```

| Component | Writes | Reads | Never |
|---|---|---|---|
| Chain-access library (shared) | — | RPC | Turns an error into a zero or empty value |
| Worker | Chain tables, snapshots, state changes, gate state, outbox inserts, heartbeats | User subscriptions and watches | Calls the Telegram API |
| Bot | User tables, manual pools, outbox delivery state, on-demand `wallet_pool_link` rows | Everything | Changes chain snapshots or evaluates alert rules |

Each table has one writing process, except `wallet_pool_link`, where each writer owns rows tagged with its own source. Neither process runs as more than one instance.

Two processes isolate failures: a Telegram outage does not stop indexing, and an RPC problem or closed gate does not freeze the UI. Both share the RPC budget from one IP, so each has a configured share.

Suggested package layout: `pharos_chain` (RPC client, ABI, decoders, result types), `pharos_store` (schema, migrations, repositories), `pharos_worker`, `pharos_bot`.

# Trust boundaries

1. **Telegram input** is untrusted. Addresses must be 40 hex characters and pool IDs 64 hex characters. Callback data uses short internal IDs because of the 64-byte limit.
2. **Contract-decoded strings** (validator `description`, `endpoint`, ChainConfig values) are untrusted. They are HTML-escaped, truncated, and never rendered as links.
3. **The RPC provider** is trusted for data, not for availability or consistency. Startup fails if the chain ID is not 1672; all related reads are pinned to one block; provider error codes are classified.
4. **Admin commands** are limited to `ADMIN_USER_IDS` and audited.
5. **Secrets** (bot token, database password, keyed RPC URLs) come only from the environment. Logs redact RPC URLs and hash Telegram user IDs.

Linking Telegram users to wallet addresses is a privacy concern and requires a security and privacy review before public rollout.

# Data model

All amounts are `NUMERIC(78,0) CHECK (value >= 0)`, pool IDs `bytea` (32 bytes), addresses `bytea` (20 bytes), and times `timestamptz`. Snapshot rows carry `as_of_block` and an `availability` map from field name to `ok`, `reverted` or `unavailable`, with the last known value and its block.

## Chain domain (worker)

| Table | Key | Purpose and invariants |
|---|---|---|
| `baseline` | id | Records Decision 4: block, block timestamp, implementation, ABI SHA-256, lookback range, and the statement that no history before this block is indexed. Written once. |
| `contract_implementation` | address | First-seen block, upgrade transaction, ABI SHA-256, `gate_status` (`unknown`, `probing`, `structurally_ok`, `approved`, `rejected`), conformance report, approver and time, and the last applied admin decision (`decision`, `decided_by`, `decided_at`, `decision_id`). An admin rejection is sticky: neither a probe nor the configuration seed lifts it. |
| `sync_cursor` | name | `last_block` and its hash. Advanced only in the same transaction as that window's data. |
| `chain_event` | (block_number, log_index) | Transaction and block hash, topic0, event name or `unknown`, indexed pool, address and epoch, decoded arguments (uint256 as decimal strings), implementation. Inserted with `ON CONFLICT DO NOTHING`; retained for a configurable period. |
| `epoch` | epoch_number | Boundary block and timestamp, total stake, active count, source (`event` or `baseline_read`). |
| `epoch_active_validator` | (epoch, pool_id) | From `EpochChange.activeValidators`. |
| `validator_reward` | (epoch, pool_id) | `ValidatorReward` base, fee and total. Pool level only. |
| `pool` | pool_id | Known-pool registry with sources (`all_validators`, `event`, `manual`, `withdrawal`) and an existence flag. |
| `pool_snapshot` | pool_id | Current pool state. Written only if the new `as_of_block` is not older than the stored one. |
| `pool_participant` | (pool_id, address) | Participant index from pool-list sweeps and events. |
| `wallet_pool_link` | (address, pool_id, source) | Discovery results tagged by source. |
| `position_snapshot` | (address, pool_id) | Stake, principal, pending amount and activation epoch, effective stake, unclaimed reward, `as_of_block`, availability. |
| `withdrawal_request` | surrogate id | `kind` (`v5` or `legacy`), pool, wallet, request ID or legacy index, amount, principal, reward, unlock epoch, status (`active`, `claimed`, `disappeared`), queued log, first and last seen block. A partial unique index on (pool, wallet, kind, request_id) where status is `active` allows request IDs to be reused. |
| `state_change` | id, unique `change_key` | Scope (pool, position, global), kind, old and new values, block range, block time of `to_block` (for Decision 4), `evaluated` flag. |
| `component_heartbeat` | component | Last success, last error, details. |

## User domain (bot)

| Table | Contents |
|---|---|
| `tg_user` | Telegram user ID (equal to the chat ID in private chats), creation time, `blocked_at`, settings (timezone, digest preferences). |
| `watch_validator` | (user, pool), with a per-user cap. |
| `watch_wallet` | (user, address, label), with a per-user cap. |
| `wallet_pool_manual` | (user, address, pool): manual pool entries. |
| `alert_subscription` | (user, scope type, scope ID, alert type) → enabled flag and thresholds (`abs_wei`, `bps`). |
| `admin_audit` | Admin actions. |
| `implementation_decision` | Admin `/approve_impl` and `/reject_impl` decisions (address, decision, hashed admin). The worker applies the newest row per address to `contract_implementation`. |

## Outbox

`notification_outbox`: ID, unique `dedup_key`, user, alert type, payload, rendered HTML, plain-text fallback, creation time, `not_before`, status (`pending`, `sending`, `sent`, `retry`, `dead`, `suppressed`, `uncertain`), attempts, `lease_until`, last error, Telegram message ID, sent time.

# Chain access

## ABI

- The repository keeps one ABI: the Pharos-team file, pinned by SHA-256 `ebda028504f88e623fee4a974edc1fb92a57a3e6c68bfc6d7bc7dcdee9f10360`. The old partial ABI is deleted.
- A capability manifest lists every function and event the system uses, each with a typed decoder.
- ChainConfig `getConfig(string)` is a separate one-function ABI fragment; it is not in the team ABI but works on-chain.
- Decoding is strict: wrong lengths or types produce `Unavailable(decode_error)`, never defaults.

## Read results

Every read returns one of:

- `Ok(value, block)`
- `Reverted(reason, block)`
- `Unavailable(kind)`, where kind is `rate_limited`, `timeout`, `transport`, `header_not_found`, `decode_error` or `gate_closed`.

Rendering and alert rules treat `Reverted` and `Unavailable` as unknown. A wallet may be reported as empty only when every discovery source returned `Ok`. Validator getters may revert while the contract is paused (docs); this is shown as "unavailable while staking is paused" and produces no status alert.

## Block pinning and batching

- Pinned block `B = min(finalized, head) − lag`, with `lag` defaulting to 30 blocks (assumption).
- Multicall3 `aggregate3` chunks default to 50 subcalls, each with `allowFailure=true`. Every chunk also reads `getImplAddress()` at the same block, so a read that crosses an upgrade is detected.
- Fallback: JSON-RPC batch with every call at the same block number.
- On unknown-block errors, retry once at `B − lag`, then return `Unavailable`.

## Rate limiting and providers

- Each process has an async token bucket and a concurrency cap. Starting shares: worker 4 requests per second, bot 2, with a Multicall3 call counted as one (assumption, to be replaced by spike S1).
- HTTP 429 and `-32011` trigger exponential backoff with jitter.
- Each URL in `RPC_URLS` has its own circuit breaker, which opens after `BREAKER_FAILURE_THRESHOLD` failed requests and lets one probe through after `BREAKER_RESET_S`. When every breaker is open the bot shows "chain data unavailable".
- `RPC_URLS` is an ordered list for failover (Decision 9). A request goes to the first URL whose breaker allows it; a rate limit, timeout or transport error moves it to the next URL at once, and backoff applies only after every allowed URL failed. A revert or other JSON-RPC error is an answer, not a transport failure, and never fails over. With every URL down the result is `Unavailable`, never zero or empty. URLs are identified by position in logs, status and metrics because they may contain API keys.

## Conformance and upgrade gate

At startup and whenever the implementation changes:

1. `eth_chainId` must be 1672.
2. The ABI file SHA-256 must match the configured value.
3. `getImplAddress()` is read at B.
4. If the implementation is approved, continue. Otherwise set `gate_status=probing` and run the probe.
5. The probe checks that every used function selector and event topic appears in the implementation bytecode (except events marked non-critical because they are absent from bytecode), smoke-decodes every used read against known pools with shape checks, and records the result as `structurally_ok` or `rejected`.
6. Only `approved` opens the gate. With `UPGRADE_POLICY=manual` (default, Decision 1), approval is an admin action: `/approve_impl <address>` or `/reject_impl <address>` in a private chat. The bot records the decision in `implementation_decision`; the worker applies the newest decision per address to the allowlist on its next poll, reopens the gate and replays from the upgrade block, or keeps the gate closed on rejection. The bot treats a command as a repeat only when it matches the newest recorded decision, applied or not. Adding the address to `APPROVED_IMPLEMENTATIONS` and restarting the worker still works, except for an implementation an admin rejected. With `auto_structural`, `structurally_ok` is promoted automatically and admins are notified when the gate reopens.

At runtime, an `Upgraded` log or a changed `getImplAddress()` in any Multicall3 chunk triggers the gate. The worker commits everything strictly before the upgrade log, sets the cursor to `upgrade_block − 1`, and closes the gate. While closed, ingestion and rule evaluation stop, the bot labels data "as of block N; contract upgraded, verification pending", and admins are alerted. After approval, ingestion replays from the upgrade block. Alerts held by the pause whose change is older than `MAX_ALERT_AGE_S` are replaced by one "delayed changes" notice per user (Decision 4). If the worker stops before the probe finishes, it re-runs the probe after restart.

While the gate is closed on a rejected implementation (by an admin or by the probe), the worker reads `getImplAddress()` at the pinned block at most once a minute. When the proxy has moved to another implementation, it finds the upgrade block by the same bisection as for a change seen in reads, and in one transaction moves the cursor forward to `upgrade_block − 1`, records the new implementation with its first-seen block, points the gate (still closed) at it, marks the global state, every pool and every tracked wallet for re-reading, and queues the usual "gate closed" operator alert (deduplicated by implementation and upgrade block). It then probes the new implementation; under `manual` an admin approves it and ingestion replays from its upgrade block, under `auto_structural` a structurally sound implementation reopens the gate at once. Events emitted while the rejected implementation was live are never ingested, including by the epoch re-scan, so epoch boundaries in that period are not stored; state is re-read instead. A failed read changes nothing and is retried at the next check.

The probe proves entry points exist, not that their behaviour is unchanged. Behaviour can only be confirmed by Pharos.

The approved implementation seed is `0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A` (Decision 9 in [project.md](./project.md)).

# Ingestion

## Baseline

On first start with an empty database:

1. Pass the gate at block B₀.
2. In one pinned Multicall3 sweep, read every pool (`getValidator`, status getters, commission and pending commission, delegation setting, `delegatorCounts`, `getPoolDelegators`) and global state (`currentEpoch`, `getBlockchainInfo`, `paused`, `totalStake`, `chain.epoch_duration` from ChainConfig).
3. Write `baseline`, `pool_snapshot`, `pool_participant`, and `sync_cursor = B₀`.
4. Scan backwards from B₀ in 1,000-block windows until the first `EpochChange`, capped at `LOOKBACK_MAX_WINDOWS` (about 18). Only the last boundary is stored. If the cap is reached, the last boundary is shown as unknown until the next epoch.

## Polling

Every `POLL_INTERVAL_S` (default 15 s):

- If the pinned block is past the cursor, fetch `[cursor + 1, min(cursor + 1000, B)]` with `eth_getLogs` filtered only by the proxy address.
- In one transaction: insert events idempotently, apply event facts (`epoch`, `validator_reward`, `withdrawal_request`), mark entities dirty, and advance the cursor.
- During catch-up, windows run back to back within the token bucket.

## Event handling

| Event | Effect |
|---|---|
| `EpochChange` | Stores the epoch. Marks all pools and tracked positions dirty at the boundary block and starts the epoch-close pipeline. |
| `ValidatorReward` | Stores the pool reward fact. |
| `StakeDelegated`, `StakeUndelegated`, `RewardClaimed`, `RewardsCompounded`, `RewardsCompoundedByOperator`, `DelegatorWithdrawClaimed`, `WithdrawalQueuedV5`, `WithdrawalClaimedV5` | Marks the position and pool dirty and updates the participant index. V5 events also update `withdrawal_request`; where a V5 event and a compatibility event describe the same withdrawal, the V5 record is the single request (docs). |
| `StakeClaimed` (no pool) | Marks every position of that user dirty. |
| `DomainUpdate`, `ValidatorRegistered`, `ValidatorUpdated`, `ValidatorExitRequested`, `CommissionRateChangeRequested`, `CommissionRateChanged`, `DelegationEnabledChanged`, `OwnerNominated`, `OwnershipTransferred` | Marks the pool dirty; new pool IDs enter the registry. |
| `Paused`, `Unpaused` | Marks global state dirty; validator status alerts are suppressed while paused. |
| `Upgraded` | Triggers the gate. |
| `ErrorOccurred`, unknown topic | Stored, counted, and reported to admins. |

## Reconciliation

- After each window, dirty entities are read at the cursor block so snapshots agree with processed events.
- Safety net: all pools and all tracked positions every 300 s, and at each epoch boundary also `getPoolDelegators` for every pool and rediscovery of tracked wallets.
- **Position reads** per (pool, wallet), at one block: `getDelegator`, `getPendingStakeInfo`, `getDelegatorReward`, `getActiveWithdrawalRequestIdsV5`, then `getWithdrawalRequestV5` for each ID; and once per wallet, `getUserPendingUndelegations`, keeping unprocessed entries.
  - Effective stake = `stake + (canActivateNow ? pendingAmount : 0)`. Pending stake is shown separately only while not yet effective.
  - A V5 request is claimable when `exists` and `currentEpoch >= unlockEpoch`, both at the same block. Request ID 0 is valid.
  - Legacy requests must be claimed before new V5 withdrawals in the same pool (docs); the bot tells the user.
  - `getDelegatorPendingWithdraw` covers only the earliest V5 request and is never used as a total.
- **Validator status** is derived in order: pending exit, active, pending add, bootstrapping, otherwise inactive if the pool exists (docs). A pool that returns an empty struct is "not found". The raw `status` field is stored but not used for alerts.
- **Owners:** the validator owner is treated as a delegator position in its pool. Its `getDelegatorReward` is the owner's unclaimed commission plus self-stake rewards (docs and verified).
- **Change detection:** each snapshot write compares new and stored values. Differences become `state_change` rows with `change_key = {scope}:{id}:{field}:{as_of_block}` in the same transaction. A replay finds no difference and emits nothing.
- **Epoch consistency check:** if `currentEpoch` at the cursor is ahead of the newest stored epoch, windows since the last boundary are re-scanned to catch missed logs.

## Reorgs

Processing stays behind `finalized − lag`, and event block hashes are stored. A hash mismatch on replay is an integrity incident: the worker halts and alerts admins. There is no automatic rollback; this can change if Pharos documents non-final reorgs.

## Idempotency

| Item | Key |
|---|---|
| Event | (block_number, log_index) |
| State change | `change_key` |
| Withdrawal | Partial unique (pool, wallet, kind, request_id) among active requests |
| Outbox | `dedup_key` |
| Cursor | Advanced only in the same transaction as its data |

A crash redoes at most the last unit of work, which is safe.

# Wallet position discovery

| # | Source | Limitation |
|---|---|---|
| S1 | `getUserValidators(W)` | Misses pending-only and withdrawal-only positions; may run out of gas |
| S2 | `getUserActiveWithdrawalPoolsV5(W, cursor, 100)`, paged | V5 withdrawals only |
| S3 | `getUserPendingUndelegations(W)`, unprocessed entries | Legacy requests only |
| S4 | Database: `pool_participant` and worker `wallet_pool_link` rows | Only as fresh as the last sweep; nothing before baseline |
| S5 | Probe every pool in the `pool` registry with `getDelegator`, `getPendingStakeInfo`, `getActiveWithdrawalRequestIdsV5` and `getDelegatorReward` via Multicall3 | Misses historical pools not in the registry |
| S6 | The user's manual pools | — |

Each source records `Ok`, `Reverted` or `Unavailable`. Steps:

1. Candidate pools are the union of S1–S6.
2. Read every candidate's positions at one pinned block.
3. Classify each pool as active, pending-only, withdrawal-only, rewards-only or empty.
4. Show a coverage line listing which sources were checked, never the word "complete", and always offer "Missing a pool? Add it manually."
5. Prompt for a manual pool when nothing is found, only pending or withdrawal positions are found, or any source is not `Ok`. If no source returned `Ok`, say positions could not be read; never "no positions".

The bot runs discovery when a wallet is added, at most once per user per 30 s (assumption). The worker reruns it for tracked wallets at each epoch boundary and when an event touches the wallet.

# Alerts and notifications

## Alert types

| Type | Scope | Trigger |
|---|---|---|
| `validator_status` | Pool | Derived status changed. Suppressed while paused or when the value is unavailable. |
| `validator_stake` | Pool | `totalStake` change of at least `max(abs_wei, bps × old)` |
| `position_change` | Wallet and pool | Change in effective or pending stake, a new withdrawal, or a withdrawal becoming claimable, above threshold |
| `epoch_close` | User | Epoch committed and the user's watched entities reconciled at the boundary block. One digest per user per epoch. |

Default thresholds are an [open decision](#open-decisions).

## Evaluation (worker)

- Every `EVAL_INTERVAL_S` (default 60 s), read unevaluated `state_change` rows in order, join enabled subscriptions, apply thresholds, and render HTML and plain text.
- Insert outbox rows with `ON CONFLICT (dedup_key) DO NOTHING` and mark changes evaluated in one transaction.
- Stake and position changes for a user are grouped per pass into one message.
- Changes are described as "change detected". A cause is named only when a matching event exists, and a stake change is never called a reward.
- Evaluation stops while the gate is not `approved`.

Dedup keys: `ec:{user}:{epoch}` for epoch close, `vs:{user}:{pool}:{as_of_block}` for validator status, `sd:{user}:{max_change_id}` for grouped stake and position changes.

The epoch-close digest contains the epoch number, boundary time, estimated next boundary, and for each watched validator its status, stake and commission (and pending commission). For each watched wallet it contains effective stake, unclaimed rewards and claimable withdrawals.

## Delivery (bot)

1. Claim rows with `status IN ('pending','retry') AND not_before <= now()` using `FOR UPDATE SKIP LOCKED`, set `sending` and a lease.
2. Respect a global token bucket of 25 messages per second and 1 message per second per chat.
3. Handle Telegram responses:

| Response | Action |
|---|---|
| Success | `sent`, store message ID |
| 429 | Wait `retry_after`, then `retry` |
| 403 (bot blocked) | Set `tg_user.blocked_at`, mark `suppressed`, stop sending to that user |
| 400 parse error | Resend once as plain text, otherwise `dead` |
| 5xx or network error | Exponential backoff, `dead` after N attempts |

Replays, restarts and re-evaluation cannot create duplicate outbox rows. One window remains: Telegram accepts a message and the process crashes before recording it. Rows found in `sending` with an expired lease are resent by default (at-least-once).

# Telegram interface

- Handlers accept private chats only; in a group the bot replies that it works only in private chats and leaves.
- One rendering function escapes all HTML. Amounts are formatted from wei with integer arithmetic. Messages over 4,096 characters are paginated.
- Every data view shows "as of block N · time UTC (x min ago)". Unavailable fields say "unavailable"; estimates are marked "≈ estimated".

| Command | Behaviour |
|---|---|
| `/start`, `/help` | Onboarding and data notes, including that contract status is not node uptime |
| `/validators [query]` | Browse or search pools by description |
| `/validator <pool or name>` | Status, total stake, stake snapshot, commission and pending change, delegation setting, delegator counts (contract count and listed count), owner unclaimed rewards, pending exit or update, with a rate-limited Refresh button |
| `/delegators <pool>` | Paginated `getPoolDelegators` list with effective stake; notes it may include zero-stake or withdrawal-only entries |
| `/watch`, `/unwatch` | Validator watchlist via inline keyboards |
| `/wallet add <address> [label]`, `/wallet`, `/wallet remove` | Wallet management; adding runs discovery |
| `/positions [wallet]` | Per pool: effective stake, pending stake and activation epoch, unclaimed rewards, V5 requests (ID, amount, unlock epoch, claimable), legacy requests |
| `/addpool <wallet> <pool>` | Manual pool entry, also offered from discovery |
| `/epoch` | Current epoch, last boundary, and estimated next boundary (last boundary + epoch duration); "expected any moment" when overdue |
| `/alerts` | Alert toggles and thresholds |
| `/status` | Indexed block, lag, gate state, RPC health |
| `/stop` | Deletes all of the user's data |
| `/admin status` (also `/status` from an admin), `/approve_impl <address>`, `/reject_impl <address>` | Admins only (`ADMIN_USER_IDS`, private chat); audited. Status shows the pending implementation, its probe verdict and decisions not yet applied. Addresses must be `0x` plus 40 hex characters; mixed case must be a valid EIP-55 checksum. `pause_alerts` and `resume_alerts` are not implemented. |

Multi-step conversation state is in memory; after a restart the user repeats the step.

# Configuration

Typed environment variables loaded with pydantic-settings; the process exits on invalid configuration. Values that must come from the chain, such as ChainConfig keys, are never defaulted.

| Group | Settings |
|---|---|
| Telegram | `TELEGRAM_BOT_TOKEN` (secret), `ADMIN_USER_IDS`, `TG_GLOBAL_RATE=25`, `TG_PER_CHAT_RATE=1` |
| Database | `DATABASE_URL` (secret) |
| Chain | `RPC_URLS`, `CHAIN_ID=1672`, `STAKING_PROXY`, `MULTICALL3`, `ABI_PATH`, `ABI_SHA256` |
| Gate | `APPROVED_IMPLEMENTATIONS` (initial seed; the database is authoritative afterwards, and an admin rejection wins over it), `UPGRADE_POLICY=manual` |
| Ingestion | `POLL_INTERVAL_S=15`, `LOG_WINDOW_BLOCKS=1000` (must be ≤ 1000), `CONFIRMATION_LAG_BLOCKS=30`, `RECONCILE_POOLS_S=300`, `RECONCILE_POSITIONS_S=300`, `LOOKBACK_MAX_WINDOWS=18` |
| RPC budget | `RPC_RATE_PER_S`, `RPC_MAX_CONCURRENCY`, `MULTICALL_MAX_CALLS=50`, `BREAKER_FAILURE_THRESHOLD=5`, `BREAKER_RESET_S=30` (per URL) |
| Alerts | `MAX_ALERT_AGE_S=7200`, `EVAL_INTERVAL_S=60`, default thresholds, `MAX_WATCH_VALIDATORS=20`, `MAX_WATCH_WALLETS=10`, `DISCOVERY_COOLDOWN_S=30` |
| Operations | `LOG_LEVEL`, `LOG_FORMAT=json`, `CHAIN_EVENT_RETENTION_DAYS=30`, `STATE_CHANGE_RETENTION_DAYS=30`, `OUTBOX_RETENTION_DAYS=30`, `RETENTION_INTERVAL_S=3600`, optional `METRICS_PORT` (unset: off) and `METRICS_HOST=127.0.0.1`, `OPERATOR_ALERT_INTERVAL_S=3600`, `OPERATOR_LAG_ALERT_S=600`, `OPERATOR_RPC_ALERT_S=300`, `OPERATOR_OUTBOX_AGE_ALERT_S=600`, `OPERATOR_OUTBOX_DEAD_ALERT=10` |

# Observability

- Structured JSON logs with component, block range, transaction, implementation and gate state.
- `component_heartbeat` rows drive Docker health checks.
- Metrics, through admin `/status` and an optional Prometheus endpoint (`METRICS_PORT`, off by default; a dependency-free text exposition at `/metrics` in each process): head, finalized and indexed block and lag in blocks and seconds; gate open and halted; RPC requests, errors by kind, failovers and breaker state per URL position; outbox rows by status (queue depth) and delivery results; unknown topics.
- Operator alerts to admins through the outbox, as direct messages to every `ADMIN_USER_IDS` user who has started the bot (Decision 10): gate closed, gate reopened, implementation rejected and integrity halt, written in the same transaction as the event; lag over 10 minutes, RPC unavailable over 5 minutes, outbox backlog older than 10 minutes and permanent delivery failures above a threshold, rate-limited to one per kind and admin per `OPERATOR_ALERT_INTERVAL_S`. Operator alerts share the outbox, so they cannot arrive while Telegram delivery itself is failing; logs and metrics cover that case.
- Retention: every `RETENTION_INTERVAL_S` the worker deletes `chain_event`, evaluated `state_change` and terminal outbox rows (`sent`, `dead`, `suppressed`) older than their retention periods, in batches. It never deletes rows at or after the log cursor or the earliest unapproved upgrade block, unevaluated changes, or outbox rows that are pending, retrying or being sent. Backups: daily `pg_dump` with rotation, see [docs/runbook-backup.md](./docs/runbook-backup.md).

# Testing

| Layer | Scope |
|---|---|
| Unit | Decoders, status precedence, effective stake, claimability, discovery merge and classification, thresholds, wei formatting, HTML escaping and splitting, callback-data limits. Uses recorded mainnet fixtures: both implementations, the `Upgraded` window at 24,449,559, `EpochChange` for epochs 2118 and 2119, and a V5-only wallet with request ID 0. |
| Integration | Real PostgreSQL 16 (not SQLite). Ingestion through reconciliation, evaluation and outbox against a fake JSON-RPC server that can return 429/`-32011`, timeouts, reverts, unknown blocks, skewed heads and an implementation change. |
| Replay and crash | Running the same windows twice yields identical database and outbox state; crashes injected at every transaction boundary; replay after gate approval. |
| Telegram | A fake Bot API returning 429 with `retry_after`, 403 and parse errors; rate-limit compliance with 1,000 queued messages. |
| Live (opt-in) | Conformance probe, sampled pool, position and owner reads, discovery cross-check. Throttled; not run in CI by default. |
| Drills | Restart mid-window, 30-minute RPC outage, upgrade, Telegram outage, database restart. |

# Alternatives considered

| Decision | Chosen | Alternatives and reason |
|---|---|---|
| Process model | Worker and bot | One process is simpler but couples UI and ingestion failures; three or more processes add parts without benefit at this scale. |
| Change detection | Event triggers with pinned reads | Applying event amounts repeats the old replay defect and depends on complete events; polling only is feasible but slower to react. |
| Batching | Multicall3 | JSON-RPC batches triggered rate limits in testing; sequential calls are slow and not block-consistent. |
| Upgrade policy | Manual approval by default | The real upgrade passed structural checks but changed behaviour; automatic approval would shorten downtime at the cost of correctness. |
| Parse mode | HTML | MarkdownV2 escaping failed in the old code. |
| Queue | PostgreSQL outbox | Transactional with state changes; Redis adds no value on one VM. |
| Telegram transport | Long polling | No inbound ports; minutes of latency acceptable. |
| Live updates | HTTP polling | WebSocket reliability is unverified and not needed. |

# Risks

| Risk | Likelihood / impact | Mitigation |
|---|---|---|
| Team ABI behaviour differs from the current implementation | Medium / High | Fail-closed gate, smoke decodes, reconciliation, confirmation from Pharos |
| Public RPC limits too tight for production | Medium / Medium | Multicall3, token buckets, spike S1, fallback provider |
| A wallet absent from every discovery source | Low–Medium / Medium | Pool probe, manual entry, never claiming completeness |
| Historical exited pools missing from `getAllValidators` | Medium / Low–Medium | Registry grows from events, withdrawals and manual entries |
| Load-balanced RPC nodes return inconsistent logs | Unknown / Medium | Lag, epoch consistency re-scan, periodic reconciliation |
| Reorgs if finality is not immediate | Low / High | Process only behind `finalized`, integrity halt |
| Duplicate Telegram message after a crash | Very low / Low | Short leases, explicit resend policy |
| Privacy of Telegram–wallet links | — / Medium | Minimal data, `/stop` deletion, privacy review |
| Single VM or database loss | Low / Medium | Daily `pg_dump` with rotation and a scripted restore check ([runbook](./docs/runbook-backup.md)); chain data can be rebuilt from a new baseline, user data cannot |

# Open decisions

| # | Decision | Needed by |
|---|---|---|
| 1 | ~~Upgrade policy~~ Answered 2026-11-30, see below | M3 |
| 2 | ~~Alert defaults~~ Provisionally answered 2026-11-30, see below | M2 |
| 3 | ~~Pool-level `ValidatorReward` total in the digest~~ Provisionally answered 2026-11-30, see below | M2 |
| 4 | ~~Alerts delayed by a gate pause~~ Answered 2026-11-30, see below | M3 |
| 5 | ~~Crash-window policy~~ Provisionally answered 2026-11-30, see below | M2 |
| 6 | ~~Newly rediscovered pools~~ Provisionally answered 2026-11-30, see below | M2 |
| 7 | ~~Per-user caps and discovery cooldown~~ Answered 2026-11-30, see below | M3 |
| 8 | Node uptime: stays out of scope (recommended) or later milestone | Later |
| 9 | ~~RPC provider~~ Answered 2026-11-30 for now (public endpoint with failover), see below; revisit with the spike S1 result | M3 |
| 10 | ~~Admin user IDs and admin chat~~ Answered 2026-11-30, see below | M3 |

Answered on 2026-11-30: the baseline lookback is allowed (AD-06), implementation `0xcFc9…41e7A` is approved now, and the old database is discarded.

Provisionally answered on 2026-11-30 to start M2. These are the recommended defaults, chosen while the owner was unavailable; the owner may revise them:

- **2, alert defaults:** stake threshold is 100 bps (1%) with no absolute floor. Users can set either an absolute amount in PROS or a bps value per subscription. Every alert type is enabled by default for watched validators and wallets: `validator_status`, `validator_stake`, `position_change` (effective or pending stake above threshold, a new withdrawal, a withdrawal becoming claimable) and `epoch_close`. Digest contents are as listed under [Evaluation](#evaluation-worker).
- **3, `ValidatorReward` in the digest:** no. The digest shows only contract reads, in line with Decision 7.
- **5, crash window:** resend. Rows in `sending` with an expired lease are retried (at-least-once).
- **6, rediscovered pools:** added automatically and the user is notified through the outbox.

Answered by the owner on 2026-11-30 for M3. These answers are binding:

- **1, upgrade policy:** `manual` stays the default (`UPGRADE_POLICY=manual`); `auto_structural` remains a supported setting. Admins approve or reject with `/approve_impl` and `/reject_impl`; decisions are stored in the database, and approval through `APPROVED_IMPLEMENTATIONS` keeps working.
- **4, alerts delayed by a gate pause:** when the gate reopens, alerts whose underlying change (block time) is older than `MAX_ALERT_AGE_S` (default 7,200 s) are dropped, including an epoch-close digest for an older boundary. Each affected user instead gets one "delayed changes" notice through the outbox, which says changes were detected while monitoring was paused and points to the current views. It is deduplicated like other outbox rows (`dl:{user}:c{max_change_id}` from evaluation, `dl:{user}:e{epoch}` from a digest) and is not repeated while the user already has one from the last `MAX_ALERT_AGE_S`. Fresh alerts are delivered normally. The age rule applies to any delay, so a long worker or RPC outage is handled the same way.
- **7, per-user caps:** at most 20 watched validators (`MAX_WATCH_VALIDATORS`) and 10 tracked wallets (`MAX_WATCH_WALLETS`) per user, and one discovery per user per 30 s (`DISCOVERY_COOLDOWN_S`). An over-cap command gets a clear message and changes nothing; concurrent commands cannot exceed a cap.
- **9, RPC:** the public endpoint stays the default. `RPC_URLS` supports ordered failover with a circuit breaker per URL; a failing URL is skipped and retried after `BREAKER_RESET_S`. Classification is unchanged: a revert is not a transport failure and never fails over, and when every URL is down reads are `Unavailable`, never zero or empty. A paid provider can be added to `RPC_URLS` once spike S1 reports.
- **10, admins:** operator alerts are direct messages to each user in `ADMIN_USER_IDS`; there is no dedicated admin chat. Prometheus metrics are optional and off unless `METRICS_PORT` is set; they need no extra dependency.
