"use strict";
/* Mine-Subsidence Early-Warning console. No inline scripts/styles (strict CSP); all dynamic text is escaped. */
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const PERMS = { viewer: ["read"], operator: ["read", "ack", "ask"], admin: ["read", "ack", "ask", "admin", "ingest"], gateway: ["ingest"] };
const SERIES_COUNT = 5; // matches --s0..--s4 in app.css
const OPEN_STATUSES = ["PENDING_ACK", "ESCALATED"];
const state = { token: null, role: null, user: null, cfg: {}, tab: "dash", timer: null, openAlerts: 0 };

/* --------------------------------------------------------------- helpers */
function toast(text) {
  const t = $("toast");
  t.textContent = text;
  t.classList.remove("hidden");
  clearTimeout(toast.h);
  toast.h = setTimeout(() => t.classList.add("hidden"), 4000);
}
/* Surface an error unless it is the 401 that already sent the user back to the sign-in form. */
const notify = (err) => { if (err.status !== 401) toast(err.message); };

function setBusy(btn, on) { btn.disabled = on; btn.setAttribute("aria-busy", on ? "true" : "false"); }

function formatDetail(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((d) => (d && d.msg ? d.msg : JSON.stringify(d))).join("; ");
  return JSON.stringify(detail);
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = "Bearer " + state.token;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(path, { method: opts.method || "GET", headers, body: opts.body === undefined ? undefined : JSON.stringify(opts.body) });
  } catch {
    throw Object.assign(new Error("Cannot reach the server. Check the connection and try again."), { status: 0 });
  }
  const type = res.headers.get("content-type") || "";
  const data = type.includes("json") ? await res.json() : await res.text();
  if (!res.ok) {
    if (res.status === 401 && state.token) signOut("Session expired - please sign in again.");
    const detail = data && data.detail !== undefined ? data.detail : data;
    throw Object.assign(new Error(formatDetail(detail) || "Request failed (" + res.status + ")"), { status: res.status });
  }
  return data;
}

const can = (perm) => (PERMS[state.role] || []).includes(perm);
const fmtTime = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "-");
const lvl = (l) => esc(l || "UNKNOWN");
const pretty = (s) => esc(String(s ?? "").replace(/_/g, " "));

function showError(el, message, retry) {
  el.innerHTML = `<div class="card errorbox" role="alert"><span>Could not load this view: ${esc(message)}</span><button type="button" class="ghost" data-retry>Retry</button></div>`;
  el.querySelector("[data-retry]").addEventListener("click", retry);
}
const emptyState = (title, hint) => `<div class="card empty"><b>${esc(title)}</b>${esc(hint)}</div>`;

/* ------------------------------------------------------------------ auth */
$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginMsg").textContent = "";
  setBusy($("loginBtn"), true);
  try {
    const r = await api("/auth/token", { method: "POST", body: { username: $("u").value.trim(), password: $("p").value } });
    state.token = r.access_token; state.role = r.role; state.user = $("u").value.trim();
    $("p").value = "";
    showApp();
  } catch (err) { $("loginMsg").textContent = err.message; $("p").select(); }
  setBusy($("loginBtn"), false);
});

function signOut(msg) {
  if (state.token) api("/auth/logout", { method: "POST" }).catch(() => {});
  state.token = null; state.role = null; state.openAlerts = 0;
  clearInterval(state.timer);
  /* drop everything fetched for the previous user so it cannot be read from the page after sign-out */
  ["zones", "chart", "legend", "sensors", "alerts", "procResults", "askResult", "statusLine", "outbox", "audit", "toolcalls", "dlq"].forEach((id) => { $(id).innerHTML = ""; });
  ["status", "metrics", "demoState", "demoMsg", "smsMsg", "refreshInfo", "alertSummary"].forEach((id) => { $(id).textContent = ""; });
  $("alertCount").classList.add("hidden");
  $("appView").classList.add("hidden"); $("whoBox").classList.add("hidden"); $("loginView").classList.remove("hidden");
  $("loginMsg").textContent = msg || "";
  $("u").focus();
}
$("logoutBtn").addEventListener("click", () => signOut(""));

