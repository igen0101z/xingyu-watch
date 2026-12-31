// Which voice is used with a model: the shared service, Gemini Live, or a service of its own
import { computed, ref } from "../../vendor/vue.js";
import { api, ask, attempt } from "../api.js";
import { keepKeysHome } from "../draft.js";
import { L } from "../lang/index.js";
import { noModelOf, OPENAI_URL, originOf, speechKey } from "../services.js";
import { store } from "../store.js";
import { ModelPick } from "./ModelPick.js";
import { VoiceFields } from "./VoiceFields.js";
import { VoicePick } from "./VoicePick.js";

const W = L.models.voice, V = L.settings.voicePage;
export const OWN = ["custom_omlx", "vllm_omni", "sglang_omni", "openai_audio"];
export const VOICE_KEYS = ["voice_api_key", "voice_tts_api_key"];
export const VOICE_FIELDS = ["voice_pipeline", "voice_base_url", "voice_tts_base_url", "asr_model", "tts_base_model", "tts_design_model", "tts_custom_voice_model", "voice_tts_model", "voice_tts_voice", ...VOICE_KEYS];
const NAMES = {
  omlxUrl: "voice_base_url", omlxKey: "voice_api_key", omlxKeySet: "voice_api_key_set", omlxStt: "asr_model", omlxTtsBase: "tts_base_model", omlxTtsDesign: "tts_design_model", omlxTtsCustom: "tts_custom_voice_model",
  asrUrl: "voice_base_url", asrKey: "voice_api_key", asrKeySet: "voice_api_key_set", asrModel: "asr_model",
  ttsUrl: "voice_tts_base_url", ttsKey: "voice_tts_api_key", ttsKeySet: "voice_tts_api_key_set",
  ttsBase: "tts_base_model", ttsDesign: "tts_design_model", ttsCustom: "tts_custom_voice_model", ttsModel: "voice_tts_model", ttsVoice: "voice_tts_voice",
};
const providerOf = (type) => (type === "custom_omlx" ? "omlx" : type);

// Another service may not be able to copy a voice. Asks, and says whose voice changes; `loses` is what else goes.
export async function voiceChangeIsFine(type, modelId, loses = "") {
  const here = location.hash;
  const names = !type || type === "gemini_live" ? "" : await whoseVoiceChanges(type, modelId);
  if (names === null || location.hash !== here) return false; // could not be found out, or another page is open by now
  const text = [loses, names && V.switchText(names)].filter(Boolean).join(" ");
  return !text || ask({ title: loses ? W.leaveTitle : V.switchTitle, text, yes: V.switchYes });
}
async function whoseVoiceChanges(type, modelId) { // null: could not be found out
  const target = type === "shared_omlx" ? store.config.shared_voice_provider || "omlx" : providerOf(type);
  if (store.voiceProviders.find((p) => p.id === target)?.capabilities?.voice_clone !== false) return "";
  const d = await attempt(() => api(`/api/voice-service/switch-impact?target_provider=${encodeURIComponent(target)}&scope=model_profile&model_profile_id=${encodeURIComponent(modelId)}`));
  return d && (d.affected_characters || []).map((c) => c.profile_name).join(L.and);
}
// The computers that the two keys go to
export function homesOf(x) {
  const hearing = originOf(x.voice_base_url) || (x.voice_pipeline === "openai_audio" ? originOf(OPENAI_URL) : ""); // an oMLX without an address is the shared one, with the shared key
  return { voice_api_key: hearing, voice_tts_api_key: originOf(x.voice_tts_base_url) || hearing };
}
const keyOf = (flag) => flag.replace(/_set$/, "");

