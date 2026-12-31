// Who uses a voice or a model. Faces are found faster than names in small grey letters.
// One line, however many there are: one or two with their names, more as faces and a number; a click shows them all.
import { computed, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { Face } from "./Face.js";
import { Pop } from "./Pop.js";

export const UsedBy = {
  components: { Face, Pop },
  props: {
    profiles: { type: Array, required: true },
    small: Boolean,
    what: { type: String, default: "" },
  },
  setup(props) {
    const open = ref(false);
    const few = computed(() => props.profiles.length < 3);
    const most = computed(() => (props.small ? 3 : 5));
    const faces = computed(() => {
      const limit = most.value;
      const cap = props.small ? limit : limit + 1;
      return props.profiles.slice(0, props.profiles.length > cap ? limit : props.profiles.length);
    });
    const names = computed(() => props.profiles.map((p) => p.name).join(L.and));
    const linkOf = (id) => `#character/${encodeURIComponent(id)}`;
    return { L, open, few, faces, names, linkOf };
  },
  template: /* html */ `
    <span v-if="small" class="faces-small" :title="names"><face v-for="p in faces" :key="p.id" :profile="p" :size="26" /><b v-if="profiles.length > faces.length">+{{ profiles.length - faces.length }}</b></span>
    <p v-else-if="!profiles.length" class="used-by sub">{{ L.usedBy.none }}</p>
    <div v-else-if="few" class="used-by">
      <a v-for="p in profiles" :key="p.id" :href="linkOf(p.id)"><face :profile="p" :size="32" /><span>{{ p.name }}</span></a><span class="sub">{{ L.usedBy.using }}</span>
    </div>
    <button v-else type="button" class="used-by is-many" @click="open = true"><span class="faces-big"><face v-for="p in faces" :key="p.id" :profile="p" :size="34" /></span><b>{{ L.usedBy.many(profiles.length) }}</b><icon name="next" :size="17" /></button>
    <pop v-if="open" :title="L.usedBy.dialogTitle(profiles.length, what)" @close="open = false">
      <div class="picks everyone">
        <a v-for="p in profiles" :key="p.id" class="pick" :href="linkOf(p.id)" @click="open = false"><face :profile="p" :size="42" /><b class="grow">{{ p.name }}</b><icon name="next" :size="18" /></a>
      </div>
    </pop>`,
};
