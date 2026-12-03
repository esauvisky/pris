# Pris Harness - Agent Instructions

## Package Layout

```text
src/
├── AGENTS.md
├── pyproject.toml
├── config.example.json
├── deploy/                 # systemd unit templates (run as root)
├── prompts/                # shipped terse English default prompts
├── templates/              # starter persona files for `pris init`
└── pris/
    ├── __main__.py         # supervisor and CLI: python -m pris, init <root>, passwd <user>
    ├── init.py             # bootstrap a fresh root (`python -m pris init <root>`)
    ├── passwd.py           # set an admin password (`python -m pris passwd <user>`)
    ├── core/               # config, db, agent, runtime, commands, speech, brain, status
    ├── channels/           # web/ (app.py, auth.py, admin.py, static/, static/admin/), telegram/, voice.py, cron.py
    └── tools/              # built-in MCP server & tool modules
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

Always prefer native button/pill selectors whenever presenting selectable lists or asking the user to choose among discrete options (commands like `/model` and `/effort`, or agent-driven option pickers):

- Return structured choices via `CommandResult.choices` (`Choice(label, command)`).
- **Telegram** renders choices as an `InlineKeyboardMarkup` grid handled by `CallbackQuery`.
- **Web UI** renders `{type: "choices", items: [{label, command}]}` events as clickable choice pills inside the turn.

Do not force users to retype IDs or aliases when a visual selector can be offered.

## Agent Profiles

- `config.json["agents"]` has one profile per agent (`chat`, `voice`, `cron`): `model`, `effort`, `subagent.model`, `subagent.effort`.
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
- `full_access: false` restricts a turn to `WebSearch`, `WebFetch`, `Skill`, external `mcp_servers` marked `"restricted": true`, and `session_search` scoped to that user's conversations.

## Admin Panel

- `/admin` is a hash-routed SPA (`#status`, `#users`, `#agents`, `#prompts`, `#history`, `#cron`, `#brain`, `#skills`, `#config`, `#logs`) backed by `/api/admin/*` and protected by admin session auth.
- Every write goes through `pris.core`; `config.json` and `.env` are written atomically with mode `0o600`.
- Secrets are never returned unmasked; API views return `pris.core.config.SECRET_MASK` (`••••••••`), and saving that mask preserves the existing secret.
- Disabled skills are stored as `$PRIS_ROOT/brain/skills/<name>/SKILL.md.disabled`. Symlinked shipped skills are read-only and cannot be edited or disabled.
- Live service logs and recent errors are served from the in-memory `pris.core.status.LOG_BUFFER` ring buffer with secrets scrubbed.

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
