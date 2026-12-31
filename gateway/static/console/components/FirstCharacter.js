// On the home page while there is nobody: first the question about the drawings, then who the first character shall be (C-39)
import { computed, ref } from "../../vendor/vue.js";
import { api, attempt } from "../api.js";
import { L } from "../lang/index.js";
import { firstModelOf } from "../services.js";
import { store, takeLists } from "../store.js";
import { skipped } from "../templates.js";
import { CharacterNew } from "../pages/characterNew.js";
import { DrawingsLicence } from "./DrawingsLicence.js";
import { Templates } from "./Templates.js";

export const FirstCharacter = {
  components: { CharacterNew, DrawingsLicence, Templates },
  setup() {
    const asks = computed(() => !skipped.value && ["missing", "loading"].includes(store.drawings.state));
    const busy = ref(false), adding = ref(false);
    async function pick(t) {
      if (!t) { adding.value = true; return; }
      busy.value = true; // one click is enough, so a second one must not make another
      await attempt(async () => takeLists(await api("/api/profiles", { template: t.id, name: t.name, model_profile_id: firstModelOf(store.models, store.config)?.id })));
      busy.value = false;
    }
    return { W: L.drawings, asks, skipped, busy, adding, pick };
  },
  template: /* html */ `
    <section v-if="asks" class="advice is-licence"><h2>{{ W.title }}</h2><drawings-licence @skip="skipped = true" /></section>
    <templates v-else :busy="busy" @pick="pick" />
    <character-new v-if="adding" @created="adding = false" @close="adding = false" />`,
};
