// The language the character speaks
import { toast } from "../api.js";
import { L } from "../lang/index.js";
import { borrowsVoice } from "../store.js";
import { speakIn } from "../talk.js";
import { LanguageMenu } from "./LanguageMenu.js";

export const Language = {
  components: { LanguageMenu },
  props: { profile: { type: Object, required: true } },
  setup(props) {
    const pick = (id) => { const missing = borrowsVoice(props.profile, id); if (speakIn(id) && missing) toast(missing); };
    return { L, pick };
  },
  template: /* html */ `
    <language-menu :value="profile.language_mode" :options="L.chat.languages" :label="L.chat.language" @pick="pick" />`,
};
