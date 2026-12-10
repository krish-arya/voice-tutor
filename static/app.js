// Browser client: mic capture, playback queue, and the client half of stale-response protection.
//
// Every submission (audio / text / topic change / start / end) carries client_seq = ++S.seq.
// The server echoes client_seq on every event of the turn it started. We only accept events whose
// client_seq === S.seq, so after an interrupt (which also bumps S.seq) nothing from the old
// utterance can be shown or played, even if it was already in flight on the socket.
"use strict";

const $ = (s) => document.querySelector(s);
const S = {
  ws: null,
  seq: 0,              // latest client submission id
  turnId: null,        // server turn id of the turn currently being shown/played
  waiting: false,      // submitted, server not finished yet
  queue: [],           // pending playback items for the current turn
  playing: false,
  playedCount: 0,      // segments of current turn that started playing (sent on interrupt)
  stream: null, rec: null, chunks: [], recStart: 0,
  vad: null,
  summaryMd: "",
  lat: { stt: [], llm: [], first: [] },
};

// ---------------------------------------------------------------- socket
function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = () => setStatus("ready", "idle");
  ws.onclose = () => { setStatus("disconnected - reload the page"); addEvent("Connection lost. Reload the page to continue.", "err"); };
  ws.onmessage = (e) => handle(JSON.parse(e.data));
  S.ws = ws;
}

function send(obj) {
  if (S.ws?.readyState !== WebSocket.OPEN) { addEvent("Not connected to the server.", "err"); return false; }
  S.ws.send(JSON.stringify(obj));
  return true;
}

function submit(obj) {            // anything that starts a new tutor turn
  S.seq += 1;
  obj.client_seq = S.seq;
  S.waiting = true;
  return send(obj);
}

// ---------------------------------------------------------------- events
function handle(m) {
  if (m.client_seq !== undefined && m.turn_id !== undefined) {
    if (m.client_seq !== S.seq) { console.debug("drop stale", m.type, m.client_seq, "!=", S.seq); return; }
    if (S.turnId !== m.turn_id) { stopPlayback(); S.turnId = m.turn_id; S.playedCount = 0; }
  }
  switch (m.type) {
    case "session_started":
      showSession(); setLevel(m.level, m.level_name);
      addEvent(`Topic: ${m.topic_label} · starting level ${m.level_name}`);
      break;
    case "status":
      if (m.state === "idle") { S.waiting = false; if (!S.playing) setStatus("your turn", "idle"); }
      else if (!(m.state === "speaking" && !S.playing)) setStatus(m.state, m.state);
      break;
    case "transcript": addMsg("learner", m.text); break;
    case "tutor": renderTutor(m); break;
    case "audio": enqueue({ seq: m.seq, blob: b64ToBlob(m.data, m.mime), text: m.text }); break;
    case "tts_fallback": enqueue({ seq: m.seq, speech: m.text, lang: m.lang }); break;
    case "level": setLevel(m.level, m.level_name, m.score); break;
    case "level_changed":
      addEvent(`Level ${m.new > m.old ? "up" : "down"}: ${m.old_name} → ${m.new_name} (${m.reason}). Asha now: ${m.style}`, "level");
      break;
    case "facts": renderFacts(m.all); break;
    case "topic_changed": $("#topicSwitch").value = m.topic; addEvent(`Topic changed to: ${m.label}`); break;
    case "no_speech": addEvent(m.message, "err"); break;
    case "error": addEvent(m.message, "err"); break;
    case "metrics": recordLatency(m); break;
    case "interrupt_ack":
      addEvent(m.cancelled_processing ? "Interrupted: Asha dropped the answer she was preparing." :
               m.truncated ? "Interrupted: Asha stopped talking and will only remember what you heard." : "Interrupted.", "intr");
      break;
    case "summary": showSummary(m.markdown); break;
  }
}

// ---------------------------------------------------------------- playback
function enqueue(item) { S.queue.push(item); S.queue.sort((a, b) => a.seq - b.seq); if (!S.playing) playNext(); }

function playNext() {
  const item = S.queue.shift();
  if (!item) {
    S.playing = false;
    setStatus(S.waiting ? "thinking" : "your turn", S.waiting ? "thinking" : "idle");
    return;
  }
  S.playing = true;
  S.playedCount = item.seq + 1;
  setStatus("speaking", "speaking");
  if (item.blob) {
    const p = $("#player");
    const url = URL.createObjectURL(item.blob);
    p.src = url;
    p.onended = () => { URL.revokeObjectURL(url); playNext(); };
    p.onerror = () => { URL.revokeObjectURL(url); playNext(); };
    p.play().catch((err) => { console.warn("autoplay blocked?", err); playNext(); });
  } else {
    const u = new SpeechSynthesisUtterance(item.speech);
    u.lang = item.lang === "hi" ? "hi-IN" : "en-IN";
    u.onend = u.onerror = () => playNext();
    speechSynthesis.speak(u);
  }
}

