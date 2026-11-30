"""Spike S1: measure the sustainable request rate of the public RPC (short, throttled, read-only).

Usage: PYTHONPATH=src python scripts/spike_rpc_budget.py [--rpc URL] [--phase-s 15]

Each method is stepped up through a few target rates. A step is "sustainable" when fewer than 2% of
requests are rate limited (HTTP 429 / -32011). Escalation for a method stops at the first unsustainable step.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from eth_abi import encode as abi_encode

from pharos_chain.abi import AGGREGATE3, load_abi
from pharos_chain.manifest import Manifest
from pharos_common.settings import PINNED_ABI_SHA256

ROOT = Path(__file__).resolve().parents[1]
PROXY = "0x4100000000000000000000000000000000000000"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"


@dataclass
class Step:
    method: str
    rate: float
    sent: int = 0
    ok: int = 0
    limited: int = 0
    errors: int = 0
    latencies: list[float] = field(default_factory=list)

    @property
    def sustainable(self) -> bool:
        return self.sent > 0 and self.limited / self.sent < 0.02 and self.errors / self.sent < 0.05

    def summary(self) -> dict:
        lat = sorted(self.latencies)
        return {
            "method": self.method, "target_rps": self.rate, "sent": self.sent, "ok": self.ok, "rate_limited": self.limited,
            "errors": self.errors, "p50_ms": round(statistics.median(lat) * 1000) if lat else None,
            "p95_ms": round(lat[int(len(lat) * 0.95) - 1] * 1000) if len(lat) >= 20 else None,
            "sustainable": self.sustainable,
        }


async def one(client: httpx.AsyncClient, url: str, payload: dict, step: Step) -> None:
    t0 = time.monotonic()
    step.sent += 1
    try:
        r = await client.post(url, json=payload)
    except httpx.HTTPError:
        step.errors += 1
        return
    step.latencies.append(time.monotonic() - t0)
    if r.status_code == 429:
        step.limited += 1
        return
    try:
        body = r.json()
    except ValueError:
        step.errors += 1
        return
    err = body.get("error") if isinstance(body, dict) else None
    if err:
        if err.get("code") == -32011 or "rate" in str(err.get("message", "")).lower():
            step.limited += 1
        else:
            step.errors += 1
        return
    step.ok += 1


async def run_step(client: httpx.AsyncClient, url: str, step: Step, make_payload, seconds: float) -> Step:  # noqa: ANN001
    interval = 1.0 / step.rate
    tasks = []
    start = time.monotonic()
    i = 0
    while time.monotonic() - start < seconds:
        tasks.append(asyncio.create_task(one(client, url, make_payload(i), step)))
        i += 1
        await asyncio.sleep(max(0.0, start + i * interval - time.monotonic()))
    await asyncio.gather(*tasks)
    return step


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://rpc.pharos.xyz")
    ap.add_argument("--phase-s", type=float, default=15.0)
    ap.add_argument("--pause-s", type=float, default=5.0)
    args = ap.parse_args()
    manifest = Manifest(load_abi(ROOT / "pharos_staking.json", PINNED_ABI_SHA256))
    async with httpx.AsyncClient(timeout=20) as client:
        head = int((await client.post(args.rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})).json()["result"], 16)
        block = head - 30
        pools_raw = (await client.post(args.rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [
            {"to": PROXY, "data": "0x" + manifest.fn("getAllValidators").encode(()).hex()}, hex(block)]})).json()["result"]
        pools = manifest.fn("getAllValidators").decode(bytes.fromhex(pools_raw[2:]))
        epoch_data = "0x" + manifest.fn("currentEpoch").encode(()).hex()
        impl_cd = manifest.fn("getImplAddress").encode(())

        def eth_call(i: int) -> dict:
            return {"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": PROXY, "data": epoch_data}, hex(block)]}

        def multicall(i: int) -> dict:
            calls = [(PROXY, True, impl_cd)] + [
                (PROXY, True, manifest.fn("getValidator").encode((pools[(i + k) % len(pools)],))) for k in range(49)]
            data = AGGREGATE3.selector + abi_encode(["(address,bool,bytes)[]"], [calls])
            return {"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": MULTICALL3, "data": "0x" + data.hex()}, hex(block)]}

        def get_logs(i: int) -> dict:
            to = block - i * 1000
            return {"jsonrpc": "2.0", "id": i, "method": "eth_getLogs",
                    "params": [{"address": PROXY, "fromBlock": hex(to - 999), "toBlock": hex(to)}]}

        plan = [("eth_call", eth_call, [2, 4, 6]), ("multicall_50", multicall, [1, 2, 4]), ("eth_getLogs_1000", get_logs, [0.5, 1, 2])]
        results = []
        best: dict[str, float] = {}
        for name, fn, rates in plan:
            for rate in rates:
                step = await run_step(client, args.rpc, Step(name, rate), fn, args.phase_s)
                results.append(step.summary())
                print(json.dumps(step.summary()))
                await asyncio.sleep(args.pause_s)
                if not step.sustainable:
                    break
                best[name] = rate

    poll_s, recon_s, n_pools, tracked_wallets, pools_per_wallet = 15, 300, len(pools), 10, 3
    per_chunk = 49
    head_poll = 3 / poll_s  # latest+finalized batch (2) + pinned header (1)
    log_poll = 3 / poll_s  # eth_getLogs + window header + cursor hash check
    pool_chunks = -(-n_pools * 11 // per_chunk) + 1 + 2  # pool reads, owner rewards, global
    pos_chunks = tracked_wallets * (1 + 1)
    recon = (pool_chunks + pos_chunks) / recon_s
    disc_calls = 3 + n_pools * 4
    discovery = 10 * (3 + -(-disc_calls // per_chunk) + 2) / 60
    need = head_poll + log_poll + recon + discovery
    sustained = min(best.get("eth_call", 0), best.get("multicall_50", 0)) if best else 0
    verdict = {
        "pools": n_pools,
        "steady_state_need_rps": round(need, 2),
        "breakdown_rps": {"head_poll": round(head_poll, 3), "log_poll": round(log_poll, 3),
                          "reconciliation_5min": round(recon, 3), "discoveries_10_per_min": round(discovery, 3)},
        "sustained_budget_rps_measured_lower_bound": sustained,
        "getlogs_sustained_rps_lower_bound": best.get("eth_getLogs_1000", 0),
        "rule_2x_triggers_provider_decision": sustained < 2 * need,
        "note": "lower bound: escalation stops at the highest rate tested; multicall counted as one request",
    }
    print(json.dumps(verdict, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
