// Beside the conversation: how close she feels, what she remembers, and what the model costs
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { bondOf } from "../store.js";
import { talk } from "../talk.js";
import { BondBar } from "./BondBar.js";
import { Remembered, keepsMemories } from "./Remembered.js";
import { Usage } from "./Usage.js";

export const About = {
  components: { BondBar, Remembered, Usage },
  props: { profile: { type: Object, required: true } },
  setup(props) {
    return { L, talk, keepsMemories, bond: computed(() => bondOf(props.profile)) };
  },
  template: /* html */ `
    <aside class="about" :aria-label="L.chat.about(profile.name)">
      <section v-if="bond">
        <div class="bond"><h3>{{ L.chat.closeness }}</h3><span v-if="talk.gain" :class="['gain', { bad: talk.gain.delta < 0 }]">{{ talk.gain.delta > 0 ? '+' : '' }}{{ talk.gain.delta }}</span><span class="sub">{{ bond.score }} / 100</span></div>
        <b class="bond-name">{{ bond.title }}</b>
        <bond-bar :bond="bond" />
      </section>
      <remembered v-if="keepsMemories(profile)" :profile="profile" />
      <usage :profile="profile" />
    </aside>`,
};
