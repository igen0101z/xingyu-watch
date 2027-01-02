// 設定 → 關於: which versions these are, and whether there are newer ones (C-79)
import { computed, ref } from "../../vendor/vue.js";
import { api, attempt, toast } from "../api.js";
import { Switch } from "../components/Switch.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { clock, dayTitle, now as time } from "../time.js";

const W = L.settings.aboutPage;

export const AboutSettings = {
  components: { SwitchButton: Switch },
  setup() {
    const busy = ref(false);
    const checked = computed(() => (time.value && store.updates.checked_at ? W.at(dayTitle(store.updates.checked_at), clock(store.updates.checked_at)) : W.never)); // `time`: today becomes yesterday while the page is open
    async function check() {
      busy.value = true;
      const now = await attempt(() => api("/api/updates/check", {}));
      busy.value = false;
      if (!now) return;
      if (now.checked_at >= store.updates.checked_at) store.updates = now; // unless a later message was faster
      toast(now.newer ? W.newer(now.latest) : store.watches.some((w) => w.app_is_old) ? W.updateWatch : W.latest); // also for who listens to the page
    }
    const auto = (on) => attempt(async () => { store.config = await api("/api/config", { update_check_enabled: on }); });
    return { L, W, store, busy, checked, check, auto };
  },
  template: /* html */ `
    <div class="main-in">
      <header class="head"><h2>{{ L.settings.about }}</h2></header>
      <div class="stack" style="max-width: 560px">
      <section class="group">
        <h3>{{ W.versions }}</h3>
        <div class="rows">
          <div class="row">
            <icon name="cpu" :size="20" class="sub" />
            <span class="grow">Gateway<span class="sub"><span class="whole">{{ store.updates.version }}</span><template v-if="store.updates.latest">{{ L.sep }}<span :class="['whole', { 'is-new': store.updates.newer }]">{{ store.updates.newer ? W.newer(store.updates.latest) : W.latest }}</span></template></span></span>
            <a v-if="store.updates.newer" class="btn fill" :href="store.updates.url" target="_blank" rel="noopener noreferrer">{{ W.notes }}</a>
          </div>
          <div v-for="w in store.watches" :key="w.id" class="row">
            <icon name="watch" :size="20" class="sub" />
            <span class="grow">{{ W.watchApp }}<span class="sub"><template v-if="w.app_version"><span class="whole">{{ w.app_version }}</span>{{ L.sep }}</template><template v-if="w.app_is_old"><span class="whole is-new">{{ W.updateTo(store.updates.watch_app) }}</span><template v-if="store.watches.length > 1">{{ L.sep }}</template></template><span v-if="!w.app_is_old || store.watches.length > 1" class="whole">{{ w.name }}</span></span></span>
            <a v-if="w.app_is_old" class="btn fill" :href="store.updates.watch_app_url" target="_blank" rel="noopener noreferrer">{{ W.download }}</a>
          </div>
        </div>
      </section>
      <section class="group">
        <h3>{{ W.updates }}</h3>
        <div class="rows">
          <div class="row"><span class="grow">{{ W.auto }}<span class="sub">{{ W.autoWhy }}</span></span><switch-button :model-value="store.config.update_check_enabled !== false" :label="W.auto" @update:model-value="auto" /></div>
          <div class="row"><span class="grow">{{ W.last }}<span class="sub">{{ checked }}</span></span><button type="button" class="btn soft" :disabled="busy" @click="check"><icon name="refresh" :size="18" />{{ busy ? W.checking : W.check }}</button></div>
        </div>
      </section>
      </div>
    </div>`,
};
