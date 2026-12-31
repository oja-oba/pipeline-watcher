"""Redaction: remove secrets and personal data from text before it is logged.

Two layers:
  1. Known values: the exact value of every secret-looking setting in the environment
     (.env is loaded into it), so a log that echoes your own token is caught even if
     the token has an unusual shape.
  2. Patterns: well-known token formats, credentials in URLs, key=value secrets,
     private keys and email addresses.

Every match becomes [REDACTED:<kind>], so you can still count how often each kind appeared.
"""

import os
import re

# Order matters: multi-line and URL forms first, so later patterns don't half-match them.
PATTERNS: list[tuple[str, re.Pattern]] = [
    ("private_key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("url_credentials", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("gitlab_token", re.compile(r"\bgl(?:pat|dt|ptt|rt|cbt|soat|ft|imt|agent)-[A-Za-z0-9_\-]{20,}")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("auth_header", re.compile(
        r"(?i)(?<=authorization)(\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?[^\s'\"]+")),
    ("secret_value", re.compile(
        r"(?i)(?<![A-Za-z0-9])((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
        r"[A-Za-z0-9_]*)(\s*[:=]\s*)(['\"]?)([^\s'\"&,;]{4,})")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}\b")),
]

SECRET_ENV_NAME = re.compile(r"(?i)(secret|token|key|password|passwd|credential|cookie|session)")
SECRET_KEY = (r"password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization")
# key: "value", key = 'value', and the same with escaped quotes (JSON printed inside a string).
# Four characters or more, like secret_value below, so 'Unexpected token: "<"' stays readable.
# A backslash can match one way only: CI logs are untrusted, and a pattern with two ways to match
# the same text can be made to run for hours by one crafted line.
QUOTED_SECRET = re.compile(
    rf"""(?i)(?P<prefix>(?:{SECRET_KEY})[A-Za-z0-9_]*(?:\\?["'])?\s*[:=]\s*)"""
    r"""(?P<quote>\\?["'])(?P<value>(?:(?!(?P=quote))(?:\\.|[^\\\n])){4,})(?P=quote)"""
)
CLI_SECRET = re.compile(rf"(?i)(?P<prefix>--(?:{SECRET_KEY})[A-Za-z0-9_-]*(?:=|\s+))(?P<value>[^\s]+)")
CLI_QUOTED_SECRET = re.compile(
    rf'''(?i)(?P<prefix>--(?:{SECRET_KEY})[A-Za-z0-9_-]*(?:=|\s+))'''
    r'''(?P<quote>["'])(?P<value>(?:(?!(?P=quote))(?:\\.|[^\\\n]))+)(?P=quote)'''
)
COMMON_DIAGNOSTICS = {"expired", "incorrect", "invalid", "failed", "missing", "required", "unset", "none", "null",
                     "undefined", "wrong", "denied", "empty", "unknown"}


def _known_secret_values() -> list[str]:
    values = {
        v for k, v in os.environ.items()
        if SECRET_ENV_NAME.search(k) and isinstance(v, str) and len(v) >= 8
    }
    return sorted(values, key=len, reverse=True)  # longest first, so substrings don't win


def _replace_quoted(m: re.Match) -> str:
    if m.group("prefix").rstrip().endswith(":") and m.group("value").lower() in COMMON_DIAGNOSTICS:
        return m.group(0)  # password: "incorrect" is a diagnosis, not a secret
    return f"{m.group('prefix')}{m.group('quote')}[REDACTED:secret_value]{m.group('quote')}"


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for value in _known_secret_values():
        text = text.replace(value, "[REDACTED:known_secret]")
    text = QUOTED_SECRET.sub(_replace_quoted, text)
    for kind, pattern in PATTERNS:
        if kind == "auth_header":
            text = pattern.sub(lambda m: f"{m.group(1)}[REDACTED:{kind}]", text)
        elif kind == "secret_value":
            def replace_secret(match):
                value = match.group(4)
                if value.startswith("[REDACTED:"):  # already handled by QUOTED_SECRET
                    return match.group(0)
                if match.group(2).strip() == ":" and value.lower() in COMMON_DIAGNOSTICS:
                    return match.group(0)
                return f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED:{kind}]"
            text = pattern.sub(replace_secret, text)
        else:
            text = pattern.sub(f"[REDACTED:{kind}]", text)
    text = CLI_QUOTED_SECRET.sub(lambda m: f"{m.group('prefix')}{m.group('quote')}[REDACTED:secret_value]{m.group('quote')}", text)
    text = CLI_SECRET.sub(lambda m: f"{m.group('prefix')}[REDACTED:secret_value]", text)
    return text


def clip(text: str | None, max_chars: int, max_lines: int | None = None) -> str | None:
    """Shorten text to at most max_lines lines and max_chars characters."""
    if text is None:
        return None
    if max_lines is not None:
        text = "\n".join(text.splitlines()[:max_lines])
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text
