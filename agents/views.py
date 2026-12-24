from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.decorators import admin_required, tech_required
from config.ids import is_id
from inventory.models import Device
from siteconfig import conf
from tickets.views import queue_counts

from . import services
from .models import Agent, BlockedAgent

BOTH_FRESH = timedelta(days=7)


def both_q():
    """A Spiceworks agent whose PC already reports through our own agent (a report in the last
    week, not just an approval that may have outlived a broken install): safe to uninstall."""
    native = Agent.objects.filter(device=OuterRef("device"), kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED,
                                  last_report_at__gte=timezone.now() - BOTH_FRESH)
    return Q(Exists(native), status=Agent.Status.APPROVED, kind=Agent.Kind.SPICEWORKS)


FILTERS = {
    "active": ("Approved", Q(status=Agent.Status.APPROVED)),
    "spiceworks": ("Spiceworks agents", Q(status=Agent.Status.APPROVED, kind=Agent.Kind.SPICEWORKS)),
    "both": ("Both agents", None),  # both_q(), built per request (it depends on the time)
    "native": ("Helpdesk agents", Q(status=Agent.Status.APPROVED, kind=Agent.Kind.NATIVE)),
    "inactive": ("Rejected / retired", ~Q(status__in=[Agent.Status.APPROVED, Agent.Status.PENDING])),
}


@tech_required
def agent_list(request):
    view = request.GET.get("view", "active")
    if view not in FILTERS:
        view = "active"
    filters = {k: (label, q if q is not None else both_q()) for k, (label, q) in FILTERS.items()}
    services.settle_uninstalls()
    blocked = list(BlockedAgent.objects.select_related("blocked_by"))
    pending = list(Agent.objects.filter(status=Agent.Status.PENDING).order_by("-enrolled_at"))
    for agent in pending:
        agent.suggested = services.match_device(agent)
    agents = (
        Agent.objects.filter(filters[view][1]).select_related("device")
        .order_by("-last_contact_at", "hostname")
    )
    return render(request, "agents/list.html", {
        "pending": pending,
        "agents": agents,
        "view": view,
        "filters": {k: (label, Agent.objects.filter(q).count()) for k, (label, q) in filters.items()},
        "enrollment_configured": bool(conf.AGENT_ENROLLMENT_KEY),
        # Only a concern while the old Spiceworks endpoint is switched on (LEGACY_HOSTNAME).
        "legacy_configured": bool(conf.LEGACY_AGENT_KEY) or not settings.LEGACY_HOSTNAME,
        "blocked": blocked,
        "blocked_uids": {b.uid for b in blocked},
        "counts": queue_counts(request.user),
        "nav": "agents",
    })


@tech_required
@require_POST
def agent_action(request, pk):
    agent = get_object_or_404(Agent, pk=pk)
    action = request.POST.get("action")
    if action != "scan" and not request.user.is_admin:
        raise PermissionDenied  # letting agents in or cutting them off is for admins
    name = agent.hostname or agent.uid
    if action == "approve" and agent.kind == Agent.Kind.NATIVE and not agent.token_hash:
        # Rejecting clears the token, so approving now would leave no working credential.
        messages.error(request, f"{name} no longer has a working token. It has to enroll again.")
    elif action == "approve" and agent.status in (Agent.Status.PENDING, Agent.Status.REJECTED):
        target = request.POST.get("device", "")
        if target == "new":
            device = services.new_device(agent)
        else:
            device = get_object_or_404(Device, pk=target) if target else None
        device = services.approve(agent, request.user, device=device)
        messages.success(request, f"Approved {name}; reporting into {device.hostname}.")
    elif action == "reject" and agent.status == Agent.Status.PENDING:
        agent.status = Agent.Status.REJECTED
        agent.token_hash = ""
        agent.pending_snapshot = None
        agent.save(update_fields=["status", "token_hash", "pending_snapshot"])
        messages.success(request, f"Rejected {name}.")
    elif action == "revoke" and agent.kind == Agent.Kind.NATIVE and agent.status == Agent.Status.APPROVED:
        agent.status = Agent.Status.REVOKED
        agent.token_hash = ""
        agent.save(update_fields=["status", "token_hash"])
        messages.success(request, f"Revoked {name}. It has to enroll again.")
    elif action == "block" and agent.kind == Agent.Kind.NATIVE and agent.status in (
            Agent.Status.APPROVED, Agent.Status.PENDING, Agent.Status.REVOKED, Agent.Status.REJECTED):
        was = agent.status
        services.block(agent, request.user)
        done = {Agent.Status.APPROVED: "Revoked and blocked", Agent.Status.PENDING: "Rejected and blocked"}
        messages.success(request, f"{done.get(was, 'Blocked')} {name}. If it is still installed it will be refused "
                                  "when it tries to enroll again. Unblock it under Blocked PCs.")
    elif action == "uninstall" and agent.kind == Agent.Kind.SPICEWORKS and agent.status == Agent.Status.APPROVED:
        agent.status = Agent.Status.RETIRING
        agent.save(update_fields=["status"])
        messages.success(request, f"{name} will be told to uninstall the Spiceworks agent at its next "
                                  "check-in. It shows as Uninstalled once it has been silent for an hour.")
    elif action == "scan" and agent.status == Agent.Status.APPROVED:
        agent.scan_requested = True
        agent.save(update_fields=["scan_requested"])
        messages.success(request, f"{name} will send a fresh scan at its next check-in.")
    elif action == "delete" and not agent.is_active:
        agent.delete()
        messages.success(request, f"Deleted {name}. It can enroll again.")
    else:
        messages.error(request, "That action does not apply to this agent.")
    next_url = request.POST.get("next", "")
    return redirect(next_url if url_has_allowed_host_and_scheme(next_url, allowed_hosts=None) else "agents")



@admin_required
@require_POST
def uninstall_both(request):
    """Tell every Spiceworks agent on a PC that already runs the helpdesk agent to uninstall."""
    # Only the PCs the tech was shown, and only if they still qualify.
    shown = [i for i in request.POST.getlist("agent") if is_id(i)]
    n = Agent.objects.filter(both_q(), pk__in=shown).update(status=Agent.Status.RETIRING)
    if n:
        messages.success(request, f"{n} PC{'s' if n != 1 else ''} will be told to uninstall the Spiceworks agent "
                                  "at their next check-in (every 5 minutes while they're on).")
    else:
        messages.info(request, "No PC has both agents.")
    return redirect(f"{reverse('agents')}?view=both")


@admin_required
@require_POST
def agent_unblock(request, pk):
    block = get_object_or_404(BlockedAgent, pk=pk)
    block.delete()
    messages.success(request, f"Unblocked {block.hostname or block.uid}. It goes to the approval queue next time "
                              "it enrolls (a PC with a revoked agent always waits for a tech).")
    return redirect("agents")
