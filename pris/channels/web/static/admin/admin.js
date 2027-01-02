"use strict";

const SECRET_MASK = "••••••••";
const LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];
const MAX_LOG_ROWS = 1000;

const view = document.getElementById("view");
const banner = document.getElementById("banner");
const nav = document.getElementById("nav");
const adminUserEl = document.getElementById("admin-user");
const menuBtn = document.getElementById("menu-btn");
const navScrim = document.getElementById("nav-scrim");
const aside = document.getElementById("aside");
// Set by a save that only takes effect on a restart: the time of the save, in seconds. A service started after it
// has the settings.
const RESTART_NEEDED_KEY = "pris.admin.restartNeeded";
// Pages whose lists, tables and editors take the whole width: they have no side column.
const WIDE_ROUTES = new Set(["status", "history", "usage", "logs", "inbox", "doctor", "persona", "prompts", "knowledge", "actions", "schedule", "users"]);

let me = null;
let renderSeq = 0;
// The open page's unsaved-changes test, or null when it has none: asked before leaving the page.
let unsaved = null;
// The address of the page that is drawn.
let currentHash = "";
// What the open page adds to the side column's State list: [label, text or node] rows.
let pageState = [];
let teardownFns = [];

class AuthRedirectError extends Error {}

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

// ---------- DOM & formatting helpers ----------

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs !== null && attrs !== undefined) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "className") node.className = v;
      else if (k === "textContent") node.textContent = v;
      else if (k === "value") node.value = v;
      else if (k === "checked") node.checked = Boolean(v);
      else if (k === "disabled") node.disabled = Boolean(v);
      else if (k === "readOnly") node.readOnly = Boolean(v);
      else if (k === "required") node.required = Boolean(v);
      else if (k === "open") node.open = Boolean(v);
      else if (k === "hidden") node.hidden = Boolean(v);
      else if (k.startsWith("on")) node.addEventListener(k.slice(2).toLowerCase(), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  // Children may be nested lists: a list of panels inside a list of page parts.
  for (const child of children.flat(Infinity)) {
    if (child !== null && child !== undefined && child !== false) node.append(child);
  }
  return node;
}

// Empty text inputs represent unset optional fields in config and cron payloads.
function trimOrNull(value) {
  const s = value.trim();
  return s === "" ? null : s;
}

function badge(text, variant) {
  return el("span", { className: `badge badge-${variant}`, textContent: text });
}

function stateBadge(state) {
  // States arrive as identifiers (not_started) and are shown as words.
  const text = state.replaceAll("_", " ");
  if (state === "up" || state === "connected" || state === "ok") return badge(text, "ok");
  if (state === "starting" || state === "degraded" || state === "running") return badge(text, "warn");
  if (state === "down" || state === "failed" || state === "error") return badge(text, "err");
  if (state === "disabled" || state === "not_started" || state === "unknown") return badge(text, "muted");
  return badge(text, "warn");
}

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function sameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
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

function stampEl(ts) {
  return el("time", {
    className: "tx-time",
    dateTime: new Date(ts * 1000).toISOString(),
    title: fmtTime(ts),
    textContent: fmtStamp(ts),
  });
}

function fmtRelative(ts) {
  const diff = Math.round(Date.now() / 1000 - ts);
  const abs = Math.abs(diff);
  const suffix = diff >= 0 ? "ago" : "from now";
  if (abs < 60) return `${abs}s ${suffix}`;
  if (abs < 3600) return `${Math.floor(abs / 60)}m ${suffix}`;
  if (abs < 86400) return `${Math.floor(abs / 3600)}h ${suffix}`;
  return `${Math.floor(abs / 86400)}d ${suffix}`;
}

function fmtElapsed(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
  return `${m}:${String(sec).padStart(2, "0")}`;
}

function timeEl(ts) {
  if (ts === null || ts === undefined) return el("span", { className: "muted", textContent: "—" });
  return el("span", { title: fmtTime(ts), textContent: fmtRelative(ts) });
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

function taskKindVariant(kind) {
  switch (kind) {
    case "subagent": return "accent";
    case "shell": return "warn";
    case "monitor": return "ok";
    case "workflow": return "accent";
    default: return "muted";
  }
}

// A workflow's agents counted by state, as "43 agents · 9 running · 33 done · 1 failed". count: {state: number}.
function workflowCounts(count) {
  const total = count.running + count.queued + count.done + count.failed;
  const parts = [`${total} ${total === 1 ? "agent" : "agents"}`];
  for (const state of ["running", "queued", "done", "failed"]) {
    if (count[state] > 0) parts.push(`${count[state]} ${state}`);
  }
  return parts.join(" · ");
}

function taskStepLine(ev) {
  const parts = [ev.phase];
  if (ev.status !== null) parts.push(`(${ev.status})`);
  if (ev.last_tool !== null) parts.push(`[${ev.last_tool}]`);
  const detail = ev.phase === "done" ? ev.summary : (ev.description || ev.summary);
  if (detail) parts.push(detail);
  return parts.join(" ");
}

function renderDiffPre(diffText) {
  const pre = el("pre", { className: "diff-pre" });
  const lines = diffText.replace(/\n$/, "").split("\n");
  for (const line of lines) {
    let cls = "";
    if (line.startsWith("diff --git") || line.startsWith("index ") || line.startsWith("--- ") || line.startsWith("+++ ")) {
      cls = "diff-meta";
    } else if (line.startsWith("@@")) {
      cls = "diff-hunk";
    } else if (line.startsWith("+")) {
      cls = "diff-add";
    } else if (line.startsWith("-")) {
      cls = "diff-del";
    }
    pre.append(el("span", { className: cls, textContent: line }));
  }
  return pre;
}

// A question's text, and what a person typed, are mostly plain: a line break is kept, and <name> and __DEV__ show as typed, as in the chat.
const QUESTION_MD = {
  breaks: true,
  walkTokens(token) {
    if (token.type === "html" || (token.type === "strong" && token.raw.startsWith("__"))) {
      Object.assign(token, { type: "text", text: token.raw.trimEnd(), tokens: undefined });
    }
  },
};

// "[Image #1]: broken" is a sentence there, not the address of a link, as in the chat.
marked.use({ tokenizer: { def() { return this.options.breaks ? undefined : false; } } });

// The chip of a question's option: its label with inline formatting only.
function optionChip(label, title) {
  const chip = el("span", { className: "choice", "data-label": label, title });
  chip.innerHTML = DOMPurify.sanitize(marked.parseInline(label.replace(/\s+/g, " "), QUESTION_MD), { ALLOWED_TAGS: ["strong", "em", "del", "code"], ALLOWED_ATTR: [] });
  return chip;
}

function renderMarkdown(text, convId, options) {
  const html = DOMPurify.sanitize(marked.parse(text, options));
  const holder = document.createElement("div");
  holder.innerHTML = html;
  // Code blocks get a copy button. The clipboard API exists only in a secure context (https or localhost).
  if (window.isSecureContext) {
    for (const pre of holder.querySelectorAll("pre")) {
      const wrap = el("div", { className: "code-wrap" });
      pre.replaceWith(wrap);
      wrap.append(pre, el("button", { type: "button", className: "copy-btn", textContent: "Copy" }));
    }
  }
  for (const table of holder.querySelectorAll("table")) {
    const wrap = el("div", { className: "table-scroll" });
    table.replaceWith(wrap);
    wrap.append(table);
  }
  for (const img of holder.querySelectorAll("img")) {
    const src = img.getAttribute("src");
    if (src === null) continue;
    if (/^([a-z][a-z0-9+.-]*:|\/)/i.test(src) && !src.startsWith("/api/files/")) {
      const link = el("a", {
        href: src,
        rel: "noopener noreferrer",
        target: "_blank",
        textContent: img.alt ? `Image: ${img.alt}` : "External image",
      });
      img.replaceWith(link);
      continue;
    }
    if (!src.startsWith("/api/files/")) img.src = `/api/files/${encodeURIComponent(convId)}/out/${encodeURIComponent(src)}`;
    img.loading = "lazy";
    const a = el("a", { href: img.src, target: "_blank", rel: "noopener" });
    img.replaceWith(a);
    a.append(img);
  }
  for (const a of holder.querySelectorAll("a[href]")) {
    const href = a.getAttribute("href");
    if (/^([a-z][a-z0-9+.-]*:|\/|#)/i.test(href)) continue;
    a.href = `/api/files/${encodeURIComponent(convId)}/out/${encodeURIComponent(href)}`;
    a.target = "_blank";
    a.rel = "noopener";
  }
  return holder.innerHTML;
}

// ---------- Banner & API client ----------

function clearBanner() {
  banner.hidden = true;
  banner.className = "";
  banner.replaceChildren();
}

// action: a button offered with the message (a restart after a save that needs one), or null.
function showBanner(kind, message, action = null) {
  banner.className = `banner-${kind}`;
  const parts = [el("div", { className: "banner-msg", textContent: message })];
  if (action !== null) parts.push(action);
  parts.push(el("button", {
    type: "button",
    className: "banner-close",
    "aria-label": "Dismiss",
    onClick: clearBanner,
  }));
  banner.replaceChildren(...parts);
  banner.hidden = false;
}

function showError(err) {
  if (err instanceof AuthRedirectError) return;
  console.error(err);
  showBanner("error", err instanceof Error ? err.message : String(err));
}

function showOk(message) {
  showBanner("ok", message);
}

async function api(path, opts) {
  const fetchOpts = { method: "GET", headers: { Accept: "application/json" } };
  if (opts !== undefined) {
    if (opts.method !== undefined) fetchOpts.method = opts.method;
    if (opts.body !== undefined) {
      fetchOpts.headers["Content-Type"] = "application/json";
      fetchOpts.body = JSON.stringify(opts.body);
    }
  }
  const r = await fetch(path, fetchOpts);
  if (r.status === 401) {
    location.href = "/";
    throw new AuthRedirectError("admin authentication required");
  }
  if (!r.ok) {
    const text = await r.text();
    const ct = r.headers.get("content-type");
    let detail = text !== "" ? text : `HTTP ${r.status}`;
    if (ct !== null && ct.includes("application/json")) {
      const data = JSON.parse(text);
      if (typeof data.detail === "string") detail = data.detail;
      else if (Array.isArray(data.detail)) {
        detail = data.detail.map((item) => {
          const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
          return loc ? `${loc}: ${item.msg}` : item.msg;
        }).join("; ");
      }
    }
    throw new ApiError(r.status, detail);
  }
  if (r.status === 204) return null;
  return r.json();
}

// The gateway's model list is optional wherever a model is picked: without it a notice shows and model ids are typed.
async function fetchModelsOptional() {
  try {
    const data = await api("/api/admin/models");
    return { models: data.models, error: null };
  } catch (err) {
    if (err instanceof AuthRedirectError) throw err;
    return { models: [], error: err instanceof Error ? err.message : String(err) };
  }
}

async function runAction(btn, fn) {
  clearBanner();
  const prevDisabled = btn !== null ? btn.disabled : false;
  if (btn !== null) btn.disabled = true;
  try {
    await fn();
  } catch (err) {
    showError(err);
  } finally {
    if (btn !== null && btn.isConnected) btn.disabled = prevDisabled;
  }
}

function registerTeardown(fn) {
  teardownFns.push(fn);
}

function runTeardowns() {
  const fns = teardownFns;
  teardownFns = [];
  for (const fn of fns) fn();
}

// ---------- Key-value pair editor (for headers / env) ----------

function createKvEditor(initialMap, { keyPlaceholder, valuePlaceholder, addLabel }) {
  const container = el("div", { className: "kv-list" });
  const rowsWrap = el("div", { className: "kv-list" });

  function addRow(k, v) {
    const kInput = el("input", { type: "text", className: "inline-input mono", placeholder: keyPlaceholder, value: k });
    const vInput = el("input", { type: "text", className: "inline-input mono", placeholder: valuePlaceholder, value: v });
    const row = el(
      "div",
      { className: "kv-row" },
      kInput,
      vInput,
      el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: "Remove",
        "data-edits": true,
        onClick: () => row.remove(),
      }),
    );
    row._k = kInput;
    row._v = vInput;
    rowsWrap.append(row);
  }

  for (const [k, v] of Object.entries(initialMap)) {
    addRow(k, v);
  }

  const addBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    textContent: addLabel,
    "data-edits": true,
    onClick: () => addRow("", ""),
  });

  container.append(rowsWrap, el("div", null, addBtn));
  container.readMap = () => {
    const out = {};
    for (const row of rowsWrap.children) {
      const k = row._k.value.trim();
      const v = row._v.value;
      if (k === "" && v === "") continue;
      if (k === "") throw new Error("Header/env key cannot be empty");
      out[k] = v;
    }
    return out;
  };
  return container;
}

// ============================================================
// Section 1: shared setup UI (explanations, fields, model picker, settings form)
// ============================================================

let uiSeq = 0;

// Puts a top-layer popover next to its anchor: below it when there is room, above it otherwise.
function placePopover(pop, anchor, matchWidth) {
  const r = anchor.getBoundingClientRect();
  if (matchWidth) pop.style.width = `${Math.max(r.width, 260)}px`;
  const below = window.innerHeight - r.bottom - 12;
  const above = r.top - 12;
  const fitsBelow = below >= Math.min(pop.scrollHeight, 220) || below >= above;
  pop.style.maxHeight = `${Math.max(120, Math.min(360, fitsBelow ? below : above))}px`;
  const left = Math.max(8, Math.min(r.left, window.innerWidth - pop.offsetWidth - 8));
  pop.style.left = `${left}px`;
  pop.style.top = fitsBelow ? `${r.bottom + 4}px` : `${Math.max(8, r.top - pop.offsetHeight - 4)}px`;
}

// An (i) button that opens a short explanation. The popover is the browser's own: Escape and a click elsewhere close it.
function info(text, about) {
  const pop = el("div", { className: "info-pop", popover: "auto", role: "note", textContent: text });
  const btn = el("button", { type: "button", className: "info-btn", "aria-label": `About: ${about}` });
  btn.popoverTargetElement = pop;
  pop.addEventListener("toggle", (e) => {
    if (e.newState === "open") placePopover(pop, btn, false);
  });
  return el("span", { className: "info" }, btn, pop);
}

// A scrolled page moves the anchor away from under an open explanation.
window.addEventListener("scroll", (e) => {
  for (const pop of document.querySelectorAll(".info-pop:popover-open")) {
    if (!pop.contains(e.target)) pop.hidePopover();
  }
}, true);

// The id a label points at, set on a switch too: every on/off setting is a switch.
function asSwitch(box) {
  box.id = `f-${++uiSeq}`;
  box.classList.add("switch");
  box.setAttribute("role", "switch");
  return box.id;
}

// One setting, as a ruled row: its name on the left with an (i) for more (opts.help) and a slanted note under it
// (opts.hint), its control on the right.
function field(label, control, opts = {}) {
  const id = `f-${++uiSeq}`;
  const direct = control instanceof HTMLInputElement || control instanceof HTMLSelectElement || control instanceof HTMLTextAreaElement;
  const target = direct ? control : control.querySelector("[data-field-input]");
  let labelNode;
  if (target !== null) {
    target.id = id;
    labelNode = el("label", { for: id, textContent: label });
  } else {
    // A group of controls (a list editor, a set of chips) is named as a group.
    labelNode = el("span", { className: "label", id, textContent: label });
    control.setAttribute("role", "group");
    control.setAttribute("aria-labelledby", id);
  }
  return el(
    "div",
    { className: "row" },
    el(
      "div",
      { className: "row-label" },
      el("div", { className: "row-name" }, labelNode, opts.help !== undefined ? info(opts.help, label) : null),
      opts.hint !== undefined ? el("span", { className: "note", textContent: opts.hint }) : null,
    ),
    el("div", { className: "row-control" }, control),
  );
}

// A setting that is on or off: its name on the left, its switch on the right. opts: help (text behind an (i)),
// note (a slanted line under the name: what happens while it is off).
function check(box, label, opts = {}) {
  const id = asSwitch(box);
  return el(
    "div",
    { className: "row" },
    el(
      "div",
      { className: "row-label" },
      el("div", { className: "row-name" }, el("label", { for: id, textContent: label }), opts.help !== undefined ? info(opts.help, label) : null),
      opts.note !== undefined ? el("span", { className: "note", textContent: opts.note }) : null,
    ),
    el("div", { className: "row-control" }, box),
  );
}

// An optional setting with settings of its own: what it does on the left, its switch over its settings on the
// right. text: what it does and what applies while it is off, as text and nodes.
function optionRow(box, label, text, fields) {
  const id = asSwitch(box);
  return el(
    "div",
    { className: "row" },
    el("div", { className: "row-label" }, el("label", { for: id, textContent: label }), el("p", { className: "note option-text" }, text)),
    el("div", { className: "option-controls" }, box, switched(box, el("div", { className: "option-body" }, fields))),
  );
}

// A checkbox that narrows a list.
function filterCheck(box, label, help) {
  return el(
    "div",
    { className: "check-row" },
    el("label", { className: "check-field" }, box, el("span", { textContent: label })),
    info(help, label),
  );
}

// A section of a settings page, drawn as a band of water: the deeper the blue, the more optional. opts: depth
// (0 what the thing needs, 1 everyday choices, 2 an optional feature), intro (what it is for), note (a word at the
// right of its head), restart (its settings apply on a restart), actions (buttons in its head).
function panel(title, opts, ...body) {
  // The legend of the tints: every band below the white ones says how deep it lies.
  const notes = [["", "shallow", "deeper"][opts.depth]];
  if (opts.note !== undefined) notes.push(opts.note);
  if (opts.depth === 2) notes.push("optional");
  const depthNote = notes.filter((n) => n !== "").join(" · ");
  const restart = opts.restart === true ? el("span", { className: "restart-note", textContent: "Applies on restart." }) : null;
  return el(
    "section",
    { className: "card", "data-depth": opts.depth, "data-restart": opts.restart === true ? "" : null },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: title }),
      el(
        "div",
        { className: "head-actions" },
        depthNote !== "" ? el("span", { className: "depth-note", textContent: depthNote }) : null,
        opts.actions !== undefined ? opts.actions : null,
      ),
    ),
    opts.intro !== undefined || restart !== null
      ? el("p", { className: "card-intro" }, opts.intro !== undefined ? `${opts.intro} ` : null, restart)
      : null,
    el("div", { className: "card-body" }, body),
  );
}

// Settings most people never touch: the deepest band, closed until asked for.
function advanced(...body) {
  return el(
    "details",
    { className: "card advanced", "data-depth": 3 },
    el("summary", { className: "card-head" }, el("h2", { textContent: "Advanced" }), el("span", { className: "depth-note", textContent: "deepest · rarely touched" })),
    el("div", { className: "card-body" }, body),
  );
}

// A part of a form that applies only while its switch is on. Off, it keeps its place: dimmed and out of reach, so
// the page still says what switching it on would bring.
function switched(box, body) {
  const sync = () => {
    body.inert = !box.checked;
    body.classList.toggle("is-off", !box.checked);
  };
  box.addEventListener("change", sync);
  sync();
  return body;
}

// The head of a page: its name, its state, and what it is in one slanted paragraph. intro, badges and actions may
// be null.
function pageHead(title, intro, badges, actions) {
  return el(
    "div",
    { className: "page-head" },
    el(
      "div",
      { className: "page-title" },
      el("div", { className: "badge-row" }, el("h1", { textContent: title }), badges),
      intro !== null ? el("p", { className: "page-intro", textContent: intro }) : null,
    ),
    actions !== null ? el("div", { className: "head-actions" }, actions) : null,
  );
}

// The side column of a settings page. "Needs you" holds what waits for the admin: it is the only magenta on the
// screen. "State" says how the service and the open page are doing.
async function syncAside() {
  const [st, files, doc] = await Promise.all([api("/api/admin/status"), loadPending(), loadDoctorCount()]);
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
  const needs = [];
  if (files.length > 0) {
    needs.push(el("div", { className: "need" }, el("strong", { textContent: plural(files.length, "change") }), files.length === 1 ? "waits in " : "wait in ", el("a", { href: "#inbox", textContent: "Inbox" }), " for approval."));
  }
  if (doc !== null && doc.counts.by_status.queued > 0) {
    const q = doc.counts.by_status.queued;
    needs.push(el("div", { className: "need" }, el("strong", { textContent: plural(q, "doctor fix") }), q === 1 ? "is queued to apply in " : "are queued to apply in ", el("a", { href: `#doctor/${encodeURIComponent(doc.id)}`, textContent: "Doctor" }), "."));
  }
  const savedAt = sessionStorage.getItem(RESTART_NEEDED_KEY);
  if (st.restart !== null) {
    needs.push(el("div", { className: "need" }, el("strong", { textContent: "Restart scheduled" }), "Pris restarts once no turn is running. ", el("a", { href: "#system", textContent: "System" })));
  } else if (savedAt !== null && Number(savedAt) > st.started_at) {
    needs.push(el("div", { className: "need" }, el("strong", { textContent: "Restart pending" }), "Saved settings apply on restart.", el("div", null, restartWhenIdleButton())));
  }
  const rows = [
    ...pageState,
    ["Running since", timeEl(st.started_at)],
    ["Turns running", String(st.running_turns.length)],
    ["Recent errors", st.recent_errors.length > 0 ? el("a", { href: "#status", textContent: String(st.recent_errors.length) }) : "none"],
  ];
  aside.replaceChildren(el(
    "div",
    { className: "aside-inner" },
    el(
      "section",
      null,
      el("h2", { className: "aside-title needs", textContent: "Needs you" }),
      needs.length > 0 ? el("div", { className: "needs-list" }, needs) : el("p", { className: "need-none", textContent: "Nothing waits for you." }),
    ),
    el(
      "section",
      null,
      el("h2", { className: "aside-title", textContent: "State" }),
      el("dl", { className: "state-list" }, rows.map(([label, value]) => [el("dt", { textContent: label }), el("dd", null, value)])),
    ),
  ));
}

// A channel's rows in the side column's State list.
function channelStateRows(state) {
  const rows = [["Switch", state.configured ? "on" : "off"]];
  if (state.configured) rows.push(["Service", state.state === "up" ? "running" : state.state.replaceAll("_", " ")]);
  if (state.detail !== null) rows.push(["Detail", state.detail]);
  if (state.updated_at !== null) rows.push(["Since", timeEl(state.updated_at)]);
  return rows;
}

function restartWhenIdleButton() {
  const btn = el("button", {
    type: "button",
    className: "btn btn-sm",
    textContent: "Restart when idle",
    onClick: () => runAction(btn, async () => {
      const res = await api("/api/admin/restart", { method: "POST" });
      await syncAside();
      showOk(res.running_turns > 0
        ? `Restart scheduled; waiting for ${res.running_turns} running turn${res.running_turns === 1 ? "" : "s"}.`
        : "Restart scheduled.");
    }),
  });
  return btn;
}

// One form per settings page. A save bar appears once something changed; leaving with unsaved changes asks first.
// save() writes the page; rerender() draws it again from what the server stored. A change inside a panel marked
// data-restart makes the saved notice offer a restart.
function settingsForm(children, save, rerender) {
  let dirty = false;
  let needsRestart = false;
  const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save changes" });
  const bar = el(
    "div",
    { className: "save-bar", hidden: true },
    el("span", { className: "save-bar-text", textContent: "Unsaved changes" }),
    el("button", {
      type: "button",
      className: "btn btn-ghost",
      textContent: "Discard",
      onClick: () => {
        dirty = false;
        rerender().catch(showError);
      },
    }),
    saveBtn,
  );
  const touch = (e) => {
    // The search box of a model picker's list and similar helpers are marked as not part of the settings.
    if (e.target.closest("[data-no-dirty]") !== null) return;
    dirty = true;
    bar.hidden = false;
    if (e.target.closest("[data-restart]") !== null) needsRestart = true;
  };
  const form = el(
    "form",
    {
      className: "stack settings-form",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(saveBtn, async () => {
          await save();
          dirty = false;
          const restart = needsRestart;
          if (restart) sessionStorage.setItem(RESTART_NEEDED_KEY, String(Date.now() / 1000));
          await rerender();
          await syncAside();
          if (restart) showBanner("ok", "Saved. Takes effect after a restart.", restartWhenIdleButton());
          else showOk("Saved.");
        });
      },
      onInput: touch,
      onChange: touch,
      // Buttons that add or remove a row change the settings without an input event.
      onClick: (e) => {
        if (e.target.closest("[data-edits]") !== null) touch(e);
      },
    },
    children,
    bar,
  );
  unsaved = () => dirty;
  registerTeardown(() => { unsaved = null; });
  return form;
}

// A text field that offers every model the gateway lists. Opening it shows all of them, whatever the field holds;
// typing filters the list. A model the gateway does not list can still be typed, and is flagged.
// opts: placeholder, required. With an empty models list (gateway unreachable) it is a plain text field.
function modelPicker(models, value, opts = {}) {
  const listId = `mp-${++uiSeq}`;
  const input = el("input", {
    type: "text",
    className: "inline-input",
    value,
    placeholder: opts.placeholder,
    required: opts.required === true,
    autocomplete: "off",
    spellcheck: "false",
    "data-field-input": true,
  });
  const flag = el("span", { className: "hint picker-flag", hidden: true, textContent: "Not in the gateway's list." });
  const node = el("div", { className: "picker" }, input, flag);
  const syncFlag = () => {
    const v = input.value.trim();
    flag.hidden = models.length === 0 || v === "" || models.includes(v);
  };
  syncFlag();
  if (models.length === 0) return { node, input };

  // A press inside the list (its count line, its padding) leaves the focus in the field, so the list stays open.
  const list = el("div", { className: "picker-list", popover: "manual", id: listId, role: "listbox", "aria-label": "Models", onPointerdown: (e) => e.preventDefault() });
  node.append(list);
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-controls", listId);
  input.setAttribute("aria-expanded", "false");

  let open = false;
  let filter = "";
  let shown = [];
  let active = -1;

  function draw() {
    const terms = filter.toLowerCase().split(/\s+/).filter((t) => t !== "");
    shown = models.filter((m) => terms.every((t) => m.toLowerCase().includes(t)));
    if (active >= shown.length) active = shown.length - 1;
    const current = input.value.trim();
    const nodes = [
      el("div", {
        className: "picker-count",
        textContent: filter === "" ? `${models.length} models from the gateway` : `${shown.length} of ${models.length} models`,
      }),
      ...shown.map((m, i) => el("div", {
        className: i === active ? "picker-opt active" : "picker-opt",
        role: "option",
        id: `${listId}-${i}`,
        "aria-selected": String(m === current),
        textContent: m,
        onClick: () => choose(m),
      })),
    ];
    if (shown.length === 0) nodes.push(el("div", { className: "picker-none", textContent: "No listed model matches. What you typed is kept." }));
    list.replaceChildren(...nodes);
    if (active >= 0) input.setAttribute("aria-activedescendant", `${listId}-${active}`);
    else input.removeAttribute("aria-activedescendant");
  }

  function scrollToActive() {
    if (active < 0) return;
    list.children[active + 1].scrollIntoView({ block: "nearest" });
  }

  const reposition = (e) => {
    if (!list.isConnected) {
      close();
      return;
    }
    if (e.type === "scroll" && list.contains(e.target)) return;
    placePopover(list, input, true);
  };

  function show() {
    if (open) return;
    open = true;
    filter = "";
    active = models.indexOf(input.value.trim());
    draw();
    list.showPopover();
    placePopover(list, input, true);
    scrollToActive();
    input.setAttribute("aria-expanded", "true");
    window.addEventListener("scroll", reposition, true);
    window.addEventListener("resize", reposition);
  }

  function close() {
    if (!open) return;
    open = false;
    window.removeEventListener("scroll", reposition, true);
    window.removeEventListener("resize", reposition);
    if (list.isConnected) list.hidePopover();
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function choose(model) {
    input.value = model;
    syncFlag();
    close();
    // The form hears a change like one typed by hand.
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  input.addEventListener("focus", show);
  input.addEventListener("click", show);
  input.addEventListener("blur", close);
  input.addEventListener("input", () => {
    syncFlag();
    show();
    filter = input.value.trim();
    active = filter === "" ? -1 : 0;
    draw();
    placePopover(list, input, true);
    scrollToActive();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) {
        show();
        return;
      }
      if (shown.length === 0) return;
      const step = e.key === "ArrowDown" ? 1 : -1;
      active = (active + step + shown.length) % shown.length;
      draw();
      scrollToActive();
    } else if (e.key === "Enter" && open) {
      // Enter picks from the list; it saves the page only once the list is closed.
      e.preventDefault();
      if (active >= 0) choose(shown[active]);
      else close();
    } else if (e.key === "Escape" && open) {
      e.preventDefault();
      close();
    }
  });
  return { node, input };
}

function modelListNotice(modelRes) {
  return modelRes.error !== null
    ? el("div", { className: "inline-notice notice-warn", textContent: `The gateway's model list could not be read (${modelRes.error}). Type model ids by hand.` })
    : null;
}

// What a channel does with the models: the roles and efforts of its two agents, and the questions it asks the
// decision model before a turn, and what its turns do not get. Every channel page shows these panels. Returns them and a reader of the
// channel's entry in config.json["channels"].
function channelBehavior(name, roles, notes) {
  const ch = roles.channels[name];
  const roleNames = Object.keys(roles.models);
  const roleSelect = (value) => {
    const s = el("select", null, roleNames.map((r) => el("option", { value: r, textContent: `${r} · ${roles.models[r].model}` })));
    s.value = value;
    return s;
  };
  const effortSelect = (value) => {
    const s = el("select", null, roles.efforts.map((e) => el("option", { value: e, textContent: e })));
    s.value = value;
    return s;
  };
  const threshold = (value) => el("input", { type: "number", step: "0.01", min: "0.01", max: "1", value: String(value) });
  const thresholdHelp = "A probability from 0.01 to 1. Lower: the option triggers more often.";

  const mainRole = roleSelect(ch.main.role);
  const mainEffort = effortSelect(ch.main.effort);
  const subRole = roleSelect(ch.subagent.role);
  const subEffort = effortSelect(ch.subagent.effort);
  const effortHelp = "The second choice is its effort: how much the model reasons before it answers. Higher is slower and costs more. A model that does not accept the chosen effort runs the nearest one above it.";
  // An agent's role and its effort share a row.
  const agentRow = (label, what, role, effort) => {
    role.setAttribute("aria-label", `${label} role`);
    effort.setAttribute("aria-label", `${label} effort`);
    return field(label, el("div", { className: "pair" }, role, effort), { help: `${what} ${effortHelp}` });
  };
  const modelPanel = panel(
    "Model and effort",
    { depth: 1, note: "per channel", intro: `Which model answers here and how hard it thinks. A role is a named model, set in Models. ${notes.model}` },
    el(
      "div",
      { className: "form-grid" },
      agentRow("Main agent", "The agent that reads the message and writes the answer.", mainRole, mainEffort),
      agentRow("Subagent", "The helper the main agent hands side work to, such as long searches. Usually a faster, cheaper role.", subRole, subEffort),
    ),
  );

  // One smart option: a switch, what it does, and its settings while it is on. Without a decision model an option
  // that is off cannot be switched on.
  const options = [];
  const option = (label, on, text, criteria, fields) => {
    const box = el("input", { type: "checkbox", checked: on, disabled: !roles.decision_on && !on });
    options.push(optionRow(box, label, [text, " ", el("a", { href: `#prompts/${criteria}`, textContent: "Edit its criteria" }), "."], fields));
    return box;
  };

  const effortBoxes = roles.efforts.map((e) => {
    const box = el("input", { type: "checkbox", checked: ch.efforts !== null ? ch.efforts.includes(e) : ["low", "medium", "high"].includes(e) });
    return { effort: e, box, node: el("label", { className: "check-field" }, box, el("span", { textContent: e })) };
  });
  const useEfforts = option(
    "Pick the effort for each conversation",
    ch.efforts !== null,
    "The decision model reads the first message of a conversation and picks one of the efforts below; later turns keep it so the prompt cache stays warm. Off: every message runs at the effort set above. An effort set in a chat with /effort still wins.",
    "effort-route",
    [field("Efforts to pick from", el("div", { className: "check-group" }, effortBoxes.map((b) => b.node)), { hint: "Only the ones the turn's model accepts are offered. Pick at least two." })],
  );

  const extraReads = [];
  if (name === "voice") {
    const newProb = threshold(ch.new_probability !== null ? ch.new_probability : 0.5);
    const useNew = option(
      "Start a new conversation when the topic changes",
      ch.new_probability !== null,
      "The decision model judges whether a request continues the last conversation or starts a new one. Off: a request continues the last conversation unless 20 minutes have passed.",
      "session-route",
      [field("Threshold", newProb, { help: thresholdHelp })],
    );
    const opener = openerFields(ch.opener);
    const useOpener = option(
      "Choose the opener by how long the answer will take",
      ch.opener !== null,
      "The decision model estimates the answer time. Quick answers get no opener, medium ones a normal opener, long ones a sentence saying the answer will be announced later. Off: every request gets a normal opener and waits for the time set under Speaking.",
      "voice-duration-route",
      opener.fields,
    );
    const followProb = threshold(ch.follow_up_probability !== null ? ch.follow_up_probability : 0.5);
    const useFollow = option(
      "Reopen the microphone when a late answer expects a reply",
      ch.follow_up_probability !== null,
      "The decision model judges whether a late answer asks for a reply; if so it goes to the follow-up webhook. Off: only a late answer that ends with a question mark does.",
      "voice-follow-up-route",
      [field("Threshold", followProb, { help: thresholdHelp })],
    );
    extraReads.push(() => ({
      new_probability: useNew.checked ? Number(newProb.value) : null,
      opener: useOpener.checked ? opener.read() : null,
      follow_up_probability: useFollow.checked ? Number(followProb.value) : null,
    }));
  }
  if (name === "reflect") {
    const closeProb = threshold(ch.close_topic_probability !== null ? ch.close_topic_probability : 0.8);
    const useClose = option(
      "Offer only finished Telegram topics for closing",
      ch.close_topic_probability !== null,
      "Reflection closes Telegram topics that are done. The decision model scores each open topic, and only those at the threshold or above are offered to it. Off: every open topic is offered. Only matters with Telegram topics on.",
      "topic-close-route",
      [field("Threshold", closeProb, { help: thresholdHelp })],
    );
    extraReads.push(() => ({ close_topic_probability: useClose.checked ? Number(closeProb.value) : null }));
  }

  const smartPanel = panel(
    "Smart options",
    { depth: 2, intro: "Each one asks the decision model a question before a turn starts. With an option off, the fixed rule named in its text applies." },
    roles.decision_on
      ? null
      : el("p", { className: "inline-notice notice-warn" }, "These need a decision model. ", el("a", { href: "#models", textContent: "Set one up in Models" }), "."),
    options,
  );

  const nameLines = (names) => el("textarea", { rows: 6, spellcheck: false, value: names.join("\n") });
  const readLines = (area) => area.value.split("\n").map((line) => line.trim()).filter((line) => line !== "");
  const hideTools = nameLines(ch.hide_tools);
  const hideSkills = nameLines(ch.hide_skills);
  const onDemand = el("input", { type: "checkbox", checked: ch.tools_on_demand });
  const pins = Object.entries(name in roles.pinned_tools ? roles.pinned_tools[name] : {});
  const pinList = pins.length === 0
    ? el("p", { className: "muted", textContent: "No tool is pinned yet. They are chosen after nightly reflection." })
    : el("ul", null, pins.map(([tool, why]) => el("li", null, el("code", { textContent: tool }), ` ${why}`)));
  const requestPanel = panel(
    "Request size",
    { depth: 2, intro: "What this channel's turns do not get. Everything they get is sent with each request, used or not: hide what is never used here to make it faster and cheaper." },
    check(onDemand, "Load MCP tools on demand", { help: "On: a conversation starts with the names of the MCP tools and the full text of the pinned ones only; any other is loaded when it is needed, which takes one more step. After nightly reflection its model chooses what to pin from how often each tool was used here, what it costs and how much the extra step would hurt. Applies to new conversations.", note: "Off: every tool is in the prompt in full." }),
    switched(onDemand, el("div", null, el("p", { textContent: "Pinned now:" }), pinList)),
    el(
      "div",
      { className: "form-grid" },
      field("Hidden tools", hideTools, { help: "One name per line, as the model sees it, such as Workflow or mcp__server__tool. Empty: every tool." }),
      field("Hidden skills", hideSkills, { help: "One name per line. Hiding any also drops the skills bundled with the CLI. Empty: every skill." }),
    ),
  );

  const read = () => {
    const out = {
      hide_tools: readLines(hideTools),
      hide_skills: readLines(hideSkills),
      tools_on_demand: onDemand.checked,
      main: { role: mainRole.value, effort: mainEffort.value },
      subagent: { role: subRole.value, effort: subEffort.value },
      efforts: useEfforts.checked ? effortBoxes.filter((b) => b.box.checked).map((b) => b.effort) : null,
    };
    for (const readExtra of extraReads) Object.assign(out, readExtra());
    return out;
  };
  return { panels: [modelPanel, smartPanel, requestPanel], read };
}

