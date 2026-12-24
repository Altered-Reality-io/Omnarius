"""The support mailbox over IMAP (reading, filing) and SMTP (sending), with Python's
standard library only.

Messages come back shaped like Graph's (see graph.py), so the processor handles both
the same way.

A message's id records where it was seen (folder, UIDVALIDITY, UID) plus its Message-ID
and a fingerprint of its From, Date and Subject. It is looked for at that exact spot
first. Only if someone moved it is it searched for by Message-ID, and a candidate must
match the fingerprint too; if more than one does, nothing is touched. Message-IDs are
chosen by the sender, so they are never trusted to say which message is which on their own.

Mail is only ever read with BODY.PEEK, so nothing here marks anything as read."""

import hashlib
import imaplib
import json
import logging
import mimetypes
import re
import smtplib
import ssl
import time
from base64 import b64decode, b64encode, urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, timedelta, timezone as dt_timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from functools import wraps
from html import escape

from django.utils.html import linebreaks

from siteconfig import conf

from . import parse
from .backend import MailError

log = logging.getLogger(__name__)

TIMEOUT = 60
MAX_MESSAGE_BYTES = 40 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_MIME_PARTS = 500
MAX_MIME_DEPTH = 30
MAX_QUOTED_CHARS = 20000
MAX_SEARCH_HITS = 50
FETCH_BATCH = 500
ORIGIN_HEADER = "X-Omnarius-Origin"  # on mail the helpdesk sends, so its copy in Sent is never re-added
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
SENT_NAMES = ("sent", "sent items", "sent messages", "sent mail", "inbox/sent", "inbox/sent items")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MESSAGE_ID = re.compile(r"<[^<>\s]{1,500}>")
SEARCHABLE_ID = re.compile(r'^<[\x21-\x7e]{1,500}>$')
LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>NIL|"(?:[^"\\]|\\.)*") ?(?P<name>.*)$')
RESPONSE_START = re.compile(rb"^\d+ \(")
UID = re.compile(rb"\bUID (\d+)")
SIZE = re.compile(rb"\bRFC822\.SIZE (\d+)")
INTERNALDATE = re.compile(rb'\bINTERNALDATE "([^"]+)"')
FLAGS = re.compile(rb"\bFLAGS \(([^)]*)\)")
HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM DATE SUBJECT)]"
# Kept here so the classes stay the real ones even when a test swaps out imaplib.IMAP4.
FAILURES = (imaplib.IMAP4.error, smtplib.SMTPException, OSError, EOFError)


# ---- small helpers ---------------------------------------------------------------

