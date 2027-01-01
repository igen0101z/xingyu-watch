// Speech from the gateway, and the microphone
import { reactive } from "../vendor/vue.js";

const RATE = 24000; // what the gateway sends: 16-bit samples, one channel

// Who is speaking: this page, or the watch while its words appear here
export const voice = reactive({ here: false, there: false });

let speaker = null, meter = null, wave = null, next = 0, rest = 0;
const queue = new Set();

// Browsers play sound only after the first click or key on a page
export function wake() {
  if (!speaker) {
    speaker = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: RATE });
    meter = speaker.createAnalyser();
    meter.fftSize = 1024;
    meter.connect(speaker.destination);
    wave = new Float32Array(meter.fftSize);
  }
  if (speaker.state !== "running") speaker.resume();
}
for (const type of ["click", "keydown"]) addEventListener(type, wake, { once: true });

export function playSpeech(data) {
  const samples = new Int16Array(data);
  if (!speaker || !samples.length) return; // nobody has clicked here yet: it must not all come out later
  clearTimeout(rest);
  wake();
  const sound = speaker.createBuffer(1, samples.length, RATE), channel = sound.getChannelData(0);
  for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 32768;
  const source = speaker.createBufferSource();
  source.buffer = sound;
  source.connect(meter);
  source.onended = () => {
    queue.delete(source);
    if (queue.size) return;
    voice.here = false;
    rest = setTimeout(() => speaker.suspend(), 8000); // an open loudspeaker keeps a laptop awake
  };
  next = Math.max(speaker.currentTime + 0.02, next);
  source.start(next);
  next += sound.duration;
  queue.add(source);
  voice.here = true;
  voice.there = false;
}

export function silence() {
  for (const source of queue) { source.onended = null; source.stop(); }
  queue.clear();
  next = 0;
  voice.here = false;
  watchSpeaks(0);
}

// The watch speaks for so many more seconds
let quiet = 0;
export function watchSpeaks(seconds) {
  clearTimeout(quiet);
  voice.there = seconds > 0 && !voice.here;
  if (voice.there && seconds < Infinity) quiet = setTimeout(() => { voice.there = false; }, seconds * 1000);
}

// How far the mouth is open now, 0 to 1. The factor is the one the watch uses.
export function mouth(t) {
  if (voice.here) {
    meter.getFloatTimeDomainData(wave);
    let sum = 0;
    for (const v of wave) sum += v * v;
    return Math.min(1, Math.sqrt(sum / wave.length) * 4.2);
  }
  if (!voice.there) return 0;
  const pause = Math.sin(t * 1.9) + Math.sin(t * 0.83 + 1) > 1.35; // no sound to follow here: made-up syllables
  return pause ? 0 : Math.abs(Math.sin(t * 12.2)) * (0.52 + 0.3 * Math.sin(t * 5.1));
}

// ---------------- microphone ----------------
export const mic = reactive({ on: false, level: 0 });
let input = null;

export async function openMic(onSound) {
  let stream, context;
  input?.leave(); // pressed again before it was ready: only one of them would ever be closed
  const mine = (input = { leave() { // whatever there is of it so far: a microphone that is on must never be left behind
    stream?.getTracks().forEach((t) => t.stop());
    if (context && context.state !== "closed") context.close();
  } });
  const letGo = () => input !== mine; // before it was ready
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
    if (!letGo()) {
      context = new (window.AudioContext || window.webkitAudioContext)();
      // Safari can leave it asleep, as the click is long over by now, and then only silence is recorded. A second at most:
      // waking it can take for ever, for example during a phone call, and the button must not wait for that
      const awake = Promise.race([context.resume().catch(() => {}), new Promise((go) => setTimeout(go, 1000))]);
      await context.audioWorklet.addModule(new URL("./ears.js", import.meta.url));
      await awake;
    }
    if (letGo()) { mine.leave(); return false; }
    const node = new AudioWorkletNode(context, "ears");
    node.port.onmessage = ({ data }) => {
      if (letGo()) return;
      let sum = 0;
      for (const v of new Int16Array(data)) sum += (v / 32768) ** 2;
      mic.level = Math.min(1, Math.sqrt((sum * 2) / data.byteLength) * 6);
      onSound(data);
    };
    context.createMediaStreamSource(stream).connect(node);
    node.connect(context.destination); // silent; some browsers only run what leads to the loudspeaker
  } catch (err) {
    mine.leave();
    if (letGo()) return false; // nobody waits for it any more, and by now another one may be on
    throw err;
  }
  mic.on = true;
  return true;
}

export const micIsOpening = () => !!input && !mic.on;

export function closeMic() {
  const was = input, on = mic.on;
  input = null;
  mic.on = false;
  mic.level = 0;
  was?.leave();
  return on;
}
