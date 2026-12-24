"""
BitLocker recovery key vault. Threat model: someone gets a copy of the
database or a backup, or reads the server's disk. They should get nothing.

  - RSA-3072 key pair. Agents encrypt with the public key (OAEP, SHA-256).
  - The private key (PKCS#8 DER) is sealed with AES-256-GCM under a key
    derived from the techs' shared passphrase with scrypt.
  - The passphrase is never stored; every reveal asks for it and is logged.
  - The private key is sealed a second time under a random recovery code
    (shown once, kept on paper / in a password manager) so a forgotten passphrase can be
    reset. Using the code replaces it with a new one.

Lose both the passphrase and the recovery code and every stored key is gone,
by design.
"""

import base64
import hashlib
import os
import re
import secrets
from datetime import timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import RecoveryKeyAccess, Vault, VaultEvent

KDF_N = 2 ** 16          # scrypt cost: ~64 MB and a fraction of a second per attempt
MIN_PASSPHRASE = 12
MAX_FAILURES, FAILURE_WINDOW = 5, timedelta(minutes=15)
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I/O/0/1 to misread
CODE_GROUPS, CODE_GROUP_LEN = 6, 5                  # 30 chars = 150 bits


class WrongPassphrase(Exception):
    pass


class WrongRecoveryCode(Exception):
    pass


class TooManyAttempts(Exception):
    pass


class TooManyReveals(Exception):
    """This person has revealed as many different keys as one person may in a day."""


class UnreadableKey(Exception):
    """The passphrase was right but the stored ciphertext doesn't decrypt."""


UNREADABLE = "[stored key unreadable] "


def current():
    return Vault.objects.order_by("-created_at").first()


# AES-GCM associated data for a sealed vault key, kept on the vault (Vault.aad): a vault
# only opens with the exact bytes it was sealed with. New vaults get NEW_VAULT_AAD; vaults
# made before the field existed keep the value they were sealed with (migration 0030).
NEW_VAULT_AAD = "omnarius-vault"


def _aad(vault):
    return vault.aad.encode()


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def _derive(passphrase, salt, n):
    return Scrypt(salt=salt, length=32, n=n, r=8, p=1).derive(passphrase.encode())


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def _seal(private_key, passphrase, aad):
    salt, nonce = os.urandom(16), os.urandom(12)
    der = private_key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
    return salt, nonce, AESGCM(_derive(passphrase, salt, KDF_N)).encrypt(nonce, der, aad)


def new_recovery_code():
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_GROUPS * CODE_GROUP_LEN))
    return "-".join(raw[i:i + CODE_GROUP_LEN] for i in range(0, len(raw), CODE_GROUP_LEN))


def normalize_code(code):
    return re.sub(r"[^A-Z0-9]", "", code.upper())


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def _set_recovery(vault, private_key):
    """Seal the private key under a fresh recovery code; returns the code."""
    code = new_recovery_code()
    vault.recovery_salt, vault.recovery_nonce, vault.recovery_encrypted_private_key = _seal(
        private_key, normalize_code(code), _aad(vault))
    vault.recovery_kdf_n = KDF_N
    vault.recovery_created_at = timezone.now()
    return code


def log(kind, user=None, ip=None):
    VaultEvent.objects.create(kind=kind, user=user, ip_address=ip)