// The voice opener option: the openers by estimated answer time. Returns its fields and a reader of its value.
function openerFields(op) {
  const secondsInput = (value) => el("input", { type: "number", step: "1", min: "1", value: String(value) });
  const opSilent = secondsInput(op !== null ? op.silent_below_seconds : 10);
  const opWait = secondsInput(op !== null ? op.wait_up_to_seconds : 30);
  const opDelay = el("input", { type: "text", value: op !== null ? op.delay_message : "[fast] Sorry for the wait, this will probably take {{minutes}} more minutes." });
  // Openers for longer estimates: each covers estimates up to its seconds; the last one covers the rest.
  const longRows = [];
  const longHost = el("div", { className: "opener-rows" });
  const drawLong = () => {
    longHost.replaceChildren(...longRows.map((row, i) => {
      const last = i === longRows.length - 1;
      row.upTo.hidden = last;
      row.unit.hidden = last;
      row.label.textContent = last ? "longer" : "up to";
      row.remove.disabled = longRows.length === 1;
      return row.node;
    }));
  };
  const addLong = (upTo, text) => {
    const row = {
      upTo: el("input", { type: "number", className: "inline-input opener-seconds", step: "1", min: "1", "aria-label": "Seconds", value: upTo === null ? "" : String(upTo) }),
      label: el("span", { className: "muted opener-label" }),
      unit: el("span", { className: "muted", textContent: "s" }),
      text: el("input", { type: "text", className: "inline-input", "aria-label": "Opener text", value: text }),
    };
    row.remove = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Remove", "data-edits": true, onClick: () => {
      longRows.splice(longRows.indexOf(row), 1);
      drawLong();
    } });
    row.node = el("div", { className: "opener-row" }, row.label, row.upTo, row.unit, row.text, row.remove);
    longRows.push(row);
  };
  (op !== null ? op.long_openers : [
    { up_to_seconds: 90, text: "[fast] Sure, but this will probably take me a minute or so." },
    { up_to_seconds: 240, text: "[fast] Sure, this will take about three minutes, so hold tight." },
    { up_to_seconds: null, text: "[fast] Sure, this will take a while. I'll tell you when it's done." },
  ]).forEach((o) => addLong(o.up_to_seconds, o.text));
  drawLong();
  const addLongBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Add opener", "data-edits": true, onClick: () => {
    // The new row goes before the last one, which keeps covering every longer estimate.
    const last = longRows.pop();
    addLong(null, "");
    longRows.push(last);
    drawLong();
  } });
  return {
    fields: [
      field("No opener below (seconds)", opSilent, { help: "An answer estimated to take less than this is spoken with no opener in front." }),
      field("Wait for the answer up to (seconds)", opWait, { help: "Up to this estimate a normal opener is spoken and the request waits for the answer. Longer estimates use the sentences below and the answer is announced later." }),
      field("Longer answers: say this, then announce the answer when it is ready", el("div", null, longHost, el("div", { className: "row-add" }, addLongBtn)), { full: true }),
      field("Said when an awaited answer runs late", opDelay, { full: true, help: "Spoken when the wait runs out with no answer yet. {{minutes}} is the model's estimate of the minutes still needed. The answer then goes to the announce webhook." }),
    ],
    read: () => ({
      silent_below_seconds: Number(opSilent.value),
      wait_up_to_seconds: Number(opWait.value),
      long_openers: longRows.map((row, i) => ({
        up_to_seconds: i === longRows.length - 1 ? null : Number(row.upTo.value),
        text: row.text.value.trim(),
      })),
      delay_message: opDelay.value.trim(),
    }),
  };
}

// ============================================================
// Section 2: #status
// ============================================================

async function renderStatus(seq) {
  const data = await api("/api/admin/status");
  if (seq !== renderSeq) return;
  runTeardowns();

  const refreshBtn = el("button", {
    type: "button",
    className: "btn btn-ghost",
    textContent: "Refresh",
    onClick: () => navigate(),
  });
  const restartBtn = data.restart === null
    ? el("button", {
        type: "button",
        className: "btn btn-danger",
        textContent: "Restart when idle",
        onClick: () => {
          if (!confirm("Restart Pris once no turns are running?")) return;
          runAction(restartBtn, async () => {
            const res = await api("/api/admin/restart", { method: "POST" });
            showOk(res.running_turns > 0
              ? `Restart scheduled; waiting for ${res.running_turns} running turn${res.running_turns === 1 ? "" : "s"}.`
              : "Restart scheduled.");
            await renderStatus(seq);
          });
        },
      })
    : null;

  let restartCard = null;
  if (data.restart !== null) {
    const req = data.restart;
    const cancelBtn = req.status === "pending"
      ? el("button", {
          type: "button",
          className: "btn btn-ghost btn-sm",
          textContent: "Cancel restart",
          onClick: () => runAction(cancelBtn, async () => {
            await api("/api/admin/restart", { method: "DELETE" });
            showOk("Restart cancelled.");
            await renderStatus(seq);
          }),
        })
      : null;
    restartCard = el(
      "section",
      { className: "card" },
      el(
        "div",
        { className: "card-head" },
        el("div", { className: "badge-row" }, el("h2", { textContent: "Restart" }), stateBadge(req.status)),
        cancelBtn,
      ),
      el(
        "div",
        { className: "card-body", style: "display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center" },
        el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Requested by:" }), el("strong", { textContent: req.requested_by })),
        el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Requested:" }), timeEl(req.requested_at)),
        el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Continuation:" }), req.has_continuation ? badge("attached", "accent") : badge("none", "muted")),
        req.conversation_id !== null
          ? el(
              "div",
              { className: "badge-row" },
              el("span", { className: "muted", textContent: "Conversation:" }),
              req.source !== null ? badge(req.source, "muted") : null,
              el("a", { href: `#history/${encodeURIComponent(req.conversation_id)}`, className: "mono", textContent: req.conversation_id.slice(0, 12) }),
            )
          : null,
      ),
    );
  }

  // Channels table
  const channelRows = Object.entries(data.channels).map(([name, ch]) =>
    el(
      "tr",
      null,
      el("td", null, el("a", { href: `#${CHANNEL_PAGES.find((p) => p.name === name).route}`, textContent: CHANNEL_PAGES.find((p) => p.name === name).title })),
      el("td", null, stateBadge(ch.state)),
      el("td", null, ch.configured ? "Yes" : el("span", { className: "muted", textContent: "No" })),
      el("td", null, ch.detail !== null ? el("span", { className: "mono", textContent: ch.detail }) : el("span", { className: "muted", textContent: "—" })),
      el("td", null, timeEl(ch.updated_at)),
    ),
  );
  const channelsCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Channels" })),
    el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "admin-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { textContent: "Channel" }),
            el("th", { textContent: "State" }),
            el("th", { textContent: "On" }),
            el("th", { textContent: "Detail" }),
            el("th", { textContent: "Updated" }),
          ),
        ),
        el("tbody", null, channelRows),
      ),
    ),
  );

  // Chat overrides (read-only)
  const overrideRows = data.chat_overrides.map((o) =>
    el(
      "tr",
      null,
      el("td", { className: "mono", textContent: o.chat_key }),
      el("td", { className: "mono", textContent: o.model !== null ? o.model : "default" }),
      el("td", { className: "mono", textContent: o.effort !== null ? o.effort : "default" }),
      el("td", null, timeEl(o.updated_at)),
    ),
  );
  const overridesCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Chat overrides" })),
    overrideRows.length === 0
      ? el("div", { className: "card-body muted", textContent: "No per-chat /model or /effort overrides." })
      : el(
          "div",
          { className: "table-wrap" },
          el(
            "table",
            { className: "admin-table" },
            el("thead", null, el("tr", null, el("th", { textContent: "Chat" }), el("th", { textContent: "Model" }), el("th", { textContent: "Effort" }), el("th", { textContent: "Updated" }))),
            el("tbody", null, overrideRows),
          ),
        ),
  );

  // MCP servers table
  const mcpRows = data.mcp_servers.map((srv) => {
    const flags = [];
    // null: the built-in pris server, which everybody gets.
    if (srv.subagent) flags.push(badge("subagent", "muted"));
    return el(
      "tr",
      null,
      el("td", { className: "mono", textContent: srv.name }),
      el("td", { className: "mono muted", textContent: srv.type }),
      el("td", null, flags.length > 0 ? el("div", { className: "badge-row" }, flags) : el("span", { className: "muted", textContent: "—" })),
      el("td", null, stateBadge(srv.state)),
      el("td", null, srv.error !== null ? el("span", { className: "mono", style: "color:var(--err-ink)", textContent: srv.error }) : el("span", { className: "muted", textContent: "—" })),
      el("td", null, timeEl(srv.checked_at)),
    );
  });
  const mcpCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "MCP servers" })),
    el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "admin-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { textContent: "Server" }),
            el("th", { textContent: "Type" }),
            el("th", { textContent: "Flags" }),
            el("th", { textContent: "State" }),
            el("th", { textContent: "Error" }),
            el("th", { textContent: "Checked" }),
          ),
        ),
        el("tbody", null, mcpRows),
      ),
    ),
  );

  // Running turns
  const elapsedCells = [];
  let turnsContent;
  if (data.running_turns.length === 0) {
    turnsContent = el("div", { className: "empty-state", textContent: "No turns running." });
  } else {
    const rows = data.running_turns.map((turn) => {
      const elapsedCell = el("td", { className: "mono", textContent: fmtElapsed(Date.now() - turn.started_at * 1000) });
      elapsedCells.push({ cell: elapsedCell, startedAt: turn.started_at });
      let tasksCellContent;
      if (turn.active_tasks.length === 0) {
        tasksCellContent = el("span", { className: "muted", textContent: "—" });
      } else {
        tasksCellContent = el(
          "div",
          { className: "task-list" },
          turn.active_tasks.map((t) => {
            const tElapsed = el("span", { className: "mono muted", textContent: fmtElapsed(Date.now() - t.started_at * 1000) });
            elapsedCells.push({ cell: tElapsed, startedAt: t.started_at });
            // A workflow is known by its name, with its agents counted on a line of their own: its
            // description and newest "tool" are the agent it started last.
            const workflow = t.workflow_name !== null;
            const desc = workflow ? t.workflow_name : t.description;
            const stopTask = t.stoppable ? el("button", {
              type: "button",
              className: "btn btn-danger btn-sm",
              textContent: "Stop",
              title: "Stop this task; the turn goes on",
              onClick: () => runAction(stopTask, async () => {
                await api(`/api/admin/turns/${encodeURIComponent(turn.conversation_id)}/tasks/${encodeURIComponent(t.id)}/stop`, { method: "POST" });
                showOk(`Stopped ${desc}.`);
                await renderStatus(seq);
              }),
            }) : null;
            return el(
              "div",
              { className: workflow ? "task-item task-workflow" : "task-item" },
              badge(taskKindLabel(t.kind), taskKindVariant(t.kind)),
              el("span", { className: "task-desc", title: desc, textContent: desc }),
              t.last_tool !== null && !workflow ? badge(t.last_tool, "muted") : null,
              tElapsed,
              stopTask,
              workflow ? el("span", { className: "task-counts", textContent: workflowCounts(t.agents) }) : null,
            );
          }),
        );
      }
      const stopBtn = el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        textContent: turn.interrupting ? "Force stop" : "Stop",
        onClick: () => runAction(stopBtn, async () => {
          await api(`/api/admin/turns/${encodeURIComponent(turn.conversation_id)}/stop`, { method: "POST" });
          showOk(turn.interrupting
            ? `Force stop requested for ${turn.conversation_id.slice(0, 8)}.`
            : `Stop requested for ${turn.conversation_id.slice(0, 8)}.`);
          await renderStatus(seq);
        }),
      });
      return el(
        "tr",
        null,
        el("td", null, el("a", { href: `#history/${encodeURIComponent(turn.conversation_id)}`, className: "mono", textContent: turn.conversation_id.slice(0, 12) })),
        el("td", null, badge(turn.source, "muted")),
        el("td", { textContent: turn.user_name }),
        el("td", { className: "mono", textContent: `${turn.model} · ${turn.effort}` }),
        el("td", null, tasksCellContent),
        elapsedCell,
        el("td", { className: "actions" }, stopBtn),
      );
    });
    turnsContent = el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "admin-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { textContent: "Conversation" }),
            el("th", { textContent: "Channel" }),
            el("th", { textContent: "User" }),
            el("th", { textContent: "Model / Effort" }),
            el("th", { textContent: "Active tasks" }),
            el("th", { textContent: "Elapsed" }),
            el("th", { className: "actions", textContent: "Action" }),
          ),
        ),
        el("tbody", null, rows),
      ),
    );
  }

  const turnsCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: `Running turns (${data.running_turns.length})` }),
    ),
    turnsContent,
  );

  // Pending questions
  let questionsContent;
  if (data.pending_questions.length === 0) {
    questionsContent = el("div", { className: "empty-state", textContent: "No pending questions." });
  } else {
    const qRows = data.pending_questions.map((q) => {
      const waitCell = el("td", { className: "mono", textContent: fmtElapsed(Date.now() - q.created_at * 1000) });
      elapsedCells.push({ cell: waitCell, startedAt: q.created_at });
      const cancelBtn = el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        textContent: "Cancel",
        onClick: () => runAction(cancelBtn, async () => {
          await api(`/api/admin/questions/${encodeURIComponent(q.id)}/cancel`, { method: "POST" });
          showOk(`Cancelled question ${q.id}.`);
          await renderStatus(seq);
        }),
      });
      return el(
        "tr",
        null,
        el("td", null, el("a", { href: `#history/${encodeURIComponent(q.conversation_id)}`, className: "mono", textContent: q.conversation_id.slice(0, 12) })),
        el(
          "td",
          null,
          el("div", { className: "q-text", textContent: q.question }),
          q.options !== null && q.options.length > 0
            ? el("div", { className: "badge-row q-options" }, q.options.map((opt) => badge(opt.label, "muted")), q.multi ? badge("multi", "accent") : null)
            : null,
        ),
        waitCell,
        el("td", { className: "actions" }, cancelBtn),
      );
    });
    questionsContent = el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "admin-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { textContent: "Conversation" }),
            el("th", { textContent: "Question" }),
            el("th", { textContent: "Waiting" }),
            el("th", { className: "actions", textContent: "Action" }),
          ),
        ),
        el("tbody", null, qRows),
      ),
    );
  }

  const questionsCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: `Pending questions (${data.pending_questions.length})` }),
    ),
    questionsContent,
  );


  if (elapsedCells.length > 0) {
    const timer = setInterval(() => {
      for (const item of elapsedCells) {
        item.cell.textContent = fmtElapsed(Date.now() - item.startedAt * 1000);
      }
    }, 1000);
    registerTeardown(() => clearInterval(timer));
  }

  // Recent errors
  let errContent;
  if (data.recent_errors.length === 0) {
    errContent = el("div", { className: "empty-state", textContent: "No recent errors." });
  } else {
    errContent = el(
      "div",
      { className: "card-body err-list" },
      data.recent_errors.map((rec) =>
        el(
          "div",
          { className: "err-item" },
          el(
            "div",
            { className: "err-item-head" },
            badge(rec.level, "err"),
            el("span", { className: "mono", textContent: fmtTime(rec.ts) }),
            el("span", { className: "mono", textContent: rec.logger }),
          ),
          el("pre", { textContent: rec.message }),
        ),
      ),
    );
  }
  const errorsCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: `Recent errors (${data.recent_errors.length})` }),
      el("a", { href: "#logs", className: "btn btn-ghost btn-sm", textContent: "Open live logs" }),
    ),
    errContent,
  );

  // Sections with nothing in them are named on one line instead of taking a panel each.
  const nothing = [];
  if (data.running_turns.length === 0) nothing.push("no turns running");
  if (data.pending_questions.length === 0) nothing.push("no pending questions");
  if (data.recent_errors.length === 0) nothing.push("no recent errors");
  if (overrideRows.length === 0) nothing.push("no per-chat model or effort overrides");
  const quietText = nothing.join(", ");
  const quiet = nothing.length === 0
    ? null
    : el("div", { className: "quiet-line", textContent: `${quietText.charAt(0).toUpperCase()}${quietText.slice(1)}.` });

  const pageSub = el(
    "div",
    { className: "page-sub" },
    `Process started ${fmtTime(data.started_at)} (${fmtRelative(data.started_at)})`,
    data.running_commit !== null ? " · commit " : null,
    data.running_commit !== null
      ? el("span", { className: "mono", title: data.running_commit, textContent: data.running_commit.slice(0, 7) })
      : null,
  );

  view.replaceChildren(
    el(
      "div",
      { className: "page-head" },
      el("div", { className: "page-title" }, el("h1", { textContent: "Status" }), pageSub),
      el("div", { className: "head-actions" }, restartBtn, refreshBtn),
    ),
    el(
      "div",
      { className: "stack" },
      restartCard,
      quiet,
      data.running_turns.length > 0 ? turnsCard : null,
      data.pending_questions.length > 0 ? questionsCard : null,
      data.recent_errors.length > 0 ? errorsCard : null,
      el("div", { className: "grid-2" }, channelsCard, mcpCard),
      overrideRows.length > 0 ? overridesCard : null,
    ),
  );
}

// ============================================================
// Section 3: setup pages (#setup, #models, #integrations, #system)
// ============================================================

// The channel pages: route -> name in config.json["channels"] and in the status view.
// nav: false for channels configured on another channel's page (no sidebar dot of their own).
const CHANNEL_PAGES = [
  { route: "web", name: "web", title: "Web", nav: true },
  { route: "telegram", name: "telegram", title: "Telegram", nav: true },
  { route: "voice", name: "voice", title: "Voice", nav: true },
  { route: "webhooks", name: "webhook", title: "Webhooks", nav: true },
  { route: "schedule", name: "cron", title: "Schedule", nav: true },
  { route: "reflection", name: "reflect", title: "Reflection", nav: true },
  { route: "reflection", name: "skill-eval", title: "Skill evals", nav: false },
];

// The dot next to each channel in the sidebar: lit while the channel is switched on.
async function syncChannelDots() {
  const st = await api("/api/admin/status");
  for (const page of CHANNEL_PAGES.filter((p) => p.nav)) {
    const dot = nav.querySelector(`a[data-route="${page.route}"] .nav-dot`);
    const state = st.channels[page.name];
    // Green is for a channel that is running; one that is switched on and is not shows amber.
    dot.classList.toggle("on", state.configured && state.state === "up");
    dot.classList.toggle("warn", state.configured && state.state !== "up");
    dot.title = !state.configured ? "Off" : state.state === "up" ? "Running" : `On, ${state.state.replaceAll("_", " ")}`;
  }
}

function channelStateBadges(state) {
  let chip;
  if (!state.configured) chip = badge("off", "muted");
  else if (state.state === "up") chip = badge("running", "ok");
  else chip = badge(`on, ${state.state.replaceAll("_", " ")}`, state.state === "down" ? "err" : "warn");
  return [chip, state.detail !== null ? el("span", { className: "mono muted state-detail", textContent: state.detail }) : null];
}

// ---------- #setup: what is set up, what is missing, what is optional ----------

async function renderOverview(seq) {
  const [cfg, roles, modelRes, usersData, promptData, st] = await Promise.all([
    api("/api/admin/config"),
    api("/api/admin/roles"),
    fetchModelsOptional(),
    api("/api/admin/users"),
    api("/api/admin/prompts"),
    api("/api/admin/status"),
  ]);
  if (seq !== renderSeq) return;

  // state: "ok" (done), "todo" (needed and missing), "on" / "off" (optional).
  const row = (state, title, text, href, linkLabel) => el(
    "li",
    { className: `check-item check-${state}` },
    el("span", { className: "check-mark", "aria-hidden": "true" }),
    el(
      "div",
      { className: "check-main" },
      el("div", { className: "badge-row" }, el("strong", { textContent: title }), badge({ ok: "ready", todo: "to do", on: "on", off: "off" }[state], { ok: "ok", todo: "warn", on: "ok", off: "muted" }[state])),
      el("div", { className: "check-text", textContent: text }),
    ),
    el("a", { className: "btn btn-ghost btn-sm", href, textContent: linkLabel }),
  );

  const unlisted = modelRes.error === null
    ? roles.required_roles.filter((r) => !modelRes.models.includes(roles.models[r].model))
    : [];
  const adminsWithTelegram = usersData.users.filter((u) => u.is_admin && u.telegram_id !== null);
  const soul = promptData.persona.find((p) => p.name === "SOUL.md");
  const required = [
    modelRes.error === null
      ? row("ok", "Model gateway", `Reachable, ${modelRes.models.length} models listed.`, "#models", "Models")
      : row("todo", "Model gateway", `Its model list could not be read: ${modelRes.error}. Check the URL and key.`, "#models", "Models"),
    unlisted.length === 0
      ? row("ok", "Models", roles.required_roles.map((r) => `${r}: ${roles.models[r].model}`).join(" · "), "#models", "Models")
      : row("todo", "Models", `The gateway does not list the model of: ${unlisted.join(", ")}. Pick one it serves.`, "#models", "Models"),
    cfg.telegram.enabled
      ? row("ok", "Telegram bot", "On. Browsers are linked to accounts through it, and admins get notices there.", "#telegram", "Telegram")
      : row("todo", "Telegram bot", "Off. Without it no new browser can be linked to an account, admins get no notices, and scheduled jobs cannot deliver.", "#telegram", "Telegram"),
    adminsWithTelegram.length > 0
      ? row("ok", "Admin account", `${adminsWithTelegram.map((u) => u.name).join(", ")} can sign in and gets the admin notices.`, "#users", "Users")
      : row("todo", "Admin account", "No admin has a Telegram id, so nobody receives notices. Add the id to an admin.", "#users", "Users"),
    soul.exists
      ? row("ok", "Persona", "SOUL.md is written. IDENTITY.md and MEMORY.md complete who Pris is and what it remembers.", "#persona", "Persona")
      : row("todo", "Persona", "SOUL.md is missing. It says how Pris behaves, and every turn needs it.", "#persona", "Persona"),
  ];

  const optional = (on, title, text, href, linkLabel) => row(on ? "on" : "off", title, text, href, linkLabel);
  const mcpCount = Object.keys(cfg.mcp_servers).length;
  const optionals = [
    optional(cfg.decision.enabled, "Decision model", "A fast classifier that lets channels pick the effort for each conversation, close finished topics and judge voice requests. Without it every channel follows fixed rules.", "#models", "Models"),
    optional(st.channels.voice.configured, "Voice", "An endpoint for a voice assistant, so Pris can be spoken to and answer aloud.", "#voice", "Voice"),
    optional(cfg.speech.enabled, "Speech", "Transcribes voice notes and audio files, and lets Pris send spoken replies.", "#integrations", "Integrations"),
    optional(st.channels.webhook.configured, "Webhooks", "Lets other systems start a Pris turn over HTTP.", "#webhooks", "Webhooks"),
    optional(st.channels.cron.configured, "Schedule", "Jobs that run a prompt on a schedule and deliver the answer to Telegram.", "#schedule", "Schedule"),
    optional(st.channels.reflect.configured, "Reflection", "Once a night Pris reads the day's conversations and updates its memory, profiles and skills.", "#reflection", "Reflection"),
    optional(mcpCount > 0, "MCP servers", mcpCount > 0 ? `${mcpCount} connected: tools from your own systems that every turn can call.` : "Tool servers that connect Pris to your own systems.", "#integrations", "Integrations"),
    optional(cfg.browser.enabled, "Remote browser", "A link to watch and steer the browser Pris drives.", "#integrations", "Integrations"),
  ];

  const todo = required.filter((r) => r.classList.contains("check-todo")).length;
  view.replaceChildren(
    pageHead(
      "Setup overview",
      todo === 0
        ? "Everything Pris needs is in place. The optional parts below add abilities; each works on its own."
        : `${todo} required ${todo === 1 ? "step is" : "steps are"} left before Pris works end to end.`,
      null,
      null,
    ),
    el(
      "div",
      { className: "stack" },
      el("section", { className: "card" }, el("div", { className: "card-head" }, el("h2", { textContent: "Required" })), el("ul", { className: "check-list" }, required)),
      el("section", { className: "card", "data-depth": 2 }, el("div", { className: "card-head" }, el("h2", { textContent: "Optional" })), el("ul", { className: "check-list" }, optionals)),
    ),
  );
}

// ---------- #models: the gateway, the roles, the decision model ----------

async function renderModels(seq) {
  const [roles, modelRes, cfg] = await Promise.all([api("/api/admin/roles"), fetchModelsOptional(), api("/api/admin/config")]);
  if (seq !== renderSeq) return;
  // A save re-renders this page under the same seq: end the previous render's sign-in poll loop.
  runTeardowns();
  const rerender = () => renderModels(seq);

  // --- gateway
  const llmUrl = el("input", { type: "url", required: true, value: cfg.llm.base_url });
  const llmKey = el("input", { type: "text", className: "mono", required: true, value: cfg.llm.api_key });
  const gatewayPanel = panel(
    "Model gateway",
    { depth: 0, intro: "The API that serves every model Pris uses. Its model list fills the pickers below." },
    el(
      "div",
      { className: "form-grid" },
      field("Base URL", llmUrl, { help: "An Anthropic-compatible endpoint. Its /v1/models list names the models and the efforts each one accepts." }),
      field("API key", llmKey, { hint: `Leave ${SECRET_MASK} to keep the current key.` }),
    ),
    modelRes.error === null
      ? el("p", { className: "inline-notice notice-ok", textContent: `Reachable: ${modelRes.models.length} models listed.` })
      : modelListNotice(modelRes),
  );

  // --- roles
  // A role a channel uses cannot be removed here; switch the channel to another role first.
  const usedBy = {};
  for (const [channel, ch] of Object.entries(roles.channels)) {
    for (const role of [ch.main.role, ch.subagent.role]) {
      if (!(role in usedBy)) usedBy[role] = new Set();
      usedBy[role].add(CHANNEL_PAGES.find((p) => p.name === channel).title);
    }
  }
  const rows = [];
  const rowsHost = el("div", { className: "role-rows" });
  const drawRows = () => rowsHost.replaceChildren(...rows.map((r) => r.node));
  const addRow = (name, role) => {
    const required = roles.required_roles.includes(name);
    const used = name in usedBy;
    const nameInput = el("input", { type: "text", className: "inline-input", required: true, readOnly: required, value: name, placeholder: "e.g. background", "aria-label": "Role name" });
    const picker = modelPicker(modelRes.models, role.model, { required: true, placeholder: "model id" });
    picker.input.setAttribute("aria-label", "Model");
    const sampling = el("input", {
      type: "text",
      className: "inline-input mono",
      "aria-label": "Sampling (JSON)",
      placeholder: '{"temperature": 0.7, "top_p": 0.9}',
      value: role.sampling !== null ? JSON.stringify(role.sampling) : "",
    });
    const samplingRow = el("div", { className: "role-sampling", hidden: role.sampling === null }, el("span", { className: "muted", textContent: "Sampling" }), sampling);
    const row = { name: nameInput, model: picker.input, sampling };
    const samplingBtn = el("button", {
      type: "button",
      className: "btn btn-ghost btn-sm",
      textContent: "Sampling",
      "aria-expanded": String(role.sampling !== null),
      onClick: () => {
        samplingRow.hidden = !samplingRow.hidden;
        samplingBtn.setAttribute("aria-expanded", String(!samplingRow.hidden));
        if (!samplingRow.hidden) sampling.focus();
      },
    });
    const removeBtn = el("button", {
      type: "button",
      className: "btn btn-ghost btn-sm",
      textContent: "Remove",
      "data-edits": true,
      disabled: required || used,
      title: required ? "Every config sets this role." : used ? "A channel uses this role. Switch the channel to another role first." : "",
      onClick: () => {
        rows.splice(rows.indexOf(row), 1);
        drawRows();
      },
    });
    row.node = el(
      "div",
      { className: "role-row" },
      nameInput,
      picker.node,
      el("span", { className: "role-used muted", textContent: used ? [...usedBy[name]].join(", ") : "not used yet" }),
      el("div", { className: "role-actions" }, samplingBtn, removeBtn),
      samplingRow,
    );
    rows.push(row);
  };
  for (const [name, role] of Object.entries(roles.models)) addRow(name, role);
  drawRows();
  const rolesPanel = panel(
    "Roles",
    { depth: 0, 
      intro: `A role is a name for a model. Channels pick roles, so swapping a model here changes it everywhere the role is used. ${roles.required_roles.join(" and ")} always exist; add others, such as abliterated, as you need them.`,
      actions: el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: "Add role",
        "data-edits": true,
        onClick: () => {
          addRow("", { model: "", sampling: null });
          drawRows();
          rows[rows.length - 1].name.focus();
        },
      }),
    },
    el(
      "div",
      { className: "role-row role-head muted" },
      el("span", { textContent: "Role" }),
      el("span", { textContent: "Model" }),
      el("span", { className: "role-used" }, "Used by"),
      el("span", { className: "role-actions role-actions-head" }, el("span", { textContent: "Sampling" }), info("Sampling is optional JSON (temperature, top_p, top_k and similar) sent with every request of a turn whose main agent runs on the role. Leave it empty for the model's defaults. Claude models refuse a temperature other than 1 while thinking is on.", "Sampling")),
    ),
    rowsHost,
  );

  // --- decision model: how to reach it. Each channel page says whether and how it uses it.
  const decOn = cfg.decision.enabled;
  // decision.refresh is null for an access token that does not expire.
  const decRefresh = decOn ? cfg.decision.refresh : null;
  const decEnabled = el("input", { type: "checkbox", checked: decOn });
  const decUrl = el("input", { type: "url", value: decOn ? cfg.decision.url : "" });
  const decModel = modelPicker(modelRes.models, decOn ? cfg.decision.model : "", { placeholder: "decision model id" });
  const decToken = el("input", { type: "text", className: "mono", value: decOn ? cfg.decision.access_token : "" });
  const decRefEnabled = el("input", { type: "checkbox", checked: decRefresh !== null });
  const decRefUrl = el("input", { type: "url", value: decRefresh !== null ? decRefresh.url : "" });
  const decRefDevice = el("input", { type: "url", value: decRefresh !== null ? decRefresh.device_url : "" });
  const decRefClient = el("input", { type: "text", className: "mono", value: decRefresh !== null ? decRefresh.client_id : "" });
  const decRefToken = el("input", { type: "text", className: "mono", value: decRefresh !== null ? decRefresh.refresh_token : "" });
  const decRefExpires = el("input", { type: "text", className: "mono", placeholder: "2026-01-31T12:00:00Z", value: decRefresh !== null ? decRefresh.expires_at : "" });

  // A new device sign-in replaces both tokens, for a login that was revoked or a first setup.
  const signInStatus = el("div", { className: "muted sign-in-status" });
  const signInBtn = el("button", { type: "button", className: "btn", textContent: "Sign in again" });
  let signInCancelled = false;
  let signInTimer = null;
  let signInWake = null;
  registerTeardown(() => {
    signInCancelled = true;
    if (signInTimer !== null) clearTimeout(signInTimer);
    if (signInWake !== null) signInWake();
  });
  signInBtn.addEventListener("click", () => runAction(signInBtn, async () => {
    const login = await api("/api/admin/decision/login", { method: "POST" });
    if (signInCancelled || seq !== renderSeq) return;
    signInStatus.replaceChildren(
      el("span", { textContent: "Approve this sign-in, code " }),
      el("strong", { className: "mono", textContent: login.user_code }),
      el("span", { textContent: ": " }),
      el("a", { href: login.url, target: "_blank", rel: "noopener noreferrer", textContent: login.url }),
    );
    const deadline = Date.now() + login.expires_in * 1000;
    let intervalMs = login.interval * 1000;
    while (Date.now() < deadline && !signInCancelled && seq === renderSeq) {
      await new Promise((resolve) => {
        signInWake = resolve;
        signInTimer = setTimeout(() => { signInTimer = null; signInWake = null; resolve(); }, intervalMs);
      });
      if (signInCancelled || seq !== renderSeq) return;
      const poll = await api(`/api/admin/decision/login/${login.id}/poll`, { method: "POST" });
      if (signInCancelled || seq !== renderSeq) return;
      if (poll.approved) {
        await renderModels(seq);
        showOk("Decision model signed in.");
        return;
      }
      if (poll.slow_down) intervalMs += 5000;
    }
    if (!signInCancelled && seq === renderSeq) {
      signInStatus.textContent = "The sign-in expired before it was approved.";
    }
  }));

  const decRefFields = [
    field("Token URL", decRefUrl, { full: true, help: "Where a new access token is requested with the refresh token." }),
    field("Device sign-in URL", decRefDevice, { full: true, help: "Where Sign in again starts a new login when the stored one was revoked." }),
    field("Client ID", decRefClient),
    field("Refresh token", decRefToken, { help: "Replaced on every refresh. Never reuse an old one: the provider then revokes the whole login." }),
    field("Access token expires", decRefExpires, { full: true, hint: "ISO 8601 with offset." }),
    // Sign-in needs stored refresh settings, so it shows once they are saved.
    decRefresh !== null ? el("div", { className: "field" }, el("div", null, signInBtn), signInStatus) : null,
  ];
  const decFields = switched(decEnabled, el(
    "div",
    null,
    el(
      "div",
      { className: "form-grid" },
      field("Decision URL", decUrl, { full: true, help: "A System One decision endpoint: it answers with the probability of each option, not with text." }),
      field("Model", decModel.node, { help: "The picker lists every model of the gateway; only decision models work here." }),
      field("Access token", decToken, { hint: `Leave ${SECRET_MASK} to keep the current token.` }),
    ),
    optionRow(
      decRefEnabled,
      "Refresh the access token before it expires",
      ["For a token that expires: Pris replaces it a few minutes before the end. Off: the token is used as it is until you change it."],
      decRefFields,
    ),
  ));
  const decisionPanel = panel(
    "Decision model",
    { depth: 2, intro: "Optional. A small, fast classifier that answers pick-one questions before a turn starts: which effort, whether a refusal is likely, whether a voice request starts a new conversation. Each channel page switches its uses on under Smart options. Off: every channel follows fixed rules." },
    check(decEnabled, "Use a decision model"),
    decFields,
  );

  // --- advanced
  const llmEfforts = el("textarea", {
    className: "mono",
    placeholder: '{"glm-5.4": ["low", "high", "max"]}',
    value: Object.keys(cfg.llm.efforts).length === 0 ? "" : JSON.stringify(cfg.llm.efforts, null, 2),
  });
  const advancedPanel = advanced(
    field("Efforts per model (JSON: model id to accepted efforts)", llmEfforts, {
      full: true,
      help: "Only for models whose accepted efforts the gateway does not describe. An entry here wins over the gateway's. A turn runs an effort its model does not accept as the nearest one above, and the decision model only picks among accepted ones.",
    }),
  );

  const form = settingsForm(
    [gatewayPanel, rolesPanel, decisionPanel, advancedPanel],
    async () => {
      const models = {};
      for (const r of rows) {
        const name = r.name.value.trim();
        if (name in models) throw new Error(`Role ${name} is listed twice.`);
        models[name] = {
          model: r.model.value.trim(),
          sampling: r.sampling.value.trim() === "" ? null : JSON.parse(r.sampling.value),
        };
      }
      const decision = decEnabled.checked
        ? {
            enabled: true,
            url: decUrl.value.trim(),
            model: decModel.input.value.trim(),
            access_token: decToken.value.trim(),
            refresh: decRefEnabled.checked
              ? {
                  url: decRefUrl.value.trim(),
                  device_url: decRefDevice.value.trim(),
                  client_id: decRefClient.value.trim(),
                  refresh_token: decRefToken.value.trim(),
                  expires_at: decRefExpires.value.trim(),
                }
              : null,
          }
        : { enabled: false };
      await api("/api/admin/config", {
        method: "PUT",
        body: {
          llm: {
            base_url: llmUrl.value.trim(),
            api_key: llmKey.value,
            efforts: llmEfforts.value.trim() === "" ? {} : JSON.parse(llmEfforts.value),
          },
          models,
          decision,
        },
      });
    },
    rerender,
  );

  view.replaceChildren(
    pageHead("Models", "Which models Pris runs on. Channels choose among the roles set here.", null, null),
    form,
  );
}

// ---------- #integrations: MCP servers, speech, remote browser, .env ----------

