// The question about the drawings of the characters that come with the program: their licence, and whether to download them
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { download, megabytes, percent } from "../templates.js";

export const DrawingsLicence = {
  emits: ["skip", "agree"],
  setup(_, { emit }) {
    const agree = () => { download(); emit("agree"); };
    return { W: L.drawings, store, agree, megabytes, percent };
  },
  template: /* html */ `
    <div class="licence">
      <p>{{ W.text }}</p>
      <p>{{ W.without }}</p>
      <p v-if="store.drawings.notice_url"><a class="go" :href="store.drawings.notice_url" target="_blank" rel="noopener noreferrer">{{ W.notice }}<icon name="next" :size="15" /></a></p>
      <footer>
        <p v-if="store.drawings.state === 'loading'" class="grow sub" role="status">{{ W.loading(percent) }}</p>
        <button type="button" class="btn" @click="$emit('skip')">{{ W.skip }}</button>
        <button type="button" class="btn fill" :disabled="store.drawings.state === 'loading'" @click="agree">{{ W.agree(megabytes) }}</button>
      </footer>
    </div>`,
};
