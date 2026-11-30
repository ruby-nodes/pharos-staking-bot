"""Record mainnet fixtures for unit tests (throttled, read-only).

Usage: PYTHONPATH=src python scripts/record_fixtures.py [--rpc URL] [--rate 2]
Writes JSON files to tests/fixtures/.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
from pathlib import Path

from eth_utils import to_checksum_address

from pharos_chain.abi import load_abi
from pharos_chain.manifest import Manifest
from pharos_chain.reader import ChainReader
from pharos_chain.results import Ok
from pharos_chain.rpc import RpcClient, RpcOk
from pharos_common.settings import PINNED_ABI_SHA256

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures"
PROXY = "0x4100000000000000000000000000000000000000"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
UPGRADE_BLOCK = 24_449_559
OLD_IMPL = "0x9C6791f6dc5BA11a3919D72b496eD059E4f81cF4"
NEW_IMPL = "0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A"
EPOCH_BOUNDARIES = {2118: 24_446_337, 2119: 24_460_662}


async def raw_call(reader: ChainReader, key: str, args: tuple, block: int, target: str | None = None) -> dict:
    call = reader.call(key, *args, target=target)
    data = "0x" + call.calldata().hex()
    to = target or reader.staking_proxy
    out = await reader.rpc.request("eth_call", [{"to": to, "data": data}, hex(block)])
    if not isinstance(out, RpcOk):
        raise RuntimeError(f"{key} failed: {out}")
    return {"key": key, "to": to, "args": [a.hex() if isinstance(a, bytes) else a for a in args], "data": data,
            "block": block, "result": out.result}


async def impl_at(reader: ChainReader, block: int) -> str:
    rec = await raw_call(reader, "getImplAddress", (), block)
    return to_checksum_address("0x" + rec["result"][-40:])


def write(name: str, obj: object, compress: bool = False) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, indent=1, sort_keys=True).encode()
    if compress:
        (OUT / (name + ".gz")).write_bytes(gzip.compress(data, mtime=0))
    else:
        (OUT / name).write_bytes(data)
    print("wrote", name, len(data), "bytes")


async def find_v5_only_wallet(reader: ChainReader, block: int) -> dict | None:
    pools_res = await reader.read_many([reader.call("getAllValidators")], block)
    pools = pools_res.results[0].value
    lists = await reader.read_many([reader.call("getPoolDelegators", p) for p in pools], block)
    addrs: list[str] = []
    for r in lists.results:
        if isinstance(r, Ok):
            for a in r.value:
                if a not in addrs:
                    addrs.append(a)
    print("participants", len(addrs))
    calls = []
    for a in addrs:
        calls += [reader.call("getUserValidators", a), reader.call("getUserActiveWithdrawalPoolsV5", a, 0, 100)]
    res = await reader.read_many(calls, block)
    for i, a in enumerate(addrs):
        uv, wp = res.results[2 * i], res.results[2 * i + 1]
        if not (isinstance(uv, Ok) and isinstance(wp, Ok)):
            continue
        only = [p for p in wp.value.pool_ids if p not in uv.value.pool_ids]
        for p in only:
            ids = await reader.read_many([reader.call("getActiveWithdrawalRequestIdsV5", p, a),
                                          reader.call("getDelegator", p, a)], block)
            idv, d = ids.results
            if isinstance(idv, Ok) and 0 in idv.value and isinstance(d, Ok) and d.value.stake == 0:
                return {"address": a, "pool": p, "block": block, "request_ids": list(idv.value)}
    return None


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://rpc.pharos.xyz")
    ap.add_argument("--rate", type=float, default=2.0)
    ap.add_argument("--wallet-block", type=int, default=None)
    args = ap.parse_args()
    bundle = load_abi(ROOT / "pharos_staking.json", PINNED_ABI_SHA256)
    rpc = RpcClient(args.rpc, rate_per_s=args.rate, max_concurrency=1, max_retries=5, backoff_base_s=2.0)
    reader = ChainReader(rpc, Manifest(bundle), staking_proxy=PROXY, multicall3=MULTICALL3, max_calls=50, lag=30)
    try:
        # implementations and their bytecode
        before, after = await impl_at(reader, UPGRADE_BLOCK - 1), await impl_at(reader, UPGRADE_BLOCK)
        codes = {}
        for impl in (OLD_IMPL, NEW_IMPL):
            out = await rpc.request("eth_getCode", [impl, hex(UPGRADE_BLOCK)])
            codes[impl] = out.result
        write("implementations.json", {"block": UPGRADE_BLOCK, "impl_before": before, "impl_after": after, "code": codes},
              compress=True)

        # the Upgraded window: one 1,000-block log window containing the upgrade
        frm = UPGRADE_BLOCK - 500
        to = frm + 999
        logs = await rpc.request("eth_getLogs", [{"address": PROXY, "fromBlock": hex(frm), "toBlock": hex(to)}])
        write("upgrade_window.json", {"from_block": frm, "to_block": to, "upgrade_block": UPGRADE_BLOCK,
                                      "impl_before": before, "impl_after": after, "logs": logs.result})

        # EpochChange boundaries 2118 and 2119, with all proxy logs in those blocks
        epochs = {}
        for ep, blk in EPOCH_BOUNDARIES.items():
            lg = await rpc.request("eth_getLogs", [{"address": PROXY, "fromBlock": hex(blk), "toBlock": hex(blk)}])
            before_ep = await raw_call(reader, "currentEpoch", (), blk - 1)
            at_ep = await raw_call(reader, "currentEpoch", (), blk)
            hdr = await rpc.request("eth_getBlockByNumber", [hex(blk), False])
            epochs[str(ep)] = {"block": blk, "timestamp": hdr.result["timestamp"], "logs": lg.result,
                               "current_epoch_before": before_ep, "current_epoch_at": at_ep}
        write("epoch_changes.json", epochs)

        # a V5-withdrawal-only wallet with request ID 0
        pinned = await reader.pinned_block()
        block = args.wallet_block or pinned.value.number
        found = await find_v5_only_wallet(reader, block)
        if found is None:
            print("no V5-only wallet with request ID 0 at", block)
        else:
            a, p = found["address"], found["pool"]
            recs = [
                await raw_call(reader, "currentEpoch", (), block),
                await raw_call(reader, "getUserValidators", (a,), block),
                await raw_call(reader, "getUserActiveWithdrawalPoolsV5", (a, 0, 100), block),
                await raw_call(reader, "getUserPendingUndelegations", (a,), block),
                await raw_call(reader, "getDelegator", (p, a), block),
                await raw_call(reader, "getPendingStakeInfo", (p, a), block),
                await raw_call(reader, "getDelegatorReward", (p, a), block),
                await raw_call(reader, "getActiveWithdrawalRequestIdsV5", (p, a), block),
            ]
            for rid in found["request_ids"]:
                recs.append(await raw_call(reader, "getWithdrawalRequestV5", (p, a, rid), block))
            write("v5_only_wallet.json", {"address": a, "pool": "0x" + p.hex(), "block": block, "calls": recs})

        # raw pool and global reads for decoder tests
        pools = (await reader.read_many([reader.call("getAllValidators")], block)).results[0].value
        pid = pools[0]
        recs = [await raw_call(reader, k, (), block) for k in ("currentEpoch", "getBlockchainInfo", "paused", "totalStake",
                                                                "COMMISSION_SCALE", "cfg", "getAllValidators", "getImplAddress")]
        for k in ("getValidator", "isValidatorPendingExit", "isValidatorActive", "isValidatorPendingAdd",
                  "isValidatorBootstrapping", "isValidatorPendingUpdate", "getCommissionRate", "pendingCommissionRates",
                  "delegationEnabledMapping", "delegatorCounts", "getPoolDelegators"):
            recs.append(await raw_call(reader, k, (pid,), block))
        cfg = to_checksum_address("0x" + recs[5]["result"][-40:])
        reader.chain_config_address = cfg
        recs.append(await raw_call(reader, "getConfig", ("chain.epoch_duration",), block, target=cfg))
        write("pool_reads.json", {"block": block, "pool": "0x" + pid.hex(), "calls": recs})
        print("rpc stats", rpc.stats)
    finally:
        await rpc.aclose()


if __name__ == "__main__":
    asyncio.run(main())
