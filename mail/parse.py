"""Pure helpers for reading a Graph message: no database, no network."""

import re
from email.utils import getaddresses
from html.parser import HTMLParser

from siteconfig import conf

TICKET_TAG = re.compile(r"\[#(\d{1,9})\]")
PREFIXES = re.compile(r"^\s*((re|fw|fwd|aw)\s*:\s*)+", re.I)
REPORTER = re.compile(r"Reporter:(?P<name>[^<\r\n]{0,400})<(?P<email>[^<>\s@]{1,320}@[^<>\s@]{1,320})>", re.I)
DISPOSITION = re.compile(r"Disposition:\s*(?P<value>\w+)", re.I)
PHISH_PREFIX = re.compile(r"^\s*(\[Phish Alert\]|Phishing:)\s*", re.I)
AUTH_FAILED = re.compile(r"\b(?:dmarc|compauth)=fail\b", re.I)


def is_internal(address):
    """Is this exactly an address in our organization? With no domain configured
    nothing is, so everything goes to Triage and nothing can be sent."""
    domain = conf.MAIL_INTERNAL_DOMAIN
    local, at, host = (address or "").strip().lower().rpartition("@")
    return bool(domain and local and "@" not in local and host == domain)


def auth_failed(message):
    """Did the receiving mail system say this sender failed authentication? Looks at
    every header, since mail can carry one Authentication-Results line per hop. Only
    failures count: a sender can add a "pass" of their own but can't remove ours."""
    for header in message.get("internetMessageHeaders") or []:
        name, value = (header.get("name") or "").lower(), header.get("value") or ""
        if name == "authentication-results" and AUTH_FAILED.search(value):
            return True
        if name == "x-ms-exchange-organization-authas" and value.strip().lower() == "anonymous":
            return True
    return False


def auth_verified(message):
    """Positive proof the sender is one of ours, from the mail system that delivered it.
    Each kind of mailbox has its own: a header Exchange guarantees means nothing on an
    IMAP server, where anyone can add it."""
    from .backend import kind
    if kind() == "imap":
        return sent_after_login(message) or own_dmarc_pass(message)
    return exchange_internal(message)


# RFC 3848 protocol names. The A means the sender logged in to submit the mail. LMTPA is
# different: there the mail server logged in to its own delivery agent, so it says nothing
# about the sender and counts as delivery.
LOGIN_PROTOCOLS = {"ESMTPA", "ESMTPSA", "UTF8SMTPA", "UTF8SMTPSA"}
DELIVERY_PROTOCOLS = {"LMTP", "LMTPS", "LMTPA", "LMTPSA", "UTF8LMTP", "UTF8LMTPS", "UTF8LMTPA", "UTF8LMTPSA",
                      "LOCAL"}


def strip_comments(value):
    """A header value without its (comments) and "quoted strings", which senders and
    servers fill with free text."""
    value = re.sub(r'"(?:[^"\\]|\\.)*"', " ", value or "")
    for _ in range(5):
        stripped = re.sub(r"\([^()]*\)", " ", value)
        if stripped == value:
            break
        value = stripped
    return value


def received_protocol(value):
    match = re.search(r"\bwith\s+([A-Za-z0-9]+)", strip_comments(value))
    return match.group(1).upper() if match else ""


def sent_after_login(message):
    """Did our own mail server write that the sender logged in to send this? Each server
    adds its Received line on top, so after the final delivery into the mailbox (LMTP),
    the first line is the one our server wrote when the mail arrived. A sender can only
    add lines below it. Mail from the internet says ESMTP or ESMTPS there.

    This trusts the server to let a logged-in user send only as their own address
    (mailcow does by default; on plain Postfix that is smtpd_sender_login_maps plus a
    check on the From header). See deploy/env.example."""
    return arrival_protocol(message) in LOGIN_PROTOCOLS


def arrival_protocol(message):
    """The protocol on the Received line our server wrote when the mail arrived (the
    first one after delivery into the mailbox), or '' if there isn't one."""
    received = [h.get("value") or "" for h in message.get("internetMessageHeaders") or []
                if (h.get("name") or "").lower() == "received"]
    for value in received[:3]:
        protocol = received_protocol(value)
        if protocol in DELIVERY_PROTOCOLS:
            continue
        return protocol
    return ""


