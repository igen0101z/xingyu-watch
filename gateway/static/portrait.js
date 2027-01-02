// Draws a character's 2.5D rig: WebGL for the layers, a 2D canvas on top for cheeks, eyes and the mouth.
// The rig studio and the console share this file, and both have to look like the watch, so keep it in step
// with LayeredMeshAvatarView.kt.

export const ROLE_DEFAULTS = {
  bg:           { group: "bg",   parallax_x: -0.005, parallax_y: -0.004, sway: 0.00, breath: 0.00, blink_scale: 0.0,  mouth_open: 0.0 },
  back_hair:    { group: "head", parallax_x: -0.008, parallax_y: -0.005, sway: 0.70, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  body:         { group: "body", parallax_x: -0.004, parallax_y: -0.002, sway: 0.00, breath: 0.65, blink_scale: 0.0,  mouth_open: 0.0 },
  body_acc:     { group: "body", parallax_x: -0.003, parallax_y: -0.002, sway: 0.25, breath: 0.65, blink_scale: 0.0,  mouth_open: 0.0 },
  neck:         { group: "body", parallax_x: -0.001, parallax_y: -0.001, sway: 0.00, breath: 0.50, blink_scale: 0.0,  mouth_open: 0.0 },
  ear_left:     { group: "head", parallax_x:  0.002, parallax_y:  0.002, sway: 0.65, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  ear_right:    { group: "head", parallax_x:  0.002, parallax_y:  0.002, sway: 0.65, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  head:         { group: "head", parallax_x:  0.002, parallax_y:  0.002, sway: 0.00, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  face:         { group: "head", parallax_x:  0.002, parallax_y:  0.002, sway: 0.00, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  nose:         { group: "head", parallax_x:  0.008, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  blush:        { group: "head", parallax_x:  0.006, parallax_y:  0.004, sway: 0.00, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  eyewhite:     { group: "head", parallax_x:  0.007, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 1.0,  mouth_open: 0.0 },
  iris:         { group: "head", parallax_x:  0.007, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 1.0,  mouth_open: 0.0 },
  eyelash:      { group: "head", parallax_x:  0.007, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 0.85, mouth_open: 0.0 },
  eye_left:     { group: "head", parallax_x:  0.007, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 1.0,  mouth_open: 0.0 },
  eye_right:    { group: "head", parallax_x:  0.007, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 1.0,  mouth_open: 0.0 },
  eyebrow:      { group: "head", parallax_x:  0.008, parallax_y:  0.006, sway: 0.00, breath: 0.55, blink_scale: 0.15, mouth_open: 0.0 },
  mouth:        { group: "head", parallax_x:  0.007, parallax_y:  0.005, sway: 0.00, breath: 0.55, blink_scale: 0.0,  mouth_open: 1.0 },
  side_hair:    { group: "head", parallax_x:  0.008, parallax_y:  0.005, sway: 0.55, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  front_hair:   { group: "head", parallax_x:  0.010, parallax_y:  0.006, sway: 0.40, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  head_acc:     { group: "head", parallax_x:  0.009, parallax_y:  0.006, sway: 0.10, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  dangling_acc: { group: "head", parallax_x:  0.006, parallax_y:  0.004, sway: 0.55, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  accessory:    { group: "head", parallax_x:  0.008, parallax_y:  0.005, sway: 0.20, breath: 0.55, blink_scale: 0.0,  mouth_open: 0.0 },
  custom:       { group: "body", parallax_x:  0.002, parallax_y:  0.002, sway: 0.00, breath: 0.50, blink_scale: 0.0,  mouth_open: 0.0 },
};

const COLS = 6;
const ROWS = 8;
const UNIT = 720; // all sizes below belong to a square stage of this size; `view` places it on the canvas

export function ensureAnchors(r) {
  if (!r || !r.layers) return;
  if (r.anchors && r.anchors.head_pivot && r.anchors.face_box && r.anchors.eye_box && r.anchors.iris_box) return;
  const findRole = (...roles) => r.layers.find((l) => roles.includes(l.role));
  const face = findRole("face", "head");
  const neck = findRole("neck");
  const mouth = findRole("mouth");
  const eyeRef = findRole("eyewhite", "eyelash", "iris", "eye_left", "eye_right");
  const irisRef = findRole("iris") || eyeRef;
  const fx = face ? face.x : 0.36;
  const fy = face ? face.y : 0.20;
  const fw = face ? face.w : 0.28;
  const fh = face ? face.h : 0.28;
  const headPivot = neck
    ? [neck.x + neck.w * 0.5, neck.y + neck.h * 0.35]
    : [fx + fw * 0.5, fy + fh * 0.92];
  const bodyPivot = [headPivot[0], Math.min(0.96, fy + fh * 2.5)];
  const eyeCenterY = eyeRef ? eyeRef.y + eyeRef.h * 0.58 : fy + fh * 0.48;
  const eyeBox = eyeRef
    ? [eyeRef.x, eyeRef.y, eyeRef.w, eyeRef.h]
    : [fx + fw * 0.12, fy + fh * 0.36, fw * 0.76, fh * 0.22];
  const irisBox = irisRef
    ? [irisRef.x, irisRef.y, irisRef.w, irisRef.h]
    : eyeBox;
  const mouthBox = mouth
    ? [mouth.x, mouth.y, mouth.w, mouth.h]
    : [fx + fw * 0.39, fy + fh * 0.71, fw * 0.22, fh * 0.10];
  r.anchors = {
    head_pivot: headPivot,
    body_pivot: bodyPivot,
    eye_center_y: eyeCenterY,
    eye_box: eyeBox,
    iris_box: irisBox,
    face_box: [fx, fy, fw, fh],
    mouth_box: mouthBox,
  };
}

export function createPortrait(glCanvas, ovCanvas) {
  const ovCtx = ovCanvas.getContext("2d");

  // ---------------- Zero-Seam WebGL 1.0 Mesh Renderer (with Stencil Eye Clipping) ----------------
  const gl = glCanvas.getContext("webgl", { alpha: true, antialias: true, premultipliedAlpha: true, stencil: true });
  function initWebGL() {
    if (!gl) return null;
    const vsSrc = `
      attribute vec2 a_pos;
      attribute vec2 a_uv;
      uniform vec2 u_res;
      uniform vec3 u_view; // where the stage lies on the canvas: x, y, zoom
      varying vec2 v_uv;
      void main() {
        vec2 clip = ((a_pos * u_view.z + u_view.xy) / u_res) * 2.0 - 1.0;
        gl_Position = vec4(clip.x, -clip.y, 0.0, 1.0);
        v_uv = a_uv;
      }
    `;
    const fsSrc = `
      precision mediump float;
      uniform sampler2D u_tex;
      uniform float u_alpha;
      uniform float u_alphaCutoff;
      varying vec2 v_uv;
      void main() {
        vec4 c = texture2D(u_tex, v_uv);
        if (u_alphaCutoff > 0.0 && c.a < u_alphaCutoff) discard;
        gl_FragColor = c * u_alpha;
      }
    `;
    const compile = (type, src) => {
      const sh = gl.createShader(type);
      gl.shaderSource(sh, src);
      gl.compileShader(sh);
      return sh;
    };
    const prog = gl.createProgram();
    gl.attachShader(prog, compile(gl.VERTEX_SHADER, vsSrc));
    gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, fsSrc));
    gl.linkProgram(prog);
    gl.useProgram(prog);

    const posBuf = gl.createBuffer();
    const uvBuf = gl.createBuffer();
    const idxBuf = gl.createBuffer();

    const uvs = [];
    for (let r = 0; r <= ROWS; r++) {
      for (let c = 0; c <= COLS; c++) {
        uvs.push(c / COLS, r / ROWS);
      }
    }
    gl.bindBuffer(gl.ARRAY_BUFFER, uvBuf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(uvs), gl.STATIC_DRAW);

    const indices = [];
    for (let r = 0; r < ROWS; r++) {
      for (let c = 0; c < COLS; c++) {
        const i00 = r * (COLS + 1) + c;
        const i10 = i00 + 1;
        const i01 = i00 + (COLS + 1);
        const i11 = i01 + 1;
        indices.push(i00, i10, i01, i10, i11, i01);
      }
    }
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, idxBuf);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(indices), gl.STATIC_DRAW);

    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);

    return {
      prog,
      posBuf,
      uvBuf,
      idxBuf,
      indexCount: indices.length,
      aPos: gl.getAttribLocation(prog, "a_pos"),
      aUv: gl.getAttribLocation(prog, "a_uv"),
      uRes: gl.getUniformLocation(prog, "u_res"),
      uView: gl.getUniformLocation(prog, "u_view"),
      uAlpha: gl.getUniformLocation(prog, "u_alpha"),
      uAlphaCutoff: gl.getUniformLocation(prog, "u_alphaCutoff"),
      uTex: gl.getUniformLocation(prog, "u_tex"),
    };
  }

  let glState = initWebGL();
  let rig = null;
  let textures = new Map(); // filename -> WebGLTexture
  let images = new Map(); // filename -> HTMLImageElement, to fill the textures again when the browser drops them
  let job = null; // the load() that is running

  // What the user of a portrait may change at any time
  const pose = { emotion: "neutral", x: 0, y: 0, z: 0, mouth: 0, blush: 0.15, mesh: false, still: false };
  const view = { x: 0, y: 0, zoom: 1 };

  let activeMotion = null;
  let motionStartMs = 0;
  let headX = 0, headY = 0, headZ = 0;
  // 3-chain Live2D-style cascaded spring pendulums (upper -> mid -> tips) for silky S-curve hair inertia
  let sway1 = 0, swayV1 = 0;
  let sway2 = 0, swayV2 = 0;
  let sway3 = 0, swayV3 = 0;
  let blinkVal = 0, nextBlinkMs = performance.now() + 2600, blinkStartMs = 0;
  let particles = [];
  let lastTs = performance.now();

  const vertsBuf = new Float32Array((COLS + 1) * (ROWS + 1) * 2);

  function uploadTexture(img) {
    if (!gl) return null;
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
    return tex;
  }

  function forget() {
    if (gl) for (const tex of textures.values()) gl.deleteTexture(tex);
    textures = new Map();
    images = new Map();
  }

  function clear() {
    job = null;
    rig = null;
    forget();
  }

  // Shows a rig whose pictures are in `folder`. The layers appear as they arrive; with `whole`, what is shown now
  // stays until all of them are there. False when a newer load() took over, or when not a single picture arrived;
  // with `all`, when one of them did not. Otherwise how many are missing.
  async function load(next, folder, whole = false, all = false) {
    const mine = (job = {});
    const arrived = new Map();
    let missing = 0;
    const add = (file, img) => {
      images.set(file, img);
      const tex = glState && uploadTexture(img);
      if (tex) textures.set(file, tex);
    };
    if (!whole) {
      forget();
      rig = next;
    }
    await Promise.all(next.layers.map((layer) => new Promise((resolve) => {
      const img = new Image();
      img.onload = () => {
        if (whole) arrived.set(layer.file, img);
        else if (job === mine) add(layer.file, img);
        resolve();
      };
      img.onerror = () => { missing += 1; resolve(); };
      img.src = `${folder}/${encodeURIComponent(layer.file)}?v=${next.version || Date.now()}`;
    })));
    if (job !== mine) return false;
    if (whole) {
      if (!arrived.size || (all && missing)) return false;
      forget();
      rig = next;
      arrived.forEach((img, file) => add(file, img));
    }
    return { missing };
  }

  // What is on its way does not come any more; what is shown stays.
  function cancel() {
    job = null;
  }

  // A laptop that slept or a phone short of memory may lose everything on the graphics card
  glCanvas.addEventListener("webglcontextlost", (e) => { e.preventDefault(); glState = null; });
  glCanvas.addEventListener("webglcontextrestored", () => {
    glState = initWebGL();
    textures = new Map([...images].map(([file, img]) => [file, uploadTexture(img)]));
  });

  // Moves the view so that the point between the eyes is at (x, y) of the canvas and the irises span `eyes` pixels.
  // Characters are drawn at different sizes; measured this way, their faces are equally large. The view comes nearer
  // when the drawing would end above the bottom of the canvas.
  function place(x, y, eyes) {
    if (!rig) return;
    ensureAnchors(rig);
    const stage = getStageTransform();
    const [ix, , iw] = rig.anchors.iris_box;
    const eyeX = stage.originX + (ix + iw / 2) * stage.scaledW, eyeY = stage.originY + rig.anchors.eye_center_y * stage.scaledH;
    const below = stage.originY + stage.scaledH - eyeY;
    view.zoom = Math.max(eyes / (iw * stage.scaledW), (glCanvas.height - y) / (below - 20));
    view.x = x - eyeX * view.zoom;
    view.y = y - eyeY * view.zoom;
  }

  // nod, tilt, talk, breeze or pet
  function play(motion) {
    activeMotion = motion;
    motionStartMs = performance.now();
    if (motion !== "pet") return;
    pose.emotion = "shy";
    for (let i = 0; i < 6; i++) {
      particles.push({
        x: UNIT * (0.38 + Math.random() * 0.24),
        y: UNIT * 0.38,
        vx: (Math.random() - 0.5) * 65,
        vy: -55 - Math.random() * 45,
        size: 18 + Math.random() * 10,
        life: 0,
        maxLife: 1.2,
        ch: i % 2 === 0 ? "♥" : "✦",
      });
    }
  }

  // ---------------- Shared Hierarchical 2.5D Transform ----------------
  function getStageTransform() {
    const W = UNIT;
    const H = UNIT;
    const f = rig.framing || { scale: 1.45, offset_x: 0, offset_y: 0.24 };
    const aspect = rig.canvas_w / Math.max(1, rig.canvas_h);
    const baseW = aspect >= 1 ? W : W * aspect;
    const baseH = aspect >= 1 ? H / aspect : H;
    const drawScale = f.scale ?? 1.45;
    const scaledW = baseW * drawScale;
    const scaledH = baseH * drawScale;
    const originX = (W - scaledW) * 0.5 + (f.offset_x ?? 0) * W;
    const originY = (H - scaledH) * 0.5 + (f.offset_y ?? 0.24) * H;
    return { W, H, scaledW, scaledH, originX, originY, pxUnit: H / 720 };
  }

  function transformHeadPoint(nx, ny, stage, state, parallaxX, parallaxY) {
    const p = rig.physics || {};
    const range = p.head_range ?? 1.0;
    const hp = rig.anchors.head_pivot;
    const pivX = stage.originX + hp[0] * stage.scaledW;
    const pivY = stage.originY + hp[1] * stage.scaledH;

    const x = stage.originX + nx * stage.scaledW;
    const y = stage.originY + ny * stage.scaledH;
    const rotRad = ((state.hz * 5.8 * range) * Math.PI) / 180;
    const cosR = Math.cos(rotRad);
    const sinR = Math.sin(rotRad);

    const effHx = Math.tanh(state.hx * 0.85);
    const effHy = Math.tanh(state.hy * 0.85);
    const shiftX = effHx * parallaxX * stage.scaledW * range;
    const shiftY = effHy * parallaxY * stage.scaledH * range
      + state.breath * 0.55 * 5.5 * (p.breath_amp ?? 1.0) * stage.pxUnit
      + state.bounceY;

    const rx0 = x - pivX;
    const ry0 = y - pivY;
    return [
      pivX + rx0 * cosR - ry0 * sinR + shiftX,
      pivY + rx0 * sinR + ry0 * cosR + shiftY,
    ];
  }

  function computeLayerMeshAndAlpha(layer, stage, state) {
    const p = rig.physics || {};
    const range = p.head_range ?? 1.0;
    const role = layer.role || "custom";
    const group = layer.group || (ROLE_DEFAULTS[role] ? ROLE_DEFAULTS[role].group : "body");
    const isHead = group === "head";
    const isBg = group === "bg";
    const isEyePart = role === "eyewhite" || role === "iris" || role === "eyelash" || role === "eye_left" || role === "eye_right";
    const useShyChevron = p.overlay_shy_eyes !== false && pose.emotion === "shy";
    const isHappySmile = pose.emotion === "happy";
    const hasCustomHappyEyes = rig.layers.some((l) => l.visible !== false && l.emotion_only === "happy");

    // Emotion-exclusive layers (e.g. official artist-painted happy smiling eyes!) only show for their emotion!
    if (layer.emotion_only) {
      if (layer.emotion_only !== pose.emotion) return 0.0;
    } else {
      // Hide normal eye layers during shy (> <) or when a custom painted happy-eyes layer is active!
      if (useShyChevron && isEyePart) return 0.0;
      if (isHappySmile && hasCustomHappyEyes && isEyePart) return 0.0;
    }

    const lx = stage.originX + layer.x * stage.scaledW;
    const ly = stage.originY + layer.y * stage.scaledH;
    const lw = layer.w * stage.scaledW;
    const lh = layer.h * stage.scaledH;

    const hp = rig.anchors.head_pivot;
    const bp = rig.anchors.body_pivot;
    const pivX = stage.originX + (isHead ? hp[0] : bp[0]) * stage.scaledW;
    const pivY = stage.originY + (isHead ? hp[1] : bp[1]) * stage.scaledH;

    const isEar = role === "ear_left" || role === "ear_right";
    const isHair = role === "back_hair" || role === "side_hair" || role === "front_hair";
    const isDangling = role === "dangling_acc";
    const swayMult = isEar || isDangling ? (p.ear_sway ?? 1.0) : isHair ? (p.hair_sway ?? 1.0) : 0.25;

    // Softly bound parallax so dragging to extreme corners NEVER separates back_hair from face/bangs!
    const effHx = Math.tanh(state.hx * 0.85);
    const effHy = Math.tanh(state.hy * 0.85);
    const clampedPx = Math.max(-0.0085, Math.min(0.0105, layer.parallax_x ?? 0.004));
    const clampedPy = Math.max(-0.0055, Math.min(0.0065, layer.parallax_y ?? 0.003));

    let extraX = 0;
    let extraY = 0;
    if (role === "iris") {
      // Thinking expression visibly gazes up-and-right; otherwise follows cursor inside eye socket!
      // Scale gaze range proportionally to actual eyewhite height so narrow/sleek eyes stay natural.
      const ewLayer = rig.layers.find((l) => l.visible !== false && l.role === "eyewhite");
      const eyeW = (ewLayer && ewLayer.w > 0.01) ? ewLayer.w : ((rig.anchors.eye_box && rig.anchors.eye_box[2]) || 0.13);
      const eyeH = (ewLayer && ewLayer.h > 0.005) ? ewLayer.h : ((rig.anchors.eye_box && rig.anchors.eye_box[3]) || 0.034);
      const maxGazeX = Math.min(0.0052, eyeW * 0.042);
      const maxGazeUp = Math.min(0.0040, eyeH * 0.11);
      const maxGazeDown = Math.min(0.0028, eyeH * 0.075);
      const gazeHx = pose.emotion === "thinking" ? 0.72 : effHx;
      const gazeHy = pose.emotion === "thinking" ? -0.78 : effHy;
      extraX = Math.max(-maxGazeX, Math.min(maxGazeX, gazeHx * 0.0048 * range)) * stage.scaledW;
      extraY = Math.max(-maxGazeUp, Math.min(maxGazeDown, gazeHy * 0.0036 * range)) * stage.scaledH;
    }
    if (role === "eyebrow") {
      const emoLift = pose.emotion === "surprised" ? -0.0085
        : pose.emotion === "excited" ? -0.0055
        : pose.emotion === "happy" ? -0.004
        : pose.emotion === "shy" ? 0.0035
        : pose.emotion === "thinking" ? 0.004
        : 0;
      extraY = (emoLift + state.blink * 0.003) * stage.scaledH;
    }

    const shiftX = effHx * clampedPx * stage.scaledW * range + extraX;
    const shiftY = effHy * clampedPy * stage.scaledH * range
      + state.breath * (layer.breath ?? 0.55) * 5.5 * (p.breath_amp ?? 1.0) * stage.pxUnit
      + (isBg ? 0 : state.bounceY)
      + extraY;

    const rotDeg = isBg ? 0 : isHead
      ? state.hz * 5.8 * range
      : state.hz * 1.4 * range;

    const sharedEyeY = stage.originY + rig.anchors.eye_center_y * stage.scaledH;
    const eboxForTilt = rig.anchors.eye_box || rig.anchors.face_box;
    const eyeMidX = eboxForTilt ? (eboxForTilt[0] + eboxForTilt[2] * 0.5) : 0.5;
    const eyeTiltRad = ((p.eye_tilt_deg ?? 0) * Math.PI) / 180;
    const eyeTiltSlope = Math.tan(eyeTiltRad);
    const blinkSquash = (layer.blink_scale ?? 0) * state.blink;
    const mouthStretch = (!p.overlay_mouth && role === "mouth") ? (layer.mouth_open ?? 1.0) * state.mouth : 0;

    let alpha = 1.0;
    if (role === "iris" || role === "eyewhite") {
      alpha = Math.max(0.0, Math.min(1.0, 1.0 - state.blink * 1.45));
    } else if (role === "mouth" && p.overlay_mouth !== false && state.mouth > 0.06) {
      // Keep defaults in sync with LayeredMeshAvatarView.kt: resting mouth fully hidden by mouth = 0.10
      const fadeFloor = p.mouth_fade_floor ?? 0.0;
      const fadeGain = p.mouth_fade_gain ?? 10.0;
      alpha = Math.max(fadeFloor, Math.min(1.0, 1.0 - state.mouth * fadeGain));
    }

    // Surprised widens eye white & subtly contracts iris for classic anime shock look!
    const surpriseScaleY = pose.emotion === "surprised"
      ? (role === "iris" ? 0.82 : (role === "eyewhite" || role === "eyelash") ? 1.14 : 1.0)
      : 1.0;

    const smoothstep = (e0, e1, x) => {
      const k = Math.max(0, Math.min(1, (x - e0) / (e1 - e0)));
      return k * k * (3 - 2 * k);
    };

    const tNow = state.t || 0;
    let idx = 0;
    for (let r = 0; r <= ROWS; r++) {
      const v = r / ROWS;

      // Gravity-decoupled head rotation + seamless crown-to-tip parallax weld!
      let rowRotDeg = rotDeg;
      let rowPx = clampedPx;
      let rowPy = clampedPy;
      if (role === "back_hair") {
        const crownToMid = smoothstep(0.16, 0.58, v);
        rowRotDeg = rotDeg * (1.0 - 0.85 * smoothstep(0.18, 0.72, v));
        // Weld scalp/crown (low v) tightly to front_hair (+0.004), transitioning smoothly to deep back parallax behind shoulders!
        rowPx = 0.004 * (1.0 - crownToMid) + clampedPx * crownToMid;
        rowPy = 0.003 * (1.0 - crownToMid) + clampedPy * crownToMid;
      } else if (role === "front_hair" || role === "side_hair") {
        const crownBlend = smoothstep(0.14, 0.48, v);
        rowRotDeg = rotDeg * (1.0 - 0.65 * smoothstep(0.42, 0.96, v));
        rowPx = 0.005 * (1.0 - crownBlend) + clampedPx * crownBlend;
        rowPy = 0.003 * (1.0 - crownBlend) + clampedPy * crownBlend;
      } else if (isDangling) {
        rowRotDeg = rotDeg * (1.0 - 0.58 * smoothstep(0.15, 0.90, v));
      }
      const rotRad = (rowRotDeg * Math.PI) / 180;
      const cosR = Math.cos(rotRad);
      const sinR = Math.sin(rotRad);
      const rowShiftX = effHx * rowPx * stage.scaledW * range + extraX;
      const rowShiftY = effHy * rowPy * stage.scaledH * range
        + state.breath * (layer.breath ?? 0.55) * 5.5 * (p.breath_amp ?? 1.0) * stage.pxUnit
        + (isBg ? 0 : state.bounceY)
        + extraY;

      // Interpolate across the 3-chain cascaded pendulum (sway1 -> sway2 -> sway3) for true S-curve follow-through!
      const chainSway = v < 0.5
        ? state.sway1 * (1 - v * 2) + state.sway2 * (v * 2)
        : state.sway2 * (2 - v * 2) + state.sway3 * (v * 2 - 1);

      let tipFactor = 0;
      if (isEar) {
        const tip = Math.max(0, 1.0 - v * 1.15);
        tipFactor = tip * tip * (role === "ear_left" ? -1 : 1);
      } else if (role === "back_hair") {
        const s = smoothstep(0.24, 1.0, v);
        tipFactor = Math.pow(s, 1.45);
      } else if (role === "front_hair" || role === "side_hair") {
        const s = smoothstep(0.38, 1.0, v);
        tipFactor = Math.pow(s, 1.4);
      } else if (isDangling || role === "body_acc") {
        tipFactor = smoothstep(0.16, 1.0, v);
      }

      for (let c = 0; c <= COLS; c++) {
        const u = c / COLS;

        let swayOffsetX = 0;
        let swayOffsetY = 0;
        if (tipFactor !== 0 && (layer.sway ?? 0) > 0.001) {
          const outerBoost = isHair ? (0.55 + Math.abs(u - 0.5) * 1.25) : 1.0;
          const phase = tNow * 2.1 - v * 3.8 + u * 2.6;
          const springWave = chainSway + Math.sin(phase) * 0.28;
          const amp = (layer.sway ?? 0) * swayMult * tipFactor * outerBoost * stage.pxUnit;
          swayOffsetX = springWave * amp * 10.5;
          swayOffsetY = Math.cos(phase * 0.92) * amp * 2.0;
        }

        let x = lx + u * lw + swayOffsetX;
        let y = ly + v * lh + swayOffsetY;

        if (isEyePart) {
          const normX = layer.x + u * layer.w;
          const localEyeY = sharedEyeY + (normX - eyeMidX) * eyeTiltSlope * stage.scaledH;
          // Keep irises perfectly round! Only gently soften the lower eyewhite slightly during happy smile
          if (isHappySmile && role === "eyewhite" && v > 0.65) {
            y -= ((v - 0.65) / 0.35) * lh * 0.08;
          }
          if (surpriseScaleY !== 1.0) {
            y = localEyeY + (y - localEyeY) * surpriseScaleY;
          }
          if (blinkSquash > 0.005) {
            const squash = role === "eyelash"
              ? Math.max(0.28, 1.0 - blinkSquash * 0.72)
              : Math.max(0.04, 1.0 - blinkSquash * 0.96);
            y = localEyeY + (y - localEyeY) * squash;
          }
        }

        if (mouthStretch > 0.01) {
          const cy = ly + lh * 0.4;
          y = cy + (y - cy) * (1.0 + mouthStretch * 0.75);
        }

        const rx0 = x - pivX;
        const ry0 = y - pivY;
        const perspX = isHead ? rx0 * (1.0 + effHx * (rx0 / Math.max(140, stage.scaledW * 0.4)) * 0.020 * range) : rx0;

        vertsBuf[idx++] = pivX + perspX * cosR - ry0 * sinR + rowShiftX;
        vertsBuf[idx++] = pivY + perspX * sinR + ry0 * cosR + rowShiftY;
      }
    }
    return alpha;
  }

  function drawWebGLLayer(tex, alpha, alphaCutoff = 0.0) {
    if (!glState || alpha <= 0.005) return;
    gl.bindBuffer(gl.ARRAY_BUFFER, glState.posBuf);
    gl.bufferData(gl.ARRAY_BUFFER, vertsBuf, gl.DYNAMIC_DRAW);
    gl.enableVertexAttribArray(glState.aPos);
    gl.vertexAttribPointer(glState.aPos, 2, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, glState.uvBuf);
    gl.enableVertexAttribArray(glState.aUv);
    gl.vertexAttribPointer(glState.aUv, 2, gl.FLOAT, false, 0, 0);

    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.uniform1i(glState.uTex, 0);
    gl.uniform1f(glState.uAlpha, alpha);
    gl.uniform1f(glState.uAlphaCutoff, alphaCutoff);

    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, glState.idxBuf);
    gl.drawElements(gl.TRIANGLES, glState.indexCount, gl.UNSIGNED_SHORT, 0);
  }

  function drawWireframeOverlay() {
    ovCtx.save();
    ovCtx.strokeStyle = "rgba(96, 165, 250, 0.32)";
    ovCtx.lineWidth = 0.8;
    for (let r = 0; r < ROWS; r++) {
      for (let c = 0; c < COLS; c++) {
        const i00 = (r * (COLS + 1) + c) * 2;
        const i10 = i00 + 2;
        const i01 = ((r + 1) * (COLS + 1) + c) * 2;
        const i11 = i01 + 2;
        ovCtx.beginPath();
        ovCtx.moveTo(vertsBuf[i00], vertsBuf[i00 + 1]);
        ovCtx.lineTo(vertsBuf[i10], vertsBuf[i10 + 1]);
        ovCtx.lineTo(vertsBuf[i11], vertsBuf[i11 + 1]);
        ovCtx.lineTo(vertsBuf[i01], vertsBuf[i01 + 1]);
        ovCtx.closePath();
        ovCtx.stroke();
      }
    }
    ovCtx.restore();
  }

  function drawStar4(ctx, cx, cy, rOuter, rInner, color) {
    ctx.save();
    ctx.fillStyle = color;
    ctx.beginPath();
    for (let i = 0; i < 8; i++) {
      const r = i % 2 === 0 ? rOuter : rInner;
      const a = (i * Math.PI) / 4;
      const x = cx + Math.cos(a) * r;
      const y = cy + Math.sin(a) * r;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  function drawProceduralOverlays(stage, state) {
    if (!rig) return;
    const p = rig.physics || {};
    const range = p.head_range ?? 1.0;
    const fbox = rig.anchors.face_box;
    const ebox = rig.anchors.eye_box || [fbox[0] + fbox[2] * 0.12, fbox[1] + fbox[3] * 0.36, fbox[2] * 0.76, fbox[3] * 0.22];
    const ibox = rig.anchors.iris_box || ebox;
    const headRotRad = ((state.hz * 5.8 * range) * Math.PI) / 180;
    const baseTiltRad = ((p.eye_tilt_deg ?? 0) * Math.PI) / 180;
    const featureRotRad = headRotRad + baseTiltRad;
    const cosTilt = Math.cos(baseTiltRad);
    const sinTilt = Math.sin(baseTiltRad);

    // 1. Cheek blush + shy anime /// hatch marks locked rigidly to head bone!
    const blush = Math.max(
      pose.blush,
      pose.emotion === "shy" ? 0.92 : pose.emotion === "happy" ? 0.50 : pose.emotion === "excited" ? 0.42 : 0
    );
    if (blush > 0.05 && p.overlay_shy_eyes !== false) {
      const blushX = p.blush_x ?? (fbox[0] + fbox[2] * 0.5);
      const eyeY = rig.anchors.eye_center_y ?? (ebox[1] + ebox[3] * 0.58);
      const mouthY = p.mouth_y ?? (rig.anchors.mouth_box[1] + rig.anchors.mouth_box[3] * 0.55);
      const blushY = p.blush_y ?? (eyeY + (mouthY - eyeY) * 0.55); // same default as rig_manager.py
      const spread = p.blush_spread ?? (fbox[2] * 0.27);
      const r = Math.max(10, fbox[2] * stage.scaledW * 0.20);
      for (const side of [-1, 1]) {
        const [bx, by] = transformHeadPoint(
          blushX + side * spread * cosTilt,
          blushY + side * spread * sinTilt,
          stage, state, 0.006, 0.004
        );
        const g = ovCtx.createRadialGradient(bx, by, 1, bx, by, r);
        g.addColorStop(0, `rgba(244, 114, 182, ${blush * 0.56})`);
        g.addColorStop(1, "rgba(244, 114, 182, 0)");
        ovCtx.fillStyle = g;
        ovCtx.beginPath();
        ovCtx.arc(bx, by, r, 0, Math.PI * 2);
        ovCtx.fill();

        if (pose.emotion === "shy") {
          ovCtx.save();
          ovCtx.translate(bx, by);
          ovCtx.rotate(featureRotRad);
          ovCtx.strokeStyle = "rgba(236, 72, 153, 0.65)";
          ovCtx.lineWidth = Math.max(1.5, r * 0.07);
          ovCtx.lineCap = "round";
          for (const k of [-0.35, 0, 0.35]) {
            ovCtx.beginPath();
            ovCtx.moveTo(k * r - r * 0.08, r * 0.18);
            ovCtx.lineTo(k * r + r * 0.08, -r * 0.18);
            ovCtx.stroke();
          }
          ovCtx.restore();
        }
      }
    }

    // 2. Expressive Anime Eyes: > < (shy), sparkling ★ pupils (excited); Happy uses her REAL eyelash layer!
    const eyeSpanPx = ebox[2] * stage.scaledW;
    const eyeRadius = Math.max(6.5, eyeSpanPx * 0.132);
    const eyeLineW = Math.max(2.6, eyeRadius * 0.21);

    if (p.overlay_shy_eyes !== false && pose.emotion === "shy") {
      // Align > < cleanly with each eye's real socket (supports naturally tilted head art!)
      const eyeMidX = ebox[0] + ebox[2] * 0.5;
      const eyeMidY = baseTiltRad !== 0 ? (rig.anchors.eye_center_y ?? (ebox[1] + ebox[3] * 0.56)) : (ebox[1] + ebox[3] * 0.56);
      const eyeHalfSpan = (baseTiltRad !== 0 && p.eye_spread) ? p.eye_spread : (ebox[2] * 0.285);
      const [lx, ly] = transformHeadPoint(eyeMidX - eyeHalfSpan * cosTilt, eyeMidY - eyeHalfSpan * sinTilt, stage, state, 0.007, 0.005);
      const [rx, ry] = transformHeadPoint(eyeMidX + eyeHalfSpan * cosTilt, eyeMidY + eyeHalfSpan * sinTilt, stage, state, 0.007, 0.005);

      ovCtx.save();
      ovCtx.strokeStyle = "#4d2738";
      ovCtx.lineWidth = eyeLineW;
      ovCtx.lineCap = "round";
      ovCtx.lineJoin = "round";

      // Left eye '>'
      ovCtx.save();
      ovCtx.translate(lx, ly);
      ovCtx.rotate(featureRotRad);
      ovCtx.beginPath();
      ovCtx.moveTo(-eyeRadius * 0.74, -eyeRadius * 0.52);
      ovCtx.lineTo(eyeRadius * 0.62, 0);
      ovCtx.lineTo(-eyeRadius * 0.74, eyeRadius * 0.52);
      ovCtx.stroke();
      ovCtx.restore();

      // Right eye '<'
      ovCtx.save();
      ovCtx.translate(rx, ry);
      ovCtx.rotate(featureRotRad);
      ovCtx.beginPath();
      ovCtx.moveTo(eyeRadius * 0.74, -eyeRadius * 0.52);
      ovCtx.lineTo(-eyeRadius * 0.62, 0);
      ovCtx.lineTo(eyeRadius * 0.74, eyeRadius * 0.52);
      ovCtx.stroke();
      ovCtx.restore();
      ovCtx.restore();
    } else if (pose.emotion === "happy") {
      // Subtle floating musical note / happy sparkle beside hair — keeps her face 100% clean & natural!
      const [nx, ny] = transformHeadPoint(fbox[0] + fbox[2] * 1.12, fbox[1] + fbox[3] * 0.14, stage, state, 0.008, 0.005);
      const floatY = Math.sin(state.t * 3.8) * 5;
      ovCtx.save();
      ovCtx.font = `bold ${Math.round(Math.max(16, eyeRadius * 1.15))}px sans-serif`;
      ovCtx.fillStyle = "rgba(244, 114, 182, 0.88)";
      ovCtx.fillText("♪", nx, ny + floatY);
      ovCtx.restore();
    } else if (pose.emotion === "excited" && state.blink < 0.4) {
      // Twinkling 4-point star sparkles inside BOTH irises!
      const effHx = Math.tanh(state.hx * 0.85);
      const effHy = Math.tanh(state.hy * 0.85);
      const ewLayer = rig.layers.find((l) => l.visible !== false && l.role === "eyewhite");
      const eyeW = (ewLayer && ewLayer.w > 0.01) ? ewLayer.w : (ebox[2] || 0.13);
      const eyeH = (ewLayer && ewLayer.h > 0.005) ? ewLayer.h : (ebox[3] || 0.034);
      const maxGazeX = Math.min(0.0052, eyeW * 0.042);
      const maxGazeUp = Math.min(0.0040, eyeH * 0.11);
      const maxGazeDown = Math.min(0.0028, eyeH * 0.075);
      const gazeDx = Math.max(-maxGazeX, Math.min(maxGazeX, effHx * 0.0048 * range));
      const gazeDy = Math.max(-maxGazeUp, Math.min(maxGazeDown, effHy * 0.0036 * range));
      const pulse = 0.88 + 0.22 * Math.sin(state.t * 9.0);
      const starR = Math.max(5.5, eyeRadius * 0.52 * pulse);
      const irisMidX = ibox[0] + ibox[2] * 0.5;
      const irisMidY = ibox[1] + ibox[3] * 0.50;
      const irisHalfSpan = (baseTiltRad !== 0 && p.eye_spread) ? p.eye_spread : (ibox[2] * 0.355);
      for (const side of [-1, 1]) {
        const [sx, sy] = transformHeadPoint(
          irisMidX + side * irisHalfSpan * cosTilt + gazeDx,
          irisMidY + side * irisHalfSpan * sinTilt + gazeDy,
          stage, state, 0.007, 0.005
        );
        drawStar4(ovCtx, sx, sy, starR, starR * 0.30, "rgba(255, 251, 214, 0.95)");
      }
      // Subtle floating sparkles beside cheeks
      const [sp1x, sp1y] = transformHeadPoint(fbox[0] - fbox[2] * 0.18, fbox[1] + fbox[3] * 0.22, stage, state, 0.008, 0.005);
      const [sp2x, sp2y] = transformHeadPoint(fbox[0] + fbox[2] * 1.18, fbox[1] + fbox[3] * 0.14, stage, state, 0.008, 0.005);
      drawStar4(ovCtx, sp1x, sp1y + Math.sin(state.t * 5) * 4, 8 * pulse, 2.5, "rgba(253, 224, 71, 0.9)");
      drawStar4(ovCtx, sp2x, sp2y - Math.cos(state.t * 5) * 4, 6.5 * pulse, 2.0, "rgba(244, 114, 182, 0.9)");
    } else if (pose.emotion === "surprised") {
      const [bx, by] = transformHeadPoint(fbox[0] + fbox[2] * 1.08, fbox[1] + fbox[3] * 0.05, stage, state, 0.008, 0.005);
      ovCtx.save();
      ovCtx.font = `bold ${Math.round(Math.max(22, eyeRadius * 1.6))}px sans-serif`;
      ovCtx.fillStyle = "#f472b6";
      ovCtx.strokeStyle = "#fff";
      ovCtx.lineWidth = 3;
      ovCtx.strokeText("!", bx, by);
      ovCtx.fillText("!", bx, by);
      ovCtx.restore();
    } else if (pose.emotion === "thinking") {
      const [tx, ty] = transformHeadPoint(fbox[0] + fbox[2] * 1.05, fbox[1] + fbox[3] * 0.06, stage, state, 0.007, 0.005);
      ovCtx.save();
      for (let i = 0; i < 3; i++) {
        const bounce = Math.sin(state.t * 4.5 - i * 0.8) * 3;
        ovCtx.fillStyle = "rgba(196, 181, 253, 0.92)";
        ovCtx.beginPath();
        ovCtx.arc(tx + i * 11, ty + bounce, 3.4, 0, Math.PI * 2);
        ovCtx.fill();
      }
      ovCtx.restore();
    }

    // 3. Dainty Anime Semi-Ellipse ("D-shape") Smiling / Speaking Mouth!
    if (p.overlay_mouth !== false && state.mouth > 0.06) {
      const mbox = rig.anchors.mouth_box;
      const mxNorm = p.mouth_x ?? (mbox[0] + mbox[2] * 0.5);
      const myNorm = p.mouth_y ?? (mbox[1] + mbox[3] * 0.55);
      const [mx, my] = transformHeadPoint(mxNorm, myNorm, stage, state, 0.007, 0.005);
      const baseMouthW = Math.max(mbox[2] * stage.scaledW, fbox[2] * stage.scaledW * 0.13);
      const isO = pose.emotion === "surprised";

      ovCtx.save();
      ovCtx.translate(mx, my);
      ovCtx.rotate(featureRotRad);

      if (isO) {
        const oScale = p.o_mouth_scale ?? 1.0;
        const mw = baseMouthW * 0.24 * oScale;
        const mh = baseMouthW * 0.30 * oScale;
        const oy = baseMouthW * (p.o_mouth_offset_y ?? 0.0);
        ovCtx.fillStyle = "rgba(196, 86, 110, 0.88)";
        ovCtx.beginPath();
        ovCtx.ellipse(0, oy, mw, mh, 0, 0, Math.PI * 2);
        ovCtx.fill();
        ovCtx.strokeStyle = "rgba(115, 58, 70, 0.65)";
        ovCtx.lineWidth = Math.max(1.0, baseMouthW * 0.036);
        ovCtx.stroke();
      } else {
        // Delicate anime D-shape semi-ellipse: compact width, soft coral-rose interior, gentle smile lip
        const mw = baseMouthW * (0.32 + state.mouth * 0.15);
        const topY = -baseMouthW * (0.04 + state.mouth * 0.03);
        const topCtrlY = topY + baseMouthW * 0.055;
        const botY = topY + baseMouthW * (0.14 + state.mouth * 0.38);

        ovCtx.beginPath();
        ovCtx.moveTo(-mw, topY);
        ovCtx.quadraticCurveTo(0, topCtrlY, mw, topY);
        ovCtx.bezierCurveTo(mw * 0.88, botY, -mw * 0.88, botY, -mw, topY);
        ovCtx.closePath();

        ovCtx.save();
        ovCtx.clip();
        // Soft anime coral-rose mouth interior (blends naturally with pastel anime skin!)
        ovCtx.fillStyle = "rgba(198, 88, 112, 0.88)";
        ovCtx.fillRect(-mw * 1.2, topY - 3, mw * 2.4, botY - topY + 6);

        // Soft pastel pink tongue
        ovCtx.fillStyle = "rgba(250, 164, 188, 0.88)";
        ovCtx.beginPath();
        ovCtx.ellipse(0, botY + (botY - topY) * 0.06, mw * 0.72, (botY - topY) * 0.50, 0, 0, Math.PI * 2);
        ovCtx.fill();

        // Subtle tiny upper teeth highlight ONLY when speaking wide open
        if (state.mouth > 0.48) {
          ovCtx.fillStyle = "rgba(255, 250, 252, 0.82)";
          ovCtx.fillRect(-mw * 0.75, topY - 1, mw * 1.5, (botY - topY) * 0.16);
        }
        ovCtx.restore();

        // Fine warm-plum anime upper-lip stroke
        ovCtx.strokeStyle = "rgba(116, 58, 70, 0.68)";
        ovCtx.lineWidth = Math.max(1.0, baseMouthW * 0.036);
        ovCtx.lineCap = "round";
        ovCtx.beginPath();
        ovCtx.moveTo(-mw * 1.03, topY - 0.3);
        ovCtx.quadraticCurveTo(0, topCtrlY, mw * 1.03, topY - 0.3);
        ovCtx.stroke();
      }
      ovCtx.restore();
    }

    // 4. Floating hearts/stars on pet
    particles.forEach((pt) => {
      const a = Math.max(0, 1 - pt.life / pt.maxLife);
      ovCtx.fillStyle = `rgba(244, 114, 182, ${a})`;
      ovCtx.font = `${Math.round(pt.size)}px sans-serif`;
      ovCtx.fillText(pt.ch, pt.x, pt.y);
    });
  }

  // ---------------- One frame ----------------
  function frame(now) {
    const dt = Math.min(0.05, Math.max(0.001, (now - lastTs) / 1000));
    lastTs = now;

    const t = pose.still ? 0 : now / 1000; // at 0 every slow movement is at rest
    const follow = pose.still ? 1 : Math.min(1, dt * 10);
    let motHx = 0, motHy = 0, motHz = 0, motMouth = 0, motWind = 0, bounceY = 0;

    if (activeMotion) {
      const mt = (now - motionStartMs) / 1000;
      if (mt > 2.4) {
        activeMotion = null;
      } else if (activeMotion === "nod") {
        motHy = Math.sin(mt * Math.PI * 2.5) * 0.65 * Math.exp(-mt * 0.9);
      } else if (activeMotion === "tilt") {
        motHz = Math.sin(mt * Math.PI) * 0.85;
      } else if (activeMotion === "talk") {
        motMouth = Math.abs(Math.sin(mt * 14)) * 0.85;
      } else if (activeMotion === "breeze") {
        motWind = Math.sin(mt * 4.5) * 1.4;
      } else if (activeMotion === "pet") {
        bounceY = -Math.abs(Math.sin(mt * 8)) * 12 * Math.exp(-mt * 1.2);
        motHz = Math.sin(mt * 6) * 0.45;
      }
    }

    const emoZ = pose.emotion === "thinking" ? -0.38
      : pose.emotion === "shy" ? 0.26
      : pose.emotion === "excited" ? Math.sin(t * 3.4) * 0.22
      : pose.emotion === "happy" ? Math.sin(t * 2.4) * 0.12
      : 0;
    const emoY = pose.emotion === "surprised" ? -0.15 : pose.emotion === "shy" ? 0.10 : 0;
    const emoBounce = pose.emotion === "excited" ? -Math.abs(Math.sin(t * 4.2)) * 5 : 0;

    const idleX = Math.sin(t * 0.85) * 0.07;
    const idleZ = Math.sin(t * 0.65) * 0.05;
    const desiredX = pose.x + motHx + idleX;
    const desiredY = pose.y + motHy + emoY;
    const desiredZ = pose.z + motHz + idleZ + emoZ;

    const prevX = headX;
    const prevZ = headZ;
    headX += (desiredX - headX) * follow;
    headY += (desiredY - headY) * follow;
    headZ += (desiredZ - headZ) * follow;

    // 3-chain cascaded pendulum physics (upper -> mid -> tips) driven by head lateral + tilt velocity!
    const headVel = (headX - prevX) / dt + ((headZ - prevZ) / dt) * 0.6;
    const drive = -headVel * 0.12 + Math.sin(t * 1.7) * 0.18 + motWind;
    swayV1 += ((drive - sway1) * 52 - swayV1 * 7.8) * dt;
    sway1 += swayV1 * dt;
    swayV2 += ((sway1 - sway2) * 34 - swayV2 * 5.8) * dt;
    sway2 += swayV2 * dt;
    swayV3 += ((sway2 - sway3) * 22 - swayV3 * 4.4) * dt;
    sway3 += swayV3 * dt;
    if (pose.still) sway1 = sway2 = sway3 = swayV1 = swayV2 = swayV3 = blinkVal = blinkStartMs = 0;

    if (blinkStartMs === 0 && now >= nextBlinkMs && !pose.still) blinkStartMs = now;
    if (blinkStartMs > 0) {
      const prog = (now - blinkStartMs) / 170;
      if (prog >= 1) {
        blinkVal = 0;
        blinkStartMs = 0;
        nextBlinkMs = now + 2600 + Math.random() * 2400;
      } else {
        blinkVal = Math.sin(prog * Math.PI);
      }
    }

    particles = particles.filter((pt) => {
      pt.life += dt;
      pt.x += pt.vx * dt;
      pt.y += pt.vy * dt;
      return pt.life < pt.maxLife;
    });

    // Clear WebGL + 2D overlay
    if (glState) {
      gl.viewport(0, 0, glCanvas.width, glCanvas.height);
      gl.clearColor(0, 0, 0, 0);
      gl.clearStencil(0);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.STENCIL_BUFFER_BIT);
      gl.useProgram(glState.prog);
      gl.uniform2f(glState.uRes, glCanvas.width, glCanvas.height);
      gl.uniform3f(glState.uView, view.x, view.y, view.zoom);
    }
    ovCtx.clearRect(0, 0, ovCanvas.width, ovCanvas.height);
    ovCtx.setTransform(view.zoom, 0, 0, view.zoom, view.x, view.y);

    if (rig && rig.layers) {
      const stage = getStageTransform();
      const emoMouth = pose.emotion === "surprised" ? 0.50
        : pose.emotion === "excited" ? 0.34
        : 0;
      const hasCustomHappy = rig.layers.some((l) => l.visible !== false && l.emotion_only === "happy");
      const eyewhiteLayer = rig.layers.find((l) => l.visible !== false && l.role === "eyewhite");
      const eyewhiteTex = eyewhiteLayer ? textures.get(eyewhiteLayer.file) : null;
      const state = {
        t,
        hx: headX,
        hy: headY,
        hz: headZ,
        sway1,
        sway2,
        sway3,
        breath: Math.sin(t * 2.1),
        blink: (pose.emotion === "shy" || (pose.emotion === "happy" && hasCustomHappy)) ? 0 : blinkVal,
        mouth: Math.max(pose.mouth, motMouth, emoMouth),
        bounceY: bounceY + emoBounce,
      };
      for (const layer of rig.layers) {
        if (layer.visible === false) continue;
        const tex = textures.get(layer.file);
        if (!tex) continue;
        if (layer.role === "iris" && eyewhiteLayer && eyewhiteTex && glState) {
          // Live2D-style eyewhite stencil clipping: iris never spills below the lower lid onto the cheek!
          const maskAlpha = computeLayerMeshAndAlpha(eyewhiteLayer, stage, state);
          if (maskAlpha > 0.005) {
            gl.enable(gl.STENCIL_TEST);
            gl.clear(gl.STENCIL_BUFFER_BIT);
            gl.colorMask(false, false, false, false);
            gl.stencilFunc(gl.ALWAYS, 1, 0xff);
            gl.stencilOp(gl.KEEP, gl.KEEP, gl.REPLACE);
            drawWebGLLayer(eyewhiteTex, 1.0, 0.18);

            gl.colorMask(true, true, true, true);
            gl.stencilFunc(gl.EQUAL, 1, 0xff);
            gl.stencilOp(gl.KEEP, gl.KEEP, gl.KEEP);
            const irisAlpha = computeLayerMeshAndAlpha(layer, stage, state);
            drawWebGLLayer(tex, irisAlpha, 0.0);
            gl.disable(gl.STENCIL_TEST);
            if (pose.mesh) drawWireframeOverlay();
          }
          continue;
        }
        const alpha = computeLayerMeshAndAlpha(layer, stage, state);
        drawWebGLLayer(tex, alpha, 0.0);
        if (pose.mesh) drawWireframeOverlay();
      }
      drawProceduralOverlays(stage, state);
    }
    ovCtx.setTransform(1, 0, 0, 1, 0, 0);
  }

  return { works: Boolean(glState), pose, view, load, cancel, clear, play, place, frame };
}
