# Tasks

Delivery plan for the rewrite described in [project.md](./project.md) and [architecture.md](./architecture.md). The plan has three increments. No dates or effort estimates are set.

Complexity is medium: about five integrations (worker, bot, PostgreSQL, Pharos RPC, Telegram), an upgradeable contract with unverified source, a rate-limited public RPC, and once-only alert delivery. Scale is small (about 49 pools and 108 delegator addresses) and there is no data migration.

## Milestone 1: Working slice

Goal: a walking skeleton that exercises the riskiest assumptions end to end, from chain reads to Telegram views.

Entry: architecture approved (done 2026-11-30).

### Tasks

- Replace the old code and project layout: remove the old packages, partial ABI, schema and Alembic history; add `pharos_staking.json` as the only ABI, pinned by SHA-256.
- Set up the project: dependencies, typed configuration, structured logging, Docker Compose with `postgres`, `worker` and `bot`.
- Chain-access library:
  - JSON-RPC client with `Ok` / `Reverted` / `Unavailable` results and provider error classification (429, `-32011`, timeouts, unknown block).
  - Capability manifest and strict decoders for every used function and event.
  - ChainConfig `getConfig(string)` fragment.
  - Multicall3 `aggregate3` with `getImplAddress()` in every chunk, and a pinned JSON-RPC batch fallback.
  - Token bucket, concurrency cap, backoff with jitter, circuit breaker.
- Conformance and upgrade gate: chain ID check, ABI hash check, implementation allowlist seeded with `0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A`, bytecode selector and topic probe, smoke decodes, gate closed on `Upgraded` or an implementation change. Approval through configuration in this milestone.
- Schema v1 and Alembic baseline for chain, user and pipeline tables (`NUMERIC(78,0)`, `bytea`, `timestamptz`, monotonic snapshot guard, partial unique index for active withdrawals).
- Baseline: pinned sweep of pools and global state, `baseline` row recording Decision 4, bounded lookback for the last `EpochChange`.
- Log ingestion: windows of at most 1,000 blocks behind the finality lag, no topic filter, idempotent `chain_event` inserts, event facts, dirty marking and cursor update in one transaction.
- Reconciliation: dirty entities at the cursor block, periodic sweeps of pools and tracked positions, derived validator status, effective stake, V5 and legacy withdrawals with claimability, epoch consistency check, `state_change` recording.
- Wallet discovery with sources S1–S6, per-source outcomes, classification, coverage line and manual-pool prompts.
- Bot: private-chat filter, HTML rendering boundary, wei formatting, "as of block" labels, and commands `/start`, `/help`, `/validators`, `/validator`, `/epoch`, `/watch`, `/unwatch`, `/wallet`, `/positions`, `/addpool`, `/status`, `/stop`.
- Tests: unit tests with recorded mainnet fixtures, PostgreSQL integration tests with a fake JSON-RPC server, replay tests, opt-in live tests.

### Spikes

- **S1, RPC budget:** measure the sustainable rate of `eth_call`, Multicall3 with 50 subcalls, and `eth_getLogs` on the public RPC, with throttling. If the sustained budget is below twice the steady-state need (head and log polling, full reconciliation every 5 minutes, 10 discoveries per minute), a provider decision is required before public rollout in M3.
- **S2, discovery coverage:** for every address in the participant index plus events since baseline, compare sources S1–S5. If the pool probe (S5) finds any position the others missed, it stays mandatory for every discovery. Otherwise, after at least 6 epochs it may become an on-demand "deep scan".
- **S3, implementation confirmation:** ask the Pharos team what changed in the upgrade at block 24,449,559 and whether the ABI matches. If there is no answer by the end of M1, keep `UPGRADE_POLICY=manual` and state in `/help` that the contract source is unverified.

### Exit criteria

1. For at least 5 sampled pools and 3 wallets, including a wallet with only a V5 withdrawal (request ID 0) and a validator owner, every displayed field equals direct reads at the same pinned block.
2. Killing the worker mid-window and restarting it produces identical database state.
3. With the RPC blocked, every view shows "unavailable" and none shows zero or empty.
4. The recorded `Upgraded` fixture closes the gate; approval reopens it and replays from the upgrade block.
5. A live conformance test passes against the current implementation.