function showApp() {
  $("loginView").classList.add("hidden"); $("appView").classList.remove("hidden"); $("whoBox").classList.remove("hidden");
  $("whoName").textContent = state.user; $("whoRole").textContent = state.role;
  document.querySelectorAll("#tabs button[data-perm]").forEach((b) => b.classList.toggle("hidden", !can(b.dataset.perm)));
  if (!can("read")) { $("appView").classList.add("hidden"); $("loginMsg").textContent = "This role cannot use the console (no read permission)."; $("loginView").classList.remove("hidden"); return; }
  applyDemoAvailability();
  selectTab("dash");
  clearInterval(state.timer);
  state.timer = setInterval(() => {
    if (document.hidden) return;
    if (state.tab === "dash") loadDash(true);
    if (state.tab === "alerts") loadAlerts(true);
  }, 15000);
}

/* ------------------------------------------------------------------ tabs */
const tabButtons = () => [...document.querySelectorAll("#tabs button")].filter((b) => !b.classList.contains("hidden"));
document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => selectTab(b.dataset.tab)));
$("tabs").addEventListener("keydown", (e) => {
  const keys = { ArrowRight: 1, ArrowLeft: -1, Home: "first", End: "last" };
  if (!(e.key in keys)) return;
  const list = tabButtons();
  const i = list.indexOf(document.activeElement);
  if (i < 0) return;
  e.preventDefault();
  const next = keys[e.key] === "first" ? list[0] : keys[e.key] === "last" ? list[list.length - 1] : list[(i + keys[e.key] + list.length) % list.length];
  selectTab(next.dataset.tab); next.focus();
});
function selectTab(name) {
  state.tab = name;
  document.querySelectorAll("#tabs button").forEach((b) => {
    const on = b.dataset.tab === name;
    b.classList.toggle("active", on); b.setAttribute("aria-selected", on ? "true" : "false"); b.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + name));
  ({ dash: loadDash, alerts: loadAlerts, admin: loadAdmin, ask: initAsk, procs: initProcs }[name] || (() => {}))();
}

/* ------------------------------------------------------------- dashboard */
const LEVEL_RANK = { RED: 4, ORANGE: 3, YELLOW: 2, MAINT: 1, GREEN: 0, UNKNOWN: -1 };
const demoOn = () => state.cfg.demo_enabled !== false;

function updateAlertCount(list) {
  state.openAlerts = list.filter((a) => OPEN_STATUSES.includes(a.status)).length;
  const c = $("alertCount");
  c.textContent = state.openAlerts;
  c.setAttribute("aria-label", state.openAlerts + " open alerts");
  c.classList.toggle("hidden", state.openAlerts === 0);
}

