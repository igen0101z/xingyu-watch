// Browser-side audio conversion (24 kHz mono 16-bit WAV, max 12 s) and binary audio API helpers for voices.
import { refused } from "./api.js";
import { L } from "./lang/index.js";
import { OURS } from "./ours.js";
import { store } from "./store.js";

export const REF_SAMPLE_RATE = 24000;
export const REF_MAX_SECONDS = 12.0;

export const wavSeconds = (bytes) => (bytes > 0 ? Math.max(1, Math.round(bytes / (REF_SAMPLE_RATE * 2))) : 0);

export async function convertFileTo24kMonoWav(file) {
  const arrayBuf = await file.arrayBuffer();
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx || typeof OfflineAudioContext === "undefined") {
    throw new Error("AudioContext unavailable");
  }
  const decodeCtx = new AudioCtx();
  let decoded;
  try {
    decoded = await decodeCtx.decodeAudioData(arrayBuf.slice(0));
  } finally {
    decodeCtx.close().catch(() => {});
  }
  const dur = Math.min(decoded.duration, REF_MAX_SECONDS);
  const frameCount = Math.max(1, Math.floor(dur * REF_SAMPLE_RATE));
  const offline = new OfflineAudioContext(1, frameCount, REF_SAMPLE_RATE);
  const src = offline.createBufferSource();
  src.buffer = decoded;
  src.connect(offline.destination);
  src.start(0);
  const rendered = await offline.startRendering();
  const samples = rendered.getChannelData(0);

  const dataBytes = samples.length * 2;
  const wavBuf = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(wavBuf);
  const writeStr = (off, str) => {
    for (let i = 0; i < str.length; i++) view.setUint8(off + i, str.charCodeAt(i));
  };
  writeStr(0, "RIFF");
  view.setUint32(4, 36 + dataBytes, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, REF_SAMPLE_RATE, true);
  view.setUint32(28, REF_SAMPLE_RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeStr(36, "data");
  view.setUint32(40, dataBytes, true);
  let offset = 44;
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    offset += 2;
  }
  return {
    blob: new Blob([wavBuf], { type: "audio/wav" }),
    durationSec: dur,
    trimmed: decoded.duration > REF_MAX_SECONDS,
  };
}

async function rawFetch(url, options) {
  let res;
  try {
    res = await fetch(url, { ...options, headers: { ...OURS, ...options.headers } });
  } catch (_) {
    throw new Error(L.noAnswer);
  }
  if (res.ok) return res;
  const err = await res.json().catch(() => ({}));
  refused(err);
  throw new Error(typeof err.detail === "string" ? err.detail : err.error || L.httpError(res.status));
}

export async function uploadRefWav(vpId, lang, blob, filename) {
  const fd = new FormData();
  fd.append("file", blob, filename);
  const res = await rawFetch(`/api/voice-profiles/${encodeURIComponent(vpId)}/ref-audio?lang=${lang}`, { method: "POST", body: fd });
  const data = await res.json().catch(() => ({}));
  if (Array.isArray(data.voice_profiles)) store.voices = data.voice_profiles;
  return data;
}

export async function fetchVoiceTestWav(vpId, body) {
  const res = await rawFetch(`/api/voice-profiles/${encodeURIComponent(vpId)}/test`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.blob();
}
