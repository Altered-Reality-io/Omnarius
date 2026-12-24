import copy
import logging
from datetime import date, timedelta

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.http import FileResponse, Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from config.ids import is_id
from accounts.decorators import admin_required, owner_or_admin, tech_required
from accounts.models import User
from config.sorting import ordering
from agents.models import Agent
from agents.services import client_ip
from siteconfig import conf
from tickets.models import RecurringTicket, Ticket
from tickets.services import discard_files, safe_filename
from tickets.views import queue_counts

from .forms import DeviceForm, LicenseForm
from .health import drive_rows, secure_boot_cert_rows, security_checks, timeline
from . import assets, csvio, licenses, printing, reminders, vault
from .models import AssetType, CustomField, Device, Site, DeviceFile, DeviceNote, DeviceStatus, DeviceFileAccess, ImportDraft, SoftwareLicense, RecoveryKey, RecoveryKeyAccess, VaultEvent


COMING_DUE_DAYS = 90
log = logging.getLogger(__name__)
PREVIEW_ROWS = 400  # the import preview lists this many rows (counts cover them all)
BULK_TICKET_MAX = 50  # one ticket about more than this is a project, not a ticket


def in_status_for(prefix, status):
    """The Active / Retired / Everything filter, seen through a relation."""
    return {"retired": Q(**{prefix + "retired": True}), "all": Q()}.get(status, Q(**{prefix + "retired": False}))


DEVICE_SORTS = {
    "hostname": [Lower("hostname")],
    "user": [Lower(Coalesce(NullIf("primary_user__display_name", Value("")), "primary_user__username"))],
    "model": [Lower("manufacturer"), Lower("model")],
    "serial": [Lower(NullIf("serial_number", Value("")))],
    "os": [Lower(NullIf("os_name", Value("")))],
    "last_seen": ["last_seen_at"],
}


def filtered_devices(params):
    """The Assets list's filters (search, type, location, status, Active/Retired), read from a
    QueryDict. Bulk actions on "all matching" use this too, so they hit exactly what was shown."""
    search = params.get("q", "").strip()
    dtype = params.get("type", "")
    status = params.get("status", "")
    in_status = {"retired": Q(retired=True), "all": Q()}.get(status, Q(retired=False))
    devices = Device.objects.filter(in_status).select_related("primary_user", "status", "asset_type", "site")
    if dtype == "none":
        devices = devices.filter(asset_type=None)
    elif dtype.isdigit():
        devices = devices.filter(asset_type_id=dtype)
    where = params.get("site", "")
    if where == "none":
        devices = devices.filter(site=None)
    elif where.isdigit():
        devices = devices.filter(site_id=where)
    life = params.get("life", "")
    if life == "none":
        devices = devices.filter(status=None)
    elif life.isdigit():
        devices = devices.filter(status_id=life)
    # A BitLocker "Key ID" (8 hex digits off the recovery screen) finds its PC.
    key_ids = [w.upper() for w in search.split() if len(w) >= 8 and all(c in "0123456789abcdefABCDEF-" for c in w)]
    key_match = Q(recovery_keys__protector_id__startswith="{" + key_ids[0][:8]) if key_ids else Q(pk__in=[])
    for word in search.split():
        devices = devices.filter(key_match | Q(
            Q(hostname__icontains=word) | Q(serial_number__icontains=word) | Q(asset_tag__icontains=word)
            | Q(model__icontains=word) | Q(manufacturer__icontains=word) | Q(current_user__icontains=word)
            | Q(primary_user__display_name__icontains=word) | Q(primary_user__last_name__icontains=word)
            | Q(ip_address__icontains=word) | Q(os_name__icontains=word) | Q(asset_type__name__iexact=word)
            | Q(site__name__iexact=word) | Q(location__icontains=word)
        ))
    return devices.distinct()


def back_to(request, fallback):
    """The page a form asked to return to, if it's one of ours."""
    url = request.POST.get("next", "")
    return url if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}) else fallback


