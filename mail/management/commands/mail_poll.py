import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from mail.poller import MailboxKeeper, not_ready, poll_once
from siteconfig import conf

MIN_WAIT = 10


class Command(BaseCommand):
    help = ("Poll the support mailbox Inbox (HELPDESK_MAIL_MODE=shadow|live). Runs until stopped unless --once. "
            "The worker does this too; this is for running it on its own.")

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, once=False, **options):
        if reason := not_ready():
            raise CommandError(reason)
        # Like the worker: settings re-read before each poll, the mailbox made again when
        # they change, and no polling while mail is switched off.
        keeper = MailboxKeeper("mail poller", self.stdout, self.stderr)
        try:
            while True:
                with conf.cached():
                    mailbox = keeper.current()
                    if mailbox:
                        poll_once(mailbox, self.stdout, self.stderr)
                    wait = conf.MAIL_POLL_SECONDS if mailbox else 60
                if once:
                    return
                close_old_connections()
                time.sleep(max(wait, MIN_WAIT))
        finally:
            keeper.close()