## Milestone 2: Monitoring

Goal: configurable alerts with reliable, deduplicated delivery.

Validate on Pharos Atlantic testnet first. Run the six-epoch delivery check there before repeating it on mainnet for milestone exit.

Entry: M1 exit criteria met; open decisions 2, 3, 5 and 6 in [architecture.md](./architecture.md#open-decisions) answered.

### Tasks

- `alert_subscription` model and `/alerts` UI for toggles and thresholds (inline keyboards and reply input).
- Rule evaluator: `state_change` to outbox in one transaction, thresholds, per-user grouping, "change detected" wording without reward claims, suspended while the gate is closed or staking is paused.
- Epoch-close digest per user per epoch, emitted after reconciliation at the boundary block.
- Outbox sender: `SKIP LOCKED` claiming, leases, global and per-chat rate limits, handling of 429, 403, 400 and 5xx responses, plain-text fallback.
- `/delegators` with pagination and effective stake.
- Worker rediscovery of tracked wallets at epoch boundaries and on events touching them, with the chosen notify or confirm behaviour.
- Admin `/status` with lag, gate, RPC and outbox health.
- Tests: fixture tests for every alert type and threshold mode, re-evaluation and replay idempotency, fake Telegram API load test.

### Exit criteria

1. Epoch-close digests are delivered for at least 6 consecutive live mainnet epochs (about one day) with no duplicates or misses, checked against stored epochs.
2. Status, stake and position alerts fire correctly in fixture tests for every type and threshold mode.
3. Re-running evaluation and replaying windows creates no new outbox rows.
4. A fake-Telegram test with 1,000 queued messages stays within rate limits.

## Milestone 3: Reliability and rollout

Goal: an operable service ready for beta and public use.

Entry: M2 exit criteria met; spike S1 result available (and a provider decision if its rule triggered); open decisions 1, 4, 7, 9 and 10 answered (done 2026-11-30, see [architecture.md](./architecture.md#open-decisions)).

Status (2026-11-30): the code tasks are done and covered by tests. The security and privacy review, deployment documentation, rollout, the drills and the remaining entry criteria (M2 live six-epoch run, spike S1) are pending.

### Tasks

- Admin approval workflow: `/approve_impl` and `/reject_impl`, decisions persisted in the database, replay from the upgrade block, and Decision 4 for delayed alerts. (done)
- Multiple RPC URLs with failover and a circuit breaker per URL. (done)
- Operator alerts to admins and optional Prometheus metrics. (done)
- Retention jobs for `chain_event`, outbox and state changes. (done)
- Backup and restore runbook with daily `pg_dump` ([docs/runbook-backup.md](./docs/runbook-backup.md)). (done; a restore of a real deployment is still to be tested, exit criterion 3)
- Crash-injection tests at every transaction boundary. (done)
- Per-user caps and discovery cooldown. (done)
- Security and privacy review of Telegram-to-wallet data, input handling and admin commands; triage findings. (pending)
- Deployment documentation and rollout: private beta with admins and invited users, then public. (pending)

### Exit criteria

1. Drills pass and are documented: restart mid-window, 30-minute RPC outage (no false data, caught up within 10 minutes of recovery), simulated upgrade, Telegram outage (backlog drains without duplicates), database restart.
2. Indexing lag stays at or below 10 minutes over 7 days of beta.
3. A backup restore has been tested.
4. Security and privacy findings are triaged.

## Deferred

Node uptime monitoring, group chats, transaction signing, historical backfill, per-epoch individual earnings, APR display, webhooks and WebSocket ingestion.

## Notes

- Never derive rewards from stake changes or present an RPC failure as zero or empty.
- Never claim wallet discovery is complete; always offer manual pool entry.
- Keep [abi_validation.md](./abi_validation.md) updated when the contract is upgraded or Pharos confirms ABI details.
