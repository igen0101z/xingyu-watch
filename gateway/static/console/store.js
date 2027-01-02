// What the gateway told us. Only apply() changes it; pages read it and are redrawn by Vue.
import { computed, reactive } from "../vendor/vue.js";
import { L } from "./lang/index.js";

const NO_UPDATES = { version: "", latest: "", newer: false, url: "", checked_at: 0, watch_app: "", watch_app_url: "" }; // latest: "" until GitHub has told the gateway (C-79)

export const store = reactive({
  page: "",
  part: "", // what comes after the page in the address, such as network in #settings/network
  item: "", // third segment of the address, such as qianwen in #settings/voices/qianwen
  link: "connecting", // connecting, on, lost, login, setup
  activeId: "",
  profiles: [],
  models: [],
  voices: [],
  presetVoices: [],
  voiceProviders: [],
  muse: {},
  rigs: {},
  drawings: { state: "ready", bytes: 0, done: 0, notice_url: "" }, // of the characters that come with it: ready, missing, loading, failed or none
  config: {},
  updates: NO_UPDATES,
  watchOn: false,
  watches: [],
  pairing: { active: false, until: 0 },
  telemetry: null, // the watch's readings; null until the gateway has told us
  voice: {}, // speech recognition (asr) and speech (tts): main, backup, offline or none
  memoryStats: null,
  organizing: {}, // whose conversations are being gone through for memories because somebody pressed the button here
  mcpServers: [],
  storageWarnings: [],
  firstTime: false, // nobody has been talked to yet
  passwordSet: false, // there is a password to sign in with, besides the access key
  inContainer: false, // the Gateway runs in Docker
  keyInLog: false, // the first key was made by the Gateway, and only its log says it
});

const listeners = new Map();
// For pages that keep a list of their own, such as memories. Returns the function that stops listening.
export function onMessage(type, fn) {
  if (!listeners.has(type)) listeners.set(type, new Set());
  listeners.get(type).add(fn);
  return () => listeners.get(type).delete(fn);
}

export const watchNow = computed(() => (store.watchOn ? "on" : store.watches.length ? "away" : "off")); // away: we know one, but its app is closed

// Something to update: the gateway, or the app of a watch
export const toUpdate = computed(() => store.updates.newer || store.watches.some((w) => w.app_is_old));

// Until when a watch can be paired. The Gateway tells how many seconds are left, because the clocks of two machines differ.
export const pairingOf = (p) => (p?.active ? { active: true, until: Date.now() + (p.expires_in || 0) * 1000 } : { active: false, until: 0 });

let watchesRev = 0;
// The list of watches comes in messages and in answers, and one can overtake the other: an older list changes nothing
export function applyWatches(state, always = false) {
  if (!state || !(always || state.rev > watchesRev)) return;
  watchesRev = state.rev || 0;
  store.watches = state.watches || [];
  store.pairing = pairingOf(state.pairing);
}

export function apply(msg) {
  if (msg.type === "welcome") {
    store.activeId = msg.profile_id || "";
    store.watchOn = !!msg.watch_connected;
    store.storageWarnings = msg.storage_warnings || [];
    store.inContainer = !!msg.in_container;
    store.firstTime = !!msg.first_time;
    store.updates = msg.updates || NO_UPDATES; // an older gateway, after going back to it, says nothing
    applyWatches(msg.watches_state, true);
  }
  if (msg.type === "profile_changed") store.activeId = msg.active_id ?? store.activeId; // "" when nobody is left
  if (Array.isArray(msg.profiles)) store.profiles = msg.profiles;
  if (Array.isArray(msg.model_profiles)) store.models = msg.model_profiles;
  if (Array.isArray(msg.voice_profiles)) store.voices = msg.voice_profiles;
  if (Array.isArray(msg.preset_voices)) store.presetVoices = msg.preset_voices;
  if (Array.isArray(msg.voice_providers)) store.voiceProviders = msg.voice_providers;
  if (msg.muse_status) store.muse = msg.muse_status;
  if (msg.type === "muse_status" && msg.status) store.muse = msg.status;
  if (msg.rigs) store.rigs = msg.rigs;
  if (msg.drawings) store.drawings = msg.drawings;
  if (msg.type === "updates") store.updates = msg.updates;
  if (msg.config) { store.config = msg.config; store.passwordSet = !!msg.config.console_password_set; }
  if (msg.watch_telemetry) store.telemetry = msg.watch_telemetry;
  if (msg.voice_service_status) store.voice = msg.voice_service_status;
  if (msg.type === "voice_service_status") store.voice = msg;
  if (msg.memory_stats) store.memoryStats = msg.memory_stats;
  if (msg.mcp_servers) store.mcpServers = msg.mcp_servers;
  if (msg.type === "chat_message" && msg.message.role === "assistant") store.firstTime = false;
  if (msg.type === "watch_status") store.watchOn = !!msg.connected;
  if (msg.type === "watches_updated") applyWatches(msg);
  if (msg.type === "watch_telemetry") store.telemetry = msg.telemetry || {};
  if (msg.type === "memory_updated" && msg.stats) store.memoryStats = msg.stats;
  if (msg.type === "mcp_updated" && msg.servers) store.mcpServers = msg.servers;
  if (msg.type === "rig_updated") store.rigs = { ...store.rigs, [msg.avatar_id]: { ...store.rigs[msg.avatar_id], ...msg } };
  if (msg.type === "rig_deleted") store.rigs = Object.fromEntries(Object.entries(store.rigs).filter(([id]) => id !== msg.avatar_id));
  if (msg.type === "storage_warning") store.storageWarnings = msg.warnings || [];
  if (msg.type === "affection_updated" && profileById(msg.profile_id)) profileById(msg.profile_id).affection = msg.affection;
  listeners.get(msg.type)?.forEach((fn) => fn(msg));
}

