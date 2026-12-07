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
    ├── __main__.py         # supervisor and CLI: python -m pris, init <root>, useradd <name> <preset> [telegram_id]
    ├── init.py             # bootstrap a fresh root (`python -m pris init <root>`)
    ├── passwd.py           # account CLI: add an account (`useradd`)
    ├── core/               # config, permissions, users, db, agent, runtime, commands, speculation, speech, brain, status, restart, websessions, skills
    ├── channels/           # web/ (app.py, auth.py, identity.py, admin.py, static/, static/admin/), telegram/, voice.py, webhook.py, cron.py
    └── tools/              # built-in MCP server & tool modules (interaction, sessions, cron, telegram, speech, system, purchases)
```

### Import Boundaries
- `pris.core` never imports `pris.channels` or `pris.tools`.
- Only `pris.core.runtime` imports `pris.core.agent`.
- Channels and tools depend on `pris.core`, never the reverse.
- `pris.core.permissions` imports nothing from `pris` at module level: `pris.core.config` imports it.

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
- Purchase approvals (`mcp__pris__request_purchase_approval`) are decided with buttons: **Telegram** sends every admin Approve and Deny (`pa:<id>:a`, `pa:<id>:d`; only accounts with `manage_users` are served, a later press answers `already <status>.`); the **Admin panel** lists pending approvals in `#status` with Approve and Deny (`POST /api/admin/approvals/{id}/decide`, needs `manage_users`) and renders the events in `#history`; the **Web UI** shows `Waiting for approval: <summary> (R$ <amount>)` in the turn and replaces it with the decision.

Do not force users to retype IDs or aliases when a visual selector can be offered.

## Live Task Feedback

- SDK task lifecycle messages (`TaskStartedMessage`, `TaskProgressMessage`, `TaskUpdatedMessage`, `TaskNotificationMessage`) are translated in `pris/core/agent.py` into `{type: "task", phase, task_id, task_type, tool_use_id, description, status, last_tool, summary}` events.
- Active subagents, shells, and monitors (deduplicated with foreground `Agent`, `Bash`, and `Monitor` tool calls) are surfaced live on Web UI (`.activities` strip), Telegram (live expanded progress quote), and Admin `#status` (`running_turns[].active_tasks`), and folded per task in `#history`.

## Agent Profiles

- `config.json["agents"]` has one profile per agent (`chat`, `voice`, `cron`, `reflect`; the `webhook` channel uses `chat`): `model`, `effort`, `subagent.model`, `subagent.effort`.
- `pris.core.config.CHANNEL_AGENT` maps a channel to its profile. A new channel adds its entry there.
- Per-chat `/model` and `/effort` live in `chat_state` and override the profile.
- A cron job's `model` overrides the cron profile.
- Skill frontmatter: `effort:` is applied by the CLI, `model:` by the harness (PostToolUse hook of `Skill`, main agent only).

## Brain Versioning

- `$PRIS_ROOT/brain` is a git repository committed by the harness (`external changes` before a turn, `<channel> <user>: <title>` after a `result`).
- Each turn commit emits `{type: "brain", commit, files, diff}`, announced on the turn's channel (the DM of every admin for voice, cron and webhook turns).
- `/undo` reverts the turn's brain commits, deletes its events, and rewinds the CLI session (`resume_session_at` + `fork_session`); `/retry` undoes and resends with current model/effort.
- At the end of every turn (`runtime._gate_brain`) the harness reverts the brain changes the turn's person may not make and stores `{type: "notice", text: "reverted disallowed brain changes: ..."}`: the own profile needs `edit_own_profile`, `SOUL.md` and `IDENTITY.md` `edit_persona`, `MEMORY.md` and `memory/` `edit_memory`, `USER.md` and other profiles `manage_users`, `skills/` `edit_skills`, `prompts/` `edit_prompts`, everything else `shell` (`permissions.brain_path_permission`). Turns share one working tree: a path is kept while any running turn may change it. The notice shows in the web chat, as a Telegram message after the answer, and in the admins' DM for turns without a chat. The admin panel's editors and the commit revert apply the same table to the signed-in admin.

## Model and Effort Choices

