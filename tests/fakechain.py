"""A deterministic fake Pharos JSON-RPC endpoint (served through httpx.MockTransport) with fault injection."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import keccak, to_checksum_address

from pharos_chain.abi import AGGREGATE3, load_abi
from pharos_chain.manifest import Manifest
from pharos_common.settings import PINNED_ABI_SHA256

ROOT = Path(__file__).resolve().parents[1]
PROXY = "0x4100000000000000000000000000000000000000"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
CFG = "0x3100000000000000000000000000000000000000"
OLD_IMPL = "0x9C6791f6dc5BA11a3919D72b496eD059E4f81cF4"
NEW_IMPL = to_checksum_address("0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A")
ZERO = "0x0000000000000000000000000000000000000000"

BUNDLE = load_abi(ROOT / "pharos_staking.json", PINNED_ABI_SHA256)
MANIFEST = Manifest(BUNDLE)


def pool_id(n: int) -> bytes:
    return keccak(text=f"pool-{n}")


def address(n: int) -> str:
    return to_checksum_address(keccak(text=f"addr-{n}")[:20])


@dataclass
class FakePool:
    pool_id: bytes
    description: str
    owner: str
    endpoint: str = "https://node.example"
    total_stake: int = 0
    stake_snapshot: int = 0
    status: int = 1
    active: bool = True
    pending_exit: bool = False
    pending_add: bool = False
    bootstrapping: bool = False
    pending_update: bool = False
    commission: int = 500
    pending_commission: tuple[int, int] = (0, 0)
    delegation_enabled: bool = True
    delegators: list[str] = field(default_factory=list)


@dataclass
class FakePosition:
    principal: int = 0
    stake: int = 0
    rewards: int = 0
    pending_amount: int = 0
    activation_epoch: int = 0
    can_activate: bool = False
    v5: dict[int, tuple[int, int, int, int]] = field(default_factory=dict)  # id -> amount, principal, reward, unlock


@dataclass
class FakeState:
    epoch: int = 100
    paused: bool = False
    epoch_duration_ms: int = 14_400_000
    pools: dict[bytes, FakePool] = field(default_factory=dict)
    positions: dict[tuple[bytes, str], FakePosition] = field(default_factory=dict)
    legacy: dict[str, list[tuple]] = field(default_factory=dict)

    @property
    def total_stake(self) -> int:
        return sum(p.total_stake for p in self.pools.values())


class Revert(Exception):
    pass


@dataclass
class Faults:
    http429: int = 0
    rpc_32011: int = 0
    timeouts: int = 0
    blocked: bool = False
    unknown_block_above: int | None = None
    finalized_skew: int = 0
    multicall_broken: bool = False
    revert_keys: set[str] = field(default_factory=set)
    max_log_range: int = 1000
    hide_logs_once: set[int] = field(default_factory=set)


class FakeChain:
    def __init__(self, head: int = 10_000, base_ts: int = 1_790_000_000) -> None:
        self.head = head
        self.base_ts = base_ts
        self.chain_id = 1672
        self.impl_schedule: list[tuple[int, str]] = [(0, NEW_IMPL)]
        self.code: dict[str, bytes] = {}
        self.logs: list[dict[str, Any]] = []
        self.base = FakeState()
        self.mutations: list[tuple[int, Callable[[FakeState], None]]] = []
        self.faults = Faults()
        self.requests: list[str] = []
        self._cache: dict[int, FakeState] = {}
        self._fns = {f.abi.selector: f for f in MANIFEST.functions.values()}

    # ---------------------------------------------------------------- model

    def mutate(self, block: int, fn: Callable[[FakeState], None]) -> None:
        self.mutations.append((block, fn))
        self.mutations.sort(key=lambda x: x[0])
        self._cache.clear()

    def state_at(self, block: int) -> FakeState:
        if block not in self._cache:
            st = copy.deepcopy(self.base)
            for b, fn in self.mutations:
                if b <= block:
                    fn(st)
            self._cache[block] = st
        return self._cache[block]

    def impl_at(self, block: int) -> str:
        impl = self.impl_schedule[0][1]
        for b, i in self.impl_schedule:
            if b <= block:
                impl = i
        return impl

    def block_hash(self, n: int) -> bytes:
        return keccak(text=f"block-{n}")

    def header(self, n: int) -> dict[str, Any]:
        return {
            "number": hex(n),
            "hash": "0x" + self.block_hash(n).hex(),
            "parentHash": "0x" + self.block_hash(n - 1).hex(),
            "timestamp": hex(self.base_ts + n),
        }

    def add_log(self, name: str, block: int, log_index: int | None = None, emitter: str = PROXY, **args: Any) -> None:
        ev = BUNDLE.event(name)
        if log_index is None:
            log_index = sum(1 for lg in self.logs if int(lg["blockNumber"], 16) == block)
        topics = [ev.topic0]
        for n, t in ev.indexed:
            topics.append(abi_encode([t], [args[n]]))
        data = abi_encode([t for _, t in ev.data], [args[n] for n, _ in ev.data])
        self.logs.append({
            "address": emitter.lower(),
            "blockNumber": hex(block),
            "blockHash": "0x" + self.block_hash(block).hex(),
            "logIndex": hex(log_index),
            "transactionHash": "0x" + keccak(text=f"tx-{block}-{log_index}").hex(),
            "transactionIndex": hex(0),
            "topics": ["0x" + t.hex() for t in topics],
            "data": "0x" + data.hex(),
            "removed": False,
        })
        self.logs.sort(key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))

    # ---------------------------------------------------------------- contract

    def _empty_validator(self, pid: bytes) -> tuple:
        return ("", "", "", "", "", "", 0, b"\x00" * 32, 0, ZERO, 0, 0, 0, ZERO)

    def call_staking(self, key: str, args: tuple, block: int) -> tuple:
        st = self.state_at(block)
        if key in self.faults.revert_keys:
            raise Revert("Pausable: paused")
        if key == "getImplAddress":
            return (self.impl_at(block),)
        if key == "cfg":
            return (CFG,)
        if key == "currentEpoch":
            return (st.epoch,)
        if key == "getBlockchainInfo":
            return (st.epoch, block, st.total_stake)
        if key == "paused":
            return (st.paused,)
        if key == "totalStake":
            return (st.total_stake,)
        if key == "COMMISSION_SCALE":
            return (10_000,)
        if key == "getAllValidators":
            return (list(st.pools),)
        if key == "getConfig":
            if args[0] != "chain.epoch_duration":
                return ("",)
            return (str(st.epoch_duration_ms),)
        if key in ("getUserPendingUndelegations",):
            return (st.legacy.get(args[0], []),)
        if key == "getUserValidators":
            a = args[0]
            items = [(pid, pos) for (pid, who), pos in st.positions.items() if who == a and pos.stake > 0]
            return ([p for p, _ in items], [x.stake for _, x in items], [x.rewards for _, x in items])
        if key == "getUserActiveWithdrawalPoolsV5":
            a, cursor, limit = args
            pools = [pid for (pid, who), pos in st.positions.items() if who == a and pos.v5]
            page = pools[cursor : cursor + limit]
            nxt = cursor + len(page) if cursor + len(page) < len(pools) else 0
            return (page, nxt, len(pools))
        pid = args[0]
        pool = st.pools.get(pid)
        if key == "getValidator":
            if pool is None:
                return (self._empty_validator(pid),)
            return ((pool.description, "pk", "pop", "bls", "blspop", pool.endpoint, pool.status, pool.pool_id,
                     pool.total_stake, pool.owner, pool.stake_snapshot, 0, 0, ZERO),)
        flags = {"isValidatorPendingExit": "pending_exit", "isValidatorActive": "active",
                 "isValidatorPendingAdd": "pending_add", "isValidatorBootstrapping": "bootstrapping",
                 "isValidatorPendingUpdate": "pending_update"}
        if key in flags:
            return (bool(pool and getattr(pool, flags[key])),)
        if key == "getCommissionRate":
            return (pool.commission if pool else 0,)
        if key == "pendingCommissionRates":
            return pool.pending_commission if pool else (0, 0)
        if key == "delegationEnabledMapping":
            return (bool(pool and pool.delegation_enabled),)
        if key == "delegatorCounts":
            return (len(pool.delegators) if pool else 0,)
        if key == "getPoolDelegators":
            return (list(pool.delegators) if pool else [],)
        who = args[1]
        pos = st.positions.get((pid, who), FakePosition())
        if key == "getDelegator":
            return ((pos.principal, pos.stake, 0, pos.rewards, pos.pending_amount, 0, 0, 0, False),)
        if key == "getPendingStakeInfo":
            return (pos.pending_amount, pos.activation_epoch, pos.can_activate)
        if key == "getDelegatorReward":
            return (pos.rewards,)
        if key == "getActiveWithdrawalRequestIdsV5":
            return (sorted(pos.v5),)
        if key == "getWithdrawalRequestV5":
            rid = args[2]
            if rid in pos.v5:
                return (*pos.v5[rid], True)
            return (0, 0, 0, 0, False)
        raise Revert(f"unsupported {key}")

    def eth_call(self, to: str, data: bytes, block: int) -> tuple[bool, bytes]:
        to = to_checksum_address(to)
        if to == to_checksum_address(MULTICALL3):
            if self.faults.multicall_broken:
                return False, bytes.fromhex("08c379a0") + abi_encode(["string"], ["multicall disabled"])
            (calls,) = abi_decode(["(address,bool,bytes)[]"], data[4:])
            out = []
            for target, _allow, cd in calls:
                ok, ret = self.eth_call(target, cd, block)
                out.append((ok, ret))
            return True, abi_encode(["(bool,bytes)[]"], [out])
        fn = self._fns.get(data[:4])
        if fn is None or (to == CFG) != (fn.spec.target == "chain_config"):
            return False, b""
        args = tuple(to_checksum_address(a) if t == "address" else a
                     for t, a in zip(fn.abi.input_types, abi_decode(list(fn.abi.input_types), data[4:])))
        try:
            values = self.call_staking(fn.key, args, block)
        except Revert as exc:
            return False, bytes.fromhex("08c379a0") + abi_encode(["string"], [str(exc)])
        return True, abi_encode(list(fn.spec.outputs), list(values))

    # ---------------------------------------------------------------- JSON-RPC

    def _block_param(self, tag: Any) -> int | None:
        if tag in ("latest", "pending"):
            return self.head
        if tag == "finalized" or tag == "safe":
            return self.head + self.faults.finalized_skew
        return int(tag, 16)

    def _single(self, req: dict[str, Any]) -> dict[str, Any]:
        rid, method, params = req.get("id"), req.get("method"), req.get("params", [])
        self.requests.append(method)

        def ok(result: Any) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": rid, "result": result}

        def err(code: int, msg: str, data: str | None = None) -> dict[str, Any]:
            e: dict[str, Any] = {"code": code, "message": msg}
            if data is not None:
                e["data"] = data
            return {"jsonrpc": "2.0", "id": rid, "error": e}

        if self.faults.rpc_32011 > 0:
            self.faults.rpc_32011 -= 1
            return err(-32011, "rate limit exceeded")
        if method == "eth_chainId":
            return ok(hex(self.chain_id))
        if method == "eth_blockNumber":
            return ok(hex(self.head))
        if method == "eth_getBlockByNumber":
            n = self._block_param(params[0])
            if n is None or n > self.head + max(0, self.faults.finalized_skew) or n < 0:
                return ok(None)
            if self.faults.unknown_block_above is not None and n > self.faults.unknown_block_above:
                return ok(None)
            return ok(self.header(n))
        if method == "eth_getCode":
            code = self.code.get(to_checksum_address(params[0]), b"")
            return ok("0x" + code.hex())
        if method == "eth_call":
            n = self._block_param(params[1])
            if n > self.head or (self.faults.unknown_block_above is not None and n > self.faults.unknown_block_above):
                return err(-32000, "header not found")
            success, ret = self.eth_call(params[0]["to"], bytes.fromhex(params[0]["data"][2:]), n)
            if not success:
                return err(3, "execution reverted", "0x" + ret.hex())
            return ok("0x" + ret.hex())
        if method == "eth_getLogs":
            f = params[0]
            frm, to = int(f["fromBlock"], 16), int(f["toBlock"], 16)
            if to - frm + 1 > self.faults.max_log_range:
                return err(-32005, "block range too large")
            if to > self.head:
                return err(-32000, "unknown block")
            topic0 = (f.get("topics") or [None])[0]
            out = [lg for lg in self.logs
                   if frm <= int(lg["blockNumber"], 16) <= to and lg["address"].lower() == f["address"].lower()
                   and (topic0 is None or lg["topics"][0] == topic0)]
            hidden = {b for b in self.faults.hide_logs_once if frm <= b <= to}
            if hidden:
                self.faults.hide_logs_once -= hidden
                out = [lg for lg in out if int(lg["blockNumber"], 16) not in hidden]
            return ok(out)
        return err(-32601, "method not found")

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.faults.blocked:
            raise httpx.ConnectError("blocked", request=request)
        if self.faults.timeouts > 0:
            self.faults.timeouts -= 1
            raise httpx.ReadTimeout("timeout", request=request)
        if self.faults.http429 > 0:
            self.faults.http429 -= 1
            return httpx.Response(429, json={"jsonrpc": "2.0", "id": None, "error": {"code": -32011, "message": "Too many requests"}})
        payload = json.loads(request.content)
        if isinstance(payload, list):
            return httpx.Response(200, json=[self._single(r) for r in payload])
        return httpx.Response(200, json=self._single(payload))

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def routed_transport(routes: dict[str, FakeChain]) -> httpx.MockTransport:
    """Serve several fake RPC URLs (keyed by host) from one transport, each with its own faults."""

    def handle(request: httpx.Request) -> httpx.Response:
        return routes[request.url.host].handle(request)

    return httpx.MockTransport(handle)
