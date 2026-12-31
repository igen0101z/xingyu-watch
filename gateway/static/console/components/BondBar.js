// How close she feels: one piece for each of the five stages, and the present one fills up with the score
import { L } from "../lang/index.js";

const filled = (bond, n) => (n < bond.level ? 100 : n === bond.level ? Math.round((bond.level_progress || 0) * 100) : 0);

export const BondBar = {
  props: { bond: { type: Object, required: true } },
  setup: () => ({ L, filled }),
  template: /* html */ `
    <div class="meter" role="meter" :aria-label="L.chat.closeness" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="bond.score" :aria-valuetext="L.chat.bond(bond.title, bond.score)"><span v-for="n in 5" :key="n"><i :style="{ width: filled(bond, n) + '%' }"></i></span></div>`,
};
