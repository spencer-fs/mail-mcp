"""`mail-mcp setup` and `mail-mcp doctor` against the local Dovecot container and SMTP sink."""

import builtins

import pytest

from mail_mcp import cli, config, credentials
from tests.helpers import log_lines, parsed

CONFIG = """\
[account]
email = "{email}"
display_name = "Test User"

[imap]
host = "127.0.0.1"
port = {imap_port}
security = "ssl"
tls_verify = false

[smtp]
host = "127.0.0.1"
port = {smtp_port}
security = "none"

[sending]
save_sent = "{save_sent}"

[log]
path = "{log_path}"
"""


@pytest.fixture
def configured(mailbox, smtp_sink):
    def write(save_sent="append"):
        path = config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CONFIG.format(email=mailbox.cfg.email, imap_port=mailbox.cfg.imap.port,
                                      smtp_port=smtp_sink.port, save_sent=save_sent, log_path=mailbox.cfg.log_path))
        return path

    return write


def test_setup_stores_the_password_after_verifying_it(mailbox, configured, isolation, monkeypatch, capsys):
    configured()
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": mailbox.password)
    assert cli.main(["setup"]) == 0
    out = capsys.readouterr().out
    assert "IMAP login OK" in out and "SMTP login OK" in out and "stored in the system keyring" in out
    assert mailbox.password not in out
    assert isolation.store == {("mail-mcp", mailbox.cfg.email): mailbox.password}


def test_setup_with_a_wrong_password_stores_nothing(mailbox, configured, isolation, monkeypatch, capsys):
    configured()
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "definitely-wrong")
    assert cli.main(["setup"]) == 1
    out = capsys.readouterr().out
    assert "IMAP check failed" in out and "rejected the login" in out and "definitely-wrong" not in out
    assert isolation.store == {}


def test_doctor_reports_capabilities_and_folders(mailbox, configured, capsys):
    configured()
    credentials.store_password(mailbox.cfg.email, mailbox.password)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    for expected in ("IMAP login OK", "yes  MOVE", "yes  UIDPLUS", "yes  SPECIAL-USE", "yes  SORT",
                     "Sent [sent, via special-use]", "Trash [trash, via special-use]", "INBOX [inbox]",
                     "SMTP login OK", "Not verified. Run `mail-mcp doctor --probe-sent`", "No problems found."):
        assert expected in out, f"missing: {expected}\n{out}"
    assert mailbox.password not in out
    assert log_lines(mailbox.cfg) == []                        # doctor on its own changes nothing


def test_doctor_flags_an_unresolvable_folder(mailbox, configured, capsys):
    path = configured()
    path.write_text(path.read_text() + '\n[folders]\ntrash = "Missing Bin"\n')
    credentials.store_password(mailbox.cfg.email, mailbox.password)
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "PROBLEM: no trash folder identified" in out and "1 problem(s) found." in out


@pytest.mark.parametrize("server_saves", [False, True])
def test_probe_sent_detects_who_saves_the_copy(mailbox, configured, smtp_sink, monkeypatch, capsys, server_saves):
    path = configured(save_sent="server" if not server_saves else "append")   # start out wrong on purpose
    credentials.store_password(mailbox.cfg.email, mailbox.password)
    if server_saves:
        smtp_sink.on_message = lambda entry: mailbox.admin().append("Sent", entry["data"], flags=[b"\\Seen"])
    monkeypatch.setattr(builtins, "input", lambda prompt="": "y")
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    assert cli.main(["doctor", "--probe-sent"]) == 0
    out = capsys.readouterr().out
    (probe,) = smtp_sink.messages
    assert probe["to"] == [mailbox.cfg.email] and parsed(probe["data"])["Subject"].startswith("mail-mcp probe ")
    wanted = "server" if server_saves else "append"
    assert ("saved the probe to Sent by itself" in out) == server_saves
    assert f'save_sent = "{wanted}"' in path.read_text()
    assert "Config updated." in out
    sends = [l for l in log_lines(mailbox.cfg) if l["tool"] == "doctor_probe_sent"]
    assert [l["phase"] for l in sends] == ["intent", "outcome"] and sends[1]["details"]["sent"] is True


def test_probe_sent_can_be_declined(mailbox, configured, smtp_sink, monkeypatch, capsys):
    configured()
    credentials.store_password(mailbox.cfg.email, mailbox.password)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "n")
    assert cli.main(["doctor", "--probe-sent"]) == 0
    assert "Skipped." in capsys.readouterr().out and smtp_sink.messages == []


def test_named_mailbox_setup_doctor_and_registration(mailbox, smtp_sink, isolation, monkeypatch, capsys):
    from mail_mcp import register

    path = config.profile_path("work-box")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CONFIG.format(email=mailbox.cfg.email, imap_port=mailbox.cfg.imap.port, smtp_port=smtp_sink.port,
                                  save_sent="append", log_path=mailbox.cfg.log_path)
                    .replace('display_name = "Test User"', 'display_name = "Test User"\nlabel = "Work Box"'))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": mailbox.password)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "y")
    assert cli.main(["setup", "--profile", "Work Box"]) == 0
    out = capsys.readouterr().out
    assert "A server named 'mail-work-box'" in out and "Permission rules added" in out
    assert "run `mail-mcp doctor --profile work-box`" in out
    assert register.has_rules("mail-work-box")
    assert isolation.store == {("mail-mcp", mailbox.cfg.email): mailbox.password}
    assert not config.config_path().exists()

    assert cli.main(["doctor", "--profile", "work-box"]) == 0
    out = capsys.readouterr().out
    assert "Mailbox:     Work Box" in out and "No problems found." in out
    assert "doctor --profile work-box --probe-sent" in out
