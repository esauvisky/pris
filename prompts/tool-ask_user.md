Ask the user a clarifying question and wait for their reply. Available on interactive channels (`web`, `telegram`).

- `question`: concise question to show the user (required).
- `options`: optional list of 1 to 6 short choice labels (each max 60 chars) rendered as clickable buttons or pills. The user can also reply with custom text.
- Returns JSON `{"answer": "<text>"}` once answered. Raises an error if the turn stops, the question is cancelled, or it times out after 10 minutes.

When a request has ambiguous requirements or unstated design choices, ask upfront in one concise batch before starting long exploration.