async function loadDash(quiet) {
  const zonesEl = $("zones");
  if (!zonesEl.childElementCount) zonesEl.innerHTML = '<div class="card skeleton" aria-hidden="true"></div>'.repeat(3);
  const btn = $("refreshBtn");
  setBusy(btn, true);
  try {
    const [zones, sensors, alerts] = await Promise.all([api("/zones"), api("/sensors/health"), api("/alerts?limit=100").catch(() => null)]);
    if (state.tab !== "dash" || !state.token) return;
    if (alerts) updateAlertCount(alerts);
    const ordered = [...zones.zones].sort((a, b) => (LEVEL_RANK[b.level] ?? -1) - (LEVEL_RANK[a.level] ?? -1) || (b.score || 0) - (a.score || 0));
    zonesEl.innerHTML = ordered.map(zoneCard).join("");
    zonesEl.querySelectorAll(".bar > span[data-w]").forEach((s) => { void s.offsetWidth; s.style.transform = `scaleX(${s.dataset.w / 100})`; });
    $("statusLine").innerHTML = statusLine(zones.zones);
    const review = $("statusLine").querySelector("[data-goto]");
    if (review) review.addEventListener("click", () => selectTab("alerts"));
    $("sensors").innerHTML = sensorTable(sensors.sensors);
    $("refreshInfo").textContent = "Updated " + new Date().toLocaleTimeString([], { timeStyle: "short" });
    drawChart(zones.zones);
  } catch (err) {
    if (!zonesEl.querySelector(".zone")) showError(zonesEl, err.message, () => loadDash());
    else if (!quiet) notify(err);
  }
  setBusy(btn, false);
}
function statusLine(zones) {
  const known = zones.filter((z) => z.level !== "UNKNOWN");
  if (!known.length) return "";
  const worst = [...known].sort((a, b) => LEVEL_RANK[b.level] - LEVEL_RANK[a.level])[0];
  const urgent = LEVEL_RANK[worst.level] >= LEVEL_RANK.ORANGE;
  const n = state.openAlerts;
  const open = n ? ` &middot; ${n} open alert${n === 1 ? "" : "s"} awaiting action` : "";
  const text = urgent ? `${esc(worst.name)} &middot; score ${esc(Math.round(worst.score))}${open}` : (worst.level === "GREEN" ? "All monitored zones are GREEN" : `Highest level: ${lvl(worst.level)} in ${esc(worst.name)}`) + open;
  const goto = n ? '<button type="button" class="secondary" data-goto>Review alerts</button>' : "";
  return `<div class="statusline L-${lvl(worst.level)}" role="status"><span class="badge L-${lvl(worst.level)}">${lvl(worst.level)}</span><span>${text}</span>${goto}</div>`;
}
function zoneCard(z) {
  const known = z.level !== "UNKNOWN";
  const list = (arr, empty) => (arr && arr.length ? "<ul>" + arr.map((x) => `<li>${esc(x)}</li>`).join("") + "</ul>" : `<div class="muted small">${empty}</div>`);
  const hint = can("admin") && demoOn() ? "Use <b>Admin &amp; demo</b> &rarr; <i>Advance</i> to feed sensor data." : "Waiting for the first sensor batch.";
  return `<div class="card zone L-${lvl(z.level)}">
    <div class="row between"><span class="name">${esc(z.name)}</span><span class="badge L-${lvl(z.level)}">${lvl(z.level)}</span></div>
    <div class="lvl${known ? "" : " none"}">${known ? esc(Math.round(z.score)) + " <small>/ 100</small>" : "No data yet"}</div>
    ${known ? `<div class="bar" role="img" aria-label="Risk score ${esc(Math.round(z.score))} out of 100"><span data-w="${Math.min(100, Math.max(0, z.score))}"></span></div>
    <div class="muted small">Confidence ${Math.round(z.confidence * 100)}% &middot; as of ${esc(fmtTime(z.as_of))}</div>
    <h4>Reasons</h4>${list(z.reasons, "None")}
    ${z.flags && z.flags.length ? "<h4>Flags</h4>" + list(z.flags, "") : ""}
    ${z.exposed_assets && z.exposed_assets.length ? "<h4>Exposed assets</h4>" + list(z.exposed_assets, "") : ""}`
    : `<div class="muted small">${hint}</div>`}
  </div>`;
}
function sensorTable(rows) {
  if (!rows.length) return '<div class="muted">No instruments registered.</div>';
  return '<table><thead><tr><th scope="col">Sensor</th><th scope="col">Type</th><th scope="col">Zone</th><th scope="col">Last seen</th><th scope="col">Silent for</th></tr></thead><tbody>' +
    rows.map((s) => {
      const mins = s.minutes_since;
      const silent = mins === null ? "never" : mins < 90 ? Math.round(mins) + " min" : (mins / 60).toFixed(1) + " h";
      const stale = mins === null || mins > 180;
      return `<tr${stale ? ' class="stale"' : ""}><td>${esc(s.sensor_id)}</td><td>${esc(s.type)}</td><td>${esc(s.zone_id)}</td><td>${esc(fmtTime(s.last_seen))}</td><td>${stale ? '<span class="badge L-ORANGE">' + silent + " &middot; stale</span>" : silent}</td></tr>`;
    }).join("") + "</tbody></table>";
}