def own_dmarc_pass(message):
    """Off unless HELPDESK_MAIL_AUTH_SERV_ID names our receiving server: its own
    Authentication-Results (the topmost one) says DMARC passed for our domain. Only turn
    it on for a server that removes Authentication-Results claiming its name from ALL
    incoming mail (also mail its filter skipped), or a forger could add one."""
    server, domain = conf.MAIL_AUTH_SERV_ID.strip().lower(), conf.MAIL_INTERNAL_DOMAIN
    first = next((h.get("value") or "" for h in message.get("internetMessageHeaders") or []
                  if (h.get("name") or "").lower() == "authentication-results"), None)
    if not (server and domain and first):
        return False
    authserv, _, results = strip_comments(first).partition(";")
    if (authserv.split() or [""])[0].lower() != server:
        return False
    for result in results.split(";"):
        tokens = result.split()
        if tokens and tokens[0].lower() == "dmarc=pass" and f"header.from={domain}" in (t.lower() for t in tokens[1:]):
            return True
    return False


def one_sender(message):
    """Exactly one From header with exactly one address. Mail with more is ambiguous
    (systems disagree on which one counts), so it never counts as staff."""
    values = [h.get("value") or "" for h in message.get("internetMessageHeaders") or []
              if (h.get("name") or "").lower() == "from"]
    if not values:
        return True  # nothing to compare (Graph may leave headers out); sender() decides
    return len(values) == 1 and len([a for _, a in getaddresses(values) if a]) == 1


def exchange_internal(message):
    """Did Exchange itself say this came from inside the organization? It strips its own
    X-MS-Exchange-Organization-* headers from mail arriving from outside, so a sender can't
    add this one. Every copy of it must say Internal."""
    values = [(h.get("value") or "").strip().lower() for h in message.get("internetMessageHeaders") or []
              if (h.get("name") or "").lower() == "x-ms-exchange-organization-authas"]
    return bool(values) and all(v == "internal" for v in values)


def sender_trusted(message):
    """No failure recorded, and with HELPDESK_MAIL_STAFF_AUTH=strict, positive proof too."""
    if auth_failed(message):
        return False
    return auth_verified(message) if conf.MAIL_STAFF_AUTH == "strict" else True


def from_staff(message):
    return is_internal(sender(message)[0]) and one_sender(message) and sender_trusted(message)


def headers(message):
    return {h["name"].lower(): h["value"] for h in message.get("internetMessageHeaders") or []}


def is_auto_submitted(message):
    """Out-of-office, bounces and robots. These never become comments on a ticket.
    X-Auto-Response-Suppress is only a request not to auto-reply, so it doesn't count."""
    h = headers(message)
    if h.get("auto-submitted", "no").lower() != "no":
        return True
    if "x-autoreply" in h or "x-autorespond" in h:
        return True
    return h.get("precedence", "").lower() == "auto_reply"


def sender(message):
    address = ((message.get("from") or {}).get("emailAddress") or {})
    return (address.get("address") or "").strip().lower(), (address.get("name") or "").strip()


def ticket_number(subject):
    match = TICKET_TAG.search(subject or "")
    return int(match.group(1)) if match else None


def clean_subject(subject):
    s = TICKET_TAG.sub("", subject or "")
    return PREFIXES.sub("", s).strip() or "(no subject)"


def body_text(message, key="body"):
    """The poller asks Graph for text bodies; fall back to stripping tags if a
    message still comes back as HTML."""
    body = message.get(key) or {}
    content = body.get("content") or ""
    if body.get("contentType", "text").lower() == "html":
        content = html_to_text(content)
    content = content.replace("\r\n", "\n")
    return re.sub(r"\n{3,}", "\n\n", content).strip()


MAX_ATTACHMENTS = 50  # per message; the rest are listed as skipped
MAX_ATTACHMENTS_TOTAL = 100 * 1024 * 1024  # bytes kept per message


class AttachmentBudget:
    """How many attachments, and how many bytes in all, one message may bring in."""

    def __init__(self):
        self.count = self.total = 0

    def take(self, size):
        """None if it fits (and is counted), else why it's skipped."""
        if self.count >= MAX_ATTACHMENTS:
            return "too many attachments"
        if self.total + size > MAX_ATTACHMENTS_TOTAL:
            return "attachments too big in all"
        self.count += 1
        self.total += size
        return None


