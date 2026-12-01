"""Command line: `mail-mcp serve` (the MCP server), `setup` (store the password), `doctor` (check)."""

from __future__ import annotations

import argparse
import atexit
import getpass
import re
import secrets
import sys
import time

from . import __version__, config, credentials, register
from .actionlog import ActionLog
from .compose import build_message
from .errors import MailError
from .imap_session import MailSession
from .smtp_send import check_login, deliver

WANTED_CAPABILITIES = (
    ("MOVE", "atomic moves", "moves fall back to copy, flag and a UID-limited expunge"),
    ("UIDPLUS", "new uids reported after a move or append; UID-limited expunge",
     "new uids are found by searching instead; without MOVE as well, moving is refused"),
    ("SPECIAL-USE", "Sent/Drafts/Trash marked by the server", "special folders are matched by conventional names"),
    ("SORT", "server-side newest-first ordering", "results are ordered by uid instead"),
)


GMAIL_DOMAINS = ("@gmail.com", "@googlemail.com")


def mail_hosts(answer: str) -> tuple[str, str, bool]:
    """(IMAP host, SMTP host, is it Google) for what the user typed at the mail-server prompt."""
    host = answer.strip()
    if host.lower() in ("gmail", "google", "imap.gmail.com", "smtp.gmail.com"):
        return "imap.gmail.com", "smtp.gmail.com", True
    return host, host, False


def _say(text: str = "") -> None:
    print(text, file=sys.stderr if _SERVING else sys.stdout)


_SERVING = False


def cmd_serve(profile: str | None = None) -> int:
    global _SERVING
    _SERVING = True   # stdout belongs to the MCP protocol from here on
    from .app import App
    from .server import build_server

    slug = config.slugify(profile) if profile else None
    path = config.resolve_path(profile)
    server = build_server(App(cfg_loader=lambda: config.load(path)), slug)
    atexit.register(server.mail_app.close)
    server.run("stdio")
    return 0


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or default


def _yes(prompt: str, default: bool) -> bool:
    answer = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not answer else answer in ("y", "yes")


def _flag(profile: str | None) -> str:
    return f" --profile {config.slugify(profile)}" if profile else ""


def cmd_setup(profile: str | None = None) -> int:
    path = config.resolve_path(profile)
    label = " ".join(profile.split()) if profile else ""
    _say(f"mail-mcp {__version__} setup" + (f" for mailbox \"{label}\"" if label else ""))
    if path.exists():
        cfg = config.load(path)
        _say(f"Using the existing config at {path} (account {cfg.email}). Edit that file to change settings.")
    else:
        _say(f"No config found. Creating {path}.")
        email = _ask("Email address")
        if email.count("@") != 1:
            _say("That is not an email address. Nothing was written.")
            return 1
        display = _ask("Name shown on mail you send", "")
        is_gmail = email.lower().endswith(GMAIL_DOMAINS)
        answer = _ask('Mail server (IMAP and SMTP); type "gmail" for Gmail or Google Workspace',
                      "gmail" if is_gmail else "mail.privateemail.com")
        imap_host, smtp_host, google = mail_hosts(answer)
        config.write_template(path, email=email, display_name=display, imap_host=imap_host, imap_port=993,
                              smtp_host=smtp_host, smtp_port=465, label=label)
        if google:
            # Gmail files a copy of everything it sends, so this program must not add a second one.
            path.write_text(path.read_text(encoding="utf-8").replace(
                'save_sent = "append"', 'save_sent = "server"', 1), encoding="utf-8")
            _say("Gmail needs an app password (Google Account > Security > 2-Step Verification > App passwords).")
            _say("Your normal Google password will be rejected.")
        cfg = config.load(path)
        _say(f"Wrote {path}. It contains no password.")

    if cfg.password_command:
        _say("The config sets password_command, so the keyring is not used. Checking that command works...")
        password = credentials.get_password(cfg)
        store = False
    else:
        if not credentials.keyring_available():
            _say(
                "\nNo system keyring (Secret Service / KWallet) is reachable from this session.\n"
                "Either run setup from your desktop session, or add to the [account] section of the config a\n"
                "password_command that prints the app password, for example:\n"
                '    password_command = ["pass", "show", "mail/app-password"]\n'
                "Nothing was stored."
            )
            return 1
        password = getpass.getpass("App password (typing is hidden): ")
        if not password:
            _say("No password entered. Nothing was stored.")
            return 1
        store = True

    _say("Checking the IMAP login (one attempt)...")
    session = MailSession(cfg, lambda: password, idle_close=0)
    try:
        with session.use():
            pass
    except MailError as exc:
        _say(f"IMAP check failed: {exc}")
        _say("Nothing was stored. Fix the problem and run setup again.")
        return 1
    finally:
        session.close()
    _say("  IMAP login OK.")

    if store:
        credentials.store_password(cfg.email, password)
        _say("  App password stored in the system keyring (service 'mail-mcp').")

    _say("Checking the SMTP login...")
    try:
        check_login(cfg, password)
        _say("  SMTP login OK.")
    except MailError as exc:
        _say(f"  SMTP check failed: {exc}")
        _say("  Reading mail will work; sending will not until this is fixed.")
        return 1
    if profile:
        _offer_registration(config.slugify(profile))
    _say(f"\nDone. Next: run `mail-mcp doctor{_flag(profile)}`.")
    return 0


