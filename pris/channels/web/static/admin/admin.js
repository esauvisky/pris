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

let me = null;
let renderSeq = 0;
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
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) {
      for (const item of child) {
        if (item !== null && item !== undefined && item !== false) node.append(item);
      }
    } else {
      node.append(child);
    }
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
  if (state === "up" || state === "connected" || state === "ok") return badge(state, "ok");
  if (state === "starting" || state === "degraded" || state === "running") return badge(state, "warn");
  if (state === "down" || state === "failed" || state === "error") return badge(state, "err");
  if (state === "disabled" || state === "not_started" || state === "unknown") return badge(state, "muted");
  return badge(state, "warn");
}

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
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
  return "task";
}

function taskKindLabel(kind) {
  switch (kind) {
    case "subagent": return "Subagent";
    case "shell": return "Shell";
    case "monitor": return "Monitor";
    default: return "Task";
  }
}

function taskKindVariant(kind) {
  switch (kind) {
    case "subagent": return "accent";
    case "shell": return "warn";
    case "monitor": return "ok";
    default: return "muted";
  }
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

function renderMarkdown(text, convId) {
  const html = DOMPurify.sanitize(marked.parse(text));
  const holder = document.createElement("div");
  holder.innerHTML = html;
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

function showBanner(kind, message) {
  banner.className = `banner-${kind}`;
  banner.replaceChildren(
    el("div", { className: "banner-msg", textContent: message }),
    el("button", {
      type: "button",
      className: "banner-close",
      "aria-label": "Dismiss",
      onClick: clearBanner,
    }),
  );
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

// Proxy model catalog is optional on #models and #cron: a 502 shows a terse notice while allowing typed model ids.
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
// Section 1: #status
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
      el("td", { className: "mono", textContent: name }),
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
            el("th", { textContent: "Configured" }),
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
            return el(
              "div",
              { className: "task-item" },
              badge(taskKindLabel(t.kind), taskKindVariant(t.kind)),
              el("span", { className: "task-desc", title: t.description, textContent: t.description }),
              t.last_tool !== null ? badge(t.last_tool, "muted") : null,
              tElapsed,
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
            ? el("div", { className: "badge-row q-options" }, q.options.map((opt) => badge(opt, "muted")))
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

  // Pending purchase approvals
  let approvalsContent;
  if (data.pending_approvals.length === 0) {
    approvalsContent = el("div", { className: "empty-state", textContent: "No pending approvals." });
  } else {
    const aRows = data.pending_approvals.map((a) => {
      const waitCell = el("td", { className: "mono", textContent: fmtElapsed(Date.now() - a.created_at * 1000) });
      elapsedCells.push({ cell: waitCell, startedAt: a.created_at });
      const decide = (btn, approve) => runAction(btn, async () => {
        const res = await api(`/api/admin/approvals/${encodeURIComponent(a.id)}/decide`, { method: "POST", body: { approve } });
        showOk(`Purchase ${res.status}.`);
        await renderStatus(seq);
      });
      const approveBtn = el("button", { type: "button", className: "btn btn-primary btn-sm", textContent: "Approve", onClick: () => decide(approveBtn, true) });
      const denyBtn = el("button", { type: "button", className: "btn btn-danger btn-sm", textContent: "Deny", onClick: () => decide(denyBtn, false) });
      return el(
        "tr",
        null,
        el("td", null, el("a", { href: `#history/${encodeURIComponent(a.conversation_id)}`, className: "mono", textContent: a.conversation_id.slice(0, 12) })),
        el("td", { textContent: a.user_name }),
        el("td", null, el("div", { className: "q-text", textContent: a.summary })),
        el("td", { className: "mono", style: "white-space:nowrap", textContent: `R$ ${a.amount.toFixed(2)}` }),
        waitCell,
        // Deciding needs manage_users; the page itself only needs admin_panel.
        el("td", { className: "actions" }, el("div", { className: "actions-inner" }, approveBtn, denyBtn)),
      );
    });
    approvalsContent = el(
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
            el("th", { textContent: "User" }),
            el("th", { textContent: "Purchase" }),
            el("th", { textContent: "Amount" }),
            el("th", { textContent: "Waiting" }),
            el("th", { className: "actions", textContent: "Action" }),
          ),
        ),
        el("tbody", null, aRows),
      ),
    );
  }

  const approvalsCard = el(
    "section",
    { className: "card" },
    el(
      "div",
      { className: "card-head" },
      el("h2", { textContent: `Pending approvals (${data.pending_approvals.length})` }),
    ),
    approvalsContent,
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
  if (data.pending_approvals.length === 0) nothing.push("no pending approvals");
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
      el("div", null, el("h1", { textContent: "Status" }), pageSub),
      el("div", { className: "head-actions" }, restartBtn, refreshBtn),
    ),
    el(
      "div",
      { className: "stack" },
      restartCard,
      quiet,
      data.running_turns.length > 0 ? turnsCard : null,
      data.pending_questions.length > 0 ? questionsCard : null,
      data.pending_approvals.length > 0 ? approvalsCard : null,
      data.recent_errors.length > 0 ? errorsCard : null,
      el("div", { className: "grid-2" }, channelsCard, mcpCard),
      overrideRows.length > 0 ? overridesCard : null,
    ),
  );
}

