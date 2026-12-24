#!/bin/sh
# Install, update or remove the Omnarius agent on a Linux machine (systemd).
#
#   sudo ./install.sh --server https://helpdesk.example.com --key ENROLLMENT_KEY [--ca /path/ca.pem]
#   sudo ./install.sh                  update the agent; keeps the config and its enrollment
#   sudo ./install.sh --uninstall      remove it (the machine stays in Omnarius until a tech deletes it)
set -eu

LIB=/usr/local/lib/omnarius-agent
CONF_DIR=/etc/omnarius-agent
CONF=$CONF_DIR/agent.conf
STATE=/var/lib/omnarius-agent
UNIT=/etc/systemd/system/omnarius-agent.service
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "install.sh: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root (sudo)"
command -v systemctl >/dev/null || die "needs systemd"

SERVER= KEY= CA= UNINSTALL=
while [ $# -gt 0 ]; do
    case "$1" in
        --server) SERVER=${2:?}; shift 2 ;;
        --key) KEY=${2:?}; shift 2 ;;
        --ca) CA=${2:?}; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        *) die "unknown option: $1" ;;
    esac
done

if [ -n "$UNINSTALL" ]; then
    systemctl disable --now omnarius-agent.service 2>/dev/null || true
    rm -f "$UNIT" /usr/local/sbin/omnarius-agent
    rm -rf "$LIB" "$CONF_DIR" "$STATE"
    systemctl daemon-reload
    echo "Removed. Delete or revoke the machine on the Agents page if it should go from Omnarius too."
    exit 0
fi

# RHEL 8 ships Python only as platform-python unless python3 is installed.
PYTHON=$(command -v python3 || true)
[ -n "$PYTHON" ] || { [ -x /usr/libexec/platform-python ] && PYTHON=/usr/libexec/platform-python; } \
    || die "needs Python 3.6 or later"
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 6))' || die "needs Python 3.6 or later"

if [ ! -f "$CONF" ]; then
    [ -n "$SERVER" ] && [ -n "$KEY" ] || die "first install needs --server and --key"
fi
case "$SERVER" in ""|https://*) ;; *) die "--server must be an https:// address" ;; esac

install -d -m 755 "$LIB"
install -m 755 "$HERE/omnarius-agent.py" "$LIB/omnarius-agent.py"
[ -f "$HERE/README.md" ] && install -m 644 "$HERE/README.md" "$LIB/README.md"
ln -sf "$LIB/omnarius-agent.py" /usr/local/sbin/omnarius-agent
install -d -m 700 "$CONF_DIR" "$STATE"

# The CA is copied next to the config: the service can't see /tmp (PrivateTmp) or other
# places it isn't given, so a path given on the command line may vanish for it.
if [ -n "$CA" ]; then
    [ -f "$CA" ] || die "--ca: no such file: $CA"
    install -m 644 "$CA" "$CONF_DIR/ca.pem"
    CA="$CONF_DIR/ca.pem"
fi

if [ -n "$SERVER" ] || [ -n "$KEY" ] || [ -n "$CA" ]; then
    # The enrollment key is a shared secret: the file is root-only.
    old_server= old_key= old_ca=
    if [ -f "$CONF" ]; then
        old_server=$(sed -n 's/^server_url=//p' "$CONF")
        old_key=$(sed -n 's/^enrollment_key=//p' "$CONF")
        old_ca=$(sed -n 's/^ca_file=//p' "$CONF")
    fi
    umask 077
    {
        echo "# Omnarius agent. Changes take effect on: systemctl restart omnarius-agent"
        echo "server_url=${SERVER:-$old_server}"
        echo "enrollment_key=${KEY:-$old_key}"
        [ -n "${CA:-$old_ca}" ] && echo "ca_file=${CA:-$old_ca}"
    } > "$CONF"
    chmod 600 "$CONF"
fi

sed "s#@PYTHON@#$PYTHON#" "$HERE/omnarius-agent.service" > "$UNIT"
chmod 644 "$UNIT"
systemctl daemon-reload
systemctl enable omnarius-agent.service >/dev/null
systemctl restart omnarius-agent.service
echo "Installed omnarius-agent $("$PYTHON" "$LIB/omnarius-agent.py" version)."
echo "It enrolls within about a minute and a half. Follow it with: journalctl -u omnarius-agent -f"
