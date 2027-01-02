const body = document.body;
const thread = document.getElementById("thread");
const dock = document.getElementById("dock");
const topbar = document.getElementById("topbar");
const jumpBtn = document.getElementById("question-jump");
const form = document.getElementById("composer");
const input = document.getElementById("input");
const tray = document.getElementById("tray");
const menuBox = document.getElementById("commands");
const attachBtn = document.getElementById("attach");
const pasteBtn = document.getElementById("paste");
const useSuggestion = document.getElementById("use-suggestion");
const stopBtn = document.getElementById("stop");
const alternateSend = document.getElementById("alternate-send");
const sendBtn = document.getElementById("send");
const queueList = document.getElementById("queued");
const filesInput = document.getElementById("files");
const historyList = document.getElementById("history");
const historyFilters = document.getElementById("history-filters");
const historySearch = document.getElementById("history-search");
const historyError = document.getElementById("history-error");
const searchStatus = document.getElementById("search-status");
const historyFavoritesBtn = document.getElementById("history-favorites");
const historyUnreadBtn = document.getElementById("history-unread");
const deepBox = document.getElementById("deep-search");
const deepBtn = document.getElementById("deep-search-btn");
const deepError = document.getElementById("deep-search-error");
const favoriteBtn = document.getElementById("favorite-btn");
const topbarStar = document.getElementById("topbar-star");
const menuBtn = document.getElementById("menu-btn");
const tpl = document.getElementById("turn-tpl");
const answerEditTpl = document.getElementById("answer-edit-tpl");
const shareBtn = document.getElementById("share-btn");
const who = document.getElementById("who");
const nameDialog = document.getElementById("name-dialog");
const nameInput = document.getElementById("name-input");
const nameError = document.getElementById("name-error");
const linkBtn = document.getElementById("link-btn");
const linkDialog = document.getElementById("link-dialog");
const linkNote = document.getElementById("link-note");
const linkCode = document.getElementById("link-code");
const browserBtn = document.getElementById("browser-btn");
const adminBtn = document.getElementById("admin-btn");
const pushBtn = document.getElementById("push-btn");
const pushNote = document.getElementById("push-note");
const shareDialog = document.getElementById("share-dialog");
const shareItems = document.getElementById("share-items");
const shareError = document.getElementById("share-error");
const shareStatus = document.getElementById("share-status");
const shareTargets = document.getElementById("share-targets");
const shareList = document.getElementById("share-list");
const touch = matchMedia("(pointer: coarse)");
const lineage = document.getElementById("lineage");
const forksDialog = document.getElementById("forks-dialog");
const forksList = document.getElementById("forks-list");
const BRANCH_ICON = '<svg class="branch" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><circle cx="4.5" cy="3.5" r="1.5"/><circle cx="4.5" cy="12.5" r="1.5"/><circle cx="11.5" cy="5.5" r="1.5"/><path d="M4.5 5v6M11.5 7c0 2.5-2.5 3-7 4"/></svg>';

// The one rule for the cursor. The page moves it into the prompt by itself only through focusPrompt(): when a
// conversation is opened, a new chat started or the page loaded, a message sent, an attachment removed, and the model
// picker or /btw closed. Never on a touch screen, where it would raise the keyboard over the conversation, and never
// because a reply finished. A key or a press that asks to type (Esc, Alt+I, a command, an example, a queued message's
// Edit) calls input.focus() itself, on any screen.
function focusPrompt() {
  if (!touch.matches) input.focus();
}

let current = null;   // conversation id
let opening = null;   // conversation asked for and not read yet: loading, or its load failed; null otherwise
let unloaded = false; // the thread does not show `current` yet, so the server is told nothing about it
let busy = false;
let stream = null;    // {controller, turn} of the response feeding the running turn
let editingTurn = null; // Turn whose inline prompt or answer editor is open; null otherwise
let drawnActivity = null; // the open conversation's last activity as of its last full load; null: ask for all of it
const sentHere = new Set(); // messages this page sent into a running turn or queued behind it: their turns are scrolled to
let saving = false;   // an edit is on its way: what the server holds in between is not to be drawn
// The composer's tray, that of the draft trayKey: {id, number, kind: "image", media_type, data (base64)} or
// {id, number, kind: "file", name, data}.
let attachments = [];
let trayKey = null;        // null while the tray of the draft on screen is being read
const attaching = new Set(); // batches whose files are still being read: {key, entries}
let commands = [];    // slash commands, {name, description, hint}; empty until /api/commands has answered
let menu = [];        // commands the completion menu offers for the typed word; empty = menu closed
let menuAt = 0;       // highlighted row of the menu
let dismissed = null; // input value the menu was closed for with Esc
// The conversation list's channel filter ("" = all), its favorites and new replies filters and its folded sections:
// per account on the server, so every device shows the same (/api/list-prefs).
let listPrefs = { source: "", favorites: false, unread: false, collapsed: [] };
let prefsWrite = Promise.resolve(); // over once the newest change of listPrefs is stored or has failed
let historyQuery = "";  // words searched in titles and messages; "" = the plain list
let listed = null;      // {query, all} of the newest loadHistory that drew; null until the first one
let busyPlaces = [];    // ids of the working and waiting conversations, in the order their rows keep
let deepOn = false;           // deep search is configured, from /api/meta
// The deep search of the words in the search box: null, or {status: "running"}, {status: "done", description, rows}
// (the list shows rows) or {status: "failed", message}.
let deep = null;
let favorites = new Map();    // conversation id to favorite marker, as of the last loadHistory
let historyLoad = 0;          // number of the newest loadHistory; an older response is dropped
let historyFetching = 0;      // loadHistory requests under way; the timer adds none, which would drop their answers
let me = null;        // {name, linked, browser, admin} from /api/me; null until this browser has a session
let inboxUrl = null;   // the admin inbox's address, from /api/meta; null when web.url is unset
let linkPoll = null;  // interval that asks /api/me while the link dialog shows a code; null otherwise
let unreported = null; // seq of the newest answer in the thread the server was not told was read; null: none
let readTimer = null; // runs while the end of the thread is on screen
let attended = false; // the end has been on screen READ_MS: the conversation is being read until it leaves it
let dockHeight = 0;    // what the thread was last padded by, to stand clear of the composer

// An answer counts as read once the end of the open conversation has been on screen, in a visible page, this long.
const READ_MS = 3000;
// How much of a waiting question has to show before it counts as on screen.
const QUESTION_PEEK_PX = 40;
// How far a finger moves before it drags a rail row, and how far before letting go marks the row as read.
const SWIPE_SLOP_PX = 10;
const SWIPE_READ_PX = 88;
const MAX_IMAGES = 5;
const MAX_FILES = 10;
// The server takes 64 MB per message (max_body_size in app.py), files base64-encoded in it; the rest is for the text.
const MAX_UPLOAD = 63 * 1024 * 1024;
const SHARE_TARGETS = 20; // recent conversations a share can go to
const FOLLOW_PX = 120; // this near the bottom the view follows the end, and keeps to it when the composer grows
// What the browser can redraw and the model can see; any other file goes to the agent as a file.
const RASTER = /^image\/(png|jpeg|webp|gif)$/;
const LIMITS = `A message takes at most ${MAX_IMAGES} images and ${MAX_FILES} files.`;
// The server's own test for a slash command: pris.core.commands.COMMAND_RE (with no attachments).
const COMMAND_RE = /^\/[A-Za-z0-9_]+(?:@\S+)?(?:\s|$)/;

function markdown(text, options, conversation = current) {
  const html = DOMPurify.sanitize(marked.parse(text, options));
  const holder = document.createElement("div");
  holder.innerHTML = html;
  for (const table of holder.querySelectorAll("table")) {
    const wrap = document.createElement("div");
    wrap.className = "table-scroll";
    table.replaceWith(wrap);
    wrap.append(table);
  }
  // Code blocks get a copy button. The clipboard API exists only in a secure context (https or localhost).
  if (window.isSecureContext) {
    for (const pre of holder.querySelectorAll("pre")) {
      const wrap = document.createElement("div");
      wrap.className = "code-wrap";
      pre.replaceWith(wrap);
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "copy-btn"; btn.textContent = "Copy";
      wrap.append(pre, btn);
    }
  }
  // The agent names the PNGs it wrote for this conversation; they are served per conversation.
  for (const img of holder.querySelectorAll("img")) {
    const src = img.getAttribute("src");
    if (/^([a-z][a-z0-9+.-]*:|\/)/i.test(src) && !src.startsWith("/api/files/")) {
      const link = document.createElement("a");
      link.href = src; link.rel = "noopener noreferrer"; link.target = "_blank";
      link.textContent = img.alt ? `Image: ${img.alt}` : "External image";
      img.replaceWith(link);
      continue;
    }
    if (!src.startsWith("/api/files/")) img.src = fileUrl("out", src, conversation);
    img.loading = "lazy";
    const a = document.createElement("a");
    a.href = img.src; a.target = "_blank"; a.rel = "noopener";
    img.replaceWith(a);
    a.append(img);
  }
  // Relative links name files the agent wrote for this conversation; HTML ones (interactive charts)
  // are also shown inline, in a frame with scripts but no access to this page's origin.
  for (const a of holder.querySelectorAll("a[href]")) {
    const href = a.getAttribute("href");
    // A link never takes the page's place: the open chat, or side question, would be lost with it.
    if (!href.startsWith("#")) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
    if (/^([a-z][a-z0-9+.-]*:|\/|#)/i.test(href)) continue;
    a.href = fileUrl("out", href, conversation); a.target = "_blank"; a.rel = "noopener";
    if (!/\.html?$/i.test(href)) continue;
    const frame = document.createElement("iframe");
    frame.className = "embed";
    frame.src = a.href;
    frame.title = a.textContent;
    frame.loading = "lazy";
    frame.setAttribute("sandbox", "allow-scripts allow-popups");
    // An <a> may sit directly under a block element rather than inside <p> or <li>.
    const host = a.closest("p, li");
    (host !== null ? host : a).after(frame);
  }
  return holder.innerHTML;
}

// A question card's text, and what a person types, are mostly plain: a line break is kept, and <name> (a placeholder)
// and __DEV__ (a name) show as typed.
const QUESTION_MD = {
  breaks: true,
  walkTokens(token) {
    if (token.type === "html" || (token.type === "strong" && token.raw.startsWith("__"))) {
      Object.assign(token, { type: "text", text: token.raw.trimEnd(), tokens: undefined });
    }
  },
};

// "[Image #1]: broken" is a sentence there, not the address of a link: read as one, the line would be gone.
marked.use({ tokenizer: { def() { return this.options.breaks ? undefined : false; } } });

// A person's message in `el`, as markdown, with what was attached to it on a line of its own.
function showTyped(el, text, images = 0, files = []) {
  el.classList.add("question-md", "typed");
  el.innerHTML = markdown(text, QUESTION_MD);
  if (images === 0 && files.length === 0) return;
  const attached = document.createElement("p");
  attached.textContent = said("", images, files);
  el.append(attached);
}

// An option label: only what fits inside a line, and no links, since it names the option's button.
function inlineMarkdown(text) {
  return DOMPurify.sanitize(marked.parseInline(text.replace(/\s+/g, " "), QUESTION_MD), { ALLOWED_TAGS: ["strong", "em", "del", "code"], ALLOWED_ATTR: [] });
}

// The pane of a question with previews holds them all, as tall as the tallest, and shows one.
function showPreview(optionsWrap, index) {
  optionsWrap.querySelectorAll(".question-figure").forEach((figure, i) => figure.toggleAttribute("data-shown", i === index));
}

// The preview of the picked option, or of the first one while none is.
function showPickedPreview(optionsWrap) {
  const picked = [...optionsWrap.querySelectorAll(".choice")].findIndex((c) => c.classList.contains("picked"));
  showPreview(optionsWrap, Math.max(picked, 0));
}

// kind is "uploads" (what the user attached) or "out" (files the agent made for its answer).
function fileUrl(kind, name, conversation = current) {
  return `/api/files/${conversation}/${kind}/${encodeURIComponent(name)}`;
}

// A message in words: its text and what is attached to it.
function said(text, images, files) {
  const attached = files.map((f) => f.name);
  if (images > 0) attached.unshift(`${images} ${images === 1 ? "image" : "images"}`);
  return [text, attached.join(", ")].filter((part) => part !== "").join(" · ");
}

// What is ticked and typed on a waiting question is kept on this device until the question is settled.
// The conversation is part of the key: a fork copies the question, cancelled, under the same id.
function answerKey(conversationId, qid) { return `pris.answer.${conversationId}.${qid}`; }

// Writes text to the clipboard and says so on the button for a moment.
async function copyText(btn, text) {
  await navigator.clipboard.writeText(text);
  const label = btn.textContent;
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = label; }, 1500);
}

thread.addEventListener("click", (e) => {
  const btn = e.target.closest(".copy-btn");
  if (btn === null) return;
  copyText(btn, btn.parentElement.querySelector("pre").textContent);
});

// An image that opens in the viewer.
function thumb(url, alt) {
  const a = document.createElement("a");
  a.href = url; a.target = "_blank"; a.rel = "noopener";
  const img = document.createElement("img");
  img.src = url; img.alt = alt; img.loading = "lazy";
  a.append(img);
  return a;
}

function player(kind, url, name) {
  const fig = document.createElement("figure");
  fig.className = `player ${kind}`;
  const media = document.createElement(kind);
  media.controls = true; media.preload = "metadata"; media.src = url;
  const cap = document.createElement("figcaption");
  const link = document.createElement("a");
  link.href = url; link.download = name; link.textContent = name;
  cap.append(link);
  fig.append(media, cap);
  return fig;
}

