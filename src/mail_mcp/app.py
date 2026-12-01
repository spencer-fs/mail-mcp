"""Shared state for the tools, and the decorators that classify every tool.

Each tool is exactly one of:
  read    changes nothing;
  change  changes the mailbox (or writes a local file) in a way that can be undone;
  send    sends mail.
``change`` and ``send`` tools run inside an action-log entry that the decorator opens, so a
tool cannot forget to log. A test asserts that every registered tool carries one of the marks.
"""

from __future__ import annotations

import contextvars
import functools
import threading
from collections import OrderedDict
from typing import Callable

from . import config as config_module
from . import credentials
from .actionlog import Action, ActionLog
from .config import Config
from .imap_session import MailSession

READ, CHANGE, SEND = "read", "change", "send"
BODY_CACHE_ENTRIES = 16

_current_action: contextvars.ContextVar[Action | None] = contextvars.ContextVar("mail_mcp_action", default=None)


class App:
    def __init__(self, cfg_loader: Callable[[], Config] = config_module.load,
                 password_provider: Callable[[], str] | None = None):
        self._cfg_loader = cfg_loader
        self._password_provider = password_provider
        self._cfg: Config | None = None
        self._session: MailSession | None = None
        self._log: ActionLog | None = None
        self._lock = threading.Lock()
        # Rendered bodies keyed by (folder, uidvalidity, uid). A UID's content never changes,
        # so paging through a long message does not re-download or re-sanitise it.
        self.body_cache: OrderedDict = OrderedDict()

    @property
    def cfg(self) -> Config:
        with self._lock:
            if self._cfg is None:
                self._cfg = self._cfg_loader()
            return self._cfg

    def password(self) -> str:
        if self._password_provider is not None:
            return self._password_provider()
        return credentials.get_password(self.cfg)

    @property
    def session(self) -> MailSession:
        cfg = self.cfg
        with self._lock:
            if self._session is None:
                self._session = MailSession(cfg, self.password)
            return self._session

    @property
    def log(self) -> ActionLog:
        cfg = self.cfg
        with self._lock:
            if self._log is None:
                self._log = ActionLog(cfg.log_path, cfg.email)
            return self._log

    def cache_body(self, key: tuple, value: tuple) -> None:
        self.body_cache[key] = value
        self.body_cache.move_to_end(key)
        while len(self.body_cache) > BODY_CACHE_ENTRIES:
            self.body_cache.popitem(last=False)

    def close(self) -> None:
        if self._session is not None:
            self._session.close()


def current_action() -> Action:
    act = _current_action.get()
    if act is None:   # pragma: no cover - a programming error, not a runtime condition
        raise RuntimeError("no action is open; the tool is missing its @logged decorator")
    return act


def read_only(fn):
    fn._mail_kind = READ
    return fn


def logged(kind: str):
    """Mark a tool as ``change`` or ``send`` and run it inside an action-log entry."""
    assert kind in (CHANGE, SEND)

    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(self, **kwargs):
            with self.app.log.action(fn.__name__, kind, kwargs) as act:
                token = _current_action.set(act)
                try:
                    result = fn(self, **kwargs)
                finally:
                    _current_action.reset(token)
            if act.log_failed:
                result += (
                    "\n\nWARNING: this action was carried out but its outcome could not be written "
                    "to the action log. Tell the user."
                )
            return result

        wrapper._mail_kind = kind
        return wrapper

    return decorate
