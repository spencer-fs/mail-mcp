"""One IMAP connection per process, with the checks that keep actions on the right message.

Rules enforced here:
  * every command addresses messages by UID (IMAPClient's default), never by sequence number;
  * a caller that names a message passes the UIDVALIDITY it was given, and a mismatch aborts;
  * a rejected login is never retried by this process, so a wrong password cannot turn into
    a string of failures that gets the IP address blocked;
  * a dropped connection is detected before a tool starts work (NOOP), not papered over
    half-way through a change.
"""

from __future__ import annotations

import ssl
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

from imapclient import IMAPClient
from imapclient.exceptions import (
    CapabilityError,
    IMAPClientAbortError,
    IMAPClientError,
    IMAPClientReadOnlyError,
    LoginError,
)

from .config import NETWORK_TIMEOUT, Config, Endpoint
from .errors import MailError
from .folders import Folder, Resolution, resolve

NOOP_AFTER_IDLE = 20     # seconds without traffic before a liveness check
IDLE_CLOSE = 300         # seconds without traffic before the connection is released


def tls_context(endpoint: Endpoint) -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if not endpoint.tls_verify:
        # Endpoint.validate() only permits this for a loopback test server.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _server_text(exc: Exception) -> str:
    text = str(exc)
    if text.startswith("b'") or text.startswith('b"'):
        text = text[2:-1]
    return text.strip()[:300]


