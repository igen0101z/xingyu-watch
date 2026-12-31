// The character's drawing. It breathes and blinks, moves its mouth with the voice, and can be patted.
// Where the face goes is up to the style sheet: --face is "x y size", as parts of the width, the height and the height.
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref, watch } from "../../vendor/vue.js";
import { createPortrait } from "../../portrait.js";
import { api } from "../api.js";
import { moving } from "../look.js";
import { mic, mouth, voice } from "../sound.js";
import { store } from "../store.js";
import { pat, talk } from "../talk.js";
import { Face } from "./Face.js";

const missing = ref(""); // whose drawing did not arrive; her face stands in until it is tried again
const avatarOf = (profile) => profile.avatar_id || profile.id;
export const hasDrawing = (profile) => !!profile && !!store.rigs[avatarOf(profile)] && missing.value !== avatarOf(profile);

export const Portrait = {
  components: { Face },
  props: { profile: { type: Object, required: true } },
  setup(props) {
    const box = ref(null), layers = ref(null), over = ref(null), shown = ref(false);
    const avatar = computed(() => avatarOf(props.profile));
    const flat = ref(false); // no WebGL in this browser
    const version = computed(() => !flat.value && store.rigs[avatar.value]?.version); // none: this character has no drawing
    const plain = computed(() => !version.value || missing.value === avatar.value);
    let portrait = null, drawn = "", frame = 0, before = 0, lips = 0, look = { x: 0, y: 0 };

    function place() {
      const { width, height } = box.value.getBoundingClientRect();
      if (!width || !height) return;
      const sharp = Math.min(2, devicePixelRatio || 1), w = Math.round(width * sharp), h = Math.round(height * sharp);
      for (const c of [layers.value, over.value]) if (c.width !== w || c.height !== h) Object.assign(c, { width: w, height: h });
      const [x, y, size] = getComputedStyle(box.value).getPropertyValue("--face").split(" ").map(Number);
      portrait.place(x * w, y * h, size * h);
      if (!moving.value) draw(performance.now());
    }

    async function load() {
      const id = avatar.value, v = version.value;
      if (!v) { portrait.clear(); drawn = ""; shown.value = false; return; }
      const { rig } = await api(`/api/rigs/${encodeURIComponent(id)}`).catch(() => ({}));
      const still = () => box.value && id === avatar.value && v === version.value; // and she was not deleted meanwhile
      if (!still()) return;
      const arrived = rig && (await portrait.load(rig, `/api/rigs/${encodeURIComponent(id)}/assets`, true));
      if (!still()) return;
      if (arrived) { drawn = id; missing.value = ""; place(); shown.value = true; }
      else if (drawn !== id) { missing.value = id; shown.value = false; } // otherwise the drawing from before stays
    }

    // The same small gestures as on the watch: listening, thinking and speaking each have their own
    function draw(now) {
      const pose = portrait.pose, t = now / 1000, dt = Math.min(0.05, (now - before) / 1000);
      before = now;
      lips += (mouth(t) - lips) * Math.min(1, dt * 18);
      Object.assign(pose, { still: !moving.value, emotion: talk.emotion, mouth: lips > 0.02 ? lips : 0, x: look.x, y: look.y, z: look.x * 0.55 });
      if (pose.still) Object.assign(pose, { mouth: 0, x: 0, y: 0, z: 0 });
      else if (mic.on || talk.state === "listening") { pose.z += 0.18; pose.y -= 0.08; }
      else if (voice.here || voice.there) { pose.y += Math.sin(t * 5) * 0.08 * (0.4 + lips); pose.z += Math.sin(t * 2.3) * 0.15; }
      else if (talk.state === "thinking") { pose.x -= 0.16; pose.z -= 0.32; }
      portrait.frame(now);
    }
    // a fast monitor asks 240 times a second, which would keep the graphics card busy all day
    const loop = (now) => { frame = requestAnimationFrame(loop); if (now - before > 10) draw(now); };
    const stop = () => { cancelAnimationFrame(frame); frame = 0; };
    const go = () => { stop(); if (moving.value) frame = requestAnimationFrame(loop); else draw(performance.now()); };

    const size = new ResizeObserver(place);
    onMounted(() => {
      portrait = createPortrait(layers.value, over.value);
      flat.value = !portrait.works;
      size.observe(box.value);
      load();
      go();
    });
    onActivated(() => portrait && go());
    onDeactivated(stop);
    onBeforeUnmount(() => { stop(); size.disconnect(); });
    watch([avatar, version], load);
    watch(() => store.link, (link) => { if (link === "on" && !shown.value) load(); });
    watch(moving, go);
    watch(() => talk.emotion, () => { if (!moving.value) draw(performance.now()); });
    watch(() => talk.touch, (touch) => { if (moving.value) portrait.play(touch.kind === "pat" ? "pet" : "tilt"); });

    // She looks at the pointer while it is over her
    const point = (e) => {
      if (e.pointerType !== "mouse") return;
      const r = box.value.getBoundingClientRect(), [x, y] = getComputedStyle(box.value).getPropertyValue("--face").split(" ").map(Number);
      const limit = (v) => Math.max(-0.7, Math.min(0.7, v));
      look = { x: limit(((e.clientX - r.left) / r.width - x) * 1.6), y: limit(((e.clientY - r.top) / r.height - y) * 1.6) };
    };
    const away = () => { look = { x: 0, y: 0 }; };
    // The watch shows the pat at the same place of its round screen
    const touch = (e) => {
      const r = box.value.getBoundingClientRect(), { x, y, zoom } = portrait.view, sharp = layers.value.width / r.width;
      const at = (v, from) => Math.max(0, Math.min(1, ((v * sharp - from) / zoom - 720 * 0.06) / (720 * 0.88)));
      pat(at(e.clientX - r.left, x), at(e.clientY - r.top, y));
    };
    return { box, layers, over, shown, plain, point, away, touch };
  },
  template: /* html */ `
    <div ref="box" :class="['portrait', { 'is-shown': shown }]" role="img" :aria-label="profile.name" @pointermove="point" @pointerleave="away" @click="touch">
      <canvas ref="layers"></canvas><canvas ref="over"></canvas>
      <face v-if="plain" :profile="profile" :size="160" />
    </div>`,
};
