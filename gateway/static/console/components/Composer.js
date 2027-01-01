// Writing, speaking and patting. The conversation and the stage both use it.
import { computed, ref, watch } from "../../vendor/vue.js";
import { toast } from "../api.js";
import { forget, forgetGone, typedOf, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { mic } from "../sound.js";
import { store } from "../store.js";
import { listen, pat, say, startOver, stopListening, talk } from "../talk.js";

// Every character has her own text. It stays when the page, the look or the character changes
const draftOf = (id) => `say:${id}`;
forgetGone(() => store.profiles.map((p) => p.id), draftOf);
const CLEARS = ["/new", "/reset", "/clear"]; // the Gateway clears the conversation for these, and does not ask

export const Composer = {
  props: { profile: { type: Object, required: true } },
  setup(props) {
    const whom = () => talk.next || props.profile.id; // what is typed while she is on her way is for her already
    const { form } = useDraft(() => draftOf(whom()), () => ({ text: "" }), ["text"]);
    const ready = computed(() => !!form.text.trim());
    // The microphone takes the place of the button to send: the second press of a double click is not for it
    let pressed = -Infinity;
    const pressSend = (e) => { if (e.detail) pressed = performance.now(); }; // Enter clicks the button as well, with 0
    const submit = async () => {
      const text = form.text.trim(), id = whom();
      if (!text) return;
      if (CLEARS.includes(text.toLowerCase())) {
        if ((await startOver(id)) && typedOf(draftOf(id), ["text"]).text?.trim() === text) forget(draftOf(id));
      } else if (say(text)) form.text = "";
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
    let typed = -Infinity;
    const type = (e) => { form.text = e.target.value; typed = performance.now(); };
    // Changed in the middle of a word or a sentence, for example at the watch: the rest of it must not go to the next one
    const field = ref(null);
    let composing = false;
    const compose = (e) => { composing = e.type === "compositionstart"; };
    watch(whom, () => { if (composing || performance.now() < typed + 2000) field.value.blur(); });
    return { L, mic, form, field, ready, submit, pressSend, type, compose, press, release, key, pat };
  },
  template: /* html */ `
    <form class="composer" @submit.prevent="submit">
      <input ref="field" :value="form.text" class="say" type="text" autocomplete="off" enterkeyhint="send" :aria-label="L.chat.write" :placeholder="L.chat.write" @input="type" @compositionstart="compose" @compositionend="compose" />
      <button type="button" class="pat" :aria-label="L.chat.pat" @click="pat()"><icon name="pat" /><span>{{ L.chat.pat }}</span></button>
      <button v-if="ready && !mic.on" class="round" :aria-label="L.chat.send" @click="pressSend"><icon name="send" /><span>{{ L.chat.send }}</span></button>
      <button v-else type="button" :class="['round', 'mic', { 'is-on': mic.on }]" :style="{ '--loud': mic.level }" :aria-label="mic.on ? L.chat.micStop : L.chat.mic" :aria-pressed="mic.on" :title="L.chat.micHow"
        @pointerdown="press" @pointerup="release" @pointercancel="release" @click="key" @contextmenu.prevent>
        <icon :name="mic.on ? 'stop' : 'mic'" :size="mic.on ? 20 : 24" /><span>{{ mic.on ? L.chat.micStop : L.chat.mic }}</span>
      </button>
    </form>`,
};
