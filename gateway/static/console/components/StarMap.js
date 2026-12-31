// The three things a conversation needs, as a constellation. A line shines when both of its ends do.
import { computed } from "../../vendor/vue.js";
import { L } from "../lang/index.js";

const PLACES = [[20, 50], [50, 16], [80, 56]]; // percent of the picture, the same as in home.css
const DUST = [[6, 30, 2], [12, 92, 1.6], [31, 88, 2], [40, 40, 1.5], [59, 4, 1.8], [68, 92, 1.5], [70, 34, 1.4], [90, 24, 2], [95, 88, 1.6]];

export const StarMap = {
  props: { stars: { type: Array, required: true } },
  setup(props) {
    const lines = computed(() => [0, 1].map((i) => {
      const ends = [props.stars[i].state, props.stars[i + 1].state];
      return { path: `M${PLACES[i]}L${PLACES[i + 1]}`, look: ends.includes("bad") ? "bad" : ends.every((s) => s === "done" || s === "warn") ? "lit" : "" };
    }));
    return { L, lines, DUST };
  },
  template: /* html */ `
    <div class="trio">
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true"><path v-for="l in lines" :key="l.path" :class="['thread', l.look]" :d="l.path" vector-effect="non-scaling-stroke" /></svg>
      <i v-for="[x, y, r] in DUST" :key="x" class="dust" :style="{ left: x + '%', top: y + '%', width: 2 * r + 'px', height: 2 * r + 'px' }"></i>
      <a v-for="(s, i) in stars" :key="s.id" :href="s.to" :class="['star-' + (i + 1), 'is-' + s.state, { 'is-now': s.now }]">
        <span class="light"></span><b>{{ s.name }}</b><span class="says"><template v-if="s.who"><span class="whose">{{ s.who }}</span><span class="sep">{{ L.sep }}</span></template><span>{{ s.text }}</span></span>
      </a>
    </div>`,
};
