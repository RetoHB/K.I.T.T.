"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
let CFG = null, OPTS = null, STATUS = null, liveMsg = null;

async function api(path, body, method) {
  const opt = { method: method || (body !== undefined ? "POST" : "GET"), headers: {} };
  if (body !== undefined && !(body instanceof FormData)) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  else if (body instanceof FormData) opt.body = body;
  const r = await fetch(path, opt);
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && !path.startsWith("/api/auth")) { showAuth(); throw new Error("auth"); }
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
function toast(msg, ms = 2500) { const t = $("#toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), ms); }

/* ---------- auth ---------- */
async function showAuth() {
  const st = await api("/api/auth/status");
  $("#app").classList.add("hidden"); $("#auth").classList.remove("hidden");
  const setup = st.needs_setup;
  $("#authText").textContent = setup ? "Welcome! Choose a password for this device's web interface." : "Enter the device password.";
  $("#authPw2").classList.toggle("hidden", !setup);
  $("#authBtn").onclick = async () => {
    $("#authErr").textContent = "";
    const pw = $("#authPw").value;
    try {
      if (setup) {
        if (pw !== $("#authPw2").value) throw new Error("passwords don't match");
        await api("/api/auth/setup", { password: pw });
      } else await api("/api/auth/login", { password: pw });
      $("#auth").classList.add("hidden"); start();
    } catch (e) { $("#authErr").textContent = e.message; }
  };
  $("#authPw").onkeydown = e => { if (e.key === "Enter" && setup === false) $("#authBtn").click(); };
}

/* ---------- config binding ---------- */
function getPath(obj, path) { return path.split(".").reduce((o, k) => (o || {})[k], obj); }
function setPath(obj, path, v) { const ks = path.split("."); let o = obj; ks.slice(0, -1).forEach(k => o = o[k] = o[k] || {}); o[ks.at(-1)] = v; }
function fillSelect(sel, items, labelFn) {
  const cur = sel.value; sel.innerHTML = "";
  items.forEach(it => { const o = document.createElement("option"); o.value = typeof it === "object" ? it.value : it; o.textContent = labelFn ? labelFn(it) : (typeof it === "object" ? it.label : it); sel.appendChild(o); });
  if (cur) sel.value = cur;
}
function bindConfig() {
  $$("[data-cfg]").forEach(el => {
    const v = getPath(CFG, el.dataset.cfg);
    if (el.type === "checkbox") el.checked = !!v;
    else if (el.type === "password") el.value = "";
    else if ("list" in el.dataset) el.value = (v || []).join("\n");
    else el.value = v ?? "";
  });
  $$("input[name=provider]").forEach(r => r.checked = r.value === CFG.provider);
  $$(".keystate").forEach(s => { const set = CFG[s.dataset.key].api_key_set; s.textContent = set ? "saved" : "missing"; s.className = "keystate " + (set ? "set" : "unset"); });
  showProvider(); $("#thrVal").textContent = CFG.wakeword.threshold; $("#volVal").textContent = CFG.audio.volume;
  $("#pitchVal").textContent = CFG.audio.voice_pitch; $("#hwOutVal").textContent = CFG.audio.hw_output_level; $("#hwInVal").textContent = CFG.audio.hw_input_level; $("#vuSensVal").textContent = CFG.leds.vu_sensitivity;
  $("#hsName").textContent = CFG.network.hotspot_ssid; $("#title").textContent = CFG.assistant.name || "Voicebox";
  document.title = (CFG.assistant.name || "Voicebox") + " voicebox";
  renderActions();
}
function collectConfig() {
  const patch = { provider: $("input[name=provider]:checked")?.value || CFG.provider };
  $$("[data-cfg]").forEach(el => {
    let v = el.type === "checkbox" ? el.checked : el.value;
    if (el.type === "number" || el.type === "range") v = Number(v);
    if ("list" in el.dataset) v = v.split("\n").map(s => s.trim()).filter(Boolean);
    setPath(patch, el.dataset.cfg, v);
  });
  return patch;
}
async function saveConfig(extra) {
  const patch = Object.assign(collectConfig(), extra || {});
  await api("/api/config", patch);
  CFG = await api("/api/config"); bindConfig(); toast("Saved");
}
function showProvider() {
  const p = $("input[name=provider]:checked")?.value || CFG.provider;
  $("#prov-openai").classList.toggle("hidden", p !== "openai");
  $("#prov-gemini").classList.toggle("hidden", p !== "gemini");
  $("#prov-elevenlabs").classList.toggle("hidden", p !== "elevenlabs");
}

/* ---------- actions editor ---------- */
function renderActions() {
  const box = $("#actions"); box.innerHTML = "";
  (CFG.actions || []).forEach((a, i) => {
    const row = document.createElement("div"); row.className = "action";
    row.innerHTML = `<input placeholder="name, e.g. toggle_garage" data-k="name"><input placeholder="description for the AI" data-k="description">
      <select data-k="method"><option>GET</option><option>POST</option><option>PUT</option></select>
      <input placeholder="http://192.168.1.50/toggle" data-k="url"><label class="chk"><input type="checkbox" data-k="confirm"> confirm</label>
      <button class="small" data-del>✕</button>`;
    $$("[data-k]", row).forEach(el => { const v = a[el.dataset.k]; if (el.type === "checkbox") el.checked = !!v; else el.value = v || (el.dataset.k === "method" ? "GET" : ""); });
    $("[data-del]", row).onclick = () => { CFG.actions.splice(i, 1); renderActions(); };
    row.dataset.i = i; box.appendChild(row);
  });
}
function collectActions() {
  return $$("#actions .action").map(row => { const a = {}; $$("[data-k]", row).forEach(el => a[el.dataset.k] = el.type === "checkbox" ? el.checked : el.value.trim()); return a; }).filter(a => a.name && a.url);
}

/* ---------- live view ---------- */
function buildVoicebox() {
  const mk = (el, n) => { el.innerHTML = ""; for (let i = 0; i < n; i++) { const d = document.createElement("div"); d.className = "seg-led"; el.appendChild(d); } };
  mk($("#colL"), 14); mk($("#colC"), 20); mk($("#colR"), 14);
}
function setColumn(el, level) {
  // each output drives a symmetric pair of segments, growing from the middle
  const segs = el.children, n = segs.length, mid = n / 2;
  for (let i = 0; i < n; i++) { const d = i < mid ? mid - i : i - mid + 1; segs[i].classList.toggle("on", d <= level); }
}
function setLeds(c, l, r) { setColumn($("#colC"), c); setColumn($("#colL"), l); setColumn($("#colR"), r); }
function addMsg(role, text) {
  const chat = $("#chat"); const d = document.createElement("div"); d.className = "msg " + role; d.textContent = text;
  chat.appendChild(d); chat.scrollTop = chat.scrollHeight; return d;
}
const STATE_LABEL = { sleeping: "sleeping – say the wake word", connecting: "connecting…", conversing: "listening" };
function setState(s) { $("#stateText").textContent = STATE_LABEL[s] || s; $("#stateDot").className = "dot " + s; }

function connectEvents() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/api/events");
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "leds") setLeds(m.c, m.l, m.r);
    else if (m.type === "state") { setState(m.state); if (m.state === "sleeping") liveMsg = null; }
    else if (m.type === "level") { $("#mMic").value = m.mic; $("#mWW").value = m.ww; $("#mWW2").value = m.ww; }
    else if (m.type === "transcript") {
      if (m.role === "assistant" && liveMsg) { liveMsg.textContent = m.text; liveMsg = null; }
      else addMsg(m.role, m.text);
    } else if (m.type === "transcript_delta") { if (!liveMsg) liveMsg = addMsg("assistant", ""); liveMsg.textContent += m.text; $("#chat").scrollTop = 1e9; }
    else if (m.type === "tool") addMsg("sys", "⚙ " + m.name + " " + JSON.stringify(m.args));
    else if (m.type === "wakeword") addMsg("sys", "wake word (" + m.score.toFixed(2) + ")");
    else if (m.type === "error") { addMsg("sys", "⚠ " + m.message); toast(m.message, 5000); }
    else if (m.type === "setup_mode") $("#setupBanner").classList.toggle("hidden", !m.active);
  };
  ws.onclose = () => setTimeout(connectEvents, 2000);
}
async function refreshStatus() {
  try {
    STATUS = await api("/api/status"); setState(STATUS.state); $("#ver").textContent = "v" + STATUS.version;
    $("#setupBanner").classList.toggle("hidden", !STATUS.setup_mode);
    const prov = CFG.provider, items = [
      [CFG[prov].api_key_set, `${{ openai: "OpenAI", gemini: "Gemini", elevenlabs: "ElevenLabs" }[prov]} API key ${CFG[prov].api_key_set ? "saved" : "missing → AI & Voice tab"}`],
      [STATUS.audio_ok, STATUS.audio_ok ? "Microphone and speaker ready" : "Audio device problem → see Log"],
      [!!STATUS.wakeword, STATUS.wakeword ? `Wake word “${STATUS.wakeword.replaceAll("_", " ")}” active` : "Wake word not loaded: " + STATUS.wakeword_error],
      [STATUS.leds_present, STATUS.leds_present ? "Voicebox LEDs connected" : "Voicebox LEDs not found (virtual display only)"],
      [STATUS.aec, STATUS.aec ? "Echo cancellation active – you can interrupt by talking" : "No echo cancellation – interrupt with the wake word"],
    ];
    if (STATUS.last_error) items.push([false, "Last error: " + STATUS.last_error]);
    $("#checklist").innerHTML = items.map(([ok, t]) => `<div class="${ok ? "good" : "bad"}">${ok ? "✓" : "•"} ${t.replace(/</g, "&lt;")}</div>`).join("");
    $("#aecState").textContent = STATUS.aec ? "echo cancellation: active" : "echo cancellation: not active";
    $("#ledState").textContent = STATUS.leds_present ? "voicebox detected on I²C" : "voicebox not detected";
  } catch (e) { }
}

