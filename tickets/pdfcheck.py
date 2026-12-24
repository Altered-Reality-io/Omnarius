"""Does a PDF carry active content (script, launch actions, embedded media or files)?

Such a PDF isn't shown in the helpdesk's viewer: it's only offered as a download, to be
opened in a PDF reader rather than in the browser on our own site. Checked by reading the
file: names like /JavaScript, also #xx-escaped, anywhere in it, and inside the streams that
can hold PDF objects (object streams, Flate-compressed).

Each stream is matched to its own dictionary by reading the file front to back the way a
PDF reader tokenizes it (comments and strings skipped, nested dictionaries tracked), so
text in a comment or a string can't pose as a stream's /Filter. Not a full PDF parser:
whatever can't be checked counts as active, to be safe. That is: too big, too many
streams, encrypted, a stream compressed any way but Flate (or that isn't the Flate it
says, or uses a predictor that would scramble what it holds), a key given twice, or a
"stream" the reading didn't account for (the file says one thing to us and maybe another
to a reader that follows its cross-reference table).
"""

import re
import zlib

NAMES = {b"JavaScript", b"JS", b"Launch", b"RichMedia", b"EmbeddedFile", b"EmbeddedFiles", b"SubmitForm",
         b"ImportData", b"GoToE", b"GoToR", b"AA", b"XFA", b"Encrypt"}
# Opening at a page is a destination array; an action (a dictionary, or a reference that may
# be one) can do anything an action can.
OPEN_ACTION = re.compile(rb"/OpenAction\s*(?:<<|\d+\s+\d+\s+R)")
NAME = re.compile(rb"/([^\x00\t\n\f\r /\[\]()<>{}%]*)")  # a name ends where a reader's does
HEX = re.compile(rb"#([0-9A-Fa-f]{2})")
# A stream keyword as a reader would see it: right after a dictionary's ">>".
STREAM_AFTER_DICT = re.compile(rb">>[\x00\t\n\f\r ]*stream(?:\r\n|\r|\n)")
# Image codecs: their streams are pictures, not PDF objects, so there's nothing to read.
IMAGE_FILTERS = {b"DCTDecode", b"JPXDecode", b"CCITTFaxDecode", b"JBIG2Decode", b"DCT", b"CCF"}
FLATE = {b"FlateDecode", b"Fl"}
# Cross-reference streams usually use a predictor; they hold offsets, not objects.
PREDICTOR_OK = {b"XRef"}
MAX_READ = 50 * 1024 * 1024
MAX_INFLATED = 100 * 1024 * 1024
MAX_STREAMS = 5000

WHITE = b"\x00\t\n\f\r "
DELIMS = b"()<>[]{}/%"


class Uncheckable(Exception):
    """Something here can't be checked: the PDF counts as active."""


def _unhex(name):
    return HEX.sub(lambda m: bytes([int(m.group(1), 16)]), name)


def _has_active_name(data):
    if any(_unhex(m.group(1)) in NAMES for m in NAME.finditer(data)):
        return True
    return bool(OPEN_ACTION.search(_unhex(data)))


def _skip_string(data, i):
    """i is just past "(": the index just past the matching ")" (nesting, backslashes)."""
    depth, n = 1, len(data)
    while i < n:
        c = data[i]
        if c == 0x5C:  # backslash: the next byte is escaped
            i += 2
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _streams(data):
    """(dictionary tokens, body) for every stream, reading front to back. Tokens are the
    stream dictionary's own entries (depth 1): names unescaped, nested dictionaries and
    arrays as their bracket tokens, strings and comments left out."""
    i, n = 0, len(data)
    depth, tokens, last_dict, after_dict = 0, [], None, False
    while i < n:
        c = data[i]
        if c in WHITE:
            i += 1
            continue
        if c == 0x25:  # % comment, to the end of the line
            while i < n and data[i] not in b"\r\n":
                i += 1
            continue
        if c == 0x28:  # (string)
            i = _skip_string(data, i + 1)
            after_dict = False
            continue
        if data.startswith(b"<<", i):
            if depth == 0:
                tokens = []
            elif depth == 1:
                tokens.append(b"<<")
            depth += 1
            i += 2
            after_dict = False
            continue
        if data.startswith(b">>", i):
            depth = max(0, depth - 1)
            if depth == 1:
                tokens.append(b">>")
            elif depth == 0:
                last_dict, after_dict = tokens, True
            i += 2
            continue
        if c == 0x3C:  # <hex string>
            end = data.find(b">", i)
            i = n if end < 0 else end + 1
            after_dict = False
            continue
        if c in b"[]":
            if depth == 1:
                tokens.append(bytes([c]))
            i += 1
            after_dict = False
            continue
        # A name or a regular token (number, keyword).
        start = i + 1 if c == 0x2F else i
        i = start
        while i < n and data[i] not in WHITE and data[i] not in DELIMS:
            i += 1
        word = data[start:i]
        if c == 0x2F:
            if depth == 1:
                tokens.append(b"/" + _unhex(word))
            after_dict = False
            continue
        if not word:  # a stray delimiter
            i += 1
            after_dict = False
            continue
        if word == b"stream" and depth == 0 and after_dict:
            if data.startswith(b"\r\n", i):
                i += 2
            elif i < n and data[i] in b"\r\n":
                i += 1
            end = data.find(b"endstream", i)
            end = n if end < 0 else end
            yield last_dict, data[i:end]
            i = end + len(b"endstream")
            after_dict = False
            continue
        if depth == 1:
            tokens.append(word)
        after_dict = False


