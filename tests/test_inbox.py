import hashlib
import hmac
import json

import db
from inbox.handler import handle_github, route


def sign(body, secret=b"gh-webhook-secret-value"):
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


GH = {"action": "completed", "repository": {"full_name": "acme/shop-ci"},
      "workflow_run": {"id": 123, "name": "ci", "head_branch": "main", "head_sha": "abcdef123", "event": "push",
                       "display_title": "msg", "conclusion": "failure", "html_url": "https://github.com/x"}}
GL = {"object_kind": "pipeline",
      "object_attributes": {"id": 555, "status": "failed", "ref": "main", "sha": "0123456789", "source": "push"},
      "project": {"id": 42, "path_with_namespace": "acme-group/shop-ci", "web_url": "https://gitlab.com/x"},
      "commit": {"title": "msg"}}


def test_github_signature_dedup_and_trigger():
    body = json.dumps(GH).encode()
    h = {"x-github-event": "workflow_run", "x-github-delivery": "d1", "x-hub-signature-256": sign(body)}
    assert handle_github(body, {**h, "x-hub-signature-256": "sha256=bad"})[0] == 401
    assert route(body, h) == (202, {"stored": True})
    assert route(body, h) == (202, {"stored": False})
    assert db.claim_pending()[0]["payload"]["trigger"] == "push"


def test_gitlab_token_dedup_and_trigger():
    body = json.dumps(GL).encode()
    h = {"x-gitlab-event": "Pipeline Hook", "x-gitlab-token": "gl-webhook-secret-value"}
    assert route(body, {**h, "x-gitlab-token": "wrong"})[0] == 401
    assert route(body, h) == (202, {"stored": True})
    assert route(body, h) == (202, {"stored": False})
    assert db.claim_pending()[0]["payload"]["trigger"] == "push"


def test_gitlab_retry_that_fails_again_is_a_new_attempt(isolated):
    """18 Dec: GitLab keeps the pipeline ID on a retry, so its second failure looked like a duplicate."""
    h = {"x-gitlab-event": "Pipeline Hook", "x-gitlab-token": "gl-webhook-secret-value"}
    first = {**GL, "object_attributes": {**GL["object_attributes"], "finished_at": "2026-12-18 17:23:20 UTC"}}
    again = {**GL, "object_attributes": {**GL["object_attributes"], "finished_at": "2026-12-18 17:30:05 UTC"}}
    assert route(json.dumps(first).encode(), h) == (202, {"stored": True})
    assert route(json.dumps(first).encode(), h) == (202, {"stored": False})   # redelivery: same failure
    assert route(json.dumps(again).encode(), h) == (202, {"stored": True})    # retry failed: new attempt
    assert [e["payload"]["run_attempt"] for e in db.claim_pending()] == [1, 2]


def test_github_signature_matches_githubs_published_example():
    from ci.github import verify_signature

    assert verify_signature(b"Hello, World!",
                            "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
                            "It's a Secret to Everybody")


def test_gitlab_attempt_counts_failures_stored_in_the_old_key_format(isolated):
    db.insert_event("gitlab", "42:555:failed", "pipeline_failed", {"run_id": 555})  # stored before 18 Dec
    h = {"x-gitlab-event": "Pipeline Hook", "x-gitlab-token": "gl-webhook-secret-value"}
    again = {**GL, "object_attributes": {**GL["object_attributes"], "finished_at": "2026-12-18T17:29:43.789Z"}}
    assert route(json.dumps(again).encode(), h) == (202, {"stored": True})
    assert db.claim_pending()[-1]["payload"]["run_attempt"] == 2
