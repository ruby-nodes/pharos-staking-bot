from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from eth_utils import to_checksum_address

from .manifest import (
    DelegatorInfo,
    PendingStakeInfo,
    PendingUndelegation,
    ValidatorInfo,
    WithdrawalRequestV5,
)
from .reader import Call, ChainReader
from .results import Ok, Result, Reverted, Unavailable

STATUS_ORDER = (
    ("pending_exit", "pending_exit"),
    ("active", "active"),
    ("pending_add", "pending_add"),
    ("bootstrapping", "bootstrapping"),
)
POOL_FIELDS = (
    ("validator", "getValidator"),
    ("pending_exit", "isValidatorPendingExit"),
    ("active", "isValidatorActive"),
    ("pending_add", "isValidatorPendingAdd"),
    ("bootstrapping", "isValidatorBootstrapping"),
    ("pending_update", "isValidatorPendingUpdate"),
    ("commission_rate", "getCommissionRate"),
    ("pending_commission", "pendingCommissionRates"),
    ("delegation_enabled", "delegationEnabledMapping"),
    ("delegator_count", "delegatorCounts"),
    ("delegators", "getPoolDelegators"),
)
EPOCH_DURATION_KEY = "chain.epoch_duration"


def derive_status(fields: dict[str, Result]) -> Result:
    """Derived validator status: pending exit, active, pending add, bootstrapping, otherwise inactive; empty struct is not_found."""
    validator = fields.get("validator")
    if not isinstance(validator, Ok):
        return validator if validator is not None else Unavailable("transport", "not read")
    block = validator.block
    if validator.value.is_empty:
        return Ok("not_found", block)
    for key, status in STATUS_ORDER:
        res = fields.get(key)
        if not isinstance(res, Ok):
            return res if res is not None else Unavailable("transport", "not read")
        if res.value:
            return Ok(status, block)
    return Ok("inactive", block)


@dataclass
class PoolRead:
    pool_id: bytes
    block: int
    fields: dict[str, Result]
    status: Result = field(default_factory=lambda: Unavailable("transport", "not read"))

    @property
    def validator(self) -> ValidatorInfo | None:
        v = self.fields.get("validator")
        return v.value if isinstance(v, Ok) else None


@dataclass
class GlobalRead:
    block: int
    fields: dict[str, Result]


@dataclass
class PoolsRead:
    block: int
    pools: dict[bytes, PoolRead]
    implementation: str | None
    impl_changed: bool


async def read_global(reader: ChainReader, block: int, expected_impl: str | None) -> tuple[GlobalRead, Any]:
    keys = ("current_epoch", "blockchain_info", "paused", "total_stake", "commission_scale", "cfg", "all_validators")
    calls = [
        reader.call("currentEpoch"),
        reader.call("getBlockchainInfo"),
        reader.call("paused"),
        reader.call("totalStake"),
        reader.call("COMMISSION_SCALE"),
        reader.call("cfg"),
        reader.call("getAllValidators"),
    ]
    batch = await reader.read_many(calls, block, expected_impl)
    fields = dict(zip(keys, batch.results))
    cfg = fields["cfg"]
    if batch.impl_changed:
        fields["epoch_duration_ms"] = Unavailable("gate_closed", "implementation changed")
    elif isinstance(cfg, Ok):
        reader.chain_config_address = to_checksum_address(cfg.value)
        b2 = await reader.read_many([reader.call("getConfig", EPOCH_DURATION_KEY)], batch.block, expected_impl)
        fields["epoch_duration_ms"] = b2.results[0] if b2.block == batch.block else Unavailable("header_not_found", "block moved")
        if b2.impl_changed:
            batch.impl_changed = True
            batch.implementation = b2.implementation
    else:
        fields["epoch_duration_ms"] = cfg
    return GlobalRead(batch.block, fields), batch


async def read_pools(reader: ChainReader, pool_ids: Iterable[bytes], block: int, expected_impl: str | None) -> PoolsRead:
    pool_ids = list(dict.fromkeys(pool_ids))
    calls: list[Call] = []
    for pid in pool_ids:
        calls.extend(reader.call(fn, pid) for _, fn in POOL_FIELDS)
    batch = await reader.read_many(calls, block, expected_impl)
    reads: dict[bytes, PoolRead] = {}
    n = len(POOL_FIELDS)
    for i, pid in enumerate(pool_ids):
        res = batch.results[i * n : (i + 1) * n]
        reads[pid] = PoolRead(pid, batch.block, {k: r for (k, _), r in zip(POOL_FIELDS, res)})
    owner_calls: list[tuple[bytes, Call]] = []
    for pid, pr in reads.items():
        v = pr.validator
        if v is not None and not v.is_empty:
            owner_calls.append((pid, reader.call("getDelegatorReward", pid, v.owner)))
    impl_changed = batch.impl_changed
    implementation = batch.implementation
    if owner_calls and not impl_changed:
        b2 = await reader.read_many([c for _, c in owner_calls], batch.block, expected_impl or implementation)
        impl_changed = b2.impl_changed
        implementation = b2.implementation or implementation
        for (pid, _), r in zip(owner_calls, b2.results):
            reads[pid].fields["owner_reward"] = r if b2.block == batch.block else Unavailable("header_not_found", "block moved")
    for pr in reads.values():
        if "owner_reward" not in pr.fields:
            v = pr.fields["validator"]
            if isinstance(v, Ok) and v.value.is_empty:
                pr.fields["owner_reward"] = Ok(None, pr.block)
            else:
                pr.fields["owner_reward"] = v if not isinstance(v, Ok) else Unavailable("gate_closed", "implementation changed")
        pr.status = derive_status(pr.fields)
    return PoolsRead(batch.block, reads, implementation, impl_changed)


