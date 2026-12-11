// Gapless playback of Riya's streamed voice.
//
// The server sends each sentence ("segment") as a stream of raw PCM chunks (s16le, 24 kHz). Chunks are
// scheduled back-to-back on the Web Audio clock the moment they arrive, so the first syllable plays
// ~40 ms after the first bytes land. Segments always play in order: chunks of a later segment wait
// until the earlier one has been fully received. An mp3 segment (edge fallback) is decoded whole, and
// a segment the server couldn't voice at all is read by the browser's speech synthesis.

const PCM_RATE = 24000;
const LEAD_S = 0.04; // jitter buffer before the first chunk
const SEGMENT_GAP_S = 0.07; // a breath between sentences
const FILLER_GAP_S = 0.12; // between "Okay." and the real reply

interface Seg {
  seq: number;
  kind: "pcm" | "mp3" | "speech";
  chunks: ArrayBuffer[];
  mp3?: ArrayBuffer;
  text?: string;
  lang?: string;
  ended: boolean;
  startAt?: number; // audio-clock time this segment starts playing
}

export interface PlayerEvents {
  onSegmentStart?: (seq: number) => void;
  onSegmentEnd?: (seq: number) => void;
  onFirstAudio?: (atPerfMs: number) => void;
  onIdle?: () => void;
}

export class Player {
  readonly analyser: AnalyserNode;
  private out: GainNode;
  private segs = new Map<number, Seg>();
  private cur = 0;
  private nextTime = 0;
  private sources = new Set<AudioBufferSourceNode>();
  private timers = new Set<number>();
  private busy = false; // decoding mp3 / speaking fallback
  private started = false;
  private gen = 0;
  private level = 0;
  private buf = new Float32Array(512);
  private filler: AudioBufferSourceNode | null = null;
  private fillerEnd = 0;

  constructor(private ctx: AudioContext, private ev: PlayerEvents = {}) {
    this.out = ctx.createGain();
    this.analyser = ctx.createAnalyser();
    this.analyser.fftSize = 512;
    this.out.connect(this.analyser).connect(ctx.destination);
  }

  /** New turn: drop anything queued from the previous one (a filler said for this turn keeps playing). */
  reset() {
    this.stop(true);
  }

  /** Has any of the current turn's real audio been scheduled yet? */
  get hasStarted(): boolean {
    return this.started;
  }

  /** A short "Okay." while the reply is on its way. Only into silence; real audio queues behind it. */
  playFiller(buf: AudioBuffer): boolean {
    if (this.started || this.busy || this.sources.size) return false;
    const at = this.ctx.currentTime + LEAD_S;
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(this.out);
    src.onended = () => {
      this.sources.delete(src);
      if (this.filler === src) this.filler = null;
      this.checkIdle();
    };
    src.start(at);
    this.sources.add(src);
    this.filler = src;
    this.fillerEnd = at + buf.duration;
    this.nextTime = this.fillerEnd + FILLER_GAP_S;
    return true;
  }

  addSegment(seq: number, text: string, lang: string) {
    if (!this.segs.has(seq)) this.segs.set(seq, { seq, kind: "pcm", chunks: [], ended: false, text, lang });
  }

  pushPcm(seq: number, data: ArrayBuffer) {
    const s = this.segs.get(seq);
    if (!s) return;
    s.chunks.push(data);
    this.pump();
  }

  pushMp3(seq: number, data: ArrayBuffer) {
    const s = this.segs.get(seq);
    if (!s) return;
    s.kind = "mp3";
    s.mp3 = data;
    s.ended = true;
    this.pump();
  }

  speakFallback(seq: number, text: string, lang: string) {
    this.segs.set(seq, { seq, kind: "speech", chunks: [], ended: true, text, lang });
    this.pump();
  }

  endSegment(seq: number) {
    const s = this.segs.get(seq);
    if (s) {
      s.ended = true;
      this.pump();
    }
  }

  /** Segments the learner has actually started hearing (sent with an interrupt). */
  playedCount(): number {
    const now = this.ctx.currentTime;
    let n = 0;
    for (const s of this.segs.values()) if (s.startAt !== undefined && s.startAt <= now + 0.01) n++;
    return n;
  }

  get active(): boolean {
    return this.busy || this.ctx.currentTime < this.nextTime - 0.01 || this.segs.has(this.cur);
  }

