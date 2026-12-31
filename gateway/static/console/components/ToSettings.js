// Back to the list of settings. On phones the menu has room for three, and everything else is found there.
import { L } from "../lang/index.js";

export const ToSettings = {
  props: { always: Boolean }, // otherwise only on phones
  setup: () => ({ L }),
  template: /* html */ `<a :class="['back', { 'on-phone': !always }]" href="#settings"><icon name="back" :size="18" />{{ L.nav.settings }}</a>`,
};
