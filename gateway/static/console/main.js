// The new console. A page is downloaded the first time it is opened.
import { computed, createApp, defineAsyncComponent, nextTick, ref, watch } from "../vendor/vue.js";
import { api, question, toast, toasts } from "./api.js";
import { Icon } from "./components/Icon.js";
import { MenuBar } from "./components/MenuBar.js";
import { AskBox } from "./components/Pop.js";
import { ToSettings } from "./components/ToSettings.js";
import { Door } from "./components/Door.js";
import { L, lang } from "./lang/index.js";
import { start } from "./link.js";
import { setAccent } from "./look.js";
import { active, onMessage, store } from "./store.js";
import { hereZone } from "./time.js";
import "./talk.js"; // listens from the start, whichever page is open

const Missing = {
  setup: () => ({ L, reload: () => location.reload() }),
  template: /* html */ `<main class="main"><div class="blank"><icon name="warn" :size="44" /><p>{{ L.missing.text }}</p><button type="button" class="btn soft" @click="reload">{{ L.missing.reload }}</button></div></main>`,
};
const page = (file, name) => defineAsyncComponent({ loader: () => import(`./pages/${file}.js`).then((m) => m[name]), errorComponent: Missing });
const PAGES = {
  home: page("home", "HomePage"),
  chat: page("chat", "ChatPage"),
  memory: page("memory", "MemoryPage"),
  tools: page("tools", "ToolsPage"),
  character: page("character", "CharacterPage"),
  settings: page("settings", "SettingsPage"),
};
const FIRST = "chat";

const plain = (text) => { try { return decodeURIComponent(text || ""); } catch (_) { return ""; } }; // an address cut off in the middle must not leave the page blank
const open = () => {
  question.now?.answer(false); // it was about what the page showed before
  const [id, part, item] = location.hash.slice(1).split("/");
  store.page = PAGES[id] || id === "rig" ? id : FIRST;
  store.part = plain(part);
  store.item = plain(item);
};
addEventListener("hashchange", open);
open();

// A page that is not shown is taken out of the document, and then the browser forgets how far it was scrolled
const places = new Map(), scrolled = () => [...document.querySelectorAll(".page .main, .page .list, .page .list-rows")];
watch(() => (store.page === "settings" ? `settings/${store.part}` : store.page), (now, before) => {
  places.set(before, scrolled().map((el) => [el.scrollLeft, el.scrollTop]));
  nextTick(() => scrolled().forEach((el, i) => el.scrollTo(...(places.get(now)?.[i] || [0, 0]))));
});

// Somebody who has just installed this has nobody to talk to yet, and begins with the home page
let begun = !!location.hash.slice(1);
onMessage("welcome", () => { if (!begun && (store.firstTime || !store.profiles.length) && !location.hash.slice(1)) location.replace("#home"); begun = true; });

// Whoever opens this first decides the language and the time zone of everybody, until they are changed in the settings.
// Two can open it at once: then the Gateway keeps what arrives first, and the other page is drawn again in that language.
let undecided = !document.documentElement.dataset.lang;
onMessage("welcome", async () => {
  if (!store.config.ui_language || !store.config.timezone) {
    try { store.config = await api("/api/config/first-visit", { ui_language: lang, timezone: hereZone }); } catch (_) { return; }
  }
  if (undecided && store.config.ui_language !== lang) location.reload();
  undecided = false;
});

watch(() => active.value?.theme_color, setAccent);
onMessage("memory_updated", (msg) => { if (msg.added?.[0]?.source === "auto" && !Object.keys(store.organizing).length) toast(L.memory.autoAdded(msg.added.length)); });
watch(() => store.page, (id) => { document.title = `${L.nav[id] || L.home.title}${L.sep}${L.app}`; }, { immediate: true });

const App = {
  components: { AskBox, Door, MenuBar, RigPage: page("rig", "RigPage"), ToSettings },
  setup() {
    // The studio is a frame, and a frame starts over when it is taken out of the page. So it is hidden instead.
    const studio = ref(false);
    watch(() => store.page, (id) => { studio.value ||= id === "rig"; }, { immediate: true });
    const closeWarnings = () => { store.storageWarnings = []; };
    const warning = (w) => w.message || L.storage.line(w.label || w.filename || L.storage.label, Number(w.restored_rows) || 0, w.backup_path || w.backup_filename || "");
    return { L, store, studio, toasts, warning, closeWarnings, current: computed(() => PAGES[store.page]), outside: computed(() => ["login", "setup"].includes(store.link)) };
  },
  template: /* html */ `
    <div :class="['shell', 'on-' + store.page]">
      <door v-if="outside" />
      <template v-else>
        <menu-bar />
        <div class="stage">
          <p v-if="store.link === 'lost'" class="bar" role="status">{{ L.link.lost }}</p>
          <p v-if="store.firstTime && !['home', 'chat'].includes(store.page)" class="bar"><span class="grow">{{ L.home.comeBack }}</span><a class="btn" href="#home">{{ L.home.back }}</a></p>
          <div v-if="store.storageWarnings.length" class="bar is-warn" role="alert">
            <icon name="warn" /><div class="grow"><p v-for="(w, i) in store.storageWarnings" :key="i">{{ warning(w) }}</p></div>
            <button type="button" class="icon-btn" :aria-label="L.word.close" @click="closeWarnings"><icon name="close" /></button>
          </div>
          <keep-alive><component v-if="current" :is="current" :key="store.page" class="page" /></keep-alive>
          <div v-if="studio" v-show="store.page === 'rig'" class="studio"><to-settings /><rig-page /></div>
        </div>
      </template>
      <transition-group tag="div" name="toast" class="toasts" role="status" aria-live="polite"><p v-for="t in toasts" :key="t.id" :class="{ bad: t.bad }">{{ t.text }}</p></transition-group>
      <ask-box />
    </div>`,
};

// Names of models are long and differ only at the end, so what does not fit is cut at the start. For that the field runs from right to
// left, and then the browser shows a sign or a number at either end of a name at the other end: "/models/x", "01-ai/x". Those are cut at the end.
const modelName = (el) => { el.toggleAttribute("data-cut-start", /^\p{L}(.*[\p{L}\p{N}])?$/u.test(el.value || el.placeholder)); };

createApp(App).component("Icon", Icon).directive("model-name", modelName).mount("#app");
start();
