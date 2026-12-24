#!/usr/bin/env bash
# HTTPS endpoint for testing agents against this dev box: gunicorn with the
# self-signed cert in dev-tls/, on the address given (your LAN address, so a test PC can reach it):
#   scripts/agent-test-server.sh 192.168.1.20:8443 Agents pin the cert with
#   CertSha256 = $(openssl x509 -in dev-tls/cert.pem -noout -fingerprint -sha256)
# The UI is still the runserver on 127.0.0.1:8000 (gunicorn serves no static files).
set -euo pipefail
cd "$(dirname "$0")/.."
source .env.dev
exec uv run gunicorn config.wsgi --bind "${1:?usage: scripts/agent-test-server.sh <lan-ip>:8443}" \
  --certfile dev-tls/cert.pem --keyfile dev-tls/key.pem \
  --workers 2 --access-logfile - --error-logfile -
