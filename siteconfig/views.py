import logging
import secrets
from datetime import timezone as dt_timezone

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from accounts.decorators import admin_required
from tickets.views import queue_counts

from . import conf, setup
from .layout import CHOICE_LABELS, SECTIONS
from .models import Option, SetupCode

log = logging.getLogger(__name__)


def certificate():
    """The Graph certificate on the server, if there is one: what the page can say about it."""
    from mail.graph import has_cert
    if not has_cert():
        return None
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        with open(settings.MAIL_CERT, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        return {"thumbprint": cert.fingerprint(hashes.SHA1()).hex().upper(),
                "expires": cert.not_valid_after_utc.astimezone(dt_timezone.utc)}
    except Exception as exc:  # the page still loads if the file can't be read
        return {"error": f"{type(exc).__name__}: {exc}"}


SECRETS = [name for name, spec in conf.SPECS.items() if spec.secret]


@sensitive_variables("value", "shown")
def fields(posted=None):
    """The page's fields. After a failed save, `posted` keeps what the admin typed."""
    rows = {o.name: o for o in Option.objects.select_related("updated_by")}
    out = []
    for key, title, intro, items in SECTIONS:
        section = {"key": key, "title": title, "intro": intro, "fields": []}
        for name, label, help_text in items:
            spec = conf.SPECS[name]
            value, where = conf.resolve(name)
            row = rows.get(name)
            shown = ", ".join(value) if isinstance(value, list) else value
            if posted is not None and where != conf.ENV and not spec.secret:
                if spec.kind == "bool" and f"{name}__present" in posted:
                    shown = bool(posted.get(name))
                elif spec.kind != "bool" and name in posted:
                    shown = posted[name]
            suggest = ""
            if name == "MAIL_INTERNAL_DOMAIN" and not value:
                suggest = conf.MAIL_MAILBOX.rpartition("@")[2]
            section["fields"].append({
                "name": name, "label": label, "help": help_text, "kind": spec.kind, "secret": spec.secret,
                "value": "" if spec.secret else shown,  # secrets never go to the template
                "suggest": suggest, "low": spec.low, "high": spec.high,
                "is_set": bool(value),
                "unreadable": spec.secret and conf.unreadable(name),
                "locked": where == conf.ENV,
                "set_once": spec.once and where != conf.ENV and row is not None,
                "saved": row is not None and where != conf.ENV,
                "follows": bool(spec.follows) and row is None,
                "env": conf.env_name(name),
                "choices": [(c, CHOICE_LABELS.get(name, {}).get(c, c or "(blank)")) for c in spec.choices],
                "changed": row,
            })
        out.append(section)
    return out


def problem(name, exc):
    """A ValueError from conf.coerce, said for the page."""
    text = str(exc).removeprefix(f"{name} ")
    if text.startswith("invalid literal"):
        return "A whole number, please."
    return text[:1].upper() + text[1:] + "."


@sensitive_variables("post", "raw", "value", "changes")
def apply(post, user):
    """Save what changed. Returns {name: error}; nothing is saved if anything is wrong."""
    errors, changes = {}, []
    for _, _, _, items in SECTIONS:
        for name, _, _ in items:
            spec = conf.SPECS[name]
            value, where = conf.resolve(name)
            if where == conf.ENV:
                continue
            if spec.secret:
                if post.get(f"{name}__clear"):
                    changes.append((name, None))
                elif post.get(name, ""):
                    changes.append((name, post[name]))
                continue
            if spec.kind == "bool":
                if name + "__present" not in post:
                    continue
                new = bool(post.get(name))
                if new != value:
                    changes.append((name, new))
                continue
            if name not in post:
                continue
            raw = post.get(name, "").strip()
            current = ", ".join(value) if isinstance(value, list) else str(value)
            if raw == current:
                continue
            if spec.once and Option.objects.filter(name=name).exists():
                errors[name] = "Set once already; change it on the server (manage.py setting)."
                continue
            if raw == "" and spec.kind in ("str", "list"):
                changes.append((name, None))  # back to the default, or to what it follows
                continue
            if raw == "" and spec.kind == "domain":
                continue
            try:
                conf.coerce(name, raw)
            except ValueError as exc:
                errors[name] = problem(name, exc)
                continue
            changes.append((name, raw))
    if errors:
        return errors
    name = None
    try:
        with transaction.atomic():
            for name, value in changes:
                if value is None:
                    conf.clear(name)
                else:
                    conf.save(name, value, user)
    except (conf.Locked, ValueError) as exc:
        conf.refresh()  # the cached rows had the rolled-back values
        return {name: str(exc)}
    except Exception:
        conf.refresh()
        raise
    if changes:
        log.info("settings changed by %s: %s", user, ", ".join(name for name, _ in changes))
    return {}


def test_mail():
    """[(ok, what)]: sign in to the mail server(s) without reading or sending anything."""
    from mail import backend
    if reason := backend.missing():
        return [(False, reason)]
    results = []
    mailbox = None
    try:
        mailbox = backend.Mailbox()
        if backend.kind() == "imap":
            folders = mailbox.folders()
            results.append((True, f"IMAP: signed in to {conf.MAIL_IMAP_HOST} as {conf.MAIL_USER}; "
                                  f"{len(folders)} folders"))
            with mailbox._smtp():  # signs in; closed even if QUIT fails
                pass
            results.append((True, f"SMTP: signed in to {conf.MAIL_SMTP_HOST}:{conf.MAIL_SMTP_PORT}"))
        else:
            folders = mailbox.folders()
            results.append((True, f"Microsoft 365: signed in; {conf.MAIL_MAILBOX} has {len(folders)} folders"))
    except Exception as exc:
        results.append((False, f"{type(exc).__name__}: {exc}"[:400]))
    finally:
        backend.close_mailbox(mailbox)
    return results


@sensitive_post_parameters(*SECRETS)
@sensitive_variables("key", "shown_key")
@admin_required
@never_cache
def site_settings(request):
    errors = {}
    posted = None
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "new_enrollment_key":
            if conf.from_env("AGENT_ENROLLMENT_KEY"):
                messages.error(request, "The enrollment key is set on the server (.env).")
            else:
                key = secrets.token_urlsafe(32)
                conf.save("AGENT_ENROLLMENT_KEY", key, request.user)
                log.info("new agent enrollment key made by %s", request.user)
                # Shown once on the page the redirect lands on, so a refresh can't make another.
                request.session["shown_enrollment_key"] = key
            return redirect("site_settings")
        errors = apply(request.POST, request.user)
        if not errors:
            # A Duo change ends sessions verified against the old Duo setup. Not this one: the
            # admin who saved it stays signed in, to test it or put it right.
            from accounts.middleware import mark_verified
            mark_verified(request, request.user)
            if action == "test":
                for ok, what in test_mail():
                    (messages.success if ok else messages.error)(request, what)
            else:
                messages.success(request, "Settings saved.")
            return redirect("site_settings")
        messages.error(request, "Nothing was saved: fix the fields marked below.")
        posted = request.POST
    shown_key = request.session.pop("shown_enrollment_key", None)
    return render(request, "siteconfig/settings.html", {
        "sections": fields(posted),
        "errors": errors,
        "shown_key": shown_key,
        "certificate": certificate(),
        "counts": queue_counts(request.user),
        "nav": "site_settings",
    })


@sensitive_variables("post", "password")
def first_run_problems(post):
    """{field: problem} for the first-run form (the code is checked separately)."""
    from accounts.models import User
    errors = {}
    username = post.get("username", "").strip()
    try:
        if not username:
            raise ValidationError("Pick a username.")
        User.username_validator(username)
        if len(username) > User._meta.get_field("username").max_length:
            raise ValidationError("That's too long.")
        if User.objects.filter(username__iexact=username).exists():
            raise ValidationError("That username is taken.")
    except ValidationError as exc:
        errors["username"] = " ".join(exc.messages)
    if len(post.get("display_name", "").strip()) > User._meta.get_field("display_name").max_length:
        errors["display_name"] = "That's too long."
    email = post.get("email", "").strip()
    if len(email) > User._meta.get_field("email").max_length:
        errors["email"] = "That's too long."
    elif email:
        try:
            validate_email(email)
        except ValidationError:
            errors["email"] = "That isn't an email address."
    password = post.get("password1", "")
    if password != post.get("password2", ""):
        errors["password2"] = "The two passwords don't match."
    else:
        try:
            validate_password(password, User(username=username, email=email))
        except ValidationError as exc:
            errors["password1"] = " ".join(exc.messages)
    domain = post.get("domain", "").strip()
    if domain:
        try:
            conf.coerce("MAIL_INTERNAL_DOMAIN", domain)
        except ValueError as exc:
            errors["domain"] = problem("MAIL_INTERNAL_DOMAIN", exc)
    return errors


@sensitive_post_parameters("code", "password1", "password2")
@sensitive_variables("post", "password")
@never_cache
def first_run(request):
    """The first-run wizard: the code from the server log, then the first admin, the
    organisation name and the internal domain, all saved together. Mail is set up next,
    on the Settings page, where it can be tested."""
    from accounts.models import User
    if setup.admin_exists():
        return redirect("queue")
    domain_where = conf.resolve("MAIL_INTERNAL_DOMAIN")
    # Set already (in .env, or saved before: a reopened setup after every admin was
    # removed) stays as it is; the wizard only fills it in when nobody has.
    domain_locked = domain_where[1] != conf.DEFAULT
    org_locked = conf.from_env("ORG_NAME")
    errors = {}
    if request.method == "POST":
        post = request.POST
        if reason := setup.check(post.get("code", "")):
            errors["code"] = reason
        else:
            errors = first_run_problems(post)
        if not errors:
            with transaction.atomic():
                row = SetupCode.objects.select_for_update().first()
                if setup.admin_exists():  # someone else just finished it
                    return redirect("login")
                # Checked again under the lock: the code may have been replaced meanwhile.
                if reason := setup.problem(row, post.get("code", "")):
                    errors["code"] = reason
                else:
                    user = finish_setup(post, row, org_locked, domain_locked)
            if not errors:
                log.warning("first-run setup done: %s is the first admin", user.username)
                login(request, user, backend="django.contrib.auth.backends.ModelBackend")
                mail_next = reverse("site_settings") + "#mail"
                from accounts import twofactor
                if twofactor.required(user) and not twofactor.uses_duo(user):
                    # Admins need two-factor sign-in (the default), so the gate would send them
                    # there anyway: say so, and come back to mail after it.
                    request.session["after_two_factor"] = mail_next
                    messages.success(request, "You're set up. First, two-factor sign-in: admins need it here. "
                                              "Then Admin \u2192 Settings, the Mail section.")
                    return redirect("two_factor")
                messages.success(request, "You're set up. Next: mail. Fill in the Mail section and use Save and "
                                          "test mail." + (" Mail stays off until you switch it on there."
                                                          if conf.MAIL_MODE == "off" else ""))
                return redirect(mail_next)
    keep = {k: request.POST.get(k, "") for k in ("username", "display_name", "email", "org_name", "domain")} \
        if request.method == "POST" else {"org_name": conf.ORG_NAME if conf.ORG_NAME != "IT" else ""}
    return render(request, "siteconfig/first_run.html", {  # the code is never sent back
        "open": SetupCode.objects.exists(),
        "errors": errors, "keep": keep,
        "org_locked": org_locked, "org_name": conf.ORG_NAME,
        "domain_locked": domain_locked, "domain": domain_where[0],
    })


@sensitive_variables("post")
def finish_setup(post, row, org_locked, domain_locked):
    """Inside the locked transaction: the admin, the settings, and the code used up."""
    from accounts.models import User
    user = User.objects.create_superuser(  # an admin, and staff for Django's admin
        post["username"].strip(), post.get("email", "").strip(), post["password1"],
        display_name=post.get("display_name", "").strip())
    if not org_locked and post.get("org_name", "").strip():
        conf.save("ORG_NAME", post["org_name"], user)
    if not domain_locked and post.get("domain", "").strip():
        conf.save("MAIL_INTERNAL_DOMAIN", post["domain"], user)  # set-once rules apply, as on the page
    row.delete()
    return user
