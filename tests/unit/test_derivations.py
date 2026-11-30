from __future__ import annotations

import pytest

from pharos_chain.manifest import DelegatorInfo, PendingStakeInfo, PendingUndelegation, ValidatorInfo, WithdrawalRequestV5
from pharos_chain.results import Ok, Reverted, Unavailable
from pharos_chain.state import (
    PositionRead,
    V5Request,
    derive_status,
    effective_stake,
    legacy_claimable,
    pending_not_effective,
    v5_claimable,
)

ZERO = "0x0000000000000000000000000000000000000000"
POOL = b"\x11" * 32


def validator(empty: bool = False) -> Ok:
    return Ok(ValidatorInfo("d", "", "", "", "", "", 1, b"\x00" * 32 if empty else POOL, 5, ZERO if empty else "0x" + "1" * 40,
                            5, 0, 0, ZERO), 10)


def fields(**flags: object) -> dict:
    base = {"validator": validator(), "pending_exit": Ok(False, 10), "active": Ok(False, 10),
            "pending_add": Ok(False, 10), "bootstrapping": Ok(False, 10)}
    base.update({k: (v if not isinstance(v, bool) else Ok(v, 10)) for k, v in flags.items()})
    return base


@pytest.mark.parametrize(
    "flags,expected",
    [
        ({"pending_exit": True, "active": True}, "pending_exit"),
        ({"active": True, "pending_add": True}, "active"),
        ({"pending_add": True, "bootstrapping": True}, "pending_add"),
        ({"bootstrapping": True}, "bootstrapping"),
        ({}, "inactive"),
    ],
)
def test_status_precedence(flags: dict, expected: str) -> None:
    assert derive_status(fields(**flags)) == Ok(expected, 10)


def test_status_not_found_and_unavailable() -> None:
    assert derive_status(fields(validator=validator(empty=True))) == Ok("not_found", 10)
    res = derive_status(fields(pending_exit=Unavailable("timeout")))
    assert isinstance(res, Unavailable)
    assert isinstance(derive_status(fields(validator=Reverted("paused", 10))), Reverted)
    # a later getter failing does not matter once an earlier one is true
    assert derive_status(fields(pending_exit=True, active=Unavailable("timeout"))) == Ok("pending_exit", 10)


def deleg(stake: int) -> Ok:
    return Ok(DelegatorInfo(stake, stake, 0, 0, 0, 0, 0, 0, False), 10)


def test_effective_stake() -> None:
    assert effective_stake(deleg(100), Ok(PendingStakeInfo(30, 5, True), 10)) == Ok(130, 10)
    assert effective_stake(deleg(100), Ok(PendingStakeInfo(30, 5, False), 10)) == Ok(100, 10)
    assert pending_not_effective(Ok(PendingStakeInfo(30, 5, False), 10)) == Ok(30, 10)
    assert pending_not_effective(Ok(PendingStakeInfo(30, 5, True), 10)) == Ok(0, 10)
    assert isinstance(effective_stake(Unavailable("timeout"), Ok(PendingStakeInfo(0, 0, False), 10)), Unavailable)


def test_v5_claimability_and_request_id_zero() -> None:
    req = WithdrawalRequestV5(10, 7, 3, 50, True)
    assert v5_claimable(req, 50) and v5_claimable(req, 51) and not v5_claimable(req, 49)
    assert not v5_claimable(WithdrawalRequestV5(0, 0, 0, 0, False), 100)
    pos = PositionRead(POOL, "0x" + "2" * 40, 10, deleg(0), Ok(PendingStakeInfo(0, 0, False), 10), Ok(0, 10),
                       Ok((0,), 10), [V5Request(0, Ok(req, 10))], legacy=Ok((), 10), current_epoch=Ok(50, 10))
    assert pos.classification() == "withdrawal_only"


def test_legacy_claimability() -> None:
    e = PendingUndelegation(0, "0x" + "2" * 40, POOL, 5, 20, 0, False, 5, 0)
    assert legacy_claimable(e, 20) and not legacy_claimable(e, 19)
    assert not legacy_claimable(PendingUndelegation(0, "0x" + "2" * 40, POOL, 5, 20, 0, True, 5, 0), 30)


@pytest.mark.parametrize(
    "stake,pending,can,reward,v5,expected",
    [
        (1, 0, False, 0, False, "active"),
        (0, 5, True, 0, False, "active"),
        (0, 5, False, 0, False, "pending_only"),
        (0, 0, False, 0, True, "withdrawal_only"),
        (0, 0, False, 9, False, "rewards_only"),
        (0, 0, False, 0, False, "empty"),
    ],
)
def test_classification(stake: int, pending: int, can: bool, reward: int, v5: bool, expected: str) -> None:
    reqs = [V5Request(0, Ok(WithdrawalRequestV5(1, 1, 0, 9, True), 10))] if v5 else []
    pos = PositionRead(POOL, "0x" + "2" * 40, 10, deleg(stake), Ok(PendingStakeInfo(pending, 3, can), 10), Ok(reward, 10),
                       Ok(tuple(r.request_id for r in reqs), 10), reqs, legacy=Ok((), 10), current_epoch=Ok(5, 10))
    assert pos.classification() == expected


def test_classification_unavailable_when_any_read_failed() -> None:
    pos = PositionRead(POOL, "0x" + "2" * 40, 10, deleg(5), Unavailable("rate_limited"), Ok(0, 10), Ok((), 10),
                       legacy=Ok((), 10), current_epoch=Ok(5, 10))
    assert pos.classification() == "unavailable"