/* risk timeline: responsive SVG, level bands behind the lines, hover read-out */
const chartState = { series: [] };
const BANDS = [["GREEN", 0, 25], ["YELLOW", 25, 50], ["ORANGE", 50, 75], ["RED", 75, 100]];
async function drawChart(zones) {
  const loaded = await Promise.all(zones.map(async (z, i) => {
    try {
      const h = (await api(`/zones/${encodeURIComponent(z.zone_id)}/history?limit=400`)).history;
      return { id: z.zone_id, name: z.name, k: i % SERIES_COUNT, pts: h.map((p) => ({ t: new Date(p.as_of).getTime(), score: p.score })).sort((a, b) => a.t - b.t) };
    } catch { return null; }
  }));
  chartState.series = loaded.filter(Boolean);
  renderChart();
}
function renderChart() {
  const series = chartState.series;
  const host = $("chart");
  const all = series.flatMap((s) => s.pts.map((p) => p.t));
  if (!all.length) { host.innerHTML = '<div class="muted">No assessments yet.</div>'; $("legend").innerHTML = ""; return; }
  const W = Math.max(280, Math.round(host.clientWidth || 900)), H = W < 520 ? 230 : 290, L = 30, R = 8, T = 8, B = 26;
  const t0 = Math.min(...all), t1 = Math.max(...all, t0 + 1);
  const x = (t) => L + ((t - t0) / (t1 - t0)) * (W - L - R);
  const y = (v) => T + (1 - Math.min(100, Math.max(0, v)) / 100) * (H - T - B);
  const latest = series.map((s) => `${s.name} ${Math.round(s.pts[s.pts.length - 1].score)}`).join(", ");
  let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Risk score timeline per zone. Latest scores: ${esc(latest)}">`;
  BANDS.forEach(([name, lo, hi]) => {
    svg += `<rect class="band-${name}" x="${L}" y="${y(hi)}" width="${W - L - R}" height="${y(lo) - y(hi)}"/><text class="bandlabel" x="${W - R - 6}" y="${y(hi) + 13}" text-anchor="end">${name}</text>`;
  });
  [0, 25, 50, 75, 100].forEach((v) => { svg += `<line class="gridline" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v}</text>`; });
  const ticks = W < 520 ? 3 : 5, fmt = (t) => new Date(t).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  for (let i = 0; i < ticks; i++) {
    const t = t0 + ((t1 - t0) * i) / (ticks - 1);
    svg += `<text x="${x(t)}" y="${H - 6}" text-anchor="${i === 0 ? "start" : i === ticks - 1 ? "end" : "middle"}">${esc(fmt(t))}</text>`;
  }
  /* widest line drawn first so lines that coincide (e.g. several zones at 0) stay visible as nested strokes */
  series.forEach((s, i) => {
    const d = s.pts.map((p, k) => (k ? "L" : "M") + x(p.t).toFixed(1) + " " + y(p.score).toFixed(1)).join(" ");
    const last = s.pts[s.pts.length - 1];
    svg += `<path class="series s${s.k}" d="${d}" stroke-width="${Math.max(1.6, 3.4 - i * 0.7).toFixed(1)}"/><circle class="dot${s.k}" cx="${x(last.t).toFixed(1)}" cy="${y(last.score).toFixed(1)}" r="3.5"/>`;
  });
  svg += `<line class="cursor hidden" id="chartCursor" y1="${T}" y2="${H - B}"/><rect id="chartHit" x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent"/></svg><div class="tip hidden" id="chartTip" role="presentation"></div>`;
  host.innerHTML = svg;
  $("legend").innerHTML = series.map((s) => `<span><i class="k${s.k}"></i>${esc(s.name)}</span>`).join("") + '<span class="muted">Bands: 25 yellow &middot; 50 orange &middot; 75 red</span>';

  const hit = $("chartHit"), cursor = $("chartCursor"), tip = $("chartTip");
  const hide = () => { cursor.classList.add("hidden"); tip.classList.add("hidden"); };
  const nearest = (pts, t) => pts.reduce((best, p) => (Math.abs(p.t - t) < Math.abs(best.t - t) ? p : best), pts[0]);
  hit.addEventListener("pointermove", (e) => {
    const box = host.querySelector("svg").getBoundingClientRect();
    const t = t0 + (((e.clientX - box.left) * (W / box.width) - L) / (W - L - R)) * (t1 - t0);
    const rows = series.map((s) => ({ s, p: nearest(s.pts, t) }));
    const snap = rows.reduce((b, r) => (Math.abs(r.p.t - t) < Math.abs(b.p.t - t) ? r : b), rows[0]).p.t;
    cursor.setAttribute("x1", x(snap)); cursor.setAttribute("x2", x(snap)); cursor.classList.remove("hidden");
    tip.innerHTML = `<b>${esc(fmt(snap))}</b>` + rows.map((r) => `<div><i class="k${r.s.k}"></i>${esc(r.s.name)}: <b>${esc(Math.round(r.p.score))}</b></div>`).join("");
    tip.classList.remove("hidden");
    const tw = tip.offsetWidth, px = (x(snap) * box.width) / W;
    tip.style.left = (px + 14 + tw > box.width ? Math.max(0, px - 14 - tw) : px + 14) + "px";
    tip.style.top = "8px";
  });
  hit.addEventListener("pointerleave", hide);
}
new ResizeObserver(() => { clearTimeout(renderChart.h); renderChart.h = setTimeout(() => { if (state.token && chartState.series.length) renderChart(); }, 120); }).observe($("chart"));
$("refreshBtn").addEventListener("click", () => loadDash());

