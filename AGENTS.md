# Pris Harness - Agent Instructions

## Package Layout

```text
src/
├── AGENTS.md
├── pyproject.toml
├── config.example.json
├── deploy/                 # systemd unit templates and pris-restart helper (run as root)
├── prompts/                # shipped terse English default prompts
├── templates/              # starter persona files for `pris init`
├── skills/                 # shipped read-only skills (pris-development/)
└── pris/
    ├── __main__.py         # supervisor and CLI: python -m pris, init <root>, passwd <user>
    ├── init.py             # bootstrap a fresh root (`python -m pris init <root>`)
    ├── passwd.py           # set an admin password (`python -m pris passwd <user>`)
    ├── core/               # config, db, agent, runtime, commands, speech, brain, status, restart
    ├── channels/           # web/ (app.py, auth.py, admin.py, static/, static/admin/), telegram/, voice.py, cron.py
    └── tools/              # built-in MCP server & tool modules (interaction, sessions, cron, telegram, speech, system)
```

### Import Boundaries
- `pris.core` never imports `pris.channels` or `pris.tools`.
- Only `pris.core.runtime` imports `pris.core.agent`.
- Channels and tools depend on `pris.core`, never the reverse.

## Cross-Integration Parity

Implement every feature, command, or behavior change across all applicable surfaces, not just the one requested:

- **Web** (`pris/channels/web/app.py` + `pris/channels/web/static/`)
- **Admin panel** (`pris/channels/web/admin.py` + `pris/channels/web/static/admin/`)
- **Telegram** (`pris/channels/telegram/`)
- **Voice** (`pris/channels/voice.py`)
- **Cron** (`pris/channels/cron.py`)
- **Built-in MCP server** (`pris/tools/`)

Every new feature or setting ships with its admin panel control; without one it is not done.

Keep shared logic (turn lifecycle, slash commands, persistence, config, speech) in `pris/core/`. If a feature genuinely does not apply to a surface (e.g. spoken voice has no slash commands), state why explicitly.

## Interactive Visual Selectors

Always prefer native button/pill selectors whenever presenting selectable lists or asking the user to choose among discrete options (commands like `/model` and `/effort`, or agent-driven clarifying questions via `mcp__pris__ask_user`):

- Return structured command choices via `CommandResult.choices` (`Choice(label, command)`).
- For agent-driven clarifying questions on interactive channels (`web`, `telegram`), `mcp__pris__ask_user` persists a `pending_questions` row and streams `{type: "question", id, question, options}` / `{type: "question_answered", id, answer, status}` events; typing a plain reply while a question is pending answers it directly instead of steering.
- **Telegram** renders command choices and `ask_user` options as `InlineKeyboardMarkup` grids handled by `CallbackQuery` (`ans:<qid>:<idx>` for questions).
- **Web UI** renders `{type: "choices", items: [{label, command}]}` as choice pills and `{type: "question", ...}` as an interactive question card (clickable option pills plus custom reply input).
- **Admin panel** lists pending questions in `#status` with a Cancel button (`POST /api/admin/questions/{id}/cancel`) and renders question/answer events in `#history`.

Do not force users to retype IDs or aliases when a visual selector can be offered.

## Live Task Feedback

- SDK task lifecycle messages (`TaskStartedMessage`, `TaskProgressMessage`, `TaskUpdatedMessage`, `TaskNotificationMessage`) are translated in `pris/core/agent.py` into `{type: "task", phase, task_id, task_type, tool_use_id, description, status, last_tool, summary}` events.
- Active subagents, shells, and monitors (deduplicated with foreground `Agent`, `Bash`, and `Monitor` tool calls) are surfaced live on Web UI (`.activities` strip), Telegram (live expanded progress quote), and Admin `#status` (`running_turns[].active_tasks`), and folded per task in `#history`.

## Agent Profiles

- `config.json["agents"]` has one profile per agent (`chat`, `voice`, `cron`, `reflect`): `model`, `effort`, `subagent.model`, `subagent.effort`.
- `pris.core.config.CHANNEL_AGENT` maps a channel to its profile. A new channel adds its entry there.
- Per-chat `/model` and `/effort` live in `chat_state` and override the profile.
- A cron job's `model` overrides the cron profile.
- Skill frontmatter: `effort:` is applied by the CLI, `model:` by the harness (PostToolUse hook of `Skill`, main agent only).

## Brain Versioning

- `$PRIS_ROOT/brain` is a git repository committed by the harness (`external changes` before a turn, `<channel> <user>: <title>` after a `result`).
- Each turn commit emits `{type: "brain", commit, files, diff}`, announced on the turn's channel (admin DM for voice and cron).
- `/undo` reverts the turn's brain commits, deletes its events, and rewinds the CLI session (`resume_session_at` + `fork_session`); `/retry` undoes and resends with current model/effort.

## Users & Access

