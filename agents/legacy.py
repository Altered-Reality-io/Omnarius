"""
Spiceworks agent compatibility: the /dataloader/* endpoints the Spiceworks
TLS Agent 10.0.6 talks to, so the ~60 PCs that run it keep reporting after
the old server is gone. Pointing the old Spiceworks hostname (port 62443) at this app
is the whole cutover; the agent accepts any TLS certificate.

Protocol notes (from the decompiled agent and Spiceworks' own controller):
  * Every POST is form-encoded and carries uuid (= the PC's serial number),
    name, version and agent=true. After registration that uuid is the only
    identity, so data from an agent we have not approved is held, not applied.
  * Registration proves knowledge of Spiceworks' remote_agent_key: letter_code
    is the key encrypted with the agent's *private* RSA key, and we decrypt
    it with the public key sent alongside.
  * The register reply carries a version. Anything newer than 10.0.6 makes
    the agent download /agent/Spiceworks TLS Agent.msi and install it as
    SYSTEM without checking a signature, so we always answer 10.0.6 and never
    serve /agent/. We also never send "Auth=", which would rewrite the key
    stored on every PC.
"""

import base64
import hmac
import ipaddress
import logging
from functools import wraps
from urllib.parse import parse_qs

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from siteconfig import conf

from . import services
from .ingest import blank, strip_nul
from .models import Agent

log = logging.getLogger(__name__)

# Never higher than what is installed; see the module docstring.
REPORTED_VERSION = "10.0.6"
MAX_BODY = 32 * 1024 * 1024

# Sent as :public_key in the settings reply. The agent only parses it; any
# valid RSA public key will do and nothing is ever encrypted to it.
SETTINGS_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAlRiSLP7ssj4eJvhK5lf9
/MBv47p0G7GK9SgEwKUBPfwGgUqrMPHybsHPNhureGr/fvzrAdWBx3gM4eEALBSe
Dv6YkJ2UQ4HuTs38g6IyT5MGNmd0chXfP5+GcY5PXWh+XNYjC1jx7O0+awZWoo6H
+WJa2HNsfhJlEJfMugBwMJNG3h2vKl/0uZIExMD6lIObA5b9WQ69fmLMAqMzC2W9
nXbkW7eNvKy8FCP44hi4UElh811+E1gaRCLMU/JJrzi+mt4WvmtLW5r2qc1HPmIA
dDjcPJthBZi1z+CwzkefERtP4944YBMbP5rs6PPl7QwriKMi5qlu9dTbKuXwoQDj
4wIDAQAB
-----END PUBLIC KEY-----
"""


def text(body, status=200):
    return HttpResponse(body, status=status, content_type="text/plain")


def go():
    return text(f"Go!{settings.LEGACY_AGENT_PORT}")


EXCEPTION_MAX_BODY = 64 * 1024  # an error report; it's only logged, and nothing checks who sent it


def read_form(request, limit=MAX_BODY):
    """Parse the form body ourselves: a full scan is often bigger than
    Django's 2.5 MB DATA_UPLOAD_MAX_MEMORY_SIZE."""
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return None
    if length > limit:
        return None
    raw = request.read(limit + 1)
    if len(raw) > limit:
        return None
    return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True).items()}