@tech_required
def device_list(request):
    search = request.GET.get("q", "").strip()
    dtype = request.GET.get("type", "")
    status = request.GET.get("status", "")
    where = request.GET.get("site", "")
    life = request.GET.get("life", "")
    in_status = {"retired": Q(retired=True), "all": Q()}.get(status, Q(retired=False))
    devices = filtered_devices(request.GET)
    types = AssetType.objects.annotate(n=Count("devices", filter=in_status_for("devices__", status))).filter(n__gt=0).order_by(
        "order", "name")
    unclassified = Device.objects.filter(in_status, asset_type=None).count()
    sort, order = ordering(request.GET.get("sort", ""), DEVICE_SORTS, "hostname")
    page = Paginator(devices.order_by(*order, "pk"), 60).get_page(request.GET.get("page"))
    statuses = DeviceStatus.objects.annotate(n=Count("devices", filter=in_status_for("devices__", status))).order_by(
        "order", "name")
    sites = Site.objects.annotate(n=Count("devices", filter=in_status_for("devices__", status))).order_by("order", "name")
    context = {"page": page, "search": search, "dtype": dtype, "types": types, "status": status,
               "statuses": statuses, "life": life, "sites": sites, "where": where,
               "no_site": Device.objects.filter(in_status, site=None).count(), "sort": sort, "unclassified": unclassified,
               "total": Device.objects.filter(in_status).count(),
               "retired_total": Device.objects.filter(retired=True).count(),
               "filters": request.GET.urlencode(),
               "due_soon": len(reminders.coming_due(back=0, ahead=30)[1]),
               "counts": queue_counts(request.user), "nav": "devices"}
    if request.headers.get("HX-Request") and request.headers.get("HX-Target") == "device-results":
        return render(request, "inventory/_device_results.html", {**context, "partial": True})
    context["people"] = User.objects.filter(is_active=True).exclude(email="").order_by("first_name", "last_name")
    return render(request, "inventory/list.html", context)


def csv_response(text, name=None):
    response = HttpResponse("\ufeff" + text, content_type="text/csv; charset=utf-8")  # BOM: Excel reads UTF-8 right
    name = name or f"assets-{timezone.localdate():%Y-%m-%d}.csv"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


@tech_required
def coming_due(request):
    today = timezone.localdate()
    past, soon = reminders.coming_due(today, back=30, ahead=COMING_DUE_DAYS)
    return render(request, "inventory/due.html", {
        "sections": [(f"Next {COMING_DUE_DAYS} days", soon, "Nothing coming due."),
                     ("Passed in the last 30 days", past[::-1], "Nothing passed recently.")],
        "soon": soon, "ahead": COMING_DUE_DAYS, "today": today,
        "warranty_days": conf.WARRANTY_REMIND_DAYS,
        "fields": CustomField.objects.filter(kind=CustomField.Kind.DATE, remind_days__isnull=False),
        "counts": queue_counts(request.user), "nav": "devices"})


@tech_required
def device_export(request):
    """The Assets list as it's filtered now, as CSV."""
    return csv_response(csvio.export(filtered_devices(request.GET)))


def _draft(request, lock=False):
    pk = request.POST.get("draft")
    drafts = ImportDraft.objects.select_for_update() if lock else ImportDraft.objects
    draft = drafts.filter(user=request.user, pk=pk).first() if is_id(pk) else None
    if draft is None:
        raise csvio.FileError("That preview has expired. Choose the file again.")
    return draft


def _card(build, device, empty):
    """A Health card from the agent's facts. If odd data still trips one up, that card is
    left out (and logged) rather than the whole page failing."""
    try:
        return build(device)
    except Exception:
        log.exception("device %s: couldn't build %s from its facts", device.pk, getattr(build, "__name__", build))
        return empty


@tech_required
def device_import(request):
    """Upload, preview (nothing saved), then import. Between the steps the file's text waits
    in an ImportDraft (one per person, a day at most), so a 2 MB file isn't posted back."""
    context = {"counts": queue_counts(request.user), "nav": "devices"}
    if request.method == "GET":
        if request.GET.get("template"):
            return csv_response(csvio.template(), "assets-template.csv")
        return render(request, "inventory/import.html", context)
    try:
        ImportDraft.objects.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()
        if request.FILES.get("file"):
            text, mapping = csvio.read_upload(request.FILES["file"]), None
            ImportDraft.objects.filter(user=request.user).delete()
            draft = ImportDraft.objects.create(user=request.user, text=text)
        elif request.POST.get("action") == "import":
            # Locked and used up in one go: a double click imports once; the second click
            # waits, then finds the preview gone.
            with transaction.atomic():
                draft = _draft(request, lock=True)
                done = csvio.apply(draft.text, request.POST.getlist("map"), request.user)
                draft.delete()
            messages.success(request, f"Imported: {done['new']} new, {done['update']} updated"
                             + (f", {done['skip']} skipped (problems)" if done["skip"] else "") + ".")
            return redirect("devices")
        else:
            draft = _draft(request)
            text, mapping = draft.text, request.POST.getlist("map")
        headers, mapping, rows, summary = csvio.plan(text, mapping)
    except csvio.FileError as e:
        messages.error(request, str(e))
        return render(request, "inventory/import.html", context)
    fields = csvio.fields_for_mapping()
    return render(request, "inventory/import.html", {
        **context, "draft": draft, "summary": summary, "rows": rows, "fields": fields,
        "columns": list(zip(headers, mapping)), "shown": PREVIEW_ROWS,
    })


