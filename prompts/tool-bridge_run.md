Run one action of `bridge_actions` on its owner's computer. The owner confirms every single run in the web chat with their passkey (Telegram only gets them a link to it), and you wait for the outcome (up to 5 minutes for the answer, then up to 2 for the action).

- `action`, `parameters`: as `bridge_actions` lists them.
- `reason`: one plain sentence (at most 500 characters) that tells the owner why you need this now. They decide by it.
- Returns JSON `{"summary", "data"}`. You never get the login itself: do not ask the owner for it either.
- An error says what happened: `denied`, `expired` (no answer in time), `failed` or the computer is offline. After `denied`, do not ask again unless the user tells you to. Every retry asks the owner once more.