- `/model` and `/effort` without args return choice pills plus a `default` pill; `/model default` and `/effort default` clear the per-chat override (`chat_state` field NULL) so the agent profile applies again.

## Voice Debounce and Side-Effect Gate

- Every voice request speaks one opener from `voice.openers` (optional list of strings, defaults shipped in `config.example.json`) as the first text frame, before the turn produces anything, so streaming TTS starts immediately instead of waiting for the answer. The opener carries `[fast]` tags for ElevenLabs v3 speed.
- The voice server also speaks an Ollama-compatible API (`GET /api/tags`, streaming `POST /api/chat`, same bearer key) next to the OpenAI-style `/v1/chat/completions`. A voice client's stock Ollama integration streams the reply into TTS as it is generated, with no custom integration code. The reply is streamed as an opener, then one sentence at a time, each followed by a blank line (the client splits sentences there at once, even before a `[tag]`), and the opener is padded with whitespace past the client's 60-character streaming threshold.
- A voice request merges into the previous one when that request's reply is still pending or was returned less than `voice.merge_seconds` ago (optional, default 4.0). The previous turn is stopped (`runtime.stop_turn`), the new turn runs `merge_utterances(previous, new)` in the same conversation, and the earlier HTTP request returns an empty-content reply (Home Assistant then speaks nothing; unverified). A request whose reply was the late-answer ack is not merged. Side effects the stopped turn already ran may be repeated.
- `pris/core/speculation.py` gates voice turns: a `PreToolUse` hook in `agent.py` makes every tool outside `READ_ONLY_TOOLS` wait until `voice.confirm_seconds` (optional, default 2.0) have passed with no newer request in the conversation. Read-only tools and thinking run immediately.

## Webhook Channel

- Optional `config.json["webhook"]`: `host`, `port`, `hooks: {name: {token, user, prompt_template, announce_to_telegram}}`. Served on its own uvicorn port (like voice), not on the web app, which is open on the LAN.
- `POST /hook/<name>` with `Authorization: Bearer <token>` (`hmac.compare_digest`; unknown name and wrong token both return 401). The JSON body replaces `{{body}}` in `prompt_template`; a new conversation with source `webhook` and the `chat` agent profile starts, and `{conversation_id}` returns with 202. The turn runs as the account or built-in user the hook's `user` names, with that user's permissions. With `announce_to_telegram` the reply goes to the DM of every admin; brain notices go there whenever Telegram is configured.
- Hooks are edited in the admin `#config` webhook card; recent webhook conversations show in `#history`; the channel state shows in `#status`.
- The admin panel refuses to save a hook whose user does not exist, and a user a hook names cannot be deleted or renamed until the hook is changed.

## Users & Access