@tech_required
@require_POST
def device_bulk(request):
    """The bar over the Assets list: one change to every asset ticked (or every one the
    filters match), each logged in its history like a change made on its own page."""
    back = request.POST.get("back", "")
    back = reverse("devices") + (f"?{back}" if back else "")
    if request.POST.get("all_matching"):
        devices = filtered_devices(QueryDict(request.POST.get("filters", "")))
    else:
        ids = [i for i in request.POST.getlist("pick") if i.isdigit()]
        devices = Device.objects.filter(pk__in=ids)
    devices = list(devices.select_related("asset_type", "status", "site", "primary_user"))
    action = request.POST.get("action", "")
    if not devices:
        messages.error(request, "Tick some assets first.")
        return redirect(back)
    if action == "export":
        return csv_response(csvio.export(Device.objects.filter(pk__in=[d.pk for d in devices])))
    if action == "ticket":
        query = "&".join(f"device={d.pk}" for d in devices[:BULK_TICKET_MAX])
        return redirect(f"{reverse('ticket_new')}?{query}")
    if action == "recurring":
        query = "&".join(f"device={d.pk}" for d in devices[:300])
        return redirect(f"{reverse('recurring_new')}?{query}")
    if action == "labels":
        query = "&".join(f"device={d.pk}" for d in devices[:printing.LABEL_MAX])
        return redirect(f"{reverse('device_labels')}?{query}")
    try:
        done = assets.bulk(devices, action, request.POST, request.user)
    except assets.BulkError as e:
        messages.error(request, str(e))
        return redirect(back)
    messages.success(request, done)
    return redirect(back)


@tech_required
def device_detail(request, pk):
    device = get_object_or_404(Device.objects.select_related(
        "primary_user", "status", "asset_type", "site", "attached_to__asset_type", "attached_to__primary_user"), pk=pk)
    return render(request, "inventory/detail.html", {
        "device": device,
        "statuses": DeviceStatus.objects.all(),
        "disks": device.disks.all(),
        "device_licenses": device.licenses.filter(retired=False).prefetch_related("software"),
        "checks": _card(security_checks, device, []),
        "drives": _card(drive_rows, device, []),
        "sb_certs": _card(secure_boot_cert_rows, device, []),
        "timeline": _card(timeline, device, None),
        "recovery_keys": device.recovery_keys.all(),
        "key_accesses": RecoveryKeyAccess.objects.filter(recovery_key__device=device).select_related(
            "user", "recovery_key")[:8],
        # Windows volumes only: LUKS on Linux ("On (LUKS)") has no recovery key to keep here.
        "bitlocker_on": any(d.bitlocker.startswith("On") and not d.name.startswith("/") for d in device.disks.all()),
        "vault": vault.current(),
        "adapters": device.adapters.all(),
        "software": device.software.select_related("software").order_by("software__name"),
        "files": device.files.select_related("uploaded_by").annotate(opened=Count("accesses")),
        "tickets": device.tickets.select_related("requester").order_by("-created_at")[:25],
        **attach_context(device),
        "custom": custom_rows(device),
        "note_log": device.note_log.select_related("by"),
        "schedules": device.recurring_tickets.all(),
        "other_schedules": RecurringTicket.objects.exclude(devices=device),
        "events": assets.history(device)[:60],
        "today": timezone.localdate(),
        "counts": queue_counts(request.user),
        "nav": "devices",
    })


