#!/usr/bin/env bash
# Nightly backup of the production stack (run from the compose folder by the
# systemd timer in deploy/). Database dump + uploaded files, kept 14 days here.
# Copy BACKUP_DIR off this VM too: a VM snapshot is not a backup.
#
# The dump contains the BitLocker keys, but only encrypted: useless without the
# vault passphrase or recovery code, which must live outside this server (a password manager, paper).
set -euo pipefail
cd "$(dirname "$0")/.."
BACKUP_DIR=${BACKUP_DIR:-/srv/helpdesk-backups}
KEEP_DAYS=${KEEP_DAYS:-14}
umask 077
mkdir -p "$BACKUP_DIR"

# One backup or restore at a time for this stack, whoever starts it (the timer, an admin by
# hand before an upgrade): two at once could pair a dump with files the other removed.
# restore.sh holds the lock already when it calls this for its "before" copy.
if [ -z "${BACKUP_LOCK_HELD:-}" ]; then
  exec 9>>.backup.lock
  flock -n 9 || { echo "another backup or restore is running for this stack; try again later" >&2; exit 1; }
fi
stamp=$(date +%Y%m%d-%H%M%S)
for f in "db-$stamp.dump" "media-$stamp.tgz"; do
  [ ! -e "$BACKUP_DIR/$f" ] || { echo "$BACKUP_DIR/$f exists already; not overwriting it" >&2; exit 1; }
done

# In the app's container, or in a one-off copy of it when the app is stopped (a restore
# that failed halfway leaves it stopped, and has to be able to run again).
in_app() {
  if [ -n "$(docker compose ps -q --status running app)" ]; then
    docker compose exec -T app "$@"
  else
    docker compose run --rm --no-deps -T --entrypoint "$1" app "${@:2}"
  fi
}

# Database first, then files. Deleting an attachment only queues its file; the files leave
# the disk in cleanup_media below, after both captures. So every file the dump names is
# in the archive (one uploaded in between is a harmless extra). Nothing is published
# until both have succeeded.
docker compose exec -T db pg_dump -U helpdesk -d helpdesk -Fc > "$BACKUP_DIR/db-$stamp.dump.part"
in_app tar czf - -C /data/media --exclude='./.restore-*' --exclude='./.last-backup' . > "$BACKUP_DIR/media-$stamp.tgz.part"
mv -n "$BACKUP_DIR/media-$stamp.tgz.part" "$BACKUP_DIR/media-$stamp.tgz"
mv -n "$BACKUP_DIR/db-$stamp.dump.part" "$BACKUP_DIR/db-$stamp.dump"
if [ -n "${BACKUP_BEFORE_RESTORE:-}" ]; then
  # restore.sh's copy of what's there now: no cleanup (the database may be the one being
  # restored over), no copying off, and it doesn't count as the nightly backup.
  echo "backup ok: db-$stamp.dump media-$stamp.tgz"
  exit 0
fi
in_app python manage.py cleanup_media

find "$BACKUP_DIR" -name 'db-*.dump' -mtime +"$KEEP_DAYS" -delete
find "$BACKUP_DIR" -name 'media-*.tgz' -mtime +"$KEEP_DAYS" -delete
if [ -n "${BACKUP_COPY_TO:-}" ]; then
  rsync -a --delete "$BACKUP_DIR"/ "$BACKUP_COPY_TO"/
fi
# All done: tell the app (admins get a warning if this goes three days without happening).
in_app sh -c 'date -u +%Y-%m-%dT%H:%M:%SZ > /data/media/.last-backup' 
echo "backup ok: db-$stamp.dump media-$stamp.tgz"
