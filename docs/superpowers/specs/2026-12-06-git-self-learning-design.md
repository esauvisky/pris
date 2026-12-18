# Git-Backed Self-Learning Architecture: Design

Date: 2026-12-06. Status: awaiting review.

## Goal

Replace Pris's per-turn auto-commit brain model and fine-grained permission catalog with a git-backed self-learning architecture: `HEAD` is the approved Baseline, the working tree is the live Incubating state, `data/proposals/` holds human-gated Proposed changes, and SQLite sidecar tables track telemetry, provenance, circuit-breaking, and weekly consolidation with clean `git worktree` A/B evals.

## Implemented So Far (2026-12-07)

Read this before the sections below: where they differ, this section is what the code does today.

- `is_admin` auth (`915c19e`), brain skills in `brain/skills/actions/<name>/` and `brain/skills/knowledge/<name>/` (flat since `7979ced`, then split into the two categories); `brain/memory/` folded into knowledge skills.
- Baseline/Incubating switch (`c1f337e`): turns and reflection no longer commit; `/undo` is gone and `/retry` is conversation-only. Each turn stretch is framed by working-tree snapshots (`brain.snapshot`, scratch index); `runtime._settle_brain` stores the diff as a `brain` event without a commit and restores a reflection turn's disallowed paths to the turn's starting snapshot, not to `HEAD`.
- Git guard: one layer, a `PreToolUse` hook on `Bash` (`agent.brain_git_write`), plus a notice when `HEAD` moved to a commit the harness did not make (`brain.own_head`). There is no `pre-commit` token hook and no `brain.lock` file lock beyond the existing in-process `brain.lock`.
- Admin `#inbox`: whole-file and batch commit, edit-and-commit, discard with a `git apply` patch saved in `data/brain-archive/`, nav count. No pinning, no telemetry badges, no proposals queue.
- Not built: `brain_tiers.py` and Tier 3 protection, `data/proposals/`, the config and secrets split, sidecar telemetry and provenance, the circuit-breaker, the weekly consolidator, the pytest suite.

## Decisions Taken In Brainstorming

- **States:** **Baseline** (`HEAD`, committed), **Incubating** (working tree unstaged diffs & untracked files), **Proposed** (`data/proposals/<id>/`, outside `brain/` so `brain/` `git status` is strictly Baseline vs Incubating).
- **Simplified auth (`is_admin`): already implemented** (commit `915c19e`, deployed 2026-12-07). `pris/core/permissions.py`, the guest and voice built-in rows, `users.skills` checklists and cross-user isolation are gone; `users` has a single `is_admin` flag. Every user gets every tool (shell included), every MCP server, every skill and the household memory. `is_admin` gates `/admin` and `/api/admin/*`, `/model`, `/effort`, `/restart` and `restart_when_idle`, a cron job's model, other people's cron jobs, `session_search` over everybody's conversations, and the admin Telegram notices. A web session chats only after it is linked over Telegram to an account an admin created; linking never creates an account. Voice runs as the non-admin system actor `voice`.
- **Purchase approvals: kept, simplified.** `request_purchase_approval` is registered for every non-admin (no per-user limit): every purchase asks the admins on Telegram. `purchase_approvals` stays.
- **Commands:** Remove `/undo` and per-turn `brain.commit_turn` completely. Keep `/retry` as conversation-only (rewinds conversation events + CLI `resume_session_at` and resends the last prompt without touching `brain/`).
- **Config & secrets split:** Declarative non-secret configs move into git-tracked Tier 3 `brain/config/{agents,mcp_servers,channels,timezone}.json` using `${ENV_VAR}` placeholders. All secrets live in a single mode-`0600` `.env` file outside `brain/` (structured secrets like `autologin` stored as a JSON env var, e.g. `PRIS_AUTOLOGIN_JSON`). No `secrets.json`, no `config.json`.
- **Nightly reflection vs weekly consolidator:** Nightly reflection stays as a *Capture* stage writing unstaged incubating edits (never committing) and recording provenance in the sidecar. Weekly consolidator is the *Promote / Prune / Eval* stage.
- **No metadata pollution:** Usage counts, timestamps, pass/fail stats, and provenance live strictly in the gitignored SQLite sidecar (`data/pris.db`), never in brain file frontmatter.
- **Tests:** Add and maintain a `pytest` suite under `src/tests/`.