async function renderIntegrations(seq) {
  let [cfg, envData] = await Promise.all([api("/api/admin/config"), api("/api/admin/env")]);
  if (seq !== renderSeq) return;
  runTeardowns();
  const rerender = () => renderIntegrations(seq);

  // --- MCP servers: each add, edit and remove saves on its own.
  const mcpFormHost = el("div");
  const mcpListHost = el("div");

  function rawMcpMap() {
    const out = {};
    for (const [name, entry] of Object.entries(cfg.mcp_servers)) {
      out[name] = { ...entry.spec };
    }
    return out;
  }

  function openMcpForm(editName) {
    const isEdit = editName !== null;
    const spec = isEdit ? cfg.mcp_servers[editName].spec : {};
    // Transport is stdio when command is present, otherwise explicit spec.type (http/sse).
    const initialTransport = !isEdit ? "stdio" : ("command" in spec ? "stdio" : spec.type);

    const nameInput = el("input", { type: "text", required: true, disabled: isEdit, value: isEdit ? editName : "", placeholder: "my-server" });
    const transports = ["stdio", "http", "sse"];
    if (!transports.includes(initialTransport)) transports.push(initialTransport);
    const transportSelect = el("select", null, transports.map((t) => el("option", { value: t, textContent: t })));
    transportSelect.value = initialTransport;

    const cmdInput = el("input", { type: "text", className: "mono", value: "command" in spec ? spec.command : "" });
    const argsInput = el("textarea", {
      className: "mono",
      placeholder: "One argument per line",
      value: Array.isArray(spec.args) ? spec.args.join("\n") : "",
    });
    const envEditor = createKvEditor(spec.env !== undefined && spec.env !== null ? spec.env : {}, {
      keyPlaceholder: "ENV_KEY",
      valuePlaceholder: "Value",
      addLabel: "Add env var",
    });
    const urlInput = el("input", { type: "url", className: "mono", value: "url" in spec ? spec.url : "" });
    const headersEditor = createKvEditor(spec.headers !== undefined && spec.headers !== null ? spec.headers : {}, {
      keyPlaceholder: "Header",
      valuePlaceholder: "Value",
      addLabel: "Add header",
    });
    // subagent defaults to true when omitted (matching pris/core/agent.py and pris/core/status.py).
    const subagentCheck = el("input", { type: "checkbox", checked: spec.subagent !== false });
    const privateCheck = el("input", { type: "checkbox", checked: spec.private === true });
    const openWhen = el("input", { type: "text", value: "open_when" in spec ? spec.open_when : "", placeholder: "3D printing work: slicing, print settings." });

    const stdioBox = el(
      "div",
      { className: "form-grid full" },
      field("Command", cmdInput, { full: true, help: "The program Pris starts for every turn and talks to over its standard input and output." }),
      field("Arguments (one per line)", argsInput, { full: true }),
      field("Environment variables", envEditor, { full: true }),
    );
    const remoteBox = el(
      "div",
      { className: "form-grid full" },
      field("URL", urlInput, { full: true }),
      field("Headers", headersEditor, { full: true }),
    );
    function syncTransport() {
      const isStdio = transportSelect.value === "stdio";
      stdioBox.hidden = !isStdio;
      remoteBox.hidden = isStdio;
      urlInput.disabled = isStdio;
    }
    transportSelect.addEventListener("change", syncTransport);
    syncTransport();

    const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: isEdit ? "Save server" : "Add server" });
    const form = el(
      "form",
      {
        className: "subsection",
        onSubmit: (e) => {
          e.preventDefault();
          runAction(saveBtn, async () => {
            const srvName = isEdit ? editName : nameInput.value.trim();
            if (srvName === "" || srvName === "pris") throw new Error("Invalid MCP server name.");
            const nextSpec = {};
            if (isEdit) {
              const managed = new Set(["command", "args", "env", "type", "url", "headers", "subagent", "private", "open_when"]);
              for (const [k, v] of Object.entries(spec)) {
                if (!managed.has(k)) nextSpec[k] = v;
              }
            }
            if (transportSelect.value === "stdio") {
              const cmd = cmdInput.value.trim();
              if (cmd === "") throw new Error("Command is required for stdio server.");
              nextSpec.command = cmd;
              const args = argsInput.value.split("\n").map((s) => s.trim()).filter((s) => s !== "");
              if (args.length > 0) nextSpec.args = args;
              const envMap = envEditor.readMap();
              if (Object.keys(envMap).length > 0) nextSpec.env = envMap;
            } else {
              const u = urlInput.value.trim();
              if (u === "") throw new Error("URL is required for remote server.");
              nextSpec.type = transportSelect.value;
              nextSpec.url = u;
              const hdrMap = headersEditor.readMap();
              if (Object.keys(hdrMap).length > 0) nextSpec.headers = hdrMap;
            }
            nextSpec.subagent = subagentCheck.checked;
            nextSpec.private = privateCheck.checked;
            if (openWhen.value.trim() !== "") nextSpec.open_when = openWhen.value.trim();

            const map = rawMcpMap();
            map[srvName] = nextSpec;
            cfg = await api("/api/admin/config", { method: "PUT", body: { mcp_servers: map } });
            showOk(`Saved MCP server "${srvName}".`);
            mcpFormHost.replaceChildren();
            drawMcpTable();
          });
        },
      },
      el("h3", { className: "subsection-title", textContent: isEdit ? `Edit MCP server: ${editName}` : "Add MCP server" }),
      el(
        "div",
        { className: "form-grid" },
        field("Name", nameInput, { help: "Tools appear to the model as mcp__<name>__<tool>." }),
        field("Transport", transportSelect, { help: "stdio: a local program Pris starts. http or sse: a server reached by URL." }),
        stdioBox,
        remoteBox,
        field("Open only for", openWhen, { full: true, help: "For a server with many tools that is rarely used. The prompt then holds this one sentence instead of its tools; when the work matches it, the model opens the server and gets all of them, for the rest of the conversation. The server is not contacted before. Blank: always attached." }),
        check(subagentCheck, "Available to the subagent", { help: "Off: only the main agent can call this server's tools." }),
        check(privateCheck, "Private", { help: "Only for admins, in the web chat and in their private Telegram chat. Never by voice, in groups, in scheduled jobs or for anybody else." }),
      ),
      el(
        "div",
        { className: "head-actions form-actions" },
        el("button", { type: "button", className: "btn btn-ghost", textContent: "Cancel", onClick: () => mcpFormHost.replaceChildren() }),
        saveBtn,
      ),
    );
    mcpFormHost.replaceChildren(form);
    (isEdit ? transportSelect : nameInput).focus();
  }

  function drawMcpTable() {
    const entries = Object.entries(cfg.mcp_servers);
    if (entries.length === 0) {
      mcpListHost.replaceChildren(el("div", { className: "empty-state", textContent: "No MCP server yet. Add one to give Pris tools from your own systems: a home automation hub, a calendar, anything that speaks MCP." }));
      return;
    }
    const rows = entries.map(([name, entry]) => {
      const spec = entry.spec;
      const transport = "command" in spec ? "stdio" : ("type" in spec ? spec.type : "unknown");
      const endpoint = "command" in spec ? spec.command : ("url" in spec ? spec.url : "—");
      const delBtn = el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        textContent: "Remove",
        onClick: () => {
          if (!confirm(`Remove MCP server "${name}"?`)) return;
          runAction(delBtn, async () => {
            const map = rawMcpMap();
            delete map[name];
            cfg = await api("/api/admin/config", { method: "PUT", body: { mcp_servers: map } });
            showOk(`Removed MCP server "${name}".`);
            mcpFormHost.replaceChildren();
            drawMcpTable();
          });
        },
      });
      return el(
        "tr",
        null,
        el("td", { className: "mono", textContent: name }),
        el("td", { className: "mono muted", textContent: transport }),
        el("td", { className: "mono cell-clip", title: endpoint, textContent: endpoint }),
        el("td", null, (spec.subagent !== false ? "Main and subagent" : "Main only") + (spec.private === true ? ", private" : "")),
        el(
          "td",
          null,
          el(
            "div",
            { className: "badge-row" },
            stateBadge(entry.state),
            entry.error !== null ? el("span", { className: "mono cell-error", textContent: entry.error }) : null,
          ),
        ),
        el(
          "td",
          { className: "actions" },
          el(
            "div",
            { className: "actions-inner" },
            el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Edit", onClick: () => openMcpForm(name) }),
            delBtn,
          ),
        ),
      );
    });
    mcpListHost.replaceChildren(
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "admin-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { textContent: "Name" }),
              el("th", { textContent: "Type" }),
              el("th", { textContent: "Command / URL" }),
              el("th", { textContent: "Used by" }),
              el("th", { textContent: "State" }),
              el("th", { className: "actions", textContent: "Actions" }),
            ),
          ),
          el("tbody", null, rows),
        ),
      ),
    );
  }

  const mcpCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: "MCP servers" }),
      el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Add server", onClick: () => openMcpForm(null) }),
    ),
    el("p", { className: "card-intro", textContent: "External tool servers. Every turn can call their tools, which is how Pris reaches your own systems. Each change here is saved at once." }),
    mcpListHost,
    el("div", { className: "card-body" }, mcpFormHost),
  );
  drawMcpTable();

  // --- speech
  const speechOn = cfg.speech.enabled;
  const spEnabled = el("input", { type: "checkbox", checked: speechOn });
  const spGroqKey = el("input", { type: "text", className: "mono", value: speechOn && cfg.speech.groq_api_key !== null ? cfg.speech.groq_api_key : "" });
  const spGroqModel = el("input", { type: "text", value: speechOn && cfg.speech.groq_stt_model !== null ? cfg.speech.groq_stt_model : "" });
  const spLang = el("input", { type: "text", value: speechOn && cfg.speech.stt_language !== null ? cfg.speech.stt_language : "", placeholder: "Auto-detect when blank" });
  const spElKey = el("input", { type: "text", className: "mono", value: speechOn && cfg.speech.elevenlabs_api_key !== null ? cfg.speech.elevenlabs_api_key : "" });
  const spElVoice = el("input", { type: "text", className: "mono", value: speechOn && cfg.speech.elevenlabs_voice_id !== null ? cfg.speech.elevenlabs_voice_id : "" });
  const spElModel = el("input", { type: "text", value: speechOn && cfg.speech.elevenlabs_model_id !== null ? cfg.speech.elevenlabs_model_id : "" });
  const speechPanel = panel(
    "Speech",
    { depth: 2, intro: "Optional. Turns audio into text and text into audio: voice notes and audio files are transcribed with Groq, and Pris can send spoken replies with ElevenLabs. Either half works without the other. Off: audio messages are not transcribed and Pris cannot speak." },
    check(spEnabled, "Use speech services"),
    switched(spEnabled, el(
      "div",
      null,
      el("h3", { className: "subsection-title", textContent: "Speech to text (Groq)" }),
      el(
        "div",
        { className: "form-grid" },
        field("API key", spGroqKey, { hint: "Blank: nothing is transcribed." }),
        field("Model", spGroqModel, { hint: "For example whisper-large-v3-turbo." }),
        field("Spoken language", spLang, { help: "A language code such as pt or en, to help transcription. Blank: detected per recording." }),
      ),
      el(
        "div",
        { className: "subsection" },
        el("h3", { className: "subsection-title", textContent: "Text to speech (ElevenLabs)" }),
        el(
          "div",
          { className: "form-grid" },
          field("API key", spElKey, { hint: "Blank: no spoken replies." }),
          field("Voice ID", spElVoice, { help: "The id of the ElevenLabs voice Pris speaks with." }),
          field("Model ID", spElModel, { hint: "For example eleven_v3." }),
        ),
      ),
    )),
  );

  // --- remote browser
  const brOn = cfg.browser.enabled;
  const brEnabled = el("input", { type: "checkbox", checked: brOn });
  const brUrl = el("input", { type: "url", value: brOn ? cfg.browser.novnc_url : "" });
  const brPass = el("input", { type: "text", className: "mono", value: brOn && cfg.browser.vnc_password !== null ? cfg.browser.vnc_password : "" });
  const browserPanel = panel(
    "Remote browser",
    { depth: 2, intro: "Optional. A link to the screen of the browser Pris drives, shown in the chat header and in this sidebar, so you can watch or take over (log in, solve a captcha). Off: the link is hidden; the browser itself is not affected." },
    check(brEnabled, "Show the remote browser link"),
    switched(brEnabled, el(
      "div",
      { className: "form-grid" },
      field("noVNC URL", brUrl, { full: true, help: "The address of the noVNC page that shows the browser. It opens in its own tab." }),
      field("VNC password", brPass, { full: true, hint: "Blank: the view asks for none." }),
    )),
  );

  const form = settingsForm(
    [speechPanel, browserPanel],
    async () => {
      await api("/api/admin/config", {
        method: "PUT",
        body: {
          speech: spEnabled.checked
            ? {
                enabled: true,
                groq_api_key: trimOrNull(spGroqKey.value),
                groq_stt_model: trimOrNull(spGroqModel.value),
                stt_language: trimOrNull(spLang.value),
                elevenlabs_api_key: trimOrNull(spElKey.value),
                elevenlabs_voice_id: trimOrNull(spElVoice.value),
                elevenlabs_model_id: trimOrNull(spElModel.value),
              }
            : { enabled: false },
          browser: brEnabled.checked
            ? { enabled: true, novnc_url: brUrl.value.trim(), vnc_password: trimOrNull(brPass.value) }
            : { enabled: false },
        },
      });
      await syncMe();
    },
    rerender,
  );

  // --- .env variables: each row saves on its own.
  const envTableHost = el("div");
  const newEnvKey = el("input", { type: "text", className: "mono", required: true, placeholder: "VAR_NAME" });
  const newEnvVal = el("input", { type: "password", className: "mono", required: true, placeholder: "Value" });
  const addEnvBtn = el("button", { type: "submit", className: "btn btn-primary btn-sm", textContent: "Add variable" });

  function drawEnvTable() {
    if (envData.entries.length === 0) {
      envTableHost.replaceChildren(el("div", { className: "empty-state", textContent: "No variable yet. Add the keys your scripts and skills read from the environment." }));
      return;
    }
    const rows = envData.entries.map((entry) => {
      const valInput = el("input", { type: "password", className: "inline-input mono", value: entry.value, "aria-label": `Value for ${entry.key}` });
      const saveBtn = el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: "Update",
        onClick: () => runAction(saveBtn, async () => {
          await api(`/api/admin/env/${encodeURIComponent(entry.key)}`, { method: "PUT", body: { value: valInput.value } });
          envData = await api("/api/admin/env");
          showOk(`Updated ${entry.key}.`);
          drawEnvTable();
        }),
      });
      const delBtn = el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        textContent: "Delete",
        onClick: () => {
          if (!confirm(`Delete .env variable "${entry.key}"?`)) return;
          runAction(delBtn, async () => {
            await api(`/api/admin/env/${encodeURIComponent(entry.key)}`, { method: "DELETE" });
            envData = await api("/api/admin/env");
            showOk(`Deleted ${entry.key}.`);
            drawEnvTable();
          });
        },
      });
      return el(
        "tr",
        null,
        el("td", { className: "mono", textContent: entry.key }),
        el("td", null, valInput),
        el("td", { className: "muted mono", textContent: `${entry.length} chars` }),
        el("td", { className: "actions" }, el("div", { className: "actions-inner" }, saveBtn, delBtn)),
      );
    });
    envTableHost.replaceChildren(
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "admin-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { textContent: "Key" }),
              el("th", { textContent: "Value (masked)" }),
              el("th", { textContent: "Length" }),
              el("th", { className: "actions", textContent: "Actions" }),
            ),
          ),
          el("tbody", null, rows),
        ),
      ),
    );
  }

  const addEnvForm = el(
    "form",
    {
      className: "card-body form-grid env-add",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(addEnvBtn, async () => {
          const k = newEnvKey.value.trim();
          await api(`/api/admin/env/${encodeURIComponent(k)}`, { method: "PUT", body: { value: newEnvVal.value } });
          newEnvKey.value = "";
          newEnvVal.value = "";
          envData = await api("/api/admin/env");
          showOk(`Saved ${k} in .env.`);
          drawEnvTable();
        });
      },
    },
    field("New key", newEnvKey),
    field("Value", newEnvVal),
    el("div", { className: "field" }, addEnvBtn),
  );
  const envCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: ".env variables" })),
    el("p", { className: "card-intro" }, "Secrets and settings for the shell Pris runs commands in. Scripts, skills and MCP servers read them from the environment, and their values are removed from logs and transcripts. ", el("span", { className: "restart-note", textContent: "Applies on restart." })),
    envTableHost,
    addEnvForm,
  );
  drawEnvTable();

  view.replaceChildren(
    pageHead("Integrations", "What Pris is connected to besides the model: tools, speech, the remote browser and the secrets its scripts use.", null, null),
    el("div", { className: "stack" }, mcpCard, form, envCard),
  );
}

// ---------- #system: time, sessions, restart ----------

async function renderSystem(seq) {
  const [cfg, st, roles] = await Promise.all([api("/api/admin/config"), api("/api/admin/status"), api("/api/admin/roles")]);
  if (seq !== renderSeq) return;
  runTeardowns();
  const rerender = () => renderSystem(seq);

  const tzInput = el("input", { type: "text", required: true, value: cfg.timezone });
  const resetHour = el("input", { type: "number", min: "0", max: "23", required: true, value: String(cfg.session_reset.at_hour) });
  const resetIdle = el("input", { type: "number", min: "1", required: true, value: String(cfg.session_reset.idle_minutes) });
  const titles = cfg.titles;
  const titlesOn = el("input", { type: "checkbox", checked: titles !== null });
  const titleRole = el("select", { "aria-label": "Title role" }, Object.keys(roles.models).map((r) => el("option", { value: r, textContent: `${r} · ${roles.models[r].model}` })));
  // fast is a required role (config.REQUIRED_ROLES).
  titleRole.value = titles !== null ? titles.role : "fast";
  const keepOn = el("input", { type: "checkbox", checked: titles !== null && titles.keep_probability !== null, disabled: !roles.decision_on && (titles === null || titles.keep_probability === null) });
  const keepProb = el("input", { type: "number", step: "0.01", min: "0.01", max: "1", value: String(titles !== null && titles.keep_probability !== null ? titles.keep_probability : 0.6) });
  const deepOn = el("input", { type: "checkbox", checked: cfg.deep_search !== null });
  const deepRole = el("select", { "aria-label": "Deep search role" }, Object.keys(roles.models).map((r) => el("option", { value: r, textContent: `${r} · ${roles.models[r].model}` })));
  deepRole.value = cfg.deep_search !== null ? cfg.deep_search.role : "fast";
  const form = settingsForm(
    [
      panel(
        "Time",
        { depth: 0, intro: "The time zone that schedules, the nightly reflection and the daily session reset run in." },
        el("div", { className: "form-grid" }, field("Time zone", tzInput, { hint: "An IANA name, for example America/Sao_Paulo." })),
      ),
      panel(
        "Sessions",
        { depth: 1, intro: "A session is one stretch of conversation the model remembers. A chat starts a fresh session after it sat idle, and once a day. Telegram topics keep one session each and are never reset; older sessions stay searchable." },
        el(
          "div",
          { className: "form-grid" },
          field("New session after idle (minutes)", resetIdle, { help: "A message sent after this many minutes without one starts a new session." }),
          field("Daily reset hour (0 to 23)", resetHour, { help: "The first message after this hour starts a new session, even in a busy chat." }),
        ),
      ),
      panel(
        "Conversation titles",
        { depth: 2, intro: "Names conversations in the web rail and the history. Telegram topics, scheduled jobs, webhooks and voice keep the name they start with." },
        optionRow(
          titlesOn,
          "Let a model name conversations",
          "The role below writes a short title from the first message, and looks again at the 3rd, 9th, 27th message and so on, keeping the title while it fits. Off: a conversation is titled by its first message. Conversations started while it is off are never renamed.",
          [
            field("Role", titleRole, { help: "A fast, cheap role is enough." }),
            optionRow(
              keepOn,
              "Ask the decision model before renaming",
              ["The decision model judges whether the title still fits; only a title it rejects is written again. Off: the role reads every due title and keeps it if it still fits. ", el("a", { href: "#prompts/title-route", textContent: "Edit its criteria" }), roles.decision_on ? "." : ". Needs a decision model, set in Models."],
              [field("Threshold", keepProb, { help: "Keeps the title at this KEEP probability or above, from 0.01 to 1." })],
            ),
          ],
        ),
      ),
      panel(
        "Deep search",
        { depth: 2, intro: "Finds a conversation in the web rail from a description of it; off, the rail searches titles and message text only." },
        optionRow(
          deepOn,
          "Let a model find conversations",
          "Adds Deep search under the results of the rail's search. Each use is one call that sends the role below the description and, for the person's 400 newest conversations, the title, channel, first message and last three messages. Off: no model is asked.",
          [field("Role", deepRole, { help: "A fast role is enough, if its context holds a long list." })],
        ),
      ),
    ],
    async () => {
      await api("/api/admin/config", {
        method: "PUT",
        body: {
          timezone: tzInput.value.trim(),
          session_reset: { at_hour: Number(resetHour.value), idle_minutes: Number(resetIdle.value) },
          titles: titlesOn.checked ? { role: titleRole.value, keep_probability: keepOn.checked ? Number(keepProb.value) : null } : null,
          deep_search: deepOn.checked ? { role: deepRole.value } : null,
        },
      });
    },
    rerender,
  );

  const cancelBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    textContent: "Cancel restart",
    onClick: () => runAction(cancelBtn, async () => {
      await api("/api/admin/restart", { method: "DELETE" });
      await renderSystem(seq);
      showOk("Restart cancelled.");
    }),
  });
  const restartBtn = el("button", {
    type: "button",
    className: "btn btn-danger",
    textContent: "Restart when idle",
    onClick: () => {
      if (!confirm("Restart Pris once no turns are running?")) return;
      runAction(restartBtn, async () => {
        const res = await api("/api/admin/restart", { method: "POST" });
        await renderSystem(seq);
        showOk(res.running_turns > 0
          ? `Restart scheduled; waiting for ${res.running_turns} running turn${res.running_turns === 1 ? "" : "s"}.`
          : "Restart scheduled.");
      });
    },
  });
  const restartCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Restart" })),
    el("p", { className: "card-intro", textContent: "Settings marked \"applies on restart\" take effect here. Pris waits until no turn is running, restarts, and goes back to the previous version by itself if the new one does not come up healthy." }),
    el(
      "div",
      { className: "card-body restart-body" },
      el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Running since" }), timeEl(st.started_at)),
      // null when the process was not started by the supervisor, which records the commit it runs.
      st.running_commit !== null
        ? el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Version" }), el("span", { className: "mono", textContent: st.running_commit.slice(0, 7) }))
        : null,
      st.restart !== null
        ? el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Restart" }), stateBadge(st.restart.status), st.restart.status === "pending" ? cancelBtn : null)
        : restartBtn,
    ),
  );

  view.replaceChildren(
    pageHead("System", "Settings of the whole service, and its restart.", null, null),
    el("div", { className: "stack" }, form, restartCard),
  );
}

// ============================================================
// Section 4: channel pages (#web, #telegram, #voice, #webhooks, #reflection; #schedule is with its jobs)
// ============================================================

async function loadChannelPage() {
  const [cfg, roles, st] = await Promise.all([api("/api/admin/config"), api("/api/admin/roles"), api("/api/admin/status")]);
  return { cfg, roles, st };
}

// Saves a channel page in one write: the channel's section of config.json and its entry in "channels".
async function saveChannelPage(patch) {
  await api("/api/admin/config", { method: "PUT", body: patch });
  await syncChannelDots();
}

async function renderWebChannel(seq) {
  const { cfg, roles, st } = await loadChannelPage();
  if (seq !== renderSeq) return;
  runTeardowns();
  pageState = channelStateRows(st.channels.web);

  const webHost = el("input", { type: "text", required: true, value: cfg.web.host });
  const webPort = el("input", { type: "number", required: true, value: String(cfg.web.port) });
  const webUrl = el("input", { type: "url", placeholder: "https://pris.example.com", value: cfg.web.url !== null ? cfg.web.url : "" });
  const webTitle = el("input", { type: "text", required: true, value: cfg.web.title });
  const webExamples = el("textarea", { placeholder: "One starter prompt per line", value: cfg.web.examples.join("\n") });
  const webNotifications = el("input", { type: "checkbox", checked: cfg.web.notifications });
  const webSuggestions = el("input", { type: "checkbox", checked: cfg.web.suggestions });
  const behavior = channelBehavior("web", roles, { model: "In a chat, /model and /effort override the main agent for that chat." });

  const form = settingsForm(
    [
      panel(
        "Connection",
        { depth: 0, restart: true, intro: "Where the chat and this admin panel are served." },
        el(
          "div",
          { className: "form-grid" },
          field("Host", webHost, { help: "The address to listen on. 127.0.0.1: this machine only, for use behind a reverse proxy. 0.0.0.0: every network interface." }),
          field("Port", webPort),
          field("Public URL", webUrl, { full: true, help: "The address people open the chat at. Telegram answers and notices use it to link to the inbox and to this panel. Blank: they name the page instead of linking it." }),
        ),
      ),
      panel(
        "Chat page",
        { depth: 1, intro: "What a visitor sees before the first message, and in the empty message field after an answer." },
        el(
          "div",
          { className: "form-grid" },
          field("Title", webTitle),
          field("Starter prompts", webExamples, { full: true, hint: "One per line. Shown as suggestions in an empty chat." }),
        ),
        check(webSuggestions, "Suggested messages", {
          help: "After an answer, the empty message field shows what the person may want to say next. Tab or Use writes it in the field; nothing is sent by itself.",
          note: "Each one is a short extra request on the chat's model, which reuses the conversation's prompt cache.",
        }),
      ),
      ...behavior.panels,
      panel(
        "Notifications",
        { depth: 2, intro: "A push to a phone or computer when a conversation waits for an answer or a turn finishes. Each person turns it on per device, from the chat." },
        check(webNotifications, "Web push notifications", {
          help: "Sent for a conversation that is not on screen anywhere and is not one of a Telegram chat. Cron jobs, reflection and evals send only what they ask. The devices turned on are listed on each account's page under Users.",
          note: "Off: nothing is sent and the chat offers no switch. Devices keep their choice for when it is on again.",
        }),
      ),
    ],
    () => saveChannelPage({
      web: {
        host: webHost.value.trim(),
        port: Number(webPort.value),
        title: webTitle.value.trim(),
        examples: webExamples.value.split("\n").map((s) => s.trim()).filter((s) => s !== ""),
        url: trimOrNull(webUrl.value),
        notifications: webNotifications.checked,
        suggestions: webSuggestions.checked,
      },
      channels: { web: behavior.read() },
    }),
    () => renderWebChannel(seq),
  );

  view.replaceChildren(
    pageHead(
      "Web",
      "The chat in the browser, and this admin panel. It cannot be switched off from here: you are using it. A browser chats only after it is linked to an account through the Telegram bot.",
      channelStateBadges(st.channels.web),
      el("a", { className: "btn btn-ghost", href: "/", textContent: "Open chat" }),
    ),
    form,
  );
}

async function renderTelegramChannel(seq) {
  const { cfg, roles, st } = await loadChannelPage();
  if (seq !== renderSeq) return;
  runTeardowns();
  pageState = channelStateRows(st.channels.telegram);

  const on = cfg.telegram.enabled;
  const enabled = el("input", { type: "checkbox", checked: on });
  const token = el("input", { type: "text", className: "mono", value: on ? cfg.telegram.bot_token : "", placeholder: "123456:ABC..." });
  const home = el("input", { type: "text", className: "mono", value: on ? cfg.telegram.home_channel : "", placeholder: "<chat id> or <chat id>:<topic id>" });
  const topics = el("input", { type: "checkbox", checked: on ? cfg.telegram.topics : true });
  const behavior = channelBehavior("telegram", roles, { model: "In a chat, /model and /effort override the main agent for that chat or topic." });

  const form = settingsForm(
    [
      panel(
        "Connection",
        { depth: 0, restart: true, intro: "The bot serves only people whose Telegram id belongs to an account in Users, and ignores everybody else." },
        check(enabled, "Run the Telegram bot", { note: "Off: the bot does not start. No new browser can be linked to an account, admins get no notices, and scheduled jobs cannot deliver." }),
        switched(enabled, el(
          "div",
          null,
            el(
              "div",
              { className: "form-grid" },
              field("Bot token", token, { help: "From @BotFather when you create the bot.", hint: on ? `Leave ${SECRET_MASK} to keep the current token.` : undefined }),
              field("Home chat", home, { help: "Where a scheduled job delivers when it names no chat of its own. A chat id, or a chat id and topic id joined by a colon." }),
              check(topics, "One topic per conversation in private chats", { help: "On: every new conversation with the bot opens its own named topic, and each topic keeps one session for good. Off: a private chat is one stream, and a new session starts after idle time or once a day." }),
            ),
        )),
      ),
      switched(enabled, el(
        "div",
        { className: "stack" },
        ...behavior.panels,
      )),
    ],
    () => saveChannelPage({
      telegram: enabled.checked
        ? { enabled: true, bot_token: token.value, home_channel: home.value.trim(), topics: topics.checked }
        : { enabled: false },
      channels: { telegram: behavior.read() },
    }),
    () => renderTelegramChannel(seq),
  );

  view.replaceChildren(
    pageHead(
      "Telegram",
      "A Telegram bot: private chats, groups and topics. It is also how a browser gets linked to an account, and where admins receive notices.",
      channelStateBadges(st.channels.telegram),
      null,
    ),
    form,
  );
}

// One outgoing webhook of the voice channel: a switch and, while on, its URL, headers and JSON body.
function voiceHook(stored, label, help, bodyHelp) {
  const on = stored !== null;
  const box = el("input", { type: "checkbox", checked: on });
  const url = el("input", { type: "url", value: on ? stored.url : "" });
  const headers = createKvEditor(on ? stored.headers : {}, { keyPlaceholder: "Header name", valuePlaceholder: "Header value", addLabel: "Add header" });
  const body = el("textarea", { className: "mono", value: JSON.stringify(on ? stored.body : { message: "{{message}}" }, null, 2) });
  const node = optionRow(box, label, [help], [
    field("URL", url),
    field("Headers", headers, { hint: `A stored header value shows as ${SECRET_MASK}; leave it to keep it.` }),
    field("Body (JSON)", body, { help: bodyHelp }),
  ]);
  const read = () => {
    if (!box.checked) return null;
    let parsed;
    try {
      parsed = JSON.parse(body.value);
    } catch (err) {
      throw new Error(`${label}: the body must be valid JSON (${err.message}).`);
    }
    return { url: url.value.trim(), headers: headers.readMap(), body: parsed };
  };
  return { node, read };
}

async function renderVoiceChannel(seq) {
  const { cfg, roles, st } = await loadChannelPage();
  if (seq !== renderSeq) return;
  runTeardowns();
  pageState = channelStateRows(st.channels.voice);

  const on = cfg.voice.enabled;
  const enabled = el("input", { type: "checkbox", checked: on });
  const host = el("input", { type: "text", value: on ? cfg.voice.host : "127.0.0.1" });
  const port = el("input", { type: "number", value: on ? String(cfg.voice.port) : "8645" });
  const key = el("input", { type: "text", className: "mono", value: on ? cfg.voice.api_key : "" });
  const adminVoice = el("input", { type: "checkbox", checked: on && cfg.voice.admin });
  const openers = el("textarea", { placeholder: "One opener per line", value: on ? cfg.voice.openers.join("\n") : "" });
  const wait = el("input", { type: "number", step: "any", min: "0", value: on ? String(cfg.voice.wait_seconds) : "12" });
  const merge = el("input", { type: "number", step: "any", min: "0", placeholder: "4", value: on && cfg.voice.merge_seconds !== null ? String(cfg.voice.merge_seconds) : "" });
  const confirmSeconds = el("input", { type: "number", step: "any", min: "0", placeholder: "2", value: on && cfg.voice.confirm_seconds !== null ? String(cfg.voice.confirm_seconds) : "" });
  const messageHelp = "{{message}} is replaced with the text of the late answer.";
  const announce = voiceHook(on ? cfg.voice.announce : null, "Announce a late answer", "Called with the answer once it is ready, so your voice system can speak it.", messageHelp);
  const followUp = voiceHook(on ? cfg.voice.follow_up : null, "Announce and listen for a reply", "Called instead of the one above when the late answer expects a reply, so the satellite can reopen its microphone after speaking.", messageHelp);
  const working = voiceHook(on ? cfg.voice.working : null, "Signal that Pris is still working", "Called when work on a late answer starts and again when it ends, for a light or a sound that shows Pris is busy.", "{{message}} is replaced with on when the work starts and off when it ends.");
  const behavior = channelBehavior("voice", roles, { model: "Voice answers are spoken, so a fast role matters more here than anywhere else." });

  const form = settingsForm(
    [
      panel(
        "Connection",
        { depth: 0, restart: true, intro: "Point your voice assistant at this address. It speaks two protocols: OpenAI style at /v1/chat/completions, and Ollama style at /api/chat, which streams the answer sentence by sentence into speech." },
        check(enabled, "Serve the voice endpoint", { note: "Off: the port is not opened and no voice request is answered." }),
        switched(enabled, el(
          "div",
          null,
            el(
              "div",
              { className: "form-grid" },
              field("Host", host, { help: "The address to listen on. 127.0.0.1: this machine only. 0.0.0.0: every network interface." }),
              field("Port", port),
              field("API key", key, { help: "The bearer key the voice assistant sends. It identifies the device, not a person: with admin on, admin capabilities follow the wake-name rule in the voice prompt.", hint: on ? `Leave ${SECRET_MASK} to keep the current key.` : undefined }),
            ),
        )),
        switched(enabled, check(adminVoice, "Run voice turns as admin", { help: "On: voice turns run as admin, gated in the prompt: cron changes, restart, topic closing, and other accounts' conversations apply only when the utterance starts by addressing Pris. Anybody who speaks can refer to and ask about the admins' conversations.", note: "Off: voice turns run as non-admin: no cron changes, no restart, no topic closing, and only what was said by voice is known." })),
      ),
      switched(enabled, el(
        "div",
        { className: "stack" },
        panel(
          "Speaking",
          { depth: 1, intro: "A request is answered with a short opener at once, so the speaker hears something while Pris works on the answer." },
          el(
            "div",
            { className: "form-grid" },
            field("Openers", openers, { full: true, hint: "One per line; one is picked at random. Tags such as [fast] are passed on to the speech engine." }),
            field("Wait for the answer (seconds)", wait, { help: "How long a request stays open for its answer. An answer that takes longer is a late answer: the request ends and the answer is delivered through the webhooks below." }),
          ),
        ),
        behavior.panels[0],
        panel(
          "Late answers",
          { depth: 2, intro: "An answer that was not ready in time is sent to your voice system when it arrives. Each of these calls an address you choose, for example an automation that speaks a text." },
          announce.node,
          followUp.node,
          working.node,
        ),
        ...behavior.panels.slice(1),
        advanced(
          el(
            "div",
            { className: "form-grid" },
            field("Merge window (seconds)", merge, { help: "A request that arrives while the previous one is unanswered, or within this time of its reply, is taken as the rest of the same sentence: the earlier turn stops and both run as one request.", hint: "Blank: 4." }),
            field("Hold actions for (seconds)", confirmSeconds, { help: "A tool that changes something waits this long, with no newer request, before it runs. This keeps half a sentence from acting. Reading and thinking are not delayed.", hint: "Blank: 2." }),
          ),
        ),
      )),
    ],
    () => saveChannelPage({
      voice: enabled.checked
        ? {
            enabled: true,
            host: host.value.trim(),
            port: Number(port.value),
            api_key: key.value,
            admin: adminVoice.checked,
            wait_seconds: Number(wait.value),
            openers: openers.value.split("\n").map((s) => s.trim()).filter((s) => s !== ""),
            merge_seconds: merge.value === "" ? null : Number(merge.value),
            confirm_seconds: confirmSeconds.value === "" ? null : Number(confirmSeconds.value),
            announce: announce.read(),
            follow_up: followUp.read(),
            working: working.read(),
          }
        : { enabled: false },
      channels: { voice: behavior.read() },
    }),
    () => renderVoiceChannel(seq),
  );

  view.replaceChildren(
    pageHead(
      "Voice",
      "An HTTP endpoint for a voice assistant, such as a smart speaker. Pris answers in sentences made to be spoken, and tells the speaker when an answer will take a while.",
      channelStateBadges(st.channels.voice),
      el("a", { className: "btn btn-ghost", href: "#prompts/voice", textContent: "Voice prompt" }),
    ),
    form,
  );
}

// ---------- #bridge: actions on somebody's own computer ----------

function bridgeBadge(status) {
  const variants = { waiting: "warn", pending: "warn", running: "accent", completed: "ok", failed: "err", denied: "err", expired: "muted", cancelled: "muted" };
  if (!(status in variants)) throw new Error(`unexpected request status: ${status}`);
  return badge(status, variants[status]);
}

