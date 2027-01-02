import { L } from "./lang/index.js";
import { store } from "./store.js";

// The services a model can run on: how the Gateway knows each one, where it is, and which settings it has. Their names are in the language file.
const SERVICES = {
  omlx: { provider: "omlx" },
  ollama: { preset: "ollama", url: "http://127.0.0.1:11434/v1" },
  lmstudio: { preset: "lmstudio", url: "http://127.0.0.1:1234/v1" },
  llamacpp: { preset: "llamacpp", url: "http://127.0.0.1:8080/v1" },
  vllm: { preset: "vllm", url: "http://127.0.0.1:8000/v1" },
  sglang: { preset: "sglang", url: "http://127.0.0.1:30000/v1" },
  deepseek: { preset: "deepseek", url: "https://api.deepseek.com/v1" },
  xai: { preset: "xai", url: "https://api.x.ai/v1" },
  anthropic: { provider: "anthropic", url: "https://api.anthropic.com" },
  zhipu: { preset: "zhipu", url: "https://api.z.ai/api/paas/v4" },
  openai: { preset: "openai", url: "https://api.openai.com/v1" },
  openrouter: { preset: "openrouter", url: "https://openrouter.ai/api/v1" },
  gemini: { provider: "gemini" },
  muse_bridge: { provider: "muse_bridge", model: "meta-muse" },
  custom: { preset: "custom" },
};
export const LOCAL = ["omlx", "ollama", "lmstudio", "llamacpp", "vllm", "sglang"];
export const CLOUD = Object.keys(SERVICES).filter((id) => !LOCAL.includes(id));
const HOSTS = [["deepseek.com", "deepseek"], ["x.ai", "xai"], ["z.ai", "zhipu"], ["bigmodel.cn", "zhipu"], ["openai.com", "openai"], ["openrouter.ai", "openrouter"]];

const hostOf = (url) => { try { return new URL(url.includes("://") ? url : `http://${url}`).hostname.replace(/^\[|\]$/g, ""); } catch (_) { return ""; } };
const isThisMachine = (url) => /^(127\.\d+\.\d+\.\d+|localhost|::1)$/.test(hostOf((url || "").trim()));
// A service on the computer the Gateway runs on. In Docker, 127.0.0.1 is the container itself.
const DOCKER_HOST = "host.docker.internal";
export const beside = (url) => (store.inContainer ? url.replace("127.0.0.1", DOCKER_HOST) : url);
export const placeOf = (url) => (isThisMachine(url) ? (store.inContainer ? "container" : "here") : hostOf((url || "").trim()) === DOCKER_HOST ? "docker" : "away");
// What the hint below the address of a local service is about. An oMLX without an address is the shared one, which is not on that page,
// so there it only says when the address cannot work.
export function hintPlace(id, url) {
  const place = placeOf(url || (id === "omlx" && store.config?.omlx_base_url) || "");
  return id !== "omlx" || place === "container" ? place : "";
}
// Where a watch finds the Gateway. The address this page was opened with is known to work from somewhere else, and in Docker it is the only
// one: the Gateway sees only the addresses of the container. Others are not told a name, because a watch cannot look up most of them.
export function watchUrls(own, { protocol, hostname, port }) {
  const here = protocol === "http:" && /^\d+(\.\d+){3}$/.test(hostname) && !isThisMachine(hostname) ? `ws://${hostname}:${port || 80}/ws/watch` : "";
  return here && !own.includes(here) ? [here, ...own] : own;
}
// Whether a model was never chosen. Two have a shared one in the settings of the Gateway: oMLX, and the Gemini model that comes with the program.
// `form` is what the fields of the page show at the moment.
export function noModelOf(x, config, form = x) {
  const none = (name, shared) => !String(form[name] || "").trim() && !String(shared || "").trim();
  if (!x || x.llm_provider === "muse_bridge") return false;
  if (x.llm_provider === "omlx") return none("llm_model", config.omlx_llm_model);
  const mine = x.id === "gemini" && x.llm_provider === "gemini" ? config : {};
  if (none("llm_model", mine.gemini_text_model)) return true;
  return x.llm_provider === "gemini" && x.voice_pipeline === "gemini_live" && none("gemini_live_model", mine.gemini_live_model);
}
// What a new character begins with: the first model that was set up, or else the first one in the list (C-72)
export const firstModelOf = (models, config) => models.find((x) => x.llm_provider !== "muse_bridge" && !noModelOf(x, config)) || models[0];
export const OPENAI_URL = SERVICES.openai.url; // where an empty address of an OpenAI speech service leads
export const isOfficialOpenAiUrl = (url) => {
  const text = (url || "").trim();
  return !text || hostOf(text).toLowerCase() === "api.openai.com";
};
const isNearby = (name, host = name.replace(/\.$/, "")) => !/[.:]/.test(host) || /\.(local|lan|localhost)$/.test(host) || host === DOCKER_HOST || /^(::1$|f[cd]|fe80:|127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)/.test(host);
// The computer behind an address, the way the Gateway tells whether a stored key still belongs to it. Claude is always asked with https.
export function originOf(url, service = "") {
  const text = (url || "").trim();
  if (!text) return "";
  try { return new URL(text.includes("://") ? text : `${isNearby(hostOf(text)) && service !== "anthropic" ? "http" : "https"}://${text}`).origin; } catch (_) { return text; }
}
// The key for speech: its own one, or the one for recognition when both run on the same computer
export function speechKey(kind, speechUrl, ownKey, hearingUrl, hearingKey) {
  const hearing = originOf(hearingUrl) || (kind === "openai_audio" ? originOf(OPENAI_URL) : ""); // only there an empty address means OpenAI
  return ownKey || (!(speechUrl || "").trim() || originOf(speechUrl) === hearing ? hearingKey : "");
}

