"""Configuration: a TOML file with no secrets in it, plus hard ceilings in code."""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from .errors import MailError

MB = 1024 * 1024
SECURITY_MODES = ("ssl", "starttls", "none")
ROLES = ("sent", "drafts", "trash", "junk", "archive")


def config_path() -> Path:
    override = os.environ.get("MAIL_MCP_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "mail-mcp" / "config.toml"


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "mail-mcp"


def slugify(name: str) -> str:
    """The short, safe form of a mailbox name: 'Work Mail' -> 'work-mail'."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if not slug:
        raise MailError("A mailbox name needs at least one letter or digit.")
    if len(slug) > 30:
        raise MailError("That mailbox name is too long; keep it to 30 characters.")
    return slug


def profile_path(slug: str) -> Path:
    return config_dir() / "profiles" / f"{slug}.toml"


def resolve_path(profile: str | None) -> Path:
    """The settings file for a named mailbox, or the unnamed default one."""
    return profile_path(slugify(profile)) if profile else config_path()


def server_name(slug: str | None) -> str:
    """The name the mailbox is registered under in Claude Code."""
    return f"mail-{slug}" if slug else "mail"


def list_profiles() -> list[tuple[str | None, Path]]:
    """Every mailbox set up on this computer as (slug, settings file); the unnamed one has slug None."""
    found: list[tuple[str | None, Path]] = []
    if config_path().exists():
        found.append((None, config_path()))
    folder = config_dir() / "profiles"
    if folder.is_dir():
        for path in sorted(folder.glob("*.toml")):
            found.append((path.stem, path))
    return found


def default_log_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser() / "mail-mcp" / "actions.jsonl"


def is_loopback(host: str) -> bool:
    name = host.strip().lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name.strip("[]")).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int
    security: str = "ssl"
    tls_verify: bool = True

    def validate(self, label: str) -> None:
        if self.security not in SECURITY_MODES:
            raise MailError(f"[{label}] security must be one of {SECURITY_MODES}, not {self.security!r}.")
        if not is_loopback(self.host):
            # Unencrypted or unverified connections are only ever allowed to a local test server.
            if self.security == "none":
                raise MailError(f"[{label}] security = \"none\" is only allowed for a loopback host.")
            if not self.tls_verify:
                raise MailError(f"[{label}] tls_verify = false is only allowed for a loopback host.")


@dataclass(frozen=True)
class Limits:
    """Per-call limits. Each value is clamped to the ceiling in ``CEILINGS``."""

    search_default: int = 25
    search_max: int = 100
    body_chars_default: int = 12_000
    body_chars_max: int = 50_000
    thread_messages_default: int = 20
    thread_messages_max: int = 50
    thread_chars: int = 30_000
    attachment_chars_default: int = 12_000
    attachment_chars_max: int = 50_000
    attachment_save_bytes: int = 25 * MB
    bulk_uids: int = 50
    outgoing_bytes: int = 25 * MB
    recipients: int = 25
    sends_per_hour: int = 20


CEILINGS = {
    "search_default": 100,
    "search_max": 100,
    "body_chars_default": 50_000,
    "body_chars_max": 50_000,
    "thread_messages_default": 50,
    "thread_messages_max": 50,
    "thread_chars": 60_000,
    "attachment_chars_default": 50_000,
    "attachment_chars_max": 50_000,
    "attachment_save_bytes": 25 * MB,
    "bulk_uids": 200,
    "outgoing_bytes": 80 * MB,
    "recipients": 100,
    "sends_per_hour": 100,
}

# Fixed internal bounds that are not configurable.
MAX_TEXT_PART_FETCH = 2 * MB        # most of one text part we will download to render a body
MAX_ATTACHMENT_TEXT_FETCH = 5 * MB  # most of one attachment we will download to show as text
SEARCH_ALL_FOLDER_CAP = 60          # folders visited by a search across "all"
NETWORK_TIMEOUT = 60                # seconds, IMAP and SMTP sockets


def _limits_from(raw: dict) -> Limits:
    known = {f.name for f in fields(Limits)}
    unknown = set(raw) - known
    if unknown:
        raise MailError(f"[limits] unknown keys: {sorted(unknown)}")
    values = {}
    for name, value in raw.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise MailError(f"[limits] {name} must be a positive integer.")
        values[name] = min(value, CEILINGS[name])
    limits = Limits(**values)
    # A default can never exceed its own maximum.
    fixed = {}
    for stem in ("search", "body_chars", "thread_messages", "attachment_chars"):
        d, m = getattr(limits, f"{stem}_default"), getattr(limits, f"{stem}_max")
        if d > m:
            fixed[f"{stem}_default"] = m
    return Limits(**{**values, **fixed}) if fixed else limits


@dataclass(frozen=True)
class Config:
    email: str
    imap: Endpoint
    smtp: Endpoint
    display_name: str = ""
    label: str = ""              # the name the user gave this mailbox, e.g. "Work Mail"
    password_command: tuple[str, ...] = ()
    folder_overrides: dict[str, str] = field(default_factory=dict)
    save_sent: str = "append"
    outgoing_roots: tuple[Path, ...] = ()
    download_dir: Path = Path("~/Downloads/mail-mcp")
    limits: Limits = field(default_factory=Limits)
    log_path: Path = field(default_factory=default_log_path)

    @property
    def domain(self) -> str:
        return self.email.rsplit("@", 1)[1]

    def validate(self) -> None:
        if self.email.count("@") != 1 or any(c.isspace() for c in self.email):
            raise MailError("[account] email must be a full address such as you@example.com.")
        self.imap.validate("imap")
        self.smtp.validate("smtp")
        if self.save_sent not in ("append", "server"):
            raise MailError('[sending] save_sent must be "append" or "server".')
        bad = set(self.folder_overrides) - set(ROLES)
        if bad:
            raise MailError(f"[folders] unknown keys: {sorted(bad)}. Allowed: {list(ROLES)}.")


DEFAULT_OUTGOING_ROOTS = ("~/Documents", "~/Downloads", "~/Desktop")


def _endpoint(raw: dict, label: str, default_port: int) -> Endpoint:
    if "host" not in raw:
        raise MailError(f"[{label}] host is missing.")
    return Endpoint(
        host=str(raw["host"]),
        port=int(raw.get("port", default_port)),
        security=str(raw.get("security", "ssl")),
        tls_verify=bool(raw.get("tls_verify", True)),
    )


def from_dict(raw: dict) -> Config:
    account = raw.get("account", {})
    if "email" not in account:
        raise MailError("[account] email is missing.")
    command = account.get("password_command", ())
    if isinstance(command, str):
        command = shlex.split(command)
    attachments = raw.get("attachments", {})
    roots = attachments.get("outgoing_roots", DEFAULT_OUTGOING_ROOTS)
    log = raw.get("log", {})
    cfg = Config(
        email=str(account["email"]).strip(),
        display_name=str(account.get("display_name", "")).strip(),
        label=" ".join(str(account.get("label", "")).split())[:60],
        password_command=tuple(str(part) for part in command),
        imap=_endpoint(raw.get("imap", {}), "imap", 993),
        smtp=_endpoint(raw.get("smtp", {}), "smtp", 465),
        folder_overrides={k: str(v) for k, v in raw.get("folders", {}).items()},
        save_sent=str(raw.get("sending", {}).get("save_sent", "append")),
        outgoing_roots=tuple(Path(str(p)).expanduser() for p in roots),
        download_dir=Path(str(attachments.get("download_dir", "~/Downloads/mail-mcp"))).expanduser(),
        limits=_limits_from(raw.get("limits", {})),
        log_path=Path(str(log["path"])).expanduser() if "path" in log else default_log_path(),
    )
    cfg.validate()
    return cfg


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        raise MailError(
            f"mail-mcp is not set up yet: {path} does not exist. "
            "Ask the user to run `mail-mcp setup` in a terminal."
        )
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise MailError(f"{path} is not valid TOML: {exc}") from exc
    return from_dict(raw)


TEMPLATE = """\
# mail-mcp configuration. No password belongs in this file.
# The app password lives in the system keyring; store it with `mail-mcp setup`.

[account]
email = {email}
display_name = {display_name}
# The name you call this mailbox by. Claude is told it, and asks which mailbox you mean when unsure.
label = {label}
# Only if this machine has no keyring: a command that prints the password.
# password_command = ["pass", "show", "mail/app-password"]

[imap]
host = {imap_host}
port = {imap_port}
security = "ssl"

[smtp]
host = {smtp_host}
port = {smtp_port}
security = "ssl"

[folders]
# Normally discovered from the server. Set one only if `mail-mcp doctor` says it could not be resolved.
# sent = "Sent"
# drafts = "Drafts"
# trash = "Trash"

[sending]
# "append": after sending, save a copy to Sent (skipped if the server already saved one).
# "server": the server saves sent mail itself. `mail-mcp doctor --probe-sent` tells you which applies.
save_sent = "append"

[attachments]
# Files may only be attached from these folders (hidden paths are always refused).
outgoing_roots = ["~/Documents", "~/Downloads", "~/Desktop"]
# Attachments saved from mail land here.
download_dir = "~/Downloads/mail-mcp"

[limits]
# Defaults shown. Values above the built-in ceilings are clamped.
# search_default = 25
# body_chars_default = 12000
# bulk_uids = 50
# recipients = 25
# sends_per_hour = 20
"""


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write_template(path: Path, *, email: str, display_name: str, imap_host: str, imap_port: int,
                   smtp_host: str, smtp_port: int, label: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = TEMPLATE.format(
        email=_toml_str(email),
        display_name=_toml_str(display_name),
        label=_toml_str(label),
        imap_host=_toml_str(imap_host),
        imap_port=imap_port,
        smtp_host=_toml_str(smtp_host),
        smtp_port=smtp_port,
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