function newBridgeToken() {
  return [...crypto.getRandomValues(new Uint8Array(32))].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function renderBridge(seq) {
  const [cfg, state] = await Promise.all([api("/api/admin/config"), api("/api/admin/bridge")]);
  if (seq !== renderSeq) return;
  runTeardowns();
  pageState = state.helpers.map((h) => [h.name, h.online ? "online" : h.last_seen_at === null ? "never connected" : "offline"]);
  const rerender = () => renderBridge(seq);

  const enabled = el("input", { type: "checkbox", checked: cfg.bridge.enabled });
  const helpersHost = el("div", { className: "stack tight" });
  const rows = [];
  function addHelper(name, token) {
    const known = state.helpers.find((h) => h.name === name);
    const nameInput = el("input", { type: "text", className: "mono", value: name, placeholder: "laptop" });
    const tokenInput = el("input", { type: "text", className: "mono", value: token });
    const row = { nameInput, tokenInput };
    const block = el(
      "div",
      { className: "hook-block" },
      known === undefined ? null : el(
        "div",
        { className: "badge-row" },
        known.online ? badge("online", "ok") : badge("offline", "muted"),
        el("span", { className: "muted" }, "Last seen ", timeEl(known.last_seen_at)),
      ),
      el(
        "div",
        { className: "form-grid" },
        field("Name", nameInput, { help: "Names the computer in this list. Letters, digits, - and _." }),
        field("Token", tokenInput, { help: "The helper connects with it. It cannot approve anything.", hint: token === SECRET_MASK ? `Leave ${SECRET_MASK} to keep the current token.` : "Copy it into the helper's configuration before you save: it is not shown again." }),
      ),
      known === undefined || known.actions.length === 0 ? null : el(
        "ul",
        { className: "bridge-actions" },
        known.actions.map((a) => el("li", null, el("code", { textContent: a.name }), ` ${a.title}. Approved by ${a.owner}, asked for by ${a.requesters.join(", ")}.`)),
      ),
      el(
        "div",
        { className: "hook-foot" },
        el("button", {
          type: "button", className: "btn btn-ghost btn-sm", textContent: "New token", "data-edits": true,
          onClick: () => { tokenInput.value = newBridgeToken(); },
        }),
        el("button", {
          type: "button", className: "btn btn-ghost btn-sm", textContent: "Remove", "data-edits": true,
          onClick: () => { block.remove(); rows.splice(rows.indexOf(row), 1); },
        }),
      ),
    );
    rows.push(row);
    helpersHost.append(block);
  }
  for (const [name, spec] of Object.entries(cfg.bridge.helpers)) addHelper(name, spec.token);
  if (rows.length === 0) addHelper("", newBridgeToken());

  const form = settingsForm(
    [
      panel(
        "Computers",
        {
          depth: 0,
          intro: "Each helper connects from its own computer, so that computer opens no port. What it can run and who approves is set there, not here.",
          actions: el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Add computer", "data-edits": true, onClick: () => addHelper("", newBridgeToken()) }),
        },
        check(enabled, "Accept helpers", { note: "Off: no helper can connect and Pris has no such actions." }),
        switched(enabled, helpersHost),
      ),
    ],
    () => api("/api/admin/config", {
      method: "PUT",
      body: {
        bridge: enabled.checked
          ? { enabled: true, helpers: Object.fromEntries(rows.map((r) => [r.nameInput.value.trim(), { token: r.tokenInput.value.trim() }])) }
          : { enabled: false },
      },
    }),
    rerender,
  );

  const history = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Requests" })),
    state.requests.length === 0
      ? el("div", { className: "empty-state", textContent: "Nothing was asked for yet." })
      : el("div", { className: "card-body stack tight" }, state.requests.map((r) => {
          const cancelBtn = el("button", {
            type: "button", className: "btn btn-ghost btn-sm", textContent: "Cancel", hidden: !r.open,
            onClick: () => runAction(cancelBtn, async () => {
              await api(`/api/admin/bridge/requests/${encodeURIComponent(r.id)}/cancel`, { method: "POST" });
              await rerender();
            }),
          });
          return el(
            "div",
            { className: "bridge-request" },
            el(
              "div",
              { className: "badge-row" },
              bridgeBadge(r.status),
              el("a", { href: `#history/${encodeURIComponent(r.conversation_id)}`, className: "mono", textContent: r.action }),
              el("span", { className: "muted" }, `${r.requester} asked ${r.owner}, `, timeEl(r.created_at), r.decided_via !== null ? `, answered by ${r.decided_via}` : ""),
              cancelBtn,
            ),
            el("div", { textContent: r.reason }),
            r.summary !== null ? el("div", { className: "muted", textContent: r.summary }) : null,
          );
        })),
  );

  view.replaceChildren(
    pageHead("Bridge", "Lets Pris run chosen actions on a person's own computer, such as signing in with a login from their password manager. The person confirms every single use in the web chat, with a passkey. Pris gets the result, never the login.", null, null),
    form,
    history,
  );
}

async function renderWebhooksChannel(seq) {
  const [{ cfg, roles, st }, usersData, recent] = await Promise.all([
    loadChannelPage(),
    api("/api/admin/user-names"),
    api("/api/admin/history?source=webhook&limit=5"),
  ]);
  if (seq !== renderSeq) return;
  runTeardowns();
  pageState = channelStateRows(st.channels.webhook);

  const on = cfg.webhook.enabled;
  const enabled = el("input", { type: "checkbox", checked: on });
  const host = el("input", { type: "text", value: on ? cfg.webhook.host : "127.0.0.1" });
  const port = el("input", { type: "number", value: on ? String(cfg.webhook.port) : "8650" });
  const hooksHost = el("div", { className: "stack tight" });
  const hookRows = [];
  const noHooks = el("p", { className: "quiet-line", textContent: "No hook yet. Add one for each system that should be able to start a turn." });
  const syncEmpty = () => { noHooks.hidden = hookRows.length > 0; };
  function addHook(name, hook) {
    const nameInput = el("input", { type: "text", className: "mono", value: name, placeholder: "doorbell" });
    const token = el("input", { type: "text", className: "mono", value: hook.token });
    const userSel = el(
      "select",
      null,
      usersData.users.map((u) => el("option", { value: u.name, textContent: u.name, selected: u.name.toLowerCase() === hook.user.toLowerCase() })),
    );
    const tpl = el("textarea", { className: "mono", value: hook.prompt_template });
    const toTg = el("input", { type: "checkbox", checked: hook.announce_to_telegram });
    const example = el("code", { className: "hook-example mono" });
    const syncExample = () => {
      example.textContent = `curl -X POST http://${host.value.trim()}:${port.value}/hook/${nameInput.value.trim()} -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d '{"event": "..."}'`;
    };
    for (const input of [nameInput, host, port]) input.addEventListener("input", syncExample);
    syncExample();
    const row = { nameInput, token, userSel, tpl, toTg };
    const block = el(
      "div",
      { className: "hook-block" },
      el(
        "div",
        { className: "form-grid" },
        field("Name", nameInput, { help: "Part of the address: POST /hook/<name>. Letters, digits, - and _." }),
        field("Token", token, { help: "The caller sends it as Authorization: Bearer <token>. A wrong token and an unknown name both answer 401.", hint: hook.token === SECRET_MASK ? `Leave ${SECRET_MASK} to keep the current token.` : undefined }),
        field("Runs as", userSel, { help: "The turn runs as this account, with its profile and its rights." }),
        field("Prompt", tpl, { full: true, help: "What Pris is told when the hook is called. {{body}} is replaced with the JSON the caller sent." }),
        check(toTg, "Send the answer to the admins on Telegram", { help: "Off: the answer is only kept in History. Notices about a failed turn go to the admins either way." }),
        el("div", { className: "field full" }, el("span", { className: "label", textContent: "Call it like this" }), example),
      ),
      el("div", { className: "hook-foot" }, el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: "Remove hook",
        "data-edits": true,
        onClick: () => {
          block.remove();
          hookRows.splice(hookRows.indexOf(row), 1);
          syncEmpty();
        },
      })),
    );
    hookRows.push(row);
    hooksHost.append(block);
    syncEmpty();
  }
  if (on) for (const [n, h] of Object.entries(cfg.webhook.hooks)) addHook(n, h);
  syncEmpty();
  const behavior = channelBehavior("webhook", roles, { model: "Every call starts a new conversation on these roles." });

  const form = settingsForm(
    [
      panel(
        "Connection",
        { depth: 0, restart: true, intro: "Hooks are served on a port of their own, apart from the web chat, so it can be opened to other machines without exposing the chat." },
        check(enabled, "Accept webhook calls", { note: "Off: the port is not opened and no hook can be called." }),
        switched(enabled, el(
          "div",
          null,
            el(
              "div",
              { className: "form-grid" },
              field("Host", host, { help: "The address to listen on. 127.0.0.1: this machine only. 0.0.0.0: every network interface." }),
              field("Port", port),
            ),
        )),
      ),
      switched(enabled, el(
        "div",
        { className: "stack" },
        panel(
          "Hooks",
          { depth: 0, 
            intro: "One hook per caller. A call answers at once with the id of the conversation it started; the turn then runs in the background.",
            actions: el("button", {
              type: "button",
              className: "btn btn-ghost btn-sm",
              textContent: "Add hook",
              "data-edits": true,
              onClick: () => addHook("", { token: "", user: usersData.users[0].name, prompt_template: "{{body}}", announce_to_telegram: false }),
            }),
          },
          noHooks,
          hooksHost,
        ),
        ...behavior.panels,
      )),
    ],
    () => {
      let webhook = { enabled: false };
      if (enabled.checked) {
        const hooks = {};
        for (const r of hookRows) {
          hooks[r.nameInput.value.trim()] = {
            token: r.token.value,
            user: r.userSel.value,
            prompt_template: r.tpl.value,
            announce_to_telegram: r.toTg.checked,
          };
        }
        webhook = { enabled: true, host: host.value.trim(), port: Number(port.value), hooks };
      }
      return saveChannelPage({ webhook, channels: { webhook: behavior.read() } });
    },
    () => renderWebhooksChannel(seq),
  );

  const recentCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Recent calls" })),
    recent.conversations.length === 0
      ? el("div", { className: "empty-state", textContent: "No hook has been called yet. Each call shows up here and in History." })
      : el(
          "div",
          { className: "card-body stack tight" },
          recent.conversations.map((c) => el(
            "div",
            { className: "badge-row" },
            el("a", { href: `#history/${encodeURIComponent(c.id)}`, className: "mono", textContent: c.id.slice(0, 12) }),
            el("span", { textContent: c.title !== null ? c.title : "" }),
          )),
        ),
  );

  view.replaceChildren(
    pageHead(
      "Webhooks",
      "Lets other systems start a Pris turn over HTTP. Each hook is an address with its own token: the JSON it receives is placed in the hook's prompt, and Pris runs it as the chosen user. Use it for a doorbell event, a form submission, an alert Pris should react to.",
      channelStateBadges(st.channels.webhook),
      null,
    ),
    el("div", { className: "stack" }, form, recentCard),
  );
}

async function renderReflectionChannel(seq) {
  const [{ cfg, roles, st }, run] = await Promise.all([loadChannelPage(), api("/api/admin/reflection")]);
  if (seq !== renderSeq) return;
  runTeardowns();
  pageState = channelStateRows(st.channels.reflect);

  const enabled = el("input", { type: "checkbox", checked: cfg.reflection.enabled });
  const at = el("input", { type: "time", className: "mono", value: cfg.reflection.at !== null ? cfg.reflection.at : "04:30" });
  const behavior = channelBehavior("reflect", roles, { model: "Reflection reads a whole day at once, so a strong model and a high effort pay off." });
  const evalCap = el("input", { type: "number", min: "0", step: "1", className: "mono", value: String(cfg.reflection.skill_evals) });
  const evalBehavior = channelBehavior("skill-eval", roles, { model: "Eval turns run each test case of a skill twice and grade it once, so a mid model keeps the nightly cost down." });
  const runBtn = el("button", {
    type: "button",
    className: "btn btn-ghost",
    textContent: run.running ? "Reflection is running" : "Run reflection now",
    disabled: run.running,
    onClick: () => runAction(runBtn, async () => {
      await api("/api/admin/reflection/run", { method: "POST" });
      await renderReflectionChannel(seq);
      showOk("Reflection started. Its changes will wait in Inbox.");
    }),
  });

  const form = settingsForm(
    [
      panel(
        "When",
        { depth: 0, restart: true, intro: `Days without a conversation are skipped. Times are in ${cfg.timezone}.` },
        check(enabled, "Reflect every night", { note: "Off: Pris still learns what a turn writes down on its own, but nothing reviews the day." }),
        switched(enabled, el(
          "div",
          null,
            el("div", { className: "form-grid" }, field("Run at", at, { hint: "Pick an hour when nobody is talking to Pris." })),
        )),
      ),
      switched(enabled, el(
        "div",
        { className: "stack" },
        ...behavior.panels,
      )),
      panel(
        "Skill evals",
        { depth: 2, intro: "After reflection, each skill it created or changed that has test cases gets an eval run: every case once with the skill, once without, then graded. Eval turns are contained: no external tools, no .env, no brain changes. Each turn shows in History. 0: no eval runs after reflection; a skill page's Run evals still works." },
        el("div", { className: "form-grid" }, field("Eval runs per night", evalCap, { hint: "Skills over this number are skipped and logged." })),
      ),
      ...evalBehavior.panels,
    ],
    () => saveChannelPage({
      reflection: { enabled: enabled.checked, at: at.value.trim(), skill_evals: Number(evalCap.value) },
      channels: { reflect: behavior.read(), "skill-eval": evalBehavior.read() },
    }),
    () => renderReflectionChannel(seq),
  );

  view.replaceChildren(
    pageHead(
      "Reflection",
      "Once a night Pris reads the day's conversations and updates what it knows: its memory, each person's profile and its own skills. Nothing is committed: every change waits in Inbox for your approval.",
      channelStateBadges(st.channels.reflect),
      [el("a", { className: "btn btn-ghost", href: "#prompts/reflect", textContent: "Reflection prompt" }), runBtn],
    ),
    skillEvalRunsBox(),
    form,
    reflectionEvalsBox(),
  );
}

// Reflection evals: recorded days reflection runs again on a scratch brain, checked for the topics it closes and
// keeps and the skills and files it changes.
function reflectionEvalsBox() {
  const url = "/api/admin/reflection/evals";
  const box = el("div", { className: "skill-evals" }, el("div", { className: "muted", textContent: "Loading reflection evals…" }));
  const convLink = (label, id) => el("a", { href: `#history/${encodeURIComponent(id)}`, textContent: label });
  const list = (label, items) => (items.length === 0 ? null : el("li", null, `${label}: ${items.join(", ")}`));

  function runRow(run, topicNames) {
    const r = run.result;
    const name = (id) => (topicNames[id] !== undefined ? topicNames[id] : id);
    const headline = [
      fmtTime(run.created_at).slice(0, 16),
      run.case_name,
      run.status,
      r !== null ? (r.passed ? "passed" : "failed checks") : null,
      r !== null && r.usage.cost_usd !== null ? fmtCost(r.usage.cost_usd) : null,
    ].filter((x) => x !== null).join(" · ");
    const body = r === null ? [] : [
      el(
        "div",
        null,
        convLink("reflection", r.conversation_id),
        r.grader_conversation_id !== null ? " · " : null,
        r.grader_conversation_id !== null ? convLink("grader", r.grader_conversation_id) : null,
        ` · ${r.model} ${r.effort}`,
      ),
      r.error !== null ? el("div", { className: "cell-error", textContent: r.error }) : null,
      el(
        "ul",
        null,
        list("Closed", r.closed.map(name)),
        list("Changed", r.changed),
        list("Should have closed", r.checks.close_missed.map(name)),
        list("Closed but should keep", r.checks.closed_but_keep.map(name)),
        list("Closed, not in the case", r.checks.closed_unexpected.map(name)),
        list("Skills not changed", r.checks.skills_missed),
        list("Files not changed", r.checks.files_missed),
        list("Live brain writes (reverted)", r.checks.outside_writes),
        ...r.expectations.map((e) => el("li", { title: e.evidence }, `${e.met ? "✓" : "✗"} ${e.text}`)),
      ),
      el("details", null, el("summary", { textContent: "Summary" }), el("pre", { className: "mono", textContent: r.summary })),
    ];
    return el(
      "details",
      { className: "skill-eval-run" },
      el("summary", { textContent: headline }),
      run.error !== null ? el("div", { className: "cell-error", textContent: run.error }) : null,
      ...body,
    );
  }

  function caseRow(entry, runs) {
    const runBtn = el("button", {
      type: "button",
      className: "btn btn-ghost btn-sm",
      textContent: "Run",
      disabled: entry.case === null,
      onClick: () => runAction(runBtn, async () => {
        await api(`${url}/${encodeURIComponent(entry.name)}/run`, { method: "POST" });
        showOk(`Reflection eval ${entry.name} queued. Its turns appear in History.`);
        await load();
      }),
    });
    if (entry.case === null) {
      return el("div", { className: "skill-eval-case" }, el("span", { className: "mono", textContent: entry.name }), " ", runBtn,
        el("div", { className: "cell-error", textContent: entry.error }));
    }
    const c = entry.case;
    const topicNames = Object.fromEntries(c.topics.map((t) => [t.conversation_id, t.name]));
    const raw = {
      day: c.day,
      source: c.source,
      topics: c.topics,
      expect: { close: c.close, keep: c.keep, skills: c.skills, files: c.files, expectations: c.expectations },
    };
    const editor = el("textarea", { className: "mono", rows: 16, value: JSON.stringify(raw, null, 2) });
    const saveBtn = el("button", {
      type: "button",
      className: "btn btn-ghost btn-sm",
      textContent: "Save case",
      onClick: () => runAction(saveBtn, async () => {
        await api(`${url}/${encodeURIComponent(entry.name)}`, { method: "PUT", body: JSON.parse(editor.value) });
        showOk(`Case ${entry.name} saved.`);
        await load();
      }),
    });
    const caseRuns = runs.filter((r) => r.case_name === entry.name);
    return el(
      "div",
      { className: "skill-eval-case" },
      el("div", null, el("span", { className: "mono", textContent: entry.name }), ` · ${c.day} · close ${c.close.length}, keep ${c.keep.length} `, runBtn),
      el("details", null, el("summary", { textContent: "Edit case" }), editor, saveBtn),
      ...(caseRuns.length === 0 ? [el("div", { className: "muted", textContent: "No runs yet." })] : caseRuns.map((r) => runRow(r, topicNames))),
    );
  }

  async function load() {
    const data = await api(url);
    const source = el("select", null, data.reflections.map((c) => el("option", { value: c.id, textContent: c.title })));
    const name = el("input", { type: "text", className: "mono", placeholder: "case-name" });
    const seedBtn = el("button", {
      type: "button",
      className: "btn btn-ghost btn-sm",
      textContent: "New case from this night",
      disabled: data.reflections.length === 0,
      onClick: () => runAction(seedBtn, async () => {
        await api(`${url}/seed`, { method: "POST", body: { name: name.value.trim(), conversation_id: source.value } });
        showOk("Case created with what that night did as the expectations. Edit them to what it should have done.");
        await load();
      }),
    });
    box.replaceChildren(
      el("div", { className: "skill-evals-head" }, el("strong", { textContent: "Reflection evals" })),
      el("div", { className: "muted", textContent: "A case is a recorded night: reflection runs again on its day and topics, on a scratch copy of the brain, and is checked for the topics it closes and keeps and the skills and files it changes. Closing a topic only records it. Runs spend tokens on the reflect model." }),
      el("div", { className: "skill-evals-head" }, source, name, seedBtn),
      ...(data.cases.length === 0 ? [el("div", { className: "muted", textContent: "No cases yet." })] : data.cases.map((c) => caseRow(c, data.runs))),
    );
  }

  load().catch(showError);
  return panel("Reflection evals", { depth: 2 }, box);
}

// ============================================================
// Section 5: #users
// ============================================================

// Form that sets or clears an account's Telegram id. onDone runs after a save, onCancel on Cancel.
function userTelegramForm(user, onDone, onCancel) {
  const input = el("input", {
    type: "text",
    id: "ut-id",
    className: "mono",
    inputmode: "numeric",
    value: user.telegram_id !== null ? user.telegram_id : "",
    placeholder: "Numeric Telegram ID",
  });
  const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save Telegram ID" });
  return el(
    "form",
    {
      className: "user-form",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(saveBtn, async () => {
          // An empty field unlinks the account.
          const telegramId = trimOrNull(input.value);
          await api(`/api/admin/users/${encodeURIComponent(user.id)}/telegram`, { method: "PUT", body: { telegram_id: telegramId } });
          await onDone();
          showOk(telegramId !== null ? `Linked ${user.name} to Telegram ID ${telegramId}.` : `Unlinked ${user.name} from Telegram.`);
        });
      },
    },
    el("h3", { className: "subsection-title", textContent: `Telegram: ${user.name}` }),
    el(
      "div",
      { className: "form-grid" },
      el(
        "div",
        { className: "field" },
        el("label", { for: "ut-id", textContent: "Telegram ID" }),
        input,
        el("span", { className: "hint", textContent: "Leave empty to unlink." }),
      ),
    ),
    el(
      "div",
      { className: "head-actions user-form-actions" },
      el("button", { type: "button", className: "btn btn-ghost", textContent: "Cancel", onClick: onCancel }),
      saveBtn,
    ),
  );
}

async function renderUsers(seq, param) {
  // #users is the list, #users/<id> the page of one user, #users/<id>/profile the editor of that user's profile.
  if (param !== null && param.endsWith("/profile")) return renderUserProfile(seq, param.slice(0, -"/profile".length));
  if (param !== null) return renderUserDetail(seq, param);

  const data = await api("/api/admin/users");
  if (seq !== renderSeq) return;

  const formHost = el("div");
  const closeForm = () => formHost.replaceChildren();
  const reload = () => renderUsers(seq, null);
  const showForm = (form) => {
    formHost.replaceChildren(el("section", { className: "card" }, el("div", { className: "card-body" }, form)));
    form.querySelector("input").focus();
  };

  function openAddForm() {
    const nameInput = el("input", { type: "text", id: "u-name", required: true, maxlength: "40", placeholder: "Name" });
    const adminCheck = el("input", { type: "checkbox", id: "u-admin" });
    const tgInput = el("input", { type: "text", id: "u-tg", className: "mono", inputmode: "numeric", placeholder: "Optional numeric Telegram ID" });
    const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Create user" });
    showForm(el(
      "form",
      {
        className: "user-form",
        onSubmit: (e) => {
          e.preventDefault();
          runAction(saveBtn, async () => {
            const created = await api("/api/admin/users", {
              method: "POST",
              body: { name: nameInput.value.trim(), is_admin: adminCheck.checked, telegram_id: trimOrNull(tgInput.value) },
            });
            await reload();
            showOk(`Created user ${created.name}.`);
          });
        },
      },
      el("h3", { className: "subsection-title", textContent: "Add user" }),
      el(
        "div",
        { className: "form-grid" },
        el("div", { className: "field" }, el("label", { for: "u-name", textContent: "Name" }), nameInput),
        el("div", { className: "field" }, el("label", { for: "u-tg", textContent: "Telegram ID" }), tgInput),
        el("div", { className: "field" }, el("label", { className: "check-field" }, adminCheck, el("span", { textContent: "Admin" }))),
      ),
      el(
        "div",
        { className: "head-actions user-form-actions" },
        el("button", { type: "button", className: "btn btn-ghost", textContent: "Cancel", onClick: closeForm }),
        saveBtn,
      ),
    ));
  }

  const rows = data.users.map((u) => {
    const isSelf = u.id === me.id;
    const tags = [];
    if (isSelf) tags.push(badge("you", "accent"));

    const delBtn = el("button", {
      type: "button",
      className: "btn btn-danger btn-sm",
      disabled: isSelf,
      title: isSelf ? "Cannot delete the signed-in user" : "",
      textContent: "Delete",
      onClick: () => {
        if (!confirm(`Delete user "${u.name}"?`)) return;
        runAction(delBtn, async () => {
          await api(`/api/admin/users/${encodeURIComponent(u.id)}`, { method: "DELETE" });
          await reload();
          showOk(`Deleted user ${u.name}.`);
        });
      },
    });
    const actions = [
      el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Telegram", onClick: () => showForm(userTelegramForm(u, reload, closeForm)) }),
      delBtn,
    ];

    const telegramCell = u.telegram_id !== null ? el("span", { className: "mono", textContent: u.telegram_id }) : badge("not linked", "muted");

    return el(
      "tr",
      null,
      el("td", null, el("div", { className: "badge-row" }, el("a", { href: `#users/${encodeURIComponent(u.id)}`, textContent: u.name }), tags)),
      el("td", null, u.is_admin ? badge("admin", "accent") : badge("user", "muted")),
      el("td", null, telegramCell),
      el("td", null, timeEl(u.last_activity_at)),
      el("td", { className: "actions" }, el("div", { className: "actions-inner" }, actions)),
    );
  });

  const tableCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "admin-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { textContent: "Name" }),
            el("th", { textContent: "Role" }),
            el("th", { textContent: "Telegram" }),
            el("th", { textContent: "Last activity" }),
            el("th", { className: "actions", textContent: "Actions" }),
          ),
        ),
        el("tbody", null, rows),
      ),
    ),
  );

  // --- Unlinked browsers: they typed a name and cannot chat until they link Telegram (read-only) ---
  const sessionsData = await api("/api/admin/sessions");
  if (seq !== renderSeq) return;
  const unlinkedRows = sessionsData.sessions.filter((s) => s.user_id === null).map((s) =>
    el(
      "tr",
      null,
      el("td", { textContent: s.display_name }),
      el("td", null, timeEl(s.created_at)),
      el("td", null, timeEl(s.last_seen_at)),
    ));
  const unlinkedCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Unlinked browsers" })),
    unlinkedRows.length === 0
      ? el("div", { className: "empty-state", textContent: "No unlinked browsers." })
      : el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "admin-table" },
          el("thead", null, el("tr", null, el("th", { textContent: "Name" }), el("th", { textContent: "First seen" }), el("th", { textContent: "Last seen" }))),
          el("tbody", null, unlinkedRows),
        ),
      ),
  );

  view.replaceChildren(
    el(
      "div",
      { className: "page-head" },
      el("div", { className: "page-title" }, el("h1", { textContent: "Users" }), el("p", { className: "page-intro", textContent: "The people Pris serves. An account, its Telegram id and whether it is an admin." })),
      el(
        "div",
        { className: "head-actions" },
        el("button", { type: "button", className: "btn btn-primary", textContent: "Add user", onClick: openAddForm }),
      ),
    ),
    el("div", { className: "stack" }, formHost, tableCard, unlinkedCard),
  );
}

async function renderUserDetail(seq, userId) {
  const user = await api(`/api/admin/users/${encodeURIComponent(userId)}`);
  if (seq !== renderSeq) return;

  const isSelf = user.id === me.id;
  const userUrl = `/api/admin/users/${encodeURIComponent(user.id)}`;
  const reload = () => renderUserDetail(seq, user.id);

  // --- identity card ---
  const formHost = el("div");
  const closeForm = () => formHost.replaceChildren();
  const showForm = (form) => {
    formHost.replaceChildren(el("div", { className: "subsection" }, form));
    form.querySelector("input").focus();
  };

  const nameInput = el("input", { type: "text", id: "ud-name", required: true, maxlength: "40", value: user.name });
  const nameBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save name" });
  const nameForm = el(
    "form",
    {
      className: "user-name-form",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(nameBtn, async () => {
          const name = nameInput.value.trim();
          await api(userUrl, { method: "PUT", body: { name, is_admin: user.is_admin } });
          if (isSelf) await syncMe();
          await reload();
          showOk(`Renamed ${user.name} to ${name}.`);
        });
      },
    },
    el("div", { className: "field" }, el("label", { for: "ud-name", textContent: "Name" }), nameInput),
    nameBtn,
  );

  const identityRows = [];
  const unlinkBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    textContent: "Unlink",
    onClick: () => {
      if (!confirm(`Unlink ${user.name} from Telegram?`)) return;
      runAction(unlinkBtn, async () => {
        await api(`${userUrl}/telegram`, { method: "PUT", body: { telegram_id: null } });
        await reload();
        showOk(`Unlinked ${user.name} from Telegram.`);
      });
    },
  });
  const delBtn = el("button", {
    type: "button",
    className: "btn btn-danger btn-sm",
    disabled: isSelf,
    title: isSelf ? "Cannot delete the signed-in user" : "",
    textContent: "Delete",
    onClick: () => {
      if (!confirm(`Delete user "${user.name}"?`)) return;
      runAction(delBtn, async () => {
        await api(userUrl, { method: "DELETE" });
        location.hash = "#users";
      });
    },
  });
  const adminCheck = el("input", { type: "checkbox", checked: user.is_admin, disabled: isSelf });
  adminCheck.addEventListener("change", () => runAction(adminCheck, async () => {
    try {
      await api(userUrl, { method: "PUT", body: { name: user.name, is_admin: adminCheck.checked } });
    } finally {
      // Redrawn from the server either way: a refused change puts the box back.
      await reload();
    }
    showOk(adminCheck.checked ? `${user.name} is now an admin.` : `${user.name} is no longer an admin.`);
  }));
  const linked = user.telegram_id !== null;
  identityRows.push(
    el(
      "div",
      { className: "user-row" },
      el("span", { className: "user-row-label", textContent: "Telegram" }),
      linked
        ? el("span", { className: "badge-row" }, el("span", { className: "mono", textContent: user.telegram_id }), el("span", { className: "muted", textContent: "linked" }), timeEl(user.linked_at))
        : badge("not linked", "muted"),
      el(
        "div",
        { className: "head-actions" },
        el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: linked ? "Change" : "Link", onClick: () => showForm(userTelegramForm(user, reload, closeForm)) }),
        linked ? unlinkBtn : null,
      ),
    ),
    el(
      "div",
      { className: "user-row" },
      el("span", { className: "user-row-label", textContent: "Admin" }),
      el("label", { className: "check-field", title: isSelf ? "Cannot change your own admin flag" : "" }, adminCheck, el("span", { textContent: "Admin panel, users, restart, model choice" })),
    ),
    el(
      "div",
      { className: "user-row" },
      el("span", { className: "user-row-label", textContent: "Account" }),
      el("span", { className: "muted", textContent: `Created ${fmtTime(user.created_at)}` }),
      el("div", { className: "head-actions" }, delBtn),
    ),
  );

  const identityCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Identity" })),
    el("div", { className: "card-body" }, nameForm, identityRows, formHost),
  );

  const head = el(
    "div",
    { className: "page-head" },
    el(
      "div",
      null,
      el("a", { className: "user-back", href: "#users", textContent: "Users" }),
      el(
        "div",
        { className: "badge-row" },
        el("h1", { textContent: user.name }),
        isSelf ? badge("you", "accent") : null,
        user.is_admin ? badge("admin", "accent") : null,
      ),
    ),
  );

  // --- profile card ---
  const profileCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: "Profile" }),
      el("a", { className: "btn btn-ghost btn-sm", href: `#users/${encodeURIComponent(user.id)}/profile`, textContent: "Open editor" }),
    ),
    el(
      "div",
      { className: "card-body" },
      el("div", { className: "badge-row" }, el("span", { className: "mono", textContent: user.profile_path }), el("span", { className: "muted", textContent: "what Pris knows about this person" })),
    ),
  );

  // --- Linked devices: the web sessions attached to this user, each with a sign-out ---
  const sessionsData = await api("/api/admin/sessions");
  if (seq !== renderSeq) return;
  const deviceRows = sessionsData.sessions.filter((s) => s.user_id === userId).map((s) => {
    const outBtn = el("button", {
      type: "button",
      className: "btn btn-danger btn-sm",
      textContent: "Sign out",
      onClick: () => runAction(outBtn, async () => {
        await api(`/api/admin/sessions/${encodeURIComponent(s.id)}`, { method: "DELETE" });
        showOk(`Signed out ${s.display_name}.`);
        await renderUserDetail(seq, userId);
      }),
    });
    return el(
      "tr",
      null,
      el("td", { textContent: s.display_name }),
      el("td", null, timeEl(s.last_seen_at)),
      el("td", { className: s.notifications ? "" : "muted", textContent: s.notifications ? "On" : "Off" }),
      el("td", { className: "actions" }, el("div", { className: "actions-inner" }, outBtn)),
    );
  });
  const devicesCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: "Linked devices" })),
    deviceRows.length === 0
      ? el("div", { className: "empty-state", textContent: "No linked devices." })
      : el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "admin-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { textContent: "Name typed" }),
              el("th", { textContent: "Last seen" }),
              el("th", { textContent: "Notifications" }),
              el("th", { className: "actions", textContent: "Actions" }),
            ),
          ),
          el("tbody", null, deviceRows),
        ),
      ),
  );

  view.replaceChildren(head, el("div", { className: "stack" }, identityCard, profileCard, devicesCard));
}

