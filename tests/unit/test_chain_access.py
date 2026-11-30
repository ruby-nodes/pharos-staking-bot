from __future__ import annotations

import pytest

from fakechain import NEW_IMPL, OLD_IMPL, FakeChain, FakePool, address, pool_id
from helpers import make_reader, make_settings
from pharos_chain.results import Ok, Reverted, Unavailable
from pharos_chain.rpc import CircuitBreaker, TokenBucket, classify_error

DB = "postgresql+asyncpg://unused/unused"


def chain_with_pools(n: int = 3) -> FakeChain:
    c = FakeChain(head=1000)
    c.base.pools = {pool_id(i): FakePool(pool_id(i), f"p{i}", address(100 + i), total_stake=i) for i in range(n)}
    return c


def reader_for(chain: FakeChain, **over):  # noqa: ANN001, ANN201
    return make_reader(chain, make_settings(DB, **over))


@pytest.mark.parametrize(
    "error,kind",
    [
        ({"code": -32011, "message": "Too many requests"}, "rate_limited"),
        ({"code": -32000, "message": "header not found"}, "header_not_found"),
        ({"code": -32000, "message": "unknown block"}, "header_not_found"),
        ({"code": 3, "message": "execution reverted", "data": "0x"}, "reverted"),
        ({"code": -32602, "message": "invalid params"}, "rpc_error"),
        ("garbage", "rpc_error"),
    ],
)
def test_classify_error(error, kind) -> None:  # noqa: ANN001
    assert classify_error(error).kind == kind


async def test_http_429_retries_then_succeeds() -> None:
    c = chain_with_pools()
    c.faults.http429 = 2
    r = reader_for(c)
    res = await r.chain_id()
    assert res == Ok(1672, 0)
    assert r.rpc.stats.rate_limited == 2


async def test_persistent_rate_limit_is_unavailable_not_zero() -> None:
    c = chain_with_pools()
    c.faults.rpc_32011 = 100
    r = reader_for(c)
    batch = await r.read_many([r.call("totalStake"), r.call("currentEpoch")], 900)
    assert all(isinstance(x, Unavailable) and x.kind == "rate_limited" for x in batch.results)


async def test_timeouts_classified() -> None:
    c = chain_with_pools()
    c.faults.timeouts = 10
    r = reader_for(c)
    res = await r.chain_id()
    assert isinstance(res, Unavailable) and res.kind == "timeout"


async def test_transport_failure_opens_breaker() -> None:
    c = chain_with_pools()
    c.faults.blocked = True
    r = reader_for(c, breaker_failure_threshold=2)
    for _ in range(2):
        res = await r.chain_id()
        assert isinstance(res, Unavailable) and res.kind == "transport"
    assert r.rpc.breaker.state == "open"
    c.faults.blocked = False
    res = await r.chain_id()
    assert isinstance(res, Unavailable) and "circuit open" in res.detail


def test_breaker_half_open_and_recovery() -> None:
    t = [0.0]
    b = CircuitBreaker(threshold=2, reset_s=10, clock=lambda: t[0])
    b.failure()
    assert b.state == "closed"
    b.failure()
    assert b.state == "open" and not b.allow()
    t[0] = 11
    assert b.state == "half_open" and b.allow() and not b.allow()
    b.success()
    assert b.state == "closed"


async def test_token_bucket_paces_requests() -> None:
    t = [0.0]
    bucket = TokenBucket(rate=10, capacity=1, clock=lambda: t[0])
    await bucket.acquire()
    import asyncio

    task = asyncio.create_task(bucket.acquire())
    await asyncio.sleep(0)
    assert not task.done()
    t[0] = 0.2
    await asyncio.wait_for(task, 1)


async def test_revert_is_reverted_with_reason() -> None:
    c = chain_with_pools()
    c.faults.revert_keys = {"getValidator"}
    r = reader_for(c)
    pid = pool_id(1)
    batch = await r.read_many([r.call("getValidator", pid), r.call("getCommissionRate", pid)], 900)
    assert isinstance(batch.results[0], Reverted) and batch.results[0].reason == "Pausable: paused"
    assert isinstance(batch.results[1], Ok)


async def test_multicall_failure_falls_back_to_pinned_batch() -> None:
    c = chain_with_pools()
    c.faults.multicall_broken = True
    c.faults.revert_keys = {"paused"}
    r = reader_for(c)
    batch = await r.read_many([r.call("currentEpoch"), r.call("paused")], 900)
    assert batch.used_fallback
    assert batch.results[0] == Ok(100, 900)
    assert isinstance(batch.results[1], Reverted)
    assert batch.implementation == NEW_IMPL


async def test_chunks_include_impl_read_each() -> None:
    c = chain_with_pools(1)
    r = reader_for(c, multicall_max_calls=10)
    c.requests.clear()
    calls = [r.call("currentEpoch") for _ in range(25)]
    batch = await r.read_many(calls, 900)
    assert len(batch.results) == 25 and all(x == Ok(100, 900) for x in batch.results)
    assert c.requests.count("eth_call") == 3  # 9 user calls + getImplAddress per chunk


async def test_unknown_block_retries_once_lower() -> None:
    c = chain_with_pools()
    c.faults.unknown_block_above = 890
    r = reader_for(c, confirmation_lag_blocks=30)
    batch = await r.read_many([r.call("currentEpoch")], 900)
    assert batch.block == 870 and batch.results[0] == Ok(100, 870)
    c.faults.unknown_block_above = 800
    batch = await r.read_many([r.call("currentEpoch")], 900)
    assert isinstance(batch.results[0], Unavailable) and batch.results[0].kind == "header_not_found"


@pytest.mark.parametrize("skew,expected", [(10, 995), (-10, 985), (0, 995)])
async def test_pinned_block_uses_min_of_head_and_finalized(skew: int, expected: int) -> None:
    c = chain_with_pools()
    c.faults.finalized_skew = skew
    r = reader_for(c, confirmation_lag_blocks=5)
    res = await r.pinned_block()
    assert isinstance(res, Ok) and res.value.number == expected


async def test_implementation_change_between_chunks_closes_reads() -> None:
    c = chain_with_pools()
    c.impl_schedule = [(0, OLD_IMPL), (950, NEW_IMPL)]
    r = reader_for(c)
    ok = await r.read_many([r.call("currentEpoch")], 900, expected_impl=OLD_IMPL)
    assert not ok.impl_changed and ok.results[0] == Ok(100, 900)
    changed = await r.read_many([r.call("currentEpoch")], 960, expected_impl=OLD_IMPL)
    assert changed.impl_changed and changed.implementation == NEW_IMPL
    assert isinstance(changed.results[0], Unavailable) and changed.results[0].kind == "gate_closed"


async def test_strict_decoding_rejects_bad_lengths() -> None:
    from pharos_chain.abi import StrictDecodeError

    r = reader_for(chain_with_pools())
    fn = r.manifest.fn("currentEpoch")
    good = (5).to_bytes(32, "big")
    assert fn.decode(good) == 5
    for bad in (good[:31], good + b"\x00", b""):
        with pytest.raises(StrictDecodeError):
            fn.decode(bad)
    with pytest.raises(StrictDecodeError):
        r.manifest.fn("paused").decode((2).to_bytes(32, "big"))
