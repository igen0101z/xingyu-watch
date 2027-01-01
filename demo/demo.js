// The demo page: seven characters, three things to say to them, and answers that were written in advance. It talks to
// nobody. `build.py` puts it together with the drawings and the parts that it shares with the console.
import { hueOf } from "./hue.js";
import { makeWatch } from "./watch.js";
import en from "./lang/en.js";
import zhCN from "./lang/zh-CN.js";
import zhTW from "./lang/zh-TW.js";

const LANGUAGES = { "zh-TW": zhTW, "zh-CN": zhCN, en };
const COLORS = { qianwen: "#3b82f6", gemini: "#a855f7", deepseek: "#2563eb", grok: "#e11d48", claude: "#ea580c", glm: "#8b8b95", gpt: "#a8a4e0" };
const CUTE = 2; // the question that makes her shy
const $ = (id) => document.getElementById(id);
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
const calm = matchMedia("(prefers-reduced-motion: reduce)");

// ---------------- Words ----------------

/** The address decides, then what was chosen here before, then the browser. The same rule for Chinese as in the console. */
function firstLanguage() {
  let kept = "";
  try { kept = localStorage.getItem("xy.demo.language"); } catch (_) { /* private window */ }
  const asked = [new URLSearchParams(location.search).get("lang"), kept, ...navigator.languages].map((tag) => String(tag || "").toLowerCase());
  const known = asked.filter((tag) => /^(zh|en)\b/.test(tag)).map((tag) => (tag.startsWith("en") ? "en" : /\b(hant|tw|hk|mo)\b/.test(tag) ? "zh-TW" : "zh-CN"));
  return known[0] || "en";
}
let words = LANGUAGES[firstLanguage()];

function write() {
  document.documentElement.lang = $("language").value = words.locale;
  document.title = words.title;
  for (const el of document.querySelectorAll("[data-text]")) el.textContent = words[el.dataset.text];
  for (const el of document.querySelectorAll("[data-label]")) el.ariaLabel = words[el.dataset.label];
  $("install").href = `https://github.com/igen0101z/xingyu-watch/blob/main/${words.guide}`;
  for (const face of $("faces").children) face.title = face.ariaLabel = words.says[face.dataset.id].name;
  [...$("questions").children].forEach((question, i) => { question.textContent = words.ask[i]; });
  tick();
}

function tick() {
  const now = new Date(), part = (options) => new Intl.DateTimeFormat(words.locale, options).format(now);
  const date = words.locale === "en" ? part({ weekday: "short", month: "numeric", day: "numeric" }) : `${now.getMonth() + 1}.${now.getDate()} ${part({ weekday: "narrow" })}`;
  watch.clock(`${now.getHours()}:${String(now.getMinutes()).padStart(2, "0")}`, date, "82%");
}

// ---------------- The conversation ----------------

const watch = makeWatch($("watch"));
let turn = 0; // every new thing the visitor does ends what was going on
let who = "", shown = ""; // whom they chose, and whose drawing is there
let next = 0, busy = false;
let choice = 0, coming = false, arriving; // the drawing that is on its way, and whether it came
let greetIn = 0; // she greets when she is here, unless something else has begun since

function mark(question) {
  busy = question >= 0;
  $("questions").classList.toggle("is-busy", busy);
  [...$("questions").children].forEach((el, i) => el.classList.toggle("is-now", i === question));
}

/** Quiet again. Returns the number of what begins now. */
function hush() {
  mark(-1);
  watch.state("", words.talk);
  watch.say("");
  watch.message("");
  watch.badge("");
  watch.feel("neutral");
  return (turn += 1);
}

const sentences = (text) => text.match(/[^。！？.!?]+(?:[。！？.!?]+|$)/g).map((s) => s.trim());
const speakingTime = (text) => 900 + [...text].reduce((ms, c) => ms + (c > "\u2e80" ? 110 : 42), 0);

