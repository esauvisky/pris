Schedule a job. The job belongs to the person of this conversation: each run executes `prompt` in a fresh conversation as that person, with their profile, and the final answer is sent to the target Telegram chat. Returns the created job row.

- `name`: short label shown in failure notices.
- `kind` and schedule:
  - `cron`: `schedule_expr` is a 5-field cron expression (minute hour day month weekday) in the configured timezone.
  - `interval`: `schedule_expr` is a positive integer number of minutes; first run is one interval from now.
  - `once`: `run_at` is a future ISO-8601 timestamp (e.g. `2027-01-15T18:30:00`; naive timestamps use the configured timezone). Deleted after a successful run.
- `prompt`: runs without prior conversation context or user interaction. Include everything needed: goal, skills to load, scripts to run, expected output format, and when to stay silent.
- `deliver_chat_id`: omit it to deliver to the owner's own Telegram chat; that errors when the owner has none. Another chat (a user name, `<chat_id>`, or `<chat_id>:<topic_id>`) is for admins only and must be a user's chat or `telegram.home_channel`.
- `model`: optional model id; admins only. Defaults to `agents.cron.model` at run time. A job a filtered model would refuse, hedge on or misread gets the profile's `abliterated_model`.

A job that checks many items or often has nothing to do should pre-filter with `mcp__pris__classify` in its prompt (when that tool exists) and do the expensive work only on what scores above a threshold.

Jobs run sequentially. Jobs due during downtime run when the harness restarts. A job is disabled when its owner is deleted.
