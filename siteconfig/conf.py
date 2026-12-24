"""Settings an admin can change on the Settings page (or the first-run wizard sets).

Read them as `conf.MAIL_MODE` instead of `settings.MAIL_MODE`. Where a value comes from:

1. The server environment: HELPDESK_<NAME> set and not blank. It always wins, and the
   page shows it locked ("set by the server"). An install that keeps everything in
   .env runs exactly as before.
2. A value saved on the Settings page (an Option row). Secrets are stored encrypted
   with a key derived from SECRET_KEY, so a database dump alone doesn't give them away.
3. The default from config/settings.py (which also carries test overrides).

Wrap a request or a mail poll in `cached()` to read the table once instead of per value.
"""

import base64
import contextvars
import json
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.test.testcases import DatabaseOperationForbidden as NoDatabase
from django.views.decorators.debug import sensitive_variables

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Spec:
    kind: str = "str"  # str, int, bool, choice, list, domain
    choices: tuple = ()
    secret: bool = False
    once: bool = False  # set once (wizard or manage.py), then read-only on the page
    follows: tuple = field(default_factory=tuple)  # unset: worked out from these, see DERIVED
    env_from: tuple = ()  # unset: settings.py works it out from these in .env, and it's locked too
    low: int = 0  # int: the smallest and largest it may be
    high: int = 10**9


SPECS = {
    "ORG_NAME": Spec(),
    # Mail
    "MAIL_MODE": Spec("choice", ("off", "shadow", "live")),
    "MAIL_BACKEND": Spec("choice", ("", "graph", "imap")),
    "MAIL_MAILBOX": Spec(),
    # Never worked out from a mailbox saved on the page: it's chosen once, on purpose.
    "MAIL_INTERNAL_DOMAIN": Spec("domain", once=True, env_from=("MAIL_MAILBOX",)),
    "MAIL_STAFF_AUTH": Spec("choice", ("strict", "lenient")),
    "TWO_FACTOR_REQUIRED": Spec("choice", ("admins", "techs", "off")),
    "DUO_API_HOST": Spec(),
    "DUO_CLIENT_ID": Spec(),
    "DUO_CLIENT_SECRET": Spec(secret=True),
    "DUO_USERNAME": Spec("choice", ("username", "email")),
    "MAIL_DONE_FOLDER": Spec(),
    "MAIL_TICKET_MAIL": Spec("choice", ("on_close", "immediately")),
    "MAIL_LIVE_SENDERS": Spec("list"),
    "MAIL_POLL_SECONDS": Spec("int", low=10),
    "MAIL_BACKFILL_HOURS": Spec("int"),
    "MAIL_FROM_NAME": Spec(),
    # Microsoft 365 (Graph)
    "MAIL_TENANT": Spec(),
    "MAIL_CLIENT": Spec(),
    "MAIL_CLIENT_SECRET": Spec(secret=True),
    # IMAP + SMTP
    "MAIL_IMAP_HOST": Spec(),
    "MAIL_IMAP_PORT": Spec("int", low=1, high=65535),
    "MAIL_IMAP_TLS": Spec("choice", ("ssl", "starttls"), follows=("MAIL_IMAP_PORT",)),
    "MAIL_USER": Spec(follows=("MAIL_MAILBOX",)),
    "MAIL_PASSWORD": Spec(secret=True),
    "MAIL_SMTP_HOST": Spec(follows=("MAIL_IMAP_HOST",)),
    "MAIL_SMTP_PORT": Spec("int", low=1, high=65535),
    "MAIL_SMTP_TLS": Spec("choice", ("starttls", "ssl"), follows=("MAIL_SMTP_PORT",)),
    "MAIL_SMTP_USER": Spec(follows=("MAIL_USER",)),
    "MAIL_SMTP_PASSWORD": Spec(secret=True, follows=("MAIL_PASSWORD",)),
    "MAIL_SENT_FOLDER": Spec(),
    "MAIL_SAVE_SENT": Spec("bool"),
    "MAIL_AUTH_SERV_ID": Spec(),
    # Agents
    "AGENT_ENROLLMENT_KEY": Spec(secret=True),
    "AGENT_AUTO_APPROVE_KNOWN_SERIAL": Spec("bool"),
    "AGENT_MAX_PENDING": Spec("int"),
    "AGENT_MAX_PENDING_REPORT": Spec("int"),
    "AGENT_REPORT_MINUTES": Spec("int", low=1),
    "AGENT_CHECKIN_SECONDS": Spec("int", low=10),
    "LEGACY_AGENT_KEY": Spec(secret=True),
    # Assets
    "WARRANTY_REMIND_DAYS": Spec("int"),
    "VAULT_REVEALS_PER_DAY": Spec("int", low=1),
}

