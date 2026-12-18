Schedule a job. The job belongs to the person of this conversation: each run executes `prompt` in a fresh conversation as that person, with their profile, and the final answer is sent to the target Telegram chat. Returns the created job row.

- `name`: short label shown in failure notices.
- `kind` and schedule:
  - `cron`: `schedule_expr` is a 5-field cron expression (minute hour day month weekday) in the configured timezone.
  - `interval`: `schedule_expr` is a positive integer number of minutes; first run is one interval from now.
  - `once`: `run_at` is a future ISO-8601 timestamp (e.g. `2027-01-15T18:30:00`; naive timestamps use the configured timezone). Deleted after a successful run.
- `skills`: optional list of skill names; the harness loads them into the job's prompt, in this order, on every run (a skill switched off or deleted later fails the run). Put the job's procedure in a skill and list it here, never in `prompt`: a procedure copied into a prompt drifts from the skill, which turns and reflection keep improving.
- `prompt`: runs without prior conversation context or user interaction. Only what is specific to this job: its parameters (what, which item, which date), the expected output when no skill says it, and when to stay silent. Do not repeat what its skills say or tell it to load them.
- `deliver_chat_id`: omit it to deliver to the owner's own Telegram chat; that errors when the owner has none. Another chat (a user name, `<chat_id>`, or `<chat_id>:<topic_id>`) is for admins only and must be a user's chat or `telegram.home_channel`.
- `model`: optional model id; admins only. Defaults to the cron channel's main role at run time. A job a filtered model would refuse, hedge on or misread gets an abliterated role's model (`models` in config.json, usually `abliterated`).

A job that checks many items or often has nothing to do should pre-filter with `mcp__pris__classify` (when that tool exists; say so in its skill) and do the expensive work only on what scores above a threshold.

Jobs run sequentially. Jobs due during downtime run when the harness restarts. A job is disabled when its owner is deleted.
