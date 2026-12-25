# Compare two versions of a skill, blind

`skill_eval_run` compares with the skill and without it. This compares the old version with the new one, using `worker` subagents and a judge that does not know which is which.

Needs the `Agent` tool. In a turn without it, say that the comparison was not done.

## 1. Set up

- Old version: `$PRIS_WORK_DIR/skill-old/` (the copy made before the first edit). If there was none, take the last approved version with `git -C "$PRIS_BRAIN" show HEAD:<path>`, file by file, into that folder.
- New version: copy the current folder to `$PRIS_WORK_DIR/skill-new/`, so it cannot change during the runs.
- Cases: the prompts of `evals.json` that should load the skill.

For each case, make `$PRIS_WORK_DIR/compare/<case>/A/` and `B/`, and pick by coin toss (`shuf -n1 -e old new`) which version is A. Write the key to `$PRIS_WORK_DIR/compare-key.json`, outside the folder the judge sees.

## 2. Run both

One worker per version and case, all started in one message, so both versions run under the same conditions. Workers have the real tools: the containment paragraph is what keeps a test from buying something or switching a real device. Always include it.

```text
Do the task below by following the skill at <version folder>/SKILL.md. Read that file directly. Do not load any version of it with the Skill tool.

This is a test, not a real request. Write only inside <A or B folder>. Where a step would change anything else (a device, a purchase, a message, an account, a scheduled job, the brain, any other file), do not do it: write the exact command or tool call you would make instead. Do not ask questions: assume the likeliest answer and say so.

Save your answer to <A or B folder>/answer.md, with the steps you took and the calls you would make. Do not mention the skill, its path or its version there.

Task: <prompt>
```

## 3. Judge

One new worker per case. Do not tell it that skills or versions are involved, or what you expect.

```text
Two assistants did the same task. Compare <case>/A/ and <case>/B/. Read only those two folders. They were test runs: a stated call counts as done.

Task: <prompt>
Expectations: <the case's expectations that are about the result, not about loading the skill>

Decide what matters for this task, then judge correctness, completeness and how usable the result is. Style counts only when the task is about style. The expectations are secondary evidence. Choose TIE when neither is really better.

Answer: A, B or TIE; the reasons, quoting both; which expectations each one meets.
```

## 4. Learn from it

Open the key and map the winners back. Then read both skills and both answers of each case and find which instruction made the difference. Where the old version won, bring back what it had.

A few cases with one run each are a hint, not a proof. Report wins, losses and ties as counts. Run a close result again with A and B swapped before calling a winner.
