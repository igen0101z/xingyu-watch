// 設定. 外觀 is here; the other parts have files of their own.
// On phones the list has the page for itself, and leads to everything that the menu there has no room for.
import { computed, ref, watch } from "../../vendor/vue.js";
import { L, LANGUAGES, lang } from "../lang/index.js";
import { Switch } from "../components/Switch.js";
import { ToSettings } from "../components/ToSettings.js";
import { moving, setTheme, theme } from "../look.js";
import { store, watchNow } from "../store.js";
import { LanguageSettings } from "./languageSettings.js";
import { ModelsPart } from "./models.js";
import { NetworkSettings } from "./networkSettings.js";
import { VoiceSettings } from "./voiceSettings.js";
import { VoicesPart } from "./voices.js";

const PARTS = [["model", "chat"], ["voice", "play"], ["voices", "people"], ["network", "watch"], ["language", "globe"], ["look", "sun"]];
const PAGES = ["character", "memory", "tools", "rig"]; // the entries of the menu that phones have here
const THEMES = [["dark", "moon"], ["light", "sun"], ["auto", "auto"]];
const SUB_PAGES = new Set(["model", "voices"]);

export const SettingsPage = {
  components: { LanguageSettings, ModelsPart, NetworkSettings, SwitchButton: Switch, ToSettings, VoiceSettings, VoicesPart },
  setup() {
    const part = ref("look"), menu = ref(false); // menu: no part was asked for
    let lastMainPart = "look";
    watch(
      [() => store.page, () => store.part],
      ([pageId, partId]) => {
        if (pageId !== "settings") return;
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
      voices: L.shared.count(store.voices.length),
      voice: L.settings.voicePage.states[voiceNow.value],
      network: L.watch[watchNow.value],
      language: LANGUAGES[lang],
      look: L.settings.lookNow[theme.value],
    }));
    return { L, PAGES, PARTS, THEMES, SUB_PAGES, part, menu, now, theme, setTheme, moving };
  },
  template: /* html */ `
    <models-part v-if="part === 'model'" />
    <voices-part v-else-if="part === 'voices'" />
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
            <icon name="next" :size="18" :class="['next', { 'on-phone': !SUB_PAGES.has(id) }]" />
          </a>
        </div>
      </aside>
      <main class="main">
        <voice-settings v-if="part === 'voice'" />
        <network-settings v-else-if="part === 'network'" />
        <language-settings v-else-if="part === 'language'" />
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