@transaction.atomic
@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def create(passphrase, user, ip=None):
    """Returns (vault, recovery_code). The code is never shown again."""
    if current():
        raise ValueError("a vault already exists")
    if len(passphrase) < MIN_PASSPHRASE:
        raise ValueError(f"passphrase must be at least {MIN_PASSPHRASE} characters")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    public_der = private_key.public_key().public_bytes(serialization.Encoding.DER,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo)
    salt, nonce, sealed = _seal(private_key, passphrase, NEW_VAULT_AAD.encode())
    vault = Vault(
        aad=NEW_VAULT_AAD,
        key_id=hashlib.sha256(public_der).hexdigest()[:16],
        public_key=private_key.public_key().public_bytes(serialization.Encoding.PEM,
                                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode(),
        encrypted_private_key=sealed, nonce=nonce, kdf_salt=salt, kdf_n=KDF_N, created_by=user,
    )
    code = _set_recovery(vault, private_key)
    vault.save()
    log(VaultEvent.Kind.CREATED, user, ip)
    log(VaultEvent.Kind.RECOVERY_GENERATED, user, ip)
    return vault, code


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def unlock(vault, passphrase):
    try:
        der = AESGCM(_derive(passphrase, bytes(vault.kdf_salt), vault.kdf_n)).decrypt(
            bytes(vault.nonce), bytes(vault.encrypted_private_key), _aad(vault))
    except InvalidTag:
        raise WrongPassphrase from None
    return serialization.load_der_private_key(der, password=None)


def _check_new(new):
    if len(new) < MIN_PASSPHRASE:
        raise ValueError(f"passphrase must be at least {MIN_PASSPHRASE} characters")


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def _set_passphrase(vault, private_key, new):
    vault.kdf_salt, vault.nonce, vault.encrypted_private_key = _seal(private_key, new, _aad(vault))
    vault.kdf_n = KDF_N
    vault.passphrase_changed_at = timezone.now()


def vault_failures(user):
    return VaultEvent.objects.filter(
        user=user, kind__in=[VaultEvent.Kind.RECOVERY_FAILED, VaultEvent.Kind.PASSPHRASE_FAILED],
        at__gte=timezone.now() - FAILURE_WINDOW).count()


PASSPHRASE_FIELDS = ["kdf_salt", "nonce", "encrypted_private_key", "kdf_n", "passphrase_changed_at"]
RECOVERY_FIELDS = ["recovery_salt", "recovery_nonce", "recovery_encrypted_private_key", "recovery_kdf_n",
                   "recovery_created_at"]


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def _locked_change(vault, open_key, change, fail_kind, fail_exc, user, ip):
    """Lock the vault row, re-read it, open its private key with `open_key(locked)`, then
    `change(locked, private_key)`. Two changes at once run one after the other on the
    current row, so neither can write back stale credentials, and a recovery code works
    once. The attempt limit is checked under the same lock, so guesses sent at once can't
    all slip under it; a failed attempt is logged in the transaction, which then commits
    (the error is raised after it), so the log survives."""
    with transaction.atomic():
        locked = Vault.objects.select_for_update().get(pk=vault.pk)
        if failures(user) >= MAX_FAILURES:
            raise TooManyAttempts
        try:
            private_key = open_key(locked)
        except InvalidTag:
            private_key = None
        if private_key is None:
            log(fail_kind, user, ip)
        else:
            result = change(locked, private_key)
    if private_key is None:
        raise fail_exc
    vault.refresh_from_db()
    return result


def _by_passphrase(passphrase):
    @sensitive_variables()
    def open_key(v):
        der = AESGCM(_derive(passphrase, bytes(v.kdf_salt), v.kdf_n)).decrypt(
            bytes(v.nonce), bytes(v.encrypted_private_key), _aad(v))
        return serialization.load_der_private_key(der, password=None)
    return open_key


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def change_passphrase(vault, old, new, user=None, ip=None):
    _check_new(new)

    def change(v, private_key):
        _set_passphrase(v, private_key, new)
        v.save(update_fields=PASSPHRASE_FIELDS)
        log(VaultEvent.Kind.PASSPHRASE_CHANGED, user, ip)

    _locked_change(vault, _by_passphrase(old), change, VaultEvent.Kind.PASSPHRASE_FAILED, WrongPassphrase, user, ip)


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def regenerate_recovery_code(vault, passphrase, user=None, ip=None):
    """New code (the old one stops working). Needs the current passphrase."""
    def change(v, private_key):
        code = _set_recovery(v, private_key)
        v.save(update_fields=RECOVERY_FIELDS)
        log(VaultEvent.Kind.RECOVERY_GENERATED, user, ip)
        return code

    return _locked_change(vault, _by_passphrase(passphrase), change, VaultEvent.Kind.PASSPHRASE_FAILED,
                          WrongPassphrase, user, ip)


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def reset_with_recovery_code(vault, code, new, user=None, ip=None):
    """The 'oh shit' button: recovery code -> new passphrase. The used code is
    replaced; returns the new one, which must be saved again."""
    _check_new(new)

    def open_key(v):
        if not v.has_recovery_code:
            raise InvalidTag
        der = AESGCM(_derive(normalize_code(code), bytes(v.recovery_salt), v.recovery_kdf_n)).decrypt(
            bytes(v.recovery_nonce), bytes(v.recovery_encrypted_private_key), _aad(v))
        return serialization.load_der_private_key(der, password=None)

    def change(v, private_key):
        _set_passphrase(v, private_key, new)
        new_code = _set_recovery(v, private_key)
        v.save(update_fields=PASSPHRASE_FIELDS + RECOVERY_FIELDS)
        log(VaultEvent.Kind.RECOVERY_USED, user, ip)
        log(VaultEvent.Kind.RECOVERY_GENERATED, user, ip)
        return new_code

    return _locked_change(vault, open_key, change, VaultEvent.Kind.RECOVERY_FAILED, WrongRecoveryCode, user, ip)


def agent_key():
    """The public key as the agent wants it: RSA modulus and exponent,
    base64 big-endian (.NET Framework can't import PEM)."""
    vault = current()
    if vault is None:
        return None
    numbers = serialization.load_pem_public_key(vault.public_key.encode()).public_numbers()

    def b64(value):
        return base64.b64encode(value.to_bytes((value.bit_length() + 7) // 8, "big")).decode()

    return {"key_id": vault.key_id, "n": b64(numbers.n), "e": b64(numbers.e)}


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def encrypt(text, vault=None):
    """What the agent does; used by tests and for keys entered by hand."""
    vault = vault or current()
    public_key = serialization.load_pem_public_key(vault.public_key.encode())
    return base64.b64encode(public_key.encrypt(text.encode(), OAEP)).decode()


def failures(user):
    """Wrong passphrases lately, on recovery keys and on the vault's own pages together (an
    unreadable stored key isn't the tech's fault)."""
    keys = RecoveryKeyAccess.objects.filter(user=user, success=False, unreadable=False, refused=False,
                                            at__gte=timezone.now() - FAILURE_WINDOW).count()
    return keys + vault_failures(user)


REVEAL_WINDOW = timedelta(hours=24)


def keys_revealed(user, since=None):
    """IDs of the different recovery keys this person revealed in the last 24 hours."""
    since = since or timezone.now() - REVEAL_WINDOW
    return set(RecoveryKeyAccess.objects.filter(user=user, success=True, at__gte=since)
               .values_list("recovery_key_id", flat=True))


def reveal_limit():
    from siteconfig import conf
    return conf.VAULT_REVEALS_PER_DAY


@sensitive_variables()  # passphrases, codes and keys stay out of error reports
def reveal(recovery_key, passphrase, *, user, reason, ip=None):
    """Decrypt one recovery password. Every attempt, right or wrong, is logged. One person
    can reveal only so many different keys a day (a stolen login can't empty the vault);
    halfway there, and at the limit, the admins get a ticket."""
    error, text = None, None
    with transaction.atomic():
        # One reveal at a time per vault, so two at once can't both slip under the limits.
        Vault.objects.select_for_update().filter(key_id=recovery_key.vault_key_id).first()
        if failures(user) >= MAX_FAILURES:
            raise TooManyAttempts
        revealed = keys_revealed(user)
        new = recovery_key.pk not in revealed
        if new and len(revealed) >= reveal_limit():
            RecoveryKeyAccess.objects.create(recovery_key=recovery_key, user=user, reason=reason[:255],
                                             ip_address=ip, success=False, refused=True)
            alert_reveals(user, revealed, refused=recovery_key, ip=ip)
            error = TooManyReveals()
        else:
            try:
                text = _reveal(recovery_key, passphrase, user=user, reason=reason, ip=ip)
            except (WrongPassphrase, UnreadableKey) as exc:
                error = exc  # raised after the commit, so the logged attempt is kept
            else:
                if new and len(revealed) + 1 >= max(1, reveal_limit() // 2):
                    alert_reveals(user, revealed | {recovery_key.pk}, ip=ip)
    if error:
        raise error
    return text


def alert_reveals(user, revealed, *, refused=None, ip=None):
    """A ticket for the admins: who has been revealing BitLocker keys, which, and why. At
    most one per person per kind (halfway, limit reached) in 24 hours."""
    from tickets.models import Ticket
    from tickets.services import create_ticket
    kind = "limit reached" if refused else "unusually many"
    summary = f"BitLocker keys: {kind} ({user})"[:255]
    since = timezone.now() - REVEAL_WINDOW
    if Ticket.objects.filter(source=Ticket.Source.SECURITY, summary=summary, created_at__gte=since).exists():
        return None
    rows = (RecoveryKeyAccess.objects.filter(user=user, at__gte=since)
            .select_related("recovery_key__device").order_by("at"))
    lines = [f"{a.at:%b %d %H:%M} {a.recovery_key.device} {a.recovery_key.volume} "
             f"{'revealed' if a.success else 'refused (daily limit)' if a.refused else 'wrong passphrase'}, from {a.ip_address or '?'}: \"{a.reason}\""
             for a in rows]
    head = (f"{user} has revealed {len(revealed)} different BitLocker recovery keys in the last 24 hours "
            f"(the limit is {reveal_limit()} a day).")
    if refused:
        head += f" They were just refused another ({refused.device}, from {ip or '?'})."
    body = (f"{head}\n\nIf that wasn't expected, disable the account and change its password, and check "
            f"those PCs. The limit is on Admin -> Settings.\n\n" + "\n".join(lines))
    return create_ticket(summary=summary, description=body, requester=None, created_by=None,
                         source=Ticket.Source.SECURITY, priority=Ticket.Priority.HIGH)


def _reveal(recovery_key, passphrase, *, user, reason, ip=None):
    vault = Vault.objects.filter(key_id=recovery_key.vault_key_id).first()
    try:
        if vault is None:
            raise WrongPassphrase
        private_key = unlock(vault, passphrase)
    except WrongPassphrase:
        RecoveryKeyAccess.objects.create(recovery_key=recovery_key, user=user, reason=reason[:255], ip_address=ip,
                                         success=False)
        raise
    try:
        text = private_key.decrypt(base64.b64decode(recovery_key.ciphertext, validate=True), OAEP).decode()
    except (ValueError, UnicodeDecodeError):  # binascii.Error is a ValueError
        RecoveryKeyAccess.objects.create(recovery_key=recovery_key, user=user, reason=(UNREADABLE + reason)[:255],
                                         ip_address=ip, success=False, unreadable=True)
        raise UnreadableKey from None
    RecoveryKeyAccess.objects.create(recovery_key=recovery_key, user=user, reason=reason[:255], ip_address=ip)
    return text


def ciphertext_ok(ciphertext, key_id):
    """Could this be a recovery password encrypted by one of our vaults? (Base64 of
    exactly one RSA block, for a vault we have.) Can't prove it's the right password."""
    vault = Vault.objects.filter(key_id=key_id).first() if key_id else None
    if vault is None:
        return False
    try:
        raw = base64.b64decode(ciphertext, validate=True)
    except ValueError:
        return False
    return len(raw) == serialization.load_pem_public_key(vault.public_key.encode()).key_size // 8
