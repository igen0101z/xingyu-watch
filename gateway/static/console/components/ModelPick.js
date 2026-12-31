// Lists the models a service offers and lets the user choose one
import { computed, onMounted, ref } from "../../vendor/vue.js";
import { api } from "../api.js";
import { L } from "../lang/index.js";
import { Pop } from "./Pop.js";

export const ModelPick = {
  components: { Pop },
  props: {
    request: { type: Object, required: true },
    current: { type: String, default: "" },
    endpoint: { type: String, default: "/api/models/discover" },
  },
  emits: ["pick", "close"],
  setup(props) {
    const models = ref(null), problem = ref(""), query = ref("");
    onMounted(async () => {
      try {
        const data = await api(props.endpoint, props.request);
        if (data.ok === false) throw new Error(data.error || L.pick.none);
        models.value = data.models || [];
      } catch (err) { problem.value = L.failed(err.message); }
    });
    // Google also takes "models/…", and Ollama adds ":latest" to a name without a version
    const plain = (id) => id.trim().toLowerCase().replace(/^models\//, "").replace(/:latest$/, "");
    const missingCurrent = computed(() => {
      const now = plain(props.current || "");
      return now && models.value?.length && !models.value.some((m) => plain(m.id) === now) ? props.current.trim() : "";
    });
    // the kind of model that was asked for comes first; the others stay available, because a service may label them wrongly
    const groups = computed(() => {
      const words = query.value.trim().toLowerCase(), fits = (m) => m.category === props.request.category;
      const found = (models.value || []).filter((m) => `${m.id} ${m.label || ""}`.toLowerCase().includes(words));
      return (found.some(fits) ? [["", found.filter(fits)], [L.pick.others, found.filter((m) => !fits(m))]] : [["", found]]).filter(([, list]) => list.length);
    });
    return { L, models, problem, query, missingCurrent, groups };
  },
  template: /* html */ `
    <pop :title="L.pick.title" @close="$emit('close')">
      <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
      <p v-else-if="!models" class="sub">{{ L.pick.loading }}</p>
      <template v-else>
        <p v-if="missingCurrent" class="warn" role="status" style="margin-bottom: 10px">{{ L.pick.missing(missingCurrent) }}</p>
        <input v-if="models.length > 6" v-model="query" class="input" type="search" :placeholder="L.pick.search" :aria-label="L.pick.search" style="margin-bottom: 10px" />
        <p v-if="!groups.length" class="sub">{{ L.pick.none }}</p>
        <div class="picks"><template v-for="[name, list] in groups" :key="name">
          <h3 v-if="name" class="sub">{{ name }}</h3>
          <ul>
            <li v-for="m in list" :key="m.id"><button type="button" class="pick" :aria-current="m.id === current ? 'true' : null" @click="$emit('pick', m.id)">
              <span class="grow"><b>{{ m.id }}</b><span v-if="m.label && m.label !== m.id" class="sub">{{ m.label }}</span></span><span v-if="name" class="sub">{{ L.pick.kinds[m.category] || L.pick.kinds.other }}</span><icon v-if="m.id === current" name="check" :size="20" />
            </button></li>
          </ul>
        </template></div>
      </template>
    </pop>`,
};
