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
├── skills/                 # shipped skills (pris-development/, ...), overridable from the brain
└── pris/
    ├── __main__.py         # supervisor and CLI: python -m pris, init <root>, useradd <name> <admin|user> [telegram_id]
    ├── init.py             # bootstrap a fresh root (`python -m pris init <root>`)
    ├── passwd.py           # account CLI: add an account (`useradd`)
    ├── core/               # config, users, db, agent, runtime, commands, speculation, speech, decision, brain, status, restart, websessions, skills
    ├── channels/           # web/ (app.py, auth.py, identity.py, admin.py, static/, static/admin/), telegram/, voice.py, webhook.py, cron.py
    └── tools/              # built-in MCP server & tool modules (interaction, sessions, cron, telegram, speech, system, purchases, classify, topics)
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

## Decision Model and Abliterated Model in New Work

Every new feature, skill and cron job considers both, and works without either:

- **Decision model** (a fast classifier, see Decision Model): a step that only has to choose (is this worth doing, which route, which option, is it finished) asks it first, and an LLM turn is spent only on what passes a threshold. Harness code adds a use to `config.json["decision"]` (null turns it off and the old rule applies) with its own switch and threshold in the admin Decision model card, and asks through `decision.ask` with its state and criteria in `prompts/`. Turns, skills and cron prompts call `mcp__pris__classify`. A use is never required: with it off, or without the `decision` section, the feature behaves as before.
- **Abliterated model** (see Abliterated model): what a filtered model would refuse, hedge on or misread runs on the agent profile's `abliterated_model`. Harness code starts the turn with `start_or_steer(..., abliterated=True)` behind `decision.needs_abliterated` or a use of its own; a skill sets `model:` to it; a cron job sets its `model` to it. Without `abliterated_model` the normal model runs.

## Interactive Visual Selectors

Always prefer native button/pill selectors whenever presenting selectable lists or asking the user to choose among discrete options (commands like `/model` and `/effort`, or agent-driven clarifying questions via `mcp__pris__ask_user`):

- Return structured command choices via `CommandResult.choices` (`Choice(label, command)`).
- For agent-driven clarifying questions on interactive channels (`web`, `telegram`), `mcp__pris__ask_user` persists a `pending_questions` row and streams `{type: "question", id, question, options}` / `{type: "question_answered", id, answer, status}` events; typing a plain reply while a question is pending answers it directly instead of steering.
- **Telegram** renders command choices and `ask_user` options as `InlineKeyboardMarkup` grids handled by `CallbackQuery` (`ans:<qid>:<idx>` for questions).
- **Web UI** renders `{type: "choices", items: [{label, command}]}` as choice pills and `{type: "question", ...}` as an interactive question card (clickable option pills plus custom reply input).
- **Admin panel** lists pending questions in `#status` with a Cancel button (`POST /api/admin/questions/{id}/cancel`) and renders question/answer events in `#history`.
- Purchase approvals (`mcp__pris__request_purchase_approval`) are decided with buttons: **Telegram** sends every admin Approve and Deny (`pa:<id>:a`, `pa:<id>:d`; only admins are served, a later press answers `already <status>.`); the **Admin panel** lists pending approvals in `#status` with Approve and Deny (`POST /api/admin/approvals/{id}/decide`) and renders the events in `#history`; the **Web UI** shows `Waiting for approval: <summary> (R$ <amount>)` in the turn and replaces it with the decision.

Do not force users to retype IDs or aliases when a visual selector can be offered.

## Live Task Feedback

