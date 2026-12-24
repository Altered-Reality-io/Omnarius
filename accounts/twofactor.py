"""Two-factor sign-in with an authenticator app (TOTP, RFC 6238): Duo Mobile, Microsoft or
Google Authenticator, Bitwarden, 1Password... After the password, a 6-digit code from the
app. Who has to use it: the TWO_FACTOR_REQUIRED setting (admins, all techs, or nobody);
anyone else may turn it on. Recovery codes, an admin reset (Django admin) and
`manage.py reset_2fa` for a lost phone."""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

from django.db import transaction
from django.utils import timezone

from siteconfig import conf

from .models import RecoveryCode, TwoFactor

STEP = 30          # seconds per code
DIGITS = 6
DRIFT = 1          # codes one step either side are accepted (phone clocks drift)
RECOVERY_CODES = 10
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I


def required(user):
    """Must this person use two-factor sign-in?"""
    who = conf.TWO_FACTOR_REQUIRED
    return bool(user.is_authenticated and (who == "techs" and user.is_tech or who == "admins" and user.is_admin))


def enrolled(user):
    return TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).exists()


def uses_duo(user):
    from . import duo
    return required(user) and duo.configured()


def generation(user):
    """A fingerprint of how this person proves who they are: their password, their app
    (which one, set up when) and the Duo account they're checked against, if any. A
    waiting sign-in and a verified session carry it; when it changes (a reset, a new
    password, another Duo setup) both stop counting."""
    from siteconfig import conf

    from . import duo
    app = TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).values_list("pk", "confirmed_at").first()
    who = f"{conf.DUO_API_HOST}|{conf.DUO_CLIENT_ID}|{duo.username(user)}" if uses_duo(user) else "-"
    raw = f"{user.get_session_auth_hash()}|{app}|{who}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def needs_step(user):
    """Is there a second step after the password? An authenticator app set up, or Duo."""
    return enrolled(user) or uses_duo(user)


# ---- codes -------------------------------------------------------------------------------

def _secret_name(user):
    return f"totp:{user.pk}"


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def secret_of(two_factor):
    """The base32 secret, or None if it can't be read (SECRET_KEY changed)."""
    return conf.decrypt(_secret_name(two_factor.user), two_factor.secret)


def code_at(secret, step):
    key = base64.b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10 ** DIGITS).zfill(DIGITS)


def _digits(code):
    return "".join(c for c in str(code or "") if c.isdigit())


def check_code(two_factor, code, now=None):
    """Is this a good code, never used before? Uses it up if so. Locks the row, so the same
    code sent twice at once only works once."""
    code = _digits(code)
    if len(code) != DIGITS:
        return False
    step_now = int((now or time.time()) // STEP)
    with transaction.atomic():
        row = TwoFactor.objects.select_for_update().get(pk=two_factor.pk)
        secret = secret_of(row)
        if secret is None:
            return False
        for step in range(step_now - DRIFT, step_now + DRIFT + 1):
            if step > row.last_step and hmac.compare_digest(code_at(secret, step), code):
                row.last_step = step
                row.save(update_fields=["last_step"])
                two_factor.last_step = step
                return True
    return False


def start(user):
    """A new, unconfirmed secret (replacing any unfinished one). Returns the TwoFactor."""
    TwoFactor.objects.filter(user=user, confirmed_at__isnull=True).delete()
    return TwoFactor.objects.create(user=user, secret=conf.encrypt(_secret_name(user), new_secret()))


def setup_uri(two_factor):
    """otpauth:// link for the QR code: what the app shows is the issuer and the username."""
    issuer = "Omnarius" + (f" ({conf.ORG_NAME})" if conf.ORG_NAME else "")
    label = quote(f"{issuer}:{two_factor.user.get_username()}")
    return f"otpauth://totp/{label}?" + urlencode({"secret": secret_of(two_factor), "issuer": issuer,
                                                   "digits": DIGITS, "period": STEP})


def confirm(two_factor, code):
    """First good code: turn it on. Returns the recovery codes to show once, or None."""
    if not check_code(two_factor, code):
        return None
    two_factor.confirmed_at = timezone.now()
    two_factor.save(update_fields=["confirmed_at"])
    return new_recovery_codes(two_factor.user)


def turn_off(user):
    TwoFactor.objects.filter(user=user).delete()
    RecoveryCode.objects.filter(user=user).delete()


# ---- recovery codes ----------------------------------------------------------------------

def _normal(code):
    return "".join(c for c in str(code or "").upper() if c.isalnum())


def _hash(code):
    return hashlib.sha256(_normal(code).encode()).hexdigest()


def new_recovery_codes(user):
    """Replace the person's recovery codes. Returns them, shown once (only hashes are kept)."""
    codes = []
    for _ in range(RECOVERY_CODES):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    with transaction.atomic():
        RecoveryCode.objects.filter(user=user).delete()
        RecoveryCode.objects.bulk_create(RecoveryCode(user=user, code_hash=_hash(c)) for c in codes)
    return codes


def use_recovery_code(user, code):
    if len(_normal(code)) != 10:
        return False
    with transaction.atomic():
        row = (RecoveryCode.objects.select_for_update()
               .filter(user=user, code_hash=_hash(code), used_at__isnull=True).first())
        if row is None:
            return False
        row.used_at = timezone.now()
        row.save(update_fields=["used_at"])
    return True


def recovery_left(user):
    return RecoveryCode.objects.filter(user=user, used_at__isnull=True).count()


def qr_svg(text):
    from inventory.printing import qr_svg as make
    return make(text)
