// Stars behind the portrait. On the stage there is a moon as well.
export const Sky = {
  props: { stage: Boolean },
  setup() {
    const left = [[22, 232, 4], [48, 122, 3], [30, 44, 5], [112, 26, 3]], right = [[320, 262, 3], [300, 170, 4], [326, 84, 3], [262, 30, 5]];
    const large = [[462, 176, 5], [540, 62, 5], [616, 130, 5], [738, 74, 7], [884, 134, 5], [1068, 306, 5], [1146, 196, 7]];
    return { left, right, large };
  },
  template: /* html */ `
    <svg v-if="!stage" class="sky" viewBox="0 0 344 500" preserveAspectRatio="xMidYMin slice" aria-hidden="true">
      <g class="left"><path class="thread" d="M22 232L48 122L30 44L112 26" /><circle v-for="[x, y, r] in left" :key="x" class="star" :cx="x" :cy="y" :r="r" /></g>
      <path class="thread" d="M320 262L300 170L326 84L262 30" /><circle v-for="[x, y, r] in right" :key="x" class="star" :cx="x" :cy="y" :r="r" />
    </svg>
    <svg v-else class="sky" viewBox="0 0 1348 900" preserveAspectRatio="xMidYMin slice" aria-hidden="true">
      <path class="beam" d="M0 0H470L230 900H0z" />
      <g class="orb"><circle class="moon" cx="674" cy="356" r="306" /><circle class="halo" cx="674" cy="356" r="372" /></g>
      <g class="stars">
        <path class="thread" d="M462 176L540 62L616 130L738 74L884 134L952 248L1068 306L1146 196" />
        <circle v-for="[x, y, r] in large" :key="x" class="star" :cx="x" :cy="y" :r="r" />
        <path class="gold" d="M952 228l6 14 14 6-14 6-6 14-6-14-14-6 14-6z" />
      </g>
    </svg>`,
};