// Markdown markup out, identifiers (snake_case, *.png) intact.
function plain(text) {
  return text
    .replace(/\*\*(\S(?:.*?\S)?)\*\*/g, "$1")
    .replace(/(^|\W)\*(\S(?:.*?\S)?)\*(?=\W|$)/g, "$1$2")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/^\s*(#+|>)\s*/gm, "")
    .replace(/\s+/g, " ")
    .trim();
}

function clock(ms) {
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function sameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

function fmtFullTime(ts) {
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function fmtStamp(ts) {
  const d = new Date(ts * 1000);
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (sameDay(d, now)) return hm;
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (sameDay(d, yesterday)) return `Yesterday ${hm}`;
  const opts = d.getFullYear() === now.getFullYear()
    ? { month: "short", day: "numeric" }
    : { month: "short", day: "numeric", year: "numeric" };
  return `${d.toLocaleDateString("en-US", opts)}, ${hm}`;
}

// A line among the steps: what was said or thought on the way.
function noteRow(who, text) {
  const li = document.createElement("li");
  li.className = "step note";
  if (who !== null) { const w = document.createElement("span"); w.className = "who"; w.textContent = who; li.append(w); }
  const t = document.createElement("span"); t.className = "what";
  // Backticks mark code, as in an answer: every second piece between them is set as code.
  text.split("`").forEach((piece, n) => {
    if (n % 2 === 0) { t.append(piece); return; }
    const code = document.createElement("code"); code.textContent = piece; t.append(code);
  });
  li.append(t);
  return li;
}

// What the model thought, in full: small and italic, so it does not read as an answer.
function thoughtRow(text) {
  const li = document.createElement("li");
  li.className = "thought question-md";
  li.innerHTML = markdown(text, QUESTION_MD);
  for (const frame of li.querySelectorAll(".embed")) frame.remove();
  return li;
}

// Plain-words label for one step. Bash's description is optional in the tool's schema.
function label(ev) {
  const i = ev.input;
  const base = (path) => path.split("/").pop();
  if (ev.name.startsWith("mcp__")) {
    const rest = ev.name.slice(5);
    const sep = rest.indexOf("__");
    if (sep > 0) {
      const server = rest.slice(0, sep);
      const tool = rest.slice(sep + 2).replaceAll("_", " ");
      return `${server}: ${tool}`;
    }
  }
  switch (ev.name) {
    case "Bash": return i.description ? i.description : i.command.split("\n")[0];
    case "Agent": return `Subagent: ${i.description}`;
    case "Monitor": return i.description ? i.description : (i.command ? i.command.split("\n")[0] : "Monitor");
    case "Skill": return `Skill: ${i.skill}`;
    case "Read": return `Read ${base(i.file_path)}`;
    case "Write": return `Write ${base(i.file_path)}`;
    case "Edit": return `Edit ${base(i.file_path)}`;
    case "Grep": return `Search "${i.pattern}"`;
    case "Glob": return `List ${i.pattern}`;
    case "WebSearch": return `Web search: ${i.query}`;
    case "WebFetch": return `Fetch ${new URL(i.url).hostname}`;
    default: return ev.name;
  }
}

function taskKind(raw) {
  if (raw === null) return "task";
  const s = raw.toLowerCase();
  if (s === "agent" || s.includes("agent") || s.includes("teammate")) return "subagent";
  if (s === "bash" || s.includes("bash") || s.includes("shell")) return "shell";
  if (s === "monitor" || s.includes("monitor")) return "monitor";
  if (s.includes("workflow")) return "workflow";
  return "task";
}

function taskKindLabel(kind) {
  switch (kind) {
    case "subagent": return "Subagent";
    case "shell": return "Shell";
    case "monitor": return "Monitor";
    case "workflow": return "Workflow";
    default: return "Task";
  }
}

// Agents of a running workflow listed under its counts.
const WORKFLOW_ROWS = 8;

// A workflow's agents counted by state, as "43 agents · 9 running · 33 done · 1 failed".
function workflowCounts(agents) {
  const count = { running: 0, queued: 0, done: 0, failed: 0 };
  for (const agent of agents.values()) count[agent.state] += 1;
  const parts = [`${agents.size} ${agents.size === 1 ? "agent" : "agents"}`];
  for (const state of ["running", "queued", "done", "failed"]) {
    if (count[state] > 0) parts.push(`${count[state]} ${state}`);
  }
  return parts.join(" · ");
}

function activityClock(startedAt) {
  const timer = document.createElement("span");
  timer.className = "activity-elapsed";
  timer._startedAt = startedAt;
  timer.textContent = clock(Date.now() - startedAt);
  return timer;
}

// What the person can do to a running task. waiting: the turn waits on it, so it can still go to the background.
function taskControls(taskId, waiting) {
  const box = document.createElement("span");
  box.className = "task-controls";
  const add = (action, text, title) => {
    const btn = document.createElement("button");
    btn.type = "button"; btn.textContent = text; btn.title = title;
    btn.onclick = async () => {
      btn.disabled = true;
      const r = await call(`/api/conversations/${current}/tasks/${taskId}/${action}`, { method: "POST" });
      if (r.ok || r.status === 409) return; // 409: it ended or moved by itself first, and its event says so
      btn.disabled = false;
      throw new Error(`task ${action}: HTTP ${r.status} ${await errorDetail(r)}`);
    };
    box.append(btn);
  };
  if (waiting) add("background", "Background", "Keep it running and let the turn continue");
  add("stop", "Stop", "Stop this task; the turn goes on");
  return box;
}

function taskStepLine(ev) {
  const parts = [ev.phase];
  if (ev.status !== null) parts.push(`(${ev.status})`);
  if (ev.last_tool !== null) parts.push(`[${ev.last_tool}]`);
  const detail = ev.phase === "done" ? ev.summary : (ev.description || ev.summary);
  if (detail) parts.push(detail);
  return parts.join(" ");
}

async function errorDetail(r) {
  const text = await r.text();
  const ct = r.headers.get("content-type");
  if (ct !== null && ct.includes("application/json")) {
    const data = JSON.parse(text);
    if (typeof data.detail === "string") return data.detail;
  }
  return text;
}

// Every request of a visitor who has a session. A 401 means the session is gone (an admin signed this
// device out): the page starts over at the name prompt, and the caller never resumes. A send says with giveBack
// how its message returns to the composer first.
async function call(url, options, giveBack = () => {}) {
  const r = await fetch(url, options);
  if (r.status === 401) {
    await giveBack();
    location.reload();
    return new Promise(() => {});
  }
  return r;
}

function stampTime(el, ts) {
  el.textContent = fmtStamp(ts);
  el.dateTime = new Date(ts * 1000).toISOString();
  el.title = fmtFullTime(ts);
  el.hidden = false;
}

// One question and its answer. What leads to the answer stands open until it comes, then folds into one line.
// started is when the question was asked (ms since epoch) for a running turn, null for a finished one.
class Turn {
  constructor(question, started) {
    this.el = tpl.content.firstElementChild.cloneNode(true);
    this.$ = (s) => this.el.querySelector(s);
    showTyped(this.$(".q"), question);
    this.live = started !== null;
    this.steps = new Map();        // tool_use_id -> step <details>
    this.taskSteps = new Map();    // task_id -> folded task step record
    this.activeTasks = new Map();  // task_id -> workflow or standalone activity
    this.workflows = new Map();    // task_id of a workflow -> {name, agents: index -> {label, state, tool, startedAt}}
    this.workflowCards = new Map(); // tool_use_id -> {el, refresh} mounted in .workflows
    this.waiting = false;          // answered, and open only for a background task
    this.resultMs = 0;             // duration of the results that left the turn open
    this.questions = new Map();    // question_id -> rendered question card record
    this.pendingQuestionId = null; // active unanswered question id while live
    this.approvals = new Map();    // approval id -> its line in .approvals
    this.asks = new Map();         // bridge request id -> its card (assets/bridge.js)
    this.outFiles = [];            // out/ files of an out_files event not yet listed under the answer
    this.shown = new Set();        // out/ files the agent already showed with show_image
    this.stopping = false;
    this.modelSeen = false;        // the model line was reloaded for this turn's output
    this.pendingText = null;       // latest main-thread text: the answer if nothing follows it
    this.pendingEl = null;         // that text in the thread while the turn runs; null for a turn drawn finished
    this.pendingSeq = null;        // its event seq; null when it cannot be edited
    this.pendingAt = null;         // when it arrived; null for one stored before answers were stamped
    this.answerParts = [];         // markdown of every answer shown, for Copy answer
    this.lastAnswer = null;        // {seq, part, nodes} of the newest answer when it can be edited
    this.answerEdit = null;        // {form, answer, fit} while an answer's editor is open
    this.started = started;
    this.text = question;
    this.seq = null;               // event seq of this turn's stored user event; null for commands/unsent
    this.asked = false;
    this.interruption = null;      // the CLI interrupts for both a stop and a steer; the next user event tells which
    this.editPrompt = null;        // the user event in the prompt editor, including a steer
    this.done = false;
    this.events = [];              // the stored events drawn into it, to tell what a reload brings that is new
    this.stale = false;            // its editor is open on a message that was changed or removed elsewhere
    // The steps since the last update or question, under the live status.
    this.stepList = this.$(".live-tools");
    this.toolShots = this.$(".tool-shots"); // the images of the steps not folded yet
    this.pendingTools = new Set(); // call ids awaiting results, including parallel calls
    this.flow = this.$(".questions"); // where a question or something said goes now, and the answer box under it
    this.answerEl = this.$(".answer");
    this.passed = [];                 // the {flow, answerEl} pairs before that one
    this.el.turn = this;
    landedAt = null;
    for (const btn of this.el.querySelectorAll(".turn-foot .edit-answer, .edit-reply")) {
      btn.onclick = () => this.startAnswerEdit(this.lastAnswer);
    }
    for (const btn of this.el.querySelectorAll(".copy-answer, .copy-reply")) {
      btn.onclick = () => copyText(btn, this.answerParts.join("\n\n"));
    }
    const editBtn = this.$(".edit-btn");
    const editForm = this.$(".edit-form");
    const editInput = this.$(".edit-input");
    const editSave = this.$(".edit-save");
    editBtn.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      this.startEdit(this.events[0], editBtn);
    };
    const cancelEdit = () => {
      this.cancelEdit();
      this.editButton.focus();
    };
    this.$(".edit-cancel").onclick = cancelEdit;
    // Saving needs a new text: an unchanged one would only drop what followed and ask again (/retry does that).
    const changed = () => !this.stale && !["", this.editPrompt.text.trim()].includes(editInput.value.trim());
    editInput.oninput = () => {
      this.fitEditInput();
      editSave.disabled = !changed();
    };
    editInput.onkeydown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        cancelEdit();
      } else if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        editForm.requestSubmit();
      }
    };
    editForm.onsubmit = (e) => {
      e.preventDefault();
      if (changed()) editTurn(this, editInput.value.trim()); // Ctrl+Enter submits past a disabled button
    };
    const copyPrompt = this.$(".copy-prompt");
    copyPrompt.onclick = async (e) => {
      e.preventDefault();
      e.stopPropagation();
      await navigator.clipboard.writeText(this.text);
      copyPrompt.classList.add("copied");
      copyPrompt.setAttribute("aria-label", "Copied");
      setTimeout(() => {
        copyPrompt.classList.remove("copied");
        copyPrompt.setAttribute("aria-label", "Copy your message");
      }, 1500);
    };
    this.offerCopy();
    if (this.live) {
      this.setWhen(started / 1000);
      this.timer = setInterval(() => {
        const now = Date.now();
        this.$(".elapsed").textContent = clock(now - this.started);
        for (const e of this.el.querySelectorAll(".activity-elapsed")) e.textContent = clock(now - e._startedAt);
      }, 1000);
    } else {
      this.$(".live").hidden = true;
    }
    thread.append(this.el);
  }

  status(text) {
    const l = this.$(".live-label");
    l.textContent = plain(text);
    l.classList.remove("swap");
    void l.offsetWidth;
    l.classList.add("swap");
  }

  // The clipboard API exists only in a secure context; a message of attachments alone has no text.
  offerCopy() {
    this.$(".copy-prompt").hidden = !window.isSecureContext || this.text === "";
  }

  fitEditInput() {
    const ta = this.$(".edit-input");
    ta.style.height = "auto";
    ta.style.height = `${ta.scrollHeight}px`;
  }

  startEdit(message, button) {
    if (this.seq === null || current === null) return;
    if (editingTurn !== null) editingTurn.cancelEdit();
    editingTurn = this;
    this.editPrompt = message;
    this.editButton = button;
    closeSwipe();
    this.el.open = true;
    const formEl = this.$(".edit-form");
    if (message.steered) button.closest(".steered").append(formEl);
    else this.el.classList.add("editing");
    const ta = this.$(".edit-input");
    const err = this.$(".edit-err");
    ta.value = message.text;
    ta.disabled = false;
    this.$(".edit-cancel").disabled = false;
    this.$(".edit-save").disabled = true; // until the text changes
    err.textContent = "";
    err.hidden = true;
    this.editHint();
    formEl.hidden = false;
    this.fitEditInput();
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  }

  editHint() {
    const stops = busy ? " The turn in progress is stopped." : "";
    this.$(".edit-hint").textContent = `Replaces this message and drops everything after it.${stops} What was already done is not undone.`;
  }

  cancelEdit() {
    this.el.classList.remove("editing");
    const form = this.$(".edit-form");
    form.hidden = true;
    this.$("summary").after(form);
    this.editPrompt = null;
    const err = this.$(".edit-err");
    err.textContent = "";
    err.hidden = true;
    this.closeAnswerEdit();
    if (editingTurn === this) editingTurn = null;
    if (this.stale) this.drop();
  }

  // Its message was changed or removed elsewhere while its editor is open: it stays for the typed text alone.
  markStale() {
    this.stale = true;
    this.abandon();
    for (const btn of this.el.querySelectorAll(".edit-answer, .edit-reply")) btn.remove();
    const form = this.answerEdit === null ? this.$(".edit-form") : this.answerEdit.form;
    form.querySelector(".edit-save").disabled = true;
    const err = form.querySelector(".edit-err");
    err.textContent = "This message was changed elsewhere. Copy your text, then Cancel.";
    err.hidden = false;
  }

  // The editor takes the place of the answer's own nodes until it closes.
  startAnswerEdit(answer) {
    closeSwipe();
    if (editingTurn !== null) editingTurn.cancelEdit();
    editingTurn = this;
    const form = answerEditTpl.content.firstElementChild.cloneNode(true);
    const ta = form.querySelector(".edit-input");
    const save = form.querySelector(".edit-save");
    const old = answer.part === null ? answer.text : this.answerParts[answer.part];
    ta.value = old;
    const changed = () => !this.stale && !["", old.trim()].includes(ta.value.trim());
    save.disabled = true; // until the text changes
    const fit = () => {
      ta.style.height = "auto";
      ta.style.height = `${ta.scrollHeight + 2}px`;
    };
    const cancel = () => {
      this.cancelEdit();
      (answer.part === null ? answer.button : this.$(".turn-foot .edit-answer")).focus();
    };
    ta.oninput = () => { fit(); save.disabled = !changed(); };
    // Enter is a new line here: an answer is markdown of many lines.
    ta.onkeydown = (e) => {
      if (e.key === "Escape") { e.preventDefault(); cancel(); }
      else if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); form.requestSubmit(); }
    };
    form.querySelector(".edit-cancel").onclick = cancel;
    form.onsubmit = (e) => {
      e.preventDefault();
      if (changed()) saveAnswer(this, answer, form, ta.value.trim());
    };
    answer.nodes[0].before(form);
    for (const node of answer.nodes) node.remove();
    this.answerEdit = { form, answer, fit };
    this.el.classList.add("editing-answer");
    fit();
    ta.focus({ preventScroll: true });
    ta.setSelectionRange(0, 0);
    form.scrollIntoView({ block: "nearest" });
  }

  closeAnswerEdit() {
    if (this.answerEdit === null) return;
    const { form, answer } = this.answerEdit;
    form.replaceWith(...answer.nodes);
    this.answerEdit = null;
    this.el.classList.remove("editing-answer");
  }

  // When the message was asked.
  setWhen(ts) {
    stampTime(this.$("summary .when"), ts);
  }

  showPrompt(ev) {
    let words, box;
    if (ev.steered) {
      if (this.interruption !== null) {
        this.resultMs += this.interruption.duration_ms;
        this.interruption = null;
        this.renderOutFiles();
      }
      this.flushText();
      const flow = this.openFlow();
      this.placeSteps();
      const row = document.createElement("div");
      row.className = "steered";
      const meta = document.createElement("div");
      meta.className = "queued-meta";
      const who = document.createElement("strong");
      who.textContent = "You";
      const time = document.createElement("time");
      stampTime(time, ev.at);
      const edit = document.createElement("button");
      edit.type = "button";
      edit.className = "edit-steer";
      edit.textContent = "Edit";
      edit.onclick = () => this.startEdit(ev, edit);
      meta.append(who, time, edit);
      if (window.isSecureContext && ev.text !== "") {
        const copy = document.createElement("button");
        copy.type = "button";
        copy.textContent = "Copy";
        copy.onclick = () => copyText(copy, ev.text);
        meta.append(copy);
      }
      words = document.createElement("div");
      box = document.createElement("div");
      box.className = "shots";
      row.append(meta, words, box);
      flow.append(row);
      this.lastSteer = meta;
    } else {
      this.asked = true;
      this.text = ev.text;
      this.seq = ev.seq;
      this.offerCopy();
      this.setWhen(ev.at);
      this.$(".edit-btn").hidden = false;
      delete this.el.dataset.command;
      words = this.$(".q");
      box = this.$(".shots");
    }
    if (ev.text === "") showTyped(words, "", ev.images.length, ev.files);
    else showTyped(words, ev.text);
    for (const name of ev.images) {
      const a = document.createElement("a");
      a.href = fileUrl("uploads", name); a.target = "_blank"; a.rel = "noopener";
      const img = document.createElement("img");
      img.src = a.href; img.alt = "Attached image";
      a.append(img);
      box.append(a);
    }
    for (const file of ev.files) {
      const a = document.createElement("a");
      a.className = "file-chip";
      a.href = fileUrl("uploads", file.stored); a.target = "_blank"; a.rel = "noopener";
      a.textContent = file.name;
      box.append(a);
    }
    box.hidden = box.children.length === 0;
  }

  renderChoices(items) {
    const box = this.$(".choices");
    box.replaceChildren();
    for (const item of items) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "choice";
      // The server marks the current choice with a tick in its label; here its look says so.
      const picked = item.label.startsWith("✓ ");
      if (picked) btn.classList.add("active");
      btn.textContent = picked ? item.label.slice(2) : item.label;
      btn.onclick = () => {
        for (const b of box.querySelectorAll("button")) b.disabled = true;
        btn.classList.add("picked");
        if (busy) command(item.command);
        else ask(item.command, [], []);
      };
      box.append(btn);
    }
    box.hidden = items.length === 0;
  }

  renderBrain(ev) {
    const box = this.$(".brain");
    box.append(brainDiff(ev));
    box.hidden = false;
  }

  renderActivities() {
    const list = this.$(".activities");
    if (!this.live || this.done || this.activeTasks.size === 0) {
      list.replaceChildren();
      list.hidden = true;
      return;
    }
    const tool = (name) => {
      const e = document.createElement("span");
      e.className = "activity-tool";
      e.textContent = name;
      return e;
    };
    list.replaceChildren();
    for (const item of this.activeTasks.values()) {
      const workflow = this.workflows.get(item.id);
      const li = document.createElement("li");
      li.className = "activity";
      li.dataset.kind = item.kind;
      const badgeEl = document.createElement("span");
      badgeEl.className = "activity-kind";
      badgeEl.textContent = taskKindLabel(item.kind);
      // A workflow is known by its name: its description changes with the agent it started last.
      const desc = workflow !== undefined && workflow.name !== null ? workflow.name : item.description;
      const descEl = document.createElement("span");
      descEl.className = "activity-desc";
      descEl.textContent = desc;
      descEl.title = desc;
      li.append(badgeEl, descEl);
      // The newest "tool" of a workflow is the agent it started last, which has a row of its own.
      if (item.lastTool !== null && workflow === undefined) li.append(tool(item.lastTool));
      li.append(activityClock(item.startedAt), taskControls(item.id, false));
      if (workflow !== undefined && workflow.agents.size > 0) {
        const counts = document.createElement("span");
        counts.className = "workflow-counts";
        counts.textContent = workflowCounts(workflow.agents);
        const rows = document.createElement("ul");
        rows.className = "workflow-agents";
        const agents = [...workflow.agents.values()];
        const listed = agents.filter((a) => a.state === "running").concat(agents.filter((a) => a.state === "failed"));
        for (const agent of listed.slice(0, WORKFLOW_ROWS)) {
          const row = document.createElement("li");
          row.dataset.state = agent.state;
          const labelEl = document.createElement("span");
          labelEl.className = "agent-label";
          labelEl.textContent = agent.label;
          labelEl.title = agent.label;
          row.append(labelEl);
          if (agent.state === "running") {
            if (agent.tool !== null) row.append(tool(agent.tool));
            row.append(activityClock(agent.startedAt));
          }
          rows.append(row);
        }
        if (listed.length > WORKFLOW_ROWS) {
          const more = document.createElement("li");
          more.className = "more";
          more.textContent = `+${listed.length - WORKFLOW_ROWS} more`;
          rows.append(more);
        }
        li.append(counts, rows);
      }
      list.append(li);
    }
    list.hidden = false;
  }

  toolStatus() {
    if (!this.live || this.done || this.pendingQuestionId !== null || this.waiting || this.stopping) return;
    const count = this.pendingTools.size;
    if (!count) this.status("Thinking");
    else if (count === 1) this.status("Working");
    else this.status(`Running ${count} tools`);
  }

  // A call and the task it starts share one row. A background task can outlive the tool result.
  callStatus(d) {
    const failed = d.classList.contains("failed");
    const pending = this.pendingTools.has(d.dataset.callId) || d.dataset.task === "running";
    const running = pending && !failed && !this.done;
    const state = d.querySelector(".call-state");
    state.textContent = failed ? "Failed" : running ? "Running" : pending ? "No result" : "Done";
    const clockEl = state.parentElement.querySelector(".activity-elapsed");
    if (!running || !this.live) {
      clockEl?.remove();
    } else if (clockEl === null) {
      state.after(activityClock(Date.now()));
    }
    const summary = state.parentElement;
    const waiting = String(this.pendingTools.has(d.dataset.callId));
    const controls = summary.querySelector(".task-controls");
    const wanted = running && this.live && d.dataset.task === "running";
    if (controls !== null && wanted && controls.dataset.waiting === waiting) return;
    controls?.remove();
    if (!wanted) return;
    const fresh = taskControls(d.dataset.taskId, waiting === "true");
    fresh.dataset.waiting = waiting;
    summary.append(fresh);
  }

  handleTask(ev) {
    const tid = ev.task_id;
    const tuid = ev.tool_use_id;
    // Only the task of a workflow names one or lists agents. Task events stored before workflows were
    // shown have neither field.
    let workflow = this.workflows.get(tid);
    if (workflow === undefined && (ev.workflow_name || ev.workflow)) {
      workflow = { name: null, agents: new Map() };
      this.workflows.set(tid, workflow);
    }
    if (ev.workflow_name) workflow.name = ev.workflow_name;
    if (ev.workflow) {
      const now = Date.now();
      // Only the agents whose state or tool changed.
      for (const a of ev.workflow) {
        const prev = workflow.agents.get(a.index);
        // A failed agent that the workflow tries again starts over.
        const fresh = prev === undefined || (a.state === "running" && prev.state !== "running");
        workflow.agents.set(a.index, { label: a.label, state: a.state, tool: a.tool, startedAt: fresh ? now : prev.startedAt });
      }
    }
    if (ev.phase === "done" && tuid !== null && this.workflowCards.has(tuid)) {
      this.workflowCards.get(tuid).refresh();
    }
    let rec = this.taskSteps.get(tid);
    // Progress events may omit the tool id. Never match by description: parallel calls can be identical.
    const call = rec !== undefined ? rec.call : (workflow === undefined ? this.steps.get(tuid) : undefined);
    if (call !== undefined) {
      call.dataset.task = ev.phase === "done" ? "done" : "running";
      call.dataset.taskId = tid;
    } else if (this.live && !this.done) {
      if (ev.phase === "done") {
        this.activeTasks.delete(tid);
        this.renderActivities();
        if (ev.summary) this.status(ev.summary.split("\n")[0]);
      } else {
        const prev = this.activeTasks.get(tid);
        const entry = {
          id: tid,
          kind: workflow !== undefined ? "workflow" : (ev.task_type !== null ? taskKind(ev.task_type) : (prev !== undefined ? prev.kind : "task")),
          description: ev.description ? ev.description : (prev !== undefined ? prev.description : tid),
          lastTool: ev.last_tool !== null ? ev.last_tool : (prev !== undefined ? prev.lastTool : null),
          status: ev.status !== null ? ev.status : (prev !== undefined ? prev.status : "running"),
          startedAt: prev !== undefined ? prev.startedAt : Date.now(),
        };
        this.activeTasks.set(tid, entry);
        this.renderActivities();
        if (workflow !== undefined && workflow.name !== null) {
          this.status(`Workflow ${workflow.name}`);
        } else {
          const suffix = entry.lastTool !== null ? ` (${entry.lastTool})` : "";
          this.status(`${taskKindLabel(entry.kind)}: ${entry.description}${suffix}`);
        }
      }
    }

    if (rec === undefined) {
      const kind = workflow !== undefined ? "workflow" : taskKind(ev.task_type);
      const desc = ev.description ? ev.description : tid;
      const d = call ?? this.addStep(taskKindLabel(kind), desc, false);
      rec = {
        call,
        details: d,
        whoEl: d.querySelector(".who"),
        whatEl: d.querySelector(".what"),
        preEl: null,
        outEl: null,
        lastSummary: null,
        kind,
        description: desc,
        status: ev.status,
        lastTool: ev.last_tool,
        lines: [],
      };
      this.taskSteps.set(tid, rec);
    } else {
      if (workflow !== undefined || ev.task_type !== null) {
        rec.kind = workflow !== undefined ? "workflow" : taskKind(ev.task_type);
        if (!call) rec.whoEl.textContent = taskKindLabel(rec.kind);
      }
      if (ev.description) rec.description = ev.description;
      if (ev.last_tool !== null) rec.lastTool = ev.last_tool;
      if (ev.status !== null) rec.status = ev.status;
    }

    // A workflow is listed by its name and its agents; any other task by its description and newest tool.
    let what = rec.description;
    if (call) {
      const last = call.querySelector(".activity-tool");
      if (ev.phase === "done" || rec.lastTool === call.dataset.tool) last?.remove();
      else if (rec.lastTool !== null) {
        const badge = last ?? document.createElement("span");
        badge.className = "activity-tool";
        badge.textContent = rec.lastTool;
        if (!last) rec.whatEl.after(badge);
      }
    } else if (workflow !== undefined) {
      what = workflow.name !== null ? workflow.name : rec.description;
      if (workflow.agents.size > 0) what += ` · ${workflowCounts(workflow.agents)}`;
    } else if (ev.phase !== "done" && rec.lastTool !== null) {
      what += ` (${rec.lastTool})`;
    }
    if (!call) rec.whatEl.textContent = ev.phase === "done" && rec.status !== null ? `${what} · ${rec.status}` : what;
    if (rec.status === "failed" || rec.status === "killed") rec.details.classList.add("failed");

    if (call) this.callStatus(call);

    const line = taskStepLine(ev);
    if (rec.lines.length === 0 || rec.lines[rec.lines.length - 1] !== line) {
      rec.lines.push(line);
      if (rec.preEl === null) {
        rec.preEl = document.createElement("pre");
        rec.details.append(rec.preEl);
      }
      rec.preEl.textContent = rec.lines.join("\n");
    }
    if (ev.phase === "done" && ev.summary) {
      if (rec.outEl === null) {
        rec.outEl = document.createElement("pre");
        rec.outEl.className = "out";
        rec.outEl.textContent = ev.summary;
        rec.lastSummary = ev.summary;
        rec.details.append(rec.outEl);
      } else if (ev.summary !== rec.lastSummary) {
        rec.outEl.textContent = ev.summary;
        rec.lastSummary = ev.summary;
      }
    }
  }

  // What a turn asks or says goes under everything it already showed: once an answer or an image stands in the answer
  // box, a new pair of boxes opens below it.
  openFlow() {
    if (!this.answerEl.hidden) {
      this.passed.push({ flow: this.flow, answerEl: this.answerEl });
      this.flow = document.createElement("div");
      this.flow.className = "questions";
      this.answerEl = document.createElement("div");
      this.answerEl.className = "answer";
      this.answerEl.hidden = true;
      this.$(".reply > .msg-meta").before(this.flow, this.answerEl);
    }
    this.flow.hidden = false;
    return this.flow;
  }

  // Render a public update in sequence. Replays wait until the next event proves it is not the final answer.
  say(text) {
    const follow = this.live && editingTurn === null && scrollingTo === null && endOnScreen(FOLLOW_PX);
    const el = document.createElement("div");
    el.className = "answer interim";
    el.innerHTML = markdown(text);
    el.prepend(document.createComment("message"));
    this.openFlow().append(el);
    for (const block of el.querySelectorAll("pre, .table-scroll")) fits.observe(block);
    this.pendingEl = el;
    // To the end of the thread, but never past the first line of the message.
    if (follow) el.scrollIntoView({ block: "start" });
  }

  think(text) {
    const follow = this.live && editingTurn === null && scrollingTo === null && endOnScreen(FOLLOW_PX);
    const li = thoughtRow(text);
    this.stepList.append(li);
    for (const block of li.querySelectorAll("pre, .table-scroll")) fits.observe(block);
    if (follow) li.scrollIntoView({ block: "start" });
  }

  // Only the provisional copy of the final answer goes away.
  clearPending() {
    this.pendingEl?.remove();
    this.pendingEl = null;
    for (const { flow } of this.passed) flow.hidden = !flow.hasChildNodes();
    if (this.flow.hasChildNodes()) return;
    if (this.passed.length > 0 && this.answerEl.hidden) {
      this.flow.remove();
      this.answerEl.remove();
      ({ flow: this.flow, answerEl: this.answerEl } = this.passed.pop());
    } else {
      this.flow.hidden = true;
    }
  }

  // Each stretch of work goes above the update or question it led to. A pending question tool ends later.
  placeSteps(anchor = null) {
    const before = [...this.stepList.children].filter((li) => {
      const d = li.querySelector(":scope > .step");
      return this.done || d === null || d.dataset.tool !== "mcp__pris__ask_user" || d.querySelector(".out") !== null;
    });
    if (before.length === 0) return;
    const list = document.createElement("ol");
    list.className = "steps";
    list.append(...before);
    if (anchor) anchor.before(list);
    else this.flow.append(list);
  }

  // Each message from the owner stays between the stretches of work it separates.
  foldTrail() {
    if (this.pendingText === null) return;
    const place = this.pendingEl === null ? null : this.pendingEl.getBoundingClientRect().top;
    this.openFlow();
    this.placeSteps(this.pendingEl);
    let parts = [];
    for (const el of [...this.passed, this].flatMap(({ flow }) => [...flow.children])) {
      if (el === this.pendingEl || el.matches(".steered, .trail-card")) {
        this.foldParts(parts);
        parts = [];
      } else {
        parts.push(el);
      }
    }
    this.foldParts(parts);
    this.foldShots();
    // The newest message stays where it is being read.
    if (place !== null && place < window.innerHeight) window.scrollBy({ top: this.pendingEl.getBoundingClientRect().top - place, behavior: "instant" });
  }

  foldParts(parts) {
    if (parts.length === 0) return;
    const card = document.createElement("div");
    card.className = "trail-card";
    const trail = document.createElement("details");
    trail.className = "trail";
    const count = document.createElement("summary");
    count.className = "steps-toggle";
    const held = parts.reduce((n, el) => n + (el.classList.contains("steps") ? el.children.length : 1), 0);
    const name = () => { count.textContent = `${trail.open ? "Hide" : "Show"} steps (${held})`; };
    name();
    trail.ontoggle = name;
    const body = document.createElement("div");
    body.className = "trail-body";
    parts[0].before(card);
    body.append(...parts);
    trail.append(count, body);
    card.append(trail);
  }

  // A result can come after a steer, but its images belong with the call.
  foldShots() {
    if (!this.toolShots.hasChildNodes()) return;
    const shown = [...this.steps.values()]
      .filter((d) => d.dataset.tool === "mcp__pris__show_image" && d.querySelector(".out") !== null && !d.classList.contains("failed"))
      .map((d) => d.dataset.file);
    for (const [, path] of this.pendingText.matchAll(/!\[[^\]]*\]\(<?([^)>\s]+)/g)) shown.push(path);
    const images = [...this.toolShots.children].filter(({ dataset }) => !("file" in dataset) || !shown.some((path) => dataset.file === path || dataset.file.endsWith(`/${path}`)));
    this.toolShots.replaceChildren();
    this.toolShots.hidden = true;
    for (const [card, links] of Map.groupBy(images, (link) => this.steps.get(link.dataset.callId).closest(".trail-card"))) {
      const strip = document.createElement("div");
      strip.className = "tool-shots";
      strip.append(...links);
      card.append(strip);
    }
  }

  renderQuestion(ev) {
    const box = this.openFlow();
    const card = document.createElement("div");
    card.className = "question-card";
    card.dataset.qid = ev.id;
    card.dataset.state = "pending";

    const head = document.createElement("div");
    head.className = "question-head";
    const badgeEl = document.createElement("span");
    badgeEl.className = "question-badge";
    badgeEl.textContent = "Question";
    const statusEl = document.createElement("span");
    statusEl.className = "question-status";
    head.append(badgeEl, statusEl);

    const textEl = document.createElement("div");
    textEl.className = "question-text question-md";
    textEl.innerHTML = markdown(ev.question, QUESTION_MD);
    card.append(head, textEl);

    const interactive = this.live && !this.done;
    // Measured before anything is added: only a view on the end follows the question down. With the slack: a composer
    // that grew under the scroll to a new message (Stop, Queue) leaves the end just under it.
    const atEnd = interactive && endOnScreen(FOLLOW_PX);
    const said = this.pendingText;
    this.placeSteps();
    if (said !== null) {
      this.pendingEl?.remove();
      const lead = document.createElement("div");
      lead.className = "question-lead question-md";
      lead.innerHTML = markdown(said);
      box.append(lead);
      this.pendingText = null;
      this.pendingEl = null;
    }
    let optionsWrap = null;
    let sendPicked = null; // the button that sends what is picked, where a press on an option only picks
    let hint = null;       // why that button does nothing yet
    let multi = false;
    let previewed = false;
    if (ev.options !== null && ev.options.length > 0) {
      optionsWrap = document.createElement("div");
      optionsWrap.className = "question-options";
      // Question events stored before multi-select existed have no multi field.
      multi = "multi" in ev && ev.multi;
      optionsWrap.classList.toggle("multi", multi);
      // With previews to compare, a tap picks the option and Send answers.
      previewed = !multi && ev.options.some((o) => o.preview !== undefined);
      optionsWrap.classList.toggle("previewed", previewed);
      let choices = optionsWrap;
      let previews = null;
      if (previewed) {
        choices = document.createElement("div");
        choices.className = "choice-list";
        previews = document.createElement("div");
        previews.className = "question-previews";
        optionsWrap.append(choices, previews);
      }
      if (multi) {
        const note = document.createElement("p");
        note.className = "question-note multi-note";
        note.textContent = "Pick any number.";
        card.append(note);
      }
      for (const [i, raw] of ev.options.entries()) {
        // ...and list their options as plain labels.
        const opt = typeof raw === "string" ? { label: raw, description: "" } : raw;
        // The button holds the label and is stretched over the whole choice; the description is its sibling,
        // so that a link in it is followed without picking the option.
        const choice = document.createElement("div");
        choice.className = "choice";
        choice.dataset.label = opt.label;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "choice-pick";
        const name = document.createElement("span");
        name.className = "choice-label";
        name.innerHTML = inlineMarkdown(opt.label);
        btn.append(name);
        choice.append(btn);
        if (opt.description) {
          const desc = document.createElement("div");
          desc.className = "choice-desc question-md";
          desc.id = `choice-desc-${ev.id}-${i}`;
          desc.innerHTML = markdown(opt.description, QUESTION_MD);
          // No chart frame inside a choice: a linked chart opens from its link.
          for (const frame of desc.querySelectorAll(".embed")) frame.remove();
          btn.setAttribute("aria-describedby", desc.id);
          choice.append(desc);
        }
        if (previewed) {
          const figure = document.createElement("figure");
          figure.className = "question-figure";
          const caption = document.createElement("figcaption");
          caption.innerHTML = inlineMarkdown(opt.label);
          const box = document.createElement("div");
          box.className = "question-preview question-md";
          if (opt.preview === undefined) {
            box.textContent = "No preview.";
          } else {
            box.innerHTML = markdown(opt.preview, QUESTION_MD);
            for (const frame of box.querySelectorAll(".embed")) frame.remove();
          }
          figure.append(caption, box);
          previews.append(figure);
          choice.addEventListener("focusin", () => showPreview(optionsWrap, i));
        }
        btn.disabled = !interactive;
        if (multi) {
          btn.setAttribute("aria-pressed", "false");
          btn.onclick = () => {
            this.pick(ev.id, choice, !choice.classList.contains("picked"));
            this.choiceChanged(ev.id);
          };
        } else if (previewed) {
          btn.setAttribute("aria-pressed", "false");
          btn.onclick = () => {
            for (const other of choices.children) this.pick(ev.id, other, other === choice);
            showPreview(optionsWrap, i);
            this.choiceChanged(ev.id);
          };
        } else {
          btn.onclick = () => submitQuestionAnswer(ev.id, opt.label, this);
        }
        choices.append(choice);
      }
      if (previewed) showPreview(optionsWrap, 0);
      if (multi || previewed) {
        sendPicked = document.createElement("button");
        sendPicked.type = "button";
        sendPicked.className = "question-send picked-send";
        sendPicked.textContent = "Send";
        sendPicked.disabled = true;
        sendPicked.onclick = () => submitQuestionAnswer(ev.id, multi ? this.answerWith(ev.id, inputEl.value) : this.picked(ev.id)[0], this);
        // On its way to Send, the pane goes back to what Send sends.
        if (previewed) sendPicked.onfocus = () => showPickedPreview(optionsWrap);
        hint = document.createElement("span");
        hint.className = "question-note";
        hint.textContent = "Pick an option or write an answer.";
        const row = document.createElement("div");
        row.className = "picked-row";
        row.hidden = !interactive;
        row.append(sendPicked, hint);
        optionsWrap.append(row);
      }
      // As native radios and checkboxes in a form: the arrows move between the options (picking, where Send is what
      // answers), and Enter sends what is chosen. With previews, Enter on an option not picked yet is a press: it picks.
      optionsWrap.onkeydown = (e) => {
        if (!e.target.matches(".choice-pick") || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
        const picks = previewed && !e.target.closest(".choice").classList.contains("picked");
        if (e.key === "Enter" && sendPicked !== null && !sendPicked.disabled && !picks) {
          e.preventDefault();
          if (!e.repeat) sendPicked.click();
          return;
        }
        const step = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[e.key];
        if (step === undefined) return;
        e.preventDefault();
        const all = [...optionsWrap.querySelectorAll(".choice-pick")];
        const next = all[(all.indexOf(e.target) + step + all.length) % all.length];
        next.focus();
        if (previewed) next.click();
      };
      card.append(optionsWrap);
    }

    const customForm = document.createElement("form");
    customForm.className = "question-custom";
    customForm.hidden = !interactive;
    const inputEl = document.createElement("input");
    inputEl.type = "text";
    inputEl.className = "question-input";
    inputEl.placeholder = optionsWrap !== null ? "Or type a custom answer..." : "Type your answer...";
    inputEl.setAttribute("aria-label", "Answer");
    const sendBtn = document.createElement("button");
    sendBtn.type = "submit";
    sendBtn.className = "question-send";
    sendBtn.textContent = "Reply";
    customForm.append(inputEl, sendBtn);
    customForm.onsubmit = (e) => {
      e.preventDefault();
      submitQuestionAnswer(ev.id, this.answerWith(ev.id, inputEl.value), this);
    };
    // With previews there is one answer: choosing to write it, by a click into the field or by typing, drops the pick.
    const own = () => {
      if (previewed) {
        for (const choice of optionsWrap.querySelectorAll(".choice")) this.pick(ev.id, choice, false);
        showPreview(optionsWrap, 0);
      }
      this.choiceChanged(ev.id);
    };
    inputEl.onclick = own;
    inputEl.oninput = own;

    const answerEl = document.createElement("div");
    answerEl.className = "question-answer";
    answerEl.hidden = true;

    const errEl = document.createElement("p");
    errEl.className = "question-err";
    errEl.hidden = true;

    card.append(customForm, answerEl, errEl);
    box.append(card);
    // Following a link must not leave the question behind.
    for (const a of box.querySelectorAll("a[href]")) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
    box.hidden = false;

    this.questions.set(ev.id, {
      card,
      statusEl,
      optionsWrap,
      customForm,
      inputEl,
      sendBtn,
      answerEl,
      errEl,
      sendPicked,
      hint,
      multi,
      previewed,
      key: answerKey(current, ev.id),
      status: "pending",
    });

    if (interactive) {
      this.restoreChoice(ev.id);
      // A typed reply answers the first question still open.
      if (this.pendingQuestionId === null) this.pendingQuestionId = ev.id;
      this.status("Waiting for your answer");
      syncComposer();
      if (atEnd) this.showQuestion();
    }
  }

  // A request to run something on somebody's computer. Its buttons show only to the owner (syncAsks).
  renderAsk(ev) {
    const atEnd = this.live && !this.done && endOnScreen(FOLLOW_PX);
    this.flushText();
    const card = askCard(ev);
    this.asks.set(ev.id, card);
    this.openFlow().append(card);
    if (!this.live || this.done) return;
    this.status(`Waiting for ${ev.owner} to approve`);
    loadAsks();
    if (atEnd) card.scrollIntoView({ block: "nearest" });
  }

  updateAsk(ev) {
    const card = this.asks.get(ev.id);
    if (card === undefined) throw new Error(`update of unknown request ${ev.id}`);
    settleAsk(card, ev);
    if (!this.live || this.done || ev.status === "pending") return;
    this.status(ev.status === "running" ? "Running on the computer" : "Thinking");
    loadAsks();
  }

  pendingCards() {
    return [...this.questions.values()].filter((rec) => rec.status === "pending").map((rec) => rec.card);
  }

  // Brings the end of the thread into view, but never past the first line of the question that waits.
  showQuestion() {
    this.el.open = true;
    this.pendingCards()[0].scrollIntoView({ block: "start" });
  }

  pick(qid, choice, on) {
    choice.classList.toggle("picked", on);
    choice.querySelector(".choice-pick").setAttribute("aria-pressed", String(on));
  }

  picked(qid) {
    const { optionsWrap } = this.questions.get(qid);
    return optionsWrap === null ? [] : [...optionsWrap.querySelectorAll(".choice.picked")].map((c) => c.dataset.label);
  }

  // A multi-select's answer is its ticks and, as one more, what the person wrote.
  answerWith(qid, text) {
    if (!this.questions.get(qid).multi) return text;
    return [...this.picked(qid), text.trim()].filter((part) => part !== "").join("; ");
  }

  // Reply and Send are live once there is something for them to send.
  syncQuestion(qid) {
    const rec = this.questions.get(qid);
    const typed = rec.inputEl.value.trim() !== "";
    const picks = this.picked(qid).length;
    rec.sendBtn.disabled = !typed || (rec.previewed && picks > 0);
    // Options with previews are one Tab stop, as a radio group: the picked one, or the first. The arrows move among them.
    if (rec.previewed) {
      const all = [...rec.optionsWrap.querySelectorAll(".choice-pick")];
      const stop = Math.max(all.findIndex((b) => b.closest(".choice").classList.contains("picked")), 0);
      all.forEach((b, i) => { b.tabIndex = i === stop ? 0 : -1; });
    }
    if (rec.sendPicked === null) return;
    const n = picks + (rec.multi && typed ? 1 : 0);
    rec.sendPicked.disabled = n === 0;
    if (rec.multi) rec.sendPicked.textContent = n === 0 ? "Send" : `Send (${n})`;
    rec.hint.hidden = n > 0 || typed;
  }

  choiceChanged(qid) {
    const picked = this.picked(qid);
    const { inputEl: { value: text }, key } = this.questions.get(qid);
    if (picked.length === 0 && text === "") localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify({ picked, text }));
    this.syncQuestion(qid);
  }

  restoreChoice(qid) {
    const rec = this.questions.get(qid);
    const kept = localStorage.getItem(rec.key);
    if (kept !== null) {
      const { picked, text } = JSON.parse(kept);
      rec.inputEl.value = text;
      if (picked.length > 0) {
        for (const choice of rec.optionsWrap.querySelectorAll(".choice")) this.pick(qid, choice, picked.includes(choice.dataset.label));
        if (rec.previewed) showPickedPreview(rec.optionsWrap);
      }
    }
    this.syncQuestion(qid);
  }

  setQuestionControlsDisabled(qid, disabled) {
    const rec = this.questions.get(qid);
    if (rec === undefined) throw new Error(`unknown question ${qid}`);
    if (rec.optionsWrap !== null) {
      for (const b of rec.optionsWrap.querySelectorAll(".choice-pick, .picked-send")) b.disabled = disabled;
    }
    rec.inputEl.disabled = disabled;
    rec.sendBtn.disabled = disabled;
    if (!disabled) this.syncQuestion(qid);
    else if (rec.hint !== null) rec.hint.hidden = true;
  }

  setQuestionError(qid, message) {
    const rec = this.questions.get(qid);
    if (rec === undefined) throw new Error(`unknown question ${qid}`);
    rec.errEl.textContent = message;
    rec.errEl.hidden = message === "";
  }

  resolveQuestion(qid, answer, status) {
    const rec = this.questions.get(qid);
    if (rec === undefined) throw new Error(`answer for unknown question ${qid}`);
    rec.status = status;
    rec.card.dataset.state = status;
    localStorage.removeItem(rec.key);
    this.setQuestionControlsDisabled(qid, true);
    rec.customForm.hidden = true;
    rec.errEl.hidden = true;
    rec.errEl.textContent = "";
    if (status === "answered") {
      rec.statusEl.textContent = "Answered";
      if (rec.optionsWrap !== null) {
        // A multi-select answer is its labels joined with "; ".
        const picked = new Set(answer === null ? [] : answer.split("; "));
        for (const b of rec.optionsWrap.querySelectorAll(".choice")) b.classList.toggle("picked", picked.has(b.dataset.label));
        for (const row of rec.optionsWrap.querySelectorAll(".picked-row")) row.hidden = true;
        showPickedPreview(rec.optionsWrap);
      }
      if (answer !== null) {
        // Picked labels show as on their buttons; a typed answer shows as typed.
        const labels = [...rec.card.querySelectorAll(".choice")].map((c) => c.dataset.label);
        const parts = answer.split("; ");
        if (parts.every((part) => labels.includes(part))) rec.answerEl.innerHTML = parts.map(inlineMarkdown).join("; ");
        else rec.answerEl.textContent = answer;
        rec.answerEl.hidden = false;
      }
    } else if (status === "cancelled") {
      rec.statusEl.textContent = "Cancelled";
    } else if (status === "timeout") {
      rec.statusEl.textContent = "Timed out";
    } else {
      rec.statusEl.textContent = status;
    }

    let nextPending = null;
    for (const [id, item] of this.questions.entries()) {
      if (item.status === "pending") { nextPending = id; break; }
    }
    this.pendingQuestionId = nextPending;
    if (this.live && !this.done && this.pendingQuestionId === null) this.status("Thinking");
    // The rail must not go on offering buttons for what this turn has just resolved.
    if (this.live && !this.done) loadHistory();
    syncComposer();
  }

  addStep(who, what, failed) {
    const li = document.createElement("li");
    const d = document.createElement("details");
    d.className = "step" + (failed ? " failed" : "");
    const s = document.createElement("summary");
    if (who !== null) { const w = document.createElement("span"); w.className = "who"; w.textContent = who; s.append(w); }
    const t = document.createElement("span"); t.className = "what"; t.textContent = what;
    s.append(t);
    d.append(s);
    li.append(d);
    this.stepList.append(li);
    return d;
  }

  addNote(who, text) {
    const li = noteRow(who, text);
    this.stepList.append(li);
    return li;
  }

  flushText() {
    if (this.pendingText === null) return;
    if (this.pendingText.trim()) {
      if (this.pendingEl === null) this.say(this.pendingText);
      const el = this.pendingEl;
      this.placeSteps(el);
      el.classList.add("past");
      if (this.pendingSeq !== null) {
        const button = document.createElement("button");
        button.type = "button"; button.className = "edit-answer"; button.textContent = "Edit";
        button.setAttribute("aria-label", "Edit this reply");
        const reply = { seq: this.pendingSeq, part: null, text: this.pendingText, nodes: [...el.childNodes], button };
        button.onclick = () => this.startAnswerEdit(reply);
        el.append(button);
      }
    }
    this.pendingEl = null;
    this.pendingText = null;
  }

  // Shows the newest main-thread text as an answer. A turn that answered while a background task ran has
  // one part per answer, with a rule between them.
  showAnswer() {
    // The answer stands where its provisional copy did.
    const place = this.pendingEl === null ? null : this.pendingEl.getBoundingClientRect().top;
    this.clearPending();
    if (this.pendingText === null) return;
    const a = this.answerEl;
    // The foot edits the newest answer: one that another follows gets a button of its own.
    if (this.lastAnswer !== null) {
      const earlier = this.lastAnswer;
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "edit-answer"; btn.textContent = "Edit answer";
      btn.onclick = () => this.startAnswerEdit(earlier);
      earlier.box.append(btn);
    }
    if (!a.hidden) a.append(document.createElement("hr"));
    // The comment keeps the answer's place even when its markdown draws nothing.
    const from = a.childNodes.length;
    a.append(document.createComment("answer"));
    a.insertAdjacentHTML("beforeend", markdown(this.pendingText));
    for (const block of a.querySelectorAll("pre, .table-scroll")) fits.observe(block);
    a.hidden = false;
    this.lastAnswer = this.pendingSeq === null ? null
      : { seq: this.pendingSeq, part: this.answerParts.length, nodes: [...a.childNodes].slice(from), box: a };
    this.answerParts.push(this.pendingText);
    // The newest answer's time: in the foot under a pointer, with the answer's actions on a touch screen.
    for (const el of this.el.querySelectorAll(".reply .when, .turn-foot .when")) {
      if (this.pendingAt === null) el.hidden = true;
      else stampTime(el, this.pendingAt);
    }
    for (const btn of this.el.querySelectorAll(".turn-foot .edit-answer, .edit-reply")) btn.hidden = this.lastAnswer === null;
    for (const btn of this.el.querySelectorAll(".copy-answer, .copy-reply")) btn.hidden = !window.isSecureContext;
    if (place !== null && place < window.innerHeight) window.scrollBy({ top: a.getBoundingClientRect().top - place, behavior: "instant" });
    this.pendingText = null;
  }

  // An image the agent showed with show_image, in the answer column where it called the tool.
  showImage({ filename, caption }) {
    this.shown.add(filename);
    const fig = document.createElement("figure");
    fig.className = "shown";
    const link = thumb(fileUrl("out", filename), caption ? caption : filename);
    fig.append(link);
    if (caption) {
      const cap = document.createElement("figcaption");
      cap.textContent = caption;
      fig.append(cap);
    }
    const a = this.answerEl;
    a.append(fig);
    a.hidden = false;
  }

  // Files the turn wrote to out/ that neither show_image nor the answer's own links already put on screen.
  renderOutFiles() {
    const box = this.$(".outputs");
    const onScreen = new Set([...this.el.querySelectorAll(":is(.answer, .question-lead):not(.trail *) :is(img[src], a[href])")].map((e) => (e.tagName === "IMG" ? e.src : e.href)));
    for (const name of this.outFiles.splice(0)) {
      const url = fileUrl("out", name);
      if (this.shown.has(name) || onScreen.has(new URL(url, location.href).href)) continue;
      if (/\.(png|jpe?g|gif|webp|svg)$/i.test(name)) {
        box.append(thumb(url, name));
      } else if (/\.(mp3|m4a|ogg|opus|wav|flac|aac)$/i.test(name)) {
        box.append(player("audio", url, name));
      } else if (/\.(mp4|webm|mov)$/i.test(name)) {
        box.append(player("video", url, name));
      } else {
        const chip = document.createElement("a");
        chip.className = "file-chip";
        chip.href = url; chip.target = "_blank"; chip.rel = "noopener";
        chip.textContent = name;
        box.append(chip);
      }
    }
    box.hidden = box.children.length === 0;
  }

  // The model line follows a live turn: the API names its model with the first output (again after a skill,
  // which can switch it), and the end of a turn or a command's reply can change what the next one runs on.
  followModel(ev) {
    if (ev.agent) return;
    const output = ev.type === "thinking" || ev.type === "text" || ev.type === "tool_use";
    const skillLoaded = ev.type === "tool_result" && this.steps.get(ev.tool_use_id).dataset.tool === "Skill";
    if (skillLoaded) this.modelSeen = false;
    else if (output && !this.modelSeen) this.modelSeen = true;
    else if (ev.type !== "result" && ev.type !== "error") return;
    loadModelLine();
  }

  // One event that cannot be drawn becomes a note in its turn; the rest of the conversation still renders.
  render(ev) {
    if ("seq" in ev) this.events.push(ev);
    try {
      this.event(ev);
      if (this.live) this.followModel(ev);
    } catch (err) {
      console.error(err, ev);
      this.addNote("Render error", `${ev.type}: ${err.message}`);
      this.stepList.lastElementChild.classList.add("failed");
    }
    if ("seq" in ev) this.lastSeq = ev.seq;
    // Only a stored event has a seq (a command's reply has none). A turn out of the thread shows nothing.
    if ((ev.type === "result" || ev.type === "error") && "seq" in ev && this.el.isConnected) answerDrawn(ev.seq);
  }

  event(ev) {
    const who = ev.agent ? "Subagent" : null;
    // The model is at work again after an answer it gave while a background task ran.
    if (!ev.agent && (ev.type === "thinking" || ev.type === "text" || ev.type === "tool_use")) this.waiting = false;
    switch (ev.type) {
      case "user":
        this.showPrompt(ev);
        return;
      case "thinking":
        if (ev.agent) return;
        // Summaries can be empty (the model thought but left nothing to summarise).
        if (ev.text.trim() !== "") {
          this.flushText();
          this.think(ev.text);
        }
        this.toolStatus();
        return;
      case "text":
        if (ev.agent) { this.addNote(who, ev.text); this.status(`Subagent: ${ev.text.split("\n")[0]}`); return; }
        this.flushText();
        this.pendingText = ev.text;
        this.pendingAt = "at" in ev ? ev.at : null;
        // Only a stored message of the model can be rewritten. A command's reply has no seq, and /resume's
        // search shows the events of another conversation.
        this.pendingSeq = "seq" in ev && "msg_id" in ev && !("command" in this.el.dataset) ? ev.seq : null;
        if (this.live && !this.done && ev.text.trim() !== "") this.say(ev.text);
        this.toolStatus();
        return;
      case "choices":
        this.renderChoices(ev.items);
        return;
      case "question":
        this.renderQuestion(ev);
        return;
      case "question_answered":
        this.resolveQuestion(ev.id, ev.answer, ev.status);
        return;
      case "bridge_request":
        this.renderAsk(ev);
        return;
      case "bridge_update":
        this.updateAsk(ev);
        return;
      case "approval": {
        this.flushText();
        const line = document.createElement("p");
        line.className = "approval-line";
        line.dataset.state = "pending";
        line.textContent = `Waiting for approval: ${ev.summary} (R$ ${ev.amount.toFixed(2)})`;
        const box = this.$(".approvals");
        box.append(line);
        box.hidden = false;
        this.approvals.set(ev.id, line);
        if (this.live && !this.done) this.status("Waiting for approval");
        return;
      }
      case "approval_decided": {
        const line = this.approvals.get(ev.id);
        if (line === undefined) throw new Error(`decision for unknown approval ${ev.id}`);
        line.dataset.state = ev.status;
        // decided_by is null on a timeout.
        line.textContent = `Approval ${ev.status}` + (ev.decided_by !== null ? ` by ${ev.decided_by}` : "");
        if (this.live && !this.done) this.status("Thinking");
        return;
      }
      case "task":
        this.handleTask(ev);
        return;
      case "notice": {
        const n = this.$(".notice");
        // A turn can carry several notices: each goes on its own line.
        n.textContent = n.hidden ? ev.text : n.textContent + "\n" + ev.text;
        n.hidden = false;
        return;
      }
      case "note":
        this.addNote(null, ev.text);
        return;
      case "retry":
        if (this.live && !this.done) this.status(ev.text);
        return;
      case "brain":
        this.renderBrain(ev);
        return;
      case "prompt":
        if (ev.agent) this.addNote("Task", ev.text);
        return;
      case "tool_use": {
        // The text before a question shows with its card (renderQuestion).
        if (!ev.agent && ev.name !== "mcp__pris__ask_user") this.flushText();
        // Listed under the tool's name first: a label that cannot be built still leaves the call, its input, and later its result in the list.
        const name = ev.name.replace(/^mcp__/, "").replaceAll("__", ": ");
        const d = this.addStep(who === null ? name : `${who} · ${name}`, "", false);
        d.dataset.tool = ev.name;
        const state = document.createElement("span");
        state.className = "call-state";
        d.querySelector("summary").append(state);
        d.dataset.callId = ev.id;
        this.steps.set(ev.id, d);
        this.pendingTools.add(ev.id);
        this.callStatus(d);
        this.toolStatus();
        const pre = document.createElement("pre");
        // Bash shows the raw command string when present; malformed or non-Bash inputs fall back to JSON.
        pre.textContent = ev.name === "Bash" && ev.input !== null && typeof ev.input === "object" && typeof ev.input.command === "string"
          ? ev.input.command
          : JSON.stringify(ev.input, null, 2);
        d.append(pre);
        if (ev.name === "Read") d.dataset.file = ev.input.file_path;
        if (ev.name === "mcp__pris__show_image") d.dataset.file = ev.input.path;
        // The name is always visible, even when a command has a human-readable description.
        const what = label(ev);
        if (what !== ev.name && !ev.name.startsWith("mcp__")) {
          const detail = what.startsWith(ev.name + " ") ? what.slice(ev.name.length + 1) : what;
          d.querySelector(".what").textContent = detail;
        }
        return;
      }
      case "tool_result": {
        const d = this.steps.get(ev.tool_use_id);
        if (d === undefined) throw new Error(`result for unknown step ${ev.tool_use_id}`);
        if (ev.is_error) d.classList.add("failed");
        this.pendingTools.delete(ev.tool_use_id);
        this.callStatus(d);
        this.toolStatus();
        const pre = document.createElement("pre");
        pre.className = "out";
        pre.textContent = ev.content;
        d.append(pre);
        // Tool results stored before tool images were kept have no images field.
        if ("images" in ev && ev.images.length > 0) {
          const inStep = document.createElement("div");
          inStep.className = "shots";
          for (const name of ev.images) {
            inStep.append(thumb(fileUrl("tool-images", name), "Tool image"));
            const link = thumb(fileUrl("tool-images", name), "Tool image");
            link.dataset.callId = ev.tool_use_id;
            if ("file" in d.dataset) link.dataset.file = d.dataset.file;
            this.toolShots.append(link);
          }
          d.append(inStep);
          this.toolShots.hidden = false;
        }
        if (d.dataset.tool === "mcp__pris__show_image" && !ev.is_error) this.showImage(JSON.parse(ev.content));
        if (d.dataset.tool === "Workflow" && !ev.is_error && current !== null) {
          const runId = PrisWorkflow.extractRunId(ev.content);
          if (runId !== null && !this.workflowCards.has(ev.tool_use_id)) {
            const box = this.$(".workflows");
            const card = PrisWorkflow.createCard({
              conversationId: current,
              runId,
              renderMarkdown: markdown,
              onAuthError: () => location.reload(),
            });
            this.workflowCards.set(ev.tool_use_id, card);
            box.append(card.el);
            box.hidden = false;
          }
        }
        return;
      }
      case "out_files":
        this.outFiles.push(...ev.files);
        return;
      case "result":
        // An answer of several text blocks: the result has them all, pendingText only the last. Editing
        // rewrites a single block, so the whole has no edit button.
        if (!ev.is_error && ev.result && this.pendingText && ev.result !== this.pendingText && ev.result.endsWith(this.pendingText)) {
          this.pendingText = ev.result;
          this.pendingSeq = null;
        }
        if (ev.continued) {
          this.resultMs += ev.duration_ms;
          this.flushText();
          this.renderOutFiles();
          return;
        }
        if (ev.interrupted) {
          this.interruption = ev;
          return;
        }
        // The turn stays open for a background task and answers again when it ends: the answer so far
        // shows now and the live lines go on under it. Results stored before `waiting` existed lack it.
        if (ev.waiting && !ev.is_error) {
          this.waiting = true;
          this.resultMs += ev.duration_ms;
          this.foldTrail();
          this.showAnswer();
          this.renderOutFiles();
          this.status("Working in the background");
          return;
        }
        // The text of a failed request is the CLI's report of the error, which the model never reads.
        if (ev.is_error) this.pendingSeq = null;
        else this.foldTrail();
        this.finish(this.resultMs + ev.duration_ms);
        if (this.live) loadHistory(); // its row stops saying it works
        // ResultMessage.errors is optional (null when the error detail is in ev.result instead).
        if (ev.is_error) this.fail(`Error (${ev.subtype})`, ev.errors !== null && ev.errors.length > 0 ? ev.errors.join("\n") : ev.result);
        return;
      case "error":
        this.finish(this.elapsed());
        if (this.live) loadHistory();
        this.fail("Error", ev.message);
        return;
      case "other":
        this.addNote(who, `(${ev.kind})`);
        return;
      default:
        throw new Error(`unknown event type ${ev.type}`);
    }
  }

  // Edit and /retry replace one user event, not the work before it in this card.
  rewind(message) {
    if (!message.steered) {
      this.drop();
      return;
    }
    const kept = new Turn(this.text, null);
    kept.replace(this);
    for (const ev of this.events) {
      if (ev === message) break;
      kept.render(ev);
    }
    kept.abandon();
  }

  drop() {
    clearInterval(this.timer);
    this.el.remove();
  }

  // Takes the place of `old`, as unfolded as it was.
  replace(old) {
    this.el.open = old.el.open;
    if (old.done === this.done) {
      const groups = this.el.querySelectorAll(".trail, .brain-diff");
      old.el.querySelectorAll(".trail, .brain-diff").forEach((group, i) => {
        if (groups[i]) groups[i].open = group.open;
      });
    }
    clearInterval(old.timer);
    old.el.replaceWith(this.el);
  }

  // For a turn that ended without a result event: a live one is timed by the page, a replayed one has no known duration.
  elapsed() {
    return this.live ? Date.now() - this.started : 0;
  }

  // No steer followed the interruption, or the next turn came without a result.
  abandon() {
    if (this.done) return;
    if (this.interruption !== null) {
      this.finish(this.resultMs + this.interruption.duration_ms);
      this.fail("Stopped", "");
      if (this.live) loadHistory();
      return;
    }
    this.finish(this.elapsed());
    // A turn that answered and only waited for a background task lost nothing.
    if (!this.waiting) this.fail("Response incomplete", "");
    else if (this.live) loadHistory(); // its row stops saying it works
  }

  finish(ms) {
    if (this.done) return;
    this.done = true;
    clearInterval(this.timer);
    this.activeTasks.clear();
    this.renderActivities();
    for (const [qid, rec] of this.questions.entries()) {
      if (rec.status === "pending") {
        this.setQuestionControlsDisabled(qid, true);
        rec.customForm.hidden = true;
      }
    }
    this.pendingQuestionId = null;
    syncComposer();
    this.$(".live").hidden = true;
    for (const [id, d] of this.steps) {
      if (this.pendingTools.has(id) || d.dataset.task === "running") this.callStatus(d);
    }
    this.pendingTools.clear();
    this.openFlow();
    this.placeSteps(this.pendingEl);
    this.showAnswer();
    this.renderOutFiles();
    this.$(".stats").textContent = clock(ms);
    this.$(".turn-foot").hidden = this.steps.size === 0 && this.answerParts.length === 0;
    // A turn that ran on this page may have queued brain changes: admins get the inbox's current count.
    if (me.admin && this.live) this.linkInbox(ms);
  }

  async linkInbox(ms) {
    const r = await call("/api/admin/inbox");
    if (!r.ok) throw new Error(`inbox: HTTP ${r.status} ${await errorDetail(r)}`);
    const { files } = await r.json();
    if (files.length === 0) return;
    const stat = document.createElement("span");
    stat.textContent = clock(ms);
    const sep = document.createTextNode(" · ");
    const link = document.createElement("a");
    link.href = inboxUrl !== null ? inboxUrl : "/admin#inbox";
    link.textContent = `${files.length} brain changes to confirm`;
    this.$(".stats").replaceChildren(stat, sep, link);
  }

  fail(title, detail) {
    const f = this.$(".failure");
    f.replaceChildren();
    const s = document.createElement("strong"); s.textContent = title;
    f.append(s);
    if (detail) { const p = document.createElement("pre"); p.textContent = detail; f.append(p); }
    f.hidden = false;
  }
}

