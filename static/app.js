// Browser client: mic capture, playback queue, UI, and the client half of stale-response protection.
//
// Every submission (audio / text / topic change / start / end) carries client_seq = ++S.seq.
// The server echoes client_seq on every event of the turn it started. We only accept events whose
// client_seq === S.seq, so after an interrupt (which also bumps S.seq) nothing from the old
// utterance can be shown or played, even if it was already in flight on the socket.
"use strict";

const $ = (s) => document.querySelector(s);

const TOPIC_META = {
  job_interview: { icon: "💼", hi: "नौकरी का इंटरव्यू" },
  restaurant: { icon: "🍛", hi: "रेस्टोरेंट में ऑर्डर" },
  introduction: { icon: "👋", hi: "अपना परिचय" },
  everyday: { icon: "☕", hi: "रोज़ की बातचीत" },
};
const LEVEL_SHORT = { 1: "A1", 2: "A2", 3: "B1", 4: "B2", 5: "C1" };
const STATE_TEXT = {
  idle: "Your turn. Tap the mic and speak",
  listening: "Listening…",
  transcribing: "Catching what you said…",
  thinking: "Thinking…",
  speaking: "Speaking · tap the mic to interrupt",
  summarising: "Writing your report…",
};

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
  actx: null, micAn: null, playerAn: null, amp: 0,
  topic: "job_interview", level: "auto",
  topics: [],
  stats: { turns: 0, fixes: 0, hindi: 0 },
  summaryMd: "",
  lat: { stt: [], llm: [], first: [] },
};

// ---------------------------------------------------------------- socket
function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = () => setStatus("idle", "Connected");
  ws.onclose = () => { setStatus("error", "Disconnected"); toast("Connection lost. Reload the page to continue."); };
  ws.onmessage = (e) => handle(JSON.parse(e.data));
  S.ws = ws;
}

function send(obj) {
  if (S.ws?.readyState !== WebSocket.OPEN) { toast("Not connected to the server."); return false; }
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
      showView("session");
      setTopicTag(m.topic, m.topic_label);
      setLevel(m.level, m.level_name);
      break;
    case "status":
      if (m.state === "idle") {
        S.waiting = false;
        hideTyping();
        if (!S.playing) setStatus("idle");
      } else if (m.state === "thinking" || m.state === "transcribing" || m.state === "summarising") {
        if (!S.playing) setStatus(m.state);
        if (m.state === "thinking") showTyping();
      }
      break;
    case "transcript":
      addLearner(m.text);
      S.stats.turns++; renderStats();
      break;
    case "tutor": hideTyping(); renderTutor(m); break;
    case "audio": enqueue({ seq: m.seq, blob: b64ToBlob(m.data, m.mime) }); break;
    case "tts_fallback": enqueue({ seq: m.seq, speech: m.text, lang: m.lang }); break;
    case "level": setLevel(m.level, m.level_name, m.score); break;
    case "level_changed": renderLevelChange(m); break;
    case "facts": renderFacts(m.all); break;
    case "topic_changed":
      $("#topicSwitch").value = m.topic;
      setTopicTag(m.topic, m.label);
      addEvent(`New situation: ${m.label}`, "topic");
      break;
    case "no_speech": hideTyping(); addEvent(m.message, "err"); break;
    case "error": hideTyping(); addEvent(m.message, "err"); break;
    case "metrics": recordLatency(m); break;
    case "interrupt_ack":
      addEvent(m.cancelled_processing ? "You interrupted · Asha dropped the answer she was preparing"
        : m.truncated ? "You interrupted · Asha stopped and only remembers what you heard" : "You interrupted", "intr");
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
    setStatus(S.waiting ? "thinking" : "idle");
    return;
  }
  S.playing = true;
  S.playedCount = item.seq + 1;
  setStatus("speaking");
  audioCtx();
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
  hideTyping();
  S.seq += 1;
  S.waiting = false;
  send({ type: "interrupt", turn_id: S.turnId, played_segments: played });
}

// ---------------------------------------------------------------- audio graph (level meters)
function audioCtx() {
  if (!S.actx) {
    const C = window.AudioContext || window.webkitAudioContext;
    if (!C) return null;
    S.actx = new C();
  }
  if (S.actx.state === "suspended") S.actx.resume();
  return S.actx;
}

