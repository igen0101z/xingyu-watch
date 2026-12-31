// What the character on this page remembers, and when the conversation was last gone through for it. Used beside the
// conversation and, on small screens, in its menu. Whoever uses it asks first if she keeps memories here at all.
import { computed, ref, watch } from "../../vendor/vue.js";
import { api, attempt, toast } from "../api.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { ago } from "../time.js";

const W = L.chat, M = L.memory;

// Meta Muse remembers by itself and never sees the memories kept here
export const keepsMemories = (profile) => store.config.memory_enabled !== false && profile.engine !== "muse_bridge";

export const Remembered = {
  props: { profile: { type: Object, required: true } },
  setup(props) {
    const top = ref([]);
    const count = computed(() => { const n = store.memoryStats?.by_scope || {}; return (n.shared || 0) + (n[props.profile.id] || 0); });
    let asked = 0;
    watch(() => [props.profile.id, store.memoryStats], async () => {
      const mine = ++asked;
      const ask = (scope) => api(`/api/memories?limit=3&scope=${encodeURIComponent(scope)}`).then((d) => d.memories || [], () => []);
      const found = (await Promise.all([ask("shared"), ask(props.profile.id)])).flat();
      if (mine !== asked) return; // another character was chosen in the meantime
      const weight = (m) => (m.kind === "core" ? 10 : 0) + (m.importance || 0);
      top.value = found.sort((a, b) => weight(b) - weight(a) || b.updated_at - a.updated_at).slice(0, 3);
    }, { immediate: true });

    // The last time that worked, or that the newest one did not
    const last = computed(() => {
      const run = store.memoryStats?.runs?.[props.profile.id];
      if (store.organizing[props.profile.id]) return { text: M.extracting };
      if (run && run.failed_at > run.done_at) return { text: M.runFailed, why: run.error };
      if (run?.done_at) return { text: M.runDone(ago(run.done_at)) };
      return { text: store.config.memory_auto_extract === false ? M.runOff : M.runNever };
    });
    async function extract() {
      const { id, name } = props.profile;
      if (store.organizing[id]) return;
      const mine = store.organizing[id] = performance.now();
      await attempt(async () => {
        const data = await api("/api/memories/extract-now", { profile_id: id });
        if (data.cleared) return; // the conversation was cleared meanwhile, and that has been said
        if (data.stats) store.memoryStats = data.stats;
        const whose = (text) => (id === store.activeId ? text : M.about(name, text)); // another character may have been chosen in the meantime
        if (data.ok === false || data.skipped) throw new Error(whose(data.error || data.reason));
        const added = (data.added || []).length, merged = (data.merged || []).length;
        toast(whose(added || merged ? M.extracted(added, merged) : data.reason || M.nothingNew));
      });
      if (store.organizing[id] === mine) delete store.organizing[id];
    }
    return { W, M, store, top, count, last, extract };
  },
  template: /* html */ `
    <section class="remembered">
      <header><h3>{{ W.remembers }}</h3><a v-if="count" href="#memory">{{ W.allMemories(count) }}</a></header>
      <ul v-if="top.length"><li v-for="m in top" :key="m.id">{{ m.content }}</li></ul>
      <p v-else class="sub">{{ W.remembersNothing }}</p>
      <footer><span :class="last.why === undefined ? 'sub' : 'low'" role="status">{{ last.text }}<span v-if="last.why" class="sub">{{ last.why }}</span></span><button type="button" :disabled="store.organizing[profile.id]" @click="extract">{{ M.extract }}</button></footer>
    </section>`,
};
