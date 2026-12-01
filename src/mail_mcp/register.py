"""Telling Claude Code about a mailbox: the server entry and the permission rules.

The server entry is added through the `claude` command when one can be found, because that
is the supported way to change Claude Code's own config. The permission rules live in the
user's settings file and are merged in here: the read and reversible tools are allowed by
name, the four send tools are set to always ask. Nothing is written without the caller
having shown the user what will change.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import MailError


def tool_names() -> tuple[list[str], list[str]]:
    """(tools that may run without asking, tools that must always ask)."""
    from .server import ALL_TOOLS, SEND_TOOLS

    return [t for t in ALL_TOOLS if t not in SEND_TOOLS], list(SEND_TOOLS)


def rules(server: str) -> tuple[list[str], list[str]]:
    allow, ask = tool_names()
    return [f"mcp__{server}__{t}" for t in allow], [f"mcp__{server}__{t}" for t in ask]


def claude_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override).expanduser() if override else Path.home() / ".claude"


def settings_path() -> Path:
    return claude_dir() / "settings.json"


def claude_json_path() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override).expanduser() / ".claude.json" if override else Path.home() / ".claude.json"


def server_command(profile: str | None) -> tuple[str, list[str]]:
    script = Path(sys.executable).parent / "mail-mcp"
    args = ["serve"] + (["--profile", profile] if profile else [])
    if script.exists():
        return str(script), args
    return sys.executable, ["-m", "mail_mcp.cli", *args]


# ------------------------------------------------------------------ permission rules

def _load_settings() -> dict:
    path = settings_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MailError(f"{path} could not be read as JSON ({type(exc).__name__}); it was left untouched.") from exc
    if not isinstance(data, dict):
        raise MailError(f"{path} does not hold a JSON object; it was left untouched.")
    return data


def _save_settings(data: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".mail-mcp-tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _lists(data: dict) -> dict:
    permissions = data.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise MailError(f"The permissions section of {settings_path()} is not an object; it was left untouched.")
    for key in ("allow", "ask"):
        if not isinstance(permissions.setdefault(key, []), list):
            raise MailError(f"permissions.{key} in {settings_path()} is not a list; it was left untouched.")
    return permissions


def add_rules(server: str) -> None:
    """Allow the everyday tools of ``server`` and make its send tools always ask. Other rules are kept."""
    data = _load_settings()
    permissions = _lists(data)
    allow, ask = rules(server)
    # A send tool must never end up allowed; "ask" wins anyway, but keep the file honest.
    permissions["allow"] = [r for r in permissions["allow"] if r not in ask]
    for rule in allow:
        if rule not in permissions["allow"]:
            permissions["allow"].append(rule)
    for rule in ask:
        if rule not in permissions["ask"]:
            permissions["ask"].append(rule)
    _save_settings(data)


def remove_rules(server: str) -> int:
    """Drop every rule that names a tool of ``server``. Returns how many were removed."""
    if not settings_path().exists():
        return 0
    data = _load_settings()
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        return 0
    prefix = f"mcp__{server}__"
    removed = 0
    for key in ("allow", "ask", "deny"):
        current = permissions.get(key)
        if isinstance(current, list):
            kept = [r for r in current if not (isinstance(r, str) and (r.startswith(prefix) or r == f"mcp__{server}"))]
            removed += len(current) - len(kept)
            permissions[key] = kept
    if removed:
        _save_settings(data)
    return removed


def has_rules(server: str) -> bool:
    try:
        permissions = _load_settings().get("permissions", {})
    except MailError:
        return False
    allow, ask = rules(server)
    return (isinstance(permissions, dict) and set(allow) <= set(permissions.get("allow", []))
            and set(ask) <= set(permissions.get("ask", [])))


# ------------------------------------------------------------------ server entry

def find_claude_cli() -> str | None:
    """The `claude` command: on PATH, or the one the desktop app keeps for itself."""
    found = shutil.which("claude")
    if found:
        return found
    bundled = sorted((Path.home() / ".config" / "Claude" / "claude-code").glob("*/*/claude"))
    return str(bundled[-1]) if bundled else None


def registered_servers() -> dict:
    """Mail servers Claude Code knows about at user level: name -> entry. Read-only."""
    try:
        data = json.loads(claude_json_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else {}


def _run(command: list[str]) -> None:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(f"The claude command could not be run ({type(exc).__name__}).") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()[-1:] or ["no output"]
        raise MailError(f"The claude command failed: {detail[0][:200]}")


def add_server(cli: str, server: str, profile: str | None) -> None:
    command, args = server_command(profile)
    if server in registered_servers():
        _run([cli, "mcp", "remove", server, "-s", "user"])
    _run([cli, "mcp", "add", "--transport", "stdio", "--scope", "user", server, "--", command, *args])


def remove_server(cli: str, server: str) -> bool:
    if server not in registered_servers():
        return False
    _run([cli, "mcp", "remove", server, "-s", "user"])
    return True


def manual_command(server: str, profile: str | None) -> str:
    command, args = server_command(profile)
    return " ".join(["claude", "mcp", "add", "--transport", "stdio", "--scope", "user", server, "--", command, *args])