/* ---------- wiring ---------- */
function wire() {
  $$("#tabs button").forEach(b => b.onclick = () => {
    $$("#tabs button").forEach(x => x.classList.toggle("active", x === b));
    $$(".tab").forEach(t => t.classList.toggle("active", t.id === "tab-" + b.dataset.tab));
    if (b.dataset.tab === "memory") loadMemory(); if (b.dataset.tab === "system") { loadLogs(); loadUpdates(); } if (b.dataset.tab === "wifi") loadWifi(false);
  });
  $$("input[name=provider]").forEach(r => r.onchange = showProvider);
  $$(".save").forEach(b => b.onclick = () => saveConfig().catch(e => toast(e.message)));
  $("#thr").oninput = e => $("#thrVal").textContent = e.target.value;
  $("#vol").oninput = e => $("#volVal").textContent = e.target.value;
  for (const [id, lbl] of [["#pitch", "#pitchVal"], ["#hwOut", "#hwOutVal"], ["#hwIn", "#hwInVal"], ["#vuSens", "#vuSensVal"]])
    $(id).oninput = e => $(lbl).textContent = e.target.value;
  $("#vol").onchange = () => saveConfig();
  $("#btnTalk").onclick = () => api("/api/talk", {});
  $("#btnStop").onclick = () => api("/api/stop", {});
  $("#btnSay").onclick = () => { const t = $("#sayText").value.trim(); if (t) api("/api/say", { text: t }); };
  $("#btnTest").onclick = async () => {
    await saveConfig(); $("#testResult").textContent = "testing…";
    const r = await api("/api/test_provider", {}); $("#testResult").textContent = (r.ok ? "✓ " : "✗ ") + r.message;
  };
  $("#btnPreview").onclick = async () => {
    await saveConfig();
    const n = CFG.assistant.name || "KITT";
    api("/api/say", { text: `Good evening. I am ${n}. This is how my voice sounds with the current settings.` });
  };
  $("#btnTone").onclick = () => api("/api/test_sound", {});
  $("#btnLeds").onclick = () => api("/api/test_leds", {});
  $("#btnAddAction").onclick = () => { CFG.actions = collectActions(); CFG.actions.push({ name: "", description: "", method: "GET", url: "", confirm: true }); renderActions(); };
  $("#btnSaveActions").onclick = async () => { await api("/api/config", { actions: collectActions() }); CFG = await api("/api/config"); renderActions(); toast("Actions saved"); };
  $("#btnSaveNotes").onclick = async () => { await api("/api/memory", { notes: $("#notes").value.split("\n") }); toast("Notes saved"); };
  $("#btnClearHist").onclick = async () => { if (confirm("Forget the recent conversation history?")) { await api("/api/memory", { clear_transcript: true }); toast("Cleared"); } };
  $("#wwFile").onchange = async e => {
    const f = e.target.files[0]; if (!f) return; const fd = new FormData(); fd.append("file", f);
    const r = await api("/api/wakeword/upload", fd); toast(r.ok ? "Uploaded " + r.model : r.message);
    if (r.ok) { OPTS = await api("/api/options"); fillSelect($("#wwModel"), OPTS.wakewords); $("#wwModel").value = r.model; }
  };
  $("#btnScan").onclick = () => loadWifi(true);
  $("#btnAddNet").onclick = async () => {
    if (!$("#aSsid").value.trim()) return toast("Enter the network name (SSID)");
    toast("Saving…");
    const r = await api("/api/wifi/saved", { ssid: $("#aSsid").value, password: $("#aPw").value, priority: Number($("#aPrio").value), hidden: $("#aHidden").checked });
    toast(r.ok ? "Network saved" : "Failed: " + r.message, 5000); if (r.ok) { $("#aSsid").value = ""; $("#aPw").value = ""; } loadSaved();
  };
  $("#btnConnect").onclick = async () => {
    toast("Connecting… (the page may become unreachable if the network changes)", 6000);
    const r = await api("/api/wifi/connect", { ssid: $("#wSsid").value, password: $("#wPw").value });
    toast(r.ok ? "Connected" : "Failed: " + r.message, 6000); loadWifi(false);
  };
  $("#btnCheck").onclick = checkUpdates;
  $("#btnUpdApp").onclick = () => runUpdate("app");
  $("#btnUpdOs").onclick = () => { if (confirm("Run a full operating system upgrade now? This can take 10–30 minutes.")) runUpdate("os"); };
  $("#btnRebootReq").onclick = () => api("/api/system/reboot", {}).then(() => toast("Rebooting…"));
  $("#btnRestart").onclick = () => api("/api/system/restart", {}).then(() => toast("Restarting…"));
  $("#btnReboot").onclick = () => { if (confirm("Reboot the device?")) api("/api/system/reboot", {}).then(() => toast("Rebooting…")); };
  $("#btnLogout").onclick = () => api("/api/auth/logout", {}).then(() => location.reload());
  $("#btnPw").onclick = async () => { try { await api("/api/auth/password", { old: $("#pwOld").value, new: $("#pwNew").value }); toast("Password changed"); } catch (e) { toast(e.message); } };
  $("#btnLogs").onclick = loadLogs;
}
/* ---------- updates ---------- */
function showUpdate(c, reboot) {
  if (c && c.commit) {
    $("#updInfo").textContent = !c.ok ? "Could not reach GitHub: " + (c.error || "") :
      c.behind ? `Installed ${c.commit} (${c.branch}) – ${c.behind} update(s) available.` : `Installed ${c.commit} (${c.branch}) – up to date.`;
    $("#updChanges").innerHTML = (c.changes || []).map(l => `<li>${l.replace(/</g, "&lt;")}</li>`).join("");
    if (c.local_changes) $("#updInfo").textContent += " (local modifications present – automatic updates skipped)";
  }
  $("#btnRebootReq").classList.toggle("hidden", !reboot);
}
async function checkUpdates() { $("#updInfo").textContent = "checking…"; const c = await api("/api/update/check", {}); showUpdate(c, c.reboot_required); }
async function runUpdate(kind) {
  const r = await api("/api/update/run/" + kind, {}); if (!r.ok) return toast(r.message);
  $("#updLog").classList.remove("hidden"); pollUpdate();
}
async function pollUpdate() {
  let s; try { s = await api("/api/update/status"); } catch (e) { setTimeout(pollUpdate, 3000); return; } // service restarting
  const el = $("#updLog"); el.textContent = s.job.log.join("\n"); el.scrollTop = el.scrollHeight;
  showUpdate(s.check, s.reboot_required);
  if (s.job.running) setTimeout(pollUpdate, 1500);
  else if (s.job.kind === "app" && s.job.ok) { toast("Updated – restarting…", 6000); setTimeout(() => location.reload(), 8000); }
  else if (s.job.kind) toast(s.job.ok ? "Update finished" : "Update failed – see log", 5000);
}
async function loadUpdates() {
  const s = await api("/api/update/status"); showUpdate(s.check, s.reboot_required);
  if (s.job.running) { $("#updLog").classList.remove("hidden"); pollUpdate(); }
}
async function loadMemory() { const m = await api("/api/memory"); $("#notes").value = m.notes.join("\n"); }
async function loadLogs() { const l = await api("/api/logs"); const el = $("#logs"); el.textContent = l.lines.join("\n"); el.scrollTop = el.scrollHeight; }
async function loadWifi(scan) {
  $("#wifiState").textContent = scan ? "scanning…" : "…";
  const w = await api("/api/wifi" + (scan ? "?scan=1" : ""));
  $("#wifiState").textContent = !w.available ? "NetworkManager not available on this system." :
    w.hotspot ? "Setup hotspot is active." : w.wifi ? `Connected to “${w.wifi}” (${w.ip})` : w.ethernet ? `Wired network (${w.ip})` : "Not connected";
  const box = $("#nets"); box.innerHTML = "";
  loadSaved();
  (w.networks || []).forEach(n => { const b = document.createElement("button"); b.textContent = `${n.in_use ? "● " : ""}${n.ssid} ${n.signal}%${n.secure ? " 🔒" : ""}`; b.onclick = () => { $("#wSsid").value = n.ssid; $("#wPw").focus(); }; box.appendChild(b); });
}