- Accounts live in the `users` table (`pris/core/users.py`): name, optional Telegram id, a permission map with every key of `pris/core/permissions.py`, a skill checklist and a profile file. There are no roles: the presets Admin, Trusted and Guest only fill the toggles. Add the first account with `python -m pris useradd <name> <admin|trusted|guest> [telegram_id]`.
- Two built-in rows, `voice` and `guest`, hold editable permission sets. They cannot be renamed, deleted or linked.
- A turn runs as an `Actor` (user id, name, permission map, skill checklist, profile path), passed to `runtime.start_or_steer`. Web: the actor of the caller's session (its account when linked, a guest otherwise). Telegram: the account with the sender's Telegram id. Voice: the built-in user `voice`. Cron: the job's owner (or the system actor `cron` when ownerless). Reflection: the system actor `reflect`. Webhook: the user its hook names.
- The system prompt is built per person: `IDENTITY.md` and `SOUL.md` always; `USER.md` and `MEMORY.md` only with `household_memory`; the person's profile file (`users/<name>.md`, or whatever `users.profile_path` holds); the harness prompt; on voice the voice prompts; and last a permission block from `prompts/permissions.md`, filled with one sentence per rule permission from `prompts/permission-rules.md` (an `allowed` and a `denied` sentence per key; a missing entry stops the turn). System actors get no block.
- Locks read the actor's permission map: CLI tools (`shell`, `web_search`), external `mcp_servers` (each entry's optional `permission`; `shell` without one), built-in tools (`search_own` and `search_all`, `restart`, `reminders_own`, `message_people`, `paid_generation`). `ask_user` exists for everyone on interactive channels (`web`, `telegram`).
- Channel and command locks: the bot serves an account only with `telegram_chat`; `POST /api/chat` needs `web_chat`; photos, documents and audio files need `uploads` on both (a Telegram voice note is speech and does not). `/model` and `/effort` need `choose_model`, `/restart` needs `restart`, `/cron` needs `reminders_own`: `commands.commands_for(actor)` lists what somebody may run, `/api/commands` returns it, and a command outside it answers `not allowed.`. On the admin panel, `POST`/`DELETE /api/admin/restart` need `restart` (`#status` hides the restart buttons without it) and `GET /api/admin/browser` needs `logged_in_browser` (the `#browser` nav link is hidden without it). Voice has no slash commands and no uploads.
- A message steers a running turn only when it comes from the same actor. Another person's message waits for the turn to end.
- `/admin` and `/api/admin/*` require a linked web session (`pris_session`) whose account holds `admin_panel` (unlinked or missing sessions redirect `/admin` to `/` and return `401` on `/api/admin/*`; linked accounts without `admin_panel` get `403`). The web chat shows an Admin panel icon in the header when `me.admin_panel` is true. The Users page and its API also need `manage_users`.
- Admins are the accounts that hold `manage_users`. What a turn without a chat of its own has to report (brain diffs of voice, cron, webhook and continuation turns, reflection reports, restart alerts) goes to the Telegram DM of every admin that has a Telegram id.
- `config.json` with a `users`, `web.username`, `mcp_servers.*.restricted`, or `webhook.hooks.*.full_access` key fails to load.
- The web chat asks each visitor for a name: `POST /api/session` creates a `web_sessions` row and sets the HttpOnly cookie `pris_session` (random token, stored as SHA-256, one year). Every chat route depends on `identity.require_session` and serves only the caller's conversations; a foreign conversation id answers 404.
- An unlinked session is a guest: its turns run with the built-in `guest` user's permissions under the user id `session:<web_sessions.id>`. The web chat key is `web:<user id>`.
- Linking: `POST /api/link-code` returns a 6-character single-use code valid 10 minutes. Sent to the bot in a private chat (`websessions.redeem_link_code`), it attaches the session to the account of that Telegram id, or creates one from the session's name (Guest preset plus `telegram_chat`, numeric suffix when the name is taken), and moves the session's conversations, audit and usage rows to it. Five wrong codes lock a Telegram id for 10 minutes. The bot answers `linked: <name>.` and ignores everything else from people without an account.
- `#users` lists guest sessions read-only; a user's page lists the linked devices with a sign-out (`GET /api/admin/sessions`, `DELETE /api/admin/sessions/{id}`, both need `manage_users`). A signed-out browser is asked for a name again. There is no self sign-out.
- `GET /api/browser` returns the shared noVNC link and its password to web sessions whose user holds `logged_in_browser`; the web chat shows a browser icon for them that opens the view in a new tab. One browser and one link for everyone.
- Voice turns run as the built-in user `voice` ("Voice speaker" on the Users page, Trusted preset when seeded). The API key authenticates the speaker, not a person: whoever talks gets that user's tools, permission block and skills.
- A cron job has an owner (`cron_jobs.owner_user_id`). It runs as the owner, with the owner's permissions, skills and profile, while the owner holds `reminders_own`; otherwise it is marked `error: owner lacks reminders_own` and the home channel is told. A job with no owner runs as the system user `cron`. Deleting a user clears the owner of their jobs and disables them. Without `reminders_all` the cron tools and `/cron` show and change only the caller's jobs and deliver only to the caller's own Telegram chat; a job model needs `choose_model`.
- A person with `purchases` and a `purchase_limit` gets `mcp__pris__request_purchase_approval(summary, amount)` when Telegram is configured. Above the limit it stores a `purchase_approvals` row, sends Approve and Deny buttons to every account with `manage_users` and a Telegram id, and waits up to 10 minutes. It stores `{type: "approval", id, summary, amount, status}` and `{type: "approval_decided", id, status, decided_by}` events. An approval still pending when its turn ends or the process starts is closed as `timeout`.

