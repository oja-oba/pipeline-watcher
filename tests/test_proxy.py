"""Stage 5b: the CI proxy holds the tokens, allows a short list of calls, and audits every one."""

import io
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import db
from ci import github, gitlab, proxy_client
from inbox import worker
from proxy import ci_proxy

GH = "acme/shop-ci"
GL = "acme-group%2Fshop-ci"


# ---------- the allowlist ----------

@pytest.mark.parametrize("method,path", [
    ("GET", f"/repos/{GH}/actions/runs/123"),
    ("GET", f"/repos/{GH}/actions/runs/123/jobs?filter=latest"),
    ("GET", f"/repos/{GH}/actions/jobs/456/logs"),
    ("GET", f"/repos/{GH}/actions/runs?branch=main&status=completed&per_page=20"),
    ("GET", f"/repos/{GH}/actions/workflows/9/runs?branch=main"),
    ("POST", f"/repos/{GH}/actions/runs/123/rerun-failed-jobs"),
])
def test_github_calls_the_watcher_needs_are_allowed(isolated, method, path):
    assert ci_proxy.check("github", method, path) is None


@pytest.mark.parametrize("method,path", [
    ("GET", f"/projects/{GL}/pipelines/77"),
    ("GET", f"/projects/{GL}/pipelines/77/jobs?scope[]=failed"),
    ("GET", f"/projects/{GL}/jobs/88/trace"),
    ("GET", f"/projects/{GL}/pipelines?ref=main&order_by=id"),
    ("POST", f"/projects/{GL}/pipelines/77/retry"),
])
def test_gitlab_calls_the_watcher_needs_are_allowed(isolated, method, path):
    assert ci_proxy.check("gitlab", method, path) is None


@pytest.mark.parametrize("provider,method,path", [
    ("github", "POST", f"/repos/{GH}/actions/runs/123/cancel"),            # not on the list
    ("github", "DELETE", f"/repos/{GH}/actions/runs/123"),                  # wrong method
    ("github", "GET", f"/repos/{GH}/contents/app/cart.py"),                 # reading code: not needed
    ("github", "POST", f"/repos/{GH}/actions/runs/123/rerun"),              # full re-run: not allowed
    ("github", "GET", "/repos/someone/else/actions/runs/1"),                # repo not on the allowlist
    ("github", "GET", "/user"),                                             # who owns the token
    ("github", "GET", f"/repos/{GH}/actions/runs/123/../../../../user"),    # path tricks
    ("gitlab", "POST", f"/projects/{GL}/pipelines/77/cancel"),
    ("gitlab", "GET", "/projects/other%2Fproject/pipelines/1"),
    ("other", "GET", "/anything"),
])
def test_everything_else_is_refused(isolated, provider, method, path):
    assert ci_proxy.check(provider, method, path) is not None


def test_token_goes_only_to_the_api_host(monkeypatch):
    monkeypatch.setattr(ci_proxy, "SECRETS", {"GITHUB_TOKEN": "ghp_" + "x" * 36, "GITLAB_TOKEN": "glpat-" + "y" * 20})
    req = ci_proxy.upstream("github", "GET", f"/repos/{GH}/actions/jobs/1/logs")
    assert req.full_url.startswith("https://api.github.com/")
    # Unredirected: when GitHub redirects a log download to its storage host, the token stays behind.
    assert "Authorization" in req.unredirected_hdrs and "Authorization" not in req.headers
    req = ci_proxy.upstream("gitlab", "POST", f"/projects/{GL}/pipelines/77/retry")
    assert "Private-token" in req.unredirected_hdrs and req.get_method() == "POST"


# ---------- the running proxy, end to end ----------

@pytest.fixture
def proxy(isolated, monkeypatch):
    """A real proxy on a free local port, with the upstream API faked."""
    upstream_calls = []

    class FakeResponse(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        upstream_calls.append((req.get_method(), req.full_url, dict(req.unredirected_hdrs)))
        return FakeResponse(json.dumps({"id": 123, "status": "completed"}).encode())

    monkeypatch.setattr(ci_proxy, "SECRETS", {"GITHUB_TOKEN": "ghp_" + "x" * 36})
    monkeypatch.setattr(ci_proxy, "_open", fake_urlopen)
    server = ThreadingHTTPServer(("127.0.0.1", 0), ci_proxy.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("CI_PROXY_URL", f"http://127.0.0.1:{server.server_address[1]}")
    yield upstream_calls
    server.shutdown()


def test_adapter_reads_through_the_proxy_without_a_token(proxy, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert github.get_run(GH, 123)["run_id"] == 123
    method, url, headers = proxy[0]
    assert method == "GET" and url == f"https://api.github.com/repos/{GH}/actions/runs/123"
    assert headers["Authorization"].startswith("Bearer ghp_")
    (row,) = db.list_audit()
    assert row["allowed"] == 1 and row["status"] == 200 and row["purpose"] == "read"
    assert "ghp_" not in json.dumps(row)


def test_rerun_goes_through_the_proxy_and_is_audited(proxy):
    assert github.rerun(GH, 123) == 123
    assert proxy[0][0] == "POST" and proxy[0][1].endswith("/actions/runs/123/rerun-failed-jobs")
    assert db.list_audit()[0]["purpose"] == "rerun"


def test_refused_call_never_reaches_github_and_is_audited(proxy):
    with pytest.raises(urllib.error.HTTPError) as err:
        proxy_client.request("github", "POST", f"/repos/{GH}/actions/runs/123/cancel")
    assert err.value.code == 403 and proxy == []
    (row,) = db.list_audit()
    assert row["allowed"] == 0 and "allowlist" in row["error"]


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_other_methods_are_refused_and_audited(proxy, method):
    req = urllib.request.Request(f"{proxy_client.base()}/github/repos/{GH}/actions/runs/123", method=method)
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=10)
    assert err.value.code == 403 and proxy == []
    (row,) = db.list_audit()
    assert row["allowed"] == 0 and row["method"] == method


# ---------- the worker ----------

def test_worker_refuses_to_start_with_a_ci_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "x" * 36)
    with pytest.raises(SystemExit) as err:
        worker.check_no_ci_tokens()
    assert ".env.ci" in str(err.value)
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    worker.check_no_ci_tokens()


def test_agent_tools_cannot_rerun():
    from agent.tools import TOOL_SCHEMAS
    assert not any("rerun" in t["name"] or "retry" in t["name"] for t in TOOL_SCHEMAS)