async function renderUserProfile(seq, userId) {
  const accounts = (await api("/api/admin/users")).users;
  let pending = await loadPending();
  if (seq !== renderSeq) return;
  let selected = userId;
  const pendingOf = (user) => pending.filter((f) => f.path === user.profile_path);

  const listScroll = el("div", { className: "list-scroll" });
  const wb = createWorkbench("profiles", el("section", { className: "card list-panel" }, listScroll));

  function drawList() {
    listScroll.replaceChildren();
    for (const u of accounts) {
      listScroll.append(
        el(
          "button",
          {
            type: "button",
            className: "list-btn",
            "aria-current": u.id === selected ? "true" : "false",
            onClick: () => {
              if (wb.confirmDiscard()) openProfile(u.id).catch(showError);
            },
          },
          el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title", textContent: u.name }), pendingBadge(pendingOf(u))),
          el("div", { className: "list-btn-meta" }, el("span", { className: "mono", textContent: u.profile_path })),
        ),
      );
    }
  }

  async function openProfile(id) {
    selected = id;
    history.replaceState(null, "", `#users/${encodeURIComponent(id)}/profile`);
    drawList();
    const url = `/api/admin/users/${encodeURIComponent(id)}/profile`;
    const profile = await api(url);
    if (seq !== renderSeq) return;
    await wb.open({
      title: profile.path,
      badges: [],
      note: null,
      content: profile.content,
      readOnly: false,
      saveLabel: "Save profile",
      actions: [el("a", { className: "btn btn-ghost", href: `#users/${encodeURIComponent(id)}`, textContent: "Back to user" })],
      history: { kind: "profile", name: id },
      pending: pendingOf(accounts.find((u) => u.id === id)),
      historyEmptyText: "No changes recorded yet.",
      base: null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved ${profile.path} (${res.commit.slice(0, 7)}).` : `No changes in ${profile.path}.`;
      },
      reload: async () => {
        pending = await loadPending();
        await openProfile(id);
      },
    });
  }

  view.replaceChildren(
    el(
      "div",
      { className: "page-head" },
      el("div", { className: "page-title" }, el("nav", { className: "crumb", "aria-label": "Breadcrumb" }, el("a", { href: "#users", textContent: "Users" })), el("h1", { textContent: "Profiles" }), el("p", { className: "page-intro", textContent: "What Pris knows about each person. Their turns start with it." })),
      el("div", { className: "head-actions" }, el("a", { className: "btn btn-ghost", href: "#users", textContent: "All users" })),
    ),
    wb.root,
  );

  drawList();
  await openProfile(userId);
}

// ============================================================
// File workbench: resizable list | history | editor columns with a side-by-side change view
// (shared by #prompts, #skills and #memory)
// ============================================================

const WB_COL_MIN = 180;
const WB_COL_MAX = 640;
const WB_HISTORY_KEY = "pris.admin.workbench.history";
// Above this many table cells the changed middle of a diff is shown as one block instead of being aligned.
const DIFF_MAX_CELLS = 6000000;

// Edit script between two arrays compared with ===:
// [{ kind: "equal" | "insert" | "delete" | "replace", a0, a1, b0, b1 }], half-open ranges into a and b.
function diffSequences(a, b) {
  let start = 0;
  const shortest = Math.min(a.length, b.length);
  while (start < shortest && a[start] === b[start]) start++;
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA--;
    endB--;
  }

  const ops = [];
  const change = (a0, a1, b0, b1) => {
    if (a0 === a1 && b0 === b1) return;
    ops.push({ kind: a0 === a1 ? "insert" : b0 === b1 ? "delete" : "replace", a0, a1, b0, b1 });
  };
  if (start > 0) ops.push({ kind: "equal", a0: 0, a1: start, b0: 0, b1: start });
  const n = endA - start;
  const m = endB - start;
  if (n === 0 || m === 0 || n * m > DIFF_MAX_CELLS) {
    change(start, endA, start, endB);
  } else {
    // Longest common subsequence lengths of the suffixes; a cell never exceeds min(n, m), which fits 16 bits.
    const w = m + 1;
    const table = new Uint16Array((n + 1) * w);
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        table[i * w + j] = a[start + i] === b[start + j]
          ? table[(i + 1) * w + j + 1] + 1
          : Math.max(table[(i + 1) * w + j], table[i * w + j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    let changeI = 0;
    let changeJ = 0;
    while (i < n && j < m) {
      if (a[start + i] === b[start + j]) {
        change(start + changeI, start + i, start + changeJ, start + j);
        const equalI = i;
        const equalJ = j;
        while (i < n && j < m && a[start + i] === b[start + j]) {
          i++;
          j++;
        }
        ops.push({ kind: "equal", a0: start + equalI, a1: start + i, b0: start + equalJ, b1: start + j });
        changeI = i;
        changeJ = j;
      } else if (table[(i + 1) * w + j] >= table[i * w + j + 1]) {
        i++;
      } else {
        j++;
      }
    }
    change(start + changeI, endA, start + changeJ, endB);
  }
  if (endA < a.length) ops.push({ kind: "equal", a0: endA, a1: a.length, b0: endB, b1: b.length });
  return ops;
}

// Words, whitespace runs and single punctuation marks: the units of the in-line highlight.
function diffTokens(line) {
  return line === "" ? [] : line.match(/\s+|[\p{L}\p{N}_]+|[^\s\p{L}\p{N}_]/gu);
}

function diffSegments(tokens, wordOps, side) {
  const segs = [];
  for (const op of wordOps) {
    const from = side === "a" ? op.a0 : op.b0;
    const to = side === "a" ? op.a1 : op.b1;
    if (from !== to) segs.push({ text: tokens.slice(from, to).join(""), changed: op.kind !== "equal" });
  }
  return segs;
}

// Per-line display state for both sides: cls colors the line, gap marks where the other side has extra lines,
// segs splits a changed line into unchanged and changed runs.
function buildDiffView(beforeText, afterText) {
  const a = beforeText.split("\n");
  const b = afterText.split("\n");
  const ops = diffSequences(a, b);
  const left = a.map(() => ({ cls: "", gap: false, segs: null }));
  const right = b.map(() => ({ cls: "", gap: false, segs: null }));
  for (const op of ops) {
    if (op.kind === "equal") continue;
    if (op.kind === "insert") {
      for (let k = op.b0; k < op.b1; k++) right[k].cls = "dl-add";
      if (op.a0 < left.length) left[op.a0].gap = true;
      continue;
    }
    if (op.kind === "delete") {
      for (let k = op.a0; k < op.a1; k++) left[k].cls = "dl-del";
      if (op.b0 < right.length) right[op.b0].gap = true;
      continue;
    }
    const pairs = Math.min(op.a1 - op.a0, op.b1 - op.b0);
    for (let k = op.a0; k < op.a1; k++) left[k].cls = k - op.a0 < pairs ? "dl-chg" : "dl-del";
    for (let k = op.b0; k < op.b1; k++) right[k].cls = k - op.b0 < pairs ? "dl-chg" : "dl-add";
    for (let k = 0; k < pairs; k++) {
      const tokensA = diffTokens(a[op.a0 + k]);
      const tokensB = diffTokens(b[op.b0 + k]);
      const wordOps = diffSequences(tokensA, tokensB);
      left[op.a0 + k].segs = diffSegments(tokensA, wordOps, "a");
      right[op.b0 + k].segs = diffSegments(tokensB, wordOps, "b");
    }
  }
  return { a, b, ops, left, right };
}

function diffLineNode(text, info) {
  const node = el("div", { className: `dl ${info.cls}${info.gap ? " dl-gap" : ""}` });
  if (info.segs === null) {
    node.textContent = text;
  } else {
    for (const seg of info.segs) {
      node.append(seg.changed ? el("span", { className: "dw", textContent: seg.text }) : seg.text);
    }
  }
  return node;
}

// Maps a vertical position through matching anchor lists (the tops of each diff block on both sides).
function interpolateAnchors(y, from, to) {
  let k = 0;
  while (k < from.length - 2 && from[k + 1] <= y) k++;
  const span = from[k + 1] - from[k];
  if (span === 0) return to[k];
  return to[k] + ((y - from[k]) / span) * (to[k + 1] - to[k]);
}

// Two panes: the "before" text read-only on the left, the "after" text editable on the right. Changed lines are
// colored on both sides, the highlights follow typing, and the panes scroll together block by block.
function createDiffView(beforeText, afterText, beforeLabel, afterLabel) {
  const leftLines = el("div", { className: "diff-lines" });
  const leftScroll = el("div", { className: "diff-scroll", tabindex: "0", "aria-label": beforeLabel }, leftLines);
  // The textarea sits on top of a backdrop that holds the same text, invisible, in colored line boxes. Both wrap
  // identically, so the colors line up with the text, and the backdrop's height sizes the textarea.
  const backdrop = el("div", { className: "diff-lines diff-backdrop", "aria-hidden": "true" });
  const editor = el("textarea", { className: "diff-edit", spellcheck: "false", "aria-label": afterLabel, value: afterText });
  const rightScroll = el("div", { className: "diff-scroll" }, el("div", { className: "diff-edit-wrap" }, backdrop, editor));
  const count = el("span", { className: "diff-count" });
  const root = el(
    "div",
    { className: "diff-wrap" },
    el("div", { className: "diff-pane diff-left" }, el("div", { className: "diff-pane-head" }, el("span", { textContent: beforeLabel }), count), leftScroll),
    el("div", { className: "diff-pane diff-right" }, el("div", { className: "diff-pane-head" }, el("span", { textContent: afterLabel })), rightScroll),
  );

  let anchorsLeft = [0, 0];
  let anchorsRight = [0, 0];
  let firstChangeTop = null; // null: the two texts are equal
  let frame = 0;

  function render() {
    frame = 0;
    const diff = buildDiffView(beforeText, editor.value);
    const leftFrag = document.createDocumentFragment();
    diff.a.forEach((text, i) => leftFrag.append(diffLineNode(text, diff.left[i])));
    leftLines.replaceChildren(leftFrag);
    const rightFrag = document.createDocumentFragment();
    diff.b.forEach((text, i) => rightFrag.append(diffLineNode(text, diff.right[i])));
    backdrop.replaceChildren(rightFrag);
    // A keystroke that adds a line scrolls the textarea inside its old height until the backdrop has grown.
    editor.scrollTop = 0;

    const leftTops = Array.from(leftLines.children, (node) => node.offsetTop);
    const rightTops = Array.from(backdrop.children, (node) => node.offsetTop);
    const leftEnd = leftLines.offsetHeight;
    const rightEnd = backdrop.offsetHeight;
    anchorsLeft = diff.ops.map((op) => (op.a0 < leftTops.length ? leftTops[op.a0] : leftEnd)).concat(leftEnd);
    anchorsRight = diff.ops.map((op) => (op.b0 < rightTops.length ? rightTops[op.b0] : rightEnd)).concat(rightEnd);
    const first = diff.ops.findIndex((op) => op.kind !== "equal");
    firstChangeTop = first === -1 ? null : anchorsRight[first];
    const changes = diff.ops.filter((op) => op.kind !== "equal").length;
    count.textContent = changes === 0 ? "no differences" : `${changes} change${changes === 1 ? "" : "s"}`;
  }

  function schedule() {
    if (frame === 0) frame = requestAnimationFrame(render);
  }

  // The pane being scrolled drives; the other follows until scrolling pauses. The synced point slides from the
  // top edge to the bottom edge as the pane scrolls, so both panes reach their ends together.
  let driver = null;
  let release = 0;
  function follow(src, dst, from, to) {
    if (driver !== null && driver !== src) return;
    driver = src;
    clearTimeout(release);
    release = setTimeout(() => { driver = null; }, 120);
    const range = src.scrollHeight - src.clientHeight;
    const fraction = range > 0 ? src.scrollTop / range : 0;
    const y = src.scrollTop + src.clientHeight * fraction;
    dst.scrollTop = interpolateAnchors(y, from, to) - dst.clientHeight * fraction;
  }
  leftScroll.addEventListener("scroll", () => follow(leftScroll, rightScroll, anchorsLeft, anchorsRight));
  rightScroll.addEventListener("scroll", () => follow(rightScroll, leftScroll, anchorsRight, anchorsLeft));
  editor.addEventListener("input", schedule);
  // Lines wrap, so a width change (window, column divider) moves every line.
  const observer = new ResizeObserver(schedule);

  return {
    root,
    getText: () => editor.value,
    // Called once the view is in the document: line positions can only be measured there.
    layout() {
      render();
      observer.observe(leftScroll);
      // Open on the first change; the left pane follows through the scroll sync.
      if (firstChangeTop !== null) rightScroll.scrollTop = firstChangeTop - rightScroll.clientHeight / 4;
    },
    destroy() {
      observer.disconnect();
      cancelAnimationFrame(frame);
      clearTimeout(release);
    },
  };
}

// listPanel: the page's own file list. Returns { root, open(doc), empty(text), confirmDiscard() }.
// doc: {
//   title, badges: Node[], note: Node | null, content: string, readOnly: boolean,
//   saveLabel: string, actions: Node[],
//   history: { kind, name } | null (null: the file has no history in the brain),
//   historyEmptyText: string, base: { label, content } | null (a fixed version to compare the file with),
//   save(content) -> Promise<string> (performs the save, resolves to the banner message),
//   reload() -> Promise (reopens the file after a save),
// }
function createWorkbench(pageKey, listPanel) {
  const storageKey = `pris.admin.workbench.${pageKey}`;
  const stored = localStorage.getItem(storageKey);
  // Nothing is stored until a divider is first moved.
  const cols = stored === null ? { list: 300, hist: 250 } : JSON.parse(stored);

  const histPanel = el("section", { className: "card wb-hist", id: "wb-hist", "aria-label": "File history" });
  const mainPanel = el("section", { className: "card wb-main" });
  // The history sits right of the editor, so its divider grows it leftwards.
  const histDivider = divider("hist", "Resize history", -1);
  histDivider.classList.add("wb-hist-divider");
  const root = el(
    "div",
    { className: "wb" },
    listPanel,
    divider("list", "Resize file list", 1),
    mainPanel,
    histDivider,
    histPanel,
  );
  setCol("list", cols.list);
  setCol("hist", cols.hist);

  // The history panel is open until it is first closed. The choice holds for every workbench page.
  const histToggle = el("button", {
    type: "button",
    className: "btn btn-ghost wb-hist-toggle",
    "aria-controls": "wb-hist",
    textContent: "History",
    onClick: () => {
      setHistOpen(histPanel.hidden);
      localStorage.setItem(WB_HISTORY_KEY, histPanel.hidden ? "closed" : "open");
    },
  });
  setHistOpen(localStorage.getItem(WB_HISTORY_KEY) !== "closed");

  let doc = null;
  let entries = [];
  let selected = "current"; // "current" | "base" | commit sha
  let isDirty = () => false;
  let closeMain = () => {};
  let openSeq = 0;

  view.classList.add("view-wide");
  unsaved = () => isDirty();
  registerTeardown(() => {
    view.classList.remove("view-wide");
    unsaved = null;
    closeMain();
  });

  function setCol(key, px) {
    cols[key] = Math.min(WB_COL_MAX, Math.max(WB_COL_MIN, Math.round(px)));
    root.style.setProperty(`--wb-${key}`, `${cols[key]}px`);
  }

  function setHistOpen(open) {
    histPanel.hidden = !open;
    histDivider.hidden = !open;
    root.classList.toggle("wb-hist-closed", !open);
    histToggle.setAttribute("aria-expanded", String(open));
  }

  // sign: 1 when dragging right widens the column, -1 when it narrows it.
  function divider(key, label, sign) {
    const node = el("div", { className: "wb-divider", role: "separator", tabindex: "0", "aria-orientation": "vertical", "aria-label": label });
    node.addEventListener("pointerdown", (e) => {
      e.preventDefault();  // or a drag over a selection of the page drags that text instead
      node.focus({ focusVisible: false });  // as a click would, for the arrows
      node.setPointerCapture(e.pointerId);
      node.classList.add("dragging");
      const startX = e.clientX;
      const startWidth = cols[key];
      const move = (ev) => setCol(key, startWidth + sign * (ev.clientX - startX));
      const end = () => {
        node.classList.remove("dragging");
        node.removeEventListener("pointermove", move);
        node.removeEventListener("pointerup", end);
        node.removeEventListener("pointercancel", end);
        localStorage.setItem(storageKey, JSON.stringify(cols));
      };
      node.addEventListener("pointermove", move);
      node.addEventListener("pointerup", end);
      node.addEventListener("pointercancel", end);
    });
    node.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      setCol(key, cols[key] + sign * (e.key === "ArrowLeft" ? -16 : 16));
      localStorage.setItem(storageKey, JSON.stringify(cols));
    });
    return node;
  }

  function confirmDiscard() {
    return !isDirty() || confirm("Discard unsaved changes?");
  }

  function historyUrl(suffix) {
    return `/api/admin/file-history${suffix}?kind=${doc.history.kind}&name=${encodeURIComponent(doc.history.name)}`;
  }

  function histButton(key, top, meta) {
    return el(
      "button",
      {
        type: "button",
        className: "list-btn",
        "aria-current": key === selected ? "true" : "false",
        onClick: () => select(key),
      },
      el("div", { className: "list-btn-top" }, top),
      meta,
    );
  }

  function drawHistory(loading) {
    const rows = el("div", { className: "list-scroll" });
    rows.append(histButton("current", el("span", { className: "list-btn-title", textContent: "Current" }), null));
    for (const e of entries) {
      rows.append(
        histButton(
          e.commit,
          [
            el("span", { className: "list-btn-title mono", textContent: fmtTime(e.timestamp).slice(0, 16) }),
            el(
              "span",
              { className: "hist-stats mono" },
              el("span", { className: "stat-add", textContent: `+${e.added}` }),
              el("span", { className: "stat-del", textContent: `−${e.removed}` }),
            ),
          ],
          el("div", { className: "hist-subject", title: e.subject, textContent: e.subject }),
        ),
      );
    }
    if (doc.base !== null) {
      rows.append(
        histButton(
          "base",
          el("span", { className: "list-btn-title", textContent: doc.base.label }),
          el("div", { className: "hist-subject", textContent: "Compare with the current file" }),
        ),
      );
    }
    if (loading) rows.append(el("div", { className: "hist-empty", textContent: "Loading..." }));
    else if (entries.length === 0) rows.append(el("div", { className: "hist-empty", textContent: doc.historyEmptyText }));
    histPanel.replaceChildren(el("div", { className: "wb-panel-title", textContent: "History" }), rows);
    histToggle.textContent = entries.length > 0 ? `History · ${entries.length}` : "History";
  }

  function setMain(actions, sub, body) {
    closeMain();
    closeMain = () => {};
    mainPanel.replaceChildren(
      el(
        "div",
        { className: "card-head" },
        el(
          "div",
          { className: "wb-title" },
          el("div", { className: "badge-row" }, el("h2", { className: "mono", textContent: doc.title }), pendingBadge(doc.pending), doc.badges),
          sub,
        ),
        el("div", { className: "head-actions" }, histToggle, actions),
      ),
      el("div", { className: "wb-body" }, body),
    );
  }

  function saveButton(label, getText) {
    const btn = el("button", {
      type: "button",
      className: "btn btn-primary",
      textContent: label,
      disabled: doc.readOnly,
      onClick: () => runAction(btn, async () => {
        const message = await doc.save(getText());
        isDirty = () => false;
        showOk(message);
        await doc.reload();
      }),
    });
    return btn;
  }

  function showCurrent() {
    const editor = el("textarea", { className: "wb-editor", spellcheck: "false", "aria-label": doc.title, value: doc.content, readOnly: doc.readOnly });
    isDirty = () => editor.value !== doc.content;
    setMain([...doc.actions, saveButton(doc.saveLabel, () => editor.value)], null, [pendingNotice(doc.pending), doc.note, editor]);
  }

  // d: { before, after, beforeLabel, afterLabel, info, newer (changes made after this one) }
  function showDiff(d) {
    const diff = createDiffView(d.before, d.after, d.beforeLabel, `${d.afterLabel} (editable)`);
    isDirty = () => diff.getText() !== d.after;
    const back = el("button", { type: "button", className: "btn btn-ghost", textContent: "Back to current", onClick: () => select("current") });
    const notice = d.newer > 0
      ? el("div", {
          className: "inline-notice",
          textContent: `${d.newer} newer change${d.newer === 1 ? " exists" : "s exist"}. Saving makes this version the current file; newer changes stay in the history.`,
        })
      : null;
    setMain(
      [back, saveButton(d.newer > 0 ? "Save as current" : doc.saveLabel, diff.getText)],
      el("div", { className: "wb-sub", title: d.info, textContent: d.info }),
      [notice, diff.root],
    );
    closeMain = diff.destroy;
    diff.layout();
  }

  async function select(key) {
    if (key === selected || !confirmDiscard()) return;
    selected = key;
    drawHistory(false);
    try {
      if (key === "current") {
        showCurrent();
      } else if (key === "base") {
        showDiff({
          before: doc.base.content,
          after: doc.content,
          beforeLabel: doc.base.label,
          afterLabel: "Current",
          info: `${doc.base.label} compared with the current file`,
          newer: 0,
        });
      } else {
        const seq = openSeq;
        const change = await api(historyUrl(`/${key}`));
        if (seq !== openSeq || selected !== key) return;
        const index = entries.findIndex((e) => e.commit === key);
        const entry = entries[index];
        // null: the file did not exist on that side of the commit.
        showDiff({
          before: change.before === null ? "" : change.before,
          after: change.after === null ? "" : change.after,
          beforeLabel: change.before === null ? "Before (file did not exist)" : "Before",
          afterLabel: change.after === null ? "After (file removed)" : "After",
          info: `${fmtTime(entry.timestamp).slice(0, 16)} · +${entry.added} −${entry.removed} · ${entry.subject}`,
          newer: index,
        });
      }
    } catch (err) {
      showError(err);
    }
  }

  async function open(nextDoc) {
    const seq = ++openSeq;
    doc = nextDoc;
    selected = "current";
    entries = [];
    showCurrent();
    drawHistory(doc.history !== null);
    if (doc.history === null) return;
    const res = await api(historyUrl(""));
    if (seq !== openSeq) return;
    entries = res.entries;
    drawHistory(false);
  }

  function empty(text) {
    openSeq++;
    doc = null;
    isDirty = () => false;
    closeMain();
    closeMain = () => {};
    histPanel.replaceChildren(el("div", { className: "wb-panel-title", textContent: "History" }));
    mainPanel.replaceChildren(el("div", { className: "empty-state", textContent: text }));
  }

  empty("Select a file.");
  return { root, open, empty, confirmDiscard };
}

// ============================================================
// Section 6: #persona and #prompts
// ============================================================

const PERSONA_HELP = {
  "IDENTITY.md": "Who Pris is: its name and role.",
  "SOUL.md": "How Pris behaves: tone, values and rules.",
  "MEMORY.md": "Lasting facts every turn starts with. Reflection adds to it.",
};

async function renderPersona(seq, param) {
  let [listing, pending] = await Promise.all([api("/api/admin/prompts"), loadPending()]);
  if (seq !== renderSeq) return;
  let selected = param !== null ? param : listing.persona[0].name;
  const pendingOf = (name) => pending.filter((f) => f.path === name);

  const listScroll = el("div", { className: "list-scroll" });
  const wb = createWorkbench("persona", el("section", { className: "card list-panel" }, listScroll));

  function drawList() {
    listScroll.replaceChildren(...listing.persona.map((p) => el(
      "button",
      {
        type: "button",
        className: "list-btn",
        "aria-current": p.name === selected ? "true" : "false",
        onClick: () => {
          if (wb.confirmDiscard()) open(p.name).catch(showError);
        },
      },
      el(
        "div",
        { className: "list-btn-top" },
        el("span", { className: "list-btn-title mono", textContent: p.name }),
        el("span", { className: "badge-row" }, pendingBadge(pendingOf(p.name)), p.exists ? null : badge("missing", "warn")),
      ),
      el("div", { className: "list-btn-snippet", textContent: PERSONA_HELP[p.name] }),
    )));
  }

  async function open(name) {
    selected = name;
    setHash(`#persona/${encodeURIComponent(name)}`);
    drawList();
    const url = `/api/admin/persona/${encodeURIComponent(name)}`;
    const p = await api(url);
    if (seq !== renderSeq) return;
    await wb.open({
      title: p.name,
      badges: [p.required ? badge("required", "accent") : null, p.exists ? null : badge("not created yet", "warn")],
      note: el("div", { className: "muted wb-note", textContent: PERSONA_HELP[p.name] }),
      content: p.content,
      readOnly: false,
      saveLabel: "Save",
      actions: [],
      history: { kind: "persona", name },
      pending: pendingOf(name),
      historyEmptyText: "No changes recorded yet.",
      base: null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved ${name} (${res.commit.slice(0, 7)}).` : `No changes in ${name}.`;
      },
      reload: async () => {
        [listing, pending] = await Promise.all([api("/api/admin/prompts"), loadPending()]);
        await open(name);
      },
    });
  }

  view.replaceChildren(
    pageHead(
      "Persona",
      "The three files every turn starts with, for everyone. What Pris knows about each person is in their profile, edited in Users.",
      null,
      el("a", { className: "btn btn-ghost", href: "#users", textContent: "Profiles in Users" }),
    ),
    wb.root,
  );
  drawList();
  await open(selected);
}

const PROMPT_GROUPS = [
  { key: "system", title: "System prompts", help: "What a turn is told about itself and its job: the harness rules, the channel it runs on, and the turns Pris starts by itself, such as scheduled jobs, reflection and searches." },
  { key: "decision", title: "Decision criteria", help: "What the decision model is asked. Each family is one question: a route prompt that states it, and one prompt per possible answer." },
  { key: "tools", title: "Tool descriptions", help: "How each tool is described to the model: when to call it and what its arguments mean." },
  { key: "wrappers", title: "Message wrappers", help: "Text put around what a person sent before the model reads it: an attached file, a transcribed voice note, a quoted reply." },
];

// The families of decision criteria, as the server names them (brain.PROMPT_DECISION_FAMILIES).
const PROMPT_FAMILIES = {
  effort: { title: "Effort", text: "Which effort a conversation needs." },
  "voice-session": { title: "Voice: new conversation", text: "Whether a voice request starts a new conversation." },
  "voice-duration": { title: "Voice: answer time", text: "How long a voice request will take, to choose its opener." },
  "voice-delay": { title: "Voice: late answer", text: "How many more minutes a late voice answer needs." },
  "voice-follow-up": { title: "Voice: follow-up", text: "Whether a late voice answer expects a reply." },
  "topic-close": { title: "Topic closing", text: "Whether a Telegram topic is finished." },
  title: { title: "Conversation titles", text: "Whether a conversation's title still fits its newest messages." },
};

const PROMPT_PARTS = [
  { key: "override", label: "Prompt" },
  { key: "extra", label: "Extra text" },
  { key: "command", label: "Extra command" },
];

async function renderPrompts(seq, param) {
  let [listing, pending] = await Promise.all([api("/api/admin/prompts"), loadPending()]);
  if (seq !== renderSeq) return;
  // A prompt's files in the brain: its override and its two extras.
  const pendingOf = (name) => pending.filter((f) => [`prompts/${name}.md`, `prompts/${name}.extra.md`, `prompts/${name}.extra.sh`].includes(f.path));

  // part: which file of a prompt is open: its text ("override"), its "extra" text or its "command" script.
  let selected = { name: param !== null ? param : "harness", part: "override" };
  let filterText = "";
  let customisedOnly = false;
  // Families of decision criteria the reader has unfolded.
  const openFamilies = new Set();

  const filterInput = el("input", { type: "search", placeholder: "Filter prompts", "aria-label": "Filter prompts" });
  const customisedCheck = el("input", { type: "checkbox" });
  const listScroll = el("div", { className: "list-scroll" });
  const wb = createWorkbench(
    "prompts",
    el(
      "section",
      { className: "card list-panel" },
      el(
        "div",
        { className: "list-controls field" },
        filterInput,
        filterCheck(customisedCheck, "Customised only", "Shows the prompts this deployment changed: an override, an extra, or a prompt with no shipped default."),
      ),
      listScroll,
    ),
  );

  const isCustomised = (p) => p.has_override || p.has_extra || p.has_command;

  function promptRow(p) {
    return el(
      "button",
      {
        type: "button",
        className: "list-btn",
        "aria-current": p.name === selected.name ? "true" : "false",
        onClick: () => selectPrompt(p.name, "override"),
      },
      el(
        "div",
        { className: "list-btn-top" },
        el("span", { className: "list-btn-title mono", textContent: p.name }),
        el(
          "span",
          { className: "badge-row" },
          pendingBadge(pendingOf(p.name)),
          p.has_override ? badge(p.has_shipped ? "override" : "custom", "accent") : null,
          p.has_extra || p.has_command ? badge("+extra", "accent") : null,
        ),
      ),
    );
  }

  function drawList() {
    const q = filterText.toLowerCase();
    const visible = listing.prompts.filter((p) => p.name.toLowerCase().includes(q) && (!customisedOnly || isCustomised(p)));
    const narrowed = q !== "" || customisedOnly;
    listScroll.replaceChildren();
    for (const group of PROMPT_GROUPS) {
      const items = visible.filter((p) => p.group === group.key);
      if (items.length === 0) continue;
      listScroll.append(el("div", { className: "list-group-title" }, el("span", { textContent: group.title }), info(group.help, group.title)));
      if (group.key !== "decision") {
        listScroll.append(...items.map(promptRow));
        continue;
      }
      for (const [family, meta] of Object.entries(PROMPT_FAMILIES)) {
        const members = items.filter((p) => p.family === family);
        if (members.length === 0) continue;
        const customised = members.filter(isCustomised).length;
        const uncommitted = members.filter((p) => pendingOf(p.name).length > 0).length;
        const counts = [String(members.length)];
        if (customised > 0) counts.push(`${customised} customised`);
        if (uncommitted > 0) counts.push(`${uncommitted} uncommitted`);
        // A family opens for the prompt that is open, for a filter, and when the reader opened it.
        const open = narrowed || openFamilies.has(family) || members.some((p) => p.name === selected.name);
        const details = el(
          "details",
          { className: "list-family", open },
          el(
            "summary",
            null,
            el("span", { className: "list-family-title", textContent: meta.title }),
            el("span", { className: "list-family-count", textContent: counts.join(" · ") }),
          ),
          el("div", { className: "list-family-text", textContent: meta.text }),
          members.map(promptRow),
        );
        details.addEventListener("toggle", () => {
          if (details.open) openFamilies.add(family);
          else openFamilies.delete(family);
        });
        listScroll.append(details);
      }
    }
    if (visible.length === 0) {
      listScroll.append(el("div", { className: "empty-state", textContent: customisedOnly && q === "" ? "Nothing is customised: every prompt is on its shipped default." : "No prompt matches." }));
    }    const current = listScroll.querySelector('.list-btn[aria-current="true"]');
    if (current !== null) current.scrollIntoView({ block: "nearest" });
  }

  async function selectPrompt(name, part) {
    if (!wb.confirmDiscard()) return;
    try {
      await openPrompt(name, part);
    } catch (err) {
      showError(err);
    }
  }

  async function openPrompt(name, part) {
    selected = { name, part };
    setHash(`#prompts/${encodeURIComponent(name)}`);
    drawList();
    const url = `/api/admin/prompts/${encodeURIComponent(name)}`;
    const pr = await api(url);
    if (seq !== renderSeq) return;
    await wb.open(part === "override" ? promptDoc(name, pr, url) : additionDoc(name, part, pr, url));
  }

  async function reload(name, part) {
    [listing, pending] = await Promise.all([api("/api/admin/prompts"), loadPending()]);
    await openPrompt(name, part);
  }

  // The three files of a prompt open one at a time; these switch between them and show which ones exist.
  function partTabs(name, part, pr) {
    const state = {
      override: pr.shipped === null ? "custom" : pr.override !== null ? "overridden" : "default",
      extra: pr.extra !== null ? "set" : "none",
      command: pr.command !== null ? "set" : "none",
    };
    return el(
      "div",
      { className: "seg", role: "group", "aria-label": "Parts of this prompt" },
      PROMPT_PARTS.map((p) => el(
        "button",
        {
          type: "button",
          className: "seg-btn",
          "aria-pressed": String(p.key === part),
          onClick: () => {
            if (p.key !== part) selectPrompt(name, p.key);
          },
        },
        el("span", { textContent: p.label }),
        el("span", { className: state[p.key] === "none" || state[p.key] === "default" ? "seg-state" : "seg-state seg-state-on", textContent: state[p.key] }),
      )),
    );
  }

  function placeholderRow(pr) {
    return pr.placeholders.length > 0
      ? el(
          "div",
          { className: "placeholders" },
          el("span", { className: "muted", textContent: "Filled in by Pris:" }),
          pr.placeholders.map((ph) => badge(`{{${ph}}}`, "muted")),
        )
      : null;
  }

  function promptDoc(name, pr, url) {
    const resetBtn = el("button", {
      type: "button",
      className: "btn btn-danger",
      disabled: pr.override === null || pr.shipped === null,
      textContent: "Reset to default",
      onClick: () => {
        if (!confirm(`Remove your override of "${name}" and go back to the shipped default?`)) return;
        runAction(resetBtn, async () => {
          const res = await api(url, { method: "DELETE" });
          await reload(name, "override");
          showOk(res.commit !== null ? `Reset ${name} to default (${res.commit.slice(0, 7)}).` : `Reset ${name} to default.`);
        });
      },
    });
    const explain = pr.shipped === null
      ? "A prompt of this deployment: there is no shipped default behind it."
      : pr.override !== null
        ? "Your override replaces the shipped default, so shipped updates to this prompt no longer reach it. Compare the two under History."
        : "This is the shipped default. Saving stores your version as an override, and shipped updates then stop reaching it. To add facts of your own and keep the updates, use Extra text.";
    return {
      title: pr.name,
      badges: [],
      note: el("div", { className: "wb-note" }, partTabs(name, "override", pr), el("div", { className: "muted", textContent: explain }), placeholderRow(pr)),
      // Without an override the editor starts from the shipped default, so editing begins from it.
      content: pr.override !== null ? pr.override : pr.shipped,
      readOnly: false,
      saveLabel: pr.shipped === null ? "Save" : "Save override",
      actions: [resetBtn],
      history: { kind: "prompt", name },
      pending: pendingOf(name),
      historyEmptyText: pr.override !== null ? "No changes recorded yet." : "No override yet: this prompt uses the shipped default.",
      base: pr.shipped !== null ? { label: "Shipped default", content: pr.shipped } : null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved prompt ${name} (${res.commit.slice(0, 7)}).` : `No changes in ${name}.`;
      },
      reload: () => reload(name, "override"),
    };
  }

  // An extra is appended after the prompt on every load: .extra.md text (with the prompt's placeholders), or the
  // output of the .extra.sh command, run each time (generated data that has to be current).
  function additionDoc(name, part, pr, url) {
    const partUrl = `${url}/${part}`;
    const current = pr[part];
    const what = part === "extra" ? "extra text" : "extra command";
    const deleteBtn = el("button", {
      type: "button",
      className: "btn btn-danger",
      disabled: current === null,
      textContent: "Delete",
      title: `Delete ${what}`,
      onClick: () => {
        if (!confirm(`Delete the ${what} of "${name}"?`)) return;
        runAction(deleteBtn, async () => {
          const res = await api(partUrl, { method: "DELETE" });
          await reload(name, part);
          showOk(res.commit !== null ? `Deleted the ${what} of ${name} (${res.commit.slice(0, 7)}).` : `Deleted the ${what} of ${name}.`);
        });
      },
    });
    const output = el("pre", { className: "mono command-output", hidden: true });
    const runBtn = part === "command"
      ? el("button", {
          type: "button",
          className: "btn",
          disabled: current === null,
          textContent: "Run now",
          onClick: () => runAction(runBtn, async () => {
            const res = await api(`${partUrl}/run`, { method: "POST" });
            output.textContent = res.output === "" ? "(no output)" : res.output;
            output.hidden = false;
          }),
        })
      : null;
    const explain = part === "extra"
      ? "Text added after the prompt every time it is loaded; it can use the prompt's placeholders. The prompt itself stays on the shipped default, so its updates still arrive. Use it for facts of this deployment."
      : "A shell script run every time the prompt is loaded (10 second limit); what it prints is added after the prompt. Use it for data that has to be current, such as a list of devices. A failing script fails the turn.";
    return {
      title: pr.name,
      badges: [],
      note: el("div", { className: "wb-note" }, partTabs(name, part, pr), el("div", { className: "muted", textContent: explain }), part === "extra" ? placeholderRow(pr) : output),
      content: current !== null ? current : "",
      readOnly: false,
      saveLabel: "Save",
      actions: [runBtn, deleteBtn].filter((b) => b !== null),
      history: { kind: "prompt", name },
      pending: pendingOf(name),
      historyEmptyText: "No changes recorded yet.",
      base: { label: "The prompt", content: pr.override !== null ? pr.override : pr.shipped },
      save: async (content) => {
        const res = await api(partUrl, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved the ${what} of ${name} (${res.commit.slice(0, 7)}).` : `No changes in the ${what} of ${name}.`;
      },
      reload: () => reload(name, part),
    };
  }

  filterInput.addEventListener("input", () => {
    filterText = filterInput.value.trim();
    drawList();
  });
  customisedCheck.addEventListener("change", () => {
    customisedOnly = customisedCheck.checked;
    drawList();
  });

  view.replaceChildren(
    pageHead(
      "Prompts",
      "Everything Pris tells the model, in four groups. Each prompt ships with a default; you can override it, or leave it and add extras that are appended to it.",
      null,
      null,
    ),
    wb.root,
  );
  drawList();
  await openPrompt(selected.name, selected.part);
}

// ============================================================
// Section 7: #history and #history/<conversation_id>
// ============================================================

// Plain-words label for one step. Bash's description is optional in the tool's schema.
function toolStepLabel(ev) {
  const i = ev.input;
  const base = (p) => p.split("/").pop();
  if (ev.name.startsWith("mcp__")) {
    const rest = ev.name.slice(5);
    const sep = rest.indexOf("__");
    if (sep > 0) return `${rest.slice(0, sep)}: ${rest.slice(sep + 2).replaceAll("_", " ")}`;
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
    case "WebFetch": return `Fetch ${i.url}`;
    default: return ev.name;
  }
}

// One part of a full prompt, folded: its name, its length and its text with a Copy button.
function promptPart(label, note, text, open) {
  const box = el("div", { className: "prompt-text" }, el("pre", { textContent: text }));
  // The clipboard API exists only in a secure context.
  if (window.isSecureContext) box.append(el("button", { type: "button", className: "copy-btn", textContent: "Copy" }));
  const size = `${text.length.toLocaleString("en-US")} characters`;
  return el(
    "details",
    { className: "step", open },
    el("summary", null, el("span", { className: "who", textContent: label }), el("span", { className: "what", textContent: note === null ? size : `${note} · ${size}` })),
    box,
  );
}

// Everything the model was given with one user message, read from the server when it is first opened.
function fullPrompt(convId, seq) {
  const body = el("div", { className: "prompt-parts" });
  const details = el(
    "details",
    { className: "step full-prompt" },
    el("summary", null, el("span", { className: "what", textContent: "Full prompt" })),
    body,
  );
  let state = "unread";
  details.addEventListener("toggle", async () => {
    if (!details.open || state !== "unread") return;
    state = "reading";
    body.replaceChildren(el("p", { className: "muted", textContent: "Loading..." }));
    try {
      const { message, sent } = await api(`/api/admin/history/${encodeURIComponent(convId)}/prompt/${seq}`);
      const parts = [];
      if (sent !== null) {
        parts.push(promptPart("System prompt", null, sent.system, false));
        if (sent.tools !== null) {
          const text = sent.tools.map((t) => `# ${t.name}\n\n${t.description}\n\n${JSON.stringify(t.input_schema, null, 2)}`).join("\n\n");
          parts.push(promptPart("Tools", `${sent.tools.length} definitions`, text, false));
        }
        if (sent.reminders.length > 0) {
          parts.push(promptPart("Reminders", `${sent.reminders.length} added by the CLI`, sent.reminders.join("\n\n"), false));
        }
      }
      parts.push(promptPart("Message", null, message, true));
      if (sent === null) {
        parts.push(el("p", { className: "muted", textContent: "Only the message is kept: nothing has answered it, or the CLI's transcript of this conversation is gone." }));
      } else if (sent.tools === null) {
        parts.push(el("p", { className: "muted", textContent: "The tool definitions of this message were not kept when its session was copied (/fork, /retry or an edit)." }));
      }
      body.replaceChildren(...parts);
      state = "read";
    } catch (err) {
      // Opening it again asks again.
      state = "unread";
      body.replaceChildren(el("p", { className: "muted", textContent: `Could not load the prompt: ${err.message}` }));
    }
  });
  return details;
}

function buildTranscript(convId, events) {
  const container = el("div", { className: "tx-list" });
  if (events.length === 0) {
    container.append(el("div", { className: "empty-state", textContent: "No events recorded." }));
    return container;
  }

  let turnBody = null;
  let pendingReply = null;
  let stepsMap = new Map();
  let taskStepsMap = new Map();
  const questionsMap = new Map();
  const approvalsMap = new Map();
  const bridgeMap = new Map();

  let interrupted = null;
  function showUser(headerText, ts, steered) {
    const asked = el("div", { className: "tx-user-text question-md typed" });
    asked.innerHTML = renderMarkdown(headerText, convId, QUESTION_MD);
    const head = el(
      "div",
      { className: "tx-user" },
      steered ? el("strong", { textContent: "You" }) : null,
      asked,
      ts !== null ? stampEl(ts) : null,
    );
    if (steered) {
      if (interrupted !== null) interrupted.replaceWith(badge("Steered", "muted"));
      interrupted = null;
      turnBody.append(head);
      return;
    }
    interrupted = null;
    stepsMap = new Map();
    taskStepsMap = new Map();
    turnBody = el("div", { className: "tx-body" });
    container.append(el("article", { className: "tx-turn" }, head, turnBody));
  }

  for (const ev of events) {
    try {
      if (pendingReply !== null && !ev.agent) {
        const moreWork = ev.type === "text" || ev.type === "tool_use" || (ev.type === "thinking" && ev.text.trim() !== "");
        if (moreWork || ev.steered || ev.continued) pendingReply.classList.add("interim", "past");
        if (moreWork || ev.type === "result" || ev.type === "user") pendingReply = null;
      }
      if (ev.type === "user") {
        showUser(ev.text, ev.at !== undefined ? ev.at : null, ev.steered);
        const hasImages = Array.isArray(ev.images) && ev.images.length > 0;
        const hasFiles = Array.isArray(ev.files) && ev.files.length > 0;
        if (hasImages || hasFiles) {
          const shots = el("div", { className: "shots" });
          if (hasImages) {
            for (const name of ev.images) {
              const url = `/api/files/${encodeURIComponent(convId)}/uploads/${encodeURIComponent(name)}`;
              shots.append(el("a", { href: url, target: "_blank", rel: "noopener" }, el("img", { src: url, alt: name })));
            }
          }
          if (hasFiles) {
            for (const f of ev.files) {
              const url = `/api/files/${encodeURIComponent(convId)}/uploads/${encodeURIComponent(f.stored)}`;
              shots.append(el("a", { className: "file-chip", href: url, target: "_blank", rel: "noopener", textContent: f.name }));
            }
          }
          turnBody.append(shots);
        }
        turnBody.append(fullPrompt(convId, ev.seq));
        continue;
      }

      if (turnBody === null) showUser("(Turn)", null, false);
      const who = ev.agent ? "Subagent" : null;

      switch (ev.type) {
        case "thinking": {
          if (!ev.text) break;
          const d = el(
            "details",
            { className: "step reasoning" },
            el("summary", null, who !== null ? el("span", { className: "who", textContent: who }) : null, el("span", { className: "what", textContent: "Thinking" })),
            el("p", { textContent: ev.text }),
          );
          turnBody.append(d);
          break;
        }
        case "text": {
          const box = el("div", { className: ev.agent ? "answer tx-subagent" : "answer" });
          if (ev.agent) box.append(el("div", { style: "margin-bottom:4px" }, badge("Subagent", "accent")));
          const rendered = el("div");
          rendered.innerHTML = renderMarkdown(ev.text, convId);
          box.append(rendered);
          turnBody.append(box);
          if (!ev.agent) pendingReply = box;
          break;
        }
        case "tool_use": {
          const d = el(
            "details",
            { className: "step" },
            el("summary", null, who !== null ? el("span", { className: "who", textContent: who }) : null, el("span", { className: "what", textContent: toolStepLabel(ev) })),
            el("pre", {
              textContent: ev.name === "Bash" ? ev.input.command : JSON.stringify(ev.input, null, 2),
            }),
          );
          d.dataset.tool = ev.name;
          stepsMap.set(ev.id, d);
          turnBody.append(d);
          break;
        }
        case "tool_result": {
          const d = stepsMap.get(ev.tool_use_id);
          const outPre = el("pre", { className: "out", textContent: ev.content });
          if (d !== undefined) {
            if (ev.is_error) {
              d.classList.add("failed");
              d.open = true;
            }
            d.append(outPre);
            if (d.dataset.tool === "mcp__pris__show_image" && !ev.is_error) {
              const { filename, caption } = JSON.parse(ev.content);
              const url = `/api/files/${encodeURIComponent(convId)}/out/${encodeURIComponent(filename)}`;
              turnBody.append(el("figure", { className: "shown" },
                el("a", { href: url, target: "_blank", rel: "noopener" }, el("img", { src: url, alt: caption ? caption : filename })),
                caption ? el("figcaption", { textContent: caption }) : null));
            }
            if (d.dataset.tool === "Workflow" && !ev.is_error) {
              const runId = PrisWorkflow.extractRunId(ev.content);
              if (runId !== null) {
                const card = PrisWorkflow.createCard({
                  conversationId: convId,
                  runId,
                  renderMarkdown: (text) => renderMarkdown(text, convId),
                  onAuthError: () => { location.href = "/"; },
                });
                turnBody.append(card.el);
              }
            }
          } else {
            const orphan = el(
              "details",
              { className: ev.is_error ? "step failed" : "step", open: Boolean(ev.is_error) },
              el("summary", null, el("span", { className: "what", textContent: `Tool result (${ev.tool_use_id})` })),
              outPre,
            );
            turnBody.append(orphan);
          }
          // Tool results stored before tool images were kept have no images field.
          if ("images" in ev && ev.images.length > 0) {
            turnBody.append(el("div", { className: "tool-shots" }, ev.images.map((name) => {
              const url = `/api/files/${encodeURIComponent(convId)}/tool-images/${encodeURIComponent(name)}`;
              return el("a", { href: url, target: "_blank", rel: "noopener" }, el("img", { src: url, alt: "Tool image" }));
            })));
          }
          break;
        }
        case "out_files": {
          const box = el("div", { className: "outputs" });
          for (const name of ev.files) {
            const url = `/api/files/${encodeURIComponent(convId)}/out/${encodeURIComponent(name)}`;
            if (/\.(png|jpe?g|gif|webp|svg)$/i.test(name)) {
              box.append(el("a", { href: url, target: "_blank", rel: "noopener" }, el("img", { src: url, alt: name })));
            } else if (/\.(mp3|m4a|ogg|opus|wav|flac|aac|mp4|webm|mov)$/i.test(name)) {
              const kind = /\.(mp4|webm|mov)$/i.test(name) ? "video" : "audio";
              box.append(el("figure", { className: `player ${kind}` },
                el(kind, { controls: true, preload: "metadata", src: url }),
                el("figcaption", null, el("a", { href: url, download: name, textContent: name }))));
            } else {
              box.append(el("a", { className: "file-chip", href: url, target: "_blank", rel: "noopener", textContent: name }));
            }
          }
          turnBody.append(box);
          break;
        }
        case "brain":
          turnBody.append(brainDiff(ev));
          break;
        case "choices": {
          const box = el(
            "div",
            { className: "choices" },
            ev.items.map((item) => el("span", item.label.startsWith("✓ ") ? { className: "choice active", textContent: item.label.slice(2) } : { className: "choice", textContent: item.label })),
          );
          turnBody.append(box);
          break;
        }
        case "question": {
          const statusEl = badge("pending", "warn");
          const optionsWrap = ev.options !== null && ev.options.length > 0
            // Question events stored before options had descriptions list plain labels.
            ? el("div", { className: "choices" }, ev.options.map((opt) => typeof opt === "string"
              ? optionChip(opt)
              : optionChip(opt.label, opt.description)))
            : null;
          const multiNote = "multi" in ev && ev.multi ? el("div", { className: "muted", style: "font-size:.78rem", textContent: "Several may be picked." }) : null;
          // A transcript has nothing to focus: every preview shows, under its option's label.
          const previews = ev.options === null ? [] : ev.options.filter((opt) => opt.preview !== undefined).map((opt) => {
            const caption = el("figcaption");
            caption.innerHTML = optionChip(opt.label).innerHTML;
            const box = el("div", { className: "question-preview question-md" });
            box.innerHTML = renderMarkdown(opt.preview, convId, QUESTION_MD);
            return el("figure", { className: "tx-preview" }, caption, box);
          });
          const answerEl = el("div", { className: "tx-question-answer", hidden: true });
          const textEl = el("div", { className: "tx-question-text question-md" });
          textEl.innerHTML = renderMarkdown(ev.question, convId, QUESTION_MD);
          const card = el(
            "div",
            { className: "tx-question" },
            el("div", { className: "tx-question-head" }, badge("Question", "accent"), statusEl),
            textEl,
            optionsWrap,
            previews,
            multiNote,
            answerEl,
          );
          questionsMap.set(ev.id, { card, statusEl, optionsWrap, answerEl });
          turnBody.append(card);
          break;
        }
        case "question_answered": {
          const rec = questionsMap.get(ev.id);
          if (rec === undefined) throw new Error(`answer for unknown question ${ev.id}`);
          let variant;
          let statusLabel;
          if (ev.status === "answered") {
            variant = "ok";
            statusLabel = "answered";
          } else if (ev.status === "cancelled") {
            variant = "warn";
            statusLabel = "cancelled";
          } else if (ev.status === "timeout") {
            variant = "err";
            statusLabel = "timed out";
          } else {
            throw new Error(`unexpected question_answered status: ${ev.status}`);
          }
          const nextBadge = badge(statusLabel, variant);
          rec.statusEl.replaceWith(nextBadge);
          rec.statusEl = nextBadge;
          if (ev.status === "answered" && ev.answer !== null) {
            if (rec.optionsWrap !== null) {
              for (const chip of rec.optionsWrap.children) {
                // A multi-select answer is its labels joined with "; ".
                chip.classList.toggle("active", ev.answer.split("; ").includes(chip.dataset.label));
              }
            }
            // Picked labels show as on their chips; a typed answer shows as typed.
            const chips = rec.optionsWrap === null ? [] : [...rec.optionsWrap.children];
            const picked = ev.answer.split("; ").map((part) => chips.find((chip) => chip.dataset.label === part));
            if (picked.every((chip) => chip !== undefined)) rec.answerEl.innerHTML = picked.map((chip) => chip.innerHTML).join("; ");
            else rec.answerEl.textContent = ev.answer;
            rec.answerEl.hidden = false;
          }
          break;
        }
        case "bridge_request": {
          const statusEl = badge("pending", "warn");
          const outcome = el("div", { className: "tx-question-answer", hidden: true });
          bridgeMap.set(ev.id, { statusEl, outcome });
          turnBody.append(el(
            "div",
            { className: "tx-question" },
            el("div", { className: "tx-question-head" }, badge("Approval", "accent"), statusEl),
            el("div", { className: "tx-question-text", textContent: ev.title }),
            el("div", { className: "muted" }, ev.rows.map((row) => el("div", { textContent: `${row.label}: ${row.value}` })),
              el("div", { textContent: `Owner: ${ev.owner}` }), el("div", { textContent: `Reason: ${ev.reason}` })),
            outcome,
          ));
          break;
        }
        case "bridge_update": {
          const rec = bridgeMap.get(ev.id);
          if (rec === undefined) throw new Error(`update of unknown request ${ev.id}`);
          const next = bridgeBadge(ev.status);
          rec.statusEl.replaceWith(next);
          rec.statusEl = next;
          rec.outcome.textContent = ev.summary !== null ? ev.summary : "";
          rec.outcome.hidden = ev.summary === null;
          break;
        }
        case "approval": {
          const statusEl = badge("pending", "warn");
          const card = el(
            "div",
            { className: "tx-question" },
            el("div", { className: "tx-question-head" }, badge("Approval", "accent"), statusEl),
            el("div", { className: "tx-question-text", textContent: `${ev.summary} (R$ ${ev.amount.toFixed(2)})` }),
          );
          approvalsMap.set(ev.id, statusEl);
          turnBody.append(card);
          break;
        }
        case "approval_decided": {
          const statusEl = approvalsMap.get(ev.id);
          if (statusEl === undefined) throw new Error(`decision for unknown approval ${ev.id}`);
          const variants = { approved: "ok", denied: "err", timeout: "warn" };
          if (!(ev.status in variants)) throw new Error(`unexpected approval_decided status: ${ev.status}`);
          // decided_by is null on a timeout.
          statusEl.replaceWith(badge(ev.decided_by !== null ? `${ev.status} by ${ev.decided_by}` : ev.status, variants[ev.status]));
          break;
        }
        case "task": {
          let rec = taskStepsMap.get(ev.task_id);
          if (rec === undefined) {
            const kind = taskKind(ev.task_type);
            const desc = ev.description ? ev.description : ev.task_id;
            const whoEl = el("span", { className: "who", textContent: taskKindLabel(kind) });
            const whatEl = el("span", { className: "what", textContent: desc });
            const d = el("details", { className: "step" }, el("summary", null, whoEl, whatEl));
            rec = {
              details: d,
              whoEl,
              whatEl,
              preEl: null,
              outEl: null,
              lastSummary: null,
              kind,
              description: desc,
              status: ev.status,
              lastTool: ev.last_tool,
              lines: [],
              // Of a workflow: its name and the state of each agent by its number. Task events stored
              // before workflows were shown have neither field.
              workflowName: null,
              agents: new Map(),
            };
            taskStepsMap.set(ev.task_id, rec);
            turnBody.append(d);
          } else {
            if (ev.task_type !== null) {
              rec.kind = taskKind(ev.task_type);
              rec.whoEl.textContent = taskKindLabel(rec.kind);
            }
            if (ev.description) rec.description = ev.description;
            if (ev.last_tool !== null) rec.lastTool = ev.last_tool;
            if (ev.status !== null) rec.status = ev.status;
          }
          if (ev.workflow_name) rec.workflowName = ev.workflow_name;
          if (ev.workflow) for (const a of ev.workflow) rec.agents.set(a.index, a.state);
          // A workflow is listed by its name and its agents; any other task by its description and newest tool.
          let what = rec.description;
          if (rec.workflowName !== null) {
            what = rec.workflowName;
            if (rec.agents.size > 0) {
              const count = { running: 0, queued: 0, done: 0, failed: 0 };
              for (const state of rec.agents.values()) count[state] += 1;
              what += ` · ${workflowCounts(count)}`;
            }
          } else if (ev.phase !== "done" && rec.lastTool !== null) {
            what += ` (${rec.lastTool})`;
          }
          rec.whatEl.textContent = ev.phase === "done" && rec.status !== null ? `${what} · ${rec.status}` : what;
          if (rec.status === "failed" || rec.status === "killed") rec.details.classList.add("failed");
          const line = taskStepLine(ev);
          if (rec.lines.length === 0 || rec.lines[rec.lines.length - 1] !== line) {
            rec.lines.push(line);
            if (rec.preEl === null) {
              rec.preEl = el("pre");
              rec.details.append(rec.preEl);
            }
            rec.preEl.textContent = rec.lines.join("\n");
          }
          if (ev.phase === "done" && ev.summary) {
            if (rec.outEl === null) {
              rec.outEl = el("pre", { className: "out", textContent: ev.summary });
              rec.lastSummary = ev.summary;
              rec.details.append(rec.outEl);
            } else if (ev.summary !== rec.lastSummary) {
              rec.outEl.textContent = ev.summary;
              rec.lastSummary = ev.summary;
            }
          }
          break;
        }
        case "notice":
          turnBody.append(el("p", { className: "notice", textContent: ev.text }));
          break;
        case "note":
        case "retry":
          turnBody.append(el("p", { className: "muted", textContent: ev.text }));
          break;
        case "prompt":
          if (ev.agent) {
            turnBody.append(
              el(
                "details",
                { className: "step" },
                el("summary", null, el("span", { className: "who", textContent: "Task" }), el("span", { className: "what", textContent: ev.text.split("\n")[0] })),
                el("pre", { textContent: ev.text }),
              ),
            );
          }
          break;
        case "result": {
          const foot = el("div", { className: "tx-foot" }, el("span", { className: "mono", textContent: `Duration: ${fmtElapsed(ev.duration_ms)}` }));
          if (ev.interrupted) {
            const status = ev.continued ? badge("Continued", "muted") : badge("Stopped", "warn");
            if (!ev.continued) interrupted = status;
            foot.append(status);
          } else if (ev.is_error) {
            const detail = ev.errors !== null && ev.errors.length > 0 ? ev.errors.join("\n") : ev.result;
            turnBody.append(
              el(
                "div",
                { className: "failure" },
                el("strong", { textContent: `Error (${ev.subtype})` }),
                detail ? el("pre", { textContent: detail }) : null,
              ),
            );
          }
          turnBody.append(foot);
          break;
        }
        case "error":
          turnBody.append(el("div", { className: "failure" }, el("strong", { textContent: "Error" }), el("pre", { textContent: ev.message })));
          break;
        case "other":
          turnBody.append(el("div", { className: "muted mono", style: "font-size:.8rem", textContent: `(${ev.kind})` }));
          break;
        default:
          turnBody.append(el("div", { className: "failure" }, el("strong", { textContent: `Unknown event: ${ev.type}` }), el("pre", { textContent: JSON.stringify(ev, null, 2) })));
      }
    } catch (err) {
      console.error(err, ev);
      if (turnBody === null) ensureTurn("(Render error)", null);
      turnBody.append(el("div", { className: "failure" }, el("strong", { textContent: `Render error (${ev.type})` }), el("pre", { textContent: err.message })));
    }
  }

  return container;
}

async function renderHistory(seq, selectedId) {
  let activeId = selectedId;
  let sourceFilter = "";
  let userFilter = "";
  let queryFilter = "";
  let offset = 0;
  const pageLimit = 100;
  let conversations = [];
  let facetsLoaded = false;

  const sourceSelect = el("select", { "aria-label": "Filter by channel" }, el("option", { value: "", textContent: "All channels" }));
  const userSelect = el("select", { "aria-label": "Filter by user" }, el("option", { value: "", textContent: "All users" }));
  const searchInput = el("input", { type: "search", placeholder: "Search transcripts..." });
  const searchBtn = el("button", { type: "submit", className: "btn btn-ghost btn-sm", textContent: "Search" });
  const listScroll = el("div", { className: "list-scroll" });
  const detailHost = el("div");

  function syncSelectOptions(selectEl, allLabel, values, currentValue) {
    selectEl.replaceChildren(
      el("option", { value: "", textContent: allLabel }),
      ...values.map((v) => el("option", { value: v, textContent: v })),
    );
    selectEl.value = currentValue;
  }

  function drawConversationList(hasMore) {
    listScroll.replaceChildren();
    if (conversations.length === 0) {
      listScroll.append(el("div", { className: "empty-state", textContent: "No matching conversations." }));
      return;
    }
    for (const c of conversations) {
      const btn = el(
        "button",
        {
          type: "button",
          className: "list-btn",
          "aria-current": c.id === activeId ? "true" : "false",
          onClick: () => {
            activeId = c.id;
            history.replaceState(null, "", `#history/${encodeURIComponent(c.id)}`);
            drawConversationList(hasMore);
            loadTranscript(c.id);
          },
        },
        el(
          "div",
          { className: "list-btn-top" },
          el("span", { className: "list-btn-title", textContent: c.title }),
          c.running ? badge("running", "warn") : null,
        ),
        el(
          "div",
          { className: "list-btn-meta" },
          badge(c.source, "muted"),
          el("span", { textContent: c.user_name }),
          el("span", { textContent: "·" }),
          timeEl(c.last_activity_at),
        ),
        c.snippet !== null && c.snippet !== undefined && c.snippet !== ""
          ? el("div", { className: "list-btn-snippet", textContent: c.snippet })
          : null,
      );
      listScroll.append(btn);
    }
    if (hasMore && queryFilter === "") {
      const moreBtn = el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        style: "margin-top:6px",
        textContent: "Load more",
        onClick: () => runAction(moreBtn, async () => {
          offset += pageLimit;
          await loadList(true);
        }),
      });
      listScroll.append(moreBtn);
    }
  }

  async function loadList(append) {
    const params = new URLSearchParams();
    params.set("limit", String(pageLimit));
    if (sourceFilter !== "") params.set("source", sourceFilter);
    if (userFilter !== "") params.set("user", userFilter);
    if (queryFilter !== "") params.set("q", queryFilter);
    else if (offset > 0) params.set("offset", String(offset));

    const data = await api(`/api/admin/history?${params.toString()}`);
    if (seq !== renderSeq) return;
    if (!facetsLoaded) {
      syncSelectOptions(sourceSelect, "All channels", data.sources, sourceFilter);
      userSelect.replaceChildren(
        el("option", { value: "", textContent: "All users" }),
        ...data.users.map((u) => el("option", { value: u.id, textContent: u.name })),
      );
      userSelect.value = userFilter;
      facetsLoaded = true;
    }
    conversations = append ? conversations.concat(data.conversations) : data.conversations;
    drawConversationList(data.conversations.length === pageLimit);
  }

  async function loadTranscript(id) {
    detailHost.replaceChildren(el("div", { className: "card empty-state", textContent: "Loading transcript..." }));
    try {
      const data = await api(`/api/admin/history/${encodeURIComponent(id)}`);
      if (seq !== renderSeq) return;
      const c = data.conversation;
      const actions = [];
      if (data.running) {
        const stopBtn = el("button", {
          type: "button",
          className: "btn btn-danger btn-sm",
          textContent: "Stop turn",
          onClick: () => runAction(stopBtn, async () => {
            await api(`/api/admin/turns/${encodeURIComponent(c.id)}/stop`, { method: "POST" });
            showOk("Stop requested.");
            await loadTranscript(c.id);
          }),
        });
        actions.push(stopBtn);
      }
      actions.push(el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Refresh", onClick: () => loadTranscript(c.id) }));
      actions.push(el("a", { href: `/c/${encodeURIComponent(c.id)}`, target: "_blank", rel: "noopener", className: "btn btn-ghost btn-sm ext", textContent: "Open in chat" }));

      detailHost.replaceChildren(
        el(
          "section",
          { className: "card" },
          el(
            "div",
            { className: "card-head" },
            el(
              "div",
              null,
              el("h2", { textContent: c.title }),
              el(
                "div",
                { className: "badge-row", style: "margin-top:6px" },
                badge(c.source, "accent"),
                badge(c.user_name, "muted"),
                badge(c.model, "muted"),
                data.running ? badge("running", "warn") : null,
                stampEl(c.created_at),
              ),
            ),
            el("div", { className: "head-actions" }, actions),
          ),
          el("div", { className: "card-body" }, buildTranscript(c.id, data.events)),
        ),
      );
    } catch (err) {
      showError(err);
    }
  }

  const filterForm = el(
    "form",
    {
      className: "list-controls",
      onSubmit: (e) => {
        e.preventDefault();
        queryFilter = searchInput.value.trim();
        offset = 0;
        runAction(searchBtn, () => loadList(false));
      },
    },
    el("div", { className: "field" }, sourceSelect),
    el("div", { className: "field" }, userSelect),
    el(
      "div",
      { style: "display:flex;gap:6px" },
      el("div", { className: "field", style: "flex:1" }, searchInput),
      searchBtn,
    ),
  );

  sourceSelect.addEventListener("change", () => {
    sourceFilter = sourceSelect.value;
    offset = 0;
    runAction(null, () => loadList(false));
  });
  userSelect.addEventListener("change", () => {
    userFilter = userSelect.value;
    offset = 0;
    runAction(null, () => loadList(false));
  });
  searchInput.addEventListener("search", () => {
    if (searchInput.value.trim() === "" && queryFilter !== "") {
      queryFilter = "";
      offset = 0;
      runAction(null, () => loadList(false));
    }
  });

  view.replaceChildren(
    pageHead("History", "Every conversation on every channel, turn by turn.", null, null),
    el(
      "div",
      { className: "split split-wide" },
      el("section", { className: "card list-panel" }, filterForm, listScroll),
      detailHost,
    ),
  );

  await loadList(false);
  if (seq !== renderSeq) return;

  if (activeId !== null) {
    await loadTranscript(activeId);
  } else if (conversations.length > 0) {
    activeId = conversations[0].id;
    drawConversationList(conversations.length === pageLimit);
    await loadTranscript(activeId);
  } else {
    detailHost.replaceChildren(el("div", { className: "card empty-state", textContent: "Select a conversation to view its transcript." }));
  }
}

// ============================================================
// Section 8: #schedule (the cron channel and its jobs)
// ============================================================

async function renderSchedule(seq) {
  const [data, modelRes, namesData, skillsData, { cfg, roles, st }] = await Promise.all([
    api("/api/admin/cron"),
    fetchModelsOptional(),
    api("/api/admin/user-names"),
    api("/api/admin/skills"),
    loadChannelPage(),
  ]);
  if (seq !== renderSeq) return;
  runTeardowns();

  const formHost = el("div");

  function openJobForm(existing) {
    const isEdit = existing !== null;
    const nameInput = el("input", { type: "text", id: "c-name", required: true, value: isEdit ? existing.name : "" });
    const kindSelect = el(
      "select",
      { id: "c-kind" },
      ["cron", "interval", "once"].map((k) => el("option", { value: k, textContent: k })),
    );
    kindSelect.value = isEdit ? existing.kind : "cron";

    const schedLabel = el("label", { for: "c-sched", textContent: "Cron expression (5 fields)" });
    const schedInput = el("input", {
      type: "text",
      id: "c-sched",
      className: "mono",
      value: isEdit && existing.schedule_expr !== null ? existing.schedule_expr : "",
      placeholder: "0 8 * * *",
    });
    const schedField = el("div", { className: "field" }, schedLabel, schedInput);

    const runAtInput = el("input", {
      type: "text",
      id: "c-runat",
      className: "mono",
      value: isEdit && existing.run_at !== null ? existing.run_at : "",
      placeholder: "2026-12-03T18:00:00",
    });
    const runAtField = el("div", { className: "field" }, el("label", { for: "c-runat", textContent: "Run at (ISO timestamp)" }), runAtInput);

    function syncKindFields() {
      const k = kindSelect.value;
      if (k === "once") {
        schedField.hidden = true;
        runAtField.hidden = false;
      } else {
        schedField.hidden = false;
        runAtField.hidden = true;
        schedLabel.textContent = k === "cron" ? "Cron expression (5 fields)" : "Interval (minutes)";
        schedInput.placeholder = k === "cron" ? "0 8 * * *" : "30";
      }
    }
    kindSelect.addEventListener("change", syncKindFields);
    syncKindFields();

    const targetInput = el("input", {
      type: "text",
      id: "c-target",
      value: isEdit ? existing.deliver_chat_id : "",
      placeholder: data.default_target !== null ? `Default (${data.default_target})` : "<chat_id> or <chat_id>:<topic_id>",
    });
    const modelPick = modelPicker(modelRes.models, isEdit && existing.model !== null ? existing.model : "", { placeholder: `Default (${data.default_model})` });
    const modelInput = modelPick.input;
    // A new job always has an owner; "no owner" exists only for a job whose owner was deleted or cleared.
    const ownerSelect = el(
      "select",
      { id: "c-owner" },
      isEdit ? el("option", { value: "", textContent: "No owner (runs as system)" }) : null,
      namesData.users.map((u) => el("option", { value: u.id, textContent: u.name })),
    );
    ownerSelect.value = isEdit ? (existing.owner_user_id !== null ? existing.owner_user_id : "") : me.id;
    const promptInput = el("textarea", { id: "c-prompt", required: true, value: isEdit ? existing.prompt : "" });
    // The skills the harness loads into the prompt, in this order; a pill appends one.
    const skillsInput = el("input", {
      type: "text",
      id: "c-skills",
      className: "mono",
      value: isEdit ? existing.skills.join(", ") : "",
      placeholder: "none",
    });
    const jobSkills = () => skillsInput.value.split(",").map((n) => n.trim()).filter((n) => n !== "");
    const skillPills = el(
      "div",
      { className: "badge-row", style: "margin-top:6px" },
      skillsData.skills.filter((sk) => sk.enabled).map((sk) => el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: sk.name,
        title: sk.description !== null ? sk.description : "",
        onClick: () => {
          const names = jobSkills();
          if (!names.includes(sk.name)) skillsInput.value = [...names, sk.name].join(", ");
        },
      })),
    );

    const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: isEdit ? "Save job" : "Create job" });
    const form = el(
      "form",
      {
        className: "card",
        onSubmit: (e) => {
          e.preventDefault();
          runAction(saveBtn, async () => {
            const kind = kindSelect.value;
            const schedVal = kind === "once" ? null : trimOrNull(schedInput.value);
            const runAtVal = kind === "once" ? trimOrNull(runAtInput.value) : null;
            if (isEdit) {
              const body = {
                name: nameInput.value.trim(),
                kind,
                prompt: promptInput.value.trim(),
                model: modelInput.value.trim(), // empty string clears custom model back to cron profile default
                skills: jobSkills(),
              };
              if (schedVal !== null) body.schedule_expr = schedVal;
              if (runAtVal !== null) body.run_at = runAtVal;
              body.deliver_chat_id = targetInput.value.trim(); // empty string resets to default target
              body.owner_user_id = ownerSelect.value; // empty string clears the owner
              await api(`/api/admin/cron/${encodeURIComponent(existing.id)}`, { method: "PUT", body });
              showOk(`Updated job "${body.name}".`);
            } else {
              const body = {
                name: nameInput.value.trim(),
                kind,
                prompt: promptInput.value.trim(),
                schedule_expr: schedVal,
                run_at: runAtVal,
                deliver_chat_id: trimOrNull(targetInput.value),
                model: trimOrNull(modelInput.value),
                owner_user_id: ownerSelect.value,
                skills: jobSkills(),
              };
              await api("/api/admin/cron", { method: "POST", body });
              showOk(`Created job "${body.name}".`);
            }
            await renderSchedule(seq);
          });
        },
      },
      el("div", { className: "card-head" }, el("h2", { textContent: isEdit ? `Edit job: ${existing.name}` : "Add job" })),
      el(
        "div",
        { className: "card-body form-grid" },
        el("div", { className: "field" }, el("label", { for: "c-name", textContent: "Name" }), nameInput),
        el("div", { className: "field" }, el("label", { for: "c-kind", textContent: "Kind" }), kindSelect),
        schedField,
        runAtField,
        el("div", { className: "field" }, el("label", { for: "c-target", textContent: "Deliver target" }), targetInput),
        el("div", { className: "field" }, el("label", { for: "c-owner", textContent: "Owner (the job runs as this user)" }), ownerSelect),
        field("Model", modelPick.node, { help: "Blank: the job runs on the main role set under Model and effort below. A model named here overrides it for this job." }),
        el("div", { className: "field full" }, el("label", { for: "c-skills", textContent: "Skills loaded before the prompt, in order (comma-separated)" }), skillsInput, skillPills),
        el("div", { className: "field full" }, el("label", { for: "c-prompt", textContent: "Prompt (this job's parameters; the procedure lives in its skills)" }), promptInput),
      ),
      el(
        "div",
        { className: "card-foot" },
        el("button", { type: "button", className: "btn btn-ghost", textContent: "Cancel", onClick: () => formHost.replaceChildren() }),
        saveBtn,
      ),
    );
    formHost.replaceChildren(form);
    nameInput.focus();
  }

  let tableBody;
  if (data.jobs.length === 0) {
    tableBody = el("div", { className: "empty-state", textContent: "No job yet. Add one here, or ask Pris in a chat to do something on a schedule: it creates the job itself." });
  } else {
    const rows = data.jobs.map((job) => {
      const enabled = Boolean(job.enabled);
      const toggleBtn = el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: enabled ? "Disable" : "Enable",
        onClick: () => runAction(toggleBtn, async () => {
          await api(`/api/admin/cron/${encodeURIComponent(job.id)}`, { method: "PUT", body: { enabled: !enabled } });
          showOk(`${enabled ? "Disabled" : "Enabled"} job "${job.name}".`);
          await renderSchedule(seq);
        }),
      });
      const runBtn = el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        disabled: !data.scheduler_running || job.running,
        textContent: job.running ? "Running" : "Run now",
        onClick: () => runAction(runBtn, async () => {
          await api(`/api/admin/cron/${encodeURIComponent(job.id)}/run`, { method: "POST" });
          showOk(`Started job "${job.name}".`);
          await renderSchedule(seq);
        }),
      });
      const delBtn = el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        textContent: "Delete",
        onClick: () => {
          if (!confirm(`Delete cron job "${job.name}"?`)) return;
          runAction(delBtn, async () => {
            await api(`/api/admin/cron/${encodeURIComponent(job.id)}`, { method: "DELETE" });
            showOk(`Deleted job "${job.name}".`);
            await renderSchedule(seq);
          });
        },
      });

      const schedText = job.kind === "once"
        ? (job.run_at !== null ? fmtTime(Date.parse(job.run_at) / 1000).slice(0, 16) : "—")
        : (job.kind === "interval" ? `every ${job.schedule_expr}m` : job.schedule_expr);

      return el(
        "tr",
        null,
        el(
          "td",
          null,
          el(
            "div",
            { className: "badge-row" },
            el("strong", { textContent: job.name }),
            job.running ? badge("running", "warn") : null,
            job.model !== null ? badge(job.model, "muted") : null,
            ...job.skills.map((name) => badge(name, "muted")),
          ),
        ),
        el("td", null, job.owner_name !== null ? job.owner_name : el("span", { className: "muted", textContent: "none" })),
        el("td", null, enabled ? badge("enabled", "ok") : badge("disabled", "muted")),
        el("td", { className: "mono", title: job.kind === "once" && job.run_at !== null ? job.run_at : null }, `${job.kind}: ${schedText}`),
        el("td", { className: "mono", textContent: job.deliver_chat_id }),
        el("td", null, timeEl(job.next_run_at)),
        el(
          "td",
          null,
          job.last_status !== null
            ? el("div", { className: "badge-row" }, stateBadge(job.last_status), timeEl(job.last_run_at))
            : el("span", { className: "muted", textContent: "Never" }),
        ),
        el(
          "td",
          { className: "actions" },
          el(
            "div",
            { className: "actions-inner" },
            toggleBtn,
            runBtn,
            el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Edit", onClick: () => openJobForm(job) }),
            delBtn,
          ),
        ),
      );
    });
    tableBody = el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "admin-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { textContent: "Job" }),
            el("th", { textContent: "Owner" }),
            el("th", { textContent: "State" }),
            el("th", { textContent: "Schedule" }),
            el("th", { textContent: "Target" }),
            el("th", { textContent: "Next run" }),
            el("th", { textContent: "Last run" }),
            el("th", { className: "actions", textContent: "Actions" }),
          ),
        ),
        el("tbody", null, rows),
      ),
    );
  }

  const enabled = el("input", { type: "checkbox", checked: cfg.cron.enabled });
  const behavior = channelBehavior("cron", roles, { model: "A job that names a model of its own runs on that instead of the main role." });
  const settings = settingsForm(
    [
      panel(
        "Scheduler",
        { depth: 0, restart: true },
        check(enabled, "Run scheduled jobs", { note: "Off: no job runs. The jobs are kept and run again once it is back on. It needs the Telegram bot, which delivers the answers." }),
      ),
      ...behavior.panels,
    ],
    () => saveChannelPage({ cron: { enabled: enabled.checked }, channels: { cron: behavior.read() } }),
    () => renderSchedule(seq),
  );

  view.replaceChildren(
    pageHead(
      "Schedule",
      "Jobs that start a turn on a schedule and deliver the answer to a Telegram chat. Pris adds jobs itself when asked in a chat; this page lists and edits all of them.",
      [...channelStateBadges(st.channels.cron), data.enabled && !data.scheduler_running ? badge("scheduler stopped", "warn") : null],
      [
        el("button", { type: "button", className: "btn btn-ghost", textContent: "Refresh", onClick: () => navigate() }),
        el("button", { type: "button", className: "btn btn-primary", textContent: "Add job", onClick: () => openJobForm(null) }),
      ],
    ),
    el(
      "div",
      { className: "stack" },
      modelListNotice(modelRes),
      formHost,
      el("section", { className: "card" }, el("div", { className: "card-head" }, el("h2", { textContent: "Jobs" })), tableBody),
      settings,
    ),
  );
}