class _YamlLoader(yaml.BaseLoader):
    """Everything as plain strings/lists/dicts, and tolerate the .NET
    serializer's type tags. Aliases are refused: a few hundred bytes of nested
    ones expand exponentially once anything walks the result."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not accepted")
        return super().compose_node(parent, index)


def _any_tag(loader, suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_YamlLoader.add_multi_constructor("", _any_tag)


def load_rows(blob):
    """A DA_<Type> value: a single hash, or a table flattened as
    [[keys...], [values...], ...]. Returns a list of dicts, or None if there is
    nothing usable. A section replaces what the device has, so "could not read it"
    must never look like "the PC has none"."""
    if not blob or not blob.strip():
        return None
    try:
        # NULs out first, so the checks below see what will actually be stored.
        data = strip_nul(yaml.load(blob, Loader=_YamlLoader))
    except (yaml.YAMLError, RecursionError) as exc:
        log.warning("unparseable agent YAML: %s", exc)
        return None
    if isinstance(data, dict):
        return [data]
    if not isinstance(data, list):
        log.warning("agent YAML is not a table: %s", type(data).__name__)
        return None
    if not data:
        return []
    keys = data[0]
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        log.warning("agent YAML table has no usable header")
        return None
    return [dict(zip(keys, row)) for row in data[1:] if isinstance(row, list)]


def letter_code_ok(letter_code, public_key_pem, expected):
    """Spiceworks' RemoteAgent.verify_agent_keycode: PKCS#1 v1.5 'public
    decrypt' of the letter code must equal the shared key."""
    if not (letter_code and public_key_pem and expected):
        return False
    try:
        key = serialization.load_pem_public_key(public_key_pem.encode())
        if not isinstance(key, rsa.RSAPublicKey):
            return False
        message = key.recover_data_from_signature(base64.b64decode(letter_code), padding.PKCS1v15(), None)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return hmac.compare_digest(message, expected.replace("\n", "").encode())


def find_agent(form):
    uid = (form.get("uuid") or "").strip()
    if not uid:
        return None
    return Agent.objects.filter(kind=Agent.Kind.SPICEWORKS, uid=uid).select_related("device").first()


# --- translation into the shared snapshot shape -----------------------------

def computer_snapshot(c):
    memory = as_int(c.get("memory"))
    return {
        "computer": {
            "hostname": c.get("name"),
            "manufacturer": c.get("manufacturer"),
            "model": c.get("model"),
            "serial_number": c.get("serial_number"),
            "smbios_uuid": c.get("uuid"),
            "os_name": c.get("operating_system"),
            "os_version": c.get("version"),
            "os_install_date": c.get("install_date"),
            "cpu": c.get("processor_type"),
            "cpu_count": c.get("number_of_processors"),
            "memory_mb": memory // (1024 * 1024) if memory else None,
            "bios_version": c.get("bios_version"),
            "bios_date": c.get("bios_date"),
            "domain": c.get("domain"),
            "ip_address": c.get("ip_address"),
            "mac_address": c.get("mac_address"),
            "current_user": c.get("current_user") or c.get("windows_user"),
            "last_boot_at": c.get("last_boot_up_time"),
        },
        "facts": {"windows_product_id": c.get("windows_product_id") or ""},
    }


def as_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def subset(rows, *names):
    return [{n: r.get(n) for n in names if r.get(n) not in (None, "", "~")} for r in rows]


def all_snapshot(form):
    rows = {key[3:]: load_rows(value) for key, value in form.items() if key.startswith("DA_")}
    rows = {name: table for name, table in rows.items() if table is not None}
    snap = {}
    # Disks, adapters and software replace what the device has, and no real PC has
    # none of them, so an empty result leaves the device alone.
    disks = [
        {"name": r.get("name"), "volume_name": r.get("description"), "file_system": r.get("file_system"),
         "size_bytes": r.get("size"), "free_bytes": r.get("free_space")}
        for r in rows.get("Disk", [])
        # Spiceworks reports network and optical drives too; keep real volumes.
        if not blank(r.get("size"))
    ]
    if disks:
        snap["disks"] = disks
    adapters = [
        {"name": r.get("description") or r.get("name"), "mac_address": r.get("mac_address"),
         "ip_addresses": r.get("ip_addresses") or r.get("ip_address"), "gateway": r.get("gateway"),
         "dns_servers": r.get("dns_servers"), "dhcp_enabled": r.get("dhcp_enabled")}
        for r in rows.get("NetworkAdapter", [])
        if not blank(r.get("description") or r.get("name"))
    ]
    if adapters:
        snap["adapters"] = adapters
    software = [
        {"name": r.get("name"), "vendor": r.get("vendor"), "version": r.get("version"),
         "install_date": r.get("install_date")}
        for r in rows.get("Software", [])
        if not blank(r.get("name"))
    ]
    if software:
        snap["software"] = software
    facts = {}
    if "AntiVirusProduct" in rows:
        facts["antivirus"] = subset(rows["AntiVirusProduct"], "name", "version", "up_to_date")
    if "Hotfix" in rows:
        facts["hotfixes"] = subset(rows["Hotfix"], "name", "installed_on")
    if "MemorySlot" in rows:
        facts["memory_slots"] = subset(rows["MemorySlot"], "name", "memory_type", "speed", "size")
    if "PhysicalDisk" in rows:
        facts["physical_disks"] = subset(
            rows["PhysicalDisk"], "name", "model", "size", "serial", "interface", "status", "failure_prediction",
        )
    if "DesktopMonitor" in rows:
        facts["monitors"] = [r for r in rows["DesktopMonitor"]]
    if "VideoController" in rows:
        facts["video"] = subset(rows["VideoController"], "name", "driver_version", "adapter_ram")
    if facts:
        facts["source"] = "spiceworks-agent"
        snap["facts"] = facts
    return snap


