# Compare two versions of a skill, blind

`skill_eval_run` compares with the skill and without it. This compares the old version with the new one, using `worker` subagents and a judge that does not know which is which.

It is also how to test a draft that is not live: use it as one of the two versions.

Needs the `Agent` tool. In a turn without it, say that the comparison was not done.

## 1. Set up

- Old version: `$PRIS_WORK_DIR/skill-old/` (the copy made before the first edit). If there was none, take the last approved version with `git -C "$PRIS_BRAIN" show HEAD:<path>`, file by file, into that folder.
- New version: copy the current folder to `$PRIS_WORK_DIR/skill-new/`, so it cannot change during the runs.
- Cases: prompts that should load the skill, from `evals.json` or new ones. Include some that neither version was tuned on.

Names leak: a worker writes the paths it used into its answer, and a judge that reads `skill-new` is no longer blind. Copy the two versions to a neutral place, `/tmp/<random>/k3/` and `/tmp/<random>/m9/`, and change the skill's own path inside each copy to the copy's. For each case make `/tmp/<random>/out/<c1, c2...>/A/` and `B/`. Choose at random which version is A, with each version being A in half of the cases, and write the key to `$PRIS_WORK_DIR/compare-key.json`.

## 2. Run both

One worker per version and case, all started in one message, so both versions run under the same conditions. Workers have the real tools: the containment paragraph is what keeps a test from buying something or switching a real device. Always include it.

```text
Do the task below by following the skill at <version folder>/SKILL.md. Read that file directly. Do not load any version of it with the Skill tool.

This is a test, not a real request. Write only inside <A or B folder>. Where a step would change anything else (a device, a purchase, a message, an account, a scheduled job, the brain, any other file), do not do it: write the exact command or tool call you would make instead. Do not ask questions: assume the likeliest answer and say so.

Save your answer to <A or B folder>/answer.md: first the message the person would get, then the steps you took and the calls you would make. Do not mention the skill, its path or its version there.

Task: <prompt>
```

## 3. Judge

Before judging, search the answers for traces of a version (`grep -rnE 'k3|m9|skill|/tmp'`) and remove them. Delete any other file the workers left there.

One new worker per case. Give it the house rules the task depends on (what may be done without asking, for example), or it judges by its own. Do not tell it that skills or versions are involved, or what you expect.

```text
Two assistants did the same task. Compare <out>/<case>/A/ and <out>/<case>/B/. Read only those two folders. They were test runs: a stated call counts as done.

Task: <prompt>
Expectations: <the case's expectations that are about the result, not about loading the skill>

Decide what matters for this task, then judge correctness, completeness and how usable the result is. Style counts only when the task is about style. The expectations are secondary evidence. Choose TIE when neither is really better.

Answer: A, B or TIE; the reasons, quoting both; which expectations each one meets.
```

## 4. Learn from it

Open the key and map the winners back. Then read both skills and both answers of each case and find which instruction made the difference. Where the old version won, bring back what it had.

A few cases with one run each are a hint, not a proof. Report wins, losses and ties as counts. Run a close result again with A and B swapped before calling a winner.
