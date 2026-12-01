"""App-password storage.

The password lives in the Secret Service (GNOME Keyring, KWallet) and nowhere else.
The backend is chosen explicitly so the ``keyring`` library can never fall back to a
plaintext file backend that happens to be installed. When no keyring exists the only
alternative is an explicit ``password_command`` in the config, which names a command
and holds no secret itself.
"""

from __future__ import annotations

import subprocess

from .config import Config
from .errors import MailError

SERVICE = "mail-mcp"

# Tests replace this with an in-memory object exposing get/set/delete_password.
_backend_override = None


def _backend():
    if _backend_override is not None:
        return _backend_override
    try:
        from keyring.backends import SecretService, kwallet
    except Exception as exc:  # pragma: no cover - import failure is environmental
        raise MailError(f"The keyring library could not be loaded: {type(exc).__name__}.") from exc
    for cls in (SecretService.Keyring, kwallet.DBusKeyring):
        try:
            if cls.viable:
                return cls()
        except Exception:
            continue
    raise MailError(
        "No system keyring is available (no Secret Service or KWallet on the session bus). "
        "Either run this where a keyring is unlocked, or set [account] password_command in the "
        "config to a command that prints the app password (for example `pass` or `systemd-creds`)."
    )


def keyring_available() -> bool:
    try:
        _backend()
        return True
    except MailError:
        return False


def store_password(email: str, password: str) -> None:
    try:
        _backend().set_password(SERVICE, email, password)
    except MailError:
        raise
    except Exception as exc:
        raise MailError(f"The keyring refused to store the password: {type(exc).__name__}.") from exc


def delete_password(email: str) -> None:
    try:
        _backend().delete_password(SERVICE, email)
    except MailError:
        raise
    except Exception as exc:
        raise MailError(f"The keyring could not delete the password: {type(exc).__name__}.") from exc


def _from_command(command: tuple[str, ...]) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(f"password_command could not be run: {type(exc).__name__}.") from exc
    if done.returncode != 0:
        # stderr is deliberately not echoed: it could contain anything.
        raise MailError(f"password_command exited with status {done.returncode}.")
    password = done.stdout.rstrip("\r\n")
    if not password:
        raise MailError("password_command printed nothing.")
    return password


def get_password(cfg: Config) -> str:
    """Return the app password. The caller must not log or return it."""
    if cfg.password_command:
        return _from_command(cfg.password_command)
    try:
        password = _backend().get_password(SERVICE, cfg.email)
    except MailError:
        raise
    except Exception as exc:
        raise MailError(
            f"The keyring could not be read ({type(exc).__name__}). It may be locked; unlock it and retry."
        ) from exc
    if not password:
        raise MailError(
            f"No app password is stored for {cfg.email}. Ask the user to run `mail-mcp setup` in a terminal."
        )
    return password
