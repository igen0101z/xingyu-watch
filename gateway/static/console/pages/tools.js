// 工具: outside services (MCP servers) the characters may use, and which tools of each are allowed
import { computed, onActivated, reactive, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { Face } from "../components/Face.js";
import { Switch } from "../components/Switch.js";
import { ToSettings } from "../components/ToSettings.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { ToolForm } from "./toolForm.js";

const W = L.tools;
const NOBODY = "__none__"; // allowed_profiles: [] = everyone, also characters added later; ["__none__"] = nobody

export const ToolsPage = {
  components: { Face, SwitchButton: Switch, ToolForm, ToSettings },
  setup() {
    const chosen = ref(""), editing = ref(null), output = reactive({}), busy = reactive({});
    const srv = computed(() => store.mcpServers.find((s) => s.id === chosen.value) || store.mcpServers[0]);
    const url = (s, tail = "") => `/api/mcp/servers/${encodeURIComponent(s.id)}${tail}`;
    const take = (data) => { if (data.servers) store.mcpServers = data.servers; return data; };
    onActivated(() => api("/api/mcp/servers").then(take).catch(() => {}));
    watch(srv, (now, before) => { if (now && !before) chosen.value = now.id; }, { immediate: true });

    let line = Promise.resolve(); // one after another: who may use it is made from what the one before has left
    const change = (s, patch) => (line = line.then(() => attempt(async () => {
      const now = store.mcpServers.find((x) => x.id === s.id);
      if (!now) return;
      take(await api(url(s), typeof patch === "function" ? patch(now) : patch, "PATCH"));
      toast(W.saved);
    })));
    async function reload(s) {
      busy[s.id] = true;
      await attempt(async () => {
        const data = take(await api(url(s, "/discover"), {}));
        if (!data.ok) throw new Error(data.error || L.noAnswer);
        toast(W.reloaded(data.tools_count || 0));
      });
      busy[s.id] = false;
    }
    const remove = async (s) => (await ask({ title: W.removeAsk(s.name), text: W.removeText, yes: W.remove }))
      && attempt(async () => { take(await api(url(s), undefined, "DELETE")); delete output[s.id]; chosen.value = store.mcpServers[0]?.id || ""; toast(W.removed(s.name)); });
    const readOnly = (s) => attempt(async () => { take(await api(url(s, "/readonly"), {})); toast(W.saved); });
    const allOff = (s) => change(s, { tool_states: Object.fromEntries(s.tools.map((t) => [t.name, false])) });
    async function tryTool(s, t) {
      busy[t.name] = true;
      output[s.id] = null;
      try {
        const data = await api(url(s, "/test-tool"), { tool_name: t.name, arguments: {} });
        if (!data.ok) throw new Error(data.error || W.noOutput);
        output[s.id] = { title: W.tried(t.name, Math.round(data.latency_ms || 0)), text: data.output || W.noOutput };
      } catch (err) { output[s.id] = { title: t.name, text: W.toolFailed(err.message), bad: true }; }
      busy[t.name] = false;
    }

    // ---- which characters may use it ----
    // Meta Muse brings its own tools and never gets these, so its characters are not listed. Their permission is kept
    // for the day they change to another model.
    const users = computed(() => store.profiles.filter((p) => p.engine !== "muse_bridge"));
    const others = computed(() => store.profiles.filter((p) => p.engine === "muse_bridge").map((p) => p.name).join(L.and));
    const everyone = (s) => !(s.allowed_profiles || []).length;
    const allowed = (s, p) => everyone(s) || s.allowed_profiles.includes(p.id);
    const who = computed(() => (!srv.value || !users.value.length ? "" : everyone(srv.value) ? W.whoAll : users.value.some((p) => allowed(srv.value, p)) ? "" : W.whoNone));
    function flip(s, p) {
      const wanted = !allowed(s, p); // as it was on the screen
      change(s, (now) => {
        const isOn = (x) => (x.id === p.id ? wanted : allowed(now, x));
        return { allowed_profiles: users.value.every(isOn) ? [] : users.value.some(isOn) ? store.profiles.filter(isOn).map((x) => x.id) : [NOBODY] };
      });
    }

    const status = (s) => (!s.enabled ? W.off : s.tools?.length ? W.count(s.enabled_tools_count || 0, s.tools.length) : W.never);
    const where = (s) => (s.transport === "http" ? s.url || W.noUrl : [s.command, ...(s.args || [])].filter(Boolean).join(" "));
    const mark = (s) => { const all = `${s.name} ${where(s)}`; return /calendar|ical/i.test(all) ? "calendar" : /home/i.test(all) ? "home" : s.transport === "http" ? "globe" : "terminal"; };
    const done = (saved, isNew) => { editing.value = null; take(saved); if (isNew) { chosen.value = saved.server.id; toast(W.form.added(saved.server.name)); reload(saved.server); } else toast(W.saved); };
    return { L, W, store, chosen, srv, editing, output, busy, change, reload, remove, readOnly, allOff, tryTool, users, others, everyone, allowed, who, flip, status, where, mark, done };
  },
  template: /* html */ `
    <section>
      <aside class="list">
        <to-settings />
        <h1>{{ L.nav.tools }}</h1>
        <div class="list-rows">
          <button v-for="s in store.mcpServers" :key="s.id" type="button" class="pick" :aria-current="srv?.id === s.id ? 'true' : null" @click="chosen = s.id">
            <span class="mark"><icon :name="mark(s)" :size="20" /></span><span class="grow"><b>{{ s.name || s.id }}</b><span class="sub">{{ status(s) }}</span></span>
          </button>
          <button type="button" class="pick" @click="editing = {}"><span class="mark"><icon name="plus" :size="20" /></span><b class="grow">{{ W.add }}</b></button>
        </div>
      </aside>

      <main class="main">
        <div v-if="!srv" class="blank"><icon name="tools" :size="44" /><h3>{{ W.emptyTitle }}</h3><p>{{ W.emptyText }}</p><button type="button" class="btn fill" @click="editing = {}"><icon name="plus" :size="20" />{{ W.add }}</button></div>
        <div v-else :key="srv.id" class="main-in">
          <header class="head">
            <h2>{{ srv.name || srv.id }}<span class="sub">{{ where(srv) }}</span></h2>
            <button type="button" class="btn danger" @click="remove(srv)">{{ W.remove }}</button>
            <button type="button" class="btn" @click="editing = srv">{{ L.word.edit }}</button>
            <button type="button" class="btn soft" :disabled="busy[srv.id]" @click="reload(srv)"><icon name="refresh" :size="20" />{{ busy[srv.id] ? W.reloading : W.reload }}</button>
          </header>
          <p v-if="srv.last_error" class="note bad" role="alert">{{ W.lastError(srv.last_error) }}</p>

          <div class="stack">
            <section class="group">
              <div class="rows">
                <div class="row"><span class="grow">{{ W.use }}<span v-if="srv.enabled && srv.enabled_est_tokens" class="sub">{{ W.cost(srv.enabled_est_tokens) }}</span></span><switch-button :model-value="!!srv.enabled" :label="W.use" @update:model-value="change(srv, { enabled: $event })" /></div>
              </div>
            </section>

            <section class="group">
              <h3>{{ W.who }}</h3>
              <div class="rows"><div class="row faces">
                <button v-for="p in users" :key="p.id" type="button" :class="['person', { 'is-on': allowed(srv, p) }]" :aria-pressed="allowed(srv, p)" @click="flip(srv, p)"><face :profile="p" :size="48" /><span>{{ p.name }}</span></button>
                <button v-if="!everyone(srv)" type="button" class="btn" @click="change(srv, { allowed_profiles: [] })">{{ W.everyone }}</button>
              </div></div>
              <p v-if="who" class="sub">{{ who }}</p>
              <p v-if="others" class="sub">{{ W.whoMuse(others) }}</p>
            </section>

            <section class="group">
              <div class="group-head"><h3>{{ W.list }}</h3>
                <template v-if="srv.tools?.length"><button type="button" class="btn" @click="readOnly(srv)">{{ W.readOnlyAll }}</button><button type="button" class="btn" @click="allOff(srv)">{{ W.allOff }}</button></template></div>
              <div v-if="!srv.tools?.length" class="rows"><p class="row sub">{{ W.unread }}</p></div>
              <div v-else class="rows">
                <div v-for="t in srv.tools" :key="t.name" class="row tool">
                  <div class="grow"><b>{{ t.name }}</b><span :class="['kind', { 'is-warn': !t.read_only }]">{{ t.read_only ? W.readOnly : W.writes }}</span><span v-if="t.description" class="sub clamp" :title="t.description">{{ t.description }}</span></div>
                  <button v-if="t.read_only" type="button" class="btn" :disabled="busy[t.name]" @click="tryTool(srv, t)">{{ busy[t.name] ? W.trying : W.tryIt }}</button>
                  <switch-button :model-value="!!t.enabled" :label="t.name" @update:model-value="change(srv, { tool_states: { [t.name]: $event } })" />
                </div>
              </div>
              <p class="sub">{{ W.listWhy }}</p>
            </section>

            <section v-if="output[srv.id]" class="group" role="status"><h3>{{ output[srv.id].title }}</h3><pre :class="['output', { bad: output[srv.id].bad }]">{{ output[srv.id].text }}</pre></section>
          </div>
        </div>
      </main>
      <tool-form v-if="editing" :server="editing" @saved="done" @close="editing = null" />
    </section>`,
};
