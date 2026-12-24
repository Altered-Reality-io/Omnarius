"""What the Settings page shows: sections, labels and help, in order. Every name here
is a setting in conf.SPECS."""

CHOICE_LABELS = {
    "MAIL_MODE": {"off": "Off", "shadow": "Shadow (read and decide, change nothing)", "live": "Live"},
    "MAIL_BACKEND": {"": "Automatic", "graph": "Microsoft 365 (Graph)", "imap": "IMAP + SMTP"},
    "DUO_USERNAME": {"username": "Their Omnarius username", "email": "Their email address"},
    "TWO_FACTOR_REQUIRED": {"admins": "Admins", "techs": "All techs and admins", "off": "Nobody (optional)"},
    "MAIL_STAFF_AUTH": {"strict": "Strict (proof from the mail server)", "lenient": "Lenient (unless a check failed)"},
    "MAIL_TICKET_MAIL": {"on_close": "When the ticket closes", "immediately": "Right away"},
    "MAIL_IMAP_TLS": {"ssl": "TLS (usually port 993)", "starttls": "STARTTLS (usually port 143)"},
    "MAIL_SMTP_TLS": {"starttls": "STARTTLS (usually port 587)", "ssl": "TLS (usually port 465)"},
}

SECTIONS = [
    ("general", "General", None, [
        ("ORG_NAME", "Organisation name", "Shown under the Omnarius name in the sidebar."),
    ]),
    ("signin", "Sign-in", None, [
        ("TWO_FACTOR_REQUIRED", "Two-factor sign-in required for",
         "A code from an authenticator app (Duo Mobile, Microsoft Authenticator...) after the password. "
         "Those it covers set it up at their next page; anyone else can turn it on in My settings."),
    ]),
    ("duo", "Duo", "Optional. With Duo set up, those who need two-factor sign in through Duo (push, "
                   "passcode...) instead, and are enrolled in Duo, not here. In the Duo Admin Panel: "
                   "Applications, Protect an Application, \"Web SDK\". An authenticator app set up here "
                   "still works as a backup.", [
        ("DUO_API_HOST", "API hostname", "Like api-1a2b3c4d.duosecurity.com"),
        ("DUO_CLIENT_ID", "Client ID", None),
        ("DUO_CLIENT_SECRET", "Client secret", None),
        ("DUO_USERNAME", "Duo knows people by", None),
    ]),
    ("mail", "Mail", "The support mailbox: emails in become tickets, replies go out from it. Mail only ever "
                     "goes to addresses in the internal domain.", [
        ("MAIL_MODE", "Mail processing", "Shadow reads mail and records what it would do, without making "
                                         "tickets or moving anything. Use it to check your rules first."),
        ("MAIL_BACKEND", "Mail server", "Automatic: Microsoft 365 when a tenant is set, otherwise IMAP."),
        ("MAIL_MAILBOX", "Support mailbox address", None),
        ("MAIL_INTERNAL_DOMAIN", "Internal domain", "Only mail from this domain counts as staff, and mail is "
                                                    "only sent to it. Set once; after that only from the server."),
        ("MAIL_STAFF_AUTH", "Staff check", "Strict: internal mail counts as staff only when your mail server "
                                           "proves the sender logged in. Anything else waits in Triage."),
        ("MAIL_FROM_NAME", "Sender name", "The name on emails sent from the helpdesk."),
        ("MAIL_DONE_FOLDER", "Folder for handled mail", None),
        ("MAIL_TICKET_MAIL", "File ticket emails", "When an email that made a ticket moves to that folder."),
        ("MAIL_POLL_SECONDS", "Check for mail every (seconds)", None),
        ("MAIL_LIVE_SENDERS", "Live senders while in shadow mode", "Comma-separated addresses handled for real "
                                                                    "while everything else stays in shadow."),
        ("MAIL_BACKFILL_HOURS", "First run: look back (hours)", "How far back the very first poll reads."),
    ]),
    ("graph", "Microsoft 365", "An Entra app registration with Mail.ReadWrite and Mail.Send, limited to the "
                               "support mailbox.", [
        ("MAIL_TENANT", "Tenant ID", None),
        ("MAIL_CLIENT", "Application (client) ID", None),
        ("MAIL_CLIENT_SECRET", "Client secret", "Not needed when a certificate is set on the server."),
    ]),
    ("imap", "IMAP + SMTP", "Any other mail server. TLS is required.", [
        ("MAIL_IMAP_HOST", "IMAP server", None),
        ("MAIL_IMAP_PORT", "IMAP port", None),
        ("MAIL_IMAP_TLS", "IMAP security", None),
        ("MAIL_USER", "Login", "Blank: the mailbox address."),
        ("MAIL_PASSWORD", "Password", None),
        ("MAIL_SMTP_HOST", "SMTP server", "Blank: the IMAP server."),
        ("MAIL_SMTP_PORT", "SMTP port", None),
        ("MAIL_SMTP_TLS", "SMTP security", None),
        ("MAIL_SMTP_USER", "SMTP login", "Blank: the IMAP login."),
        ("MAIL_SMTP_PASSWORD", "SMTP password", "Blank: the IMAP password."),
        ("MAIL_SENT_FOLDER", "Sent folder", "Blank: the folder the server marks as Sent."),
        ("MAIL_SAVE_SENT", "Save a copy in Sent", "Turn off if the server files sent mail itself (Gmail does)."),
        ("MAIL_AUTH_SERV_ID", "Trusted Authentication-Results server", "Advanced: see config/settings.py "
                                                                       "before setting this."),
    ]),
    ("agents", "Agents", "The inventory agents on your PCs.", [
        ("AGENT_ENROLLMENT_KEY", "Enrollment key", "New agents need it to enroll; it's built into the agent "
                                                   "installer. Agents already enrolled keep working when it changes."),
        ("AGENT_AUTO_APPROVE_KNOWN_SERIAL", "Auto-approve PCs already in Assets",
         "On: an agent whose serial (and UUID) match an asset with no agent yet is approved straight away. "
         "Handy for a rollout, but those are what the agent says they are: anyone with the enrollment key "
         "could claim such an asset. Off: every new agent waits for an admin."),
        ("AGENT_MAX_PENDING", "Most agents waiting for approval", None),
        ("AGENT_REPORT_MINUTES", "Full scan every (minutes)", None),
        ("AGENT_CHECKIN_SECONDS", "Check in every (seconds)", None),
        ("AGENT_MAX_PENDING_REPORT", "Largest report from a waiting agent (bytes)", None),
        ("LEGACY_AGENT_KEY", "Spiceworks agent key", "Spiceworks' remote_agent_key, so old Spiceworks agents "
                                                     "can report here."),
    ]),
    ("assets", "Assets", None, [
        ("WARRANTY_REMIND_DAYS", "Warranty reminder (days before)", None),
        ("VAULT_REVEALS_PER_DAY", "BitLocker keys per person per day",
         "Different recovery keys one person can reveal in 24 hours. Halfway there, and at the limit, "
         "the admins get a ticket. Raise it for a real emergency (many PCs locked at once)."),
    ]),
]