// ============================================================
// Section 2: #users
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
      el("h1", { textContent: "Users" }),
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
      el("label", { className: "check-field", title: isSelf ? "Cannot change your own admin flag" : "" }, adminCheck, el("span", { textContent: "Admin panel, users, restart, model choice, purchase approvals" })),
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
  if (seq !== renderSeq) return;
  let selected = userId;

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
          el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title", textContent: u.name })),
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
      historyEmptyText: "No changes recorded yet.",
      base: null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved ${profile.path} (${res.commit.slice(0, 7)}).` : `No changes in ${profile.path}.`;
      },
      reload: () => openProfile(id),
    });
  }

  view.replaceChildren(
    el(
      "div",
      { className: "page-head" },
      el("h1", { textContent: "Profiles" }),
      el("div", { className: "head-actions" }, el("a", { className: "btn btn-ghost", href: "#users", textContent: "All users" })),
    ),
    wb.root,
  );

  drawList();
  await openProfile(userId);
}

// ============================================================
// Section 3: #models and #channels
// ============================================================

async function renderModels(seq) {
  const [data, modelRes, cfg] = await Promise.all([api("/api/admin/roles"), fetchModelsOptional(), api("/api/admin/config")]);
  if (seq !== renderSeq) return;
  // A save re-renders this page under the same seq: end the previous render's sign-in poll loop.
  runTeardowns();

  const datalist = el("datalist", { id: "roles-models-list" }, modelRes.models.map((id) => el("option", { value: id })));
  // A role a channel uses cannot be removed here; switch the channel to another role first.
  const used = new Set(Object.values(data.channels).flatMap((ch) =>
    [ch.main.role, ch.subagent.role].concat(ch.abliterate !== null ? [ch.abliterate.role] : [])));
  // One row per role: name, model, sampling, remove.
  const grid = "display:grid;grid-template-columns:minmax(120px,180px) minmax(160px,1fr) minmax(200px,1.4fr) auto;gap:8px;align-items:center";
  const rows = [];
  const host = el("div", { className: "stack", style: "gap:8px" });
  const draw = () => host.replaceChildren(
    el("div", { className: "muted", style: grid },
      el("span", { textContent: "Role" }),
      el("span", { textContent: "Model" }),
      el("span", { textContent: "Sampling (JSON, sent with every request of a turn whose main agent runs on the role)" }),
      el("span")),
    ...rows.map((r) => r.node),
  );
  const addRow = (name, role) => {
    const required = data.required_roles.includes(name);
    const row = {
      name: el("input", { type: "text", className: "mono", required: true, readOnly: required, value: name, placeholder: "e.g. background" }),
      model: el("input", { type: "text", list: "roles-models-list", required: true, value: role.model }),
      sampling: el("input", {
        type: "text",
        className: "mono",
        placeholder: 'Model defaults, e.g. {"temperature": 0.7, "top_p": 0.9}',
        value: role.sampling !== null ? JSON.stringify(role.sampling) : "",
      }),
    };
    const remove = el("button", {
      type: "button",
      className: "btn",
      textContent: "Remove",
      disabled: required || used.has(name),
      title: required ? "Every config sets this role." : used.has(name) ? "A channel uses this role." : "",
      onClick: () => { rows.splice(rows.indexOf(row), 1); draw(); },
    });
    // .field gives the inputs the panel's input style.
    row.node = el("div", { style: grid }, ...[row.name, row.model, row.sampling].map((input) => el("div", { className: "field" }, input)), remove);
    rows.push(row);
  };
  for (const [name, role] of Object.entries(data.models)) addRow(name, role);
  draw();

  const addBtn = el("button", { type: "button", className: "btn", textContent: "Add role", onClick: () => { addRow("", { model: "", sampling: null }); draw(); } });
  const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save models" });
  const form = el(
    "form",
    {
      className: "stack",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(saveBtn, async () => {
          const models = {};
          for (const r of rows) {
            const name = r.name.value.trim();
            if (name in models) throw new Error(`Role ${name} is listed twice.`);
            models[name] = {
              model: r.model.value.trim(),
              sampling: r.sampling.value.trim() === "" ? null : JSON.parse(r.sampling.value),
            };
          }
          await api("/api/admin/roles", { method: "PUT", body: { models } });
          showOk("Models saved.");
          await renderModels(seq);
        });
      },
    },
    el("div", { className: "inline-notice", textContent: `${data.required_roles.join(" and ")} are required; abliterated and any other role are optional. Each channel picks its roles in Channels.` }),
    modelRes.error !== null
      ? el("div", { className: "inline-notice", textContent: `Proxy model list unavailable (${modelRes.error}). Type model IDs directly.` })
      : null,
    datalist,
    el(
      "section",
      { className: "card" },
      el("div", { className: "card-head" }, el("h2", { textContent: "Roles" })),
      el("div", { className: "card-body" }, host),
      el("div", { className: "card-foot" }, addBtn, saveBtn),
    ),
  );

  view.replaceChildren(
    el("div", { className: "page-head" }, el("h1", { textContent: "Models" })),
    el("div", { className: "stack" }, form, renderDecisionCard(cfg, seq)),
  );
}

// The voice opener option: the openers by estimated answer time. Returns its fields and a reader of its value.
function openerFields(op) {
  const secondsInput = (value) => el("input", { type: "number", step: "1", min: "1", value: String(value) });
  const opSilent = secondsInput(op !== null ? op.silent_below_seconds : 10);
  const opWait = secondsInput(op !== null ? op.wait_up_to_seconds : 30);
  const opDelay = el("input", { type: "text", value: op !== null ? op.delay_message : "[fast] Sorry for the wait, this will probably take {{minutes}} more minutes." });
  // Openers for longer estimates: each covers estimates up to its seconds; the last one covers the rest.
  const longRows = [];
  const longHost = el("div", { className: "stack" });
  const drawLong = () => {
    longHost.replaceChildren(...longRows.map((row, i) => {
      const last = i === longRows.length - 1;
      row.upTo.hidden = last;
      row.unit.hidden = last;
      row.label.textContent = last ? "longer" : "up to";
      return row.node;
    }));
  };
  const addLong = (upTo, text) => {
    const row = {
      upTo: el("input", { type: "number", step: "1", min: "1", value: upTo === null ? "" : String(upTo), style: "max-width:110px" }),
      label: el("span", { className: "muted", style: "white-space:nowrap;min-width:52px" }),
      unit: el("span", { className: "muted", textContent: "s" }),
      text: el("input", { type: "text", value: text }),
    };
    const remove = el("button", { type: "button", className: "btn", textContent: "Remove", onClick: () => {
      if (longRows.length === 1) return;
      longRows.splice(longRows.indexOf(row), 1);
      drawLong();
    } });
    row.node = el("div", { className: "badge-row", style: "flex-wrap:nowrap;gap:8px" }, row.label, row.upTo, row.unit, row.text, remove);
    longRows.push(row);
  };
  (op !== null ? op.long_openers : [
    { up_to_seconds: 90, text: "[fast] Sure, but this will probably take me a minute or so." },
    { up_to_seconds: 240, text: "[fast] Sure, this will take about three minutes, so hold tight." },
    { up_to_seconds: null, text: "[fast] Sure, this will take a while. I'll tell you when it's done." },
  ]).forEach((o) => addLong(o.up_to_seconds, o.text));
  drawLong();
  const addLongBtn = el("button", { type: "button", className: "btn", textContent: "Add opener", onClick: () => {
    // The new row goes before the last one, which keeps covering every longer estimate.
    const last = longRows.pop();
    addLong(null, "");
    longRows.push(last);
    drawLong();
  } });
  return {
    fields: [
      el("div", { className: "field" }, el("label", { textContent: "No opener below (seconds)" }), opSilent),
      el("div", { className: "field" }, el("label", { textContent: "Opener and wait up to (seconds)" }), opWait),
      el("div", { className: "field full" }, el("label", { textContent: "Longer: say this, then announce the answer when ready" }), longHost, el("div", { style: "margin-top:6px" }, addLongBtn)),
      el("div", { className: "field full" }, el("label", { textContent: "Said when an awaited answer runs past the wait ({{minutes}} = model estimate)" }), opDelay),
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

async function renderChannels(seq) {
  const data = await api("/api/admin/roles");
  if (seq !== renderSeq) return;

  const roleNames = Object.keys(data.models);
  const roleSelect = (value) => {
    const s = el("select", null, roleNames.map((r) => el("option", { value: r, textContent: `${r} (${data.models[r].model})` })));
    s.value = value;
    return s;
  };
  const effortSelect = (value) => {
    const s = el("select", null, data.efforts.map((e) => el("option", { value: e, textContent: e })));
    s.value = value;
    return s;
  };
  const probInput = (value) => el("input", { type: "number", step: "0.01", min: "0.01", max: "1", value: String(value) });
  // Each option is switched on its own and asks the decision model: without one, none can be switched on.
  const option = (label, on, fields) => {
    const box = el("input", { type: "checkbox", checked: on, disabled: !data.decision_on && !on });
    const body = el("div", { className: "form-grid", style: "margin-top:8px", hidden: !on }, ...fields);
    box.addEventListener("change", () => { body.hidden = !box.checked; });
    return { box, node: el("div", { style: "margin-top:14px" }, el("label", { className: "check-field" }, box, el("span", { textContent: label })), body) };
  };
  const probOption = (label, fieldLabel, value, fallback) => {
    const input = probInput(value !== null ? value : fallback);
    const opt = option(label, value !== null, [el("div", { className: "field" }, el("label", { textContent: fieldLabel }), input)]);
    return { node: opt.node, read: () => (opt.box.checked ? Number(input.value) : null) };
  };

  const readers = {};
  const cards = data.channel_names.map((name) => {
    const ch = data.channels[name];
    const mainRole = roleSelect(ch.main.role);
    const mainEffort = effortSelect(ch.main.effort);
    const subRole = roleSelect(ch.subagent.role);
    const subEffort = effortSelect(ch.subagent.effort);

    const effortBoxes = data.efforts.map((e) => {
      const box = el("input", { type: "checkbox", checked: ch.efforts !== null ? ch.efforts.includes(e) : ["low", "medium", "high"].includes(e) });
      return { effort: e, box, node: el("label", { className: "check-field" }, box, el("span", { textContent: e })) };
    });
    const useEf = option("Let the decision model pick the effort per message (a chat's /effort still wins)", ch.efforts !== null, [
      el("div", { className: "field full" }, el("label", { textContent: "Efforts to pick from (only those the turn's model accepts are offered)" }), el("div", { className: "badge-row" }, ...effortBoxes.map((b) => b.node))),
    ]);
    const ablRole = roleSelect(ch.abliterate !== null ? ch.abliterate.role : roleNames.includes("abliterated") ? "abliterated" : roleNames[0]);
    const ablProb = probInput(ch.abliterate !== null ? ch.abliterate.probability : 0.5);
    const useAbl = option("Ask the decision model whether to run on an abliterated role, when a refusal or a worse answer is likely (a chat's /model still wins)", ch.abliterate !== null, [
      el("div", { className: "field" }, el("label", { textContent: "Role (main agent and subagent)" }), ablRole),
      el("div", { className: "field" }, el("label", { textContent: "At ABLITERATED probability" }), ablProb),
    ]);

    const extras = [];
    const extraReads = [];
    if (name === "voice") {
      const fresh = probOption("Start a new conversation for a new topic (replaces the 20-minute cutoff)", "New conversation at NEW probability", ch.new_probability, 0.5);
      const opener = openerFields(ch.opener);
      const useOp = option("Pick the opener by the estimated answer time", ch.opener !== null, opener.fields);
      const followUp = probOption("Reopen the mic when a late answer expects a reply (replaces 'ends with ?')", "Follow-up at YES probability", ch.follow_up_probability, 0.5);
      extras.push(fresh.node, useOp.node, followUp.node);
      extraReads.push(() => ({
        new_probability: fresh.read(),
        opener: useOp.box.checked ? opener.read() : null,
        follow_up_probability: followUp.read(),
      }));
    }
    if (name === "reflect") {
      const close = probOption("Offer only the Telegram topics likely finished for closing (otherwise every open topic is offered)", "Offer at CLOSE probability", ch.close_topic_probability, 0.8);
      extras.push(close.node);
      extraReads.push(() => ({ close_topic_probability: close.read() }));
    }

    readers[name] = () => {
      const out = {
        main: { role: mainRole.value, effort: mainEffort.value },
        subagent: { role: subRole.value, effort: subEffort.value },
        efforts: useEf.box.checked ? effortBoxes.filter((b) => b.box.checked).map((b) => b.effort) : null,
        abliterate: useAbl.box.checked ? { role: ablRole.value, probability: Number(ablProb.value) } : null,
      };
      for (const read of extraReads) Object.assign(out, read());
      return out;
    };

    return el(
      "section",
      { className: "card" },
      el("div", { className: "card-head" }, el("h2", { className: "mono", textContent: name })),
      el(
        "div",
        { className: "card-body" },
        el(
          "div",
          { className: "form-grid" },
          el("div", { className: "field" }, el("label", { textContent: "Main agent role" }), mainRole),
          el("div", { className: "field" }, el("label", { textContent: "Main agent effort" }), mainEffort),
          el("div", { className: "field" }, el("label", { textContent: "Subagent role" }), subRole),
          el("div", { className: "field" }, el("label", { textContent: "Subagent effort" }), subEffort),
        ),
        el("h3", { className: "subsection-title", style: "margin-top:18px", textContent: "Decision model" }),
        useEf.node,
        useAbl.node,
        ...extras,
      ),
    );
  });

  const saveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save channels" });
  const form = el(
    "form",
    {
      className: "stack",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(saveBtn, async () => {
          const channels = {};
          for (const name of data.channel_names) channels[name] = readers[name]();
          await api("/api/admin/channels", { method: "PUT", body: { channels } });
          showOk("Channels saved.");
          await renderChannels(seq);
        });
      },
    },
    data.decision_on
      ? null
      : el("div", { className: "inline-notice", textContent: "The decision model options need a decision model: set one up in Models." }),
    cards,
    el("div", { className: "head-actions", style: "justify-content:flex-end" }, saveBtn),
  );

  view.replaceChildren(
    el("div", { className: "page-head" }, el("h1", { textContent: "Channels" })),
    form,
  );
}

// The decision model's connection: how to reach it. Each channel says whether and how it uses it (#channels).
function renderDecisionCard(cfg, seq) {
  const decOn = cfg.decision.enabled;
  // decision.refresh is null for an access token that does not expire.
  const decRefresh = decOn ? cfg.decision.refresh : null;
  const decEnabled = el("input", { type: "checkbox", checked: decOn });
  const decUrl = el("input", { type: "url", value: decOn ? cfg.decision.url : "" });
  const decModel = el("input", { type: "text", className: "mono", value: decOn ? cfg.decision.model : "" });
  const decToken = el("input", { type: "text", className: "mono", value: decOn ? cfg.decision.access_token : "" });
  const decRefEnabled = el("input", { type: "checkbox", checked: decRefresh !== null });
  const decRefUrl = el("input", { type: "url", value: decRefresh !== null ? decRefresh.url : "" });
  const decRefDevice = el("input", { type: "url", value: decRefresh !== null ? decRefresh.device_url : "" });
  const decRefClient = el("input", { type: "text", className: "mono", value: decRefresh !== null ? decRefresh.client_id : "" });
  const decRefToken = el("input", { type: "text", className: "mono", value: decRefresh !== null ? decRefresh.refresh_token : "" });
  const decRefExpires = el("input", { type: "text", className: "mono", placeholder: "2026-01-31T12:00:00Z", value: decRefresh !== null ? decRefresh.expires_at : "" });
  const decRefFields = el(
    "div",
    { className: "form-grid", style: "margin-top:12px", hidden: decRefresh === null },
    el("div", { className: "field full" }, el("label", { textContent: "Token URL" }), decRefUrl),
    el("div", { className: "field full" }, el("label", { textContent: "Device sign-in URL" }), decRefDevice),
    el("div", { className: "field" }, el("label", { textContent: "Client ID" }), decRefClient),
    el("div", { className: "field" }, el("label", { textContent: "Refresh token" }), decRefToken),
    el("div", { className: "field full" }, el("label", { textContent: "Access token expires (ISO 8601 with offset)" }), decRefExpires),
  );
  decRefEnabled.addEventListener("change", () => { decRefFields.hidden = !decRefEnabled.checked; });
  // A new device sign-in replaces both tokens, for a login that was revoked or a first setup.
  const signInStatus = el("div", { className: "muted", style: "margin-top:8px" });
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
        showOk("Decision model signed in.");
        await renderModels(seq);
        return;
      }
      if (poll.slow_down) intervalMs += 5000;
    }
    if (!signInCancelled && seq === renderSeq) {
      signInStatus.textContent = "The sign-in expired before it was approved.";
    }
  }));

  const decFields = el(
    "div",
    { hidden: !decOn },
    el(
      "div",
      { className: "form-grid", style: "margin-top:12px" },
      el("div", { className: "field full" }, el("label", { textContent: "Decision URL" }), decUrl),
      el("div", { className: "field" }, el("label", { textContent: "Model" }), decModel),
      el("div", { className: "field" }, el("label", { textContent: "Access token" }), decToken),
    ),
    el("label", { className: "check-field", style: "margin-top:12px" }, decRefEnabled, el("span", { textContent: "Refresh the access token before it expires" })),
    decRefFields,
    decRefresh !== null ? el("div", { style: "margin-top:10px" }, signInBtn, signInStatus) : null,
  );
  decEnabled.addEventListener("change", () => { decFields.hidden = !decEnabled.checked; });
  const decSaveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save decision model" });
  const decisionCard = el(
    "form",
    {
      className: "card",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(decSaveBtn, async () => {
          const patch = decEnabled.checked
            ? {
                enabled: true,
                url: decUrl.value.trim(),
                model: decModel.value.trim(),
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
          await api("/api/admin/config", { method: "PUT", body: { decision: patch } });
          showOk("Decision model settings saved.");
          await renderModels(seq);
        });
      },
    },
    el("div", { className: "card-head" }, el("h2", { textContent: "Decision model" })),
    el(
      "div",
      { className: "card-body" },
      el("label", { className: "check-field" }, decEnabled, el("span", { textContent: "Use a decision model (System One)" })),
      decFields,
    ),
    el("div", { className: "card-foot" }, decSaveBtn),
  );

  return decisionCard;
}

// ============================================================
// File workbench: resizable list | history | editor columns with a side-by-side change view
// (shared by #prompts, #skills and #memory)
// ============================================================

const WB_COL_MIN = 180;
const WB_COL_MAX = 640;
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

  const histPanel = el("section", { className: "card wb-hist", "aria-label": "File history" });
  const mainPanel = el("section", { className: "card wb-main" });
  const root = el(
    "div",
    { className: "wb" },
    listPanel,
    divider("list", "Resize file list"),
    histPanel,
    divider("hist", "Resize history"),
    mainPanel,
  );
  setCol("list", cols.list);
  setCol("hist", cols.hist);

  let doc = null;
  let entries = [];
  let selected = "current"; // "current" | "base" | commit sha
  let isDirty = () => false;
  let closeMain = () => {};
  let openSeq = 0;

  view.classList.add("view-wide");
  registerTeardown(() => {
    view.classList.remove("view-wide");
    closeMain();
  });

  function setCol(key, px) {
    cols[key] = Math.min(WB_COL_MAX, Math.max(WB_COL_MIN, Math.round(px)));
    root.style.setProperty(`--wb-${key}`, `${cols[key]}px`);
  }

  function divider(key, label) {
    const node = el("div", { className: "wb-divider", role: "separator", tabindex: "0", "aria-orientation": "vertical", "aria-label": label });
    node.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      node.setPointerCapture(e.pointerId);
      node.classList.add("dragging");
      const startX = e.clientX;
      const startWidth = cols[key];
      const move = (ev) => setCol(key, startWidth + ev.clientX - startX);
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
      setCol(key, cols[key] + (e.key === "ArrowLeft" ? -16 : 16));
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
          el("div", { className: "badge-row" }, el("h2", { className: "mono", textContent: doc.title }), doc.badges),
          sub,
        ),
        el("div", { className: "head-actions" }, actions),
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
    setMain([...doc.actions, saveButton(doc.saveLabel, () => editor.value)], null, [doc.note, editor]);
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
// Section 4: #prompts
// ============================================================

async function renderPrompts(seq) {
  let listing = await api("/api/admin/prompts");
  if (seq !== renderSeq) return;

  // part: which file of a prompt is open: its base ("override"), its "extra" text or its "command" script.
  let selected = null; // { kind: "persona" | "prompt", name: string, part?: string }
  if (listing.persona.length > 0) selected = { kind: "persona", name: listing.persona[0].name };
  else if (listing.prompts.length > 0) selected = { kind: "prompt", name: listing.prompts[0].name };

  const listScroll = el("div", { className: "list-scroll" });
  const wb = createWorkbench("prompts", el("section", { className: "card list-panel" }, listScroll));

  function drawList() {
    listScroll.replaceChildren();
    listScroll.append(el("div", { className: "list-group-title", textContent: "Persona files" }));
    for (const p of listing.persona) {
      const active = selected !== null && selected.kind === "persona" && selected.name === p.name;
      const sizeLabel = p.size < 1024
        ? `${p.size} B`
        : p.size < 1024 * 1024
          ? `${(p.size / 1024).toFixed(1)} KB`
          : `${(p.size / (1024 * 1024)).toFixed(1)} MB`;
      const b = p.required ? badge("required", "accent") : (p.exists ? badge(sizeLabel, "muted") : badge("missing", "warn"));
      listScroll.append(
        el(
          "button",
          {
            type: "button",
            className: "list-btn",
            "aria-current": active ? "true" : "false",
            onClick: () => selectItem("persona", p.name),
          },
          el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title mono", textContent: p.name }), b),
        ),
      );
    }

    listScroll.append(el("div", { className: "list-group-title", textContent: "Prompts" }));
    for (const pr of listing.prompts) {
      const active = selected !== null && selected.kind === "prompt" && selected.name === pr.name;
      const statusBadge = pr.has_override
        ? badge(pr.has_shipped ? "override" : "custom", "accent")
        : badge("default", "muted");
      listScroll.append(
        el(
          "button",
          {
            type: "button",
            className: "list-btn",
            "aria-current": active ? "true" : "false",
            onClick: () => selectItem("prompt", pr.name),
          },
          el(
            "div",
            { className: "list-btn-top" },
            el("span", { className: "list-btn-title mono", textContent: pr.name }),
            el("span", { className: "badge-row" }, statusBadge, pr.has_extra ? badge("+extra", "accent") : null, pr.has_command ? badge("+command", "accent") : null),
          ),
        ),
      );
    }
  }

  async function selectItem(kind, name, part = "override") {
    if (!wb.confirmDiscard()) return;
    try {
      await openItem(kind, name, part);
    } catch (err) {
      showError(err);
    }
  }

  async function openItem(kind, name, part = "override") {
    selected = { kind, name, part };
    drawList();
    const doc = kind === "persona" ? await personaDoc(name) : await promptDoc(name, part);
    if (seq !== renderSeq) return;
    await wb.open(doc);
  }

  async function reload(kind, name, part = "override") {
    listing = await api("/api/admin/prompts");
    await openItem(kind, name, part);
  }

  async function personaDoc(name) {
    const url = `/api/admin/persona/${encodeURIComponent(name)}`;
    const p = await api(url);
    const badges = [];
    if (p.required) badges.push(badge("required", "accent"));
    if (!p.exists) badges.push(badge("not created yet", "warn"));
    return {
      title: p.name,
      badges,
      note: null,
      content: p.content,
      readOnly: false,
      saveLabel: "Save",
      actions: [],
      history: { kind: "persona", name },
      historyEmptyText: "No changes recorded yet.",
      base: null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved ${name} (${res.commit.slice(0, 7)}).` : `No changes in ${name}.`;
      },
      reload: () => reload("persona", name),
    };
  }

  // The three files of a prompt open one at a time; these buttons switch between them.
  function promptPartTabs(name, part, pr) {
    const parts = [
      ["override", "Base"],
      ["extra", pr.extra !== null ? "Extra" : "Extra (none)"],
      ["command", pr.command !== null ? "Command" : "Command (none)"],
    ];
    return parts.map(([key, label]) => el("button", {
      type: "button",
      className: key === part ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm",
      disabled: key === part,
      textContent: label,
      onClick: () => selectItem("prompt", name, key),
    }));
  }

  // An extra is appended after the base on every load: .extra.md text (with the base's placeholders), or the output
  // of the .extra.sh command, run each time (generated data that has to be current).
  function promptAdditionDoc(name, part, pr, url) {
    const partUrl = `${url}/${part}`;
    const current = pr[part];
    const deleteBtn = el("button", {
      type: "button",
      className: "btn btn-danger",
      disabled: current === null,
      textContent: part === "extra" ? "Delete extra" : "Delete command",
      onClick: () => {
        if (!confirm(`Delete the ${part} of "${name}"?`)) return;
        runAction(deleteBtn, async () => {
          const res = await api(partUrl, { method: "DELETE" });
          showOk(res.commit !== null ? `Deleted ${name} ${part} (${res.commit.slice(0, 7)}).` : `Deleted ${name} ${part}.`);
          await reload("prompt", name, part);
        });
      },
    });
    const output = el("pre", { className: "mono", hidden: true, style: "max-height:240px;overflow:auto;white-space:pre-wrap" });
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
    const note = part === "extra"
      ? el("div", { className: "muted", textContent: "Appended after the base prompt on every load; takes the base's placeholders." })
      : el("div", null, el("div", { className: "muted", textContent: "A shell script run on every load of this prompt; its output is appended as it is." }), output);
    return {
      title: `${pr.name} ${part}`,
      badges: promptPartTabs(name, part, pr),
      note,
      content: current !== null ? current : "",
      readOnly: false,
      saveLabel: part === "extra" ? "Save extra" : "Save command",
      actions: [runBtn, deleteBtn].filter((b) => b !== null),
      history: { kind: "prompt", name },
      historyEmptyText: "No changes recorded yet.",
      base: { label: "Base prompt", content: pr.override !== null ? pr.override : pr.shipped },
      save: async (content) => {
        const res = await api(partUrl, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved ${name} ${part} (${res.commit.slice(0, 7)}).` : `No changes in ${name} ${part}.`;
      },
      reload: () => reload("prompt", name, part),
    };
  }

  async function promptDoc(name, part) {
    const url = `/api/admin/prompts/${encodeURIComponent(name)}`;
    const pr = await api(url);
    if (part !== "override") return promptAdditionDoc(name, part, pr, url);
    const resetBtn = el("button", {
      type: "button",
      className: "btn btn-danger",
      disabled: !pr.has_override || pr.shipped === null,
      textContent: "Reset to default",
      onClick: () => {
        if (!confirm(`Remove override for "${name}" and restore shipped default?`)) return;
        runAction(resetBtn, async () => {
          const res = await api(url, { method: "DELETE" });
          showOk(res.commit !== null ? `Reset ${name} to default (${res.commit.slice(0, 7)}).` : `Reset ${name} to default.`);
          await reload("prompt", name);
        });
      },
    });
    const placeholderRow = pr.placeholders.length > 0
      ? el(
          "div",
          { className: "placeholders" },
          el("span", { className: "muted", textContent: "Placeholders:" }),
          pr.placeholders.map((ph) => badge(`{{${ph}}}`, "muted")),
        )
      : null;
    return {
      title: pr.name,
      badges: [pr.has_override ? badge(pr.shipped !== null ? "override" : "custom", "accent") : badge("default", "muted"), ...promptPartTabs(name, part, pr)],
      note: placeholderRow,
      // Without an override the editor starts from the shipped default, so editing begins from it.
      content: pr.override !== null ? pr.override : (pr.shipped !== null ? pr.shipped : ""),
      readOnly: false,
      saveLabel: "Save override",
      actions: [resetBtn],
      history: { kind: "prompt", name },
      historyEmptyText: pr.has_override ? "No changes recorded yet." : "No override yet: this prompt uses the shipped default.",
      base: pr.shipped !== null ? { label: "Shipped default", content: pr.shipped } : null,
      save: async (content) => {
        const res = await api(url, { method: "PUT", body: { content } });
        return res.commit !== null ? `Saved prompt ${name} (${res.commit.slice(0, 7)}).` : `No changes in ${name}.`;
      },
      reload: () => reload("prompt", name),
    };
  }

  view.replaceChildren(
    el("div", { className: "page-head" }, el("h1", { textContent: "Prompts & Persona" })),
    wb.root,
  );

  drawList();
  if (selected !== null) await openItem(selected.kind, selected.name);
}

// ============================================================
// Section 5: #history and #history/<conversation_id>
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

function buildTranscript(convId, events) {
  const container = el("div", { className: "tx-list" });
  if (events.length === 0) {
    container.append(el("div", { className: "empty-state", textContent: "No events recorded." }));
    return container;
  }

  let turnBody = null;
  let stepsMap = new Map();
  let taskStepsMap = new Map();
  const questionsMap = new Map();
  const approvalsMap = new Map();

  function ensureTurn(headerText, ts) {
    stepsMap = new Map();
    taskStepsMap = new Map();
    turnBody = el("div", { className: "tx-body" });
    const head = el(
      "div",
      { className: "tx-user" },
      el("div", { className: "tx-user-text", textContent: headerText }),
      ts !== null ? el("span", { className: "muted mono", style: "font-size:.78rem;white-space:nowrap", textContent: fmtTime(ts) }) : null,
    );
    container.append(el("article", { className: "tx-turn" }, head, turnBody));
  }

  for (const ev of events) {
    try {
      if (ev.type === "user") {
        ensureTurn(ev.text, ev.at !== undefined ? ev.at : null);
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
        continue;
      }

      if (turnBody === null) ensureTurn("(Turn)", null);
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
          } else {
            const orphan = el(
              "details",
              { className: ev.is_error ? "step failed" : "step", open: Boolean(ev.is_error) },
              el("summary", null, el("span", { className: "what", textContent: `Tool result (${ev.tool_use_id})` })),
              outPre,
            );
            turnBody.append(orphan);
          }
          break;
        }
        case "brain": {
          const d = el(
            "details",
            { className: "brain-diff", open: true },
            el("summary", null, el("span", { textContent: `Brain · ${ev.files.join(", ")}` })),
            renderDiffPre(ev.diff),
          );
          turnBody.append(d);
          break;
        }
        case "choices": {
          const box = el(
            "div",
            { className: "choices" },
            ev.items.map((item) => el("span", { className: item.label.startsWith("✓ ") ? "choice active" : "choice", textContent: item.label })),
          );
          turnBody.append(box);
          break;
        }
        case "question": {
          const statusEl = badge("pending", "warn");
          const optionsWrap = ev.options !== null && ev.options.length > 0
            ? el("div", { className: "choices" }, ev.options.map((opt) => el("span", { className: "choice", textContent: opt })))
            : null;
          const answerEl = el("div", { className: "tx-question-answer", hidden: true });
          const card = el(
            "div",
            { className: "tx-question" },
            el("div", { className: "tx-question-head" }, badge("Question", "accent"), statusEl),
            el("div", { className: "tx-question-text", textContent: ev.question }),
            optionsWrap,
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
                chip.classList.toggle("active", chip.textContent === ev.answer);
              }
            }
            rec.answerEl.textContent = `→ ${ev.answer}`;
            rec.answerEl.hidden = false;
          }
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
          if (ev.phase === "done") {
            rec.whatEl.textContent = rec.status !== null ? `${rec.description} · ${rec.status}` : rec.description;
          } else {
            rec.whatEl.textContent = rec.lastTool !== null ? `${rec.description} (${rec.lastTool})` : rec.description;
          }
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
            foot.append(badge("Stopped", "warn"));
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
                el("span", { className: "muted mono", style: "font-size:.76rem", textContent: fmtTime(c.created_at) }),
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
    el("div", { className: "page-head" }, el("h1", { textContent: "History" })),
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
// Section 6: #cron
// ============================================================

async function renderCron(seq) {
  const [data, modelRes, namesData, skillsData] = await Promise.all([
    api("/api/admin/cron"),
    fetchModelsOptional(),
    api("/api/admin/user-names"),
    api("/api/admin/skills"),
  ]);
  if (seq !== renderSeq) return;

  const datalist = el(
    "datalist",
    { id: "cron-models-list" },
    modelRes.models.map((id) => el("option", { value: id })),
  );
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
    const modelInput = el("input", {
      type: "text",
      id: "c-model",
      list: "cron-models-list",
      value: isEdit && existing.model !== null ? existing.model : "",
      placeholder: `Default (${data.default_model})`,
    });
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
            await renderCron(seq);
          });
        },
      },
      el("div", { className: "card-head" }, el("h2", { textContent: isEdit ? `Edit job: ${existing.name}` : "Add cron job" })),
      el(
        "div",
        { className: "card-body form-grid" },
        el("div", { className: "field" }, el("label", { for: "c-name", textContent: "Name" }), nameInput),
        el("div", { className: "field" }, el("label", { for: "c-kind", textContent: "Kind" }), kindSelect),
        schedField,
        runAtField,
        el("div", { className: "field" }, el("label", { for: "c-target", textContent: "Deliver target" }), targetInput),
        el("div", { className: "field" }, el("label", { for: "c-owner", textContent: "Owner (the job runs as this user)" }), ownerSelect),
        el("div", { className: "field" }, el("label", { for: "c-model", textContent: "Model (blank = default)" }), modelInput),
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
    tableBody = el("div", { className: "empty-state", textContent: "No cron jobs configured." });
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
          await renderCron(seq);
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
          await renderCron(seq);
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
            await renderCron(seq);
          });
        },
      });

      const schedText = job.kind === "once"
        ? (job.run_at !== null ? job.run_at : "—")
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
        el("td", { className: "mono" }, `${job.kind}: ${schedText}`),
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

  const schedBanner = el(
    "div",
    { className: "card card-body", style: "display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center" },
    el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Config:" }), data.enabled ? badge("enabled", "ok") : badge("disabled", "muted")),
    el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Scheduler:" }), data.scheduler_running ? badge("running", "ok") : badge("stopped", "warn")),
    el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Default model:" }), el("span", { className: "mono", textContent: data.default_model })),
    data.default_target !== null
      ? el("div", { className: "badge-row" }, el("span", { className: "muted", textContent: "Default target:" }), el("span", { className: "mono", textContent: data.default_target }))
      : null,
  );

  view.replaceChildren(
    el(
      "div",
      { className: "page-head" },
      el("h1", { textContent: "Cron" }),
      el(
        "div",
        { className: "head-actions" },
        el("button", { type: "button", className: "btn btn-ghost", textContent: "Refresh", onClick: () => navigate() }),
        el("button", { type: "button", className: "btn btn-primary", textContent: "Add job", onClick: () => openJobForm(null) }),
      ),
    ),
    datalist,
    el(
      "div",
      { className: "stack" },
      schedBanner,
      modelRes.error !== null
        ? el("div", { className: "inline-notice", textContent: `Proxy model list unavailable (${modelRes.error}). Type model IDs directly.` })
        : null,
      formHost,
      el("section", { className: "card" }, tableBody),
    ),
  );
}

// ============================================================
// Section 7: #brain and #brain/<sha>
// ============================================================

async function renderBrain(seq, initialSha) {
  const limit = 50;
  let offset = 0;
  let commits = [];
  let selectedSha = initialSha;

  const listScroll = el("div", { className: "list-scroll" });
  const detailHost = el("div");

  function drawCommitList(hasMore) {
    listScroll.replaceChildren();
    if (commits.length === 0) {
      listScroll.append(el("div", { className: "empty-state", textContent: "No commits found." }));
      return;
    }
    for (const c of commits) {
      const active = selectedSha !== null && (selectedSha === c.commit || selectedSha === c.short);
      listScroll.append(
        el(
          "button",
          {
            type: "button",
            className: "list-btn",
            "aria-current": active ? "true" : "false",
            onClick: () => {
              selectedSha = c.commit;
              history.replaceState(null, "", `#brain/${encodeURIComponent(c.commit)}`);
              drawCommitList(hasMore);
              loadCommit(c.commit);
            },
          },
          el(
            "div",
            { className: "list-btn-top" },
            el("span", { className: "list-btn-title", textContent: c.subject }),
            el("span", { className: "mono muted", style: "font-size:.76rem", textContent: c.short }),
          ),
          el(
            "div",
            { className: "list-btn-meta" },
            timeEl(c.timestamp),
            el("span", { textContent: "·" }),
            el("span", { textContent: `${c.files.length} file${c.files.length === 1 ? "" : "s"}` }),
          ),
        ),
      );
    }
    if (hasMore) {
      const moreBtn = el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        style: "margin-top:6px",
        textContent: "Load more",
        onClick: () => runAction(moreBtn, async () => {
          offset += limit;
          await loadCommits(true);
        }),
      });
      listScroll.append(moreBtn);
    }
  }

  async function loadCommits(append) {
    const data = await api(`/api/admin/brain/commits?limit=${limit}&offset=${offset}`);
    if (seq !== renderSeq) return;
    commits = append ? commits.concat(data.commits) : data.commits;
    drawCommitList(data.commits.length === limit);
  }

  async function loadCommit(sha) {
    detailHost.replaceChildren(el("div", { className: "card empty-state", textContent: "Loading commit..." }));
    try {
      const c = await api(`/api/admin/brain/commits/${encodeURIComponent(sha)}`);
      if (seq !== renderSeq) return;
      selectedSha = c.commit;
      const revertBtn = el("button", {
        type: "button",
        className: "btn btn-danger",
        textContent: "Revert commit",
        onClick: () => {
          if (!confirm(`Revert commit ${c.short} (${c.subject})?`)) return;
          runAction(revertBtn, async () => {
            const res = await api(`/api/admin/brain/commits/${encodeURIComponent(c.commit)}/revert`, { method: "POST" });
            showOk(res.commit !== null ? `Reverted ${c.short} in new commit ${res.commit.slice(0, 7)}.` : `Reverted ${c.short} (no net diff).`);
            offset = 0;
            selectedSha = res.commit !== null ? res.commit : c.commit;
            await loadCommits(false);
            if (selectedSha !== null) await loadCommit(selectedSha);
          });
        },
      });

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
              el("h2", { textContent: c.subject }),
              el(
                "div",
                { className: "badge-row", style: "margin-top:6px" },
                el("span", { className: "mono muted", style: "font-size:.78rem", textContent: c.commit }),
                el("span", { className: "muted", textContent: "·" }),
                el("span", { className: "muted", style: "font-size:.8rem", textContent: fmtTime(c.timestamp) }),
              ),
            ),
            revertBtn,
          ),
          el(
            "div",
            { className: "card-body stack" },
            el("div", { className: "badge-row" }, c.files.map((f) => badge(f, "muted"))),
            c.diff ? renderDiffPre(c.diff) : el("div", { className: "empty-state", textContent: "Empty diff." }),
          ),
        ),
      );
    } catch (err) {
      showError(err);
    }
  }

  view.replaceChildren(
    el("div", { className: "page-head" }, el("h1", { textContent: "Commits" })),
    el(
      "div",
      { className: "split split-wide" },
      el("section", { className: "card list-panel" }, listScroll),
      detailHost,
    ),
  );

  await loadCommits(false);
  if (seq !== renderSeq) return;

  if (selectedSha !== null) {
    await loadCommit(selectedSha);
  } else if (commits.length > 0) {
    selectedSha = commits[0].commit;
    drawCommitList(commits.length === limit);
    await loadCommit(selectedSha);
  }
}

