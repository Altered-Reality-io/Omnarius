#!/usr/bin/env python3
"""
Read-only Redfish dump of a Dell iDRAC, to see what its firmware/licence returns
before building anything on it.

    python3 scripts/rfdump.py <idrac-ip> <user>      (asks for the password)

Follows only the system, storage (controllers, drives, volumes), power, thermal,
iDRAC and hardware event log pages, and saves each as JSON in ./redfish-<ip>/.
GET requests only; nothing on the iDRAC is changed.
"""
import base64
import getpass
import http.client
import json
import os
import re
import ssl
import sys
import time

if len(sys.argv) != 3:
    sys.exit(__doc__)
host, user = sys.argv[1], sys.argv[2]
auth = "Basic " + base64.b64encode(f"{user}:{getpass.getpass()}".encode()).decode()
ctx = ssl._create_unverified_context()  # one-off look; the real poller pins the iDRAC's cert
out = f"redfish-{host}"
os.makedirs(out, exist_ok=True)
seen = set()

WANT = re.compile(
    r"^/redfish/v1("
    r"|/Systems|/Chassis|/Managers"
    r"|/Systems/[^/]+(/Storage.*|/SimpleStorage.*)?"
    r"|/Chassis/[^/]+(/(Power|Thermal|PowerSubsystem|ThermalSubsystem).*)?"
    r"|/Managers/[^/]+(/LogServices(/Sel(/Entries)?)?)?"
    r")$"
)


conn = None


def get(path):
    """One kept-alive connection: iDRACs are slow (seconds per TLS handshake and per
    login check), so reconnecting for every page is what makes them time out."""
    global conn
    for attempt in range(3):
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(host, context=ctx, timeout=120)
            started = time.time()
            conn.request("GET", path, headers={"Authorization": auth, "Accept": "application/json"})
            response = conn.getresponse()
            body = response.read()
            if response.status != 200:
                print(f"  {path}: HTTP {response.status} {body[:200]!r}")
                return None
            print(f"  {time.time() - started:4.1f}s {path}")
            return json.loads(body)
        except (OSError, http.client.HTTPException) as e:  # timeouts, dropped connections
            print(f"  {path}: {e!r} (try {attempt + 1} of 3)")
            if conn is not None:
                conn.close()
            conn = None
    return None


def links(obj):
    """Every @odata.id anywhere in a response."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "@odata.id" and isinstance(value, str):
                yield value
            else:
                yield from links(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from links(value)


def crawl(path, depth=0):
    path = path.split("#")[0].rstrip("/") or "/redfish/v1"
    if path in seen or depth > 8 or not WANT.match(path):
        return
    seen.add(path)
    data = get(path)
    if data is None:
        return
    name = path.removeprefix("/redfish/v1").strip("/").replace("/", "__") or "root"
    with open(os.path.join(out, name + ".json"), "w") as f:
        json.dump(data, f, indent=1)
    for link in links(data):
        crawl(link, depth + 1)


crawl("/redfish/v1")
print(f"\n{len(seen)} pages in ./{out}/   pack them up: tar czf {out}.tgz {out}")
