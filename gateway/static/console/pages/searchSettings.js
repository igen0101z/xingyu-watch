// 設定 → 網路搜尋 (C-40): one search service for all models, and how each of them searches
import { computed, onBeforeUnmount, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, copyText, toast } from "../api.js";
import { SaveBar } from "../components/SaveBar.js";
import { settled, typedOf, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { noModelOf, savedSearch, searchOf, searchService, serviceOf } from "../services.js";
import { store } from "../store.js";

const W = L.settings.searchPage, M = L.models;
const KINDS = [["tavily", "globe"], ["searxng", "home"], ["none", "none"]];
const COMMAND = "docker compose --profile searxng up -d";
let typedUrl; // for SearXNG, while another service is chosen. It would not be saved, so it is no draft
const busy = ref(""); // what is under way. Saving goes on when the page is left, and whoever comes back has to know

export const SearchSettings = {
  components: { SaveBar },
  setup() {
    // One draft, so that looking at another service does not stop the one that works
    const { form, dirty, changes, discard, drop } = useDraft(() => "search", savedSearch, ["service", "key", "url"]);
    const service = computed(() => searchService(form));
    const note = ref(null);
    let asked = 0;
    const forgetNote = () => { asked += 1; note.value = null; if (busy.value !== "save") busy.value = ""; }; // also the answer that is still on its way: it was about something else
    // Only what belongs to the service on the page is saved or called unsaved. A key goes, as on the other pages; an address waits until its service is chosen again.
    function sort() {
      if (form.service === "searxng" && typedUrl !== undefined) { form.url = typedUrl; typedUrl = undefined; }
      if (busy.value === "save") return; // nothing is dropped yet: the Gateway tells of it before it answers, and the page is at the saved one for a moment
      if (form.service !== "tavily") drop(["key"]);
      if (form.service !== "searxng") { typedUrl = typedOf("search", ["url"]).url ?? typedUrl; drop(["url"]); }
    }
    watch(() => form.service, () => { sort(); forgetNote(); }, { immediate: true }); // it can be chosen in another window as well
    const over = () => { busy.value = ""; sort(); };
    onBeforeUnmount(forgetNote); // what was found would be entered over what is typed when the page is opened again

    async function run(what, path, body) {
      const mine = (forgetNote(), asked);
      busy.value = what;
      const d = await api(path, body).catch((err) => ({ error: err.message }));
      if (mine !== asked) return;
      busy.value = "";
      if (d.ok && what === "find") form.url = d.url;
      note.value = d.ok ? { good: true, text: W.works(Math.round(d.latency_ms), d.count, d.sample_title) } : { text: L.failed(d.error) };
    }
    const test = () => run("test", "/api/test-search", { search_service: form.service, tavily_api_key: form.key, searxng_base_url: form.url }); // without a key: the stored one
    const find = () => run("find", "/api/find-searxng", {});

    async function save() {
      const sent = changes(), key = form.key.trim();
      busy.value = "save";
      await attempt(async () => {
        // the service always: whoever has used SearXNG since before there was a choice has none stored
        store.config = await api("/api/config", { search_service: form.service, ...("url" in sent && { searxng_base_url: sent.url.trim() }), ...(key && { tavily_api_key: key }) });
        settled("search", sent);
        toast(M.saved);
      });
      over();
    }
    async function clearKey() {
      if (!(await ask({ title: M.clearTitle(M.key), text: M.clearText, yes: L.word.clear }))) return;
      const typed = typedOf("search", ["key"]);
      busy.value = "save";
      await attempt(async () => {
        store.config = await api("/api/config", { tavily_api_key: "" });
        settled("search", typed);
        forgetNote();
        toast(M.saved);
      });
      over();
    }
    const discardAll = () => { typedUrl = undefined; discard(); forgetNote(); };
    const copy = async () => { if (await copyText(COMMAND)) toast(L.word.copied); };

    const models = computed(() => store.models.filter((m) => m.llm_provider !== "muse_bridge").map((m) => ({ id: m.id, name: m.name, sub: M.services[serviceOf(m)], noModel: noModelOf(m, store.config), ...searchOf(m) }))); // with the service that is saved: a choice here is saved at once, and would mean that one
    let line = Promise.resolve(); // one after another, so the last click wins
    function pick(m, { target }) {
      const mode = target.value;
      line = line.then(async () => {
        const ok = await attempt(async () => {
          store.models = (await api(`/api/model-profiles/${encodeURIComponent(m.id)}`, { llm_search_mode: mode })).model_profiles;
          toast(M.saved);
          return true;
        });
        if (!ok) target.value = models.value.find((x) => x.id === m.id)?.now;
      });
    }
    return { L, W, M, KINDS, COMMAND, store, form, dirty, service, busy, note, forgetNote, test, find, save, clearKey, discardAll, copy, models, pick };
  },
  template: /* html */ `
    <div class="main-in">
      <header class="head"><h2>{{ L.settings.search }}</h2></header>
      <div class="columns">
        <div>
          <section class="group" role="radiogroup" :aria-label="W.service">
            <h3>{{ W.service }}</h3>
            <div class="rows">
              <button v-for="[id, mark] in KINDS" :key="id" type="button" class="row choice" role="radio" :aria-checked="form.service === id" @click="form.service = id"><icon :name="mark" /><span class="grow">{{ W.services[id][0] }}<span v-if="W.services[id][1]" class="sub">{{ W.services[id][1] }}</span></span><icon v-if="form.service === id" name="check" class="good" /></button>
            </div>
          </section>
          <section v-if="form.service !== 'none'" class="group">
            <h3>{{ W.services[form.service][0] }}</h3>
            <div class="rows">
              <div v-if="form.service === 'tavily'" class="row is-wide"><span class="grow"><label for="s-key">{{ M.key }}</label><a class="go" href="https://www.tavily.com" target="_blank" rel="noopener noreferrer">{{ W.website }}<icon name="next" :size="15" /></a></span><input id="s-key" type="password" autocomplete="off" :placeholder="store.config.tavily_api_key_set ? M.keySet : M.keyNone" v-model="form.key" @input="forgetNote" /><button v-if="store.config.tavily_api_key_set" type="button" class="btn danger" :disabled="!!busy" @click="clearKey">{{ L.word.clear }}</button><button type="button" class="btn soft" :disabled="!!busy || !!service.lacks" @click="test">{{ busy === 'test' ? W.testing : W.test }}</button></div>
              <div v-else class="row is-name"><span class="grow"><label for="s-url">{{ M.url }}</label><span class="sub">{{ W.json }}</span><a class="go" href="https://github.com/searxng/searxng" target="_blank" rel="noopener noreferrer">{{ W.site }}<icon name="next" :size="15" /></a></span><input id="s-url" type="text" inputmode="url" placeholder="http://192.168.1.20:8888" v-model="form.url" @input="forgetNote" /><button type="button" class="btn soft" :disabled="!!busy || !!service.lacks" @click="test">{{ busy === 'test' ? W.testing : W.test }}</button></div>
              <div v-if="form.service === 'searxng' && store.inContainer && service.lacks" class="row is-wide"><span class="grow">{{ W.docker }}<span class="sub">{{ W.dockerWhere }}</span></span><div class="code-row"><code>{{ COMMAND }}</code><button type="button" class="icon-btn" :aria-label="L.word.copy" @click="copy"><icon name="copy" :size="18" /></button></div><button type="button" class="btn soft" style="margin-left: auto" :disabled="!!busy" @click="find"><icon name="refresh" :size="18" />{{ busy === 'find' ? W.finding : W.find }}</button></div>
              <p v-if="note" :class="['row', 'is-note', 'sub', note.good ? 'good' : 'bad']" role="status">{{ note.text }}</p>
            </div>
            <p v-if="form.service === 'tavily'" class="sub">{{ W.sentTo }}</p>
          </section>
        </div>
        <section class="group">
          <h3>{{ W.models }}</h3>
          <div class="rows">
            <label v-for="m in models" :key="m.id" class="row"><span class="grow">{{ m.name }}<span class="sub">{{ m.sub }}<template v-if="m.noModel">{{ L.sep }}<span class="warn">{{ M.modelUnset }}</span></template></span><span v-if="m.lacks" class="sub warn">{{ m.lacks }}</span><span v-if="m.also" class="sub">{{ m.also }}</span></span><select :value="m.now" @change="pick(m, $event)"><option v-for="(name, id) in m.names" :key="id" :value="id">{{ name }}</option></select></label>
          </div>
        </section>
      </div>
      <save-bar :dirty="dirty" :busy="!!busy" @save="save" @discard="discardAll" />
    </div>`,
};