// An answer that brings one character: the same as in the message that follows, only sooner
export const putProfile = (p) => { if (p?.id) store.profiles = store.profiles.map((x) => (x.id === p.id ? p : x)); };
// An answer that brings the lists, for example after a character was added
export function takeLists(d) {
  if (Array.isArray(d.profiles)) store.profiles = d.profiles;
  if (Array.isArray(d.model_profiles)) store.models = d.model_profiles;
  if (Array.isArray(d.voice_profiles)) store.voices = d.voice_profiles;
}
// The voice service a model speaks through: its own, or the one everybody shares
export const hasOwnVoice = (model) => ![undefined, "", "shared_omlx", "gemini_live"].includes(model?.voice_pipeline);
export function voiceServiceOf(model) {
  if (!hasOwnVoice(model)) return store.config.shared_voice_provider || "omlx";
  return model.voice_pipeline === "custom_omlx" ? "omlx" : model.voice_pipeline;
}

export const PRESET_VOICES = { zh: "Serena", ja: "Ono_Anna", en: "Ryan" }; // when none was chosen
// The language whose group of a voice is used to speak `language`, or "" when it has none at all: the Gateway chooses in the same way
export function groupFor(voice, language) {
  const groups = voice?.languages || {};
  const complete = (g) => g && (g.source === "preset" || (g.source === "voice_design" && g.instruct) || (g.source === "voice_clone" && g.has_ref_audio && g.ref_text));
  return [language, "zh", ...Object.keys(groups)].find((l) => complete(groups[l])) || "";
}
// What to say about a character who copies a recording in another language to speak this one, because there is none in it
export function borrowsVoice(profile, language = profile.language_mode) {
  const model = modelById(profile.model_profile_id), voice = voiceById(profile.voice_profile_id), used = groupFor(voice, language);
  if (!used || used === language || voice.languages[used].source !== "voice_clone" || model?.voice_pipeline === "gemini_live") return "";
  if (!store.voiceProviders.find((s) => s.id === voiceServiceOf(model))?.capabilities?.voice_clone) return "";
  return L.shared.borrowed(L.chat.languages[language], L.chat.languages[used]);
}

// The drawing of a character, or "" when she has none
export const drawingOf = (profile) => { const id = profile?.avatar_id || profile?.id; return store.rigs[id] ? id : ""; };
// One from before C-23 has no name of its own, but that of the character it was made for
export const drawingName = (id) => (store.rigs[id]?.named ? store.rigs[id].name : profileById(id)?.name || store.rigs[id]?.name || id);

export const profileById = (id) => store.profiles.find((p) => p.id === id);
export const modelById = (id) => store.models.find((m) => m.id === id);
export const voiceById = (id) => store.voices.find((v) => v.id === id);
export const bondOf = (profile) => (store.config.affection_enabled !== false && profile.affection) || null; // null too with Meta Muse
export const active = computed(() => profileById(store.activeId));