/* ---------------------------------------------------------------- alerts */
$("alertFilter").addEventListener("change", () => loadAlerts());
async function loadAlerts(quiet) {
  const host = $("alerts");
  if (!host.childElementCount) host.innerHTML = '<div class="card skeleton" aria-hidden="true"></div>';
  try {
    const f = $("alertFilter").value;
    const alerts = await api("/alerts?limit=100" + (f ? "&status=" + encodeURIComponent(f) : ""));
    if (state.tab !== "alerts" || !state.token) return;
    if (!f) updateAlertCount(alerts);
    const open = alerts.filter((a) => OPEN_STATUSES.includes(a.status)).length;
    $("alertSummary").textContent = alerts.length ? `${alerts.length} alert${alerts.length === 1 ? "" : "s"}${open ? " · " + open + " open" : ""}` : "";
    host.innerHTML = alerts.length ? alerts.map(alertCard).join("")
      : emptyState(f ? "No alerts with status " + f.replace(/_/g, " ") : "No alerts yet", f ? "Choose another status to see more." : (can("admin") && demoOn() ? "Advance the demo scenario from Admin & demo to raise some." : "Alerts appear here when a zone's risk rises or an instrument fails."));
    host.querySelectorAll("button[data-ack]").forEach((b) => b.addEventListener("click", () => ackAlert(b.dataset.ack, b)));
  } catch (err) {
    if (!host.querySelector(".alert")) showError(host, err.message, () => loadAlerts());
    else if (!quiet) notify(err);
  }
}
function alertCard(a) {
  const open = OPEN_STATUSES.includes(a.status);
  const deliveries = (a.deliveries || []).map((d) => `<tr><td>${esc(d.channel)}</td><td>${esc(d.recipient)}</td><td>${d.ok ? "delivered" : "<b>FAILED</b>"}</td><td>${esc(d.via)}${d.via !== d.channel ? " (fail-over)" : ""}</td><td>${esc(d.attempts)}</td></tr>`).join("");
  const message = String(a.message ?? "");
  /* the template message ends with "Actions: 1) ... 2) ..." which the Required actions list already shows */
  const split = a.actions && a.actions.length ? message.search(/\s+Actions:\s/) : -1;
  const headline = split > 0 ? message.slice(0, split) : message;
  return `<div class="card alert${open ? " open" : ""}">
    <div class="head"><div class="title"><span class="badge L-${lvl(a.level)}">${lvl(a.level)}</span><span class="badge S-${esc(a.status)}">${pretty(a.status)}</span>
      <b>${pretty(a.kind)} &middot; ${esc(a.zone_id)}${a.sensor_id ? " &middot; " + esc(a.sensor_id) : ""}</b></div>
      <span class="muted small">${esc(a.alert_id)} &middot; ${esc(fmtTime(a.created_at))}</span></div>
    <div class="msgtext">${esc(headline)}</div>
    <div class="muted small">Message source: ${esc(a.message_source)}${a.escalation_tier ? " &middot; escalation tier " + esc(a.escalation_tier) : ""}${a.ack_deadline && open ? " &middot; ack deadline " + esc(fmtTime(a.ack_deadline)) : ""}${a.ack_by ? " &middot; acknowledged by " + esc(a.ack_by) : ""}</div>
    ${a.actions && a.actions.length ? "<h4>Required actions</h4><ul>" + a.actions.map((x) => `<li>${esc(x)}</li>`).join("") + "</ul>" : ""}
    ${a.citations && a.citations.length ? '<div class="small"><b>Procedure citations:</b> ' + a.citations.map(esc).join("; ") + "</div>" : ""}
    ${split > 0 ? `<details><summary>Message as sent</summary><div class="msgtext small">${esc(message)}</div></details>` : ""}
    ${deliveries ? '<details><summary>Delivery log (' + a.deliveries.length + ')</summary><div class="tablewrap"><table><thead><tr><th scope="col">Channel</th><th scope="col">Recipient</th><th scope="col">Result</th><th scope="col">Delivered via</th><th scope="col">Attempts</th></tr></thead><tbody>' + deliveries + "</tbody></table></div></details>" : ""}
    ${open && can("ack") ? `<p class="actions-row"><button type="button" data-ack="${esc(a.alert_id)}">Acknowledge</button></p>` : ""}
  </div>`;
}
async function ackAlert(id, btn) {
  setBusy(btn, true);
  try { await api(`/alerts/${encodeURIComponent(id)}/ack`, { method: "POST", body: { note: "Acknowledged from web console" } }); toast("Alert acknowledged"); loadAlerts(); }
  catch (err) { notify(err); setBusy(btn, false); }
}

