# Decision record schema changelog

Versioning rules:

- **Patch (1.0.x):** documentation only.
- **Minor (1.x.0):** a new optional field or a new enum value. Old records stay valid.
- **Major (x.0.0):** a field renamed or removed, or a meaning changed. Ships with a migration script in `research/migrations/`.

Every record carries its own `schema_version`, so files with mixed versions load safely.

## 1.4.0 (2026-12-18)

Minor, for Stage 4 (Telegram outbox), watcher 0.5.0:

- New record type `notified`, written once per failure message when Telegram confirms delivery or the
  dispatcher gives up: `channel` (telegram), `message_kind` (alert, follow_up), `delivered`, `sent_at`
  (null when not delivered), `attempts`, `error`.
- `proposed.sent_at` stays null for good. The log is append-only, so delivery time lives in `notified`.
  Response time (Stage 5) is `decided.ts` minus `notified.sent_at`.
- Every failure is notified (decision 9 Dec 2026). There is no quiet mode, so no notify choice is logged.
- `diagnosed.diagnosis_source` gains `agent_error`: the agent could not run (for example the Claude API
  was unreachable). The failure is still proposed as `escalate` and still notified.

## 1.3.0 (2026-12-09)

Minor, watcher 0.4.1: `diagnosed` gains two fields that record how a decision was reached.

- `confidence_reason`: the agent's own short reason for its confidence level (it was already asked for
  in report_diagnosis, but only the level was stored).
- `tool_sequence`: the names of the tools the agent called, in order, ending with `report_diagnosis`
  (at most 30). Names only: tool inputs and outputs can hold log text and secrets, so they are not stored.

Records from 1.0.0 to 1.2.0 stay valid; they simply lack these two fields.

## 1.2.0 (2026-12-09)

Minor, for Stage 3 (memory), watcher 0.4.0:

- `detected` gains `novelty` (new, known, unknown), `prior_episodes`, `first_seen` and `matched_episodes`
  (up to 5 earlier episode IDs, newest first). Novelty is now decided by the watcher from the error
  signature, not by the agent.
- `diagnosed` gains `memory_shown`: whether memory was in the agent's task (`MEMORY_ENABLED`). Its `novelty`
  is copied from the watcher's lookup.
- New record type `remembered` (`note_path`, `write_mode`, `chars_written`, `note_summary`) for every note
  the agent writes to its memory folder.

1.0.0 and 1.1.0 records stay valid. Note that in 1.0.0 and 1.1.0 records, `diagnosed.novelty` was the
agent's own guess (always `unknown` under prompt 2026-12-09.2), so compare it with care.

## 1.1.0 (2026-12-09)

Minor: new record type `scheduled` (fields `purpose`, `due_at`, `set_by`, `note`, `attempt`), written whenever
the watcher or the agent schedules a check for later: automatic outcome checks (`set_by: policy`) and
follow-ups the agent sets itself (`set_by: agent`). Watcher 0.3.0 also writes `outcome` records.
1.0.0 records stay valid.

## 1.0.0 (2026-12-09)

First version. Record types: `detected`, `diagnosed`, `proposed`, `decided`, `applied`, `outcome`, `annotated`.
Watcher 0.2.0 writes `detected`, `diagnosed`, `proposed` and policy-made `decided` records.
`sent_at`, human `decided`, `applied`, `outcome` and `annotated` records arrive with later stages.
