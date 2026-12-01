"""Flags, moves, deletes, folders and saved attachments against the local Dovecot container."""

import os

import pytest

from mail_mcp.config import Limits
from mail_mcp.errors import MailError
from tests.conftest import eml
from tests.helpers import fenced, log_lines, parsed, records, trusted


def _inbox(mailbox):
    return {"folder": "INBOX", "uidvalidity": mailbox.validity("INBOX")}


# ------------------------------------------------------------------ flags

def test_set_flags_read_and_flagged(mailbox, tools):
    a = mailbox.seed("INBOX", eml(subject="a"))
    b = mailbox.seed("INBOX", eml(subject="b"))
    result = tools.organize.set_flags(**_inbox(mailbox), uids=[a, b], seen=True, flagged=True)
    assert "Marked 2 message(s)" in trusted(result) and "read and flagged" in trusted(result)
    assert {b"\\Seen", b"\\Flagged"} <= mailbox.flags("INBOX", a)
    tools.organize.set_flags(**_inbox(mailbox), uids=[a], seen=False)
    assert b"\\Seen" not in mailbox.flags("INBOX", a) and b"\\Flagged" in mailbox.flags("INBOX", a)
    assert b"\\Seen" in mailbox.flags("INBOX", b)
    tools.organize.set_flags(**_inbox(mailbox), uids=[a], flagged=False)
    assert b"\\Flagged" not in mailbox.flags("INBOX", a)


def test_set_flags_reports_missing_uids(mailbox, tools):
    a = mailbox.seed("INBOX", eml(subject="here"))
    result = tools.organize.set_flags(**_inbox(mailbox), uids=[a, 4242], seen=True)
    assert "Marked 1 message(s)" in trusted(result)
    assert "Not found, so not changed: uids [4242]" in trusted(result)


def test_set_flags_all_missing_changes_nothing(mailbox, tools):
    mailbox.seed("INBOX", eml())
    with pytest.raises(MailError, match="None of the given UIDs exist"):
        tools.organize.set_flags(**_inbox(mailbox), uids=[777, 778], seen=True)


def test_set_flags_needs_something_to_do(mailbox, tools):
    a = mailbox.seed("INBOX", eml())
    with pytest.raises(MailError, match="nothing was requested"):
        tools.organize.set_flags(**_inbox(mailbox), uids=[a])


def test_changes_refuse_a_stale_uidvalidity(mailbox, tools):
    a = mailbox.seed("INBOX", eml())
    stale = mailbox.validity("INBOX") - 1
    for call in (
        lambda: tools.organize.set_flags(folder="INBOX", uidvalidity=stale, uids=[a], seen=True),
        lambda: tools.organize.move_messages(folder="INBOX", uidvalidity=stale, uids=[a], destination="Archive"),
        lambda: tools.organize.delete_messages(folder="INBOX", uidvalidity=stale, uids=[a]),
    ):
        with pytest.raises(MailError, match="UIDVALIDITY mismatch"):
            call()
    assert mailbox.uids("INBOX") == [a] and mailbox.flags("INBOX", a) == set()
    assert mailbox.uids("Trash") == [] and mailbox.uids("Archive") == []


def test_recreated_folder_is_not_mistaken_for_the_old_one(mailbox, tools):
    """Delete and recreate a folder: same name, same uid, different message. The old reference must fail."""
    admin = mailbox.admin()
    admin.create_folder("Work")
    old_uid = mailbox.seed("Work", eml(subject="original"))
    old_validity = mailbox.validity("Work")
    admin.select_folder("INBOX")
    admin.delete_folder("Work")
    admin.create_folder("Work")
    new_uid = mailbox.seed("Work", eml(subject="impostor"))
    assert new_uid == old_uid
    if mailbox.validity("Work") == old_validity:
        pytest.skip("this server reused the UIDVALIDITY")
    with pytest.raises(MailError, match="UIDVALIDITY mismatch"):
        tools.organize.delete_messages(folder="Work", uidvalidity=old_validity, uids=[old_uid])
    assert mailbox.uids("Work") == [new_uid]


def test_bulk_cap(mailbox, tools, app, monkeypatch):
    uids = [mailbox.seed("INBOX", eml(subject=f"m{i}")) for i in range(4)]
    monkeypatch.setattr(app, "_cfg", _with_limits(mailbox.cfg, bulk_uids=3))
    with pytest.raises(MailError, match="at most 3"):
        tools.organize.delete_messages(**_inbox(mailbox), uids=uids)
    assert mailbox.uids("INBOX") == uids and mailbox.uids("Trash") == []
    tools.organize.delete_messages(**_inbox(mailbox), uids=uids[:3])
    assert mailbox.uids("INBOX") == uids[3:]


