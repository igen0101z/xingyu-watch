// Who a new character can be made from, and the drawings of them. These have a licence of their own: they are downloaded
// only after somebody agreed to it (B-8). Everything works without them.
import { computed, ref, watch } from "../vendor/vue.js";
import { api, attempt, toast } from "./api.js";
import { L } from "./lang/index.js";
import { onMessage, store } from "./store.js";

export const templates = ref([]); // { id, name, about, theme_color }, in the language of the Gateway
// On the first visit the Gateway is only just being told which language that is
watch(() => store.link === "on" && store.config.ui_language, async (language) => {
  if (language && !templates.value.length) await attempt(async () => { templates.value = (await api("/api/templates")).templates; });
}, { immediate: true });

export const skipped = ref(false); // not now; it is not asked again until the page is loaded again
// How it goes comes in messages. The answer only says that it has begun, and arrives after the last message when it fails at once
export const download = () => attempt(() => api("/api/drawings", {}));
export const percent = computed(() => Math.min(99, Math.floor((100 * (store.drawings.done || 0)) / (store.drawings.bytes || 1))));
export const megabytes = computed(() => Math.round((store.drawings.bytes || 0) / 1e6));

let before = "";
onMessage("drawings", () => {
  const { state } = store.drawings;
  if (before === "loading" && state === "ready") toast(L.drawings.done);
  if (before === "loading" && state === "failed") toast(L.drawings.failed, true);
  before = state;
});
