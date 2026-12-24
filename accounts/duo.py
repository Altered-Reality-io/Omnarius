"""Duo two-factor sign-in through Duo's Universal Prompt (OIDC, signed with the client
secret), without Duo's SDK: what it does is small. After the password: a health check, then
the browser goes to Duo with a signed request; Duo sends it back with a code, which is
swapped for a signed result that names the person. Docs: duo.com/docs/oauthapi."""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode

import httpx
from django.views.decorators.debug import sensitive_variables

from siteconfig import conf

log = logging.getLogger(__name__)

HOST = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*\.(duosecurity|duofederal)\.com$")
TIMEOUT = 10
LEEWAY = 60  # seconds of clock difference allowed on Duo's result


class DuoError(Exception):
    """Duo couldn't be reached, or answered something we don't accept."""


def configured():
    return bool(conf.DUO_CLIENT_ID and conf.DUO_CLIENT_SECRET and HOST.match(conf.DUO_API_HOST.lower()))


def username(user):
    return (user.email if conf.DUO_USERNAME == "email" and user.email else user.get_username()).lower()


# ---- JWT, HS512 only ----------------------------------------------------------------------

def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@sensitive_variables("secret")
def jwt_encode(claims, secret):
    head = _b64(json.dumps({"alg": "HS512", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signature = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha512).digest()
    return f"{head}.{body}.{_b64(signature)}"


@sensitive_variables("secret")
def jwt_decode(token, secret):
    try:
        head, body, signature = token.split(".")
        if json.loads(_unb64(head)).get("alg") != "HS512":
            raise DuoError("unexpected signature type")
        expected = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha512).digest()
        if not hmac.compare_digest(expected, _unb64(signature)):
            raise DuoError("bad signature")
        return json.loads(_unb64(body))
    except DuoError:
        raise
    except Exception as exc:
        raise DuoError(f"unreadable result: {type(exc).__name__}") from None


# ---- the flow ---------------------------------------------------------------------------------

def _url(path):
    return f"https://{conf.DUO_API_HOST.lower()}{path}"


def _assertion(audience):
    now = int(time.time())
    return jwt_encode({"iss": conf.DUO_CLIENT_ID, "sub": conf.DUO_CLIENT_ID, "aud": audience, "exp": now + 300,
                       "iat": now, "jti": secrets.token_urlsafe(27)}, conf.DUO_CLIENT_SECRET)


def _post(path, data):
    try:
        response = httpx.post(_url(path), data=data, timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise DuoError(f"can't reach Duo: {type(exc).__name__}") from None
    try:
        answer = response.json()
    except ValueError:
        raise DuoError(f"Duo answered {response.status_code}, not JSON") from None
    if response.status_code != 200:
        raise DuoError(f"Duo said {response.status_code}: {answer.get('message') or answer.get('error') or ''}"
                       f" {answer.get('message_detail') or answer.get('error_description') or ''}".strip())
    return answer


def health_check():
    url = _url("/oauth/v1/health_check")
    answer = _post("/oauth/v1/health_check", {"client_id": conf.DUO_CLIENT_ID, "client_assertion": _assertion(url)})
    if answer.get("stat") != "OK":
        raise DuoError(f"Duo isn't available: {answer.get('message') or answer}")


def start(user, redirect_uri):
    """(URL to send the browser to, state, nonce). Keep state and nonce in the session."""
    health_check()
    state, nonce = secrets.token_urlsafe(36), secrets.token_urlsafe(36)
    now = int(time.time())
    request = jwt_encode({
        "scope": "openid", "redirect_uri": redirect_uri, "client_id": conf.DUO_CLIENT_ID,
        "iss": conf.DUO_CLIENT_ID, "aud": _url(""), "exp": now + 300, "iat": now, "state": state,
        "nonce": nonce, "response_type": "code", "duo_uname": username(user), "use_duo_code_attribute": True,
    }, conf.DUO_CLIENT_SECRET)
    query = urlencode({"response_type": "code", "client_id": conf.DUO_CLIENT_ID, "request": request})
    return _url(f"/oauth/v1/authorize?{query}"), state, nonce


def finish(user, duo_code, redirect_uri, nonce):
    """Swap Duo's code for its signed result, and check it's an allow for this person.
    Raises DuoError otherwise."""
    if not duo_code or len(duo_code) > 1000:
        raise DuoError("no code from Duo")
    url = _url("/oauth/v1/token")
    answer = _post("/oauth/v1/token", {
        "grant_type": "authorization_code", "code": duo_code, "redirect_uri": redirect_uri,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": _assertion(url),
    })
    claims = jwt_decode(str(answer.get("id_token") or ""), conf.DUO_CLIENT_SECRET)
    now = time.time()
    if claims.get("aud") != conf.DUO_CLIENT_ID or claims.get("iss") != url:
        raise DuoError("result not meant for us")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] + LEEWAY < now:
        raise DuoError("result expired")
    if not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise DuoError("result for another sign-in")
    if str(claims.get("preferred_username") or "").lower() != username(user):
        raise DuoError("result for another person")
    status = (claims.get("auth_result") or {}).get("status")
    if status != "allow":
        raise DuoError(f"Duo said {status or 'no'}")
    return claims
