// What this browser remembers about the look (dark or light, moving portraits, stage mode), and the colour of the
// active character.
import { computed, ref, watchEffect } from "../vendor/vue.js";
import { hueOf } from "./hue.js";
export { hueOf };

const prefersLight = matchMedia("(prefers-color-scheme: light)");
const systemLight = ref(prefersLight.matches);
prefersLight.addEventListener("change", (e) => { systemLight.value = e.matches; });

function remembered(key, choices) {
  let saved = null;
  try { saved = localStorage.getItem(key); } catch (_) { /* private window */ }
  const now = ref(choices.includes(saved) ? saved : choices[0]);
  const set = (value) => {
    now.value = value;
    try { localStorage.setItem(key, value); } catch (_) { /* valid until the page is closed */ }
  };
  return [now, set];
}
export const [theme, setTheme] = remembered("xy.theme", ["dark", "light", "auto"]);

// Portraits move unless that was switched off here, or the system asks for less motion and nothing was chosen here
const calmSystem = matchMedia("(prefers-reduced-motion: reduce)").matches;
const [motion, setMotion] = remembered("xy.motion", ["", "on", "off"]);
export const moving = computed({ get: () => (motion.value ? motion.value === "on" : !calmSystem), set: (on) => setMotion(on ? "on" : "off") });

const [view, setView] = remembered("xy.chat", ["plain", "stage"]);
export const stageMode = computed({ get: () => view.value === "stage", set: (on) => setView(on ? "stage" : "plain") });
export const onStage = ref(false); // the stage is showing now, and it is always night there

watchEffect(() => {
  const light = !onStage.value && (theme.value === "light" || (theme.value === "auto" && systemLight.value));
  document.documentElement.toggleAttribute("data-stage", onStage.value);
  document.documentElement.dataset.theme = light ? "light" : "dark";
  document.querySelector('meta[name="theme-color"]').content = light ? "#d9d8e1" : "#121116";
});

export function setAccent(hex) {
  const hue = hex ? hueOf(hex) : { h: null, k: null }; // nobody is there: the color it begins with
  if (!hue) return;
  document.documentElement.style.setProperty("--h", hue.h);
  document.documentElement.style.setProperty("--k", hue.k);
}
