// Dialog for a new model: first the service, then what it needs
import { computed, reactive, ref, watch } from "../../vendor/vue.js";
import { api, toast } from "../api.js";
import { ModelPick } from "../components/ModelPick.js";
import { Pop } from "../components/Pop.js";
import { keepKeysHome } from "../draft.js";
import { L } from "../lang/index.js";
import { CLOUD, fieldsOf, hintPlace, LOCAL, originOf, startOf, takesKey } from "../services.js";
import { store } from "../store.js";
import { newIdProblem } from "./voiceNew.js";

const W = L.models, C = W.create;

export const ModelNew = {
  components: { ModelPick, Pop },
  emits: ["created", "close"],
  setup(_, { emit }) {
    const f = reactive({ service: "", name: "", id: "", llm_base_url: "", llm_model: "", llm_api_key: "", voice_pipeline: "shared_omlx" });
    const has = computed(() => ({ ...fieldsOf(f.service), key: takesKey(f.service, f.llm_base_url) }));
    watch(() => has.value.key, (on) => { if (!on) f.llm_api_key = ""; }); // what is not on the page is not sent
    function choose(service) {
      const mine = f.name.trim() && f.name !== W.names[f.service]; // a name that was typed stays
      const { llm_base_url, llm_model } = startOf(service);
      Object.assign(f, { service, llm_base_url, llm_model, llm_api_key: "", voice_pipeline: "shared_omlx" }, mine ? {} : { name: W.names[service] }); // a key never goes along to another service
    }
    choose("deepseek");
    const typed = computed(() => Object.entries({ ...startOf(f.service), name: W.names[f.service], id: "", llm_api_key: "" }).some(([k, v]) => k in f && f[k] !== v));
    const { look, left } = keepKeysHome(() => f.service, f, () => ({ llm_api_key: originOf(f.llm_base_url || startOf(f.service).llm_base_url, f.service) }));
    const keySays = computed(() => (left("llm_api_key") ? W.keyAgain : has.value.local ? W.keyOptional : C.keyLater));

    const problem = ref(""), busy = ref(false), picking = ref(null);
    const openPick = () => { look(); const s = startOf(f.service); picking.value = { provider: s.llm_provider, preset: s.llm_preset, base_url: f.llm_base_url.trim(), api_key: f.llm_api_key.trim(), category: "llm" }; };
    async function submit() {
      look();
      const name = f.name.trim(), id = f.id.trim().toLowerCase();
      problem.value = name ? newIdProblem(id, store.models) : W.nameEmpty;
      if (!problem.value && !has.value.muse && f.llm_api_key.trim() && !f.llm_model.trim()) problem.value = W.needModel;
      if (problem.value) return;
      busy.value = true;
      try {
        const { llm_provider, llm_preset } = startOf(f.service);
        const d = await api("/api/model-profiles", {
          ...(id ? { id } : {}), name, llm_provider, llm_preset, llm_base_url: f.llm_base_url.trim(), llm_model: f.llm_model.trim(),
          ...(f.llm_api_key.trim() ? { llm_api_key: f.llm_api_key.trim() } : {}), voice_pipeline: f.voice_pipeline,
        });
        if (Array.isArray(d.model_profiles)) store.models = d.model_profiles;
        toast(d.given_to?.length ? C.given(d.model_profile.name) : C.done(d.model_profile.name));
        emit("created", d.model_profile);
      } catch (err) { problem.value = L.failed(err.message); }
      busy.value = false;
    }
    const groups = [[W.local, LOCAL], [W.cloud, CLOUD]];
    return { L, W, C, f, typed, has, hintPlace, choose, problem, busy, picking, openPick, submit, groups, look, keySays };
  },
  template: /* html */ `
    <pop v-slot="{ close }" :title="C.title" :keep="typed || busy" asks @close="$emit('close')">
      <form @submit.prevent="submit" @change="look">
        <div v-for="[title, ids] in groups" :key="title" role="group" :aria-label="title"><p class="label">{{ title }}</p><div class="chips"><button v-for="id in ids" :key="id" type="button" class="chip" :aria-pressed="f.service === id" @click="choose(id)">{{ W.services[id] }}</button></div></div>
        <label><span>{{ W.name }}</span><input v-model="f.name" class="input" type="text" maxlength="24" /></label>
        <p v-if="has.muse" class="sub">{{ C.muse }}</p>
        <label v-if="has.url"><span>{{ W.url }}</span><input v-model="f.llm_base_url" class="input" type="text" inputmode="url" :placeholder="f.service === 'omlx' ? W.urlShared : 'https://…/v1'" /><span v-if="has.local && hintPlace(f.service, f.llm_base_url)" class="sub tip">{{ W.lan(f.service, hintPlace(f.service, f.llm_base_url)) }}</span></label>
        <label v-if="has.key"><span>{{ W.key }}</span><input v-model="f.llm_api_key" class="input" type="password" autocomplete="off" :placeholder="keySays" /></label>
        <div v-if="!has.muse"><label class="label" for="m-new-model">{{ W.model }}</label><div class="with-btn"><input id="m-new-model" v-model="f.llm_model" class="input" type="text" :placeholder="W.modelNone" v-model-name /><button type="button" class="btn soft" @click="openPick">{{ L.pick.open }}</button></div></div>
        <label v-if="has.gemini"><span>{{ W.voice.title }}</span><select v-model="f.voice_pipeline" class="input"><option v-for="kind in ['shared_omlx', 'gemini_live']" :key="kind" :value="kind">{{ W.voice.kinds[kind][0] }}</option></select></label>
        <label><span>{{ C.id }}</span><input v-model="f.id" class="input code" type="text" maxlength="24" :placeholder="C.idHint" /><span class="sub tip">{{ C.idTip }}</span></label>
        <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
        <footer><button type="button" class="btn" :disabled="busy" @click="close">{{ L.word.cancel }}</button><button class="btn fill" :disabled="busy">{{ C.go }}</button></footer>
      </form>
      <model-pick v-if="picking" :request="picking" :current="f.llm_model" @pick="(id) => { f.llm_model = id; picking = null; }" @close="picking = null" />
    </pop>`,
};