# --- endpoints ---------------------------------------------------------------

# The same ranges as Caddy's private_ranges, so the proxy and the app agree.
PRIVATE = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "fd00::/8", "::1/128")]


def allowed_networks():
    text = (settings.LEGACY_ALLOW or "").replace(",", " ").split()
    if not text:
        return PRIVATE
    if [t.lower() for t in text] == ["any"]:
        return None
    networks = []
    for item in text:
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.error("HELPDESK_LEGACY_ALLOW: %r isn't an address range; ignored", item)
    return networks


def allowed(request):
    networks = allowed_networks()
    if networks is None:
        return True
    try:
        address = ipaddress.ip_address(services.client_ip(request) or "")
    except ValueError:
        return False
    return any(address in n for n in networks)


def endpoint(view):
    """Old Spiceworks agents: POST only, no CSRF (they're not browsers), and only from the
    networks in HELPDESK_LEGACY_ALLOW (private addresses by default)."""
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not allowed(request):
            log.warning("spiceworks agent request from %s refused (HELPDESK_LEGACY_ALLOW)", services.client_ip(request))
            return text("Not available from this network", status=403)
        return view(request, *args, **kwargs)
    return csrf_exempt(require_POST(guarded))



@endpoint
def register(request):
    form = read_form(request) or {}
    uid = (form.get("uuid") or "").strip()
    if not conf.LEGACY_AGENT_KEY:
        return text("Fail: remote agents not configured on central server")
    if not uid or not letter_code_ok(form.get("letter_code"), form.get("public_key"), conf.LEGACY_AGENT_KEY):
        log.info("spiceworks agent %r failed registration from %s", uid, services.client_ip(request))
        return text("Fail: bad registration parameters")

    agent = find_agent(form)
    if agent is None:
        if services.blocked(uid, request):
            return text("Fail: remote agent is disabled by central server")
        agent = Agent(kind=Agent.Kind.SPICEWORKS, uid=uid[:128], hostname=(form.get("name") or "")[:255])
        device = services.match_device(agent)
        auto = services.can_auto_approve(agent, device)
        # The legacy key is on every old PC, so as with our own agents, a cap keeps
        # anyone holding it to a nuisance in the queue.
        if not auto and services.pending_count() >= conf.AGENT_MAX_PENDING:
            log.warning("spiceworks registration refused for %r from %s: %s agents already pending",
                        uid, services.client_ip(request), conf.AGENT_MAX_PENDING)
            return text("Fail: too many agents waiting for approval")
        agent.save()
        if auto:
            services.approve(agent, device=device)
    if agent.status in (Agent.Status.RETIRING, Agent.Status.RETIRED):
        # Repeated at every contact: a lost reply or a failed uninstall gets another go.
        # Still calling while "Uninstalled" means it didn't take, so show that again.
        services.touch(agent, request, status=Agent.Status.RETIRING,
                       uninstall_sent_at=agent.uninstall_sent_at or timezone.now())
        return text("uninstall!")
    if agent.status in (Agent.Status.REJECTED, Agent.Status.REVOKED):
        return text("Fail: remote agent is disabled by central server")

    services.touch(
        agent, request, public_key=form.get("public_key", ""), agent_version=(form.get("version") or "")[:32],
        hostname=(form.get("name") or agent.hostname)[:255],
    )
    return text(f"Go!{settings.LEGACY_AGENT_PORT};Version={REPORTED_VERSION}")


