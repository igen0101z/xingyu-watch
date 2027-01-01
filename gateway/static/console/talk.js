// The conversation with the active character. It lives here and not in the page, so nothing is missed while another
// page is open.
import { reactive, watch } from "../vendor/vue.js";
import { api, ask, attempt, toast } from "./api.js";
import { L } from "./lang/index.js";
import { send, sendSound } from "./link.js";
import { closeMic, mic, micIsOpening, openMic, silence, voice, wake, watchSpeaks } from "./sound.js";
import { onMessage, store } from "./store.js";

export const talk = reactive({
  messages: [], // with the active character, oldest first
  last: {}, // the newest message of every character
  said: 0, // how often something was said from this page
  state: "idle", // idle, listening, thinking or speaking
  heard: "", // what the microphone understood, until it comes back as a message
  reply: "", // the answer so far, until it comes back as a message
  emotion: "neutral",
  touch: null, // the latest pat or shake: { kind }
  reading: "", // what she just looked at on the watch
  gain: null, // what that did to her affection: { delta, up }
  next: "", // the character who was chosen here, until the Gateway has changed to her
});

export function say(text) {
  wake();
  closeMic(); // written instead of spoken
  const sent = send({ type: "text", text });
  if (sent) talk.said += 1;
  return sent;
}
export const pat = (x = 0.5, y = 0.35) => send({ type: "pet", x, y });
export const speakIn = (language) => send({ type: "set_language", language });
export const meet = (id) => { if (id !== store.activeId && send({ type: "set_profile", profile_id: id })) talk.next = id; };
export async function startOver(id) { // gives whether it was done
  return (await ask({ title: L.chat.clearAsk, text: L.chat.clearWhy, yes: L.chat.clearYes })) && !!(await attempt(() => api(`/api/history/clear?profile_id=${encodeURIComponent(id)}`, {})));
}
// Whoever was talked with last comes first, whoever never was keeps her place at the end
export const lately = () => [...store.profiles].sort((a, b) => (talk.last[b.id]?.timestamp || 0) - (talk.last[a.id]?.timestamp || 0));

let full = -Infinity; // when a recording became too long
export async function listen() {
  if (performance.now() < full + 3000) return; // pressed to finish it: it has been sent, and a new one would end the answer to it
  if (!navigator.mediaDevices?.getUserMedia) { toast(L.chat.micHttps, true); return; }
  if (store.link !== "on") { toast(L.link.lost, true); return; }
  wake();
  try {
    if (!(await openMic(sendSound))) return;
    send({ type: "audio_start", sample_rate: 16000 });
    talk.said += 1;
  } catch (err) {
    closeMic();
    toast(L.chat.micErrors[err.name] || L.chat.micFailed(err.message), true);
  }
}
export function stopListening() {
  const early = micIsOpening(); // let go before it was ready: the Gateway has not heard of it
  if (closeMic()) send({ type: "audio_end" });
  else if (early) isAsking().then((asking) => { if (!asking) toast(L.chat.tooShort, true); });
}
// The browser asks whether this page may hear anything: whoever lets go to answer it has not said anything yet
const isAsking = async () => {
  try { return (await navigator.permissions.query({ name: "microphone" })).state === "prompt"; } catch (_) { return false; }
};
/** Nobody is here any more to see that it is on. What was said until now counts. */
export const leaveMic = () => (micIsOpening() ? closeMic() : stopListening());
watch(() => store.link, (link) => { if (link !== "on") closeMic(); });

// ---------------- what happens on the other side ----------------
// An expression fades after a while, but not before she has finished speaking. The times are those of the watch.
const HOLD = { happy: 4800, shy: 3000, excited: 5500, surprised: 4200, thinking: 4500 };
let calm = 0;
function feel(emotion) {
  talk.emotion = emotion in HOLD ? emotion : "neutral";
  clearTimeout(calm);
  if (emotion in HOLD) calm = setTimeout(relax, HOLD[emotion]);
}
function relax() {
  if (voice.here || voice.there || talk.state !== "idle") calm = setTimeout(relax, 900);
  else talk.emotion = "neutral";
}

// What she says to a pat or a shake never becomes a message. It goes away after she has said it.
let tidy = 0;
function tidyUp() {
  clearTimeout(tidy);
  tidy = setTimeout(() => { if (voice.here || voice.there) tidyUp(); else talk.heard = talk.reply = ""; }, 3500);
}