@tech_required
@require_POST
def device_note_add(request, pk):
    device = get_object_or_404(Device, pk=pk)
    try:
        assets.add_note(device, request.POST.get("text"), request.user)
    except assets.BulkError as e:
        messages.error(request, str(e))
    return redirect(f"{reverse('device', args=[pk])}#notes")


@tech_required
@require_POST
def device_note_delete(request, pk):
    note = get_object_or_404(DeviceNote, pk=pk)
    if not note.can_delete(request.user):
        messages.error(request, "Only whoever wrote a note, or an admin, can delete it.")
    else:
        note.delete()
        messages.success(request, "Note deleted.")
    return redirect(f"{reverse('device', args=[note.device_id])}#notes")


@tech_required
def device_sheet(request, pk):
    """One asset on a page, to print: what it is, whose it is, what it cost, and a QR code."""
    device = get_object_or_404(Device.objects.select_related(
        "primary_user", "status", "asset_type", "site", "attached_to__asset_type"), pk=pk)
    url = printing.asset_url(request, device)
    return render(request, "inventory/sheet.html", {
        "device": device, "url": url, "qr": printing.qr_svg(url), "custom": custom_rows(device),
        "attached": device.attached.filter(retired=False).select_related("asset_type").order_by("hostname"),
        "disks": device.disks.all() if device.is_computer else [],
        "adapters": device.adapters.all() if device.is_computer else [],
        "now": timezone.localtime(),
    })


@tech_required
def device_labels(request):
    """QR labels for the asset(s) in ?device=, laid out for a label sheet or a label printer."""
    ids = [i for i in request.GET.getlist("device") if is_id(i)][:printing.LABEL_MAX]
    found = {d.pk: d for d in Device.objects.filter(pk__in=ids).select_related("asset_type")}
    devices = [found[int(i)] for i in dict.fromkeys(ids) if int(i) in found]
    size = request.GET.get("size") if request.GET.get("size") in printing.LABEL_SIZES else "sheet"
    labels = []
    for d in devices:
        url = printing.asset_url(request, d)
        labels.append({"device": d, "url": url, "qr": printing.qr_svg(url)})
    try:
        skip = max(0, min(29, int(request.GET.get("skip") or 0))) if size == "sheet" else 0
    except ValueError:
        skip = 0
    return render(request, "inventory/labels.html", {
        "labels": labels, "size": size, "sizes": printing.LABEL_SIZES, "skip": range(skip), "skip_n": skip,
        "ids": "&".join(f"device={d.pk}" for d in devices), "has_qr": printing.segno is not None,
    })


def attach_context(device):
    """The Attached section: a computer lists what goes with it; an accessory says what it goes with.
    Suggestions are the same person's loose accessories, or that person's computers."""
    if device.is_computer:
        suggest = (assets.attachable(device).filter(attached_to=None, primary_user=device.primary_user)[:8]
                   if device.primary_user_id and not device.retired else [])
        return {"attached": device.attached.filter(retired=False).select_related("asset_type").order_by("hostname"),
                "attach_suggest": suggest}
    suggest = []
    if device.primary_user_id and not device.attached_to_id and not device.retired:
        suggest = assets.computers_for(device).filter(primary_user=device.primary_user)[:4]
    return {"attach_suggest": suggest}


@tech_required
def attach_search(request, pk):
    """Live search in the Attached box: accessories for a computer, computers for an accessory."""
    device = get_object_or_404(Device, pk=pk)
    words = request.GET.get("q", "").split()
    found = []
    if words:
        found = (assets.attachable(device, words) if device.is_computer else assets.computers_for(device, words))
        found = found.order_by("hostname")[:8]
    return render(request, "inventory/_attach_results.html", {"device": device, "found": found, "searched": bool(words)})


@tech_required
@require_POST
def device_attach(request, pk):
    """Attach: `pk` is the page we're on; the other side comes in the form. Either side may be the computer."""
    device = get_object_or_404(Device.objects.select_related("asset_type", "primary_user"), pk=pk)
    other = get_object_or_404(Device.objects.select_related("asset_type", "primary_user"), pk=request.POST.get("other"))
    item, computer = (other, device) if device.is_computer else (device, other)
    try:
        assets.attach(item, computer, request.user)
        who = f" ({computer.primary_user})" if computer.primary_user else ""
        messages.success(request, f"{item.hostname} attached to {computer.hostname}{who}.")
    except assets.AttachError as e:
        messages.error(request, str(e))
    return redirect(back_to(request, reverse("device", args=[pk]) + "#attached"))


