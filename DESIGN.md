---
name: Pris
description: A chart of the assistant, for its chat and its admin panel, in a light and a dark scheme. Depth of blue says how optional a thing is and magenta says what waits for the person.
colors:
  ink: "#14213d"
  ink-soft: "#33405a"
  muted: "#525d74"
  water: "#fdfcf7"
  white: "#ffffff"
  coast: "#f1dfa2"
  coast-line: "#c9b565"
  coast-ink: "#5e5320"
  d1: "#e6f3fa"
  d1-line: "#9cc9e4"
  d2: "#cfe8f6"
  d2-line: "#86bbdb"
  d3: "#b4dbf1"
  d3-line: "#6faad0"
  magenta: "#b0127b"
  magenta-ink: "#7a0c55"
  live: "#2e7d4f"
  ok-ink: "#1f5e39"
  ok-bg: "#dcebd8"
  ok-line: "#9cc3a3"
  amber-dot: "#9a6700"
  warn-ink: "#7a5200"
  warn-bg: "#fbebc2"
  warn-line: "#d9b45a"
  err-ink: "#a3241a"
  err-bg: "#fbe1dd"
  err-line: "#e5a29a"
  rule: "#d5d8df"
  row-rule: "rgba(20, 33, 61, .14)"
  ctl-line: "#7c879b"
  code-bg: "#f1f3f6"
  accent: "#1668a8"
typography:
  page-title:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "2.75rem"
    fontWeight: 700
    lineHeight: 1.1
    letterSpacing: "-0.01em"
  section:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 700
    lineHeight: 1.2
  lede:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "1.0625rem"
    fontWeight: 400
    lineHeight: 1.5
  text:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.5
    fontFeature: "tnum"
  name:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 600
    lineHeight: 1.5
  note:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "0.84375rem"
    fontWeight: 400
    lineHeight: 1.5
  control:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 600
    lineHeight: 1.2
  group-label:
    fontFamily: "Geist, Segoe UI, system-ui, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 700
    letterSpacing: "0.08em"
  mono:
    fontFamily: "Geist Mono, ui-monospace, SF Mono, JetBrains Mono, Menlo, Consolas, monospace"
    fontSize: "0.8125rem"
    fontWeight: 400
    lineHeight: 1.6
rounded:
  ctl: "5px"
  panel: "6px"
  round: "50%"
spacing:
  gutter: "44px"
  gutter-narrow: "16px"
  sidebar-w: "248px"
  aside-w: "312px"
  ctl-h: "2.125rem"
  row: "10px"
  band-head: "18px"
  control-gap: "8px"
