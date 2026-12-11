// The browser half of the orchestration: socket, microphone streaming, VAD -> protocol, playback,
// and the client side of stale-response protection.
//
// Stale protection: every submission (speech, text, topic change, start, end, interrupt) bumps
// `seq`. The server echoes client_seq on every event of the turn it started, and we only accept
// events whose client_seq === seq. Audio frames carry the server turn id and are only played for the
// turn whose JSON events were accepted. So after an interrupt nothing from the old answer can be
// shown or played, even if it was already in flight.
import * as bank from "./bank";
import { Mic, Vad } from "./mic";
import { Player } from "./player";
import type { Correction, Item, Metrics, ServerEvent, SpokenSegment } from "./types";
import { emptySession, setUI, toast, ui } from "../store";

// Same origin by default (the Python server serves this page). For a split deploy (UI on Vercel, API
// elsewhere) build with VITE_BACKEND_URL=https://your-api.example.com
export const BACKEND = String(import.meta.env.VITE_BACKEND_URL || "").replace(/\/$/, "");
const WS_URL = BACKEND
  ? BACKEND.replace(/^http/, "ws") + "/ws"
  : `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`;

const HINDI_HELP_TEXT = "Sorry, mujhe samajh nahi aaya. Please Hindi mein samjhao.";
const WORD_MAX_MS = 3500;
// No real audio this long after the learner's turn ended: Riya says "Okay." / "Mm-hmm." so the silence doesn't
// feel dead. A speculated reply is usually already playing by then, so most quick turns get no filler.
const FILLER_AFTER_MS = 350;

class TutorClient {
  private ws: WebSocket | null = null;
  private seq = 0;
  private turnId: number | null = null;
  private waiting = false;
  private ctx: AudioContext | null = null;
  readonly mic = new Mic();
  private vad = new Vad(900);
  player: Player | null = null;
  private capturing: "turn" | "word" | null = null;
  private wordTimer = 0;
  private speechEndAt = 0; // perf ms when the learner stopped (for the felt-latency number)
  private felt = new Map<number, number>();
  private corrShown = new Set<number>();
  private wordAudio = new Map<string, string>();
  private wordPlayer = new Audio();
  private reconnectTimer = 0;
  private quietAck = false; // a menu action stopped Riya: no "you interrupted" note
  private fillers: AudioBuffer[] = [];
  private lastFiller = -1;
  private fillerTimer = 0;
  private fillerDue = -1; // seq of the turn whose filler wait has passed
  private heardSeq = -1; // seq of the turn the server confirmed real words for (transcript)

  // ---------------------------------------------------------------- socket
  connect() {
    const ws = new WebSocket(WS_URL);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => setUI((s) => ({ connected: true, phase: s.view === "session" ? s.phase : "idle" }));
    ws.onclose = () => {
      const inSession = ui().view === "session";
      setUI({ connected: false, phase: "offline" });
      this.player?.stop();
      this.capturing = null;
      if (inSession) toast("Connection lost. Start a new session to continue.");
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = window.setTimeout(() => this.connect(), 1500);
    };
    ws.onmessage = (e) => (typeof e.data === "string" ? this.handle(JSON.parse(e.data)) : this.audio(e.data));
    this.ws = ws;
  }

  private send(obj: object) {
    if (this.ws?.readyState !== WebSocket.OPEN) {
      toast("Not connected to the server.");
      return false;
    }
    this.ws.send(JSON.stringify(obj));
    return true;
  }

  private submit(obj: Record<string, unknown>) {
    this.seq += 1;
    this.waiting = true;
    return this.send({ ...obj, client_seq: this.seq });
  }

  // ---------------------------------------------------------------- audio graph
  private ensureAudio() {
    if (!this.ctx) {
      this.ctx = new AudioContext({ latencyHint: "interactive" });
      this.player = new Player(this.ctx, {
        onFirstAudio: (at) => {
          if (this.turnId != null && this.speechEndAt) this.felt.set(this.turnId, Math.max(0, Math.round(at - this.speechEndAt)));
          this.speechEndAt = 0;
          this.patchFelt();
        },
        onSegmentStart: (seq) => {
          this.setSegState(seq, "playing");
          if (!this.capturing) setUI({ phase: "speaking" });
        },
        onSegmentEnd: (seq) => this.setSegState(seq, "done"),
        onIdle: () => {
          if (!this.waiting && !this.capturing && ui().phase !== "summarising") setUI({ phase: "idle" });
        },
      });
    }
    if (this.ctx.state === "suspended") void this.ctx.resume();
    return this.ctx;
  }

