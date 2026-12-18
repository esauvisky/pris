---
name: prompt-doctor
description: Use when the scheduled prompt health check runs, or when asked to audit Pris's prompts, brain files, profiles and skills for contradictions, duplicates, stale, misplaced, wrong or exaggerated information.
---

# Prompt doctor

Audits every prompt surface Pris loads and reports what is wrong. **Report only:** never edit a file in the brain or in `$PRIS_ROOT/src`, never commit, never discard. The person reading the report decides what to change.

Surfaces: shipped prompts (`src/prompts/`), brain overrides and slots (`brain/prompts/`), `SOUL.md`, `IDENTITY.md`, `MEMORY.md`, `brain/users/*.md`, every brain and shipped skill, and the prompts of enabled cron jobs.

## Checks

| # | Check | Done by |
|---|---|---|
| 1 | `{{placeholder}}` with no value from the code (KeyError at load), or a value no prompt uses | script |
| 2 | brain override hiding later changes of the shipped prompt it replaces | script |
| 3 | prompt files no code loads, `load_prompt` names with no file | script |
| 4 | references to paths, skills or related skills that do not exist | script, then triage |
| 5 | device or external ids the deployment's own tools say do not exist | review |
| 6 | skill frontmatter (name, description) and actions/knowledge category | script + review |
| 7 | token size and growth of always-loaded files | script |
| 8 | secrets and personal data in plain text | script, then triage |
| 9 | Portuguese prose and em/en dashes in prompts | script, then triage |
| 10 | cron jobs loading missing skills, failing, or delivering to deleted topics | script |
| 11 | contradictions between layers | review |
| 12 | duplicated facts | review |
| 13 | misplaced information | review |
| 14 | stale, time-bound information | review |
| 15 | exaggerated or unverifiable claims | review |
| 16 | facts checked against this host (read-only commands) | review |
| 17 | weak instructions | review |
| 18 | overlapping or step-describing skill descriptions, unused skills | review |
| 19 | translation damage | review |
| 20 | authority granted on spoofable signals, conflicting limits | review |
| 21 | instructions to fall back silently or swallow errors | review |
| 22 | conflicting tone and persona rules | review |
| 23 | quality of what changed in the brain in the last 7 days | review |
| 24 | brain content worth shipping to every installation (Ship or Split) | review |
| 25 | household details leaked into shipped source | script + review |

Every review finding is checked by an independent skeptic before it is reported.

## Run

1. Static checks, saved for the workflow:
   ```bash
   SKILL_DIR="$(realpath "$PRIS_WORKSPACE/.claude/skills/prompt-doctor")"
   python "$SKILL_DIR/scripts/static_checks.py" > "$PRIS_WORK_DIR/doctor-static.json"
   ```
   A traceback here is the result: report it as the run's failure and stop.
2. Call the `Workflow` tool once with `scriptPath` = `$SKILL_DIR/scripts/doctor.workflow.js` (the absolute path printed by `realpath`) and `args` = the whole JSON object from `doctor-static.json`, passed as a JSON value, not as a string.
3. The workflow runs in the background. End your reply at once with one line saying the audit is running. Do not wait, poll or sleep: you are woken in the same turn with its result.
4. When woken, write the report and reply with it (format below). If the workflow failed, say so with its error. If `failed` lists reviewers, name them in the report as not covered.

## Report

Write the full report to `$PRIS_OUT_DIR/prompt-doctor-<YYYY-MM-DD>.md` (sent as a document), in English:
- a header line with the date and the counts per severity;
- findings grouped by severity (error, warn, info), then by file; one bullet each: `file:line`, check number, title, evidence in one quote, suggestion; mark findings with `unverified: true` as unverified;
- check 24 last, as its own section: Ship and Split candidates with the target in `src` and the exact text;
- the token budget table (file, tokens, change since the last run).

The final message is a short summary: the counts, the five most severe findings as one line each, and that the full report is attached. No findings is a valid result: say so in one line.
