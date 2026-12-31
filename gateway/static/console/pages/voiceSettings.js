// 語音設定 (C-13 stage 3 + C-11 items 4 & 5 + E-9 backup voice).
import { computed, onMounted, reactive, ref, watch } from "../../vendor/vue.js";
import { api, attempt, toast } from "../api.js";
import { Switch } from "../components/Switch.js";
import { VoiceServiceForm } from "../components/VoiceServiceForm.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";

const W = L.settings.voicePage;
const PRESETS = {
  stable: { omlx_tts_temperature: 0.65, omlx_tts_top_k: 40, omlx_tts_top_p: 0.85, omlx_tts_repetition_penalty: 1.05, omlx_tts_min_chunk_chars: 10 },
  expressive: { omlx_tts_temperature: 0.80, omlx_tts_top_k: 50, omlx_tts_top_p: 0.92, omlx_tts_repetition_penalty: 1.05, omlx_tts_min_chunk_chars: 8 },
};
const SLIDERS = [
  ["omlx_tts_temperature", 0, 1, 0.05, 2],
  ["omlx_tts_top_k", 1, 50, 1, 0],
  ["omlx_tts_top_p", 0.4, 1, 0.05, 2],
  ["omlx_tts_repetition_penalty", 1, 1.3, 0.01, 2],
  ["omlx_tts_min_chunk_chars", 4, 16, 1, 0],
];
const STATE_CLASS = { main: "good", backup: "warn", offline: "bad", none: "sub" };