function hookPlayer() {          // route tutor audio through an analyser so the orb can follow her voice
  if (S.playerAn) return;
  const ctx = audioCtx();
  if (!ctx || ctx.state !== "running") return;
  try {
    const src = ctx.createMediaElementSource($("#player"));
    const an = ctx.createAnalyser();
    an.fftSize = 512;
    src.connect(an);
    an.connect(ctx.destination);
    S.playerAn = an;
  } catch (e) { console.warn("no player analyser", e); }
}

const tbuf = new Float32Array(512);
function rms(an) {
  an.getFloatTimeDomainData(tbuf);
  let s = 0;
  for (const v of tbuf) s += v * v;
  return Math.sqrt(s / tbuf.length);
}

function meterLoop() {
  let a = 0;
  if (S.rec && S.micAn) a = rms(S.micAn);
  else if (S.playing && S.playerAn) a = rms(S.playerAn);
  S.amp = S.amp * 0.65 + Math.min(1, a * 5) * 0.35;
  const v = S.amp.toFixed(3);
  $("#orb").style.setProperty("--amp", v);
  $("#micBtn").style.setProperty("--amp", v);
  requestAnimationFrame(meterLoop);
}

// ---------------------------------------------------------------- recording
async function ensureMic() {
  if (S.stream) return S.stream;
  S.stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  const ctx = audioCtx();
  if (ctx) {
    S.micAn = ctx.createAnalyser();
    S.micAn.fftSize = 512;
    ctx.createMediaStreamSource(S.stream).connect(S.micAn);
  }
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
  catch (e) { toast(`Microphone not available (${e.name}). You can type instead.`); return; }
  const mime = pickMime();
  const rec = new MediaRecorder(S.stream, mime ? { mimeType: mime } : undefined);
  S.chunks = [];
  rec.ondataavailable = (e) => e.data.size && S.chunks.push(e.data);
  rec.onstop = async () => {
    const dur = Date.now() - S.recStart;
    const blob = new Blob(S.chunks, { type: rec.mimeType || mime || "audio/webm" });
    S.rec = null;
    $("#micBtn").classList.remove("rec");
    if (dur < 350 || blob.size < 1500) { toast("That was too short. Keep talking a little longer."); setStatus("idle"); return; }
    submit({ type: "audio", data: await blobToB64(blob), mime: blob.type, duration_ms: dur });
    setStatus("transcribing");
  };
  S.rec = rec;
  S.recStart = Date.now();
  rec.start();
  $("#micBtn").classList.add("rec");
  setStatus("listening");
}

function stopRecording() { if (S.rec && S.rec.state !== "inactive") S.rec.stop(); }

async function micClick() {
  if (S.rec) { stopRecording(); return; }
  if (tutorBusy()) interrupt();
  await startRecording();
}

// ---------------------------------------------------------------- hands-free
async function setHandsFree(on) {
  if (!on) { S.vad?.stop(); S.vad = null; $("#micHint").innerHTML = "Tap the mic or press <kbd>Space</kbd>"; return; }
  if (!window.VAD) { toast("Hands-free mode is not available."); $("#handsFree").checked = false; return; }
  try { await ensureMic(); } catch (e) { toast("Microphone not available."); $("#handsFree").checked = false; return; }
  S.vad = new VAD(S.stream, {
    isTutorSpeaking: () => S.playing,
    onSpeechStart: async () => {
      if (S.rec) return;
      if (tutorBusy()) interrupt();
      await startRecording();
    },
    onSpeechEnd: () => stopRecording(),
  });
  $("#micHint").textContent = "Just talk · you can talk over Asha";
  toast("Hands-free on. Just start talking.");
}

// ---------------------------------------------------------------- rendering
function append(el) {
  $(".log-empty")?.remove();
  const log = $("#log");
  const typing = log.querySelector(".typing");
  if (typing && el !== typing) log.insertBefore(el, typing); else log.appendChild(el);
  log.scrollTop = log.scrollHeight;
  return el;
}

function addLearner(text) {
  const d = document.createElement("div");
  d.className = "msg learner";
  d.textContent = text;
  append(d);
}

function addEvent(text, cls = "") {
  const d = document.createElement("div");
  d.className = `event ${cls}`;
  d.textContent = text;
  append(d);
}

function showTyping() {
  if ($("#log .typing")) return;
  const d = document.createElement("div");
  d.className = "typing";
  d.innerHTML = "<i></i><i></i><i></i>";
  append(d);
}
function hideTyping() { $("#log .typing")?.remove(); }

