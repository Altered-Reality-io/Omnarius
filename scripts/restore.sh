#!/usr/bin/env bash
# Restore a backup made by backup.sh into the running stack. Replaces ALL data.
#   scripts/restore.sh /srv/helpdesk-backups/db-20261104-023000.dump [/srv/helpdesk-backups/media-20261104-023000.tgz]
#
# Safe against a bad backup: both files are checked before anything changes, a backup of
# the current state is taken first, the database restore is all-or-nothing, and the
# current uploaded files are moved aside (not deleted) only after the new ones unpacked.
# If it fails, the app and worker stay stopped; fix the cause and run the same command again.
set -euo pipefail
cd "$(dirname "$0")/.."
dump=${1:?usage: restore.sh DB_DUMP [MEDIA_TGZ]}
media=${2:-}
[ -f "$dump" ] || { echo "no such file: $dump"; exit 1; }
[ -z "$media" ] || [ -f "$media" ] || { echo "no such file: $media"; exit 1; }
# The same lock as backup.sh: no nightly backup in the middle of this.
exec 9>>.backup.lock
flock -n 9 || { echo "a backup or restore is running for this stack; try again when it's done"; exit 1; }
stamp=$(date +%Y%m%d-%H%M%S)

echo "Checking $dump ..."
docker compose exec -T db pg_restore -l < "$dump" > /dev/null || { echo "not a readable pg_dump file: $dump"; exit 1; }
if [ -n "$media" ]; then
  echo "Checking $media ..."
  tar tzf "$media" > /dev/null || { echo "not a readable .tgz: $media"; exit 1; }
fi

# From a script or a non-interactive ssh, answer on stdin: echo RESTORE | scripts/restore.sh ...
answer=
read -r -p "This replaces the helpdesk database${media:+ and uploaded files}. Type RESTORE to continue: " answer || true
[ "$answer" = "RESTORE" ] || { echo "aborted: nothing restored (type RESTORE to go ahead)" >&2; exit 1; }

echo "Backing up the current state first ..."
BACKUP_DIR=${BACKUP_DIR:-/srv/helpdesk-backups}/pre-restore-$stamp BACKUP_LOCK_HELD=1 BACKUP_BEFORE_RESTORE=1 \
  scripts/backup.sh

docker compose stop app worker
trap 'echo "FAILED: app and worker are stopped. The current state was saved to the pre-restore-'"$stamp"' backup."' ERR

# One transaction: if any part fails, the database is exactly as it was. The schema is
# emptied first rather than pg_restore --clean, which can't drop tables newer than the dump
# (rolling back after an upgrade: their foreign keys block it).
# The whole dump is read into SQL before the database is touched: a dump that breaks halfway
# must stop here, not hand psql half a restore to commit.
docker compose exec -T db sh -c 'set -e; sql=$(mktemp); trap "rm -f $sql" EXIT
  pg_restore --no-owner -f "$sql"
  { echo "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"; cat "$sql"; } \
    | psql -U helpdesk -d helpdesk -q -v ON_ERROR_STOP=1 --single-transaction' < "$dump"

if [ -n "$media" ]; then
  # Unpack beside the live files, then swap. The old files stay in /data/media/.restore-old-<stamp>.
  docker compose run --rm --no-deps -T --entrypoint sh app -c '
    set -e
    new=/data/media/.restore-new-'"$stamp"' old=/data/media/.restore-old-'"$stamp"'
    mkdir "$new" "$old"
    tar xzf - -C "$new"
    find /data/media -mindepth 1 -maxdepth 1 ! -name ".restore-*" ! -name ".last-backup" -exec mv {} "$old"/ \;
    find "$new" -mindepth 1 -maxdepth 1 -exec mv {} /data/media/ \;
    rmdir "$new"' < "$media"
  echo "previous uploaded files kept in the media volume at .restore-old-$stamp (delete once happy)"
fi
trap - ERR
docker compose start app worker
echo "restored from $dump${media:+ and $media}"
