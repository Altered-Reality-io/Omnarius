import hashlib
import hmac
import json
import logging
import secrets
from datetime import timedelta

from django.db import models, transaction
from django.utils import timezone

from inventory.models import Device
from siteconfig import conf

from .ingest import apply_snapshot, merge_snapshot, shape, strip_nul
from .models import Agent, BlockedAgent

log = logging.getLogger(__name__)


def hash_secret(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def issue_token(agent):
    """Our agent's credential is "<agent id>.<secret>"; only the hash is kept."""
    secret = secrets.token_urlsafe(32)
    agent.token_hash = hash_secret(secret)
    return f"{agent.pk}.{secret}"


def agent_for_token(token):
    agent_id, _, secret = (token or "").partition(".")
    if not agent_id.isdigit() or not secret:
        return None
    agent = Agent.objects.filter(pk=int(agent_id), kind=Agent.Kind.NATIVE).select_related("device").first()
    if agent and agent.token_hash and hmac.compare_digest(agent.token_hash, hash_secret(secret)):
        return agent
    return None


def client_ip(request):
    # Behind the reverse proxy the real address is in X-Forwarded-For. Caddy replaces what
    # clients send, so there's one entry; the last one is taken anyway, because a proxy that
    # appends instead would leave a client's made-up address first.
    forwarded = request.headers.get("X-Forwarded-For", "")
    return ((forwarded.split(",")[-1].strip() or request.META.get("REMOTE_ADDR")) or "")[:64] or None


UNINSTALL_QUIET = timedelta(hours=1)  # Spiceworks agents check in every 5 minutes


def settle_uninstalls():
    """Spiceworks agents that were told to uninstall and have since gone quiet are done."""
    Agent.objects.filter(
        status=Agent.Status.RETIRING, uninstall_sent_at__isnull=False,
        last_contact_at__lt=timezone.now() - UNINSTALL_QUIET,
    ).update(status=Agent.Status.RETIRED)


def _moved(old, new):
    """From one address to a different public one (a LAN or VPN address changing is normal)."""
    import ipaddress
    try:
        return bool(old and new and old != new and not ipaddress.ip_address(new).is_private)
    except ValueError:
        return False


def touch(agent, request, **fields):
    """Writes only these fields. The agent was loaded when the request began, so a
    full save would put back whatever a tech has changed since: an approval, a
    revocation, an uninstall."""
    agent.last_contact_at = timezone.now()
    new_ip = client_ip(request)
    if agent.kind == Agent.Kind.SPICEWORKS and _moved(agent.last_ip, new_ip):
        # Its reports carry no credential, so a forged one would come from somewhere else.
        log.warning("spiceworks agent %s (%s) now contacts from %s, was %s", agent.uid, agent.hostname, new_ip,
                    agent.last_ip)
        fields = {**fields, "address_changed_at": timezone.now(), "previous_ip": agent.last_ip}
    agent.last_ip = new_ip
    for name, value in fields.items():
        setattr(agent, name, value)
    agent.save(update_fields=["last_contact_at", "last_ip", *fields])


def match_device(agent):
    """The device this agent most likely is: same SMBIOS UUID, then same
    serial, then same hostname. Retired devices are ignored."""
    devices = Device.objects.filter(retired=False)
    if agent.smbios_uuid:
        hit = devices.filter(smbios_uuid__iexact=agent.smbios_uuid).order_by("-last_seen_at").first()
        if hit:
            return hit
    serial = agent.serial_number or (agent.uid if agent.kind == Agent.Kind.SPICEWORKS else "")
    if serial and serial.lower() not in ("none", "to be filled by o.e.m.", "system serial number", "0"):
        hit = devices.filter(serial_number__iexact=serial).order_by("-last_seen_at").first()
        if hit:
            return hit
    if agent.hostname:
        return devices.filter(hostname__iexact=agent.hostname).order_by("-last_seen_at").first()
    return None


def can_auto_approve(agent, device):
    """A known serial approves itself unless that device already has an
    approved agent of the same kind (then it is a re-enrollment, and a tech
    decides whether the old one is dead) or a revoked one. A revoked agent drops
    its token on the 401 and enrolls again by itself, so approving that by serial
    would undo the revocation; an admin approves it, or deletes the revoked row to
    let the PC back in on its own. Our agent must also match the SMBIOS
    UUID when the device has one: a serial is printed on the outside of the PC,
    and the enrollment key reaches every domain computer through the GPO."""
    if not (conf.AGENT_AUTO_APPROVE_KNOWN_SERIAL and device):
        return False
    serial = agent.serial_number or (agent.uid if agent.kind == Agent.Kind.SPICEWORKS else "")
    if not serial or serial.lower() != (device.serial_number or "").lower():
        return False
    known_uuid = (device.smbios_uuid or "").strip().lower()
    if agent.kind == Agent.Kind.NATIVE and known_uuid and known_uuid != (agent.smbios_uuid or "").strip().lower():
        return False
    if agent.kind == Agent.Kind.SPICEWORKS:
        # An old Spiceworks agent proves nothing but the serial it sends, with a key every
        # old PC has, so it must also bring the asset's name. (Where our own agent reports,
        # its data is only held for review anyway: legacy.loaddata.)
        if (agent.hostname or "").strip().lower() != (device.hostname or "").strip().lower():
            return False
    return not device.agents.filter(
        kind=agent.kind, status__in=(Agent.Status.APPROVED, Agent.Status.REVOKED)).exclude(pk=agent.pk).exists()


def new_device(agent):
    return Device.objects.create(
        hostname=agent.hostname or agent.uid,
        manufacturer=agent.manufacturer,
        model=agent.model,
        serial_number=agent.serial_number or (agent.uid if agent.kind == Agent.Kind.SPICEWORKS else ""),
        smbios_uuid=agent.smbios_uuid,
    )


@transaction.atomic
def approve(agent, user=None, device=None):
    # Locked, and the held report re-read, so one that arrived while the tech looked
    # at the approval screen is applied rather than overwritten (see receive_snapshot).
    agent.pending_snapshot = Agent.objects.select_for_update().values_list(
        "pending_snapshot", flat=True).get(pk=agent.pk)
    if device is None:
        device = agent.device or match_device(agent)
    if device is None:
        device = new_device(agent)
    if agent.kind == Agent.Kind.NATIVE:
        # One live credential per PC: approving a re-enrollment kills the old token.
        device.agents.filter(kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED).exclude(pk=agent.pk).update(
            status=Agent.Status.REVOKED, token_hash="",
        )
        # Other enrollments still waiting under this PC's UUID are now dead ends.
        Agent.objects.filter(kind=Agent.Kind.NATIVE, uid=agent.uid, status=Agent.Status.PENDING).exclude(
            pk=agent.pk).update(status=Agent.Status.REJECTED, token_hash="", pending_snapshot=None)
    agent.device = device
    agent.status = Agent.Status.APPROVED
    agent.approved_at = timezone.now()
    agent.approved_by = user
    if agent.pending_snapshot and not superseded(agent):
        apply_snapshot(device, protect_identity(agent, agent.pending_snapshot, device), seen_at=agent.last_report_at)
        agent.pending_snapshot = None
    agent.save()
    return device


def superseded(agent):
    """A Spiceworks agent on a PC that also has an approved native agent: the
    native one owns the device, so the old agent's reports are only parked
    (in pending_snapshot, for comparison) instead of fighting it."""
    return agent.kind == Agent.Kind.SPICEWORKS and agent.device_id is not None and agent.device.agents.filter(
        kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED).exists()


def protect_identity(agent, snapshot, device):
    """Spiceworks reports carry no credential, only a serial, so one can be forged by
    anyone who can reach /dataloader/. It may fill in a device's name, serial or UUID but
    never change them, or a forged report could rename a PC or set the UUID that
    can_auto_approve checks."""
    computer = snapshot.get("computer")
    if agent.kind != Agent.Kind.SPICEWORKS or device is None or not computer:
        return snapshot
    locked = [name for name in ("hostname", "serial_number", "smbios_uuid") if getattr(device, name)]
    return {**snapshot, "computer": {k: v for k, v in computer.items() if k not in locked}}


class ReportTooLarge(Exception):
    """A held report would grow the agent's pending snapshot past AGENT_MAX_PENDING_REPORT."""


def receive_snapshot(agent, snapshot):
    """Apply a report, or hold it if the agent is not approved yet (or superseded).
    Like touch(), writes only the fields it changes.

    Held reports merge into what is already held, so the size cap is checked on the
    result: many small reports with different keys can't add up past it. The row is
    locked while that happens, so two reports at once (or a report and an approval)
    can't both read the old snapshot and then overwrite each other. Raises
    ReportTooLarge with nothing saved."""
    raw = shape(strip_nul(snapshot))
    with transaction.atomic():
        current = Agent.objects.select_for_update().values("status", "device_id", "pending_snapshot").get(pk=agent.pk)
        agent.status, agent.device_id = current["status"], current["device_id"]
        # After the reload: an approval that just landed gives it a device to protect.
        snapshot = protect_identity(agent, raw, agent.device)
        held = None
        if not (agent.status == Agent.Status.APPROVED and agent.device_id and not superseded(agent)):
            held = merge_snapshot(current["pending_snapshot"], snapshot)
            if len(json.dumps(held)) > conf.AGENT_MAX_PENDING_REPORT:
                raise ReportTooLarge
        agent.last_report_at = timezone.now()
        agent.scan_requested = False
        changed = ["last_report_at", "scan_requested"]
        if held is None:
            apply_snapshot(agent.device, snapshot, seen_at=agent.last_report_at)
        else:
            agent.pending_snapshot = held
            changed.append("pending_snapshot")
        computer = snapshot.get("computer") or {}
        # The agent row keeps the name the PC reports even when the device's is locked, so
        # the Agents page shows "reports as ..." and a tech can apply a real rename.
        computer = {**computer, "hostname": (raw.get("computer") or {}).get("hostname")}
        for name in ("hostname", "manufacturer", "model", "serial_number", "smbios_uuid"):
            value = computer.get(name)
            if value and isinstance(value, str):
                setattr(agent, name, value.strip()[: Agent._meta.get_field(name).max_length])
                changed.append(name)
        agent.save(update_fields=changed)


def block(agent, user=None):
    """Revoke or reject this agent (whichever applies) and refuse its PC's enrollments from
    now on. Anything that PC already has waiting in the queue is rejected too."""
    uid = agent.uid.strip().upper()
    with transaction.atomic():
        BlockedAgent.objects.get_or_create(uid=uid, defaults={
            "hostname": agent.hostname, "serial_number": agent.serial_number, "blocked_by": user})
        if agent.status == Agent.Status.APPROVED:
            agent.status = Agent.Status.REVOKED
        elif agent.status == Agent.Status.PENDING:
            agent.status = Agent.Status.REJECTED
            agent.pending_snapshot = None
        agent.token_hash = ""
        agent.save(update_fields=["status", "token_hash", "pending_snapshot"])
        Agent.objects.filter(kind=Agent.Kind.NATIVE, uid__iexact=uid, status=Agent.Status.PENDING).update(
            status=Agent.Status.REJECTED, token_hash="", pending_snapshot=None)


def blocked(uid, request):
    """True, and the attempt counted, if this PC is blocked."""
    hit = BlockedAgent.objects.filter(uid=uid.strip().upper()).first()
    if hit is None:
        return False
    BlockedAgent.objects.filter(pk=hit.pk).update(
        attempts=models.F("attempts") + 1, last_attempt_at=timezone.now(), last_ip=client_ip(request))
    return True


def pending_count():
    return Agent.objects.filter(status=Agent.Status.PENDING).count()