// A new character may get the id of a deleted one, but not the last thing she said
const tidyList = () => {
  const gone = (id) => !store.profiles.some((p) => p.id === id);
  for (const id of Object.keys(talk.last)) if (gone(id)) delete talk.last[id];
  if (talk.next === store.activeId || gone(talk.next)) talk.next = "";
};
onMessage("profiles_updated", tidyList);
onMessage("profile_changed", tidyList);

let who = "";
onMessage("welcome", (msg) => {
  who = store.activeId;
  silence();
  Object.assign(talk, { messages: msg.history || [], last: msg.last_messages || {}, state: "idle", heard: "", reply: "", next: "" });
});
onMessage("profile_changed", (msg) => {
  const other = who !== store.activeId; // also arrives after a change of settings, with the same character
  who = store.activeId;
  if (msg.history) talk.messages = msg.history;
  if (!other) return;
  closeMic(); // what was being said was meant for the other one; the Gateway has dropped it as well
  silence();
  Object.assign(talk, { heard: "", reply: "", reading: "", gain: null });
  feel("neutral");
  if (who) toast(L.chat.now(msg.profile?.name || who));
});
onMessage("chat_message", ({ message }) => {
  talk.last[message.profile_id] = message;
  if (message.profile_id !== store.activeId) return;
  if (!talk.messages.some((m) => m.id === message.id)) talk.messages.push(message); // the history that has just come can have it already
  if (talk.messages.length > 240) talk.messages.splice(0, 120); // the Gateway keeps 120; a page can stay open for weeks
  if (message.role === "user") talk.heard = "";
  else talk.reply = "";
});
onMessage("history_cleared", (msg) => {
  delete talk.last[msg.profile_id];
  delete store.organizing[msg.profile_id]; // there is nothing left to go through
  if (msg.profile_id !== store.activeId) return;
  closeMic();
  silence();
  Object.assign(talk, { messages: [], heard: "", reply: "" });
  toast(L.chat.cleared);
});
onMessage("status", ({ state }) => {
  talk.state = state;
  clearTimeout(tidy);
  if (state === "idle") tidyUp();
  if (state === "listening") talk.heard = "";
  if (state === "listening" || state === "thinking") talk.reply = "";
});
onMessage("user_transcript", (msg) => { talk.heard = msg.text; });
onMessage("subtitle", (msg) => {
  if (talk.state !== "idle") talk.reply = msg.append ? talk.reply + msg.text : msg.text;
});
// The words that follow a pat or a shake come with "neutral", which would end the expression at once
let touched = -Infinity;
const touch = (kind) => { touched = performance.now(); talk.touch = { kind }; };
onMessage("emotion", (msg) => { if (msg.emotion !== "neutral" || performance.now() > touched + 2500) feel(msg.emotion); });
onMessage("pet_event", () => touch("pat"));
onMessage("shake_event", () => { touch("shake"); feel("surprised"); });
onMessage("audio_start", () => watchSpeaks(Infinity));
onMessage("audio_end", (msg) => { if (voice.there) watchSpeaks(msg.remaining || 0); });
onMessage("clear_audio", silence);
onMessage("error", (msg) => { talk.next = ""; toast(msg.message, true); }); // it may be why the character was not changed
onMessage("notice", (msg) => toast(msg.message, false, 6000)); // the answer comes all the same, but this is said only once
onMessage("recording_full", (msg) => { full = performance.now(); closeMic(); toast(msg.message, true); }); // the Gateway has ended it, and answers already
watch(() => [store.voice.asr, store.voice.tts].includes("backup"), (now) => { if (now) toast(L.chat.backupVoice); });

let unread = 0, ungain = 0;
onMessage("telemetry_badge", (msg) => {
  talk.reading = msg.text || "";
  clearTimeout(unread);
  unread = setTimeout(() => { talk.reading = ""; }, 8500);
});
onMessage("affection_updated", (msg) => {
  if (msg.profile_id !== store.activeId || !msg.delta) return;
  talk.gain = { delta: msg.delta, up: !!msg.leveled_up };
  if (msg.leveled_up) toast(L.chat.closer(msg.affection.level, msg.affection.title));
  clearTimeout(ungain);
  ungain = setTimeout(() => { talk.gain = null; }, msg.leveled_up ? 7000 : 4500);
});
