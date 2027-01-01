// The live connection to the gateway, and signing in.
import { watch } from "../vendor/vue.js";
import { api, question } from "./api.js";
import { OURS } from "./ours.js";
import { playSpeech, silence } from "./sound.js";
import { apply, store } from "./store.js";

let socket = null, again = null, tries = 0;

// `wait`: after a refusal. When all is well according to this answer, it must not go round and round without a pause
export async function start(wait = 0) {
  try {
    const st = await api("/api/auth/status");
    if (st.auth_required && !st.authenticated) {
      store.keyInLog = !!st.key_in_log;
      store.passwordSet = !!st.password_set;
      store.link = st.token_configured === false ? "setup" : "login";
      return;
    }
  } catch (_) { /* the gateway may be restarting: connect() keeps trying */ }
  clearTimeout(again);
  again = setTimeout(connect, wait);
}

function hangUp() {
  tries++;
  clearTimeout(again);
  if (socket) { socket.onclose = socket.onmessage = null; socket.close(); }
}

// Without a valid key nothing more is heard or seen here, not even the end of what she was saying
watch(() => store.link, (link) => {
  if (link !== "login" && link !== "setup") return;
  hangUp();
  silence();
  question.now?.answer(false);
});

function lost() {
  if (store.link === "login") return;
  store.link = "lost";
  clearTimeout(again);
  again = setTimeout(connect, 2000);
}

async function connect() {
  hangUp();
  const mine = tries; // before there is an answer, another one can begin, or the page has to sign in again
  again = setTimeout(lost, 10000); // a request can hang for minutes after the network has changed
  let answer, ticket; // good for one connection
  try {
    answer = await fetch("/api/auth/ticket", { method: "POST", headers: OURS }); // `api` would show the door for a refusal that comes too late
    ({ ticket } = await answer.json());
  } catch (_) { /* no answer */ }
  if (mine !== tries) return;
  if (answer?.status === 401) { start(2000); return; } // it knows what to ask for
  if (!ticket) { lost(); return; }
  clearTimeout(again);
  socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/monitor?ticket=${ticket}`);
  socket.binaryType = "arraybuffer";
  socket.onmessage = (ev) => {
    if (typeof ev.data !== "string") { playSpeech(ev.data); return; }
    let msg;
    try { msg = JSON.parse(ev.data); } catch (_) { return; }
    if (msg.type === "welcome") store.link = "on";
    apply(msg);
  };
  socket.onclose = (ev) => {
    if (ev.code === 4401) { start(2000); return; }
    if (ev.code === 4408) { again = setTimeout(connect, 200); return; } // the key or the password was changed, perhaps here
    lost();
  };
}

// Both say whether it was sent
export const sendSound = (data) => socket?.readyState === WebSocket.OPEN && (socket.send(data), true);
export const send = (msg) => sendSound(JSON.stringify(msg));

export async function login(token) {
  await api("/api/auth/login", { token });
}
export function enter() {
  store.link = "connecting";
  connect();
}
