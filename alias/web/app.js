// ALIAS web UI. Plain JS, no build step.
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const state = { settings: null, conversations: [], currentId: null, streaming: false, view: "chat", libPath: null,
    projectId: null, projectTimer: null, planDirty: false, graph: null, mapFocus: null, worker: null };

  // ------------------------------------------------------------------ helpers
  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    });
    if (!res.ok) {
      let detail = res.statusText, raw = null;
      try {
        const j = await res.json(); raw = j.detail;
        detail = typeof raw === "string" ? raw
          : (raw && raw.message) ? raw.message + (raw.hint ? " " + raw.hint : "") : JSON.stringify(raw);
      } catch (_) {}
      const err = new Error(`${res.status}: ${detail}`);
      err.status = res.status; err.detail = raw;
      throw err;
    }
    return res.json();
  }

  function el(tag, attrs = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") e.className = v;
      else if (k === "text") e.textContent = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null) e.setAttribute(k, v);
    }
    for (const c of children) if (c) e.append(c);
    return e;
  }

  function fmtSize(n) {
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
    return (n / 1048576).toFixed(1) + " MB";
  }

  function applyTheme(t) {
    const r = document.documentElement.style;
    r.setProperty("--accent", t.accent);
    r.setProperty("--bg", t.background);
    r.setProperty("--panel", t.panel);
    r.setProperty("--text", t.text);
    r.setProperty("--scale", t.text_scale);
    r.setProperty("--radius", t.corner_radius + "px");
    r.setProperty("--content-width", t.content_width + "px");
    r.setProperty("--ui-scale", t.ui_scale ?? 1);
    r.setProperty("--density", t.density ?? 1);
    r.setProperty("--page-margin", (t.page_margin ?? 18) + "px");
    r.setProperty("--sidebar-width", (t.sidebar_width ?? 260) + "px");
    if (state.graph && state.graph._resize) requestAnimationFrame(() => state.graph._resize());
  }

  const LAYOUT_DEFAULTS = { ui_scale: 1, text_scale: 1, density: 1, page_margin: 18, content_width: 980, sidebar_width: 260 };
  const uiZoom = () => parseFloat(getComputedStyle(document.body).zoom) || 1;

  // Save theme changes made outside the dialog (zoom keys, sidebar drag), a moment after the last one.
  function saveThemeSoon(patch) {
    Object.assign(state.settings.theme, patch);
    applyTheme(state.settings.theme);
    clearTimeout(state.themeTimer);
    state.themeTimer = setTimeout(async () => {
      try { state.settings = await api("/api/settings", { method: "PUT", body: state.settings }); }
      catch (e) { console.warn("theme not saved", e); }
    }, 600);
  }

  function zoomBy(step) {
    const t = state.settings.theme;
    const next = step === 0 ? 1 : Math.round(Math.min(2, Math.max(0.6, (t.ui_scale || 1) + step)) * 100) / 100;
    saveThemeSoon({ ui_scale: next });
    toast(`UI scale ${Math.round(next * 100)}%`);
  }

  function toast(text) {
    let t = $("#toast");
    if (!t) { t = el("div", { id: "toast", class: "toast" }); document.body.append(t); }
    t.textContent = text;
    t.classList.add("show");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => t.classList.remove("show"), 1400);
  }

  function sidebarGrip() {
    const grip = $("#sidebar-grip");
    grip.addEventListener("mousedown", (e) => {
      e.preventDefault();
      const startX = e.clientX, startW = state.settings.theme.sidebar_width || 260, z = uiZoom();
      document.body.classList.add("resizing");
      const move = (ev) => {
        const w = Math.round(Math.min(520, Math.max(170, startW + (ev.clientX - startX) / z)));
        state.settings.theme.sidebar_width = w;
        applyTheme(state.settings.theme);
      };
      const up = () => {
        document.removeEventListener("mousemove", move); document.removeEventListener("mouseup", up);
        document.body.classList.remove("resizing");
        saveThemeSoon({});
      };
      document.addEventListener("mousemove", move); document.addEventListener("mouseup", up);
    });
    grip.addEventListener("dblclick", () => saveThemeSoon({ sidebar_width: LAYOUT_DEFAULTS.sidebar_width }));
  }

  // ------------------------------------------------------------------ views
  function showView(name) {
    state.view = name;
    scheduleMonitor(50);
    document.querySelectorAll(".view").forEach(v => v.classList.toggle("active", v.id === "view-" + name));
    document.querySelectorAll(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.view === name));
    if (name === "library") loadLibrary();
    if (name === "modules") loadModules();
    if (name === "projects") loadProjects();
    if (name === "files") loadFiles();
    if (name === "map") loadMap(state.mapFocus);
    if (name === "models") loadModelsPage();
    if (name === "logs") loadLogs();
    if (name === "rea") loadRea(false);
    if (name !== "rea") { clearTimeout(state.reaTimer); state.reaTimer = null; }
    if (name !== "projects") stopProjectPolling();
    if (name !== "logs") { clearInterval(state.logTimer); state.logTimer = null; }
  }

  // ------------------------------------------------------------------ logs (the app has no console)
  async function loadLogs() {
    let files;
    try { files = await api("/api/logs"); } catch (e) { $("#logs-text").textContent = e.message; return; }
    if (!state.logName || !files.some(f => f.name === state.logName)) state.logName = files.length ? files[0].name : null;
    const list = $("#logs-list");
    list.innerHTML = "";
    for (const f of files) {
      list.append(el("button", { class: "lib-item" + (f.name === state.logName ? " active" : ""),
        onclick: () => { state.logName = f.name; loadLogs(); } },
        el("span", { text: f.name }),
        el("span", { class: "lpath", text: `${fmtSize(f.size)} · ${new Date(f.modified * 1000).toLocaleString()}` })));
    }
    await showLog();
    clearInterval(state.logTimer);
    state.logTimer = setInterval(() => { if ($("#logs-follow").checked) showLog(); }, 3000);
  }

  async function showLog() {
    const pre = $("#logs-text");
    if (!state.logName) { pre.textContent = "No log files yet."; return; }
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    try {
      const data = await api(`/api/logs/${encodeURIComponent(state.logName)}?lines=800`);
      pre.innerHTML = "";
      for (const line of data.lines) {
        const cls = /\b(ERROR|CRITICAL)\b/.test(line) ? "log-error" : /\bWARNING\b/.test(line) ? "log-warn" : "";
        pre.append(el("div", { class: cls, text: line }));
      }
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    } catch (e) { pre.textContent = e.message; }
  }

  // Called by the app window (alias/app.py) when you close it while a project runs.
  window.aliasAskClose = () => {
    const dlg = $("#close-dialog");
    if (!dlg) return false;
    if (!dlg.open) dlg.showModal();
    return true;
  };

  // ------------------------------------------------------------------ status / models
  async function refreshStatus() {
    const dot = $("#model-status");
    const select = $("#model-select");
    try {
      const s = await api("/api/status");
      state.worker = s.worker;
      const w = s.worker;
      const search = s.search && s.search.model
        ? (s.search.error ? "keyword search only" : `search ${s.search.embedded}/${s.search.chunks} embedded`) : "keyword search";
      $("#version").textContent = `ALIAS ${s.version} · worker ${w.alive ? w.state : "stopped"} · ${search}`;
      $("#version").title = w.alive ? (w.detail || "") : "The background worker is not running; projects won't advance. Check logs/worker_latest.log.";
      const rea = (w.lanes || {}).rea;
      $("#worker-status").textContent = w.alive
        ? `Worker: ${w.state}${w.detail ? " - " + w.detail : ""}` + (rea && rea.alive && rea.state !== "idle" ? `  ·  REA: ${rea.state} - ${rea.detail}` : "")
        : "Worker not running";
      // A llama.cpp router lists its own models; picking one loads it (unloading the current one).
      const models = s.engine_router ? (s.router_models || []) : (s.lmstudio.models || []);
      const current = s.model;
      const options = models.includes(current) || !current ? models : [current, ...models];
      if (Array.from(select.options).map(o => o.value).join("|") !== options.join("|")) {
        select.innerHTML = "";
        for (const m of options) select.append(el("option", { value: m, text: m + (models.includes(m) ? "" : "  (not available)") }));
      }
      select.value = current;
      state.chatRouter = s.engine_router ? s.engine : null;
      const other = s.engine && s.engine !== "lmstudio";       // chat runs on another engine (Models page)
      select.disabled = !!other && !s.engine_router;
      select.title = s.engine_router ? `Chat model on ${s.engine_label}. Picking another one swaps it in (the current one is unloaded).`
        : other ? `Chat uses ${s.engine_label}. Change it on the Models page.` : "";
      const es = (s.engine_state || {}).state;
      if (s.engine_router && s.lmstudio.ok && s.model_state !== "loaded") {
        dot.className = "status-dot warn";
        dot.title = s.model_state === "loading" ? `Loading ${current} in ${s.engine_label}... Chat waits for it.`
          : `${s.engine_label} is running; ${current} isn't loaded. It loads with your next message (or Load it on the Models page).`;
      } else if (other && !s.lmstudio.ok && s.engine_autostart && es !== "failed") {
        dot.className = "status-dot warn";
        dot.title = es === "starting"
          ? `Starting ${s.engine_label}... (a few seconds; about a minute after a reboot). Chat waits for it.`
          : `${s.engine_label} isn't running. ALIAS starts it with your next message.`;
      } else if (!s.lmstudio.ok) {
        dot.className = "status-dot bad";
        dot.title = other && es === "failed"
          ? `ALIAS could not start ${s.engine_label}: ${s.engine_state.detail}\nSee logs\\llama_server.log.err.`
          : other
          ? `${s.engine_label} is not answering. Start it (for llama.cpp: scripts\\start_llama_server.ps1).\n${s.lmstudio.error.message}`
          : s.lmstudio.error.message + "\n" + s.lmstudio.error.hint;
      } else if (!s.model_available) {
        dot.className = "status-dot warn";
        dot.title = other ? `${s.engine_label} is up, but doesn't serve '${current}'. Check the chat role on the Models page.`
          : `Model server is up, but '${current}' is not available. Pick another model.`;
      } else if (s.model_loaded === false) {
        dot.className = "status-dot warn";
        dot.title = `LM Studio is up, but '${current}' is not loaded yet. It will load when you send a message.`;
      } else {
        dot.className = "status-dot ok";
        dot.title = other ? `${s.engine_label} connected: ${current}` : "LM Studio connected, model loaded: " + current;
      }
    } catch (e) {
      dot.className = "status-dot bad";
      dot.title = "ALIAS server not reachable: " + e.message;
    }
  }

  // ------------------------------------------------------------------ conversations
  async function loadConversations() {
    const archived = !!state.showArchived;
    state.conversations = await api("/api/conversations" + (archived ? "?archived=1" : ""));
    $("#conv-label").textContent = archived ? "Archived chats" : "Conversations";
    $("#archived-toggle").textContent = archived ? "Back to conversations" : "Archived chats";
    const list = $("#conversation-list");
    list.innerHTML = "";
    if (!state.conversations.length) {
      list.append(el("div", { class: "muted small-note pad-s", text: archived ? "Nothing archived." : "No chats yet." }));
    }
    for (const c of state.conversations) {
      const row = el("div", { class: "conv-row" + (c.id === state.currentId ? " active" : "") + (archived ? " archived" : "") });
      row.append(el("button", {
        class: "conv-item", text: c.title, title: c.title + (c.project_id ? "  (project chat)" : ""),
        onclick: () => { showView("chat"); openConversation(c.id); },
      }));
      row.append(el("button", { class: "conv-more", title: "Rename, archive or delete", "aria-label": "Chat actions",
        text: "⋯", onclick: (e) => { e.stopPropagation(); convMenu(c, e.currentTarget, row); } }));
      list.append(row);
    }
  }

  // A small menu under a button: items = [{label, onclick, danger}].
  function popMenu(anchor, items) {
    closePopMenu();
    const menu = el("div", { class: "pop-menu", role: "menu" });
    for (const it of items) {
      menu.append(el("button", { class: "pop-item" + (it.danger ? " danger" : ""), role: "menuitem", text: it.label,
        onclick: () => { closePopMenu(); it.onclick(); } }));
    }
    document.body.append(menu);
    const r = anchor.getBoundingClientRect();
    const zoom = uiZoom();
    const top = r.bottom / zoom + 4, left = Math.min(r.left / zoom, window.innerWidth / zoom - menu.offsetWidth - 8);
    menu.style.top = Math.min(top, window.innerHeight / zoom - menu.offsetHeight - 8) + "px";
    menu.style.left = Math.max(8, left) + "px";
    state.popMenu = menu;
    setTimeout(() => document.addEventListener("mousedown", popOutside), 0);
  }
  function popOutside(e) { if (state.popMenu && !state.popMenu.contains(e.target)) closePopMenu(); }
  function closePopMenu() {
    if (state.popMenu) state.popMenu.remove();
    state.popMenu = null;
    document.removeEventListener("mousedown", popOutside);
  }

  function convMenu(c, anchor, row) {
    const items = [{ label: "Rename", onclick: () => renameConversation(c, row) }];
    if (c.archived_at) items.push({ label: "Restore to the sidebar", onclick: () => archiveConversation(c, false) });
    else items.push({ label: "Archive (hide, keep everything)", onclick: () => archiveConversation(c, true) });
    if (c.project_id) items.push({ label: "Open its project (delete it there)", onclick: () => {
      state.projectId = c.project_id; state.projArchived = !!c.archived_at; showView("projects"); } });
    else items.push({ label: "Delete...", danger: true, onclick: () => deleteConversation(c) });
    popMenu(anchor, items);
  }

  function renameConversation(c, row) {
    const input = el("input", { type: "text", class: "conv-rename", maxlength: "120" });
    input.value = c.title;
    const item = row.querySelector(".conv-item");
    item.replaceWith(input);
    input.focus(); input.select();
    let done = false;
    const finish = async (save) => {
      if (done) return; done = true;
      const title = input.value.trim();
      if (save && title && title !== c.title) {
        try {
          await api(`/api/conversations/${c.id}/rename`, { method: "POST", body: { title } });
          if (c.id === state.currentId) $("#conv-title").textContent = title;
        } catch (e) { alert("Not renamed: " + e.message); }
      }
      loadConversations();
    };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") finish(true); if (e.key === "Escape") finish(false); });
    input.addEventListener("blur", () => finish(true));
  }

  async function archiveConversation(c, archive) {
    try {
      await api(`/api/conversations/${c.id}/${archive ? "archive" : "unarchive"}`, { method: "POST" });
      if (archive && c.id === state.currentId) { newChat(); return; }
      loadConversations();
    } catch (e) { alert(e.message); }
  }

  async function deleteConversation(c) {
    if (state.streaming && c.id === state.currentId) return;
    let info;
    try { info = await api(`/api/conversations/${c.id}/info`); } catch (e) { alert(e.message); return; }
    const lines = [`Its ${info.messages} message${info.messages === 1 ? "" : "s"} will be deleted from ALIAS. This can't be undone.`];
    if (info.files) lines.push(`Its folder (${info.files} file${info.files === 1 ? "" : "s"}: what it made and what you attached) goes to the Recycle Bin.`);
    lines.push("Its transcript note leaves the Library (the vault's history keeps a copy). Notes it saved on purpose stay.");
    lines.push("To hide it but keep everything, use Archive instead.");
    const ok = await confirmDialog({ title: `Delete "${info.title}"?`, lines, confirm: "Delete chat", danger: true,
      alt: info.archived ? null : { label: "Archive instead", run: () => archiveConversation(c, true) } });
    if (!ok) return;
    try {
      await api(`/api/conversations/${c.id}`, { method: "DELETE" });
      if (c.id === state.currentId) { newChat(); return; }
      loadConversations();
    } catch (e) { alert("Not deleted: " + e.message); }
  }

  // A yes/no dialog. opts: {title, lines[], confirm, danger, alt: {label, run}}. Resolves true on confirm.
  function confirmDialog(opts) {
    const dlg = $("#confirm-dialog");
    $("#confirm-title").textContent = opts.title;
    const body = $("#confirm-body");
    body.innerHTML = "";
    for (const line of opts.lines || []) body.append(el("p", { text: line }));
    const yes = $("#confirm-yes"), alt = $("#confirm-alt");
    yes.textContent = opts.confirm || "OK";
    yes.className = "btn " + (opts.danger ? "btn-danger-solid" : "btn-primary");
    alt.classList.toggle("hidden", !opts.alt);
    if (opts.alt) alt.textContent = opts.alt.label;
    return new Promise((resolve) => {
      const close = (v) => { dlg.close(); yes.onclick = alt.onclick = $("#confirm-no").onclick = null; resolve(v); };
      yes.onclick = () => close(true);
      $("#confirm-no").onclick = () => close(false);
      alt.onclick = () => { close(false); if (opts.alt) opts.alt.run(); };
      dlg.oncancel = () => resolve(false);
      dlg.showModal();
      $("#confirm-no").focus();
    });
  }

  async function openConversation(id) {
    if (state.streaming) return;
    const data = await api(`/api/conversations/${id}`);
    if (id !== state.currentId) clearAttachments();      // they belong to the chat they were attached in
    state.currentId = id;
    $("#conv-title").textContent = data.conversation.title;
    const box = $("#messages");
    box.innerHTML = "";
    for (const m of data.messages) box.append(renderMessage(m));
    if (!data.messages.length) showEmpty();
    scrollToBottom(true);
    loadConversations();
    refreshMeter();
  }

  // ------------------------------------------------------------------ live monitor (alias/monitor.py)
  // One widget: what is running, the model's tokens as they come (llama.cpp), and CPU, RAM and GPU.
  // Shown on Projects, and in Chat while a reply streams. Polls only while it is on screen.
  const monitor = { timer: null };

  // Where the widget goes on the page in front, given the latest reading (null: nowhere).
  function monitorPlace(snap) {
    if (document.hidden) return null;
    if (state.view === "projects" || state.view === "rea") return state.view;
    if (state.view !== "chat") return null;
    if (state.streaming) return "chat";
    // a project's own conversation while that project runs (its steps report here)
    const conv = state.conversations.find(c => c.id === state.currentId);
    return snap && conv && snap.running.some(p => p.conversation_id === conv.id || p.id === conv.project_id) ? "chat" : null;
  }

  function scheduleMonitor(delay = 1500) {
    clearTimeout(monitor.timer);
    monitor.timer = setTimeout(tickMonitor, delay);
  }

  async function tickMonitor() {
    const hideAll = (except) => document.querySelectorAll(".monitor").forEach(m => {
      if (m.dataset.place !== except) m.classList.add("hidden");
    });
    if (document.hidden || !["projects", "rea", "chat"].includes(state.view)) { hideAll(null); scheduleMonitor(2000); return; }
    let snap = null;
    try { snap = await api("/api/monitor"); } catch (_) { /* older server, or it is restarting */ }
    const place = monitorPlace(snap);
    hideAll(place);
    const box = place && document.querySelector(`.monitor[data-place="${place}"]`);
    if (box && snap) renderMonitor(box, snap, place); else if (box) box.classList.add("hidden");
    const busy = snap && (snap.running.length || snap.models.some(m => m.phase !== "idle"));
    scheduleMonitor(place && (busy || state.streaming) ? 1500 : 4000);
  }

  function monBar(pct, hot) {
    const p = Math.max(0, Math.min(100, pct || 0));
    return el("span", { class: "mon-bar" }, el("span", { class: "mon-fill" + (hot || p >= 90 ? " hot" : p >= 70 ? " warm" : ""), style: `width:${p}%` }));
  }

  function fmtAgo(since) {
    const s = Math.max(0, Math.round(Date.now() / 1000 - since));
    return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  }

  function renderMonitor(box, s, place) {
    box.innerHTML = "";
    box.classList.remove("hidden");
    // What is running
    const what = el("div", { class: "mon-row mon-what" });
    if (s.running.length) {
      for (const p of s.running.slice(0, 2)) {
        const tag = p.lane === "rea" ? "REA" : "Project";
        what.append(el("span", { class: "mon-run", title: p.name }, el("span", { class: "mon-dot" }),
          el("strong", { text: `${tag}: ` }), document.createTextNode(p.step
            ? `step ${p.step.idx + 1}, ${p.step.title} (${fmtAgo(p.step.started_at)})` : `${p.name} (${p.status})`)));
      }
    } else what.append(el("span", { class: "muted", text: state.streaming && place === "chat" ? "Replying..." : "Nothing running" }));
    box.append(what);
    // The model's tokens
    const active = s.models.filter(m => m.phase !== "idle");
    for (const m of (active.length ? active : s.models.slice(0, 1))) {
      const row = el("div", { class: "mon-row mon-model" }, el("span", { class: "mon-label", text: m.model }));
      const ctx = m.n_ctx ? ` · context ${fmtTokens(m.prompt_tokens + m.generated)} / ${fmtTokens(m.n_ctx)}` : "";
      if (m.phase === "writing") {
        row.append(el("span", { class: "mon-phase writing", text: "writing" }),
          el("span", { text: `${m.generated.toLocaleString()} tokens` + (m.tok_s ? ` · ${m.tok_s} tok/s` : "") + ctx }));
      } else if (m.phase === "reading") {
        const pct = m.prompt_tokens ? Math.round(m.prompt_done / m.prompt_tokens * 100) : 0;
        row.append(el("span", { class: "mon-phase reading", text: "reading the prompt" }), monBar(pct),
          el("span", { text: `${fmtTokens(m.prompt_done)} / ${fmtTokens(m.prompt_tokens)}` + ctx }));
      } else {
        row.append(el("span", { class: "mon-phase", text: "idle" }),
          el("span", { class: "muted", text: m.prompt_tokens ? `last prompt ${fmtTokens(m.prompt_tokens)}${m.n_ctx ? " / " + fmtTokens(m.n_ctx) : ""}` : "" }));
      }
      box.append(row);
    }
    if (!s.models.length && (s.running.length || place === "chat")) {
      box.append(el("div", { class: "mon-row muted", text: "Live token counts come from llama.cpp; LM Studio shows a reply's speed when it finishes." }));
    }
    // The PC
    const r = s.resources || {};
    const res = el("div", { class: "mon-row mon-res" });
    if (r.cpu_pct != null) res.append(el("span", { class: "mon-label", text: "CPU" }), monBar(r.cpu_pct), el("span", { text: `${Math.round(r.cpu_pct)}%` }));
    if (r.ram_total_gib) {
      res.append(el("span", { class: "mon-label", text: "RAM" }), monBar(r.ram_used_gib / r.ram_total_gib * 100),
        el("span", { text: `${r.ram_used_gib} / ${r.ram_total_gib} GiB` }));
    }
    for (const g of r.gpus || []) {
      const name = (r.gpus.length > 1 ? `GPU ${g.index}` : "GPU");
      if (g.utilization_pct != null) res.append(el("span", { class: "mon-label", text: name, title: g.name }), monBar(g.utilization_pct), el("span", { text: `${Math.round(g.utilization_pct)}%` }));
      res.append(el("span", { class: "mon-label", text: "VRAM" }), monBar(g.vram_used_gib / g.vram_total_gib * 100),
        el("span", { text: `${g.vram_used_gib} / ${g.vram_total_gib} GiB` + (g.temperature_c != null ? ` · ${Math.round(g.temperature_c)}°C` : "") }));
    }
    box.append(res);
  }

  // ------------------------------------------------------------------ context meter (alias/context.py)
  function fmtTokens(n) { return n >= 1000 ? (n / 1000).toFixed(1) + "K" : String(n); }

  function showMeter(c) {
    const box = $("#ctx-meter");
    if (!c) { box.classList.add("hidden"); return; }
    box.classList.remove("hidden");
    const pct = Math.min(100, Math.round(c.used / c.window * 100));
    $("#ctx-fill").style.width = pct + "%";
    $("#ctx-fill").className = "ctx-fill" + (c.will_compact ? " hot" : pct > 70 ? " warm" : "");
    $("#ctx-text").textContent = `~${fmtTokens(c.used)} / ${fmtTokens(c.window)}`;
    const src = { settings: "set in Settings", role: "set on the Models page", loaded: "as loaded in LM Studio", default: "a guess: LM Studio didn't say" }[c.source] || c.source;
    box.title = `Context: about ${c.used.toLocaleString()} of ${c.window.toLocaleString()} tokens (${src}). `
      + `Prompt and tools ~${c.fixed.toLocaleString()}, conversation ~${c.history.toLocaleString()}.`
      + (c.compactions ? ` Compacted ${c.compactions} time(s).` : "")
      + (c.will_compact ? " The next message will compact older turns first." : "");
  }

  async function refreshMeter() {
    if (!state.currentId) { showMeter(null); return; }
    try { showMeter(await api(`/api/conversations/${state.currentId}/context`)); } catch (_) { showMeter(null); }
  }

  async function compactNow() {
    if (!state.currentId || state.streaming) return;
    const btn = $("#ctx-compact"); btn.disabled = true; btn.textContent = "Compacting...";
    try {
      const r = await api(`/api/conversations/${state.currentId}/compact`, { method: "POST" });
      showMeter(r.context);
      $("#messages").append(el("div", { class: "sys-note", text: r.compacted
        ? `Compacted ${r.compacted.compacted} older messages into a summary; the last ${r.compacted.kept} stay word for word.`
        : "This chat is short; nothing to compact." }));
      scrollToBottom(true);
    } catch (e) { alert("Compacting failed: " + e.message); }
    finally { btn.disabled = false; btn.textContent = "Compact"; }
  }

  async function handOff() {
    if (!state.currentId || state.streaming) return;
    const btn = $("#ctx-handoff"); btn.disabled = true; btn.textContent = "Writing brief...";
    try {
      const conv = await api(`/api/conversations/${state.currentId}/handoff`, { method: "POST" });
      await openConversation(conv.id);
    } catch (e) { alert("Hand off failed: " + e.message); }
    finally { btn.disabled = false; btn.textContent = "Hand off"; }
  }

  function showEmpty() {
    $("#messages").innerHTML =
      '<div class="empty"><div class="brand-mark">ALIAS</div><p>Ask anything, or ask ALIAS to make something. Your chats and notes stay on this PC.</p></div>';
  }

  function newChat(stay) {                     // stay: reset the chat view without switching to it
    if (state.streaming) return;
    state.currentId = null;
    $("#conv-title").textContent = "New chat";
    showMeter(null);
    showEmpty();
    clearAttachments();
    loadConversations();
    if (stay === true) return;
    showView("chat");
    $("#input").focus();
  }

  // ------------------------------------------------------------------ rendering messages
  function renderMessage(m) {
    const meta = m.meta || {};
    const err = meta.error;
    const art = el("article", { class: "msg " + m.role + (err ? " error" : "") });
    const role = el("div", { class: "msg-role", text: m.role === "user" ? "You" : "ALIAS" });
    if (m.role === "assistant" && meta.model) {
      const bits = [meta.model];
      if (meta.elapsed_s) bits.push(meta.elapsed_s + "s");
      if (meta.tokens_per_s) bits.push(meta.tokens_per_s + " tok/s");
      if (meta.reasoning_level) bits.push("thinking " + (meta.reasoning_level === "none" ? "off" : meta.reasoning_level));
      if (meta.tool_mode === "json") bits.push("JSON tool calls");
      if (meta.tools && meta.tools.length) bits.push(meta.tools.length + " tool call" + (meta.tools.length > 1 ? "s" : ""));
      role.append(el("span", { text: bits.join(" - ") }));
    }
    art.append(role);
    if (meta.reasoning) art.append(reasoningBox(meta.reasoning));
    for (const t of meta.tools || []) art.append(toolPanel(t));
    const body = el("div", { class: "msg-body" });
    body.innerHTML = m.content ? window.renderMarkdown(m.content) : "";
    art.append(body);
    if (meta.attachments && meta.attachments.length) {
      art.append(el("div", { class: "msg-attachments" }, ...meta.attachments.map(a => el("span", { class: "chip", title: a.path },
        el("span", { text: a.kind === "folder" ? "📁" : "📄" }), el("span", { class: "chip-name", text: a.name }),
        el("span", { class: "chip-size", text: a.kind === "folder" ? `${a.files} files` : fmtSize(a.size) })))));
    }
    if (meta.artifacts && meta.artifacts.length) art.append(artifactCards(meta.artifacts));
    if (meta.gaps && meta.project_id) for (const n of meta.gaps) {           // a build step held on a spec question
      art.append(el("div", { class: "gap-card" }, el("strong", { text: `Question ${n}` }), gapButtons(meta.project_id, n, null)));
    }
    if (m.role === "assistant" && m.content && m.content.trim()) {
      const tools = el("div", { class: "msg-tools" });
      const readBtn = el("button", { class: "tool-btn", text: "🔊 Read aloud", title: "Read this reply aloud (Windows voice, offline)" });
      readBtn.onclick = () => readAloud(m.content, readBtn);
      const copyBtn = el("button", { class: "tool-btn", text: "Copy", title: "Copy the reply as Markdown" });
      copyBtn.onclick = async () => {
        try { await navigator.clipboard.writeText(m.content); copyBtn.textContent = "Copied"; }
        catch (_) { copyBtn.textContent = "Copy failed"; }
        setTimeout(() => { copyBtn.textContent = "Copy"; }, 1500);
      };
      tools.append(readBtn, copyBtn);
      art.append(tools);
      art._readBtn = readBtn;
    }
    if (meta.memory_warning) art.append(el("div", { class: "memory-warning",
      text: "Nothing was saved: this reply says it stored something, but no note was written. Ask again, or add it yourself in the Library." }));
    if (err) art.append(errorBox(err));
    return art;
  }

  function reasoningBox(text) {
    const pre = el("pre", { text });
    return el("details", { class: "reasoning" }, el("summary", { text: "Thinking" }), pre);
  }

  function errorBox(err) {
    return el("div", { class: "error-box" },
      el("div", { text: `Error [${err.code}]: ${err.message}` }),
      err.hint ? el("div", { class: "hint", text: "Fix: " + err.hint }) : null);
  }

  function prettyArgs(raw) {
    try { return JSON.stringify(JSON.parse(raw), null, 2); } catch (_) { return raw || ""; }
  }

  function toolPanel(t) {
    const running = t.ok === undefined;
    const d = el("details", { class: "tool " + (running ? "running" : t.ok ? "ok" : "fail") });
    const stateText = running ? "running" : t.ok ? `done${t.elapsed_s !== undefined ? " " + t.elapsed_s + "s" : ""}` : "failed";
    d.append(el("summary", {}, el("span", { class: "tname", text: t.name }), el("span", { class: "tstate", text: stateText })));
    d.append(el("pre", { text: "arguments:\n" + prettyArgs(t.arguments) }));
    if (!running) {
      const outText = t.ok ? t.output : `${t.error.code}: ${t.error.message}${t.error.hint ? "\nhint: " + t.error.hint : ""}`;
      d.append(el("pre", { text: "result:\n" + (outText || "(no output)") }));
      const g = guardNote(t.guard);
      if (g) { d.append(g); d.classList.add("guarded"); }
    }
    return d;
  }

  // Approval card for a risky operation (alias/approvals.py). The agent waits until you answer.
  function approvalCard(d) {
    const card = el("div", { class: "approval", "data-approval": d.id });
    card.append(el("div", { class: "approval-head" },
      el("strong", { text: `Allow ${d.name}?` }),
      el("span", { class: "muted", text: ` It ${d.reason}.` })));
    card.append(el("pre", { text: d.preview || "" }));
    const decide = async (decision) => {
      card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      try {
        await api(`/api/approvals/${d.id}`, { method: "POST", body: { decision } });
        settleApproval(card, decision);
      } catch (e) {
        settleApproval(card, "expired");
      }
    };
    card.append(el("div", { class: "approval-actions" },
      el("button", { class: "btn btn-primary", text: "Run once", onclick: () => decide("once") }),
      el("button", { class: "btn", text: `Always allow ${d.name}`, onclick: () => decide("always") }),
      el("button", { class: "btn btn-danger", text: "Don't run", onclick: () => decide("deny") })));
    return card;
  }

  function settleApproval(card, decision) {
    const words = { once: "Allowed once.", always: "Allowed (always for this operation).", deny: "Not run: you declined.",
      timeout: "Not run: no answer in time.", expired: "This request already expired.", none: "Not run." };
    const actions = card.querySelector(".approval-actions");
    if (actions) actions.replaceWith(el("div", { class: "approval-result " + decision, text: words[decision] || decision }));
  }

  function guardNote(g) {
    if (!g) return null;
    const bits = [];
    if (g.redacted && Object.keys(g.redacted).length) bits.push("secrets redacted");
    if (g.flags && g.flags.length) bits.push("instruction-like text flagged");
    if (g.saved) bits.push(`trimmed (${g.original_chars} chars, full copy in ${g.saved})`);
    return bits.length ? el("div", { class: "guard-note", text: "Guard: " + bits.join("; ") }) : null;
  }

  function artifactCards(list) {
    const wrap = el("div", { class: "artifacts" });
    for (const a of list) {
      const card = el("div", { class: "artifact" });
      card.append(el("div", { class: "aname", text: a.relpath }));
      card.append(el("div", { class: "ameta" },
        el("span", { class: "badge " + a.status, text: a.status }),
        document.createTextNode(`  ${fmtSize(a.size)} - ${a.verification.detail}`)));
      if (a.mime.startsWith("image/") && a.status === "verified") {
        card.append(el("img", { src: `/api/artifacts/${a.id}/preview?v=${a.sha256.slice(0, 8)}`, alt: a.name }));
      }
      const actions = el("div", { class: "aactions" },
        el("a", { class: "btn btn-primary", href: `/api/artifacts/${a.id}/download`, text: "Download" }));
      if (!a.mime.startsWith("image/")) {
        actions.append(el("button", { class: "btn", text: "View", onclick: () => viewText(a) }));
      }
      card.append(actions);
      wrap.append(card);
    }
    return wrap;
  }

  async function viewText(a) {
    const body = $("#viewer-body");
    $("#viewer-title").textContent = a.relpath;
    body.innerHTML = "";
    $("#viewer").showModal();
    if (a.mime && a.mime.startsWith("image/") && a.status === "verified") {
      body.append(el("img", { src: `/api/artifacts/${a.id}/preview?v=${a.sha256.slice(0, 8)}`, alt: a.name }));
      return;
    }
    const pre = el("pre", { text: "Loading..." });
    body.append(pre);
    try {
      const res = await fetch(`/api/artifacts/${a.id}/preview`);
      pre.textContent = res.ok ? await res.text() : "No preview available for this file type. Use Download.";
    } catch (e) {
      pre.textContent = "Preview failed: " + e.message;
    }
  }

  function scrollToBottom(force) {
    const box = $("#messages");
    const near = box.scrollHeight - box.scrollTop - box.clientHeight < 160;
    if (force || near) box.scrollTop = box.scrollHeight;
  }

  // ------------------------------------------------------------------ sending
  async function send() {
    const input = $("#input");
    let text = input.value.trim();
    if (state.streaming) return;
    if (state.attachments.some(a => a.status === "uploading")) { toast("Wait for the attachments to finish uploading."); return; }
    const attached = state.attachments.filter(a => a.status === "ready").map(a => a.path);
    if (!text && attached.length) text = "(see the attached files)";
    if (state.dictation || state.transcribing) {           // let the words land first, then send
      if (state.dictation) state.dictation.stop();
      toast("Finishing dictation. Check the text, then send.");
      return;
    }
    if (!text) return;
    state.streaming = true;
    setBusy(true);
    scheduleMonitor(300);
    try {
      if (state.switching) await state.switching.catch(() => {});   // a model switch from the top bar lands first
      if (!state.currentId) {
        const conv = await api("/api/conversations", { method: "POST", body: {} });
        state.currentId = conv.id;
        $("#messages").innerHTML = "";
      }
      input.value = "";
      autoGrow();
      clearAttachments();

      const res = await fetch(`/api/conversations/${state.currentId}/messages`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, reasoning: reasoningLevel(), attachments: attached }),
      });
      if (!res.ok || !res.body) throw new Error(`${res.status} ${res.statusText}`);

      const box = $("#messages");
      // The top bar shows the chat model (also when chat runs on another engine); settings.model is LM Studio's.
      const live = renderMessage({ role: "assistant", content: "", meta: { model: $("#model-select").value || state.settings.model } });
      let liveBody = live.querySelector(".msg-body");
      liveBody.classList.add("cursor");
      let liveReasoning = null;
      let content = "";
      let pendingRender = false;
      const toolEls = {};
      let compactNote = null;
      let handoffTo = null;

      const renderContent = () => {
        if (pendingRender) return;
        pendingRender = true;
        requestAnimationFrame(() => { liveBody.innerHTML = window.renderMarkdown(content); pendingRender = false; scrollToBottom(); });
      };

      const handlers = {
        user_saved: (d) => { box.append(renderMessage(d.message)); box.append(live); scrollToBottom(true); },
        token: (d) => { content += d.text; renderContent(); },
        reasoning: (d) => {
          if (!liveReasoning) { liveReasoning = reasoningBox(""); liveReasoning.open = true; live.insertBefore(liveReasoning, liveBody); }
          liveReasoning.querySelector("pre").textContent += d.text;
          scrollToBottom();
        },
        tool_start: (d) => {
          if (liveReasoning) liveReasoning.open = false;
          if (content.trim()) content += "\n\n";
          const p = toolPanel(d);
          toolEls[d.id] = p;
          live.insertBefore(p, liveBody);
          scrollToBottom();
        },
        tool_end: (d) => {
          const p = toolPanel(d);
          if (toolEls[d.id]) toolEls[d.id].replaceWith(p); else live.insertBefore(p, liveBody);
          toolEls[d.id] = p;
          if (d.artifacts && d.artifacts.length) live.insertBefore(artifactCards(d.artifacts), liveBody);
          scrollToBottom();
        },
        approval_request: (d) => { live.insertBefore(approvalCard(d), liveBody); scrollToBottom(true); },
        approval_resolved: (d) => {
          const card = live.querySelector(`[data-approval="${d.id}"]`);
          if (card) settleApproval(card, d.decision);
        },
        compacting: () => {
          compactNote = el("div", { class: "sys-note", text: "Compacting older turns to fit the model's context..." });
          box.insertBefore(compactNote, live);
        },
        compacted: (d) => {
          const note = compactNote;
          const text = d.error ? `Could not compact (${d.error.message}); the oldest turns were left out instead.`
            : d.compacted ? `Compacted ${d.compacted} older messages into a summary; the last ${d.kept} stay word for word.` : "Nothing to compact.";
          if (note) note.textContent = text;
        },
        done: (d) => {
          const final = renderMessage(d.message);
          live.replaceWith(final); if (d.context) showMeter(d.context);
          handoffTo = (d.message.meta || {}).handoff_to || null;
          if (((state.settings || {}).voice || {}).auto_read && final._readBtn) readAloud(d.message.content, final._readBtn);
        },
        error: (d) => { live.replaceWith(renderMessage(d.message)); if (d.context) showMeter(d.context); },
      };
      await readSSE(res.body, (event, data) => { if (handlers[event]) handlers[event](data); });
      if (handoffTo) { state.streaming = false; await openConversation(handoffTo); return; }
      scrollToBottom(true);
      const conv = await api(`/api/conversations/${state.currentId}`);
      $("#conv-title").textContent = conv.conversation.title;
      loadConversations();
    } catch (e) {
      $("#messages").append(renderMessage({ role: "assistant", content: "",
        meta: { error: { code: "ui.request_failed", message: e.message, hint: "Check that the ALIAS console window is still open." } } }));
    } finally {
      state.streaming = false;
      setBusy(false);
      input.focus();
    }
  }

  async function readSSE(stream, onEvent) {
    const reader = stream.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const raw = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let event = "message", data = "";
        for (const line of raw.split("\n")) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          else if (line.startsWith("data:")) data += line.slice(5).trim();
        }
        if (data) onEvent(event, JSON.parse(data));
      }
    }
  }

  function setBusy(busy) {
    $("#send").disabled = busy;
    $("#clear").disabled = busy;
    $("#new-chat").disabled = busy;
    $("#send").textContent = busy ? "..." : "Send";
  }

  function autoGrow() {
    const t = $("#input");
    t.style.height = "auto";
    t.style.height = Math.min(t.scrollHeight, window.innerHeight * 0.4 / uiZoom()) + "px";
  }

  // ------------------------------------------------------------------ voice (alias/voice.py: Windows' own, offline)
  // Markdown to something worth hearing: no code, no link targets, no symbols.
  function speakable(md) {
    return md
      .replace(/```[\s\S]*?```/g, " (code block) ")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/!\[[^\]]*\]\([^)]*\)/g, " ")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/^\s*\|?[\s:|-]+\|[\s:|-]*$/gm, " ")
      .replace(/\|/g, ", ")
      .replace(/^#{1,6}\s+/gm, "")
      .replace(/^\s*[-*+]\s+/gm, "")
      .replace(/^\s*>\s?/gm, "")
      .replace(/(\*\*|__|\*|_|~~)(.+?)\1/g, "$2")
      .replace(/https?:\/\/\S+/g, " link ")
      .replace(/[ \t]+/g, " ")
      .trim();
  }

  function speechChunks(text, max = 380) {
    const parts = text.split(/(?<=[.!?])\s+|\n+/).map(s => s.trim()).filter(Boolean);
    const out = [];
    let cur = "";
    for (let p of parts) {
      while (p.length > max) { const cut = p.lastIndexOf(" ", max) > 50 ? p.lastIndexOf(" ", max) : max; out.push(p.slice(0, cut)); p = p.slice(cut).trim(); }
      if (cur && (cur + " " + p).length > max) { out.push(cur); cur = p; } else cur = cur ? cur + " " + p : p;
    }
    if (cur) out.push(cur);
    return out;
  }

  function stopSpeaking() { if (state.speech) state.speech.stop(); }

  async function readAloud(markdown, btn) {
    const same = state.speech && state.speech.btn === btn;
    stopSpeaking();
    if (same) return;                                   // the button toggles
    const chunks = speechChunks(speakable(markdown));
    if (!chunks.length) return;
    const audio = new Audio();
    let stopped = false;
    const urls = [];
    const label = btn ? btn.textContent : "";
    const speech = { btn, stop: () => {
      stopped = true; audio.pause(); urls.forEach(u => URL.revokeObjectURL(u));
      if (btn) { btn.textContent = label; btn.classList.remove("speaking"); btn.parentElement.classList.remove("active"); }
      if (state.speech === speech) state.speech = null;
    } };
    state.speech = speech;
    if (btn) { btn.textContent = "■ Stop reading"; btn.classList.add("speaking"); btn.parentElement.classList.add("active"); }
    const fetchChunk = async (text) => {
      const res = await fetch("/api/voice/speak", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
      if (!res.ok) { let msg = res.statusText; try { msg = (await res.json()).detail; } catch (_) {} throw new Error(msg); }
      const url = URL.createObjectURL(await res.blob()); urls.push(url); return url;
    };
    try {
      let next = fetchChunk(chunks[0]);
      for (let i = 0; i < chunks.length && !stopped; i++) {
        const url = await next;
        if (stopped) break;
        next = i + 1 < chunks.length ? fetchChunk(chunks[i + 1]) : null;   // fetch ahead while this one plays
        if (next) next.catch(() => {});
        audio.src = url;
        await audio.play();
        await new Promise((resolve) => { audio.onended = resolve; audio.onpause = () => { if (stopped) resolve(); }; });
      }
    } catch (e) {
      if (!stopped) toast("Read aloud failed: " + e.message);
    } finally {
      if (!stopped) speech.stop();
    }
  }

  // 16 kHz mono 16-bit WAV, what Windows' recognizer reads best.
  async function toWav16k(blob) {
    const ctx = new AudioContext();
    let audio;
    try { audio = await ctx.decodeAudioData(await blob.arrayBuffer()); } finally { ctx.close(); }
    const rate = 16000, length = Math.max(1, Math.ceil(audio.duration * rate));
    const off = new OfflineAudioContext(1, length, rate);
    const src = off.createBufferSource();
    src.buffer = audio; src.connect(off.destination); src.start();
    const pcm = (await off.startRendering()).getChannelData(0);
    const out = new DataView(new ArrayBuffer(44 + pcm.length * 2));
    const put = (o, s) => { for (let i = 0; i < s.length; i++) out.setUint8(o + i, s.charCodeAt(i)); };
    put(0, "RIFF"); out.setUint32(4, 36 + pcm.length * 2, true); put(8, "WAVE"); put(12, "fmt ");
    out.setUint32(16, 16, true); out.setUint16(20, 1, true); out.setUint16(22, 1, true);
    out.setUint32(24, rate, true); out.setUint32(28, rate * 2, true); out.setUint16(32, 2, true); out.setUint16(34, 16, true);
    put(36, "data"); out.setUint32(40, pcm.length * 2, true);
    for (let i = 0; i < pcm.length; i++) out.setInt16(44 + i * 2, Math.max(-1, Math.min(1, pcm[i])) * 0x7fff, true);
    return new Blob([out], { type: "audio/wav" });
  }

  function micState(mode, text) {
    const mic = $("#mic-btn"), status = $("#mic-status");
    mic.classList.toggle("listening", mode === "listening");
    mic.classList.toggle("working", mode === "working");
    mic.title = mode === "listening" ? "Stop and type what you said" : "Dictate: speak, and the words appear here (Ctrl+Shift+Space)";
    status.textContent = text || "";
    status.classList.toggle("hidden", !text);
  }

  function insertAtCursor(text) {
    const input = $("#input");
    const start = input.selectionStart ?? input.value.length, end = input.selectionEnd ?? input.value.length;
    const before = input.value.slice(0, start), after = input.value.slice(end);
    const pad = before && !/\s$/.test(before) ? " " : "";
    input.value = before + pad + text + after;
    const pos = (before + pad + text).length;
    input.focus(); input.setSelectionRange(pos, pos);
    autoGrow();
  }

  async function toggleDictation() {
    if (state.dictation) { state.dictation.stop(); return; }
    if (state.transcribing) return;
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
    } catch (e) {
      micState("", "");
      toast(e.name === "NotFoundError" ? "No microphone found." : "The microphone isn't available: " + (e.message || e.name));
      return;
    }
    stopSpeaking();
    const rec = new MediaRecorder(stream);
    const chunks = [];
    const started = Date.now();
    const tick = setInterval(() => {
      const s = Math.round((Date.now() - started) / 1000);
      micState("listening", `Listening ${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")} · click the mic to stop`);
      if (s >= 180) rec.stop();                          // 3 minutes per dictation
    }, 250);
    rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    rec.onstop = async () => {
      clearInterval(tick);
      stream.getTracks().forEach(t => t.stop());
      state.dictation = null;
      if (!chunks.length || Date.now() - started < 400) { micState("", ""); return; }
      state.transcribing = true;
      micState("working", "Turning speech into text...");
      try {
        const wav = await toWav16k(new Blob(chunks, { type: rec.mimeType }));
        const res = await fetch("/api/voice/transcribe", { method: "POST", body: wav, headers: { "Content-Type": "audio/wav" } });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : res.statusText);
        if (data.text) insertAtCursor(data.text); else toast("No words recognized. Speak a little closer to the mic, then try again.");
      } catch (e) { toast("Dictation failed: " + e.message); }
      finally { state.transcribing = false; micState("", ""); }
    };
    state.dictation = { stop: () => { if (rec.state !== "inactive") rec.stop(); } };
    rec.start(500);
    micState("listening", "Listening 0:00 · click the mic to stop");
  }

  // ------------------------------------------------------------------ thinking level (under the chat box)
  const REASONING = [
    { id: "", label: "Auto", hint: "the chat model's setting" },
    { id: "none", label: "Off", hint: "answer straight away" },
    { id: "low", label: "Low", hint: "a short think" },
    { id: "medium", label: "Medium", hint: "" },
    { id: "high", label: "High", hint: "think longest" },
  ];

  function reasoningLevel() { return localStorage.getItem("alias.reasoning") || ""; }

  function showReasoning() {
    const level = reasoningLevel();
    const it = REASONING.find(r => r.id === level) || REASONING[0];
    const btn = $("#reasoning-btn");
    btn.textContent = `Thinking: ${it.label} ▾`;
    btn.classList.toggle("set", !!level);
    const role = ((state.settings || {}).roles || {}).chat || {};
    btn.title = "How much the model thinks before answering (this and later messages). Auto = "
      + (role.reasoning ? `the chat role's setting (${role.reasoning})` : "the model's own default") + ".";
  }

  function reasoningMenu() {
    const level = reasoningLevel();
    popMenu($("#reasoning-btn"), REASONING.map(r => ({
      label: (r.id === level ? "✓ " : "  ") + r.label + (r.hint ? `  ·  ${r.hint}` : ""),
      onclick: () => { localStorage.setItem("alias.reasoning", r.id); showReasoning(); $("#input").focus(); },
    })));
  }

  // ------------------------------------------------------------------ attachments (the + button)
  const SKIP_DIRS = new Set([".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".idea", ".vs", "dist", "build", ".next", "target"]);
  const FOLDER_MAX_FILES = 400, FOLDER_MAX_BYTES = 80 * 1048576, FILE_MAX = 50 * 1048576;
  state.attachments = [];

  function clearAttachments() { state.attachments = []; renderChips(); }

  function renderChips() {
    const box = $("#attach-chips");
    box.innerHTML = "";
    box.classList.toggle("hidden", !state.attachments.length);
    for (const a of state.attachments) {
      const size = a.kind === "folder" ? `${a.files || 0} files` : a.size !== undefined ? fmtSize(a.size) : "";
      const chip = el("span", { class: "chip" + (a.status === "uploading" ? " uploading" : a.status === "failed" ? " failed" : ""),
        title: a.error || a.path || a.name },
        el("span", { text: a.kind === "folder" ? "📁" : "📄" }),
        el("span", { class: "chip-name", text: a.name }),
        el("span", { class: "chip-size", text: a.status === "uploading" ? (a.progress || "uploading...") : a.status === "failed" ? "failed" : size }),
        el("button", { title: "Remove", "aria-label": "Remove " + a.name, text: "×", onclick: () => removeAttachment(a) }));
      box.append(chip);
    }
  }

  async function ensureConversation() {
    if (state.currentId) return state.currentId;
    const conv = await api("/api/conversations", { method: "POST", body: {} });
    state.currentId = conv.id;
    $("#messages").innerHTML = "";
    loadConversations();
    return conv.id;
  }

  async function uploadOne(cid, file, name, folder) {
    const q = new URLSearchParams({ name });
    if (folder) q.set("folder", folder);
    const res = await fetch(`/api/conversations/${cid}/attachments?${q}`, { method: "POST", body: file,
      headers: { "Content-Type": "application/octet-stream" } });
    if (!res.ok) {
      let msg = res.statusText;
      try { const j = await res.json(); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch (_) {}
      throw new Error(msg);
    }
    return res.json();
  }

  async function attachFiles(fileList) {
    const files = [...fileList];
    if (!files.length) return;
    const cid = await ensureConversation();
    await Promise.all(files.map(async (f) => {
      const a = { name: f.name || "pasted-file", kind: "file", status: "uploading", size: f.size };
      state.attachments.push(a); renderChips();
      try {
        if (f.size > FILE_MAX) throw new Error(`larger than ${FILE_MAX / 1048576} MB`);
        Object.assign(a, await uploadOne(cid, f, a.name), { status: "ready" });
      } catch (e) { a.status = "failed"; a.error = e.message; }
      renderChips();
    }));
  }

  async function attachFolder(fileList) {
    const all = [...fileList].filter(f => f.webkitRelativePath);
    if (!all.length) return;
    const root = all[0].webkitRelativePath.split("/")[0];
    const files = all.filter(f => !f.webkitRelativePath.split("/").slice(0, -1).some(d => SKIP_DIRS.has(d)));
    const skipped = all.length - files.length;
    const bytes = files.reduce((n, f) => n + f.size, 0);
    if (files.length > FOLDER_MAX_FILES || bytes > FOLDER_MAX_BYTES) {
      alert(`"${root}" has ${files.length} files (${fmtSize(bytes)}). ALIAS copies at most ${FOLDER_MAX_FILES} files / `
        + `${FOLDER_MAX_BYTES / 1048576} MB per folder. Attach a smaller folder, or the files you need.`);
      return;
    }
    const cid = await ensureConversation();
    const a = { name: root, kind: "folder", status: "uploading", files: files.length, progress: `0/${files.length}` };
    state.attachments.push(a); renderChips();
    try {
      const { path } = await api(`/api/conversations/${cid}/attachments/folder?name=${encodeURIComponent(root)}`, { method: "POST" });
      a.path = path + "/";
      let done = 0, next = 0;
      const worker = async () => {
        while (next < files.length) {
          const f = files[next++];
          await uploadOne(cid, f, f.webkitRelativePath.split("/").slice(1).join("/"), path);
          a.progress = `${++done}/${files.length}`; renderChips();
        }
      };
      await Promise.all([worker(), worker(), worker(), worker()]);
      a.status = "ready";
      a.name = root + (skipped ? ` (${skipped} skipped)` : "");
      if (skipped) a.error = `Skipped ${skipped} files in folders like .git, node_modules and .venv.`;
    } catch (e) { a.status = "failed"; a.error = e.message; }
    renderChips();
  }

  async function removeAttachment(a) {
    state.attachments = state.attachments.filter(x => x !== a);
    renderChips();
    if (a.path && state.currentId) {
      api(`/api/conversations/${state.currentId}/attachments?path=${encodeURIComponent(a.path)}`, { method: "DELETE" }).catch(() => {});
    }
  }

  function attachMenu() {
    popMenu($("#attach-btn"), [
      { label: "Upload files...", onclick: () => $("#file-input").click() },
      { label: "Upload a folder...", onclick: () => $("#folder-input").click() },
      { label: "Use a skill or command  /", onclick: () => { const i = $("#input"); if (!i.value.startsWith("/")) i.value = "/" + i.value;
        i.focus(); i.setSelectionRange(1, 1); updateSlashMenu(); } },
    ]);
  }

  function wireComposer() {
    $("#attach-btn").onclick = attachMenu;
    $("#mic-btn").onclick = toggleDictation;
    micState("", "");
    document.addEventListener("keydown", (e) => {
      if (e.ctrlKey && e.shiftKey && e.code === "Space") { e.preventDefault(); toggleDictation(); }
      if (e.key === "Escape" && state.speech) stopSpeaking();
    });
    $("#reasoning-btn").onclick = reasoningMenu;
    $("#file-input").onchange = (e) => { attachFiles(e.target.files); e.target.value = ""; };
    $("#folder-input").onchange = (e) => { attachFolder(e.target.files); e.target.value = ""; };
    const box = $("#composer-box");
    let depth = 0;
    box.addEventListener("dragenter", (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); depth++; box.classList.add("dropping"); } });
    box.addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); });
    box.addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; box.classList.remove("dropping"); } });
    box.addEventListener("drop", (e) => {
      e.preventDefault(); depth = 0; box.classList.remove("dropping");
      const items = [...(e.dataTransfer.items || [])];
      if (items.some(i => i.webkitGetAsEntry && i.webkitGetAsEntry() && i.webkitGetAsEntry().isDirectory)) {
        alert("To attach a folder, use + > Upload a folder. Dropped files are attached.");
      }
      attachFiles([...e.dataTransfer.files].filter(f => f.size > 0 || f.type));
    });
    $("#input").addEventListener("paste", (e) => {
      const files = [...(e.clipboardData && e.clipboardData.files || [])];
      if (!files.length) return;
      e.preventDefault();
      attachFiles(files.map((f, i) => f.name && f.name !== "image.png" ? f
        : new File([f], `pasted-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}${i ? "-" + i : ""}.${(f.type.split("/")[1] || "bin")}`, { type: f.type })));
    });
    showReasoning();
  }

  // ------------------------------------------------------------------ slash commands (alias/skills)
  async function loadSkills() {
    try { state.skillInfo = await api("/api/skills"); } catch (_) { state.skillInfo = null; }
  }

  function slashOptions(prefix) {
    const info = state.skillInfo;
    if (!info) return [];
    const opts = Object.entries(info.commands).map(([name, desc]) => ({ name, desc, hint: "" }));
    if (info.enabled) {
      for (const s of info.skills) if (s.user_invocable && s.usable) opts.push({ name: s.name, desc: s.description, hint: s.argument_hint });
    }
    return opts.filter(o => o.name.startsWith(prefix)).sort((a, b) => a.name.localeCompare(b.name)).slice(0, 8);
  }

  function hideSlash() { $("#slash-menu").classList.add("hidden"); state.slashOpts = []; }

  function updateSlashMenu() {
    const m = /^\/([a-z0-9-]*)$/.exec($("#input").value);
    const opts = m ? slashOptions(m[1]) : [];
    if (!opts.length) { hideSlash(); return; }
    state.slashOpts = opts;
    state.slashSel = Math.min(state.slashSel || 0, opts.length - 1);
    const menu = $("#slash-menu");
    menu.innerHTML = "";
    opts.forEach((o, i) => menu.append(el("div", {
      class: "slash-item" + (i === state.slashSel ? " sel" : ""), role: "option",
      onmousedown: (e) => { e.preventDefault(); pickSlash(o); },
    }, el("b", { text: "/" + o.name }), el("span", { class: "muted", text: (o.hint ? o.hint + " · " : "") + o.desc }))));
    menu.classList.remove("hidden");
  }

  function pickSlash(o) {
    const input = $("#input");
    input.value = "/" + o.name + " ";
    hideSlash(); autoGrow(); input.focus();
  }

  /** Keys while the slash menu is open; returns true if the key was handled. */
  function slashKey(e) {
    const opts = state.slashOpts || [];
    if (!opts.length) return false;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      state.slashSel = (state.slashSel + (e.key === "ArrowDown" ? 1 : opts.length - 1)) % opts.length;
      updateSlashMenu(); return true;
    }
    if (e.key === "Escape") { hideSlash(); return true; }
    if (e.key === "Tab" || e.key === "Enter") {
      const typed = $("#input").value.slice(1);
      if (e.key === "Enter" && opts.some(o => o.name === typed)) { hideSlash(); return false; }   // exact: send it
      pickSlash(opts[state.slashSel] || opts[0]); return true;
    }
    return false;
  }

  // ------------------------------------------------------------------ library
  const FOLDER_NAMES = { "00_Inbox": "Inbox", "01_Projects": "Projects", "02_Areas": "Areas", "03_Resources": "Resources",
    "04_Archive": "Archive", "_profile": "Profile", "_skills": "Skills", "_sources": "Sources", "": "Vault" };

  async function loadLibrary() {
    const q = $("#lib-search").value.trim();
    const list = $("#lib-list");
    list.innerHTML = "";
    try {
      if (q) {
        const hits = await api("/api/brain/search?q=" + encodeURIComponent(q));
        if (!hits.length) list.append(el("div", { class: "muted pad", text: "No matches." }));
        for (const h of hits) list.append(libItem(h, h.snippet));
        return;
      }
      const notes = await api("/api/brain/notes");
      const groups = {};
      for (const n of notes) (groups[n.folder] = groups[n.folder] || []).push(n);
      const order = ["_profile", "00_Inbox", "01_Projects", "02_Areas", "03_Resources", "_skills", "04_Archive", "_sources", ""];
      for (const f of order.concat(Object.keys(groups).filter(k => !order.includes(k)))) {
        if (!groups[f]) continue;
        list.append(el("div", { class: "lib-group", text: `${FOLDER_NAMES[f] || f} (${groups[f].length})` }));
        for (const n of groups[f]) list.append(libItem(n));
      }
    } catch (e) {
      list.append(el("div", { class: "error-text pad", text: "Library failed to load: " + e.message }));
    }
  }

  function libItem(n, snippet) {
    const b = el("button", { class: "lib-item" + (n.path === state.libPath ? " active" : ""), onclick: () => openNote(n.path) },
      el("span", { text: n.title + (n.ai_written ? "  (AI)" : "") }),
      el("span", { class: "lpath", text: n.path }));
    if (snippet) b.append(el("span", { class: "lsnip", text: snippet }));
    return b;
  }

  async function openNote(path) {
    state.libPath = path;
    document.querySelectorAll(".lib-item").forEach(b => b.classList.toggle("active", b.querySelector(".lpath").textContent === path));
    const pane = $("#lib-note");
    pane.innerHTML = "";
    try {
      const note = await api("/api/brain/note?path=" + encodeURIComponent(path));
      const body = el("div", { class: "note-body" });
      body.innerHTML = window.renderMarkdown(note.content.replace(/^---\n[\s\S]*?\n---\n/, ""));
      const head = el("div", { class: "note-head" }, el("span", { class: "npath", text: note.path }),
        el("button", { class: "btn", text: "Edit", onclick: () => editNote(note) }));
      pane.append(head, body);
    } catch (e) {
      pane.append(el("div", { class: "error-text pad", text: e.message }));
    }
  }

  function editNote(note) {
    const pane = $("#lib-note");
    pane.innerHTML = "";
    const area = el("textarea", { class: "note-edit" });
    area.value = note.content;
    const err = el("span", { class: "error-text" });
    const head = el("div", { class: "note-head" }, el("span", { class: "npath", text: note.path }), err,
      el("button", { class: "btn", text: "Cancel", onclick: () => openNote(note.path) }),
      el("button", { class: "btn btn-primary", text: "Save", onclick: async () => {
        try {
          await api("/api/brain/note", { method: "PUT", body: { path: note.path, content: area.value } });
          await loadLibrary(); openNote(note.path);
        } catch (e) { err.textContent = "Not saved: " + e.message; }
      } }));
    pane.append(head, area);
    area.focus();
  }

  async function newNote() {
    const title = prompt("Title for the new note:");
    if (!title) return;
    const folder = prompt("Folder (00_Inbox, 01_Projects/<name>, 02_Areas/<area>, 03_Resources/<topic>):", "00_Inbox");
    if (folder === null) return;
    const res = await api("/api/brain/remember", { method: "POST", body: { text: "(write here)", title, folder } });
    await loadLibrary();
    const note = await api("/api/brain/note?path=" + encodeURIComponent(res.path));
    editNote(note);
  }

  // ------------------------------------------------------------------ projects
  const STATUS_TEXT = { planning: "Planning...", awaiting_approval: "Plan ready for review", running: "Running",
    paused: "Paused", needs_review: "Needs review", done: "Done", cancelled: "Cancelled", failed: "Failed",
    clarifying: "Has questions for you", waiting: "Waiting for you" };
  // A campaign's engine waits for the campaign, not for you (unless a spec question is open: see projects.py)
  const projectStatusText = (p) => p.status === "waiting" && p.campaign_id && p.purpose === "build" && !(p.error || "").startsWith("Waiting on spec")
    ? "Waiting for the campaign" : (STATUS_TEXT[p.status] || p.status);
  const KIND_TEXT = { research: "research", prototype: "prototype", decision: "decision", build: "build", task: "for you" };
  const STEP_ICON = { pending: "○", running: "◐", done: "✓", failed: "✗" };
  const EDITABLE = ["awaiting_approval", "paused", "needs_review"];

  async function loadProjects() {
    const list = $("#proj-list");
    let items;
    try { state.risky = await api("/api/risky-operations"); } catch (_) { state.risky = []; }
    const archived = !!state.projArchived;
    try { items = await api("/api/projects" + (archived ? "?archived=1" : "")); } catch (e) {
      list.innerHTML = ""; list.append(el("div", { class: "error-text pad", text: e.message })); return;
    }
    $("#proj-archived").textContent = archived ? "Back to projects" : "Archived";
    list.innerHTML = "";
    if (archived) list.append(el("div", { class: "muted small-note pad-s", text: "Archived projects and investigations. Restore one to see it in the list again." }));
    if (!items.length) list.append(el("div", { class: "muted pad", text: archived ? "Nothing archived." : "No projects yet." }));
    if (state.projectId && !items.some(p => p.id === state.projectId)) {
      state.projectId = null;
      $("#proj-detail").innerHTML = '<div class="muted pad">Select a project, or create one with + Project.</div>';
    }
    let camps = [];
    if (!archived) { try { camps = await api("/api/campaigns"); } catch (_) { camps = []; } }
    if (state.campaignId && !camps.some(c => c.id === state.campaignId)) state.campaignId = null;
    for (const c of camps) {
      list.append(el("button", { class: "lib-item" + (c.id === state.campaignId ? " active" : ""), "data-cid": c.id, onclick: () => openCampaign(c.id) },
        el("span", { class: "kind-tag rebuild", text: "CAMPAIGN", title: "Rebuild campaign: many systems, one engine (SPEC §6i)" }),
        el("span", { text: c.name }),
        el("span", { class: "lpath" }, el("span", { class: "pstatus " + campaignClass(c.status), text: CAMPAIGN_STATUS[c.status] || c.status }),
          document.createTextNode(c.system_count ? `  ${c.done_count}/${c.system_count} systems` : ""))));
    }
    for (const p of items) {
      list.append(el("button", { class: "lib-item" + (p.id === state.projectId ? " active" : ""), onclick: () => openProject(p.id) },
        p.lane === "rea" ? el("span", { class: "kind-tag rea", text: "REA", title: "Reverse-engineering investigation (runs in its own lane)" })
          : p.purpose === "build" ? el("span", { class: "kind-tag rebuild", text: "BUILD", title: "Built from a rebuild spec" }) : null,
        el("span", { text: p.name }),
        el("span", { class: "lpath" }, el("span", { class: "pstatus " + p.status, text: projectStatusText(p) }),
          document.createTextNode(p.step_count ? `  ${p.done_count}/${p.step_count} steps` : ""))));
    }
    if (state.projectId) openProject(state.projectId, true);
    else if (state.campaignId) openCampaign(state.campaignId);
  }

  function stopProjectPolling() { clearTimeout(state.projectTimer); state.projectTimer = null; }

  async function openProject(id, quiet) {
    if (state.projectId !== id) state.planDirty = false;
    state.projectId = id;
    state.campaignId = null;
    stopProjectPolling();
    if (!quiet) document.querySelectorAll("#proj-list .lib-item").forEach(b => b.classList.remove("active"));
    let p;
    try { p = await api(`/api/projects/${id}`); } catch (e) {
      $("#proj-detail").innerHTML = ""; $("#proj-detail").append(el("div", { class: "error-text pad", text: e.message })); return;
    }
    if (state.planDirty && EDITABLE.includes(p.status)) return;     // don't overwrite unsaved edits
    if (p.purpose === "build" && EDITABLE.includes(p.status)) {     // its own checklist: Python for this project only, no REA
      try { p.risky = await api(`/api/projects/${id}/risky-operations`); } catch (_) { p.risky = null; }
    }
    renderProject(p);
    if (["planning", "running"].includes(p.status) && state.view === "projects") {
      state.projectTimer = setTimeout(async () => { await loadProjects(); }, 2000);
    }
  }

  async function projectAction(p, action) {
    try {
      if (action === "approve" && state.planDirty) await savePlan(p, true);
      let body;
      if (action === "approve" || action === "resume") {
        const boxes = document.querySelectorAll("#proj-detail .perm-box input[type=checkbox]");
        if (boxes.length) body = { allowed_tools: [...boxes].filter(b => b.checked).map(b => b.value) };
      }
      await api(`/api/projects/${p.id}/${action}`, { method: "POST", body });
      state.planDirty = false;
      await loadProjects();
      if (action === "archive" || action === "unarchive") loadConversations();
    } catch (e) { alert(e.message); }
  }

  async function deleteProject(p) {
    const kind = p.lane === "rea" ? "investigation" : "project";
    const lines = [`Its ${p.steps.length} step${p.steps.length === 1 ? "" : "s"}, its chat and its run history will be deleted from ALIAS. This can't be undone.`];
    if (p.files.length) lines.push(`Its folder with ${p.files.length} file${p.files.length === 1 ? "" : "s"} goes to the Recycle Bin.`);
    lines.push("Notes it saved to the Library stay" + (p.target ? ", and so does the target." : "."));
    lines.push("To hide it but keep everything, use Archive instead.");
    const ok = await confirmDialog({ title: `Delete the ${kind} "${p.name}"?`, lines, confirm: `Delete ${kind}`, danger: true,
      alt: p.archived_at ? null : { label: "Archive instead", run: () => projectAction(p, "archive") } });
    if (!ok) return;
    try {
      await api(`/api/projects/${p.id}`, { method: "DELETE" });
      state.projectId = null;
      $("#proj-detail").innerHTML = '<div class="muted pad">Deleted. Select a project, or create one with + Project.</div>';
      if (p.conversation_id === state.currentId) newChat(true);
      await loadProjects();
      loadConversations();
    } catch (e) { alert("Not deleted: " + e.message); }
  }

  function renderProject(p) {
    const pane = $("#proj-detail");
    pane.innerHTML = "";
    const wrap = el("div", { class: "project" });
    const actions = el("div", { class: "proj-actions" });
    const btn = (label, action, primary) => actions.append(el("button", {
      class: "btn" + (primary ? " btn-primary" : ""), text: label, onclick: () => projectAction(p, action) }));
    if (p.status === "awaiting_approval") { btn("Approve and run", "approve", true); btn("Re-plan", "replan"); }
    if (p.status === "running" || p.status === "planning") btn("Pause", "pause");
    if (p.status === "paused" || p.status === "needs_review") { btn("Resume", "resume", true); btn("Re-plan", "replan"); }
    if (p.status === "failed") btn("Re-plan", "replan", true);
    if (p.status === "waiting") btn("Re-plan", "replan");
    if (!["done", "cancelled", "failed"].includes(p.status)) btn("Cancel", "cancel");
    actions.append(el("button", { class: "btn", text: "Open chat", onclick: () => { showView("chat"); openConversation(p.conversation_id); } }));
    actions.append(el("button", { class: "btn", text: "Show on map", onclick: () => { state.mapFocus = "project:" + p.id; showView("map"); } }));
    const busy = ["planning", "running"].includes(p.status);
    const stopFirst = "Pause or cancel it first.";
    actions.append(el("button", { class: "btn", text: p.archived_at ? "Restore" : "Archive", disabled: busy && !p.archived_at ? "" : null,
      title: busy ? stopFirst : p.archived_at ? "Show it in the list again" : "Hide it from the list and the sidebar. Nothing is deleted.",
      onclick: () => projectAction(p, p.archived_at ? "unarchive" : "archive") }));
    actions.append(el("button", { class: "btn btn-danger", text: "Delete...", disabled: busy ? "" : null,
      title: busy ? stopFirst : "Delete this project, its steps and its chat", onclick: () => deleteProject(p) }));

    wrap.append(el("div", { class: "proj-head" }, el("h2", { text: p.name }),
      el("span", { class: "pstatus " + p.status, text: projectStatusText(p) })), actions);
    if (!p.worker.alive && ["planning", "running"].includes(p.status)) {
      wrap.append(el("div", { class: "error-box", text: "The background worker is not running, so this project won't advance. Restart ALIAS; see logs/worker_latest.log." }));
    }
    const goal = el("div", { class: "proj-goal" });
    goal.innerHTML = window.renderMarkdown(p.goal);
    if (p.target) {
      wrap.append(el("div", { class: "info-box rea-target-line" }, el("span", { class: "kind-tag rea", text: "REA" }),
        el("strong", { text: p.target.name }), el("span", { class: "muted", text: "  " + p.target.path })));
    }
    if (p.source && p.purpose === "gap") {
      wrap.append(el("div", { class: "info-box" }, el("span", { class: "kind-tag rebuild", text: "QUESTION" }),
        document.createTextNode(" Answers a build's question about the rebuild spec of "),
        el("a", { href: "#", text: p.source.name, onclick: (e) => { e.preventDefault(); openProject(p.source.id); } }),
        document.createTextNode(". Its ADDENDUM.md is added to that SPEC.md when it passes the check.")));
    } else if (p.campaign_id && p.purpose === "build") {
      wrap.append(el("div", { class: "info-box" }, el("span", { class: "kind-tag rebuild", text: "ENGINE" }),
        document.createTextNode(" The engine of a rebuild campaign: one system per step, each written only from its spec (spec/<system>/SPEC.md)." +
          (p.source ? " Building now from the spec of " : "")),
        p.source ? el("a", { href: "#", text: p.source.name, onclick: (e) => { e.preventDefault(); openProject(p.source.id); } }) : null,
        document.createTextNode(p.source ? "." : "")));
    } else if (p.source) {
      wrap.append(el("div", { class: "info-box" }, el("span", { class: "kind-tag rebuild", text: "BUILD" }),
        document.createTextNode(" Built from the rebuild spec of "),
        el("a", { href: "#", text: p.source.name, onclick: (e) => { e.preventDefault(); openProject(p.source.id); } }),
        document.createTextNode(". This project sees only spec/SPEC.md.")));
    }
    wrap.append(goal);
    if (p.spec && p.spec.applies) wrap.append(specBox(p));
    if (p.gaps && p.gaps.length) wrap.append(gapsBox(p));
    if (p.error) wrap.append(el("div", { class: "error-box", text: p.error }));
    if (p.status === "planning") wrap.append(el("div", { class: "muted", text: "ALIAS is drafting a plan. This takes a moment with a local model." }));
    if (p.status === "clarifying") wrap.append(questionsBox(p));
    const openGaps = (p.gaps || []).filter(g => g.build && g.build.id === p.id && ["open", "asking"].includes(g.status));
    const engine = p.campaign_id && p.purpose === "build";
    if (p.status === "waiting" && !openGaps.length) wrap.append(el("div", { class: "info-box", text: engine
      ? "This is the engine of a rebuild campaign: it waits here until the campaign adds the next system (or the final assembly)."
      : "Only steps for you are left right now. Do them, then press Mark done; the plan continues from there." }));
    if (p.decisions && p.decisions.length) wrap.append(decisionsBox(p));

    if (EDITABLE.includes(p.status) && p.steps.length) {
      wrap.append(planEditor(p));
      const perms = permissionBox(p);
      if (perms) wrap.append(perms);
    } else if (p.steps.length) wrap.append(stepList(p));

    if (p.files.length) {
      wrap.append(el("h3", { text: `Files (${p.files.length})` }));
      wrap.append(artifactCards(p.files));
    }
    pane.append(wrap);
  }

  // Steps run unattended, so risky operations must be allowed up front (alias/approvals.py PlanApprover).
  function permissionBox(p) {
    const risky = p.risky || state.risky || [];
    if (!risky.length) return null;
    const allowed = JSON.parse(p.allowed_tools || "[]");     // investigations start with rea_run ticked (projects.create)
    const box = el("div", { class: "perm-box" },
      el("h3", { text: "Allowed while unattended" }),
      el("p", { class: "muted", text: "Steps run without you watching. Tick what they may use; anything else is refused and the step must manage without it." }));
    for (const op of risky) {
      const cb = el("input", { type: "checkbox", value: op.name });
      cb.checked = allowed.includes(op.name);
      box.append(el("label", { class: "perm" }, cb,
        document.createTextNode(` ${op.name} (${op.module}: ${op.risk === "exec" ? "runs code on this PC" : "uses the internet"})`)));
      if (op.note) box.append(el("div", { class: "muted small-note", text: op.note }));
      if (op.warning) box.append(el("div", { class: "warn-text small-note", text: "⚠ " + op.warning }));
    }
    return box;
  }

  // A rebuild investigation's SPEC.md: whether it passed the spec check, and "Build from this" (SPEC §6h).
  function specBox(p) {
    const s = p.spec;
    const box = el("div", { class: "spec-box" });
    if (s.ready) {
      box.append(el("h3", { text: "Rebuild spec ✓" }),
        el("p", { class: "muted", text: "SPEC.md passed the spec check: cited data layouts, real examples, no decompiled code." }),
        el("button", { class: "btn btn-primary", text: "Build from this...", onclick: () => openBuildDialog(p) }));
    } else if (s.exists && s.ok) {
      box.append(el("h3", { text: "Rebuild spec ✓" }), el("p", { class: "muted", text: "SPEC.md passes the spec check. Build from this becomes available when the investigation is done." }));
    } else if (s.exists) {
      box.append(el("h3", { text: "Rebuild spec: not passing yet" }));
      const ul = el("ul");
      for (const problem of s.problems) ul.append(el("li", { text: problem }));
      box.append(ul);
    } else {
      box.append(el("h3", { text: "Rebuild spec" }), el("p", { class: "muted", text: "SPEC.md is written by the step \"Write the rebuild spec\", before the report." }));
    }
    if (p.builds && p.builds.length) {
      box.append(el("p", { class: "muted", text: "Built from this:" }));
      for (const b of p.builds) {
        box.append(el("div", {}, el("a", { href: "#", text: b.name, onclick: (e) => { e.preventDefault(); openProject(b.id); } }),
          el("span", { class: "pstatus " + b.status, text: "  " + (STATUS_TEXT[b.status] || b.status) })));
      }
    }
    return box;
  }

  // Spec questions (SPEC §6h.4): a build asks instead of guessing; "Ask REA" answers it from the original program.
  const GAP_TEXT = { open: "open", asking: "REA is looking", answered: "answered", not_found: "REA couldn't find it", dismissed: "dismissed" };
  function gapsBox(p) {
    const box = el("div", { class: "spec-box gaps-box" });
    const own = p.purpose === "build";
    box.append(el("h3", { text: own ? "Questions about the spec" : p.purpose === "gap" ? "The question" : "Questions builds asked about this spec" }));
    if (own) box.append(el("p", { class: "muted", text: "The build asks when its spec doesn't say something, and its step waits. Ask REA answers from the original program and adds the answer to the spec; Dismiss lets it go on with a marked placeholder." }));
    for (const g of p.gaps) {
      const row = el("div", { class: "gap" },
        el("div", {}, el("strong", { text: `${g.n}. ` }), document.createTextNode(g.question),
          el("span", { class: "pstatus " + (g.status === "answered" ? "done" : ["open", "asking"].includes(g.status) ? "waiting" : "cancelled"),
            text: "  " + (GAP_TEXT[g.status] || g.status) })));
      if (g.needed_for) row.append(el("div", { class: "muted", text: "For: " + g.needed_for }));
      if (!own && g.build) row.append(el("div", { class: "muted" }, document.createTextNode("Asked by "),
        el("a", { href: "#", text: g.build.name, onclick: (e) => { e.preventDefault(); openProject(g.build.id); } })));
      if (g.gap_project && p.purpose !== "gap") row.append(el("div", { class: "muted" }, document.createTextNode("REA: "),
        el("a", { href: "#", text: g.gap_project.name, onclick: (e) => { e.preventDefault(); openProject(g.gap_project.id); } }),
        el("span", { text: "  (" + (STATUS_TEXT[g.gap_project.status] || g.gap_project.status) + ")" })));
      if (g.error) row.append(el("div", { class: "error-text", text: g.error }));
      if (own && (g.can_ask || g.can_dismiss)) row.append(gapButtons(p.id, g.n, g));
      box.append(row);
    }
    return box;
  }

  function gapButtons(pid, n, g) {
    const err = el("span", { class: "error-text" });
    const act = async (what, b) => {
      b.disabled = true;
      try {
        await api(`/api/projects/${pid}/gaps/${n}/${what}`, { method: "POST" });
        bar.querySelectorAll("button").forEach((x) => { x.disabled = true; });
        if (state.view === "projects") await loadProjects();
        err.textContent = what === "ask" ? "Asked REA: see its investigation on the Projects page." : "Dismissed.";
        err.className = "muted";
      } catch (e) { err.textContent = e.message; b.disabled = false; }
    };
    const bar = el("div", { class: "proj-actions" });
    if (!g || g.can_ask) { const b = el("button", { class: "btn btn-primary", text: "Ask REA", title: "A small REA investigation answers this from the original program" }); b.onclick = () => act("ask", b); bar.append(b); }
    if (!g || g.can_dismiss) { const b = el("button", { class: "btn", text: "Dismiss", title: "Go on without it: a marked placeholder, noted in GAPS.md" }); b.onclick = () => act("dismiss", b); bar.append(b); }
    bar.append(err);
    return bar;
  }

  // ------------------------------------------------------------------ rebuild campaigns (SPEC §6i)
  const CAMPAIGN_STATUS = { surveying: "Surveying", awaiting_approval: "List ready for review", running: "Running",
    paused: "Paused", needs_review: "Needs review", done: "Done", cancelled: "Cancelled" };
  const STAGE_TEXT = { proposed: "proposed", waiting: "waiting", investigating: "investigating", spec_ready: "spec ready",
    building: "building", done: "built", failed: "stopped", skipped: "skipped" };
  const STAGE_CLASS = { investigating: "running", building: "running", spec_ready: "awaiting_approval", done: "done",
    failed: "needs_review", skipped: "cancelled", waiting: "paused", proposed: "paused" };
  const campaignClass = (s) => s === "surveying" ? "running" : s;

  async function openCampaign(id) {
    if (state.campaignId !== id) state.campaignDraft = null;
    state.campaignId = id;
    state.projectId = null;
    stopProjectPolling();
    document.querySelectorAll("#proj-list .lib-item").forEach(b => b.classList.toggle("active", b.dataset.cid === id));
    let c;
    try { c = await api(`/api/campaigns/${id}`); } catch (e) {
      $("#proj-detail").innerHTML = ""; $("#proj-detail").append(el("div", { class: "error-text pad", text: e.message })); return;
    }
    if (state.campaignDraft && c.status === "awaiting_approval") return;      // don't overwrite the list being edited
    renderCampaign(c);
    if (["surveying", "running", "needs_review"].includes(c.status) && state.view === "projects") {
      state.projectTimer = setTimeout(async () => { await loadProjects(); }, 4000);
    }
  }

  async function campaignAction(c, action, body) {
    try {
      await api(`/api/campaigns/${c.id}/${action}`, { method: "POST", body });
      state.campaignDraft = null;
      await loadProjects();
    } catch (e) { alert(e.message); }
  }

  function renderCampaign(c) {
    const pane = $("#proj-detail");
    pane.innerHTML = "";
    const wrap = el("div", { class: "project campaign" });
    const actions = el("div", { class: "proj-actions" });
    const btn = (label, onclick, primary, title) => actions.append(el("button", { class: "btn" + (primary ? " btn-primary" : ""), text: label, title: title || "", onclick }));
    if (["surveying", "running", "needs_review"].includes(c.status)) btn("Pause", () => campaignAction(c, "pause"), false, "Pause the campaign and its running stages");
    if (["paused", "needs_review"].includes(c.status)) btn("Resume", () => campaignAction(c, "resume"), true);
    if (!["done", "cancelled"].includes(c.status)) btn("Cancel", async () => {
      const ok = await confirmDialog({ title: `Cancel the campaign "${c.name}"?`, confirm: "Cancel campaign", danger: true,
        lines: ["Its running investigations and the engine stop. Nothing is deleted: the specs, the engine and their files stay."] });
      if (ok) campaignAction(c, "cancel");
    });
    if (c.survey) btn("Open survey", () => openProject(c.survey.id));
    if (c.engine) btn("Open engine", () => openProject(c.engine.id));
    actions.append(el("button", { class: "btn", text: "Show on map", onclick: () => { state.mapFocus = "campaign:" + c.id; showView("map"); } }));
    wrap.append(el("div", { class: "proj-head" }, el("h2", { text: c.name }),
      el("span", { class: "pstatus " + campaignClass(c.status), text: CAMPAIGN_STATUS[c.status] || c.status })), actions);
    if (c.worker && !c.worker.alive && ["surveying", "running"].includes(c.status)) {
      wrap.append(el("div", { class: "error-box", text: "The background worker is not running, so this campaign won't advance. Restart ALIAS; see logs/worker_latest.log." }));
    }
    if (c.target) wrap.append(el("div", { class: "info-box rea-target-line" }, el("span", { class: "kind-tag rea", text: "REA" }),
      el("strong", { text: c.target.name }), el("span", { class: "muted", text: "  " + c.target.path })));
    wrap.append(el("div", { class: "proj-goal", text: "Goal: " + c.goal + (c.leave_out ? `  (leaving out: ${c.leave_out})` : "") }));
    if (c.error) wrap.append(el("div", { class: "error-box", text: c.error }));
    const est = c.estimate || {};
    if (c.approved_at) wrap.append(el("div", { class: "muted", text: `${est.spent_hours} h so far, about ${est.left_hours} h left` +
      (est.measured ? " (from the stages done so far)." : " (first guess: 3 h per investigation, 1.5 h per build; the lanes overlap).") }));
    if (c.status === "surveying") wrap.append(el("div", { class: "info-box", text: "The survey investigation is mapping the program's systems (main loop, subsystems, what needs what). It runs on the REA lane; when its SYSTEMS.md passes the check, the list appears here for you to edit and approve." }));
    if (c.status === "awaiting_approval") wrap.append(systemsEditor(c));
    else if (c.systems.length) wrap.append(pipeline(c));
    pane.append(wrap);
  }

  function systemsEditor(c) {
    if (!state.campaignDraft) state.campaignDraft = c.systems.map(s => ({ name: s.name, scope: s.scope, size: s.size,
      depends_on: s.depends_on.map(d => (c.systems.find(x => x.slug === d) || { name: d }).name) }));
    const draft = state.campaignDraft;
    const box = el("div", { class: "perm-box campaign-editor" }, el("h3", { text: "Systems to rebuild, in order" }),
      el("p", { class: "muted", text: "The survey's proposal. Reorder, merge, split, drop or add systems (at most 12). A system must come after the ones it needs. Each one is investigated, then built into the engine, in this order." }));
    const err = el("span", { class: "error-text" });
    const redraw = () => renderCampaign(c);
    draft.forEach((s, i) => {
      const name = el("input", { type: "text", value: s.name, maxlength: "60", placeholder: "name", class: "name" });
      name.oninput = () => { s.name = name.value; };
      const scope = el("input", { type: "text", value: s.scope, maxlength: "300", placeholder: "what it covers", class: "grow" });
      scope.oninput = () => { s.scope = scope.value; };
      const needs = el("input", { type: "text", value: s.depends_on.join(", "), placeholder: "needs: names of earlier systems, comma-separated", class: "needs", title: "Systems it needs (they must come earlier in the list)" });
      needs.oninput = () => { s.depends_on = needs.value.split(",").map(x => x.trim()).filter(Boolean); };
      const size = el("select", {}, ...["small", "medium", "large"].map(z => el("option", { value: z, text: z })));
      size.value = s.size || "medium";
      size.onchange = () => { s.size = size.value; };
      const move = (d) => { const j = i + d; if (j < 0 || j >= draft.length) return; [draft[i], draft[j]] = [draft[j], draft[i]]; redraw(); };
      box.append(el("div", { class: "sys-row" }, el("span", { class: "muted", text: `${i + 1}.` }), name, scope, needs, size,
        el("button", { class: "tool-btn", text: "↑", title: "Earlier", onclick: () => move(-1) }),
        el("button", { class: "tool-btn", text: "↓", title: "Later", onclick: () => move(1) }),
        el("button", { class: "tool-btn", text: "✕", title: "Drop it", onclick: () => { draft.splice(i, 1); redraw(); } })));
    });
    box.append(el("button", { class: "btn", text: "+ Add system", disabled: draft.length >= 12 ? "" : null,
      onclick: () => { draft.push({ name: "", scope: "", size: "medium", depends_on: [] }); redraw(); } }));
    const mode = el("select", {}, el("option", { value: "review", text: "Review each spec: a finished spec waits for your OK before its build" }),
      el("option", { value: "unattended", text: "Unattended: specs that pass their check go straight on to their build" }));
    const rea = el("input", { type: "checkbox" }); rea.checked = true;
    const py = el("input", { type: "checkbox" });
    box.append(el("h3", { text: "How involved to be" }), mode,
      el("h3", { text: "Allowed while unattended (this campaign only)" }),
      el("label", { class: "perm" }, rea, document.createTextNode(" rea_run: the investigations' REA commands (static analysis, nothing is run)")),
      el("label", { class: "perm" }, py, document.createTextNode(" run_python: run the engine's tests after each system, and check the app starts")),
      el("div", { class: "warn-text small-note", text: "⚠ run_python runs AI-written Python with your Windows user permissions. This is NOT a sandbox. Without it the engine is still written, but ALIAS never claims its tests pass." }));
    const save = async () => {
      await api(`/api/campaigns/${c.id}/systems`, { method: "PUT", body: { systems: draft.map(s => ({ name: s.name.trim(), scope: s.scope.trim(), size: s.size, depends_on: s.depends_on })) } });
    };
    box.append(el("div", { class: "proj-actions" },
      el("button", { class: "btn", text: "Save list", onclick: async () => {
        try { await save(); state.campaignDraft = null; err.className = "muted"; err.textContent = "Saved."; await openCampaign(c.id); }
        catch (e) { err.className = "error-text"; err.textContent = e.message; } } }),
      el("button", { class: "btn btn-primary", text: "Approve and start", onclick: async () => {
        try {
          await save();
          const tools = ["rea_run", "run_python"].filter((t, k) => [rea, py][k].checked);
          await api(`/api/campaigns/${c.id}/approve`, { method: "POST", body: { mode: mode.value, allowed_tools: tools } });
          state.campaignDraft = null;
          await loadProjects();
        } catch (e) { err.className = "error-text"; err.textContent = e.message; } } }), err));
    return box;
  }

  function pipeline(c) {
    const box = el("div", { class: "pipeline" }, el("h3", { text: `Systems (${c.mode === "unattended" ? "unattended" : "you review each spec"})` }));
    const names = Object.fromEntries(c.systems.map(s => [s.slug, s.name]));
    const live = ["running", "needs_review", "paused"].includes(c.status);
    for (const s of c.systems) {
      const row = el("div", { class: "pipe-row" });
      row.append(el("div", { class: "pipe-head" }, el("strong", { text: `${s.idx + 1}. ${s.name}` }),
        el("span", { class: "pstatus " + (STAGE_CLASS[s.stage] || ""), text: STAGE_TEXT[s.stage] || s.stage }),
        el("span", { class: "muted", text: `  ${s.size}` + (s.depends_on.length ? ` · needs ${s.depends_on.map(d => names[d] || d).join(", ")}` : "") })));
      if (s.scope) row.append(el("div", { class: "muted", text: s.scope }));
      const stages = el("div", { class: "pipe-stages" });
      if (s.investigation) stages.append(el("span", {}, document.createTextNode("Investigation: "),
        el("a", { href: "#", text: STATUS_TEXT[s.investigation.status] || s.investigation.status, onclick: (e) => { e.preventDefault(); openProject(s.investigation.id); } })));
      if (s.build) stages.append(el("span", {}, document.createTextNode("  Build: "),
        el("a", { href: "#", text: (STEP_ICON[s.build.status] || "") + " " + s.build.status + (s.build.attempts ? ` (attempt ${s.build.attempts})` : ""),
          onclick: (e) => { e.preventDefault(); openProject(c.engine_project_id); } })));
      if (stages.childNodes.length) row.append(stages);
      if (s.error && s.stage !== "done") row.append(el("div", { class: s.stage === "skipped" ? "muted" : "error-text", text: s.error }));
      const acts = el("div", { class: "proj-actions" });
      if (s.stage === "spec_ready" && c.mode === "review" && !s.spec_approved && live) {
        acts.append(el("button", { class: "btn btn-primary", text: "Spec looks good: build it", title: "Read its SPEC.md on the investigation first",
          onclick: () => campaignAction(c, `systems/${s.idx}/approve-spec`) }));
      } else if (s.stage === "spec_ready" && s.spec_approved) acts.append(el("span", { class: "muted", text: s.idx === 0 || c.systems.filter(x => x.idx < s.idx && x.stage !== "skipped").every(x => x.stage === "done")
        ? "Spec approved: its build starts as soon as the engine is free." : "Spec approved: it is built after the systems before it." }));
      if (live && !["done", "skipped"].includes(s.stage)) acts.append(el("button", { class: "btn", text: "Skip", onclick: async () => {
        const deps = s.dependents.filter(n => { const x = c.systems.find(y => y.name === n); return x && x.stage !== "skipped"; });
        const ok = await confirmDialog({ title: `Skip "${s.name}"?`, confirm: deps.length ? "Skip them all" : "Skip it",
          lines: deps.length ? [`These need it and are skipped too: ${deps.join(", ")}.`, "Its unfinished work is moved aside (skipped/ in the engine) so it can't break later tests."]
            : ["Its unfinished work is moved aside (skipped/ in the engine) so it can't break later tests."] });
        if (ok) campaignAction(c, `systems/${s.idx}/skip`, { cascade: deps.length > 0 });
      } }));
      if (acts.childNodes.length) row.append(acts);
      box.append(row);
    }
    return box;
  }

  function openBuildDialog(p) {
    const f = $("#build-form");
    f.reset();
    f.dataset.source = p.id;
    $("#build-error").textContent = "";
    $("#build-source").textContent = `From: ${p.name}`;
    f.elements.systems.value = p.systems || "";
    f.elements.what.value = p.systems ? `An editor for my own game's ${p.systems}, saving to its own JSON format` : "";
    $("#build-dialog").showModal();
  }

  async function createBuild(ev) {
    ev.preventDefault();
    const f = $("#build-form");
    const what = f.elements.what.value.trim();
    if (what.length < 3) { $("#build-error").textContent = "Say what to build."; return; }
    $("#build-create").disabled = true;
    try {
      const p = await api(`/api/projects/${f.dataset.source}/build`, { method: "POST", body: {
        what, app_type: f.elements.app_type.value, systems: f.elements.systems.value.trim() } });
      $("#build-dialog").close();
      await loadProjects();
      openProject(p.id);
    } catch (e) { $("#build-error").textContent = e.message; }
    finally { $("#build-create").disabled = false; }
  }

  // The planner's questions (status 'clarifying'). Answers can also be typed in the project chat.
  function questionsBox(p) {
    const q = p.questions || { asked: [] };
    const box = el("div", { class: "questions-box" }, el("h3", { text: "Before planning, ALIAS asks:" }));
    const ol = el("ol");
    for (const text of q.asked || []) ol.append(el("li", { text }));
    box.append(ol);
    const area = el("textarea", { rows: "4", placeholder: "Your answers (one message is fine). You can also answer in the project chat." });
    const err = el("span", { class: "error-text" });
    const send = async (text) => {
      try { await api(`/api/projects/${p.id}/answer`, { method: "POST", body: { text } }); await loadProjects(); }
      catch (e) { err.textContent = e.message; }
    };
    box.append(area, el("div", { class: "proj-actions" },
      el("button", { class: "btn btn-primary", text: "Send answers", onclick: () => {
        if (!area.value.trim()) { err.textContent = "Write an answer, or use Plan without answers."; return; }
        send(area.value.trim()); } }),
      el("button", { class: "btn", text: "Plan without answers", onclick: () => send("") }), err));
    return box;
  }

  function decisionsBox(p) {
    const box = el("details", { class: "decisions-box" });
    box.open = p.status !== "done";
    box.append(el("summary", { text: `Decisions so far (${p.decisions.length})` }));
    const ul = el("ul");
    for (const d of p.decisions) {
      ul.append(el("li", {}, el("strong", { text: `${d.step}. ${d.title}` }),
        el("span", { class: "kind-tag " + d.kind, text: KIND_TEXT[d.kind] || d.kind }),
        el("div", { class: "muted", text: d.outcome })));
    }
    box.append(ul);
    return box;
  }

  async function markTaskDone(p, s) {
    const note = prompt(`Mark "${s.title}" done. Add a note for the next steps (optional):`, "");
    if (note === null) return;
    try { await api(`/api/projects/${p.id}/steps/${s.id}/done`, { method: "POST", body: { note } }); await loadProjects(); }
    catch (e) { alert(e.message); }
  }

  function stepTags(s) {
    const tags = el("span", { class: "step-tags" }, el("span", { class: "kind-tag " + s.kind, text: KIND_TEXT[s.kind] || s.kind }));
    if (s.blocked_by && s.blocked_by.length) {
      tags.append(el("span", { class: "muted", text: " after " + s.blocked_by.map(b => b + 1).join(", ") }));
    }
    return tags;
  }

  function stepList(p) {
    const box = el("div", { class: "steps" });
    const finished = new Set(p.steps.filter(s => s.status === "done").map(s => s.idx));
    for (const s of p.steps) {
      const row = el("div", { class: "step " + s.status + (s.kind === "task" ? " task" : "") });
      const ready = (s.blocked_by || []).every(b => finished.has(b));
      const doneBtn = s.kind === "task" && s.status === "pending" && ready && ["running", "waiting"].includes(p.status)
        ? el("button", { class: "btn small btn-primary", text: "Mark done", onclick: () => markTaskDone(p, s) }) : null;
      row.append(el("div", { class: "step-head" }, el("span", { class: "sicon", text: STEP_ICON[s.status] || "○" }),
        el("strong", { text: `${s.idx + 1}. ${s.title}` }), stepTags(s),
        s.attempts ? el("span", { class: "muted", text: `  attempt ${s.attempts + (s.status === "running" ? 1 : 0)}` }) : null,
        doneBtn));
      if (s.kind === "task" && s.status === "pending") {
        row.append(el("div", { class: "step-summary muted", text: s.instructions }));
      }
      if (s.status === "running" && p.live_events.length) {
        const ev = el("div", { class: "live-events" });
        for (const e of p.live_events.slice(-6)) {
          const d = e.data;
          ev.append(el("div", { text: e.kind === "tool_call" ? `→ ${d.name}` : `${d.ok ? "✓" : "✗"} ${d.name} ${d.ok ? "" : (d.error && d.error.message || "").slice(0, 120)}` }));
        }
        row.append(ev);
      }
      if (s.summary) {
        const sum = el("div", { class: "step-summary" });
        sum.innerHTML = window.renderMarkdown(s.summary);
        row.append(sum);
      }
      if (s.error && s.status !== "done") row.append(el("div", { class: "error-text", text: s.error }));
      box.append(row);
    }
    return box;
  }

  function planEditor(p) {
    const box = el("div", { class: "steps editing" });
    box.append(el("p", { class: "muted", text: "Edit the plan if you like. Outputs are files the step must produce; ALIAS checks them before marking the step done. \"After\" lists earlier step numbers that must finish first; steps for you wait until you mark them done." }));
    const rows = el("div");
    const done = p.steps.filter(s => s.status === "done");
    for (const s of done) rows.append(el("div", { class: "step done" }, el("div", { class: "step-head" },
      el("span", { class: "sicon", text: "✓" }), el("strong", { text: `${s.idx + 1}. ${s.title}` }), stepTags(s))));
    const renumber = () => rows.querySelectorAll(".step-edit").forEach((r, i) => {
      r.querySelector(".se-num").textContent = `${done.length + i + 1}.`;
    });
    const dirty = () => { state.planDirty = true; };
    const addRow = (s) => {
      const r = el("div", { class: "step-edit" + (s.status === "failed" ? " failed" : "") });
      const title = el("input", { type: "text", class: "se-title", placeholder: "Step title" }); title.value = s.title || "";
      const kind = el("select", { class: "se-kind", title: "What kind of step" });
      for (const k of ["build", "research", "prototype", "decision", "task"]) {
        const o = el("option", { value: k, text: KIND_TEXT[k] }); if ((s.kind || "build") === k) o.selected = true; kind.append(o);
      }
      const instr = el("textarea", { class: "se-instr", rows: "3", placeholder: "What to do in this step" }); instr.value = s.instructions || "";
      const outs = el("input", { type: "text", class: "se-outs", placeholder: "Output files, comma-separated (optional)" });
      outs.value = (s.outputs || []).join(", ");
      const after = el("input", { type: "text", class: "se-after", placeholder: "After steps (e.g. 1, 2)", title: "Earlier step numbers that must finish first" });
      after.value = (s.blocked_by || []).map(b => b + 1).join(", ");
      const del = el("button", { class: "btn", text: "Remove", onclick: () => { r.remove(); renumber(); dirty(); } });
      for (const f of [title, instr, outs, after]) f.addEventListener("input", dirty);
      kind.addEventListener("change", dirty);
      const foot = el("div", { class: "se-foot" }, outs, after, del);
      if (s.id && s.kind === "task") {
        foot.append(el("button", { class: "btn", text: "Mark done", onclick: () => {
          if (state.planDirty) { alert("Save the plan first."); return; } markTaskDone(p, s); } }));
      }
      r.append(el("div", { class: "se-head" }, el("span", { class: "se-num" }), title, kind), instr, foot);
      if (s.status === "failed") {
        r.append(el("div", { class: "error-text", text: `Failed ${s.attempts}x: ${s.error}` }));
      }
      rows.append(r);
      renumber();
    };
    for (const s of p.steps.filter(s => s.status !== "done")) addRow(s);
    box.append(rows);
    const err = el("span", { class: "error-text" });
    box.append(el("div", { class: "proj-actions" },
      el("button", { class: "btn", text: "+ Add step", onclick: () => { addRow({}); dirty(); } }),
      el("button", { class: "btn", text: "Save plan", onclick: async () => {
        try { await savePlan(p); err.textContent = ""; openProject(p.id); } catch (e) { err.textContent = e.message; } } }), err));
    return box;
  }

  async function savePlan(p, quiet) {
    const steps = [...document.querySelectorAll("#proj-detail .step-edit")].map(r => ({
      title: r.querySelector(".se-title").value.trim(),
      instructions: r.querySelector(".se-instr").value.trim(),
      outputs: r.querySelector(".se-outs").value.split(",").map(s => s.trim()).filter(Boolean),
      kind: r.querySelector(".se-kind").value,
      blocked_by: r.querySelector(".se-after").value.split(/[,\s]+/).map(s => s.trim()).filter(Boolean).map(Number),
    }));
    if (steps.some(s => s.blocked_by.some(n => !Number.isInteger(n)))) throw new Error("\"After\" takes step numbers, like 1, 2.");
    await api(`/api/projects/${p.id}/plan`, { method: "PUT", body: { steps } });
    state.planDirty = false;
    if (!quiet) await loadProjects();
  }

  async function createProject(ev) {
    ev.preventDefault();
    const f = $("#proj-form");
    const name = f.elements.name.value.trim(), goal = f.elements.goal.value.trim();
    if (!name || !goal) { $("#proj-error").textContent = "Give it a name and a goal."; return; }
    try {
      const p = await api("/api/projects", { method: "POST", body: { name, goal } });
      $("#proj-dialog").close();
      f.reset();
      state.projectId = p.id;
      showView("projects");
    } catch (e) { $("#proj-error").textContent = e.message; }
  }

  // ------------------------------------------------------------------ reverse engineering (REA lane, SPEC §6g)
  const ENGINE_TEXT = { ghidra: "Ghidra: native EXE/DLL, ROMs, firmware", jadx: "JADX: Android APKs" };

  function openProjectById(id) { state.projectId = id; state.campaignId = null; state.planDirty = false; showView("projects"); }
  function openCampaignById(id) { state.campaignId = id; state.projectId = null; state.campaignDraft = null; showView("projects"); }

  async function loadRea(refresh) {
    const page = $("#rea-page");
    let data;
    if (refresh) { page.innerHTML = ""; page.append(el("div", { class: "muted", text: "Asking REA to check itself and its engines..." })); }
    try { data = await api("/api/rea" + (refresh ? "?refresh=true" : "")); } catch (e) {
      page.innerHTML = ""; page.append(el("div", { class: "error-text", text: e.message })); return;
    }
    state.rea = data;
    const lane = data.lane || {};
    $("#rea-lane").textContent = lane.alive ? `REA lane: ${lane.state}${lane.detail ? " - " + lane.detail : ""}` : "REA lane not running";
    page.innerHTML = "";
    page.append(reaStatusCard(data.doctor), reaTargetsCard(data.targets), reaInvestigationsCard(data.investigations));
    clearTimeout(state.reaTimer);
    if (state.view === "rea" && data.investigations.some(p => ["planning", "running"].includes(p.status))) {
      state.reaTimer = setTimeout(() => loadRea(false), 3000);
    }
  }

  function reaStatusCard(d) {
    const card = el("div", { class: "card rea-card" });
    const ok = d.installed && d.ready;
    card.append(el("h3", {}, el("span", { class: "status-dot " + (ok ? "ok" : d.installed ? "warn" : "bad") }),
      document.createTextNode(` ${d.installed ? d.version : "REA is not available"}`),
      el("span", { class: "muted", text: d.installed ? "  static analysis: reads files, never runs them" : "" })));
    if (!d.installed) {
      card.append(el("div", { class: "error-box" }, document.createTextNode(d.version),
        el("div", { class: "hint", text: `Install it: scripts\\install_rea_engines.ps1 -Rea -Ghidra -Jadx (rea-agents ${d.pinned} into runtime\\rea, engines into runtime\\engines).` })));
      return card;
    }
    card.append(el("div", { class: "muted", text: "Built in: archives and folders, .NET assemblies, JavaScript/Electron apps, SQLite." }));
    const list = el("ul", { class: "engine-list" });
    for (const [id, label] of Object.entries(ENGINE_TEXT)) {
      const e = d.engines[id] || {};
      const li = el("li", {}, el("span", { class: "status-dot " + (e.available ? "ok" : "bad") }),
        document.createTextNode(` ${label}` + (e.available ? (e.version ? ` (${e.version})` : "") : " - not available")));
      if (!e.available) {
        li.append(el("div", { class: "hint muted", text: (e.detail || "") + " Fix: run scripts\\install_rea_engines.ps1" +
          (id === "ghidra" ? " -Ghidra" : " -Jadx") + (e.fix ? `, or: ${e.fix}` : ".") }));
      }
      list.append(li);
    }
    card.append(list);
    for (const p of d.problems || []) {
      card.append(el("div", { class: "error-box" }, document.createTextNode(`${p.name}: ${p.detail}`),
        p.fix ? el("div", { class: "hint", text: p.fix }) : null));
    }
    return card;
  }

  function reaTargetsCard(targets) {
    const card = el("div", { class: "card rea-card" }, el("h3", { text: `Targets (${targets.length})` }));
    if (!targets.length) {
      card.append(el("p", { class: "muted", text: "No targets yet. Add a program you own or are authorized to inspect with + Target; ALIAS can only look at targets you added." }));
      return card;
    }
    for (const t of targets) {
      const size = t.size ? fmtSize(t.size) : "";
      card.append(el("div", { class: "rea-target" },
        el("div", { class: "rt-main" },
          el("strong", { text: t.name }), el("span", { class: "kind-tag", text: t.kind }),
          el("div", { class: "lpath", text: t.path }),
          el("div", { class: "muted small-note", text: [size, t.sha256 ? "sha256 " + t.sha256.slice(0, 16) + "..." : "",
            `${t.investigations} investigation${t.investigations === 1 ? "" : "s"}`, "authorized: " + t.statement].filter(Boolean).join(" · ") })),
        el("div", { class: "rt-actions" },
          el("button", { class: "btn btn-primary small", text: "Investigate...", onclick: () => openInvestigation(t) }),
          el("button", { class: "btn small", text: "Remove", onclick: async () => {
            if (!confirm(`Remove ${t.name} from the targets? Its investigations stay, but ALIAS can no longer read it.`)) return;
            try { await api(`/api/rea/targets/${t.id}`, { method: "DELETE" }); loadRea(false); } catch (e) { alert(e.message); }
          } }))));
    }
    return card;
  }

  function reaInvestigationsCard(items) {
    const card = el("div", { class: "card rea-card" }, el("h3", { text: `Investigations (${items.length})` }));
    if (!items.length) card.append(el("p", { class: "muted", text: "None yet. Pick a target and press Investigate." }));
    for (const p of items) {
      card.append(el("button", { class: "lib-item", onclick: () => openProjectById(p.id) },
        el("span", { text: p.name }),
        el("span", { class: "lpath" }, el("span", { class: "pstatus " + p.status, text: projectStatusText(p) }),
          document.createTextNode(p.step_count ? `  ${p.done_count}/${p.step_count} steps` : ""))));
    }
    return card;
  }

  function hasPicker() { return !!(window.pywebview && window.pywebview.api && window.pywebview.api.pick_file); }

  function openTargetDialog() {
    const f = $("#target-form");
    f.reset();
    $("#target-error").textContent = "";
    $("#target-procs").classList.add("hidden");
    document.querySelectorAll("#target-dialog .app-only").forEach(b => b.classList.toggle("hidden", !hasPicker()));
    $("#target-dialog").showModal();
  }

  async function pickPath(kind) {
    try {
      const path = await (kind === "folder" ? window.pywebview.api.pick_folder() : window.pywebview.api.pick_file());
      if (path) $("#target-form").elements.path.value = path;
    } catch (e) { $("#target-error").textContent = String(e.message || e); }
  }

  async function showRunningPrograms() {
    const box = $("#target-procs");
    box.classList.remove("hidden");
    box.innerHTML = "";
    box.append(el("div", { class: "muted", text: "Listing running programs..." }));
    let procs;
    try { procs = await api("/api/rea/processes"); } catch (e) { box.innerHTML = ""; box.append(el("div", { class: "error-text", text: e.message })); return; }
    box.innerHTML = "";
    box.append(el("div", { class: "muted small-note", text: "Picking one fills in its program file on disk. Nothing is attached to the running process." }));
    for (const p of procs) {
      box.append(el("button", { type: "button", class: "lib-item", onclick: () => {
        $("#target-form").elements.path.value = p.path;
        $("#target-form").dataset.source = "process";
        box.classList.add("hidden");
      } }, el("span", { text: `${p.name}${p.pids.length > 1 ? `  (${p.pids.length} running)` : ""}` }), el("span", { class: "lpath", text: p.path })));
    }
    if (!procs.length) box.append(el("div", { class: "muted", text: "No programs found." }));
  }

  async function saveTarget(ev) {
    ev.preventDefault();
    const f = $("#target-form");
    const path = f.elements.path.value.trim();
    if (!path) { $("#target-error").textContent = "Give the program's full path, or browse to it."; return; }
    if (!f.elements.authorized.checked) { $("#target-error").textContent = "Only add programs you own or are authorized to inspect."; return; }
    const how = f.elements.how.value.trim();
    const statement = "I own this program or am authorized to inspect it." + (how ? " " + how : "");
    try {
      await api("/api/rea/targets", { method: "POST", body: { path, statement, source: f.dataset.source || "path" } });
      delete f.dataset.source;
      $("#target-dialog").close();
      loadRea(false);
    } catch (e) { $("#target-error").textContent = e.message; }
  }

  async function openInvestigation(t) {
    const f = $("#inv-form");
    f.reset();
    f.dataset.target = t.id;
    $("#inv-error").textContent = "";
    $("#inv-target").textContent = `Target: ${t.name} (${t.path})`;
    const purposeChanged = () => {
      const purpose = f.elements.purpose.value, rebuild = purpose === "rebuild", campaign = purpose === "campaign";
      $("#inv-systems-row").hidden = !(rebuild || campaign);
      $("#inv-systems-label").textContent = campaign ? "Leave out (optional)" : "Parts to rebuild";
      f.elements.systems.placeholder = campaign ? "e.g. music and link cable" : "e.g. maps and wild encounters";
      f.elements.workflow.closest("label").style.display = campaign ? "none" : "";     // a label's CSS display beats [hidden]
      $("#inv-create").textContent = campaign ? "Start the survey" : "Create and plan";
      f.elements.question.placeholder = campaign ? "What should it end in? e.g. My own monster-catching RPG engine"
        : rebuild ? "e.g. How are maps and wild-encounter areas stored and used, so I can build my own editor for them?"
        : "e.g. What does it check before starting Python, and what does it start?";
      $("#inv-note").textContent = campaign
        ? "A survey investigation maps the program's systems first (it starts right away). You then edit and approve the list; after that ALIAS investigates and builds one system at a time into one engine of your own, from specs only. It ships no content from the program."
        : rebuild
        ? "ALIAS drafts a plan first; nothing runs until you approve it. It ends in SPEC.md, a rebuild spec with cited data layouts and real examples (never decompiled code), and a report. Then use Build from this to have ALIAS write your own app from the spec."
        : "ALIAS drafts a plan first; nothing runs until you approve it. The result is a report where every finding cites REA evidence.";
    };
    f.elements.purpose.onchange = purposeChanged;
    purposeChanged();
    $("#inv-dialog").showModal();
    const select = f.elements.workflow;
    if (select.options.length <= 1) {
      try {
        for (const w of await api("/api/rea/workflows")) {
          if (w.id === "prepare_bounded_process_capture") continue;       // dynamic analysis is out of scope (§6g)
          select.append(el("option", { value: w.id, text: w.id.replace(/_/g, " "), title: w.description }));
        }
      } catch (_) { /* "ALIAS decides" still works */ }
    }
  }

  async function createInvestigation(ev) {
    ev.preventDefault();
    const f = $("#inv-form");
    const question = f.elements.question.value.trim();
    if (!question) { $("#inv-error").textContent = "Write the question the investigation should answer."; return; }
    const purpose = f.elements.purpose.value, systems = f.elements.systems.value.trim();
    if (purpose === "rebuild" && !systems) { $("#inv-error").textContent = "Name the parts to rebuild, e.g. maps and wild encounters."; return; }
    $("#inv-create").disabled = true;
    if (purpose === "campaign") {
      try {
        const c = await api("/api/campaigns", { method: "POST", body: {
          target_id: f.dataset.target, goal: question, name: f.elements.name.value.trim(), leave_out: systems } });
        $("#inv-dialog").close();
        openCampaignById(c.id);
      } catch (e) { $("#inv-error").textContent = e.message; }
      finally { $("#inv-create").disabled = false; }
      return;
    }
    try {
      const p = await api("/api/rea/investigations", { method: "POST", body: {
        target_id: f.dataset.target, question, workflow: f.elements.workflow.value, name: f.elements.name.value.trim(),
        purpose, systems: purpose === "rebuild" ? systems : "" } });
      $("#inv-dialog").close();
      openProjectById(p.id);
    } catch (e) { $("#inv-error").textContent = e.message; }
    finally { $("#inv-create").disabled = false; }
  }

  // ------------------------------------------------------------------ files gallery
  async function loadFiles() {
    const grid = $("#files-grid");
    const q = $("#files-search").value.trim(), kind = $("#files-kind").value;
    let items;
    try { items = await api(`/api/artifacts?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(kind)}`); } catch (e) {
      grid.innerHTML = ""; grid.append(el("div", { class: "error-text", text: e.message })); return;
    }
    grid.innerHTML = "";
    if (!items.length) { grid.append(el("div", { class: "muted", text: q || kind ? "Nothing matches." : "No files yet. Ask ALIAS to make something." })); return; }
    for (const a of items) {
      const card = el("div", { class: "fcard" });
      const thumb = el("div", { class: "fthumb", onclick: () => viewText(a) });
      if (a.mime.startsWith("image/") && a.status === "verified") thumb.append(el("img", { src: `/api/artifacts/${a.id}/preview?v=${a.sha256.slice(0, 8)}`, alt: a.name, loading: "lazy" }));
      else thumb.append(el("span", { text: (a.name.split(".").pop() || "file").toUpperCase() }));
      const owner = a.project_name ? "Project: " + a.project_name : (a.conversation_title || "chat");
      card.append(thumb, el("div", { class: "aname", text: a.relpath, title: a.relpath }),
        el("div", { class: "ameta" }, el("span", { class: "badge " + a.status, text: a.status }),
          document.createTextNode(`  ${fmtSize(a.size)} · v${a.version} · ${new Date(a.updated_at * 1000).toLocaleDateString()}`)),
        el("div", { class: "fowner", text: owner, title: owner }),
        el("div", { class: "aactions" },
          el("a", { class: "btn btn-primary", href: `/api/artifacts/${a.id}/download`, text: "Download" }),
          el("button", { class: "btn", text: "Open chat", onclick: () => { showView("chat"); openConversation(a.conversation_id); } }),
          el("button", { class: "btn", text: "Map", onclick: () => { state.mapFocus = "artifact:" + a.id; showView("map"); } })));
      grid.append(card);
    }
  }

  // ------------------------------------------------------------------ map
  const TYPE_NAMES = { project: "Project", step: "Project step", conversation: "Chat", note: "Note",
    transcript: "Chat transcript", artifact: "File", rea_target: "REA target", campaign: "Rebuild campaign" };
  const EDGE_NAMES = { recalled: "recalled", read: "read", wrote: "wrote", produced: "produced",
    links_to: "links to", captured_as: "saved as transcript", has_step: "has step", has_chat: "has chat",
    blocks: "must finish before", investigates: "investigates", campaign_of: "campaign", survey: "survey",
    engine: "engine", investigates_system: "investigates a system", built_from: "built from", answers: "answers",
    amends_spec: "adds to the spec of" };

  function ensureGraph() {
    if (state.graph) return state.graph;
    const g = new window.GraphView($("#map-canvas"));
    g.onSelect = showNodeInfo;
    g.onOpen = openNode;
    state.graph = g;
    const legend = $("#map-legend");
    for (const [t, c] of Object.entries(window.GraphView.TYPE_COLORS)) {
      const box = el("input", { type: "checkbox" }); box.checked = true;
      box.addEventListener("change", () => {
        g.setHiddenTypes([...legend.querySelectorAll("input")].filter(i => !i.checked).map(i => i.dataset.type));
      });
      box.dataset.type = t;
      legend.append(el("label", {}, box, el("span", { class: "dot", style: `background:${c}` }), document.createTextNode(TYPE_NAMES[t])));
    }
    legend.append(el("div", { class: "muted legend-note", text: "Rings: red failed · amber dashed stale · grey dashed never used. Dot: AI-written. Double-click opens." }));
    return g;
  }

  async function loadMap(focus) {
    const g = ensureGraph();
    state.mapFocus = focus || null;
    const depth = $("#map-depth").value;
    let data;
    try {
      data = await api(`/api/map?depth=${depth}` + (focus ? `&node=${encodeURIComponent(focus)}` : ""));
    } catch (e) { $("#map-empty").textContent = e.message; $("#map-empty").classList.remove("hidden"); return; }
    const empty = $("#map-empty");
    empty.classList.toggle("hidden", data.nodes.length > 0);
    empty.textContent = "Nothing recorded yet. Chats, notes, projects and files appear here as you use ALIAS.";
    g.setData(data);
    showNodeInfo(g.selected);
  }

  function showNodeInfo(n) {
    const box = $("#map-info");
    box.innerHTML = "";
    if (!n) { box.classList.add("hidden"); return; }
    box.classList.remove("hidden");
    box.append(el("div", { class: "muted", text: TYPE_NAMES[n.type] || n.type }), el("h3", { text: n.label }),
      el("div", { class: "lpath", text: n.detail || "" }));
    if (n.flags.length) box.append(el("div", { class: "flags" }, ...n.flags.map(f => el("span", { class: "flag " + f, text: f.replace("_", "-") }))));
    box.append(el("div", { class: "proj-actions" },
      el("button", { class: "btn btn-primary", text: "Open", onclick: () => openNode(n) }),
      n.distance !== 0 ? el("button", { class: "btn", text: "Focus here", onclick: () => loadMap(n.id) }) : null));
    const rel = state.graph.neighborsOf(n);
    if (rel.length) {
      const list = el("div", { class: "rel-list" });
      for (const r of rel) {
        const phrase = r.kind === "blocks" ? (r.outgoing ? "must finish before →" : "← waits for")
          : r.outgoing ? `${EDGE_NAMES[r.kind] || r.kind} →` : `← ${EDGE_NAMES[r.kind] || r.kind} by`;
        list.append(el("button", { class: "rel", onclick: () => state.graph.select(r.other.id) },
          el("span", { class: "muted", text: phrase + " " }), document.createTextNode(r.other.label)));
      }
      box.append(list);
    }
  }

  async function openNode(n) {
    if (n.type === "note" || n.type === "transcript") { showView("library"); openNote(n.ref); }
    else if (n.type === "conversation") { showView("chat"); openConversation(n.ref); }
    else if (n.type === "project") { state.projectId = n.ref; showView("projects"); }
    else if (n.type === "step") { state.projectId = n.project; showView("projects"); }
    else if (n.type === "rea_target") showView("rea");
    else if (n.type === "campaign") openCampaignById(n.ref);
    else if (n.type === "artifact") { try { viewText(await api(`/api/artifacts/${n.ref}`)); } catch (e) { alert(e.message); } }
  }

  async function mapSearch() {
    const q = $("#map-search").value.trim().toLowerCase();
    if (!q || !state.graph) return;
    const local = state.graph.nodes.find(n => n.label.toLowerCase().includes(q));
    if (local) { state.graph.select(local.id); return; }
    try {
      const hits = await api("/api/brain/search?limit=1&q=" + encodeURIComponent(q));
      if (hits.length) loadMap("note:" + hits[0].path);
    } catch (_) {}
  }

  // ------------------------------------------------------------------ modules
  async function loadModules() {
    const list = $("#modules-list");
    list.innerHTML = "";
    let mods;
    try { mods = await api("/api/modules"); } catch (e) {
      list.append(el("div", { class: "error-text", text: "Modules failed to load: " + e.message })); return;
    }
    for (const m of mods) {
      const box = el("div", { class: "module" });
      const toggle = el("input", { type: "checkbox" });
      toggle.checked = m.enabled;
      toggle.disabled = m.kind === "broken";
      toggle.addEventListener("change", async () => {
        if (toggle.checked && m.warning && !confirm(`${m.name}\n\n${m.warning}\n\nTurn it on?`)) { toggle.checked = false; return; }
        await api(`/api/modules/${m.id}`, { method: "PUT", body: { enabled: toggle.checked } });
        loadModules();
      });
      box.append(el("div", { class: "module-head" },
        el("h3", { text: m.name }), el("span", { class: "ver", text: `${m.id} v${m.version}` }),
        el("label", { class: "toggle" }, toggle, document.createTextNode(m.enabled ? "On" : "Off"))));
      if (m.description) box.append(el("p", { text: m.description }));
      box.append(el("div", { class: "health " + (m.healthy ? "ok" : "bad"), text: (m.healthy ? "Ready: " : "Not ready: ") + m.health }));
      if (m.warning) box.append(el("div", { class: "warning", text: m.warning }));
      if (m.operations.length) box.append(el("div", { class: "ops", text: "tools: " + m.operations.join(", ") }));
      if (m.effects.length) box.append(el("div", { class: "ops", text: "effects: " + m.effects.join(", ") }));
      const keys = Object.keys(m.settings || {});
      if (keys.length) {
        const sbox = el("div", { class: "msettings" });
        for (const k of keys) {
          const s = m.settings[k];
          const input = el("input", { type: s.type === "boolean" ? "checkbox" : (s.type === "integer" || s.type === "number") ? "number" : "text" });
          if (input.type === "checkbox") input.checked = !!s.value; else input.value = s.value ?? "";
          input.addEventListener("change", async () => {
            let v = input.type === "checkbox" ? input.checked : input.value;
            if (input.type === "number") v = Number(v);
            await api(`/api/modules/${m.id}`, { method: "PUT", body: { settings: { [k]: v } } });
          });
          sbox.append(el("label", {}, document.createTextNode(s.label || k), input));
        }
        box.append(sbox);
      }
      list.append(box);
    }
    await renderSkills(list);
  }

  async function renderSkills(list) {
    await loadSkills();
    const info = state.skillInfo;
    if (!info) return;
    const box = el("div", { class: "module" }, el("div", { class: "module-head" }, el("h3", { text: "Skills" }),
      el("span", { class: "ver", text: info.enabled ? "type / in Chat to run one" : "turn on the Skills module to use them" })));
    box.append(el("p", { class: "muted", text: "Procedures ALIAS follows. Yours live in the vault under _skills/<name>/SKILL.md and replace a shipped skill with the same name. Skills ALIAS proposes stay off until you approve them." }));
    for (const s of info.skills) {
      const badges = [s.source === "builtin" ? "shipped" : "yours"];
      if (s.status === "proposed") badges.push("proposed by ALIAS");
      if (s.sticky) badges.push("multi-turn");
      const who = s.user_invocable ? (s.model_invocable ? "you or ALIAS" : "you only") : (s.model_invocable ? "ALIAS only" : "used by ALIAS");
      const left = el("div", {}, el("code", { text: (s.user_invocable ? "/" : "") + s.name }));
      const mid = el("div", {},
        el("div", {}, document.createTextNode(s.description),
          ...badges.map(b => el("span", { class: "skill-badge" + (b.startsWith("proposed") ? " proposed" : ""), text: b }))),
        el("div", { class: "muted small", text: `Started by ${who}` + (s.files.length ? ` · files: ${s.files.join(", ")}` : "") }));
      if (s.blocked && s.status !== "proposed") mid.append(el("div", { class: "health bad", text: "Unavailable: " + s.blocked }));
      const actions = el("div", { class: "skill-actions" });
      if (s.status === "proposed") {
        const ok = el("button", { class: "btn btn-primary small", text: "Approve" });
        const no = el("button", { class: "btn small", text: "Reject" });
        ok.onclick = async () => { await api(`/api/skills/${s.name}/approve`, { method: "POST" }); loadModules(); };
        no.onclick = async () => {
          if (!confirm(`Delete the proposed skill '${s.name}'? (The vault's history keeps a copy.)`)) return;
          await api(`/api/skills/${s.name}/reject`, { method: "POST" }); loadModules();
        };
        actions.append(ok, no);
      }
      if (s.source === "user") {
        const open = el("button", { class: "btn small", text: "Open" });
        open.onclick = () => { showView("library"); openNote(s.path); };
        actions.append(open);
      }
      box.append(el("div", { class: "skill-row" }, left, mid, actions));
    }
    for (const [where, err] of Object.entries(info.errors || {})) {
      box.append(el("div", { class: "health bad", text: `Skill not loaded (${where}): ${err}` }));
    }
    list.append(box);
  }

  // ------------------------------------------------------------------ models page (alias/runtime.py)
  const GPU_CHOICES = [["", "LM Studio decides"], ["max", "All on GPU"], ["0.75", "75% GPU"], ["0.5", "50% GPU"],
    ["0.25", "25% GPU"], ["off", "CPU only"]];
  const REASONING_CHOICES = [["", "Model default"], ["none", "Off"], ["low", "Low"], ["medium", "Medium"], ["high", "High"]];

  function bar(used, total, label) {
    const pct = total ? Math.min(100, Math.round(used / total * 100)) : 0;
    return el("div", { class: "membar" },
      el("div", { class: "membar-label", text: label }),
      el("div", { class: "membar-track" }, el("div", { class: "membar-fill" + (pct > 90 ? " hot" : ""), style: `width:${pct}%` })),
      el("div", { class: "membar-num", text: `${used.toFixed(1)} / ${total.toFixed(1)} GiB` }));
  }

  function selectOf(choices, value) {
    const s = el("select");
    for (const [v, label] of choices) s.append(el("option", { value: v, text: label }));
    if (!choices.some(([v]) => v === value)) s.append(el("option", { value, text: value }));
    s.value = value ?? "";
    return s;
  }

  const LLAMA_STATUS = { loaded: "Loaded", loading: "Loading...", unloaded: "Not loaded", sleeping: "Sleeping",
    stopped: "Engine stopped", "no engine": "No engine" };

  // The llama.cpp models card: load, unload, pick for chat, per-model settings, add from LM Studio's folder.
  function llamaCard(rt) {
    const box = el("div", { class: "card", id: "llama-card" });
    let timer = null;
    const routers = Object.entries(rt.engines).filter(([, e]) => e.router);
    const plain = Object.entries(rt.engines).filter(([, e]) => !e.router && e.autostart);
    const chatCfg = (state.settings.roles || {}).chat || {};

    const render = async () => {
      clearTimeout(timer);
      let st, lib;
      try { [st, lib] = await Promise.all([api("/api/runtime/llama"), api("/api/runtime/llama/library")]); }
      catch (e) { box.innerHTML = ""; box.append(el("h3", { text: "llama.cpp models" }), el("div", { class: "error-text", text: e.message })); return; }
      if (!document.body.contains(box)) return;                 // the page moved on
      box.innerHTML = "";
      box.append(el("h3", { text: "llama.cpp models" }),
        el("p", { class: "muted small", text: "Models run by llama.cpp (faster than LM Studio for big mixture-of-experts models). "
          + "One model is in memory at a time: loading another unloads it first. The files stay in LM Studio's folder, and LM Studio can still use them." }));

      if (!routers.length) {
        if (!plain.length) {
          box.append(el("div", { class: "muted", text: "No llama.cpp engine is set up. Add one under Other engines (Start it with ALIAS), then turn on model switching here." }));
          return;
        }
        const [id, e] = plain[0];
        const on = el("button", { class: "btn btn-primary", text: "Turn on model switching" });
        const msg = el("span", { class: "muted" });
        on.onclick = async () => {
          on.disabled = true; msg.textContent = "Switching...";
          try {
            const r = await api(`/api/runtime/llama/enable/${encodeURIComponent(id)}`, { method: "POST" });
            if (r.restart_needed) await api(`/api/runtime/engines/${encodeURIComponent(id)}/restart`, { method: "POST" });
            state.settings = await api("/api/settings"); loadModelsPage();
          } catch (err) { msg.textContent = err.message; msg.className = "error-text"; on.disabled = false; }
        };
        box.append(el("p", { text: `${e.label || id} runs one fixed model. With model switching, ALIAS loads, unloads and swaps llama.cpp models itself, with no restart. `
          + "Your current model keeps its settings. The engine restarts once (a few seconds)." }),
          el("div", { class: "row-actions" }, on, msg));
        return;
      }

      // Engine line: state and Stop / Start / Restart
      for (const [id, e] of Object.entries(st.engines)) {
        const s = (e.state || {}).state;
        const word = e.up ? "running" : s === "starting" ? "starting..." : s === "failed" ? "could not start" : "stopped";
        const line = el("div", { class: "engine-auto" }, el("b", { text: e.label }), el("span", { class: e.up ? "ok-text" : s === "failed" ? "error-text" : "muted", text: " " + word }));
        const act = (action, label, title) => {
          const b = el("button", { class: "btn small", text: label, title });
          b.onclick = async () => {
            b.disabled = true;
            try { await api(`/api/runtime/engines/${encodeURIComponent(id)}/${action}`, { method: "POST" }); }
            catch (err) { alert(err.message); }
            setTimeout(render, 800);
          };
          return b;
        };
        if (e.up) line.append(act("stop", "Stop engine", "Stop llama.cpp and free its memory. It starts again when a model is needed."),
                              act("restart", "Restart engine", "Stop and start llama.cpp again"));
        else if (s !== "starting") line.append(act("start", "Start engine", "Start llama.cpp (no model is loaded until one is needed)"));
        if (s === "failed" && e.state.detail) line.append(el("div", { class: "error-text small", text: e.state.detail }));
        if (e.error) line.append(el("div", { class: "error-text small", text: e.error }));
        box.append(line);
      }

      // The models
      const table = el("table", { class: "roles" });
      table.append(el("tr", {}, ...["Model", "File", "Status", "Used by", ""].map(h => el("th", { text: h }))));
      let busy = Object.values(st.engines).some(e => (e.state || {}).state === "starting");
      const ids = Object.keys(st.models).sort();
      for (const id of ids) {
        const m = st.models[id];
        if (m.status === "loading" || m.pending) busy = true;
        const tr = el("tr");
        const status = m.error ? m.error
          : m.pending && m.status !== "loading" ? "Waiting to load (the model in memory is busy)..."
          : m.failed ? "Load failed" + (m.exit_code != null ? ` (exit ${m.exit_code})` : "") + ". See logs\\llama_server.log.err."
          : (LLAMA_STATUS[m.status] || m.status);
        const loadBtn = el("button", { class: "btn small", text: m.status === "loaded" ? "Unload" : "Load" });
        loadBtn.disabled = m.status === "loading" || m.pending || !m.exists;
        loadBtn.onclick = async () => {
          loadBtn.disabled = true;
          try { await api(`/api/runtime/llama/${encodeURIComponent(id)}/${m.status === "loaded" ? "unload" : "load"}`, { method: "POST" }); }
          catch (err) { alert(err.message); }
          render();
        };
        const chatBtn = el("button", { class: "btn small", text: "Use for chat", title: "Chat (and every role without its own model) uses this model" });
        chatBtn.disabled = m.roles.includes("chat") || !m.exists;
        chatBtn.onclick = async () => {
          chatBtn.disabled = true;
          const roles = { ...(state.settings.roles || {}) };
          roles.chat = { ...(roles.chat || {}), model: id, engine: routers.find(([rid]) => rid === chatCfg.engine) ? chatCfg.engine : routers[0][0], context_length: 0 };
          try {
            await api("/api/runtime/roles", { method: "PUT", body: { roles, force: true } });
            state.settings = await api("/api/settings"); refreshStatus(); loadModelsPage();
          } catch (err) { alert(err.message); chatBtn.disabled = false; }
        };
        const editBtn = el("button", { class: "btn small", text: "Settings" });
        const editor = el("tr", { class: "llama-editor hidden" });
        editBtn.onclick = () => editor.classList.toggle("hidden");
        tr.append(
          el("td", {}, el("b", { text: id }), m.label ? el("div", { class: "muted small", text: m.label }) : null),
          el("td", { class: "small" }, el("div", { text: m.path.split(/[\\/]/).slice(-2).join("/") , title: m.path }),
            el("div", { class: m.exists ? "muted" : "error-text", text: m.exists ? `${m.size_gib} GiB · ${m.context.toLocaleString()} ctx` + (m.vision_file ? " · vision" : "") : "file not found" })),
          el("td", { class: m.failed || m.error ? "error-text small" : m.status === "loaded" ? "ok-text" : "muted", text: status }),
          el("td", { class: "small", text: m.roles.join(", ") || "-" }),
          el("td", {}, loadBtn, chatBtn, editBtn));
        editor.append(el("td", { colspan: 5 }, llamaEditor(id, m, st.models, render)));
        table.append(tr, editor);
      }
      if (!ids.length) box.append(el("div", { class: "muted", text: "No llama.cpp models yet. Add one from the list below." }));
      else box.append(table);

      // Add from LM Studio's folder
      const notAdded = lib.files.filter(f => !f.added_as);
      const addBox = el("details", { class: "llama-add" }, el("summary", { text: `Add a model from ${lib.folder || "LM Studio's folder"} (${notAdded.length} not added)` }));
      if (!lib.folder) addBox.append(el("div", { class: "muted", text: "LM Studio's download folder wasn't found." }));
      for (const f of notAdded) {
        const name = el("input", { type: "text", value: f.suggested_id, title: "The name ALIAS and requests use (lowercase, digits, . - _)" });
        const add = el("button", { class: "btn small", text: "Add" });
        const out = el("span", { class: "small" });
        add.onclick = async () => {
          add.disabled = true;
          try { await api("/api/runtime/llama/add", { method: "POST", body: { path: f.path, id: name.value.trim() } }); render(); }
          catch (err) { out.textContent = err.message; out.className = "error-text small"; add.disabled = false; }
        };
        if (f.writing) { add.disabled = true; add.title = "This file changed in the last minute: it is probably still downloading."; }
        addBox.append(el("div", { class: "inst-row" }, el("span", { class: "small", text: `${f.folder}/${f.file}`, title: f.path }),
          el("span", { class: "muted small", text: `${f.size_gib} GiB${f.vision ? " · vision" : ""}${f.writing ? " · still downloading?" : ""}` }), name, add, out));
      }
      box.append(addBox);
      if (busy) timer = setTimeout(render, 2000);               // watch a load or start until it settles
    };
    box.append(el("h3", { text: "llama.cpp models" }), el("div", { class: "muted", text: "Reading..." }));
    render();
    return box;
  }

  // One llama.cpp model's settings (written to the router's presets file; a loaded model reloads with them).
  function llamaEditor(id, m, all, done) {
    const wrap = el("div", { class: "llama-form" });
    const field = (label, input, hint) => el("label", { title: hint || "" }, label, input);
    const label = el("input", { type: "text", value: m.label || "" });
    const ctx = el("input", { type: "number", min: "512", step: "1024", value: m.context });
    const moe = el("input", { type: "number", min: "-1", step: "1", value: m.cpu_moe });
    const vision = el("input", { type: "text", value: m.vision || "", placeholder: "auto (mmproj file next to the model)" });
    const mtp = el("input", { type: "checkbox" }); mtp.checked = !!m.mtp;
    const engram = el("input", { type: "checkbox" }); engram.checked = !!m.engram_ssd;
    const budget = el("input", { type: "number", min: "-1", step: "256", value: m.reasoning_budget });
    const extra = el("textarea", { rows: "2", placeholder: "more llama-server options, one per line: cache-type-k = q8_0" });
    extra.value = Object.entries(m.extra || {}).map(([k, v]) => `${k} = ${v}`).join("\n");
    const msg = el("span", { class: "small" });
    const save = el("button", { class: "btn btn-primary small", text: "Save" });
    const remove = el("button", { class: "btn btn-danger small", text: "Remove" });
    const strip = (x) => { const { exists, size_gib, vision_file, status, failed, exit_code, roles, ...cfg } = x; return cfg; };
    const send = async (models) => {
      msg.textContent = "Saving..."; msg.className = "muted small";
      try { await api("/api/runtime/llama/models", { method: "PUT", body: { models } }); msg.textContent = "Saved."; done(); }
      catch (err) { msg.textContent = err.message; msg.className = "error-text small"; }
    };
    save.onclick = () => {
      const ex = {};
      for (const line of extra.value.split("\n")) {
        const t = line.trim(); if (!t) continue;
        const i = t.indexOf("=");
        if (i < 1) { msg.textContent = `Not "option = value": ${t}`; msg.className = "error-text small"; return; }
        ex[t.slice(0, i).trim().replace(/^-+/, "")] = t.slice(i + 1).trim();
      }
      const models = Object.fromEntries(Object.entries(all).map(([k, v]) => [k, strip(v)]));
      models[id] = { ...models[id], label: label.value.trim(), context: Number(ctx.value) || 32768, cpu_moe: Number(moe.value),
        vision: vision.value.trim(), mtp: mtp.checked, engram_ssd: engram.checked, reasoning_budget: Number(budget.value), extra: ex };
      send(models);
    };
    remove.onclick = () => {
      if (!confirm(`Remove '${id}' from the llama.cpp models? The file stays where it is.`)) return;
      const models = Object.fromEntries(Object.entries(all).filter(([k]) => k !== id).map(([k, v]) => [k, strip(v)]));
      send(models);
    };
    wrap.append(
      field("Label ", label),
      field("Context tokens ", ctx, "How much text the model sees at once. More uses more memory."),
      field("Experts in RAM (layers) ", moe, "Mixture-of-experts models: keep the experts of the first N layers in system RAM, the rest on the GPU. -1 = llama.cpp fits the model to the GPU itself."),
      field("Image reader ", vision, "Empty: the mmproj*.gguf next to the model, if any. 'off': none. Or a path."),
      field("Thinking limit (tokens) ", budget, "Thinking tokens before the model must answer. -1 = no limit, 0 = no thinking."),
      el("label", { title: "The model's own draft layer (Qwen4): about 15% faster." }, mtp, " Draft layer (MTP)"),
      el("label", { title: "Qwen4's 14 GB per-layer token table read from the SSD instead of RAM." }, engram, " Token table on SSD"),
      field("Extra options ", extra),
      el("div", { class: "muted small", text: "Saving applies at once: a loaded model is unloaded and loads again with the new settings when next needed." }),
      el("div", { class: "row-actions" }, save, remove, msg));
    return wrap;
  }

  async function loadModelsPage() {
    const page = $("#models-page");
    page.innerHTML = "";
    page.append(el("div", { class: "muted pad", text: "Reading hardware and LM Studio..." }));
    let rt;
    try { rt = await api("/api/runtime"); } catch (e) {
      page.innerHTML = ""; page.append(el("div", { class: "error-text pad", text: "Could not read the model runtime: " + e.message })); return;
    }
    page.innerHTML = "";
    state.runtime = rt;

    // Hardware
    const hw = rt.hardware;
    const hwBox = el("div", { class: "card" }, el("h3", { text: "Hardware" }));
    if (!hw.gpus.length) hwBox.append(el("div", { class: "muted", text: "No NVIDIA GPU found (nvidia-smi). Models run on the CPU, or check the GPU driver." }));
    for (const g of hw.gpus) {
      hwBox.append(bar(g.vram_used_gib, g.vram_total_gib, `GPU ${g.index}: ${g.name}` + (g.utilization_pct != null ? ` · ${g.utilization_pct}% busy` : "")));
    }
    if (hw.ram_total_gib) hwBox.append(bar(hw.ram_total_gib - hw.ram_free_gib, hw.ram_total_gib, "System RAM"));
    hwBox.append(el("p", { class: "muted small", text: hw.gpus.length > 1
      ? "Several GPUs: LM Studio splits a model across them. Set the split and GPU priority in LM Studio (Ctrl+Shift+H, Hardware) or per model; ALIAS's loads follow those settings."
      : "A model that doesn't fit in VRAM can run partly from system RAM: set its GPU share below (slower). For mixture-of-experts models, LM Studio's per-model setting \"MoE experts on CPU\" keeps the experts in RAM and the rest on the GPU." }));
    hwBox.append(el("p", { class: "muted small", text:
      "Longer chats in the same memory: in LM Studio's settings for a model, turn on Flash Attention and set the K and V cache "
      + "quantization to Q8_0. That roughly doubles the context that fits (a little slower once a chat is long). "
      + "RTX 40/50 cards can also try FP8 if your runtime offers it. Then raise the context here and use Estimate to check the fit." }));
    if (!rt.lms) hwBox.append(el("div", { class: "warning", text: "LM Studio's lms command wasn't found, so ALIAS can't set context length or GPU share, or check memory before loading. Run LM Studio once, or set its path in Settings." }));
    page.append(hwBox);

    // llama.cpp models (one router engine loads and unloads them; alias/llama_models.py)
    page.append(llamaCard(rt));

    // Loaded instances
    const inst = el("div", { class: "card" }, el("h3", { text: "Loaded in LM Studio" }));
    if (!rt.instances.length) inst.append(el("div", { class: "muted", text: "Nothing loaded. ALIAS loads models when a role first needs them." }));
    for (const i of rt.instances) {
      const unload = el("button", { class: "btn small", text: "Unload" });
      unload.onclick = async () => {
        unload.disabled = true;
        try { await api("/api/runtime/unload", { method: "POST", body: { identifier: i.identifier } }); loadModelsPage(); }
        catch (e) { alert(e.message); unload.disabled = false; }
      };
      inst.append(el("div", { class: "inst-row" },
        el("code", { text: i.identifier }),
        el("span", { class: "muted", text: [i.context_length ? `${i.context_length.toLocaleString()} ctx` : "", i.size_gib ? `${i.size_gib} GiB file` : "",
          i.parallel ? `${i.parallel} parallel` : "", i.ttl_s ? `unloads after ${i.ttl_s}s idle` : ""].filter(Boolean).join(" · ") }),
        rt.lms ? unload : null));
    }
    page.append(inst);

    // Roles
    const llms = rt.available.filter(m => m.type !== "embedding");
    const embeds = rt.available.filter(m => m.type === "embedding");
    const engines = Object.entries(rt.engines);
    const rolesBox = el("div", { class: "card" }, el("h3", { text: "Roles" }),
      el("p", { class: "muted small", text: "Each kind of work can use its own model and memory placement. Leave a role on \"Same as chat\" with no placement and it shares chat's loaded model (no extra memory)." }));
    const table = el("table", { class: "roles" });
    table.append(el("tr", {}, ...["Role", "Model", "Engine", "Context", "GPU share", "Unload after (s)", "Thinking", "Keep loaded", ""].map(h => el("th", { text: h }))));
    const rows = {};
    for (const r of rt.roles) {
      const cfg = (state.settings.roles || {})[r.role] || {};
      const tr = el("tr", { title: r.purpose });
      if (r.error) {
        tr.append(el("td", { text: r.role }), el("td", { colspan: 8, class: "error-text", text: r.error.message }));
        table.append(tr); continue;
      }
      const isEmbed = r.role === "embedding";
      const pool = isEmbed ? embeds : llms;
      const isRouter = (id) => !!(rt.engines[id] && rt.engines[id].router);
      const modelChoices = (engineId) => [["", isEmbed ? "Settings default" : (r.role === "chat" ? "Top-bar model" : "Same as chat")],
        ...(isRouter(engineId)
          ? Object.entries(state.settings.llama_models || {}).map(([id, m]) => [id, m.label ? `${id} (${m.label})` : id])
          : pool.map(m => [m.key, `${m.name} (${m.size_gib} GiB${m.vision ? ", vision" : ""})`]))];
      const model = selectOf(modelChoices(cfg.engine || "lmstudio"), cfg.model || "");
      const engine = selectOf([["lmstudio", "LM Studio"], ...engines.map(([id, e]) => [id, e.label || id])], cfg.engine || "lmstudio");
      const ctx = el("input", { type: "number", min: "0", step: "1024", placeholder: "default", value: cfg.context_length || "" });
      const fitEngine = () => {                       // a llama.cpp router: its own models; context is set per model
        const keep = model.value, choices = modelChoices(engine.value);
        model.innerHTML = "";
        for (const [v, label] of choices) model.append(el("option", { value: v, text: label }));
        model.value = choices.some(([v]) => v === keep) ? keep : "";
        ctx.disabled = isRouter(engine.value);
        ctx.title = ctx.disabled ? "Set on the model in llama.cpp models" : "";
      };
      engine.addEventListener("change", fitEngine);
      if (isRouter(cfg.engine)) { ctx.disabled = true; ctx.title = "Set on the model in llama.cpp models"; }
      const gpuSel = selectOf(GPU_CHOICES, cfg.gpu || "");
      const ttl = el("input", { type: "number", min: "0", step: "60", placeholder: "never", value: cfg.ttl_s || "" });
      const reasoning = selectOf(REASONING_CHOICES, cfg.reasoning || "");
      const keep = el("input", { type: "checkbox" }); keep.checked = cfg.keep_loaded !== false;
      const est = el("button", { class: "btn small", text: "Estimate", title: "Ask LM Studio how much memory this role's saved setup needs" });
      const out = el("div", { class: "muted small est-out" });
      est.onclick = async () => {
        out.textContent = "estimating...";
        try {
          const e = await api("/api/runtime/estimate", { method: "POST", body: { role: r.role } });
          out.textContent = `${e.instance}${e.context_length ? ` at ${e.context_length.toLocaleString()} ctx` : ""}: ~${e.gpu_gib ?? "?"} GiB GPU, ${e.total_gib ?? "?"} GiB total`;
        } catch (e) { out.textContent = e.message; }
      };
      if (!rt.lms || r.engine !== "lmstudio") est.disabled = true;
      if (isEmbed) { for (const c of [ctx, gpuSel, ttl, reasoning]) c.disabled = true; }
      if (isEmbed) engine.removeEventListener("change", fitEngine);
      tr.append(el("td", {}, el("b", { text: r.role }), el("div", { class: "muted small", text: r.purpose })),
        el("td", {}, model, el("div", { class: "muted small", text: "now: " + r.instance })), el("td", {}, engine),
        el("td", {}, ctx), el("td", {}, gpuSel), el("td", {}, ttl), el("td", {}, reasoning), el("td", {}, keep),
        el("td", {}, est, out));
      rows[r.role] = { model, engine, ctx, gpuSel, ttl, reasoning, keep };
      table.append(tr);
    }
    rolesBox.append(table);
    const rolesMsg = el("div", { class: "roles-msg" });
    const save = el("button", { class: "btn btn-primary", text: "Save roles" });
    const collect = () => {
      const roles = {};
      for (const [role, f] of Object.entries(rows)) {
        const c = { model: f.model.value, engine: f.engine.value, context_length: Number(f.ctx.value) || 0, gpu: f.gpuSel.value,
          ttl_s: Number(f.ttl.value) || 0, reasoning: f.reasoning.value, keep_loaded: f.keep.checked };
        const blank = !c.model && c.engine === "lmstudio" && !c.context_length && !c.gpu && !c.ttl_s && !c.reasoning && c.keep_loaded;
        if (!blank) roles[role] = c;
      }
      return roles;
    };
    const submit = async (force) => {
      rolesMsg.innerHTML = ""; rolesMsg.append(el("span", { class: "muted", text: "Checking memory..." }));
      try {
        const res = await api("/api/runtime/roles", { method: "PUT", body: { roles: collect(), force } });
        state.settings = await api("/api/settings");
        const b = res.budget;
        rolesMsg.innerHTML = "";
        rolesMsg.append(el("span", { class: b.checked ? "ok-text" : "muted",
          text: b.checked ? `Saved. Models kept loaded together need ~${b.gpu_needed_gib} of ${b.gpu_capacity_gib} GiB GPU memory.` : "Saved. " + (b.reason || "") }));
        setTimeout(loadModelsPage, 1500);
      } catch (e) {
        rolesMsg.innerHTML = "";
        const d = e.detail && e.detail.code === "runtime.over_budget" ? e.detail : null;
        rolesMsg.append(el("div", { class: "error-text", text: d ? d.message : e.message }));
        if (d) {
          if (d.hint) rolesMsg.append(el("div", { class: "muted", text: d.hint }));
          const anyway = el("button", { class: "btn btn-danger small", text: "Save anyway (models will swap in and out)" });
          anyway.onclick = () => submit(true);
          rolesMsg.append(anyway);
        }
      }
    };
    save.onclick = () => submit(false);
    rolesBox.append(el("div", { class: "row-actions" }, save), rolesMsg);
    page.append(rolesBox);

    // Tool calls per model (alias/toolproto.py)
    const toolBox = el("div", { class: "card" }, el("h3", { text: "Tool calls" }),
      el("p", { class: "muted small", text: "How each model uses ALIAS's tools. Native: the model's own tool calling (models trained for it). "
        + "JSON: ALIAS describes the tools and LM Studio forces every reply into a JSON tool call or an answer, so any model can use tools. "
        + "Auto picks JSON when LM Studio says the model wasn't trained for tool use." }));
    const toolTable = el("table", { class: "roles" });
    toolTable.append(el("tr", {}, ...["Model", "Trained for tools", "Tool calls", "Now uses"].map(h => el("th", { text: h }))));
    for (const m of llms) {
      const sel = selectOf([["auto", "Auto"], ["native", "Native"], ["json", "JSON"]], m.tool_calls || "auto");
      const now = el("td", { class: "muted small", text: `${m.tool_mode === "json" ? "JSON" : "Native"} (${m.tool_mode_why || ""})` });
      sel.onchange = async () => {
        sel.disabled = true;
        try { await api("/api/runtime/tool-calls", { method: "PUT", body: { model: m.key, mode: sel.value } }); loadModelsPage(); }
        catch (e) { now.textContent = e.message; now.className = "error-text"; sel.disabled = false; }
      };
      toolTable.append(el("tr", {}, el("td", { text: m.name }), el("td", { text: m.tools ? "yes" : "no" }), el("td", {}, sel), now));
    }
    if (!llms.length) toolBox.append(el("div", { class: "muted", text: "No chat models found in LM Studio." }));
    else toolBox.append(toolTable);
    page.append(toolBox);

    // Engines
    const engBox = el("div", { class: "card" }, el("h3", { text: "Other engines" }),
      el("p", { class: "muted small", text: "Another OpenAI-compatible server on this PC, e.g. llama.cpp's llama-server started with --tensor-split across GPUs or --n-cpu-moe for big mixture-of-experts models. A role pointed at it sends requests there; that server manages its own memory." }));
    const engRows = el("div");
    const addEngineRow = (id = "", e = { label: "", base_url: "http://127.0.0.1:8080/v1" }) => {
      const idIn = el("input", { type: "text", placeholder: "id (e.g. llama)", value: id });
      const label = el("input", { type: "text", placeholder: "label", value: e.label || "" });
      const url = el("input", { type: "text", placeholder: "http://127.0.0.1:8080/v1", value: e.base_url });
      const rm = el("button", { class: "btn small", text: "Remove" });
      const auto = el("input", { type: "checkbox" }); auto.checked = !!e.autostart;
      const args = el("input", { type: "text", placeholder: "start options, e.g. -CpuMoe 27 -Context 65536", value: e.start_args || "" });
      const router = el("input", { type: "checkbox" }); router.checked = !!e.router;
      const autoRow = el("div", { class: "engine-auto" },
        el("label", { title: "ALIAS runs scripts\\start_llama_server.ps1 (llama.cpp) when a role needs this engine, and stops it when you quit ALIAS. A server you started yourself keeps running." },
          auto, " Start it with ALIAS (llama.cpp)"),
        el("label", { title: "One llama-server that loads and unloads the models listed under llama.cpp models, one at a time. The start options are then unused." },
          router, " Switch models (router)"), args);
      const fitRouter = () => { args.disabled = router.checked; };
      router.addEventListener("change", fitRouter); fitRouter();
      const st = e.state && e.state.state;
      if (st) autoRow.append(el("span", { class: st === "failed" ? "error-text small" : "muted small",
        text: st === "failed" ? `Could not start: ${e.state.detail}` : st }));
      const row = el("div", { class: "engine-row" }, idIn, label, url, rm, autoRow);
      if (e.local === false) row.append(el("div", { class: "warning engine-warn",
        text: "This engine is not on this PC: chats, files and notes sent to roles using it leave this computer." }));
      rm.onclick = () => row.remove();
      row._get = () => [idIn.value.trim(), { label: label.value.trim(), base_url: url.value.trim(),
                                             autostart: auto.checked, start_args: args.value.trim(),
                                             router: router.checked, models_max: e.models_max || 1 }];
      engRows.append(row);
    };
    for (const [id, e] of engines) addEngineRow(id, e);
    const engMsg = el("span", { class: "muted" });
    const addBtn = el("button", { class: "btn", text: "+ Engine" }); addBtn.onclick = () => addEngineRow();
    const saveEng = el("button", { class: "btn btn-primary", text: "Save engines" });
    saveEng.onclick = async () => {
      const body = {};
      for (const row of engRows.children) { const [id, e] = row._get(); if (id) body[id] = e; }
      try {
        const saved = await api("/api/runtime/engines", { method: "PUT", body: { engines: body } });
        state.settings = await api("/api/settings");
        const restart = Object.entries(saved).filter(([, e]) => e.restart_needed).map(([id]) => id);
        if (restart.length && confirm(`Restart ${restart.join(", ")} now so the change takes effect? A model in use is unloaded.`)) {
          for (const id of restart) await api(`/api/runtime/engines/${encodeURIComponent(id)}/restart`, { method: "POST" });
        }
        loadModelsPage();
      }
      catch (e) { engMsg.textContent = e.message; engMsg.className = "error-text"; }
    };
    engBox.append(engRows, el("div", { class: "row-actions" }, addBtn, saveEng, engMsg));
    page.append(engBox);
  }

  // ------------------------------------------------------------------ settings dialog
  function getPath(obj, path) { return path.split(".").reduce((o, k) => (o == null ? o : o[k]), obj); }
  function setPath(obj, path, value) {
    const keys = path.split("."); const last = keys.pop();
    keys.reduce((o, k) => (o[k] = o[k] || {}), obj)[last] = value;
  }

  async function openSettings() {
    const form = $("#settings-form");
    await loadVoices();
    for (const f of form.elements) {
      if (!f.name) continue;
      const v = getPath(state.settings, f.name);
      if (f.type === "checkbox") f.checked = !!v; else if (v !== undefined) f.value = v;
    }
    showRangeValues();
    $("#settings-error").textContent = "";
    $("#settings").showModal();
  }

  function rangeText(name, v) {
    if (name === "theme.ui_scale" || name === "theme.text_scale" || name === "theme.density") return Math.round(v * 100) + "%";
    if (name === "voice.rate") return v === 0 ? "normal" : (v > 0 ? "+" : "") + v;
    return v + "px";
  }

  async function loadVoices() {
    const select = $("#voice-select"), note = $("#voice-note");
    if (!state.voiceInfo) {
      note.textContent = "Checking Windows voices...";
      try { state.voiceInfo = await api("/api/voice"); } catch (e) { state.voiceInfo = { ok: false, voices: [], error: e.message }; }
    }
    const info = state.voiceInfo;
    const keep = select.value;
    select.innerHTML = "";
    select.append(el("option", { value: "", text: "Windows default" }));
    for (const v of info.voices || []) select.append(el("option", { value: v.name, text: `${v.name} (${v.culture})` }));
    select.value = keep;
    note.textContent = info.ok ? `Dictation: ${(info.recognizers || []).join(", ") || "no speech recognizer installed"}`
      : "Voice unavailable: " + (info.error || "unknown error");
  }

  async function testVoice() {
    const f = $("#settings-form");
    const btn = $("#voice-test");
    stopSpeaking();
    btn.disabled = true;
    try {
      const res = await fetch("/api/voice/speak", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: "This is how ALIAS sounds when it reads a reply aloud.", voice: f.elements["voice.voice"].value,
          rate: Number(f.elements["voice.rate"].value) }) });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
      const audio = new Audio(URL.createObjectURL(await res.blob()));
      await audio.play();
    } catch (e) { $("#voice-note").textContent = "Test failed: " + e.message; }
    finally { btn.disabled = false; }
  }

  function showRangeValues() {
    for (const f of $("#settings-form").querySelectorAll("input[type=range]")) {
      const out = f.parentElement.querySelector("output");
      if (out) out.textContent = rangeText(f.name, Number(f.value));
    }
  }

  // Theme as the dialog shows it right now (for the live preview while dragging).
  function formTheme() {
    const t = { ...state.settings.theme };
    for (const f of $("#settings-form").elements) {
      if (!f.name || !f.name.startsWith("theme.")) continue;
      t[f.name.slice(6)] = (f.type === "range" || f.type === "number") ? Number(f.value) : f.value;
    }
    return t;
  }

  function settingsPreview() { showRangeValues(); applyTheme(formTheme()); }

  function resetLayout() {
    const form = $("#settings-form");
    for (const [k, v] of Object.entries(LAYOUT_DEFAULTS)) { const f = form.elements["theme." + k]; if (f) f.value = v; }
    settingsPreview();
  }

  async function saveSettings(ev) {
    ev.preventDefault();
    const next = JSON.parse(JSON.stringify(state.settings));
    for (const f of $("#settings-form").elements) {
      if (!f.name) continue;
      let v = f.type === "checkbox" ? f.checked : f.value;
      if (f.type === "number" || f.type === "range") v = Number(v);
      setPath(next, f.name, v);
    }
    try {
      state.settings = await api("/api/settings", { method: "PUT", body: next });
      applyTheme(state.settings.theme);
      $("#settings").close();
      refreshStatus();
    } catch (e) {
      $("#settings-error").textContent = "Not saved: " + e.message;
    }
  }

  async function changeModel() {
    if (state.chatRouter) {                       // chat on a llama.cpp router: point the chat role at the model
      const id = $("#model-select").value;
      const roles = { ...(state.settings.roles || {}) };
      roles.chat = { ...(roles.chat || {}), model: id, engine: state.chatRouter, context_length: 0 };
      const select = $("#model-select");
      select.disabled = true;
      state.switching = (async () => {            // send() waits for this, so a message can't go to the old model
        try {
          await api("/api/runtime/roles", { method: "PUT", body: { roles, force: true } });
          state.settings = await api("/api/settings");
          // start loading now, so the first message doesn't wait as long
          api(`/api/runtime/llama/${encodeURIComponent(id)}/load`, { method: "POST" }).catch(() => {}).finally(refreshStatus);
        } catch (e) { alert(e.message); }
        finally { select.disabled = false; state.switching = null; refreshStatus(); }
      })();
      return;
    }
    const next = { ...state.settings, model: $("#model-select").value };
    state.settings = await api("/api/settings", { method: "PUT", body: next });
    refreshStatus();
  }

  // ------------------------------------------------------------------ wiring
  async function init() {
    state.settings = await api("/api/settings");
    applyTheme(state.settings.theme);
    $("#send").onclick = send;
    $("#clear").onclick = newChat;
    wireComposer();
    $("#new-chat").onclick = newChat;
    $("#archived-toggle").onclick = () => { state.showArchived = !state.showArchived; loadConversations(); };
    $("#open-settings").onclick = openSettings;
    $("#settings-save").onclick = saveSettings;
    $("#settings-form").addEventListener("input", (e) => { if (e.target.name && e.target.name.startsWith("theme.")) settingsPreview(); });
    // Cancel / Esc / closing: undo the preview (the dialog's close event alone didn't fire in testing)
    const undoPreview = () => applyTheme(state.settings.theme);
    $("#settings-form button[value=cancel]").addEventListener("click", undoPreview);
    $("#settings").addEventListener("cancel", undoPreview);
    $("#settings").addEventListener("close", undoPreview);
    $("#layout-reset").onclick = resetLayout;
    $("#voice-test").onclick = testVoice;
    $("#settings-form").addEventListener("input", (e) => { if (e.target.name === "voice.rate") showRangeValues(); });
    sidebarGrip();
    document.addEventListener("keydown", (e) => {          // Ctrl + / Ctrl - / Ctrl 0: UI scale, like a browser
      if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
      if (e.key === "=" || e.key === "+") { e.preventDefault(); zoomBy(0.1); }
      else if (e.key === "-" || e.key === "_") { e.preventDefault(); zoomBy(-0.1); }
      else if (e.key === "0") { e.preventDefault(); zoomBy(0); }
    });
    document.addEventListener("wheel", (e) => {            // Ctrl + mouse wheel
      if (!e.ctrlKey || e.target.id === "map-canvas") return;
      e.preventDefault();
      zoomBy(e.deltaY < 0 ? 0.05 : -0.05);
    }, { passive: false });
    $("#model-select").onchange = changeModel;
    $("#viewer-close").onclick = () => $("#viewer").close();
    document.querySelectorAll(".nav-item").forEach(b => b.addEventListener("click", () => showView(b.dataset.view)));
    let searchTimer = null;
    $("#lib-search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadLibrary, 250); });
    $("#lib-new").onclick = newNote;
    $("#lib-reindex").onclick = async () => { await api("/api/brain/reindex", { method: "POST" }); loadLibrary(); };
    $("#proj-new").onclick = () => { $("#proj-error").textContent = ""; $("#proj-dialog").showModal(); };
    $("#proj-create").onclick = createProject;
    $("#proj-archived").onclick = () => { state.projArchived = !state.projArchived; loadProjects(); };
    $("#rea-refresh").onclick = () => loadRea(true);
    $("#rea-add").onclick = openTargetDialog;
    $("#target-file").onclick = () => pickPath("file");
    $("#target-folder").onclick = () => pickPath("folder");
    $("#target-running").onclick = showRunningPrograms;
    $("#target-save").onclick = saveTarget;
    $("#inv-create").onclick = createInvestigation;
    $("#build-create").onclick = createBuild;
    document.addEventListener("visibilitychange", () => scheduleMonitor(100));
    // F5 / Ctrl+R reload the page (the app window has no browser menu): picks up a new app.js without a restart.
    document.addEventListener("keydown", (e) => {
      if (e.key === "F5" || ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "r")) {
        e.preventDefault();
        location.reload();
      }
    });
    scheduleMonitor(500);
    let filesTimer = null;
    $("#files-search").addEventListener("input", () => { clearTimeout(filesTimer); filesTimer = setTimeout(loadFiles, 250); });
    $("#files-kind").onchange = loadFiles;
    $("#map-overview").onclick = () => { $("#map-search").value = ""; loadMap(null); };
    $("#models-refresh").onclick = loadModelsPage;
    $("#logs-refresh").onclick = loadLogs;
    $("#logs-open").onclick = () => api("/api/logs/open", { method: "POST" }).catch(e => alert(e.message));
    $("#close-keep").onclick = () => { $("#close-dialog").close(); api("/api/app/hide", { method: "POST" }).catch(() => {}); };
    $("#close-quit").onclick = () => { $("#close-dialog").close(); api("/api/app/quit", { method: "POST" }).catch(() => {}); };
    $("#close-cancel").onclick = () => $("#close-dialog").close();
    api("/api/app").then(info => { state.appMode = info.mode; document.body.classList.toggle("app-mode", info.mode === "app"); }).catch(() => {});
    $("#ctx-compact").onclick = compactNow;
    $("#ctx-handoff").onclick = handOff;
    $("#map-depth").onchange = () => loadMap(state.mapFocus);
    $("#map-search").addEventListener("keydown", (e) => { if (e.key === "Enter") mapSearch(); });
    const input = $("#input");
    input.addEventListener("input", () => { autoGrow(); state.slashSel = 0; updateSlashMenu(); });
    input.addEventListener("blur", () => setTimeout(hideSlash, 150));
    input.addEventListener("keydown", (e) => {
      if (slashKey(e)) { e.preventDefault(); return; }
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing && state.settings.enter_to_send) {
        e.preventDefault();
        send();
      }
    });
    loadSkills();
    await loadConversations();
    if (state.conversations.length) await openConversation(state.conversations[0].id); else showEmpty();
    refreshStatus();
    setInterval(refreshStatus, 10000);
    input.focus();
  }

  init().catch((e) => {
    document.body.innerHTML = `<div style="padding:40px;color:#ff6b6b;font-family:Segoe UI">ALIAS UI failed to start: ${String(e.message).replace(/</g, "&lt;")}<br>Details are in the logs folder (logs/alias_latest.log).</div>`;
  });
})();
