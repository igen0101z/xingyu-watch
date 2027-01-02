// 設定. 外觀 is here; the other parts have files of their own.
// On phones the list has the page for itself, and leads to everything that the menu there has no room for.
import { computed, ref, watch } from "../../vendor/vue.js";
import { ask } from "../api.js";
import { L, LANGUAGES, lang } from "../lang/index.js";
import { Switch } from "../components/Switch.js";
import { ToSettings } from "../components/ToSettings.js";
import { moving, setTheme, theme } from "../look.js";
import { searchService } from "../services.js";
import { store, toUpdate, watchNow } from "../store.js";
import { AboutSettings } from "./aboutSettings.js";
import { LanguageSettings } from "./languageSettings.js";
import { ModelsPart } from "./models.js";
import { NetworkSettings } from "./networkSettings.js";
import { SearchSettings } from "./searchSettings.js";
import { VoiceSettings } from "./voiceSettings.js";
import { VoicesPart } from "./voices.js";

const PARTS = [["model", "chat"], ["search", "search"], ["voice", "play"], ["voices", "people"], ["network", "watch"], ["language", "globe"], ["look", "sun"], ["about", "info"]];
const PAGES = ["character", "memory", "tools", "rig"]; // the entries of the menu that phones have here
const THEMES = [["dark", "moon"], ["light", "sun"], ["auto", "auto"]];
const SUB_PAGES = new Set(["model", "voices"]);
const entry = () => window.navigation?.currentEntry?.key; // of the history. Its number would not do: the oldest ones go after a while. Older browsers do not tell

export const SettingsPage = {
  components: { AboutSettings, LanguageSettings, ModelsPart, NetworkSettings, SearchSettings, SwitchButton: Switch, ToSettings, VoiceSettings, VoicesPart },
  setup() {
    const part = ref("look"), menu = ref(false); // menu: no part was asked for
    const open = ref(null); // the part with a dialog for a new model or voice. It goes with the part, and what was typed in it too
    let lastMainPart = "look", address = "", place; // place: of that address, as long as no other page was open since
    watch(
      [() => store.page, () => store.part, () => store.item],
      async ([pageId, partId]) => {
        if (pageId !== "settings") { place = undefined; return; }
        const to = location.hash;
        if (partId !== part.value && open.value?.$refs.add?.typed && !(await ask({ title: L.shared.unsaved, text: L.rig.unsavedWhy, yes: L.word.discard }))) {
          if (location.hash !== to) return; // another page was opened instead of an answer
          // Never as a new entry: going back would lead to the refused page, and ask again. Without the way back, the address takes its place.
          if (place !== entry() && navigation.entries().some((e) => e.key === place)) navigation.traverseTo(place);
          else location.replace(address);
          return;
        }
        address = to;
        place = entry();
        menu.value = !partId;
        if (PARTS.some(([known]) => known === partId)) {
          part.value = partId;
          if (!SUB_PAGES.has(partId)) lastMainPart = partId;
        } else if (!partId && SUB_PAGES.has(part.value)) {
          part.value = lastMainPart;
        }
      },
      { immediate: true },
    );

    // what is going on now, below the name of an entry (beside it on phones)
    const voiceNow = computed(() => ["offline", "backup", "main", "none"].find((state) => state === store.voice.asr || state === store.voice.tts)); // the worse of the two
    const now = computed(() => ({
      character: L.shared.count(store.profiles.length),
      memory: store.memoryStats && L.settings.memories(store.memoryStats.total),
      tools: L.shared.count(store.mcpServers.length),
      rig: L.settings.drawings(Object.keys(store.rigs).length),
      model: L.shared.count(store.models.length),
      search: searchService().id === "none" ? L.settings.voicePage.states.none : L.settings.searchPage.services[searchService().id][0],
      voices: L.shared.count(store.voices.length),
      voice: L.settings.voicePage.states[voiceNow.value],
      network: L.watch[watchNow.value],
      language: LANGUAGES[lang],
      look: L.settings.lookNow[theme.value],
      about: store.updates.newer ? L.settings.aboutPage.newer(store.updates.latest) : toUpdate.value ? L.settings.aboutPage.updateWatch : store.updates.version,
    }));
    return { L, open, toUpdate, PAGES, PARTS, THEMES, SUB_PAGES, part, menu, now, theme, setTheme, moving };
  },
  template: /* html */ `
    <models-part v-if="part === 'model'" ref="open" />
    <voices-part v-else-if="part === 'voices'" ref="open" />
    <section v-else :class="['settings', { 'is-menu': menu }]">
      <aside class="list">
        <to-settings />
        <h1>{{ L.nav.settings }}</h1>
        <div class="list-rows on-phone">
          <a v-for="id in PAGES" :key="id" class="pick" :href="'#' + id">
            <span class="mark"><icon :name="id" :size="20" /></span>
            <span class="grow"><b>{{ id === 'rig' ? L.settings.rig : L.nav[id] }}</b><span v-if="now[id]" class="sub">{{ now[id] }}</span></span>
            <icon name="next" :size="18" class="next" />
          </a>
        </div>
        <div class="list-rows">
          <a v-for="[id, mark] in PARTS" :key="id" class="pick" :href="'#settings/' + id" :aria-current="part === id ? 'true' : null">
            <span class="mark"><icon :name="mark" :size="20" /></span>
            <span class="grow"><b>{{ L.settings[id] }}</b><span v-if="now[id]" class="sub">{{ now[id] }}</span></span>
            <i v-if="id === 'about' && toUpdate" class="dot is-new"></i>
            <icon name="next" :size="18" :class="['next', { 'on-phone': !SUB_PAGES.has(id) }]" />
          </a>
        </div>
      </aside>
      <main class="main">
        <voice-settings v-if="part === 'voice'" />
        <search-settings v-else-if="part === 'search'" />
        <network-settings v-else-if="part === 'network'" />
        <language-settings v-else-if="part === 'language'" />
        <about-settings v-else-if="part === 'about'" />
        <div v-else class="main-in">
          <header class="head"><h2>{{ L.settings.look }}</h2></header>
          <section class="group" role="radiogroup" :aria-label="L.settings.theme" style="max-width: 560px">
            <h3>{{ L.settings.theme }}</h3>
            <div class="rows">
              <button v-for="[id, mark] in THEMES" :key="id" type="button" class="row choice" role="radio" :aria-checked="theme === id" @click="setTheme(id)">
                <icon :name="mark" /><span class="grow">{{ L.settings.lookNow[id] }}<span v-if="L.settings.themeNote[id]" class="sub">{{ L.settings.themeNote[id] }}</span></span><icon v-if="theme === id" name="check" class="good" />
              </button>
            </div>
          </section>
          <section class="group" style="max-width: 560px; margin-top: 26px">
            <h3>{{ L.settings.portraits }}</h3>
            <div class="rows"><div class="row"><span class="grow">{{ L.settings.moving }}<span class="sub">{{ L.settings.movingWhy }}</span></span><switch-button v-model="moving" :label="L.settings.moving" /></div></div>
            <p class="sub">{{ L.settings.themeWhy }}</p>
          </section>
        </div>
      </main>
    </section>`,
};