def _with_limits(cfg, **changes):
    from dataclasses import replace

    return replace(cfg, limits=replace(cfg.limits, **changes))


# ------------------------------------------------------------------ move and delete

def test_move_returns_new_uids_that_point_at_the_same_messages(mailbox, tools):
    mailbox.seed("Archive", eml(subject="already there"))
    a = mailbox.seed("INBOX", eml(subject="first", message_id="<mv1@example.test>"))
    b = mailbox.seed("INBOX", eml(subject="second", message_id="<mv2@example.test>"))
    keep = mailbox.seed("INBOX", eml(subject="stays"))
    result = tools.organize.move_messages(**_inbox(mailbox), uids=[b, a], destination="Archive")
    head = trusted(result)
    assert "Moved 2 message(s) from 'INBOX' to 'Archive'" in head
    assert f"uidvalidity {mailbox.validity('Archive')}" in head
    mapping = dict(pair.split("->") for pair in head.split("new uids are: ")[1].split(".")[0].split(", "))
    assert parsed(mailbox.raw("Archive", int(mapping[str(a)])))["Message-ID"] == "<mv1@example.test>"
    assert parsed(mailbox.raw("Archive", int(mapping[str(b)])))["Message-ID"] == "<mv2@example.test>"
    assert mailbox.uids("INBOX") == [keep]
    assert {r["subject"] for r in records(result)} == {"first", "second"}


def test_move_requires_an_existing_destination(mailbox, tools):
    a = mailbox.seed("INBOX", eml())
    with pytest.raises(MailError, match="does not exist"):
        tools.organize.move_messages(**_inbox(mailbox), uids=[a], destination="Nowhere")
    with pytest.raises(MailError, match="already in"):
        tools.organize.move_messages(**_inbox(mailbox), uids=[a], destination="INBOX")
    assert mailbox.uids("INBOX") == [a]


def test_delete_moves_to_trash_and_is_recoverable(mailbox, tools):
    raw = eml(subject="to delete", message_id="<del1@example.test>")
    a = mailbox.seed("INBOX", raw)
    result = tools.organize.delete_messages(**_inbox(mailbox), uids=[a])
    assert "Moved to Trash: 1 message(s)" in trusted(result)
    assert mailbox.uids("INBOX") == []
    trashed = mailbox.uids("Trash")
    assert len(trashed) == 1
    assert parsed(mailbox.raw("Trash", trashed[0]))["Message-ID"] == "<del1@example.test>"
    # ...and can be put back with an ordinary move.
    tools.organize.move_messages(folder="Trash", uidvalidity=mailbox.validity("Trash"), uids=trashed, destination="INBOX")
    assert len(mailbox.uids("INBOX")) == 1 and mailbox.uids("Trash") == []


def test_deleting_from_trash_is_refused(mailbox, tools):
    a = mailbox.seed("Trash", eml(subject="already trashed"))
    with pytest.raises(MailError, match="already in Trash"):
        tools.organize.delete_messages(folder="Trash", uidvalidity=mailbox.validity("Trash"), uids=[a])
    assert mailbox.uids("Trash") == [a]


@pytest.mark.parametrize("capabilities", ["with MOVE", "UIDPLUS only"])
def test_messages_flagged_deleted_by_another_client_survive(mailbox, tools, app, capabilities):
    """Another mail client flagged a message \\Deleted without expunging. Our move must not purge it."""
    victim = mailbox.seed("INBOX", eml(subject="flagged deleted elsewhere"), flags=[b"\\Deleted"])
    a = mailbox.seed("INBOX", eml(subject="to move"))
    if capabilities == "UIDPLUS only":
        with app.session.use():
            pass
        app.session._caps = app.session._caps - {"MOVE"}
    tools.organize.delete_messages(**_inbox(mailbox), uids=[a])
    assert mailbox.uids("INBOX") == [victim]
    assert len(mailbox.uids("Trash")) == 1


def test_move_is_refused_without_move_or_uidplus(mailbox, tools, app):
    a = mailbox.seed("INBOX", eml())
    with app.session.use():
        pass
    app.session._caps = app.session._caps - {"MOVE", "UIDPLUS"}
    with pytest.raises(MailError, match="neither MOVE nor UIDPLUS"):
        tools.organize.delete_messages(**_inbox(mailbox), uids=[a])
    assert mailbox.uids("INBOX") == [a] and mailbox.uids("Trash") == []


