// The partners, each with the newest message: beside the conversation, or in a dialog on small screens
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { bondOf, modelById, store } from "../store.js";
import { lately, meet, talk } from "../talk.js";
import { when } from "../time.js";
import { shown } from "../words.js";
import { Face } from "./Face.js";

export const People = {
  components: { Face },
  emits: ["picked"],
  setup(_, { emit }) {
    const rows = computed(() => lately().map((p) => {
      const last = talk.last[p.id], bond = bondOf(p);
      const about = [modelById(p.model_profile_id)?.name || p.model_profile_name, L.chat.languages[p.language_mode], bond && L.chat.bond(bond.title, bond.score)];
      return { p, lang: last?.show_lang, text: last ? (last.role === "user" ? L.chat.byYou(last.text) : shown(last)) : L.chat.nothingYet, time: last ? when(last.timestamp) : "", about: about.filter(Boolean).join(L.sep) };
    }));
    const pick = (id) => { meet(id); emit("picked"); };
    return { store, rows, pick };
  },
  template: /* html */ `
    <transition-group name="place"><button v-for="{ p, lang, text, time, about } in rows" :key="p.id" type="button" class="pick person-row" :title="about" :aria-current="p.id === store.activeId ? 'true' : null" @click="pick(p.id)">
      <face :profile="p" :size="50" />
      <span class="grow"><span class="top"><b>{{ p.name }}</b><time class="sub">{{ time }}</time></span><span class="sub" :lang="lang">{{ text }}</span></span>
    </button></transition-group>`,
};