- `config.json["users"]` defines users: `role` (`admin` or `user`), optional `telegram_id`, admin-only `password_hash`, and `full_access`.
- `web.username` must name a configured user; the open LAN chat speaks as that user.
- `/admin` and `/api/admin/*` require a signed HttpOnly cookie (`web.session_secret`) obtained via `/admin/login`; set the first password with `python -m pris passwd <user>`. Failed logins are throttled per IP.
- `full_access: false` restricts a turn to `WebSearch`, `WebFetch`, `Skill`, external `mcp_servers` marked `"restricted": true`, `session_search` scoped to that user's conversations, and `ask_user` on interactive channels (`web`, `telegram`).

## Admin Panel

- `/admin` is a hash-routed SPA (`#status`, `#users`, `#agents`, `#prompts`, `#history`, `#cron`, `#brain`, `#skills`, `#config`, `#logs`) backed by `/api/admin/*` and protected by admin session auth.
- Every write goes through `pris.core`; `config.json` and `.env` are written atomically with mode `0o600`.
- Secrets are never returned unmasked; API views return `pris.core.config.SECRET_MASK` (`••••••••`), and saving that mask preserves the existing secret.
- Disabled skills are stored as `$PRIS_ROOT/brain/skills/<name>/SKILL.md.disabled`. Symlinked shipped skills are read-only and cannot be edited or disabled.
- Live service logs and recent errors are served from the in-memory `pris.core.status.LOG_BUFFER` ring buffer with secrets scrubbed.

## Nightly Reflection

- Configured via `config.json["reflection"]` (`enabled`, `at` in `HH:MM` of `timezone`) and `agents.reflect`; `reflection_loop` runs independently of `cron.enabled`.
- Days without conversations are skipped. Otherwise the harness writes the day's transcripts (all non-`reflect` channels, secrets scrubbed) to `work/transcripts.md` and starts a `reflect` turn with `prompts/reflect.md`.
- Only `brain/MEMORY.md`, `brain/USER.md`, `brain/memory/`, and non-shipped `brain/skills/` directories may be modified; the harness reverts any other change in `brain/` (`brain.revert_disallowed`) and reports it alongside the single brain commit diff to the admin's Telegram DM.

## Safe Restart with Rollback

- Full-access turns can call `restart_when_idle(continue_prompt)`, and admins can run `/restart` (Telegram or Web) or trigger a restart from `#status` in `/admin`, to record `$PRIS_ROOT/data/restart.json`.
- Once no turns are running, the supervisor launches `deploy/pris-restart` outside the service cgroup via `systemd-run`.
- `deploy/pris-restart` restarts the unit (`PRIS_SERVICE_UNIT`, default `pris.service`), checks `/healthz` (or 5 s stable `MainPID` when no HTTP channel is configured) for up to 60 s, and on failure checks out the previous git commit, restarts again, and alerts the admin directly via the Telegram Bot API.
- After a healthy restart, the supervisor consumes `restart.json` and runs `continue_prompt` in the originating conversation.

## Shipped Skills

- Shipped skills live under `src/skills/<name>/SKILL.md` (including `pris-development`) and are symlinked into `$PRIS_ROOT/brain/skills/` at startup by `brain.sync_shipped_skills()`.
- A non-symlink brain skill with the same name raises `FileExistsError` and stops startup for manual resolution.
- Shipped skills are read-only in the admin panel and excluded from nightly reflection edits.

## Terse English Defaults

All code strings, command replies, progress indicators, Web UI copy, and shipped `prompts/*.md` files must be terse, clear English. No verbose prose, no i18n framework, and no hardcoded non-English strings in this repo.

## Prompt Layering

Never hardcode model-facing prompts, system instructions, message wrappers, or MCP tool descriptions in Python.

- Shipped English defaults live in `src/prompts/<name>.md`.
- User overrides live in `$PRIS_ROOT/brain/prompts/<name>.md` and take precedence per file.
- Always load prompts through `pris.core.config.load_prompt(name, **values)`. Missing prompts or markers must raise loudly.

## Generic External Integrations

Keep `pris/` completely free of domain-specific or personal services (no Home Assistant, Tralha, hostnames, IPs, or personal data). External integrations plug in at runtime via:

- `$PRIS_ROOT/.env` (injected into the agent shell environment and secret scrubber)
- `$PRIS_ROOT/config.json["mcp_servers"]` (dynamically registered MCP servers)
- `$PRIS_ROOT/config.json["voice"]["announce"]` (generic HTTP webhook for late voice replies)

## Operational Notes

- **Root ownership**: `pris.service` and `pris-browser.service` run as `root` with `PRIS_ROOT=/root/pris` and `UMask=0077`.
- **Safe restarts**: before restarting `pris.service`, confirm no `claude` CLI turn is active: `ps -eo args | grep -c "[_]bundled/claude"` must print 0 (`pgrep -f` also counts the shell that runs it).
- **Web auth**: the chat stays open on the LAN (a reverse proxy handles external auth); `/admin` and `/api/admin/*` require an admin session cookie.
