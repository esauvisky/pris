Ask the user one to 4 clarifying questions and wait for their replies. Available on interactive channels (`web`, `telegram`).

- `questions`: list of `{question, options, multi}`. Each shows as its own card (a Telegram message of its own).
  - `question`: concise question (required).
  - `options`: optional list of up to 6 `{label, description, preview}` choices rendered as buttons or pills; `label` at most 60 characters, `description` (optional, at most 200) one line on what picking it means. The user can always reply with custom text instead.
  - `preview` (optional, single-select only, at most 1200 characters): markdown shown in a monospace box beside the focused option (in the message on Telegram; not on voice). For things the user has to see to compare, such as a layout sketch, a code snippet or a config example; put sketches and code in a fenced block.
  - `multi`: true lets the user pick several options (needs `options`); their labels come back joined with `; `.
- Returns JSON `{"answers": [{"question", "answer"}]}` once every question is answered, in the order asked. Raises an error if the turn stops or a question is cancelled. In the web chat it waits as long as the user takes; elsewhere it also fails after 10 minutes (with the answers given so far).

When a request has ambiguous requirements or unstated design choices, ask upfront in one batch before starting long exploration: put every open decision in one call, the likeliest option first.
