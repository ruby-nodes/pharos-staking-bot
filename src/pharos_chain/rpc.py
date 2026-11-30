from __future__ import annotations

import asyncio
import itertools
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

RETRYABLE = frozenset({"rate_limited", "timeout", "transport"})
_HEADER_MARKERS = ("header not found", "unknown block", "block not found", "missing trie node", "no state available")


@dataclass(frozen=True, slots=True)
class RpcOk:
    result: Any


@dataclass(frozen=True, slots=True)
class RpcFail:
    kind: str  # rate_limited | timeout | transport | header_not_found | reverted | rpc_error
    message: str = ""
    code: int | None = None
    data: str | None = None


RpcOutcome = RpcOk | RpcFail


def classify_error(error: Any) -> RpcFail:
    if not isinstance(error, dict):
        return RpcFail("rpc_error", "malformed error object")
    code = error.get("code")
    message = str(error.get("message", ""))[:300]
    data = error.get("data")
    if isinstance(data, dict):
        data = data.get("data")
    lowered = message.lower()
    if code == -32011 or "rate limit" in lowered or "too many requests" in lowered:
        return RpcFail("rate_limited", message, code)
    if any(m in lowered for m in _HEADER_MARKERS):
        return RpcFail("header_not_found", message, code)
    if code == 3 or "revert" in lowered:
        return RpcFail("reverted", message, code, data if isinstance(data, str) else None)
    return RpcFail("rpc_error", message, code)


class TokenBucket:
    def __init__(self, rate: float, capacity: float | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.rate = rate
        self.capacity = capacity if capacity is not None else max(1.0, rate)
        self._tokens = self.capacity
        self._clock = clock
        self._last = clock()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now

    async def acquire(self, tokens: float = 1.0) -> None:
        tokens = min(tokens, self.capacity)
        async with self._lock:
            while True:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                await asyncio.sleep((tokens - self._tokens) / self.rate)


class CircuitBreaker:
    def __init__(self, threshold: int = 5, reset_s: float = 30.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold = threshold
        self.reset_s = reset_s
        self._clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self._clock() - self.opened_at >= self.reset_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        st = self.state
        if st == "closed":
            return True
        if st == "half_open" and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def success(self) -> None:
        self.failures = 0
        self.opened_at = None
        self._probe_in_flight = False

    def failure(self) -> None:
        self.failures += 1
        self._probe_in_flight = False
        if self.failures >= self.threshold or self.opened_at is not None:
            self.opened_at = self._clock()


@dataclass
class RpcStats:
    requests: int = 0
    rate_limited: int = 0
    timeouts: int = 0
    transport_errors: int = 0
    by_method: dict[str, int] | None = None

    def count(self, method: str) -> None:
        self.requests += 1
        if self.by_method is None:
            self.by_method = {}
        self.by_method[method] = self.by_method.get(method, 0) + 1


class RpcClient:
    """Thin JSON-RPC client with rate limiting, retries, error classification and a circuit breaker."""

    def __init__(
        self,
        url: str,
        *,
        rate_per_s: float = 2.0,
        max_concurrency: int = 2,
        timeout_s: float = 15.0,
        max_retries: int = 3,
        breaker: CircuitBreaker | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 10.0,
    ) -> None:
        self.url = url
        self.bucket = TokenBucket(rate_per_s)
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.max_retries = max_retries
        self.breaker = breaker or CircuitBreaker()
        self.stats = RpcStats()
        self._sleep = sleep
        self._backoff_base = backoff_base_s
        self._backoff_max = backoff_max_s
        self._ids = itertools.count(1)
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(timeout_s), transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    def _backoff(self, attempt: int) -> float:
        base = min(self._backoff_max, self._backoff_base * (2**attempt))
        return base * (0.5 + random.random())

    async def _post(self, payload: Any, cost: int) -> tuple[RpcFail | None, Any]:
        await self.bucket.acquire(cost)
        async with self.semaphore:
            try:
                resp = await self._http.post(self.url, json=payload)
            except httpx.TimeoutException as exc:
                self.stats.timeouts += 1
                return RpcFail("timeout", type(exc).__name__), None
            except httpx.HTTPError as exc:
                self.stats.transport_errors += 1
                return RpcFail("transport", type(exc).__name__), None
        if resp.status_code == 429:
            self.stats.rate_limited += 1
            return RpcFail("rate_limited", "HTTP 429", -32011), None
        if resp.status_code >= 400:
            try:
                body = resp.json()
                if isinstance(body, dict) and isinstance(body.get("error"), dict):
                    fail = classify_error(body["error"])
                    if fail.kind == "rate_limited":
                        self.stats.rate_limited += 1
                        return fail, None
            except ValueError:
                pass
            self.stats.transport_errors += 1
            return RpcFail("transport", f"HTTP {resp.status_code}"), None
        try:
            return None, resp.json()
        except ValueError:
            self.stats.transport_errors += 1
            return RpcFail("transport", "invalid JSON response"), None

    async def request(self, method: str, params: list[Any]) -> RpcOutcome:
        outcomes = await self._execute([(method, params)], batch=False)
        return outcomes[0]

    async def batch(self, calls: list[tuple[str, list[Any]]]) -> list[RpcOutcome]:
        if not calls:
            return []
        return await self._execute(calls, batch=True)

    async def _execute(self, calls: list[tuple[str, list[Any]]], batch: bool) -> list[RpcOutcome]:
        last: list[RpcOutcome] = [RpcFail("transport", "not attempted")] * len(calls)
        for attempt in range(self.max_retries + 1):
            if not self.breaker.allow():
                return [RpcFail("transport", "circuit open")] * len(calls)
            ids = [next(self._ids) for _ in calls]
            reqs = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in zip(ids, calls)]
            for m, _ in calls:
                self.stats.count(m)
            fail, body = await self._post(reqs if batch else reqs[0], cost=len(calls))
            if fail is None:
                last = self._parse(body, ids, batch)
            else:
                last = [fail] * len(calls)
            retryable = [o for o in last if isinstance(o, RpcFail) and o.kind in RETRYABLE]
            if not retryable:
                self.breaker.success()
                return last
            if attempt < self.max_retries:
                delay = self._backoff(attempt)
                log.info("rpc retry", extra={"kind": retryable[0].kind, "attempt": attempt + 1, "delay_s": round(delay, 2)})
                await self._sleep(delay)
        self.breaker.failure()
        return last

    def _parse(self, body: Any, ids: list[int], batch: bool) -> list[RpcOutcome]:
        items = body if isinstance(body, list) else [body]
        if batch and not isinstance(body, list):
            if isinstance(body, dict) and "error" in body:
                fail = classify_error(body["error"])
                if fail.kind == "rpc_error":
                    fail = RpcFail("transport", fail.message, fail.code)
                return [fail] * len(ids)
            return [RpcFail("transport", "batch response is not a list")] * len(ids)
        by_id: dict[Any, Any] = {}
        for item in items:
            if isinstance(item, dict):
                by_id[item.get("id")] = item
        out: list[RpcOutcome] = []
        for i in ids:
            item = by_id.get(i)
            if item is None and not batch and len(items) == 1 and isinstance(items[0], dict):
                item = items[0]
            if item is None:
                out.append(RpcFail("transport", "missing response"))
            elif "error" in item and item["error"] is not None:
                fail = classify_error(item["error"])
                if fail.kind == "rate_limited":
                    self.stats.rate_limited += 1
                out.append(fail)
            elif "result" in item:
                out.append(RpcOk(item["result"]))
            else:
                out.append(RpcFail("transport", "response without result"))
        return out
