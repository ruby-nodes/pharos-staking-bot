#!/bin/sh
# Verify that a dump restores: restore it into a scratch database, run sanity checks, report row counts,
# and drop the scratch database again. It never touches the live database.
#
# Usage: scripts/restore_check.sh <dump file> [scratch database name]
# Connection: libpq variables (PGHOST, PGPORT, PGUSER, PGPASSWORD). The user needs CREATEDB.
# COMPARE_DB  optional database to compare row counts with (for example the live database right after a dump;
#             counts can legitimately differ if it changed since)
# KEEP=1      keep the scratch database for manual inspection
set -eu

dump="${1:?usage: restore_check.sh <dump file> [scratch database]}"
scratch="${2:-pharos_restore_check}"
case "$scratch" in
    *[!a-z0-9_]*|'') echo "scratch database name must match [a-z0-9_]+" >&2; exit 2 ;;
esac
if [ "$scratch" = "${PGDATABASE:-}" ] || [ "$scratch" = "${COMPARE_DB:-}" ] || [ "$scratch" = "pharos" ]; then
    echo "refusing to use $scratch as the scratch database" >&2
    exit 2
fi

pg_restore --list "$dump" > /dev/null
dropdb --if-exists "$scratch"
createdb "$scratch"
cleanup() { if [ "${KEEP:-0}" != "1" ]; then dropdb --if-exists "$scratch"; fi; }
trap cleanup EXIT INT TERM

pg_restore --no-owner --no-privileges --exit-on-error --dbname="$scratch" "$dump"

TABLES="alembic_version baseline sync_cursor gate_state contract_implementation pool pool_snapshot epoch chain_event \
state_change withdrawal_request tg_user watch_validator watch_wallet wallet_pool_manual alert_subscription \
implementation_decision admin_audit notification_outbox epoch_digest"

counts() {
    for t in $TABLES; do
        printf '%s %s\n' "$t" "$(psql -X -q -At -v ON_ERROR_STOP=1 -d "$1" -c "SELECT count(*) FROM $t")"
    done
}

version="$(psql -X -q -At -v ON_ERROR_STOP=1 -d "$scratch" -c 'SELECT version_num FROM alembic_version')"
if [ -z "$version" ]; then
    echo "FAIL: no alembic_version in the restored database" >&2
    exit 1
fi
echo "restored schema revision: $version"
restored="$(counts "$scratch")"
echo "$restored"

status=0
if psql -X -q -At -d "$scratch" -c 'SELECT 1 FROM baseline' | grep -q 1; then
    cursor_ok="$(psql -X -q -At -v ON_ERROR_STOP=1 -d "$scratch" -c \
        "SELECT count(*) FROM sync_cursor c, baseline b WHERE c.name = 'logs' AND c.last_block >= b.block_number")"
    if [ "$cursor_ok" != "1" ]; then
        echo "FAIL: baseline present but the log cursor is missing or behind it" >&2
        status=1
    fi
fi
if [ -n "${COMPARE_DB:-}" ]; then
    source_counts="$(counts "$COMPARE_DB")"
    if [ "$source_counts" != "$restored" ]; then
        echo "WARN: row counts differ from $COMPARE_DB (expected only if it changed after the dump):" >&2
        tmpdir="$(mktemp -d)"
        printf '%s\n' "$source_counts" > "$tmpdir/source"
        printf '%s\n' "$restored" > "$tmpdir/restored"
        diff "$tmpdir/source" "$tmpdir/restored" >&2 || true
        rm -rf "$tmpdir"
        status=3
    fi
fi
if [ "$status" -eq 0 ]; then
    echo "restore check passed"
fi
exit "$status"
