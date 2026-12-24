import re
from datetime import timedelta

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse, Http404
from django.db.models import Case, Count, Q, Sum, Value, When
from django.db.models.functions import Coalesce, Lower, NullIf
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from config.ids import id_list, is_id
from accounts.decorators import admin_required, can_change, owner_or_admin, tech_required
from config.sorting import ordering
from accounts.models import User
from inventory.models import Device
from mail import outbound

from . import recurring, services
from .forms import RecurringForm
from .models import Attachment, Category, Comment, RecurringTicket, Ticket

OPEN_STATES = [Ticket.Status.OPEN, Ticket.Status.WAITING]

VIEWS = {
    "mine": ("My tickets", lambda u: Q(assignee=u, status__in=OPEN_STATES)),
    "unassigned": ("Unassigned", lambda u: Q(assignee__isnull=True, status__in=OPEN_STATES)),
    "open": ("Open", lambda u: Q(status=Ticket.Status.OPEN)),
    "waiting": ("Waiting", lambda u: Q(status=Ticket.Status.WAITING)),
    "closed": ("Closed", lambda u: Q(status=Ticket.Status.CLOSED)),
    "all": ("All tickets", lambda u: Q()),
}

# Column sorts for the queue: "key" ascending, "-key" descending (see config.sorting).
SORT_COLUMNS = {
    "id": ["id"],
    "summary": [Lower("summary")],
    "status": [Case(When(status=Ticket.Status.OPEN, then=0), When(status=Ticket.Status.WAITING, then=1), default=2)],
    "assignee": [Lower(Coalesce(NullIf("assignee__display_name", Value("")), "assignee__first_name"))],
    "category": [Lower("category__name")],
    "priority": ["priority"],
    "created_at": ["created_at"],
    "updated_at": ["updated_at"],
}
# The sort menu's old values, still in bookmarks.
LEGACY_SORTS = {"updated": "-updated_at", "created": "-created_at", "oldest": "created_at"}


def techs():
    return User.objects.filter(role__in=[User.Role.ADMIN, User.Role.TECH], is_active=True).order_by("first_name")


def queue_counts(user):
    return Ticket.objects.aggregate(
        **{key: Count("id", filter=q(user)) for key, (_, q) in VIEWS.items() if key not in ("closed", "all")}
    )


def search_filter(text):
    text = text.strip().lstrip("#")
    if text.isdigit():
        return Q(pk=int(text))
    q = Q()
    for word in text.split():
        q &= (
            Q(summary__icontains=word)
            | Q(description__icontains=word)
            | Q(requester__display_name__icontains=word)
            | Q(requester__first_name__icontains=word)
            | Q(requester__last_name__icontains=word)
            | Q(requester__email__icontains=word)
        )
    return q


@tech_required
def queue(request):
    counts = queue_counts(request.user)
    view = request.GET.get("view") or ("mine" if counts["mine"] else "open")
    if view not in VIEWS:
        view = "open"
    title, view_q = VIEWS[view]
    search = request.GET.get("q", "").strip()
    sort = request.GET.get("sort", "")
    sort, order = ordering(LEGACY_SORTS.get(sort, sort), SORT_COLUMNS, "-updated_at")

    tickets = Ticket.objects.select_related("requester", "assignee", "category")
    # A search looks across every ticket; otherwise stay inside the chosen view.
    tickets = tickets.filter(search_filter(search)) if search else tickets.filter(view_q(request.user))
    tickets = tickets.annotate(
        replies=Count("comments", filter=Q(comments__kind__in=[Comment.Kind.COMMENT, Comment.Kind.NOTE]),
                      distinct=True),
        subs=Count("subtickets", distinct=True),
        subs_done=Count("subtickets", filter=Q(subtickets__status=Ticket.Status.CLOSED), distinct=True),
    ).order_by(*order, "-id")

    page = Paginator(tickets, 50).get_page(request.GET.get("page"))
    context = {
        "page": page, "view": view, "title": f"Search: {search}" if search else title,
        "search": search, "sort": sort, "counts": counts, "views": VIEWS, "nav": "tickets",
    }
    if request.headers.get("HX-Request") and request.headers.get("HX-Target") == "queue-results":
        return render(request, "tickets/_queue_results.html", {**context, "partial": True})
    return render(request, "tickets/queue.html", context)


