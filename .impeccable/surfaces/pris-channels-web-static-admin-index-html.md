---
version: 1
slug: "pris-channels-web-static-admin-index-html"
primary_target: "pris/channels/web/static/admin/index.html"
related_targets: ["pris/channels/web/static/admin/admin.css","pris/channels/web/static/admin/admin.js"]
---

# Admin panel

Scope: the whole `/admin` single-page app (`index.html`, `admin.css`, `admin.js`). Mode: Operate.

Audience and job: the owner-admin who no longer remembers what each option does, and a fresh installer. They come to change one thing or to approve what Pris wrote to its brain, and must know what a setting does before touching it.

Constraints: plain HTML, CSS and JavaScript with no build step; every setting keeps its control and its explanation; standard web controls; the chat keeps its own dark look.

Memorable moment: a settings page whose sections get bluer as they get more optional, with the only magenta on screen being what waits for the admin.

## Direction contract

THESIS: The panel reads as a chart of Pris: depth says how optional a thing is, and one overprint colour says what needs the admin. It refuses the dark dashboard of equal cards with a single accent.

OWN-WORLD: A buff coast rail (#F1DFA2) against paper-white water (#FDFCF7); bands in three blues that deepen with optionality (#E6F3FA, #CFE8F6, #B4DBF1); navy ink (#14213D); magenta overprint (#B0127B) only for what needs action; green for what is live. Source Sans 3, upright for labels and slanted for notes, tabular figures. Settings are ruled rows: label and note left, control right; switches, chips and plain inputs.

STORY: The admin sees where they are, what state the thing is in and what waits for them, then changes one setting knowing what it does.

FIRST VIEWPORT: A 248px buff rail with grouped navigation, the current page in navy. The main column opens with a 44px title, a state chip and a slanted lede, then the core band on white under a 2px ink rule with deeper bands below. A 312px right column holds "Needs you" notes in magenta above a State list.

FORM: Nautical chart, candidate 3 of 7 (owner's manual, transit wayfinding, nautical chart, star atlas, pool balls, gig poster, Blade Runner). seed:8b227bbba6ddc75f. Signature move: depth tints. Raised: hierarchy by size alone; an option that is off keeps its place; Inbox moves to the next change after a decision; magenta is never decoration.

FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance

## Unresolved

- No dark scheme: the chosen world is light. A night scheme is a later decision.
