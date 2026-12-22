[Prompt doctor apply batch {{batch_id}} for run {{run_id}}: {{count}} findings]

Apply the selected prompt-doctor findings listed in `{{batch_path}}`.

Selected findings:
{{items_summary}}

Rules:
- Read `{{batch_path}}` first for each finding's full `evidence`, `suggestion`, and `admin_instruction`.
- When `admin_instruction` is non-empty, follow it strictly: it overrides or refines `suggestion`.
- Apply findings most severe first (`error`, `warn`, `info`, `ship`).
- Brain files (`brain/...`): edit directly. Leave them uncommitted so they wait in the admin `#inbox`. Never run git write commands in `$PRIS_ROOT/brain`.
- Shipped source files (`src/...`): load the `pris-development` skill and follow its procedure (clone to `$PRIS_WORK_DIR/src`, edit, run checks and tests, apply to `$PRIS_ROOT/src`, commit). If you need to restart the service via `restart_when_idle`, write `{{result_path}}` BEFORE calling `restart_when_idle`.
- Cron job fixes: use the `cron_*` tools.
- Never silently skip an item. If a finding cannot be applied safely (missing prerequisite or contradiction not settled by `admin_instruction`), leave its file untouched and record `status: "failed"` or `"open"` with the reason.
- Before ending the turn, write per-finding outcomes to `{{result_path}}` as JSON:
  `{"results": {"<id>": {"status": "applied" | "failed" | "open", "note": "<one-line summary of change or reason>"}}}`
- Finish with a concise per-finding summary: number, file, and what changed (plus what waits in `#inbox` and any `src/` commit id).