---

## 1. Directory Layout & Trust Tiers

```text
/root/pris/
├── .env                          # All secrets, mode 0600 (gitignored, outside brain/)
├── data/
│   ├── pris.db                   # SQLite WAL: app tables + telemetry/provenance sidecar
│   ├── brain.lock                # fcntl.flock lockfile coordinating all brain git mutations
│   ├── proposals/<id>/           # Proposed: Tier 3 changes (manifest.json + proposed files)
│   ├── brain-archive/            # Non-destructive archive of pruned/reverted diffs + metadata
│   ├── worktrees/                # Ephemeral git worktrees for weekly A/B evals
│   └── conversations/            # Per-conversation uploads/, out/, work/
├── workspace/.claude/skills/     # Flat symlinks -> src/skills/* + brain/skills/*
└── brain/                        # Git repo (HEAD = Baseline, working tree = Incubating)
    ├── IDENTITY.md               # Tier 2 (human-approve only)
    ├── SOUL.md                   # Tier 2 (human-approve only)
    ├── MEMORY.md                 # Tier 1 (concise shared memory index)
    ├── users/<name>.md           # Tier 1 (lightweight per-user profile & preferences, incl. emi.md)
    ├── skills/actions/<name>/    # Tier 1 (SKILL.md, references/, evals/)
    │   └── scripts/              # Tier 2 (executable scripts inside a skill)
    ├── skills/knowledge/<name>/  # Tier 1 (SKILL.md, references/; topic facts formerly in memory/)
    ├── scripts/                  # Tier 2 (standalone helper scripts)
    ├── prompts/                  # Tier 2 (harness.md, voice.md, etc.)
    ├── subagents/                # Tier 2 (custom subagent definitions, if used)
    ├── evals/                    # Tier 2 (shared regression eval suites)
    ├── rules/                    # Tier 3 (protected guardrails)
    ├── hooks/                    # Tier 3 (protected triggers/automations)
    └── config/                   # Tier 3 (declarative non-secret JSON configs)
        ├── agents.json
        ├── mcp_servers.json
        ├── channels.json
        └── timezone.json
```

### Tier Classifier (`pris/core/brain_tiers.py`)
Single pure module classifying any brain-relative POSIX path into `(tier, human_only)`:

| Path pattern | Tier | Auto-promote? | Live agent edit? |
|---|---|---|---|
| `.git` or `.git/**` | `forbidden` | No | Hard-blocked (PreToolUse + post-turn HEAD check) |
| `rules/**`, `hooks/**`, `config/**` | `tier3` | No (human approve in `#inbox`) | Hard-blocked; must use `propose_brain_change` -> `data/proposals/<id>/` |
| `SOUL.md`, `IDENTITY.md` | `tier2` | No (`human_only=True`, always escalated) | Allowed unstaged (Incubating) |
| `skills/actions/*/scripts/**`, `scripts/**`, `prompts/**`, `subagents/**`, `evals/**` | `tier2` | Yes, after passing evals / regression checks | Allowed unstaged (Incubating) |
| `MEMORY.md`, `users/**`, `skills/**` (non-script) | `tier1` | Yes, after meeting thresholds (+ A/B eval for new skills, hygiene for memory) | Allowed unstaged (Incubating) |

Any other path inside `brain/` defaults to `tier2` (requires explicit regression/review before promotion). Shipped skills live read-only in `src/skills/<name>/` (including `pris-development` and `skill-creator`) and are symlinked flat alongside `brain/skills/actions/<name>/` and `brain/skills/knowledge/<name>/` into `workspace/.claude/skills/` by `skills.sync_workspace_skills()`.

---

## 2. Config & Secrets Split

