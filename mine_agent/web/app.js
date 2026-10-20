"use strict";
/* Mine-Subsidence Early-Warning console. No inline scripts/styles (strict CSP); all dynamic text is escaped. */
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const PERMS = { viewer: ["read"], operator: ["read", "ack", "ask"], admin: ["read", "ack", "ask", "admin", "ingest"], gateway: ["ingest"] };
const ZONE_COLORS = ["#0b5cad", "#d62839", "#1f9d55", "#6b4fbb", "#e8710a"];
const state = { token: null, role: null, user: null, cfg: {}, tab: "dash", timer: null };

function toast(text) {
  const t = $("toast");
  t.textContent = text;
  t.classList.remove("hidden");
  clearTimeout(toast.h);
  toast.h = setTimeout(() => t.classList.add("hidden"), 3500);
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = "Bearer " + state.token;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, { method: opts.method || "GET", headers, body: opts.body === undefined ? undefined : JSON.stringify(opts.body) });
  const type = res.headers.get("content-type") || "";
  const data = type.includes("json") ? await res.json() : await res.text();
  if (!res.ok) {
    if (res.status === 401 && state.token) { signOut("Session expired - please sign in again."); }
    let detail = data && data.detail !== undefined ? data.detail : data;
    if (typeof detail !== "string") detail = JSON.stringify(detail);
    throw new Error(`${res.status}: ${detail}`);
  }
  return data;
}

const can = (perm) => (PERMS[state.role] || []).includes(perm);
const fmtTime = (iso) => (iso ? new Date(iso).toLocaleString() : "-");
const lvl = (l) => esc(l || "UNKNOWN");

/* ------------------------------------------------------------------ auth */
$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginMsg").textContent = "";
  try {
    const r = await api("/auth/token", { method: "POST", body: { username: $("u").value.trim(), password: $("p").value } });
    state.token = r.access_token; state.role = r.role; state.user = $("u").value.trim();
    $("p").value = "";
    showApp();
  } catch (err) { $("loginMsg").textContent = err.message; }
});

function signOut(msg) {
  if (state.token) api("/auth/logout", { method: "POST" }).catch(() => {});
  state.token = null; state.role = null;
  clearInterval(state.timer);
  $("appView").classList.add("hidden"); $("whoBox").classList.add("hidden"); $("loginView").classList.remove("hidden");
  $("loginMsg").textContent = msg || "";
}
$("logoutBtn").addEventListener("click", () => signOut(""));

function showApp() {
  $("loginView").classList.add("hidden"); $("appView").classList.remove("hidden"); $("whoBox").classList.remove("hidden");
  $("whoName").textContent = state.user; $("whoRole").textContent = state.role;
  document.querySelectorAll("#tabs button[data-perm]").forEach((b) => b.classList.toggle("hidden", !can(b.dataset.perm)));
  if (!can("read")) { $("appView").classList.add("hidden"); $("loginMsg").textContent = "This role cannot use the console (no read permission)."; $("loginView").classList.remove("hidden"); return; }
  selectTab("dash");
  clearInterval(state.timer);
  state.timer = setInterval(() => { if (state.tab === "dash") loadDash(); if (state.tab === "alerts") loadAlerts(); }, 15000);
}

/* ------------------------------------------------------------------ tabs */
document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => selectTab(b.dataset.tab)));
function selectTab(name) {
  state.tab = name;
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + name));
  ({ dash: loadDash, alerts: loadAlerts, admin: loadAdmin, ask: initAsk }[name] || (() => {}))();
}

