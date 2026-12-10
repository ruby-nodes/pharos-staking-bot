"""Optional Prometheus metrics in the text exposition format, without a third-party dependency.

Disabled unless METRICS_PORT is set. Each process keeps one `Metrics` registry and replaces its values
after every loop iteration; the HTTP endpoint only renders the latest values. Labels never contain RPC URLs
(those may embed API keys): RPC endpoints are identified by their position in RPC_URLS.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Mapping
from typing import Any

log = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
Labels = tuple[tuple[str, str], ...]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


class Metrics:
    def __init__(self) -> None:
        self._meta: dict[str, tuple[str, str]] = {}
        self._values: dict[str, dict[Labels, float]] = {}

    def _declare(self, name: str, kind: str, help_text: str) -> None:
        if not _NAME_RE.match(name):
            raise ValueError(f"invalid metric name {name!r}")
        known = self._meta.get(name)
        if known is not None and known[0] != kind:
            raise ValueError(f"metric {name} already declared as {known[0]}")
        self._meta[name] = (kind, help_text)
        self._values.setdefault(name, {})

    def set(self, name: str, value: float | int | bool | None, help_text: str = "",
            labels: Mapping[str, object] | None = None, *, kind: str = "gauge") -> None:
        """Set a gauge (or a counter whose total is tracked elsewhere). None removes the sample."""
        self._declare(name, kind, help_text)
        key: Labels = tuple(sorted((k, str(v)) for k, v in (labels or {}).items()))
        if value is None:
            self._values[name].pop(key, None)
        else:
            self._values[name][key] = float(value)

    def inc(self, name: str, amount: float = 1.0, help_text: str = "",
            labels: Mapping[str, object] | None = None) -> None:
        self._declare(name, "counter", help_text)
        key: Labels = tuple(sorted((k, str(v)) for k, v in (labels or {}).items()))
        self._values[name][key] = self._values[name].get(key, 0.0) + amount

    def clear(self, name: str) -> None:
        self._values.get(name, {}).clear()

    def render(self) -> str:
        lines: list[str] = []
        for name in sorted(self._meta):
            kind, help_text = self._meta[name]
            if help_text:
                lines.append(f"# HELP {name} {_escape(help_text)}")
            lines.append(f"# TYPE {name} {kind}")
            for labels, value in sorted(self._values[name].items()):
                if labels:
                    body = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
                    lines.append(f"{name}{{{body}}} {_fmt(value)}")
                else:
                    lines.append(f"{name} {_fmt(value)}")
        return "\n".join(lines) + "\n"


BREAKER_VALUE = {"closed": 0, "half_open": 1, "open": 2}


def record_rpc(metrics: Metrics, endpoints: list[dict[str, Any]]) -> None:
    """Per-URL RPC counters and breaker state from `RpcClient.endpoint_status()`."""
    for ep in endpoints:
        labels = {"url": ep["url"]}
        metrics.set("pharos_rpc_requests_total", ep["requests"], "RPC requests sent, by position in RPC_URLS",
                    labels, kind="counter")
        for kind in ("rate_limited", "timeouts", "transport_errors"):
            metrics.set("pharos_rpc_errors_total", ep[kind], "RPC transport errors, by URL position and kind",
                        {**labels, "kind": kind}, kind="counter")
        metrics.set("pharos_rpc_failovers_total", ep["failovers"],
                    "Requests that reached this URL after an earlier URL failed", labels, kind="counter")
        metrics.set("pharos_rpc_breaker_state", BREAKER_VALUE.get(str(ep["breaker"]), 2),
                    "Circuit breaker state: 0 closed, 1 half-open, 2 open", labels)


async def start_metrics_server(metrics: Metrics, host: str, port: int | None) -> asyncio.Server | None:
    """Serve GET /metrics. Returns None (and serves nothing) when no port is configured."""
    if port is None:
        return None

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if line in (b"\r\n", b"\n", b""):
                    break
            parts = request_line.decode("latin-1").split()
            if len(parts) >= 2 and parts[0] == "GET" and parts[1].split("?", 1)[0] == "/metrics":
                body = metrics.render().encode()
                head = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; version=0.0.4; charset=utf-8\r\n"
                        b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n")
            else:
                body = b"not found\n"
                head = (b"HTTP/1.1 404 Not Found\r\nContent-Type: text/plain\r\nContent-Length: "
                        + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n")
            writer.write(head + body)
            await writer.drain()
        except (TimeoutError, ConnectionError, UnicodeError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, port)
    log.info("metrics endpoint listening", extra={"port": port})
    return server
