"""Backup and restore scripts against a throwaway PostgreSQL 16 database (the restore drill itself is manual)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlalchemy.engine import make_url

from conftest import PG_BIN
from pharos_store import models as m
from pharos_store.db import make_engine, upgrade_head
from scenario import P1

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def pg_env(db_url: str) -> dict[str, str]:
    url = make_url(db_url)
    tools = str(PG_BIN) if (PG_BIN / "pg_dump").exists() else os.path.dirname(shutil.which("pg_dump") or "")
    if not tools or not Path(tools, "pg_restore").exists():
        pytest.skip("PostgreSQL client tools not found")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(PATH=f"{tools}:{env.get('PATH', '/usr/bin:/bin')}", PGHOST=url.host or "127.0.0.1",
               PGPORT=str(url.port or 5432), PGUSER=url.username or "postgres", PGDATABASE=url.database or "")
    if url.password:
        env["PGPASSWORD"] = url.password
    return env


def run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", *args], env=env, capture_output=True, text=True, timeout=120)


async def test_backup_rotates_and_restore_check_verifies_dump(db_url: str, tmp_path: Path) -> None:
    engine = make_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(insert(m.tg_user).values(user_id=7))
            await conn.execute(insert(m.watch_validator).values(user_id=7, pool_id=P1))
    finally:
        await engine.dispose()
    env = pg_env(db_url) | {"BACKUP_DIR": str(tmp_path), "BACKUP_KEEP_DAYS": "2"}
    old = tmp_path / "pharos-20200101T000000Z.dump"
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 5 * 86400,) * 2)
    unrelated = tmp_path / "notes.txt"
    unrelated.write_text("keep")

    res = run([str(ROOT / "scripts" / "backup.sh")], env)
    assert res.returncode == 0, res.stderr
    dumps = sorted(tmp_path.glob("pharos-*.dump"))
    assert len(dumps) == 1 and not old.exists() and unrelated.exists()
    assert not list(tmp_path.glob(".*.partial"))
    assert oct(dumps[0].stat().st_mode & 0o777) == "0o600"

    scratch = f"pharos_restore_{uuid.uuid4().hex[:8]}"
    res = run([str(ROOT / "scripts" / "restore_check.sh"), str(dumps[0]), scratch],
              env | {"COMPARE_DB": env["PGDATABASE"]})
    assert res.returncode == 0, res.stdout + res.stderr
    assert "restored schema revision: 0003" in res.stdout and "restore check passed" in res.stdout
    assert "tg_user 1" in res.stdout and "watch_validator 1" in res.stdout

    # Runbook: keep user data, rebuild chain data. Restore only user tables into a freshly migrated database.
    fresh = f"pharos_users_{uuid.uuid4().hex[:8]}"
    url = make_url(db_url)
    subprocess.run(["createdb", fresh], env=env, check=True, capture_output=True)
    try:
        await asyncio.to_thread(upgrade_head, url.set(database=fresh).render_as_string(hide_password=False))
        restored = subprocess.run(
            ["pg_restore", "--data-only", "--no-owner", "--exit-on-error", "-d", fresh, "-t", "tg_user",
             "-t", "watch_validator", "-t", "watch_wallet", "-t", "wallet_pool_manual", "-t", "alert_subscription",
             str(dumps[0])], env=env, capture_output=True, text=True)
        assert restored.returncode == 0, restored.stderr
        rows = subprocess.run(["psql", "-X", "-At", "-d", fresh, "-c",
                               "SELECT (SELECT count(*) FROM tg_user), (SELECT count(*) FROM watch_validator), "
                               "(SELECT count(*) FROM baseline)"], env=env, capture_output=True, text=True)
        assert rows.stdout.strip() == "1|1|0"
    finally:
        subprocess.run(["dropdb", "--if-exists", fresh], env=env, capture_output=True)

    broken = tmp_path / "broken.dump"
    broken.write_bytes(b"not a dump")
    assert run([str(ROOT / "scripts" / "restore_check.sh"), str(broken), scratch], env).returncode != 0
    refused = run([str(ROOT / "scripts" / "restore_check.sh"), str(dumps[0]), env["PGDATABASE"]], env)
    assert refused.returncode == 2 and "refusing" in refused.stderr
