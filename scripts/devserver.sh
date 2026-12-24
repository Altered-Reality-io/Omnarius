#!/usr/bin/env bash
# The tech UI for local development on http://127.0.0.1:8000 (auto-reload).
set -euo pipefail
cd "$(dirname "$0")/.."
source .env.dev
exec uv run python manage.py runserver 127.0.0.1:8000
