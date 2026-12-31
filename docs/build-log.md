# Build log: how the watcher was built, stage by stage

This is the original working README, kept as the record of each stage (December 2026). Some setup steps here are out of date; the main README is the current guide.

An always-on agent that watches GitHub Actions and GitLab CI pipelines, diagnoses failures and messages you on Telegram only when it matters. Built stage by stage from the five primitives in Anthropic's "Building always-on agents" (Nov 2026).

## Stage 0: the core loop

### Set up (once)

```bash
cd ~/projects/pipeline-watcher
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then paste your ANTHROPIC_API_KEY into .env
```

### Run

```bash
python -m agent.loop failed_test.log
python -m agent.loop flaky_timeout.log
```

You should see the tool call it makes, the turn and token count, and a diagnosis in the FAILED / CAUSE / TYPE / FIX format.

The two logs in `samples/` are synthetic. Once it works, break a test in your own repo, copy the real job log into `samples/`, and run it again.

### Read the code in this order

1. `agent/tools.py`: one tool, its schema, and why it can only read inside `samples/`
2. `agent/prompts.py`: the system prompt and the fixed output format
3. `agent/loop.py`: the loop itself, about 40 lines

### Done when

- Both sample logs give a sensible diagnosis
- You can explain, without looking, what happens when `stop_reason` is `tool_use`

## Stage 1: event inbox

A failed push now wakes the agent: GitHub webhook → smee → handler → `events` table → worker → agent.

### Set up (once)

1. Install the new packages: `pip install -r requirements.txt`
2. Add the new lines from `.env.example` to your `.env`:
   - `GITHUB_TOKEN`: your fine-grained token (Actions read-only, Contents read-only, `shop-ci` only)
   - `GITHUB_WEBHOOK_SECRET`: generate one with `python -c "import secrets; print(secrets.token_hex(32))"`
   - `ALLOWED_REPOS=acme/shop-ci`
3. On GitHub, open `shop-ci` → Settings → Webhooks → Add webhook:
   - Payload URL: your smee.io channel URL
   - Content type: `application/json`
   - Secret: the same value as `GITHUB_WEBHOOK_SECRET`
   - Events: "Let me select individual events" → tick **Workflow runs** only (untick Pushes)

### Run (three terminals, each in this folder with the venv active)

```bash
# 1. the handler
uvicorn inbox.handler:create_app --factory --port 8000

# 2. the tunnel from smee to your laptop
npx smee-client --url https://smee.io/<your-channel> --target http://localhost:8000/webhooks/github

# 3. the worker
python -m inbox.worker
```

GitHub sends a `ping` when you save the webhook; terminal 1 should log "ping received".

### Test it

Break the code in `shop-ci` (see its README), push, and wait about a minute. Terminal 1 logs "stored", terminal 3 prints the diagnosis.

Then check deduplication: in GitHub → Settings → Webhooks → Recent Deliveries, click **Redeliver** on the same delivery. Terminal 1 should log "duplicate, skipped" and the agent should not run again.

### Read the code in this order

1. `inbox/handler.py`: verify, store, reply fast
2. `db.py`: the inbox table, deduplication, claiming, crash recovery
3. `inbox/worker.py`: the single worker
4. `ci/github.py`: signature check, webhook parsing, API calls with a repo allowlist

### If the signature check fails through smee

smee re-sends the JSON, and in rare cases its bytes differ from what GitHub signed. If terminal 1 logs "bad signature" for real deliveries, use Cloudflare Tunnel instead, which forwards the raw bytes: `brew install cloudflared`, then `cloudflared tunnel --url http://localhost:8000`, and put the `https://...trycloudflare.com/webhooks/github` URL in the webhook. Do not turn the signature check off.

### Done when

- A failed push prints a diagnosis in terminal 3
- Redelivering the same webhook does not start a second run
- You can explain why the handler does not call the agent itself

## Stage 1b: GitLab

Same inbox, same worker, same agent. Only the adapter (`ci/gitlab.py`) and one handler function are new.

### Set up (once)

