from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import keccak


class AbiError(Exception):
    pass


class AbiHashMismatch(AbiError):
    pass


class StrictDecodeError(Exception):
    pass


def canonical_type(param: dict[str, Any]) -> str:
    t = param["type"]
    if t.startswith("tuple"):
        inner = ",".join(canonical_type(c) for c in param.get("components", []))
        return f"({inner}){t[5:]}"
    return t


@dataclass(frozen=True)
class AbiFunction:
    name: str
    signature: str
    selector: bytes
    input_types: tuple[str, ...]
    output_types: tuple[str, ...]
    state_mutability: str


@dataclass(frozen=True)
class AbiEvent:
    name: str
    signature: str
    topic0: bytes
    indexed: tuple[tuple[str, str], ...]
    data: tuple[tuple[str, str], ...]
    anonymous: bool = False


@dataclass
class AbiBundle:
    sha256: str
    functions: dict[str, AbiFunction] = field(default_factory=dict)
    functions_by_name: dict[str, list[AbiFunction]] = field(default_factory=dict)
    events_by_topic: dict[bytes, AbiEvent] = field(default_factory=dict)
    events_by_name: dict[str, AbiEvent] = field(default_factory=dict)
    errors_by_selector: dict[bytes, tuple[str, tuple[str, ...]]] = field(default_factory=dict)

    def function(self, signature: str) -> AbiFunction:
        try:
            return self.functions[signature]
        except KeyError:
            raise AbiError(f"function {signature} not in ABI") from None

    def event(self, name: str) -> AbiEvent:
        try:
            return self.events_by_name[name]
        except KeyError:
            raise AbiError(f"event {name} not in ABI") from None


def _function(entry: dict[str, Any]) -> AbiFunction:
    inputs = tuple(canonical_type(p) for p in entry.get("inputs", []))
    sig = f"{entry['name']}({','.join(inputs)})"
    return AbiFunction(
        name=entry["name"],
        signature=sig,
        selector=keccak(text=sig)[:4],
        input_types=inputs,
        output_types=tuple(canonical_type(p) for p in entry.get("outputs", [])),
        state_mutability=entry.get("stateMutability", ""),
    )


def build_bundle(entries: list[dict[str, Any]], sha256: str = "") -> AbiBundle:
    bundle = AbiBundle(sha256=sha256)
    for entry in entries:
        kind = entry.get("type")
        if kind == "function":
            fn = _function(entry)
            bundle.functions[fn.signature] = fn
            bundle.functions_by_name.setdefault(fn.name, []).append(fn)
        elif kind == "event":
            params = entry.get("inputs", [])
            types = [canonical_type(p) for p in params]
            sig = f"{entry['name']}({','.join(types)})"
            ev = AbiEvent(
                name=entry["name"],
                signature=sig,
                topic0=keccak(text=sig),
                indexed=tuple((p["name"], canonical_type(p)) for p in params if p.get("indexed")),
                data=tuple((p["name"], canonical_type(p)) for p in params if not p.get("indexed")),
                anonymous=bool(entry.get("anonymous")),
            )
            bundle.events_by_topic[ev.topic0] = ev
            bundle.events_by_name[ev.name] = ev
        elif kind == "error":
            types = tuple(canonical_type(p) for p in entry.get("inputs", []))
            sig = f"{entry['name']}({','.join(types)})"
            bundle.errors_by_selector[keccak(text=sig)[:4]] = (entry["name"], types)
    return bundle


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_abi(path: Path, expected_sha256: str) -> AbiBundle:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256.lower():
        raise AbiHashMismatch(f"ABI {path} has SHA-256 {digest}, expected {expected_sha256}")
    entries = json.loads(raw)
    if not isinstance(entries, list):
        raise AbiError("ABI file must contain a JSON list")
    return build_bundle(entries, digest)


CHAIN_CONFIG_FRAGMENT: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "getConfig",
        "stateMutability": "view",
        "inputs": [{"name": "key", "type": "string"}],
        "outputs": [{"name": "", "type": "string"}],
    }
]

MULTICALL3_FRAGMENT: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "aggregate3",
        "stateMutability": "payable",
        "inputs": [
            {
                "name": "calls",
                "type": "tuple[]",
                "components": [
                    {"name": "target", "type": "address"},
                    {"name": "allowFailure", "type": "bool"},
                    {"name": "callData", "type": "bytes"},
                ],
            }
        ],
        "outputs": [
            {
                "name": "returnData",
                "type": "tuple[]",
                "components": [
                    {"name": "success", "type": "bool"},
                    {"name": "returnData", "type": "bytes"},
                ],
            }
        ],
    }
]

CHAIN_CONFIG = build_bundle(CHAIN_CONFIG_FRAGMENT)
MULTICALL3 = build_bundle(MULTICALL3_FRAGMENT)
AGGREGATE3 = MULTICALL3.function("aggregate3((address,bool,bytes)[])")


def decode_strict(types: tuple[str, ...] | list[str], data: bytes) -> tuple[Any, ...]:
    """Decode ABI data and require that it is exactly the canonical encoding."""
    try:
        values = abi_decode(list(types), data)
    except Exception as exc:
        raise StrictDecodeError(f"cannot decode {types}: {exc}") from None
    try:
        canonical = abi_encode(list(types), values)
    except Exception as exc:
        raise StrictDecodeError(f"cannot re-encode {types}: {exc}") from None
    if canonical != data:
        raise StrictDecodeError(f"non-canonical encoding for {types} ({len(data)} bytes)")
    return tuple(values)


ERROR_STRING_SELECTOR = bytes.fromhex("08c379a0")
PANIC_SELECTOR = bytes.fromhex("4e487b71")


def decode_revert(data: bytes, bundle: AbiBundle | None = None) -> str:
    if not data:
        return "reverted without reason"
    sel, body = data[:4], data[4:]
    try:
        if sel == ERROR_STRING_SELECTOR:
            return str(abi_decode(["string"], body)[0])
        if sel == PANIC_SELECTOR:
            return f"panic 0x{abi_decode(['uint256'], body)[0]:x}"
        if bundle is not None and sel in bundle.errors_by_selector:
            name, types = bundle.errors_by_selector[sel]
            args = abi_decode(list(types), body)
            return f"{name}({', '.join(str(a) for a in args)})"
    except Exception:
        pass
    return f"revert data 0x{data[:36].hex()}"
