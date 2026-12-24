#!/bin/sh
# Picks how the proxy gets its certificate, then runs Caddy. deploy/Caddyfile imports
# /etc/caddy/modes/<part>-$TLS_MODE.caddy, so the Caddyfile itself stays one file.
#   HELPDESK_TLS_MODE   cloudflare | acme | internal | files | proxy   (blank: worked out below)
set -eu
die() { echo "proxy: $*" >&2; exit 1; }

mode=${HELPDESK_TLS_MODE:-}
if [ -z "$mode" ]; then
    if [ -n "${CF_API_TOKEN:-}" ]; then mode=cloudflare      # installs from before the setting
    elif [ -f /certs/cert.pem ]; then mode=files
    else mode=internal; fi
fi
case "$mode" in
    cloudflare|acme)
        case "${HELPDESK_TLS:-}" in *@*) ;; *) die "HELPDESK_TLS_MODE=$mode needs HELPDESK_TLS = an email address for Let's Encrypt" ;; esac
        [ "$mode" = acme ] || [ -n "${CF_API_TOKEN:-}" ] || die "HELPDESK_TLS_MODE=cloudflare needs CF_API_TOKEN" ;;
    files)
        [ -f /certs/cert.pem ] && [ -f /certs/key.pem ] || die "HELPDESK_TLS_MODE=files needs deploy/certs/cert.pem and key.pem" ;;
    internal|proxy) ;;
    *) die "HELPDESK_TLS_MODE must be cloudflare, acme, internal, files or proxy (not '$mode')" ;;
esac
[ -n "${HELPDESK_HOSTNAME:-}" ] || die "set HELPDESK_HOSTNAME"

export TLS_MODE="$mode"
# Behind another proxy, only that proxy may say who the client is: trusting every LAN
# address would let any PC on it claim any address (sign-in limits, logs, LEGACY_ALLOW).
# So proxy mode needs it named; "private_ranges" still works, for those who want it.
[ "$mode" != proxy ] || [ -n "${HELPDESK_TRUSTED_PROXIES:-}" ] || die "HELPDESK_TLS_MODE=proxy needs HELPDESK_TRUSTED_PROXIES = the address of the proxy in front (e.g. 192.168.1.5)"
export HELPDESK_TRUSTED_PROXIES="${HELPDESK_TRUSTED_PROXIES:-private_ranges}"
case "$HELPDESK_TRUSTED_PROXIES" in *[!0-9A-Za-z_.:/\ ]*) die "HELPDESK_TRUSTED_PROXIES: addresses or CIDRs separated by spaces" ;; esac
if [ "$mode" = proxy ]; then export SITE_ADDRESS="http://$HELPDESK_HOSTNAME"; else export SITE_ADDRESS="$HELPDESK_HOSTNAME"; fi
# Old Spiceworks agents: only when LEGACY_HOSTNAME is set (their name, e.g. sw.example.com),
# and only from HELPDESK_LEGACY_ALLOW (default: private addresses). Their reports carry no
# credential, just the PC's serial.
if [ -n "${LEGACY_HOSTNAME:-}" ]; then
    export LEGACY=on
    allow=$(printf %s "${HELPDESK_LEGACY_ALLOW:-}" | tr ',' ' ')
    case "$allow" in *[!0-9A-Fa-f.:/\ ]*) [ "$(echo $allow | tr A-Z a-z)" = any ] || die "HELPDESK_LEGACY_ALLOW: address ranges separated by spaces, or any" ;; esac
    if [ -z "$(echo $allow)" ]; then
        export LEGACY_FROM=private_ranges
    elif [ "$(echo $allow | tr A-Z a-z)" = any ]; then
        export LEGACY_FROM="0.0.0.0/0 ::/0"
        echo "proxy: WARNING: HELPDESK_LEGACY_ALLOW=any: anyone who knows a PC's serial number can post inventory as that PC" >&2
    else
        export LEGACY_FROM="$allow"
    fi
else
    export LEGACY=off LEGACY_FROM=private_ranges
fi
echo "proxy: certificate mode $TLS_MODE, Spiceworks agents $LEGACY" >&2
exec "$@"
