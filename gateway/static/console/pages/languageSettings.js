// 設定 → 語言與地區: the language of the console and of the subtitles, what every character speaks (C-33), and the time zone (C-36)
import { computed } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { Face } from "../components/Face.js";
import { anyDraft, reloadAnyway } from "../draft.js";
import { L, LANGUAGES, lang } from "../lang/index.js";
import { borrowsVoice, store } from "../store.js";
import { hereZone, timeIn } from "../time.js";

const W = L.settings.languagePage;

const city = (zone) => zone.split("/").pop().replaceAll("_", " ");
const offset = (timeZone) => new Intl.DateTimeFormat("en", { timeZone, timeZoneName: "shortOffset" }).formatToParts().find((p) => p.type === "timeZoneName").value.replace("GMT", "UTC");
const named = (zone) => [zone, W.zoneName(city(zone), offset(zone))];
// All that the browser knows, by part of the world, with that of this browser on top
function zones(now) {
  const parts = {};
  for (const zone of new Set([...(Intl.supportedValuesOf?.("timeZone") || []), now])) if (zone) (parts[zone.split("/")[0]] ||= []).push(named(zone));
  return [[W.zoneHere, [named(hereZone)]], ...Object.entries(parts).map(([part, list]) => [W.zoneParts[part] || part, list])];
}

export const LanguageSettings = {
  components: { Face },
  setup() {
    // A select shows the old choice until the new one is really in use: it can also be refused
    const picked = ({ target }, now) => { const id = target.value; target.value = now; return id === now ? "" : id; };

    async function change(event) {
      const id = picked(event, lang);
      if (!id || (anyDraft() && !(await ask({ title: L.shared.unsaved, text: W.reloads, yes: W.goOn })))) return;
      if (await attempt(() => api("/api/config", { ui_language: id }))) reloadAnyway();
    }
    const subtitles = (event) => {
      const id = picked(event, store.config.subtitle_language);
      if (id) attempt(async () => { store.config = await api("/api/config", { subtitle_language: id }); toast(W.saved); });
    };
    const zone = (event) => {
      const id = picked(event, store.config.timezone);
      if (id) attempt(async () => { store.config = await api("/api/config", { timezone: id }); toast(W.saved); });
    };
    const speak = (event, p) => {
      const id = picked(event, p.language_mode);
      if (id) attempt(async () => { await api(`/api/profiles/${encodeURIComponent(p.id)}`, { language_mode: id }); toast(W.saved); });
    };
    return { L, LANGUAGES, W, lang, store, borrowsVoice, change, subtitles, zone, zones: computed(() => zones(store.config.timezone)), timeIn, speak };
  },
  template: /* html */ `
    <div class="main-in">
      <header class="head"><h2>{{ L.settings.language }}</h2></header>
      <div class="stack" style="max-width: 560px">
      <section class="group">
        <h3>{{ W.screen }}</h3>
        <div class="rows">
          <label class="row"><span class="grow">{{ W.ui }}<span class="sub">{{ W.uiWhy }}</span></span><select :value="lang" @change="change"><option v-for="(name, id) in LANGUAGES" :key="id" :value="id" :lang="id">{{ name }}</option></select></label>
          <label class="row"><span class="grow">{{ W.subtitles }}<span class="sub">{{ W.subtitlesWhy }}</span></span><select :value="store.config.subtitle_language" @change="subtitles"><option v-for="(name, id) in { ...W.subtitleModes, ...LANGUAGES }" :key="id" :value="id" :lang="id in LANGUAGES ? id : null">{{ name }}</option></select></label>
          <label class="row"><span class="grow">{{ W.zone }}<span v-if="store.config.timezone" class="sub">{{ W.zoneWhy(timeIn(store.config.timezone)) }}</span></span><select :value="store.config.timezone" @change="zone"><optgroup v-for="[part, list] in zones" :key="part" :label="part"><option v-for="[id, name] in list" :key="id" :value="id">{{ name }}</option></optgroup></select></label>
        </div>
        <p class="sub">{{ W.watchWhy }}</p>
      </section>
      <section class="group">
        <h3>{{ W.spoken }}</h3>
        <div class="rows">
          <div v-for="p in store.profiles" :key="p.id" class="row"><face :profile="p" :size="38" /><span class="grow"><label :for="'speaks-' + p.id">{{ p.name }}</label><a v-if="borrowsVoice(p)" class="go warn" :href="'#settings/voices/' + encodeURIComponent(p.voice_profile_id)">{{ borrowsVoice(p) }}<icon name="next" :size="15" /></a></span><select :id="'speaks-' + p.id" :value="p.language_mode" @change="speak($event, p)"><option v-for="(name, id) in L.chat.languages" :key="id" :value="id">{{ name }}</option></select></div>
        </div>
      </section>
      </div>
    </div>`,
};