// Which service a stored model belongs to. The address decides; the preset may be left over from another one.
export function serviceOf(m) {
  if (m.llm_provider !== "openai_compat") return m.llm_provider;
  const host = (m.llm_base_url || "").trim() ? hostOf(m.llm_base_url.trim()) : "";
  const known = HOSTS.find(([end]) => host === end || host.endsWith(`.${end}`));
  if (known) return known[1];
  return (!host || LOCAL.includes(m.llm_preset)) && SERVICES[m.llm_preset] ? m.llm_preset : "custom";
}

// What a model gets when it moves to another service
export const startOf = (id) => ({ llm_provider: SERVICES[id].provider || "openai_compat", llm_preset: SERVICES[id].preset || "custom", llm_base_url: beside(SERVICES[id].url || ""), llm_model: SERVICES[id].model || "" });

// An oMLX without an address is the shared one, and has its key. One with an address of its own can have a key of its own.
export const takesKey = (id, url) => fieldsOf(id).key && (id !== "omlx" || !!String(url || "").trim());

export const searchesItself = (id) => ["gemini", "anthropic", "deepseek", "xai"].includes(id);
export const savedSearch = () => ({ service: store.config.search_service_now || "none", key: "", url: store.config.searxng_base_url || "" }); // the Gateway never shows a key
// The search service for all models, and what it still lacks. `form` is what its page shows at the moment.
export function searchService({ service, key, url } = savedSearch()) {
  const lacks = { tavily: !key.trim() && !store.config.tavily_api_key_set, searxng: !url.trim() }[service];
  return { id: service, lacks: lacks ? L.settings.searchPage.lacks[service] : "" };
}
// The ways a model can search, and the one that counts. The stored "searxng" means the service that was chosen, whichever that is (C-40).
// Gemini Live can only search with Google: whatever is stored, as long as it is not off, means that.
export function searchOf(x) {
  const A = L.models.answer, S = L.settings.searchPage, service = searchService(), live = x.llm_provider === "gemini" && x.voice_pipeline === "gemini_live";
  const names = {
    off: A.modes.off,
    ...(x.supports_native_search && { native: A.native[serviceOf(x)] || A.modes.native }),
    ...(service.id !== "none" && !live && { searxng: S.services[service.id][0] }),
  };
  const now = x.resolved_search_mode in names ? x.resolved_search_mode : live ? "native" : "off";
  const also = now === "native" && serviceOf(x) === "deepseek" && service.id !== "none" && !service.lacks; // its own search does not go together with tools
  return { names, now, live, unset: service.id === "none", lacks: now === "searxng" ? service.lacks : "", also: also ? S.withTools(S.services[service.id][0]) : "" };
}
export function fieldsOf(id, local = LOCAL.includes(id)) {
  const muse = id === "muse_bridge", claude = id === "anthropic", gemini = id === "gemini";
  return {
    muse, claude, gemini, local,
    xai: id === "xai",
    url: !gemini && !muse,
    key: !muse,
    think: local || claude || id === "deepseek" || id === "zhipu",
    temperature: !gemini && !muse,
  };
}