  /** 0..1 loudness for the orb: the learner while they talk, Riya while she does. */
  level(): number {
    if (this.capturing) return this.mic.level;
    return this.player?.outputLevel ?? 0;
  }

  private get busy() {
    return this.waiting || !!this.player?.active;
  }

  // ---------------------------------------------------------------- session commands
  async start() {
    const ctx = this.ensureAudio();
    const s = ui();
    this.player!.stop();
    this.corrShown.clear();
    this.felt.clear();
    setUI({ items: [], metrics: [], session: emptySession(), summary: null, pron: null, phase: "thinking" });
    try {
      await this.mic.init(ctx);
      this.mic.onFrame = (pcm, rms) => this.onFrame(pcm, rms);
    } catch (e) {
      toast(`Microphone not available (${(e as Error).name}). You can still type.`);
      setUI({ handsFree: false });
    }
    this.speechEndAt = 0;
    this.submit({ type: "start", topic: s.topic, level: s.level, review: bank.reviewPicks() });
  }

  sendText(text: string) {
    const t = text.trim();
    if (!t) return;
    if (this.capturing === "turn") this.cancelCapture();
    if (this.busy) this.interrupt();
    this.speechEndAt = performance.now();
    this.submit({ type: "text", text: t });
    setUI({ phase: "thinking" });
  }

  askHindi() {
    this.sendText(HINDI_HELP_TEXT);
  }

  changeTopic(topic: string) {
    if (this.busy) this.interrupt(true);
    this.speechEndAt = 0;
    // show it right away; the server confirms with topic_changed
    const label = ui().cfg?.topics.find((t) => t.id === topic)?.label ?? topic;
    setUI((s) => ({ session: { ...s.session, topic, topicLabel: label } }));
    this.submit({ type: "change_topic", topic });
    setUI({ phase: "thinking" });
  }

  end() {
    if (this.capturing) this.cancelCapture();
    if (this.busy) this.interrupt();
    this.submit({ type: "end" });
    setUI({ phase: "summarising", handsFree: ui().handsFree });
  }

  /** Barge-in: stop audio locally right away (no round trip), invalidate the old answer, and tell the
   *  server how much was actually heard so it can fix the conversation history. */
  interrupt(quiet = false) {
    clearTimeout(this.fillerTimer);
    this.quietAck = quiet;
    const played = this.player?.playedCount() ?? 0;
    const tid = this.turnId;
    this.player?.stop();
    this.seq += 1;
    this.waiting = false;
    this.send({ type: "interrupt", turn_id: tid, played_segments: played });
    if (tid != null) {
      setUI((s) => ({
        items: s.items.map((it) =>
          it.kind === "tutor" && it.turnId === tid && it.segments.some((g) => g.state !== "done")
            ? { ...it, interrupted: true, segments: it.segments.map((g) => (g.state === "playing" ? { ...g, state: "done" as const } : g)) }
            : it,
        ),
      }));
    }
  }

  /** The big button. Tap-to-talk: start/stop. Hands-free: stop Riya, or "I'm done" while talking. */
  micButton() {
    this.ensureAudio();
    if (!this.mic.ready) {
      toast("Microphone is blocked. Allow it in the address bar, or type below.");
      return;
    }
    if (this.capturing === "turn") {
      this.endCapture(this.silenceSinceVoice());
      return;
    }
    if (this.busy) {
      this.interrupt();
      setUI({ phase: "idle" });
      if (ui().handsFree) return; // hands-free: tapping just stops her; then simply talk
    }
    if (!ui().handsFree) this.beginCapture("turn");
  }

  setFocusVoice(on: boolean) {
    setUI({ focusVoice: on });
    this.vad.focus = on;
    toast(on ? "Focus on my voice: quieter voices around you are ignored." : "Listening to every voice in the room.");
  }

  setHandsFree(on: boolean) {
    setUI({ handsFree: on });
    this.vad.reset();
    toast(on ? "Hands-free: just talk. You can talk over Riya." : "Tap to talk: press the button (or Space) to start and stop.");
  }

