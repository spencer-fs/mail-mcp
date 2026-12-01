"""Building outgoing messages: addresses, threading headers, quoting, attachments."""

from __future__ import annotations

import mimetypes
import re
from dataclasses import dataclass
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.utils import localtime, make_msgid
from pathlib import Path

from .config import Config
from .errors import MailError
from .parse import addresses, date_iso, format_address, header, message_id, reference_ids
from .sanitize import clean_line

_ADDR_SPEC = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_NAME_ADDR = re.compile(r"^\s*(?P<name>.*?)\s*<(?P<addr>[^<>]+)>\s*$")
_REPLY_PREFIX = re.compile(r"^\s*(re|aw|sv|antw)\s*(\[\d+\])?\s*:", re.I)
_FWD_PREFIX = re.compile(r"^\s*(fwd?|wg|tr)\s*:", re.I)
MAX_REFERENCES = 30
MAX_QUOTE_CHARS = 20_000


@dataclass
class Attachment:
    filename: str
    data: bytes
    ctype: str = "application/octet-stream"


def parse_recipient(text: str, label: str) -> tuple[str, str]:
    """Validate one recipient given as ``a@b.c`` or ``Name <a@b.c>``."""
    if not isinstance(text, str) or not text.strip():
        raise MailError(f"{label}: an empty recipient was given.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise MailError(f"{label}: recipient contains control characters.")
    m = _NAME_ADDR.match(text)
    name, addr = (m.group("name").strip().strip('"'), m.group("addr").strip()) if m else ("", text.strip())
    if addr.count("@") != 1:
        raise MailError(f"{label}: {addr!r} is not an email address.")
    local, domain = addr.split("@")
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        raise MailError(f"{label}: the domain of {addr!r} is not valid.") from None
    if not local.isascii():
        raise MailError(f"{label}: {addr!r} has non-ASCII characters before the @, which this server cannot send to.")
    addr = f"{local}@{domain}"
    if not _ADDR_SPEC.match(addr):
        raise MailError(f"{label}: {addr!r} is not a valid email address.")
    return clean_line(name, 200), addr


def parse_recipients(values: list[str] | None, label: str) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out = []
    for value in values or []:
        name, addr = parse_recipient(value, label)
        if addr.lower() in seen:
            continue
        seen.add(addr.lower())
        out.append((name, addr))
    return out


def _addresses(pairs: list[tuple[str, str]]) -> tuple[Address, ...]:
    return tuple(Address(display_name=name, addr_spec=addr) for name, addr in pairs)


def build_message(
    cfg: Config,
    *,
    to: list[tuple[str, str]],
    cc: list[tuple[str, str]],
    bcc: list[tuple[str, str]],
    subject: str,
    body: str,
    attachments: list[Attachment],
    in_reply_to: str = "",
    references: list[str] | None = None,
) -> EmailMessage:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = Address(display_name=cfg.display_name, addr_spec=cfg.email)
    if to:
        msg["To"] = _addresses(to)
    if cc:
        msg["Cc"] = _addresses(cc)
    if bcc:
        msg["Bcc"] = _addresses(bcc)
    msg["Subject"] = " ".join((subject or "").split())
    msg["Date"] = localtime()
    msg["Message-ID"] = make_msgid(domain=cfg.domain)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        trimmed = references if len(references) <= MAX_REFERENCES else references[:1] + references[-(MAX_REFERENCES - 1):]
        msg["References"] = " ".join(trimmed)
    msg.set_content((body or "").replace("\r\n", "\n"), subtype="plain", charset="utf-8")
    for item in attachments:
        maintype, _, subtype = item.ctype.partition("/")
        msg.add_attachment(item.data, maintype=maintype or "application",
                           subtype=subtype or "octet-stream", filename=item.filename)
    return msg


# --------------------------------------------------------------------------- attachments from disk

def check_outgoing_path(cfg: Config, raw: str) -> Path:
    """Resolve a file to attach, refusing anything outside the allowed folders."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise MailError(f"Attachment path {raw!r} must be absolute.")
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise MailError(f"Attachment {raw!r} does not exist or cannot be read.") from None
    if not real.is_file():
        raise MailError(f"Attachment {raw!r} is not a regular file.")
    if any(part.startswith(".") for part in real.parts[1:]):
        raise MailError(f"Attachment {raw!r} is in a hidden location, which is never allowed.")
    roots = []
    for root in cfg.outgoing_roots:
        try:
            roots.append(root.resolve(strict=True))
        except (OSError, RuntimeError):
            continue
    if not any(real.is_relative_to(root) for root in roots):
        allowed = ", ".join(str(r) for r in cfg.outgoing_roots) or "(none configured)"
        raise MailError(
            f"Attachment {raw!r} is outside the folders files may be attached from ({allowed}). "
            "The user can change [attachments] outgoing_roots in the mail-mcp config."
        )
    return real


def load_attachments(cfg: Config, paths: list[str] | None) -> list[Attachment]:
    out = []
    total = 0
    for raw in paths or []:
        real = check_outgoing_path(cfg, raw)
        size = real.stat().st_size
        total += size
        if total > cfg.limits.outgoing_bytes:
            raise MailError(
                f"Attachments exceed the outgoing size limit of {cfg.limits.outgoing_bytes // (1024 * 1024)} MB."
            )
        ctype = mimetypes.guess_type(real.name)[0] or "application/octet-stream"
        out.append(Attachment(real.name, real.read_bytes(), ctype))
    return out


# --------------------------------------------------------------------------- replies and forwards

def reply_subject(original: str) -> str:
    return original if _REPLY_PREFIX.match(original) else f"Re: {original}".strip()


def forward_subject(original: str) -> str:
    return original if _FWD_PREFIX.match(original) else f"Fwd: {original}".strip()


def same_subject(a: str, b: str) -> bool:
    return clean_line(a).casefold() == clean_line(b).casefold()


def threading_headers(original: Message) -> tuple[str, list[str]]:
    """In-Reply-To and References for a reply to ``original`` (RFC 5322 section 3.6.4)."""
    parent = message_id(original)
    if not parent:
        return "", []
    refs = [r for r in reference_ids(original) if r != parent]
    return parent, refs + [parent]


def suggest_recipients(original: Message, own_address: str) -> dict:
    own = own_address.lower()
    sender = addresses(original, "From")
    reply_to = addresses(original, "Reply-To")
    to = addresses(original, "To")
    cc = addresses(original, "Cc")

    def dedupe(pairs, exclude):
        seen = {a.lower() for a in exclude}
        out = []
        for pair in pairs:
            if pair[1].lower() in seen:
                continue
            seen.add(pair[1].lower())
            out.append(pair)
        return out

    from_self = bool(sender) and all(addr.lower() == own for _, addr in sender)
    if from_self and not reply_to:
        # Replying to something you sent continues the conversation with its recipients.
        primary = dedupe(to, [own]) or to
        others = dedupe(cc, [own] + [a for _, a in primary])
    else:
        primary = dedupe(reply_to or sender, [])
        others = dedupe(to + cc, [own] + [a for _, a in primary])
    return {
        "reply": {"to": [format_address(p) for p in primary]},
        "reply_all": {
            "to": [format_address(p) for p in primary],
            "cc": [format_address(p) for p in others],
        },
    }


def _clip(text: str) -> str:
    if len(text) > MAX_QUOTE_CHARS:
        return text[:MAX_QUOTE_CHARS] + "\n[… earlier text shortened …]"
    return text


def quote_block(original: Message, original_text: str) -> str:
    who = ", ".join(format_address(p) for p in addresses(original, "From")) or "the sender"
    when = date_iso(original).replace("T", " ")[:16]
    intro = f"On {when}, {who} wrote:" if when else f"{who} wrote:"
    quoted = "\n".join(">" if not line else f"> {line}" for line in _clip(original_text).split("\n"))
    return f"{intro}\n{quoted}"


def forward_block(original: Message, original_text: str) -> str:
    lines = ["---------- Forwarded message ----------"]
    for label, name in (("From", "From"), ("Date", "Date"), ("Subject", "Subject"), ("To", "To"), ("Cc", "Cc")):
        if name in ("From", "To", "Cc"):
            value = ", ".join(format_address(p) for p in addresses(original, name))
        else:
            value = header(original, name)
        if value:
            lines.append(f"{label}: {value}")
    return "\n".join(lines) + "\n\n" + _clip(original_text)
