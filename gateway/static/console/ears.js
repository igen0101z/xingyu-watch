// Takes the microphone's sound on a thread of its own, so a busy page leaves no holes in a recording, and hands over
// 16-bit samples at the rate the gateway wants, twenty times a second.
const RATE = 16000;
registerProcessor("ears", class extends AudioWorkletProcessor {
  piece = new Int16Array(RATE / 20);
  filled = 0;
  step = sampleRate / RATE; // samples of the microphone for one of ours
  due = this.step;
  seen = 0;
  sum = 0;
  count = 0;

  process([[sound = []]]) {
    for (const value of sound) {
      this.sum += value;
      this.count += 1;
      this.seen += 1;
      if (this.seen < this.due) continue;
      // the average of the samples in between: taking only every third one adds a whistle to the voice
      const v = Math.max(-1, Math.min(1, this.sum / this.count));
      this.piece[this.filled++] = v < 0 ? v * 0x8000 : v * 0x7fff;
      this.due += this.step;
      this.sum = this.count = 0;
      if (this.filled < this.piece.length) continue;
      this.port.postMessage(this.piece.slice().buffer);
      this.filled = 0;
    }
    return true;
  }
});
