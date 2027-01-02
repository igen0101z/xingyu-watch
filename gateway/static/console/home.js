// Can she be talked to? What the Gateway found out when it was asked, and how the home page puts it: three stars, one
// sentence, and at most one thing to do next. The page always looks the same; only this changes.
import { reactive } from "../vendor/vue.js";
import { api, attempt, toast } from "./api.js";
import { L } from "./lang/index.js";
import { noModelOf } from "./services.js";
import { active, hasOwnVoice, modelById, store, voiceServiceOf } from "./store.js";

const W = L.home;

export const found = reactive({ of: "", model: null, voice: null, busy: false, failed: "", why: "" }); // failed: what could not be asked about
// What the answer is about. Once something of it was changed, the answer from before says nothing any more.
const about = () => JSON.stringify([store.activeId, modelById(active.value?.model_profile_id), Object.entries(store.config).filter(([k]) => /^(shared_voice|backup_voice|omlx)_/.test(k))]);
let asked = 0, wanted = false; // wanted: somebody pressed the button, and waits for the answer
export async function look(pressed = false) {
  const mine = ++asked, what = about();
  wanted ||= pressed;
  found.busy = true;
  let d = null, why = "";
  try { d = await api("/api/ready"); } catch (err) { why = err.message; }
  if (mine !== asked) return;
  if (why && wanted && found.of === about()) toast(L.failed(why), true); // the older answer stays, and does not say it
  wanted = false;
  Object.assign(found, { failed: why && what, why });
  if (d) { Object.assign(found, { of: d.profile_id === store.activeId ? what : "", model: d.model, voice: d.voice }); store.firstTime = d.first_time; }
  found.busy = false;
}
export const goWithout = (what) => attempt(() => api("/api/config", { [`home_without_${what}`]: true }));

// state: done, bad (set up, but away), warn (something else stands in), todo, off (not wanted), wait (not known yet)
function modelStar(m) {
  const star = { id: "model", name: W.stars.model, who: m?.name || "", to: m ? `#settings/model/${encodeURIComponent(m.id)}` : "#settings/model" };
  if (found.of !== about() || !found.model) return { ...star, state: "wait", text: found.failed === about() ? W.unchecked : W.wait };
  const { state, error } = found.model;
  if (state === "ok") return { ...star, state: "done", text: W.reachable };
  if (state === "unset") return { ...star, state: "todo", text: W.unset, error };
  return { ...star, state: "bad", text: W.away, error };
}
function voiceStar(m, model) {
  const star = { id: "voice", name: W.stars.voice, who: store.voiceProviders.find((p) => p.id === voiceServiceOf(m))?.label || "", to: hasOwnVoice(m) ? model.to : "#settings/voice" };
  if (model.state === "wait" || !found.voice) return { ...star, state: "wait", text: model.text };
  if (found.voice.state === "live") return { ...star, who: W.live, state: model.state, text: model.text, to: model.to }; // the model speaks itself
  // somebody may have needed it in vain since the page was opened
  const now = ["offline", "backup"].find((s) => [found.voice.state, store.voice.asr, store.voice.tts].includes(s)) || found.voice.state;
  const { error } = found.voice;
  if (now === "main") return { ...star, state: "done", text: W.reachable };
  if (now === "backup") return { ...star, state: "warn", text: W.backup, error };
  if (now === "offline") return { ...star, state: "bad", text: W.away, error };
  return store.config.home_without_voice ? { ...star, who: "", state: "off", text: W.unused } : { ...star, who: "", state: "todo", text: W.unset };
}
function watchStar() {
  const one = store.watches.find((w) => w.connected) || store.watches[0], star = { id: "watch", name: W.stars.watch, who: one?.name || "", to: "#settings/network" };
  if (store.watchOn) return { ...star, state: "done", text: W.connected };
  if (one) return { ...star, state: "done", text: W.offline }; // its app is closed most of the day: nothing is wrong
  return store.config.home_without_watch ? { ...star, state: "off", text: W.unused } : { ...star, state: "todo", text: W.unpaired };
}

const sentence = (text) => (!text || text.endsWith(L.stop) ? text || "" : text + L.stop);
export function tell() {
  const profile = active.value, m = modelById(profile?.model_profile_id);
  const model = modelStar(m), voice = voiceStar(m, model), watch = watchStar(), stars = [model, voice, watch];
  const S = W.says, away = (star, words) => ({ title: words.title(star.who), text: sentence(star.error) + words.text, bad: star.state === "bad", again: true, to: star.to, go: words.go });
  const say = ([title, text], card = null) => ({ stars, title, text, card, canTalk: model.state === "done" });
  const next = (star, words) => { star.now = true; return { title: words.title, text: words.text, to: star.to, go: words.go, without: star.id === "model" ? "" : star.id }; };

  if (!profile) return { ...say(store.firstTime ? S.first : S.nobody), first: true, canTalk: false };
  if (model.state === "wait" && found.failed === about()) return say(S.unchecked, { title: W.cards.unchecked, text: sentence(found.why), again: true });
  if (model.state === "wait") return say(S.wait);
  if (model.state === "todo" && store.firstTime && noModelOf(m, store.config)) return say(S.welcome, next(model, W.cards.first));
  if (model.state === "todo") return say(S.modelUnset(profile.name), away(model, W.cards.modelUnset));
  if (model.state === "bad") return say(S.modelAway, away(model, m.is_local_endpoint ? W.cards.modelHome : W.cards.modelCloud));
  if (voice.state === "bad") return say(S.voiceAway, away(voice, W.cards.voiceAway));
  if (voice.state === "warn") return say(S.voiceBackup, away(voice, W.cards.voiceBackup));
  if (voice.state === "todo") return say(S.canTalk, next(voice, W.cards.voice));
  if (watch.state === "todo") return say(S.canTalk, next(watch, W.cards.watch));
  return say(S.allGood(profile.name, L.chat.languages[profile.language_mode] || ""));
}