components:
  band:
    backgroundColor: "{colors.water}"
    textColor: "{colors.ink}"
    padding: "18px 44px"
  band-shallow:
    backgroundColor: "{colors.d1}"
    textColor: "{colors.ink}"
    padding: "18px 44px"
  band-deeper:
    backgroundColor: "{colors.d2}"
    textColor: "{colors.ink}"
    padding: "18px 44px"
  band-deepest:
    backgroundColor: "{colors.d3}"
    textColor: "{colors.ink}"
    padding: "18px 44px"
  button:
    backgroundColor: "{colors.white}"
    textColor: "{colors.ink}"
    typography: "{typography.control}"
    rounded: "{rounded.ctl}"
    padding: "0 13px"
    height: "{spacing.ctl-h}"
  button-hover:
    backgroundColor: "{colors.d1}"
    textColor: "{colors.ink}"
  button-primary:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.white}"
    typography: "{typography.control}"
    rounded: "{rounded.ctl}"
    padding: "0 13px"
    height: "{spacing.ctl-h}"
  button-primary-hover:
    backgroundColor: "#24365f"
    textColor: "{colors.white}"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.ink}"
    typography: "{typography.control}"
    rounded: "{rounded.ctl}"
    padding: "0 13px"
    height: "{spacing.ctl-h}"
  button-danger:
    backgroundColor: "{colors.white}"
    textColor: "{colors.err-ink}"
    typography: "{typography.control}"
    rounded: "{rounded.ctl}"
    padding: "0 13px"
    height: "{spacing.ctl-h}"
  button-danger-hover:
    backgroundColor: "{colors.err-bg}"
    textColor: "{colors.err-ink}"
  button-sm:
    rounded: "{rounded.ctl}"
    padding: "0 10px"
    height: "1.75rem"
  input:
    backgroundColor: "{colors.white}"
    textColor: "{colors.ink}"
    typography: "{typography.text}"
    rounded: "{rounded.ctl}"
    padding: "5px 10px"
    height: "{spacing.ctl-h}"
  chip:
    backgroundColor: "{colors.white}"
    textColor: "{colors.muted}"
    rounded: "{rounded.ctl}"
    padding: "3px 11px"
  chip-picked:
    backgroundColor: "{colors.white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.ctl}"
    padding: "3px 11px"
  badge:
    backgroundColor: "{colors.white}"
    textColor: "{colors.ink-soft}"
    rounded: "{rounded.ctl}"
    padding: "0 8px"
    height: "1.25rem"
  badge-ok:
    backgroundColor: "{colors.ok-bg}"
    textColor: "{colors.ok-ink}"
  badge-warn:
    backgroundColor: "{colors.warn-bg}"
    textColor: "{colors.warn-ink}"
  badge-err:
    backgroundColor: "{colors.err-bg}"
    textColor: "{colors.err-ink}"
  badge-property:
    backgroundColor: "{colors.coast}"
    textColor: "{colors.coast-ink}"
  badge-pending:
    backgroundColor: "{colors.white}"
    textColor: "{colors.magenta}"
  nav-item:
    backgroundColor: "{colors.coast}"
    textColor: "{colors.ink}"
    rounded: "{rounded.ctl}"
    padding: "0 8px"
    height: "1.75rem"
  nav-item-current:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.white}"
  nav-count:
    backgroundColor: "{colors.magenta}"
    textColor: "{colors.white}"
    rounded: "10px"
    padding: "0 7px"
    height: "1.25rem"
  need-note:
    backgroundColor: "{colors.water}"
    textColor: "{colors.magenta-ink}"
    rounded: "{rounded.panel}"
    padding: "11px 14px 12px"
  list-panel:
    backgroundColor: "{colors.d1}"
    textColor: "{colors.ink}"
    rounded: "{rounded.panel}"
  editor-panel:
    backgroundColor: "{colors.white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.panel}"
  save-bar:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.white}"
    rounded: "{rounded.panel}"
    padding: "8px 8px 8px 18px"
---

# Design System: Pris

This file describes the one look the web chat and the admin panel share (`pris/channels/web/static/`). What they share is in `assets/theme.css`: the fonts, every colour as a token, the reset and the rail. `style.css` is the chat's, `admin/admin.css` the panel's. The colours in the front matter are the light scheme; the dark scheme is in Night Scheme below.

## Overview

**Creative North Star: "The Chart of Pris"**

The admin panel reads like a nautical chart of the assistant. Navigation is a buff coast down the left edge. The page is paper-white open water. Sections lie across the water as full-width bands, and a band's tint is a sounding: the deeper the blue, the more optional what it holds. One overprint colour, magenta, is printed only on what waits for the admin. Nothing else on the chart competes with it.

The panel is a tool for an owner who has forgotten what each option does. It is dense, flat and ruled like a printed table: a name on the left with a slanted note under it, a plain control on the right, a hairline between rows. It has a light scheme and a dark one. It rejects the dark dashboard of equal cards with one accent: there are no cards across a settings page, no decorative colour, and no hierarchy other than what the chart's own inks and sizes carry.

**Key Characteristics:**
- A buff rail of navigation against paper-white water, navy ink for everything that is read.
- Full-width bands, white for what the thing needs and three blues that deepen with optionality.
- Magenta appears only where the admin has something to do.
- State is drawn as a dot or a mark: green running, amber on but not running, hollow ring off.
- Geist for UI and reading, Geist Mono for code. Use tabular figures for times and counts.
- Flat surfaces separated by rules; shadows only under the two things that float.

## The Chat

