Ask an admin to approve a purchase above this person's limit (R$ {{limit}}) and wait for the decision. Every admin gets Approve and Deny buttons on Telegram.

- `summary`: one line saying what is bought, where, and for whom.
- `amount`: the order total in BRL as a number, shipping included.
- Before calling, tell the person in one short sentence that you are asking an admin.
- Returns JSON `{"status": "approved" | "denied" | "timeout", "decided_by": "<admin name>" | null}`. A total at or under the limit returns `approved` at once.
- Buy only when `status` is `approved`, and only what the summary said, for at most that amount. On `denied` or `timeout` (10 minutes without a decision) do not buy: tell the person.
- Call it once per order. Never split an order to stay under the limit.