## Admin Panel

- `/admin` is a hash-routed SPA (`#status`, `#users`, `#agents`, `#prompts`, `#history`, `#usage`, `#memory`, `#browser`, `#cron`, `#brain`, `#skills`, `#config`, `#logs`) backed by `/api/admin/*` and protected by admin session auth.
- `#users` lists the accounts and the built-ins `voice` and `guest` (needs `manage_users`, like its API). `#users/<id>` edits name, Telegram id and the permission map (presets, group toggles, one toggle or number per permission, each marked `lock` or `rule`). `#users/<id>/profile` edits the person's profile file in the file workbench.
- Every write goes through `pris.core`; `config.json` and `.env` are written atomically with mode `0o600`.
- Secrets are never returned unmasked; API views return `pris.core.config.SECRET_MASK` (`••••••••`), and saving that mask preserves the existing secret.
- `#prompts`, `#skills` and `#memory` share one file workbench (`createWorkbench` in `admin.js`): resizable list, history and editor columns. The history lists the brain commits that touched the file (`GET /api/admin/file-history?kind=&name=`, `kind` is `persona`, `prompt`, `skill`, `memory` or `profile` (`name` is then the user id and the request needs `manage_users`)); an entry opens a side-by-side before/after view (`GET /api/admin/file-history/{sha}`) whose right side is editable and saves as the current file in a new commit. The server derives the brain path from `kind` and `name`. A doc may carry a proposal (only `#skills` does): a held change shown side by side with Accept and Discard.
- Disabled skills are stored as `$PRIS_ROOT/brain/skills/<name>/SKILL.md.disabled`. Symlinked shipped skills are read-only and cannot be edited or disabled.
- `#usage` shows token and cost totals per day, model, and channel (`GET /api/admin/usage?days=N`) from the `usage` table, one row per turn written by `runtime._drive` from the `result` event.
- `#memory` edits `brain/MEMORY.md`, `brain/USER.md`, and `brain/memory/*.md` (atomic writes, other paths rejected); the next turn's external-change commit records edits.
- `#browser` embeds noVNC from `browser.novnc_url` (shown only when set); the VNC password is returned unmasked only by `GET /api/admin/browser` (needs `logged_in_browser`, hidden in the nav without it), never by the config view.
- `#status` lists the per-chat `/model` and `/effort` overrides read-only.
- `#cron` shows each job's owner and sets it in the job form (any user; "no owner" only on an existing job). `POST /api/admin/cron` without `owner_user_id` makes the signed-in admin the owner.
- Live service logs and recent errors are served from the in-memory `pris.core.status.LOG_BUFFER` ring buffer with secrets scrubbed.

## Nightly Reflection

- Configured via `config.json["reflection"]` (`enabled`, `at` in `HH:MM` of `timezone`) and `agents.reflect`; `reflection_loop` runs independently of `cron.enabled`.
- Days without conversations are skipped. Otherwise the harness writes the day's transcripts (all non-`reflect` channels, secrets scrubbed) to `work/transcripts.md` and starts a `reflect` turn with `prompts/reflect.md`. Only conversations of users with `learn_from_chats` are written (ownerless cron turns are system turns and count as the household's; voice runs as the built-in `voice` user governed by its own `learn_from_chats` permission); each header names the speaker and their profile file: `## [<source>] <name> - <title> (<id>, <time>) [profile: <path or none>] [skills: yes|no]`.
- Only `brain/MEMORY.md`, `brain/USER.md`, `brain/memory/`, `brain/users/` (profiles), and non-shipped `brain/skills/` directories may be modified; the harness reverts any other change in `brain/` (`brain.revert_disallowed`) and reports it alongside the single brain commit diff to the Telegram DM of every admin.
- Skills: each conversation header in `transcripts.md` ends with `[skills: yes]` or `[skills: no]` (whether its user holds `edit_skills`), and `prompts/reflect.md` limits skill lessons to the `yes` ones. On a day without a `yes` conversation the reflect turn's actor has `edit_skills` off and the gate reverts every `skills/` change, including edits to approved skills with no proposal created (`brain.is_reflect_allowed(..., allow_skills=False)`). On a `yes` day reflection may edit `skills/learned/` directly, and a change to `skills/approved/` becomes a proposal under `skills/proposals/`.