def _offer_registration(slug: str | None) -> None:
    """Show what connecting this mailbox to Claude Code changes, and do it if the user agrees."""
    server = config.server_name(slug)
    command, args = register.server_command(slug)
    allow, ask = register.tool_names()
    _say("\nTo use this mailbox in Claude Code, two things are added:")
    _say(f"  1. A server named '{server}' in Claude Code's own config, which runs:")
    _say(f"       {command} {' '.join(args)}")
    _say(f"  2. Permission rules in {register.settings_path()}:")
    _say(f"       {len(allow)} tools may run without asking: {', '.join(allow)}")
    _say(f"       {len(ask)} tools always ask first: {', '.join(ask)}")
    if not _yes("Add both now?", True):
        _say(f"  Skipped. Run `mail-mcp register{_flag(slug)}` when you want to add them.")
        return
    cli = register.find_claude_cli()
    if cli:
        register.add_server(cli, server, slug)
        _say(f"  Server '{server}' added.")
    else:
        _say("  The `claude` command was not found, so the server was not added. Run this yourself:")
        _say(f"       {register.manual_command(server, slug)}")
    register.add_rules(server)
    _say("  Permission rules added. Start a new Claude session to use this mailbox.")


def cmd_register(profile: str | None = None) -> int:
    path = config.resolve_path(profile)
    config.load(path)   # fails with a clear message when the mailbox is not set up
    _offer_registration(config.slugify(profile) if profile else None)
    return 0


def cmd_profiles() -> int:
    found = config.list_profiles()
    if not found:
        _say("No mailbox is set up. Run `mail-mcp setup --profile \"<a name for it>\"`.")
        return 0
    servers = register.registered_servers()
    for slug, path in found:
        server = config.server_name(slug)
        try:
            cfg = config.load(path)
            who = f"{cfg.label or '(no name)'}  <{cfg.email}>"
        except MailError as exc:
            who = f"(settings unreadable: {exc})"
        _say(who)
        _say(f"  profile:     {slug or '(unnamed default)'}")
        _say(f"  settings:    {path}")
        _say(f"  in Claude:   {server}  " + ("registered" if server in servers else "NOT registered")
             + (", rules in place" if register.has_rules(server) else ", rules missing"))
    return 0


def cmd_remove(profile: str) -> int:
    slug = config.slugify(profile)
    path = config.profile_path(slug)
    if not path.exists():
        raise MailError(f"There is no mailbox named {profile!r}. `mail-mcp profiles` lists them.")
    try:
        cfg = config.load(path)
    except MailError:
        cfg = None
    who = f"\"{cfg.label}\" <{cfg.email}>" if cfg else slug
    _say(f"This removes the mailbox {who} from this computer: its settings file, its stored password and")
    _say("its entries in Claude Code. Mail on the mail server is not touched.")
    if not _yes("Remove it?", False):
        _say("Nothing was removed.")
        return 0
    server = config.server_name(slug)
    cli = register.find_claude_cli()
    if cli and register.remove_server(cli, server):
        _say(f"  Server '{server}' removed from Claude Code.")
    elif server in register.registered_servers():
        _say(f"  Could not remove the server entry. Run: claude mcp remove {server} -s user")
    _say(f"  {register.remove_rules(server)} permission rule(s) removed.")
    if cfg and not cfg.password_command:
        shared = False
        for other_slug, other_path in config.list_profiles():
            if other_slug == slug:
                continue
            try:
                shared = shared or config.load(other_path).email.lower() == cfg.email.lower()
            except MailError:
                pass
        if shared:
            _say("  Password kept: another mailbox profile uses the same address.")
        else:
            try:
                credentials.delete_password(cfg.email)
                _say("  Stored password deleted from the keyring.")
            except MailError as exc:
                _say(f"  The stored password could not be deleted: {exc}")
    path.unlink()
    _say(f"  Deleted {path}.")
    return 0


