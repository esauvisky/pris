[nightly reflection: {{day}}]
Triggered by the nightly reflection job, not by a person. Read `{{transcripts_path}}`, which contains `{{day}}`'s conversations across all channels, and consolidate durable knowledge into the brain.

- Extract only durable preferences, facts, lessons from mistakes or corrections, and reusable workflows. Skip ephemeral chatter and one-off tasks.
- Permitted write targets only:
  - `{{brain}}/MEMORY.md`
  - `{{brain}}/USER.md`
  - `{{memory}}/` (topic memory files)
  - non-shipped directories in `{{skills}}/` (never touch shipped skills: {{shipped_skills}})
- Any edit outside those paths is automatically reverted by the harness and reported. Never touch `SOUL.md`, `IDENTITY.md`, `prompts/`, `scripts/`, or shipped skills, and never run `git commit` inside `{{brain}}`.
- Read existing files before editing so updates merge cleanly without duplicating facts.
- If nothing warrants an update, make no changes.
- Reply with a concise summary of changes made, or why none were needed.
