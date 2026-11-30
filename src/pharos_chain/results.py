from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")

UNAVAILABLE_KINDS = (
    "rate_limited",
    "timeout",
    "transport",
    "header_not_found",
    "decode_error",
    "gate_closed",
)


@dataclass(frozen=True, slots=True)
class Ok(Generic[T]):
    value: T
    block: int

    @property
    def ok(self) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class Reverted:
    reason: str
    block: int

    @property
    def ok(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class Unavailable:
    kind: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.kind not in UNAVAILABLE_KINDS:
            raise ValueError(f"unknown unavailable kind {self.kind!r}")

    @property
    def ok(self) -> bool:
        return False


Result = Ok[Any] | Reverted | Unavailable


def status_of(result: Result) -> str:
    if isinstance(result, Ok):
        return "ok"
    if isinstance(result, Reverted):
        return "reverted"
    return "unavailable"


def value_or_none(result: Result) -> Any:
    return result.value if isinstance(result, Ok) else None
