// The drawings in the workshop: the list at the top left, a new one, another name, and what happens when one is removed.
// Every drawing stands on its own (C-23): any number of characters can use it, or none.
import { L } from "./console/lang/index.js";
import { OURS } from "./console/ours.js";

const T = L.rig;
const el = (tag, className = "", ...children) => { const e = document.createElement(tag); e.className = className; e.append(...children); return e; };

// `show(id)` puts another one on the table.
/** The program that cuts a picture into layers, with where to get it. Its name is the same in every language. */
export function nameSeeThrough(line, text) {
  const link = Object.assign(document.createElement("a"), { textContent: "See-through", href: "https://github.com/shitagaki-lab/see-through", target: "_blank", rel: "noopener noreferrer" });
  const [before, after] = text.split(link.textContent);
  line.replaceChildren(before, link, after);
  return line;
}

export function createRigList({ slot, icon, show, toast }) {
  let rigs = {}, people = [], activeId = "", now = "", menu = null, removing = null;

  const nameOf = (id) => rigs[id]?.name || id;
  const usersOf = (id) => people.filter((p) => rigs[id]?.used_by.includes(p.id));
  const inUse = (id) => { const users = usersOf(id); return users.length ? T.usedBy(users.map((p) => p.name).join(L.and)) : L.usedBy.none; };
  const button = (className, label, ...inside) => { const b = el("button", className, ...inside); b.type = "button"; if (label) { b.title = label; b.setAttribute("aria-label", label); } return b; };
  const drawn = (name, size) => document.createRange().createContextualFragment(icon(name, size));
  // in the order of the characters, and then those that nobody uses
  const ids = () => [...new Set([...people.map((p) => p.avatar_id).filter((id) => rigs[id]), ...Object.keys(rigs).sort((a, b) => nameOf(a).localeCompare(nameOf(b), L.locale))])];

  function face(id, letter = nameOf(id)) {
    const round = el("span", "face", [...letter][0] || "?");
    if (rigs[id]) {
      const img = new Image();
      img.alt = "";
      img.onload = () => round.replaceChildren(img);
      img.src = `/api/rigs/${encodeURIComponent(id)}/face.webp?v=${rigs[id].version}`;
    }
    return round;
  }

  // ---------------- The list ----------------
  function close() {
    menu?.list.remove();
    menu?.trigger.classList.remove("is-open");
    menu?.trigger.setAttribute("aria-expanded", "false");
    menu = null;
  }
  document.addEventListener("pointerdown", (e) => { if (menu && !menu.list.contains(e.target) && !menu.trigger.contains(e.target)) close(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
  addEventListener("resize", close);

  function open(trigger) {
    if (menu) return close();
    const rows = el("div", "who-rows"), list = el("div", "who-list", el("div", "sub", T.count(ids().length)));
    rows.setAttribute("role", "listbox");
    rows.setAttribute("aria-label", L.nav.rig);
    const fill = (text) => rows.replaceChildren(...ids().filter((id) => `${nameOf(id)} ${inUse(id)}`.toLowerCase().includes(text.trim().toLowerCase())).map((id) => {
      const row = button(id === now ? "active" : "", "", face(id), el("span", "grow", el("span", "", nameOf(id)), el("span", "sub", inUse(id))));
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(id === now));
      if (id === now) row.append(drawn("check"));
      row.addEventListener("click", () => { close(); show(id); });
      return row;
    }));
    fill("");
    let search = null;
    if (ids().length >= 6) {
      search = el("input", "input");
      Object.assign(search, { type: "search", placeholder: T.search, autocomplete: "off" });
      search.addEventListener("input", () => fill(search.value));
      list.append(search);
    }
    const add = button("btn soft", "", drawn("plus"), T.add);
    add.addEventListener("click", () => { close(); create(); });
    list.append(rows, add);
    document.body.append(list);
    const at = trigger.getBoundingClientRect(), width = Math.min(306, innerWidth - 20);
    Object.assign(list.style, { width: `${width}px`, left: `${Math.max(10, Math.min(at.left, innerWidth - width - 10))}px`, top: `${at.bottom + 6}px` });
    trigger.classList.add("is-open");
    trigger.setAttribute("aria-expanded", "true");
    menu = { list, trigger };
    search?.focus();
  }

  function draw() {
    if (!rigs[now]) {
      const add = button("btn soft", "", drawn("plus"), T.add);
      add.addEventListener("click", create);
      return slot.replaceChildren(add);
    }
    const trigger = button("who-now", "", face(now), el("span", "grow", el("b", "", nameOf(now)), el("span", "sub", inUse(now))), drawn("chevron"));
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.addEventListener("click", () => open(trigger));
    const pen = button("icon-btn", T.rename, drawn("edit"));
    pen.addEventListener("click", rename);
    slot.replaceChildren(trigger, pen);
  }

  // ---------------- Dialogs ----------------
  /** `submit` gives the text of what went wrong, or nothing. */
  function dialog(title, yes, inside, submit, danger = false) {
    const box = el("dialog", "pop"), form = el("form"), wrong = el("p", "bad"), shut = button("icon-btn", L.word.close, drawn("close", 20));
    const no = button("btn", "", L.word.cancel), go = el("button", `btn fill${danger ? " danger" : ""}`, yes);
    box.setAttribute("aria-label", title);
    wrong.setAttribute("role", "alert");
    form.append(...inside, wrong, el("footer", "", no, go));
    box.append(el("header", "", el("h2", "", title), shut), form);
    for (const b of [no, shut]) b.addEventListener("click", () => box.close());
    box.addEventListener("close", () => box.remove());
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (go.disabled) return;
      go.disabled = true;
      wrong.textContent = "";
      const problem = await submit(wrong).catch(() => T.noAnswer);
      go.disabled = false;
      if (problem) wrong.textContent = problem;
      else box.close();
    });
    document.body.append(box);
    box.showModal();
    return { box, no };
  }
  async function send(address, options) {
    const res = await fetch(address, { ...options, headers: { ...OURS, ...options.headers } }), data = await res.json().catch(() => ({}));
    return { data, problem: res.ok ? "" : (typeof data.detail === "string" && data.detail) || T.failed };
  }
  const nameField = (value) => {
    const input = Object.assign(el("input", "input"), { type: "text", maxLength: 24, value, placeholder: T.nameHint });
    return { input, label: el("label", "", el("span", "", T.name), input) };
  };

  function rename() {
    const id = now, { input, label } = nameField(nameOf(id));
    dialog(T.rename, L.word.save, [label], async () => {
      if (!input.value.trim()) return T.needName;
      const { problem } = await send(`/api/rigs/${encodeURIComponent(id)}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: input.value }) });
      if (!problem) await refresh();
      return problem;
    });
    input.select();
  }

  function create() {
    const { input, label } = nameField(""), files = Object.assign(el("input"), { type: "file", accept: ".psd,.png,image/png", multiple: true, hidden: true });
    let chosen = [];
    const what = nameSeeThrough(el("p"), T.dropHere), choose = button("btn soft", "", T.choose);
    const zone = el("div", "drop-zone", drawn("download"), what, files, choose, el("span", "sub", T.files));
    const take = (list) => { chosen = [...list]; if (chosen.length) what.replaceChildren(el("b", "", chosen.length === 1 ? chosen[0].name : T.chosen(chosen.length))); };
    choose.addEventListener("click", () => files.click());
    files.addEventListener("change", () => take(files.files));
    zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("dragover"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
    zone.addEventListener("drop", (e) => { e.preventDefault(); zone.classList.remove("dragover"); take(e.dataTransfer.files); });
    dialog(T.add, T.import, [label, zone, el("p", "sub", T.importWhy)], async (state) => {
      if (!input.value.trim()) return T.needName;
      if (!chosen.length) return T.needFile;
      const body = new FormData();
      body.append("name", input.value);
      for (const file of chosen) body.append("files", file);
      state.textContent = T.reading;
      const { data, problem } = await send("/api/rigs", { method: "POST", body });
      state.textContent = "";
      if (problem) return problem;
      await refresh();
      show(data.rig.avatar_id);
      toast(T.importedNew);
    });
    input.focus();
  }

  function remove() {
    const id = now, body = el("div", "consequences");
    let said = "";
    // Another window can choose this drawing for somebody while the question is open. True when it says something new.
    const say = () => {
      const users = usersOf(id), before = said;
      said = users.map((p) => p.id).join();
      if (body.childNodes.length && said === before) return false;
      body.replaceChildren(...(!users.length ? [el("p", "", T.unused), el("p", "sub", T.noUndo)] : [
        el("p", "who-uses", el("b", "bad", T.people(users.length)), T.willBeWithout),
        // whoever shares a drawing has the same face, so the names have to tell them apart
        el("ul", "loses is-people", ...users.map((p) => el("li", "", el("b", "", p.name), face(id), drawn("next"), face("", p.name)))),
        el("p", "sub", T.noUndoButSafe),
      ]));
      return true;
    };
    say();
    const { box, no } = dialog(T.removeAsk(nameOf(id)), L.word.remove, [body], async () => {
      const last = said;
      if (!(await refresh())) return T.noAnswer;
      if (said !== last) return T.changed;
      const name = nameOf(id); // once it is removed, the list can be new before the answer is here
      const { problem } = await send(`/api/rigs/${encodeURIComponent(id)}`, { method: "DELETE" });
      if (problem) return problem;
      await refresh();
      show(ids()[0] || "", true);
      toast(T.removed(name));
    }, true);
    removing = say;
    box.addEventListener("close", () => { removing = null; });
    no.focus();
  }

  /** Before another drawing comes on the table. Gives "save", "drop" or "" (stay here). */
  function askToLeave() {
    return new Promise((answer) => {
      let chosen = "";
      const drop = button("btn", "", T.dontSave), { box, no } = dialog(L.shared.unsaved, L.word.save, [el("p", "", T.unsavedWhy)], async () => { chosen = "save"; });
      no.after(drop);
      drop.addEventListener("click", () => { chosen = "drop"; box.close(); });
      box.addEventListener("close", () => answer(chosen));
    });
  }

  function askToReplace() {
    return new Promise((answer) => {
      let yes = false;
      const { box, no } = dialog(T.againAsk, T.again, [el("p", "", T.againText)], async () => { yes = true; }, true);
      box.addEventListener("close", () => answer(yes));
      no.focus();
    });
  }

  // ---------------- What the Gateway says ----------------
  async function refresh() {
    const [characters, drawings] = await Promise.all(["/api/profiles", "/api/rigs"].map((a) => fetch(a).then((r) => (r.ok ? r.json() : null), () => null)));
    if (!characters || !drawings) return false;
    people = characters.profiles || [];
    activeId = characters.active_id;
    rigs = drawings.rigs || {};
    draw();
    removing?.();
    return true;
  }

  return {
    refresh, remove, askToLeave, askToReplace,
    active: () => people.find((p) => p.id === activeId),
    has: (id) => !!rigs[id],
    first: () => ids()[0] || "",
    builtin: (id) => !!rigs[id]?.builtin,
    version: (id) => rigs[id]?.version,
    pick(id) { now = id; draw(); },
    /** The colour of whoever stands on the watch with it, for the preview */
    colour(id) { const users = usersOf(id); return (users.find((p) => p.id === activeId) || users[0])?.theme_color; },
  };
}