// ---------- touch: a message's time and actions ----------

// Where nothing hovers, a message's time and actions wait off its right edge (style.css). Dragging the message to the
// left brings them in at the height of the finger, until a tap elsewhere or a drag back.
const noHover = window.matchMedia("(hover: none)");
const SLIDE_SLOP = 10; // px a finger moves before it drags the message
const META_HALF = 20;  // half the height of .msg-meta, which stays inside its message
let drag = null;       // the finger on a message: {row, pointer, x, y, from, by, moved}
let openRow = null;    // the message dragged open
let dragged = false;   // the last finger dragged a message, so a click it leaves behind is not a tap

const metaWidth = (row) => row.querySelector(".msg-meta").offsetWidth;

// Leaves the message open (its meta on screen) or closed.
function settleSwipe(row, open) {
  row.classList.remove("dragging");
  row.style.setProperty("--slide", `${open ? -metaWidth(row) : 0}px`);
  if (open) openRow = row;
  else if (openRow === row) openRow = null;
}

function closeSwipe() {
  if (openRow !== null) settleSwipe(openRow, false);
}

function placeMeta(row, clientY) {
  const box = row.getBoundingClientRect();
  const at = box.height < 2 * META_HALF ? box.height / 2 : Math.min(Math.max(clientY - box.top, META_HALF), box.height - META_HALF);
  row.style.setProperty("--slide-at", `${at}px`);
}

// A code block or a table that has more to the side keeps the drags that start on it.
function scrollsSideways(target, row) {
  for (let el = target; el !== row; el = el.parentElement) {
    if (el.scrollWidth > el.clientWidth && ["auto", "scroll"].includes(getComputedStyle(el).overflowX)) return true;
  }
  return false;
}

// A block of an answer with nothing more to the side drags the message like the text around it (style.css). The browser
// reads touch-action as the finger lands, so such a block is marked beforehand.
const fits = new ResizeObserver((entries) => {
  for (const { target } of entries) target.toggleAttribute("data-fits", target.scrollWidth <= target.clientWidth);
});

document.addEventListener("pointerdown", (e) => {
  dragged = false;
  if (openRow !== null && !openRow.contains(e.target)) closeSwipe();
  if (e.pointerType === "mouse" || !noHover.matches || !e.isPrimary) return;
  const row = e.target.closest("#thread .turn > summary, #thread .reply");
  if (row === null || e.target.closest(".answer-edit") !== null || scrollsSideways(e.target, row)) return;
  drag = { row, pointer: e.pointerId, x: e.clientX, y: e.clientY, from: row === openRow ? metaWidth(row) : 0, by: 0, moved: false };
});

thread.addEventListener("pointermove", (e) => {
  if (drag === null || e.pointerId !== drag.pointer) return;
  const left = drag.x - e.clientX;
  if (!drag.moved) {
    const down = Math.abs(e.clientY - drag.y);
    if (Math.abs(left) < SLIDE_SLOP && down < SLIDE_SLOP) return;
    // A vertical move scrolls, and a finger that moves over a selection (after a long press) stretches it.
    if (Math.abs(left) < down || !window.getSelection().isCollapsed) { drag = null; return; }
    drag.row.setPointerCapture(e.pointerId);
    if (drag.from === 0) placeMeta(drag.row, drag.y);
    drag.row.classList.add("dragging");
    drag.moved = true;
  }
  drag.by = Math.min(Math.max(drag.from + left, 0), metaWidth(drag.row));
  drag.row.style.setProperty("--slide", `${-drag.by}px`);
});

thread.addEventListener("pointerup", (e) => {
  if (drag === null || e.pointerId !== drag.pointer) return;
  const { row, from, by, moved } = drag;
  drag = null;
  if (!moved) return;
  dragged = true;
  // A third of the way in the direction of the drag is enough.
  settleSwipe(row, by > metaWidth(row) * (from === 0 ? 1 / 3 : 2 / 3));
});

// The browser took the gesture over, to scroll or to zoom.
thread.addEventListener("pointercancel", (e) => {
  if (drag === null || e.pointerId !== drag.pointer) return;
  if (drag.moved) settleSwipe(drag.row, drag.from > 0);
  drag = null;
});

// A tap on an open message closes it. On the prompt it does only that, leaving the turn as folded as it was. In the
// capture phase: ahead of what the tap would otherwise do.
thread.addEventListener("click", (e) => {
  if (dragged && e.detail > 0) {
    dragged = false;
    e.preventDefault();
    e.stopPropagation();
    return;
  }
  if (e.target.closest(".msg-meta") !== null) return;
  const chevron = e.target.closest(".chev") !== null; // folds, whatever else a tap does
  if (openRow !== null && openRow.contains(e.target)) {
    if (openRow.tagName === "SUMMARY" && !chevron) e.preventDefault();
    closeSwipe();
    return;
  }
  // A key's click has no detail: Enter on a prompt folds its turn.
  const prompt = e.target.closest(".turn > summary");
  if (!noHover.matches || e.detail === 0 || chevron || prompt === null) return;
  e.preventDefault();
  // A long press that selected text is not a tap.
  if (!window.getSelection().isCollapsed) return;
  placeMeta(prompt, e.clientY);
  settleSwipe(prompt, true);
}, true);

// A keyboard reaches a control that is off the screen: bring it in.
thread.addEventListener("focusin", (e) => {
  if (!noHover.matches || !e.target.matches(".msg-meta :focus-visible")) return;
  const row = e.target.closest("summary, .reply");
  if (row === openRow) return;
  closeSwipe();
  placeMeta(row, row.getBoundingClientRect().top);
  settleSwipe(row, true);
});

// ---------- state changes ----------

// The composer travels between the centre and the dock. View transitions are an optional browser
// feature; without them the layout simply switches.
// Returns a promise of the change being made.
function transition(change) {
  if (document.startViewTransition) return document.startViewTransition(change).updateCallbackDone;
  change();
  return Promise.resolve();
}

function setEmpty(empty) {
  body.classList.toggle("empty", empty);
  measureDock();
}

// Scrolls to a new turn. The page is often too short for it to reach the top at first: the scroll goes on as the turn
// and the composer (Stop, Queue) grow, until it does or the person takes over.
let scrollingTo = null;
function scrollToTurn(turn) {
  scrollingTo = turn.el;
  goOnScrolling();
}
function goOnScrolling() {
  if (scrollingTo === null) return;
  const page = document.documentElement;
  const top = scrollY + scrollingTo.getBoundingClientRect().top - parseFloat(getComputedStyle(scrollingTo).scrollMarginTop);
  scrollingTo.scrollIntoView({ block: "start", behavior: "smooth" });
  if (top <= page.scrollHeight - innerHeight) scrollingTo = null;
}
for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) {
  window.addEventListener(type, () => { scrollingTo = null; }, { passive: true, capture: true });
}

function measureDock() {
  if (dock.offsetHeight === dockHeight) return;
  const page = document.documentElement;
  const following = page.scrollHeight - scrollY - innerHeight < FOLLOW_PX; // asked before the padding changes
  dockHeight = dock.offsetHeight;
  page.style.setProperty("--dock-h", `${dockHeight}px`);
  if (scrollingTo !== null) goOnScrolling();
  else if (following) scrollTo({ top: page.scrollHeight, behavior: "instant" });
}

