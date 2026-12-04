// The dashboard polls /api/state once a second and redraws. No framework, no build step.
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const clock = (t) => (t ? new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }) : "-");
const ago = (s) => (s < 60 ? `${s.toFixed(1)}s` : s < 3600 ? `${Math.floor(s / 60)}m` : `${(s / 3600).toFixed(1)}h`);
let memFile = "index.md";

async function post(url, body) {
  await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  refresh();
}

function render(s) {
  const age = s.now - s.heartbeat;
  const alive = s.heartbeat && age < 10;
  $("pills").innerHTML = [
    `<span class="pill ${alive ? "alive" : "dead"}">${alive ? "&#9679; alive" : "&#9679; no heartbeat"} <b>${s.heartbeat ? ago(age) + " ago" : ""}</b></span>`,
    `<span class="pill">brain <b>${esc(s.brain)}</b></span>`,
    `<span class="pill">up <b>${s.started ? ago(s.now - s.started) : "-"}</b></span>`,
    `<span class="pill">queued <b>${s.counts.queued || 0}</b> &middot; working <b>${s.counts.processing || 0}</b></span>`,
    `<span class="pill">channels <b>${esc(s.channels.join(", "))}</b></span>`,
  ].join("");

  $("conversation").innerHTML = s.conversation.map((m) =>
    `<div class="bubble ${m.dir} src-${esc(m.source)}"><span class="meta">${m.source === "web" ? "you" : esc(m.source)} &middot; ${clock(m.ts)}</span>${esc(m.text)}</div>`
  ).join("") || `<div class="empty">Say something. Try "remind me in 1m to stretch".</div>`;
  $("conversation").scrollTop = 1e9;

  const open = s.approvals.filter((a) => a.status === "pending" || a.status === "parked");
  $("perm-count").textContent = `${open.length} waiting on you`;
  $("approvals").innerHTML = s.approvals.slice(0, 6).map((a) => {
    const live = a.status === "pending" || a.status === "parked";
    return `<div class="card ${live ? "" : "decided"}"><div><b>#${a.id}</b> ${esc(a.tool)} <span class="st ${a.status}">${a.status}</span></div>
      <div class="txt">${esc(a.input)}</div><div class="who">${esc(a.reason)}</div>
      ${live ? `<div class="actions"><button class="ok" data-a="${a.id}" data-v="1">Approve</button><button class="no" data-a="${a.id}" data-v="0">Deny</button></div>` : ""}</div>`;
  }).join("") || `<div class="empty">No approvals yet. Policy rules: ${s.policy.length}.</div>`;

  $("inbox-count").textContent = Object.entries(s.counts).map(([k, v]) => `${v} ${k}`).join(" · ");
  $("inbox").innerHTML = s.inbox.map((m) =>
    `<div class="row"><span class="id">#${m.id}</span><div><div class="who">${esc(m.source)}:${esc(m.sender)} &middot; ${clock(m.created)}${m.attempts > 1 ? ` &middot; attempt ${m.attempts}` : ""}</div><div class="txt">${esc(m.text)}</div></div><span class="st ${m.status}">${m.status}</span></div>`
  ).join("") || `<div class="empty">Empty.</div>`;

  $("timer-count").textContent = `${s.timers.length} active`;
  $("timers").innerHTML = s.timers.map((t) =>
    `<div class="row"><span class="id">#${t.id}</span><div><div class="who">${esc(t.kind)} ${esc(t.kind === "at" ? "" : t.spec)} &middot; next ${clock(t.next_run)} &middot; fired ${t.runs}x</div><div class="txt">${esc(t.prompt)}</div></div><button class="ghost" data-t="${t.id}">cancel</button></div>`
  ).join("") || `<div class="empty">No active timers.</div>`;

  $("outbox-count").textContent = `${s.outbox.length} recent`;
  $("outbox").innerHTML = s.outbox.map((o) =>
    `<div class="row"><span class="id">#${o.id}</span><div><div class="who">&rarr; ${esc(o.channel)}:${esc(o.recipient)} &middot; ${clock(o.created)}${o.attempts > 1 ? ` &middot; ${o.attempts} tries` : ""}</div><div class="txt">${esc(o.text)}</div></div><span class="st ${o.status}">${o.status}</span></div>`
  ).join("") || `<div class="empty">Nothing sent yet.</div>`;

  const files = Object.keys(s.memory);
  if (!files.includes(memFile)) memFile = files[0];
  $("memtabs").innerHTML = files.map((f) => `<span class="tab ${f === memFile ? "on" : ""}" data-f="${esc(f)}">${esc(f)}</span>`).join("");
  $("memory").textContent = s.memory[memFile] || "";

  $("events").innerHTML = s.events.map((e) => {
    const k = e.kind.split(".")[0];
    return `<div class="row"><span class="id">${clock(e.ts)}</span><span class="kind k-${esc(k)}">${esc(e.kind)}</span><span class="txt">${esc(e.summary)}</span></div>`;
  }).join("");
}

async function refresh() {
  try {
    const r = await fetch("/api/state");
    if (r.ok) render(await r.json());
  } catch (e) { /* daemon restarting; try again next tick */ }
}

document.addEventListener("click", (ev) => {
  const t = ev.target;
  if (t.dataset.a) post(`/api/approvals/${t.dataset.a}`, { approve: t.dataset.v === "1" });
  if (t.dataset.t) post(`/api/timers/${t.dataset.t}/cancel`);
  if (t.dataset.f) { memFile = t.dataset.f; refresh(); }
});
$("send").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const text = $("text").value.trim();
  if (text) { $("text").value = ""; post("/api/send", { text }); }
});
refresh();
setInterval(refresh, 1000);
