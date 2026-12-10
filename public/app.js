"use strict";
const $ = id => document.getElementById(id);
let token = "";
try { token = localStorage.getItem("gc_token") || ""; } catch (e) {}
$("token").value = token;
const statusText = {queued:"I kø", running:"Kjører", done:"Ferdig", failed:"Feilet"};

async function api(path, opts = {}) {
  const res = await fetch(path, {...opts, headers: {"Content-Type":"application/json", Authorization:`Bearer ${token}`}});
  if (!res.ok) { const b = await res.json().catch(() => ({})); throw new Error(typeof b.detail === "string" ? b.detail : `Feil ${res.status}`); }
  return res.status === 204 ? null : res.json();
}
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = (v, d, unit) => v == null ? "–" : `${Number(v).toLocaleString("nb-NO",{maximumFractionDigits:d})} ${unit}`;

const ago = s => s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s/60)} min` : `${Math.round(s/3600)} t`;

async function loadWorkers() {
  const el = $("workerStatus");
  const ws = await api("/api/v1/workers");
  if (!ws.length) { el.textContent = "Ingen worker har meldt seg ennå. Jobber blir stående i kø til en worker starter."; return; }
  el.textContent = ws.map(w => `${w.worker_id}: ${w.seconds_since_seen < 120 ? "aktiv" : "stille"}, sist sett for ${ago(w.seconds_since_seen)} siden`).join(" · ")
    + (ws.every(w => w.seconds_since_seen >= 120) ? ". Workeren sender livstegn mellom kjøringene, så et opphold på noen minutter kan være én lang kjøring. Varer det lenger: sjekk at tjenesten kjører på laptopen (journalctl -u greencode-worker)." : "");
}

async function load() {
  $("authErr").textContent = "";
  if (!token) return;
  try {
    await loadWorkers();
    const list = await api("/api/v1/analyses");
    $("rows").innerHTML = list.length ? list.map(a => {
      const s = a.summary || {};
      const repo = a.repo_url.replace("https://github.com/", "");
      return `<tr><td class="num">${Number(a.id)}</td>
        <td><div>${esc(repo)}@${esc(a.ref)}</div><code class="muted">${esc(a.command)}</code>${a.error ? `<div class="err">${esc(a.error.slice(0,200))}</div>` : ""}</td>
        <td><span class="chip ${statusText[a.status] ? a.status : ""}">${esc(statusText[a.status] || a.status)}</span></td>
        <td class="num">${fmt(s.joules_net_median,1,"J")}</td>
        <td class="num">${fmt(s.seconds_median,3,"s")}</td>
        <td class="num">${fmt(s.co2_mg,3,"mg")}</td>
        <td class="num">${s.spread_pct == null ? "–" : "±" + fmt(s.spread_pct,1,"%")}</td>
        <td class="num">${esc(a.backend || "–")}</td></tr>`;
    }).join("") : `<tr><td colspan="8" class="muted">Ingen analyser ennå. Legg inn den første over.</td></tr>`;
  } catch (e) { $("authErr").textContent = e.message; }
}

$("save").onclick = () => { token = $("token").value.trim(); try { localStorage.setItem("gc_token", token); } catch (e) {} load(); };
$("reload").onclick = load;
$("form").onsubmit = async ev => {
  ev.preventDefault(); $("formErr").textContent = "";
  try {
    await api("/api/v1/analyses", {method:"POST", body: JSON.stringify({
      repo_url: $("repo").value.trim(), ref: $("ref").value.trim() || "main",
      setup: $("setup").value.trim() || null, command: $("command").value.trim(),
      iterations: Number($("iter").value) || 10})});
    load();
  } catch (e) { $("formErr").textContent = e.message; }
};
load();
setInterval(() => { if (token && !document.hidden) load(); }, 15000);