  // ---------------------------------------------------------------- streaming capture
  private onFrame(pcm: ArrayBuffer, rms: number) {
    if (this.capturing && this.ws?.readyState === WebSocket.OPEN) this.ws.send(pcm);
    const s = ui();
    if (s.view !== "session") return;
    const ev = this.vad.process(rms, !!this.player?.active);
    if (!ev) return;
    if (this.capturing === "word") {
      if (ev === "end") this.endCapture(this.vad.silenceMs);
      return;
    }
    if (s.handsFree && !s.pron) {
      if (ev === "start" && !this.capturing && s.phase !== "summarising") {
        if (this.busy) this.interrupt();
        this.beginCapture("turn");
      } else if (this.capturing === "turn") {
        if (ev === "pause") this.send({ type: "listen_pause", silence_ms: this.vad.silenceMs });
        else if (ev === "resume") this.send({ type: "listen_resume" });
        else if (ev === "end") this.endCapture(this.vad.silenceMs);
      }
    } else if (this.capturing === "turn") {
      // tap-to-talk: the learner ends the turn, but if they go quiet before tapping we already start
      if (ev === "pause") this.send({ type: "listen_pause", silence_ms: this.vad.silenceMs });
      else if (ev === "resume") this.send({ type: "listen_resume" });
    }
  }

  private beginCapture(mode: "turn" | "word", word?: string) {
    if (mode === "turn") this.seq += 1;
    if (!this.send({ type: "listen_start", client_seq: this.seq, mode, word })) return;
    for (const f of this.mic.takePreroll()) this.ws!.send(f);
    this.capturing = mode;
    if (mode === "turn") {
      this.waiting = false;
      setUI((s) => ({
        phase: "listening",
        items: [...s.items.filter((i) => i.id !== "live"), { kind: "learner", id: "live", text: "", live: true }],
      }));
    }
  }

  private endCapture(silenceMs: number) {
    const mode = this.capturing;
    if (!mode) return;
    this.capturing = null;
    clearTimeout(this.wordTimer);
    this.speechEndAt = mode === "turn" ? performance.now() - silenceMs : this.speechEndAt;
    this.send({ type: "listen_end", silence_ms: Math.round(silenceMs) });
    if (mode === "turn") {
      this.waiting = true;
      setUI({ phase: "thinking" });
      this.armFiller();
    } else {
      setUI((s) => ({ pron: s.pron && { ...s.pron, status: "checking", message: "Checking…" } }));
    }
  }

  /** A filler for this turn, if its reply hasn't started soon. It also waits for the server to confirm real
   *  words, so noise that ends in "I couldn't hear you" never gets an "Okay." first. */
  private armFiller() {
    clearTimeout(this.fillerTimer);
    this.fillerDue = -1;
    if (!this.fillers.length) return;
    const seq = this.seq;
    this.fillerTimer = window.setTimeout(() => {
      this.fillerDue = seq;
      this.tryFiller();
    }, FILLER_AFTER_MS);
  }

  private tryFiller() {
    const p = this.player;
    if (this.fillerDue !== this.seq || this.heardSeq !== this.seq) return;
    this.fillerDue = -1;
    if (!this.waiting || this.capturing || !p || p.hasStarted || ui().pron) return;
    let i = Math.floor(Math.random() * this.fillers.length);
    if (i === this.lastFiller && this.fillers.length > 1) i = (i + 1) % this.fillers.length; // never twice in a row
    if (p.playFiller(this.fillers[i])) this.lastFiller = i;
  }

  private async gotFillers(items: { data: string }[]) {
    const ctx = this.ensureAudio();
    const out: AudioBuffer[] = [];
    for (const it of items) {
      try {
        const bytes = Uint8Array.from(atob(it.data), (c) => c.charCodeAt(0));
        out.push(await ctx.decodeAudioData(bytes.buffer));
      } catch {
        /* skip a clip the browser can't decode */
      }
    }
    this.fillers = out;
  }

  private cancelCapture() {
    // send a normal end: the server decides it was too short / empty and says so quietly
    this.endCapture(0);
  }

  private silenceSinceVoice() {
    return Math.min(1500, Math.max(0, performance.now() - this.mic.lastVoiceAt));
  }

  // ---------------------------------------------------------------- server -> client
  private audio(buf: ArrayBuffer) {
    if (buf.byteLength < 9 || !this.player) return;
    const dv = new DataView(buf);
    const kind = dv.getUint8(0);
    const seq = dv.getUint16(2, true);
    const tid = dv.getUint32(4, true);
    if (tid !== this.turnId) return; // a turn we never accepted (stale / interrupted)
    const payload = buf.slice(8);
    if (kind === 1) this.player.pushPcm(seq, payload);
    else if (kind === 2) this.player.pushMp3(seq, payload);
  }