async function loadSaved() {
  const box = $("#savedNets"); let r;
  try { r = await api("/api/wifi/saved"); }
  catch (e) { box.innerHTML = '<p class="err"></p>'; $(".err", box).textContent = "Could not load saved networks: " + e.message; return; }
  box.innerHTML = "";
  if (!r.networks.length) { box.innerHTML = '<p class="muted">No saved networks found.</p>'; return; }
  r.networks.forEach(n => {
    const row = document.createElement("div"); row.className = "savedrow";
    row.innerHTML = `<span class="ssid"></span><label class="chk">priority <input type="number" min="-100" max="100" style="width:80px"></label>
      <button class="small" data-act="prio">set</button><button class="small" data-act="del">delete</button>`;
    $(".ssid", row).textContent = (n.active ? "● " : "") + n.ssid + (n.active ? " (connected)" : "");
    const inp = $("input", row); inp.value = n.priority;
    $('[data-act="prio"]', row).onclick = async () => { const x = await api(`/api/wifi/saved/${n.uuid}/priority`, { priority: Number(inp.value) }); toast(x.ok ? "Priority saved" : x.message); loadSaved(); };
    $('[data-act="del"]', row).onclick = async () => {
      if (!confirm(`Forget the network “${n.ssid}”?`)) return;
      const x = await api(`/api/wifi/saved/${n.uuid}`, undefined, "DELETE"); toast(x.ok ? "Deleted" : x.message, 4000); loadSaved(); };
    box.appendChild(row);
  });
}

