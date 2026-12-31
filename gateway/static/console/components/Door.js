// Signing in, or how to set the first key when the gateway has none
import { onMounted, ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { enter, login } from "../link.js";
import { store } from "../store.js";
import { NewPassword } from "./NewPassword.js";

export const Door = {
  components: { NewPassword },
  setup() {
    const token = ref(""), problem = ref(""), busy = ref(false), field = ref(null), inside = ref(false);
    onMounted(() => field.value?.focus());
    async function go() {
      if (!token.value.trim()) { problem.value = store.passwordSet ? L.login.emptyPassword : L.login.empty; return; }
      busy.value = true;
      try {
        await login(token.value.trim());
        if (store.keyInLog && !store.passwordSet) inside.value = true; // the key from the log is not for every day
        else enter();
      } catch (err) { problem.value = err.status === 401 ? (store.passwordSet ? L.login.wrongPassword : L.login.wrong) : err.message; }
      busy.value = false;
    }
    return { L, store, token, problem, busy, field, inside, go, enter, reload: () => location.reload() };
  },
  template: /* html */ `
    <main class="door">
      <div v-if="inside" class="door-card">
        <img src="/static/icon-192.png" alt="" />
        <h1>{{ L.password.first }}</h1>
        <p>{{ L.password.firstWhy }}</p>
        <new-password :later="L.password.later" @done="enter" @later="enter" />
      </div>
      <form v-else-if="store.link === 'login'" class="door-card" @submit.prevent="go">
        <img src="/static/icon-192.png" alt="" />
        <h1>{{ L.login.title }}</h1>
        <p>{{ store.passwordSet ? L.login.textPassword : L.login.text }}</p>
        <p v-if="store.keyInLog && !store.passwordSet">{{ L.login.inLog }}<code>docker compose logs watchbot-gateway</code></p>
        <label><b>{{ store.passwordSet ? L.login.labelPassword : L.login.label }}</b><input ref="field" v-model="token" class="input" type="password" autocomplete="current-password" /></label>
        <p v-if="problem" class="bad" role="alert">{{ problem }}</p>
        <button class="btn fill" :disabled="busy">{{ L.login.go }}</button>
      </form>
      <div v-else class="door-card">
        <img src="/static/icon-192.png" alt="" />
        <h1>{{ L.login.setupTitle }}</h1>
        <p>{{ L.login.setupText }}</p>
        <ul><li v-for="[name, text, code] in L.login.ways" :key="name"><b>{{ name }}</b><br />{{ text }}<code>{{ code }}</code></li></ul>
        <button type="button" class="btn fill" @click="reload">{{ L.login.reload }}</button>
      </div>
    </main>`,
};
