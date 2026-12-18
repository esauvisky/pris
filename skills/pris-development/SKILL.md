---
name: pris-development
description: Safely modify, verify, commit, and restart the Pris harness source code with automatic rollback.
---

# Pris Harness Development

Use this skill whenever changing the Pris harness source under `$PRIS_ROOT/src`.

**Always commit.** Every change you make to `$PRIS_ROOT/src` is committed in the same turn, once its checks pass (Change Procedure step 5): one commit per feature or fix, a short single-line subject. `$PRIS_ROOT/src` is the live checkout, so uncommitted work runs at once; left uncommitted, changes from several turns and sessions pile up in the same files and can only be split into commits by hand afterwards. A dirty tree at the start is someone else's unfinished work: stop and report it (step 1), never commit it as yours or build on it.
Use `python` from the harness venv (`PATH` inside the service, or `$PRIS_ROOT/.venv/bin/python`).

## Repository Map

Top-level under `$PRIS_ROOT/src`:
- `AGENTS.md`: harness architecture, import boundaries, and coding rules.
- `pyproject.toml`: package metadata, dependencies, and package data (`pris` static assets, `prompts`, `templates`, `skills`).
- `config.example.json`: non-secret configuration template copied by `pris init`.
- `deploy/`: systemd unit templates (`pris.service`, `pris-browser.service`), standalone restart/rollback helper (`pris-restart`) and the browser session script `pris-browser.service` runs (`browser-session.sh`).
- `prompts/`: shipped terse English default prompts (`harness.md`, `cron.md`, `voice.md`, `reflect.md`, `non-admin.md`, `worker*.md`, `tool-*.md`, message wrappers); a deployment overrides one with `brain/prompts/<name>.md` and appends to it with `<name>.extra.md` or the output of `<name>.extra.sh` (`config.load_prompt`).
- `templates/`: starter persona files (`SOUL.md`, `IDENTITY.md`, `MEMORY.md`) for `pris init`.
- `skills/`: shipped skills, each overridable by a brain skill of the same name (such as `pris-development/SKILL.md` and `resume-session/SKILL.md`), symlinked flat with the brain's `skills/actions/<name>/` and `skills/knowledge/<name>/` into `$PRIS_ROOT/workspace/.claude/skills/` by `skills.sync_workspace_skills()` at startup.

