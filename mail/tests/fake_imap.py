"""An in-memory IMAP server and SMTP server that answer the way imaplib and smtplib
clients see real ones (tagged results, literals, UIDs, UIDVALIDITY), for the IMAP
mailbox tests. Only the commands mail/imap.py uses."""

import re
from datetime import datetime
from email import message_from_bytes, policy


def unquote(value):
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        return re.sub(r'\\(.)', r"\1", value[1:-1])
    return value


class Folder:
    def __init__(self, validity=1, flags=""):
        self.validity, self.flags, self.next, self.msgs = validity, flags, 1, {}

    def add(self, raw, date="21-Dec-2026 10:00:00 +0000", flags=()):
        uid = self.next
        self.next += 1
        self.msgs[uid] = {"raw": raw, "date": date, "flags": set(flags)}
        return uid


class FakeServer:
    def __init__(self, caps="IMAP4rev1 MOVE UIDPLUS", delimiter="/"):
        self.caps, self.delimiter = caps, delimiter
        self.uid_last = False  # put UID after the literal, as Exchange/Gmail/Cyrus may
        self.unsolicited = False  # another client changing flags: an extra FETCH in every reply
        self.folders = {"INBOX": Folder(), "Sent": Folder(flags="\\Sent"), "Trash": Folder(flags="\\Trash")}
        self.logins, self.commands = [], []

    def client(self, *args, **kwargs):
        return FakeIMAP(self)

    def deliver(self, raw, folder="INBOX", **kwargs):
        return self.folders[folder].add(raw if isinstance(raw, bytes) else raw.encode(), **kwargs)

    def find(self, message_id):
        """(folder, uid) of the message with this Message-ID."""
        for name, folder in self.folders.items():
            for uid, m in folder.msgs.items():
                if FakeIMAP._header(m["raw"], "Message-ID") == message_id.encode():
                    return name, uid
        return None