- **`brain/config/` (Tier 3, git-tracked):**
  - `agents.json`: profiles for `chat`, `voice`, `cron`, `reflect`, `consolidate` (`model`, `effort`, `subagent`).
  - `mcp_servers.json`: external MCP server commands/args/env (referencing `${ENV_VAR}` for any secret) and `subagent` flags.
  - `channels.json`: `llm.base_url`, `web`, `telegram.home_channel`, `voice` (host, port, wait_seconds, merge_seconds, confirm_seconds, openers, announce/follow_up templates with `${ENV_VAR}`), `cron.enabled`, `reflection` (`enabled`, `at`), `consolidator` (`enabled`, `cron` e.g. `"0 5 * * 0"`, thresholds & TTLs), `speech` (model/voice IDs, language), `browser.novnc_url` & `cdp_url`, `webhook`.
  - `timezone.json`: `timezone`, `session_reset`.
- **`.env` (outside `brain/`, mode `0600`):**
  - Holds all secrets: `PRIS_LLM_API_KEY`, `PRIS_TELEGRAM_BOT_TOKEN`, `PRIS_VOICE_API_KEY`, `PRIS_GROQ_API_KEY`, `PRIS_ELEVENLABS_API_KEY`, `PRIS_VNC_PASSWORD`, `PRIS_XAI_API_KEY`, `PRIS_AUTOLOGIN_JSON`, `HASS_URL`, `HASS_TOKEN`, `TRALHA_URL`, `TRALHA_API_TOKEN`, plus any webhook hook tokens (`PRIS_WEBHOOK_TOKEN_<NAME>`).
- **`pris/core/config.py`:** resolves `${VAR}` placeholders from `.env` at load time (raising `KeyError` on any missing referenced var - fail loudly), feeds all `.env` values into `secret_values()` for log/transcript scrubbing, and writes non-secret updates from `/admin#config` into `brain/config/*.json` (committed immediately under `brain.lock`) while writing secret updates atomically (`0600`) to `.env`.

---

## 3. Runtime Telemetry & Provenance Sidecar (`data/pris.db`)

Added to `pris/core/db.py` schema (WAL mode, zero frontmatter writes):

```sql
CREATE TABLE IF NOT EXISTS brain_telemetry (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path       TEXT NOT NULL,          -- brain-relative POSIX path
    is_dirty        INTEGER NOT NULL,       -- 1 = Incubating (unstaged/untracked), 0 = Baseline (HEAD)
    content_hash    TEXT NOT NULL,          -- first 12 chars of sha256 of file content at event time
    user_id         TEXT NOT NULL,
    session_id      TEXT,
    conversation_id TEXT NOT NULL,
    event_type      TEXT NOT NULL,          -- 'load' | 'invoke' | 'edit' | 'error' | 'correction'
    timestamp       REAL NOT NULL,
    outcome         TEXT,                   -- 'ok' | 'error' | 'aborted' | NULL
    retries         INTEGER NOT NULL DEFAULT 0,
    user_correction INTEGER NOT NULL DEFAULT 0,
    tokens_in       INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    duration_ms     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bt_path_hash ON brain_telemetry (file_path, content_hash, timestamp);
CREATE INDEX IF NOT EXISTS idx_bt_conv ON brain_telemetry (conversation_id);

CREATE TABLE IF NOT EXISTS brain_provenance (
    file_path       TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    source          TEXT NOT NULL,          -- 'live' | 'reflect' | 'admin'
    created_at      REAL NOT NULL,
    last_edited_at  REAL NOT NULL,
    edit_count      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (file_path, conversation_id)
);

CREATE TABLE IF NOT EXISTS brain_pins (
    file_path TEXT PRIMARY KEY,
    pinned_by TEXT NOT NULL,
    pinned_at REAL NOT NULL,
    note      TEXT
);

CREATE TABLE IF NOT EXISTS circuit_breaker_alerts (
    id            TEXT PRIMARY KEY,
    file_path     TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    is_baseline   INTEGER NOT NULL,         -- 0 = auto-reverted incubating, 1 = flagged Baseline
    reason        TEXT NOT NULL,
    failure_count INTEGER NOT NULL,
    archive_path  TEXT,                     -- path under data/brain-archive/ when auto-reverted
    status        TEXT NOT NULL,            -- 'open' | 'reverted' | 'resolved'
    created_at    REAL NOT NULL,
    resolved_by   TEXT,
    resolved_at   REAL
);

CREATE TABLE IF NOT EXISTS consolidation_runs (
    id          TEXT PRIMARY KEY,
    started_at  REAL NOT NULL,
    finished_at REAL,
    trigger     TEXT NOT NULL,              -- 'scheduled' | 'manual'
    status      TEXT NOT NULL,              -- 'running' | 'ok' | 'error'
    summary     TEXT,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS consolidation_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES consolidation_runs (id),
    file_path    TEXT NOT NULL,
    tier         TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    decision     TEXT NOT NULL,             -- 'promote' | 'incubate' | 'prune' | 'escalate'
    reason       TEXT NOT NULL,
    commit_sha   TEXT,                      -- set on promote
    archive_path TEXT,                      -- set on prune
    eval_json    TEXT,                      -- JSON A/B or regression eval report, NULL if none
    created_at   REAL NOT NULL
);
```

