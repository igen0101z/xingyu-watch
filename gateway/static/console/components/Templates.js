// The characters a new one can be made from, and an empty one. Large on the home page, small in the dialog.
import { ref } from "../../vendor/vue.js";
import { L } from "../lang/index.js";
import { store } from "../store.js";
import { download, percent, templates } from "../templates.js";
import { DrawingsLicence } from "./DrawingsLicence.js";
import { Face } from "./Face.js";
import { Pop } from "./Pop.js";

export const Templates = {
  components: { DrawingsLicence, Face, Pop },
  props: { small: Boolean, now: { type: String, default: null }, busy: Boolean }, // now: the id of the one that is chosen, "" for the empty one
  emits: ["pick"], // the template, or null
  setup() {
    const asking = ref(false);
    return { L, W: L.drawings, C: L.character.create, store, templates, asking, download, percent };
  },
  template: /* html */ `
    <div :class="['templates', { 'is-small': small }]" role="group" :aria-label="C.templates">
      <button v-for="t in templates" :key="t.id" type="button" :disabled="busy" :aria-pressed="now === null ? null : now === t.id" @click="$emit('pick', t)"><face :profile="{ ...t, avatar_id: t.id }" :size="small ? 56 : 92" /><b>{{ t.name }}</b><span v-if="!small" class="sub">{{ t.about }}</span></button>
      <button type="button" :disabled="busy" :aria-pressed="now === null ? null : now === ''" @click="$emit('pick', null)"><span class="face is-none"><icon name="plus" :size="small ? 24 : 32" /></span><b>{{ C.blank }}</b><span v-if="!small" class="sub">{{ C.blankWhy }}</span></button>
    </div>
    <p v-if="store.drawings.state === 'loading'" class="sub templates-note" role="status">{{ W.loading(percent) }}</p>
    <p v-else-if="store.drawings.state === 'failed'" class="sub templates-note">{{ W.failed }}<button type="button" class="go" @click="download">{{ W.retry }}</button></p>
    <p v-else-if="store.drawings.state === 'missing'" class="sub templates-note">{{ W.missing }}<button type="button" class="go" @click="asking = true">{{ W.get }}</button></p>
    <pop v-if="asking" v-slot="{ close }" :title="W.title" @close="asking = false"><drawings-licence @skip="close" @agree="close" /></pop>`,
};
