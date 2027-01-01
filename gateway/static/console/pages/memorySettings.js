// 記憶設定. Each change is saved at once.
import { computed, onBeforeUnmount, ref, watch } from "../../vendor/vue.js";
import { api, attempt, toast } from "../api.js";
import { ModelPick } from "../components/ModelPick.js";
import { Switch } from "../components/Switch.js";
import { forgetKeys, keepKeysHome, settled, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { beside, originOf } from "../services.js";
import { modelById, store } from "../store.js";

const W = L.memory.set;
const EMBED = { omlx: "Qwen3-Embedding-0.6B-8bit" };
const LOCAL = ["ollama", "lmstudio", "llamacpp", "vllm", "sglang"];
const TOGGLES = [["memory_enabled", "use"], ["memory_auto_extract", "auto"], ["context_summary_enabled", "recap"]];

// While the page is open it looks after the key itself: another address is saved while the key for it is being typed
const open = ref(false);
forgetKeys(() => (open.value ? {} : { memory: { key: originOf(store.config?.memory_embedding_base_url) } }), (id) => id);

export const MemorySettings = {
  components: { ModelPick, SwitchButton: Switch },
  setup() {
    const cfg = computed(() => store.config);
    const on = (key) => cfg.value[key] !== false;
    let saving = Promise.resolve(); // one after another, so that a test never runs before the value it should test is saved
    // A function is asked when its turn comes; nothing left to save is fine too. Says whether it is saved.
    const save = (patch) => (saving = saving.then(() => attempt(async () => {
      const now = typeof patch === "function" ? patch() : patch;
      if (Object.keys(now).length) { store.config = await api("/api/config", now); toast(W.saved); }
      return true;
    })));

    // ---- which model tidies up ----
    const usable = computed(() => store.models.filter((m) => m.llm_provider !== "muse_bridge"));
    const isLocal = (m) => m.is_local_endpoint || m.llm_provider === "omlx" || LOCAL.includes(m.llm_preset);
    const groups = computed(() => [[W.local, usable.value.filter(isLocal)], [W.cloud, usable.value.filter((m) => !isLocal(m))]].filter(([, list]) => list.length));
    const OLD = { omlx: "qwen", gemini: "gemini" }; // saved before models had an id of their own
    const tidier = computed(() => { const id = cfg.value.memory_extract_model_profile_id || OLD[cfg.value.memory_extract_provider]; return id && modelById(id) ? id : id === "none" ? id : "auto"; });

    // ---- searching by meaning ----
    // shown as soon as it is chosen: fields that come and go when the answers arrive would take along what is typed in them
    const chosen = ref("");
    let last = null;
    const embedder = computed(() => chosen.value || cfg.value.memory_embedding_provider || "omlx");
    const model = computed(() => cfg.value.memory_embedding_model || EMBED[embedder.value] || "");
    const changed = ref(false), picking = ref(false), note = ref(null), busy = ref("");
    // what is typed stays in its field until it is saved, whatever arrives in the meantime; it is sent when the field is left
    const url = () => cfg.value.memory_embedding_base_url || "";
    const { form, drop } = useDraft(() => "memory", () => ({ url: url(), model: model.value, key: "" }), ["url", "model", "key"]);
    const { look, left } = keepKeysHome(() => embedder.value, form, () => ({ key: originOf(form.url) }));
    watch(() => originOf(url()), look); // changed in another window
    open.value = true;
    onBeforeUnmount(() => { open.value = false; });
    const modelMissing = computed(() => embedder.value !== "none" && embedder.value !== "omlx" && !String(form.model || "").trim());
    const names = {}; // the name that was used with each service, while the page is open
    function useEmbedder(id) {
      // a model name of the old service means nothing to the new one
      changed.value = id !== "none";
      names[embedder.value] = form.model.trim(); // what the field shows: the answer of the Gateway may still be on its way
      chosen.value = id;
      const nextModel = id === "none" ? undefined : (names[id] || EMBED[id] || "");
      if (nextModel !== undefined) form.model = nextModel;
      const mine = last = save({ memory_embedding_provider: id, ...(nextModel !== undefined ? { memory_embedding_model: nextModel } : {}) });
      mine.then((ok) => {
        if (ok && nextModel !== undefined) settled("memory", { model: nextModel });
        if (last !== mine) return;
        chosen.value = "";
        if (!ok) drop(["model"]); // refused: the old service with its model is still in use
      });
    }
    function useModel(id) {
      changed.value = true;
      picking.value = false;
      const name = form.model = id.trim() || EMBED[embedder.value] || "";
      save({ memory_embedding_model: name }).then((ok) => { if (ok) settled("memory", { model: name }); });
    }
    // The key is meant for the address that is on the screen. When that was refused before, it is sent again together
    // with the key: alone, the key would go to the old service. Leaving a field tries again what could not be saved, but a
    // key that was typed for another address is gone (C-69).
    let sending = "";
    const keyGone = ref(false);
    function useServer() {
      look();
      const address = (form.url = form.url.trim()), typed = (form.key = form.key.trim()), key = address && typed, all = `${address}\n${key}`; // a key waits for its address
      if (all === sending) return; // a field that is left says so twice
      sending = all;
      let had = false, sent = {};
      save(() => {
        had = cfg.value.memory_embedding_api_key_set;
        sent = { ...(address !== url() && { url: address }), ...(key && { key }) };
        return { ...("url" in sent && { memory_embedding_base_url: address }), ...(key && { memory_embedding_api_key: key }) };
      }).then((ok) => {
        if (sending === all) sending = "";
        if (ok) settled("memory", sent);
        if (ok && had) keyGone.value = !cfg.value.memory_embedding_api_key_set; // it does not go along to another server
      });
    }
    const clearKey = () => { drop(["key"]); keyGone.value = false; save({ memory_embedding_api_key: "" }); };
    const keySays = computed(() => (cfg.value.memory_embedding_api_key_set ? W.keySet : keyGone.value || left("key") ? L.models.keyAgain : ""));
    const request = computed(() => ({
      provider: embedder.value,
      base_url: { omlx: cfg.value.omlx_base_url, openai_compat: cfg.value.memory_embedding_base_url }[embedder.value] || "",
      api_key: embedder.value === "openai_compat" && cfg.value.memory_embedding_api_key_set ? "***" : "",
      category: "embedding",
    }));
    async function run(name, path, body, done) {
      busy.value = name;
      note.value = null;
      await saving;
      try {
        const data = await api(path, body);
        if (data.ok === false && !data.failed) throw new Error(data.error || data.detail);
        note.value = { good: !data.failed, text: done(data) };
      } catch (err) { note.value = { text: L.failed(err.message) }; }
      busy.value = "";
    }
    const pick = async () => { await saving; picking.value = true; }; // the list comes from the address that was just typed
    const test = () => run("test", "/api/memories/test-embedding", {}, (d) => (d.provider === "none" ? W.testOff : W.testOk(d.model || d.model_key, d.dims, Math.round(d.latency_ms ?? 0))));
    const reindex = () => run("index", "/api/memories/reindex", { force_all: false }, (d) => {
      if (d.stats) store.memoryStats = d.stats;
      if (d.failed) return W.reindexFailed(d.embedded_now, d.failed, d.error);
      changed.value = false;
      return W.reindexed(d.embedded_now ?? 0);
    });

    return { L, W, beside, TOGGLES, EMBED, cfg, on, save, groups, tidier, embedder, model, modelMissing, form, changed, picking, note, busy, useEmbedder, useModel, useServer, clearKey, keySays, request, pick, test, reindex };
  },
  template: /* html */ `
    <div class="main-in">
      <header class="head"><h2>{{ L.memory.settings }}</h2></header>
      <div class="columns">
        <div>
        <section class="group">
          <h3>{{ W.groupUse }}</h3>
          <div class="rows">
            <div v-for="[key, word] in TOGGLES" :key="key" class="row"><span class="grow">{{ W[word] }}<span v-if="W[word + 'Why']" class="sub">{{ W[word + "Why"] }}</span></span><switch-button :model-value="on(key)" :label="W[word]" @update:model-value="save({ [key]: $event })" /></div>
            <label class="row"><span class="grow">{{ W.model }}<span v-if="tidier === 'none'" class="sub warn">{{ W.modelGone }}</span></span>
              <select :value="tidier" @change="save({ memory_extract_model_profile_id: $event.target.value })">
                <option v-if="tidier === 'none'" value="none" disabled>{{ L.models.modelUnset }}</option>
                <option value="auto">{{ W.follow }}</option>
                <optgroup v-for="[name, list] in groups" :key="name" :label="name"><option v-for="m in list" :key="m.id" :value="m.id">{{ m.name }}</option></optgroup>
              </select></label>
          </div>
        </section>
        <section class="group">
          <h3>{{ W.groupData }}</h3>
          <div class="rows"><div class="row"><span class="grow">{{ W.export }}<span class="sub">{{ W.exportWhy }}</span></span><a class="btn soft" href="/api/memories/export" download><icon name="download" :size="20" />{{ W.export }}</a></div></div>
        </section>
        </div>

        <section class="group">
          <h3>{{ W.groupSearch }}</h3>
          <div class="rows">
            <label class="row"><span class="grow">{{ W.mode }}</span><select :value="cfg.memory_retrieval_mode || 'hybrid'" @change="save({ memory_retrieval_mode: $event.target.value })"><option v-for="(name, id) in W.modes" :key="id" :value="id">{{ id === "hybrid" && embedder === "none" ? L.memory.byWords : name }}</option></select></label>
            <label class="row"><span class="grow">{{ W.embedder }}</span><select :value="embedder" @change="useEmbedder($event.target.value)"><option v-for="(name, id) in W.embedders" :key="id" :value="id">{{ name }}</option></select></label>
            <template v-if="embedder === 'openai_compat'">
              <label class="row is-wide"><span class="grow">{{ W.url }}</span><input type="text" inputmode="url" :placeholder="beside('http://127.0.0.1:11434/v1')" v-model="form.url" @change="useServer" @blur="useServer" /></label>
              <label class="row is-wide"><span class="grow">{{ W.key }}</span><input type="password" autocomplete="off" :placeholder="keySays" v-model="form.key" @change="useServer" @blur="useServer" /><button v-if="cfg.memory_embedding_api_key_set" type="button" class="btn danger" @click="clearKey">{{ W.keyClear }}</button></label>
            </template>
            <div v-if="embedder !== 'none'" class="row is-name"><label class="grow" for="embed-model">{{ W.embedModel }}</label><input id="embed-model" type="text" :placeholder="EMBED[embedder] || L.models.modelNone" v-model="form.model" v-model-name @change="useModel(form.model)" /><button type="button" class="btn soft" @click="pick">{{ L.pick.open }}</button></div>
            <div v-if="embedder !== 'none'" class="row"><span class="grow">{{ W.merge }}<span class="sub">{{ W.mergeWhy }}</span></span><switch-button :model-value="on('memory_semantic_dedup')" :label="W.merge" @update:model-value="save({ memory_semantic_dedup: $event })" /></div>
            <div v-if="embedder !== 'none'" class="row has-buttons"><span class="grow">{{ W.reindex }}<span class="sub">{{ W.reindexWhy }}</span></span>
              <button type="button" class="btn" :disabled="!!busy" @click="test">{{ busy === "test" ? W.testing : W.test }}</button>
              <button type="button" :class="['btn', changed ? 'fill' : 'soft']" :disabled="!!busy" @click="reindex">{{ busy === "index" ? W.reindexing : W.reindex }}</button></div>
          </div>
          <p v-if="modelMissing" class="sub warn">{{ W.modelUnset }}</p>
          <p v-if="note" :class="['note', note.good ? 'good' : 'bad']" role="status">{{ note.text }}</p>
          <p v-else-if="changed" class="note" role="status">{{ W.changed }}</p>
        </section>
      </div>
      <model-pick v-if="picking" :request="request" :current="model" @pick="useModel" @close="picking = false" />
    </div>`,
};
