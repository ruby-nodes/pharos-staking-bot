"""Spike S2: compare wallet discovery sources S1-S5 over the participant index (throttled, read-only).

Usage: PYTHONPATH=src python scripts/spike_discovery_coverage.py [--rpc URL] [--rate 2.5] [--event-windows 20]

Addresses come from getPoolDelegators over all pools plus position events in the last N log windows.
For each address all sources run at one pinned block and every candidate position is read and classified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path

from eth_utils import to_checksum_address

from pharos_chain.abi import load_abi
from pharos_chain.discovery import SourceOutcome, discover
from pharos_chain.events import decode_log
from pharos_chain.manifest import Manifest
from pharos_chain.reader import ChainReader
from pharos_chain.results import Ok
from pharos_chain.rpc import RpcClient
from pharos_common.settings import PINNED_ABI_SHA256

ROOT = Path(__file__).resolve().parents[1]
PROXY = "0x4100000000000000000000000000000000000000"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
POSITION_EVENTS = {"StakeDelegated", "StakeUndelegated", "RewardClaimed", "RewardsCompounded", "RewardsCompoundedByOperator",
                   "DelegatorWithdrawClaimed", "WithdrawalQueuedV5", "WithdrawalClaimedV5"}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://rpc.pharos.xyz")
    ap.add_argument("--rate", type=float, default=2.5)
    ap.add_argument("--event-windows", type=int, default=20)
    ap.add_argument("--limit", type=int, default=0, help="only the first N addresses (0 = all)")
    args = ap.parse_args()
    bundle = load_abi(ROOT / "pharos_staking.json", PINNED_ABI_SHA256)
    rpc = RpcClient(args.rpc, rate_per_s=args.rate, max_concurrency=1, max_retries=5, backoff_base_s=2.0)
    reader = ChainReader(rpc, Manifest(bundle), staking_proxy=PROXY, multicall3=MULTICALL3, max_calls=50, lag=30)
    try:
        pinned = (await reader.pinned_block()).value
        block = pinned.number
        g = await reader.read_many([reader.call("getAllValidators")], block)
        impl = g.implementation
        pools = list(g.results[0].value)
        lists = await reader.read_many([reader.call("getPoolDelegators", p) for p in pools], block, impl)
        index: dict[str, set[bytes]] = {}
        for pid, res in zip(pools, lists.results):
            for a in res.value if isinstance(res, Ok) else ():
                index.setdefault(a, set()).add(pid)
        owners = await reader.read_many([reader.call("getValidator", p) for p in pools], block, impl)
        owner_pools: dict[str, set[bytes]] = {}
        for pid, res in zip(pools, owners.results):
            if isinstance(res, Ok):
                owner_pools.setdefault(res.value.owner, set()).add(pid)
        event_addrs: set[str] = set()
        to = block
        for _ in range(args.event_windows):
            res = await reader.get_logs(to - 999, to)
            if isinstance(res, Ok):
                for raw in res.value:
                    ev = decode_log(bundle, raw)
                    if ev.name in POSITION_EVENTS:
                        who = ev.args.get("delegator") or ev.args.get("user")
                        if who:
                            a = to_checksum_address(who)
                            event_addrs.add(a)
                            index.setdefault(a, set()).add(ev.args["poolId"])
            to -= 1000
        addrs = sorted(set(index) | set(owner_pools))
        if args.limit:
            addrs = addrs[: args.limit]
        print(json.dumps({"block": block, "pools": len(pools), "addresses": len(addrs), "from_events_only":
                          len(event_addrs - set().union(*[set(r.value) for r in lists.results if isinstance(r, Ok)]))}))

        totals: Counter[str] = Counter()
        only_s5: list[dict] = []
        missed: dict[str, int] = Counter()
        failures: Counter[str] = Counter()
        for n, a in enumerate(addrs, 1):
            s4 = SourceOutcome("ok", index.get(a, set()) | owner_pools.get(a, set()))
            r = await discover(reader, a, block, impl, pools, s4, set(), owner_pools.get(a, set()))
            for k, s in r.sources.items():
                if s.status != "ok":
                    failures[k] += 1
            found = r.found
            for pid, cls in found.items():
                totals[cls] += 1
                srcs = {k for k, s in r.sources.items() if pid in s.pools}
                for k in ("s1", "s2", "s3", "s4", "s5"):
                    if k not in srcs:
                        missed[f"{k}_missed_{cls}"] += 1
                if srcs & {"s1", "s2", "s3", "s4"} == set():
                    only_s5.append({"address": a, "pool": "0x" + pid.hex(), "classification": cls})
            if n % 20 == 0:
                print(json.dumps({"progress": n, "requests": rpc.stats.requests, "rate_limited": rpc.stats.rate_limited}))
        print(json.dumps({
            "block": block,
            "addresses_checked": len(addrs),
            "non_empty_positions_by_class": dict(totals),
            "positions_missed_by_source": dict(sorted(missed.items())),
            "positions_found_only_by_s5_probe": only_s5,
            "source_failures": dict(failures),
            "s5_mandatory": bool(only_s5),
            "requests": rpc.stats.requests,
            "rate_limited": rpc.stats.rate_limited,
        }, indent=1))
    finally:
        await rpc.aclose()


if __name__ == "__main__":
    asyncio.run(main())
