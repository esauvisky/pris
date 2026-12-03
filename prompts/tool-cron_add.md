Schedule a job. On each run, `prompt` executes in a fresh conversation and the final answer is sent to the target Telegram chat. Returns the created job row.

- `name`: short label shown in failure notices.
- `kind` and schedule:
  - `cron`: `schedule_expr` is a 5-field cron expression (minute hour day month weekday) in the configured timezone.
  - `interval`: `schedule_expr` is a positive integer number of minutes; first run is one interval from now.
  - `once`: `run_at` is a future ISO-8601 timestamp (e.g. `2027-01-15T18:30:00`; naive timestamps use the configured timezone). Deleted after a successful run.
- `prompt`: runs without prior conversation context or user interaction. Include everything needed: goal, skills to load, scripts to run, expected output format, and when to stay silent.
- `deliver_chat_id`: target chat. Omitted uses `telegram.home_channel`. Otherwise an allowed user name, `<chat_id>`, or `<chat_id>:<topic_id>`. Non-allowlisted targets error.
- `model`: optional model id; defaults to `agents.cron.model` at run time.

Jobs run sequentially. Jobs due during downtime run when the harness restarts.
