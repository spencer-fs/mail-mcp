"""Helpers for picking tool results apart in tests."""

import json
import re
from email import policy
from email.parser import BytesParser

FENCE = re.compile(r"<<<EXTERNAL_EMAIL_CONTENT ([0-9a-f]{16})>>>\n(.*)\n<<<END_EXTERNAL_EMAIL_CONTENT \1>>>", re.S)


def fenced(result: str) -> str:
    """The email-derived part of a result."""
    match = FENCE.search(result)
    assert match, f"no fenced block in: {result!r}"
    return match.group(2)


def trusted(result: str) -> str:
    """The server-written part of a result."""
    return result.split("<<<EXTERNAL_EMAIL_CONTENT", 1)[0]


def records(result: str) -> list[dict]:
    return [json.loads(line) for line in fenced(result).splitlines() if line.startswith("{")]


def log_lines(cfg) -> list[dict]:
    if not cfg.log_path.exists():
        return []
    return [json.loads(line) for line in cfg.log_path.read_text(encoding="utf-8").splitlines() if line]


def parsed(raw: bytes):
    return BytesParser(policy=policy.default).parsebytes(raw)


def body_text(msg) -> str:
    """The plain-text body of a parsed message, with line endings normalised."""
    return msg.get_body().get_content().replace("\r\n", "\n")
