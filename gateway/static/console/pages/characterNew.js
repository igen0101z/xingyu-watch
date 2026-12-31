// Dialog for a new character: made from one of ours, or empty. Everything else has a sensible start and is changed on her page.
import { computed, reactive, ref } from "../../vendor/vue.js";
import { api, toast } from "../api.js";
import { Face } from "../components/Face.js";
import { Pop } from "../components/Pop.js";
import { NO_RIG, RigPick } from "../components/RigPick.js";
import { Templates } from "../components/Templates.js";
import { L } from "../lang/index.js";
import { firstModelOf } from "../services.js";
import { drawingName, store, takeLists } from "../store.js";

const W = L.character, C = W.create;

export const CharacterNew = {
  components: { Face, Pop, RigPick, Templates },
  emits: ["created", "close"],
  setup(_, { emit }) {
    const EMPTY = { template: "", name: "", rig: NO_RIG, theme_color: "#06b6d4" };
    const f = reactive({ ...EMPTY, model: firstModelOf(store.models, store.config)?.id || "", voice: "" });
    const problem = ref(""), busy = ref(false), choosing = ref(false);
    const given = ref(""); // a name that was typed is kept when another one is chosen
    function start(t) {
      const from = t ? { template: t.id, name: t.name, rig: t.id, theme_color: t.theme_color } : EMPTY;
      Object.assign(f, from, f.name.trim() && f.name !== given.value ? { name: f.name } : {});
      given.value = from.name;
    }
    const typed = computed(() => !!f.name.trim() && f.name !== given.value);
    const drawing = computed(() => (store.rigs[f.rig] ? drawingName(f.rig) : f.rig === NO_RIG || store.drawings.state === "none" ? W.drawing.none : L.drawings.missing));
    async function submit() {
      const name = f.name.trim();
      if (!name) { problem.value = W.nameEmpty; return; }
      problem.value = "";
      busy.value = true;
      try {
        const d = await api("/api/profiles", { name, ...(f.template ? { template: f.template } : {}), ...(f.rig === NO_RIG || store.rigs[f.rig] ? { avatar_id: f.rig } : {}), theme_color: f.theme_color, model_profile_id: f.model, ...(f.voice ? { voice_profile_id: f.voice } : {}) });
        takeLists(d);
        toast(C.done(d.profile.name));
        emit("created", d.profile);
      } catch (err) {
        problem.value = L.failed(err.message);
      } finally {
        busy.value = false;
      }
    }
    return { L, W, C, store, f, problem, busy, choosing, start, typed, drawing, submit };
  },
  template: /* html */ `
    <pop v-slot="{ close }" :title="C.title" :keep="typed" @close="$emit('close')">
      <templates small :now="f.template" @pick="start" />
      <form @submit.prevent="submit">
        <label><span>{{ W.name }}</span><input v-model="f.name" class="input" type="text" maxlength="20" :placeholder="C.nameHint" /></label>
        <div class="two">
          <div><span id="new-rig" class="label">{{ W.drawing.title }}</span><button type="button" class="input rig-now" aria-haspopup="dialog" aria-labelledby="new-rig new-rig-now" @click="choosing = true"><face :profile="{ avatar_id: f.rig, name: f.name, theme_color: f.theme_color }" :size="32" /><span id="new-rig-now" class="grow">{{ drawing }}</span><icon name="chevron" :size="15" /></button></div>
          <label><span>{{ W.color }}</span><input v-model="f.theme_color" class="swatch" type="color" /></label>
        </div>
        <label><span>{{ W.model }}</span><select v-model="f.model" class="input"><option v-for="m in store.models" :key="m.id" :value="m.id">{{ m.name }}</option></select></label>
        <label><span>{{ W.voice }}</span><select v-model="f.voice" class="input"><option value="">{{ C.voiceNew }}</option><option v-for="v in store.voices" :key="v.id" :value="v.id">{{ v.name }}</option></select></label>
        <p class="sub">{{ C.tip }}</p>
        <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
        <footer>
          <button type="button" class="btn" :disabled="busy" @click="close">{{ L.word.cancel }}</button>
          <button class="btn fill" :disabled="busy">{{ C.go }}</button>
        </footer>
      </form>
      <rig-pick v-if="choosing" :now="store.rigs[f.rig] ? f.rig : ''" @pick="f.rig = $event" @close="choosing = false" />
    </pop>`,
};
