// How much a model was used, and what is left of the money
import { computed, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { moneyBox, refreshUsage, usage, usageLine } from "../usage.js";
import { museFails, museState } from "./MusePairing.js";
import { Switch } from "./Switch.js";

const W = L.models, M = W.money;

export const ModelMoney = {
  components: { SwitchButton: Switch },
  props: { model: { type: Object, required: true }, form: { type: Object, required: true }, has: { type: Object, required: true }, save: { type: Function, required: true }, clearKey: { type: Function, required: true } },
  setup(props) {
    const open = ref(false);
    const of = (span) => usage.of[props.model.id]?.usage?.[span] || {};
    const box = computed(() => {
      if (!props.has.muse) return moneyBox(props.model.id);
      const s = store.muse || {};
      return { label: M.link, value: museState(s), low: museFails(s), sub: s.muse_name ? W.muse.who(s.muse_name) : M.museAccount, note: M.muse };
    });
    return { L, W, M, usage, open, of, box, usageLine, refreshUsage };
  },
  template: /* html */ `
    <section class="group">
      <div class="group-head is-flat"><h3>{{ M.title }}</h3><button v-if="box.again" type="button" class="btn" :disabled="usage.busy" @click="refreshUsage(model.id)"><icon name="refresh" :size="18" />{{ M.again }}</button></div>
      <div class="rows">
        <div class="money">
          <div v-for="span in ['today', 'month']" :key="span"><span class="sub">{{ M[span] }}</span><b>{{ L.usage.times(of(span).requests || 0) }}</b><span class="sub">{{ usageLine(of(span)) }}</span></div>
          <div><span class="sub">{{ box.label }}</span><b :class="{ bad: box.low }">{{ box.value }}</b><span class="sub">{{ box.sub }}</span></div>
        </div>
        <p v-if="box.note" :class="['row', 'is-note', 'sub', { bad: box.low }]">{{ box.note }}</p>
        <template v-if="has.xai">
          <button type="button" class="row fold" :aria-expanded="open" @click="open = !open"><span class="grow">{{ M.xai }}<span class="sub">{{ M.xaiWhy }}</span></span><icon name="chevron" class="turn" /></button>
          <template v-if="open">
            <div class="row is-wide"><label class="grow" for="m-billing">{{ M.management }}</label><input id="m-billing" type="password" autocomplete="off" :placeholder="model.billing_api_key_set ? W.keySet : W.keyNone" v-model="form.billing_api_key" /><button v-if="model.billing_api_key_set" type="button" class="btn danger" @click="clearKey('billing_api_key')">{{ L.word.clear }}</button></div>
            <label class="row is-wide"><span class="grow">{{ M.team }}</span><input type="text" autocomplete="off" :placeholder="M.teamHint" v-model="form.billing_team_id" /></label>
          </template>
        </template>
        <div v-if="has.local" class="row"><span class="grow">{{ M.paid }}<span class="sub">{{ M.paidWhy }}</span></span><switch-button :model-value="!!model.billing_force_paid" :label="M.paid" @update:model-value="save({ billing_force_paid: $event })" /></div>
      </div>
    </section>`,
};