function renderTutor(m) {
  if (m.correction) {
    const c = m.correction;
    const d = document.createElement("div");
    d.className = "correction";
    d.innerHTML =
      `<div class="c-head">${c.kind === "vocabulary" ? "Better word" : "Grammar tip"}` +
      `<span class="badge ${c.spoken ? "spoken" : ""}">${c.spoken ? "🔊 spoken" : esc(c.policy)}</span></div>` +
      `<div class="c-row"><s>${esc(c.original)}</s><span>→</span><span class="better">${esc(c.corrected)}</span></div>` +
      (c.explanation_hi ? `<span class="why">${esc(c.explanation_hi)}</span>` : "");
    append(d);
    S.stats.fixes++;
  }
  if (m.say_it_in_english) S.stats.hindi++;
  renderStats();

  let html = `<span class="who-lbl">Asha</span>`;
  if (m.hindi_help) html += `<span class="hi">${esc(m.hindi_help)}</span>`;
  if (m.say_it_in_english) html += `<span class="en-version">“${esc(m.say_it_in_english)}”</span>`;
  html += esc(m.reply);
  const d = document.createElement("div");
  d.className = "msg tutor";
  d.innerHTML = html;
  append(d);
}

function renderLevelChange(m) {
  const up = m.new > m.old;
  const d = document.createElement("div");
  d.className = "levelup";
  d.innerHTML = `<span class="lu-ic">${up ? "🚀" : "🤝"}</span><div>` +
    `<b>${up ? "Level up" : "Making it easier"}: ${esc(m.old_name)} → ${esc(m.new_name)}</b>` +
    `<small>${esc(m.reason)}. Asha will now: ${esc(m.style)}</small></div>`;
  append(d);
  const n = $("#levelName");
  n.classList.remove("bump"); void n.offsetWidth; n.classList.add("bump");
}

function renderFacts(all) {
  const box = $("#facts");
  box.innerHTML = "";
  for (const [k, v] of Object.entries(all)) {
    const s = document.createElement("span");
    s.className = "fact";
    s.innerHTML = `<b>${esc(k.replace(/_/g, " "))}:</b> ${esc(v)}`;
    box.appendChild(s);
  }
}

function renderStats() {
  $("#statTurns").textContent = S.stats.turns;
  $("#statFixes").textContent = S.stats.fixes;
  $("#statHindi").textContent = S.stats.hindi;
}

function setLevel(level, name, score) {
  $("#levelName").textContent = name;
  document.querySelectorAll("#levelSteps span").forEach((el) => {
    const l = Number(el.dataset.l);
    el.classList.toggle("on", l <= level);
    el.classList.toggle("cur", l === level);
  });
  $("#levelHint").textContent = score ? `Score ${score.toFixed(2)} / 5 · updates as you speak` : "Updates as you speak";
}

function setTopicTag(id, label) {
  $("#topicTag").textContent = `${TOPIC_META[id]?.icon ?? "💬"} ${label}`;
}

function recordLatency(m) {
  const f = (arr, v) => {
    if (v != null) arr.push(v);
    if (!arr.length) return "–";
    const avg = Math.round(arr.reduce((a, b) => a + b, 0) / arr.length);
    return `${v != null ? (v / 1000).toFixed(1) + "s" : "–"} · ${(avg / 1000).toFixed(1)}s`;
  };
  $("#lat-stt").textContent = f(S.lat.stt, m.stt_ms);
  $("#lat-llm").textContent = f(S.lat.llm, m.llm_ms);
  $("#lat-first").textContent = f(S.lat.first, m.first_audio_ms);
}

function setStatus(state, label) {
  const p = $("#status");
  p.className = `status ${state}`;
  p.querySelector(".label").textContent = label ?? ({ idle: "Ready", error: "Offline" }[state] || STATE_TEXT[state] || state);
  const orbState = ["listening", "thinking", "transcribing", "speaking", "summarising"].includes(state) ? state : "idle";
  $("#orb").className = `orb ${orbState}`;
  $("#stateText").textContent = STATE_TEXT[state] || (state === "error" ? "Connection lost" : "");
  $("#micBtn").classList.toggle("interrupt", state === "speaking" || state === "thinking");
}

function showView(name) {
  document.body.dataset.view = name;
  for (const v of ["setup", "session", "summary"]) $(`#${v}`).classList.toggle("hidden", v !== name);
}

function showSummary(md) {
  S.summaryMd = md;
  stopPlayback();
  setHandsFree(false); $("#handsFree").checked = false;
  $("#summaryBody").innerHTML = window.marked ? marked.parse(md) : `<pre>${esc(md)}</pre>`;
  showView("summary");
  setStatus("idle", "Session ended");
  window.scrollTo({ top: 0, behavior: "smooth" });
}

