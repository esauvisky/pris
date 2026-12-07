[nightly reflection: {{day}}]
Triggered by the nightly reflection job, not by a person. Read `{{transcripts_path}}`, which contains `{{day}}`'s conversations across all channels, and consolidate durable knowledge into the brain.

- Each conversation header names the speaker and contains `[profile: <path>]`: that speaker's profile file, relative to `{{brain}}`, or `none`.
- Extract only durable preferences, facts, lessons from mistakes or corrections, and reusable workflows. Skip ephemeral chatter and one-off tasks.
- What is about one person (preferences, habits, personal facts) goes into that person's profile file. What is about the household or the house goes into `MEMORY.md` or a topic memory file. Write nothing about a speaker whose profile is `none`.
- Permitted write targets only:
  - `{{brain}}/MEMORY.md`
  - `{{brain}}/USER.md`
  - `{{memory}}/` (topic memory files)
  - `{{users}}/` (profile files; only the ones a header names)
  - `{{skills}}/learned/` (non-shipped skills only; never touch shipped skills: {{shipped_skills}}), and only for a lesson or workflow from a conversation whose header ends with `[skills: yes]`
- Any edit outside those paths is automatically reverted by the harness and reported. Never touch `SOUL.md`, `IDENTITY.md`, `prompts/`, `scripts/`, `{{skills}}/proposals/`, `{{skills}}/archive/`, or shipped skills, and never run `git commit` inside `{{brain}}`.
- When no conversation is marked `[skills: yes]`, the harness reverts every change under `{{skills}}/`. A change to an approved skill under `{{skills}}/approved/` is never applied directly: the harness moves it to `{{skills}}/proposals/` for an admin.
- Read existing files before editing so updates merge cleanly without duplicating facts.
- If nothing warrants an update, make no changes.
- Reply with a concise summary of changes made, or why none were needed.