/* ------------------------------------------------------------ procedures */
function initProcs() {
  if ($("procExamples").childElementCount) return;
  ["evacuation of haul road", "sensor fault procedure", "ground cracks inspection", "communication protocol"].forEach((q) => {
    const b = document.createElement("button"); b.type = "button"; b.textContent = q;
    b.addEventListener("click", () => { $("procQ").value = q; $("procForm").requestSubmit(); });
    $("procExamples").appendChild(b);
  });
}
$("procForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  setBusy($("procBtn"), true);
  try {
    const body = { query: $("procQ").value.trim(), top_k: 4 };
    if ($("procLevel").value) body.level = $("procLevel").value;
    const r = await api("/procedures/search", { method: "POST", body });
    $("procResults").innerHTML = r.results.length ? r.results.map((x) => `<div class="card"><span class="result-title">${esc((x.citation || "") + (x.title ? " - " + x.title : ""))}</span>
      <span class="muted small"> score ${esc(x.score !== undefined ? Number(x.score).toFixed(3) : "")}</span><div class="msgtext">${esc(x.text || x.content || JSON.stringify(x))}</div></div>`).join("") : emptyState("No matching procedure", "Try different words, or set the level to Any.");
  } catch (err) { notify(err); }
  setBusy($("procBtn"), false);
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
  setBusy($("askBtn"), true);
  $("askResult").innerHTML = '<div class="card muted">Thinking...</div>';
  try {
    const r = await api("/assistant/ask", { method: "POST", body: { question: $("askQ").value.trim() } });
    $("askResult").innerHTML = `<div class="card"><span class="badge L-UNKNOWN">mode: ${esc(r.mode)}</span><div class="msgtext">${esc(r.answer)}</div>
      <details><summary>Tool calls (${(r.tool_calls || []).length})</summary><pre class="pre">${esc(JSON.stringify(r.tool_calls, null, 2))}</pre></details></div>`;
  } catch (err) { $("askResult").innerHTML = ""; notify(err); }
  setBusy($("askBtn"), false);
});

