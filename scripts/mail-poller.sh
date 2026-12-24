#!/usr/bin/env bash
# Email-in poller for local development (mode comes from .env.dev; shadow there).
set -euo pipefail
cd "$(dirname "$0")/.."
source .env.dev
export PYTHONUNBUFFERED=1  # print each decision as it happens
exec uv run python manage.py mail_poll "$@"