  private handle(m: ServerEvent) {
    if (m.client_seq != null && m.client_seq !== this.seq) return; // superseded by a newer submission
    if (m.turn_id != null && m.client_seq != null && this.turnId !== m.turn_id) {
      this.player?.reset();
      this.turnId = m.turn_id;
    }
    switch (m.type) {
      case "session_started":
        setUI((s) => ({
          view: "session",
          session: { ...s.session, topic: m.topic, topicLabel: m.topic_label, level: m.level, levelName: m.level_name, calibrating: !!m.level_auto },
        }));
        if (m.warmup) this.note(`Warm-up · retrying ${m.warmup === 1 ? "a mistake" : `${m.warmup} mistakes`} from your last session`, "warm");
        break;
      case "status":
        if (m.state === "idle") {
          this.waiting = false;
          if (!this.player?.active && !this.capturing) setUI({ phase: "idle" });
        } else if (m.state === "thinking" || m.state === "summarising") {
          if (!this.player?.active && !this.capturing) setUI({ phase: m.state });
        }
        break;
      case "caption":
        if (this.capturing === "turn" || this.waiting)
          this.upsert({ kind: "learner", id: "live", text: m.text, live: true });
        break;
      case "transcript":
        if (m.words?.length) this.vad.learn(); // real speech came back: that was the learner's voice
        setUI((s) => {
          const item: Item = { kind: "learner", id: `u${m.turn_id}`, turnId: m.turn_id, text: m.text, words: m.words, flags: m.flags };
          const i = s.items.findIndex((x) => x.id === "live");
          const items = [...s.items];
          if (i >= 0) items[i] = item;
          else items.push(item);
          return { items, session: { ...s.session, turns: s.session.turns + 1 } };
        });
        bank.flagWords(m.flags);
        this.heardSeq = this.seq;
        // a reply that was ready comes in the same burst as the transcript: give its audio a moment to land
        window.setTimeout(() => this.tryFiller(), 80);
        break;
      case "correction":
        this.showCorrection(m.turn_id!, m.correction);
        break;
      case "segment":
        this.player?.addSegment(m.seq, m.text, m.lang);
        this.addSegment(m.turn_id!, { seq: m.seq, text: m.text, lang: m.lang, role: m.role, state: "queued" });
        break;
      case "segment_done":
        this.player?.endSegment(m.seq);
        break;
      case "tts_fallback":
        this.player?.speakFallback(m.seq, m.text, m.lang);
        break;
      case "tutor":
        this.upsertTutor(m.turn_id!, { reply: m.reply, hindiHelp: m.hindi_help, sayInEnglish: m.say_it_in_english, hint: m.hint ?? null, complete: true });
        if (m.correction) {
          this.showCorrection(m.turn_id!, m.correction);
          // not when it touches a word speech recognition was unsure of: may be a mishearing, not a mistake
          if (m.correction.bankable !== false) bank.addMistake(m.correction, ui().session.topic);
          setUI((s) => ({ session: { ...s.session, fixes: s.session.fixes + 1 } }));
        }
        if (m.say_it_in_english) setUI((s) => ({ session: { ...s.session, hindi: s.session.hindi + 1 } }));
        break;
      case "review_result":
        bank.recordReview(m.id, m.fixed);
        setUI((s) => ({
          items: [...s.items, { kind: "review", id: `r${m.turn_id}`, fixed: m.fixed, said: m.said, corrected: m.corrected }],
          session: { ...s.session, warmTotal: s.session.warmTotal + 1, warmFixed: s.session.warmFixed + (m.fixed ? 1 : 0) },
        }));
        break;
      case "level":
        {
          const found = ui().session.calibrating && !m.calibrating;
          setUI((s) => ({ session: { ...s.session, level: m.level, levelName: m.level_name, score: m.score, calibrating: !!m.calibrating } }));
          if (found) this.note(`Riya found your level: ${m.level_name}. She'll keep adjusting as you go.`, "topic");
        }
        break;
      case "level_changed":
        setUI((s) => ({
          items: [...s.items, { kind: "levelup", id: `l${m.turn_id}`, up: m.new > m.old, oldName: m.old_name, newName: m.new_name, reason: m.reason, style: m.style }],
        }));
        break;
      case "facts":
        setUI((s) => ({ session: { ...s.session, facts: m.all } }));
        break;
      case "topic_changed":
        setUI((s) => ({ session: { ...s.session, topic: m.topic, topicLabel: m.label } }));
        this.note(`New situation: ${m.label}`, "topic");
        break;
      case "no_speech":
        this.vad.forget();
        this.waiting = false;
        setUI((s) => ({ items: s.items.filter((i) => i.id !== "live"), phase: "idle" }));
        toast(m.message);
        break;
      case "error":
        this.waiting = false;
        setUI((s) => ({ items: s.items.filter((i) => i.id !== "live") }));
        this.note(m.message, "err");
        break;
      case "metrics":
        this.addMetrics(m as Metrics);
        break;
      case "interrupt_ack":
        if (m.truncated && !this.quietAck) this.note("You interrupted · Riya stopped and only remembers what you heard", "intr");
        break;
      case "word_audio":
        this.gotWordAudio(m);
        break;
      case "fillers":
        void this.gotFillers(m.items || []);
        break;
      case "pron_result":
        if (m.heard) this.vad.learn();
        else this.vad.forget();
        this.pronResult(m);
        break;
      case "summary":
        this.finishSession(m);
        break;
    }
  }

