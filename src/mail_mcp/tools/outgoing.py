"""Drafting and sending.

``save_draft`` only writes to the Drafts folder. The four tools that put mail on the wire are
``send_email``, ``reply_email``, ``forward_email`` and ``send_draft``; they are the ones the
user sets to require approval. Claude Code's approval prompt shows a tool's inputs and nothing
else, so every send tool takes, as inputs, everything the user needs to judge it: all
recipients, and for an existing message its subject, which the server verifies before sending.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import localtime, make_msgid
from typing import Annotated

from imapclient.exceptions import IMAPClientAbortError, IMAPClientError
from pydantic import BaseModel, Field

from ..actionlog import digest
from ..app import CHANGE, SEND, App, current_action, logged
from ..compose import (
    Attachment,
    build_message,
    forward_block,
    forward_subject,
    load_attachments,
    parse_recipient,
    parse_recipients,
    quote_block,
    reply_subject,
    same_subject,
    suggest_recipients,
    threading_headers,
)
from ..envelope import compose, record
from ..errors import MailError
from ..parse import (
    Part,
    addresses,
    attachment_parts,
    build_tree,
    fetch_part,
    fetch_raw,
    header,
    message_id,
    parse_headers,
    render_body,
)
from ..sanitize import clean_line
from ..smtp_send import deliver
from .common import ANSWERED, DRAFT, FORWARDED, SEEN, fetch_summaries, header_bytes, log_entry, move_uids

PREVIEW_CHARS = 1500
_APPENDUID = re.compile(r"APPENDUID (\d+) (\d+)")
_DRAFT_ONLY_HEADERS = ("X-Mozilla-Draft-Info", "X-Uniform-Type-Identifier", "X-Universally-Unique-Identifier",
                       "X-Identity-Key", "X-Account-Key", "FCC", "X-Mozilla-Status", "X-Mozilla-Status2")

Recipients = Annotated[list[str], Field(description='Addresses, each "a@b.c" or "Name <a@b.c>".')]
OptionalRecipients = Annotated[list[str] | None, Field(description='Addresses, each "a@b.c" or "Name <a@b.c>".')]
Files = Annotated[list[str] | None, Field(description="Absolute paths of files to attach. Only files inside the configured attachment folders are accepted.")]
ExpectedSubject = Annotated[str, Field(description="The subject of the message being answered or forwarded, as read_message showed it. The server checks it and refuses if it does not match, so the wrong message is never used.")]


class MessageRef(BaseModel):
    """Identifies one message."""

    folder: str = Field(description="Folder name as returned by search_messages.")
    uidvalidity: int = Field(description="uidvalidity returned by search_messages for that folder.")
    uid: int = Field(description="The message's uid.")


@dataclass
class Original:
    folder: str
    uidvalidity: int
    uid: int
    headers: Message
    tree: Part
    text: str
    summary: dict


class OutgoingTools:
    def __init__(self, app: App):
        self.app = app

    # ------------------------------------------------------------------ shared pieces

    def _load_original(self, client, folder: str, uidvalidity: int, uid: int) -> Original:
        """Fetch a message to reply to or forward. Leaves its folder selected."""
        session = self.app.session
        session.select(client, folder, uidvalidity, readonly=True)
        response = client.fetch([uid], ["FLAGS", "INTERNALDATE", "BODYSTRUCTURE", "BODY.PEEK[HEADER]"])
        data = response.get(uid)
        if not data:
            raise MailError(f"No message with uid {uid} exists in {folder!r}. Search again.")
        headers = parse_headers(header_bytes(data))
        tree = build_tree(data.get(b"BODYSTRUCTURE"))
        text, _, _ = render_body(client, uid, tree)
        summary = {
            "uid": uid,
            "_message_id": message_id(headers),
            "from": [f"{n} <{a}>" if n else a for n, a in addresses(headers, "From")],
            "subject": header(headers, "Subject"),
            "date": header(headers, "Date"),
        }
        return Original(folder, uidvalidity, uid, headers, tree, text, summary)

    def _check_subject(self, original: Original, expected: str) -> None:
        if not same_subject(header(original.headers, "Subject"), expected):
            raise MailError(
                "expected_subject does not match the subject of the message at that uid, so nothing "
                "was sent. Read the message again and pass its subject exactly."
            )

    def _original_attachments(self, client, original: Original) -> list[Attachment]:
        """The original's real attachments, for forwarding. Its folder must still be selected."""
        budget = self.app.cfg.limits.outgoing_bytes
        out = []
        for part in attachment_parts(original.tree):
            if not part.filename and part.disposition != "attachment":
                continue   # inline images and similar that belong to the HTML body
            budget -= part.decoded_size
            if budget < 0:
                raise MailError("The original's attachments exceed the outgoing size limit; forward without them.")
            data, truncated = fetch_part(client, original.uid, part, part.size + 1)
            if truncated:
                raise MailError("An attachment of the original could not be read in full.")
            out.append(Attachment(part.filename or f"attachment-{part.part_id}", data, part.ctype))
        return out

    def _check_size(self, data: bytes) -> None:
        limit = self.app.cfg.limits.outgoing_bytes
        if len(data) > limit:
            raise MailError(
                f"The message is {len(data) // (1024 * 1024)} MB, over the {limit // (1024 * 1024)} MB outgoing limit."
            )

    def _dispatch(self, client, msg: EmailMessage, recipients: list[str]) -> list[str]:
        """Send ``msg`` and make sure a copy ends up in Sent. Returns result lines."""
        act = current_action()
        cfg = self.app.cfg
        session = self.app.session
        limits = cfg.limits
        if not recipients:
            raise MailError("Not sent: no recipients were given.")
        if len(recipients) > limits.recipients:
            raise MailError(
                f"Not sent: {len(recipients)} recipients exceeds the limit of {limits.recipients} per message."
            )
        sent_so_far = self.app.log.recent_sends()
        if sent_so_far >= limits.sends_per_hour:
            raise MailError(
                f"Not sent: {sent_so_far} messages have gone out in the last hour, which is the limit "
                f"({limits.sends_per_hour}). The user can raise [limits] sends_per_hour."
            )
        # Know where the copy will go before anything is sent, so a send never ends up unrecorded.
        sent_folder = session.special(client).require("sent") if cfg.save_sent == "append" else None
        data = msg.as_bytes()
        self._check_size(data)
        ident = str(msg["Message-ID"] or "").strip()
        names = [clean_line(p.get_filename() or "", 200) for p in msg.iter_attachments()]
        act.detail(message_id=ident, recipients=recipients, subject=clean_line(str(msg["Subject"] or "")),
                   bytes=len(data), body_sha256=digest(data), attachments=names)

        refused = deliver(cfg, self.app.password(), msg, recipients)
        act.detail(sent=True, refused=refused)
        accepted = len(recipients) - len(refused)
        lines = [f"SENT. The server accepted the message for {accepted} of {len(recipients)} recipient(s). Message-ID: {ident}"]
        if refused:
            lines.append("Refused recipients: " + "; ".join(f"{a} ({why})" for a, why in refused.items()))

        if sent_folder is None:
            lines.append("No copy was saved here: the config says the server saves sent mail itself.")
            act.detail(sent_copy="server")
            return lines
        try:
            session.select(client, sent_folder, readonly=True)
            if ident and client.search(["HEADER", "Message-ID", ident]):
                lines.append(f"The server had already saved a copy in {sent_folder!r}.")
                act.detail(sent_copy="already-present")
            else:
                client.append(sent_folder, data, flags=[SEEN], msg_time=datetime.now().astimezone())
                lines.append(f"A copy was saved to {sent_folder!r}.")
                act.detail(sent_copy="appended")
        except (MailError, IMAPClientError, OSError) as exc:
            if isinstance(exc, (IMAPClientAbortError, OSError)):
                session.reset()
            act.detail(sent_copy="failed")
            lines.append(
                "WARNING: the message WAS sent, but saving the copy to the Sent folder failed. "
                "Do not send it again. Tell the user the Sent folder has no copy."
            )
        return lines

    def _mark(self, client, original: Original, flag: bytes) -> None:
        """Best effort: note on the original that it was answered or forwarded."""
        try:
            self.app.session.select(client, original.folder, original.uidvalidity, readonly=False)
            client.add_flags([original.uid], [flag], silent=True)
        except (MailError, IMAPClientError, OSError):
            pass

    @staticmethod
    def _preview(msg: EmailMessage, body: str) -> str:
        meta = {
            "to": [str(a) for a in (msg["To"].addresses if msg["To"] else ())],
            "cc": [str(a) for a in (msg["Cc"].addresses if msg["Cc"] else ())],
            "bcc": [str(a) for a in (msg["Bcc"].addresses if msg["Bcc"] else ())],
            "subject": str(msg["Subject"] or ""),
            "attachments": [p.get_filename() or "" for p in msg.iter_attachments()],
        }
        shown = body if len(body) <= PREVIEW_CHARS else body[:PREVIEW_CHARS] + f"\n[… {len(body) - PREVIEW_CHARS} more characters]"
        return record({k: v for k, v in meta.items() if v}) + "\n--- body ---\n" + shown

    # ------------------------------------------------------------------ drafts

    @logged(CHANGE)
    def save_draft(
        self,
        subject: Annotated[str, Field(description="Subject. Leave empty when replying or forwarding to have it derived.")] = "",
        body: Annotated[str, Field(description="Plain-text body.")] = "",
        to: OptionalRecipients = None,
        cc: OptionalRecipients = None,
        bcc: OptionalRecipients = None,
        attachments: Files = None,
        reply_to: Annotated[MessageRef | None, Field(description="Make this draft a reply to that message (threading headers and quoted text are added).")] = None,
        forward_of: Annotated[MessageRef | None, Field(description="Make this draft a forward of that message (its text and attachments are included).")] = None,
        replaces: Annotated[MessageRef | None, Field(description="An existing draft that this one supersedes; the old one is moved to Trash.")] = None,
    ) -> str:
        """Save a draft in the Drafts folder. Nothing is sent. Use reply_to or forward_of to draft
        a reply or a forward, and replaces to revise an earlier draft."""
        if reply_to and forward_of:
            raise MailError("Give reply_to or forward_of, not both.")
        act = current_action()
        cfg = self.app.cfg
        session = self.app.session
        to_pairs = parse_recipients(to, "to")
        cc_pairs = parse_recipients(cc, "cc")
        bcc_pairs = parse_recipients(bcc, "bcc")
        files = load_attachments(cfg, attachments)
        with session.use() as client:
            drafts = session.special(client).require("drafts")
            if replaces and replaces.folder != drafts:
                raise MailError(f"replaces must point at a message in the Drafts folder ({drafts!r}).")
            text, in_reply_to, references = body, "", []
            if reply_to:
                original = self._load_original(client, reply_to.folder, reply_to.uidvalidity, reply_to.uid)
                in_reply_to, references = threading_headers(original.headers)
                subject = subject or reply_subject(header(original.headers, "Subject"))
                if not to_pairs:
                    suggestion = suggest_recipients(original.headers, cfg.email)["reply"]["to"]
                    to_pairs = parse_recipients(suggestion, "to")
                text = body.rstrip() + "\n\n" + quote_block(original.headers, original.text)
                act.detail(in_reply_to=log_entry(original.summary))
            elif forward_of:
                original = self._load_original(client, forward_of.folder, forward_of.uidvalidity, forward_of.uid)
                subject = subject or forward_subject(header(original.headers, "Subject"))
                text = body.rstrip() + "\n\n" + forward_block(original.headers, original.text)
                files = files + self._original_attachments(client, original)
                act.detail(forward_of=log_entry(original.summary))

            msg = build_message(cfg, to=to_pairs, cc=cc_pairs, bcc=bcc_pairs, subject=subject, body=text,
                                attachments=files, in_reply_to=in_reply_to, references=references)
            data = msg.as_bytes()
            self._check_size(data)
            session.clear_code(client, "APPENDUID")
            response = client.append(drafts, data, flags=[DRAFT, SEEN], msg_time=datetime.now().astimezone())
            code = session.pop_code(client, "APPENDUID")
            found = _APPENDUID.search(f"APPENDUID {code}" if code else str(response))
            # The uid comes from the server's APPENDUID reply, but the uidvalidity is read back
            # from the folder itself: it is what later calls will be checked against.
            info = session.select(client, drafts, readonly=True)
            validity = info["uidvalidity"]
            uid = int(found.group(2)) if found else None
            if uid is None or not client.search(["UID", uid, "HEADER", "Message-ID", str(msg["Message-ID"])]):
                hits = client.search(["HEADER", "Message-ID", str(msg["Message-ID"])])
                uid = max(hits) if hits else None
            act.detail(drafts_folder=drafts, uidvalidity=validity, uid=uid, message_id=str(msg["Message-ID"]),
                       recipients=[a for _, a in to_pairs + cc_pairs + bcc_pairs],
                       subject=clean_line(str(msg["Subject"] or "")),
                       attachments=[f.filename for f in files])

            replaced_note = ""
            if replaces:
                cap = cfg.limits.bulk_uids
                session.select(client, drafts, replaces.uidvalidity, readonly=False)
                old = fetch_summaries(client, [replaces.uid], structure=False)
                if replaces.uid in old and replaces.uid != uid:
                    trash = session.special(client).require("trash")
                    move_uids(session, client, [replaces.uid][:cap], trash)
                    act.detail(replaced_draft_moved_to_trash=replaces.uid)
                    replaced_note = f"The earlier draft (uid {replaces.uid}) was moved to Trash."
                else:
                    replaced_note = f"The earlier draft (uid {replaces.uid}) was not found, so nothing was removed."

        where = f"uidvalidity {validity}, uid {uid}" if uid else "uid unknown; search the Drafts folder"
        trusted = [f"Draft saved in {drafts!r} ({where}). NOT SENT.", replaced_note]
        return compose(trusted, self._preview(msg, text))

    # ------------------------------------------------------------------ send

    @logged(SEND)
    def send_email(
        self,
        to: Recipients,
        subject: Annotated[str, Field(description="Subject line.")],
        body: Annotated[str, Field(description="Plain-text body.")],
        cc: OptionalRecipients = None,
        bcc: OptionalRecipients = None,
        attachments: Files = None,
    ) -> str:
        """Send a new email from the user's address. This really sends mail."""
        cfg = self.app.cfg
        to_pairs, cc_pairs, bcc_pairs = (parse_recipients(v, k) for k, v in (("to", to), ("cc", cc), ("bcc", bcc)))
        msg = build_message(cfg, to=to_pairs, cc=cc_pairs, bcc=bcc_pairs, subject=subject, body=body,
                            attachments=load_attachments(cfg, attachments))
        with self.app.session.use() as client:
            lines = self._dispatch(client, msg, [a for _, a in to_pairs + cc_pairs + bcc_pairs])
        return "\n".join(lines)

    @logged(SEND)
    def reply_email(
        self,
        folder: Annotated[str, Field(description="Folder of the message being answered.")],
        uidvalidity: Annotated[int, Field(description="uidvalidity of that folder from search_messages.")],
        uid: Annotated[int, Field(description="uid of the message being answered.")],
        expected_subject: ExpectedSubject,
        to: Annotated[list[str], Field(description='Who the reply goes to. For a reply use suggested_recipients.reply.to from read_message; for reply-all use suggested_recipients.reply_all.to.')],
        body: Annotated[str, Field(description="Plain-text reply. The quoted original is added underneath.")],
        cc: Annotated[list[str] | None, Field(description="Cc recipients. For reply-all use suggested_recipients.reply_all.cc from read_message.")] = None,
        bcc: OptionalRecipients = None,
        quote_original: Annotated[bool, Field(description="Include the original message as quoted text.")] = True,
        attachments: Files = None,
    ) -> str:
        """Reply to a message, keeping it in the same conversation thread. Recipients are always
        given explicitly: pass the reply or reply-all set that read_message suggested. This really
        sends mail."""
        cfg = self.app.cfg
        act = current_action()
        to_pairs, cc_pairs, bcc_pairs = (parse_recipients(v, k) for k, v in (("to", to), ("cc", cc), ("bcc", bcc)))
        files = load_attachments(cfg, attachments)
        with self.app.session.use() as client:
            original = self._load_original(client, folder, uidvalidity, uid)
            self._check_subject(original, expected_subject)
            act.detail(in_reply_to=log_entry(original.summary))
            in_reply_to, references = threading_headers(original.headers)
            text = body
            if quote_original:
                text = body.rstrip() + "\n\n" + quote_block(original.headers, original.text)
            msg = build_message(cfg, to=to_pairs, cc=cc_pairs, bcc=bcc_pairs,
                                subject=reply_subject(header(original.headers, "Subject")), body=text,
                                attachments=files, in_reply_to=in_reply_to, references=references)
            recipients = [a for _, a in to_pairs + cc_pairs + bcc_pairs]
            known = {
                addr.lower()
                for name in ("From", "Reply-To", "To", "Cc")
                for _, addr in addresses(original.headers, name)
            }
            outside = [a for a in recipients if a.lower() not in known]
            # Nothing after this line may raise: an error reported after a successful send
            # would invite a retry, and a retry would send the message twice.
            lines = self._dispatch(client, msg, recipients)
            self._mark(client, original, ANSWERED)
        if outside:
            lines.append("Recipients who were not on the original message: " + ", ".join(outside))
        if not in_reply_to:
            lines.append("The original had no Message-ID, so mail clients may not thread this reply with it.")
        return "\n".join(lines)

    @logged(SEND)
    def forward_email(
        self,
        folder: Annotated[str, Field(description="Folder of the message being forwarded.")],
        uidvalidity: Annotated[int, Field(description="uidvalidity of that folder from search_messages.")],
        uid: Annotated[int, Field(description="uid of the message being forwarded.")],
        expected_subject: ExpectedSubject,
        to: Recipients,
        body: Annotated[str, Field(description="A note placed above the forwarded message. May be empty.")] = "",
        cc: OptionalRecipients = None,
        bcc: OptionalRecipients = None,
        include_attachments: Annotated[bool, Field(description="Also forward the original's attachments.")] = True,
    ) -> str:
        """Forward a message, with its text and (by default) its attachments, to new recipients.
        This really sends mail, and it sends the content of an existing message to someone else."""
        cfg = self.app.cfg
        act = current_action()
        to_pairs, cc_pairs, bcc_pairs = (parse_recipients(v, k) for k, v in (("to", to), ("cc", cc), ("bcc", bcc)))
        with self.app.session.use() as client:
            original = self._load_original(client, folder, uidvalidity, uid)
            self._check_subject(original, expected_subject)
            act.detail(forward_of=log_entry(original.summary))
            files = self._original_attachments(client, original) if include_attachments else []
            text = body.rstrip() + "\n\n" + forward_block(original.headers, original.text)
            msg = build_message(cfg, to=to_pairs, cc=cc_pairs, bcc=bcc_pairs,
                                subject=forward_subject(header(original.headers, "Subject")),
                                body=text.lstrip("\n"), attachments=files)
            lines = self._dispatch(client, msg, [a for _, a in to_pairs + cc_pairs + bcc_pairs])
            self._mark(client, original, FORWARDED)
        if files:
            lines.append(f"{len(files)} attachment(s) from the original were included.")
        return "\n".join(lines)

    @logged(SEND)
    def send_draft(
        self,
        uidvalidity: Annotated[int, Field(description="uidvalidity of the Drafts folder from search_messages.")],
        uid: Annotated[int, Field(description="uid of the draft in the Drafts folder.")],
        expected_recipients: Annotated[list[str], Field(description="Every To, Cc and Bcc address of the draft. The server refuses to send unless these are exactly the draft's recipients.")],
        expected_subject: Annotated[str, Field(description="The draft's subject. The server refuses to send if it differs.")],
        expected_attachments: Annotated[list[str] | None, Field(description="Filenames of every attachment on the draft. The server refuses to send if they differ.")] = None,
    ) -> str:
        """Send a draft from the Drafts folder exactly as it is stored. The recipients, subject and
        attachment names must be passed back and are verified, so what is approved is what is
        sent. Afterwards the draft is moved to Trash and a copy is kept in Sent. This really sends mail."""
        cfg = self.app.cfg
        act = current_action()
        session = self.app.session
        with session.use() as client:
            drafts = session.special(client).require("drafts")
            trash = session.special(client).require("trash")
            session.select(client, drafts, uidvalidity, readonly=True)
            summary = fetch_summaries(client, [uid], structure=False).get(uid)
            if summary is None:
                raise MailError(f"No draft with uid {uid} exists in {drafts!r}. Search the Drafts folder again.")
            raw = fetch_raw(client, uid)
            self._check_size(raw)
            try:
                msg = BytesParser(policy=policy.SMTP).parsebytes(raw)
            except Exception:
                raise MailError("The draft could not be parsed, so it was not sent.") from None
            act.detail(draft=log_entry(summary))

            pairs = addresses(msg, "To") + addresses(msg, "Cc") + addresses(msg, "Bcc")
            actual = {addr.lower() for _, addr in pairs}
            wanted = {parse_recipient(item, "expected_recipients")[1].lower() for item in expected_recipients}
            if not actual:
                raise MailError("Not sent: the draft has no recipients.")
            if actual != wanted:
                raise MailError(
                    "Not sent: expected_recipients is not exactly the draft's To, Cc and Bcc addresses. "
                    "Read the draft again and pass every recipient."
                )
            if not same_subject(header(msg, "Subject"), expected_subject):
                raise MailError("Not sent: expected_subject does not match the draft's subject. Read the draft again.")
            names = sorted(clean_line(p.get_filename() or "", 200) for p in msg.iter_attachments())
            if names != sorted(clean_line(n, 200) for n in (expected_attachments or [])):
                raise MailError(
                    f"Not sent: the draft has {len(names)} attachment(s) and expected_attachments does not "
                    "list exactly their filenames. Read the draft again and pass them."
                )
            for _, addr in pairs:
                parse_recipient(addr, "draft recipient")

            # The draft goes out as stored, except for the headers a mail client sets at send time.
            for name in ("From", "Date", "Sender", *_DRAFT_ONLY_HEADERS):
                del msg[name]
            msg["From"] = Address(display_name=cfg.display_name, addr_spec=cfg.email)
            msg["Date"] = localtime()
            if not message_id(msg):
                del msg["Message-ID"]
                msg["Message-ID"] = make_msgid(domain=cfg.domain)
            try:
                msg.as_bytes()
            except Exception:
                raise MailError("The draft could not be prepared for sending, so it was not sent.") from None

            lines = self._dispatch(client, msg, sorted(actual))
            try:
                session.select(client, drafts, uidvalidity, readonly=False)
                move_uids(session, client, [uid], trash)
                act.detail(draft_moved_to_trash=uid)
                lines.append(f"The draft was moved to {trash!r}.")
            except (MailError, IMAPClientError, OSError):
                lines.append("The draft could not be moved to Trash; it is still in Drafts. It has been sent: do not send it again.")
            parent = (header(msg, "In-Reply-To", 1000) or "").strip()
            if parent:
                try:
                    inbox = next((f.name for f in session.folders(client) if f.is_inbox), "INBOX")
                    session.select(client, inbox, readonly=False)
                    hits = client.search(["HEADER", "Message-ID", parent])
                    if hits:
                        client.add_flags(hits[:5], [ANSWERED], silent=True)
                except (MailError, IMAPClientError, OSError):
                    pass
        return "\n".join(lines)
