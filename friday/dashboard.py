"""Browser dashboard for FRIDAY: the trading-desk layout from the app window.

One page drives both flavours:
- ``write()`` generates a standalone ``dashboard.html`` snapshot (JS renders
  the embedded snapshot, then reloads every 60s) — ``python main.py dashboard``.
- ``python main.py serve`` serves the same page live at ``/``: JS polls
  ``/snapshot`` every 5s and the command box posts to ``/command``.

Rendering is data-driven from the ``ui`` dict in ``friday/viewmodel.py`` —
the same pre-formatted rows the tkinter app window shows, so the browser
and the app never disagree.
"""

from __future__ import annotations

import json

from .config import Config
from .db import DB
from .heartbeat import is_alive


def render_page(snapshot: dict | None, live: bool = False) -> str:
    """Full dashboard HTML. ``live=True`` polls the API instead of showing
    the embedded snapshot (used by the ``serve`` server at GET /)."""
    data = json.dumps(snapshot, default=str) if snapshot is not None else "null"
    data = data.replace("</", "<\\/")  # never break out of the <script> tag
    return (TEMPLATE
            .replace("__FRIDAY_DATA__", data)
            .replace("__FRIDAY_LIVE__", "true" if live else "false"))


def write(cfg: Config, db: DB, engine) -> str:
    """Regenerate dashboard.html and return a short status message."""
    from .api import LocalSource

    snap = LocalSource(cfg, db, engine, live=is_alive(db)).snapshot()
    html = render_page(snap, live=False)
    with open("dashboard.html", "w", encoding="utf-8") as f:
        f.write(html)
    return "dashboard.html written"


TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FRIDAY dashboard</title>
<style>
  :root{
    --bg:#14171c; --panel:#1b1f27; --panel2:#232936; --track:#20252f;
    --line:#2c3342; --text:#e8ecf2; --muted:#9aa6b8;
    --cyan:#38bdf0; --green:#35d465; --green2:#2bd968; --red:#f0554d; --amber:#f5b544;
  }
  *{box-sizing:border-box}
  body{font-family:'Segoe UI',system-ui,sans-serif;margin:0;padding:18px 22px 22px;
       background:var(--bg);color:var(--text)}
  .topbar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:14px}
  h1.logo{margin:0;font-size:34px;font-weight:800;letter-spacing:.5px;color:var(--cyan)}
  .watching{color:var(--muted);font-size:15px}
  .badges{margin-left:auto;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
  .badge{display:inline-flex;align-items:center;gap:6px;padding:6px 14px;border-radius:6px;
         font-size:12px;font-weight:700;letter-spacing:.4px;background:var(--panel2);color:var(--muted)}
  .badge.running,.badge.paper{background:#14301e;color:var(--green)}
  .badge.stopped,.badge.kill-on{background:#3a1719;color:#ff6b64}
  .badge.kill-off{background:var(--panel2);color:#ff8f88}
  .badge.voice{background:var(--panel2);color:#c8d0dc;font-weight:600}
  .updated{color:var(--muted);font-size:12px;margin:-6px 0 12px}
  nav.tabs{display:flex;gap:2px;flex-wrap:wrap}
  .tab{background:var(--track);border:1px solid var(--line);border-bottom:none;border-radius:6px 6px 0 0;
       color:#aeb6c4;font:inherit;font-size:15px;padding:10px 22px;cursor:pointer}
  .tab:hover{color:var(--text)}
  .tab.active{background:#262d3b;color:var(--cyan);font-weight:600}
  .pane{display:none;background:var(--panel);border:1px solid var(--line);border-radius:0 8px 8px 8px;
        padding:16px 18px;min-height:260px}
  .pane.active{display:block}
  .mcards{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px;margin-bottom:14px}
  .mcard{background:#20252f;border:1px solid var(--line);border-radius:8px;padding:14px 18px}
  .mcard-title{font-size:14px;color:var(--muted);margin-bottom:4px}
  .mcard-value{font-size:36px;font-weight:800;line-height:1.1}
  .mcard-sub{font-size:13px;color:#c8d0dc;margin-top:6px}
  .mcard-sub2{font-size:12px;color:var(--muted);margin-top:2px}
  .up{color:var(--green)} .down{color:var(--red)} .warn{color:var(--amber);font-weight:700}
  .critical{color:var(--red);font-weight:700} .muted{color:var(--muted)}
  .summary{font-size:15px;margin:4px 2px 16px}
  .panel{background:#20252f;border:1px solid var(--line);border-radius:8px;padding:14px 18px;margin-bottom:14px}
  .panel h3{margin:0 0 12px;font-size:15px;font-weight:700}
  .bar-row{display:grid;grid-template-columns:150px 1fr 90px;gap:12px;align-items:center;margin:8px 0}
  .bar-row .lbl{font-size:14px}
  .bar{height:16px;background:#26303c;border-radius:3px;overflow:hidden}
  .bar>i{display:block;height:100%;background:linear-gradient(90deg,#25b857,#2ee06f)}
  .bar-row .cnt{font-size:13px;color:var(--muted);text-align:right}
  table{border-collapse:collapse;width:100%;font-size:14px}
  th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--line)}
  th{background:var(--track);color:var(--muted);font-weight:600;font-size:12px;
     text-transform:uppercase;letter-spacing:.6px}
  tr:last-child td{border-bottom:none}
  .empty{color:var(--muted);text-align:center;padding:16px;font-style:italic}
  .journal-line{font-size:14px;color:#c8d0dc;margin:14px 2px}
  .chat{margin-top:16px;background:#0e1116;border:1px solid var(--line);border-radius:8px;
        padding:12px 16px;height:150px;overflow-y:auto;font-size:14px;line-height:1.5}
  .chat .friday{color:#bfe9c9}.chat .you{color:var(--cyan)}.chat .sys{color:var(--muted)}
  form.cmd{display:flex;gap:8px;margin-top:10px}
  form.cmd input{flex:1;background:#0b0d10;border:1px solid var(--line);border-radius:6px;
        color:var(--text);font:inherit;font-size:15px;padding:10px 12px;outline:none}
  form.cmd input:focus{border-color:var(--cyan)}
  form.cmd button{background:var(--panel2);border:1px solid var(--line);border-radius:6px;
        color:var(--text);font:inherit;font-weight:700;padding:10px 18px;cursor:pointer}
  form.cmd button:hover{border-color:var(--cyan);color:var(--cyan)}
  form.cmd button:disabled,input:disabled{opacity:.5;cursor:default}
  footer{margin-top:12px;color:var(--muted);font-size:12px}
</style>
</head>
<body>
<div class="topbar">
  <h1 class="logo">FRIDAY</h1>
  <span class="watching" id="watching">watching: this PC</span>
  <div class="badges">
    <span class="badge stopped" id="badgeRun">● FRIDAY …</span>
    <span class="badge paper" id="badgePaper">PAPER MODE</span>
    <span class="badge kill-off" id="badgeKill">kill switch: …</span>
    <span class="badge voice" id="badgeVoice">voice: …</span>
  </div>
</div>
<div class="updated" id="updated"></div>

<nav class="tabs">
  <button class="tab" data-tab="overview">Overview</button>
  <button class="tab" data-tab="agents">Agents</button>
  <button class="tab" data-tab="positions">Positions and stop-losses</button>
  <button class="tab" data-tab="scoreboard">Scoreboard vs holding</button>
  <button class="tab" data-tab="alerts">Alerts</button>
</nav>

<section class="pane" id="pane-overview">
  <div class="mcards" id="marketCards"></div>
  <div class="summary" id="summaryLine">Loading FRIDAY…</div>
  <div class="panel">
    <h3 id="expTitle">Sentiment experiment: collecting evidence</h3>
    <div id="expBars"></div>
  </div>
</section>

<section class="pane" id="pane-agents">
  <table><thead><tr><th>Agent</th><th>Status</th><th>Runs</th><th>Skipped</th><th>Last run</th><th>Detail</th></tr></thead>
  <tbody id="agentsBody"></tbody></table>
</section>

<section class="pane" id="pane-positions">
  <table><thead><tr><th>Market</th><th>Stock</th><th>Qty</th><th>Bought at</th><th>Price now</th>
  <th>Stop-loss</th><th>Above stop</th><th>Unrealized</th></tr></thead>
  <tbody id="positionsBody"></tbody></table>
</section>

<section class="pane" id="pane-scoreboard">
  <table><thead><tr><th>Market</th><th>FRIDAY P&amp;L</th><th>Buy-&amp;-hold benchmark</th><th>Symbols</th></tr></thead>
  <tbody id="scoreBody"></tbody></table>
  <div class="journal-line" id="journalLine"></div>
  <table><thead><tr><th>Market</th><th>Closed trades (30d)</th><th>Wins</th><th>Win rate</th><th>P&amp;L</th></tr></thead>
  <tbody id="journalBody"></tbody></table>
</section>

<section class="pane" id="pane-alerts">
  <table><thead><tr><th>Level</th><th>When</th><th>Message</th></tr></thead>
  <tbody id="alertsBody"></tbody></table>
</section>

<div class="chat" id="chatLog"></div>
<form class="cmd" id="cmdForm">
  <input id="cmdInput" autocomplete="off" placeholder="Type a command — try: status">
  <button type="submit" id="cmdBtn">Send</button>
</form>

<footer>Paper trading only. Nothing here is investment advice. Generated by FRIDAY.</footer>

<script>
const LIVE = __FRIDAY_LIVE__;
let SNAP = __FRIDAY_DATA__;
let activeTab = (location.hash || "#overview").slice(1);
const $ = id => document.getElementById(id);
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function fmtTs(ts){const s=String(ts||"");return s.length>=16?s.slice(5,16).replace("T"," "):(s||"-");}
function signedClass(v){return v==null||v===0?"":(v<0?"down":"up");}
function emptyRow(n,msg){return '<tr><td colspan="'+n+'" class="empty">'+esc(msg)+"</td></tr>";}

function render(){
  const s = SNAP || {}, ui = s.ui || {};
  $("watching").textContent = "watching: " + (ui.watching || "this PC");
  $("updated").textContent = ui.updated ? ("Updated " + ui.updated + (LIVE ? " · live — refreshes every 5s" : " · snapshot — reloads every 60s")) : "";
  const run = $("badgeRun");
  if(s.alive){run.textContent = "● FRIDAY RUNNING"; run.className = "badge running";}
  else{run.textContent = "● FRIDAY NOT RUNNING"; run.className = "badge stopped";}
  const paper = $("badgePaper");
  if(ui.paper === false){paper.textContent = "LIVE MODE"; paper.className = "badge stopped";}
  else{paper.textContent = "PAPER MODE"; paper.className = "badge paper";}
  const kill = $("badgeKill");
  if(s.kill_switch || ui.kill_switch){kill.textContent = "kill switch: ON"; kill.className = "badge kill-on";}
  else{kill.textContent = "kill switch: off"; kill.className = "badge kill-off";}
  $("badgeVoice").textContent = LIVE ? "voice: in the app window" : "voice: in the app window";

  // Overview: one card per market
  $("marketCards").innerHTML = (ui.markets || []).map(m => {
    const closed = m.closed_today === 1
      ? "1 closed trade, net " + m.closed_net_fmt
      : m.closed_today + " closed trades, net " + m.closed_net_fmt;
    return '<div class="mcard"><div class="mcard-title">' + esc(m.label) + '</div>'
      + '<div class="mcard-value ' + signedClass(m.unrealized) + '">' + esc(m.unrealized_fmt) + "</div>"
      + '<div class="mcard-sub">' + esc(m.open_text) + " | " + esc(closed) + "</div>"
      + '<div class="mcard-sub2">Day P&amp;L <span class="' + signedClass(m.day_pnl) + '">' + esc(m.day_pnl_fmt) + "</span>"
      + " · " + m.n_protected + " of " + m.n_positions + " protected by a stop-loss</div></div>";
  }).join("");
  $("summaryLine").textContent = ui.summary || "";

  const exp = ui.sentiment_experiment || {target:30};
  $("expTitle").textContent = "Sentiment experiment: " + (exp.status_text || "collecting evidence");
  const barRows = [["Bullish cases", exp.bullish_cases || 0],
                   ["Bearish cases", exp.bearish_cases || 0],
                   ["Closed trades", exp.closed_trades || 0]];
  $("expBars").innerHTML = barRows.map(r => {
    const pct = Math.min(100, (r[1] / (exp.target || 30)) * 100);
    return '<div class="bar-row"><span class="lbl">' + r[0] + '</span>'
      + '<span class="bar"><i style="width:' + pct + '%"></i></span>'
      + '<span class="cnt">' + r[1] + " of " + (exp.target || 30) + "</span></div>";
  }).join("");

  // Agents (rows arrive grouped by market: India, US, UK, Crypto, shared)
  const agents = ui.agents || [];
  let agentsHtml = "", lastGroup = "";
  for (const a of agents) {
    if (a.group && a.group !== lastGroup) {
      lastGroup = a.group;
      agentsHtml += '<tr><td colspan="6" style="font-weight:700;color:#38bdf0;padding-top:10px">'
        + esc(a.group) + "</td></tr>";
    }
    agentsHtml += "<tr><td>" + esc(a.name) + '</td><td class="' + (a.ok ? "up" : "down") + '">'
      + esc(a.status) + "</td><td>" + esc(a.runs) + "</td><td>" + esc(a.skipped ?? 0)
      + "</td><td>" + esc(a.last_run)
      + "</td><td>" + esc(a.detail) + "</td></tr>";
  }
  $("agentsBody").innerHTML = agents.length ? agentsHtml
    : emptyRow(6, "No agent runs recorded yet.");

  // Positions and stop-losses (same columns as the app window)
  const pos = ui.positions || [];
  $("positionsBody").innerHTML = pos.length ? pos.map(p => {
    const cls = p.up === null ? "" : (p.up ? "up" : "down");
    return '<tr class="' + cls + '"><td>' + esc(p.market) + "</td><td>" + esc(p.symbol) + "</td><td>"
      + esc(p.qty_fmt) + "</td><td>" + esc(p.avg_fmt) + "</td><td>" + esc(p.last_fmt) + "</td><td>"
      + esc(p.stop_fmt) + "</td><td>" + esc(p.above_stop_fmt) + '</td><td class="' + cls + '">'
      + esc(p.unrealized_fmt) + "</td></tr>";
  }).join("") : emptyRow(8, "No open positions — FRIDAY is watching.");

  // Scoreboard vs holding + trade journal
  const sb = ui.scoreboard || [];
  $("scoreBody").innerHTML = sb.length ? sb.map(x =>
    "<tr><td>" + esc(x.label) + '</td><td class="' + signedClass(x.friday_pnl) + '">' + esc(x.friday_pnl_fmt)
    + "</td><td>" + esc(x.benchmark_fmt) + "</td><td>" + esc(x.n_symbols) + "</td></tr>").join("")
    : emptyRow(4, "No scoreboard data yet — it builds up as prices are collected.");
  const j = ui.journal || {};
  $("journalLine").textContent = "Closed trades (last 30d): " + (j.trades || 0)
    + " · Wins: " + (j.wins || 0) + " · Losses: " + (j.losses || 0)
    + " · Win rate: " + (j.win_rate_fmt || "-") + " · Profit factor: " + (j.profit_factor_fmt || "-");
  const pm = j.per_market || [];
  $("journalBody").innerHTML = pm.length ? pm.map(x =>
    "<tr><td>" + esc(x.label) + "</td><td>" + esc(x.trades) + "</td><td>" + esc(x.wins) + "</td><td>"
    + esc(x.win_rate_fmt) + '</td><td class="' + signedClass(x.pnl) + '">' + esc(x.pnl_fmt) + "</td></tr>").join("")
    : emptyRow(5, "No closed trades in the last 30 days.");

  // Alerts (legacy snapshot rows: [id, ts, level, msg])
  const alerts = s.alerts || [];
  $("alertsBody").innerHTML = alerts.length ? alerts.map(a => {
    const lvl = String(a[2] || "");
    return '<tr><td class="' + esc(lvl === "critical" ? "critical" : "warn") + '">' + esc(lvl.toUpperCase())
      + "</td><td>" + esc(fmtTs(a[1])) + "</td><td>" + esc(a[3]) + "</td></tr>";
  }).join("") : emptyRow(3, "No alerts — all quiet.");

  showTab(activeTab);
}

function showTab(id){
  if(!document.getElementById("pane-" + id)) id = "overview";
  activeTab = id;
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.tab === id));
  document.querySelectorAll(".pane").forEach(p => p.classList.toggle("active", p.id === "pane-" + id));
  try{history.replaceState(null, "", "#" + id);}catch(e){}
}
document.querySelectorAll(".tab").forEach(b => b.addEventListener("click", () => showTab(b.dataset.tab)));

// Chat / command box (live only — a snapshot file cannot run commands)
function say(text, cls){
  const d = document.createElement("div");
  d.className = cls || ""; d.textContent = text;
  const log = $("chatLog"); log.appendChild(d); log.scrollTop = log.scrollHeight;
}
function authHeaders(){
  const t = localStorage.getItem("friday_token")
    || new URLSearchParams(location.search).get("token") || "";
  return t ? {Authorization: "Bearer " + t} : {};
}
let tokenAsked = false;
async function poll(){
  try{
    const r = await fetch("/snapshot", {headers: authHeaders()});
    if(r.status === 401){
      if(!tokenAsked){  // ask once per page load, not every 5s poll
        tokenAsked = true;
        const t = prompt("This FRIDAY server needs its API token (FRIDAY_API_TOKEN):");
        if(t){localStorage.setItem("friday_token", t); poll();}
      }
      return;
    }
    if(!r.ok) return;
    SNAP = await r.json(); render();
  }catch(e){/* server momentarily unreachable — keep the last picture */}
}
$("cmdForm").addEventListener("submit", async e => {
  e.preventDefault();
  const input = $("cmdInput"), txt = input.value.trim();
  if(!txt || !LIVE) return;
  input.value = ""; say("> " + txt, "you");
  try{
    const r = await fetch("/command", {method:"POST",
      headers: Object.assign({"Content-Type":"application/json"}, authHeaders()),
      body: JSON.stringify({text: txt})});
    const j = await r.json();
    say("FRIDAY: " + (j.reply || ""), "friday");
  }catch(err){ say("FRIDAY: could not reach the core just now.", "friday"); }
});

if(LIVE){
  say("FRIDAY: Hello. Type a command below and press Enter. Try: status.", "friday");
  render(); poll(); setInterval(poll, 5000);
}else{
  $("cmdInput").disabled = true; $("cmdBtn").disabled = true;
  $("cmdInput").placeholder = "Live commands run in the FRIDAY app window (python main.py app) or a live server (python main.py serve)";
  say("FRIDAY: Hello. This browser dashboard is a snapshot — run python main.py app for the live window, or python main.py serve for a live page here.", "friday");
  render(); setInterval(() => location.reload(), 60000);
}
</script>
</body>
</html>
"""