  // ---------------------------------------------------------------- items
  private note(text: string, tone: "warm" | "topic" | "intr" | "err" | "info") {
    setUI((s) => ({ items: [...s.items, { kind: "note", id: `n${Date.now()}${Math.random()}`, text, tone }] }));
  }

  private upsert(item: Item) {
    setUI((s) => {
      const i = s.items.findIndex((x) => x.id === item.id);
      if (i < 0) return { items: [...s.items, item] };
      const items = [...s.items];
      items[i] = item;
      return { items };
    });
  }

  private upsertTutor(turnId: number, patch: Partial<Extract<Item, { kind: "tutor" }>>) {
    setUI((s) => {
      const id = `a${turnId}`;
      const i = s.items.findIndex((x) => x.id === id);
      const items = [...s.items];
      if (i < 0) items.push({ kind: "tutor", id, turnId, segments: [], ...patch });
      else items[i] = { ...(items[i] as Extract<Item, { kind: "tutor" }>), ...patch };
      return { items };
    });
  }

  private addSegment(turnId: number, seg: SpokenSegment) {
    setUI((s) => {
      const id = `a${turnId}`;
      const i = s.items.findIndex((x) => x.id === id);
      const items = [...s.items];
      if (i < 0) items.push({ kind: "tutor", id, turnId, segments: [seg] });
      else {
        const a = items[i] as Extract<Item, { kind: "tutor" }>;
        if (!a.segments.some((g) => g.seq === seg.seq)) items[i] = { ...a, segments: [...a.segments, seg] };
      }
      return { items };
    });
  }

  private setSegState(seq: number, state: SpokenSegment["state"]) {
    const tid = this.turnId;
    setUI((s) => ({
      items: s.items.map((it) =>
        it.kind === "tutor" && it.turnId === tid
          ? { ...it, segments: it.segments.map((g) => (g.seq === seq && g.state !== "done" ? { ...g, state } : g)) }
          : it,
      ),
    }));
  }

  private showCorrection(turnId: number, c: Correction) {
    if (this.corrShown.has(turnId)) {
      setUI((s) => ({ items: s.items.map((it) => (it.kind === "correction" && it.turnId === turnId ? { ...it, c } : it)) }));
      return;
    }
    this.corrShown.add(turnId);
    setUI((s) => {
      const items = [...s.items];
      const at = items.findIndex((x) => x.id === `u${turnId}`);
      const card: Item = { kind: "correction", id: `c${turnId}`, turnId, c };
      if (at >= 0) items.splice(at + 1, 0, card);
      else items.push(card);
      return { items };
    });
  }

  private addMetrics(m: Metrics) {
    const felt = m.turn_id != null ? this.felt.get(m.turn_id) : undefined;
    setUI((s) => ({ metrics: [...s.metrics, { ...m, felt_ms: felt }].slice(-40) }));
  }

  private patchFelt() {
    setUI((s) => ({
      metrics: s.metrics.map((m) => (m.felt_ms == null && m.turn_id != null && this.felt.has(m.turn_id) ? { ...m, felt_ms: this.felt.get(m.turn_id) } : m)),
    }));
  }

