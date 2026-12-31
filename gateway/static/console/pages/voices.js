// Settings -> 聲線: per-language voice settings, reference audio, audition, and backup voice selection.
import { computed, onBeforeUnmount, onDeactivated, reactive, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, copyText, toast } from "../api.js";
import { LanguageMenu } from "../components/LanguageMenu.js";
import { SaveBar } from "../components/SaveBar.js";
import { SideList } from "../components/SideList.js";
import { UsedBy } from "../components/UsedBy.js";
import { VoicePick } from "../components/VoicePick.js";
import { VoiceSource } from "../components/VoiceSource.js";
import { forget, forgetGone, hasDraft, settled, typedOf, useDraft } from "../draft.js";
import { L, spoken } from "../lang/index.js";
import { PRESET_VOICES, groupFor, modelById, profileById, store, voiceById, voiceServiceOf } from "../store.js";
import { convertFileTo24kMonoWav, fetchVoiceTestWav, uploadRefWav, wavSeconds } from "../wav.js";
import { VoiceNew } from "./voiceNew.js";

const W = L.settings.voicesPage;
const LANG_FIELDS = ["instruct", "ref_text", "openai_voice", "backup_voice"];
const LANGS = Object.keys(L.chat.languages);
const DRAFT_FIELDS = ["name", ...LANGS.flatMap((l) => LANG_FIELDS.map((k) => `${l}.${k}`))];

function slotOf(vp, l) {
  return vp?.languages?.[l] || {
    source: l === "zh" ? vp?.tts_mode || "voice_design" : "",
    instruct: "", ref_audio_file: "", ref_text: "",
    preset_voice: PRESET_VOICES[l],
    openai_voice: "", backup_voice: "", has_ref_audio: false, ref_audio_size: 0,
  };
}

const key = (id) => `voice:${id}`;
forgetGone(() => store.voices.map((x) => x.id), key); // also while another page is open

