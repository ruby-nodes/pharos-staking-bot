# Runbook: backup and restore

This runbook covers the PostgreSQL database of the Pharos staking bot: daily backups, restoring a backup,
checking a restore, and what can be rebuilt from the chain instead. Drills (exit criterion 3 of M3) are
recorded in [tasks.md](../tasks.md); this document does not claim that a restore of a real deployment has
been tested.

## What is in the database

| Data | Tables | Can be rebuilt from the chain? |
|---|---|---|
| User data | `tg_user`, `watch_validator`, `watch_wallet`, `wallet_pool_manual`, `alert_subscription` | **No.** Only a backup has it. |
| Admin records | `admin_audit`, `implementation_decision` | **No.** Approvals can be repeated with `/approve_impl` or `APPROVED_IMPLEMENTATIONS`. |
| Delivery state | `notification_outbox`, `epoch_digest` | No, but it only matters for deduplication (see "Duplicates after a restore"). |
| Chain data | `baseline`, `sync_cursor`, `gate_state`, `contract_implementation`, `chain_event`, `epoch`, `pool`, `pool_snapshot`, `global_snapshot`, `pool_participant`, `position_snapshot`, `withdrawal_request`, `state_change`, `validator_reward`, `wallet_pool_link`, `discovery_run`, `dirty_entity` | Yes, by a new baseline at the current block (Decision 4). History before that block, including old epochs and withdrawal history, is not backfilled. |

## Backups

The `backup` service in `docker-compose.yml` runs `scripts/backup.sh` in the `postgres:16-alpine` image
once at start and then every `BACKUP_INTERVAL_S` (default 86,400 s). Each run:

1. writes `pharos-YYYYmmddTHHMMSSZ.dump` with `pg_dump --format=custom` to a temporary file,
2. checks the archive with `pg_restore --list`, sets mode 600 and renames it into place,
3. only then deletes dumps older than `BACKUP_KEEP_DAYS` (default 14), never the dump it just wrote.

Dumps go to the Compose project's `backups` volume, or to a host directory if `BACKUP_VOLUME` is set to an
absolute path. A failed run is logged as `pharos backup FAILED`; check with `docker compose logs backup`.

Copy dumps off the VM; a backup on the same disk does not protect against losing the VM:

```sh
docker compose cp backup:/backups ./pharos-backups      # then move to off-site storage
```

The dumps contain Telegram user IDs linked to wallet addresses. Store them encrypted and with the same
access restrictions as the database.

Without Compose, run the script from cron with PostgreSQL 16 client tools:

```cron
15 3 * * * PGHOST=db.internal PGUSER=pharos PGPASSWORD=... PGDATABASE=pharos BACKUP_DIR=/var/backups/pharos /opt/pharos/scripts/backup.sh >> /var/log/pharos-backup.log 2>&1
```

Prefer a `~/.pgpass` file over `PGPASSWORD` in the crontab.

## Check a backup without touching the live database

`scripts/restore_check.sh` restores a dump into a scratch database, checks the schema revision and that the
log cursor is not behind the baseline, prints row counts, and drops the scratch database (keep it with
`KEEP=1`). It refuses to use `pharos` or the configured database as the scratch name.

```sh
docker compose cp backup:/backups/pharos-20261201T031500Z.dump /tmp/check.dump
docker compose cp /tmp/check.dump postgres:/tmp/check.dump
docker compose cp scripts/restore_check.sh postgres:/tmp/restore_check.sh
docker compose exec -e PGUSER=pharos postgres sh /tmp/restore_check.sh /tmp/check.dump pharos_restore_check
```

Exit codes: 0 passed, 1 a check failed, 2 bad arguments, 3 row counts differ from `COMPARE_DB` (set
`COMPARE_DB=pharos` right after a backup; counts that changed since the dump are expected to differ).
Run this check after setting up backups and then regularly, for example monthly, and record the result.

## Restore after data loss

1. Stop the application services so nothing writes during the restore:
   `docker compose stop bot worker backup`.
2. Keep the damaged database for investigation if possible, for example
   `docker compose exec -T postgres pg_dump -U pharos -Fc pharos > damaged.dump`.
3. Recreate the database and restore the newest good dump:

   ```sh
   docker compose cp pharos-backups/pharos-20261201T031500Z.dump postgres:/tmp/restore.dump
   docker compose exec postgres dropdb -U pharos --if-exists pharos
   docker compose exec postgres createdb -U pharos pharos
   docker compose exec postgres pg_restore -U pharos --no-owner --no-privileges --exit-on-error -d pharos /tmp/restore.dump
   ```

   With a new VM, start only the `postgres` service first (`docker compose up -d postgres`).
4. Verify (see below), then start the services: `docker compose up -d`. The worker and bot apply any newer
   migrations at start.

### Verify a restore

- `docker compose exec postgres psql -U pharos -d pharos -c 'SELECT version_num FROM alembic_version'`
  shows the revision the dump was taken at (`0003` or newer).
- Row counts of `tg_user`, `watch_validator`, `watch_wallet` and `alert_subscription` match what you
  expect (compare with the `restore_check.sh` output for that dump).
- After start, `/admin status` shows the worker heartbeat, an indexed block that moves forward, the gate
  state, and the outbox backlog draining. The worker catches up from the restored cursor.
- A test user can run `/wallet` and `/positions` and sees "as of block" labels.

### Duplicates after a restore

The outbox deduplicates by `dedup_key`, but a dump does not contain rows created after it. After a restore:

- Changes after the dump are detected again when the worker catches up. Alerts for changes older than
  `MAX_ALERT_AGE_S` (default 2 h) are not resent; each affected user gets one "delayed changes" notice
  (Decision 4). Changes newer than that can be alerted a second time.
- Epoch-close digests for boundaries after the dump are treated the same way: older than `MAX_ALERT_AGE_S`
  means no digest, newer means it may be sent again.
- Messages that were pending in the outbox at dump time are sent after the restore if they were not sent
  before the loss; this can repeat a message that was sent after the dump.

## Rebuild without a backup

If no usable backup exists, start with an empty database. The worker writes a new baseline at the current
block and indexes from there; chain views work again after the first sweep. Users must start again
(`/start`, `/watch`, `/wallet add`), and approvals made only through `/approve_impl` must be repeated (or
listed in `APPROVED_IMPLEMENTATIONS`).

To keep user data but rebuild chain data, for example after chain-data corruption, restore only the
user tables from a dump into a freshly migrated, empty database before starting the worker:

```sh
docker compose stop bot worker
docker compose exec postgres dropdb -U pharos pharos
docker compose exec postgres createdb -U pharos pharos
docker compose run --rm --no-deps worker alembic upgrade head      # schema only, no worker loop
docker compose cp restore.dump postgres:/tmp/restore.dump
docker compose exec postgres pg_restore -U pharos --data-only --no-owner --exit-on-error -d pharos \
  -t tg_user -t watch_validator -t watch_wallet -t wallet_pool_manual -t alert_subscription /tmp/restore.dump
docker compose up -d
```

The worker then writes a new baseline. The first reconciliation of each tracked position is a silent
baseline, so no withdrawal alerts are sent for requests that already existed.