def test_message_gone_between_search_and_action(mailbox, tools):
    a = mailbox.seed("INBOX", eml(subject="moved by phone"))
    b = mailbox.seed("INBOX", eml(subject="still here"))
    validity = mailbox.validity("INBOX")
    admin = mailbox.admin()
    admin.select_folder("INBOX")
    admin.move([a], "Archive")
    result = tools.organize.delete_messages(folder="INBOX", uidvalidity=validity, uids=[a, b])
    assert "1 message(s)" in trusted(result) and f"Not found, so not moved: uids [{a}]" in trusted(result)
    assert len(mailbox.uids("Archive")) == 1 and len(mailbox.uids("Trash")) == 1


# ------------------------------------------------------------------ folders

def test_create_rename_delete_folder(mailbox, tools):
    assert "Created folder 'Clients/Zoë ☀'" in tools.organize.create_folder(name="Clients/Zoë ☀")
    assert "Clients/Zoë ☀" in mailbox.folders()
    tools.organize.rename_folder(name="Clients/Zoë ☀", new_name="Clients/Zoë 2027")
    assert "Clients/Zoë 2027" in mailbox.folders() and "Clients/Zoë ☀" not in mailbox.folders()
    assert "Deleted the empty folder" in tools.organize.delete_folder(name="Clients/Zoë 2027")
    assert "Clients/Zoë 2027" not in mailbox.folders()


def test_create_folder_rejects_duplicates_and_bad_names(mailbox, tools):
    tools.organize.create_folder(name="Dup")
    for bad, why in [("Dup", "already exists"), ("inbox", "already exists"), (" padded", "leading or trailing"),
                     ("", "non-empty"), ("zero​width", "invisible"), ("x" * 300, "too long")]:
        with pytest.raises(MailError, match=why):
            tools.organize.create_folder(name=bad)


def test_delete_folder_refuses_when_it_holds_messages(mailbox, tools):
    tools.organize.create_folder(name="Keep")
    uid = mailbox.seed("Keep", eml(subject="precious"))
    with pytest.raises(MailError, match="still holds 1 message"):
        tools.organize.delete_folder(name="Keep")
    assert "Keep" in mailbox.folders() and mailbox.uids("Keep") == [uid]


def test_delete_folder_refuses_when_it_has_subfolders(mailbox, tools):
    tools.organize.create_folder(name="Parent/Child")
    with pytest.raises(MailError, match="has subfolders"):
        tools.organize.delete_folder(name="Parent")
    assert "Parent/Child" in mailbox.folders()


@pytest.mark.parametrize("name", ["INBOX", "Sent", "Drafts", "Trash", "Junk", "Archive"])
def test_special_folders_cannot_be_renamed_or_deleted(mailbox, tools, name):
    with pytest.raises(MailError, match="cannot be renamed or deleted"):
        tools.organize.delete_folder(name=name)
    with pytest.raises(MailError, match="cannot be renamed or deleted"):
        tools.organize.rename_folder(name=name, new_name="Renamed")
    assert name in mailbox.folders()


def test_rename_refuses_to_overwrite(mailbox, tools):
    tools.organize.create_folder(name="One")
    tools.organize.create_folder(name="Two")
    with pytest.raises(MailError, match="already exists"):
        tools.organize.rename_folder(name="One", new_name="Two")
    with pytest.raises(MailError, match="does not exist"):
        tools.organize.rename_folder(name="Ghost", new_name="Three")


# ------------------------------------------------------------------ saving attachments

def _part_ids(tools, mailbox, uid):
    listing = tools.read.read_message(**_inbox(mailbox), uid=uid)
    return [a["part_id"] for r in records(listing) if "attachments" in r for a in r["attachments"]]


def test_save_attachment_writes_a_private_file(mailbox, tools):
    payload = os.urandom(5000)
    uid = mailbox.seed("INBOX", eml(attachments=[("report final.pdf", payload, "application/pdf")]))
    (part,) = _part_ids(tools, mailbox, uid)
    first = records(tools.organize.save_attachment(**_inbox(mailbox), uid=uid, part_id=part))[0]
    path = first["saved_to"]
    assert path == str(mailbox.cfg.download_dir / "report final.pdf")
    assert open(path, "rb").read() == payload
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    second = records(tools.organize.save_attachment(**_inbox(mailbox), uid=uid, part_id=part))[0]
    assert second["saved_to"] == str(mailbox.cfg.download_dir / "report final-1.pdf")   # never overwrites
    assert open(path, "rb").read() == payload