# For a setting nobody set: what it is when the settings it follows were set on the page.
DERIVED = {
    "MAIL_IMAP_TLS": lambda get: "ssl" if get("MAIL_IMAP_PORT") == 993 else "starttls",
    "MAIL_USER": lambda get: get("MAIL_MAILBOX"),
    "MAIL_SMTP_HOST": lambda get: get("MAIL_IMAP_HOST"),
    "MAIL_SMTP_TLS": lambda get: "ssl" if get("MAIL_SMTP_PORT") == 465 else "starttls",
    "MAIL_SMTP_USER": lambda get: get("MAIL_USER"),
    "MAIL_SMTP_PASSWORD": lambda get: get("MAIL_PASSWORD"),
}

ENV = "env"
SAVED = "saved"
DEFAULT = "default"

_rows = contextvars.ContextVar("siteconfig_rows", default=None)
_table_ready = False


def env_name(name):
    return f"HELPDESK_{name}"


def from_env(name):
    """Is this one set in the server environment (and so locked on the page)?"""
    return bool(os.environ.get(env_name(name), "").strip())


def env_locked(name, saved):
    """Set in .env, or (not saved) worked out by settings.py from what is: the internal
    domain of a server whose .env has the mailbox but not the domain."""
    return from_env(name) or (name not in saved and any(from_env(f) for f in SPECS[name].env_from))


# ---- encryption -------------------------------------------------------------------------

def _key():
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"omnarius-settings",
                info=b"siteconfig v1").derive(settings.SECRET_KEY.encode())


@sensitive_variables("text")
def encrypt(name, text):
    nonce = os.urandom(12)
    sealed = AESGCM(_key()).encrypt(nonce, text.encode(), name.encode())
    return {"enc": base64.b64encode(nonce + sealed).decode()}


_unreadable_said = set()


@sensitive_variables()
def decrypt(name, stored):
    """The secret, or None if it can't be read (SECRET_KEY changed: enter it again)."""
    try:
        raw = base64.b64decode(stored["enc"])
        return AESGCM(_key()).decrypt(raw[:12], raw[12:], name.encode()).decode()
    except (InvalidTag, KeyError, TypeError, ValueError):
        if name not in _unreadable_said:  # once per process, not every poll
            _unreadable_said.add(name)
            log.warning("saved %s can't be decrypted (was SECRET_KEY changed?); enter it again on the "
                        "Settings page", name)
        return None


def unreadable(name):
    """Saved, but can't be decrypted with this SECRET_KEY."""
    stored = _saved().get(name)
    return SPECS[name].secret and stored is not None and decrypt(name, stored) is None


# ---- reading ----------------------------------------------------------------------------

def _load():
    global _table_ready
    from .models import Option
    # Any other database error is raised, not read as "nothing saved": that would quietly
    # put back defaults an admin turned off (auto-approving agents, say).
    try:
        if not _table_ready:
            if Option._meta.db_table not in connection.introspection.table_names():
                return {}  # before `migrate`
            _table_ready = True
        return {o.name: o.value for o in Option.objects.all()}
    except NoDatabase:
        return {}  # no database here (a test without one): the defaults


def _saved():
    rows = _rows.get()
    return rows if rows is not None else _load()