@tech_required
def ticket_detail(request, pk):
    ticket = get_object_or_404(
        Ticket.objects.select_related("requester", "assignee", "category", "parent", "merged_into", "created_by"),
        pk=pk,
    )
    timeline = ticket.comments.select_related("author").prefetch_related("attachments")
    requester = ticket.requester
    subtickets = list(ticket.subtickets.select_related("assignee").only(
        "id", "summary", "status", "assignee__first_name", "assignee__last_name", "assignee__display_name",
    ).order_by("pk"))
    context = {
        "ticket": ticket,
        "timeline": timeline,
        "loose_attachments": ticket.attachments.filter(comment__isnull=True),
        "techs": techs(),
        "categories": Category.objects.all(),
        "statuses": Ticket.Status.choices,
        "priorities": Ticket.Priority.choices,
        "devices": ticket.devices.select_related("asset_type"),
        "subtickets": subtickets,
        "subs_done": sum(1 for t in subtickets if t.status == Ticket.Status.CLOSED),
        "subs_open": sum(1 for t in subtickets if t.status != Ticket.Status.CLOSED),
        "time_total": ticket.time_entries.aggregate(t=Sum("seconds"))["t"],
        "requester_tickets": (
            requester.requested_tickets.exclude(pk=ticket.pk).only("id", "summary", "status", "created_at")[:6]
            if requester else []
        ),
        "requester_open": (
            requester.requested_tickets.filter(status__in=OPEN_STATES).exclude(pk=ticket.pk).count()
            if requester else 0
        ),
        # Suggestions only for end users: a ticket a tech files is usually about a server or
        # infrastructure, not the tech's own laptop.
        "suggested_devices": (
            requester.devices.filter(retired=False).exclude(tickets=ticket).select_related("asset_type")[:4]
            if requester and not requester.is_tech else []
        ),
        "counts": queue_counts(request.user),
        "nav": "tickets",
    }
    return render(request, "tickets/detail.html", context)


@tech_required
@require_POST
def ticket_reply(request, pk):
    ticket = get_object_or_404(Ticket, pk=pk)
    body = request.POST.get("body", "")
    files = request.FILES.getlist("files")
    too_big = [f.name for f in files if f.size > services.MAX_UPLOAD_BYTES]
    if too_big:
        messages.error(request, f"Over 25 MB, nothing saved: {', '.join(too_big)}")
        return redirect("ticket", pk=pk)
    internal = request.POST.get("internal_mode") != "public"
    action = request.POST.get("action")
    if action == "close" and internal and not body.strip() and not files:
        action = "close_quiet"  # "Save & close" with nothing typed: there's no note, just close it
    if action == "close_quiet":
        # Close without replying (e.g. the user fixed it). Anything typed is kept as an internal note.
        if body.strip() or files:
            services.add_reply(ticket, request.user, body, internal=True, files=files)
        if services.update_ticket(ticket, request.user, status=Ticket.Status.CLOSED):
            closed_hints(request, ticket)
        return redirect("ticket", pk=pk)
    # Internal unless the tech explicitly chose to email the requester (internal_mode above).
    if not body.strip() and not (files and internal):
        messages.error(request, "Write something first.")
        return redirect("ticket", pk=pk)
    if files and not internal:
        # Outbound mail doesn't carry attachments; better to stop than send without them.
        messages.error(request, "Files go on internal notes only (emails don't carry attachments). Nothing was sent.")
        return redirect("ticket", pk=pk)
    close = action == "close"
    comment, events = services.add_reply(ticket, request.user, body, internal=internal, close=close, files=files)
    if not internal:
        try:
            status = outbound.email_comment(comment, closed=close and ticket.status == Ticket.Status.CLOSED)
        except Exception as exc:  # the reply is saved; tell the tech the email didn't go
            comment.email_status = "Email failed"
            comment.save(update_fields=["email_status"])
            messages.error(request, f"Reply saved, but the email failed: {exc}")
        else:
            if status.startswith("Emailed"):
                messages.success(request, status + ".")
    if events:
        closed_hints(request, ticket)
    return redirect("ticket", pk=pk)


def closed_hints(request, ticket):
    """After a ticket is closed: nudge about the family it belongs to."""
    still_open = services.open_subtickets(ticket).count()
    if still_open:
        messages.warning(request, f"Closed, but {still_open} sub-ticket{pluralize(still_open)} still open.")
    if ticket.parent_id and ticket.parent.status != Ticket.Status.CLOSED \
            and not services.open_subtickets(ticket.parent).exists():
        messages.success(request, f"That was the last open sub-ticket of #{ticket.parent_id}.")