export const VoiceSettings = {
  components: { SwitchButton: Switch, VoiceServiceForm },
  setup() {
    const cfg = computed(() => store.config || {});
    const providers = ref([]);
    const openPrimaryCpu = ref(0), prefillPrimary = ref(null), prefillBackup = ref(null);
    const customOpen = ref(false);
    const slideVals = reactive({});

    let saving = Promise.resolve();
    const saveNow = (patch) => { saving = saving.then(() => attempt(async () => { store.config = await api("/api/config", patch); toast(W.saved); })); };

    onMounted(async () => {
      try {
        const res = await api("/api/voice-providers");
        if (Array.isArray(res.providers)) providers.value = res.providers;
      } catch (_) { /* keep empty fallback */ }
    });

    const isUnconfigured = computed(() => cfg.value.shared_voice_provider === "none" || cfg.value.voice_service_configured === false);
    const voiceStatus = computed(() => store.voice || {});
    const stateOf = (role) => voiceStatus.value[role] || (isUnconfigured.value ? "none" : "main");

    function startWith(kind) {
      if (kind === "cpu") { openPrimaryCpu.value += 1; return; }
      if (kind === "cloud") { prefillPrimary.value = { provider: "openai_audio", _t: Date.now() }; return; }
      prefillPrimary.value = { provider: "omlx", _t: Date.now() };
    }

    function applyCpu({ role, baseUrl, defaultVoice }) {
      const payload = {
        provider: "openai_audio",
        asrUrl: baseUrl,
        ttsUrl: baseUrl,
        asrModel: "sensevoice-small-int8",
        ttsModel: "tts-1",
        ttsVoice: defaultVoice || "",
        _t: Date.now(),
      };
      if (role === "backup") { prefillBackup.value = payload; toast(W.cpu.appliedBackup); }
      else { prefillPrimary.value = payload; toast(W.cpu.appliedPrimary); }
    }

    // ---- Stability presets & 5 sliders ----
    const matchesPreset = (p) => Object.entries(p).every(([k, v]) => Math.abs(Number(cfg.value[k] ?? v) - v) < 0.005);
    const matched = computed(() => (matchesPreset(PRESETS.stable) ? "stable" : matchesPreset(PRESETS.expressive) ? "expressive" : "custom"));
    const activePreset = computed(() => (customOpen.value ? "custom" : matched.value));
    watch(cfg, (c) => {
      for (const [k] of SLIDERS) if (c[k] !== undefined) slideVals[k] = Number(c[k]);
    }, { immediate: true });

    function pickPreset(id) {
      if (id === "custom") { customOpen.value = true; return; }
      customOpen.value = false;
      saveNow(PRESETS[id]);
    }
    const valOf = (k) => Number(slideVals[k] ?? cfg.value[k] ?? PRESETS.stable[k]);
    const saveSlider = (k, val) => {
      slideVals[k] = val;
      if (cfg.value[k] !== undefined && Math.abs(val - Number(cfg.value[k])) < 1e-6) return;
      saveNow({ [k]: val });
    };
    const fmtVal = (k, digits) => (k === "omlx_tts_min_chunk_chars" ? W.chars(Math.round(valOf(k))) : valOf(k).toFixed(digits));
    const summary = computed(() => W.stabilitySummary(
      valOf("omlx_tts_temperature").toFixed(2),
      Math.round(valOf("omlx_tts_top_k")),
      valOf("omlx_tts_top_p").toFixed(2),
      valOf("omlx_tts_repetition_penalty").toFixed(2),
      Math.round(valOf("omlx_tts_min_chunk_chars")),
    ));

    return {
      L, W, SLIDERS, STATE_CLASS, cfg, providers, openPrimaryCpu, prefillPrimary, prefillBackup,
      isUnconfigured, stateOf, startWith, applyCpu, saveNow, activePreset, pickPreset, slideVals, valOf, saveSlider, fmtVal, summary,
    };
  },
  template: /* html */ `
    <div class="main-in">
      <header class="head"><h2>{{ L.settings.voice }}</h2></header>
      <div class="columns">
        <div>
          <section class="group">
            <h3>{{ W.statusTitle }}</h3>
            <div class="rows">
              <div class="row"><span class="grow">{{ W.asr }}</span><span :class="['state', STATE_CLASS[stateOf('asr')]]">{{ W.states[stateOf('asr')] }}</span></div>
              <div class="row"><span class="grow">{{ W.tts }}</span><span :class="['state', STATE_CLASS[stateOf('tts')]]">{{ W.states[stateOf('tts')] }}</span></div>
            </div>
          </section>

          <section v-if="isUnconfigured" class="group">
            <h3>{{ W.setupTitle }}</h3>
            <div class="rows">
              <button type="button" class="row choice" @click="startWith('local')"><icon name="box" /><span class="grow">{{ W.setupLocal }}<span class="sub">{{ W.setupLocalWhy }}</span></span></button>
              <button type="button" class="row choice" @click="startWith('cloud')"><icon name="globe" /><span class="grow">{{ W.setupCloud }}<span class="sub">{{ W.setupCloudWhy }}</span></span></button>
              <button type="button" class="row choice" @click="startWith('cpu')"><icon name="cpu" /><span class="grow">{{ W.setupCpu }}<span class="sub">{{ W.setupCpuWhy }}</span></span></button>
            </div>
            <p class="sub">{{ W.setupWhy }}</p>
          </section>

          <voice-service-form mode="primary" :providers="providers" :open-cpu-nonce="openPrimaryCpu" :prefill="prefillPrimary" @apply-cpu="applyCpu" />
          <voice-service-form mode="backup" :providers="providers" :prefill="prefillBackup" @apply-cpu="applyCpu" />
        </div>

        <div>
          <section class="group" role="radiogroup" :aria-label="W.stabilityTitle">
            <h3>{{ W.stabilityTitle }}</h3>
            <div class="rows">
              <button v-for="id in ['stable', 'expressive', 'custom']" :key="id" type="button" class="row choice" role="radio" :aria-checked="activePreset === id" @click="pickPreset(id)">
                <span class="grow">{{ W.presets[id][0] }}<span class="sub">{{ W.presets[id][1] }}</span></span>
                <icon v-if="activePreset === id" name="check" class="good" />
              </button>
              <template v-if="activePreset === 'custom'">
                <div v-for="[k, min, max, step, digits] in SLIDERS" :key="k" class="row slider-row">
                  <div class="slider-top">
                    <label :for="'sl-' + k">{{ W.sliders[k][0] }}</label>
                    <b>{{ fmtVal(k, digits) }}</b>
                  </div>
                  <input :id="'sl-' + k" type="range" :min="min" :max="max" :step="step" :value="valOf(k)" @input="slideVals[k] = Number($event.target.value)" @change="saveSlider(k, Number($event.target.value))" />
                  <span class="sub">{{ W.sliders[k][1] }}</span>
                </div>
              </template>
            </div>
            <p class="sub">{{ summary }}</p>
          </section>

          <section class="group">
            <h3>{{ W.openccTitle }}</h3>
            <div class="rows">
              <div class="row">
                <span class="grow">{{ W.opencc }}<span class="sub">{{ W.openccWhy }}</span></span>
                <switch-button :model-value="cfg.dual_track_opencc !== false" :label="W.opencc" @update:model-value="saveNow({ dual_track_opencc: $event })" />
              </div>
            </div>
          </section>
        </div>
      </div>
    </div>`,
};