- **Telemetry attribution:**
  - `load`: recorded at turn start for system-prompt brain files (`SOUL.md`, `IDENTITY.md`, `MEMORY.md`, `users/<name>.md`, `prompts/*.md`).
  - `invoke`: recorded in `PostToolUse` when `Skill` loads `skills/<name>/` or `Bash` executes a script under `brain/scripts/` or `brain/skills/*/scripts/`.
  - `edit`: recorded in `PostToolUse` for `Write`/`Edit` on `brain/` paths and in post-turn diff scan for Bash-driven edits; also upserts `brain_provenance` for `(file_path, conversation_id)`.
  - Turn completion updates `outcome`, `retries`, `tokens_in`, `tokens_out`, `duration_ms` on that turn's telemetry rows.
  - `/retry` or mid-turn `/stop` marks `user_correction = 1` on the previous turn's telemetry rows.
- **Content hash:** `sha256(bytes)[:12]` for files (or deterministic tree hash for a skill directory) lets the circuit-breaker and consolidator scope metrics strictly to the *current* incubating revision.

---

## 4. Git Isolation, Locking & Safety Net

- **Repo-level lock (`brain.lock`):** combines `threading.RLock` with `fcntl.flock` on `data/brain.lock`. Held **only** around fast git/filesystem operations (never across LLM calls, tool execution, or A/B evals).
- **Dual-layer git boundary:**
  1. `PreToolUse` on `Bash`: inspects the command; denies any mutating `git` subcommand (`commit`, `reset`, `checkout`, `restore`, `clean`, `add`, `rm`, `mv`, `rebase`, `merge`, `stash`, `revert`, `branch`, `tag`, `push`, `pull`) targeting `brain/` or executed with `cwd` inside `brain/`. Also denies any shell command writing directly to `brain/.git/` or `brain/{rules,hooks,config}/`.
  2. `PreToolUse` on `Write` / `Edit`: denies any path classified as `forbidden` (`brain/.git/**`) or `tier3` (`rules/`, `hooks/`, `config/`), returning a clear error telling the agent to use `propose_brain_change` for Tier 3.
  3. Managed `brain/.git/hooks/pre-commit`: verifies `PRIS_GIT_WRITE_TOKEN` matches the process-internal token injected exclusively by `pris.core.brain` under `brain.lock` (never present in agent `child_env`).
- **Post-turn safety net (`runtime._gate_brain`, under `brain.lock`):**
  1. Verifies `HEAD` SHA equals the pre-turn `HEAD` SHA recorded when the turn started (accounting for any admin/consolidator commits that occurred under `brain.lock` during the turn via a monotonic `brain.head_generation` counter). Any out-of-band `HEAD` change logs an error and alerts admins.
  2. Reverts **only** dirty/untracked files in `tier3` or `forbidden` paths (never touching concurrent Tier 1/2 incubating edits).
  3. Syncs `workspace/.claude/skills/` symlinks if any skill directory changed.

