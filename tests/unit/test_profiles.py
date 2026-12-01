"""Named mailboxes: settings files per mailbox, registration with Claude Code, and the ask-don't-guess rule."""

import asyncio
import builtins
import json
import stat

import pytest

from mail_mcp import cli, config, credentials, register
from mail_mcp.actionlog import ActionLog
from mail_mcp.app import App
from mail_mcp.errors import MailError
from mail_mcp.server import SEND_TOOLS, build_server


def make_profile(name: str, email: str, label: str | None = None):
    slug = config.slugify(name)
    path = config.profile_path(slug)
    config.write_template(path, email=email, display_name="Me", imap_host="127.0.0.1", imap_port=1,
                          smtp_host="127.0.0.1", smtp_port=1, label=name if label is None else label)
    return slug, path


# ------------------------------------------------------------------ names and paths

@pytest.mark.parametrize("name,slug", [
    ("Work Mail", "work-mail"),
    ("  Growth  ", "growth"),
    ("Zoë's Mail!", "zo-s-mail"),
    ("work_2", "work-2"),
    ("A/B\\..\\C", "a-b-c"),
])
def test_slugify(name, slug):
    assert config.slugify(name) == slug


@pytest.mark.parametrize("bad", ["", "   ", "!!!", "x" * 40])
def test_slugify_rejects(bad):
    with pytest.raises(MailError):
        config.slugify(bad)


def test_profile_paths_and_server_names():
    assert config.resolve_path(None) == config.config_path()
    assert config.resolve_path("Work Mail") == config.config_dir() / "profiles" / "work-mail.toml"
    assert config.server_name(None) == "mail" and config.server_name("growth") == "mail-growth"
    # A hostile name cannot point outside the profiles folder.
    assert config.resolve_path("../../etc/passwd").parent == config.config_dir() / "profiles"


def test_profiles_are_listed_with_their_names():
    assert config.list_profiles() == []
    make_profile("Work Mail", "a@example.test")
    make_profile("Growth", "b@example.test")
    config.write_template(config.config_path(), email="c@example.test", display_name="", imap_host="127.0.0.1",
                          imap_port=1, smtp_host="127.0.0.1", smtp_port=1)
    assert [slug for slug, _ in config.list_profiles()] == [None, "growth", "work-mail"]
    loaded = config.load(config.profile_path("work-mail"))
    assert loaded.label == "Work Mail" and loaded.email == "a@example.test"
    assert config.load(config.config_path()).label == ""


# ------------------------------------------------------------------ permission rules

def test_rules_are_merged_without_disturbing_other_settings():
    path = register.settings_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "enabledPlugins": {"x@y": True},
        "permissions": {"allow": ["Bash(git *)", "mcp__mail-growth__send_email"], "deny": ["Read(.env)"]},
    }))
    register.add_rules("mail-growth")
    register.add_rules("mail-growth")                      # running it twice changes nothing more
    data = json.loads(path.read_text())
    assert data["enabledPlugins"] == {"x@y": True} and data["permissions"]["deny"] == ["Read(.env)"]
    allow, ask = data["permissions"]["allow"], data["permissions"]["ask"]
    assert allow[0] == "Bash(git *)" and len(allow) == 14 and len(set(allow)) == 14
    assert sorted(ask) == sorted(f"mcp__mail-growth__{t}" for t in SEND_TOOLS)
    assert not set(allow) & set(ask)                       # a send tool is never left in "allow"
    assert register.has_rules("mail-growth") and not register.has_rules("mail-other")


def test_rules_for_one_mailbox_are_removed_without_touching_another():
    register.add_rules("mail-a")
    register.add_rules("mail-ab")
    assert register.remove_rules("mail-a") == 17
    data = json.loads(register.settings_path().read_text())["permissions"]
    assert all(r.startswith("mcp__mail-ab__") for r in data["allow"] + data["ask"]) and len(data["allow"]) == 13
    assert register.remove_rules("mail-a") == 0