function fitInput() {
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`;
  measureDock();
}

function setStopEscalated(escalated) {
  stopBtn.classList.toggle("escalate", escalated);
  const text = escalated ? "Force stop" : "Stop";
  stopBtn.title = text;
  stopBtn.setAttribute("aria-label", text);
}

function syncComposer() {
  const waiting = stream !== null && stream.turn.pendingQuestionId !== null;
  body.classList.toggle("asking", waiting);
  if (waiting) input.placeholder = "Reply to the question...";
  else input.placeholder = suggestion === null ? "Message..." : suggestion;
  syncSend();
  syncJump();
}

// A waiting question the view is not on has a button above the composer that leads to it.
function syncJump() {
  const cards = stream === null ? [] : stream.turn.pendingCards();
  jumpBtn.hidden = cards.length === 0 || (
    cards[0].getBoundingClientRect().top < dock.getBoundingClientRect().top - QUESTION_PEEK_PX
    && cards.at(-1).getBoundingClientRect().bottom > topbar.getBoundingClientRect().bottom + QUESTION_PEEK_PX);
}

// The message the CLI expects next in the open conversation: it stands in the empty field until something is typed.
let suggestion = null;

// Called once a turn has ended or its conversation is drawn. The answer can take a few seconds, as the CLI does.
async function loadSuggestion() {
  if (current === null) return; // a command's reply on the empty page
  const id = current;
  const r = await call(`/api/conversations/${id}/suggestion`);
  if (!r.ok) throw new Error(`conversation ${id} suggestion: HTTP ${r.status}`);
  const { text } = await r.json();
  if (current !== id || busy) return;
  suggestion = text;
  syncComposer();
  fitInput();
}

function takeSuggestion() {
  editDraft(draftKey(), () => suggestion);
  input.focus();
}
useSuggestion.onmousedown = (e) => e.preventDefault(); // the press would take focus, and a phone's keyboard, from the input
useSuggestion.onclick = takeSuggestion;

function setBusy(b) {
  busy = b;
  suggestion = null;
  body.classList.toggle("busy", b); // no answer is rewritten while a turn runs
  if (b && opening === current) opening = null; // a look at this conversation on its way would miss the turn that starts
  if (editingTurn !== null && editingTurn.answerEdit === null) editingTurn.editHint();
  if (!b) {
    stopBtn.hidden = true;
    setStopEscalated(false);
  }
  syncComposer();
  syncRecovery();
}

// Unsent text and attachments are kept per conversation on this device ("new" for the empty chat) until sent: the text
// in localStorage, the attachments, which do not fit there, in IndexedDB.
function draftKey(id = current) { return `pris.draft.${id === null ? "new" : id}`; }

function saveDraft() {
  if (input.value === "") localStorage.removeItem(draftKey());
  else localStorage.setItem(draftKey(), input.value);
}

function restoreDraft() {
  const draft = localStorage.getItem(draftKey());
  // null: nothing was left unsent in this conversation.
  input.value = draft === null ? "" : draft;
  attachments = [];
  trayKey = null;
  changeTray(draftKey());
  renderTray();
  syncMenu();
  fitInput();
}

// Changes the text of a draft, on screen or not.
function editDraft(key, edit) {
  if (key === draftKey()) {
    input.value = edit(input.value);
    saveDraft();
    syncMenu();
    fitInput();
    return;
  }
  const draft = localStorage.getItem(key);
  const text = edit(draft === null ? "" : draft);
  if (text === "") localStorage.removeItem(key);
  else localStorage.setItem(key, text);
}

const trayDb = new Promise((resolve, reject) => {
  const request = indexedDB.open("pris", 1);
  request.onupgradeneeded = () => request.result.createObjectStore("trays");
  request.onsuccess = () => resolve(request.result);
  request.onerror = () => reject(request.error);
});

// Reads the tray of a draft, stores what change makes of it and shows it when that draft is on screen. Each call is
// one transaction, and they run one after another in the order asked: two changes never cross.
async function changeTray(key, change) {
  const transaction = (await trayDb).transaction("trays", "readwrite");
  const store = transaction.objectStore("trays");
  let items;
  await new Promise((resolve, reject) => {
    const read = store.get(key);
    read.onsuccess = () => {
      items = read.result === undefined ? [] : read.result;
      if (change === undefined) return;
      items = change(items);
      if (items.length === 0) store.delete(key);
      else store.put(items, key);
    };
    transaction.oncomplete = resolve;
    transaction.onabort = () => reject(transaction.error);
  });
  if (key === draftKey()) {
    attachments = items;
    trayKey = key;
    renderTray();
  }
  return items;
}

// The new chat got its id: what was typed and attached while it had none goes with it.
function adoptDraft(id) {
  const from = draftKey(null);
  const to = draftKey(id);
  const text = localStorage.getItem(from);
  if (text !== null) {
    localStorage.setItem(to, text);
    localStorage.removeItem(from);
  }
  for (const batch of attaching) if (batch.key === from) batch.key = to;
  if (trayKey === from) trayKey = to;
  let moved;
  changeTray(from, (items) => { moved = items; return []; });
  changeTray(to, () => moved);
}

// A message the server did not take goes back to the draft it left, ahead of what was written there since.
async function takeBack(key, text, items) {
  editDraft(key, (now) => [text, now].filter((part) => part !== "").join("\n"));
  await changeTray(key, (held) => [...items, ...held]);
}

// There is something to send and all of it is here: the conversation loaded, its tray read, no file still on its way.
function canSend() {
  return !unloaded && trayKey === draftKey() && ![...attaching].some((batch) => batch.key === trayKey)
    && (input.value.trim() !== "" || attachments.length > 0);
}

function syncSend() {
  sendBtn.disabled = alternateSend.disabled = !canSend();
  useSuggestion.hidden = suggestion === null || input.value !== "" || attachments.length > 0;
  const text = input.value.trim();
  const command = BTW_RE.test(text) || FORK_RE.test(text) || (attachments.length === 0 && COMMAND_RE.test(text));
  const waiting = stream !== null && stream.turn.pendingQuestionId !== null;
  const working = busy && !command;
  const queue = working && (!waiting || attachments.length > 0);
  sendBtn.classList.toggle("queue", queue);
  sendBtn.setAttribute("aria-label", queue ? "Queue" : "Send");
  sendBtn.value = queue ? "queue" : "send";
  alternateSend.value = waiting ? "queue" : "send";
  sendBtn.title = queue ? `Queue for when this turn ends (Enter on one line or ${MOD}+Shift+Enter)` : `Send (Enter on one line or ${MOD}+Enter)`;
  alternateSend.hidden = !working || (waiting && attachments.length > 0);
  alternateSend.textContent = waiting ? "Queue" : "Send now";
  alternateSend.title = waiting ? `Queue instead of answering (${MOD}+Shift+Enter)` : `Interrupt this turn (${MOD}+Enter)`;
}

// The end of the thread stands above the composer (or at most slack px under it), in a visible page, without the rail
// over it.
function endOnScreen(slack = 0) {
  const last = thread.lastElementChild;
  return document.visibilityState === "visible" && !body.classList.contains("nav-open")
    && last !== null && last.getBoundingClientRect().bottom <= dock.getBoundingClientRect().top + slack;
}

// Called after whatever can move the end of the thread on or off the screen, and after an answer is drawn. Once the
// end stood on screen READ_MS, an answer that arrives under it is read at once, however soon the person leaves.
function watchRead() {
  syncJump();
  if (!endOnScreen()) {
    clearTimeout(readTimer);
    readTimer = null;
    attended = false;
    return;
  }
  if (readTimer !== null || (attended && unreported === null)) return;
  // A reload draws every stored answer in one go: the timer reads the newest one when it fires.
  readTimer = setTimeout(async () => {
    readTimer = null;
    attended = true;
    if (unreported === null) return;
    const seq = unreported;
    unreported = null;
    await markRead(current, seq);
  }, attended ? 0 : READ_MS);
}

function answerDrawn(seq) {
  // The newest stays: a turn from elsewhere can be drawn after a later answer, above it.
  unreported = Math.max(unreported, seq);
  watchRead();
}

// For another conversation: nothing of this one is waiting or being watched.
function forgetRead() {
  unreported = null;
  clearTimeout(readTimer);
  readTimer = null;
  attended = false;
}

function setConversation(id) {
  // A side chat is about the conversation it was opened on: moving away minimizes it rather than discarding it.
  if (openBtw !== null && openBtw.conversation !== id) {
    minimizeBtw();
    if (btwDialog.open) btwDialog.close();
  }
  if (id !== current) {
    forgetRead();
    drawnActivity = null;
    lineage.hidden = true;
  }
  current = id;
  renderBtwTray();
  shareBtn.hidden = id === null;
  syncFavorite();
  const path = id === null ? "/" : `/c/${id}`;
  if (location.pathname !== path) history.pushState(null, "", path);
  reportView();
  // The rail lists the conversations: a new one appears in it and the open one is marked.
  loadHistory();
  loadModelLine();
}

// Stops feeding the running turn from its response; the turn itself keeps running on the server.
function detach() {
  if (stream === null) return;
  stream.controller.abort();
  stream = null;
  syncComposer();
}

// The messages waiting for the running turn to end, above the composer. items: {id, text, images, files, held}.
function renderQueue(items) {
  queueList.replaceChildren(...items.map(queuedRow));
  queueList.hidden = items.length === 0;
  measureDock();
}

function queuedRow(item) {
  const li = document.createElement("li");
  const text = document.createElement("div");
  text.className = "queued-text";
  showTyped(text, item.text, item.images.length, item.files);
  const meta = document.createElement("div");
  meta.className = "queued-meta";
  if (item.held) {
    const held = document.createElement("span");
    held.textContent = "Held until your next message";
    meta.append(held);
  }
  const edit = document.createElement("button");
  edit.className = "edit-btn edit-queued";
  edit.title = "Edit this message";
  edit.setAttribute("aria-label", edit.title);
  edit.append(document.querySelector("#turn-tpl").content.querySelector(".edit-btn svg").cloneNode(true));
  const sendNow = document.createElement("button");
  sendNow.className = "send-now";
  sendNow.textContent = "Send now";
  const remove = document.createElement("button");
  remove.textContent = "Remove";
  const buttons = [sendNow, edit, remove];
  for (const [btn, act] of [[sendNow, sendQueued], [edit, editQueued], [remove, removeQueued]]) {
    btn.type = "button";
    btn.onclick = async () => {
      for (const b of buttons) b.disabled = true;
      await act(item);
      for (const b of buttons) b.disabled = false;
    };
  }
  meta.append(sendNow, remove);
  const row = document.createElement("div");
  row.className = "queued-row";
  row.append(text, edit);
  if (item.images.length > 0 || item.files.length > 0) li.dataset.attached = ""; // sent now, it would cancel a waiting question (style.css)
  li.append(row, meta);
  return li;
}

// The request on a waiting message. Null when the message was sent or removed meanwhile (404: the conversation is
// loaded again).
async function queueCall(conversationId, item, method, action) {
  const r = await callAfterEffort(`/api/conversations/${conversationId}/queue/${item.id}${action}`, { method });
  if (r.status === 404) {
    if (current === conversationId) await openConversation(current);
    return null;
  }
  if (!r.ok) throw new Error(`queue: HTTP ${r.status} ${await errorDetail(r)}`);
  return r.json();
}

async function sendQueued(item) {
  sentHere.add(item.text);
  const conversationId = current;
  const data = await queueCall(conversationId, item, "POST", "/send");
  if (data === null || current !== conversationId) return;
  renderQueue(data.items);
  // A steered message shows in the stream this page follows; a turn of its own is loaded to be followed.
  if (!data.steered || stream === null) await openConversation(current);
}

async function removeQueued(item) {
  const conversationId = current;
  const data = await queueCall(conversationId, item, "DELETE", "");
  if (data === null) return;
  sentHere.delete(data.removed.text); // never sent: the same words from elsewhere are not this page's
  if (current === conversationId) renderQueue(data.items);
}

async function downloadUploads(conversationId, item) {
  // A message queued from Telegram has no numbers of its own.
  let last = lastNumber([], item.text);
  const download = async (stored) => {
    const r = await call(`/api/files/${conversationId}/uploads/${encodeURIComponent(stored)}`);
    if (!r.ok) throw new Error(`upload ${stored}: HTTP ${r.status}`);
    const blob = await r.blob();
    const { data } = await readFile(new File([blob], stored));
    return { id: String(Math.random()).slice(2), media_type: blob.type, data };
  };
  return Promise.all([
    ...item.images.map(async (stored, i) => {
      const number = "image_numbers" in item ? item.image_numbers[i] : ++last;
      return { kind: "image", number, ...(await download(stored)) };
    }),
    ...item.files.map(async (file) => {
      const number = "number" in file ? file.number : ++last;
      const { id, data } = await download(file.stored);
      return { id, kind: "file", number, name: file.name, data };
    }),
  ]);
}

// Its files first: the message leaves the queue only once all of it is here.
async function editQueued(item) {
  const conversationId = current;
  const taken = await downloadUploads(conversationId, item);
  if (current !== conversationId) return;
  const data = await queueCall(conversationId, item, "DELETE", "");
  if (data === null) return;
  sentHere.delete(data.removed.text); // never sent: the same words from elsewhere are not this page's
  const key = draftKey(conversationId);
  editDraft(key, () => data.removed.text);
  await changeTray(key, () => taken);
  if (current !== conversationId) return;
  renderQueue(data.items);
  input.focus();
}

function syncRecovery() {
  for (const button of thread.querySelectorAll(".recover")) button.remove();
  const turns = [...thread.querySelectorAll(":scope > .turn")].map((el) => el.turn).filter((t) => !t.stale && t.seq !== null);
  if (!turns.length) return;
  const last = turns.at(-1);
  const index = last.events.findLastIndex((ev) => ev.type === "user");
  const message = last.events[index];
  function offer(events, parent, undo) {
    const result = events.findLast((ev) => ev.type === "result" || ev.type === "user");
    if (result === undefined || !result.interrupted || result.continued) return;
    const button = document.createElement("button");
    button.className = "recover";
    button.type = "button";
    button.textContent = undo ? "Undo & continue" : "Continue";
    button.onclick = () => recoverTurn(button, result.seq, message, undo);
    parent.append(button);
  }
  if (!busy) offer(last.events, last.$(".failure"), false);
  if (message.steered) offer(last.events.slice(0, index), last.lastSteer, true);
}

async function recoverTurn(button, stop, message, undo) {
  if (saving) return;
  if (undo && !confirm("Remove your last message and its reply, stop any work on it and continue the previous task? Your message goes back into the draft. Actions already taken are not undone.")) return;
  const id = current;
  const key = draftKey(id);
  saving = true;
  button.disabled = true;
  try {
    const taken = undo ? await downloadUploads(id, message) : [];
    if (current !== id) return;
    if (taken.length && (overCount(attachments, taken) || sizeOf(attachments) + sizeOf(taken) > MAX_UPLOAD)) {
      pasteNote("The message and draft have too many attachments to combine. Make room in your draft first.");
      return;
    }
    const r = await callAfterEffort(`/api/conversations/${id}/continue`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stop_seq: stop, user_at: message.at, undo_seq: undo ? message.seq : null }),
    });
    if (!r.ok) throw new Error(`Continue: HTTP ${r.status} ${await errorDetail(r)}`);
    if (undo) {
      let text = message.text;
      if (taken.length) {
        const held = await changeTray(key);
        const draft = localStorage.getItem(key);
        const offset = lastNumber(held, draft === null ? "" : draft);
        text = text.replace(/(\[(?:Image|File) #)(\d+)/g, (_, prefix, n) => prefix + (Number(n) + offset));
        for (const attachment of taken) attachment.number += offset;
      }
      await takeBack(key, text, taken);
      if (id === current && editingTurn !== null && editingTurn.editPrompt === message
          && editingTurn.$(".edit-input").value === message.text) editingTurn.cancelEdit();
    }
  } catch (err) {
    if (current === id) pasteNote(String(err));
    throw err;
  } finally {
    saving = false;
    button.disabled = false;
  }
  if (current === id) await openConversation(id);
}

// Holds a message on the server for when the running turn ends.
async function queueMessage(question, images, files, giveBack) {
  const turn = stream.turn;
  const conversationId = current;
  sentHere.add(question); // before the request: its turn can show in the stream before the answer arrives
  let r;
  try {
    r = await callAfterEffort("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: conversationId, message: question, images, files, queue: true }),
    }, giveBack);
  } catch (err) {
    giveBack();
    turn.fail("Request failed", String(err));
    throw err;
  }
  if (!r.ok) {
    giveBack();
    turn.fail(`Request failed (HTTP ${r.status})`, await errorDetail(r));
    return;
  }
  const { items, idle } = await r.json();
  if (current !== conversationId) return;
  renderQueue(items);
  // The turn had ended when the message arrived: it goes at once, and the page loads to follow it.
  if (idle) await openConversation(current);
}

// A queued message opens a new turn on this same stream. A steer belongs to the running one.
async function follow(r, mine) {
  const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let restedAt = null; // where a reader at the end stood as the turn answered, which put the end below the screen
  for (;;) {
    let chunk;
    try {
      chunk = await reader.read();
    } catch (err) {
      // AbortError is an expected detach(); any other error is a dropped stream that watch() will recover by reloading.
      if (err.name !== "AbortError") console.warn("SSE stream read failed:", err);
      return;
    }
    if (chunk.done) {
      // Waiting: a person stopped the last task the turn waited for, so no result follows its answer.
      if (mine.turn.interruption !== null || mine.turn.waiting) mine.turn.abandon();
      return;
    }
    buffer += chunk.value;
    let i;
    while ((i = buffer.indexOf("\n\n")) >= 0) {
      const ev = JSON.parse(buffer.slice(0, i).replace(/^data: /, ""));
      buffer = buffer.slice(i + 2);
      if (ev.type === "ping") continue;
      if (ev.type === "queue") {
        renderQueue(ev.items);
        // A stop before the turn took a steered message holds it in the queue.
        for (const item of ev.items) if (item.held) dropSteering(item.text);
        continue;
      }
      if (ev.type === "conversation") {
        // A command moved this chat to another conversation (/new, /resume): the thread still holds the
        // previous one's turns, whose seqs mean nothing there. Show the new one instead of this response.
        // On an empty page only a command can do that; a plain message's frame names the conversation it starts.
        if (ev.id !== current && (current !== null || "command" in mine.turn.el.dataset)) {
          await reader.cancel();
          if (ev.id === null) reset();
          else await openConversation(ev.id);
          return;
        }
        if (current === null && ev.id !== null) adoptDraft(ev.id);
        setConversation(ev.id);
        stopBtn.hidden = ev.id === null;
        continue;
      }
      if (ev.type === "undone") {
        // Another tab may have added the undone turn after this page loaded an empty thread.
        const last = [...thread.querySelectorAll(":scope > .turn")].map((el) => el.turn).findLast((t) => !t.stale && t.seq !== null);
        if (last !== undefined) {
          if (editingTurn === last) editingTurn = null; // its editor goes with it
          last.rewind(last.events.findLast((event) => event.type === "user"));
        }
        continue;
      }
      if (ev.type === "user" && ev.steered) {
        dropSteering(ev.text);
        sentHere.delete(ev.text);
      } else if (ev.type === "user" && mine.turn.asked) {
        mine.turn.abandon();
        // Sent from this page, or from elsewhere to a reader at the end with no editor open: the view goes to it.
        // Anybody else stays where they read, and the new turn waits below.
        const sent = sentHere.delete(ev.text);
        const show = sent || (editingTurn === null && (endOnScreen() || window.scrollY === restedAt));
        mine.turn = new Turn(ev.text, ev.at * 1000);
        setStopEscalated(false);
        syncComposer();
        if (show) scrollToTurn(mine.turn);
      }
      const rested = ev.type === "result" && endOnScreen();
      // Follow a growing list only for someone already at its foot. Do not steal a scroll back to earlier steps.
      const followStep = (ev.type === "tool_use" || ev.type === "task" || ev.steered) && mine.turn.el.open
        && editingTurn === null && scrollingTo === null && endOnScreen(FOLLOW_PX);
      mine.turn.render(ev);
      if (ev.type === "user") syncRecovery();
      if (followStep) {
        const overflow = mine.turn.el.getBoundingClientRect().bottom - dock.getBoundingClientRect().top;
        if (overflow > 0) window.scrollBy({ top: overflow, behavior: "instant" });
      }
      if (ev.type === "result") restedAt = rested ? window.scrollY : null; // the answer may have moved the page
    }
  }
}

function visible() {
  if (document.visibilityState === "visible") return Promise.resolve();
  return new Promise((resolve) => document.addEventListener("visibilitychange", function wait() {
    if (document.visibilityState !== "visible") return;
    document.removeEventListener("visibilitychange", wait);
    resolve();
  }));
}

// The turn runs on the server whether or not this page is connected: when the stream ends early,
// reload the conversation once the page is visible again and pick the turn up where it is.
async function watch(r, turn, controller, giveBack = () => {}) {
  const mine = { controller, turn };
  stream = mine;
  setStopEscalated(turn.stopping);
  syncComposer();
  await follow(r, mine);
  if (stream !== mine) return; // detached: another conversation, or a reload, took over the page
  stream = null;
  syncComposer();
  turn = mine.turn;
  if (turn.done) {
    // What the turn neither took nor left in the queue is in its history, or gone with its failure's note.
    for (const card of thread.querySelectorAll(".steering")) card.remove();
    setBusy(false);
    await loadSuggestion();
    return;
  }
  if (current === null) {
    turn.finish(Date.now() - turn.started);
    turn.fail("Connection lost", "Try again.");
    setBusy(false);
    giveBack();
    return;
  }
  const said = turn.$(".live-label").textContent;
  turn.status("Reconnecting");
  stopBtn.hidden = true;
  await visible();
  turn.status(said);
  try {
    await openConversation(current);
  } catch (err) {
    turn.finish(Date.now() - turn.started);
    turn.fail("Reconnect failed", `${err}\nOpen this conversation from History.`);
    setBusy(false);
    throw err;
  }
}

async function ask(question, images, files, giveBack = () => {}) {
  const conversationId = current;
  setBusy(true);
  if (body.classList.contains("empty")) transition(() => setEmpty(false));
  const turn = new Turn(question === "" ? said("", images.length, files) : question, Date.now());
  if (images.length === 0 && files.length === 0 && COMMAND_RE.test(question)) turn.el.dataset.command = "1";
  scrollToTurn(turn);
  const controller = new AbortController();
  let r;
  try {
    r = await callAfterEffort("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: conversationId, message: question, images, files }),
      signal: controller.signal,
    }, giveBack);
  } catch (err) {
    giveBack();
    turn.finish(Date.now() - turn.started);
    turn.fail("Request failed", String(err));
    if (turn.el.isConnected) setBusy(false);
    throw err;
  }
  if (!r.ok) {
    giveBack();
    turn.finish(Date.now() - turn.started);
    turn.fail(`Request failed (HTTP ${r.status})`, await errorDetail(r));
    if (turn.el.isConnected) setBusy(false);
    return;
  }
  // The page moved on while the message was on its way: it was taken, and shows where it was sent.
  if (!turn.el.isConnected) {
    turn.finish(0);
    controller.abort();
    if (conversationId !== null && current === conversationId) await openConversation(current);
    return;
  }
  await watch(r, turn, controller, giveBack);
}

// A message sent into the running turn is in the thread at once, dashed until the turn takes it.
function showSteering(text, images, files) {
  const card = document.createElement("div");
  card.className = "steering";
  card.dataset.text = text; // what its user event, or its row in the queue, will say
  const words = document.createElement("div");
  showTyped(words, text, images.length, files);
  const note = document.createElement("span");
  note.textContent = "Goes into this turn";
  card.append(words, note);
  thread.append(card);
  scrollTo({ top: document.documentElement.scrollHeight, behavior: "instant" });
  return card;
}

function dropSteering(text) {
  const card = [...thread.querySelectorAll(".steering")].find((c) => c.dataset.text === text);
  if (card !== undefined) card.remove();
}

// The running turn's stream shows the message inline once the agent takes it. The answer to a
// steer is the conversation frame alone. Anything after that frame means the turn had already ended when
// the message arrived and the server started a new one: it is loaded like any running conversation.
async function steer(question, images, files, giveBack) {
  const turn = stream.turn;
  const conversationId = current;
  turn.status("Steering");
  sentHere.add(question);
  const card = showSteering(question, images, files);
  const controller = new AbortController();
  let r;
  try {
    r = await callAfterEffort("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: conversationId, message: question, images, files }),
      signal: controller.signal,
    }, giveBack);
  } catch (err) {
    card.remove();
    giveBack();
    turn.fail("Request failed", String(err));
    throw err;
  }
  if (!r.ok) {
    card.remove();
    giveBack();
    turn.fail(`Request failed (HTTP ${r.status})`, await errorDetail(r));
    return;
  }
  const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
  let received = "";
  for (;;) {
    const chunk = await reader.read();
    if (chunk.done) return;
    received += chunk.value;
    const end = received.indexOf("\n\n");
    if (end >= 0 && end + 2 < received.length) break;
  }
  controller.abort();
  if (current !== conversationId) return;
  // Detach the finished stream before reloading so its watch() does not also trigger openConversation.
  detach();
  await openConversation(current);
}

// A slash command sent while a turn runs is answered beside it, as a turn of its own: the running turn's
// stream and the busy state stay as they are. Command replies are not stored, so steer()'s reload would
// lose the reply.
async function command(question, images = [], files = [], giveBack = () => {}) {
  const turn = new Turn(question, Date.now());
  if (COMMAND_RE.test(question)) turn.el.dataset.command = "1";
  scrollToTurn(turn);
  let r;
  try {
    r = await callAfterEffort("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: current, message: question, images, files }),
    }, giveBack);
  } catch (err) {
    giveBack();
    turn.finish(Date.now() - turn.started);
    turn.fail("Request failed", String(err));
    throw err;
  }
  if (!r.ok) {
    giveBack();
    turn.finish(Date.now() - turn.started);
    turn.fail(`Request failed (HTTP ${r.status})`, await errorDetail(r));
    return;
  }
  // The page moved on: what a reply says belongs to the conversation that was left.
  if (!turn.el.isConnected) {
    turn.finish(0);
    await r.body.cancel();
    return;
  }
  await follow(r, { turn });
  turn.abandon(); // does nothing after a result: only a reply cut short is marked
}

async function submitQuestionAnswer(qid, rawAnswer, turn, giveBack = () => {}) {
  const answer = rawAnswer.trim();
  if (!answer) return;
  turn.setQuestionControlsDisabled(qid, true);
  turn.setQuestionError(qid, "");
  let r;
  try {
    r = await call(`/api/questions/${encodeURIComponent(qid)}/answer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ answer }),
    }, giveBack);
  } catch (err) {
    giveBack();
    turn.setQuestionControlsDisabled(qid, false);
    turn.setQuestionError(qid, String(err));
    throw err;
  }
  if (!r.ok) {
    giveBack();
    const detail = await errorDetail(r);
    if (r.status !== 409) turn.setQuestionControlsDisabled(qid, false);
    turn.setQuestionError(qid, detail || `HTTP ${r.status}`);
    return;
  }
  turn.resolveQuestion(qid, answer, "answered");
}

async function stopTurn() {
  if (stream === null) return; // stream already closed while reconnecting
  const force = stream.turn.stopping;
  stream.turn.stopping = true;
  stream.turn.status(force ? "Force stopping" : "Stopping");
  setStopEscalated(true);
  const r = await call(`/api/conversations/${current}/stop`, { method: "POST" });
  if (r.status === 409) return; // the turn ended by itself before the stop arrived, and its stream has said so
  if (!r.ok) throw new Error(`stop: HTTP ${r.status} ${await r.text()}`);
}

async function editTurn(turn, message) {
  const prompt = turn.editPrompt;
  const ta = turn.$(".edit-input");
  const save = turn.$(".edit-save");
  const cancel = turn.$(".edit-cancel");
  const err = turn.$(".edit-err");
  ta.disabled = true;
  save.disabled = true;
  cancel.disabled = true;
  err.textContent = "";
  err.hidden = true;
  const controller = new AbortController();
  const conversationId = current;
  if (opening === current) opening = null;
  saving = true;
  let r;
  try {
    r = await callAfterEffort(`/api/conversations/${encodeURIComponent(conversationId)}/edit`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ seq: prompt.seq, message }),
      signal: controller.signal,
    });
  } catch (e) {
    ta.disabled = false;
    save.disabled = !ta.value.trim();
    cancel.disabled = false;
    err.textContent = String(e);
    err.hidden = false;
    throw e;
  } finally {
    saving = false;
  }
  // The page moved on while the server stopped the running turn: another conversation, a reload of this
  // one, or another edit. The edit happened; reload this conversation if it is still the one shown.
  if (current !== conversationId || !turn.el.isConnected) {
    controller.abort();
    if (current === conversationId) await openConversation(current);
    return;
  }
  if (!r.ok) {
    ta.disabled = false;
    save.disabled = !ta.value.trim();
    cancel.disabled = false;
    const detail = await errorDetail(r);
    err.textContent = detail !== "" ? detail : `HTTP ${r.status}`;
    err.hidden = false;
    return;
  }
  detach();
  editingTurn = null;
  while (turn.el.nextElementSibling !== null) turn.el.nextElementSibling.remove();
  turn.rewind(prompt);
  setBusy(true);
  stopBtn.hidden = false;
  const nextTurn = new Turn(message, Date.now());
  scrollToTurn(nextTurn);
  await watch(r, nextTurn, controller);
}