/* ------------------------------------------------------------- dashboard */
async function loadDash() {
  try {
    const [zones, sensors] = await Promise.all([api("/zones"), api("/sensors/health")]);
    $("zones").innerHTML = zones.zones.map(zoneCard).join("");
    document.querySelectorAll(".bar > span[data-w]").forEach((s) => { s.style.width = s.dataset.w + "%"; });
    $("sensors").innerHTML = sensorTable(sensors.sensors);
    $("refreshInfo").textContent = "Updated " + new Date().toLocaleTimeString();
    drawChart(zones.zones);
  } catch (err) { toast(err.message); }
}
function zoneCard(z) {
  const known = z.level !== "UNKNOWN";
  const list = (arr, empty) => (arr && arr.length ? "<ul>" + arr.map((x) => `<li>${esc(x)}</li>`).join("") + "</ul>" : `<div class="muted small">${empty}</div>`);
  return `<div class="card zone L-${lvl(z.level)}">
    <div class="row between"><b>${esc(z.name)}</b><span class="badge L-${lvl(z.level)}">${lvl(z.level)}</span></div>
    <div class="lvl">${known ? "Score " + esc(z.score) + " / 100" : "No data yet"}</div>
    ${known ? `<div class="bar L-${lvl(z.level)}"><span data-w="${Math.min(100, Math.max(0, z.score))}"></span></div>
    <div class="muted small">Confidence ${Math.round(z.confidence * 100)}% &middot; as of ${esc(fmtTime(z.as_of))}</div>
    <h4>Reasons</h4>${list(z.reasons, "none")}
    ${z.flags && z.flags.length ? "<h4>Flags</h4>" + list(z.flags, "") : ""}
    ${z.exposed_assets && z.exposed_assets.length ? "<h4>Exposed assets</h4>" + list(z.exposed_assets, "") : ""}`
    : '<div class="muted">Use <b>Admin &amp; demo</b> &rarr; <i>Advance</i> to feed sensor data.</div>'}
  </div>`;
}
function sensorTable(rows) {
  return "<table><tr><th>Sensor</th><th>Type</th><th>Zone</th><th>Last seen</th><th>Silent for</th></tr>" +
    rows.map((s) => {
      const mins = s.minutes_since;
      const silent = mins === null ? "never" : mins < 90 ? Math.round(mins) + " min" : (mins / 60).toFixed(1) + " h";
      const stale = mins !== null && mins > 180;
      return `<tr><td>${esc(s.sensor_id)}</td><td>${esc(s.type)}</td><td>${esc(s.zone_id)}</td><td>${esc(fmtTime(s.last_seen))}</td><td>${stale ? '<span class="badge L-ORANGE">' + silent + " - STALE</span>" : silent}</td></tr>`;
    }).join("") + "</table>";
}
async function drawChart(zones) {
  const series = [];
  for (const z of zones) {
    try { series.push({ id: z.zone_id, name: z.name, pts: (await api(`/zones/${encodeURIComponent(z.zone_id)}/history?limit=400`)).history }); } catch { /* ignore */ }
  }
  const all = series.flatMap((s) => s.pts.map((p) => new Date(p.as_of).getTime()));
  if (!all.length) { $("chart").innerHTML = '<div class="muted">No assessments yet.</div>'; $("legend").innerHTML = ""; return; }
  const W = 900, H = 260, L = 36, R = 10, T = 10, B = 24;
  const t0 = Math.min(...all), t1 = Math.max(...all, t0 + 1);
  const x = (t) => L + ((t - t0) / (t1 - t0)) * (W - L - R);
  const y = (v) => T + (1 - v / 100) * (H - T - B);
  let svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Risk score timeline per zone">`;
  [[0, "#1f9d55"], [25, "#d9a400"], [50, "#e8710a"], [75, "#d62839"]].forEach(([v, c]) => {
    svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="${c}" stroke-opacity=".35" stroke-dasharray="4 4"/><text x="2" y="${y(v) + 4}">${v}</text>`;
  });
  svg += `<text x="${L}" y="${H - 6}">${esc(new Date(t0).toLocaleString())}</text><text x="${W - R}" y="${H - 6}" text-anchor="end">${esc(new Date(t1).toLocaleString())}</text>`;
  series.forEach((s, i) => {
    const c = ZONE_COLORS[i % ZONE_COLORS.length];
    const d = s.pts.map((p, k) => (k ? "L" : "M") + x(new Date(p.as_of).getTime()).toFixed(1) + " " + y(p.score).toFixed(1)).join(" ");
    svg += `<path d="${d}" fill="none" stroke="${c}" stroke-width="2"/>`;
  });
  $("chart").innerHTML = svg + "</svg>";
  $("legend").innerHTML = series.map((s, i) => `<span><i class="c${i}" data-c="${ZONE_COLORS[i % ZONE_COLORS.length]}"></i>${esc(s.name)}</span>`).join("") +
    '<span class="muted">Bands: 25 yellow &middot; 50 orange &middot; 75 red</span>';
  document.querySelectorAll("#legend i[data-c]").forEach((i) => { i.style.background = i.dataset.c; });
}
$("refreshBtn").addEventListener("click", loadDash);

/* ---------------------------------------------------------------- alerts */
$("alertFilter").addEventListener("change", loadAlerts);
async function loadAlerts() {
  try {
    const f = $("alertFilter").value;
    const alerts = await api("/alerts?limit=100" + (f ? "&status=" + encodeURIComponent(f) : ""));
    $("alerts").innerHTML = alerts.length ? alerts.map(alertCard).join("") : '<div class="card muted">No alerts yet. Advance the demo scenario to raise some.</div>';
    document.querySelectorAll("button[data-ack]").forEach((b) => b.addEventListener("click", () => ackAlert(b.dataset.ack, b)));
  } catch (err) { toast(err.message); }
}
function alertCard(a) {
  const open = a.status === "PENDING_ACK" || a.status === "ESCALATED";
  const deliveries = (a.deliveries || []).map((d) => `<tr><td>${esc(d.channel)}</td><td>${esc(d.recipient)}</td><td>${d.ok ? "delivered" : "FAILED"}</td><td>${esc(d.via)}${d.via !== d.channel ? " (fail-over)" : ""}</td><td>${esc(d.attempts)}</td></tr>`).join("");
  return `<div class="card alert L-${lvl(a.level)}">
    <div class="row between wrap"><div><span class="badge L-${lvl(a.level)}">${lvl(a.level)}</span> <span class="badge S-${esc(a.status)}">${esc(a.status)}</span>
      <b> ${esc(a.kind)} &middot; ${esc(a.zone_id)}</b>${a.sensor_id ? " &middot; " + esc(a.sensor_id) : ""}</div>
      <span class="muted small">${esc(a.alert_id)} &middot; ${esc(fmtTime(a.created_at))}</span></div>
    <div class="msgtext">${esc(a.message)}</div>
    <div class="muted small">Message source: ${esc(a.message_source)}${a.escalation_tier ? " &middot; escalation tier " + esc(a.escalation_tier) : ""}${a.ack_deadline && open ? " &middot; ack deadline " + esc(fmtTime(a.ack_deadline)) : ""}${a.ack_by ? " &middot; acknowledged by " + esc(a.ack_by) : ""}</div>
    ${a.actions && a.actions.length ? "<h4>Required actions</h4><ul>" + a.actions.map((x) => `<li>${esc(x)}</li>`).join("") + "</ul>" : ""}
    ${a.citations && a.citations.length ? '<div class="small"><b>Procedure citations:</b> ' + a.citations.map(esc).join("; ") + "</div>" : ""}
    ${deliveries ? '<details><summary>Delivery log (' + a.deliveries.length + ")</summary><table><tr><th>Channel</th><th>Recipient</th><th>Result</th><th>Delivered via</th><th>Attempts</th></tr>" + deliveries + "</table></details>" : ""}
    ${open && can("ack") ? `<p><button data-ack="${esc(a.alert_id)}">Acknowledge</button></p>` : ""}
  </div>`;
}
async function ackAlert(id, btn) {
  btn.disabled = true;
  try { await api(`/alerts/${encodeURIComponent(id)}/ack`, { method: "POST", body: { note: "Acknowledged from web console" } }); toast("Alert acknowledged"); loadAlerts(); }
  catch (err) { toast(err.message); btn.disabled = false; }
}

/* ------------------------------------------------------------ procedures */
$("procForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const body = { query: $("procQ").value.trim(), top_k: 4 };
    if ($("procLevel").value) body.level = $("procLevel").value;
    const r = await api("/procedures/search", { method: "POST", body });
    $("procResults").innerHTML = r.results.length ? r.results.map((x) => `<div class="card"><b>${esc((x.citation || "") + (x.title ? " - " + x.title : ""))}</b>
      <span class="muted small"> score ${esc(x.score !== undefined ? Number(x.score).toFixed(3) : "")}</span><div class="msgtext">${esc(x.text || x.content || JSON.stringify(x))}</div></div>`).join("") : '<div class="card muted">No matching procedure.</div>';
  } catch (err) { toast(err.message); }
});

/* ------------------------------------------------------------- assistant */
function initAsk() {
  if ($("askExamples").childElementCount) return;
  ["What is the current risk across the mine?", "Which sensors have stopped reporting?", "What should I do for a RED alert in Panel B?", "Show me the recent alerts"].forEach((q) => {
    const b = document.createElement("button"); b.type = "button"; b.textContent = q;
    b.addEventListener("click", () => { $("askQ").value = q; $("askForm").requestSubmit(); });
    $("askExamples").appendChild(b);
  });
}
$("askForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("askResult").innerHTML = '<div class="card muted">Thinking...</div>';
  try {
    const r = await api("/assistant/ask", { method: "POST", body: { question: $("askQ").value.trim() } });
    $("askResult").innerHTML = `<div class="card"><span class="badge L-UNKNOWN">mode: ${esc(r.mode)}</span><div class="msgtext">${esc(r.answer)}</div>
      <details><summary>Tool calls (${(r.tool_calls || []).length})</summary><pre class="pre">${esc(JSON.stringify(r.tool_calls, null, 2))}</pre></details></div>`;
  } catch (err) { $("askResult").innerHTML = ""; toast(err.message); }
});

/* ----------------------------------------------------------------- admin */
function table(rows, cols) {
  if (!rows.length) return '<div class="muted">(empty)</div>';
  return "<table><tr>" + cols.map((c) => `<th>${esc(c[0])}</th>`).join("") + "</tr>" +
    rows.map((r) => "<tr>" + cols.map((c) => `<td>${esc(c[1](r))}</td>`).join("") + "</tr>").join("") + "</table>";
}
async function loadAdmin() {
  const safe = (p) => api(p).catch((e) => ({ __err: e.message }));
  const [demo, status, outbox, audit, calls, dlq, metrics] = await Promise.all([
    safe("/admin/demo/state"), safe("/admin/status"), safe("/admin/outbox?limit=40"), safe("/admin/audit?limit=40"),
    safe("/admin/tool-calls"), safe("/admin/dlq"), safe("/metrics")]);
  $("demoState").textContent = demo.__err ? demo.__err : `Scenario position: hour ${demo.batches_sent} of ${demo.batches_total} (day ${demo.scenario_day})${demo.finished ? " - finished" : ""}`;
  $("status").textContent = status.__err || JSON.stringify(status, null, 2);
  $("outbox").innerHTML = outbox.__err || table(outbox, [["Time", (r) => new Date(r.ts * 1000).toLocaleTimeString()], ["Channel", (r) => r.channel], ["Recipient", (r) => r.recipient], ["Message", (r) => String(r.message).slice(0, 140)]]);
  $("audit").innerHTML = audit.__err || table(audit, [["Time", (r) => new Date(r.ts).toLocaleTimeString()], ["Kind", (r) => r.kind], ["Actor", (r) => r.actor]]);
  $("toolcalls").innerHTML = calls.__err || table(Array.isArray(calls) ? calls.slice(-40).reverse() : [], [["Tool", (r) => r.tool || r.name || ""], ["Caller", (r) => r.caller || ""], ["Outcome", (r) => (r.outcome || "")]]);
  $("dlq").innerHTML = dlq.__err || table(dlq, [["Topic", (r) => r.topic], ["Handler", (r) => r.handler], ["Error", (r) => r.error], ["Failed at", (r) => r.failed_at]]);
  $("metrics").textContent = metrics.__err || metrics;
}
document.querySelectorAll("button[data-adv]").forEach((b) => b.addEventListener("click", () => demoAdvance(Number(b.dataset.adv), b)));
async function demoAdvance(hours, btn) {
  btn.disabled = true; $("demoMsg").className = "msg"; $("demoMsg").textContent = "Processing " + hours + " h of sensor data through the agents...";
  try {
    const r = await api("/admin/demo/advance", { method: "POST", body: { hours } });
    $("demoMsg").className = "msg ok"; $("demoMsg").textContent = `Ingested ${r.advanced_hours} h (${r.readings_accepted} readings accepted, ${r.readings_rejected} rejected). Position: hour ${r.batches_sent}/${r.batches_total}.`;
    loadAdmin();
  } catch (err) { $("demoMsg").className = "msg"; $("demoMsg").textContent = err.message; }
  btn.disabled = false;
}
$("resetBtn").addEventListener("click", async () => {
  if (!confirm("Delete all readings, assessments and alerts (audit log is kept)?")) return;
  try { const r = await api("/admin/demo/reset", { method: "POST" }); $("demoMsg").className = "msg ok"; $("demoMsg").textContent = "Reset done. Removed " + JSON.stringify(r.wiped); loadAdmin(); }
  catch (err) { $("demoMsg").className = "msg"; $("demoMsg").textContent = err.message; }
});
async function sms(stateName) {
  try { await api("/admin/channels/sms/" + stateName, { method: "POST" }); $("smsMsg").textContent = "SMS gateway is now " + stateName.toUpperCase(); }
  catch (err) { $("smsMsg").textContent = err.message; }
}
$("smsDown").addEventListener("click", () => sms("down"));
$("smsUp").addEventListener("click", () => sms("up"));
$("dlqReplay").addEventListener("click", async () => { try { const r = await api("/admin/dlq/replay", { method: "POST" }); toast("Replay: " + JSON.stringify(r)); loadAdmin(); } catch (err) { toast(err.message); } });

/* ------------------------------------------------------------------ boot */
fetch("/config").then((r) => r.json()).then((c) => { state.cfg = c; $("siteName").textContent = c.site + " · SIH26025 · Group 16" + (c.llm_enabled ? " · Claude ON" : " · rule-based mode"); }).catch(() => {});
