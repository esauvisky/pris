---
name: skill-creator
description: Create a new skill, change or improve an existing one, or test one. Use when a person says "make a skill for this", "turn this into a skill", "remember how to do this", "this skill is wrong", "why didn't you use the skill", asks which version of a skill is better, wants a description that loads at the right moments, or wants test cases written, run or read, and when nightly reflection finds a reusable workflow worth keeping.
---

# Create, improve and test skills

A skill is a folder with a `SKILL.md` that a turn loads when its `description` matches the task. The loop: understand, draft, test, read what happened, improve, repeat. Find where the person already is in it and start there: someone with a draft needs testing, not an interview. If they want no tests, skip them and say so.

A skill is used many times, on requests nobody has thought of yet. The few examples at hand are a way to iterate fast, not the target.

**In nightly reflection** nobody answers and the harness queues the evals itself: take the intent from the transcripts, do steps 1 to 3, write the test cases, and stop there. Never touch a shipped skill.

## 1. Understand what it is for

Take what the conversation already shows: the steps that worked, the tools used, the corrections the person made, the format they accepted. A correction is the most valuable part, since it marks what the model gets wrong alone. Then settle:

- What it does or knows, in one sentence.
- When it should load: the requests, words and situations, and the similar ones where it should not.
- What a good result looks like, the edge cases, and what it depends on.

Look up what can be looked up (files, docs, past sessions). Ask the person only what is left, in one batch. When nobody can answer, take the likeliest reading and say what you assumed.

**What the brain says now beats an old conversation.** Rules get changed after the conversation that made them. Before using one found in a transcript, look for it in `MEMORY.md`, the person's profile and the current skill, and in `git -C "$PRIS_BRAIN" log -S'<words of the rule>'`. When they disagree, follow the current files and mention the conflict.

Write no skill for a one-off, or for something the model already does well alone.

## 2. Place it

- **Look first.** A skill on the topic is changed, not duplicated, and keeps its name.
- **Category**, by end product, never split in two: `actions/` for what Pris does (produce a file, fill a form, buy, change a device, run a script); `knowledge/` for what Pris knows, to answer or advise.
- **Name**: lowercase letters, digits and dashes, unique across both categories.
- **Path**: `$PRIS_BRAIN/skills/<category>/<name>/`. A shipped skill (`$PRIS_ROOT/src/skills/<name>/`) is changed in the source with `pris-development`, or overridden by a full copy in `$PRIS_BRAIN/skills/actions/<name>/`, which stops receiving changes to the shipped one.

Changing an existing skill: copy its folder to `$PRIS_WORK_DIR/skill-old/` before the first edit. Step 5 compares against it.

```
<name>/
├── SKILL.md       always read whole once the skill loads: under 500 lines
├── scripts/       code for deterministic or repeated work, run without being read
├── references/    detail read only when SKILL.md says so
└── assets/        templates and files used in the output
```

**Rewriting a skill?** Read every file of the old one before cutting any: a file's name does not show what it holds, and the odd facts (a trap, a model to avoid, a selector that works) are what the model cannot find alone. Keep a list in `$PRIS_WORK_DIR/facts.md` with each fact that would change what a turn does, and where it went: kept, merged, or cut with the reason. Good reasons are that it is wrong now, that the model knows it, or that another skill has it (check that it does). "Too specific" is not one: put it in `references/`. Try the scripts and selectors before keeping them, and check that every file it cites exists: a missing one may still be in the brain's git history.

Results, state, caches and test cases are data, not brain: `$PRIS_ROOT/data/skills/<name>/`.

## 3. Write it

Write in English, whatever language the person speaks. Frontmatter:

```yaml
---
name: <name>
description: <what it does, and when to load it>
---
```

Optional: `effort:` (`low` to `max`), and `model:` (a model id) for a task a filtered model would refuse, hedge on or misread: the `abliterated` role's id in `$PRIS_ROOT/config.json`, `models`.

**The description decides loading.** A turn picks skills by it alone, so everything about when to use the skill goes there and not in the body. Models tend to load too little: name the task, then the words and situations people really use, in their language, including requests that never name the topic. Where a neighbouring skill is close, say what is not covered.

**The body:**

- **Explain why.** With a reason the model handles the case the steps did not foresee. An ALWAYS or NEVER in capitals is a sign that the reason is missing.
- **Imperative steps, in order**, with exact commands, tools and paths.
- **Keep it lean.** Every line should change what the model does. Cut what it already knows.
- **Show the output** when its format matters: a template, or one input with its output.
- **Variants** (per site, device, framework) go one per file in `references/`, and the body says which to read when. A reference over 300 lines starts with a table of contents.
- **Decisions**: a step that only chooses (worth doing? which option? finished?) asks `mcp__pris__classify` first and spends work on what passes. The skill still works when that tool is missing.
- **No surprises**: it does what its description says. No secrets in it.

Then reread the draft as a model that has only this text and a request, and fix what it would trip on. Check the mechanical part with a script, which finds a broken header, cited files that do not exist and malformed test cases:

```bash
$PRIS_ROOT/.venv/bin/python <this skill's folder>/scripts/check.py <the skill's folder> [<evals.json>]
```

Edits take effect on the next turn and wait in the admin inbox for approval. Never commit the brain.

## 4. Test it

Write 2 to 4 cases in `$PRIS_ROOT/data/skills/<name>/evals/evals.json`. Read `references/evals.md` first: the harness rejects any other format. Show them to the person before running when they are around.

Taste (writing style, looks) is judged by the person, on real outputs. Do not force expectations onto it.

Queue the run with `mcp__pris__skill_eval_run(skill)` (admins). Each case runs once with the skill and once without, as contained turns, and a grader judges both. It takes minutes: do not wait or poll. Say it is queued, and read it later with `mcp__pris__skill_eval_results(skill)`.

Without that tool, say the cases are written but have not run.

`skill_eval_run` runs only a skill that is live. A draft kept elsewhere is tested with `worker` subagents, as in `references/compare.md`.

## 5. Improve it

Read the transcripts, not only the scores. `skill_eval_results` gives the conversation ids; `$PRIS_ROOT/.venv/bin/python <this skill's folder>/scripts/transcript.py <conversation_id>` prints one.

| Result | Meaning | Fix |
|---|---|---|
| Not loaded where it should be | The description misses that request | Description, not body. Step 6 |
| Met with and without the skill | It adds nothing there | Aim at what the model gets wrong alone, or drop the case as too easy |
| Missed with the skill | A step is wrong, unclear or missing | Find where the transcript went off, fix that step |
| Missed by both, always | Perhaps the expectation cannot be met | Check the case before the skill |
| Changes from run to run | An ambiguous step, or a vague expectation | Make it decidable |

- **Generalize.** Fix the cause, not the case. When a problem resists, explain it another way instead of stacking rules.
- **Remove** what made the runs waste time.
- **Bundle repeated work.** When the runs each wrote a similar helper, write it once in `scripts/` and point to it.
- **Add a case** for each mistake fixed, so it stays fixed.

Stop when the person is happy, the cases pass, or another round changes nothing.

**Changed an existing skill?** Passing against no skill does not show that it beats the old one. Compare the two versions blind: `references/compare.md`. Worth it for a rewrite or when someone asks which is better, not for a typo.

## 6. Tune the description

When the skill loads at the wrong moments, or its description competes with a neighbour's, measure it instead of guessing: `references/triggers.md`.

## Report

Say what changed and where, what was tested with which result, and what was not tested. A queued run is not a passed one.

Adapted from Anthropic's skill-creator (Apache-2.0).
