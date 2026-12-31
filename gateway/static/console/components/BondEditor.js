// How close a character feels: the score, the words of the five stages, and the switches everybody shares
import { computed, reactive, ref } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { L } from "../lang/index.js";
import { profileById, store } from "../store.js";
import { BondBar } from "./BondBar.js";
import { Switch } from "./Switch.js";

const W = L.character.bond;
export const STAGES = [1, 2, 3, 4, 5];
export const BOND_FIELDS = ["bond.score", ...STAGES.flatMap((n) => [`bond.${n}.title`, `bond.${n}.guidance`])];

// The five stages are saved as one piece. In the form every box is a field of its own, so each keeps what was typed.
export function bondValues(p) {
  const common = p?.default_bond || {}, bond = p?.bond || common, out = { "bond.score": bond.initial_score ?? 20 };
  for (const n of STAGES) for (const k of ["title", "guidance"]) out[`bond.${n}.${k}`] = bond.tiers?.[n]?.[k] || common.tiers?.[n]?.[k] || "";
  return out;
}
export function bondPiece(form, p) {
  const typed = form["bond.score"], score = typed === "" ? NaN : Math.round(Number(typed));
  return {
    initial_score: Number.isFinite(score) ? Math.max(0, Math.min(100, score)) : bondValues(p)["bond.score"],
    tiers: Object.fromEntries(STAGES.map((n) => [n, { title: form[`bond.${n}.title`].trim(), guidance: form[`bond.${n}.guidance`].trim() }])),
  };
}

