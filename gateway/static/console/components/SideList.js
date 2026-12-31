// The list on the left of voices, characters and models. With many entries there is a search field;
// on phones the entries are one long row, and a button opens all of them with its own search.
import { computed, nextTick, onMounted, ref, watch } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { Pop } from "./Pop.js";
import { ToSettings } from "./ToSettings.js";

const MANY = 8;

export const SideList = {
  components: { Pop, ToSettings },
  props: {
    title: { type: String, required: true },
    items: { type: Array, required: true },
    current: { type: String, default: "" },
    to: { type: Function, required: true },
    add: { type: String, default: "" },
    back: Boolean, // it belongs to the settings on every screen, not only on phones
  },
  emits: ["add"],
  setup(props, { emit }) {
    const query = ref(""), wanted = ref(""), all = ref(false), row = ref(null);
    const match = (words) => {
      const q = words.trim().toLowerCase();
      if (!q) return props.items;
      return props.items.filter((x) => `${x.name || ""} ${x.sub || ""} ${x.also || ""}`.toLowerCase().includes(q));
    };
    const found = computed(() => match(query.value));
    const foundAll = computed(() => match(wanted.value));
    const show = () => nextTick(() => row.value?.querySelector("[aria-current]")?.scrollIntoView({ block: "nearest", inline: "center" }));
    onMounted(show);
    const close = () => { all.value = false; wanted.value = ""; };
    watch(() => props.current, () => { close(); show(); });
    const addFromAll = () => { close(); emit("add"); };
    return { L, MANY, query, wanted, all, row, found, foundAll, close, addFromAll };
  },
  template: /* html */ `
    <aside class="list side">
      <to-settings :always="back" />
      <h1>{{ title }}</h1>
      <button type="button" class="icon-btn side-all" :aria-label="L.side.all(title)" @click="all = true"><icon name="list" /></button>
      <label v-if="items.length > MANY" class="side-find"><icon name="search" :size="18" /><input v-model="query" type="search" :placeholder="L.side.searchCount(items.length, title)" :aria-label="L.side.search(title)" /></label>
      <div ref="row" class="list-rows">
        <a v-for="x in found" :key="x.id" class="pick" :href="to(x.id)" :aria-current="current === x.id ? 'true' : null"><slot name="row" :item="x"></slot></a>
        <p v-if="items.length && !found.length" class="sub side-empty">{{ L.side.empty }}</p>
        <button v-if="add" type="button" class="pick" @click="$emit('add')"><span class="mark"><icon name="plus" :size="20" /></span><b class="grow">{{ add }}</b></button>
      </div>
      <pop v-if="all" :title="L.side.dialogTitle(title, items.length)" @close="close">
        <input v-if="items.length > MANY" v-model="wanted" class="input" type="search" :placeholder="L.side.search(title)" :aria-label="L.side.search(title)" style="margin-bottom: 10px" />
        <div class="picks everyone">
          <a v-for="x in foundAll" :key="x.id" class="pick" :href="to(x.id)" :aria-current="current === x.id ? 'true' : null" @click="close"><slot name="row" :item="x"></slot></a>
          <p v-if="items.length && !foundAll.length" class="sub side-empty">{{ L.side.empty }}</p>
          <button v-if="add" type="button" class="pick" @click="addFromAll"><span class="mark"><icon name="plus" :size="20" /></span><b class="grow">{{ add }}</b></button>
        </div>
      </pop>
    </aside>`,
};
