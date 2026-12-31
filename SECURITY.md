# Security

Pipeline Watcher sits next to your CI tokens, so security reports matter here.

## Reporting a problem

Please do not open a public issue. Use GitHub's private report instead: on this repository, open
**Security → Report a vulnerability**. Say what you found, how to reproduce it, and what an
attacker could do with it. You will get an answer within 7 days.

Especially welcome:

- a way for the agent, or text in a CI log, commit message or branch name, to make the watcher
  call something the proxy should refuse, or to act without an approval;
- a way for a secret to reach the decision log, a Telegram message or the agent;
- a way past the webhook signature check.

## Supported versions

Only the latest release gets fixes.

## What the design promises

The agent holds no CI token, the CI proxy allows a short list of calls and records every one, and
nothing is re-run without a human's approval. See "Security model" in the [README](README.md).
