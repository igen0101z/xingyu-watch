// The stage: the character fills the page and speaks in a box, like in a visual novel
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { bondOf } from "../store.js";
import { lately, meet, talk } from "../talk.js";
import { shown, spoken } from "../words.js";
import { Composer } from "./Composer.js";
import { Face } from "./Face.js";
import { Language } from "./Language.js";
import { Readings } from "./Readings.js";
import { Seen } from "./Seen.js";

export const Stage = {
  components: { Composer, Face, Language, Readings, Seen },
  props: { profile: { type: Object, required: true }, status: { type: String, default: "" } },
  emits: ["people", "leave"],
  setup(props) {
    const bond = computed(() => bondOf(props.profile));
    const others = computed(() => lately().filter((p) => p.id !== props.profile.id));
    const waiting = computed(() => talk.state === "thinking" && !talk.reply);
    const last = computed(() => talk.messages.findLast((m) => m.role !== "user"));
    // short answers get one line per sentence
    const lines = (text) => (text.length > 64 ? text : text.replace(/([。！？!?…～]+)(?=[^。！？!?…～」』）)\s])/g, "$1\n"));
    const now = computed(() => (talk.reply || waiting.value ? null : last.value)); // the message that stands in the box
    const line = computed(() => lines(talk.reply || (last.value && shown(last.value)) || L.chat.first));
    const aloud = computed(() => now.value && spoken(now.value));
    // what stands in the box is not repeated beside it
    const log = computed(() => {
      const said = talk.messages.filter((m) => talk.reply || waiting.value || m !== last.value);
      return [...said.map((m) => ({ ...m, text: shown(m) })), ...(talk.heard ? [{ id: "heard", role: "user", text: talk.heard }] : [])].slice(-5);
    });
    return { L, talk, bond, others, waiting, now, line, aloud, log, meet };
  },
  template: /* html */ `
    <div class="st">
      <header class="st-head"><img src="/static/icon-192.png" alt="" /><div><b>{{ L.app }}</b><readings /></div></header>
      <section class="st-log" :aria-label="L.chat.before"><p v-for="m in log" :key="m.id" :class="['cut', { 'is-mine': m.role === 'user' }]" :lang="m.show_lang">{{ m.text }}</p></section>
      <div class="st-top">
        <language class="cut st-language" :profile="profile" />
        <button type="button" class="cut st-swap" @click="$emit('people')">{{ L.chat.swap }}</button>
        <button type="button" class="edge" :aria-label="L.chat.plain" @click="$emit('leave')"><icon name="lines" :size="22" /><span>{{ L.chat.plain }}</span></button>
      </div>
      <section class="st-crew" :aria-label="L.chat.swap">
        <h3>{{ L.chat.swap }}</h3>
        <div><transition-group name="place"><button v-for="p in others" :key="p.id" type="button" class="cut" :aria-label="p.name" :title="p.name" @click="meet(p.id)"><face :profile="p" :size="92" /></button></transition-group></div>
      </section>
      <main class="st-box">
        <div class="st-name">
          <h2 class="cut" :title="profile.name">{{ profile.name }}</h2>
          <p v-if="status || bond || talk.reading" class="cut">
            <template v-if="status">{{ L.chat.states[status] }}</template>
            <template v-else-if="bond"><span class="gems" role="img" :aria-label="L.chat.step(bond.level)"><i v-for="n in 5" :key="n" :class="{ 'is-on': n <= bond.level }"></i></span><span class="st-bond" :title="bond.title">{{ bond.title }}</span><span class="st-score">{{ bond.score }} / 100</span></template>
            <seen />
            <b v-if="bond && talk.gain" :class="['gain', { bad: talk.gain.delta < 0 }]">{{ talk.gain.delta > 0 ? '+' : '' }}{{ talk.gain.delta }}</b>
          </p>
        </div>
        <div class="st-frame"><div>
          <p :class="['st-line', { 'is-long': line.length > 70 }]" :lang="now?.show_lang" aria-live="polite"><span v-if="waiting" class="dots" :aria-label="L.chat.states.thinking"><i></i><i></i><i></i></span><template v-else>{{ line }}</template></p>
          <p v-if="aloud" class="st-spoken" :lang="now.say_lang" :title="L.chat.spoken"><icon name="sound" :size="17" /><span>{{ aloud }}</span></p>
          <composer :profile="profile" />
        </div></div>
      </main>
    </div>`,
};
