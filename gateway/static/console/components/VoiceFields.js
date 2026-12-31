// The rows of a voice service: addresses, keys and models. Used for the shared and the backup service, and for the own one of a model.
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { beside, isOfficialOpenAiUrl } from "../services.js";

const W = L.settings.voicePage;

export const VoiceFields = {
  props: {
    id: { type: String, required: true }, // what the ids of the inputs start with
    provider: { type: String, required: true },
    names: { type: Object, required: true }, // which field of the form belongs to which row
    form: { type: Object, required: true },
    set: { type: Function, required: true }, // whether a key is stored
    gone: { type: Function, default: () => false }, // whether the stored key belongs to another address
    usual: { type: Object, default: () => ({}) }, // the models that are used when a row is left empty
    omlxHint: { type: String, default: () => beside("http://127.0.0.1:8000/v1") },
  },
  emits: ["pick", "voices", "clear"],
  setup(props) {
    const isOmni = computed(() => props.provider === "vllm_omni" || props.provider === "sglang_omni");
    const asrOfficial = computed(() => props.provider === "openai_audio" && isOfficialOpenAiUrl(props.form[props.names.asrUrl]));
    const ttsOfficial = computed(() => props.provider === "openai_audio" && isOfficialOpenAiUrl(props.form[props.names.ttsUrl] || props.form[props.names.asrUrl]));
    const asrMissing = computed(() => asrOfficial.value && !String(props.form[props.names.asrModel] || "").trim());
    const ttsMissing = computed(() => ttsOfficial.value && !String(props.form[props.names.ttsModel] || "").trim());
    const says = (flag) => (props.gone(flag) ? W.keyAgain : props.set(flag) ? W.keySet : W.keyUnset);
    return { L, W, isOmni, asrOfficial, ttsOfficial, asrMissing, ttsMissing, says };
  },
  template: /* html */ `
    <template v-if="provider === 'omlx'">
      <label class="row is-wide"><span class="grow">{{ W.omlxUrl }}</span><input type="text" inputmode="url" :placeholder="omlxHint" v-model="form[names.omlxUrl]" /></label>
      <div v-if="names.omlxKey" class="row is-wide"><label class="grow" :for="id + '-omlx-key'">{{ W.omlxKey }}</label><input :id="id + '-omlx-key'" type="password" autocomplete="off" :placeholder="says(names.omlxKeySet)" v-model="form[names.omlxKey]" /><button v-if="set(names.omlxKeySet)" type="button" class="btn danger" @click="$emit('clear', names.omlxKey)">{{ L.word.clear }}</button></div>
      <div class="row is-name"><label class="grow" :for="id + '-omlx-stt'">{{ W.asrModel }}</label><input :id="id + '-omlx-stt'" type="text" :placeholder="usual.omlx_stt_model" v-model="form[names.omlxStt]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.omlxStt, 'asr')">{{ L.pick.open }}</button></div>
      <div class="row is-name"><label class="grow" :for="id + '-omlx-base'">{{ W.ttsBaseModel }}</label><input :id="id + '-omlx-base'" type="text" :placeholder="usual.omlx_tts_base_model" v-model="form[names.omlxTtsBase]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.omlxTtsBase, 'tts', true)">{{ L.pick.open }}</button></div>
      <div class="row is-name"><label class="grow" :for="id + '-omlx-design'">{{ W.ttsDesignModel }}</label><input :id="id + '-omlx-design'" type="text" :placeholder="usual.omlx_tts_model" v-model="form[names.omlxTtsDesign]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.omlxTtsDesign, 'tts', true)">{{ L.pick.open }}</button></div>
      <div class="row is-name"><label class="grow" :for="id + '-omlx-custom'">{{ W.ttsCustomModel }}</label><input :id="id + '-omlx-custom'" type="text" :placeholder="usual.omlx_tts_custom_voice_model" v-model="form[names.omlxTtsCustom]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.omlxTtsCustom, 'tts', true)">{{ L.pick.open }}</button></div>
    </template>

    <template v-else>
      <label class="row is-wide"><span class="grow">{{ W.asrUrl }}</span><input type="text" inputmode="url" :placeholder="isOmni ? W.asrUrlHint : W.asrUrlOfficial" v-model="form[names.asrUrl]" /></label>
      <div class="row is-wide"><label class="grow" :for="id + '-asr-key'">{{ W.asrKey }}</label><input :id="id + '-asr-key'" type="password" autocomplete="off" :placeholder="says(names.asrKeySet)" v-model="form[names.asrKey]" /><button v-if="set(names.asrKeySet)" type="button" class="btn danger" @click="$emit('clear', names.asrKey)">{{ L.word.clear }}</button></div>
      <div class="row is-name"><label class="grow" :for="id + '-asr-model'">{{ W.asrModel }}</label><input :id="id + '-asr-model'" type="text" :placeholder="isOmni ? W.example('Qwen/Qwen3-ASR-1.7B') : (asrOfficial ? L.models.modelNone : 'whisper-1')" v-model="form[names.asrModel]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.asrModel, 'asr')">{{ L.pick.open }}</button><span v-if="asrMissing" class="sub warn" style="flex: 1 0 100%">{{ L.models.modelUnset }}</span></div>
      <label class="row is-wide"><span class="grow">{{ W.ttsUrl }}</span><input type="text" inputmode="url" :placeholder="W.ttsUrlHint" v-model="form[names.ttsUrl]" /></label>
      <div class="row is-wide"><label class="grow" :for="id + '-tts-key'">{{ W.ttsKey }}</label><input :id="id + '-tts-key'" type="password" autocomplete="off" :placeholder="says(names.ttsKeySet)" v-model="form[names.ttsKey]" /><button v-if="set(names.ttsKeySet)" type="button" class="btn danger" @click="$emit('clear', names.ttsKey)">{{ L.word.clear }}</button></div>
      <template v-if="isOmni">
        <div class="row is-name"><label class="grow" :for="id + '-tts-base'">{{ W.ttsBaseModel }}</label><input :id="id + '-tts-base'" type="text" :placeholder="W.example('Qwen/Qwen3-TTS-12Hz-1.7B-Base')" v-model="form[names.ttsBase]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.ttsBase, 'tts', true)">{{ L.pick.open }}</button></div>
        <div class="row is-name"><label class="grow" :for="id + '-tts-design'">{{ W.ttsDesignModel }}</label><input :id="id + '-tts-design'" type="text" :placeholder="W.example('Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign')" v-model="form[names.ttsDesign]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.ttsDesign, 'tts', true)">{{ L.pick.open }}</button></div>
        <div class="row is-name"><label class="grow" :for="id + '-tts-custom'">{{ W.ttsCustomModel }}</label><input :id="id + '-tts-custom'" type="text" :placeholder="W.example('Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice')" v-model="form[names.ttsCustom]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.ttsCustom, 'tts', true)">{{ L.pick.open }}</button></div>
      </template>
      <template v-else>
        <div class="row is-name"><label class="grow" :for="id + '-tts-model'">{{ W.ttsModel }}</label><input :id="id + '-tts-model'" type="text" :placeholder="ttsOfficial ? L.models.modelNone : 'tts-1'" v-model="form[names.ttsModel]" v-model-name /><button type="button" class="btn soft" @click="$emit('pick', names.ttsModel, 'tts', true)">{{ L.pick.open }}</button><span v-if="ttsMissing" class="sub warn" style="flex: 1 0 100%">{{ L.models.modelUnset }}</span><span v-if="ttsOfficial" class="sub warn" style="flex: 1 0 100%">{{ W.openaiDeprecation }}</span></div>
        <div class="row is-wide"><label class="grow" :for="id + '-tts-voice'">{{ W.ttsVoice }}</label><input :id="id + '-tts-voice'" type="text" placeholder="alloy" v-model="form[names.ttsVoice]" /><button type="button" class="btn soft" @click="$emit('voices')">{{ W.pickVoice }}</button></div>
      </template>
    </template>`,
};
