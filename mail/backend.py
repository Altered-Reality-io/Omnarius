"""Which kind of mailbox the helpdesk uses: Microsoft Graph or IMAP+SMTP.

The rest of the mail code only talks to a mailbox object. Both kinds hand it
messages shaped like Graph's, so the rules, Triage, replies and filing don't
care which one it is."""


from siteconfig import conf


class MailError(Exception):
    """Any mailbox failure. `status` follows HTTP: None or 5xx/429 = try again later,
    404 = that message is gone, other 4xx = this one message can't be handled."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def kind():
    if conf.MAIL_BACKEND in ("graph", "imap"):
        return conf.MAIL_BACKEND
    if not conf.MAIL_TENANT and conf.MAIL_IMAP_HOST:
        return "imap"
    return "graph"


def missing():
    """What's missing from the mail settings, or '' if nothing is."""
    if conf.MAIL_BACKEND not in ("", "graph", "imap"):
        return f'HELPDESK_MAIL_BACKEND must be graph or imap, not "{conf.MAIL_BACKEND}"'
    if kind() == "imap":
        if not (conf.MAIL_IMAP_HOST and conf.MAIL_MAILBOX and conf.MAIL_PASSWORD):
            return "mail settings missing (HELPDESK_MAIL_IMAP_HOST/MAILBOX/PASSWORD)"
        return ""
    from .graph import MISSING, configured as graph_configured
    return "" if graph_configured() else MISSING


def identity():
    """Which mailbox this is, to notice when the settings point at a different one. For
    IMAP the login and server count too: that's the mailbox actually read."""
    where = ""
    if kind() == "imap":
        where = f" ({conf.MAIL_USER.strip().lower()}@{conf.MAIL_IMAP_HOST.strip().lower()}:{conf.MAIL_IMAP_PORT})"
    return f"{kind()}:{conf.MAIL_MAILBOX.strip().lower()}{where}"[:400]


def configured():
    return not missing()


def close_mailbox(mailbox):
    """Log out (IMAP) or drop the HTTP client (Graph) when a request is done with it."""
    close = getattr(mailbox, "close", None)
    if close:
        try:
            close()
        except Exception:
            pass


def Mailbox():  # noqa: N802 - stands in for the class it returns
    if kind() == "imap":
        from .imap import ImapMailbox
        return ImapMailbox()
    from .graph import Mailbox as GraphMailbox
    return GraphMailbox()