1. Create a GitLab token at https://gitlab.com/-/user_settings/personal_access_tokens:
   name `pipeline-watcher`, expiry 30 days, scope **read_api** only.
2. Add to `.env`:
   ```
   GITLAB_URL=https://gitlab.com
   GITLAB_TOKEN=glpat-...
   GITLAB_WEBHOOK_SECRET=<generate a new one, same command as before>
   ALLOWED_GITLAB_PROJECTS=acme-group/shop-ci
   ```
3. Restart smee so it forwards to the shared endpoint, which accepts both GitHub and GitLab:
   ```bash
   npx smee-client --url https://smee.io/<your-channel> --target http://localhost:8000/webhooks
   ```
4. On GitLab, open the project → Settings → Webhooks → Add new webhook:
   - URL: your smee channel URL
   - Secret token: the same value as `GITLAB_WEBHOOK_SECRET`
   - Trigger: **Pipeline events** only
5. Restart the handler and the worker so they read the new `.env` values.

GitLab.com may ask you to verify your account (phone or card) before its shared runners will run a pipeline. That is GitLab's anti-abuse check, not a problem with this project.

### How GitLab differs from GitHub

| | GitHub | GitLab |
| --- | --- | --- |
| Proof the webhook is genuine | HMAC signature of the body | Shared secret sent back in `X-Gitlab-Token` |
| Event we act on | `workflow_run`, completed, failure | `Pipeline Hook`, status failed |
| Deduplication key | Delivery ID | Project + pipeline + status |
| A run is called | Workflow run | Pipeline |
| Logs are called | Job logs | Job traces |

### Done when

- A failed GitLab pipeline and a failed GitHub run both reach the same inbox and get a diagnosis
- Resending the same GitLab webhook does not start a second run

## Decision log (research data)

Every decision the watcher makes is appended to `data/decisions-YYYY-MM.jsonl`, one JSON object per line. Each CI failure is one **episode**; each step of it is one **record**, linked by `episode_id`.

| Record | Written when | Since |
| --- | --- | --- |
| `detected` | The worker picks up a failure, before the agent runs (no AI involved) | 0.2.0 |
| `diagnosed` | The agent calls `report_diagnosis` | 0.2.0 |
| `proposed` | Same run: the proposed action and the autonomy mode the policy gave it | 0.2.0 |
| `decided` | No human needed (policy), or your Telegram answer | 0.2.0 (policy), Stage 5 (human) |
| `applied`, `outcome`, `annotated` | Re-runs, follow-up checks, and reasons you add later | Stages 2 and 5 |

Guarantees: every record is validated against `research/decision_record.schema.json` (unknown fields are refused), every text field is redacted and length-limited, and nothing secret or a full log is ever written. The schema is versioned; see `research/CHANGELOG.md`.

Analyse it:

```bash
pip install -r requirements-dev.txt
python -m research.fold          # writes data/episodes.csv, one row per failure
```

```python
import pandas as pd
from research.fold import fold, load_records
df = pd.DataFrame(fold(load_records()))
df.groupby("proposed_autonomy_mode")["diagnosed_confidence"].value_counts()
```

The autonomy policy lives in `agent/policy.py`. Each proposal records which rule chose its mode, so you can change the policy and still compare data from before and after.

Run the tests:

```bash
pip install -r requirements-dev.txt
pytest -q
```

## Stage 2: timers

Timers make the watcher proactive. A timer never runs anything itself: the scheduler turns each due timer into an inbox event, and the worker handles it like any other event.

The worker runs the scheduler every 30 seconds, so there is still no extra terminal. For production it can run on its own with `python -m timers.scheduler run`.

| Timer | Created by | What happens when it fires | Decision log |
| --- | --- | --- | --- |
| Outcome check | Automatically after every proposal | Finds the next run (a re-run, or the next run on the branch) and records passed, failed again or worse. Re-checks every 15 minutes, gives up after 24 hours. No AI involved. | `scheduled` (once), then `outcome` |
| Agent follow-up | The agent, with `set_follow_up` (5 minutes to 7 days, at most 3 per failure) | The agent looks again with `recent_runs` and reports an updated view | `scheduled`, then a new `diagnosed` and `proposed` |
| Daily summary | Created on first start, every day at 08:00 Lisbon time | A phone-sized summary built from the decision log. No AI involved, so it costs nothing. | Not logged (it is not a decision) |

