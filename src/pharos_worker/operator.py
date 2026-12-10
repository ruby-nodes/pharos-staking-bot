"""Operator alerts to admins (decision 10): direct messages through the outbox to every ADMIN_USER_IDS user.

Event alerts (gate closed, gate reopened, implementation rejected, integrity halt) are written in the same
transaction as the event and deduplicated by a key naming the event. Condition alerts (indexing lag, RPC
unavailable, outbox backlog or failures) are checked once per worker loop and rate-limited per admin and
kind to one per OPERATOR_ALERT_INTERVAL_S. Only admins who have started the bot (and not blocked it) can
receive messages, so admins without a `tg_user` row are skipped.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from pharos_common.settings import Settings
from pharos_store import models as m

from .alerts import enqueue

log = logging.getLogger(__name__)
OPERATOR_TYPE = "operator"


async def admin_recipients(conn: AsyncConnection, admin_ids: Sequence[int]) -> list[int]:
    if not admin_ids:
        return []
    u = m.tg_user.c
    return list((await conn.execute(
        select(u.user_id).where(u.user_id.in_(list(admin_ids)), u.blocked_at.is_(None)).order_by(u.user_id)
    )).scalars())


async def notify_admins(
    conn: AsyncConnection, admin_ids: Sequence[int], kind: str, subject: str, title: str, lines: list[str],
    *, min_interval_s: float | None = None,
) -> int:
    """Queue one operator message per admin; returns how many were queued."""
    q = m.notification_outbox.c
    queued = 0
    for admin in await admin_recipients(conn, admin_ids):
        if min_interval_s is not None:
            recent = (await conn.execute(select(q.id).where(
                q.user_id == admin, q.alert_type == OPERATOR_TYPE, q.payload["kind"].astext == kind,
                q.created_at > func.now() - timedelta(seconds=min_interval_s),
            ).limit(1))).scalar_one_or_none()
            if recent is not None:
                continue
        await enqueue(conn, admin, f"op:{admin}:{kind}:{subject}", OPERATOR_TYPE, {"kind": kind, "subject": subject},
                      f"Operator: {title}", lines)
        queued += 1
    if queued:
        log.warning("operator alert queued", extra={"kind": kind, "recipients": queued})
    return queued


@dataclass
class Conditions:
    """Worker health observed by the loop, in wall-clock seconds where relevant."""

    gate_open: bool
    halted: bool
    lag_s: float | None
    rpc_down_s: float | None


class OperatorMonitor:
    def __init__(self, engine: AsyncEngine, settings: Settings, crash: Callable[[str], None] = lambda _: None,
                 clock: Callable[[], float] = time.time) -> None:
        self.engine = engine
        self.settings = settings
        self.crash = crash
        self.clock = clock

    def _bucket(self) -> str:
        return str(int(self.clock() // self.settings.operator_alert_interval_s))

    async def check(self, cond: Conditions) -> list[str]:
        """Queue condition alerts that are due; returns the kinds that fired."""
        s = self.settings
        if not s.admin_user_ids:
            return []
        due: list[tuple[str, str, list[str]]] = []
        if cond.gate_open and not cond.halted and cond.lag_s is not None and cond.lag_s > s.operator_lag_alert_s:
            due.append(("lag", "Indexing lag is high", [
                f"The indexed block is about {int(cond.lag_s // 60)} min behind the chain head "
                f"(threshold {int(s.operator_lag_alert_s // 60)} min).",
                "Check RPC health and the worker logs. Use /admin status for details.",
            ]))
        if cond.rpc_down_s is not None and cond.rpc_down_s >= s.operator_rpc_alert_s:
            due.append(("rpc_unavailable", "RPC unavailable", [
                f"No configured RPC URL has answered the worker for {int(cond.rpc_down_s // 60)} min "
                f"(threshold {int(s.operator_rpc_alert_s // 60)} min); circuit breakers may be open.",
                "Users see chain data as unavailable. Check the provider or add a fallback to RPC_URLS.",
            ]))
        async with self.engine.connect() as conn:
            due.extend(await self._outbox_conditions(conn))
        fired: list[str] = []
        for kind, title, lines in due:
            async with self.engine.begin() as conn:
                if await notify_admins(conn, s.admin_user_ids, kind, self._bucket(), title, lines,
                                       min_interval_s=s.operator_alert_interval_s):
                    fired.append(kind)
                self.crash("operator:before_commit")
        return fired

    async def _outbox_conditions(self, conn: AsyncConnection) -> list[tuple[str, str, list[str]]]:
        s = self.settings
        q = m.notification_outbox.c
        out: list[tuple[str, str, list[str]]] = []
        # Operator rows are excluded so that an undeliverable operator alert cannot keep re-triggering itself.
        backlog, oldest = (await conn.execute(select(func.count(), func.min(q.created_at)).where(
            q.status.in_(("pending", "retry", "sending")), q.alert_type != OPERATOR_TYPE,
        ))).one()
        now = datetime.now(UTC)
        if oldest is not None and (now - oldest).total_seconds() > s.operator_outbox_age_alert_s:
            out.append(("outbox_backlog", "Outbox backlog", [
                f"{backlog} message(s) are waiting; the oldest is {int((now - oldest).total_seconds() // 60)} min old "
                f"(threshold {int(s.operator_outbox_age_alert_s // 60)} min).",
                "Telegram delivery may be failing or rate-limited. Check the bot logs and /admin status.",
            ]))
        dead = (await conn.execute(select(func.count()).where(
            q.status == "dead", q.alert_type != OPERATOR_TYPE,
            q.created_at > func.now() - timedelta(seconds=s.operator_alert_interval_s),
        ))).scalar_one()
        if dead >= s.operator_outbox_dead_alert:
            out.append(("outbox_failures", "Outbox delivery failures", [
                f"{dead} message(s) created in the last {int(s.operator_alert_interval_s // 60)} min failed permanently "
                f"(threshold {s.operator_outbox_dead_alert}).",
                "Check the bot logs for Telegram errors.",
            ]))
        return out


def gate_closed_lines(implementation: str, upgrade_block: int | None, cursor_block: int | None, reason: str) -> list[str]:
    lines = [f"Reason: {reason}.", f"Implementation: {implementation}"]
    if upgrade_block is not None:
        lines.append(f"Change detected at block {upgrade_block:,}. Ingestion and alerts are paused; "
                     f"data stays as of block {cursor_block:,}." if cursor_block is not None else
                     f"Change detected at block {upgrade_block:,}. Ingestion and alerts are paused.")
    lines += [
        "The conformance probe result is shown in /admin status.",
        f"Approve with /approve_impl {implementation} or reject with /reject_impl {implementation}.",
    ]
    return lines
