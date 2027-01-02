// The menu: icons on the left with the watch's readings below, or three at the bottom on phones (the rest is in the settings).
// Without a watch there is nothing to read, so the corner leads to the page about connecting one.
import { computed, onBeforeUnmount, onMounted, ref, watch } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { store, toUpdate, watchNow } from "../store.js";

const TABS = ["home", "chat", "settings"];
const RING = 2 * Math.PI * 6; // the watch's rim shows how full its battery is

export const MenuBar = {
  setup() {
    // The icon at the top leads home. Without a mouse the first tap slides the words out, and the second one goes there.
    const open = ref(false), rail = ref(null);
    let finger = false;
    const press = (e) => { finger = e.pointerType !== "mouse"; };
    const tap = (e) => { if (finger && !open.value) { e.preventDefault(); open.value = true; } else open.value = finger = false; };
    const outside = (e) => { if (open.value && !rail.value.contains(e.target)) open.value = false; };
    onMounted(() => addEventListener("pointerdown", outside));
    onBeforeUnmount(() => removeEventListener("pointerdown", outside));
    watch(() => store.page, () => { open.value = false; });

    const t = computed(() => store.telemetry || {});
    const show = (value, tail = "") => (value === null || value === undefined ? "–" : `${value.toLocaleString("en-US")}${tail}`);
    const beat = computed(() => (t.value.heart_rate ? { animationDuration: `${(60 / t.value.heart_rate).toFixed(2)}s` } : {}));
    const ring = computed(() => `${((t.value.battery || 0) / 100) * RING} ${RING}`);
    const alive = computed(() => store.watchOn || !!t.value.has_data);
    const tab = computed(() => (TABS.includes(store.page) ? store.page : "settings"));
    return { L, TABS, store, toUpdate, tab, items: Object.keys(L.nav), open, rail, press, tap, t, show, beat, ring, alive, watchNow };
  },
  template: /* html */ `
    <nav class="rail" :aria-label="L.menu">
      <div ref="rail" :class="['rail-in', { 'is-open': open }]">
        <div class="rail-col">
          <a class="rail-top" href="#home" :aria-label="L.home.title" :title="L.home.title" :aria-current="store.page === 'home' ? 'page' : null" @pointerdown="press" @click="tap"><span><img src="/static/icon-192.png" alt="" /></span><strong>{{ L.app }}<small>{{ L.home.title }}</small></strong></a>
          <a v-for="id in items" :key="id" class="rail-item" :href="'#' + id" :aria-current="store.page === id ? 'page' : null"><span><icon :name="id" /><i v-if="id === 'settings' && toUpdate" class="new-dot" role="img" :aria-label="L.settings.aboutPage.waiting"></i></span>{{ L.nav[id] }}</a>
          <dl v-if="alive" class="rail-watch" :aria-label="L.watch.title" :title="L.watch[watchNow]">
            <div><dt>{{ L.watch.heart }}</dt><dd><span :class="['heart', { 'is-beating': t.heart_rate }]" :style="beat"><icon name="heart" :size="21" /></span>{{ show(t.heart_rate) }}</dd></div>
            <div><dt>{{ L.watch.steps }}</dt><dd><span class="steps"><icon name="steps" :size="21" /></span>{{ show(t.steps) }}</dd></div>
            <div><dt>{{ L.watch.battery }}</dt><dd><span class="battery">
              <svg class="icon watch-face" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true">
                <path d="M9 6.4l.7-3.400h4.600l.7 3.400M9 17.600l.7 3.400h4.600l.7-3.400" stroke="var(--dim)" /><circle cx="12" cy="12" r="6" stroke="var(--dim)" />
                <circle v-if="t.battery" cx="12" cy="12" r="6" :stroke-dasharray="ring" transform="rotate(-90 12 12)" />
              </svg></span>{{ show(t.battery, "%") }}</dd></div>
          </dl>
          <div v-else-if="store.telemetry" class="rail-watch"><a class="rail-item" href="#settings/network"><span><icon name="watch" /></span>{{ watchNow === 'away' ? L.watch.away : L.watch.connect }}</a></div>
        </div>
      </div>
    </nav>
    <nav class="tabs" :aria-label="L.menu">
      <a v-for="id in TABS" :key="id" :href="'#' + id" :aria-current="tab === id ? 'page' : null"><span><icon :name="id" /><i v-if="id === 'settings' && toUpdate" class="new-dot" role="img" :aria-label="L.settings.aboutPage.waiting"></i></span>{{ L.nav[id] || L.home.title }}</a>
    </nav>`,
};
