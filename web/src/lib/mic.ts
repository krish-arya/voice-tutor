// Microphone: 16 kHz PCM frames from an AudioWorklet, a pre-roll buffer, and an energy VAD.
//
// The VAD drives the server's speculation:
//   start  -> ~80 ms of voice          (begin streaming, including 300 ms of pre-roll, so nothing is clipped)
//   pause  -> 200 ms of quiet          (server finalises the words and starts thinking, output held)
//   resume -> voice again before end   (server throws the speculative answer away)
//   end    -> HANGOVER ms of quiet     (learner is done: the held answer is released)
// A learner-friendly hangover (they pause to think) costs no latency, because the work starts at "pause".
//
// Focus on the learner's voice ("only I should count, not people around me"):
//   1. the browser's own voice isolation, where it has one (voiceIsolation constraint), on top of
//      echo cancellation and noise suppression;
//   2. a near-field gate: the learner is close to the mic, so their voice arrives much louder than
//      someone talking across the room or a TV. Each time the server confirms a real utterance
//      (a transcript came back) the VAD learns how loud this learner is. From then on, voices well
//      below that level can't start a turn or interrupt Riya, and while the learner is talking,
//      background chatter below it counts as silence, so it can't keep their turn open.
// It's level, not voice identity: a second person speaking as close to the mic still gets through.

export type VadEvent = "start" | "pause" | "resume" | "end";

const FRAME_MS = 20;
const PREROLL_FRAMES = 15; // 300 ms
const NEAR_START = 0.35; // a voice must reach this share of the learner's level to start / resume a turn (~-9 dB)
const NEAR_SILENCE = 0.3; // while they talk, anything under this share is background (~-10 dB)
const NEAR_CAP = 0.04; // never demand more than this RMS, so a learner who once spoke loudly isn't locked out
const LEARN_MIN_FRAMES = 10; // 200 ms of voice before an utterance can teach us the learner's level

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
  focus = true; // near-field gate on (the "Focus on my voice" switch)
  learner: number | null = null; // typical RMS of the learner's voice, learned from confirmed utterances
  private voiced: number[] = []; // RMS of voiced frames in the current utterance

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

  /** The server confirmed the last utterance was real speech: remember how loud this learner is. */
  learn() {
    const v = this.voiced;
    this.voiced = [];
    if (v.length < LEARN_MIN_FRAMES) return;
    const med = [...v].sort((a, b) => a - b)[Math.floor(v.length / 2)];
    this.learner = this.learner == null ? med : this.learner * 0.6 + med * 0.4;
  }

  /** The last utterance was not speech (no words came back): don't learn from it. */
  forget() {
    this.voiced = [];
  }

  /** Minimum level for a voice to count as the learner (0 = no gate yet). */
  private near(share: number) {
    return this.focus && this.learner != null ? Math.min(NEAR_CAP, this.learner * share) : 0;
  }

  /** tutorSpeaking: raise the bar so leftover echo of Riya's voice doesn't count as the learner. */
  process(rms: number, tutorSpeaking: boolean): VadEvent | null {
    if (this.calibrating > 0) {
      this.calibrating--;
      this.floor = Math.max(0.004, this.floor * 0.85 + rms * 0.15);
      return null;
    }
    let thr = Math.max(0.012, this.floor * 3);
    if (tutorSpeaking) thr *= 2.5;
    const startThr = Math.max(thr, this.near(NEAR_START));
    const voiced = rms > startThr;
    if (!this.speaking) {
      if (voiced) {
        if (++this.above >= this.startFrames) {
          this.speaking = true;
          this.paused = false;
          this.below = 0;
          this.voiced = [];
          return "start";
        }
      } else {
        this.above = 0;
        if (!tutorSpeaking) this.floor = this.floor * 0.985 + rms * 0.015;
      }
      return null;
    }
    if (rms > thr) this.voiced.push(rms);
    if (rms < Math.max(thr * 0.7, this.near(NEAR_SILENCE))) {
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
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
        // the OS/browser's own "voice isolation" (keeps the main voice, removes other sounds) where it exists;
        // browsers that don't know it ignore it
        voiceIsolation: true,
      } as MediaTrackConstraints,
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