def cmd_doctor(probe_sent: bool, profile: str | None = None) -> int:
    path = config.resolve_path(profile)
    _say(f"mail-mcp {__version__} doctor")
    cfg = config.load(path)
    if cfg.label:
        _say(f"Mailbox:     {cfg.label}")
    _say(f"Config:      {path}")
    _say(f"Account:     {cfg.email}")
    _say(f"IMAP:        {cfg.imap.host}:{cfg.imap.port} ({cfg.imap.security})")
    _say(f"SMTP:        {cfg.smtp.host}:{cfg.smtp.port} ({cfg.smtp.security})")
    _say(f"Password:    {'password_command' if cfg.password_command else 'system keyring'}")
    _say(f"Action log:  {cfg.log_path}")
    _say(f"Attach from: {', '.join(str(p) for p in cfg.outgoing_roots)}")
    _say(f"Save to:     {cfg.download_dir}")

    password = credentials.get_password(cfg)
    session = MailSession(cfg, lambda: password, idle_close=0)
    problems = 0
    try:
        with session.use() as client:
            _say("\nIMAP login OK.")
            if session.has("ID"):
                try:
                    ident = client.id_()
                    if ident:
                        shown = ", ".join(f"{k.decode(errors='replace')}={v.decode(errors='replace')}"
                                          for k, v in ident.items() if isinstance(k, bytes) and isinstance(v, bytes))
                        _say(f"Server:      {shown}")
                except Exception:
                    pass
            _say("\nCapabilities this server relies on:")
            for name, benefit, fallback in WANTED_CAPABILITIES:
                if session.has(name):
                    _say(f"  yes  {name:<12} {benefit}")
                else:
                    _say(f"  NO   {name:<12} fallback: {fallback}")
            if not session.has("MOVE") and not session.has("UIDPLUS"):
                problems += 1
                _say("  PROBLEM: with neither MOVE nor UIDPLUS, move and delete will refuse to run.")

            folders = session.folders(client, refresh=True)
            special = session.special(client)
            delimiters = sorted({f.delimiter for f in folders if f.delimiter})
            _say(f"\n{len(folders)} folders (hierarchy separator: {' '.join(delimiters) or 'none'}):")
            for folder in folders:
                role = special.role_of(folder.name)
                source = f" [{role}, via {special.sources.get(role, 'name')}]" if role and role != "inbox" else (
                    " [inbox]" if role else "")
                _say(f"  {folder.name}{source}")
            for role in ("sent", "drafts", "trash"):
                if role not in special.roles:
                    problems += 1
                    why = special.problems.get(role, "nothing matched")
                    _say(f"  PROBLEM: no {role} folder identified ({why}). Set `{role} = \"...\"` under [folders].")
            for role in ("junk", "archive"):
                if role not in special.roles:
                    _say(f"  note: no {role} folder identified (optional).")
    finally:
        session.close()

    try:
        info = check_login(cfg, password)
        size = info.get("max_size")
        _say("\nSMTP login OK." + (f" Largest message the server accepts: {size // (1024 * 1024)} MB." if size else ""))
    except MailError as exc:
        problems += 1
        _say(f"\nPROBLEM: {exc}")

    _say(f"\nSent copies: save_sent = \"{cfg.save_sent}\"")
    if probe_sent:
        problems += _probe_sent(cfg, password, path)
    else:
        _say(f"  Not verified. Run `mail-mcp doctor{_flag(profile)} --probe-sent` to check whether the server "
             "saves sent mail itself.")

    _say("\nNo problems found." if not problems else f"\n{problems} problem(s) found.")
    return 0 if not problems else 1


