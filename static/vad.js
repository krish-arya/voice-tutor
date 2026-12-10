// Tiny energy-based voice activity detector for hands-free mode / barge-in.
//
// Not as good as a neural VAD (Silero etc.) but zero dependencies and good enough with the
// browser's echo cancellation on. While the tutor is speaking the threshold is raised, so
// leftover echo of Asha's own voice doesn't count as the learner interrupting.
"use strict";

class VAD {
  constructor(stream, { onSpeechStart, onSpeechEnd, isTutorSpeaking = () => false } = {}) {
    this.onSpeechStart = onSpeechStart;
    this.onSpeechEnd = onSpeechEnd;
    this.isTutorSpeaking = isTutorSpeaking;

    this.ctx = new (window.AudioContext || window.webkitAudioContext)();
    const src = this.ctx.createMediaStreamSource(stream);
    this.analyser = this.ctx.createAnalyser();
    this.analyser.fftSize = 1024;
    src.connect(this.analyser);
    this.buf = new Float32Array(this.analyser.fftSize);

    this.frameMs = 30;
    this.startFrames = 5;        // ~150ms above threshold to count as speech
    this.endFrames = 30;         // ~900ms of quiet ends the utterance
    this.echoFactor = 2.5;       // stricter while the tutor talks
    this.floor = 0.01;           // noise floor, learned during the first ~0.8s and while quiet
    this.calibrating = 27;

    this.speaking = false;
    this.above = 0;
    this.below = 0;
    this.timer = setInterval(() => this.tick(), this.frameMs);
  }

  rms() {
    this.analyser.getFloatTimeDomainData(this.buf);
    let sum = 0;
    for (const v of this.buf) sum += v * v;
    return Math.sqrt(sum / this.buf.length);
  }

  tick() {
    const level = this.rms();
    if (this.calibrating > 0) {
      this.calibrating--;
      this.floor = Math.max(0.004, this.floor * 0.8 + level * 0.2);
      return;
    }
    let threshold = Math.max(0.015, this.floor * 3);
    if (this.isTutorSpeaking()) threshold *= this.echoFactor;

    if (!this.speaking) {
      if (level > threshold) {
        if (++this.above >= this.startFrames) {
          this.speaking = true;
          this.below = 0;
          this.onSpeechStart?.();
        }
      } else {
        this.above = 0;
        // slowly track background noise while nobody is talking
        if (!this.isTutorSpeaking()) this.floor = this.floor * 0.98 + level * 0.02;
      }
    } else if (level < threshold * 0.7) {
      if (++this.below >= this.endFrames) {
        this.speaking = false;
        this.above = 0;
        this.onSpeechEnd?.();
      }
    } else {
      this.below = 0;
    }
  }

  stop() {
    clearInterval(this.timer);
    this.ctx.close();
  }
}

window.VAD = VAD;
