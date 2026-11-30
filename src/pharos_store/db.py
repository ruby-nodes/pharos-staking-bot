from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def app_root() -> Path:
    """Directory holding alembic.ini: PHAROS_APP_ROOT, the source checkout, or the working directory."""
    env = os.environ.get("PHAROS_APP_ROOT")
    if env:
        return Path(env)
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / "alembic.ini").exists():
        return checkout
    return Path.cwd()


def make_engine(url: str, pool_size: int = 5) -> AsyncEngine:
    return create_async_engine(url, pool_size=pool_size, max_overflow=2, pool_pre_ping=True)


def alembic_config(url: str) -> Any:
    from alembic.config import Config

    root = app_root()
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.attributes["database_url"] = url
    return cfg


def upgrade_head(url: str) -> None:
    from alembic import command

    command.upgrade(alembic_config(url), "head")
