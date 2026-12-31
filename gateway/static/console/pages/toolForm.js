// Dialog to add or change a tool source (MCP server)
import { computed, reactive, ref } from "../../vendor/vue.js";
import { api } from "../api.js";
import { Pop } from "../components/Pop.js";
import { L } from "../lang/index.js";

const W = L.tools.form;
const LINK = ["transport", "url", "headers", "command", "args", "env"]; // belong together: a key goes with its address
const BLANK = { name: "", badge: "🧩", transport: "stdio", url: "", headers: "", command: "", args: "", env: "" };
const PRESETS = {
  gcal_oauth: { badge: "📅", command: "npx", args: "-y\n@cocal/google-calendar-mcp", env: "GOOGLE_OAUTH_CREDENTIALS=/opt/watchbot/gateway/data/gcp-oauth.keys.json" },
  gcal_ical: { badge: "📆", command: "python", args: "-m\napp.mcp_ical_server", env: "ICAL_URLS=" },
  http_ha: { badge: "🏠", transport: "http", url: "http://192.168.1.30:8123/mcp_server/sse", headers: "Authorization: Bearer " },
  custom_stdio: {},
};
const toText = (obj, sep) => Object.entries(obj || {}).map(([k, v]) => `${k}${sep}${v}`).join("\n");
const lines = (text) => text.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
const toObject = (text, sep) => Object.fromEntries(lines(text).filter((l) => !l.startsWith("#") && l.indexOf(sep) > 0).map((l) => [l.slice(0, l.indexOf(sep)).trim(), l.slice(l.indexOf(sep) + 1).trim()]));

export const ToolForm = {
  components: { Pop },
  props: { server: { type: Object, required: true } }, // {} = a new one
  emits: ["saved", "close"],
  setup({ server: s }, { emit }) {
    const isNew = !s.id, preset = ref(""), problem = ref(""), busy = ref(false);
    const f = reactive(isNew ? { ...BLANK } : { ...BLANK, name: s.name, badge: s.badge || BLANK.badge, transport: s.transport, url: s.url || "", headers: toText(s.headers, ": "), command: s.command || "", args: (s.args || []).join("\n"), env: toText(s.env, "=") });
    const now = () => JSON.stringify(f);
    let untouched = now();
    const usePreset = (id) => { preset.value = id; problem.value = ""; Object.assign(f, BLANK, PRESETS[id], { name: L.tools.presets[id][2] }); untouched = now(); };
    if (isNew) usePreset("gcal_ical");
    const typed = computed(() => now() !== untouched);

    const bodyOf = () => ({ name: f.name.trim(), badge: f.badge.trim() || BLANK.badge, transport: f.transport, url: f.url.trim(), headers: toObject(f.headers, ":"), command: f.command.trim(), args: lines(f.args), env: toObject(f.env, "=") });
    const before = bodyOf();
    // Only what was changed here: the rest may have been changed in another window meanwhile
    function changesIn(body) {
      const other = (k) => JSON.stringify(body[k]) !== JSON.stringify(before[k]), link = LINK.some(other);
      return Object.fromEntries(Object.entries(body).filter(([k]) => (LINK.includes(k) ? link : other(k))));
    }
    async function save() {
      const body = bodyOf();
      problem.value = !body.name ? W.needName : body.transport === "http" && !body.url ? W.needUrl : body.transport === "stdio" && !body.command ? W.needCommand : "";
      if (problem.value) return;
      busy.value = true;
      try {
        emit("saved", await api(isNew ? "/api/mcp/servers" : `/api/mcp/servers/${encodeURIComponent(s.id)}`, isNew ? body : changesIn(body), isNew ? "POST" : "PATCH"), isNew);
      } catch (err) { problem.value = L.failed(err.message); }
      busy.value = false;
    }
    return { L, W, presets: L.tools.presets, isNew, preset, problem, busy, f, typed, usePreset, save };
  },
  template: /* html */ `
    <pop v-slot="{ close }" :title="isNew ? W.add : W.edit(server.name)" :keep="typed" @close="$emit('close')">
      <form @submit.prevent="save">
        <div v-if="isNew"><span class="label">{{ W.start }}</span>
          <div class="chips"><button v-for="([name], id) in presets" :key="id" type="button" class="chip" :aria-pressed="preset === id" @click="usePreset(id)">{{ name }}</button></div>
          <p class="sub tip">{{ presets[preset]?.[1] }}</p></div>
        <p v-else class="sub">{{ W.kept }}</p>
        <label><span>{{ W.name }}</span><input v-model="f.name" class="input" maxlength="32" :placeholder="W.nameHint" /></label>
        <label><span>{{ W.how }}</span><select v-model="f.transport" class="input"><option v-for="(name, id) in W.ways" :key="id" :value="id">{{ name }}</option></select></label>
        <template v-if="f.transport === 'http'">
          <label><span>{{ W.url }}</span><input v-model="f.url" class="input" inputmode="url" /></label>
          <label><span>{{ W.headers }}</span><textarea v-model="f.headers" class="input code" rows="2"></textarea></label>
        </template>
        <template v-else>
          <label><span>{{ W.command }}</span><input v-model="f.command" class="input code" /></label>
          <label><span>{{ W.args }}</span><textarea v-model="f.args" class="input code" rows="2"></textarea></label>
          <label><span>{{ W.env }}</span><textarea v-model="f.env" class="input code" rows="2"></textarea></label>
        </template>
        <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
        <footer><button type="button" class="btn" @click="close">{{ L.word.cancel }}</button><button class="btn fill" :disabled="busy">{{ isNew ? W.go : L.word.save }}</button></footer>
      </form>
    </pop>`,
};
