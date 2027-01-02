// Dialog for creating a new reusable Voice Profile.
import { computed, reactive, ref } from "../../vendor/vue.js";
import { api, toast } from "../api.js";
import { Pop } from "../components/Pop.js";
import { L, spoken } from "../lang/index.js";
import { PRESET_VOICES, store } from "../store.js";

const W = L.settings.voicesPage;
const C = W.create;
const RESERVED_IDS = new Set(["all", "default", "shared"]);
const SOURCE_IDS = ["voice_design", "voice_clone", "preset"];

export function newIdProblem(rawId, existing) {
  const id = (rawId || "").trim().toLowerCase();
  if (!id) return "";
  if (!/^[a-z0-9][a-z0-9_-]*[a-z0-9]$/.test(id)) return C.idBadFormat;
  if (RESERVED_IDS.has(id) || existing.some((x) => x.id === id)) return C.idTaken(id);
  return "";
}

export const VoiceNew = {
  components: { Pop },
  emits: ["created", "close"],
  setup(_, { emit }) {
    const f = reactive({
      name: "",
      source: "voice_design",
      preset: { ...PRESET_VOICES },
      id: "",
    });
    const typed = computed(() => !!f.name.trim() || !!f.id.trim());
    const problem = ref("");
    const busy = ref(false);

    async function submit() {
      const name = f.name.trim();
      if (!name) { problem.value = W.nameEmpty; return; }
      const id = f.id.trim().toLowerCase();
      const idErr = newIdProblem(id, store.voices);
      if (idErr) { problem.value = idErr; return; }

      problem.value = "";
      busy.value = true;
      try {
        const body = {
          ...(id ? { id } : {}),
          name,
          languages: f.source === "preset"
            ? Object.fromEntries(Object.entries(f.preset).map(([l, voice]) => [l, { source: "preset", preset_voice: voice }]))
            : { zh: { source: "" }, [spoken]: { source: f.source } }, // the others sound the same until one is chosen for them
        };
        const data = await api("/api/voice-profiles", body);
        if (Array.isArray(data.voice_profiles)) store.voices = data.voice_profiles;
        toast(C.done(data.voice_profile.name));
        emit("created", data.voice_profile);
      } catch (err) {
        problem.value = L.failed(err.message);
      } finally {
        busy.value = false;
      }
    }

    return { L, W, C, store, SOURCE_IDS, f, typed, problem, busy, submit };
  },
  template: /* html */ `
    <pop v-slot="{ close }" :title="C.title" :keep="typed" asks @close="$emit('close')">
      <form @submit.prevent="submit">
        <label>
          <span>{{ C.name }}</span>
          <input v-model="f.name" class="input" type="text" maxlength="24" autofocus :placeholder="C.nameHint" />
        </label>
        <div>
          <label class="label" for="vp-new-source">{{ C.source }}</label>
          <select id="vp-new-source" v-model="f.source" class="input">
            <option v-for="id in SOURCE_IDS" :key="id" :value="id">{{ W.sources[id][0] }}</option>
          </select>
        </div>
        <template v-if="f.source === 'preset'">
          <div v-for="(label, l) in C.presets" :key="l">
            <label class="label" :for="'vp-new-preset-' + l">{{ label }}</label>
            <select :id="'vp-new-preset-' + l" v-model="f.preset[l]" class="input">
              <option v-for="p in store.presetVoices" :key="p.id" :value="p.id">{{ p.label || p.id }}</option>
            </select>
          </div>
        </template>
        <label>
          <span>{{ C.id }}</span>
          <input v-model="f.id" class="input code" type="text" maxlength="24" :placeholder="C.idHint" />
          <span class="sub tip">{{ C.idTip }}</span>
        </label>
        <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
        <footer>
          <button type="button" class="btn" :disabled="busy" @click="close">{{ L.word.cancel }}</button>
          <button class="btn fill" :disabled="busy">{{ C.go }}</button>
        </footer>
      </form>
    </pop>`,
};