async function saveAnswer(turn, answer, form, message) {
  const ta = form.querySelector(".edit-input");
  const save = form.querySelector(".edit-save");
  const cancel = form.querySelector(".edit-cancel");
  const err = form.querySelector(".edit-err");
  ta.disabled = true;
  save.disabled = true;
  cancel.disabled = true;
  err.hidden = true;
  const restore = (text) => {
    ta.disabled = false;
    save.disabled = false;
    cancel.disabled = false;
    err.textContent = text;
    err.hidden = false;
  };
  if (opening === current) opening = null;
  saving = true;
  let r;
  try {
    r = await call(`/api/conversations/${encodeURIComponent(current)}/edit-answer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ seq: answer.seq, message }),
    });
  } catch (e) {
    restore(String(e));
    throw e;
  } finally {
    saving = false;
  }
  if (!r.ok) {
    restore(await errorDetail(r));
    return;
  }
  // The thread was redrawn or left meanwhile: what shows now was read from the server.
  if (!turn.el.isConnected) return;
  if (turn.answerEdit !== null && turn.answerEdit.form === form) turn.cancelEdit();
  turn.events.find((ev) => ev.seq === answer.seq).text = message; // as stored now, for the next look
  if (answer.part === null) answer.text = message;
  else turn.answerParts[answer.part] = message;
  const drawn = document.createElement("template");
  drawn.innerHTML = markdown(message);
  const nodes = [document.createComment("answer"), ...drawn.content.childNodes];
  answer.nodes[0].before(...nodes);
  for (const node of answer.nodes) node.remove();
  answer.nodes = nodes;
}

// A link to another conversation that opens it here; a modified or middle click is the browser's own.
function conversationLink(c) {
  const a = document.createElement("a");
  a.href = `/c/${c.id}`;
  a.onclick = (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    forksDialog.close();
    openConversation(c.id);
  };
  return a;
}

// The other end of a fork, in the top bar: the original (null: not there to open) and the copies, several in a sheet.
function renderLineage(isFork, original, copies) {
  const related = original === null ? copies : [original, ...copies];
  const named = (c) => c.title.replace(/^Fork: /, ""); // the words beside it say so already
  const span = (className, text) => {
    const s = document.createElement("span");
    s.className = className;
    s.textContent = text;
    return s;
  };
  lineage.hidden = !isFork && related.length === 0;
  if (lineage.hidden) return;
  let el;
  let label;
  if (related.length === 0) {
    el = span("", "");
    label = "Fork of a conversation that is gone";
    el.append(span("lineage-text", "Fork"));
  } else if (related.length === 1) {
    const relation = original === null ? "Fork:" : "Fork of";
    el = conversationLink(related[0]);
    label = `${relation} ${named(related[0])}`;
    el.append(span("lineage-text", label));
  } else {
    el = document.createElement("button");
    el.type = "button";
    label = `${related.length} forks`;
    el.append(span("", String(related.length)), span("lineage-text", "forks"));
    el.onclick = () => {
      forksList.replaceChildren(...related.map((c) => {
        const li = document.createElement("li");
        const a = conversationLink(c);
        a.className = "choice";
        a.append(span("d", c === original ? "Fork of" : "Fork"), span("t", named(c)));
        li.append(a);
        return li;
      }));
      forksDialog.showModal();
    };
  }
  el.insertAdjacentHTML("afterbegin", BRANCH_ICON);
  el.title = label;
  el.setAttribute("aria-label", label);
  lineage.replaceChildren(el);
}
document.getElementById("forks-close").onclick = () => forksDialog.close();

// Whether two lists of a turn's stored events say the same as far as both go. A result repeats the answer's text,
// which an edit rewrites in both: the answer's own event tells.
function agree(drawn, stored) {
  const said = (ev) => (ev.type === "result" ? `result ${ev.seq} ${ev.continued}` : JSON.stringify(ev));
  return drawn.every((ev, n) => n >= stored.length || said(ev) === said(stored[n]));
}

// Draws the turns of a conversation's stored events over what the thread holds. A turn on screen stays and takes only
// what is new to it, so that an open editor, opened steps, a typed reply and the reader's place survive a reload.
// Returns the turn of the newest message and the first turn added at the end, each null without one, and whether
// one went in above a turn on screen.
function drawThread(events, running) {
  const groups = [];
  for (const ev of events) {
    if (ev.type === "user" && !ev.steered) groups.push([ev]);
    else groups.at(-1).push(ev);
  }
  const shown = new Map(); // seq of its user event -> the turn on screen
  for (const { turn } of [...thread.children]) {
    if (turn.stale) continue;
    if (turn.seq !== null) shown.set(turn.seq, turn);
    // Sent from here and not seen back yet: the stored events hold it. A command's reply and a failure stay.
    else if (!turn.done && !("command" in turn.el.dataset)) turn.drop();
  }
  let last = null;
  let added = null;
  let above = false;
  groups.forEach((group, n) => {
    const live = running && n === groups.length - 1;
    const [asked] = group;
    const old = shown.get(asked.seq);
    shown.delete(asked.seq);
    // Editing a steer elsewhere starts a new turn at its seq, shortening this group.
    const same = old !== undefined && agree(old.events, group)
      && (n === groups.length - 1 || old.events.length <= group.length);
    // A finished turn is drawn again when there is more to it or it turns out to run, unless its editor is open.
    const kept = same && (!old.done || (!live && group.length <= old.events.length) || old === editingTurn);
    let turn = old;
    if (kept) {
      for (const ev of group.slice(turn.events.length)) turn.render(ev);
    } else {
      turn = new Turn(asked.text, live ? asked.at * 1000 : null);
      if (old === undefined) {
        // One older than a turn on screen (sent from here before this look) goes above it, not at the end.
        const later = groups.slice(n + 1).find(([ev]) => shown.has(ev.seq));
        if (later !== undefined) {
          shown.get(later[0].seq).el.before(turn.el);
          above = true;
        } else if (added === null) added = turn;
      } else if (old === editingTurn) {
        old.el.after(turn.el);
        old.markStale();
      } else {
        turn.replace(old);
      }
      for (const ev of group) turn.render(ev);
    }
    if (!live) turn.abandon();
    last = turn;
  });
  // Removed elsewhere, by an edit or a retry.
  for (const turn of shown.values()) {
    if (turn === editingTurn) turn.markStale();
    else turn.drop();
  }
  return { last, added, above };
}

// Shows a conversation, or reads the one on screen again: then what the person sees, typed and opened stays. since:
// the last activity already drawn, for a look that changes nothing when nothing happened.
async function openConversation(id, since = null) {
  opening = id;
  // Another one than the screen shows, or one whose first load failed. Otherwise the conversation on screen is read
  // again: it can still be written in, and the cursor stays.
  const switched = id !== current || unloaded;
  const fromNewChat = location.pathname === "/"; // read before the switch pushes this conversation's entry
  // The composer changes hands at once: what is typed or attached while this loads belongs to the one asked for.
  // The old turns go with it, since their buttons act on the conversation on screen.
  if (switched) {
    editingTurn = null;
    detach();
    setBusy(false);
    thread.replaceChildren();
    renderQueue([]);
    unloaded = true;
    setConversation(id);
    restoreDraft();
    focusPrompt();
  }
  let r;
  let data;
  try {
    r = await call(`/api/conversations/${id}${since === null ? "" : `?activity=${since}`}`);
    // 404: not this person's conversation (a link from somebody else, or one from before a sign-out).
    if (!r.ok && r.status !== 404) throw new Error(`conversation ${id}: HTTP ${r.status}`);
    if (r.status === 200) data = await r.json();
  } catch (err) {
    if (opening === id && !unloaded) opening = null; // a reload: what was read before stays on screen
    else if (opening === id) {
      // unloaded stays set: nothing is sent into a conversation whose history is not on screen.
      const note = document.createElement("div");
      note.className = "failure";
      note.setAttribute("role", "alert");
      note.innerHTML = "<strong>Could not load this conversation</strong><pre></pre>";
      note.lastElementChild.textContent = `${err}\nOpen it again from History.`;
      thread.replaceChildren(note);
      modelRequest++;
      modelLine.hidden = true;
      closeNav();
      transition(() => setEmpty(false));
    }
    syncSend();
    throw err;
  }
  if (opening !== id) return; // another conversation, or a new chat, was asked for meanwhile, or a turn started here
  opening = null;
  if (r.status === 404) {
    // Its history entry goes, or every Back would land on it and push "/" again. Opened from the new chat, going back
    // returns to that chat's own entry (route() resets the page); otherwise the entry becomes the new chat's.
    if (fromNewChat) { history.back(); return; }
    history.replaceState(null, "", "/");
    reset();
    return;
  }
  if (r.status === 204) return; // nothing new
  const { events, running, queued, starting, activity, fork, fork_of, forks } = data;
  detach();
  const atEnd = !switched && endOnScreen();
  if (switched) thread.replaceChildren();
  unloaded = false;
  setConversation(id);
  syncSend();
  renderLineage(fork, fork_of, forks);
  renderQueue(queued);
  const fromEnd = document.documentElement.scrollHeight - scrollY;
  const { last, added, above } = drawThread(events, running);
  drawnActivity = activity;
  if (switched) {
    closeNav();
    // Scrolled in the transition: until it runs, an empty page shows no thread to scroll.
    transition(() => {
      setEmpty(false);
      showEnd();
    });
  } else if (added !== null && (sentHere.delete(added.text) || (atEnd && editingTurn === null))) {
    added.el.scrollIntoView({ block: "start" });
  } else if (above && atEnd && editingTurn === null) {
    // What went in above must not push away the newest turn, which a reader at the end is reading.
    scrollTo(0, document.documentElement.scrollHeight - fromEnd);
  }
  // starting: a queued message's turn is on its way, and the stream brings it.
  if ((!running && !starting) || last === null) {
    setBusy(false);
    loadSuggestion();
    return;
  }
  setBusy(true);
  stopBtn.hidden = false;
  const controller = new AbortController();
  // The old stream may have drawn past the events read here.
  const after = Math.max(events.at(-1).seq, last.events.at(-1).seq);
  const tail = await call(`/api/conversations/${id}/events?after=${after}`, { signal: controller.signal });
  if (!tail.ok) throw new Error(`conversation ${id} events: HTTP ${tail.status}`);
  if (current !== id) { controller.abort(); return; } // left while the tail was on its way
  await watch(tail, last, controller);
}

// What happened in the open conversation while this page was not following it: a turn sent from another device or
// from Telegram, or a cron job's. since: as for openConversation.
function catchUp(since) {
  if (current !== null && opening === null && stream === null && !busy && !saving) openConversation(current, since);
}

let landedAt = null; // where showEnd left the page; null until it ran

// The end of the conversation, but never at the cost of the first line of a question that waits there.
function showEnd() {
  window.scrollTo({ top: document.documentElement.scrollHeight, behavior: "instant" });
  const asked = thread.querySelector('.question-card[data-state="pending"]');
  // 64px: the top bar lies over the page's head.
  if (asked !== null && asked.getBoundingClientRect().top < 64) asked.scrollIntoView({ block: "start", behavior: "instant" });
  landedAt = window.scrollY;
}
// An image that loads after the conversation is drawn pushes the end down: a page not scrolled since stays on it.
// Not after a press in the thread, or once a new turn starts: what loads then was unfolded or has just arrived.
thread.addEventListener("load", () => { if (window.scrollY === landedAt) showEnd(); }, true);
thread.addEventListener("click", () => { landedAt = null; }, true);

function reset() {
  opening = null;
  unloaded = false;
  editingTurn = null;
  detach();
  setConversation(null);
  setBusy(false);
  thread.replaceChildren();
  renderQueue([]);
  closeNav();
  transition(() => setEmpty(true));
  restoreDraft();
  focusPrompt();
}

// ---------- attachments ----------

// Long edge at most 1568px (beyond that the model downscales anyway) and well under the API's 5 MB per image.
async function prepare(file) {
  const bitmap = await createImageBitmap(file);
  const scale = Math.min(1, 1568 / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(bitmap.width * scale);
  canvas.height = Math.round(bitmap.height * scale);
  const ctx = canvas.getContext("2d");
  const result = (url, type) => ({ media_type: type, data: url.slice(url.indexOf(",") + 1) });
  if (file.type === "image/png") {
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const png = canvas.toDataURL("image/png");
    if (png.length * 0.75 < 3.5e6) return result(png, "image/png");
  }
  ctx.fillStyle = "#fff"; // JPEG has no alpha: transparent pixels would turn black
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return result(canvas.toDataURL("image/jpeg", 0.9), "image/jpeg");
}

async function readFile(file) {
  const url = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
  return { kind: "file", name: file.name, data: url.slice(url.indexOf(",") + 1) };
}

// What the text calls an attachment, so that its words can point at one. The model reads the same names.
function token(a) {
  return a.kind === "image" ? `[Image #${a.number}]` : `[File #${a.number}: ${a.name}]`;
}

// The highest number a message has given: among what it holds and what its text still names.
function lastNumber(held, text) {
  const named = [...text.matchAll(/\[(?:Image|File) #(\d+)/g)].map((match) => Number(match[1]));
  return Math.max(0, ...held.map((a) => a.number), ...named);
}

function overCount(held, added) {
  const count = (kind) => [...held, ...added].filter((a) => a.kind === kind).length;
  return count("image") > MAX_IMAGES || count("file") > MAX_FILES;
}

// A file as base64 takes this much of a message.
const encodedSize = (file) => Math.ceil(file.size / 3) * 4;
const sizeOf = (items) => items.reduce((sum, a) => sum + a.data.length, 0);

// A file about to be attached: {number, kind, file, name}.
function numbered(files, last) {
  return files.map((file, i) => ({ number: last + i + 1, kind: RASTER.test(file.type) ? "image" : "file", file, name: file.name }));
}

// One entry of numbered() as the tray keeps it.
async function readEntry({ number, kind, file }) {
  const read = kind === "image" ? await prepare(file) : await readFile(file);
  return { id: String(Math.random()).slice(2), number, kind, ...read };
}

// Puts the files in the tray of the conversation on screen and, at the cursor, a token for each in its text. A batch
// over the limits is refused whole.
async function attach(files) {
  const key = draftKey();
  const held = trayKey === key ? attachments : await changeTray(key);
  const earlier = [...attaching].filter((batch) => batch.key === key).flatMap((batch) => batch.entries);
  const entries = numbered(files, lastNumber([...held, ...earlier], input.value));
  if (overCount([...held, ...earlier], entries)) return pasteNote(LIMITS);
  // Sized before the files are read: one far over the limit would not even fit in the page's memory. Images shrink.
  const waiting = [...earlier, ...entries].filter((e) => e.kind === "file").reduce((sum, e) => sum + encodedSize(e.file), 0);
  if (sizeOf(held) + waiting > MAX_UPLOAD) return pasteNote("The files are over the 64 MB a message takes.");

  const batch = { key, entries };
  attaching.add(batch);
  input.setRangeText(`${entries.map(token).join(" ")} `, input.selectionStart, input.selectionEnd, "end");
  saveDraft();
  syncMenu();
  fitInput();
  renderTray();
  let results;
  try {
    results = await Promise.allSettled(entries.map(readEntry));
    const read = results.filter((r) => r.status === "fulfilled").map((r) => r.value);
    await changeTray(batch.key, (items) => [...items, ...read]);
  } finally {
    attaching.delete(batch);
    renderTray();
  }
  const failed = entries.filter((_, i) => results[i].status === "rejected");
  if (failed.length === 0) return;
  editDraft(batch.key, (text) => failed.reduce((left, e) => left.replace(`${token(e)} `, ""), text));
  pasteNote(`Cannot attach ${failed.map((e) => e.name).join(", ")}.`);
  throw results.find((r) => r.status === "rejected").reason;
}

async function readClipboard() {
  try {
    return await navigator.clipboard.read();
  } catch (e) {
    // Chrome's first-use permission prompt still has the focus when the read it allowed runs, which fails that read.
    if (document.hasFocus()) throw e;
    await new Promise((focused) => window.addEventListener("focus", focused, { once: true }));
    return navigator.clipboard.read();
  }
}

// A phone keyboard may refuse to insert an image in a web page, so a touch screen has a button that reads the clipboard.
async function pasteImages() {
  const key = draftKey();
  const images = [];
  for (const item of await readClipboard()) {
    const type = item.types.find((t) => RASTER.test(t));
    if (type !== undefined) images.push(await item.getType(type));
  }
  if (key !== draftKey()) return; // the conversation was left while the clipboard was read
  if (images.length === 0) pasteNote("No image on the clipboard.");
  else await attach(images);
}

function pasteNote(text) {
  renderTray();
  const note = document.createElement("span");
  note.className = "tray-note";
  note.setAttribute("role", "alert");
  note.textContent = text;
  tray.append(note);
  tray.hidden = false;
  measureDock();
}

function renderTray() {
  tray.replaceChildren();
  attachments.forEach((a) => {
    const box = document.createElement("div");
    box.className = "attached";
    let shown;
    if (a.kind === "image") {
      shown = document.createElement("img");
      shown.src = `data:${a.media_type};base64,${a.data}`; shown.alt = shown.title = token(a);
    } else {
      shown = document.createElement("span");
      shown.className = "file-chip";
      shown.textContent = token(a);
    }
    const rm = document.createElement("button");
    rm.type = "button";
    rm.setAttribute("aria-label", `Remove ${token(a)}`);
    rm.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M7 7l10 10M17 7 7 17"/></svg>';
    rm.onclick = () => {
      const others = (items) => items.filter((other) => other.id !== a.id);
      attachments = others(attachments);
      changeTray(trayKey, others);
      renderTray();
      focusPrompt();
    };
    box.append(shown, rm);
    tray.append(box);
  });
  const reading = [...attaching].filter((batch) => batch.key === draftKey()).reduce((sum, batch) => sum + batch.entries.length, 0);
  if (reading > 0) {
    const note = document.createElement("span");
    note.className = "tray-note";
    note.setAttribute("role", "status");
    note.textContent = `Attaching ${reading}…`;
    tray.append(note);
  }
  tray.hidden = tray.children.length === 0;
  attachBtn.disabled = attachments.length === MAX_IMAGES + MAX_FILES;
  syncSend();
  measureDock();
}

// ---------- shared from another app ----------

// What the service worker kept of the last share to the installed app, or null when nothing is waiting.
async function readShared() {
  const kept = await caches.match("/share", { cacheName: "pris-share" });
  if (kept === undefined) return null;
  const form = await kept.formData();
  const text = ["title", "text", "url"].flatMap((name) => form.getAll(name)).filter((line) => line !== "").join("\n");
  return { text, files: form.getAll("files") };
}

function failShare(message) {
  shareError.textContent = message;
  shareError.hidden = false;
}

// Puts the share in a conversation's draft and attachments (id null: a new chat), after what is there. Nothing is
// sent. A share that does not fit in that message is refused whole and stays kept.
async function addShared(id, { text, files }) {
  const key = draftKey(id);
  const held = await changeTray(key);
  const draft = localStorage.getItem(key);
  const entries = numbered(files, lastNumber(held, draft === null ? "" : draft));
  if (overCount(held, entries)) {
    failShare(`Nothing was added. ${LIMITS}`);
    return;
  }
  const images = await Promise.all(entries.filter((e) => e.kind === "image").map(readEntry));
  const others = entries.filter((e) => e.kind === "file");
  // Sized before the files are read: one far over the limit would not even fit in the page's memory.
  if (sizeOf([...held, ...images]) + others.reduce((sum, e) => sum + encodedSize(e.file), 0) > MAX_UPLOAD) {
    failShare("Nothing was added. The files are over the 64 MB a message takes.");
    return;
  }
  const added = [...images, ...await Promise.all(others.map(readEntry))].sort((a, b) => a.number - b.number);
  if (!shareDialog.open) return; // cancelled while the files were read: the share stays kept
  // Stored before the kept share goes.
  await changeTray(key, (items) => [...items, ...added]);
  if (files.length > 0 || text !== "") {
    editDraft(key, (now) => `${[now.trimEnd(), added.map(token).join(" "), text].filter((part) => part !== "").join("\n")} `);
  }
  await caches.delete("pris-share");
  // No way back to /share: it has done its job.
  history.replaceState(null, "", id === null ? "/" : `/c/${id}`);
  shareDialog.close();
  if (id === null) reset();
  else openConversation(id); // not awaited: it returns only when a turn running there ends
}

// Every button of the picker waits while the files of one choice are read.
async function pickShared(id, shared) {
  const buttons = shareTargets.querySelectorAll("button");
  for (const b of buttons) b.disabled = true;
  shareError.hidden = true;
  shareStatus.hidden = false;
  try {
    await addShared(id, shared);
  } catch (err) {
    failShare(`Nothing was added. ${err}`);
    throw err;
  } finally {
    for (const b of buttons) b.disabled = false;
    shareStatus.hidden = true;
  }
}

function shareRow(c, shared) {
  const li = document.createElement("li");
  const b = document.createElement("button");
  b.type = "button";
  b.className = "choice";
  const t = document.createElement("span"); t.className = "t"; t.textContent = c.title;
  const d = document.createElement("span"); d.className = "d"; d.textContent = `${c.source} · ${ago(c.last_activity_at)}`;
  b.append(t, d);
  b.onclick = () => pickShared(c.id, shared);
  li.append(b);
  return li;
}

async function openShare() {
  // Without what was shared there is nothing to add anywhere.
  const failRead = (message) => {
    shareTargets.hidden = true;
    failShare(message);
    shareDialog.showModal();
  };
  const shared = await readShared().catch((err) => {
    failRead(`Cannot read what was shared. ${err}`);
    throw err;
  });
  if (shared === null) {
    failRead("Nothing is waiting to be shared.");
    return;
  }
  for (const line of [...shared.files.map((f) => f.name), shared.text].filter((line) => line !== "")) {
    const li = document.createElement("li");
    li.textContent = line;
    shareItems.append(li);
  }
  document.getElementById("share-new").onclick = () => pickShared(null, shared);
  // A list that cannot be read still leaves the new chat to share into.
  try {
    const r = await call("/api/conversations");
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    shareList.replaceChildren(...(await r.json()).slice(0, SHARE_TARGETS).map((c) => shareRow(c, shared)));
  } catch (err) {
    failShare(`Cannot list the conversations. ${err}`);
    throw err;
  } finally {
    shareDialog.showModal();
  }
}

document.getElementById("share-cancel").onclick = () => shareDialog.close();
// Closed without a choice: the share stays kept until it is used or another one replaces it.
shareDialog.addEventListener("close", () => { if (location.pathname === "/share") history.replaceState(null, "", "/"); });

// ---------- what is on screen ----------

// The server notifies nobody of a conversation a page shows, so each page says which one it does.
const PAGE_ID = String(Math.random()).slice(2);
let onScreen = null; // the conversation the server was last told this page shows

async function postView(id, visible) {
  // keepalive: the last word also goes out from a page that is being closed or left.
  const r = await call(`/api/conversations/${id}/view`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ page: PAGE_ID, visible }),
    keepalive: true,
  });
  if (!r.ok) throw new Error(`view: HTTP ${r.status}`);
}

async function reportView() {
  // The open rail of a narrow screen lies over the conversation: whoever went to the list wants to be told.
  const covered = narrow.matches && body.classList.contains("nav-open");
  const id = document.visibilityState === "visible" && !covered && !unloaded ? current : null;
  const before = onScreen;
  onScreen = id;
  if (id !== null) await postView(id, true);
  else if (before !== null) await postView(before, false);
}

document.addEventListener("visibilitychange", reportView);
// The server forgets a page that stops saying it: a phone that dies or drops off the network.
setInterval(() => { if (!document.hidden) reportView(); }, 15000);

// ---------- notifications ----------

let pushKey = null; // the server's key a browser subscribes with
let pushOn = false; // this browser's subscription is the one the server holds for this session

function showPushNote(text, failed) {
  pushNote.textContent = text;
  pushNote.classList.toggle("failed", failed);
  pushNote.hidden = false;
}

// The switch of this device, or why it has none.
function drawPush() {
  const blocked = Notification.permission === "denied";
  pushBtn.hidden = blocked;
  pushBtn.textContent = pushOn ? "Turn off notifications" : "Turn on notifications";
  if (blocked) showPushNote("Notifications blocked in browser settings", false);
}

async function loadPush() {
  // Browsers have service workers only in a secure context (HTTPS or localhost).
  if (!window.isSecureContext) return;
  const r = await call("/api/push");
  if (!r.ok) throw new Error(`push: HTTP ${r.status}`);
  const { key, endpoint } = await r.json();
  if (key === null) return; // switched off in the admin panel
  // iOS offers push only to a web app installed on the home screen.
  if (!("PushManager" in window)) {
    showPushNote("Add to the home screen for notifications", false);
    return;
  }
  pushKey = key;
  const registration = await navigator.serviceWorker.ready;
  const subscription = await registration.pushManager.getSubscription();
  // A new session (signed out and linked again) starts off, whatever the browser still holds.
  pushOn = subscription !== null && subscription.endpoint === endpoint;
  drawPush();
}

async function enablePush() {
  // Asked first: a browser shows the prompt only right after the click.
  if (await Notification.requestPermission() !== "granted") return;
  const registration = await navigator.serviceWorker.ready;
  // One made for another key (the server's data was replaced) would refuse the new one.
  const old = await registration.pushManager.getSubscription();
  if (old !== null) await old.unsubscribe();
  const subscription = await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: pushKey });
  const r = await call("/api/push/subscription", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(subscription),
  });
  if (!r.ok) throw new Error(`HTTP ${r.status} ${await errorDetail(r)}`);
  pushOn = true;
}

async function disablePush() {
  const r = await call("/api/push/subscription", { method: "DELETE" });
  if (!r.ok) throw new Error(`HTTP ${r.status} ${await errorDetail(r)}`);
  pushOn = false;
  const registration = await navigator.serviceWorker.ready;
  const subscription = await registration.pushManager.getSubscription();
  // null: the browser dropped it by itself in the meantime.
  if (subscription !== null) await subscription.unsubscribe();
}

pushBtn.onclick = async () => {
  pushBtn.disabled = true;
  pushNote.hidden = true;
  try {
    await (pushOn ? disablePush() : enablePush());
    drawPush();
  } catch (err) {
    showPushNote(`Notifications failed. ${err}`, true);
    throw err;
  } finally {
    pushBtn.disabled = false;
  }
};

// ---------- slash completion ----------

function drawMenu() {
  menuBox.replaceChildren();
  menu.forEach((c, i) => {
    const li = document.createElement("li");
    li.id = `command-${c.name}`;
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", String(i === menuAt));
    const name = document.createElement("span"); name.className = "name"; name.textContent = `/${c.name}`;
    if (c.hint !== null) { // a command that takes nothing has none
      const hint = document.createElement("span"); hint.className = "hint"; hint.textContent = ` ${c.hint}`;
      name.append(hint);
    }
    const desc = document.createElement("span"); desc.className = "desc"; desc.textContent = c.description;
    li.append(name, desc);
    li.onmousedown = (e) => e.preventDefault(); // the press would take focus, and a phone's keyboard, from the input
    li.onclick = () => complete(c);
    menuBox.append(li);
  });
  menuBox.hidden = menu.length === 0;
  // The cursor stays in the prompt: a screen reader hears the highlighted row from these.
  input.setAttribute("aria-expanded", String(menu.length > 0));
  if (menu.length === 0) input.removeAttribute("aria-activedescendant");
  else {
    input.setAttribute("aria-activedescendant", `command-${menu[menuAt].name}`);
    menuBox.children[menuAt].scrollIntoView({ block: "nearest" }); // a short page scrolls the menu
  }
  measureDock();
}

// Called after every change of the input's value. The menu is open while the input is one slash word
// that a command completes, a fully typed one too: Enter completes it and a second Enter sends it.
function syncMenu() {
  const value = input.value;
  if (value !== dismissed) dismissed = null;
  let rows = [];
  if (dismissed === null && /^\/[A-Za-z0-9_]*$/.test(value)) {
    const word = value.slice(1).toLowerCase();
    rows = commands.filter((c) => c.name.startsWith(word));
  }
  if (rows.length !== menu.length || rows.some((c, i) => c !== menu[i])) menuAt = 0;
  menu = rows;
  drawMenu();
  syncSend();
}

function complete(command) {
  input.value = `/${command.name} `;
  saveDraft();
  syncMenu();
  input.focus();
}

async function loadCommands() {
  const r = await call("/api/commands");
  if (!r.ok) throw new Error(`commands: HTTP ${r.status}`);
  commands = await r.json();
  syncMenu();
}

// The server's COMMAND_RE for /retry, which takes no attachments of its own.
const RETRY_RE = /^\/retry(?:@\S+)?(?:\s|$)/i;

// The server's COMMAND_RE for /fork, which takes attachments along to the copy.
const FORK_RE = /^\/fork(?:@\S+)?(?:\s|$)/i;

// ---------- side question (/btw) ----------

// The server's COMMAND_RE for this one command; the group is the question.
const BTW_RE = /^\/btw(?:@\S+)?(?:\s+([\s\S]*))?$/i;

const btwTray = document.getElementById("btw-tray");
const btwDialog = document.getElementById("btw-dialog");
const btwLog = document.getElementById("btw-log");
const btwForkError = document.getElementById("btw-fork-error");
const btwForm = document.getElementById("btw-form");
const btwInput = document.getElementById("btw-input");
const btwAsk = document.getElementById("btw-ask");
const btwFork = document.getElementById("btw-fork");
const btwStop = document.getElementById("btw-stop");
const btwMinimize = document.getElementById("btw-minimize");
const btwClose = document.getElementById("btw-close");
// Ephemeral side chats kept in memory across minimizes and conversation switches until explicitly closed or reloaded.
const btwWindows = [];
let openBtw = null;
let nextBtwId = 1;

function btwPreview(chat) {
  if (chat.firstQuestion !== "") return chat.firstQuestion.replace(/\s+/g, " ");
  const images = chat.attached.filter((a) => a.kind === "image").length;
  const files = chat.attached.filter((a) => a.kind === "file");
  const attached = said("", images, files);
  return attached === "" ? "Side question" : attached;
}

function syncBtwControls() {
  if (openBtw === null) return;
  const refused = openBtw.conversation === null;
  const running = openBtw.controller !== null;
  const forking = openBtw.forking;
  const hasText = btwInput.value.trim() !== "";
  btwMinimize.hidden = refused;
  btwInput.disabled = refused || forking;
  btwStop.hidden = !running;
  btwAsk.disabled = refused || running || forking || !hasText;
  btwFork.disabled = refused || running || forking || !hasText;
  btwFork.textContent = forking ? "Forking…" : "Fork & reply";
  btwForkError.textContent = openBtw.forkError;
  btwForkError.hidden = openBtw.forkError === "";
}

