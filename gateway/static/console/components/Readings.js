// The watch's readings in one row, for screens without the menu on the left
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";

export const Readings = {
  setup() {
    const t = computed(() => store.telemetry || {});
    const list = computed(() => [
      ["heart", L.watch.heart, t.value.heart_rate, ""], ["steps", L.watch.steps, t.value.steps, ""], ["watch", L.watch.battery, t.value.battery, "%"],
    ].filter(([, , value]) => value != null).map(([id, label, value, tail]) => ({ id, label, text: value.toLocaleString("en-US") + tail })));
    return { list };
  },
  template: /* html */ `<p v-if="list.length" class="readings"><span v-for="r in list" :key="r.id" :title="r.label" :class="'is-' + r.id"><icon :name="r.id" :size="17" /><b>{{ r.text }}</b></span></p>`,
};
