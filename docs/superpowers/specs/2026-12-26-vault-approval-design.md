# Vault Approval: Design

Date: 2026-12-26. Status: approved.

## Goal

Pris can ask to use a login from its owner's password manager. The owner confirms every single use, on Telegram or in the web chat. A helper on the owner's computer then signs in and runs one configured task. Pris receives the task's result and never the password.

## Decisions

- **Use:** one configured task on one website per approval. The first task runs against a local demo site.
- **Vault location:** `lpass` and the helper run on the owner's computer, never on the NUC that runs Pris. The computer must be on and LastPass unlocked for a request to work.
- **Approval:** Telegram and Web UI, first valid answer wins, 5 minutes to answer, a new approval for every retry.
- **Verification:** the helper verifies each approval itself, with means the server does not hold. This replaces the earlier idea of an approval signed by Pris: turns run as root, so a turn could read the signing secret in `config.json` or edit `data/pris.db` and approve its own request.
- **No existing MCP server fits:** none of the LastPass MCP servers found has an approval step for each use.

## Trust Boundary

The server is untrusted for approvals. It may ask, relay and display. It cannot approve.

| Held only on the computer | Held on the server |
|---|---|
| Token of the helper's own Telegram bot | Token that lets the helper connect (transport only) |
| Public key of the owner's passkey | Requests, their status and results |
| List of sites, accounts and tasks | Names and descriptions of those tasks |
| LastPass session | Nothing from LastPass |

What a hostile turn can still do:

- Send requests the owner did not want. Each still needs a tap.
- Deny, cancel or hide requests, or fake a result in the chat. None of these uses a password.
- Change the web page so that a card describes a different request from the one being signed. The helper's Telegram message always shows the real request, and is the reference.

The helper's code is a second way in, because `src/` is on the server and Pris can edit it. The helper therefore runs from a copy installed on the computer, never from the sshfs mount, and never updates itself. The owner reviews the diff before installing a new version.

This boundary assumes that the server has no login to the owner's computer (unverified). Before the first real site, check the computer's `~/.ssh/authorized_keys` for a key the server holds.

## Flow

1. A turn calls `mcp__pris__vault_run(task, account, reason, parameters)`. Pris stores a request with status `waiting`.
2. The helper picks it up through its open long poll. It checks the task, account and parameters against its own list and refuses anything else.
3. The helper creates a random 32-byte challenge and a deadline 5 minutes away by its own clock, both kept in memory. It sends the request to the owner from its own bot, and returns the challenge to Pris. The status becomes `pending`.
4. The owner answers in one of two places:
   - **Telegram:** `Approve once` or `Deny` under the helper's message. The helper accepts a callback only from the configured Telegram id.
   - **Web UI:** `Approve once` asks for the passkey and signs the challenge. Pris relays the signature. The helper verifies the signature, challenge, origin, relying party id and the user verification flag. `Deny` needs no signature.
5. The first valid answer ends the request in both places. The helper discards the challenge, so it cannot be used again.
6. After an approval, the helper reads the login with `lpass`, opens a temporary browser context, signs in, runs the task and closes the context.
7. The helper returns `{ok, summary, data}` and edits its Telegram message with the outcome.

A typed reply never approves or denies. An invalid signature is refused and logged, and the request stays pending until its deadline.

## Pris

### Config

`config.json["vault"]` is optional. Null or absent means off.

- `provider`: the name shown to people, for example `LastPass`.
- `user_id`: the one account whose vault this is. Nobody else gets the tools, admins included.
- `companion_token`: the helper's bearer token, masked in the admin panel.

`pris/` holds no code specific to LastPass or to any site.

### Storage

- `vault_requests`: `id`, `conversation_id`, `user_id`, `task`, `account`, `reason`, `parameters`, `status`, `challenge`, `created_at`, `expires_at`, `decided_at`, `decided_via`, `finished_at`, `summary`.
- `vault_companion`: one row with `last_seen_at` and the advertised task list.

Statuses are `waiting`, `pending`, `running`, `completed`, `failed`, `denied`, `expired` and `cancelled`. They are for display: changing one on the server does not make the helper act.

### Tools

- `mcp__pris__vault_tasks()` lists the advertised tasks and accounts.
- `mcp__pris__vault_run(...)` waits for the outcome. A refusal, expiry or failure is a `ToolError` that says which it was.