// ============================================================
// Section 7b: #inbox
// ============================================================

// How many uncommitted brain changes wait for a decision, shown on the nav link.
async function syncInboxCount() {
  const n = (await api("/api/admin/inbox")).files.length;
  const count = document.getElementById("inbox-count");
  count.textContent = String(n);
  count.hidden = n === 0;
}

// The uncommitted changes of the brain: what turns and reflection changed since the last commit. Each one is
// already in effect; committing keeps it, discarding puts the committed version back.
async function renderInbox(seq) {
  const STATUS_VARIANT = { new: "ok", modified: "accent", deleted: "err" };
  let files = [];
  let selectedPath = null;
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

  function drawList() {
    listScroll.replaceChildren();
    if (files.length === 0) listScroll.append(el("div", { className: "empty-state", textContent: "Nothing uncommitted." }));
    for (const f of files) {
      const box = el("input", { type: "checkbox", checked: checked.has(f.path), "aria-label": `Select ${f.path}` });
      box.addEventListener("change", () => {
        if (box.checked) checked.add(f.path); else checked.delete(f.path);
        syncControls();
      });
      listScroll.append(
        el(
          "div",
          { className: "inbox-row" },
          box,
          el(
            "button",
            { type: "button", className: "list-btn", "aria-current": f.path === selectedPath ? "true" : "false", onClick: () => openFile(f.path) },
            el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title mono", textContent: f.path }), badge(f.status, STATUS_VARIANT[f.status])),
          ),
        ),
      );
    }
    syncControls();
  }

  async function reload() {
    files = (await api("/api/admin/inbox")).files;
    if (seq !== renderSeq) return;
    const paths = new Set(files.map((f) => f.path));
    for (const p of [...checked]) if (!paths.has(p)) checked.delete(p);
    await syncInboxCount();
    if (!paths.has(selectedPath)) selectedPath = files.length > 0 ? files[0].path : null;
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
    el("div", { className: "page-head" }, el("h1", { textContent: "Inbox" }), reflectBtn),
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
// Section 8: #skills
// ============================================================

async function renderSkills(seq) {
  let { skills } = await api("/api/admin/skills");
  if (seq !== renderSeq) return;

  let filterText = "";
  let unusedOnly = false;
  let selectedName = skills.length > 0 ? skills[0].name : null;

  const filterInput = el("input", { type: "search", placeholder: "Filter skills..." });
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
        el("label", { className: "check-field" }, unusedCheck, el("span", { textContent: "Not used in 30 days" })),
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
    if (visible.length === 0) listScroll.append(el("div", { className: "empty-state", textContent: "No skills match." }));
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
          el("div", { className: "list-btn-meta" }, el("span", { textContent: usageText }), badges),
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
    ({ skills } = await api("/api/admin/skills"));
    await openSkill(name);
  }

  async function openSkill(name) {
    selectedName = name;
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
      ),
      content: s.content,
      readOnly: false,
      // Saving a built-in skill copies its folder into the brain as an override, like a prompt override.
      saveLabel: s.shipped ? "Save as override" : "Save SKILL.md",
      actions: s.shipped_content !== null ? [toggleBtn, resetBtn] : [toggleBtn],
      // Without an override a built-in skill is a link into the source tree: the brain holds no versions of it.
      history: s.shipped ? null : { kind: "skill", name: s.name },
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
    el("div", { className: "page-head" }, el("h1", { textContent: "Skills" })),
    el(
      "div",
      { className: "stack" },
      el("div", { className: "inline-notice", textContent: "Frontmatter effort: is applied by the CLI; model: is applied by the harness for the main agent only." }),
      wb.root,
    ),
  );

  drawList();
  if (selectedName !== null) await openSkill(selectedName);
  else wb.empty("No skills installed.");
}

