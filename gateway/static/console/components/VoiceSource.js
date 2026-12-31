// Left column of the Voices page: source radio selection and the detail card for the chosen source.
import { computed, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { PRESET_VOICES, store } from "../store.js";
import { wavSeconds } from "../wav.js";

const W = L.settings.voicesPage;
const SOURCE_IDS = ["voice_clone", "voice_design", "preset"];

export const VoiceSource = {
  props: {
    lang: { type: String, required: true },
    source: { type: String, required: true },
    used: { type: String, required: true }, // the language whose group is used, or "" when there is none
    usedSource: { type: String, default: "" },
    slot: { type: Object, required: true },
    form: { type: Object, required: true },
    providerId: { type: String, required: true },
    providerMeta: { type: Object, default: null },
    playingRef: Boolean,
    uploading: Boolean,
    canPickPrimary: Boolean,
  },
  emits: ["choose-source", "choose-preset", "play-ref", "clear-ref", "upload-ref", "pick-openai"],
  setup(props, { emit }) {
    const fileInput = ref(null);
    const over = ref(false);

    const caps = computed(() => {
      if (props.providerId === "none" || !props.providerMeta?.capabilities) {
        return { voice_clone: true, voice_design: true, preset: true };
      }
      return props.providerMeta.capabilities;
    });

    const reasonOf = (id) => {
      if (caps.value[id]) return "";
      const label = props.providerMeta?.label || props.providerId;
      return W.unsupported[id] ? W.unsupported[id](label) : "";
    };

    const isOpenai = computed(() => props.providerId === "openai_audio");
    const refSec = computed(() => wavSeconds(props.slot?.ref_audio_size || 0));
    const missingRefText = computed(() => !!props.slot?.has_ref_audio && !(props.form[`${props.lang}.ref_text`] || "").trim());

    const pickFile = () => { if (!props.uploading) fileInput.value?.click(); };
    const onFile = (e) => {
      const f = e.target.files?.[0];
      e.target.value = "";
      if (f) emit("upload-ref", f);
    };
    const onDrop = (e) => {
      over.value = false;
      const f = e.dataTransfer?.files?.[0];
      if (f && !props.uploading) emit("upload-ref", f);
    };
    const applyPreset = (p) => { props.form[`${props.lang}.instruct`] = p[props.lang] || p.zh; };

    return {
      L, W, store, SOURCE_IDS, fileInput, over, reasonOf, isOpenai, PRESET_VOICES,
      refSec, missingRefText, pickFile, onFile, onDrop, applyPreset,
    };
  },
  template: /* html */ `
    <div>
      <section class="group" role="radiogroup" :aria-label="W.sourceTitles[lang]">
        <h3>{{ W.sourceTitles[lang] }}</h3>
        <div class="rows">
          <button type="button" class="row choice" role="radio" :aria-checked="source === ''" @click="$emit('choose-source', '')">
            <span class="grow">{{ W.sameAs }}</span>
            <icon v-if="source === ''" name="check" class="good" />
          </button>
          <button v-for="id in SOURCE_IDS" :key="id" type="button" class="row choice" role="radio" :aria-checked="source === id" :disabled="!!reasonOf(id)" @click="$emit('choose-source', id)">
            <span class="grow">
              {{ W.sources[id][0] }}
              <span :class="['sub', reasonOf(id) ? 'warn' : '']">{{ reasonOf(id) || W.sources[id][1] }}</span>
            </span>
            <icon v-if="source === id" name="check" class="good" />
          </button>
        </div>
        <p v-if="source === ''" class="sub">{{ used ? W.sameAsNote(L.chat.languages[used], W.sources[usedSource][0]) : W.sameAsNothing }}</p>
      </section>

      <section v-if="source === 'voice_clone'" class="group">
        <h3>{{ W.refTitle }}</h3>
        <input ref="fileInput" type="file" accept="audio/*,.wav,.mp3,.m4a,.flac,.ogg" hidden @change="onFile" />
        <div class="rows">
          <div v-if="slot.has_ref_audio" class="row">
            <button type="button" class="icon-btn" :aria-label="playingRef ? W.stopPlay : W.playRef" @click="$emit('play-ref')">
              <icon :name="playingRef ? 'stop' : 'play'" />
            </button>
            <span class="grow">{{ W.approxSec(refSec) }}<span class="sub clamp-one">{{ slot.ref_audio_file }}</span></span>
            <button type="button" class="btn danger" :disabled="uploading" @click="$emit('clear-ref')">{{ L.word.clear }}</button>
            <button type="button" class="btn soft" :disabled="uploading" @click="pickFile">{{ uploading ? W.uploading : W.replaceRef }}</button>
          </div>
          <div v-else class="pad">
            <button type="button" :class="['drop', { 'is-over': over }]" :disabled="uploading" @click="pickFile" @dragover.prevent="over = true" @dragleave="over = false" @drop.prevent="onDrop">
              <icon name="download" />
              <b>{{ uploading ? W.uploading : W.dropTitle }}</b>
              <span class="sub">{{ W.dropHint }}</span>
            </button>
          </div>
          <div class="row">
            <label class="grow field">
              <span>{{ W.refTextLabel }}</span>
              <textarea class="input" rows="2" :placeholder="W.refTextHint" v-model="form[lang + '.ref_text']"></textarea>
            </label>
          </div>
        </div>
        <p v-if="missingRefText" class="sub warn" role="status">{{ W.refTextMissing }}</p>
      </section>

      <section v-else-if="source === 'voice_design'" class="group">
        <h3>{{ W.designTitle }}</h3>
        <div class="rows">
          <div class="pad">
            <textarea class="input" rows="4" :aria-label="W.designTitle" :placeholder="W.designHint" v-model="form[lang + '.instruct']"></textarea>
            <div class="chips">
              <button v-for="p in W.designPresets" :key="p.id" type="button" class="chip" @click="applyPreset(p)">{{ p.label }}</button>
            </div>
          </div>
        </div>
        <p class="sub">{{ W.designNote }}</p>
      </section>

      <section v-else-if="source === 'preset'" class="group">
        <h3>{{ W.presetTitle }}</h3>
        <div class="rows">
          <div v-if="isOpenai" class="row is-wide">
            <label class="grow" :for="'vp-preset-oai-' + lang">{{ W.presetLabel }}</label>
            <input :id="'vp-preset-oai-' + lang" type="text" :placeholder="W.serviceDefault" v-model="form[lang + '.openai_voice']" />
            <button v-if="canPickPrimary" type="button" class="btn soft" @click="$emit('pick-openai')">{{ L.pick.open }}</button>
          </div>
          <div v-else class="row">
            <label class="grow" :for="'vp-preset-' + lang">{{ W.presetLabel }}</label>
            <select :id="'vp-preset-' + lang" :value="slot.preset_voice || PRESET_VOICES[lang]" @change="$emit('choose-preset', $event.target.value)">
              <option v-for="p in store.presetVoices" :key="p.id" :value="p.id">{{ p.label || p.id }}</option>
            </select>
          </div>
        </div>
        <p v-if="isOpenai" class="sub">{{ W.presetOpenaiNote }}</p>
      </section>
    </div>`,
};