function stopPlayback() {
  S.queue = [];
  const p = $("#player");
  p.onended = p.onerror = null;
  p.pause(); p.removeAttribute("src"); p.load();
  speechSynthesis.cancel();
  S.playing = false;
}

function tutorBusy() { return S.playing || S.waiting; }

// The barge-in: stop audio locally right away (no round trip), invalidate the old utterance,
// and tell the server how much was actually heard so it can fix the conversation history.
function interrupt() {
  const played = S.playedCount;
  stopPlayback();
  S.seq += 1;
  S.waiting = false;
  send({ type: "interrupt", turn_id: S.turnId, played_segments: played });
}

// ---------------------------------------------------------------- recording
async function ensureMic() {
  if (S.stream) return S.stream;
  S.stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  return S.stream;
}

function pickMime() {
  for (const t of ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"]) {
    if (window.MediaRecorder && MediaRecorder.isTypeSupported(t)) return t;
  }
  return "";
}

async function startRecording() {
  if (S.rec) return;
  try { await ensureMic(); }
  catch (e) { addEvent("Microphone not available (" + e.name + "). You can type instead.", "err"); return; }
  const mime = pickMime();
  const rec = new MediaRecorder(S.stream, mime ? { mimeType: mime } : undefined);
  S.chunks = [];
  rec.ondataavailable = (e) => e.data.size && S.chunks.push(e.data);
  rec.onstop = async () => {
    const dur = Date.now() - S.recStart;
    const blob = new Blob(S.chunks, { type: rec.mimeType || mime || "audio/webm" });
    S.rec = null;
    $("#micBtn").classList.remove("rec");
    if (dur < 350 || blob.size < 1500) { addEvent("That was too short. Hold on a bit longer while speaking.", "err"); setStatus("your turn", "idle"); return; }
    submit({ type: "audio", data: await blobToB64(blob), mime: blob.type, duration_ms: dur });
    setStatus("transcribing", "transcribing");
  };
  S.rec = rec;
  S.recStart = Date.now();
  rec.start();
  $("#micBtn").classList.add("rec");
  setStatus("listening… (click again to send)", "listening");
}

function stopRecording() { if (S.rec && S.rec.state !== "inactive") S.rec.stop(); }

async function micClick() {
  if (S.rec) { stopRecording(); return; }
  if (tutorBusy()) interrupt();
  await startRecording();
}

// ---------------------------------------------------------------- hands-free
async function setHandsFree(on) {
  if (!on) { S.vad?.stop(); S.vad = null; return; }
  if (!window.VAD) { addEvent("Hands-free mode not available in this build.", "err"); $("#handsFree").checked = false; return; }
  try { await ensureMic(); } catch (e) { addEvent("Microphone not available.", "err"); $("#handsFree").checked = false; return; }
  S.vad = new VAD(S.stream, {
    isTutorSpeaking: () => S.playing,
    onSpeechStart: async () => {
      if (S.rec) return;
      if (tutorBusy()) interrupt();
      await startRecording();
    },
    onSpeechEnd: () => stopRecording(),
  });
  addEvent("Hands-free on: just start talking. You can talk over Asha to interrupt her.");
}

// ---------------------------------------------------------------- rendering
function addMsg(who, html, raw = false) {
  const d = document.createElement("div");
  d.className = `msg ${who}`;
  if (raw) d.innerHTML = html; else d.textContent = html;
  $("#log").appendChild(d);
  d.scrollIntoView({ block: "end", behavior: "smooth" });
  return d;
}

function addEvent(text, cls = "") {
  const d = document.createElement("div");
  d.className = `event ${cls}`;
  d.textContent = text;
  $("#log").appendChild(d);
  d.scrollIntoView({ block: "end", behavior: "smooth" });
}

function renderTutor(m) {
  if (m.correction) {
    const c = m.correction;
    const d = document.createElement("div");
    d.className = "correction";
    d.innerHTML = `<s>${esc(c.original)}</s> → <b>${esc(c.corrected)}</b>` +
      `<span class="badge ${c.spoken ? "spoken" : ""}">${c.spoken ? "spoken" : esc(c.policy)}</span>` +
      `<span class="why">${esc(c.explanation_hi)}</span>`;
    $("#log").appendChild(d);
  }
  let html = "";
  if (m.hindi_help) html += `<span class="hi">${esc(m.hindi_help)}</span>`;
  if (m.say_it_in_english) html += `<span class="en-version">In English: “${esc(m.say_it_in_english)}”</span>`;
  html += esc(m.reply);
  addMsg("tutor", html, true);
}

