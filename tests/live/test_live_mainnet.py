"""Opt-in live tests against Pharos mainnet (pytest --run-live). Throttled to about 2 requests per second."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import to_checksum_address

from pharos_bot import views
from pharos_bot.render import fmt_rate, fmt_wei, short_hex, to_plain
from pharos_bot.service import BotService
from pharos_chain.conformance import probe_implementation
from pharos_chain.factory import build_reader
from pharos_chain.reader import ChainReader
from pharos_chain.results import Ok
from pharos_chain.rpc import RpcOk
from pharos_common.settings import APPROVED_IMPLEMENTATION_SEED, Settings
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import Worker

pytestmark = pytest.mark.live
RPC = "https://rpc.pharos.xyz"
FIX = Path(__file__).resolve().parents[1] / "fixtures"
UID = 4242


def live_settings(db_url: str = "postgresql+asyncpg://unused/unused", **over: Any) -> Settings:
    base = dict(database_url=db_url, rpc_urls=RPC, rpc_rate_per_s=2, rpc_max_concurrency=1, rpc_max_retries=5,
                lookback_max_windows=18, discovery_cooldown_s=0, refresh_cooldown_s=0)
    base.update(over)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


async def direct(reader: ChainReader, signature: str, args: tuple, block: int, to: str | None = None) -> tuple:
    """Plain eth_call (no Multicall3, no manifest converters) decoded straight from the team ABI."""
    fn = reader.bundle.functions.get(signature)
    if fn is None:
        from pharos_chain.abi import CHAIN_CONFIG

        fn = CHAIN_CONFIG.function(signature)
    data = fn.selector + abi_encode(list(fn.input_types), list(args))
    out = await reader.rpc.request("eth_call", [{"to": to or reader.staking_proxy, "data": "0x" + data.hex()}, hex(block)])
    assert isinstance(out, RpcOk), out
    return tuple(abi_decode(list(fn.output_types), bytes.fromhex(out.result[2:])))


async def test_live_conformance_current_implementation() -> None:
    s = live_settings()
    reader = build_reader(s, "worker")
    try:
        assert (await reader.chain_id()).value == 1672
        assert reader.bundle.sha256 == s.abi_sha256
        pinned = await reader.pinned_block()
        assert isinstance(pinned, Ok)
        impl = (await reader.read_many([], pinned.value.number)).implementation
        assert impl == to_checksum_address(APPROVED_IMPLEMENTATION_SEED)
        report = await probe_implementation(reader, impl, pinned.value.number)
        print(json.dumps(report.to_json(), indent=1))
        assert report.verdict == "structurally_ok"
        assert report.missing_selectors == [] and report.missing_topics == []
        assert set(report.noncritical_missing) == {"OwnerNominated", "OwnershipTransferred", "StakeCancelled"}
    finally:
        await reader.rpc.aclose()


def sections(text: str, pools: list[bytes]) -> dict[bytes, str]:
    out: dict[bytes, str] = {}
    lines = text.split("\n")
    for pid in pools:
        head = short_hex(pid)
        idx = next((i for i, ln in enumerate(lines) if ln.startswith(head)), None)
        if idx is None:
            continue
        body = [lines[idx]]
        for ln in lines[idx + 1 :]:
            if not ln.startswith("  "):
                break
            body.append(ln)
        out[pid] = "\n".join(body)
    return out


async def expected_position(reader: ChainReader, pid: bytes, who: str, block: int, epoch: int) -> dict[str, Any]:
    d = (await direct(reader, "getDelegator(bytes32,address)", (pid, who), block))[0]
    pend_amount, act_epoch, can = await direct(reader, "getPendingStakeInfo(bytes32,address)", (pid, who), block)
    (reward,) = await direct(reader, "getDelegatorReward(bytes32,address)", (pid, who), block)
    (ids,) = await direct(reader, "getActiveWithdrawalRequestIdsV5(bytes32,address)", (pid, who), block)
    reqs = {}
    for rid in ids:
        reqs[rid] = await direct(reader, "getWithdrawalRequestV5(bytes32,address,uint256)", (pid, who, rid), block)
    stake = d[1]
    return {"effective": stake + (pend_amount if can else 0), "pending": 0 if can else pend_amount,
            "activation": act_epoch, "reward": reward, "reqs": reqs, "stake": stake, "epoch": epoch}


async def test_live_displayed_fields_equal_direct_reads(db_url: str) -> None:
    s = live_settings(db_url)
    engine = make_engine(db_url)
    reader = build_reader(s, "worker")
    worker = Worker(engine, reader, s)
    bot_reader = build_reader(s, "bot")
    svc = BotService(make_engine(db_url), bot_reader, s)
    try:
        await worker.gate.startup()
        pinned = await worker._pinned()
        assert pinned is not None
        B = pinned.number
        assert await worker.ensure_baseline(pinned)
        await worker.heartbeat("ok")
        ctx = await svc.context()
        assert ctx.gate_open and not ctx.stale
        (scale,) = await direct(reader, "COMMISSION_SCALE()", (), B)
        (epoch,) = await direct(reader, "currentEpoch()", (), B)
        (all_pools,) = await direct(reader, "getAllValidators()", (), B)

        # ---- five sampled pools: validator view from the DB snapshot vs direct reads at B
        rows = {r["pool_id"]: r for r in await svc.list_validators()}
        sample = [all_pools[i] for i in sorted({0, 1, len(all_pools) // 2, len(all_pools) - 2, len(all_pools) - 1})]
        assert len(sample) >= 5
        owners: dict[bytes, str] = {}
        delegators: dict[bytes, tuple] = {}
        checked = 0
        for pid in sample:
            row = rows[pid]
            assert row["as_of_block"] == B
            text = to_plain(views.validator_view(row, row["ref"], ctx))
            v = (await direct(reader, "getValidator(bytes32)", (pid,), B))[0]
            flags = {}
            for name in ("isValidatorPendingExit", "isValidatorActive", "isValidatorPendingAdd", "isValidatorBootstrapping",
                         "isValidatorPendingUpdate"):
                flags[name] = (await direct(reader, f"{name}(bytes32)", (pid,), B))[0]
            status = next((st for fn, st in (("isValidatorPendingExit", "pending exit"), ("isValidatorActive", "active"),
                                             ("isValidatorPendingAdd", "pending add"),
                                             ("isValidatorBootstrapping", "bootstrapping")) if flags[fn]), "inactive")
            (rate,) = await direct(reader, "getCommissionRate(bytes32)", (pid,), B)
            new_rate, eff_epoch = await direct(reader, "pendingCommissionRates(bytes32)", (pid,), B)
            (enabled,) = await direct(reader, "delegationEnabledMapping(bytes32)", (pid,), B)
            (count,) = await direct(reader, "delegatorCounts(bytes32)", (pid,), B)
            (listed,) = await direct(reader, "getPoolDelegators(bytes32)", (pid,), B)
            owner = to_checksum_address(v[9])
            (owner_reward,) = await direct(reader, "getDelegatorReward(bytes32,address)", (pid, owner), B)
            owners[pid] = owner
            delegators[pid] = tuple(to_checksum_address(a) for a in listed)
            expected = [
                f"as of block {B:,}",
                f"Pool ID: 0x{pid.hex()}",
                f"Status (contract): {status}",
                f"Total stake: {fmt_wei(v[8])}",
                f"Stake snapshot: {fmt_wei(v[10])}",
                f"Commission: {fmt_rate(rate, scale)}",
                (f"Pending commission change: {fmt_rate(new_rate, scale)} from epoch {eff_epoch}" if eff_epoch > 0
                 else "Pending commission change: none"),
                f"Delegation: {'enabled' if enabled else 'disabled'}",
                f"Delegators: {count} (contract count), {len(listed)} listed",
                f"Owner: {owner}",
                f"Owner unclaimed rewards (commission + self-stake): {fmt_wei(owner_reward)}",
                f"Pending update: {'yes' if flags['isValidatorPendingUpdate'] else 'no'}",
                f"Pending withdraw stake: {fmt_wei(v[11])}",
            ]
            for line in expected:
                assert line in text, (line, text)
            assert v[0][:20] in text  # description (escaped, truncated)
            assert row["total_stake"] == v[8] and row["owner_reward"] == owner_reward and row["commission_rate"] == rate
            checked += 1
        assert checked >= 5

        # ---- three wallets: V5-only (request ID 0), validator owner, regular delegator
        fx = json.loads((FIX / "v5_only_wallet.json").read_text())
        v5_wallet = to_checksum_address(fx["address"])
        v5_pool = bytes.fromhex(fx["pool"][2:])
        owner_wallet = owners[sample[0]]
        regular = None
        for pid in sample:
            for a in delegators[pid]:
                if a not in owners.values():
                    d = (await direct(reader, "getDelegator(bytes32,address)", (pid, a), B))[0]
                    if d[1] > 0:
                        regular = a
                        break
            if regular:
                break
        assert regular is not None
        await svc.ensure_user(UID)
        for wallet in (v5_wallet, owner_wallet, regular):
            ab = addr_bytes(wallet)
            await svc.add_wallet(UID, ab, None)
            res = await svc.run_discovery(UID, ab, at=pinned)
            assert isinstance(res, tuple), res
            result, _ = res
            assert result.block == B and result.all_ok, {k: v.status for k, v in result.sources.items()}
            disc_text = to_plain(views.discovery_view(result, res[1], ctx, {}))
            assert "complete" not in disc_text.lower() and f"Sources checked at block {B:,}" in disc_text
            wr, bt = await svc.read_wallet(UID, ab, at=pinned)
            assert wr is not None and not isinstance(wr, type(None)) and wr.block == B
            text = to_plain(views.positions_view(wallet, None, wr, bt, ctx, {}, await svc.last_discovery(ab)))
            (legacy,) = await direct(reader, "getUserPendingUndelegations(address)", (wallet,), B)
            shown = [p.pool_id for p in wr.positions.values() if p.classification() != "empty"]
            secs = sections(text, shown)
            assert set(secs) == set(shown)
            for pid in shown:
                exp = await expected_position(reader, pid, wallet, B, epoch)
                sec = secs[pid]
                assert f"Effective stake: {fmt_wei(exp['effective'])}" in sec, (wallet, sec)
                assert f"{fmt_wei(exp['reward'])}" in sec.split("Unclaimed rewards")[1].split("\n")[0]
                if exp["pending"]:
                    assert f"Pending stake (not yet effective): {fmt_wei(exp['pending'])}, activation epoch {exp['activation']}" in sec
                for rid, (amount, _p, _r, unlock, exists) in exp["reqs"].items():
                    claim = "claimable" if exists and epoch >= unlock else f"locked until epoch {unlock}"
                    assert f"V5 request #{rid}: {fmt_wei(amount)}, unlock epoch {unlock} — {claim}" in sec, sec
                for e in legacy:
                    if e[1] == pid and not e[5]:
                        assert f"{fmt_wei(e[2])}, unlock epoch {e[3]}" in sec
            if wallet == v5_wallet:
                assert v5_pool in shown, "V5-only pool must be discovered"
                pos = wr.positions[v5_pool]
                assert pos.classification() == "withdrawal_only"
                assert 0 in [r.request_id for r in pos.v5_requests]
                assert "V5 request #0:" in secs[v5_pool]
            if wallet == owner_wallet:
                assert wr.positions[sample[0]].is_owner
                assert "Unclaimed rewards (owner: commission + self-stake)" in secs[sample[0]]
        print("live check at block", B, "pools", [p.hex()[:10] for p in sample], "wallets", v5_wallet, owner_wallet, regular,
              "requests", reader.rpc.stats.requests + bot_reader.rpc.stats.requests)
    finally:
        await reader.rpc.aclose()
        await bot_reader.rpc.aclose()
        await engine.dispose()
        await svc.engine.dispose()