export const ModelVoice = {
  components: { ModelPick, VoiceFields, VoicePick },
  props: {
    model: { type: Object, required: true },
    form: { type: Object, required: true },
    live: Boolean, // Gemini can listen and speak by itself
    save: { type: Function, required: true },
    pick: { type: Function, required: true },
    drop: { type: Function, required: true },
    clearKey: { type: Function, required: true },
  },
  setup(props) {
    const own = computed(() => OWN.includes(props.form.voice_pipeline));
    const now = computed(() => (own.value ? "own" : props.form.voice_pipeline === "gemini_live" && props.live ? "gemini_live" : "shared_omlx"));
    const kinds = computed(() => ["shared_omlx", ...(props.live ? ["gemini_live"] : []), "own"]);
    const shared = computed(() => store.voiceProviders.find((p) => p.id === store.config.shared_voice_provider)?.label || "");
    const liveVoices = computed(() => [...new Set([...Object.keys(W.liveVoices), props.model.gemini_voice_name].filter(Boolean))]);

    // Every type uses the same fields. Another type starts empty, or the address of one computer would go to another one.
    function setType(type) {
      if (type === props.model.voice_pipeline) { props.drop(VOICE_FIELDS); return; }
      for (const field of VOICE_FIELDS) props.form[field] = field === "voice_pipeline" ? type : "";
    }
    async function choose(kind) {
      if (kind === now.value) return;
      if (kind === "own") { setType(OWN.includes(props.model.voice_pipeline) ? props.model.voice_pipeline : OWN[0]); return; }
      const { id } = props.model, stays = props.model.voice_pipeline === kind;
      const has = (f) => f !== "voice_pipeline" && (props.form[f] || (OWN.includes(props.model.voice_pipeline) && (props.model[f] || props.model[`${f}_set`])));
      const filled = own.value && VOICE_FIELDS.some(has);
      if (!(await voiceChangeIsFine(stays ? "" : kind, id, filled ? W.leaveText : ""))) return;
      if (stays) props.drop(VOICE_FIELDS);
      else props.save({ ...(OWN.includes(props.model.voice_pipeline) ? Object.fromEntries(VOICE_FIELDS.map((f) => [f, ""])) : {}), voice_pipeline: kind }, id, VOICE_FIELDS); // the own service goes, keys included
    }

    const stored = (flag) => props.form.voice_pipeline === props.model.voice_pipeline && !!props.model[flag]; // the keys belong to the stored type
    const { look, left } = keepKeysHome(() => `${props.model.id} ${props.form.voice_pipeline}`, props.form, () => homesOf(props.form));
    const moved = (flag) => homesOf(props.model)[keyOf(flag)] !== homesOf(props.form)[keyOf(flag)];
    const keySet = (flag) => stored(flag) && !moved(flag);
    const gone = (flag) => moved(flag) && ((stored(flag) && !keySet(flag)) || left(keyOf(flag)));
    const picking = ref(null), voices = ref(false);
    const keyToSpeak = () => speechKey(props.form.voice_pipeline, props.form.voice_tts_base_url, props.form.voice_tts_api_key, props.form.voice_base_url, props.form.voice_api_key);
    function open(field, category, speaks = false) {
      look();
      const omlx = props.form.voice_pipeline === "custom_omlx", f = props.form;
      picking.value = { field, request: {
        target: speaks && !omlx ? "voice_tts" : "voice", provider: omlx ? "omlx" : "openai_compat", category,
        voice_pipeline: f.voice_pipeline, base_url: speaks && !omlx ? f.voice_tts_base_url || f.voice_base_url : f.voice_base_url, api_key: speaks && !omlx ? keyToSpeak() : f.voice_api_key,
      } };
    }
    const liveUnset = computed(() => noModelOf({ id: props.model.id, llm_provider: "gemini", voice_pipeline: "gemini_live" }, store.config, { llm_model: "-", gemini_live_model: props.form.gemini_live_model }));
    function openLive() {
      picking.value = {
        field: "gemini_live_model",
        request: { target: "llm", provider: "gemini", category: "gemini_live", api_key: String(props.form.llm_api_key || "").trim() },
      };
    }
    const voicesOf = computed(() => ({ model_profile_id: props.model.id, voice_pipeline: props.form.voice_pipeline, base_url: props.form.voice_tts_base_url || props.form.voice_base_url, api_key: keyToSpeak() }));
    return { L, W, V, OWN, NAMES, store, own, now, kinds, shared, liveVoices, setType, choose, providerOf, keySet, gone, look, picking, voices, open, openLive, liveUnset, voicesOf };
  },
  template: /* html */ `
    <section class="group" role="radiogroup" :aria-label="W.title" @change="look">
      <h3>{{ W.title }}</h3>
      <div class="rows">
        <button v-for="kind in kinds" :key="kind" type="button" class="row choice" role="radio" :aria-checked="now === kind" @click="choose(kind)"><span class="grow">{{ W.kinds[kind][0] }}<span class="sub">{{ kind === 'shared_omlx' ? (store.config.shared_voice_provider === 'none' ? W.sharedNone : W.sharedNow(shared)) : W.kinds[kind][1] }}</span></span><icon v-if="now === kind" name="check" class="good" /></button>
        <template v-if="now === 'gemini_live'">
          <div class="row is-name"><label class="grow" for="m-live-model">{{ W.liveModel }}</label><input id="m-live-model" type="text" :placeholder="L.models.modelNone" v-model="form.gemini_live_model" v-model-name /><button type="button" class="btn soft" @click="openLive">{{ L.pick.open }}</button><span v-if="liveUnset" class="sub warn" style="flex: 1 0 100%">{{ L.models.modelUnset }}</span></div>
          <label class="row"><span class="grow">{{ W.liveVoice }}</span><select :value="model.gemini_voice_name" @change="pick($event, 'gemini_voice_name')"><option v-for="id in liveVoices" :key="id" :value="id">{{ W.liveVoices[id] || id }}</option></select></label>
        </template>
        <template v-if="own">
          <label class="row"><span class="grow">{{ V.provider }}</span><select :value="form.voice_pipeline" @change="setType($event.target.value)"><option v-for="type in OWN" :key="type" :value="type">{{ store.voiceProviders.find((p) => p.id === providerOf(type))?.label || type }}</option></select></label>
          <voice-fields id="own" :provider="providerOf(form.voice_pipeline)" :names="NAMES" :form="form" :set="keySet" :gone="gone" :omlx-hint="L.models.urlShared" :usual="store.config" @pick="open" @voices="look(); voices = true" @clear="clearKey" />
        </template>
      </div>
      <p v-if="form.voice_pipeline === 'openai_audio' || form.voice_pipeline === 'custom_omlx'" class="sub">{{ form.voice_pipeline === 'openai_audio' ? V.noClone : W.ownMac }}</p>
      <model-pick v-if="picking" :endpoint="'/api/model-profiles/' + encodeURIComponent(model.id) + '/models'" :request="picking.request" :current="form[picking.field]" @pick="(id) => { form[picking.field] = id; picking = null; }" @close="picking = null" />
      <voice-pick v-if="voices" :request="voicesOf" :current="form.voice_tts_voice" @pick="(id) => { form.voice_tts_voice = id; voices = false; }" @close="voices = false" />
    </section>`,
};
