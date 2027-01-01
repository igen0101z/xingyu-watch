// The watch on the demo page: a character that moves, and what the watch app draws over it. The numbers are the ones of
// the app (`WatchOverlayView.kt`, `TalkButton.kt`), as parts of the screen, so it looks the same at any size.
import { createPortrait } from "./portrait.js";

const icon = (shapes) => `<svg viewBox="0 0 24 24" aria-hidden="true">${shapes}</svg>`;
const dot = (x) => `<circle cx="${x}" cy="12" r="1.4" fill="currentColor"/>`;
const ICONS = {
  "": icon('<path d="M12 19v3M19 10v2a7 7 0 0 1-14 0v-2"/><rect x="9" y="2" width="6" height="13" rx="3"/>'),
  think: icon(dot(5) + dot(12) + dot(19)),
  stop: icon('<rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="currentColor"/>'),
};
// One of the two keys at the side, between two angles
const key = (from, to) => {
  const at = (angle) => `${58 + 55.6 * Math.cos((angle * Math.PI) / 180)} ${58 + 55.6 * Math.sin((angle * Math.PI) / 180)}`;
  return `<path d="M${at(from)}A55.6 55.6 0 0 1 ${at(to)}"/>`;
};
const SCREEN = `
  <i class="strap up"></i><i class="strap down"></i>
  <svg class="keys" viewBox="0 0 116 116" aria-hidden="true">${key(-30, -11)}${key(11, 30)}</svg>
  <i class="case"></i>
  <div class="dial">
    <canvas></canvas><canvas></canvas>
    <i class="top"></i><i class="low"></i>
    <div class="clock"></div>
    <svg class="arcs" viewBox="0 0 100 100" aria-hidden="true">
      <path class="thin" d="M31.9 5.3A48.2 48.2 0 0 1 68.1 5.3"/><path id="arc-date" d="M5.4 50A44.6 44.6 0 0 1 50 5.4"/><path id="arc-battery" d="M50 5.4A44.6 44.6 0 0 1 94.6 50"/>
      <text><textPath href="#arc-date" startOffset="47%" class="date"></textPath></text>
      <text><textPath href="#arc-battery" startOffset="53%" class="battery"></textPath></text>
    </svg>
    <i class="ring"></i>
    <div class="badge" hidden></div>
    <div class="subtitle" role="status"></div>
    <div class="message" role="status" hidden></div>
    <button class="mic" type="button"></button>
  </div>`;

export function makeWatch(el) {
  el.classList.add("watch");
  el.innerHTML = SCREEN;
  const $ = (name) => el.querySelector(name);
  const dial = $(".dial"), [layers, over] = el.querySelectorAll("canvas"), portrait = createPortrait(layers, over);
  let coming = 0, before = 0, lips = 0, shyUntil = 0, look = { x: 0, y: 0 }, state = "", emotion = "neutral";

  function place() {
    const size = Math.round(dial.clientWidth * Math.min(2, devicePixelRatio || 1));
    const same = [layers, over].every((canvas) => canvas.width === size && canvas.height === size);
    if (!same) for (const canvas of [layers, over]) canvas.width = canvas.height = size;
    portrait.place(size * 0.5, size * 0.425, size * 0.172);
    if (!same) portrait.frame(performance.now()); // a new size empties them, and this comes after the frame was drawn
  }
  new ResizeObserver(place).observe(dial);

  // A box as wide as its longest line. Left to itself it stays as wide as it was before the words went to the next line.
  // Measured as a part of the watch, like its letters, so that it still fits when the watch changes its size.
  function fit(box) {
    const words = document.createRange(), { paddingLeft } = getComputedStyle(box);
    words.selectNodeContents(box);
    const width = Math.ceil(Math.max(...[...words.getClientRects()].map((line) => line.width)) + 2 * parseFloat(paddingLeft) + 1);
    box.style.width = `${(100 * width / el.clientWidth).toFixed(3)}cqw`;
  }

  return {
    dial,
    mic: $(".mic"),

    /** False when another character was asked for meanwhile, or when she could not be loaded. */
    async show(id) {
      const mine = (coming += 1);
      portrait.cancel(); // the one before may be nearly here
      if (!portrait.works) { // no WebGL: she does not move, but she is there
        dial.style.setProperty("--still", `url("faces/${id}.webp")`);
        return true;
      }
      const answer = await fetch(`art/${id}/rig.json`);
      if (!answer.ok) return false;
      const rig = await answer.json();
      if (mine !== coming || !(await portrait.load(rig, `art/${id}`, true, true))) return false;
      place();
      return true;
    },

    say(words) {
      const box = $(".subtitle");
      box.textContent = words;
      box.classList.toggle("is-long", words.length > 18 && words.length <= 30);
      box.classList.toggle("is-longer", words.length > 30);
      dial.classList.toggle("has-subtitle", !!words);
    },
    /** What the watch says, not the character. The subtitle waits behind it. */
    message(words) {
      const box = $(".message");
      box.hidden = !words;
      box.style.width = "";
      box.textContent = words;
      dial.classList.toggle("has-message", !!words);
      if (words) fit(box);
    },
    badge(words) {
      $(".badge").hidden = !words;
      $(".badge").textContent = words;
    },
    /** listen, think, speak or nothing */
    state(now, label) {
      state = now;
      dial.dataset.state = now;
      $(".mic").innerHTML = ICONS[now === "listen" || now === "speak" ? "stop" : now];
      $(".mic").ariaLabel = label;
    },
    feel(what) { emotion = what; },
    clock(time, date, battery) {
      $(".clock").textContent = time;
      $(".date").textContent = date;
      $(".battery").textContent = battery;
    },
    pat(now, still) {
      shyUntil = now + 1500;
      if (!still) portrait.play("pet");
    },
    /** Towards a point of the page */
    lookAt(x, y) {
      const { left, top, width } = dial.getBoundingClientRect(), limit = (v) => Math.max(-0.7, Math.min(0.7, v));
      look = x === null ? { x: 0, y: 0 } : { x: limit((x - left - width / 2) / width), y: limit((y - top - width * 0.425) / width) };
    },

    draw(now, still) {
      const pose = portrait.pose, t = now / 1000, open = state === "speak" ? Math.max(0, Math.sin(now / 70) * 0.5 + Math.sin(now / 113) * 0.4) : 0;
      lips += (open - lips) * Math.min(1, ((now - before) / 1000) * 18);
      before = now;
      Object.assign(pose, { still, emotion: now < shyUntil ? "shy" : emotion, mouth: lips > 0.02 ? lips : 0, x: look.x, y: look.y, z: look.x * 0.55 });
      if (still) Object.assign(pose, { mouth: 0, x: 0, y: 0, z: 0 });
      else if (state === "listen") { pose.z += 0.18; pose.y -= 0.08; } // the same small gestures as on the watch
      else if (state === "speak") { pose.y += Math.sin(t * 5) * 0.08 * (0.4 + lips); pose.z += Math.sin(t * 2.3) * 0.15; }
      else if (state === "think") { pose.x -= 0.16; pose.z -= 0.32; }
      portrait.frame(now);
    },
  };
}