The chat is the same chart. Its rail holds New chat, a shield-marked Admin panel button for admins, the channel filters, the favorites and new replies filters and the conversations in folding sections under group labels (a chevron, the count), with the open one inked in and a star on each; a fork's title starts with a branch mark, and the model line's bar links the other end of a fork beside it (on a phone the branch alone); a new reply is an accent dot, "new reply" and a bold title (a working row has no room for the words: its pulsing dot takes the accent), and on touch that row swipes to either side off "Mark as read" (accent ground once far enough); the foot has the Auto / Light / Dark switch, the text size under it (Smaller / Text 100% / Larger, drawn as a second segmented row), the person's name and the links (Copy link, Favorite, Link Telegram, Browser, Admin, and Shortcuts where the pointer is fine). Nothing floats over the page. On a wide screen the rail's edge drags from 220 to 520px (at most 45% of the window), as the workbench's dividers do: a column-resize cursor, a 2px line under the pointer, in ink while dragged or focused from the keyboard, arrow keys step 16px (also right after a click), double-click resets. The drawer of a narrow screen keeps its own width. On a short screen (640px, as with the keyboard up) the rail or drawer scrolls as a whole, the list keeping some rows.

- **Subagents in the rail:** under their conversation, indented behind a coast-line rule, one step smaller than its title; a pulsing dot and ink while at work, coast ink once ended. The agents of a workflow run stand one step further in.
- **Turn:** a 6px panel with a 1px rule. What was asked lies on the shallow tint (`d1`) as the panel's head, its markdown drawn with line breaks kept and `<name>` as typed; the answer is on the surface colour below it.
- **Answer:** 1rem text at 1.6 line height; paragraphs and lists keep a 72ch measure, tables and code keep the column. Links are ink, semibold, underlined in the control-line colour.
- **Drag for the time:** on touch a prompt shows no time or Edit and an answer no Edit or Copy, and they take no room. Dragged to the left, the message brings them in from the card's right edge at the height of the finger (the answer with the turn's time); a third of the way is enough, and they stay until a tap elsewhere or a drag back. A tap on the prompt brings its own in the same way, so on touch a turn folds by its chevron, which is a finger wide there. The prompt's actions are Edit and Copy. With a pointer nothing changes: they show on hover, as does the answer's time at the end of the turn's foot.
- **Model line:** the model and effort of the last or running turn in upright 0.8125rem, what the next turn runs on after it in slanted soft ink, only when it differs. It ends the narrow top bar, on two lines (on a touch screen a long model id wraps and the bar grows, elsewhere it is cut and the tooltip has it); a wide screen keeps a ruled bar on the page's ground for it, at the column's edge. An admin's has a chevron and opens the picker; for everybody else it is text.
- **Option previews:** a question whose options carry a preview lists them in a column beside one mono box on the code ground (below them on a phone), captioned with the option it shows. A tap picks and Send answers; the box is as tall as the tallest preview, and its lines scroll instead of wrapping.
- **Composer:** a 6px surface with a control-line border and no shadow. An admin's has a sliders button that opens the model and effort picker: a sheet with a segmented toggle, a filter and one list, the current choice ticked. Docked, it stands on the page's ground under a 1px rule.
- **Deep search:** when it is on and the search box has words, a full-width default button stands under the results; what it finds replaces the list, most likely first, and the button then leads back.
- **What waits for the person:** a question Pris asks carries a 1.5px magenta border while pending, and is the only magenta on the page. What Pris wrote before asking stands above it as text. While it is off screen, an ink button in the dock, above the composer, reads "Waiting for you. Show the question"; it is a row of the dock and floats over nothing.
- **Question hints:** a multi-select card says "Pick any number." under the question, and a `Send` that is off says beside itself "Pick an option or write an answer.", both in muted 0.8125rem.
- **Motion:** the mark spins on load and while a turn is working (`elastic-spin`, off under reduced motion). That is the chat's one authored motion.

## Night Scheme

`theme.js` sets `data-theme` on `<html>` before anything is drawn: the device's setting decides until somebody picks Light or Dark in the switch (Auto clears the choice). `:root[data-theme="dark"]` in `theme.css` redefines every token; no rule elsewhere names a colour, so both schemes follow from the tokens.

