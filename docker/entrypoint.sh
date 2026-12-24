#!/bin/sh
# web    = migrate, then gunicorn (only this one migrates, so containers never race)
# worker = the support-mailbox poller (if HELPDESK_MAIL_MODE is on) + hourly jobs (reminder tickets)
# anything else is run as-is, e.g. `docker compose run --rm app python manage.py createsuperuser`
set -e
case "$1" in
  web)
    python manage.py migrate --noinput
    python manage.py setup_code  # a new install: prints the one-time code for /setup/
    exec gunicorn config.wsgi --bind 0.0.0.0:8000 --workers "${GUNICORN_WORKERS:-3}" \
      --forwarded-allow-ips='*' --access-logfile - --error-logfile - \
      --no-control-socket
    ;;
  worker)
    exec python manage.py worker
    ;;
  *)
    exec "$@"
    ;;
esac
