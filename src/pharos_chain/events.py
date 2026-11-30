from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from eth_utils import to_checksum_address

from .abi import AbiBundle, AbiEvent, StrictDecodeError, decode_strict

UNKNOWN = "unknown"


@dataclass(frozen=True)
class DecodedLog:
    block_number: int
    log_index: int
    tx_hash: bytes
    tx_index: int
    block_hash: bytes
    address: str
    topic0: bytes | None
    topics: tuple[bytes, ...]
    data: bytes
    name: str
    args: dict[str, Any]
    error: str | None = None

    @property
    def key(self) -> tuple[int, int]:
        return (self.block_number, self.log_index)


def _hexb(value: Any, length: int | None = None) -> bytes:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise StrictDecodeError("expected hex")
    out = bytes.fromhex(value[2:])
    if length is not None and len(out) != length:
        raise StrictDecodeError(f"expected {length} bytes")
    return out


def _hexi(value: Any) -> int:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise StrictDecodeError("expected hex quantity")
    return int(value, 16)


def _decode_args(event: AbiEvent, topics: tuple[bytes, ...], data: bytes) -> dict[str, Any]:
    if len(topics) != 1 + len(event.indexed):
        raise StrictDecodeError(f"{event.name}: expected {1 + len(event.indexed)} topics, got {len(topics)}")
    args: dict[str, Any] = {}
    for (name, typ), topic in zip(event.indexed, topics[1:]):
        if typ in ("string", "bytes") or typ.endswith("]") or typ.startswith("("):
            args[name] = topic
        else:
            args[name] = decode_strict((typ,), topic)[0]
    values = decode_strict(tuple(t for _, t in event.data), data)
    for (name, _), value in zip(event.data, values):
        args[name] = value
    return args


def decode_log(bundle: AbiBundle, raw: dict[str, Any]) -> DecodedLog:
    """Decode a raw eth_getLogs entry. Envelope errors raise; unknown or undecodable events get name 'unknown'."""
    topics = tuple(_hexb(t, 32) for t in raw.get("topics") or [])
    data = _hexb(raw.get("data", "0x"))
    base = dict(
        block_number=_hexi(raw.get("blockNumber")),
        log_index=_hexi(raw.get("logIndex")),
        tx_hash=_hexb(raw.get("transactionHash"), 32),
        tx_index=_hexi(raw.get("transactionIndex", "0x0")),
        block_hash=_hexb(raw.get("blockHash"), 32),
        address=to_checksum_address(raw.get("address")),
        topic0=topics[0] if topics else None,
        topics=topics,
        data=data,
    )
    event = bundle.events_by_topic.get(topics[0]) if topics else None
    if event is None:
        return DecodedLog(name=UNKNOWN, args={}, **base)
    try:
        args = _decode_args(event, topics, data)
    except StrictDecodeError as exc:
        return DecodedLog(name=UNKNOWN, args={}, error=f"{event.name}: {exc}", **base)
    return DecodedLog(name=event.name, args=args, **base)


def jsonable(value: Any) -> Any:
    """uint256 and other ints become decimal strings; bytes become 0x-hex."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    return value