Python package `pris/`:
- `pris/__main__.py`: CLI entrypoint (`python -m pris`, `init <root>`, `useradd <name> <admin|user> [telegram_id]`) and asyncio supervisor (channels, reflection loop, restart watcher, post-restart continuation).
- `pris/init.py`: fresh-root bootstrapper (`python -m pris init <root>`).
- `pris/passwd.py`: account CLI (`python -m pris useradd ...`).
- `pris/core/config.py`: path constants, config dataclasses, `load_config`, `load_prompt` (base, then `.extra.md` and `.extra.sh` output), atomic `config.json`/`.env` saves, secret masking and scrubbing.
- `pris/core/users.py`: `User`, `Actor`, account CRUD on the `users` table with its guards, profile files, Telegram targets, admin Telegram ids.
- `pris/core/db.py`: SQLite (WAL + FTS5) schema, conversations, events, `chat_state`, `cron_jobs`, `cron_job_skills` (the skills a cron job loads), `active_turns`, `pending_questions`, `purchase_approvals`, `web_sessions`, `link_codes`, `telegram_messages` (the session of each Telegram message), `chat_sessions` (per-chat session numbers), `telegram_topics` (topics: name, last activity, deletion time), `resume_searches` (/resume search turns and the session picked), `usage` (per-turn tokens and cost), `users` (accounts; system actors such as `voice` have no row), search and window queries.
- `pris/core/agent.py`: `ClaudeSDKClient` options, system prompt assembly, skill frontmatter `model:` hook, turn execution, SDK task message translation (imported only by `pris.core.runtime`).
- `pris/core/runtime.py`: `RUNS` registry, turn lifecycle (`start_or_steer`, stop/escalation, steer, `collect_turn_output`), live active task tracking, question watcher, brain snapshot and settle hook (no commits)s, `active_turns`, restart notifications, prompt rewind (`check_rewind`, `rewind_conversation`, `stop_and_wait`, `load_event_images`), `follow` (stored events with their `seq`).
- `pris/core/commands.py`: shared slash commands (`/new [prompt]`, `/resume [words]` (a throwaway search turn that lets the person pick an earlier session, with the shipped `resume-session` skill), `/stop`, `/retry [new text]`, `/model` and `/effort` (with a `default` pill that clears the override), `/cron`, `/doctor` (admins: the `prompt-doctor` skill in interactive mode, in a new session), `/status`, `/restart`) and `CommandResult` / `Choice`.
- `pris/core/brain.py`: brain git versioning, disallowed-edit revert, skill categories (`SKILL_CATEGORY_DIRS`, `skill_dirs`), skill CRUD/enable-disable, shipped-skill overrides (`save_skill`, `reset_skill_override`), prompt override helpers.
- `pris/core/skills.py`: `sync_workspace_skills()` (flat symlinks of shipped and brain skills into `workspace/.claude/skills/`), skill origins, and the skills a cron job loads (`read_job_skill`, `require_job_skills`).
- `pris/core/restart.py`: `data/restart.json` request state, startup commit capture, `systemd-run` launcher for `deploy/pris-restart`, change notifier.
- `pris/core/speech.py`: STT and TTS HTTP clients.
- `pris/core/decision.py`: decision model HTTP client (`choose`, `ask`), its uses (`turn_verdicts`, `wants_abliterated`, `starts_new_session`, `needs_abliterated`, `pick_effort`, `topic_close_probability`) and its access token refresh (file-locked across processes).
- `pris/core/speculation.py`: voice side-effect gate (`READ_ONLY_TOOLS`, `note_request`, `wait_confirmed`); imported by `agent.py`, `runtime.py` and `channels/voice.py`, imports nothing from them.
- `pris/core/status.py`: channel states, MCP server states, scrubbed in-memory `LOG_BUFFER`.
- `pris/core/websessions.py`: web chat sessions (`pris_session` token hashes), Telegram link codes, redeeming a code (attach the session to the sender's account), wrong-code throttle per Telegram id.
- `pris/channels/web/app.py`: FastAPI chat server, SSE stream, `/api/commands`, uploads/outputs, `/healthz`; `POST /api/conversations/{id}/edit` (rewind to an earlier user prompt and resend); every chat route takes the caller's session (`require_session`) and serves only that person's conversations.
- `pris/channels/web/auth.py`: `/admin` and `/api/admin/*` session auth middleware (linked `pris_session` of an admin), `/admin/logout`, `/api/admin/me`, `require_admin`.
- `pris/channels/web/identity.py`: `pris_session` cookie, `require_session` (session plus actor of every chat route), `/api/me`, `/api/session`, `/api/link-code`, `/api/browser`.
- `pris/channels/web/admin.py`: `/api/admin/*` routes (including `usage`, `browser`, `memory`).
- `pris/channels/web/static/`: web chat frontend (`index.html`, `style.css`, `app.js`, `assets/`).
- `pris/channels/web/static/admin/`: admin panel hash-routed SPA, one page per thing (`#inbox`, `#prompts`, a page per channel such as `#voice`, `#models`; `index.html`, `admin.css`, `admin.js`).
- `pris/channels/telegram/bot.py`: aiogram bot, user auth, commands, inline keyboards, turn delivery (`deliver_turn_to_chat`, `run_continuation`), DM threaded-mode topics (`_open_topic`: a message in "All" opens a named topic).
- `pris/channels/telegram/topics.py`: topic titles from the `chat` subagent model (`generate_topic_title`, `prompts/topic-title.md`).
- `pris/channels/telegram/format.py`: answers as Telegram Rich Markdown, chunking, admin notices.
- `pris/channels/telegram/progress.py`: the live step view of a turn (a draft in a private chat, an edited message elsewhere) and the folded trail under its answer.
- `pris/channels/voice.py`: OpenAI-compatible voice HTTP endpoint (`/v1/chat/completions`, `/healthz`), late-reply webhook announcer, `voice.follow_up` webhook for replies that end with a question, and request merging (`voice.merge_seconds`, `voice.confirm_seconds`); every voice turn runs as the system user `voice`.
- `pris/channels/webhook.py`: inbound `POST /hook/<name>` channel on its own optional port (`webhook` config section, Bearer token per hook, source `webhook`, the `webhook` channel's roles; the turn runs as the hook's `user`).
- `pris/channels/cron.py`: cron job scheduler loop, transcript formatter, `run_reflection` (with `topics_to_review`: the open Telegram topics offered for closing), `start_reflection_now`, `reflection_loop`.
- `pris/tools/server.py`: built-in stdio MCP server entrypoint, tool registration by `PRIS_IS_ADMIN` and `PRIS_CHANNEL`.
- `pris/tools/interaction.py`: `ask_user` tool (`mcp__pris__ask_user`, interactive channels `web` and `telegram` only).
- `pris/tools/sessions.py`: `session_search` tool (every conversation for an admin, the caller's own otherwise; never the searching conversation or /resume searches) and `resume_session` (registered only in a /resume search turn).
- `pris/tools/cron.py`: `cron_list`, `cron_add`, `cron_update`, `cron_delete` tools (the caller owns what it creates; an admin sees every job, anybody else only their own).
- `pris/tools/telegram.py`: `send_telegram` tool.
- `pris/tools/speech.py`: `speak_tts` tool.
- `pris/tools/system.py`: `restart_when_idle` tool (admins only).
- `pris/tools/purchases.py`: `request_purchase_approval` tool (non-admins, when Telegram is configured; Telegram buttons to admins, blocks like `ask_user`).
- `pris/tools/classify.py`: `classify` tool (everyone, when the `decision` section exists): asks the decision model directly.
- `pris/tools/topics.py`: `close_topic` tool (admins, `telegram.topics` on): deletes a finished Telegram DM topic.

## Rules and Verification Checks

Run all checks inside `$PRIS_WORK_DIR/src` before applying changes to `$PRIS_ROOT/src`.

### 1. Static syntax
Every Python file, `deploy/pris-restart`, and every non-vendor JS file must pass syntax checks:
```bash
cd "$PRIS_WORK_DIR/src"
find pris -name '*.py' -print0 | xargs -0 python -m py_compile
python -m py_compile deploy/pris-restart
bash -n deploy/browser-session.sh
find pris -name '*.js' ! -path '*/vendor/*' -print0 | xargs -0 -n 1 node --check
```

### 2. Import boundaries
`pris.core` never imports `pris.channels` or `pris.tools`; only `pris.core.runtime` imports `pris.core.agent`:
```bash
cd "$PRIS_WORK_DIR/src"
python - <<'PY'
import ast, pathlib, sys
src = pathlib.Path(".")
errors = []
for path in sorted((src / "pris").rglob("*.py")):
    rel = path.relative_to(src).with_suffix("")
    mod = ".".join(rel.parts[:-1] if rel.parts[-1] == "__init__" else rel.parts)
    pkg = mod if rel.parts[-1] == "__init__" else ".".join(rel.parts[:-1])
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Import):
            targets = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = "" if node.module is None else node.module
            if node.level:
                parts = pkg.split(".")[: len(pkg.split(".")) - node.level + 1]
                base = ".".join(p for p in (*parts, base) if p)
            targets = [base] + [f"{base}.{a.name}" for a in node.names if a.name != "*"]
        for t in targets:
            if mod.startswith("pris.core") and (
                t == "pris.channels" or t.startswith("pris.channels.")
                or t == "pris.tools" or t.startswith("pris.tools.")
            ):
                errors.append(f"{path}:{node.lineno}: {mod} imports {t}")
            if mod != "pris.core.runtime" and (t == "pris.core.agent" or t.startswith("pris.core.agent.")):
                errors.append(f"{path}:{node.lineno}: {mod} imports {t}")
if errors:
    print("\n".join(errors), file=sys.stderr)
    sys.exit(1)
print("import boundaries ok")
PY
```

### 3. Generic external integrations
No service-specific names, LAN hostnames, private IPs, or personal data under `pris/`:
```bash
cd "$PRIS_WORK_DIR/src"
! grep -rnE '\b(10|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]+\.[0-9]+\b|\.local\b|/home/' pris/
```
Also review `git diff` manually to confirm zero hardcoded personal names, domains, or external service names.

### 4. Cross-integration parity
Verify every applicable surface (web chat, admin panel, Telegram, voice, cron, built-in MCP server) is updated. Discrete choices use `CommandResult.choices` (buttons on Telegram, pills on web). Every new feature or setting ships with its admin panel control under `pris/channels/web/admin.py` and `static/admin/`.

### 5. Decision model and abliterated model
Consider both for every feature (AGENTS.md, "Decision Model and Abliterated Model in New Work"). A step that only has to choose asks the decision model first, as a new optional option of the channels that use it in `config.json["channels"]` (null = off, old rule kept, switch and threshold in the admin Channels tab), so an LLM turn runs only on what passes. Requests a filtered model would refuse, hedge on or misread run on the channel's abliterate role (`start_or_steer(..., abliterated=True)`). Neither may become required: verify the feature with the option off and without the `decision` section.

### 6. Prompt layering and terse English
Keep all model-facing text in `prompts/*.md` loaded via `pris.core.config.load_prompt`. Verify every `load_prompt("...")` call matches a file in `prompts/` and all UI/prompt copy is terse English:
```bash
cd "$PRIS_WORK_DIR/src"
python - <<'PY'
import pathlib, re, sys
src = pathlib.Path(".")
prompts = {p.stem for p in (src / "prompts").glob("*.md")}
missing = []
for path in sorted((src / "pris").rglob("*.py")):
    for m in re.finditer(r'load_prompt\(\s*["\']([^"\']+)["\']', path.read_text(encoding="utf-8")):
        if m.group(1) not in prompts:
            missing.append(f"{path}: missing prompt {m.group(1)!r}")
if missing:
    print("\n".join(missing), file=sys.stderr)
    sys.exit(1)
print("prompts ok")
PY
```

### 7. Fail loudly
Inspect `git diff` to ensure no swallowed exceptions, no fallback defaults (`x or default`, `.get(k, default)`) on guaranteed values, no try-A-else-B, and no backwards-compatibility or migration shims.

## Change Procedure

### 0. Clarify before exploring
Whenever the user requests a new feature or behavior change with any unstated design choice (scope, permissions, UX, or affected surfaces), call `mcp__pris__ask_user` immediately in one concise batch BEFORE reading the codebase or starting a long exploration loop.

### 1. Check clean tree in `$PRIS_ROOT/src`
```bash
test -z "$(git -C "$PRIS_ROOT/src" status --porcelain)"
```
Stop and report if the tree is dirty.

### 2. Clone into the conversation work directory
```bash
rm -rf "$PRIS_WORK_DIR/src" "$PRIS_WORK_DIR/scratch-root"
git clone "$PRIS_ROOT/src" "$PRIS_WORK_DIR/src"
```

### 3. Implement and check inside `$PRIS_WORK_DIR/src`
Edit files only under `$PRIS_WORK_DIR/src`, then run all six verification checks above on `$PRIS_WORK_DIR/src`.

### 4. Test against a scratch root
```bash
PYTHONPATH="$PRIS_WORK_DIR/src" python -m pris init "$PRIS_WORK_DIR/scratch-root"
PRIS_ROOT="$PRIS_WORK_DIR/scratch-root" PYTHONPATH="$PRIS_WORK_DIR/src" python -c "from pris.core.config import load_config; cfg = load_config(); print('ok:', list(cfg.models), list(cfg.channels))"
```
Exercise the changed code paths against `$PRIS_WORK_DIR/scratch-root` (never bind live ports or touch live `$PRIS_ROOT/data`).

### 5. Apply to `$PRIS_ROOT/src` and commit
```bash
find "$PRIS_WORK_DIR/src" -name __pycache__ -type d -exec rm -rf {} +
git -C "$PRIS_WORK_DIR/src" add -A
git -C "$PRIS_WORK_DIR/src" diff --cached --binary | git -C "$PRIS_ROOT/src" apply
find "$PRIS_ROOT/src" -name __pycache__ -type d -exec rm -rf {} +
git -C "$PRIS_ROOT/src" add -A
git -C "$PRIS_ROOT/src" commit -m "<short single-line subject>"  # subject only: no body, no Co-Authored-By or other trailers
git -C "$PRIS_ROOT/src" rev-parse --short HEAD
```
If `pyproject.toml` changed (dependencies or package data), reinstall editable before restarting: `pip install --no-build-isolation --no-deps -e "$PRIS_ROOT/src"`.

### 6. Schedule safe restart
Call `mcp__pris__restart_when_idle` with a concrete `continue_prompt` that instructs the continuation turn to verify the running service, test the new behavior, and report the commit id. End the turn immediately after the tool succeeds so the service becomes idle and restarts.

### 7. Verify in the continuation turn
Confirm the service is running the new commit (`git -C "$PRIS_ROOT/src" rev-parse --short HEAD`), check logs/endpoints for errors, verify the change behaves as intended, and report the result with the commit id.

## Manual Rollback

If a bad change must be rolled back by hand:
```bash
git -C "$PRIS_ROOT/src" log -n 5 --oneline
git -C "$PRIS_ROOT/src" checkout "$GOOD_SHA"  # or: git -C "$PRIS_ROOT/src" revert "$BAD_SHA"
ps -eo args | grep -c "[_]bundled/claude"     # must print 0
systemctl restart pris.service
```

## Never Do

- Never run `systemctl restart pris.service` during an active turn (it kills the turn mid-flight; always use `restart_when_idle`).
- Never put secrets, tokens, keys, or personal data in `$PRIS_ROOT/src`.
- Never edit `$PRIS_ROOT/.env` or secret fields in `$PRIS_ROOT/config.json`, and never print secret values.
- Never end a turn with your own changes to `$PRIS_ROOT/src` uncommitted.
- Never commit scratch artifacts or `__pycache__` directories. Tests under `tests/` are part of the source and are committed with the change they cover.
- Never skip the syntax, import-boundary, prompt, or scratch-root checks before applying to `$PRIS_ROOT/src`.
