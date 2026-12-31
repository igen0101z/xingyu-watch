// Round picture of a character, or the first letter of the name when there is no rig
import { computed, ref } from "../../vendor/vue.js";
import { drawingOf, store } from "../store.js";

export const Face = {
  props: { profile: { type: Object, required: true }, size: { type: Number, default: 42 } },
  setup(props) {
    const failed = ref(""); // this address gave no picture; a changed rig has a new one
    const src = computed(() => {
      const id = drawingOf(props.profile);
      const url = id ? `/api/rigs/${encodeURIComponent(id)}/face.webp?v=${store.rigs[id].version}` : "";
      return url === failed.value ? "" : url;
    });
    const tint = computed(() => (src.value || !props.profile.theme_color ? {} : { color: "var(--text)", background: `color-mix(in srgb, ${props.profile.theme_color} 30%, var(--track))` }));
    return { src, failed, tint };
  },
  template: /* html */ `
    <span class="face" :style="{ width: size + 'px', height: size + 'px', fontSize: size * 0.44 + 'px', ...tint }">
      <img v-if="src" :src="src" alt="" @error="failed = src" /><template v-else>{{ [...(profile.name || "?")][0] }}</template>
    </span>`,
};