async function start() {
  $("#app").classList.remove("hidden");
  [CFG, OPTS] = await Promise.all([api("/api/config"), api("/api/options")]);
  fillSelect($("#openaiVoice"), OPTS.openai_voices); fillSelect($("#geminiVoice"), OPTS.gemini_voices);
  $("#openaiModels").innerHTML = OPTS.openai_models.map(m => `<option value="${m}">`).join("");
  $("#geminiModels").innerHTML = OPTS.gemini_models.map(m => `<option value="${m}">`).join("");
  fillSelect($("#wwModel"), OPTS.wakewords.length ? OPTS.wakewords : [CFG.wakeword.model]);
  const devs = OPTS.devices;
  fillSelect($("#inDev"), [{ value: "", label: "system default" }, ...devs.filter(d => d.inputs > 0).map(d => ({ value: d.name, label: d.name }))]);
  fillSelect($("#outDev"), [{ value: "", label: "system default" }, ...devs.filter(d => d.outputs > 0).map(d => ({ value: d.name, label: d.name }))]);
  bindConfig(); buildVoicebox(); connectEvents(); refreshStatus(); setInterval(refreshStatus, 4000);
  if (!CFG[CFG.provider].api_key_set) $('#tabs [data-tab="ai"]').click();
}

wire();
api("/api/auth/status").then(st => (st.logged_in ? start() : showAuth())).catch(showAuth);
