from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Protocol

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine
from telegram import Message
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from pharos_common.metrics import Metrics
from pharos_common.settings import Settings
from pharos_store.models import notification_outbox as queue
from pharos_store.models import tg_user

log = logging.getLogger("pharos_bot.outbox")
SEND_TIMEOUT_S = 15.0
MAX_BACKOFF_S = 300


class Telegram(Protocol):
    async def send_message(self, chat_id: int, text: str, *, parse_mode: str | None) -> Message: ...


class OutboxSender:
    """One dispatch loop for the single bot process; no leases are prefetched."""

    def __init__(
        self, engine: AsyncEngine, bot: Telegram, settings: Settings,
        *, clock: Callable[[], float] = time.monotonic, crash_hook: Callable[[str], None] | None = None,
        metrics: Metrics | None = None,
    ) -> None:
        self.engine = engine
        self.bot = bot
        self.settings = settings
        self.clock = clock
        # Test hook to simulate a crash between delivery steps (claim, Telegram send, recording the result).
        self.crash = crash_hook or (lambda point: None)
        self.metrics = metrics
        # A capacity-one bucket for each scope prevents bursts after idle periods.
        self._global_interval = 1 / settings.tg_global_rate
        self._chat_interval = 1 / settings.tg_per_chat_rate
        self._global_ready = 0.0
        self._chat_ready: dict[int, float] = {}

    async def _claim(self, cooling_chats: tuple[int, ...]) -> RowMapping | None:
        waiting = queue.c.status.in_(("pending", "retry"))
        expired = and_(queue.c.status == "sending", queue.c.lease_until <= func.now())
        ready = or_(and_(waiting, queue.c.not_before <= func.now()), expired)
        other = queue.alias("other")
        active = select(other.c.id).where(
            other.c.user_id == queue.c.user_id,
            other.c.status == "sending",
            other.c.lease_until > func.now(),
        ).correlate(queue).exists()
        blocked = tg_user.c.blocked_at.is_not(None)
        async with self.engine.begin() as conn:
            row = (await conn.execute(
                select(queue).join(tg_user, queue.c.user_id == tg_user.c.user_id).where(or_(
                    and_(blocked, or_(waiting, expired)),
                    and_(ready, ~blocked, ~active, queue.c.user_id.not_in(cooling_chats)),
                )).order_by(queue.c.not_before, queue.c.id).limit(1)
                .with_for_update(of=[queue, tg_user], skip_locked=True)
            )).mappings().one_or_none()
            if row is None:
                return None

            # The user lock serializes claims for different rows of this chat. Re-read with a
            # fresh snapshot: another claim or a block may have committed during lock acquisition.
            blocked_now, ready_now, active_now = (await conn.execute(
                select(blocked, ready, active).select_from(queue.join(tg_user, queue.c.user_id == tg_user.c.user_id))
                .where(queue.c.id == row["id"])
            )).one()
            if blocked_now:
                values = dict(status="suppressed", last_error="telegram_forbidden", lease_until=None)
            elif not ready_now or active_now or row["user_id"] in cooling_chats:
                return None
            elif row["attempts"] >= self._attempt_limit(row["plain_only"]):
                values = dict(status="dead", last_error="attempts_exhausted", lease_until=None)
            else:
                values = dict(
                    status="sending", attempts=queue.c.attempts + 1,
                    lease_until=func.clock_timestamp() + timedelta(seconds=self.settings.outbox_lease_s),
                )
            return (await conn.execute(
                update(queue).where(queue.c.id == row["id"]).values(**values).returning(*queue.c)
            )).mappings().one()

    def _attempt_limit(self, plain_only: bool) -> int:
        # A parse error earns one additional attempt for the plain-text variant.
        return self.settings.outbox_max_attempts + int(plain_only)

    async def _finish(self, row: RowMapping, *, status: str, block: bool = False, **values: object) -> None:
        async with self.engine.begin() as conn:
            if block:
                # Lock the user before changing delivery and user state, including against
                # a concurrent deletion with cascading outbox deletes.
                await conn.execute(select(tg_user.c.user_id).where(
                    tg_user.c.user_id == row["user_id"]
                ).with_for_update())
            owned = (await conn.execute(
                update(queue).where(
                    queue.c.id == row["id"], queue.c.status == "sending",
                    queue.c.attempts == row["attempts"], queue.c.lease_until == row["lease_until"],
                    queue.c.lease_until > func.statement_timestamp(),
                ).values(status=status, lease_until=None, **values).returning(queue.c.id)
            )).scalar_one_or_none()
            if block and owned is not None:
                await conn.execute(update(tg_user).where(
                    tg_user.c.user_id == row["user_id"], tg_user.c.blocked_at.is_(None)
                ).values(blocked_at=func.clock_timestamp()))
            self.crash("outbox:finish_before_commit")
        if owned is not None and self.metrics is not None:
            self.metrics.inc("pharos_outbox_delivery_total", 1, "Outbox delivery results recorded by this bot process",
                             {"result": status})

    async def _retry(self, row: RowMapping, delay: float, reason: str) -> None:
        if row["attempts"] >= self._attempt_limit(row["plain_only"]):
            await self._finish(row, status="dead", last_error=reason)
        else:
            await self._finish(
                row, status="retry", last_error=reason,
                not_before=func.clock_timestamp() + timedelta(seconds=delay),
            )

    async def _deliver(self, row: RowMapping, timeout: float) -> None:
        plain = row["plain_only"]
        try:
            async with asyncio.timeout(timeout):
                msg = await self.bot.send_message(
                    chat_id=row["user_id"], text=row["plain_text"] if plain else row["rendered_html"],
                    parse_mode=None if plain else ParseMode.HTML,
                )
        except RetryAfter as exc:
            delay = float(exc.retry_after)
            self._global_ready = max(self._global_ready, self.clock() + delay)
            await self._retry(row, delay, "telegram_rate_limited")
        except Forbidden:
            await self._finish(row, status="suppressed", block=True, last_error="telegram_forbidden")
        except BadRequest as exc:  # BadRequest is a subclass of NetworkError.
            if not plain and "can't parse entities" in str(exc).casefold():
                await self._finish(row, status="retry", plain_only=True, last_error="telegram_html_parse",
                                   not_before=func.clock_timestamp())
            else:
                await self._finish(row, status="dead", last_error="telegram_bad_request")
        except (NetworkError, TimeoutError):
            delay = min(MAX_BACKOFF_S, 2 ** (row["attempts"] - 1))
            await self._retry(row, delay, "telegram_network")
        except TelegramError:
            await self._finish(row, status="dead", last_error="telegram_error")
        else:
            self.crash("outbox:sent")
            await self._finish(row, status="sent", telegram_message_id=msg.message_id,
                               sent_at=func.clock_timestamp(), last_error=None)

    async def dispatch_once(self) -> float:
        """Dispatch at most one row; return the suggested delay until the next iteration."""
        now = self.clock()
        if now < self._global_ready:
            return self._global_ready - now
        # Deadlines are inserted in chronological order and an entry cannot be replaced
        # before it expires. This keeps only cooling chat IDs in memory.
        while self._chat_ready:
            chat = next(iter(self._chat_ready))
            if self._chat_ready[chat] > now:
                break
            del self._chat_ready[chat]

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.outbox_lease_s * 0.9
        row = await self._claim(tuple(self._chat_ready))
        if row is None:
            chat_delay = next(iter(self._chat_ready.values()), float("inf")) - self.clock()
            return max(0.0, min(self.settings.outbox_poll_s, chat_delay))
        if row["status"] == "sending":
            self.crash("outbox:claimed")
            # Bound the request by the lease even if the claim itself took a long time.
            remaining = deadline - loop.time()
            if remaining <= 0:
                return self.settings.outbox_poll_s
            started = self.clock()
            self._global_ready = started + self._global_interval
            self._chat_ready[row["user_id"]] = started + self._chat_interval
            await self._deliver(row, min(SEND_TIMEOUT_S, remaining))
        return max(0.0, self._global_ready - self.clock())

    async def run(self) -> None:
        while True:
            try:
                delay = await self.dispatch_once()
            except Exception as exc:
                # Driver errors such as ConnectionRefusedError, socket.gaierror and TimeoutError are not
                # wrapped in SQLAlchemyError. CancelledError is a BaseException and still propagates.
                # Avoid logging SQL parameters or message text: record only the exception class.
                log.warning("outbox dispatch failed; outstanding leases will expire",
                            extra={"error": type(exc).__name__}, exc_info=False)
                delay = self.settings.outbox_poll_s
            await asyncio.sleep(delay)
