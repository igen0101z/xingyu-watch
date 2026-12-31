// The watch: which one it is, pairing with a 6-digit code (C-17), and replacing it by another one (C-34).
import { computed, onActivated, onMounted, onUnmounted, ref, watch } from "../../vendor/vue.js";
import { api, ask, attempt, copyText, toast } from "../api.js";
import { L } from "../lang/index.js";
import { applyWatches, pairingOf, store } from "../store.js";
import { whenExactly } from "../time.js";

const W = L.settings.networkPage.watchCard;

function fmtMmSs(sec) {
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

export const WatchPairingCard = {
  props: {
    lanHosts: { type: Array, default: () => [] },
    noAddress: { type: String, default: "" }, // why there is none
  },
  setup() {
    const busy = ref(""), codeInput = ref(""), lookupState = ref("idle"); // idle | loading | found | notfound
    const foundWatch = ref(null), expiredNotice = ref(false);
    const deadlineMs = ref(0), secondsLeft = ref(0);
    let timer = null, lookupSeq = 0;

    function syncCountdown(pairing) {
      const left = Math.ceil((pairing.until - Date.now()) / 1000);
      if (pairing.active && left > 0) {
        deadlineMs.value = pairing.until;
        secondsLeft.value = left;
        expiredNotice.value = false;
        ensureTimer();
      } else {
        deadlineMs.value = 0;
        secondsLeft.value = 0;
        stopTimer();
      }
    }

    function stopTimer() {
      if (timer !== null) { clearInterval(timer); timer = null; }
    }

    function ensureTimer() {
      if (timer !== null) return;
      timer = setInterval(() => {
        if (!deadlineMs.value) { stopTimer(); return; }
        const left = Math.max(0, Math.ceil((deadlineMs.value - Date.now()) / 1000));
        secondsLeft.value = left;
        if (left <= 0) {
          stopTimer();
          deadlineMs.value = 0;
          store.pairing = pairingOf(null);
          codeInput.value = "";
          foundWatch.value = null;
          lookupState.value = "idle";
          expiredNotice.value = true;
          loadWatches();
        }
      }, 500);
    }

    async function loadWatches() {
      try {
        applyWatches(await api("/api/watches"));
      } catch (_) { /* keep existing store state */ }
    }

    watch(() => store.pairing, (p) => syncCountdown(p), { immediate: true, deep: true });
    onMounted(loadWatches);
    onActivated(loadWatches);
    onUnmounted(stopTimer);

    const pairingActive = computed(() => !!store.pairing?.active && secondsLeft.value > 0);
    const timerText = computed(() => W.countdown(fmtMmSs(secondsLeft.value)));
    const cleanDigits = computed(() => String(codeInput.value || "").replace(/\D+/g, "").slice(0, 6));

    watch(cleanDigits, async (digits) => {
      lookupSeq += 1;
      const mySeq = lookupSeq;
      foundWatch.value = null;
      if (digits.length < 6 || !pairingActive.value) {
        lookupState.value = "idle";
        return;
      }
      lookupState.value = "loading";
      try {
        const res = await api("/api/watches/pairing/lookup", { code: digits });
        if (mySeq !== lookupSeq) return;
        foundWatch.value = res;
        lookupState.value = "found";
      } catch (_) {
        if (mySeq !== lookupSeq) return;
        foundWatch.value = null;
        lookupState.value = "notfound";
      }
    });

    async function startPairing() {
      busy.value = "start";
      expiredNotice.value = false;
      codeInput.value = "";
      foundWatch.value = null;
      lookupState.value = "idle";
      const res = await attempt(() => api("/api/watches/pairing", {}));
      if (res?.ok) {
        store.pairing = pairingOf({ active: true, expires_in: res.expires_in || 300 });
        syncCountdown(store.pairing);
      }
      busy.value = "";
    }

    async function cancelPairing() {
      busy.value = "cancel";
      if (await attempt(() => api("/api/watches/pairing", undefined, "DELETE"))) { // otherwise a watch can still be paired
        store.pairing = pairingOf(null);
        codeInput.value = "";
        foundWatch.value = null;
        lookupState.value = "idle";
        expiredNotice.value = false;
      }
      busy.value = "";
    }

    async function approve() {
      const digits = cleanDigits.value;
      if (digits.length !== 6) return;
      busy.value = "approve";
      const res = await attempt(() => api("/api/watches/pairing/approve", { code: digits }));
      if (res?.ok) {
        applyWatches(res);
        const name = res.watch?.name || foundWatch.value?.name || "";
        codeInput.value = "";
        foundWatch.value = null;
        lookupState.value = "idle";
        toast(W.approved(name));
      }
      busy.value = "";
    }

    async function removeWatch(w) {
      if (!(await ask({ title: W.removeTitle(w.name), text: W.removeText, yes: W.remove }))) return;
      busy.value = `del-${w.id}`;
      const res = await attempt(() => api(`/api/watches/${encodeURIComponent(w.id)}`, undefined, "DELETE"));
      if (res?.ok) {
        applyWatches(res);
        toast(W.removed(w.name));
      }
      busy.value = "";
    }

    const watchMeta = (w) => [
      w.connected ? W.connected : w.last_seen_at ? W.offline : W.neverSeen,
      !w.connected && w.last_seen_at && W.lastSeen(whenExactly(w.last_seen_at)),
      w.model !== w.name && w.model,
      !w.paired && W.byKey,
    ].filter(Boolean).map((part, n, all) => (n < all.length - 1 ? part + L.sep : part));

    const copy = async (val) => { if (await copyText(val)) toast(L.word.copied); };

    return {
      L, W, store, busy, codeInput, lookupState, foundWatch, expiredNotice,
      pairingActive, timerText, startPairing, cancelPairing, approve, removeWatch, watchMeta, copy,
    };
  },
  template: /* html */ `
    <section class="group">
      <h3>{{ W.title }}</h3>
      <div class="rows">
        <div v-for="w in store.watches" :key="w.id" class="row">
          <icon name="watch" :size="20" :class="w.connected ? 'good' : 'sub'" />
          <span class="grow">
            {{ w.name }}
            <span :class="['sub', w.connected ? 'good' : '']"><span v-for="part in watchMeta(w)" class="whole">{{ part }}</span></span>
          </span>
          <button type="button" class="btn danger" :disabled="!!busy" @click="removeWatch(w)">{{ W.remove }}</button>
        </div>

        <div v-if="!pairingActive" class="row">
          <span class="grow">
            {{ store.watches.length ? W.replaceWhy : store.watchOn ? W.sharedWhy : W.emptyWhy }}
          </span>
          <button type="button" :class="['btn', store.watches.length ? 'soft' : 'fill']" :disabled="!!busy" @click="startPairing">
            <icon name="watch" :size="18" />{{ busy === 'start' ? W.starting : store.watches.length ? W.replace : W.start }}
          </button>
        </div>

        <div v-else class="pair-box">
          <div class="pair-head">
            <icon name="watch" :size="20" />
            <b class="grow">{{ W.boxTitle }}</b>
            <span class="pair-timer" role="timer">{{ timerText }}</span>
            <button type="button" class="btn" :disabled="!!busy" @click="cancelPairing">{{ W.cancel }}</button>
          </div>
          <p class="sub">{{ W.hostStep }}</p>
          <div v-if="lanHosts.length" class="pair-hosts">
            <button v-for="h in lanHosts" :key="h" type="button" class="pair-host" @click="copy(h)">
              <code>{{ h }}</code>
              <icon name="copy" :size="18" />
            </button>
          </div>

          <p v-else-if="noAddress" class="warn">{{ noAddress }}</p>

          <label class="pair-field">
            <span class="sub">{{ W.codeStep }}</span>
            <input
              type="text"
              class="input pair-code"
              inputmode="numeric"
              autocomplete="one-time-code"
              maxlength="7"
              :placeholder="W.codeHint"
              v-model="codeInput"
            />
          </label>

          <p v-if="lookupState === 'loading'" class="sub" role="status">{{ W.looking }}</p>
          <p v-else-if="lookupState === 'notfound'" class="bad" role="status">{{ W.notFound }}</p>
          <div v-else-if="lookupState === 'found' && foundWatch" class="pair-found" role="status">
            <div class="pair-found-row">
              <b class="grow">{{ W.found(foundWatch.name, foundWatch.model) }}</b>
              <button type="button" class="btn fill" :disabled="!!busy" @click="approve">
                {{ busy === 'approve' ? W.approving : W.approve }}
              </button>
            </div>
            <p v-if="foundWatch.replaces" class="sub warn">{{ W.willReplace }}</p>
          </div>
        </div>
      </div>
      <p v-if="expiredNotice" class="note warn" role="status">{{ W.expired }}</p>
    </section>`,
};
