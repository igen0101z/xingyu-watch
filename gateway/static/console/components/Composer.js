// Writing, speaking and patting. The conversation and the stage both use it.
import { computed, ref } from "../../vendor/vue.js";
import { toast } from "../api.js";
import { alsoUnsaved } from "../draft.js";
import { L } from "../lang/index.js";
import { mic } from "../sound.js";
import { listen, pat, say, startOver, stopListening } from "../talk.js";

const typed = ref(""); // stays when the page or the look changes
alsoUnsaved(() => !!typed.value.trim());
const CLEARS = ["/new", "/reset", "/clear"]; // the Gateway clears the conversation for these, and does not ask

export const Composer = {
  props: { profile: { type: Object, required: true } },
  setup(props) {
    const ready = computed(() => !!typed.value.trim());
    // The microphone takes the place of the button to send: the second press of a double click is not for it
    let pressed = -Infinity;
    const pressSend = (e) => { if (e.detail) pressed = performance.now(); }; // Enter clicks the button as well, with 0
    const submit = async () => {
      const text = typed.value.trim();
      if (!text) return;
      if (CLEARS.includes(text.toLowerCase())) {
        if ((await startOver(props.profile.id)) && typed.value.trim() === text) typed.value = "";
      } else if (say(text)) typed.value = "";
      else toast(L.link.lost, true);
    };
    // Press once to start and once to finish, or hold the button while speaking
    let since = 0, ending = false;
    const press = (e) => {
      if (e.button || performance.now() - pressed < 500) return;
      e.currentTarget.setPointerCapture(e.pointerId);
      ending = mic.on;
      since = performance.now();
      if (!ending) listen();
    };
    const release = () => {
      if (!since) return;
      const held = performance.now() - since > 450;
      since = 0;
      if (ending || held) stopListening();
    };
    const key = (e) => { if (!e.detail) (mic.on ? stopListening : listen)(); }; // a click without a pointer: Enter or space
    // not v-model: it waits for the end of a word that is still being composed, and phones compose every word
    const type = (e) => { typed.value = e.target.value; };
    return { L, mic, typed, ready, submit, pressSend, type, press, release, key, pat };
  },
  template: /* html */ `
    <form class="composer" @submit.prevent="submit">
      <input :value="typed" class="say" type="text" autocomplete="off" enterkeyhint="send" :aria-label="L.chat.write" :placeholder="L.chat.write" @input="type" />
      <button type="button" class="pat" :aria-label="L.chat.pat" @click="pat()"><icon name="pat" /><span>{{ L.chat.pat }}</span></button>
      <button v-if="ready && !mic.on" class="round" :aria-label="L.chat.send" @click="pressSend"><icon name="send" /><span>{{ L.chat.send }}</span></button>
      <button v-else type="button" :class="['round', 'mic', { 'is-on': mic.on }]" :style="{ '--loud': mic.level }" :aria-label="mic.on ? L.chat.micStop : L.chat.mic" :aria-pressed="mic.on" :title="L.chat.micHow"
        @pointerdown="press" @pointerup="release" @pointercancel="release" @click="key" @contextmenu.prevent>
        <icon :name="mic.on ? 'stop' : 'mic'" :size="mic.on ? 20 : 24" /><span>{{ mic.on ? L.chat.micStop : L.chat.mic }}</span>
      </button>
    </form>`,
};
