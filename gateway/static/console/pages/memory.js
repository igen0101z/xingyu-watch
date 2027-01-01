// 記憶: what the characters remember, and how remembering works (memorySettings.js)
import { computed, onActivated, onBeforeUnmount, onDeactivated, reactive, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { Face } from "../components/Face.js";
import { Pop } from "../components/Pop.js";
import { keepsMemories } from "../components/Remembered.js";
import { Switch } from "../components/Switch.js";
import { ToSettings } from "../components/ToSettings.js";
import { alsoUnsaved } from "../draft.js";
import { L } from "../lang/index.js";
import { active, onMessage, profileById, store } from "../store.js";
import { MemorySettings } from "./memorySettings.js";

const W = L.memory;
const two = (n) => String(n).padStart(2, "0");

export const MemoryPage = {
  components: { Face, MemorySettings, Pop, SwitchButton: Switch, ToSettings },
  setup() {
    // ---- which part is open: all, shared, a character, or settings ----
    const part = ref("all");
    const person = computed(() => profileById(part.value));
    const heading = computed(() => (part.value === "shared" ? W.shared : person.value?.name || W.all));
    const count = (scope) => (scope === "all" ? store.memoryStats?.total : store.memoryStats?.by_scope?.[scope]) || "";
    watch(() => store.profiles, () => { if (!["all", "shared", "settings"].includes(part.value) && !person.value) part.value = "all"; });

    // Nobody can see here which of them are left out. Another character has others, so it says nothing on that one's part.
    const pinnedOver = computed(() => {
      const here = active.value && ["all", "shared", store.activeId].includes(part.value) && keepsMemories(active.value);
      const pinned = store.memoryStats?.core_by_scope || {}, n = (pinned.shared || 0) + (pinned[store.activeId] || 0), max = store.config.memory_max_pinned;
      return here && n > max ? W.pinnedOver(n, max) : "";
    });

    // ---- list and search ----
    const items = ref(null), query = ref(""), meaning = ref(true), found = ref(null), summary = ref(""), problem = ref("");
    let shown = false, latest = 0, onScreen = ""; // onScreen: what was asked for the list that is there
    async function load() {
      const mine = ++latest, scope = part.value === "all" ? null : part.value, q = query.value.trim();
      if (scope === "settings") return;
      const asked = JSON.stringify([scope, q, meaning.value]);
      try {
        const data = q // never as part of the address: those are written down
          ? await api("/api/memories/search", { query: q, scope, limit: 40, by_meaning: meaning.value })
          : await api(`/api/memories?${new URLSearchParams({ ...(scope && { scope }) })}`);
        if (mine !== latest) return; // a newer search is on its way
        onScreen = asked;
        problem.value = "";
        found.value = data.results ? { meaning: !!data.used_vector } : null;
        // the server puts everything it has in order; "recent" means that nothing in the memory matched
        if (data.stats) store.memoryStats = data.stats;
        items.value = data.results?.filter((m) => m.matched_by !== "recent") || data.memories || [];
        const all = q ? count(part.value) || 0 : items.value.length; // a search shows only some of them
        summary.value = W.summary(all, q ? 0 : items.value.filter((m) => m.kind === "core").length);
      } catch (err) {
        if (mine !== latest || (items.value && onScreen === asked)) return; // the same list is on the screen already
        onScreen = "";
        found.value = null;
        items.value = [];
        summary.value = "";
        problem.value = L.failed(err.message);
      }
    }
    let typing = null;
    watch(query, () => { clearTimeout(typing); typing = setTimeout(load, 260); });
    watch(part, () => { items.value = found.value = null; summary.value = ""; load(); }); // those of another one must not stand below this name
    watch(meaning, load);
    onActivated(() => { shown = true; load(); });
    onDeactivated(() => { shown = false; });
    onBeforeUnmount(onMessage("welcome", () => shown && load()));
    onBeforeUnmount(onMessage("memory_updated", () => shown && load()));

    // ---- one memory ----
    const typed = reactive({}); // id → text of the memories that are being changed; each waits for its own buttons
    onBeforeUnmount(alsoUnsaved(() => Object.entries(typed).some(([id, text]) => text !== items.value?.find((m) => String(m.id) === id)?.content)));
    const change = (m, patch, done) => attempt(async () => { await api(`/api/memories/${m.id}`, patch, "PATCH"); toast(done); await load(); return true; });
    const pin = (m) => change(m, { kind: m.kind === "core" ? "note" : "core" }, m.kind === "core" ? W.unpinnedDone : W.pinnedDone);
    const saveEdit = async (m) => { const text = typed[m.id].trim(); if (text && (await change(m, { content: text }, W.saved)) && typed[m.id]?.trim() === text) delete typed[m.id]; };
    const remove = async (m) => (await ask({ title: W.removeAsk, text: m.content, yes: L.word.remove })) && attempt(async () => { await api(`/api/memories/${m.id}`, undefined, "DELETE"); delete typed[m.id]; toast(W.removed); load(); });
    const when = (ts) => { const d = new Date(ts * 1000); return ts ? `${d.getMonth() + 1}/${d.getDate()} ${two(d.getHours())}:${two(d.getMinutes())}` : ""; };
    const about = (m) => [
      part.value === "all" && (m.scope === "shared" ? W.shared : W.form.only(profileById(m.scope)?.name || m.scope)),
      m.source === "auto" && W.auto,
      m.matched_by && `${W.matched[m.matched_by] || m.matched_by}${typeof m.vec_sim === "number" ? ` ${Math.round(m.vec_sim * 100)}%` : ""}`,
      when(m.updated_at),
    ].filter(Boolean).join(L.sep);
    const hasEmbedModel = () => {
      const p = store.config.memory_embedding_provider || "omlx";
      return p === "omlx" || (p !== "none" && !!(store.config.memory_embedding_model || "").trim());
    };
    const unindexed = (m) => !m.matched_by && !m.has_embedding && hasEmbedModel();

    // ---- add ----
    const form = ref(null);
    const startAdding = () => { form.value = reactive({ content: "", scope: person.value ? part.value : "shared", pinned: false, problem: "", busy: false }); };
    async function add() {
      const f = form.value;
      if (f.busy) return;
      f.problem = f.content.trim() ? "" : W.form.empty;
      if (f.problem) return;
      f.busy = true;
      try {
        await api("/api/memories", { content: f.content.trim(), scope: f.scope, kind: f.pinned ? "core" : "note", importance: f.pinned ? 5 : 3 });
        if (form.value === f) form.value = null; // not another one that was begun in the meantime
        toast(W.form.done);
        load();
      } catch (err) { f.problem = L.failed(err.message); }
      f.busy = false;
    }

    return { L, W, store, part, person, heading, count, pinnedOver, items, problem, summary, query, meaning, found, typed, pin, saveEdit, remove, about, unindexed, form, startAdding, add };
  },
  template: /* html */ `
    <section>
      <aside class="list has-foot">
        <to-settings />
        <h1>{{ L.nav.memory }}</h1>
        <div class="list-rows">
          <button type="button" class="pick" :aria-current="part === 'all' ? 'true' : null" @click="part = 'all'"><span class="mark"><icon name="memory" :size="20" /></span><b class="grow">{{ W.all }}</b><span class="num">{{ count("all") }}</span></button>
          <button type="button" class="pick" :aria-current="part === 'shared' ? 'true' : null" @click="part = 'shared'"><span class="mark"><icon name="people" :size="20" /></span><b class="grow">{{ W.shared }}</b><span class="num">{{ count("shared") }}</span></button>
          <button v-for="p in store.profiles" :key="p.id" type="button" class="pick" :aria-current="part === p.id ? 'true' : null" @click="part = p.id"><face :profile="p" /><b class="grow">{{ p.name }}</b><span class="num">{{ count(p.id) }}</span></button>
        </div>
        <button type="button" class="pick is-last" :title="W.settings" :aria-label="W.settings" :aria-current="part === 'settings' ? 'true' : null" @click="part = 'settings'"><span class="mark"><icon name="settings" :size="20" /></span><b class="grow">{{ W.settings }}</b></button>
      </aside>

      <main class="main">
        <memory-settings v-if="part === 'settings'" />
        <div v-else class="main-in">
          <header class="head">
            <h2>{{ heading }}<span class="sub">{{ summary }}</span></h2>
            <button type="button" class="btn fill" @click="startAdding"><icon name="plus" :size="20" />{{ W.add }}</button>
          </header>
          <p v-if="pinnedOver" class="note">{{ pinnedOver }}</p>
          <div class="find">
            <icon name="search" :size="20" />
            <input v-model="query" type="search" :placeholder="W.search" :aria-label="W.search" autocomplete="off" />
            <select v-model="meaning" :aria-label="L.memory.set.mode"><option :value="true">{{ W.byMeaning }}</option><option :value="false">{{ W.byWords }}</option></select>
          </div>
          <p v-if="found" class="sub find-note" role="status">{{ W.found(items.length, found.meaning) }}</p>

          <div v-if="items && !items.length" class="blank"><icon :name="problem ? 'warn' : 'memory'" :size="44" /><p :role="problem ? 'alert' : null">{{ problem || (query.trim() ? W.notFound : W.empty) }}</p></div>
          <ul v-else-if="items" class="memories">
            <li v-for="m in items" :key="m.id">
              <button type="button" :class="['icon-btn pin', { 'is-on': m.kind === 'core' }]" :aria-pressed="m.kind === 'core'" :title="m.kind === 'core' ? W.unpin : W.pin" :aria-label="m.kind === 'core' ? W.unpin : W.pin" @click="pin(m)"><icon name="pin" :size="20" /></button>
              <form v-if="m.id in typed" class="grow edit" @submit.prevent="saveEdit(m)">
                <textarea v-model="typed[m.id]" class="input" rows="2" :aria-label="L.word.edit" @vue:mounted="$event.el.focus()" @keydown.esc="delete typed[m.id]" @keydown.enter.exact.prevent="saveEdit(m)"></textarea>
                <div><button type="button" class="btn" @click="delete typed[m.id]">{{ L.word.cancel }}</button><button class="btn fill">{{ L.word.save }}</button></div>
              </form>
              <template v-else>
                <div class="grow"><p>{{ m.content }}</p><span class="sub">{{ about(m) }}<template v-if="unindexed(m)">{{ L.sep }}<span :title="W.noIndexWhy">{{ W.noIndex }}</span></template></span></div>
                <div class="tools"><button type="button" class="icon-btn" :title="L.word.edit" :aria-label="L.word.edit" @click="typed[m.id] = m.content"><icon name="edit" :size="19" /></button><button type="button" class="icon-btn" :title="L.word.remove" :aria-label="L.word.remove" @click="remove(m)"><icon name="trash" :size="19" /></button></div>
              </template>
            </li>
          </ul>
        </div>
      </main>

      <pop v-if="form" v-slot="{ close }" :title="W.form.title" :keep="!!form.content.trim()" @close="form = null">
        <form @submit.prevent="add">
          <label><span>{{ W.form.content }}</span><textarea v-model="form.content" class="input" rows="3" autofocus :readonly="form.busy" :placeholder="W.form.hint" @keydown.ctrl.enter="add" @keydown.meta.enter="add"></textarea></label>
          <label><span>{{ W.form.who }}</span><select v-model="form.scope" class="input"><option value="shared">{{ W.form.everyone }}</option><option v-for="p in store.profiles" :key="p.id" :value="p.id">{{ W.form.only(p.name) }}</option></select></label>
          <div class="row"><span class="grow">{{ W.form.always }}<span class="sub">{{ W.form.alwaysWhy }}</span></span><switch-button v-model="form.pinned" :label="W.form.always" /></div>
          <p v-if="form.problem" class="bad" role="alert">{{ form.problem }}</p>
          <footer><button type="button" class="btn" @click="close">{{ L.word.cancel }}</button><button class="btn fill" :disabled="form.busy">{{ W.form.go }}</button></footer>
        </form>
      </pop>
    </section>`,
};
