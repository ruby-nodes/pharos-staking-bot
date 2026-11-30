from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from eth_abi import encode as abi_encode
from eth_utils import to_checksum_address

from .abi import CHAIN_CONFIG, AbiBundle, AbiError, AbiFunction, StrictDecodeError, decode_strict

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
ZERO_POOL = b"\x00" * 32
MAX_EPOCH = 2**63 - 1


@dataclass(frozen=True)
class ValidatorInfo:
    description: str
    public_key: str
    public_key_pop: str
    bls_public_key: str
    bls_public_key_pop: str
    endpoint: str
    status: int
    pool_id: bytes
    total_stake: int
    owner: str
    stake_snapshot: int
    pending_withdraw_stake: int
    pending_withdraw_window: int
    pending_owner: str

    @property
    def is_empty(self) -> bool:
        return self.pool_id == ZERO_POOL and self.owner == ZERO_ADDRESS


@dataclass(frozen=True)
class DelegatorInfo:
    principal_stake: int
    stake: int
    accumulated_reward_per_share: int
    rewards: int
    pending_stake: int
    pending_withdraw_stake: int
    pending_withdraw_window: int
    total_rewards_claimed: int
    is_pending_undelegate: bool


@dataclass(frozen=True)
class PendingStakeInfo:
    pending_amount: int
    activation_epoch: int
    can_activate_now: bool


@dataclass(frozen=True)
class WithdrawalRequestV5:
    amount: int
    principal_amount: int
    reward_amount: int
    unlock_epoch: int
    exists: bool


@dataclass(frozen=True)
class PendingUndelegation:
    index: int
    delegator: str
    pool_id: bytes
    amount: int
    unlock_epoch: int
    pending_withdraw_window: int
    processed: bool
    principal_amount: int
    reward_amount: int


@dataclass(frozen=True)
class BlockchainInfo:
    current_epoch: int
    current_block: int
    total_stake: int


@dataclass(frozen=True)
class PendingCommission:
    new_rate: int
    effective_epoch: int


@dataclass(frozen=True)
class UserValidators:
    pool_ids: tuple[bytes, ...]
    stakes: tuple[int, ...]
    rewards: tuple[int, ...]


@dataclass(frozen=True)
class WithdrawalPoolsPage:
    pool_ids: tuple[bytes, ...]
    next_cursor: int
    total: int


def _check_epoch(value: int) -> int:
    if value > MAX_EPOCH:
        raise StrictDecodeError(f"epoch {value} out of range")
    return value


def _single(v: tuple[Any, ...]) -> Any:
    return v[0]


def _address(v: tuple[Any, ...]) -> str:
    return to_checksum_address(v[0])


