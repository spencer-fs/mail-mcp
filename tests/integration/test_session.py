"""Connection handling: reconnects, no login retry loops, releasing an idle connection."""

import socket
import time

import pytest
from imapclient import IMAPClient

from mail_mcp.errors import MailError
from mail_mcp.imap_session import MailSession
from tests.conftest import eml
from tests.helpers import records


def test_reconnects_after_the_server_drops_an_idle_connection(mailbox, tools, app):
    uid = mailbox.seed("INBOX", eml(subject="still reachable"))
    tools.read.search_messages()
    app.session._client._imap.sock.shutdown(socket.SHUT_RDWR)   # the connection dies while idle
    app.session._last_used = 0                  # ...long enough ago to warrant a liveness check
    rows = records(tools.read.search_messages())
    assert [r["uid"] for r in rows] == [uid]


def test_a_drop_during_a_call_is_reported_and_the_next_call_recovers(mailbox, tools, app):
    uid = mailbox.seed("INBOX", eml())
    tools.read.search_messages()
    app.session._client._imap.sock.shutdown(socket.SHUT_RDWR)   # no idle gap: the call itself hits it
    with pytest.raises(MailError, match="connection to the mail server was lost"):
        tools.organize.set_flags(folder="INBOX", uidvalidity=mailbox.validity("INBOX"), uids=[uid], seen=True)
    assert b"\\Seen" not in mailbox.flags("INBOX", uid)
    tools.organize.set_flags(folder="INBOX", uidvalidity=mailbox.validity("INBOX"), uids=[uid], seen=True)
    assert b"\\Seen" in mailbox.flags("INBOX", uid)


def test_a_rejected_login_is_never_retried(mailbox, monkeypatch):
    attempts = []
    real_login = IMAPClient.login

    def counting_login(self, username, password):
        attempts.append(username)
        return real_login(self, username, password)

    monkeypatch.setattr(IMAPClient, "login", counting_login)
    session = MailSession(mailbox.cfg, lambda: "wrong-password", idle_close=0)
    for _ in range(3):
        with pytest.raises(MailError) as caught:
            with session.use():
                pass
        assert "wrong-password" not in str(caught.value)
    assert len(attempts) == 1
    assert "no further attempts" in str(caught.value)


def test_idle_connection_is_released(mailbox):
    session = MailSession(mailbox.cfg, lambda: mailbox.password, idle_close=0.4)
    with session.use() as client:
        client.noop()
    assert session._client is not None
    time.sleep(1.2)
    assert session._client is None
    with session.use() as client:               # and comes back on demand
        client.noop()
    session.close()


def test_plaintext_and_unverified_tls_only_for_loopback():
    from mail_mcp.config import Endpoint

    Endpoint("127.0.0.1", 143, "none").validate("imap")
    Endpoint("localhost", 993, "ssl", tls_verify=False).validate("imap")
    with pytest.raises(MailError, match="only allowed for a loopback host"):
        Endpoint("mail.example.com", 143, "none").validate("imap")
    with pytest.raises(MailError, match="only allowed for a loopback host"):
        Endpoint("mail.example.com", 993, "ssl", tls_verify=False).validate("imap")


def test_the_suite_cannot_reach_a_real_server():
    """The guard in conftest: any attempt to leave loopback fails loudly."""
    with pytest.raises(AssertionError, match="non-loopback"):
        socket.create_connection(("mail.privateemail.com", 993), timeout=2)
    with pytest.raises(AssertionError, match="non-loopback"):
        socket.socket().connect(("93.184.216.34", 993))