---

## 5. The 4-Stage Self-Learning Lifecycle

### Stage 1: Capture (Live Sessions + Nightly Reflection)
- **Live sessions:** edit Tier 1 & Tier 2 files directly in place (unstaged/untracked). For Tier 3 (`rules/`, `hooks/`, `config/`), call MCP tool `propose_brain_change(title, summary, files)` -> creates `data/proposals/<id>/manifest.json` (with `id`, `title`, `summary`, `conversation_id`, `user_id`, `created_at`, `files`) + proposed file copies.
- **Nightly reflection:** runs at `reflection.at` daily, exports the day's transcripts to `work/transcripts.md`, writes **unstaged** incubating edits to `MEMORY.md`, `memory/`, `users/`, and `skills/` (never committing, never touching Tier 3), and logs `brain_provenance(source='reflect')` referencing the day's originating conversations.

### Stage 2: Incubate & Circuit-Breaker (Continuous)
- After each turn, `circuit_breaker.check_turn(conversation_id)` inspects **only files that were explicitly invoked or executed** in that turn (`skills/<name>/` via `Skill` or `scripts/` / `skills/*/scripts/` via `Bash`).
- Passively always-loaded files (`MEMORY.md`, `memory/`, `users/`, `prompts/`, `SOUL.md`, `IDENTITY.md`) are **never** auto-reverted by the circuit-breaker on generic turn failures/stops.
- Thresholds (configurable in `brain/config/channels.json`): window `24h`, min failures `3`, failure rate `> 50%` on the current `content_hash`, and not pinned in `brain_pins`:
  - **Incubating (`is_dirty = 1`):** acquire `brain.lock`, re-verify `content_hash`, archive diff/files + metadata JSON to `data/brain-archive/<ts>-breaker-<slug>/`, restore/remove the file, sync workspace skill symlinks, insert `circuit_breaker_alerts(status='reverted')`, notify admins on Telegram.
  - **Baseline (`is_dirty = 0`):** never auto-reverted. Insert `circuit_breaker_alerts(is_baseline=1, status='open')` and notify admins on Telegram.

### Stage 3: Consolidate & Promote (Automated Weekly Job)
Orchestrated by `pris/core/consolidator.py` (scheduled via `channels.json["consolidator"]`, also runnable via `POST /api/admin/consolidator/run`):