@contextmanager
def cached():
    """Read the saved settings once for everything inside (a request, a mail poll)."""
    token = _rows.set(_load())
    try:
        yield
    finally:
        _rows.reset(token)


def refresh():
    """Read the table again, after a save that was rolled back."""
    rows = _rows.get()
    if rows is not None:
        rows.clear()
        rows.update(_load())


def coerce(name, value):
    """The value in its proper form; ValueError if it can't be one. The page, the wizard
    and manage.py all save through here, so they all check the same things."""
    spec = SPECS[name]
    if spec.kind == "int":
        number = int(value)
        if not spec.low <= number <= spec.high:
            raise ValueError(f"{name} must be {spec.low} or more" if spec.high == 10**9
                             else f"{name} must be from {spec.low} to {spec.high}")
        return number
    if spec.kind == "bool":
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    if spec.kind == "list":
        items = value if isinstance(value, list) else str(value or "").split(",")
        return [str(s).strip().lower() for s in items if str(s).strip()]
    text = str(value if value is not None else "").strip()
    if spec.kind == "choice":
        text = text.lower()
        if text not in spec.choices:
            raise ValueError(f"{name} must be one of {', '.join(c or '(blank)' for c in spec.choices)}")
    if spec.kind == "domain":
        text = text.lower().lstrip("@")
        if text and ("@" in text or "." not in text or any(c.isspace() for c in text)):
            raise ValueError("just the domain, e.g. example.com")
    return text


@sensitive_variables("value", "stored")
def resolve(name, saved=None):
    """(value, where it came from): ENV, SAVED or DEFAULT."""
    if name not in SPECS:
        raise AttributeError(name)
    saved = _saved() if saved is None else saved
    if env_locked(name, saved):
        return getattr(settings, name, ""), ENV
    if name not in saved:
        if SPECS[name].follows and any(resolve(f, saved)[1] == SAVED for f in SPECS[name].follows):
            return DERIVED[name](lambda other: resolve(other, saved)[0]), SAVED
        return getattr(settings, name, ""), DEFAULT
    stored = saved[name]
    if SPECS[name].secret:
        value = decrypt(name, stored) if isinstance(stored, dict) else None
        return (value or ""), SAVED
    try:
        return coerce(name, stored), SAVED
    except ValueError:  # saved before a check was added: as if not saved
        return getattr(settings, name, ""), DEFAULT


def get(name):
    return resolve(name)[0]


def __getattr__(name):
    if name in SPECS:
        return get(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---- writing ----------------------------------------------------------------------------

class Locked(Exception):
    pass


@sensitive_variables("value", "stored")
def save(name, value, user=None, *, allow_once=False):
    """Save a value from the Settings page or the wizard. Settings set in the server
    environment can't be saved over; a set-once setting only by the wizard/manage.py.
    ValueError if the value isn't a good one."""
    from .models import Option
    spec = SPECS[name]
    if from_env(name):
        raise Locked(f"{name} is set by the server environment ({env_name(name)})")
    if spec.once and not allow_once and env_locked(name, _saved()):
        raise Locked(f"{name} comes from the server environment; change it on the server "
                     f"(manage.py setting {name.lower()})")
    stored = encrypt(name, str(value or "")) if spec.secret else coerce(name, value)
    if spec.kind == "domain" and not stored:
        raise ValueError(f"{name} can't be blank (manage.py setting --clear removes it)")
    json.dumps(stored)
    if spec.once and not allow_once:
        try:  # one row only, even when two admins save at once
            with transaction.atomic():
                Option.objects.create(name=name, value=stored, updated_by=user)
        except IntegrityError:
            raise Locked(f"{name} can only be changed on the server (manage.py setting {name.lower()})") from None
    else:
        Option.objects.update_or_create(name=name, defaults={"value": stored, "updated_by": user})
    rows = _rows.get()
    if rows is not None:
        rows[name] = stored


def clear(name):
    """Back to the default (or to what it follows)."""
    from .models import Option
    Option.objects.filter(name=name).delete()
    rows = _rows.get()
    if rows is not None:
        rows.pop(name, None)