class MailSession:
    def __init__(self, cfg: Config, password_provider: Callable[[], str], idle_close: float = IDLE_CLOSE):
        self.cfg = cfg
        self._password_provider = password_provider
        self._idle_close = idle_close
        self._lock = threading.RLock()
        self._client: IMAPClient | None = None
        self._caps: frozenset[str] = frozenset()
        self._folders: list[Folder] | None = None
        self._resolution: Resolution | None = None
        self._last_used = 0.0
        self._timer: threading.Timer | None = None
        self._auth_rejected = False

    # ---- connection lifecycle -------------------------------------------------

    def _connect(self) -> None:
        if self._auth_rejected:
            raise MailError(
                "The mail server rejected the login earlier in this session, so no further attempts "
                "are being made. Ask the user to fix the app password with `mail-mcp setup` and "
                "restart the MCP server."
            )
        endpoint = self.cfg.imap
        password = self._password_provider()
        context = tls_context(endpoint) if endpoint.security != "none" else None
        try:
            client = IMAPClient(
                endpoint.host,
                endpoint.port,
                ssl=endpoint.security == "ssl",
                ssl_context=context if endpoint.security == "ssl" else None,
                timeout=NETWORK_TIMEOUT,
            )
        except (OSError, IMAPClientError) as exc:
            raise MailError(
                f"Could not connect to {endpoint.host}:{endpoint.port} ({type(exc).__name__})."
            ) from exc
        try:
            if endpoint.security == "starttls":
                client.starttls(context)
            client.login(self.cfg.email, password)
        except LoginError as exc:
            self._auth_rejected = True
            _quiet_close(client)
            raise MailError(
                "The mail server rejected the login. Check the app password (`mail-mcp setup`). "
                "No retry will be attempted."
            ) from exc
        except (OSError, IMAPClientError) as exc:
            _quiet_close(client)
            raise MailError(f"Connecting to the mail server failed ({type(exc).__name__}).") from exc
        finally:
            del password
        self._client = client
        self._caps = frozenset(c.decode("ascii", "replace").upper() for c in client.capabilities())
        self._folders = None
        self._resolution = None

    def _drop(self, logout: bool = False) -> None:
        client, self._client = self._client, None
        self._folders = None
        self._resolution = None
        if client is not None:
            if logout:
                try:
                    client.logout()
                    return
                except Exception:
                    pass
            _quiet_close(client)

    def _ensure(self) -> IMAPClient:
        if self._client is not None and time.monotonic() - self._last_used > NOOP_AFTER_IDLE:
            try:
                self._client.noop()
            except Exception:
                self._drop()
        if self._client is None:
            self._connect()
        assert self._client is not None
        return self._client

    def _arm_idle_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self._idle_close <= 0:
            return
        self._timer = threading.Timer(self._idle_close, self._close_if_idle)
        self._timer.daemon = True
        self._timer.start()

    def _close_if_idle(self) -> None:
        with self._lock:
            if self._client is not None and time.monotonic() - self._last_used >= self._idle_close - 1:
                self._drop(logout=True)

    def close(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._drop(logout=True)

    def reset(self) -> None:
        """Forget a connection that is known to be broken; the next call reconnects."""
        with self._lock:
            self._drop()

    @contextmanager
    def use(self) -> Iterator[IMAPClient]:
        """Hold the connection for one tool call, translating failures into ``MailError``."""
        with self._lock:
            client = self._ensure()
            try:
                yield client
            except MailError:
                raise
            except IMAPClientReadOnlyError as exc:
                raise MailError("The folder is read-only on the server, so the change was not made.") from exc
            except (IMAPClientAbortError, OSError) as exc:
                self._drop()
                raise MailError(
                    "The connection to the mail server was lost during this call. If it was a change, "
                    "its outcome is unknown: search again to see the current state before repeating it."
                ) from exc
            except CapabilityError as exc:
                raise MailError(f"The mail server does not support this operation: {_server_text(exc)}") from exc
            except IMAPClientError as exc:
                raise MailError(f"The mail server refused the request: {_server_text(exc)}") from exc
            finally:
                self._last_used = time.monotonic()
                self._arm_idle_timer()

    # ---- helpers used inside `use()` -------------------------------------------

    def has(self, capability: str) -> bool:
        return capability.upper() in self._caps

    @property
    def capabilities(self) -> frozenset[str]:
        return self._caps

    def select(self, client: IMAPClient, folder: str, uidvalidity: int | None = None,
               readonly: bool = True) -> dict:
        """Open a folder and, when the caller named messages in it, confirm its UIDVALIDITY."""
        try:
            info = client.select_folder(folder, readonly=readonly)
        except IMAPClientAbortError:
            raise
        except IMAPClientError as exc:
            raise MailError(f"Folder {folder!r} could not be opened: {_server_text(exc)}") from exc
        actual = int(info.get(b"UIDVALIDITY", 0))
        if uidvalidity is not None and actual != int(uidvalidity):
            raise MailError(
                f"UIDVALIDITY mismatch for folder {folder!r}: the caller supplied {uidvalidity} but the "
                f"server reports {actual}. The folder's message numbers have changed, so nothing was "
                "done. Run search_messages again and use the new values."
            )
        return {
            "uidvalidity": actual,
            "exists": int(info.get(b"EXISTS", 0)),
            "uidnext": int(info[b"UIDNEXT"]) if b"UIDNEXT" in info else None,
        }

    def folders(self, client: IMAPClient, refresh: bool = False) -> list[Folder]:
        if self._folders is None or refresh:
            listed = []
            for flags, delimiter, name in client.list_folders():
                listed.append(Folder(
                    name=name if isinstance(name, str) else name.decode("utf-8", "replace"),
                    delimiter=delimiter.decode("ascii", "replace") if isinstance(delimiter, bytes) else delimiter,
                    flags=tuple(f.decode("ascii", "replace") if isinstance(f, bytes) else str(f) for f in flags),
                ))
            self._folders = listed
            self._resolution = None
        return self._folders

    def special(self, client: IMAPClient) -> Resolution:
        if self._resolution is None:
            self._resolution = resolve(self.folders(client), self.cfg.folder_overrides)
        return self._resolution

    def invalidate_folders(self) -> None:
        self._folders = None
        self._resolution = None

    @staticmethod
    def clear_code(client: IMAPClient, code: str) -> None:
        """Discard a stale response code (COPYUID, APPENDUID) left from an earlier command."""
        client._imap.response(code)

    @staticmethod
    def pop_code(client: IMAPClient, code: str) -> str | None:
        """Return the argument of a bracketed response code from the last command, if any."""
        _, data = client._imap.response(code)
        if not data or data[-1] is None:
            return None
        value = data[-1]
        return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)


def _quiet_close(client: IMAPClient) -> None:
    try:
        client.shutdown()
    except Exception:
        pass


def parse_uid_set(text: str) -> list[int]:
    """Expand an IMAP UID set such as ``3:5,9`` into ``[3, 4, 5, 9]``."""
    out: list[int] = []
    for piece in text.split(","):
        piece = piece.strip()
        if not piece:
            continue
        if ":" in piece:
            a, b = piece.split(":", 1)
            lo, hi = sorted((int(a), int(b)))
            out.extend(range(lo, hi + 1))
        else:
            out.append(int(piece))
    return out
