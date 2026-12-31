"""How the watcher reaches GitHub and GitLab from Stage 5b: through the local CI proxy, with no token.

The proxy (proxy/ci_proxy.py) adds the token, enforces an allowlist and audits every call.
This module only knows the proxy's address.
"""

import os
import urllib.request


def base() -> str:
    return os.getenv("CI_PROXY_URL", "http://127.0.0.1:8001").rstrip("/")


def request(provider: str, method: str, path: str, purpose: str = "read", timeout: float = 60) -> bytes:
    """Call `path` on `provider` ('github' or 'gitlab') through the proxy. Raises urllib errors as usual."""
    req = urllib.request.Request(f"{base()}/{provider}{path}", method=method,
                                 data=b"" if method == "POST" else None,
                                 headers={"X-Watcher-Purpose": purpose, "User-Agent": "pipeline-watcher"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()
