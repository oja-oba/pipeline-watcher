# Changelog

Versions of the watcher. The decision-log schema has its own changelog in
[research/CHANGELOG.md](research/CHANGELOG.md).

## 0.9.1, 31 December 2026: security fixes

- Expanded best-effort secret redaction for structured values, authorization fields and CLI flags; redact tool results and agent task context before model use, and redact worker output.
- Accept Telegram updates only from the configured private chat user; the doctor rejects group chat IDs.
- Restrict SSM parameter reads to the watcher prefix and require the matching SSM parameter ARN encryption context for KMS decryption.
- The doctor says when the proxy has no repo list, instead of a vague 403, and `Contents: read` is no longer asked for.
- Clarified that redacted CI logs and memory notes are sent to Anthropic and that redaction can miss secrets.

## 0.9.0, 31 December 2026: Stage 7, open-source release

- `watcher.yaml` for every setting that is not a secret, with the autonomy policy; checked at start.
- `python -m watcher doctor`: checks a setup end to end and sends a test message.
- `docker-compose.yml` to run the whole watcher on one computer, with webhooks through smee.
- `release/`: an allowlist of what is published and a check for private files and secrets.
- `.env` now holds only secrets; an empty value in the environment no longer hides watcher.yaml.
- The CI proxy audits and refuses PUT, PATCH, DELETE and HEAD instead of answering 501 silently.
- With docker compose, the proxy gets no secret from `.env`.
- Prompt 2026-12-29.2: a cut log is never a reason to retry; the agent says how many lines it
  could not see.

## 0.8.0, 29 December 2026: Stage 6, the watcher on AWS

One EC2 server with Docker Compose, Caddy for HTTPS, secrets in SSM Parameter Store, no SSH,
the data on its own volume with daily snapshots.

## 0.7.1, 25 December 2026

A Telegram message when the CI proxy refuses a call, limited to one a minute.
Prompt 2026-12-25.1: a retry is not a fix for a failure that has happened before.

## 0.7.0, 18 December 2026: Stage 5b, the CI proxy

Only the proxy holds the CI tokens, with an allowlist and an audit table. Approved retries re-run
the failed jobs.

## 0.6.0, 18 December 2026: Stage 5a, approvals on Telegram

Buttons on proposals that need a human, response times in the decision log, and a reason command.

## 0.5.0, 18 December 2026: Stage 4, Telegram

An outbox with retries; one message per failure, and a morning summary.

## 0.4.0, 9 December 2026: Stage 3, memory

Notes the agent writes for itself, and a history of earlier failures with the same signature.

## 0.3.0, 9 December 2026: Stage 2, timers

Automatic outcome checks after every proposal, agent follow-ups, and a daily summary.

## Earlier: Stages 0 to 1b

The agent loop, the GitHub webhook inbox, the GitLab adapter and the decision log.
