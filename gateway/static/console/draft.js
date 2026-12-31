// A form shows what the user typed, or else what is saved. Typed text stays until it is saved or discarded,
// whatever else arrives from the gateway in the meantime.
import { computed, nextTick, onBeforeUnmount, reactive, watch } from "../vendor/vue.js";

const drafts = reactive({}); // key -> { field: typed value }
const undone = {}; // key -> { field: value }: typed back to what was saved. No draft, unless the other value is just being saved

export const hasDraft = (key) => Object.keys(drafts[key] || {}).length > 0;
// What is typed or moved elsewhere says so itself: `alsoUnsaved(() => …)`. Gives a function that takes it back.
const others = new Set();
export const alsoUnsaved = (isThere) => { others.add(isThere); return () => others.delete(isThere); };
export const anyDraft = () => Object.keys(drafts).some(hasDraft) || [...others].some((isThere) => isThere());
// Closing or reloading the page would lose it: the browser asks. Not when the page itself has asked already.
let agreed = false;
export const reloadAnyway = () => { agreed = true; location.reload(); };
addEventListener("beforeunload", (event) => { if (!agreed && anyDraft()) event.preventDefault(); });
export const forget = (key) => { delete drafts[key]; delete undone[key]; }; // the thing itself is gone
const draft = (key) => { drafts[key] ||= {}; return drafts[key]; }; // read again: the object that was just put there is not watched
function type(key, field, value, saved) {
  if (value === saved) {
    delete drafts[key]?.[field];
    (undone[key] ||= {})[field] = value;
  } else {
    delete undone[key]?.[field];
    draft(key)[field] = value;
  }
}
// What was sent is saved now, also when another entry has been opened meanwhile. What was typed since then stays.
export function settled(key, sent) {
  for (const [field, value] of Object.entries(sent)) {
    if (field in (undone[key] || {})) draft(key)[field] = undone[key][field];
    else if (drafts[key]?.[field] === value) delete drafts[key][field];
    delete undone[key]?.[field];
  }
}

export const typedOf = (key, fields) => Object.fromEntries(fields.filter((f) => f in (drafts[key] || {})).map((f) => [f, drafts[key][f]]));
// Something that was deleted, here or in another window, takes its typed text along. Its id may be given to a new one.
export const forgetGone = (ids, key) => watch(ids, (now, before) => { for (const id of before) if (!now.includes(id)) forget(key(id)); });
// A key goes only to the service that was on the screen while it was typed. `places`: { id: { field: where it goes } }
export const forgetKeys = (places, key) => watch(places, (now, before) => {
  for (const [id, was] of Object.entries(before)) for (const [field, place] of Object.entries(was)) if (now[id] && now[id][field] !== place) delete drafts[key(id)]?.[field];
});

// The same while the address is being typed (C-66). `homes`: { field: the computer it would go to now }. Half an address is not another
// one, so call `look` when its field is left, and before anything is sent. `left` says whether a key was lost that way. `which`: what is open.
export function keepKeysHome(which, form, homes) {
  const typedFor = {}, lost = reactive({});
  watch(() => [which(), Object.keys(homes()).map((field) => form[field]).join("\n")], ([now], [before] = []) => {
    for (const [field, home] of Object.entries(homes())) {
      if (now !== before) delete lost[field];
      if (now !== before || form[field] !== typedFor[field]?.text) typedFor[field] = form[field] ? { text: form[field], home } : null;
      if (form[field]) delete lost[field];
    }
  }, { flush: "sync", immediate: true });
  function look() {
    for (const [field, home] of Object.entries(homes())) {
      const typed = typedFor[field];
      if (!typed || typed.home === home) continue;
      if (typed.home) { form[field] = ""; lost[field] = typed.home; } else typed.home = home; // without an address it was meant for the next one
    }
  }
  onBeforeUnmount(look);
  return { look, left: (field) => !!lost[field] && lost[field] !== homes()[field] };
}

export function useDraft(key, saved, fields) {
  const mine = () => drafts[key()] || {};
  // Another entry is opened in the middle of a word (注音, 拼音): the browser hands over that word while the old
  // boxes are being removed. It belongs to the entry that was on the screen.
  let leaving = "";
  watch(key, (_, before) => { leaving = before; nextTick(() => { leaving = ""; }); }, { flush: "sync" });
  // The same text was saved elsewhere, for example in another window: nothing is left to save
  watch(saved, (now) => { for (const [field, value] of Object.entries(mine())) if (value === now[field]) delete mine()[field]; });
  const form = {};
  for (const field of fields) {
    Object.defineProperty(form, field, {
      enumerable: true,
      get: () => (field in mine() ? mine()[field] : saved()[field]),
      set: (value) => {
        if (leaving && leaving !== key()) type(leaving, field, value); // what is saved there is not known here
        else type(key(), field, value, saved()[field]);
      },
    });
  }
  return {
    form,
    dirty: computed(() => Object.keys(mine()).length > 0),
    changes: () => ({ ...mine() }),
    discard: () => forget(key()),
    drop: (some) => { for (const field of some) delete mine()[field]; },
    settle: () => { for (const field of Object.keys(mine())) if (mine()[field] === saved()[field]) delete drafts[key()][field]; }, // forget what has been saved
  };
}
