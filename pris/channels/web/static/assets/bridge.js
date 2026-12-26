// Requests to run something on somebody's own computer. The page shows them and passes the owner's answer on; the
// helper on that computer checks the passkey signature itself.

const asks = new Map(); // request id -> the requests that wait for this person, as of the last loadAsks
let asksLoad = 0;       // number of the newest loadAsks; an older response is dropped

// ev: a bridge_request event, or an entry of GET /api/bridge/requests.
function askCard(ev) {
  const card = document.createElement("div");
  card.className = "question-card ask";
  card.dataset.ask = ev.id;
  card.dataset.state = "pending";

  const head = document.createElement("div");
  head.className = "question-head";
  const badge = document.createElement("span");
  badge.className = "question-badge";
  badge.textContent = "Approval";
  const status = document.createElement("span");
  status.className = "question-status";
  status.dataset.until = ev.expires_at;
  head.append(badge, status);

  const title = document.createElement("div");
  title.className = "ask-title";
  title.textContent = ev.title;
  const rows = document.createElement("dl");
  rows.className = "ask-rows";
  for (const { label, value } of [...ev.rows, { label: "Asked by", value: ev.requester }, { label: "Reason", value: ev.reason }]) {
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = value;
    rows.append(dt, dd);
  }

  const buttons = document.createElement("div");
  buttons.className = "ask-buttons";
  buttons.hidden = !asks.has(ev.id);
  const approve = document.createElement("button");
  approve.type = "button";
  approve.className = "question-send";
  approve.textContent = "Approve once";
  approve.disabled = ev.passkeys.length === 0;
  const deny = document.createElement("button");
  deny.type = "button";
  deny.className = "edit-cancel";
  deny.textContent = "Deny";
  buttons.append(approve, deny);
  const outcome = document.createElement("p");
  outcome.className = "ask-outcome";
  outcome.setAttribute("role", "status");
  outcome.textContent = approve.disabled ? "No passkey is enrolled. Approve on Telegram." : "";
  outcome.hidden = !approve.disabled || buttons.hidden;

  const answer = async (send) => {
    approve.disabled = deny.disabled = true;
    try {
      await send();
      say(outcome, "Sent to the computer.");
    } catch (err) {
      approve.disabled = ev.passkeys.length === 0;
      deny.disabled = false;
      say(outcome, err.message);
    }
  };
  approve.onclick = () => answer(async () => sendAnswer(ev.id, "approve", await signAsk(ev)));
  deny.onclick = () => answer(() => sendAnswer(ev.id, "deny", null));

  card.append(head, title, rows, buttons, outcome);
  tickAsks([status]);
  return card;
}

function say(outcome, text) {
  outcome.textContent = text;
  outcome.hidden = text === "";
}

async function signAsk({ challenge, passkeys }) {
  const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON({
    challenge, rpId: location.hostname, userVerification: "required",
    allowCredentials: passkeys.map((id) => ({ type: "public-key", id })),
  });
  return (await navigator.credentials.get({ publicKey })).toJSON();
}

async function sendAnswer(id, verdict, body) {
  const r = await call(`/api/bridge/requests/${encodeURIComponent(id)}/${verdict}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(await errorDetail(r));
}

const ASK_STATUS = {
  running: "Approved, running", completed: "Done", failed: "Failed", denied: "Denied", expired: "Expired", cancelled: "Cancelled",
};

// ev: a bridge_update event. "pending" again: the helper refused a signature, and the request still waits.
function settleAsk(card, ev) {
  const outcome = card.querySelector(".ask-outcome");
  say(outcome, ev.summary === null ? "" : ev.summary);
  if (ev.status === "pending") {
    for (const button of card.querySelectorAll(".ask-buttons button")) button.disabled = false;
    return;
  }
  card.dataset.state = ev.status;
  card.querySelector(".ask-buttons").hidden = true;
  const status = card.querySelector(".question-status");
  delete status.dataset.until;
  status.textContent = ASK_STATUS[ev.status];
}

async function loadAsks() {
  if (me === null || !me.linked) return;
  const load = ++asksLoad;
  const error = document.getElementById("asks-error");
  try {
    const r = await call("/api/bridge/requests", {});
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const waiting = await r.json();
    if (load !== asksLoad) return;
    error.hidden = true;
    syncAsks(waiting);
  } catch (err) {
    if (load === asksLoad) {
      error.textContent = `Cannot load approvals. ${err.message}`;
      error.hidden = false;
    }
    throw err;
  }
}

// Draws the requests that wait for this person in the rail, but for the open conversation's, whose card is in the
// thread, and gives the thread's cards their buttons.
function syncAsks(waiting) {
  const clear = asks.size === 0;
  asks.clear();
  for (const ask of waiting) asks.set(ask.id, ask);
  for (const card of document.querySelectorAll('#thread .ask[data-state="pending"]')) {
    card.querySelector(".ask-buttons").hidden = !asks.has(card.dataset.ask);
  }
  const box = document.getElementById("asks");
  const drawn = new Map([...box.children].map((card) => [card.dataset.ask, card]));
  const shown = waiting.filter((ask) => document.querySelector(`#thread .ask[data-ask="${CSS.escape(ask.id)}"]`) === null);
  // A card that stays is not touched: a passkey dialog may be open on it.
  const ids = new Set(shown.map((ask) => ask.id));
  for (const [id, card] of drawn) if (!ids.has(id)) card.remove();
  for (const ask of shown) if (!drawn.has(ask.id)) box.append(askCard(ask));
  box.hidden = shown.length === 0;
  // The list says when nothing needs this person.
  if (listed !== null && clear !== (asks.size === 0)) drawHistory();
}

function tickAsks(clocks) {
  for (const clock of clocks) {
    const left = Math.max(0, Math.round(Number(clock.dataset.until) - Date.now() / 1000));
    clock.textContent = left === 0 ? "Expired" : `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")} left`;
  }
}
setInterval(() => { if (!document.hidden) loadAsks(); }, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) loadAsks(); });
setInterval(() => tickAsks(document.querySelectorAll(".ask .question-status[data-until]")), 1000);
