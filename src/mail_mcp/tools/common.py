"""Helpers shared by the tool groups."""

from datetime import datetime, timezone

from imapclient import IMAPClient

from ..errors import MailError
from ..imap_session import MailSession, parse_uid_set
from ..parse import (
    SUMMARY_HEADERS,
    address_list,
    attachment_parts,
    build_tree,
    date_iso,
    header,
    message_id,
    parse_headers,
    reference_ids,
)

SEEN, FLAGGED, ANSWERED, DELETED, DRAFT = b"\\Seen", b"\\Flagged", b"\\Answered", b"\\Deleted", b"\\Draft"
FORWARDED = b"$Forwarded"
_FLAG_LABELS = {
    SEEN.lower(): "read", FLAGGED.lower(): "flagged", ANSWERED.lower(): "answered",
    DRAFT.lower(): "draft", DELETED.lower(): "deleted", FORWARDED.lower(): "forwarded",
}
MAX_LISTED_RECIPIENTS = 5
FETCH_CHUNK = 200


def flag_labels(flags) -> list[str]:
    out = []
    for flag in flags or ():
        key = flag.lower() if isinstance(flag, bytes) else str(flag).encode().lower()
        if key in _FLAG_LABELS:
            out.append(_FLAG_LABELS[key])
    return out


def header_bytes(data: dict) -> bytes:
    for key, value in data.items():
        if isinstance(key, bytes) and key.upper().startswith(b"BODY[HEADER"):
            return value or b""
    return b""


def _short(items: list[str]) -> list[str]:
    if len(items) <= MAX_LISTED_RECIPIENTS:
        return items
    return items[:MAX_LISTED_RECIPIENTS] + [f"(+{len(items) - MAX_LISTED_RECIPIENTS} more)"]


def _timestamp(parsed, internal) -> float:
    """A sortable time for a message: its Date header, else when the server received it."""
    iso = date_iso(parsed)
    if iso:
        try:
            moment = datetime.fromisoformat(iso)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return moment.timestamp()
        except ValueError:
            pass
    if isinstance(internal, datetime):
        return internal.timestamp()
    return 0.0


def summarise(uid: int, data: dict) -> dict:
    """A compact description of one fetched message. Text fields are email-derived."""
    parsed = parse_headers(header_bytes(data))
    internal = data.get(b"INTERNALDATE")
    summary = {
        "uid": uid,
        "date": date_iso(parsed) or (internal.isoformat() if isinstance(internal, datetime) else ""),
        "from": address_list(parsed, "From"),
        "to": _short(address_list(parsed, "To")),
        "subject": header(parsed, "Subject"),
        "flags": flag_labels(data.get(b"FLAGS")),
    }
    cc = address_list(parsed, "Cc")
    if cc:
        summary["cc"] = _short(cc)
    if b"RFC822.SIZE" in data:
        summary["size_bytes"] = int(data[b"RFC822.SIZE"])
    if data.get(b"BODYSTRUCTURE") is not None:
        try:
            summary["attachments"] = len(attachment_parts(build_tree(data[b"BODYSTRUCTURE"])))
        except Exception:
            summary["attachments"] = None
    # Private fields (leading underscore) are used by callers and stripped before output.
    summary["_message_id"] = message_id(parsed)
    summary["_references"] = reference_ids(parsed)
    summary["_time"] = _timestamp(parsed, internal)
    return summary


def public(summary: dict) -> dict:
    return {k: v for k, v in summary.items() if not k.startswith("_")}


def fetch_summaries(client: IMAPClient, uids: list[int], structure: bool = True) -> dict[int, dict]:
    items = ["FLAGS", "INTERNALDATE", "RFC822.SIZE", SUMMARY_HEADERS]
    if structure:
        items.append("BODYSTRUCTURE")
    out: dict[int, dict] = {}
    for start in range(0, len(uids), FETCH_CHUNK):
        chunk = uids[start:start + FETCH_CHUNK]
        for uid, data in client.fetch(chunk, items).items():
            out[uid] = summarise(uid, data)
    return out


def check_uids(uids: list[int], cap: int) -> list[int]:
    if not uids:
        raise MailError("No UIDs were given.")
    unique = list(dict.fromkeys(uids))
    if any((not isinstance(u, int)) or isinstance(u, bool) or u < 1 for u in unique):
        raise MailError("UIDs must be positive integers taken from search_messages.")
    if len(unique) > cap:
        raise MailError(
            f"{len(unique)} messages were named but one call may act on at most {cap}. "
            "Split the work into smaller calls, and confirm with the user before working through a large set."
        )
    return unique


def preflight(session: MailSession, client: IMAPClient, folder: str, uidvalidity: int,
              uids: list[int], cap: int, readonly: bool = False) -> tuple[dict[int, dict], list[int]]:
    """Open the folder, verify UIDVALIDITY, and find out which of the UIDs really exist.

    IMAP reports success for commands naming UIDs that are gone, so existence is checked
    first and the caller is told exactly which messages were, and were not, acted on.
    """
    wanted = check_uids(uids, cap)
    session.select(client, folder, uidvalidity, readonly=readonly)
    found = fetch_summaries(client, wanted, structure=False)
    missing = [u for u in wanted if u not in found]
    if not found:
        raise MailError(
            f"None of the given UIDs exist in {folder!r} any more (they may have been moved or "
            "deleted by another mail client). Nothing was changed. Search again."
        )
    return found, missing


def move_uids(session: MailSession, client: IMAPClient, uids: list[int], destination: str
              ) -> tuple[int | None, dict[int, int]]:
    """Move messages out of the selected folder. Returns (destination uidvalidity, old uid -> new uid).

    Uses MOVE when the server has it. Otherwise it copies, flags the originals deleted and
    expunges exactly those UIDs (UIDPLUS). A bare EXPUNGE is never sent: it would also
    destroy messages that some other mail client had flagged for deletion.
    """
    if not session.has("MOVE") and not session.has("UIDPLUS"):
        raise MailError(
            "This mail server supports neither MOVE nor UIDPLUS, so messages cannot be moved "
            "without risking other messages. Nothing was changed."
        )
    session.clear_code(client, "COPYUID")
    if session.has("MOVE"):
        client.move(uids, destination)
    else:
        client.copy(uids, destination)
        client.add_flags(uids, [DELETED], silent=True)
        client.uid_expunge(uids)
    code = session.pop_code(client, "COPYUID")
    if not code:
        return None, {}
    try:
        _, source, target = code.split()[:3]
        mapping = dict(zip(parse_uid_set(source), parse_uid_set(target)))
        # The destination's uidvalidity is read from the folder itself rather than taken from
        # the reply: it is the value later calls will be checked against.
        status = client.folder_status(destination, ["UIDVALIDITY"])
        return int(status[b"UIDVALIDITY"]), mapping
    except (ValueError, IndexError, KeyError):
        return None, {}


def log_entry(summary: dict) -> dict:
    """What the action log keeps about one affected message."""
    return {
        "uid": summary["uid"],
        "message_id": summary.get("_message_id", ""),
        "from": summary.get("from", []),
        "subject": summary.get("subject", ""),
        "date": summary.get("date", ""),
    }


def clamp(value: int | None, default: int, maximum: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MailError(f"{label} must be a positive integer.")
    return min(value, maximum)
