// The rig studio: import, adjust and save. The drawing itself is in portrait.js.
import { ICONS } from "./console/components/icons.js";
import { L } from "./console/lang/index.js";
import { hueOf, setAccent, setTheme } from "./console/look.js"; // dark or light, and the colour of the active character
import { OURS } from "./console/ours.js";
import { ROLE_DEFAULTS, createPortrait, ensureAnchors } from "./portrait.js";
import { createRigList, nameSeeThrough } from "./rig-list.js";
import { drawWatch } from "./watch-preview.js";

const T = L.rig;

(() => {
  const icon = (name, size = 18) => `<svg class="icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name]}</svg>`;
  document.querySelectorAll("[data-icon]").forEach((el) => { el.outerHTML = icon(el.dataset.icon); });
  // The console around this page has changed between dark and light
  addEventListener("storage", (e) => { if (e.key === "xy.theme") setTheme(e.newValue || "dark"); });

  document.querySelectorAll("[data-t]").forEach((el) => { el.textContent = T[el.dataset.t]; });
  document.querySelectorAll("[data-label]").forEach((el) => { el.ariaLabel = T[el.dataset.label]; });
  document.querySelectorAll("[data-tip]").forEach((el) => { el.title = T[el.dataset.tip]; });
  nameSeeThrough(document.getElementById("againWhy"), T.againWhy);
  document.title = `${T.title}${L.sep}${L.app}`;

  const glCanvas = document.getElementById("rigCanvas");
  const ovCanvas = document.getElementById("overlayCanvas");
  const ovCtx = ovCanvas.getContext("2d");

  const els = {
    rigCharTabs: document.getElementById("rigCharTabs"),
    fpsCounter: document.getElementById("fpsCounter"),
    btnModeTrack: document.getElementById("btnModeTrack"),
    btnModePan: document.getElementById("btnModePan"),
    btnToggleWatchMask: document.getElementById("btnToggleWatchMask"),
    btnToggleMesh: document.getElementById("btnToggleMesh"),
    btnResetPose: document.getElementById("btnResetPose"),
    btnResetPoseSmall: document.getElementById("btnResetPoseSmall"),
    btnAutoFrame: document.getElementById("btnAutoFrame"),
    btnSaveSync: document.getElementById("btnSaveSync"),
    dropZone: document.getElementById("dropZone"),
    fileInput: document.getElementById("fileInput"),
    btnPickFiles: document.getElementById("btnPickFiles"),
    importStatus: document.getElementById("importStatus"),
    btnDeleteRig: document.getElementById("btnDeleteRig"),
    staysNote: document.getElementById("staysNote"),
    reimport: document.getElementById("reimport"),
    emptyOverlay: document.getElementById("emptyOverlay"),
    emptyWhy: document.getElementById("emptyWhy"),
    btnGetDrawings: document.getElementById("btnGetDrawings"),
    toastBanner: document.getElementById("toastBanner"),
    layerCount: document.getElementById("layerCount"),
    layerList: document.getElementById("layerList"),
    slScale: document.getElementById("slScale"), valScale: document.getElementById("valScale"),
    slOffX: document.getElementById("slOffX"), valOffX: document.getElementById("valOffX"),
    slOffY: document.getElementById("slOffY"), valOffY: document.getElementById("valOffY"),
    slHeadX: document.getElementById("slHeadX"), valHeadX: document.getElementById("valHeadX"),
    slHeadY: document.getElementById("slHeadY"), valHeadY: document.getElementById("valHeadY"),
    slHeadZ: document.getElementById("slHeadZ"), valHeadZ: document.getElementById("valHeadZ"),
    slMouth: document.getElementById("slMouth"), valMouth: document.getElementById("valMouth"),
    slBlush: document.getElementById("slBlush"), valBlush: document.getElementById("valBlush"),
    slBreath: document.getElementById("slBreath"), valBreath: document.getElementById("valBreath"),
    slHairSway: document.getElementById("slHairSway"), valHairSway: document.getElementById("valHairSway"),
    slEarSway: document.getElementById("slEarSway"), valEarSway: document.getElementById("valEarSway"),
    slHeadRange: document.getElementById("slHeadRange"), valHeadRange: document.getElementById("valHeadRange"),
    slBlushY: document.getElementById("slBlushY"), valBlushY: document.getElementById("valBlushY"),
    slMouthY: document.getElementById("slMouthY"), valMouthY: document.getElementById("valMouthY"),
    chkOverlayShy: document.getElementById("chkOverlayShy"),
    chkOverlayMouth: document.getElementById("chkOverlayMouth"),
  };

  const portrait = createPortrait(glCanvas, ovCanvas);
  const pose = portrait.pose;

  let currentAvatarId = "";
  let asked = ""; // the one that was asked for: on the table, or on its way there
  let choice = 0; // counts what was asked for: only the last of them comes on the table
  let rig = null;
  let incomplete = false; // some of its pictures did not come

  let canvasMode = "track"; // "track" | "pan"
  let showWatchMask = true;
  let dragButton = -1;
  let panStartX = 0, panStartY = 0, panOrigOffX = 0, panOrigOffY = 0;

  function showToast(msg, bad = false) {
    els.toastBanner.textContent = msg;
    els.toastBanner.classList.toggle("bad", bad);
    els.toastBanner.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => els.toastBanner.classList.add("hidden"), 3200);
  }

  function setStatus(text, bad = false) {
    els.importStatus.textContent = text;
    els.importStatus.classList.toggle("bad", bad);
  }

  const drawings = createRigList({ slot: els.rigCharTabs, icon, show: change, toast: showToast });
  async function refreshDrawings() {
    if (!(await drawings.refresh())) return;
    setAccent(drawings.active()?.theme_color);
    // Removed in another window, or the first ones have just come
    if (!drawings.has(asked) && rig && drawings.has(currentAvatarId)) { // it was on its way: the one from before stays
      stay();
      showToast(T.unreadable, true);
    } else if (!drawings.has(asked) && (asked || drawings.first())) loadRig(drawings.has(drawings.active()?.avatar_id) ? drawings.active().avatar_id : drawings.first());
    else if (rig && incomplete && drawings.version(currentAvatarId) > rig.version) { // downloaded again. What was moved stays
      rig.version = drawings.version(currentAvatarId);
      drawLayers();
    }
  }

  // ---------------- Load & Save Rig ----------------
  const parts = () => ({ framing: rig.framing, physics: rig.physics, layers: rig.layers });
  let kept = ""; // what the Gateway has of the one on the table
  let given = ""; // what was on the table when another one was chosen: that may go
  const keep = () => { kept = JSON.stringify(parts()); };
  const unsaved = () => !!rig && JSON.stringify(parts()) !== kept;
  window.hasUnsaved = unsaved; // the console around this page asks before it loads itself again

  const stay = () => { choice += 1; asked = currentAvatarId; }; // what is on its way does not come any more
  let asking = false;
  async function change(id, gone = false) {
    if (asking || (id === asked && rig && !incomplete)) return; // the same one again would only throw away what was changed
    stay(); // nothing comes behind the question
    if (id === asked && rig && !incomplete) return; // not the other one after all
    if (!gone && unsaved() && drawings.has(currentAvatarId)) {
      asking = true; // also while it is being saved: a second choice would come in between
      const answer = await drawings.askToLeave();
      let no = !answer;
      if (answer === "save") do no = !(await saveAndSync()); while (!no && unsaved()); // something was moved meanwhile
      asking = false;
      if (no) return;
    }
    given = rig ? JSON.stringify(parts()) : "";
    await loadRig(id);
  }

  async function loadRig(avatarId) {
    const mine = ++choice;
    asked = avatarId;
    const res = avatarId && (await fetch(`/api/rigs/${encodeURIComponent(avatarId)}`).catch(() => null));
    if (res?.status === 401) {
      showToast(T.signIn, true);
      setTimeout(() => { location.href = "/"; }, 1200);
      return;
    }
    const data = avatarId && (await res?.json().catch(() => null));
    if (mine !== choice) return; // another one was chosen in the meantime, or this one once more
    const wrong = !avatarId || data?.rig?.layers ? "" : !data ? T.noAnswer : res.ok ? T.unreadable : (typeof data.detail === "string" && data.detail) || T.failed;
    if (rig && drawings.has(currentAvatarId)) {
      if (wrong) { // the one from before stays
        stay();
        return showToast(wrong, true);
      }
      if (unsaved() && JSON.stringify(parts()) !== given) { // moved since then: as if it was chosen only now
        stay();
        return change(avatarId);
      }
    }
    currentAvatarId = avatarId;
    drawings.pick(avatarId);
    els.reimport.hidden = !avatarId;
    portrait.clear();
    rig = null;
    els.layerList.innerHTML = "";
    els.layerCount.textContent = T.layers(0);

    els.emptyOverlay.classList.toggle("hidden", !!avatarId);
    if (!avatarId) return;
    if (wrong) return setStatus(wrong, true);

    rig = data.rig;
    ensureAnchors(rig);
    els.btnDeleteRig.classList.toggle("hidden", drawings.builtin(avatarId));
    els.staysNote.classList.toggle("hidden", !drawings.builtin(avatarId));

    syncControlsFromRig();
    renderLayerList();
    keep();
    await drawLayers();
  }

  async function drawLayers() {
    incomplete = false;
    setStatus(T.facts(rig.layers.length, rig.canvas_w, rig.canvas_h));
    const { missing } = await portrait.load(rig, `/api/rigs/${currentAvatarId}/assets`);
    if (!missing) return;
    incomplete = true;
    setStatus(T.incomplete(missing, rig.layers.length), true);
  }

  function autoFrameFace() {
    if (!rig) return;
    ensureAnchors(rig);
    const [fx, fy, fw, fh] = rig.anchors.face_box;
    const aspect = rig.canvas_w / Math.max(1, rig.canvas_h);
    const baseWFrac = aspect >= 1 ? 1.0 : aspect;
    const baseHFrac = aspect >= 1 ? 1.0 / aspect : 1.0;
    const faceCx = fx + fw * 0.5;
    const faceCy = fy + fh * 0.5;
    const scale = Math.max(1.05, Math.min(2.45, 0.245 / Math.max(0.05, fh * baseHFrac)));
    const offX = Math.max(-0.55, Math.min(0.55, (0.50 - faceCx) * baseWFrac * scale));
    const offY = Math.max(-0.55, Math.min(0.90, (0.465 - faceCy) * baseHFrac * scale));
    rig.framing = {
      scale: Number(scale.toFixed(3)),
      offset_x: Number(offX.toFixed(3)),
      offset_y: Number(offY.toFixed(3)),
    };
    syncControlsFromRig();
    showToast(T.framed);
  }

  function syncControlsFromRig() {
    if (!rig) return;
    const f = rig.framing || {};
    const p = rig.physics || {};
    setSlider(els.slScale, els.valScale, f.scale ?? 1.45);
    setSlider(els.slOffX, els.valOffX, f.offset_x ?? 0);
    setSlider(els.slOffY, els.valOffY, f.offset_y ?? 0.24);
    setSlider(els.slBreath, els.valBreath, p.breath_amp ?? 1.0);
    setSlider(els.slHairSway, els.valHairSway, p.hair_sway ?? 1.0);
    setSlider(els.slEarSway, els.valEarSway, p.ear_sway ?? 1.0);
    setSlider(els.slHeadRange, els.valHeadRange, p.head_range ?? 1.0);
    setSlider(els.slBlushY, els.valBlushY, p.blush_y ?? 0.30);
    setSlider(els.slMouthY, els.valMouthY, p.mouth_y ?? 0.33);
    els.chkOverlayShy.checked = p.overlay_shy_eyes !== false;
    els.chkOverlayMouth.checked = p.overlay_mouth !== false;
  }

  function setSlider(input, label, val) {
    input.value = val;
    label.textContent = Number(val).toFixed(2);
  }

  function renderLayerList() {
    if (!rig) return;
    els.layerCount.textContent = T.layers(rig.layers.length);
    els.layerList.innerHTML = "";
    [...rig.layers].reverse().forEach((layer) => {
      const row = document.createElement("div");
      row.className = "layer";

      const vis = document.createElement("input");
      vis.type = "checkbox";
      vis.ariaLabel = T.show(layer.name);
      vis.checked = layer.visible !== false;
      vis.addEventListener("change", () => { layer.visible = vis.checked; });

      const nameEl = document.createElement("span");
      nameEl.className = "name";
      nameEl.textContent = layer.name;
      nameEl.title = layer.file;

      const sel = document.createElement("select");
      sel.ariaLabel = T.part(layer.name);
      Object.entries(T.parts).forEach(([r, label]) => {
        const opt = document.createElement("option");
        opt.value = r;
        opt.textContent = r === label ? r : `${r}${T.partIs(label)}`; // in English most of them are called what they are
        if (layer.role === r) opt.selected = true;
        sel.appendChild(opt);
      });
      sel.addEventListener("change", () => {
        layer.role = sel.value;
        Object.assign(layer, ROLE_DEFAULTS[sel.value] || ROLE_DEFAULTS.custom);
        delete rig.anchors;
        ensureAnchors(rig);
      });

      row.append(vis, nameEl, sel);
      els.layerList.appendChild(row);
    });
  }

  async function importFiles(fileList) {
    if (!fileList || fileList.length === 0) return;
    const fd = new FormData(), id = asked; // the one that was chosen last, also when it is not here yet
    Array.from(fileList).forEach((f) => fd.append("files", f, f.name));
    els.fileInput.value = ""; // so that the same file can be chosen again
    if (asking) return;
    asking = true;
    const yes = await drawings.askToReplace();
    asking = false;
    if (!yes || id !== asked) return; // it did not come, or it was removed in another window
    if (id === currentAvatarId) setStatus(T.reading);
    const res = await fetch(`/api/rigs/${encodeURIComponent(id)}/import`, { method: "POST", headers: OURS, body: fd }).catch(() => null);
    const data = (await res?.json().catch(() => null)) || {};
    const wrong = res?.ok && data.ok ? "" : !res ? T.noAnswer : (typeof data.detail === "string" && data.detail) || T.importFailed;
    if (id !== currentAvatarId) { // another one is on the table
      if (wrong) return showToast(wrong, true);
      if (id === asked) loadRig(id); // what is on its way can be the one from before
      return void drawings.refresh();
    }
    if (wrong) return setStatus(wrong, true);
    portrait.clear();
    rig = data.rig;
    ensureAnchors(rig);
    syncControlsFromRig();
    renderLayerList();
    keep();
    await drawLayers();
    showToast(T.imported);
    drawings.refresh();
  }

  let saves = 0, newest = 0; // how many were sent, and the last of them that worked
  /** Whether it was saved. The Gateway tells the watch by itself. */
  async function saveAndSync() {
    if (!rig) {
      showToast(T.importFirst, true);
      return false;
    }
    const body = JSON.stringify(parts()), saved = rig, id = currentAvatarId, mine = ++saves;
    const res = await fetch(`/api/rigs/${encodeURIComponent(id)}`, { method: "POST", headers: { ...OURS, "Content-Type": "application/json" }, body }).catch(() => null);
    const data = await res?.json().catch(() => null);
    if (!res?.ok || !data) {
      showToast((typeof data?.detail === "string" && data.detail) || T.saveFailed, true);
      return false;
    }
    if (rig !== saved) { // another one is on the table, or this one came again, perhaps as it was before
      if (id === asked) loadRig(id);
    } else if (mine > newest) {
      newest = mine;
      kept = body;
      rig.version = data.rig.version; // a newer one than this was made by somebody else
    }
    showToast(data.watch_count > 0 ? T.savedToWatch : T.savedForLater);
    return true;
  }

  // ---------------- Animation Loop ----------------
  let fpsFrames = 0, fpsLast = performance.now();

  function tick(now) {
    fpsFrames++;
    if (now - fpsLast >= 500) {
      els.fpsCounter.textContent = `${Math.round((fpsFrames * 1000) / (now - fpsLast))} FPS`;
      fpsFrames = 0;
      fpsLast = now;
    }

    portrait.frame(now);
    if (showWatchMask) {
      const { width: w, height: h } = ovCanvas;
      drawWatch(ovCtx, w / 2, h / 2, Math.min(w, h) * 0.44, hueOf(drawings.colour(currentAvatarId)) || { h: 280, k: 1 }, T.watchDate);
    }

    if (seen) next = requestAnimationFrame(tick);
  }

  // In the console this page is a frame that stays behind the other pages: nothing is drawn while nobody can see it
  let seen = true, next = 0;
  new IntersectionObserver((entries) => {
    seen = entries.at(-1).isIntersecting;
    cancelAnimationFrame(next);
    if (seen) next = requestAnimationFrame(tick);
  }).observe(ovCanvas);

  // ---------------- Event Bindings ----------------
  function setCanvasMode(mode) {
    canvasMode = mode;
    els.btnModeTrack.classList.toggle("active", mode === "track");
    els.btnModePan.classList.toggle("active", mode === "pan");
    ovCanvas.style.cursor = mode === "pan" ? "move" : "grab";
  }

  els.btnModeTrack.addEventListener("click", () => setCanvasMode("track"));
  els.btnModePan.addEventListener("click", () => setCanvasMode("pan"));
  els.btnAutoFrame.addEventListener("click", autoFrameFace);
  els.btnToggleWatchMask.addEventListener("click", () => {
    showWatchMask = !showWatchMask;
    els.btnToggleWatchMask.classList.toggle("active", showWatchMask);
  });
  els.btnToggleMesh.addEventListener("click", () => {
    pose.mesh = !pose.mesh;
    els.btnToggleMesh.classList.toggle("active", pose.mesh);
  });
  const resetPose = () => {
    pose.x = pose.y = pose.z = pose.mouth = 0;
    setSlider(els.slHeadX, els.valHeadX, 0);
    setSlider(els.slHeadY, els.valHeadY, 0);
    setSlider(els.slHeadZ, els.valHeadZ, 0);
    setSlider(els.slMouth, els.valMouth, 0);
  };
  els.btnResetPose.addEventListener("click", resetPose);
  els.btnResetPoseSmall.addEventListener("click", resetPose);
  els.btnSaveSync.addEventListener("click", saveAndSync);

  // Canvas interactions: wheel zoom + left/right drag track or pan!
  ovCanvas.addEventListener("contextmenu", (e) => e.preventDefault());
  ovCanvas.addEventListener("wheel", (e) => {
    if (!rig) return;
    e.preventDefault();
    const cur = rig.framing.scale ?? 1.45;
    const next = Math.max(0.5, Math.min(3.2, cur * (e.deltaY < 0 ? 1.06 : 0.94)));
    rig.framing.scale = Number(next.toFixed(3));
    setSlider(els.slScale, els.valScale, rig.framing.scale);
  }, { passive: false });

  ovCanvas.addEventListener("pointerdown", (e) => {
    dragButton = e.button;
    if (e.button === 2 || canvasMode === "pan") {
      if (!rig) return;
      panStartX = e.clientX;
      panStartY = e.clientY;
      panOrigOffX = rig.framing.offset_x ?? 0;
      panOrigOffY = rig.framing.offset_y ?? 0;
    } else {
      updateLookDrag(e);
    }
  });
  window.addEventListener("pointermove", (e) => {
    if (dragButton < 0) return;
    if (dragButton === 2 || canvasMode === "pan") {
      if (!rig) return;
      const rect = ovCanvas.getBoundingClientRect();
      const dx = (e.clientX - panStartX) / Math.max(1, rect.width);
      const dy = (e.clientY - panStartY) / Math.max(1, rect.height);
      rig.framing.offset_x = Number(Math.max(-0.6, Math.min(0.6, panOrigOffX + dx)).toFixed(3));
      rig.framing.offset_y = Number(Math.max(-0.6, Math.min(0.95, panOrigOffY + dy)).toFixed(3));
      setSlider(els.slOffX, els.valOffX, rig.framing.offset_x);
      setSlider(els.slOffY, els.valOffY, rig.framing.offset_y);
    } else {
      updateLookDrag(e);
    }
  });
  window.addEventListener("pointerup", () => { dragButton = -1; });

  function updateLookDrag(e) {
    const rect = ovCanvas.getBoundingClientRect();
    const nx = ((e.clientX - rect.left) / rect.width - 0.5) * 2;
    const ny = ((e.clientY - rect.top) / rect.height - 0.5) * 2;
    pose.x = Math.max(-1, Math.min(1, nx));
    pose.y = Math.max(-1, Math.min(1, ny));
    pose.z = Math.max(-1, Math.min(1, nx * 0.55));
    setSlider(els.slHeadX, els.valHeadX, pose.x);
    setSlider(els.slHeadY, els.valHeadY, pose.y);
    setSlider(els.slHeadZ, els.valHeadZ, pose.z);
  }

  document.querySelectorAll(".preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      pose.emotion = btn.dataset.emo;
      document.querySelectorAll(".preset-btn").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  document.querySelectorAll(".motion-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      portrait.play(btn.dataset.motion);
    });
  });

  els.btnPickFiles.addEventListener("click", () => els.fileInput.click());
  els.fileInput.addEventListener("change", () => importFiles(els.fileInput.files));
  els.dropZone.addEventListener("dragover", (e) => { e.preventDefault(); els.dropZone.classList.add("dragover"); });
  els.dropZone.addEventListener("dragleave", () => els.dropZone.classList.remove("dragover"));
  els.dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    els.dropZone.classList.remove("dragover");
    importFiles(e.dataTransfer.files);
  });

  els.btnDeleteRig.addEventListener("click", () => drawings.remove());

  function bindRigSlider(input, label, setter) {
    input.addEventListener("input", () => {
      const v = parseFloat(input.value);
      label.textContent = v.toFixed(2);
      if (rig) setter(v);
    });
  }

  bindRigSlider(els.slScale, els.valScale, (v) => { rig.framing.scale = v; });
  bindRigSlider(els.slOffX, els.valOffX, (v) => { rig.framing.offset_x = v; });
  bindRigSlider(els.slOffY, els.valOffY, (v) => { rig.framing.offset_y = v; });
  bindRigSlider(els.slBreath, els.valBreath, (v) => { rig.physics.breath_amp = v; });
  bindRigSlider(els.slHairSway, els.valHairSway, (v) => { rig.physics.hair_sway = v; });
  bindRigSlider(els.slEarSway, els.valEarSway, (v) => { rig.physics.ear_sway = v; });
  bindRigSlider(els.slHeadRange, els.valHeadRange, (v) => { rig.physics.head_range = v; });
  bindRigSlider(els.slBlushY, els.valBlushY, (v) => { rig.physics.blush_y = v; });
  bindRigSlider(els.slMouthY, els.valMouthY, (v) => { rig.physics.mouth_y = v; });

  els.slHeadX.addEventListener("input", () => { pose.x = parseFloat(els.slHeadX.value); els.valHeadX.textContent = pose.x.toFixed(2); });
  els.slHeadY.addEventListener("input", () => { pose.y = parseFloat(els.slHeadY.value); els.valHeadY.textContent = pose.y.toFixed(2); });
  els.slHeadZ.addEventListener("input", () => { pose.z = parseFloat(els.slHeadZ.value); els.valHeadZ.textContent = pose.z.toFixed(2); });
  els.slMouth.addEventListener("input", () => { pose.mouth = parseFloat(els.slMouth.value); els.valMouth.textContent = pose.mouth.toFixed(2); });
  els.slBlush.addEventListener("input", () => { pose.blush = parseFloat(els.slBlush.value); els.valBlush.textContent = pose.blush.toFixed(2); });

  els.chkOverlayShy.addEventListener("change", () => { if (rig) rig.physics.overlay_shy_eyes = els.chkOverlayShy.checked; });
  els.chkOverlayMouth.addEventListener("change", () => { if (rig) rig.physics.overlay_mouth = els.chkOverlayMouth.checked; });

  // The drawings that come with the program. Only the console around this page can ask about their licence and download them
  function offerDrawings({ state, percent } = {}) {
    const W = L.drawings;
    els.emptyWhy.textContent = state === "loading" ? W.loading(percent) : state === "failed" ? W.failed : state === "missing" ? T.noneGet : T.noneWhy;
    els.btnGetDrawings.textContent = state === "failed" ? W.retry : W.get;
    els.btnGetDrawings.hidden = state !== "missing" && state !== "failed";
  }
  offerDrawings();
  els.btnGetDrawings.addEventListener("click", () => parent.postMessage({ type: "get_drawings" }, location.origin));

  addEventListener("message", (ev) => { // from the console around this page
    if (ev.origin !== location.origin) return;
    if (ev.data?.type === "drawings") offerDrawings(ev.data);
    if (ev.data?.type === "refresh_profiles") refreshDrawings();
    if (ev.data?.type === "show_drawing" && ev.data.id !== asked && drawings.has(ev.data.id)) change(ev.data.id);
  });
  parent.postMessage({ type: "studio_ready" }, location.origin); // it listens only now, which is after the page has loaded

  drawings.refresh().finally(() => {
    const wanted = [new URLSearchParams(location.search).get("id"), drawings.active()?.avatar_id].find((id) => drawings.has(id));
    setAccent(drawings.active()?.theme_color);
    loadRig(wanted || drawings.first());
  });
  next = requestAnimationFrame(tick);
})();
