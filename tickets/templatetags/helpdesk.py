import re
import zlib

from django import template
from django.utils import timezone
from django.utils.html import conditional_escape, format_html, linebreaks, urlize
from django.utils.safestring import mark_safe

register = template.Library()

# Where an email reply's quoted history starts: Outlook headers, "On ... wrote:",
# "-----Original Message-----", or a long underscore rule.
QUOTE_START = re.compile(
    r"^[ \t]*(?:From:[ \t].+\n[ \t]*(?:Sent|Date):|-{2,}\s*Original Message|On .{5,200} wrote:\s*$|_{10,}\s*$)",
    re.MULTILINE | re.IGNORECASE,
)


TICKET_REF = re.compile(r"(?<![\w&#])#([1-9][0-9]{0,8})(?![0-9])", re.ASCII)


@register.filter
def ticket_links(text):
    """App-written event lines ("Added sub-ticket #5365: ..."): each #number links to that ticket."""
    from django.urls import reverse
    return mark_safe(TICKET_REF.sub(
        lambda m: format_html('<a class="link" href="{}">#{}</a>', reverse("ticket", args=[m.group(1)]), m.group(1)),
        str(conditional_escape(text or "")),
    ))


@register.filter
def initials(user):
    if not user:
        return "?"
    name = str(user).replace("@", " ").replace(".", " ").split()
    return "".join(part[0] for part in name[:2]).upper() or "?"


@register.filter
def hue(user):
    """Stable per-person colour so avatars are recognisable at a glance."""
    if not user:
        return 220
    return zlib.crc32(str(user.pk).encode()) % 360


def _render(text):
    return linebreaks(urlize(conditional_escape(text), nofollow=True, autoescape=False), autoescape=False)


# Outlook's plain-text conversion leaves these behind: image placeholders, and every
# link written twice as "text<url>".
# These run on sender-controlled text every time a ticket page loads, so none may rescan
# the same run of characters from each position: a long body would hang the page.
CID = re.compile(r"\[cid:[^\[\]\n]*\][ \t]*\n?", re.IGNORECASE)
DOUBLED_LINK = re.compile(r"(?<![^\s<>])(?P<text>[^\s<>]+)<(?P<url>(?:https?|mailto|file):[^<>\s]*)>", re.IGNORECASE)
DISCLAIMER = re.compile(
    r"^[ \t]*(?:Notice of Confidentiality|Confidentiality Notice|CONFIDENTIAL(?:ITY)?:|"
    r"This (?:e-?mail|message|communication)\b.{0,120}\b(?:confidential|privileged|intended (?:only|solely)))",
    re.MULTILINE | re.IGNORECASE,
)
SIG_DASHES = re.compile(r"^-- ?$", re.MULTILINE)


def _bare(value):
    return re.sub(r"^(?:https?://|mailto:|file:/*)(?:www\.)?|^\\\\|^www\.", "", value.lower()).rstrip("/")


def _undouble(match):
    text, url = match.group("text"), match.group("url")
    return text if _bare(text) and _bare(text) in _bare(url) else f"{text} ({url})"


def tidy_email(text):
    text = CID.sub("", text)
    return DOUBLED_LINK.sub(_undouble, text)


def signature_start(text, author=None):
    """Where the sender's signature or legal footer begins, or None. Looks for a
    "-- " line, a confidentiality notice, or a line that is just the sender's name
    (Outlook signatures start with it). Never the first line."""
    starts = [m.start() for m in (SIG_DASHES.search(text), DISCLAIMER.search(text)) if m]
    names = {str(author).strip().lower()} if author else set()
    if author and getattr(author, "first_name", ""):
        names.add(author.first_name.strip().lower())
    names.discard("")
    offset = 0
    for line in text.splitlines(keepends=True):
        if offset and line.strip().lower() in names:
            starts.append(offset)
            break
        offset += len(line)
    starts = [s for s in starts if s > 0]
    return min(starts) if starts else None