def _entries(tokens):
    """The stream dictionary's keys -> values (a name, a number, or a list for an array).
    A key given twice is uncheckable: readers disagree on which one counts."""
    entries, i = {}, 0
    while i < len(tokens):
        key = tokens[i]
        i += 1
        if not key.startswith(b"/"):
            continue
        if key in entries:
            raise Uncheckable
        if i < len(tokens) and tokens[i] == b"[":
            end = tokens.index(b"]", i) if b"]" in tokens[i:] else len(tokens)
            entries[key] = [t for t in tokens[i + 1:end] if t.startswith(b"/")]
            i = end + 1
        elif i < len(tokens) and tokens[i] == b"<<":
            depth, j = 0, i
            while j < len(tokens):
                depth += {b"<<": 1, b">>": -1}.get(tokens[j], 0)
                j += 1
                if depth == 0:
                    break
            entries[key] = tokens[i:j]
            i = j
        elif i < len(tokens):
            entries[key] = tokens[i]
            i += 1
    return entries


def _check_stream(tokens, body, budget):
    """Raises Uncheckable or returns the bytes to search for names (b"" for nothing)."""
    entries = _entries(tokens)
    filters = entries.get(b"/Filter", [])
    filters = [filters] if isinstance(filters, bytes) else filters
    filters = [f.lstrip(b"/") for f in filters]
    kind = entries.get(b"/Type", b"").lstrip(b"/") if isinstance(entries.get(b"/Type"), bytes) else b""
    image = entries.get(b"/Subtype") == b"/Image"
    if not filters:
        return b""  # not compressed: its bytes were read with the rest of the file
    if kind != b"ObjStm" and (image or filters[0] in IMAGE_FILTERS
                              or (filters[0] in FLATE and len(filters) == 2 and filters[1] in IMAGE_FILTERS)):
        return b""  # a picture: pixels, not objects (and random bytes could look like names)
    if filters[0] not in FLATE or len(filters) > 1:
        raise Uncheckable  # compressed some way not read here: it could hide anything
    parms = entries.get(b"/DecodeParms", [])
    if (b"/Predictor" in parms or isinstance(parms, bytes)) and kind not in PREDICTOR_OK:
        # A predictor (or parameters given elsewhere) would scramble the names we look for.
        raise Uncheckable
    try:
        out = zlib.decompressobj().decompress(body, budget)
    except zlib.error:
        raise Uncheckable  # says Flate but isn't
    return out


def has_active_content(fileobj):
    data = fileobj.read(MAX_READ + 1)
    if len(data) > MAX_READ:
        return True  # too big to check here
    if _has_active_name(data):
        return True
    inflated = seen = 0
    try:
        for seen, (tokens, body) in enumerate(_streams(data), start=1):
            if seen > MAX_STREAMS:
                return True
            out = _check_stream(tokens, body, MAX_INFLATED - inflated)
            inflated += len(out)
            if inflated >= MAX_INFLATED or _has_active_name(out):
                return True
    except Uncheckable:
        return True
    # Every stream keyword a reader would take for one must be one we read: otherwise the
    # reading went out of step with the file (a stray "(" can swallow what follows).
    return len(STREAM_AFTER_DICT.findall(data)) > seen
