from django.contrib import messages
from django.db import transaction
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.decorators import tech_required

from . import processor
from .backend import Mailbox, MailError, close_mailbox, configured
from siteconfig import conf
from tickets.models import Ticket

from .models import MailMessage, MailRule, MailState

LOG_FILTERS = {
    "all": "All",
    "ticket": "Tickets",
    "phish": "Phish reports",
    "reply": "Replies",
    "sent": "Our replies",
    "file": "Filed",
    "triage": "Triage",
    "error": "Errors",
}


def page_context(nav_tab):
    return {
        "nav": "mail", "tab": nav_tab, "mode": conf.MAIL_MODE, "configured": configured(),
        "state": MailState.get(), "mailbox": conf.MAIL_MAILBOX, "test_senders": conf.MAIL_LIVE_SENDERS,
    }


@tech_required
def triage(request):
    # Mail that couldn't be processed waits here too, so a tech can still deal with it.
    states = [MailMessage.State.PENDING, MailMessage.State.ERROR] + (
        [MailMessage.State.SHADOW] if conf.MAIL_MODE != "live" else [])
    items = (MailMessage.objects.filter(decision=MailMessage.Decision.TRIAGE, state__in=states)
             .select_related("rule").order_by("-received_at")[:200])
    return render(request, "mail/triage.html", {
        **page_context("triage"), "items": items, "live_senders": conf.MAIL_LIVE_SENDERS,
    })


@tech_required
@require_POST
def triage_action(request, pk):
    get_object_or_404(MailMessage, pk=pk)
    action = request.POST.get("action")
    if action == "always" and not request.user.is_admin:
        raise PermissionDenied  # it adds or changes a mail rule
    # The mailbox stays open until after the commit: the email is filed then (processor.file_now).
    mailbox = None
    try:
        # One tech at a time: the second click waits for the first, then sees it's handled
        # (no second ticket for the same email).
        with transaction.atomic():
            record = (MailMessage.objects.select_for_update()
                      .filter(pk=pk, decision=MailMessage.Decision.TRIAGE).first())
            if record is None:
                messages.info(request, "Someone already dealt with that email.")
                return redirect("mail_triage")
            live = processor.live(record.from_address)
            if action == "ticket" and not live:
                messages.error(request, "Shadow mode: tickets aren't made from mail yet.")
                return redirect("mail_triage")
            mailbox = Mailbox() if live else None
            return triage_act(request, record, action, live, mailbox)
    except MailError as exc:
        messages.error(request, f"Mailbox error (was the message moved or deleted?): {exc}")
    finally:
        close_mailbox(mailbox)
    return redirect("mail_triage")


def triage_act(request, record, action, live, mailbox):
    if action == "ticket":
        ticket = processor.triage_make_ticket(record, mailbox, request.user)
        messages.success(request, f"Ticket #{ticket.pk} created.")
        return redirect("ticket", ticket.pk)
    if action in ("attach", "attach-mentioned") and live:
        # The ticket the mail mentions, or any ticket number the tech typed in.
        target = record.ticket
        number = "" if action == "attach-mentioned" else request.POST.get("ticket", "").strip().lstrip("#")
        if number:
            target = Ticket.objects.filter(pk=int(number)).first() if number.isdigit() and len(number) < 10 else None
            while target and target.merged_into_id:
                target = target.merged_into
            if target is None:
                messages.error(request, f"No ticket #{number}.")
                return redirect("mail_triage")
        if target is None:
            messages.error(request, "Which ticket? Type its number.")
            return redirect("mail_triage")
        record.ticket = target
        ticket = processor.triage_add_to_ticket(record, mailbox, request.user)
        messages.success(request, f"Added to #{ticket.pk} {ticket.summary} as an internal note.")
        # Typed a number: stay on Triage, the next email is often for the same ticket.
        return redirect("mail_triage") if number else redirect("ticket", ticket.pk)
    if action in ("ignore", "always"):
        processor.triage_ignore(record, mailbox, request.user, always=action == "always")
        messages.success(request, f"From now on “{record.rule.name}” mail is filed."
                         if action == "always" else "Ignored.")
    return redirect("mail_triage")


@tech_required
@require_POST
def retry(request, pk):
    record = get_object_or_404(MailMessage, pk=pk, state=MailMessage.State.ERROR,
                               decision__in=processor.RETRYABLE)
    if record.decision != MailMessage.Decision.SENT and not processor.live(record.from_address):
        messages.error(request, "Shadow mode: mail isn't acted on yet.")
        return redirect("mail_log")
    mailbox = None
    try:
        mailbox = Mailbox()
        record = processor.retry(record, mailbox)
    except MailError as exc:
        messages.error(request, f"Mailbox error: {exc}")
        return redirect("mail_log")
    finally:
        close_mailbox(mailbox)
    if record.state == MailMessage.State.ERROR:
        messages.error(request, f"Still failing: {record.detail}")
    else:
        messages.success(request, "Processed.")
    return redirect("mail_log")


@tech_required
def log(request):
    view = request.GET.get("view", "all")
    qs = MailMessage.objects.select_related("rule", "ticket").order_by("-received_at")
    if view == "error":
        qs = qs.filter(state=MailMessage.State.ERROR)
    elif view in LOG_FILTERS and view != "all":
        qs = qs.filter(decision=view)
    counts = dict(MailMessage.objects.values_list("decision").annotate(n=Count("pk")))
    counts["all"] = sum(counts.values())
    counts["error"] = MailMessage.objects.filter(state=MailMessage.State.ERROR).count()
    filters = {key: (label, counts.get(key, 0)) for key, label in LOG_FILTERS.items()}
    return render(request, "mail/log.html", {
        **page_context("log"), "items": qs[:300], "view": view, "filters": filters,
        "retryable": [str(kind.value) for kind in processor.RETRYABLE],
    })


@tech_required
def rules(request):
    items = MailRule.objects.select_related("category").annotate(hits=Count("messages"))
    return render(request, "mail/rules.html", {
        **page_context("rules"), "items": items, "done_folder": conf.MAIL_DONE_FOLDER,
        "on_close": conf.MAIL_TICKET_MAIL == "on_close",
    })