@tech_required
@require_POST
def device_detach(request, pk):
    item = get_object_or_404(Device, pk=pk)
    computer = item.attached_to
    assets.detach(item, request.user)
    if computer:
        messages.success(request, f"{item.hostname} detached from {computer.hostname}. It stays with "
                                  f"{item.primary_user or 'nobody'}.")
    return redirect(back_to(request, reverse("device", args=[pk]) + "#attached"))


MANY_COMPUTERS = 4


@tech_required
def suggested_links(request):
    """Accessories that have a person but aren't attached to any computer: one click each,
    or all the sure ones (their person has exactly one computer) at once."""
    rows = assets.suggested_links()
    if request.method == "POST":
        if request.POST.get("action") == "all_sure":
            n = 0
            with transaction.atomic():
                for item, pcs in rows:
                    if len(pcs) == 1:
                        assets.attach(item, pcs[0], request.user)
                        n += 1
            messages.success(request, f"Attached {n} item{pluralize(n)}.")
        return redirect("suggested_links")
    # Sure matches first; an account with many computers (a shared IT login) last, folded away.
    rows.sort(key=lambda r: (len(r[1]) > MANY_COMPUTERS, len(r[1]) != 1))
    return render(request, "inventory/links.html", {
        "rows": [r for r in rows if len(r[1]) <= MANY_COMPUTERS],
        "shared": [r for r in rows if len(r[1]) > MANY_COMPUTERS], "total": len(rows),
        "sure": sum(1 for _, pcs in rows if len(pcs) == 1),
        "counts": queue_counts(request.user), "nav": "devices",
    })


@tech_required
def people(request):
    """People who have equipment. A search also finds anyone else by name or email."""
    search = request.GET.get("q", "").strip()
    active = Q(devices__retired=False)
    computer = active & Q(devices__asset_type__category=AssetType.Category.COMPUTER)
    folks = User.objects.annotate(
        n_computers=Count("devices", filter=computer, distinct=True),
        n_items=Count("devices", filter=active & ~Q(devices__asset_type__category=AssetType.Category.COMPUTER),
                      distinct=True),
    )
    if search:
        for word in search.split():
            folks = folks.filter(Q(display_name__icontains=word) | Q(first_name__icontains=word)
                                 | Q(last_name__icontains=word) | Q(email__icontains=word)
                                 | Q(department__icontains=word))
    else:
        folks = folks.filter(active).distinct()
    folks = folks.order_by(Lower(Coalesce(NullIf("display_name", Value("")), "username")))
    return render(request, "inventory/people.html", {
        "people": folks, "search": search, "counts": queue_counts(request.user), "nav": "people",
    })


@tech_required
def person(request, pk):
    who = get_object_or_404(User, pk=pk)
    mine = (Device.objects.filter(primary_user=who, retired=False)
            .select_related("asset_type", "status", "attached_to").order_by("hostname"))
    computers = [d for d in mine if d.is_computer]
    on = {pc.pk: [] for pc in computers}
    loose = []
    for d in mine:
        if d.is_computer:
            continue
        if d.attached_to_id in on:
            on[d.attached_to_id].append(d)
        else:
            loose.append(d)
    tickets = Ticket.objects.filter(requester=who).order_by("-created_at")
    return render(request, "inventory/person.html", {
        "who": who,
        "sets": [(pc, on[pc.pk]) for pc in computers],
        "loose": loose,
        "open_tickets": tickets.exclude(status=Ticket.Status.CLOSED)[:20],
        "recent_tickets": tickets.filter(status=Ticket.Status.CLOSED)[:10],
        "past": assets.DeviceEvent.objects.filter(person=who).select_related("device", "by", "other")[:40],
        "counts": queue_counts(request.user), "nav": "people",
    })


MAX_DEVICE_FILE_BYTES = 25 * 1024 * 1024


def custom_suggestions():
    """Values already used in each text custom field, offered as you type."""
    used = {}
    for cf in CustomField.objects.filter(kind=CustomField.Kind.TEXT):
        values = Device.objects.filter(**{f"custom__{cf.key}__isnull": False}).values_list(f"custom__{cf.key}", flat=True)
        used[cf.key] = sorted({v for v in values if isinstance(v, str) and v})[:50]
    return used