  // ---------------------------------------------------------------- pronunciation spotlight
  openPron(word: string) {
    if (this.player?.active) this.interrupt();
    setUI({ pron: { word, status: "idle", message: "Listen, then tap Say it and say just this word." } });
    this.hearWord();
  }

  closePron() {
    if (this.capturing === "word") {
      this.capturing = null;
      clearTimeout(this.wordTimer);
      this.send({ type: "listen_end", silence_ms: 0 });
    }
    this.wordPlayer.pause();
    setUI({ pron: null });
  }

  hearWord() {
    const p = ui().pron;
    if (!p) return;
    const url = this.wordAudio.get(p.word);
    if (url) {
      this.wordPlayer.src = url;
      void this.wordPlayer.play().catch(() => {});
      return;
    }
    this.send({ type: "say_word", word: p.word });
  }

  sayWord() {
    const p = ui().pron;
    if (!p) return;
    if (this.capturing === "word") {
      this.endCapture(this.silenceSinceVoice());
      return;
    }
    if (this.capturing) return;
    if (!this.mic.ready) {
      toast("Microphone is blocked.");
      return;
    }
    if (this.player?.active) this.interrupt();
    this.wordPlayer.pause();
    this.vad.reset();
    this.beginCapture("word", p.word);
    setUI({ pron: { ...p, status: "listening", message: `Listening… say “${p.word}”` } });
    this.wordTimer = window.setTimeout(() => this.endCapture(0), WORD_MAX_MS);
  }

  private gotWordAudio(m: ServerEvent) {
    if (m.data) {
      const bytes = Uint8Array.from(atob(m.data), (c) => c.charCodeAt(0));
      this.wordAudio.set(m.word, URL.createObjectURL(new Blob([bytes], { type: m.mime })));
    }
    if (ui().pron?.word !== m.word) return;
    if (m.data) {
      this.wordPlayer.src = this.wordAudio.get(m.word)!;
      void this.wordPlayer.play().catch(() => {});
    } else {
      const u = new SpeechSynthesisUtterance(`${m.word}. ${m.word}.`);
      u.lang = "en-IN";
      u.rate = 0.7;
      speechSynthesis.speak(u);
    }
  }

  private pronResult(m: ServerEvent) {
    const p = ui().pron;
    if (!p || p.word !== m.word) return;
    if (m.error) return setUI({ pron: { ...p, status: "bad", message: `Couldn't check that (${m.error}).` } });
    const judged = {
      confidence: m.confidence,
      score: m.score ?? null,
      heardAs: m.heard_as || "",
      ipa: m.ipa || "",
      heardIpa: m.heard_ipa || "",
      issues: m.issues || [],
      tipHi: m.tip_hi || "",
    };
    if (m.ok) {
      bank.wordPassed(m.word);
      setUI((s) => ({
        pron: { ...p, ...judged, status: "good", message: `Clear! That sounded like “${m.word}”.` },
        items: s.items.map((it) =>
          it.kind === "learner" && it.flags ? { ...it, flags: it.flags.map((f) => (f.key === m.word ? { ...f, confidence: 1 } : f)) } : it,
        ),
      }));
      return;
    }
    const heard = m.judge === "audio" && m.heard_as ? m.heard_as : m.heard;
    const msg =
      m.message ||
      (heard ? `It sounded like “${heard}”. Listen once more and try again.` : "Not clear yet. Listen once more and try again.");
    setUI({ pron: { ...p, ...judged, status: "bad", message: msg } });
  }

  // ---------------------------------------------------------------- summary
  private finishSession(m: ServerEvent) {
    const s = ui();
    const felt = s.metrics.map((x) => x.felt_ms).filter((x): x is number => x != null);
    bank.recordSession({
      date: Date.now(), turns: s.session.turns, mistakes: s.session.fixes, warmFixed: s.session.warmFixed,
      warmTotal: s.session.warmTotal, level: s.session.levelName, topic: s.session.topic,
      feltMs: felt.length ? Math.round(felt.reduce((a, b) => a + b, 0) / felt.length) : undefined,
    });
    this.player?.stop();
    this.capturing = null;
    setUI((st) => ({ summary: { markdown: m.markdown, data: m.data }, view: "summary", phase: "idle", pron: null, bankVersion: st.bankVersion + 1 }));
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  backToSetup() {
    setUI((s) => ({ view: "setup", bankVersion: s.bankVersion + 1 }));
  }
}

export const client = new TutorClient();
