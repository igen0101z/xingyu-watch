// The messages with one character. What is being said right now is shown as a message that is still growing.
import { computed, nextTick, onActivated, onBeforeUnmount, onMounted, ref, watch } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { talk } from "../talk.js";
import { clock, dayTitle, daysAgo } from "../time.js";
import { shown, spoken } from "../words.js";

export const Feed = {
  props: { profile: { type: Object, required: true } },
  setup(props) {
    const box = ref(null), low = ref(true); // low: the newest message is in view
    const rows = computed(() => talk.messages.map((m, i) => {
      const before = talk.messages[i - 1], mine = m.role === "user";
      const day = !before || daysAgo(before.timestamp) !== daysAgo(m.timestamp) ? dayTitle(m.timestamp) : "";
      return { id: m.id || i, mine, day, text: shown(m), lang: m.show_lang, spoken: spoken(m), sayLang: m.say_lang, note: mine ? L.chat.from(clock(m.timestamp), m.source) : clock(m.timestamp), feeling: mine ? "" : L.chat.feelings[m.emotion] || "" };
    }));
    const cut = computed(() => talk.messages.length >= 120); // `MAX_HISTORY_ITEMS` of the Gateway: what was said before is not kept
    const waiting = computed(() => talk.state === "thinking" && !talk.reply);

    let place = 0; // the browser forgets it while another page is open
    const down = () => { if (box.value) box.value.scrollTop = box.value.scrollHeight; low.value = true; };
    const moved = () => { place = box.value.scrollTop; low.value = box.value.scrollHeight - place - box.value.clientHeight < 90; };
    const follow = (always) => { if (always || low.value) nextTick(down); };
    const size = new ResizeObserver(() => { if (low.value) down(); }); // the keyboard of a phone takes half of the page
    onMounted(() => { down(); size.observe(box.value); });
    onBeforeUnmount(() => size.disconnect());
    onActivated(() => { if (low.value) down(); else box.value.scrollTop = place; });
    watch([() => props.profile.id, () => talk.said], () => follow(true)); // not whenever something about the character is saved
    watch(() => [talk.messages.length, talk.heard, talk.reply, waiting.value], () => follow(false));
    return { L, talk, box, low, rows, cut, waiting, moved, down };
  },
  template: /* html */ `
    <div class="feed-box">
      <div ref="box" class="feed" role="log" tabindex="0" :aria-label="L.chat.with(profile.name)" @scroll.passive="moved">
        <div v-if="!rows.length && !talk.heard && !talk.reply && !waiting" class="blank"><icon name="chat" :size="44" /><h3>{{ L.chat.first }}</h3><p>{{ L.chat.firstWhy }}</p></div>
        <p v-if="cut" class="day">{{ L.chat.kept }}</p>
        <template v-for="m in rows" :key="m.id">
          <p v-if="m.day" class="day">{{ m.day }}</p>
          <div :class="['line', { 'is-mine': m.mine }]"><div class="bubble"><p :lang="m.lang">{{ m.text }}</p><p v-if="m.spoken" class="spoken" :lang="m.sayLang" :title="L.chat.spoken"><icon name="sound" :size="15" /><span>{{ m.spoken }}</span></p></div><span class="sub" :title="m.feeling">{{ m.note }}</span></div>
        </template>
        <div v-if="talk.heard" class="line is-mine"><p class="bubble">{{ talk.heard }}</p></div>
        <div v-if="waiting || talk.reply" class="line"><p class="bubble"><template v-if="talk.reply">{{ talk.reply }}</template><span v-else class="dots" :aria-label="L.chat.states.thinking"><i></i><i></i><i></i></span></p></div>
      </div>
      <button v-if="!low" type="button" class="icon-btn to-end" :aria-label="L.chat.newest" @click="down"><icon name="down" /></button>
    </div>`,
};