export const VoicesPart = {
  components: { LanguageMenu, SaveBar, SideList, UsedBy, VoiceNew, VoicePick, VoiceSource },
  setup() {
    const v = computed(() => voiceById(store.item) || store.voices[0] || null);
    const lang = ref(spoken), say = reactive({ ...W.sayDefault });
    const adding = ref(false), saving = ref(false), uploading = ref(false), testing = ref(""), adopting = ref(false);
    const picking = ref(""), sample = ref(null), playingKind = ref("");
    let player = null;

    const stopAudio = () => { if (player) { player.pause(); player.src = ""; player = null; } playingKind.value = ""; };
    const clearSample = () => {
      if (playingKind.value === "sample") stopAudio();
      if (sample.value?.url) URL.revokeObjectURL(sample.value.url);
      sample.value = null;
    };
    watch([() => v.value?.id, lang], () => { stopAudio(); clearSample(); picking.value = ""; }); // not for every message about the voices
    onDeactivated(stopAudio);
    onBeforeUnmount(() => { stopAudio(); clearSample(); });

    const saved = () => {
      const out = { name: v.value?.name || "" };
      for (const l of LANGS) {
        const s = slotOf(v.value, l);
        for (const k of LANG_FIELDS) out[`${l}.${k}`] = s[k] || "";
      }
      return out;
    };
    const { form, dirty, changes, discard, settle } = useDraft(() => key(v.value?.id || ""), saved, DRAFT_FIELDS);

    const users = (vp) => (vp?.used_by || []).map((u) => profileById(u.id)).filter(Boolean);
    const refProfile = computed(() => { const list = users(v.value); return list.find((p) => p.id === store.activeId) || list[0] || null; });
    const refModel = computed(() => (refProfile.value ? modelById(refProfile.value.model_profile_id) : null));
    const providerId = computed(() => voiceServiceOf(refModel.value));
    // Nobody uses it: the page goes by the shared service, so the audition has to use that one too
    const testProfile = computed(() => refProfile.value || store.profiles.find((p) => ["shared_omlx", "gemini_live"].includes(modelById(p.model_profile_id)?.voice_pipeline)) || null);
    const providerMeta = computed(() => store.voiceProviders.find((p) => p.id === providerId.value) || null);

    const curSlot = computed(() => slotOf(v.value, lang.value));
    const curSource = computed(() => curSlot.value.source || "");
    const used = computed(() => groupFor(v.value, lang.value)), usedSource = computed(() => slotOf(v.value, used.value).source);

    const hasBackup = computed(() => (store.config.backup_voice_provider || "none") !== "none");
    const canPickPrimary = computed(() => providerId.value === "openai_audio");
    const canPickBackup = computed(() => store.config.backup_voice_provider === "openai_audio");
    const voicePickReq = computed(() => {
      if (picking.value === "backup") return { target: "backup" };
      const customUrl = refModel.value?.voice_pipeline === "openai_audio" ? (refModel.value.voice_tts_base_url || refModel.value.voice_base_url || "") : "";
      return { target: "primary", ...(customUrl ? { base_url: customUrl } : {}) };
    });
    const pickingCurrent = computed(() => form[`${lang.value}.${picking.value === "backup" ? "backup_voice" : "openai_voice"}`] || "");

    const subOf = (vp) => {
      const label = W.sourceList([...new Set(LANGS.map((l) => slotOf(vp, l).source).filter(Boolean))].map((id) => W.sources[id]?.[0] || id));
      return vp.used_by?.length ? label : `${label}${L.sep}${W.unused}`;
    };
    const rows = computed(() => store.voices.map((vp) => ({ id: vp.id, name: vp.name, sub: subOf(vp), users: users(vp), also: (vp.used_by || []).map((u) => u.name).join(" ") })));
    const deleteWhy = computed(() => {
      const u = v.value?.used_by || [];
      return !u.length ? "" : u.length < 3 ? W.deleteBlockedNames(u.map((x) => x.name).join(L.and)) : W.deleteBlockedCount(u.length);
    });

    async function postPatch(vpId, patch, quiet = false) {
      return !!(await attempt(async () => {
        const d = await api(`/api/voice-profiles/${encodeURIComponent(vpId)}`, patch);
        if (Array.isArray(d.voice_profiles)) store.voices = d.voice_profiles;
        if (!quiet) toast(W.saved);
        return d;
      }));
    }

    const chooseSource = (id) => v.value && postPatch(v.value.id, { languages: { [lang.value]: { source: id } } });
    const choosePreset = (id) => v.value && postPatch(v.value.id, { languages: { [lang.value]: { preset_voice: id } } });

    async function saveAll(quiet = false) {
      if (!v.value) return false;
      const diff = changes(), keys = Object.keys(diff);
      if (!keys.length) return true;
      const patch = {};
      if ("name" in diff) {
        if (!diff.name.trim()) { toast(W.nameEmpty, true); return false; }
        patch.name = diff.name.trim();
      }
      for (const k of keys) {
        const dot = k.indexOf(".");
        if (dot < 0) continue;
        const l = k.slice(0, dot), field = k.slice(dot + 1);
        patch.languages = patch.languages || {};
        patch.languages[l] = { ...(patch.languages[l] || {}), [field]: (diff[k] || "").trim() };
      }
      const targetId = v.value.id;
      saving.value = true;
      const ok = await postPatch(targetId, patch, quiet);
      saving.value = false;
      if (ok) settled(key(targetId), diff);
      return ok;
    }

    async function onPickedVoice(voiceId) {
      const field = picking.value === "backup" ? "backup_voice" : "openai_voice", targetLang = lang.value;
      picking.value = "";
      if (!v.value) return;
      const { id } = v.value, typed = typedOf(key(id), [`${targetLang}.${field}`]); // it takes the place of what was typed there
      if (await postPatch(id, { languages: { [targetLang]: { [field]: voiceId } } })) settled(key(id), typed);
    }

    function playUrl(url, kind) {
      if (playingKind.value === kind) { stopAudio(); return; }
      stopAudio();
      const audio = new Audio(url);
      player = audio;
      playingKind.value = kind;
      audio.onended = () => { if (player === audio) stopAudio(); };
      audio.onerror = () => { if (player === audio) { stopAudio(); toast(L.failed(L.noAnswer), true); } };
      audio.play().catch(() => { if (player === audio) playingKind.value = ""; });
    }
    const playRef = () => v.value && playUrl(`/api/voice-profiles/${encodeURIComponent(v.value.id)}/ref-audio?lang=${lang.value}&t=${Date.now()}`, "ref");
    const playSample = () => sample.value?.url && playUrl(sample.value.url, "sample");

    async function uploadRef(file) {
      if (!v.value) return;
      const targetId = v.value.id, targetLang = lang.value;
      if (curSlot.value.has_ref_audio && !(await ask({ title: W.replaceAskTitle(L.chat.languages[targetLang]), text: W.replaceAskText, yes: W.replaceAskYes }))) return;
      const field = `${targetLang}.ref_text`, isNew = !curSlot.value.has_ref_audio, typed = (changes()[field] || "").trim();
      uploading.value = true;
      try {
        let conv;
        try { conv = await convertFileTo24kMonoWav(file); }
        catch (_) { toast(W.decodeFailed, true); return; }
        const data = await uploadRefWav(targetId, targetLang, conv.blob, `${targetId}_ref.wav`);
        const autoText = data.auto_ref_text || "";
        const keep = typed && (isNew || !autoText); // typed for this recording: it knows better than the recognition
        if (!keep && v.value?.id === targetId) { form[field] = autoText; settle(); }
        const sec = conv.durationSec.toFixed(1);
        toast(keep ? W.uploadedKept(sec, conv.trimmed) : autoText ? W.uploadedWithAsr(sec, conv.trimmed) : W.uploadedNeedText(sec, conv.trimmed));
      } catch (err) { toast(L.failed(err.message), true); }
      finally { uploading.value = false; }
    }

    async function clearRef() {
      if (!v.value) return;
      const targetId = v.value.id, targetLang = lang.value;
      if (!(await ask({ title: W.clearRefTitle(L.chat.languages[targetLang]), text: W.clearRefText, yes: L.word.clear }))) return;
      stopAudio();
      await attempt(async () => {
        const d = await api(`/api/voice-profiles/${encodeURIComponent(targetId)}/ref-audio?lang=${targetLang}`, undefined, "DELETE");
        if (Array.isArray(d.voice_profiles)) store.voices = d.voice_profiles;
        if (v.value?.id === targetId) { form[`${targetLang}.ref_text`] = ""; settle(); }
        toast(W.clearedRef(L.chat.languages[targetLang]));
      });
    }

    async function runTest(target) {
      if (!v.value) return;
      const targetId = v.value.id, targetLang = lang.value;
      if (dirty.value && !(await saveAll(true))) return;
      const text = (say[targetLang] || "").trim() || W.sayDefault[targetLang];
      testing.value = target;
      clearSample();
      try {
        const blob = await fetchVoiceTestWav(targetId, { text, lang: targetLang, profile_id: testProfile.value?.id || store.activeId, target });
        if (v.value?.id !== targetId || lang.value !== targetLang) return;
        const url = URL.createObjectURL(blob);
        sample.value = { blob, url, text, lang: targetLang, vpId: targetId, sec: wavSeconds(Math.max(0, blob.size - 44)) };
        playUrl(url, "sample");
      } catch (err) { toast(L.failed(err.message), true); }
      finally { testing.value = ""; }
    }

    async function adoptSample() {
      const s = sample.value;
      if (!s || !v.value || s.vpId !== v.value.id) return;
      if (slotOf(v.value, s.lang).has_ref_audio && !(await ask({ title: W.replaceAskTitle(L.chat.languages[s.lang]), text: W.replaceAskText, yes: W.replaceAskYes }))) return;
      adopting.value = true;
      try {
        await uploadRefWav(s.vpId, s.lang, s.blob, `${s.vpId}_anchor_${s.lang}.wav`); // upload first so auto-ASR never overwrites ref_text
        if (!(await postPatch(s.vpId, { languages: { [s.lang]: { source: "voice_clone", ref_text: s.text } } }, true))) return;
        if (v.value?.id === s.vpId) { form[`${s.lang}.ref_text`] = s.text; settle(); }
        clearSample();
        toast(W.adopted);
      } catch (err) { toast(L.failed(err.message), true); }
      finally { adopting.value = false; }
    }

    const copyId = async () => { if (v.value && (await copyText(v.value.id))) toast(L.word.copied); };
    const onCreated = (vp) => { adding.value = false; location.hash = `#settings/voices/${encodeURIComponent(vp.id)}`; };
    async function removeVoice() {
      if (!v.value || v.value.used_by?.length) return;
      const target = v.value;
      if (!(await ask({ title: W.deleteAskTitle(target.name), text: W.deleteAskText, yes: L.word.remove }))) return;
      await attempt(async () => {
        const d = await api(`/api/voice-profiles/${encodeURIComponent(target.id)}`, undefined, "DELETE");
        forget(key(target.id)); // by its own name: the page may show another voice by now
        if (Array.isArray(d.voice_profiles)) store.voices = d.voice_profiles;
        location.hash = "#settings/voices";
        toast(W.deleted(target.name));
      });
    }

    return {
      L, W, store, v, lang, say, adding, saving, uploading, testing, adopting, picking, sample, playingKind,
      form, dirty, discard, users, providerId, providerMeta, curSlot, used, usedSource, curSource, hasBackup,
      canPickPrimary, canPickBackup, voicePickReq, pickingCurrent, rows, deleteWhy, hasDraft,
      chooseSource, choosePreset, saveAll, onPickedVoice, playRef, playSample, uploadRef, clearRef,
      runTest, adoptSample, copyId, onCreated, removeVoice,
    };
  },
  template: /* html */ `
    <section>
      <side-list back :title="L.settings.voices" :add="W.add" :items="rows" :current="v?.id" :to="(id) => '#settings/voices/' + encodeURIComponent(id)" @add="adding = true">
        <template #row="{ item }">
          <span class="mark"><icon name="wave" :size="20" /></span>
          <span class="grow">
            <span class="top"><b>{{ item.name }}</b><i v-if="hasDraft('voice:' + item.id)" class="dot" role="img" :aria-label="L.shared.unsaved" :title="L.shared.unsaved"></i></span>
            <span class="top"><span class="sub">{{ item.sub }}</span><used-by v-if="item.users.length" small :profiles="item.users" /></span>
          </span>
        </template>
      </side-list>
      <main class="main">
        <div v-if="!v" class="blank"><icon name="wave" :size="44" /><p>{{ W.empty }}</p><button type="button" class="btn fill" @click="adding = true"><icon name="plus" :size="20" />{{ W.add }}</button></div>
        <div v-else class="main-in" :key="v.id">
          <header class="head">
            <div class="title"><h2>{{ v.name }}</h2><used-by :profiles="users(v)" :what="v.name" /></div>
            <language-menu :value="lang" :options="L.chat.languages" :label="W.langGroup" @pick="lang = $event" />
          </header>
          <div class="columns">
            <voice-source :lang="lang" :source="curSource" :used="used" :used-source="usedSource" :slot="curSlot" :form="form" :provider-id="providerId" :provider-meta="providerMeta" :playing-ref="playingKind === 'ref'" :uploading="uploading" :can-pick-primary="canPickPrimary" @choose-source="chooseSource" @choose-preset="choosePreset" @play-ref="playRef" @clear-ref="clearRef" @upload-ref="uploadRef" @pick-openai="picking = 'primary'" />
            <div>
              <section class="group">
                <h3>{{ W.testTitle }}</h3>
                <div class="rows"><div class="pad">
                  <textarea class="input" rows="3" v-model="say[lang]" :aria-label="W.sayLabel"></textarea>
                  <div class="chips">
                    <button type="button" class="btn fill" :disabled="!!testing || providerId === 'none'" @click="runTest('primary')"><icon name="play" :size="18" />{{ testing === 'primary' ? W.testing : W.testPrimary }}</button>
                    <button v-if="hasBackup" type="button" class="btn" :disabled="!!testing" @click="runTest('backup')">{{ testing === 'backup' ? W.testing : W.testBackup }}</button>
                  </div>
                  <div v-if="sample" class="row sample-row">
                    <button type="button" class="icon-btn" :aria-label="playingKind === 'sample' ? W.stopPlay : W.playSample" @click="playSample"><icon :name="playingKind === 'sample' ? 'stop' : 'play'" /></button>
                    <span class="grow">{{ W.latestSample }}<span class="sub">{{ W.approxSec(sample.sec) }}</span></span>
                    <button type="button" class="btn soft" :disabled="adopting" @click="adoptSample">{{ adopting ? W.adopting : W.adopt }}</button>
                  </div>
                </div></div>
                <p v-if="providerId === 'none'" class="sub">{{ W.noVoiceService }} <a href="#settings/voice">{{ W.goVoiceSettings }}</a></p>
              </section>
              <section class="group">
                <h3>{{ W.otherServicesTitle }}</h3>
                <div class="rows">
                  <div class="row is-wide"><label class="grow" :for="'vp-oai-' + lang">{{ W.openaiVoice }}</label><input :id="'vp-oai-' + lang" type="text" :placeholder="W.serviceDefault" v-model="form[lang + '.openai_voice']" /><button v-if="canPickPrimary" type="button" class="btn soft" @click="picking = 'primary'">{{ L.pick.open }}</button></div>
                  <div class="row is-wide"><label class="grow" :for="'vp-bk-' + lang">{{ W.backupVoice }}</label><input :id="'vp-bk-' + lang" type="text" :placeholder="W.serviceDefault" v-model="form[lang + '.backup_voice']" /><button v-if="canPickBackup" type="button" class="btn soft" @click="picking = 'backup'">{{ L.pick.open }}</button></div>
                </div>
                <p class="sub">{{ W.otherServicesNote }}</p>
              </section>
              <section class="group">
                <h3>{{ W.otherTitle }}</h3>
                <div class="rows">
                  <label class="row"><span class="grow">{{ W.nameLabel }}</span><input type="text" maxlength="24" v-model="form.name" /></label>
                  <div class="row"><span class="grow">{{ W.idLabel }}</span><button type="button" class="btn id-copy" @click="copyId"><code>{{ v.id }}</code><icon name="copy" :size="18" /></button></div>
                  <div class="row"><span class="grow">{{ W.deleteLabel }}<span v-if="deleteWhy" class="sub">{{ deleteWhy }}</span></span><button type="button" class="btn danger" :disabled="!!deleteWhy" @click="removeVoice">{{ L.word.remove }}</button></div>
                </div>
              </section>
            </div>
          </div>
          <save-bar :dirty="dirty" :busy="saving" @save="saveAll(false)" @discard="discard" />
        </div>
      </main>
      <voice-new v-if="adding" @created="onCreated" @close="adding = false" />
      <voice-pick v-if="picking" :request="voicePickReq" :current="pickingCurrent" :title="W.pickVoiceTitle" @pick="onPickedVoice" @close="picking = ''" />
    </section>`,
};