1. **Snapshot (under `brain.lock`, released immediately):** gather `git status --porcelain`, `git diff`, current `content_hash` per dirty/untracked target, sidecar telemetry for each `(file_path, content_hash)`, `brain_provenance`, and `brain_pins`.
2. **Per-artifact evaluation (NO lock held during LLM calls or worktree evals):**
   - **`SOUL.md` / `IDENTITY.md`:** always `escalate` (human-approve only).
   - **Prune:** not pinned, AND (`age >= ttl_days` [default 14] with `< 2` positive uses OR net-negative outcome). Re-acquire `brain.lock`, verify `content_hash` unchanged (skip if modified concurrently), archive patch/files + telemetry to `data/brain-archive/<ts>-prune-<slug>/`, restore/delete, sync workspace symlinks.
   - **Keep Incubating:** `age < min_age_days` [default 2] or insufficient signal without negative outcomes.
   - **Promote:** meets thresholds (`uses >= 3`, `pass_rate >= 0.80`, zero open circuit-breaker alerts):
     - **Brand-new skill (untracked `skills/<name>/`):**
       1. Read unstaged draft + originating session transcripts from `brain_provenance`.
       2. Run a scoped rebuild turn using the shipped `skill-creator` skill (`src/skills/skill-creator/SKILL.md`) to synthesize a clean `SKILL.md` (plus any scripts/references) and `evals/evals.json` (3–5 test cases with rubric assertions) directly into a staging dir - never overwriting the live working tree.
       3. Create two isolated `git worktree`s under `data/worktrees/<run_id>/{baseline,candidate}` from `HEAD`:
          - `baseline`: pure `HEAD` (clean, no unrelated incubating files).
          - `candidate`: `HEAD` + only the rebuilt `skills/<name>/`.
       4. Run A/B evals in both worktrees using sandboxed turns (no live HA/Telegram/external mutations).
          - *External side-effect skills* (whose core action requires live HA/Telegram/external APIs): evals test dry-run/tool-selection & argument correctness assertions; if the skill cannot be meaningfully verified without live side effects, mark `escalate` with the rebuilt draft attached.
       5. Compare candidate vs baseline (pass rate, tokens, duration). If candidate clearly outperforms baseline: acquire `brain.lock`, re-verify the live draft's `content_hash` hasn't changed during the run (if changed, skip until next run), copy rebuilt `skills/<name>/` (including `evals/`) into `brain/`, stage only `skills/<name>/`, commit with structured evidence message, sync workspace symlinks. If borderline -> `escalate`.
     - **Edits to existing skills / Tier 2 (`skills/*/scripts/`, `scripts/`, `prompts/`, `subagents/`):**
       - If the skill/target has committed `evals/`: run regression evals in a clean candidate worktree (`HEAD` + only that target's diff); commit under `brain.lock` (after `content_hash` re-check) only on zero regressions, else `escalate`.
       - *Legacy skills without `evals/`*: generate starter `evals/evals.json` via `skill-creator` and run them, or `escalate` to human if side-effect-only.
     - **Tier 1 memory/profiles (`MEMORY.md`, `memory/*.md`, `users/*.md`):**
       - Run scoped hygiene turn (`prompts/consolidate-memory.md`) to deduplicate, keep concise, and check for contradictions against `HEAD`. Contradictions -> `escalate`; otherwise acquire `brain.lock`, verify `content_hash` unchanged, write cleaned content, commit with evidence.
3. **Cleanup & Digest:** always remove `data/worktrees/<run_id>` in `finally`. Record `consolidation_runs` + `consolidation_items` (with `eval_json`) in `pris.db`. Send weekly digest (promoted, pruned, escalated, pending Tier 3 proposals, still incubating) to admins on Telegram.

---

## 6. Admin Panel Governance (`pris/channels/web/admin.py` + `admin.js`)

- **Unified Inbox (`#inbox`):**
  - **Top section - Tier 3 Proposals:** lists `data/proposals/<id>/` with title, summary, originating session link, and side-by-side diff (`HEAD` vs proposed). **Approve** copies files into `brain/` under `brain.lock` and commits immediately (`admin (<name>): approve proposal <id>`). **Reject** archives to `data/brain-archive/` and deletes the proposal.
  - **Bottom section - Incubating Changes (Unstaged & Untracked):** grouped by tier (`Tier 1`, `Tier 2`, `Human-only`), showing sidecar telemetry badges (`uses`, `pass rate`, `avg duration`, `age`, `provenance sessions`, `pinned` badge, circuit-breaker alerts). Side-by-side diff viewer (`HEAD` vs working tree, reusing `createDiffView`) with:
    - **Approve & Commit** (single file or batch-selected files; commits only selected paths under `brain.lock`).
    - **Edit & Commit** (edit right pane and commit directly).
    - **Discard & Archive** (snapshots to `data/brain-archive/`, then restores/removes).
    - **Pin / Unpin** (toggles `brain_pins`).
- **Audit Log & History (`#brain`):** committed git history, weekly consolidation runs with expandable `eval_json` A/B reports, circuit-breaker alert history (with Resolve button for Baseline alerts), archive list, and one-click `git revert`.
- **Direct Admin Edits (`#prompts`, `#memory`, `#skills`, `#users`, `#config`):** every admin save acquires `brain.lock` and commits immediately as `admin (<name>): ...` (and updates `.env` atomically for secret fields in `#config`), so admin edits are never treated as agent experiments.
- **Simplified `#users`:** lists accounts with `name`, `telegram_id`, `is_admin` toggle, linked web sessions (sign-out), and profile editor (`brain/users/<name>.md`).

---

## 7. Migration & Testing

### Live Migration (one-time at deploy, after `/root/backup/run.sh`)
1. Stop `pris.service` (confirm 0 active turns) and run `/root/backup/run.sh`; verify snapshot contains `/root/pris`.
2. Move `brain/USER.md` -> `brain/users/emi.md`. (Skills are already flat in `brain/skills/<name>/`: the approved/learned/proposals/archive tiers were removed in commit `7979ced`, 2026-12-07.)
3. Split `config.json` into `brain/config/{agents,mcp_servers,channels,timezone}.json` + `.env` (mode `0600`), then remove `config.json`.
4. Migrate `pris.db`: update `emi`'s `profile_path` to `users/emi.md` and create the new sidecar tables (`users.is_admin` is already in place).
5. Install `brain/.git/hooks/pre-commit`, commit the migrated baseline in `brain/`, sync `workspace/.claude/skills/`, start `pris.service`, and verify `/healthz`, `#inbox`, `#users`, and Telegram polling.

### Test Suite (`src/tests/`, run with `pytest`)
- `test_brain_tiers.py`: tier classification (`forbidden`, `tier3`, `tier2`, `tier1`), `skills/*/scripts/**`, `SOUL.md`/`IDENTITY.md` `human_only`.
- `test_git_guard.py`: `PreToolUse` Bash/Write/Edit enforcement, `pre-commit` hook token verification, `HEAD` tamper detection, concurrent `brain.lock`.
- `test_config_split.py`: `${ENV_VAR}` resolution, missing-var fail-loudly, `.env` atomic `0600` updates, secret scrubbing.
- `test_telemetry_and_breaker.py`: `content_hash` attribution, multi-row `brain_provenance`, circuit-breaker auto-revert + archive for invoked incubating skills/scripts, no auto-revert for passively loaded files, flag-only for Baseline files.
- `test_consolidator.py`: promote/incubate/prune/escalate decisions, `SOUL.md`/`IDENTITY.md` escalation, clean `HEAD` vs candidate `git worktree` A/B isolation (stubbed LLM), `content_hash` race skip, non-destructive prune archive.
- `test_admin_api.py`: `is_admin` auth, `#inbox` whole-file/batch commit, edit-and-commit, discard-and-archive, pin, Tier 3 proposal approve/reject, direct admin commits.

---

## 8. Four Build Milestones

1. **Milestone 1 - Core Brain, Tiers, Config Split & Simplified Auth:** `brain_tiers.py`, `brain/config/*.json` + `.env` secret resolution, removing `/undo` (keeping conversation-only `/retry`; `is_admin` auth is already in place), `brain.lock`, dual-layer git guard + `pre-commit` hook, `data/proposals/` + `propose_brain_change`, and `pytest` setup.
2. **Milestone 2 - Telemetry Sidecar, Unstaged Nightly Reflection & Circuit-Breaker:** SQLite sidecar tables (`brain_telemetry`, `brain_provenance`, `brain_pins`, `circuit_breaker_alerts`), capture hooks in `agent.py`/`runtime.py`, unstaged nightly reflection with provenance, continuous circuit-breaker for invoked skills/scripts with non-destructive archiving to `data/brain-archive/`.
3. **Milestone 3 - Weekly Consolidator & Worktree A/B Evals:** shipped `src/skills/skill-creator/SKILL.md`, `pris/core/consolidator.py`, clean `HEAD` vs candidate `git worktree` A/B evals (with side-effect & legacy-skill handling), memory hygiene pass, `content_hash` lock re-verification, structured commits, and weekly Telegram digest.
4. **Milestone 4 - Admin Governance UI & Live Deploy:** unified `#inbox` (Tier 3 Proposals + Incubating files with telemetry badges, single/batch commit, edit & commit, discard/archive, pin), `#brain` consolidation/eval reports & revert, simplified `#users`, Playwright UI checks, and live migration with full pre-deploy backup.