def custom_rows(device):
    """(name, display value) for each custom field this asset has a value in."""
    stored = device.custom or {}
    rows = []
    for cf in CustomField.objects.all():
        value = stored.get(cf.key)
        if value is None:
            continue
        if cf.kind == CustomField.Kind.YESNO:
            value = "Yes" if value else "No"
        elif cf.kind == CustomField.Kind.DATE:
            try:
                value = date.fromisoformat(value)
            except (TypeError, ValueError):
                pass
        rows.append((cf.name, value))
    return rows


def device_form_page(request, form, device=None, source=None):
    return render(request, "inventory/device_form.html", {
        "form": form, "device": device, "source": source,
        "people": User.objects.filter(is_active=True).exclude(email="").order_by("first_name", "last_name"),
        "categories": {str(t.pk): t.category for t in AssetType.objects.all()},
        "custom_suggestions": custom_suggestions(),
        "location_details": Device.objects.filter(retired=False).exclude(location="")
                            .values_list("location", flat=True).distinct().order_by("location"),
        "delete_blockers": delete_blockers(device) if device else [],
        "counts": queue_counts(request.user), "nav": "devices",
    })


@tech_required
def device_new(request):
    """A new asset; with ?copy=<id>, its form starts as a copy of that one (see assets.copy_of)."""
    source = request.GET.get("copy", "")
    source = Device.objects.filter(pk=source).select_related("asset_type").first() if is_id(source) else None
    if request.method == "POST":
        form = DeviceForm(request.POST)
    else:
        form = DeviceForm(instance=assets.copy_of(source) if source else None)
        if source:
            form.initial["hostname"] = assets.next_name(source.hostname)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            device = form.save()
            assets.log(device, assets.E.ADDED, request.user,
                       detail=f"copied from {source.hostname}"[:255] if source else "")
            if device.primary_user:
                assets.log(device, assets.E.ASSIGNED, request.user, person=device.primary_user)
        messages.success(request, f"Added {device.hostname}.")
        if request.POST.get("again"):
            return redirect(f"{reverse('device_new')}?copy={device.pk}")
        return redirect("device", pk=device.pk)
    return device_form_page(request, form, source=source)


@tech_required
def device_edit(request, pk):
    device = get_object_or_404(Device, pk=pk)
    before = copy.copy(device)
    form = DeviceForm(request.POST or None, instance=device)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            moved = assets.record_edit(device, before, request.user)
        if moved:
            names = ", ".join(d.hostname for d in moved)
            messages.success(request, f"Saved. Went along to {device.primary_user or 'nobody'}: {names}.")
        else:
            messages.success(request, "Saved.")
        return redirect("device", pk=device.pk)
    return device_form_page(request, form, device)


def delete_blockers(device):
    """Reasons a device must be retired rather than deleted. Retired is the archive; delete is
    only for records that were never real assets (scanner junk, typos). Deleting cascades to its
    BitLocker keys and files (the vault is the only copy of the keys), and a device an
    agent still reports for would just be re-created by its next report."""
    reasons = []
    if n := device.tickets.count():
        reasons.append(f"{n} linked ticket{pluralize(n)}")
    if n := device.recovery_keys.count():
        reasons.append(f"{n} BitLocker recovery key{pluralize(n)}")
    if n := device.files.count():
        reasons.append(f"{n} file{pluralize(n)}")
    recent = timezone.now() - timedelta(days=30)
    if device.agents.filter(status=Agent.Status.APPROVED, last_contact_at__gte=recent).exists():
        reasons.append("an agent that reported in the last 30 days")
    return reasons


@tech_required
@require_POST
def device_status(request, pk):
    """The status dropdown on the device page."""
    device = get_object_or_404(Device, pk=pk)
    old = device.status
    value = request.POST.get("status", "")
    device.status = DeviceStatus.objects.filter(pk=value).first() if value.isdigit() else None
    if device.status != old:
        device.save(update_fields=["status", "updated_at"])
        assets.record_status(device, old, request.user)
    return redirect("device", pk=pk)


