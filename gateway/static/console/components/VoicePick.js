// Lists voices from an OpenAI-compatible voice service (/v1/voices) and lets the user choose one
import { computed, onMounted, ref } from "../../vendor/vue.js";
import { api } from "../api.js";
import { L } from "../lang/index.js";
import { Pop } from "./Pop.js";

const W = L.settings.voicePage;

export const VoicePick = {
  components: { Pop },
  props: {
    request: { type: Object, required: true },
    current: { type: String, default: "" },
    title: { type: String, default: "" },
  },
  emits: ["pick", "close"],
  setup(props) {
    const data = ref(null), problem = ref(""), query = ref("");
    onMounted(async () => {
      try {
        const res = await api("/api/voice-service/voices", props.request);
        if (res.ok === false) throw new Error(res.error || W.voiceNone);
        data.value = res;
      } catch (err) { problem.value = L.failed(err.message); }
    });

    const groups = computed(() => {
      if (!data.value) return [];
      const q = query.value.trim().toLowerCase();
      const byLang = data.value.by_language || {};
      const langKeys = Object.keys(byLang).filter((k) => Array.isArray(byLang[k]) && byLang[k].length);
      if (langKeys.length) {
        return langKeys
          .map((k) => [W.voiceLangs[k] || k, byLang[k].filter((id) => id.toLowerCase().includes(q))])
          .filter(([, list]) => list.length);
      }
      const list = (data.value.voices || []).map((v) => v.id).filter((id) => id.toLowerCase().includes(q));
      return list.length ? [["", list]] : [];
    });
    const total = computed(() => (data.value?.voices || []).length);
    return { L, W, data, problem, query, groups, total };
  },
  template: /* html */ `
    <pop :title="title || W.voicePickTitle" @close="$emit('close')">
      <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
      <p v-else-if="!data" class="sub">{{ W.voiceLoading }}</p>
      <template v-else>
        <input v-if="total > 8" v-model="query" class="input" type="search" :placeholder="W.voiceSearch" :aria-label="W.voiceSearch" style="margin-bottom: 10px" />
        <p v-if="!groups.length" class="sub">{{ W.voiceNone }}</p>
        <div class="picks"><template v-for="[name, list] in groups" :key="name">
          <h3 v-if="name" class="sub">{{ name }}</h3>
          <ul>
            <li v-for="id in list" :key="id"><button type="button" class="pick" :aria-current="id === current ? 'true' : null" @click="$emit('pick', id)">
              <span class="grow"><b>{{ id }}</b></span>
              <icon v-if="id === current" name="check" :size="20" />
            </button></li>
          </ul>
        </template></div>
      </template>
    </pop>`,
};
