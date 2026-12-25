/* Pretty phase-grouped workflow card and per-agent transcript dialog shared by the chat and admin history. */
(() => {
  const RUN_ID_RE = /Run ID:\s*(wf_[A-Za-z0-9-]+)/;

  function extractRunId(text) {
    if (typeof text !== "string") return null;
    const m = RUN_ID_RE.exec(text);
    return m === null ? null : m[1];
  }

  function shortDuration(ms) {
    if (ms === null || ms === undefined) return null;
    if (ms < 1000) return "<1s";
    const totalSec = Math.round(ms / 1000);
    if (totalSec < 60) return `${totalSec}s`;
    const totalMin = Math.floor(totalSec / 60);
    const sec = totalSec % 60;
    if (totalMin < 60) return sec === 0 ? `${totalMin}m` : `${totalMin}m ${sec}s`;
    const hours = Math.floor(totalMin / 60);
    const min = totalMin % 60;
    return min === 0 ? `${hours}h` : `${hours}h ${min}m`;
  }

  function statusKind(raw) {
    if (raw === "completed" || raw === "done") return "completed";
    if (raw === "error" || raw === "failed") return "failed";
    if (raw === "stopped" || raw === "killed") return "stopped";
    return "running";
  }

  function countAgents(agents) {
    let done = 0, running = 0, failed = 0, queued = 0;
    for (const a of agents) {
      if (a.state === "done") done += 1;
      else if (a.state === "running") running += 1;
      else if (a.state === "failed") failed += 1;
      else queued += 1;
    }
    return { total: agents.length, done, running, failed, queued };
  }

  function toolLabel(ev) {
    const i = ev.input;
    const base = (p) => String(p).split("/").pop();
    if (ev.name.startsWith("mcp__")) {
      const rest = ev.name.slice(5);
      const sep = rest.indexOf("__");
      if (sep > 0) return `${rest.slice(0, sep)}: ${rest.slice(sep + 2).replaceAll("_", " ")}`;
    }
    if (ev.name === "Bash") {
      if (typeof i.description === "string" && i.description.trim()) return i.description.trim();
      if (typeof i.command === "string") return i.command.split("\n")[0];
    }
    if (ev.name === "Read" && i.file_path) return `Read ${base(i.file_path)}`;
    if (ev.name === "Write" && i.file_path) return `Write ${base(i.file_path)}`;
    if (ev.name === "Edit" && i.file_path) return `Edit ${base(i.file_path)}`;
    if (ev.name === "Grep" && i.pattern) return `Search "${i.pattern}"`;
    if (ev.name === "Glob" && i.pattern) return `List ${i.pattern}`;
    if (ev.name === "WebSearch" && i.query) return `Web search: ${i.query}`;
    if (ev.name === "WebFetch" && i.url) return `Fetch ${i.url}`;
    if (ev.name === "Skill" && i.skill) return `Skill: ${i.skill}`;
    if (ev.name === "Agent" && i.description) return `Subagent: ${i.description}`;
    return ev.name;
  }

  let dialog = null;
  function ensureDialog() {
    if (dialog !== null) return dialog;
    dialog = document.createElement("dialog");
    dialog.className = "wf-dialog";
    dialog.setAttribute("aria-label", "Workflow agent transcript");
    dialog.innerHTML =
      `<div class="wf-dialog-head">` +
      `  <div class="wf-dialog-title-wrap"><h2 class="wf-dialog-title"></h2><div class="wf-dialog-meta"></div></div>` +
      `  <div class="wf-dialog-actions">` +
      `    <button type="button" class="wf-btn wf-dialog-refresh">Refresh</button>` +
      `    <button type="button" class="wf-btn wf-dialog-close">Close</button>` +
      `  </div>` +
      `</div>` +
      `<div class="wf-dialog-body"></div>`;
    dialog.querySelector(".wf-dialog-close").onclick = () => dialog.close();
    dialog.onclick = (e) => { if (e.target === dialog) dialog.close(); };
    document.body.append(dialog);
    return dialog;
  }

  function renderAgentEvents(bodyEl, data, agent, renderMarkdown) {
    bodyEl.replaceChildren();
    if (agent.error) {
      const err = document.createElement("div");
      err.className = "failure";
      const st = document.createElement("strong");
      st.textContent = "Agent failed";
      const pre = document.createElement("pre");
      pre.textContent = agent.error;
      err.append(st, pre);
      bodyEl.append(err);
    }

    const events = data.events;
    if (events.length === 0) {
      const empty = document.createElement("p");
      empty.className = "wf-empty";
      empty.textContent = "No transcript messages recorded yet.";
      bodyEl.append(empty);
    }

    const stepsById = new Map();
    for (const ev of events) {
      if (ev.type === "user") {
        const d = document.createElement("details");
        d.className = "wf-prompt";
        const s = document.createElement("summary");
        s.textContent = "Agent prompt";
        const pre = document.createElement("pre");
        pre.textContent = ev.text;
        d.append(s, pre);
        bodyEl.append(d);
      } else if (ev.type === "thinking") {
        const d = document.createElement("details");
        d.className = "step reasoning";
        const s = document.createElement("summary");
        const w = document.createElement("span");
        w.className = "what";
        w.textContent = "Thinking";
        s.append(w);
        const p = document.createElement("p");
        p.textContent = ev.text;
        d.append(s, p);
        bodyEl.append(d);
      } else if (ev.type === "tool_use") {
        const d = document.createElement("details");
        d.className = "step";
        const s = document.createElement("summary");
        const w = document.createElement("span");
        w.className = "what";
        w.textContent = toolLabel(ev);
        s.append(w);
        const pre = document.createElement("pre");
        pre.textContent = ev.name === "Bash" && typeof ev.input.command === "string"
          ? ev.input.command
          : JSON.stringify(ev.input, null, 2);
        d.append(s, pre);
        stepsById.set(ev.id, d);
        bodyEl.append(d);
      } else if (ev.type === "tool_result") {
        const out = document.createElement("pre");
        out.className = "out";
        out.textContent = ev.content;
        const target = stepsById.get(ev.tool_use_id);
        if (target !== undefined) {
          if (ev.is_error) target.classList.add("failed");
          target.append(out);
        } else {
          const orphan = document.createElement("details");
          orphan.className = ev.is_error ? "step failed" : "step";
          const s = document.createElement("summary");
          const w = document.createElement("span");
          w.className = "what";
          w.textContent = `Tool result (${ev.tool_use_id})`;
          s.append(w);
          orphan.append(s, out);
          bodyEl.append(orphan);
        }
      } else if (ev.type === "text" && ev.text.trim()) {
        const box = document.createElement("div");
        box.className = "answer";
        box.innerHTML = renderMarkdown(ev.text);
        bodyEl.append(box);
      }
    }

    if (data.result !== null && data.result !== undefined) {
      const d = document.createElement("details");
      d.className = "wf-extra";
      d.open = true;
      const s = document.createElement("summary");
      s.textContent = "Returned result";
      const pre = document.createElement("pre");
      pre.textContent = typeof data.result === "string" ? data.result : JSON.stringify(data.result, null, 2);
      d.append(s, pre);
      bodyEl.append(d);
    }
  }

  const LIVE_MS = 3000; // how often the window of an agent at work looks for more
  let watching = null;  // the timer of the window's agent; null while it is closed or its agent has ended

  // Shows what an agent did, and goes on while it works. state: its state now, given what `url` answered.
  function openTranscript({ label, details, error, url, state, renderMarkdown, onAuthError }) {
    const dlg = ensureDialog();
    const badge = document.createElement("span");
    dlg.querySelector(".wf-dialog-title").textContent = label;
    dlg.querySelector(".wf-dialog-meta").replaceChildren(badge, ...details.filter(Boolean).map((piece) => {
      const span = document.createElement("span");
      span.textContent = piece;
      return span;
    }));
    const bodyEl = dlg.querySelector(".wf-dialog-body");
    const refreshBtn = dlg.querySelector(".wf-dialog-refresh");
    let shown = null; // the answer on screen
    clearInterval(watching);
    bodyEl.innerHTML = `<p class="wf-empty">Loading agent transcript…</p>`;

    async function load() {
      const mine = watching;
      refreshBtn.disabled = true;
      try {
        const r = await fetch(url);
        if (r.status === 401 && onAuthError) { onAuthError(); return; }
        const answer = await r.text();
        if (!r.ok) throw new Error(`HTTP ${r.status}: ${answer}`);
        if (mine !== watching) return; // closed, or another agent's window by now
        const data = JSON.parse(answer);
        const now = state(data);
        badge.className = `wf-pill wf-pill-${statusKind(now)}`;
        badge.textContent = now;
        if (now !== "running") clearInterval(watching);
        if (answer === shown) return;
        // Drawn again under the reader: what they opened stays open, and a view at the end follows it.
        const first = shown === null;
        const open = [...bodyEl.querySelectorAll("details")].map((d) => d.open);
        const top = bodyEl.scrollTop;
        const atEnd = bodyEl.scrollHeight - top - bodyEl.clientHeight < 40;
        shown = answer;
        renderAgentEvents(bodyEl, data, { error }, renderMarkdown);
        if (first) return;
        bodyEl.querySelectorAll("details").forEach((d, n) => { if (n < open.length) d.open = open[n]; });
        bodyEl.scrollTop = atEnd ? bodyEl.scrollHeight : top;
      } catch (err) {
        if (mine !== watching) return;
        clearInterval(watching);
        shown = null;
        bodyEl.replaceChildren();
        const box = document.createElement("div");
        box.className = "failure";
        const st = document.createElement("strong");
        st.textContent = "Failed to load agent transcript";
        const pre = document.createElement("pre");
        pre.textContent = String(err);
        box.append(st, pre);
        bodyEl.append(box);
      } finally {
        refreshBtn.disabled = false;
      }
    }

    refreshBtn.onclick = load;
    watching = setInterval(load, LIVE_MS);
    dlg.onclose = () => { clearInterval(watching); watching = null; };
    if (!dlg.open) dlg.showModal();
    load();
  }

  function createCard({ conversationId, runId, fallbackName, fallbackSummary, renderMarkdown, onAuthError }) {
    const card = document.createElement("section");
    card.className = "wf-card";
    card.dataset.runId = runId;

    const head = document.createElement("div");
    head.className = "wf-head";
    const headLeft = document.createElement("div");
    headLeft.className = "wf-head-main";
    const titleRow = document.createElement("div");
    titleRow.className = "wf-title-row";
    const nameEl = document.createElement("span");
    nameEl.className = "wf-name";
    nameEl.textContent = fallbackName || "Workflow";
    const statusEl = document.createElement("span");
    statusEl.className = "wf-pill wf-pill-running";
    statusEl.textContent = "loading";
    const idEl = document.createElement("span");
    idEl.className = "wf-id mono";
    idEl.textContent = runId;
    titleRow.append(nameEl, statusEl, idEl);
    const summaryEl = document.createElement("p");
    summaryEl.className = "wf-summary";
    summaryEl.textContent = fallbackSummary || "";
    summaryEl.hidden = !fallbackSummary;
    headLeft.append(titleRow, summaryEl);

    const headRight = document.createElement("div");
    headRight.className = "wf-head-meta";
    const statsEl = document.createElement("span");
    statsEl.className = "wf-stats";
    const refreshBtn = document.createElement("button");
    refreshBtn.type = "button";
    refreshBtn.className = "wf-btn";
    refreshBtn.textContent = "Refresh";
    headRight.append(statsEl, refreshBtn);
    head.append(headLeft, headRight);

    const bar = document.createElement("div");
    bar.className = "wf-bar";
    bar.hidden = true;

    const body = document.createElement("div");
    body.className = "wf-phases";

    const extras = document.createElement("div");
    extras.className = "wf-extras";
    extras.hidden = true;

    card.append(head, bar, body, extras);

    let latest = null; // the run as last drawn
    function draw(data) {
      latest = data;
      const st = statusKind(data.status);
      card.dataset.status = st;
      nameEl.textContent = data.workflow_name || fallbackName || "Workflow";
      statusEl.className = `wf-pill wf-pill-${st}`;
      statusEl.textContent = st;
      if (data.summary) {
        summaryEl.textContent = data.summary;
        summaryEl.hidden = false;
      }

      const agents = Array.isArray(data.agents) ? data.agents : [];
      const counts = countAgents(agents);
      const statParts = [];
      if (counts.total > 0) statParts.push(`${counts.done}/${counts.total} agents`);
      if (counts.running > 0) statParts.push(`${counts.running} running`);
      if (counts.failed > 0) statParts.push(`${counts.failed} failed`);
      if (data.total_tool_calls !== null && data.total_tool_calls !== undefined) {
        statParts.push(`${data.total_tool_calls} ${data.total_tool_calls === 1 ? "tool" : "tools"}`);
      }
      const dur = shortDuration(data.duration_ms);
      if (dur) statParts.push(dur);
      statsEl.textContent = statParts.join(" · ");

      bar.replaceChildren();
      if (counts.total > 0) {
        for (const [cls, n] of [["done", counts.done], ["running", counts.running], ["failed", counts.failed]]) {
          if (n <= 0) continue;
          const seg = document.createElement("span");
          seg.className = `wf-bar-${cls}`;
          seg.style.width = `${(n / counts.total) * 100}%`;
          bar.append(seg);
        }
        bar.hidden = false;
      } else {
        bar.hidden = true;
      }

      body.replaceChildren();
      const phases = Array.isArray(data.phases) ? data.phases : [];
      const groups = [];
      if (phases.length === 0) {
        if (agents.length > 0) groups.push({ title: null, detail: null, agents });
      } else {
        const byTitle = new Map();
        for (const p of phases) {
          const g = { title: p.title, detail: p.detail, agents: [] };
          byTitle.set(p.title, g);
          groups.push(g);
        }
        const unphased = [];
        for (const a of agents) {
          if (a.phase_title && byTitle.has(a.phase_title)) {
            byTitle.get(a.phase_title).agents.push(a);
          } else if (a.phase_title) {
            const g = { title: a.phase_title, detail: null, agents: [a] };
            byTitle.set(a.phase_title, g);
            groups.push(g);
          } else {
            unphased.push(a);
          }
        }
        if (unphased.length > 0) groups.push({ title: null, detail: null, agents: unphased });
      }

      for (const g of groups) {
        if (g.agents.length === 0 && st !== "running") continue;
        const phaseEl = document.createElement("div");
        phaseEl.className = "wf-phase";
        if (g.title) {
          const ph = document.createElement("div");
          ph.className = "wf-phase-head";
          const pt = document.createElement("span");
          pt.className = "wf-phase-title";
          pt.textContent = g.title;
          ph.append(pt);
          if (g.detail) {
            const pd = document.createElement("span");
            pd.className = "wf-phase-detail";
            pd.textContent = g.detail;
            ph.append(pd);
          }
          const pc = document.createElement("span");
          pc.className = "wf-phase-count";
          const gc = countAgents(g.agents);
          pc.textContent = `${gc.done}/${gc.total}`;
          ph.append(pc);
          phaseEl.append(ph);
        }
        const list = document.createElement("div");
        list.className = "wf-agents";
        for (const agent of g.agents) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "wf-agent";
          btn.dataset.state = agent.state;
          btn.disabled = !agent.agent_id;
          const dot = document.createElement("span");
          dot.className = `wf-dot wf-dot-${agent.state}`;
          const main = document.createElement("span");
          main.className = "wf-agent-main";
          const top = document.createElement("span");
          top.className = "wf-agent-top";
          const lbl = document.createElement("span");
          lbl.className = "wf-agent-label";
          lbl.textContent = agent.label;
          top.append(lbl);
          if (agent.model) {
            const mdl = document.createElement("span");
            mdl.className = "wf-agent-model mono";
            mdl.textContent = agent.model;
            top.append(mdl);
          }
          main.append(top);
          const previewText = agent.error
            || (agent.state === "running" && agent.last_tool_name
              ? (agent.last_tool_summary ? `${agent.last_tool_name}: ${agent.last_tool_summary}` : agent.last_tool_name)
              : (agent.result_preview || agent.prompt_preview));
          if (previewText) {
            const pv = document.createElement("span");
            pv.className = "wf-agent-preview";
            pv.textContent = previewText;
            main.append(pv);
          }
          const meta = document.createElement("span");
          meta.className = "wf-agent-meta";
          if (agent.tool_calls) {
            const tc = document.createElement("span");
            tc.textContent = `${agent.tool_calls} ${agent.tool_calls === 1 ? "tool" : "tools"}`;
            meta.append(tc);
          }
          const adur = shortDuration(agent.duration_ms);
          if (adur) {
            const ds = document.createElement("span");
            ds.textContent = adur;
            meta.append(ds);
          }
          btn.append(dot, main, meta);
          if (agent.agent_id) {
            btn.onclick = () => openTranscript({
              label: agent.label,
              details: [agent.phase_title, agent.model, shortDuration(agent.duration_ms)],
              error: agent.error,
              url: `/api/conversations/${encodeURIComponent(conversationId)}/workflows/${encodeURIComponent(runId)}/agents/${encodeURIComponent(agent.agent_id)}`,
              state: () => latest.agents.find((other) => other.agent_id === agent.agent_id).state,
              renderMarkdown,
              onAuthError,
            });
          }
          list.append(btn);
        }
        phaseEl.append(list);
        body.append(phaseEl);
      }

      extras.replaceChildren();
      if (data.result !== null && data.result !== undefined) {
        const d = document.createElement("details");
        d.className = "wf-extra";
        const s = document.createElement("summary");
        s.textContent = "Workflow result";
        const pre = document.createElement("pre");
        pre.textContent = typeof data.result === "string" ? data.result : JSON.stringify(data.result, null, 2);
        d.append(s, pre);
        extras.append(d);
      }
      if (data.script) {
        const d = document.createElement("details");
        d.className = "wf-extra";
        const s = document.createElement("summary");
        s.textContent = "Script";
        const pre = document.createElement("pre");
        pre.textContent = data.script;
        d.append(s, pre);
        extras.append(d);
      }
      extras.hidden = extras.children.length === 0;
    }

    async function refresh() {
      refreshBtn.disabled = true;
      try {
        const r = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}/workflows/${encodeURIComponent(runId)}`);
        if (r.status === 401 && onAuthError) { onAuthError(); return; }
        if (!r.ok) {
          statusEl.className = "wf-pill wf-pill-stopped";
          statusEl.textContent = r.status === 404 ? "unavailable" : `HTTP ${r.status}`;
          return;
        }
        draw(await r.json());
      } catch (err) {
        statusEl.className = "wf-pill wf-pill-failed";
        statusEl.textContent = "error";
        summaryEl.textContent = String(err);
        summaryEl.hidden = false;
      } finally {
        refreshBtn.disabled = false;
      }
    }

    refreshBtn.onclick = refresh;
    refresh();
    return { el: card, refresh };
  }

  window.PrisWorkflow = { extractRunId, createCard, openTranscript };
})();