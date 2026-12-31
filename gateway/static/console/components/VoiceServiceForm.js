// Shared or backup voice service form. Uses useDraft() so typed text and keys survive every update.
import { computed, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { forgetKeys, keepKeysHome, settled, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { OPENAI_URL, originOf, speechKey } from "../services.js";
import { store } from "../store.js";
import { LocalCpuVoice } from "./LocalCpuVoice.js";
import { ModelPick } from "./ModelPick.js";
import { VoiceFields } from "./VoiceFields.js";
import { VoicePick } from "./VoicePick.js";

const W = L.settings.voicePage;

const PRIMARY_MAP = {
  provider: "shared_voice_provider",
  omlxUrl: "omlx_base_url",
  omlxKey: "omlx_api_key",
  omlxKeySet: "omlx_api_key_set",
  omlxStt: "omlx_stt_model",
  omlxTtsBase: "omlx_tts_base_model",
  omlxTtsDesign: "omlx_tts_model",
  omlxTtsCustom: "omlx_tts_custom_voice_model",
  asrUrl: "shared_voice_asr_base_url",
  asrKey: "shared_voice_asr_api_key",
  asrKeySet: "shared_voice_asr_api_key_set",
  asrModel: "shared_voice_asr_model",
  ttsUrl: "shared_voice_tts_base_url",
  ttsKey: "shared_voice_tts_api_key",
  ttsKeySet: "shared_voice_tts_api_key_set",
  ttsBase: "shared_voice_tts_base_model",
  ttsDesign: "shared_voice_tts_design_model",
  ttsCustom: "shared_voice_tts_custom_voice_model",
  ttsModel: "shared_voice_tts_model",
  ttsVoice: "shared_voice_tts_voice",
};

const BACKUP_MAP = {
  provider: "backup_voice_provider",
  omlxUrl: "backup_voice_asr_base_url",
  omlxKey: "backup_voice_asr_api_key",
  omlxKeySet: "backup_voice_asr_api_key_set",
  omlxStt: "backup_voice_asr_model",
  omlxTtsBase: "backup_voice_tts_base_model",
  omlxTtsDesign: "backup_voice_tts_design_model",
  omlxTtsCustom: "backup_voice_tts_custom_voice_model",
  asrUrl: "backup_voice_asr_base_url",
  asrKey: "backup_voice_asr_api_key",
  asrKeySet: "backup_voice_asr_api_key_set",
  asrModel: "backup_voice_asr_model",
  ttsUrl: "backup_voice_tts_base_url",
  ttsKey: "backup_voice_tts_api_key",
  ttsKeySet: "backup_voice_tts_api_key_set",
  ttsBase: "backup_voice_tts_base_model",
  ttsDesign: "backup_voice_tts_design_model",
  ttsCustom: "backup_voice_tts_custom_voice_model",
  ttsModel: "backup_voice_tts_model",
  ttsVoice: "backup_voice_tts_voice",
};

// The computers that the keys go to
function homesOf(m, x) {
  const hearing = originOf(x[m.asrUrl]) || (x[m.provider] === "openai_audio" ? originOf(OPENAI_URL) : "");
  return { [m.omlxKey]: originOf(x[m.omlxUrl]), [m.asrKey]: hearing, [m.ttsKey]: originOf(x[m.ttsUrl]) || hearing };
}
const EDITABLE_KEYS = (m) => [...new Set([
  m.provider, m.omlxUrl, m.omlxKey, m.omlxStt, m.omlxTtsBase, m.omlxTtsDesign, m.omlxTtsCustom,
  m.asrUrl, m.asrKey, m.asrModel, m.ttsUrl, m.ttsKey, m.ttsBase, m.ttsDesign, m.ttsCustom, m.ttsModel, m.ttsVoice,
])];

forgetKeys(() => Object.fromEntries([["primary", PRIMARY_MAP], ["backup", BACKUP_MAP]].map(([mode, m]) => {
  const c = store.config || {}, place = [c[m.provider], originOf(c[m.asrUrl]), originOf(c[m.ttsUrl])].join();
  return [mode, { [m.omlxKey]: originOf(c[m.omlxUrl]), [m.asrKey]: place, [m.ttsKey]: place }];
})), (mode) => `voice-${mode}`);

export const VoiceServiceForm = {
  components: { LocalCpuVoice, ModelPick, VoiceFields, VoicePick },
  props: {
    mode: { type: String, required: true }, // "primary" or "backup"
    providers: { type: Array, default: () => [] },
    openCpuNonce: { type: Number, default: 0 },
    prefill: { type: Object, default: null },
  },
  emits: ["apply-cpu"],
  setup(props, { emit }) {
    const isPrimary = props.mode === "primary";
    const M = isPrimary ? PRIMARY_MAP : BACKUP_MAP;
    const fields = EDITABLE_KEYS(M);
    const secretFields = new Set([M.omlxKey, M.asrKey, M.ttsKey]);
    const saved = () => {
      const c = store.config || {};
      const out = {};
      for (const f of fields) {
        if (secretFields.has(f)) out[f] = "";
        else if (f === M.provider) out[f] = c[f] || (isPrimary ? "omlx" : "none");
        else out[f] = c[f] || "";
      }
      return out;
    };
    const { form, dirty, changes, discard } = useDraft(() => `voice-${props.mode}`, saved, fields);

    const showCpu = ref(false), busy = ref(""), note = ref(null), pickModel = ref(null), pickVoice = ref(false);
    const provider = computed(() => form[M.provider] || (isPrimary ? "omlx" : "none"));
    const selectVal = computed(() => (showCpu.value ? "local_cpu" : provider.value));
    const providerMeta = computed(() => props.providers.find((p) => p.id === provider.value) || null);
    const isOmlx = computed(() => provider.value === "omlx");
    const keyOf = { [M.omlxKeySet]: M.omlxKey, [M.asrKeySet]: M.asrKey, [M.ttsKeySet]: M.ttsKey };
    const { look, left } = keepKeysHome(() => provider.value, form, () => homesOf(M, form));
    // A stored key stays with the computer it belongs to
    const home = (flag, x) => homesOf(M, x || {})[keyOf[flag]], moved = (flag) => home(flag, store.config) !== home(flag, form);
    const keySet = (flag) => !!store.config?.[flag] && !moved(flag);
    const gone = (flag) => moved(flag) && ((!!store.config?.[flag] && !keySet(flag)) || left(keyOf[flag]));
    const usual = computed(() => (isPrimary ? {} : store.config)); // names left empty for the backup are those of the main service

    const noClone = computed(() => providerMeta.value?.capabilities?.voice_clone === false);

    watch(() => props.openCpuNonce, (n) => { if (n > 0) showCpu.value = true; });
    watch(() => props.prefill, (p) => {
      if (!p) return;
      showCpu.value = false;
      use(p.provider);
      if (p.asrUrl !== undefined) form[M.asrUrl] = p.asrUrl;
      if (p.ttsUrl !== undefined) form[M.ttsUrl] = p.ttsUrl;
      if (p.asrModel !== undefined) form[M.asrModel] = p.asrModel;
      if (p.ttsModel !== undefined) form[M.ttsModel] = p.ttsModel;
      if (p.ttsVoice !== undefined) form[M.ttsVoice] = p.ttsVoice;
      look(); // no field is left when the page fills them in
      note.value = null;
    });

    function use(service) {
      if (service !== provider.value) for (const f of secretFields) form[f] = ""; // typed for the other one, and maybe not on the page any more
      form[M.provider] = service;
    }
    function onSelect(val) {
      note.value = null;
      if (val === "local_cpu") { showCpu.value = true; return; }
      showCpu.value = false;
      use(val);
    }

    const onCpuApply = (payload) => { showCpu.value = false; emit("apply-cpu", payload); };

    function buildPatch(all = false) {
      const src = all ? Object.fromEntries(fields.map((f) => [f, form[f]])) : changes();
      const out = {};
      for (const [k, v] of Object.entries(src)) {
        const clean = typeof v === "string" ? v.trim() : v;
        if (secretFields.has(k) && !clean) continue; // blank key keeps stored key
        out[k] = clean;
      }
      return out;
    }

    async function save() {
      look();
      if (Object.entries(homesOf(M, form)).some(([f, home]) => form[f].trim() && !home)) { toast(W.needUrl, true); return; }
      const sent = changes(), patch = buildPatch(false);
      if (!Object.keys(patch).length) { discard(); return; }
      if (isPrimary && patch[M.provider] && patch[M.provider] !== "none") {
        const meta = props.providers.find((p) => p.id === patch[M.provider]);
        if (meta && !meta.capabilities?.voice_clone) {
          const here = location.hash;
          const impact = await attempt(() => api(`/api/voice-service/switch-impact?target_provider=${encodeURIComponent(patch[M.provider])}&scope=shared`));
          if (location.hash !== here) return; // the question would open over another page
          if (impact?.will_affect && impact.affected_characters?.length) {
            const names = impact.affected_characters.map((c) => c.profile_name).join(L.and);
            if (!(await ask({ title: W.switchTitle, text: W.switchText(names), yes: W.switchYes }))) return;
          }
        }
      }
      busy.value = "save";
      const res = await attempt(() => api("/api/config", patch));
      if (res) { store.config = res; settled(`voice-${props.mode}`, sent); note.value = null; toast(W.saved); }
      busy.value = "";
    }

    async function clearKey(field) {
      busy.value = "save";
      const res = await attempt(() => api("/api/config", { [field]: "" }));
      if (res) { store.config = res; form[field] = ""; toast(W.saved); }
      busy.value = "";
    }

    async function test() {
      busy.value = "test";
      note.value = null;
      look();
      const body = buildPatch(true);
      const path = isPrimary ? "/api/test-voice-service" : "/api/test-voice-service?target=backup";
      try {
        const data = await api(path, body);
        if (!data.ok) throw new Error(data.error || L.noAnswer);
        note.value = { good: true, text: W.testOk(Math.round(data.tts?.latency_ms || 0), Math.round(data.asr?.latency_ms || 0), data.transcript || "") };
      } catch (err) { note.value = { text: L.failed(err.message) }; }
      busy.value = "";
    }

    function openModelPick(field, category, isTts = false) {
      look();
      const target = isPrimary ? (isTts ? "shared_voice_tts" : "shared_voice_asr") : (isTts ? "backup_voice_tts" : "backup_voice_asr");
      const usually = provider.value === "openai_audio" ? OPENAI_URL : "";
      const base_url = isOmlx.value ? form[M.omlxUrl] : (isTts && form[M.ttsUrl]) || form[M.asrUrl] || usually;
      const rawKey = isOmlx.value ? form[M.omlxKey] || (keySet(M.omlxKeySet) ? "***" : "") : isTts ? keyToSpeak() : form[M.asrKey] || (keySet(M.asrKeySet) ? "***" : "");
      pickModel.value = { field, request: { provider: isOmlx.value ? "omlx" : "openai_compat", base_url, api_key: rawKey, category, target } };
    }
    // "***" asks the Gateway for a stored one. It hands that out only for the address it was stored with.
    const keyToSpeak = () => speechKey(provider.value, form[M.ttsUrl], form[M.ttsKey], form[M.asrUrl], form[M.asrKey]) || (keySet(M.ttsKeySet) || keySet(M.asrKeySet) ? "***" : "");
    const voicePickReq = computed(() => ({
      target: props.mode,
      base_url: form[M.ttsUrl] || form[M.asrUrl] || "",
      api_key: keyToSpeak(),
    }));

    return {
      L, W, M, isPrimary, form, dirty, discard, showCpu, busy, note, pickModel, pickVoice,
      provider, selectVal, providerMeta, keySet, gone, look, usual, noClone,
      onSelect, onCpuApply, save, clearKey, test, openModelPick, voicePickReq,
    };
  },
  template: /* html */ `
    <section class="group voice-form" @change="look">
      <h3>{{ isPrimary ? W.primaryTitle : W.backupTitle }}</h3>
      <div class="rows">
        <label class="row">
          <span class="grow">{{ W.provider }}<span v-if="!isPrimary" class="sub">{{ W.backupWhy }}</span></span>
          <select :aria-label="(isPrimary ? W.primaryTitle : W.backupTitle) + ' ' + W.provider" :value="selectVal" @change="onSelect($event.target.value)">
            <option v-if="!isPrimary" value="none">{{ W.noneBackup }}</option>
            <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.label }}</option>
            <option value="local_cpu">{{ W.localCpuOption }}</option>
            <option v-if="isPrimary" value="none">{{ W.nonePrimary }}</option>
          </select>
        </label>

        <local-cpu-voice v-if="showCpu" :default-role="mode" @apply="onCpuApply" />

        <template v-else-if="provider === 'none'">
          <p v-if="!isPrimary" class="row sub">{{ W.noneBackupWhy }}</p>
        </template>

        <voice-fields v-else :id="mode" :provider="provider" :names="M" :form="form" :set="keySet" :gone="gone" :usual="usual" @pick="openModelPick" @voices="look(); pickVoice = true" @clear="clearKey" />

        <div v-if="!showCpu" class="row actions">
          <span v-if="dirty" class="sub warn">{{ W.unsaved }}</span>
          <button v-if="provider !== 'none'" type="button" class="btn" :disabled="!!busy" @click="test">{{ busy === 'test' ? W.testing : W.test }}</button>
          <button v-if="dirty" type="button" class="btn" :disabled="!!busy" @click="discard">{{ L.word.discard }}</button>
          <button type="button" :class="['btn', dirty ? 'fill' : 'soft']" :disabled="!dirty || !!busy" @click="save">{{ L.word.save }}</button>
        </div>
      </div>
      <p v-if="noClone && !showCpu" class="sub">{{ W.noClone }}</p>
      <p v-if="note" :class="['note', note.good ? 'good' : 'bad']" role="status">{{ note.text }}</p>
      <model-pick v-if="pickModel" :request="pickModel.request" :current="form[pickModel.field]" @pick="(id) => { form[pickModel.field] = id; pickModel = null; }" @close="pickModel = null" />
      <voice-pick v-if="pickVoice" :request="voicePickReq" :current="form[M.ttsVoice]" @pick="(id) => { form[M.ttsVoice] = id; pickVoice = false; }" @close="pickVoice = false" />
    </section>`,
};