## Safe Restart with Rollback

- Turns of a user with the `restart` permission can call `restart_when_idle(continue_prompt)`, and such users can run `/restart` (Telegram or Web) or trigger a restart from `#status` in `/admin`, to record `$PRIS_ROOT/data/restart.json`.
- Once no turns are running, the supervisor launches `deploy/pris-restart` outside the service cgroup via `systemd-run`.
- `deploy/pris-restart` restarts the unit (`PRIS_SERVICE_UNIT`, default `pris.service`), checks `/healthz` (or 5 s stable `MainPID` when no HTTP channel is configured) for up to 60 s, and on failure checks out the previous git commit, restarts again, and alerts every admin directly via the Telegram Bot API (their Telegram ids are read from the `users` table).
- After a healthy restart, the supervisor consumes `restart.json` and runs `continue_prompt` in the originating conversation.

## Shipped Skills

- Shipped skills live under `src/skills/<name>/SKILL.md` (including `pris-development`) and are symlinked flat alongside active brain skills into `$PRIS_ROOT/workspace/.claude/skills/<name>` by `skills.sync_workspace_skills()`.
- A non-symlink brain skill with the same name raises `FileExistsError` and stops startup for manual resolution.
- Shipped skills are read-only in the admin panel and excluded from nightly reflection edits.

## Skill Tiers

- `pris/core/skills.py` organizes skills by directory: shipped (`src/skills/<name>/`), approved (`brain/skills/approved/<name>/`) and learned (`brain/skills/learned/<name>/`). All active skills are symlinked flat into `workspace/.claude/skills/<name>` by `skills.sync_workspace_skills()`. A new skill is created under `brain/skills/learned/`.
- Approving a learned skill (`POST /api/admin/skills/{name}/approve`, needs `edit_skills`) moves it from `brain/skills/learned/` to `brain/skills/approved/` and updates the workspace symlink.
- `#skills` shows each skill's tier and origin (the oldest brain commit that touched it) next to its use count and last use.
- A change a turn (with `edit_skills`) or reflection (with `allow_skills=True`) makes to an approved skill under `brain/skills/approved/` is not applied. `runtime._gate_brain` calls `skills.divert_approved_changes` first: when at least one running turn may edit skills, the changed directory is copied to `brain/skills/proposals/<name>/` and committed (`proposal: <names>`), `skills/approved/<name>` goes back to the last commit, and the turn gets the notice `approved skill changes held as proposals: <names>`. This holds for admins' own chats too; a deleted approved skill is restored without a proposal. When no running turn may edit skills, the edit is left for `brain.revert_disallowed` to revert with no proposal created. The admin panel's own skill editor writes an approved skill directly.
- `#skills` shows a waiting proposal as a "Proposal" entry in the history column: the side-by-side view with Accept (`POST /api/admin/skills/{name}/proposal/accept`, replaces the whole skill directory) and Discard (`.../proposal/discard`). Both need `edit_skills`.
- Archive (`POST /api/admin/skills/{name}/archive`, needs `edit_skills`) moves a skill to `brain/skills/archive/<name>/`, removes its workspace symlink and drops a waiting proposal. `#skills` lists the archived names and has a "Not used in 30 days" filter on last use; restoring is done by hand in the brain.
- A turn loads the shipped skills, the approved skills in the person's checklist (`users.skills`: `"all"` or names) and, when the person holds `learned_skills`, the learned skills in it (`skills.loadable`). `_options` passes that list as the SDK's `skills` option, keeps a bare `Skill` out of `allowed_tools` (the SDK adds `Skill` or one `Skill(<name>)` per skill), and names the list in `prompts/harness.md` (`{{skill_list}}`). A skill switched off in the admin panel is in nobody's list.
- Probe of the bundled CLI 2.1.332: the listing hides the other skills: no; a `Skill` call outside the list is rejected: yes; the worker is held to the list without a list of its own: no, with one: no; a list on the worker loads the full text of its skills at start: yes. The list is a context filter, not a sandbox: a person with `shell` can read any skill file. Run the probe again after an SDK upgrade.
- The checklist is edited on `#users/<id>` (card "Skills": an "all" switch and one box per approved and learned skill, grouped by tier) and saved with the permissions by `PUT /api/admin/users/{id}`. The presets fill it: Admin and Trusted `"all"`, Guest none.

