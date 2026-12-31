// Two boxes for a new password, used on the first visit and in the settings (C-27)
import { onMounted, ref } from "../../vendor/vue.js";
import { api } from "../api.js";
import { L } from "../lang/index.js";

const W = L.password;

export const NewPassword = {
  props: { later: { type: String, default: "" } },
  emits: ["done", "later"],
  setup(props, { emit }) {
    const one = ref(""), two = ref(""), problem = ref(""), busy = ref(false), field = ref(null);
    onMounted(() => field.value?.focus());
    async function go() {
      if (!one.value.trim()) { problem.value = W.empty; return; }
      if (one.value !== two.value) { problem.value = W.different; return; }
      busy.value = true;
      try { emit("done", await api("/api/auth/password", { password: one.value })); } catch (err) { problem.value = err.message; }
      busy.value = false;
    }
    return { L, W, one, two, problem, busy, field, go };
  },
  template: /* html */ `
    <form class="new-password" @submit.prevent="go">
      <label><b>{{ W.one }}</b><input ref="field" v-model="one" class="input" type="password" autocomplete="new-password" /><span class="sub">{{ W.rule }}</span></label>
      <label><b>{{ W.two }}</b><input v-model="two" class="input" type="password" autocomplete="new-password" /></label>
      <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
      <div class="acts"><button v-if="later" type="button" class="btn" @click="$emit('later')">{{ later }}</button><button class="btn fill" :disabled="busy">{{ W.save }}</button></div>
    </form>`,
};