  /** Smoothed output level 0..1 (drives the orb while Riya speaks). */
  get outputLevel(): number {
    this.analyser.getFloatTimeDomainData(this.buf);
    let sum = 0;
    for (const v of this.buf) sum += v * v;
    const rms = Math.sqrt(sum / this.buf.length);
    this.level = this.level * 0.6 + Math.min(1, rms * 5) * 0.4;
    return this.level;
  }

  stop(keepFiller = false) {
    this.gen++;
    const keep = keepFiller && this.filler && this.fillerEnd > this.ctx.currentTime ? this.filler : null;
    for (const s of this.sources) {
      if (s === keep) continue;
      try {
        s.onended = null;
        s.stop();
      } catch {
        /* already stopped */
      }
    }
    this.sources.clear();
    for (const t of this.timers) clearTimeout(t);
    this.timers.clear();
    if (this.busy) speechSynthesis.cancel();
    this.segs.clear();
    this.cur = 0;
    this.nextTime = 0;
    this.busy = false;
    this.started = false;
    this.filler = keep;
    if (keep) {
      this.sources.add(keep);
      this.nextTime = this.fillerEnd + FILLER_GAP_S;
    }
  }

  // ------------------------------------------------------------------ scheduling
  private pump() {
    while (!this.busy) {
      const s = this.segs.get(this.cur);
      if (!s) return;
      if (s.kind === "speech") return this.playSpeech(s);
      if (s.kind === "mp3") return this.playMp3(s);
      while (s.chunks.length) this.schedule(s, pcmToBuffer(this.ctx, s.chunks.shift()!));
      if (!s.ended) return;
      this.finishSegment(s);
    }
  }

  private finishSegment(s: Seg) {
    this.cur++;
    if (s.startAt !== undefined) this.nextTime += SEGMENT_GAP_S;
    const endIn = Math.max(0, this.nextTime - this.ctx.currentTime);
    this.later(endIn * 1000, () => {
      this.ev.onSegmentEnd?.(s.seq);
      this.checkIdle();
    });
  }

  private schedule(s: Seg, buf: AudioBuffer) {
    const now = this.ctx.currentTime;
    const at = Math.max(this.nextTime, now + LEAD_S);
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(this.out);
    src.onended = () => {
      this.sources.delete(src);
      this.checkIdle();
    };
    src.start(at);
    this.sources.add(src);
    this.nextTime = at + buf.duration;
    if (s.startAt === undefined) {
      s.startAt = at;
      const inMs = (at - now) * 1000;
      if (!this.started) {
        this.started = true;
        this.ev.onFirstAudio?.(performance.now() + inMs);
      }
      this.later(inMs, () => this.ev.onSegmentStart?.(s.seq));
    }
  }

  private playMp3(s: Seg) {
    this.busy = true;
    const gen = this.gen;
    this.ctx
      .decodeAudioData(s.mp3!.slice(0))
      .then((buf) => {
        if (gen !== this.gen) return;
        this.busy = false;
        this.schedule(s, buf);
        this.finishSegment(s);
        this.pump();
      })
      .catch(() => {
        if (gen !== this.gen) return;
        this.busy = false;
        this.finishSegment(s);
        this.pump();
      });
  }

  private playSpeech(s: Seg) {
    // wait for scheduled audio to finish, then let the browser read it
    const wait = Math.max(0, this.nextTime - this.ctx.currentTime) * 1000;
    this.busy = true;
    const gen = this.gen;
    this.later(wait, () => {
      if (gen !== this.gen) return;
      s.startAt = this.ctx.currentTime;
      if (!this.started) {
        this.started = true;
        this.ev.onFirstAudio?.(performance.now());
      }
      this.ev.onSegmentStart?.(s.seq);
      const u = new SpeechSynthesisUtterance(s.text || "");
      u.lang = s.lang === "hi" ? "hi-IN" : "en-IN";
      u.onend = u.onerror = () => {
        if (gen !== this.gen) return;
        this.busy = false;
        this.nextTime = this.ctx.currentTime;
        this.cur++;
        this.ev.onSegmentEnd?.(s.seq);
        this.pump();
        this.checkIdle();
      };
      speechSynthesis.speak(u);
    });
  }

  private later(ms: number, fn: () => void) {
    const t = window.setTimeout(() => {
      this.timers.delete(t);
      fn();
    }, ms);
    this.timers.add(t);
  }

  private checkIdle() {
    if (!this.active && this.sources.size === 0) this.ev.onIdle?.();
  }
}

function pcmToBuffer(ctx: AudioContext, data: ArrayBuffer): AudioBuffer {
  const pcm = new Int16Array(data);
  const buf = ctx.createBuffer(1, pcm.length, PCM_RATE);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
  return buf;
}
