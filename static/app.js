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
  warm: { fixed: 0, total: 0 },  // warm-up results this session
  recMode: null,       // "turn" | "word" while recording
  pron: null,          // word open in the practice sheet
  wordAudio: {},       // word -> object URL of Asha saying it slowly
  wordPlayer: new Audio(),
  wordTimer: null,
  levelName: "",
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
      if (m.warmup) addEvent(`🔁 Warm-up · retrying ${m.warmup === 1 ? "a mistake" : m.warmup + " mistakes"} from your last session`, "warm");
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
      addLearner(m.text, m.words, m.flags);
      bankFlagWords(m.flags);
      S.stats.turns++; renderStats();
      break;
    case "tutor": hideTyping(); renderTutor(m); if (m.correction) bankAddMistake(m.correction); break;
    case "review_result": renderReview(m); bankReview(m); break;
    case "word_audio": gotWordAudio(m); break;
    case "pron_result": showPronResult(m); break;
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
    case "summary": bankRecordSession(); showSummary(m.markdown); break;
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

async function startRecording(mode = "turn") {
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
    S.rec = null; S.recMode = null;
    clearTimeout(S.wordTimer);
    $("#micBtn").classList.remove("rec");
    $("#pronRec").classList.remove("rec");
    if (mode === "word") { finishWordRecording(blob, dur); return; }
    if (dur < 350 || blob.size < 1500) { toast("That was too short. Keep talking a little longer."); setStatus("idle"); return; }
    submit({ type: "audio", data: await blobToB64(blob), mime: blob.type, duration_ms: dur });
    setStatus("transcribing");
  };
  S.rec = rec;
  S.recMode = mode;
  S.recStart = Date.now();
  rec.start();
  if (mode === "word") {
    $("#pronRec").classList.add("rec");
    $("#pronRec .lbl").textContent = "Stop";
    setPronResult(`Listening… say <b>${esc(S.pron)}</b>`);
    S.wordTimer = setTimeout(stopRecording, 3500);  // one word never needs longer
    return;
  }
  $("#micBtn").classList.add("rec");
  setStatus("listening");
}

function stopRecording() { if (S.rec && S.rec.state !== "inactive") S.rec.stop(); }

async function micClick() {
  if (S.rec) { stopRecording(); return; }
  if (S.pron) closePron();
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
      if (S.rec || S.pron) return;    // practice sheet open: the learner is drilling a word
      if (tutorBusy()) interrupt();
      await startRecording();
    },
    onSpeechEnd: () => { if (S.recMode === "turn") stopRecording(); },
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

