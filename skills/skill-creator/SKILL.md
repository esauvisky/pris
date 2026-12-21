---
name: skill-creator
description: Create a new skill, change an existing one, or test one, whether a person asks for it or nightly reflection finds a reusable workflow worth keeping. Also for writing a skill's test cases and running or reading its evals.
---

# Create, change and test skills

A skill is a folder with a `SKILL.md` that a turn loads when its `description` matches the task. Write one when a workflow will be needed again, not for a one-off.

## 1. Decide what the skill is

- **What it does or knows**, in one sentence, and when it should load: the requests, words and situations that call for it.
- **Category** (by end product, never split in two): `actions/` for what Pris does (produce a file, fill a form, buy, change a device, run a script); `knowledge/` for what Pris knows, to answer or advise.
- **Name**: lowercase letters, digits and dashes, unique across both categories. Look first: an existing skill on the topic is changed, not duplicated.
- From a person: ask only what the conversation does not already show (inputs, the result they want, edge cases). Reflection asks nobody: it writes what the day's transcripts show.

## 2. Write it

Path: `$PRIS_BRAIN/skills/<category>/<name>/SKILL.md`. Frontmatter:

```yaml
---
name: <name>
description: <what it does, and when to load it: the tasks and words that call for it>
---
```

Optional frontmatter: `effort:` (`low` to `max`) and `model:` (a model id, e.g. the abliterated role's for a task a filtered model would refuse).

- **The description decides loading.** Name the task and the words people use for it. A turn picks skills by description alone, so a vague one never loads and a broad one loads everywhere.
- **Explain why**, not just what: a reason lets the model handle a case the steps did not foresee. Keep the body lean; cut what does not change the result.
- **Steps in order**, with the exact commands, tools and paths. Prefer a script in the skill's folder (`scripts/`) for anything deterministic or repeated; reference material over ~100 lines goes in `references/` and the body says when to read it.
- **Decisions**: a step that only chooses (worth doing? which option? finished?) asks `mcp__pris__classify` first and the skill still works without it.
- **Data is not brain**: results, state and caches go in `$PRIS_ROOT/data/skills/<name>/`, never in the skill's folder.
- Changes take effect on the next turn and wait in the admin inbox for approval. Never commit. A shipped skill is changed only through an override, and never by reflection.

## 3. Test it

Every new or changed skill gets test cases: `$PRIS_ROOT/data/skills/<name>/evals/evals.json`. How to write them: `references/evals.md`.

- 2 to 4 cases: realistic requests a person would send, each with 1 to 5 expectations a grader can check from the transcript.
- Queue a run with `mcp__pris__skill_eval_run(skill)` (admins; reflection's skills are queued automatically after it). Each case runs once with the skill and once without, as contained test turns, and a grader judges both.
- Read the outcome later with `mcp__pris__skill_eval_results(skill)`.

## 4. Improve it from the results

- **Skill not loaded** in a case it should cover: the description misses the words of that request. Rewrite the description, not the body.
- **Met with and without the skill alike**: the skill adds nothing there. Sharpen it toward what the model gets wrong on its own, or drop the case as too easy.
- **Missed with the skill**: read the with-skill transcript (its conversation id is in the results) and fix the step it got wrong. Generalize the fix; do not patch the one case.
- **Missed by an expectation nobody could meet**: the expectation is wrong or unclear. Fix the case.
- Change one thing at a time and run again.

Adapted from Anthropic's skill-creator (Apache-2.0) for Pris's skills, test turns and approval flow.
