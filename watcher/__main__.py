"""python -m watcher doctor: check a new setup end to end, then send a test Telegram message.

    python -m watcher doctor            run every check, send a test message if all pass
    python -m watcher doctor --no-send  run every check, send nothing

It reads .env and watcher.yaml the way the watcher does, never prints a secret, and changes
nothing: no webhook is created, nothing is re-run, and Telegram is not polled (polling would
take button taps away from a watcher that is already running). Run it where the worker runs.
With docker compose:  docker compose run --rm worker python -m watcher doctor
"""

import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from dotenv import load_dotenv

PASS, FAIL, SKIP = "ok  ", "FAIL", "skip"


class Doctor:
    def __init__(self):
        self.failed = 0

    def report(self, status: str, name: str, detail: str = "") -> None:
        if status == FAIL:
            self.failed += 1
        print(f"[{status}] {name}" + (f": {detail}" if detail else ""))


def _repos(name: str) -> list[str]:
    return [r.strip() for r in os.getenv(name, "").split(",") if r.strip()]


def check_python(doc: Doctor) -> None:
    """The worker refuses a Python outside a virtual environment (18 Dec 2026, miniconda's base)."""
    if sys.prefix == sys.base_prefix and os.getenv("WATCHER_ALLOW_SYSTEM_PYTHON") != "1":
        doc.report(FAIL, "Python", f"{sys.executable} is outside any virtual environment; run "
                                   "'conda deactivate' if conda is active, then 'source .venv/bin/activate'")
    else:
        doc.report(PASS, "Python", sys.executable)


def check_settings(doc: Doctor) -> bool:
    import config

    try:
        config.load()
    except config.ConfigError as exc:
        doc.report(FAIL, "watcher.yaml", str(exc).replace("\n", "; "))
        return False
    where = os.getenv("WATCHER_CONFIG", "watcher.yaml")
    doc.report(PASS if os.path.isfile(where) or where.lower() == "none" else SKIP, "watcher.yaml",
               "loaded" if os.path.isfile(where) else "none found, using .env and defaults")

    missing = [n for n in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.getenv(n)]
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if chat_id and (not chat_id.isdigit() or int(chat_id) <= 0):
        doc.report(FAIL, "Telegram chat", "TELEGRAM_CHAT_ID must be a positive private-chat user ID; group chats are not accepted")
    github, gitlab = _repos("ALLOWED_REPOS"), _repos("ALLOWED_GITLAB_PROJECTS")
    if github and not os.getenv("GITHUB_WEBHOOK_SECRET"):
        missing.append("GITHUB_WEBHOOK_SECRET")
    if gitlab and not os.getenv("GITLAB_WEBHOOK_SECRET"):
        missing.append("GITLAB_WEBHOOK_SECRET")
    if missing:
        doc.report(FAIL, "settings", "missing in .env: " + ", ".join(missing))
    else:
        doc.report(PASS, "settings", "all required values are set")
    if not github and not gitlab:
        doc.report(FAIL, "repos", "no repos to watch: set repos.github or repos.gitlab in watcher.yaml")
    else:
        doc.report(PASS, "repos", f"{len(github)} on GitHub, {len(gitlab)} on GitLab")

    leaked = [n for n in ("GITHUB_TOKEN", "GITLAB_TOKEN") if os.getenv(n)]
    doc.report(FAIL if leaked else PASS, "CI tokens kept apart",
               f"{', '.join(leaked)} visible here; move it to .env.ci, which only the proxy reads"
               if leaked else "this process sees no CI token")
    return not missing


def check_anthropic(doc: Doctor) -> None:
    if not os.getenv("ANTHROPIC_API_KEY"):
        doc.report(SKIP, "Anthropic", "no key set")
        return
    model = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
    try:
        from anthropic import Anthropic

        Anthropic(max_retries=1).models.retrieve(model)  # costs nothing: no tokens are used
        doc.report(PASS, "Anthropic", f"key works, model {model} is available")
    except Exception as exc:  # the SDK's errors carry no key
        cause = exc.__cause__ or exc.__context__
        why = f" (cause: {type(cause).__name__}: {str(cause)[:160]})" if cause else ""
        hint = ""
        if type(exc).__name__ == "APIConnectionError":
            hint = (f"; this Python is {sys.executable}. Check the network, a VPN or proxy, and that "
                    "the project's virtual environment is the one running (not a conda base)")
        doc.report(FAIL, "Anthropic", f"{type(exc).__name__}: {str(exc)[:120]}{why}{hint}")


def check_proxy(doc: Doctor) -> None:
    from ci import proxy_client

    checks = [("github", repo, f"/repos/{repo}/actions/runs?per_page=1") for repo in _repos("ALLOWED_REPOS")]
    checks += [("gitlab", repo, f"/projects/{urllib.parse.quote(repo, safe='')}/pipelines?per_page=1")
               for repo in _repos("ALLOWED_GITLAB_PROJECTS")]
    if not checks:
        doc.report(SKIP, "CI proxy", "no repos to check")
        return
    for provider, repo, path in checks:
        name = f"CI read {provider} {repo}"
        try:
            proxy_client.request(provider, "GET", path, purpose="doctor", timeout=20)
            doc.report(PASS, name, "through the proxy")
        except urllib.error.HTTPError as exc:
            hint = {401: "the token in .env.ci is wrong or expired",
                    403: "the proxy refused it, or the token lacks access to this repo",
                    404: "repo not found, or the token cannot see it"}.get(exc.code, "")
            if exc.code == 403 and b"is not on the allowlist" in (exc.read(2000) or b""):
                hint = ("the proxy's own repo list does not include it. With docker compose the proxy reads repos "
                        "only from watcher.yaml, not .env: add it there and run docker compose up --build -d")
            doc.report(FAIL, name, f"HTTP {exc.code}" + (f", {hint}" if hint else ""))
        except (urllib.error.URLError, OSError) as exc:
            doc.report(FAIL, name, f"cannot reach the proxy at {proxy_client.base()} ({exc}); "
                                   "is python -m proxy.ci_proxy running?")
            return


def check_handler(doc: Doctor) -> None:
    url = os.getenv("WATCHER_HEALTH_URL", "http://127.0.0.1:8000/healthz")
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            ok = resp.status == 200
        doc.report(PASS if ok else FAIL, "webhook handler", url)
    except (urllib.error.URLError, OSError):
        doc.report(SKIP, "webhook handler", f"nothing answered at {url}; fine if it runs elsewhere")


def send_test(doc: Doctor) -> None:
    from outbox import telegram

    try:
        telegram._call("getMe", {})
        message_id = telegram.send("Pipeline watcher doctor: every check passed. Failures will arrive here.")
        doc.report(PASS, "Telegram", f"test message sent (message {message_id}); check your chat")
    except telegram.TelegramError as exc:
        doc.report(FAIL, "Telegram", str(exc)[:200])


def doctor(argv: list[str]) -> int:
    load_dotenv()
    doc = Doctor()
    print("Pipeline watcher doctor\n")
    check_python(doc)
    settings_ok = check_settings(doc)
    check_anthropic(doc)
    check_proxy(doc)
    check_handler(doc)
    if "--no-send" in argv:
        doc.report(SKIP, "Telegram", "--no-send")
    elif doc.failed or not settings_ok:
        doc.report(SKIP, "Telegram", "fix the failures above first")
    else:
        send_test(doc)
    print(f"\n{'All checks passed.' if not doc.failed else f'{doc.failed} check(s) failed.'}")
    return 1 if doc.failed else 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "doctor":
        return doctor(argv[2:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
