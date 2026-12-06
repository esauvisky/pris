# Users and Permissions: Design

Date: 2026-12-06. Status: approved.

## Goal

Replace roles and `full_access` with accounts that each carry individual permissions, a per-user profile file, and separate sessions. Anyone on the local network can use the web chat as a guest by typing a name; linking a Telegram account turns the guest into an account an admin can configure.

## Decisions Taken In Brainstorming

- No roles or tiers. A user has a set of permissions. Presets (Admin, Trusted, Guest) are templates that fill the toggles.
- Enforcement is a mix. Permissions the harness already decides are real locks. Everything else is a rule written into the system prompt.
- A shell makes every prompt rule an honor-system rule. Guests never get a shell. Trusted has it on.
- Typing a name gives a guest session on that device only. An account's permissions apply on a device after that device is linked with a Telegram code.
- Unlinked sessions are separate from each other and from accounts, even with the same name.
- The admin panel keeps its password on top of the permission.
- The voice speaker and unlinked guests are built-in entries with their own editable permission sets.
- Purchases over a user's limit need an admin's approval on Telegram.
- No per-room home control and no see/control/locks split: one "Use home devices" permission.
- No daily usage limit.
- Skills have three tiers: Shipped, Approved, Learned. All current brain skills start as Learned.
- Existing users: emi gets Admin; Jazz and Quimera Ambulante (renamed Paraguassu) get Trusted. Rafa gets no account; she enters as a guest.

## Data Model (SQLite)

`users`
- `id` TEXT primary key (uuid)
- `name` TEXT unique, case-insensitive
- `kind` TEXT: `account` or `builtin`
- `telegram_id` TEXT unique, null for built-ins
- `password_hash` TEXT, null unless the user set an admin panel password
- `permissions` TEXT: JSON object, permission key to `true`/`false` or a number
- `skills` TEXT: JSON, `"all"` or a list of skill names
- `profile_path` TEXT: brain-relative path of the profile file
- `created_at`, `linked_at`

Built-in rows: `voice` (Voice speaker) and `guest` (Unlinked guests). They cannot be deleted, linked or given a password.

`web_sessions`: `id`, `token_hash` unique, `display_name`, `user_id` (null until linked), `created_at`, `last_seen_at`.

`link_codes`: `code` primary key, `session_id`, `expires_at`.

`purchase_approvals`: `id`, `conversation_id`, `user_id`, `summary`, `amount`, `status` (`pending`, `approved`, `denied`, `timeout`), `decided_by`, `created_at`, `decided_at`.

`cron_jobs` gains `owner_user_id`.

`conversations.user_id`, `audit.user_id` and `usage.user_id` hold a `users.id`, or `session:<web_sessions.id>` for an unlinked guest. System turns keep the literal ids `cron` (only for jobs whose owner was deleted) and `reflect`.

## Identity And Login

Web chat:
1. No session cookie: the page asks "Who are you?" (name only). `POST /api/session {name}` creates a `web_sessions` row and sets an HttpOnly cookie `pris_session` (random token, stored hashed, one year).
2. The session is a guest. Its turns run with the `guest` built-in's permissions and see only this session's conversations.
3. A link icon calls `POST /api/link-code`. The page shows a 6-character code (unambiguous alphabet, single use, 10 minutes) and polls `GET /api/me`.
4. The person sends the code to the bot. The bot accepts a message that is exactly a pending code from any Telegram user; every other message from an unknown Telegram user is ignored as today. Wrong codes are rate-limited per Telegram id.
5. If the Telegram id already belongs to an account, the session attaches to it. Otherwise an account is created from the session's name with the Guest preset plus "Chat via Telegram" on. A name already taken by another account gets a numeric suffix; an admin can rename it.
6. On linking, the session's guest conversations move to the account.

Admin panel: `/admin/login` with account name and password, as today. It requires the `admin_panel` permission and a set password. `python -m pris passwd <user>` writes the hash to the database.

Outside the local network: an Nginx Proxy Manager access rule on the public host (local addresses pass, others need basic auth, one shared credential). This is server configuration, not Pris code.

## Permission Catalog

`pris/core/permissions.py` holds the catalog: key, group, label, type, enforcement, and each preset's value. Model-facing rule sentences live in `prompts/permission-rules.md`, one entry per rule key with an "allowed" and a "denied" sentence; loading fails loudly when a rule key has no entry.

L = lock, R = prompt rule. Columns: Admin / Trusted / Guest.

Access
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `web_chat` | Chat on the web UI | L | on | on | on |
| `telegram_chat` | Chat via Telegram | L | on | on | off |
| `admin_panel` | Access the admin panel | L | on | off | off |
| `manage_users` | Add users and edit permissions | L | on | off | off |
| `choose_model` | Choose model and effort | L | on | off | off |
| `restart` | Restart Pris | L | on | off | off |

