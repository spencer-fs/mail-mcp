"""Reading messages: decoded headers, MIME structure, and just the parts that are needed.

Bodies are located from BODYSTRUCTURE and fetched part by part, so showing the text of a
message never downloads its attachments. All fetches use BODY.PEEK, which does not mark
the message as read.
"""

from __future__ import annotations

import binascii
import codecs
import quopri
import re
from dataclasses import dataclass, field
from email import policy
from email.header import decode_header, make_header
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from urllib.parse import unquote_to_bytes

from imapclient import IMAPClient

from .config import MAX_TEXT_PART_FETCH
from .errors import MailError
from .sanitize import Report, clean_line, html_to_text, plain_to_text

SUMMARY_HEADERS = "BODY.PEEK[HEADER.FIELDS (FROM TO CC REPLY-TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES)]"
_MSGID = re.compile(r"<[^<>\s]+>")


# --------------------------------------------------------------------------- headers

def parse_headers(raw: bytes) -> Message:
    return BytesParser(policy=policy.default).parsebytes(raw or b"", headersonly=True)


def _raw_header(msg: Message, name: str) -> str:
    """Fallback for headers the modern parser chokes on: decode RFC 2047 by hand."""
    try:
        legacy = BytesParser(policy=policy.compat32).parsebytes(msg.as_bytes(), headersonly=True)
        value = legacy.get(name)
        if value is None:
            return ""
        return str(make_header(decode_header(str(value))))
    except Exception:
        return ""


def header(msg: Message, name: str, max_len: int = 500) -> str:
    try:
        value = msg.get(name)
        text = "" if value is None else str(value)
    except Exception:
        text = _raw_header(msg, name)
    return clean_line(text, max_len)


def addresses(msg: Message, name: str) -> list[tuple[str, str]]:
    """Decoded (display name, address) pairs from an address header."""
    found: list[tuple[str, str]] = []
    try:
        for value in msg.get_all(name, []):
            for address in value.addresses:
                found.append((address.display_name or "", address.addr_spec or ""))
    except Exception:
        found = getaddresses([_raw_header(msg, name)])
    out = []
    for display, spec in found:
        spec = clean_line(spec, 320)
        if "@" not in spec:
            continue
        out.append((clean_line(display, 200), spec))
    return out


def format_address(pair: tuple[str, str]) -> str:
    display, spec = pair
    return f"{display} <{spec}>" if display and display != spec else spec


def address_list(msg: Message, name: str) -> list[str]:
    return [format_address(pair) for pair in addresses(msg, name)]


def date_iso(msg: Message) -> str:
    try:
        value = msg.get("Date")
        moment = getattr(value, "datetime", None)
        if moment is None and value is not None:
            moment = parsedate_to_datetime(str(value))
        return moment.isoformat() if moment else ""
    except Exception:
        return ""


def message_id(msg: Message) -> str:
    found = _MSGID.findall(header(msg, "Message-ID", 1000))
    return found[0] if found else ""


def reference_ids(msg: Message) -> list[str]:
    """Message-IDs this message refers to, oldest first, without duplicates."""
    ids: list[str] = []
    for name in ("References", "In-Reply-To"):
        for item in _MSGID.findall(header(msg, name, 20000)):
            if item not in ids:
                ids.append(item)
    return ids


# --------------------------------------------------------------------------- structure

@dataclass
class Part:
    part_id: str                     # IMAP section number; "" for a multipart root
    ctype: str                       # lower-case "type/subtype"
    params: dict[str, str] = field(default_factory=dict)
    encoding: str = "7bit"
    size: int = 0                    # size as transferred (encoded)
    disposition: str | None = None
    filename: str | None = None
    content_id: str | None = None
    children: list["Part"] = field(default_factory=list)

    @property
    def is_multipart(self) -> bool:
        return self.ctype.startswith("multipart/")

    @property
    def is_attachment(self) -> bool:
        if self.is_multipart:
            return False
        if self.disposition == "attachment" or self.filename:
            return True
        return self.ctype not in ("text/plain", "text/html")

    @property
    def decoded_size(self) -> int:
        if self.encoding == "base64":
            # Four characters carry three bytes, and each 76-character line adds a CRLF.
            return int(self.size * 0.75 * 76 / 78)
        return self.size

    def leaves(self) -> list["Part"]:
        if not self.is_multipart:
            return [self]
        out: list[Part] = []
        for child in self.children:
            out.extend(child.leaves())
        return out


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _pairs(value) -> dict[str, str]:
    """Turn IMAP's flat (key value key value ...) list into a dict with lower-case keys."""
    out: dict[str, str] = {}
    if isinstance(value, (tuple, list)):
        for index in range(0, len(value) - 1, 2):
            out[_text(value[index]).lower()] = _text(value[index + 1])
    return out


