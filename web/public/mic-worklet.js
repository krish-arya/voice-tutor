// Microphone capture for streaming speech-to-text.
// Runs on the audio thread: downsamples whatever the device gives (usually 48 kHz) to 16 kHz mono,
// converts to 16-bit PCM and posts one 20 ms frame (320 samples) at a time, with its RMS level so the
// main thread can run voice activity detection without its own analyser.
class MicCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / 16000; // input samples per output sample (3 at 48 kHz)
    this.pos = 0;
    this.acc = 0;
    this.n = 0;
    this.frame = new Int16Array(320);
    this.i = 0;
    this.sq = 0;
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let k = 0; k < ch.length; k++) {
      // box-filter decimation: average the input samples that fall into each output sample
      this.acc += ch[k];
      this.n++;
      this.pos += 1;
      if (this.pos >= this.step) {
        this.pos -= this.step;
        let v = this.acc / this.n;
        this.acc = 0;
        this.n = 0;
        v = v > 1 ? 1 : v < -1 ? -1 : v;
        this.sq += v * v;
        this.frame[this.i++] = v < 0 ? v * 0x8000 : v * 0x7fff;
        if (this.i === this.frame.length) {
          const rms = Math.sqrt(this.sq / this.frame.length);
          this.port.postMessage({ pcm: this.frame.buffer, rms }, [this.frame.buffer]);
          this.frame = new Int16Array(320);
          this.i = 0;
          this.sq = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("mic-capture", MicCapture);
