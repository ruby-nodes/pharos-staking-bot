"""Docker health check: exit 0 if the component's heartbeat is fresh."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

from sqlalchemy import select

from pharos_common.settings import load_settings


async def _check(component: str) -> int:
    from pharos_store import models as m
    from pharos_store.db import make_engine

    settings = load_settings(component)
    engine = make_engine(settings.database_url.get_secret_value(), pool_size=1)
    try:
        async with engine.connect() as conn:
            beat = (
                await conn.execute(select(m.component_heartbeat.c.beat_at).where(m.component_heartbeat.c.component == component))
            ).scalar()
    except Exception:
        return 1
    finally:
        await engine.dispose()
    if beat is None:
        return 1
    age = (datetime.now(UTC) - beat).total_seconds()
    return 0 if age <= settings.heartbeat_max_age_s else 1


def main() -> None:
    component = sys.argv[1] if len(sys.argv) > 1 else "worker"
    raise SystemExit(asyncio.run(_check(component)))


if __name__ == "__main__":
    main()