def _addresses(v: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple(to_checksum_address(a) for a in v[0])


def _validator(v: tuple[Any, ...]) -> ValidatorInfo:
    t = v[0]
    return ValidatorInfo(
        description=t[0],
        public_key=t[1],
        public_key_pop=t[2],
        bls_public_key=t[3],
        bls_public_key_pop=t[4],
        endpoint=t[5],
        status=t[6],
        pool_id=t[7],
        total_stake=t[8],
        owner=to_checksum_address(t[9]),
        stake_snapshot=t[10],
        pending_withdraw_stake=t[11],
        pending_withdraw_window=t[12],
        pending_owner=to_checksum_address(t[13]),
    )


def _delegator(v: tuple[Any, ...]) -> DelegatorInfo:
    t = v[0]
    return DelegatorInfo(*t)


def _pending_stake(v: tuple[Any, ...]) -> PendingStakeInfo:
    return PendingStakeInfo(v[0], _check_epoch(v[1]), v[2])


def _withdrawal(v: tuple[Any, ...]) -> WithdrawalRequestV5:
    return WithdrawalRequestV5(v[0], v[1], v[2], _check_epoch(v[3]), v[4])


def _undelegations(v: tuple[Any, ...]) -> tuple[PendingUndelegation, ...]:
    out = []
    for i, t in enumerate(v[0]):
        out.append(PendingUndelegation(i, to_checksum_address(t[0]), t[1], t[2], _check_epoch(t[3]), t[4], t[5], t[6], t[7]))
    return tuple(out)


def _blockchain_info(v: tuple[Any, ...]) -> BlockchainInfo:
    return BlockchainInfo(_check_epoch(v[0]), v[1], v[2])


def _pending_commission(v: tuple[Any, ...]) -> PendingCommission:
    return PendingCommission(v[0], _check_epoch(v[1]))


def _user_validators(v: tuple[Any, ...]) -> UserValidators:
    if not (len(v[0]) == len(v[1]) == len(v[2])):
        raise StrictDecodeError("getUserValidators arrays differ in length")
    return UserValidators(tuple(v[0]), tuple(v[1]), tuple(v[2]))


def _withdrawal_pools(v: tuple[Any, ...]) -> WithdrawalPoolsPage:
    return WithdrawalPoolsPage(tuple(v[0]), v[1], v[2])


def _tuple_single(v: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(v[0])


def _epoch(v: tuple[Any, ...]) -> int:
    return _check_epoch(v[0])


def _int_string(v: tuple[Any, ...]) -> int:
    s = v[0]
    if not s or not s.isdigit() or len(s) > 30:
        raise StrictDecodeError("config value is not a decimal integer")
    return int(s)


@dataclass(frozen=True)
class FunctionSpec:
    key: str
    signature: str
    outputs: tuple[str, ...]
    convert: Callable[[tuple[Any, ...]], Any]
    target: str = "staking"


_VALIDATOR_T = "(string,string,string,string,string,string,uint8,bytes32,uint256,address,uint256,uint256,uint8,address)"
_DELEGATOR_T = "(uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,bool)"
_UNDELEGATION_T = "(address,bytes32,uint256,uint256,uint256,bool,uint256,uint256)[]"

FUNCTION_SPECS: tuple[FunctionSpec, ...] = (
    FunctionSpec("getImplAddress", "getImplAddress()", ("address",), _address),
    FunctionSpec("cfg", "cfg()", ("address",), _address),
    FunctionSpec("currentEpoch", "currentEpoch()", ("uint256",), _epoch),
    FunctionSpec("getBlockchainInfo", "getBlockchainInfo()", ("uint256", "uint256", "uint256"), _blockchain_info),
    FunctionSpec("paused", "paused()", ("bool",), _single),
    FunctionSpec("totalStake", "totalStake()", ("uint256",), _single),
    FunctionSpec("COMMISSION_SCALE", "COMMISSION_SCALE()", ("uint256",), _single),
    FunctionSpec("getAllValidators", "getAllValidators()", ("bytes32[]",), _tuple_single),
    FunctionSpec("getValidator", "getValidator(bytes32)", (_VALIDATOR_T,), _validator),
    FunctionSpec("isValidatorPendingExit", "isValidatorPendingExit(bytes32)", ("bool",), _single),
    FunctionSpec("isValidatorActive", "isValidatorActive(bytes32)", ("bool",), _single),
    FunctionSpec("isValidatorPendingAdd", "isValidatorPendingAdd(bytes32)", ("bool",), _single),
    FunctionSpec("isValidatorBootstrapping", "isValidatorBootstrapping(bytes32)", ("bool",), _single),
    FunctionSpec("isValidatorPendingUpdate", "isValidatorPendingUpdate(bytes32)", ("bool",), _single),
    FunctionSpec("getCommissionRate", "getCommissionRate(bytes32)", ("uint256",), _single),
    FunctionSpec("pendingCommissionRates", "pendingCommissionRates(bytes32)", ("uint256", "uint256"), _pending_commission),
    FunctionSpec("delegationEnabledMapping", "delegationEnabledMapping(bytes32)", ("bool",), _single),
    FunctionSpec("delegatorCounts", "delegatorCounts(bytes32)", ("uint256",), _single),
    FunctionSpec("getPoolDelegators", "getPoolDelegators(bytes32)", ("address[]",), _addresses),
    FunctionSpec("getDelegator", "getDelegator(bytes32,address)", (_DELEGATOR_T,), _delegator),
    FunctionSpec("getPendingStakeInfo", "getPendingStakeInfo(bytes32,address)", ("uint256", "uint256", "bool"), _pending_stake),
    FunctionSpec("getDelegatorReward", "getDelegatorReward(bytes32,address)", ("uint256",), _single),
    FunctionSpec("getActiveWithdrawalRequestIdsV5", "getActiveWithdrawalRequestIdsV5(bytes32,address)", ("uint256[]",), _tuple_single),
    FunctionSpec("getWithdrawalRequestV5", "getWithdrawalRequestV5(bytes32,address,uint256)", ("uint256", "uint256", "uint256", "uint256", "bool"), _withdrawal),
    FunctionSpec("getUserPendingUndelegations", "getUserPendingUndelegations(address)", (_UNDELEGATION_T,), _undelegations),
    FunctionSpec("getUserValidators", "getUserValidators(address)", ("bytes32[]", "uint256[]", "uint256[]"), _user_validators),
    FunctionSpec("getUserActiveWithdrawalPoolsV5", "getUserActiveWithdrawalPoolsV5(address,uint256,uint256)", ("bytes32[]", "uint256", "uint256"), _withdrawal_pools),
    FunctionSpec("getConfig", "getConfig(string)", ("string",), _int_string, target="chain_config"),
)

USED_EVENTS: tuple[str, ...] = (
    "EpochChange",
    "ValidatorReward",
    "StakeDelegated",
    "StakeUndelegated",
    "RewardClaimed",
    "RewardsCompounded",
    "RewardsCompoundedByOperator",
    "DelegatorWithdrawClaimed",
    "WithdrawalQueuedV5",
    "WithdrawalClaimedV5",
    "StakeClaimed",
    "DomainUpdate",
    "ValidatorRegistered",
    "ValidatorUpdated",
    "ValidatorExitRequested",
    "CommissionRateChangeRequested",
    "CommissionRateChanged",
    "DelegationEnabledChanged",
    "OwnerNominated",
    "OwnershipTransferred",
    "StakeCancelled",
    "Paused",
    "Unpaused",
    "Upgraded",
    "ErrorOccurred",
)
NON_CRITICAL_EVENTS = frozenset({"OwnerNominated", "OwnershipTransferred", "StakeCancelled"})


@dataclass(frozen=True)
class BoundFunction:
    spec: FunctionSpec
    abi: AbiFunction

    @property
    def key(self) -> str:
        return self.spec.key

    def encode(self, args: tuple[Any, ...]) -> bytes:
        return self.abi.selector + abi_encode(list(self.abi.input_types), list(args))

    def decode(self, data: bytes) -> Any:
        values = decode_strict(self.spec.outputs, data)
        return self.spec.convert(values)


class Manifest:
    """Capability manifest: every contract function and event the system relies on."""

    def __init__(self, bundle: AbiBundle) -> None:
        self.bundle = bundle
        self.functions: dict[str, BoundFunction] = {}
        for spec in FUNCTION_SPECS:
            source = CHAIN_CONFIG if spec.target == "chain_config" else bundle
            fn = source.function(spec.signature)
            if fn.output_types != spec.outputs:
                raise AbiError(f"{spec.signature} returns {fn.output_types}, manifest expects {spec.outputs}")
            self.functions[spec.key] = BoundFunction(spec, fn)
        self.events = {name: bundle.event(name) for name in USED_EVENTS}

    def fn(self, key: str) -> BoundFunction:
        return self.functions[key]

    def staking_selectors(self) -> dict[str, bytes]:
        return {k: f.abi.selector for k, f in self.functions.items() if f.spec.target == "staking"}

    def event_topics(self) -> dict[str, bytes]:
        return {name: ev.topic0 for name, ev in self.events.items()}