/* ----------------------------------------------------------------- admin */
function table(rows, cols) {
  if (!rows.length) return '<div class="muted">(empty)</div>';
  return "<table><thead><tr>" + cols.map((c) => `<th scope="col">${esc(c[0])}</th>`).join("") + "</tr></thead><tbody>" +
    rows.map((r) => "<tr>" + cols.map((c) => `<td>${esc(c[1](r))}</td>`).join("") + "</tr>").join("") + "</tbody></table>";
}
const errHtml = (msg) => `<div class="muted">${esc(msg)}</div>`;
async function loadAdmin() {
  const safe = (p) => api(p).catch((e) => ({ __err: e.message }));
  const [demo, status, outbox, audit, calls, dlq, metrics] = await Promise.all([
    safe("/admin/demo/state"), safe("/admin/status"), safe("/admin/outbox?limit=40"), safe("/admin/audit?limit=40"),
    safe("/admin/tool-calls"), safe("/admin/dlq"), safe("/metrics")]);
  if (state.tab !== "admin" || !state.token) return;
  $("demoState").textContent = demo.__err ? demo.__err : `Scenario position: hour ${demo.batches_sent} of ${demo.batches_total} (day ${demo.scenario_day})${demo.finished ? " - finished" : ""}`;
  $("status").textContent = status.__err || JSON.stringify(status, null, 2);
  $("outbox").innerHTML = outbox.__err ? errHtml(outbox.__err) : table(outbox, [["Time", (r) => new Date(r.ts * 1000).toLocaleTimeString()], ["Channel", (r) => r.channel], ["Recipient", (r) => r.recipient], ["Message", (r) => String(r.message).slice(0, 140)]]);
  $("audit").innerHTML = audit.__err ? errHtml(audit.__err) : table(audit, [["Time", (r) => new Date(r.ts).toLocaleTimeString()], ["Kind", (r) => r.kind], ["Actor", (r) => r.actor]]);
  $("toolcalls").innerHTML = calls.__err ? errHtml(calls.__err) : table(Array.isArray(calls) ? calls.slice(-40).reverse() : [], [["Tool", (r) => r.tool || r.name || ""], ["Caller", (r) => r.caller || ""], ["Outcome", (r) => (r.outcome || "")]]);
  $("dlq").innerHTML = dlq.__err ? errHtml(dlq.__err) : table(dlq, [["Topic", (r) => r.topic], ["Handler", (r) => r.handler], ["Error", (r) => r.error], ["Failed at", (r) => r.failed_at]]);
  $("metrics").textContent = metrics.__err || metrics;
}
/* the demo endpoints answer 404 unless MINE_DEMO_ENABLED=true: say so up front instead of failing per click */
const demoButtons = () => document.querySelectorAll("button[data-adv], #resetBtn, #smsDown, #smsUp");
function applyDemoAvailability() {
  const on = demoOn();
  demoButtons().forEach((b) => { b.disabled = !on; });
  if (!on) $("demoMsg").textContent = "Demo controls are disabled on this server (set MINE_DEMO_ENABLED=true to enable them).";
}
document.querySelectorAll("button[data-adv]").forEach((b) => b.addEventListener("click", () => demoAdvance(Number(b.dataset.adv), b)));
async function demoAdvance(hours, btn) {
  setBusy(btn, true); $("demoMsg").className = "msg"; $("demoMsg").textContent = "Processing " + hours + " h of sensor data through the agents...";
  try {
    const r = await api("/admin/demo/advance", { method: "POST", body: { hours } });
    $("demoMsg").className = "msg ok"; $("demoMsg").textContent = `Ingested ${r.advanced_hours} h (${r.readings_accepted} readings accepted, ${r.readings_rejected} rejected). Position: hour ${r.batches_sent}/${r.batches_total}.`;
    loadAdmin();
  } catch (err) { $("demoMsg").className = "msg"; $("demoMsg").textContent = err.message; }
  setBusy(btn, false);
}
$("resetBtn").addEventListener("click", async () => {
  if (!confirm("Delete all readings, assessments and alerts (audit log is kept)?")) return;
  try { const r = await api("/admin/demo/reset", { method: "POST" }); $("demoMsg").className = "msg ok"; $("demoMsg").textContent = "Reset done. Removed " + JSON.stringify(r.wiped); loadAdmin(); }
  catch (err) { $("demoMsg").className = "msg"; $("demoMsg").textContent = err.message; }
});
async function sms(stateName) {
  try { await api("/admin/channels/sms/" + stateName, { method: "POST" }); $("smsMsg").className = "muted"; $("smsMsg").textContent = "SMS gateway is now " + stateName.toUpperCase(); }
  catch (err) { $("smsMsg").className = "msg"; $("smsMsg").textContent = err.message; }
}
$("smsDown").addEventListener("click", () => sms("down"));
$("smsUp").addEventListener("click", () => sms("up"));
$("dlqReplay").addEventListener("click", async () => { try { const r = await api("/admin/dlq/replay", { method: "POST" }); toast("Replay: " + JSON.stringify(r)); loadAdmin(); } catch (err) { notify(err); } });

/* ------------------------------------------------------------------ boot */
fetch("/config").then((r) => r.json()).then((c) => {
  state.cfg = c;
  $("siteName").textContent = c.site + " · SIH26025 · Group 16" + (c.llm_enabled ? " · Claude ON" : " · rule-based mode");
  if (state.token) applyDemoAvailability();
}).catch(() => {});
$("u").focus();