@admin_required
@require_POST
def device_delete(request, pk):
    device = get_object_or_404(Device, pk=pk)
    if blockers := delete_blockers(device):
        messages.error(request, f"{device.hostname} has {', '.join(blockers)}. Retire it instead.")
        return redirect("device_edit", pk=pk)
    if request.POST.get("confirm", "").strip().lower() != device.hostname.lower():
        messages.error(request, "Type the device name to confirm.")
        return redirect("device_edit", pk=pk)
    device.delete()
    messages.success(request, f"Deleted {device.hostname}.")
    return redirect("devices")


@tech_required
@require_POST
def device_file_upload(request, pk):
    device = get_object_or_404(Device, pk=pk)
    uploads = request.FILES.getlist("files")
    too_big = [f.name for f in uploads if f.size > MAX_DEVICE_FILE_BYTES]
    if too_big:
        messages.error(request, f"Over 25 MB, not uploaded: {', '.join(too_big)}")
    for f in uploads:
        if f.size <= MAX_DEVICE_FILE_BYTES:
            df = DeviceFile(device=device, filename=f.name[:255], content_type=(f.content_type or "")[:255],
                            size=f.size, uploaded_by=request.user)
            df.file.save(safe_filename(f.name), f, save=True)
    if uploads and not too_big:
        messages.success(request, f"Uploaded {len(uploads)} file{'s' if len(uploads) != 1 else ''}.")
    return redirect(f"{reverse('device', args=[pk])}#files")


@tech_required
@require_POST
def device_file_delete(request, pk):
    df = get_object_or_404(DeviceFile, pk=pk)
    owner_or_admin(request.user, df.uploaded_by)
    device_id, name = df.device_id, df.filename
    with transaction.atomic():
        discard_files([df.file.name])
        df.delete()
    messages.success(request, f"Deleted {name}.")
    return redirect(f"{reverse('device', args=[device_id])}#files")


@tech_required
def device_file(request, pk):
    df = get_object_or_404(DeviceFile, pk=pk)
    if not df.file or not df.file.storage.exists(df.file.name):
        raise Http404("File is missing from storage")
    DeviceFileAccess.objects.create(file=df, user=request.user, ip_address=client_ip(request))
    # Always a download, never rendered on our site, whatever the file really is.
    response = FileResponse(df.file.open("rb"), as_attachment=True, filename=df.filename,
                            content_type="application/octet-stream")
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@tech_required
@require_POST
@never_cache
@sensitive_post_parameters("passphrase")
@sensitive_variables()  # the passphrase and the revealed key, in this frame's locals
def recovery_key_reveal(request, pk):
    key = get_object_or_404(RecoveryKey.objects.select_related("device"), pk=pk)
    passphrase, reason = request.POST.get("passphrase", ""), request.POST.get("reason", "").strip()
    context = {"key": key, "reason": reason}
    if len(reason) < 3:
        context["error"] = "Say why you need it (a ticket number is fine)."
    else:
        try:
            context["password"] = vault.reveal(key, passphrase, user=request.user, reason=reason,
                                               ip=client_ip(request))
        except vault.TooManyAttempts:
            context["error"] = "Too many wrong passphrases. Try again in 15 minutes."
        except vault.TooManyReveals:
            context["error"] = (f"You've revealed {vault.reveal_limit()} different keys in the last 24 hours, the most "
                                "one person can. The admins have been sent a ticket; an admin can raise the limit "
                                "on the Settings page.")
        except vault.WrongPassphrase:
            context["error"] = "Wrong passphrase. This attempt was logged."
        except vault.UnreadableKey:
            context["error"] = ("The passphrase is right, but this stored key is damaged and can't be decrypted. "
                                "The PC's next report replaces it; or use another key for this drive.")
    return render(request, "inventory/_recovery_reveal.html", context)