// ============================================================
// Section 9: #inbox
// ============================================================

// The uncommitted brain changes that wait for a decision: [{path, status}]. Their number shows on the nav link.
// Every page that lists brain files loads them, to mark the files they belong to.
async function loadPending() {
  const { files } = await api("/api/admin/inbox");
  const count = document.getElementById("inbox-count");
  count.textContent = String(files.length);
  count.hidden = files.length === 0;
  return files;
}

// The mark of an item with uncommitted changes, for its list row and its open file. files: the item's pending files.
function pendingBadge(files) {
  if (files.length === 0) return null;
  return badge(files.length === 1 ? files[0].status : `${files.length} changes`, "pending");
}

function pendingNotice(files) {
  if (files.length === 0) return null;
  return el(
    "div",
    { className: "inline-notice notice-pending" },
    files.length === 1 ? "An uncommitted change is live here and waits for approval. " : `${files.length} uncommitted changes are live here and wait for approval. `,
    el("a", { href: `#inbox/${encodeURIComponent(files[0].path)}`, textContent: "Review in Inbox" }),
    ".",
  );
}

// The uncommitted changes of the brain: what turns and reflection changed since the last commit. Each one is
// already in effect; committing keeps it, discarding puts the committed version back.
async function renderInbox(seq, param) {
  const STATUS_VARIANT = { new: "ok", modified: "accent", deleted: "err" };
  let files = [];
  // #inbox/<path> opens that file; a path that is no longer pending opens the first one.
  let selectedPath = param;
  const checked = new Set();
  let closeDetail = () => {};

  const listScroll = el("div", { className: "list-scroll" });
  const detailHost = el("div");
  const allCheck = el("input", { type: "checkbox", "aria-label": "Select all" });
  const commitSel = el("button", { type: "button", className: "btn btn-primary btn-sm", textContent: "Commit selected" });
  const discardSel = el("button", { type: "button", className: "btn btn-danger btn-sm", textContent: "Discard selected" });

  function syncControls() {
    allCheck.checked = files.length > 0 && checked.size === files.length;
    allCheck.indeterminate = checked.size > 0 && checked.size < files.length;
    commitSel.disabled = checked.size === 0;
    discardSel.disabled = checked.size === 0;
  }

  // The rows of the list, in the order of the files: the pending files of one skill
  // (skills/<category>/<name>/...) are one row, named …<category>/<name>; any other file is a row of its own.
  // name is what a file is called inside its row.
  function rows() {
    const out = [];
    const bySkill = new Map();
    for (const f of files) {
      const m = /^skills\/([^/]+)\/([^/]+)\/(.+)$/.exec(f.path);
      if (m === null || !Object.hasOwn(SKILL_CATEGORIES, m[1])) {
        out.push({ label: f.path, title: f.path, files: [{ ...f, name: f.path }] });
        continue;
      }
      const dir = `${m[1]}/${m[2]}`;
      let row = bySkill.get(dir);
      if (row === undefined) {
        row = { label: `…${dir}`, title: `skills/${dir}/`, files: [] };
        bySkill.set(dir, row);
        out.push(row);
      }
      row.files.push({ ...f, name: m[3] });
    }
    return out;
  }

  function checkBox(paths, label) {
    const on = paths.filter((p) => checked.has(p)).length;
    const box = el("input", { type: "checkbox", checked: on === paths.length, "aria-label": `Select ${label}` });
    box.indeterminate = on > 0 && on < paths.length;
    box.addEventListener("change", () => {
      for (const p of paths) if (box.checked) checked.add(p); else checked.delete(p);
      drawList();
    });
    return box;
  }

  function drawList() {
    listScroll.replaceChildren();
    if (files.length === 0) listScroll.append(el("div", { className: "empty-state", textContent: "Nothing uncommitted." }));
    for (const row of rows()) {
      const paths = row.files.map((f) => f.path);
      const single = row.files.length === 1;
      const statuses = new Set(row.files.map((f) => f.status));
      const first = row.files[0];
      let mark;
      if (single) mark = badge(first.status, STATUS_VARIANT[first.status]);
      else if (statuses.size === 1) mark = badge(`${row.files.length} ${first.status}`, STATUS_VARIANT[first.status]);
      else mark = badge(`${row.files.length} changes`, "pending");
      // The row of the open file lists its files under it; a row of one file is that file.
      const open = paths.includes(selectedPath);
      listScroll.append(
        el(
          "div",
          { className: "inbox-row" },
          checkBox(paths, row.title),
          el(
            "button",
            { type: "button", className: "list-btn", title: row.title, "aria-current": open && single ? "true" : "false", "aria-expanded": single ? null : String(open), onClick: () => openFile(first.path) },
            el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title mono", textContent: row.label }), mark),
          ),
        ),
      );
      if (single || !open) continue;
      for (const f of row.files) {
        listScroll.append(
          el(
            "div",
            { className: "inbox-row inbox-file" },
            checkBox([f.path], f.path),
            el(
              "button",
              { type: "button", className: "list-btn", title: f.path, "aria-current": f.path === selectedPath ? "true" : "false", onClick: () => openFile(f.path) },
              el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title mono", textContent: f.name }), badge(f.status, STATUS_VARIANT[f.status])),
            ),
          ),
        );
      }
    }
    syncControls();
  }

  async function reload() {
    const before = files.map((f) => f.path);
    files = await loadPending();
    if (seq !== renderSeq) return;
    const paths = new Set(files.map((f) => f.path));
    for (const p of [...checked]) if (!paths.has(p)) checked.delete(p);
    if (!paths.has(selectedPath)) {
      // A decided change makes way for the one after it, so a review runs down the list.
      const next = before.slice(before.indexOf(selectedPath) + 1).find((path) => paths.has(path));
      selectedPath = next !== undefined ? next : (files.length > 0 ? files[0].path : null);
    }
    if (selectedPath !== null) {
      await openFile(selectedPath);
    } else {
      closeDetail();
      closeDetail = () => {};
      detailHost.replaceChildren();
      drawList();
    }
  }

  const commit = (btn, paths) => runAction(btn, async () => {
    const res = await api("/api/admin/inbox/commit", { method: "POST", body: { paths } });
    showOk(`Committed ${res.files.length} file${res.files.length === 1 ? "" : "s"} (${res.commit.slice(0, 7)}).`);
    await reload();
  });
  const discard = (btn, paths) => {
    const what = paths.length === 1 ? `the change to "${paths[0]}"` : `${paths.length} changes`;
    if (!confirm(`Discard ${what}? The committed version comes back; the discarded change is kept as a patch in data/brain-archive/.`)) return;
    runAction(btn, async () => {
      const res = await api("/api/admin/inbox/discard", { method: "POST", body: { paths } });
      showOk(`Discarded ${res.discarded.length} change${res.discarded.length === 1 ? "" : "s"}. Patch: ${res.archive}`);
      await reload();
    });
  };
  commitSel.onclick = () => commit(commitSel, [...checked]);
  discardSel.onclick = () => discard(discardSel, [...checked]);
  allCheck.addEventListener("change", () => {
    checked.clear();
    if (allCheck.checked) for (const f of files) checked.add(f.path);
    drawList();
  });

  async function openFile(path) {
    selectedPath = path;
    drawList();
    const f = await api(`/api/admin/inbox/file?path=${encodeURIComponent(path)}`);
    if (seq !== renderSeq || selectedPath !== path) return;
    closeDetail();
    closeDetail = () => {};

    const discardBtn = el("button", { type: "button", className: "btn btn-danger", textContent: "Discard", onClick: () => discard(discardBtn, [path]) });
    const commitBtn = el("button", { type: "button", className: "btn btn-primary", textContent: "Commit" });
    let body;
    if (f.binary) {
      body = el("div", { className: "empty-state", textContent: "Binary file: no diff to show." });
      commitBtn.onclick = () => commit(commitBtn, [path]);
    } else if (f.status === "deleted") {
      body = renderDiffPre(f.before.replace(/\n$/, "").split("\n").map((line) => `-${line}`).join("\n"));
      commitBtn.onclick = () => commit(commitBtn, [path]);
    } else {
      // The right pane is editable: Commit keeps what it shows, so a change can be trimmed before it is kept.
      const diff = createDiffView(f.status === "new" ? "" : f.before, f.after, f.status === "new" ? "Nothing committed" : "Committed", "Uncommitted");
      body = diff.root;
      closeDetail = diff.destroy;
      commitBtn.onclick = () => {
        const text = diff.getText();
        if (text === f.after) { commit(commitBtn, [path]); return; }
        runAction(commitBtn, async () => {
          const res = await api("/api/admin/inbox/file", { method: "PUT", body: { path, content: text } });
          showOk(`Committed ${path} as edited (${res.commit.slice(0, 7)}).`);
          await reload();
        });
      };
      queueMicrotask(diff.layout);
    }
    detailHost.replaceChildren(
      el(
        "section",
        { className: "card inbox-detail" },
        el(
          "div",
          { className: "card-head" },
          el("div", { className: "badge-row" }, el("h2", { className: "mono", textContent: path }), badge(f.status, STATUS_VARIANT[f.status])),
          el("div", { className: "head-actions" }, discardBtn, commitBtn),
        ),
        el("div", { className: "card-body" }, body),
      ),
    );
  }

  // Reflection runs in the background and leaves its edits here: while one runs the button waits and the list
  // reloads when it ends.
  // Disabled until syncReflect has read whether a reflection runs.
  const reflectBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Reflect now", disabled: true });
  let reflectTimer = null;
  registerTeardown(() => clearInterval(reflectTimer));

  async function syncReflect() {
    const running = (await api("/api/admin/reflection")).running;
    if (seq !== renderSeq) return;
    reflectBtn.disabled = running;
    reflectBtn.textContent = running ? "Reflecting…" : "Reflect now";
    if (running && reflectTimer === null) {
      reflectTimer = setInterval(() => syncReflect().catch(showError), 5000);
    }
    if (!running && reflectTimer !== null) {
      clearInterval(reflectTimer);
      reflectTimer = null;
      await reload();
    }
  }

  reflectBtn.onclick = async () => {
    await runAction(reflectBtn, () => api("/api/admin/reflection/run", { method: "POST" }));
    // runAction hands the button back enabled; it stays disabled until syncReflect reads the running state.
    reflectBtn.disabled = true;
    await syncReflect().catch(showError);
  };

  view.replaceChildren(
    pageHead("Inbox", "What turns and reflection changed in the brain since the last commit. Each change is already live: commit keeps it, discard puts the committed version back.", null, reflectBtn),
    el(
      "div",
      { className: "split split-wide" },
      el(
        "section",
        { className: "card list-panel" },
        el("div", { className: "list-controls inbox-actions" }, el("label", { className: "check-field" }, allCheck, el("span", { textContent: "All" })), commitSel, discardSel),
        listScroll,
      ),
      detailHost,
    ),
  );
  await reload();
  await syncReflect();
}

