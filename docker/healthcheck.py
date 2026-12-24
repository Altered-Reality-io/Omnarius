"""Container health: the login page answers. Sent with an allowed Host header,
because Django rejects 127.0.0.1 unless it's in HELPDESK_ALLOWED_HOSTS."""
import os
import sys
import urllib.request

host = (os.environ.get("HELPDESK_ALLOWED_HOSTS") or os.environ.get("HELPDESK_HOSTNAME")
        or "localhost").split(",")[0].strip()
request = urllib.request.Request("http://127.0.0.1:8000/login/", headers={"Host": host})
try:
    urllib.request.urlopen(request, timeout=5)
except Exception as exc:
    print(exc)
    sys.exit(1)
