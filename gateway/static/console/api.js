// Every call to the gateway goes through here: JSON in, JSON out, one kind of error with a readable reason.
import { reactive } from "../vendor/vue.js";
import { L } from "./lang/index.js";
import { OURS } from "./ours.js";
import { store } from "./store.js";

// The key was changed, or the cookie has run out. Without a key there is nothing to sign in with, and the page says how to get one.
export function refused(answer) {
  if (answer.auth_required) store.link = answer.token_configured === false ? "setup" : "login";
}

export async function api(path, body, method) {
  let res;
  try {
    res = await fetch(path, {
      method: method || (body === undefined ? "GET" : "POST"),
      headers: body === undefined ? OURS : { ...OURS, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (_) {
    throw new Error(L.noAnswer);
  }
  const data = await res.json().catch(() => null);
  if (res.ok && data === null) throw new Error(L.noAnswer); // cut off on the way: whether it was done is not known
  if (res.ok) return data;
  refused(data || {});
  throw Object.assign(new Error(typeof data?.detail === "string" ? data.detail : data?.error || L.httpError(res.status)), { status: res.status });
}

// Short messages at the bottom of the screen
export const toasts = reactive([]);
let count = 0;
export function toast(text, bad = false, stays = bad ? 6000 : 2800) {
  const item = { id: ++count, text, bad }, again = toasts.findIndex((t) => t.text === text);
  if (again >= 0) toasts.splice(again, 1); // the same words once are enough
  toasts.push(item);
  if (toasts.length > 3) toasts.shift();
  setTimeout(() => { const at = toasts.findIndex((t) => t.id === item.id); if (at >= 0) toasts.splice(at, 1); }, stays);
}

// Runs an action. When it fails, the reason is shown instead of being lost.
export async function attempt(action) {
  try {
    return await action();
  } catch (err) {
    toast(L.failed(err.message), true);
    return null;
  }
}

// Asks before something is removed: `if (await ask({ title, text, yes })) …`
// `loses` ({ label, count, unit }) and `stays` (text) show what goes and what does not.
export const question = reactive({ now: null });
export function ask(options) {
  return new Promise((resolve) => { question.now = { ...options, answer: (yes) => { question.now = null; resolve(yes); } }; });
}

// Copies text on both https and LAN http pages
export async function copyText(text) {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) { await navigator.clipboard.writeText(text); return true; }
  } catch (_) { /* fall back below */ }
  const ta = Object.assign(document.createElement("textarea"), { value: text });
  ta.style.cssText = "position:fixed;opacity:0;pointer-events:none";
  document.body.append(ta);
  ta.select();
  const ok = document.execCommand("copy");
  ta.remove();
  return ok;
}
