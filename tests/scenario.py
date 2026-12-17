"""Scenario chains used by integration tests."""

from __future__ import annotations

from eth_utils import to_checksum_address

from fakechain import FakeChain, FakePool, FakePosition, address, pool_id

E18 = 10**18
P1, P2, P3 = pool_id(1), pool_id(2), pool_id(3)
OWNER1, OWNER2, OWNER3 = address(101), address(102), address(103)
W1, W2 = address(1), address(2)


def scenario(base_ts: int | None = None) -> FakeChain:
    """Baseline at head 3000 (B0 = 2995 with lag 5), then events in later blocks."""
    c = FakeChain(head=3000) if base_ts is None else FakeChain(head=3000, base_ts=base_ts)
    st = c.base
    st.epoch = 100
    st.pools = {
        P1: FakePool(P1, "Alpha <b>node</b>", OWNER1, total_stake=1000 * E18, stake_snapshot=1000 * E18,
                     delegators=[OWNER1, W1]),
        P2: FakePool(P2, "Beta", OWNER2, total_stake=500 * E18, stake_snapshot=500 * E18, commission=800,
                     pending_commission=(1000, 102), delegators=[OWNER2, W2]),
        P3: FakePool(P3, "Gamma", OWNER3, total_stake=10 * E18, active=False, pending_exit=True, delegators=[OWNER3]),
    }
    st.positions = {
        (P1, OWNER1): FakePosition(principal=900 * E18, stake=900 * E18, rewards=5 * E18),
        (P1, W1): FakePosition(principal=100 * E18, stake=100 * E18, rewards=E18 // 3),
        (P2, W1): FakePosition(pending_amount=7 * E18, activation_epoch=101, can_activate=False),
        (P2, OWNER2): FakePosition(principal=500 * E18, stake=500 * E18, rewards=2 * E18),
        (P2, W2): FakePosition(v5={0: (3 * E18, 2 * E18, E18, 103)}),
        (P3, OWNER3): FakePosition(principal=10 * E18, stake=10 * E18),
    }
    st.legacy = {W1: [(W1, P3, 4 * E18, 101, 0, False, 4 * E18, 0)]}
    c.add_log("EpochChange", 2500, epochNumber=100, blockNumber=2500, timestamp=c.base_ts + 2500,
              totalStake=1510 * E18, activeValidators=[P1, P2])

    def delegate(s):  # noqa: ANN001
        s.positions[(P1, W1)].stake += 50 * E18
        s.positions[(P1, W1)].principal += 50 * E18
        s.pools[P1].total_stake += 50 * E18

    c.mutate(3100, delegate)
    c.add_log("StakeDelegated", 3100, delegator=W1, poolId=P1, amount=50 * E18, effectiveEpoch=101)

    def epoch_change(s):  # noqa: ANN001
        s.epoch = 101
        s.positions[(P2, W1)].can_activate = True
        s.positions[(P1, W1)].rewards += E18
        s.pools[P1].stake_snapshot = s.pools[P1].total_stake

    c.mutate(3500, epoch_change)
    c.add_log("EpochChange", 3500, epochNumber=101, blockNumber=3500, timestamp=c.base_ts + 3500,
              totalStake=1560 * E18, activeValidators=[P1, P2])
    c.add_log("ValidatorReward", 3500, poolId=P1, owner=OWNER1, epochNumber=101, blockNumber=3500,
              baseReward=4 * E18, feeReward=E18, totalReward=5 * E18)

    def queue(s):  # noqa: ANN001
        s.positions[(P1, W1)].stake -= 20 * E18
        s.positions[(P1, W1)].principal -= 20 * E18
        s.positions[(P1, W1)].v5[0] = (20 * E18, 20 * E18, 0, 104)
        s.pools[P1].total_stake -= 20 * E18

    c.mutate(4200, queue)
    c.add_log("StakeUndelegated", 4200, delegator=W1, poolId=P1, amount=20 * E18, unlockEpoch=104)
    c.add_log("WithdrawalQueuedV5", 4200, user=W1, poolId=P1, requestId=0, stakeAmount=20 * E18, amount=20 * E18,
              principalAmount=20 * E18, rewardAmount=0, unlockEpoch=104)

    def claim(s):  # noqa: ANN001
        del s.positions[(P2, W2)].v5[0]

    c.mutate(5200, claim)
    c.add_log("WithdrawalClaimedV5", 5200, user=W2, poolId=P2, requestId=0, amount=3 * E18, principalAmount=2 * E18,
              rewardAmount=E18, claimEpoch=103)

    def commission(s):  # noqa: ANN001
        s.pools[P2].commission = 1000
        s.pools[P2].pending_commission = (0, 0)

    c.mutate(5300, commission)
    c.add_log("CommissionRateChanged", 5300, poolId=P2, oldRate=800, newRate=1000)
    return c


UPGRADE_BLOCK = 4500
OTHER_IMPL = to_checksum_address("0x" + "ab" * 20)


def upgrade_scenario(base_ts: int | None = None) -> FakeChain:
    """scenario() plus an `Upgraded` log at block 4500 to OTHER_IMPL (same bytecode, so the probe passes),
    and a fresh validator stake change at block 5900 after the upgrade."""
    import gzip
    import json
    from pathlib import Path

    from fakechain import NEW_IMPL

    c = scenario(base_ts)
    impls = json.loads(gzip.decompress((Path(__file__).parent / "fixtures" / "implementations.json.gz").read_bytes()))
    c.code = {to_checksum_address(k): bytes.fromhex(v[2:]) for k, v in impls["code"].items()}
    other = OTHER_IMPL
    c.code[other] = c.code[NEW_IMPL]
    c.impl_schedule = [(0, NEW_IMPL), (UPGRADE_BLOCK, other)]
    c.add_log("Upgraded", UPGRADE_BLOCK, implementation=other)

    def delegate(s):  # noqa: ANN001
        s.positions.setdefault((P1, W2), FakePosition())
        s.positions[(P1, W2)].stake += 200 * E18
        s.positions[(P1, W2)].principal += 200 * E18
        s.pools[P1].total_stake += 200 * E18

    c.mutate(5900, delegate)
    c.add_log("StakeDelegated", 5900, delegator=W2, poolId=P1, amount=200 * E18, effectiveEpoch=102)
    return c


THIRD_IMPL = to_checksum_address("0x" + "ef" * 20)
THIRD_UPGRADE_BLOCK = 6500


def reupgrade_scenario(base_ts: int | None = None) -> FakeChain:
    """upgrade_scenario() for an admin rejection of OTHER_IMPL: an epoch change at block 5000 while OTHER_IMPL is
    live, then an `Upgraded` log at block 6500 to THIRD_IMPL (passes the probe) and a stake change at block 6600."""
    from fakechain import NEW_IMPL

    c = upgrade_scenario(base_ts)

    def epoch_change(s):  # noqa: ANN001
        s.epoch = 102

    c.mutate(5000, epoch_change)
    c.add_log("EpochChange", 5000, epochNumber=102, blockNumber=5000, timestamp=c.base_ts + 5000,
              totalStake=1530 * E18, activeValidators=[P1, P2])
    c.code[THIRD_IMPL] = c.code[NEW_IMPL]
    c.impl_schedule.append((THIRD_UPGRADE_BLOCK, THIRD_IMPL))
    c.add_log("Upgraded", THIRD_UPGRADE_BLOCK, implementation=THIRD_IMPL)

    def delegate(s):  # noqa: ANN001
        s.positions[(P1, W1)].stake += 10 * E18
        s.positions[(P1, W1)].principal += 10 * E18
        s.pools[P1].total_stake += 10 * E18

    c.mutate(6600, delegate)
    c.add_log("StakeDelegated", 6600, delegator=W1, poolId=P1, amount=10 * E18, effectiveEpoch=103)
    return c