## Terse English Defaults

All code strings, command replies, progress indicators, Web UI copy, and shipped `prompts/*.md` files must be terse, clear English. No verbose prose, no i18n framework, and no hardcoded non-English strings in this repo.

## Prompt Layering

Never hardcode model-facing prompts, system instructions, message wrappers, or MCP tool descriptions in Python.

- Shipped English defaults live in `src/prompts/<name>.md`.
- User overrides live in `$PRIS_ROOT/brain/prompts/<name>.md` and take precedence per file.
- `voice-context` is empty as shipped. A deployment fills `brain/prompts/voice-context.md` with reference context (for example a generated device map), which is added to the voice system prompt before `voice`.
- Always load prompts through `pris.core.config.load_prompt(name, **values)`. Missing prompts or markers must raise loudly.

## Generic External Integrations

Keep `pris/` completely free of domain-specific or personal services (no Home Assistant, Tralha, hostnames, IPs, or personal data). External integrations plug in at runtime via:

- `$PRIS_ROOT/.env` (injected into the agent shell environment and secret scrubber)
- `$PRIS_ROOT/config.json["mcp_servers"]` (dynamically registered MCP servers)
- `$PRIS_ROOT/config.json["voice"]["announce"]` (generic HTTP webhook for late voice replies)
- `$PRIS_ROOT/config.json["voice"]["follow_up"]` (optional second generic webhook with the same `{url, headers, body}` shape and `{{message}}` substitution, called instead of `announce` when the late reply ends with a question mark so the satellite can reopen the mic)
- `$PRIS_ROOT/config.json["webhook"]` (inbound hooks, see Webhook Channel) and `$PRIS_ROOT/config.json["browser"]` (`novnc_url`, `vnc_password`)

## Testing Web And Admin Changes

The repo has no test suite. Verify web, admin and API changes on an isolated root, never on the live one:

1. Build a test root under `/tmp`: the changed `src/`, a copy of `brain/` with its `.git`, `config.json`, `.env`, and a `sqlite3 .backup` of `data/pris.db`.
2. Create a linked admin session in the test database (e.g. via `websessions.create_session` + `db.set_web_session_user`) to get a `pris_session` cookie token.
3. Start only the web app on a spare loopback port, so no Telegram, voice, cron or agent turn runs: `PRIS_ROOT=<test root> PYTHONPATH=<test root>/src python -c "import uvicorn; from pris.channels.web.app import web_app; uvicorn.run(web_app, host='127.0.0.1', port=19119)"`.
4. API: pass `-b "pris_session=<token>"` to `curl`, then compare responses with `git` run in the test brain. Check the rejections too (bad names, path traversal, unknown ids, no cookie, non-admin session).
5. UI: drive headless Chrome (Playwright with `channel="chrome"`) against that port, through a tunnel when the browser is on another machine. Log in, exercise the page, assert on the DOM and on the commits in the test brain, and fail on console or page errors. Take screenshots at a wide and a narrow viewport and look at them.
6. Reset the test brain to its starting commit before each run, so a run does not depend on the edits an earlier run saved.
7. Afterwards stop the web process and the tunnel and delete the test root.

## Operational Notes

- **Root ownership**: `pris.service` and `pris-browser.service` run as `root` with `PRIS_ROOT=/root/pris` and `UMask=0077`.
- **Safe restarts**: before restarting `pris.service`, confirm no `claude` CLI turn is active: `ps -eo args | grep -c "[_]bundled/claude"` must print 0 (`pgrep -f` also counts the shell that runs it).
- **Web auth**: anyone who reaches the web chat gets a guest session by typing a name; a reverse proxy access rule (local addresses pass, others need basic auth) guards the public host. `/admin` and `/api/admin/*` require an admin session cookie.
