from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from eth_abi import encode as abi_encode
from eth_utils import to_checksum_address

from .abi import AGGREGATE3, AbiBundle, StrictDecodeError, decode_revert, decode_strict
from .manifest import BoundFunction, Manifest
from .results import Ok, Result, Reverted, Unavailable
from .rpc import RpcClient, RpcFail, RpcOk, RpcOutcome

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Call:
    fn: BoundFunction
    args: tuple[Any, ...] = ()
    target: str | None = None

    def calldata(self) -> bytes:
        return self.fn.encode(self.args)


@dataclass(frozen=True)
class BlockHeader:
    number: int
    hash: bytes
    parent_hash: bytes
    timestamp: int


@dataclass
class ReadBatch:
    block: int
    results: list[Result]
    implementation: str | None = None
    impl_changed: bool = False
    used_fallback: bool = False
    impls_seen: set[str] = field(default_factory=set)


def _fail_to_unavailable(fail: RpcFail) -> Unavailable:
    kind = fail.kind
    if kind in ("rate_limited", "timeout", "transport", "header_not_found"):
        return Unavailable(kind, fail.message)
    return Unavailable("transport", f"{kind}: {fail.message}")


def _hex_to_bytes(value: Any) -> bytes:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise StrictDecodeError("expected 0x-prefixed hex")
    try:
        return bytes.fromhex(value[2:])
    except ValueError:
        raise StrictDecodeError("invalid hex") from None


def _hex_to_int(value: Any) -> int:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise StrictDecodeError("expected 0x-prefixed quantity")
    return int(value, 16)


def parse_header(raw: Any) -> BlockHeader:
    if not isinstance(raw, dict):
        raise StrictDecodeError("block not found")
    h = _hex_to_bytes(raw.get("hash"))
    ph = _hex_to_bytes(raw.get("parentHash"))
    if len(h) != 32 or len(ph) != 32:
        raise StrictDecodeError("bad block hash length")
    return BlockHeader(_hex_to_int(raw.get("number")), h, ph, _hex_to_int(raw.get("timestamp")))


