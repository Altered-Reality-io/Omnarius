from collections import Counter, defaultdict
from datetime import datetime, timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from mail import parse
from mail.backend import MailError, Mailbox, close_mailbox, kind
from mail.models import MailRule
from siteconfig import conf

AUTH_HEADERS = {"authentication-results", "x-ms-exchange-organization-authas"}
SKIP_FOLDERS = {"sent items", "sent", "sent messages", "drafts", "outbox", "sync issues", "conflicts"}


def graph_messages(mailbox, since, unreadable):
    """(folder path, message) for Graph mail received since `since`, every folder."""
    names = {folder_id: path for path, folder_id in mailbox.folders().items()}
    url = (f"messages?$filter=receivedDateTime ge {since:%Y-%m-%dT%H:%M:%SZ}&$top=100"
           "&$select=from,subject,body,parentFolderId,internetMessageHeaders")
    while url:
        page = mailbox.request("GET", url, headers={"Prefer": 'outlook.body-content-type="text"'})
        for m in page.get("value", []):
            yield names.get(m.get("parentFolderId"), "?"), m
        url = page.get("@odata.nextLink")


def imap_messages(mailbox, since, unreadable):
    """The same over IMAP: every folder but Sent, read with BODY.PEEK (nothing is marked
    read or moved). Messages that can't be read are counted in `unreadable`."""
    sent = mailbox.sent_folder()
    for path, server in sorted(mailbox.folders().items()):
        if server == sent or path.split("/")[-1] in SKIP_FOLDERS:
            continue
        changes, _ = mailbox.folder_changes(path, "", since=since)
        for item_id, received in changes:
            try:
                if received and datetime.fromisoformat(received) < since:
                    continue  # SEARCH SINCE has day granularity and starts a day early
            except ValueError:
                pass
            try:
                yield path, mailbox.message(item_id)
            except MailError as exc:
                unreadable[str(exc)[:80]] += 1


class Command(BaseCommand):
    help = ("Read-only: run the current rules over past support-mailbox mail (every folder) and compare "
            "each decision with where the techs filed it by hand. Saves nothing, moves nothing.")

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=60)
        parser.add_argument("--show", type=int, default=8, help="examples per rule/folder pair")

    def handle(self, *args, days, show, **options):
        mailbox = Mailbox()
        try:
            self.replay(mailbox, days, show)
        finally:
            close_mailbox(mailbox)

    def replay(self, mailbox, days, show):
        imap = kind() == "imap"
        rules = list(MailRule.objects.filter(enabled=True))
        since = timezone.now() - timedelta(days=days)
        pairs, examples, auth, held_by, unreadable = Counter(), defaultdict(list), Counter(), Counter(), Counter()
        failed_examples, held_examples = [], []
        for folder, m in (imap_messages if imap else graph_messages)(mailbox, since, unreadable):
            if folder.split("/")[-1] in SKIP_FOLDERS:
                continue
            address, _ = parse.sender(m)
            if parse.is_internal(address):
                names_seen = {(h.get("name") or "").lower() for h in m.get("internetMessageHeaders") or []}
                failed = parse.auth_failed(m)
                verdict = "failed" if failed else (
                    "no failure recorded" if names_seen & AUTH_HEADERS else "no auth headers")
                auth[verdict] += 1
                passes = not failed and parse.one_sender(m) and parse.auth_verified(m)
                auth["would pass HELPDESK_MAIL_STAFF_AUTH=strict" if passes else "would be held under strict"] += 1
                if failed and len(failed_examples) < show:
                    failed_examples.append(address)
                if not passes and address != conf.MAIL_MAILBOX.lower():
                    reason = ("a check failed" if failed else "more than one From" if not parse.one_sender(m)
                              else f"arrived with {parse.arrival_protocol(m) or '(no Received line)'}" if imap
                              else "Exchange didn't mark it Internal")
                    held_by[reason] += 1
                    if len(held_examples) < show:
                        held_examples.append(f"{address} | {reason} | {(m.get('subject') or '')[:60]}")
            if address == conf.MAIL_MAILBOX.lower():
                pairs[("own: skipped", folder)] += 1
                continue
            rule = parse.first_match(rules, address, m.get("subject") or "", parse.body_text(m))
            outcome = f"{rule.action}: {rule.name}" if rule else "triage: (no rule)"
            if parse.is_auto_submitted(m) and not rule:
                outcome += " [auto]"
            pairs[(outcome, folder)] += 1
            if len(examples[(outcome, folder)]) < show:
                examples[(outcome, folder)].append(f"{address} | {(m.get('subject') or '')[:70]}")

        self.stdout.write(f"\n{sum(pairs.values())} messages, last {days} days. Rule decision vs. where it was filed:\n")
        for (outcome, folder), n in sorted(pairs.items(), key=lambda kv: (kv[0][0], -kv[1])):
            self.stdout.write(f"{n:5}  {outcome:50}  filed in: {folder}")
        self.stdout.write(f"\nSender authentication on mail from {conf.MAIL_INTERNAL_DOMAIN} "
                          "(failed = held in Triage as a possible forgery):")
        for verdict, n in auth.most_common():
            self.stdout.write(f"{n:5}  {verdict}")
        for address in failed_examples:
            self.stdout.write(f"       failed: {address}")
        if held_by:
            self.stdout.write("\nWhy staff mail would be held under strict"
                              + (" (staff mail should arrive with ESMTPSA, i.e. logged in to send):" if imap else ":"))
            for reason, n in held_by.most_common():
                self.stdout.write(f"{n:5}  {reason}")
            for line in held_examples:
                self.stdout.write(f"       {line}")
        if unreadable:
            self.stdout.write("\nNot read (skipped):")
            for reason, n in unreadable.most_common():
                self.stdout.write(f"{n:5}  {reason}")
        self.stdout.write("\nExamples for anything that would be a ticket or land in Triage:")
        for (outcome, folder), lines in sorted(examples.items()):
            if outcome.startswith(("ticket", "phish", "triage")):
                self.stdout.write(f"\n-- {outcome}  (filed in {folder})")
                for line in lines:
                    self.stdout.write(f"     {line}")