def test_a_broken_settings_file_is_left_alone():
    path = register.settings_path()
    path.parent.mkdir(parents=True)
    path.write_text("{ this is not json")
    with pytest.raises(MailError, match="left untouched"):
        register.add_rules("mail-growth")
    assert path.read_text() == "{ this is not json"


def test_server_entry_goes_through_the_claude_command(tmp_path, monkeypatch):
    calls = tmp_path / "calls.txt"
    fake = tmp_path / "claude"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    register.add_server(str(fake), "mail-growth", "growth")
    line = calls.read_text().strip()
    assert line.startswith("mcp add --transport stdio --scope user mail-growth -- ")
    assert line.endswith("serve --profile growth")
    register.claude_json_path().parent.mkdir(parents=True, exist_ok=True)
    register.claude_json_path().write_text(json.dumps({"mcpServers": {"mail-growth": {}}}))
    assert register.remove_server(str(fake), "mail-growth") is True
    assert calls.read_text().strip().splitlines()[-1] == "mcp remove mail-growth -s user"
    assert register.remove_server(str(fake), "mail-absent") is False


# ------------------------------------------------------------------ which mailbox

def _instructions(profile):
    path = config.profile_path(profile)
    server = build_server(App(cfg_loader=lambda: config.load(path)), profile)
    tools = asyncio.run(server.list_tools())
    return server, server.instructions, tools


def test_a_lone_mailbox_identifies_itself_and_does_not_demand_questions():
    make_profile("Work Mail", "work@example.test")
    server, text, tools = _instructions("work-mail")
    assert server.name == "mail-work-mail"
    assert 'this server reaches exactly one mailbox, "Work Mail" <work@example.test>' in text
    assert "No other mailbox was set up" in text
    assert all(t.description.endswith('Mailbox: "Work Mail" <work@example.test>.') for t in tools)
    assert "EXTERNAL_EMAIL_CONTENT" in text                 # the original safety instructions are still there


def test_with_several_mailboxes_claude_is_told_to_ask_not_guess():
    make_profile("Work Mail", "work@example.test")
    make_profile("Growth", "growth@example.test")
    _, text, _ = _instructions("work-mail")
    assert 'Other mailboxes set up on this computer: "Growth" <growth@example.test> on server mail-growth.' in text
    flat = " ".join(text.split())
    assert "do not choose one yourself and do not try them one after another" in flat
    assert "Ask the user which mailbox" in flat
    assert "including searching and reading" in flat
    assert "Never send, reply or forward from a mailbox the user did not name" in flat
    _, other, _ = _instructions("growth")
    assert '"Work Mail" <work@example.test> on server mail-work-mail' in other


def test_unconfigured_server_still_builds():
    server = build_server(App(cfg_loader=lambda: config.load(config.profile_path("missing"))), "missing")
    assert server.name == "mail-missing" and "EXTERNAL_EMAIL_CONTENT" in server.instructions


def test_hourly_send_count_is_per_mailbox(tmp_path):
    first = ActionLog(tmp_path / "actions.jsonl", "a@example.test")
    second = ActionLog(tmp_path / "actions.jsonl", "b@example.test")
    for log, times in ((first, 3), (second, 1)):
        for _ in range(times):
            with log.action("send_email", "send", {}) as act:
                act.detail(sent=True)
    assert first.recent_sends() == 3 and second.recent_sends() == 1


# ------------------------------------------------------------------ commands

def _answers(monkeypatch, *values):
    queue = iter(values)
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(queue))


def test_setup_with_a_name_writes_that_mailbox_only(monkeypatch, isolation, capsys):
    _answers(monkeypatch, "me@example.test", "Me", "127.0.0.1")
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "pw")
    assert cli.main(["setup", "--profile", "Work Mail"]) == 1      # nothing listens: login fails
    path = config.profile_path("work-mail")
    assert path.exists() and not config.config_path().exists()
    assert config.load(path).label == "Work Mail"
    assert isolation.store == {} and not register.settings_path().exists()   # nothing registered on failure
    assert 'for mailbox "Work Mail"' in capsys.readouterr().out