class ChainReader:
    """Pinned-block reads through Multicall3 aggregate3 with a JSON-RPC batch fallback."""

    def __init__(
        self,
        rpc: RpcClient,
        manifest: Manifest,
        *,
        staking_proxy: str,
        multicall3: str,
        max_calls: int = 50,
        lag: int = 30,
    ) -> None:
        self.rpc = rpc
        self.manifest = manifest
        self.bundle: AbiBundle = manifest.bundle
        self.staking_proxy = to_checksum_address(staking_proxy)
        self.multicall3 = to_checksum_address(multicall3)
        self.max_calls = max(2, max_calls)
        self.lag = lag
        self.chain_config_address: str | None = None

    def call(self, key: str, *args: Any, target: str | None = None) -> Call:
        return Call(self.manifest.fn(key), tuple(args), target)

    def _target(self, call: Call) -> str:
        if call.target:
            return call.target
        if call.fn.spec.target == "chain_config":
            if not self.chain_config_address:
                raise ValueError("ChainConfig address unknown; read cfg() first")
            return self.chain_config_address
        return self.staking_proxy

    async def chain_id(self) -> Result:
        out = await self.rpc.request("eth_chainId", [])
        if isinstance(out, RpcFail):
            return _fail_to_unavailable(out)
        try:
            return Ok(_hex_to_int(out.result), 0)
        except (StrictDecodeError, ValueError) as exc:
            return Unavailable("decode_error", str(exc))

    async def header(self, block: int | str) -> Result:
        tag = hex(block) if isinstance(block, int) else block
        out = await self.rpc.request("eth_getBlockByNumber", [tag, False])
        if isinstance(out, RpcFail):
            return _fail_to_unavailable(out)
        if out.result is None:
            return Unavailable("header_not_found", f"block {tag} not found")
        try:
            h = parse_header(out.result)
            return Ok(h, h.number)
        except (StrictDecodeError, ValueError) as exc:
            return Unavailable("decode_error", str(exc))

    async def heads(self) -> tuple[Result, Result]:
        outs = await self.rpc.batch([("eth_getBlockByNumber", ["latest", False]), ("eth_getBlockByNumber", ["finalized", False])])
        res: list[Result] = []
        for out in outs:
            if isinstance(out, RpcFail):
                res.append(_fail_to_unavailable(out))
                continue
            try:
                h = parse_header(out.result)
                res.append(Ok(h, h.number))
            except (StrictDecodeError, ValueError) as exc:
                res.append(Unavailable("decode_error", str(exc)))
        return res[0], res[1]

    async def pinned_block(self) -> Result:
        """B = min(finalized, head) - lag, returned as Ok(BlockHeader)."""
        latest, finalized = await self.heads()
        if not isinstance(latest, Ok):
            return latest
        if not isinstance(finalized, Ok):
            return finalized
        target = min(latest.value.number, finalized.value.number) - self.lag
        if target < 0:
            return Unavailable("header_not_found", "chain shorter than lag")
        return await self.header(target)

    async def get_logs(self, from_block: int, to_block: int, topics: list[Any] | None = None) -> Result:
        params: dict[str, Any] = {"address": self.staking_proxy, "fromBlock": hex(from_block), "toBlock": hex(to_block)}
        if topics is not None:
            params["topics"] = topics
        out = await self.rpc.request("eth_getLogs", [params])
        if isinstance(out, RpcFail):
            return _fail_to_unavailable(out)
        if not isinstance(out.result, list):
            return Unavailable("decode_error", "eth_getLogs result is not a list")
        return Ok(out.result, to_block)

    async def get_code(self, address: str, block: int) -> Result:
        out = await self.rpc.request("eth_getCode", [to_checksum_address(address), hex(block)])
        if isinstance(out, RpcFail):
            return _fail_to_unavailable(out)
        try:
            return Ok(_hex_to_bytes(out.result), block)
        except StrictDecodeError as exc:
            return Unavailable("decode_error", str(exc))

    async def read_one(self, call: Call, block: int) -> Result:
        out = await self.rpc.request("eth_call", [{"to": self._target(call), "data": "0x" + call.calldata().hex()}, hex(block)])
        return self._eth_call_result(call, out, block)

    def _eth_call_result(self, call: Call, out: RpcOutcome, block: int) -> Result:
        if isinstance(out, RpcFail):
            if out.kind == "reverted":
                data = b""
                if out.data:
                    try:
                        data = _hex_to_bytes(out.data)
                    except StrictDecodeError:
                        data = b""
                return Reverted(decode_revert(data, self.bundle) if data else out.message, block)
            return _fail_to_unavailable(out)
        try:
            return Ok(call.fn.decode(_hex_to_bytes(out.result)), block)
        except StrictDecodeError as exc:
            return Unavailable("decode_error", f"{call.fn.key}: {exc}")

    def _decode_sub(self, call: Call, success: bool, data: bytes, block: int) -> Result:
        if not success:
            return Reverted(decode_revert(data, self.bundle), block)
        try:
            return Ok(call.fn.decode(data), block)
        except StrictDecodeError as exc:
            return Unavailable("decode_error", f"{call.fn.key}: {exc}")

    async def read_many(self, calls: Sequence[Call], block: int, expected_impl: str | None = None) -> ReadBatch:
        batch = await self._read_many_at(calls, block, expected_impl)
        if any(isinstance(r, Unavailable) and r.kind == "header_not_found" for r in batch.results) and not batch.impl_changed:
            retry_block = block - self.lag
            log.info("unknown block, retrying lower", extra={"block": block, "retry_block": retry_block})
            batch = await self._read_many_at(calls, retry_block, expected_impl)
        return batch

    async def _read_many_at(self, calls: Sequence[Call], block: int, expected_impl: str | None) -> ReadBatch:
        expected = to_checksum_address(expected_impl) if expected_impl else None
        impl_call = self.call("getImplAddress")
        per_chunk = self.max_calls - 1
        out = ReadBatch(block=block, results=[])
        for start in range(0, len(calls), per_chunk) if calls else [0]:
            chunk = [impl_call, *calls[start : start + per_chunk]]
            if out.impl_changed:
                out.results.extend(Unavailable("gate_closed", "implementation changed") for _ in chunk[1:])
                continue
            results, used_fallback = await self._read_chunk(chunk, block)
            out.used_fallback |= used_fallback
            impl_res = results[0]
            if isinstance(impl_res, Ok):
                impl = to_checksum_address(impl_res.value)
                out.impls_seen.add(impl)
                out.implementation = out.implementation or impl
                if (expected and impl != expected) or (out.implementation != impl):
                    out.impl_changed = True
                    out.implementation = impl
                    out.results.extend(Unavailable("gate_closed", "implementation changed") for _ in chunk[1:])
                    continue
            elif isinstance(impl_res, Unavailable) and expected:
                out.results.extend(impl_res if isinstance(r, Ok) else r for r in results[1:])
                continue
            out.results.extend(results[1:])
        return out

    async def _read_chunk(self, chunk: list[Call], block: int) -> tuple[list[Result], bool]:
        payload = [(self._target(c), True, c.calldata()) for c in chunk]
        data = AGGREGATE3.selector + abi_encode(["(address,bool,bytes)[]"], [payload])
        out = await self.rpc.request("eth_call", [{"to": self.multicall3, "data": "0x" + data.hex()}, hex(block)])
        if isinstance(out, RpcFail) and out.kind != "reverted" and out.kind != "rpc_error":
            fail = _fail_to_unavailable(out)
            return [fail] * len(chunk), False
        if isinstance(out, RpcOk):
            try:
                (rows,) = decode_strict(("(bool,bytes)[]",), _hex_to_bytes(out.result))
                if len(rows) != len(chunk):
                    raise StrictDecodeError("aggregate3 result count mismatch")
                return [self._decode_sub(c, bool(ok), bytes(d), block) for c, (ok, d) in zip(chunk, rows)], False
            except StrictDecodeError as exc:
                log.warning("multicall decode failed, using batch fallback", extra={"detail": str(exc)})
        else:
            log.warning("multicall failed, using batch fallback", extra={"detail": out.message})
        return await self._batch_fallback(chunk, block), True

    async def _batch_fallback(self, chunk: list[Call], block: int) -> list[Result]:
        reqs = [("eth_call", [{"to": self._target(c), "data": "0x" + c.calldata().hex()}, hex(block)]) for c in chunk]
        outs = await self.rpc.batch(reqs)
        return [self._eth_call_result(c, o, block) for c, o in zip(chunk, outs)]