// ============================================================
// Section 9: #config
// ============================================================

async function renderConfig(seq) {
  let [cfg, envData, usersData] = await Promise.all([
    api("/api/admin/config"),
    api("/api/admin/env"),
    api("/api/admin/user-names"),
  ]);
  if (seq !== renderSeq) return;
  // A save re-renders this page under the same seq: end the previous render's sign-in poll loop.
  runTeardowns();

  // --- General card (timezone, session_reset, llm) ---
  const tzInput = el("input", { type: "text", required: true, value: cfg.timezone });
  const resetHour = el("input", { type: "number", min: "0", max: "23", required: true, value: String(cfg.session_reset.at_hour) });
  const resetIdle = el("input", { type: "number", min: "1", required: true, value: String(cfg.session_reset.idle_minutes) });
  const llmUrl = el("input", { type: "url", required: true, value: cfg.llm.base_url });
  const llmKey = el("input", { type: "text", className: "mono", required: true, value: cfg.llm.api_key });
  const llmEfforts = el("textarea", {
    className: "mono",
    placeholder: '{"glm-5.4": ["low", "high", "max"]}',
    value: Object.keys(cfg.llm.efforts).length === 0 ? "" : JSON.stringify(cfg.llm.efforts, null, 2),
  });
  const genSaveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save general" });

  const generalCard = el(
    "form",
    {
      className: "card",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(genSaveBtn, async () => {
          cfg = await api("/api/admin/config", {
            method: "PUT",
            body: {
              timezone: tzInput.value.trim(),
              session_reset: {
                at_hour: Number(resetHour.value),
                idle_minutes: Number(resetIdle.value),
              },
              llm: {
                base_url: llmUrl.value.trim(),
                api_key: llmKey.value,
                efforts: llmEfforts.value.trim() === "" ? {} : JSON.parse(llmEfforts.value),
              },
            },
          });
          llmKey.value = cfg.llm.api_key;
          showOk("General and LLM settings saved.");
        });
      },
    },
    el("div", { className: "card-head" }, el("h2", { textContent: "General & LLM" })),
    el(
      "div",
      { className: "card-body form-grid" },
      el("div", { className: "field" }, el("label", { textContent: "Timezone (IANA)" }), tzInput),
      el("div", { className: "field" }, el("label", { textContent: "Session reset hour (0–23)" }), resetHour),
      el("div", { className: "field" }, el("label", { textContent: "Session idle minutes" }), resetIdle),
      el("div", { className: "field" }, el("label", { textContent: "LLM base URL" }), llmUrl),
      el(
        "div",
        { className: "field" },
        el("label", { textContent: "LLM API key" }),
        llmKey,
        el("span", { className: "hint", textContent: `Leave ${SECRET_MASK} to keep current key.` }),
      ),
      el(
        "div",
        { className: "field full" },
        el("label", { textContent: "Efforts per model (JSON: model id -> accepted efforts)" }),
        llmEfforts,
        el("span", {
          className: "hint",
          textContent: "For models the gateway's /v1/models does not describe (capabilities.effort); an entry here wins. A turn runs an effort its model does not accept as the nearest one above, and the decision model only picks among accepted ones.",
        }),
      ),
    ),
    el("div", { className: "card-foot" }, genSaveBtn),
  );

  // --- Channels card (web, telegram, cron, voice + announce) ---
  const webHost = el("input", { type: "text", required: true, value: cfg.web.host });
  const webPort = el("input", { type: "number", required: true, value: String(cfg.web.port) });
  const webTitle = el("input", { type: "text", required: true, value: cfg.web.title });
  const webUrl = el("input", {
    type: "url",
    placeholder: "https://pris.example.com",
    value: cfg.web.url !== null ? cfg.web.url : "",
  });
  const webExamples = el("textarea", {
    placeholder: "One starter prompt per line",
    value: cfg.web.examples.join("\n"),
  });

  const tgOn = cfg.telegram.enabled;
  const tgEnabled = el("input", { type: "checkbox", checked: tgOn });
  const tgToken = el("input", { type: "text", className: "mono", value: tgOn ? cfg.telegram.bot_token : "", placeholder: "Telegram bot token" });
  const tgHome = el("input", { type: "text", className: "mono", value: tgOn ? cfg.telegram.home_channel : "", placeholder: "<chat_id> or <chat_id>:<topic_id>" });
  const tgTopics = el("input", { type: "checkbox", checked: tgOn ? cfg.telegram.topics : true });
  const tgFields = el(
    "div",
    { className: "form-grid", style: "margin-top:10px", hidden: !tgOn },
    el("div", { className: "field" }, el("label", { textContent: "Bot token" }), tgToken),
    el("div", { className: "field" }, el("label", { textContent: "Home channel" }), tgHome),
    el("div", { className: "field full" }, el("label", { className: "check-field" }, tgTopics, el("span", { textContent: "Private chat topics (threaded mode; restart to apply)" }))),
  );
  tgEnabled.addEventListener("change", () => { tgFields.hidden = !tgEnabled.checked; });

  const cronEnabled = el("input", { type: "checkbox", checked: cfg.cron.enabled });

  const reflOn = cfg.reflection.enabled;
  const reflEnabled = el("input", { type: "checkbox", checked: reflOn });
  const reflAt = el("input", {
    type: "time",
    className: "mono",
    value: cfg.reflection.at !== null ? cfg.reflection.at : "04:30",
    required: reflOn,
    disabled: !reflOn,
  });
  reflEnabled.addEventListener("change", () => {
    reflAt.disabled = !reflEnabled.checked;
    reflAt.required = reflEnabled.checked;
  });
  const reflRunBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    textContent: "Run reflection now",
    onClick: () => runAction(reflRunBtn, async () => {
      await api("/api/admin/reflection/run", { method: "POST" });
      showOk("Reflection started.");
    }),
  });

  const voiceOn = cfg.voice.enabled;
  const voiceEnabled = el("input", { type: "checkbox", checked: voiceOn });
  const vHost = el("input", { type: "text", value: voiceOn ? cfg.voice.host : "127.0.0.1" });
  const vPort = el("input", { type: "number", value: voiceOn ? String(cfg.voice.port) : "8645" });
  const vKey = el("input", { type: "text", className: "mono", value: voiceOn ? cfg.voice.api_key : "" });
  const vWait = el("input", { type: "number", step: "any", min: "0", value: voiceOn ? String(cfg.voice.wait_seconds) : "12" });
  const vOpeners = el("textarea", {
    placeholder: "One opener per line",
    value: voiceOn ? cfg.voice.openers.join("\n") : "",
  });

  const vMerge = el("input", { type: "number", step: "any", min: "0", placeholder: "4", value: voiceOn && cfg.voice.merge_seconds !== null ? String(cfg.voice.merge_seconds) : "" });
  const vConfirm = el("input", { type: "number", step: "any", min: "0", placeholder: "2", value: voiceOn && cfg.voice.confirm_seconds !== null ? String(cfg.voice.confirm_seconds) : "" });

  const fuOn = voiceOn && cfg.voice.follow_up !== null;
  const fuEnabled = el("input", { type: "checkbox", checked: fuOn });
  const fuUrl = el("input", { type: "url", value: fuOn ? cfg.voice.follow_up.url : "" });
  const fuHeaders = createKvEditor(fuOn ? cfg.voice.follow_up.headers : {}, {
    keyPlaceholder: "Header name",
    valuePlaceholder: "Header value",
    addLabel: "Add header",
  });
  const fuBody = el("textarea", {
    className: "mono",
    value: fuOn ? JSON.stringify(cfg.voice.follow_up.body, null, 2) : JSON.stringify({ message: "{{message}}" }, null, 2),
  });
  const fuFields = el(
    "div",
    { className: "form-grid", style: "margin-top:10px", hidden: !fuOn },
    el("div", { className: "field full" }, el("label", { textContent: "Follow-up webhook URL" }), fuUrl),
    el("div", { className: "field full" }, el("label", { textContent: "Follow-up headers" }), fuHeaders),
    el("div", { className: "field full" }, el("label", { textContent: "Follow-up body (JSON)" }), fuBody),
  );

  const annOn = voiceOn && cfg.voice.announce !== null;
  const annEnabled = el("input", { type: "checkbox", checked: annOn });
  const annUrl = el("input", { type: "url", value: annOn ? cfg.voice.announce.url : "" });
  const annHeaders = createKvEditor(annOn ? cfg.voice.announce.headers : {}, {
    keyPlaceholder: "Header name",
    valuePlaceholder: "Header value",
    addLabel: "Add header",
  });
  const annBody = el("textarea", {
    className: "mono",
    value: annOn ? JSON.stringify(cfg.voice.announce.body, null, 2) : JSON.stringify({ message: "{{message}}" }, null, 2),
  });
  const annFields = el(
    "div",
    { className: "form-grid", style: "margin-top:10px", hidden: !annOn },
    el("div", { className: "field full" }, el("label", { textContent: "Announce webhook URL" }), annUrl),
    el("div", { className: "field full" }, el("label", { textContent: "Announce headers" }), annHeaders),
    el("div", { className: "field full" }, el("label", { textContent: "Announce body (JSON)" }), annBody),
  );

  const voiceFields = el(
    "div",
    { style: "margin-top:10px", hidden: !voiceOn },
    el(
      "div",
      { className: "form-grid" },
      el("div", { className: "field" }, el("label", { textContent: "Host" }), vHost),
      el("div", { className: "field" }, el("label", { textContent: "Port" }), vPort),
      el("div", { className: "field" }, el("label", { textContent: "API key" }), vKey),
      el("div", { className: "field" }, el("label", { textContent: "Wait seconds" }), vWait),
      el("div", { className: "field full" }, el("label", { textContent: "Openers (one per line, spoken at the start of every request)" }), vOpeners),
      el("div", { className: "field" }, el("label", { textContent: "Merge seconds (blank = 4)" }), vMerge),
      el("div", { className: "field" }, el("label", { textContent: "Confirm seconds (blank = 2)" }), vConfirm),
    ),
    el(
      "div",
      { style: "margin-top:12px" },
      el("label", { className: "check-field" }, annEnabled, el("span", { textContent: "Enable late reply announce webhook" })),
      annFields,
    ),
    el(
      "div",
      { style: "margin-top:12px" },
      el("label", { className: "check-field" }, fuEnabled, el("span", { textContent: "Enable follow-up webhook (late reply ending with a question)" })),
      fuFields,
    ),
  );
  function syncVoice() {
    const vOn = voiceEnabled.checked;
    const aOn = annEnabled.checked;
    voiceFields.hidden = !vOn;
    vPort.disabled = !vOn;
    vWait.disabled = !vOn;
    annFields.hidden = !aOn;
    annUrl.disabled = !vOn || !aOn;
    fuFields.hidden = !fuEnabled.checked;
  }
  fuEnabled.addEventListener("change", syncVoice);
  voiceEnabled.addEventListener("change", syncVoice);
  annEnabled.addEventListener("change", syncVoice);
  syncVoice();

  const chSaveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save channels" });
  const channelsCard = el(
    "form",
    {
      className: "card",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(chSaveBtn, async () => {
          const examples = webExamples.value.split("\n").map((s) => s.trim()).filter((s) => s !== "");
          let voicePatch = { enabled: false };
          if (voiceEnabled.checked) {
            let announcePatch = null;
            if (annEnabled.checked) {
              let parsedBody;
              try {
                parsedBody = JSON.parse(annBody.value);
              } catch (parseErr) {
                throw new Error(`Voice announce body must be valid JSON: ${parseErr.message}`);
              }
              announcePatch = {
                url: annUrl.value.trim(),
                headers: annHeaders.readMap(),
                body: parsedBody,
              };
            }
            let followUpPatch = null;
            if (fuEnabled.checked) {
              let parsedFu;
              try {
                parsedFu = JSON.parse(fuBody.value);
              } catch (parseErr) {
                throw new Error(`Voice follow-up body must be valid JSON: ${parseErr.message}`);
              }
              followUpPatch = { url: fuUrl.value.trim(), headers: fuHeaders.readMap(), body: parsedFu };
            }
            voicePatch = {
              enabled: true,
              merge_seconds: vMerge.value === "" ? null : Number(vMerge.value),
              confirm_seconds: vConfirm.value === "" ? null : Number(vConfirm.value),
              follow_up: followUpPatch,
              host: vHost.value.trim(),
              port: Number(vPort.value),
              api_key: vKey.value,
              wait_seconds: Number(vWait.value),
              openers: vOpeners.value.split("\n").map((s) => s.trim()).filter((s) => s !== ""),
              announce: announcePatch,
            };
          }
          const telegramPatch = tgEnabled.checked
            ? {
                enabled: true,
                bot_token: tgToken.value,
                home_channel: tgHome.value.trim(),
                topics: tgTopics.checked,
              }
            : { enabled: false };

          cfg = await api("/api/admin/config", {
            method: "PUT",
            body: {
              web: {
                host: webHost.value.trim(),
                port: Number(webPort.value),
                title: webTitle.value.trim(),
                examples,
                url: trimOrNull(webUrl.value.trim()),
              },
              telegram: telegramPatch,
              cron: { enabled: cronEnabled.checked },
              reflection: { enabled: reflEnabled.checked, at: reflAt.value.trim() },
              voice: voicePatch,
            },
          });
          showOk("Channel settings saved.");
          await renderConfig(seq);
        });
      },
    },
    el("div", { className: "card-head" }, el("h2", { textContent: "Channel connections" })),
    el(
      "div",
      { className: "card-body" },
      el("h3", { className: "subsection-title", textContent: "Web" }),
      el(
        "div",
        { className: "form-grid" },
        el("div", { className: "field" }, el("label", { textContent: "Host" }), webHost),
        el("div", { className: "field" }, el("label", { textContent: "Port" }), webPort),
        el("div", { className: "field" }, el("label", { textContent: "Title" }), webTitle),
        el("div", { className: "field full" }, el("label", { textContent: "Public URL (links to the admin inbox from answers)" }), webUrl),
        el("div", { className: "field full" }, el("label", { textContent: "Starter example prompts (one per line)" }), webExamples),
      ),
      el(
        "div",
        { className: "subsection" },
        el("h3", { className: "subsection-title", textContent: "Telegram" }),
        el("label", { className: "check-field" }, tgEnabled, el("span", { textContent: "Enable Telegram channel" })),
        tgFields,
      ),
      el(
        "div",
        { className: "subsection" },
        el("h3", { className: "subsection-title", textContent: "Cron" }),
        el("label", { className: "check-field" }, cronEnabled, el("span", { textContent: "Enable cron scheduler (requires Telegram)" })),
      ),
      el(
        "div",
        { className: "subsection" },
        el("h3", { className: "subsection-title", textContent: "Nightly reflection" }),
        el(
          "div",
          { className: "head-actions", style: "justify-content:space-between" },
          el("label", { className: "check-field" }, reflEnabled, el("span", { textContent: "Enable nightly reflection" })),
          reflRunBtn,
        ),
        el(
          "div",
          { className: "form-grid", style: "margin-top:10px" },
          el("div", { className: "field" }, el("label", { textContent: "Run time (24h, server timezone)" }), reflAt),
        ),
      ),
      el(
        "div",
        { className: "subsection" },
        el("h3", { className: "subsection-title", textContent: "Voice" }),
        el("label", { className: "check-field" }, voiceEnabled, el("span", { textContent: "Enable voice channel" })),
        voiceFields,
      ),
    ),
    el("div", { className: "card-foot" }, chSaveBtn),
  );

  // --- Webhook channel card ---
  const whOn = cfg.webhook.enabled;
  const whEnabled = el("input", { type: "checkbox", checked: whOn });
  const whHost = el("input", { type: "text", value: whOn ? cfg.webhook.host : "127.0.0.1" });
  const whPort = el("input", { type: "number", value: whOn ? String(cfg.webhook.port) : "8650" });
  const whHooksHost = el("div", { className: "stack" });
  const hookRows = [];
  function addHook(name, hook) {
    const nameInput = el("input", { type: "text", className: "mono", value: name, placeholder: "hook name" });
    const pathHint = el("span", { className: "muted mono" });
    const syncPath = () => { pathHint.textContent = `POST /hook/${nameInput.value.trim()}`; };
    nameInput.addEventListener("input", syncPath);
    syncPath();
    const token = el("input", { type: "text", className: "mono", value: hook.token });
    const userSel = el(
      "select",
      null,
      usersData.users.map((u) =>
        el("option", { value: u.name, textContent: u.name, selected: u.name.toLowerCase() === hook.user.toLowerCase() }),
      ),
    );
    const tpl = el("textarea", { className: "mono", value: hook.prompt_template });
    const toTg = el("input", { type: "checkbox", checked: hook.announce_to_telegram });
    const block = el(
      "div",
      { className: "hook-block form-grid" },
      el("div", { className: "field" }, el("label", { textContent: "Name" }), nameInput, pathHint),
      el("div", { className: "field" }, el("label", { textContent: "Bearer token" }), token),
      el("div", { className: "field" }, el("label", { textContent: "User" }), userSel),
      el("div", { className: "field full" }, el("label", { textContent: "Prompt template ({{body}} = JSON request body)" }), tpl),
      el("div", { className: "field" }, el("label", { className: "check-field" }, toTg, el("span", { textContent: "Announce reply to Telegram admin" }))),
      el("div", { className: "field" }, el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm",
        textContent: "Remove hook",
        onClick: () => {
          block.remove();
          hookRows.splice(hookRows.indexOf(row), 1);
        },
      })),
    );
    const row = { block, nameInput, token, userSel, tpl, toTg };
    hookRows.push(row);
    whHooksHost.append(block);
  }
  if (whOn) for (const [n, h] of Object.entries(cfg.webhook.hooks)) addHook(n, h);
  const whAddBtn = el("button", {
    type: "button",
    className: "btn btn-ghost btn-sm",
    textContent: "Add hook",
    onClick: () => addHook("", { token: "", user: usersData.users[0].name, prompt_template: "{{body}}", announce_to_telegram: false }),
  });
  const whFields = el(
    "div",
    { style: "margin-top:10px", hidden: !whOn },
    el(
      "div",
      { className: "form-grid" },
      el("div", { className: "field" }, el("label", { textContent: "Host" }), whHost),
      el("div", { className: "field" }, el("label", { textContent: "Port" }), whPort),
    ),
    whHooksHost,
    el("div", { style: "margin-top:10px" }, whAddBtn),
  );
  whEnabled.addEventListener("change", () => { whFields.hidden = !whEnabled.checked; });
  const whRecent = el("div", { className: "stack" });
  const whRecentData = await api("/api/admin/history?source=webhook&limit=5");
  if (seq !== renderSeq) return;
  for (const c of whRecentData.conversations) {
    whRecent.append(
      el(
        "div",
        { className: "badge-row" },
        badge(c.source, "accent"),
        el("a", { href: `#history/${encodeURIComponent(c.id)}`, className: "mono", textContent: c.id.slice(0, 12) }),
        el("span", { textContent: c.title !== null ? c.title : "" }),
      ),
    );
  }
  const whSaveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save webhook" });
  const webhookCard = el(
    "form",
    {
      className: "card",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(whSaveBtn, async () => {
          let patch = { enabled: false };
          if (whEnabled.checked) {
            const hooks = {};
            for (const r of hookRows) {
              hooks[r.nameInput.value.trim()] = {
                token: r.token.value,
                user: r.userSel.value,
                prompt_template: r.tpl.value,
                announce_to_telegram: r.toTg.checked,
              };
            }
            patch = { enabled: true, host: whHost.value.trim(), port: Number(whPort.value), hooks };
          }
          cfg = await api("/api/admin/config", { method: "PUT", body: { webhook: patch } });
          showOk("Webhook settings saved.");
          await renderConfig(seq);
        });
      },
    },
    el("div", { className: "card-head" }, el("h2", { textContent: "Webhook channel" })),
    el(
      "div",
      { className: "card-body" },
      el("label", { className: "check-field" }, whEnabled, el("span", { textContent: "Enable webhook channel" })),
      whFields,
      el("h3", { className: "subsection-title", textContent: "Recent webhook conversations" }),
      whRecentData.conversations.length === 0 ? el("div", { className: "muted", textContent: "None yet." }) : whRecent,
    ),
    el("div", { className: "card-foot" }, whSaveBtn),
  );

  // --- Browser card ---
  const brOn = cfg.browser.enabled;
  const brEnabled = el("input", { type: "checkbox", checked: brOn });
  const brUrl = el("input", { type: "url", value: brOn ? cfg.browser.novnc_url : "" });
  const brPass = el("input", { type: "text", className: "mono", value: brOn && cfg.browser.vnc_password !== null ? cfg.browser.vnc_password : "" });
  const brFields = el(
    "div",
    { className: "form-grid", style: "margin-top:10px", hidden: !brOn },
    el("div", { className: "field full" }, el("label", { textContent: "noVNC URL" }), brUrl),
    el("div", { className: "field full" }, el("label", { textContent: "VNC password (blank = none)" }), brPass),
  );
  brEnabled.addEventListener("change", () => { brFields.hidden = !brEnabled.checked; });
  const brSaveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save browser" });
  const browserCard = el(
    "form",
    {
      className: "card",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(brSaveBtn, async () => {
          const patch = brEnabled.checked
            ? { enabled: true, novnc_url: brUrl.value.trim(), vnc_password: trimOrNull(brPass.value) }
            : { enabled: false };
          cfg = await api("/api/admin/config", { method: "PUT", body: { browser: patch } });
          showOk("Browser settings saved.");
          await renderConfig(seq);
        });
      },
    },
    el("div", { className: "card-head" }, el("h2", { textContent: "Browser (noVNC)" })),
    el("div", { className: "card-body" }, el("label", { className: "check-field" }, brEnabled, el("span", { textContent: "Show noVNC browser tab" })), brFields),
    el("div", { className: "card-foot" }, brSaveBtn),
  );

  // --- Speech card (groq, elevenlabs) ---
  const speechOn = cfg.speech.enabled;
  const spEnabled = el("input", { type: "checkbox", checked: speechOn });
  const spGroqKey = el("input", { type: "text", className: "mono", value: speechOn && cfg.speech.groq_api_key !== null ? cfg.speech.groq_api_key : "" });
  const spGroqModel = el("input", { type: "text", value: speechOn && cfg.speech.groq_stt_model !== null ? cfg.speech.groq_stt_model : "" });
  const spLang = el("input", { type: "text", value: speechOn && cfg.speech.stt_language !== null ? cfg.speech.stt_language : "", placeholder: "Auto-detect when blank" });
  const spElKey = el("input", { type: "text", className: "mono", value: speechOn && cfg.speech.elevenlabs_api_key !== null ? cfg.speech.elevenlabs_api_key : "" });
  const spElVoice = el("input", { type: "text", className: "mono", value: speechOn && cfg.speech.elevenlabs_voice_id !== null ? cfg.speech.elevenlabs_voice_id : "" });
  const spElModel = el("input", { type: "text", value: speechOn && cfg.speech.elevenlabs_model_id !== null ? cfg.speech.elevenlabs_model_id : "" });
  const spFields = el(
    "div",
    { className: "form-grid", style: "margin-top:12px", hidden: !speechOn },
    el("div", { className: "field" }, el("label", { textContent: "Groq API key" }), spGroqKey),
    el("div", { className: "field" }, el("label", { textContent: "Groq STT model" }), spGroqModel),
    el("div", { className: "field" }, el("label", { textContent: "STT language" }), spLang),
    el("div", { className: "field" }, el("label", { textContent: "ElevenLabs API key" }), spElKey),
    el("div", { className: "field" }, el("label", { textContent: "ElevenLabs voice ID" }), spElVoice),
    el("div", { className: "field" }, el("label", { textContent: "ElevenLabs model ID" }), spElModel),
  );
  spEnabled.addEventListener("change", () => { spFields.hidden = !spEnabled.checked; });

  const spSaveBtn = el("button", { type: "submit", className: "btn btn-primary", textContent: "Save speech" });
  const speechCard = el(
    "form",
    {
      className: "card",
      onSubmit: (e) => {
        e.preventDefault();
        runAction(spSaveBtn, async () => {
          const speechPatch = spEnabled.checked
            ? {
                enabled: true,
                groq_api_key: trimOrNull(spGroqKey.value),
                groq_stt_model: trimOrNull(spGroqModel.value),
                stt_language: trimOrNull(spLang.value),
                elevenlabs_api_key: trimOrNull(spElKey.value),
                elevenlabs_voice_id: trimOrNull(spElVoice.value),
                elevenlabs_model_id: trimOrNull(spElModel.value),
              }
            : { enabled: false };
          cfg = await api("/api/admin/config", { method: "PUT", body: { speech: speechPatch } });
          showOk("Speech settings saved.");
          await renderConfig(seq);
        });
      },
    },
    el("div", { className: "card-head" }, el("h2", { textContent: "Speech" })),
    el(
      "div",
      { className: "card-body" },
      el("label", { className: "check-field" }, spEnabled, el("span", { textContent: "Enable speech (STT / TTS)" })),
      spFields,
    ),
    el("div", { className: "card-foot" }, spSaveBtn),
  );

  // --- MCP servers card ---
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
    const transportSelect = el(
      "select",
      null,
      transports.map((t) => el("option", { value: t, textContent: t })),
    );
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

    const stdioBox = el(
      "div",
      { className: "form-grid full" },
      el("div", { className: "field full" }, el("label", { textContent: "Command" }), cmdInput),
      el("div", { className: "field full" }, el("label", { textContent: "Arguments (one per line)" }), argsInput),
      el("div", { className: "field full" }, el("label", { textContent: "Environment variables" }), envEditor),
    );
    const remoteBox = el(
      "div",
      { className: "form-grid full" },
      el("div", { className: "field full" }, el("label", { textContent: "URL" }), urlInput),
      el("div", { className: "field full" }, el("label", { textContent: "Headers" }), headersEditor),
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
              const managed = new Set(["command", "args", "env", "type", "url", "headers", "subagent"]);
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
        el("div", { className: "field" }, el("label", { textContent: "Name" }), nameInput),
        el("div", { className: "field" }, el("label", { textContent: "Transport" }), transportSelect),
        stdioBox,
        remoteBox,
        el("div", { className: "field" }, el("label", { className: "check-field" }, subagentCheck, el("span", { textContent: "Available to subagent" }))),
      ),
      el(
        "div",
        { className: "head-actions", style: "margin-top:12px;justify-content:flex-end" },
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
      mcpListHost.replaceChildren(el("div", { className: "empty-state", textContent: "No external MCP servers configured." }));
      return;
    }
    const rows = entries.map(([name, info]) => {
      const spec = info.spec;
      const transport = "command" in spec ? "stdio" : ("type" in spec ? spec.type : "unknown");
      const endpoint = "command" in spec ? spec.command : ("url" in spec ? spec.url : "—");
      const flags = [];
      if (spec.subagent !== false) flags.push(badge("subagent", "muted"));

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
        el("td", { className: "mono", style: "max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap", title: endpoint, textContent: endpoint }),
        el("td", null, flags.length > 0 ? el("div", { className: "badge-row" }, flags) : el("span", { className: "muted", textContent: "—" })),
        el(
          "td",
          null,
          el(
            "div",
            { className: "badge-row" },
            stateBadge(info.state),
            info.error !== null ? el("span", { className: "mono", style: "color:var(--err-ink);font-size:.78rem", textContent: info.error }) : null,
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
              el("th", { textContent: "Flags" }),
              el("th", { textContent: "Runtime state" }),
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
    mcpListHost,
    el("div", { className: "card-body", style: "padding-top:0" }, mcpFormHost),
  );
  drawMcpTable();

  // --- .env variables card ---
  const envTableHost = el("div");
  const newEnvKey = el("input", { type: "text", className: "mono", required: true, placeholder: "VAR_NAME" });
  const newEnvVal = el("input", { type: "password", className: "mono", required: true, placeholder: "Value" });
  const addEnvBtn = el("button", { type: "submit", className: "btn btn-primary btn-sm", textContent: "Add variable" });

  function drawEnvTable() {
    if (envData.entries.length === 0) {
      envTableHost.replaceChildren(el("div", { className: "empty-state", textContent: "No .env variables configured." }));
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
      className: "card-body form-grid",
      style: "border-top:1px solid var(--line-soft);align-items:end",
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
    el("div", { className: "field" }, el("label", { textContent: "New key" }), newEnvKey),
    el("div", { className: "field" }, el("label", { textContent: "Value" }), newEnvVal),
    el("div", { className: "field" }, addEnvBtn),
  );

  const envCard = el(
    "section",
    { className: "card" },
    el("div", { className: "card-head" }, el("h2", { textContent: ".env variables" })),
    envTableHost,
    addEnvForm,
  );
  drawEnvTable();

  view.replaceChildren(
    el("div", { className: "page-head" }, el("h1", { textContent: "Config" })),
    el(
      "div",
      { className: "stack" },
      el("div", { className: "inline-notice", textContent: "Port, channel, token, and .env changes take effect on restart. Secrets remain masked as •••••••• unless replaced." }),
      generalCard,
      channelsCard,
      webhookCard,
      browserCard,
      speechCard,
      mcpCard,
      envCard,
    ),
  );
}

// ============================================================
// Section 10: #logs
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
      el("h1", { textContent: "Logs" }),
      el("div", { className: "log-toolbar" }, statusBadgeEl, levelSelect, pauseBtn, clearBtn),
    ),
    el("section", { className: "card" }, viewport),
  );

  await loadInitial();
}

