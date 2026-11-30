# Overview

Pharos Staking Bot is a read-only Telegram bot that monitors staking on Pharos **mainnet** for both validators and delegators. Users track validators and wallets in private chats, see current staking state, and receive configurable alerts without touching RPC endpoints or contract ABIs.

The project is a full rewrite. The previous Atlantic-testnet implementation is not reused: its staking assumptions were outdated, its ABI was partial, and it had correctness defects (see [Why a rewrite](#why-a-rewrite)). The design is in [architecture.md](./architecture.md) and the delivery plan in [tasks.md](./tasks.md).

Chain data is the source of truth. The bot never shows guessed values: data that cannot be read is shown as unavailable, never as zero or empty.

# Decisions

Approved by the project owner on 2026-11-30.

| # | Decision |
|---|---|
| 1 | Mainnet first: chain ID `1672`, staking proxy `0x4100000000000000000000000000000000000000`. |
| 2 | Serve both validators and delegators. |
| 3 | Private chats only. Group chats are out of scope for now. |
| 4 | **Current-state-first, no historical backfill.** The system starts from a baseline read of current on-chain state at a pinned block and indexes only from that block onwards. At first start it may scan back at most about one epoch, solely to find the last epoch boundary; this is not backfill. |
| 5 | Full rewrite on the Python, Telegram and PostgreSQL stack, built around the Pharos-team ABI (`pharos_staking.json`). Events trigger refreshes; values always come from direct contract reads. Contract upgrades pause processing until the new implementation is approved. |
| 6 | Wallet positions are discovered automatically from several sources, and the user can always add a pool manually. The bot prompts for a pool when it finds nothing, finds only pending or withdrawal positions, or a source failed. Discovery is never presented as complete, and an RPC failure is never shown as an empty wallet. |
| 7 | Rewards are current unclaimed rewards from contract reads. The bot does not compute per-epoch individual earnings and never infers rewards from stake growth. |
| 8 | Alerts are configurable per user. Initial types: validator status change, stake change, and epoch close. Minutes-level latency is acceptable. |
| 9 | Implementation `0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A` (active since block 24,449,559) is approved for use on structural evidence, pending confirmation from the Pharos team. |
| 10 | The old database, schema and partial ABI are discarded. |
| 11 | The architecture decisions AD-01 to AD-12 in [architecture.md](./architecture.md#architecture-decisions) are approved. |

# Goals

- **Validator view:** derived status, total stake and stake snapshot, commission and any pending commission change, delegation setting, delegator count and list, owner unclaimed rewards (commission plus self-stake), pending exit or update.
- **Delegator view:** per pool, effective stake, pending (not yet active) stake with activation epoch, current unclaimed rewards, V5 and legacy withdrawals with unlock epoch and claimability.
- **Epoch view:** current epoch, last boundary, and an estimated next boundary that is labelled as an estimate.
- **Alerts:** per-user configurable validator status, stake change and epoch-close alerts, delivered once each and surviving restarts.
- **Honest failure:** RPC failures, reverts and unapproved contract upgrades are visible to the user as unavailable or stale data.

# Non-Goals

- Wallet custody, transaction signing, or any staking action (delegate, claim, compound, withdraw) through Telegram.
- Group chats.
- Historical backfill from genesis or from before the baseline block.
- Per-epoch individual earnings history.
- Validator node uptime monitoring. Contract status is not node uptime; this stays out of scope unless a later decision adds it with a separate data source.
- APR display.
- Choice of hosting or paid RPC provider. The system supports multiple RPC URLs; the choice is deferred.

# Primary User Flows

- A user starts the bot in a private chat and reads what the data means, including that contract status is not node uptime.
- A user browses or searches validators, opens a validator view, and adds it to a watchlist.
- A user adds a wallet. The bot discovers positions, shows which sources it checked, and invites the user to add any missing pool manually.
- A user opens positions for a wallet and sees effective stake, pending stake, unclaimed rewards, and withdrawals with claimability.
- A user views the current epoch and the estimated next boundary.
- A user configures alerts and thresholds for watched validators and wallets, and receives an epoch-close digest.
- A user runs `/stop`, and all of their data is deleted.

# Release Scope

Delivered in three increments; details are in [tasks.md](./tasks.md).

1. **Working slice:** chain access, upgrade gate, baseline, log ingestion, reconciliation, and validator, epoch, wallet and position views.
2. **Monitoring:** configurable alerts, epoch-close digest, outbox delivery, delegator lists, and wallet rediscovery.
3. **Reliability and rollout:** implementation approval workflow, RPC failover, operator alerts, retention, backups, drills, security and privacy review, then beta and public rollout.

# Constraints

- The public RPC `https://rpc.pharos.xyz` limits `eth_getLogs` to 1,000 blocks and rate-limits bursts (HTTP 429, code `-32011`, no `Retry-After` header).
- The staking contract is an upgradeable proxy. Its source is not verified on the official explorer or Sourcify; the ABI comes from the Pharos team.
- All amounts are integers in wei (1 PROS = 10^18 wei).
- Single-VM deployment with Docker Compose. No Redis or message broker.
- Telegram limits: about 30 messages per second globally and 1 per second per chat, 4,096 characters per message, and 64 bytes of callback data.

# Open Questions

The full list is in [architecture.md](./architecture.md#open-decisions), with the milestone that needs each answer. The most important:

- What changed in the 2026-11-30 contract upgrade, and does the team ABI's behaviour match it? A question has been sent to the Pharos team.
- Alert defaults and stake-change thresholds.
- Whether the pool-level `ValidatorReward` total may appear in the epoch-close digest under Decision 7.
- Whether the public RPC is sufficient for production.

# Success Criteria

- Every displayed value equals a direct contract read at the stated block.
- No view shows zero or empty when the underlying read failed.
- A wallet with only a V5 withdrawal is either discovered or the user is prompted to add the pool.
- Epoch-close digests are delivered for consecutive mainnet epochs with no duplicates or misses.
- A contract upgrade stops ingestion and alerts until approved, then processing resumes from the upgrade block without loss.
- The system recovers from restarts, RPC outages and Telegram outages without duplicate or incorrect alerts.

# Why a rewrite

The previous implementation targeted Atlantic testnet with a partial ABI. Its defects included:

- Event queries used the wrong Web3 v7 argument names.
- Database timestamp columns were timezone-naive.
- Epoch timestamps were assumed to be milliseconds; they are seconds.
- Wei was stored in `Numeric(38,0)`, which cannot hold a uint256.
- Stake was accumulated from `StakeAdded` events, which is not replay-safe; that event is also absent from the team ABI.
- Historical events could overwrite fresh state.
- Rewards were derived from stake growth.
- The `/remove` callback was unreachable, and MarkdownV2 output was not escaped.
- No alert delivery existed.

Research findings are in [abi_validation.md](./abi_validation.md).
