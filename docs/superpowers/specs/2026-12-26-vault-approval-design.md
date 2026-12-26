# Bridge: Approved Actions On A Person's Computer - Design

Date: 2026-12-26. Status: approved, then generalised on request (sources, owners and actions are replaceable parts), then reduced to passkey approval: Emi does not want a second Telegram bot.

## Goal

Pris can ask a helper on a person's computer to run an action that needs that person's secrets. The person confirms every single use in the web chat, with a passkey. Pris receives the action's result and never the secret.

The first version signs in to a website with a login from LastPass. The bridge itself knows nothing about LastPass, passwords or websites, so later features are added as parts and not as changes to the approval flow.

## The Parts

| Part | What it is | First version | Later, for example |
|---|---|---|---|
| **Helper** | The program on a computer that holds sources and runs actions | One, on Emi's computer | One on Jazz's computer |
| **Owner** | A person whose approval is needed: Pris account, passkeys | Emi | Jazz |
| **Source** | A place secrets come from. Has a type and one owner | `lastpass`, Emi's account | Jazz's LastPass, authenticator codes |
| **Action** | A named task with parameters and the secrets it needs | `demo.order_status` | A real website, an API call |

Rules that hold for every part:

- **The owner of the source approves.** Whoever asks, a request that uses Jazz's source goes to Jazz. Approval cannot be delegated by configuration on the server.
- **One request, one action, one approval.** An action names its owner, and all its sources belong to that owner. The helper refuses to start otherwise.
- **One open request per owner.** The helper refuses a second one, so an owner is never flooded with prompts.
- **No action returns a secret.** This covers passwords and one-time codes.
- **Pris renders what the helper describes.** A new source or action needs no change in `pris/`.

## Decisions

- **Vault location:** `lpass` and the helper run on the owner's computer, never on the NUC that runs Pris. The computer must be on and LastPass unlocked for a request to work.
- **Approval:** a passkey in the Web UI, 5 minutes to answer, a new approval for every retry. Pris's own bot sends a link. It has no approve button: the server holds that bot's token and could make up the tap.
- **Verification:** the helper verifies each approval itself, with means the server does not hold. Turns run as root, so an approval signed or stored on the server could be forged by a turn.
- **No existing MCP server fits:** none of the LastPass MCP servers found has an approval step for each use.

## Trust Boundary

The server is untrusted for approvals. It may ask, relay and display. It cannot approve.

| Held only on the computer | Held on the server |
|---|---|
| Public keys of the owners' passkeys | Token that lets the helper connect (transport only) |
| Challenges of open requests | Requests, their status and results |
| Sources, owners and actions | Names and descriptions of the actions |
| LastPass session | Nothing from any source |

What a hostile turn can still do:

- Send requests the owner did not want, or claim that somebody else asked. Each still needs the owner's tap.
- Deny, cancel or hide requests, or fake a result in the chat. None of these uses a secret.
- Change the web page so that a card describes a different request from the one being signed. The helper shows the real request as a notification on its own desktop, which is the reference. An owner who is not at the computer does not see it.

The helper's code is a second way in, because `src/` is on the server and Pris can edit it. The helper therefore runs from a copy installed on the computer, never from the sshfs mount, and never updates itself. The owner reviews the diff before installing a new version.

This boundary assumes that the server has no login to the owner's computer. On 2026-12-26 Emi's computer had no `~/.ssh/authorized_keys` and its SSH server was off.

## Flow

1. A turn calls `mcp__pris__bridge_run(action, parameters, reason)`. Pris stores a request with status `waiting` for the helper that advertises the action.
2. The helper picks it up through its open long poll. It checks the action and parameters against its own list, and that the action accepts the requester. It refuses anything else.
3. The helper looks up the action's owner. It creates a random 32-byte challenge and a deadline 5 minutes away by its own clock, both kept in memory. It shows the request on its desktop, and returns the challenge and the card's rows to Pris. The status becomes `pending`.
4. Pris's bot sends the owner a link. In the Web UI, `Approve once` asks for the passkey and signs the challenge. Pris relays the signature. The helper verifies the signature against that owner's keys, and the challenge, origin, relying party id and user verification flag. `Deny` needs no signature.
5. The first valid answer ends the request. The helper discards the challenge, so it cannot be used again.
6. After an approval, the helper reads the action's secrets from their sources and runs the action.
7. The helper returns `{summary, data}` and updates its notification.

A typed reply never approves or denies. An invalid signature is refused and logged, and the request stays pending until its deadline.

## Protocol

JSON over HTTPS. The helper connects out, so the computer opens no port. Every message carries `protocol: 1`, and either side refuses another version.