let toastTimer;
function toast(text) {
  const t = $("#toast");
  t.textContent = text;
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), 3500);
}

// ---------------------------------------------------------------- setup screen
function buildSetup(cfg) {
  const grid = $("#topicCards");
  for (const t of cfg.topics) {
    const meta = TOPIC_META[t.id] || { icon: "💬", hi: "" };
    const b = document.createElement("button");
    b.type = "button";
    b.className = "topic" + (t.id === S.topic ? " selected" : "");
    b.dataset.id = t.id;
    b.innerHTML = `<span class="t-ic">${meta.icon}</span><span class="t-title">${esc(t.label)}</span><span class="t-hi">${meta.hi}</span>`;
    b.onclick = () => { S.topic = t.id; grid.querySelectorAll(".topic").forEach((x) => x.classList.toggle("selected", x === b)); };
    grid.appendChild(b);
    $("#topicSwitch").add(new Option(`${meta.icon}  ${t.label}`, t.id));
  }
  const chips = $("#levelChips");
  const levels = [{ id: "auto", label: "✨ Not sure" }, ...cfg.levels.map((l) => ({ id: String(l.id), label: l.label }))];
  for (const l of levels) {
    const c = document.createElement("button");
    c.type = "button";
    c.className = "chip" + (l.id === S.level ? " selected" : "");
    c.textContent = l.label;
    c.onclick = () => { S.level = l.id; chips.querySelectorAll(".chip").forEach((x) => x.classList.toggle("selected", x === c)); };
    chips.appendChild(c);
  }
}

function resetSession() {
  $("#log").innerHTML = '<div class="log-empty">Asha is starting the conversation…</div>';
  $("#facts").innerHTML = '<span class="muted small">Tell her about yourself…</span>';
  S.stats = { turns: 0, fixes: 0, hindi: 0 };
  S.lat = { stt: [], llm: [], first: [] };
  renderStats();
  for (const id of ["#lat-stt", "#lat-llm", "#lat-first"]) $(id).textContent = "–";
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
    buildSetup(cfg);
    const warn = [];
    if (!cfg.llm_ready) warn.push("No LLM key configured (GROQ_API_KEY), so Asha can't reply yet.");
    if (!cfg.stt_ready) warn.push("No speech-to-text key (DEEPGRAM_API_KEY / GROQ_API_KEY). Typing only.");
    if (warn.length) { $("#setupWarn").textContent = warn.join(" "); $("#setupWarn").classList.remove("hidden"); }
  }
  connect();
  meterLoop();

  $("#startBtn").onclick = () => {
    audioCtx();          // must be created inside a user gesture
    hookPlayer();
    resetSession();
    ensureMic().catch(() => toast("Microphone blocked. You can still type."));
    $("#topicSwitch").value = S.topic;
    submit({ type: "start", topic: S.topic, level: S.level });
  };
  $("#micBtn").onclick = micClick;
  $("#handsFree").onchange = (e) => setHandsFree(e.target.checked);
  $("#textForm").onsubmit = (e) => {
    e.preventDefault();
    const v = $("#textInput").value.trim();
    if (!v) return;
    if (tutorBusy()) interrupt();
    submit({ type: "text", text: v });
    $("#textInput").value = "";
  };
  $("#hindiBtn").onclick = () => {
    if (tutorBusy()) interrupt();
    submit({ type: "text", text: "Sorry, mujhe samajh nahi aaya. Please Hindi mein samjhao." });
  };
  $("#topicBtn").onclick = () => { if (tutorBusy()) interrupt(); submit({ type: "change_topic", topic: $("#topicSwitch").value }); };
  $("#endBtn").onclick = () => { if (tutorBusy()) interrupt(); setStatus("summarising"); submit({ type: "end" }); };
  $("#restartBtn").onclick = () => showView("setup");
  $("#downloadBtn").onclick = () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([S.summaryMd], { type: "text/markdown" }));
    a.download = "asha-practice-report.md";
    a.click();
  };
  document.addEventListener("keydown", (e) => {   // space = push to talk toggle
    const tag = document.activeElement?.tagName;
    if (e.code === "Space" && !["INPUT", "SELECT", "BUTTON", "TEXTAREA"].includes(tag) && document.body.dataset.view === "session") {
      e.preventDefault(); micClick();
    }
  });
}

init();