@admin_required
@never_cache
@sensitive_post_parameters("old", "new", "confirm", "code")
@sensitive_variables()
def vault_page(request):
    current = vault.current()
    ip = client_ip(request)
    shown_code = None
    if request.method == "POST":
        action = request.POST.get("action")
        new, confirm = request.POST.get("new", ""), request.POST.get("confirm", "")
        try:
            if action in ("create", "change", "reset") and new != confirm:
                raise ValueError("The two passphrases don't match.")
            if action == "create" and not current:
                current, shown_code = vault.create(new, request.user, ip)
                messages.success(request, "Vault created. Agents start sending recovery keys at their next check-in.")
            elif action == "change" and current:
                vault.change_passphrase(current, request.POST.get("old", ""), new, request.user, ip)
                messages.success(request, "Passphrase changed. Update your password manager and tell the other admins.")
                return redirect("vault")
            elif action == "regenerate" and current:
                shown_code = vault.regenerate_recovery_code(current, request.POST.get("old", ""), request.user, ip)
                messages.success(request, "New recovery code made. The old one no longer works.")
            elif action == "reset" and current:
                shown_code = vault.reset_with_recovery_code(current, request.POST.get("code", ""), new,
                                                            request.user, ip)
                messages.success(request, "Passphrase reset. The recovery code you used is now dead; save the new one.")
        except vault.TooManyAttempts:
            messages.error(request, "Too many wrong attempts. Try again in 15 minutes.")
        except vault.WrongPassphrase:
            messages.error(request, "The current passphrase is wrong. That attempt was logged.")
        except vault.WrongRecoveryCode:
            messages.error(request, "That recovery code doesn't match. That attempt was logged.")
        except ValueError as e:
            messages.error(request, str(e))
        # Always redirect: a refresh mustn't send the form again (that would make yet another
        # recovery code and kill the one just written down). The code is shown once, from the
        # session, on the page the redirect lands on.
        if shown_code:
            request.session["vault_shown_code"] = shown_code
        return redirect("vault")
    shown_code = request.session.pop("vault_shown_code", None)
    return render(request, "inventory/vault.html", {
        "vault": current,
        "shown_code": shown_code,
        "min_length": vault.MIN_PASSPHRASE,
        "key_count": RecoveryKey.objects.count(),
        "device_count": RecoveryKey.objects.values("device").distinct().count(),
        "accesses": RecoveryKeyAccess.objects.select_related("user", "recovery_key__device")[:100],
        "events": VaultEvent.objects.select_related("user")[:50],
        "counts": queue_counts(request.user),
        "nav": "vault",
    })


# ---- Licenses ----------------------------------------------------------------------------

@tech_required
def license_list(request):
    show = request.GET.get("show") if request.GET.get("show") in ("active", "review", "retired", "all") else "active"
    search = request.GET.get("q", "").strip()[:200]
    groups = licenses.groups(show, search)
    return render(request, "inventory/licenses.html", {
        "groups": groups, "show": show, "search": search, "nav": "licenses", "counts": queue_counts(request.user),
        "coverage": licenses.coverage(),
        "keys": len({lic.pk for g in groups for lic in g.licenses}), "over": sum(1 for g in groups if g.over),
        "open": int(request.GET["open"]) if is_id(request.GET.get("open")) else None,
    })


def _license_form(request, lic, initial=None):
    form = LicenseForm(request.POST or None, instance=lic, initial=initial)
    if request.method == "POST" and form.is_valid():
        lic = form.save()
        messages.success(request, "License saved.")
        return redirect(f"{reverse('licenses')}?open={lic.pk}#license-{lic.pk}")
    return render(request, "inventory/license_form.html", {
        "form": form, "lic": lic if lic.pk else None, "nav": "licenses", "counts": queue_counts(request.user),
        "accesses": lic.accesses.select_related("user")[:50] if lic.pk else [],
    })


@tech_required
@sensitive_post_parameters("key")
def license_new(request):
    device = Device.objects.filter(pk=request.GET.get("device")).first() if is_id(request.GET.get("device")) else None
    return _license_form(request, SoftwareLicense(), {"on_pcs": device.hostname} if device else None)


@tech_required
@sensitive_post_parameters("key")
def license_edit(request, pk):
    return _license_form(request, get_object_or_404(SoftwareLicense, pk=pk))


@tech_required
@require_POST
@never_cache
def license_key(request, pk):
    """The full key, once, logged. One person sees only so many different keys a day (a
    stolen login can't copy them all); at the limit the admins get a ticket."""
    from . import licenses
    lic = get_object_or_404(SoftwareLicense, pk=pk)
    if not licenses.may_reveal(request.user, lic, client_ip(request)):
        return render(request, "inventory/_license_key.html", {"lic": lic, "refused": licenses.REVEALS_PER_DAY})
    return render(request, "inventory/_license_key.html", {"lic": lic, "shown": True})


@admin_required
@require_POST
def license_delete(request, pk):
    lic = get_object_or_404(SoftwareLicense, pk=pk)
    lic.delete()
    messages.success(request, "License deleted.")
    return redirect("licenses")
