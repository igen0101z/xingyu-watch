// A dialog. The browser's own <dialog> takes care of Esc, focus and everything behind it.
import { onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { question } from "../api.js";
import { alsoUnsaved } from "../draft.js";

export const Pop = {
  props: { title: { type: String, required: true }, keep: Boolean }, // keep: something was typed, so a click beside it or leaving the page does not close it
  emits: ["close"],
  setup(props) {
    const box = ref(null);
    onMounted(() => box.value.showModal());
    onActivated(() => { // back on a page that was left while it was open: the browser has made an ordinary box of it
      if (!box.value || box.value.matches(":modal")) return;
      box.value.removeAttribute("open");
      box.value.showModal();
    });
    onDeactivated(() => { if (!props.keep) box.value.close(); });
    onBeforeUnmount(alsoUnsaved(() => props.keep));
    onBeforeUnmount(() => box.value.close()); // gives the focus back to the button that opened it

    let pressedOutside = false; // a text selection that ends outside is not a click outside
    const isOutside = (e) => { const r = box.value.getBoundingClientRect(); return e.target === box.value && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom); };
    const press = (e) => { pressedOutside = isOutside(e); };
    const release = (e) => { if (pressedOutside && isOutside(e) && !props.keep) box.value.close(); };
    return { box, L, press, release };
  },
  template: /* html */ `
    <dialog ref="box" class="pop" :aria-label="title" @close="$emit('close')" @pointerdown="press" @click="release">
      <header><h2>{{ title }}</h2><button type="button" class="icon-btn" :aria-label="L.word.close" @click="box.close()"><icon name="close" /></button></header>
      <slot :close="() => box.close()"></slot>
    </dialog>`,
};

export const AskBox = {
  components: { Pop },
  setup: () => ({ question, L }),
  template: /* html */ `
    <pop v-if="question.now" :key="question.now.title + question.now.text" :title="question.now.title" @close="question.now?.answer(false)">
      <p :class="{ sub: question.now.loses?.length }" style="overflow-wrap: anywhere">{{ question.now.text }}</p>
      <dl v-if="question.now.loses?.length" class="loses"><div v-for="l in question.now.loses" :key="l.label"><dt>{{ l.label }}</dt><dd><b>{{ l.count }}</b> {{ l.unit }}</dd></div></dl>
      <p v-if="question.now.stays" class="sub">{{ question.now.stays }}</p>
      <footer style="margin-top: 20px">
        <button type="button" class="btn" autofocus @click="question.now.answer(false)">{{ L.word.cancel }}</button>
        <button type="button" class="btn fill danger" @click="question.now.answer(true)">{{ question.now.yes }}</button>
      </footer>
    </pop>`,
};