// ============================================================
// #usage, #memory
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
  view.replaceChildren(el("div", { className: "page-head" }, el("h1", { textContent: "Usage" }), daySelect), host);
  await load();
}

async function renderMemory(seq) {
  const fileUrl = (name) => `/api/admin/memory/${encodeURIComponent(name)}`;
  let listing = await api("/api/admin/memory");
  if (seq !== renderSeq) return;
  let selected = listing.files.length > 0 ? listing.files[0].name : null;

  const listScroll = el("div", { className: "list-scroll" });

  function sizeLabel(n) {
    return n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`;
  }

  function drawList() {
    listScroll.replaceChildren();
    for (const f of listing.files) {
      listScroll.append(
        el(
          "button",
          {
            type: "button",
            className: "list-btn",
            "aria-current": f.name === selected ? "true" : "false",
            onClick: () => {
              if (wb.confirmDiscard()) selectFile(f.name).catch(showError);
            },
          },
          el("div", { className: "list-btn-top" }, el("span", { className: "list-btn-title mono", textContent: f.name }), badge(sizeLabel(f.size), "muted")),
        ),
      );
    }
  }

  async function refreshListing() {
    listing = await api("/api/admin/memory");
    drawList();
  }

  async function selectFile(name) {
    selected = name;
    drawList();
    const f = await api(fileUrl(name));
    if (seq !== renderSeq) return;
    await openEditor(name, f.content);
  }

  async function openEditor(name, content) {
    await wb.open({
      title: name,
      badges: [],
      note: null,
      content,
      readOnly: false,
      saveLabel: "Save",
      actions: [],
      history: { kind: "memory", name },
      historyEmptyText: "No changes recorded yet.",
      base: null,
      save: async (text) => {
        const res = await api(fileUrl(name), { method: "PUT", body: { content: text } });
        return res.commit !== null ? `Saved ${name} (${res.commit.slice(0, 7)}).` : `No changes in ${name}.`;
      },
      reload: async () => {
        await refreshListing();
        await selectFile(name);
      },
    });
  }

  const wb = createWorkbench("memory", el("section", { className: "card list-panel" }, listScroll));
  view.replaceChildren(el("div", { className: "page-head" }, el("h1", { textContent: "Memory" })), wb.root);
  drawList();
  if (selected !== null) await selectFile(selected);
}

// ============================================================
// Router & bootstrap
// ============================================================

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

async function navigate() {
  runTeardowns();
  clearBanner();
  closeMobileNav();

  const seq = ++renderSeq;
  const rawHash = location.hash.replace(/^#/, "");
  const slash = rawHash.indexOf("/");
  const route = rawHash === "" ? "status" : (slash === -1 ? rawHash : rawHash.slice(0, slash));
  const param = slash === -1 ? null : decodeURIComponent(rawHash.slice(slash + 1));

  for (const a of nav.querySelectorAll("a[data-route]")) {
    a.setAttribute("aria-current", a.dataset.route === route ? "page" : "false");
  }

  view.replaceChildren(el("div", { className: "empty-state", textContent: "Loading..." }));

  try {
    switch (route) {
      case "status": await renderStatus(seq); break;
      case "users": await renderUsers(seq, param); break;
      case "models": await renderModels(seq); break;
      case "channels": await renderChannels(seq); break;
      case "prompts": await renderPrompts(seq); break;
      case "usage": await renderUsage(seq); break;
      case "memory": await renderMemory(seq); break;
      case "history": await renderHistory(seq, param); break;
      case "cron": await renderCron(seq); break;
      case "inbox": await renderInbox(seq); break;
      case "brain": await renderBrain(seq, param); break;
      case "skills": await renderSkills(seq); break;
      case "config": await renderConfig(seq); break;
      case "logs": await renderLogs(seq); break;
      default:
        showBanner("error", `Unknown section: #${route}`);
        view.replaceChildren(el("p", null, el("a", { href: "#status", className: "btn btn-primary", textContent: "Go to Status" })));
    }
  } catch (err) {
    showError(err);
  }
}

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
  await syncInboxCount();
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