def decode_folder(raw):
    """IMAP's modified UTF-7 (RFC 3501 5.1.3) to text. A malformed part is kept as it is."""
    out, i, text = [], 0, raw.decode("ascii", "replace") if isinstance(raw, bytes) else raw
    while i < len(text):
        if text[i] == "&":
            end = text.find("-", i)
            if end == -1:
                out.append(text[i:])
                break
            chunk = text[i + 1:end]
            if chunk:
                b64 = chunk.replace(",", "/")
                try:
                    out.append(b64decode(b64 + "=" * (-len(b64) % 4), validate=True).decode("utf-16-be"))
                except ValueError:
                    out.append(text[i:end + 1])
            else:
                out.append("&")
            i = end + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def encode_folder(name):
    """Text to IMAP's modified UTF-7."""
    out, pending = [], []

    def flush():
        if pending:
            out.append("&" + b64encode("".join(pending).encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
                       + "-")
            pending.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            pending.append(ch)
    flush()
    return "".join(out)


def quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def unquote(raw):
    raw = raw.strip()
    if raw.startswith(b'"') and raw.endswith(b'"'):
        return re.sub(rb'\\(.)', rb"\1", raw[1:-1])
    return raw


def message_ids(value):
    return MESSAGE_ID.findall(str(value or ""))


def searchable(mid):
    return bool(mid and SEARCHABLE_ID.match(mid) and '"' not in mid and "\\" not in mid)


def internal_date(raw):
    """An INTERNALDATE ("21-Dec-2026 10:00:00 +0000") as ISO text in UTC, or ''."""
    try:
        return datetime.strptime(raw.decode().strip(), "%d-%b-%Y %H:%M:%S %z").astimezone(dt_timezone.utc).isoformat()
    except (ValueError, AttributeError):
        return ""


def readable_date(iso):
    """'Tue, Dec 22, 2026 10:57 PM' in the helpdesk's time zone, for quoted mail."""
    try:
        when = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    from django.utils import timezone
    local = timezone.localtime(when)
    return f"{local:%a, %b} {local.day}, {local.year} {local:%I:%M %p}".replace(" 0", " ", 1)


def imap_date(when):
    """A date for SEARCH SINCE, in English whatever the locale."""
    return f"{when.day:02d}-{MONTHS[when.month - 1]}-{when.year}"


def search_uids(data):
    """UIDs from a SEARCH reply, which a server may split over several lines."""
    return [int(x) for x in b" ".join(d for d in data if isinstance(d, bytes)).split() if x.isdigit()]


def fetch_responses(data):
    """imaplib's FETCH reply as one dict per message: uid, size, date, flags, literal.
    Items can come in any order, and a literal's trailing items arrive as a separate
    piece. Unsolicited FETCH responses (another client changing flags) are kept but
    have nothing the caller asked for, so callers pick theirs by UID."""
    responses, current = [], None
    for item in data or []:
        if item is None:
            continue
        if isinstance(item, tuple):
            meta, literal = item[0] or b"", item[1]
            if current is not None and not RESPONSE_START.match(meta):
                current["meta"] += b" " + meta
                current["literal"] = current["literal"] if current["literal"] is not None else literal
            else:
                current = {"meta": meta, "literal": literal}
                responses.append(current)
        elif isinstance(item, bytes):
            if RESPONSE_START.match(item):
                current = {"meta": item, "literal": None}
                responses.append(current)
            elif current is not None:
                current["meta"] += b" " + item
    for r in responses:
        uid, size = UID.search(r["meta"]), SIZE.search(r["meta"])
        date, flags = INTERNALDATE.search(r["meta"]), FLAGS.search(r["meta"])
        r["uid"] = int(uid.group(1)) if uid else None
        r["size"] = int(size.group(1)) if size else None
        r["date"] = internal_date(date.group(1)) if date else ""
        r["flags"] = flags.group(1).decode("ascii", "replace").lower().split() if flags else []
    return responses


def fingerprint(from_value, date_value, subject_value):
    text = "\n".join(" ".join(str(v or "").split()) for v in (from_value, date_value, subject_value))
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def header_fingerprint(raw_headers):
    """Message-ID and fingerprint from a fetched header block."""
    msg = BytesParser(policy=policy.compat32).parsebytes(raw_headers or b"", headersonly=True)
    mid = (message_ids(msg.get("Message-ID", "")) or [None])[0]
    return mid, fingerprint(msg.get("From"), msg.get("Date"), msg.get("Subject"))


def make_id(folder, validity, uid, fp, mid):
    mid = mid if mid and len(mid) <= 300 else ""
    payload = json.dumps([folder, str(validity), int(uid), fp, mid or ""], separators=(",", ":"))
    return "imap:" + urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def read_id(item_id):
    """(folder, validity, uid, fingerprint, message-id) from an id, or None."""
    if not str(item_id).startswith("imap:"):
        return None
    try:
        raw = item_id[5:]
        folder, validity, uid, fp, mid = json.loads(urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return str(folder), str(validity), int(uid), str(fp), str(mid)
    except (ValueError, TypeError):
        return None


def all_headers(msg):
    """[(name, decoded value)] in order. A header the parser chokes on is kept as it came."""
    out = []
    for name, raw in msg.raw_items():
        try:
            out.append((name, str(msg.policy.header_fetch_parse(name, raw))))
        except Exception:
            out.append((name, re.sub(r"\r?\n[ \t]+", " ", str(raw))))
    return out


def header(msg, name):
    """The first `name` header, decoded, or ''."""
    return next((value for key, value in all_headers(msg) if key.lower() == name.lower()), "")


def raw_header(msg, name):
    return next((str(raw) for key, raw in msg.raw_items() if key.lower() == name.lower()), None)


def addresses(msg, name):
    values = [value for key, value in all_headers(msg) if key.lower() == name.lower()]
    return [(n.strip(), a.strip().lower()) for n, a in getaddresses(values) if a and "@" in a]


def recipients_shape(msg, name):
    return [{"emailAddress": {"address": a, "name": n}} for n, a in addresses(msg, name)]


def part_text(part):
    try:
        content = part.get_content()
    except (LookupError, KeyError, ValueError, AssertionError):
        content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    return content


def body_text(msg):
    """The message's text, from its plain part, or its HTML part with the tags removed
    (also when the plain part is there but empty)."""
    content = ""
    plain = msg.get_body(preferencelist=("plain",))
    if plain is not None:
        content = part_text(plain)
    if not content.strip():
        html_part = msg.get_body(preferencelist=("html",))
        content = parse.html_to_text(part_text(html_part)) if html_part is not None else ""
    content = content.replace("\r\n", "\n")
    return re.sub(r"\n{3,}", "\n\n", content).strip()


def attachment_parts(msg):
    """[("file", part)] for each attached file and [("skip", name)] for attached emails.
    The message's own text and HTML bodies aren't attachments. Raises ValueError for
    mail nested too deep or with too many parts to be anything but an attack."""
    bodies = {id(p) for p in (msg.get_body(preferencelist=("plain",)), msg.get_body(preferencelist=("html",)))
              if p is not None}
    found, count = [], [0]

    def walk(part, depth):
        count[0] += 1
        if depth > MAX_MIME_DEPTH or count[0] > MAX_MIME_PARTS:
            raise ValueError("message nested too deep or has too many parts")
        if part.get_content_maintype() == "message":
            found.append(("skip", part.get_filename() or "attached email"))
        elif part.get_content_maintype() == "multipart":
            for child in part.iter_parts():
                walk(child, depth + 1)
        elif id(part) in bodies:
            return
        elif (part.get_content_type() in ("text/plain", "text/html") and not part.get_filename()
              and part.get_content_disposition() != "attachment"):
            return  # another copy of the text (an alternative body)
        else:
            found.append(("file", part))

    walk(msg, 0)
    return found


def wrapped(per_message=False):
    """Network and protocol failures become MailError with no status (try again later),
    and the connection is dropped so the next call starts fresh. For calls about one
    message, anything else (a malformed message the parser can't handle) becomes a 422:
    that message is recorded as failed and the mail behind it still gets through."""
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            try:
                return method(self, *args, **kwargs)
            except MailError:
                raise
            except FAILURES as exc:
                self.close()
                raise MailError(f"{type(exc).__name__}: {exc}") from exc
            except Exception as exc:
                if not per_message:
                    raise
                log.warning("unreadable message %s: %s", args[:1], exc)
                raise MailError(f"This message can't be read: {type(exc).__name__}: {str(exc)[:200]}", 422) from exc
        return call
    return decorate


class ImapMailbox:
    def __init__(self):
        if not (conf.MAIL_IMAP_HOST and conf.MAIL_MAILBOX and conf.MAIL_PASSWORD):
            raise MailError("mail settings missing (HELPDESK_MAIL_IMAP_HOST/MAILBOX/PASSWORD)")
        self.conn = None
        self.caps = set()
        self._selected = None
        self._validity = None
        self._uidnext = None
        self._folders = None  # path (lowercase, "/" separated) -> server name
        self._delimiter = "/"
        self._sent = None
        self._parsed = (None, None, None)  # (id, EmailMessage, (folder, received)) of the last message read

    # ---- connection --------------------------------------------------------------

    def connect(self):
        if self.conn is not None:
            return self.conn
        host, port, tls = conf.MAIL_IMAP_HOST, conf.MAIL_IMAP_PORT, conf.MAIL_IMAP_TLS
        if tls not in ("ssl", "starttls") and not (tls == "none" and host in LOCAL_HOSTS):
            raise MailError(f'HELPDESK_MAIL_IMAP_TLS must be ssl or starttls, not "{tls}"')
        context = ssl.create_default_context()
        if tls == "ssl":
            conn = imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=TIMEOUT)
        else:
            conn = imaplib.IMAP4(host, port, timeout=TIMEOUT)
        try:
            if tls == "starttls":
                conn.starttls(ssl_context=context)
            conn.login(conf.MAIL_USER, conf.MAIL_PASSWORD)
            typ, data = conn.capability()
        except BaseException:
            try:
                conn.shutdown()
            except Exception:
                pass
            raise
        self.caps = set(data[0].decode().upper().split()) if typ == "OK" and data and data[0] else set()
        self.conn = conn
        return conn

    def close(self):
        conn, self.conn, self._selected, self._validity, self._uidnext = self.conn, None, None, None, None
        self._folders, self._sent, self._parsed = None, None, (None, None, None)
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _uid(self, *args):
        typ, data = self.connect().uid(*args)
        if typ != "OK":
            raise MailError(f"IMAP UID {args[0]} failed: {data!r}"[:300])
        return data

    def _select(self, folder):
        """Select `folder` (server name); returns its UIDVALIDITY."""
        if self._selected != folder:
            typ, data = self.connect().select(quote(folder))
            if typ != "OK":
                self._selected = None
                raise MailError(f'no folder named "{decode_folder(folder)}" in the mailbox', 404)
            validity = self.conn.response("UIDVALIDITY")[1]
            uidnext = self.conn.response("UIDNEXT")[1]
            self._selected = folder
            self._validity = validity[0].decode() if validity and validity[0] else "0"
            self._uidnext = int(uidnext[0]) if uidnext and uidnext[0] and uidnext[0].isdigit() else None
        return self._validity

    # ---- folders -----------------------------------------------------------------

    @wrapped()
    def folders(self):
        """Folder path ("inbox/reports", lowercase) -> server name."""
        if self._folders is not None:
            return self._folders
        typ, data = self.connect().list()
        if typ != "OK":
            raise MailError(f"IMAP LIST failed: {data!r}"[:300])
        names, sent = {}, None
        for item in data or []:
            if item is None:
                continue
            if isinstance(item, tuple):  # the name came as a literal
                line, raw_name = item[0], item[1]
            else:
                line, raw_name = item, None
            match = LIST_LINE.match(line)
            if not match:
                continue
            flags = match.group("flags").lower().split()
            delim = match.group("delim")
            if delim != b"NIL":
                self._delimiter = unquote(delim).decode("ascii", "replace") or "/"
            server = (raw_name if raw_name is not None else unquote(match.group("name"))).decode("ascii", "replace")
            if b"\\noselect" in flags or b"\\nonexistent" in flags:
                continue
            path = decode_folder(server).replace(self._delimiter, "/").lower()
            names[path] = server
            if b"\\sent" in flags:
                sent = sent or server
        self._folders = names
        self._sent = sent
        return names

    def _folder(self, path, create=False):
        """Server name for a folder path like "Completed" or "Inbox/Reports"."""
        names = self.folders()
        key = path.strip().strip("/").lower()
        if key in ("inbox", ""):
            return "INBOX"
        for candidate in (key, f"inbox/{key}"):
            if candidate in names:
                return names[candidate]
        if not create:
            return None
        server = encode_folder(path.strip().strip("/").replace("/", self._delimiter))
        under_inbox = server.lower().startswith("inbox" + self._delimiter.lower())
        if under_inbox:
            server = "INBOX" + server[5:]
        typ, data = self.connect().create(quote(server))
        if typ != "OK" and not under_inbox:
            # Some servers keep every folder under INBOX.
            server = "INBOX" + self._delimiter + server
            typ, data = self.conn.create(quote(server))
        self._folders = None
        if typ != "OK":
            existing = self._folder(path)  # someone else made it meanwhile
            if existing:
                return existing
            raise MailError(f'could not create folder "{path}": {data!r}'[:300])
        self.conn.subscribe(quote(server))
        return server

    def sent_folder(self):
        names = self.folders()
        if conf.MAIL_SENT_FOLDER:
            return self._folder(conf.MAIL_SENT_FOLDER)
        if self._sent:
            return self._sent
        return next((names[n] for n in SENT_NAMES if n in names), None)

    # ---- finding messages ----------------------------------------------------------

    def _headers_at(self, uids):
        """{uid: (message-id, fingerprint, flags)} for UIDs in the selected folder."""
        found = {}
        for start in range(0, len(uids), FETCH_BATCH):
            batch = ",".join(str(u) for u in uids[start:start + FETCH_BATCH])
            for r in fetch_responses(self._uid("FETCH", batch, f"(UID FLAGS {HEADER_FIELDS})")):
                if r["uid"] is not None and r["literal"] is not None:
                    mid, fp = header_fingerprint(r["literal"])
                    found[r["uid"]] = (mid, fp, r["flags"])
        return found

    def _at(self, item_id):
        """(folder, uid) if the message is still exactly where its id says, else None."""
        parts = read_id(item_id)
        if not parts:
            return None
        folder, validity, uid, fp, mid = parts
        try:
            if self._select(folder) != validity:
                return None
        except MailError as exc:
            if exc.status == 404:
                return None
            raise
        here = self._headers_at([uid]).get(uid)
        if here and here[1] == fp and (here[0] or "") == mid and "\\deleted" not in here[2]:
            return folder, uid
        return None

    def _search(self, item_id, folders):
        """[(folder, uid)] for messages in `folders` with this id's Message-ID and fingerprint."""
        parts = read_id(item_id)
        if not parts or not searchable(parts[4]):
            return []
        _, _, _, fp, mid = parts
        matches = []
        for folder in folders:
            try:
                self._select(folder)
            except MailError as exc:
                if exc.status == 404:
                    continue
                raise
            hits = search_uids(self._uid("SEARCH", "NOT", "DELETED", "HEADER", "Message-ID", quote(mid)))
            for uid, (found_mid, found_fp, _) in self._headers_at(hits[:MAX_SEARCH_HITS]).items():
                if found_mid == mid and found_fp == fp:
                    matches.append((folder, uid))
        return matches

    def _search_order(self):
        order = ["INBOX", self.sent_folder(), self._folder(conf.MAIL_DONE_FOLDER)]
        order += sorted(set(self.folders().values()) - set(order))
        seen, out = set(), []
        for folder in order:
            if folder and folder not in seen:
                seen.add(folder)
                out.append(folder)
        return out

    def _locate(self, item_id):
        """(folder, uid) wherever the message is now, or None. Only an exact match, or a
        single moved copy with the same Message-ID and fingerprint, counts."""
        here = self._at(item_id)
        if here:
            return here
        matches = self._search(item_id, self._search_order())
        if len(matches) > 1:
            raise MailError("more than one message in the mailbox matches this one; leaving them alone", 409)
        return matches[0] if matches else None

    # ---- reading -----------------------------------------------------------------

    @wrapped()
    def inbox_changes(self, cursor="", since=None):
        return self.folder_changes("inbox", cursor, since=since)

    @wrapped()
    def folder_changes(self, folder, cursor="", since=None):
        """Messages that arrived in a folder since the last call, as ([(id, received)],
        next cursor). The cursor is "imap:<uidvalidity>:<last uid>". Starting over (first
        run, or the folder's UIDVALIDITY changed) only lists mail from the day before
        `since` on; the processor skips anything it has already seen."""
        name = "INBOX" if folder == "inbox" else self.sent_folder() if folder == "sentitems" else self._folder(folder)
        if not name:
            return [], cursor
        validity = self._select(name)
        uidnext = self._uidnext
        match = re.fullmatch(r"imap:(\d+):(\d+)", cursor or "")
        last = int(match.group(2)) if match and match.group(1) == validity else 0
        if last:
            data = self._uid("SEARCH", "UID", f"{last + 1}:*")
        elif since is not None:
            data = self._uid("SEARCH", "SINCE", imap_date(since - timedelta(days=1)))
        else:
            data = self._uid("SEARCH", "ALL")
        uids = sorted(u for u in search_uids(data) if u > last)
        changes = []
        for start in range(0, len(uids), FETCH_BATCH):
            batch = uids[start:start + FETCH_BATCH]
            responses = fetch_responses(self._uid("FETCH", ",".join(map(str, batch)),
                                                  f"(UID INTERNALDATE {HEADER_FIELDS})"))
            by_uid = {r["uid"]: r for r in responses if r["uid"] is not None}
            for uid in batch:
                r = by_uid.get(uid)
                if r is None:
                    continue  # expunged meanwhile
                mid, fp = header_fingerprint(r["literal"])
                changes.append((make_id(name, validity, uid, fp, mid), r["date"]))
        top = max(uids, default=last)
        if not last and uidnext:
            top = max(top, uidnext - 1)  # older mail skipped by SINCE isn't listed again
        return changes, f"imap:{validity}:{top}"

    def _read(self, item_id):
        if self._parsed[0] == item_id:
            return self._parsed[1], self._parsed[2]
        where = self._locate(item_id)
        if not where:
            raise MailError("message not found in the mailbox", 404)
        folder, uid = where
        self._select(folder)
        meta = next((r for r in fetch_responses(self._uid("FETCH", str(uid), "(UID RFC822.SIZE INTERNALDATE)"))
                     if r["uid"] == uid and r["size"] is not None), None)
        if meta is None:
            raise MailError("message not found in the mailbox", 404)
        if meta["size"] > MAX_MESSAGE_BYTES:
            raise MailError(f"message too big to read ({meta['size'] // 1048576} MB)", 413)
        bodies = [r for r in fetch_responses(self._uid("FETCH", str(uid), "(UID BODY.PEEK[])"))
                  if r["literal"] is not None and r["uid"] in (uid, None)]
        raw = next((r["literal"] for r in bodies if r["uid"] == uid), bodies[0]["literal"] if len(bodies) == 1 else None)
        if raw is None:
            raise MailError("message not found in the mailbox", 404)
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        self._parsed = (item_id, msg, (folder, meta["date"]))
        return msg, self._parsed[2]

    @wrapped(per_message=True)
    def message(self, item_id):
        msg, (folder, received) = self._read(item_id)
        mid = (message_ids(header(msg, "Message-ID")) or [None])[0]
        references, reply_to = message_ids(header(msg, "References")), message_ids(header(msg, "In-Reply-To"))
        text = body_text(msg)
        from_list = addresses(msg, "From")
        name, address = from_list[0] if from_list else ("", "")
        headers = [{"name": key, "value": value} for key, value in all_headers(msg)]
        nearest_first = list(dict.fromkeys(reply_to + references[::-1]))[:20]
        attachments = attachment_parts(msg)
        return {
            "id": item_id,
            "internetMessageId": mid,
            # The thread's first message, which is what replies all point back to.
            "conversationId": (references or reply_to or [mid or item_id])[0],
            # Every message this one answers, nearest first, for threads a client cut short.
            "referenceIds": nearest_first,
            "receivedDateTime": received,
            "from": {"emailAddress": {"address": address, "name": name}},
            "subject": header(msg, "Subject"),
            "body": {"contentType": "text", "content": text},
            "uniqueBody": {"contentType": "text", "content": parse.unique_text(text)},
            "bodyPreview": " ".join(text.split())[:255],
            "hasAttachments": bool(attachments),
            "parentFolderId": folder,
            "internetMessageHeaders": headers,
            "toRecipients": recipients_shape(msg, "To"),
            "ccRecipients": recipients_shape(msg, "Cc"),
        }

    @wrapped(per_message=True)
    def attachments(self, item_id):
        """File attachments as (name, content type, bytes, is_inline). Attached emails and
        anything over the size cap are listed in `skipped` instead."""
        msg, _ = self._read(item_id)
        files, skipped = [], []
        budget = parse.AttachmentBudget()
        for kind, part in attachment_parts(msg):
            if kind == "skip":
                skipped.append(part)
                continue
            content_type = part.get_content_type()
            name = part.get_filename() or "attachment" + (mimetypes.guess_extension(content_type) or "")
            data = part.get_payload(decode=True) or b""
            if len(data) > MAX_ATTACHMENT_BYTES:
                skipped.append(f"{name} (too big)")
                continue
            why = budget.take(len(data))
            if why:
                skipped.append(f"{name} ({why})")
                continue
            inline = part.get_content_disposition() == "inline" or (
                part.get_content_disposition() is None and part.get("Content-ID") is not None)
            files.append((name, content_type, data, inline))
        return files, skipped

    # ---- filing ------------------------------------------------------------------

    def _move_uid(self, source, uid, folder):
        dest = self._folder(folder, create=True)
        if dest == source:
            return
        self._select(source)
        if "MOVE" in self.caps:
            self._uid("MOVE", str(uid), quote(dest))
        else:
            # Without MOVE: copy, then mark the original deleted (searches skip it), and
            # expunge just that one where the server allows. Never a plain EXPUNGE, which
            # would also remove anything else someone marked deleted.
            self._uid("COPY", str(uid), quote(dest))
            self._uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)")
            if "UIDPLUS" in self.caps:
                self._uid("EXPUNGE", str(uid))
        self._parsed = (None, None, None)

    @wrapped()
    def move(self, item_id, folder):
        where = self._locate(item_id)
        if not where:
            raise MailError("message not found in the mailbox", 404)
        self._move_uid(where[0], where[1], folder)

    @wrapped()
    def file_from_inbox(self, item_id, folder):
        """Move a message to `folder` only if it's still in the Inbox. Returns
        "moved", "already filed" (someone handled it in their mail app) or "gone"."""
        here = self._at(item_id)
        if here and here[0] == "INBOX":
            self._move_uid("INBOX", here[1], folder)
            return "moved"
        if here:
            return "already filed"
        matches = self._search(item_id, self._search_order())
        if len(matches) == 1 and matches[0][0] == "INBOX":
            self._move_uid("INBOX", matches[0][1], folder)  # filed by hand and put back
            return "moved"
        return "already filed" if matches else "gone"

    # ---- sending -----------------------------------------------------------------

    def _new_message(self, to, subject):
        msg = EmailMessage()
        msg["From"] = formataddr((conf.MAIL_FROM_NAME, conf.MAIL_MAILBOX))
        msg["To"] = to.replace("\r", "").replace("\n", "")
        msg["Subject"] = re.sub(r"[\r\n]+", " ", subject or "")
        msg["Date"] = formatdate(usegmt=True)
        msg["Message-ID"] = make_msgid(domain=conf.MAIL_MAILBOX.rpartition("@")[2] or None)
        msg[ORIGIN_HEADER] = "helpdesk"
        return msg

    @wrapped()
    def send_reply(self, item_id, to, html, subject):
        """Reply in the thread of `item_id`: In-Reply-To and References point at it and the
        reply quotes it, the way Graph's createReply does."""
        source = self.message(item_id)
        source_msg = self._parsed[1]
        msg = self._new_message(to, subject)
        source_mid = source.get("internetMessageId")
        if source_mid:
            references = message_ids(header(source_msg, "References"))[-19:] + [source_mid]
            msg["In-Reply-To"] = source_mid
            msg["References"] = " ".join(references)
        sender = source["from"]["emailAddress"]
        sender_line = formataddr((sender.get("name") or "", sender.get("address") or ""))
        quoted = parse.body_text(source)[:MAX_QUOTED_CHARS]
        sent_line = readable_date(source.get("receivedDateTime"))
        text = (f"{parse.html_to_text(html).strip()}\n\n-----Original Message-----\nFrom: {sender_line}\n"
                f"Sent: {sent_line}\nSubject: {source.get('subject') or ''}\n\n"
                + "\n".join(f"> {line}" for line in quoted.split("\n")))
        full_html = (f"{html}<hr><div><b>From:</b> {escape(sender_line)}<br><b>Sent:</b> {escape(sent_line)}<br>"
                     f"<b>Subject:</b> {escape(source.get('subject') or '')}</div>"
                     f'<blockquote style="margin:0 0 0 .8ex;border-left:1px solid #ccc;padding-left:1ex">'
                     f"{linebreaks(quoted, autoescape=True)}</blockquote>")
        msg.set_content(text)
        msg.add_alternative(full_html, subtype="html")
        return self._send(msg, source.get("conversationId"))

    @wrapped()
    def send_new(self, to, html, subject, *, in_reply_to=None, conversation=None):
        """A new message: for tickets that never came in by email, or whose email is gone
        from the mailbox (then it still points back at the thread)."""
        msg = self._new_message(to, subject)
        if in_reply_to and searchable(in_reply_to):
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = " ".join(dict.fromkeys(m for m in (conversation, in_reply_to) if searchable(m)))
        msg.set_content(parse.html_to_text(html).strip())
        msg.add_alternative(html, subtype="html")
        return self._send(msg, conversation if searchable(conversation) else None)

    def _send(self, msg, conversation):
        """Every send ends here. The last check before mail leaves: exactly one recipient,
        in our organization, and that address is the whole SMTP envelope."""
        raw = [str(v) for key in ("To", "Cc", "Bcc") for v in msg.get_all(key, [])]
        recipients = [address for _, address in getaddresses(raw)]
        outside = [a for a in recipients if not parse.is_internal(a)]
        if outside or not recipients:
            raise MailError(f"Refused to send outside the organization: {', '.join(outside) or 'no recipients'}")
        if len(recipients) != 1:
            raise MailError(f"Refused: replies go to exactly one person, not {len(recipients)}")
        with self._smtp() as smtp:
            smtp.send_message(msg, from_addr=conf.MAIL_MAILBOX, to_addrs=recipients)
        mid = msg["Message-ID"]
        if conf.MAIL_SAVE_SENT:
            try:
                self._save_sent(msg)
            except Exception as exc:  # it was sent; a missing copy in Sent isn't worth failing over
                log.warning("sent, but could not save a copy to Sent: %s", exc)
                self.close()
        return {"id": "", "internetMessageId": mid, "conversationId": conversation or mid}

    def _smtp(self):
        host, port, tls = conf.MAIL_SMTP_HOST, conf.MAIL_SMTP_PORT, conf.MAIL_SMTP_TLS
        if tls not in ("ssl", "starttls") and not (tls == "none" and host in LOCAL_HOSTS):
            raise MailError(f'HELPDESK_MAIL_SMTP_TLS must be starttls or ssl, not "{tls}"')
        context = ssl.create_default_context()
        if tls == "ssl":
            smtp = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=context)
        else:
            smtp = smtplib.SMTP(host, port, timeout=TIMEOUT)
        try:
            if tls == "starttls":
                smtp.starttls(context=context)  # refuses if the server doesn't offer it
            if conf.MAIL_SMTP_USER and conf.MAIL_SMTP_PASSWORD:
                smtp.login(conf.MAIL_SMTP_USER, conf.MAIL_SMTP_PASSWORD)
        except BaseException:
            smtp.close()
            raise
        return smtp

    def _save_sent(self, msg):
        folder = self.sent_folder()
        if not folder:
            log.warning("no Sent folder found; set HELPDESK_MAIL_SENT_FOLDER to keep copies of sent mail")
            return
        typ, data = self.connect().append(quote(folder), r"(\Seen)", imaplib.Time2Internaldate(time.time()),
                                          msg.as_bytes(policy=policy.SMTP))
        if typ != "OK":
            raise MailError(f"IMAP APPEND failed: {data!r}"[:300])
