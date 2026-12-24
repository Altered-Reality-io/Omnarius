"""Starting rules for a new install: mail every Microsoft 365 / Exchange mailbox gets.
Anything else is yours to add on Email triage -> Rules. Filing rules use the done folder
(Completed) so they work on a fresh mailbox: give them a folder of their own there once it
exists (the mail server doesn't make folders)."""

from django.db import migrations

RULES = [
    # order, name, sender, subject, body, action, folder, category, note
    (100, "DMARC aggregate reports", "", "re:^(\\[Preview\\]\\s*)?(Dmarc Aggregate\\s+)?Report domain:", "",
     "file", "", None, ""),
    (110, "M365 service health", "re:^o365mc@microsoft\\.com$", "", "", "file", "", None, ""),
    (300, "Phish Alert reports", "", "re:^\\s*(\\[Phish Alert\\]|Phishing:)", "", "phish", "", "Phishing report",
     "Requester = the reporter; same report twice within 2 days = one ticket."),
    (400, "Bounces", "re:^(postmaster|mailer-daemon)@", "", "", "file", "", None, ""),
    (410, "Automatic replies", "", "re:^\\s*(Automatic reply|Auto(matic)?[- ]?reply|Out of Office)", "",
     "file", "", None, ""),
    (900, "Staff requests", "", "", "", "ticket", "", None,
     "Anything else from your own domain becomes a ticket. Mail from outside always waits in Triage."),
]


def seed(apps, schema_editor):
    MailRule = apps.get_model("mail", "MailRule")
    Category = apps.get_model("tickets", "Category")
    for order, name, sender, subject, body, action, folder, category, note in RULES:
        MailRule.objects.create(
            order=order, name=name, sender=sender, subject=subject, body=body, action=action, folder=folder,
            category=Category.objects.get_or_create(name=category)[0] if category else None, note=note,
        )


def unseed(apps, schema_editor):
    apps.get_model("mail", "MailRule").objects.filter(name__in=[r[1] for r in RULES]).delete()


class Migration(migrations.Migration):
    dependencies = [("mail", "0001_initial"), ("tickets", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
