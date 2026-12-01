"""Shared test fixtures.

Safety first: an autouse fixture refuses every network connection and DNS lookup that is not
loopback, swaps the system keyring for an in-memory fake, and points config and state at a
temporary directory. The suite therefore cannot reach a real mailbox, even by mistake.

Integration tests run against a throwaway Dovecot container (the same server software as
Namecheap Private Email) on a loopback port, plus an in-process SMTP sink.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import ssl
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest
from imapclient import IMAPClient

from mail_mcp import credentials
from mail_mcp.app import App
from mail_mcp.config import Config, Endpoint, Limits, is_loopback

REPO = Path(__file__).resolve().parent.parent
IMAGE = "dovecot/dovecot:latest"
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _local(address) -> bool:
    if isinstance(address, (str, bytes)):
        return True                      # a unix socket path
    return is_loopback(str(address[0]))


class FakeKeyring:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


@pytest.fixture(autouse=True)
def isolation(monkeypatch, tmp_path):
    """No real network, no real keyring, no real config or state directories."""

    def connect(self, address):
        if not _local(address):
            raise AssertionError(f"a test tried to connect to a non-loopback address: {address!r}")
        return _real_connect(self, address)

    def connect_ex(self, address):
        if not _local(address):
            raise AssertionError(f"a test tried to connect to a non-loopback address: {address!r}")
        return _real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and not is_loopback(host if isinstance(host, str) else host.decode()):
            raise AssertionError(f"a test tried to resolve a non-loopback host: {host!r}")
        return _real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    keyring = FakeKeyring()
    monkeypatch.setattr(credentials, "_backend_override", keyring)
    monkeypatch.setenv("MAIL_MCP_CONFIG", str(tmp_path / "config" / "config.toml"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return keyring


# --------------------------------------------------------------------------- Dovecot

def _insecure_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


@pytest.fixture(scope="session")
def dovecot():
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed; integration tests need the Dovecot container")
    name = f"mail-mcp-test-{os.getpid()}-{secrets.token_hex(3)}"
    password = "pw-" + secrets.token_hex(8)
    started = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-e", f"USER_PASSWORD={password}",
         "-p", "127.0.0.1::31993",
         "-v", f"{REPO / 'tests' / 'docker' / 'zz-test.conf'}:/etc/dovecot/conf.d/zz-test.conf:ro",
         IMAGE],
        capture_output=True, text=True,
    )
    if started.returncode != 0:
        pytest.skip(f"could not start the Dovecot container: {started.stderr.strip()[:300]}")
    try:
        port = None
        deadline = time.time() + 40
        last_error = None
        while time.time() < deadline:
            try:
                if port is None:
                    shown = subprocess.run(["docker", "port", name, "31993/tcp"], capture_output=True, text=True)
                    port = int(shown.stdout.splitlines()[0].rsplit(":", 1)[1])
                client = IMAPClient("127.0.0.1", port, ssl=True, ssl_context=_insecure_context(), timeout=5)
                client.login("ready@example.test", password)
                client.logout()
                break
            except Exception as exc:   # still starting
                last_error = exc
                time.sleep(0.5)
        else:
            pytest.skip(f"the Dovecot container did not become ready: {last_error!r}")
        yield {"host": "127.0.0.1", "port": port, "password": password}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# --------------------------------------------------------------------------- SMTP sink

class Sink:
    """Records what the server under test hands to SMTP."""

    def __init__(self):
        self.messages: list[dict] = []
        self.logins: list[tuple[str, str]] = []
        self.refuse: set[str] = set()
        self.on_message = None

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if address in self.refuse:
            return "550 5.1.1 no such user"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        entry = {"from": envelope.mail_from, "to": list(envelope.rcpt_tos), "data": envelope.content}
        self.messages.append(entry)
        if self.on_message is not None:
            self.on_message(entry)
        return "250 Message accepted"


@pytest.fixture
def smtp_sink():
    from aiosmtpd.controller import Controller
    from aiosmtpd.smtp import AuthResult

    sink = Sink()

    def authenticator(server, session, envelope, mechanism, auth_data):
        login = getattr(auth_data, "login", b"")
        secret = getattr(auth_data, "password", b"")
        sink.logins.append((login.decode(), secret.decode()))
        return AuthResult(success=True)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    controller = Controller(sink, hostname="127.0.0.1", port=port, authenticator=authenticator,
                            auth_require_tls=False)
    controller.start()
    sink.port = port
    try:
        yield sink
    finally:
        controller.stop()


# --------------------------------------------------------------------------- a fresh mailbox per test

def eml(sender="Alice Example <alice@example.test>", to="me@example.test", subject="Hello",
        body="Plain body.", html=None, attachments=(), headers=None, cc=None, message_id=None,
        date="Mon, 02 Nov 2026 10:00:00 +0000") -> bytes:
    """Build a raw message for seeding a test mailbox."""
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = sender
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id or f"<{uuid.uuid4().hex}@example.test>"
    for name, value in (headers or {}).items():
        msg[name] = value
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    for filename, data, ctype in attachments:
        maintype, _, subtype = ctype.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


@dataclass
class Mailbox:
    cfg: Config
    password: str
    _admin: IMAPClient | None = field(default=None, repr=False)

    def admin(self) -> IMAPClient:
        """A second, independent connection: stands in for 'another mail client'."""
        if self._admin is None:
            self._admin = IMAPClient(self.cfg.imap.host, self.cfg.imap.port, ssl=True,
                                     ssl_context=_insecure_context(), timeout=20)
            self._admin.login(self.cfg.email, self.password)
        return self._admin

    def seed(self, folder: str, raw: bytes, flags=()) -> int:
        client = self.admin()
        client._imap.response("APPENDUID")
        client.append(folder, raw, flags=flags)
        code = client._imap.response("APPENDUID")[1][-1].decode()
        return int(code.split()[1])

    def validity(self, folder: str) -> int:
        return int(self.admin().folder_status(folder, ["UIDVALIDITY"])[b"UIDVALIDITY"])

    def uids(self, folder: str) -> list[int]:
        client = self.admin()
        client.select_folder(folder, readonly=True)
        return sorted(client.search(["ALL"]))

    def raw(self, folder: str, uid: int) -> bytes:
        client = self.admin()
        client.select_folder(folder, readonly=True)
        return client.fetch([uid], ["BODY.PEEK[]"])[uid][b"BODY[]"]

    def flags(self, folder: str, uid: int) -> set[bytes]:
        client = self.admin()
        client.select_folder(folder, readonly=True)
        return set(client.fetch([uid], ["FLAGS"])[uid][b"FLAGS"])

    def folders(self) -> list[str]:
        return [name for _, _, name in self.admin().list_folders()]

    def close(self) -> None:
        if self._admin is not None:
            try:
                self._admin.logout()
            except Exception:
                pass


@pytest.fixture
def mailbox(dovecot, smtp_sink, tmp_path):
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    cfg = Config(
        email=f"u{uuid.uuid4().hex[:12]}@example.test",
        display_name="Test Üser",
        imap=Endpoint(dovecot["host"], dovecot["port"], "ssl", tls_verify=False),
        smtp=Endpoint("127.0.0.1", smtp_sink.port, "none"),
        outgoing_roots=(outbox,),
        download_dir=tmp_path / "downloads",
        log_path=tmp_path / "state" / "actions.jsonl",
        limits=Limits(),
    )
    cfg.validate()
    box = Mailbox(cfg, dovecot["password"])
    # The container creates the special folders lazily, on first use. Open each one now so
    # they exist with a settled UIDVALIDITY before a test touches them, as on a real account.
    for name in ("Drafts", "Sent", "Trash", "Junk", "Archive", "INBOX"):
        box.admin().select_folder(name, readonly=True)
    yield box
    box.close()


@pytest.fixture
def app(mailbox):
    application = App(cfg_loader=lambda: mailbox.cfg, password_provider=lambda: mailbox.password)
    yield application
    application.close()


@pytest.fixture
def tools(app):
    from mail_mcp.tools.organize import OrganizeTools
    from mail_mcp.tools.outgoing import OutgoingTools
    from mail_mcp.tools.read import ReadTools

    class Tools:
        read = ReadTools(app)
        organize = OrganizeTools(app)
        outgoing = OutgoingTools(app)

    return Tools
