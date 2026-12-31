// The rig studio is a page of its own (rig.html), because it has to draw exactly like the watch
import { onBeforeUnmount, ref, watch } from "../../vendor/vue.js";
import { DrawingsLicence } from "../components/DrawingsLicence.js";
import { Pop } from "../components/Pop.js";
import { alsoUnsaved } from "../draft.js";
import { L } from "../lang/index.js";
import { onMessage, store } from "../store.js";
import { download, percent } from "../templates.js";

export const RigPage = {
  components: { DrawingsLicence, Pop },
  setup() {
    const frame = ref(null);
    const tell = (msg) => frame.value?.contentWindow?.postMessage(msg, location.origin);
    const refresh = () => tell({ type: "refresh_profiles" }); // names, who uses which drawing, and the colour
    for (const type of ["profiles_updated", "profile_changed", "rig_updated", "rig_deleted"]) onBeforeUnmount(onMessage(type, refresh));
    onBeforeUnmount(alsoUnsaved(() => !!frame.value?.contentWindow?.hasUnsaved?.()));
    // #rig/<id>: this one, please. Afterwards the address is #rig again, so that coming back changes nothing on the table
    const src = `/rig?embed=1${store.part ? `&id=${encodeURIComponent(store.part)}` : ""}`;
    watch(() => store.page === "rig" && store.part, (id) => {
      if (!id) return;
      tell({ type: "show_drawing", id });
      history.replaceState(null, "", "#rig");
      store.part = "";
    }, { immediate: true });
    // It offers the drawings that come with the program, and this page asks about their licence
    const asking = ref(false);
    const tellDrawings = () => tell({ type: "drawings", state: store.drawings.state, percent: percent.value });
    watch(() => [store.drawings.state, percent.value], tellDrawings);
    const heard = (ev) => {
      if (ev.origin !== location.origin || ev.source !== frame.value?.contentWindow) return;
      if (ev.data?.type === "studio_ready") tellDrawings();
      if (ev.data?.type !== "get_drawings") return;
      if (store.drawings.state === "failed") download(); // the licence has been agreed to
      else asking.value = true;
    };
    addEventListener("message", heard);
    onBeforeUnmount(() => removeEventListener("message", heard));
    return { L, frame, src, asking };
  },
  template: /* html */ `
    <iframe ref="frame" :src="src" :title="L.rig.title"></iframe>
    <pop v-if="asking" v-slot="{ close }" :title="L.drawings.title" @close="asking = false"><drawings-licence @skip="close" @agree="close" /></pop>`,
};