- **Advertise**, at start: Pris answers with a session id, which every later call carries. Pris answers 409 to a session it does not know, after its own restart or a newer start of the helper. The helper then drops everything open and advertises again. The message holds the actions, each `{name, title, description, parameters, owner_user_id, requesters}`. `parameters` is a JSON Schema.
- **Request**, Pris to helper: `{id, action, parameters, reason, requester_user_id}`.
- **Card**, helper to Pris: `{challenge, expires_at, passkeys, title, rows}`. `passkeys` are the ids of the owner's keys. `rows` is a list of `{label, value}`, for example Website and Account. Pris shows the rows as they are.
- **Decision**, Pris to helper: a passkey signature, a denial or a cancellation.
- **Outcome**, helper to Pris: a status with `{summary, data}`. `refused` says that a signature did not count; the request goes on waiting.

## Pris

### Config

`config.json["bridge"]` is optional. Null or absent means off.

- `helpers`: `{name: {token}}`. Each helper has its own bearer token, masked in the admin panel. The first version sets one.

Two helpers may not advertise the same action name: the second one is refused.

### Storage

- `bridge_requests`: `id`, `helper`, `conversation_id`, `requester_user_id`, `owner_user_id`, `action`, `parameters`, `reason`, `status`, `card`, `created_at`, `expires_at`, `decided_at`, `decided_via`, `finished_at`, `summary`, `data`.
- `bridge_helpers`: `name`, `last_seen_at`, `actions`.
- `bridge_messages`: what waits to be fetched by a helper.

Statuses are `waiting`, `pending`, `running`, `completed`, `failed`, `denied`, `expired` and `cancelled`. They are for display: changing one on the server does not make the helper act.

### Tools

- `mcp__pris__bridge_actions()` lists the actions the person may ask for.
- `mcp__pris__bridge_run(...)` waits for the outcome. A refusal, expiry or failure is a `ToolError` that says which it was.

They are registered only on `web` and `telegram`, in the person's own chat, when an action names them in `requesters`. The tool server learns about the own chat through a new `PRIS_OWN_CHAT` variable. The helper's reports arrive in the web process, which wakes open pages at once. Descriptions live in `src/prompts/`.

When the helper has not been seen for 60 seconds, `bridge_run` fails at once and says that the computer is offline.

### Routes

- Helper, with its bearer token: `GET /api/bridge/helper/next` (25 s long poll, also the heartbeat), `POST /api/bridge/helper/actions`, `POST /api/bridge/helper/requests/{id}`.
- Person, with a linked session: `GET /api/bridge/requests` (pending ones they own), `POST /api/bridge/requests/{id}/approve` and `POST /api/bridge/requests/{id}/deny`. A request of another owner answers 404.

### Stopping and restarting

- Stopping the turn cancels its request. The helper learns it on its next poll and stops a running action. What the action did by then is not undone.
- A restart of Pris cancels open requests. A restart of the helper forgets its challenges, so open requests fail.

## Surfaces

- **Web chat:** the owner's pending requests stand above the list in the rail, with the card's rows, reason, requester, a countdown and the two buttons. They do not depend on the conversation, because an owner cannot open somebody else's. The conversation that asked shows the same card in place, with buttons only for the owner, and keeps the outcome after a reload.
- **Telegram:** Pris's bot sends the owner the request with a Review link, whichever channel it came from, but not while its conversation is on their screen. The link opens the rail.
- **Admin `#bridge`:** the switch, each helper with its token, rotate button, online state and actions, and the request history with Cancel for open ones. Admin `#history` renders the events.
- **Not applicable:** voice does not authenticate a speaker. Cron, webhook, reflection and skill evals have nobody present. The decision model is not used, because a person confirms every use. Claudio has no server that acts for the person.

## Helper

A separate package in `src/companion/` that imports nothing from `pris`. It runs as a systemd user service.

```text
companion/
├── pyproject.toml
├── pris-bridge.service
├── tests/
└── pris_bridge/
    ├── parts.py         # Secret, Source, Action, Result
    ├── config.py        # people, sources, actions
    ├── approval.py      # challenges, passkey signatures, deadlines, single use
    ├── bridge.py        # connection to Pris and the life of a request
    ├── desktop.py       # notifications on this computer
    ├── browser.py       # temporary Chrome and the origin check
    ├── enroll.py        # passkey enrolment
    ├── sources/         # one file per source type: lastpass.py
    └── actions/         # one file per site or task: demo.py
```

The two seams are small on purpose:

- **Source:** `check_ref(ref)` when the configuration loads and `read(ref) -> Secret`. A `Secret` holds named fields such as `username` and `password`, and prints as `<secret>`. A source raises `Locked` when its owner has to unlock it.
- **Action:** a name, a title, a parameter schema, the secret slots it needs, a function that builds the card's rows, and `run(parameters, secrets) -> Result`.