@register.filter
def message_body(text, author=None):
    """Escaped, linkified body with Outlook leftovers cleaned up and the signature
    and quoted reply chain folded away. The stored text is never changed."""
    text = tidy_email((text or "").strip())
    quoted = ""
    match = QUOTE_START.search(text)
    if match and match.start() >= 1:
        text, quoted = text[: match.start()].rstrip(), text[match.start():]
    signature = ""
    cut = signature_start(text, author)
    if cut:
        text, signature = text[:cut].rstrip(), text[cut:].strip()
    html = _render(text)
    if signature:
        html += '<details class="quoted signature"><summary>Signature</summary>' + _render(signature) + "</details>"
    if quoted:
        html += '<details class="quoted"><summary>Show quoted text</summary>' + _render(quoted) + "</details>"
    return mark_safe(html)


@register.filter
def ago(value):
    """Compact age for dense lists: 12m, 5h, 3d, Oct 28, Oct 28 2024."""
    if not value:
        return ""
    now = timezone.now()
    secs = (now - value).total_seconds()
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{int(secs // 60)}m"
    if secs < 86400:
        return f"{int(secs // 3600)}h"
    if secs < 7 * 86400:
        return f"{int(secs // 86400)}d"
    local = timezone.localtime(value)
    return f"{local:%b} {local.day}" if local.year == timezone.localtime(now).year else f"{local:%b} {local.day} {local.year}"


@register.filter
def duration(seconds):
    if not seconds:
        return "0m"
    hours, rem = divmod(int(seconds), 3600)
    minutes = rem // 60
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


@register.filter
def pct_used(disk):
    if not disk.size_bytes or disk.free_bytes is None:
        return None
    return round(100 * (disk.size_bytes - disk.free_bytes) / disk.size_bytes)


@register.simple_tag(takes_context=True)
def query(context, **kwargs):
    """Rebuild the current querystring with some params replaced."""
    params = context["request"].GET.copy()
    for key, value in kwargs.items():
        if value in (None, ""):
            params.pop(key, None)
        else:
            params[key] = value
    return "?" + params.urlencode() if params else "?"


@register.simple_tag(takes_context=True)
def sort_link(context, label, key, target, first="asc"):
    """
    A column header that sorts the paged list by `key` (see config.sorting). The first click
    sorts `first` ("desc" for dates and numbers people want newest/biggest first); the next
    click reverses it. Stays on htmx like the pager, and back to page 1.
    """
    current = context.get("sort") or ""
    on = current.lstrip("-") == key
    if on:
        nxt = key if current.startswith("-") else "-" + key
    else:
        nxt = "-" + key if first == "desc" else key
    url = query(context, sort=nxt, page=None)
    state = (" sorted desc" if current.startswith("-") else " sorted asc") if on else ""
    aria = ("descending" if current.startswith("-") else "ascending") if on else "none"
    return format_html(
        '<a class="sorter{}" href="{}" hx-get="{}" hx-target="#{}" hx-push-url="true" aria-sort="{}">{}</a>',
        state, url, url, target, aria, label,
    )


@register.filter
def note_deletable(note, user):
    return note.can_delete(user)


@register.filter
def devicon(device):
    if device.is_virtual and (not device.asset_type_id or device.asset_type.category == "computer"):
        return "server"
    if device.asset_type_id:
        return device.asset_type.icon
    return "monitor" if device.is_computer else "box"


@register.filter
def preview_kind(attachment):
    """"image", "pdf" or "": what the in-page viewer can show for this attachment."""
    from tickets.views import preview_kind as kind
    return kind(getattr(attachment, "content_type", ""))


@register.filter
def login_name(text):
    """A signed-in account without its domain: CORP\\pat or pat@example.com -> pat."""
    text = (text or "").rsplit("\\", 1)[-1]
    return text.split("@", 1)[0] if "@" in text else text


@register.filter
def is_stale(when):
    """Not seen for over a year: an asset nothing reports any more."""
    from datetime import timedelta

    from django.utils import timezone
    return bool(when) and when < timezone.now() - timedelta(days=365)