Memory and persona
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `learn_from_chats` | Pris learns from this user's conversations | L | on | on | off |
| `household_memory` | Pris uses household memory when talking to them | L | on | on | off |
| `edit_memory` | Change MEMORY.md and memory topics | L | on | off | off |
| `edit_persona` | Change SOUL.md and IDENTITY.md | L | on | off | off |
| `edit_own_profile` | Edit their own profile file | L | on | on | off |
| `search_own` | Search their own past conversations | L | on | on | on |
| `search_all` | Search everyone's conversations | L | on | off | off |
| `edit_skills` | Create and edit skills | L | on | off | off |
| `edit_prompts` | Edit prompts | L | on | off | off |

Automation and messaging
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `reminders_own` | Create reminders and recurring events for themselves | L | on | on | off |
| `reminders_all` | Manage everyone's recurring events | L | on | off | off |
| `message_people` | Have Pris message other people on Telegram | L | on | on | off |
| `house_speaker` | Speak on the house speaker | R | on | on | off |

Home
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `home_devices` | Use home devices | L | on | on | on |
| `presence` | See who is home | R | on | on | off |
| `cameras` | View cameras | R | on | off | off |
| `home_config` | Change Home Assistant automations and config | R | on | off | off |

Shopping and money
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `product_research` | Research products and prices | R | on | on | on |
| `purchases` | Make purchases | R | on | on | off |
| `purchase_limit` | Limit without confirmation (number, BRL) | R + L | none | 0 | 0 |
| `logged_in_browser` | Use the logged-in browser accounts | L | on | on | off |
| `inventory_read` | Home inventory: look up | R | on | on | off |
| `inventory_edit` | Home inventory: edit | R | on | on | off |
| `paid_generation` | Paid generation (voices, images, music) | L for `speak_tts`, R otherwise | on | off | off |

Infrastructure
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `docker_inspect` | Inspect docker containers | R | on | off | off |
| `docker_manage` | Start, stop and restart containers | R | on | off | off |
| `logs` | Read and analyze logs | R | on | off | off |
| `proxy_domains` | Domains and redirects in Nginx Proxy Manager | R | on | off | off |
| `dns_router` | DNS and router | R | on | off | off |
| `ssh_machines` | Reach other machines over SSH | R | on | off | off |
| `shell` | Server shell and files | L | on | on | off |
| `edit_pris` | Change Pris's own code and config | R | on | off | off |

Web and skills
| Key | Label | Kind | A | T | G |
|---|---|---|---|---|---|
| `web_search` | Web search and reading pages | L | on | on | on |
| `uploads` | Upload files and images | L | on | on | on |
| `learned_skills` | Use learned skills | L | on | on | off |
| (`users.skills`) | Skill checklist | L | all | all | none |

Notes:
- The infrastructure rules only matter for a user with `shell`. Without it there is no tool to do that work. The UI shows them as "needs server shell" when `shell` is off.
- Inventory lookups and edits also need `shell` today: the inventory skill calls its API from the shell. Guests do not get inventory.
- There is one browser, with one logged-in profile, shared by everyone who holds `logged_in_browser` (Trusted and above). It covers all browser automation, including purchases. "Browser automation (logged out)" from the first list is dropped.
- `purchase_limit` of "none" means no limit.

## Enforcement

Locks:
- Tool set. `shell` on: Bash, Read, Write, Edit, Grep, Glob, Skill, Agent and the `worker` subagent. Off: Skill only. `web_search` adds WebSearch and WebFetch.
- External MCP servers. Each `mcp_servers` entry may name a `permission`; it is attached only for users who hold it. Without the key it is attached only with `shell`. `homeassistant` uses `home_devices`; `chrome-devtools` uses `logged_in_browser`. This replaces the `restricted` flag.
- Built-in tools. `session_search` is scoped by `search_own`/`search_all`; cron tools need `reminders_own` and see only the user's jobs without `reminders_all`; `send_telegram` needs `message_people`; `speak_tts` needs `paid_generation`; `restart_when_idle` needs `restart`.
- Commands. `/model` and `/effort` need `choose_model`; `/restart` needs `restart`.
- Channels. The bot serves an account only with `telegram_chat`. Attachments need `uploads`.
- System prompt. MEMORY.md and USER.md are included only with `household_memory`.
- Brain edits. After each turn the harness reverts changes outside what the user may edit (the mechanism reflection uses today) and adds a notice: MEMORY.md and `memory/` need `edit_memory`; SOUL.md and IDENTITY.md need `edit_persona`; the user's own profile needs `edit_own_profile`; other profiles and USER.md need `manage_users`; learned skills need `edit_skills`; `prompts/` needs `edit_prompts`; `scripts/` needs `shell`. The same checks apply to the admin panel's editors.
- Learning. Reflection reads only conversations of users with `learn_from_chats`, and may create or change learned skills only from conversations of users with `edit_skills`.
- Skills. The CLI is started with the list of skills the user may load (see Skills).
- Admin panel. Every page needs `admin_panel`; the Users page needs `manage_users`.

Prompt rules: the harness appends a generated block from `prompts/permissions.md` naming the person, what they may do and what they may not, built from `prompts/permission-rules.md`. The block states that it overrides the persona's instruction never to refuse and that only an admin can change it.