Source types and actions are listed by name in two plain dictionaries. There is no plugin discovery and no loading of code from a path.

### Configuration

`~/.config/pris-bridge/config.json`, mode `600`:

```json
{
  "pris": {"url": "https://pris.emi.casa", "token": "..."},
  "people": {
    "emi": {"pris_user_id": "...", "passkeys": []}
  },
  "sources": {
    "emi-lastpass": {"type": "lastpass", "owner": "emi", "home": "~/.local/share/pris-bridge/lpass/emi"}
  },
  "actions": {
    "demo.order_status": {
      "owner": "emi",
      "requesters": ["emi"],
      "secrets": {"login": {"source": "emi-lastpass", "ref": "<entry id>", "label": "Practice shop"}}
    }
  }
}
```

The helper checks all of it at start and does not run with an unknown type, person, source or action. `label` is how the owner recognises the account on a request.

### Handling secrets

- Secrets stay in memory. They are never a command argument, a log line or a file.
- A login is typed only when the page's origin is exactly the one configured for the action.
- Before a result or error leaves the computer, the helper searches it for every secret field the action marked as confidential. If one appears, the helper drops the whole result and reports a failure.
- No screenshots, traces or videos are recorded.
- A locked source fails the request and names the source. The owner unlocks it on the computer. The helper never handles a master password.

### LastPass source

Each account has its own `LPASS_HOME`, which gives it a separate login and agent. `lpass` documents the variable, and its agent socket lives in that folder. The agent forgets the key after one hour unless `LPASS_AGENT_TIMEOUT` says otherwise, so the unlock time is a choice of the owner.

### Passkey enrolment

A passkey belongs to a web address, here `pris.emi.casa`. If the server delivered the enrolment page, it could enrol a key of its own. So `pris-bridge enroll <owner>` opens Chrome on the computer and answers that address itself, by request interception. The server takes no part, and the public key goes straight into the helper's configuration.

Checked on 2026-12-26 with Chrome's virtual authenticator: Chrome creates the passkey on the intercepted page, and its signature verifies. Without the virtual authenticator Chrome refuses the page, because it has no certificate, so enrolment uses a temporary Chrome profile with `webauthn.allow_with_broken_certs` on. With it Chrome goes on to ask for a device. Enrolment with a real phone or security key is still unverified.

## How Later Features Fit

None of these is built now. They are here to show that the parts are enough.

- **Jazz's LastPass, on this computer:** a second person and a second `lastpass` source with its own `home`. No code. Jazz approves with their own passkey. Jazz's unlocked session is then readable by anyone who controls this computer's user.
- **Jazz's LastPass, on Jazz's computer:** a second helper with its own token. No code. Jazz's session never leaves their computer, so this is the better choice when that computer is usually on.
- **Authenticator codes:** a `totp` source type whose secret has one field, the current code. An action adds a second slot next to `login`, and one approval covers both. Google Authenticator has no interface to read from, so its accounts would be exported once and their keys kept in the computer's keyring. Password and second factor then sit on one computer, which weakens the second factor. That is a decision for each account.
- **Another password manager:** a new source type.
- **Something without a browser:** an action that calls an API with a secret, or one that needs no secret at all.

An action that needs two people, an approval that covers several uses, and an action that returns a secret would each change the rules above. They need a design of their own.

## Setup By The Owner

1. Install `lpass`, which is missing on the computer today, and sign in with the configured `LPASS_HOME`.
2. Create a LastPass entry for the demo site.
3. Run `pris-bridge enroll emi`.

## Testing

- Pris suite: who gets the tools, owner and requester checks, a request whose owner is not the requester, status changes, cancel on stop and restart, helper tokens, a duplicate action name, admin routes.
- Helper suite: a changed or reused signature, another owner's passkey, wrong origin, missing user verification, expired request, an owner without a passkey, unknown action, invalid parameters, a requester the action does not accept, an action that uses another owner's source, two answers at once, wrong page origin, a secret in a result. A stub source with two owners takes the place of `lpass`, which also proves the source seam.
- Web card and `#bridge`: headless Chrome with a virtual authenticator, on an isolated root under `/tmp`.
- With Emi's go-ahead only: the demo action end to end with the real LastPass and passkey.

## Build Order

1. Prove passkey enrolment and `lpass` reading on the computer.
2. Helper: parts and configuration, verification, demo site and demo action.
3. Pris: config, storage, routes and tools.
4. Web card and rail, then admin `#bridge`.
5. `AGENTS.md`, then the end-to-end run.

The first real website is a separate change, once the demo works.
