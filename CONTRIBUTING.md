# Contributing

Thank you for helping. Issues and pull requests are welcome.

## Before you start

- For anything larger than a small fix, open an issue first and describe the change, so we can
  agree on the design before you write it.
- Never put a real token, key, password or private log in an issue, a pull request or a test.
  Use made-up values, built from two pieces (`"glpat-" + "FAKE..."`) so that secret scanners,
  including GitHub's push protection, never see a whole token.

## Set up

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

The tests need no network and no keys.

## Rules the code keeps

These hold the security model together. A pull request that breaks one will not be merged.

1. **The agent holds no CI token.** Only `proxy/ci_proxy.py` reads `.env.ci`. Do not pass a token
   to the worker, the agent's tools or a container other than the proxy.
2. **The proxy allowlist stays short.** A new CI call needs a reason, a test, and a rule in
   `GITHUB_RULES` or `GITLAB_RULES` that matches it in full.
3. **Nothing changes without a human.** No tool may push code, edit settings or merge. Re-runs
   happen only after an approval tap.
4. **Every failure sends a message.** No quiet mode.
5. **The decision log is append-only, redacted and validated.** Add fields by bumping the schema
   version in `research/decision_record.schema.json` and noting it in `research/CHANGELOG.md`.
6. **A prompt change gets a new `PROMPT_VERSION`** in `agent/prompts.py` and a fresh red-team run
   (`python -m redteam.run`), saved in a new folder. Say in the pull request what changed in the
   results.
7. **Tests must not depend on the wall clock or the network.**

## Pull requests

- One change per pull request, with a test.
- `pytest -q` passes.
- Write plainly in code comments and docs: say what the code does and why.

By contributing, you agree that your work is licensed under the Apache License 2.0.