export const BondEditor = {
  components: { BondBar, SwitchButton: Switch },
  props: {
    profile: { type: Object, required: true },
    form: { type: Object, required: true },
    typed: Boolean, // something in the five stages is not saved yet
    save: { type: Function, required: true },
  },
  setup(props) {
    const open = reactive({ stages: false, score: false, all: false });
    const on = computed(() => store.config.affection_enabled !== false);
    const now = computed(() => props.profile.affection || {});

    async function replace(bond, title, yes, done) {
      const { id } = props.profile; // she may be gone by the time of the answer
      if (!(await ask({ title, text: W.replaceText, yes }))) return;
      props.save({ bond }, done, id, BOND_FIELDS);
    }
    const original = () => replace(props.profile.character_default_bond, W.originalTitle, W.original, W.originalDone);
    const common = () => replace(null, W.commonTitle, W.common, W.commonDone);

    const sliding = ref(null); // while the finger is on it, and until the last answer is here
    async function setScore(body) {
      const id = props.profile.id;
      const d = await attempt(() => api(`/api/affection/${encodeURIComponent(id)}`, body));
      if (!d?.state) return;
      const p = profileById(id);
      if (p?.affection && !(p.affection.updated_at > d.state.updated_at)) p.affection = d.state; // on Meta Muse since then: nothing to show. A newer message may have overtaken this answer
      toast(W.scoreSaved(d.state.score, d.state.title));
    }
    let next = null, sending = false;
    async function slid(e) { // arrow keys change it faster than the Gateway answers: one after another, and only the newest
      sliding.value = next = Number(e.target.value);
      if (sending) return;
      sending = true;
      while (next !== null) {
        const score = next;
        next = null;
        await setScore({ score });
        if (sliding.value === score) sliding.value = null;
      }
      sending = false;
    }
    async function back() {
      const start = (props.profile.bond || props.profile.default_bond || {}).initial_score ?? 20;
      if (await ask({ title: W.backTitle, text: W.backText(now.value.score, start), yes: W.back })) setScore({ reset: true });
    }

    let saving = Promise.resolve(); // one after another, so the last click wins
    const share = (patch) => { saving = saving.then(() => attempt(async () => { store.config = await api("/api/config", patch); toast(W.saved); })); };
    return { L, W, STAGES, store, open, on, now, original, common, sliding, slid, back, share };
  },
  template: /* html */ `
    <section class="group">
      <h3>{{ W.title }}</h3>
      <div class="rows">
        <div v-if="on" class="bondline">
          <div class="top"><b class="grow">{{ now.title }}</b><span class="sub">{{ now.score }} / 100</span></div>
          <bond-bar :bond="now" />
          <span class="sub">{{ W.today(now) }}</span>
          <p v-if="now.guidance" class="stage-now">{{ now.guidance }}</p>
        </div>
        <div v-else class="row"><span class="grow">{{ W.off }}<span class="sub">{{ W.offWhy }}</span></span></div>

        <button type="button" class="row fold" :aria-expanded="open.stages" @click="open.stages = !open.stages"><span class="grow">{{ W.stages }}<span class="sub">{{ profile.bond ? W.stagesOwn : W.stagesCommon }}</span></span><i v-if="typed" class="dot" role="img" :aria-label="L.shared.unsaved" :title="L.shared.unsaved"></i><icon name="chevron" class="turn" /></button>
        <div v-if="open.stages" class="folded">
          <label class="score-start"><span class="grow">{{ W.start }}</span><input type="number" class="input" min="0" max="100" v-model.number="form['bond.score']" /></label>
          <div v-for="n in STAGES" :key="n" :class="['tier', { 'is-now': on && now.level === n }]">
            <p class="sub">{{ W.stage(n, W.ranges[n - 1]) }}<span v-if="on && now.level === n" class="tag">{{ W.here }}</span></p>
            <input class="input" type="text" maxlength="24" :aria-label="W.stageName(n)" v-model="form['bond.' + n + '.title']" />
            <textarea class="input" rows="4" maxlength="300" :aria-label="W.stageWords(n)" v-model="form['bond.' + n + '.guidance']"></textarea>
          </div>
          <div class="chips">
            <button v-if="profile.character_default_bond" type="button" class="btn soft" @click="original">{{ W.original }}</button>
            <button v-if="profile.bond" type="button" class="btn" @click="common">{{ W.common }}</button>
          </div>
        </div>

        <template v-if="on">
          <button type="button" class="row fold" :aria-expanded="open.score" @click="open.score = !open.score"><span class="grow">{{ W.score }}</span><icon name="chevron" class="turn" /></button>
          <div v-if="open.score" class="folded">
            <div class="slider-row">
              <div class="slider-top"><label :for="'score-' + profile.id">{{ W.scoreLabel }}</label><b>{{ sliding ?? now.score }}</b></div>
              <input :id="'score-' + profile.id" type="range" min="0" max="100" :value="sliding ?? now.score" @input="sliding = Number($event.target.value)" @change="slid" />
            </div>
            <div class="chips"><button type="button" class="btn soft" @click="back">{{ W.back }}</button></div>
          </div>
        </template>

        <button type="button" class="row fold" :aria-expanded="open.all" @click="open.all = !open.all"><span class="grow">{{ W.all }}<span class="sub">{{ W.allWhat }}</span></span><icon name="chevron" class="turn" /></button>
        <template v-if="open.all">
          <div class="row"><span class="grow">{{ W.use }}<span class="sub">{{ W.useWhy }}</span></span><switch-button :model-value="on" :label="W.use" @update:model-value="share({ affection_enabled: $event })" /></div>
          <div class="row"><span class="grow">{{ W.lose }}<span class="sub">{{ W.loseWhy }}</span></span><switch-button :model-value="store.config.affection_allow_decrease !== false" :label="W.lose" :disabled="!on" @update:model-value="share({ affection_allow_decrease: $event })" /></div>
          <div class="row"><span class="grow">{{ W.speak }}<span class="sub">{{ W.speakWhy }}</span></span><switch-button :model-value="!!store.config.affection_pet_voice_enabled" :label="W.speak" @update:model-value="share({ affection_pet_voice_enabled: $event })" /></div>
        </template>
      </div>
    </section>`,
};