function addLearner(text, words, flags) {
  const d = document.createElement("div");
  d.className = "msg learner";
  if (words?.length && flags?.length) {
    const byIndex = new Map(flags.map((f) => [f.index, f]));
    words.forEach((w, i) => {
      if (i) d.append(" ");
      const f = byIndex.get(i);
      if (!f) { d.append(w); return; }
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pw";
      b.dataset.key = f.key;
      b.textContent = w;
      b.title = `Asha heard this word only ${Math.round(f.confidence * 100)}% clearly. Tap to practise it.`;
      b.onclick = () => openPron(f.key);
      d.append(b);
    });
    const hint = document.createElement("span");
    hint.className = "pw-hint";
    hint.textContent = flags.length === 1 ? "🎯 Asha wasn't sure about 1 word. Tap it to practise" : `🎯 Asha wasn't sure about ${flags.length} words. Tap to practise`;
    d.append(hint);
  } else {
    d.textContent = text;
  }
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

function renderReview(m) {
  S.warm.total++; if (m.fixed) S.warm.fixed++;
  const d = document.createElement("div");
  d.className = `review ${m.fixed ? "ok" : "again"}`;
  d.innerHTML =
    `<div class="rv-head">${m.fixed ? "✅ Fixed from last time" : "🔁 Not quite yet, keep practising"}</div>` +
    `<div class="c-row"><s>${esc(m.said)}</s><span>→</span><span class="better">${esc(m.corrected)}</span></div>` +
    `<small>${m.fixed ? "Removed from your mistake bank 🎉" : "It stays in your mistake bank for next time"}</small>`;
  append(d);
}

// ---------------------------------------------------------------- pronunciation spotlight
function openPron(key) {
  S.pron = key;
  $("#pronWord").textContent = key;
  $("#pronRec .lbl").textContent = "Say it";
  setPronResult("Listen, then tap <b>Say it</b> and say just this word.");
  $("#pronSheet").classList.remove("hidden");
  const log = $("#log"); log.scrollTop = log.scrollHeight;  // the sheet takes space from the log
  hearWord();
}

function closePron() {
  if (S.recMode === "word") { S.rec.onstop = null; S.rec.stop(); S.rec = null; S.recMode = null; }
  clearTimeout(S.wordTimer);
  $("#pronRec").classList.remove("rec");
  S.wordPlayer.pause();
  S.pron = null;
  $("#pronSheet").classList.add("hidden");
}

function hearWord() {
  if (!S.pron) return;
  if (S.playing) interrupt();      // don't talk over Asha
  const url = S.wordAudio[S.pron];
  if (url) { S.wordPlayer.src = url; S.wordPlayer.play().catch(() => {}); return; }
  send({ type: "say_word", word: S.pron });
}

function gotWordAudio(m) {
  if (m.data) S.wordAudio[m.word] = URL.createObjectURL(b64ToBlob(m.data, m.mime));
  if (m.word !== S.pron) return;
  if (m.data) { S.wordPlayer.src = S.wordAudio[m.word]; S.wordPlayer.play().catch(() => {}); return; }
  const u = new SpeechSynthesisUtterance(`${m.word}. ${m.word}.`);
  u.lang = "en-IN"; u.rate = 0.7;
  speechSynthesis.speak(u);
}

async function pronRecClick() {
  if (S.recMode === "word") { stopRecording(); return; }
  if (S.rec) return;
  if (S.playing) interrupt();
  S.wordPlayer.pause();
  await startRecording("word");
}

async function finishWordRecording(blob, dur) {
  $("#pronRec .lbl").textContent = "Say it";
  if (!S.pron) return;
  if (dur < 350 || blob.size < 1500) { setPronResult("That was too short. Hold on a moment longer."); return; }
  setPronResult("Checking…");
  send({ type: "pron_check", word: S.pron, data: await blobToB64(blob), mime: blob.type, duration_ms: dur });
}

function showPronResult(m) {
  if (m.word !== S.pron) return;
  if (m.error) { setPronResult(`Couldn't check that (${esc(m.error)}).`, "bad"); return; }
  if (m.ok) {
    const pct = m.confidence != null ? ` <span class="pct">${Math.round(m.confidence * 100)}% clear</span>` : "";
    setPronResult(`✓ Clear! Asha heard <b>${esc(m.word)}</b>.${pct}`, "good");
    document.querySelectorAll(`.pw[data-key="${CSS.escape(m.word)}"]`).forEach((b) => b.classList.add("ok"));
    bankWordPassed(m.word);
  } else if (m.message) {
    setPronResult(esc(m.message), "bad");
  } else {
    setPronResult(m.heard ? `Asha heard “${esc(m.heard)}”. Listen once more and try again.` : "Not clear yet. Listen once more and try again.", "bad");
  }
}

function setPronResult(html, cls = "") {
  const r = $("#pronResult");
  r.className = `pron-result ${cls}`;
  r.innerHTML = html;
}

// ---------------------------------------------------------------- mistake bank (this browser only)
// Corrections and unclear words are saved as they happen, so closing the tab mid-session loses nothing.
// The next session sends the top unfixed mistakes to the server, which opens with a warm-up on them.
const BANK_KEY = "asha.bank.v1";
const normTxt = (t) => String(t || "").toLowerCase().replace(/[^\w\s']/g, " ").replace(/\s+/g, " ").trim();

function bankLoad() {
  try {
    const b = JSON.parse(localStorage.getItem(BANK_KEY) || "{}");
    return { mistakes: b.mistakes || [], words: b.words || [], sessions: b.sessions || [] };
  } catch { return { mistakes: [], words: [], sessions: [] }; }
}
function bankSave(b) { try { localStorage.setItem(BANK_KEY, JSON.stringify(b)); } catch { /* storage full / disabled */ } }

function hashId(t) {
  let h = 5381;
  for (const ch of t) h = ((h << 5) + h + ch.charCodeAt(0)) | 0;
  return "m" + (h >>> 0).toString(36);
}

function bankAddMistake(c) {
  const b = bankLoad();
  const id = hashId(normTxt(c.original) + "|" + normTxt(c.corrected));
  const old = b.mistakes.find((x) => x.id === id);
  if (old) { old.count++; old.fixed = false; old.date = Date.now(); }
  else b.mistakes.push({ id, said: c.original, corrected: c.corrected, explanation_hi: c.explanation_hi, kind: c.kind,
    severity: c.severity, topic: S.topic, date: Date.now(), count: 1, tries: 0, fixed: false });
  // keep it small: drop the oldest fixed ones first, then the oldest overall
  b.mistakes.sort((x, y) => (x.fixed - y.fixed) || (y.date - x.date));
  b.mistakes = b.mistakes.slice(0, 60);
  bankSave(b);
}

function bankReview(m) {
  const b = bankLoad();
  const it = b.mistakes.find((x) => x.id === m.id);
  if (it) { it.tries++; if (m.fixed) { it.fixed = true; it.fixedAt = Date.now(); } }
  bankSave(b);
}

function bankFlagWords(flags) {
  if (!flags?.length) return;
  const b = bankLoad();
  for (const f of flags) {
    const w = b.words.find((x) => x.word === f.key);
    if (w) { w.lowest = Math.min(w.lowest, f.confidence); w.passed = false; }
    else b.words.push({ word: f.key, lowest: f.confidence, passed: false, date: Date.now() });
  }
  b.words = b.words.slice(-80);
  bankSave(b);
}

function bankWordPassed(word) {
  const b = bankLoad();
  const w = b.words.find((x) => x.word === word);
  if (w) w.passed = true;
  bankSave(b);
}

function reviewPicks() {          // up to 2 unfixed mistakes: serious ones first, then the most recent
  return bankLoad().mistakes.filter((m) => !m.fixed)
    .sort((a, b) => ((b.severity === "major") - (a.severity === "major")) || (b.date - a.date))
    .slice(0, 2)
    .map(({ id, said, corrected, explanation_hi }) => ({ id, said, corrected, explanation_hi }));
}

function bankRecordSession() {
  const b = bankLoad();
  b.sessions.push({ date: Date.now(), turns: S.stats.turns, mistakes: S.stats.fixes, warmFixed: S.warm.fixed,
    warmTotal: S.warm.total, level: S.levelName, topic: S.topic });
  b.sessions = b.sessions.slice(-30);
  bankSave(b);
}

function renderBankCard() {
  const b = bankLoad();
  const todo = b.mistakes.filter((m) => !m.fixed).length;
  const fixed = b.mistakes.filter((m) => m.fixed).length;
  const words = b.words.filter((w) => !w.passed).length;
  const card = $("#bankCard");
  if (!b.mistakes.length && !b.words.length && !b.sessions.length) { card.classList.add("hidden"); return; }
  card.classList.remove("hidden");
  $("#bankTitle").textContent = todo
    ? `Warm-up ready: ${Math.min(2, todo)} mistake${Math.min(2, todo) > 1 ? "s" : ""} from last time`
    : "Your mistake bank is clear 🎉";
  const bits = [`${b.sessions.length} session${b.sessions.length === 1 ? "" : "s"}`, `${fixed} fixed`, `${todo} to practise`];
  if (words) bits.push(`${words} word${words > 1 ? "s" : ""} to say clearly`);
  $("#bankSub").textContent = bits.join(" · ");
}

// Single-series bar chart: corrections per session, today highlighted. Plain HTML so it inherits the theme.
function renderProgress() {
  const b = bankLoad();
  const box = $("#progress");
  const sessions = b.sessions.slice(-8);
  const fixedAll = b.mistakes.filter((m) => m.fixed).length;
  const todo = b.mistakes.filter((m) => !m.fixed).length;
  const clearWords = b.words.filter((w) => w.passed).length;
  const tiles = [
    [S.warm.total ? `${S.warm.fixed}/${S.warm.total}` : "–", "fixed from last time"],
    [fixedAll, "mistakes fixed so far"],
    [todo, "still in your bank"],
    [clearWords, "words now said clearly"],
  ].map(([v, l]) => `<div class="tile"><b>${v}</b><small>${l}</small></div>`).join("");

  let chart = "";
  if (sessions.length >= 2) {
    const max = Math.max(1, ...sessions.map((s) => s.mistakes));
    const cols = sessions.map((s, i) => {
      const last = i === sessions.length - 1;
      const day = last ? "Today" : new Date(s.date).toLocaleDateString(undefined, { day: "numeric", month: "short" });
      const h = Math.max(3, Math.round((s.mistakes / max) * 100));
      const tip = `${day}: ${s.mistakes} correction${s.mistakes === 1 ? "" : "s"} in ${s.turns} turn${s.turns === 1 ? "" : "s"}`;
      return `<div class="col${last ? " now" : ""}" tabindex="0" data-tip="${esc(tip)}" aria-label="${esc(tip)}">` +
        `${last ? `<span class="val">${s.mistakes}</span>` : ""}<span class="bar" style="height:${h}%"></span><span class="x">${esc(day)}</span></div>`;
    }).join("");
    const prev = sessions[sessions.length - 2].mistakes, now = sessions[sessions.length - 1].mistakes;
    const trend = now < prev ? `Down from ${prev} last time. Nice progress!` : now > prev ? `Up from ${prev} last time. Longer talks find more to fix, and that's fine.` : `Same as last time (${prev}).`;
    chart = `<div class="chart"><div class="chart-title">Corrections per session <span class="muted">${esc(trend)}</span></div>` +
      `<div class="plot" role="img" aria-label="Corrections per session">${cols}</div></div>`;
  } else {
    chart = `<p class="first-note">📌 Your first session is saved in this browser. Next time, Asha opens with a quick warm-up on these mistakes, and this report starts tracking your progress.</p>`;
  }
  box.innerHTML = `<div class="tiles">${tiles}</div>${chart}`;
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
  S.levelName = name;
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
  if (S.pron) closePron();
  renderProgress();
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
  S.warm = { fixed: 0, total: 0 };
  if (S.pron) closePron();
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
    if (!cfg.llm_ready) warn.push("No LLM key configured (OPENAI_API_KEY or GROQ_API_KEY), so Asha can't reply yet.");
    if (!cfg.stt_ready) warn.push("No speech-to-text key (DEEPGRAM_API_KEY / GROQ_API_KEY). Typing only.");
    if (warn.length) { $("#setupWarn").textContent = warn.join(" "); $("#setupWarn").classList.remove("hidden"); }
  }
  renderBankCard();
  connect();
  meterLoop();

  $("#startBtn").onclick = () => {
    audioCtx();          // must be created inside a user gesture
    hookPlayer();
    resetSession();
    ensureMic().catch(() => toast("Microphone blocked. You can still type."));
    $("#topicSwitch").value = S.topic;
    submit({ type: "start", topic: S.topic, level: S.level, review: reviewPicks() });
  };
  $("#pronClose").onclick = closePron;
  $("#pronHear").onclick = hearWord;
  $("#pronRec").onclick = pronRecClick;
  $("#bankReset").onclick = () => {
    if (!confirm("Forget all saved mistakes, words and past sessions in this browser?")) return;
    localStorage.removeItem(BANK_KEY);
    renderBankCard();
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
  $("#restartBtn").onclick = () => { renderBankCard(); showView("setup"); };
  $("#downloadBtn").onclick = () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([S.summaryMd], { type: "text/markdown" }));
    a.download = "asha-practice-report.md";
    a.click();
  };
  document.addEventListener("keydown", (e) => {   // space = push to talk toggle
    const tag = document.activeElement?.tagName;
    if (e.code === "Space" && !["INPUT", "SELECT", "BUTTON", "TEXTAREA"].includes(tag) && document.body.dataset.view === "session") {
      e.preventDefault();
      if (S.pron) pronRecClick(); else micClick();
    }
    if (e.code === "Escape" && S.pron) closePron();
  });
}

init();