function renderBtwTray() {
  const collapsed = btwWindows.filter((w) => w.conversation === current && w !== openBtw);
  btwTray.replaceChildren(...collapsed.map((chat) => {
    const chip = document.createElement("div");
    chip.className = "btw-chip";
    if (chat.controller !== null) chip.classList.add("running");
    if (chat.failed) chip.classList.add("failed");

    const openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "btw-chip-open";
    openBtn.title = "Restore side question";
    openBtn.onclick = () => openBtwWindow(chat);

    const tag = document.createElement("span");
    tag.className = "btw-chip-tag";
    tag.textContent = "/btw";
    const preview = document.createElement("span");
    preview.className = "btw-chip-q";
    preview.textContent = btwPreview(chat);
    openBtn.append(tag, preview);

    const statusText = chat.controller !== null
      ? chat.statusText
      : chat.failed
        ? "Failed"
        : chat.turnCount > 1
          ? `${chat.turnCount} turns`
          : "";
    if (statusText !== "") {
      const status = document.createElement("span");
      status.className = "btw-chip-status";
      status.textContent = statusText;
      openBtn.append(status);
    }

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btw-chip-close";
    closeBtn.setAttribute("aria-label", "Close side question");
    closeBtn.title = "Close and discard";
    closeBtn.textContent = "×";
    closeBtn.onclick = () => dismissBtw(chat);

    chip.append(openBtn, closeBtn);
    return chip;
  }));
  btwTray.hidden = collapsed.length === 0;
  measureDock();
}

function openBtwWindow(chat) {
  if (openBtw !== null && openBtw !== chat) openBtw.draft = btwInput.value;
  openBtw = chat;
  btwLog.replaceChildren(chat.logEl);
  btwInput.value = chat.draft;
  btwInput.placeholder = chat.logEl.childElementCount > 0 ? "Ask a follow-up, or reply to fork…" : "Ask a side question";
  syncBtwControls();
  renderBtwTray();
  if (!btwDialog.open) btwDialog.showModal();
  fitAside();
  btwLog.scrollTop = btwLog.scrollHeight;
  if (chat.conversation === null) btwClose.focus();
  else if (!touch.matches) btwInput.focus();
}

function minimizeBtw() {
  if (openBtw === null) return;
  const chat = openBtw;
  chat.draft = btwInput.value;
  openBtw = null;
  if (chat.conversation === null) {
    const idx = btwWindows.indexOf(chat);
    if (idx !== -1) btwWindows.splice(idx, 1);
  }
  btwLog.replaceChildren();
  renderBtwTray();
}

function dismissBtw(chat) {
  if (chat.controller !== null) chat.controller.abort();
  const idx = btwWindows.indexOf(chat);
  if (idx !== -1) btwWindows.splice(idx, 1);
  const wasOpen = openBtw === chat;
  if (wasOpen) {
    openBtw = null;
    btwLog.replaceChildren();
    if (btwDialog.open) btwDialog.close();
  }
  renderBtwTray();
  if (wasOpen) focusPrompt();
}

// "/btw <question>" opens a side chat instead of sending anything to the conversation. What it refuses stays
// in the composer.
function sideQuestion(question) {
  let refusal = null;
  if (current === null) refusal = "Nothing to ask about yet. Send a message first.";
  let attached = [];
  if (refusal === null) {
    attached = attachments;
    attachments = [];
    changeTray(draftKey(), (items) => items.filter((a) => !attached.some((sent) => sent.id === a.id)));
    renderTray();
    localStorage.removeItem(draftKey());
    input.value = "";
    syncMenu();
    fitInput();
  }
  const logEl = document.createElement("div");
  logEl.className = "btw-turns";
  const chat = {
    id: nextBtwId++,
    conversation: refusal === null ? current : null,
    attached,
    earlier: [],
    controller: null,
    draft: "",
    logEl,
    forking: false,
    forkError: "",
    firstQuestion: question,
    turnCount: 0,
    statusText: "",
    failed: false,
  };
  if (refusal !== null) {
    const note = document.createElement("p");
    note.className = "failure";
    note.textContent = refusal;
    logEl.append(note);
    openBtwWindow(chat);
    return;
  }
  btwWindows.push(chat);
  openBtwWindow(chat);
  if (question || attached.length > 0) askAside(chat, question);
}

function fitAside() {
  btwInput.style.height = "auto";
  btwInput.style.height = `${btwInput.scrollHeight + 2}px`;
}

// An image held in the page as a data: URL, which no tab can be opened on: a button, for the viewer.
function heldImage(url, alt, name) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "held-image";
  const img = document.createElement("img");
  img.src = url; img.alt = alt; img.dataset.name = name;
  button.append(img);
  return button;
}

// What was attached to a side question, as its dialog shows it.
function asideAttachments(attached) {
  const box = document.createElement("div");
  box.className = "shots";
  let images = 0;
  for (const a of attached) {
    if (a.kind === "image") {
      images += 1;
      box.append(heldImage(`data:${a.media_type};base64,${a.data}`, `Image ${images}`, `image-${images}.${a.media_type.split("/")[1]}`));
    } else {
      const chip = document.createElement("span");
      chip.className = "file-chip";
      chip.textContent = a.name;
      box.append(chip);
    }
  }
  return box;
}

async function askAside(chat, question) {
  const controller = new AbortController();
  chat.controller = controller;
  chat.failed = false;
  chat.forkError = "";
  chat.turnCount += 1;
  if (chat.firstQuestion === "" && question !== "") chat.firstQuestion = question;
  const started = Date.now();
  chat.statusText = "Answering · 0s";

  const exchange = document.createElement("section");
  exchange.className = "btw-turn";
  // A /btw with attachments alone asks no question in words.
  if (question) {
    const asked = document.createElement("div");
    asked.className = "q";
    showTyped(asked, question);
    exchange.append(asked);
  }
  // Shown once, where they were attached; every later question carries them too.
  if (chat.logEl.childElementCount === 0 && chat.attached.length > 0) exchange.append(asideAttachments(chat.attached));
  // What was done on the way to the answer: open while it runs, folded into its count afterwards.
  const steps = document.createElement("details");
  steps.className = "btw-steps";
  steps.open = true;
  steps.hidden = true;
  const count = document.createElement("summary");
  count.className = "steps-toggle";
  const list = document.createElement("ul");
  list.className = "steps";
  steps.append(count, list);
  const pictures = document.createElement("div");
  pictures.className = "tool-shots";
  pictures.hidden = true;
  const figures = document.createElement("div");
  const shown = document.createElement("div");
  shown.className = "answer";
  const live = tpl.content.querySelector(".live").cloneNode(true);
  const status = live.querySelector(".live-label");
  status.textContent = "Answering";
  const note = document.createElement("p");
  note.className = "btw-note";
  note.hidden = true;
  const failure = document.createElement("div");
  failure.className = "failure";
  failure.hidden = true;
  const copy = document.createElement("button");
  copy.type = "button";
  copy.className = "copy-answer";
  copy.textContent = "Copy answer";
  copy.disabled = true;
  copy.hidden = !window.isSecureContext; // the clipboard API exists only in a secure context
  exchange.append(steps, pictures, figures, shown, live, note, failure, copy);
  chat.logEl.append(exchange);
  chat.draft = "";
  if (openBtw === chat) {
    btwLog.scrollTop = btwLog.scrollHeight;
    btwInput.value = "";
    btwInput.placeholder = "Ask a follow-up, or reply to fork…";
    fitAside();
    syncBtwControls();
  } else {
    renderBtwTray();
  }

  const timer = setInterval(() => {
    const elapsed = clock(Date.now() - started);
    live.querySelector(".elapsed").textContent = elapsed;
    chat.statusText = `Answering · ${elapsed}`;
    if (openBtw !== chat && chat.conversation === current) renderBtwTray();
  }, 1000);
  let answer = "";
  const before = []; // what was said before a tool call, now among the steps
  const calls = new Map(); // tool_use_id -> its step <details>
  let frame = null;
  // The log follows what arrives only while the reader is at its end.
  const atEnd = () => openBtw === chat && btwLog.scrollHeight - btwLog.scrollTop - btwLog.clientHeight < 40;
  const follow = (change) => {
    const stick = atEnd();
    change();
    if (stick) btwLog.scrollTop = btwLog.scrollHeight;
  };
  // Redrawn once per frame however fast the text arrives.
  const draw = () => {
    frame = null;
    follow(() => { shown.innerHTML = markdown(answer); });
  };
  const addStep = (li) => follow(() => {
    list.append(li);
    steps.hidden = false;
    count.textContent = list.children.length === 1 ? "1 step" : `${list.children.length} steps`;
  });
  const addCall = (ev) => {
    const li = document.createElement("li");
    const d = document.createElement("details");
    d.className = "step";
    const summary = document.createElement("summary");
    const what = document.createElement("span");
    what.className = "what";
    what.textContent = label(ev);
    summary.append(what);
    const args = document.createElement("pre");
    args.textContent = JSON.stringify(ev.input, null, 2);
    d.append(summary, args);
    li.append(d);
    calls.set(ev.id, d);
    addStep(li);
  };
  const addResult = (ev) => follow(() => {
    const d = calls.get(ev.tool_use_id);
    if (ev.is_error) d.classList.add("failed");
    const out = document.createElement("pre");
    out.className = "out";
    out.textContent = ev.content;
    d.append(out);
    if (ev.images.length === 0) return;
    const inStep = document.createElement("div");
    inStep.className = "shots";
    for (const url of ev.images) {
      const name = `tool-image.${url.slice("data:image/".length, url.indexOf(";"))}`;
      inStep.append(heldImage(url, "Tool image", name));
      pictures.append(heldImage(url, "Tool image", name));
    }
    d.append(inStep);
    pictures.hidden = false;
  });
  // An image shown with show_image, with its caption.
  const addFigure = ({ url, filename, caption }) => {
    const figure = document.createElement("figure");
    figure.className = "shown";
    const image = heldImage(url, caption ? caption : filename, filename);
    figure.append(image);
    if (caption) {
      const text = document.createElement("figcaption");
      text.textContent = caption;
      figure.append(text);
    }
    // The picture takes its height once it is decoded.
    const stick = atEnd();
    image.querySelector("img").onload = () => { if (stick) btwLog.scrollTop = btwLog.scrollHeight; };
    figures.append(figure);
  };
  const fail = (text) => {
    chat.failed = true;
    failure.textContent = text;
    failure.hidden = false;
  };
  // The answer proper; of one stopped or failed on the way to it, what was said until then.
  copy.onclick = () => copyText(copy, answer !== "" ? answer : before.join("\n\n"));

  try {
    const r = await callAfterEffort(`/api/conversations/${encodeURIComponent(chat.conversation)}/btw`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question,
        images: chat.attached.filter((a) => a.kind === "image").map(({ media_type, data, number }) => ({ media_type, data, number })),
        files: chat.attached.filter((a) => a.kind === "file").map(({ name, data, number }) => ({ name, data, number })),
        earlier: chat.earlier.slice(-20), // the most the server takes
      }),
      signal: controller.signal,
    });
    if (!r.ok) {
      fail(await errorDetail(r));
      return;
    }
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    let ended = false;
    while (!ended) {
      const chunk = await reader.read();
      if (chunk.done) break;
      const frames = (buffer + chunk.value).split("\n\n");
      buffer = frames.pop();
      for (const data of frames) {
        const ev = JSON.parse(data.replace(/^data: /, ""));
        if (ev.type === "delta") {
          if (ev.new_block && answer !== "") answer += "\n\n";
          answer += ev.text;
          if (answer !== "") copy.disabled = false;
          status.textContent = "Answering";
          if (frame === null) frame = requestAnimationFrame(draw);
        } else if (ev.type === "thinking") {
          status.textContent = "Thinking";
          // Summaries can be empty (the model thought but left nothing to summarise).
          if (ev.text.trim() !== "") addStep(thoughtRow(ev.text));
        } else if (ev.type === "tool_use") {
          status.textContent = `Answering · ${label(ev)}`;
          // As in a turn: what was said before a call was on the way to the answer.
          if (answer !== "") {
            before.push(answer);
            addStep(noteRow(null, answer));
            answer = "";
            cancelAnimationFrame(frame);
            draw();
          }
          addCall(ev);
        } else if (ev.type === "tool_result") {
          addResult(ev);
          if ("shown" in ev) addFigure(ev.shown);
        } else if (ev.type === "done") {
          ended = true;
        } else if (ev.type === "error") {
          ended = true;
          fail(ev.message);
        }
      }
    }
    if (!ended) fail("Connection lost. Ask again.");
  } catch (err) {
    // An abort is Stop or Close; anything else is the connection or a reply that could not be read.
    if (err.name !== "AbortError") {
      fail(String(err));
      throw err;
    }
    note.textContent = "Stopped";
    note.hidden = false;
  } finally {
    clearInterval(timer);
    live.remove();
    cancelAnimationFrame(frame);
    draw();
    follow(() => { steps.open = false; });
    const said = [...before, answer].filter((text) => text !== "").join("\n\n");
    if (said !== "") chat.earlier.push({ question, answer: said });
    else if (failure.hidden && note.hidden && figures.childElementCount === 0) fail("No answer.");
    chat.controller = null;
    chat.statusText = "";
    if (openBtw === chat) syncBtwControls();
    else renderBtwTray();
  }
}

async function forkFromBtw() {
  const chat = openBtw;
  if (chat === null || chat.conversation === null || chat.controller !== null || chat.forking) return;
  const reply = btwInput.value.trim();
  if (reply === "") return;
  chat.forking = true;
  chat.forkError = "";
  syncBtwControls();
  try {
    const r = await callAfterEffort(`/api/conversations/${encodeURIComponent(chat.conversation)}/btw/fork`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        reply,
        images: chat.attached.filter((a) => a.kind === "image").map(({ media_type, data, number }) => ({ media_type, data, number })),
        files: chat.attached.filter((a) => a.kind === "file").map(({ name, data, number }) => ({ name, data, number })),
        earlier: chat.earlier.slice(-20),
      }),
    });
    if (!r.ok) {
      chat.forking = false;
      chat.forkError = await errorDetail(r);
      if (openBtw === chat) syncBtwControls();
      return;
    }
    const { id } = await r.json();
    dismissBtw(chat);
    await openConversation(id);
  } catch (err) {
    chat.forking = false;
    chat.forkError = String(err);
    if (openBtw === chat) syncBtwControls();
    throw err;
  }
}

btwForm.onsubmit = (e) => {
  e.preventDefault();
  if (openBtw === null || openBtw.conversation === null || openBtw.controller !== null || openBtw.forking) return;
  const question = btwInput.value.trim();
  if (question !== "") askAside(openBtw, question);
};
btwFork.onclick = () => { forkFromBtw(); };
btwInput.oninput = () => {
  if (openBtw !== null) openBtw.draft = btwInput.value;
  fitAside();
  syncBtwControls();
};
// Enter as in the prompt.
btwInput.onkeydown = (e) => {
  if (e.key !== "Enter" || e.altKey || e.isComposing) return;
  const plain = !e.shiftKey && !touch.matches && !btwInput.value.includes("\n");
  if (!plain && !e.ctrlKey && !e.metaKey) return;
  e.preventDefault();
  btwForm.requestSubmit();
};
btwStop.onclick = () => {
  if (openBtw === null || openBtw.controller === null) return;
  openBtw.controller.abort();
  if (!touch.matches) btwInput.focus();
};
btwMinimize.onclick = () => {
  minimizeBtw();
  if (btwDialog.open) btwDialog.close();
};
btwClose.onclick = () => {
  if (openBtw !== null) dismissBtw(openBtw);
};
// Esc, clicking outside, Minimize, or switching conversations collapses the dialog into the dock; only Close discards it.
btwDialog.addEventListener("close", () => {
  // close() queues this event asynchronously; ignore a stale event if the dialog was reopened before it ran.
  if (btwDialog.open) return;
  minimizeBtw();
  focusPrompt(); // the dialog itself would give it back to whatever opened it, the Send button say
});
btwLog.addEventListener("click", (e) => {
  const btn = e.target.closest(".copy-btn");
  if (btn !== null) copyText(btn, btn.parentElement.querySelector("pre").textContent);
});

// ---------- history ----------

// When something last happened: "just now", "3 min ago", "2 h ago", "yesterday", then a date. Times are in seconds.
function ago(ts) {
  const now = new Date();
  const elapsed = now / 1000 - ts;
  if (elapsed < 60) return "just now";
  if (elapsed < 3600) return `${Math.floor(elapsed / 60)} min ago`;
  const d = new Date(ts * 1000);
  if (sameDay(d, now)) return `${Math.floor(elapsed / 3600)} h ago`;
  if (sameDay(d, new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1))) return "yesterday";
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

// The times a row counts while it is on screen: how long ago, how long a question has waited, a turn's clock.
const RAIL_TIMES = {
  ago,
  waiting: (ts) => {
    const elapsed = Date.now() / 1000 - ts;
    if (elapsed < 60) return "waiting under a minute";
    return elapsed < 3600 ? `waiting ${Math.floor(elapsed / 60)} min` : `waiting ${Math.floor(elapsed / 3600)} h`;
  },
  clock: (ts) => {
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    const s = String(seconds % 60).padStart(2, "0");
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}:${s}`;
    return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, "0")}:${s}`;
  },
};

function railTime(kind, since) {
  const span = document.createElement("span");
  span.dataset.kind = kind;
  span.dataset.since = since;
  span.textContent = RAIL_TIMES[kind](since);
  return span;
}

setInterval(() => {
  for (const span of historyList.querySelectorAll("[data-since]")) {
    const text = RAIL_TIMES[span.dataset.kind](Number(span.dataset.since));
    if (span.textContent !== text) span.textContent = text;
  }
}, 1000);

function syncFilters() {
  for (const chip of historyFilters.querySelectorAll(".filter-chip")) {
    chip.setAttribute("aria-pressed", String(chip.dataset.source === listPrefs.source));
  }
  historyFavoritesBtn.setAttribute("aria-pressed", String(listPrefs.favorites));
  historyUnreadBtn.setAttribute("aria-pressed", String(listPrefs.unread));
}

async function putListPrefs(change) {
  const r = await call("/api/list-prefs", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(change),
  });
  if (!r.ok) throw new Error(`list prefs: HTTP ${r.status} ${await errorDetail(r)}`);
}

// A change of the list's filters or folded sections: shown at once, then stored for every device.
async function setListPrefs(change) {
  Object.assign(listPrefs, change);
  syncFilters();
  const write = prefsWrite.then(() => putListPrefs(change));
  // The next write and load only wait for this one to be over: its failure is thrown to this caller below.
  prefsWrite = write.then(() => {}, () => {});
  const load = loadHistory(); // reads after the write, and supersedes any load under way
  if (listed !== null && (deep === null || deep.status !== "done")) drawHistory();
  await Promise.all([write, load]);
}

// Under the list while the search box has words: that messages are being searched, then what was.
function syncSearchStatus() {
  const words = historySearch.value.trim();
  searchStatus.hidden = words === "" || (deep !== null && deep.status === "done");
  const text = listed !== null && listed.query === words
    ? "Messages searched: prompts and replies that hold every word, not tool output."
    : "Searching messages…";
  // Only a change is announced.
  if (searchStatus.textContent !== text) searchStatus.textContent = text;
}

async function readList(url, what) {
  const r = await call(url);
  if (!r.ok) throw new Error(`${what}: HTTP ${r.status}`);
  return r.json();
}

async function loadHistory() {
  // Nothing but linking is open to a browser that is not linked to an account.
  if (me !== null && !me.linked) return;
  const load = ++historyLoad;
  const query = historyQuery;
  const found = deep !== null && deep.status === "done" ? deep : null;
  await prefsWrite;
  const source = listPrefs.source;
  // What deep search found is shown whatever the filters say: its rows are brought up to date from the whole list.
  const params = found === null ? { source, q: query } : {};
  let all, markers, prefs;
  try {
    historyFetching++;
    [all, markers, prefs] = await Promise.all([
      readList(`/api/conversations?${new URLSearchParams(params)}`, "history"),
      readList("/api/favorites?markers=true", "favorites"),
      readList("/api/list-prefs", "list prefs"),
    ]).finally(() => historyFetching--);
  } catch (err) {
    if (load === historyLoad) {
      const what = listed === null ? "Cannot load conversations."
        : query !== listed.query ? "Message search failed."
        : "The list is not updating.";
      if (listed === null) historyList.replaceChildren(); // nothing is loading any more
      searchStatus.hidden = true;
      historyError.textContent = `${what} ${err.message}`;
      historyError.hidden = false;
    }
    throw err;
  }
  if (load !== historyLoad) return; // a newer filter, search or favorite superseded this response
  historyError.hidden = true;
  listPrefs = prefs;
  syncFilters();
  // Another device, or the first load, set another channel than the one just asked for.
  if (found === null && prefs.source !== source) return loadHistory();
  favorites = new Map(Object.entries(markers));
  syncFavorite();
  // The server lists an old conversation only while it is a favorite: one just unmarked stays while its place is held.
  if (listed !== null && listed.query === query) {
    const sent = new Set(all.map((c) => c.id));
    const kept = listed.all.filter((c) => favoriteHold.has(c.id) && !sent.has(c.id) && (source === "" || c.source === source));
    if (kept.length > 0) all = [...all, ...kept].sort((a, b) => b.last_activity_at - a.last_activity_at);
  }
  // What works or waits keeps the place it had, so a press does not land on a row that just moved: what starts goes
  // on top. A row the search or the channel filter leaves out keeps its place for when it is back.
  const placed = new Set(busyPlaces);
  const idle = new Set(all.filter((c) => c.state === "idle").map((c) => c.id));
  const started = all.filter((c) => c.state !== "idle" && !placed.has(c.id)).map((c) => c.id);
  busyPlaces = [...started, ...busyPlaces.filter((id) => !idle.has(id))];
  listed = { query, all };
  drawHistory();
}

// Draws the items `build` returns, leaving in place what is there already. `build` gets the items drawn now, by key.
function drawList(build) {
  // Noted before building, which already moves a kept answer box into its new row.
  const held = historyList.contains(document.activeElement) ? document.activeElement : null;
  const ring = held !== null && held.matches(":focus-visible");
  const nodes = build(new Map([...historyList.children].map((li) => [li.dataset.key, li])));
  const wanted = new Set(nodes);
  for (const li of [...historyList.children]) if (!wanted.has(li)) li.remove();
  nodes.forEach((li, n) => {
    if (historyList.children.item(n) !== li) historyList.insertBefore(li, historyList.children.item(n));
  });
  if (held === null || held === document.activeElement) return;
  // Moved or drawn anew under the cursor: the same control takes the focus back.
  const next = held.isConnected ? held : historyList.querySelector(`[data-focus="${held.dataset.focus}"]`);
  // null: what had the focus left the list.
  if (next !== null) next.focus({ preventScroll: true, focusVisible: ring });
}

// The list item `key`: the one already drawn while `content` is what it shows, so that a redraw takes away nothing
// that is focused, pressed, typed at or half-dragged. `build` gets the item it replaces, if there is one.
function railItem(drawn, key, content, build) {
  const old = drawn.get(key);
  const shown = JSON.stringify(content);
  if (old !== undefined && old.shown === shown) return old;
  const li = build(old);
  li.dataset.key = key;
  li.shown = shown;
  return li;
}

function conversationItem(drawn, c, open) {
  const li = railItem(drawn, c.id, [c, favorites.get(c.id)], (old) => railRow(c, old));
  li.hidden = !open; // folded rows stay in the list: Alt+Up and Down step through them too
  li.firstElementChild.setAttribute("aria-current", String(c.id === current));
  return li;
}

// A conversation's row, then its subagents and workflow runs, if its last turn started any.
function conversationItems(drawn, c, open) {
  const items = [conversationItem(drawn, c, open)];
  if (c.agents.length === 0) return items;
  const more = [c.id, ...c.agents.map((a) => `${c.id}/${a.task_id}`)].filter((key) => railMore.has(key));
  const li = railItem(drawn, `agents:${c.id}`, [c.agents, more], () => railAgents(c));
  li.hidden = !open;
  return [...items, li];
}

const AGENTS_SHOWN = 5; // under a conversation or a workflow run, before the rest folds into "more"
const railMore = new Set(); // the conversations and workflow runs that show all of theirs
const AGENT_STATES = { running: "working", done: "finished", failed: "failed", stopped: "stopped" };

function railAgents(c) {
  const li = document.createElement("li");
  li.className = "rail-agents";
  const list = (key, items, draw) => {
    for (const item of railMore.has(key) ? items : items.slice(0, AGENTS_SHOWN)) draw(item);
    if (items.length <= AGENTS_SHOWN) return;
    const more = document.createElement("button");
    more.type = "button";
    more.className = "rail-more";
    more.dataset.focus = `more:${key}`;
    more.textContent = railMore.has(key) ? "Show fewer" : `${items.length - AGENTS_SHOWN} more`;
    more.onclick = () => {
      if (!railMore.delete(key)) railMore.add(key);
      drawHistory();
    };
    if (key !== c.id) more.dataset.nested = "";
    li.append(more);
  };
  list(c.id, c.agents, (a) => {
    const what = agentKind(a).join(" · ");
    if (a.kind === "subagent") {
      li.append(agentRow(`${c.id}/${a.task_id}`, a.label, a.state, what, a.started_at, a.ended_at, () => openSubagent(c.id, a)));
      return;
    }
    // An agent the workflow has yet to start has nothing to show.
    const started = a.agents.filter((agent) => agent.state !== "queued");
    const count = `${started.length} ${started.length === 1 ? "agent" : "agents"}`;
    const show = () => {
      if (c.id === current) closeNav();
      openConversation(c.id);
    };
    li.append(agentRow(`${c.id}/${a.task_id}`, `Workflow ${a.label}`, a.state, count, a.started_at, a.ended_at, show));
    list(`${c.id}/${a.task_id}`, started, (agent) => {
      const row = agentRow(`${c.id}/${a.task_id}/${agent.index}`, agent.label, agentState(a, agent), "", null, null, () => openWorkflowAgent(c.id, a, started, agent));
      row.dataset.nested = "";
      li.append(row);
    });
  });
  return li;
}

// The type and the model of a subagent, as far as they are known.
function agentKind(a) {
  return [a.agent_type, a.model === null ? null : modelName(a.model)].filter((part) => part !== null);
}

// The agents of a workflow run that was stopped say no more of themselves.
function agentState(run, agent) {
  return run.state !== "running" && agent.state === "running" ? "stopped" : agent.state;
}

// `started` is null for an agent of a workflow, whose start is not kept.
function agentRow(key, label, state, what, started, ended, open) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "rail-agent";
  b.dataset.focus = `agent:${key}`;
  b.dataset.agent = state;
  b.title = label;
  const t = document.createElement("span");
  t.className = "t";
  t.textContent = label;
  const d = document.createElement("span");
  d.className = "d";
  d.append(AGENT_STATES[state]);
  if (state === "running" && started !== null) d.append(" · ", railTime("clock", started));
  if (what !== "") d.append(` · ${what}`);
  if (ended !== null) d.append(" · ", railTime("ago", ended));
  b.append(t, d);
  b.onclick = open;
  return b;
}

// What the rail knows of a run now; undefined once a new turn of its conversation has begun.
function listedAgent(id, taskId) {
  const c = listed.all.find((row) => row.id === id);
  return c === undefined ? undefined : c.agents.find((a) => a.task_id === taskId);
}

function openSubagent(id, a) {
  PrisWorkflow.openTranscript({
    label: a.label,
    details: agentKind(a),
    url: `/api/conversations/${id}/agents/${a.task_id}`,
    state: (data) => data.state,
    renderMarkdown: markdown,
    onAuthError: () => location.reload(),
  });
}

// The rail knows a workflow's agents by their place and label; the run's own files hold the id of each transcript.
async function openWorkflowAgent(id, run, started, agent) {
  const r = await call(`/api/conversations/${id}/workflows/${run.run_id}`);
  if (!r.ok) throw new Error(`workflow ${run.run_id}: HTTP ${r.status}`);
  const same = (list) => list.filter((other) => other.label === agent.label);
  const found = same((await r.json()).agents.filter((other) => other.agent_id !== null))[same(started).indexOf(agent)];
  PrisWorkflow.openTranscript({
    label: agent.label,
    details: [found.phase_title, found.model],
    error: found.error,
    url: `/api/conversations/${id}/workflows/${run.run_id}/agents/${found.agent_id}`,
    state: () => {
      const now = listedAgent(id, run.task_id);
      return now === undefined ? "done" : agentState(now, now.agents.find((other) => other.index === agent.index));
    },
    renderMarkdown: markdown,
    onAuthError: () => location.reload(),
  });
}

