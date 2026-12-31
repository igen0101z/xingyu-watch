// The live connection to the gateway, and signing in.
import { watch } from "../vendor/vue.js";
import { api, question } from "./api.js";
import { playSpeech, silence } from "./sound.js";
import { apply, store } from "./store.js";

let socket = null, again = null;

export async function start() {
  try {
    const st = await api("/api/auth/status");
    if (st.auth_required && !st.authenticated) {
      store.keyInLog = !!st.key_in_log;
      store.passwordSet = !!st.password_set;
      store.link = st.token_configured === false ? "setup" : "login";
      return;
    }
  } catch (_) { /* the gateway may be restarting: connect() keeps trying */ }
  connect();
}

function hangUp() {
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

function connect() {
  hangUp();
  socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/monitor`);
  socket.binaryType = "arraybuffer";
  socket.onmessage = (ev) => {
    if (typeof ev.data !== "string") { playSpeech(ev.data); return; }
    let msg;
    try { msg = JSON.parse(ev.data); } catch (_) { return; }
    if (msg.type === "welcome") store.link = "on";
    apply(msg);
  };
  socket.onclose = (ev) => {
    if (ev.code === 4401) { start(); return; }
    if (ev.code === 4408) { again = setTimeout(connect, 200); return; } // the key or the password was changed, perhaps here
    if (store.link === "login") return;
    store.link = "lost";
    again = setTimeout(connect, 2000);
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