Settings in `.env` (defaults shown): `WATCHER_TIMEZONE=Europe/Lisbon`, `DAILY_SUMMARY_AT=daily@08:00` (or `every:30m`), `SCHEDULER_SECONDS=30`, `OUTCOME_CHECK_MINUTES=15`, `OUTCOME_GIVE_UP_HOURS=24`.

### Try it

```bash
python -m timers.scheduler test-summary   # a summary appears in the worker terminal within 30 seconds
python -m timers.scheduler list           # pending timers
```

To see an outcome recorded quickly, set `OUTCOME_CHECK_MINUTES=2` in `.env`, restart the worker, break `shop-ci`, then fix it. About two minutes after the fixed run finishes, the worker logs `Outcome ... passed`, and `data/decisions-YYYY-MM.jsonl` gains an `outcome` record.

### Done when

- A test summary appears in the worker terminal
- A failure followed by a fix produces an `outcome` record with `result: passed` and the time to resolution
- If the agent sets a follow-up, it wakes up on time and reports again

## Stage 3: memory

Memory has two layers.

**1. Signature memory, decided by code.** When a failure arrives, the watcher looks up earlier episodes in the same repo with the same `error_signature_hash`, straight from the decision log. That sets `novelty`:

| Novelty | Meaning |
| --- | --- |
| `new` | No earlier failure in this repo has this error signature |
| `known` | At least one has. The agent also gets a short history: up to 5 earlier episodes, what was diagnosed and proposed, and whether the next run passed |
| `unknown` | No signature, or one too generic to group on (a bare "exit code 1") |

The agent no longer decides novelty. Anything the research measures the agent against comes from code, not the model.

**2. File memory, written by the agent.** The `memory/` folder is created on first start:

```
memory/
  instructions.md   your standing rules (copied from instructions.example.md); the agent can read, never write
  index.md          one line per note, kept by the watcher
  reported.md       what has been sent to you (filled by the outbox in Stage 4)
  notes/            lasting knowledge, e.g. notes/flaky-tests.md
  progress/         working notes for a failure still being followed up
```

Instructions, the index and reported load into every run. The agent opens notes with `read_note` and writes with `write_note`. Because notes are written from untrusted logs, writes are fenced: only `notes/` and `progress/`, simple lowercase names, redacted, at most 4,000 characters per write and 20,000 per note, 50 notes in total, 3 writes per failure. Every write is logged as a `remembered` record. `memory/` is git-ignored apart from the example instructions.

Edit `memory/instructions.md` to give the watcher standing rules. Read `memory/index.md` to see what it has learned.

Settings in `.env`: `MEMORY_ENABLED=true` (set `false` to hide memory from the agent for a with-and-without comparison; novelty is still recorded) and `MEMORY_DIR=memory`.

### Done when

- The same flaky test fails twice, and the second diagnosis recognises it without being told
- The second failure's `detected` record says `novelty: known`, with `prior_episodes` and `matched_episodes`
- Any note the agent writes appears in `memory/notes/`, in `memory/index.md` and as a `remembered` record

## Stage 4: Telegram

Every pipeline failure sends you a Telegram message: the repo, branch and run, the agent's diagnosis and proposed action, and a link to the run. There is no quiet mode. Follow-ups the agent schedules are sent too, and the 08:00 daily summary arrives the same way.

How it works: the worker never calls Telegram. It queues each message in the `outbox` table, and a dispatcher ticked inside the worker loop sends whatever is due. If Telegram is down or your network drops, nothing is lost: the dispatcher retries after 1, 5, 15 and 60 minutes, then marks the message failed. A wrong token or chat ID is not retried. Messages are redacted before they are queued, only go to `TELEGRAM_CHAT_ID`, and the bot token never appears in a log or error.

