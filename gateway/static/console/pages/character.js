// 角色: who she is, which model and voice she uses, how close she feels, her name and her color
import { computed, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, toast } from "../api.js";
import { BOND_FIELDS, BondEditor, bondPiece, bondValues } from "../components/BondEditor.js";
import { Face } from "../components/Face.js";
import { RigPick } from "../components/RigPick.js";
import { SaveBar } from "../components/SaveBar.js";
import { SideList } from "../components/SideList.js";
import { Switch } from "../components/Switch.js";
import { forget, forgetGone, hasDraft, settled, typedOf, useDraft } from "../draft.js";
import { L } from "../lang/index.js";
import { noModelOf } from "../services.js";
import { borrowsVoice, drawingName, drawingOf, modelById, profileById, putProfile, store, takeLists, voiceServiceOf } from "../store.js";
import { CharacterNew } from "./characterNew.js";

const W = L.character;
const TEXT = ["name", "theme_color", "system_prompt"];
const EACH = ["called", "speaking"].flatMap((of) => Object.keys(L.chat.languages).map((l) => `${of}.${l}`)); // what she is called, and how she speaks, in each language

export const CharacterPage = {
  components: { BondEditor, CharacterNew, Face, RigPick, SaveBar, SideList, SwitchButton: Switch },
  setup() {
    // Without a name in the address it opens with the character in use, and then stays: the watch may choose another one meanwhile
    const wanted = ref("");
    watch([() => store.page, () => store.part], ([page, part]) => { if (page === "character" && part) wanted.value = part; }, { immediate: true });
    const p = computed(() => profileById(wanted.value) || profileById(store.activeId) || store.profiles[0] || null);
    watch(() => p.value?.id, (id) => {
      if (!id) return;
      wanted.value = id;
      if (store.page === "character" && store.part && store.part !== id) location.replace(`#character/${encodeURIComponent(id)}`); // she was deleted
    }, { immediate: true });

    const key = (id) => `character:${id}`;
    forgetGone(() => store.profiles.map((x) => x.id), key);
    const saved = () => ({ ...Object.fromEntries(TEXT.map((k) => [k, p.value?.[k] || (k === "theme_color" ? "#3b82f6" : "")])), ...Object.fromEntries(EACH.map((k) => { const [of, l] = k.split("."); return [k, p.value?.[of]?.[l] || ""]; })), ...bondValues(p.value) });
    const { form, dirty, changes, discard } = useDraft(() => key(p.value?.id || ""), saved, [...TEXT, ...EACH, ...BOND_FIELDS]);
    const typedIn = (fields) => fields.some((field) => field in changes());

    let line = Promise.resolve(); // one after another, so the last click wins
    function save(patch, done = W.saved, id = p.value.id, over = []) { // over: what is saved takes the place of what was typed there
      const typed = typedOf(key(id), over);
      return (line = line.then(async () => !!(await attempt(async () => {
        putProfile(await api(`/api/profiles/${encodeURIComponent(id)}`, patch));
        settled(key(id), typed);
        toast(done);
        return true;
      }))));
    }
    async function pick(event, field) { // a choice that could not be saved goes back to what is saved
      const { target } = event;
      if (!(await save({ [field]: target.value }))) target.value = p.value?.[field];
    }
    const drawing = computed(() => drawingOf(p.value)), choosing = ref(false);
    const pickRig = (id) => { if (store.rigs[id] ? id !== drawing.value : drawing.value) save({ avatar_id: id }); };
    const saving = ref(false);
    async function saveAll() {
      const diff = changes(), keys = Object.keys(diff), id = p.value.id, patch = {};
      if ("name" in diff && !diff.name.trim()) { toast(W.nameEmpty, true); return; }
      for (const k of keys) if (TEXT.includes(k)) patch[k] = diff[k].trim();
      for (const k of keys) if (EACH.includes(k)) { const [of, l] = k.split("."); (patch[of] ||= {})[l] = diff[k].trim(); }
      if (keys.some((k) => BOND_FIELDS.includes(k))) patch.bond = bondPiece(form, p.value);
      saving.value = true;
      const ok = await save(patch);
      saving.value = false;
      if (ok) settled(key(id), diff);
    }

    const model = computed(() => modelById(p.value?.model_profile_id));
    const modelMissing = computed(() => noModelOf(model.value, store.config));
    const muse = computed(() => p.value?.engine === "muse_bridge");
    const live = computed(() => model.value?.voice_pipeline === "gemini_live");
    const cannotCopy = computed(() => store.voiceProviders.find((s) => s.id === voiceServiceOf(model.value))?.capabilities?.voice_clone === false);
    const tools = computed(() => {
      const sum = p.value?.mcp_summary || {};
      return p.value?.mcp_enabled === false ? W.toolsOff : sum.tools_count ? W.toolsCount(sum.tools_count, sum.est_tokens || 0) : W.toolsNone;
    });
    const rows = computed(() => store.profiles.map((x) => ({ id: x.id, name: x.name, sub: modelById(x.model_profile_id)?.name || "", p: x })));
    const open = ref(false);

    const goTo = (hash, from) => { if (location.hash === from) location.hash = hash; }; // unless another page was opened while waiting
    const chat = () => attempt(async () => {
      const { id } = p.value, from = location.hash;
      if (id !== store.activeId) {
        await api(`/api/profiles/${encodeURIComponent(id)}/activate`, {});
        store.activeId = id; // the conversation must not open with the one before her
      }
      goTo("#chat", from);
    });
    async function resetPrompt() {
      const { id, has_character_default: own } = p.value;
      if (!(await ask({ title: own ? W.promptOriginalTitle : W.promptCommonTitle, text: W.promptResetText, yes: own ? W.promptOriginal : W.promptCommon }))) return;
      const typed = typedOf(key(id), ["system_prompt", ...EACH.filter((k) => k.startsWith("speaking."))]);
      await attempt(async () => {
        putProfile((await api(`/api/profiles/${encodeURIComponent(id)}/reset-prompt`, {})).profile);
        settled(key(id), typed);
        toast(own ? W.promptOriginalDone : W.promptCommonDone);
      });
    }
    const adding = ref(false);
    const created = (d) => { adding.value = false; location.hash = `#character/${encodeURIComponent(d.id)}`; };
    async function remove() {
      const { id, name } = p.value;
      const from = location.hash;
      const hers = await attempt(() => api(`/api/profiles/${encodeURIComponent(id)}/belongings`));
      if (!hers || location.hash !== from) return; // it took a while, and somebody else is open now
      const loses = Object.entries(W.removeLoses)
        .filter(([what]) => hers[what] || (what === "affection" && hers[what] === 0)) // 0 is a score, but no messages are nothing to lose
        .map(([what, [label, unit]]) => ({ label, unit, count: hers[what] }));
      if (!(await ask({ title: W.removeTitle(name), text: W.removeText(loses.length), loses, stays: W.removeStays, yes: L.word.remove }))) return;
      await attempt(async () => {
        const d = await api(`/api/profiles/${encodeURIComponent(id)}`, undefined, "DELETE");
        forget(key(id));
        takeLists(d);
        goTo("#character", from);
        toast(W.removed(name));
      });
    }
    return {
      L, W, BOND_FIELDS, borrowsVoice, store, p, form, dirty, discard, typedIn, key, hasDraft, save, pick, drawing, drawingName, choosing, pickRig, saveAll, saving, model, modelMissing, muse, live, cannotCopy, tools, rows, open,
      chat, resetPrompt, adding, created, remove,
    };
  },
  template: /* html */ `
    <section>
      <side-list :title="L.nav.character" :add="W.add" :items="rows" :current="p?.id" :to="(id) => '#character/' + encodeURIComponent(id)" @add="adding = true">
        <template #row="{ item }">
          <face :profile="item.p" :size="42" :class="{ 'is-now': item.id === store.activeId }" />
          <span class="grow"><span class="top"><b>{{ item.name }}</b><i v-if="hasDraft(key(item.id))" class="dot" role="img" :aria-label="L.shared.unsaved" :title="L.shared.unsaved"></i></span><span class="sub">{{ item.sub }}</span></span>
          <span v-if="item.id === store.activeId" class="tag">{{ W.inUse }}</span>
        </template>
      </side-list>
      <main class="main">
        <div v-if="p" class="main-in" :key="p.id">
          <header class="head">
            <div class="who-head"><face :profile="p" :size="68" /><h2>{{ p.name }}<span v-if="p.id === store.activeId" class="tag">{{ W.inUse }}</span><span v-else class="sub">{{ model?.name }}</span></h2></div>
            <button type="button" class="btn soft" @click="chat"><icon name="chat" :size="20" />{{ W.chat }}</button>
          </header>
          <div class="columns">
            <div>
              <section class="group">
                <h3>{{ W.uses }}</h3>
                <div class="rows">
                  <label class="row"><span class="grow">{{ W.language }}</span><select :value="p.language_mode" @change="pick($event, 'language_mode')"><option v-for="(name, id) in L.chat.languages" :key="id" :value="id">{{ name }}</option></select></label>
                  <label class="row"><span class="grow">{{ W.called(L.chat.languages[p.language_mode]) }}<span class="sub">{{ W.calledWhy }}</span></span><input :key="p.language_mode" type="text" maxlength="24" :placeholder="form.name" v-model="form['called.' + p.language_mode]" /></label>
                  <div class="row"><span class="grow"><label for="c-model">{{ W.model }}</label><a class="go" :href="'#settings/model/' + encodeURIComponent(p.model_profile_id)">{{ W.modelGo }}<icon name="next" :size="15" /></a></span><select id="c-model" :value="p.model_profile_id" @change="pick($event, 'model_profile_id')"><option v-for="m in store.models" :key="m.id" :value="m.id">{{ m.name }}</option></select></div>
                  <div class="row"><span class="grow"><label for="c-voice">{{ W.voice }}</label><a class="go" :href="'#settings/voices/' + encodeURIComponent(p.voice_profile_id)">{{ W.voiceGo }}<icon name="next" :size="15" /></a></span><select id="c-voice" :value="p.voice_profile_id" @change="pick($event, 'voice_profile_id')"><option v-for="v in store.voices" :key="v.id" :value="v.id">{{ v.name }}</option></select></div>
                  <div class="row"><span class="grow">{{ W.drawing.title }}<a class="go" :href="'#rig/' + encodeURIComponent(drawing)">{{ W.drawing.go }}<icon name="next" :size="15" /></a></span><button type="button" class="rig-now" aria-haspopup="dialog" :aria-label="W.drawing.pick" @click="choosing = true"><face :profile="p" :size="38" /><span>{{ drawing ? drawingName(drawing) : W.drawing.none }}</span><icon name="chevron" :size="15" /></button></div>
                  <div v-if="!muse" class="row"><span class="grow">{{ W.tools }}<a class="go" href="#tools">{{ tools }}<icon name="next" :size="15" /></a></span><switch-button :model-value="p.mcp_enabled !== false" :label="W.tools" @update:model-value="save({ mcp_enabled: $event })" /></div>
                </div>
                <p v-if="modelMissing" class="sub warn">{{ W.modelUnset(model.name) }}</p>
                <p v-if="live" class="sub">{{ W.live }}</p>
                <p v-else-if="cannotCopy" class="sub warn">{{ W.cannotCopy }}</p>
                <p v-else-if="borrowsVoice(p)" class="sub warn">{{ borrowsVoice(p) }}</p>
              </section>

              <p v-if="muse" class="note is-box">{{ W.muse }}</p>
              <template v-else>
                <section class="group">
                  <div class="group-head"><h3><label for="c-system_prompt">{{ W.prompt }}</label></h3><button type="button" class="btn" @click="resetPrompt">{{ p.has_character_default ? W.promptOriginal : W.promptCommon }}</button></div>
                  <textarea id="c-system_prompt" class="input long" v-model="form.system_prompt"></textarea>
                  <div class="rows">
                    <button type="button" class="row fold" :aria-expanded="open" @click="open = !open"><span class="grow">{{ W.speaking(L.chat.languages[p.language_mode]) }}<span class="sub">{{ p.speaking?.[p.language_mode] ? W.speakingOwn : W.speakingAsPersona }}</span></span><i v-if="typedIn(['speaking.' + p.language_mode])" class="dot" role="img" :aria-label="L.shared.unsaved" :title="L.shared.unsaved"></i><icon name="chevron" class="turn" /></button>
                    <div v-if="open" class="folded"><textarea :key="p.language_mode" class="input" rows="6" :aria-label="W.speaking(L.chat.languages[p.language_mode])" :placeholder="W.speakingEmpty" v-model="form['speaking.' + p.language_mode]"></textarea></div>
                  </div>
                </section>
              </template>
            </div>

            <div>
              <bond-editor v-if="!muse" :key="p.id" :profile="p" :form="form" :typed="typedIn(BOND_FIELDS)" :save="save" />
              <section class="group">
                <h3>{{ W.look }}</h3>
                <div class="rows">
                  <label class="row"><span class="grow">{{ W.name }}</span><input type="text" maxlength="20" v-model="form.name" /></label>
                  <label class="row"><span class="grow">{{ W.color }}</span><input type="color" class="swatch" v-model="form.theme_color" /></label>
                  <label class="row"><span class="grow">{{ W.purr }}</span><select :value="p.purr_style" @change="pick($event, 'purr_style')"><option v-for="(name, id) in W.purrs" :key="id" :value="id">{{ name }}</option></select></label>
                  <div class="row"><span class="grow">{{ W.remove }}<span class="sub">{{ W.removeKeeps }}</span></span><button type="button" class="btn danger" @click="remove">{{ L.word.remove }}</button></div>
                </div>
              </section>
            </div>
          </div>
          <save-bar :dirty="dirty" :busy="saving" @save="saveAll" @discard="discard" />
        </div>
        <div v-else-if="store.link === 'on'" class="blank"><icon name="character" :size="44" /><p>{{ L.chat.nobody }}</p><button type="button" class="btn fill" @click="adding = true"><icon name="plus" :size="20" />{{ W.add }}</button></div>
      </main>
      <rig-pick v-if="choosing" :now="drawing" @pick="pickRig" @close="choosing = false" />
      <character-new v-if="adding" @created="created" @close="adding = false" />
    </section>`,
};
