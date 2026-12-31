from conftest import FAKE_ANTHROPIC_KEY, FAKE_GITHUB_TOKEN, FAKE_GITLAB_TOKEN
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


def test_clip_limits_lines_and_characters():
    assert clip("\n".join(str(i) for i in range(50)), 2000, 20).count("\n") == 19
    assert len(clip("x" * 600, 500)) == 500
