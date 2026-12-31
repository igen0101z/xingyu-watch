// Which model answers, how much it was used today and what is left of the money
import { computed, onMounted } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { modelById } from "../store.js";
import { loadUsage, moneyLine, refreshUsage, todayLine, usage } from "../usage.js";

export const Usage = {
  props: { profile: { type: Object, required: true } },
  setup(props) {
    onMounted(() => { if (!Object.keys(usage.of).length) loadUsage(); });
    const model = computed(() => modelById(props.profile.model_profile_id));
    const today = computed(() => model.value && todayLine(model.value.id));
    const money = computed(() => moneyLine(model.value?.id));
    return { L, usage, model, today, money, again: () => refreshUsage(model.value.id) };
  },
  template: /* html */ `
    <section v-if="model" class="usage">
      <h3>{{ L.usage.title }}</h3>
      <p><a :href="'#settings/model/' + encodeURIComponent(model.id)">{{ model.name }}</a><template v-if="today">{{ L.sep }}{{ L.usage.today(today) }}</template></p>
      <p v-if="money.text" :class="money.low ? 'low' : 'sub'">{{ money.text }}<button v-if="money.again" type="button" class="again" :disabled="usage.busy" :aria-label="L.usage.again" :title="L.usage.again" @click="again"><icon name="refresh" :size="16" /></button></p>
    </section>`,
};
