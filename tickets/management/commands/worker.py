import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from config import jobs
from siteconfig import conf

JOB_SECONDS = 3600
MIN_WAIT = 10


class Command(BaseCommand):
    help = ("The background worker: polls the support mailbox (when HELPDESK_MAIL_MODE is shadow or live) "
            "and runs the hourly jobs (reminder tickets). Runs until stopped unless --once.")

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="One mail poll and one run of the jobs, then stop")

    def handle(self, *args, once=False, **options):
        from mail.poller import MailboxKeeper, not_ready, poll_once
        # Mail switched on in .env but set up wrong: fail loudly, as before. Set on the
        # Settings page instead, it's reported and retried, since an admin can fix it there.
        if conf.from_env("MAIL_MODE") and conf.MAIL_MODE != "off" and (reason := not_ready()):
            raise CommandError(reason)
        self.stdout.write(f"worker: jobs every {JOB_SECONDS // 60} min; mail settings re-read before each poll")
        keeper = MailboxKeeper("worker", self.stdout, self.stderr)
        last_jobs = None
        while True:
            with conf.cached():
                mailbox = keeper.current()
                if mailbox:
                    poll_once(mailbox, self.stdout, self.stderr)
                if last_jobs is None or time.monotonic() - last_jobs >= JOB_SECONDS:
                    jobs.run_all(self.stdout, self.stderr)
                    last_jobs = time.monotonic()
                wait = conf.MAIL_POLL_SECONDS if mailbox else 60
            if once:
                return
            close_old_connections()  # don't sit on a connection Postgres may have dropped meanwhile
            time.sleep(max(wait, MIN_WAIT))
