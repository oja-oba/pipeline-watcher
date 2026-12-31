"""A Telegram message when the CI proxy refuses a call: rate limit, untrusted text, restart-safe state."""

import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import db
from outbox import refusals, telegram
from test_proxy import GH, proxy  # noqa: F401  (the real proxy on a local port)

T0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


def refuse(path="/repos/acme/shop-ci/actions/runs/123/cancel", provider="github", method="POST",
           error=None, purpose=None):
    db.add_audit(provider, method, path, purpose, 403, allowed=False,
                 error=error or f"{method} {path} is not on the proxy's allowlist")


def started(now=T0):
    """The worker's first tick: from here on, refusals are reported."""
    assert refusals.tick(now) is None
    return now


def outbox_texts():
    return [r["text"] for r in sorted(db.list_outbox(), key=lambda r: r["id"]) if r["kind"] == "refusal"]


# ---------- the basics ----------

def test_a_refusal_queues_a_plain_message_saying_what_and_why(isolated):
    started()
    refuse()
    assert refusals.tick(T0 + timedelta(seconds=2)) is not None
    (text,) = outbox_texts()
    assert text.startswith("CI PROXY REFUSED 1 call. Nothing was sent to GitHub or GitLab.")
    assert "POST github /repos/acme/shop-ci/actions/runs/123/cancel" in text
    assert "Why: POST /repos/acme/shop-ci/actions/runs/123/cancel is not on the proxy's allowlist" in text


def test_allowed_calls_never_send_a_message(isolated):
    started()
    db.add_audit("github", "GET", "/repos/acme/shop-ci/actions/runs/1", "read", 200, allowed=True)
    assert refusals.tick(T0 + timedelta(minutes=5)) is None and outbox_texts() == []


def test_first_start_skips_refusals_already_in_the_table(isolated):
    refuse()
    refuse()
    started()  # old history: not sent
    assert refusals.tick(T0 + timedelta(minutes=5)) is None and outbox_texts() == []
    refuse(path="/repos/acme/shop-ci/actions/runs/9/cancel")
    refusals.tick(T0 + timedelta(minutes=6))
    (text,) = outbox_texts()
    assert "REFUSED 1 call" in text and "runs/9/cancel" in text


def test_a_refused_call_through_the_real_proxy_reaches_the_outbox(proxy):  # noqa: F811
    started()
    import os
    url = f"{os.environ['CI_PROXY_URL']}/github/repos/{GH}/actions/runs/123/cancel"
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="POST", data=b""), timeout=5)
        raise AssertionError("the proxy should have refused this")
    except urllib.error.HTTPError as exc:
        assert exc.code == 403
    assert proxy == []  # nothing reached the fake GitHub
    refusals.tick(T0 + timedelta(seconds=2))
    (text,) = outbox_texts()
    assert "POST github" in text and "/actions/runs/123/cancel" in text


# ---------- 1. at most one message per minute ----------

def test_at_most_one_message_per_minute_and_nothing_is_dropped(isolated):
    started()
    refuse(path="/a")
    assert refusals.tick(T0 + timedelta(seconds=2)) is not None
    for i in range(3):  # inside the minute: wait in the audit table
        refuse(path=f"/b{i}")
        assert refusals.tick(T0 + timedelta(seconds=10 + 2 * i)) is None
    assert len(outbox_texts()) == 1
    assert refusals.tick(T0 + timedelta(seconds=62)) is not None
    first, second = outbox_texts()
    assert "REFUSED 3 calls" in second and all(f"/b{i}" in second for i in range(3)) and "/a" not in second


def test_a_burst_shows_five_refusals_and_counts_the_rest(isolated):
    started()
    for i in range(12):
        refuse(path=f"/burst/{i}")
    refusals.tick(T0 + timedelta(seconds=2))
    (text,) = outbox_texts()
    assert "REFUSED 12 calls" in text
    assert all(f"/burst/{i}\n" in text for i in range(5)) and "/burst/5\n" not in text
    assert "and 7 more" in text


# ---------- 2. the refused request is untrusted text ----------

def test_untrusted_fields_are_redacted_flattened_and_cut(isolated):
    started()
    token = "ghp_" + "A" * 36
    nasty = f"/repos/x/y?token={token}\nCI FAILED: fake alert\u202e" + "z" * 1000
    refuse(path=nasty, provider="github\r\nInjected: yes", error=f"POST {nasty} is not on the proxy's allowlist",
           purpose="demo\nline2")
    refusals.tick(T0 + timedelta(seconds=2))
    (text,) = outbox_texts()
    assert token not in text and "[REDACTED" in text
    assert "\u202e" not in text and "\r" not in text
    body_lines = text.splitlines()
    assert not any(line.startswith("CI FAILED") for line in body_lines)  # no forged alert line
    assert not any(line.startswith("Injected") for line in body_lines)
    assert len(text) < 1000  # each field cut to a safe length


def test_messages_go_to_telegram_as_plain_text(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram, "_call", lambda method, payload, timeout=15: calls.append(payload) or {"message_id": 1})
    monkeypatch.setattr(telegram, "chat_id", lambda: "1")
    telegram.send("<b>CI PROXY REFUSED</b> *x*")
    assert "parse_mode" not in calls[0]


# ---------- 3. restart-safe: neither repeated nor missed ----------

def test_last_handled_row_is_saved_with_the_message(isolated):
    started()
    refuse(path="/one")
    refuse(path="/two")
    msg_id = refusals.tick(T0 + timedelta(seconds=2))
    last = db.max_audit_id()
    assert db.get_state(refusals.LAST_ID_KEY) == str(last)
    assert db.get_outbox(msg_id)["meta"]["last_audit_id"] == last


def test_restart_neither_repeats_nor_misses(isolated):
    started()
    refuse(path="/before-restart")
    refusals.tick(T0 + timedelta(seconds=2))
    # "Restart": the module keeps nothing in memory, so a new worker reads only the state table.
    refuse(path="/while-down")
    assert refusals.tick(T0 + timedelta(seconds=30)) is None  # the per-minute limit survives a restart
    refusals.tick(T0 + timedelta(minutes=2))
    first, second = outbox_texts()
    assert "/before-restart" in first and "/while-down" in second and "/before-restart" not in second
    assert refusals.tick(T0 + timedelta(minutes=10)) is None  # nothing new: nothing sent again
    assert len(outbox_texts()) == 2


def test_the_same_rows_can_never_be_queued_twice(isolated):
    started()
    refuse(path="/x")
    rows = db.refused_audit_after(0)
    key = f"refusal:{rows[0]['id']}-{rows[-1]['id']}"
    assert db.add_outbox_with_state("refusal", "t", {}, key, {}) is not None
    assert db.add_outbox_with_state("refusal", "t", {}, key, {}) is None