function drawHistory() {
  syncSearchStatus();
  // A finger is dragging a row: drawing the list again would take it away. A later reload draws.
  if (historyList.querySelector(".dragging") !== null) return;
  const { query, all } = listed;
  if (deep !== null && deep.status === "done") { drawFound(deep, all); return; }
  const items = all.filter((c) => (!listPrefs.favorites || placedAsFavorite(c.id)) && (!listPrefs.unread || c.unread !== null));
  const narrowing = query !== "" || listPrefs.favorites || listPrefs.unread || listPrefs.source !== "";
  if (items.length === 0) {
    drawList((drawn) => [railItem(drawn, "empty", [query, narrowing], () => emptyItem(query, narrowing))]);
    return;
  }
  // With a search, the conversations found by title come first and those found by their messages alone follow.
  const words = query.toLowerCase().split(/\s+/).filter((word) => word !== "");
  const titled = (c) => words.every((word) => c.title.toLowerCase().includes(word));
  const named = items.filter(titled);
  const inMessages = items.filter((c) => !titled(c));
  // Each conversation is listed once, in the first section it belongs to.
  const needs = named.filter((c) => c.state === "needs_you").sort((a, b) => a.waiting_since - b.waiting_since);
  const working = named.filter((c) => c.state === "running").sort((a, b) => busyPlaces.indexOf(a.id) - busyPlaces.indexOf(b.id));
  const settled = named.filter((c) => c.state === "idle");
  const replies = settled.filter((c) => c.unread !== null);
  const starred = settled.filter((c) => c.unread === null && placedAsFavorite(c.id));
  const recent = settled.filter((c) => c.unread === null && !placedAsFavorite(c.id));
  const sections = [
    ["needs", "Needs you", needs], ["working", "Working", working], ["replies", "New replies", replies],
    ["favorites", "Favorites", starred], ["recent", "Recent", recent],
  ];
  drawList((drawn) => {
    const nodes = [];
    if (needs.length === 0 && asks.size === 0 && !narrowing) {
      nodes.push(railItem(drawn, "all-clear", null, () => {
        const li = document.createElement("li");
        li.className = "history-empty";
        li.textContent = "Nothing needs you right now.";
        return li;
      }));
    }
    for (const [key, title, rows] of sections) {
      if (rows.length === 0) continue;
      const open = !listPrefs.collapsed.includes(key);
      nodes.push(railItem(drawn, `group:${key}`, [rows.length, open], () => railSection(key, `${title} · ${rows.length}`, open)));
      nodes.push(...rows.flatMap((c) => conversationItems(drawn, c, open)));
    }
    if (inMessages.length > 0) {
      nodes.push(railItem(drawn, "group:messages", inMessages.length, () => railLabel(`In messages · ${inMessages.length}`)));
      nodes.push(...inMessages.flatMap((c) => conversationItems(drawn, c, true)));
    }
    return nodes;
  });
}

// The one line of a list that shows no conversation, with the way back when a search or a filter is why.
function emptyItem(query, narrowing) {
  const li = document.createElement("li");
  li.className = "history-empty";
  li.textContent = query ? `Nothing to show for “${query}”.`
    : narrowing ? "No conversation matches these filters."
    : "No conversations yet.";
  if (!narrowing) return li;
  const back = document.createElement("button");
  back.type = "button";
  back.textContent = "Show all conversations";
  back.dataset.focus = "show-all";
  back.onclick = () => {
    clearSearch();
    setListPrefs({ source: "", favorites: false, unread: false });
  };
  li.append(" ", back);
  return li;
}

function clearSearch() {
  clearTimeout(searchTimer);
  historySearch.value = "";
  historyQuery = "";
  dropDeep();
  syncSearchStatus();
}

// The conversations deep search found, in the model's order. `all` is the unfiltered list.
function drawFound({ description, rows }, all) {
  const fresh = new Map(all.map((c) => [c.id, c]));
  // The list holds every unread conversation, so one it lacks (older than its newest rows) has nothing new.
  const items = rows.map((c) => fresh.has(c.id) ? fresh.get(c.id) : { ...c, unread: null });
  if (items.length === 0) {
    const li = document.createElement("li");
    li.className = "history-empty";
    li.textContent = `No conversation fits “${description}”.`;
    drawList(() => [li]);
    return;
  }
  const count = `${items.length} ${items.length === 1 ? "match" : "matches"}`;
  drawList((drawn) => [
    railLabel(`Deep search · ${count}, most likely first`),
    ...items.flatMap((c) => conversationItems(drawn, c, true)),
  ]);
}

// The button under the plain results: it asks for a deep search, then leads back from what was found.
function syncDeep() {
  deepBox.hidden = !deepOn || historySearch.value.trim() === "";
  const status = deep === null ? "idle" : deep.status;
  deepBtn.textContent = { idle: "Deep search", running: "Searching…", done: "Back to all conversations", failed: "Deep search" }[status];
  deepBtn.disabled = status === "running";
  deepError.hidden = status !== "failed";
  deepError.textContent = status === "failed" ? deep.message : "";
}

// The words changed: the list is the plain one again.
function dropDeep() {
  deep = null;
  syncDeep();
}

async function deepSearch() {
  const description = historySearch.value.trim();
  const asked = { status: "running" };
  deep = asked;
  syncDeep();
  let outcome;
  try {
    const r = await call("/api/deep-search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ description }),
    });
    outcome = r.ok
      ? { status: "done", description, rows: await r.json() }
      : { status: "failed", message: `Deep search failed (HTTP ${r.status}): ${await errorDetail(r)}` };
  } catch (err) {
    if (deep === asked) { deep = { status: "failed", message: `Deep search failed: ${err}` }; syncDeep(); }
    throw err;
  }
  if (deep !== asked) return; // the words or a filter changed while the model was reading
  deep = outcome;
  syncDeep();
  if (deep.status !== "done") return;
  await loadHistory();
  historyList.scrollTop = 0;
}

const FAVORITE_CYCLE = [
  { id: null, name: "Off" },
  { id: "star", name: "Star" },
  { id: "heart", name: "Heart", icon: "❤️" },
  { id: "fire", name: "Fire", icon: "🔥" },
  { id: "pin", name: "Pin", icon: "📌" },
  { id: "bulb", name: "Light bulb", icon: "💡" },
];
const RETIRED_MARKERS = new Set(["check", "rocket", "eyes", "bug", "target"]);
const FAVORITE_REPEAT_MS = 2000; // a click this soon after the last one on the same star cycles its marker
let lastFavoriteClick = null;

// Where the rows clicked just now stay listed: id -> whether it was a favorite before the first click. The marker
// changes at once, the row moves only when the clicking is over, so it does not leave from under the pointer.
const favoriteHold = new Map();
let favoriteHoldTimer = null;

function holdFavorite(id) {
  if (!favoriteHold.has(id)) favoriteHold.set(id, favorites.has(id));
  // One timer for all: a row let go while another is being clicked would shift that one.
  clearTimeout(favoriteHoldTimer);
  favoriteHoldTimer = setTimeout(() => {
    favoriteHold.clear();
    loadHistory();
  }, FAVORITE_REPEAT_MS);
}

function placedAsFavorite(id) {
  return favoriteHold.has(id) ? favoriteHold.get(id) : favorites.has(id);
}

function favoriteStep(id) {
  const saved = favorites.has(id) ? favorites.get(id) : null;
  const marker = RETIRED_MARKERS.has(saved) ? "star" : saved;
  const at = FAVORITE_CYCLE.findIndex((option) => option.id === marker);
  const next = at === FAVORITE_CYCLE.length - 1 ? 1 : at + 1; // wrap to star, not off
  return { selected: FAVORITE_CYCLE[at], next: FAVORITE_CYCLE[next].id, toggle: marker === null ? "star" : null };
}

function markStar(star, id, label) {
  const { id: marker, name, icon } = favoriteStep(id).selected;
  const action = "Repeat within 2 seconds to cycle markers. Otherwise toggle on or off.";
  star.replaceChildren(marker === null || marker === "star" ? historyFavoritesBtn.firstElementChild.cloneNode(true) : icon);
  star.setAttribute("aria-pressed", String(marker !== null));
  star.setAttribute("aria-label", `${label}: ${name}. ${action}`);
  star.title = `Favorite: ${name}. ${action}`;
  star.onclick = async () => {
    const now = performance.now();
    const repeat = lastFavoriteClick !== null && lastFavoriteClick.id === id && now - lastFavoriteClick.at < FAVORITE_REPEAT_MS;
    lastFavoriteClick = { id, at: now };
    holdFavorite(id);
    const keyboardRow = star.hasAttribute("data-id") && star.matches(":focus-visible");
    await changeFavorite(id, ({ next, toggle }) => repeat ? next : toggle);
    if (!keyboardRow) return;
    // The row is gone when the list was narrowed meanwhile.
    const drawn = historyList.querySelector(`.star[data-id="${id}"]`);
    if (drawn !== null) drawn.focus();
  };
}

function syncFavorite() {
  favoriteBtn.hidden = topbarStar.hidden = current === null;
  if (current === null) return;
  markStar(topbarStar, current, "Favorite");
  markStar(favoriteBtn, current, "Favorite");
  favoriteBtn.append(" Favorite");
  // Alt+S acts on the open conversation alone: the stars of the rail's rows do not name it.
  for (const star of [topbarStar, favoriteBtn]) star.title += " · Alt+S: on or off";
}

// Each click chooses its marker only after the previous write and rail refresh finish.
let favoriteWrite = null;
async function changeFavorite(id, choose) {
  while (favoriteWrite !== null) await favoriteWrite;
  favoriteWrite = setFavorite(id, choose(favoriteStep(id)));
  try {
    await favoriteWrite;
  } finally {
    favoriteWrite = null;
  }
}

async function setFavorite(id, marker) {
  const url = `/api/conversations/${id}/favorite`;
  const r = marker === null
    ? await call(url, { method: "DELETE" })
    : await call(`${url}?marker=${marker}`, { method: "PUT" });
  if (!r.ok) throw new Error(`favorite: HTTP ${r.status} ${await errorDetail(r)}`);
  // A search or the periodic refresh can supersede this load before the next click runs.
  if (marker === null) favorites.delete(id);
  else favorites.set(id, marker);
  await loadHistory();
}

// Tells the server the conversation was read up to the event `seq`.
async function markRead(id, seq) {
  const r = await call(`/api/conversations/${id}/read`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ seq }),
  });
  if (!r.ok) throw new Error(`read: HTTP ${r.status} ${await errorDetail(r)}`);
  await loadHistory();
}

// On a touch screen a row with a new reply can be dragged to either side, off "Mark as read". `old` is the item
// this one replaces: what it says of a failed swipe stays.
function swipeToRead(li, c, old) {
  li.classList.add("swipe");
  const action = document.createElement("span");
  action.className = "swipe-action";
  action.setAttribute("aria-hidden", "true");
  action.textContent = "Mark as read";
  li.append(action);
  const kept = old === undefined ? null : old.querySelector(".swipe-error");
  const error = kept === null ? document.createElement("p") : kept;
  if (kept === null) {
    error.className = "swipe-error";
    error.setAttribute("role", "alert");
    error.hidden = true;
  }
  li.append(error);
  let start = null; // where the finger went down; null while none is on the row
  let dx = 0;
  const drop = () => {
    start = null;
    li.classList.remove("dragging", "armed");
    delete li.dataset.side;
    li.style.removeProperty("--dx");
  };
  li.onpointerdown = (e) => {
    if (e.pointerType === "mouse") return;
    start = { x: e.clientX, y: e.clientY };
    dx = 0;
  };
  li.onpointermove = (e) => {
    if (start === null) return;
    const x = e.clientX - start.x;
    if (!li.classList.contains("dragging")) {
      if (Math.abs(x) < SWIPE_SLOP_PX || Math.abs(x) < Math.abs(e.clientY - start.y)) return;
      li.setPointerCapture(e.pointerId);
      li.classList.add("dragging");
    }
    dx = x;
    li.dataset.side = x > 0 ? "left" : "right";
    li.classList.toggle("armed", Math.abs(x) >= SWIPE_READ_PX);
    li.style.setProperty("--dx", `${x}px`);
  };
  li.onpointerup = async () => {
    if (Math.abs(dx) < SWIPE_READ_PX) { drop(); return; }
    start = null;
    li.classList.remove("dragging");
    li.style.setProperty("--dx", `${Math.sign(dx) * li.clientWidth}px`);
    error.hidden = true;
    try {
      await markRead(c.id, c.unread);
    } catch (err) {
      drop();
      error.textContent = `Could not mark the conversation as read. ${err.message}`;
      error.hidden = false;
      throw err;
    }
  };
  // The browser took the gesture over to scroll the list.
  li.onpointercancel = drop;
}

function railLabel(text) {
  const li = document.createElement("li");
  li.className = "history-group";
  li.textContent = text;
  return li;
}

// The heading of a section, which folds it on every device.
function railSection(key, text, open) {
  const li = railLabel("");
  const b = document.createElement("button");
  b.type = "button";
  b.dataset.focus = `group:${key}`;
  b.setAttribute("aria-expanded", String(open));
  b.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>';
  b.prepend(text);
  b.onclick = () => setListPrefs({
    collapsed: open ? [...listPrefs.collapsed, key] : listPrefs.collapsed.filter((other) => other !== key),
  });
  li.append(b);
  return li;
}

// What a running turn is doing, in two or three words: the tool it called last, never its arguments.
const ACTIVITIES = {
  Edit: "Editing", MultiEdit: "Editing", Write: "Editing", NotebookEdit: "Editing", Read: "Reading",
  Grep: "Searching", Glob: "Searching", WebFetch: "Fetching a page", WebSearch: "Searching the web",
  Task: "Running an agent", Agent: "Running an agent", TodoWrite: "Updating its plan",
  mcp__pris__ask_user: "Asking you", mcp__pris__show_image: "Showing you an image",
};

function activityName(tool) {
  // No tool call yet in this turn: the model is still thinking or writing.
  if (tool === null) return "Thinking…";
  if (Object.hasOwn(ACTIVITIES, tool)) return ACTIVITIES[tool];
  return `Running ${tool.replace(/^mcp__/, "").replaceAll("__", " ")}`;
}

function railMeta(c) {
  const d = document.createElement("span");
  d.className = "d";
  if (c.unread !== null && c.state === "running") {
    // No room for the words on a working row: its pulsing dot takes the accent, and they are only read out.
    const words = document.createElement("span");
    words.className = "sr-only";
    words.textContent = "new reply · ";
    d.append(words);
  } else if (c.unread !== null) {
    const dot = document.createElement("span");
    dot.className = "unread-dot";
    dot.setAttribute("aria-hidden", "true");
    d.append(dot, "new reply · ");
  }
  d.append(`${c.source} · `);
  if (c.state === "needs_you") d.append(railTime("waiting", c.waiting_since));
  else if (c.state === "idle") d.append(railTime("ago", c.last_activity_at));
  else {
    // The activity gives way to the clock, so the line never wraps and the rows under it do not move.
    const what = document.createElement("span");
    what.className = "rail-activity";
    what.textContent = activityName(c.activity.last_tool);
    d.append(what, " · ", railTime("clock", c.activity.started_at));
  }
  return d;
}

function railRow(c, old) {
  const li = document.createElement("li");
  li.className = "history-row";
  const b = document.createElement("button");
  b.type = "button";
  b.dataset.id = c.id;
  b.dataset.focus = `row:${c.id}`;
  b.dataset.state = c.state;
  if (c.awaiting_title) b.dataset.awaitingTitle = "";
  b.title = new Date(c.last_activity_at * 1000).toLocaleString();
  const t = document.createElement("span"); t.className = "t"; t.textContent = c.title;
  // A copy stays told apart after the model or the person renames it.
  if (c.fork) {
    t.insertAdjacentHTML("afterbegin", BRANCH_ICON);
    t.firstElementChild.removeAttribute("aria-hidden");
    t.firstElementChild.setAttribute("role", "img");
    t.firstElementChild.setAttribute("aria-label", "Fork of another conversation");
  }
  if (c.unread !== null) b.dataset.unread = "";
  b.append(t);
  // A search hit in a message shows where it matched; the server marks the words with [ and ].
  if ("snippet" in c && c.snippet !== null) {
    const sn = document.createElement("span"); sn.className = "sn";
    c.snippet.split(/[\[\]]/).forEach((piece, n) => {
      if (n % 2 === 0) { sn.append(piece); return; }
      const m = document.createElement("mark"); m.textContent = piece; sn.append(m);
    });
    b.append(sn);
  }
  b.append(railMeta(c));
  // A modified or a middle click opens the conversation in a new tab, as on a link.
  const openTab = () => window.open(`/c/${c.id}`, "_blank");
  b.onclick = (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey) { openTab(); return; }
    if (c.id === current) closeNav(); // reading it again leaves the drawer alone
    openConversation(c.id);
  };
  b.onauxclick = (e) => { if (e.button === 1) openTab(); };
  // Ctrl/Cmd+Enter opens a link this way; a button gets no click from it (Shift+Enter does click).
  b.onkeydown = (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) openTab(); };
  b.onmousedown = (e) => { if (e.button === 1) e.preventDefault(); }; // else the list starts to autoscroll
  const star = document.createElement("button");
  star.type = "button";
  star.className = "star";
  star.dataset.id = c.id;
  star.dataset.focus = `star:${c.id}`;
  markStar(star, c.id, `Favorite ${c.title}`);
  li.append(b, star);
  if (c.question !== null) {
    // The same question keeps its box, with the answer on its way or the error it got.
    const box = old === undefined ? null : old.querySelector(`.rail-answer[data-qid="${c.question.id}"]`);
    li.append(box === null ? railAnswer(c) : box);
  }
  // A row with a question to answer holds buttons of its own, which a swipe would drag along.
  if (c.unread !== null && c.question === null) swipeToRead(li, c, old);
  return li;
}

// The question of a row that one press answers, over its options. The row itself still opens the conversation.
function railAnswer(c) {
  const box = document.createElement("div");
  box.className = "rail-answer";
  box.dataset.qid = c.question.id;
  box.dataset.conversation = c.id;
  box.setAttribute("role", "group");
  const text = document.createElement("div");
  text.className = "rail-question question-md";
  text.id = `rail-question-${c.question.id}`;
  text.innerHTML = markdown(c.question.question, QUESTION_MD, c.id);
  for (const a of text.querySelectorAll("a[href]")) { a.target = "_blank"; a.rel = "noopener noreferrer"; }
  for (const frame of text.querySelectorAll(".embed")) frame.remove(); // a chart needs the conversation's width
  box.setAttribute("aria-labelledby", text.id);
  box.append(text);
  for (const option of c.question.options) {
    const pick = document.createElement("button");
    pick.type = "button";
    const label = document.createElement("span");
    label.innerHTML = inlineMarkdown(option.label);
    pick.append(label);
    if (option.description) {
      const desc = document.createElement("span");
      desc.className = "rail-desc";
      desc.innerHTML = inlineMarkdown(option.description);
      pick.append(desc);
    }
    pick.onclick = () => answerFromRail(c.id, c.question.id, option.label, box);
    box.append(pick);
  }
  const error = document.createElement("p");
  error.className = "question-err";
  error.setAttribute("role", "alert");
  error.hidden = true;
  box.append(error);
  return box;
}

// A question's code blocks copy from the list too, and its images are seen in the conversation.
historyList.addEventListener("click", (e) => {
  const copy = e.target.closest(".copy-btn");
  if (copy !== null) { copyText(copy, copy.parentElement.querySelector("pre").textContent); return; }
  const img = e.target.closest(".rail-question a > img");
  if (img === null) return;
  e.preventDefault();
  openConversation(img.closest(".rail-answer").dataset.conversation);
});

async function answerFromRail(conversationId, qid, answer, box) {
  const buttons = box.querySelectorAll("button");
  const error = box.querySelector(".question-err");
  const fail = (message) => {
    for (const b of buttons) b.disabled = false;
    error.textContent = message;
    error.hidden = false;
  };
  for (const b of buttons) b.disabled = true;
  error.hidden = true;
  let r;
  try {
    r = await call(`/api/questions/${encodeURIComponent(qid)}/answer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ answer }),
    });
  } catch (err) {
    fail(String(err));
    throw err;
  }
  // 409: answered or cancelled elsewhere since the rail was loaded, so the reload below drops the buttons.
  if (!r.ok && r.status !== 409) {
    const detail = await errorDetail(r);
    fail(detail !== "" ? detail : `HTTP ${r.status}`);
    return;
  }
  localStorage.removeItem(answerKey(conversationId, qid));
  // The open conversation shows the answer at once. Without a card for the question it was not following the
  // turn (started elsewhere since it was opened): loading it again shows both and follows the rest.
  if (r.ok && current === conversationId) {
    if (stream !== null && stream.turn.questions.has(qid)) stream.turn.resolveQuestion(qid, answer, "answered");
    else openConversation(conversationId); // not awaited: it returns only when the running turn ends
  }
  await loadHistory();
}

// Other conversations change state on their own (a cron turn runs, a question waits): the rail follows while the page
// is in view, and at once when it comes back into view.
setInterval(() => {
  if (document.hidden || me === null || !me.linked) return;
  // A slow list gets no second request, which would drop its answer; the open conversation is looked at all the same.
  if (historyFetching === 0) loadHistory();
  catchUp(drawnActivity);
}, 5000);
setInterval(() => { if (!document.hidden && me !== null && me.linked) loadModelLine(); }, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && me !== null && me.linked) loadHistory(); });

// On a narrow screen the rail slides in over the page; on a wide one it is always there.
function closeNav() {
  const was = body.classList.contains("nav-open");
  body.classList.remove("nav-open");
  menuBtn.setAttribute("aria-expanded", "false");
  watchRead();
  if (was) reportView();
}

// ---------- meta ----------

async function loadMeta() {
  const r = await fetch("/api/meta");
  if (!r.ok) throw new Error(`meta: HTTP ${r.status}`);
  const meta = await r.json();
  document.title = `${meta.title} ✦`;
  document.getElementById("sr-title").textContent = meta.title;
  body.classList.toggle("custom-title", meta.title.toLowerCase() !== "pris");
  document.getElementById("intro-title").textContent = meta.title;
  for (const name of document.querySelectorAll(".brand-name")) name.textContent = meta.title;
  inboxUrl = meta.admin_url !== null ? `${meta.admin_url.replace(/\/+$/, "")}/admin#inbox` : null;
  deepOn = meta.deep_search;
  if (deepOn) historySearch.placeholder = "Search or describe";
  syncDeep();
  const examples = document.getElementById("examples");
  examples.replaceChildren();
  if (meta.examples.length === 0) {
    examples.hidden = true;
    return;
  }
  for (const text of meta.examples) {
    const pill = document.createElement("button");
    pill.className = "pill";
    pill.type = "button";
    pill.textContent = text;
    pill.onclick = () => {
      input.value = text;
      saveDraft();
      syncMenu();
      fitInput();
      input.focus();
    };
    examples.append(pill);
  }
  examples.hidden = false;
  measureDock();
}

// ---------- wiring ----------

form.onsubmit = (e) => {
  e.preventDefault();
  submitMessage(e.submitter === alternateSend ? alternateSend.value : sendBtn.value);
};

function submitMessage(action) {
  if (!canSend()) return; // Keyboard shortcuts can bypass a disabled button.
  const q = input.value.trim();
  const aside = q.match(BTW_RE);
  if (aside !== null) { // never steers, so it does not wait for anything of the running turn
    sideQuestion(aside[1] === undefined ? "" : aside[1].trim());
    return;
  }
  if (busy && (stopBtn.hidden || stream === null)) return; // not yet following the running turn
  if (attachments.length > 0 && RETRY_RE.test(q)) {
    pasteNote("/retry keeps the attachments of your last prompt. Remove the new ones.");
    return;
  }
  const pendingQid = stream !== null ? stream.turn.pendingQuestionId : null;
  if (action === "send" && pendingQid !== null && attachments.length > 0 && !FORK_RE.test(q)) {
    pasteNote(`Attachments cannot answer a question. Use ${MOD}+Shift+Enter to queue them.`);
    return;
  }
  const key = draftKey();
  const sent = attachments;
  localStorage.removeItem(key);
  input.value = "";
  syncMenu();
  fitInput();
  const images = sent.filter((a) => a.kind === "image").map(({ media_type, data, number }) => ({ media_type, data, number }));
  const files = sent.filter((a) => a.kind === "file").map(({ name, data, number }) => ({ name, data, number }));
  attachments = [];
  changeTray(key, (items) => items.filter((a) => !sent.some((s) => s.id === a.id)));
  renderTray();
  const isCommand = images.length === 0 && files.length === 0 && COMMAND_RE.test(q);
  const giveBack = () => takeBack(key, q, sent);
  if (!busy) ask(q, images, files, giveBack);
  else if (isCommand || FORK_RE.test(q)) command(q, images, files, giveBack); // /fork never steers the running turn
  else if (action === "queue") queueMessage(q, images, files, giveBack);
  else if (pendingQid === null) steer(q, images, files, giveBack);
  else submitQuestionAnswer(pendingQid, stream.turn.answerWith(pendingQid, q), stream.turn, giveBack);
  focusPrompt();
}
stopBtn.onclick = stopTurn;
jumpBtn.onclick = () => stream.turn.showQuestion();
input.oninput = () => { syncMenu(); fitInput(); saveDraft(); };
input.onpaste = (e) => {
  const files = [...e.clipboardData.files];
  if (files.length === 0) return;
  e.preventDefault();
  attach(files);
};
attachBtn.onclick = () => filesInput.click();
filesInput.onchange = () => { attach([...filesInput.files]); filesInput.value = ""; };
// The clipboard can be read only in a secure context; style.css shows the button on touch screens alone.
pasteBtn.hidden = !window.isSecureContext;
pasteBtn.onmousedown = (e) => e.preventDefault(); // the press would take focus, and a phone's keyboard, from the input
pasteBtn.onclick = () => pasteImages().catch((e) => {
  if (e.name === "NotAllowedError") return pasteNote("Clipboard access denied.");
  pasteNote("Cannot paste the image.");
  throw e;
});
form.ondragover = (e) => {
  if (!e.dataTransfer.types.includes("Files")) return;
  e.preventDefault();
  form.classList.add("dropping");
};
form.ondragleave = (e) => { if (!form.contains(e.relatedTarget)) form.classList.remove("dropping"); };
form.ondrop = (e) => {
  e.preventDefault();
  form.classList.remove("dropping");
  attach([...e.dataTransfer.files]);
};
input.onkeydown = (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.altKey && !e.isComposing) {
    e.preventDefault();
    submitMessage(e.shiftKey ? "queue" : "send");
    return;
  }
  // On a touch screen Enter is a new line: commands are picked and messages sent by tapping.
  const enter = e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.isComposing && !touch.matches;
  // The open completion menu takes the keys that move in it, pick from it and close it.
  if (menu.length > 0) {
    // With Alt the arrows step through the conversations, a restored draft's open menu or not.
    if (!e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault();
      menuAt = (menuAt + (e.key === "ArrowDown" ? 1 : menu.length - 1)) % menu.length;
      drawMenu();
      return;
    }
    if (enter || (e.key === "Tab" && !e.isComposing)) { e.preventDefault(); complete(menu[menuAt]); return; }
    if (e.key === "Escape") { e.preventDefault(); dismissed = input.value; syncMenu(); return; }
  }
  // Enter sends a draft of one line; in a longer one it adds another.
  if (enter && !e.altKey && !input.value.includes("\n")) { e.preventDefault(); form.requestSubmit(); }
};
menuBtn.onclick = () => {
  menuBtn.setAttribute("aria-expanded", String(body.classList.toggle("nav-open")));
  watchRead();
  reportView();
};
for (const chip of historyFilters.querySelectorAll(".filter-chip")) {
  chip.onclick = () => setListPrefs({ source: chip.dataset.source });
}
historyFavoritesBtn.onclick = () => setListPrefs({ favorites: !listPrefs.favorites });
historyUnreadBtn.onclick = () => setListPrefs({ unread: !listPrefs.unread });
let searchTimer = null;
historySearch.oninput = () => {
  dropDeep();
  syncSearchStatus();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { historyQuery = historySearch.value.trim(); loadHistory(); }, 250);
};
// Enter asks for a deep search where it is offered. Esc clears the search; on an empty one it goes back to the message.
historySearch.onkeydown = (e) => {
  if (e.key === "Enter" && !e.isComposing) {
    if (!deepBox.hidden && !deepBtn.disabled) deepSearch();
    return;
  }
  if (e.key !== "Escape" || e.isComposing) return;
  e.preventDefault();
  if (historySearch.value !== "") {
    e.stopPropagation(); // the rail stays open
    historySearch.value = "";
    historySearch.oninput();
    return;
  }
  historySearch.blur();
  input.focus();
};
deepBtn.onclick = () => {
  if (deep === null || deep.status !== "done") { deepSearch(); return; }
  clearSearch();
  loadHistory();
};
document.getElementById("nav-scrim").onclick = closeNav;
document.getElementById("new-btn").onclick = reset;
shareBtn.onclick = async () => {
  await navigator.clipboard.writeText(`${location.origin}/c/${current}`);
  shareBtn.textContent = "Link copied";
  setTimeout(() => { shareBtn.textContent = "Copy link"; }, 1600);
};
const mark = document.getElementById("mark");
mark.onanimationend = () => mark.classList.remove("spin");
mark.onclick = () => mark.classList.add("spin");
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeNav(); });

// ---------- model and effort picker ----------

