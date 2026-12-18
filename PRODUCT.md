# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- The owner-admin, months later: built the deployment, no longer remembers what each option does or where it lives. Arrives to change one thing (a model, a channel, a prompt) or to review what Pris changed in its brain.
- A fresh installer: has run `pris init` and `pris useradd`, opens the admin panel with almost nothing configured and has to get from there to a working assistant.

Not an audience: non-technical household members. They chat with Pris; they do not administer it.

## Product Purpose

Pris is a self-hosted assistant harness: one agent with a persona, memory and skills (the brain, a git repository), reached through web chat, Telegram, voice, inbound webhooks, scheduled jobs and a nightly reflection run. The admin panel is the only place where defaults change (models, channels, prompts, skills, users, integrations) and where an admin approves what turns and reflection wrote to the brain. Success: an admin changes the thing they came for without reading the source, and knows what every setting does before touching it.

## Operating Context

- Reached from the Admin link at the foot of the web chat's rail, on a desktop browser on the LAN, sometimes on a phone.
- Most visits are short and task-shaped: approve the inbox, swap a model, edit a prompt, check why something failed.
- `config.json`, `.env` and the brain are the stores behind it; some changes apply at once, others on a restart.

## Capabilities and Constraints

- Hash-routed single-page app in plain HTML, CSS and JavaScript (no framework, no build step), backed by `/api/admin/*`.
- Every setting has an admin control; a feature without one is not done (AGENTS.md).
- Secrets are never shown unmasked.
- Optional parts (decision model, abliterated role, voice, webhooks, speech, MCP servers, remote browser) must be clearly optional: Pris works without each.
- Copy is terse, clear English. No i18n.
- Terms that stay: brain, inbox, persona, prompt, override, extra, command, skill (knowledge or action), role, channel, effort, decision model, abliterated.

## Brand Commitments

- Name Pris, mark ✦.
- The web chat and the admin panel share one look, chosen by the owner: the nautical chart world recorded in DESIGN.md, with a light scheme and a dark one. Its one overprint colour, magenta, marks only what waits for the person.

## Product Principles

- One place per thing: everything about a channel, a model or a prompt is on its own page.
- Explain before asking: every switch says what it is for and what happens when it is off.
- Required first, optional after, advanced folded.
- Nothing hidden that changes behavior: what is live, what is overridden and what waits for approval is always visible.