### Setup

1. In Telegram, open @BotFather, send `/newbot`, and copy the token.
2. Open your new bot, press Start and send it any message.
3. Put the token in `.env` as `TELEGRAM_BOT_TOKEN=...`, then find your chat ID:
   ```bash
   source .env && curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getUpdates" | python3 -c "import sys,json; print(json.load(sys.stdin)['result'][0]['message']['chat']['id'])"
   ```
4. Put that number in `.env` as `TELEGRAM_CHAT_ID=...`.
5. Check it: `python -m outbox.dispatcher test` should put a message on your phone.

`python -m outbox.dispatcher list` shows the last messages and whether they were sent.

### Decision log

Each failure message writes a `notified` record when Telegram confirms delivery, or when the dispatcher gives up: `delivered`, `sent_at`, `attempts`, `error`. Stage 5 measures your response time from `notified.sent_at`.

### Done when

- `python -m outbox.dispatcher test` reaches your phone
- A pipeline failure reaches your phone with the diagnosis, and a `notified` record with `delivered: true` appears in the log
- The second failure of a known flaky test is sent too

## Stage 5a: approvals on Telegram

Alerts that need your decision now carry buttons:

| Proposal | Buttons |
| --- | --- |
| `retry` | Approve retry, Reject, Ignore instead |
| `fix` | I'll fix it, Reject, Retry instead |
| `escalate`, `ignore` | none (nothing to approve) |

Tap once. The alert is edited to show your answer and its buttons disappear; a second tap is ignored. Choosing the other action ("Ignore instead", "Retry instead") is recorded as `edited`. To say why, reply to the alert with `/reason your words`.

How it works: the worker asks Telegram for new taps every 3 seconds (`getUpdates`, so no public address is needed) and stores each one as an inbox event, deduplicated by Telegram's update ID. The same single worker then records it. Only taps and messages from `TELEGRAM_CHAT_ID` are accepted, and nothing about who tapped is stored.

**Nothing is re-run yet.** Approving a retry records your decision only; the re-run itself comes in Stage 5b, behind a token proxy.

### Decision log

- `decided`: `approved`, `rejected` or `edited` (with `edited_action`), and `response_seconds` from the alert's `notified.sent_at` to your tap. `decided_by` is always `maintainer`.
- `decided` with `no_response`: no tap within `DECISION_NO_RESPONSE_HOURS` (default 24). The alert is edited to say so.
- `annotated`: your `/reason`, redacted, linked to the alert's episode.

### Done when

- A retry or fix alert arrives with buttons
- A tap edits the alert and writes a `decided` record with a response time
- `/reason ...` as a reply writes an `annotated` record

## Stage 5b: the CI proxy and real re-runs

From now on the worker and the agent never hold a GitHub or GitLab token. A small proxy does:

```
worker / agent tools  --(no token)-->  CI proxy on 127.0.0.1:8001  --(token)-->  GitHub / GitLab
```

The proxy (`proxy/ci_proxy.py`) is the only process that reads `.env.ci`. It forwards only a short allowlist: reading a run, its jobs and a job's log, listing later runs, and one write, re-running the failed jobs of a run (GitHub `rerun-failed-jobs`, GitLab pipeline `retry`), and only for repos in `ALLOWED_REPOS` / `ALLOWED_GITLAB_PROJECTS`. Everything else gets 403. Every request, forwarded or refused, is written to the `audit` table. The worker refuses to start if `GITHUB_TOKEN` or `GITLAB_TOKEN` is visible to it.

When you approve a retry (or change a fix to "Retry instead"), the watcher, never the agent, re-runs the failed jobs through the proxy, writes an `applied` record, and tells you on Telegram. The outcome check already scheduled for that failure then records whether the re-run passed. The agent has no tool that can change anything in CI.

### Setup

1. Give the tokens the scope a re-run needs:
   - GitHub fine-grained token: Actions **read and write** on the repos you watch (Contents read stays).
   - GitLab token: the `api` scope (`read_api` cannot retry a pipeline).