class FakeIMAP:
    def __init__(self, server):
        self.server, self.selected, self.untagged = server, None, {}

    def starttls(self, ssl_context=None):
        return "OK", [b"Begin TLS"]

    def login(self, user, password):
        self.server.logins.append((user, password))
        return "OK", [b"Logged in"]

    def capability(self):
        return "OK", [self.server.caps.encode()]

    def logout(self):
        return "BYE", [b"bye"]

    def list(self):
        d = self.server.delimiter
        return "OK", [f'({f.flags}) "{d}" "{name}"'.encode() for name, f in self.server.folders.items()]

    def select(self, mailbox):
        name = unquote(mailbox)
        if name not in self.server.folders:
            return "NO", [b"Mailbox doesn't exist"]
        self.selected = name
        self.untagged["UIDVALIDITY"] = [str(self.server.folders[name].validity).encode()]
        self.untagged["UIDNEXT"] = [str(self.server.folders[name].next).encode()]
        return "OK", [str(len(self.server.folders[name].msgs)).encode()]

    def response(self, code):
        return code, self.untagged.pop(code, [None])

    def create(self, mailbox):
        name = unquote(mailbox)
        if name in self.server.folders:
            return "NO", [b"exists"]
        self.server.folders[name] = Folder()
        return "OK", [b"created"]

    def subscribe(self, mailbox):
        return "OK", [b""]

    def append(self, mailbox, flags, date, message):
        name = unquote(mailbox)
        if name not in self.server.folders:
            return "NO", [b"no such mailbox"]
        self.server.folders[name].add(message, flags=flags.strip("()").split())
        return "OK", [b"APPEND completed"]

    # -- UID commands --

    def _set(self, spec):
        folder = self.server.folders[self.selected]
        uids = set()
        top = max(folder.msgs, default=0)
        for part in spec.split(","):
            if ":" in part:
                a, b = part.split(":")
                a = int(a)
                b = top if b == "*" else int(b)
                lo, hi = min(a, b), max(a, b)
                uids |= {u for u in folder.msgs if lo <= u <= hi}
                if b == top and a > top and top:
                    uids.add(top)  # n:* always includes the last message
            else:
                if int(part) in folder.msgs:
                    uids.add(int(part))
        return sorted(uids)

    def uid(self, command, *args):
        self.server.commands.append((command, args))
        folder = self.server.folders[self.selected]
        command = command.upper()
        if command == "SEARCH":
            args, found = list(args), set(folder.msgs)
            while args:
                key = args.pop(0).upper()
                if key == "UID":
                    found &= set(self._set(args.pop(0)))
                elif key == "ALL":
                    pass
                elif key == "NOT" and args and args[0].upper() == "DELETED":
                    args.pop(0)
                    found = {u for u in found if "\\Deleted" not in folder.msgs[u]["flags"]}
                elif key == "SINCE":
                    since = datetime.strptime(args.pop(0), "%d-%b-%Y").date()
                    found = {u for u in found
                             if datetime.strptime(folder.msgs[u]["date"], "%d-%b-%Y %H:%M:%S %z").date() >= since}
                elif key == "HEADER":
                    name, wanted = args.pop(0), unquote(args.pop(0)).encode()
                    found = {u for u in found if wanted in self._header(folder.msgs[u]["raw"], name)}
                else:
                    return "BAD", [b"unsupported search"]
            return "OK", [" ".join(str(u) for u in sorted(found)).encode()]
        if command == "FETCH":
            out = [b"7 (FLAGS (\\Seen))"] if self.server.unsolicited else []
            for n, uid in enumerate(self._set(args[0]), 1):
                m = folder.msgs[uid]
                items = args[1]
                simple = [f"UID {uid}"]
                if "FLAGS" in items.replace("+FLAGS", ""):
                    simple.append(f"FLAGS ({' '.join(sorted(m['flags']))})")
                if "RFC822.SIZE" in items:
                    simple.append(f"RFC822.SIZE {len(m['raw'])}")
                if "INTERNALDATE" in items:
                    simple.append(f'INTERNALDATE "{m["date"]}"')
                literal = None
                if "BODY.PEEK[]" in items:
                    literal, label = m["raw"], "BODY[]"
                elif "HEADER.FIELDS" in items:
                    fields = re.search(r"HEADER\.FIELDS \(([^)]*)\)", items).group(1).split()
                    msg = message_from_bytes(m["raw"], policy=policy.compat32)
                    literal = b"".join(f"{f}: {msg[f]}\r\n".encode() for f in fields if msg[f] is not None) + b"\r\n"
                    label = f"BODY[HEADER.FIELDS ({' '.join(fields)})]"
                if literal is None:
                    out.append(f"{n} ({' '.join(simple)})".encode())
                elif self.server.uid_last:
                    out += [(f"{n} ({label} {{{len(literal)}}}".encode(), literal), f" {' '.join(simple)})".encode()]
                else:
                    out += [(f"{n} ({' '.join(simple)} {label} {{{len(literal)}}}".encode(), literal), b")"]
            return "OK", out or [None]
        if command in ("MOVE", "COPY"):
            dest = unquote(args[1])
            if dest not in self.server.folders:
                return "NO", [b"[TRYCREATE] no such mailbox"]
            for uid in self._set(args[0]):
                m = folder.msgs[uid] if command == "COPY" else folder.msgs.pop(uid)
                self.server.folders[dest].add(m["raw"], m["date"], set(m["flags"]))
            return "OK", [b"done"]
        if command == "STORE":
            for uid in self._set(args[0]):
                folder.msgs[uid]["flags"] |= set(args[2].strip("()").split())
            return "OK", [b"stored"]
        if command == "EXPUNGE":
            for uid in self._set(args[0]):
                if "\\Deleted" in folder.msgs[uid]["flags"]:
                    folder.msgs.pop(uid)
            return "OK", [b"expunged"]
        return "BAD", [f"unknown command {command}".encode()]

    @staticmethod
    def _header(raw, name):
        value = message_from_bytes(raw, policy=policy.compat32).get(name)
        return str(value).encode() if value else b""


class FakeSMTP:
    sent = []  # (from, to, message), shared so a test can read it after the client is gone

    def __init__(self, *args, **kwargs):
        self.tls = False

    def starttls(self, context=None):
        self.tls = True

    def login(self, user, password):
        self.user = user

    def send_message(self, msg, from_addr=None, to_addrs=None):
        FakeSMTP.sent.append((from_addr, list(to_addrs), msg))
        return {}

    def close(self):
        pass

    def quit(self):
        return 221, b"Bye"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