The night ground is near black, and the depth tints are dark blue-greys that lighten and gain blue as they deepen. The meanings do not change at night: deeper blue is more optional, magenta waits for the person, green is running.

| Token | Light | Dark |
|---|---|---|
| `ink` | `#14213d` | `#e6ebf5` |
| `ink-soft` | `#33405a` | `#c2cadb` |
| `muted` | `#525d74` | `#a3adc2` |
| `water` (page) | `#fdfcf7` | `#0b0c0e` |
| `white` (surface; text on ink) | `#ffffff` | `#121417` |
| `coast` | `#f1dfa2` | `#29230f` |
| `coast-ink` | `#5e5320` | `#cfbd7c` |
| `d1` / `d2` / `d3` | `#e6f3fa` / `#cfe8f6` / `#b4dbf1` | `#161a20` / `#1b222c` / `#212b39` |
| `magenta` | `#b0127b` | `#f472c4` |
| `live` | `#2e7d4f` | `#3fae6f` |
| `amber` | `#9a6700` | `#d9a441` |
| `ctl-line` | `#7c879b` | `#7f8ba6` |
| `knob` | `#ffffff` | `#0b0c0e` |

Because `white` is both the surface and the text on ink, a control filled with ink (the primary button, the current rail row, the pressed segment) inverts by itself: navy with white text by day, pale with dark text at night.

## Colors

A printed chart's inks: navy on paper white, a buff land mass, three soundings of blue, and a single magenta overprint.

### Primary
- **Chart Ink** (`ink`): all names, titles and values; the 2px rule that opens a required band; the fill of the current navigation item, the primary button and the save bar.
- **Paper-White Water** (`water`): the page ground and the ground of a required band. It is a warm paper white, not pure white.
- **Sheet White** (`white`): controls, boxed panels on the water (editors, transcripts, popovers) and the selected item of a list.

### Secondary
- **Buff Coast** (`coast`, with `coast-line` and `coast-ink`): the navigation rail, the narrow-screen top bar, and the property badge (what a thing is, such as "override" or "+extra"). `coast-ink` is the rail's own quiet text: group labels, the "admin" role, the signed-in line.
- **Shallow, Deeper, Deepest** (`d1`, `d2`, `d3`, each with its `-line`): the three depth tints of bands. `d1` is also the ground of list panels, table row hover and read-only inputs; `d2` is the hover of a list item, the active option of a picker and a pressed toggle.

### Tertiary
- **Overprint Magenta** (`magenta`, text on white in `magenta-ink`): the inbox count, the "Needs you" heading and its notes, the badge and notice of an uncommitted change, the ring of a required step that is not done.
- **Running Green** (`live`, with `ok-ink`, `ok-bg`, `ok-line`): the dot and mark of a thing that is running, and the filled badge of a good state.
- **Amber** (`amber-dot` for the dot; `warn-ink`, `warn-bg`, `warn-line` for badges and notes): switched on but not running, starting, degraded, or a value that needs a second look.
- **Fault Red** (`err-ink`, `err-bg`, `err-line`): failures, error text, and the outline of a destructive button.

### Neutral
- **Soft Ink** (`ink-soft`): slanted explanations and notes.
- **Muted** (`muted`): column heads, placeholders, empty states, the labels of the State list.
- **Rule** (`rule`): borders of boxed panels and the line beside the side column.
- **Row Rule** (`row-rule`): the hairline between settings rows and table rows; ink at 14% so it reads on every depth.
- **Control Line** (`ctl-line`): the border of inputs, buttons and chips, and the track of a switch that is off.
- **Code Ground** (`code-bg`): command output and example blocks.
- **Focus Blue** (`accent`): the focus ring only (45% on inputs, solid on chips).

### Named Rules
**The Overprint Rule.** Magenta is reserved for what waits for the admin: the inbox count, "Needs you" notes, uncommitted marks, a required step left to do. It is never decoration, never a brand accent, never a hover or a link colour. If nothing waits, no magenta is on the screen.