async function ask(question) {
  const me = hush();
  mark(question);
  next = (question + 1) % words.ask.length;
  watch.state("listen", words.stop);
  watch.dial.scrollIntoView({ block: "nearest", behavior: calm.matches ? "auto" : "smooth" }); // on a phone held sideways it is above the questions
  if (!shown && !coming) bring(who); // the connection may be back
  const here = coming ? arriving : true;
  await wait(900);
  if (me !== turn) return;
  watch.state("think", words.stop);
  const [came] = await Promise.all([here, wait(900)]);
  if (me !== turn) return;
  if (!came) { hush(); watch.message(words.failed); return; }
  watch.state("speak", words.stop);
  if (question === CUTE) {
    watch.feel("shy");
    watch.badge(words.affection);
  }
  for (const sentence of sentences(words.says[who].lines[question + 1])) {
    watch.say(sentence);
    await wait(speakingTime(sentence));
    if (me !== turn) return;
  }
  watch.state("", words.talk);
  mark(-1);
  await wait(2500);
  if (me === turn) hush();
}

function wear(id) {
  who = id;
  const { h, k } = hueOf(COLORS[id]), page = document.documentElement;
  page.style.setProperty("--h", h);
  page.style.setProperty("--k", k);
  document.querySelector('meta[name="theme-color"]').content = getComputedStyle(page).getPropertyValue("--bar");
  for (const face of $("faces").children) face.ariaPressed = String(face.dataset.id === id);
}

function choose(id) {
  greetIn = hush();
  bring(id);
}

function bring(id) {
  const mine = (choice += 1), waiting = (it) => { for (const face of $("faces").children) face.classList.toggle("is-coming", face.dataset.id === it); };
  wear(id);
  waiting(id);
  coming = true;
  arriving = (async () => {
    const here = await watch.show(id).catch(() => false);
    if (mine !== choice) return arriving; // somebody was chosen after that, maybe the same one again
    waiting("");
    coming = false;
    if (!here) {
      if (shown) wear(shown);
      if (!busy) watch.message(words.failed); // a question that waits for her says it itself
      return false;
    }
    const first = !shown;
    shown = id;
    if (greetIn === turn) greet(turn, !first);
    return true;
  })();
}

async function greet(me, tell) {
  if (tell) {
    watch.message(words.switched.replace("{name}", words.says[who].name));
    await wait(1500);
    if (me !== turn) return;
    watch.message("");
  }
  watch.say(words.says[who].lines[0]);
}

// ---------------- What the visitor does ----------------

const many = Object.keys(COLORS).length; // seven fit in one row on a phone, more of them get two
$("faces").style.setProperty("--in-a-row", many > 7 ? Math.ceil(many / 2) : many);
for (const id of Object.keys(COLORS)) {
  const face = document.createElement("button");
  face.type = "button";
  face.dataset.id = id;
  face.innerHTML = `<img src="faces/${id}.webp" alt="" width="160" height="160">`;
  face.onclick = () => choose(id);
  $("faces").append(face);
}
let tap = null; // the last one on a question
words.ask.forEach((_, i) => {
  const question = document.createElement("button");
  question.type = "button";
  question.onclick = (e) => { tap = e; ask(i); };
  $("questions").append(question);
});
// A question can move the page. The second tap of two quick ones is not for what has come under the finger since then
addEventListener("click", (e) => {
  if (!tap || !e.detail || e.target === tap.target || e.timeStamp > tap.timeStamp + 500) return; // detail: 0 with the keyboard
  if (Math.hypot(e.clientX - tap.clientX, e.clientY - tap.clientY) > 30) return;
  e.stopPropagation();
  e.preventDefault();
}, true);
watch.mic.onclick = () => (busy ? hush() : ask(next));
watch.dial.onclick = (e) => { if (!e.target.closest(".mic")) watch.pat(performance.now(), calm.matches); };
addEventListener("pointermove", (e) => { if (e.pointerType === "mouse") watch.lookAt(e.clientX, e.clientY); });
document.documentElement.addEventListener("pointerleave", () => watch.lookAt(null));

$("language").onchange = () => {
  words = LANGUAGES[$("language").value];
  try { localStorage.setItem("xy.demo.language", words.locale); } catch (_) { /* valid until the page is closed */ }
  write();
  const me = hush();
  if (coming) greetIn = me;
  else if (shown) greet(me, false);
  else watch.message(words.failed);
};

write();
setInterval(tick, 1000);
choose("qianwen");

// Nothing is drawn while the watch is out of sight. A fast monitor asks 240 times a second, which would be too much.
let visible = true, drawn = 0;
new IntersectionObserver(([stage]) => { visible = stage.isIntersecting; }).observe(watch.dial);
requestAnimationFrame(function loop(now) {
  requestAnimationFrame(loop);
  if (!visible || now - drawn < (calm.matches ? 200 : 10)) return;
  drawn = now;
  watch.draw(now, calm.matches);
});
