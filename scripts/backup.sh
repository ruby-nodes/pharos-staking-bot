#!/bin/sh
# Logical backup of the Pharos bot database with rotation. POSIX sh; runs in the postgres:16-alpine image
# (the `backup` Compose service) or on any host with PostgreSQL 16 client tools.
#
# Connection: the standard libpq variables PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE (default pharos).
# BACKUP_DIR        directory for dump files (default /backups)
# BACKUP_KEEP_DAYS  delete dumps older than this many days; the newest dump is always kept (default 14)
#
# Output: $BACKUP_DIR/pharos-YYYYmmddTHHMMSSZ.dump (pg_dump custom format). The archive is checked with
# pg_restore --list before it replaces nothing and before old dumps are rotated.
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
DB="${PGDATABASE:-pharos}"

case "$KEEP_DAYS" in
    ''|*[!0-9]*) echo "BACKUP_KEEP_DAYS must be a whole number of days" >&2; exit 2 ;;
esac

mkdir -p "$BACKUP_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
final="$BACKUP_DIR/pharos-$stamp.dump"
tmp="$BACKUP_DIR/.pharos-$stamp.dump.partial"
trap 'rm -f "$tmp"' EXIT INT TERM

pg_dump --format=custom --no-owner --no-privileges --dbname="$DB" --file="$tmp"
pg_restore --list "$tmp" > /dev/null
chmod 600 "$tmp"
mv "$tmp" "$final"
trap - EXIT INT TERM

# Rotation: only after a verified new dump exists, and never the dump just written.
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'pharos-*.dump' -mtime +"$KEEP_DAYS" ! -name "pharos-$stamp.dump" \
    -exec rm -f {} \; -exec echo "rotated out: {}" \;

echo "backup written: $final ($(wc -c < "$final") bytes)"