def _decode_words(value: str) -> str:
    if "=?" not in value:
        return value
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _decode_extended(value: str) -> str:
    """RFC 2231 ``charset'lang'percent-encoded``."""
    pieces = value.split("'", 2)
    if len(pieces) != 3:
        return value
    charset, _, encoded = pieces
    data = unquote_to_bytes(encoded)
    try:
        return data.decode(charset or "utf-8", "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def param(params: dict[str, str], key: str) -> str | None:
    """A MIME parameter, handling RFC 2047 words and RFC 2231 extended/continued forms."""
    if key in params:
        return _decode_words(params[key])
    if key + "*" in params:
        return _decode_extended(params[key + "*"])
    segments = []
    for name, value in params.items():
        m = re.fullmatch(re.escape(key) + r"\*(\d+)(\*?)", name)
        if m:
            segments.append((int(m.group(1)), bool(m.group(2)), value))
    if not segments:
        return None
    segments.sort()
    charset = "utf-8"
    data = b""
    for number, extended, value in segments:
        if extended:
            if number == 0 and value.count("'") >= 2:
                charset, _, value = value.split("'", 2)
            data += unquote_to_bytes(value)
        else:
            data += value.encode("utf-8", "replace")
    try:
        return data.decode(charset or "utf-8", "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def _is_multipart(structure) -> bool:
    return bool(structure) and isinstance(structure[0], list)


def _build(structure, part_id: str, depth: int = 0) -> Part:
    if depth > 30:
        raise MailError("This message's MIME structure is nested too deeply to read safely.")
    if _is_multipart(structure):
        children = []
        for number, child in enumerate(structure[0], 1):
            child_id = f"{part_id}.{number}" if part_id else str(number)
            children.append(_build(child, child_id, depth + 1))
        subtype = _text(structure[1]).lower() if len(structure) > 1 else "mixed"
        params = _pairs(structure[2]) if len(structure) > 2 else {}
        return Part(part_id, f"multipart/{subtype}", params, children=children)

    main, sub = _text(structure[0]).lower(), _text(structure[1]).lower()
    ctype = f"{main}/{sub}"
    params = _pairs(structure[2]) if len(structure) > 2 else {}
    encoding = (_text(structure[5]) if len(structure) > 5 else "7bit").lower() or "7bit"
    try:
        size = int(structure[6]) if len(structure) > 6 and structure[6] is not None else 0
    except (TypeError, ValueError):
        size = 0
    extension_at = 7
    if main == "text":
        extension_at += 1
    elif ctype in ("message/rfc822", "message/global"):
        extension_at += 3
    disposition, disp_params = None, {}
    raw_disp = structure[extension_at + 1] if len(structure) > extension_at + 1 else None
    if isinstance(raw_disp, (tuple, list)) and raw_disp:
        disposition = _text(raw_disp[0]).lower() or None
        if len(raw_disp) > 1:
            disp_params = _pairs(raw_disp[1])
    filename = param(disp_params, "filename") or param(params, "name")
    content_id = _text(structure[3]).strip("<>") if len(structure) > 3 and structure[3] else None
    return Part(
        part_id=part_id or "1",
        ctype=ctype,
        params=params,
        encoding=encoding,
        size=size,
        disposition=disposition,
        filename=clean_line(filename, 200) if filename else None,
        content_id=content_id,
    )


def build_tree(bodystructure) -> Part:
    if bodystructure is None:
        raise MailError("The server returned no structure for this message.")
    return _build(bodystructure, "")


def body_parts(part: Part) -> list[Part]:
    """The text parts that make up the readable body, in order.

    Within multipart/alternative the HTML version wins: it is what a mail client shows, so a
    plain-text alternative that says something different is not what the reader saw.
    """
    if part.is_multipart:
        if part.ctype == "multipart/alternative":
            best: list[Part] = []
            best_html: list[Part] = []
            for child in part.children:
                got = body_parts(child)
                if not got:
                    continue
                best = got
                if any(p.ctype == "text/html" for p in got):
                    best_html = got
            return best_html or best
        out: list[Part] = []
        for child in part.children:
            out.extend(body_parts(child))
        return out
    if part.is_attachment:
        return []
    return [part]


def attachment_parts(root: Part) -> list[Part]:
    """Every leaf that is not part of the readable body (and not an unused text alternative)."""
    chosen = {id(p) for p in body_parts(root)}
    return [p for p in root.leaves() if id(p) not in chosen and p.is_attachment]


def find_part(root: Part, part_id: str) -> Part:
    for leaf in root.leaves():
        if leaf.part_id == part_id:
            return leaf
    raise MailError(f"This message has no part {part_id!r}. Use a part_id listed by read_message.")


def describe_attachment(part: Part) -> dict:
    return {
        "part_id": part.part_id,
        "filename": part.filename or "",
        "type": part.ctype,
        "size_bytes": part.decoded_size,
        "inline": part.disposition == "inline" or bool(part.content_id and not part.filename),
    }


# --------------------------------------------------------------------------- content

def decode_transfer(data: bytes, encoding: str) -> bytes:
    encoding = (encoding or "").lower()
    if encoding == "base64":
        compact = re.sub(rb"[^A-Za-z0-9+/=]", b"", data)
        compact = compact[: len(compact) - len(compact) % 4] if len(compact) % 4 else compact
        try:
            return binascii.a2b_base64(compact)
        except binascii.Error:
            return b""
    if encoding == "quoted-printable":
        return quopri.decodestring(data)
    return data


def decode_charset(data: bytes, charset: str | None) -> str:
    for candidate in (charset, "utf-8"):
        if not candidate:
            continue
        try:
            codecs.lookup(candidate)
        except LookupError:
            continue
        try:
            return data.decode(candidate)
        except UnicodeDecodeError:
            if candidate == charset:
                # The declared charset is wrong for these bytes; try UTF-8 before giving up.
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError:
                    return data.decode(candidate, "replace")
    return data.decode("latin-1", "replace")


def _fetched(response: dict, uid: int, prefix: bytes):
    data = response.get(uid)
    if not data:
        return None
    for key, value in data.items():
        if isinstance(key, bytes) and key.upper().startswith(prefix.upper()):
            return value
    return None


def fetch_part(client: IMAPClient, uid: int, part: Part, max_bytes: int) -> tuple[bytes, bool]:
    """Download one part, decoded from its transfer encoding. Returns (bytes, was_truncated)."""
    section = f"BODY.PEEK[{part.part_id}]"
    truncated = part.size > max_bytes
    if truncated:
        section += f"<0.{max_bytes}>"
    response = client.fetch([uid], [section])
    raw = _fetched(response, uid, f"BODY[{part.part_id}]".encode())
    if raw is None:
        raise MailError("The message or the requested part is no longer on the server.")
    return decode_transfer(raw, part.encoding), truncated


def fetch_raw(client: IMAPClient, uid: int) -> bytes:
    response = client.fetch([uid], ["BODY.PEEK[]"])
    raw = _fetched(response, uid, b"BODY[]")
    if raw is None:
        raise MailError("The message is no longer on the server.")
    return raw


def render_part(data: bytes, part: Part) -> tuple[str, Report]:
    text = decode_charset(data, part.params.get("charset"))
    if part.ctype == "text/html":
        return html_to_text(text)
    return plain_to_text(text)


def render_body(client: IMAPClient, uid: int, root: Part) -> tuple[str, Report, list[str]]:
    """The readable body as sanitised text, what was removed, and notes about anything odd."""
    report = Report()
    notes: list[str] = []
    chunks: list[str] = []
    parts = body_parts(root)
    for part in parts:
        data, truncated = fetch_part(client, uid, part, MAX_TEXT_PART_FETCH)
        text, part_report = render_part(data, part)
        report.add(part_report)
        if truncated:
            notes.append(f"part {part.part_id} is very large; only its first {MAX_TEXT_PART_FETCH} bytes were read")
        if text:
            chunks.append(text)
    if not parts:
        kinds = sorted({leaf.ctype for leaf in root.leaves()})
        notes.append("this message has no text body (parts: " + ", ".join(kinds) + ")")
    elif not chunks and report.images:
        notes.append("the body contains only images")
    return "\n\n".join(chunks), report, notes
