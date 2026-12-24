"""
API for our own agent (agent/ in the repo). JSON over HTTPS.

  POST /api/agent/v1/enroll   {enrollment_key, smbios_uuid, serial_number, hostname,
                               manufacturer, model, agent_version}
       -> {token, status, report_minutes, checkin_seconds, vault}
  POST /api/agent/v1/checkin  Authorization: Bearer <token>   {agent_version}
       -> {status, report_now, report_minutes, checkin_seconds, vault}
          vault = {key_id, n, e}: RSA public key the agent encrypts BitLocker
          recovery passwords with, or null before the techs have set one up
  POST /api/agent/v1/report   Authorization: Bearer <token>   <snapshot, see ingest.py>
       -> {status}

The token is issued once at enrollment. 401 means "this token is no good,
enroll again"; the agent backs off so a rejected PC does not hammer us.
"""

import hmac
import json
import logging
import zlib

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from inventory import vault
from siteconfig import conf

from . import services
from .ingest import strip_nul
from .models import Agent

log = logging.getLogger(__name__)

MAX_BODY = 16 * 1024 * 1024


def gunzip(raw):
    """Decompress, stopping just past the limit. This runs before any key or token
    is checked, and a small gzip body can expand a thousandfold."""
    stream = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)
    try:
        output = stream.decompress(raw, MAX_BODY + 1)
    except zlib.error:
        return None
    # Too big, truncated, or more than the single gzip member our agent sends.
    if len(output) > MAX_BODY or not stream.eof or stream.unused_data:
        return None
    return output


def read_json(request):
    length = int(request.META.get("CONTENT_LENGTH") or 0)
    if length > MAX_BODY:
        return None
    raw = request.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        return None
    if request.headers.get("Content-Encoding") == "gzip":
        raw = gunzip(raw)
        if raw is None:
            return None
    try:
        data = json.loads(raw or b"{}")
        return strip_nul(data) if isinstance(data, dict) else None
    except (ValueError, RecursionError):
        return None


def schedule(agent):
    return {
        "status": agent.status,
        "report_minutes": conf.AGENT_REPORT_MINUTES,
        "checkin_seconds": conf.AGENT_CHECKIN_SECONDS,
        # Public key for BitLocker recovery passwords; absent until a vault exists.
        "vault": vault.agent_key(),
    }


def authenticated(view):
    @csrf_exempt
    @require_POST
    def wrapper(request):
        header = request.headers.get("Authorization", "")
        agent = services.agent_for_token(header.removeprefix("Bearer ").strip())
        if agent is None or agent.status in (Agent.Status.REVOKED, Agent.Status.REJECTED):
            return JsonResponse({"error": "invalid token"}, status=401)
        return view(request, agent)

    return wrapper


@csrf_exempt
@require_POST
def enroll(request):
    data = read_json(request)
    if data is None:
        return JsonResponse({"error": "bad request"}, status=400)
    key = conf.AGENT_ENROLLMENT_KEY
    if not key or not hmac.compare_digest(str(data.get("enrollment_key", "")).encode(), key.encode()):
        log.info("enrollment with a bad key from %s", services.client_ip(request))
        return JsonResponse({"error": "bad enrollment key"}, status=403)
    uuid = str(data.get("smbios_uuid") or "").strip().upper()
    if not uuid:
        return JsonResponse({"error": "smbios_uuid required"}, status=400)
    if services.blocked(uuid, request):
        # The agent treats any refusal as "try later" and backs off to every 6 hours.
        log.info("enrollment refused for blocked PC %s from %s", uuid, services.client_ip(request))
        return JsonResponse({"error": "this PC is blocked"}, status=403)

    def field(name, length=255):
        return str(data.get(name) or "").strip()[:length]

    # Always a new row. The enrollment key is shared, so it proves nothing about
    # which PC is asking: reusing a waiting row would let any holder of the key
    # replace that PC's token and inherit its approval. Approving one row clears
    # the others for the same PC (services.approve).
    agent = Agent(
        kind=Agent.Kind.NATIVE, uid=uuid, smbios_uuid=uuid[:64], serial_number=field("serial_number"),
        hostname=field("hostname"), manufacturer=field("manufacturer"), model=field("model"),
        agent_version=field("agent_version", 32),
    )
    device = services.match_device(agent)
    auto = services.can_auto_approve(agent, device)
    # Anyone with the shared key can add to the queue; a cap keeps that a nuisance at worst.
    # A PC that approves itself by serial never waits there, so it is never refused.
    if not auto and services.pending_count() >= conf.AGENT_MAX_PENDING:
        log.warning("enrollment refused for %s from %s: %s agents already pending",
                    agent.hostname, services.client_ip(request), conf.AGENT_MAX_PENDING)
        return JsonResponse({"error": "too many pending enrollments"}, status=429)
    agent.save()
    token = services.issue_token(agent)  # "<row id>.<secret>", so after the first save
    agent.save(update_fields=["token_hash"])
    services.touch(agent, request)

    if auto:
        services.approve(agent, device=device)
    log.info("agent %s enrolled for %s (%s)", agent.pk, agent.hostname, agent.status)
    return JsonResponse({"token": token, **schedule(agent)})


@authenticated
def checkin(request, agent):
    data = read_json(request) or {}
    version = str(data.get("agent_version") or agent.agent_version)[:32]
    report_now = agent.scan_requested or (agent.status == Agent.Status.APPROVED and agent.last_report_at is None)
    services.touch(agent, request, agent_version=version)
    return JsonResponse({**schedule(agent), "report_now": report_now})


@authenticated
def report(request, agent):
    data = read_json(request)
    if data is None:
        return JsonResponse({"error": "bad request"}, status=400)
    snapshot = {k: data[k] for k in ("computer", "facts") if isinstance(data.get(k), dict)}
    for k in ("disks", "adapters", "software", "bitlocker_keys"):
        if isinstance(data.get(k), list):
            snapshot[k] = [row for row in data[k] if isinstance(row, dict)]
    if agent.status != Agent.Status.APPROVED and len(json.dumps(snapshot)) > conf.AGENT_MAX_PENDING_REPORT:
        # Held reports are only kept for the approval screen; a real PC's is well under this.
        return JsonResponse({"error": "report too large for a pending agent"}, status=413)
    try:
        services.receive_snapshot(agent, snapshot)
    except services.ReportTooLarge:
        log.warning("held report for pending agent %s refused: over %s bytes in all",
                    agent.pk, conf.AGENT_MAX_PENDING_REPORT)
        return JsonResponse({"error": "report too large for a pending agent"}, status=413)
    services.touch(agent, request)
    return JsonResponse({"status": agent.status})
