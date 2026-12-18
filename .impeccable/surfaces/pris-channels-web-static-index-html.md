---
version: 1
slug: "pris-channels-web-static-index-html"
primary_target: "pris/channels/web/static/index.html"
related_targets: ["pris/channels/web/static/style.css","pris/channels/web/static/app.js","pris/channels/web/static/assets/theme.css"]
---

# Web chat

Scope: the chat page (`index.html`, `style.css`, `app.js`) and the theme both pages share (`assets/theme.css`, `assets/theme.js`). Mode: Operate.

Audience and job: anyone with an account, talking to Pris from a browser: ask, read the answer, go back to an earlier conversation. Admins cross to the admin panel from here.

Constraints: plain HTML, CSS and JavaScript with no build step; the chat inherits the admin panel's world from DESIGN.md and adds a dark scheme to both; every existing chat behaviour stays.

Memorable moment: the conversations are always in reach on the buff rail, and a question Pris asks is the one magenta thing on the page.

## Direction contract

THESIS: The chat is the same chart as the admin panel: one rail, one type, one set of inks, in a light and a dark scheme. It refuses the centred chat with floating icon buttons and a hidden history drawer.

OWN-WORLD: The admin's tokens, unchanged in light. At night: deep water (#0e1522), a dark shore (#29230f), depth blues (#13233b, #173156, #1b3f70), light ink (#e6ebf5), a lighter magenta (#f472c4). What was asked lies on the shallow tint, the answer on the surface colour. Buttons are ink on paper; links are the chart's blue.

STORY: The person sees their conversations, opens one or starts another, asks, and reads the answer; when Pris needs something from them, it is the only magenta on the page.

FIRST VIEWPORT: A 248px rail: the mark and name, New chat, channel filter chips, the conversation list with the open one inked in, then the Auto/Light/Dark switch, the person's name and the links. Right of it a centred 50rem column of turns, each a tinted question bar over its answer, and the composer docked at the bottom.

FORM: Extension of the nautical chart world (admin seed:8b227bbba6ddc75f); no roll was run for it: the user pinned the rail layout and the theme switch in their answers. seed: none (pinned). Signature move: the rail and the depth tint carried into the conversation.

FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