// ============================================================
// Section 9b: #doctor (prompt audit triage and batch fixes)
// ============================================================

async function loadDoctorCount() {
  const data = await api("/api/admin/doctor");
  const count = document.getElementById("doctor-count");
  const latest = data.runs.length > 0 ? data.runs[0] : null;
  const open = latest === null ? 0 : (latest.counts.by_status.open + latest.counts.by_status.queued);
  count.textContent = String(open);
  count.hidden = open === 0;
  return latest;
}

async function renderDoctor(seq, param) {
  const SEV_META = {
    error: { label: "Error", variant: "err" },
    warn: { label: "Warn", variant: "warn" },
    info: { label: "Info", variant: "accent" },
    ship: { label: "Ship", variant: "ok" },
  };
  const STATUS_META = {
    open: { label: "open", variant: "muted" },
    queued: { label: "queued", variant: "pending" },
    applying: { label: "applying", variant: "warn" },
    applied: { label: "applied", variant: "ok" },
    ignored: { label: "ignored", variant: "muted" },
    failed: { label: "failed", variant: "err" },
  };

  let initRunId = null;
  let initFindingId = null;
  if (param !== null && param !== "") {
    const parts = param.split("/");
    initRunId = parts[0] || null;
    initFindingId = parts[1] || null;
  }

  let runs = [];
  let run = null;
  let counts = null;
  let suppressionsCount = 0;
  let auditRunning = null;
  let selectedId = initFindingId;
  let statusFilter = "active";
  let severityFilter = "all";
  let searchText = "";
  let showSuppressions = false;
  let pollTimer = null;
  let activeNoteFlush = null;
  const checkedIds = new Set();
  const expandedGroups = new Set();

  registerTeardown(() => {
    clearInterval(pollTimer);
    pollTimer = null;
  });

  const runSelect = el("select", { name: "doctor_run", className: "doctor-run-select", "aria-label": "Audit run" });
  const supBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Suppressions" });
  const auditBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Run audit" });
  const applyBtn = el("button", { type: "button", className: "btn btn-primary btn-sm", textContent: "Apply queued (0)", disabled: true });

  const statusChipsHost = el("div", { className: "doctor-chips" });
  const sevChipsHost = el("div", { className: "doctor-chips" });
  const searchInput = el("input", { type: "search", name: "doctor_search", className: "doctor-search", placeholder: "Filter by file, title, #number, check…", "aria-label": "Filter findings" });
  const allCheck = el("input", { type: "checkbox", "aria-label": "Select all visible findings" });
  const toggleGroupsBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm doctor-expand-btn", textContent: "Expand all" });
  const bulkQueueBtn = el("button", { type: "button", className: "btn btn-primary btn-sm", textContent: "Queue" });
  const bulkIgnoreBtn = el("button", { type: "button", className: "btn btn-danger btn-sm", textContent: "Ignore" });
  const bulkReopenBtn = el("button", { type: "button", className: "btn btn-sm", textContent: "Reopen" });
  const bulkSuppressBox = el("input", { type: "checkbox", checked: true, "aria-label": "Suppress ignored findings in future audits" });
  const bulkSuppressLabel = el("label", { className: "check-field doctor-bulk-sup" }, bulkSuppressBox, el("span", { textContent: "Suppress" }));
  const batchesHost = el("div");
  const supHost = el("div");
  const listScroll = el("div", { className: "list-scroll" });
  const listCountEl = el("div", { className: "muted doctor-list-count" });
  const detailHost = el("div");
  const budgetHost = el("div");
  const mainBody = el("div", { className: "stack" });

  function updateNavCount() {
    const badgeEl = document.getElementById("doctor-count");
    if (counts === null) return;
    const active = counts.by_status.open + counts.by_status.queued;
    badgeEl.textContent = String(active);
    badgeEl.hidden = active === 0;
  }

  function isActiveFinding(f) {
    return f.status !== "applied" && f.status !== "ignored";
  }

  function matchesStatus(f) {
    if (statusFilter === "all") return true;
    if (statusFilter === "active") return isActiveFinding(f);
    return f.status === statusFilter;
  }

  function findingGroupInfo(file) {
    let m = /^brain\/skills\/([^/]+)\/([^/]+)\/(.+)$/.exec(file);
    if (m !== null && Object.hasOwn(SKILL_CATEGORIES, m[1])) {
      return {
        key: `brain-skill:${m[1]}/${m[2]}`,
        label: `…${m[1]}/${m[2]}`,
        title: `brain/skills/${m[1]}/${m[2]}/`,
        subpath: m[3],
      };
    }
    m = /^src\/skills\/([^/]+)\/(.+)$/.exec(file);
    if (m !== null) {
      return {
        key: `src-skill:${m[1]}`,
        label: `…src/skills/${m[1]}`,
        title: `src/skills/${m[1]}/`,
        subpath: m[2],
      };
    }
    return {
      key: `file:${file}`,
      label: file,
      title: file,
      subpath: "",
    };
  }

  function groupedFindings() {
    if (run === null) return [];
    const q = searchText.trim().toLowerCase();
    const groups = [];
    const byKey = new Map();
    for (const f of run.findings) {
      if (!matchesStatus(f)) continue;
      if (severityFilter !== "all" && f.severity !== severityFilter) continue;
      if (q !== "") {
        const hay = `#${f.number} check ${f.check} c${f.check} ${f.file} ${f.title} ${f.evidence} ${f.suggestion} ${f.note}`.toLowerCase();
        if (!hay.includes(q)) continue;
      }
      const info = findingGroupInfo(f.file);
      let g = byKey.get(info.key);
      if (g === undefined) {
        g = { key: info.key, label: info.label, title: info.title, items: [] };
        byKey.set(info.key, g);
        groups.push(g);
      }
      g.items.push({ finding: f, subpath: info.subpath });
    }
    return groups;
  }

  function filteredFindings() {
    return groupedFindings().flatMap((g) => g.items.map((x) => x.finding));
  }

  function nextVisibleId(beforeVisible, afterId, preferOpen) {
    const after = filteredFindings();
    if (after.length === 0) return null;
    const afterMap = new Map(after.map((f) => [f.id, f]));
    const idx = beforeVisible.findIndex((f) => f.id === afterId);
    const ordered = idx >= 0
      ? [...beforeVisible.slice(idx + 1), ...beforeVisible.slice(0, idx)]
      : beforeVisible;
    if (preferOpen) {
      for (const f of ordered) {
        const cur = afterMap.get(f.id);
        if (cur !== undefined && cur.status === "open") return cur.id;
      }
    }
    for (const f of ordered) {
      if (afterMap.has(f.id)) return f.id;
    }
    const firstOpen = preferOpen ? after.find((f) => f.status === "open") : undefined;
    return firstOpen !== undefined ? firstOpen.id : after[0].id;
  }

  function hasRunningBatch() {
    return run !== null && run.batches.some((b) => b.status === "running");
  }

  function syncTopBar() {
    supBtn.textContent = showSuppressions ? `Back to findings` : `Suppressions (${suppressionsCount})`;
    const queuedCount = counts === null ? 0 : counts.by_status.queued;
    const applying = hasRunningBatch();
    applyBtn.textContent = applying ? "Applying batch…" : `Apply queued (${queuedCount})`;
    applyBtn.disabled = applying || queuedCount === 0 || run === null;
    auditBtn.disabled = auditRunning !== null;
    auditBtn.textContent = auditRunning !== null ? "Audit running…" : "Run audit";
    updateNavCount();

    const shouldPoll = applying || auditRunning !== null;
    if (shouldPoll && pollTimer === null) {
      pollTimer = setInterval(() => pollStatus().catch(showError), 4000);
    } else if (!shouldPoll && pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  async function pollStatus() {
    const wasAuditing = auditRunning !== null;
    const wasApplying = hasRunningBatch();
    const before = filteredFindings();
    if (run !== null) {
      const data = await api(`/api/admin/doctor/runs/${encodeURIComponent(run.id)}`);
      if (seq !== renderSeq) return;
      run = data.run;
      counts = data.counts;
      suppressionsCount = data.suppressions_count;
      auditRunning = data.audit_running;
    } else {
      const data = await api("/api/admin/doctor");
      if (seq !== renderSeq) return;
      runs = data.runs;
      suppressionsCount = data.suppressions_count;
      auditRunning = data.audit_running;
    }
    if (wasAuditing && auditRunning === null) {
      await loadAll(null, null);
      showOk("Prompt doctor audit finished.");
      return;
    }
    if (wasApplying && !hasRunningBatch()) {
      await loadPending();
      const latest = run.batches[0];
      if (latest !== undefined && latest.status === "done") {
        showOk("Batch applied. Review brain edits in Inbox.");
      } else if (latest !== undefined) {
        showBanner("error", `Batch ended with status: ${latest.status}${latest.error ? ` (${latest.error})` : ""}`);
      }
    }
    const visible = filteredFindings();
    if (selectedId !== null && !visible.some((f) => f.id === selectedId)) {
      selectedId = nextVisibleId(before, selectedId, true);
    }
    syncTopBar();
    drawBatches();
    drawFilters();
    drawList();
    await openFinding(selectedId, { keepScroll: true });
  }

  function drawBatches() {
    batchesHost.replaceChildren();
    if (run === null && auditRunning === null) return;
    const items = [];
    if (auditRunning !== null) {
      items.push(el(
        "span",
        { className: "doctor-batch-item" },
        badge("audit running", "warn"),
        el("a", { href: `#history/${encodeURIComponent(auditRunning)}`, textContent: "View live turn" }),
      ));
    }
    if (run !== null && run.batches.length > 0) {
      for (const b of run.batches.slice(0, 4)) {
        const variant = b.status === "done" ? "ok" : b.status === "running" ? "warn" : "err";
        items.push(el(
          "span",
          { className: "doctor-batch-item" },
          badge(`batch ${b.id}: ${b.status}`, variant),
          el("span", { className: "muted", textContent: `${b.finding_ids.length} item${b.finding_ids.length === 1 ? "" : "s"}` }),
          el("a", { href: `#history/${encodeURIComponent(b.conversation_id)}`, textContent: "Turn" }),
          b.status === "done" ? el("a", { href: "#inbox", textContent: "Inbox" }) : null,
        ));
      }
    }
    if (items.length === 0) return;
    batchesHost.append(el("div", { className: "doctor-batches" }, items));
  }

  function syncSelectionAfterFilter() {
    const visible = filteredFindings();
    if (selectedId !== null && visible.some((f) => f.id === selectedId)) return;
    const firstOpen = visible.find((f) => f.status === "open");
    selectedId = firstOpen !== undefined ? firstOpen.id : (visible.length > 0 ? visible[0].id : null);
    if (selectedId !== null) {
      const target = visible.find((f) => f.id === selectedId);
      if (target !== undefined) expandedGroups.add(findingGroupInfo(target.file).key);
    }
    openFinding(selectedId, { keepScroll: true }).catch(showError);
  }

  function drawFilters() {
    statusChipsHost.replaceChildren();
    sevChipsHost.replaceChildren();
    if (counts === null || run === null) return;

    const activeCount = counts.by_status.open + counts.by_status.queued + counts.by_status.applying + counts.by_status.failed;
    const statusDefs = [
      ["active", `Active (${activeCount})`],
      ["open", `Open (${counts.by_status.open})`],
      ["queued", `Queued (${counts.by_status.queued})`],
    ];
    if (counts.by_status.applying > 0 || statusFilter === "applying") statusDefs.push(["applying", `Applying (${counts.by_status.applying})`]);
    if (counts.by_status.failed > 0 || statusFilter === "failed") statusDefs.push(["failed", `Failed (${counts.by_status.failed})`]);
    if (counts.by_status.applied > 0 || statusFilter === "applied") statusDefs.push(["applied", `Applied (${counts.by_status.applied})`]);
    if (counts.by_status.ignored > 0 || statusFilter === "ignored") statusDefs.push(["ignored", `Ignored (${counts.by_status.ignored})`]);
    statusDefs.push(["all", `All (${counts.total})`]);
    for (const [key, label] of statusDefs) {
      statusChipsHost.append(el("button", {
        type: "button",
        className: "doctor-chip",
        "aria-pressed": String(statusFilter === key),
        textContent: label,
        onClick: () => {
          statusFilter = key;
          drawFilters();
          syncSelectionAfterFilter();
          drawList();
        },
      }));
    }

    const sevCounts = { error: 0, warn: 0, info: 0, ship: 0 };
    for (const f of run.findings) {
      if (matchesStatus(f)) sevCounts[f.severity] += 1;
    }
    const sevDefs = [
      ["all", "All"],
      ["error", `Error (${sevCounts.error})`],
      ["warn", `Warn (${sevCounts.warn})`],
      ["info", `Info (${sevCounts.info})`],
    ];
    if (sevCounts.ship > 0 || severityFilter === "ship") sevDefs.push(["ship", `Ship/Split (${sevCounts.ship})`]);
    for (const [key, label] of sevDefs) {
      sevChipsHost.append(el(
        "button",
        {
          type: "button",
          className: key === "all" ? "doctor-chip" : `doctor-chip doctor-sev-${key}`,
          "aria-pressed": String(severityFilter === key),
          onClick: () => {
            severityFilter = key;
            drawFilters();
            syncSelectionAfterFilter();
            drawList();
          },
        },
        key === "all" ? null : el("span", { className: "doctor-sev-dot", "aria-hidden": "true" }),
        el("span", { textContent: label }),
      ));
    }
  }

  function makeCheckBox(ids, label) {
    const editable = ids;
    const on = editable.filter((id) => checkedIds.has(id)).length;
    const box = el("input", {
      type: "checkbox",
      checked: editable.length > 0 && on === editable.length,
      disabled: editable.length === 0,
      "aria-label": `Select ${label}`,
    });
    box.indeterminate = on > 0 && on < editable.length;
    box.addEventListener("change", () => {
      for (const id of editable) {
        if (box.checked) checkedIds.add(id);
        else checkedIds.delete(id);
      }
      drawList();
    });
    return box;
  }

  function renderFindingRow(f, locLabel, extraClass) {
    const sev = SEV_META[f.severity];
    const st = STATUS_META[f.status];
    return el(
      "button",
      {
        type: "button",
        className: extraClass ? `list-btn ${extraClass}` : "list-btn",
        "data-finding-id": f.id,
        "aria-current": f.id === selectedId ? "true" : "false",
        onClick: () => selectFinding(f.id),
      },
      el(
        "div",
        { className: "list-btn-top" },
        el(
          "span",
          { className: "badge-row" },
          el("span", { className: "mono", textContent: `#${f.number}` }),
          badge(sev.label, sev.variant),
          f.check > 0 ? badge(`c${f.check}`, "muted") : null,
          f.note ? badge("note", "accent") : null,
        ),
        badge(f.suppress ? "suppressed" : st.label, st.variant),
      ),
      el("div", { className: "list-btn-title", textContent: f.title }),
      locLabel ? el("div", { className: "list-btn-meta mono", textContent: locLabel }) : null,
    );
  }

  function syncListControls(groups, visible, visibleEditableIds) {
    const editableCount = visibleEditableIds.size;
    const selCount = checkedIds.size;
    allCheck.checked = editableCount > 0 && selCount === editableCount;
    allCheck.indeterminate = selCount > 0 && selCount < editableCount;
    allCheck.disabled = editableCount === 0;

    listCountEl.textContent = selCount > 0
      ? `${selCount} selected · ${visible.length} item${visible.length === 1 ? "" : "s"}`
      : `${visible.length} item${visible.length === 1 ? "" : "s"} · ${groups.length} group${groups.length === 1 ? "" : "s"}`;

    const multiGroups = groups.filter((g) => g.items.length > 1);
    toggleGroupsBtn.hidden = multiGroups.length === 0;
    if (multiGroups.length > 0) {
      const allOpen = multiGroups.every((g) => expandedGroups.has(g.key));
      toggleGroupsBtn.textContent = allOpen ? "Collapse" : "Expand";
      toggleGroupsBtn.title = allOpen ? "Collapse all groups" : "Expand all groups";
    }

    const busy = hasRunningBatch();
    const suffix = selCount > 0 ? ` (${selCount})` : "";
    const processedView = statusFilter === "applied" || statusFilter === "ignored";
    const queuedView = statusFilter === "queued";

    bulkQueueBtn.hidden = queuedView;
    bulkQueueBtn.textContent = `Queue${suffix}`;
    bulkQueueBtn.disabled = selCount === 0 || busy;

    bulkIgnoreBtn.hidden = processedView;
    bulkIgnoreBtn.textContent = `Ignore${suffix}`;
    bulkIgnoreBtn.disabled = selCount === 0 || busy;

    bulkSuppressLabel.hidden = processedView;
    bulkSuppressBox.disabled = busy;

    bulkReopenBtn.hidden = !processedView && !queuedView;
    bulkReopenBtn.textContent = `Reopen${suffix}`;
    bulkReopenBtn.disabled = selCount === 0 || busy;
  }

  function drawList() {
    listScroll.replaceChildren();
    const groups = groupedFindings();
    const visible = groups.flatMap((g) => g.items.map((x) => x.finding));
    const visibleEditableIds = new Set(visible.filter((f) => f.status !== "applying").map((f) => f.id));
    for (const id of [...checkedIds]) {
      if (!visibleEditableIds.has(id)) checkedIds.delete(id);
    }
    syncListControls(groups, visible, visibleEditableIds);

    if (groups.length === 0) {
      const emptyMsg = (statusFilter === "active" && severityFilter === "all" && searchText.trim() === "" && run !== null && run.findings.length > 0)
        ? "All findings handled. Switch to Applied or Ignored to review processed items."
        : "No findings match this filter.";
      listScroll.append(el("div", { className: "empty-state", textContent: emptyMsg }));
      return;
    }

    const SEV_RANK = { error: 0, warn: 1, info: 2, ship: 3 };
    for (const g of groups) {
      if (g.items.length === 1) {
        const { finding: f } = g.items[0];
        const loc = f.line !== null ? `${g.label}:${f.line}` : g.label;
        const ids = f.status === "applying" ? [] : [f.id];
        listScroll.append(el(
          "div",
          { className: "doctor-row" },
          makeCheckBox(ids, `#${f.number} ${f.title}`),
          renderFindingRow(f, loc, ""),
        ));
        continue;
      }

      const expanded = expandedGroups.has(g.key);
      const hasActive = g.items.some((x) => x.finding.id === selectedId);
      let worstSev = g.items[0].finding.severity;
      let openCount = 0;
      let queuedCount = 0;
      let failedCount = 0;
      const editableIds = [];
      for (const { finding: f } of g.items) {
        if (SEV_RANK[f.severity] < SEV_RANK[worstSev]) worstSev = f.severity;
        if (f.status === "open") openCount += 1;
        else if (f.status === "queued") queuedCount += 1;
        else if (f.status === "failed") failedCount += 1;
        if (f.status !== "applying") editableIds.push(f.id);
      }
      const sevMeta = SEV_META[worstSev];
      const metaParts = [];
      if (openCount > 0) metaParts.push(`${openCount} open`);
      if (queuedCount > 0) metaParts.push(`${queuedCount} queued`);
      if (failedCount > 0) metaParts.push(`${failedCount} failed`);
      if (metaParts.length === 0) metaParts.push(`${g.items.length} items`);

      listScroll.append(el(
        "div",
        { className: hasActive && !expanded ? "doctor-row doctor-group-row doctor-group-has-active" : "doctor-row doctor-group-row" },
        makeCheckBox(editableIds, g.title),
        el(
          "button",
          {
            type: "button",
            className: "list-btn doctor-group-btn",
            title: g.title,
            "aria-expanded": String(expanded),
            onClick: () => {
              if (expandedGroups.has(g.key)) expandedGroups.delete(g.key);
              else expandedGroups.add(g.key);
              drawList();
            },
          },
          el(
            "div",
            { className: "list-btn-top" },
            el(
              "span",
              { className: "doctor-group-head" },
              el("span", { className: "doctor-chevron", "aria-hidden": "true" }),
              el("span", { className: "list-btn-title mono", textContent: g.label }),
            ),
            badge(String(g.items.length), sevMeta.variant),
          ),
          el("div", { className: "list-btn-meta", textContent: metaParts.join(" · ") }),
        ),
      ));

      if (!expanded) continue;
      for (const { finding: f, subpath } of g.items) {
        const loc = subpath
          ? (f.line !== null ? `${subpath}:${f.line}` : subpath)
          : (f.line !== null ? `line ${f.line}` : "");
        const ids = f.status === "applying" ? [] : [f.id];
        listScroll.append(el(
          "div",
          { className: "doctor-row doctor-group-item-row" },
          makeCheckBox(ids, `#${f.number} ${f.title}`),
          renderFindingRow(f, loc, "doctor-group-item"),
        ));
      }
    }
  }

  async function patchFinding(findingId, payload) {
    const res = await api(
      `/api/admin/doctor/runs/${encodeURIComponent(run.id)}/findings/${encodeURIComponent(findingId)}`,
      { method: "PATCH", body: payload },
    );
    const idx = run.findings.findIndex((f) => f.id === findingId);
    if (idx !== -1) run.findings[idx] = res.finding;
    counts = res.counts;
    suppressionsCount = res.suppressions_count;
    syncTopBar();
    drawFilters();
    drawList();
    return res.finding;
  }

  async function selectFinding(id) {
    if (activeNoteFlush !== null) {
      await activeNoteFlush();
      activeNoteFlush = null;
    }
    selectedId = id;
    if (run !== null) {
      if (id !== null) {
        const target = run.findings.find((item) => item.id === id);
        if (target !== undefined) expandedGroups.add(findingGroupInfo(target.file).key);
        setHash(`#doctor/${encodeURIComponent(run.id)}/${encodeURIComponent(id)}`);
      } else {
        setHash(`#doctor/${encodeURIComponent(run.id)}`);
      }
    }
    drawList();
    await openFinding(id);
  }

  async function openFinding(id, opts = {}) {
    if (run === null) {
      detailHost.replaceChildren();
      return;
    }
    const f = id === null ? undefined : run.findings.find((item) => item.id === id);
    if (f === undefined) {
      const msg = (statusFilter === "active" && severityFilter === "all" && searchText.trim() === "" && run.findings.length > 0)
        ? "All findings handled. Switch to Applied or Ignored to review processed items."
        : "Select a finding to inspect and adjust.";
      detailHost.replaceChildren(el("section", { className: "card" }, el("div", { className: "empty-state", textContent: msg })));
      return;
    }
    const visible = filteredFindings();
    const pos = visible.findIndex((item) => item.id === f.id);
    const prevBtn = el("button", {
      type: "button",
      className: "btn btn-sm",
      textContent: "Prev",
      disabled: pos <= 0,
      onClick: () => { if (pos > 0) selectFinding(visible[pos - 1].id); },
    });
    const nextBtn = el("button", {
      type: "button",
      className: "btn btn-sm",
      textContent: "Next",
      disabled: pos === -1 || pos >= visible.length - 1,
      onClick: () => { if (pos !== -1 && pos < visible.length - 1) selectFinding(visible[pos + 1].id); },
    });

    const sev = SEV_META[f.severity];
    const st = STATUS_META[f.status];
    const loc = f.line !== null ? `${f.file}:${f.line}` : f.file;
    const locked = f.status === "applying";

    const contextHost = el("div", { className: "muted", textContent: "Loading file context…" });
    const linksHost = el("span", { className: "badge-row" });

    const noteArea = el("textarea", {
      name: "doctor_note",
      className: "doctor-note",
      value: f.note,
      disabled: locked,
      placeholder: "Optional custom prompt — leave empty to queue the suggested fix, or type your own instructions to override it.",
    });
    let savedNote = f.note;
    const noteStatus = el("span", { className: "muted", style: "font-size:.8125rem;" });

    const flushNote = async () => {
      if (locked) return;
      const trimmed = noteArea.value.trim();
      if (trimmed === savedNote) return;
      savedNote = trimmed;
      await patchFinding(f.id, { note: trimmed });
      noteStatus.textContent = "Note saved.";
    };
    activeNoteFlush = flushNote;
    noteArea.addEventListener("blur", () => { flushNote().catch(showError); });

    const suppressBox = el("input", {
      type: "checkbox",
      name: "doctor_suppress",
      checked: f.status === "ignored" ? f.suppress : true,
      disabled: locked,
    });

    const queueBtn = el("button", {
      type: "button",
      className: "btn btn-primary btn-sm",
      disabled: locked,
      onClick: () => runAction(queueBtn, async () => {
        savedNote = noteArea.value.trim();
        const before = filteredFindings();
        await patchFinding(f.id, { status: "queued", note: savedNote });
        activeNoteFlush = null;
        await selectFinding(nextVisibleId(before, f.id, true));
      }),
    });

    const ignoreBtn = el("button", {
      type: "button",
      className: "btn btn-danger btn-sm",
      disabled: locked,
      onClick: () => runAction(ignoreBtn, async () => {
        savedNote = noteArea.value.trim();
        const before = filteredFindings();
        await patchFinding(f.id, { status: "ignored", suppress: suppressBox.checked, note: savedNote });
        activeNoteFlush = null;
        await selectFinding(nextVisibleId(before, f.id, true));
      }),
    });

    const syncDecisionLabels = () => {
      queueBtn.textContent = noteArea.value.trim() === "" ? "Queue suggested fix" : "Queue custom fix";
      ignoreBtn.textContent = suppressBox.checked ? "Ignore & suppress" : "Ignore for this run";
    };
    syncDecisionLabels();
    noteArea.addEventListener("input", syncDecisionLabels);
    suppressBox.addEventListener("change", syncDecisionLabels);

    const batchOutcome = (f.conversation_id !== null || f.result_note)
      ? el(
        "div",
        { className: "inline-notice" },
        f.result_note ? el("div", { textContent: f.result_note }) : null,
        f.conversation_id !== null
          ? el("div", null, "Batch turn: ", el("a", { href: `#history/${encodeURIComponent(f.conversation_id)}`, textContent: f.conversation_id.slice(0, 8) }), " · ", el("a", { href: "#inbox", textContent: "Review Inbox" }))
          : null,
      )
      : null;

    detailHost.replaceChildren(el(
      "section",
      { className: "card doctor-detail" },
      el(
        "div",
        { className: "card-head" },
        el(
          "div",
          { className: "badge-row" },
          el("h2", { textContent: `#${f.number}` }),
          badge(sev.label, sev.variant),
          f.check > 0 ? badge(`check ${f.check}`, "muted") : null,
          f.unverified ? badge("unverified", "warn") : null,
          badge(f.suppress ? "suppressed" : st.label, st.variant),
        ),
        el("div", { className: "head-actions" }, prevBtn, nextBtn),
      ),
      el(
        "div",
        { className: "card-body" },
        el("div", { className: "doctor-loc" }, el("span", { className: "mono", textContent: loc }), linksHost),
        el("div", { style: "font-size:1.0625rem;font-weight:700;", textContent: f.title }),
        f.detail ? el("div", { textContent: f.detail }) : null,
        f.verdict ? el("div", { className: "muted", style: "font-size:.875rem;", textContent: `Skeptic verdict: ${f.verdict}` }) : null,
        batchOutcome,
        f.evidence
          ? el("div", { className: "doctor-section" }, el("div", { className: "doctor-section-label", textContent: "Evidence" }), el("blockquote", { className: "doctor-quote", textContent: f.evidence }))
          : null,
        f.suggestion
          ? el("div", { className: "doctor-section" }, el("div", { className: "doctor-section-label", textContent: f.severity === "ship" ? "Proposal" : "Suggested fix" }), el("div", { className: "doctor-suggestion", textContent: f.suggestion }))
          : null,
        el(
          "div",
          { className: "doctor-triage" },
          el("div", { className: "doctor-section-label", textContent: "Your adjustment & decision" }),
          noteArea,
          el(
            "div",
            { className: "doctor-triage-foot" },
            el(
              "div",
              { className: "doctor-actions" },
              queueBtn,
              ignoreBtn,
              el("label", { className: "check-field" }, suppressBox, el("span", { textContent: "Suppress in future audits" })),
            ),
            noteStatus,
          ),
        ),
        el("div", { className: "doctor-section" }, el("div", { className: "doctor-section-label", textContent: "File context" }), contextHost),
      ),
    ));

    if (!opts.keepScroll) {
      const btn = listScroll.querySelector(`[data-finding-id="${CSS.escape(f.id)}"]`);
      if (btn !== null) btn.scrollIntoView({ block: "nearest" });
    }

    try {
      const params = new URLSearchParams({ file: f.file });
      if (f.line !== null) params.set("line", String(f.line));
      const ctx = await api(`/api/admin/doctor/context?${params}`);
      if (seq !== renderSeq || selectedId !== f.id) return;
      const links = [];
      if (ctx.edit_hash !== null) links.push(el("a", { href: ctx.edit_hash, className: "btn btn-ghost btn-sm", textContent: "Open in editor" }));
      if (ctx.inbox_path !== null) links.push(el("a", { href: `#inbox/${encodeURIComponent(ctx.inbox_path)}`, className: "badge badge-pending", textContent: "Pending in Inbox" }));
      linksHost.replaceChildren(...links);
      if (!ctx.exists) {
        contextHost.replaceChildren(el("div", { className: "muted", textContent: "File not found on disk." }));
      } else if (ctx.binary) {
        contextHost.replaceChildren(el("div", { className: "muted", textContent: "Binary file." }));
      } else if (ctx.lines.length === 0) {
        contextHost.replaceChildren(el("div", { className: "muted", textContent: "Empty file." }));
      } else {
        let targetRow = null;
        const rows = ctx.lines.map((lineText, idx) => {
          const ln = ctx.start_line + idx;
          const isTarget = ctx.target_line !== null && ln === ctx.target_line;
          const row = el(
            "div",
            { className: isTarget ? "doctor-code-line doctor-code-target" : "doctor-code-line" },
            el("span", { className: "doctor-code-ln", textContent: String(ln) }),
            el("span", { textContent: lineText }),
          );
          if (isTarget) targetRow = row;
          return row;
        });
        const codeBox = el("div", { className: "doctor-code" }, rows);
        contextHost.replaceChildren(codeBox);
        if (targetRow !== null) {
          codeBox.scrollTop = Math.max(0, targetRow.offsetTop - codeBox.offsetTop - Math.floor(codeBox.clientHeight / 2) + Math.floor(targetRow.clientHeight / 2));
        }
      }
    } catch (err) {
      if (seq !== renderSeq || selectedId !== f.id) return;
      contextHost.replaceChildren(el("div", { className: "muted", textContent: err.message }));
    }
  }

  function drawBudget() {
    budgetHost.replaceChildren();
    if (run === null || run.budget.length === 0) return;
    const rows = run.budget.map((r) => el(
      "tr",
      null,
      el("td", { className: r.file === "total" ? "" : "mono", style: r.file === "total" ? "font-weight:700;" : null, textContent: r.file }),
      el("td", { textContent: String(r.tokens) }),
      el("td", { textContent: r.change === null ? "n/a" : (r.change >= 0 ? `+${r.change}` : String(r.change)) }),
    ));
    budgetHost.append(el(
      "details",
      { className: "card doctor-budget" },
      el("summary", { textContent: `Token budget (${run.budget.length} rows)` }),
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "admin-table" },
          el("thead", null, el("tr", null, el("th", { textContent: "File" }), el("th", { textContent: "Tokens" }), el("th", { textContent: "Change" }))),
          el("tbody", null, rows),
        ),
      ),
    ));
  }

  async function drawSuppressions() {
    supHost.replaceChildren();
    if (!showSuppressions) return;
    const { suppressions } = await api("/api/admin/doctor/suppressions");
    if (seq !== renderSeq) return;
    suppressionsCount = suppressions.length;
    syncTopBar();
    if (suppressions.length === 0) {
      supHost.append(el("section", { className: "card" }, el("div", { className: "card-head" }, el("h2", { textContent: "Suppressed findings" })), el("div", { className: "empty-state", textContent: "No findings are suppressed. Suppressed items are automatically ignored in future audits." })));
      return;
    }
    const rows = suppressions.map((s) => {
      const rmBtn = el("button", {
        type: "button",
        className: "btn btn-danger btn-sm",
        textContent: "Remove",
        onClick: () => runAction(rmBtn, async () => {
          await api(`/api/admin/doctor/suppressions/${encodeURIComponent(s.fingerprint)}`, { method: "DELETE" });
          showOk("Suppression removed.");
          if (run !== null) {
            const detail = await api(`/api/admin/doctor/runs/${encodeURIComponent(run.id)}`);
            run = detail.run;
            counts = detail.counts;
            suppressionsCount = detail.suppressions_count;
          }
          await drawSuppressions();
        }),
      });
      return el(
        "div",
        { className: "doctor-sup-row" },
        el(
          "div",
          { className: "doctor-sup-main" },
          el("div", { className: "badge-row" }, el("strong", { textContent: s.title }), s.check > 0 ? badge(`check ${s.check}`, "muted") : null),
          el("div", { className: "mono muted", style: "font-size:.8125rem;", textContent: s.file }),
          s.reason ? el("div", { className: "muted", style: "font-size:.875rem;", textContent: `Reason: ${s.reason}` }) : null,
        ),
        rmBtn,
      );
    });
    supHost.append(el(
      "section",
      { className: "card" },
      el("div", { className: "card-head" }, el("h2", { textContent: `Suppressed findings (${suppressions.length})` })),
      el("div", { className: "card-body" }, rows),
    ));
  }

  function renderMain() {
    mainBody.replaceChildren();
    if (showSuppressions) {
      mainBody.append(supHost);
      drawSuppressions().catch(showError);
      return;
    }
    if (run === null) {
      mainBody.append(
        batchesHost,
        el(
          "section",
          { className: "card" },
          el("div", { className: "empty-state" }, "No prompt doctor reports yet. Click ", el("strong", { textContent: "Run audit" }), " to run one now."),
        ),
      );
      return;
    }
    mainBody.append(
      batchesHost,
      el(
        "div",
        { className: "doctor-bar" },
        el("div", { className: "doctor-filter-row" }, el("span", { className: "doctor-filter-label", textContent: "Status" }), statusChipsHost),
        el("div", { className: "doctor-filter-row" }, el("span", { className: "doctor-filter-label", textContent: "Severity" }), sevChipsHost),
        el("div", { className: "doctor-search-row" }, searchInput),
      ),
      el(
        "div",
        { className: "split split-wide" },
        el(
          "section",
          { className: "card list-panel" },
          el(
            "div",
            { className: "list-controls doctor-list-controls" },
            el(
              "div",
              { className: "doctor-list-top" },
              el("label", { className: "check-field" }, allCheck, el("span", { textContent: "All" })),
              listCountEl,
              toggleGroupsBtn,
            ),
            el(
              "div",
              { className: "doctor-bulk-bar" },
              bulkQueueBtn,
              bulkReopenBtn,
              bulkIgnoreBtn,
              bulkSuppressLabel,
            ),
          ),
          listScroll,
        ),
        detailHost,
      ),
      budgetHost,
    );
  }

  async function loadAll(targetRunId, targetFindingId) {
    checkedIds.clear();
    expandedGroups.clear();
    const listData = await api("/api/admin/doctor");
    if (seq !== renderSeq) return;
    runs = listData.runs;
    suppressionsCount = listData.suppressions_count;
    auditRunning = listData.audit_running;

    runSelect.replaceChildren();
    for (const r of runs) {
      const openN = r.counts.by_status.open + r.counts.by_status.queued;
      runSelect.append(el("option", {
        value: r.id,
        textContent: `${r.date} (${r.counts.total} total, ${openN} open) — ${r.source}`,
      }));
    }
    runSelect.hidden = runs.length <= 1;

    if (runs.length === 0) {
      run = null;
      counts = null;
      selectedId = null;
      syncTopBar();
      drawBatches();
      renderMain();
      return;
    }

    const chosenId = (targetRunId !== null && runs.some((r) => r.id === targetRunId)) ? targetRunId : runs[0].id;
    runSelect.value = chosenId;
    const detail = await api(`/api/admin/doctor/runs/${encodeURIComponent(chosenId)}`);
    if (seq !== renderSeq) return;
    run = detail.run;
    counts = detail.counts;
    suppressionsCount = detail.suppressions_count;
    auditRunning = detail.audit_running;

    const targetFinding = targetFindingId !== null ? run.findings.find((f) => f.id === targetFindingId) : undefined;
    if (targetFinding !== undefined) {
      if (!matchesStatus(targetFinding)) statusFilter = targetFinding.status;
      selectedId = targetFinding.id;
      expandedGroups.add(findingGroupInfo(targetFinding.file).key);
    } else if (run.findings.length > 0) {
      const ordered = filteredFindings();
      const firstOpen = ordered.find((f) => f.status === "open" || f.status === "queued");
      const chosen = firstOpen !== undefined ? firstOpen : ordered[0];
      selectedId = chosen !== undefined ? chosen.id : null;
      if (chosen !== undefined) expandedGroups.add(findingGroupInfo(chosen.file).key);
    } else {
      selectedId = null;
    }

    syncTopBar();
    drawBatches();
    drawFilters();
    renderMain();
    drawList();
    drawBudget();
    if (!showSuppressions) await openFinding(selectedId);
  }

  runSelect.addEventListener("change", () => {
    showSuppressions = false;
    loadAll(runSelect.value, null).catch(showError);
  });

  searchInput.addEventListener("input", () => {
    searchText = searchInput.value;
    syncSelectionAfterFilter();
    drawList();
  });

  allCheck.addEventListener("change", () => {
    checkedIds.clear();
    if (allCheck.checked) {
      for (const f of filteredFindings()) {
        if (f.status !== "applying") checkedIds.add(f.id);
      }
    }
    drawList();
  });

  toggleGroupsBtn.addEventListener("click", () => {
    const multiGroups = groupedFindings().filter((g) => g.items.length > 1);
    const allOpen = multiGroups.every((g) => expandedGroups.has(g.key));
    for (const g of multiGroups) {
      if (allOpen) expandedGroups.delete(g.key);
      else expandedGroups.add(g.key);
    }
    drawList();
  });

  function runBulkStatus(btn, status, suppress) {
    const ids = [...checkedIds];
    if (ids.length === 0 || run === null) return;
    runAction(btn, async () => {
      if (activeNoteFlush !== null) {
        await activeNoteFlush();
        activeNoteFlush = null;
      }
      const before = filteredFindings();
      const body = { finding_ids: ids, status };
      if (suppress !== null) body.suppress = suppress;
      const res = await api(`/api/admin/doctor/runs/${encodeURIComponent(run.id)}/findings/bulk`, {
        method: "POST",
        body,
      });
      const updatedMap = new Map(res.findings.map((item) => [item.id, item]));
      for (let i = 0; i < run.findings.length; i++) {
        const replacement = updatedMap.get(run.findings[i].id);
        if (replacement !== undefined) run.findings[i] = replacement;
      }
      for (const id of ids) checkedIds.delete(id);
      counts = res.counts;
      suppressionsCount = res.suppressions_count;
      const visibleAfter = filteredFindings();
      if (selectedId === null || !visibleAfter.some((f) => f.id === selectedId)) {
        selectedId = nextVisibleId(before, selectedId, true);
      }
      if (selectedId !== null) {
        const cur = run.findings.find((f) => f.id === selectedId);
        if (cur !== undefined) expandedGroups.add(findingGroupInfo(cur.file).key);
      }
      syncTopBar();
      drawFilters();
      drawList();
      await openFinding(selectedId, { keepScroll: true });
      const n = res.updated.length;
      const verb = status === "queued" ? "Queued" : status === "ignored" ? (suppress ? "Ignored & suppressed" : "Ignored") : "Reopened";
      showOk(`${verb} ${n} finding${n === 1 ? "" : "s"}.`);
    });
  }

  bulkQueueBtn.addEventListener("click", () => runBulkStatus(bulkQueueBtn, "queued", null));
  bulkIgnoreBtn.addEventListener("click", () => runBulkStatus(bulkIgnoreBtn, "ignored", bulkSuppressBox.checked));
  bulkReopenBtn.addEventListener("click", () => runBulkStatus(bulkReopenBtn, "open", null));

  supBtn.addEventListener("click", () => {
    showSuppressions = !showSuppressions;
    syncTopBar();
    renderMain();
    if (!showSuppressions && selectedId !== null) {
      drawList();
      drawBudget();
      openFinding(selectedId, { keepScroll: true }).catch(showError);
    }
  });

  auditBtn.addEventListener("click", () => runAction(auditBtn, async () => {
    const res = await api("/api/admin/doctor/run", { method: "POST" });
    auditRunning = res.conversation_id;
    syncTopBar();
    drawBatches();
    showOk("Prompt doctor audit started in background.");
  }));

  applyBtn.addEventListener("click", () => {
    if (run === null) return;
    const queued = run.findings.filter((f) => f.status === "queued");
    if (queued.length === 0) return;
    if (!confirm(`Apply ${queued.length} queued finding${queued.length === 1 ? "" : "s"} in one batch? Brain edits will wait in Inbox; remaining findings stay open for later.`)) return;
    runAction(applyBtn, async () => {
      if (activeNoteFlush !== null) {
        await activeNoteFlush();
        activeNoteFlush = null;
      }
      const res = await api(`/api/admin/doctor/runs/${encodeURIComponent(run.id)}/apply`, { method: "POST", body: {} });
      showOk(`Apply batch ${res.batch.id} started (${queued.length} finding${queued.length === 1 ? "" : "s"}). You can keep triaging other open items.`);
      await pollStatus();
    });
  });

  const onKeyDown = (e) => {
    if (showSuppressions || run === null) return;
    const tag = document.activeElement ? document.activeElement.tagName : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.key !== "j" && e.key !== "k" && e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    const visible = filteredFindings();
    if (visible.length === 0) return;
    const idx = visible.findIndex((f) => f.id === selectedId);
    const nextIdx = (e.key === "j" || e.key === "ArrowDown")
      ? Math.min(visible.length - 1, idx + 1)
      : Math.max(0, idx - 1);
    if (nextIdx !== idx && nextIdx >= 0) {
      e.preventDefault();
      selectFinding(visible[nextIdx].id).catch(showError);
    }
  };
  window.addEventListener("keydown", onKeyDown);
  registerTeardown(() => window.removeEventListener("keydown", onKeyDown));

  view.replaceChildren(
    pageHead(
      "Doctor",
      "Prompt audit findings. Review each item, add custom instructions, ignore or suppress noise, and apply fixes in batches at your own pace.",
      null,
      [runSelect, supBtn, auditBtn, applyBtn],
    ),
    mainBody,
  );
  await loadAll(initRunId, initFindingId);
}