// Admins pick what /model and /effort set: the pick is sent as that command, with nothing added to the thread.
const pickerBtn = document.getElementById("picker-btn");
const pickerDialog = document.getElementById("picker-dialog");
const pickerTabs = document.querySelectorAll("#picker-tabs button");
const pickerNote = document.getElementById("picker-note");
const pickerError = document.getElementById("picker-error");
const pickerSearch = document.getElementById("picker-search");
const pickerList = document.getElementById("picker-list");
let pickerMode = "model"; // "model" or "effort", which is also the command a pick sends
let pickerData = null;    // /api/model-choices for the open picker; null until it answers
let pickerRows = [];      // rows the filter leaves, {value, name, note, current}
let pickerAt = 0;         // highlighted row
let pickerRequest = 0;    // tells the answer of an earlier opening apart

function effortLabel(value) {
  const { runs_as } = pickerData.efforts.find((e) => e.value === value);
  return runs_as === value ? value : `${value} → ${runs_as}`;
}

// The default row first: it clears the override.
function pickerChoices() {
  const { model, effort, models, efforts } = pickerData;
  if (pickerMode === "model") {
    const from = model.from_skill ? "set by a skill in this chat" : "web default";
    // Under an id, the name the top bar gives it, where that differs: the filter finds it by either.
    const readable = (id) => modelName(id) === id ? "" : modelName(id);
    const standing = [model.default, readable(model.default), from].filter((part) => part !== "").join(" · ");
    return [
      { value: "default", name: "default", note: standing, current: model.override === null },
      ...models.map((id) => ({ value: id, name: id, note: readable(id), current: id === model.override })),
    ];
  }
  const from = effort.frozen ? "kept from this chat's first turn" : "web default";
  const note = effort.default === null ? "picked from the next message" : `${effortLabel(effort.default)} · ${from}`;
  return [
    { value: "default", name: "default", note, current: effort.override === null },
    ...efforts.map((e) => ({ value: e.value, name: effortLabel(e.value), note: "", current: e.value === effort.override })),
  ];
}

// What the next turn runs on, then what a change does not reach.
function pickerTruth() {
  const { model, effort, running } = pickerData;
  const nextModel = model.override === null ? model.default : model.override;
  const nextEffort = effort.override === null ? effort.default : effort.override;
  const lines = [`Next turn: ${nextModel} · ${nextEffort === null ? "effort picked from its message" : effortLabel(nextEffort)}`];
  if (running !== null) lines.push(`The running turn stays on ${running.model} · ${running.effort}; a message sent now joins it.`);
  lines.push("Saved for all your web chats.");
  return lines.join("\n");
}

function markPickerRow() {
  pickerList.querySelectorAll('[role="option"]').forEach((li, i) => li.setAttribute("aria-selected", String(i === pickerAt)));
  if (pickerRows.length === 0) pickerSearch.removeAttribute("aria-activedescendant");
  else pickerSearch.setAttribute("aria-activedescendant", `picker-option-${pickerAt}`);
}

function pickerPlaceholder(text) {
  const li = document.createElement("li");
  li.className = "picker-empty";
  li.textContent = text;
  pickerList.replaceChildren(li);
}

// Draws the rows the filter leaves; `at` picks the highlighted one of them.
function drawPicker(at) {
  for (const tab of pickerTabs) tab.setAttribute("aria-pressed", String(tab.dataset.mode === pickerMode));
  if (pickerData === null) {
    pickerRows = [];
    pickerNote.textContent = "";
    if (pickerError.hidden) pickerPlaceholder("Loading…");
    else pickerList.replaceChildren();
    markPickerRow();
    return;
  }
  pickerNote.textContent = pickerTruth();
  const terms = pickerSearch.value.toLowerCase().split(/\s+/);
  pickerRows = pickerChoices().filter((row) => terms.every((term) => `${row.name} ${row.note}`.toLowerCase().includes(term)));
  pickerAt = at(pickerRows);
  pickerList.replaceChildren(...pickerRows.map((row, i) => {
    const li = document.createElement("li");
    li.id = `picker-option-${i}`;
    li.setAttribute("role", "option");
    if (row.current) li.dataset.current = "1";
    const name = document.createElement("span"); name.className = "name"; name.textContent = row.name;
    const note = document.createElement("span"); note.className = "note"; note.textContent = row.note;
    li.append(name, note);
    if (row.current) {
      li.insertAdjacentHTML("beforeend", '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" role="img" aria-label="current"><path d="m3 8.5 3.5 3.5L13 4.5"/></svg>');
    }
    li.onmousedown = (e) => e.preventDefault(); // the press would take focus from the filter
    li.onmousemove = () => { pickerAt = i; markPickerRow(); };
    li.onclick = () => pick(row);
    return li;
  }));
  if (pickerRows.length === 0) pickerPlaceholder("Nothing found.");
  markPickerRow();
  if (pickerRows.length > 0) pickerList.children[pickerAt].scrollIntoView({ block: "nearest" });
}

// The row of the current choice, else the first.
function atCurrent(rows) {
  return Math.max(0, rows.findIndex((row) => row.current));
}

function setPickerMode(mode) {
  pickerMode = mode;
  pickerSearch.value = "";
  drawPicker(atCurrent);
}

async function openPicker(mode) {
  const request = ++pickerRequest;
  pickerData = null;
  pickerError.hidden = true;
  setPickerMode(mode);
  closeNav();
  pickerDialog.showModal();
  const id = opening !== null ? opening : current;
  let r;
  try {
    r = await callAfterEffort(`/api/model-choices${id === null ? "" : `?${new URLSearchParams({ conversation_id: id })}`}`);
  } catch (err) {
    if (request === pickerRequest) {
      pickerError.textContent = `Cannot load the model list. ${err}`;
      pickerError.hidden = false;
      drawPicker(atCurrent);
    }
    throw err;
  }
  if (request !== pickerRequest) return;
  if (r.ok) {
    pickerData = await r.json();
  } else {
    pickerError.textContent = `HTTP ${r.status}: ${await errorDetail(r)}`;
    pickerError.hidden = false;
  }
  drawPicker(atCurrent);
}

// Alt+M opens the picker on the models and closes it there; from the effort list it switches to them.
function togglePicker() {
  if (pickerDialog.open && pickerMode === "model") { pickerDialog.close(); return; }
  if (!pickerDialog.open) openPicker("model");
  else setPickerMode("model");
  pickerSearch.focus(); // on a touch screen too: a key asked, so there is a hardware keyboard
}

// Where the keys go after a press on a button: to the filter, except after a tap on a touch screen, whose keyboard
// would cover the list. The list holds them then, for a hardware keyboard. A click made with a key has no click count.
function focusPicker(e) {
  (e.detail === 0 || !touch.matches ? pickerSearch : pickerList).focus();
}

// Alt+T: the level after the chat's own, set at once as /effort would be, for all the person's web chats like a pick.
// The command's reply is not drawn and not stored: the top bar says the effort.
let effortSet = Promise.resolve(); // settles once the server has answered every Alt+T and pick so far

function cycleEffort() {
  const id = opening !== null ? opening : current;
  // One after another, so each steps from the one before. A failure is reported as uncaught, and what waits
  // behind it still goes out.
  effortSet = effortSet.then(async () => {
    const r = await call("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: id, message: "/effort next" }),
    });
    if (!r.ok) throw new Error(`effort: HTTP ${r.status} ${await errorDetail(r)}`);
    await r.text();
    loadModelLine();
  }).catch(reportError);
}

// For what runs or shows a model or an effort: it follows the Alt+T presses and picks made before it. The options, and the conversation
// they name, are those of the moment of the call.
async function callAfterEffort(url, options, giveBack) {
  await effortSet;
  return call(url, options, giveBack);
}

// A pick changes what the next turn runs on and nothing else: the command's reply is not drawn. The picker stays
// until the server has taken it, and says why when it has not.
function pick(row) {
  if (row.current) { pickerDialog.close(); return; }
  const id = opening !== null ? opening : current;
  const setting = pickerMode;
  const request = pickerRequest;
  pickerError.hidden = true;
  effortSet = effortSet.then(async () => {
    const r = await call("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: id, message: `/${setting} ${row.value}` }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}: ${await errorDetail(r)}`);
    await r.text();
    if (request === pickerRequest) pickerDialog.close();
    loadModelLine();
  }).catch((err) => {
    pickerError.textContent = `Cannot set the ${setting}. ${err.message}`;
    pickerError.hidden = false;
    reportError(err);
  });
}

pickerBtn.onclick = (e) => { openPicker("model"); focusPicker(e); };
for (const tab of pickerTabs) tab.onclick = (e) => { setPickerMode(tab.dataset.mode); focusPicker(e); };
pickerSearch.oninput = () => drawPicker(() => 0);
pickerSearch.onkeydown = (e) => {
  if (e.altKey || e.ctrlKey || e.metaKey || e.isComposing) return;
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    if (pickerRows.length === 0) return;
    pickerAt = (pickerAt + (e.key === "ArrowDown" ? 1 : pickerRows.length - 1)) % pickerRows.length;
    markPickerRow();
    pickerList.children[pickerAt].scrollIntoView({ block: "nearest" });
    return;
  }
  if (e.key !== "Enter") return;
  e.preventDefault();
  if (pickerRows.length > 0) pick(pickerRows[pickerAt]);
};
pickerList.onkeydown = (e) => {
  if (e.key.length === 1 && !e.altKey && !e.ctrlKey && !e.metaKey) pickerSearch.focus(); // the character lands there
  else pickerSearch.onkeydown(e);
};
document.getElementById("picker-close").onclick = () => pickerDialog.close();
pickerDialog.addEventListener("close", focusPrompt);

// ---------- model line ----------

// The top bar says what the conversation's last or running turn used, and what the next one runs on when that
// differs. Everybody reads it; for an admin it opens the picker.
const modelLine = document.getElementById("model-line");
const modelUsed = document.getElementById("model-used");
const modelNext = document.getElementById("model-next");
let modelRequest = 0; // tells the answer of an earlier load apart

// The API's own Claude ids read as names ("claude-opus-5-6" is "Opus 5.6"); any other id stays as it is.
function modelName(id) {
  const claude = /^claude-([a-z])([a-z]*)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$/.exec(id);
  if (claude === null) return id;
  const [, initial, rest, major, minor] = claude;
  return `${initial.toUpperCase()}${rest} ${major}${minor === undefined ? "" : `.${minor}`}`;
}

// One "model · effort" of the line, the effort apart so that a long model id is cut before it.
function drawModel(el, prefix, m) {
  el.hidden = m === null;
  if (m === null) return;
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = prefix + modelName(m.model);
  const effort = document.createElement("span");
  effort.className = "effort";
  // A null effort is one the decision model picks from the message.
  effort.textContent = ` · ${m.effort === null ? "auto" : m.effort}`;
  el.replaceChildren(name, effort);
}

async function loadModelLine() {
  // A browser that is not linked to an account has no chat to describe.
  if (me === null || !me.linked || unloaded) return;
  const request = ++modelRequest;
  const id = current;
  const r = await call(`/api/active-model${id === null ? "" : `?${new URLSearchParams({ conversation_id: id })}`}`);
  if (request !== modelRequest) return;
  if (!r.ok) throw new Error(`active model: HTTP ${r.status} ${await errorDetail(r)}`);
  const { used, next, running } = await r.json();
  // An empty chat has only what its first turn will run on: that is its model, not a change to come.
  const shown = id === null ? next : used;
  const upcoming = id === null ? null : next;
  drawModel(modelUsed, "", shown);
  drawModel(modelNext, "Next: ", upcoming);
  const full = (m) => `${m.model} · ${m.effort === null ? "effort picked from the message" : m.effort}`;
  const lines = [];
  if (used !== null) lines.push(`${running ? "Running" : "Last"} turn: ${full(used)}`);
  if (next !== null) lines.push(`Next turn: ${full(next)}`);
  if (me.admin) lines.push("Change model and effort (Alt+M)");
  modelLine.title = lines.join("\n");
  modelLine.hidden = false;
}

modelLine.onclick = (e) => { openPicker("model"); focusPicker(e); };

// ---------- keyboard shortcuts ----------

const MAC = /Mac|iPhone|iPad|iPod/.test(navigator.platform);
const MOD = MAC ? "Cmd" : "Ctrl";
const narrow = matchMedia("(max-width: 860px)"); // the width below which the rail is a drawer
const keysDialog = document.getElementById("keys-dialog");

function modMatch(e, key) {
  return (e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === key;
}

// On macOS, Option with a key can type a symbol into e.key, so the physical key is matched there too.
function altMatch(e, key, code) {
  return e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && (e.key.toLowerCase() === key || (MAC && e.code === code));
}

function isEditable(el) {
  return el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);
}

function searchConversations() {
  if (narrow.matches && !body.classList.contains("nav-open")) menuBtn.click();
  historySearch.focus();
  historySearch.select();
}

// Through the list's rows, top to bottom, folded ones too. With none of them open, down starts at the first and up at
// the last.
function stepConversation(step) {
  const rows = [...historyList.querySelectorAll("button[data-state]")]; // not the buttons a row holds
  const open = opening !== null ? opening : current;
  const at = rows.findIndex((row) => row.dataset.id === open);
  const next = at === -1 && step < 0 ? rows.length - 1 : at + step;
  if (next < 0 || next >= rows.length) return;
  rows[next].scrollIntoView({ block: "nearest" });
  rows[next].click();
}

// The next conversation that waits for the person, the longest waiting first, going round. Read from the whole list,
// whatever the rail's search and filters show.
async function nextWaiting() {
  const r = await call("/api/conversations");
  if (!r.ok) throw new Error(`waiting: HTTP ${r.status}`);
  const waiting = (await r.json()).filter((c) => c.state === "needs_you").sort((a, b) => a.waiting_since - b.waiting_since);
  if (waiting.length === 0) return;
  const open = opening !== null ? opening : current;
  const next = waiting[(waiting.findIndex((c) => c.id === open) + 1) % waiting.length].id;
  if (next !== open) openConversation(next); // not awaited: it returns only when the running turn ends
  const row = historyList.querySelector(`button[data-id="${next}"]`);
  // null: the rail's search or filters leave it out.
  if (row !== null) row.scrollIntoView({ block: "nearest" });
}

function toggleShortcuts() {
  if (keysDialog.open) keysDialog.close();
  else keysDialog.showModal();
}

// One entry per line of the help dialog; an entry with `match` is also what those keys run, and `dialog` names
// the dialog they still work in. An `admin` entry exists for admins only.
const SHORTCUTS = [
  { keys: ["Enter"], label: "Send one line, or queue while working" },
  { keys: [MOD, "Enter"], label: "Send now" },
  { keys: [MOD, "Shift", "Enter"], label: "Queue for when this turn ends" },
  { keys: ["Shift", "Enter"], label: "New line (Enter also adds lines once multi-line)" },
  {
    keys: ["Tab"], label: "Use the suggested message (empty composer)",
    match: (e) => e.target === input && e.key === "Tab" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && !useSuggestion.hidden,
    run: takeSuggestion,
  },
  {
    keys: ["↑"], label: "Edit the last queued message (empty composer)",
    match: (e) => e.target === input && e.key === "ArrowUp" && !e.repeat && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey
      && !queueList.hidden && input.value === "" && attachments.length === 0
      && !unloaded && trayKey === draftKey() && ![...attaching].some((batch) => batch.key === trayKey),
    run: () => queueList.lastElementChild.querySelector(".edit-queued").click(),
  },
  {
    keys: ["Alt", "I"], label: "Focus the message",
    match: (e) => altMatch(e, "i", "KeyI"), run: () => { closeNav(); input.focus(); },
  },
  {
    // An open dialog takes Esc itself, and so do a field with a menu or an editor to close.
    keys: ["Esc"], label: "Close menus and dialogs, then focus the message",
    match: (e) => e.key === "Escape" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey, run: () => input.focus(),
  },
  {
    keys: [MOD, "K"], label: "Search conversations (Esc clears, then back to message)",
    match: (e) => modMatch(e, "k"), run: searchConversations,
  },
  { keys: ["Alt", "W"], label: "Next conversation that needs you", match: (e) => altMatch(e, "w", "KeyW"), run: nextWaiting },
  { keys: ["Alt", "N"], label: "New chat", match: (e) => altMatch(e, "n", "KeyN"), run: reset },
  {
    keys: ["Alt", "↑ / ↓"], label: "Previous / next conversation",
    match: (e) => altMatch(e, "arrowup", "ArrowUp") || altMatch(e, "arrowdown", "ArrowDown"),
    run: (e) => stepConversation(e.key === "ArrowUp" ? -1 : 1),
  },
  {
    keys: ["Alt", "S"], label: "Add to or remove from favorites",
    match: (e) => current !== null && altMatch(e, "s", "KeyS"),
    run: () => {
      lastFavoriteClick = null;
      favoriteHold.delete(current); // one press, nothing to repeat: the row moves at once
      return changeFavorite(current, ({ toggle }) => toggle);
    },
  },
  {
    keys: [MOD, "B"], label: "Show or hide conversations (narrow window)",
    match: (e) => narrow.matches && modMatch(e, "b"), run: () => menuBtn.click(),
  },
  {
    keys: ["Alt", "M"], label: "Model picker", admin: true, dialog: "picker-dialog",
    match: (e) => me !== null && me.admin && altMatch(e, "m", "KeyM"), run: togglePicker,
  },
  {
    keys: ["Alt", "T"], label: "Cycle effort", admin: true,
    match: (e) => me !== null && me.admin && altMatch(e, "t", "KeyT"), run: cycleEffort,
  },
  {
    keys: [MOD, ","], label: "Settings (admin panel)", admin: true,
    match: (e) => me !== null && me.admin && modMatch(e, ","), run: () => adminBtn.click(),
  },
  {
    keys: ["Alt", "/"], label: "Keyboard shortcuts (or ? outside a field)", dialog: "keys-dialog",
    match: (e) => altMatch(e, "/", "Slash") || (e.key === "?" && !e.ctrlKey && !e.metaKey && !e.altKey && !isEditable(e.target)),
    run: toggleShortcuts,
  },
];

for (const { keys, label, admin } of SHORTCUTS) {
  const row = document.createElement("div");
  if (admin) { row.dataset.admin = "1"; row.hidden = true; } // until applyMe knows who is here
  const term = document.createElement("dt");
  term.textContent = label;
  const combo = document.createElement("dd");
  combo.append(...keys.map((key) => {
    const cap = document.createElement("kbd");
    cap.textContent = key;
    return cap;
  }));
  row.append(term, combo);
  document.getElementById("keys-list").append(row);
}
historySearch.title = `Search conversations (${MOD}+K)`;
menuBtn.title = `Conversations (${MOD}+B)`;
adminBtn.title = `Settings (${MOD}+,)`;
document.getElementById("keys-btn").onclick = toggleShortcuts;
document.getElementById("keys-close").onclick = toggleShortcuts;

document.addEventListener("keydown", (e) => {
  // A field that used the key itself (the arrows of the command list) keeps it.
  if (e.defaultPrevented || e.isComposing) return;
  const shortcut = SHORTCUTS.find((entry) => "match" in entry && entry.match(e));
  if (shortcut === undefined) return;
  // A dialog owns the keyboard; only the own keys of the help and the picker still act on them.
  const open = document.querySelector("dialog[open]");
  if (open !== null && open.id !== shortcut.dialog) return;
  e.preventDefault();
  shortcut.run(e);
});
// The phone keyboard (index.html has it resize the page) and a smaller window would cover the end of the thread: a
// view that stands there stays there. Noted as the view or the thread changes, so that a resize knows where it was.
let atThreadEnd = true;
function noteThreadEnd() {
  atThreadEnd = window.scrollY + window.innerHeight > document.documentElement.scrollHeight - FOLLOW_PX;
}
window.addEventListener("scroll", noteThreadEnd, { passive: true });
new ResizeObserver(noteThreadEnd).observe(thread, { box: "border-box" });
new ResizeObserver(goOnScrolling).observe(thread, { box: "border-box" });
let viewHeight = window.innerHeight;
window.addEventListener("resize", () => {
  const before = viewHeight;
  viewHeight = window.innerHeight;
  // The empty chat's composer is in the page, not over it: the browser keeps it in sight.
  if (body.classList.contains("empty")) return;
  // A field being typed in inside the thread (an editor, an answer) stays in sight if it was, not if the person
  // had scrolled away from it.
  const field = document.activeElement;
  const typing = thread.contains(field) && field.matches("input, textarea")
    && field.getBoundingClientRect().top < before && field.getBoundingClientRect().bottom > 0;
  if (atThreadEnd) window.scrollTo(0, document.documentElement.scrollHeight);
  if (typing) field.scrollIntoView({ block: "nearest" });
});
window.addEventListener("resize", watchRead);
window.addEventListener("scroll", watchRead, { passive: true });
document.addEventListener("visibilitychange", watchRead);
// Whatever changes the composer's height: what it holds, or the buttons a running turn brings, which on a phone take
// a row of their own. A frame later, or the thread's observers would be resized from within this one's round.
new ResizeObserver(() => requestAnimationFrame(measureDock)).observe(dock, { box: "border-box" });
// Answers, images and opened steps change the thread's height; the composer changes its padding.
new ResizeObserver(watchRead).observe(thread, { box: "border-box" });
// A turn scrolled to stops below the top bar, which a model id wrapped on a touch screen makes taller.
new ResizeObserver(() => {
  document.documentElement.style.setProperty("--bar-h", `${topbar.offsetHeight}px`);
  // The model line arrives after an opened conversation has scrolled to its last turn: it goes below the bar again.
  const last = thread.lastElementChild;
  if (last === null) return; // an empty chat
  const { top } = last.getBoundingClientRect();
  if (top > 0 && top < topbar.offsetHeight) last.scrollIntoView({ block: "start" });
}).observe(topbar, { box: "border-box" });
// The composer and an open prompt editor have their height set in px from the text they hold.
function refit() {
  fitInput();
  if (editingTurn === null) return;
  if (editingTurn.answerEdit === null) editingTurn.fitEditInput();
  else editingTurn.answerEdit.fit();
}
window.addEventListener("textsize", refit);
window.addEventListener("railwidth", refit);
// A page that comes back may hold a stream that silently stopped, or none for a turn started elsewhere meanwhile.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (stream !== null && current !== null) openConversation(current);
  else catchUp(null); // all of it: an answer rewritten elsewhere does not count as activity
});

function route() {
  pickerDialog.close(); // it says what the conversation being left runs on
  const m = location.pathname.match(/^\/c\/([0-9a-f-]+)$/);
  if (m) openConversation(m[1]);
  else if (current !== null) reset();
  else restoreDraft();
  if (location.pathname === "/share") openShare();
  // The link of a Telegram message about an approval: the requests stand in the rail, which is a drawer on a phone.
  if (location.hash === "#approve" && narrow.matches && !body.classList.contains("nav-open")) menuBtn.click();
}
window.addEventListener("popstate", route);

// ---------- identity ----------

function applyMe(data) {
  me = data;
  who.textContent = `Signed in as ${me.name}`;
  linkBtn.hidden = me.linked;
  browserBtn.hidden = !me.browser;
  adminBtn.hidden = !me.admin;
  pickerBtn.hidden = !me.admin;
  modelLine.disabled = !me.admin;
  if (me.admin) modelLine.setAttribute("aria-haspopup", "dialog");
  else modelLine.removeAttribute("aria-haspopup");
  for (const row of document.querySelectorAll("#keys-list [data-admin]")) row.hidden = !me.admin;
}

// Runs once this browser has a session: on load with a cookie, or after the name prompt.
function start(data) {
  applyMe(data);
  // Nothing but linking works for a browser that is not linked to an account yet.
  if (!me.linked) { linkBtn.click(); return; }
  loadCommands();
  const loading = document.createElement("li");
  loading.className = "history-empty";
  loading.textContent = "Loading conversations…";
  historyList.replaceChildren(loading);
  loadHistory();
  loadAsks();
  loadModelLine();
  loadPush();
  route();
  // A conversation on its way takes the cursor once its draft is in the prompt.
  if (opening === null) focusPrompt();
}

document.getElementById("name-form").onsubmit = async (e) => {
  e.preventDefault();
  const r = await fetch("/api/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: nameInput.value.trim() }),
  });
  // 400: the server refuses this name and says why. The prompt stays open.
  if (r.status === 400) {
    nameError.textContent = await errorDetail(r);
    nameError.hidden = false;
    return;
  }
  // 409: another tab of this browser got its session a moment ago. This tab takes it over.
  if (r.status === 409) { location.reload(); return; }
  if (!r.ok) throw new Error(`session: HTTP ${r.status} ${await errorDetail(r)}`);
  const data = await r.json();
  me = data; // set before close(): the close listener reopens the prompt while there is no session
  nameDialog.close();
  start(data);
};
// Nothing works without a session, so Esc does not dismiss the prompt.
nameDialog.addEventListener("cancel", (e) => e.preventDefault());
nameDialog.addEventListener("close", () => { if (me === null) nameDialog.showModal(); });

linkBtn.onclick = async () => {
  linkBtn.disabled = true;
  try {
    const r = await call("/api/link-code", { method: "POST" });
    // 409: Telegram is off on this server, or another tab linked this browser. The server's words say which.
    if (r.status === 409) {
      linkNote.textContent = await errorDetail(r);
      linkCode.hidden = true;
      linkDialog.showModal();
      return;
    }
    if (!r.ok) throw new Error(`link code: HTTP ${r.status} ${await errorDetail(r)}`);
    const { code, expires_at } = await r.json();
    linkNote.textContent = "Send this code to the bot on Telegram, in a private chat, from an account an admin has added. It works once, for 10 minutes.";
    linkCode.textContent = code;
    linkCode.hidden = false;
    linkDialog.showModal();
    linkPoll = setInterval(async () => {
      if (Date.now() / 1000 >= expires_at) { linkDialog.close(); return; }
      const m = await call("/api/me");
      if (!m.ok) throw new Error(`me: HTTP ${m.status}`);
      const data = await m.json();
      if (!data.linked) return;
      // Linked: the page now speaks as the account.
      linkDialog.close();
      start(data);
    }, 2000);
  } finally {
    linkBtn.disabled = false;
  }
};
document.getElementById("link-close").onclick = () => linkDialog.close();

// ---------- clicks outside a dialog ----------

// A click or a tap outside a dialog closes it, as Esc does; the name prompt stays, since nothing works without a
// session, and so does the link code, since closing it ends the wait for the bot. A .sheet has padding, where the
// dialog is a click's target too: outside means off its box. The press has to start out there as well, or a selection
// dragged out of the dialog would close it.
let pressedOutside = null; // the dialog the last press started outside of; null: it started elsewhere

function outsideSheet(e) {
  if (!e.target.matches("dialog.sheet:not(#name-dialog, #link-dialog)")) return false;
  const box = e.target.getBoundingClientRect();
  return e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom;
}

document.addEventListener("pointerdown", (e) => { pressedOutside = outsideSheet(e) ? e.target : null; });
document.addEventListener("click", (e) => { if (e.target === pressedOutside && outsideSheet(e)) e.target.close(); });

// ---------- image viewer ----------

// Any conversation image (attached, from a tool, shown or delivered) opens full screen instead of in a new tab.
const viewer = document.getElementById("viewer");
const viewerImg = document.getElementById("viewer-img");
const viewerSave = document.getElementById("viewer-save");
// A click on the image or Enter on the link or button around it.
function viewImage(e) {
  const opener = e.target.closest("a, button");
  const img = opener === null ? null : opener.querySelector(":scope > img");
  if (img === null) return;
  // A side question's images are held in the page as data: URLs, which carry no name.
  const held = img.src.startsWith("data:");
  if (!held && !img.src.includes("/api/files/")) return;
  e.preventDefault();
  viewerImg.src = img.src;
  viewerImg.alt = img.alt;
  viewerSave.href = img.src;
  viewerSave.download = held ? img.dataset.name : decodeURIComponent(new URL(img.src).pathname.split("/").pop());
  viewer.showModal();
}
thread.addEventListener("click", viewImage);
btwLog.addEventListener("click", viewImage);
document.getElementById("viewer-close").onclick = () => viewer.close();
viewer.addEventListener("click", (e) => { if (e.target === viewer) viewer.close(); });
// Every way out of the dialog (the button, Esc, the link landing, the code expiring) ends the polling.
linkDialog.addEventListener("close", () => { clearInterval(linkPoll); linkPoll = null; });

// The shared remote browser, for the steps a site wants from a human (captcha, login, confirmation code).
browserBtn.onclick = async () => {
  // The tab is opened inside the click: one opened after the request would be a blocked popup on phones.
  const tab = window.open("about:blank", "_blank");
  const r = await call("/api/browser");
  if (!r.ok) {
    tab.close();
    throw new Error(`browser: HTTP ${r.status} ${await errorDetail(r)}`);
  }
  const { url, password } = await r.json();
  let target = `${url}${url.includes("?") ? "&" : "?"}autoconnect=1`;
  // browser.vnc_password is optional in config.json: null means the view asks for none.
  if (password !== null) target += `&password=${encodeURIComponent(password)}`;
  tab.opener = null;
  tab.location.replace(target);
};

async function boot() {
  const r = await fetch("/api/me");
  // 401: a first visit, or a device an admin signed out.
  if (r.status === 401) { nameDialog.showModal(); return; }
  if (!r.ok) throw new Error(`me: HTTP ${r.status}`);
  start(await r.json());
}

fitInput();
loadMeta();
boot();
// Makes the chat installable. Browsers have service workers only in a secure context (HTTPS or localhost).
if (window.isSecureContext) navigator.serviceWorker.register("/sw.js");
