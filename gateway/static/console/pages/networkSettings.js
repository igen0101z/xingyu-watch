// 手錶與外網設定 (C-13 stage 3): LAN URLs, public URL, access token, sync to watch, watch telemetry.
import { computed, onActivated, onMounted, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, copyText, toast } from "../api.js";
import { NewPassword } from "../components/NewPassword.js";
import { Pop } from "../components/Pop.js";
import { Switch } from "../components/Switch.js";
import { WatchPairingCard } from "../components/WatchPairingCard.js";
import { settled, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { watchUrls } from "../services.js";
import { store, watchNow } from "../store.js";

const W = L.settings.networkPage;
const FIELDS = ["watchbot_public_url", "watchbot_access_token"];

export const NetworkSettings = {
  components: { NewPassword, Pop, SwitchButton: Switch, WatchPairingCard },
  setup() {
    const cfg = computed(() => store.config || {});
    const lanUrls = ref([]), noAddress = ref(""), loadingUrls = ref(true), busy = ref(""), freshToken = ref(""), syncNote = ref(null), typing = ref(false);

    const saved = () => ({
      watchbot_public_url: cfg.value.watchbot_public_url || "",
      watchbot_access_token: "",
    });
    const { form, dirty, changes, discard } = useDraft(() => "network", saved, FIELDS);

    async function loadHealth() {
      loadingUrls.value = true;
      try {
        const h = await api("/api/health");
        lanUrls.value = watchUrls((h.watch_ws_urls || []).filter((url) => url !== h.public_ws_url), location); // that one has a field of its own
        const port = location.protocol === "http:" ? location.port || "80" : "18765"; // behind https it is the port of the proxy
        noAddress.value = h.in_container && !lanUrls.value.length ? W.noAddress(port === "18765" ? "" : `:${port}`) : "";
      } catch (_) { /* keep previous */ }
      loadingUrls.value = false;
    }
    onMounted(loadHealth);
    onActivated(loadHealth);

    let saving = Promise.resolve();
    const saveImmediate = (patch) => {
      saving = saving.then(() => attempt(async () => { store.config = await api("/api/config", patch); toast(W.saved); }));
    };

    const hasToken = computed(() => !!cfg.value.access_token_enabled);
    const telemetryOn = computed(() => cfg.value.telemetry_enabled !== false);
    const proactiveOn = computed(() => cfg.value.telemetry_proactive_enabled !== false);
    const lanHosts = computed(() => lanUrls.value.map((u) => u.replace(/^wss?:\/\//, "").replace(/\/ws\/watch$/, "").replace(/:18765$/, "")));

    // A watch that is away when the key changes can never connect again: a key cannot be typed on it
    const mayReplaceKey = async () => !hasToken.value || ask({ title: W.replaceTitle, text: store.watchOn ? W.replaceNear : W.replaceAway, yes: W.replaceYes });

    async function saveForm() {
      const diff = changes();
      const patch = {};
      if ("watchbot_public_url" in diff) patch.watchbot_public_url = String(diff.watchbot_public_url || "").trim();
      if ("watchbot_access_token" in diff) {
        const tok = String(diff.watchbot_access_token || "").trim();
        if (tok) patch.watchbot_access_token = tok;
      }
      if (!Object.keys(patch).length) { discard(); return; }
      if (patch.watchbot_access_token && !(await mayReplaceKey())) return;
      busy.value = "save";
      const res = await attempt(() => api("/api/config", patch));
      if (res) {
        store.config = res;
        freshToken.value = "";
        settled("network", diff);
        toast(W.saved);
        loadHealth();
      }
      busy.value = "";
    }

    async function generateToken() {
      if (!(await mayReplaceKey())) return;
      busy.value = "gen";
      const res = await attempt(() => api("/api/auth/generate-token", {}));
      if (res?.ok) {
        if (res.config) store.config = res.config;
        freshToken.value = res.token || "";
        form.watchbot_access_token = "";
        toast(W.saved);
      }
      busy.value = "";
    }

    function passwordDone(res) {
      typing.value = false;
      if (res.config) store.config = res.config;
      if (res.new_key) freshToken.value = res.new_key; // there was none, and without one nobody else gets in
      toast(L.password.saved);
    }
    async function removePassword() {
      if (!(await ask({ title: L.password.removeTitle, text: L.password.removeText, yes: L.password.remove }))) return;
      const res = await attempt(() => api("/api/auth/password", { password: "" }));
      if (res) { store.config = res.config; toast(L.password.removed); }
    }

    async function clearToken() {
      if (!(await ask({ title: W.clearTitle, text: W.clearText, yes: W.clearYes }))) return;
      busy.value = "clear";
      const res = await attempt(() => api("/api/config", { watchbot_access_token: "" }));
      if (res) {
        store.config = res;
        freshToken.value = "";
        form.watchbot_access_token = "";
        toast(W.cleared);
      }
      busy.value = "";
    }

    async function pushWatch() {
      const sent = changes(), typedTok = String(form.watchbot_access_token || "").trim();
      if (typedTok && !(await mayReplaceKey())) return;
      busy.value = "sync";
      syncNote.value = null;
      const remoteUrl = String(form.watchbot_public_url || "").trim();
      if (typedTok) {
        const patch = { watchbot_access_token: typedTok };
        if (remoteUrl) patch.watchbot_public_url = remoteUrl; // both or neither: with a wrong address the watch would not hear of the new key
        const savedTok = await attempt(() => api("/api/config", patch));
        if (!savedTok) { busy.value = ""; return; }
        store.config = savedTok;
        settled("network", remoteUrl ? sent : { watchbot_access_token: sent.watchbot_access_token });
        toast(W.saved); // whatever becomes of the watch
      }
      try {
        const res = await api("/api/remote/push-watch", { remote_url: remoteUrl });
        if (!res.ok) throw new Error(res.error || L.noAnswer);
        if (remoteUrl) settled("network", sent);
        if (res.watch_count > 0) syncNote.value = { good: true, text: W.syncOk(res.watch_count, !!res.token_synced) };
        else syncNote.value = { text: W.syncNoWatch };
        loadHealth();
      } catch (err) {
        syncNote.value = { bad: true, text: L.failed(err.message) };
      }
      busy.value = "";
    }

    watch(() => store.watchOn, (on) => { if (on && !syncNote.value?.good) syncNote.value = null; }); // "no watch" is no longer true

    const copy = async (val) => { if (await copyText(val)) toast(L.word.copied); };

    return {
      L, watchNow, W, cfg, store, form, dirty, discard, lanUrls, lanHosts, noAddress, loadingUrls, busy, freshToken, syncNote,
      hasToken, telemetryOn, proactiveOn, saveImmediate, saveForm, generateToken, clearToken, typing, passwordDone, removePassword, pushWatch, copy,
    };
  },
  template: /* html */ `
    <div class="main-in">
      <header class="head"><h2>{{ W.title }}</h2></header>
      <div class="columns">
        <div>
          <watch-pairing-card :lan-hosts="lanHosts" :no-address="noAddress" />
          <pop v-if="typing" :title="cfg.console_password_set ? L.password.change : L.password.set" @close="typing = false">
            <p class="sub" style="margin: -8px 0 14px">{{ L.password.others }}</p>
            <new-password @done="passwordDone" />
          </pop>

          <section class="group net-form">
            <h3>{{ W.linkGroup }}</h3>
            <div class="rows">
              <div class="row">
                <span class="grow">{{ L.password.title }}<span class="sub">{{ cfg.console_password_set ? L.password.isSet : L.password.unset }}</span></span>
                <button v-if="cfg.console_password_set" type="button" class="btn danger" @click="removePassword">{{ L.password.remove }}</button>
                <button type="button" class="btn soft" @click="typing = true">{{ cfg.console_password_set ? L.password.change : L.password.set }}</button>
              </div>
              <div class="row">
                <span class="grow">{{ W.lanUrls }}<span class="sub">{{ noAddress || W.lanWhy }}</span></span>
                <span :class="['state', store.watchOn ? 'good' : 'sub']">{{ L.watch[watchNow] }}</span>
              </div>
              <p v-if="loadingUrls && !lanUrls.length" class="row sub">{{ W.loadingUrls }}</p>
              <button v-for="u in lanUrls" :key="u" type="button" class="row choice is-url" @click="copy(u)">
                <code>{{ u }}</code>
                <icon name="copy" :size="18" />
              </button>

              <label class="row is-wide">
                <span class="grow">{{ W.publicUrl }}<span class="sub">{{ W.publicUrlWhy }}</span></span>
                <input type="text" inputmode="url" :placeholder="W.publicUrlHint" v-model="form.watchbot_public_url" />
              </label>

              <div class="row is-wide">
                <label class="grow" for="net-token">{{ W.token }}<span class="sub">{{ hasToken ? W.tokenSet : W.tokenUnset }}</span></label>
                <input id="net-token" type="password" autocomplete="off" :placeholder="hasToken ? W.tokenHintSet : W.tokenHintUnset" v-model="form.watchbot_access_token" />
                <button type="button" class="btn soft" :disabled="!!busy" @click="generateToken">{{ busy === 'gen' ? W.generating : W.generate }}</button>
                <button v-if="hasToken && !store.inContainer" type="button" class="btn danger" :disabled="!!busy" @click="clearToken">{{ L.word.clear }}</button>
              </div>

              <div class="row actions">
                <span v-if="dirty" class="sub warn">{{ W.unsaved }}</span>
                <button v-if="dirty" type="button" class="btn" :disabled="!!busy" @click="discard">{{ L.word.discard }}</button>
                <button type="button" :class="['btn', dirty ? 'fill' : 'soft']" :disabled="!dirty || !!busy" @click="saveForm">{{ L.word.save }}</button>
              </div>
            </div>
            <p class="sub">{{ W.tokenWhy }}</p>

            <div v-if="freshToken" class="token-box" role="status">
              <p class="sub">{{ W.generatedNote }}</p>
              <div class="code-row">
                <code>{{ freshToken }}</code>
                <button type="button" class="btn soft" @click="copy(freshToken)"><icon name="copy" :size="18" />{{ L.word.copy }}</button>
              </div>
            </div>
          </section>

          <section class="group net-form">
            <h3>{{ W.syncGroup }}</h3>
            <div class="rows">
              <div class="row">
                <span class="grow">{{ W.syncTitle }}<span class="sub">{{ W.syncWhy }}</span></span>
                <button type="button" class="btn fill" :disabled="!!busy" @click="pushWatch">
                  <icon name="watch" :size="18" />{{ busy === 'sync' ? W.syncing : W.syncBtn }}
                </button>
              </div>
            </div>
            <p v-if="syncNote" :class="['note', syncNote.good ? 'good' : syncNote.bad ? 'bad' : '']" role="status">{{ syncNote.text }}</p>
          </section>
        </div>

        <div>
          <section class="group net-form">
            <h3>{{ W.telemetryGroup }}</h3>
            <div class="rows">
              <div class="row">
                <span class="grow">{{ W.telemetryOn }}<span class="sub">{{ W.telemetryOnWhy }}</span></span>
                <switch-button :model-value="telemetryOn" :label="W.telemetryOn" @update:model-value="saveImmediate({ telemetry_enabled: $event })" />
              </div>
              <div class="row">
                <span class="grow">{{ W.telemetryProactive }}<span class="sub">{{ W.telemetryProactiveWhy }}</span></span>
                <switch-button :model-value="proactiveOn" :label="W.telemetryProactive" :disabled="!telemetryOn" @update:model-value="saveImmediate({ telemetry_proactive_enabled: $event })" />
              </div>
            </div>
          </section>
        </div>
      </div>
    </div>`,
};
