import json
from datetime import date, timedelta

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.utils import timezone
from django.utils.dateparse import parse_date

from accounts.decorators import can_change, owner_or_admin, tech_required
from inventory.models import AssetType
from tickets.models import Category
from tickets.views import queue_counts

from . import custom, definitions  # definitions registers the built-in reports
from . import export
from .models import SavedReport
from .registry import REPORTS, Report, flagged

DEFAULT_CATEGORY = "vulnerab"  # the first category with this in its name ("Vulnerability Mgt")


def quarter_bounds(year, q):
    start = date(year, 3 * q - 2, 1)
    end = (date(year + (q == 4), 1 if q == 4 else 3 * q + 1, 1)) - timedelta(days=1)
    return start, end


def quarters(today, count=8):
    """The last `count` quarters, newest first, starting with the current one."""
    year, q = today.year, (today.month - 1) // 3 + 1
    out = []
    for _ in range(count):
        start, end = quarter_bounds(year, q)
        out.append({"label": f"{year} Q{q}", "start": start, "end": end})
        year, q = (year - 1, 4) if q == 1 else (year, q - 1)
    return out


RENAMED = {"aging-hardware": "lifecycle", "vulnerability-scans": "tickets-by-category"}  # old links and bookmarks


def params_for(report, request):
    if report.search:
        return {"q": " ".join(request.GET.get("q", "").split())[:200]}
    if report.type_filter:
        type_id = request.GET.get("type") or ""
        return {"type": AssetType.objects.filter(pk=type_id).first() if type_id.isdigit() else None}
    if report.scoped:
        return {"scope": "all" if request.GET.get("scope") == "all" else "active"}
    if not report.date_range:
        return {}
    presets = quarters(timezone.localdate())
    try:
        start, end = parse_date(request.GET.get("start") or ""), parse_date(request.GET.get("end") or "")
    except ValueError:  # well-formed but no such day (2026-02-30)
        start = end = None
    if not (start and end):
        # Default to the last finished quarter: that's the one being reported on.
        start, end = presets[1]["start"], presets[1]["end"]
    if start > end:
        start, end = end, start
    category_id = request.GET.get("category")
    if category_id is None:
        category = Category.objects.filter(name__icontains=DEFAULT_CATEGORY).order_by("name").first()
    else:
        category = Category.objects.filter(pk=category_id).first() if category_id.isdigit() else None
    return {"start": start, "end": end, "category": category, "presets": presets}


def subtitle(report, params):
    parts = []
    if report.date_range:
        parts.append(f"Created {params['start']:%b %-d, %Y} – {params['end']:%b %-d, %Y}")
        parts.append(f"Category: {params['category'] or 'all'}")
    if report.search and params.get("q"):
        parts.append(f"Search: {params['q']}")
    if report.type_filter and params.get("type"):
        parts.append(f"Type: {params['type']}")
    if report.scoped:
        parts.append(f"Seen in the last {definitions.ACTIVE_DAYS} days" if params["scope"] == "active"
                     else "All non-retired devices")
    parts.append(f"Generated {timezone.localtime():%b %-d, %Y %-I:%M %p}")
    return " · ".join(parts)


@tech_required
def index(request):
    groups = {}
    for r in REPORTS.values():
        entry = {"report": r}
        if not r.date_range:
            rows = r.build({"scope": "active"} if r.scoped else {})
            entry.update(total=len(rows), flagged=flagged(rows))
        groups.setdefault(r.group, []).append(entry)
    saved = [{"report": r, "summary": custom.describe(r.spec)} for r in SavedReport.objects.all()]
    return render(request, "reports/index.html", {
        "groups": groups, "saved": saved, "counts": queue_counts(request.user), "nav": "reports",
    })


@tech_required
def report_view(request, slug):
    if slug in RENAMED:
        url = reverse("report", args=[RENAMED[slug]])
        return redirect(f"{url}?{request.GET.urlencode()}" if request.GET else url)
    report = REPORTS.get(slug)
    if report is None:
        raise Http404
    params = params_for(report, request)
    rows = report.build(params)
    sub = subtitle(report, params)
    summary = report.summary(rows) if report.summary else None

    fmt = request.GET.get("format")
    if fmt in ("xlsx", "pdf"):
        body = export.excel(report, rows, sub, summary) if fmt == "xlsx" else export.pdf(report, rows, sub, summary)
        mime = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if fmt == "xlsx"
                else "application/pdf")
        response = HttpResponse(body, content_type=mime)
        response["Content-Disposition"] = f'attachment; filename="{export.filename(report, params, fmt)}"'
        return response

    return render(request, "reports/report.html", {
        "report": report, "rows": rows, "params": params, "subtitle": sub, "flagged": flagged(rows),
        "summary": summary, "types": AssetType.objects.filter(replace_years__gt=0) if report.type_filter else None,
        "active_days": definitions.ACTIVE_DAYS,
        "categories": Category.objects.all() if report.date_range else None,
        "counts": queue_counts(request.user), "nav": "reports",
    })


def download(report, rows, subtitle, fmt):
    if fmt == "xlsx":
        body = export.excel(report, rows, subtitle)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        body = export.pdf(report, rows, subtitle)
        mime = "application/pdf"
    response = HttpResponse(body, content_type=mime)
    response["Content-Disposition"] = f'attachment; filename="{export.filename(report, {}, fmt)}"'
    return response


@tech_required
def custom_report(request, pk=None):
    saved = get_object_or_404(SavedReport, pk=pk) if pk else None
    if request.method == "POST":
        try:
            spec = custom.clean_spec(json.loads(request.POST.get("spec") or "{}"))
        except ValueError:
            spec = custom.default_spec("tickets")
        name = request.POST.get("name", "").strip()[:120]
        description = request.POST.get("description", "").strip()[:255]
        action = request.POST.get("action", "run")
        if action in ("delete", "save") and saved:
            owner_or_admin(request.user, saved.created_by)  # "save as" makes your own copy
        if action == "delete" and saved:
            saved.delete()
            messages.success(request, f"Deleted “{saved.name}”.")
            return redirect("reports")
        if action in ("save", "save_as"):
            if not name:
                messages.error(request, "Give the report a name first.")
            else:
                if action == "save_as" or not saved:
                    saved = SavedReport(created_by=request.user)
                saved.name, saved.description, saved.spec = name, description, spec
                saved.save()
                messages.success(request, f"Saved “{saved.name}”.")
                return redirect("custom_report", pk=saved.pk)
    elif saved:
        spec, name, description = custom.clean_spec(saved.spec), saved.name, saved.description
    else:
        spec, name, description = custom.default_spec(request.GET.get("source") or "tickets"), "", ""

    columns, rows, truncated = custom.run(spec)
    report = Report(slug=slugify(name) or "custom-report", title=name or "Custom report", group="Custom",
                    description=description, columns=columns, build=None)
    summary = custom.describe(spec)
    subtitle = f"{summary} · Generated {timezone.localtime():%b %-d, %Y %-I:%M %p}"
    fmt = request.POST.get("format") if request.method == "POST" else request.GET.get("format")
    if fmt in ("xlsx", "pdf"):
        return download(report, rows, subtitle, fmt)
    return render(request, "reports/custom.html", {
        "saved": saved, "can_change": saved is None or can_change(request.user, saved.created_by), "name": name, "description": description, "spec": spec, "meta": custom.builder_meta(),
        "report": report, "rows": rows, "truncated": truncated, "max_rows": custom.MAX_ROWS, "summary": summary,
        "counts": queue_counts(request.user), "nav": "reports",
    })
