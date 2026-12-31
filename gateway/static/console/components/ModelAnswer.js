// How a model answers: searching the web, thinking first, and the numbers most people never change
import { computed, ref } from "../../vendor/vue.js";
import { api } from "../api.js";
import { L } from "../lang/index.js";
import { Switch } from "./Switch.js";

const W = L.models.answer;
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
    searx: { type: Object, required: true }, // the address of SearXNG, one for all models
    saveSearx: { type: Function, required: true },
    save: { type: Function, required: true },
    pick: { type: Function, required: true },
  },
  setup(props) {
    const open = ref(false), testing = ref(false), note = ref(null);
    const search = computed(() => (props.moving ? props.form.search : props.model.resolved_search_mode));
    function choose(event) {
      if (props.moving) props.form.search = event.target.value;
      else props.pick(event, "llm_search_mode", "resolved_search_mode");
    }
    async function test() {
      if (!(await props.saveSearx())) return;
      testing.value = true;
      note.value = null;
      try {
        const d = await api("/api/test-searxng", { base_url: props.searx.url.trim() });
        if (!d.ok) throw new Error(d.error || L.noAnswer);
        note.value = { good: true, text: W.searxOk(d.latency_ms ?? 0, d.count ?? 0, d.sample_title || "") };
      } catch (err) { note.value = { text: L.failed(err.message) }; }
      testing.value = false;
    }
    const can = (field) => { const v = props.model[field]; return v === true ? "yes" : v === false ? "no" : "auto"; };
    async function setCan(field, { target }) {
      if (!(await props.save({ [field]: { yes: true, no: false, auto: null }[target.value] }))) target.value = can(field);
    }
    return { L, W, LEVELS, CAN, open, testing, note, search, choose, test, can, setCan };
  },
  template: /* html */ `
    <section class="group">
      <h3>{{ W.title }}</h3>
      <div class="rows">
        <label class="row"><span class="grow">{{ W.search }}<span class="sub">{{ W.searchWhy[service] || W.searchWhy.other }}</span></span><select :value="search" @change="choose"><option v-for="id in has.search" :key="id" :value="id">{{ id === 'native' ? W.native[service] || W.modes.native : W.modes[id] }}</option></select></label>
        <template v-if="search === 'searxng'">
          <div class="row is-name"><span class="grow"><label for="m-searx">{{ W.searx }}</label><span class="sub">{{ W.searxWhy }}</span><a class="go" href="https://github.com/searxng/searxng" target="_blank" rel="noopener noreferrer">{{ W.searxSite }}<icon name="next" :size="15" /></a></span><input id="m-searx" type="text" inputmode="url" placeholder="http://192.168.1.20:8888" v-model="searx.url" /><button type="button" class="btn soft" :disabled="testing" @click="test">{{ testing ? W.searxTesting : W.searxTest }}</button></div>
          <p v-if="note" :class="['row', 'is-note', 'sub', note.good ? 'good' : 'bad']" role="status">{{ note.text }}</p>
        </template>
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