def settings_yaml():
    cfg = {
        ":public_key": base64.b64encode(SETTINGS_PUBLIC_KEY.encode()).decode(),
        ":remote_agent_scan_interval": conf.AGENT_REPORT_MINUTES,
        ":remote_agent_connectivity_interval": conf.AGENT_CHECKIN_SECONDS,
        # Off: browser-history "cloud service" detection.
        ":cloud_scan_toggle": False,
        # Event log collection was 2.4 GB of the old database. Filter every
        # event type so the agent sends none.
        ":event_collection": {
            ":max_events_per_log": 1,
            ":max_days_old": 1,
            ":max_records_per_log": 1,
            ":inclusion": [],
            ":exclusion": [],
            ":mask": ["Error", "Warning", "Information", "Failure Audit", "Success Audit"],
        },
    }
    return yaml.safe_dump(cfg, default_flow_style=False, sort_keys=False)


@endpoint
def central_settings(request):
    form = read_form(request) or {}
    agent = find_agent(form)
    if agent is None or not agent.is_active:
        return text("not authorized", status=401)
    services.touch(agent, request)
    return text("---\n" + settings_yaml())


@endpoint
def respond(request):
    form = read_form(request) or {}
    agent = find_agent(form)
    if agent is None:
        return go()
    services.touch(agent, request)
    if agent.status in (Agent.Status.RETIRING, Agent.Status.RETIRED):
        return text("handshake")  # re-register, which answers "uninstall!"
    if not agent.is_active:
        return text("disabled", status=500)
    if agent.scan_requested and agent.status == Agent.Status.APPROVED:
        return text("scan_queued")
    return go()


@endpoint
def loaddata(request):
    form = read_form(request)
    if form is None:
        return text("payload too large", status=413)
    agent = find_agent(form)
    if agent is None:
        # Makes the agent re-register, which is what creates the Agent row.
        return text(f"Computer uuid '{form.get('uuid', '')}' not found")
    if not agent.is_active:
        return text(f"Remote collector {agent.uid} not enabled. Rejecting data post.")

    data_type = form.get("dataType")
    if data_type == "Computer":
        rows = load_rows(form.get("data"))
        snapshot = computer_snapshot(rows[0]) if rows else {}
    elif data_type == "All":
        snapshot = all_snapshot(form)
    else:
        snapshot = {}
    if snapshot:
        try:
            services.receive_snapshot(agent, snapshot)
        except services.ReportTooLarge:
            return text("payload too large", status=413)
    services.touch(agent, request)
    return text("Thanks!")


@endpoint
def loaddata_diffs(request):
    # 10.0.6 never actually sends diffs (its last-acked cache is never
    # filled), so every scan arrives as a full "All" post.
    return text("Diff Thanks!")


@endpoint
def update_last_scan_time(request):
    return JsonResponse({"scan_time": timezone.now().strftime("%Y-%m-%d %H:%M:%S")})


@endpoint
def agent_stats(request):
    return text("Success")


@endpoint
def create_exception(request):
    form = read_form(request, limit=EXCEPTION_MAX_BODY) or {}
    log.info("spiceworks agent %s reported: %s", form.get("uuid"), (form.get("trace") or "")[:500])
    return text("Thanks!")


@endpoint
def validate_agent_auth(request):
    form = read_form(request) or {}
    # The tray app's "test settings" button sends the salted SHA1 of the typed
    # code, which is exactly what remote_agent_key holds.
    if letter_code_ok(form.get("letter_code"), form.get("public_key"), conf.LEGACY_AGENT_KEY):
        return text("Success")
    return text("Invalid authorization code", status=500)