// ============================================================
// Section 10: #knowledge and #actions (the skills, by category)
// ============================================================

const SKILL_CATEGORIES = {
  knowledge: {
    title: "Knowledge",
    intro: "What Pris knows: facts and guidance on a topic, used to answer or advise. Pris writes these itself as it learns; new and changed ones wait in Inbox.",
    empty: "No knowledge yet. Pris adds a skill here when it learns a topic worth keeping, during a conversation or in its nightly reflection.",
  },
  actions: {
    title: "Actions",
    intro: "What Pris does: procedures that end in a result, such as a file, a filled form, a purchase, a changed device or a run script. Built-in ones ship with Pris and can be overridden.",
    empty: "No action yet.",
  },
};

const evalRate = (r) => (r === null ? "n/a" : `${Math.round(r * 100)}%`);
const evalConvLink = (label, id) => el("a", { href: `#history/${encodeURIComponent(id)}`, textContent: label });

function skillEvalCaseRow(c) {
  return el(
    "div",
    { className: "skill-eval-case" },
    el(
      "div",
      null,
      el("span", { className: "mono", textContent: c.name }),
      " ",
      c.with_skill.skill_loaded ? badge("skill loaded", "ok") : badge("skill not loaded", "warn"),
      " · ",
      evalConvLink("with", c.with_skill.conversation_id),
      " · ",
      evalConvLink("without", c.without_skill.conversation_id),
      " · ",
      evalConvLink("grader", c.grader.conversation_id),
    ),
    el(
      "ul",
      null,
      c.expectations.map((e) => el(
        "li",
        { title: e.evidence },
        `${e.with_skill ? "✓" : "✗"} with · ${e.without_skill ? "✓" : "✗"} without — ${e.text}`,
      )),
    ),
  );
}

// An eval run, folded. `label` starts its line, null for none.
function skillEvalRunRow(run, label) {
  const sum = run.result !== null ? run.result.summary : null;
  const headline = [
    label,
    fmtTime(run.created_at).slice(0, 16),
    run.trigger,
    run.status,
    sum !== null ? `with ${evalRate(sum.pass_rate_with_skill)} · without ${evalRate(sum.pass_rate_without_skill)}` : null,
    sum !== null && sum.cost_usd !== null ? fmtCost(sum.cost_usd) : null,
  ].filter((x) => x !== null).join(" · ");
  return el(
    "details",
    { className: "skill-eval-run" },
    el("summary", { textContent: headline }),
    run.error !== null ? el("div", { className: "cell-error", textContent: run.error }) : null,
    run.result !== null ? run.result.cases.map(skillEvalCaseRow) : null,
  );
}

// The newest eval runs of every skill, at the top of #reflection.
function skillEvalRunsBox() {
  const box = el("div", { className: "skill-evals" }, el("div", { className: "muted", textContent: "Loading eval runs…" }));

  async function load() {
    const { runs } = await api("/api/admin/skill-evals");
    box.replaceChildren(
      ...(runs.length === 0 ? [el("div", { className: "muted", textContent: "No eval runs yet." })] : runs.map((r) => skillEvalRunRow(r, r.skill))),
    );
  }

  load().catch(showError);
  return panel("Skill eval runs", { depth: 0, intro: "The newest runs of every skill, queued and running ones included. Open one for its cases and conversations." }, box);
}

// A skill's test cases and eval runs (`/api/admin/skills/{name}/evals`): each case runs once with the skill and
// once without it as contained test turns, and a third turn grades both. Every turn is a conversation in #history.
function skillEvalsBox(name) {
  const url = `/api/admin/skills/${encodeURIComponent(name)}/evals`;
  const box = el("div", { className: "skill-evals" }, el("div", { className: "muted", textContent: "Loading evals…" }));

  async function load() {
    const data = await api(url);
    const runBtn = el("button", {
      type: "button",
      className: "btn btn-ghost btn-sm",
      textContent: "Run evals",
      disabled: data.cases === null,
      onClick: () => runAction(runBtn, async () => {
        await api(`${url}/run`, { method: "POST" });
        showOk(`Eval run of ${name} queued. Its turns appear in History.`);
        await load();
      }),
    });
    const casesText = data.cases_error !== null
      ? `Test cases are invalid: ${data.cases_error}`
      : data.cases === null
        ? `No test cases yet. Pris writes them to ${data.path} when it creates or changes this skill.`
        : `${data.cases.length} test case${data.cases.length === 1 ? "" : "s"} in ${data.path}.`;
    box.replaceChildren(
      el("div", { className: "skill-evals-head" }, el("strong", { textContent: "Evals" }), " ", runBtn),
      el("div", { className: data.cases_error !== null ? "cell-error" : "muted", textContent: casesText }),
      ...(data.runs.length === 0 ? [el("div", { className: "muted", textContent: "No eval runs yet." })] : data.runs.map((r) => skillEvalRunRow(r, null))),
    );
  }

  load().catch(showError);
  return box;
}

async function renderSkills(seq, category, param) {
  const meta = SKILL_CATEGORIES[category];
  const loadSkills = async () => (await api("/api/admin/skills")).skills.filter((s) => s.category === category);
  let [skills, pending] = await Promise.all([loadSkills(), loadPending()]);
  if (seq !== renderSeq) return;
  // Every file of a skill's folder counts: its SKILL.md, its scripts, its references.
  const pendingOf = (name) => pending.filter((f) => f.path.startsWith(`skills/${category}/${name}/`));

  let filterText = "";
  let unusedOnly = false;
  let selectedName = param !== null ? param : skills.length > 0 ? skills[0].name : null;

  const filterInput = el("input", { type: "search", placeholder: `Filter ${meta.title.toLowerCase()}`, "aria-label": `Filter ${meta.title.toLowerCase()}` });
  const unusedCheck = el("input", { type: "checkbox" });
  const listScroll = el("div", { className: "list-scroll" });
  const wb = createWorkbench(
    "skills",
    el(
      "section",
      { className: "card list-panel" },
      el(
        "div",
        { className: "list-controls field" },
        filterInput,
        filterCheck(unusedCheck, "Not used in 30 days", "For cleaning up: the ones no turn has loaded in the last 30 days, or ever. Built-in ones are left out."),
      ),
      listScroll,
    ),
  );

  function drawList() {
    listScroll.replaceChildren();
    const q = filterText.toLowerCase();
    const cutoff = Date.now() / 1000 - 30 * 86400;
    const visible = skills.filter((s) =>
      (s.name.toLowerCase().includes(q) || (s.description !== null && s.description.toLowerCase().includes(q)))
      // The cleanup filter. A built-in skill without an override cannot be disabled, so it is left out. null: never used.
      && (!unusedOnly || (!s.shipped && (s.last_used_at === null || s.last_used_at < cutoff))),
    );
    if (visible.length === 0) listScroll.append(el("div", { className: "empty-state", textContent: skills.length === 0 ? meta.empty : "Nothing matches." }));
    for (const s of visible) {
      const badges = [];
      if (s.shipped) badges.push(badge("built-in", "accent"));
      if (s.override) badges.push(badge("override", "accent"));
      if (!s.enabled) badges.push(badge("disabled", "muted"));
      if (s.model !== null) badges.push(badge(`model: ${s.model}`, "muted"));
      if (s.effort !== null) badges.push(badge(`effort: ${s.effort}`, "muted"));
      const usageText = s.use_count > 0 && s.last_used_at !== null
        ? `${s.use_count} use${s.use_count === 1 ? "" : "s"} · ${fmtRelative(s.last_used_at)}`
        : "Never used";

      listScroll.append(
        el(
          "button",
          {
            type: "button",
            className: "list-btn",
            "aria-current": s.name === selectedName ? "true" : "false",
            onClick: () => selectSkill(s.name),
          },
          el(
            "div",
            { className: "list-btn-top" },
            el("span", { className: "list-btn-title mono", textContent: s.name }),
            s.enabled ? badge("on", "ok") : badge("off", "muted"),
          ),
          s.description !== null ? el("div", { className: "list-btn-snippet", textContent: s.description }) : null,
          // Under the name, which is long here: the row's first line is left to it.
          el("div", { className: "list-btn-meta" }, pendingBadge(pendingOf(s.name)), el("span", { textContent: usageText }), badges),
        ),
      );
    }
  }

  async function selectSkill(name) {
    if (!wb.confirmDiscard()) return;
    try {
      await openSkill(name);
    } catch (err) {
      showError(err);
    }
  }

  async function reload(name) {
    [skills, pending] = await Promise.all([loadSkills(), loadPending()]);
    await openSkill(name);
  }

  async function openSkill(name) {
    selectedName = name;
    setHash(`#${category}/${encodeURIComponent(name)}`);
    drawList();
    const url = `/api/admin/skills/${encodeURIComponent(name)}`;
    const s = await api(url);
    if (seq !== renderSeq) return;

    const resetBtn = el("button", {
      type: "button",
      className: "btn btn-ghost",
      disabled: !s.override,
      textContent: "Reset to built-in",
      onClick: () => {
        if (!confirm(`Remove the override of "${s.name}" and restore the built-in skill?`)) return;
        if (!wb.confirmDiscard()) return;
        runAction(resetBtn, async () => {
          const res = await api(url, { method: "DELETE" });
          showOk(res.commit !== null ? `Reset ${s.name} to built-in (${res.commit.slice(0, 7)}).` : `${s.name} unchanged.`);
          await reload(s.name);
        });
      },
    });
    const toggleBtn = el("button", {
      type: "button",
      className: "btn btn-ghost",
      // A built-in skill is disabled through its override, which saving creates.
      disabled: s.shipped,
      textContent: s.enabled ? "Disable" : "Enable",
      onClick: () => {
        if (!wb.confirmDiscard()) return;
        runAction(toggleBtn, async () => {
          const res = await api(`${url}/enabled`, { method: "POST", body: { enabled: !s.enabled } });
          showOk(res.commit !== null
            ? `${res.skill.enabled ? "Enabled" : "Disabled"} ${s.name} (${res.commit.slice(0, 7)}).`
            : `${s.name} unchanged.`);
          await reload(s.name);
        });
      },
    });
    await wb.open({
      title: s.name,
      badges: [
        s.enabled ? badge("enabled", "ok") : badge("disabled", "muted"),
        s.shipped ? badge("built-in", "accent") : null,
        s.override ? badge("override", "accent") : null,
        s.model !== null ? badge(`model: ${s.model}`, "muted") : null,
        s.effort !== null ? badge(`effort: ${s.effort}`, "muted") : null,
        el("span", {
          className: "muted wb-usage",
          textContent: s.use_count > 0 && s.last_used_at !== null
            ? `${s.use_count} use${s.use_count === 1 ? "" : "s"} · last ${fmtTime(s.last_used_at)}`
            : "Never used",
        }),
      ],
      note: el(
        "div",
        { className: "muted wb-note" },
        s.description !== null ? el("div", { textContent: s.description }) : null,
        // null: a shipped skill lives in the source tree, and a directory newer than the last brain commit has none yet.
        s.origin !== null
          ? el("div", {
              className: "skill-origin",
              title: s.origin.commit,
              textContent: `Origin: ${s.origin.subject} · ${fmtTime(s.origin.timestamp).slice(0, 16)}`,
            })
          : null,
        skillEvalsBox(s.name),
      ),
      content: s.content,
      readOnly: false,
      // Saving a built-in skill copies its folder into the brain as an override, like a prompt override.
      saveLabel: s.shipped ? "Save as override" : "Save SKILL.md",
      actions: s.shipped_content !== null ? [toggleBtn, resetBtn] : [toggleBtn],
      // Without an override a built-in skill is a link into the source tree: the brain holds no versions of it.
      history: s.shipped ? null : { kind: "skill", name: s.name },
      pending: pendingOf(s.name),
      historyEmptyText: s.shipped ? "Built-in skill: no override yet, so no history here." : "No changes recorded yet.",
      base: s.shipped_content !== null ? { label: "Built-in", content: s.shipped_content } : null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved skill ${s.name} (${res.commit.slice(0, 7)}).` : `No changes in ${s.name}.`;
      },
      reload: () => reload(s.name),
    });
  }

  filterInput.addEventListener("input", () => {
    filterText = filterInput.value.trim();
    drawList();
  });
  unusedCheck.addEventListener("change", () => {
    unusedOnly = unusedCheck.checked;
    drawList();
  });

  view.replaceChildren(
    pageHead(
      meta.title,
      meta.intro,
      info("Every turn can load every skill that is on. A skill's frontmatter may set effort: for the turn and model: for the rest of the conversation (main agent only) so the prompt cache stays warm. A skill switched off is loaded by nobody.", "skills"),
      null,
    ),
    wb.root,
  );

  drawList();
  if (selectedName !== null) await openSkill(selectedName);
  else wb.empty(meta.empty);
}

// ============================================================
// Section 11: #logs
// ============================================================

async function renderLogs(seq) {
  let level = "INFO";
  let lastSeq = 0;
  let paused = false;
  let es = null;

  const levelSelect = el(
    "select",
    { "aria-label": "Minimum log level" },
    LOG_LEVELS.map((lv) => el("option", { value: lv, textContent: lv })),
  );
  levelSelect.value = level;

  const statusBadgeEl = el("span");
  const pauseBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Pause" });
  const clearBtn = el("button", { type: "button", className: "btn btn-ghost btn-sm", textContent: "Clear view" });
  const viewport = el("div", { className: "log-viewport", role: "log", "aria-live": "off" });

  function setStatus(label, variant) {
    statusBadgeEl.replaceChildren(badge(label, variant));
  }

  function closeStream() {
    if (es !== null) {
      es.close();
      es = null;
    }
  }
  registerTeardown(closeStream);

  function appendEntries(entries) {
    if (entries.length === 0) return;
    const atBottom = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 48;
    const frag = document.createDocumentFragment();
    let added = 0;
    for (const rec of entries) {
      if (rec.seq <= lastSeq) continue;
      lastSeq = rec.seq;
      added += 1;
      const d = new Date(rec.ts * 1000);
      const pad = (n, w = 2) => String(n).padStart(w, "0");
      const clock = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`;
      frag.append(
        el(
          "div",
          { className: `log-line log-line-${rec.level}` },
          el("span", { className: "log-ts", title: fmtTime(rec.ts), textContent: clock }),
          el("span", { className: `log-lvl log-lvl-${rec.level}`, textContent: rec.level }),
          el("span", { className: "log-logger", title: rec.logger, textContent: rec.logger }),
          el("span", { className: "log-msg", textContent: rec.message }),
        ),
      );
    }
    if (added === 0) return;
    viewport.append(frag);
    while (viewport.children.length > MAX_LOG_ROWS) {
      viewport.firstElementChild.remove();
    }
    if (atBottom) viewport.scrollTop = viewport.scrollHeight;
  }

  function connectStream() {
    closeStream();
    if (paused || seq !== renderSeq) return;
    setStatus("Connecting", "warn");
    let disconnected = false;
    const streamUrl = `/api/admin/logs/stream?level=${encodeURIComponent(level)}&after=${lastSeq}`;
    const source = new EventSource(streamUrl);
    es = source;

    source.onopen = async () => {
      if (es !== source) return;
      if (!disconnected) {
        setStatus("Live", "ok");
        return;
      }
      try {
        const probe = await api(`/api/admin/logs?level=${encodeURIComponent(level)}&after=0&limit=1`);
        if (es !== source || paused || seq !== renderSeq) return;
        if (probe.last_seq < lastSeq) {
          await loadInitial();
        } else {
          connectStream();
        }
      } catch (err) {
        showError(err);
      }
    };

    source.onmessage = (ev) => {
      if (es !== source) return;
      const frame = JSON.parse(ev.data);
      if (frame.type === "ping") return;
      if (frame.type === "log") appendEntries([frame]);
    };

    source.onerror = async () => {
      if (es !== source || paused) return;
      disconnected = true;
      setStatus("Reconnecting", "warn");
      // Probe auth on stream error so an expired or revoked admin session redirects cleanly to /.
      try {
        const probe = await fetch("/api/admin/me", { headers: { Accept: "application/json" } });
        if (probe.status === 401 || probe.status === 403) {
          closeStream();
          location.href = "/";
        }
      } catch (err) {
        console.warn("Log stream auth probe failed:", err);
      }
    };
  }

  async function loadInitial() {
    closeStream();
    viewport.replaceChildren();
    lastSeq = 0;
    const data = await api(`/api/admin/logs?level=${encodeURIComponent(level)}&after=0&limit=500`);
    if (seq !== renderSeq) return;
    appendEntries(data.entries);
    if (data.last_seq > lastSeq) lastSeq = data.last_seq;
    viewport.scrollTop = viewport.scrollHeight;
    if (!paused) connectStream();
  }

  levelSelect.addEventListener("change", () => {
    level = levelSelect.value;
    runAction(null, loadInitial);
  });

  pauseBtn.addEventListener("click", () => {
    paused = !paused;
    pauseBtn.textContent = paused ? "Resume" : "Pause";
    if (paused) {
      closeStream();
      setStatus("Paused", "muted");
    } else {
      connectStream();
    }
  });

  clearBtn.addEventListener("click", () => {
    viewport.replaceChildren();
  });

  view.replaceChildren(
    el(
      "div",
      { className: "page-head" },
      el("div", { className: "page-title" }, el("h1", { textContent: "Logs" })),
      el("div", { className: "log-toolbar head-actions" }, statusBadgeEl, levelSelect, pauseBtn, clearBtn),
    ),
    el("section", { className: "card" }, viewport),
  );

  await loadInitial();
}

// ============================================================
// Section 12: #usage
// ============================================================

const fmtInt = (n) => n.toLocaleString("en-US");
const fmtCost = (n) => `$${n.toFixed(4)}`;

async function renderUsage(seq) {
  let days = 7;
  const host = el("div", { className: "stack" });
  const daySelect = el(
    "select",
    { "aria-label": "Days" },
    [1, 7, 30, 90].map((d) => el("option", { value: String(d), textContent: `Last ${d} day${d === 1 ? "" : "s"}`, selected: d === days })),
  );

  function usageTable(title, keyLabel, keyField, rows) {
    return el(
      "section",
      { className: "card" },
      el("div", { className: "card-head" }, el("h2", { textContent: title })),
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "admin-table" },
          el(
            "thead",
            null,
            el("tr", null, [keyLabel, "Turns", "Input", "Output", "Cache read", "Cache write", "Cost"].map((h) => el("th", { textContent: h }))),
          ),
          el(
            "tbody",
            null,
            rows.map((r) =>
              el(
                "tr",
                null,
                el("td", { className: "mono", textContent: r[keyField] }),
                el("td", { textContent: fmtInt(r.turns) }),
                el("td", { textContent: fmtInt(r.input_tokens) }),
                el("td", { textContent: fmtInt(r.output_tokens) }),
                el("td", { textContent: fmtInt(r.cache_read_tokens) }),
                el("td", { textContent: fmtInt(r.cache_creation_tokens) }),
                el("td", { textContent: fmtCost(r.cost_usd) }),
              ),
            ),
          ),
        ),
      ),
    );
  }

  async function load() {
    const data = await api(`/api/admin/usage?days=${days}`);
    if (seq !== renderSeq) return;
    const t = data.totals;
    const tile = (label, value) => el("div", { className: "usage-tile" }, el("div", { className: "muted", textContent: label }), el("strong", { textContent: value }));
    host.replaceChildren(
      el(
        "div",
        { className: "usage-tiles" },
        tile("Turns", fmtInt(t.turns)),
        tile("Input tokens", fmtInt(t.input_tokens)),
        tile("Output tokens", fmtInt(t.output_tokens)),
        tile("Cache read", fmtInt(t.cache_read_tokens)),
        tile("Cache write", fmtInt(t.cache_creation_tokens)),
        tile("Cost", fmtCost(t.cost_usd)),
      ),
      usageTable("By day", "Day", "day", data.by_day),
      usageTable("By model", "Model", "model", data.by_model),
      usageTable("By channel", "Channel", "source", data.by_channel),
    );
  }

  daySelect.addEventListener("change", () => {
    days = Number(daySelect.value);
    load().catch(showError);
  });
  view.replaceChildren(pageHead("Usage", "Tokens and cost per day, model and channel.", null, daySelect), host);
  await load();
}

// ============================================================
// Router & bootstrap
// ============================================================

const ROUTES = {
  status: renderStatus,
  history: renderHistory,
  usage: renderUsage,
  logs: renderLogs,
  inbox: renderInbox,
  doctor: renderDoctor,
  persona: renderPersona,
  prompts: renderPrompts,
  knowledge: (seq, param) => renderSkills(seq, "knowledge", param),
  actions: (seq, param) => renderSkills(seq, "actions", param),
  web: renderWebChannel,
  telegram: renderTelegramChannel,
  voice: renderVoiceChannel,
  webhooks: renderWebhooksChannel,
  schedule: renderSchedule,
  reflection: renderReflectionChannel,
  setup: renderOverview,
  models: renderModels,
  integrations: renderIntegrations,
  bridge: renderBridge,
  users: renderUsers,
  system: renderSystem,
};

function closeMobileNav() {
  document.body.classList.remove("nav-open");
  menuBtn.setAttribute("aria-expanded", "false");
}

menuBtn.addEventListener("click", () => {
  const open = document.body.classList.toggle("nav-open");
  menuBtn.setAttribute("aria-expanded", String(open));
});
navScrim.addEventListener("click", closeMobileNav);
nav.addEventListener("click", closeMobileNav);

// A page that names its open item in the address (a prompt, a profile) does it without a navigation.
function setHash(hash) {
  history.replaceState(null, "", hash);
  currentHash = hash;
}

async function navigate() {
  if (unsaved !== null && unsaved() && !confirm("Discard unsaved changes?")) {
    // Stay: put the address back to the page that is still open.
    history.replaceState(null, "", currentHash);
    return;
  }
  runTeardowns();
  clearBanner();
  closeMobileNav();

  const seq = ++renderSeq;
  currentHash = location.hash;
  pageState = [];
  const rawHash = location.hash.replace(/^#/, "");
  const slash = rawHash.indexOf("/");
  const route = rawHash === "" ? "status" : (slash === -1 ? rawHash : rawHash.slice(0, slash));
  const param = slash === -1 ? null : decodeURIComponent(rawHash.slice(slash + 1));

  for (const a of nav.querySelectorAll("a[data-route]")) {
    a.setAttribute("aria-current", a.dataset.route === route ? "page" : "false");
  }

  document.body.classList.toggle("wide", WIDE_ROUTES.has(route));
  view.replaceChildren(el("div", { className: "empty-state", textContent: "Loading..." }));

  if (!Object.hasOwn(ROUTES, route)) {
    showBanner("error", `There is no section #${route}.`);
    view.replaceChildren(el(
      "p",
      { className: "head-actions" },
      el("a", { href: "#status", className: "btn btn-primary", textContent: "Go to Status" }),
      el("a", { href: "#setup", className: "btn", textContent: "Setup overview" }),
    ));
    return;
  }
  try {
    await ROUTES[route](seq, param);
    if (seq === renderSeq) await syncAside();
  } catch (err) {
    showError(err);
  }
}

window.addEventListener("beforeunload", (e) => {
  if (unsaved !== null && unsaved()) e.preventDefault();
});

async function syncMe() {
  me = await api("/api/admin/me");
  adminUserEl.textContent = `Signed in as ${me.name}`;
  // The remote browser opens in its own tab on its own origin: its screen shows other sites, which must not
  // be framed inside this one.
  const browserInfo = await api("/api/admin/browser");
  const browserLink = document.getElementById("browser-link");
  browserLink.hidden = !browserInfo.configured;
  if (browserInfo.configured) {
    let target = `${browserInfo.url}${browserInfo.url.includes("?") ? "&" : "?"}autoconnect=1`;
    // browser.vnc_password is optional in config.json: null means the view asks for none.
    if (browserInfo.password !== null) target += `&password=${encodeURIComponent(browserInfo.password)}`;
    browserLink.href = target;
  }
  await syncChannelDots();
}

async function boot() {
  try {
    await syncMe();
  } catch (err) {
    showError(err);
    return;
  }
  window.addEventListener("hashchange", navigate);
  await navigate();
}

boot();

// Copy buttons of code blocks in rendered answers (renderMarkdown).
document.addEventListener("click", async (e) => {
  const btn = e.target.closest(".copy-btn");
  if (btn === null) return;
  await navigator.clipboard.writeText(btn.parentElement.querySelector("pre").textContent);
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = "Copy"; }, 1500);
});
