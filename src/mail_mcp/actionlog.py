"""Append-only record of everything that changes the mailbox or sends mail.

Each action writes two JSON lines sharing an id: the intent before anything happens and
the outcome after. If the intent line cannot be written the action does not run, so there
is never a change without a trace. Message bodies are not stored; a length and hash are.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .errors import MailError

MAX_BYTES = 10 * 1024 * 1024
KEEP_ROTATED = 5
_TAIL_BYTES = 512 * 1024


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def digest(text: str | bytes) -> str:
    data = text.encode("utf-8", "replace") if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def summarise_params(params: dict) -> dict:
    """Parameters as logged: free text is replaced by its size and hash."""
    out = {}
    for key, value in params.items():
        if key == "body" and isinstance(value, str):
            out[key] = {"chars": len(value), "sha256": digest(value)}
        elif hasattr(value, "model_dump"):
            out[key] = value.model_dump()
        else:
            out[key] = value
    return out


class Action:
    def __init__(self, action_id: str):
        self.id = action_id
        self.details: dict = {}
        self.log_failed = False

    def detail(self, **values) -> None:
        self.details.update(values)


class ActionLog:
    def __init__(self, path: Path, account: str, max_bytes: int = MAX_BYTES):
        self.path = Path(path)
        self.account = account
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size < self.max_bytes:
                return
        except FileNotFoundError:
            return
        for index in range(KEEP_ROTATED - 1, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{index}")
            if older.exists():
                older.replace(self.path.with_name(f"{self.path.name}.{index + 1}"))
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))

    def write(self, record: dict) -> None:
        line = json.dumps({"ts": _now(), "account": self.account, **record}, ensure_ascii=False, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                self._rotate_if_needed()
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, (line + "\n").encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                os.close(lock_fd)

    @contextmanager
    def action(self, tool: str, kind: str, params: dict) -> Iterator[Action]:
        act = Action(secrets.token_hex(6))
        base = {"id": act.id, "tool": tool, "kind": kind}
        try:
            self.write({**base, "phase": "intent", "params": summarise_params(params)})
        except OSError as exc:
            raise MailError(
                f"The action log at {self.path} could not be written ({type(exc).__name__}), so the "
                "action was not carried out. Nothing was changed."
            ) from exc
        outcome: dict = {**base, "phase": "outcome"}
        try:
            yield act
        except BaseException as exc:
            outcome.update(ok=False, error=str(exc) if isinstance(exc, MailError) else type(exc).__name__)
            raise
        else:
            outcome.update(ok=True)
        finally:
            outcome["details"] = act.details
            try:
                self.write(outcome)
            except OSError as exc:
                act.log_failed = True
                print(f"mail-mcp: could not write action log outcome: {type(exc).__name__}", file=sys.stderr)

    def recent_sends(self, window_seconds: int = 3600) -> int:
        """How many messages this mailbox sent in the last hour, according to the log."""
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - _TAIL_BYTES))
                tail = handle.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=window_seconds)
        count = 0
        for line in tail.splitlines():
            try:
                entry = json.loads(line)
                if (
                    entry.get("phase") == "outcome"
                    and entry.get("kind") == "send"
                    and entry.get("account") == self.account
                    and entry.get("details", {}).get("sent")
                    and datetime.fromisoformat(entry["ts"]) >= cutoff
                ):
                    count += 1
            except (ValueError, KeyError, TypeError):
                continue
        return count