**The Running Green Rule.** Green means running, not merely switched on. Amber means switched on but not running. A hollow ring means off. A state mark takes its colour from what the service is doing, never from where its switch stands.

**The Sounding Rule.** Blue is depth and nothing else. The three tints are never used to decorate, group or highlight a band whose content is not at that depth of optionality.

## Typography

The lowercase pris wordmark pairs a hollow four-point star with drawn lettering. The admin header adds a contrasting shield badge.

**Display Font:** Geist (variable, weights 100 to 900, self-hosted, SIL OFL; fallback Segoe UI, system-ui, sans-serif)
**Body Font:** Geist, the same family
**Label/Mono Font:** Geist Mono (self-hosted, SIL OFL; fallback ui-monospace, SF Mono, JetBrains Mono, Menlo, Consolas) for file names, model ids, tokens, code, diffs and logs

**Character:** One humanist sans does every job. Its upright cut is the voice that names; its true italic is the voice that explains. Figures are tabular everywhere. The panel's root size is fixed at 16px: a tool is read at one size. The chat's is 16px until the person picks one from 13 to 18px for the device, and every size in rem follows.

### Hierarchy
- **Page title** (700, 2.75rem, 1.1, -0.01em; 2.125rem below 860px): the name of the page, once per page, with its state badge on the same line.
- **Section** (700, 1.5rem, 1.2): the head of a band. Inside a boxed panel of a list-and-editor page it drops to 1.0625rem.
- **Lede** (400 italic, 1.0625rem, 1.5, `ink-soft`, at most 62ch; 96ch on full-width pages): the one slanted paragraph under a page title that says what the page is.
- **Text** (400, 0.9375rem, 1.5): values, table cells and running text. A name (a setting's label, a link, a button) is the same size at 600.
- **Note** (400 italic, 0.84375rem, `ink-soft`): the explanation under a setting's name; what happens while it is off. Band intros are slanted at text size, at most 68ch.
- **Small** (0.8125rem and 0.875rem): table heads, metadata, badges (0.75rem, 700), depth words in a band's head (0.8125rem italic 600).
- **Mono** (0.8125rem, 1.6): editors, diffs, ids.

### Named Rules
**The Two Voices Rule.** Upright type names things; slanted type explains them. A label, a title, a value, a button and a link are upright. A lede, a note, a hint, an empty state and a placeholder are slanted. A link or a fact inside a slanted note returns to upright at 600.

**The Size Alone Rule.** Hierarchy is carried by size: page title, section, text, note. A new level of importance is not made with a colour, a box, a rule of a different weight or a new typeface. Weight separates a name (600 or 700) from what is said about it (400); it does not rank sections.

**The No Eyebrow Rule.** Nothing labels a page title from above. A page opens with its title. The only thing that may stand above a title is the link back from a page that sits under another one.

## Layout

Three columns on a wide screen: a fixed buff rail (248px), the page, and on settings pages a right-hand column (312px) headed "Needs you" and "State". The page has a 44px gutter. Bands run edge to edge across the page column; their content, not the band, keeps the gutter.

A settings row is a two-column grid: name and note on the left (200 to 330px), control on the right, 28px between them, 10px above and below, a row rule on top. The first row of a band stands under the heading without a rule. Text controls are at most 26rem wide; text areas and list editors take the full control column. Controls are 2.125rem high.

Inside an optional setting, its own settings stack label over control under its switch, and short ones (a number, a pick from a list) share a line.

List-and-editor pages use boxed panels with a 16px inner gutter: a list (300 or 340px) beside a detail, or the workbench of list, editor and history with draggable dividers, which fills the window height.

Responsive behaviour:
- **Below 1240px** the side column moves above the page as a strip.
- **Below 960px** split views and the workbench stack; the list is capped in height above the editor.
- **Below 860px** the rail becomes a drawer behind a buff top bar, the gutter drops to 16px, settings rows stack name over control, and the side column shrinks to one line per thing that waits (the State list is dropped; with nothing waiting the strip is gone).
- **Coarse pointers** get taller targets: 2.75rem for navigation items, buttons and list items, 2.5rem for inputs.

### Named Rules
**The Side Column Rule.** Settings pages have the right-hand "Needs you / State" column. List, table and editor pages are full width without it. "Needs you" is always above "State".

**The Band Rule.** On a settings page a section is a band across the whole page column, never a card. Boxes with a border and a radius belong only to list-and-editor pages, where a panel is an object on the water.

## Elevation & Depth

The system is flat. Depth is not height here: it is optionality, drawn as tint. A band is tinted by how optional its content is. Paper white under a 2px ink rule is what the thing needs. Three blues deepen from everyday choices (`d1`, shallow) to optional features (`d2`, deeper) to advanced settings (`d3`, deepest). Tinted bands open with a 1px line in their own blue instead of the ink rule.

The deepest band is a closed disclosure headed "Advanced" with a drawn chevron; it opens in place.

On list-and-editor pages the same logic holds at panel scale: lists lie in the shallows (`d1`), the open file is on white.

### Shadow Vocabulary
- **Float and popover** (`--shadow-pop`: `0 8px 24px rgba(20, 33, 61, .22)` by day, `0 10px 28px rgba(0, 0, 0, .6)` at night): the save bar, the explanation behind an (i), the model picker's list and the chat's dialogs. The chat's composer casts none.

### Named Rules
**The Monotonic Depth Rule.** Bands deepen monotonically down a page. A band is never shallower than the one above it; steps may be skipped, never reversed. Required bands come first, advanced comes last.

**The Legend Rule.** Every tinted band names its depth in its head, at the right, in small slanted type: "shallow", "deeper", "deepest". A qualifier may follow after a middle dot ("shallow · per channel", "deeper · optional", "deepest · rarely touched"). White bands carry no depth word.

**The Flat Water Rule.** Nothing on the page casts a shadow. Only what floats over the page (the save bar, a popover) does.

## Shapes

Small, even corners: 5px on controls, badges, navigation items and notices; 6px on boxed panels, "Needs you" notes and the save bar. Full rounds are reserved for state: dots, check marks, the switch and the inbox count. Bands have no radius and no side borders; they are cut by horizontal rules only.

Borders are 1px. The exceptions carry meaning: the 2px ink rule that opens a required band, and the 1.5px magenta outline of a "Needs you" note.

Icons are drawn, never typed: SVG masks that take the text colour (the arrow of a link that leaves the panel, the chevron of a disclosure, the (i), the check of a picked option, the back chevron, the close cross) or inline SVG (the menu button, the four-point star of the brand mark). Stroke icons are 1.5 to 2 units on a 16-unit grid with round caps.

## Components

Controls are standard web controls, plainly drawn: a white field with a control-line border, on any depth of band.

### Buttons
- **Shape:** gently squared (5px), 2.125rem high, 13px side padding, 0.875rem at 600. Small variant 1.75rem high for table rows and notes.
- **Default:** white with a control-line border; hover fills shallow blue and inks the border.
- **Primary:** ink fill, white text; one per form or panel head (Save, Commit). Hover lightens the ink.
- **Ghost:** no box; ink text with a control-line underline. Used for secondary actions and for links that sit where a button would.
- **Danger:** white with a fault-red outline and red text; hover fills the red tint. Destructive actions only.
- **States:** pressed moves down 1px; disabled is 45% opacity. Transitions are 150ms on colour only.

### Chips
- **Choice chips:** a set of options, each a white chip with a control-line border and muted text. Picked, it is inked in: ink text at 600 and a doubled ink border. Focus is a 2px focus-blue outline.
- **Badges:** 0.75rem at 700, 1.25rem high, 5px corners. Filled names a state (green good, amber attention, red fault). Buff names a property. Outlined magenta on white waits for the admin. A muted badge has no box: slanted muted text, used for "off", "disabled", "unknown".

### Cards / Containers
- **Band** (settings pages): no radius, no side border, full width; head 18px from the top rule, body 10px under it, 44px gutter. Background and top rule per depth.
- **Boxed panel** (list-and-editor pages): 6px corners, 1px rule border, 16px gutter, no shadow. White for an editor or a detail, shallow blue with its own line for a list or a history.
- **Table:** column heads in small muted 600 over a 1px ink rule; rows with 10px of padding above and below and row rules between; cells stay on one line, the first column may wrap; the actions column sticks to the right edge when the table scrolls sideways; row hover is shallow blue.

### Inputs / Fields
- **Style:** white, 1px control-line border, 5px corners, 2.125rem high, text size. Selects draw their own chevron. Ids, tokens and code are set in mono.
- **Focus:** the border turns ink and a 2px focus-blue ring appears.
- **Placeholder:** slanted, muted at full opacity: a placeholder states a fact (a default, an example).
- **Disabled / read-only:** disabled is 60% opacity; a read-only input lies on shallow blue.
- **Switch:** every on/off setting is a switch (38 by 22px; the knob is the `knob` token); a plain checkbox only filters a list. The off track is control-line grey. The shipped on-track is the running green, which the Running Green Rule does not license; do not extend that colour to new on/off marks.
- **Segmented toggle:** joined buttons in one bordered box; the pressed one is ink with white text.

### Navigation
- **Rail:** buff, 248px, grouped links under small upright group labels in coast ink. Items are 1.75rem high with 5px corners; hover is ink at 10%; the current page is an ink fill with white text at 600.
- **State dot:** each channel carries an 8px dot at the right: green running, amber on but not running, hollow ring off. On the current item the dot lightens to stay legible on ink.
- **Inbox count:** a magenta pill with white figures, shown only when something waits.
- **Narrow screens:** the rail slides in as a drawer over a scrim, opened from a buff top bar.

### Side Column
- **Needs you:** a magenta heading over notes outlined in magenta (1.5px, 6px corners): a strong line in magenta, then what to do in magenta ink with a link. With nothing waiting, one slanted muted line says so.
- **State:** a two-column list, slanted muted labels on the left, values at 600 on the right.

### Optional Setting
What it does on the left as a name and a slanted paragraph that also says what applies while it is off; its switch on the right above its own settings. Switched off, its settings stay in place at 50% opacity and inert, so the page still shows what switching it on would bring.

### Save Bar
An ink bar that appears at the bottom right once something on a settings page changed: "Unsaved changes", a ghost Discard, and a buff Save. It fades up 8px over 200ms and is the only moving entrance in the panel.

### Change View
Added, changed and removed lines and file states use the green, amber and red tints as a diff's own vocabulary. This is confined to the inbox, history and file workbench and does not extend the meaning of green elsewhere.

## Do's and Don'ts

### Do:
- **Do** tint a band by how optional its content is, in order: paper white under a 2px ink rule, then `d1`, `d2`, `d3`, never reversed down a page.
- **Do** name the depth of every tinted band in its head: "shallow", "deeper", "deepest".
- **Do** keep magenta for what waits for the admin, and let the screen have none when nothing waits.
- **Do** draw state from what the service is doing: green running, amber switched on but not running, hollow ring off.
- **Do** set names upright and explanations slanted, and rank by size: page title, section, text, note.
- **Do** keep a switched-off option in its place, dimmed to 50% and inert, with its note saying what applies while it is off.
- **Do** give settings pages the "Needs you / State" column, and make list, table and editor pages full width without it.
- **Do** draw every icon as an SVG mask or inline SVG that takes the text colour.
- **Do** use the tokens of `assets/theme.css`; a new colour is a token there, defined in both schemes, before it is used.

### Don't:
- **Don't** use magenta as decoration, brand accent, hover or link colour.
- **Don't** show green for a thing that is only switched on.
- **Don't** place a label above a page title (no eyebrow).
- **Don't** use a text glyph or an emoji as an icon.
- **Don't** hide or collapse an option because it is off.
- **Don't** put a card, a shadow or a radius on a band of a settings page.
- **Don't** use a blue tint for anything but depth of optionality, and don't put a shallower band under a deeper one.
- **Don't** add a second typeface, a third scheme or a decorative colour.
- **Don't** name a colour in `style.css` or `admin.css`: a literal there is wrong in one of the two schemes.
- **Don't** float a button over the chat's page or put a shadow under its composer.