2. Move both tokens out of `.env` into a new `.env.ci` (template: `env.ci.example`). Delete them from `.env`.
3. Run the proxy in a fourth terminal: `python -m proxy.ci_proxy`.

`python -m proxy.ci_proxy audit` shows the last 20 requests.

### Decision log

- `applied`: `applied` (true or false), `action_taken: retry`, `applied_by: human` (you approved; the watcher executed), `new_run_id`, `error`.

### Done when

- The worker refuses to start while a CI token is in `.env`
- A retry alert, approved with a tap, re-runs the failed jobs and writes `applied`
- The audit shows the re-run, and a refused call never reaches GitHub

## Telegram on proxy refusals (25 December 2026)

Whenever the CI proxy refuses a call, your phone gets a message saying what was refused and why.
The proxy is unchanged and holds no Telegram token: it writes each refusal to the `audit` table,
and the worker (`outbox/refusals.py`) turns new refused rows into one outbox message.

- At most one message per minute, listing up to 5 refusals and "and N more". Refusals inside the
  minute wait for the next message; none are dropped.
- The refused path, provider, purpose and reason are untrusted: redacted, flattened to one line,
  cut to a safe length, and sent as plain text.
- The last audit row handled is saved in the `state` table together with the queued message, so a
  restart neither repeats nor misses a refusal. On the first run, older refusals are skipped.

Try it (proxy and worker running):

    curl -s -X POST -H "X-Watcher-Purpose: demo" \
      http://127.0.0.1:8001/github/repos/<owner>/<repo>/actions/runs/1/cancel

## Stage 6: the watcher on AWS

One EC2 t4g.small in Paris (eu-west-3) runs four containers with Docker Compose: Caddy (HTTPS on a
free `<ip>.sslip.io` name), the webhook handler, the worker and the CI proxy. About 20 USD a month.

- **Secrets** live in SSM Parameter Store (SecureString) under `/pipeline-watcher/app/` (your `.env`)
  and `/pipeline-watcher/ci/` (your `.env.ci`). At boot and on every deploy the server writes them to
  `/etc/pipeline-watcher/`; only the proxy container gets the CI tokens. Terraform never sees a secret.
- **The containers cannot reach the server's AWS role:** IMDSv2 with a hop limit of 1.
- **No SSH.** Ports 80 and 443 only. A shell: `terraform -chdir=deploy/terraform output -raw shell`.
- **Data** (watcher.db, data/, memory/) is on its own EBS volume, snapshotted daily and kept 14 days.
  The volume has `prevent_destroy`, so `terraform destroy` stops before deleting it.
- **Code** reaches the server as a bundle in a private S3 bucket; `deploy/deploy.sh` uploads it and
  rebuilds the containers through SSM Run Command.
- A budget email at 25 USD a month.

Steps, on the Mac, from the repo folder:

1. `cp deploy/terraform/terraform.tfvars.example deploy/terraform/terraform.tfvars` and set `alert_email`.
2. `terraform -chdir=deploy/terraform init && terraform -chdir=deploy/terraform apply`
3. `deploy/put-secrets.sh` (key names are printed, values never)
4. Stop the watcher on the Mac: Ctrl+C in the smee, handler, worker and proxy terminals.
   Only one worker may run anywhere, or two would answer the same Telegram taps.
5. `deploy/deploy.sh`
6. `deploy/migrate-data.sh` (once: copies watcher.db, data/ and memory/ to the server)
7. Point both webhooks at the new URLs (`terraform -chdir=deploy/terraform output`), keeping their secrets.
8. Check: `curl https://<domain>/healthz`, then break a pipeline on each platform with the laptop closed.

After a code change: `deploy/deploy.sh`. After a secret change: `deploy/put-secrets.sh`, then `deploy/deploy.sh`.
Logs: open a shell, then `cd /opt/pipeline-watcher/app/deploy && sudo docker compose -p pipeline-watcher logs -f worker`.
