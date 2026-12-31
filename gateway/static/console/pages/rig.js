// The rig studio is a page of its own (rig.html), because it has to draw exactly like the watch
import { onBeforeUnmount, ref, watch } from "../../vendor/vue.js";
import { alsoUnsaved } from "../draft.js";
import { L } from "../lang/index.js";
import { onMessage, store } from "../store.js";

export const RigPage = {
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
    return { L, frame, src };
  },
  template: /* html */ `<iframe ref="frame" :src="src" :title="L.rig.title"></iframe>`,
};