- Background tasks: `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS` keeps `Bash` and the `worker` in the foreground, but a `Workflow` always runs in the background. `Turn` keeps the set of running task ids from each `background_tasks_changed` system message and, at a result, keeps the CLI open while it is not empty: the CLI wakes the model when the task ends and answers again, so a turn can store several results and ends at the one that leaves nothing running. A message steered in while it waits is sent to the CLI at once (`Turn.steer`), since no result would come until the task ends.
- SDK task lifecycle messages (`TaskStartedMessage`, `TaskProgressMessage`, `TaskUpdatedMessage`, `TaskNotificationMessage`) are translated in `pris/core/agent.py` into `{type: "task", phase, task_id, task_type, tool_use_id, description, status, last_tool, summary}` events.
- Active subagents, shells, and monitors (deduplicated with foreground `Agent`, `Bash`, and `Monitor` tool calls) are surfaced live on Web UI (`.activities` strip), Telegram (the step rows of the live draft or edited message, `pris/channels/telegram/progress.py`), and Admin `#status` (`running_turns[].active_tasks`), and folded per task in `#history`.
- Telegram rows: a run of calls to one tool is one row, `Bash (5x) <newest target>`, with `· N failed` when some failed and struck through when all did. The leading words that most calls of a tool share (an environment setting, a `cd`) are left out of its rows. The live view shows the newest 20 rows and the newest thought up to 300 characters, and is written every second (every 4 in a group). Every answer ends with the folded trail, whose two-line summary puts the session, model and effort on line 1 (`Started.model`, `Started.effort`: a steered message reports the running turn's) and steps, duration and pending brain count on line 2; the link to `#inbox` ends the trail, since a tap on the summary only folds it open.

## Agent Profiles

- `config.json["agents"]` has one profile per agent (`chat`, `voice`, `cron`, `reflect`; the `webhook` channel uses `chat`): `model`, `effort`, `subagent.model`, `subagent.effort`.
- `pris.core.config.CHANNEL_AGENT` maps a channel to its profile. A new channel adds its entry there.
- Per-chat `/model` and `/effort` live in `chat_state` and override the profile.
- Defaults (agent profiles, `config.json`) change only from the admin panel. No chat command, tool or turn ever writes a default: `/model` and `/effort` only set per-chat overrides, and `default` only clears the override.
- A cron job's `model` overrides the cron profile.
- Skill frontmatter: `effort:` is applied by the CLI, `model:` by the harness (PostToolUse hook of `Skill`, main agent only).

## Brain Versioning

- `$PRIS_ROOT/brain` is a git repository. `HEAD` is what an admin approved; the working tree is what is live. Turns and reflection never commit: what they change stays uncommitted, takes effect at once, and waits in the admin panel's `#inbox`.
- Each stretch of a turn (up to a `result`) is framed by two snapshots of the working tree (`brain.snapshot`, a tree object written through a scratch index). `runtime._settle_brain` stores what differs as `{type: "brain", files, diff}`. The web chat shows it in the turn; nothing is sent to Telegram (the trail counts the pending changes).
- A person's turn may change every brain path; only reflection is limited, to its own list (`brain.is_reflect_allowed`). `_settle_brain` puts a path a reflection turn may not change back to the turn's starting snapshot (`brain.restore`), never to `HEAD`, so earlier uncommitted changes survive, and stores `{type: "notice", text: "reverted disallowed brain changes: ..."}`. Turns share one working tree: a path is kept while any running turn may change it.
- Only the admin panel commits (`brain.commit_admin`, `brain.approve`, `brain.revert_commits`): every editor save commits just its own paths, and `brain.own_head` remembers the newest such commit. A `PreToolUse` hook on `Bash` (`agent.brain_git_write`) denies git commands that change the brain repository. When `HEAD` moved during a turn to a commit that is not `own_head`, the turn stores the notice `brain was committed outside the harness: <old> -> <new>`.
- `#inbox` (`GET /api/admin/inbox`, `GET|PUT /api/admin/inbox/file`, `POST /api/admin/inbox/commit`, `POST /api/admin/inbox/discard`) lists the uncommitted files with a side-by-side view of the committed and the live text. Commit keeps one or many (`admin: approve ...`); an edited right pane commits as edited. Discard puts the committed version back after saving the change as one `git apply` patch in `$PRIS_ROOT/data/brain-archive/`. The nav link shows the count.
- `#brain` lists the commits; reverting one makes a new commit and leaves uncommitted changes to other files alone (git refuses when the revert touches a file with an uncommitted change).
- `/retry` removes the last turn's events, rewinds the CLI session (`resume_session_at` + `fork_session`) and resends the message with the current model and effort; `/retry <new text>` replaces the last prompt's text while keeping its attachments. Editing any earlier user prompt works the same way (`runtime.rewind_conversation` drops that turn and everything after it, updating the conversation title when turn 1 changes): on Web via the per-turn edit button (`POST /api/conversations/{id}/edit`, stopping any running turn first), and on Telegram by editing a sent message (`edited_message`, matched via `tg_message_id` on the stored `user` event, stopping any running turn first and replying to the edited message). On Telegram, `/retry <new text>` and an edited message rebuild the prompt like the original (attached photos and files, the quote it replied to, the sender in groups); editing the caption of a voice note or audio file is refused, because its stored text is the transcript. On an edited Telegram message the decision model is asked before anything is removed. Voice, cron, and webhook have no user prompt editing. What removed turns did, brain edits included, is not undone.

## Model and Effort Choices

- `/model` and `/effort` without args return choice pills plus a `default` pill; `/model default` and `/effort default` clear the per-chat override (`chat_state` field NULL) so the agent profile applies again.
- Accepted efforts: `config.model_efforts` maps each model to the efforts it accepts: `capabilities.effort.<level>.supported` of the Anthropic Models API (`GET {llm.base_url}/v1/models`, every page, read again after `MODEL_EFFORTS_TTL`) under the hand-kept `config.json["llm"]["efforts"]` (`{model: [efforts]}`, Admin `#config` General & LLM card, JSON), which wins. A model in neither takes every effort. `start_or_steer` runs the main agent's and the subagent's effort as `snap_effort` gives it for their model (the nearest accepted one above, else the highest), whatever set it: profile, `/effort`, decision model. `/effort` pills and replies show such an effort as `medium → high` for the chat's model. Skill frontmatter `effort:` is applied by the CLI and is not snapped.

## Voice Debounce and Side-Effect Gate

- Every voice request speaks one opener from `voice.openers` (optional list of strings, defaults shipped in `config.example.json`) as the first text frame, before the turn produces anything, so streaming TTS starts immediately instead of waiting for the answer. The opener carries `[fast]` tags for ElevenLabs v3 speed.
- The voice server also speaks an Ollama-compatible API (`GET /api/tags`, streaming `POST /api/chat`, same bearer key) next to the OpenAI-style `/v1/chat/completions`. A voice client's stock Ollama integration streams the reply into TTS as it is generated, with no custom integration code. The reply is streamed as an opener, then one sentence at a time, each followed by a blank line (the client splits sentences there at once, even before a `[tag]`), and the opener is padded with whitespace past the client's 60-character streaming threshold.
- A voice request merges into the previous one when that request's reply is still pending or was returned less than `voice.merge_seconds` ago (optional, default 4.0). The previous turn is stopped (`runtime.stop_turn`), the new turn runs `merge_utterances(previous, new)` in the same conversation, and the earlier HTTP request returns an empty-content reply (Home Assistant then speaks nothing; unverified). A request whose reply was the late-answer ack is not merged. Side effects the stopped turn already ran may be repeated.
- `pris/core/speculation.py` gates voice turns: a `PreToolUse` hook in `agent.py` makes every tool outside `READ_ONLY_TOOLS` wait until `voice.confirm_seconds` (optional, default 2.0) have passed with no newer request in the conversation. Read-only tools and thinking run immediately.

## Decision Model

- Optional `config.json["decision"]`: `url` (a System One decision endpoint), `model`, `access_token`, `refresh` (`url`, `device_url`, `client_id`, `refresh_token`, `expires_at`; null for a token that does not expire), and one entry per use, each null to switch that use off: `voice_new_probability`, `voice_opener` (`silent_below_seconds`, `wait_up_to_seconds`, `long_openers` (`[{up_to_seconds, text}]`, ascending, the last with `up_to_seconds` null), `delay_message` with `{{minutes}}`), `voice_follow_up_probability`, `abliterate_probability`, `efforts` (two or more of `EFFORTS`), `close_topic_probability`. Edited in the admin `#config` "Decision model" card, one switch and threshold per use. A use that is off keeps its rule without the model.
- `pris/core/decision.py`: `choose(state, criteria)` posts `{model, state, questions: {choice: {type: "choice", criteria}}}` with the bearer token and returns the probability of every option; `ask(cfg, prompt, criteria, **values)` fills the state and the criteria from prompts and scrubs secrets; `starts_new_session` (voice), `needs_abliterated` and `pick_effort` (Telegram and voice) and `topic_close_probability` (nightly reflection) share the same client. A failed call raises: there is no default answer.
- Nothing depends on the decision model: without the section, or with a use off, every use keeps its rule without it.
- `mcp__pris__classify(state, options)` (`pris/tools/classify.py`, `prompts/tool-classify.md`) lets any turn, skill or cron prompt ask the decision model itself: `options` maps two or more names to their meaning, the answer is the probability of each, secrets scrubbed from both. It is registered for everyone when the `decision` section exists, so a skill that uses it must also work without it. Read-only for the voice gate. The tool server is a process of its own: a token refresh holds the file lock `data/decision-refresh.lock` (as does storing a new sign-in), so two processes never spend the same refresh token.
- With `refresh`, an access token with less than 5 minutes left is replaced before the call: `POST refresh.url` with JSON `{grant_type: "refresh_token", refresh_token, client_id}`. The returned `access_token`, `refresh_token` and `expires_in` are stored in `config.json` (`config.store_decision_tokens`). The refresh token rotates. Never send a spent refresh token again, not even to test: OpenCode then revokes the whole login (access token included) and a new device login is needed. One credential has one holder.
- A refused access token (401) or refresh token (400 `invalid_grant`) raises `decision.SignedOut` and sends every admin one Telegram message per login with the link to `#config`. Until somebody signs in again every Telegram message and voice request that needs the model fails. The card's "Sign in again" (`POST /api/admin/decision/login`, then `POST /api/admin/decision/login/{id}/poll` at the server's interval with `slow_down` backoff) runs the OAuth device flow at `refresh.device_url` and stores the new pair.
- Telegram sessions and topics: `telegram.topics` enables Bot DM threaded mode at startup (`SetMySettings(has_topics_enabled=..., allows_users_to_create_topics=False)`); the bot reads the switch only at startup (`build_telegram_bot`), so a change takes effect on a restart. It is controlled in Admin `#config`. Users never create topics: Telegram clients do not show a bot's `editForumTopic` rename of a topic the user created (it stays "New Chat"), so the bot creates every topic already named. A message typed in the DM's "All" view opens a topic (`_open_topic`): the `chat` subagent model writes the title (`prompts/topic-title.md`), `CreateForumTopic` creates it, a link to it is posted as a reply to the message, and the turn and its answer run in the new topic; the message is recorded under the topic's key, so a restart continuation or an edit of it goes to the topic (an edited message is found by chat id and message id, `db.telegram_message_owner`). A `/model` or `/effort` set in "All" is one-shot: the next message typed in All (or `/new <prompt>` there) runs on it, the topic it opens keeps it as that topic's permanent override, and All's override is cleared back to the defaults (`_clear_overrides`); the reply to `/model` in All says so. In threaded mode `/new <prompt>` opens a new named topic and runs the prompt there: typed in All it takes All's one-shot overrides as above; typed inside a topic it copies that topic's overrides and leaves the topic's own in place. A bare `/new` only says how to start a topic. All has no session of its own: `/stop` and `/retry` typed there (or tapped as buttons) answer that they belong in a topic (`_all_refusal`). Inside a topic idle/daily `session_reset` does not run (1 topic = 1 persistent session; nightly reflection still reads each day's turns), overrides stay per-topic, and `Session N` is hidden from the live view and the trail (the live view footer always shows the model and effort). Topics are tracked in `telegram_topics`; a group forum rename (`forum_topic_edited`) syncs to `conversations.title`. Topics are never deleted for being idle: only `mcp__pris__close_topic`, which nightly reflection calls, deletes one (see Nightly Reflection); transcripts stay in SQLite. Non-topic chats keep `chat_sessions` numbering (`Session N`) and idle/daily `session_reset`.
- On Web, in groups, and in Telegram DMs with `telegram.topics` off: `/new` clears the chat's active session without stopping running turns; `/new <prompt>` forces a brand-new numbered session immediately while running turns keep running. Works on both Telegram and Web.
- `/doctor` (admins) starts the shipped `prompt-doctor` skill in interactive mode in a new session, like `/new <prompt>` (`prompts/doctor.md`): the audit report, then an `ask_user` list of the findings where the admin picks the ones to fix. The weekly cron job runs the same skill in report mode.
- `/resume [words]` (Telegram anywhere, All included, and Web) starts a throwaway search turn (`CommandTurn.resume_search`, effort `RESUME_EFFORT`): its prompt (`prompts/resume-search.md`) carries the words and the person's recent conversations, and it runs the shipped `resume-session` skill, which searches with `session_search`, asks with `ask_user` (the likeliest first) and records the pick with `mcp__pris__resume_session`. That tool is registered only for a conversation in `resume_searches` (`db.start_resume_search`, written right after `start_or_steer`). The search turn is never numbered or made the chat's active session, is left out of `session_search` and the conversation lists, and its Telegram messages are forgotten when it ends (`db.finish_resume_search`). After the turn the channel switches to the picked session: a plain chat or Web moves it into the chat (`db.move_chat_session`) and makes it active (Web then opens it through a `conversation` frame; the search's own user event is not streamed); in Telegram topics mode the reply links the session's live topic (`db.live_dm_topic_of_conversation`), or a new topic named after it that is bound to it. No pick changes nothing. A tapped button of the old numbered `/resume` list answers that /resume is typed.
- A failed turn ends on Telegram like an answer (`Progress.finish(error=...)`, `format.error_markdown`): a bold headline (`Request refused`, `Rate limited`, `Model unavailable` with the HTTP status of an `API Error: ...`, else `Failed`) over the detail as a quote, then the folded trail. When the failed session is the chat's active one, the last message has a Retry button (`cmd:/retry`), which runs `/retry` as if typed and is removed once pressed.
- `telegram_messages` records the session of every message a person sent into one and of every message sent for a turn (answers, questions, files, errors, notices). A reply to a recorded message goes to that message's session, past the resets. `db.chat_key_for_conversation` reads this table.
- A turn that ran while another session's turn ran in the same chat sends its answer as a reply to the message it answers. `/stop`, `/retry` and `/status` act on the chat's active session.
- Effort (`efforts`): a Telegram message that starts a turn, and every voice request, gets the likeliest of the listed efforts that the model it runs on accepts (`prompts/effort-*.md`, see Accepted efforts): the abliterated verdict is asked first, since it picks the model. One such effort is taken without asking; with none the profile's effort applies. A chat's `/effort` override wins; a message steered into a running turn keeps that turn's.
- Voice conversations (`voice_new_probability`): a request judged `NEW` (`starts_new_session`, `prompts/session-route*.md`) starts a conversation of its own, replacing the 20-minute cutoff. Merges and requests that arrive while a late answer runs are not judged.
- Voice opener (`voice_opener`): the model estimates how many seconds the request takes (`prompts/voice-duration-*.md`, one of 5, 10, 20, 30, 60, 90, 120, 180, 300, 600; the likeliest). Below `silent_below_seconds`: no opener, the answer is awaited and streamed. Up to `wait_up_to_seconds`: a `voice.openers` opener, then the answer is awaited. Either wait is cut off `wait_up_to_seconds` after the request: when none of the answer came by then (and `voice.announce` is set), the model estimates the minutes still needed from the request, the elapsed time and the steps so far (`prompts/voice-delay-*.md`, 2, 5, 10 or 20), `delay_message` is spoken with that number, and the answer goes to the announce webhook. Longer: the first `long_openers` text whose `up_to_seconds` covers the estimate is spoken and the answer goes to the announce webhook at once. Without this use every request gets a `voice.openers` opener and `voice.wait_seconds`.
- Abliterated model (`abliterate_probability`): each agent profile may set `abliterated_model` (Admin `#agents`, empty for none). A Telegram message that starts a turn, and every voice request, asks `decision.needs_abliterated` (`prompts/abliterate-*.md`, ABLITERATED vs NORMAL: would a filtered model refuse, hedge, misread or answer worse). At `ABLITERATED >= abliterate_probability` the turn runs with `start_or_steer(..., abliterated=True)`: the main agent and its subagent both run on `abliterated_model`. Skipped when the profile has no `abliterated_model` or a chat's `/model` override is set; a message steered into a running turn keeps that turn's model. The effort is asked after it, since it picks the model the efforts are for: one decision call more per message while both uses are on.
- Sampling: each agent profile may set `sampling` (for `model`) and `abliterated_sampling` (for `abliterated_model`), objects of `config.SAMPLING_FIELDS` (Admin `#agents`, JSON, empty for none). The turn's one passes to the CLI as `CLAUDE_CODE_EXTRA_BODY`, which merges it into every request body of that process: main agent, subagent and side queries alike. A chat's `/model` override drops `sampling`. Claude models refuse a temperature other than 1 while thinking is on (any effort), and newer ones refuse temperature together with top_p.
- Voice follow-up (`voice_follow_up_probability`): a late answer goes to `voice.follow_up` when the model finds it expects a reply (`prompts/voice-follow-up-*.md`), instead of when it ends with a question mark.
- The verdicts of a voice request are asked at once, before its turn starts (about 0.3 s). The web chat names its conversation in every request and runs no decision; cron and webhook start a conversation per run.

## Webhook Channel

- Optional `config.json["webhook"]`: `host`, `port`, `hooks: {name: {token, user, prompt_template, announce_to_telegram}}`. Served on its own uvicorn port (like voice), not on the web app, which is open on the LAN.
- `POST /hook/<name>` with `Authorization: Bearer <token>` (`hmac.compare_digest`; unknown name and wrong token both return 401). The JSON body replaces `{{body}}` in `prompt_template`; a new conversation with source `webhook` and the `chat` agent profile starts, and `{conversation_id}` returns with 202. The turn runs as the account the hook's `user` names. With `announce_to_telegram` the reply goes to the DM of every admin; notices go there whenever Telegram is configured.
- Hooks are edited in the admin `#config` webhook card; recent webhook conversations show in `#history`; the channel state shows in `#status`.
- The admin panel refuses to save a hook whose user does not exist, and a user a hook names cannot be deleted or renamed until the hook is changed.

## Users & Access

- Accounts live in the `users` table (`pris/core/users.py`): name, optional Telegram id, `is_admin` and a profile file. There are no permissions, presets or roles beyond that flag. Add the first account with `python -m pris useradd <name> <admin|user> [telegram_id]`.
- Every user gets every tool, every external MCP server, every skill, the household memory and uploads. An admin additionally gets: `/admin` and `/api/admin/*`, `/model`, `/effort`, `/restart` and `/doctor` (`commands.ADMIN_COMMANDS`), `restart_when_idle`, a cron job's `model`, every user's cron jobs and delivery to any chat, `session_search` over everybody's conversations, and the admin Telegram notices.
- A non-admin additionally gets the system prompt block `prompts/non-admin.md` (do not change Pris's own code or config; every purchase needs an approval) and, when Telegram is configured, `mcp__pris__request_purchase_approval(summary, amount)`. It stores a `purchase_approvals` row, sends Approve and Deny buttons to every admin with a Telegram id, and waits up to 10 minutes. It stores `{type: "approval", id, summary, amount, status}` and `{type: "approval_decided", id, status, decided_by}` events. An approval still pending when its turn ends or the process starts is closed as `timeout`.
- A turn runs as an `Actor` (user id, name, `is_admin`, profile path), passed to `runtime.start_or_steer`. Web: the account the caller's session is linked to. Telegram: the account with the sender's Telegram id. Voice: the system actor `voice`, never an admin (the API key authenticates the speaker, not a person). Cron: the job's owner (or the system actor `cron` when ownerless). Reflection: the system actor `reflect`. Webhook: the account its hook names. System actors (`users.SYSTEM_IDS`) have no row in `users` and no profile; `cron` and `reflect` are admins.
- The system prompt is built per person: `IDENTITY.md`, `SOUL.md` and `MEMORY.md`; the person's profile file (`users/<name>.md`, or whatever `users.profile_path` holds); the harness prompt; the deployment's `harness-context` prompt when it is not empty; on voice the voice prompts; and for a non-admin `prompts/non-admin.md`.
- The bot serves only senders whose Telegram id belongs to an account and ignores everybody else. `commands.commands_for(actor)` lists what somebody may run, `/api/commands` returns it, and a command outside it answers `not allowed.`. Voice has no slash commands and no uploads.
- A message steers a running turn only when it comes from the same actor. Another person's message waits for the turn to end.
- `/admin` and `/api/admin/*` require a linked web session (`pris_session`) of an admin (unlinked or missing sessions redirect `/admin` to `/` and return `401` on `/api/admin/*`; linked non-admins get `403`). The web chat shows an Admin panel icon in the header when `me.admin` is true.
- What a turn without a chat of its own has to report (notices of voice, cron, webhook and continuation turns, reflection failures and reverts, restart alerts) goes to the Telegram DM of every admin that has a Telegram id. Brain changes are not sent anywhere: they wait in `#inbox`, and a Telegram answer's folded trail counts them with a link.
- `config.json` with a `users`, `web.username`, `mcp_servers.*.restricted`, `mcp_servers.*.permission`, or `webhook.hooks.*.full_access` key fails to load.
- The web chat asks each visitor for a name: `POST /api/session` creates a `web_sessions` row and sets the HttpOnly cookie `pris_session` (random token, stored as SHA-256, one year). An unlinked session can only read `/api/me` and ask for a link code: every chat route depends on `identity.require_session`, answers `403` until the session is linked, and serves only the caller's conversations (a foreign conversation id answers 404). The web chat opens the link dialog for an unlinked browser. The web chat key is `web:<user id>`.
- Linking: `POST /api/link-code` returns a 6-character single-use code valid 10 minutes. Sent to the bot in a private chat by somebody who has an account (`websessions.redeem_link_code`), it attaches the session to that account. Nobody gets an account by linking: an admin adds it first with its Telegram id. Five wrong codes lock a Telegram id for 10 minutes. The bot answers `linked: <name>.`.
- `#users` lists unlinked browsers read-only; a user's page lists the linked devices with a sign-out (`GET /api/admin/sessions`, `DELETE /api/admin/sessions/{id}`). A signed-out browser is asked for a name again. There is no self sign-out.
- `GET /api/browser` returns the shared noVNC link and its password to linked web sessions; the web chat shows a browser icon that opens the view in a new tab. One browser and one link for everyone.
- A cron job has an owner (`cron_jobs.owner_user_id`) and runs as the owner, with the owner's profile. A job with no owner runs as the system user `cron`. Deleting a user clears the owner of their jobs and disables them. A non-admin's cron tools and `/cron` show and change only the caller's jobs and deliver only to the caller's own Telegram chat.

## Admin Panel

- `/admin` is a hash-routed SPA (`#status`, `#users`, `#agents`, `#prompts`, `#history`, `#usage`, `#memory`, `#cron`, `#inbox`, `#brain`, `#skills`, `#config`, `#logs`) backed by `/api/admin/*` and protected by admin session auth.
- `#users` lists the accounts. `#users/<id>` edits name, Telegram id and the admin flag (not the signed-in admin's own, and not the last admin's). `#users/<id>/profile` edits the person's profile file in the file workbench.
- Every write goes through `pris.core`; `config.json` and `.env` are written atomically with mode `0o600`.
- Secrets are never returned unmasked; API views return `pris.core.config.SECRET_MASK` (`••••••••`), and saving that mask preserves the existing secret.
- `#prompts`, `#skills` and `#memory` share one file workbench (`createWorkbench` in `admin.js`): resizable list, history and editor columns. The history lists the brain commits that touched the file (`GET /api/admin/file-history?kind=&name=`, `kind` is `persona`, `prompt`, `skill`, `memory` or `profile` (`name` is then the user id)); an entry opens a side-by-side before/after view (`GET /api/admin/file-history/{sha}`) whose right side is editable and saves as the current file in a new commit. The server derives the brain path from `kind` and `name`.
- Disabled skills are stored as `SKILL.md.disabled` inside their skill directory under `$PRIS_ROOT/brain/skills/actions/<name>/` or `$PRIS_ROOT/brain/skills/knowledge/<name>/`. A built-in skill is edited and disabled through its override (see Shipped Skills); the editor compares the file with the built-in version.
- `#usage` shows token and cost totals per day, model, and channel (`GET /api/admin/usage?days=N`) from the `usage` table, one row per turn written by `runtime._drive` from the `result` event.
- `#memory` edits `brain/MEMORY.md` (atomic writes, other paths rejected) and commits each save. Topic knowledge lives in knowledge skills, edited in `#skills`.
- The nav's Browser link (shown only when `browser.novnc_url` is set) opens noVNC in a new tab on its own origin; it is never framed inside the admin panel, whose origin would then display other sites' pages. The VNC password is returned unmasked only by `GET /api/admin/browser`, never by the config view.
- `#status` lists the per-chat `/model` and `/effort` overrides read-only.
- `#cron` shows each job's owner and sets it in the job form (any user; "no owner" only on an existing job). `POST /api/admin/cron` without `owner_user_id` makes the signed-in admin the owner.
- Live service logs and recent errors are served from the in-memory `pris.core.status.LOG_BUFFER` ring buffer with secrets scrubbed.

## Nightly Reflection

- Configured via `config.json["reflection"]` (`enabled`, `at` in `HH:MM` of `timezone`) and `agents.reflect`; `reflection_loop` runs independently of `cron.enabled`.
- Days without conversations are skipped. Otherwise the harness writes the day's transcripts (all non-`reflect` channels, secrets scrubbed) to `work/transcripts.md` and starts a `reflect` turn with `prompts/reflect.md`. Each header names the speaker and their profile file: `## [<source>] <name> - <title> (<id>, <time>) [profile: <path or none>]`.
- Topic closing: with `telegram.topics` on, `cron.topics_to_review` offers the live bot-DM topics (positive chat id, not deleted, turn not running) to the reflect turn: their newest messages go to `work/topics.md` and `prompts/reflect-topics.md` is added to the prompt. With `decision.close_topic_probability` set, the decision model scores each one (`prompts/topic-close-*.md`, CLOSE vs KEEP, given today's date) and only those at the threshold or above are offered (`prompts/reflect-topics-filter.md`); without it every live topic is offered. The reflect turn closes a finished one with `mcp__pris__close_topic(conversation_id)` (`pris/tools/topics.py`, admins only, `telegram.topics` on): `deleteForumTopic`, then `telegram_topics.deleted_at` is set and the topic's session is cleared from `chat_state`; the transcript stays. A topic already deleted by hand is marked the same way. Nothing else deletes topics.
- Only `brain/MEMORY.md`, `brain/users/` (profiles), and non-shipped `brain/skills/actions/<name>/` and `brain/skills/knowledge/<name>/` directories may be modified; the harness puts any other change of the reflection turn back to how it was when the turn started and reports that revert to the Telegram DM of every admin. Nothing is committed: reflection's changes wait in `#inbox` like any turn's.

## Safe Restart with Rollback

- Turns of an admin can call `restart_when_idle(continue_prompt)`, and admins can run `/restart` (Telegram or Web) or trigger a restart from `#status` in `/admin`, to record `$PRIS_ROOT/data/restart.json`.
- Once no turns are running, the supervisor launches `deploy/pris-restart` outside the service cgroup via `systemd-run`.
- `deploy/pris-restart` restarts the unit (`PRIS_SERVICE_UNIT`, default `pris.service`), checks `/healthz` (or 5 s stable `MainPID` when no HTTP channel is configured) for up to 60 s, and on failure checks out the previous git commit, restarts again, and alerts every admin directly via the Telegram Bot API (their Telegram ids are read from the `users` table).
- After a healthy restart, the supervisor consumes `restart.json` and runs `continue_prompt` in the originating conversation.

## Shipped Skills

- Shipped skills live under `src/skills/<name>/SKILL.md` (including `pris-development` and `resume-session`) and are symlinked flat alongside active brain skills into `$PRIS_ROOT/workspace/.claude/skills/<name>` by `skills.sync_workspace_skills()`.
- A brain skill with a shipped skill's name is that skill's override, as `brain/prompts/<name>.md` overrides a shipped prompt: `brain.skill_dirs()` yields it in place of the shipped one, and the workspace link points to it. Saving a shipped skill in `#skills` (`PUT /api/admin/skills/{name}`, `brain.save_skill`) copies its whole directory to `brain/skills/actions/<name>/` with the edited `SKILL.md` (`admin: override skill <name>`); later changes to the shipped copy's other files do not reach the override. "Reset to built-in" (`DELETE /api/admin/skills/{name}`, `brain.reset_skill_override`) deletes the override directory. A person's turn may write an override like any brain path (it waits in `#inbox`); nightly reflection never touches a shipped skill's name. Two brain skills with one name raise `FileExistsError` and stop startup for manual resolution.

## Skills

- The brain's skills live in `brain/skills/actions/<name>/` (what Pris does: produce a file, fill a form, buy, change a device, run a script) and `brain/skills/knowledge/<name>/` (what Pris knows, to answer or advise: topic facts, guidance the person carries out); a skill goes by its end product, never split in two. Shipped ones live in `src/skills/<name>/`. Skill names are unique across both categories (`brain.SKILL_CATEGORY_DIRS`). `skills.sync_workspace_skills()` symlinks all of them into `workspace/.claude/skills/<name>`. There are no tiers: turns, reflection and the admin panel edit a brain skill in place.
- `#skills` shows each skill's origin (the oldest brain commit that touched the skill's directory, `skills/actions|knowledge/<name>/` or its pre-category `skills/<name>/`, so a skill moved into a category keeps its origin; its file history spans both) next to its use count and last use, and has a "Not used in 30 days" filter on last use.
- Every turn loads every active skill (`skills="all"`). A skill switched off in the admin panel is loaded by nobody.

## Terse English Defaults

All code strings, command replies, progress indicators, Web UI copy, and shipped `prompts/*.md` files must be terse, clear English. No verbose prose, no i18n framework, and no hardcoded non-English strings in this repo.

## Prompt Layering

Never hardcode model-facing prompts, system instructions, message wrappers, or MCP tool descriptions in Python.

- Shipped English defaults live in `src/prompts/<name>.md`.
- User overrides live in `$PRIS_ROOT/brain/prompts/<name>.md` and take precedence per file.
- `harness-context` is empty as shipped. A deployment fills `brain/prompts/harness-context.md` with what is specific to its host (machine, services, extra tools); it is added to every system prompt after `harness`. Put such facts there and leave `harness` on the shipped default, so shipped changes to it are not shadowed.
- `voice-context` is empty as shipped. A deployment fills `brain/prompts/voice-context.md` with reference context (for example a generated device map), which is added to the voice system prompt before `voice`.
- Always load prompts through `pris.core.config.load_prompt(name, **values)`. Missing prompts or markers must raise loudly.

## Generic External Integrations

Keep `pris/` completely free of domain-specific or personal services (no Home Assistant, Tralha, hostnames, IPs, or personal data). External integrations plug in at runtime via:

- `$PRIS_ROOT/.env` (injected into the agent shell environment and secret scrubber)
- `$PRIS_ROOT/config.json["mcp_servers"]` (dynamically registered MCP servers)
- `$PRIS_ROOT/config.json["voice"]["announce"]` (generic HTTP webhook for late voice replies)
- `$PRIS_ROOT/config.json["voice"]["follow_up"]` (optional second generic webhook with the same `{url, headers, body}` shape and `{{message}}` substitution, called instead of `announce` when the late reply ends with a question mark so the satellite can reopen the mic)
- `$PRIS_ROOT/config.json["voice"]["working"]` (optional third generic webhook with the same shape: `{{message}}` is `on` when a late reply starts being worked on and `off` when its turn ends, before the reply is announced; it has no field in the admin form and a save keeps it)
- `$PRIS_ROOT/config.json["decision"]` (decision endpoint and its token refresh, see Decision Model)
- `$PRIS_ROOT/config.json["webhook"]` (inbound hooks, see Webhook Channel) and `$PRIS_ROOT/config.json["browser"]` (`novnc_url`, `vnc_password`)

## Testing

- `tests/` is a pytest suite. Run it from `src/` with the service's interpreter: `$PRIS_ROOT/.venv/bin/python -m pytest` (`pytest` comes with the `test` extra of `pyproject.toml`). `tests/conftest.py` makes one throwaway root with `pris init` before anything of `pris` is imported, so the live root is never touched; tests use real git and real SQLite and start no agent turn.
- A change to users, the brain (snapshots, inbox, reverts, reflection paths), the git guard, turn options or an admin API route ships with its test. Run the suite before a restart.
- `tests/replay_telegram.py <live root> <account> [--edited] [--stopped] [--split]` is not part of the suite: it plays a sample turn through the real `Progress` class into that account's Telegram DM (the live view, then the answer with its folded trail) and leaves the running service alone. Use it to look at a Telegram layout change on a real client. `--edited` shows the live view a group gets, `--stopped` a stopped turn, `--split` the answer of a message split off into a new session (a reply marked New session).
- The suite does not drive a browser or a real turn. Verify web and admin UI changes on an isolated root, never on the live one:

1. Build a test root under `/tmp`: the changed `src/`, a copy of `brain/` with its `.git`, `config.json`, `.env`, and a `sqlite3 .backup` of `data/pris.db`.
2. Create a linked admin session in the test database (e.g. via `websessions.create_session` + `db.set_web_session_user`) to get a `pris_session` cookie token.
3. Start only the web app on a spare loopback port, so no Telegram, voice, cron or agent turn runs: `PRIS_ROOT=<test root> PYTHONPATH=<test root>/src python -c "import uvicorn; from pris.channels.web.app import web_app; uvicorn.run(web_app, host='127.0.0.1', port=19119)"`.
4. API: pass `-b "pris_session=<token>"` to `curl`, then compare responses with `git` run in the test brain. Check the rejections too (bad names, path traversal, unknown ids, no cookie, non-admin session).
5. UI: drive headless Chrome (Playwright with `channel="chrome"`) against that port, through a tunnel when the browser is on another machine. Log in, exercise the page, assert on the DOM and on the commits in the test brain, and fail on console or page errors. Take screenshots at a wide and a narrow viewport and look at them.
6. Reset the test brain to its starting commit before each run, so a run does not depend on the edits an earlier run saved.
7. Afterwards stop the web process and the tunnel and delete the test root.

## Operational Notes

- **Live checkout over sshfs**: the workstation mounts the server's `/root` at `/home/emi/Files/HASS`, so `pris/src` there is the live checkout. Every save lands on the server at once, and a process that starts meanwhile (the per-turn tool server, the restart helper) imports the files as they are, half-finished edits included, against the live `config.json`. Keep the tree importable between saves, change `config.json` together with the code that reads it (a key the running code ignores first), run the suite, commit, and restart right after. Never open `data/pris.db` through the mount, not even with `sqlite3 -readonly` or by running local Python with `PRIS_ROOT=/home/emi/Files/HASS/pris` (importing `pris.core.db`, or anything that imports it like `pris.core.decision`, opens `pris.db` at import time): SQLite's locks do not cross sshfs, so the remote process thinks it is alone, checkpoints/unlinks the WAL and `pris.db-shm`, and the service then fails with `disk I/O error` until it restarts. Run DB queries and live-root Python scripts on the server over `ssh root@nuc.local ...` instead.
- **Commit every change**: whoever changes `src/` (a Pris turn through `pris-development`, or a coding agent on the workstation) commits it as soon as it works and the suite passes, one commit per feature or fix with a short single-line subject, before ending the session or turn. The checkout is live, so uncommitted work runs at once; left uncommitted, work from several sessions piles up in the same files and can only be split into commits by hand. If `git status` shows someone else's uncommitted changes when you start, stop and report them instead of committing them as yours or building on them.
- **Root ownership**: `pris.service` and `pris-browser.service` run as `root` with `PRIS_ROOT=/root/pris` and `UMask=0077`.
- **Safe restarts**: before restarting `pris.service`, confirm no `claude` CLI turn is active: `ps -eo args | grep -c "[_]bundled/claude"` must print 0 (`pgrep -f` also counts the shell that runs it).
- **Web auth**: anyone who reaches the web chat can type a name, but chats only after linking the browser to an account over Telegram; a reverse proxy access rule (local addresses pass, others need basic auth) guards the public host. `/admin` and `/api/admin/*` require an admin session cookie.
