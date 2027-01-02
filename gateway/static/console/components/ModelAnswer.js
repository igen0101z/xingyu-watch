// How a model answers: searching the web, thinking first, and the numbers most people never change
import { computed, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { searchesItself, searchOf, startOf } from "../services.js";
import { Switch } from "./Switch.js";

const W = L.models.answer, S = L.settings.searchPage;
const LEVELS = ["auto_min", "low", "medium", "high"];
const CAN = [["llm_supports_temperature", "canTemperature"], ["llm_supports_disable_thinking", "canStopThinking"]];

export const ModelAnswer = {
  components: { SwitchButton: Switch },
  props: {
    model: { type: Object, required: true },
    form: { type: Object, required: true },
    has: { type: Object, required: true },
    service: { type: String, required: true },
    moving: Boolean, // another service was chosen and is not saved yet: how it searches is saved together with it
    save: { type: Function, required: true },
    pick: { type: Function, required: true },
  },
  setup(props) {
    const open = ref(false);
    const search = computed(() => searchOf(props.moving ? { ...startOf(props.service), supports_native_search: searchesItself(props.service), resolved_search_mode: props.form.search } : props.model));
    async function choose({ target }) {
      if (props.moving) props.form.search = target.value;
      else if (!(await props.save({ llm_search_mode: target.value }))) target.value = search.value.now;
    }
    const can = (field) => { const v = props.model[field]; return v === true ? "yes" : v === false ? "no" : "auto"; };
    async function setCan(field, { target }) {
      if (!(await props.save({ [field]: { yes: true, no: false, auto: null }[target.value] }))) target.value = can(field);
    }
    return { W, S, LEVELS, CAN, open, search, choose, can, setCan };
  },
  template: /* html */ `
    <section class="group">
      <h3>{{ W.title }}</h3>
      <div class="rows">
        <div class="row"><span class="grow"><label for="m-search">{{ W.search }}</label><span v-if="search.now === 'native'" class="sub">{{ W.searchWhy[service] }}</span><span v-if="search.lacks" class="sub warn">{{ search.lacks }}</span><span v-if="search.also" class="sub">{{ search.also }}</span><a v-if="!search.live" class="go" href="#settings/search">{{ search.unset ? S.set : S.change }}<icon name="next" :size="15" /></a></span><select id="m-search" :value="search.now" @change="choose"><option v-for="(name, id) in search.names" :key="id" :value="id">{{ name }}</option></select></div>
        <label v-if="has.gemini" class="row"><span class="grow">{{ W.think }}</span><select :value="model.llm_thinking_level" @change="pick($event, 'llm_thinking_level')"><option v-for="id in LEVELS" :key="id" :value="id">{{ W.levels[id] }}</option></select></label>
        <div v-else-if="has.think" class="row"><span class="grow">{{ W.think }}<span class="sub">{{ W.thinkWhy }}</span></span><switch-button :model-value="model.llm_disable_thinking === false" :label="W.think" @update:model-value="save({ llm_disable_thinking: !$event })" /></div>
        <button type="button" class="row fold" :aria-expanded="open" @click="open = !open"><span class="grow">{{ W.more }}<span class="sub">{{ W.moreNow(model, has.temperature) }}</span></span><icon name="chevron" class="turn" /></button>
        <template v-if="open">
          <label class="row"><span class="grow">{{ W.length }}<span class="sub">{{ W.lengthWhy }}</span></span><input class="num" type="number" min="32" max="2048" v-model.number="form.llm_max_tokens" /></label>
          <label class="row"><span class="grow">{{ W.turns }}<span class="sub">{{ W.turnsWhy }}</span></span><input class="num" type="number" min="4" max="30" v-model.number="form.llm_context_turns" /></label>
          <label v-if="has.temperature" class="row"><span class="grow">{{ W.temperature }}<span class="sub">{{ W.temperatureWhy(has.claude ? 1 : 2) }}</span></span><input class="num" type="number" min="0" :max="has.claude ? 1 : 2" step="0.05" v-model.number="form.llm_temperature" /></label>
          <template v-if="has.claude">
            <label v-for="[field, words] in CAN" :key="field" class="row"><span class="grow">{{ W[words] }}</span><select :value="can(field)" @change="setCan(field, $event)"><option v-for="(name, id) in W.can" :key="id" :value="id">{{ name }}</option></select></label>
          </template>
        </template>
      </div>
    </section>`,
};
