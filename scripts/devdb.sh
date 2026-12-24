#!/usr/bin/env bash
# Throwaway dev Postgres in a user-owned folder: 127.0.0.1:5433, no system service.
#   scripts/devdb.sh start|stop|status|nuke
set -euo pipefail
PGDATA="${PGDATA:-$(cd "$(dirname "$0")/../.." && pwd)/pgdata}"
MEDIA="${HELPDESK_MEDIA_ROOT:-$(dirname "$PGDATA")/media}"

case "${1:-status}" in
  start)  pg_ctl -D "$PGDATA" -l "$PGDATA/server.log" -w start ;;
  stop)   pg_ctl -D "$PGDATA" -w stop ;;
  status) pg_ctl -D "$PGDATA" status ;;
  nuke)
    read -rp "Delete $PGDATA and $MEDIA (all imported work data)? Type 'nuke': " ok
    [[ $ok == nuke ]] || { echo "aborted"; exit 1; }
    pg_ctl -D "$PGDATA" -w stop 2>/dev/null || true
    rm -rf -- "$PGDATA" "$MEDIA"
    echo "gone" ;;
  *) echo "usage: $0 start|stop|status|nuke"; exit 2 ;;
esac
