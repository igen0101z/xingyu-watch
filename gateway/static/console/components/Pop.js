// A dialog. The browser's own <dialog> takes care of Esc, focus and everything behind it.
import { onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { ask, question } from "../api.js";
import { alsoUnsaved } from "../draft.js";

export const Pop = {
  // keep: something was typed, so a click beside it or leaving the page does not close it. asks: then Esc, and the back button of Android, ask first
  props: { title: { type: String, required: true }, keep: Boolean, asks: Boolean },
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
    async function cancel(e) {
      if (!props.asks || !props.keep || !e.cancelable) return; // the browser does not let itself be stopped twice when nothing was touched in between
      e.preventDefault();
      if (await ask({ title: L.shared.unsaved, text: L.shared.unsavedClose, yes: L.word.discard })) box.value?.close();
    }
    return { box, L, press, release, cancel };
  },
  template: /* html */ `
    <dialog ref="box" class="pop" :aria-label="title" @close="$emit('close')" @cancel.self="cancel" @pointerdown="press" @click="release">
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
