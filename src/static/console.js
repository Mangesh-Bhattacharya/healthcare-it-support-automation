// Live console: REST for the initial snapshot and actions, Server-Sent Events for updates.
// All server text is inserted with textContent, never innerHTML.
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const tickets = new Map();
  let key = sessionStorage.getItem("hcit_key") || "";
  let es = null, backoff = 1000, filter = "active";
  const expanded = new Set();
  const PRI_RANK = { P1: 0, P2: 1, P3: 2, P4: 3 };
  const ACTIVE = new Set(["OPEN", "IN_PROGRESS"]);

  function setConn(state, text) { $("conn").dataset.state = state; $("connText").textContent = text; }

  async function api(path, opts = {}) {
    const r = await fetch(path, { ...opts, headers: { "X-API-Key": key, "content-type": "application/json", ...(opts.headers || {}) } });
    if (r.status === 401) throw Object.assign(new Error("The API key was rejected."), { auth: true });
    if (!r.ok) throw new Error(`Request failed (${r.status})`);
    return r.json();
  }

  // ---------- rendering ----------
  function fmt(sec) {
    const neg = sec < 0; sec = Math.abs(Math.round(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const core = (h ? `${h}:${String(m).padStart(2, "0")}` : `${m}`) + `:${String(s).padStart(2, "0")}`;
    return (neg ? "-" : "") + core;
  }

  function slaCell(t, el) {
    const left = (new Date(t.sla_due) - Date.now()) / 1000;
    const done = !ACTIVE.has(t.status);
    el.querySelector("b").textContent = done ? t.status.replace("_", " ").toLowerCase() : fmt(left);
    el.querySelector("small").textContent = done ? "" : left < 0 ? "past SLA" : "until SLA breach";
    el.classList.toggle("breached", !done && left < 0);
  }

  function render(freshId) {
    const list = $("tickets");
    const rows = [...tickets.values()]
      .filter((t) => filter === "all" || ACTIVE.has(t.status))
      .sort((a, b) => (ACTIVE.has(b.status) - ACTIVE.has(a.status)) || (PRI_RANK[a.priority] - PRI_RANK[b.priority]) || (new Date(a.sla_due) - new Date(b.sla_due)));
    list.replaceChildren(...rows.map((t) => row(t, t.id === freshId)));
    $("empty").hidden = rows.length > 0;
    const active = [...tickets.values()].filter((t) => ACTIVE.has(t.status));
    $("sOpen").textContent = active.length;
    $("sP1").textContent = active.filter((t) => t.priority === "P1").length;
    $("sBreach").textContent = active.filter((t) => new Date(t.sla_due) < Date.now()).length;
    $("sCare").textContent = active.filter((t) => t.patient_care_impact).length;
    $("sQueue").textContent = active.filter((t) => t.ai_triage && t.ai_triage.llm_status === "pending").length;
    const p1 = active.filter((t) => t.priority === "P1").length;
    document.title = (p1 ? `(${p1} P1) ` : "") + "Triage Ward live console";
  }

  function row(t, fresh) {
    const li = $("tplTicket").content.firstElementChild.cloneNode(true);
    li.dataset.id = t.id; li.dataset.pri = t.priority; li.dataset.status = t.status;
    if (fresh) li.classList.add("fresh");
    li.querySelector(".pri").textContent = t.priority;
    li.querySelector(".sum").textContent = `#${t.id} ${t.summary}`;
    const meta = li.querySelector(".meta");
    meta.textContent = `${t.category} · ${t.status.replace("_", " ").toLowerCase()}`;
    if (t.assigned_to) meta.textContent += ` · ${t.assigned_to}`;
    if (t.occurrences > 1) {
      const rep = document.createElement("span"); rep.className = "rep";
      rep.textContent = ` · seen ${t.occurrences} times`; meta.append(rep);
    }
    slaCell(t, li.querySelector(".sla"));
    const ai = li.querySelector(".ai"), tr = t.ai_triage || {};
    if (tr.llm_status === "pending") { ai.classList.add("pending"); ai.textContent = "Rule triage done, local AI triage running"; }
    else if (tr.llm_status === "done") ai.textContent = `AI triage by ${tr.model} on site`;
    else if (tr.llm_status === "unavailable") ai.textContent = "AI model unavailable, rule playbook used";
    else ai.textContent = "Rule playbook";
    li.querySelector(".log").textContent = t.log_entry || "";
    li.querySelector(".cause").textContent = tr.probable_cause ? `Probable cause: ${tr.probable_cause}` : "";
    li.querySelector(".steps").replaceChildren(...(tr.recommended_steps || []).map((s) => {
      const x = document.createElement("li"); x.textContent = s; return x;
    }));
    const btn = li.querySelector(".tmain"), det = li.querySelector(".detail");
    const open = expanded.has(t.id);
    det.hidden = !open; btn.setAttribute("aria-expanded", String(open));
    btn.addEventListener("click", () => {
      expanded.has(t.id) ? expanded.delete(t.id) : expanded.add(t.id);
      det.hidden = !det.hidden; btn.setAttribute("aria-expanded", String(!det.hidden));
    });
    li.querySelectorAll(".actions button").forEach((b) => {
      b.hidden = (b.dataset.act === "IN_PROGRESS" && t.status !== "OPEN") || !ACTIVE.has(t.status);
      b.addEventListener("click", async () => {
        b.disabled = true;
        try { tickets.set(t.id, await api(`/tickets/${t.id}`, { method: "PATCH", body: JSON.stringify({ status: b.dataset.act }) })); render(); }
        catch (e) { b.disabled = false; feed("error", e.message); }
      });
    });
    return li;
  }

  function feed(kind, text) {
    const li = document.createElement("li"); li.dataset.k = kind;
    const tm = document.createElement("time"); tm.textContent = new Date().toLocaleTimeString();
    li.append(tm, document.createTextNode(text));
    const f = $("feed"); f.prepend(li);
    while (f.children.length > 60) f.lastChild.remove();
  }

  // ---------- live stream ----------
  function onEvent(type, handler) { es.addEventListener(type, (m) => handler(JSON.parse(m.data).data)); }

  async function connect() {
    try {
      const [list, tok] = await Promise.all([api("/tickets?limit=500"), api("/stream/token", { method: "POST" })]);
      tickets.clear(); list.forEach((t) => tickets.set(t.id, t)); render();
      es = new EventSource(`/events?token=${encodeURIComponent(tok.token)}`);
      es.addEventListener("ready", () => { backoff = 1000; setConn("live", "Live"); });
      onEvent("ticket.created", (t) => { tickets.set(t.id, t); render(t.id); feed("ticket.created", `New ${t.priority}: ${t.summary}`); });
      onEvent("ticket.enriched", (t) => { tickets.set(t.id, t); render(); feed("ticket.enriched", `AI triage finished for #${t.id}${t.priority === "P1" ? " (P1)" : ""}`); });
      onEvent("ticket.updated", (t) => { tickets.set(t.id, t); render(); feed("ticket.updated", `#${t.id} is now ${t.status.replace("_", " ").toLowerCase()}`); });
      onEvent("ticket.recurred", (d) => { const t = tickets.get(d.id); if (t) { t.occurrences = d.occurrences; render(); } feed("ticket.recurred", `#${d.id} happened again (${d.occurrences} times)`); });
      onEvent("sla.breached", (d) => { render(); feed("sla.breached", `SLA breached on #${d.id} (${d.priority}): ${d.summary}`); });
      es.onerror = () => { es.close(); setConn("retry", "Reconnecting"); setTimeout(connect, backoff); backoff = Math.min(backoff * 2, 30000); };
    } catch (e) {
      if (e.auth) { sessionStorage.removeItem("hcit_key"); showGate(e.message); return; }
      setConn("retry", "Reconnecting"); setTimeout(connect, backoff); backoff = Math.min(backoff * 2, 30000);
    }
  }

  function showGate(msg) { if (es) es.close(); $("app").hidden = true; $("gate").hidden = false; $("gateErr").textContent = msg || ""; setConn("off", "Not connected"); }
  function start() { $("gate").hidden = true; $("app").hidden = false; setConn("retry", "Connecting"); connect(); }

  $("gateForm").addEventListener("submit", (e) => {
    e.preventDefault(); key = $("key").value.trim(); sessionStorage.setItem("hcit_key", key); $("key").value = ""; start();
  });
  document.querySelectorAll(".filter button").forEach((b) => b.addEventListener("click", () => {
    filter = b.dataset.f;
    document.querySelectorAll(".filter button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    render();
  }));
  // SLA clocks tick every second without re-rendering the list.
  setInterval(() => {
    document.querySelectorAll(".ticket").forEach((li) => {
      const t = tickets.get(Number(li.dataset.id)); if (t) slaCell(t, li.querySelector(".sla"));
    });
    const active = [...tickets.values()].filter((t) => ACTIVE.has(t.status));
    $("sBreach").textContent = active.filter((t) => new Date(t.sla_due) < Date.now()).length;
  }, 1000);

  if (key) start();
})();
