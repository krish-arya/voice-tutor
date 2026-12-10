// Microphone: 16 kHz PCM frames from an AudioWorklet, a pre-roll buffer, and an energy VAD.
//
// The VAD drives the server's speculation:
//   start  -> ~80 ms of voice          (begin streaming, including 300 ms of pre-roll, so nothing is clipped)
//   pause  -> 200 ms of quiet          (server finalises the words and starts thinking, output held)
//   resume -> voice again before end   (server throws the speculative answer away)
//   end    -> HANGOVER ms of quiet     (learner is done: the held answer is released)
// A learner-friendly hangover (they pause to think) costs no latency, because the work starts at "pause".

export type VadEvent = "start" | "pause" | "resume" | "end";

const FRAME_MS = 20;
const PREROLL_FRAMES = 15; // 300 ms

export class Vad {
  floor = 0.008;
  calibrating = 25; // ~0.5 s to learn the room's noise floor
  speaking = false;
  paused = false;
  above = 0;
  below = 0;
  startFrames = 4;
  pauseFrames = 10;
  endFrames: number;

  constructor(hangoverMs = 900) {
    this.endFrames = Math.round(hangoverMs / FRAME_MS);
  }

  get silenceMs() {
    return this.below * FRAME_MS;
  }

  reset() {
    this.speaking = this.paused = false;
    this.above = this.below = 0;
  }

  /** tutorSpeaking: raise the bar so leftover echo of Asha's voice doesn't count as the learner. */
  process(rms: number, tutorSpeaking: boolean): VadEvent | null {
    if (this.calibrating > 0) {
      this.calibrating--;
      this.floor = Math.max(0.004, this.floor * 0.85 + rms * 0.15);
      return null;
    }
    let thr = Math.max(0.012, this.floor * 3);
    if (tutorSpeaking) thr *= 2.5;
    const voiced = rms > thr;
    if (!this.speaking) {
      if (voiced) {
        if (++this.above >= this.startFrames) {
          this.speaking = true;
          this.paused = false;
          this.below = 0;
          return "start";
        }
      } else {
        this.above = 0;
        if (!tutorSpeaking) this.floor = this.floor * 0.985 + rms * 0.015;
      }
      return null;
    }
    if (rms < thr * 0.7) {
      this.below++;
      if (this.below === this.pauseFrames) {
        this.paused = true;
        return "pause";
      }
      if (this.below >= this.endFrames) {
        this.speaking = this.paused = false;
        this.above = 0;
        return "end";
      }
    } else if (voiced || this.below < this.pauseFrames) {
      this.below = 0;
      if (this.paused) {
        this.paused = false;
        return "resume";
      }
    }
    return null;
  }
}

export class Mic {
  stream: MediaStream | null = null;
  node: AudioWorkletNode | null = null;
  level = 0; // smoothed, 0..1, for the UI
  lastVoiceAt = 0; // performance.now() of the last frame clearly above the noise floor
  onFrame: ((pcm: ArrayBuffer, rms: number) => void) | null = null;
  private ring: ArrayBuffer[] = [];

  async init(ctx: AudioContext) {
    if (this.node) return;
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    await ctx.audioWorklet.addModule("/mic-worklet.js");
    const src = ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(ctx, "mic-capture");
    const mute = ctx.createGain();
    mute.gain.value = 0; // keep the node pulled by the graph without playing the mic back
    src.connect(this.node).connect(mute).connect(ctx.destination);
    this.node.port.onmessage = (e: MessageEvent<{ pcm: ArrayBuffer; rms: number }>) => {
      const { pcm, rms } = e.data;
      this.level = this.level * 0.6 + Math.min(1, rms * 6) * 0.4;
      if (rms > 0.02) this.lastVoiceAt = performance.now();
      this.ring.push(pcm);
      if (this.ring.length > PREROLL_FRAMES) this.ring.shift();
      this.onFrame?.(pcm, rms);
    };
  }

  /** The last 300 ms of audio, to send right after listen_start so the first syllable isn't lost. */
  takePreroll(): ArrayBuffer[] {
    const r = this.ring;
    this.ring = [];
    return r;
  }

  get ready() {
    return !!this.node;
  }
}
