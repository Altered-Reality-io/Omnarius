"""
Settings come from the environment so the same code runs on a dev box and
the production VM. The server's are listed in deploy/env.example; the rest are set in
the browser (Admin -> Settings) and listed in siteconfig/conf.py.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None):
    return os.environ.get(name, default)


def env_bool(name, default=False):
    return env(name, str(default)).lower() in ("1", "true", "yes", "on")


DEBUG = env_bool("HELPDESK_DEBUG", False)
SECRET_KEY = env("HELPDESK_SECRET_KEY") or (
    "dev-only-insecure-key" if DEBUG else None
)
if not SECRET_KEY:
    raise RuntimeError("HELPDESK_SECRET_KEY must be set when HELPDESK_DEBUG is off")

# The helpdesk's name (and the old Spiceworks one) is all an install has to give: the
# allowed hosts and the CSRF origin follow from it unless set on their own.
HOSTNAME = env("HELPDESK_HOSTNAME", "").strip()
LEGACY_HOSTNAME = env("LEGACY_HOSTNAME", "").strip()  # the old Spiceworks agents' name; blank = off
_names = [n for n in (HOSTNAME, LEGACY_HOSTNAME) if n]
ALLOWED_HOSTS = [h.strip() for h in (env("HELPDESK_ALLOWED_HOSTS") or ",".join(_names) or "localhost,127.0.0.1").split(",")
                 if h.strip()]
CSRF_TRUSTED_ORIGINS = [o.strip() for o in (env("HELPDESK_CSRF_ORIGINS") or (f"https://{HOSTNAME}" if HOSTNAME else ""))
                        .split(",") if o.strip()]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "accounts",
    "tickets",
    "inventory",
    "agents",
    "reports",
    "mail",
    "siteconfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",  # static files from the app itself; no shared volume
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "accounts.middleware.TwoFactorGate",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "siteconfig.middleware.SettingsOnce",
    "siteconfig.middleware.FirstRun",
]

# Content Security Policy: scripts only from our own files (no inline script, no eval), so
# text that slips into a page (an email body, say) can't run. Inline style attributes are
# allowed: they can't run code, and the templates use them. Attachments and other responses
# that set their own, stricter policy keep it.
from django.utils.csp import CSP  # noqa: E402

SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE],
    "img-src": [CSP.SELF, "data:", "blob:"],
    "font-src": [CSP.SELF],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "form-action": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
}

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "agents.context_processors.agents",
                "mail.context_processors.mail",
                "config.context_processors.app_version",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("HELPDESK_DB_NAME", "helpdesk"),
        "USER": env("HELPDESK_DB_USER", "helpdesk"),
        "PASSWORD": env("HELPDESK_DB_PASSWORD", "helpdesk"),
        "HOST": env("HELPDESK_DB_HOST", "localhost"),
        "PORT": env("HELPDESK_DB_PORT", "5433"),
    }
}

AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "queue"
LOGOUT_REDIRECT_URL = "login"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("HELPDESK_TIME_ZONE", "America/New_York")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
# Uploaded files are never served from MEDIA_URL: attachments and device files go
# through login-checked views.
MEDIA_URL = "media/"
MEDIA_ROOT = Path(env("HELPDESK_MEDIA_ROOT", BASE_DIR / "media"))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage" if not DEBUG
                    else "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# Behind the Caddy proxy (see deploy/). Only the proxy can reach the app, so its
# X-Forwarded-Proto is trusted.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
if not DEBUG:
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    # Caddy redirects http -> https itself. HSTS stays off until the certificate
    # setup is final (a wrong HSTS header locks browsers out for its whole lifetime).
    SILENCED_SYSTEM_CHECKS = ["security.W004", "security.W008"]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": env("HELPDESK_LOG_LEVEL", "INFO")},
    # httpx logs every Graph request at INFO (with its delta token), which buries the
    # worker's own lines. Failures still show.
    "loggers": {name: {"level": "WARNING"} for name in ("httpx", "httpcore")},
}

# Inventory agents. The enrollment key is passed to our agent's MSI (ENROLLMENTKEY=); it
# only gets a PC into the approval queue, which AGENT_MAX_PENDING caps. The legacy
# key is Spiceworks' configuration.remote_agent_key, which the old Spiceworks agents
# still sign their registration with.
# What the sidebar shows under the Omnarius name.
ORG_NAME = env("HELPDESK_ORG_NAME", "IT")

# Most settings below can also be changed on the admin Settings page (siteconfig/conf.py);
# a value set here always wins and shows there as locked.
AGENT_ENROLLMENT_KEY = env("HELPDESK_AGENT_ENROLLMENT_KEY", "")
# Off by default: a PC's serial and UUID are what the agent says they are, so with this on
# anyone holding the enrollment key can claim an asset that has no agent yet. Worth turning
# on for a rollout (Settings), and off again after.
AGENT_AUTO_APPROVE_KNOWN_SERIAL = env_bool("HELPDESK_AGENT_AUTO_APPROVE_KNOWN_SERIAL", False)
AGENT_MAX_PENDING = int(env("HELPDESK_AGENT_MAX_PENDING", "200"))
AGENT_MAX_PENDING_REPORT = int(env("HELPDESK_AGENT_MAX_PENDING_REPORT", str(4 * 1024 * 1024)))
AGENT_REPORT_MINUTES = int(env("HELPDESK_AGENT_REPORT_MINUTES", "1440"))
AGENT_CHECKIN_SECONDS = int(env("HELPDESK_AGENT_CHECKIN_SECONDS", "300"))
LEGACY_AGENT_KEY = env("HELPDESK_LEGACY_AGENT_KEY", "")
LEGACY_AGENT_PORT = int(env("HELPDESK_LEGACY_AGENT_PORT", "62443"))
# Where old Spiceworks agents may report from. Their reports carry no credential (only the
# PC's serial), so by default only private addresses (LAN, VPN). Address ranges separated by
# spaces or commas, or "any" (not advised: see deploy/README.md). The proxy applies it too.
LEGACY_ALLOW = env("HELPDESK_LEGACY_ALLOW", "")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Email-in from the support shared mailbox via Microsoft Graph (see deploy/MAIL.md).
# off = poller refuses to run; shadow = log decisions, touch nothing; live = act.
MAIL_MODE = env("HELPDESK_MAIL_MODE", "off").lower()
MAIL_TENANT = env("HELPDESK_MAIL_TENANT", "")
MAIL_CLIENT = env("HELPDESK_MAIL_CLIENT", "")
MAIL_CLIENT_SECRET = env("HELPDESK_MAIL_CLIENT_SECRET", "")  # instead of the certificate
MAIL_MAILBOX = env("HELPDESK_MAIL_MAILBOX", "")
MAIL_CERT = env("HELPDESK_MAIL_CERT", "")  # PEM certificate uploaded to the Entra app
MAIL_KEY = env("HELPDESK_MAIL_KEY", "")  # its private key; keep it out of the repo
# graph (Microsoft 365) or imap (IMAP to read, SMTP to send). Blank: graph when the Graph settings
# are there, imap when an IMAP host is.
MAIL_BACKEND = env("HELPDESK_MAIL_BACKEND", "").strip().lower()
MAIL_IMAP_HOST = env("HELPDESK_MAIL_IMAP_HOST", "")
MAIL_IMAP_PORT = int(env("HELPDESK_MAIL_IMAP_PORT", "993"))
MAIL_IMAP_TLS = env("HELPDESK_MAIL_IMAP_TLS", "ssl" if MAIL_IMAP_PORT == 993 else "starttls").lower()
MAIL_USER = env("HELPDESK_MAIL_USER", "") or MAIL_MAILBOX  # the login, if not the address itself
MAIL_PASSWORD = env("HELPDESK_MAIL_PASSWORD", "")
MAIL_SMTP_HOST = env("HELPDESK_MAIL_SMTP_HOST", "") or MAIL_IMAP_HOST
MAIL_SMTP_PORT = int(env("HELPDESK_MAIL_SMTP_PORT", "587"))
MAIL_SMTP_TLS = env("HELPDESK_MAIL_SMTP_TLS", "ssl" if MAIL_SMTP_PORT == 465 else "starttls").lower()
MAIL_SMTP_USER = env("HELPDESK_MAIL_SMTP_USER", "") or MAIL_USER
MAIL_SMTP_PASSWORD = env("HELPDESK_MAIL_SMTP_PASSWORD", "") or MAIL_PASSWORD
MAIL_SENT_FOLDER = env("HELPDESK_MAIL_SENT_FOLDER", "")  # blank: the folder the server marks as Sent
MAIL_SAVE_SENT = env_bool("HELPDESK_MAIL_SAVE_SENT", True)  # off if the server files sent mail itself
MAIL_FROM_NAME = env("HELPDESK_MAIL_FROM_NAME", "")
# IMAP + strict only: also trust this receiving server's own "dmarc=pass" for our domain. Only for
# a server that removes Authentication-Results headers claiming its name from incoming mail.
MAIL_AUTH_SERV_ID = env("HELPDESK_MAIL_AUTH_SERV_ID", "")
# Senders at this domain are staff and get an account on first mail. Default: the mailbox's own domain.
MAIL_INTERNAL_DOMAIN = env("HELPDESK_MAIL_INTERNAL_DOMAIN", MAIL_MAILBOX.rpartition("@")[2]).strip().lower().lstrip("@")
# strict (default): mail from the internal domain counts as staff only with positive proof
# from the delivering system (Exchange marked it Internal; on IMAP, our server wrote that the
# sender logged in). Anything else waits in Triage. lenient: staff unless a check failed
# (weaker: forged internal From addresses get through). Run `manage.py mail_replay`
# to see that your staff's mail passes before going live.
MAIL_STAFF_AUTH = env("HELPDESK_MAIL_STAFF_AUTH", "strict").lower()
MAIL_DONE_FOLDER = env("HELPDESK_MAIL_DONE_FOLDER", "Completed")
# on_close = ticket email stays in the Inbox (the techs' queue) until the ticket closes; immediately = file at once.
MAIL_TICKET_MAIL = env("HELPDESK_MAIL_TICKET_MAIL", "on_close").lower()
# Shadow mode only: mail from these addresses is handled for real, to test the full workflow.
MAIL_LIVE_SENDERS = [s.strip().lower() for s in env("HELPDESK_MAIL_LIVE_SENDERS", "").split(",") if s.strip()]
MAIL_POLL_SECONDS = int(env("HELPDESK_MAIL_POLL_SECONDS", "60"))
# Reminder tickets for warranties ending this many days ahead (0 = none). Date custom fields
# have their own "remind days before".
WARRANTY_REMIND_DAYS = int(env("HELPDESK_WARRANTY_REMIND_DAYS", "30"))
# Different BitLocker keys one person may reveal in 24 hours; halfway there, the admins get a ticket.
VAULT_REVEALS_PER_DAY = int(env("HELPDESK_VAULT_REVEALS_PER_DAY", "10"))
# Who must sign in with an authenticator app code too: admins, techs (all of them) or off.
TWO_FACTOR_REQUIRED = env("HELPDESK_TWO_FACTOR_REQUIRED", "admins").lower()
TEST_RUNNER = "config.testrunner.Runner"
# Duo (optional): a "Web SDK" application in the Duo Admin Panel. Set all three and those
# who need two-factor sign in through Duo's page (accounts.duo).
DUO_CLIENT_ID = env("HELPDESK_DUO_CLIENT_ID", "")
DUO_CLIENT_SECRET = env("HELPDESK_DUO_CLIENT_SECRET", "")
DUO_API_HOST = env("HELPDESK_DUO_API_HOST", "")
DUO_USERNAME = env("HELPDESK_DUO_USERNAME", "username").lower()  # what Duo knows people by: username or email
MAIL_BACKFILL_HOURS = int(env("HELPDESK_MAIL_BACKFILL_HOURS", "0"))  # first run only: how far back to look
