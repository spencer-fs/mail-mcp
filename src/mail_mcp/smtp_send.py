"""Handing a finished message to the SMTP server. One connection per message, no retries."""

from __future__ import annotations

import smtplib
from email.message import EmailMessage

from .config import NETWORK_TIMEOUT, Config
from .errors import MailError
from .imap_session import tls_context


def _open(cfg: Config) -> smtplib.SMTP:
    endpoint = cfg.smtp
    # "localhost" as the greeting name keeps this machine's hostname out of mail headers.
    if endpoint.security == "ssl":
        return smtplib.SMTP_SSL(endpoint.host, endpoint.port, local_hostname="localhost",
                                timeout=NETWORK_TIMEOUT, context=tls_context(endpoint))
    smtp = smtplib.SMTP(endpoint.host, endpoint.port, local_hostname="localhost", timeout=NETWORK_TIMEOUT)
    if endpoint.security == "starttls":
        smtp.starttls(context=tls_context(endpoint))
    return smtp


def check_login(cfg: Config, password: str) -> dict:
    """Log in without sending anything. Used by `mail-mcp setup` and `doctor`."""
    try:
        smtp = _open(cfg)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"Could not connect to {cfg.smtp.host}:{cfg.smtp.port} ({_why(exc)}).") from exc
    try:
        smtp.login(cfg.email, password)
        return {"max_size": int(smtp.esmtp_features.get("size") or 0) or None}
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError("The SMTP server rejected the login.") from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"SMTP login failed ({type(exc).__name__}).") from exc
    finally:
        _quit(smtp)


def deliver(cfg: Config, password: str, msg: EmailMessage, recipients: list[str]) -> dict[str, str]:
    """Send ``msg`` to ``recipients``. Returns the recipients the server refused, with reasons.

    Raises ``MailError`` saying clearly whether the message definitely did not go out or
    whether that is unknown, because a caller must never blindly resend.
    """
    try:
        smtp = _open(cfg)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(
            f"Not sent: could not connect to {cfg.smtp.host}:{cfg.smtp.port} ({_why(exc)})."
        ) from exc
    try:
        try:
            smtp.login(cfg.email, password)
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("Not sent: the SMTP server rejected the login.") from exc
        except (OSError, smtplib.SMTPException) as exc:
            raise MailError(f"Not sent: SMTP login failed ({type(exc).__name__}).") from exc
        try:
            refused = smtp.send_message(msg, from_addr=cfg.email, to_addrs=recipients)
        except smtplib.SMTPRecipientsRefused as exc:
            reasons = "; ".join(f"{addr}: {_reason(why)}" for addr, why in exc.recipients.items())
            raise MailError(f"Not sent: the server refused every recipient ({reasons}).") from exc
        except smtplib.SMTPSenderRefused as exc:
            raise MailError(f"Not sent: the server refused the sender address ({_reason((exc.smtp_code, exc.smtp_error))}).") from exc
        except smtplib.SMTPDataError as exc:
            raise MailError(f"Not sent: the server rejected the message ({_reason((exc.smtp_code, exc.smtp_error))}).") from exc
        except (smtplib.SMTPServerDisconnected, OSError) as exc:
            raise MailError(
                "The connection dropped while the message was being handed over. It is NOT KNOWN "
                "whether it was sent. Do not send it again; tell the user and let them check."
            ) from exc
        except smtplib.SMTPException as exc:
            raise MailError(f"Not sent: SMTP error ({type(exc).__name__}).") from exc
        return {addr: _reason(why) for addr, why in refused.items()}
    finally:
        _quit(smtp)


def _why(exc: Exception) -> str:
    """Why a connection failed, including what the server said when it answered but refused."""
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"{type(exc).__name__}: the server answered {_reason((exc.smtp_code, exc.smtp_error))}; often temporary, try again in a minute"
    return type(exc).__name__


def _reason(why) -> str:
    code, text = why if isinstance(why, tuple) and len(why) == 2 else ("", why)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return f"{code} {text}".strip()[:200]


def _quit(smtp: smtplib.SMTP) -> None:
    try:
        smtp.quit()
    except Exception:
        try:
            smtp.close()
        except Exception:
            pass