def effective_stake(delegator: Result, pending: Result) -> Result:
    if not isinstance(delegator, Ok):
        return delegator
    if not isinstance(pending, Ok):
        return pending
    d: DelegatorInfo = delegator.value
    p: PendingStakeInfo = pending.value
    return Ok(d.stake + (p.pending_amount if p.can_activate_now else 0), delegator.block)


def pending_not_effective(pending: Result) -> Result:
    if not isinstance(pending, Ok):
        return pending
    p: PendingStakeInfo = pending.value
    return Ok(0 if p.can_activate_now else p.pending_amount, pending.block)


def v5_claimable(request: WithdrawalRequestV5, current_epoch: int) -> bool:
    return bool(request.exists) and current_epoch >= request.unlock_epoch


def legacy_claimable(entry: PendingUndelegation, current_epoch: int) -> bool:
    return (not entry.processed) and current_epoch >= entry.unlock_epoch


@dataclass
class V5Request:
    request_id: int
    result: Result


@dataclass
class PositionRead:
    pool_id: bytes
    address: str
    block: int
    delegator: Result
    pending: Result
    reward: Result
    v5_ids: Result
    v5_requests: list[V5Request] = field(default_factory=list)
    legacy: Result = field(default_factory=lambda: Unavailable("transport", "not read"))
    current_epoch: Result = field(default_factory=lambda: Unavailable("transport", "not read"))
    is_owner: bool = False

    @property
    def effective_stake(self) -> Result:
        return effective_stake(self.delegator, self.pending)

    @property
    def pending_stake(self) -> Result:
        return pending_not_effective(self.pending)

    @property
    def all_ok(self) -> bool:
        parts = [self.delegator, self.pending, self.reward, self.v5_ids, self.legacy, self.current_epoch]
        parts.extend(r.result for r in self.v5_requests)
        return all(isinstance(p, Ok) for p in parts)

    def classification(self) -> str:
        if not self.all_ok:
            return "unavailable"
        eff = self.effective_stake.value
        pend = self.pending_stake.value
        has_withdrawal = any(r.result.value.exists for r in self.v5_requests) or bool(self.legacy.value)
        if eff > 0:
            return "active"
        if pend > 0:
            return "pending_only"
        if has_withdrawal:
            return "withdrawal_only"
        if self.reward.value > 0:
            return "rewards_only"
        return "empty"


@dataclass
class WalletRead:
    address: str
    block: int
    current_epoch: Result
    legacy_all: Result
    positions: dict[bytes, PositionRead]
    implementation: str | None
    impl_changed: bool


async def read_positions(
    reader: ChainReader,
    address: str,
    pool_ids: Iterable[bytes],
    block: int,
    expected_impl: str | None,
    owner_pools: set[bytes] | None = None,
) -> WalletRead:
    address = to_checksum_address(address)
    pool_ids = list(dict.fromkeys(pool_ids))
    calls: list[Call] = [reader.call("currentEpoch"), reader.call("getUserPendingUndelegations", address)]
    for pid in pool_ids:
        calls += [
            reader.call("getDelegator", pid, address),
            reader.call("getPendingStakeInfo", pid, address),
            reader.call("getDelegatorReward", pid, address),
            reader.call("getActiveWithdrawalRequestIdsV5", pid, address),
        ]
    batch = await reader.read_many(calls, block, expected_impl)
    current_epoch, legacy_all = batch.results[0], batch.results[1]
    positions: dict[bytes, PositionRead] = {}
    for i, pid in enumerate(pool_ids):
        d, p, r, ids = batch.results[2 + 4 * i : 6 + 4 * i]
        if isinstance(legacy_all, Ok):
            legacy: Result = Ok(tuple(e for e in legacy_all.value if e.pool_id == pid and not e.processed), legacy_all.block)
        else:
            legacy = legacy_all
        positions[pid] = PositionRead(pid, address, batch.block, d, p, r, ids, legacy=legacy, current_epoch=current_epoch,
                                      is_owner=bool(owner_pools and pid in owner_pools))
    req_calls: list[tuple[bytes, int, Call]] = []
    for pid, pos in positions.items():
        if isinstance(pos.v5_ids, Ok):
            for rid in pos.v5_ids.value:
                req_calls.append((pid, rid, reader.call("getWithdrawalRequestV5", pid, address, rid)))
    impl_changed, implementation = batch.impl_changed, batch.implementation
    if req_calls and not impl_changed:
        b2 = await reader.read_many([c for _, _, c in req_calls], batch.block, expected_impl or implementation)
        impl_changed = b2.impl_changed
        if impl_changed:
            implementation = b2.implementation
        for (pid, rid, _), res in zip(req_calls, b2.results):
            if b2.block != batch.block:
                res = Unavailable("header_not_found", "block moved")
            positions[pid].v5_requests.append(V5Request(rid, res))
    elif req_calls:
        for pid, rid, _ in req_calls:
            positions[pid].v5_requests.append(V5Request(rid, Unavailable("gate_closed", "implementation changed")))
    return WalletRead(address, batch.block, current_epoch, legacy_all, positions, implementation, impl_changed)


def failure_text(result: Result) -> str:
    if isinstance(result, Reverted):
        return f"reverted: {result.reason}"
    if isinstance(result, Unavailable):
        return result.kind
    return "ok"
