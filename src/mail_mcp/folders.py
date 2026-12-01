"""Working out which real folder plays each special role (Sent, Drafts, Trash, ...).

Order of trust: an explicit config override, then the server's SPECIAL-USE flags
(RFC 6154), then a short list of conventional names. Anything ambiguous stays
unresolved, and the tools that need that role refuse to run rather than guess.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import ROLES

FLAG_ROLES = {
    "\\sent": "sent",
    "\\drafts": "drafts",
    "\\trash": "trash",
    "\\junk": "junk",
    "\\archive": "archive",
}

NAME_GUESSES = {
    "sent": ("sent", "sent items", "sent messages", "sent mail"),
    "drafts": ("drafts", "draft"),
    "trash": ("trash", "deleted items", "deleted messages", "bin"),
    "junk": ("junk", "spam", "junk e-mail", "junk email", "bulk mail"),
    "archive": ("archive", "archives"),
}


@dataclass(frozen=True)
class Folder:
    name: str
    delimiter: str | None
    flags: tuple[str, ...]

    @property
    def selectable(self) -> bool:
        lowered = {f.lower() for f in self.flags}
        return "\\noselect" not in lowered and "\\nonexistent" not in lowered

    @property
    def is_inbox(self) -> bool:
        return self.name.upper() == "INBOX"


@dataclass(frozen=True)
class Resolution:
    roles: dict[str, str]        # role -> folder name
    sources: dict[str, str]      # role -> "config" | "special-use" | "name"
    problems: dict[str, str]     # role -> why it could not be resolved

    def role_of(self, folder_name: str) -> str | None:
        if folder_name.upper() == "INBOX":
            return "inbox"
        for role, name in self.roles.items():
            if name == folder_name:
                return role
        return None

    def require(self, role: str) -> str:
        from .errors import MailError

        if role in self.roles:
            return self.roles[role]
        reason = self.problems.get(role, "the server does not mark one and no conventional name matched")
        raise MailError(
            f"The {role.capitalize()} folder could not be identified: {reason}. "
            f"Set `{role} = \"<folder name>\"` under [folders] in the mail-mcp config, then retry."
        )


def _leaf(folder: Folder) -> str:
    """The folder's own name without parents, and without a personal-namespace 'INBOX' prefix."""
    name = folder.name
    if folder.delimiter and folder.delimiter in name:
        parent, leaf = name.rsplit(folder.delimiter, 1)
        # Only a direct child of INBOX counts as top-level (servers with an "INBOX." prefix).
        return leaf if parent.upper() == "INBOX" else name
    return name


def sent_folders(folders: list[Folder], resolution: Resolution) -> list[str]:
    """Every folder that holds sent mail: the identified Sent folder first, then any others
    with a conventional name. Mailboxes used from several mail clients often have more than
    one ("Sent", "Sent Items", "Sent Messages"), and a conversation's replies can be in any."""
    names = [resolution.roles["sent"]] if "sent" in resolution.roles else []
    for folder in folders:
        if folder.selectable and not folder.is_inbox and _leaf(folder).lower() in NAME_GUESSES["sent"]:
            if folder.name not in names:
                names.append(folder.name)
    return names


def resolve(folders: list[Folder], overrides: dict[str, str]) -> Resolution:
    roles: dict[str, str] = {}
    sources: dict[str, str] = {}
    problems: dict[str, str] = {}
    by_name = {f.name: f for f in folders}

    for role in ROLES:
        if role in overrides:
            wanted = overrides[role]
            if wanted in by_name and by_name[wanted].selectable:
                roles[role], sources[role] = wanted, "config"
            else:
                problems[role] = f"the configured folder {wanted!r} does not exist on the server"
            continue

        flagged = [f for f in folders if f.selectable and any(FLAG_ROLES.get(x.lower()) == role for x in f.flags)]
        if len(flagged) == 1:
            roles[role], sources[role] = flagged[0].name, "special-use"
            continue
        if len(flagged) > 1:
            names = ", ".join(repr(f.name) for f in flagged)
            problems[role] = f"more than one folder is marked for this role ({names})"
            continue

        guesses = NAME_GUESSES[role]
        named = [f for f in folders if f.selectable and not f.is_inbox and _leaf(f).lower() in guesses]
        if len(named) == 1:
            roles[role], sources[role] = named[0].name, "name"
        elif len(named) > 1:
            names = ", ".join(repr(f.name) for f in named)
            problems[role] = f"several folders look like candidates ({names})"

    # One folder can never fill two roles; if that happened, trust neither guess.
    seen: dict[str, str] = {}
    for role in list(roles):
        name = roles[role]
        if name in seen:
            other = seen[name]
            for clash in (role, other):
                if sources.get(clash) != "config":
                    roles.pop(clash, None)
                    sources.pop(clash, None)
                    problems[clash] = f"folder {name!r} matched more than one role"
        else:
            seen[name] = role
    return Resolution(roles, sources, problems)
