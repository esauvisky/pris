---
name: prompt-doctor
description: Use when the scheduled prompt health check runs, or when asked to audit Pris's prompts, brain files, profiles and skills for contradictions, duplicates, stale, misplaced, wrong or exaggerated information.
---

# Prompt doctor

Audits every prompt surface Pris loads and reports what is wrong. Two modes, chosen by the turn's prompt:
- **Report** (the weekly cron job, or any prompt that does not say interactive): never edit a file in the brain or in `$PRIS_ROOT/src`, never commit, never discard. The person reading the report decides what to change.
- **Interactive** (the prompt says interactive, as `/doctor` does): the report, then the fix loop below.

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

Every review finding goes to an independent skeptic; one the skeptic refutes is dropped, and one whose skeptic fails is reported marked unverified.

## Run

1. Static checks, saved for the workflow:
   ```bash
   SKILL_DIR="$(realpath "$PRIS_WORKSPACE/.claude/skills/prompt-doctor")"
   python "$SKILL_DIR/scripts/static_checks.py" > "$PRIS_WORK_DIR/doctor-static.json"
   ```
   A traceback here is the result: report it as the run's failure and stop.
2. Call the `Workflow` tool once with `scriptPath` = `$SKILL_DIR/scripts/doctor.workflow.js` (the absolute path printed by `realpath`) and `args` = the whole JSON object from `doctor-static.json`, passed as a JSON value, not as a string.
3. The workflow runs in the background. End your reply at once with one line saying the audit is running. Do not wait, poll or sleep: you are woken in the same turn with its result.
4. When woken, save the structured run and write the report with `save_report.py` (format below), then reply with the summary in report mode or go on with the fix loop in interactive mode. If the workflow failed, say so with its error. If `failed` lists reviewers, name them in the report as not covered.

## Report

Write the workflow result (`{failed, findings}`, with exact duplicates merged) to `$PRIS_WORK_DIR/doctor-workflow.json`, then run:
```bash
python "$SKILL_DIR/scripts/save_report.py" \
  --workflow "$PRIS_WORK_DIR/doctor-workflow.json" \
  --static "$PRIS_WORK_DIR/doctor-static.json" \
  --out "$PRIS_OUT_DIR/prompt-doctor-$(date +%F).md" \
  --source cron
```
(Use `--source manual` when not running from cron.) `save_report.py` persists the structured run to `$PRIS_ROOT/data/prompt-doctor/runs/` (applying active suppressions), writes `$PRIS_OUT_DIR/prompt-doctor-<YYYY-MM-DD>.md` (sent as a document), and prints JSON with `run_id`, `counts`, `top5`, and `admin_url`.

In report mode the final message is a short summary: the counts, the five most severe open findings as one line each (with their numbers), that the full report is attached, and the `admin_url` link (when present) to triage and apply fixes individually in the admin `#doctor` page. No findings is a valid result: say so in one line.

## Interactive fix loop

1. Write the full report file as above (it is delivered when the turn ends).
2. Ask with `mcp__pris__ask_user`, the numbered list inside the question so it shows where the person is (text you write between tool calls is not shown on Telegram): one line each, number, severity, `file:line`, title, suggestion, then "which should I fix? numbers and ranges (`1 3 7-9`), `all`, or `none`". Options: `all`, `errors only`, `none`. Keep the question under 3500 characters: when the list is longer, put the error and warn findings in it and say how many info findings are only in the report.
3. Apply exactly the chosen ones, most severe first:
   - brain files: edit them; they stay uncommitted and wait in the admin `#inbox`, like any turn's change;
   - files under `$PRIS_ROOT/src`: load the `pris-development` skill and follow it (edit, run the suite, commit);
   - a finding whose fix needs a choice the report does not settle (which of two contradicting facts is true, where a fact's canonical home is): ask with `ask_user` before editing that one;
   - the database (cron jobs): use the `cron_*` tools.
4. Reply with what changed, one line per finding: number, file, the change. List what waits in `#inbox` and the src commits. Findings not chosen stay in the report.
5. If `ask_user` times out, end the turn with the list and say that replying with the numbers in this session continues the fix.
