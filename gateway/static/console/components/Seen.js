// The number from the watch that this answer is based on
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { talk } from "../talk.js";

const SIGNS = { "❤": "heart", "👟": "steps", "🏆": "steps", "🔋": "watch" }; // the gateway puts these in front, for the watch

export const Seen = {
  setup() {
    const icon = computed(() => SIGNS[Object.keys(SIGNS).find((s) => talk.reading.startsWith(s))] || "watch");
    const text = computed(() => talk.reading.replace(/^[^\p{L}\p{N}]+/u, ""));
    return { L, icon, text };
  },
  template: /* html */ `<span v-if="text" class="seen" :title="L.chat.seen"><icon :name="icon" :size="15" />{{ text }}</span>`,
};
