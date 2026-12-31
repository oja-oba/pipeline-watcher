"""CI proxy (Stage 5b): the only process that holds the GitHub and GitLab tokens.

The worker and the agent's tools call this proxy on 127.0.0.1 without any token. The proxy checks
each request against a short allowlist (reading runs, jobs and logs, plus the one write the watcher
may make: re-running failed jobs), adds the right token, forwards it, and records it in the audit
table. Everything else is refused with 403 and recorded too.

So the agent's process never sees a CI token: even code that went badly wrong in the worker could
only make the calls listed below, and every one of them leaves a row in the audit table.

Tokens come from .env.ci, read only here. Allowlists (ALLOWED_REPOS, ALLOWED_GITLAB_PROJECTS) and
GITLAB_URL come from .env.

Run:     python -m proxy.ci_proxy          (listens on 127.0.0.1:8001, or CI_PROXY_PORT)
Audit:   python -m proxy.ci_proxy audit    (last 20 requests)
"""

import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dotenv import dotenv_values, load_dotenv

load_dotenv()  # allowlists and GITLAB_URL; the tokens are NOT in .env
import config  # noqa: E402
config.load_or_exit()  # Stage 7: watcher.yaml, under the environment and .env
SECRETS = dotenv_values(".env.ci")  # read here and nowhere else

import db  # noqa: E402

GITHUB_API = "https://api.github.com"
HOST = os.getenv("CI_PROXY_HOST", "127.0.0.1")  # 0.0.0.0 inside its container (Stage 6)
PORT = int(os.getenv("CI_PROXY_PORT", "8001"))
MAX_BODY = 50 * 1024 * 1024  # 50 MB: plenty for a job log

_OWNER_REPO = r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
_PROJECT = r"(?P<repo>[A-Za-z0-9_.%-]+)"  # URL-encoded path, e.g. acme-group%2Fshop-ci

# (method, pattern). A path must match one in full, and its repo must be on the allowlist.
GITHUB_RULES = [
    ("GET", rf"/repos/{_OWNER_REPO}/actions/runs/\d+"),
    ("GET", rf"/repos/{_OWNER_REPO}/actions/runs/\d+/jobs(\?[^#]*)?"),
    ("GET", rf"/repos/{_OWNER_REPO}/actions/jobs/\d+/logs"),
    ("GET", rf"/repos/{_OWNER_REPO}/actions/runs\?[^#]*"),
    ("GET", rf"/repos/{_OWNER_REPO}/actions/workflows/\d+/runs\?[^#]*"),
    ("POST", rf"/repos/{_OWNER_REPO}/actions/runs/\d+/rerun-failed-jobs"),
]
GITLAB_RULES = [
    ("GET", rf"/projects/{_PROJECT}/pipelines/\d+"),
    ("GET", rf"/projects/{_PROJECT}/pipelines/\d+/jobs(\?[^#]*)?"),
    ("GET", rf"/projects/{_PROJECT}/jobs/\d+/trace"),
    ("GET", rf"/projects/{_PROJECT}/pipelines\?[^#]*"),
    ("POST", rf"/projects/{_PROJECT}/pipelines/\d+/retry"),
]


def _allowed(env_name: str) -> set[str]:
    return {r.strip().lower() for r in os.getenv(env_name, "").split(",") if r.strip()}


def check(provider: str, method: str, path: str) -> str | None:
    """None if the request is allowed, else the reason it is refused."""
    rules = GITHUB_RULES if provider == "github" else GITLAB_RULES if provider == "gitlab" else None
    if rules is None:
        return f"unknown provider '{provider}'"
    for rule_method, pattern in rules:
        m = re.fullmatch(pattern, path)
        if m and rule_method == method:
            repo = urllib.parse.unquote(m.group("repo")).lower()
            allow = _allowed("ALLOWED_REPOS" if provider == "github" else "ALLOWED_GITLAB_PROJECTS")
            return None if repo in allow else f"repo '{repo}' is not on the allowlist"
    return f"{method} {path.split('?')[0]} is not on the proxy's allowlist"


def upstream(provider: str, method: str, path: str) -> urllib.request.Request:
    """Build the real API request, with the token added as an unredirected header."""
    if provider == "github":
        req = urllib.request.Request(GITHUB_API + path, method=method, data=b"" if method == "POST" else None,
                                     headers={"Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "pipeline-watcher"})
        # Unredirected: GitHub redirects log downloads to its storage host, which must not get the token.
        req.add_unredirected_header("Authorization", f"Bearer {SECRETS.get('GITHUB_TOKEN', '')}")
    else:
        base = os.getenv("GITLAB_URL", "https://gitlab.com").rstrip("/") + "/api/v4"
        req = urllib.request.Request(base + path, method=method, data=b"" if method == "POST" else None,
                                     headers={"User-Agent": "pipeline-watcher"})
        req.add_unredirected_header("PRIVATE-TOKEN", SECRETS.get("GITLAB_TOKEN", ""))
    return req


def _open(req: urllib.request.Request, timeout: float):
    """The one place the proxy talks to GitHub or GitLab (tests replace it)."""
    return urllib.request.urlopen(req, timeout=timeout)


class Handler(BaseHTTPRequestHandler):
    server_version = "pipeline-watcher-ci-proxy"

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    # Every other method is refused by the allowlist like any unknown call: audited, and reported
    # on Telegram, instead of the server's silent 501.
    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_HEAD(self):
        self._handle("HEAD")

    def _handle(self, method: str) -> None:
        provider, _, path = self.path.lstrip("/").partition("/")
        path = "/" + path
        purpose = (self.headers.get("X-Watcher-Purpose") or "")[:40] or None
        reason = check(provider, method, path)
        if reason:
            db.add_audit(provider, method, path.split("?")[0], purpose, 403, allowed=False, error=reason)
            return self._reply(403, reason.encode())
        try:
            with _open(upstream(provider, method, path), timeout=60) as resp:
                status, body = resp.status, resp.read(MAX_BODY)
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read(MAX_BODY)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            db.add_audit(provider, method, path.split("?")[0], purpose, 502, allowed=True, error=type(exc).__name__)
            return self._reply(502, f"upstream unreachable: {type(exc).__name__}".encode())
        db.add_audit(provider, method, path.split("?")[0], purpose, status, allowed=True)
        self._reply(status, body)

    def _reply(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # quieter than the default, and never prints headers
        sys.stderr.write(f"ci-proxy {self.command} {self.path.split('?')[0]} -> {args[1] if len(args) > 1 else ''}\n")


def main(argv: list[str]) -> None:
    db.init_db()
    if len(argv) > 1 and argv[1] == "audit":
        for row in db.list_audit():
            flag = "allowed" if row["allowed"] else "REFUSED"
            print(f"{row['ts']}  {flag:<8} {row['status']}  {row['method']:<4} {row['provider']}{row['path']}"
                  f"  {row['purpose'] or ''}  {row['error'] or ''}")
        return
    missing = [k for k in ("GITHUB_TOKEN", "GITLAB_TOKEN") if not SECRETS.get(k)]
    if len(missing) == 2:
        sys.exit("No CI tokens found. Put GITHUB_TOKEN and GITLAB_TOKEN in .env.ci (not .env).")
    if missing:
        print(f"Note: {missing[0]} is not set in .env.ci; calls to that provider will fail.")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"CI proxy listening on http://{HOST}:{PORT} (tokens from .env.ci; audit in {db.DB_PATH})")
    server.serve_forever()


if __name__ == "__main__":
    main(sys.argv)