def _probe_sent(cfg: config.Config, password: str, path) -> int:
    _say(f"\nThe probe sends ONE short message from {cfg.email} to {cfg.email}, then looks for it in Sent.")
    if input("Send the probe message now? [y/N]: ").strip().lower() not in ("y", "yes"):
        _say("Skipped.")
        return 0
    token = secrets.token_hex(4)
    own = [("", cfg.email)]
    msg = build_message(cfg, to=own, cc=[], bcc=[], subject=f"mail-mcp probe {token}",
                        body="Sent by `mail-mcp doctor --probe-sent` to learn whether the server saves sent mail. Safe to delete.",
                        attachments=[])
    ident = str(msg["Message-ID"])
    log = ActionLog(cfg.log_path, cfg.email)
    with log.action("doctor_probe_sent", "send", {"to": [cfg.email], "subject": str(msg["Subject"])}) as act:
        deliver(cfg, password, msg, [cfg.email])
        act.detail(sent=True, message_id=ident, recipients=[cfg.email])
    _say("  Probe sent. Waiting for the server...")
    session = MailSession(cfg, lambda: password, idle_close=0)
    saved = False
    try:
        for _ in range(4):
            time.sleep(4)
            with session.use() as client:
                sent = session.special(client).roles.get("sent")
                if not sent:
                    _say("  Cannot check: no Sent folder identified.")
                    return 1
                session.select(client, sent, readonly=True)
                if client.search(["HEADER", "Message-ID", ident]):
                    saved = True
                    break
    finally:
        session.close()
    wanted = "server" if saved else "append"
    if saved:
        _say("  The server saved the probe to Sent by itself.")
    else:
        _say("  The server did NOT save the probe to Sent. mail-mcp must save the copy itself.")
    if cfg.save_sent == wanted:
        _say(f"  The config already has save_sent = \"{wanted}\". Nothing to change.")
    else:
        text = path.read_text(encoding="utf-8")
        updated, count = re.subn(r'(?m)^(\s*save_sent\s*=\s*)"[^"]*"', rf'\1"{wanted}"', text)
        if count == 1 and input(f'  Set save_sent = "{wanted}" in {path}? [Y/n]: ').strip().lower() in ("", "y", "yes"):
            path.write_text(updated, encoding="utf-8")
            _say("  Config updated.")
        else:
            _say(f'  Set save_sent = "{wanted}" under [sending] in {path}.')
    _say(f"  The probe message (subject 'mail-mcp probe {token}') is in your Inbox"
         + (" and Sent" if saved else "") + "; delete it whenever you like.")
    return 0


HELP = """\
mail-mcp commands

  mail-mcp help
      Show this list.

  mail-mcp profiles
      List the mailboxes set up on this computer and whether Claude Code knows about each.

  mail-mcp setup --profile "Name"
      Add a mailbox. Asks for the address and app password, tests the login, stores the
      password in the keyring, and offers to connect the mailbox to Claude Code.

  mail-mcp doctor --profile name
      Check a mailbox: logins, what the mail server supports, and which folders are
      Sent, Drafts and Trash. Changes nothing.

  mail-mcp doctor --profile name --probe-sent
      As above, then send one message to yourself (after asking) to learn whether the
      mail server saves sent mail by itself.

  mail-mcp register --profile name
      Add, or re-add, a mailbox's entry and permission rules in Claude Code.

  mail-mcp remove --profile name
      Remove a mailbox from this computer after confirming: its settings, its stored
      password and its Claude Code entries. Mail on the server is not touched.

  mail-mcp serve --profile name
      Run the server. Claude Code runs this itself; you do not need to.

  mail-mcp --version
      Show the version.

The name after --profile is the short form shown by `mail-mcp profiles`, for example
work-mail. A name with spaces needs quotes: --profile "Work Mail".
"""


def cmd_help() -> int:
    _say(HELP)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mail-mcp", description="Local MCP server for a mailbox.")
    parser.add_argument("--version", action="version", version=f"mail-mcp {__version__}")
    sub = parser.add_subparsers(dest="command")
    name_help = 'the name you gave the mailbox, e.g. "Work Mail"; omit for the unnamed default'

    def command(name: str, text: str, required: bool = False):
        added = sub.add_parser(name, help=text)
        added.add_argument("--profile", required=required, help=name_help)
        return added

    command("serve", "run the MCP server on stdio (default)")
    command("setup", "set up a mailbox: store its app password in the keyring and check the login")
    doctor = command("doctor", "check the connection, capabilities and special folders")
    doctor.add_argument("--probe-sent", action="store_true",
                        help="send one message to yourself to learn whether the server saves sent mail")
    command("register", "add a mailbox's server entry and permission rules to Claude Code")
    command("remove", "remove a mailbox from this computer", required=True)
    sub.add_parser("profiles", help="list the mailboxes set up on this computer")
    sub.add_parser("help", help="list the commands with a short description of each")
    args = parser.parse_args(argv)
    profile = getattr(args, "profile", None)
    try:
        if args.command == "help":
            return cmd_help()
        if args.command is None and sys.stdin.isatty():
            # Typed by a person with no command: show the list. Claude Code always passes "serve".
            return cmd_help()
        if args.command == "setup":
            return cmd_setup(profile)
        if args.command == "doctor":
            return cmd_doctor(args.probe_sent, profile)
        if args.command == "register":
            return cmd_register(profile)
        if args.command == "remove":
            return cmd_remove(profile)
        if args.command == "profiles":
            return cmd_profiles()
        return cmd_serve(profile)
    except MailError as exc:
        print(f"mail-mcp: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
