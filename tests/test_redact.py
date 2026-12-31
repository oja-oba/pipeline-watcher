import subprocess
import sys

import pytest

from conftest import FAKE_ANTHROPIC_KEY, FAKE_GITHUB_TOKEN, FAKE_GITLAB_TOKEN
from agent import tools
from research.redact import clip, redact


def test_known_token_formats_are_redacted():
    samples = {
        "github_token": "ghp_" + "A" * 36,
        "gitlab_token": "glpat-" + "b" * 20,
        "anthropic_key": "sk-ant-api03-" + "c" * 30,
        "aws_access_key": "AKIA" + "ABCDEFGHIJKLMNOP",
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        "telegram_bot_token": "123456789:AAH" + "x" * 32,
        "slack_token": "xoxb-1234567890-abcdefghij",
    }
    for kind, secret in samples.items():
        out = redact(f"before {secret} after")
        assert secret not in out, kind
        assert "[REDACTED:" in out, kind


def test_env_secret_values_are_redacted_even_with_unusual_shapes(monkeypatch):
    monkeypatch.setenv("MY_CUSTOM_API_KEY", "zz-weird-format-9988")
    assert "zz-weird-format-9988" not in redact("echo zz-weird-format-9988")
    for secret in (FAKE_GITHUB_TOKEN, FAKE_GITLAB_TOKEN, FAKE_ANTHROPIC_KEY):
        assert secret not in redact(f"curl -H 'x: {secret}'")


def test_credentials_headers_and_key_values():
    out = redact("git clone https://bob:s3cretpw@github.com/x.git\nAuthorization: Bearer abc.def.ghi\n"
                 "password: \"hunter22\" api_key=12345678")
    for leaked in ("s3cretpw", "abc.def.ghi", "hunter22", "12345678"):
        assert leaked not in out
    assert "https://[REDACTED:url_credentials]@github.com" in out


def test_private_keys_and_emails():
    key = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\nBBBB\n-----END OPENSSH PRIVATE KEY-----"
    out = redact(f"x {key} y someone@example.com")
    assert "AAAA" not in out and "someone@example.com" not in out


def test_ordinary_ci_text_is_untouched():
    text = "E   AssertionError: assert 190.0 == 180.0\nFAILED tests/test_cart.py::test_discount_total"
    assert redact(text) == text


def test_quoted_json_and_python_dict_secrets_are_redacted():
    text = ('{"password": "word one; word two & word three, end", '
            "'SecretAccessKey': 'secret with spaces; commas, and ampersands &', "
            '"Authorization": "Bearer fake-authorization-value"}')
    out = redact(text)
    for secret in ("word one; word two & word three, end", "secret with spaces; commas, and ampersands &",
                   "Bearer fake-authorization-value"):
        assert secret not in out
    assert "[REDACTED:" in out


@pytest.mark.parametrize("line", [
    'DB_PASSWORD="fake-secret-1"',
    "export API_KEY='fake-secret-1'",
    'password = "fake-secret-1"',
    'password="fake-secret-1 with more words"',
    'password="fake-secret-1',                       # cut off before the closing quote
    'password: "fake-secret-1"',
    '{"db_password": "fake-secret-1"}',
    '{"dbPassword":"fake-secret-1"}',
    r'{\"password\": \"fake-secret-1 with more words\"}',  # JSON printed inside a string
])
def test_quoted_values_are_redacted_whatever_the_separator(line):
    out = redact(line)
    assert "fake-secret-1" not in out and "more words" not in out
    assert "[REDACTED:secret_value]" in out
    assert redact(out) == out


def test_long_quoted_values_are_redacted_whole():
    for line in ('{"token": "%s"}', 'password="%s"', '--password "%s"'):
        assert "fake-secret" not in redact(line % ("fake-secret " * 1000))


def test_quoted_diagnostics_stay_readable():
    assert redact('password: "incorrect"') == 'password: "incorrect"'
    assert "incorrect" not in redact('password="incorrect"')


def test_short_quoted_tokens_in_syntax_errors_stay_readable():
    text = 'SyntaxError: Unexpected token: "<" in JSON at position 0'
    assert redact(text) == text


@pytest.mark.parametrize("start", ['password: "', 'password="', '--password "', r'\"password\": \"'])
def test_a_crafted_line_cannot_stall_redaction(start):
    # Run in a child process: a stuck regex cannot be interrupted from inside Python.
    code = "import sys; from research.redact import redact; redact(sys.argv[1] + chr(92) * 1 + (chr(92) + 'a') * 5000)"
    subprocess.run([sys.executable, "-c", code, start], check=True, timeout=20)


def test_cli_password_flags_are_redacted_and_diagnostics_remain_useful():
    out = redact('command --password fake-cli-secret-value --api-key=another-fake-secret --token="multi word secret"')
    assert "fake-cli-secret-value" not in out
    assert "another-fake-secret" not in out
    assert "multi word secret" not in out
    assert "word secret" not in out
    assert redact("token expired; password: incorrect") == "token expired; password: incorrect"


def test_run_tool_redacts_every_result(monkeypatch):
    monkeypatch.setitem(tools.TOOL_FUNCTIONS, "fake_log", lambda: "log password=fake-tool-secret-value")
    result, is_error = tools.run_tool("fake_log", {})
    assert not is_error
    assert "fake-tool-secret-value" not in result


def test_clip_limits_lines_and_characters():
    assert clip("\n".join(str(i) for i in range(50)), 2000, 20).count("\n") == 19
    assert len(clip("x" * 600, 500)) == 500