HTML_MAX = 2 * 1024 * 1024  # characters of HTML read for the text; the rest is dropped
_BREAKS = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}
_SKIPPED = {"script", "style", "head"}


class _Text(HTMLParser):
    """One pass over the HTML (linear time, whatever the input: the old regexes could be
    made to backtrack for minutes by a crafted message)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skipping = [], None

    def handle_starttag(self, tag, attrs):
        if self.skipping == "head" and tag == "body":
            self.skipping = None  # a <head> that never closed
        elif self.skipping is None and tag in _SKIPPED:
            self.skipping = tag
        elif tag == "br" and self.skipping is None:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and self.skipping is None:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.skipping:
            self.skipping = None
        elif self.skipping is None and tag in _BREAKS and tag != "br":
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skipping is None:
            self.parts.append(data)


def html_to_text(content):
    parser = _Text()
    parser.feed((content or "")[:HTML_MAX])
    parser.close()
    lines = "".join(parser.parts).replace("\xa0", " ").split("\n")
    # Trailing spaces off each line but the last (a regex here was quadratic on long runs of spaces).
    return "\n".join([line.rstrip(" \t") for line in lines[:-1]] + lines[-1:])


# Where the quoted history starts in a reply, for mail servers that (unlike Graph's
# uniqueBody) don't separate the new text from what it quotes.
QUOTE_START = re.compile(
    r"^(?:On\b[^\n]{0,300}(?:\n[^\n]{0,100})?\bwrote:[ \t]*$"  # Gmail, Apple Mail, Thunderbird
    r"|-{2,}\s*Original Message\s*-{2,}"                      # Outlook (plain), many others
    r"|_{10,}[ \t]*$"                                         # Outlook's rule above From:
    r"|From:[ \t].*\n(?:.*\n){0,3}?(?:Sent|Date):[ \t])",     # Outlook header block
    re.I | re.M,
)


def unique_text(text):
    """The new part of a reply: everything before the quoted history and any
    trailing "> " lines. The whole text if that would leave nothing."""
    match = QUOTE_START.search(text or "")
    new = text[:match.start()] if match else (text or "")
    lines = new.rstrip().split("\n")
    while lines and lines[-1].lstrip().startswith(">"):
        lines.pop()
    return "\n".join(lines).strip() or (text or "").strip()


def phish_report(message):
    """(reporter email, reporter name, disposition, original subject) from a
    Phish Alert button report, or None if the body doesn't look like one."""
    text = body_text(message)
    match = REPORTER.search(text)
    if not match:
        return None
    disposition = DISPOSITION.search(text)
    original = PHISH_PREFIX.sub("", message.get("subject") or "").strip()
    return (match.group("email").lower(), match.group("name").strip(),
            disposition.group("value") if disposition else "", original)


# File signatures for attachments a mail client sent untyped (no extension, so it said
# application/octet-stream). Only formats the attachment view may show in the browser.
SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"GIF87a", "image/gif", ".gif"),
    (b"GIF89a", "image/gif", ".gif"),
    # A PDF gets its extension only: the attachment view opens PDFs without a sandbox,
    # so one the sender didn't label as a PDF stays a download.
    (b"%PDF-", "application/octet-stream", ".pdf"),
)


def guess_untyped(name, content_type, data):
    """(name, content type) with the real type filled in when the sender's mail client
    didn't know it, and an extension added if the name has none."""
    if (content_type or "").split(";")[0].strip().lower() not in ("", "application/octet-stream"):
        return name, content_type
    for magic, real_type, extension in SIGNATURES:
        if data.startswith(magic):
            stem, dot, ext = name.rpartition(".")
            has_extension = bool(dot and stem and ext and len(ext) <= 5 and " " not in ext)
            return (name if has_extension else name + extension), real_type
    return name, content_type


def matches(pattern, value):
    """Rule pattern: plain text = case-insensitive contains; re:<regex> = search."""
    if not pattern:
        return True
    if pattern.startswith("re:"):
        try:
            return re.search(pattern[3:], value or "", re.I) is not None
        except re.error:
            return False
    return pattern.lower() in (value or "").lower()


def first_match(rules, address, subject, body):
    body = re.sub(r"\s+", " ", body or "")  # so a phrase still matches across line breaks
    for rule in rules:
        if rule.enabled and matches(rule.sender, address) and matches(rule.subject, subject) \
                and matches(rule.body, body):
            return rule
    return None
