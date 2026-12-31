// Which drawing a character uses, chosen by the faces
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { drawingName, drawingOf, store } from "../store.js";
import { Face } from "./Face.js";
import { Pop } from "./Pop.js";

export const NO_RIG = "none"; // as the Gateway writes it down

export const RigPick = {
  components: { Face, Pop },
  props: { now: { type: String, required: true } }, // "" for none
  emits: ["pick", "close"],
  setup() {
    // in the order of the characters, and then those that nobody uses
    const rigs = computed(() => {
      const rest = Object.keys(store.rigs).sort((a, b) => drawingName(a).localeCompare(drawingName(b), "zh-Hant"));
      return [...new Set([...store.profiles.map(drawingOf).filter(Boolean), ...rest])].map((id) => ({ id, name: drawingName(id), avatar_id: id }));
    });
    return { L, W: L.character.drawing, NO_RIG, rigs };
  },
  template: /* html */ `
    <pop v-slot="{ close }" :title="W.pick" @close="$emit('close')">
      <div class="rig-pick">
        <button v-for="r in rigs" :key="r.id" type="button" :aria-pressed="r.id === now" @click="$emit('pick', r.id); close()"><face :profile="r" :size="64" /><span>{{ r.name }}</span><i v-if="r.id === now"><icon name="check" :size="14" /></i></button>
        <button type="button" :aria-pressed="!now" @click="$emit('pick', NO_RIG); close()"><span class="face is-none"><icon name="none" :size="27" /></span><span>{{ W.none }}</span><i v-if="!now"><icon name="check" :size="14" /></i></button>
      </div>
      <p class="sub">{{ W.why }}</p>
    </pop>`,
};
