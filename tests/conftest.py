from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import tempfile
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

PG_BIN = Path(os.environ.get("PG_BIN", "/usr/lib/postgresql/16/bin"))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--run-live", action="store_true", default=False, help="run tests against the public Pharos RPC")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-live") or os.environ.get("PHAROS_LIVE") == "1":
        return
    skip = pytest.mark.skip(reason="live test: use --run-live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def pg_server() -> Iterator[str]:
    """Base URL (without database) of a PostgreSQL 16 server: TEST_DATABASE_URL or a throwaway local cluster."""
    env_url = os.environ.get("TEST_DATABASE_URL")
    if env_url:
        yield env_url.rsplit("/", 1)[0]
        return
    if not (PG_BIN / "initdb").exists():
        pytest.skip("PostgreSQL 16 binaries not found; set TEST_DATABASE_URL")
    tmp = Path(tempfile.mkdtemp(prefix="pharos-test-pg-"))
    port = _free_port()
    data = tmp / "data"
    subprocess.run([str(PG_BIN / "initdb"), "-D", str(data), "-U", "postgres", "--auth=trust", "-E", "UTF8"],
                   check=True, capture_output=True)
    subprocess.run(
        [str(PG_BIN / "pg_ctl"), "-D", str(data), "-w", "-l", str(tmp / "log"), "-o",
         f"-p {port} -k {tmp} -c listen_addresses=127.0.0.1 -c fsync=off -c synchronous_commit=off", "start"],
        check=True, capture_output=True,
    )
    try:
        yield f"postgresql+asyncpg://postgres@127.0.0.1:{port}"
    finally:
        subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


async def _admin(server: str, sql: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(server.replace("postgresql+asyncpg", "postgresql") + "/postgres")
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture(scope="session")
async def pg_template(pg_server: str) -> str:
    from pharos_store.db import upgrade_head

    name = f"pharos_tpl_{uuid.uuid4().hex[:8]}"
    await _admin(pg_server, f"CREATE DATABASE {name}")
    await asyncio.to_thread(upgrade_head, f"{pg_server}/{name}")
    return name


@pytest.fixture
async def db_url(pg_server: str, pg_template: str) -> AsyncIterator[str]:
    name = f"pharos_t_{uuid.uuid4().hex[:10]}"
    await _admin(pg_server, f"CREATE DATABASE {name} TEMPLATE {pg_template}")
    yield f"{pg_server}/{name}"
    await _admin(pg_server, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