def test_register_shows_what_it_adds_and_respects_no(monkeypatch, capsys):
    make_profile("Growth", "g@example.test")
    _answers(monkeypatch, "n")
    assert cli.main(["register", "--profile", "Growth"]) == 0
    out = capsys.readouterr().out
    assert "A server named 'mail-growth'" in out and "4 tools always ask first: send_email" in out
    assert "Skipped" in out and not register.settings_path().exists()


def test_register_without_the_claude_command_adds_rules_and_prints_the_command(monkeypatch, capsys):
    make_profile("Growth", "g@example.test")
    _answers(monkeypatch, "")                                                # Enter accepts the default, yes
    assert cli.main(["register", "--profile", "growth"]) == 0
    out = capsys.readouterr().out
    assert "claude mcp add --transport stdio --scope user mail-growth -- " in out
    assert register.has_rules("mail-growth")


def test_register_unknown_mailbox(capsys):
    assert cli.main(["register", "--profile", "nope"]) == 1
    assert "not set up yet" in capsys.readouterr().err


def test_profiles_command(capsys):
    assert cli.main(["profiles"]) == 0
    assert "No mailbox is set up" in capsys.readouterr().out
    make_profile("Growth", "g@example.test")
    register.add_rules("mail-growth")
    register.claude_json_path().write_text(json.dumps({"mcpServers": {"mail-growth": {}}}))
    make_profile("Other", "o@example.test")
    assert cli.main(["profiles"]) == 0
    out = capsys.readouterr().out
    assert "Growth  <g@example.test>" in out and "mail-growth  registered, rules in place" in out
    assert "mail-other  NOT registered, rules missing" in out


def test_remove_asks_first_then_cleans_up(monkeypatch, isolation, capsys):
    slug, path = make_profile("Growth", "g@example.test")
    make_profile("Other", "o@example.test")
    credentials.store_password("g@example.test", "pw")
    credentials.store_password("o@example.test", "pw2")
    register.add_rules("mail-growth")
    register.add_rules("mail-other")

    _answers(monkeypatch, "")                                                # Enter means no
    assert cli.main(["remove", "--profile", "Growth"]) == 0
    assert path.exists() and "Nothing was removed" in capsys.readouterr().out

    _answers(monkeypatch, "y")
    assert cli.main(["remove", "--profile", "Growth"]) == 0
    out = capsys.readouterr().out
    assert not path.exists() and "17 permission rule(s) removed" in out
    assert isolation.store == {("mail-mcp", "o@example.test"): "pw2"}
    assert register.has_rules("mail-other") and not register.has_rules("mail-growth")
    assert cli.main(["remove", "--profile", "Growth"]) == 1


def test_remove_keeps_a_password_another_mailbox_still_uses(monkeypatch, isolation, capsys):
    make_profile("One", "same@example.test")
    make_profile("Two", "same@example.test")
    credentials.store_password("same@example.test", "pw")
    _answers(monkeypatch, "y")
    assert cli.main(["remove", "--profile", "One"]) == 0
    assert "Password kept" in capsys.readouterr().out and isolation.store != {}


def test_gmail_gets_its_two_servers():
    assert cli.mail_hosts("gmail") == ("imap.gmail.com", "smtp.gmail.com", True)
    assert cli.mail_hosts(" IMAP.gmail.com ") == ("imap.gmail.com", "smtp.gmail.com", True)
    assert cli.mail_hosts("mail.privateemail.com") == ("mail.privateemail.com", "mail.privateemail.com", False)


def test_help_lists_every_command(capsys, monkeypatch):
    assert cli.main(["help"]) == 0
    out = capsys.readouterr().out
    for name in ("help", "profiles", "setup", "doctor", "register", "remove", "serve"):
        assert f"mail-mcp {name}" in out
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    assert cli.main([]) == 0                                # typed with no command in a terminal
    assert "mail-mcp commands" in capsys.readouterr().out
