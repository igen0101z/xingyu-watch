// 設定 → 對話模型: where a model runs, how it answers, what it costs, and which voice goes with it
import { computed, onMounted, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, copyText, toast } from "../api.js";
import { ModelAnswer } from "../components/ModelAnswer.js";
import { ModelMoney } from "../components/ModelMoney.js";
import { ModelPick } from "../components/ModelPick.js";
import { homesOf, ModelVoice, OWN, VOICE_FIELDS, VOICE_KEYS, voiceChangeIsFine } from "../components/ModelVoice.js";
import { MusePairing } from "../components/MusePairing.js";
import { SaveBar } from "../components/SaveBar.js";
import { SideList } from "../components/SideList.js";
import { UsedBy } from "../components/UsedBy.js";
import { forget, forgetGone, forgetKeys, hasDraft, keepKeysHome, settled, typedOf, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { CLOUD, fieldsOf, hintPlace, LOCAL, noModelOf, originOf, searchesItself, serviceOf, startOf, takesKey } from "../services.js";
import { modelById, store } from "../store.js";
import { loadUsage, usage } from "../usage.js";
import { ModelNew } from "./modelNew.js";

const W = L.models, V = L.settings.voicePage;
const TEXT = ["name", "llm_base_url", "llm_model", "gemini_live_model", "billing_team_id", "muse_session_id"];
const KEYS = ["llm_api_key", "billing_api_key"];
const LIMITS = { llm_max_tokens: [32, 2048, 1], llm_context_turns: [4, 30, 1], llm_temperature: [0, 2, 0.01], muse_max_spoken_sentences: [0, 20, 1] };
const MOVE = ["service", "search", "llm_base_url", "llm_model", "llm_api_key"]; // what changes together with the service
const FIELDS = [...MOVE, ...TEXT.filter((f) => !MOVE.includes(f)), "billing_api_key", ...Object.keys(LIMITS), ...VOICE_FIELDS];

const key = (id) => `model:${id}`;
// also while another page is open
forgetGone(() => store.models.map((x) => x.id), key);
forgetKeys(() => Object.fromEntries(store.models.map((x) => {
  const service = serviceOf(x), voice = [x.voice_pipeline, originOf(x.voice_base_url), originOf(x.voice_tts_base_url)].join();
  return [x.id, { llm_api_key: `${service} ${originOf(x.llm_base_url, service)}`, billing_api_key: service, ...Object.fromEntries(VOICE_KEYS.map((k) => [k, voice])) }];
})), key);

export const ModelsPart = {
  components: { ModelAnswer, ModelMoney, ModelNew, ModelPick, ModelVoice, MusePairing, SaveBar, SideList, UsedBy },
  setup() {
    onMounted(loadUsage);
    const m = computed(() => modelById(store.item) || store.models[0] || null);
    const saved = () => {
      const x = m.value || {}, own = OWN.includes(x.voice_pipeline), out = { service: m.value ? serviceOf(x) : "", search: x.resolved_search_mode || "off" };
      for (const f of TEXT) out[f] = x[f] || "";
      for (const f of Object.keys(LIMITS)) out[f] = x[f] ?? 0;
      for (const f of VOICE_FIELDS) out[f] = own ? x[f] || "" : ""; // addresses that are left over from another type
      for (const f of [...KEYS, ...VOICE_KEYS]) out[f] = ""; // the Gateway never shows a key
      return { ...out, voice_pipeline: x.voice_pipeline || "shared_omlx" };
    };
    const { form, dirty, changes, discard, drop } = useDraft(() => key(m.value?.id || ""), saved, FIELDS);
    const searx = useDraft(() => "searxng", () => ({ url: store.config.searxng_base_url || "" }), ["url"]);

    const service = computed(() => form.service), stored = computed(() => serviceOf(m.value)), moving = computed(() => service.value !== stored.value);
    const has = computed(() => ({
      ...(moving.value ? fieldsOf(service.value) : { ...fieldsOf(service.value, LOCAL.includes(service.value) || !!m.value.is_local_endpoint), search: m.value.supports_native_search ? ["off", "native", "searxng"] : ["off", "searxng"] }),
      key: takesKey(service.value, form.llm_base_url),
    }));
    watch(() => [m.value?.id, has.value.key], ([id, on], [before]) => { if (id === before && !on) drop(["llm_api_key"]); }); // what is not on the page is not sent
    const showsSearx = computed(() => !has.value.muse && (moving.value ? form.search : m.value.resolved_search_mode) === "searxng");
    const unsaved = computed(() => dirty.value || (showsSearx.value && searx.dirty.value));
    function chooseService(event) {
      const id = event.target.value;
      drop(MOVE);
      if (id === stored.value) return;
      const start = startOf(id), now = m.value.resolved_search_mode;
      Object.assign(form, { service: id, llm_base_url: start.llm_base_url, llm_model: start.llm_model, search: LOCAL.includes(id) ? "searxng" : now === "native" && !searchesItself(id) ? "off" : now });
    }
    // A stored key stays with the computer it belongs to
    const homeOf = (url) => has.value.claude ? originOf(url || startOf("anthropic").llm_base_url, "anthropic") : originOf(url);
    const keyGone = computed(() => moving.value || (has.value.url && homeOf(form.llm_base_url) !== homeOf(m.value.llm_base_url)));
    const { look, left } = keepKeysHome(() => `${m.value?.id} ${service.value}`, form, () => ({ llm_api_key: m.value && has.value.url ? homeOf(form.llm_base_url) : service.value }));
    const keySays = computed(() => {
      const none = has.value.local ? W.keyOptional : W.keyNone, set = m.value.llm_api_key_set;
      if (moving.value && has.value.gemini && store.config.gemini_api_key_set) return W.keyBorrowed;
      const lost = left("llm_api_key") && homeOf(form.llm_base_url) !== homeOf(m.value.llm_base_url);
      if (keyGone.value) return set || lost ? W.keyAgain : none;
      return m.value.llm_api_key_borrowed ? W.keyBorrowed : set ? W.keySet : lost ? W.keyAgain : none;
    });

    let line = Promise.resolve(); // one after another, so the last click wins
    function save(patch, id = m.value.id, over = []) { // over: what is saved takes the place of what was typed there
      const typed = typedOf(key(id), over);
      return (line = line.then(async () => !!(await attempt(async () => {
        const d = await api(`/api/model-profiles/${encodeURIComponent(id)}`, patch);
        settled(key(id), typed);
        if (Array.isArray(d.model_profiles)) store.models = d.model_profiles;
        toast(d.given_to?.length ? W.given : W.saved);
        return true;
      }))));
    }
    async function pick(event, field, from = field) { // a choice that could not be saved goes back to what is saved
      const { target } = event;
      if (!(await save({ [field]: target.value }))) target.value = m.value?.[from];
    }
    async function clearKey(field) {
      const { id } = m.value, searches = m.value.llm_api_key_lent && store.config.memory_embedding_provider === "gemini";
      const everyones = field === "llm_api_key" && ((id === "gemini" && has.value.gemini) || searches);
      if (await ask({ title: W.clearTitle(W.keys[field]), text: everyones ? W.clearTextGemini : W.clearText, yes: L.word.clear })) save({ [field]: "" }, id, [field]);
    }
    async function saveSearx() {
      if (!searx.dirty.value) return true;
      const sent = searx.changes();
      return !!(await attempt(async () => { store.config = await api("/api/config", { searxng_base_url: sent.url.trim() }); settled("searxng", sent); toast(W.saved); return true; }));
    }

    const numbers = computed(() => (has.value.muse ? ["muse_max_spoken_sentences"] : ["llm_max_tokens", "llm_context_turns", ...(has.value.temperature ? ["llm_temperature"] : [])])); // the ones on the page
    function patchOf(typed) {
      const patch = {}, text = (f) => String(form[f] ?? "").trim(), stays = !moving.value;
      for (const f of TEXT) if (f in typed) patch[f] = text(f);
      for (const f of KEYS) if (f in typed && text(f)) patch[f] = text(f); // an empty box keeps the stored key
      for (const [f, [low, high, step]] of Object.entries(LIMITS)) {
        if (!(f in typed) || !numbers.value.includes(f)) continue;
        const n = form[f] === "" ? NaN : Number(form[f]), top = f === "llm_temperature" && has.value.claude ? 1 : high;
        if (Number.isFinite(n)) patch[f] = Math.max(low, Math.min(top, step === 1 ? Math.round(n) : n));
      }
      if (stays && "llm_base_url" in patch) { // another address can be another service
        const now = serviceOf({ ...m.value, llm_base_url: patch.llm_base_url });
        if (now !== stored.value) patch.llm_preset = startOf(now).llm_preset;
      }
      if (!stays) {
        const { llm_provider, llm_preset } = startOf(service.value);
        Object.assign(patch, { llm_provider, llm_preset, llm_base_url: text("llm_base_url"), llm_model: text("llm_model"), llm_api_key: text("llm_api_key"), llm_search_mode: has.value.muse ? "off" : form.search });
        if (has.value.claude && form.llm_temperature > 1) patch.llm_temperature = 1;
      }
      if ("voice_pipeline" in typed) for (const f of VOICE_FIELDS) patch[f] = text(f); // all of it, so that nothing is left from the type before
      else for (const f of VOICE_FIELDS) if (f in typed && (text(f) || !VOICE_KEYS.includes(f))) patch[f] = text(f);
      return patch;
    }
    const unset = computed(() => noModelOf({ id: m.value.id, llm_provider: startOf(service.value).llm_provider }, store.config, form));
    const saving = ref(false);
    async function saveAll() {
      look();
      const { id } = m.value, typed = changes(), patch = patchOf(typed), withSearx = showsSearx.value; // all of it now: another model may be opened before the answers are here
      if ("name" in typed && !typed.name.trim()) { toast(W.nameEmpty, true); return false; }
      if (numbers.value.some((f) => typed[f] === "")) { toast(W.numberEmpty, true); return false; }
      const ownKeyAfter = !has.value.muse && has.value.key && (
        Boolean(String(form.llm_api_key ?? "").trim())
        || (m.value.llm_api_key_set && !m.value.llm_api_key_borrowed && !keyGone.value)
      );
      if (ownKeyAfter && !String(form.llm_model ?? "").trim()) { toast(W.needModel, true); return false; }
      if (Object.entries(homesOf(form)).some(([f, home]) => String(form[f] ?? "").trim() && !home)) { toast(V.needUrl, true); return false; }
      if ("voice_pipeline" in typed && !(await voiceChangeIsFine(typed.voice_pipeline, id))) return false;
      saving.value = true;
      let ok = !withSearx || (await saveSearx());
      if (ok && Object.keys(patch).length) ok = await save(patch, id);
      if (ok) settled(key(id), typed);
      saving.value = false;
      return ok;
    }
    const discardAll = () => { discard(); if (showsSearx.value) searx.discard(); };

    const testing = ref(false), result = ref(null);
    watch(() => m.value?.id, () => { result.value = null; });
    async function test() { // the Gateway tests what is stored
      const { id } = m.value;
      if (unsaved.value && !(await saveAll())) return;
      testing.value = true;
      result.value = null;
      let found;
      try {
        const d = await api(`/api/model-profiles/${encodeURIComponent(id)}/test`, {});
        if (d.status) store.muse = d.status;
        found = { good: d.ok && (!d.voice_test || d.voice_test.ok), lines: [d.ok ? W.test.ok(d) : W.test.failed(d.error || L.noAnswer), ...(d.voice_test ? [W.test.voice(d.voice_test)] : [])] };
      } catch (err) { found = { lines: [L.failed(err.message)] }; }
      if (m.value?.id === id) result.value = found;
      testing.value = false;
    }

    const usersOf = (x) => store.profiles.filter((p) => p.model_profile_id === x.id);
    const rows = computed(() => store.models.map((x) => {
      const users = usersOf(x), id = serviceOf(x), money = usage.of[x.id]?.balance || {};
      return { id: x.id, name: x.name, sub: W.services[id], noModel: noModelOf(x, store.config), users, here: LOCAL.includes(id) || x.is_local_endpoint, money: money.formatted || "", low: !!money.low_balance, also: `${x.llm_model} ${users.map((p) => p.name).join(" ")}` };
    }));
    const removeWhy = computed(() => {
      const users = usersOf(m.value);
      return m.value.builtin ? W.removeBuiltin : !users.length ? "" : W.removeUsed(users.length < 3 ? users.map((p) => p.name).join(L.and) : W.people(users.length));
    });
    const picking = ref(null), adding = ref(false);
    watch(() => m.value?.id, () => { picking.value = null; }); // the list was for the model that was open before
    const openPick = () => { look(); const s = startOf(service.value); picking.value = { provider: s.llm_provider, preset: moving.value ? s.llm_preset : m.value.llm_preset, base_url: has.value.url ? form.llm_base_url.trim() : "", api_key: form.llm_api_key.trim(), category: "llm" }; };
    const created = (d) => { adding.value = false; location.hash = `#settings/model/${encodeURIComponent(d.id)}`; };
    const copyId = async () => { if (await copyText(m.value.id)) toast(L.word.copied); };
    async function remove() {
      const { id, name } = m.value;
      if (!(await ask({ title: W.removeTitle(name), text: W.removeText, yes: L.word.remove }))) return;
      const from = location.hash;
      await attempt(async () => {
        const d = await api(`/api/model-profiles/${encodeURIComponent(id)}`, undefined, "DELETE");
        forget(key(id));
        if (Array.isArray(d.model_profiles)) store.models = d.model_profiles;
        if (location.hash === from) location.hash = "#settings/model"; // unless another page was opened meanwhile
        toast(W.removed(name));
      });
    }
    const groups = [[W.local, LOCAL], [W.cloud, CLOUD]];
    return {
      L, W, m, form, searx: searx.form, unsaved, service, moving, has, chooseService, keyGone, keySays, save, pick, drop, clearKey, saveSearx, saveAll, discardAll, saving,
      unset, testing, result, test, usersOf, rows, hintPlace, removeWhy, picking, openPick, adding, created, copyId, remove, groups, hasDraft, key, look,
    };
  },
  template: /* html */ `
    <section>
      <side-list back :title="W.title" :add="W.add" :items="rows" :current="m?.id" :to="(id) => '#settings/model/' + encodeURIComponent(id)" @add="adding = true">
        <template #row="{ item }"><span class="mark"><icon :name="item.here ? 'cpu' : 'globe'" :size="20" /></span><span class="grow"><span class="top"><b>{{ item.name }}</b><i v-if="hasDraft(key(item.id))" class="dot" role="img" :aria-label="L.shared.unsaved" :title="L.shared.unsaved"></i><span :class="['end', { low: item.low }]">{{ item.money }}</span></span><span class="top"><span class="sub">{{ item.sub }}<template v-if="item.noModel">{{ L.sep }}<span class="warn">{{ W.modelUnset }}</span></template></span><used-by small :profiles="item.users" /></span></span></template>
      </side-list>
      <main class="main">
        <div v-if="m" class="main-in" :key="m.id" @change="look">
          <header class="head">
            <div class="title"><h2>{{ m.name }}</h2><used-by :profiles="usersOf(m)" :what="m.name" /></div>
            <button type="button" class="btn soft" :disabled="testing || saving" @click="test">{{ testing ? W.test.now : W.test.go }}</button>
          </header>
          <div v-if="result" :class="['note', result.good ? 'good' : 'bad']" role="status"><p v-for="line in result.lines" :key="line">{{ line }}</p></div>
          <div class="columns">
            <div>
              <section class="group">
                <h3>{{ W.link }}</h3>
                <div class="rows">
                  <label class="row"><span class="grow">{{ W.service }}</span><select :value="service" @change="chooseService"><optgroup v-for="[name, ids] in groups" :key="name" :label="name"><option v-for="id in ids" :key="id" :value="id">{{ W.services[id] }}</option></optgroup></select></label>
                  <label v-if="has.url" class="row is-name"><span class="grow">{{ W.url }}</span><input type="text" inputmode="url" :placeholder="service === 'omlx' ? W.urlShared : has.claude ? 'https://api.anthropic.com' : 'https://…/v1'" v-model="form.llm_base_url" /></label>
                  <div v-if="has.key" class="row is-wide"><label class="grow" for="m-key">{{ W.key }}</label><input id="m-key" type="password" autocomplete="off" :placeholder="keySays" v-model="form.llm_api_key" /><button v-if="m.llm_api_key_set && !m.llm_api_key_borrowed && !keyGone" type="button" class="btn danger" @click="clearKey('llm_api_key')">{{ L.word.clear }}</button></div>
                  <div v-if="!has.muse" class="row is-name"><label class="grow" for="m-model">{{ W.model }}</label><input id="m-model" type="text" :placeholder="W.modelNone" v-model="form.llm_model" v-model-name /><button type="button" class="btn soft" @click="openPick">{{ L.pick.open }}</button></div>
                  <muse-pairing v-if="has.muse && !moving" :model="m" :form="form" :save="save" />
                </div>
                <p v-if="unset" class="sub warn">{{ W.modelUnset }}</p>
                <p v-if="moving" class="sub warn">{{ W.moving }}</p>
                <p v-if="has.muse" class="sub">{{ W.muse.note }}</p>
                <p v-else-if="has.local && hintPlace(service, form.llm_base_url)" class="sub">{{ W.lan(service, hintPlace(service, form.llm_base_url)) }}</p>
                <p v-else-if="service === 'zhipu'" class="sub">{{ W.zhipu }}</p>
              </section>
              <model-answer v-if="!has.muse" :model="m" :form="form" :has="has" :service="service" :moving="moving" :searx="searx" :save-searx="saveSearx" :save="save" :pick="pick" />
            </div>
            <div>
              <model-money :model="m" :form="form" :has="has" :save="save" :clear-key="clearKey" />
              <model-voice :model="m" :form="form" :live="has.gemini && !moving" :save="save" :pick="pick" :drop="drop" :clear-key="clearKey" />
              <section class="group">
                <h3>{{ W.other }}</h3>
                <div class="rows">
                  <label class="row"><span class="grow">{{ W.name }}</span><input type="text" maxlength="24" v-model="form.name" /></label>
                  <div class="row"><span class="grow">ID</span><button type="button" class="btn id-copy" :aria-label="L.word.copy + ' ' + m.id" @click="copyId"><code>{{ m.id }}</code><icon name="copy" :size="18" /></button></div>
                  <div class="row"><span class="grow">{{ W.remove }}<span v-if="removeWhy" class="sub">{{ removeWhy }}</span></span><button type="button" class="btn danger" :disabled="!!removeWhy" @click="remove">{{ L.word.remove }}</button></div>
                </div>
              </section>
            </div>
          </div>
          <save-bar :dirty="unsaved" :busy="saving" @save="saveAll" @discard="discardAll" />
        </div>
      </main>
      <model-pick v-if="picking" :endpoint="'/api/model-profiles/' + encodeURIComponent(m.id) + '/models'" :request="picking" :current="form.llm_model" @pick="(id) => { form.llm_model = id; picking = null; }" @close="picking = null" />
      <model-new v-if="adding" @created="created" @close="adding = false" />
    </section>`,
};
