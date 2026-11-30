# Pharos Staking ABI Validation

## Mainnet research update

The Atlantic investigation below is historical, not a complete deployed ABI or
a mainnet feature specification. In particular, its claims that direct
delegator enumeration and reward reads are unavailable, that stake growth is a
reward, and that epoch event timestamps are milliseconds must not be applied to
mainnet.

- Mainnet chain ID is `1672`; the public RPC used was
  `https://rpc.pharos.xyz`, and the staking proxy is
  `0x4100000000000000000000000000000000000000`.
- At block `23864947`, direct validator, delegator, pending-stake, unclaimed
  reward, and epoch reads worked on sampled positions. One sampled V5
  withdrawal was absent from `getUserValidators()` but present in
  `getUserActiveWithdrawalPoolsV5()`. Its request ID was `0`, and the decoded
  principal plus reward equaled the withdrawal amount. This verifies a sample,
  not complete discovery; legacy and pending-only positions need separate
  handling.
- V5 withdrawal signatures were found in the official
  [staking application release](https://github.com/PharosNetwork/Anvita-Mate-Pharos-staking-releases/releases/tag/prod-v0.3.32).
  They cover paginated withdrawal pools, active request IDs, and request
  details. The application contains two partial ABI definitions with 38
  functions and seven events in total; these are not evidence of a complete
  deployed-contract ABI. See also the
  [developer guide](https://docs.pharos.xyz/native-staking/developer-guide.md)
  for withdrawal and discovery caveats.
- At epoch boundaries `23836724` and `23851933`, `EpochChange.timestamp`
  equaled the block timestamp in seconds, and `currentEpoch()` changed from
  the preceding epoch to the event epoch at the boundary. This is sample-based
  evidence, not proof for every historical deployment.
- The public RPC accepted a sampled 1,000-block log range and rejected a
  5,000-block range. Historical reads worked at the sampled boundaries; full
  archive availability, rate limits, and production reliability remain
  unverified.
- At the sampled block, `getImplAddress()` returned
  `0x9C6791f6dc5BA11a3919D72b496eD059E4f81cF4`. The official explorer reported
  both proxy and this implementation as unverified, and its contract-code
  endpoint returned no source. Sourcify also returned no match for this
  implementation. A later read at block `23866385` returned the same
  implementation; it can still change. Obtain a complete matching ABI, upgrade
  history, and authoritative source from Pharos before relying on unverified
  events or storage semantics.
- **Upgrade on 2026-11-30:** at block `24449559` the implementation changed
  from `0x9C6791f6dc5BA11a3919D72b496eD059E4f81cF4` to
  `0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A` (checked by reading
  `getImplAddress()` at blocks `24449558` and `24449559`).
- **Team ABI:** the Pharos team supplied
  [pharos_staking.json](./pharos_staking.json) (SHA-256
  `ebda028504f88e623fee4a974edc1fb92a57a3e6c68bfc6d7bc7dcdee9f10360`) with
  125 functions, 37 events and 19 errors. All its function selectors and 34
  of its 37 event topics appear in the bytecode of both implementations;
  `OwnerNominated`, `OwnershipTransferred` and `StakeCancelled` were not found
  in either. This is structural evidence only. The new implementation changed
  a revert message about V5 withdrawal request slots, so behaviour may differ;
  the Pharos team has been asked what changed. The old `StakeAdded` event is
  absent from the team ABI.
- **Epoch boundaries 2118 and 2119** (blocks `24446337` and `24460662`,
  recorded in `tests/fixtures/epoch_changes.json`): `EpochChange.timestamp`
  equals the block timestamp in seconds, and the `ValidatorReward` events in
  the boundary block of epoch N carry `epochNumber = N - 1` (rewards for the
  epoch that just closed).

Contract status is not node uptime. Stake changes are not individual earnings:
delegations, withdrawals, claims, and compounding also affect balances.

## Historical Atlantic investigation

## Summary

Validation completed against the `pharos-ops` CLI source:
`https://github.com/PharosNetwork/ops/blob/main/cmd/validator.go`

The partial ABI JSON is embedded in the Go source as the constant `stakingABI`.

---

## Network

| Field | Value |
|-------|-------|
| Name | Atlantic testnet |
| Chain ID | `688689` (`0xa8231`) |
| HTTP RPC | `https://atlantic.dplabs-internal.com` |
| WebSocket | `wss://atlantic.dplabs-internal.com` (same host, port 18200 per pharos.conf) — **not yet confirmed reachable from outside** |
| Staking contract | `0x4100000000000000000000000000000000000000` |
| Current block (Apr 2026) | ~18 million |
| Explorer | `https://pharos-atlantic-testnet.socialscan.io` |

### WebSocket Status
The public WebSocket endpoint at `wss://atlantic.dplabs-internal.com` was not independently
confirmed accessible. Default to HTTP polling with `eth_getLogs` until WS is validated.

---

## Confirmed Read Methods

| Method | Inputs | Outputs | Notes |
|--------|--------|---------|-------|
| `getActiveValidators()` | — | `bytes32[]` | Returns list of all active pool IDs |
| `getValidator(bytes32 _poolId)` | pool ID | `Validator` struct (tuple) | Full validator info |
| `getCommissionRate(bytes32 _poolId)` | pool ID | `uint256` | Basis points (0–10000) |
| `delegationEnabledMapping(bytes32 poolId)` | pool ID | `bool delegationEnabled` | Whether pool accepts delegation |

### Validator Struct Fields (from `getValidator`)

```
description          string
publicKey            string
publicKeyPop         string
blsPublicKey         string
blsPublicKeyPop      string
endpoint             string
status               uint8      (0 = inactive, 1 = active)
poolId               bytes32
totalStake           uint256    (wei)
owner                address
stakeSnapshot        uint256    (wei)
pendingWithdrawStake uint256    (wei)
pendingWithdrawWindow uint8     (epochs)
pendingOwner         address
```

Pool ID is the SHA-256 hash of the domain public key (with leading prefix stripped),
displayed as a 64-character hex string. For contract calls it is passed as `bytes32`
with `0x` prefix.

---

## Confirmed Events

### `EpochChange`
```
epochNumber      uint256   indexed
blockNumber      uint256   indexed
timestamp        uint256   (unix ms from genesis epoch_start_timestamp)
totalStake       uint256
activeValidators bytes32[]
```
**This is the canonical epoch boundary signal.** Epoch detection is event-driven,
not estimated.

### `DomainUpdate`
```
poolId           bytes32   indexed
description      string
publicKey        string
blsPublicKey     string
endpoint         string
effectiveBlockNum uint64
status           uint8
```

### `StakeAdded`
```
delegator        address   indexed
poolId           bytes32   indexed
amount           uint256
```
This is the only delegator signal visible through events. Delegator enumeration
per pool is **not** exposed through a direct contract read.

### `ValidatorExitRequested`
```
poolId           bytes32   indexed
```

---

## Confirmed Write Methods (not used by bot, for completeness)

| Method | Status |
|--------|--------|
| `registerValidator(description, publicKey, pop, blsPublicKey, blsPop, endpoint)` payable | confirmed |
| `updateValidator(bytes32 _poolId, string _description, string _endpoint)` | confirmed |
| `exitValidator(bytes32 poolId)` | confirmed |
| `setDelegationEnabled(bytes32 _poolId, bool _enabled)` | confirmed |
| `setCommissionRate(bytes32 _poolId, uint256 _newRate)` | confirmed |

---

## Epoch Parameters (from genesis)

| Field | Value |
|-------|-------|
| `chain.epoch_start_timestamp` | `1759043779207` ms |
| `chain.epoch_duration` | `14400000` ms = 4 hours |
| `chain.epoch_start_block` | `0` |

Epoch number and remaining time can be derived from `EpochChange` events or estimated
from genesis parameters. The `EpochChange` event is the preferred canonical source.

---

## Unconfirmed / Gaps

| Feature | Status | Fallback |
|---------|--------|---------|
| Delegator enumeration per pool | **Not in ABI** | Index `StakeAdded` events; no protocol-level enumeration |
| Per-delegator current stake | **Not in ABI** | Derived by indexing `StakeAdded` and future withdrawal events |
| Reward reads | **Not in ABI** | Derived from `EpochChange.totalStake` delta per validator between epochs |
| WebSocket reliability | **Not confirmed** | Use HTTP polling + `eth_getLogs` for block ranges |
| Stake removal / withdrawal event | **Not confirmed** | Reconciliation needed for accurate delegator stake |

---

## Feature-to-Source Matrix

| Feature | Source | Method/Event | Reliability |
|---------|--------|-------------|-------------|
| List active validators | Contract read | `getActiveValidators()` | ✅ direct |
| Validator details | Contract read | `getValidator(poolId)` | ✅ direct |
| Commission rate | Contract read | `getCommissionRate(poolId)` | ✅ direct |
| Delegation enabled | Contract read | `delegationEnabledMapping(poolId)` | ✅ direct |
| Validator state changes | Event | `DomainUpdate` | ✅ direct |
| Epoch boundary | Event | `EpochChange` | ✅ direct |
| Epoch number | Event | `EpochChange.epochNumber` | ✅ direct |
| Epoch timestamp | Event | `EpochChange.timestamp` | ✅ direct |
| Total stake per epoch | Event | `EpochChange.totalStake` | ✅ direct |
| Active validators at epoch | Event | `EpochChange.activeValidators` | ✅ direct |
| Stake delta per validator | Derived | stakeSnapshot delta across epochs | ⚠️ derived |
| Delegator list | Indexed | `StakeAdded` events | ⚠️ partial — no removals confirmed |
| Per-delegator stake | Indexed | `StakeAdded` aggregation | ⚠️ partial |
| Reward per validator | Derived | totalStake or stakeSnapshot growth | ⚠️ derived |
| Epoch countdown | Derived | genesis epoch_duration + last EpochChange | ✅ estimable |