They are registered only on `web` and `telegram`, in the owner's own chat, for `vault.user_id`. The tool server learns about the own chat through a new `PRIS_OWN_CHAT` variable. `vault_run` joins `_WATCHED_TOOLS`, so its events reach open pages at once. Descriptions live in `src/prompts/`.

When the helper has not been seen for 60 seconds, `vault_run` fails at once and says that the computer is offline.

### Routes

- Helper, with the bearer token: `GET /api/vault/companion/next` (25 s long poll, also the heartbeat), `POST /api/vault/companion/tasks`, `POST /api/vault/companion/requests/{id}`.
- Owner, with a linked session: `POST /api/vault/requests/{id}/approve` (passkey signature) and `POST /api/vault/requests/{id}/deny`. A request of somebody else answers 404.

### Stopping and restarting

- Stopping the turn cancels its request. The helper learns it on its next poll and closes the browser if the task is already running. What the task did by then is not undone.
- A restart of Pris cancels open requests. A restart of the helper forgets its challenges, so open requests fail.

## Surfaces

- **Web chat:** a card in the conversation with the site, account, task, parameters, reason and a countdown, and the two buttons. The conversation shows under "Needs you" in the rail, including one that runs on Telegram. The card keeps its outcome after a reload.
- **Telegram:** the helper's bot sends the request, whichever channel it came from. Pris's own bot only shows the tool step.
- **Admin `#vault`:** the switch, provider name, owner, token with a rotate button, whether the helper is online, its tasks, and the request history with Cancel for open ones. Admin `#history` renders the events.
- **Not applicable:** voice does not authenticate a speaker. Cron, webhook, reflection and skill evals have nobody present. The decision model is not used, because a person confirms every use. Claudio has no server that acts for the person.

## Helper

A separate package in `src/companion/` that imports nothing from `pris`. It uses `httpx`, a WebAuthn verification library and Playwright with the installed Google Chrome. It runs as a systemd user service, and connects out to `https://pris.emi.casa`, so the computer opens no port.

Its configuration is `~/.config/pris-vault/config.json`, mode `600`: Pris's address and token, the bot token, the owner's Telegram id, the passkey's public key, and the tasks. A task names its site, its accepted accounts with their LastPass entry ids, its accepted parameters and the function that runs it.

### Password handling

- `lpass` output goes straight into memory. It is never a command argument, a log line or a file.
- A login is typed only when the page's origin is exactly the one configured for the task.
- Before a result or error leaves the computer, the helper searches it for the password it just used. If the password appears, the helper drops the whole result and reports a failure.
- No screenshots, traces or videos are recorded.
- A locked LastPass session fails the request with "LastPass is locked". The owner unlocks it on the computer. The helper never handles the master password.

### Passkey enrolment

A passkey belongs to a web address, here `pris.emi.casa`. If the server delivered the enrolment page, it could enrol a key of its own. So `pris-vault enroll` opens Chrome on the computer and answers that address itself, by request interception. The server takes no part, and the public key goes straight into the helper's configuration.

Whether Chrome creates a passkey on an intercepted page is unverified. It is the first thing to build. If it does not work, work stops there and the owner decides how to go on.

## Setup By The Owner

1. Install `lpass`, which is missing on the computer today, and sign in.
2. Create a second bot with BotFather and send it `/start`.
3. Create a LastPass entry for the demo site.
4. Run `pris-vault enroll`.

## Testing

- Pris suite: who gets the tools, ownership checks, status changes, cancel on stop and restart, helper token check, admin routes.
- Helper suite: a changed or reused signature, wrong origin, missing user verification, expired request, callback from another Telegram id, unknown task, two answers at once, wrong page origin, password in a result. It uses a stub in place of `lpass`.
- Web card and `#vault`: headless Chrome with a virtual authenticator, on an isolated root under `/tmp`.
- With the owner's go-ahead only: the demo task end to end with the real LastPass, bot and passkey.

## Build Order

1. Prove passkey enrolment and `lpass` reading on the computer.
2. Helper: verification, bot, demo site and demo task.
3. Pris: config, storage, routes and tools.
4. Web card and rail, then admin `#vault`.
5. `AGENTS.md`, then the end-to-end run.

The first real website is a separate change, once the demo works.
