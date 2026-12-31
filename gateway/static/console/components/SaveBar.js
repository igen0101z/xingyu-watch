// Appears while something typed is not saved yet, and stays at the bottom while the page scrolls
import { L } from "../lang/index.js";

export const SaveBar = {
  props: {
    dirty: Boolean,
    busy: Boolean,
  },
  emits: ["save", "discard"],
  setup: () => ({ L }),
  template: /* html */ `
    <div v-if="dirty" class="savebar" role="status">
      <span class="grow">{{ L.shared.unsaved }}</span>
      <button type="button" class="btn" :disabled="busy" @click="$emit('discard')">{{ L.word.discard }}</button>
      <button type="button" class="btn fill" :disabled="busy" @click="$emit('save')">{{ L.word.save }}</button>
    </div>`,
};