Purchases: the rule tells Pris that a purchase above the user's limit needs approval. A new tool `request_purchase_approval(summary, amount)` creates a `purchase_approvals` row and sends approve and deny buttons to every account with `manage_users` and a linked Telegram. It blocks like `ask_user` (10 minute timeout) and returns the decision.

## What Pris Knows Per User

- Each account has a profile at `brain/users/<name>.md`, loaded into the system prompt when that person talks and renamed with the account. emi's `profile_path` is `USER.md`, so the existing file stays in place.
- IDENTITY.md and SOUL.md are always loaded. MEMORY.md and USER.md are loaded with `household_memory`.
- Sessions are per user. The web UI lists and continues only the caller's conversations. The admin History page shows everyone's, with a user filter.

## Skills

- Shipped: `src/skills/`, read-only, as today.
- Approved and Learned both live flat in `brain/skills/<name>/`, so paths inside skills keep working. `brain/skills/tiers.json` lists the approved names; a skill not listed is learned. Only the admin panel writes that file.
- Approve: an admin reads a learned skill in the Skills page and clicks Approve.
- A change to an approved skill made by a turn or by reflection is not applied. The harness moves the changed version to `brain/skill-proposals/<name>/` and restores the approved one. The Skills page shows the proposal in the side-by-side view with Accept and Discard. This also applies to admins' own chats.
- Learned skills are enabled when created. The Skills page shows origin, use count and last use, a "not used in 30 days" filter, and Archive, which moves the skill to `brain/skills-archive/`.
- Loading. A user gets the shipped skills, plus the approved skills in their checklist, plus the learned skills in their checklist when they hold `learned_skills`. A checklist of `"all"` covers future skills.

## Special Entries

- Voice speaker: the built-in `voice` user. Voice turns run with its permissions. Default: the Trusted preset, so the speaker keeps the shell, inventory, Spotify and Telegram messages.
- Unlinked guests: the built-in `guest` user holds the set every unlinked session gets. Default: the Guest preset.
- Reminders run with their owner's permissions and profile and deliver to the owner's Telegram chat. Existing jobs become emi's.
- Webhooks run as the user named in the hook. The hook's `full_access` key goes away.

## Admin Panel: Users Page

- List: accounts, then the two built-ins, with Telegram link state and last activity.
- Detail: name (editable), Telegram link (with unlink), linked devices (with sign-out), admin panel password, the three preset buttons, permission groups each with a group toggle and per-permission toggles, number fields, a lock or rule marker on every permission, the skill checklist, and the profile editor with the file history view.
- Guest sessions are listed read-only with their names and last activity.

## Web UI

- First visit: name prompt. Afterwards the header shows who you are and a link-Telegram icon while unlinked.
- Users with `logged_in_browser` get a browser icon that opens the shared remote browser view (the same noVNC link for everyone), for captchas and logins. `GET /api/browser` returns the link and its password to holders of that permission; the admin panel's Browser page stays. The prompt rule tells Pris to send the person there when a site needs a human.
- The link dialog shows the code and what to do with it, and closes itself when the link lands.

## What This Drops

- `config.json`: `users`, `web.username`, `mcp_servers.*.restricted`, `webhook.hooks.*.full_access`. A config that still has them fails to load.
- The `role` and `full_access` fields everywhere, including `/api/admin/me`.
- Before the deploy Pris is stopped, the server's backup job is run, and the new snapshot is confirmed to contain the Pris root (config, `.env`, database, brain, source).
- No migration code is added. At deploy the three users, their Telegram ids, emi's password hash, the user ids stored in `conversations`, `audit` and `usage`, and the job owners are moved once by hand.
- The brain prompt `voice.md` tells Pris she has full permissions on the speaker. It needs a manual edit at deploy.

## Build Order

Built and tested in this order on an isolated root, then deployed once:
1. Accounts, catalog, locks, prompt block, per-user profile and memory, brain edit reverts, admin Users page.
2. Web names, guest sessions, Telegram linking, per-user sessions, the Nginx Proxy Manager rule.
3. Skill tiers, proposals, archive, per-user skill lists.
4. Purchase approval, voice built-in, reminder ownership, webhooks.

## Testing

The method in AGENTS.md ("Testing Web And Admin Changes"), plus:
- Permission resolution and tool sets checked per preset by building the agent options without starting a turn.
- Telegram linking driven with stubbed bot updates.
- One real turn per preset on a cheap model to confirm the tool set and the prompt block.
- The owner does one real Telegram link at the end.

## Unverified

- The SDK accepts `skills` as a list; whether the CLI then hides every other skill is to be confirmed in step 3. If it does not, the skill checklist becomes a prompt rule.
- The Nginx Proxy Manager rule assumes local clients reach the proxy with their local address. To be confirmed when it is configured.

## Out Of Scope

Per-room home control, usage limits, a second (logged-out) browser, dedicated tools for infrastructure work without a shell.
