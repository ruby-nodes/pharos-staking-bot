"""Optional Prometheus metrics: dependency-free text exposition, disabled unless METRICS_PORT is set."""

from __future__ import annotations

import socket

import httpx
import pytest

from helpers import make_settings
from pharos_common.metrics import Metrics, record_rpc, start_metrics_server

DB = "postgresql+asyncpg://unused/unused"


def test_text_exposition_format() -> None:
    mt = Metrics()
    mt.set("pharos_indexed_block", 5995, "Last indexed block")
    mt.set("pharos_gate_open", True, "1 if open")
    mt.set("pharos_indexing_lag_seconds", None, "absent while unknown")
    mt.inc("pharos_outbox_delivery_total", 2, "results", {"result": "sent"})
    mt.inc("pharos_outbox_delivery_total", 1, "results", {"result": 'de"ad'})
    record_rpc(mt, [{"url": 0, "breaker": "open", "requests": 7, "rate_limited": 3, "timeouts": 1,
                     "transport_errors": 0, "failovers": 0},
                    {"url": 1, "breaker": "closed", "requests": 4, "rate_limited": 0, "timeouts": 0,
                     "transport_errors": 0, "failovers": 4}])
    text = mt.render()
    assert "# TYPE pharos_indexed_block gauge\npharos_indexed_block 5995\n" in text
    assert "pharos_gate_open 1\n" in text
    assert "# TYPE pharos_indexing_lag_seconds gauge\n# HELP pharos_outbox" in text  # no sample while unknown
    assert 'pharos_outbox_delivery_total{result="sent"} 2' in text
    assert 'pharos_outbox_delivery_total{result="de\\"ad"} 1' in text
    assert 'pharos_rpc_breaker_state{url="0"} 2' in text and 'pharos_rpc_breaker_state{url="1"} 0' in text
    assert 'pharos_rpc_errors_total{kind="rate_limited",url="0"} 3' in text
    assert 'pharos_rpc_failovers_total{url="1"} 4' in text
    assert "http" not in text
    with pytest.raises(ValueError):
        mt.set("bad name", 1)


def test_metrics_disabled_by_default() -> None:
    assert make_settings(DB).metrics_port is None


async def test_server_off_without_port_and_serves_metrics_with_port() -> None:
    mt = Metrics()
    assert await start_metrics_server(mt, "127.0.0.1", None) is None
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    mt.set("pharos_indexed_block", 42, "Last indexed block")
    server = await start_metrics_server(mt, "127.0.0.1", port)
    assert server is not None
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            resp = await client.get(f"http://127.0.0.1:{port}/metrics")
            assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/plain; version=0.0.4")
            assert "pharos_indexed_block 42" in resp.text
            assert (await client.get(f"http://127.0.0.1:{port}/other")).status_code == 404
    finally:
        server.close()
        await server.wait_closed()
