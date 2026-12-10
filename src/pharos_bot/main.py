from __future__ import annotations

import asyncio
import contextlib
import logging

from telegram import Update
from telegram.ext import Application

from pharos_chain.abi import AbiError
from pharos_chain.factory import build_reader
from pharos_common.logs import set_user_hash_key, setup_logging
from pharos_common.metrics import Metrics, start_metrics_server
from pharos_common.settings import load_settings
from pharos_store.db import make_engine, upgrade_head

from .handlers import BotHandlers
from .outbox import OutboxSender
from .service import BotService

log = logging.getLogger("pharos_bot")
HEARTBEAT_S = 30


async def beat(service: BotService, sender: asyncio.Task[None]) -> None:
    """Refresh the bot heartbeat while the outbox sender runs.

    The health check reads only heartbeat freshness. Once the sender has finished, record one failed
    beat for diagnostics and then stop, so the heartbeat goes stale and the bot reports unhealthy.
    """
    while not sender.done():
        try:
            await service.heartbeat(True)
        except Exception:
            log.exception("bot heartbeat failed")
        await asyncio.sleep(HEARTBEAT_S)
    log.critical("outbox sender stopped; withholding bot heartbeat")
    try:
        await service.heartbeat(False, "outbox_sender_stopped")
    except Exception:
        log.exception("bot heartbeat failed")


def main() -> None:
    settings = load_settings("bot")
    setup_logging("bot", settings.log_level, settings.log_format)
    token = settings.telegram_bot_token.get_secret_value()  # type: ignore[union-attr]
    set_user_hash_key(token)
    db_url = settings.database_url.get_secret_value()
    upgrade_head(db_url)
    try:
        reader = build_reader(settings, "bot")
    except (AbiError, OSError) as exc:
        log.critical("ABI check failed", extra={"detail": str(exc)})
        raise SystemExit(2) from None
    engine = make_engine(db_url)
    service = BotService(engine, reader, settings)
    metrics = Metrics() if settings.metrics_port is not None else None
    service.metrics = metrics
    tasks: list[asyncio.Task[None]] = []
    servers: list[asyncio.Server] = []

    async def post_init(app: Application) -> None:
        if metrics is not None:
            server = await start_metrics_server(metrics, settings.metrics_host, settings.metrics_port)
            if server is not None:
                servers.append(server)
        sender = asyncio.create_task(OutboxSender(engine, app.bot, settings, metrics=metrics).run())
        tasks.append(sender)
        tasks.append(asyncio.create_task(beat(service, sender)))
        log.info("bot started")

    async def post_stop(app: Application) -> None:
        while servers:
            servers.pop().close()
        for t in tasks:
            t.cancel()
        while tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await tasks.pop()

    async def post_shutdown(app: Application) -> None:
        try:
            await post_stop(app)
        finally:
            await reader.rpc.aclose()
            await engine.dispose()

    app = (
        Application.builder().token(token).post_init(post_init).post_stop(post_stop)
        .post_shutdown(post_shutdown).build()
    )
    BotHandlers(service).register(app)
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY, Update.MY_CHAT_MEMBER])


if __name__ == "__main__":
    main()
