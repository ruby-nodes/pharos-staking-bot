from __future__ import annotations

import asyncio
import contextlib
import logging

from telegram import Update
from telegram.ext import Application

from pharos_chain.abi import AbiError
from pharos_chain.factory import build_reader
from pharos_common.logs import set_user_hash_key, setup_logging
from pharos_common.settings import load_settings
from pharos_store.db import make_engine, upgrade_head

from .handlers import BotHandlers
from .service import BotService

log = logging.getLogger("pharos_bot")
HEARTBEAT_S = 30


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
    tasks: list[asyncio.Task[None]] = []

    async def beat() -> None:
        while True:
            try:
                await service.heartbeat(True)
            except Exception:
                log.exception("bot heartbeat failed")
            await asyncio.sleep(HEARTBEAT_S)

    async def post_init(app: Application) -> None:
        tasks.append(asyncio.create_task(beat()))
        log.info("bot started")

    async def post_shutdown(app: Application) -> None:
        for t in tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        await reader.rpc.aclose()
        await engine.dispose()

    app = Application.builder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    BotHandlers(service).register(app)
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY, Update.MY_CHAT_MEMBER])


if __name__ == "__main__":
    main()
