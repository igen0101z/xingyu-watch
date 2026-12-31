// What is needed less often: the language (on small screens), the model and its costs, and starting over
import { L } from "../lang/index.js";
import { startOver, talk } from "../talk.js";
import { Language } from "./Language.js";
import { Pop } from "./Pop.js";
import { Remembered, keepsMemories } from "./Remembered.js";
import { Usage } from "./Usage.js";

export const ChatMenu = {
  components: { Language, Pop, Remembered, Usage },
  props: { profile: { type: Object, required: true } },
  emits: ["close"],
  setup: (props, { emit }) => ({ L, talk, keepsMemories, clear: () => { emit("close"); startOver(props.profile.id); } }),
  template: /* html */ `
    <pop :title="profile.name" @close="$emit('close')">
      <div class="chat-menu">
        <div class="row small-only"><span class="grow">{{ L.chat.language }}</span><language :profile="profile" /></div>
        <usage :profile="profile" />
        <remembered v-if="keepsMemories(profile)" class="small-only" :profile="profile" />
        <button type="button" class="btn danger" :disabled="!talk.messages.length" @click="clear"><icon name="trash" :size="20" />{{ L.chat.clear }}</button>
      </div>
    </pop>`,
};
