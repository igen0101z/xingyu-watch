// What this browser remembers about the look (dark or light, moving portraits, stage mode), and the colour of the
// active character.
import { computed, ref, watchEffect } from "../vendor/vue.js";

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

// Every colour in base.css has a fixed lightness and takes only the hue from the character, so text stays readable
// whatever colour a character has. A grey character gets a grey interface.
export function hueOf(hex) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})/i.exec(hex || "");
  if (!m) return null;
  const [r, g, b] = m.slice(1).map((v) => parseInt(v, 16) / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const n = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  const x = 1.9779984951 * l - 2.428592205 * n + 0.4505937099 * s, y = 0.0259040371 * l + 0.7827717662 * n - 0.808675766 * s;
  return { h: (((Math.atan2(y, x) * 180) / Math.PI + 360) % 360).toFixed(1), k: Math.min(1, Math.hypot(x, y) / 0.12).toFixed(2) };
}

export function setAccent(hex) {
  const hue = hex ? hueOf(hex) : { h: null, k: null }; // nobody is there: the color it begins with
  if (!hue) return;
  document.documentElement.style.setProperty("--h", hue.h);
  document.documentElement.style.setProperty("--k", hue.k);
}
