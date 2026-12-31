// Local CPU voice (voice-cpu, C-11 item 4): auto-detects via Gateway or shows download plan and host commands
import { computed, onMounted, ref } from "../../vendor/vue.js";
import { api, copyText, toast } from "../api.js";
import { L } from "../lang/index.js";
import { active } from "../store.js";

const W = L.settings.voicePage.cpu;
const CMD_LINUX = "cd voice-cpu && ./install.sh";
const CMD_DOCKER = "docker compose --profile voice-cpu up -d";
const PARTS = ["asr", "zh", "ja"]; // in the order of `W.catalog`; the service itself names them in Chinese only
const partName = (c) => W.catalog[PARTS.indexOf(c.id)]?.[0] ?? c.name;
const modelName = (c) => c.name.split(/[（(]/)[0].trim();

export const LocalCpuVoice = {
  props: {
    defaultRole: { type: String, default: "primary" },
  },
  emits: ["apply"],
  setup(props, { emit }) {
    const busy = ref(false), info = ref(null);
    async function detect() {
      busy.value = true;
      try { info.value = await api("/api/voice-service/local-cpu"); }
      catch (_) { info.value = { found: false, components: {} }; }
      busy.value = false;
    }
    onMounted(detect);

    const compList = computed(() => Object.values(info.value?.components || {}));
    // The voice when a character has none of its own: one that was installed, and if possible in the language that is spoken
    function usualVoice() {
      const { installed = {}, default_voices: voices = {} } = info.value, speaks = active.value?.language_mode || "zh";
      const has = (l) => installed[l] || (l === "en" && (installed.zh || installed.ja)); // both can speak English
      return voices[[speaks, "zh", "ja"].find(has) || "zh"] || "";
    }
    const applyAs = (role) => {
      if (!info.value?.found) return;
      emit("apply", {
        role,
        baseUrl: info.value.base_url,
        defaultVoice: usualVoice(),
      });
    };
    const copy = async (cmd) => { if (await copyText(cmd)) toast(L.word.copied); };
    return { L, W, CMD_LINUX, CMD_DOCKER, partName, modelName, busy, info, compList, detect, applyAs, copy };
  },
  template: /* html */ `
    <div class="cpu-box">
      <div class="code-row">
        <icon name="cpu" :size="20" />
        <b class="grow">{{ W.title }}</b>
        <button type="button" class="btn soft" :disabled="busy" @click="detect">
          <icon name="refresh" :size="18" />{{ busy ? W.detectingBtn : W.redetect }}
        </button>
      </div>

      <p v-if="busy && !info" class="sub" role="status">{{ W.detecting }}</p>

      <template v-else-if="info?.found">
        <p class="good" role="status">{{ W.found(info.base_url) }}</p>
        <div v-for="c in compList" :key="c.id" class="cpu-item">
          <b>{{ partName(c) }}</b>
          <span :class="['state', c.installed ? 'good' : 'sub']">{{ c.installed ? W.installed : W.missing }}</span>
          <span class="sub">{{ modelName(c) }}{{ L.sep }}{{ c.download_mb }} MB{{ L.sep }}{{ c.license }}</span>
        </div>
        <div class="actions">
          <button type="button" :class="['btn', defaultRole === 'primary' ? 'fill' : 'soft']" @click="applyAs('primary')">{{ W.usePrimary }}</button>
          <button type="button" :class="['btn', defaultRole === 'backup' ? 'fill' : 'soft']" @click="applyAs('backup')">{{ W.useBackup }}</button>
        </div>
      </template>

      <template v-else-if="info">
        <p class="sub" role="status">{{ W.notFound }}</p>
        <p class="sub">{{ W.installNote }}</p>
        <div v-for="item in W.catalog" :key="item[0]" class="cpu-item">
          <b>{{ item[0] }}</b>
          <span class="sub">{{ item.slice(1).join(L.sep) }}</span>
        </div>
        <p class="sub">{{ W.installHow }}</p>
        <div class="cpu-item">
          <span class="sub">{{ W.cmdLinux }}</span>
          <div class="code-row">
            <code>{{ CMD_LINUX }}</code>
            <button type="button" class="icon-btn" :aria-label="L.word.copy" @click="copy(CMD_LINUX)"><icon name="copy" :size="18" /></button>
          </div>
        </div>
        <div class="cpu-item">
          <span class="sub">{{ W.cmdDocker }}</span>
          <div class="code-row">
            <code>{{ CMD_DOCKER }}</code>
            <button type="button" class="icon-btn" :aria-label="L.word.copy" @click="copy(CMD_DOCKER)"><icon name="copy" :size="18" /></button>
          </div>
        </div>
      </template>
    </div>`,
};
