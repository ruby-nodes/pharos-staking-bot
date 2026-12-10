from __future__ import annotations

import asyncio
import logging
import signal

from pharos_chain.abi import AbiError
from pharos_chain.factory import build_reader
from pharos_common.logs import setup_logging
from pharos_common.metrics import Metrics, start_metrics_server
from pharos_common.settings import load_settings
from pharos_store.db import make_engine, upgrade_head

from .gate import FatalStartupError
from .worker import Worker

log = logging.getLogger("pharos_worker")


async def _run() -> int:
    settings = load_settings("worker")
    setup_logging("worker", settings.log_level, settings.log_format)
    db_url = settings.database_url.get_secret_value()
    await asyncio.to_thread(upgrade_head, db_url)
    try:
        reader = build_reader(settings, "worker")
    except (AbiError, OSError) as exc:
        log.critical("ABI check failed", extra={"detail": str(exc)})
        return 2
    engine = make_engine(db_url)
    metrics = Metrics() if settings.metrics_port is not None else None
    worker = Worker(engine, reader, settings, metrics=metrics)
    server = await start_metrics_server(metrics, settings.metrics_host, settings.metrics_port) if metrics else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        while not stop.is_set():
            try:
                await worker.gate.startup()
                break
            except ConnectionError as exc:
                log.warning("startup check waiting for RPC", extra={"detail": str(exc)})
                await worker.heartbeat("rpc_unavailable")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.poll_interval_s)
                except TimeoutError:
                    pass
        log.info("worker started", extra={"chain_id": settings.chain_id, "upgrade_policy": settings.upgrade_policy})
        await worker.run_forever(stop)
    except FatalStartupError as exc:
        log.critical("startup conformance failed", extra={"detail": str(exc)})
        return 2
    finally:
        if server is not None:
            server.close()
        await reader.rpc.aclose()
        await engine.dispose()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_run()))


if __name__ == "__main__":
    main()
