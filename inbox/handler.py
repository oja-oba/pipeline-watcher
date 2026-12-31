"""Webhook handler: receive, verify, store, reply fast (Stage 1).

Run:  uvicorn inbox.handler:create_app --factory --port 8000

The handler does NOT run the agent. It only checks the delivery is genuine, writes it
to the inbox and answers within milliseconds. GitHub treats slow replies as failures,
and anything heavy (fetching logs, calling Claude) belongs in the worker.
"""

import json
import logging
import os

from dotenv import load_dotenv

load_dotenv()
import config  # noqa: E402
config.load_or_exit()  # Stage 7: watcher.yaml, under the environment and .env

import db  # noqa: E402  (after load_dotenv so DB_PATH from .env applies)
from ci import github, gitlab  # noqa: E402

log = logging.getLogger("handler")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")


def handle_github(body: bytes, headers: dict) -> tuple[int, dict]:
    """Pure function holding all the logic, so it can be tested without a web server."""
    secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if not github.verify_signature(body, headers.get("x-hub-signature-256"), secret):
        log.warning("rejected delivery: bad or missing signature")
        return 401, {"error": "bad signature"}

    event_type = headers.get("x-github-event", "")
    delivery_id = headers.get("x-github-delivery", "")
    if event_type == "ping":
        log.info("ping received: the webhook is connected")
        return 200, {"ok": "pong"}

    event = github.parse_webhook(event_type, json.loads(body))
    if event is None:
        return 202, {"ignored": event_type}

    stored = db.insert_event("github", delivery_id, "pipeline_failed", event)
    log.info("%s %s run %s: %s", "stored" if stored else "duplicate, skipped",
             event["repo"], event["run_id"], event["title"])
    return 202, {"stored": stored}


def handle_gitlab(body: bytes, headers: dict) -> tuple[int, dict]:
    secret = os.getenv("GITLAB_WEBHOOK_SECRET", "")
    if not gitlab.verify_token(headers.get("x-gitlab-token"), secret):
        log.warning("rejected GitLab delivery: bad or missing token")
        return 401, {"error": "bad token"}

    parsed = gitlab.parse_webhook(headers.get("x-gitlab-event", ""), json.loads(body))
    if parsed is None:
        return 202, {"ignored": headers.get("x-gitlab-event", "")}

    dedup_key, event = parsed
    # GitLab keeps the pipeline ID on a retry and does not number attempts, so count the
    # failures already stored for this pipeline (the key minus its finish time).
    pipeline_prefix = ":".join(dedup_key.split(":", 3)[:3]) + ":"  # project:pipeline:failed:
    event["run_attempt"] = db.count_events("gitlab", pipeline_prefix) + 1
    stored = db.insert_event("gitlab", dedup_key, "pipeline_failed", event)
    log.info("%s %s pipeline %s: %s", "stored" if stored else "duplicate, skipped",
             event["repo"], event["run_id"], event["title"])
    return 202, {"stored": stored}


def route(body: bytes, headers: dict) -> tuple[int, dict]:
    """One endpoint for every provider: the headers say who sent it."""
    if "x-github-event" in headers:
        return handle_github(body, headers)
    if "x-gitlab-event" in headers:
        return handle_gitlab(body, headers)
    return 400, {"error": "unknown sender"}


def create_app():
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    db.init_db()
    app = FastAPI(title="pipeline-watcher inbox")

    @app.post("/webhooks/github")
    async def github_webhook(request: Request):
        body = await request.body()  # raw bytes: the signature is computed over these exact bytes
        status, content = handle_github(body, {k.lower(): v for k, v in request.headers.items()})
        return JSONResponse(content, status_code=status)

    @app.post("/webhooks/gitlab")
    async def gitlab_webhook(request: Request):
        body = await request.body()
        status, content = handle_gitlab(body, {k.lower(): v for k, v in request.headers.items()})
        return JSONResponse(content, status_code=status)

    @app.post("/webhooks")
    async def any_webhook(request: Request):
        body = await request.body()
        status, content = route(body, {k.lower(): v for k, v in request.headers.items()})
        return JSONResponse(content, status_code=status)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    return app