@pytest.mark.parametrize("evil", ["../../escape.sh", "/etc/cron.d/job", ".bashrc", "a\x07b.txt", "..", "sub/dir/x.txt"])
def test_saved_attachment_cannot_leave_the_download_folder(mailbox, tools, evil):
    raw = eml(attachments=[("placeholder.bin", b"data", "application/octet-stream")])
    raw = raw.replace(b'filename="placeholder.bin"', b'filename="' + evil.encode() + b'"')
    uid = mailbox.seed("INBOX", raw)
    (part,) = _part_ids(tools, mailbox, uid)
    saved = records(tools.organize.save_attachment(**_inbox(mailbox), uid=uid, part_id=part))[0]["saved_to"]
    assert os.path.dirname(saved) == str(mailbox.cfg.download_dir)
    assert not os.path.basename(saved).startswith(".")
    assert os.path.exists(saved)


def test_save_attachment_size_limit(mailbox, tools, app, monkeypatch):
    uid = mailbox.seed("INBOX", eml(attachments=[("big.bin", os.urandom(20000), "application/octet-stream")]))
    (part,) = _part_ids(tools, mailbox, uid)
    monkeypatch.setattr(app, "_cfg", _with_limits(mailbox.cfg, attachment_save_bytes=5000))
    with pytest.raises(MailError, match="limit for saving"):
        tools.organize.save_attachment(**_inbox(mailbox), uid=uid, part_id=part)
    assert not mailbox.cfg.download_dir.exists() or not list(mailbox.cfg.download_dir.iterdir())


# ------------------------------------------------------------------ action log

def test_every_change_is_logged_with_intent_and_outcome(mailbox, tools):
    a = mailbox.seed("INBOX", eml(sender="Bob <bob@example.test>", subject="Logged subject",
                                  message_id="<log1@example.test>"))
    tools.organize.set_flags(**_inbox(mailbox), uids=[a], flagged=True)
    tools.organize.delete_messages(**_inbox(mailbox), uids=[a])
    tools.organize.create_folder(name="Logged")
    lines = log_lines(mailbox.cfg)
    assert [(l["tool"], l["phase"]) for l in lines] == [
        ("set_flags", "intent"), ("set_flags", "outcome"),
        ("delete_messages", "intent"), ("delete_messages", "outcome"),
        ("create_folder", "intent"), ("create_folder", "outcome"),
    ]
    assert all(l["account"] == mailbox.cfg.email and l["ts"] and l["kind"] == "change" for l in lines)
    assert lines[0]["id"] == lines[1]["id"] != lines[2]["id"]
    assert lines[0]["params"] == {"folder": "INBOX", "uidvalidity": mailbox.validity("INBOX"), "uids": [a],
                                  "flagged": True}
    outcome = lines[3]
    assert outcome["ok"] is True
    assert outcome["details"]["destination"] == "Trash"
    assert outcome["details"]["messages"] == [{
        "uid": a, "message_id": "<log1@example.test>", "from": ["Bob <bob@example.test>"],
        "subject": "Logged subject", "date": "2026-11-02T10:00:00+00:00"}]
    assert list(outcome["details"]["new_uids"].values()) == mailbox.uids("Trash")
    assert oct(os.stat(mailbox.cfg.log_path).st_mode & 0o777) == "0o600"


def test_failed_changes_are_logged_too(mailbox, tools):
    with pytest.raises(MailError):
        tools.organize.delete_folder(name="Sent")
    intent, outcome = log_lines(mailbox.cfg)
    assert outcome["ok"] is False and "cannot be renamed or deleted" in outcome["error"]


def test_no_change_happens_when_the_log_cannot_be_written(mailbox, tools):
    a = mailbox.seed("INBOX", eml())
    mailbox.cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
    mailbox.cfg.log_path.mkdir()          # a directory where the log file should be
    with pytest.raises(MailError, match="action log .* could not be written"):
        tools.organize.delete_messages(**_inbox(mailbox), uids=[a])
    assert mailbox.uids("INBOX") == [a] and mailbox.uids("Trash") == []


def test_reads_are_not_logged(mailbox, tools):
    uid = mailbox.seed("INBOX", eml())
    tools.read.list_folders()
    tools.read.search_messages()
    tools.read.read_message(**_inbox(mailbox), uid=uid)
    assert log_lines(mailbox.cfg) == []