@tech_required
@require_POST
def ticket_update(request, pk):
    ticket = get_object_or_404(Ticket, pk=pk)
    field, value = request.POST.get("field"), request.POST.get("value", "")
    if field == "status" and value in Ticket.Status.values:
        if services.update_ticket(ticket, request.user, status=value) and value == Ticket.Status.CLOSED:
            closed_hints(request, ticket)
    elif field == "priority" and value.isdigit() and int(value) in Ticket.Priority.values:
        services.update_ticket(ticket, request.user, priority=int(value))
    elif field == "assignee":
        assignee = request.user if value == "me" else techs().filter(pk=value).first() if value else None
        services.update_ticket(ticket, request.user, assignee=assignee)
    elif field == "summary":
        services.rename_ticket(ticket, request.user, value)
    elif field == "category":
        services.update_ticket(ticket, request.user, category=Category.objects.filter(pk=value).first() if value else None)
    return redirect("ticket", pk=pk)


@tech_required
@require_POST
def ticket_device(request, pk):
    ticket = get_object_or_404(Ticket, pk=pk)
    device = get_object_or_404(Device, pk=request.POST.get("device") or 0)
    if request.POST.get("action") == "unlink":
        services.unlink_device(ticket, request.user, device)
    else:
        services.link_device(ticket, request.user, device)
    return redirect("ticket", pk=pk)


@tech_required
def ticket_device_search(request, pk):
    """Live search for the ticket sidebar's "Link a device" box."""
    ticket = get_object_or_404(Ticket, pk=pk)
    words = request.GET.get("q", "").split()
    devices = Device.objects.none()
    if words:
        devices = Device.objects.filter(retired=False).exclude(tickets=ticket).select_related("primary_user", "asset_type")
        for word in words:
            devices = devices.filter(
                Q(hostname__icontains=word) | Q(serial_number__icontains=word) | Q(asset_tag__icontains=word)
                | Q(model__icontains=word) | Q(current_user__icontains=word)
                | Q(primary_user__display_name__icontains=word) | Q(primary_user__last_name__icontains=word)
            )
        devices = devices.distinct().order_by("hostname")[:8]
    return render(request, "tickets/_device_search.html", {"ticket": ticket, "devices": devices, "searched": bool(words)})


EMAIL_IN_BRACKETS = re.compile(r"<([^>]+@[^>]+)>")


def find_user(text):
    text = text.strip()
    if not text:
        return None
    match = EMAIL_IN_BRACKETS.search(text)
    email = (match.group(1) if match else text).strip().lower()
    return User.objects.filter(email__iexact=email).first() or User.objects.filter(display_name__iexact=text).first()


@tech_required
def ticket_new(request):
    parent_id = request.POST.get("parent") or request.GET.get("parent") or ""
    parent = Ticket.objects.filter(pk=parent_id).select_related("requester").first() if is_id(parent_id) else None
    # From an asset page (?device=1) or the Assets list's bulk bar (?device=1&device=2...).
    device_ids = id_list(request.POST.getlist("device") or request.GET.getlist("device"), 50)
    devices = list(Device.objects.filter(pk__in=device_ids).select_related("primary_user").order_by("hostname"))
    owners = {d.primary_user for d in devices}
    owner = owners.pop() if len(owners) == 1 else None  # blank requester = their one shared person
    if request.method == "POST":
        summary = request.POST.get("summary", "").strip()
        files = request.FILES.getlist("files")
        too_big = [f.name for f in files if f.size > services.MAX_UPLOAD_BYTES]
        requester = find_user(request.POST.get("requester", "")) or (parent.requester if parent else None) \
            or owner or request.user
        if not summary:
            messages.error(request, "A ticket needs a summary.")
        elif too_big:
            messages.error(request, f"Over 25 MB, nothing saved: {', '.join(too_big)}")
        else:
            priority = request.POST.get("priority", "2")
            assignee = request.POST.get("assignee")
            fields = dict(
                summary=summary,
                description=request.POST.get("description", ""),
                requester=requester,
                priority=int(priority) if priority.isdigit() and int(priority) in Ticket.Priority.values else 2,
                category=Category.objects.filter(pk=request.POST.get("category") or None).first(),
                assignee=request.user if assignee == "me" else techs().filter(pk=assignee or None).first(),
                files=files,
            )
            if parent:
                ticket = services.add_subticket(parent, request.user, **fields)
                if request.POST.get("another"):
                    messages.success(request, f"Added #{ticket.pk}.")
                    return redirect(f"{reverse('ticket_new')}?parent={parent.pk}")
                return redirect("ticket", pk=parent.pk)
            ticket = services.create_ticket(created_by=request.user, source=Ticket.Source.WEB, **fields)
            if devices:
                ticket.devices.add(*devices)
            return redirect("ticket", pk=ticket.pk)
    return render(request, "tickets/new.html", {
        "parent": parent,
        "devices": devices,
        "owner": owner,
        "requester": request.POST.get("requester") or request.GET.get("requester", ""),
        "summary": request.POST.get("summary", ""),
        "description": request.POST.get("description", ""),
        # After a refused POST, the choices made rather than the defaults.
        "chosen": {k: request.POST.get(k, "") for k in ("priority", "category", "assignee")} if request.method == "POST" else None,
        "people": User.objects.filter(is_active=True).exclude(email="").order_by("first_name", "last_name"),
        "techs": techs(),
        "categories": Category.objects.all(),
        "priorities": Ticket.Priority.choices,
        "counts": queue_counts(request.user),
        "nav": "new",
    })


INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "application/pdf"}


PREVIEW_IMAGES = INLINE_TYPES - {"application/pdf"}


def preview_kind(content_type):
    """What the in-page viewer can show: "image", "pdf", or "" (just download it)."""
    content_type = (content_type or "").split(";")[0].strip().lower()
    return "image" if content_type in PREVIEW_IMAGES else "pdf" if content_type == "application/pdf" else ""


@tech_required
def attachment_download(request, pk):
    """Attachments are served through here (never straight from /media/) so they stay
    behind the login. Only formats that can't run script open in the browser, and they
    are served as the type we chose, never as whatever the sender's filename implies.
    Everything else downloads: an SVG or HTML file opened here would run as our site.
    ?download=1 always downloads; ?preview=1 is the in-page viewer's frame for a PDF."""
    attachment = get_object_or_404(Attachment, pk=pk)
    if not attachment.file or not attachment.file.storage.exists(attachment.file.name):
        raise Http404("File is missing from storage")
    content_type = attachment.content_type.split(";")[0].strip().lower()
    inline = content_type in INLINE_TYPES and not request.GET.get("download")
    if inline and content_type == "application/pdf":
        from .pdfcheck import has_active_content
        with attachment.file.open("rb") as f:
            active = has_active_content(f)
        if active:  # never shown on our own site; a PDF reader can open the download
            response = render(request, "tickets/pdf_blocked.html", {"attachment": attachment})
            response["X-Frame-Options"] = "SAMEORIGIN"
            response["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'self'"
            return response
    response = FileResponse(
        attachment.file.open("rb"), as_attachment=not inline, filename=attachment.filename,
        content_type=content_type if inline else "application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    if inline and content_type == "application/pdf":
        # The viewer shows it in a frame on our own pages; browsers' PDF viewers don't run
        # under a sandbox, so only framing by our own pages is allowed. Nothing else may
        # load from it (object-src 'self': Chrome's viewer embeds the PDF itself).
        response["X-Frame-Options"] = "SAMEORIGIN"
        response["Content-Security-Policy"] = "default-src 'none'; object-src 'self'; frame-ancestors 'self'"
    else:
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@admin_required
@require_POST
def ticket_delete(request, pk):
    ticket = get_object_or_404(Ticket, pk=pk)
    label = f"#{ticket.pk} {ticket.summary}"
    services.delete_ticket(ticket)
    messages.success(request, f"Deleted ticket {label}.")
    return redirect("queue")


@tech_required
@require_POST
def comment_delete(request, pk, comment_pk):
    comment = get_object_or_404(Comment, pk=comment_pk, ticket_id=pk)
    if comment.kind == Comment.Kind.EVENT:
        messages.error(request, "History lines can't be deleted.")
    else:
        services.delete_comment(comment, request.user)
        messages.success(request, "Deleted.")
    return redirect("ticket", pk=pk)


@tech_required
def ticket_clone(request, pk):
    source = get_object_or_404(Ticket.objects.select_related("assignee"), pk=pk)
    subtickets = source.subtickets.order_by("pk")
    if request.method == "POST":
        summary = request.POST.get("summary", "").strip()
        if not summary:
            messages.error(request, "The copy needs a summary.")
        else:
            assignee = request.POST.get("assignee")
            clone = services.clone_ticket(
                source, request.user, summary=summary,
                include_subtickets=request.POST.get("subtickets") == "on",
                assignee=techs().filter(pk=assignee).first() if assignee and assignee.isdigit() else None,
            )
            return redirect("ticket", pk=clone.pk)
    return render(request, "tickets/clone.html", {
        "source": source,
        "summary": services.next_period(source.summary),
        "subtickets": [(s, services.next_period(s.summary)) for s in subtickets],
        "techs": techs(),
        "counts": queue_counts(request.user),
        "nav": "tickets",
    })


@tech_required
@require_POST
def ticket_close_subtickets(request, pk):
    ticket = get_object_or_404(Ticket, pk=pk)
    closed = services.close_subtickets(ticket, request.user)
    messages.success(request, f"Closed {len(closed)} sub-ticket{pluralize(len(closed))}.")
    return redirect("ticket", pk=pk)


# --- recurring tickets --------------------------------------------------------

RECURRING_DEVICES_MAX = 300


@tech_required
def recurring_list(request):
    schedules = (RecurringTicket.objects.select_related("assignee", "category")
                 .annotate(asset_count=Count("devices", distinct=True)))
    return render(request, "tickets/recurring_list.html", {
        "schedules": schedules, "counts": queue_counts(request.user), "nav": "recurring",
    })


@tech_required
def recurring_edit(request, pk=None):
    """New (?device=.. picks its assets, from an asset page or the Assets bulk bar) or edit."""
    schedule = get_object_or_404(RecurringTicket, pk=pk) if pk else None
    source = request.POST if request.method == "POST" else request.GET
    if schedule and request.method == "GET":
        devices = list(schedule.devices.select_related("asset_type").order_by("hostname"))
    else:
        ids = [i for i in source.getlist("device") if is_id(i)]
        devices = list(Device.objects.filter(pk__in=ids[:RECURRING_DEVICES_MAX + 1]).select_related("asset_type")
                       .order_by("hostname"))
    initial = {} if schedule else {"starts_on": timezone.localdate(), "priority": Ticket.Priority.MEDIUM}
    if schedule and request.method == "POST":
        owner_or_admin(request.user, schedule.created_by)
    form = RecurringForm(request.POST or None, instance=schedule, initial=initial, techs=techs())
    if request.method == "POST" and len(devices) > RECURRING_DEVICES_MAX:
        form.is_valid()
        form.add_error(None, f"A schedule can cover up to {RECURRING_DEVICES_MAX} assets. Nothing was saved.")
    elif request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            if item.pk:
                # The worker may have just run it: work from the row as it is now, and keep it
                # locked until saved so a run can't land in between.
                item.last_run_at = RecurringTicket.objects.select_for_update().get(pk=item.pk).last_run_at
            else:
                item.created_by = request.user
            today = timezone.localdate()
            ran_today = item.last_run_at and timezone.localdate(item.last_run_at) == today
            item.next_on = recurring.first_on_or_after(item, today + timedelta(days=1) if ran_today else today)
            item.save()
            item.devices.set(devices)
        messages.success(request, f"Saved. Next one {item.next_on:%b %-d, %Y}." if item.enabled else "Saved (paused).")
        return redirect("recurring_list")
    return render(request, "tickets/recurring_form.html", {
        "form": form, "schedule": schedule, "devices": devices,
        "can_change": schedule is None or can_change(request.user, schedule.created_by),
        "recent": schedule.tickets.order_by("-created_at")[:10] if schedule else [],
        "counts": queue_counts(request.user), "nav": "recurring",
    })


@tech_required
@require_POST
def recurring_delete(request, pk):
    schedule = get_object_or_404(RecurringTicket, pk=pk)
    owner_or_admin(request.user, schedule.created_by)
    schedule.delete()  # its tickets stay; they just lose the link
    messages.success(request, f"Deleted the schedule “{schedule.summary}”. Tickets it opened are kept.")
    return redirect("recurring_list")


@tech_required
@require_POST
def recurring_add_device(request, pk):
    """From an asset's page: put it on an existing schedule."""
    device = get_object_or_404(Device, pk=pk)
    value = request.POST.get("schedule", "")
    schedule = RecurringTicket.objects.filter(pk=value).first() if is_id(value) else None
    if schedule and schedule.devices.count() >= RECURRING_DEVICES_MAX:
        messages.error(request, f"“{schedule.summary}” already covers {RECURRING_DEVICES_MAX} assets, the most one can.")
    elif schedule:
        schedule.devices.add(device)
        messages.success(request, f"Added to “{schedule.summary}”.")
    return redirect(f"{reverse('device', args=[pk])}#recurring")
