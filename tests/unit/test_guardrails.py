"""Structural guarantees, checked without a mail server.

These fail when someone adds a tool without classifying it, adds a way to erase mail, or
lets a secret or a stray print reach somewhere it must not.
"""

import asyncio
import builtins
import re
from pathlib import Path

import pytest

from mail_mcp import cli, config, credentials
from mail_mcp.app import CHANGE, READ, SEND, App
from mail_mcp.errors import MailError
from mail_mcp.server import SEND_TOOLS, build_server, collect_tools
from mail_mcp.tools.organize import safe_filename

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mail_mcp"

EXPECTED = {
    READ: {"list_folders", "search_messages", "read_message", "get_thread", "read_attachment"},
    CHANGE: {"set_flags", "move_messages", "delete_messages", "create_folder", "rename_folder", "delete_folder",
             "save_draft", "save_attachment"},
    SEND: set(SEND_TOOLS),
}


def _unconfigured_app():
    def missing():
        raise MailError("not set up")

    return App(cfg_loader=missing)


def test_every_registered_tool_is_classified_and_nothing_else_is_exposed():
    app = _unconfigured_app()
    by_kind: dict[str, set] = {READ: set(), CHANGE: set(), SEND: set()}
    for name, kind, _ in collect_tools(app):
        by_kind[kind].add(name)
    assert by_kind == EXPECTED
    registered = {tool.name for tool in asyncio.run(build_server(app).list_tools())}
    assert registered == set().union(*EXPECTED.values())


def test_changing_tools_are_wrapped_by_the_logger_and_read_tools_are_not():
    for name, kind, fn in collect_tools(_unconfigured_app()):
        wrapped = hasattr(fn.__func__, "__wrapped__")
        assert wrapped == (kind != READ), f"{name} is {kind} but logging wrapper present={wrapped}"


def test_send_tools_are_the_only_callers_of_smtp():
    """Only tools/outgoing.py and the doctor probe may import the SMTP sender."""
    users = sorted(p.relative_to(SOURCE).as_posix() for p in SOURCE.rglob("*.py")
                   if re.search(r"\bdeliver\b", p.read_text()) and p.name != "smtp_send.py")
    assert users == ["cli.py", "tools/outgoing.py"]
    outgoing = (SOURCE / "tools" / "outgoing.py").read_text()
    calls = re.findall(r"self\._dispatch\(", outgoing)
    assert len(calls) == 4                                    # one per send tool
    assert outgoing.count("@logged(SEND)") == 4
    assert outgoing.count("deliver(") == 1                    # and they all go through _dispatch


def test_no_code_path_can_erase_mail():
    """No bare EXPUNGE, no CLOSE (which expunges), and folders are only deleted after an emptiness check."""
    for path in SOURCE.rglob("*.py"):
        text = path.read_text()
        assert not re.search(r"\.expunge\(", text), f"{path.name} calls expunge()"
        assert not re.search(r"\.close_folder\(", text), f"{path.name} calls close_folder()"
        assert not re.search(r"\.delete_messages\(", text) or path.name == "organize.py"
    uses = [p.name for p in SOURCE.rglob("*.py") if ".uid_expunge(" in p.read_text()]
    assert uses == ["common.py"]                              # only the MOVE fallback, limited to given uids
    deletes = [p.name for p in SOURCE.rglob("*.py") if ".delete_folder(" in p.read_text()]
    assert deletes == ["organize.py"]
    organize = (SOURCE / "tools" / "organize.py").read_text()
    assert organize.index("still holds") < organize.index("client.delete_folder(")


def test_nothing_prints_to_stdout_in_library_code():
    """stdout carries the MCP protocol; a stray print would corrupt it."""
    for path in SOURCE.rglob("*.py"):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"(?<![\w.])print\(", line) and "file=sys.stderr" not in line:
                assert path.name == "cli.py" and "sys.stderr if _SERVING else sys.stdout" in line, \
                    f"{path.name}:{number} prints to stdout"


def test_password_never_appears_in_errors_or_config(tmp_path, monkeypatch, isolation):
    secret = "hunter2-app-password"
    monkeypatch.setattr(credentials, "get_password", lambda cfg: secret)
    path = config.config_path()
    config.write_template(path, email="me@example.test", display_name="Me", imap_host="127.0.0.1", imap_port=1,
                          smtp_host="127.0.0.1", smtp_port=1)
    path.write_text(path.read_text().replace('security = "ssl"', 'security = "none"'))
    app = App()
    with pytest.raises(MailError) as caught:
        with app.session.use():
            pass
    assert secret not in str(caught.value) and secret not in repr(caught.value.__cause__)
    assert secret not in path.read_text()


def test_unconfigured_server_starts_and_explains_itself():
    server = build_server(App())                               # no config file exists in the test environment
    from mcp import Client

    async def go():
        async with Client(server) as client:
            return await client.call_tool("list_folders", {})

    result = asyncio.run(go())
    assert result.is_error and "mail-mcp setup" in result.content[0].text


@pytest.mark.parametrize("name,expected", [
    ("report.pdf", "report.pdf"),
    ("../../etc/passwd", "_.._etc_passwd"),
    ("..", "fallback.bin"),
    (".hidden", "hidden"),
    ("a/b\\c.txt", "a_b_c.txt"),
    ("Zoë — Angebot (final).pdf", "Zoë _ Angebot (final).pdf"),
    ("x‮gnp.exe", "xgnp.exe"),
    ("", "fallback.bin"),
    (None, "fallback.bin"),
    ("a" * 300 + ".pdf", "a" * 116 + ".pdf"),
])
def test_safe_filename(name, expected):
    assert safe_filename(name, "fallback.bin") == expected


# ------------------------------------------------------------------ CLI

def test_setup_stores_only_after_a_successful_login(monkeypatch, isolation, capsys):
    answers = iter(["me@example.test", "Me", "127.0.0.1"])
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "the-app-password")
    code = cli.main(["setup"])                                 # nothing listens on 127.0.0.1:993
    out = capsys.readouterr().out
    assert code == 1 and "IMAP check failed" in out and "Nothing was stored" in out
    assert isolation.store == {}
    assert "the-app-password" not in out
    assert config.config_path().exists() and "the-app-password" not in config.config_path().read_text()


def test_setup_without_a_keyring_explains_the_fallback(monkeypatch, capsys):
    answers = iter(["me@example.test", "Me", "127.0.0.1"])
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(answers))
    monkeypatch.setattr(credentials, "keyring_available", lambda: False)
    asked = []
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": asked.append(1) or "x")
    assert cli.main(["setup"]) == 1
    assert "password_command" in capsys.readouterr().out and asked == []


def test_doctor_without_config(capsys):
    assert cli.main(["doctor"]) == 1
    assert "mail-mcp setup" in capsys.readouterr().err


def test_version(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert "mail-mcp 0.1.0" in capsys.readouterr().out
