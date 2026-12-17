/* Cal — chat UI. Plain JS, no build step. */
(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  const ui = {
    app: $("#app"), thread: $("#thread"), scroll: $("#scroll"), welcome: $("#welcome"),
    greeting: $("#greeting"), suggestions: $("#suggestions"), form: $("#composer"), input: $("#input"),
    send: $("#send"), hint: $("#hint"), tzPill: $("#tzPill"), avatar: $("#avatar"), newChat: $("#newChat"),
    toggleAgenda: $("#toggleAgenda"), agendaBody: $("#agendaBody"), agendaMeta: $("#agendaMeta"),
    refreshAgenda: $("#refreshAgenda"), setup: $("#setup"), setupError: $("#setupError"),
  };

  const state = {
    sessionId: null, user: null, tz: null, busy: false, pendingId: null, nextContext: null,
    stickToBottom: true, agendaTimer: null,
  };

  const DEFAULT_HINT = "Nothing is booked, moved or cancelled without your OK.";
  // Phrased for the time of day, so every suggestion makes sense when tapped.
  function suggestions() {
    const late = new Date().getHours() >= 15;
    const day = new Date().getDay();  // 0 = Sunday … 4 = Thursday
    const bookDay = day === 4 && late ? "next Thursday" : "Thursday";
    return [
      { k: "Your day", t: late ? "What's on my calendar tomorrow?" : "What's on my calendar today?" },
      { k: "Book", t: `Book a 30-min intro with a candidate ${bookDay} afternoon` },
      { k: "Reschedule", t: late ? "Move my 3pm tomorrow to later that day" : "Move my 3pm to later today" },
      { k: "Find time", t: day >= 5 || day === 0 ? "When am I free next week?" : "When am I free this week?" },
    ];
  }

  // ── Markdown (small, safe subset) ──────────────────────────────────────────
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const inline = (s) => esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');

  function md(src) {
    const lines = src.replace(/\r/g, "").split("\n");
    let html = "", list = null, para = [];
    const flushPara = () => { if (para.length) { html += "<p>" + para.map(inline).join("<br>") + "</p>"; para = []; } };
    const closeList = () => { if (list) { html += `</${list}>`; list = null; } };
    for (const line of lines) {
      const ul = line.match(/^\s*[-*•]\s+(.*)$/);
      const ol = line.match(/^\s*\d+[.)]\s+(.*)$/);
      const h = line.match(/^#{1,6}\s+(.*)$/);
      if (ul || ol) {
        flushPara();
        const t = ul ? "ul" : "ol";
        if (list !== t) { closeList(); html += `<${t}>`; list = t; }
        html += `<li>${inline((ul || ol)[1])}</li>`;
      } else if (h) {
        flushPara(); closeList(); html += `<p><strong>${inline(h[1])}</strong></p>`;
      } else if (!line.trim()) {
        flushPara(); closeList();
      } else {
        closeList(); para.push(line);
      }
    }
    flushPara(); closeList();
    return html || "<p></p>";
  }

  // ── Networking ────────────────────────────────────────────────────────────
  async function api(path, opts = {}) {
    const res = await fetch(path, {
      method: opts.method || "GET",
      headers: opts.body ? { "Content-Type": "application/json" } : undefined,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* empty */ }
    if (!res.ok) {
      const err = new Error((data && (data.error || data.detail)) || res.statusText);
      err.status = res.status; err.detail = data && data.detail;
      throw err;
    }
    return data;
  }

  async function streamPost(path, body, onEvent) {
    const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!res.ok) {
      let detail = res.statusText;
      try { const j = await res.json(); detail = j.detail || j.error || detail; } catch (_) { /* ignore */ }
      const err = new Error(detail); err.status = res.status; err.detail = detail; throw err;
    }
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        for (const line of chunk.split("\n")) {
          if (line.startsWith("data: ")) onEvent(JSON.parse(line.slice(6)));
        }
      }
    }
  }

  // ── Scrolling ─────────────────────────────────────────────────────────────
  ui.scroll.addEventListener("scroll", () => {
    const s = ui.scroll;
    state.stickToBottom = s.scrollHeight - s.scrollTop - s.clientHeight < 140;
  });
  const stick = (force) => {
    if (force || state.stickToBottom) ui.scroll.scrollTop = ui.scroll.scrollHeight;
  };

  // ── Composer ──────────────────────────────────────────────────────────────
  function autosize() {
    ui.input.style.height = "auto";
    ui.input.style.height = Math.min(ui.input.scrollHeight, 180) + "px";
    ui.send.disabled = state.busy || !ui.input.value.trim();
  }
  ui.input.addEventListener("input", () => {
    if (!ui.input.value.trim()) state.nextContext = null;
    autosize();
  });
  ui.input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      ui.form.requestSubmit();
    }
  });
  ui.form.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = ui.input.value.trim();
    if (!text || state.busy) return;
    const context = state.nextContext;
    state.nextContext = null;
    ui.input.value = "";
    autosize();
    send(text, { context });
  });

  function setBusy(busy) {
    state.busy = busy;
    ui.send.classList.toggle("busy", busy);
    autosize();
  }

  function setHint() {
    if (state.pendingId) {
      ui.hint.textContent = "Waiting for your OK — use the buttons, type “yes”, or tell me what to change.";
      ui.hint.classList.add("attention");
      ui.input.placeholder = "Type “yes” to confirm, or what to change…";
    } else {
      ui.hint.textContent = DEFAULT_HINT;
      ui.hint.classList.remove("attention");
      ui.input.placeholder = "Book, move, cancel — or ask what's coming up…";
    }
  }

  // ── Messages ──────────────────────────────────────────────────────────────
  function hideWelcome() { if (ui.welcome.isConnected) ui.welcome.remove(); }

  function addUserMessage(text) {
    hideWelcome();
    const row = el("div", "msg user");
    row.append(el("div", "bubble", text));
    ui.thread.append(row);
    stick(true);
  }

  class Turn {
    constructor() {
      hideWelcome();
      this.row = el("div", "msg assistant");
      this.row.append(el("div", "logo", "C"));
      this.body = el("div", "body");
      this.row.append(this.body);
      this.typing = el("div", "typing");
      this.typing.innerHTML = "<i></i><i></i><i></i>";
      this.body.append(this.typing);
      ui.thread.append(this.row);
      this.mdEl = null; this.mdBuf = ""; this.stepsEl = null; this.steps = new Map();
      stick(true);
    }
    clearTyping() { if (this.typing) { this.typing.remove(); this.typing = null; } }
    endText() { if (this.mdEl) { this.mdEl.classList.remove("streaming"); this.mdEl = null; } }
    append(node) { this.clearTyping(); this.endText(); this.stepsEl = null; this.body.append(node); stick(); }

    handle(ev) {
      switch (ev.type) {
        case "text": {
          this.clearTyping();
          if (!this.mdEl) {
            this.mdEl = el("div", "md streaming"); this.mdBuf = ""; this.stepsEl = null;
            this.body.append(this.mdEl);
          }
          this.mdBuf += ev.text;
          this.mdEl.innerHTML = md(this.mdBuf.replace(/^\s+/, ""));
          stick();
          break;
        }
        case "tool_start": {
          this.clearTyping(); this.endText();
          if (!this.stepsEl) { this.stepsEl = el("div", "steps"); this.body.append(this.stepsEl); }
          const step = el("span", "step");
          step.append(el("span", "spin"), el("span", "mark"), el("span", "", ev.label || "Working"));
          this.stepsEl.append(step);
          if (ev.id) this.steps.set(ev.id, step);
          stick();
          break;
        }
        case "tool_end": {
          const step = this.steps.get(ev.id);
          if (step) {
            step.classList.add(ev.ok ? "done" : "fail");
            step.querySelector(".mark").textContent = ev.ok ? "✓" : "!";
          }
          break;
        }
        case "card": this.append(renderCard(ev.card)); break;
        case "confirm":
          state.pendingId = ev.pending_id;
          this.append(renderConfirm(ev));
          setHint();
          break;
        case "confirm_resolved": markConfirm(ev.pending_id, ev.approved); break;
        case "calendar_changed": loadAgenda(); break;
        case "error": this.append(el("div", "error-box", ev.message)); break;
        case "done":
          this.clearTyping(); this.endText();
          if (!ev.pending) state.pendingId = null;
          setHint();
          if (!this.body.children.length) this.row.remove();
          break;
        default: break;
      }
    }
  }

  async function runTurn(path, body, { retryOnExpiry = true } = {}) {
    setBusy(true);
    const turn = new Turn();
    try {
      await streamPost(path, body, (ev) => turn.handle(ev));
    } catch (err) {
      if (err.status === 404 && retryOnExpiry) {
        turn.row.remove();
        await createSession();
        if (path === "/api/chat") {
          setBusy(false);
          return runTurn(path, { ...body, session_id: state.sessionId }, { retryOnExpiry: false });
        }
        const t = new Turn();
        t.handle({ type: "error", message: "Your session expired, so that request is gone. Please ask again." });
        t.handle({ type: "done" });
      } else if (err.status === 409) {
        turn.handle({ type: "error", message: "Still working on your previous request — one moment." });
        turn.handle({ type: "done", pending: !!state.pendingId });
      } else {
        turn.handle({ type: "error", message: `Something went wrong: ${err.message || err}` });
        turn.handle({ type: "done", pending: !!state.pendingId });
      }
    } finally {
      setBusy(false);
      ui.input.focus({ preventScroll: true });
    }
  }

  function send(text, { context = null, display = null } = {}) {
    if (state.busy || !state.sessionId) return;
    addUserMessage(display || text);
    runTurn("/api/chat", { session_id: state.sessionId, message: text, context });
  }

  function resolveConfirm(pendingId, approve) {
    if (state.busy) return;
    const card = document.querySelector(`[data-pending="${pendingId}"]`);
    if (card) card.querySelectorAll("button").forEach((b) => (b.disabled = true));
    runTurn("/api/confirm", { session_id: state.sessionId, pending_id: pendingId, approve });
  }

  // ── Cards ─────────────────────────────────────────────────────────────────
  function cardShell(title, sub) {
    const card = el("div", "card");
    const head = el("div", "card-head");
    head.append(el("div", "card-title", title));
    if (sub) head.append(el("div", "card-sub", sub));
    card.append(head);
    return card;
  }

  const INACTIVE = { cancelled: "Cancelled", rescheduled: "Moved", rejected: "Declined" };

  function bookingRow(it) {
    const inactive = INACTIVE[it.status];
    const row = el("div", "bk" + (it.is_past || inactive ? " past" : ""));
    const time = el("div", "bk-time");
    const [s, e] = (it.time_label || "").split(" – ");
    time.append(el("b", "", it.start_label || s || ""), el("span", "", e ? `to ${e}` : ""));
    const main = el("div", "bk-main");
    const title = el("div", "bk-title", it.title);
    if (it.is_now) title.append(el("span", "badge now", "Now"));
    if (it.status === "pending") title.append(el("span", "badge pending", "Unconfirmed"));
    if (inactive) title.append(el("span", "badge off", inactive));
    main.append(title);
    if (it.people && it.people.length) main.append(el("div", "bk-people", "with " + it.people.join(", ")));
    const actions = el("div", "bk-actions");
    if (it.meeting_url && !it.is_past && !inactive) {
      const a = el("a", "btn small", "Join");
      a.href = it.meeting_url; a.target = "_blank"; a.rel = "noopener noreferrer";
      actions.append(a);
    }
    if (!it.is_past && !inactive) {
      const r = el("button", "btn small", "Reschedule");
      r.type = "button";
      r.onclick = () => prefillReschedule(it);
      const c = el("button", "btn small", "Cancel");
      c.type = "button";
      c.onclick = () => quickCancel(it);
      actions.append(r, c);
    }
    row.append(time, main, actions);
    return row;
  }

  function renderBookings(card) {
    const n = (card.items || []).length;
    const shell = cardShell(card.title, n ? `${n} meeting${n === 1 ? "" : "s"}` : card.subtitle);
    if (!n) { shell.append(el("div", "card-empty", "Nothing scheduled — your calendar is clear.")); return shell; }
    let lastDate = null;
    for (const it of card.items) {
      if (card.multi_day && it.date !== lastDate) {
        shell.append(el("div", "day-label", it.day_label === it.day_full ? it.day_full : `${it.day_label} · ${it.day_full}`));
        lastDate = it.date;
      }
      shell.append(bookingRow(it));
    }
    return shell;
  }

  function renderSlots(card) {
    const shell = cardShell(card.title, card.minutes ? `${card.minutes} min · tap a time` : null);
    if (card.empty || !(card.days || []).length) {
      shell.append(el("div", "card-empty", "No open times found."));
      return shell;
    }
    for (const d of card.days) {
      const row = el("div", "slot-day");
      const label = el("div", "slot-day-label", d.label);
      if (d.label !== d.full) label.append(el("span", "", d.full));
      const chips = el("div", "chips");
      const LIMIT = 10;
      d.slots.forEach((s, i) => {
        const chip = el("button", "chip", s.label);
        chip.type = "button";
        if (i >= LIMIT) chip.hidden = true;
        chip.onclick = () => pickSlot(card, d, s);
        chips.append(chip);
      });
      if (d.slots.length > LIMIT) {
        const more = el("button", "chip more", `+${d.slots.length - LIMIT} more`);
        more.type = "button";
        more.onclick = () => { chips.querySelectorAll(".chip[hidden]").forEach((c) => (c.hidden = false)); more.remove(); };
        chips.append(more);
      }
      row.append(label, chips);
      shell.append(row);
    }
    return shell;
  }

  function renderReceipt(card) {
    const shell = el("div", "card");
    const r = el("div", `receipt ${card.status || ""}`);
    const icon = { booked: "✓", rescheduled: "✓", cancelled: "✓", pending: "…", failed: "!" }[card.status] || "✓";
    r.append(el("div", "receipt-icon", icon));
    const body = el("div", "");
    body.append(el("div", "receipt-title", card.title));
    for (const line of card.lines || []) if (line) body.append(el("div", "receipt-lines", line));
    if (card.url) {
      const a = el("a", "", "Meeting link ↗");
      a.href = card.url; a.target = "_blank"; a.rel = "noopener noreferrer";
      body.append(a);
    }
    r.append(body);
    shell.append(r);
    return shell;
  }

  function renderCard(card) {
    if (card.kind === "bookings") return renderBookings(card);
    if (card.kind === "slots") return renderSlots(card);
    if (card.kind === "result") return renderReceipt(card);
    return el("div");
  }

  function renderConfirm(ev) {
    const actions = ev.actions || [];
    const allCancel = actions.every((a) => a.verb === "Cancel");
    const title = actions.length > 1 ? `Confirm ${actions.length} changes`
      : { Book: "Confirm booking", Reschedule: "Confirm new time", Cancel: "Confirm cancellation" }[actions[0]?.verb] || "Confirm";
    const shell = cardShell(title, null);
    shell.classList.add("confirm");
    shell.dataset.pending = ev.pending_id;
    for (const a of actions) {
      const row = el("div", "confirm-action");
      row.append(el("div", "verb" + (a.danger ? " danger" : ""), a.verb));
      const body = el("div", "");
      body.append(el("div", "confirm-title", a.title));
      const ul = el("ul", "confirm-lines");
      (a.lines || []).forEach((line, i) => {
        const isNote = i === a.lines.length - 1 && /will (be|get)|emailed|notified/i.test(line);
        ul.append(el("li", isNote ? "note" : "", line));
      });
      body.append(ul);
      row.append(body);
      shell.append(row);
    }
    const foot = el("div", "confirm-foot");
    const no = el("button", "btn", allCancel ? "Keep it" : "Not now");
    no.type = "button";
    no.onclick = () => resolveConfirm(ev.pending_id, false);
    const yesLabel = actions.length > 1 ? "Confirm all"
      : { Book: "Book it", Reschedule: "Move it", Cancel: "Cancel meeting" }[actions[0]?.verb] || "Confirm";
    const yes = el("button", "btn " + (allCancel ? "danger" : "primary"), yesLabel);
    yes.type = "button";
    yes.onclick = () => resolveConfirm(ev.pending_id, true);
    foot.append(no, yes);
    shell.append(foot);
    // Focus stays in the composer so the user can just type "yes" or "make it 4pm".
    return shell;
  }

  function markConfirm(pendingId, approved) {
    const card = document.querySelector(`[data-pending="${pendingId}"]`);
    if (!card) return;
    const foot = card.querySelector(".confirm-foot");
    if (foot) foot.remove();
    card.append(el("div", "confirm-state" + (approved ? " ok" : ""), approved ? "✓ Approved" : "Not done — nothing was changed."));
    if (state.pendingId === pendingId) state.pendingId = null;
  }

  // ── Quick actions ─────────────────────────────────────────────────────────
  function prefillReschedule(it) {
    ui.input.value = `Move “${it.title}” (${it.day_full}, ${it.start_label}) to `;
    state.nextContext = `booking uid: ${it.uid}`;
    autosize();
    ui.input.focus();
    ui.input.setSelectionRange(ui.input.value.length, ui.input.value.length);
  }

  function quickCancel(it) {
    send(`Cancel “${it.title}” on ${it.day_full} at ${it.start_label}`, { context: `booking uid: ${it.uid}` });
  }

  function pickSlot(card, day, slot) {
    if (card.reschedule_uid) {
      send(`Move it to ${day.full} at ${slot.label}`, { context: `booking uid: ${card.reschedule_uid}; new start: ${slot.value}` });
    } else {
      send(`Let's do ${day.full} at ${slot.label}`, { context: `event type id: ${card.event_type_id}; slot: ${slot.value}` });
    }
  }

  // ── Agenda sidebar ────────────────────────────────────────────────────────
  async function loadAgenda() {
    if (!state.sessionId) return;
    if (!ui.agendaBody.children.length) {
      ui.agendaBody.innerHTML = '<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>';
    }
    try {
      const data = await api(`/api/agenda?session_id=${encodeURIComponent(state.sessionId)}&days=7`);
      renderAgenda(data);
    } catch (err) {
      if (err.status === 404) { await createSession(); return loadAgenda(); }
      ui.agendaMeta.textContent = "Couldn't load your calendar";
      ui.agendaBody.innerHTML = "";
      ui.agendaBody.append(el("div", "ag-empty", err.message));
    }
  }

  function renderAgenda(data) {
    const days = data.days || [];
    ui.agendaMeta.textContent = data.count ? `${data.count} meeting${data.count === 1 ? "" : "s"}` : "Nothing booked";
    ui.agendaBody.innerHTML = "";
    if (!days.length) {
      ui.agendaBody.append(el("div", "ag-empty", "Your week is wide open. ✨"));
      return;
    }
    for (const d of days) {
      const group = el("div", "ag-day");
      const label = el("div", "ag-day-label", d.label);
      if (d.label !== d.full) label.append(el("span", "", d.full));
      group.append(label);
      for (const it of d.items) {
        const item = el("div", "ag-item" + (it.is_past ? " past" : "") + (it.status === "pending" ? " pending" : ""));
        item.tabIndex = 0;
        item.setAttribute("role", "button");
        item.append(el("div", "ag-time", it.time_label + (it.is_now ? " · now" : "")));
        item.append(el("div", "ag-title", it.title));
        if (it.people && it.people.length) item.append(el("div", "ag-people", it.people.join(", ")));
        const actions = el("div", "ag-actions");
        if (it.meeting_url) {
          const a = el("a", "btn small", "Join");
          a.href = it.meeting_url; a.target = "_blank"; a.rel = "noopener noreferrer";
          actions.append(a);
        }
        if (!it.is_past) {
          const r = el("button", "btn small", "Reschedule");
          r.type = "button";
          r.onclick = (e) => { e.stopPropagation(); closeMobileAgenda(); prefillReschedule(it); };
          const c = el("button", "btn small", "Cancel");
          c.type = "button";
          c.onclick = (e) => { e.stopPropagation(); closeMobileAgenda(); quickCancel(it); };
          actions.append(r, c);
        }
        item.append(actions);
        const toggle = () => {
          ui.agendaBody.querySelectorAll(".ag-item.open").forEach((n) => n !== item && n.classList.remove("open"));
          item.classList.toggle("open");
        };
        item.onclick = toggle;
        item.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } };
        group.append(item);
      }
      ui.agendaBody.append(group);
    }
  }

  const isNarrow = () => window.matchMedia("(max-width: 980px)").matches;
  function closeMobileAgenda() { ui.app.classList.remove("agenda-open"); }
  ui.toggleAgenda.onclick = () => {
    if (isNarrow()) ui.app.classList.toggle("agenda-open");
    else ui.app.classList.toggle("agenda-hidden");
  };
  ui.refreshAgenda.onclick = () => loadAgenda();

  // ── Session & boot ────────────────────────────────────────────────────────
  async function createSession() {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const data = await api("/api/session", { method: "POST", body: { timezone: tz } });
    state.sessionId = data.session_id;
    state.user = data.user;
    state.tz = data.timezone;
    state.pendingId = null;
    setHint();
    ui.tzPill.textContent = (data.timezone || "").replace(/_/g, " ");
    const name = (data.user && data.user.name) || "";
    if (data.user && data.user.avatar_url) {
      ui.avatar.style.backgroundImage = `url("${data.user.avatar_url.replace(/"/g, "")}")`;
      ui.avatar.textContent = "";
    } else {
      ui.avatar.textContent = name.split(/\s+/).map((p) => p[0] || "").join("").slice(0, 2).toUpperCase();
    }
    ui.avatar.title = name;
    return data;
  }

  function renderWelcome() {
    const h = new Date().getHours();
    const part = h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
    const first = ((state.user && state.user.name) || "").split(/\s+/)[0];
    ui.greeting.textContent = first ? `${part}, ${first}` : part;
    ui.suggestions.innerHTML = "";
    for (const s of suggestions()) {
      const b = el("button", "suggestion");
      b.type = "button";
      b.append(el("small", "", s.k), document.createTextNode(s.t));
      b.onclick = () => send(s.t);
      ui.suggestions.append(b);
    }
  }

  ui.newChat.onclick = async () => {
    if (state.busy || !state.sessionId) return;
    try { await api("/api/reset", { method: "POST", body: { session_id: state.sessionId } }); }
    catch (err) { if (err.status === 404) await createSession(); }
    state.pendingId = null;
    state.nextContext = null;
    setHint();
    ui.thread.innerHTML = "";
    ui.thread.append(ui.welcome);
    renderWelcome();
    ui.input.focus();
  };

  async function boot() {
    autosize();
    if (isNarrow()) ui.app.classList.remove("agenda-open");
    let health;
    try { health = await api("/api/health"); }
    catch (err) { health = { ok: false, config_error: "Can't reach the calbot server." }; }
    if (!health.ok) {
      ui.setupError.textContent = health.config_error || "The app isn't configured yet.";
      ui.setup.hidden = false;
      return;
    }
    try {
      await createSession();
    } catch (err) {
      ui.setupError.textContent = `Couldn't connect to cal.com: ${err.message}`;
      ui.setup.hidden = false;
      return;
    }
    renderWelcome();
    loadAgenda();
    state.agendaTimer = setInterval(loadAgenda, 120000);
    ui.input.focus();
  }

  boot();
})();
