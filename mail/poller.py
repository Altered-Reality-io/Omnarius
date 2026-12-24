"""One pass of the support-mailbox poller, shared by `mail_poll` and the `worker`."""

from siteconfig import conf

from . import processor
from .backend import missing
from .models import MailState


def not_ready():
    """Why polling can't run, or '' if it can."""
    if conf.MAIL_MODE not in ("shadow", "live"):
        return "HELPDESK_MAIL_MODE is off; set it to shadow or live"
    if reason := missing():
        return reason
    if not conf.MAIL_INTERNAL_DOMAIN:
        return "HELPDESK_MAIL_INTERNAL_DOMAIN is not set, so nobody would count as staff"
    return ""


def poll_once(mailbox, stdout, stderr):
    """Poll once. Failures (the network, Graph, the database) are logged and kept on
    MailState for the Mail page; the next pass tries again."""
    try:
        for record in processor.poll(mailbox):
            stdout.write(f"{record.get_state_display():24} {record.get_decision_display():18} "
                         f"{record.from_address} | {record.subject[:70]}")
    except Exception as exc:
        stderr.write(f"poll failed: {type(exc).__name__}: {exc}")
        try:
            state = MailState.get()
            state.last_error = f"{type(exc).__name__}: {exc}"[:2000]
            state.save(update_fields=["last_error"])
        except Exception as save_exc:
            stderr.write(f"could not record the error: {save_exc}")
    finally:
        close = getattr(mailbox, "close", None)
        if close:
            close()  # IMAP: log out after each pass rather than hold a connection that may drop


class MailboxKeeper:
    """For a long-running poller (the worker, mail_poll): the mailbox to poll, made again
    when the mail settings change; None while mail is off or not set up (said once, not
    every minute). Call current() inside conf.cached(), once per poll."""

    def __init__(self, name, stdout, stderr):
        self.name, self.stdout, self.stderr = name, stdout, stderr
        self.mailbox, self.key, self.note = None, None, None

    def current(self):
        from .backend import Mailbox
        reason = "mail is off" if conf.MAIL_MODE == "off" else not_ready()
        key = tuple(conf.get(name) for name in conf.SPECS if name.startswith("MAIL_"))
        if reason or key != self.key:
            self.close()
        if reason:
            if reason != self.note:
                self.stdout.write(f"{self.name}: not polling mail: {reason}")
                self.note = reason
            return None
        if self.mailbox is None:
            try:
                self.mailbox = Mailbox()
            except Exception as exc:
                note = f"mail settings don't work: {type(exc).__name__}: {exc}"
                if note != self.note:
                    self.stderr.write(f"{self.name}: {note}")
                    self.note = note
                return None
            self.key, self.note = key, None
            self.stdout.write(f"{self.name}: mail {conf.MAIL_MODE} ({conf.MAIL_MAILBOX}, every {conf.MAIL_POLL_SECONDS}s)")
        return self.mailbox

    def close(self):
        close = getattr(self.mailbox, "close", None)
        if close:
            close()
        self.mailbox, self.key = None, None