function renderFacts(all) {
  const ul = $("#facts");
  ul.innerHTML = "";
  for (const [k, v] of Object.entries(all)) {
    const li = document.createElement("li");
    li.textContent = `${k.replace(/_/g, " ")}: ${v}`;
    ul.appendChild(li);
  }
}

function setLevel(level, name, score) {
  $("#levelName").textContent = name;
  $("#levelBar").style.width = `${((score ?? level) / 5) * 100}%`;
  $("#levelHint").textContent = score ? `score ${score.toFixed(2)} / 5` : "";
}

function recordLatency(m) {
  const f = (arr, v) => { if (v != null) arr.push(v); return arr.length ? `${v ?? "–"} / ${Math.round(arr.reduce((a, b) => a + b, 0) / arr.length)} ms` : "–"; };
  $("#lat-stt").textContent = f(S.lat.stt, m.stt_ms);
  $("#lat-llm").textContent = f(S.lat.llm, m.llm_ms);
  $("#lat-first").textContent = f(S.lat.first, m.first_audio_ms);
}

function setStatus(text, cls = "") { const p = $("#status"); p.textContent = text; p.className = `pill ${cls}`; }

function showSession() { $("#setup").classList.add("hidden"); $("#summary").classList.add("hidden"); $("#session").classList.remove("hidden"); }

function showSummary(md) {
  S.summaryMd = md;
  stopPlayback();
  setHandsFree(false); $("#handsFree").checked = false;
  $("#session").classList.add("hidden");
  $("#summary").classList.remove("hidden");
  $("#summaryBody").innerHTML = window.marked ? marked.parse(md) : `<pre>${esc(md)}</pre>`;
  setStatus("session ended");
}

// ---------------------------------------------------------------- utils
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function b64ToBlob(b64, mime) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Blob([bytes], { type: mime });
}

function blobToB64(blob) {
  return new Promise((res, rej) => {
    const r = new FileReader();
    r.onload = () => res(String(r.result).split(",")[1]);
    r.onerror = rej;
    r.readAsDataURL(blob);
  });
}

// ---------------------------------------------------------------- wiring
async function init() {
  const cfg = await fetch("/config").then((r) => r.json()).catch(() => null);
  if (cfg) {
    for (const t of cfg.topics) { $("#topic").add(new Option(t.label, t.id)); $("#topicSwitch").add(new Option(t.label, t.id)); }
    for (const l of cfg.levels) $("#level").add(new Option(l.label, l.id));
    const warn = [];
    if (!cfg.llm_ready) warn.push("No LLM key configured (GROQ_API_KEY).");
    if (!cfg.stt_ready) warn.push("No speech-to-text key configured (DEEPGRAM_API_KEY / GROQ_API_KEY), typing only.");
    if (warn.length) { $("#setupWarn").textContent = warn.join(" "); $("#setupWarn").classList.remove("hidden"); }
  }
  connect();

  $("#startBtn").onclick = () => {
    $("#log").innerHTML = "";
    ensureMic().catch(() => addEvent("Microphone blocked. You can still type.", "err"));  // ask permission early
    $("#topicSwitch").value = $("#topic").value;
    submit({ type: "start", topic: $("#topic").value, level: $("#level").value });
  };
  $("#micBtn").onclick = micClick;
  $("#handsFree").onchange = (e) => setHandsFree(e.target.checked);
  $("#textInput").onkeydown = (e) => {
    if (e.key !== "Enter" || !e.target.value.trim()) return;
    if (tutorBusy()) interrupt();
    submit({ type: "text", text: e.target.value.trim() });
    e.target.value = "";
  };
  $("#hindiBtn").onclick = () => {
    if (tutorBusy()) interrupt();
    submit({ type: "text", text: "Sorry, mujhe samajh nahi aaya. Please Hindi mein samjhao." });
  };
  $("#topicBtn").onclick = () => { if (tutorBusy()) interrupt(); submit({ type: "change_topic", topic: $("#topicSwitch").value }); };
  $("#endBtn").onclick = () => { if (tutorBusy()) interrupt(); submit({ type: "end" }); };
  $("#restartBtn").onclick = () => { $("#summary").classList.add("hidden"); $("#setup").classList.remove("hidden"); };
  $("#downloadBtn").onclick = () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([S.summaryMd], { type: "text/markdown" }));
    a.download = "english-session-summary.md";
    a.click();
  };
  document.addEventListener("keydown", (e) => {   // space = push to talk toggle
    const tag = document.activeElement?.tagName;
    if (e.code === "Space" && !["INPUT", "SELECT", "BUTTON", "TEXTAREA"].includes(tag) && !$("#session").classList.contains("hidden")) {
      e.preventDefault(); micClick();
    }
  });
}

init();
