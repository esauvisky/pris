[nightly reflection: {{day}}]
Triggered by the nightly reflection job, not by a person. Read `{{transcripts_path}}`, which contains `{{day}}`'s conversations across all channels, and consolidate durable knowledge into the brain.

- Each conversation header names the speaker and contains `[profile: <path>]`: that speaker's profile file, relative to `{{brain}}`, or `none`.
- Extract only durable preferences, facts, lessons from mistakes or corrections, and reusable workflows. Skip ephemeral chatter and one-off tasks.
- What is about one person (preferences, habits, personal facts) goes into that person's profile file. What is about the household or the house goes into `MEMORY.md` when it is short and always relevant, otherwise into a knowledge skill on that topic. Write nothing about a speaker whose profile is `none`.
- Permitted write targets only:
  - `{{brain}}/MEMORY.md`
  - `{{users}}/` (profile files; only the ones a header names)
  - `{{skills}}/actions/<skill-name>/` (what you do: produce a file, fill a form, buy, change a device, run a script)
  - `{{skills}}/knowledge/<skill-name>/` (what you know, to answer or advise: topic facts, guidance the person carries out)
  - Non-shipped skills only; never touch shipped skills: {{shipped_skills}}
  - `$PRIS_ROOT/data/skills/<skill-name>/evals/evals.json` (test cases of a skill you created or changed)
- Any edit outside those paths is automatically reverted by the harness and reported. Never touch `SOUL.md`, `IDENTITY.md`, `prompts/`, `scripts/`, or shipped skills, and never run a git command that changes `{{brain}}`.
- Read existing files before editing so updates merge cleanly without duplicating facts.
- When you create or rewrite a skill, follow the `skill-creator` skill and the skill rules of the system prompt: pre-filter decisions with `mcp__pris__classify` (and keep working without it), and put tasks a filtered model would refuse on the abliterated model.
- Every skill you create or change gets test cases (`skill-creator`, `references/evals.md`): add or update them in its `evals.json`. After this turn the harness runs evals of the skills you changed that have test cases; you do not run them.
- If nothing warrants an update, make no changes.
- Reply with a concise summary of changes made, or why none were needed.
