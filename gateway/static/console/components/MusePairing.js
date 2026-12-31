// The connection to Meta Muse: its state, bringing in the pairing file, undoing the pairing, and which conversation is used
import { computed, onMounted, reactive, ref } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { Pop } from "./Pop.js";
import { Switch } from "./Switch.js";

const W = L.models.muse;
const OWN_TALK = "watchbot-wearable";
export const museState = (s) => W.states[s.state] || (s.connected ? W.states.connected : W.states.unpaired);
export const museFails = (s) => ["auth_error", "error"].includes(s.state);

export const MusePairing = {
  components: { Pop, SwitchButton: Switch },
  props: { model: { type: Object, required: true }, form: { type: Object, required: true }, save: { type: Function, required: true } },
  setup(props) {
    const now = computed(() => store.muse || {});
    const state = computed(() => museState(now.value)), bad = computed(() => museFails(now.value));
    const about = computed(() => {
      const s = now.value;
      if (!s.paired) return W.unpairedWhy;
      return [s.muse_name && W.who(s.muse_name), s.username && W.account(s.username), (s.vm_name || s.vm_id) && W.machine(s.vm_name || s.vm_id), s.has_sdk_token ? W.token(s.sdk_token_masked) : W.noToken].filter(Boolean).join(L.sep);
    });
    const look = () => api("/api/muse/status").then((d) => { if (d.status) store.muse = d.status; }, () => {}); // no message says that it has connected
    onMounted(look);

    const f = reactive({ open: false, text: "", token: "", file: "", problem: "", busy: false });
    const openImport = () => Object.assign(f, { open: true, text: "", token: "", file: "", problem: "" });
    async function takeFile(event) {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (!file) return;
      try { f.text = await file.text(); f.file = file.name; f.problem = ""; } catch (err) { f.problem = L.failed(err.message); }
    }
    async function bringIn() {
      const text = f.text.trim(), token = f.token.trim(), body = {};
      if (text) {
        try { body.bundle = JSON.parse(text); } catch (_) { /* told below */ }
        if (!body.bundle || typeof body.bundle !== "object" || Array.isArray(body.bundle)) { f.problem = W.notJson; return; }
      }
      if (token) body.sdk_token = token;
      if (!body.bundle && !token) { f.problem = W.nothing; return; }
      f.problem = "";
      f.busy = true;
      try {
        const d = await api("/api/muse/import-pairing", body);
        if (d.status) store.muse = d.status;
        f.open = false;
        toast(W.imported);
        setTimeout(look, 2500);
      } catch (err) { f.problem = L.failed(err.message); }
      f.busy = false;
    }
    async function undo() {
      if (!(await ask({ title: W.undoTitle, text: W.undoText, yes: W.undo }))) return;
      const d = await attempt(() => api("/api/muse/pairing", undefined, "DELETE"));
      if (d?.status) { store.muse = d.status; toast(W.undone); }
    }
    const own = computed(() => !!props.model.muse_session_id);
    const chooseTalk = async (event) => {
      const { target } = event, { id } = props.model;
      if (!(await props.save({ muse_session_id: target.value === "own" ? OWN_TALK : "" }, id, ["muse_session_id"]))) target.value = own.value ? "own" : "app";
    };
    return { L, W, now, state, bad, about, look, f, openImport, takeFile, bringIn, undo, own, chooseTalk };
  },
  template: /* html */ `
    <div class="row"><span class="grow"><span>{{ W.link }}<b :class="['kind', { 'is-warn': bad }]">{{ state }}</b></span><span class="sub">{{ about }}</span><span v-if="now.last_error" class="sub bad">{{ now.last_error }}</span></span><button type="button" class="icon-btn" :aria-label="W.look" :title="W.look" @click="look"><icon name="refresh" :size="20" /></button></div>
    <div class="row actions"><button v-if="now.paired" type="button" class="btn danger" @click="undo">{{ W.undo }}</button><button type="button" class="btn soft" @click="openImport">{{ now.paired ? W.importAgain : W.import }}</button></div>
    <label class="row"><span class="grow">{{ W.talk }}</span><select :value="own ? 'own' : 'app'" @change="chooseTalk"><option value="app">{{ W.talkApp }}</option><option value="own">{{ W.talkOwn }}</option></select></label>
    <label v-if="own" class="row is-wide"><span class="grow">{{ W.talkName }}<span class="sub">{{ W.talkNameWhy }}</span></span><input type="text" maxlength="120" v-model="form.muse_session_id" /></label>
    <div class="row"><span class="grow">{{ W.short }}<span class="sub">{{ W.shortWhy }}</span></span><switch-button :model-value="model.muse_wearable_hint !== false" :label="W.short" @update:model-value="save({ muse_wearable_hint: $event })" /></div>
    <label class="row"><span class="grow">{{ W.sentences }}<span class="sub">{{ W.sentencesWhy }}</span></span><input class="num" type="number" min="0" max="20" v-model.number="form.muse_max_spoken_sentences" /></label>
    <pop v-if="f.open" v-slot="{ close }" :title="W.importTitle" :keep="!!f.text || !!f.token" @close="f.open = false">
      <form @submit.prevent="bringIn">
        <p class="sub">{{ W.importHow }}</p>
        <label class="btn soft"><input type="file" accept=".json,application/json" class="sr-only" @change="takeFile" />{{ f.file || W.file }}</label>
        <label><span>{{ W.paste }}</span><textarea class="input code" rows="5" autocomplete="off" spellcheck="false" v-model="f.text"></textarea></label>
        <label><span>{{ W.sdk }}</span><input type="password" class="input" autocomplete="off" placeholder="mgst_…" v-model="f.token" /><span class="sub tip">{{ W.sdkWhy }}</span></label>
        <p v-if="f.problem" class="bad" role="alert">{{ f.problem }}</p>
        <footer><button type="button" class="btn" :disabled="f.busy" @click="close">{{ L.word.cancel }}</button><button class="btn fill" :disabled="f.busy">{{ W.go }}</button></footer>
      </form>
    </pop>`,
};
